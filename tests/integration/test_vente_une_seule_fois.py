"""Un panier envoyé deux fois après une coupure ne crée qu'une vente (services/cles_ventes.py)."""
from bson import ObjectId

from extensions import db
from tests.integration.test_caisse import m, ouvrir, produit, stock, vendre  # noqa: F401
from tests.integration.test_livraisons_magasin import _h, _produit, magasins  # noqa: F401

CLE = "panier-0123456789abcdef"


def _vendre(client, m, produit_id, cle=None, quantite=2, role="manager"):
    corps = {"produits": [{"produit_id": produit_id, "quantite": quantite, "prix": 500}], "client_id": m["client"],
             "statut_paiement": "payé", "montant_paye": 500 * quantite, "methode_paiement": "cash"}
    if cle is not None:
        corps["cle_vente"] = cle
    return client.post("/admin_or_manager/livraisons", json=corps, headers=_h(m, role))


def _etat(app, m, produit_id):
    with app.app_context():
        return (db.tables.livraisons.count_documents({"magasin_id": ObjectId(m["magasin"])}),
                db.tables.produits.find_one({"_id": ObjectId(produit_id)})["quantite"])


def test_meme_panier_renvoye_donne_la_meme_vente(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    premiere = _vendre(client, a, pid, CLE)
    assert premiere.status_code == 201, premiere.get_json()
    apres_une = _etat(app, a, pid)
    seconde = _vendre(client, a, pid, CLE)
    assert seconde.status_code == 201
    assert seconde.get_json()["livraison_id"] == premiere.get_json()["livraison_id"]
    assert seconde.get_json()["deja_enregistree"] is True
    assert _etat(app, a, pid) == apres_une


def test_sans_cle_rien_ne_change(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    ventes = {_vendre(client, a, pid).get_json()["livraison_id"] for _ in range(2)}
    assert len(ventes) == 2 and _etat(app, a, pid)[0] == 2


def test_une_vente_refusee_ne_garde_pas_la_cle(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    assert _vendre(client, a, pid, CLE, quantite=100000).status_code >= 400
    assert _vendre(client, a, pid, CLE).status_code == 201
    assert _etat(app, a, pid)[0] == 1


def test_contenu_different_avec_la_meme_cle_est_signale(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    assert _vendre(client, a, pid, CLE).status_code == 201
    r = _vendre(client, a, pid, CLE, quantite=3)
    assert r.status_code == 409 and r.get_json()["deja_enregistree"] is True
    assert _etat(app, a, pid)[0] == 1


def test_la_cle_est_propre_au_vendeur_et_au_magasin(client, app, magasins):
    a, b = magasins["A"], magasins["B"]
    premiere = _vendre(client, a, _produit(client, a), CLE)
    autre = _vendre(client, b, _produit(client, b), CLE)
    assert premiere.status_code == autre.status_code == 201
    assert autre.get_json()["livraison_id"] != premiere.get_json()["livraison_id"]


def test_cle_invalide_refusee(client, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    for cle in ("court", "x" * 65, "avec espace 0123456789", 12, ["a"]):
        assert _vendre(client, a, pid, cle).status_code == 400


def test_vente_annulee_depuis_n_est_pas_recreee(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    vente = _vendre(client, a, pid, CLE).get_json()["livraison_id"]
    with app.app_context():
        from datetime import datetime
        db.tables.livraisons.update_one({"_id": ObjectId(vente)}, {"$set": {"deleted_at": datetime.utcnow()}})
    assert _vendre(client, a, pid, CLE).status_code == 409


def test_a_la_caisse_le_ticket_d_origine_revient(client, app, m):  # noqa: F811
    pid = produit(client, m)
    ouvrir(client, m)
    premiere = vendre(client, m, [{"produit_id": pid, "quantite": 2}], cle_vente=CLE)
    assert premiere.status_code == 201, premiere.get_json()
    seconde = vendre(client, m, [{"produit_id": pid, "quantite": 2}], cle_vente=CLE)
    assert seconde.status_code == 201 and seconde.get_json() == premiere.get_json()
    assert stock(app, pid) == 18
    autre = vendre(client, m, [{"produit_id": pid, "quantite": 3}], cle_vente=CLE)
    assert autre.status_code == 409 and autre.get_json()["deja_enregistree"] is True
    assert stock(app, pid) == 18
