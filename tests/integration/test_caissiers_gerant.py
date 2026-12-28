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
    # Refusé par défaut, même si l'admin l'accorde aux caissiers du magasin : c'est le gérant qui décide.
    client.put("/caisse/parametres", json={"annulation_autorisee": True}, headers=_h(a, "admin"))
    r = client.delete(f"/caisse/livraisons/{vente_id}", json={"motif": "Erreur de saisie"}, headers=_h_user(cid, "caissier"))
    assert r.status_code == 403 and "gérant" in r.get_json()["error"]
    assert "ventes.annuler" not in client.get("/users/me/permissions", headers=_h_user(cid, "caissier")).get_json()["permissions"]

    r = client.put("/caisse/parametres/boutique", json={"annulation_autorisee": True}, headers=_h(a, "gerant"))
    assert r.status_code == 200 and r.get_json()["annulation_autorisee"] is True
    assert client.get("/caisse/parametres", headers=_h(a, "gerant")).get_json()["annulation_autorisee"] is True
    assert client.get("/caisse/contexte", headers=_h_user(cid, "caissier")).get_json()["parametres"]["annulation_autorisee"] is True
    assert "ventes.annuler" in client.get("/users/me/permissions", headers=_h_user(cid, "caissier")).get_json()["permissions"]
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
    assert "2 disponible" in r.get_json()["error"] and pid not in r.get_json()["error"]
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


def test_fiche_detaillee_du_caissier_pour_son_gerant(client, app, magasins):
    """Le gérant voit tout le détail du caissier qu'il a créé : identité, chiffres, ventes, statistiques."""
    a = magasins["A"]
    pid = _produit(client, a, quantite=50)
    _approvisionner_gerant(client, a, pid, quantite=10)
    cid = _creer_caissier(client, a)
    _ouvrir(client, cid, fond=5000)
    assert _vendre(client, cid, pid, quantite=2).status_code == 201

    fiche = client.get(f"/caisse/caissiers/{cid}", headers=_h(a, "gerant"))
    assert fiche.status_code == 200, fiche.get_json()
    f = fiche.get_json()
    assert f["nom"] == "Awa Caisse" and f["email"] == "caisse1@a.test" and f["actif"] is True
    assert f["gerant"]["id"] == a["gerant"] and f["session"]["fond_initial"] == 5000
    assert f["aujourdhui"]["ventes"] == 1 and f["depuis_creation"]["ventes"] == 1
    assert f["depuis_creation"]["chiffre_affaires"] == 600 and f["depuis_creation"]["encaisse"] == 600

    ventes = client.get(f"/caisse/caissiers/{cid}/ventes?periode=jour", headers=_h(a, "gerant")).get_json()
    assert ventes["totaux"]["ventes"] == 1
    assert ventes["ventes"][0]["lignes"][0]["quantite"] == 2 and "prix_achat" not in str(ventes)
    stats = client.get(f"/caisse/caissiers/{cid}/statistiques?periode=mois", headers=_h(a, "gerant")).get_json()
    assert stats["kpis"]["ventes"] == 1 and stats["top_produits"][0]["quantite"] == 2

    # L'admin et le manager du magasin y ont aussi accès.
    for role in ("admin", "manager"):
        assert client.get(f"/caisse/caissiers/{cid}", headers=_h(a, role)).status_code == 200


def test_fiche_refusee_hors_de_ses_caissiers(client, app, magasins):
    a, b = magasins["A"], magasins["B"]
    cid = _creer_caissier(client, a)
    r = client.post("/users/create_caissier", json={"name": "Mag", "first_name": "Ben", "email": "ben@a.test"},
                    headers=_h(a, "admin"))
    caissier_magasin = r.get_json()["user_id"]
    chemins = ("", "/ventes", "/statistiques")
    for chemin in chemins:
        # Un autre gérant du même magasin, le gérant d'un autre magasin, l'admin d'un autre magasin.
        assert client.get(f"/caisse/caissiers/{cid}{chemin}", headers=_h(a, "gerant2")).status_code == 404
        assert client.get(f"/caisse/caissiers/{cid}{chemin}", headers=_h(b, "gerant")).status_code == 404
        assert client.get(f"/caisse/caissiers/{cid}{chemin}", headers=_h(b, "admin")).status_code == 404
        # Un caissier du magasin (créé par l'admin) n'est pas celui du gérant.
        assert client.get(f"/caisse/caissiers/{caissier_magasin}{chemin}", headers=_h(a, "gerant")).status_code == 404
        # Un caissier ne consulte pas la fiche d'un autre (ni la sienne par cette route).
        assert client.get(f"/caisse/caissiers/{cid}{chemin}", headers=_h_user(caissier_magasin, "caissier")).status_code == 403
    # Un identifiant qui n'est pas un caissier (le gérant lui-même) : introuvable.
    assert client.get(f"/caisse/caissiers/{a['gerant2']}", headers=_h(a, "admin")).status_code == 404



def test_reglage_d_annulation_propre_a_chaque_gerant(client, app, magasins):
    """Le choix d'un gérant ne vaut que pour SES caissiers ; l'admin ne peut pas l'utiliser."""
    a = magasins["A"]
    pid = _produit(client, a, quantite=20)
    _approvisionner_gerant(client, a, pid, quantite=5)
    cid = _creer_caissier(client, a)
    # Le gérant 2 autorise l'annulation : sans effet sur le caissier du gérant 1.
    assert client.put("/caisse/parametres/boutique", json={"annulation_autorisee": True}, headers=_h(a, "gerant2")).status_code == 200
    _ouvrir(client, cid)
    vente_id = _vendre(client, cid, pid, quantite=1).get_json()["id"]
    assert client.post(f"/caisse/ventes/{vente_id}/annuler", json={"motif": "x"}, headers=_h_user(cid, "caissier")).status_code == 403
    # Route réservée aux gérants ; valeur obligatoirement vrai ou faux.
    assert client.put("/caisse/parametres/boutique", json={"annulation_autorisee": True}, headers=_h(a, "admin")).status_code == 403
    assert client.put("/caisse/parametres/boutique", json={"annulation_autorisee": "oui"}, headers=_h(a, "gerant")).status_code == 400


# --------------------------------------------------------------------------- fiche d'un article (gérant, caissier)
def test_fiche_article_de_la_boutique_pour_le_gerant_et_sa_caissiere(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a, quantite=50)
    _approvisionner_gerant(client, a, pid, quantite=10)
    cid = _creer_caissier(client, a)
    _ouvrir(client, cid)
    assert _vendre(client, cid, pid, quantite=3).status_code == 201

    for h in (_h(a, "gerant"), _h_user(cid, "caissier")):
        r = client.get(f"/caisse/articles/{pid}", headers=h)
        assert r.status_code == 200, r.get_json()
        f = r.get_json()
        assert f["portee"] == "boutique" and f["stock"] == 7 and f["numeros_serie"] is None
        mouvements = [(m["libelle"], m["quantite"]) for m in f["historique"]]
        # Vu depuis la boutique : la remise du magasin entre (+10), la vente à la caisse sort (-3).
        assert ("Reçu du magasin", 10) in mouvements and ("Vente à la caisse", -3) in mouvements
        assert f["chiffres"]["vendu_30_jours"] == 3 and f["chiffres"]["recu_total"] == 10
        vente = next(m for m in f["historique"] if m["libelle"] == "Vente à la caisse")
        assert "Awa" in vente["par"]
        texte = r.get_data(as_text=True)
        assert "prix_achat" not in texte and "prix_unitaire" not in texte


def test_fiche_article_du_magasin_pour_le_caissier_du_magasin(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a, quantite=50)
    _approvisionner_gerant(client, a, pid, quantite=10)
    r = client.post("/users/create_caissier", json={"name": "Mag", "first_name": "Ben", "email": "ben@a.test"},
                    headers=_h(a, "admin"))
    cid = r.get_json()["user_id"]
    _ouvrir(client, cid)
    assert _vendre(client, cid, pid, quantite=4).status_code == 201

    f = client.get(f"/caisse/articles/{pid}", headers=_h_user(cid, "caissier")).get_json()
    assert f["portee"] == "magasin" and f["stock"] == 36
    libelles = [m["libelle"] for m in f["historique"]]
    assert any(l.startswith("Remis au gérant") for l in libelles) and "Vente" in libelles
    assert "prix_achat" not in str(f) and "prix_unitaire" not in str(f)


def test_fiche_article_hors_de_son_stock(client, app, magasins):
    a, b = magasins["A"], magasins["B"]
    pid = _produit(client, a, quantite=5)  # jamais remis au gérant
    assert client.get(f"/caisse/articles/{pid}", headers=_h(a, "gerant")).status_code == 404
    _approvisionner_gerant(client, a, pid, quantite=2)
    assert client.get(f"/caisse/articles/{pid}", headers=_h(a, "gerant")).status_code == 200
    # Un autre gérant du magasin, le gérant d'un autre magasin : introuvable. L'admin a sa propre fiche.
    assert client.get(f"/caisse/articles/{pid}", headers=_h(a, "gerant2")).status_code == 404
    assert client.get(f"/caisse/articles/{pid}", headers=_h(b, "gerant")).status_code == 404
    assert client.get(f"/caisse/articles/{pid}", headers=_h(a, "admin")).status_code == 403
    assert client.get("/caisse/articles/pas-un-id", headers=_h(a, "gerant")).status_code == 404


def test_fiche_article_numeros_de_serie_pour_le_caissier(client, app, magasins):
    from services import numeros_serie_service

    a = magasins["A"]
    pid = _produit(client, a, quantite=0)
    with app.app_context():
        numeros_serie_service.definir_actif(a["magasin"], True)
        db.tables.produits.update_one({"_id": ObjectId(pid)}, {"$set": {"suivi_serie": True, "quantite": 2}})
        produit = db.tables.produits.find_one({"_id": ObjectId(pid)})
        numeros_serie_service.entrer(produit, ["SN-001", "SN-002"], "approvisionnement", cout=777.0)
    r = client.post("/users/create_caissier", json={"name": "Mag", "first_name": "Ben", "email": "ben@a.test"},
                    headers=_h(a, "admin"))
    cid = r.get_json()["user_id"]
    f = client.get(f"/caisse/articles/{pid}", headers=_h_user(cid, "caissier")).get_json()
    assert [n["numero_serie"] for n in f["numeros_serie"]] == ["SN-001", "SN-002"]
    assert all(n["statut"] == "en_stock" and n["historique"] for n in f["numeros_serie"])
    # Le coût d'achat (777) ne doit apparaître dans aucune valeur. On compare les
    # valeurs, pas le texte : un identifiant ou une date peut contenir « 777 ».
    def valeurs(o):
        if isinstance(o, dict):
            for v in o.values():
                yield from valeurs(v)
        elif isinstance(o, list):
            for v in o:
                yield from valeurs(v)
        else:
            yield o
    assert not any(isinstance(v, (int, float)) and not isinstance(v, bool) and v == 777 for v in valeurs(f))
    assert "cout" not in str(f)
