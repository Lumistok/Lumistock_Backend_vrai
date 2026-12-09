"""Abonnements : essai, souscription, mise à niveau, annulation, reprise, renouvellement auto.

Règles (voir aussi billing_renouvellement.py pour le renouvellement) :
- un abonnement par magasin, créé à la première utilisation de la facturation
  (essai de 30 jours depuis la création du magasin, ou depuis ce premier accès
  si le magasin a plus de 30 jours) ;
- tout se paie avec le crédit du magasin ; crédit insuffisant -> 402 ;
- mise à niveau uniquement vers le haut, au prorata, en entiers ;
- chaque opération verrouille la ligne du magasin puis relit l'état.
"""
from datetime import datetime, timedelta

from extensions import db
from services import billing_credit as credit
from services import billing_factures as factures
from services import billing_plans as plans
from services.billing_core import (
    MIN_MISE_A_NIVEAU_MICROS, MOIS_PAR_PERIODE, PERIODES, CreditInsuffisant, ErreurFacturation,
    abonnement_obligatoire, ajouter_mois, audit, iso, maintenant, micros_vers_xaf, oid, round_div,
    usd, verrouiller_magasin,
)

GRACE_JOURS = 3
JOURS_ESSAI = 30
MAX_CAISSIERS_DEFAUT = 2


# --------------------------------------------------------------------------- état
def etat(sub, now=None):
    """Statut réel : un essai ou un abonnement arrivé à terme sans renouvellement est « expired »,
    même si la tâche horaire ne l'a pas encore enregistré."""
    now = now or maintenant()
    statut, fin = sub.get("status"), sub.get("current_period_end")
    if statut == "trial" and fin and fin <= now:
        return "expired"
    if statut == "active" and fin and fin <= now and (sub.get("cancel_at_period_end") or not sub.get("auto_renew")):
        return "expired"
    return statut


def _ancre(date):
    return date.day


def _prix_paye(sub, plan):
    """Prix de la période en cours : celui réellement payé, sinon celui du catalogue."""
    paye = sub.get("period_price_micros")
    return int(paye) if paye is not None else plans.prix(plan, sub.get("period") or "monthly")


# --------------------------------------------------------------------------- licence
def appliquer_licence(magasin_id, plan, relever_seulement=False):
    """Aligne ``licence.max_caissiers`` sur le plan.

    Jamais en dessous du nombre de caissiers existants (si le plan est trop
    petit, la licence reste inchangée). ``relever_seulement`` (essai) ne fait
    que monter la limite.
    """
    from models.user_model import UserModel

    magasin = db.tables.magasin.find_one({"_id": oid(magasin_id)})
    if not magasin:
        return False
    licence = dict(magasin.get("licence") or {})
    actuel = licence.get("max_caissiers")
    actuel = int(actuel) if isinstance(actuel, (int, float)) else MAX_CAISSIERS_DEFAUT
    voulu = int(plan.get("max_caissiers") or 0)
    if voulu == actuel or (relever_seulement and voulu < actuel):
        return False
    if voulu < UserModel.count_users_by_role(str(magasin_id), "caissier"):
        return False
    licence["max_caissiers"] = voulu
    db.tables.magasin.update_one({"_id": oid(magasin_id)}, {"$set": {"licence": licence}})
    return True


# --------------------------------------------------------------------------- création lazy
def assurer_abonnement(magasin_id):
    """Abonnement du magasin ; l'essai est créé au premier accès (dates conservées)."""
    mid = oid(magasin_id)
    sub = db.tables.subscriptions.find_one({"_id": mid})
    if sub:
        return sub
    with db.transaction():
        magasin = verrouiller_magasin(magasin_id)
        sub = db.tables.subscriptions.find_one({"_id": mid})
        if sub:
            return sub
        now = maintenant()
        essai = plans.obtenir("trial") or {}
        jours = int(essai.get("trial_days") or JOURS_ESSAI)
        creation = magasin.get("created_at")
        debut = creation if isinstance(creation, datetime) and now - creation < timedelta(days=jours) else now
        sub = {
            "_id": mid, "magasin_id": mid, "plan_code": "trial", "period": "monthly", "status": "trial",
            "auto_renew": False, "cancel_at_period_end": False, "current_period_start": debut,
            "current_period_end": debut + timedelta(days=jours), "canceled_at": None,
            "trial_started_at": debut, "past_due_since": None, "anchor_day": _ancre(debut),
            "period_price_micros": 0, "reminders_sent": {}, "created_at": now, "updated_at": now,
        }
        db.tables.subscriptions.insert_one(sub)
        if essai:
            appliquer_licence(magasin_id, essai, relever_seulement=True)
    return sub


# --------------------------------------------------------------------------- sorties JSON
def vers_json(sub, now=None):
    now = now or maintenant()
    statut = etat(sub, now)
    fin = sub.get("current_period_end")
    depuis = sub.get("past_due_since")
    return {
        "plan_code": sub.get("plan_code"), "period": sub.get("period"), "status": statut,
        "auto_renew": bool(sub.get("auto_renew")), "cancel_at_period_end": bool(sub.get("cancel_at_period_end")),
        "current_period_start": iso(sub.get("current_period_start")), "current_period_end": iso(fin),
        "canceled_at": iso(sub.get("canceled_at")), "trial_started_at": iso(sub.get("trial_started_at")),
        "past_due_since": iso(depuis),
        "grace_ends_at": iso(fin + timedelta(days=GRACE_JOURS)) if statut == "past_due" and fin else None,
        "days_left": max(0, -(-int((fin - now).total_seconds()) // 86400)) if fin else None,
    }


def _action(sub_statut, sub, plan, periode):
    """Ce que l'utilisateur peut faire avec ce plan et cette période : subscribe, upgrade, current ou None."""
    if plan["code"] == "trial" or plans.prix(plan, periode) <= 0 or not plan.get("active", True):
        return None
    if sub_statut != "active":
        return "subscribe"
    actuel = plans.obtenir(sub.get("plan_code"))
    ancienne = sub.get("period")
    if plan["code"] == sub.get("plan_code") and periode == ancienne:
        return "current"
    if ancienne == "yearly" and periode == "monthly":
        return None
    if plans.rang(plan) < plans.rang(actuel):
        return None
    return "upgrade"


def plans_json(sub, now=None):
    """Plans actifs avec, pour l'appelant, les actions permises par période."""
    now = now or maintenant()
    statut = etat(sub, now)
    resultat = []
    for plan in plans.lister(seulement_actifs=True):
        if plan["code"] == "trial":
            continue
        actions = {p: _action(statut, sub, plan, p) for p in PERIODES}
        resultat.append({
            **plans.vers_json(plan), "actions": actions,
            "allowed_periods": [p for p, a in actions.items() if a in ("subscribe", "upgrade")],
            "can_upgrade_to": any(a in ("subscribe", "upgrade") for a in actions.values()),
            "is_current": statut in ("active", "past_due") and plan["code"] == sub.get("plan_code"),
        })
    return resultat


def apercu(magasin_id, taux=None):
    """Réponse de ``GET /billing/overview``."""
    sub = assurer_abonnement(magasin_id)
    now = maintenant()
    statut = etat(sub, now)
    plan = plans.obtenir(sub.get("plan_code"))
    solde = credit.solde(magasin_id)
    prochaine = None
    if statut in ("active", "past_due") and sub.get("auto_renew") and not sub.get("cancel_at_period_end") and plan:
        montant = plans.prix(plan, sub.get("period"))
        prochaine = {"date": iso(sub.get("current_period_end")), "amount_micros": montant,
                     "amount_usd": usd(montant), "enough_credit": solde >= montant}
    return {
        "subscription": {**vers_json(sub, now), "locked": bool(statut == "expired" and abonnement_obligatoire())},
        "plan": plans.vers_json(plan) if plan else None,
        "plans": plans_json(sub, now),
        "credit": {"balance_micros": solde, "balance_usd": usd(solde)},
        "fx": {"usd_to_xaf": taux["usd_to_xaf"], "fetched_at": iso(taux["fetched_at"])} if taux else None,
        "next_renewal": prochaine,
        "billing_profile": factures.profil_public(magasin_id),
    }


# --------------------------------------------------------------------------- souscription
def _plan_achetable(code, periode):
    plans.verifier_periode(periode)
    plan = plans.obtenir(code)
    if not plan:
        raise ErreurFacturation("plan_not_found", "Plan introuvable.", 404)
    if code == "trial" or plans.prix(plan, periode) <= 0:
        raise ErreurFacturation("plan_not_purchasable", "Ce plan ne peut pas être souscrit.", 400)
    if not plan.get("active", True):
        raise ErreurFacturation("plan_unavailable", "Ce plan n'est plus proposé.", 409)
    return plan


def _debiter(magasin_id, requis):
    solde = credit.solde(magasin_id)
    if solde < requis:
        raise CreditInsuffisant(solde, requis)


def _horodatage(date):
    return date.strftime("%Y%m%d%H%M%S%f")


def souscrire(magasin_id, plan_code, periode, acteur=None, taux=None):
    """Souscrit un plan (depuis l'essai, un abonnement expiré, impayé ou absent)."""
    plan = _plan_achetable(plan_code, periode)
    with db.transaction():
        verrouiller_magasin(magasin_id)
        sub = assurer_abonnement(magasin_id)
        now = maintenant()
        statut = etat(sub, now)
        if statut == "active":
            actuel = plans.obtenir(sub.get("plan_code"))
            if plan_code == sub.get("plan_code") and periode == sub.get("period"):
                raise ErreurFacturation("already_on_plan", "Vous avez déjà ce plan.", 409)
            if plans.rang(plan) < plans.rang(actuel) or (sub.get("period") == "yearly" and periode == "monthly"):
                raise ErreurFacturation("downgrade_not_allowed", "Revenir à un plan inférieur n'est pas possible.", 409)
            raise ErreurFacturation("use_upgrade", "Utilisez la mise à niveau pour changer de plan.", 409)
        prix = plans.prix(plan, periode)
        _debiter(magasin_id, prix)
        fin = ajouter_mois(now, MOIS_PAR_PERIODE[periode])
        reference = f"LUMISTOK-SUBSCRIBE-{magasin_id}-{_horodatage(now)}"
        ligne = {"description": f"{plan['name']} - {'annuel' if periode == 'yearly' else 'mensuel'}",
                 "quantity": 1, "unit_micros": prix, "amount_micros": prix}
        facture = factures.creer(magasin_id, "subscribe", plan, periode, [ligne], prix, now, fin,
                                 (taux or {}).get("rate_micros"), reference)
        credit.appliquer(magasin_id, "subscription", -prix, ledger_ref=reference,
                         description=f"Lumistok - abonnement {plan['name']}",
                         created_by=(acteur or {}).get("_id"),
                         meta={"invoice_number": facture["invoice_number"], "plan_code": plan_code, "period": periode})
        db.tables.subscriptions.update_one({"_id": oid(magasin_id)}, {"$set": {
            "plan_code": plan_code, "period": periode, "status": "active", "auto_renew": True,
            "cancel_at_period_end": False, "canceled_at": None, "past_due_since": None,
            "current_period_start": now, "current_period_end": fin, "anchor_day": _ancre(now),
            "period_price_micros": prix, "reminders_sent": {}, "updated_at": now}})
        appliquer_licence(magasin_id, plan)
        sub = db.tables.subscriptions.find_one({"_id": oid(magasin_id)})
    audit("subscription.subscribe", acteur=acteur, cible_type="subscription", cible_id=magasin_id,
          magasin_id=magasin_id, details={"plan_code": plan_code, "period": periode, "amount_micros": prix,
                                          "invoice": facture["invoice_number"]})
    return sub, facture


# --------------------------------------------------------------------------- mise à niveau
def calculer_mise_a_niveau(sub, plan_cible, periode, now):
    """Prix d'une mise à niveau, en entiers.

    Même période : (nouveau prix - prix payé) x fraction restante, période inchangée.
    Mensuel -> annuel : nouvelle période annuelle à partir de maintenant, moins la
    part non utilisée de la période mensuelle payée.
    """
    plan_actuel = plans.obtenir(sub.get("plan_code"))
    ancienne = sub.get("period")
    if plan_cible["code"] == sub.get("plan_code") and periode == ancienne:
        raise ErreurFacturation("already_on_plan", "Vous avez déjà ce plan.", 409)
    if (ancienne == "yearly" and periode == "monthly") or plans.rang(plan_cible) < plans.rang(plan_actuel):
        raise ErreurFacturation("downgrade_not_allowed", "Revenir à un plan inférieur n'est pas possible.", 409)
    debut, fin = sub["current_period_start"], sub["current_period_end"]
    total = max(1, int((fin - debut).total_seconds()))
    restant = min(total, max(0, int((fin - now).total_seconds())))
    paye = _prix_paye(sub, plan_actuel)
    nouveau_prix = plans.prix(plan_cible, periode)
    if periode == ancienne:
        charge = max(MIN_MISE_A_NIVEAU_MICROS, round_div(max(0, nouveau_prix - paye) * restant, total))
        return {"charge_micros": charge, "mode": "prorata", "new_period_start": debut, "new_period_end": fin,
                "unused_credit_micros": None, "new_price_micros": nouveau_prix,
                "remaining_seconds": restant, "period_seconds": total}
    inutilise = round_div(paye * restant, total)
    charge = max(MIN_MISE_A_NIVEAU_MICROS, nouveau_prix - inutilise)
    return {"charge_micros": charge, "mode": "new_period", "new_period_start": now,
            "new_period_end": ajouter_mois(now, MOIS_PAR_PERIODE[periode]),
            "unused_credit_micros": inutilise, "new_price_micros": nouveau_prix,
            "remaining_seconds": restant, "period_seconds": total}


def _sub_active(sub, now):
    statut = etat(sub, now)
    if statut != "active":
        raise ErreurFacturation("subscription_not_active", "La mise à niveau exige un abonnement actif : souscrivez un plan.", 409)


def devis_mise_a_niveau(magasin_id, plan_code, periode=None, taux=None):
    sub = assurer_abonnement(magasin_id)
    now = maintenant()
    _sub_active(sub, now)
    periode = periode or sub.get("period")
    plan = _plan_achetable(plan_code, periode)
    calcul = calculer_mise_a_niveau(sub, plan, periode, now)
    solde = credit.solde(magasin_id)
    charge = calcul["charge_micros"]
    return {
        "charge_micros": charge, "charge_usd": usd(charge),
        "charge_xaf": micros_vers_xaf(charge, (taux or {}).get("rate_micros")),
        "current_plan_code": sub.get("plan_code"), "current_period": sub.get("period"),
        "plan_code": plan_code, "period": periode, "mode": calcul["mode"],
        "unused_credit_micros": calcul["unused_credit_micros"], "new_price_micros": calcul["new_price_micros"],
        "period_start": iso(calcul["new_period_start"]), "period_end": iso(calcul["new_period_end"]),
        "balance_micros": solde, "enough_credit": solde >= charge, "missing_micros": max(0, charge - solde),
    }


def mettre_a_niveau(magasin_id, plan_code, periode=None, acteur=None, taux=None):
    with db.transaction():
        verrouiller_magasin(magasin_id)
        sub = assurer_abonnement(magasin_id)
        now = maintenant()
        _sub_active(sub, now)
        periode = periode or sub.get("period")
        plan = _plan_achetable(plan_code, periode)
        calcul = calculer_mise_a_niveau(sub, plan, periode, now)
        charge = calcul["charge_micros"]
        _debiter(magasin_id, charge)
        ancien = plans.obtenir(sub.get("plan_code"))
        reference = f"LUMISTOK-UPGRADE-{magasin_id}-{_horodatage(now)}"
        if calcul["mode"] == "prorata":
            lignes = [{"description": f"Mise à niveau {ancien['name']} vers {plan['name']} (au prorata de la période en cours)",
                       "quantity": 1, "unit_micros": charge, "amount_micros": charge}]
        else:
            lignes = [{"description": f"{plan['name']} - annuel", "quantity": 1,
                       "unit_micros": calcul["new_price_micros"], "amount_micros": calcul["new_price_micros"]},
                      {"description": "Crédit de la période mensuelle non utilisée", "quantity": 1,
                       "unit_micros": -calcul["unused_credit_micros"], "amount_micros": -calcul["unused_credit_micros"]}]
            if charge != sum(ligne["amount_micros"] for ligne in lignes):
                lignes.append({"description": "Minimum de facturation", "quantity": 1,
                               "unit_micros": charge - sum(l["amount_micros"] for l in lignes),
                               "amount_micros": charge - sum(l["amount_micros"] for l in lignes)})
        facture = factures.creer(magasin_id, "upgrade", plan, periode, lignes, charge,
                                 calcul["new_period_start"], calcul["new_period_end"],
                                 (taux or {}).get("rate_micros"), reference)
        credit.appliquer(magasin_id, "upgrade", -charge, ledger_ref=reference,
                         description=f"Lumistok - abonnement {plan['name']} (mise à niveau)",
                         created_by=(acteur or {}).get("_id"),
                         meta={"invoice_number": facture["invoice_number"], "plan_code": plan_code, "period": periode,
                               "from_plan_code": sub.get("plan_code")})
        changes = {"plan_code": plan_code, "period": periode, "period_price_micros": calcul["new_price_micros"],
                   "updated_at": now}
        if calcul["mode"] == "new_period":
            changes.update(current_period_start=now, current_period_end=calcul["new_period_end"],
                           anchor_day=_ancre(now), reminders_sent={})
        db.tables.subscriptions.update_one({"_id": oid(magasin_id)}, {"$set": changes})
        appliquer_licence(magasin_id, plan)
        sub_apres = db.tables.subscriptions.find_one({"_id": oid(magasin_id)})
    audit("subscription.upgrade", acteur=acteur, cible_type="subscription", cible_id=magasin_id, magasin_id=magasin_id,
          details={"from": sub.get("plan_code"), "to": plan_code, "period": periode, "amount_micros": charge,
                   "invoice": facture["invoice_number"]})
    return sub_apres, facture


# --------------------------------------------------------------------------- annulation et réglages
def annuler(magasin_id, acteur=None):
    with db.transaction():
        verrouiller_magasin(magasin_id)
        sub = assurer_abonnement(magasin_id)
        now = maintenant()
        if etat(sub, now) not in ("active", "past_due"):
            raise ErreurFacturation("nothing_to_cancel", "Aucun abonnement payant à annuler.", 409)
        if sub.get("cancel_at_period_end"):
            raise ErreurFacturation("already_canceled", "L'abonnement est déjà annulé.", 409)
        db.tables.subscriptions.update_one({"_id": oid(magasin_id)}, {"$set": {
            "cancel_at_period_end": True, "auto_renew": False, "canceled_at": now, "updated_at": now}})
        sub = db.tables.subscriptions.find_one({"_id": oid(magasin_id)})
    audit("subscription.cancel", acteur=acteur, cible_type="subscription", cible_id=magasin_id, magasin_id=magasin_id,
          details={"plan_code": sub.get("plan_code"), "ends_at": sub.get("current_period_end")})
    return sub


def reprendre(magasin_id, acteur=None):
    with db.transaction():
        verrouiller_magasin(magasin_id)
        sub = assurer_abonnement(magasin_id)
        now = maintenant()
        if not sub.get("cancel_at_period_end"):
            raise ErreurFacturation("not_canceled", "L'abonnement n'est pas annulé.", 409)
        if etat(sub, now) not in ("active", "past_due") or sub["current_period_end"] <= now:
            raise ErreurFacturation("period_ended", "La période est terminée : souscrivez à nouveau un plan.", 409)
        db.tables.subscriptions.update_one({"_id": oid(magasin_id)}, {"$set": {
            "cancel_at_period_end": False, "auto_renew": True, "canceled_at": None, "updated_at": now}})
        sub = db.tables.subscriptions.find_one({"_id": oid(magasin_id)})
    audit("subscription.resume", acteur=acteur, cible_type="subscription", cible_id=magasin_id, magasin_id=magasin_id,
          details={"plan_code": sub.get("plan_code")})
    return sub


def regler_renouvellement_auto(magasin_id, active, acteur=None):
    if not isinstance(active, bool):
        raise ErreurFacturation("invalid_body", "« enabled » doit être vrai ou faux.", 400)
    with db.transaction():
        verrouiller_magasin(magasin_id)
        sub = assurer_abonnement(magasin_id)
        changes = {"auto_renew": active, "updated_at": maintenant()}
        if active and sub.get("cancel_at_period_end"):
            changes.update(cancel_at_period_end=False, canceled_at=None)  # renouveler = ne plus annuler
        db.tables.subscriptions.update_one({"_id": oid(magasin_id)}, {"$set": changes})
        sub = db.tables.subscriptions.find_one({"_id": oid(magasin_id)})
    audit("subscription.auto_renew", acteur=acteur, cible_type="subscription", cible_id=magasin_id,
          magasin_id=magasin_id, details={"enabled": active})
    return sub
