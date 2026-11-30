"""Caissiers d'un gérant : créés par le gérant, ils vendent le stock de SA
boutique ; le gérant suit leurs ventes, leurs caisses et ses rapports."""
from datetime import datetime, timedelta

from bson import ObjectId

from extensions import db
from tests.integration.test_livraisons_magasin import _h, _produit, _stock_magasin, magasins  # noqa: F401
from tests.integration.test_securite_ventes import _approvisionner_gerant, _stock_gerant
from utils.jwt_token import generate_token


def _h_user(user_id, role):
    return {"Authorization": f"Bearer {generate_token(user_id=user_id, role=role)}"}


def _creer_caissier(client, m, qui="gerant", email="caisse1@a.test"):
    r = client.post("/users/gerant/caissiers", json={"name": "Caisse", "first_name": "Awa", "email": email},
                    headers=_h(m, qui))
    assert r.status_code == 201, r.get_json()
    return r.get_json()["user_id"]


def _ouvrir(client, cid, fond=0):
    r = client.post("/caisse/session/ouvrir", json={"fond_initial": fond}, headers=_h_user(cid, "caissier"))
    assert r.status_code == 201, r.get_json()
    return r.get_json()["session"]


def _vendre(client, cid, pid, quantite=3, prix=300):
    return client.post("/caisse/ventes", json={
        "produits": [{"produit_id": pid, "quantite": quantite}], "statut_paiement": "payé",
        "paiements": [{"methode": "cash", "montant": prix * quantite}]}, headers=_h_user(cid, "caissier"))


def test_le_gerant_cree_son_caissier_qui_vend_le_stock_de_sa_boutique(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a, quantite=50)
    _approvisionner_gerant(client, a, pid, quantite=10)  # magasin : 40, boutique : 10
    cid = _creer_caissier(client, a)
    with app.app_context():
        assert str(db.tables.users.find_one({"_id": ObjectId(cid)})["gerant_id"]) == a["gerant"]

    # La caisse ne propose que le stock de la boutique.
    ctx = client.get("/caisse/contexte", headers=_h_user(cid, "caissier")).get_json()
    assert ctx["boutique"]["gerant_id"] == a["gerant"]
    stock = client.get("/caisse/stock_par_categorie", headers=_h_user(cid, "caissier")).get_json()
    article = next(p for c in stock for p in c["produits"] if p["_id"] == pid)
    assert article["quantite_magasin"] == 10 and "prix_achat" not in article

    session = _ouvrir(client, cid)
    r = _vendre(client, cid, pid, quantite=3)
    assert r.status_code == 201, r.get_json()
    vente_id = r.get_json()["id"]
    assert _stock_gerant(app, a, pid) == 7 and _stock_magasin(app, pid) == 40
    with app.app_context():
        vente = db.tables.livraisons.find_one({"_id": ObjectId(vente_id)})
        assert str(vente["livreur_id"]) == a["gerant"] and str(vente["caissier_id"]) == cid
        assert vente["vendeur_role"] == "caissier" and str(vente["session_caisse_id"]) == session["id"]

    # La caissière voit SA vente, ses chiffres et sa caisse.
    mes = client.get("/caisse/livraisons", headers=_h_user(cid, "caissier")).get_json()
    assert [v["id"] for v in mes] == [vente_id] and mes[0]["livreur_id"] == cid
    stats = client.get("/caisse/statistiques?periode=jour", headers=_h_user(cid, "caissier")).get_json()
    assert stats["kpis"]["ventes"] == 1
    s = client.get("/caisse/session", headers=_h_user(cid, "caissier")).get_json()["session"]
    assert s["resume"]["ventes"] == 1

    # Le gérant la voit dans ses ventes (vendeur : la caissière), son tableau de bord et ses rapports.
    liste = client.get("/livraisons", headers=_h(a, "gerant")).get_json()
    vente_g = next(v for v in liste if v["id"] == vente_id)
    assert vente_g["livreur_id"] == cid and vente_g["gerant_id"] == a["gerant"] and "Awa" in vente_g["nom_livreur"]
    vue = client.get("/livreurs/stats/vue-ensemble?jours=7", headers=_h(a, "gerant")).get_json()
    assert vue["kpis"]["ventes"]["valeur"] == 1
    jour = datetime.now().strftime("%Y-%m-%d")
    rapport = client.get(f"/rapports/ventes?debut={jour}&fin={jour}", headers=_h(a, "gerant"))
    assert rapport.status_code == 200, rapport.get_json()
    lignes = rapport.get_json()["ventes"]
    assert len(lignes) == 1 and lignes[0]["vendeur"]["id"] == cid


def test_le_gerant_suit_et_ferme_la_caisse_de_son_caissier(client, app, magasins):
    a = magasins["A"]
    cid = _creer_caissier(client, a)
    autre = _creer_caissier(client, a, qui="gerant2", email="caisse2@a.test")
    session = _ouvrir(client, cid, fond=5000)

    caissiers = client.get("/caisse/caissiers", headers=_h(a, "gerant")).get_json()
    assert [c["id"] for c in caissiers["caissiers"]] == [cid] and caissiers["utilises"] == 2
    sessions = client.get("/caisse/sessions", headers=_h(a, "gerant")).get_json()["sessions"]
    assert [s["id"] for s in sessions] == [session["id"]]

    # Un autre gérant ne voit ni ne ferme cette caisse ; il ne gère pas ce caissier.
    assert client.get(f"/caisse/sessions/{session['id']}", headers=_h(a, "gerant2")).status_code == 404
    assert client.post(f"/caisse/sessions/{session['id']}/fermer", json={"montant_compte": 5000, "note": "x"},
                       headers=_h(a, "gerant2")).status_code == 404
    assert client.put(f"/users/gerant/caissiers/{cid}/actif", json={"actif": False},
                      headers=_h(a, "gerant2")).status_code == 404

    # Caisse ouverte : pas de désactivation ; le gérant la ferme d'abord.
    assert client.put(f"/users/gerant/caissiers/{cid}/actif", json={"actif": False},
                      headers=_h(a, "gerant")).status_code == 400
    r = client.post(f"/caisse/sessions/{session['id']}/fermer", json={"montant_compte": 5000, "note": "Fin de journée"},
                    headers=_h(a, "gerant"))
    assert r.status_code == 200, r.get_json()
    assert client.put(f"/users/gerant/caissiers/{cid}/actif", json={"actif": False},
                      headers=_h(a, "gerant")).status_code == 200
    with app.app_context():
        assert db.tables.users.find_one({"_id": ObjectId(cid)})["is_active"] is False
        assert str(db.tables.users.find_one({"_id": ObjectId(autre)})["gerant_id"]) == a["gerant2"]


def test_annulation_par_la_caissiere_remet_le_stock_de_la_boutique(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a, quantite=20)
    _approvisionner_gerant(client, a, pid, quantite=5)
    cid = _creer_caissier(client, a)
    _ouvrir(client, cid)
    vente_id = _vendre(client, cid, pid, quantite=2).get_json()["id"]
    assert _stock_gerant(app, a, pid) == 3
    r = client.delete(f"/caisse/livraisons/{vente_id}", json={"motif": "Erreur de saisie"}, headers=_h_user(cid, "caissier"))
    assert r.status_code == 200, r.get_json()
    assert _stock_gerant(app, a, pid) == 5 and _stock_magasin(app, pid) == 15


def test_stock_de_la_boutique_insuffisant(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a, quantite=20)
    _approvisionner_gerant(client, a, pid, quantite=2)
    cid = _creer_caissier(client, a)
    _ouvrir(client, cid)
    r = _vendre(client, cid, pid, quantite=3)  # le magasin en a 18, la boutique 2
    assert r.status_code in (400, 409), r.get_json()
    assert _stock_gerant(app, a, pid) == 2 and _stock_magasin(app, pid) == 18


def test_caissier_du_magasin_inchange(client, app, magasins):
    """Un caissier créé par l'admin vend toujours le stock du magasin."""
    a = magasins["A"]
    pid = _produit(client, a, quantite=10)
    r = client.post("/users/create_caissier", json={"name": "Mag", "first_name": "Ben", "email": "ben@a.test"},
                    headers=_h(a, "admin"))
    assert r.status_code == 201, r.get_json()
    cid = r.get_json()["user_id"]
    _ouvrir(client, cid)
    assert _vendre(client, cid, pid, quantite=4).status_code == 201
    assert _stock_magasin(app, pid) == 6
    assert len(client.get("/caisse/livraisons", headers=_h_user(cid, "caissier")).get_json()) == 1


def test_ticket_d_une_vente_de_la_boutique(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a, quantite=20)
    _approvisionner_gerant(client, a, pid, quantite=5)
    cid = _creer_caissier(client, a)
    _ouvrir(client, cid)
    vente_id = _vendre(client, cid, pid, quantite=1).get_json()["id"]
    r = client.get(f"/caisse/tickets/{vente_id}", headers=_h(a, "gerant"))
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["boutique"]["gerant_id"] == a["gerant"] and "Awa" in r.get_json()["vente"]["vendeur"]
    assert client.get(f"/caisse/tickets/{vente_id}", headers=_h(a, "gerant2")).status_code == 404
    assert client.get("/caisse/parametres", headers=_h(a, "gerant")).status_code == 200


def test_fiche_complete_comme_chez_l_admin(client, app, magasins):
    """L'écran du gérant envoie la même fiche que celui de l'admin (corpsDepuisForm)."""
    a = magasins["A"]
    corps = {
        "name": "Ngono", "first_name": "Alice", "email": "alice@a.test", "telephone": "+237690000001", "pays": "CM",
        "sexe": "Femme", "date_naissance": "1995-04-12", "piece_identite": {"type": "CNI", "numero": "112233"},
        "ville": "Douala", "quartier": "Akwa", "adresse": "Face pharmacie", "fonction": "Caissière",
        "date_embauche": "2026-11-01", "notes": "Formée le 12", "poste_caisse": "Caisse 1",
        "contact_urgence": {"nom": "Paul Ngono", "lien": "Frère", "telephone": "+237690000002"},
    }
    r = client.post("/users/gerant/caissiers", json=corps, headers=_h(a, "gerant"))
    assert r.status_code == 201, r.get_json()
    with app.app_context():
        u = db.tables.users.find_one({"_id": ObjectId(r.get_json()["user_id"])})
    assert u["role"] == "caissier" and str(u["gerant_id"]) == a["gerant"]
    assert u["telephone"] == "+237690000001" and u["sexe"] == "Femme" and u["poste_caisse"] == "Caisse 1"
    assert u["piece_identite"]["numero"] == "112233" and u["contact_urgence"]["lien"] == "Frère"
    assert u["ville"] == "Douala" and u["fonction"] == "Caissière"
    # Même contrôle que chez l'admin : un téléphone invalide est refusé.
    r = client.post("/users/gerant/caissiers", json={**corps, "email": "b@a.test", "telephone": "12"}, headers=_h(a, "gerant"))
    assert r.status_code == 400
