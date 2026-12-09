"""« Se connecter en tant que » : ouverture, garde en lecture seule, révocation, audit."""
from datetime import datetime
from unittest.mock import patch

import pytest
from bson import ObjectId
from flask_jwt_extended import decode_token

from extensions import db
from services import impersonation_service
from utils.jwt_token import generate_token

MOT_DE_PASSE = "Motdepasse2026"


@pytest.fixture
def monde(app):
    with app.app_context():
        from models.user_model import UserModel
        actif, inactif = ObjectId(), ObjectId()
        for _id, nom, is_active in ((actif, "Boutique Active", True), (inactif, "Boutique Fermee", False)):
            db.tables.magasin.insert_one({"_id": _id, "denomination": nom, "is_active": is_active,
                                          "created_at": datetime.utcnow()})
        comptes = {"magasin_id": str(actif), "magasin_inactif": str(inactif)}
        modeles = [("staff", "staff", None, True), ("staff2", "staff", None, True),
                   ("admin", "admin", actif, True), ("manager", "manager", actif, True),
                   ("gerant", "gerant", actif, True), ("caissier", "caissier", actif, True),
                   ("inactif", "manager", actif, False), ("admin_ferme", "admin", inactif, True),
                   ("sans_magasin", "manager", None, True)]
        for cle, role, magasin, is_active in modeles:
            doc = {"name": cle, "first_name": "Test", "email": f"{cle}@test.com", "role": role,
                   "password": UserModel.hash_password(MOT_DE_PASSE), "is_active": is_active,
                   "created_at": datetime.utcnow()}
            if magasin:
                doc["magasin_id"] = magasin
            comptes[cle] = str(db.tables.users.insert_one(doc).inserted_id)
        yield comptes


def staff(monde, cle="staff"):
    return {"Authorization": f"Bearer {generate_token(user_id=monde[cle], role='staff')}"}


def bearer(jeton):
    return {"Authorization": f"Bearer {jeton}"}


def usurper(client, monde, cle="admin", qui="staff"):
    r = client.post(f"/staff/impersonate/{monde[cle]}", headers=staff(monde, qui))
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def lignes(app, action):
    with app.app_context():
        return list(db.tables.audit_logs.find({"action": action}))


# --------------------------------------------------------------------------- ouverture
def test_ouverture_rend_un_jeton_de_30_minutes_sans_refresh_token(client, app, monde):
    d = usurper(client, monde)
    assert "refresh_token" not in d
    assert d["role"] == "admin" and d["email"] == "admin@test.com" and d["id"] == monde["admin"]
    assert d["magasin_id"] == monde["magasin_id"] and d["denomination_magasin"] == "Boutique Active"
    assert d["impersonation"] is True and d["imp_by"] == monde["staff"] and d["expires_in"] == 1800
    with app.app_context():
        claims = decode_token(d["access_token"])
    assert claims["sub"] == monde["admin"] and claims["role"] == "admin" and claims["imp_by"] == monde["staff"]
    assert claims["exp"] - claims["iat"] == 1800
    me = client.get("/users/me", headers=bearer(d["access_token"]))
    assert me.status_code == 200 and me.get_json()["email"] == "admin@test.com"


@pytest.mark.parametrize("role", ["admin", "caissier"])
def test_un_non_staff_ne_peut_pas_ouvrir_de_session(client, monde, role):
    h = bearer(generate_token(user_id=monde[role], role=role))
    assert client.post(f"/staff/impersonate/{monde['manager']}", headers=h).status_code == 403


@pytest.mark.parametrize("cible, statut, code", [
    ("staff2", 403, "impersonation_forbidden"),
    ("inactif", 409, "user_inactive"),
    ("admin_ferme", 409, "store_inactive"),
])
def test_cibles_refusees(client, app, monde, cible, statut, code):
    r = client.post(f"/staff/impersonate/{monde[cible]}", headers=staff(monde))
    assert r.status_code == statut and r.get_json()["code"] == code
    assert "access_token" not in r.get_json()
    assert lignes(app, "impersonation.start") == []


@pytest.mark.parametrize("identifiant", [str(ObjectId()), "pas-un-id"])
def test_cible_inconnue_ou_invalide(client, monde, identifiant):
    r = client.post(f"/staff/impersonate/{identifiant}", headers=staff(monde))
    assert r.status_code == 404 and r.get_json()["code"] == "user_not_found"


# --------------------------------------------------------------------------- garde en lecture seule
@pytest.fixture
def session_admin(client, monde):
    return bearer(usurper(client, monde)["access_token"])


BLOQUEES = [
    ("post", "/auth/change_password", {"old_password": MOT_DE_PASSE, "new_password": "Autre2026xx", "confirm_password": "Autre2026xx"}),
    ("post", "/auth/2fa/initialiser", {}),
    ("post", "/auth/logout_all", {}),
    ("delete", "/users/{manager}", None),
    ("post", "/users/reset-password/{manager}", {}),
    ("put", "/users/{manager}", {"email": "pirate@test.com"}),
    ("post", "/users/create_staff", {"name": "A", "first_name": "B", "email": "c@test.com"}),
    ("post", "/billing/subscribe", {"plan_code": "pro", "period": "monthly"}),
    ("put", "/billing/auto-renew", {"enabled": True}),
    ("post", "/billing/topups", {"amount_usd": 10}),
]


@pytest.mark.parametrize("methode, url, corps", BLOQUEES)
def test_operations_bloquees_en_session_en_tant_que(client, monde, session_admin, methode, url, corps):
    r = getattr(client, methode)(url.format(**monde), headers=session_admin, json=corps)
    assert r.status_code == 403, (url, r.status_code, r.get_json())
    d = r.get_json()
    assert d["code"] == "impersonation_read_only" and d["message"]


def test_decorateur_de_securite_bloque_meme_sans_la_garde_centrale(client, monde, session_admin):
    # Si la garde centrale ne voyait pas la requête, le décorateur de la route la refuse quand même.
    with patch.object(impersonation_service, "regle_bloquante", return_value=None):
        r = client.post("/auth/2fa/initialiser", headers=session_admin)
        assert r.status_code == 403 and r.get_json()["code"] == "impersonation_read_only"
        r = client.delete(f"/users/{monde['manager']}", headers=session_admin)
        assert r.status_code == 403 and r.get_json()["code"] == "impersonation_read_only"
        r = client.post("/auth/logout_all", headers=session_admin)
        assert r.status_code == 403 and r.get_json()["code"] == "impersonation_read_only"


def test_le_reste_se_comporte_comme_l_utilisateur(client, app, monde, session_admin):
    assert client.get("/users/me", headers=session_admin).status_code == 200
    assert client.put("/users/me", headers=session_admin, json={"telephone": "+237690123456"}).status_code == 200
    # Modifier le nom d'un collègue : permis (l'email, lui, est refusé plus haut).
    assert client.put(f"/users/{monde['manager']}", headers=session_admin, json={"first_name": "Nouveau"}).status_code == 200
    with patch("services.user_service.envoyer_invitation", return_value=True):
        r = client.post("/users/create_caissier", headers=session_admin,
                        json={"name": "Ngono", "first_name": "Alice", "email": "alice@test.com"})
    assert r.status_code == 201, r.get_json()


def test_les_paiements_de_vente_ne_sont_pas_bloques(client, monde, session_admin):
    for url in ("/livraisons/ajouter-paiement/" + str(ObjectId()), "/caisse/ventes/" + str(ObjectId()) + "/paiement"):
        r = client.post(url, headers=session_admin, json={"montant": 1000, "methode_paiement": "cash"})
        assert r.status_code != 403 or r.get_json().get("code") != "impersonation_read_only", url


# --------------------------------------------------------------------------- révocation
def _statut(client, jeton):
    return client.get("/users/me", headers=bearer(jeton)).status_code


def test_le_jeton_cesse_quand_le_staff_est_desactive(client, app, monde):
    jeton = usurper(client, monde)["access_token"]
    assert _statut(client, jeton) == 200
    with app.app_context():
        db.tables.users.update_one({"_id": ObjectId(monde["staff"])}, {"$set": {"is_active": False}})
    assert _statut(client, jeton) == 401


def test_le_jeton_cesse_quand_les_sessions_du_staff_sont_fermees(client, app, monde):
    jeton = usurper(client, monde)["access_token"]
    with app.app_context():
        db.tables.users.update_one({"_id": ObjectId(monde["staff"])}, {"$inc": {"token_version": 1}})
    assert _statut(client, jeton) == 401


def test_le_jeton_cesse_quand_le_compte_vise_est_desactive(client, app, monde):
    jeton = usurper(client, monde)["access_token"]
    assert client.put(f"/users/deactivate-user/{monde['admin']}", headers=staff(monde)).status_code == 200
    assert _statut(client, jeton) == 401


def test_une_claim_imp_by_inventee_est_refusee(client, app, monde):
    from flask_jwt_extended import create_access_token
    with app.app_context():
        faux = create_access_token(identity=monde["admin"], additional_claims={
            "role": "admin", "tv": 0, "imp_by": monde["manager"], "imp_tv": 0})  # imp_by n'est pas un staff
        sans_version = create_access_token(identity=monde["admin"], additional_claims={
            "role": "admin", "tv": 0, "imp_by": monde["staff"]})
    assert _statut(client, faux) == 401
    assert _statut(client, sans_version) == 401


# --------------------------------------------------------------------------- fin de session
def test_quitter_rend_un_jeton_staff_et_revoque_la_session(client, app, monde):
    d = usurper(client, monde)
    r = client.post("/auth/impersonation/stop", headers=bearer(d["access_token"]))
    assert r.status_code == 200, r.get_json()
    sortie = r.get_json()
    assert sortie["role"] == "staff" and sortie["id"] == monde["staff"] and sortie["email"] == "staff@test.com"
    with app.app_context():
        claims = decode_token(sortie["access_token"])
    assert claims["role"] == "staff" and "imp_by" not in claims and claims["sub"] == monde["staff"]
    assert client.get("/staff/audit", headers=bearer(sortie["access_token"])).status_code == 200
    # L'ancien jeton « en tant que » ne marche plus.
    assert _statut(client, d["access_token"]) == 401


def test_quitter_sans_session_en_tant_que_est_refuse(client, monde):
    r = client.post("/auth/impersonation/stop", headers=staff(monde))
    assert r.status_code == 400 and r.get_json()["code"] == "not_impersonating"
    assert client.post("/auth/impersonation/stop").status_code == 401


# --------------------------------------------------------------------------- audit
def test_debut_et_fin_sont_journalises(client, app, monde):
    d = usurper(client, monde, "manager")
    client.post("/auth/impersonation/stop", headers=bearer(d["access_token"]))
    debut, fin = lignes(app, "impersonation.start")[0], lignes(app, "impersonation.end")[0]
    for ligne in (debut, fin):
        assert ligne["acteur_id"] == monde["staff"] and ligne["acteur_role"] == "staff"
        assert ligne["cible_type"] == "utilisateur" and ligne["cible_id"] == monde["manager"]
        assert ligne["magasin_id"] == monde["magasin_id"]
    assert debut["details"]["email"] == "manager@test.com" and debut["details"]["duree_minutes"] == 30
    assert debut["details"]["role"] == "manager" and debut["details"]["magasin"] == "Boutique Active"


def test_une_action_faite_en_session_en_tant_que_est_attribuee_au_staff(client, app, monde, session_admin):
    assert client.put(f"/users/deactivate-user/{monde['gerant']}", headers=session_admin).status_code == 200
    ligne = lignes(app, "user.deactivate")[0]
    assert ligne["acteur_id"] == monde["staff"] and ligne["acteur_role"] == "staff"
    assert ligne["details"]["en_tant_que"] == monde["admin"]