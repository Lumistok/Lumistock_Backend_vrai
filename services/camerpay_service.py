"""Client CamerPay (même intégration que le tableau de bord KmerHosting).

Configuration (variables d'environnement, jamais dans le dépôt) :
- ``CAMERPAY_API_BASE_URL`` (défaut https://camerpay.biz) ;
- ``CAMERPAY_API_TOKEN`` : jeton d'API, JAMAIS écrit dans les journaux ;
- ``CAMERPAY_WEBHOOK_SECRET`` : secret de signature des notifications.

Sans jeton, ``configure()`` est faux et la création d'une recharge répond
503 ``payment_not_configured`` (aucun plantage).
"""
import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from flask import current_app

journal = logging.getLogger("lumistok.camerpay")

BASE_PAR_DEFAUT = "https://camerpay.biz"
DELAI_HTTP = 15  # secondes
STATUTS = ("pending", "processing", "completed", "failed", "refunded", "cancelled")
CLES_URL_PAIEMENT = ("pay_url", "redirect_url", "payment_url", "checkout_url")


class CamerPayErreur(Exception):
    """Échec d'un appel CamerPay. Le message ne contient jamais le jeton."""

    def __init__(self, message, http=None):
        super().__init__(message)
        self.http = http


def _base():
    return (current_app.config.get("CAMERPAY_API_BASE_URL") or BASE_PAR_DEFAUT).strip().rstrip("/")


def _jeton():
    return (current_app.config.get("CAMERPAY_API_TOKEN") or "").strip()


def secret_webhook():
    return (current_app.config.get("CAMERPAY_WEBHOOK_SECRET") or "").strip()


def configure():
    return bool(_jeton())


def _appeler(methode, chemin, corps=None):
    """Appel JSON authentifié ; retourne (code HTTP, corps JSON). Isolé pour les tests."""
    jeton = _jeton()
    if not jeton:
        raise CamerPayErreur("CamerPay n'est pas configuré.")
    url = f"{_base()}{chemin}"
    donnees = json.dumps(corps).encode("utf-8") if corps is not None else None
    requete = urllib.request.Request(url, data=donnees, method=methode, headers={
        "Authorization": f"Bearer {jeton}", "Content-Type": "application/json",
        "Accept": "application/json", "User-Agent": "Lumistok"})
    try:
        with urllib.request.urlopen(requete, timeout=DELAI_HTTP) as reponse:  # noqa: S310
            brut, code = reponse.read().decode("utf-8", "replace"), reponse.status
    except urllib.error.HTTPError as e:
        brut, code = e.read().decode("utf-8", "replace"), e.code
    except Exception as e:
        # Seul le type de l'erreur est consigné : jamais l'URL complète ni l'en-tête.
        journal.warning("Appel CamerPay %s %s impossible (%s)", methode, chemin.split("?")[0], type(e).__name__)
        raise CamerPayErreur("CamerPay est injoignable.") from e
    try:
        return code, json.loads(brut) if brut else {}
    except ValueError:
        return code, {}


def _texte(valeur):
    return "" if valeur is None else str(valeur).strip()


def _imbrique(corps, cle):
    interne = corps.get(cle) if isinstance(corps, dict) else None
    return interne if isinstance(interne, dict) else {}


def url_de_paiement(corps):
    """Adresse de la page de paiement (haut niveau ou sous ``data``), https obligatoire."""
    for source in (corps if isinstance(corps, dict) else {}, _imbrique(corps, "data")):
        for cle in CLES_URL_PAIEMENT:
            url = _texte(source.get(cle))
            if url:
                return url if url.lower().startswith("https://") else ""
    return ""


def initier(montant_xaf, email, nom, facture, url_retour, url_notification, cle_idempotence):
    """Crée le paiement ; retourne ``{transaction_uuid, status, pay_url}``.

    :raises CamerPayErreur: refus, panne ou réponse sans adresse de paiement https.
    """
    code, corps = _appeler("POST", "/api/payment/initiate", {
        "amount": int(montant_xaf), "currency": "XAF",
        "customer_email": email, "customer_name": nom,
        "merchant_invoice_id": facture,
        "merchant_callback_url": url_notification, "merchant_return_url": url_retour,
        "idempotency_key": cle_idempotence, "source": "lumistok_credit",
        "description": "Lumistok - recharge de credit",
    })
    url = url_de_paiement(corps)
    if not (200 <= code < 300) or not url:
        raise CamerPayErreur("CamerPay a refusé la création du paiement.", code)
    donnees = _imbrique(corps, "data")
    statut = _texte(corps.get("status") or donnees.get("status")).lower()
    return {
        "transaction_uuid": _texte(corps.get("transaction_uuid") or corps.get("uuid")
                                   or donnees.get("transaction_uuid") or donnees.get("uuid")),
        "status": statut if statut in STATUTS else "pending",
        "pay_url": url,
    }


def statut(transaction_uuid):
    """État d'une transaction auprès de CamerPay (source de vérité).

    Retourne ``{status, amount, currency, payment_method, failure_reason, paid_at, invoice}``.
    """
    chemin = f"/api/payment/{urllib.parse.quote(_texte(transaction_uuid), safe='')}/status"
    code, corps = _appeler("GET", chemin)
    if not (200 <= code < 300) or not isinstance(corps, dict):
        raise CamerPayErreur("Impossible de vérifier le statut du paiement.", code)
    transaction = _imbrique(corps, "transaction")

    def champ(*noms):
        for source in (corps, transaction):
            for nom in noms:
                valeur = _texte(source.get(nom))
                if valeur:
                    return valeur
        return ""

    return {
        "status": champ("status").lower(),
        "amount": champ("amount"),
        "currency": (champ("currency", "settlement_currency")).upper(),
        "payment_method": champ("payment_method"),
        "failure_reason": champ("failure_reason") or None,
        "paid_at": champ("paid_at", "completed_at") or None,
        "invoice": champ("invoice_id", "merchant_invoice_id") or None,
    }


def signature_attendue(uuid, facture, statut_recu, montant):
    """HMAC-SHA256 hexadécimal de ``uuid|facture|statut|montant`` avec le secret."""
    secret = secret_webhook()
    if not secret:
        return None
    message = f"{uuid}|{facture}|{statut_recu}|{montant}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def signature_valide(uuid, facture, statut_recu, montants, signature):
    """Compare la signature reçue à l'attendue en temps constant.

    ``montants`` : écritures possibles du montant (le corps JSON peut avoir
    transformé « 6500 » en 6500.0) ; une seule doit correspondre.
    """
    recue = _texte(signature).lower()
    if not secret_webhook() or len(recue) != 64:
        return False
    ok = False
    for montant in montants:
        attendue = signature_attendue(uuid, facture, statut_recu, montant)
        ok = hmac.compare_digest(attendue.encode("ascii"), recue.encode("ascii", "ignore")) or ok
    return ok
