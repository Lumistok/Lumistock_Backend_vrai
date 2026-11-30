"""Argent sur le compte du client : il est déduit d'office de la vente, que la
vente soit « payée » (on n'encaisse que le reste) ou « non payée »."""
from bson import ObjectId

from extensions import db
from tests.integration.test_livraisons_magasin import _h, _produit, magasins  # noqa: F401
from tests.integration.test_securite_ventes import _approvisionner_gerant


def _crediter(app, client_id, montant):
    with app.app_context():
        db.tables.clients.update_one({"_id": ObjectId(client_id)}, {"$set": {"montant_en_caisse": montant}})


def _solde(app, client_id):
    with app.app_context():
        return float(db.tables.clients.find_one({"_id": ObjectId(client_id)}).get("montant_en_caisse") or 0)


def _vente(app, vid):
    with app.app_context():
        return db.tables.livraisons.find_one({"_id": ObjectId(vid)})


def _vendre(client, m, pid, quantite, statut, paiements, role="admin", url="/admin_or_manager/livraisons"):
    corps = {"produits": [{"produit_id": pid, "quantite": quantite}], "client_id": m["client"],
             "statut_paiement": statut, "montant_paye": sum(p["montant"] for p in paiements)}
    if statut != "non payé":
        corps["paiements"] = paiements
    return client.post(url, json=corps, headers=_h(m, role))


def test_paye_on_n_encaisse_que_le_reste(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)          # prix 300
    _crediter(app, a["client"], 500)
    # Vente de 600 : 500 pris sur le compte, 100 encaissés en espèces.
    r = _vendre(client, a, pid, 2, "payé", [{"methode": "cash", "montant": 100}])
    assert r.status_code == 201, r.get_json()
    v = _vente(app, r.get_json()["livraison_id"])
    assert v["statut_paiement"] == "payé" and v["montant_paye"] == 600 and v["montant_deduit_caisse"] == 500
    assert _solde(app, a["client"]) == 0


def test_le_compte_couvre_toute_la_vente_sans_encaissement(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    _crediter(app, a["client"], 1000)
    r = _vendre(client, a, pid, 2, "payé", [])
    assert r.status_code == 201, r.get_json()
    v = _vente(app, r.get_json()["livraison_id"])
    assert v["statut_paiement"] == "payé" and v["montant_deduit_caisse"] == 600 and v["paiements"] == []
    assert _solde(app, a["client"]) == 400


def test_non_paye_utilise_aussi_le_compte(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    _crediter(app, a["client"], 200)
    r = _vendre(client, a, pid, 2, "non payé", [])
    assert r.status_code == 201, r.get_json()
    v = _vente(app, r.get_json()["livraison_id"])
    assert v["montant_deduit_caisse"] == 200 and v["montant_paye"] == 200 and v["statut_paiement"] == "partiellement payé"
    assert _solde(app, a["client"]) == 0


def test_gerant_et_compte_client(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    _approvisionner_gerant(client, a, pid, quantite=5)
    _crediter(app, a["client"], 300)
    r = _vendre(client, a, pid, 2, "payé", [{"methode": "cash", "montant": 300}], role="gerant", url="/livraisons")
    assert r.status_code == 201, r.get_json()
    v = _vente(app, r.get_json()["livraison_id"])
    assert v["statut_paiement"] == "payé" and v["montant_deduit_caisse"] == 300
    assert _solde(app, a["client"]) == 0


def test_caisse_vente_reglee_par_le_compte(client, app, magasins):
    from tests.integration.test_caissiers_gerant import _creer_caissier, _h_user, _ouvrir
    a = magasins["A"]
    pid = _produit(client, a)
    _approvisionner_gerant(client, a, pid, quantite=5)
    cid = _creer_caissier(client, a)
    _ouvrir(client, cid)
    _crediter(app, a["client"], 1000)
    r = client.post("/caisse/ventes", json={"produits": [{"produit_id": pid, "quantite": 2}], "client_id": a["client"],
                                            "statut_paiement": "payé", "paiements": []}, headers=_h_user(cid, "caissier"))
    assert r.status_code == 201, r.get_json()
    assert _solde(app, a["client"]) == 400
    # Sans argent sur le compte, un encaissement reste obligatoire.
    _crediter(app, a["client"], 0)
    r = client.post("/caisse/ventes", json={"produits": [{"produit_id": pid, "quantite": 1}], "client_id": a["client"],
                                            "statut_paiement": "payé", "paiements": []}, headers=_h_user(cid, "caissier"))
    assert r.status_code == 400
