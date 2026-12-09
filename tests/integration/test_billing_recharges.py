"""Recharges de crédit CamerPay : création, notification signée, double notification, montants, suivi, taux."""
import hmac as hmac_module
import logging
from datetime import timedelta

import pytest

from extensions import db
from services import camerpay_service, fx_service
from services.billing_core import micros_vers_xaf
from tests.integration.billing_support import (  # noqa: F401
    SECRET, T0, audits, b, camerpay, fonds, fx, h, horloge, mails, reseau_interdit, signer, solde, usd,
)

TOKEN = "test-token-not-real"


def _creer(client, b, montant=25, magasin="A"):
    return client.post("/billing/topups", json={"amount_usd": montant}, headers=h(b[magasin]["admin"]))


def _notifier(client, uuid_tx, ref, statut="completed", montant="15000", signature=None, forme=False, entete=False):
    signature = signer(uuid_tx, ref, statut, montant) if signature is None else signature
    corps = {"uuid": uuid_tx, "invoice_id": ref, "status": statut, "amount": montant}
    entetes = {}
    if entete:
        entetes["X-Camerpay-Signature"] = signature
    else:
        corps["signature"] = signature
    return client.post("/billing/camerpay/webhook", **({"data": corps} if forme else {"json": corps}), headers=entetes)


def _nb_credits(magasin_id):
    return sum(1 for ligne in db.tables.credit_ledger.find({}) if ligne["type"] == "topup" and str(ligne["magasin_id"]) == magasin_id)


# --- Taux de change ----------------------------------------------------------------------------
def test_arrondi_au_franc_superieur():
    assert micros_vers_xaf(25_000_000, 565_123_456) == 14129  # 14 128,086 -> 14 129
    assert micros_vers_xaf(25_000_000, 600_000_000) == 15000  # pile : pas d'arrondi en trop
    assert micros_vers_xaf(5_000_000, 600_000_001) == 3001


def test_taux_en_cache_cinq_minutes(app, fx):
    assert fx_service.taux()["usd_to_xaf"] == 600 and fx_service.taux()["rate_micros"] == 600_000_000
    assert fx.appels == 1
    fx.rates["XAF"] = 610.5
    fx_service._cache["monotone"] -= 301  # le cache a plus de 5 minutes
    assert fx_service.taux()["rate_micros"] == 610_500_000 and fx.appels == 2


def test_taux_indisponible_sans_cache_puis_dernier_taux_connu(app, fx):
    fx.panne = True
    with pytest.raises(fx_service.FxIndisponible):
        fx_service.taux()
    assert fx_service.taux_ou_none() is None
    fx.panne = False
    fx_service.taux()
    fx.panne = True
    fx_service._cache["monotone"] -= 301
    assert fx_service.taux()["usd_to_xaf"] == 600  # fournisseur en panne : on garde le dernier taux


@pytest.mark.parametrize("rates", [{}, {"XAF": 0}, {"XAF": "abc"}, {"XAF": -5}, {"XAF": 10**9}])
def test_reponse_de_taux_absurde_refusee(app, fx, rates):
    fx.rates = rates
    assert fx_service.taux_ou_none() is None


def test_route_fx_rate(client, b, fx):
    r = client.get("/billing/fx-rate", headers=h(b["A"]["admin"]))
    assert r.status_code == 200 and r.get_json()["usd_to_xaf"] == 600 and r.get_json()["fetched_at"].endswith("Z")
    fx_service.vider_cache()
    fx.panne = True
    assert client.get("/billing/fx-rate", headers=h(b["A"]["admin"])).status_code == 503
    assert client.get("/billing/overview", headers=h(b["A"]["admin"])).get_json()["fx"] is None  # l'aperçu ne plante pas


# --- Création -------------------------------------------------------------------------------------
def test_creer_une_recharge(client, b, camerpay):
    r = _creer(client, b)
    assert r.status_code == 200, r.get_json()
    corps = r.get_json()
    assert corps["invoice_id"].startswith("LUMISTOK-TOPUP-") and corps["status"] == "pending"
    assert corps["amount_usd"] == 25 and corps["amount_xaf"] == 15000 and corps["rate"] == 600
    assert corps["pay_url"].startswith("https://pay.example.test/") and corps["reused"] is False
    methode, chemin, envoye = camerpay.appels[0]
    assert (methode, chemin) == ("POST", "/api/payment/initiate")
    assert envoye["amount"] == 15000 and envoye["currency"] == "XAF" and envoye["source"] == "lumistok_credit"
    assert envoye["merchant_invoice_id"] == corps["invoice_id"] and envoye["customer_email"] == "admin@a.test"
    assert envoye["merchant_callback_url"].endswith("/billing/camerpay/webhook")
    assert envoye["merchant_return_url"] == f"https://app.lumistok.test/dashboard/billing/credit?topup={corps['invoice_id']}"
    assert envoye["idempotency_key"] and envoye["description"] == "Lumistok - recharge de credit"
    assert not any("KH-" in str(v) or "KmerHosting" in str(v) for v in envoye.values())
    assert solde(b["A"]["magasin"]) == 0  # rien n'est crédité avant le paiement


def test_meme_montant_reutilise_la_recharge_ouverte(client, b, camerpay):
    premiere = _creer(client, b).get_json()
    deuxieme = _creer(client, b).get_json()
    assert deuxieme["invoice_id"] == premiere["invoice_id"] and deuxieme["reused"] is True
    assert len([a for a in camerpay.appels if a[0] == "POST"]) == 1
    autre = _creer(client, b, 30).get_json()
    assert autre["invoice_id"] != premiere["invoice_id"]
    # une recharge d'un autre magasin n'est jamais réutilisée
    assert _creer(client, b, 25, "B").get_json()["invoice_id"] != premiere["invoice_id"]


@pytest.mark.parametrize("montant", [4.99, 5000.01, 0, -10, "abc", None, True, 10.123, "1e30"])
def test_montants_hors_limites_refuses(client, b, camerpay, montant):
    r = _creer(client, b, montant)
    assert r.status_code == 400 and r.get_json()["code"] in ("amount_out_of_range", "invalid_amount")
    assert camerpay.appels == []


@pytest.mark.parametrize("montant", [5, "5", 5000, "12,50"])
def test_montants_limites_acceptes(client, b, camerpay, montant):
    assert _creer(client, b, montant).status_code == 200


def test_paiement_non_configure_repond_503(client, b, app):
    app.config["CAMERPAY_API_TOKEN"] = ""
    r = _creer(client, b)
    assert r.status_code == 503 and r.get_json()["code"] == "payment_not_configured"


def test_taux_indisponible_repond_503(client, b, camerpay, fx):
    fx.panne = True
    r = _creer(client, b)
    assert r.status_code == 503 and r.get_json()["code"] == "fx_unavailable"
    assert camerpay.appels == [] and db.tables.topups.count_documents({}) == 0


def test_echec_d_initiation(client, b, camerpay):
    camerpay.panne_initiation = True
    r = _creer(client, b)
    assert r.status_code == 502 and r.get_json()["code"] == "camerpay_initiation_failed"
    assert [t["status"] for t in db.tables.topups.find({})] == ["failed"]
    camerpay.panne_initiation = False
    assert _creer(client, b).status_code == 200  # nouvelle tentative possible


def test_le_jeton_n_apparait_jamais_dans_les_journaux(client, b, camerpay, caplog):
    caplog.set_level(logging.DEBUG)
    camerpay.panne_initiation = True
    _creer(client, b)
    assert TOKEN not in caplog.text and SECRET not in caplog.text


# --- Notification signée ---------------------------------------------------------------------------------
def test_notification_valide_credite_une_fois(client, b, camerpay, audits):
    corps = _creer(client, b).get_json()
    ref = corps["invoice_id"]
    camerpay.payer("tx-1")
    r = _notifier(client, "tx-1", ref)
    assert r.status_code == 200 and r.get_json() == {"ok": True, "status": "completed"}
    assert solde(b["A"]["magasin"]) == usd(25) and _nb_credits(b["A"]["magasin"]) == 1
    suivi = client.get(f"/billing/topups/{ref}", headers=h(b["A"]["admin"])).get_json()
    assert suivi["status"] == "completed" and suivi["credited"] is True and suivi["balance_micros"] == usd(25)
    assert suivi["pay_url"] is None
    ligne = client.get("/billing/credit", headers=h(b["A"]["admin"])).get_json()["items"][0]
    assert ligne["type"] == "topup" and ligne["montant_micros"] == usd(25) and ligne["reference"] == ref
    assert ligne["description"] == "Lumistok - recharge de credit"
    ledger = list(db.tables.credit_ledger.find({}))[0]
    assert ledger["ledger_ref"].startswith("LUMISTOK-")
    assert [a["action"] for a in audits] == ["topup.completed"]
    assert not any("KH-" in str(x) or "KmerHosting" in str(x) for x in (ref, ledger["ledger_ref"], ligne["description"]))


def test_notification_en_formulaire_et_signature_en_entete(client, b, camerpay):
    ref = _creer(client, b).get_json()["invoice_id"]
    camerpay.payer("tx-1")
    assert _notifier(client, "tx-1", ref, forme=True, entete=True).status_code == 200
    assert solde(b["A"]["magasin"]) == usd(25)


def test_signature_invalide_refusee_sans_effet(client, b, camerpay):
    ref = _creer(client, b).get_json()["invoice_id"]
    camerpay.payer("tx-1")
    for signature in ("0" * 64, "", "zz", signer("tx-1", ref, "completed", "15000", secret="autre-secret")):
        r = _notifier(client, "tx-1", ref, signature=signature)
        assert r.status_code == 401, signature
    # signature valide pour un autre montant que celui envoyé : refusée aussi
    assert _notifier(client, "tx-1", ref, signature=signer("tx-1", ref, "completed", "1")).status_code == 401
    assert solde(b["A"]["magasin"]) == 0
    assert db.tables.topups.find_one({})["status"] == "pending"
    assert [a for a in camerpay.appels if a[0] == "GET"] == []  # rien lu chez CamerPay pour une signature fausse


def test_signature_comparee_en_temps_constant(app, monkeypatch):
    app.config["CAMERPAY_WEBHOOK_SECRET"] = SECRET
    appels = []
    reel = hmac_module.compare_digest
    monkeypatch.setattr(camerpay_service.hmac, "compare_digest", lambda a, c: appels.append(1) or reel(a, c))
    assert camerpay_service.signature_valide("u", "i", "completed", ["5"], signer("u", "i", "completed", "5"))
    assert appels
    app.config["CAMERPAY_WEBHOOK_SECRET"] = ""
    assert not camerpay_service.signature_valide("u", "i", "completed", ["5"], signer("u", "i", "completed", "5"))


def test_secret_absent_refuse_toute_notification(client, b, camerpay, app):
    ref = _creer(client, b).get_json()["invoice_id"]
    app.config["CAMERPAY_WEBHOOK_SECRET"] = ""
    assert _notifier(client, "tx-1", ref).status_code == 401


def test_reference_d_une_autre_origine_refusee(client, b, camerpay):
    _creer(client, b)
    camerpay.payer("tx-1")
    for ref in ("KH-TOPUP-123-abc", "LUMISTOK-ORDER-1", "LMK-TOPUP-0f0f0f0f-0f0f-0f0f-0f0f-0f0f0f0f0f0f"):
        r = _notifier(client, "tx-1", ref)
        assert r.status_code == 400 and r.get_json()["code"] == "invalid_invoice", ref
    inconnue = "LUMISTOK-TOPUP-0f0f0f0f-0f0f-4f0f-8f0f-0f0f0f0f0f0f"
    assert _notifier(client, "tx-1", inconnue).status_code == 404
    assert _notifier(client, "tx-1", "").status_code == 400
    assert solde(b["A"]["magasin"]) == 0


def test_double_notification_credite_une_seule_fois(client, b, camerpay):
    ref = _creer(client, b).get_json()["invoice_id"]
    camerpay.payer("tx-1")
    assert _notifier(client, "tx-1", ref).status_code == 200
    assert _notifier(client, "tx-1", ref).status_code == 200
    # puis la relecture par l'utilisateur
    assert client.get(f"/billing/topups/{ref}", headers=h(b["A"]["admin"])).get_json()["status"] == "completed"
    assert _notifier(client, "tx-1", ref).status_code == 200
    assert solde(b["A"]["magasin"]) == usd(25) and _nb_credits(b["A"]["magasin"]) == 1
    assert db.tables.credit_ledger.count_documents({}) == 1


def test_deux_notifications_et_un_sondage_imbriques_creditent_une_fois(client, b, camerpay):
    """Course simulée : pendant la relecture du statut de la 1re notification, la 2de notification et
    un sondage arrivent et terminent leur travail. La 1re trouve alors la recharge déjà créditée."""
    ref = _creer(client, b).get_json()["invoice_id"]
    camerpay.payer("tx-1")

    def concurrent():
        camerpay.sur_statut = None
        assert _notifier(client, "tx-1", ref).status_code == 200
        client.get(f"/billing/topups/{ref}", headers=h(b["A"]["admin"]))

    camerpay.sur_statut = concurrent
    r = _notifier(client, "tx-1", ref)
    assert r.status_code == 200 and r.get_json()["status"] == "completed"
    assert solde(b["A"]["magasin"]) == usd(25) and _nb_credits(b["A"]["magasin"]) == 1


def test_le_corps_de_la_notification_ne_fait_pas_foi(client, b, camerpay):
    """Signature valide mais CamerPay dit « pending » : aucun crédit."""
    ref = _creer(client, b).get_json()["invoice_id"]
    assert _notifier(client, "tx-1", ref, statut="completed").status_code == 200
    assert solde(b["A"]["magasin"]) == 0 and db.tables.topups.find_one({})["status"] == "pending"


def test_notification_avec_un_autre_uuid_refusee(client, b, camerpay):
    ref = _creer(client, b).get_json()["invoice_id"]
    r = _notifier(client, "tx-autre", ref)
    assert r.status_code == 400 and r.get_json()["code"] == "transaction_mismatch"


def test_statut_illisible_chez_camerpay(client, b, camerpay):
    ref = _creer(client, b).get_json()["invoice_id"]
    camerpay.panne_statut = True
    assert _notifier(client, "tx-1", ref).status_code == 502
    assert solde(b["A"]["magasin"]) == 0
    camerpay.panne_statut = False
    camerpay.payer("tx-1")
    # le sondage de l'utilisateur rattrape la notification perdue
    assert client.get(f"/billing/topups/{ref}", headers=h(b["A"]["admin"])).get_json()["status"] == "completed"
    assert solde(b["A"]["magasin"]) == usd(25)


# --- Montants -----------------------------------------------------------------------------------------------
def test_montant_different_met_la_recharge_en_revue_sans_credit(client, b, camerpay, audits):
    ref = _creer(client, b).get_json()["invoice_id"]
    camerpay.payer("tx-1", montant="100")
    r = _notifier(client, "tx-1", ref, montant="100")
    assert r.status_code == 200 and r.get_json()["status"] == "review"
    assert solde(b["A"]["magasin"]) == 0 and db.tables.credit_ledger.count_documents({}) == 0
    assert db.tables.topups.find_one({})["review_reason"] == "amount_mismatch"
    evenements = [a for a in audits if a["action"] == "topup.review"]
    assert len(evenements) == 1 and evenements[0]["details"]["provider_amount"] == "100"
    # une notification de plus ne change rien
    _notifier(client, "tx-1", ref, montant="100")
    assert solde(b["A"]["magasin"]) == 0 and len([a for a in audits if a["action"] == "topup.review"]) == 1


@pytest.mark.parametrize("montant,devise,accepte", [
    ("15000", "XAF", True), ("15250", "XAF", True), ("14700", "XOF", True), ("15001", "", True),
    ("15400", "XAF", False), ("14000", "XAF", False), ("25.00", "USD", True), ("25", "", True),
    ("24.00", "USD", False), ("15000", "EUR", False), ("abc", "XAF", False), ("-1", "XAF", False),
])
def test_tolerance_des_montants(client, b, camerpay, montant, devise, accepte):
    ref = _creer(client, b).get_json()["invoice_id"]
    camerpay.payer("tx-1", montant=montant, devise=devise or None)
    camerpay.transactions["tx-1"]["currency"] = devise
    _notifier(client, "tx-1", ref, montant=montant)
    assert (solde(b["A"]["magasin"]) == usd(25)) is accepte
    assert db.tables.topups.find_one({})["status"] == ("completed" if accepte else "review")


def test_le_montant_credite_est_celui_demande_pas_celui_du_taux_du_jour(client, b, camerpay, fx):
    ref = _creer(client, b).get_json()["invoice_id"]
    fx.rates["XAF"] = 900  # le taux bouge entre la création et le paiement
    fx_service._cache["monotone"] -= 301
    camerpay.payer("tx-1")
    _notifier(client, "tx-1", ref)
    assert solde(b["A"]["magasin"]) == usd(25)


def test_revue_staff_credit_ou_rejet(client, b, camerpay, audits):
    ref = _creer(client, b).get_json()["invoice_id"]
    camerpay.payer("tx-1", montant="100")
    _notifier(client, "tx-1", ref, montant="100")
    staff = h(b["staff"], "staff")
    liste = client.get("/staff/billing/topups?status=review", headers=staff).get_json()
    assert liste["total"] == 1 and liste["items"][0]["invoice_id"] == ref and liste["items"][0]["store_name"] == "Boutique A"
    assert liste["items"][0]["provider_amount"] == "100" and liste["items"][0]["review_reason"] == "amount_mismatch"
    assert client.get("/staff/billing/topups?status=review", headers=h(b["A"]["admin"])).status_code == 403
    assert client.post(f"/staff/billing/topups/{ref}/resolve", json={"decision": "x"}, headers=staff).status_code == 400
    r = client.post(f"/staff/billing/topups/{ref}/resolve", json={"decision": "credit", "note": "vérifié chez CamerPay"}, headers=staff)
    assert r.status_code == 200 and r.get_json()["status"] == "completed"
    assert solde(b["A"]["magasin"]) == usd(25)
    assert client.post(f"/staff/billing/topups/{ref}/resolve", json={"decision": "credit"}, headers=staff).status_code == 409
    assert solde(b["A"]["magasin"]) == usd(25) and _nb_credits(b["A"]["magasin"]) == 1
    assert "topup.resolved" in [a["action"] for a in audits]
    # rejet
    ref2 = _creer(client, b, 40).get_json()["invoice_id"]
    camerpay.payer("tx-2", montant="1")
    _notifier(client, "tx-2", ref2, montant="1")
    r = client.post(f"/staff/billing/topups/{ref2}/resolve", json={"decision": "reject", "note": "paiement non reçu"}, headers=staff)
    assert r.get_json()["status"] == "failed" and solde(b["A"]["magasin"]) == usd(25)


# --- Sondage ------------------------------------------------------------------------------------------------
def test_sondage_en_attente_puis_paye(client, b, camerpay, horloge):
    ref = _creer(client, b).get_json()["invoice_id"]
    admin = h(b["A"]["admin"])
    assert client.get(f"/billing/topups/{ref}", headers=admin).get_json()["status"] == "pending"
    camerpay.transactions["tx-1"]["status"] = "processing"
    horloge(T0 + timedelta(seconds=10))
    assert client.get(f"/billing/topups/{ref}", headers=admin).get_json()["status"] == "processing"
    camerpay.payer("tx-1")
    horloge(T0 + timedelta(seconds=20))
    r = client.get(f"/billing/topups/{ref}", headers=admin).get_json()
    assert r["status"] == "completed" and r["balance_micros"] == usd(25)
    for i in range(3):
        horloge(T0 + timedelta(seconds=30 + i))
        client.get(f"/billing/topups/{ref}", headers=admin)
    assert solde(b["A"]["magasin"]) == usd(25) and _nb_credits(b["A"]["magasin"]) == 1


def test_sondage_paiement_echoue_ou_annule(client, b, camerpay):
    ref = _creer(client, b).get_json()["invoice_id"]
    camerpay.transactions["tx-1"]["status"] = "cancelled"
    r = client.get(f"/billing/topups/{ref}", headers=h(b["A"]["admin"])).get_json()
    assert r["status"] == "cancelled" and r["pay_url"] is None and solde(b["A"]["magasin"]) == 0
    assert _creer(client, b).get_json()["invoice_id"] != ref  # une recharge fermée n'est pas réutilisée


def test_recharge_d_un_autre_magasin_introuvable(client, b, camerpay):
    ref = _creer(client, b).get_json()["invoice_id"]
    assert client.get(f"/billing/topups/{ref}", headers=h(b["B"]["admin"])).status_code == 404
    assert client.get("/billing/topups/LUMISTOK-TOPUP-inconnu", headers=h(b["A"]["admin"])).status_code == 404


def test_rapprochement_horaire_regle_une_notification_perdue(app, client, b, camerpay, horloge):
    from services import billing_renouvellement

    ref = _creer(client, b).get_json()["invoice_id"]
    camerpay.payer("tx-1")
    horloge(T0 + timedelta(minutes=30))
    billing_renouvellement.tick()
    assert solde(b["A"]["magasin"]) == usd(25) and db.tables.topups.find_one({"merchant_ref": ref})["status"] == "completed"
    billing_renouvellement.tick()
    assert _nb_credits(b["A"]["magasin"]) == 1
