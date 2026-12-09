"""Import des articles depuis un fichier Excel.

Une seule définition des colonnes (COLONNES_IMPORT) sert à la fois :
- à lire le fichier importé ;
- au modèle Excel téléchargeable (GET /produits/import/modele) ;
- à l'aide affichée au survol du bouton « Importer Excel » (GET /produits/import/colonnes) ;
- à l'export Excel des articles (mêmes en-têtes : un export se ré-importe tel quel).

Les en-têtes sont reconnus sans tenir compte des majuscules, des accents ni des
espaces, et quelques variantes usuelles sont acceptées (« Prix » pour « Prix de
vente », « Quantité initiale » pour « Quantité »…).
"""
import io
import re
import unicodedata
from datetime import date, datetime

import pandas as pd
from bson import ObjectId
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from models.categorie_model import CategorieModel
from models.produit_model import ProduitModel, normaliser_code_barre
from utils.noms import cle_nom, nettoyer_nom

UNITE_PAR_DEFAUT = "pièce"

# (en-tête exact, clé interne, obligatoire, type, explication, exemple, variantes acceptées)
COLONNES_IMPORT = [
    ("Nom", "nom", True, "texte", "Nom de l'article, unique dans le magasin.", "Riz parfumé 25 kg",
     ("nom de l'article", "article", "produit", "designation", "libelle")),
    ("Prix de vente", "prix", True, "nombre", "Prix de vente d'une unité.", 18500,
     ("prix", "prix unitaire", "prix de vente unitaire", "pv")),
    ("Coût d'achat", "prix_achat", True, "nombre", "Prix payé au fournisseur pour une unité (0 accepté).", 16000,
     ("cout d'achat unitaire", "prix d'achat", "prix d'achat unitaire", "cout", "pa")),
    ("Quantité", "quantite", True, "entier", "Stock de départ, en unités (0 accepté).", 40,
     ("quantite initiale", "stock", "stock initial", "qte")),
    ("Unité", "unite", False, "texte", f"Unité de mesure (vide : « {UNITE_PAR_DEFAUT} »).", "sac",
     ("unite de mesure",)),
    ("Catégorie", "categorie", False, "texte", "Créée automatiquement si elle n'existe pas.", "Céréales", ()),
    ("Fournisseur", "fournisseur", False, "texte", "Nom du fournisseur ; créé s'il n'existe pas.", "Sodecoton", ()),
    ("Code-barre", "code_barre", False, "texte", "Unique dans le magasin.", "6181100023456",
     ("code barre", "codebarre", "ean", "code ean")),
    ("Description", "description", False, "texte", "Texte libre.", "Sac de riz long grain", ()),
    ("Seuil d'alerte", "seuil_alerte", False, "entier", "Alerte quand le stock descend sous ce nombre.", 5,
     ("seuil", "stock minimum", "stock min")),
    ("Date de péremption", "date_peremption", False, "date", "Format JJ/MM/AAAA.", "31/12/2027",
     ("peremption", "date d'expiration", "dlc")),
    ("Référence fournisseur", "reference_fournisseur", False, "texte", "Code de l'article chez le fournisseur.",
     "SDC-RIZ-25", ("ref fournisseur", "reference")),
]
# Colonnes ajoutées par l'export, ignorées à l'import.
COLONNES_EXPORT_SEULEMENT = ["État", "Date de création"]
MAX_LIGNES = 5000


def _cle_entete(texte):
    texte = unicodedata.normalize("NFKD", str(texte or "")).replace("’", "'")
    texte = "".join(c for c in texte if not unicodedata.combining(c)).lower()
    texte = re.sub(r"\(.*?\)|\*", " ", texte)  # « Nom (obligatoire) », « Nom * »
    return re.sub(r"[^a-z0-9']+", " ", texte).strip()


_PAR_ENTETE = {}
for _entete, _cle, *_reste in COLONNES_IMPORT:
    for _variante in (_entete, *_reste[-1]):
        _PAR_ENTETE[_cle_entete(_variante)] = _cle
_LIBELLE = {cle: entete for entete, cle, *_ in COLONNES_IMPORT}
_IGNOREES = {_cle_entete(c) for c in COLONNES_EXPORT_SEULEMENT} | {"image"}


def colonnes_import():
    """Description des colonnes, pour l'aide de l'écran."""
    return [{"entete": entete, "cle": cle, "obligatoire": obligatoire, "type": type_, "aide": aide,
             "exemple": exemple}
            for entete, cle, obligatoire, type_, aide, exemple, _ in COLONNES_IMPORT]


# ------------------------------------------------------------------ conversions
class _Invalide(ValueError):
    pass


def _vide(valeur):
    if valeur is None or (isinstance(valeur, str) and not valeur.strip()):
        return True
    try:
        return bool(pd.isna(valeur))  # NaN, NaT (cellule vide)
    except (TypeError, ValueError):
        return False


def _nombre(valeur):
    if isinstance(valeur, (int, float)) and not isinstance(valeur, bool):
        return float(valeur)
    texte = re.sub(r"[^\d,.\-]", "", str(valeur).replace(" ", "").replace(" ", ""))
    if texte.count(",") == 1 and "." not in texte:
        texte = texte.replace(",", ".")
    texte = texte.replace(",", "")
    try:
        return float(texte)
    except ValueError:
        raise _Invalide("nombre attendu")


def _entier(valeur):
    n = _nombre(valeur)
    if n != int(n):
        raise _Invalide("nombre entier attendu")
    return int(n)


def _date(valeur):
    if isinstance(valeur, (datetime, date, pd.Timestamp)):
        return pd.Timestamp(valeur).strftime("%Y-%m-%d")
    texte = str(valeur).strip()
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%y", "%d.%m.%Y"):
        try:
            return datetime.strptime(texte, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise _Invalide("date attendue au format JJ/MM/AAAA")


def _texte(valeur):
    if isinstance(valeur, float) and valeur == int(valeur):
        valeur = int(valeur)  # code-barre lu comme nombre par Excel
    return nettoyer_nom(valeur)


def _lire_ligne(brute):
    """Ligne brute {clé: valeur} -> (données, erreurs « Colonne : message »)."""
    donnees, erreurs = {}, []
    for entete, cle, obligatoire, type_, *_ in COLONNES_IMPORT:
        valeur = brute.get(cle)
        if _vide(valeur):
            if obligatoire:
                erreurs.append(f"{entete} : obligatoire")
            continue
        try:
            if type_ == "nombre":
                valeur = _nombre(valeur)
                if valeur < 0:
                    raise _Invalide("ne peut pas être négatif")
            elif type_ == "entier":
                valeur = _entier(valeur)
                if valeur < 0:
                    raise _Invalide("ne peut pas être négatif")
            elif type_ == "date":
                valeur = _date(valeur)
            else:
                valeur = _texte(valeur)
        except _Invalide as err:
            erreurs.append(f"{entete} : {err} (« {str(brute.get(cle))[:40]} »)")
            continue
        donnees[cle] = valeur
    if len(donnees.get("nom", "")) > 200:
        erreurs.append("Nom : 200 caractères au plus")
    return donnees, erreurs


# ------------------------------------------------------------------ import
def import_produits_from_excel(fichier, magasin_id, admin_id=None):
    try:
        df = pd.read_excel(fichier, engine="openpyxl", dtype=object)
    except Exception:
        return {"error": "Fichier illisible : envoyez un fichier Excel (.xlsx), par exemple le modèle à télécharger."}, 400

    # Correspondance des en-têtes du fichier avec les colonnes attendues.
    correspondance, inconnues = {}, []
    for colonne in df.columns:
        cle = _PAR_ENTETE.get(_cle_entete(colonne))
        if cle and cle not in correspondance.values():
            correspondance[colonne] = cle
        elif _cle_entete(colonne) not in _IGNOREES and not str(colonne).startswith("Unnamed"):
            inconnues.append(str(colonne))
    manquantes = [entete for entete, cle, obligatoire, *_ in COLONNES_IMPORT
                  if obligatoire and cle not in correspondance.values()]
    if manquantes:
        return {
            "error": "Colonne(s) obligatoire(s) absente(s) de la première ligne du fichier : "
                     + ", ".join(f"« {m} »" for m in manquantes) + ". Téléchargez le modèle pour avoir les bons en-têtes.",
            "colonnes_manquantes": manquantes, "colonnes_ignorees": inconnues,
        }, 400
    df = df[list(correspondance)].rename(columns=correspondance)
    df = df.dropna(how="all")
    if len(df) > MAX_LIGNES:
        return {"error": f"{MAX_LIGNES} lignes au plus par fichier ({len(df)} lignes trouvées)."}, 400
    if df.empty:
        return {"error": "Le fichier ne contient aucun article sous la ligne des en-têtes."}, 400

    # Un article mis à la corbeille n'est plus « présent » : le réimporter le reprend.
    noms_existants, corbeille = set(), {}
    for produit in ProduitModel.get_collection().find({"magasin_id": ObjectId(str(magasin_id))}):
        cle = cle_nom(produit.get("nom"))
        if not produit.get("deleted_at"):
            noms_existants.add(cle)
        elif cle not in corbeille or produit["deleted_at"] > corbeille[cle]["deleted_at"]:
            corbeille[cle] = produit
    codes_fichier = set()
    crees, ignores, erreurs, restaures = [], [], [], []
    fournisseurs = {}

    for index, brute in df.iterrows():
        ligne = index + 2  # ligne Excel (1 = en-têtes)
        donnees, problemes = _lire_ligne(brute.to_dict())
        if problemes:
            erreurs.append(f"Ligne {ligne} : " + " ; ".join(problemes) + ".")
            continue
        cle = cle_nom(donnees["nom"])
        if cle in noms_existants:
            ignores.append(donnees["nom"])
            continue
        code = donnees.get("code_barre")
        if code:
            if code in codes_fichier or ProduitModel.code_barre_existe(magasin_id, code):
                erreurs.append(f"Ligne {ligne} : Code-barre : « {code} » est déjà utilisé par un autre article.")
                continue

        data = {
            **{k: v for k, v in donnees.items() if k not in ("categorie", "fournisseur")},
            "unite": donnees.get("unite") or UNITE_PAR_DEFAUT,
            "magasin_id": str(magasin_id),
            "admin_id": admin_id,
        }
        if donnees.get("categorie"):
            data["categorie_id"] = (CategorieModel.find_best_match(donnees["categorie"], magasin_id)
                                    or CategorieModel.create_if_not_exists(donnees["categorie"], magasin_id))
        if donnees.get("fournisseur"):
            data["fournisseur_id"] = _fournisseur(donnees["fournisseur"], magasin_id, fournisseurs)
        if cle in corbeille:
            _reprendre_de_la_corbeille(corbeille.pop(cle), data, admin_id)
            restaures.append(donnees["nom"])
        else:
            try:
                ProduitModel.create_produit(data)
            except ValueError as err:
                erreurs.append(f"Ligne {ligne} : {err}.")
                continue
        noms_existants.add(cle)
        if code:
            codes_fichier.add(code)
        crees.append(donnees["nom"])

    morceaux = [f"{len(crees)} article(s) importé(s)"]
    if restaures:
        morceaux[0] += f" (dont {len(restaures)} repris de la corbeille)"
    if ignores:
        morceaux.append(f"{len(ignores)} déjà présent(s) ignoré(s)")
    if erreurs:
        morceaux.append(f"{len(erreurs)} ligne(s) en erreur")
    return {
        "message": ", ".join(morceaux) + ".",
        "produits_crees": crees,
        "produits_ignores": ignores,
        "produits_restaures": restaures,
        "erreurs": erreurs,
        "colonnes_ignorees": inconnues,
    }, 201 if crees else (200 if ignores and not erreurs else 400)


def _reprendre_de_la_corbeille(produit, data, admin_id=None):
    """Sort de la corbeille l'article du même nom, avec les valeurs du fichier.

    La fiche reste la même (image, conditionnements, historique des ventes). Le
    stock et le coût d'achat deviennent ceux du fichier, sauf pour un article suivi
    par numéro de série : son stock correspond à ses numéros.
    """
    from models.stock_livreur_model import StockLivreurModel

    changements = {cle: data[cle] for cle in (
        "nom", "prix", "unite", "description", "code_barre", "seuil_alerte", "date_peremption",
        "reference_fournisseur") if cle in data}
    changements["code_barre"] = normaliser_code_barre(changements.get("code_barre") or produit.get("code_barre"))
    # L'ancien code a pu être donné à un autre article pendant qu'il était à la corbeille.
    if changements["code_barre"] and ProduitModel.code_barre_existe(produit["magasin_id"], changements["code_barre"]):
        changements["code_barre"] = None
    for cle in ("categorie_id", "fournisseur_id"):
        if data.get(cle):
            changements[cle] = ObjectId(str(data[cle]))

    ancienne_quantite = int(produit.get("quantite") or 0)
    quantite = ancienne_quantite if produit.get("suivi_serie") else data["quantite"]
    if not produit.get("suivi_serie"):
        cout = float(data.get("prix_achat") or 0)
        chez_gerants = sum(int(s.get("quantite") or 0) for s in StockLivreurModel.get_collection().find(
            {"produit_id": produit["_id"]}))
        changements.update({
            "quantite": quantite, "quantite_initiale": quantite,
            "etat": "en stock" if quantite > 0 else "en rupture",
            "prix_achat": cout, "dernier_prix_achat": cout,
            "lots": ProduitModel._lots_initiaux(quantite + chez_gerants, cout, "réimport"),
        })
    changements["updated_at"] = datetime.utcnow()

    ProduitModel.get_collection().update_one({"_id": produit["_id"]}, {"$set": changements})
    ProduitModel.get_collection().update_one({"_id": produit["_id"]}, {"$unset": {"deleted_at": ""}})
    if quantite != ancienne_quantite:
        ProduitModel.ajouter_mouvement_stock(produit["_id"], {
            "type": "modification_produit", "quantite": quantite - ancienne_quantite,
            "acteur": {"admin_id": admin_id},
        })


def _fournisseur(nom, magasin_id, cache):
    """Identifiant du fournisseur du magasin portant ce nom (créé s'il n'existe pas)."""
    from models.fournisseur_model import FournisseurModel

    cle = cle_nom(nom)
    if cle not in cache:
        existant = FournisseurModel.homonyme(magasin_id, nom)
        if existant:
            cache[cle] = str(existant["_id"])
        else:
            resultat = FournisseurModel.create_fournisseur({"nom": nom, "magasin_id": str(magasin_id)})
            cache[cle] = resultat.get("fournisseur_id") if isinstance(resultat, dict) else None
    return cache[cle]


# ------------------------------------------------------------------ fichiers Excel
_VIOLET = "3B0764"


def _entetes(ws, entetes, obligatoires=()):
    ws.append(entetes)
    for i, entete in enumerate(entetes, start=1):
        cellule = ws.cell(row=1, column=i)
        cellule.font = Font(bold=True, color="FFFFFF")
        cellule.fill = PatternFill("solid", fgColor=_VIOLET if entete in obligatoires else "7E22CE")
        cellule.alignment = Alignment(vertical="center")
        ws.column_dimensions[get_column_letter(i)].width = max(14, len(entete) + 4)
    ws.freeze_panes = "A2"


def modele_import():
    """Modèle .xlsx : feuille « Articles » (en-têtes exacts) + feuille « Mode d'emploi »."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Articles"
    obligatoires = [e for e, _, o, *_ in COLONNES_IMPORT if o]
    _entetes(ws, [e for e, *_ in COLONNES_IMPORT], obligatoires)

    aide = wb.create_sheet("Mode d'emploi")
    _entetes(aide, ["Colonne", "Obligatoire", "Contenu", "Exemple"])
    for entete, _, obligatoire, _, explication, exemple, _ in COLONNES_IMPORT:
        aide.append([entete, "Oui" if obligatoire else "Non", explication, exemple])
    aide.append([])
    aide.append(["Remplissez la feuille « Articles » : une ligne par article, sans modifier la première ligne."])
    aide.append(["Un article dont le nom existe déjà dans le magasin est ignoré (pas de doublon)."])
    aide.append(["Un article du même nom resté à la corbeille est repris avec les valeurs du fichier."])
    aide.column_dimensions["C"].width = 60
    aide.column_dimensions["D"].width = 22

    flux = io.BytesIO()
    wb.save(flux)
    flux.seek(0)
    return flux


def valeurs_export(produit, fournisseurs):
    """Valeurs d'un article dans l'ordre des colonnes d'import (+ colonnes d'export)."""
    date_peremption = produit.get("date_peremption")
    if date_peremption:
        try:
            date_peremption = datetime.strptime(str(date_peremption)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
        except ValueError:
            pass
    cree = produit.get("created_at")
    return [
        produit.get("nom"), produit.get("prix"), produit.get("prix_achat"), produit.get("quantite"),
        produit.get("unite"), produit.get("categorie_nom"),
        fournisseurs.get(str(produit.get("fournisseur_id") or "")), produit.get("code_barre"),
        produit.get("description"), produit.get("seuil_alerte"), date_peremption,
        produit.get("reference_fournisseur"), produit.get("etat"),
        cree.strftime("%d/%m/%Y %H:%M") if isinstance(cree, datetime) else (str(cree)[:16] if cree else ""),
    ]
