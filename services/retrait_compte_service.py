"""Retrait d'argent du compte d'un client, validé par un code envoyé à l'administrateur.

1. Le vendeur (admin ou manager autorisé) demande le retrait : montant, moyen
   de paiement et motif (facultatif). Un code à 4 chiffres est envoyé par email
   aux administrateurs du magasin — jamais affiché dans l'application, ni dans
   les notifications (visibles par toute l'équipe).
2. L'administrateur donne le code ; le retrait n'a lieu qu'avec ce code, dans
   les 10 minutes, en 5 essais au plus. Une nouvelle demande remplace l'ancienne.

La demande en cours est gardée sur la fiche du client (``retrait_en_attente``),
le code seulement sous forme d'empreinte.
"""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

from bson import ObjectId
from flask import current_app
from markupsafe import escape

from models.client_model import ClientModel
from models.user_model import UserModel

DUREE_CODE = timedelta(minutes=10)
ESSAIS_MAX = 5


class ErreurRetrait(Exception):
    def __init__(self, message, statut=400):
        super().__init__(message)
        self.message, self.statut = message, statut


def _num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _empreinte(client_id, code):
    cle = str(current_app.config.get("SECRET_KEY") or "").encode()
    return hmac.new(cle, f"{client_id}:{code}".encode(), hashlib.sha256).hexdigest()


def _nom(user):
    return f"{(user or {}).get('first_name', '')} {(user or {}).get('name', '')}".strip() or (user or {}).get("email", "")


def _admins(magasin_id):
    return [u for u in UserModel.get_collection().find(
        {"magasin_id": ObjectId(str(magasin_id)), "role": "admin", "is_active": True}) if u.get("email")]


def _masquer(email):
    nom, _, domaine = str(email).partition("@")
    return f"{nom[:2]}{'•' * max(len(nom) - 2, 1)}@{domaine}"


def envoyer_code(admin, code, client, montant, motif, demandeur, devise="FCFA"):
    """Email du code à un administrateur. Renvoie True s'il est parti (remplacé dans les tests)."""
    from utils.email import _envoyer, habiller, message_email
    m = f"{montant:,.0f}".replace(",", " ")
    lignes = [
        ("Client", client.get("nom") or "Client"), ("Montant à retirer", f"{m} {devise}"),
        ("Demandé par", _nom(demandeur)), ("Motif", motif or "—"),
    ]
    html = (
        f"<p>Bonjour {escape(admin.get('first_name') or '')},</p>"
        "<p>Un retrait d'argent du compte d'un client attend votre accord. Donnez ce code à la personne "
        "qui fait le retrait <b>seulement si vous l'approuvez</b> :</p>"
        f"<p style='font-size:32px;font-weight:800;letter-spacing:10px;color:#3b0764;text-align:center'>{code}</p>"
        "<table style='width:100%;border-collapse:collapse;font-size:14px'>"
        + "".join(f"<tr><td style='padding:4px 0;color:#64748b'>{escape(k)}</td><td style='padding:4px 0'><b>{escape(v)}</b></td></tr>"
                  for k, v in lignes)
        + "</table><p style='color:#64748b;font-size:13px'>Le code est valable 10 minutes et ne sert qu'une fois. "
        "Si vous n'êtes pas au courant de ce retrait, ne donnez pas le code.</p>"
    )
    texte = (f"Code de retrait : {code}\n" + "\n".join(f"{k} : {v}" for k, v in lignes)
             + "\nValable 10 minutes. Ne le donnez que si vous approuvez ce retrait.")
    msg = message_email(f"Code de retrait {code} — {client.get('nom') or 'client'}", admin["email"], texte,
                        habiller(html, titre="Retrait du compte client"))
    return _envoyer(msg, admin["email"])


def demander(client, montant, mode, motif, demandeur):
    """Prépare le retrait et envoie le code aux administrateurs. Renvoie la réponse à afficher."""
    from services.client_service import MODES_COMPTE_CLIENT
    if mode not in MODES_COMPTE_CLIENT:
        raise ErreurRetrait("Moyen de paiement inconnu.")
    if isinstance(montant, bool) or not isinstance(montant, (int, float)) or montant <= 0:
        raise ErreurRetrait("Le montant doit être un nombre positif.")
    solde = _num(client.get("montant_en_caisse"))
    if montant > solde + 1e-9:
        raise ErreurRetrait(f"Solde insuffisant : le client a {solde:,.0f} sur son compte.".replace(",", " "))
    motif = (str(motif or "").strip())[:300]
    admins = _admins(client["magasin_id"])
    if not admins:
        raise ErreurRetrait("Aucun administrateur actif avec un email : le code ne peut pas être envoyé.", 409)

    code = f"{secrets.randbelow(10000):04d}"
    envoyes = [a for a in admins if envoyer_code(a, code, client, montant, motif, demandeur)]
    if not envoyes:
        raise ErreurRetrait("Le code n'a pas pu être envoyé par email à l'administrateur. Vérifiez la configuration "
                            "des emails du serveur, puis réessayez.", 502)
    expire = datetime.utcnow() + DUREE_CODE
    ClientModel.get_collection().update_one({"_id": client["_id"]}, {"$set": {"retrait_en_attente": {
        "empreinte": _empreinte(client["_id"], code), "montant": round(float(montant), 2), "mode": mode,
        "motif": motif or None, "demande_par": str(demandeur["_id"]), "expire_le": expire.isoformat(), "essais": 0,
    }}})
    return {"message": "Code envoyé à l'administrateur. Demandez-lui le code à 4 chiffres pour valider le retrait.",
            "envoye_a": [_masquer(a["email"]) for a in envoyes], "expire_le": expire.isoformat() + "Z",
            "montant": round(float(montant), 2)}


def confirmer(client, code, demandeur):
    """Vérifie le code et retire l'argent du compte (de façon atomique)."""
    from services.client_service import tracer_compte_client
    attente = client.get("retrait_en_attente")
    if not isinstance(attente, dict):
        raise ErreurRetrait("Aucun retrait en attente : demandez d'abord le code.", 409)
    if datetime.fromisoformat(attente["expire_le"]) < datetime.utcnow():
        ClientModel.get_collection().update_one({"_id": client["_id"]}, {"$unset": {"retrait_en_attente": ""}})
        raise ErreurRetrait("Le code a expiré : demandez un nouveau code.", 410)
    if int(attente.get("essais") or 0) >= ESSAIS_MAX:
        raise ErreurRetrait("Trop d'essais : demandez un nouveau code.", 429)
    code = str(code or "").strip()
    if not (len(code) == 4 and code.isdigit()) or not hmac.compare_digest(_empreinte(client["_id"], code), attente["empreinte"]):
        restants = ESSAIS_MAX - int(attente.get("essais") or 0) - 1
        ClientModel.get_collection().update_one(
            {"_id": client["_id"]}, {"$set": {"retrait_en_attente": {**attente, "essais": int(attente.get("essais") or 0) + 1}}})
        raise ErreurRetrait(f"Code incorrect. {max(restants, 0)} essai(s) restant(s).", 400)

    montant = float(attente["montant"])
    # Atomique : jamais sous zéro, même si le solde a changé depuis la demande.
    fait = ClientModel.get_collection().update_one(
        {"_id": client["_id"], "deleted_at": {"$exists": False}, "montant_en_caisse": {"$gte": montant}},
        {"$inc": {"montant_en_caisse": -montant}, "$unset": {"retrait_en_attente": ""}})
    if not fait.modified_count:
        raise ErreurRetrait("Solde insuffisant : le compte du client a changé depuis la demande.", 409)
    tracer_compte_client(client["_id"], -montant, attente.get("mode") or "cash", demandeur["_id"], "retrait")
    if attente.get("motif"):
        # Motif inscrit sur le dernier mouvement (celui qui vient d'être tracé).
        doc = ClientModel.get_collection().find_one({"_id": client["_id"]}) or {}
        mouvements = doc.get("mouvements_compte") or []
        if mouvements:
            mouvements[-1] = {**mouvements[-1], "motif": attente["motif"], "valide_par_code": True}
            ClientModel.get_collection().update_one({"_id": client["_id"]}, {"$set": {"mouvements_compte": mouvements}})
    return {"message": f"Retrait de {montant:,.0f} effectué sur le compte du client.".replace(",", " "),
            "montant": montant, "solde": round(_num(client.get("montant_en_caisse")) - montant, 2)}
