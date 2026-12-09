"""Emails de facturation Lumistok (français, gabarit commun de utils/email.py).

Au plus quatre sortes, jamais à l'achat : rappel 3 jours avant le
renouvellement (seulement si le crédit est insuffisant), échec du
renouvellement, dernier rappel au jour 2 du délai de grâce, expiration.
La règle « un email de facturation par magasin et par 24 heures » est
appliquée par billing_renouvellement.py avant l'appel à ``envoyer``.
"""
from html import escape

from flask import current_app

from extensions import db
from services.billing_core import EMAIL_RE, journal, libelle_usd

SUJETS = {
    "pre": "Votre abonnement Lumistok se renouvelle bientôt",
    "failed": "Le renouvellement de votre abonnement Lumistok a échoué",
    "last": "Dernier rappel : votre abonnement Lumistok va expirer",
    "expired": "Votre abonnement Lumistok a expiré",
}


def destinataire(magasin_id):
    """Adresse de facturation saisie par le client, sinon un administrateur du magasin, sinon l'email du magasin."""
    from bson import ObjectId

    abonnement = db.tables.subscriptions.find_one({"_id": ObjectId(str(magasin_id))}) or {}
    saisi = (abonnement.get("billing_profile") or {}).get("billing_email") or ""
    if EMAIL_RE.match(saisi):
        return saisi

    for utilisateur in db.tables.users.find({"magasin_id": ObjectId(str(magasin_id))}):
        if utilisateur.get("role") == "admin" and utilisateur.get("is_active") and EMAIL_RE.match(utilisateur.get("email") or ""):
            return utilisateur["email"]
    magasin = db.tables.magasin.find_one({"_id": ObjectId(str(magasin_id))}) or {}
    return magasin.get("email") if EMAIL_RE.match(magasin.get("email") or "") else None


def _corps(genre, c):
    plan, prix, solde = c["plan_name"], libelle_usd(c["price_micros"]), libelle_usd(c["balance_micros"])
    manque = libelle_usd(max(0, c["price_micros"] - c["balance_micros"]))
    date = c["period_end"].strftime("%d/%m/%Y")
    fin_grace = c["grace_end"].strftime("%d/%m/%Y")
    if genre == "pre":
        return ("Renouvellement à venir",
                [f"Votre abonnement <strong>{escape(plan)}</strong> se renouvelle le {date} pour {prix}.",
                 f"Votre crédit actuel est de {solde} : il manque {manque}. Rechargez-le avant cette date "
                 "pour éviter toute interruption."])
    if genre == "failed":
        return ("Renouvellement impossible",
                [f"Nous n'avons pas pu renouveler votre abonnement <strong>{escape(plan)}</strong> ({prix}) : "
                 f"votre crédit ({solde}) est insuffisant.",
                 f"Rechargez votre crédit : nous réessayons automatiquement jusqu'au {fin_grace}."])
    if genre == "last":
        return ("Dernier rappel",
                [f"Votre abonnement <strong>{escape(plan)}</strong> n'est toujours pas renouvelé ({prix}, crédit {solde}).",
                 f"Sans recharge, il expirera le {fin_grace}."])
    return ("Abonnement expiré",
            [f"Votre abonnement <strong>{escape(plan)}</strong> a expiré. Vos données sont conservées.",
             "Vous pouvez souscrire à nouveau un plan à tout moment depuis votre espace."])


def construire(genre, c):
    """Message (texte brut et HTML) de la sorte ``genre`` pour le contexte ``c``."""
    from utils.email import habiller, lien_frontend, message_email

    titre, paragraphes = _corps(genre, c)
    chemin = "dashboard/billing" if genre == "expired" else "dashboard/billing/credit"
    bouton = "Voir mon abonnement" if genre == "expired" else "Recharger mon crédit"
    lien = lien_frontend(chemin)
    sujet = SUJETS[genre]
    plain = "\n\n".join([f"Bonjour {c['store_name']},", *[_sans_balises(p) for p in paragraphes],
                         f"{bouton} : {lien}", "L'équipe Lumistok."])
    html = (f'<h1 style="margin:0 0 18px;font-family:Arial,sans-serif;font-size:22px;line-height:28px;color:#0F172A">{escape(titre)}</h1>'
            f'<p style="margin:0 0 14px">Bonjour {escape(c["store_name"])},</p>'
            + "".join(f'<p style="margin:0 0 14px">{p}</p>' for p in paragraphes)
            + '<table cellspacing="0" cellpadding="0" role="presentation" style="border-collapse:collapse;margin:28px 0 8px"><tr>'
              '<td bgcolor="#3b0764" style="border-radius:10px;background-color:#3b0764">'
              f'<a href="{escape(lien)}" target="_blank" style="display:inline-block;padding:13px 26px;font-family:Arial,sans-serif;'
              f'font-size:16px;font-weight:bold;color:#ffffff;text-decoration:none;border-radius:10px">{escape(bouton)}</a>'
              '</td></tr></table>')
    return message_email(sujet, c["to"], plain, habiller(html, sujet)), c["to"]


def _sans_balises(texte):
    return texte.replace("<strong>", "").replace("</strong>", "")


def envoyer(genre, contexte):
    """Envoie un email de facturation en arrière-plan ; ne lève jamais."""
    try:
        from utils.email import envoyer_en_arriere_plan

        if not contexte.get("to"):
            journal.info("Email de facturation %s sans destinataire", genre)
            return False
        envoyer_en_arriere_plan(current_app._get_current_object(), [construire(genre, contexte)])
        return True
    except Exception:
        journal.warning("Email de facturation %s non envoyé", genre, exc_info=True)
        return False
