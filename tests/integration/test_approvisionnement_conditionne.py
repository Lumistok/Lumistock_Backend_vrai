"""Approvisionner un gérant en articles vendus en conditionnement (carton…),
puis lui faire vendre ce conditionnement."""
import json

from bson import ObjectId

from extensions import db
from tests.integration.test_livraisons_magasin import _h, _stock_magasin, magasins  # noqa: F401


def _categorie(client, m):
    with client.application.app_context():
        return str(db.tables.categories.insert_one({"nom": "Boissons", "magasin_id": ObjectId(m["magasin"])}).inserted_id)


def _article_en_carton(client, m, quantite=100):
    r = client.post("/produits", data={
        "nom": "Eau minérale", "prix": "300", "prix_achat": "200", "quantite": str(quantite), "unite": "bouteille",
        "categorie_id": _categorie(client, m),
        "conditionnements": json.dumps([{"nom": "Carton", "facteur": 12, "prix_conditionnement": 3300}]),
    }, headers=_h(m, "admin"), content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    pid = r.get_json()["produit_id"]
    with client.application.app_context():
        carton = db.tables.produits.find_one({"_id": ObjectId(pid)})["conditionnements"][0]
    return pid, str(carton["_id"])


def _stock_gerant(app, m, pid):
    with app.app_context():
        ligne = db.tables.stocks_livreur.find_one({"livreur_id": ObjectId(m["gerant"]), "produit_id": ObjectId(pid)})
        return ligne["quantite"] if ligne else 0


def test_approvisionner_un_carton_au_gerant(client, app, magasins):
    a = magasins["A"]
    pid, _ = _article_en_carton(client, a)
    # L'écran convertit les cartons en unités : 2 cartons de 12 = 24 bouteilles.
    r = client.post("/approvisionnements", json={"livreur_id": a["gerant"], "produits": [{"produit_id": pid, "quantite": 24}]},
                    headers=_h(a, "admin"))
    assert r.status_code == 201, r.get_json()
    assert _stock_gerant(app, a, pid) == 24
    assert _stock_magasin(app, pid) == 76


def test_le_gerant_vend_le_carton_recu(client, app, magasins):
    a = magasins["A"]
    pid, carton = _article_en_carton(client, a)
    r = client.post("/approvisionnements", json={"livreur_id": a["gerant"], "produits": [{"produit_id": pid, "quantite": 24}]},
                    headers=_h(a, "admin"))
    assert r.status_code == 201, r.get_json()
    r = client.post("/livraisons", json={
        "produits": [{"produit_id": pid, "conditionnement_id": carton, "quantite_conditionnement": 1}],
        "client_id": a["client"], "statut_paiement": "payé", "montant_paye": 3300,
        "paiements": [{"methode": "cash", "montant": 3300}],
    }, headers=_h(a, "gerant"))
    assert r.status_code == 201, r.get_json()
    assert _stock_gerant(app, a, pid) == 12  # un carton de 12 est sorti du stock du gérant


def test_la_liste_du_stock_fournit_les_conditionnements(client, app, magasins):
    """L'écran d'approvisionnement lit les conditionnements dans cette liste."""
    a = magasins["A"]
    pid, carton = _article_en_carton(client, a)
    r = client.get("/managers/stock_par_categorie", headers=_h(a, "admin"))
    assert r.status_code == 200, r.get_json()
    produits = [p for cat in r.get_json() for p in cat["produits"] if p["_id"] == pid]
    assert produits, r.get_json()
    cond = produits[0]["conditionnements"][0]
    print("CONDITIONNEMENT RENVOYE :", cond)
    assert cond["nom"] == "Carton" and cond["facteur"] == 12


def _article_sans_categorie(client, m):
    r = client.post("/produits", data={"nom": "Sel fin", "prix": "200", "prix_achat": "100", "quantite": "30",
                                       "unite": "sachet"}, headers=_h(m, "admin"), content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    return r.get_json()["produit_id"]


def test_article_sans_categorie_visible_pour_approvisionner(client, app, magasins):
    """Avant : un article sans catégorie était ignoré, donc impossible à vendre ou à remettre."""
    a = magasins["A"]
    pid = _article_sans_categorie(client, a)
    r = client.get("/managers/stock_par_categorie", headers=_h(a, "admin"))
    assert r.status_code == 200, r.get_json()
    groupes = {g["_id"]: g for g in r.get_json()}
    assert "sans-categorie" in groupes
    assert groupes["sans-categorie"]["nom"] == "Sans catégorie"
    assert [p["_id"] for p in groupes["sans-categorie"]["produits"]] == [pid]


def test_stock_du_gerant_avec_un_article_sans_categorie(client, app, magasins):
    """Avant : la liste du stock du gérant plantait (erreur 500) sur un article sans catégorie."""
    a = magasins["A"]
    pid = _article_sans_categorie(client, a)
    r = client.post("/approvisionnements", json={"livreur_id": a["gerant"], "produits": [{"produit_id": pid, "quantite": 5}]},
                    headers=_h(a, "admin"))
    assert r.status_code == 201, r.get_json()
    r = client.get("/livreurs/stock_par_categorie", headers=_h(a, "gerant"))
    assert r.status_code == 200, r.get_json()
    produits = [p for g in r.get_json() for p in g["produits"]]
    assert [(p["_id"], p["quantite_livreur"]) for p in produits] == [(pid, 5)]
