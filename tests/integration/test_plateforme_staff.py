"""Outils de plateforme du staff : journal d'audit, réglages, maintenance, licence par défaut."""
import csv
import io
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from bson import ObjectId

from extensions import db
from services import audit_service, platform_service
from utils.jwt_token import generate_token


@pytest.fixture
def monde(app):
    """Un staff, un magasin actif avec son admin, un manager, un gérant et un caissier."""
    with app.app_context():
        magasin_id = ObjectId()
        db.tables.magasin.insert_one({
            "_id": magasin_id, "denomination": "Boutique Test", "is_active": True, "email": "boutique@test.com",
            "ville": "Douala", "licence": {"max_managers": 2, "max_livreurs": 2, "max_caissiers": 2},
            "created_at": datetime.utcnow()})
        comptes = {"magasin_id": str(magasin_id)}
        for role in ("staff", "admin", "manager", "gerant", "caissier"):
            doc = {"name": role.capitalize(), "first_name": "Test", "email": f"{role}@test.com", "role": role,
                   "password": "hash", "is_active": True, "created_at": datetime.utcnow()}
            if role != "staff":
                doc["magasin_id"] = magasin_id
            comptes[role] = str(db.tables.users.insert_one(doc).inserted_id)
        yield comptes


def en_tete(monde, role):
    return {"Authorization": f"Bearer {generate_token(user_id=monde[role], role=role)}"}


def lignes_audit(app, **filtre):
    with app.app_context():
        return list(db.tables.audit_logs.find(filtre))


# --------------------------------------------------------------------------- accès
@pytest.mark.parametrize("methode, url", [
    ("get", "/staff/audit"), ("get", "/staff/audit/export"),
    ("get", "/staff/settings"), ("put", "/staff/settings"),
])
@pytest.mark.parametrize("role", ["admin", "manager", "gerant", "caissier"])
def test_les_routes_staff_refusent_les_autres_roles(client, monde, methode, url, role):
    reponse = getattr(client, methode)(url, headers=en_tete(monde, role), json={"maintenance": {"active": True}})
    assert reponse.status_code == 403


@pytest.mark.parametrize("methode, url", [
    ("get", "/staff/audit"), ("get", "/staff/audit/export"), ("get", "/staff/settings"),
    ("put", "/staff/settings"), ("post", "/staff/impersonate/x"),
])
def test_les_routes_staff_exigent_une_connexion(client, monde, methode, url):
    assert getattr(client, methode)(url).status_code == 401


def test_le_journal_n_est_ni_modifiable_ni_supprimable_par_l_api(client, monde):
    h = en_tete(monde, "staff")
    for methode in ("put", "patch", "delete", "post"):
        assert getattr(client, methode)("/staff/audit", headers=h, json={}).status_code == 405
        assert getattr(client, methode)("/staff/audit/abc", headers=h, json={}).status_code in (404, 405)


# --------------------------------------------------------------------------- assistant d'audit
def test_enregistrer_ne_leve_jamais_d_erreur(app):
    with app.app_context():
        with patch("database.backend.Repository.insert_one", side_effect=RuntimeError("base en panne")):
            assert audit_service.enregistrer(None, "test.action") is None
        assert audit_service.enregistrer(None, None) is None  # pas d'action


def test_enregistrer_hors_requete_et_retire_les_secrets(app, monde):
    with app.app_context():
        identifiant = audit_service.enregistrer(
            monde["admin"], "test.action", "magasin", monde["magasin_id"], magasin_id=monde["magasin_id"],
            details={"nom": "x", "password": "secret", "jeton_2fa": "t", "imbrique": {"token": "t", "ok": 1},
                     "date": datetime(2026, 12, 9, 10, 0), "oid": ObjectId()})
        assert identifiant
        ligne = db.tables.audit_logs.find_one({"_id": ObjectId(identifiant)})
    assert ligne["acteur_id"] == monde["admin"] and ligne["acteur_role"] == "admin"
    assert ligne["acteur_nom"] == "Test Admin"
    assert ligne["ip"] is None and ligne["cible_type"] == "magasin"
    assert ligne["details"]["nom"] == "x" and ligne["details"]["imbrique"] == {"ok": 1}
    assert "password" not in ligne["details"] and "jeton_2fa" not in ligne["details"]
    assert ligne["details"]["date"] == "2026-12-09T10:00:00" and isinstance(ligne["details"]["oid"], str)


def test_sans_acteur_ni_requete_l_acteur_est_le_systeme(app):
    with app.app_context():
        identifiant = audit_service.enregistrer(None, "subscription.expiry")
        ligne = db.tables.audit_logs.find_one({"_id": ObjectId(identifiant)})
    assert ligne["acteur_role"] == "systeme" and ligne["acteur_id"] is None


# --------------------------------------------------------------------------- évènements journalisés
def test_desactivation_et_activation_d_un_compte_sont_tracees(client, app, monde):
    h = en_tete(monde, "staff")
    assert client.put(f"/users/deactivate-user/{monde['manager']}", headers=h).status_code == 200
    with patch("services.user_service.envoyer_invitation", return_value=True):
        assert client.put(f"/users/activate-user/{monde['manager']}", headers=h).status_code == 200
    desactive = lignes_audit(app, action="user.deactivate")[0]
    assert desactive["acteur_id"] == monde["staff"] and desactive["acteur_role"] == "staff"
    assert desactive["cible_type"] == "utilisateur" and desactive["cible_id"] == monde["manager"]
    assert desactive["magasin_id"] == monde["magasin_id"] and desactive["ip"]
    assert desactive["details"] == {"role": "manager", "email": "manager@test.com"}
    assert len(lignes_audit(app, action="user.activate")) == 1


def test_une_action_refusee_n_est_pas_journalisee(client, app, monde):
    # Un admin ne peut pas désactiver son propre compte : 400, aucune ligne.
    r = client.put(f"/users/deactivate-user/{monde['admin']}", headers=en_tete(monde, "admin"))
    assert r.status_code == 400
    assert lignes_audit(app, action="user.deactivate") == []


def test_suppression_d_un_utilisateur_tracee(client, app, monde):
    r = client.delete(f"/users/{monde['manager']}", headers=en_tete(monde, "staff"))
    assert r.status_code == 200
    ligne = lignes_audit(app, action="user.delete")[0]
    assert ligne["cible_id"] == monde["manager"] and ligne["details"]["email"] == "manager@test.com"


def test_reinitialisation_2fa_tracee(client, app, monde):
    r = client.delete(f"/users/{monde['manager']}/deux-facteurs", headers=en_tete(monde, "staff"))
    assert r.status_code == 200
    ligne = lignes_audit(app, action="user.2fa_reset")[0]
    assert ligne["acteur_role"] == "staff" and ligne["cible_id"] == monde["manager"]


def test_creation_d_un_compte_staff_tracee(client, app, monde):
    with patch("services.user_service.envoyer_invitation", return_value=True):
        r = client.post("/users/create_staff", headers=en_tete(monde, "staff"),
                        json={"name": "Nouveau", "first_name": "Staff", "email": "nouveau-staff@test.com"})
    assert r.status_code == 201
    ligne = lignes_audit(app, action="staff.create")[0]
    assert ligne["cible_id"] == r.get_json()["user_id"] and ligne["acteur_id"] == monde["staff"]


def test_creation_d_un_caissier_par_l_admin_tracee(client, app, monde):
    with patch("services.user_service.envoyer_invitation", return_value=True):
        r = client.post("/users/create_caissier", headers=en_tete(monde, "admin"),
                        json={"name": "Ngono", "first_name": "Alice", "email": "alice@test.com"})
    assert r.status_code == 201, r.get_json()
    ligne = lignes_audit(app, action="user.create")[0]
    assert ligne["acteur_id"] == monde["admin"] and ligne["magasin_id"] == monde["magasin_id"]
    assert ligne["details"] == {"role": "caissier", "email": "alice@test.com"}


def test_magasin_activation_archivage_suppression_tracees(client, app, monde):
    h, mag = en_tete(monde, "staff"), monde["magasin_id"]
    assert client.put(f"/magasin/{mag}/toggle-status", headers=h).status_code == 200
    assert client.put(f"/magasin/{mag}/toggle-status", headers=h).status_code == 200
    assert client.delete(f"/magasin/delete/{mag}", headers=h).status_code == 200
    assert client.delete(f"/magasin/delete/{mag}/permanent", headers=h).status_code == 200
    actions = [l["action"] for l in sorted(lignes_audit(app, magasin_id=mag), key=lambda l: l["created_at"])]
    assert actions == ["store.deactivate", "store.activate", "store.archive", "store.delete"]
    # Le journal du magasin survit à la suppression définitive de ses données.
    assert lignes_audit(app, action="store.delete")[0]["details"]["denomination"] == "Boutique Test"


def test_changement_de_licence_et_de_fiche_traces_avec_avant_apres(client, app, monde):
    mag = monde["magasin_id"]
    r = client.put(f"/magasin/update/{mag}", headers=en_tete(monde, "staff"),
                   json={"ville": "Yaoundé", "licence": {"max_managers": 3, "max_livreurs": 2, "max_caissiers": 5}})
    assert r.status_code == 200, r.get_json()
    licence = lignes_audit(app, action="store.licence")[0]
    assert licence["details"]["avant"]["max_managers"] == 2 and licence["details"]["apres"]["max_managers"] == 3
    fiche = lignes_audit(app, action="store.update")[0]
    assert fiche["details"]["champs"] == {"ville": {"avant": "Douala", "apres": "Yaoundé"}}
    # Rien n'a changé : aucune nouvelle ligne.
    client.put(f"/magasin/update/{mag}", headers=en_tete(monde, "staff"), json={"ville": "Yaoundé"})
    assert len(lignes_audit(app, action="store.update")) == 1


FORMULAIRE = {
    "denomination": "Boutique Nouvelle", "pays": "Cameroun", "country_code": "CM", "ville": "Douala",
    "quartier": "Akwa", "email": "nouvelle@test.com", "telephone": "+237699999997", "activité": "Quincaillerie",
    "devise": "XAF", "admin_name": "Mballa", "admin_first_name": "Awa", "admin_email": "admin-nouvelle@test.com",
}


def _creer_magasin(client, headers, **changes):
    with patch("services.user_service.envoyer_invitation", return_value=True):
        return client.post("/magasin/create", data={**FORMULAIRE, **changes}, headers=headers,
                           content_type="multipart/form-data")


def test_creation_de_magasin_tracee(client, app, monde):
    r = _creer_magasin(client, en_tete(monde, "staff"), nombre_manager="1", nombre_livreur="1", nombre_caissier="4")
    assert r.status_code == 201, r.get_json()
    ligne = lignes_audit(app, action="store.create")[0]
    assert ligne["cible_id"] == r.get_json()["magasin_id"] and ligne["acteur_id"] == monde["staff"]
    assert ligne["details"]["licence"] == {"max_managers": 1, "max_livreurs": 1, "max_caissiers": 4}


# --------------------------------------------------------------------------- licence par défaut
def test_licence_par_defaut_appliquee_sans_limites_explicites(client, app, monde):
    h = en_tete(monde, "staff")
    assert client.put("/staff/settings", headers=h, json={
        "licence_defaut": {"max_managers": 4, "max_livreurs": 3, "max_caissiers": 7}}).status_code == 200
    r = _creer_magasin(client, h)
    assert r.status_code == 201, r.get_json()
    with app.app_context():
        magasin = db.tables.magasin.find_one({"_id": ObjectId(r.get_json()["magasin_id"])})
    assert magasin["licence"] == {"max_managers": 4, "max_livreurs": 3, "max_caissiers": 7}


def test_limites_explicites_priment_sur_la_licence_par_defaut(client, app, monde):
    h = en_tete(monde, "staff")
    client.put("/staff/settings", headers=h, json={"licence_defaut": {"max_managers": 9}})
    r = _creer_magasin(client, h, nombre_manager="1", nombre_livreur="2", nombre_caissier="0")
    assert r.status_code == 201, r.get_json()
    with app.app_context():
        magasin = db.tables.magasin.find_one({"_id": ObjectId(r.get_json()["magasin_id"])})
    assert magasin["licence"] == {"max_managers": 1, "max_livreurs": 2, "max_caissiers": 0}


def test_inscription_publique_prend_la_licence_par_defaut(client, app, monde):
    client.put("/staff/settings", headers=en_tete(monde, "staff"),
               json={"licence_defaut": {"max_managers": 5, "max_livreurs": 6, "max_caissiers": 7}})
    with patch("services.magasin_service.send_registration_pending_email"):
        r = client.post("/magasin/register", json={**FORMULAIRE, "accepte_conditions": True})
    assert r.status_code == 201, r.get_json()
    with app.app_context():
        magasin = db.tables.magasin.find_one({"_id": ObjectId(r.get_json()["magasin_id"])})
    assert magasin["licence"] == {"max_managers": 5, "max_livreurs": 6, "max_caissiers": 7}
    ligne = lignes_audit(app, action="store.create")[0]
    assert ligne["acteur_role"] == "systeme" and ligne["details"]["source"] == "inscription_publique"


def test_licence_par_defaut_d_usine(client, app, monde):
    r = _creer_magasin(client, en_tete(monde, "staff"))
    assert r.status_code == 201, r.get_json()
    with app.app_context():
        magasin = db.tables.magasin.find_one({"_id": ObjectId(r.get_json()["magasin_id"])})
    assert magasin["licence"] == {"max_managers": 2, "max_livreurs": 2, "max_caissiers": 2}


# --------------------------------------------------------------------------- GET /staff/audit
def _ecrire(app, monde, n=3):
    with app.app_context():
        for i in range(n):
            audit_service.enregistrer(monde["staff"], "store.update", "magasin", monde["magasin_id"],
                                      magasin_id=monde["magasin_id"], details={"i": i})
        audit_service.enregistrer(monde["admin"], "user.create", "utilisateur", monde["manager"],
                                  details={"email": "a_b%c@test.com"})


def test_liste_paginee_du_plus_recent_au_plus_ancien(client, app, monde):
    _ecrire(app, monde, 5)
    r = client.get("/staff/audit?limit=2&page=1", headers=en_tete(monde, "staff"))
    d = r.get_json()
    assert r.status_code == 200
    assert (d["total"], d["page"], d["limit"], d["pages"]) == (6, 1, 2, 3)
    assert [i["action"] for i in d["items"]] == ["user.create", "store.update"]
    assert set(d["items"][0]) == {"id", "acteur_id", "acteur_nom", "acteur_role", "action", "cible_type",
                                  "cible_id", "magasin_id", "details", "ip", "created_at"}
    assert d["items"][0]["created_at"].endswith("Z")
    page3 = client.get("/staff/audit?limit=2&page=3", headers=en_tete(monde, "staff")).get_json()
    assert len(page3["items"]) == 2 and page3["items"][-1]["details"] == {"i": 0}


def test_filtres_du_journal(client, app, monde):
    _ecrire(app, monde)
    h = en_tete(monde, "staff")

    def total(query):
        r = client.get(f"/staff/audit?{query}", headers=h)
        assert r.status_code == 200, r.get_json()
        return r.get_json()["total"]

    assert total("action=store.update") == 3
    assert total("action=store") == 3  # groupe
    assert total("action=store,user") == 4
    assert total(f"magasin_id={monde['magasin_id']}") == 3
    assert total(f"acteur_id={monde['admin']}") == 1
    assert total("q=a_b%25c") == 1  # % et _ sont cherchés tels quels
    assert total("q=TEST ADMIN") == 1  # insensible à la casse
    assert total("q=inexistant") == 0
    aujourdhui = datetime.utcnow().strftime("%Y-%m-%d")
    demain = (datetime.utcnow() + timedelta(days=1)).strftime("%Y-%m-%d")
    hier = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d")
    assert total(f"from={aujourdhui}&to={aujourdhui}") == 4  # le jour final est inclus
    assert total(f"from={demain}") == 0
    assert total(f"to={hier}") == 0


@pytest.mark.parametrize("query", ["from=pas-une-date", "to=2026-13-45", "page=abc", "limit=x"])
def test_parametres_invalides_repondent_400(client, monde, query):
    assert client.get(f"/staff/audit?{query}", headers=en_tete(monde, "staff")).status_code == 400


def test_limite_plafonnee(client, app, monde):
    _ecrire(app, monde, 1)
    d = client.get("/staff/audit?limit=100000&page=0", headers=en_tete(monde, "staff")).get_json()
    assert d["limit"] == audit_service.LIMITE_MAX and d["page"] == 1


# --------------------------------------------------------------------------- export CSV
def test_export_csv_protege_contre_l_injection_de_formule(client, app, monde):
    with app.app_context():
        for valeur in ("=HYPERLINK(\"http://x\")", "+33 1 23", "-1+1", "@SUM(A1)", "normal", "\t=tab"):
            audit_service.enregistrer(monde["staff"], "test.csv", "magasin", valeur, details={"nom": valeur})
    r = client.get("/staff/audit/export?action=test.csv", headers=en_tete(monde, "staff"))
    assert r.status_code == 200
    assert r.mimetype == "text/csv" and "attachment" in r.headers["Content-Disposition"]
    texte = r.data.decode("utf-8-sig")
    lignes = list(csv.reader(io.StringIO(texte)))
    assert lignes[0] == list(audit_service.COLONNES_CSV)
    cibles = {l[6] for l in lignes[1:]}
    assert cibles == {"'=HYPERLINK(\"http://x\")", "'+33 1 23", "'-1+1", "'@SUM(A1)", "normal", "'\t=tab"}
    for ligne in lignes[1:]:
        for cellule in ligne:
            assert cellule[:1] not in ("=", "+", "-", "@", "\t", "\r")
    assert lignes[1][4] == "test.csv"


def test_export_csv_applique_les_filtres_et_le_nom_est_protege(client, app, monde):
    with app.app_context():
        audit_service.enregistrer({"_id": ObjectId(), "name": "=cmd", "first_name": "", "role": "staff"}, "test.a")
        audit_service.enregistrer(monde["staff"], "test.b")
    texte = client.get("/staff/audit/export?action=test.a", headers=en_tete(monde, "staff")).data.decode("utf-8-sig")
    lignes = list(csv.reader(io.StringIO(texte)))
    assert len(lignes) == 2 and lignes[1][1] == "'=cmd"
    assert client.get("/staff/audit/export?from=nope", headers=en_tete(monde, "staff")).status_code == 400


def test_proteger_cellule_csv():
    assert audit_service.proteger_cellule_csv(None) == ""
    assert audit_service.proteger_cellule_csv(5) == "5"
    assert audit_service.proteger_cellule_csv("=1+1") == "'=1+1"
    assert audit_service.proteger_cellule_csv("a=b") == "a=b"


# --------------------------------------------------------------------------- réglages
def test_reglages_par_defaut(client, monde):
    d = client.get("/staff/settings", headers=en_tete(monde, "staff")).get_json()
    assert d["maintenance"] == {"active": False, "message": ""}
    assert d["licence_defaut"] == {"max_managers": 2, "max_livreurs": 2, "max_caissiers": 2}
    assert d["annonce"] == {"active": False, "niveau": "info", "texte": ""}
    assert d["enforce_subscription"] is False


def test_modification_partielle_fusionnee_et_auditee_avant_apres(client, app, monde):
    h = en_tete(monde, "staff")
    r = client.put("/staff/settings", headers=h, json={
        "annonce": {"active": True, "niveau": "warning", "texte": "  Coupure ce soir  "},
        "licence_defaut": {"max_caissiers": 5}, "enforce_subscription": True})
    assert r.status_code == 200, r.get_json()
    d = r.get_json()
    assert d["annonce"] == {"active": True, "niveau": "warning", "texte": "Coupure ce soir"}
    assert d["licence_defaut"] == {"max_managers": 2, "max_livreurs": 2, "max_caissiers": 5}
    assert d["enforce_subscription"] is True and d["updated_by"] == monde["staff"]
    assert d["updated_at"].endswith("Z")
    assert client.get("/staff/settings", headers=h).get_json()["annonce"]["texte"] == "Coupure ce soir"
    ligne = lignes_audit(app, action="settings.update")[0]
    assert ligne["acteur_id"] == monde["staff"]
    modifs = ligne["details"]["modifications"]
    assert modifs["licence_defaut.max_caissiers"] == {"avant": 2, "apres": 5}
    assert modifs["enforce_subscription"] == {"avant": False, "apres": True}
    assert modifs["annonce.texte"] == {"avant": "", "apres": "Coupure ce soir"}
    # Un second enregistrement identique n'ajoute rien au journal.
    client.put("/staff/settings", headers=h, json={"licence_defaut": {"max_caissiers": 5}})
    assert len(lignes_audit(app, action="settings.update")) == 1


def test_nombres_ramenes_dans_la_plage(client, monde):
    h = en_tete(monde, "staff")
    d = client.put("/staff/settings", headers=h, json={"licence_defaut": {
        "max_managers": 0, "max_livreurs": 999999, "max_caissiers": "-4"}}).get_json()
    assert d["licence_defaut"] == {"max_managers": 1, "max_livreurs": 1000, "max_caissiers": 0}


@pytest.mark.parametrize("corps, champ", [
    ({"maintenance": {"active": "oui"}}, "maintenance.active"),
    ({"maintenance": {"message": "x" * 501}}, "maintenance.message"),
    ({"maintenance": {"message": 5}}, "maintenance.message"),
    ({"maintenance": "on"}, "maintenance"),
    ({"annonce": {"niveau": "danger"}}, "annonce.niveau"),
    ({"annonce": {"active": True}}, "annonce.texte"),
    ({"annonce": {"texte": "y" * 501}}, "annonce.texte"),
    ({"licence_defaut": {"max_managers": "beaucoup"}}, "licence_defaut.max_managers"),
    ({"licence_defaut": {"max_livreurs": 2.5}}, "licence_defaut.max_livreurs"),
    ({"licence_defaut": {"max_caissiers": True}}, "licence_defaut.max_caissiers"),
    ({"licence_defaut": {"max_autre": 1}}, "licence_defaut.max_autre"),
    ({"enforce_subscription": "true"}, "enforce_subscription"),
    ({"inconnu": 1}, "inconnu"),
])
def test_validation_des_reglages(client, app, monde, corps, champ):
    r = client.put("/staff/settings", headers=en_tete(monde, "staff"), json=corps)
    assert r.status_code == 400
    assert champ in r.get_json()["errors"]
    assert lignes_audit(app, action="settings.update") == []


@pytest.mark.parametrize("corps", [None, {}, []])
def test_corps_vide_refuse(client, monde, corps):
    r = client.put("/staff/settings", headers=en_tete(monde, "staff"), json=corps)
    assert r.status_code == 400


# --------------------------------------------------------------------------- /platform/status
def test_statut_public_sans_secret(client, monde):
    client.put("/staff/settings", headers=en_tete(monde, "staff"), json={
        "maintenance": {"active": True, "message": "Retour à 18 h"},
        "annonce": {"active": True, "niveau": "info", "texte": "Nouveauté"},
        "licence_defaut": {"max_managers": 9}, "enforce_subscription": True})
    r = client.get("/platform/status")  # sans connexion
    assert r.status_code == 200
    assert r.get_json() == {"maintenance": {"active": True, "message": "Retour à 18 h"},
                            "annonce": {"active": True, "niveau": "info", "texte": "Nouveauté"}}


def test_statut_public_message_par_defaut(client, monde):
    d = client.get("/platform/status").get_json()
    assert d["maintenance"]["active"] is False and "Lumistok" in d["maintenance"]["message"]


def test_statut_public_lisible_par_un_caissier(client, monde):
    # La liste blanche du caissier laisse passer /platform/.
    assert client.get("/platform/status", headers=en_tete(monde, "caissier")).status_code == 200


# --------------------------------------------------------------------------- maintenance
@pytest.fixture
def maintenance(client, monde):
    r = client.put("/staff/settings", headers=en_tete(monde, "staff"),
                   json={"maintenance": {"active": True, "message": "Maintenance en cours"}})
    assert r.status_code == 200
    return monde


@pytest.mark.parametrize("role", ["admin", "manager", "gerant", "caissier"])
def test_maintenance_bloque_les_comptes_non_staff(client, maintenance, role):
    for methode, url in (("get", "/users/me"), ("get", "/dashboard/stats"), ("post", "/users/create_caissier"),
                         ("get", "/inconnue")):
        r = getattr(client, methode)(url, headers=en_tete(maintenance, role))
        assert r.status_code == 503, (url, r.get_json())
        assert r.get_json()["code"] == "maintenance" and r.get_json()["message"] == "Maintenance en cours"


def test_maintenance_bloque_aussi_les_appels_sans_connexion(client, maintenance):
    for methode, url in (("get", "/users/me"), ("post", "/auth/forgot_password"), ("post", "/contact"),
                         ("post", "/magasin/register"), ("post", "/auth/refresh")):
        r = getattr(client, methode)(url, json={})
        assert r.status_code == 503 and r.get_json()["code"] == "maintenance", url


def test_maintenance_laisse_passer_le_staff_et_le_statut(client, maintenance):
    h = en_tete(maintenance, "staff")
    assert client.get("/users/me", headers=h).status_code == 200
    assert client.get("/staff/settings", headers=h).status_code == 200
    assert client.get("/staff/audit", headers=h).status_code == 200
    statut = client.get("/platform/status")
    assert statut.status_code == 200 and statut.get_json()["maintenance"]["active"] is True


def test_maintenance_laisse_passer_le_webhook_de_paiement(app, maintenance):
    # Route du webhook (agent facturation) : même absente, la garde ne doit pas répondre 503.
    client = app.test_client()
    r = client.post("/billing/camerpay/webhook", json={})
    assert r.status_code != 503


def test_maintenance_jeton_expire_du_staff_recoit_401_pas_503(client, app, monde, maintenance):
    from datetime import timedelta
    from flask_jwt_extended import create_access_token
    with app.app_context():
        jeton = create_access_token(identity=monde["staff"], additional_claims={"role": "staff", "tv": 0},
                                    expires_delta=timedelta(seconds=-10))
    r = client.get("/users/me", headers={"Authorization": f"Bearer {jeton}"})
    assert r.status_code == 401


def test_options_cors_passe_en_maintenance(client, maintenance):
    assert client.options("/users/me", headers={"Origin": "http://localhost:5173",
                                                "Access-Control-Request-Method": "GET"}).status_code != 503


def test_fin_de_maintenance_rend_l_acces_immediatement(client, maintenance):
    assert client.get("/users/me", headers=en_tete(maintenance, "admin")).status_code == 503
    client.put("/staff/settings", headers=en_tete(maintenance, "staff"), json={"maintenance": {"active": False}})
    assert client.get("/users/me", headers=en_tete(maintenance, "admin")).status_code == 200


MOT_DE_PASSE = "Motdepasse2026"


@pytest.fixture
def comptes_connectables(app, monde):
    with app.app_context():
        from models.user_model import UserModel
        for role in ("staff", "admin"):
            db.tables.users.update_one({"_id": ObjectId(monde[role])},
                                       {"$set": {"password": UserModel.hash_password(MOT_DE_PASSE)}})
    return monde


def test_connexion_en_maintenance_staff_oui_autres_non(client, comptes_connectables, maintenance):
    staff = client.post("/auth/login", json={"email": "staff@test.com", "password": MOT_DE_PASSE})
    assert staff.status_code == 200 and staff.get_json()["role"] == "staff"
    admin = client.post("/auth/login", json={"email": "admin@test.com", "password": MOT_DE_PASSE})
    assert admin.status_code == 503 and admin.get_json()["code"] == "maintenance"
    assert "access_token" not in admin.get_json()
    # Mauvais mot de passe : réponse habituelle, la maintenance ne révèle rien du compte.
    faux = client.post("/auth/login", json={"email": "admin@test.com", "password": "mauvais-mot-de-passe"})
    assert faux.status_code == 401


def test_double_authentification_en_maintenance_refuse_le_non_staff(client, app, comptes_connectables, monde):
    from services import deux_facteurs_service
    with app.app_context():
        db.tables.deux_facteurs.insert_one({"user_id": ObjectId(monde["admin"]), "actif": True, "secret": "x"})
    # Le mot de passe est bon, la 2FA est active : sans maintenance on demande le code.
    assert client.post("/auth/login", json={"email": "admin@test.com", "password": MOT_DE_PASSE}
                       ).get_json().get("deux_facteurs_requis") is True
    client.put("/staff/settings", headers=en_tete(monde, "staff"), json={"maintenance": {"active": True}})
    r = client.post("/auth/login", json={"email": "admin@test.com", "password": MOT_DE_PASSE})
    assert r.status_code == 503 and r.get_json()["code"] == "maintenance"
    assert deux_facteurs_service  # module importé : la route /auth/login/2fa reste ouverte
    assert client.post("/auth/login/2fa", json={"jeton_2fa": "faux", "code": "123456"}).status_code == 401


def test_cache_des_reglages_expire_et_se_vide_a_l_enregistrement(app, monde):
    with app.app_context():
        assert platform_service.maintenance_active()[0] is False
        # Modification directe en base : le cache la masque jusqu'à son expiration.
        db.tables.platform_settings.insert_one({"_id": platform_service.ID_REGLAGES,
                                                "maintenance": {"active": True, "message": "x"}})
        assert platform_service.maintenance_active()[0] is False
        platform_service.invalider_cache()
        assert platform_service.maintenance_active() == (True, "x")


def test_reglages_illisibles_n_arretent_pas_l_application(app):
    with app.app_context():
        platform_service.invalider_cache()
        with patch.object(platform_service, "_lire_en_base", side_effect=RuntimeError("base en panne")):
            assert platform_service.obtenir(forcer=True)["maintenance"]["active"] is False
