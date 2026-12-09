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
import csv
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from bson import ObjectId
from flask import has_request_context, request
from sqlalchemy import String, and_, cast, func, or_, select

from database.codec import from_row
from database.schema import tables
from extensions import db

logger = logging.getLogger(__name__)

LONGUEUR_TEXTE = 500
LONGUEUR_MAX_DETAILS = 20000
# Une clé de détail qui ressemble à un secret n'est jamais écrite dans le journal.
MOTS_SECRETS = ("password", "mot_de_passe", "passwd", "secret", "token", "jeton", "code_secours")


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


def _claims_de_la_requete():
    """Claims du JWT de la requête en cours, déjà vérifié par la route ; {} sinon.

    Sans en-tête « Bearer » (inscription publique, tâche de fond), il n'y a pas
    d'acteur, même si un contexte d'application garde la trace d'une requête précédente."""
    if not has_request_context() or not request.headers.get("Authorization", "").startswith("Bearer "):
        return {}
    try:
        from flask_jwt_extended import get_jwt
        return get_jwt()  # RuntimeError si la route n'a pas vérifié de JWT
    except Exception:
        return {}


def _utilisateur_de_la_requete():
    """Le compte connecté (JWT déjà vérifié par la route), ou None."""
    identite = _claims_de_la_requete().get("sub")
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
    return _claims_de_la_requete().get("imp_by")


def enregistrer(acteur=None, action=None, cible_type=None, cible_id=None, magasin_id=None, details=None):
    """Ajoute une ligne au journal d'audit. Ne lève jamais d'erreur.

    :param acteur: document du compte, son identifiant, ou None : le compte de
        la requête en cours (JWT vérifié ; dans une session « Se connecter en
        tant que », le staff), sinon « Système » (tâche de fond, inscription publique…).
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
        contenu = _expurger(details) if details else {}
        imp = _imp_par()
        if imp and acteur is None:
            # Action faite pendant une session « Se connecter en tant que » : l'acteur
            # réel est le staff, le compte au nom duquel il agissait est noté en détail.
            contenu = {**(contenu or {}), "en_tant_que": str(_utilisateur_de_la_requete())}
            acteur = imp
        elif imp:
            contenu = {**(contenu or {}), "impersonation_par": str(imp)}
        acteur_id, acteur_nom, acteur_role = _resoudre_acteur(acteur)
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


# ---------------------------------------------------------------------------
# Lecture du journal (staff) : filtres, pagination, export CSV
# ---------------------------------------------------------------------------
LIMITE_PAR_DEFAUT, LIMITE_MAX = 50, 200
LIMITE_EXPORT = 50000
COLONNES_CSV = ("date", "acteur_nom", "acteur_role", "acteur_id", "action", "cible_type", "cible_id",
                "magasin_id", "ip", "details")


class FiltreInvalide(ValueError):
    """Un paramètre de filtre est mal formé (réponse 400)."""


def _date(valeur, nom, fin_de_journee=False):
    """Date « AAAA-MM-JJ » ou date-heure ISO (UTC) ; une date seule pour ``to`` couvre toute la journée."""
    texte = str(valeur).strip()
    try:
        if len(texte) == 10:
            jour = datetime.strptime(texte, "%Y-%m-%d")
            return jour + timedelta(days=1) if fin_de_journee else jour
        resultat = datetime.fromisoformat(texte.replace("Z", "+00:00"))
    except ValueError:
        raise FiltreInvalide(f"Le filtre « {nom} » doit être une date AAAA-MM-JJ ou ISO 8601.")
    if resultat.tzinfo:
        resultat = resultat.astimezone(timezone.utc).replace(tzinfo=None)
    return resultat


def _echapper_like(texte):
    return texte.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _conditions(table, q=None, action=None, magasin_id=None, acteur_id=None, depuis=None, jusqua=None):
    conditions = []
    if q and str(q).strip():
        motif = f"%{_echapper_like(str(q).strip().lower())}%"
        colonnes = [table.c.acteur_nom, table.c.action, table.c.cible_type, table.c.cible_id, table.c.ip,
                    cast(table.c.details, String)]
        conditions.append(or_(*[func.lower(c).like(motif, escape="!") for c in colonnes]))
    if action and str(action).strip():
        parties = []
        for code in str(action).split(","):
            code = code.strip()
            if not code:
                continue
            # « store » = tout le groupe store.* ; « store.update » = ce code précis.
            parties.append(table.c.action.like(_echapper_like(code) + ".%", escape="!") if "." not in code
                           else table.c.action == code)
        if parties:
            conditions.append(or_(*parties))
    if magasin_id and str(magasin_id).strip():
        conditions.append(table.c.magasin_id == str(magasin_id).strip())
    if acteur_id and str(acteur_id).strip():
        conditions.append(table.c.acteur_id == str(acteur_id).strip())
    if depuis and str(depuis).strip():
        conditions.append(table.c.created_at >= _date(depuis, "from"))
    if jusqua and str(jusqua).strip():
        conditions.append(table.c.created_at < _date(jusqua, "to", fin_de_journee=True))
    return conditions


def _iso(valeur):
    return valeur.isoformat(timespec="seconds") + "Z" if isinstance(valeur, datetime) else valeur


def _ligne_api(document):
    return {
        "id": str(document["_id"]),
        "acteur_id": document.get("acteur_id"),
        "acteur_nom": document.get("acteur_nom"),
        "acteur_role": document.get("acteur_role"),
        "action": document.get("action"),
        "cible_type": document.get("cible_type"),
        "cible_id": document.get("cible_id"),
        "magasin_id": document.get("magasin_id"),
        "details": document.get("details") or {},
        "ip": document.get("ip"),
        "created_at": _iso(document.get("created_at")),
    }


def _lire(table, conditions, limite, decalage=0):
    requete = select(table).order_by(table.c.created_at.desc(), table.c._id.desc()).limit(limite).offset(decalage)
    if conditions:
        requete = requete.where(and_(*conditions))
    with db.connection() as connexion:
        lignes = connexion.execute(requete).mappings().all()
    return [_ligne_api(from_row(table, ligne)) for ligne in lignes]


def lister(page=1, limite=LIMITE_PAR_DEFAUT, **filtres):
    """Page du journal, la plus récente d'abord : {items, total, page, limit, pages}.

    :raises FiltreInvalide: date mal formée
    """
    table = tables["audit_logs"]
    conditions = _conditions(table, **filtres)
    try:
        page = max(1, int(page))
        limite = max(1, min(LIMITE_MAX, int(limite)))
    except (TypeError, ValueError):
        raise FiltreInvalide("Les paramètres « page » et « limit » doivent être des nombres entiers.")
    with db.connection() as connexion:
        total_requete = select(func.count()).select_from(table)
        if conditions:
            total_requete = total_requete.where(and_(*conditions))
        total = connexion.execute(total_requete).scalar() or 0
    items = _lire(table, conditions, limite, (page - 1) * limite)
    return {"items": items, "total": total, "page": page, "limit": limite, "per_page": limite, "per_page": limite,
            "pages": max(1, -(-total // limite))}


def proteger_cellule_csv(valeur):
    """Neutralise l'injection de formule d'un tableur : une cellule qui commence
    par = + - @ (ou une tabulation / un retour chariot) est préfixée d'une apostrophe."""
    if valeur is None:
        return ""
    texte = str(valeur)
    if texte[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + texte
    return texte


def exporter_csv(**filtres):
    """Texte CSV (UTF-8, séparateur virgule) du journal filtré, au plus ``LIMITE_EXPORT`` lignes.

    :raises FiltreInvalide: date mal formée
    """
    table = tables["audit_logs"]
    conditions = _conditions(table, **filtres)
    tampon = io.StringIO()
    ecrivain = csv.writer(tampon, lineterminator="\r\n")
    ecrivain.writerow(COLONNES_CSV)
    for ligne in _lire(table, conditions, LIMITE_EXPORT):
        details = json.dumps(ligne["details"], ensure_ascii=False, separators=(",", ":")) if ligne["details"] else ""
        ecrivain.writerow([proteger_cellule_csv(v) for v in (
            ligne["created_at"], ligne["acteur_nom"], ligne["acteur_role"], ligne["acteur_id"], ligne["action"],
            ligne["cible_type"], ligne["cible_id"], ligne["magasin_id"], ligne["ip"], details)])
    return tampon.getvalue()
