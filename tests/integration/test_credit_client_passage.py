"""Le client de passage (aucun client choisi, ou « Autres ») est inconnu : une
vente à son nom doit être payée en totalité, quel que soit le vendeur."""
from bson import ObjectId

from extensions import db
from tests.integration.test_livraisons_magasin import _h, _produit, magasins  # noqa: F401

MESSAGE = "Vente à crédit impossible pour un client de passage"


def _vendre(client, m, produit_id, client_id=None, role="manager", **paiement):
    corps = {"produits": [{"produit_id": produit_id, "quantite": 2, "prix": 500}], **paiement}
    if client_id is not None:
        corps["client_id"] = client_id
    return client.post("/admin_or_manager/livraisons", json=corps, headers=_h(m, role))


def _client_de_vente(app, reponse):
    with app.app_context():
        vente = db.tables.livraisons.find_one({"_id": ObjectId(reponse.get_json()["livraison_id"])})
        return str(vente["client_id"])


def test_credit_refuse_sans_client(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    for statut, montant in (("non payé", 0), ("partiellement payé", 400)):
        r = _vendre(client, a, pid, statut_paiement=statut, montant_paye=montant)
        assert r.status_code == 400, r.get_json()
        assert MESSAGE in str(r.get_json()["error"])


def test_credit_refuse_pour_l_admin_aussi(client, app, magasins):
    a = magasins["A"]
    r = _vendre(client, a, _produit(client, a), role="admin", statut_paiement="non payé", montant_paye=0)
    assert r.status_code == 400 and MESSAGE in str(r.get_json()["error"])


def test_vente_payee_sans_client_acceptee(client, app, magasins):
    a = magasins["A"]
    r = _vendre(client, a, _produit(client, a), statut_paiement="payé", montant_paye=1000,
                paiements=[{"methode": "cash", "montant": 1000}])
    assert r.status_code == 201, r.get_json()


def test_credit_refuse_si_autres_est_choisi(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    payee = _vendre(client, a, pid, statut_paiement="payé", montant_paye=1000,
                    paiements=[{"methode": "cash", "montant": 1000}])
    autres = _client_de_vente(app, payee)
    r = _vendre(client, a, pid, client_id=autres, statut_paiement="non payé", montant_paye=0)
    assert r.status_code == 400 and MESSAGE in str(r.get_json()["error"])


def test_credit_accepte_pour_un_client_enregistre(client, app, magasins):
    a = magasins["A"]
    r = _vendre(client, a, _produit(client, a), client_id=a["client"], statut_paiement="non payé", montant_paye=0)
    assert r.status_code == 201, r.get_json()


def test_modification_vers_le_client_de_passage_a_credit_refusee(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    payee = _vendre(client, a, pid, statut_paiement="payé", montant_paye=1000,
                    paiements=[{"methode": "cash", "montant": 1000}])
    autres = _client_de_vente(app, payee)
    credit = _vendre(client, a, pid, client_id=a["client"], statut_paiement="non payé", montant_paye=0)
    vente_id = credit.get_json()["livraison_id"]
    r = client.put(f"/admin_or_manager/livraisons/{vente_id}", json={"client_id": autres}, headers=_h(a, "manager"))
    assert r.status_code == 400 and MESSAGE in str(r.get_json()["error"])
    # Rien n'a changé : la vente est toujours au nom du client enregistré.
    assert _client_de_vente(app, credit) == a["client"]


def test_gerant_credit_refuse_sans_client_et_accepte_pour_un_client(client, app, magasins):
    from tests.integration.test_securite_ventes import _approvisionner_gerant, _stock_gerant
    a = magasins["A"]
    pid = _produit(client, a)
    _approvisionner_gerant(client, a, pid, quantite=10)
    lignes = [{"produit_id": pid, "quantite": 2}]
    r = client.post("/livraisons", json={"produits": lignes, "statut_paiement": "non payé", "montant_paye": 0},
                    headers=_h(a, "gerant"))
    assert r.status_code == 400 and MESSAGE in str(r.get_json()["error"])
    assert _stock_gerant(app, a, pid) == 10  # refusée : rien n'a bougé
    r = client.post("/livraisons", json={"produits": lignes, "statut_paiement": "non payé", "montant_paye": 0, "client_id": a["client"]},
                    headers=_h(a, "gerant"))
    assert r.status_code == 201, r.get_json()
