"""Journal de sécurité : connexions, échecs, verrouillage, déconnexion, et résumé staff."""
from extensions import db
from services import audit_service
from tests.integration.test_auth import MOT_DE_PASSE, _bearer, _login, setup_auth  # noqa: F401


def _actions(app):
    with app.app_context():
        return [l["action"] for l in db.tables.audit_logs.find({}) if str(l.get("action", "")).startswith("auth.")]


def _lignes(app, action):
    with app.app_context():
        return list(db.tables.audit_logs.find({"action": action}))


def test_connexion_reussie_journalisee(client, app, setup_auth):
    assert _login(client).status_code == 200
    [ligne] = _lignes(app, "auth.login")
    assert ligne["acteur_id"] == setup_auth["admin_id"]
    assert ligne["magasin_id"] == setup_auth["magasin_id"]
    assert ligne["ip"]


def test_echecs_et_verrouillage_journalises_malgre_le_401(client, app, setup_auth):
    for _ in range(5):
        assert _login(client, password="mauvais").status_code == 401
    echecs = _lignes(app, "auth.login_failed")
    assert len(echecs) == 5
    assert echecs[-1]["details"]["echecs_consecutifs"] == 5
    assert len(_lignes(app, "auth.locked")) == 1
    # Compte verrouillé : la tentative suivante est bloquée et notée.
    assert _login(client).status_code == 429
    assert _lignes(app, "auth.login_blocked")[0]["details"]["raison"] == "compte_verrouille"
    # Aucun mot de passe dans le journal.
    with app.app_context():
        assert not any("mauvais" in str(l) or MOT_DE_PASSE in str(l) for l in db.tables.audit_logs.find({}))


def test_compte_inconnu_et_compte_inactif(client, app, setup_auth):
    assert _login(client, email="personne@test.com").status_code == 401
    assert _lignes(app, "auth.login_failed")[0]["details"] == {"raison": "compte_inconnu", "email": "personne@test.com"}
    assert _login(client, email="inactive@test.com").status_code == 403
    assert _lignes(app, "auth.login_refused")[0]["details"]["raison"] == "compte_inactif"


def test_deconnexion_journalisee(client, app, setup_auth):
    token = _login(client).get_json()["access_token"]
    assert client.post("/auth/logout", headers=_bearer(token), json={}).status_code == 200
    [ligne] = _lignes(app, "auth.logout")
    assert ligne["acteur_id"] == setup_auth["admin_id"]


def test_resume_staff(client, app, setup_auth):
    _login(client)
    for _ in range(2):
        _login(client, password="mauvais")
    token = _login(client, email="staff@test.com").get_json()["access_token"]
    r = client.get("/staff/audit/resume", headers=_bearer(token))
    assert r.status_code == 200
    d = r.get_json()
    assert d["connexions"] == 2 and d["comptes_connectes"] == 2
    assert d["echecs"] == 2 and d["verrouillages"] == 0
    assert d["recents"][0]["action"] == "auth.login"
    # Réservé au staff.
    admin = _login(client).get_json()["access_token"]
    assert client.get("/staff/audit/resume", headers=_bearer(admin)).status_code == 403


def test_adresse_suspecte(app, setup_auth, client):
    for _ in range(audit_service.SEUIL_ADRESSE_SUSPECTE):
        _login(client, email="inconnu@test.com")
    with app.app_context():
        suspects = audit_service.resume()["adresses_suspectes"]
    assert suspects and suspects[0]["echecs"] >= audit_service.SEUIL_ADRESSE_SUSPECTE
