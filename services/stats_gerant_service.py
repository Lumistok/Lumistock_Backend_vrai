"""Tableau de bord du gérant (sous-magasin).

Même format que la vue d'ensemble de l'admin (``stats_admin_service``) pour
que les deux rôles partagent l'écran, mais limité à SES ventes, SES clients
et SON stock. Le gérant ne voit pas les coûts d'achat : pas de marge ni de
résultat (renvoyés à 0, l'écran les masque), et la valeur du stock est
calculée au prix de vente.
"""

from collections import Counter, defaultdict
from datetime import datetime, time, timedelta

from bson import ObjectId

from extensions import db
from models.client_model import est_nom_client_par_defaut
from models.magasin_model import MagasinModel
from services.rapport_service import _ventes_du_magasin, rapport_encaissements
from services.stats_admin_service import (
    DELAI_CREANCE_EN_RETARD, PERIODES, STATUTS_PAIEMENT,
    _arrondi, _clients, _date_vente, _debut_periode, _granularite, _iso, _num, _suivante, _variation,
)
from utils.heure import maintenant as heure_magasin
from utils.pays import devise_magasin


def _ht(vente):
    if vente.get("montant_produits") is not None:
        return _num(vente.get("montant_produits"))
    return sum(_num(l.get("quantite")) * _num(l.get("prix")) for l in vente.get("produits") or [])


def get_vue_ensemble_gerant(gerant, jours=30):
    jours = int(jours)
    if jours not in PERIODES:
        raise ValueError("Période invalide : 7, 30, 90 ou 365 jours.")
    gerant_id = str(gerant["_id"])
    magasin_id = str(gerant["magasin_id"])

    maintenant = heure_magasin()
    aujourd_hui = maintenant.date()
    debut = datetime.combine(aujourd_hui - timedelta(days=jours - 1), time.min)
    p_debut = debut - timedelta(days=jours)
    p_fin = debut - timedelta(microseconds=1)

    magasin = MagasinModel.get_magasin_by_id(magasin_id) or {}
    devise = devise_magasin(magasin)

    # --- Ventes du gérant (période et période précédente) -------------------------
    ventes = _ventes_du_magasin(magasin_id, p_debut, maintenant, livreur_id=gerant_id)
    courantes = [v for v in ventes if _date_vente(v) and _date_vente(v) >= debut]
    precedentes = [v for v in ventes if _date_vente(v) and _date_vente(v) < debut]
    ca, ca_prec = sum(_ht(v) for v in courantes), sum(_ht(v) for v in precedentes)

    def articles(liste):
        return int(sum(_num(l.get("quantite")) for v in liste for l in v.get("produits") or []))

    # --- Encaissements de ses ventes (paiements moins remboursements) ------------
    def encaisse(ops):
        return sum((_num(o["montant"]) if o.get("sens") == "entree" else -_num(o["montant"]))
                   for o in ops if o.get("mode") != "credit_client")

    ops = rapport_encaissements(magasin_id, debut, maintenant, livreur_id=gerant_id)["operations"]
    ops_prec = rapport_encaissements(magasin_id, p_debut, p_fin, livreur_id=gerant_id)["operations"]

    statuts = Counter()
    produits = defaultdict(lambda: {"nom": "", "quantite": 0.0, "montant": 0.0})
    clients_ca = defaultdict(lambda: {"ca": 0.0, "ventes": 0})
    for v in courantes:
        statut = v.get("statut_paiement")
        statuts[statut if statut in STATUTS_PAIEMENT else "non payé"] += 1
        for l in v.get("produits") or []:
            pid = str(l.get("produit_id"))
            produits[pid]["nom"] = l.get("nom") or produits[pid]["nom"] or "Article"
            produits[pid]["quantite"] += _num(l.get("quantite"))
            produits[pid]["montant"] += _num(l.get("quantite")) * _num(l.get("prix"))
        if v.get("client_id"):
            clients_ca[str(v["client_id"])]["ca"] += _ht(v)
            clients_ca[str(v["client_id"])]["ventes"] += 1

    methodes = Counter()
    for o in ops:
        if o.get("sens") == "entree" and o.get("mode") != "credit_client":
            methodes[o.get("mode") or "cash"] += _num(o["montant"])

    # --- Série : CA et encaissements par jour / semaine / mois ------------------------
    granularite = _granularite(jours)
    cles, d = [], _debut_periode(debut.date(), granularite)
    while d <= aujourd_hui:
        cles.append(d)
        d = _suivante(d, granularite)
    serie = {c: {"ca": 0.0, "encaisse": 0.0, "ventes": 0} for c in cles}

    def seau(quand):
        if not quand:
            return None
        cle = _debut_periode(quand.date(), granularite)
        return cle if cle in serie else None

    for v in courantes:
        if (s := seau(_date_vente(v))) is not None:
            serie[s]["ca"] += _ht(v)
            serie[s]["ventes"] += 1
    for o in ops:
        if o.get("mode") == "credit_client":
            continue
        quand = datetime.fromisoformat(o["date"]) if isinstance(o.get("date"), str) else o.get("date")
        if (s := seau(quand)) is not None:
            serie[s]["encaisse"] += _num(o["montant"]) if o.get("sens") == "entree" else -_num(o["montant"])

    # --- Créances de ses clients (toutes périodes) ---------------------------------------
    toutes = list(db.tables.livraisons.find({"magasin_id": ObjectId(magasin_id), "livreur_id": ObjectId(gerant_id),
                                             "deleted_at": {"$exists": False}}))
    dettes = defaultdict(lambda: {"reste": 0.0, "ventes": 0, "plus_ancienne": None})
    en_retard = 0.0
    for v in toutes:
        reste = max(_num(v.get("montant_total")) - _num(v.get("montant_paye")), 0)
        if reste <= 0.009 or not v.get("client_id"):
            continue
        quand = _date_vente(v)
        cumul = dettes[str(v["client_id"])]
        cumul["reste"] += reste
        cumul["ventes"] += 1
        if quand and (cumul["plus_ancienne"] is None or quand < cumul["plus_ancienne"]):
            cumul["plus_ancienne"] = quand
        if quand and (maintenant - quand).days > DELAI_CREANCE_EN_RETARD:
            en_retard += reste

    # --- Son stock (sous-magasin), valorisé au prix de vente ------------------------------
    lignes = list(db.tables.stocks_livreur.find({"livreur_id": ObjectId(gerant_id)}))
    fiches = {str(p["_id"]): p for p in db.tables.produits.find(
        {"_id": {"$in": [l["produit_id"] for l in lignes]}, "deleted_at": {"$exists": False}})} if lignes else {}
    ruptures, bas, valeur_stock, references = [], [], 0.0, 0
    for l in lignes:
        prod = fiches.get(str(l["produit_id"]))
        if not prod:
            continue
        references += 1
        q = _num(l.get("quantite"))
        valeur_stock += max(q, 0) * _num(prod.get("prix"))
        seuil = prod.get("seuil_alerte")
        item = {"id": str(prod["_id"]), "nom": prod.get("nom") or "Article", "quantite": q,
                "seuil": seuil, "image": prod.get("image")}
        if q <= 0:
            ruptures.append(item)
        elif q <= (_num(seuil) if seuil is not None else 2):
            bas.append(item)

    infos_clients = _clients(list(clients_ca) + list(dettes))

    def nom_client(cid):
        return (infos_clients.get(cid) or {}).get("nom") or "Client supprimé"

    recentes = sorted(toutes, key=lambda v: v.get("created_at") or datetime.min, reverse=True)[:6]
    infos_recentes = _clients([v.get("client_id") for v in recentes])
    nb, nb_prec = len(courantes), len(precedentes)
    retours = sum(_num(v.get("montant_retourne")) for v in courantes)
    zero = {"valeur": 0, "precedent": 0, "variation": None}

    return {
        "periode": {"jours": jours, "debut": debut.date().isoformat(), "fin": aujourd_hui.isoformat(),
                    "granularite": granularite},
        "magasin": {"id": magasin_id, "denomination": magasin.get("denomination") or "", "devise": devise},
        "gerant": True,
        "kpis": {
            "chiffre_affaires": {"valeur": _arrondi(ca), "precedent": _arrondi(ca_prec), "variation": _variation(ca, ca_prec)},
            "encaisse": {"valeur": _arrondi(encaisse(ops)), "precedent": _arrondi(encaisse(ops_prec)),
                         "variation": _variation(encaisse(ops), encaisse(ops_prec))},
            "ventes": {"valeur": nb, "precedent": nb_prec, "variation": _variation(nb, nb_prec),
                       "articles": articles(courantes), "panier_moyen": _arrondi(ca / nb) if nb else 0},
            # Coûts d'achat invisibles pour le gérant : pas de marge ni de résultat.
            "marge": {**zero, "taux": None},
            "resultat": {**zero, "charges": 0},
            "creances": {"valeur": _arrondi(sum(x["reste"] for x in dettes.values())), "clients": len(dettes),
                         "en_retard": _arrondi(en_retard)},
            "retours": {"montant": _arrondi(retours), "nombre": sum(1 for v in courantes if _num(v.get("montant_retourne")) > 0)},
            "tva_collectee": _arrondi(sum(_num(v.get("montant_tva")) for v in courantes)),
        },
        "serie": [{"debut": c.isoformat(), "ca": _arrondi(v["ca"]), "encaisse": _arrondi(v["encaisse"]), "ventes": v["ventes"]}
                  for c, v in serie.items()],
        "paiements": {
            "statuts": [{"statut": s, "nombre": statuts.get(s, 0)} for s in STATUTS_PAIEMENT],
            "methodes": [{"methode": m, "montant": _arrondi(methodes.get(m, 0))}
                         for m in ["cash", "om", "momo", "bancaire"] + sorted(set(methodes) - {"cash", "om", "momo", "bancaire"})],
        },
        "top_produits": [{"id": pid, "nom": x["nom"], "quantite": _arrondi(x["quantite"], 3), "montant": _arrondi(x["montant"])}
                         for pid, x in sorted(produits.items(), key=lambda i: i[1]["montant"], reverse=True)[:6]],
        "top_clients": [{"id": cid, "nom": nom_client(cid), "ca": _arrondi(x["ca"]), "ventes": x["ventes"],
                         "par_defaut": est_nom_client_par_defaut((infos_clients.get(cid) or {}).get("nom"))}
                        for cid, x in sorted(clients_ca.items(), key=lambda i: i[1]["ca"], reverse=True)[:6]],
        "debiteurs": [{"id": cid, "nom": nom_client(cid), "telephone": (infos_clients.get(cid) or {}).get("telephone"),
                       "reste": _arrondi(x["reste"]), "ventes": x["ventes"],
                       "jours": (maintenant - x["plus_ancienne"]).days if x["plus_ancienne"] else None}
                      for cid, x in sorted(dettes.items(), key=lambda i: i[1]["reste"], reverse=True)[:6]],
        "vendeurs": [],
        "stock": {
            "produits": references,
            "valeur": _arrondi(valeur_stock),
            "ruptures": len(ruptures),
            "stock_bas": len(bas),
            "perimes": 0,
            "bientot_perimes": 0,
            "a_reapprovisionner": sorted(ruptures + bas, key=lambda x: x["quantite"])[:8],
        },
        "ventes_recentes": [{
            "id": str(v["_id"]),
            "client": (infos_recentes.get(str(v.get("client_id"))) or {}).get("nom") or "—",
            "date": _iso(v.get("date_livraison") or v.get("created_at")),
            "montant": _arrondi(_num(v.get("montant_total"))),
            "reste": _arrondi(max(_num(v.get("montant_total")) - _num(v.get("montant_paye")), 0)),
            "statut_paiement": v.get("statut_paiement"),
            "statut_livraison": v.get("statut_livraison"),
        } for v in recentes],
    }
