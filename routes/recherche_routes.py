"""Recherche globale (barre « Rechercher… » de l'en-tête)."""
from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required

from models.user_model import UserModel
from services.recherche_service import RechercheInvalide, rechercher
from utils.decorators import role_required

recherche_bp = Blueprint("recherche", __name__, url_prefix="/recherche")


@recherche_bp.route("", methods=["GET"])
@jwt_required()
@role_required("admin", "manager", "livreur", "caissier")
def recherche_globale():
    """
    Recherche globale : articles, clients, ventes et fournisseurs
    ---
    tags:
      - Recherche
    parameters:
      - in: query
        name: q
        required: true
        type: string
        description: Texte recherché (2 caractères minimum) — nom, téléphone, code-barre, n° de vente (#…, FAC-…)
    responses:
      200:
        description: Résultats par groupe (5 au plus chacun) et nombre total trouvé par groupe
      400:
        description: Recherche trop courte
    """
    user = UserModel.find_by_id(get_jwt_identity())
    if not user:
        return jsonify({"error": "Utilisateur introuvable."}), 401
    try:
        return jsonify(rechercher(user, request.args.get("q", ""))), 200
    except RechercheInvalide as e:
        return jsonify({"error": str(e)}), 400
