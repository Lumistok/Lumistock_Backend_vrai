"""Lumistok Desktop : magasin et administrateur créés sur l'ordinateur, sans internet.

Au premier démarrage, la base est vide : un magasin et un compte administrateur
sont créés ici, avec un mot de passe aléatoire propre à cet ordinateur, affiché
sur la page de connexion tant qu'il n'a pas été changé.

Quand l'administrateur se connecte à son compte Lumistok en ligne, la
passerelle récupère d'abord les données du magasin en ligne, puis appelle
``relier`` : les lignes locales passent sous le magasin en ligne et partent au
serveur avec la synchronisation habituelle. Rien n'est supprimé en ligne.

``compte_local.json`` (dossier de données) garde les identifiants du magasin
local. L'ordinateur est « non relié » tant que ce magasin existe dans la base.
"""

import json
import os
import re
import secrets

from bson import ObjectId
from flask import current_app
from sqlalchemy import text

from database.schema import tables
from database.sync import BOTH, PULL, SYNC_TABLES
from extensions import db

FICHIER = "compte_local.json"
EMAIL_LOCAL = "admin@lumistok.local"
_ID = re.compile(r"[0-9a-f]{24}")
# Fiches qu'un magasin n'a qu'une fois par nom : la fiche locale rejoint celle en ligne.
_FUSION_PAR_NOM = {"categories": "nom", "unites": "unite", "fournisseurs": "nom"}


def _chemin():
    return os.path.join(current_app.config["LUMISTOK_DATA_DIR"], FICHIER)


def _lire():
    if not current_app.config.get("LUMISTOK_LOCAL"):
        return None
    try:
        with open(_chemin(), encoding="utf-8") as fichier:
            compte = json.load(fichier)
        return compte if compte.get("magasin_id") and compte.get("admin_id") else None
    except (OSError, ValueError, AttributeError):
        return None


def _ecrire(compte):
    """Fichier lisible par l'utilisateur seul, remplacé en une fois."""
    provisoire = _chemin() + ".tmp"
    with os.fdopen(os.open(provisoire, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fichier:
        json.dump(compte, fichier)
    os.replace(provisoire, _chemin())


def _mot_de_passe():
    """8 lettres et chiffres faciles à recopier (ni 0/o, ni 1/l), au moins 2 chiffres."""
    lettres = "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz") for _ in range(8))
    return f"{lettres[:4]}-{lettres[4:]}-{''.join(secrets.choice('23456789') for _ in range(4))}"


def initialiser():
    """Crée le magasin et l'administrateur locaux si la base est vide."""
    from models.magasin_model import MagasinModel
    from models.user_model import UserModel

    if db.tables.magasin.find_one({}) or db.tables.users.find_one({}):
        return None
    mot_de_passe = _mot_de_passe()
    cree = MagasinModel.create_magasin(
        {"denomination": "Ma boutique", "pays": "Cameroun", "country_code": "CM", "ville": "", "quartier": "",
         "email": EMAIL_LOCAL, "activité": "", "devise": "XAF", "fuseau_horaire": "Africa/Douala"},
        {"nombre_manager": 2, "nombre_livreur": 2, "nombre_caissier": 2},
        {"name": "Administrateur", "first_name": "", "email": EMAIL_LOCAL})
    UserModel.set_password(cree["admin_id"], mot_de_passe)
    compte = {"magasin_id": str(cree["magasin_id"]), "admin_id": str(cree["admin_id"]), "mot_de_passe": mot_de_passe}
    _ecrire(compte)
    return compte


def actif():
    """Compte local, ou None si l'ordinateur est relié à un magasin en ligne."""
    compte = _lire()
    if not compte or not db.tables.magasin.find_one({"_id": ObjectId(compte["magasin_id"])}):
        return None
    return compte


def _nombre(nom, magasin_id):
    return db.tables[nom].count_documents({"magasin_id": ObjectId(magasin_id)})


def etat():
    """État lu par la passerelle et la page de connexion (jamais le mot de passe)."""
    compte = actif()
    if not compte:
        return {"non_relie": False}
    admin = db.tables.users.find_one({"_id": ObjectId(compte["admin_id"])}) or {}
    magasin = db.tables.magasin.find_one({"_id": ObjectId(compte["magasin_id"])}) or {}
    donnees = {nom: _nombre(nom, compte["magasin_id"]) for nom in ("produits", "livraisons", "clients", "charges")}
    vide = not any(
        _nombre(nom, compte["magasin_id"]) for nom, regle in SYNC_TABLES.items()
        if regle["direction"] == BOTH and nom != "magasin" and "magasin_id" in tables[nom].c)
    return {"non_relie": True, "email": admin.get("email"), "denomination": magasin.get("denomination"),
            "donnees": donnees, "vide": vide}


def compte_affiche():
    """Pour la page de connexion : l'état, et le mot de passe de départ s'il n'a pas été changé."""
    from models.user_model import UserModel

    resultat = etat()
    compte = actif()
    if not compte or not compte.get("mot_de_passe"):
        return resultat
    admin = db.tables.users.find_one({"_id": ObjectId(compte["admin_id"])})
    if admin and UserModel.check_password(admin, compte["mot_de_passe"]):
        return {**resultat, "mot_de_passe": compte["mot_de_passe"]}
    _ecrire({cle: valeur for cle, valeur in compte.items() if cle != "mot_de_passe"})
    return resultat


def changer_email(email):
    """Nouvel email de connexion de l'administrateur local."""
    from marshmallow import ValidationError, validate
    from services.user_service import update_user_service

    compte = actif()
    if not compte:
        return {"error": "Cet ordinateur est relié : l'email se change en ligne."}, 409
    email = str(email or "").strip().lower()
    try:
        validate.Email()(email)
    except ValidationError:
        return {"error": "Adresse email invalide."}, 400
    resultat = update_user_service(compte["admin_id"], {"email": email})
    if resultat["status"] != 200:
        return {"error": resultat["message"]}, resultat["status"]
    return {"message": "Email modifié.", "email": email}, 200


def enregistrer_mot_de_passe(user_id, mot_de_passe):
    """Mot de passe d'un compte en ligne, gardé (chiffré) pour ses connexions sans internet.

    Le serveur n'envoie jamais celui des comptes. Les sessions ouvertes le restent."""
    from models.user_model import UserModel

    user_id = str(user_id or "")
    compte = db.tables.users.find_one({"_id": ObjectId(user_id)}) if _ID.fullmatch(user_id) else None
    if not compte or not isinstance(mot_de_passe, str) or not mot_de_passe:
        return {"error": "Compte inconnu sur cet ordinateur."}, 404
    changements = {"failed_logins": 0, "locked_until": None}
    if not UserModel.check_password(compte, mot_de_passe):
        changements["password"] = UserModel.hash_password(mot_de_passe)
    db.tables.users.update_one({"_id": compte["_id"]}, {"$set": changements})
    return {"ok": True}, 200


# ---------------------------------------------------------------- liaison
def _cle_nom(valeur):
    return " ".join(str(valeur or "").split()).casefold()


def relier(magasin_id):
    """Passe les données locales sous le magasin en ligne ``magasin_id``, déjà récupéré.

    À appeler dans la transaction de la requête : tout ou rien. Sans effet si
    l'ordinateur est déjà relié.
    """
    compte = actif()
    if not compte:
        return {"relie": True, "deja": True}, 200
    local, admin_local = compte["magasin_id"], compte["admin_id"]
    magasin_id = str(magasin_id or "")
    if not _ID.fullmatch(magasin_id) or magasin_id == local or not db.tables.magasin.find_one({"_id": ObjectId(magasin_id)}):
        return {"error": "Magasin en ligne introuvable sur cet ordinateur."}, 409
    admins = [u for u in db.tables.users.find({"magasin_id": ObjectId(magasin_id), "role": "admin"}) if not u.get("deleted_at")]
    if not admins:
        return {"error": "Administrateur du magasin en ligne introuvable."}, 409
    admins.sort(key=lambda u: (not u.get("is_active"), str(u.get("created_at") or "")))

    remplacer = {local: magasin_id, admin_local: str(admins[0]["_id"])}
    with db.connection(write=True) as connexion:
        _fusionner_fiches(connexion, local, magasin_id, remplacer)
        _distinguer_articles(connexion, local, magasin_id)
        # Ce que seul le serveur décide (abonnement, comptes…) vient déjà de lui.
        for nom, regle in SYNC_TABLES.items():
            if regle["direction"] == PULL and not regle.get("global") and "magasin_id" in tables[nom].c:
                connexion.execute(tables[nom].delete().where(tables[nom].c.magasin_id == local))
        connexion.execute(tables["magasin"].delete().where(tables["magasin"].c._id == local))
        lignes = sum(_remplacer_ids(connexion, table, remplacer) for table in tables.values())
    return {"relie": True, "lignes": lignes}, 200


def _fusionner_fiches(connexion, local, magasin_id, remplacer):
    from models.client_model import est_nom_client_par_defaut

    def fusionner(nom, cle_de):
        table = tables[nom]
        lignes = connexion.execute(table.select().where(table.c.magasin_id.in_([local, magasin_id]),
                                                        table.c.deleted_at.is_(None))).mappings().all()
        en_ligne = {}
        for ligne in lignes:
            if ligne["magasin_id"] == magasin_id and cle_de(ligne):
                en_ligne.setdefault(cle_de(ligne), ligne["_id"])
        for ligne in lignes:
            cible = en_ligne.get(cle_de(ligne)) if ligne["magasin_id"] == local else None
            if cible:
                remplacer[ligne["_id"]] = cible
                connexion.execute(table.delete().where(table.c._id == ligne["_id"]))

    for nom, champ in _FUSION_PAR_NOM.items():
        fusionner(nom, lambda ligne, champ=champ: _cle_nom(ligne[champ]))
    # Client de passage : un seul par magasin. Deux vrais clients du même nom restent deux clients.
    fusionner("clients", lambda ligne: "passage" if est_nom_client_par_defaut(ligne["nom"]) else "")


def _distinguer_articles(connexion, local, magasin_id):
    """Un article déjà présent en ligne garde les deux fiches : la locale est renommée."""
    table = tables["produits"]
    lignes = connexion.execute(table.select().where(table.c.magasin_id.in_([local, magasin_id]),
                                                    table.c.deleted_at.is_(None))).mappings().all()
    noms = {_cle_nom(ligne["nom"]) for ligne in lignes if ligne["magasin_id"] == magasin_id}
    codes = {ligne["code_barre"] for ligne in lignes if ligne["magasin_id"] == magasin_id and ligne["code_barre"]}
    pris = noms | {_cle_nom(ligne["nom"]) for ligne in lignes}
    for ligne in lignes:
        if ligne["magasin_id"] != local:
            continue
        changements = {}
        if _cle_nom(ligne["nom"]) in noms:
            numero, nom = 1, f"{ligne['nom']} (ordinateur)"
            while _cle_nom(nom) in pris:
                numero += 1
                nom = f"{ligne['nom']} (ordinateur {numero})"
            pris.add(_cle_nom(nom))
            changements["nom"] = nom
        if ligne["code_barre"] in codes:  # un code-barre désigne un seul article
            changements["code_barre"] = None
        if changements:
            connexion.execute(table.update().where(table.c._id == ligne["_id"]).values(**changements))


def _remplacer_ids(connexion, table, remplacer):
    """Remplace les identifiants dans toutes les colonnes texte et JSON de la table.

    Les identifiants (24 caractères hexadécimaux) sont uniques : on les remplace
    dans le texte stocké, y compris dans les lignes de vente et les historiques.
    ``updated_at`` ne change pas : les lignes locales, jamais envoyées, partent
    à la prochaine synchronisation.
    """
    nom = table.name.replace('"', '""')
    modifiees = 0
    lignes = connexion.execute(text(f'SELECT rowid AS _rowid, * FROM "{nom}"')).mappings().all()
    for ligne in lignes:
        valeurs = {}
        for colonne in table.columns:
            valeur = ligne[colonne.name]
            if isinstance(valeur, str) and len(valeur) >= 24:
                nouvelle = _ID.sub(lambda m: remplacer.get(m.group(), m.group()), valeur)
                if nouvelle != valeur:
                    valeurs[colonne.name] = nouvelle
        if valeurs:
            noms = list(valeurs)
            affectations = ", ".join(f'"{c}" = :v{i}' for i, c in enumerate(noms))
            connexion.execute(text(f'UPDATE "{nom}" SET {affectations} WHERE rowid = :ligne'),
                              {"ligne": ligne["_rowid"], **{f"v{i}": valeurs[c] for i, c in enumerate(noms)}})
            modifiees += 1
    return modifiees
