"""Notifications de l'en-tête : réservées au magasin et aux rôles qui les traitent."""

from datetime import datetime

import pytest
from bson import ObjectId

from extensions import db
from utils.jwt_token import generate_token


@pytest.fixture
def magasins(app, clear_db):
    now = datetime.utcnow()
    mag_a, mag_b = ObjectId(), ObjectId()
    admin_a, admin_b, gerant_a = ObjectId(), ObjectId(), ObjectId()
    t = db.tables
    t.magasin.insert_many([
        {"_id": mag_a, "denomination": "A", "is_active": True, "created_at": now},
        {"_id": mag_b, "denomination": "B", "is_active": True, "created_at": now},
    ])
    t.users.insert_many([
        {"_id": admin_a, "role": "admin", "email": "a@t.com", "magasin_id": mag_a, "is_active": True},
        {"_id": admin_b, "role": "admin", "email": "b@t.com", "magasin_id": mag_b, "is_active": True},
        {"_id": gerant_a, "role": "gerant", "email": "g@t.com", "magasin_id": mag_a, "is_active": True},
    ])
    ids = {}
    for nom, mag in (("a1", mag_a), ("a2", mag_a), ("b1", mag_b)):
        ids[nom] = str(t.notifications.insert_one({
            "title": nom, "message": "m", "type": "warning", "lien": "/admin/dashboard/deliverys",
            "timestamp": now, "created_at": now, "vu": False, "archivee": False, "magasin_id": mag,
        }).inserted_id)
    entete = lambda uid, role: {"Authorization": f"Bearer {generate_token(str(uid), role)}"}  # noqa: E731
    return {"ids": ids, "a": entete(admin_a, "admin"), "b": entete(admin_b, "admin"), "gerant": entete(gerant_a, "gerant")}


def test_liste_du_magasin_seulement(client, magasins):
    liste = client.get("/notifications", headers=magasins["a"]).get_json()
    assert sorted(n["title"] for n in liste) == ["a1", "a2"]
    assert liste[0]["type"] == "warning" and liste[0]["lien"] == "/admin/dashboard/deliverys"
    assert client.get("/notifications", headers=magasins["gerant"]).get_json() == []


def test_pas_de_modification_hors_magasin(client, magasins):
    autre = magasins["ids"]["b1"]
    assert client.patch(f"/notifications/{autre}/vu", headers=magasins["a"]).status_code == 404
    assert client.patch(f"/notifications/archive/{autre}", headers=magasins["a"]).status_code == 404
    assert client.patch("/notifications/pas-un-id/vu", headers=magasins["a"]).status_code == 404
    assert db.tables.notifications.find_one({"_id": ObjectId(autre)})["vu"] is False


def test_marquer_lue_et_tout_lu(client, magasins):
    assert client.patch(f"/notifications/{magasins['ids']['a1']}/vu", headers=magasins["a"]).status_code == 200
    assert [n["title"] for n in client.get("/notifications", headers=magasins["a"]).get_json()] == ["a2"]
    assert client.patch("/notifications/tout-vu", headers=magasins["a"]).get_json()["nombre"] == 1
    assert client.get("/notifications", headers=magasins["a"]).get_json() == []
    # Le magasin B n'est pas touché.
    assert len(client.get("/notifications", headers=magasins["b"]).get_json()) == 1
