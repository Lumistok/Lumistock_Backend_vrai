"""Synchronisation de Lumistok Desktop (blueprint ``/sync``).

Lumistok Desktop travaille sur une copie SQLite des données du magasin et
l'échange avec ce serveur :
- ``GET /sync/health`` : le serveur répond (sans connexion) ;
- ``GET /sync/schema`` : tables synchronisées, direction, compteurs et listes ;
- ``GET /sync/compte`` : version du mot de passe du compte connecté ;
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
- ``avant`` (valeurs d'avant les modifications de l'ordinateur) : seuls les champs
  vraiment modifiés sont repris, un prix changé en ligne entre-temps est gardé ;
- le rôle, les droits du magasin et les périodes clôturées sont contrôlés
  (services/sync_droits.py) ;
- historiques JSON : union des entrées (par ``id``/``_id``, sinon par valeur) ;
- ``push_id`` : envoi rejoué après une coupure, relu et jamais appliqué deux fois.
"""

import base64
import hmac
import json
import os
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from bson import ObjectId
from flask import Blueprint, current_app, jsonify, request
from flask_jwt_extended import get_jwt, get_jwt_identity, jwt_required, verify_jwt_in_request
from sqlalchemy import JSON, Boolean, DateTime, Integer, Numeric, String, and_, func, literal, or_, select
from sqlalchemy.exc import IntegrityError

from database.codec import encode, from_row, to_row
from database.schema import DATE, tables
from database.sync import (BOTH, MAGASIN_PROTEGES, PULL, PUSH, SYNC_TABLES, TABLES_RESPONSABLES, direction,
                           schema_public)
from extensions import db
from services.sync_droits import DROITS, PERIODE, Controle, LigneRefusee
from utils.roles import is_logistics_role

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
    "/locations/cities/search", "/locations/neighborhoods/search", "/caisse/parametres/boutique",
)


_IDENTIFIANT = re.compile(r"[0-9a-f]{24}")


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
    return _ligne_coherente(table, valeurs)


def _ligne_coherente(table, valeurs):
    """Ligne remise sous la forme que l'API écrit elle-même : ses champs libres
    ne changent ni son identifiant, ni son magasin, ni une autre référence."""
    try:
        document = from_row(table, valeurs)
    except (AttributeError, TypeError, KeyError, ValueError) as erreur:
        raise ValueError(f"contenu illisible ({type(erreur).__name__})")
    for colonne in table.columns.keys():
        if colonne != "_id" and not colonne.endswith("_id"):
            continue
        attendu = valeurs[colonne]
        if attendu is None:
            if document.get(colonne) is not None:
                del document[colonne]
        elif str(document.get(colonne) or "") != attendu:
            document[colonne] = ObjectId(attendu) if ObjectId.is_valid(attendu) else attendu
    ligne = to_row(table, document)
    ligne["updated_at"], ligne["created_at"] = valeurs.get("updated_at"), valeurs.get("created_at")
    return ligne


# ---------------------------------------------------------------- appelant
class _Refus(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def _appelant():
    """Compte connecté (admin, manager ou gérant) : identifiant, magasin, rôle."""
    verify_jwt_in_request()
    if get_jwt().get("role") not in ROLES_SYNC:
        raise _Refus("La synchronisation est réservée à l'administrateur, aux managers et aux gérants du magasin.", 403)
    utilisateur = tables["users"]
    with db.connection() as connexion:
        ligne = connexion.execute(select(utilisateur.c.magasin_id, utilisateur.c.role)
                                  .where(utilisateur.c._id == str(get_jwt_identity()))).first()
    if not ligne or not ligne.magasin_id or ligne.role not in ROLES_SYNC:
        raise _Refus("Aucun magasin associé à ce compte.", 403)
    return str(get_jwt_identity()), str(ligne.magasin_id), ligne.role


def _magasin_appelant():
    return _appelant()[1]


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


def _version_mot_de_passe(hache):
    """Change avec le mot de passe, sans rien en dire."""
    cle = (current_app.config["SECRET_KEY"] or "").encode()
    return hmac.new(cle, (hache or "").encode(), "sha256").hexdigest()[:24]


class _Comptes:
    """Comptes du magasin, sans donner leurs mots de passe chiffrés.

    À partir de la version 2 de l'ordinateur, aucun n'est envoyé : chacun est
    enregistré sur l'ordinateur à la première connexion en ligne de son
    titulaire. ``_version_mot_de_passe`` change avec le mot de passe, pour que
    l'ordinateur oublie l'ancien. Les versions précédentes en ont besoin pour
    ouvrir une session : elles reçoivent celui du compte connecté et ceux des
    comptes qu'il gère. Les autres sont omis, l'ordinateur garde ce qu'il a.
    """

    def __init__(self, moi, role, version):
        self.moi, self.role = moi, role
        self.ancienne_version = not (str(version or "").isdigit() and int(version) >= 2)

    def _gere(self, ligne):
        if ligne["_id"] == self.moi or self.role == "admin":
            return True
        if self.role == "manager":
            return ligne["role"] not in ("admin", "manager")
        return ligne["gerant_id"] == self.moi

    def ligne(self, ligne):
        resultat = ligne_json(tables["users"], ligne)
        if not self.ancienne_version:
            resultat["_version_mot_de_passe"] = _version_mot_de_passe(resultat.pop("password"))
        elif not self._gere(ligne):
            del resultat["password"]
        return resultat


@sync_bp.route("/compte", methods=["GET"])
@jwt_required()
def compte():
    """Pour tout compte connecté, caissier compris : l'ordinateur enregistre alors son mot de passe."""
    users = tables["users"]
    with db.connection() as connexion:
        ligne = connexion.execute(select(users.c._id, users.c.password).where(users.c._id == str(get_jwt_identity()))).first()
    if not ligne:
        raise _Refus("Compte introuvable.", 404)
    return jsonify({"_id": ligne[0], "version_mot_de_passe": _version_mot_de_passe(ligne[1])}), 200


@sync_bp.route("/pull", methods=["GET"])
def pull():
    """Lignes du magasin modifiées après ``since`` (suppressions comprises), par pages.

    Chaque entrée : ``{"table", "row"}``. Une ligne supprimée définitivement
    arrive en ``{"table", "row": {"_id"}, "deleted": true}`` : l'ordinateur la
    supprime de sa base. ``restreint`` : ce compte ne reçoit pas les données
    réservées aux responsables, qui restent à demander avec un autre compte.
    """
    moi, magasin_id, role = _appelant()
    comptes = _Comptes(moi, role, request.args.get("v"))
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
    interdites = TABLES_RESPONSABLES if is_logistics_role(role) else ()
    ordre = [nom for nom, regle in SYNC_TABLES.items()
             if regle["direction"] in (BOTH, PULL) and nom not in interdites] + ["sync_deletions"]

    lignes = []
    with db.connection() as connexion:
        if comptes.ancienne_version and depuis is not None and not request.args.get("cursor"):
            # Son propre compte à chaque fois : un mot de passe changé pendant la session d'un autre arrive quand même.
            users = tables["users"]
            ligne = connexion.execute(select(users).where(users.c._id == moi)).mappings().first()
            lignes.append({"table": "users", "row": comptes.ligne(ligne)})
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
                elif nom == "users":
                    lignes.append({"table": nom, "row": comptes.ligne(ligne)})
                else:
                    lignes.append({"table": nom, "row": ligne_json(table, ligne)})
            if len(resultat) < demande:
                etat = {"t": etat["t"] + 1, "u": None, "i": ""}
            else:
                dernier = resultat[-1]
                etat = {"t": etat["t"], "u": _date_texte(dernier["updated_at"] or EPOQUE), "i": dernier["_id"]}

    suivant = _texte_curseur(etat) if etat["t"] < len(ordre) else None
    return jsonify({"rows": lignes, "next": suivant, "server_time": _date_texte(debut - MARGE_PULL),
                    "restreint": bool(interdites)}), 200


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


def _fusionner_lots(doc_serveur, doc_recu, doc_avant):
    """Lots d'achat : chaque côté a pu en consommer pendant la coupure."""
    from services.valorisation_service import fusionner_lots, get_methode

    serveur, recu, avant = (doc.get("lots") for doc in (doc_serveur, doc_recu, doc_avant))
    if recu == avant or recu is None or (serveur is not None and avant is None):
        return serveur
    if serveur is None or serveur == avant:
        return recu
    return fusionner_lots(serveur, recu, avant, get_methode(doc_serveur.get("magasin_id")))


def _statut_apres_fusion(nom, document):
    """Règlements reçus des deux côtés : le statut suit le total réellement payé."""
    if nom == "livraisons":
        paye, total = _nombre(document.get("montant_paye")), _nombre(document.get("montant_total"))
        document["statut_paiement"] = "payé" if paye >= total else "partiellement payé" if paye > 0 else "non payé"
        if paye >= total:
            document["statut_livraison"] = "livrée"
    elif nom == "factures_fournisseurs":
        from services.facture_fournisseur_service import statut_facture
        document["statut"] = statut_facture(document)


def _fusionner(nom, table, actuel, recu, base, avant=None, essentiel=False):
    """Document fusionné (serveur ``actuel`` + ordinateur ``recu``).

    ``avant`` : la ligne telle que l'ordinateur l'avait reçue ; seuls les champs
    qu'il a changés depuis comptent. Sans elle (versions 1.1.0 et antérieures),
    la ligne la plus récente l'emporte en entier. ``essentiel`` : compteurs et
    historiques seulement.
    """
    regle = SYNC_TABLES[nom]
    doc_serveur, doc_recu = from_row(table, actuel), from_row(table, recu)
    doc_avant = from_row(table, avant) if avant is not None else None
    plus_recent = (recu.get("updated_at") or EPOQUE) > (actuel.get("updated_at") or EPOQUE)
    compteurs, listes = regle.get("counters", []), regle.get("merge_lists", [])
    if essentiel:
        resultat = dict(doc_serveur)
    elif doc_avant is None:
        resultat = dict(doc_recu if plus_recent else doc_serveur)
    else:
        resultat = dict(doc_serveur)
        for champ in set(doc_recu) | set(doc_avant):
            if doc_recu.get(champ) == doc_avant.get(champ) and (champ in doc_recu) == (champ in doc_avant):
                continue
            if doc_serveur.get(champ) == doc_avant.get(champ) or plus_recent:
                if champ in doc_recu:
                    resultat[champ] = doc_recu[champ]
                else:
                    resultat.pop(champ, None)
        base = {champ: doc_avant.get(champ) for champ in compteurs}

    for champ in compteurs:
        if champ in base and base[champ] is not None:
            ecart = _nombre(doc_recu.get(champ, recu.get(champ))) - _nombre(base[champ])
            resultat[champ] = _ajouter(doc_serveur.get(champ, actuel.get(champ)), ecart)
        # Sans base : la valeur de la ligne la plus récente reste.
    for champ in listes:
        if champ in doc_serveur or champ in doc_recu:
            resultat[champ] = _union(doc_serveur.get(champ), doc_recu.get(champ))
    if nom == "produits" and doc_avant is not None:
        from services.valorisation_service import cout_des_lots
        lots = _fusionner_lots(doc_serveur, doc_recu, doc_avant)
        if lots is not None:
            resultat["lots"] = lots
            if lots not in (doc_serveur.get("lots"), doc_recu.get("lots")):
                resultat["prix_achat"] = cout_des_lots(lots) or resultat.get("prix_achat")
    gagnant = doc_recu if plus_recent and not essentiel else doc_serveur
    if _nombre(resultat.get("montant_paye")) != _nombre(gagnant.get("montant_paye")):
        _statut_apres_fusion(nom, resultat)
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


def _appliquer_suppression(valeurs, magasin_id, connexion, controle):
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
        controle.verifier(cible_nom, from_row(cible, ligne), None)
        # Modifiée ici après la suppression sur l'ordinateur : elle est gardée.
        if (ligne["updated_at"] or EPOQUE) <= (valeurs.get("updated_at") or datetime.utcnow()):
            connexion.execute(cible.delete().where(cible.c._id == ligne["_id"]))


def _stock_du_meme_article(table, valeurs, connexion):
    """Un livreur n'a qu'une ligne de stock par article : celle créée en ligne pendant la coupure."""
    return connexion.execute(select(table).where(
        table.c.livreur_id == valeurs.get("livreur_id"), table.c.produit_id == valeurs.get("produit_id"))
        .with_for_update()).mappings().first()


def _appliquer(entree, magasin_id, connexion, controle, rejoue=False):
    """Applique une ligne poussée ; retourne la ligne stockée (JSON).

    ``rejoue`` : l'envoi a déjà été appliqué, la réponse s'était perdue. Une
    ligne qui existe est relue telle quelle.
    """
    nom = entree.get("table")
    sens = direction(nom)
    if sens is None:
        raise _Refus("table_non_synchronisee", 400)
    if sens == PULL:
        raise _Refus("lecture_seule", 403)
    table = tables[nom]
    recu = entree.get("row")
    if not isinstance(recu, dict) or not _IDENTIFIANT.fullmatch(str(recu.get("_id") or "")):
        raise _Refus("ligne_invalide", 400)
    valeurs = _ligne_sql(table, recu)
    if not _appartient(nom, table, valeurs, magasin_id, connexion):
        raise _Refus("autre_magasin", 403)
    maintenant = datetime.utcnow()

    actuel = connexion.execute(select(table).where(table.c._id == valeurs["_id"]).with_for_update()).mappings().first()
    if actuel is None and nom == "stocks_livreur":
        # Même stock créé des deux côtés : les quantités s'ajoutent sur la ligne du serveur.
        actuel = _stock_du_meme_article(table, valeurs, connexion)
        if actuel is not None:
            entree = {**entree, "base": {"quantite": 0}}
    if actuel is None:
        if nom == "magasin":
            raise _Refus("magasin_inconnu", 404)
        if nom == "sync_deletions":
            _appliquer_suppression(valeurs, magasin_id, connexion, controle)
        else:
            controle.verifier(nom, None, from_row(table, valeurs))
        # Heure du serveur : les autres ordinateurs la recevront à leur prochain pull, même si leur horloge dérive.
        valeurs["updated_at"] = maintenant
        connexion.execute(table.insert().values(**valeurs))
        return ligne_json(table, valeurs)

    actuel = dict(actuel)
    if not _appartient(nom, table, actuel, magasin_id, connexion):
        raise _Refus("autre_magasin", 403)
    if sens == PUSH or rejoue:
        # Journaux : écrits une fois, jamais réécrits.
        return ligne_json(table, actuel)
    base = entree.get("base") if isinstance(entree.get("base"), dict) else {}
    avant = entree.get("avant")
    avant = _ligne_sql(table, {**recu, **avant, "_id": valeurs["_id"]}) if isinstance(avant, dict) else None
    document = _fusionner(nom, table, actuel, valeurs, base, avant)
    serveur = from_row(table, actuel)
    try:
        controle.verifier(nom, serveur, document)
    except LigneRefusee:
        if avant is not None:
            raise
        # Ancienne version : ses champs peuvent dater d'avant un changement fait en
        # ligne. Le stock vendu et l'argent reçu passent, le reste vient du serveur.
        document = _fusionner(nom, table, actuel, valeurs, base, essentiel=True)
        if document == serveur:
            raise
        controle.verifier(nom, serveur, document)
    nouvelles = to_row(table, document)
    if from_row(table, nouvelles) == from_row(table, actuel):
        return ligne_json(table, actuel)
    if not _appartient(nom, table, nouvelles, magasin_id, connexion):
        raise _Refus("autre_magasin", 403)
    nouvelles["created_at"] = actuel.get("created_at") if nouvelles.get("created_at") is None else nouvelles["created_at"]
    nouvelles["updated_at"] = maintenant
    connexion.execute(table.update().where(table.c._id == actuel["_id"]).values(**nouvelles))
    return ligne_json(table, nouvelles)


GARDE_ENVOIS = timedelta(days=60)
_MESSAGES = {
    DROITS: "Une modification faite sur cet ordinateur demande plus de droits que ce compte : l'administrateur doit s'y connecter.",
    PERIODE: "Une opération faite sur cet ordinateur appartient à une période clôturée : l'administrateur doit la rouvrir.",
}


def _lignes_de_vente(entrees, connexion):
    """Ventes, retours et stocks de gérant de cet envoi, avec leur version du serveur."""
    for entree in entrees:
        nom, recu = (entree.get("table"), entree.get("row")) if isinstance(entree, dict) else (None, None)
        if nom not in ("livraisons", "retours_livraison", "stocks_livreur") or not isinstance(recu, dict):
            continue
        table = tables[nom]
        try:
            document = from_row(table, _ligne_sql(table, recu))
        except (ValueError, TypeError, KeyError):
            continue  # refusée ensuite, à sa place
        ligne = connexion.execute(select(table).where(table.c._id == str(recu.get("_id")))).mappings().first()
        yield nom, from_row(table, ligne) if ligne else None, document


def _nouvel_envoi(push_id, magasin_id, connexion):
    """Note l'envoi dans la même transaction que ses lignes. Faux s'il a déjà été appliqué."""
    envois, maintenant = tables["sync_envois"], datetime.utcnow()
    point = connexion.begin_nested()
    try:
        connexion.execute(envois.insert().values(**to_row(envois, {
            "_id": push_id, "magasin_id": magasin_id, "created_at": maintenant, "updated_at": maintenant})))
        point.commit()
    except IntegrityError:
        point.rollback()
        return False
    connexion.execute(envois.delete().where(envois.c.magasin_id == magasin_id,
                                            envois.c.created_at < maintenant - GARDE_ENVOIS))
    return True


@sync_bp.route("/push", methods=["POST"])
def push():
    moi, magasin_id, _role = _appelant()
    corps = request.get_json(silent=True) or {}
    entrees = corps.get("rows")
    if not isinstance(entrees, list):
        return jsonify({"msg": "Corps attendu : {\"rows\": [...]}", "error": "rows manquant"}), 400

    push_id = corps.get("push_id")
    if push_id is not None and not (isinstance(push_id, str) and _IDENTIFIANT.fullmatch(push_id)):
        return jsonify({"msg": "push_id invalide.", "error": "push_id invalide"}), 400

    appliquees, refusees = [], []
    with db.connection(write=True) as connexion:
        rejoue = push_id is not None and not _nouvel_envoi(push_id, magasin_id, connexion)
        controle = Controle(db.tables.users.find_one({"_id": ObjectId(moi)}), db.tables.magasin.find_one({"_id": ObjectId(magasin_id)}))
        if not rejoue:
            controle.preparer(_lignes_de_vente(entrees, connexion))
        for entree in entrees:
            entree = entree if isinstance(entree, dict) else {}
            identifiant = str((entree.get("row") or {}).get("_id") or "") if isinstance(entree.get("row"), dict) else ""
            point = connexion.begin_nested()
            try:
                ligne = _appliquer(entree, magasin_id, connexion, controle, rejoue)
                point.commit()
                appliquees.append({"table": entree.get("table"), "id": identifiant, "row": ligne})
            except _Refus as refus:
                point.rollback()
                refusees.append({"table": entree.get("table"), "id": identifiant, "reason": str(refus)})
            except LigneRefusee as refus:
                point.rollback()
                if push_id is None and str(refus) in _MESSAGES:
                    # Les versions 1.1.0 et antérieures oublient une ligne refusée. L'envoi entier
                    # est refusé : elles gardent tout et réessaient à chaque synchronisation.
                    raise _Refus(_MESSAGES[str(refus)], 403)
                refusees.append({"table": entree.get("table"), "id": identifiant, "reason": str(refus)})
            except IntegrityError:
                point.rollback()
                refusees.append({"table": entree.get("table"), "id": identifiant, "reason": "conflit_unicite"})
            except (ValueError, TypeError, KeyError) as erreur:
                point.rollback()
                refusees.append({"table": entree.get("table"), "id": identifiant, "reason": "ligne_invalide"})
                current_app.logger.warning("sync : ligne illisible (%s), magasin %s", type(erreur).__name__, magasin_id)
    return jsonify({"applied": appliquees, "rejected": refusees, "server_time": _date_texte(datetime.utcnow())}), 200


# Nom donné par utils/uploads.save_image : unique, donc une image ne change jamais.
_NOM_IMAGE = re.compile(r"([0-9a-f]{32})\.(png|jpg|gif|webp)")
_EXTENSIONS = {"png": ".png", "jpg": ".jpg", "gif": ".gif", "webp": ".webp"}


@sync_bp.route("/images/<nom>", methods=["PUT"])
def recevoir_image(nom):
    """Photo ajoutée sur l'ordinateur (article, client, logo) : corps = contenu du fichier."""
    from utils.uploads import format_image

    _magasin_appelant()
    lu = _NOM_IMAGE.fullmatch(nom)
    if not lu:
        raise _Refus("Nom d'image invalide.", 400)
    dossier = current_app.config["UPLOAD_FOLDER"]
    # Nom de fichier reconstruit : rien de ce qui est reçu n'entre tel quel dans le chemin.
    chemin = os.path.join(dossier, f"{int(lu[1], 16):032x}{_EXTENSIONS[lu[2]]}")
    if os.path.exists(chemin):
        return jsonify({"ok": True, "deja": True}), 200
    contenu = request.get_data(cache=False)
    if format_image(contenu[:16]) is None:
        raise _Refus("Le fichier envoyé n'est pas une image valide.", 400)
    os.makedirs(dossier, exist_ok=True)
    provisoire = f"{chemin}.{os.getpid()}.part"
    with open(provisoire, "wb") as fichier:
        fichier.write(contenu)
    os.replace(provisoire, chemin)
    return jsonify({"ok": True}), 201
