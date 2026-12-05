"""Fiche d'un article pour le gérant et le caissier : détail, historique et numéros de série.

Chacun ne voit que le stock qu'il vend, sans prix d'achat ni coût de revient :

- gérant, et caissier rattaché à un gérant : le stock de la boutique du gérant
  et son historique (reçu du magasin, ventes, retours clients, annulations,
  rendu au magasin), compté du point de vue de la boutique ;
- caissier du magasin : le stock du magasin et son historique, plus les
  numéros de série de l'article (les gérants ne reçoivent pas encore
  d'articles suivis par numéro).
"""

from datetime import datetime, timedelta

from bson import ObjectId

from extensions import db
from services import numeros_serie_service
from services.rapport_service import facture, famille_mouvement
from utils.roles import is_logistics_role


class ErreurFiche(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.message, self.code = message, code


def _num(valeur):
    try:
        return float(valeur or 0)
    except (TypeError, ValueError):
        return 0.0


def _iso(valeur):
    if not isinstance(valeur, datetime):
        return valeur
    return valeur.isoformat() + ("Z" if valeur.tzinfo is None else "")


def _norm(texte):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", str(texte or "").lower().replace("_", " "))
                   if unicodedata.category(c) != "Mn").strip()


def gerant_de_la_boutique(user):
    """Gérant dont l'utilisateur vend le stock (lui-même pour un gérant), ou None (stock du magasin)."""
    if is_logistics_role(user.get("role")):
        return str(user["_id"])
    if user.get("role") == "caissier" and user.get("gerant_id"):
        return str(user["gerant_id"])
    return None


def _transfert_magasin(type_mouvement):
    """Mouvement entre le magasin et la boutique d'un gérant (remise, correction, retour au magasin)."""
    t = _norm(type_mouvement)
    return "approvisionnement" in t or t == "retour stock livreur"


def _libelle_boutique(type_mouvement, quantite):
    """Libellé d'un mouvement du point de vue de la boutique du gérant (quantité déjà dans ce sens)."""
    t = _norm(type_mouvement)
    if t == "retour stock livreur":
        return "Rendu au magasin"
    if "approvisionnement" in t:
        if "annulation" in t:
            return "Remise annulée par le magasin"
        if "modification" in t:
            return "Correction de la remise du magasin"
        if "restauration" in t:
            return "Remise restaurée par le magasin"
        return "Reçu du magasin" if quantite >= 0 else "Repris par le magasin"
    if "retour" in t:
        return "Retour client"
    if t == "vente caisse":
        return "Vente à la caisse"
    if "suppression" in t or "annulation" in t:
        return "Annulation de vente"
    if "reprise" in t:
        return "Reprise avant modification de vente"
    if "restauration" in t:
        return "Restauration de vente"
    if "modification" in t:
        return "Modification de vente"
    if "livraison" in t or "vente" in t:
        return "Vente"
    return famille_mouvement(type_mouvement, quantite)[1]


def _par(acteur, noms_admin):
    """Qui a fait le mouvement : le caissier, sinon le responsable (admin, manager), sinon le gérant.

    Une remise de stock porte le nom du gérant qui la reçoit : c'est l'admin qui l'a faite."""
    if not isinstance(acteur, dict):
        return None
    if acteur.get("caissier_nom"):
        return acteur["caissier_nom"]
    if acteur.get("admin_nom"):
        return acteur["admin_nom"]
    admin_id = str(acteur.get("admin_id") or "")
    if admin_id:
        if admin_id not in noms_admin:
            u = db.tables.users.find_one({"_id": ObjectId(admin_id)}) if ObjectId.is_valid(admin_id) else None
            noms_admin[admin_id] = " ".join(x for x in ((u or {}).get("first_name"), (u or {}).get("name")) if x).strip() or None
        if noms_admin[admin_id]:
            return noms_admin[admin_id]
    return acteur.get("livreur_nom") or acteur.get("manager_nom") or None


def _vente_de(acteur):
    if isinstance(acteur, dict):
        vid = acteur.get("livraison_id") or acteur.get("vente_id")
        if vid and ObjectId.is_valid(str(vid)):
            return str(vid)
    return None


def _historique(produit, gerant_id):
    """Mouvements visibles, du plus récent au plus ancien, sans prix d'achat."""
    lignes = []
    noms_admin = {}
    for m in produit.get("mouvements_stock") or []:
        acteur = m.get("acteur") if isinstance(m.get("acteur"), dict) else {}
        q = _num(m.get("quantite"))
        de_gerant = str(acteur.get("livreur_id") or "")
        if gerant_id:
            if de_gerant != gerant_id:
                continue
            # Une remise du magasin sort du magasin (-) mais entre dans la boutique (+).
            q = -q if _transfert_magasin(m.get("type")) else q
            libelle = _libelle_boutique(m.get("type"), q)
        else:
            # Stock du magasin : on ignore ce qui ne concerne que le stock d'un gérant.
            if de_gerant and not _transfert_magasin(m.get("type")):
                continue
            libelle = famille_mouvement(m.get("type"), q)[1]
            if de_gerant:
                nom = acteur.get("livreur_nom") or "un gérant"
                libelle = f"Remis au gérant {nom}" if q < 0 else f"Rendu par le gérant {nom}"
        par = _par(acteur, noms_admin)
        vente_id = _vente_de(acteur)
        lignes.append({
            "date": _iso(m.get("date")),
            "libelle": libelle,
            "quantite": q,
            "par": par,
            "client": acteur.get("client_nom") or None,
            "facture": facture(vente_id) if vente_id else None,
            "conditionnement": (m.get("conditionnement") or {}).get("nom") if isinstance(m.get("conditionnement"), dict) else None,
            "motif": m.get("motif") or None,
        })
    lignes.sort(key=lambda x: x["date"] or "", reverse=True)
    return lignes


def _numeros_serie(produit):
    """Numéros de série de l'article (stock du magasin), sans coût d'achat."""
    if not numeros_serie_service.est_suivi(produit):
        return None
    sortie = []
    for n in numeros_serie_service.lister(str(produit["magasin_id"]), produit_id=str(produit["_id"])):
        sortie.append({
            "numero_serie": n["numero_serie"],
            "statut": n["statut"],
            "statut_libelle": n["statut_libelle"],
            "date_entree": n.get("date_entree"),
            "date_sortie": n.get("date_sortie"),
            "historique": [{"date": e.get("date"), "libelle": e.get("libelle") or e.get("type"),
                            "par": e.get("par_nom"), "client": e.get("client_nom"), "motif": e.get("motif")}
                           for e in n.get("historique") or []],
        })
    ordre = {"en_stock": 0, "vendu": 1}
    return sorted(sortie, key=lambda n: (ordre.get(n["statut"], 2), n["numero_serie"] or ""))


def fiche(user, produit_id):
    if not ObjectId.is_valid(str(produit_id)):
        raise ErreurFiche("Article introuvable.", 404)
    produit = db.tables.produits.find_one({"_id": ObjectId(str(produit_id))})
    if not produit or produit.get("deleted_at") or str(produit.get("magasin_id")) != str(user.get("magasin_id")):
        raise ErreurFiche("Article introuvable.", 404)

    gerant_id = gerant_de_la_boutique(user)
    if gerant_id:
        ligne = db.tables.stocks_livreur.find_one({"livreur_id": ObjectId(gerant_id), "produit_id": produit["_id"]})
        a_bouge = any(str((m.get("acteur") or {}).get("livreur_id") or "") == gerant_id
                      for m in produit.get("mouvements_stock") or [] if isinstance(m.get("acteur"), dict))
        if not ligne and not a_bouge:
            raise ErreurFiche("Cet article n'est pas dans le stock de la boutique.", 404)
        stock = _num((ligne or {}).get("quantite"))
    else:
        stock = _num(produit.get("quantite"))

    historique = _historique(produit, gerant_id)
    depuis = (datetime.utcnow() - timedelta(days=30)).isoformat()
    ventes = [h for h in historique if h["libelle"].startswith("Vente")]
    cid = str(produit.get("categorie_id") or "")
    categorie = db.tables.categories.find_one({"_id": ObjectId(cid)}) if ObjectId.is_valid(cid) else None
    conditionnements = [{"nom": c.get("nom"), "facteur": c.get("facteur"), "prix": c.get("prix_conditionnement")}
                        for c in produit.get("conditionnements") or [] if isinstance(c, dict)]
    return {
        "id": str(produit["_id"]),
        "nom": produit.get("nom"),
        "description": produit.get("description"),
        "image": produit.get("image"),
        "unite": produit.get("unite"),
        "prix": _num(produit.get("prix")),
        "code_barre": produit.get("code_barre"),
        "categorie": (categorie or {}).get("nom"),
        "seuil_alerte": produit.get("seuil_alerte"),
        "date_peremption": _iso(produit.get("date_peremption")),
        "conditionnements": conditionnements,
        "portee": "boutique" if gerant_id else "magasin",
        "stock": stock,
        "valeur_vente": round(max(stock, 0) * _num(produit.get("prix")), 2),
        "chiffres": {
            "vendu_30_jours": -sum(h["quantite"] for h in ventes if (h["date"] or "") >= depuis),
            "derniere_vente": ventes[0]["date"] if ventes else None,
            "recu_total": sum(h["quantite"] for h in historique
                              if h["quantite"] > 0 and h["libelle"] in ("Reçu du magasin", "Approvisionnement")),
        },
        "historique": historique,
        "numeros_serie": None if gerant_id else _numeros_serie(produit),
    }
