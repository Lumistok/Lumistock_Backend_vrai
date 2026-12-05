"""Retrait d'argent du compte d'un client : code à 4 chiffres envoyé à l'administrateur."""
from datetime import datetime, timedelta

import pytest
from bson import ObjectId

from extensions import db
from tests.integration.test_livraisons_magasin import _h, magasins  # noqa: F401


@pytest.fixture
def codes(monkeypatch):
    """Capture les codes « envoyés » par email (aucun email réel dans les tests)."""
    envoyes = []

    def faux_envoi(admin, code, client, montant, motif, demandeur, devise="FCFA"):
        envoyes.append({"admin": admin["email"], "code": code, "montant": montant, "motif": motif})
        return True
    monkeypatch.setattr("services.retrait_compte_service.envoyer_code", faux_envoi)
    return envoyes


def _crediter(app, client_id, montant):
    with app.app_context():
        db.tables.clients.update_one({"_id": ObjectId(client_id)}, {"$set": {"montant_en_caisse": montant}})


def _client(app, client_id):
    with app.app_context():
        return db.tables.clients.find_one({"_id": ObjectId(client_id)})


def test_retrait_avec_le_code_de_l_admin(client, app, magasins, codes):
    a = magasins["A"]
    _crediter(app, a["client"], 10000)
    r = client.post(f"/clients/{a['client']}/retirer-caisse/code",
                    json={"montant": 4000, "mode_paiement": "cash", "motif": "Remboursement demandé"}, headers=_h(a, "admin"))
    assert r.status_code == 200, r.get_json()
    assert "code" not in r.get_json() and len(codes) == 1 and codes[0]["admin"] == "admin@a.test"
    assert _client(app, a["client"])["montant_en_caisse"] == 10000  # rien n'est retiré avant le code

    faux = "0000" if codes[0]["code"] != "0000" else "1111"
    r = client.post(f"/clients/{a['client']}/retirer-caisse", json={"code": faux}, headers=_h(a, "admin"))
    assert r.status_code == 400 and "essai" in r.get_json()["error"]

    r = client.post(f"/clients/{a['client']}/retirer-caisse", json={"code": codes[0]["code"]}, headers=_h(a, "admin"))
    assert r.status_code == 200, r.get_json()
    doc = _client(app, a["client"])
    assert doc["montant_en_caisse"] == 6000 and "retrait_en_attente" not in doc
    assert doc["mouvements_compte"][-1]["motif"] == "Remboursement demandé" and doc["mouvements_compte"][-1]["montant"] == -4000
    # Le code ne sert qu'une fois.
    assert client.post(f"/clients/{a['client']}/retirer-caisse", json={"code": codes[0]["code"]},
                       headers=_h(a, "admin")).status_code == 409
    # Sans le droit « Rendre l'avance d'un client » (admin seulement par défaut), le manager ne peut rien demander.
    assert client.post(f"/clients/{a['client']}/retirer-caisse/code", json={"montant": 100},
                       headers=_h(a, "manager")).status_code == 403


def test_motif_facultatif_et_solde_insuffisant(client, app, magasins, codes):
    a = magasins["A"]
    _crediter(app, a["client"], 1000)
    assert client.post(f"/clients/{a['client']}/retirer-caisse/code", json={"montant": 5000},
                       headers=_h(a, "admin")).status_code == 400
    assert client.post(f"/clients/{a['client']}/retirer-caisse/code", json={"montant": 1000},
                       headers=_h(a, "admin")).status_code == 200
    r = client.post(f"/clients/{a['client']}/retirer-caisse", json={"code": codes[-1]["code"]}, headers=_h(a, "admin"))
    assert r.status_code == 200, r.get_json()
    assert _client(app, a["client"])["montant_en_caisse"] == 0


def test_code_expire_et_trop_d_essais(client, app, magasins, codes):
    a = magasins["A"]
    _crediter(app, a["client"], 1000)
    client.post(f"/clients/{a['client']}/retirer-caisse/code", json={"montant": 500}, headers=_h(a, "admin"))
    for _ in range(5):
        client.post(f"/clients/{a['client']}/retirer-caisse", json={"code": "abcd"}, headers=_h(a, "admin"))
    r = client.post(f"/clients/{a['client']}/retirer-caisse", json={"code": codes[-1]["code"]}, headers=_h(a, "admin"))
    assert r.status_code == 429

    client.post(f"/clients/{a['client']}/retirer-caisse/code", json={"montant": 500}, headers=_h(a, "admin"))
    with app.app_context():
        doc = db.tables.clients.find_one({"_id": ObjectId(a["client"])})
        attente = {**doc["retrait_en_attente"], "expire_le": (datetime.utcnow() - timedelta(minutes=1)).isoformat()}
        db.tables.clients.update_one({"_id": ObjectId(a["client"])}, {"$set": {"retrait_en_attente": attente}})
    r = client.post(f"/clients/{a['client']}/retirer-caisse", json={"code": codes[-1]["code"]}, headers=_h(a, "admin"))
    assert r.status_code == 410
    assert _client(app, a["client"])["montant_en_caisse"] == 1000


def test_email_impossible(client, app, magasins, monkeypatch):
    a = magasins["A"]
    _crediter(app, a["client"], 1000)
    monkeypatch.setattr("services.retrait_compte_service.envoyer_code", lambda *a, **k: False)
    r = client.post(f"/clients/{a['client']}/retirer-caisse/code", json={"montant": 500}, headers=_h(a, "admin"))
    assert r.status_code == 502
    assert "retrait_en_attente" not in _client(app, a["client"])
