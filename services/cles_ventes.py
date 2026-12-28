"""Une vente envoyée deux fois n'est enregistrée qu'une fois.

Quand la connexion se coupe après l'enregistrement, l'écran de vente ne reçoit
pas la réponse et le vendeur valide de nouveau. Les écrans joignent donc une
clé tirée au hasard pour chaque panier (``cle_vente``) : la première vente la
prend, un nouvel envoi reçoit cette même vente.

La clé est facultative : sans elle, rien ne change (versions déjà installées).
La ligne est écrite dans la transaction de la vente. Une vente refusée ne garde
donc pas sa clé, et deux envois simultanés passent l'un après l'autre.
"""

import hashlib
import json
import re
from datetime import datetime

from bson import ObjectId

from database.codec import to_row
from database.schema import tables
from extensions import db

CHAMP = "cle_vente"
FORMAT = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
# Ce qui fait la vente : une date ou un champ d'affichage peut varier d'un envoi à l'autre.
CONTENU = ("produits", "client_id", "paiements", "montant_paye", "statut_paiement", "reductions", "appliquer_tva", "ristourne")

MESSAGE_CLE = "Clé de vente invalide."
MESSAGE_DIFFERENTE = ("Ce panier a déjà été enregistré avec un contenu différent. "
                      "Vérifiez cette vente dans la liste avant de recommencer.")

MESSAGE_ANNULEE = "Cette vente a déjà été enregistrée, puis annulée."


def _empreinte(data):
    contenu = {champ: data[champ] for champ in CONTENU if data.get(champ) not in (None, "", [])}
    return hashlib.sha256(json.dumps(contenu, sort_keys=True, default=str).encode()).hexdigest()


def _reserver(identifiant, document):
    """Pose la clé ; False si elle est déjà prise (attend la fin d'un envoi en cours)."""
    table = tables["cles_ventes"]
    with db.connection(write=True) as connection:
        resultat = connection.execute(
            table.insert()
            .prefix_with("IGNORE", dialect="mysql").prefix_with("IGNORE", dialect="mariadb")
            .prefix_with("OR IGNORE", dialect="sqlite")
            .values(**to_row(table, {**document, "_id": ObjectId(identifiant)})))
        return resultat.rowcount == 1


def enregistrer_une_fois(data, vendeur_id, magasin_id, creer):
    """Appelle ``creer()`` → (réponse, statut), sauf si cette vente existe déjà.

    ``cle_vente`` est retirée de ``data`` dans tous les cas : les schémas de
    vente ne la connaissent pas.
    """
    cle = data.pop(CHAMP, None)
    if cle is None:
        return creer()
    if not isinstance(cle, str) or not FORMAT.match(cle):
        return {"error": MESSAGE_CLE}, 400

    # Propre au vendeur et au magasin : la clé d'un autre ne donne accès à rien.
    identifiant = hashlib.sha256(f"{magasin_id}:{vendeur_id}:{cle}".encode()).hexdigest()[:24]
    empreinte = _empreinte(data)
    with db.transaction():
        if not _reserver(identifiant, {"magasin_id": ObjectId(str(magasin_id)), "user_id": ObjectId(str(vendeur_id)),
                                       "empreinte": empreinte, "created_at": datetime.utcnow()}):
            connue = db.tables.cles_ventes.find_one({"_id": ObjectId(identifiant)}) or {}
            if not connue.get("vente_id") or connue.get("empreinte") != empreinte:
                return {"error": MESSAGE_DIFFERENTE, "deja_enregistree": True}, 409
            vente = db.tables.livraisons.find_one({"_id": ObjectId(str(connue["vente_id"]))})
            if not vente or vente.get("deleted_at"):
                return {"error": MESSAGE_ANNULEE, "deja_enregistree": True}, 409
            return {"message": "Vente déjà enregistrée", "livraison_id": str(connue["vente_id"]), "deja_enregistree": True}, 201

        reponse, statut = creer()
        if statut == 201:
            db.tables.cles_ventes.update_one(
                {"_id": ObjectId(identifiant)}, {"$set": {"vente_id": str(reponse["livraison_id"])}})
        else:
            db.tables.cles_ventes.delete_one({"_id": ObjectId(identifiant)})
        return reponse, statut
