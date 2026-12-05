"""Comparaison des noms saisis (articles, fournisseurs…) pour détecter un doublon.

« Riz 25 kg », « RIZ 25 KG » et «  Riz  25 kg  » désignent le même article :
la comparaison ignore la casse et les espaces en trop (les accents comptent :
« Café » et « Cafe » restent différents, comme l'utilisateur les a tapés).
"""
import re


def nettoyer_nom(nom):
    """Nom tel qu'on l'enregistre : espaces de début et fin retirés, espaces multiples réduits."""
    return re.sub(r"\s+", " ", str(nom or "")).strip()


def cle_nom(nom):
    """Clé de comparaison : nom nettoyé, sans distinction de casse."""
    return nettoyer_nom(nom).casefold()
