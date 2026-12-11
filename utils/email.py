# utils/email.py
"""Emails transactionnels.

Règle de sécurité : aucun mot de passe n'est jamais envoyé par email. Un compte
créé (magasin, admin, manager, gérant, staff) reçoit un lien d'invitation à
usage unique pour choisir lui-même son mot de passe ; un mot de passe oublié ou
réinitialisé par un administrateur reçoit un lien de réinitialisation.
"""
import os
import smtplib
import threading
import time
from datetime import datetime
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from functools import lru_cache

from flask import current_app, render_template
from markupsafe import Markup
from utils.heure import maintenant as heure_magasin


# Valeurs d'exemple du .env : à remplacer par le vrai mot de passe d'application.
_MOTS_DE_PASSE_EXEMPLE = {"", "TON_MOT_DE_PASSE_APPLICATION", "votre_mot_de_passe", "changeme",
                          "mot-de-passe-application", "mot-de-passe-de-la-boite"}


def _envoyer(msg, to_email):
    """Envoie un message SMTP. Retourne True si l'email est parti."""
    if current_app.config.get("LUMISTOK_LOCAL"):
        # Lumistok Desktop : aucun email depuis l'ordinateur (le serveur s'en charge).
        current_app.logger.info("Email non envoyé à %s : backend local de Lumistok Desktop.", to_email)
        return False
    mot_de_passe = (current_app.config.get("EMAIL_HOST_PASSWORD") or "").strip()
    if mot_de_passe in _MOTS_DE_PASSE_EXEMPLE:
        current_app.logger.error(
            "Email non envoyé à %s : EMAIL_HOST_PASSWORD n'est pas renseigné dans backend/.env "
            "(mot de passe de la boîte mail de l'expéditeur).",
            to_email)
        return False
    try:
        # Délai maximum : un serveur mail injoignable ne bloque pas la requête.
        cfg = current_app.config
        # Port 465 : connexion chiffrée dès l'ouverture (SSL) ; port 587 : STARTTLS.
        if cfg.get("EMAIL_USE_SSL"):
            connexion = smtplib.SMTP_SSL(cfg["EMAIL_HOST"], cfg["EMAIL_PORT"], timeout=15)
        else:
            connexion = smtplib.SMTP(cfg["EMAIL_HOST"], cfg["EMAIL_PORT"], timeout=15)
        with connexion as server:
            if not cfg.get("EMAIL_USE_SSL") and cfg.get("EMAIL_USE_TLS"):
                server.starttls()
            server.login(current_app.config["EMAIL_HOST_USER"], current_app.config["EMAIL_HOST_PASSWORD"])
            server.send_message(msg)
        current_app.logger.info("Email envoyé à %s", to_email)
        return True
    except smtplib.SMTPAuthenticationError as e:
        current_app.logger.error(
            "Email non envoyé à %s : identifiants refusés par le serveur mail (%s). Vérifiez "
            "EMAIL_HOST_USER (adresse complète) et EMAIL_HOST_PASSWORD dans backend/.env.",
            to_email, e)
        return False
    except Exception as e:
        current_app.logger.error("Erreur d'envoi de mail à %s : %s", to_email, e)
        return False


PAUSES_NOUVEL_ESSAI = (10, 60)  # secondes avant le 2e puis le 3e essai


def envoyer_en_arriere_plan(app, messages):
    """Envoie des emails [(msg, destinataire)] dans un fil à part : la requête n'attend pas le serveur mail.

    Une coupure réseau passagère (Wi-Fi qui se reconnecte, DNS indisponible :
    « Name or service not known ») ne fait pas perdre l'email : chaque envoi
    est réessayé deux fois avant d'abandonner. En test, tout est synchrone.
    """
    def tache():
        with app.app_context():
            for msg, destinataire in messages:
                if _envoyer(msg, destinataire):
                    continue
                for pause in PAUSES_NOUVEL_ESSAI:
                    if not app.config.get("TESTING"):
                        time.sleep(pause)
                    app.logger.info("Nouvel essai d'envoi de l'email à %s", destinataire)
                    if _envoyer(msg, destinataire):
                        break
                else:
                    app.logger.error("Email non envoyé à %s après %d essais.", destinataire, 1 + len(PAUSES_NOUVEL_ESSAI))

    if app.config.get("TESTING"):
        tache()
    else:
        threading.Thread(target=tache, daemon=True).start()


def lien_frontend(chemin):
    """URL absolue d'une page du frontend (FRONTEND_URL dans le .env)."""
    base = (current_app.config.get("FRONTEND_URL") or "").rstrip("/")
    return f"{base}/{chemin.lstrip('/')}"


# --------------------------------------------------------------------------- gabarit commun
# Tous les emails passent par templates/email/base.html : logo Lumistok en tête,
# réseaux sociaux en pied de page, couleur purple-950 (#3b0764) de l'application.

# Réseaux sociaux du pied de page : MÊMES LIENS que RESEAUX dans
# frontend/src/Modules/Public/contenu.ts (liens fictifs pour l'instant, à
# remplacer par les vraies pages). Chaîne vide = réseau masqué.
RESEAUX = {
    "facebook": "https://www.facebook.com/lumistock",
    "instagram": "https://www.instagram.com/lumistock",
    "tiktok": "https://www.tiktok.com/@lumistock",
    "youtube": "https://www.youtube.com/@lumistock",
    "linkedin": "https://www.linkedin.com/company/lumistock",
    "whatsapp": "https://wa.me/237695683485",
    "x": "https://x.com/lumistock",
}
NOMS_RESEAUX = {
    "facebook": "Facebook", "instagram": "Instagram", "tiktok": "TikTok", "youtube": "YouTube",
    "linkedin": "LinkedIn", "whatsapp": "WhatsApp", "x": "X",
}

# Images jointes aux emails (static/email/) : le logo vient de
# frontend/src/assets/logo-lumistok.png ; les icônes (rond #3b0764, logo blanc,
# 64×64 affichées en 32×32) sont celles du pied de page du site public.
_LOGO = ("logo-lumistok", "logo-lumistok.png")


@lru_cache(maxsize=None)
def _image(nom_fichier):
    dossier = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "email")
    with open(os.path.join(dossier, nom_fichier), "rb") as f:
        return f.read()


def _reseaux_affiches():
    return [{"cle": c, "nom": NOMS_RESEAUX[c], "lien": l} for c, l in RESEAUX.items() if l]


def rendre_email(template, **valeurs):
    """Rend un template d'email qui étend email/base.html."""
    site = (current_app.config.get("SITE_URL") or "").rstrip("/") or lien_frontend("")
    return render_template(template, reseaux=_reseaux_affiches(), site=site,
                           annee=heure_magasin().year, **valeurs)


def habiller(contenu_html, titre="Lumistok"):
    """Pose un corps HTML déjà échappé dans le gabarit commun (logo, réseaux)."""
    return rendre_email("email/message.html", contenu=Markup(contenu_html), titre=titre)


def message_email(sujet, destinataire, texte, html=None, reply_to=None):
    """Construit l'email : texte brut + HTML, avec le logo et les icônes joints
    en images « cid: » (affichées même si le serveur n'a pas d'adresse publique).

    Structure : multipart/related [ multipart/alternative [texte, html], images ].
    """
    alternative = MIMEMultipart("alternative")
    alternative.attach(MIMEText(texte, "plain", "utf-8"))
    if html:
        alternative.attach(MIMEText(html, "html", "utf-8"))

    images = [_LOGO] + [(f"reseau-{r['cle']}", f"reseaux/{r['cle']}.png") for r in _reseaux_affiches()]
    images = [(cid, f) for cid, f in images if html and f"cid:{cid}" in html]
    if images:
        msg = MIMEMultipart("related")
        msg.attach(alternative)
        for cid, fichier in images:
            try:
                img = MIMEImage(_image(fichier), "png")
            except OSError as e:
                current_app.logger.error("Image d'email introuvable (%s) : %s", fichier, e)
                continue
            img.add_header("Content-ID", f"<{cid}>")
            img.add_header("Content-Disposition", "inline", filename=os.path.basename(fichier))
            msg.attach(img)
    else:
        msg = alternative

    msg["Subject"] = sujet
    msg["From"] = current_app.config.get("MAIL_SENDER")
    msg["To"] = destinataire
    if reply_to:
        msg["Reply-To"] = reply_to
    return msg


# Textes des deux types de lien.
_LIENS = {
    "invitation": {
        "sujet": "Activez votre compte Lumistok",
        "titre": "Bienvenue sur Lumistok",
        "introduction": "Un compte {role} a été créé pour vous{magasin}. "
                        "Cliquez sur le bouton ci-dessous pour créer votre mot de passe et accéder à votre espace.",
        "bouton": "Créer mon mot de passe",
    },
    "reset": {
        "sujet": "Réinitialisation de votre mot de passe - Lumistok",
        "titre": "Réinitialisation du mot de passe",
        "introduction": "Une réinitialisation de votre mot de passe a été demandée. "
                        "Cliquez sur le bouton ci-dessous pour créer votre nouveau mot de passe.",
        "bouton": "Créer mon mot de passe",
    },
}

ROLES_AFFICHES = {
    "staff": "staff", "admin": "administrateur", "manager": "manager",
    "gerant": "gérant", "livreur": "gérant",
}


def send_lien_compte_email(to_email, type_lien, token, prenom="", role="", magasin="", duree="24 heures"):
    """Envoie un lien d'invitation ou de réinitialisation (jamais de mot de passe).

    :param type_lien: "invitation" ou "reset"
    :return: True si l'email est parti, False sinon.
    """
    textes = _LIENS[type_lien]
    chemin = "definir-mot-de-passe" if type_lien == "invitation" else "resetpassword"
    lien = lien_frontend(f"{chemin}/{token}")
    introduction = textes["introduction"].format(
        role=ROLES_AFFICHES.get(role, role or "utilisateur"),
        magasin=f" dans le magasin « {magasin} »" if magasin else "",
    )
    valeurs = {
        "titre": textes["titre"], "prenom": prenom or "", "introduction": introduction,
        "lien": lien, "bouton": textes["bouton"], "duree": duree,
    }
    try:
        html_content = rendre_email("email/lien_compte_email.html", **valeurs)
    except Exception as e:
        current_app.logger.error("Erreur de rendu du template de lien : %s", e)
        html_content = None

    plain_text = (
        f"Bonjour {prenom},\n\n{introduction}\n\n{lien}\n\n"
        f"Ce lien est personnel, ne fonctionne qu'une seule fois et expire dans {duree}.\n"
        "Si vous n'êtes pas à l'origine de cette demande, ignorez cet email.\n\n"
        "L’équipe Lumistok."
    )
    return _envoyer(message_email(textes["sujet"], to_email, plain_text, html_content), to_email)


# Email pour informer que l'inscription est en attente
def send_registration_pending_email(to_email, store_name):
    try:
        html_content = rendre_email("email/registration_pending_email.html",
                                    titre="Inscription en attente", store_name=store_name)
    except Exception as e:
        current_app.logger.error("Erreur de rendu du template d'attente : %s", e)
        html_content = None  # le texte brut suffit

    plain_text = f"""
    Bonjour 👋,

    Bonne nouvelle ! Votre magasin "{store_name}" a été créé avec succès sur notre plateforme.

    Votre compte est actuellement en attente d'analyse par notre équipe staff.
    Vous recevrez un nouvel e-mail dès que votre accès sera validé et activé.

    Merci de votre patience.

    L’équipe Lumistok.
    """

    return _envoyer(message_email("Inscription en attente de validation - Lumistok", to_email,
                                  plain_text, html_content), to_email)
