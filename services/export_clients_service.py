"""Exports Excel des clients, avec l'en-tête de l'entreprise.

- liste des clients (tous, ou seulement ceux qui doivent de l'argent) ;
- relevé des dettes d'un client : dette d'avant Lumistock et chaque vente
  impayée (articles, payé, reste, ancienneté).

Même en-tête que les PDF : logo, dénomination, raison sociale, adresse,
téléphone, email, RCCM et NIU, puis le titre et la date d'édition. Pour un
gérant, le document porte aussi le nom de sa boutique.
"""

import io
import os
from datetime import datetime

from flask import current_app
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from utils.heure import maintenant as heure_magasin
from utils.pays import devise_magasin

VIOLET = "3B0764"
VIOLET_CLAIR = "F3E8FF"
GRIS = "64748B"
FORMAT_ARGENT = '#,##0 "{devise}";-#,##0 "{devise}";"–"'
BORDURE = Border(bottom=Side(style="thin", color="E2E8F0"))


def _devise(magasin):
    d = devise_magasin(magasin)
    return "FCFA" if d in ("XAF", "XOF") else d


def _texte(v):
    return v.strip() if isinstance(v, str) and v.strip() else None


def lignes_entreprise(magasin):
    """Identité et coordonnées de l'entreprise (comme l'en-tête des PDF)."""
    m = magasin or {}
    adresse = ", ".join(filter(None, [_texte(m.get("adresse_ligne_1") or m.get("adresse")), _texte(m.get("adresse_ligne_2")),
                                      _texte(m.get("quartier")), _texte(m.get("ville")), _texte(m.get("pays"))]))
    juridique = " · ".join(filter(None, [_texte(m.get("forme_juridique")), _texte(m.get("raison_sociale"))]))
    from services.profil_magasin_service import libelles_legaux
    from utils.pays import code_pays

    # RCCM / NIU dans l'espace OHADA, SIREN / TVA en France, générique ailleurs.
    immat, fiscal = libelles_legaux(code_pays(m), court=True)
    legal = " · ".join(filter(None, [
        f"{immat} : {m['numero_immatriculation']}" if _texte(m.get("numero_immatriculation")) else None,
        f"{fiscal} : {m['numero_fiscal']}" if _texte(m.get("numero_fiscal")) else None,
    ]))
    contact = " · ".join(filter(None, [_texte(m.get("telephone")), _texte(m.get("email")), _texte(m.get("site_web"))]))
    return [l for l in (juridique, adresse, contact, legal) if l]


def _logo(ws, magasin):
    """Logo de l'entreprise en haut à droite (facultatif : sans Pillow ou sans fichier, rien)."""
    nom = (magasin or {}).get("logo")
    if not nom:
        return
    try:
        from openpyxl.drawing.image import Image
        chemin = os.path.join(current_app.config["UPLOAD_FOLDER"], os.path.basename(str(nom)))
        if not os.path.isfile(chemin):
            return
        image = Image(chemin)
        hauteur = 56
        image.width, image.height = int(image.width * hauteur / max(image.height, 1)), hauteur
        ws.add_image(image, "A1")
    except Exception:  # Pillow absent ou image illisible : l'export reste valable sans logo.
        return


def _entete(ws, magasin, titre, sous_titre, nb_colonnes, boutique=None):
    """Bloc d'en-tête ; renvoie la ligne où commence le tableau."""
    m = magasin or {}
    a_logo = bool(m.get("logo"))
    col = 3 if a_logo else 1  # le texte se décale si le logo occupe les premières colonnes
    ws.cell(row=1, column=col, value=m.get("denomination") or "Lumistock").font = Font(size=16, bold=True, color=VIOLET)
    ligne = 2
    for texte in lignes_entreprise(m):
        ws.cell(row=ligne, column=col, value=texte).font = Font(size=9, color=GRIS)
        ligne += 1
    if boutique:
        ws.cell(row=ligne, column=col, value=f"Boutique : {boutique}").font = Font(size=9, bold=True, color=VIOLET)
        ligne += 1
    if a_logo:
        _logo(ws, m)
        ligne = max(ligne, 5)
    ligne += 1
    ws.cell(row=ligne, column=1, value=titre).font = Font(size=13, bold=True, color="0F172A")
    ws.cell(row=ligne + 1, column=1,
            value=f"{sous_titre} · édité le {heure_magasin().strftime('%d/%m/%Y à %H:%M')}").font = Font(size=9, color=GRIS)
    # Bande violette sous le titre
    for c in range(1, nb_colonnes + 1):
        ws.cell(row=ligne + 2, column=c).fill = PatternFill("solid", fgColor=VIOLET)
    ws.row_dimensions[ligne + 2].height = 3
    return ligne + 4


def _tableau(ws, debut, colonnes, lignes, total=None, devise="FCFA"):
    """colonnes : [(titre, largeur, type)] avec type 'texte' | 'argent' | 'nombre' | 'date'."""
    for i, (titre, largeur, _) in enumerate(colonnes, start=1):
        cellule = ws.cell(row=debut, column=i, value=titre)
        cellule.font = Font(bold=True, color="FFFFFF", size=10)
        cellule.fill = PatternFill("solid", fgColor=VIOLET)
        cellule.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = largeur
    ws.row_dimensions[debut].height = 28
    ligne = debut + 1
    for n, valeurs in enumerate(lignes):
        for i, ((_, _, type_), valeur) in enumerate(zip(colonnes, valeurs), start=1):
            cellule = ws.cell(row=ligne, column=i, value=valeur)
            cellule.border = BORDURE
            cellule.alignment = Alignment(vertical="top", wrap_text=type_ == "texte")
            if type_ == "argent":
                cellule.number_format = FORMAT_ARGENT.format(devise=devise)
            elif type_ == "nombre":
                cellule.number_format = "#,##0"
            elif type_ == "date":
                cellule.number_format = "DD/MM/YYYY"
            if n % 2 == 1:
                cellule.fill = PatternFill("solid", fgColor="FAF5FF")
        ligne += 1
    if total:
        for i, ((_, _, type_), valeur) in enumerate(zip(colonnes, total), start=1):
            cellule = ws.cell(row=ligne, column=i, value=valeur)
            cellule.font = Font(bold=True, color=VIOLET)
            cellule.fill = PatternFill("solid", fgColor=VIOLET_CLAIR)
            if type_ == "argent":
                cellule.number_format = FORMAT_ARGENT.format(devise=devise)
            elif type_ == "nombre":
                cellule.number_format = "#,##0"
        ligne += 1
    ws.freeze_panes = ws.cell(row=debut + 1, column=1)
    return ligne


def libelle_article(a):
    """« 3 × Riz », ou « 1 Palette (84) de supermont 1.5L » pour un conditionnement."""
    quantite, facteur = float(a.get("quantite") or 0), int(a.get("facteur") or 1)
    if a.get("conditionnement") and facteur > 1:
        cartons = quantite / facteur
        if cartons == int(cartons):
            return f"{int(cartons)} {a['conditionnement']} ({facteur}) de {a['nom']}"
        return f"{quantite:g} × {a['nom']} (d'un {a['conditionnement']} entamé)"
    return f"{quantite:g} × {a['nom']}"


def _sans_na(*valeurs):
    """Ville, quartier… sans les valeurs vides ni « N/A » (client par défaut)."""
    return ", ".join(v for v in valeurs if v and str(v).strip().upper() not in ("N/A", "NA", "-"))


def _date(valeur):
    if isinstance(valeur, datetime):
        return valeur
    if isinstance(valeur, str) and valeur:
        try:
            return datetime.fromisoformat(valeur.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _fichier(wb):
    flux = io.BytesIO()
    wb.save(flux)
    flux.seek(0)
    return flux


def _mise_en_page(ws):
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_options.horizontalCentered = True


# --------------------------------------------------------------------------- liste des clients
def excel_clients(clients, magasin, dettes_seulement=False, boutique=None):
    """Liste des clients (format de get_clients_magasins) en Excel."""
    devise = _devise(magasin)
    if dettes_seulement:
        clients = [c for c in clients if (c.get("dette") or 0) > 0.004]
        clients.sort(key=lambda c: c.get("dette") or 0, reverse=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "Clients endettés" if dettes_seulement else "Clients"
    colonnes = [("Client", 28, "texte"), ("Téléphone", 18, "texte"), ("Ville / quartier", 24, "texte"),
                ("Ventes", 9, "nombre"), ("Montant acheté", 17, "argent"), ("Dette totale", 17, "argent"),
                ("dont dette d'avant Lumistock", 18, "argent"), ("Solde du compte", 16, "argent"), ("Client depuis", 13, "date")]
    titre = "Clients qui ont des dettes" if dettes_seulement else "Liste des clients"
    total_dette = sum(c.get("dette") or 0 for c in clients)
    debut = _entete(ws, magasin, titre, f"{len(clients)} client(s) · total dû : {total_dette:,.0f} {devise}".replace(",", " "),
                    len(colonnes), boutique)
    lignes = [[
        c.get("nom") or "", c.get("telephone") or "",
        _sans_na(c.get("ville"), c.get("quartier")),
        c.get("nombre_livraisons") or 0, round(c.get("montant_total") or 0, 2), round(c.get("dette") or 0, 2),
        round(c.get("dette_ouverture") or 0, 2), round(c.get("montant_en_caisse") or 0, 2), _date(c.get("created_at")),
    ] for c in clients]
    total = ["TOTAL", "", "", sum(l[3] for l in lignes), sum(l[4] for l in lignes), sum(l[5] for l in lignes),
             sum(l[6] for l in lignes), sum(l[7] for l in lignes), ""]
    _tableau(ws, debut, colonnes, lignes, total if lignes else None, devise)
    _mise_en_page(ws)
    return _fichier(wb)


# --------------------------------------------------------------------------- relevé des dettes d'un client
def excel_dettes_client(situation, client, magasin, boutique=None):
    """Relevé des dettes d'un client (format de compte_client_service.situation_client)."""
    devise = _devise(magasin)
    wb = Workbook()
    ws = wb.active
    ws.title = "Relevé des dettes"
    colonnes = [("Date", 13, "date"), ("Référence", 16, "texte"), ("Détail", 46, "texte"), ("Vendeur", 18, "texte"),
                ("Montant", 15, "argent"), ("Payé", 15, "argent"), ("Reste dû", 15, "argent"), ("Ancienneté (jours)", 12, "nombre")]
    nom = client.get("nom") or "Client"
    debut = _entete(ws, magasin, f"Relevé des dettes — {nom}",
                    " · ".join(filter(None, [client.get("telephone"), _sans_na(client.get("ville"), client.get("quartier"))]))
                    or "Client", len(colonnes), boutique)

    lignes = []
    dette = situation.get("dette_ouverture")
    if dette and (dette.get("reste") or 0) > 0.004:
        origine = _date(dette.get("date_origine")) or _date(dette.get("created_at"))
        lignes.append([origine, "Dette d'ouverture", dette.get("note") or "Dette d'avant Lumistock (cahier de crédit)", "",
                       dette.get("montant") or 0, dette.get("montant_paye") or 0, dette.get("reste") or 0,
                       (heure_magasin() - origine).days if origine else None])
    for v in situation.get("ventes_impayees") or []:
        articles = ", ".join(libelle_article(a) for a in v.get("articles") or [])
        lignes.append([_date(v.get("date")), v.get("facture"), articles or "Vente", v.get("vendeur") or "",
                       v.get("montant_total") or 0, v.get("montant_paye") or 0, v.get("reste") or 0, v.get("jours")])
    total = ["TOTAL DÛ", "", f"{len(lignes)} dette(s)", "", sum(l[4] for l in lignes), sum(l[5] for l in lignes),
             situation.get("total_du") or 0, ""]
    fin = _tableau(ws, debut, colonnes, lignes, total if lignes else None, devise)

    # Avance sur le compte du client, à déduire de ses prochains achats.
    avance = situation.get("avance") or 0
    if avance > 0.004:
        ws.cell(row=fin + 1, column=1, value="Avance sur le compte du client (utilisable sur ses prochains achats) :").font = Font(italic=True, color=GRIS)
        c = ws.cell(row=fin + 1, column=7, value=avance)
        c.number_format = FORMAT_ARGENT.format(devise=devise)
        c.font = Font(bold=True, color="047857")
    if not lignes:
        ws.cell(row=debut + 1, column=1, value="Ce client ne doit rien.").font = Font(italic=True, color=GRIS)
    _mise_en_page(ws)
    return _fichier(wb)
