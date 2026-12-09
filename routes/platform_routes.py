"""Réglages de la plateforme, état public et « Se connecter en tant que »."""
from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required

from models.user_model import UserModel
from services import impersonation_service, platform_service
from utils.decorators import staff_required

platform_bp = Blueprint("platform_bp", __name__)


def _staff_connecte():
    return UserModel.find_by_id(get_jwt_identity())


def _reglages_api(reglages):
    """Réglages tels que le staff les voit (dates en ISO 8601 UTC)."""
    sortie = dict(reglages)
    if hasattr(sortie.get("updated_at"), "isoformat"):
        sortie["updated_at"] = sortie["updated_at"].isoformat(timespec="seconds") + "Z"
    return sortie


@platform_bp.route("/platform/status", methods=["GET"])
def statut_plateforme():
    """
    État public de la plateforme : maintenance et annonce (aucun secret)
    ---
    tags:
      - Plateforme
    responses:
      200:
        description: "{maintenance: {active, message}, annonce: {active, niveau, texte}}"
    """
    return jsonify(platform_service.etat_public()), 200


@platform_bp.route("/staff/settings", methods=["GET"])
@jwt_required()
@staff_required
def lire_reglages():
    """
    Réglages de la plateforme
    ---
    tags:
      - Staff
    responses:
      200:
        description: "{maintenance, licence_defaut, annonce, enforce_subscription, updated_at, updated_by}"
      403:
        description: Réservé au staff
    """
    return jsonify(_reglages_api(platform_service.obtenir(forcer=True))), 200


@platform_bp.route("/staff/settings", methods=["PUT"])
@jwt_required()
@staff_required
def modifier_reglages():
    """
    Modifier les réglages de la plateforme (corps partiel ou complet, audité avec avant/après)
    ---
    tags:
      - Staff
    responses:
      200:
        description: Réglages après modification
      400:
        description: Champ invalide ({message, errors})
      403:
        description: Réservé au staff
    """
    corps = request.get_json(silent=True)
    try:
        reglages, _ = platform_service.enregistrer(corps, _staff_connecte())
    except platform_service.ReglagesInvalides as e:
        return jsonify({"message": "Réglages invalides.", "error": "Réglages invalides.", "errors": e.erreurs}), 400
    return jsonify(_reglages_api(reglages)), 200


@platform_bp.route("/staff/impersonate/<string:user_id>", methods=["POST"])
@jwt_required()
@staff_required
def se_connecter_en_tant_que(user_id):
    """
    Se connecter en tant qu'un utilisateur (jeton de 30 minutes, sans refresh token)
    ---
    tags:
      - Staff
    responses:
      200:
        description: "{access_token, expires_in, impersonation, imp_by, role, email, id, magasin_id, denomination_magasin, ...}"
      403:
        description: Cible staff, ou appelant non staff
      404:
        description: Utilisateur introuvable
      409:
        description: Compte ou magasin désactivé
    """
    try:
        return jsonify(impersonation_service.demarrer(_staff_connecte(), user_id)), 200
    except impersonation_service.ImpersonationRefusee as e:
        return jsonify({"code": e.code, "message": e.message, "error": e.message}), e.statut


@platform_bp.route("/auth/impersonation/stop", methods=["POST"])
@jwt_required()
def quitter_en_tant_que():
    """
    Quitter une session « Se connecter en tant que » : rend un access token du staff
    ---
    tags:
      - Authentification
    responses:
      200:
        description: "{access_token, role, email, id, message}"
      400:
        description: La session n'est pas une session « en tant que »
    """
    try:
        return jsonify(impersonation_service.terminer()), 200
    except impersonation_service.ImpersonationRefusee as e:
        return jsonify({"code": e.code, "message": e.message, "error": e.message}), e.statut
