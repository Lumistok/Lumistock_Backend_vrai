"""Tables de facturation Lumistok : plans, abonnements, crédit, recharges, factures.

Les montants sont des entiers en « micros » de dollar (1 USD = 1 000 000), sans
aucun flottant : colonnes BIGINT (un entier 32 bits ne tient que 2 147 USD).
Les noms de champs sont choisis pour ne pas entrer en collision avec les
ensembles de types de ``schema.py`` (tout champ qui finit par ``_id`` est une
référence de 24 caractères, par exemple).

Clés primaires déterministes :
- ``subscriptions`` et ``credit_accounts`` : ``_id`` = identifiant du magasin
  (une seule ligne par magasin, garantie par la clé primaire) ;
- ``invoice_counters`` : ``_id`` dérivé de l'année (un compteur par année) ;
- ``plans`` : ``_id`` dérivé du code du plan.
"""
import hashlib

from bson import ObjectId

BILLING_FIELDS = {
    # Catalogue des offres (modifiable par le staff).
    "plans": (
        "code name description price_monthly_micros price_yearly_micros max_caissiers "
        "priority_support sort_order trial_days active"
    ),
    # Un abonnement par magasin ; le profil de facturation y est conservé.
    "subscriptions": (
        "magasin_id plan_code period status auto_renew cancel_at_period_end current_period_start "
        "current_period_end canceled_at trial_started_at past_due_since anchor_day period_price_micros "
        "last_billing_email_at reminders_sent billing_profile"
    ),
    # Solde de crédit du magasin (verrouillé avec la ligne du magasin à chaque écriture).
    "credit_accounts": "magasin_id solde_micros",
    # Journal du crédit : une ligne par mouvement, jamais modifiée.
    "credit_ledger": "magasin_id type montant_micros solde_apres_micros ledger_ref description created_by meta",
    # Recharges de crédit payées par CamerPay.
    "topups": (
        "magasin_id merchant_ref amount_usd_micros amount_xaf rate_micros status provider_uuid pay_url "
        "provider_status provider_amount provider_currency payment_method failure_reason created_by "
        "customer_email paid_at credited_at last_checked_at review_reason"
    ),
    # Factures d'abonnement (abonnement, mise à niveau, renouvellement).
    "invoices": (
        "magasin_id invoice_number kind plan_code period lines amount_micros amount_xaf rate_micros "
        "status issued_at period_start period_end billing_snapshot ledger_ref"
    ),
    # Compteur de numéros de facture, une ligne par année.
    "invoice_counters": "year last_seq",
}

JSON_FIELDS = set("lines billing_snapshot meta reminders_sent billing_profile".split())
BOOL_FIELDS = set("auto_renew cancel_at_period_end priority_support".split())
INT_FIELDS = set("max_caissiers sort_order trial_days anchor_day year last_seq".split())
# Entiers 64 bits : tous les champs en micros, plus les montants en francs.
BIGINT_FIELDS = set("amount_xaf".split())
DATE_FIELDS = set(
    "current_period_start current_period_end canceled_at trial_started_at past_due_since "
    "last_billing_email_at issued_at period_start period_end paid_at credited_at last_checked_at".split()
)
INDEX_FIELDS = set("code plan_code ledger_ref merchant_ref invoice_number provider_uuid".split())

# (table, colonne) : valeurs uniques, dernier rempart contre un doublon.
UNIQUES = [
    ("plans", "code"),
    ("topups", "merchant_ref"),
    ("invoices", "invoice_number"),
    ("credit_ledger", "ledger_ref"),
    ("invoice_counters", "year"),
]

# Les quatre offres de départ. Prix en micros ; l'annuel = 12 x mensuel - 10 %.
PLANS_PAR_DEFAUT = [
    {"code": "trial", "name": "Essai gratuit", "description": "30 jours, toutes les fonctions",
     "price_monthly_micros": 0, "price_yearly_micros": 0, "max_caissiers": 10,
     "priority_support": False, "sort_order": 0, "trial_days": 30, "active": True},
    {"code": "starter", "name": "Lumistok Starter", "description": "Pour démarrer",
     "price_monthly_micros": 7_990_000, "price_yearly_micros": 7_990_000 * 12 * 9 // 10,
     "max_caissiers": 1, "priority_support": False, "sort_order": 1, "trial_days": 0, "active": True},
    {"code": "pro", "name": "Lumistok Pro", "description": "Pour développer son commerce",
     "price_monthly_micros": 16_990_000, "price_yearly_micros": 16_990_000 * 12 * 9 // 10,
     "max_caissiers": 5, "priority_support": False, "sort_order": 2, "trial_days": 0, "active": True},
    {"code": "gold", "name": "Lumistok Gold", "description": "Pour les grands magasins, avec support prioritaire",
     "price_monthly_micros": 39_000_000, "price_yearly_micros": 39_000_000 * 12 * 9 // 10,
     "max_caissiers": 10, "priority_support": True, "sort_order": 3, "trial_days": 0, "active": True},
]


# Anciens noms par défaut : renommés au démarrage et à la migration, seulement
# si le staff ne les a pas changés (un nom personnalisé n'est jamais écrasé).
ANCIENS_NOMS_PLANS = {
    "starter": ("Lumi Starter", "Lumistok Starter"),
    "pro": ("Lumi Pro", "Lumistok Pro"),
    "gold": ("Lumi Gold", "Lumistok Gold"),
}


def id_plan(code):
    """Identifiant stable d'un plan : le même dans toutes les bases."""
    return ObjectId(hashlib.sha1(f"lumistok-plan:{code}".encode()).hexdigest()[:24])


def id_compteur(annee):
    """Identifiant du compteur de factures d'une année."""
    return ObjectId(f"{int(annee):024x}")
