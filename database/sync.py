"""Synchronisation de Lumistok Desktop : tables synchronisées et journal des suppressions.

Lumistok Desktop garde une copie SQLite des données du magasin et l'échange
avec le serveur par ``/sync/pull`` et ``/sync/push`` (routes/sync_routes.py).

Direction de chaque table :
- ``both`` : modifiée sur l'ordinateur et sur le serveur ;
- ``pull`` : envoyée par le serveur seulement (magasin, comptes, facturation) ;
- ``push`` : envoyée par l'ordinateur seulement (journaux).
Une table absente de ``SYNC_TABLES`` n'est jamais synchronisée.

``counters`` : compteurs fusionnés par différence (serveur += ligne - base),
pour que deux ventes faites hors ligne sur deux ordinateurs soient gardées.
``merge_lists`` : historiques JSON fusionnés par union de leurs entrées.
"""

from datetime import datetime

from bson import ObjectId

BOTH, PULL, PUSH = "both", "pull", "push"

# Ordre = ordre d'envoi du pull (le magasin et ses comptes d'abord).
SYNC_TABLES = {
    "magasin": {"direction": BOTH},
    "users": {"direction": PULL},
    "categories": {"direction": BOTH},
    "unites": {"direction": BOTH},
    "fournisseurs": {"direction": BOTH},
    "produits": {"direction": BOTH, "counters": ["quantite"], "merge_lists": ["mouvements_stock"]},
    "clients": {"direction": BOTH, "counters": ["montant_en_caisse"]},
    "approvisionnements": {"direction": BOTH},
    "stocks_livreur": {"direction": BOTH, "counters": ["quantite"]},
    "livraisons": {"direction": BOTH, "counters": ["montant_paye"], "merge_lists": ["paiements"]},
    "retours_livraison": {"direction": BOTH},
    "ristournes": {"direction": BOTH},
    "charges": {"direction": BOTH},
    "assets": {"direction": BOTH},
    "factures_fournisseurs": {"direction": BOTH, "counters": ["montant_paye"],
                              "merge_lists": ["paiements", "avoirs", "pieces_jointes"]},
    "releves_bancaires": {"direction": BOTH},
    "clotures": {"direction": BOTH},
    "sessions_caisse": {"direction": BOTH},
    "operations_fiscales": {"direction": BOTH},
    "dettes_ouverture": {"direction": BOTH, "counters": ["montant_paye"], "merge_lists": ["paiements"]},
    "numeros_serie": {"direction": BOTH, "merge_lists": ["historique"]},
    "financements": {"direction": BOTH},
    # Facturation et licence : décidées par le serveur.
    "plans": {"direction": PULL, "global": True},
    "subscriptions": {"direction": PULL},
    "credit_accounts": {"direction": PULL},
    "credit_ledger": {"direction": PULL},
    "topups": {"direction": PULL},
    "invoices": {"direction": PULL},
    "platform_settings": {"direction": PULL, "global": True},
    "images_staff": {"direction": PULL, "global": True},
    # Connexions faites sur l'ordinateur. Le journal d'audit, lui, n'est écrit que par le serveur.
    "connexions": {"direction": PUSH},
    # Suppressions définitives faites sur l'ordinateur (voir noter_suppression).
    "sync_deletions": {"direction": PUSH},
}

# Données que les écrans réservent à l'administrateur et aux managers : un
# gérant ne les reçoit pas et ne les envoie pas.
TABLES_RESPONSABLES = {
    "approvisionnements", "charges", "assets", "factures_fournisseurs", "releves_bancaires", "clotures",
    "operations_fiscales", "financements", "credit_accounts", "credit_ledger", "topups", "invoices",
}

# Champs du magasin que seul le serveur décide (licence, activation, archivage).
MAGASIN_PROTEGES = ("licence", "is_active", "active", "created_by_staff", "deleted_at")


def direction(table_name):
    regle = SYNC_TABLES.get(table_name)
    return regle["direction"] if regle else None


def schema_public():
    """Réponse de GET /sync/schema."""
    return [{
        "name": nom,
        "direction": regle["direction"],
        "counters": list(regle.get("counters", [])),
        "merge_lists": list(regle.get("merge_lists", [])),
    } for nom, regle in SYNC_TABLES.items()]


def noter_suppression(connection, table, documents):
    """Journalise la suppression définitive de lignes synchronisées.

    Une ligne supprimée (et non mise à la corbeille) ne laisse aucune trace :
    sans ce journal, l'autre côté la garderait pour toujours.
    """
    if direction(table.name) != BOTH or not documents:
        return
    from database.schema import tables
    from database.codec import to_row

    journal = tables["sync_deletions"]
    maintenant = datetime.utcnow()
    for document in documents:
        magasin_id = document.get("magasin_id")
        if table.name == "magasin":
            magasin_id = document.get("_id")
        elif table.name == "stocks_livreur" and not magasin_id:
            users = tables["users"]
            ligne = connection.execute(
                users.select().with_only_columns(users.c.magasin_id)
                .where(users.c._id == str(document.get("livreur_id")))).first()
            magasin_id = ligne[0] if ligne else None
        connection.execute(journal.insert().values(**to_row(journal, {
            "_id": ObjectId(), "table_name": table.name, "row_id": str(document["_id"]),
            "magasin_id": str(magasin_id) if magasin_id else None,
            "created_at": maintenant, "updated_at": maintenant,
        })))
