"""Briques communes de la facturation : horloge, argent entier, erreurs, audit.

Tout l'argent est en « micros » de dollar (entiers : 1 USD = 1 000 000). Aucun
flottant ne sert à un calcul : le prorata, l'arrondi des francs et les
sommes se font en entiers. Les flottants n'apparaissent que dans les champs
d'affichage de l'API (``*_usd``, ``usd_to_xaf``).
"""
import calendar
import logging
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from bson import ObjectId

from extensions import db

journal = logging.getLogger("lumistok.billing")

MICROS = 1_000_000
PERIODES = ("monthly", "yearly")
MOIS_PAR_PERIODE = {"monthly": 1, "yearly": 12}
MIN_MISE_A_NIVEAU_MICROS = 10_000  # 0,01 USD
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# --------------------------------------------------------------------------- horloge
_horloge = {"fixe": None}


def maintenant():
    """Heure UTC naïve (comme en base). Les tests la pilotent avec ``fixer_horloge``."""
    fixe = _horloge["fixe"]
    if fixe is not None:
        return fixe() if callable(fixe) else fixe
    return datetime.utcnow()


def fixer_horloge(valeur):
    """Fige l'horloge (datetime ou fonction) ; ``None`` la libère. Réservé aux tests."""
    _horloge["fixe"] = valeur


def iso(date):
    """Date UTC en ISO 8601 avec « Z » pour l'API."""
    if not isinstance(date, datetime):
        return None
    return date.replace(microsecond=0).isoformat() + "Z"


def ajouter_mois(date, mois, jour=None):
    """Ajoute des mois calendaires ; le jour est ramené à la fin du mois si besoin.

    ``jour`` est le jour d'ancrage de l'abonnement : le 31 janvier + 1 mois donne
    le 28 février, mais le mois suivant retombe bien sur le 31 mars.
    """
    total = date.year * 12 + (date.month - 1) + mois
    annee, mois_index = divmod(total, 12)
    mois_index += 1
    voulu = jour or date.day
    return date.replace(year=annee, month=mois_index, day=min(voulu, calendar.monthrange(annee, mois_index)[1]))


# --------------------------------------------------------------------------- argent
def ceil_div(a, b):
    return -(-a // b)


def round_div(a, b):
    """Division entière arrondie au plus proche (0,5 vers le haut), pour a >= 0."""
    return (2 * a + b) // (2 * b)


def usd(micros):
    """Micros -> dollars pour l'affichage uniquement."""
    return None if micros is None else micros / MICROS


def lire_montant_usd(valeur, signe=False, decimales=2):
    """Montant en dollars saisi par l'utilisateur -> micros entiers.

    Accepte un entier, une chaîne ou un nombre JSON ; refuse les booléens, NaN,
    l'infini et plus de ``decimales`` décimales (les cents).
    """
    if isinstance(valeur, bool) or valeur is None:
        raise ErreurFacturation("invalid_amount", "Montant invalide.", 400)
    try:
        nombre = Decimal(str(valeur).strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        raise ErreurFacturation("invalid_amount", "Montant invalide.", 400)
    if not nombre.is_finite() or (nombre < 0 and not signe):
        raise ErreurFacturation("invalid_amount", "Montant invalide.", 400)
    try:
        arrondi = nombre.quantize(Decimal(1).scaleb(-decimales), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise ErreurFacturation("invalid_amount", "Montant invalide.", 400)
    if nombre != arrondi:
        raise ErreurFacturation("invalid_amount", f"Au plus {decimales} décimales.", 400)
    return int(nombre * MICROS)


def micros_vers_xaf(micros, taux_micros):
    """Dollars (micros) -> francs CFA entiers, arrondis au franc SUPÉRIEUR.

    ``taux_micros`` = taux USD->XAF multiplié par 1 000 000.
    """
    if micros is None or not taux_micros:
        return None
    return ceil_div(micros * taux_micros, MICROS * MICROS)


def libelle_usd(micros):
    """« 7,99 USD » (virgule décimale, arrondi à deux décimales) pour les emails."""
    cents = round_div(abs(micros), 10_000) if micros is not None else 0
    signe = "-" if micros and micros < 0 else ""
    return f"{signe}{cents // 100},{cents % 100:02d} USD"


# --------------------------------------------------------------------------- erreurs
class ErreurFacturation(Exception):
    """Erreur métier : code stable pour le frontend, message en français, statut HTTP."""

    def __init__(self, code, message, status=400, **extra):
        super().__init__(message)
        self.code, self.message, self.status, self.extra = code, message, status, extra

    def corps(self):
        return {"code": self.code, "message": self.message, "error": self.message, **self.extra}


class CreditInsuffisant(ErreurFacturation):
    def __init__(self, solde, requis):
        super().__init__(
            "insufficient_credit",
            "Crédit insuffisant : rechargez votre crédit pour continuer.",
            402, missing_micros=max(0, requis - solde), balance_micros=solde, required_micros=requis)


# --------------------------------------------------------------------------- magasin
def oid(valeur):
    try:
        return ObjectId(str(valeur))
    except Exception:
        raise ErreurFacturation("invalid_id", "Identifiant invalide.", 400)


def verrouiller_magasin(magasin_id):
    """Verrouille la ligne du magasin pour la durée de la transaction en cours.

    Toute opération qui touche à l'argent d'un magasin (abonnement, crédit,
    renouvellement, recharge) commence ici : deux opérations simultanées sur le
    même magasin s'exécutent donc l'une après l'autre, sur des données à jour.
    À appeler DANS ``db.transaction()``.
    """
    magasin = db.tables.magasin.find_one({"_id": oid(magasin_id)})
    if not magasin:
        raise ErreurFacturation("store_not_found", "Magasin introuvable.", 404)
    return magasin


# --------------------------------------------------------------------------- audit et réglages
def audit(action, acteur=None, cible_type=None, cible_id=None, magasin_id=None, details=None):
    """Journal d'audit ; ne lève jamais (le journal ne doit pas bloquer un paiement)."""
    try:
        from services.audit_service import enregistrer
    except ImportError:
        return
    try:
        enregistrer(acteur=acteur, action=action, cible_type=cible_type,
                    cible_id=None if cible_id is None else str(cible_id),
                    magasin_id=None if magasin_id is None else str(magasin_id),
                    details=_json_sur(details))
    except Exception:
        journal.warning("Audit %s non enregistré", action, exc_info=True)


def _json_sur(valeur):
    if isinstance(valeur, dict):
        return {str(k): _json_sur(v) for k, v in valeur.items()}
    if isinstance(valeur, (list, tuple)):
        return [_json_sur(v) for v in valeur]
    if isinstance(valeur, datetime):
        return iso(valeur)
    if isinstance(valeur, ObjectId):
        return str(valeur)
    if isinstance(valeur, Decimal):
        return str(valeur)
    return valeur


def abonnement_obligatoire():
    """Réglage staff ``enforce_subscription`` ; faux s'il n'existe pas (défaut)."""
    try:
        reglages = db.tables["platform_settings"].find_one({})
    except Exception:
        return False
    return bool(reglages and reglages.get("enforce_subscription") is True)
