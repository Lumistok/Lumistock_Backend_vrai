"""Lumistok Desktop sans internet : compte de départ, puis liaison à un magasin en ligne."""
import os
from datetime import datetime

import pytest
from bson import ObjectId

from app import create_app
from database.schema import tables
from extensions import db
from routes.sync_routes import _ligne_sql, ligne_json
from services import compte_local_service as svc
from tests.test_config import TestConfig
from utils.jwt_token import generate_token


def _application(**reglages):
    application = create_app(type("C", (TestConfig,), reglages))
    from utils.rate_limit import tout_reinitialiser
    tout_reinitialiser()
    with application.app_context():
        db.create_all()
    return application


@pytest.fixture
def poste(tmp_path):
    """Ordinateur au premier démarrage, sans internet."""
    application = _application(LUMISTOK_LOCAL=True, LUMISTOK_DATA_DIR=str(tmp_path), UPLOAD_FOLDER=str(tmp_path / "u"))
    with application.app_context():
        svc.initialiser()
    yield application
    with application.app_context():
        db.engine.dispose()


@pytest.fixture
def serveur(tmp_path):
    """api.lumistok.com avec un magasin qui a déjà des données, et un autre magasin."""
    application = _application()
    with application.app_context():
        ids = {}
        for nom in ("ligne", "autre"):
            magasin = ObjectId()
            db.tables.magasin.insert_one({"_id": magasin, "denomination": nom, "is_active": True, "created_at": datetime.utcnow()})
            admin = db.tables.users.insert_one({"name": nom, "first_name": "A", "email": f"{nom}@boutique.test", "role": "admin",
                                                "magasin_id": magasin, "is_active": True, "created_at": datetime.utcnow()}).inserted_id
            ids[nom] = (str(magasin), str(admin))
        application.ids = ids
    yield application
    with application.app_context():
        db.engine.dispose()


def _connexion(client, email, mot_de_passe):
    r = client.post("/auth/login", json={"email": email, "password": mot_de_passe})
    return r, {"Authorization": f"Bearer {(r.get_json() or {}).get('access_token')}"}


def _article(client, entetes, nom, **champs):
    r = client.post("/produits", data={"nom": nom, "prix": "100", "prix_achat": "50", "quantite": "10", "unite": "pièce", **champs},
                    headers=entetes, content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    return r.get_json()["produit_id"]


def _vente(client, entetes, produit_id, quantite):
    r = client.post("/admin_or_manager/livraisons", headers=entetes, json={
        "produits": [{"produit_id": produit_id, "quantite": quantite, "prix": 100}], "statut_paiement": "payé",
        "methode_paiement": "cash", "montant_paye": quantite * 100,
        "paiements": [{"methode": "cash", "montant": quantite * 100}]})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["livraison_id"]


def _categorie(client, entetes, nom):
    r = client.post("/categorie/create", json={"nom": nom, "description": ""}, headers=entetes)
    assert r.status_code == 200, r.get_json()
    return r


def test_compte_de_depart(poste, tmp_path):
    client = poste.test_client()
    compte = client.get("/local/compte").get_json()
    assert compte["non_relie"] and compte["vide"] and compte["email"] == svc.EMAIL_LOCAL
    assert "mot_de_passe" not in client.get("/local/etat").get_json()
    if os.name == "posix":
        assert os.stat(tmp_path / svc.FICHIER).st_mode & 0o077 == 0

    r, entetes = _connexion(client, compte["email"], compte["mot_de_passe"])
    assert r.status_code == 200, r.get_json()
    produit = _article(client, entetes, "Riz")
    _vente(client, entetes, produit, 2)
    assert client.get("/local/etat").get_json()["donnees"]["livraisons"] == 1

    # Un second démarrage ne recrée rien.
    with poste.app_context():
        assert svc.initialiser() is None


def test_changer_email_et_mot_de_passe_sans_internet(poste):
    client = poste.test_client()
    depart = client.get("/local/compte").get_json()["mot_de_passe"]
    _, entetes = _connexion(client, svc.EMAIL_LOCAL, depart)
    assert client.put("/local/email", json={"email": "pas-un-email"}, headers=entetes).status_code == 400
    assert client.put("/local/email", json={"email": "Moi@Boutique.test"}, headers=entetes).status_code == 200
    r = client.post("/auth/change_password", headers=entetes, json={
        "old_password": depart, "new_password": "NouveauPasse2026", "confirm_password": "NouveauPasse2026"})
    assert r.status_code == 200, r.get_json()
    compte = client.get("/local/compte").get_json()
    assert "mot_de_passe" not in compte and compte["email"] == "moi@boutique.test"
    assert _connexion(client, "moi@boutique.test", "NouveauPasse2026")[0].status_code == 200
    assert _connexion(client, svc.EMAIL_LOCAL, depart)[0].status_code == 401


def test_deux_ordinateurs_n_ont_pas_le_meme_mot_de_passe():
    assert svc._mot_de_passe() != svc._mot_de_passe()


def test_relier_refuse_sans_la_cle(poste):
    client = poste.test_client()
    assert client.post("/local/relier", json={"magasin_id": str(ObjectId())}).status_code == 403
    cle = {"X-Lumistok-Cle": TestConfig.SECRET_KEY}
    assert client.post("/local/relier", json={"magasin_id": str(ObjectId())}, headers=cle).status_code == 409
    assert client.get("/local/etat").get_json()["non_relie"]


def test_pas_de_compte_local_en_ligne(serveur):
    assert serveur.test_client().get("/local/compte").status_code == 404


def _tirer(serveur, poste, entetes):
    """Ce que fait la synchronisation de l'application : tout récupérer du serveur."""
    r = serveur.test_client().get("/sync/pull?limit=2000", headers=entetes)
    assert r.status_code == 200, r.get_json()
    recues = set()
    with poste.app_context(), db.connection(write=True) as connexion:
        for entree in r.get_json()["rows"]:
            table = tables[entree["table"]]
            connexion.execute(table.delete().where(table.c._id == entree["row"]["_id"]))
            connexion.execute(table.insert().values(**_ligne_sql(table, entree["row"])))
            recues.add((entree["table"], entree["row"]["_id"]))
    return recues


def _pousser(serveur, poste, entetes, recues):
    """Envoie les lignes locales que le serveur n'a pas données."""
    schema = serveur.test_client().get("/sync/schema", headers=entetes).get_json()["tables"]
    lignes = []
    with poste.app_context(), db.connection() as connexion:
        for regle in schema:
            if regle["direction"] == "pull":
                continue
            table = tables[regle["name"]]
            for ligne in connexion.execute(table.select()).mappings():
                if (regle["name"], ligne["_id"]) not in recues:
                    lignes.append({"table": regle["name"], "row": ligne_json(table, ligne)})
    r = serveur.test_client().post("/sync/push", json={"rows": lignes}, headers=entetes)
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def test_les_donnees_locales_rejoignent_le_magasin_en_ligne(poste, serveur):
    magasin, admin = serveur.ids["ligne"]
    with serveur.app_context():
        en_ligne = {"Authorization": f"Bearer {generate_token(user_id=admin, role='admin')}"}
    web = serveur.test_client()
    _categorie(web, en_ligne, "Alimentation")
    riz_en_ligne = _article(web, en_ligne, "Riz", code_barre="6001234567892")
    _vente(web, en_ligne, riz_en_ligne, 1)

    pc = poste.test_client()
    _, local = _connexion(pc, svc.EMAIL_LOCAL, pc.get("/local/compte").get_json()["mot_de_passe"])
    _categorie(pc, local, "alimentation")
    _categorie(pc, local, "Boissons")
    categories = {c["nom"].lower(): c["_id"] for c in pc.get("/categorie/", headers=local).get_json()}
    riz_local = _article(pc, local, "Riz", code_barre="6001234567892", categorie_id=categories["alimentation"])
    jus = _article(pc, local, "Jus", categorie_id=categories["boissons"])
    vente = _vente(pc, local, jus, 3)
    ancien = pc.get("/local/etat").get_json()
    with poste.app_context():
        locaux = [svc.actif()["magasin_id"], svc.actif()["admin_id"], categories["alimentation"]]

    recues = _tirer(serveur, poste, en_ligne)
    cle = {"X-Lumistok-Cle": TestConfig.SECRET_KEY}
    r = pc.post("/local/relier", json={"magasin_id": magasin}, headers=cle)
    assert r.status_code == 200, r.get_json()
    assert pc.get("/local/etat").get_json() == {"non_relie": False} and ancien["non_relie"]
    # Rejouer la liaison (coupure juste après) ne change rien.
    assert pc.post("/local/relier", json={"magasin_id": magasin}, headers=cle).get_json()["deja"]

    reponse = _pousser(serveur, poste, en_ligne, recues)
    assert reponse["rejected"] == []

    articles = {p["nom"]: p for p in web.get("/produits", headers=en_ligne).get_json()}
    assert set(articles) == {"Riz", "Riz (ordinateur)", "Jus"}
    assert articles["Riz"]["_id"] == riz_en_ligne and articles["Riz"]["quantite"] == 9  # vente en ligne intacte
    assert articles["Riz (ordinateur)"]["_id"] == riz_local and not articles["Riz (ordinateur)"].get("code_barre")
    assert articles["Riz (ordinateur)"]["categorie_nom"] == "Alimentation"
    assert articles["Jus"]["quantite"] == 7
    noms = sorted(c["nom"] for c in web.get("/categorie/", headers=en_ligne).get_json())
    assert noms == ["Alimentation", "Boissons"]
    ticket = web.get(f"/caisse/tickets/{vente}", headers=en_ligne)
    assert ticket.status_code == 200 and ticket.get_json()["vente"]["montant_total"] == 300

    with serveur.app_context():
        assert db.tables.livraisons.count_documents({"magasin_id": ObjectId(magasin)}) == 2
        assert db.tables.magasin.count_documents({}) == 2 and db.tables.users.count_documents({}) == 2
        assert db.tables.produits.count_documents({"magasin_id": ObjectId(serveur.ids["autre"][0])}) == 0
        passages = [c for c in db.tables.clients.find({"magasin_id": ObjectId(magasin)}) if c["nom"] == "Client divers"]
        assert len(passages) <= 1
    # Plus aucune trace des identifiants locaux sur l'ordinateur.
    with poste.app_context(), db.connection() as connexion:
        for table in tables.values():
            for ligne in connexion.execute(table.select()).mappings():
                assert not any(identifiant in str(dict(ligne)) for identifiant in locaux), table.name


def test_mot_de_passe_garde_pour_les_connexions_sans_internet(poste):
    """Le serveur n'envoie pas les mots de passe : la passerelle enregistre celui qu'il vient d'accepter."""
    client, cle = poste.test_client(), {"X-Lumistok-Cle": poste.config["SECRET_KEY"]}
    with poste.app_context():
        qui = str(db.tables.users.insert_one({
            "name": "Awa", "first_name": "", "email": "awa@boutique.test", "role": "admin", "is_active": True, "password": None,
            "magasin_id": db.tables.magasin.find_one({})["_id"], "token_version": 3, "created_at": datetime.utcnow()}).inserted_id)
    assert _connexion(client, "awa@boutique.test", "MotDePasse2026")[0].status_code == 401
    corps = {"user_id": qui, "mot_de_passe": "MotDePasse2026"}
    assert client.put("/local/mot-de-passe", json=corps).status_code == 403
    assert client.put("/local/mot-de-passe", json=corps, headers={"X-Lumistok-Cle": "autre"}).status_code == 403
    for faux in ({**corps, "user_id": str(ObjectId())}, {**corps, "user_id": None}, {**corps, "mot_de_passe": ""}):
        assert client.put("/local/mot-de-passe", json=faux, headers=cle).status_code == 404
    assert client.put("/local/mot-de-passe", json=corps, headers=cle).status_code == 200
    reponse, entetes = _connexion(client, "awa@boutique.test", "MotDePasse2026")
    assert reponse.status_code == 200
    # Enregistré de nouveau à la connexion suivante : la session ouverte continue.
    assert client.put("/local/mot-de-passe", json=corps, headers=cle).status_code == 200
    assert client.get("/produits", headers=entetes).status_code == 200
