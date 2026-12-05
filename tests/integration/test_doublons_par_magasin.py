"""Un même article, client ou fournisseur peut exister dans deux magasins
différents ; le doublon n'est refusé qu'à l'intérieur d'un magasin."""
from tests.integration.test_produits_securite import _headers, magasins  # noqa: F401 (fixture)

MP = "multipart/form-data"


def _article(client, h, nom="Riz 25 kg", **extra):
    data = {"nom": nom, "prix": "100", "prix_achat": "50", "quantite": "1", "unite": "pièce", **extra}
    return client.post("/produits", data=data, headers=h, content_type=MP)


def test_meme_article_dans_deux_magasins(client, magasins):
    a = _headers(magasins["A"]["admin"], "admin")
    b = _headers(magasins["B"]["admin"], "admin")
    assert _article(client, a, code_barre="2000000000015").status_code == 201
    # Autre magasin : même nom et même code-barre acceptés.
    r = _article(client, b, code_barre="2000000000015")
    assert r.status_code == 201, r.get_json()
    # Même magasin : refusé.
    assert _article(client, a).status_code == 409


def test_meme_client_dans_deux_magasins(client, magasins):
    a = _headers(magasins["A"]["admin"], "admin")
    b = _headers(magasins["B"]["admin"], "admin")
    data = {"nom": "Jean", "telephone": "+237690112233"}
    assert client.post("/clients/create", data=data, headers=a, content_type=MP).status_code == 201
    r = client.post("/clients/create", data=data, headers=b, content_type=MP)
    assert r.status_code == 201, r.get_json()
    assert client.post("/clients/create", data=data, headers=a, content_type=MP).status_code == 409


def test_meme_fournisseur_dans_deux_magasins(client, magasins):
    a = _headers(magasins["A"]["admin"], "admin")
    b = _headers(magasins["B"]["admin"], "admin")
    data = {"nom": "Sodecoton"}
    assert client.post("/fournisseurs", json=data, headers=a).status_code == 201
    r = client.post("/fournisseurs", json=data, headers=b)
    assert r.status_code == 201, r.get_json()
    assert client.post("/fournisseurs", json=data, headers=a).status_code == 409


def test_dans_un_magasin_casse_et_espaces_ne_creent_pas_de_doublon(client, magasins):
    a = _headers(magasins["A"]["admin"], "admin")
    r = _article(client, a, "  Riz   25 kg ")
    assert r.status_code == 201
    produit_id = r.get_json()["produit_id"]
    assert client.get(f"/produits/{produit_id}", headers=a).get_json()["nom"] == "Riz 25 kg"
    for variante in ("RIZ 25 KG", "riz 25 kg  "):
        r = _article(client, a, variante)
        assert r.status_code == 409 and "existe déjà" in r.get_json()["error"]
    # Renommer un autre article avec ce nom est aussi refusé.
    autre = _article(client, a, "Huile 1 L").get_json()["produit_id"]
    r = client.put(f"/produits/{autre}", data={"nom": "riz 25 KG"}, headers=a, content_type=MP)
    assert r.status_code == 409


def test_article_en_corbeille_message_clair(client, magasins):
    a = _headers(magasins["A"]["admin"], "admin")
    produit_id = _article(client, a, "Sucre").get_json()["produit_id"]
    assert client.delete(f"/produits/{produit_id}", headers=a).status_code == 200
    r = _article(client, a, "sucre")
    assert r.status_code == 409 and "corbeille" in r.get_json()["error"]


def test_fournisseur_casse_et_espaces(client, magasins):
    a = _headers(magasins["A"]["admin"], "admin")
    assert client.post("/fournisseurs", json={"nom": "Sodecoton"}, headers=a).status_code == 201
    assert client.post("/fournisseurs", json={"nom": " sodecoton  "}, headers=a).status_code == 409
