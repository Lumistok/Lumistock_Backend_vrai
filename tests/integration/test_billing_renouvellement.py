"""Renouvellement, délai de grâce, expiration, rappels par email, essai et verrouillage facultatif."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from bson import ObjectId
from sqlalchemy.exc import IntegrityError

from extensions import db
from services import billing_core, billing_credit, billing_plans, billing_renouvellement as job, billing_verrou
from tests.integration.billing_support import (  # noqa: F401
    T0, audits, b, camerpay, fonds, fx, h, horloge, mails, reseau_interdit, solde, usd,
)

FIN = T0 + timedelta(days=30)  # fin de la 1re période mensuelle : 2026-07-15 12:00


def _abonner(client, b, plan="starter", periode="monthly", credit=8.0, magasin="A"):
    """Abonne le magasin à l'heure courante ; ``credit`` est le crédit restant APRÈS l'achat."""
    mid = b[magasin]["magasin"]
    with db.transaction():
        billing_core.verrouiller_magasin(mid)
        billing_credit.appliquer(mid, "adjustment", billing_plans.prix(billing_plans.obtenir(plan), periode) + usd(credit),
                                 ledger_ref=f"LUMISTOK-ADJUST-{ObjectId()}")
    r = client.post("/billing/subscribe", json={"plan_code": plan, "period": periode}, headers=h(b[magasin]["admin"]))
    assert r.status_code == 200, r.get_json()
    assert solde(mid) == usd(credit)


def _sub(b, magasin="A"):
    return db.tables.subscriptions.find_one({"_id": ObjectId(b[magasin]["magasin"])})


def _factures(b, magasin="A"):
    return sorted(f["invoice_number"] for f in db.tables.invoices.find({"magasin_id": ObjectId(b[magasin]["magasin"])}))


# --- Renouvellement réussi -------------------------------------------------------------------------------
def test_renouvellement_reussi_une_seule_fois(client, b, horloge, mails, audits):
    _abonner(client, b, credit=20)
    horloge(FIN + timedelta(minutes=1))
    resume = job.tick()
    assert resume["renouveles"] == 1 and resume["erreurs"] == 0
    sub = _sub(b)
    assert sub["status"] == "active" and sub["current_period_start"] == FIN
    assert sub["current_period_end"] == FIN.replace(month=8) and sub["past_due_since"] is None
    assert solde(b["A"]["magasin"]) == usd(20) - 7_990_000 + 0 and len(_factures(b)) == 2
    facture = client.get("/billing/invoices", headers=h(b["A"]["admin"])).get_json()["items"][0]
    assert facture["kind"] == "renewal" and facture["amount_micros"] == 7_990_000 and facture["number"] == "LUMISTOK-2026-00002"
    assert mails == []  # pas d'email à l'achat ni au renouvellement réussi
    assert "subscription.renewal" in [a["action"] for a in audits]
    # relancer (deux processus, ou l'heure suivante) ne débite pas une seconde fois
    job.tick()
    job.traiter_magasin(b["A"]["magasin"])
    job.traiter_magasin(b["A"]["magasin"])
    assert len(_factures(b)) == 2 and solde(b["A"]["magasin"]) == usd(20) - 7_990_000


def test_doublon_de_renouvellement_bloque_par_la_base(client, b, horloge):
    """Même si deux processus passaient le verrou, ``ledger_ref`` (unique) interdit un 2e débit de la période."""
    _abonner(client, b, credit=20)
    horloge(FIN + timedelta(minutes=1))
    job.tick()
    ref = f"LUMISTOK-RENEWAL-{b['A']['magasin']}-{FIN.strftime('%Y%m%d%H%M%S%f')}"
    assert db.tables.credit_ledger.count_documents({}) == 3  # ajustement, abonnement, renouvellement
    assert any(ligne["ledger_ref"] == ref for ligne in db.tables.credit_ledger.find({}))
    with pytest.raises(IntegrityError):
        with db.transaction():
            billing_credit.appliquer(b["A"]["magasin"], "subscription", -1_000, ledger_ref=ref)
    assert solde(b["A"]["magasin"]) == usd(20) - 7_990_000  # annulé avec la transaction


def test_renouvellement_annuel_et_prix_du_plan_a_jour(client, b, horloge):
    _abonner(client, b, plan="starter", periode="yearly", credit=100)
    horloge(FIN.replace(year=2027, month=6, day=15) + timedelta(hours=1))
    db.tables.plans.update_one({"code": "starter"}, {"$set": {"price_yearly_micros": 90_000_000}})
    job.tick()
    sub = _sub(b)
    assert sub["current_period_end"] == FIN.replace(year=2028, month=6, day=15)
    assert solde(b["A"]["magasin"]) == usd(100) - 90_000_000
    assert db.tables.invoices.find_one({"kind": "renewal"})["amount_micros"] == 90_000_000


def test_jour_d_ancrage_conserve_en_fin_de_mois(client, b, horloge):
    horloge(T0.replace(month=1, day=31))
    _abonner(client, b, credit=30)
    horloge(T0.replace(month=2, day=28, hour=13))
    job.tick()
    ends = [_sub(b)["current_period_end"]]
    horloge(ends[0] + timedelta(hours=1))
    job.tick()
    ends.append(_sub(b)["current_period_end"])
    assert [e.day for e in ends] == [31, 30]


# --- Crédit insuffisant, délai de grâce, expiration ---------------------------------------------------------
def test_echec_de_renouvellement_puis_reprise_pendant_la_grace(client, b, horloge, mails, audits):
    _abonner(client, b, credit=0.5)
    horloge(FIN + timedelta(minutes=1))
    resume = job.tick()
    sub = _sub(b)
    assert resume["en_retard"] == 1 and sub["status"] == "past_due" and sub["past_due_since"] is not None
    assert sub["current_period_end"] == FIN and solde(b["A"]["magasin"]) == 500_000
    assert len(mails) == 1 and "échoué" in mails[0]["subject"] and mails[0]["to"] == "admin@a.test"
    assert "Lumistok" in mails[0]["msg"].as_string()
    assert "renewal_failed" in [a["action"].split(".")[1] for a in audits if a["action"].startswith("subscription.")]
    # réessais horaires sans nouvel email
    for heures in (2, 5, 10):
        horloge(FIN + timedelta(hours=heures))
        job.tick()
    assert len(mails) == 1 and _sub(b)["status"] == "past_due"
    # l'utilisateur recharge pendant la grâce : le passage suivant renouvelle
    fonds(b["A"]["magasin"], 10)
    horloge(FIN + timedelta(days=1, hours=1))
    job.tick()
    sub = _sub(b)
    assert sub["status"] == "active" and sub["current_period_start"] == FIN and sub["current_period_end"] == FIN.replace(month=8)
    assert len(_factures(b)) == 2 and len(mails) == 1


def test_dernier_rappel_au_jour_2_puis_expiration(client, b, horloge, mails, audits):
    _abonner(client, b, credit=0.5)
    horloge(FIN + timedelta(minutes=1))
    job.tick()  # jour 0 : échec
    horloge(FIN + timedelta(days=1, hours=12))
    job.tick()
    assert len(mails) == 1  # rien au jour 1
    horloge(FIN + timedelta(days=2, minutes=5))
    job.tick()
    job.tick()
    assert [m["subject"] for m in mails][1:] == ["Dernier rappel : votre abonnement Lumistok va expirer"]
    horloge(FIN + timedelta(days=3, minutes=10))
    resume = job.tick()
    assert resume["expires"] == 1 and _sub(b)["status"] == "expired"
    assert mails[-1]["subject"] == "Votre abonnement Lumistok a expiré" and len(mails) == 3
    assert "subscription.expired" in [a["action"] for a in audits]
    # après l'expiration plus aucun email ni renouvellement
    horloge(FIN + timedelta(days=5))
    job.tick()
    assert len(mails) == 3 and _sub(b)["status"] == "expired"
    # et l'utilisateur peut se réabonner
    fonds(b["A"]["magasin"], 10)
    r = client.post("/billing/subscribe", json={"plan_code": "starter", "period": "monthly"}, headers=h(b["A"]["admin"]))
    assert r.status_code == 200 and r.get_json()["subscription"]["status"] == "active"


def test_un_seul_email_de_facturation_par_24_heures(client, b, horloge, mails):
    _abonner(client, b, credit=0.5)
    horloge(FIN + timedelta(minutes=1))
    job.tick()
    horloge(FIN + timedelta(days=2, minutes=30))
    job.tick()  # dernier rappel
    assert len(mails) == 2
    # expiration 23 h 40 plus tard : le statut change mais l'email attend les 24 h
    horloge(FIN + timedelta(days=3, minutes=10))
    job.tick()
    assert _sub(b)["status"] == "expired" and len(mails) == 2
    horloge(FIN + timedelta(days=3, minutes=40))
    job.tick()
    assert len(mails) == 3 and mails[-1]["subject"].endswith("a expiré")
    horloge(FIN + timedelta(days=3, hours=5))
    job.tick()
    assert len(mails) == 3


def test_rappel_trois_jours_avant_seulement_si_le_credit_est_court(client, b, horloge, mails):
    _abonner(client, b, credit=3)
    fonds(b["B"]["magasin"], 40)
    client.post("/billing/subscribe", json={"plan_code": "starter", "period": "monthly"}, headers=h(b["B"]["admin"]))
    horloge(FIN - timedelta(days=4))
    job.tick()
    assert mails == []  # trop tôt
    horloge(FIN - timedelta(days=2, hours=23))
    job.tick()
    job.tick()
    assert len(mails) == 1 and "se renouvelle bientôt" in mails[0]["subject"]  # A : 3 USD < 7,99 ; B a assez : rien
    horloge(FIN - timedelta(days=1))
    job.tick()
    assert len(mails) == 1  # une seule fois par période


def test_pas_de_rappel_si_auto_renouvellement_coupe_ou_annule(client, b, horloge, mails):
    _abonner(client, b, credit=1)
    client.put("/billing/auto-renew", json={"enabled": False}, headers=h(b["A"]["admin"]))
    horloge(FIN - timedelta(days=2))
    job.tick()
    assert mails == []


@pytest.mark.parametrize("action", ["cancel", "auto_off"])
def test_expiration_a_la_fin_de_periode_sans_renouvellement(client, b, horloge, mails, action):
    _abonner(client, b, credit=50)
    if action == "cancel":
        client.post("/billing/cancel", headers=h(b["A"]["admin"]))
    else:
        client.put("/billing/auto-renew", json={"enabled": False}, headers=h(b["A"]["admin"]))
    horloge(FIN - timedelta(minutes=1))
    job.tick()
    assert _sub(b)["status"] == "active"
    horloge(FIN + timedelta(minutes=1))
    job.tick()
    assert _sub(b)["status"] == "expired" and solde(b["A"]["magasin"]) == usd(50)  # jamais débité
    assert len(mails) == 1 and mails[0]["subject"].endswith("a expiré")


def test_expiration_de_l_essai_sans_email_ni_verrou(client, b, horloge, mails, audits):
    client.get("/billing/overview", headers=h(b["A"]["admin"]))
    horloge(T0 + timedelta(days=31))
    resume = job.tick()
    assert resume["expires"] == 1 and _sub(b)["status"] == "expired" and mails == []
    assert [a["action"] for a in audits] == ["subscription.expired"]
    job.tick()
    assert len(audits) == 1  # pas de répétition


def test_commande_cli_et_planificateur(app, b, horloge, client):
    _abonner(client, b, credit=20)
    horloge(FIN + timedelta(minutes=1))
    resultat = app.test_cli_runner().invoke(args=["billing-renouveler"])
    assert resultat.exit_code == 0 and '"renouveles": 1' in resultat.output
    job._planificateur["fil"] = None
    job.demarrer_planificateur(app)
    try:
        fil = job._planificateur["fil"]
        assert fil.is_alive()
        job.demarrer_planificateur(app)  # une seule fois par processus
        assert job._planificateur["fil"] is fil
    finally:
        job._planificateur["arret"].set()
        job._planificateur["fil"] = None


# --- Verrouillage facultatif (réglage staff « enforce_subscription ») ---------------------------------------
def _reglage(monkeypatch, valeur):
    monkeypatch.setattr("services.billing_verrou.abonnement_obligatoire", lambda: valeur)
    monkeypatch.setattr("services.billing_abonnement.abonnement_obligatoire", lambda: valeur)
    billing_verrou.vider_cache()


def test_lecture_defensive_du_reglage(app, monkeypatch):
    assert billing_core.abonnement_obligatoire() is False  # table absente de ce schéma : faux, sans erreur
    for valeur, attendu in ((True, True), (False, False), ("true", False), (None, False)):
        faux = SimpleNamespace(tables={"platform_settings": SimpleNamespace(
            find_one=lambda q, v=valeur: {"enforce_subscription": v})})
        monkeypatch.setattr(billing_core, "db", faux)
        assert billing_core.abonnement_obligatoire() is attendu
    monkeypatch.setattr(billing_core, "db", SimpleNamespace(tables={"platform_settings": SimpleNamespace(find_one=lambda q: None)}))
    assert billing_core.abonnement_obligatoire() is False


def test_reglage_absent_ou_faux_ne_verrouille_rien(app, client, b, horloge):
    assert billing_core.abonnement_obligatoire() is False  # table absente : faux, sans erreur
    client.get("/billing/overview", headers=h(b["A"]["admin"]))
    horloge(T0 + timedelta(days=40))
    r = client.post("/categorie/create", json={}, headers=h(b["A"]["admin"]))
    assert r.status_code != 402


def test_reglage_vrai_met_les_magasins_expires_en_lecture_seule(app, client, b, horloge, monkeypatch):
    _abonner(client, b, magasin="B", credit=20)  # B reste actif
    client.get("/billing/overview", headers=h(b["A"]["admin"]))
    horloge(T0 + timedelta(days=40))  # essai de A terminé
    admin_a, admin_b = h(b["A"]["admin"]), h(b["B"]["admin"])
    _reglage(monkeypatch, True)
    r = client.post("/categorie/create", json={}, headers=admin_a)
    assert r.status_code == 402 and r.get_json()["code"] == "subscription_expired"
    assert client.get("/categorie/", headers=admin_a).status_code != 402  # lecture permise
    assert client.get("/billing/overview", headers=admin_a).get_json()["subscription"]["locked"] is True
    fonds(b["A"]["magasin"], 20)
    assert client.post("/billing/subscribe", json={"plan_code": "starter", "period": "monthly"}, headers=admin_a).status_code == 200
    assert client.post("/categorie/create", json={}, headers=admin_a).status_code != 402  # réabonné : déverrouillé
    assert client.post("/categorie/create", json={}, headers=admin_b).status_code != 402
    assert client.post("/categorie/create", json={}, headers=h(b["staff"], "staff")).status_code != 402
