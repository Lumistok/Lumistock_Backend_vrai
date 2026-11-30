"""Heure locale du magasin.

Les horodatages sont enregistrés en UTC. Les notions « aujourd'hui », « ce
mois-ci », « avant minuit »… dépendent du magasin : une vente faite à 23 h 30 à
Abidjan (UTC+0) est le même jour à Abidjan, mais déjà le lendemain à Douala
(UTC+1). Le serveur peut servir des magasins de plusieurs pays en même temps :
on ne change donc pas l'heure du processus (partagée par tous les fils), on
calcule l'heure du magasin de la requête en cours.

Fuseau utilisé, dans l'ordre :
1. celui fixé explicitement (``fuseau_du_magasin(...)``, tâches de fond) ;
2. celui du magasin de l'utilisateur connecté (fuseau enregistré, sinon pays) ;
3. ``APP_TIMEZONE`` du serveur (Africa/Douala par défaut).
"""
import contextvars
from contextlib import contextmanager
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

_magasin_force = contextvars.ContextVar("magasin_force", default=None)
_ABSENT = object()


def fuseau_par_defaut():
    try:
        from flask import current_app
        nom = current_app.config.get("APP_TIMEZONE")
    except Exception:
        nom = None
    try:
        return ZoneInfo(nom or "Africa/Douala")
    except Exception:
        return ZoneInfo("Africa/Douala")


def _magasin_requete():
    """Magasin de l'utilisateur connecté (lu une fois par requête), ou None."""
    try:
        from flask import g, has_request_context
    except Exception:
        return None
    if not has_request_context():
        return None
    cache = getattr(g, "_magasin_courant", _ABSENT)
    if cache is not _ABSENT:
        return cache
    magasin = None
    try:
        from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request
        verify_jwt_in_request(optional=True)
        identite = get_jwt_identity()
        if identite:
            from bson import ObjectId
            from extensions import db
            user = db.tables.users.find_one({"_id": ObjectId(str(identite))})
            if user and user.get("magasin_id"):
                magasin = db.tables.magasin.find_one({"_id": ObjectId(str(user["magasin_id"]))})
    except Exception:
        magasin = None
    g._magasin_courant = magasin
    return magasin


def magasin_courant():
    """Magasin dont on calcule l'heure et le pays : celui fixé par
    ``fuseau_du_magasin`` (tâches de fond), sinon celui de l'utilisateur connecté."""
    force = _magasin_force.get()
    return force if force is not None else _magasin_requete()


def fuseau_courant():
    from utils.pays import fuseau_magasin

    nom = fuseau_magasin(magasin_courant())
    if nom:
        try:
            return ZoneInfo(nom)
        except Exception:
            pass
    return fuseau_par_defaut()


@contextmanager
def fuseau_du_magasin(magasin_ou_id):
    """Calcule l'heure locale (et le pays) d'un magasin précis : tâches de fond,
    boucles sur plusieurs magasins. Accepte le document du magasin ou son identifiant."""
    magasin = magasin_ou_id
    if not isinstance(magasin_ou_id, dict):
        try:
            from bson import ObjectId
            from extensions import db
            magasin = db.tables.magasin.find_one({"_id": ObjectId(str(magasin_ou_id))}) or {}
        except Exception:
            magasin = {}
    jeton = _magasin_force.set(magasin or {})
    try:
        yield
    finally:
        _magasin_force.reset(jeton)


def maintenant():
    """Heure locale du magasin, sans fuseau (remplace datetime.now())."""
    return datetime.now(timezone.utc).astimezone(fuseau_courant()).replace(tzinfo=None)


def aujourdhui():
    """Date du jour pour le magasin (remplace date.today())."""
    return maintenant().date()


def vers_local(valeur):
    """Horodatage UTC (naïf = UTC, ou avec fuseau) -> heure locale du magasin, sans fuseau."""
    if not isinstance(valeur, datetime):
        return valeur
    if valeur.tzinfo is None:
        valeur = valeur.replace(tzinfo=timezone.utc)
    return valeur.astimezone(fuseau_courant()).replace(tzinfo=None)


def vers_utc(valeur):
    """Heure locale du magasin (naïve) ou heure avec fuseau -> UTC naïf (format enregistré)."""
    if isinstance(valeur, date) and not isinstance(valeur, datetime):
        valeur = datetime(valeur.year, valeur.month, valeur.day)
    if not isinstance(valeur, datetime):
        return valeur
    if valeur.tzinfo is None:
        valeur = valeur.replace(tzinfo=fuseau_courant())
    return valeur.astimezone(timezone.utc).replace(tzinfo=None)


def aware_vers_local(valeur):
    """Heure avec fuseau -> heure locale du magasin sans fuseau ; une heure sans
    fuseau est déjà locale et reste telle quelle (remplace ``x.astimezone()``
    suivi de ``.replace(tzinfo=None)`` sur une valeur reçue du navigateur)."""
    if isinstance(valeur, datetime) and valeur.tzinfo is not None:
        return valeur.astimezone(fuseau_courant()).replace(tzinfo=None)
    return valeur
