"""Recharges de crédit par CamerPay : création, suivi, notification signée, rapprochement.

Garanties :
- une recharge n'est créditée qu'UNE fois : le passage « ouverte -> completed »
  et l'écriture du journal se font dans la même transaction, sous le verrou du
  magasin, et la contrainte d'unicité de ``ledger_ref`` ferme la porte à un
  second crédit même en cas de défaillance du verrou ;
- le montant crédité est celui demandé par le client (en dollars, stocké sur
  la recharge), jamais recalculé ;
- une notification (webhook) n'est jamais crue sur parole : signature HMAC
  vérifiée en temps constant, puis état relu auprès de CamerPay ;
- un montant qui ne correspond pas met la recharge en revue (``review``), sans crédit.
"""
import re
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from bson import ObjectId

from extensions import db
from services import billing_credit as credit
from services import camerpay_service as camerpay
from services import fx_service
from services.billing_core import (
    MICROS, ErreurFacturation, audit, ceil_div, iso, journal, lire_montant_usd, maintenant, micros_vers_xaf, oid,
    usd, verrouiller_magasin,
)

PREFIXE_REF = "LUMISTOK-TOPUP-"
MIN_USD_MICROS = 5 * MICROS
MAX_USD_MICROS = 5000 * MICROS
OUVERTS = ("initiating", "pending", "processing")
TERMINES_FOURNISSEUR = ("failed", "cancelled", "refunded", "expired")
VALIDITE_REUTILISATION = timedelta(hours=24)
DELAI_INITIATION = timedelta(seconds=60)
REF_RE = re.compile(r"^LUMISTOK-TOPUP-([0-9a-f]{8})-([0-9a-f]{4})-([0-9a-f]{4})-([0-9a-f]{4})-([0-9a-f]{12})$")


# --------------------------------------------------------------------------- références
def _id_depuis_ref(ref):
    """Identifiant de ligne déduit de la référence (24 premiers caractères hexadécimaux de l'uuid)."""
    trouve = REF_RE.match(ref or "")
    if not trouve:
        return None
    return ObjectId("".join(trouve.groups())[:24])


def _ref_credit(ref):
    return "LUMISTOK-CREDIT-" + ref[len(PREFIXE_REF):]


def statut_public(statut):
    return "pending" if statut == "initiating" else statut


def vers_json(recharge, solde=None):
    ouverte = recharge.get("status") in OUVERTS
    taux = recharge.get("rate_micros")
    donnees = {
        "invoice_id": recharge.get("merchant_ref"), "status": statut_public(recharge.get("status")),
        "amount_usd": usd(recharge.get("amount_usd_micros")), "amount_usd_micros": recharge.get("amount_usd_micros"),
        "amount_xaf": recharge.get("amount_xaf"), "rate": taux / MICROS if taux else None,
        "pay_url": recharge.get("pay_url") if ouverte else None,
        "failure_reason": recharge.get("failure_reason"), "credited": recharge.get("credited_at") is not None,
        "created_at": iso(recharge.get("created_at")), "completed_at": iso(recharge.get("credited_at")),
    }
    if solde is not None:
        donnees["balance_micros"] = solde
    return donnees


# --------------------------------------------------------------------------- création
def creer(magasin_id, utilisateur, montant_usd, url_notification, url_retour):
    """Crée (ou réutilise) une recharge et retourne ``(recharge, réutilisée)``."""
    micros = lire_montant_usd(montant_usd)
    if not MIN_USD_MICROS <= micros <= MAX_USD_MICROS:
        raise ErreurFacturation("amount_out_of_range", "Le montant d'une recharge est de 5 à 5 000 USD.", 400,
                                min_usd=5, max_usd=5000)
    if not camerpay.configure():
        raise ErreurFacturation("payment_not_configured", "Le paiement n'est pas encore disponible.", 503)
    try:
        taux = fx_service.taux()
    except fx_service.FxIndisponible:
        raise ErreurFacturation("fx_unavailable", "Taux de change indisponible : réessayez dans un instant.", 503)
    xaf = micros_vers_xaf(micros, taux["rate_micros"])

    with db.transaction():
        verrouiller_magasin(magasin_id)
        now = maintenant()
        for ancienne in db.tables.topups.find({"magasin_id": oid(magasin_id)}):
            if ancienne.get("status") not in OUVERTS or ancienne.get("amount_usd_micros") != micros:
                continue
            if now - ancienne["created_at"] > VALIDITE_REUTILISATION:
                continue
            if ancienne.get("pay_url"):
                return ancienne, True
            if now - ancienne["created_at"] < DELAI_INITIATION:
                raise ErreurFacturation("topup_in_progress", "Une recharge de ce montant est en cours de préparation.", 409)
            db.tables.topups.update_one({"_id": ancienne["_id"]}, {"$set": {
                "status": "failed", "failure_reason": "initiation_abandoned", "updated_at": now}})
        identifiant = uuid.uuid4()
        ref = f"{PREFIXE_REF}{identifiant}"
        recharge = {
            "_id": ObjectId(identifiant.hex[:24]), "magasin_id": oid(magasin_id), "merchant_ref": ref,
            "amount_usd_micros": micros, "amount_xaf": xaf, "rate_micros": taux["rate_micros"],
            "status": "initiating", "created_by": utilisateur.get("_id"),
            "customer_email": utilisateur.get("email"), "created_at": now, "updated_at": now,
        }
        db.tables.topups.insert_one(recharge)

    nom = " ".join(str(utilisateur.get(c) or "") for c in ("first_name", "name")).strip() or "Client Lumistok"
    try:
        reponse = camerpay.initier(
            xaf, utilisateur.get("email"), nom, ref, url_retour.replace("{ref}", ref), url_notification,
            f"lumistok-{identifiant}")
    except camerpay.CamerPayErreur as erreur:
        with db.transaction():
            db.tables.topups.update_one({"_id": recharge["_id"], "status": "initiating"}, {"$set": {
                "status": "failed", "failure_reason": f"initiation_failed (HTTP {erreur.http or 'n/a'})",
                "updated_at": maintenant()}})
        raise ErreurFacturation("camerpay_initiation_failed",
                                "Impossible de créer le lien de paiement. Réessayez dans un instant.", 502)
    with db.transaction():
        verrouiller_magasin(magasin_id)
        db.tables.topups.update_one({"_id": recharge["_id"], "status": "initiating"}, {"$set": {
            "provider_uuid": reponse["transaction_uuid"] or None, "pay_url": reponse["pay_url"],
            "status": reponse["status"] if reponse["status"] in OUVERTS else "pending", "updated_at": maintenant()}})
        recharge = db.tables.topups.find_one({"_id": recharge["_id"]})
    return recharge, False


# --------------------------------------------------------------------------- règlement
def _montant_conforme(recharge, fournisseur):
    """Le montant annoncé par CamerPay correspond-il à la recharge ?

    Dollars étiquetés USD (ou sans devise) égaux au montant demandé : accepté.
    Francs (XAF, XOF) : écart d'au plus 2 % (5 francs au minimum). Le reste : revue.
    Montant absent : accepté (la transaction a été créée par nous avec ce montant).
    """
    brut = (fournisseur.get("amount") or "").strip()
    if not brut:
        return True
    try:
        recu = Decimal(brut)
    except InvalidOperation:
        return False
    if not recu.is_finite() or recu <= 0:
        return False
    devise = (fournisseur.get("currency") or "").upper()
    if devise in ("", "USD"):
        if abs(recu - Decimal(recharge["amount_usd_micros"]) / MICROS) < Decimal("0.005"):
            return True
        if devise == "USD":
            return False
    if devise not in ("", "XAF", "XOF"):
        return False
    attendu = int(recharge["amount_xaf"])
    tolerance = max(5, ceil_div(attendu * 2, 100))
    return abs(recu - attendu) <= tolerance


def regler(recharge_id, fournisseur, source="poll"):
    """Applique l'état relu chez CamerPay à la recharge ; crédite au plus une fois.

    :return: ``(recharge, evenement)`` ; ``evenement`` vaut ``completed``, ``review`` ou ``None``
        (rien à signaler : déjà réglée, ou état encore en attente).
    """
    evenement = None
    with db.transaction():
        brouillon = db.tables.topups.find_one({"_id": recharge_id})
        if not brouillon:
            raise ErreurFacturation("topup_not_found", "Recharge introuvable.", 404)
        verrouiller_magasin(str(brouillon["magasin_id"]))
        recharge = db.tables.topups.find_one({"_id": recharge_id})  # relu sous verrou
        if recharge.get("status") not in OUVERTS:
            return recharge, None  # déjà créditée, refusée ou en revue : rien à refaire
        now = maintenant()
        statut = (fournisseur.get("status") or "").lower()
        commun = {"provider_status": statut or None, "last_checked_at": now, "updated_at": now,
                  "provider_amount": fournisseur.get("amount") or None,
                  "provider_currency": fournisseur.get("currency") or None,
                  "payment_method": fournisseur.get("payment_method") or None}
        if statut == "completed":
            facture_ok = not fournisseur.get("invoice") or fournisseur["invoice"] == recharge["merchant_ref"]
            if facture_ok and _montant_conforme(recharge, fournisseur):
                resultat = db.tables.topups.update_one(
                    {"_id": recharge_id, "status": {"$in": list(OUVERTS)}},
                    {"$set": {**commun, "status": "completed", "paid_at": now, "credited_at": now, "failure_reason": None}})
                if resultat.modified_count == 1:
                    credit.appliquer(
                        str(recharge["magasin_id"]), "topup", int(recharge["amount_usd_micros"]),
                        ledger_ref=_ref_credit(recharge["merchant_ref"]),
                        description="Lumistok - recharge de credit",
                        created_by=recharge.get("created_by"),
                        meta={"topup_invoice_id": recharge["merchant_ref"], "amount_xaf": recharge.get("amount_xaf"),
                              "rate_micros": recharge.get("rate_micros"), "source": source})
                    evenement = "completed"
            else:
                raison = "invoice_mismatch" if not facture_ok else "amount_mismatch"
                resultat = db.tables.topups.update_one(
                    {"_id": recharge_id, "status": {"$in": list(OUVERTS)}},
                    {"$set": {**commun, "status": "review", "review_reason": raison}})
                if resultat.modified_count == 1:
                    evenement = "review"
        elif statut in TERMINES_FOURNISSEUR:
            db.tables.topups.update_one(
                {"_id": recharge_id, "status": {"$in": list(OUVERTS)}},
                {"$set": {**commun, "status": statut, "failure_reason": fournisseur.get("failure_reason") or statut}})
        elif statut in ("pending", "processing"):
            db.tables.topups.update_one({"_id": recharge_id, "status": {"$in": list(OUVERTS)}},
                                        {"$set": {**commun, "status": statut}})
        recharge = db.tables.topups.find_one({"_id": recharge_id})
    if evenement:
        audit(f"topup.{evenement}", cible_type="topup", cible_id=recharge["merchant_ref"],
              magasin_id=recharge["magasin_id"],
              details={"amount_usd_micros": recharge.get("amount_usd_micros"), "amount_xaf": recharge.get("amount_xaf"),
                       "provider_amount": recharge.get("provider_amount"),
                       "provider_currency": recharge.get("provider_currency"),
                       "reason": recharge.get("review_reason"), "source": source})
    return recharge, evenement


# --------------------------------------------------------------------------- lecture et suivi
def trouver(magasin_id, ref):
    """Recharge du magasin ; jamais celle d'un autre magasin (404)."""
    rid = _id_depuis_ref(ref)
    recharge = db.tables.topups.find_one({"_id": rid}) if rid else None
    if not recharge or recharge.get("merchant_ref") != ref or str(recharge.get("magasin_id")) != str(magasin_id):
        raise ErreurFacturation("topup_not_found", "Recharge introuvable.", 404)
    return recharge


def suivre(magasin_id, ref):
    """État de la recharge ; relu auprès de CamerPay tant qu'elle est ouverte."""
    recharge = trouver(magasin_id, ref)
    if recharge.get("status") in OUVERTS and recharge.get("provider_uuid") and camerpay.configure():
        derniere = recharge.get("last_checked_at")
        if not derniere or (maintenant() - derniere).total_seconds() >= 3:
            try:
                recharge, _ = regler(recharge["_id"], camerpay.statut(recharge["provider_uuid"]), source="poll")
            except camerpay.CamerPayErreur:
                journal.info("Statut CamerPay indisponible pour %s", ref)
    return recharge


def traiter_notification(donnees, signature_entete=None):
    """Notification CamerPay : retourne ``(code HTTP, corps JSON)``.

    Pas de JWT : l'authenticité vient de la signature HMAC. Signature absente
    ou fausse : 401, rien n'est lu en base. Signature valide : l'état est relu
    auprès de CamerPay (le corps ne fait jamais foi) puis appliqué.
    """
    def texte(*noms):
        for nom in noms:
            valeur = donnees.get(nom)
            if valeur is not None and str(valeur).strip():
                return str(valeur).strip()
        return ""

    uuid_fournisseur = texte("uuid", "transaction_uuid")
    facture = texte("invoice_id", "merchant_invoice_id")
    statut = texte("status").lower()
    montant = texte("amount")
    signature = texte("signature") or (signature_entete or "")
    if not (uuid_fournisseur and facture and statut and montant):
        return 400, {"code": "invalid_payload", "message": "Notification incomplète."}
    ecritures = [montant]
    try:  # un montant JSON 6500.0 peut avoir été signé « 6500 »
        decimal = Decimal(montant)
        if decimal == decimal.to_integral_value():
            ecritures.append(str(int(decimal)))
    except InvalidOperation:
        pass
    if not camerpay.signature_valide(uuid_fournisseur, facture, statut, ecritures, signature):
        return 401, {"code": "invalid_signature", "message": "Signature invalide."}
    if not facture.startswith(PREFIXE_REF):
        return 400, {"code": "invalid_invoice", "message": "Référence de facture inconnue."}
    rid = _id_depuis_ref(facture)
    recharge = db.tables.topups.find_one({"_id": rid}) if rid else None
    if not recharge or recharge.get("merchant_ref") != facture:
        return 404, {"code": "topup_not_found", "message": "Recharge inconnue."}
    if recharge.get("provider_uuid") and recharge["provider_uuid"] != uuid_fournisseur:
        return 400, {"code": "transaction_mismatch", "message": "Transaction différente."}
    if recharge.get("status") not in OUVERTS:
        return 200, {"ok": True, "status": statut_public(recharge["status"])}  # déjà traitée
    try:
        fournisseur = camerpay.statut(uuid_fournisseur)
    except camerpay.CamerPayErreur:
        return 502, {"code": "status_check_failed", "message": "Statut non vérifiable pour le moment."}
    if fournisseur.get("invoice") and fournisseur["invoice"] != facture:
        return 400, {"code": "transaction_mismatch", "message": "Transaction différente."}
    if not recharge.get("provider_uuid"):
        db.tables.topups.update_one({"_id": rid}, {"$set": {"provider_uuid": uuid_fournisseur}})
    recharge, _ = regler(rid, fournisseur, source="webhook")
    return 200, {"ok": True, "status": statut_public(recharge["status"])}


def rapprocher_ouvertes(maximum=25):
    """Tâche horaire : relit chez CamerPay les recharges restées ouvertes (notification perdue,
    onglet fermé) et ferme celles dont la création n'a jamais abouti."""
    if not camerpay.configure():
        return {"examinees": 0, "reglees": 0}
    now = maintenant()
    examinees = reglees = 0
    for recharge in list(db.tables.topups.find({})):
        if recharge.get("status") not in OUVERTS or now - recharge["created_at"] < timedelta(minutes=2):
            continue
        if not recharge.get("provider_uuid"):
            if now - recharge["created_at"] > timedelta(minutes=10):
                db.tables.topups.update_one({"_id": recharge["_id"], "status": "initiating"},
                                            {"$set": {"status": "failed", "failure_reason": "initiation_abandoned",
                                                      "updated_at": now}})
            continue
        derniere = recharge.get("last_checked_at")
        if derniere and now - derniere < timedelta(minutes=5):
            continue
        if examinees >= maximum:
            break
        examinees += 1
        try:
            _, evenement = regler(recharge["_id"], camerpay.statut(recharge["provider_uuid"]), source="rapprochement")
            reglees += 1 if evenement else 0
        except Exception:
            journal.warning("Rapprochement de %s en erreur", recharge.get("merchant_ref"), exc_info=True)
    return {"examinees": examinees, "reglees": reglees}


# --------------------------------------------------------------------------- staff
def vers_json_staff(recharge, magasin=None):
    return {
        **vers_json(recharge), "magasin_id": str(recharge.get("magasin_id")),
        "store_name": (magasin or {}).get("denomination"), "customer_email": recharge.get("customer_email"),
        "provider_uuid": recharge.get("provider_uuid"), "provider_status": recharge.get("provider_status"),
        "provider_amount": recharge.get("provider_amount"), "provider_currency": recharge.get("provider_currency"),
        "payment_method": recharge.get("payment_method"), "review_reason": recharge.get("review_reason"),
        "updated_at": iso(recharge.get("updated_at")),
    }


def lister_staff(statut=None, page=1, limite=50):
    recharges = [r for r in db.tables.topups.find({}) if not statut or statut_public(r.get("status")) == statut]
    recharges.sort(key=lambda r: r["created_at"], reverse=True)
    morceau = recharges[(page - 1) * limite:page * limite]
    magasins = {str(m["_id"]): m for m in db.tables.magasin.find({}) if any(m["_id"] == r["magasin_id"] for r in morceau)}
    return {"items": [vers_json_staff(r, magasins.get(str(r["magasin_id"]))) for r in morceau],
            "page": page, "limit": limite, "total": len(recharges)}


def resoudre(ref, decision, acteur, note=""):
    """Le staff tranche une recharge en revue : créditer (une fois) ou rejeter."""
    if decision not in ("credit", "reject"):
        raise ErreurFacturation("invalid_decision", "Décision : « credit » ou « reject ».", 400)
    rid = _id_depuis_ref(ref)
    if not rid or not db.tables.topups.find_one({"_id": rid}):
        raise ErreurFacturation("topup_not_found", "Recharge introuvable.", 404)
    with db.transaction():
        brouillon = db.tables.topups.find_one({"_id": rid})
        verrouiller_magasin(str(brouillon["magasin_id"]))
        recharge = db.tables.topups.find_one({"_id": rid})
        if recharge.get("status") != "review":
            raise ErreurFacturation("not_in_review", "Cette recharge n'est pas en revue.", 409)
        now = maintenant()
        if decision == "credit":
            resultat = db.tables.topups.update_one({"_id": rid, "status": "review"}, {"$set": {
                "status": "completed", "paid_at": now, "credited_at": now, "failure_reason": None, "updated_at": now}})
            if resultat.modified_count == 1:
                credit.appliquer(
                    str(recharge["magasin_id"]), "topup", int(recharge["amount_usd_micros"]),
                    ledger_ref=_ref_credit(recharge["merchant_ref"]), description="Lumistok - recharge de credit",
                    created_by=(acteur or {}).get("_id"),
                    meta={"topup_invoice_id": recharge["merchant_ref"], "amount_xaf": recharge.get("amount_xaf"),
                          "source": "staff", "note": (note or "")[:300]})
        else:
            db.tables.topups.update_one({"_id": rid, "status": "review"}, {"$set": {
                "status": "failed", "failure_reason": (note or "rejected_by_staff")[:300], "updated_at": now}})
        recharge = db.tables.topups.find_one({"_id": rid})
    audit("topup.resolved", acteur=acteur, cible_type="topup", cible_id=ref, magasin_id=recharge["magasin_id"],
          details={"decision": decision, "note": (note or "")[:300], "amount_usd_micros": recharge.get("amount_usd_micros")})
    return recharge
