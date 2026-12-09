"""Renouvellements, délai de grâce, expiration et rappels (tâche horaire).

Cycle d'un abonnement payant arrivé à terme (``fin`` = fin de période) :
- auto-renouvellement activé et crédit suffisant : débit, nouvelle période,
  facture ;
- crédit insuffisant : statut ``past_due`` + email, nouvel essai à chaque
  passage pendant 3 jours, dernier rappel au jour 2, puis ``expired`` + email ;
- annulation ou auto-renouvellement désactivé : ``expired`` à la fin de période.

Sûr à plusieurs processus : chaque magasin est traité dans une transaction qui
verrouille sa ligne puis relit l'état ; la période est avancée dans cette
transaction, donc un second processus ne trouve plus rien à faire, et
``ledger_ref`` (unique par magasin et par période) interdit un double débit.
Emails : jamais plus d'un par magasin et par 24 heures.
"""
import threading
from datetime import timedelta


from extensions import db
from services import billing_credit as credit
from services import billing_emails as emails
from services import billing_factures as factures
from services import billing_plans as plans
from services import billing_recharges as recharges
from services import fx_service
from services.billing_abonnement import GRACE_JOURS, _ancre, _horodatage, appliquer_licence
from services.billing_core import (
    MOIS_PAR_PERIODE, ErreurFacturation, ajouter_mois, audit, iso, journal, maintenant, oid, verrouiller_magasin,
)

INTERVALLE_PLANIFICATEUR = 3600  # secondes : une fois par heure
RAPPEL_AVANT = timedelta(days=3)
ENTRE_EMAILS = timedelta(hours=24)
JOURS_RATTRAPAGE_EXPIRATION = 7


def _peut_envoyer(sub, now):
    derniere = sub.get("last_billing_email_at")
    return derniere is None or now - derniere >= ENTRE_EMAILS


def _contexte_email(sub, plan, magasin_id, now, solde):
    fin = sub["current_period_end"]
    magasin = db.tables.magasin.find_one({"_id": oid(magasin_id)}) or {}
    return {
        "to": emails.destinataire(magasin_id), "store_name": magasin.get("denomination") or "",
        "plan_name": (plan or {}).get("name") or sub.get("plan_code"),
        "price_micros": plans.prix(plan, sub.get("period")) if plan else 0, "balance_micros": solde,
        "period_end": fin, "grace_end": fin + timedelta(days=GRACE_JOURS),
    }


def _marquer_email(sub, genre, now, evenements, contexte):
    """Enregistre l'envoi (une fois par période) et le met en file pour après la transaction."""
    rappels = dict(sub.get("reminders_sent") or {})
    rappels[genre] = iso(sub["current_period_end"])
    db.tables.subscriptions.update_one({"_id": sub["_id"]}, {"$set": {
        "reminders_sent": rappels, "last_billing_email_at": now}})
    sub["reminders_sent"], sub["last_billing_email_at"] = rappels, now
    evenements["emails"].append((genre, contexte))


def _deja(sub, genre):
    return (sub.get("reminders_sent") or {}).get(genre) == iso(sub.get("current_period_end"))


def _expirer(sub, now, plan, magasin_id, evenements, raison):
    db.tables.subscriptions.update_one({"_id": sub["_id"]}, {"$set": {"status": "expired", "updated_at": now}})
    sub["status"] = "expired"
    evenements["audit"].append(("subscription.expired", {"plan_code": sub.get("plan_code"), "reason": raison,
                                                         "period_end": sub.get("current_period_end")}))


def _renouveler(sub, plan, magasin_id, now, taux, evenements):
    """Débit, nouvelle période, facture. L'appelant a vérifié le solde."""
    periode = sub["period"]
    prix = plans.prix(plan, periode)
    fin_ancienne = sub["current_period_end"]
    debut = fin_ancienne
    fin = ajouter_mois(debut, MOIS_PAR_PERIODE[periode], jour=sub.get("anchor_day"))
    if fin <= now:  # tâche arrêtée longtemps : on repart d'aujourd'hui plutôt que de rattraper
        debut, fin = now, ajouter_mois(now, MOIS_PAR_PERIODE[periode])
    reference = f"LUMISTOK-RENEWAL-{magasin_id}-{_horodatage(fin_ancienne)}"
    ligne = {"description": f"{plan['name']} - renouvellement {'annuel' if periode == 'yearly' else 'mensuel'}",
             "quantity": 1, "unit_micros": prix, "amount_micros": prix}
    facture = factures.creer(magasin_id, "renewal", plan, periode, [ligne], prix, debut, fin,
                             (taux or {}).get("rate_micros"), reference)
    credit.appliquer(magasin_id, "subscription", -prix, ledger_ref=reference,
                     description=f"Lumistok - abonnement {plan['name']}",
                     meta={"invoice_number": facture["invoice_number"], "plan_code": plan["code"], "period": periode,
                           "renewal": True})
    db.tables.subscriptions.update_one({"_id": sub["_id"]}, {"$set": {
        "status": "active", "past_due_since": None, "current_period_start": debut, "current_period_end": fin,
        "anchor_day": sub.get("anchor_day") or _ancre(debut), "period_price_micros": prix,
        "reminders_sent": {}, "updated_at": now}})
    appliquer_licence(magasin_id, plan)
    evenements["audit"].append(("subscription.renewal", {"plan_code": plan["code"], "period": periode,
                                                        "amount_micros": prix, "invoice": facture["invoice_number"]}))


def traiter_magasin(magasin_id, now=None, taux=None):
    """Un passage sur un magasin ; retourne ``{"action": ..., "emails": n}``."""
    now = now or maintenant()
    evenements = {"audit": [], "emails": []}
    action = None
    with db.transaction():
        try:
            verrouiller_magasin(magasin_id)
        except ErreurFacturation:
            return {"action": None, "emails": 0}
        sub = db.tables.subscriptions.find_one({"_id": oid(magasin_id)})
        if not sub or not sub.get("current_period_end"):
            return {"action": None, "emails": 0}
        statut, fin = sub.get("status"), sub["current_period_end"]
        plan = plans.obtenir(sub.get("plan_code"))
        if statut == "trial":
            if fin <= now:
                db.tables.subscriptions.update_one({"_id": sub["_id"]}, {"$set": {"status": "expired", "updated_at": now}})
                evenements["audit"].append(("subscription.expired", {"plan_code": "trial", "reason": "trial_ended"}))
                action = "trial_expired"
        elif statut in ("active", "past_due") and plan:
            if fin > now:
                if (statut == "active" and sub.get("auto_renew") and not sub.get("cancel_at_period_end")
                        and fin - now <= RAPPEL_AVANT and not _deja(sub, "pre")):
                    solde = credit.solde(magasin_id)
                    if solde < plans.prix(plan, sub["period"]) and _peut_envoyer(sub, now):
                        _marquer_email(sub, "pre", now, evenements, _contexte_email(sub, plan, magasin_id, now, solde))
                        action = "reminder"
            elif sub.get("cancel_at_period_end") or not sub.get("auto_renew"):
                _expirer(sub, now, plan, magasin_id, evenements, "canceled" if sub.get("cancel_at_period_end") else "auto_renew_off")
                action = "expired"
            else:
                prix = plans.prix(plan, sub["period"])
                solde = credit.solde(magasin_id)
                if prix > 0 and solde >= prix:
                    _renouveler(sub, plan, magasin_id, now, taux, evenements)
                    action = "renewed"
                elif now >= fin + timedelta(days=GRACE_JOURS):
                    _expirer(sub, now, plan, magasin_id, evenements, "grace_ended")
                    action = "expired"
                elif statut == "active":
                    db.tables.subscriptions.update_one({"_id": sub["_id"]}, {"$set": {
                        "status": "past_due", "past_due_since": now, "updated_at": now}})
                    sub["status"] = "past_due"
                    evenements["audit"].append(("subscription.renewal_failed", {
                        "plan_code": sub["plan_code"], "required_micros": prix, "balance_micros": solde}))
                    if _peut_envoyer(sub, now):
                        _marquer_email(sub, "failed", now, evenements, _contexte_email(sub, plan, magasin_id, now, solde))
                    action = "past_due"
                elif now >= fin + timedelta(days=2) and not _deja(sub, "last") and _peut_envoyer(sub, now):
                    _marquer_email(sub, "last", now, evenements, _contexte_email(sub, plan, magasin_id, now, solde))
                    action = "last_reminder"
        # Email d'expiration d'un plan payant : décorrélé de l'expiration pour respecter les 24 h.
        if (sub.get("status") == "expired" and sub.get("plan_code") != "trial" and not _deja(sub, "expired")
                and now - fin < timedelta(days=JOURS_RATTRAPAGE_EXPIRATION) and _peut_envoyer(sub, now)):
            _marquer_email(sub, "expired", now, evenements, _contexte_email(
                sub, plan, magasin_id, now, credit.solde(magasin_id)))
    for code, details in evenements["audit"]:
        audit(code, cible_type="subscription", cible_id=magasin_id, magasin_id=magasin_id, details=details)
    for genre, contexte in evenements["emails"]:
        emails.envoyer(genre, contexte)
    return {"action": action, "emails": len(evenements["emails"])}


def tick(now=None):
    """Un passage de la tâche : abonnements à traiter, puis recharges restées ouvertes."""
    now = now or maintenant()
    resume = {"renouveles": 0, "en_retard": 0, "expires": 0, "rappels": 0, "erreurs": 0}
    dus = []
    for sub in list(db.tables.subscriptions.find({})):
        fin = sub.get("current_period_end")
        if not fin or sub.get("status") not in ("trial", "active", "past_due", "expired"):
            continue
        if sub.get("status") == "expired":
            if sub.get("plan_code") == "trial" or _deja(sub, "expired") or now - fin >= timedelta(days=JOURS_RATTRAPAGE_EXPIRATION):
                continue
        elif fin - now > RAPPEL_AVANT:
            continue
        dus.append(str(sub["_id"]))
    taux = fx_service.taux_ou_none() if dus else None
    for magasin_id in dus:
        try:
            action = traiter_magasin(magasin_id, now, taux)["action"]
        except Exception:
            resume["erreurs"] += 1
            journal.exception("Renouvellement du magasin %s en erreur", magasin_id)
            continue
        cle = {"renewed": "renouveles", "past_due": "en_retard", "expired": "expires", "trial_expired": "expires",
               "reminder": "rappels", "last_reminder": "rappels"}.get(action)
        if cle:
            resume[cle] += 1
    try:
        resume["recharges"] = recharges.rapprocher_ouvertes()
    except Exception:
        journal.exception("Rapprochement des recharges en erreur")
    return resume


_planificateur = {"fil": None}
_verrou = threading.Lock()


def demarrer_planificateur(app):
    """Démarre (une fois par processus) le fil qui exécute ``tick`` chaque heure."""
    with _verrou:
        if _planificateur["fil"] is not None:
            return
        arret = threading.Event()
        intervalle = int(app.config.get("BILLING_INTERVALLE") or INTERVALLE_PLANIFICATEUR)

        def boucle():
            delai = 60  # premier passage une minute après le démarrage
            while not arret.wait(delai):
                delai = intervalle
                with app.app_context():
                    try:
                        tick()
                    except Exception:
                        app.logger.exception("Planificateur de facturation : passage en erreur")

        fil = threading.Thread(target=boucle, name="planificateur-facturation", daemon=True)
        fil.start()
        _planificateur.update(fil=fil, arret=arret)


