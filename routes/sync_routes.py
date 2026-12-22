"""Synchronisation de Lumistok Desktop (blueprint ``/sync``).

Lumistok Desktop travaille sur une copie SQLite des données du magasin et
l'échange avec ce serveur :
- ``GET /sync/health`` : le serveur répond (sans connexion) ;
- ``GET /sync/schema`` : tables synchronisées, direction, compteurs et listes ;
- ``GET /sync/pull`` : lignes du magasin modifiées depuis une date, par pages ;
- ``POST /sync/push`` : lignes modifiées sur l'ordinateur, fusionnées ici.

Les lignes circulent sous leur forme SQL stockée (colonnes de database/schema.py,
``_extra`` et ``_meta`` compris) : l'ordinateur les écrit telles quelles dans sa
base, qui a le même schéma. Les dates sont en UTC au format
``AAAA-MM-JJ HH:MM:SS.ffffff`` (celui de SQLite).

Règles du push :
- une ligne d'un autre magasin est refusée ;
- identifiant inconnu : insertion ;
- sinon la ligne la plus récente (``updated_at``) l'emporte ;
- compteurs : serveur += ligne - base (ventes faites hors ligne gardées) ;
- historiques JSON : union des entrées (par ``id``/``_id``, sinon par valeur).
"""

import base64
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from flask import Blueprint, current_app, jsonify, request
from flask_jwt_extended import get_jwt, get_jwt_identity, verify_jwt_in_request
from sqlalchemy import JSON, Boolean, DateTime, Integer, Numeric, String, and_, func, literal, or_, select
from sqlalchemy.exc import IntegrityError

from database.codec import encode, from_row, to_row
from database.schema import DATE, tables
from database.sync import BOTH, MAGASIN_PROTEGES, PULL, PUSH, SYNC_TABLES, direction, schema_public
from extensions import db

sync_bp = Blueprint("sync", __name__, url_prefix="/sync")

# Rôles autorisés à synchroniser leur magasin. Le caissier n'y a pas accès :
# la copie contient les prix d'achat et les finances du magasin.
ROLES_SYNC = ("admin", "manager", "gerant", "livreur")
# Routes qui restent en ligne (paiements, envois, IA, support, comptes) : la
# passerelle de Lumistok Desktop les envoie au serveur ; hors ligne, elle
# répond 503. Même liste dans ONLINE_ONLY.txt (une route par ligne).
EN_LIGNE_SEULEMENT = (
    "/billing", "/staff/", "/messagerie", "/ai", "/assistant", "/support", "/contact",
    "/auth/2fa", "/auth/login/2fa", "/auth/forgot_password", "/auth/reset_password",
    "/auth/activate_account", "/auth/verify_link", "/auth/change_password", "/auth/logout_all",
    "/auth/impersonation", "/users/create_", "/users/activate-user", "/users/deactivate-user",
    "/users/reset-password", "/magasin/create", "/magasin/register", "/magasin/all",
    "/magasin/delete", "/notifications/ask-voice", "/notifications/audio-summary",
    "/locations/cities/search", "/locations/neighborhoods/search",
)


def reponse_hors_ligne():
    """Réponse du backend local pour une route qui reste en ligne."""
    from flask import request as requete
    # Compte créé sur l'ordinateur, pas encore relié : son mot de passe se change ici.
    if requete.path == "/auth/change_password":
        from services import compte_local_service
        if compte_local_service.actif():
            return None
    if requete.method != "OPTIONS" and requete.path.startswith(EN_LIGNE_SEULEMENT):
        return jsonify({"msg": "Disponible seulement en ligne", "erreur": "hors_ligne"}), 503
    return None


FORMAT_DATE = "%Y-%m-%d %H:%M:%S.%f"
EPOQUE = datetime(1970, 1, 1)
LIMITE_MAX = 2000
# Marge du curseur : une écriture validée juste après la lecture, mais datée
# un peu avant, sera renvoyée au pull suivant au lieu d'être perdue.
MARGE_PULL = timedelta(minutes=2)


# ---------------------------------------------------------------- conversions
def _date_texte(valeur):
    return valeur.strftime(FORMAT_DATE)


def _lire_date(texte):
    """Date reçue (ISO 8601 ou format SQLite) -> datetime UTC naïve."""
    if texte in (None, ""):
        return None
    if isinstance(texte, datetime):
        valeur = texte
    else:
        valeur = datetime.fromisoformat(str(texte).strip().replace("Z", "+00:00"))
    if valeur.tzinfo:
        valeur = valeur.astimezone(timezone.utc).replace(tzinfo=None)
    return valeur


def _json_sortie(valeur):
    if isinstance(valeur, datetime):
        return _date_texte(valeur)
    if isinstance(valeur, Decimal):
        return int(valeur) if valeur == valeur.to_integral_value() else float(valeur)
    if isinstance(valeur, bytes):
        return valeur.decode("utf-8", "replace")
    return valeur


def ligne_json(table, ligne):
    """Ligne SQL -> objet JSON (forme stockée)."""
    return {colonne.name: _json_sortie(ligne.get(colonne.name)) for colonne in table.columns}


def _ligne_sql(table, ligne):
    """Objet JSON reçu -> valeurs SQL de la table (colonnes inconnues ignorées)."""
    valeurs = {}
    for colonne in table.columns:
        valeur = ligne.get(colonne.name)
        if valeur is not None:
            kind = colonne.type
            if isinstance(kind, JSON):
                if isinstance(valeur, str):
                    valeur = json.loads(valeur)
            elif isinstance(kind, DateTime):
                valeur = _lire_date(valeur)
            elif isinstance(kind, Boolean):
                valeur = bool(valeur)
            elif isinstance(kind, Integer):
                valeur = int(valeur)
            elif isinstance(kind, Numeric):
                valeur = Decimal(str(valeur))
            elif isinstance(kind, String):
                valeur = str(valeur)
        valeurs[colonne.name] = valeur
    if valeurs.get("_extra") is None:
        valeurs["_extra"] = encode({})
    if not isinstance(valeurs.get("_meta"), dict):
        valeurs["_meta"] = {"fields": [c for c in valeurs if c not in ("_extra", "_meta") and valeurs[c] is not None],
                            "types": {}}
    return valeurs


# ---------------------------------------------------------------- appelant
class _Refus(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def _magasin_appelant():
    """Magasin de l'utilisateur connecté (admin, manager ou gérant)."""
    verify_jwt_in_request()
    if get_jwt().get("role") not in ROLES_SYNC:
        raise _Refus("La synchronisation est réservée à l'administrateur, aux managers et aux gérants du magasin.", 403)
    utilisateur = tables["users"]
    with db.connection() as connexion:
        ligne = connexion.execute(select(utilisateur.c.magasin_id, utilisateur.c.role)
                                  .where(utilisateur.c._id == str(get_jwt_identity()))).first()
    if not ligne or not ligne.magasin_id or ligne.role not in ROLES_SYNC:
        raise _Refus("Aucun magasin associé à ce compte.", 403)
    return str(ligne.magasin_id)


def _ids_utilisateurs(magasin_id):
    users = tables["users"]
    return select(users.c._id).where(users.c.magasin_id == magasin_id)


def _filtre_magasin(nom, table, magasin_id):
    """Lignes du magasin dans ``table`` (None : toute la table, données communes)."""
    if SYNC_TABLES.get(nom, {}).get("global"):
        return None
    if nom == "magasin":
        return table.c._id == magasin_id
    if nom == "stocks_livreur":
        return table.c.livreur_id.in_(_ids_utilisateurs(magasin_id))
    return table.c.magasin_id == magasin_id


# ---------------------------------------------------------------- routes
@sync_bp.errorhandler(_Refus)
def _refus(erreur):
    return jsonify({"msg": str(erreur), "error": str(erreur)}), erreur.status


@sync_bp.route("/health", methods=["GET"])
def sante():
    return jsonify({"ok": True, "local": bool(current_app.config.get("LUMISTOK_LOCAL")),
                    "server_time": _date_texte(datetime.utcnow())}), 200


@sync_bp.route("/schema", methods=["GET"])
def schema():
    _magasin_appelant()
    return jsonify({"tables": schema_public()}), 200


def _curseur(texte):
    if not texte:
        return {"t": 0, "u": None, "i": ""}
    try:
        donnees = json.loads(base64.urlsafe_b64decode(texte.encode()).decode())
        return {"t": int(donnees["t"]), "u": donnees.get("u"), "i": str(donnees.get("i") or "")}
    except Exception:
        raise _Refus("Curseur invalide.", 400)


def _texte_curseur(etat):
    return base64.urlsafe_b64encode(json.dumps(etat).encode()).decode()


@sync_bp.route("/pull", methods=["GET"])
def pull():
    """Lignes du magasin modifiées après ``since`` (suppressions comprises), par pages.

    Chaque entrée : ``{"table", "row"}``. Une ligne supprimée définitivement
    arrive en ``{"table", "row": {"_id"}, "deleted": true}`` : l'ordinateur la
    supprime de sa base.
    """
    magasin_id = _magasin_appelant()
    debut = datetime.utcnow()
    try:
        depuis = _lire_date(request.args.get("since"))
    except ValueError:
        raise _Refus("Paramètre since invalide.", 400)
    try:
        limite = max(1, min(int(request.args.get("limit") or 500), LIMITE_MAX))
    except ValueError:
        limite = 500
    etat = _curseur(request.args.get("cursor"))
    ordre = [nom for nom, regle in SYNC_TABLES.items() if regle["direction"] in (BOTH, PULL)] + ["sync_deletions"]

    lignes = []
    with db.connection() as connexion:
        while etat["t"] < len(ordre) and len(lignes) < limite:
            nom = ordre[etat["t"]]
            table = tables[nom]
            cle = func.coalesce(table.c.updated_at, literal(EPOQUE, DATE))
            requete = select(table)
            filtre = _filtre_magasin(nom, table, magasin_id)
            if filtre is not None:
                requete = requete.where(filtre)
            if depuis is not None:
                requete = requete.where(table.c.updated_at > depuis)
            if etat["u"] is not None:
                apres = _lire_date(etat["u"])
                requete = requete.where(or_(cle > apres, and_(cle == apres, table.c._id > etat["i"])))
            demande = limite - len(lignes)
            resultat = connexion.execute(requete.order_by(cle, table.c._id).limit(demande)).mappings().all()
            for ligne in resultat:
                if nom == "sync_deletions":
                    if direction(ligne["table_name"]) == BOTH:
                        lignes.append({"table": ligne["table_name"], "row": {"_id": ligne["row_id"]}, "deleted": True})
                else:
                    lignes.append({"table": nom, "row": ligne_json(table, ligne)})
            if len(resultat) < demande:
                etat = {"t": etat["t"] + 1, "u": None, "i": ""}
            else:
                dernier = resultat[-1]
                etat = {"t": etat["t"], "u": _date_texte(dernier["updated_at"] or EPOQUE), "i": dernier["_id"]}

    suivant = _texte_curseur(etat) if etat["t"] < len(ordre) else None
    return jsonify({"rows": lignes, "next": suivant, "server_time": _date_texte(debut - MARGE_PULL)}), 200


# ---------------------------------------------------------------- fusion
def _cle_entree(entree):
    if isinstance(entree, dict):
        for champ in ("id", "_id"):
            if entree.get(champ) is not None:
                return f"{champ}:{entree[champ]}"
    return "v:" + json.dumps(encode(entree), sort_keys=True, default=str)


def _union(serveur, appareil):
    serveur = list(serveur or []) if isinstance(serveur, list) else []
    appareil = list(appareil or []) if isinstance(appareil, list) else []
    vues = {_cle_entree(entree) for entree in serveur}
    for entree in appareil:
        cle = _cle_entree(entree)
        if cle not in vues:
            serveur.append(entree)
            vues.add(cle)
    return serveur


def _nombre(valeur):
    if valeur is None:
        return Decimal(0)
    return valeur if isinstance(valeur, Decimal) else Decimal(str(valeur))


def _ajouter(serveur, ecart):
    """serveur + ecart, dans le type du serveur (int, float ou Decimal)."""
    total = _nombre(serveur) + ecart
    if isinstance(serveur, bool):
        return serveur
    if isinstance(serveur, int) or (serveur is None and total == total.to_integral_value()):
        return int(total)
    if isinstance(serveur, float):
        return float(total)
    return total


def _fusionner(nom, table, actuel, recu, base):
    """Document fusionné (serveur ``actuel`` + ordinateur ``recu``)."""
    regle = SYNC_TABLES[nom]
    doc_serveur = from_row(table, actuel)
    doc_recu = from_row(table, recu)
    plus_recent = (recu.get("updated_at") or EPOQUE) > (actuel.get("updated_at") or EPOQUE)
    resultat = dict(doc_recu if plus_recent else doc_serveur)

    for champ in regle.get("counters", []):
        if champ in base and base[champ] is not None:
            ecart = _nombre(doc_recu.get(champ, recu.get(champ))) - _nombre(base[champ])
            resultat[champ] = _ajouter(doc_serveur.get(champ, actuel.get(champ)), ecart)
        # Sans base : la valeur de la ligne la plus récente reste.
    for champ in regle.get("merge_lists", []):
        if champ in doc_serveur or champ in doc_recu:
            resultat[champ] = _union(doc_serveur.get(champ), doc_recu.get(champ))
    if nom == "magasin":
        for champ in MAGASIN_PROTEGES:
            if champ in doc_serveur:
                resultat[champ] = doc_serveur[champ]
            else:
                resultat.pop(champ, None)
    resultat["_id"] = doc_serveur["_id"]
    return resultat


def _appartient(nom, table, valeurs, magasin_id, connexion):
    if nom == "magasin":
        return valeurs.get("_id") == magasin_id
    if nom == "stocks_livreur":
        users = tables["users"]
        ligne = connexion.execute(select(users.c.magasin_id)
                                  .where(users.c._id == str(valeurs.get("livreur_id") or ""))).first()
        return bool(ligne) and ligne.magasin_id == magasin_id
    return "magasin_id" in table.c and valeurs.get("magasin_id") == magasin_id


def _appliquer_suppression(valeurs, magasin_id, connexion):
    """Suppression définitive faite sur l'ordinateur : répercutée ici."""
    cible_nom = valeurs.get("table_name")
    if direction(cible_nom) != BOTH:
        raise _Refus("table_non_synchronisee", 400)
    cible = tables[cible_nom]
    ligne = connexion.execute(select(cible).where(cible.c._id == str(valeurs.get("row_id")))
                              .with_for_update()).mappings().first()
    if ligne:
        if not _appartient(cible_nom, cible, dict(ligne), magasin_id, connexion):
            raise _Refus("autre_magasin", 403)
        # Modifiée ici après la suppression sur l'ordinateur : elle est gardée.
        if (ligne["updated_at"] or EPOQUE) <= (valeurs.get("updated_at") or datetime.utcnow()):
            connexion.execute(cible.delete().where(cible.c._id == ligne["_id"]))


def _appliquer(entree, magasin_id, connexion):
    """Applique une ligne poussée ; retourne la ligne stockée (JSON)."""
    nom = entree.get("table")
    sens = direction(nom)
    if sens is None:
        raise _Refus("table_non_synchronisee", 400)
    if sens == PULL:
        raise _Refus("lecture_seule", 403)
    table = tables[nom]
    recu = entree.get("row")
    if not isinstance(recu, dict) or not recu.get("_id"):
        raise _Refus("ligne_invalide", 400)
    valeurs = _ligne_sql(table, recu)
    if not _appartient(nom, table, valeurs, magasin_id, connexion):
        raise _Refus("autre_magasin", 403)
    maintenant = datetime.utcnow()

    actuel = connexion.execute(select(table).where(table.c._id == valeurs["_id"]).with_for_update()).mappings().first()
    if actuel is None:
        if nom == "magasin":
            raise _Refus("magasin_inconnu", 404)
        if nom == "sync_deletions":
            _appliquer_suppression(valeurs, magasin_id, connexion)
        # Heure du serveur : les autres ordinateurs la recevront à leur prochain pull, même si leur horloge dérive.
        valeurs["updated_at"] = maintenant
        connexion.execute(table.insert().values(**valeurs))
        return ligne_json(table, valeurs)

    actuel = dict(actuel)
    if not _appartient(nom, table, actuel, magasin_id, connexion):
        raise _Refus("autre_magasin", 403)
    if sens == PUSH:
        # Journaux : écrits une fois, jamais réécrits.
        return ligne_json(table, actuel)
    base = entree.get("base") if isinstance(entree.get("base"), dict) else {}
    document = _fusionner(nom, table, actuel, valeurs, base)
    nouvelles = to_row(table, document)
    if from_row(table, nouvelles) == from_row(table, actuel):
        return ligne_json(table, actuel)
    nouvelles["created_at"] = actuel.get("created_at") if nouvelles.get("created_at") is None else nouvelles["created_at"]
    nouvelles["updated_at"] = maintenant
    connexion.execute(table.update().where(table.c._id == actuel["_id"]).values(**nouvelles))
    return ligne_json(table, nouvelles)


@sync_bp.route("/push", methods=["POST"])
def push():
    magasin_id = _magasin_appelant()
    corps = request.get_json(silent=True) or {}
    entrees = corps.get("rows")
    if not isinstance(entrees, list):
        return jsonify({"msg": "Corps attendu : {\"rows\": [...]}", "error": "rows manquant"}), 400

    appliquees, refusees = [], []
    with db.connection(write=True) as connexion:
        for entree in entrees:
            entree = entree if isinstance(entree, dict) else {}
            identifiant = str((entree.get("row") or {}).get("_id") or "") if isinstance(entree.get("row"), dict) else ""
            point = connexion.begin_nested()
            try:
                ligne = _appliquer(entree, magasin_id, connexion)
                point.commit()
                appliquees.append({"table": entree.get("table"), "id": identifiant, "row": ligne})
            except _Refus as refus:
                point.rollback()
                refusees.append({"table": entree.get("table"), "id": identifiant, "reason": str(refus)})
            except IntegrityError:
                point.rollback()
                refusees.append({"table": entree.get("table"), "id": identifiant, "reason": "conflit_unicite"})
            except (ValueError, TypeError, KeyError) as erreur:
                point.rollback()
                refusees.append({"table": entree.get("table"), "id": identifiant, "reason": f"ligne_invalide: {erreur}"})
    return jsonify({"applied": appliquees, "rejected": refusees, "server_time": _date_texte(datetime.utcnow())}), 200
