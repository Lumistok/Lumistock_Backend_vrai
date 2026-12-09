"""Import Excel des articles : colonnes, modèle, erreurs lisibles, aller-retour export/import."""
import io
from datetime import datetime

import pandas as pd
from openpyxl import load_workbook

from extensions import db
from tests.integration.test_produits_securite import _headers, magasins  # noqa: F401 (fixture)


def _importer(client, h, lignes, colonnes=None):
    buffer = io.BytesIO()
    pd.DataFrame(lignes, columns=colonnes).to_excel(buffer, index=False)
    buffer.seek(0)
    return client.post("/produits/import", data={"fichier": (buffer, "articles.xlsx")}, headers=h,
                       content_type="multipart/form-data")


def test_colonnes_et_modele_identiques(client, magasins):
    h = _headers(magasins["A"]["admin"], "admin")
    colonnes = client.get("/produits/import/colonnes", headers=h).get_json()
    entetes = [c["entete"] for c in colonnes]
    assert entetes[:4] == ["Nom", "Prix de vente", "Coût d'achat", "Quantité"]
    assert [c["entete"] for c in colonnes if c["obligatoire"]] == entetes[:4]
    r = client.get("/produits/import/modele", headers=h)
    assert r.status_code == 200
    ws = load_workbook(io.BytesIO(r.data))["Articles"]
    assert [c.value for c in ws[1]] == entetes


def test_import_avec_les_entetes_affiches(client, magasins):
    h = _headers(magasins["A"]["admin"], "admin")
    r = _importer(client, h, [{
        "Nom": "Riz parfumé 25 kg", "Prix de vente": "18 500", "Coût d'achat": 16000, "Quantité": 40,
        "Unité": "sac", "Catégorie": "Céréales", "Fournisseur": "Sodecoton", "Code-barre": 6181100023456,
        "Seuil d'alerte": 5, "Date de péremption": "31/12/2027", "Référence fournisseur": "SDC-RIZ-25",
    }, {"Nom": "Savon", "Prix de vente": 500, "Coût d'achat": 0, "Quantité": 0}])
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["produits_crees"] == ["Riz parfumé 25 kg", "Savon"]
    with client.application.app_context():
        riz = db.tables.produits.find_one({"nom": "Riz parfumé 25 kg"})
        savon = db.tables.produits.find_one({"nom": "Savon"})
        fournisseur = db.tables.fournisseurs.find_one({"_id": riz["fournisseur_id"]})
    assert riz["prix"] == 18500 and riz["prix_achat"] == 16000 and riz["quantite"] == 40
    assert riz["code_barre"] == "6181100023456" and riz["date_peremption"] == "2027-12-31"
    assert riz["seuil_alerte"] == 5 and fournisseur["nom"] == "Sodecoton"
    assert savon["unite"] == "pièce" and savon["categorie_id"] is None


def test_anciens_entetes_et_variantes_acceptes(client, magasins):
    h = _headers(magasins["A"]["admin"], "admin")
    r = _importer(client, h, [{"Nom de l'article": "Jus", "Prix": 10, "Prix d'achat": 5, "Unité": "L",
                               "Quantité initiale": 3, "Catégorie": "Boissons"}])
    assert r.status_code == 201, r.get_json()


def test_colonne_obligatoire_absente(client, magasins):
    h = _headers(magasins["A"]["admin"], "admin")
    r = _importer(client, h, [{"Nom": "Jus", "Prix de vente": 10, "Quantité": 3}])
    assert r.status_code == 400
    assert r.get_json()["colonnes_manquantes"] == ["Coût d'achat"] and "« Coût d'achat »" in r.get_json()["error"]


def test_erreurs_ligne_par_ligne(client, magasins):
    h = _headers(magasins["A"]["admin"], "admin")
    r = _importer(client, h, [
        {"Nom": "Bon", "Prix de vente": 10, "Coût d'achat": 5, "Quantité": 1, "Code-barre": "111"},
        {"Nom": "", "Prix de vente": "abc", "Coût d'achat": -1, "Quantité": 1.5, "Code-barre": None},
        {"Nom": "Doublon code", "Prix de vente": 10, "Coût d'achat": 5, "Quantité": 1, "Code-barre": "111"},
        {"Nom": "BON", "Prix de vente": 10, "Coût d'achat": 5, "Quantité": 1, "Code-barre": None},
    ])
    d = r.get_json()
    assert r.status_code == 201 and d["produits_crees"] == ["Bon"] and d["produits_ignores"] == ["BON"]
    assert d["erreurs"][0].startswith("Ligne 3 : Nom : obligatoire ; Prix de vente : nombre attendu")
    assert "Coût d'achat : ne peut pas être négatif" in d["erreurs"][0]
    assert "Quantité : nombre entier attendu" in d["erreurs"][0]
    assert d["erreurs"][1].startswith("Ligne 4 : Code-barre")


def test_export_se_reimporte_dans_un_autre_magasin(client, magasins):
    a = _headers(magasins["A"]["admin"], "admin")
    b = _headers(magasins["B"]["admin"], "admin")
    _importer(client, a, [{"Nom": "Riz", "Prix de vente": 100, "Coût d'achat": 80, "Quantité": 4,
                           "Catégorie": "Céréales", "Fournisseur": "Sodecoton"}])
    export = client.get("/produits/export", headers=a)
    assert export.status_code == 200
    r = client.post("/produits/import", data={"fichier": (io.BytesIO(export.data), "export.xlsx")}, headers=b,
                    content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["produits_crees"] == ["Riz"] and r.get_json()["colonnes_ignorees"] == []


def test_reimport_apres_suppression_de_tous_les_articles(client, magasins):
    h = _headers(magasins["A"]["admin"], "admin")
    lignes = [{"Nom": "Robe", "Prix de vente": 100, "Coût d'achat": 60, "Quantité": 5, "Code-barre": "900"},
              {"Nom": "Sac", "Prix de vente": 50, "Coût d'achat": 20, "Quantité": 2, "Code-barre": None}]
    assert _importer(client, h, lignes).status_code == 201
    with client.application.app_context():
        ids = {p["nom"]: p["_id"] for p in db.tables.produits.find({})}
    r = client.post("/produits/supprimer-plusieurs", json={"ids": [str(i) for i in ids.values()]}, headers=h)
    assert r.status_code == 200, r.get_json()

    lignes[0].update({"Prix de vente": 120, "Coût d'achat": 70, "Quantité": 8})
    r = _importer(client, h, lignes)
    d = r.get_json()
    assert r.status_code == 201, d
    assert d["produits_restaures"] == ["Robe", "Sac"] and d["produits_ignores"] == [] and d["erreurs"] == []
    with client.application.app_context():
        produits = list(db.tables.produits.find({}))
    robe = next(p for p in produits if p["nom"] == "Robe")
    # Même fiche (pas de doublon), sortie de la corbeille, valeurs du fichier.
    assert len(produits) == 2 and robe["_id"] == ids["Robe"] and not robe.get("deleted_at")
    assert robe["prix"] == 120 and robe["quantite"] == 8 and robe["prix_achat"] == 70
    assert robe["code_barre"] == "900"
    assert sum(lot["quantite_restante"] for lot in robe["lots"]) == 8
    # Un second import ne crée rien de plus.
    assert _importer(client, h, lignes).get_json()["produits_ignores"] == ["Robe", "Sac"]

