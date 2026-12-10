"""Facturation côté staff : plans, abonnements, ajustement de crédit, audit, isolation."""
from bson import ObjectId

from extensions import db
from tests.integration.billing_support import (  # noqa: F401
    audits, b, camerpay, fonds, fx, h, horloge, mails, reseau_interdit, solde, usd,
)


def test_staff_liste_et_modifie_les_plans(client, b, audits):
    staff = h(b["staff"], "staff")
    plans = client.get("/staff/billing/plans", headers=staff).get_json()["plans"]
    assert [p["code"] for p in plans] == ["trial", "starter", "pro", "gold"]
    r = client.put("/staff/billing/plans/pro", json={"name": "Lumi Pro+", "price_monthly_usd": "18.50",
                                                     "price_yearly_micros": 199_800_000, "max_caissiers": 6,
                                                     "priority_support": True, "active": True}, headers=staff)
    assert r.status_code == 200, r.get_json()
    pro = r.get_json()
    assert pro["name"] == "Lumi Pro+" and pro["price_monthly_micros"] == 18_500_000 and pro["price_yearly_micros"] == 199_800_000
    assert pro["max_caissiers"] == 6 and pro["limits"] == {"max_caissiers": 6} and pro["priority_support"] is True
    evenement = audits[-1]
    assert evenement["action"] == "plan.update" and evenement["cible_id"] == "pro"
    assert evenement["details"]["avant"]["price_monthly_micros"] == 16_990_000
    # les clients voient le nouveau prix ; un plan désactivé disparaît de l'offre
    client.put("/staff/billing/plans/gold", json={"active": False}, headers=staff)
    vue = client.get("/billing/plans", headers=h(b["A"]["admin"])).get_json()["plans"]
    assert [p["code"] for p in vue] == ["starter", "pro"] and vue[1]["price_monthly_micros"] == 18_500_000
    fonds(b["A"]["magasin"], 100)
    r = client.post("/billing/subscribe", json={"plan_code": "gold", "period": "monthly"}, headers=h(b["A"]["admin"]))
    assert r.status_code == 409 and r.get_json()["code"] == "plan_unavailable"


def test_validation_de_la_modification_des_plans(client, b):
    staff = h(b["staff"], "staff")
    for corps in ({"name": ""}, {"price_monthly_usd": "-1"}, {"price_monthly_micros": 1.5}, {"max_caissiers": -1},
                  {"max_caissiers": True}, {"active": "oui"}, {"price_monthly_usd": "abc"}):
        assert client.put("/staff/billing/plans/starter", json=corps, headers=staff).status_code == 400, corps
    assert client.put("/staff/billing/plans/trial", json={"price_monthly_usd": 5}, headers=staff).status_code == 400
    assert client.put("/staff/billing/plans/trial", json={"active": False}, headers=staff).status_code == 400
    assert client.put("/staff/billing/plans/inconnu", json={"name": "x"}, headers=staff).status_code == 404


def test_routes_staff_reservees_au_staff(client, b):
    admin, manager = h(b["A"]["admin"]), h(b["A"]["manager"], "manager")
    for entetes in (admin, manager, {}):
        assert client.get("/staff/billing/plans", headers=entetes).status_code in (401, 403)
        assert client.put("/staff/billing/plans/pro", json={"name": "x"}, headers=entetes).status_code in (401, 403)
        assert client.get("/staff/billing/subscriptions", headers=entetes).status_code in (401, 403)
        assert client.post("/staff/billing/credit-adjustment", json={}, headers=entetes).status_code in (401, 403)
        assert client.get("/staff/billing/topups", headers=entetes).status_code in (401, 403)
    assert db.tables.plans.find_one({"code": "pro"})["name"] == "Lumistok Pro"


def test_staff_liste_des_abonnements(client, b):
    fonds(b["A"]["magasin"], 20)
    client.post("/billing/subscribe", json={"plan_code": "starter", "period": "monthly"}, headers=h(b["A"]["admin"]))
    client.get("/billing/overview", headers=h(b["B"]["admin"]))
    staff = h(b["staff"], "staff")
    tout = client.get("/staff/billing/subscriptions", headers=staff).get_json()
    assert tout["total"] == 2 and tout["meta"]["stores_total"] == 2
    actifs = client.get("/staff/billing/subscriptions?status=active", headers=staff).get_json()
    assert [i["store_name"] for i in actifs["items"]] == ["Boutique A"]
    assert actifs["items"][0]["plan_code"] == "starter" and actifs["items"][0]["balance_micros"] == usd(20) - 7_990_000
    essais = client.get("/staff/billing/subscriptions?status=trial&q=boutique b", headers=staff).get_json()
    assert [i["store_name"] for i in essais["items"]] == ["Boutique B"]
    assert client.get("/staff/billing/subscriptions?status=bizarre", headers=staff).status_code == 400


def test_ajustement_de_credit_trace(client, b, audits):
    staff = h(b["staff"], "staff")
    r = client.post("/staff/billing/credit-adjustment",
                    json={"magasin_id": b["A"]["magasin"], "amount_usd": 12.5, "reason": "Geste commercial"}, headers=staff)
    assert r.status_code == 200 and r.get_json()["balance_micros"] == usd(12.5)
    assert r.get_json()["entry"]["type"] == "adjustment" and r.get_json()["entry"]["created_by"] == b["staff"]
    assert audits[-1]["action"] == "credit.adjustment" and audits[-1]["magasin_id"] == b["A"]["magasin"]
    assert audits[-1]["details"]["amount_micros"] == usd(12.5) and audits[-1]["details"]["reason"] == "Geste commercial"
    # retrait signé
    r = client.post("/staff/billing/credit-adjustment",
                    json={"magasin_id": b["A"]["magasin"], "amount_usd": "-2.50", "reason": "Correction"}, headers=staff)
    assert r.get_json()["balance_micros"] == usd(10)
    # refus : trop de retrait, montant nul, sans raison, trop de décimales, magasin inconnu ou invalide
    cas = [({"amount_usd": -50, "reason": "xxx"}, 409), ({"amount_usd": 0, "reason": "xxx"}, 400),
           ({"amount_usd": 5, "reason": ""}, 400), ({"amount_usd": 5.123, "reason": "xxx"}, 400),
           ({"amount_usd": 10**7, "reason": "xxx"}, 400), ({"amount_usd": "x", "reason": "xxx"}, 400)]
    for corps, statut in cas:
        assert client.post("/staff/billing/credit-adjustment", json={"magasin_id": b["A"]["magasin"], **corps},
                           headers=staff).status_code == statut, corps
    assert client.post("/staff/billing/credit-adjustment", json={"magasin_id": str(ObjectId()), "amount_usd": 5, "reason": "xxx"},
                       headers=staff).status_code == 404
    assert client.post("/staff/billing/credit-adjustment", json={"magasin_id": "n'importe quoi", "amount_usd": 5, "reason": "xxx"},
                       headers=staff).status_code == 400
    assert solde(b["A"]["magasin"]) == usd(10) and solde(b["B"]["magasin"]) == 0
    # l'historique du magasin montre l'ajustement à son admin
    types = [l["type"] for l in client.get("/billing/credit", headers=h(b["A"]["admin"])).get_json()["items"]]
    assert types == ["adjustment", "adjustment"]
    assert all(r["ledger_ref"].startswith("LUMISTOK-") for r in db.tables.credit_ledger.find({}))


def test_sans_module_d_audit_rien_ne_plante(client, b):
    """Le module d'audit est livré par une autre branche : son absence ne casse pas la facturation."""
    fonds(b["A"]["magasin"], 20)
    assert client.post("/billing/subscribe", json={"plan_code": "starter", "period": "monthly"},
                       headers=h(b["A"]["admin"])).status_code == 200


def test_une_erreur_d_audit_ne_bloque_pas_un_paiement(client, b, monkeypatch):
    import sys
    import types

    module = types.ModuleType("services.audit_service")

    def casse(**kw):
        raise RuntimeError("audit en panne")

    module.enregistrer = casse
    monkeypatch.setitem(sys.modules, "services.audit_service", module)
    fonds(b["A"]["magasin"], 20)
    assert client.post("/billing/subscribe", json={"plan_code": "starter", "period": "monthly"},
                       headers=h(b["A"]["admin"])).status_code == 200
