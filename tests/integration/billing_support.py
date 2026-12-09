"""Fixtures partagées des tests de facturation (aucun appel réseau réel, horloge pilotée)."""
import hashlib
import hmac
import sys
import types
import urllib.request
import uuid
from datetime import datetime

import pytest
from bson import ObjectId

from extensions import db
from services import billing_core, billing_credit, billing_verrou, fx_service
from utils.jwt_token import generate_token

T0 = datetime(2026, 6, 15, 12, 0, 0)
SECRET = "whsec_test_secret_not_real"
TAUX = 600  # 1 USD = 600 FCFA dans les tests


def usd(valeur):
    return int(round(valeur * 1_000_000))


class FauxCamerPay:
    """Remplace ``camerpay_service._appeler`` : état des transactions piloté par le test."""

    def __init__(self):
        self.transactions, self.appels, self.panne_statut, self.panne_initiation = {}, [], False, False
        self.sur_statut = None  # fonction appelée au moment de la lecture du statut (simule une course)

    def __call__(self, methode, chemin, corps=None):
        self.appels.append((methode, chemin, corps))
        if methode == "POST":
            if self.panne_initiation:
                return 500, {"message": "Erreur interne"}
            identifiant = f"tx-{len(self.transactions) + 1}"
            self.transactions[identifiant] = {"invoice": corps["merchant_invoice_id"], "amount": str(corps["amount"]),
                                              "currency": "XAF", "status": "pending", "method": "mobile_money"}
            return 200, {"transaction_uuid": identifiant, "status": "pending",
                         "data": {"pay_url": f"https://pay.example.test/{identifiant}"}}
        if self.panne_statut:
            return 503, {}
        if self.sur_statut:
            self.sur_statut()
        identifiant = chemin.split("/")[3]
        t = self.transactions.get(identifiant)
        if not t:
            return 404, {}
        return 200, {"transaction": {"status": t["status"], "amount": t["amount"], "currency": t["currency"],
                                     "payment_method": t["method"], "merchant_invoice_id": t["invoice"]}}

    def payer(self, identifiant, montant=None, devise=None):
        t = self.transactions[identifiant]
        t["status"] = "completed"
        if montant is not None:
            t["amount"] = str(montant)
        if devise:
            t["currency"] = devise


def signer(uuid_tx, facture, statut, montant, secret=SECRET):
    return hmac.new(secret.encode(), f"{uuid_tx}|{facture}|{statut}|{montant}".encode(), hashlib.sha256).hexdigest()


@pytest.fixture(autouse=True)
def reseau_interdit(monkeypatch):
    """Tout appel réseau réel fait échouer le test."""
    appels = []

    def interdit(*args, **kwargs):
        appels.append(args)
        raise OSError("réseau interdit dans les tests")

    monkeypatch.setattr(urllib.request, "urlopen", interdit)
    yield
    assert appels == [], "un test a tenté un appel réseau réel"


@pytest.fixture(autouse=True)
def horloge():
    billing_core.fixer_horloge(T0)
    fx_service.vider_cache()
    billing_verrou.vider_cache()
    yield billing_core.fixer_horloge
    billing_core.fixer_horloge(None)
    fx_service.vider_cache()
    billing_verrou.vider_cache()


@pytest.fixture
def fx(monkeypatch):
    """Fournisseur de taux simulé : ``fx.rates`` modifiable, ``fx.panne`` pour couper."""
    etat = types.SimpleNamespace(rates={"XAF": TAUX}, panne=False, appels=0)

    def faux(url, delai):
        etat.appels += 1
        if etat.panne:
            raise OSError("fournisseur indisponible")
        return {"result": "success", "rates": dict(etat.rates)}

    monkeypatch.setattr(fx_service, "_http_get_json", faux)
    return etat


@pytest.fixture
def camerpay(app, monkeypatch):
    app.config.update(CAMERPAY_API_TOKEN="test-token-not-real", CAMERPAY_WEBHOOK_SECRET=SECRET,
                      CAMERPAY_API_BASE_URL="https://camerpay.test", FRONTEND_URL="https://app.lumistok.test")
    faux = FauxCamerPay()
    monkeypatch.setattr("services.camerpay_service._appeler", faux)
    return faux


@pytest.fixture
def audits(monkeypatch):
    """Faux ``services.audit_service`` : enregistre les appels (le vrai module vient d'une autre branche)."""
    journal = []
    module = types.ModuleType("services.audit_service")
    module.enregistrer = lambda **kw: journal.append(kw)
    monkeypatch.setitem(sys.modules, "services.audit_service", module)
    return journal


@pytest.fixture
def mails(monkeypatch, app):
    """Capture les emails au lieu de les envoyer."""
    app.config.update(MAIL_SENDER="Lumistok <no-reply@lumistok.test>", FRONTEND_URL="https://app.lumistok.test")
    envoyes = []

    def faux(msg, destinataire):
        envoyes.append({"to": destinataire, "subject": msg["Subject"], "msg": msg})
        return True

    monkeypatch.setattr("utils.email._envoyer", faux)
    return envoyes


@pytest.fixture
def b(app, fx):
    """Deux magasins (A, B) : un admin, un manager et un caissier chacun, plus un compte staff."""
    resultat = {}
    for nom in ("A", "B"):
        mid = ObjectId()
        db.tables.magasin.insert_one({
            "_id": mid, "denomination": f"Boutique {nom}", "is_active": True, "email": f"contact@{nom.lower()}.test",
            "pays": "Cameroun", "ville": "Douala", "created_at": T0,
            "licence": {"max_managers": 1, "max_livreurs": 2, "max_caissiers": 2}})
        ids = {"magasin": str(mid)}
        for role in ("admin", "manager", "caissier"):
            ids[role] = str(db.tables.users.insert_one({
                "name": role, "first_name": nom, "email": f"{role}@{nom.lower()}.test", "role": role,
                "magasin_id": mid, "is_active": True, "created_at": T0}).inserted_id)
        resultat[nom] = ids
    resultat["staff"] = str(db.tables.users.insert_one({
        "name": "Equipe", "first_name": "Staff", "email": "staff@lumistok.test", "role": "staff",
        "is_active": True, "created_at": T0}).inserted_id)
    return resultat


def h(utilisateur_id, role="admin"):
    return {"Authorization": f"Bearer {generate_token(utilisateur_id, role)}"}


def fonds(magasin_id, montant_usd):
    """Ajoute du crédit directement (hors API)."""
    with db.transaction():
        billing_core.verrouiller_magasin(magasin_id)
        billing_credit.appliquer(magasin_id, "adjustment", usd(montant_usd),
                                 ledger_ref=f"LUMISTOK-ADJUST-{uuid.uuid4()}", description="test")


def solde(magasin_id):
    return billing_credit.solde(magasin_id)
