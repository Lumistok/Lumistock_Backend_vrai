"""Réglages qui dépendent du pays du magasin : monnaie, indicatif téléphonique
et fuseau horaire.

Un magasin peut enregistrer sa ``devise`` et son ``fuseau_horaire`` ; sinon on
les déduit de son pays (``country_code``, ou nom du pays). Sans pays connu, on
garde le comportement historique (Cameroun : franc CFA, +237, Africa/Douala).
"""
import unicodedata

DEVISE_PAR_DEFAUT = "XAF"
INDICATIF_PAR_DEFAUT = "+237"

# Pays (ISO 3166-1 alpha-2) -> (devise ISO 4217, indicatif, fuseau horaire IANA).
PAYS = {
    # CEMAC (franc CFA d'Afrique centrale)
    "CM": ("XAF", "+237", "Africa/Douala"), "GA": ("XAF", "+241", "Africa/Libreville"),
    "CG": ("XAF", "+242", "Africa/Brazzaville"), "TD": ("XAF", "+235", "Africa/Ndjamena"),
    "CF": ("XAF", "+236", "Africa/Bangui"), "GQ": ("XAF", "+240", "Africa/Malabo"),
    # UEMOA (franc CFA d'Afrique de l'Ouest)
    "CI": ("XOF", "+225", "Africa/Abidjan"), "SN": ("XOF", "+221", "Africa/Dakar"),
    "BJ": ("XOF", "+229", "Africa/Porto-Novo"), "BF": ("XOF", "+226", "Africa/Ouagadougou"),
    "ML": ("XOF", "+223", "Africa/Bamako"), "NE": ("XOF", "+227", "Africa/Niamey"),
    "TG": ("XOF", "+228", "Africa/Lome"), "GW": ("XOF", "+245", "Africa/Bissau"),
    # Reste de l'Afrique
    "GN": ("GNF", "+224", "Africa/Conakry"), "NG": ("NGN", "+234", "Africa/Lagos"),
    "GH": ("GHS", "+233", "Africa/Accra"), "KE": ("KES", "+254", "Africa/Nairobi"),
    "MA": ("MAD", "+212", "Africa/Casablanca"), "TN": ("TND", "+216", "Africa/Tunis"),
    "DZ": ("DZD", "+213", "Africa/Algiers"), "EG": ("EGP", "+20", "Africa/Cairo"),
    "CD": ("CDF", "+243", "Africa/Kinshasa"), "RW": ("RWF", "+250", "Africa/Kigali"),
    "BI": ("BIF", "+257", "Africa/Bujumbura"), "MG": ("MGA", "+261", "Indian/Antananarivo"),
    "ZA": ("ZAR", "+27", "Africa/Johannesburg"), "MU": ("MUR", "+230", "Indian/Mauritius"),
    "MR": ("MRU", "+222", "Africa/Nouakchott"), "DJ": ("DJF", "+253", "Africa/Djibouti"),
    "KM": ("KMF", "+269", "Indian/Comoro"), "CV": ("CVE", "+238", "Atlantic/Cape_Verde"),
    "ET": ("ETB", "+251", "Africa/Addis_Ababa"), "TZ": ("TZS", "+255", "Africa/Dar_es_Salaam"),
    "UG": ("UGX", "+256", "Africa/Kampala"), "AO": ("AOA", "+244", "Africa/Luanda"),
    "MZ": ("MZN", "+258", "Africa/Maputo"), "ZM": ("ZMW", "+260", "Africa/Lusaka"),
    "ZW": ("ZWL", "+263", "Africa/Harare"), "SL": ("SLE", "+232", "Africa/Freetown"),
    "GM": ("GMD", "+220", "Africa/Banjul"),
    # Europe
    "FR": ("EUR", "+33", "Europe/Paris"), "BE": ("EUR", "+32", "Europe/Brussels"),
    "LU": ("EUR", "+352", "Europe/Luxembourg"), "CH": ("CHF", "+41", "Europe/Zurich"),
    "DE": ("EUR", "+49", "Europe/Berlin"), "ES": ("EUR", "+34", "Europe/Madrid"),
    "IT": ("EUR", "+39", "Europe/Rome"), "PT": ("EUR", "+351", "Europe/Lisbon"),
    "NL": ("EUR", "+31", "Europe/Amsterdam"), "GB": ("GBP", "+44", "Europe/London"),
    "IE": ("EUR", "+353", "Europe/Dublin"), "AT": ("EUR", "+43", "Europe/Vienna"),
    "PL": ("PLN", "+48", "Europe/Warsaw"),
    # Autres
    "CA": ("CAD", "+1", "America/Toronto"), "US": ("USD", "+1", "America/New_York"),
    "CN": ("CNY", "+86", "Asia/Shanghai"), "IN": ("INR", "+91", "Asia/Kolkata"),
    "AE": ("AED", "+971", "Asia/Dubai"), "SA": ("SAR", "+966", "Asia/Riyadh"),
    "TR": ("TRY", "+90", "Europe/Istanbul"),
}

# Pays où le « 0 » du numéro national tombe devant l'indicatif
# (06 12 34 56 78 en France = +33 6 12 34 56 78). En Côte d'Ivoire et au Bénin,
# le 0 fait partie du numéro à 10 chiffres et reste (+225 07 01 02 03 04).
ZERO_CONSERVE = {"CI", "BJ", "IT"}


def _sans_accents(texte):
    return "".join(c for c in unicodedata.normalize("NFD", texte or "") if unicodedata.category(c) != "Mn").lower().strip()


def code_pays(magasin):
    """Code ISO du pays du magasin (country_code, sinon déduit du nom du pays)."""
    from services.tva_service import code_pays as code_du_magasin

    return code_du_magasin(magasin)


def _infos(code):
    """(devise, indicatif, fuseau) du pays : table détaillée, sinon table mondiale."""
    from utils.pays_monde import PAYS_MONDE

    code = str(code or "").upper()
    infos = PAYS.get(code) or PAYS_MONDE.get(code)
    return tuple(v or None for v in infos) if infos else None


def devise_du_pays(code):
    infos = _infos(code)
    return infos[0] if infos else None


def fuseau_du_pays(code):
    infos = _infos(code)
    return infos[2] if infos else None


def indicatif_du_pays(code):
    infos = _infos(code)
    return infos[1] if infos else None


def devise_magasin(magasin):
    """Devise enregistrée du magasin, sinon celle de son pays, sinon le franc CFA."""
    return str((magasin or {}).get("devise") or devise_du_pays(code_pays(magasin)) or DEVISE_PAR_DEFAUT).upper()


def fuseau_magasin(magasin):
    """Fuseau IANA du magasin (enregistré, sinon celui de son pays), ou None."""
    from zoneinfo import ZoneInfo

    for candidat in ((magasin or {}).get("fuseau_horaire"), fuseau_du_pays(code_pays(magasin))):
        if candidat:
            try:
                ZoneInfo(str(candidat))
                return str(candidat)
            except Exception:  # fuseau inconnu : on essaie le suivant
                continue
    return None


def indicatif_magasin(magasin):
    return indicatif_du_pays(code_pays(magasin)) or INDICATIF_PAR_DEFAUT


def numero_international(telephone, code=None):
    """Numéro saisi -> format international « +33612345678 ».

    Un numéro qui commence par « + » (ou « 00 ») est déjà international. Sinon
    il est du pays ``code`` du magasin : on ajoute son indicatif, en retirant le
    0 national quand l'usage du pays le veut. Sans pays connu : Cameroun
    (9 chiffres), comportement historique. Renvoie les chiffres tels quels
    quand le numéro ne ressemble à rien de connu.
    """
    brut = str(telephone or "").strip()
    chiffres = "".join(c for c in brut if c.isdigit())
    if not chiffres:
        return None
    if set(chiffres) == {"0"}:  # numéro fictif du client de passage
        return chiffres
    if brut.startswith("+"):
        return "+" + chiffres
    if chiffres.startswith("00") and len(chiffres) > 8:
        return "+" + chiffres[2:]
    code = str(code or "").upper()
    indicatif = indicatif_du_pays(code)
    if not indicatif or code == "CM":
        if len(chiffres) == 9:
            return "+237" + chiffres
        if len(chiffres) == 12 and chiffres.startswith("237"):
            return "+" + chiffres
        return chiffres
    ind = indicatif[1:]
    if chiffres.startswith(ind) and len(chiffres) > len(ind) + 6:
        return "+" + chiffres
    if chiffres.startswith("0") and code not in ZERO_CONSERVE:
        chiffres = chiffres[1:]
    if len(chiffres) < 6:
        return chiffres
    return indicatif + chiffres


def pays_courant():
    """Code pays du magasin courant (requête ou tâche de fond), ou ""."""
    from utils.heure import magasin_courant

    return code_pays(magasin_courant())
