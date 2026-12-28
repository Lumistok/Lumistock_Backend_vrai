"""Compte local de Lumistok Desktop (blueprint ``/local``, enregistré sur l'ordinateur seulement)."""

import hmac

from flask import Blueprint, current_app, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required

from services import compte_local_service as svc

local_bp = Blueprint("local", __name__, url_prefix="/local")


@local_bp.route("/etat", methods=["GET"])
def etat():
    return jsonify(svc.etat()), 200


@local_bp.route("/compte", methods=["GET"])
def compte():
    """Compte de départ à afficher sur la page de connexion."""
    return jsonify(svc.compte_affiche()), 200


@local_bp.route("/email", methods=["PUT"])
@jwt_required()
def email():
    actif = svc.actif()
    if not actif or str(get_jwt_identity()) != actif["admin_id"]:
        return jsonify({"error": "Réservé à l'administrateur de cet ordinateur."}), 403
    corps, statut = svc.changer_email((request.get_json(silent=True) or {}).get("email"))
    return jsonify(corps), statut


def _passerelle():
    """Appel de la passerelle seulement (clé secrète de local.env)."""
    cle = current_app.config["SECRET_KEY"] or ""
    return bool(cle) and hmac.compare_digest(request.headers.get("X-Lumistok-Cle", ""), cle)


@local_bp.route("/mot-de-passe", methods=["PUT"])
def mot_de_passe():
    """Mot de passe que le serveur vient d'accepter : il ouvrira aussi une session hors ligne."""
    if not _passerelle():
        return jsonify({"error": "Interdit."}), 403
    donnees = request.get_json(silent=True) or {}
    corps, statut = svc.enregistrer_mot_de_passe(donnees.get("user_id"), donnees.get("mot_de_passe"))
    return jsonify(corps), statut


@local_bp.route("/relier", methods=["POST"])
def relier():
    if not _passerelle():
        return jsonify({"error": "Interdit."}), 403
    corps, statut = svc.relier((request.get_json(silent=True) or {}).get("magasin_id"))
    return jsonify(corps), statut
