"""Recherche globale de la barre « Rechercher… » de l'en-tête.

Une seule saisie interroge ce qui compte au quotidien dans un magasin :

- les **articles** (nom, code-barre), avec leur stock et leur prix de vente ;
- les **clients** (nom, téléphone, email), avec leur dette et leur avance ;
- les **ventes** (numéro « #6B05D69C », référence de facture « FAC-… », ou nom
  et téléphone du client), avec le montant et le reste à payer ;
- les **fournisseurs** (nom, téléphone, email).

Chacun ne trouve que ce qu'il voit déjà dans ses écrans :

- administrateur et manager : tout le magasin ;
- gérant : le stock et les ventes de SA boutique (ventes de ses caissiers
  comprises) et SES clients (ceux à qui sa boutique a vendu, comme dans son
  écran « Clients ») ;
- caissier : le stock qu'il vend (magasin, ou boutique de son gérant) et SES
  ventes ; ni clients, ni fournisseurs, ni coût d'achat.

La comparaison ignore les majuscules et les accents (« eau minerale » trouve
« Eau minérale 1,5 L ») ; tous les mots tapés doivent être présents.
"""

import re
import unicodedata

from bson import ObjectId

from models.client_model import ClientModel
from models.livraison_model import LivraisonModel
from models.produit_model import ProduitModel

LONGUEUR_MIN = 2
LONGUEUR_MAX = 60
PAR_GROUPE = 5


def normaliser(texte):
    """Minuscules, sans accents ni espaces superflus."""
    t = unicodedata.normalize("NFD", str(texte or ""))
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", t).strip().lower()


def _chiffres(texte):
    return re.sub(r"\D", "", str(texte or ""))


def _correspond(mots, *champs):
    """Tous les mots de la recherche figurent dans au moins un des champs."""
    meule = " ".join(normaliser(c) for c in champs if c)
    return bool(mots) and all(m in meule for m in mots)


def _telephone_correspond(saisie, telephone):
    """« 671223344 », « +237 6 71 22 33 44 » ou « 6712 » trouvent le même numéro."""
    s, t = _chiffres(saisie), _chiffres(telephone)
    return len(s) >= 4 and bool(t) and s in t


def _num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _oid(v):
    return v if isinstance(v, ObjectId) else ObjectId(str(v))


def _role(user):
    r = (user or {}).get("role")
    return "gerant" if r == "livreur" else r


# --------------------------------------------------------------------------- articles
def _categories(magasin_id):
    from extensions import db
    return {str(c["_id"]): c.get("nom") for c in db.tables.categories.find({"magasin_id": _oid(magasin_id)})}


def _articles_magasin(magasin_id, mots, saisie):
    cats = _categories(magasin_id)
    trouves = []
    for p in ProduitModel.get_collection().find({"magasin_id": _oid(magasin_id), "deleted_at": {"$exists": False}}):
        codes = [p.get("code_barre")] + [c.get("code_barre") for c in (p.get("conditionnements") or [])]
        par_code = any(c and str(c).startswith(saisie.strip()) for c in codes) and len(saisie.strip()) >= 4
        if par_code or _correspond(mots, p.get("nom"), p.get("reference_fournisseur")):
            trouves.append((p, _num(p.get("quantite"))))
    trouves.sort(key=lambda x: (x[1] <= 0, normaliser(x[0].get("nom"))))
    return [{
        "id": str(p["_id"]), "nom": p.get("nom"), "categorie": cats.get(str(p.get("categorie_id"))),
        "stock": stock, "unite": p.get("unite"), "prix": _num(p.get("prix")), "code_barre": p.get("code_barre"),
    } for p, stock in trouves[:PAR_GROUPE]], len(trouves)


def _articles_boutique(gerant_id, magasin_id, mots, saisie):
    """Stock de la boutique d'un gérant (stocks_livreur), avec les fiches articles."""
    from extensions import db
    lignes = {str(s["produit_id"]): _num(s.get("quantite"))
              for s in db.tables.stocks_livreur.find({"livreur_id": _oid(gerant_id)}) if s.get("produit_id")}
    if not lignes:
        return [], 0
    cats = _categories(magasin_id)
    trouves = []
    for p in ProduitModel.get_collection().find({"_id": {"$in": [ObjectId(i) for i in lignes]},
                                                 "deleted_at": {"$exists": False}}):
        codes = [p.get("code_barre")] + [c.get("code_barre") for c in (p.get("conditionnements") or [])]
        par_code = any(c and str(c).startswith(saisie.strip()) for c in codes) and len(saisie.strip()) >= 4
        if par_code or _correspond(mots, p.get("nom")):
            trouves.append((p, lignes.get(str(p["_id"]), 0)))
    trouves.sort(key=lambda x: (x[1] <= 0, normaliser(x[0].get("nom"))))
    return [{
        "id": str(p["_id"]), "nom": p.get("nom"), "categorie": cats.get(str(p.get("categorie_id"))),
        "stock": stock, "unite": p.get("unite"), "prix": _num(p.get("prix")), "code_barre": p.get("code_barre"),
    } for p, stock in trouves[:PAR_GROUPE]], len(trouves)


# --------------------------------------------------------------------------- clients
def _clients_correspondants(magasin_id, mots, saisie):
    resultat = []
    for c in ClientModel.get_collection().find({"magasin_id": _oid(magasin_id), "deleted_at": {"$exists": False}}):
        if _correspond(mots, c.get("nom"), c.get("email"), c.get("quartier"), c.get("ville")) \
                or _telephone_correspond(saisie, c.get("telephone")):
            resultat.append(c)
    return resultat


def _clients(magasin_id, trouves):
    from services.client_service import dette_client
    lignes = []
    for c in sorted(trouves, key=lambda c: normaliser(c.get("nom")))[:PAR_GROUPE]:
        lignes.append({
            "id": str(c["_id"]), "nom": c.get("nom"), "telephone": c.get("telephone"),
            "quartier": c.get("quartier"), "ville": c.get("ville"),
            "dette": dette_client(c["_id"], magasin_id), "solde": _num(c.get("montant_en_caisse")),
        })
    return lignes


# --------------------------------------------------------------------------- ventes
_MOTIF_NUMERO = re.compile(r"^(?:#|fac-?)?\s*([0-9a-f]{4,24})$", re.I)


def _ventes(user, role, magasin_id, saisie, clients):
    """Ventes du périmètre : par numéro (#…, FAC-…) ou par client trouvé."""
    requete = {"magasin_id": _oid(magasin_id), "deleted_at": {"$exists": False}}
    if role == "gerant":
        requete["livreur_id"] = _oid(user["_id"])
    elif role == "caissier":
        moi = _oid(user["_id"])
        requete["$or"] = [{"livreur_id": moi}, {"caissier_id": moi}]

    numero = _MOTIF_NUMERO.match(saisie.strip().replace(" ", ""))
    numero = numero.group(1).lower() if numero else None
    par_client = {str(c["_id"]): c for c in clients}
    if not numero and not par_client:
        return [], 0

    trouvees = []
    for v in LivraisonModel.get_collection().find(requete):
        ident = str(v["_id"])
        if (numero and (ident.startswith(numero) or ident.endswith(numero))) or str(v.get("client_id")) in par_client:
            trouvees.append(v)
    trouvees.sort(key=lambda v: v.get("created_at") or v.get("date_commande") or 0, reverse=True)

    noms = {i: c.get("nom") for i, c in par_client.items()}
    manquants = [v.get("client_id") for v in trouvees[:PAR_GROUPE] if v.get("client_id") and str(v["client_id"]) not in noms]
    if manquants:
        for c in ClientModel.get_collection().find({"_id": {"$in": manquants}}):
            noms[str(c["_id"])] = c.get("nom")
    lignes = []
    for v in trouvees[:PAR_GROUPE]:
        date = v.get("created_at") or v.get("date_commande")
        lignes.append({
            "id": str(v["_id"]), "numero": "#" + str(v["_id"])[:8].upper(),
            "facture": "FAC-" + str(v["_id"])[-8:].upper(),
            "client": noms.get(str(v.get("client_id"))) or "Client divers",
            "montant": _num(v.get("montant_total")),
            "reste": round(max(_num(v.get("montant_total")) - _num(v.get("montant_paye")), 0), 2),
            "statut_paiement": v.get("statut_paiement"),
            "date": date.isoformat() + "Z" if hasattr(date, "isoformat") else date,
        })
    return lignes, len(trouvees)


# --------------------------------------------------------------------------- fournisseurs
def _fournisseurs(magasin_id, mots, saisie):
    from extensions import db
    trouves = [f for f in db.tables.fournisseurs.find({"magasin_id": {"$in": [_oid(magasin_id), str(magasin_id)]}})
               if _correspond(mots, f.get("nom"), f.get("email"), f.get("ville"))
               or _telephone_correspond(saisie, f.get("telephone"))]
    trouves.sort(key=lambda f: normaliser(f.get("nom")))
    return [{"id": str(f["_id"]), "nom": f.get("nom"), "telephone": f.get("telephone"), "ville": f.get("ville")}
            for f in trouves[:PAR_GROUPE]], len(trouves)


# --------------------------------------------------------------------------- point d'entrée
class RechercheInvalide(ValueError):
    pass


def rechercher(user, saisie):
    saisie = str(saisie or "").strip()[:LONGUEUR_MAX]
    if len(saisie) < LONGUEUR_MIN:
        raise RechercheInvalide(f"Tapez au moins {LONGUEUR_MIN} caractères.")
    role = _role(user)
    magasin_id = user.get("magasin_id")
    if not magasin_id or role not in ("admin", "manager", "gerant", "caissier"):
        raise RechercheInvalide("Recherche indisponible pour ce compte.")
    mots = normaliser(saisie).replace("#", "").split()

    resultat = {"recherche": saisie, "articles": [], "clients": [], "ventes": [], "fournisseurs": [], "totaux": {}}

    # Articles : le stock que la personne vend.
    if role == "gerant":
        articles, n = _articles_boutique(user["_id"], magasin_id, mots, saisie)
    elif role == "caissier":
        from services.caisse_service import gerant_de
        gerant = gerant_de(user)
        articles, n = (_articles_boutique(gerant, magasin_id, mots, saisie) if gerant
                       else _articles_magasin(magasin_id, mots, saisie))
    else:
        articles, n = _articles_magasin(magasin_id, mots, saisie)
    resultat["articles"], resultat["totaux"]["articles"] = articles, n

    # Clients (pas pour le caissier) et ventes de ces clients. Le gérant ne voit
    # que les clients de sa boutique, comme dans son écran « Clients ».
    clients = _clients_correspondants(magasin_id, mots, saisie)
    if role == "gerant":
        les_siens = {str(v.get("client_id")) for v in LivraisonModel.get_collection().find(
            {"livreur_id": _oid(user["_id"]), "deleted_at": {"$exists": False}}) if v.get("client_id")}
        clients = [c for c in clients if str(c["_id"]) in les_siens]
    if role != "caissier":
        resultat["clients"], resultat["totaux"]["clients"] = _clients(magasin_id, clients), len(clients)
    resultat["ventes"], resultat["totaux"]["ventes"] = _ventes(user, role, magasin_id, saisie, clients)

    if role in ("admin", "manager"):
        resultat["fournisseurs"], resultat["totaux"]["fournisseurs"] = _fournisseurs(magasin_id, mots, saisie)
    return resultat
