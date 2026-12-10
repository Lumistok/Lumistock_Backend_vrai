# routes/staff_billing_routes.py
"""Facturation côté staff Lumistok.

  GET  /staff/billing/plans
  PUT  /staff/billing/plans/<code>          {name, description, price_*_micros|usd, max_caissiers, priority_support, active}
  GET  /staff/billing/subscriptions?status=&q=&page=&limit=
  GET  /staff/billing/overview?months=12      (tableau de bord : revenu récurrent, statuts, forfaits, revenus)
  POST /staff/billing/credit-adjustment     {magasin_id, amount_usd (signé), reason}
  GET  /staff/billing/topups?status=review
  POST /staff/billing/topups/<invoice_id>/resolve   {decision: credit|reject, note}   (recharge en revue)
"""
from flask import Blueprint, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required

from models.user_model import UserModel
from services import billing_plans as plans
from services import billing_recharges as recharges
from services import billing_staff as staff
from services.billing_core import ErreurFacturation
from routes.billing_routes import _corps, _entier, erreur_json
from utils.decorators import role_required

staff_billing_bp = Blueprint("staff_billing", __name__, url_prefix="/staff/billing")


def _staff(fn):
    from functools import wraps

    @wraps(fn)
    @jwt_required()
    @role_required("staff")
    def vue(*args, **kwargs):
        try:
            return fn(*args, acteur=UserModel.get_user_by_id(get_jwt_identity()), **kwargs)
        except ErreurFacturation as e:
            return erreur_json(e)
    return vue


@staff_billing_bp.route("/plans", methods=["GET"])
@_staff
def liste_plans(acteur):
    return jsonify({"plans": [plans.vers_json(p) for p in plans.lister()]}), 200


@staff_billing_bp.route("/plans/<code>", methods=["PUT"])
@_staff
def modifier_plan(code, acteur):
    return jsonify(plans.vers_json(plans.modifier(code, _corps(), acteur))), 200


@staff_billing_bp.route("/subscriptions", methods=["GET"])
@_staff
def abonnements(acteur):
    return jsonify(staff.lister_abonnements(
        request.args.get("status") or None, request.args.get("q") or None,
        _entier("page", 1, 1, 100000), _entier("limit", 50, 1, 200))), 200


@staff_billing_bp.route("/overview", methods=["GET"])
@_staff
def vue_ensemble(acteur):
    """Tableau de bord des abonnements des magasins (staff)."""
    return jsonify(staff.vue_abonnements(_entier("months", 12, 3, 24))), 200


@staff_billing_bp.route("/credit-adjustment", methods=["POST"])
@_staff
def ajustement(acteur):
    donnees = _corps()
    return jsonify(staff.ajuster_credit(donnees.get("magasin_id"), donnees.get("amount_usd"),
                                        donnees.get("reason"), acteur)), 200


@staff_billing_bp.route("/topups", methods=["GET"])
@_staff
def recharges_staff(acteur):
    return jsonify(recharges.lister_staff(request.args.get("status") or None,
                                          _entier("page", 1, 1, 100000), _entier("limit", 50, 1, 200))), 200


@staff_billing_bp.route("/topups/<invoice_id>/resolve", methods=["POST"])
@_staff
def resoudre_recharge(invoice_id, acteur):
    donnees = _corps()
    recharge = recharges.resoudre(invoice_id, donnees.get("decision"), acteur, donnees.get("note") or "")
    return jsonify(recharges.vers_json_staff(recharge)), 200
