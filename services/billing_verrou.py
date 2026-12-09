"""Verrouillage facultatif des magasins sans abonnement valide.

Réglage staff ``enforce_subscription`` (faux par défaut, et faux s'il est absent) :
quand il est vrai, un magasin dont l'abonnement est expiré passe en LECTURE
SEULE : les écritures répondent 402 ``subscription_expired`` ; la facturation,
la connexion, le profil et le support restent accessibles pour pouvoir se
réabonner. Le staff n'est jamais concerné.
"""
import time

from flask import jsonify, request

from extensions import db
from services import billing_abonnement as abonnements
from services.billing_core import abonnement_obligatoire, maintenant

EXEMPTES = ("/billing/", "/auth/", "/staff/", "/platform/", "/users/me", "/support/", "/uploads/", "/apidocs", "/flasgger")
DUREE_CACHE = 15
_cache = {"valeur": False, "jusqua": 0.0}


def vider_cache():
    _cache.update(valeur=False, jusqua=0.0)


def _actif():
    if time.monotonic() >= _cache["jusqua"]:
        _cache.update(valeur=abonnement_obligatoire(), jusqua=time.monotonic() + DUREE_CACHE)
    return _cache["valeur"]


def controler():
    """``before_request`` : réponse 402 ou ``None``. Ne coûte rien tant que le réglage est faux."""
    if request.method in ("GET", "HEAD", "OPTIONS") or request.path.startswith(EXEMPTES):
        return None
    entete = request.headers.get("Authorization", "")
    if not entete.startswith("Bearer ") or not _actif():
        return None
    try:
        from flask_jwt_extended import decode_token

        claims = decode_token(entete[7:])
        if claims.get("role") == "staff":
            return None
        from models.user_model import UserModel

        utilisateur = UserModel.get_user_by_id(claims.get("sub"))
        magasin_id = (utilisateur or {}).get("magasin_id")
        sub = db.tables.subscriptions.find_one({"_id": magasin_id}) if magasin_id else None
        if sub and abonnements.etat(sub, maintenant()) == "expired":
            return jsonify({"code": "subscription_expired",
                            "message": "Abonnement expiré : votre espace est en lecture seule. Renouvelez votre abonnement.",
                            "error": "Abonnement expiré."}), 402
    except Exception:
        return None  # jeton invalide : la route le refusera elle-même
    return None
