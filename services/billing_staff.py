"""Outils staff de la facturation : liste des abonnements, ajustement de crédit."""
import uuid

from extensions import db
from services import billing_abonnement as abonnements
from services import billing_credit as credit
from services.billing_core import (
    MICROS, CreditInsuffisant, ErreurFacturation, audit, iso, lire_montant_usd, maintenant, oid, usd,
    verrouiller_magasin,
)

STATUTS = ("trial", "active", "past_due", "expired")
MAX_AJUSTEMENT_MICROS = 100_000 * MICROS


def lister_abonnements(statut=None, q=None, page=1, limite=50):
    if statut and statut not in STATUTS:
        raise ErreurFacturation("invalid_status", "Statut inconnu.", 400)
    now = maintenant()
    magasins = {str(m["_id"]): m for m in db.tables.magasin.find({})}
    soldes = {str(c["_id"]): int(c.get("solde_micros") or 0) for c in db.tables.credit_accounts.find({})}
    lignes = []
    avec_abonnement = 0
    for sub in db.tables.subscriptions.find({}):
        magasin = magasins.get(str(sub["_id"]))
        if not magasin:
            continue
        avec_abonnement += 1
        reel = abonnements.etat(sub, now)
        nom = magasin.get("denomination") or ""
        if statut and reel != statut:
            continue
        if q and q.lower() not in f"{nom} {magasin.get('email') or ''}".lower():
            continue
        lignes.append({
            "magasin_id": str(sub["_id"]), "store_name": nom, "store_email": magasin.get("email"),
            **abonnements.vers_json(sub, now), "balance_micros": soldes.get(str(sub["_id"]), 0),
            "balance_usd": usd(soldes.get(str(sub["_id"]), 0)),
        })
    lignes.sort(key=lambda ligne: (ligne["current_period_end"] or "", ligne["store_name"]))
    debut = (page - 1) * limite
    return {"items": lignes[debut:debut + limite], "page": page, "limit": limite, "total": len(lignes),
            "meta": {"stores_total": len(magasins), "stores_without_subscription": len(magasins) - avec_abonnement}}


def ajuster_credit(magasin_id, montant_usd, raison, acteur):
    """Ajoute ou retire du crédit (montant signé). Toujours tracé dans le journal du crédit et l'audit."""
    micros = lire_montant_usd(montant_usd, signe=True)
    if micros == 0 or abs(micros) > MAX_AJUSTEMENT_MICROS:
        raise ErreurFacturation("invalid_amount", "Montant invalide (non nul, 100 000 USD au plus).", 400)
    raison = (raison or "").strip() if isinstance(raison, str) else ""
    if not 3 <= len(raison) <= 500:
        raise ErreurFacturation("reason_required", "Indiquez la raison de l'ajustement (3 à 500 caractères).", 400)
    with db.transaction():
        magasin = verrouiller_magasin(magasin_id)
        try:
            ligne = credit.appliquer(
                magasin_id, "adjustment", micros, ledger_ref=f"LUMISTOK-ADJUST-{uuid.uuid4()}",
                description=f"Ajustement Lumistok : {raison}", created_by=(acteur or {}).get("_id"),
                meta={"reason": raison})
        except CreditInsuffisant as erreur:
            raise ErreurFacturation("balance_would_be_negative", "Le solde ne peut pas devenir négatif.", 409,
                                    balance_micros=erreur.extra["balance_micros"])
    audit("credit.adjustment", acteur=acteur, cible_type="magasin", cible_id=magasin_id, magasin_id=magasin_id,
          details={"amount_micros": micros, "reason": raison, "balance_after_micros": ligne["solde_apres_micros"]})
    return {"magasin_id": str(magasin_id), "store_name": magasin.get("denomination"),
            "balance_micros": ligne["solde_apres_micros"], "balance_usd": usd(ligne["solde_apres_micros"]),
            "entry": credit.ligne_json(ligne), "at": iso(ligne["created_at"])}
