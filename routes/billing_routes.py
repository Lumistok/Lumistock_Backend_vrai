# routes/billing_routes.py
"""Abonnements, crédit et paiements CamerPay du magasin (administrateur).

Toutes les routes sont limitées au magasin de l'appelant (jamais un identifiant
de magasin venu du client) et au rôle ``admin``. Erreurs : ``{code, message,
error, ...}`` ; crédit insuffisant : 402 ``insufficient_credit``.

  GET  /billing/overview  /plans  /fx-rate  /credit  /invoices  /invoices/<id>  /invoices/<id>/print
  GET  /billing/upgrade-quote?plan_code=&period=     GET /billing/topups/<invoice_id>
  POST /billing/subscribe  /upgrade  /cancel  /resume  /topups
  PUT  /billing/auto-renew   PUT|GET /billing/profile
  POST /billing/camerpay/webhook   (public, signé par HMAC)
"""
from functools import wraps

from flask import Blueprint, Response, current_app, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required

from database import sans_transaction
from models.user_model import UserModel
from services import billing_abonnement as abonnements
from services import billing_credit as credit
from services import billing_factures as factures
from services import billing_recharges as recharges
from services import fx_service
from services.billing_core import ErreurFacturation, iso
from utils.decorators import role_required
from utils.rate_limit import limite_atteinte

billing_bp = Blueprint("billing", __name__, url_prefix="/billing")


def erreur_json(e):
    return jsonify(e.corps()), e.status


def admin_du_magasin(fn):
    """JWT + rôle admin ; injecte ``utilisateur`` et ``magasin_id`` (celui de l'appelant)."""
    @wraps(fn)
    @jwt_required()
    @role_required("admin")
    def vue(*args, **kwargs):
        utilisateur = UserModel.get_user_by_id(get_jwt_identity())
        if not utilisateur or not utilisateur.get("magasin_id"):
            return jsonify({"code": "forbidden", "message": "Accès refusé.", "error": "Accès refusé."}), 403
        try:
            return fn(*args, utilisateur=utilisateur, magasin_id=str(utilisateur["magasin_id"]), **kwargs)
        except ErreurFacturation as e:
            return erreur_json(e)
    return vue


def _corps():
    donnees = request.get_json(silent=True)
    return donnees if isinstance(donnees, dict) else {}


def _entier(nom, defaut, minimum, maximum):
    try:
        valeur = int(request.args.get(nom, defaut))
    except (TypeError, ValueError):
        return defaut
    return max(minimum, min(maximum, valeur))


def _fx_json(taux):
    return {"usd_to_xaf": taux["usd_to_xaf"], "fetched_at": iso(taux["fetched_at"])} if taux else None


@billing_bp.route("/overview", methods=["GET"])
@admin_du_magasin
def overview(utilisateur, magasin_id):
    """Vue d'ensemble : abonnement, plans, crédit, taux, prochain renouvellement, profil."""
    return jsonify(abonnements.apercu(magasin_id, fx_service.taux_ou_none())), 200


@billing_bp.route("/plans", methods=["GET"])
@admin_du_magasin
def liste_plans(utilisateur, magasin_id):
    sub = abonnements.assurer_abonnement(magasin_id)
    return jsonify({"plans": abonnements.plans_json(sub)}), 200


@billing_bp.route("/fx-rate", methods=["GET"])
@admin_du_magasin
def fx_rate(utilisateur, magasin_id):
    taux = fx_service.taux_ou_none()
    if not taux:
        return jsonify({"code": "fx_unavailable", "message": "Taux de change indisponible.",
                        "error": "Taux de change indisponible."}), 503
    return jsonify(_fx_json(taux)), 200


@billing_bp.route("/subscribe", methods=["POST"])
@admin_du_magasin
def subscribe(utilisateur, magasin_id):
    donnees = _corps()
    sub, facture = abonnements.souscrire(magasin_id, donnees.get("plan_code"), donnees.get("period"),
                                         acteur=utilisateur, taux=fx_service.taux_ou_none())
    return jsonify({"subscription": abonnements.vers_json(sub), "invoice": factures.vers_json(facture)}), 200


@billing_bp.route("/upgrade-quote", methods=["GET"])
@admin_du_magasin
def upgrade_quote(utilisateur, magasin_id):
    return jsonify(abonnements.devis_mise_a_niveau(
        magasin_id, request.args.get("plan_code"), request.args.get("period") or None, fx_service.taux_ou_none())), 200


@billing_bp.route("/upgrade", methods=["POST"])
@admin_du_magasin
def upgrade(utilisateur, magasin_id):
    donnees = _corps()
    sub, facture = abonnements.mettre_a_niveau(magasin_id, donnees.get("plan_code"), donnees.get("period") or None,
                                               acteur=utilisateur, taux=fx_service.taux_ou_none())
    return jsonify({"subscription": abonnements.vers_json(sub), "invoice": factures.vers_json(facture)}), 200


@billing_bp.route("/cancel", methods=["POST"])
@admin_du_magasin
def cancel(utilisateur, magasin_id):
    return jsonify({"subscription": abonnements.vers_json(abonnements.annuler(magasin_id, utilisateur))}), 200


@billing_bp.route("/resume", methods=["POST"])
@admin_du_magasin
def resume(utilisateur, magasin_id):
    return jsonify({"subscription": abonnements.vers_json(abonnements.reprendre(magasin_id, utilisateur))}), 200


@billing_bp.route("/auto-renew", methods=["PUT"])
@admin_du_magasin
def auto_renew(utilisateur, magasin_id):
    sub = abonnements.regler_renouvellement_auto(magasin_id, _corps().get("enabled"), utilisateur)
    return jsonify({"subscription": abonnements.vers_json(sub)}), 200


@billing_bp.route("/credit", methods=["GET"])
@admin_du_magasin
def credit_historique(utilisateur, magasin_id):
    return jsonify(credit.historique(magasin_id, _entier("page", 1, 1, 100000), _entier("limit", 20, 1, 100))), 200


# --------------------------------------------------------------------------- recharges
@billing_bp.route("/topups", methods=["POST"])
@sans_transaction  # l'appel CamerPay ne doit pas tenir une transaction ouverte ; chaque phase est transactionnelle
@admin_du_magasin
def creer_recharge(utilisateur, magasin_id):
    if limite_atteinte(f"billing-topup:{magasin_id}", 10, 600):
        return jsonify({"code": "too_many_requests", "message": "Trop de recharges demandées : patientez quelques minutes.",
                        "error": "Trop de demandes."}), 429
    base = (current_app.config.get("API_PUBLIC_URL") or request.url_root).rstrip("/")
    from utils.email import lien_frontend

    recharge, reutilisee = recharges.creer(
        magasin_id, utilisateur, _corps().get("amount_usd"), f"{base}/billing/camerpay/webhook",
        lien_frontend("dashboard/billing/credit") + "?topup={ref}")
    return jsonify({**recharges.vers_json(recharge), "reused": reutilisee}), 200


@billing_bp.route("/topups/<invoice_id>", methods=["GET"])
@admin_du_magasin
def suivre_recharge(invoice_id, utilisateur, magasin_id):
    recharge = recharges.suivre(magasin_id, invoice_id)
    solde = credit.solde(magasin_id) if recharge.get("status") == "completed" else None
    return jsonify(recharges.vers_json(recharge, solde)), 200


@billing_bp.route("/camerpay/webhook", methods=["POST"])
@sans_transaction
def webhook_camerpay():
    """Notification de paiement CamerPay (JSON ou formulaire), sans JWT : la signature fait foi."""
    donnees = request.get_json(silent=True)
    if not isinstance(donnees, dict):
        donnees = request.form.to_dict()
    code, corps = recharges.traiter_notification(donnees, request.headers.get("X-Camerpay-Signature"))
    return jsonify(corps), code


# --------------------------------------------------------------------------- factures et profil
@billing_bp.route("/invoices", methods=["GET"])
@admin_du_magasin
def liste_factures(utilisateur, magasin_id):
    liste = [factures.vers_json(f) for f in factures.lister(magasin_id)]
    return jsonify({"invoices": liste, "items": liste}), 200


@billing_bp.route("/invoices/<identifiant>", methods=["GET"])
@admin_du_magasin
def une_facture(identifiant, utilisateur, magasin_id):
    return jsonify(factures.vers_json(factures.trouver(magasin_id, identifiant))), 200


@billing_bp.route("/invoices/<identifiant>/print", methods=["GET"])
@admin_du_magasin
def facture_imprimable(identifiant, utilisateur, magasin_id):
    page = factures.page_html(factures.trouver(magasin_id, identifiant))
    reponse = Response(page, mimetype="text/html")
    reponse.headers["Content-Type"] = "text/html; charset=utf-8"
    reponse.headers["Cache-Control"] = "no-store"
    reponse.headers["X-Content-Type-Options"] = "nosniff"
    reponse.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
    return reponse


@billing_bp.route("/profile", methods=["GET"])
@admin_du_magasin
def lire_profil(utilisateur, magasin_id):
    abonnements.assurer_abonnement(magasin_id)
    return jsonify(factures.profil_public(magasin_id)), 200


@billing_bp.route("/profile", methods=["PUT"])
@admin_du_magasin
def modifier_profil(utilisateur, magasin_id):
    return jsonify(factures.modifier_profil(magasin_id, _corps())), 200


