"""« Se connecter en tant que » : le staff ouvre une session au nom d'un utilisateur.

Principes de sécurité :
- réservé au staff ; la cible est un compte actif d'un magasin existant et actif,
  jamais un autre staff ;
- le jeton est un access token de 30 minutes, sans refresh token, qui porte la
  claim ``imp_by`` (identifiant du staff) et ``imp_tv`` (version de sécurité du
  staff au moment de l'ouverture). Il cesse de fonctionner dès que le staff est
  désactivé ou que ses sessions sont fermées, ou que le compte visé est
  désactivé, change de mot de passe ou perd son magasin (vérification de
  ``check_if_token_revoked`` dans app.py) ;
- une garde CENTRALE (``garde_requete``, un before_request) refuse les
  opérations qui engagent la personne visée au-delà de la consultation et du
  travail courant : facturation, mot de passe, email, double authentification,
  suppression de compte, gestion des sessions. Le paiement d'une vente en caisse
  n'est PAS bloqué : le staff doit pouvoir refaire ce que voit l'utilisateur ;
- le début et la fin sont inscrits au journal d'audit.
"""
import re
from datetime import timedelta
from functools import wraps

from flask import jsonify, request
from flask_jwt_extended import create_access_token, decode_token, get_jwt, verify_jwt_in_request

from models.magasin_model import MagasinModel
from models.revoked_token_model import RevokedTokenModel
from models.user_model import UserModel
from services import audit_service as audit

DUREE_IMPERSONATION = timedelta(minutes=30)
ROLES_CIBLES = {"admin", "manager", "livreur", "gerant", "caissier"}
CODE_LECTURE_SEULE = "impersonation_read_only"
MESSAGE_LECTURE_SEULE = ("Action indisponible dans une session « Se connecter en tant que » : "
                         "elle engage le titulaire du compte. Quittez cette session pour la faire avec votre compte.")

METHODES_LECTURE = ("GET", "HEAD", "OPTIONS")


class ImpersonationRefusee(Exception):
    def __init__(self, statut, code, message):
        super().__init__(message)
        self.statut, self.code, self.message = statut, code, message


# ---------------------------------------------------------------------------
# Ouverture et fin de session
# ---------------------------------------------------------------------------
def _claims(user):
    from services.auth_services import _claims as claims_de_connexion
    return claims_de_connexion(user)


def demarrer(staff, user_id):
    """Ouvre la session au nom de ``user_id``.

    :param staff: document du compte staff connecté
    :return: dictionnaire de la réponse (même forme que la connexion, sans refresh token)
    :raises ImpersonationRefusee: cible introuvable, staff, inactive ou sans magasin actif
    """
    if not UserModel.id_valide(user_id):
        raise ImpersonationRefusee(404, "user_not_found", "Utilisateur introuvable.")
    cible = UserModel.find_by_id(user_id)
    if not cible:
        raise ImpersonationRefusee(404, "user_not_found", "Utilisateur introuvable.")
    if cible.get("role") == "staff" or cible.get("role") not in ROLES_CIBLES:
        raise ImpersonationRefusee(403, "impersonation_forbidden",
                                   "Vous ne pouvez pas vous connecter en tant qu'un membre du staff.")
    if not cible.get("is_active", False):
        raise ImpersonationRefusee(409, "user_inactive", "Ce compte est désactivé.")
    magasin = MagasinModel.get_magasin_by_id(str(cible["magasin_id"])) if cible.get("magasin_id") \
        and UserModel.id_valide(str(cible["magasin_id"])) else None
    if not magasin:
        raise ImpersonationRefusee(409, "store_not_found", "Le magasin de ce compte est introuvable.")
    if not magasin.get("is_active", False):
        raise ImpersonationRefusee(409, "store_inactive", "Le magasin de ce compte est désactivé.")

    identite = str(cible["_id"])
    claims = {**_claims(cible), "imp_by": str(staff["_id"]),
              "imp_tv": int(staff.get("token_version", 0) or 0)}
    jeton = create_access_token(identity=identite, additional_claims=claims, expires_delta=DUREE_IMPERSONATION)

    audit.enregistrer(staff, "impersonation.start", "utilisateur", identite, magasin_id=str(magasin["_id"]), details={
        "email": cible.get("email"), "role": cible.get("role"), "magasin": magasin.get("denomination"),
        "duree_minutes": int(DUREE_IMPERSONATION.total_seconds() // 60),
    })
    logo = magasin.get("logo")
    return {
        "access_token": jeton,
        "expires_in": int(DUREE_IMPERSONATION.total_seconds()),
        "impersonation": True,
        "imp_by": str(staff["_id"]),
        "role": cible["role"],
        "email": cible["email"],
        "id": identite,
        "name": cible.get("name"),
        "nom": cible.get("name"),
        "nom": cible.get("name"),
        "first_name": cible.get("first_name"),
        "magasin_id": str(magasin["_id"]),
        "denomination_magasin": magasin.get("denomination"),
        "logo_magasin": f"{request.host_url}uploads/images/{logo}" if logo else None,
    }


def terminer():
    """Ferme la session « en tant que » de la requête et rend un access token du staff.

    :raises ImpersonationRefusee: la requête ne vient pas d'une session « en tant que »
    """
    payload = get_jwt()
    imp_par = payload.get("imp_by")
    if not imp_par:
        raise ImpersonationRefusee(400, "not_impersonating", "Aucune session « Se connecter en tant que » en cours.")
    staff = UserModel.find_by_id(imp_par) if UserModel.id_valide(imp_par) else None
    if not staff or staff.get("role") != "staff" or not staff.get("is_active", False):
        raise ImpersonationRefusee(401, "staff_unavailable", "Le compte staff n'est plus actif : reconnectez-vous.")

    cible = UserModel.find_by_id(payload.get("sub")) if UserModel.id_valide(str(payload.get("sub"))) else {}
    audit.enregistrer(staff, "impersonation.end", "utilisateur", payload.get("sub"),
                      magasin_id=(cible or {}).get("magasin_id"),
                      details={"email": (cible or {}).get("email")})
    # Le jeton « en tant que » ne sert plus.
    RevokedTokenModel.revoquer(payload)
    jeton = create_access_token(identity=str(staff["_id"]), additional_claims=_claims(staff))
    return {"access_token": jeton, "role": "staff", "email": staff["email"], "id": str(staff["_id"]),
            "message": "Session « Se connecter en tant que » terminée."}


# ---------------------------------------------------------------------------
# Garde centrale : ce qu'une session « en tant que » ne peut pas faire
# ---------------------------------------------------------------------------
def _chemin():
    return request.path.rstrip("/") or "/"


# (nom de la règle, méthodes concernées ou None = toutes les écritures, expression du chemin)
REGLES_CHEMIN = [
    # Facturation : toute écriture (abonnement, upgrade, annulation, recharge, auto-renouvellement, profil).
    ("facturation", None, re.compile(r"^/billing(/.*)?$")),
    # Mot de passe.
    ("mot_de_passe", ("POST",), re.compile(r"^/auth/(change_password|forgot_password|reset_password/[^/]+)$")),
    ("mot_de_passe", ("POST",), re.compile(r"^/users/(reset-password/[^/]+|[^/]+/invitation)$")),
    # Double authentification.
    ("double_authentification", ("POST", "PUT", "PATCH", "DELETE"), re.compile(r"^/auth/2fa(/.*)?$")),
    ("double_authentification", ("DELETE",), re.compile(r"^/users/[^/]+/deux-facteurs$")),
    # Sessions et jetons des autres appareils.
    ("sessions", ("POST",), re.compile(r"^/auth/logout_all$")),
    # Suppression d'un compte.
    ("suppression_compte", ("DELETE",), re.compile(r"^/users/[^/]+$")),
    # Comptes du staff et activation par email : réservés au staff, jamais depuis une session « en tant que ».
    ("comptes_staff", ("POST", "PUT", "PATCH", "DELETE"), re.compile(r"^/users/(create_staff|create_admin|activate-user/[^/]+)$")),
    ("comptes_staff", None, re.compile(r"^/staff(/.*)?$")),
]
_CHEMIN_UTILISATEUR = re.compile(r"^/users/[^/]+$")


def regle_bloquante(methode, chemin, corps):
    """Nom de la règle qui interdit cette requête, ou None. ``corps`` : JSON de la requête (dict ou None)."""
    methode = methode.upper()
    for nom, methodes, motif in REGLES_CHEMIN:
        concerne = methode in methodes if methodes else methode not in METHODES_LECTURE
        if concerne and motif.match(chemin):
            return nom
    # Changer l'email de connexion d'un compte (PUT /users/<id> avec « email »).
    if methode in ("PUT", "PATCH") and _CHEMIN_UTILISATEUR.match(chemin) and isinstance(corps, dict) \
            and "email" in corps:
        return "email"
    return None


def reponse_lecture_seule():
    return jsonify({"code": CODE_LECTURE_SEULE, "message": MESSAGE_LECTURE_SEULE,
                    "error": MESSAGE_LECTURE_SEULE}), 403


def garde_requete():
    """before_request : refuse les opérations interdites à une session « en tant que ».

    Lit la claim ``imp_by`` du jeton sans toucher à la base ; un jeton invalide
    ou expiré est laissé à la route, qui répondra 401."""
    entete = request.headers.get("Authorization", "")
    if request.method == "OPTIONS" or not entete.startswith("Bearer "):
        return None
    try:
        claims = decode_token(entete[7:])
    except Exception:
        return None
    if not claims.get("imp_by"):
        return None
    corps = request.get_json(silent=True) if request.method in ("PUT", "PATCH") else None
    if regle_bloquante(request.method, _chemin(), corps):
        return reponse_lecture_seule()
    return None


def interdit_en_impersonation(fn):
    """Décorateur de sécurité supplémentaire pour une route sensible.

    À placer sous ``@jwt_required()``. Il double la garde centrale : si une route
    sensible était renommée ou déplacée, une session « en tant que » reste refusée."""
    @wraps(fn)
    def enveloppe(*args, **kwargs):
        try:
            claims = get_jwt()
        except RuntimeError:
            verify_jwt_in_request(optional=True)
            claims = get_jwt()
        if claims.get("imp_by"):
            return reponse_lecture_seule()
        return fn(*args, **kwargs)
    return enveloppe
