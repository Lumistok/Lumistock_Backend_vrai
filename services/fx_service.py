"""Taux de change USD -> XAF (franc CFA, affiché « FCFA »).

Taux en direct depuis ``FX_RATES_URL`` (par défaut open.er-api.com), délai de
3 secondes, conservé 5 minutes en mémoire. Si le fournisseur est injoignable,
le dernier taux connu (même ancien) est utilisé ; sans aucun taux en mémoire,
``FxIndisponible`` est levée et la création d'une recharge répond 503.

Le taux est gardé en micros (taux x 1 000 000, entier) pour les calculs ; le
flottant ``usd_to_xaf`` ne sert qu'à l'affichage.
"""
import json
import logging
import threading
import time
import urllib.request
from decimal import Decimal, InvalidOperation

from flask import current_app

from services.billing_core import maintenant

journal = logging.getLogger("lumistok.fx")

URL_PAR_DEFAUT = "https://open.er-api.com/v6/latest/USD"
DUREE_CACHE = 300  # secondes
DELAI_HTTP = 3  # secondes
TAUX_MIN, TAUX_MAX = Decimal("1"), Decimal("100000")  # garde-fou contre une réponse absurde

_cache = {"taux_micros": None, "recu_a": None, "monotone": 0.0}
_verrou = threading.Lock()


class FxIndisponible(Exception):
    """Aucun taux de change disponible (fournisseur en panne, pas de cache)."""


def vider_cache():
    with _verrou:
        _cache.update(taux_micros=None, recu_a=None, monotone=0.0)


def _http_get_json(url, delai):
    """GET JSON ; isolé pour que les tests n'appellent jamais le réseau."""
    if not url.lower().startswith(("https://", "http://")):
        raise ValueError("FX_RATES_URL doit être une adresse http(s).")
    requete = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "Lumistok"})
    with urllib.request.urlopen(requete, timeout=delai) as reponse:  # noqa: S310 (adresse fixée par l'exploitant)
        return json.loads(reponse.read().decode("utf-8"))


def _lire_taux(donnees):
    """Extrait le taux XAF d'une réponse {"rates": {"XAF": ...}} en micros entiers."""
    rates = donnees.get("rates") if isinstance(donnees, dict) else None
    if not isinstance(rates, dict) or rates.get("XAF") is None:
        raise ValueError("Réponse sans taux XAF.")
    try:
        taux = Decimal(str(rates["XAF"]))
    except InvalidOperation:
        raise ValueError("Taux XAF illisible.")
    if not taux.is_finite() or not (TAUX_MIN <= taux <= TAUX_MAX):
        raise ValueError("Taux XAF hors limites.")
    return int(taux * 1_000_000)


def _etat(taux_micros, recu_a):
    return {"usd_to_xaf": taux_micros / 1_000_000, "rate_micros": taux_micros, "fetched_at": recu_a}


def taux(force=False):
    """Taux courant : ``{usd_to_xaf, rate_micros, fetched_at}``.

    :raises FxIndisponible: pas de taux récent et pas de taux en mémoire.
    """
    with _verrou:
        frais = _cache["taux_micros"] and time.monotonic() - _cache["monotone"] < DUREE_CACHE
        if frais and not force:
            return _etat(_cache["taux_micros"], _cache["recu_a"])
        url = (current_app.config.get("FX_RATES_URL") or URL_PAR_DEFAUT).strip()
        try:
            micros = _lire_taux(_http_get_json(url, DELAI_HTTP))
        except Exception as erreur:
            journal.warning("Taux de change indisponible : %s", erreur)
            if _cache["taux_micros"]:
                return _etat(_cache["taux_micros"], _cache["recu_a"])
            raise FxIndisponible("Taux de change indisponible.") from erreur
        _cache.update(taux_micros=micros, recu_a=maintenant(), monotone=time.monotonic())
        return _etat(micros, _cache["recu_a"])


def taux_ou_none():
    """Taux courant ou ``None`` : pour les factures et l'affichage, qui ne doivent pas échouer."""
    try:
        return taux()
    except FxIndisponible:
        return None


def taux_en_cache():
    """Dernier taux connu sans appel réseau (ou ``None``)."""
    with _verrou:
        if not _cache["taux_micros"]:
            return None
        return _etat(_cache["taux_micros"], _cache["recu_a"])
