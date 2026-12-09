"""Crédit du magasin : solde et journal (``credit_ledger``).

Un seul solde par magasin (``credit_accounts``, ``_id`` = identifiant du
magasin) et un journal de mouvements signés. Toute écriture se fait dans une
transaction qui a déjà verrouillé la ligne du magasin
(``billing_core.verrouiller_magasin``) : le solde est lu, contrôlé puis écrit
sans qu'une autre opération puisse s'intercaler. La contrainte d'unicité de
``ledger_ref`` empêche en dernier recours d'enregistrer deux fois un même
mouvement (une même recharge, un même renouvellement).
"""
from extensions import db
from services.billing_core import (
    CreditInsuffisant, ErreurFacturation, iso, maintenant, oid, usd,
)

TYPES = ("topup", "subscription", "upgrade", "refund", "adjustment")


def solde(magasin_id):
    compte = db.tables.credit_accounts.find_one({"_id": oid(magasin_id)})
    return int((compte or {}).get("solde_micros") or 0)


def appliquer(magasin_id, type_mouvement, montant_micros, ledger_ref=None, description=None,
              created_by=None, meta=None):
    """Ajoute un mouvement signé et retourne la ligne du journal.

    À appeler dans ``db.transaction()`` après ``verrouiller_magasin``.

    :raises CreditInsuffisant: un débit qui rendrait le solde négatif.
    """
    if type_mouvement not in TYPES:
        raise ErreurFacturation("invalid_ledger_type", "Type de mouvement inconnu.", 500)
    if not isinstance(montant_micros, int) or isinstance(montant_micros, bool) or montant_micros == 0:
        raise ErreurFacturation("invalid_amount", "Montant invalide.", 400)
    mid = oid(magasin_id)
    comptes = db.tables.credit_accounts
    compte = comptes.find_one({"_id": mid})
    actuel = int((compte or {}).get("solde_micros") or 0)
    nouveau = actuel + montant_micros
    if nouveau < 0:
        raise CreditInsuffisant(actuel, -montant_micros)
    maintenant_utc = maintenant()
    if compte is None:
        comptes.insert_one({"_id": mid, "magasin_id": mid, "solde_micros": nouveau,
                            "created_at": maintenant_utc, "updated_at": maintenant_utc})
    else:
        comptes.update_one({"_id": mid}, {"$set": {"solde_micros": nouveau, "updated_at": maintenant_utc}})
    ligne = {
        "magasin_id": mid, "type": type_mouvement, "montant_micros": montant_micros,
        "solde_apres_micros": nouveau, "ledger_ref": ledger_ref, "description": description,
        "created_by": None if created_by is None else str(created_by), "meta": meta or {},
        "created_at": maintenant_utc,
    }
    ligne["_id"] = db.tables.credit_ledger.insert_one(ligne).inserted_id
    return ligne


def ligne_json(ligne):
    meta = ligne.get("meta") or {}
    return {
        "id": str(ligne["_id"]), "type": ligne.get("type"),
        "montant_micros": int(ligne.get("montant_micros") or 0),
        "solde_apres_micros": int(ligne.get("solde_apres_micros") or 0),
        "reference": meta.get("invoice_number") or meta.get("topup_invoice_id"),
        "description": ligne.get("description"), "created_by": ligne.get("created_by"),
        "created_at": iso(ligne.get("created_at")), "meta": meta,
    }


def historique(magasin_id, page=1, limite=20):
    """Page du journal, du plus récent au plus ancien."""
    lignes = sorted(db.tables.credit_ledger.find({"magasin_id": oid(magasin_id)}),
                    key=lambda ligne: (ligne.get("created_at"), str(ligne["_id"])), reverse=True)
    debut = (page - 1) * limite
    solde_actuel = solde(magasin_id)
    page_lignes = [ligne_json(ligne) for ligne in lignes[debut:debut + limite]]
    return {
        "balance_micros": solde_actuel, "balance_usd": usd(solde_actuel),
        "ledger": page_lignes, "items": page_lignes,
        "page": page, "limit": limite, "total": len(lignes),
    }
