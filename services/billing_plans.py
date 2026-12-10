"""Catalogue des plans : graines, lecture, modification par le staff."""

from sqlalchemy.exc import IntegrityError

from database.schema_billing import ANCIENS_NOMS_PLANS, PLANS_PAR_DEFAUT, id_plan
from extensions import db
from services.billing_core import (
    MICROS, PERIODES, ErreurFacturation, audit, journal, lire_montant_usd, maintenant,
)


def assurer_plans():
    """Insère les plans de départ absents ; sans effet s'ils existent (jamais écrasés)."""
    table = db.tables.plans
    existants = {p.get("code") for p in table.find({})}
    for plan in PLANS_PAR_DEFAUT:
        if plan["code"] in existants:
            continue
        try:
            table.insert_one({**plan, "_id": id_plan(plan["code"]),
                              "created_at": maintenant(), "updated_at": maintenant()})
        except IntegrityError:
            pass  # un autre processus l'a créé entre-temps
    # Ancien nom par défaut (« Lumi Pro ») : renommé, sauf si le staff l'a personnalisé.
    for code, (ancien, nouveau) in ANCIENS_NOMS_PLANS.items():
        table.update_one({"code": code, "name": ancien}, {"$set": {"name": nouveau, "updated_at": maintenant()}})


def initialiser(app):
    """Au démarrage : crée les plans de départ (une base indisponible ne bloque pas le démarrage)."""
    try:
        with app.app_context():
            assurer_plans()
    except Exception:
        journal.warning("Plans de départ non vérifiés au démarrage", exc_info=True)


def lister(seulement_actifs=False):
    assurer_plans()
    plans = sorted(db.tables.plans.find({}), key=lambda p: (p.get("sort_order") or 0, p.get("code") or ""))
    return [p for p in plans if p.get("active", True)] if seulement_actifs else plans


def obtenir(code):
    assurer_plans()
    for plan in db.tables.plans.find({}):
        if plan.get("code") == code:
            return plan
    return None


def prix(plan, periode):
    return int(plan["price_yearly_micros" if periode == "yearly" else "price_monthly_micros"] or 0)


def rang(plan):
    return int((plan or {}).get("sort_order") or 0)


def vers_json(plan):
    mensuel, annuel = int(plan.get("price_monthly_micros") or 0), int(plan.get("price_yearly_micros") or 0)
    maximum = int(plan.get("max_caissiers") or 0)
    return {
        "code": plan["code"], "name": plan.get("name"), "description": plan.get("description"),
        "price_monthly_micros": mensuel, "price_yearly_micros": annuel,
        "price_monthly_usd": mensuel / MICROS, "price_yearly_usd": annuel / MICROS,
        "max_caissiers": maximum, "limits": {"max_caissiers": maximum},
        "priority_support": bool(plan.get("priority_support")),
        "active": bool(plan.get("active", True)), "sort_order": rang(plan),
        "trial_days": int(plan.get("trial_days") or 0),
    }


def _prix_modifie(donnees, cle_micros, cle_usd, actuel):
    if cle_micros in donnees:
        valeur = donnees[cle_micros]
        if isinstance(valeur, bool) or not isinstance(valeur, int) or valeur < 0:
            raise ErreurFacturation("invalid_price", "Prix invalide.", 400)
        return valeur
    if cle_usd in donnees:
        micros = lire_montant_usd(donnees[cle_usd], decimales=6)
        return micros
    return actuel


def modifier(code, donnees, acteur=None):
    """Modifie un plan (staff) : nom, description, prix, limites, actif.

    Les abonnements en cours gardent leur période payée ; le nouveau prix et la
    nouvelle limite s'appliquent au prochain renouvellement ou à la prochaine
    mise à niveau.
    """
    if not isinstance(donnees, dict):
        raise ErreurFacturation("invalid_body", "Corps de requête invalide.", 400)
    with db.transaction():
        plan = obtenir(code)
        if not plan:
            raise ErreurFacturation("plan_not_found", "Plan introuvable.", 404)
        changes = {}
        if "name" in donnees:
            nom = str(donnees["name"] or "").strip()
            if not (1 <= len(nom) <= 80):
                raise ErreurFacturation("invalid_name", "Nom du plan invalide (1 à 80 caractères).", 400)
            changes["name"] = nom
        if "description" in donnees:
            changes["description"] = str(donnees["description"] or "").strip()[:300]
        mensuel = _prix_modifie(donnees, "price_monthly_micros", "price_monthly_usd", plan.get("price_monthly_micros"))
        annuel = _prix_modifie(donnees, "price_yearly_micros", "price_yearly_usd", plan.get("price_yearly_micros"))
        if code == "trial" and (mensuel or annuel):
            raise ErreurFacturation("invalid_price", "L'essai gratuit reste à 0.", 400)
        changes["price_monthly_micros"], changes["price_yearly_micros"] = mensuel, annuel
        if "max_caissiers" in donnees:
            valeur = donnees["max_caissiers"]
            if isinstance(valeur, bool) or not isinstance(valeur, int) or not (0 <= valeur <= 1000):
                raise ErreurFacturation("invalid_limit", "Limite de caissiers invalide (0 à 1000).", 400)
            changes["max_caissiers"] = valeur
        for cle in ("priority_support", "active"):
            if cle in donnees:
                if not isinstance(donnees[cle], bool):
                    raise ErreurFacturation("invalid_body", f"« {cle} » doit être vrai ou faux.", 400)
                changes[cle] = donnees[cle]
        if code == "trial" and changes.get("active") is False:
            raise ErreurFacturation("invalid_body", "L'essai gratuit ne peut pas être désactivé.", 400)
        avant = {k: plan.get(k) for k in changes}
        changes["updated_at"] = maintenant()
        db.tables.plans.update_one({"_id": plan["_id"]}, {"$set": changes})
        apres = obtenir(code)
    audit("plan.update", acteur=acteur, cible_type="plan", cible_id=code,
          details={"avant": avant, "apres": {k: apres.get(k) for k in avant}})
    return apres


def verifier_periode(periode):
    if periode not in PERIODES:
        raise ErreurFacturation("invalid_period", "Période invalide : « monthly » ou « yearly ».", 400)
    return periode


