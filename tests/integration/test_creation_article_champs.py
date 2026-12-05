"""Création d'un article : champs obligatoires et messages lisibles."""
from tests.integration.test_produits_securite import _headers, magasins  # noqa: F401 (fixture)


def _article(**champs):
    base = {"nom": "gferg", "description": "efzgfr", "prix": "2000", "quantite": "1",
            "categorie_id": "undefined", "unite": "pièce"}
    base.update(champs)
    return {k: v for k, v in base.items() if v is not None}


def test_cout_d_achat_manquant_message_en_francais(client, magasins):
    h = _headers(magasins["A"]["admin"], "admin")
    r = client.post("/produits", data=_article(), headers=h, content_type="multipart/form-data")
    assert r.status_code == 400
    d = r.get_json()
    assert "prix_achat" in d["errors"]
    assert d["message"] == "Coût d'achat unitaire : champ obligatoire."


def test_categorie_undefined_et_cout_zero_acceptes(client, magasins):
    h = _headers(magasins["A"]["admin"], "admin")
    r = client.post("/produits", data=_article(prix_achat="0", seuil_alerte="", date_peremption="undefined"),
                    headers=h, content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()


def test_plusieurs_champs_manquants(client, magasins):
    h = _headers(magasins["A"]["admin"], "admin")
    r = client.post("/produits", data=_article(nom="", prix=None, prix_achat="-5"), headers=h,
                    content_type="multipart/form-data")
    assert r.status_code == 400
    m = r.get_json()["message"]
    assert "Nom de l'article : champ obligatoire" in m and "Prix de vente unitaire : champ obligatoire" in m
    assert "Coût d'achat unitaire : la valeur ne peut pas être négative" in m
