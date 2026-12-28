"""Ce que chaque compte peut envoyer par la synchronisation de l'ordinateur.

Les écrans en ligne contrôlent le rôle, les droits du magasin (Paramètres >
Accès), la boutique du gérant et les périodes clôturées. L'ordinateur, lui,
envoie des lignes déjà enregistrées : ce module leur applique les mêmes règles,
en comparant la fiche du serveur avant et après la fusion.

Une ligne refusée n'est pas perdue : l'ordinateur la garde et la renvoie quand
un compte qui a le droit se connecte, ou quand la période est rouverte.
"""

from bson import ObjectId

from database.schema import tables
from database.sync import TABLES_RESPONSABLES
from extensions import db
from services import permissions_service
from services.cloture_service import PeriodeVerrouillee, verifier_dates
from utils.roles import is_logistics_role

DROITS, PERIODE, AUTRE_MAGASIN = "droits_insuffisants", "periode_cloturee", "autre_magasin"

TECHNIQUES = {"_id", "created_at", "updated_at"}

# Champs du magasin : le droit de l'écran qui les règle (None : administrateur seul).
# Les autres sont des informations du magasin.
_CHAMPS_MAGASIN = {
    "permissions_roles": None, "parametres_caisse": None,
    "methode_valorisation": "stock.methode", "methode_valorisation_modifiee_le": "stock.methode",
    "suivi_numeros_serie": "stock.methode",
    "fiscalite": "finances.parametres", "retour_retenue_pourcentage": "finances.parametres",
}
# Champs d'un article qu'une vente, un retour ou un approvisionnement fait bouger.
_STOCK_ARTICLE = {"quantite", "lots", "prix_achat", "mouvements_stock", "etat", "dernier_prix_achat", "quantite_mise_en_solde"}
_REGLEMENT = {"montant_paye", "montant_deduit_caisse", "paiements", "statut_paiement", "statut_livraison", "methode_paiement",
              "date_livraison", "relicat", "retour", "have_retour", "remboursements", "montant_rembourse"}
_DEMANDE_ABANDON = {"abandon_reste", "have_ristourne", "ristourne"}
_REGLEMENT_FACTURE = {"montant_paye", "paiements", "avoirs", "statut", "pieces_jointes"}
_REGLEMENT_DETTE = {"montant_paye", "paiements"}
_VENTE_SERIE = {"statut", "vente_id", "client_id", "prix_vente", "date_sortie", "historique"}
# Références vers une fiche du même magasin.
_REFERENCES = {
    "client_id": "clients", "categorie_id": "categories", "fournisseur_id": "fournisseurs", "produit_id": "produits",
    "livraison_id": "livraisons", "vente_id": "livraisons", "facture_id": "factures_fournisseurs", "emprunt_id": "financements",
    "livreur_id": "users", "manager_id": "users", "caissier_id": "users", "admin_id": "users", "user_id": "users",
}


class LigneRefusee(Exception):
    """Ligne gardée par l'ordinateur ; le message est le motif qu'il affiche."""


def _texte(valeur):
    return str(valeur) if valeur else ""


def _quantites(lignes):
    """{produit: quantité} des lignes d'une vente ou d'un retour."""
    total = {}
    for ligne in lignes or []:
        if isinstance(ligne, dict):
            cle = _texte(ligne.get("produit_id"))
            total[cle] = total.get(cle, 0) + float(ligne.get("quantite") or 0)
    return total


class Controle:
    """Contrôle des lignes d'un envoi, pour le compte qui l'envoie."""

    def __init__(self, utilisateur, magasin):
        self.utilisateur, self.magasin = utilisateur, magasin
        self.magasin_id = str(magasin["_id"])
        self.role = utilisateur.get("role")
        self.moi = str(utilisateur["_id"])
        self.gerant = is_logistics_role(self.role)
        self.admin = self.role == "admin"
        # Ce que les ventes et retours de cet envoi rendent au stock du gérant,
        # et ce que le gérant rend au magasin.
        self.rendu, self.sorti, self.retours = {}, {}, set()
        self._references = {}

    # ------------------------------------------------------------ outils
    def droit(self, *cles):
        if not any(permissions_service.a_le_droit(self.utilisateur, cle, self.magasin) for cle in cles):
            raise LigneRefusee(DROITS)

    def exiger(self, condition):
        if not condition:
            raise LigneRefusee(DROITS)

    def ouvert(self, *dates):
        try:
            verifier_dates(self.magasin_id, *dates)
        except PeriodeVerrouillee:
            raise LigneRefusee(PERIODE)

    def _mes_caissiers(self, identifiant):
        if not identifiant or _texte(identifiant) == self.moi:
            return True
        compte = db.tables.users.find_one({"_id": ObjectId(_texte(identifiant))}) if ObjectId.is_valid(_texte(identifiant)) else None
        return bool(compte) and _texte(compte.get("gerant_id")) == self.moi

    def references(self, document):
        """Une fiche ne désigne jamais celle d'un autre magasin. Une fiche
        inconnue est acceptée : elle peut arriver juste après."""
        demandes = {(_REFERENCES[c], _texte(v)) for c, v in document.items() if c in _REFERENCES and v}
        for ligne in document.get("produits") or []:
            if isinstance(ligne, dict) and ligne.get("produit_id"):
                demandes.add(("produits", _texte(ligne["produit_id"])))
        for nom, identifiant in demandes:
            if (nom, identifiant) not in self._references:
                table = tables[nom]
                with db.connection() as connexion:
                    ligne = connexion.execute(table.select().with_only_columns(table.c.magasin_id)
                                              .where(table.c._id == identifiant)).first()
                self._references[nom, identifiant] = ligne is None or ligne[0] is None or str(ligne[0]) == self.magasin_id
            if not self._references[nom, identifiant]:
                raise LigneRefusee(AUTRE_MAGASIN)

    def preparer(self, lignes):
        """``lignes`` : (table, fiche du serveur ou None, fiche reçue) de tout l'envoi."""
        for nom, avant, recu in lignes:
            if nom == "retours_livraison":
                self.retours.add(_texte(recu.get("livraison_id")))
            if not self.gerant:
                continue
            if nom == "livraisons" and _texte(recu.get("livreur_id")) == self.moi:
                apres = {} if recu.get("deleted_at") else _quantites(recu.get("produits"))
                actuelles = {} if not avant or avant.get("deleted_at") else _quantites(avant.get("produits"))
                for produit, quantite in actuelles.items():
                    self.rendu[produit] = self.rendu.get(produit, 0) + max(0, quantite - apres.get(produit, 0))
            elif nom == "stocks_livreur" and avant and _texte(recu.get("livreur_id")) == self.moi:
                produit = _texte(recu.get("produit_id"))
                self.sorti[produit] = self.sorti.get(produit, 0) + max(0, (avant.get("quantite") or 0) - (recu.get("quantite") or 0))

    # ------------------------------------------------------------ contrôle
    def verifier(self, nom, avant, apres):
        """Lève LigneRefusee si ce compte ne peut pas passer de ``avant`` à ``apres``.

        ``avant`` None : création ; ``apres`` None : suppression définitive.
        """
        if self.gerant and nom in TABLES_RESPONSABLES:
            raise LigneRefusee(DROITS)
        document = apres if apres is not None else avant
        if apres is not None:
            self.references(apres)
        champs = {c for c in set(avant or {}) | set(apres or {})
                  if (avant or {}).get(c) != (apres or {}).get(c)} - TECHNIQUES
        if avant is not None and apres is not None and not champs:
            return
        regle = getattr(self, f"_{nom}", None)
        if regle:
            regle(avant, apres, champs, document)
        elif self.gerant:
            self.exiger(nom in ("connexions", "sync_deletions"))

    def _magasin(self, avant, apres, champs, _):
        self.exiger(not self.gerant and avant is not None and apres is not None)
        for champ in champs:
            if self.admin:
                break
            cle = _CHAMPS_MAGASIN.get(champ, "finances.parametres" if champ.startswith("compta_") else "magasin.modifier")
            self.exiger(cle is not None)
            self.droit(cle)

    def _categories(self, avant, _apres, _champs, _document):
        if avant is not None:
            self.droit("produits.modifier")

    _fournisseurs = _categories

    def _unites(self, _avant, _apres, _champs, _document):
        self.exiger(not self.gerant)

    def _produits(self, avant, apres, champs, _):
        if self.gerant:
            return self._produits_gerant(avant, apres, champs)
        if avant is None:
            return self.droit("produits.creer", "produits.importer", "stock.soldes")
        if apres is None:
            return self.droit("produits.supprimer")
        if "deleted_at" in champs:
            self.droit("produits.supprimer", *(() if apres.get("deleted_at") else ("produits.importer",)))
        if champs - _STOCK_ARTICLE - {"deleted_at"}:
            self.droit("produits.modifier", "produits.importer")

    def _produits_gerant(self, avant, apres, champs):
        """Le gérant vend son propre stock : l'article ne bouge que par ses lots et son historique."""
        self.exiger(avant is not None and apres is not None
                    and champs <= {"quantite", "lots", "prix_achat", "mouvements_stock", "etat"}
                    and ("prix_achat" not in champs or "lots" in champs))
        ajout = (apres.get("quantite") or 0) - (avant.get("quantite") or 0)
        self.exiger(0 <= ajout <= self.sorti.get(_texte(avant["_id"]), 0))
        if "lots" in champs and avant.get("lots") is None:
            self.exiger(all(lot.get("prix_unitaire") == float(avant.get("prix_achat") or 0) for lot in apres.get("lots") or []))
        elif "lots" in champs:
            nouveaux = {lot.get("id"): lot for lot in apres.get("lots") or []}
            self.exiger(nouveaux.keys() == {lot["id"] for lot in avant["lots"]})
            for ancien in avant["lots"]:
                lot = nouveaux[ancien["id"]]
                self.exiger({**lot, "quantite_restante": 0} == {**ancien, "quantite_restante": 0}
                            and 0 <= lot.get("quantite_restante", -1) <= ancien["quantite_initiale"] + 0.001)

    def _clients(self, avant, apres, champs, _):
        if apres is None or (avant is not None and "deleted_at" in champs):
            self.droit("clients.supprimer")

    def _approvisionnements(self, _avant, _apres, _champs, _document):
        self.droit("stock.approvisionner")

    def _stocks_livreur(self, avant, apres, _champs, document):
        if not self.gerant:
            return
        self.exiger(_texte(document.get("livreur_id")) == self.moi and apres is not None)
        ajout = (apres.get("quantite") or 0) - ((avant or {}).get("quantite") or 0)
        self.exiger(ajout <= self.rendu.get(_texte(document.get("produit_id")), 0))

    def _livraisons(self, avant, apres, champs, document):
        if self.gerant:
            for fiche in (avant, apres):
                self.exiger(fiche is None or (_texte(fiche.get("livreur_id")) == self.moi
                                              and self._mes_caissiers(fiche.get("caissier_id"))))
        if avant is None:
            return self._vente_ouverte(apres)
        if apres is None or "deleted_at" in champs:
            self.droit("ventes.annuler")
        if "abandon_reste" in champs and apres is not None:
            demande = (apres.get("abandon_reste") or {}).get("statut") == "en_attente"
            if demande and champs <= _DEMANDE_ABANDON | _REGLEMENT:
                return
            self.droit("ventes.abandon_reste")
        if apres is None or champs - _REGLEMENT:
            self._vente_ouverte(avant, apres)
            # Un retour de marchandise, ouvert à tous les vendeurs, change aussi les montants de la vente.
            if _texte(avant["_id"]) not in self.retours:
                self.droit("ventes.modifier", "ventes.abandon_reste", "ventes.annuler")

    def _vente_ouverte(self, *ventes):
        from services.compta_service import heure_locale
        for vente in ventes:
            if vente:
                self.ouvert(heure_locale(vente.get("date_livraison") or vente.get("created_at")))

    def _a_moi(self, avant, apres, _champs, _document):
        if self.gerant:
            self.exiger(apres is not None and all(f is None or _texte(f.get("livreur_id")) == self.moi for f in (avant, apres)))

    _retours_livraison = _ristournes = _a_moi

    def _sessions_caisse(self, avant, apres, _champs, _document):
        if self.gerant:
            self.exiger(apres is not None and all(f is None or self._mes_caissiers(f.get("caissier_id")) for f in (avant, apres)))

    def _numeros_serie(self, avant, apres, champs, _):
        if self.gerant:
            self.exiger(avant is not None and apres is not None and champs <= _VENTE_SERIE)

    def _dettes_ouverture(self, avant, apres, champs, _):
        if avant is not None and (apres is None or champs - _REGLEMENT_DETTE):
            self.droit("clients.dette_ouverture")

    def _charges(self, avant, apres, _champs, _document):
        self.ouvert(*(f.get(c) for f in (avant, apres) if f for c in ("date_charge", "date_paiement")))

    def _assets(self, avant, apres, _champs, _document):
        self.ouvert(*(f.get(c) for f in (avant, apres) if f for c in ("date_achat", "date_cession")))

    def _factures_fournisseurs(self, avant, apres, champs, _):
        if avant is None or apres is None or champs - _REGLEMENT_FACTURE:
            self.ouvert(*(f.get("date_facture") for f in (avant, apres) if f))
        if avant is not None and apres is not None:
            for liste in ("paiements", "avoirs"):
                connus = avant.get(liste) or []
                self.ouvert(*(e.get("date") for e in apres.get(liste) or [] if isinstance(e, dict) and e not in connus))

    def _clotures(self, _avant, _apres, _champs, _document):
        self.droit("finances.parametres")

    def _operations_datees(self, avant, apres, _champs, _document):
        self.droit("finances.parametres")
        self.ouvert(*(f.get("date_operation") for f in (avant, apres) if f))

    _operations_fiscales = _financements = _operations_datees

    def _connexions(self, _avant, apres, _champs, _document):
        self.exiger(apres is not None and apres.get("user_id"))
