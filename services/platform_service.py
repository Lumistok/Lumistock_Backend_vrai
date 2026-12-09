"""Réglages de la plateforme : maintenance, annonce, licence par défaut.

Un seul document (table ``platform_settings``). Il est lu à chaque requête par
le contrôle de maintenance : la valeur est donc gardée quelques secondes en
mémoire (par processus) et vidée dès qu'un réglage est enregistré. Les autres
processus la relisent au plus tard après ``DUREE_CACHE`` secondes.

Forme du document, telle que l'API la renvoie :

    {
      "maintenance": {"active": bool, "message": str},
      "licence_defaut": {"max_managers": int, "max_livreurs": int, "max_caissiers": int},
      "annonce": {"active": bool, "niveau": "info" | "warning", "texte": str},
      "enforce_subscription": bool,
      "updated_at": str | None, "updated_by": str | None
    }
"""
import logging
import re
import time
from copy import deepcopy
from datetime import datetime

from bson import ObjectId
from flask import current_app, jsonify, request
from flask_jwt_extended import decode_token
from sqlalchemy import select

from database.codec import from_row
from database.schema import tables
from extensions import db

logger = logging.getLogger(__name__)

# Identifiant fixe du document unique (24 caractères hexadécimaux : « platform » + 00000000).
ID_REGLAGES = ObjectId("706c6174666f726d00000000")
DUREE_CACHE = 5.0

MESSAGE_MAINTENANCE_DEFAUT = "Lumistok est en maintenance. Nous revenons très bientôt."
LONGUEUR_MESSAGE = 500
LONGUEUR_ANNONCE = 500
NIVEAUX_ANNONCE = ("info", "warning")

# (minimum, maximum) de chaque limite de licence : les valeurs hors bornes sont ramenées dans la plage.
BORNES_LICENCE = {"max_managers": (1, 1000), "max_livreurs": (1, 1000), "max_caissiers": (0, 1000)}

DEFAUTS = {
    "maintenance": {"active": False, "message": ""},
    "licence_defaut": {"max_managers": 2, "max_livreurs": 2, "max_caissiers": 2},
    "annonce": {"active": False, "niveau": "info", "texte": ""},
    "enforce_subscription": False,
}


class ReglagesInvalides(ValueError):
    """Un ou plusieurs champs sont refusés ; ``erreurs`` = {champ: [messages]}."""

    def __init__(self, erreurs):
        super().__init__("Réglages invalides.")
        self.erreurs = erreurs


# ---------------------------------------------------------------------------
# Lecture (avec cache)
# ---------------------------------------------------------------------------
def _avec_defauts(document):
    """Document complet : les champs absents ou mal formés reprennent leur valeur par défaut."""
    reglages = deepcopy(DEFAUTS)
    document = document or {}
    for groupe in ("maintenance", "annonce", "licence_defaut"):
        valeur = document.get(groupe)
        if isinstance(valeur, dict):
            for cle in reglages[groupe]:
                if cle in valeur and isinstance(valeur[cle], type(reglages[groupe][cle])):
                    reglages[groupe][cle] = valeur[cle]
    if isinstance(document.get("enforce_subscription"), bool):
        reglages["enforce_subscription"] = document["enforce_subscription"]
    if reglages["annonce"]["niveau"] not in NIVEAUX_ANNONCE:
        reglages["annonce"]["niveau"] = "info"
    reglages["updated_at"] = document.get("updated_at")
    reglages["updated_by"] = document.get("updated_by_id")
    return reglages


def _lire_en_base():
    """Document des réglages, sans verrou (jamais de SELECT ... FOR UPDATE : lu à chaque requête)."""
    table = tables["platform_settings"]
    with db.connection() as connexion:
        ligne = connexion.execute(select(table).where(table.c._id == str(ID_REGLAGES))).mappings().first()
    return from_row(table, ligne) if ligne else None


def _cache():
    return current_app.extensions.setdefault("lumistok_platform_cache", {})


def obtenir(forcer=False):
    """Réglages courants (dictionnaire complet, copie libre de modification).

    Si la base est illisible, les valeurs par défaut sont renvoyées : un réglage
    ne doit jamais rendre l'application inaccessible.
    """
    cache = _cache()
    maintenant = time.monotonic()
    if not forcer and cache.get("expire", 0) > maintenant:
        return deepcopy(cache["valeur"])
    try:
        valeur = _avec_defauts(_lire_en_base())
    except Exception:
        logger.exception("Réglages de la plateforme illisibles : valeurs par défaut")
        valeur = _avec_defauts(None)
    cache["valeur"] = valeur
    cache["expire"] = maintenant + DUREE_CACHE
    return deepcopy(valeur)


def invalider_cache():
    _cache().clear()


def licence_defaut():
    """Limites de licence des nouveaux magasins : {max_managers, max_livreurs, max_caissiers}."""
    return obtenir()["licence_defaut"]


def abonnement_obligatoire():
    """True si un abonnement expiré verrouille le magasin (réglage ``enforce_subscription``)."""
    return bool(obtenir()["enforce_subscription"])


def maintenance_active():
    """(active, message) : le message par défaut est rempli si le staff n'en a pas écrit."""
    m = obtenir()["maintenance"]
    return bool(m["active"]), (m["message"] or MESSAGE_MAINTENANCE_DEFAUT)


def etat_public():
    """Ce que voit n'importe quel visiteur (``GET /platform/status``) : aucun secret."""
    r = obtenir()
    return {
        "maintenance": {"active": r["maintenance"]["active"],
                        "message": r["maintenance"]["message"] or MESSAGE_MAINTENANCE_DEFAUT},
        "annonce": dict(r["annonce"]),
    }


def reponse_maintenance():
    """Réponse 503 envoyée aux comptes non staff pendant la maintenance."""
    _, message = maintenance_active()
    return jsonify({"code": "maintenance", "message": message, "error": message}), 503


def refuser_si_maintenance(user):
    """Réponse 503 si la maintenance est active et que ``user`` n'est pas du staff, sinon None.

    Appelée par la connexion une fois les identifiants vérifiés : un compte
    non staff n'obtient pas de session, le staff se connecte toujours."""
    active, _ = maintenance_active()
    if active and (user or {}).get("role") != "staff":
        return reponse_maintenance()
    return None


# ---------------------------------------------------------------------------
# Contrôle de maintenance (before_request)
# ---------------------------------------------------------------------------
# Restent ouverts pendant la maintenance : la connexion (le staff doit pouvoir
# se connecter ; un compte non staff est refusé après vérification de son mot
# de passe), l'état public de la plateforme et le webhook de paiement.
CHEMINS_OUVERTS = ("/", "/auth/login", "/auth/login/2fa", "/platform/status", "/billing/camerpay/webhook")
PREFIXES_OUVERTS = ("/uploads/", "/apidocs", "/apispec", "/flasgger_static")


def garde_maintenance():
    """before_request : 503 ``{code:"maintenance"}`` pour tout appel non staff pendant la maintenance.

    Le staff (et une session « Se connecter en tant que », ouverte par le staff)
    passe toujours. Un jeton expiré du staff passe aussi, pour que la route
    réponde 401 et que l'application le rafraîchisse."""
    if request.method == "OPTIONS":
        return None
    active, _ = maintenance_active()
    if not active:
        return None
    chemin = request.path.rstrip("/") or "/"
    if chemin in CHEMINS_OUVERTS or chemin.startswith(PREFIXES_OUVERTS):
        return None
    entete = request.headers.get("Authorization", "")
    if entete.startswith("Bearer "):
        try:
            claims = decode_token(entete[7:], allow_expired=True)
        except Exception:
            claims = {}
        if claims.get("role") == "staff" or claims.get("imp_by"):
            return None
    return reponse_maintenance()


# ---------------------------------------------------------------------------
# Validation et écriture
# ---------------------------------------------------------------------------
_CARACTERES_DE_CONTROLE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _texte(valeur, maximum, champ, erreurs, obligatoire=False):
    if valeur is None:
        valeur = ""
    if not isinstance(valeur, str):
        erreurs.setdefault(champ, []).append("Doit être un texte.")
        return None
    valeur = _CARACTERES_DE_CONTROLE.sub("", valeur).strip()
    if len(valeur) > maximum:
        erreurs.setdefault(champ, []).append(f"Au plus {maximum} caractères.")
        return None
    if obligatoire and not valeur:
        erreurs.setdefault(champ, []).append("Ce champ est requis.")
        return None
    return valeur


def _booleen(valeur, champ, erreurs):
    if not isinstance(valeur, bool):
        erreurs.setdefault(champ, []).append("Doit être vrai ou faux.")
        return None
    return valeur


def _entier_borne(valeur, minimum, maximum, champ, erreurs):
    """Entier ramené dans [minimum, maximum] ; refuse les valeurs qui ne sont pas des nombres entiers."""
    if isinstance(valeur, bool):
        erreurs.setdefault(champ, []).append("Doit être un nombre entier.")
        return None
    if isinstance(valeur, str) and re.fullmatch(r"\s*-?\d+\s*", valeur):
        valeur = int(valeur)
    elif isinstance(valeur, float) and valeur == int(valeur):
        valeur = int(valeur)
    if not isinstance(valeur, int):
        erreurs.setdefault(champ, []).append("Doit être un nombre entier.")
        return None
    return max(minimum, min(maximum, valeur))


def _groupe(corps, nom, erreurs):
    valeur = corps.get(nom)
    if not isinstance(valeur, dict):
        erreurs.setdefault(nom, []).append("Doit être un objet.")
        return None
    return valeur


def valider(corps, actuel):
    """Fusionne ``corps`` (partiel ou complet) dans ``actuel`` et valide le résultat.

    :return: les réglages à enregistrer (sans updated_*).
    :raises ReglagesInvalides: avec les erreurs par champ.
    """
    erreurs = {}
    if not isinstance(corps, dict) or not corps:
        raise ReglagesInvalides({"body": ["Aucun réglage à enregistrer."]})
    inconnus = sorted(set(corps) - set(DEFAUTS))
    for cle in inconnus:
        erreurs[cle] = ["Réglage inconnu."]
    nouveau = {
        "maintenance": dict(actuel["maintenance"]),
        "licence_defaut": dict(actuel["licence_defaut"]),
        "annonce": dict(actuel["annonce"]),
        "enforce_subscription": actuel["enforce_subscription"],
    }

    if "maintenance" in corps:
        m = _groupe(corps, "maintenance", erreurs)
        if m is not None:
            for cle in sorted(set(m) - {"active", "message"}):
                erreurs[f"maintenance.{cle}"] = ["Réglage inconnu."]
            if "active" in m:
                v = _booleen(m["active"], "maintenance.active", erreurs)
                if v is not None:
                    nouveau["maintenance"]["active"] = v
            if "message" in m:
                v = _texte(m["message"], LONGUEUR_MESSAGE, "maintenance.message", erreurs)
                if v is not None:
                    nouveau["maintenance"]["message"] = v

    if "annonce" in corps:
        a = _groupe(corps, "annonce", erreurs)
        if a is not None:
            for cle in sorted(set(a) - {"active", "niveau", "texte"}):
                erreurs[f"annonce.{cle}"] = ["Réglage inconnu."]
            if "active" in a:
                v = _booleen(a["active"], "annonce.active", erreurs)
                if v is not None:
                    nouveau["annonce"]["active"] = v
            if "niveau" in a:
                if a["niveau"] in NIVEAUX_ANNONCE:
                    nouveau["annonce"]["niveau"] = a["niveau"]
                else:
                    erreurs["annonce.niveau"] = ["Choisissez « info » ou « warning »."]
            if "texte" in a:
                v = _texte(a["texte"], LONGUEUR_ANNONCE, "annonce.texte", erreurs)
                if v is not None:
                    nouveau["annonce"]["texte"] = v
            if nouveau["annonce"]["active"] and not nouveau["annonce"]["texte"] and "annonce.texte" not in erreurs:
                erreurs["annonce.texte"] = ["Écrivez le texte de l'annonce pour l'afficher."]

    if "licence_defaut" in corps:
        lic = _groupe(corps, "licence_defaut", erreurs)
        if lic is not None:
            for cle in sorted(set(lic) - set(BORNES_LICENCE)):
                erreurs[f"licence_defaut.{cle}"] = ["Réglage inconnu."]
            for cle, (minimum, maximum) in BORNES_LICENCE.items():
                if cle in lic:
                    v = _entier_borne(lic[cle], minimum, maximum, f"licence_defaut.{cle}", erreurs)
                    if v is not None:
                        nouveau["licence_defaut"][cle] = v

    if "enforce_subscription" in corps:
        v = _booleen(corps["enforce_subscription"], "enforce_subscription", erreurs)
        if v is not None:
            nouveau["enforce_subscription"] = v

    if erreurs:
        raise ReglagesInvalides(erreurs)
    return nouveau


def _differences(avant, apres):
    """{chemin: {"avant": ..., "apres": ...}} pour chaque réglage modifié."""
    diff = {}
    for cle, valeur in apres.items():
        if isinstance(valeur, dict):
            for sous, v in valeur.items():
                if avant[cle].get(sous) != v:
                    diff[f"{cle}.{sous}"] = {"avant": avant[cle].get(sous), "apres": v}
        elif avant.get(cle) != valeur:
            diff[cle] = {"avant": avant.get(cle), "apres": valeur}
    return diff


def enregistrer(corps, acteur):
    """Valide et enregistre les réglages, trace l'audit, vide le cache.

    :return: (réglages après modification, différences)
    :raises ReglagesInvalides: champs refusés (rien n'est enregistré).
    """
    from services import audit_service as audit

    avant = obtenir(forcer=True)
    apres = valider(corps, avant)
    diff = _differences(avant, apres)
    if not diff:
        return avant, diff

    maintenant = datetime.utcnow()
    document = {**apres, "updated_at": maintenant, "updated_by_id": str(acteur["_id"])}
    # Écriture directe (ligne unique, créée au premier enregistrement).
    existant = db.tables.platform_settings.find_one({"_id": ID_REGLAGES})
    if existant:
        db.tables.platform_settings.update_one({"_id": ID_REGLAGES}, {"$set": document})
    else:
        db.tables.platform_settings.insert_one({"_id": ID_REGLAGES, "created_at": maintenant, **document})
    invalider_cache()
    audit.enregistrer(acteur, "settings.update", "reglages", str(ID_REGLAGES), details={"modifications": diff})
    return obtenir(forcer=True), diff
