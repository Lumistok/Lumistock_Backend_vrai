"""Le gérant utilise les mêmes écrans de vente que l'admin et le manager :
le serveur doit accepter ce qu'ils envoient et renvoyer le même format."""
import json

from bson import ObjectId

from extensions import db
from tests.integration.test_livraisons_magasin import _h, magasins  # noqa: F401
from tests.integration.test_securite_ventes import _approvisionner_gerant, _stock_gerant


def _article_avec_pack(client, m):
    r = client.post("/produits", data={"nom": "Eau", "prix": "300", "prix_achat": "100", "quantite": "60", "unite": "u",
                                       "code_barre": "1234567890128",
                                       "conditionnements": json.dumps([{"nom": "Pack", "facteur": 6, "prix_conditionnement": 1700}])},
                    headers=_h(m, "admin"), content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    pid = r.get_json()["produit_id"]
    with client.application.app_context():
        pack = str(db.tables.produits.find_one({"_id": ObjectId(pid)})["conditionnements"][0]["_id"])
    return pid, pack


def _corps_ecran(pid, pack, client_id):
    """Ce qu'envoie l'écran « Finaliser la vente » (ActionsSection.tsx)."""
    return {"produits": [{"produit_id": pid, "quantite": 2, "prix": 300},
                         {"produit_id": pid, "conditionnement_id": pack, "quantite_conditionnement": 1,
                          "prix_conditionnement": 1500}],
            "statut_paiement": "non payé", "montant_paye": 0, "ristourne": 0, "reductions": [],
            "dette_ancienne": 0, "appliquer_tva": False, "relicat": 0, "client_id": client_id}


def test_parcours_de_vente_du_gerant(client, app, magasins):
    a = magasins["A"]
    pid, pack = _article_avec_pack(client, a)
    _approvisionner_gerant(client, a, pid, quantite=20)

    r = client.post("/livraisons", json=_corps_ecran(pid, pack, a["client"]), headers=_h(a, "gerant"))
    assert r.status_code == 201, r.get_json()
    vid = r.get_json()["livraison_id"]
    assert _stock_gerant(app, a, pid) == 12  # 2 unités + 1 pack de 6
    with app.app_context():
        assert round(db.tables.livraisons.find_one({"_id": ObjectId(vid)})["montant_total"], 2) == 2100

    # Liste : même format que celle de l'admin (lignes avec nom et conditionnement).
    liste = client.get("/livraisons", headers=_h(a, "gerant")).get_json()
    vente = next(v for v in liste if v["id"] == vid or v.get("_id") == vid)
    assert {p.get("conditionnement_nom") for p in vente["produits"]} == {None, "Pack"}
    assert all(p.get("nom") == "Eau" for p in vente["produits"])

    # Modification depuis l'écran partagé (PUT /livraisons/<id> pour le gérant).
    corps = _corps_ecran(pid, pack, a["client"])
    corps["produits"][0]["quantite"] = 3
    r = client.put(f"/livraisons/{vid}", json=corps, headers=_h(a, "gerant"))
    assert r.status_code == 200, r.get_json()
    assert _stock_gerant(app, a, pid) == 11


def test_scan_et_stock_du_gerant_sans_couts(client, app, magasins):
    a = magasins["A"]
    pid, _ = _article_avec_pack(client, a)
    _approvisionner_gerant(client, a, pid, quantite=7)
    r = client.get("/produits/code-barre/1234567890128", headers=_h(a, "gerant"))
    assert r.status_code == 200, r.get_json()
    produit = r.get_json()
    assert produit["quantite"] == 7 and "prix_achat" not in produit  # SON stock, pas celui du magasin
    stock = client.get("/livreurs/stock_par_categorie", headers=_h(a, "gerant")).get_json()
    assert "prix_achat" not in json.dumps(stock)
    # L'admin voit toujours le stock du magasin.
    assert client.get("/produits/code-barre/1234567890128", headers=_h(a, "admin")).get_json()["quantite"] == 53


def test_tableau_de_bord_du_gerant(client, app, magasins):
    """Même format que celui de l'admin, limité au gérant, sans coûts d'achat."""
    a = magasins["A"]
    pid, pack = _article_avec_pack(client, a)
    _approvisionner_gerant(client, a, pid, quantite=20)
    assert client.post("/livraisons", json=_corps_ecran(pid, pack, a["client"]), headers=_h(a, "gerant")).status_code == 201
    # Une vente de l'admin ne doit pas apparaître chez le gérant.
    assert client.post("/admin_or_manager/livraisons", json={"produits": [{"produit_id": pid, "quantite": 1}],
                       "statut_paiement": "payé", "montant_paye": 300}, headers=_h(a, "admin")).status_code == 201

    r = client.get("/livreurs/stats/vue-ensemble?jours=7", headers=_h(a, "gerant"))
    assert r.status_code == 200, r.get_json()
    d = r.get_json()
    assert d["gerant"] is True and d["kpis"]["ventes"]["valeur"] == 1
    assert d["kpis"]["chiffre_affaires"]["valeur"] == 2100
    assert d["kpis"]["creances"]["valeur"] == 2100 and d["kpis"]["marge"]["valeur"] == 0
    assert d["stock"]["produits"] == 1 and d["stock"]["valeur"] == 12 * 300
    assert "prix_achat" not in json.dumps(d)
    assert client.get("/livreurs/stats/vue-ensemble?jours=5", headers=_h(a, "gerant")).status_code == 400
    assert client.get("/livreurs/stats/vue-ensemble", headers=_h(a, "admin")).status_code == 403


def test_clients_du_gerant_au_format_admin(client, app, magasins):
    """Ses clients : ceux qu'il a servis et ceux qu'il a créés (même sans vente)."""
    a = magasins["A"]
    pid, pack = _article_avec_pack(client, a)
    _approvisionner_gerant(client, a, pid, quantite=20)
    r = client.post("/clients/create", data={"nom": "Créé par le gérant"}, headers=_h(a, "gerant"),
                    content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    cree = r.get_json()["client_id"]
    assert client.post("/livraisons", json=_corps_ecran(pid, pack, a["client"]), headers=_h(a, "gerant")).status_code == 201
    autre = client.post("/clients/create", data={"nom": "Client de l'admin"}, headers=_h(a, "admin"),
                        content_type="multipart/form-data").get_json()["client_id"]

    liste = client.get("/clients/livreur/", headers=_h(a, "gerant")).get_json()
    ids = {c["client_id"] for c in liste}
    assert cree in ids and a["client"] in ids and autre not in ids
    servi = next(c for c in liste if c["client_id"] == a["client"])
    assert servi["nombre_livraisons"] == 1 and servi["dette"] == 2100 and "montant_en_caisse" in servi
    assert client.get("/clients/manager/export", headers=_h(a, "gerant")).status_code == 200
