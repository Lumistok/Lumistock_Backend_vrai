"""Journal d'audit de la plateforme (staff uniquement, lecture seule).

Aucune route ne modifie ni ne supprime une ligne du journal : seules les
actions de l'application y écrivent (services/audit_service.py)."""
from datetime import datetime

from flask import Blueprint, Response, jsonify, request
from flask_jwt_extended import jwt_required

from services import audit_service
from utils.decorators import staff_required

audit_bp = Blueprint("audit_bp", __name__)


def _filtres():
    a = request.args
    return {"q": a.get("q"), "action": a.get("action"), "magasin_id": a.get("magasin_id"),
            "acteur_id": a.get("acteur_id"), "depuis": a.get("from"), "jusqua": a.get("to")}


def _erreur(e):
    return jsonify({"error": str(e), "message": str(e)}), 400


@audit_bp.route("/staff/audit", methods=["GET"])
@jwt_required()
@staff_required
def lister_audit():
    """
    Journal d'audit (le plus récent d'abord)
    ---
    tags:
      - Staff
    parameters:
      - {in: query, name: q, type: string, description: "Recherche libre (acteur, action, cible, adresse IP, détails)"}
      - {in: query, name: action, type: string, description: "Code exact (store.update), groupe (store) ou liste séparée par des virgules"}
      - {in: query, name: magasin_id, type: string}
      - {in: query, name: acteur_id, type: string}
      - {in: query, name: from, type: string, description: "AAAA-MM-JJ ou date-heure ISO (UTC)"}
      - {in: query, name: to, type: string, description: "AAAA-MM-JJ (jour inclus) ou date-heure ISO (UTC)"}
      - {in: query, name: page, type: integer, default: 1}
      - {in: query, name: limit, type: integer, default: 50, description: "200 au maximum"}
    responses:
      200:
        description: "{items, total, page, limit, pages}"
      403:
        description: Réservé au staff
    """
    try:
        return jsonify(audit_service.lister(
            page=request.args.get("page", 1),
            limite=request.args.get("limit", audit_service.LIMITE_PAR_DEFAUT), **_filtres())), 200
    except audit_service.FiltreInvalide as e:
        return _erreur(e)


@audit_bp.route("/staff/audit/resume", methods=["GET"])
@jwt_required()
@staff_required
def resume_audit():
    """
    Résumé du journal pour le tableau de bord du staff (sécurité et activité)
    ---
    tags:
      - Staff
    parameters:
      - {in: query, name: heures, type: integer, default: 24, description: "Fenêtre analysée, 720 au maximum"}
    responses:
      200:
        description: "{connexions, comptes_connectes, echecs, blocages, verrouillages, mots_de_passe, administration, adresses_suspectes, recents}"
      403:
        description: Réservé au staff
    """
    try:
        return jsonify(audit_service.resume(heures=request.args.get("heures", 24))), 200
    except (TypeError, ValueError):
        return _erreur("Le paramètre « heures » doit être un nombre entier.")


@audit_bp.route("/staff/audit/export", methods=["GET"])
@jwt_required()
@staff_required
def exporter_audit():
    """
    Export CSV du journal d'audit (mêmes filtres que la liste, sans pagination)
    ---
    tags:
      - Staff
    responses:
      200:
        description: Fichier CSV (UTF-8)
      403:
        description: Réservé au staff
    """
    try:
        contenu = audit_service.exporter_csv(**_filtres())
    except audit_service.FiltreInvalide as e:
        return _erreur(e)
    nom = f"journal-audit-{datetime.utcnow():%Y%m%d-%H%M%S}.csv"
    # BOM : Excel reconnaît l'UTF-8 (accents des noms).
    reponse = Response("﻿" + contenu, mimetype="text/csv")
    reponse.headers["Content-Type"] = "text/csv; charset=utf-8"
    reponse.headers["Content-Disposition"] = f'attachment; filename="{nom}"'
    return reponse
