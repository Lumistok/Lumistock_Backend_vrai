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


# --------------------------------------------------------------------------- vue d'ensemble
JOURS_FIN_ESSAI = 7  # un essai qui se termine dans ce délai est « à relancer »
TYPES_REVENU = ("subscribe", "renewal", "upgrade")


def _mois(date):
    return f"{date.year:04d}-{date.month:02d}"


def _mois_precedents(now, nombre):
    """Les ``nombre`` derniers mois (le mois en cours compris), du plus ancien au plus récent."""
    annee, mois = now.year, now.month
    liste = []
    for _ in range(nombre):
        liste.append(f"{annee:04d}-{mois:02d}")
        mois -= 1
        if mois == 0:
            annee, mois = annee - 1, 12
    return liste[::-1]


def vue_abonnements(mois=12):
    """Tableau de bord des abonnements (staff) : revenu récurrent, statuts, forfaits,
    revenus mensuels et essais à relancer. Montants en micros de dollar."""
    from services import billing_plans as plans_service

    now = maintenant()
    mois = max(3, min(24, int(mois)))
    magasins = {str(m["_id"]): m for m in db.tables.magasin.find({}) if m.get("deleted_at") is None}
    catalogue = {p["code"]: p for p in db.tables.plans.find({})}

    statuts = {s: 0 for s in STATUTS}
    resiliations = 0
    forfaits = {}
    mrr = 0
    essais = []
    avec_abonnement = set()
    for sub in db.tables.subscriptions.find({}):
        mid = str(sub["_id"])
        magasin = magasins.get(mid)
        if not magasin:
            continue
        avec_abonnement.add(mid)
        reel = abonnements.etat(sub, now)
        statuts[reel] = statuts.get(reel, 0) + 1
        code = sub.get("plan_code") or ""
        if reel in ("active", "past_due") and code != "trial":
            plan = catalogue.get(code) or {}
            periode = sub.get("period") or "monthly"
            prix = sub.get("period_price_micros")
            prix = int(prix) if prix is not None else plans_service.prix(plan, periode) if plan else 0
            mensuel = prix // 12 if periode == "yearly" else prix
            mrr += mensuel
            f = forfaits.setdefault(code, {"code": code, "nom": plan.get("name") or code, "ordre": int(plan.get("sort_order") or 99),
                                           "abonnes": 0, "mensuels": 0, "annuels": 0, "mrr_micros": 0})
            f["abonnes"] += 1
            f["annuels" if periode == "yearly" else "mensuels"] += 1
            f["mrr_micros"] += mensuel
            if sub.get("cancel_at_period_end") or not sub.get("auto_renew", True):
                resiliations += 1
        fin = sub.get("current_period_end")
        if reel == "trial" and fin:
            jours = (fin - now).total_seconds() / 86400
            if jours <= JOURS_FIN_ESSAI:
                essais.append({"magasin_id": mid, "nom": magasin.get("denomination") or "", "email": magasin.get("email"),
                               "fin": iso(fin), "jours_restants": max(0, int(-(-jours // 1)))})
    essais.sort(key=lambda e: e["fin"] or "")

    # Revenus d'abonnement par mois (factures payées), et nouveaux abonnés payants.
    cles = _mois_precedents(now, mois)
    revenus = {c: {"mois": c, **{t: 0 for t in TYPES_REVENU}, "nouveaux": 0} for c in cles}
    for facture in db.tables.invoices.find({}):
        quand = facture.get("issued_at")
        if facture.get("status") != "paid" or not quand or _mois(quand) not in revenus:
            continue
        genre = facture.get("kind") if facture.get("kind") in TYPES_REVENU else "subscribe"
        revenus[_mois(quand)][genre] += int(facture.get("amount_micros") or 0)
        if genre == "subscribe":
            revenus[_mois(quand)]["nouveaux"] += 1

    # Recharges de crédit encaissées (l'argent réellement reçu) : 30 derniers jours et précédents.
    from datetime import timedelta
    recharges, recharges_prec = 0, 0
    for r in db.tables.topups.find({"status": "completed"}):
        quand = r.get("paid_at") or r.get("credited_at")
        if not quand:
            continue
        age = (now - quand).days
        if age < 30:
            recharges += int(r.get("amount_usd_micros") or 0)
        elif age < 60:
            recharges_prec += int(r.get("amount_usd_micros") or 0)

    ce_mois, mois_prec = revenus[cles[-1]], revenus[cles[-2]]
    return {
        "maintenant": iso(now),
        "kpis": {
            "mrr_micros": mrr,
            "arr_micros": mrr * 12,
            "abonnes_payants": statuts.get("active", 0) + statuts.get("past_due", 0),
            "essais": statuts.get("trial", 0),
            "essais_fin_proche": len(essais),
            "en_retard": statuts.get("past_due", 0),
            "expires": statuts.get("expired", 0),
            "resiliations_programmees": resiliations,
            "sans_abonnement": len(set(magasins) - avec_abonnement),
            "magasins": len(magasins),
            "revenu_mois_micros": sum(ce_mois[t] for t in TYPES_REVENU),
            "revenu_mois_prec_micros": sum(mois_prec[t] for t in TYPES_REVENU),
            "recharges_30j_micros": recharges,
            "recharges_30j_prec_micros": recharges_prec,
        },
        "statuts": [{"statut": s, "nombre": statuts.get(s, 0)} for s in STATUTS]
                   + [{"statut": "aucun", "nombre": len(set(magasins) - avec_abonnement)}],
        "forfaits": sorted(forfaits.values(), key=lambda f: f["ordre"]),
        "revenus": list(revenus.values()),
        "essais_a_relancer": essais[:8],
    }
