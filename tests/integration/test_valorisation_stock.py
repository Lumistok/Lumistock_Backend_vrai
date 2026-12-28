"""Méthodes de valorisation des stocks : CMUP (défaut), FIFO, LIFO."""
from datetime import datetime

import pytest
from bson import ObjectId

from extensions import db
from utils.jwt_token import generate_token


@pytest.fixture
def magasin(app):
    with app.app_context():
        for table in ("magasin", "users", "produits", "approvisionnements", "stocks_livreur",
                      "livraisons", "clients", "retours_livraison"):
            db.tables[table].delete_many({})
        magasin_id = ObjectId()
        db.tables.magasin.insert_one({"_id": magasin_id, "denomination": "A", "is_active": True,
                                      "created_at": datetime.utcnow()})
        ids = {"magasin": str(magasin_id)}
        for role in ("admin", "manager", "gerant"):
            ids[role] = str(db.tables.users.insert_one({
                "name": role, "first_name": role, "email": f"{role}@a.test", "role": role,
                "magasin_id": magasin_id, "is_active": True, "created_at": datetime.utcnow(),
            }).inserted_id)
        yield ids


def _h(m, role):
    return {"Authorization": f"Bearer {generate_token(user_id=m[role], role=role)}"}


def _preparer_stock(client, m):
    """10 unités achetées à 100, puis 10 à 200 ; 15 remises au gérant."""
    admin = _h(m, "admin")
    r = client.post("/produits", data={"nom": "Riz", "prix": "300", "prix_achat": "100", "quantite": "10",
                                       "unite": "kg"}, headers=admin, content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    produit_id = r.get_json()["produit_id"]
    r = client.post(f"/produits/{produit_id}/approvisionner", json={"quantite": 10, "prix_achat": 200}, headers=admin)
    assert r.status_code == 200, r.get_json()
    r = client.post("/approvisionnements", json={"livreur_id": m["gerant"],
                                                  "produits": [{"produit_id": produit_id, "quantite": 15}]}, headers=admin)
    assert r.status_code == 201, r.get_json()
    return produit_id


def _choisir(client, m, methode):
    r = client.put("/magasin/parametres/stock", json={"methode": methode}, headers=_h(m, "admin"))
    assert r.status_code == 200, r.get_json()


def _vendre_par_gerant(client, m, produit_id, quantite):
    r = client.post("/livraisons", json={"produits": [{"produit_id": produit_id, "quantite": quantite}],
                                          "statut_paiement": "payé", "montant_paye": 300 * quantite},
                    headers=_h(m, "gerant"))
    assert r.status_code == 201, r.get_json()
    livraison_id = r.get_json()["livraison_id"]
    with client.application.app_context():
        livraison = db.tables.livraisons.find_one({"_id": ObjectId(livraison_id)})
    return livraison_id, livraison["produits"][0]


def _valorisation(client, m, produit_id):
    r = client.get(f"/produits/{produit_id}/valorisation", headers=_h(m, "admin"))
    assert r.status_code == 200
    return r.get_json()


def test_cmup_est_la_methode_par_defaut(client, magasin):
    r = client.get("/magasin/parametres/stock", headers=_h(magasin, "gerant"))
    assert r.status_code == 200
    data = r.get_json()
    assert data["methode"] == "CMUP"
    assert {m["code"] for m in data["methodes"]} == {"CMUP", "FIFO", "LIFO"}


@pytest.mark.parametrize("methode, cout_unitaire, valeur_restante", [
    ("CMUP", 150.0, 8 * 150.0),          # (10×100 + 10×200) / 20
    ("FIFO", 1400 / 12, 8 * 200.0),      # 10×100 + 2×200 = 1 400, il reste 8 à 200
    ("LIFO", 2200 / 12, 8 * 100.0),      # 10×200 + 2×100, il reste 8 à 100
])
def test_la_livraison_est_valorisee_selon_la_methode(client, magasin, methode, cout_unitaire, valeur_restante):
    produit_id = _preparer_stock(client, magasin)
    _choisir(client, magasin, methode)
    _, ligne = _vendre_par_gerant(client, magasin, produit_id, 12)
    assert ligne["prix_achat"] == pytest.approx(cout_unitaire, abs=0.01)
    assert ligne["methode_valorisation"] == methode
    assert ligne["cout_achat_total"] == pytest.approx(cout_unitaire * 12, abs=0.05)
    etat = _valorisation(client, magasin, produit_id)
    assert etat["quantite_valorisee"] == pytest.approx(8)
    assert etat["valeur_stock"] == pytest.approx(valeur_restante, abs=0.05)


def test_changer_de_methode_s_applique_aux_ventes_suivantes(client, magasin):
    produit_id = _preparer_stock(client, magasin)
    _, premiere = _vendre_par_gerant(client, magasin, produit_id, 5)   # CMUP
    _choisir(client, magasin, "LIFO")
    _, seconde = _vendre_par_gerant(client, magasin, produit_id, 5)
    assert premiere["prix_achat"] == pytest.approx(150)
    # Après la 1re vente CMUP (prorata), il reste 7,5 à 100 et 7,5 à 200 : LIFO prend les 200.
    assert seconde["prix_achat"] == pytest.approx(200)
    with client.application.app_context():
        anciennes = [l["produits"][0]["prix_achat"] for l in db.tables.livraisons.find({})]
    assert sorted(anciennes) == pytest.approx([150, 200])


def test_vente_directe_par_un_manager(client, magasin):
    produit_id = _preparer_stock(client, magasin)  # 5 restent au magasin
    _choisir(client, magasin, "FIFO")
    r = client.post("/admin_or_manager/livraisons", json={
        "produits": [{"produit_id": produit_id, "quantite": 5}], "statut_paiement": "payé", "montant_paye": 1500,
    }, headers=_h(magasin, "manager"))
    assert r.status_code == 201, r.get_json()
    with client.application.app_context():
        ligne = db.tables.livraisons.find_one({"_id": ObjectId(r.get_json()["livraison_id"])})["produits"][0]
    assert ligne["prix_achat"] == pytest.approx(100)


def test_annuler_une_livraison_remet_les_lots(client, magasin):
    produit_id = _preparer_stock(client, magasin)
    _choisir(client, magasin, "FIFO")
    livraison_id, _ = _vendre_par_gerant(client, magasin, produit_id, 12)
    r = client.delete(f"/livraisons/{livraison_id}", headers=_h(magasin, "gerant"))
    assert r.status_code == 200, r.get_json()
    etat = _valorisation(client, magasin, produit_id)
    assert etat["quantite_valorisee"] == pytest.approx(20)
    assert etat["valeur_stock"] == pytest.approx(3000)


def test_retour_client_remet_les_articles_a_leur_cout(client, magasin):
    produit_id = _preparer_stock(client, magasin)
    _choisir(client, magasin, "FIFO")
    livraison_id, _ = _vendre_par_gerant(client, magasin, produit_id, 12)  # 10×100 + 2×200
    r = client.post("/livraisons/retour", json={
        "livraison_id": livraison_id, "livreur_id": magasin["gerant"],
        "produits": [{"produit_id": produit_id, "quantite": 2}],
    }, headers=_h(magasin, "admin"))
    assert r.status_code in (200, 201), r.get_json()
    etat = _valorisation(client, magasin, produit_id)
    # Les 2 derniers sortis (à 200) reviennent : 8 + 2 à 200 = 2000.
    assert etat["quantite_valorisee"] == pytest.approx(10)
    assert etat["valeur_stock"] == pytest.approx(2000)


def test_avarie_valorisee(client, magasin):
    produit_id = _preparer_stock(client, magasin)
    _choisir(client, magasin, "LIFO")
    r = client.post(f"/produits/{produit_id}/perime", json={"quantite": 3}, headers=_h(magasin, "admin"))
    assert r.status_code == 200, r.get_json()
    mouvement = client.get(f"/produits/{produit_id}/mouvements", headers=_h(magasin, "admin")).get_json()["mouvements"][-1]
    assert mouvement["valeur_perte"] == pytest.approx(600)


def test_seul_l_admin_change_la_methode(client, magasin):
    r = client.put("/magasin/parametres/stock", json={"methode": "LIFO"}, headers=_h(magasin, "manager"))
    assert r.status_code == 403
    r = client.put("/magasin/parametres/stock", json={"methode": "XYZ"}, headers=_h(magasin, "admin"))
    assert r.status_code == 400
    assert client.get("/magasin/parametres/stock", headers=_h(magasin, "admin")).get_json()["methode"] == "CMUP"


def test_produit_existant_sans_lots_est_initialise(client, app, magasin):
    with app.app_context():
        produit_id = str(db.tables.produits.insert_one({
            "nom": "Ancien", "prix": 300.0, "prix_achat": 80.0, "unite": "kg", "quantite": 4, "etat": "en stock",
            "magasin_id": ObjectId(magasin["magasin"]), "mouvements_stock": [], "conditionnements": [],
            "created_at": datetime.utcnow(),
        }).inserted_id)
    etat = _valorisation(client, magasin, produit_id)
    assert etat["quantite_valorisee"] == pytest.approx(4)
    assert etat["valeur_stock"] == pytest.approx(320)


# --------------------------------------------------------------------------
# Coût d'achat de l'article (comme le champ « Coût » d'Odoo)
# --------------------------------------------------------------------------
def _article(client, m, produit_id):
    with client.application.app_context():
        return db.tables.produits.find_one({"_id": ObjectId(produit_id)})


def _creer_et_reapprovisionner(client, m):
    """10 unités achetées à 100, puis 30 à 200."""
    admin = _h(m, "admin")
    r = client.post("/produits", data={"nom": "Sucre", "prix": "300", "prix_achat": "100", "quantite": "10",
                                       "unite": "kg"}, headers=admin, content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    produit_id = r.get_json()["produit_id"]
    r = client.post(f"/produits/{produit_id}/approvisionner", json={"quantite": 30, "prix_achat": 200}, headers=admin)
    assert r.status_code == 200, r.get_json()
    return produit_id


def _vendre_au_magasin(client, m, produit_id, quantite):
    r = client.post("/admin_or_manager/livraisons", json={"produits": [{"produit_id": produit_id, "quantite": quantite}],
                                                  "statut_paiement": "payé", "montant_paye": 300 * quantite},
                    headers=_h(m, "admin"))
    assert r.status_code in (200, 201), r.get_json()


def test_cmup_le_cout_devient_la_moyenne_ponderee(client, magasin):
    produit_id = _creer_et_reapprovisionner(client, magasin)
    article = _article(client, magasin, produit_id)
    # (10 × 100 + 30 × 200) / 40 = 175, et non le dernier prix (200).
    assert article["prix_achat"] == pytest.approx(175)
    assert article["dernier_prix_achat"] == pytest.approx(200)
    _vendre_au_magasin(client, magasin, produit_id, 20)
    # Une sortie ne change pas le coût moyen.
    assert _article(client, magasin, produit_id)["prix_achat"] == pytest.approx(175)


def test_fifo_le_cout_suit_les_lots_restants(client, magasin):
    _choisir(client, magasin, "FIFO")
    produit_id = _creer_et_reapprovisionner(client, magasin)
    assert _article(client, magasin, produit_id)["prix_achat"] == pytest.approx(175)
    _vendre_au_magasin(client, magasin, produit_id, 20)
    # Les 10 à 100 et 10 des 200 sont partis : il reste 20 unités à 200.
    article = _article(client, magasin, produit_id)
    assert article["prix_achat"] == pytest.approx(200)
    assert article["quantite"] * article["prix_achat"] == pytest.approx(4000)


def test_lifo_le_cout_suit_les_lots_restants(client, magasin):
    _choisir(client, magasin, "LIFO")
    produit_id = _creer_et_reapprovisionner(client, magasin)
    _vendre_au_magasin(client, magasin, produit_id, 20)
    # 20 des 30 à 200 sont partis : il reste 10 à 100 et 10 à 200 → 150.
    article = _article(client, magasin, produit_id)
    assert article["prix_achat"] == pytest.approx(150)
    assert article["quantite"] * article["prix_achat"] == pytest.approx(3000)


def test_reapprovisionnement_sans_prix_reprend_le_dernier_prix_paye(client, magasin):
    produit_id = _creer_et_reapprovisionner(client, magasin)
    r = client.post(f"/produits/{produit_id}/approvisionner", json={"quantite": 10}, headers=_h(magasin, "admin"))
    assert r.status_code == 200
    # Nouveau lot à 200 (dernier prix payé), pas à 175 : (7000 + 2000) / 50 = 180.
    assert _article(client, magasin, produit_id)["prix_achat"] == pytest.approx(180)


def test_le_cout_ne_se_modifie_plus_a_la_main_apres_un_achat(client, magasin):
    admin = _h(magasin, "admin")
    r = client.post("/produits", data={"nom": "Huile", "prix": "300", "prix_achat": "100", "quantite": "5",
                                       "unite": "l"}, headers=admin, content_type="multipart/form-data")
    produit_id = r.get_json()["produit_id"]
    # Correction d'une erreur de saisie : un seul lot, accepté.
    r = client.put(f"/produits/{produit_id}", data={"prix_achat": "120"}, headers=admin,
                   content_type="multipart/form-data")
    assert r.status_code == 200, r.get_json()
    assert _article(client, magasin, produit_id)["prix_achat"] == pytest.approx(120)
    assert _valorisation(client, magasin, produit_id)["valeur_stock"] == pytest.approx(600)
    # Après un réapprovisionnement, le coût est calculé : refus.
    client.post(f"/produits/{produit_id}/approvisionner", json={"quantite": 5, "prix_achat": 200}, headers=admin)
    r = client.put(f"/produits/{produit_id}", data={"prix_achat": "50"}, headers=admin,
                   content_type="multipart/form-data")
    assert r.status_code == 400
    # Renvoyer le même coût avec les autres champs reste possible.
    cout = _article(client, magasin, produit_id)["prix_achat"]
    assert cout == pytest.approx(160)
    r = client.put(f"/produits/{produit_id}", data={"prix_achat": str(cout), "nom": "Huile 1L"}, headers=admin,
                   content_type="multipart/form-data")
    assert r.status_code == 200, r.get_json()


@pytest.mark.parametrize("methode, apres_reappro, apres_5, cout_5_vendues", [
    # 20 achetés à 2000, 15 vendus, 20 rachetés à 2500, puis 5 vendus.
    ("FIFO", 2000, 2500, 2000),   # les 5 du 1er lot partent d'abord, puis le coût passe à 2500
    ("LIFO", 2500, 2500, 2500),   # le lot à 2500 part d'abord ; 2000 revient quand il est épuisé
    ("CMUP", 2400, 2400, 2400),   # moyenne pondérée : (5×2000 + 20×2500) / 25
])
def test_cout_affiche_selon_la_methode(client, magasin, methode, apres_reappro, apres_5, cout_5_vendues):
    m = magasin
    _choisir(client, m, methode)
    r = client.post("/produits", data={"nom": "Lait", "prix": "5000", "prix_achat": "2000", "quantite": "20", "unite": "u"},
                    headers=_h(m, "admin"), content_type="multipart/form-data")
    pid = r.get_json()["produit_id"]

    def vendre(q):
        r = client.post("/admin_or_manager/livraisons", json={"produits": [{"produit_id": pid, "quantite": q}],
                        "statut_paiement": "payé", "montant_paye": 5000 * q}, headers=_h(m, "admin"))
        assert r.status_code == 201, r.get_json()
        with client.application.app_context():
            return db.tables.livraisons.find_one({"_id": ObjectId(r.get_json()["livraison_id"])})["produits"][0]

    def affiche():
        liste = client.get("/produits", headers=_h(m, "admin")).get_json()
        p = next(x for x in liste if x["_id"] == pid)
        return p["cout_achat_actuel"], p["prix_achat"]

    vendre(15)
    assert affiche()[0] == 2000
    client.post(f"/produits/{pid}/approvisionner", json={"quantite": 20, "prix_achat": 2500}, headers=_h(m, "admin"))
    cout, moyen = affiche()
    assert cout == apres_reappro and moyen == 2400  # la moyenne reste celle de la valeur du stock
    assert vendre(5)["prix_achat"] == cout_5_vendues
    assert affiche()[0] == apres_5
    if methode == "LIFO":
        vendre(15)                        # il reste 5 à 2500 et 5 à 2000
        vendre(5)                         # le dernier lot à 2500 est épuisé
        assert affiche()[0] == 2000       # le coût redevient celui du 1er lot


@pytest.mark.parametrize("methode, stock_apres_retour", [
    ("CMUP", 10 * 150.0),               # 2 unités reviennent au coût moyen de 150
    ("FIFO", 8 * 200.0 + 2 * 200.0),    # les 2 dernières sorties (à 200) reviennent
    ("LIFO", 8 * 100.0 + 2 * 100.0),    # les 2 dernières sorties (à 100) reviennent
])
def test_retour_partiel_stock_et_comptabilite_d_accord(client, magasin, methode, stock_apres_retour):
    """Achats − coût des ventes nettes = stock restant, quelle que soit la méthode."""
    produit_id = _preparer_stock(client, magasin)  # 3 000 d'achats
    _choisir(client, magasin, methode)
    livraison_id, _ = _vendre_par_gerant(client, magasin, produit_id, 12)
    for _ in range(2):  # deux retours successifs d'une unité
        r = client.post("/livraisons/retour", json={
            "livraison_id": livraison_id, "produits": [{"produit_id": produit_id, "quantite": 1}],
        }, headers=_h(magasin, "admin"))
        assert r.status_code == 201, r.get_json()
    etat = _valorisation(client, magasin, produit_id)
    assert etat["quantite_valorisee"] == pytest.approx(10)
    assert etat["valeur_stock"] == pytest.approx(stock_apres_retour, abs=0.05)
    jour = datetime.now().strftime("%Y-%m-%d")
    lignes = {l["cle"]: l["montant"] for l in client.get(
        f"/compta/synthese?debut={jour}&fin={jour}", headers=_h(magasin, "admin")).get_json()["compte_resultat"]}
    assert lignes["ca"] == pytest.approx(10 * 300)
    assert lignes["cout"] == pytest.approx(3000 - stock_apres_retour, abs=0.05)
