"""Caisse : ventes au comptoir par un caissier, sessions de caisse et statistiques.

Règles métier
-------------
- Le caissier vend depuis le stock du MAGASIN, uniquement caisse ouverte.
- Le prix de la fiche produit s'applique toujours ; une remise n'est possible
  que si l'admin l'a autorisée (paramètres de caisse).
- Vente à crédit : seulement pour un client enregistré, jamais pour le client
  de passage.
- Le caissier peut annuler SA vente pendant DELAI_ANNULATION_MINUTES ; ensuite
  seul un admin ou un manager peut l'annuler.
- Fermeture de caisse : espèces attendues = fond de caisse + espèces reçues
  − espèces rendues ; l'écart avec le montant compté est enregistré.

Les montants sont lus sur les ventes (paiements, remboursements, annulations)
avec les mêmes règles que le rapport des encaissements (rapport_service).
Les dates sont enregistrées en UTC ; les périodes affichées sont locales.
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from bson import ObjectId

from models.caisse_session_model import CaisseSessionModel, FERMEE, OUVERTE
from models.client_model import ClientModel
from models.livraison_model import LivraisonModel
from models.magasin_model import MagasinModel
from models.produit_model import ProduitModel
from models.user_model import UserModel
from services.rapport_service import _date, facture, heure_locale
from utils.heure import maintenant as heure_magasin, vers_utc as _vers_utc_magasin

DELAI_ANNULATION_MINUTES = 15
MODES_PAIEMENT = ("cash", "om", "momo", "bancaire")
LIBELLES_MODES = {"cash": "Espèces", "om": "Orange Money", "momo": "MTN MoMo", "bancaire": "Banque / carte",
                  "credit_client": "Crédit client"}
_CANONIQUE = {"especes": "cash", "espèces": "cash", "cash": "cash", "om": "om", "momo": "momo",
              "bancaire": "bancaire", "virement": "bancaire", "carte": "bancaire", "credit_client": "credit_client"}


class ErreurCaisse(Exception):
    """Erreur métier renvoyée telle quelle au caissier."""

    def __init__(self, message, statut=400, **details):
        super().__init__(message)
        self.message, self.statut, self.details = message, statut, details


# --------------------------------------------------------------------------- utilitaires
def _num(valeur):
    try:
        return float(valeur or 0)
    except (TypeError, ValueError):
        return 0.0


def _arrondi(valeur):
    v = round(float(valeur or 0), 2)
    return int(v) if v == int(v) else v


def _mode(valeur):
    return _CANONIQUE.get(str(valeur or "cash").strip().lower(), "cash")


def _iso_utc(d):
    """Date UTC enregistrée → texte ISO avec « Z » (le navigateur l'affiche en heure locale)."""
    d = _date(d)
    return d.isoformat() + "Z" if d else None


def _vers_utc(locale):
    """Date locale (sans fuseau) → date UTC sans fuseau, comme en base."""
    return _vers_utc_magasin(locale)


def _nom(user):
    if not user:
        return "Utilisateur supprimé"
    return f"{(user.get('first_name') or '').strip()} {(user.get('name') or '').strip()}".strip() or user.get("email", "")


def _oid(valeur):
    return ObjectId(str(valeur)) if valeur and ObjectId.is_valid(str(valeur)) else None


def client_de_passage_id(magasin_id):
    return ClientModel.get_or_create_default_client(str(magasin_id))


# --------------------------------------------------------------------------- paramètres
def parametres_caisse(magasin, user=None):
    """Paramètres de caisse (valeurs par défaut si jamais réglés).

    ``annulation_autorisee`` : les caissiers peuvent annuler une vente dans les
    15 minutes (non par défaut). Pour un gérant, c'est SON choix pour ses
    caissiers ; pour un caissier, ce qui s'applique à lui ; sinon, le choix de
    l'admin pour les caissiers du magasin.
    """
    # Réglés dans Paramètres > Accès (droits « remises à la caisse » et « annuler une vente »).
    from services.permissions_service import a_le_droit, annulation_par_gerant, roles_du_droit
    from utils.roles import is_logistics_role

    role = (user or {}).get("role")
    if is_logistics_role(role):
        annulation = annulation_par_gerant(user["_id"])
    elif role == "caissier":
        annulation = a_le_droit(user, "ventes.annuler", magasin)
    else:
        annulation = "caissier" in roles_du_droit(magasin, "ventes.annuler")
    return {
        "remises_autorisees": "caissier" in roles_du_droit(magasin, "ventes.remises_caisse"),
        "annulation_autorisee": annulation,
        "delai_annulation_minutes": DELAI_ANNULATION_MINUTES,
    }


def _booleen(data, cle):
    if cle in (data or {}) and not isinstance(data[cle], bool):
        raise ErreurCaisse(f"Indiquez « {cle} » : vrai ou faux.")
    return (data or {}).get(cle)


def maj_parametres(magasin_id, data):
    """Réglages de l'admin pour les caissiers du magasin (remises, annulation dans les 15 minutes)."""
    remises, annulation = _booleen(data, "remises_autorisees"), _booleen(data, "annulation_autorisee")
    if remises is None and annulation is None:
        raise ErreurCaisse("Indiquez « remises_autorisees » ou « annulation_autorisee » : vrai ou faux.")
    from services.permissions_service import enregistrer
    changements = {}
    if remises is not None:
        changements["ventes.remises_caisse"] = {"caissier": remises}
    if annulation is not None:
        changements["ventes.annuler"] = {"caissier": annulation}
    magasin = MagasinModel.get_collection().find_one({"_id": ObjectId(str(magasin_id))})
    enregistrer(magasin, changements)
    return parametres_caisse(MagasinModel.get_collection().find_one({"_id": ObjectId(str(magasin_id))}))


def maj_parametres_boutique(gerant, data):
    """Choix du gérant pour SES caissiers : annuler une vente dans les 15 minutes, ou non."""
    annulation = _booleen(data, "annulation_autorisee")
    if annulation is None:
        raise ErreurCaisse("Indiquez « annulation_autorisee » : vrai ou faux.")
    reglages = dict(gerant.get("caisse_reglages") or {})
    reglages["annulation_autorisee"] = annulation
    UserModel.get_collection().update_one({"_id": ObjectId(str(gerant["_id"]))}, {"$set": {"caisse_reglages": reglages}})
    gerant = UserModel.get_collection().find_one({"_id": ObjectId(str(gerant["_id"]))})
    magasin = MagasinModel.get_collection().find_one({"_id": ObjectId(str(gerant["magasin_id"]))})
    return parametres_caisse(magasin, gerant)


# --------------------------------------------------------------------------- caissier d'un gérant
def gerant_de(user):
    """Gérant auquel ce caissier est rattaché (il vend alors le stock de sa
    boutique), ou None pour un caissier du magasin."""
    gid = (user or {}).get("gerant_id")
    return str(gid) if gid else None


def _ventes_de(caissier_id):
    """Ventes encaissées par ce caissier : sur le stock du magasin (livreur_id)
    ou sur celui de son gérant (caissier_id)."""
    oid = ObjectId(str(caissier_id))
    return {"$or": [{"livreur_id": oid}, {"caissier_id": oid}]}


# --------------------------------------------------------------------------- mouvements d'argent
def _mouvements(caissier_id, magasin_id, debut, fin, session_id=None):
    """Argent reçu et rendu PAR ce caissier entre debut et fin (UTC).

    - paiement à la vente : compté pour la session de la vente (ou, sans
      session, si la vente a été faite dans la période) ;
    - paiement complémentaire : compté s'il a été reçu par ce caissier dans
      la période ;
    - remboursement ou annulation : compté en sortie s'il a été rendu par ce
      caissier dans la période (sauf crédit sur le compte client : aucun
      argent ne sort de la caisse).
    """
    caissier = str(caissier_id)
    sid = str(session_id) if session_id else None
    entrees, sorties = defaultdict(float), defaultdict(float)
    operations = []
    quand = [{"created_at": {"$gte": debut}}, {"updated_at": {"$gte": debut}}, {"deleted_at": {"$gte": debut}}]
    if sid:
        quand.append({"session_caisse_id": ObjectId(sid)})
    query = {"magasin_id": ObjectId(str(magasin_id)), "$and": [_ventes_de(caissier), {"$or": quand}]}

    def dans_periode(quand):
        return quand is not None and debut <= quand <= fin

    def operation(vente, sens, mode, montant, quand, nature):
        operations.append({"vente_id": str(vente["_id"]), "facture": facture(vente["_id"]), "sens": sens,
                           "mode": mode, "mode_libelle": LIBELLES_MODES.get(mode, mode), "montant": _arrondi(montant),
                           "date": _iso_utc(quand), "nature": nature})

    for vente in LivraisonModel.get_collection().find(query):
        cree_le = _date(vente.get("created_at"))
        de_la_periode = (str(vente.get("session_caisse_id")) == sid) if sid else dans_periode(cree_le)
        paiements = vente.get("paiements") or []
        if not paiements and de_la_periode:
            recu = _num(vente.get("montant_paye")) + sum(_num(r.get("montant")) for r in vente.get("remboursements") or [])
            if recu > 0:
                paiements = [{"methode": vente.get("methode_paiement") or "cash", "montant": recu}]
        for p in paiements:
            montant = _num(p.get("montant")) + _num(p.get("surplus_credite"))
            if montant <= 0:
                continue
            if p.get("date"):
                quand = _date(p["date"])
                if str(p.get("par") or caissier) != caissier or not dans_periode(quand):
                    continue
                nature = "Paiement complémentaire"
            else:
                if not de_la_periode:
                    continue
                quand, nature = cree_le, "Paiement à la vente"
            mode = _mode(p.get("methode"))
            entrees[mode] += montant
            operation(vente, "entree", mode, montant, quand, nature)
        for r in vente.get("remboursements") or []:
            quand, montant, mode = _date(r.get("date")), _num(r.get("montant")), _mode(r.get("mode"))
            if str(r.get("par")) == caissier and dans_periode(quand) and montant > 0 and mode != "credit_client":
                sorties[mode] += montant
                operation(vente, "sortie", mode, montant, quand, "Remboursement")
        annulation = vente.get("annulation") or {}
        if vente.get("deleted_at") and str(annulation.get("par")) == caissier:
            quand, montant = _date(annulation.get("date")), _num(annulation.get("montant_rendu"))
            mode = _mode(annulation.get("mode"))
            if dans_periode(quand) and montant > 0 and mode != "credit_client":
                sorties[mode] += montant
                operation(vente, "sortie", mode, montant, quand, "Annulation de vente")

    operations.sort(key=lambda o: o["date"] or "")
    modes = [{
        "mode": m, "libelle": LIBELLES_MODES[m], "entrees": _arrondi(entrees[m]), "sorties": _arrondi(sorties[m]),
        "net": _arrondi(entrees[m] - sorties[m]),
    } for m in MODES_PAIEMENT if entrees[m] or sorties[m]]
    return {
        "modes": modes,
        "total_entrees": _arrondi(sum(entrees.values())),
        "total_sorties": _arrondi(sum(sorties.values())),
        "especes_entrees": _arrondi(entrees["cash"]),
        "especes_sorties": _arrondi(sorties["cash"]),
        "operations": operations,
    }


# --------------------------------------------------------------------------- sessions de caisse
def resume_session(session):
    """Chiffres de la session (en direct si elle est ouverte)."""
    debut = session["ouverte_le"]
    fin = session.get("fermee_le") or datetime.utcnow()
    argent = _mouvements(session["caissier_id"], session["magasin_id"], debut, fin, session["_id"])
    # magasin_id et livreur_id sont des colonnes indexées : seules les ventes du caissier sont lues.
    ventes = list(LivraisonModel.get_collection().find({"magasin_id": session["magasin_id"],
                                                        "session_caisse_id": session["_id"],
                                                        **_ventes_de(session["caissier_id"])}))
    valides = [v for v in ventes if not v.get("deleted_at")]
    ca = sum(_num(v.get("montant_produits", v.get("montant_total"))) for v in valides)
    credit = sum(max(_num(v.get("montant_total")) - _num(v.get("montant_paye")), 0) for v in valides)
    attendu = _num(session.get("fond_initial")) + argent["especes_entrees"] - argent["especes_sorties"]
    return {
        "ventes": len(valides),
        "annulations": len(ventes) - len(valides),
        "chiffre_affaires": _arrondi(ca),
        "articles": int(sum(_num(v.get("quantite")) for v in valides)),
        "panier_moyen": _arrondi(ca / len(valides)) if valides else 0,
        "credit_accorde": _arrondi(credit),
        "fond_initial": _arrondi(session.get("fond_initial")),
        "especes_attendues": _arrondi(attendu),
        **{k: argent[k] for k in ("modes", "total_entrees", "total_sorties", "especes_entrees", "especes_sorties")},
        "operations": argent["operations"][-50:],
    }


def serialiser_session(session, avec_resume=True, noms=None):
    noms = noms if noms is not None else {}

    def nom(uid):
        cle = str(uid or "")
        if cle and cle not in noms:
            noms[cle] = _nom(UserModel.get_user_by_id(cle))
        return noms.get(cle)

    donnees = {
        "id": str(session["_id"]),
        "caissier_id": str(session["caissier_id"]),
        "caissier": nom(session["caissier_id"]),
        "statut": session["statut"],
        "fond_initial": _arrondi(session.get("fond_initial")),
        "note_ouverture": session.get("note_ouverture"),
        "ouverte_le": _iso_utc(session.get("ouverte_le")),
        "fermee_le": _iso_utc(session.get("fermee_le")),
        "fermee_par": nom(session.get("fermee_par_id")) if session.get("fermee_par_id") else None,
        "fermee_par_caissier": str(session.get("fermee_par_id") or "") == str(session["caissier_id"]),
        "montant_compte": _arrondi(session["montant_compte"]) if session.get("montant_compte") is not None else None,
        "ecart": _arrondi(session["ecart"]) if session.get("ecart") is not None else None,
        "note_fermeture": session.get("note_fermeture"),
    }
    if avec_resume:
        donnees["resume"] = session.get("resume") if session["statut"] == FERMEE and session.get("resume") else resume_session(session)
    return donnees


def ouvrir_session(user, fond_initial, note=None):
    if CaisseSessionModel.session_ouverte(user["_id"]):
        raise ErreurCaisse("Votre caisse est déjà ouverte.", 409)
    fond = _num(fond_initial)
    if fond < 0:
        raise ErreurCaisse("Le fond de caisse ne peut pas être négatif.")
    return CaisseSessionModel.ouvrir(user["magasin_id"], user["_id"], fond, note)


def fermer_session(session, par_user, montant_compte, note=None):
    if session["statut"] != OUVERTE:
        raise ErreurCaisse("Cette caisse est déjà fermée.", 409)
    try:
        compte = float(montant_compte)
    except (TypeError, ValueError):
        raise ErreurCaisse("Indiquez le montant des espèces comptées dans la caisse.")
    if compte < 0:
        raise ErreurCaisse("Le montant compté ne peut pas être négatif.")
    if str(par_user["_id"]) != str(session["caissier_id"]) and not (note or "").strip():
        raise ErreurCaisse("Indiquez un motif pour fermer la caisse d'un caissier.")
    resume = resume_session(session)
    ecart = round(compte - resume["especes_attendues"], 2)
    ferme = CaisseSessionModel.fermer(session["_id"], par_user["_id"], compte, resume, ecart, note)
    if not ferme:
        raise ErreurCaisse("Cette caisse est déjà fermée.", 409)
    return ferme


def session_requise(user):
    session = CaisseSessionModel.session_ouverte(user["_id"])
    if not session:
        raise ErreurCaisse("Ouvrez votre caisse avant d'encaisser.", 409)
    return session


# --------------------------------------------------------------------------- catalogue et clients
def catalogue(magasin_id, gerant_id=None):
    """Produits vendables, par catégorie, SANS prix d'achat ni marge : ceux du
    magasin, ou ceux de la boutique du gérant pour un caissier qui lui est rattaché."""
    from models.categorie_model import CategorieModel
    from flask import request

    stock_gerant = None
    if gerant_id:
        from models.stock_livreur_model import StockLivreurModel
        stock_gerant = {str(l["produit_id"]): _num(l.get("quantite"))
                        for l in StockLivreurModel.get_collection().find({"livreur_id": ObjectId(gerant_id)})}

    categories, noms = {}, {}
    for p in ProduitModel.get_all_by_magasin(str(magasin_id)):
        if stock_gerant is not None:
            if str(p["_id"]) not in stock_gerant:
                continue
            p = {**p, "quantite": stock_gerant[str(p["_id"])]}
        cat_id = str(p.get("categorie_id") or "")
        if cat_id not in noms:
            cat = CategorieModel.get_categorie_by_id(cat_id) if ObjectId.is_valid(cat_id) else None
            noms[cat_id] = (cat or {}).get("nom") or "Sans catégorie"
        produit = {
            "id": str(p["_id"]),
            "nom": p.get("nom") or "Article",
            "prix": _num(p.get("prix")),
            "stock": _num(p.get("quantite")),
            "unite": p.get("unite") or "",
            "code_barre": p.get("code_barre") or None,
            "image": f"{request.host_url}uploads/images/{p['image']}" if p.get("image") else None,
            "conditionnements": [{
                "id": str(c.get("_id")), "nom": c.get("nom") or "Lot", "facteur": int(_num(c.get("facteur")) or 1),
                "prix": _num(c.get("prix_conditionnement")),
            } for c in p.get("conditionnements") or [] if _num(c.get("facteur")) >= 1 and _num(c.get("prix_conditionnement")) > 0],
        }
        categories.setdefault(cat_id, {"id": cat_id or None, "nom": noms[cat_id], "produits": []})["produits"].append(produit)
    liste = sorted(categories.values(), key=lambda c: (c["id"] is None, c["nom"].lower()))
    for c in liste:
        c["produits"].sort(key=lambda p: p["nom"].lower())
    return liste


def clients(magasin_id, recherche=None, limite=30):
    passage = client_de_passage_id(magasin_id)
    query = {"magasin_id": ObjectId(str(magasin_id)), "deleted_at": {"$exists": False}, "_id": {"$ne": ObjectId(passage)}}
    if recherche:
        import re
        motif = re.escape(recherche.strip())
        query["$or"] = [{"nom": {"$regex": motif, "$options": "i"}}, {"telephone": {"$regex": motif}}]
    resultat = ClientModel.get_collection().find(query).sort("nom", 1).limit(limite)
    return {
        "client_de_passage_id": passage,
        "clients": [{"id": str(c["_id"]), "nom": c.get("nom") or "Client", "telephone": c.get("telephone") or "",
                     "credit": _arrondi(c.get("montant_en_caisse"))} for c in resultat],
    }


# --------------------------------------------------------------------------- vente
def _preparer(data, user, parametres):
    """Données de vente nettoyées pour un caissier + (paiement complet exigé ?)."""
    data = data or {}
    produits = data.get("produits")
    if not isinstance(produits, list) or not produits:
        raise ErreurCaisse("Le panier est vide.")
    # Prix de la fiche produit imposé : un prix saisi est ignoré.
    produits = [{k: v for k, v in ligne.items() if k not in ("prix", "prix_conditionnement")} if isinstance(ligne, dict) else ligne
                for ligne in produits]

    passage = client_de_passage_id(user["magasin_id"])
    client_id = str(data.get("client_id") or "") or passage
    est_passage = client_id == passage

    reductions = data.get("reductions") or []
    if reductions and not parametres["remises_autorisees"]:
        raise ErreurCaisse("Les remises ne sont pas autorisées à la caisse. Demandez à un manager.", 403)

    statut = data.get("statut_paiement") or "payé"
    if statut not in ("payé", "partiellement payé", "non payé"):
        raise ErreurCaisse("Statut de paiement invalide.")
    paiements = []
    if statut != "non payé":
        for p in data.get("paiements") or []:
            mode = _mode((p or {}).get("methode"))
            if mode not in MODES_PAIEMENT:
                raise ErreurCaisse("Mode de paiement invalide.")
            montant = _num(p.get("montant"))
            if montant < 0:
                raise ErreurCaisse("Un montant encaissé ne peut pas être négatif.")
            if montant > 0:
                paiements.append({"methode": mode, "montant": round(montant, 2)})
        # Sans encaissement, seul l'argent du compte du client peut régler la vente
        # (déduit d'office à l'enregistrement).
        if not paiements:
            client = ClientModel.get_client_by_id(client_id) if not est_passage else None
            if _num((client or {}).get("montant_en_caisse")) <= 0:
                raise ErreurCaisse("Indiquez le montant encaissé et son mode de paiement.")
    if est_passage and statut != "payé":
        raise ErreurCaisse("Vente à crédit impossible pour un client de passage : choisissez un client enregistré.")

    propre = {
        "produits": produits,
        "client_id": client_id,
        "statut_paiement": statut,
        "paiements": paiements,
        # Toujours explicite : sans montant, le modèle considère la vente comme entièrement payée.
        "montant_paye": round(sum(p["montant"] for p in paiements), 2),
        "methode_paiement": paiements[0]["methode"] if paiements else "cash",
        "reductions": reductions,
        "appliquer_tva": bool(data.get("appliquer_tva")),
        "magasin_id": str(user["magasin_id"]),
        "manager_id": str(user["_id"]),
    }
    return propre, est_passage


def apercu(data, user):
    """Total calculé par le serveur pour le panier : la caisse affiche exactement ce qui sera facturé."""
    from services.livraison_service import construire_lignes_magasin
    from services.lignes_vente import valider_lignes_vente
    from services.reductions_service import appliquer_reductions
    from services.tva_service import decimales_magasin, tva_vente

    magasin = MagasinModel.get_magasin_by_id(str(user["magasin_id"]))
    parametres = parametres_caisse(magasin)
    data = dict(data or {})
    data.setdefault("statut_paiement", "payé")
    data["paiements"] = [{"methode": "cash", "montant": 1}]  # l'aperçu ne dépend pas de l'encaissement
    propre, _ = _preparer(data, user, parametres)
    erreur = valider_lignes_vente(propre["produits"])
    if erreur:
        raise ErreurCaisse(erreur[0], erreur[1])
    lignes, erreur = construire_lignes_magasin(propre["produits"])
    if erreur:
        raise ErreurCaisse(erreur[0]["error"], erreur[1])
    brut = round(sum(int(l["quantite"]) * float(l["prix"]) for l in lignes), 2)
    try:
        detail, total_reductions = appliquer_reductions(propre["reductions"], brut, decimales_magasin(propre["magasin_id"]))
        net = round(brut - total_reductions, 2)
        appliquer, taux, tva = tva_vente(propre, net)
    except ValueError as e:
        raise ErreurCaisse(str(e))
    total = round(net + tva, 2)
    client = ClientModel.get_client_by_id(propre["client_id"])
    credit = min(_num((client or {}).get("montant_en_caisse")), total)
    return {
        "montant_brut": _arrondi(brut), "reductions": detail, "total_reductions": _arrondi(total_reductions),
        "appliquer_tva": appliquer, "taux_tva": taux, "montant_tva": _arrondi(tva), "montant_total": _arrondi(total),
        "credit_client_utilise": _arrondi(credit), "a_encaisser": _arrondi(total - credit),
        "articles": int(sum(int(l["quantite"]) for l in lignes)),
    }


def vendre(data, user):
    """Vente au comptoir ; un même panier envoyé deux fois (coupure) n'est enregistré qu'une fois."""
    from services.cles_ventes import enregistrer_une_fois

    data = dict(data) if isinstance(data, dict) else {}
    resultat, statut = enregistrer_une_fois(
        data, user["_id"], user["magasin_id"], lambda: _creer_vente(data, user))
    if statut != 201:
        resultat = resultat if isinstance(resultat, dict) else {}
        erreur = resultat.get("error")
        if isinstance(erreur, dict):
            erreur = " ".join(str(m) for v in erreur.values() for m in (v if isinstance(v, list) else [v]))
        details = {"deja_enregistree": True} if resultat.get("deja_enregistree") else {}
        raise ErreurCaisse(erreur or "La vente n'a pas pu être enregistrée.", statut, **details)
    return serialiser_vente(LivraisonModel.get_livraison_by_id(resultat["livraison_id"]))


def _creer_vente(data, user):
    from services.livraison_service import creer_livraison_by_manager

    session = session_requise(user)
    magasin = MagasinModel.get_magasin_by_id(str(user["magasin_id"]))
    propre, est_passage = _preparer(data, user, parametres_caisse(magasin))
    gerant_id = gerant_de(user)
    if gerant_id:
        # Caissier d'un gérant : la vente sort du stock de la boutique du gérant
        # et reste à son nom ; la caissière est inscrite sur la vente.
        from services.livraison_service import creer_livraison
        propre.pop("manager_id", None)
        propre["livreur_id"] = gerant_id
        return creer_livraison(
            propre, vendeur_role="caissier", session_caisse_id=str(session["_id"]),
            caissier_id=str(user["_id"]), paiement_complet_requis=est_passage)
    return creer_livraison_by_manager(
        propre, vendeur_role="caissier", session_caisse_id=str(session["_id"]), paiement_complet_requis=est_passage)


def _vente_du_caissier(user, vente_id, inclure_annulees=False):
    vente = LivraisonModel.get_collection().find_one({"_id": _oid(vente_id)}) if _oid(vente_id) else None
    vendeur = str(vente.get("caissier_id") or vente.get("livreur_id")) if vente else None
    if (not vente or vendeur != str(user["_id"])
            or str(vente.get("magasin_id")) != str(user["magasin_id"])):
        raise ErreurCaisse("Vente introuvable.", 404)
    if vente.get("deleted_at") and not inclure_annulees:
        raise ErreurCaisse("Cette vente a été annulée.", 409)
    return vente


def limite_annulation(vente):
    cree_le = _date(vente.get("created_at"))
    return cree_le + timedelta(minutes=DELAI_ANNULATION_MINUTES) if cree_le else None


def serialiser_vente(vente, noms=None):
    from services.livraison_service import etat_vente

    noms = noms if noms is not None else {}
    client_id = str(vente.get("client_id") or "")
    if client_id not in noms:
        c = ClientModel.get_client_by_id(client_id) if ObjectId.is_valid(client_id) else None
        passage = not c or client_id == client_de_passage_id(vente["magasin_id"])
        noms[client_id] = {"id": client_id, "nom": "Client de passage" if passage else (c.get("nom") or "Client"),
                           "telephone": "" if passage else (c.get("telephone") or ""), "passage": passage}
    lignes = []
    for l in vente.get("produits") or []:
        quantite, prix = _num(l.get("quantite")), _num(l.get("prix"))
        ligne = {"produit_id": str(l.get("produit_id")), "nom": l.get("nom") or "Article", "quantite": _arrondi(quantite),
                 "prix_unitaire": _arrondi(prix), "total": _arrondi(quantite * prix)}
        if l.get("is_conditionne") and _num(l.get("facteur")) > 0:
            facteur = int(_num(l.get("facteur")))
            cond = ProduitModel.get_conditionnement_by_id(str(l.get("produit_id")), l.get("conditionnement_id"))
            ligne.update({"conditionnement": l.get("conditionnement_nom") or (cond or {}).get("nom") or "Lot", "facteur": facteur,
                          "quantite_conditionnement": _arrondi(quantite / facteur), "prix_conditionnement": _arrondi(prix * facteur)})
        if l.get("numeros_serie"):
            ligne["numeros_serie"] = list(l["numeros_serie"])
        lignes.append(ligne)
    limite = limite_annulation(vente)
    total, paye = _num(vente.get("montant_total")), _num(vente.get("montant_paye"))
    vendeur_id = str(vente.get("caissier_id") or vente.get("livreur_id") or "")
    if vendeur_id not in noms:
        noms[vendeur_id] = _nom(UserModel.get_user_by_id(vendeur_id)) if ObjectId.is_valid(vendeur_id) else ""
    # Délai d'annulation affiché seulement si le caissier a ce droit (refusé par défaut).
    cle_droit = ("peut_annuler", vendeur_id)
    if limite and cle_droit not in noms:
        from services.permissions_service import a_le_droit
        vendeur = UserModel.get_collection().find_one({"_id": ObjectId(vendeur_id)}) if ObjectId.is_valid(vendeur_id) else None
        noms[cle_droit] = bool(vendeur) and (vendeur.get("role") != "caissier" or a_le_droit(vendeur, "ventes.annuler"))
    if limite and not noms[cle_droit]:
        limite = None
    return {
        "id": str(vente["_id"]),
        "numero": facture(vente["_id"]),
        "date": _iso_utc(vente.get("created_at")),
        "client": noms[client_id],
        "vendeur": noms[vendeur_id],
        "lignes": lignes,
        "articles": int(_num(vente.get("quantite"))),
        "montant_brut": _arrondi(vente.get("montant_brut", vente.get("montant_produits"))),
        "reductions": vente.get("reductions") or [],
        "total_reductions": _arrondi(vente.get("total_reductions")),
        "montant_ht": _arrondi(vente.get("montant_produits", total)),
        "appliquer_tva": bool(vente.get("appliquer_tva")),
        "taux_tva": _num(vente.get("taux_tva")),
        "montant_tva": _arrondi(vente.get("montant_tva")),
        "montant_total": _arrondi(total),
        "montant_paye": _arrondi(paye),
        "credit_client_utilise": _arrondi(vente.get("montant_deduit_caisse")),
        "reste": _arrondi(max(total - paye, 0)),
        "statut_paiement": vente.get("statut_paiement"),
        "paiements": [{"mode": _mode(p.get("methode")), "libelle": LIBELLES_MODES.get(_mode(p.get("methode"))),
                       "montant": _arrondi(_num(p.get("montant"))), "date": _iso_utc(p.get("date")) if p.get("date") else None}
                      for p in vente.get("paiements") or [] if _num(p.get("montant")) > 0],
        "annulee": bool(vente.get("deleted_at")),
        "etat": etat_vente(vente),
        "annulation": vente.get("annulation"),
        "annulable_jusqua": _iso_utc(limite) if limite and not vente.get("deleted_at") and limite > datetime.utcnow() else None,
        "session_caisse_id": str(vente["session_caisse_id"]) if vente.get("session_caisse_id") else None,
    }


def annuler_vente(user, vente_id, data):
    from services.livraison_service import supprimer_livraison_service

    from services.permissions_service import a_le_droit

    if not a_le_droit(user, "ventes.annuler"):
        qui = "Votre gérant" if gerant_de(user) else "L'administrateur"
        raise ErreurCaisse(f"{qui} n'autorise pas l'annulation des ventes à la caisse : demandez-lui d'annuler "
                           "cette vente ou d'activer ce droit.", 403)
    vente = _vente_du_caissier(user, vente_id)
    limite = limite_annulation(vente)
    if not limite or datetime.utcnow() > limite:
        raise ErreurCaisse(f"Le délai de {DELAI_ANNULATION_MINUTES} minutes est dépassé : seul un manager ou un "
                           "administrateur peut annuler cette vente.", 403)
    session_requise(user)
    donnees = dict(data or {})
    if not str(donnees.get("motif") or "").strip():
        raise ErreurCaisse("Indiquez le motif de l'annulation.")
    resultat, statut = supprimer_livraison_service(str(vente["_id"]), donnees, str(user["_id"]))
    if statut != 200:
        raise ErreurCaisse(resultat.get("error") or "L'annulation a échoué.", statut)
    return resultat


def ajouter_paiement(user, vente_id, montant, methode):
    from services.livraison_service import ajouter_paiement_service

    vente = _vente_du_caissier(user, vente_id)
    session_requise(user)
    if _mode(methode) not in MODES_PAIEMENT:
        raise ErreurCaisse("Mode de paiement invalide.")
    try:
        montant = float(montant)
    except (TypeError, ValueError):
        raise ErreurCaisse("Montant invalide.")
    reste = max(_num(vente.get("montant_total")) - _num(vente.get("montant_paye")), 0)
    if montant <= 0:
        raise ErreurCaisse("Le montant doit être positif.")
    if montant > reste + 0.01:
        raise ErreurCaisse("Le montant dépasse ce qui reste à payer : inscrivez la somme gardée, pas la somme reçue.")
    resultat, statut = ajouter_paiement_service(str(vente["_id"]), montant, methode=_mode(methode), par=str(user["_id"]))
    if statut != 200:
        raise ErreurCaisse(resultat.get("error") or resultat.get("message") or "Le paiement n'a pas pu être enregistré.", statut)
    return serialiser_vente(LivraisonModel.get_livraison_by_id(str(vente["_id"])))


# --------------------------------------------------------------------------- historique et statistiques
MOIS_COURTS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]


def fenetre(periode="jour", debut=None, fin=None, annee=None):
    """(début, fin) LOCAUX de la période et de la période précédente de même durée.

    periode="annee" : l'année ``annee`` (l'année en cours par défaut), comparée
    à l'année précédente entière."""
    maintenant = heure_magasin()
    if periode == "annee":
        try:
            a = int(annee) if annee else maintenant.year
        except (TypeError, ValueError):
            a = maintenant.year
        a = min(max(a, 2000), maintenant.year)
        d = datetime(a, 1, 1)
        f = datetime(a, 12, 31, 23, 59, 59)
        return periode, d, f, datetime(a - 1, 1, 1), datetime(a - 1, 12, 31, 23, 59, 59)
    if periode == "personnalisee" and debut:
        d = (_date(debut) or maintenant).replace(hour=0, minute=0, second=0, microsecond=0)
        f = (_date(fin) or d).replace(hour=23, minute=59, second=59, microsecond=0)
        if f < d:
            d, f = f.replace(hour=0, minute=0, second=0), d.replace(hour=23, minute=59, second=59)
    elif periode == "semaine":
        d = (maintenant - timedelta(days=maintenant.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        f = d + timedelta(days=7) - timedelta(seconds=1)
    elif periode == "mois":
        d = maintenant.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        f = (d.replace(year=d.year + 1, month=1) if d.month == 12 else d.replace(month=d.month + 1)) - timedelta(seconds=1)
    else:
        periode = "jour"
        d = maintenant.replace(hour=0, minute=0, second=0, microsecond=0)
        f = d + timedelta(days=1) - timedelta(seconds=1)
    duree = f - d + timedelta(seconds=1)
    return periode, d, f, d - duree, d - timedelta(seconds=1)


def _annees_de_vente(caissier):
    premiere = LivraisonModel.get_collection().find_one(
        {"magasin_id": ObjectId(str(caissier["magasin_id"])), **_ventes_de(caissier["_id"])}, sort=[("created_at", 1)])
    maintenant = heure_magasin().year
    debut = heure_locale(premiere["created_at"]).year if premiere and premiere.get("created_at") else maintenant
    return list(range(maintenant, min(debut, maintenant) - 1, -1))


def _ventes_periode(caissier_id, magasin_id, d_local, f_local, annulees=False):
    query = {"magasin_id": ObjectId(str(magasin_id)), **_ventes_de(caissier_id),
             "created_at": {"$gte": _vers_utc(d_local), "$lte": _vers_utc(f_local)}}
    if not annulees:
        query["deleted_at"] = {"$exists": False}
    return list(LivraisonModel.get_collection().find(query).sort("created_at", -1))


def _kpis(ventes):
    ca = sum(_num(v.get("montant_produits", v.get("montant_total"))) for v in ventes)
    return {"chiffre_affaires": _arrondi(ca), "ventes": len(ventes),
            "articles": int(sum(_num(v.get("quantite")) for v in ventes)),
            "panier_moyen": _arrondi(ca / len(ventes)) if ventes else 0}


def _variation(actuel, precedent):
    if not precedent:
        return None
    return round((actuel - precedent) / precedent * 100, 1)


def historique(user, periode="jour", debut=None, fin=None, statut=None, recherche=None):
    periode, d, f, _, _ = fenetre(periode, debut, fin)
    ventes = _ventes_periode(user["_id"], user["magasin_id"], d, f, annulees=True)
    noms = {}
    liste = [serialiser_vente(v, noms) for v in ventes]
    if statut == "annulee":
        liste = [v for v in liste if v["annulee"]]
    elif statut == "credit":
        liste = [v for v in liste if not v["annulee"] and v["reste"] > 0]
    elif statut == "payee":
        liste = [v for v in liste if not v["annulee"] and v["reste"] <= 0]
    if recherche:
        r = recherche.strip().lower()
        liste = [v for v in liste if r in v["numero"].lower() or r in v["client"]["nom"].lower()
                 or any(r in l["nom"].lower() for l in v["lignes"])]
    valides = [v for v in liste if not v["annulee"]]
    return {
        "periode": {"type": periode, "debut": d.isoformat(), "fin": f.isoformat()},
        "totaux": {"ventes": len(valides), "chiffre_affaires": _arrondi(sum(_num(v["montant_ht"]) for v in valides)),
                   "encaisse": _arrondi(sum(_num(v["montant_paye"]) for v in valides)),
                   "reste": _arrondi(sum(_num(v["reste"]) for v in valides)), "annulees": len(liste) - len(valides)},
        "ventes": liste,
    }


def statistiques(caissier, periode="jour", debut=None, fin=None, annee=None):
    """Statistiques personnelles d'un caissier (aucune marge ni prix d'achat)."""
    periode, d, f, dp, fp = fenetre(periode, debut, fin, annee)
    ventes = _ventes_periode(caissier["_id"], caissier["magasin_id"], d, f)
    precedentes = _ventes_periode(caissier["_id"], caissier["magasin_id"], dp, fp)
    kpis, avant = _kpis(ventes), _kpis(precedentes)
    argent = _mouvements(caissier["_id"], caissier["magasin_id"], _vers_utc(d), _vers_utc(f))
    annulees = LivraisonModel.get_collection().count_documents({
        **_ventes_de(caissier["_id"]), "deleted_at": {"$exists": True},
        "created_at": {"$gte": _vers_utc(d), "$lte": _vers_utc(f)}})

    # Série : par heure pour une journée, par mois pour une année, sinon par jour.
    par_heure = (f - d) <= timedelta(days=1)
    par_mois = periode == "annee"
    serie = defaultdict(lambda: {"chiffre_affaires": 0.0, "ventes": 0})
    produits = defaultdict(lambda: {"nom": "", "quantite": 0.0, "chiffre_affaires": 0.0})
    for v in ventes:
        quand = heure_locale(v.get("created_at"))
        cle = quand.strftime("%H") if par_heure else quand.strftime("%Y-%m") if par_mois else quand.strftime("%Y-%m-%d")
        serie[cle]["chiffre_affaires"] += _num(v.get("montant_produits", v.get("montant_total")))
        serie[cle]["ventes"] += 1
        for l in v.get("produits") or []:
            p = produits[str(l.get("produit_id"))]
            p["nom"] = l.get("nom") or p["nom"] or "Article"
            p["quantite"] += _num(l.get("quantite"))
            p["chiffre_affaires"] += _num(l.get("quantite")) * _num(l.get("prix"))
    if par_mois:
        points = [{"cle": f"{d.year}-{m:02d}", "libelle": MOIS_COURTS[m - 1], **serie[f"{d.year}-{m:02d}"]}
                  for m in range(1, 13)]
    elif par_heure:
        heures = [int(k) for k in serie] or [d.hour]
        points = [{"cle": f"{h:02d}", "libelle": f"{h:02d} h", **serie[f"{h:02d}"]}
                  for h in range(min(heures + [8]), max(heures + [18]) + 1)]
    else:
        points, jour = [], d
        while jour <= f:
            cle = jour.strftime("%Y-%m-%d")
            points.append({"cle": cle, "libelle": jour.strftime("%d/%m"), **serie[cle]})
            jour += timedelta(days=1)
    for p in points:
        p["chiffre_affaires"] = _arrondi(p["chiffre_affaires"])

    # Crédits en cours sur SES ventes (toutes périodes) : clients à relancer.
    dettes = defaultdict(float)
    for v in LivraisonModel.get_collection().find({**_ventes_de(caissier["_id"]),
                                                   "deleted_at": {"$exists": False},
                                                   "statut_paiement": {"$ne": "payé"}}):
        reste = _num(v.get("montant_total")) - _num(v.get("montant_paye"))
        if reste > 0.009:
            dettes[str(v.get("client_id"))] += reste
    noms_clients = {str(c["_id"]): c.get("nom") or "Client" for c in ClientModel.get_collection().find(
        {"_id": {"$in": [ObjectId(c) for c in dettes if ObjectId.is_valid(c)]}})} if dettes else {}

    return {
        "periode": {"type": periode, "debut": d.isoformat(), "fin": f.isoformat()},
        "kpis": {
            **kpis,
            "encaisse": argent["total_entrees"],
            "rendu": argent["total_sorties"],
            "annulations": annulees,
            "variations": {k: _variation(kpis[k], avant[k]) for k in ("chiffre_affaires", "ventes", "panier_moyen")},
        },
        "modes": argent["modes"],
        "serie": {"granularite": "mois" if par_mois else "heure" if par_heure else "jour", "points": points},
        # Années où le caissier a vendu (filtre « Année »), de la plus récente à la plus ancienne.
        "annees": _annees_de_vente(caissier),
        "top_produits": sorted(({"produit_id": k, **{**p, "quantite": _arrondi(p["quantite"]),
                                                       "chiffre_affaires": _arrondi(p["chiffre_affaires"])}}
                                for k, p in produits.items()), key=lambda p: p["chiffre_affaires"], reverse=True)[:8],
        "credits": {
            "total": _arrondi(sum(dettes.values())),
            "clients": sorted(({"client_id": c, "nom": noms_clients.get(c, "Client"), "reste": _arrondi(r)}
                               for c, r in dettes.items()), key=lambda x: x["reste"], reverse=True)[:8],
        },
    }


# --------------------------------------------------------------------------- vue admin / manager
def caissiers_du_magasin(magasin_id, gerant_id=None):
    """Caissiers du magasin (ceux d'un gérant si gerant_id est donné) avec l'état
    de leur caisse et leurs chiffres du jour."""
    _, d, f, _, _ = fenetre("jour")
    resultat = []
    query = {"magasin_id": ObjectId(str(magasin_id)), "role": "caissier"}
    if gerant_id:
        query["gerant_id"] = ObjectId(str(gerant_id))
    for u in UserModel.get_collection().find(query).sort("first_name", 1):
        session = CaisseSessionModel.session_ouverte(u["_id"])
        jour = _kpis(_ventes_periode(u["_id"], magasin_id, d, f))
        resultat.append({
            "id": str(u["_id"]), "nom": _nom(u), "email": u.get("email"), "actif": bool(u.get("is_active")),
            "telephone": u.get("telephone"),
            "gerant_id": str(u["gerant_id"]) if u.get("gerant_id") else None,
            # Boutique du gérant : l'admin voit quel stock ce caissier vend.
            "gerant_nom": _nom(UserModel.get_user_by_id(str(u["gerant_id"]))) if u.get("gerant_id") else None,
            "session": serialiser_session(session) if session else None,
            "aujourdhui": jour,
        })
    return resultat


def fiche_caissier(caissier):
    """Identité et activité d'un caissier, pour l'admin, le manager ou son gérant (sans coûts d'achat)."""
    from models.connexion_model import ConnexionModel

    _, d, f, _, _ = fenetre("jour")
    session = CaisseSessionModel.session_ouverte(caissier["_id"])
    toutes = list(LivraisonModel.get_collection().find({"magasin_id": ObjectId(str(caissier["magasin_id"])),
                                                         **_ventes_de(caissier["_id"])}))
    valides = [v for v in toutes if not v.get("deleted_at")]
    dates = [v["created_at"] for v in valides if v.get("created_at")]
    connexion = next(iter(ConnexionModel.get_collection().find({"user_id": {"$in": [str(caissier["_id"]), caissier["_id"]]}})
                          .sort("timestamp", -1).limit(1)), None)
    sessions = CaisseSessionModel.lister(caissier["magasin_id"], str(caissier["_id"]), "fermee", None, None)
    ecarts = [_num(s.get("ecart")) for s in sessions if s.get("ecart") is not None]
    gerant = UserModel.get_user_by_id(str(caissier["gerant_id"])) if caissier.get("gerant_id") else None
    return {
        "id": str(caissier["_id"]),
        "nom": _nom(caissier),
        "prenom": caissier.get("first_name"),
        "nom_famille": caissier.get("name"),
        "email": caissier.get("email"),
        "telephone": caissier.get("telephone"),
        "sexe": caissier.get("sexe"),
        "actif": bool(caissier.get("is_active")),
        "cree_le": _iso_utc(caissier.get("created_at")),
        "derniere_connexion": _iso_utc(connexion.get("timestamp")) if connexion else None,
        "gerant": {"id": str(gerant["_id"]), "nom": _nom(gerant)} if gerant else None,
        "session": serialiser_session(session) if session else None,
        "aujourdhui": _kpis(_ventes_periode(caissier["_id"], caissier["magasin_id"], d, f)),
        "depuis_creation": {
            **_kpis(valides),
            "encaisse": _arrondi(sum(_num(v.get("montant_paye")) for v in valides)),
            "reste_du": _arrondi(sum(max(_num(v.get("montant_total")) - _num(v.get("montant_paye")), 0) for v in valides)),
            "annulations": len(toutes) - len(valides),
            "premiere_vente": _iso_utc(min(dates)) if dates else None,
            "derniere_vente": _iso_utc(max(dates)) if dates else None,
            "sessions_fermees": len(sessions),
            "sessions_avec_ecart": sum(1 for e in ecarts if abs(e) >= 1),
            "ecart_total": _arrondi(sum(ecarts)),
        },
    }
