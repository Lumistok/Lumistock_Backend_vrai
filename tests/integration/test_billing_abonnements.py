"""Facturation : plans, essai, souscription, mise à niveau, annulation, factures, isolation des magasins."""
from datetime import timedelta

import pytest
from bson import ObjectId

from extensions import db
from services import billing_core, billing_plans
from tests.integration.billing_support import (  # noqa: F401
    T0, audits, b, camerpay, fonds, fx, h, horloge, mails, reseau_interdit, solde, usd,
)


def _post(client, url, ident, corps=None):
    return client.post(url, json=corps or {}, headers=h(ident))


# --- Plans -------------------------------------------------------------------------------
def test_les_quatre_plans_sont_semes_une_seule_fois(app):
    codes = [p["code"] for p in billing_plans.lister()]
    assert codes == ["trial", "starter", "pro", "gold"]
    billing_plans.assurer_plans()
    billing_plans.assurer_plans()
    assert db.tables.plans.count_documents({}) == 4
    par_code = {p["code"]: p for p in billing_plans.lister()}
    assert par_code["starter"]["price_monthly_micros"] == 7_990_000 and par_code["starter"]["max_caissiers"] == 1
    assert par_code["pro"]["price_monthly_micros"] == 16_990_000 and par_code["pro"]["max_caissiers"] == 5
    assert par_code["gold"]["price_monthly_micros"] == 39_000_000 and par_code["gold"]["priority_support"] is True
    assert par_code["trial"]["max_caissiers"] == 10 and par_code["trial"]["trial_days"] == 30
    # annuel = 12 x mensuel - 10 %, en entiers
    assert par_code["starter"]["price_yearly_micros"] == 86_292_000
    assert par_code["pro"]["price_yearly_micros"] == 183_492_000
    assert par_code["gold"]["price_yearly_micros"] == 421_200_000


def test_le_semis_ne_remplace_pas_un_plan_modifie(app):
    billing_plans.lister()
    db.tables.plans.update_one({"code": "pro"}, {"$set": {"price_monthly_micros": 20_000_000}})
    billing_plans.assurer_plans()
    assert {p["code"]: p for p in billing_plans.lister()}["pro"]["price_monthly_micros"] == 20_000_000


def test_migration_seme_les_plans_sur_une_base_vide(tmp_path):
    from sqlalchemy import create_engine, text
    from database.migrate import migrate

    base = tmp_path / "m.db"
    config = {"DATABASE_URL": f"sqlite+pysqlite:///{base}", "AUTO_CREATE_DATABASE": False}
    migrate(config)
    migrate(config)  # idempotent
    moteur = create_engine(config["DATABASE_URL"])
    with moteur.connect() as c:
        codes = sorted(r[0] for r in c.execute(text("SELECT code FROM plans")))
    assert codes == ["gold", "pro", "starter", "trial"]


# --- Essai ---------------------------------------------------------------------------------
def test_essai_cree_au_premier_acces_depuis_la_creation_du_magasin(client, b, horloge):
    horloge(T0 + timedelta(days=10))
    r = client.get("/billing/overview", headers=h(b["A"]["admin"]))
    assert r.status_code == 200
    sub = r.get_json()["subscription"]
    assert sub["status"] == "trial" and sub["plan_code"] == "trial"
    assert sub["current_period_start"] == "2026-06-15T12:00:00Z" and sub["current_period_end"] == "2026-07-15T12:00:00Z"
    assert sub["days_left"] == 20
    assert r.get_json()["credit"]["balance_micros"] == 0
    # licence de l'essai : au moins 10 caissiers (jamais abaissée)
    assert db.tables.magasin.find_one({"_id": ObjectId(b["A"]["magasin"])})["licence"]["max_caissiers"] == 10


def test_magasin_de_plus_de_30_jours_demarre_son_essai_au_premier_acces(client, b, horloge):
    horloge(T0 + timedelta(days=100))
    sub = client.get("/billing/overview", headers=h(b["A"]["admin"])).get_json()["subscription"]
    assert sub["status"] == "trial" and sub["trial_started_at"] == "2026-09-23T12:00:00Z"
    assert sub["current_period_end"] == "2026-10-23T12:00:00Z"
    # le démarrage est conservé aux accès suivants
    horloge(T0 + timedelta(days=105))
    assert client.get("/billing/overview", headers=h(b["A"]["admin"])).get_json()["subscription"]["trial_started_at"] == "2026-09-23T12:00:00Z"


def test_essai_termine_est_expire_sans_verrouiller(client, b, horloge):
    client.get("/billing/overview", headers=h(b["A"]["admin"]))
    horloge(T0 + timedelta(days=45))
    sub = client.get("/billing/overview", headers=h(b["A"]["admin"])).get_json()["subscription"]
    assert sub["status"] == "expired" and sub["locked"] is False
    # une écriture ordinaire reste permise (réglage staff absent = faux)
    assert client.post("/billing/cancel", headers=h(b["A"]["admin"])).status_code == 409  # rien à annuler, mais pas 402


# --- Souscription ---------------------------------------------------------------------------
def test_souscrire_avec_assez_de_credit(client, b, audits):
    fonds(b["A"]["magasin"], 20)
    r = _post(client, "/billing/subscribe", b["A"]["admin"], {"plan_code": "starter", "period": "monthly"})
    assert r.status_code == 200, r.get_json()
    corps = r.get_json()
    assert corps["subscription"]["status"] == "active" and corps["subscription"]["auto_renew"] is True
    assert corps["subscription"]["current_period_end"] == "2026-07-15T12:00:00Z"
    facture = corps["invoice"]
    assert facture["number"] == "LUMISTOK-2026-00001" and facture["amount_micros"] == 7_990_000
    assert facture["status"] == "paid" and facture["amount_xaf"] == 4794  # ceil(7,99 x 600)
    assert solde(b["A"]["magasin"]) == usd(20) - 7_990_000
    # la licence suit le plan (1 caissier existant : 1 est permis)
    assert db.tables.magasin.find_one({"_id": ObjectId(b["A"]["magasin"])})["licence"]["max_caissiers"] == 1
    assert [a["action"] for a in audits] == ["subscription.subscribe"]
    # historique du crédit
    credit = client.get("/billing/credit", headers=h(b["A"]["admin"])).get_json()
    assert [l["type"] for l in credit["items"]] == ["subscription", "adjustment"]
    assert credit["items"][0]["reference"] == "LUMISTOK-2026-00001"
    assert credit["items"][0]["montant_micros"] == -7_990_000 and credit["items"][0]["solde_apres_micros"] == credit["balance_micros"]


def test_souscrire_sans_assez_de_credit_repond_402_et_ne_change_rien(client, b):
    fonds(b["A"]["magasin"], 5)
    r = _post(client, "/billing/subscribe", b["A"]["admin"], {"plan_code": "pro", "period": "monthly"})
    assert r.status_code == 402
    assert r.get_json() == {**r.get_json(), "code": "insufficient_credit", "missing_micros": 16_990_000 - 5_000_000,
                            "balance_micros": 5_000_000, "required_micros": 16_990_000}
    assert solde(b["A"]["magasin"]) == 5_000_000
    assert db.tables.invoices.count_documents({}) == 0
    sub = client.get("/billing/overview", headers=h(b["A"]["admin"])).get_json()["subscription"]
    assert sub["status"] == "trial"


def test_souscription_annuelle_et_refus_des_cas_invalides(client, b):
    fonds(b["A"]["magasin"], 500)
    assert _post(client, "/billing/subscribe", b["A"]["admin"], {"plan_code": "gold", "period": "weekly"}).get_json()["code"] == "invalid_period"
    assert _post(client, "/billing/subscribe", b["A"]["admin"], {"plan_code": "nope", "period": "monthly"}).status_code == 404
    assert _post(client, "/billing/subscribe", b["A"]["admin"], {"plan_code": "trial", "period": "monthly"}).status_code == 400
    r = _post(client, "/billing/subscribe", b["A"]["admin"], {"plan_code": "gold", "period": "yearly"})
    assert r.status_code == 200 and r.get_json()["invoice"]["amount_micros"] == 421_200_000
    assert r.get_json()["subscription"]["current_period_end"] == "2027-06-15T12:00:00Z"
    # déjà abonné : même plan -> 409, plan inférieur -> 409 downgrade
    assert _post(client, "/billing/subscribe", b["A"]["admin"], {"plan_code": "gold", "period": "yearly"}).get_json()["code"] == "already_on_plan"
    assert _post(client, "/billing/subscribe", b["A"]["admin"], {"plan_code": "starter", "period": "yearly"}).get_json()["code"] == "downgrade_not_allowed"


def test_licence_jamais_sous_le_nombre_de_caissiers_existants(client, b):
    for i in range(3):
        db.tables.users.insert_one({"name": f"c{i}", "email": f"c{i}@a.test", "role": "caissier",
                                    "magasin_id": ObjectId(b["A"]["magasin"]), "is_active": True})
    fonds(b["A"]["magasin"], 20)
    # 4 caissiers (1 de la fixture + 3) : Starter n'en permet qu'un -> la licence (10, relevée par l'essai) reste inchangée
    assert _post(client, "/billing/subscribe", b["A"]["admin"], {"plan_code": "starter", "period": "monthly"}).status_code == 200
    assert db.tables.magasin.find_one({"_id": ObjectId(b["A"]["magasin"])})["licence"]["max_caissiers"] == 10


# --- Mise à niveau ----------------------------------------------------------------------------
def _abonner(client, b, plan="starter", periode="monthly", usd_credit=200):
    fonds(b["A"]["magasin"], usd_credit)
    r = _post(client, "/billing/subscribe", b["A"]["admin"], {"plan_code": plan, "period": periode})
    assert r.status_code == 200, r.get_json()


def test_mise_a_niveau_au_prorata(client, b, horloge, audits):
    _abonner(client, b)
    horloge(T0 + timedelta(days=15, hours=12))  # mi-période : 15 jours sur 30 -> reste exactement la moitié
    devis = client.get("/billing/upgrade-quote?plan_code=pro", headers=h(b["A"]["admin"])).get_json()
    # (16,99 - 7,99) x 15,5 jours restants / 30 jours (juin 15 -> juillet 15 = 30 j) : 12h après 15j => 14,5/30
    total = 30 * 86400
    restant = total - (15 * 86400 + 43200)
    attendu = (9_000_000 * restant * 2 + total) // (2 * total)
    assert devis["charge_micros"] == attendu and devis["mode"] == "prorata"
    assert devis["enough_credit"] is True and devis["period_end"] == "2026-07-15T12:00:00Z"
    avant = solde(b["A"]["magasin"])
    r = _post(client, "/billing/upgrade", b["A"]["admin"], {"plan_code": "pro"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["invoice"]["amount_micros"] == attendu and r.get_json()["invoice"]["kind"] == "upgrade"
    assert r.get_json()["subscription"]["plan_code"] == "pro"
    assert r.get_json()["subscription"]["current_period_end"] == "2026-07-15T12:00:00Z"  # fin inchangée
    assert solde(b["A"]["magasin"]) == avant - attendu
    assert db.tables.magasin.find_one({"_id": ObjectId(b["A"]["magasin"])})["licence"]["max_caissiers"] == 5
    assert "subscription.upgrade" in [a["action"] for a in audits]


def test_mise_a_niveau_minimum_un_cent_et_credit_insuffisant(client, b, horloge):
    _abonner(client, b, usd_credit=8)
    horloge(T0 + timedelta(days=30) - timedelta(seconds=1))  # presque la fin : prorata ~ 0 -> minimum 0,01 USD
    devis = client.get("/billing/upgrade-quote?plan_code=pro", headers=h(b["A"]["admin"])).get_json()
    assert devis["charge_micros"] == 10_000
    horloge(T0 + timedelta(days=1))
    r = _post(client, "/billing/upgrade", b["A"]["admin"], {"plan_code": "gold"})
    assert r.status_code == 402 and r.get_json()["code"] == "insufficient_credit"


def test_retrograder_est_refuse(client, b):
    _abonner(client, b, plan="pro")
    r = _post(client, "/billing/upgrade", b["A"]["admin"], {"plan_code": "starter"})
    assert r.status_code == 409 and r.get_json()["code"] == "downgrade_not_allowed"
    assert _post(client, "/billing/upgrade", b["A"]["admin"], {"plan_code": "pro"}).get_json()["code"] == "already_on_plan"
    # annuel -> mensuel refusé, même pour un plan supérieur
    fonds(b["A"]["magasin"], 600)
    assert _post(client, "/billing/upgrade", b["A"]["admin"], {"plan_code": "pro", "period": "yearly"}).status_code == 200
    r = _post(client, "/billing/upgrade", b["A"]["admin"], {"plan_code": "gold", "period": "monthly"})
    assert r.status_code == 409 and r.get_json()["code"] == "downgrade_not_allowed"


def test_passage_du_mensuel_a_l_annuel_sur_le_meme_plan(client, b, horloge):
    _abonner(client, b)
    horloge(T0 + timedelta(days=15))
    devis = client.get("/billing/upgrade-quote?plan_code=starter&period=yearly", headers=h(b["A"]["admin"])).get_json()
    # nouvelle période annuelle : prix annuel moins la moitié non utilisée de la période mensuelle payée
    assert devis["mode"] == "new_period" and devis["unused_credit_micros"] == 3_995_000
    assert devis["charge_micros"] == 86_292_000 - 3_995_000
    r = _post(client, "/billing/upgrade", b["A"]["admin"], {"plan_code": "starter", "period": "yearly"})
    assert r.status_code == 200
    sub = r.get_json()["subscription"]
    assert sub["period"] == "yearly" and sub["current_period_end"] == "2027-06-30T12:00:00Z"
    assert [l["amount_micros"] for l in r.get_json()["invoice"]["lines"]] == [86_292_000, -3_995_000]


def test_mise_a_niveau_exige_un_abonnement_actif(client, b):
    fonds(b["A"]["magasin"], 50)
    r = _post(client, "/billing/upgrade", b["A"]["admin"], {"plan_code": "pro"})
    assert r.status_code == 409 and r.get_json()["code"] == "subscription_not_active"


# --- Annulation, reprise, renouvellement automatique -------------------------------------------
def test_annuler_reprendre_et_auto_renew(client, b, audits, horloge):
    _abonner(client, b)
    admin = b["A"]["admin"]
    r = _post(client, "/billing/cancel", admin)
    sub = r.get_json()["subscription"]
    assert r.status_code == 200 and sub["cancel_at_period_end"] is True and sub["auto_renew"] is False
    assert sub["status"] == "active" and sub["canceled_at"] is not None
    assert _post(client, "/billing/cancel", admin).get_json()["code"] == "already_canceled"
    r = _post(client, "/billing/resume", admin)
    sub = r.get_json()["subscription"]
    assert sub["cancel_at_period_end"] is False and sub["auto_renew"] is True and sub["canceled_at"] is None
    assert _post(client, "/billing/resume", admin).get_json()["code"] == "not_canceled"
    r = client.put("/billing/auto-renew", json={"enabled": False}, headers=h(admin))
    assert r.status_code == 200 and r.get_json()["subscription"]["auto_renew"] is False
    assert r.get_json()["subscription"]["cancel_at_period_end"] is False  # désactiver n'est pas « annuler »
    assert client.put("/billing/auto-renew", json={"enabled": "oui"}, headers=h(admin)).status_code == 400
    assert client.put("/billing/auto-renew", json={"enabled": True}, headers=h(admin)).get_json()["subscription"]["auto_renew"] is True
    # annulation puis fin de période : le plan reste jusqu'au bout, puis expire
    _post(client, "/billing/cancel", admin)
    horloge(T0 + timedelta(days=29))
    assert client.get("/billing/overview", headers=h(admin)).get_json()["subscription"]["status"] == "active"
    horloge(T0 + timedelta(days=31))
    assert client.get("/billing/overview", headers=h(admin)).get_json()["subscription"]["status"] == "expired"
    assert _post(client, "/billing/resume", admin).get_json()["code"] == "period_ended"
    assert {"subscription.cancel", "subscription.resume", "subscription.auto_renew"} <= {a["action"] for a in audits}


# --- Aperçu, plans, factures, profil ---------------------------------------------------------------
def test_overview_plans_et_prochain_renouvellement(client, b):
    admin = h(b["A"]["admin"])
    vue = client.get("/billing/overview", headers=admin).get_json()
    assert [p["code"] for p in vue["plans"]] == ["starter", "pro", "gold"]
    assert vue["fx"]["usd_to_xaf"] == 600 and vue["next_renewal"] is None
    assert all(p["actions"] == {"monthly": "subscribe", "yearly": "subscribe"} for p in vue["plans"])
    _abonner(client, b, plan="pro", usd_credit=20)  # il reste 3,01 USD : moins que le prix du renouvellement
    vue = client.get("/billing/overview", headers=admin).get_json()
    assert vue["next_renewal"] == {"date": "2026-07-15T12:00:00Z", "amount_micros": 16_990_000,
                                   "amount_usd": 16.99, "enough_credit": False}
    plans = {p["code"]: p for p in client.get("/billing/plans", headers=admin).get_json()["plans"]}
    assert plans["pro"]["actions"] == {"monthly": "current", "yearly": "upgrade"} and plans["pro"]["is_current"] is True
    assert plans["starter"]["actions"] == {"monthly": None, "yearly": None} and plans["starter"]["can_upgrade_to"] is False
    assert plans["gold"]["can_upgrade_to"] is True and plans["gold"]["allowed_periods"] == ["monthly", "yearly"]


def test_numerotation_des_factures_par_annee_sans_trou(client, b, horloge, app):
    fonds(b["A"]["magasin"], 10)
    fonds(b["B"]["magasin"], 100)
    numeros = []
    for ident in (b["A"], b["B"]):
        r = _post(client, "/billing/subscribe", ident["admin"], {"plan_code": "starter", "period": "monthly"})
        numeros.append(r.get_json()["invoice"]["number"])
    # un échec (402) ne consomme aucun numéro
    assert _post(client, "/billing/upgrade", b["A"]["admin"], {"plan_code": "gold"}).status_code == 402
    fonds(b["A"]["magasin"], 100)
    numeros.append(_post(client, "/billing/upgrade", b["A"]["admin"], {"plan_code": "pro"}).get_json()["invoice"]["number"])
    horloge(T0.replace(year=2027))  # nouvelle année : la séquence repart à 1
    fonds(b["B"]["magasin"], 100)
    db.tables.subscriptions.update_one({"_id": ObjectId(b["B"]["magasin"])}, {"$set": {"status": "expired"}})
    numeros.append(_post(client, "/billing/subscribe", b["B"]["admin"], {"plan_code": "starter", "period": "monthly"}).get_json()["invoice"]["number"])
    assert numeros == ["LUMISTOK-2026-00001", "LUMISTOK-2026-00002", "LUMISTOK-2026-00003", "LUMISTOK-2027-00001"]
    assert db.tables.invoice_counters.count_documents({}) == 2
    assert not any("KH-" in n or "KmerHosting" in n for n in numeros)


def test_factures_liste_detail_et_page_imprimable(client, b):
    fonds(b["A"]["magasin"], 50)
    client.put("/billing/profile", json={"legal_name": "Boutique <script>alert(1)</script> & Fils", "address": "Rue 1",
                                         "city": "Douala", "country": "Cameroun", "tax_id": "NIU123",
                                         "billing_email": "compta@a.test"}, headers=h(b["A"]["admin"]))
    r = _post(client, "/billing/subscribe", b["A"]["admin"], {"plan_code": "starter", "period": "monthly"})
    ident = r.get_json()["invoice"]["id"]
    admin = h(b["A"]["admin"])
    liste = client.get("/billing/invoices", headers=admin).get_json()["items"]
    assert [f["number"] for f in liste] == ["LUMISTOK-2026-00001"]
    assert client.get(f"/billing/invoices/{ident}", headers=admin).get_json()["billing"]["tax_id"] == "NIU123"
    assert client.get("/billing/invoices/LUMISTOK-2026-00001", headers=admin).status_code == 200
    page = client.get(f"/billing/invoices/{ident}/print", headers=admin)
    assert page.status_code == 200 and page.content_type.startswith("text/html")
    html = page.get_data(as_text=True)
    assert "LUMISTOK-2026-00001" in html and "Lumistok" in html and "4794" in html.replace(" ", "").replace(" ", "") or "4 794" in html
    assert "<script>" not in html and "&lt;script&gt;" in html and "&amp; Fils" in html  # tout est échappé
    assert "http://" not in html and "https://" not in html and "<link" not in html and "<img" not in html
    assert "KH-" not in html and "KmerHosting" not in html
    assert "default-src 'none'" in page.headers["Content-Security-Policy"]


def test_profil_de_facturation(client, b):
    admin = h(b["A"]["admin"])
    defaut = client.get("/billing/profile", headers=admin).get_json()
    assert defaut["legal_name"] == "Boutique A" and defaut["city"] == "Douala" and defaut["billing_email"] == "contact@a.test"
    r = client.put("/billing/profile", json={"legal_name": "  A SARL ", "billing_email": "pas-un-email"}, headers=admin)
    assert r.status_code == 400 and r.get_json()["code"] == "invalid_profile"
    r = client.put("/billing/profile", json={"legal_name": "  A SARL ", "tax_id": "X1", "billing_email": "f@a.test"}, headers=admin)
    assert r.status_code == 200 and r.get_json()["legal_name"] == "A SARL"
    assert client.get("/billing/profile", headers=admin).get_json()["tax_id"] == "X1"
    assert client.get("/billing/profile", headers=h(b["B"]["admin"])).get_json()["legal_name"] == "Boutique B"


# --- Isolation et rôles ----------------------------------------------------------------------------
def test_isolation_entre_magasins(client, b):
    fonds(b["A"]["magasin"], 50)
    ident = _post(client, "/billing/subscribe", b["A"]["admin"], {"plan_code": "starter", "period": "monthly"}).get_json()["invoice"]["id"]
    admin_b = h(b["B"]["admin"])
    assert client.get(f"/billing/invoices/{ident}", headers=admin_b).status_code == 404
    assert client.get(f"/billing/invoices/{ident}/print", headers=admin_b).status_code == 404
    assert client.get("/billing/invoices", headers=admin_b).get_json()["items"] == []
    assert client.get("/billing/credit", headers=admin_b).get_json()["balance_micros"] == 0
    # un identifiant de magasin envoyé par le client est ignoré
    r = client.post("/billing/subscribe", json={"plan_code": "starter", "period": "monthly", "magasin_id": b["A"]["magasin"]}, headers=admin_b)
    assert r.status_code == 402 and solde(b["A"]["magasin"]) == usd(50) - 7_990_000


@pytest.mark.parametrize("role", ["manager", "caissier"])
def test_seul_l_admin_accede_a_la_facturation(client, b, role):
    for methode, url in (("get", "/billing/overview"), ("post", "/billing/subscribe"), ("get", "/billing/credit"),
                         ("put", "/billing/profile"), ("post", "/billing/topups")):
        r = getattr(client, methode)(url, headers=h(b["A"][role], role))
        assert r.status_code == 403, (url, r.status_code)
    assert client.get("/billing/overview").status_code == 401


def test_le_staff_n_a_pas_acces_aux_routes_admin(client, b):
    assert client.get("/billing/overview", headers=h(b["staff"], "staff")).status_code == 403
