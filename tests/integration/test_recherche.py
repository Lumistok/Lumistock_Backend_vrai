"""Recherche globale de l'en-tête : bons résultats, et chacun reste dans son périmètre."""
from tests.integration.test_caissiers_gerant import _creer_caissier, _h_user
from tests.integration.test_livraisons_magasin import _h, _livraison_manager, magasins  # noqa: F401
from tests.integration.test_securite_ventes import _approvisionner_gerant


def _article(client, m, nom, code=None, quantite=20):
    data = {"nom": nom, "prix": "300", "prix_achat": "100", "quantite": str(quantite), "unite": "bouteille"}
    if code:
        data["code_barre"] = code
    r = client.post("/produits", data=data, headers=_h(m, "admin"), content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    return r.get_json()["produit_id"]


def _client(client, m, nom, telephone):
    r = client.post("/clients/create", data={"nom": nom, "telephone": telephone}, headers=_h(m, "admin"),
                    content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    return r.get_json()["client_id"]


def _chercher(client, headers, q):
    return client.get("/recherche", query_string={"q": q}, headers=headers)


def test_articles_sans_accents_et_par_code_barre(client, magasins):
    a, b = magasins["A"], magasins["B"]
    pid = _article(client, a, "Eau minérale 1,5 L", code="6001234500017")
    _article(client, b, "Eau minérale de B")
    r = _chercher(client, _h(a, "admin"), "eau minerale").get_json()
    assert [x["id"] for x in r["articles"]] == [pid] and r["articles"][0]["stock"] == 20
    assert "prix_achat" not in r["articles"][0]
    assert _chercher(client, _h(a, "admin"), "600123450").get_json()["articles"][0]["id"] == pid
    assert _chercher(client, _h(a, "admin"), "MINÉRALE eau").get_json()["articles"][0]["id"] == pid


def test_clients_par_nom_ou_telephone_avec_dette(client, magasins):
    a = magasins["A"]
    cid = _client(client, a, "Restaurant Chez Mama Kéké", "+237 6 71 22 33 44")
    pid = _article(client, a, "Riz")
    r = client.post("/admin_or_manager/livraisons", json={
        "produits": [{"produit_id": pid, "quantite": 4}], "statut_paiement": "partiellement payé",
        "montant_paye": 500, "client_id": cid}, headers=_h(a, "manager"))
    assert r.status_code == 201, r.get_json()
    for q in ("mama keke", "671223344", "6 71 22"):
        trouves = _chercher(client, _h(a, "admin"), q).get_json()["clients"]
        assert [c["id"] for c in trouves] == [cid], q
    fiche = _chercher(client, _h(a, "admin"), "mama").get_json()
    assert fiche["clients"][0]["dette"] == 700
    assert fiche["ventes"][0]["client"] == "Restaurant Chez Mama Kéké" and fiche["ventes"][0]["reste"] == 700


def test_vente_par_numero_et_par_facture(client, magasins):
    a, b = magasins["A"], magasins["B"]
    pid = _article(client, a, "Riz")
    vid = _livraison_manager(client, a, pid)
    for q in (f"#{vid[:8].upper()}", vid[:6], f"FAC-{vid[-8:].upper()}"):
        ventes = _chercher(client, _h(a, "admin"), q).get_json()["ventes"]
        assert [v["id"] for v in ventes] == [vid], q
    assert _chercher(client, _h(b, "admin"), vid[:8]).get_json()["ventes"] == []


def test_gerant_limite_a_sa_boutique(client, magasins):
    a = magasins["A"]
    pid = _article(client, a, "Savon de toilette")
    _article(client, a, "Savon noir")  # au magasin, pas dans la boutique
    _approvisionner_gerant(client, a, pid, quantite=6)
    vente_magasin = _livraison_manager(client, a, pid, quantite=1)
    r = _chercher(client, _h(a, "gerant"), "savon").get_json()
    assert [x["nom"] for x in r["articles"]] == ["Savon de toilette"] and r["articles"][0]["stock"] == 6
    assert r["fournisseurs"] == []
    assert _chercher(client, _h(a, "gerant"), vente_magasin[:8]).get_json()["ventes"] == []
    # Ses clients seulement (ceux de sa boutique), comme dans son écran « Clients ».
    sien = _client(client, a, "Jean Fotso", "+237672456789")
    _client(client, a, "Jean Fotsing", "+237672000000")
    r = client.post("/livraisons", json={"produits": [{"produit_id": pid, "quantite": 1}], "statut_paiement": "non payé",
                                         "montant_paye": 0, "client_id": sien}, headers=_h(a, "gerant"))
    assert r.status_code == 201, r.get_json()
    trouves = _chercher(client, _h(a, "gerant"), "jean fots").get_json()
    assert [c["id"] for c in trouves["clients"]] == [sien]
    assert [v["client"] for v in trouves["ventes"]] == ["Jean Fotso"]
    assert len(_chercher(client, _h(a, "admin"), "jean fots").get_json()["clients"]) == 2


def test_caissier_ni_clients_ni_fournisseurs_et_ses_ventes_seulement(client, magasins):
    a = magasins["A"]
    pid = _article(client, a, "Soda orange")
    _approvisionner_gerant(client, a, pid, quantite=10)
    _client(client, a, "Soda Club", "+237690000000")
    cid = _creer_caissier(client, a)  # caissier de la boutique du gérant
    r = client.get("/recherche", query_string={"q": "soda"}, headers=_h_user(cid, "caissier"))
    assert r.status_code == 200, r.get_json()
    corps = r.get_json()
    assert corps["clients"] == [] and corps["fournisseurs"] == []
    assert [x["nom"] for x in corps["articles"]] == ["Soda orange"] and corps["articles"][0]["stock"] == 10
    vente_admin = _livraison_manager(client, a, pid, quantite=1)
    assert client.get("/recherche", query_string={"q": vente_admin[:8]},
                      headers=_h_user(cid, "caissier")).get_json()["ventes"] == []


def test_saisie_trop_courte_et_sans_connexion(client, magasins):
    a = magasins["A"]
    assert _chercher(client, _h(a, "admin"), "a").status_code == 400
    assert client.get("/recherche?q=riz").status_code == 401
