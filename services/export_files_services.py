import io
from openpyxl import Workbook
from datetime import datetime
#__________________________________________________________
#                                                          |
# Exportations des données du manager sous format excel    |
#__________________________________________________________|

def _date_export(valeur):
    """Date lisible « AAAA-MM-JJ HH:MM » : la liste des clients donne une date
    ISO en texte (avec « Z »), d'autres appels un objet datetime."""
    if not valeur:
        return ""
    if hasattr(valeur, "strftime"):
        return valeur.strftime("%Y-%m-%d %H:%M")
    texte = str(valeur).replace("T", " ")
    return texte[:16]

def export_produits_to_excel(produits):
    """Articles au format du fichier d'import (mêmes en-têtes, même ordre) : un
    export se corrige puis se ré-importe dans un autre magasin. « État » et
    « Date de création » sont ajoutés en fin de ligne et ignorés à l'import."""
    from bson import ObjectId
    from extensions import db
    from services.import_files_services import COLONNES_EXPORT_SEULEMENT, COLONNES_IMPORT, _entetes, valeurs_export

    magasins = {str(p.get("magasin_id")) for p in produits if p.get("magasin_id")}
    fournisseurs = {}
    for magasin_id in magasins:
        if ObjectId.is_valid(magasin_id):
            for f in db.tables.fournisseurs.find({"magasin_id": ObjectId(magasin_id)}, {"nom": 1}):
                fournisseurs[str(f["_id"])] = f.get("nom")

    wb = Workbook()
    ws = wb.active
    ws.title = "Articles"
    _entetes(ws, [e for e, *_ in COLONNES_IMPORT] + COLONNES_EXPORT_SEULEMENT,
             [e for e, _, o, *_ in COLONNES_IMPORT if o])
    for p in produits:
        ws.append(valeurs_export(p, fournisseurs))

    file_stream = io.BytesIO()
    wb.save(file_stream)
    file_stream.seek(0)
    return file_stream




def export_clients_to_excel(clients):
    wb = Workbook()
    ws = wb.active
    ws.title = "Clients"

    headers = [
        "Nom", "Téléphone", "Quartier", "Ville",
        "Nombre de Livraisons", "Montant Total",
        "Créé par", "Créé le"
    ]
    ws.append(headers)

    for c in clients:
        ws.append([
            c.get("nom", ""),
            c.get("telephone", ""),
            c.get("quartier", ""),
            c.get("ville", ""),
            c.get("nombre_livraisons", 0),
            c.get("montant_total", 0),
            f"{c.get('created_by_name', '')} {c.get('created_by_first_name', '')}",
            _date_export(c.get("created_at")),
        ])

    file_stream = io.BytesIO()
    wb.save(file_stream)
    file_stream.seek(0)
    return file_stream




def export_livraisons_to_excel(livraisons):
    from openpyxl import Workbook
    import io

    wb = Workbook()
    ws = wb.active
    ws.title = "Livraisons"

    headers = [
        "Client", "Téléphone", "Ville", "Quartier",
        "Montant Total", "Montant Payé", "Montant Restant",
        "Quantité", "Statut Paiement", "État de la vente",
        "Date Commande", "Créé le"
    ]
    ws.append(headers)

    def process_livraison(livraison):
        """Ajoute une ligne au tableau Excel à partir d'une livraison dict"""
        client = livraison.get("client", {})
        ws.append([
            client.get("nom", ""),
            client.get("telephone", ""),
            client.get("ville", ""),
            client.get("quartier", ""),
            livraison.get("montant_total", 0),
            livraison.get("montant_paye", 0),
            livraison.get("montant_restant", 0),
            livraison.get("quantite", 0),
            livraison.get("statut_paiement", ""),
            livraison.get("etat_libelle") or livraison.get("statut_livraison", ""),
            livraison.get("date_commande", ""),
            livraison.get("created_at", ""),
        ])

    def flatten_and_process(obj):
        """Gère récursivement les cas de liste imbriquée ou dict"""
        if isinstance(obj, list):
            for item in obj:
                flatten_and_process(item)
        elif isinstance(obj, dict):
            process_livraison(obj)
        else:
            print("⚠️ Élément inattendu ignoré :", repr(obj))

    flatten_and_process(livraisons)

    file_stream = io.BytesIO()
    wb.save(file_stream)
    file_stream.seek(0)
    return file_stream

#__________________________________________________________
#                                                          |
# Exportations des données du livreur sous format excel    |
#__________________________________________________________|







#__________________________________________________________
#                                                          |
# Exportations des données du staff sous format excel      |
#__________________________________________________________|

def export_magasins_to_excel(magasins):
    from openpyxl import Workbook
    import io

    wb = Workbook()
    ws = wb.active
    ws.title = "Magasins"

    headers = [
        "Nom Magasin", "Adresse", "Téléphone", "Date de création",
        "Nombre d'utilisateurs", "Utilisateurs (noms)"
    ]
    ws.append(headers)

    for m in magasins:
        utilisateurs = m.get("utilisateurs", [])
        noms_utilisateurs = ", ".join(
            " ".join(part for part in (u.get("first_name"), u.get("name")) if part)
            for u in utilisateurs
        )
        adresse = ", ".join(
            part for part in (m.get("adresse_ligne_1"), m.get("quartier"), m.get("ville"), m.get("pays")) if part
        )

        ws.append([
            m.get("denomination", ""),
            adresse,
            m.get("telephone", ""),
            m.get("created_at").strftime("%Y-%m-%d %H:%M") if isinstance(m.get("created_at"), datetime) else "",
            len(utilisateurs),
            noms_utilisateurs
        ])

    file_stream = io.BytesIO()
    wb.save(file_stream)
    file_stream.seek(0)
    return file_stream
    