"""Factures d'abonnement, profil de facturation et page imprimable.

Numéro ``LUMISTOK-<année>-<séquence sur 5 chiffres>`` : séquence par année, prise
dans une ligne de compteur incrémentée sous verrou dans la transaction de la
facture. Si la transaction échoue, le compteur est annulé avec elle : pas de
trou ; deux factures simultanées passent l'une après l'autre : pas de doublon
(et la contrainte d'unicité du numéro est le dernier rempart).
"""
from html import escape

from bson import ObjectId
from sqlalchemy.exc import IntegrityError

from database.schema_billing import id_compteur
from extensions import db
from services.billing_core import (
    EMAIL_RE, MICROS, ErreurFacturation, iso, maintenant, micros_vers_xaf, oid, usd,
)

PREFIXE = "LUMISTOK"
TYPES_FACTURE = {"subscribe": "Abonnement", "upgrade": "Mise à niveau", "renewal": "Renouvellement"}
CHAMPS_PROFIL = {"legal_name": 160, "address": 300, "city": 120, "country": 120, "tax_id": 80, "billing_email": 160}


# --------------------------------------------------------------------------- numéros
def prochain_numero(annee):
    """Numéro suivant de l'année ; à appeler dans la transaction qui crée la facture."""
    compteurs = db.tables.invoice_counters
    cle = id_compteur(annee)
    for _ in range(3):
        compteur = compteurs.find_one_and_update({"_id": cle}, {"$inc": {"last_seq": 1}}, return_document=True)
        if compteur:
            return f"{PREFIXE}-{annee}-{int(compteur['last_seq']):05d}"
        try:
            compteurs.insert_one({"_id": cle, "year": annee, "last_seq": 0, "created_at": maintenant()})
        except IntegrityError:
            pass  # créé entre-temps par une autre transaction : on relit
    raise ErreurFacturation("invoice_counter_busy", "Numérotation momentanément indisponible, réessayez.", 503)


# --------------------------------------------------------------------------- profil
def _profil_par_defaut(magasin):
    adresse = " ".join(str(magasin.get(c)) for c in ("adresse_ligne_1", "adresse_ligne_2") if magasin.get(c)).strip()
    return {
        "legal_name": magasin.get("raison_sociale") or magasin.get("denomination") or "",
        "address": adresse or magasin.get("quartier") or "", "city": magasin.get("ville") or "",
        "country": magasin.get("pays") or "", "tax_id": magasin.get("numero_fiscal") or "",
        "billing_email": magasin.get("email") or "",
    }


def profil(magasin_id):
    """Profil enregistré, sinon celui du magasin (pré-rempli)."""
    magasin = db.tables.magasin.find_one({"_id": oid(magasin_id)}) or {}
    abonnement = db.tables.subscriptions.find_one({"_id": oid(magasin_id)}) or {}
    enregistre = abonnement.get("billing_profile")
    base = _profil_par_defaut(magasin)
    if isinstance(enregistre, dict):
        base.update({k: str(enregistre.get(k) or "") for k in CHAMPS_PROFIL})
    return {"nom_magasin": magasin.get("denomination") or "", **base}


def profil_public(magasin_id):
    return {k: v for k, v in profil(magasin_id).items() if k in CHAMPS_PROFIL}


def modifier_profil(magasin_id, donnees):
    if not isinstance(donnees, dict):
        raise ErreurFacturation("invalid_body", "Corps de requête invalide.", 400)
    nouveau = {}
    for champ, maximum in CHAMPS_PROFIL.items():
        valeur = donnees.get(champ, "")
        if valeur is not None and not isinstance(valeur, str):
            raise ErreurFacturation("invalid_profile", f"Champ « {champ} » invalide.", 400)
        valeur = (valeur or "").strip()
        if len(valeur) > maximum:
            raise ErreurFacturation("invalid_profile", f"Champ « {champ} » trop long ({maximum} caractères maximum).", 400)
        nouveau[champ] = valeur
    if nouveau["billing_email"] and not EMAIL_RE.match(nouveau["billing_email"]):
        raise ErreurFacturation("invalid_profile", "Adresse email de facturation invalide.", 400)
    from services import billing_abonnement
    with db.transaction():
        billing_abonnement.assurer_abonnement(magasin_id)
        db.tables.subscriptions.update_one({"_id": oid(magasin_id)},
                                           {"$set": {"billing_profile": nouveau, "updated_at": maintenant()}})
    return profil_public(magasin_id)


# --------------------------------------------------------------------------- création
def creer(magasin_id, genre, plan, periode, lignes, montant_micros, debut, fin, taux_micros, ledger_ref):
    """Crée la facture payée d'une opération d'abonnement (transaction en cours)."""
    maintenant_utc = maintenant()
    facture = {
        "magasin_id": oid(magasin_id), "invoice_number": prochain_numero(maintenant_utc.year),
        "kind": genre, "plan_code": plan["code"], "period": periode, "lines": lignes,
        "amount_micros": int(montant_micros), "amount_xaf": micros_vers_xaf(montant_micros, taux_micros),
        "rate_micros": taux_micros or None, "status": "paid", "issued_at": maintenant_utc,
        "period_start": debut, "period_end": fin, "ledger_ref": ledger_ref,
        "billing_snapshot": {**profil(magasin_id), "plan_name": plan.get("name")},
        "created_at": maintenant_utc,
    }
    facture["_id"] = db.tables.invoices.insert_one(facture).inserted_id
    return facture


# --------------------------------------------------------------------------- lecture
def vers_json(facture):
    taux = facture.get("rate_micros")
    snapshot = facture.get("billing_snapshot") or {}
    donnees = {
        "id": str(facture["_id"]), "number": facture.get("invoice_number"), "kind": facture.get("kind"),
        "plan_code": facture.get("plan_code"), "plan_name": snapshot.get("plan_name"),
        "period": facture.get("period"), "status": facture.get("status"),
        "lines": [{**ligne} for ligne in facture.get("lines") or []],
        "amount_micros": int(facture.get("amount_micros") or 0), "amount_usd": usd(int(facture.get("amount_micros") or 0)),
        "amount_xaf": facture.get("amount_xaf"), "usd_to_xaf": taux / MICROS if taux else None,
        "rate": taux / MICROS if taux else None,
        "issued_at": iso(facture.get("issued_at")), "period_start": iso(facture.get("period_start")),
        "period_end": iso(facture.get("period_end")),
        "billing": {k: snapshot.get(k, "") for k in ("nom_magasin", *CHAMPS_PROFIL)},
    }
    donnees["billing_details"] = donnees["billing"]
    return donnees


def lister(magasin_id):
    factures = db.tables.invoices.find({"magasin_id": oid(magasin_id)})
    return sorted(factures, key=lambda f: (f.get("issued_at"), f.get("invoice_number") or ""), reverse=True)


def trouver(magasin_id, identifiant):
    """Facture du magasin par identifiant ou par numéro ; jamais celle d'un autre magasin."""
    magasin = oid(magasin_id)
    if ObjectId.is_valid(identifiant):
        facture = db.tables.invoices.find_one({"_id": ObjectId(identifiant), "magasin_id": magasin})
        if facture:
            return facture
    for facture in db.tables.invoices.find({"magasin_id": magasin}):
        if facture.get("invoice_number") == identifiant:
            return facture
    raise ErreurFacturation("invoice_not_found", "Facture introuvable.", 404)


# --------------------------------------------------------------------------- page imprimable
def _e(valeur):
    return escape("" if valeur is None else str(valeur), quote=True)


def _usd(micros):
    cents = (2 * abs(micros) + 10_000) // 20_000
    return f"{'-' if micros < 0 else ''}{cents // 100}.{cents % 100:02d} USD"


def _date(valeur):
    return valeur.strftime("%d/%m/%Y") if valeur else ""


def page_html(facture):
    """Facture imprimable (Ctrl+P -> PDF) : HTML autonome, aucune ressource externe,
    toute valeur insérée est échappée."""
    donnees = vers_json(facture)
    facturation = donnees["billing"]
    taux = donnees["usd_to_xaf"]
    lignes = "".join(
        f"<tr><td>{_e(ligne.get('description'))}</td><td class=\"n\">{_e(ligne.get('quantity', 1))}</td>"
        f"<td class=\"n\">{_e(_usd(int(ligne.get('unit_micros') or 0)))}</td>"
        f"<td class=\"n\">{_e(_usd(int(ligne.get('amount_micros') or 0)))}</td></tr>"
        for ligne in donnees["lines"])
    fcfa = ""
    if donnees["amount_xaf"] is not None and taux:
        francs = f"{donnees['amount_xaf']:,}".replace(",", " ")
        cours = f"{taux:.2f}"
        fcfa = (f"<p class=\"note\">Équivalent : environ {_e(francs)} FCFA "
                f"(taux du jour d'émission : 1 USD = {_e(cours)} FCFA).</p>")
    adresse = "<br>".join(_e(facturation.get(c)) for c in ("address", "city", "country") if facturation.get(c))
    identifiants = f"<br>N° fiscal : {_e(facturation['tax_id'])}" if facturation.get("tax_id") else ""
    contact = f"<br>{_e(facturation['billing_email'])}" if facturation.get("billing_email") else ""
    titre = f"Facture {_e(donnees['number'])}"
    return f"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{titre} - Lumistok</title>
<style>
body{{font-family:Arial,Helvetica,sans-serif;color:#0F172A;margin:0;background:#F4F1F8}}
.page{{max-width:800px;margin:24px auto;background:#fff;padding:40px;border-top:6px solid #3b0764}}
h1{{font-size:22px;margin:0 0 4px}} .marque{{font-size:26px;font-weight:700;color:#3b0764;letter-spacing:.5px}}
.entete{{display:flex;justify-content:space-between;gap:24px;margin-bottom:32px}}
.cadre{{background:#FAF5FF;border-radius:8px;padding:14px 16px;font-size:14px;line-height:21px}}
table{{width:100%;border-collapse:collapse;margin-top:8px;font-size:14px}}
th{{text-align:left;background:#3b0764;color:#fff;padding:9px 10px}} td{{padding:9px 10px;border-bottom:1px solid #EDE9F2}}
.n{{text-align:right;white-space:nowrap}} th.n{{text-align:right}}
.total{{text-align:right;font-size:18px;font-weight:700;margin-top:18px}} .note{{font-size:13px;color:#475569}}
.paye{{display:inline-block;border:2px solid #15803d;color:#15803d;padding:2px 10px;border-radius:6px;font-weight:700;font-size:13px}}
.pied{{margin-top:36px;font-size:12px;color:#64748b;border-top:1px solid #EDE9F2;padding-top:12px}}
@media print{{body{{background:#fff}} .page{{margin:0;max-width:none;padding:0;border-top:0}}}}
</style></head><body><div class="page">
<div class="entete"><div><div class="marque">Lumistok</div><div class="note">Gestion de stock et de ventes</div></div>
<div style="text-align:right"><h1>{titre}</h1><div class="note">Émise le {_e(_date(facture.get('issued_at')))}</div>
<div class="paye">PAYÉE</div></div></div>
<div class="cadre"><strong>Facturé à</strong><br>{_e(facturation.get('legal_name') or facturation.get('nom_magasin'))}<br>{adresse}{identifiants}{contact}</div>
<p class="note">Plan : {_e(donnees['plan_name'] or donnees['plan_code'])} ({'annuel' if donnees['period'] == 'yearly' else 'mensuel'})
 - {_e(TYPES_FACTURE.get(donnees['kind'], donnees['kind']))} - période du {_e(_date(facture.get('period_start')))} au {_e(_date(facture.get('period_end')))}</p>
<table><thead><tr><th>Description</th><th class="n">Qté</th><th class="n">Prix unitaire</th><th class="n">Montant</th></tr></thead>
<tbody>{lignes}</tbody></table>
<div class="total">Total payé : {_e(_usd(donnees['amount_micros']))}</div>{fcfa}
<div class="pied">Payé avec le crédit du compte Lumistok. Facture {_e(donnees['number'])}. Pour toute question, répondez depuis le support de l'application Lumistok.</div>
</div></body></html>"""
