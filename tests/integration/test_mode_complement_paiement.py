"""Complément de paiement d'une vente : le mode choisi suit dans la caisse, les encaissements et la comptabilité."""
from datetime import datetime

import pytest

from tests.integration.test_caisse import h, m, ouvrir, produit, vendre  # noqa: F401
from tests.integration.test_comptabilite_complete import _tables_vides  # noqa: F401
from tests.integration.test_livraisons_magasin import _h, _produit, magasins  # noqa: F401
from tests.integration.test_retour_remboursement import _vente

PERIODE = f"debut={datetime.now():%Y-%m}-01&fin={datetime.now():%Y-%m-%d}"


def _get(client, a, url):
    r = client.get(url, headers=_h(a, "admin"))
    assert r.status_code == 200, r.get_json()
    return r.get_json()


@pytest.mark.parametrize("methode, compte", [("cash", "571"), ("om", "552"), ("momo", "552"), ("bancaire", "521")])
def test_le_mode_choisi_suit_dans_les_encaissements_et_la_comptabilite(client, magasins, methode, compte):
    a = magasins["A"]
    vente = _vente(client, a, _produit(client, a, quantite=20), 2, 100, statut="partiellement payé")
    r = client.post(f"/livraisons/ajouter-paiement/{vente}", json={"montant": 500, "methode": methode},
                    headers=_h(a, "admin"))
    assert r.status_code == 200, r.get_json()

    modes = {x["mode"]: x["entrees"] for x in _get(client, a, f"/rapports/encaissements?{PERIODE}")["par_mode"]
             if x["entrees"]}
    assert modes == ({"cash": 600} if methode == "cash" else {"cash": 100, methode: 500})
    comptes = {c["compte"]: c["entrees"] for c in _get(client, a, f"/compta/synthese?{PERIODE}")["tresorerie"]["par_compte"]}
    assert comptes[compte] == (600 if methode == "cash" else 500)
    assert comptes["571"] == (600 if methode == "cash" else 100)


def test_seules_les_especes_entrent_dans_le_tiroir_du_caissier(client, m):  # noqa: F811
    ouvrir(client, m, fond=1000)
    credit = vendre(client, m, [{"produit_id": produit(client, m), "quantite": 2}], client_id=m["client"],
                    statut_paiement="non payé", paiements=[]).get_json()
    url = f"/caisse/livraisons/ajouter-paiement/{credit['id']}"
    assert client.post(url, json={"montant": 200, "methode": "momo"}, headers=h(m, "caissier")).status_code == 200
    # Ancienne application : aucun mode envoyé, le paiement compte en espèces.
    assert client.post(url, json={"montant": 150}, headers=h(m, "caissier")).status_code == 200
    resume = client.get("/caisse/session", headers=h(m, "caissier")).get_json()["session"]["resume"]
    assert {x["mode"]: x["net"] for x in resume["modes"]} == {"cash": 150, "momo": 200}
    assert resume["especes_attendues"] == 1150


def test_sans_mode_le_paiement_garde_celui_de_la_vente(client, magasins):  # noqa: F811
    a = magasins["A"]
    vente = _vente(client, a, _produit(client, a, quantite=20), 2, 100, statut="partiellement payé")
    r = client.post(f"/livraisons/ajouter-paiement/{vente}", json={"montant": 500}, headers=_h(a, "admin"))
    assert r.status_code == 200, r.get_json()
    assert [p["methode"] for p in r.get_json()["livraison"]["paiements"]] == ["cash", "cash"]
