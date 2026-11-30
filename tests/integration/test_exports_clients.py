"""Exports Excel des clients et du relevé de dettes, avec l'en-tête de l'entreprise."""
import io

from openpyxl import load_workbook

from extensions import db
from tests.integration.test_livraisons_magasin import _h, _produit, magasins  # noqa: F401
from tests.integration.test_securite_ventes import _approvisionner_gerant


def _classeur(reponse):
    assert reponse.status_code == 200, reponse.get_data(as_text=True)[:300]
    assert "spreadsheetml" in reponse.headers["Content-Type"]
    return load_workbook(io.BytesIO(reponse.data)).active


def _textes(ws):
    return [str(c.value) for ligne in ws.iter_rows() for c in ligne if c.value is not None]


def test_export_des_clients_et_des_dettes(client, app, magasins):
    a = magasins["A"]
    with app.app_context():
        from bson import ObjectId
        db.tables.magasin.update_one({"_id": ObjectId(a["magasin"])}, {"$set": {
            "telephone": "+237 6 99 00 00 00", "numero_fiscal": "M0123", "ville": "Douala"}})
    pid = _produit(client, a)
    # Une vente à crédit pour le client A (300 × 2 = 600 dû).
    r = client.post("/admin_or_manager/livraisons", json={"produits": [{"produit_id": pid, "quantite": 2}],
                    "client_id": a["client"], "statut_paiement": "non payé", "montant_paye": 0}, headers=_h(a, "admin"))
    assert r.status_code == 201, r.get_json()
    client.post("/clients/create", data={"nom": "Sans dette"}, headers=_h(a, "admin"), content_type="multipart/form-data")

    tous = _textes(_classeur(client.get("/clients/export/excel", headers=_h(a, "admin"))))
    assert "A" in tous and any("NIU : M0123" in t for t in tous) and "Client A" in tous and "Sans dette" in tous
    dettes = _textes(_classeur(client.get("/clients/export/excel?dettes=1", headers=_h(a, "admin"))))
    assert "Client A" in dettes and "Sans dette" not in dettes and "Clients qui ont des dettes" in dettes

    releve = _classeur(client.get(f"/clients/{a['client']}/dettes/export/excel", headers=_h(a, "admin")))
    textes = _textes(releve)
    assert any(t.startswith("Relevé des dettes — Client A") for t in textes)
    assert any("2 × Riz" in t for t in textes) and "TOTAL DÛ" in textes
    total = next(r for r in releve.iter_rows(values_only=True) if r[0] == "TOTAL DÛ")
    assert total[6] == 600


def test_le_gerant_exporte_ses_clients_et_sa_boutique(client, app, magasins):
    a = magasins["A"]
    pid = _produit(client, a)
    _approvisionner_gerant(client, a, pid, quantite=5)
    assert client.post("/livraisons", json={"produits": [{"produit_id": pid, "quantite": 1}], "client_id": a["client"],
                       "statut_paiement": "non payé", "montant_paye": 0}, headers=_h(a, "gerant")).status_code == 201
    client.post("/clients/create", data={"nom": "Client de l'admin"}, headers=_h(a, "admin"), content_type="multipart/form-data")
    textes = _textes(_classeur(client.get("/clients/export/excel", headers=_h(a, "gerant"))))
    assert "Client A" in textes and "Client de l'admin" not in textes
    assert any(t.startswith("Boutique : ") for t in textes)
    releve = _classeur(client.get(f"/clients/{a['client']}/dettes/export/excel", headers=_h(a, "gerant")))
    total = next(r for r in releve.iter_rows(values_only=True) if r[0] == "TOTAL DÛ")
    assert total[6] == 300  # seulement SA vente
    assert client.get(f"/clients/{magasins['B']['client']}/dettes/export/excel", headers=_h(a, "gerant")).status_code == 404
