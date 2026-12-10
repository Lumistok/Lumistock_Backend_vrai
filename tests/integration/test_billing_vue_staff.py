"""Tableau de bord des abonnements (staff) : revenu récurrent, statuts, forfaits, revenus mensuels."""
from datetime import datetime, timedelta

from bson import ObjectId

from extensions import db
from services import billing_core, billing_staff
from tests.integration.billing_support import (  # noqa: F401
    audits, b, camerpay, fonds, fx, h, horloge, mails, reseau_interdit,
)


def _magasin(nom):
    mid = ObjectId()
    db.tables.magasin.insert_one({"_id": mid, "denomination": nom, "email": f"{nom}@test.cm", "is_active": True,
                                  "created_at": datetime.utcnow()})
    return mid


def _sub(mid, plan, statut, periode="monthly", prix=None, fin_dans=20, **autres):
    now = billing_core.maintenant()
    db.tables.subscriptions.insert_one({"_id": mid, "magasin_id": mid, "plan_code": plan, "period": periode,
                                        "status": statut, "auto_renew": True, "current_period_start": now - timedelta(days=5),
                                        "current_period_end": now + timedelta(days=fin_dans), "period_price_micros": prix, **autres})


def test_vue_abonnements(app, b):
    with app.app_context():
        a, b2, c, d, e = (_magasin(n) for n in ("alpha", "beta", "gamma", "delta", "epsilon"))
        _sub(a, "pro", "active", prix=16_990_000)
        _sub(b2, "gold", "active", "yearly", prix=39_000_000 * 12 * 9 // 10, cancel_at_period_end=True)
        _sub(c, "starter", "past_due", prix=7_990_000)
        _sub(d, "trial", "trial", fin_dans=3)
        db.tables.invoices.insert_one({"_id": ObjectId(), "magasin_id": a, "kind": "subscribe", "plan_code": "pro",
                                       "status": "paid", "amount_micros": 16_990_000, "issued_at": billing_core.maintenant()})
        v = billing_staff.vue_abonnements()

    k = v["kpis"]
    gold_mensuel = 39_000_000 * 12 * 9 // 10 // 12
    assert k["mrr_micros"] == 16_990_000 + gold_mensuel + 7_990_000
    assert k["arr_micros"] == k["mrr_micros"] * 12
    assert (k["abonnes_payants"], k["essais"], k["en_retard"], k["resiliations_programmees"]) == (3, 1, 1, 1)
    assert k["sans_abonnement"] >= 1  # epsilon
    assert k["revenu_mois_micros"] == 16_990_000
    assert [f["code"] for f in v["forfaits"]] == ["starter", "pro", "gold"]
    assert v["forfaits"][2]["annuels"] == 1
    assert len(v["revenus"]) == 12 and v["revenus"][-1]["nouveaux"] == 1
    assert v["essais_a_relancer"][0]["nom"] == "delta" and v["essais_a_relancer"][0]["jours_restants"] == 3
    assert e  # magasin sans abonnement


def test_route_reservee_au_staff(client, b):
    r = client.get("/staff/billing/overview", headers=h(b["staff"], "staff"))
    assert r.status_code == 200 and "mrr_micros" in r.get_json()["kpis"]
    assert client.get("/staff/billing/overview", headers=h(b["A"]["admin"])).status_code == 403
