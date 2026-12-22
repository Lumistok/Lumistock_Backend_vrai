"""Ordre de la liste des articles : les derniers créés d'abord, quoi qu'il arrive au stock."""
from datetime import datetime, timedelta

import pytest
from bson import ObjectId

from extensions import db
from utils.jwt_token import generate_token


@pytest.fixture
def magasin(app):
    with app.app_context():
        for table in ("magasin", "users", "produits", "livraisons"):
            db.tables[table].delete_many({})
        magasin_id = ObjectId()
        db.tables.magasin.insert_one({"_id": magasin_id, "denomination": "A", "is_active": True,
                                      "created_at": datetime.utcnow()})
        admin = str(db.tables.users.insert_one({
            "name": "admin", "first_name": "A", "email": "admin@a.test", "role": "admin",
            "magasin_id": magasin_id, "is_active": True, "created_at": datetime.utcnow(),
        }).inserted_id)
        yield {"Authorization": f"Bearer {generate_token(user_id=admin, role='admin')}"}


def _noms(client, entetes):
    r = client.get("/produits", headers=entetes)
    assert r.status_code == 200, r.get_json()
    return [p["nom"] for p in r.get_json()]


def test_une_vente_ne_change_pas_l_ordre(client, magasin):
    ids = {}
    for i, nom in enumerate(("Ancien", "Milieu", "Nouveau")):
        r = client.post("/produits", data={"nom": nom, "prix": "100", "prix_achat": "50", "quantite": "10",
                                           "unite": "pièce"}, headers=magasin, content_type="multipart/form-data")
        assert r.status_code == 201, r.get_json()
        ids[nom] = r.get_json()["produit_id"]
        date = datetime.utcnow() - timedelta(days=3 - i)
        with client.application.app_context():
            db.tables.produits.update_one({"_id": ObjectId(ids[nom])}, {"$set": {"created_at": date, "updated_at": date}})
    assert _noms(client, magasin) == ["Nouveau", "Milieu", "Ancien"]

    r = client.post("/admin_or_manager/livraisons", headers=magasin, json={
        "produits": [{"produit_id": ids["Ancien"], "quantite": 5, "prix": 100}],
        "statut_paiement": "payé", "methode_paiement": "cash", "montant_paye": 500,
        "paiements": [{"methode": "cash", "montant": 500}]})
    assert r.status_code == 201, r.get_json()
    with client.application.app_context():
        ancien = db.tables.produits.find_one({"_id": ObjectId(ids["Ancien"])})
        assert ancien["quantite"] == 5
        db.tables.produits.update_one({"_id": ancien["_id"]}, {"$set": {"updated_at": datetime.utcnow()}})
    assert _noms(client, magasin) == ["Nouveau", "Milieu", "Ancien"]

    # Le ticket proposé à l'admin après sa vente (identifiant renvoyé par la création).
    t = client.get(f"/caisse/tickets/{r.get_json()['livraison_id']}", headers=magasin)
    assert t.status_code == 200, t.get_json()
    assert t.get_json()["vente"]["montant_total"] == 500
