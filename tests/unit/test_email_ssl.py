# Choix de la connexion SMTP : SSL direct (465) ou STARTTLS (587).
from email.mime.text import MIMEText

import pytest

from utils import email as module_email


class FauxServeur:
    instances = []

    def __init__(self, hote, port, timeout=None):
        self.hote, self.port, self.starttls_appele, self.envoye = hote, port, False, False
        FauxServeur.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def starttls(self):
        self.starttls_appele = True

    def login(self, user, password):
        pass

    def send_message(self, msg):
        self.envoye = True


class FauxSSL(FauxServeur):
    pass


@pytest.fixture
def faux_smtp(monkeypatch):
    FauxServeur.instances = []
    monkeypatch.setattr(module_email.smtplib, "SMTP", FauxServeur)
    monkeypatch.setattr(module_email.smtplib, "SMTP_SSL", FauxSSL)


def _config(app, port, ssl=None, tls=True):
    app.config.update(EMAIL_HOST="mail.test", EMAIL_PORT=port, EMAIL_USE_TLS=tls,
                      EMAIL_HOST_USER="no-reply@test", EMAIL_HOST_PASSWORD="un-vrai-mot-de-passe")
    if ssl is None:
        app.config.pop("EMAIL_USE_SSL", None)
    else:
        app.config["EMAIL_USE_SSL"] = ssl


def test_port_465_utilise_ssl_direct(app, faux_smtp):
    _config(app, 465, ssl=True)
    assert module_email._envoyer(MIMEText("x"), "a@test")
    serveur = FauxServeur.instances[-1]
    assert isinstance(serveur, FauxSSL) and serveur.envoye and not serveur.starttls_appele


def test_port_465_ssl_par_defaut(app, faux_smtp):
    _config(app, 465)
    assert module_email._envoyer(MIMEText("x"), "a@test")
    assert isinstance(FauxServeur.instances[-1], FauxSSL)


def test_port_587_utilise_starttls(app, faux_smtp):
    _config(app, 587, ssl=False)
    assert module_email._envoyer(MIMEText("x"), "a@test")
    serveur = FauxServeur.instances[-1]
    assert not isinstance(serveur, FauxSSL) and serveur.starttls_appele and serveur.envoye
