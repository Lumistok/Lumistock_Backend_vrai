"""/sync/push rejoué après une coupure, stocks créés des deux côtés, photos de l'ordinateur."""
import os
from datetime import datetime

import pytest
from bson import ObjectId

from database.codec import to_row
from extensions import db
from routes.sync_routes import ligne_json
from utils.jwt_token import generate_token

ENVOI = "a" * 24
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 40


@pytest.fixture
def boutique(app, client):
    maintenant = datetime.utcnow()
    magasin = db.tables.magasin.insert_one({"denomination": "B", "is_active": True, "created_at": maintenant}).inserted_id
    admin, livreur = (db.tables.users.insert_one(
        {"name": role, "email": f"{role}@b.test", "role": role, "magasin_id": magasin, "is_active": True,
         "created_at": maintenant}).inserted_id for role in ("admin", "livreur"))
    produit = db.tables.produits.insert_one({"nom": "Riz", "quantite": 10, "prix": 100, "magasin_id": magasin,
                                             "created_at": maintenant, "updated_at": datetime(2026, 1, 1)}).inserted_id
    entetes = {"Authorization": f"Bearer {generate_token(user_id=str(admin), role='admin')}"}

    def pousser(table, ligne, base=None, **corps):
        ligne = {"updated_at": datetime.utcnow().isoformat(), "magasin_id": str(magasin), **ligne}
        r = client.post("/sync/push", json={"rows": [{"table": table, "row": ligne, "base": base or {}}], **corps}, headers=entetes)
        assert r.status_code == 200, r.get_json()
        return r.get_json()

    return type("B", (), {"magasin": magasin, "livreur": livreur, "produit": produit, "entetes": entetes, "pousser": staticmethod(pousser)})


def _stock(boutique):
    return db.tables.produits.find_one({"_id": boutique.produit})["quantite"]


def test_envoi_rejoue_compte_une_fois(boutique):
    vente = {"_id": str(boutique.produit), "nom": "Riz", "prix": 100, "quantite": 7}
    boutique.pousser("produits", vente, {"quantite": 10}, push_id=ENVOI)
    assert _stock(boutique) == 7
    reponse = boutique.pousser("produits", vente, {"quantite": 10}, push_id=ENVOI)
    assert _stock(boutique) == 7
    assert reponse["applied"][0]["row"]["quantite"] == 7 and not reponse["rejected"]
    # Un autre envoi compte, et un ancien ordinateur sans push_id fonctionne encore.
    boutique.pousser("produits", {**vente, "quantite": 6}, {"quantite": 7}, push_id="b" * 24)
    boutique.pousser("produits", {**vente, "quantite": 5}, {"quantite": 6})
    assert _stock(boutique) == 5


def test_envoi_refuse_puis_rejoue_reste_refuse(boutique):
    ligne = {"_id": str(ObjectId()), "nom": "X", "magasin_id": str(ObjectId())}
    for _ in range(2):
        reponse = boutique.pousser("produits", ligne, push_id=ENVOI)
        assert reponse["rejected"][0]["reason"] == "autre_magasin" and not reponse["applied"]


def test_push_id_invalide(boutique, client):
    r = client.post("/sync/push", json={"rows": [], "push_id": "x"}, headers=boutique.entetes)
    assert r.status_code == 400


def test_stock_du_livreur_cree_des_deux_cotes(boutique):
    en_ligne = db.tables.stocks_livreur.insert_one(
        {"livreur_id": boutique.livreur, "produit_id": boutique.produit, "quantite": 4, "created_at": datetime.utcnow(),
         "updated_at": datetime.utcnow()}).inserted_id
    table = db.tables.stocks_livreur.table
    ligne = ligne_json(table, to_row(table, {"_id": ObjectId(), "livreur_id": boutique.livreur, "produit_id": boutique.produit,
                                             "quantite": 3, "updated_at": datetime.utcnow()}))
    for _ in range(2):  # rejoué : toujours une seule addition
        reponse = boutique.pousser("stocks_livreur", ligne, push_id=ENVOI)
        assert reponse["rejected"] == []
        assert reponse["applied"][0]["id"] == ligne["_id"] and reponse["applied"][0]["row"]["_id"] == str(en_ligne)
    stocks = list(db.tables.stocks_livreur.find({"livreur_id": boutique.livreur}))
    assert [s["quantite"] for s in stocks] == [7]


def test_photo_de_l_ordinateur(boutique, client, app, tmp_path):
    app.config["UPLOAD_FOLDER"] = str(tmp_path)
    nom = "0" * 32 + ".png"
    assert client.put(f"/sync/images/{nom}", data=PNG).status_code == 401
    assert client.put(f"/sync/images/{nom}", data=b"<html>", headers=boutique.entetes).status_code == 400
    assert client.put("/sync/images/photo.png", data=PNG, headers=boutique.entetes).status_code == 400
    assert client.put(f"/sync/images/{nom}", data=PNG, headers=boutique.entetes).status_code == 201
    # Une photo déjà reçue n'est jamais remplacée.
    assert client.put(f"/sync/images/{nom}", data=PNG + b"autre", headers=boutique.entetes).status_code == 200
    assert (tmp_path / nom).read_bytes() == PNG and os.listdir(tmp_path) == [nom]
    assert client.get(f"/uploads/images/{nom}").data == PNG
