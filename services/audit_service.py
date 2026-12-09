"""Journal d'audit de la plateforme.

Chaque action sensible (magasin, licence, utilisateur, réglages, connexion en
tant qu'un utilisateur, facturation…) laisse une ligne dans ``audit_logs`` :
qui (acteur), quoi (action), sur quoi (cible), dans quel magasin, depuis quelle
adresse et quand. Le journal est en ajout seul : aucune route ne modifie ni ne
supprime une ligne.

Utilisation, depuis une route, un service ou une tâche de fond :

    from services import audit_service as audit
    audit.enregistrer(None, "store.update", "magasin", magasin_id,
                      magasin_id=magasin_id, details={"champs": ["ville"]})

``enregistrer`` ne lève jamais d'erreur : un journal défaillant ne doit pas
empêcher l'action elle-même. Dans une requête d'écriture, la ligne est écrite
dans la même transaction que l'action : si la réponse est une erreur, l'action
et sa ligne d'audit sont annulées ensemble.

Codes d'action (``action``), en anglais et pointés, ``groupe.verbe`` :

    store.create store.update store.licence store.activate store.deactivate
    store.archive store.delete
    user.create user.activate user.deactivate user.delete user.2fa_reset
    staff.create
    settings.update
    impersonation.start impersonation.end
    (facturation) credit.adjustment plan.update subscription.* topup.*
"""
import logging
from datetime import datetime
from decimal import Decimal

from bson import ObjectId
from flask import has_request_context, request

from extensions import db

logger = logging.getLogger(__name__)

LONGUEUR_TEXTE = 500
LONGUEUR_MAX_DETAILS = 20000
# Une clé de détail qui ressemble à un secret n'est jamais écrite dans le journal.
MOTS_SECRETS = ("password", "mot_de_passe", "passwd", "secret", "token", "jeton", "code_secours", "otp")


def _expurger(valeur, profondeur=0):
    """Détails sûrs : JSON simple, textes courts, secrets retirés."""
    if profondeur > 6:
        return None
    if isinstance(valeur, dict):
        propre = {}
        for cle, v in valeur.items():
            cle = str(cle)[:80]
            if any(mot in cle.lower() for mot in MOTS_SECRETS):
                continue
            propre[cle] = _expurger(v, profondeur + 1)
        return propre
    if isinstance(valeur, (list, tuple, set)):
        return [_expurger(v, profondeur + 1) for v in list(valeur)[:100]]
    if isinstance(valeur, ObjectId):
        return str(valeur)
    if isinstance(valeur, datetime):
        return valeur.isoformat()
    if isinstance(valeur, Decimal):
        return str(valeur)
    if isinstance(valeur, bool) or valeur is None or isinstance(valeur, (int, float)):
        return valeur
    if isinstance(valeur, bytes):
        return None
    return str(valeur)[:LONGUEUR_TEXTE]


def _nom_complet(user):
    nom = " ".join(p for p in (str(user.get("first_name") or "").strip(), str(user.get("name") or "").strip()) if p)
    return nom or str(user.get("email") or "")


def _utilisateur_de_la_requete():
    """Le compte connecté (JWT déjà vérifié par la route), ou None."""
    try:
        from flask_jwt_extended import get_jwt, get_jwt_identity
        get_jwt()  # RuntimeError si la route n'a pas vérifié de JWT
        identite = get_jwt_identity()
    except Exception:
        return None
    if isinstance(identite, dict):
        identite = identite.get("user_id") or identite.get("_id")
    return identite


def _resoudre_acteur(acteur):
    """(id, nom, rôle) de l'acteur : document compte, identifiant, ou la requête en cours."""
    if acteur is None:
        acteur = _utilisateur_de_la_requete()
    if acteur is None:
        return None, "Système", "systeme"
    if not isinstance(acteur, dict):
        from models.user_model import UserModel
        user = UserModel.find_by_id(acteur) if UserModel.id_valide(acteur) else None
        if not user:
            return str(acteur)[:24], "Compte inconnu", None
        acteur = user
    return str(acteur["_id"]), _nom_complet(acteur)[:200], acteur.get("role")


def _ip_de_la_requete():
    if not has_request_context():
        return None
    adresse = request.remote_addr
    return adresse[:64] if adresse else None


def _imp_par():
    """Staff à l'origine de la requête quand elle vient d'une connexion « en tant que »."""
    try:
        from flask_jwt_extended import get_jwt
        return get_jwt().get("imp_by")
    except Exception:
        return None


def enregistrer(acteur=None, action=None, cible_type=None, cible_id=None, magasin_id=None, details=None):
    """Ajoute une ligne au journal d'audit. Ne lève jamais d'erreur.

    :param acteur: document du compte, son identifiant, ou None : le compte de
        la requête en cours (JWT vérifié), sinon « Système » (tâche de fond,
        inscription publique…).
    :param action: code pointé, par exemple ``store.update``.
    :param cible_type: nature de la cible (``magasin``, ``utilisateur``, ``plan``…).
    :param cible_id: identifiant de la cible.
    :param magasin_id: magasin concerné, pour filtrer le journal par magasin.
    :param details: dictionnaire libre (avant/après, champs modifiés…) ; les
        clés qui ressemblent à des secrets sont retirées.
    :return: l'identifiant de la ligne, ou None si rien n'a pu être écrit.
    """
    try:
        if not action:
            return None
        acteur_id, acteur_nom, acteur_role = _resoudre_acteur(acteur)
        contenu = _expurger(details) if details else {}
        imp = _imp_par()
        if imp:
            contenu = {**(contenu or {}), "impersonation_par": str(imp)}
        if len(str(contenu)) > LONGUEUR_MAX_DETAILS:
            contenu = {"tronque": True}
        document = {
            "acteur_id": acteur_id,
            "acteur_nom": acteur_nom,
            "acteur_role": acteur_role,
            "action": str(action)[:100],
            "cible_type": str(cible_type)[:50] if cible_type else None,
            "cible_id": str(cible_id)[:100] if cible_id not in (None, "") else None,
            "magasin_id": str(magasin_id) if magasin_id not in (None, "") else None,
            "details": contenu or None,
            "ip": _ip_de_la_requete(),
            "created_at": datetime.utcnow(),
        }
        resultat = db.tables.audit_logs.insert_one(document)
        return str(resultat.inserted_id)
    except Exception:
        logger.exception("Journal d'audit : ligne non écrite (action %s)", action)
        return None
