"""Assistant de la cloche : compte rendu de la veille et données selon le rôle (l'IA est simulée)."""

from datetime import datetime, timedelta

import pytest
from bson import ObjectId

from extensions import db
from services import audio_summary_service as module_resume
from services import interactive_voice_service as module_question
from services import ia_contexte
from utils.heure import maintenant, vers_utc


@pytest.fixture(autouse=True)
def caches_vides():
    ia_contexte.vider_cache()
    yield
    ia_contexte.vider_cache()


@pytest.fixture
def magasin(app, clear_db):
    with app.test_request_context():
        hier_midi = vers_utc(datetime.combine((maintenant() - timedelta(days=1)).date(), datetime.min.time()) + timedelta(hours=12))
    now = datetime.utcnow()
    mag, admin, gerant, autre_gerant, client = ObjectId(), ObjectId(), ObjectId(), ObjectId(), ObjectId()
    cache_gerant, cache_autre = ObjectId(), ObjectId()
    t = db.tables
    t.magasin.insert_one({"_id": mag, "denomination": "Boutique Test", "devise": "XAF", "is_active": True, "created_at": now})
    t.users.insert_many([
        {"_id": admin, "role": "admin", "first_name": "Ada", "name": "Admin", "email": "a@t.com", "magasin_id": mag, "is_active": True},
        {"_id": gerant, "role": "gerant", "first_name": "Gil", "name": "Gerant", "email": "g@t.com", "magasin_id": mag, "is_active": True},
        {"_id": autre_gerant, "role": "gerant", "first_name": "Odile", "name": "Autre", "email": "o@t.com", "magasin_id": mag, "is_active": True},
    ])
    t.clients.insert_one({"_id": client, "nom": "Client Fidèle", "magasin_id": mag, "created_at": now})
    t.produits.insert_many([{"nom": f"Article {i}", "quantite": 50 + i, "prix": 1000, "prix_achat": 600, "magasin_id": mag,
                             "created_at": now} for i in range(200)])
    t.produits.insert_many([
        {"_id": cache_gerant, "nom": "Chargeur rapide", "quantite": 1, "prix": 10, "prix_achat": 5, "magasin_id": mag, "created_at": now},
        {"_id": cache_autre, "nom": "Ecran secret", "quantite": 1, "prix": 10, "prix_achat": 5, "magasin_id": mag, "created_at": now},
    ])
    t.stocks_livreur.insert_many([
        {"livreur_id": gerant, "produit_id": cache_gerant, "quantite": 7},
        {"livreur_id": autre_gerant, "produit_id": cache_autre, "quantite": 4},
    ])
    vente = {
        "magasin_id": mag, "client_id": client, "statut_livraison": "livrée", "created_at": hier_midi, "date_livraison": hier_midi,
        "montant_produits": 3000.0, "montant_total": 3000.0, "montant_paye": 1000.0,
        "produits": [{"produit_id": ObjectId(), "nom": "Article 1", "quantite": 3, "prix": 1000, "prix_achat": 600}],
    }
    t.livraisons.insert_many([
        {**vente, "livreur_id": gerant},
        # Vente de l'admin il y a 10 jours : hors de la journée d'hier.
        {**vente, "manager_id": admin, "created_at": now - timedelta(days=10), "date_livraison": now - timedelta(days=10),
         "montant_produits": 99000.0},
    ])
    return {"app": app, "admin": t.users.find_one({"_id": admin}), "gerant": t.users.find_one({"_id": gerant})}


def test_compte_rendu_de_la_veille(magasin):
    with magasin["app"].test_request_context():
        texte = ia_contexte.donnees_veille(magasin["admin"])
    hier = texte.split("\n")[1]
    assert hier.startswith("VENTES D'HIER") and "tout le magasin" in hier
    assert "1 vente(s)" in hier and "3 000 FCFA HT" in hier and "laissé à crédit 2 000 FCFA" in hier
    assert "Article 1 : 3 unité(s)" in texte and "Gil Gerant : 1 vente(s)" in texte
    assert "99 000" not in texte  # la vente d'il y a 10 jours n'est pas comptée
    assert "30 derniers jours" not in texte


def test_resume_vocal_parle_d_hier(magasin, monkeypatch):
    appels = []
    monkeypatch.setattr(module_resume, "appeler_ia", lambda messages, **k: appels.append(messages) or "Bonjour Ada.")
    with magasin["app"].test_request_context():
        module_resume.AudioSummaryService.get_summary_text(str(magasin["admin"]["_id"]), None)
    consignes, donnees = appels[0][0]["content"], appels[0][1]["content"]
    assert "JOURNÉE D'HIER" in consignes and "tout le magasin" in consignes
    assert "VENTES D'HIER" in donnees


def test_admin_voit_tout_le_stock(magasin):
    with magasin["app"].test_request_context():
        texte = ia_contexte.donnees_completes(magasin["admin"], "Combien reste-t-il de Chargeur rapide ?")
    assert "STOCK DU MAGASIN" in texte and "202 article(s)" in texte
    # Article cité dans la question : présent même s'il n'est pas parmi les plus gros stocks.
    assert "Chargeur rapide : 1, vente 10 FCFA, achat 5 FCFA" in texte
    assert "STOCK DU GÉRANT Gil Gerant" in texte and "STOCK DU GÉRANT Odile Autre" in texte
    assert len(texte) < 20000  # reste sous la limite de taille acceptée par l'IA


def test_gerant_ne_voit_que_son_stock(magasin, monkeypatch):
    appels = []
    monkeypatch.setattr(module_question, "appeler_ia", lambda messages, **k: appels.append(messages) or "Il vous en reste 7.")
    with magasin["app"].test_request_context():
        module_question.InteractiveVoiceService.get_answer_text(str(magasin["gerant"]["_id"]), None, "Il me reste combien de chargeurs ?")
    donnees = appels[0][1]["content"]
    assert "MON STOCK EN MAIN" in donnees and "Chargeur rapide : 7" in donnees
    assert "Ecran secret" not in donnees and "STOCK DU MAGASIN" not in donnees and "Article 150" not in donnees
    assert "VENTES D'HIER (" in donnees and "mes ventes" in donnees


@pytest.mark.parametrize("question, attendu", [
    ("Ai-je gagné ou perdu en octobre ?", ("2026-10-01", "2026-10-31")),
    ("gain ou perte du 1er au 15 novembre", ("2026-11-01", "2026-11-15")),
    ("du 01/10/2026 au 15/10/2026", ("2026-10-01", "2026-10-15")),
    ("entre septembre et novembre", ("2026-09-01", "2026-11-30")),
    ("les 90 derniers jours", ("2026-09-02", "2026-11-30")),
    ("le mois dernier", ("2026-10-01", "2026-10-31")),
    ("la semaine passée", ("2026-11-23", "2026-11-29")),
    ("en décembre", ("2025-12-01", "2025-12-31")),  # mois cité sans année = le dernier écoulé
    ("l'année dernière", ("2025-01-01", "2025-12-31")),
    ("le 5 novembre", ("2026-11-05", "2026-11-05")),
])
def test_periode_reconnue(question, attendu):
    from datetime import date
    debut, fin, _ = ia_contexte.periode_de_question(question, date(2026, 11, 30))
    assert (debut.isoformat(), fin.isoformat()) == attendu


def test_pas_de_periode():
    from datetime import date
    assert ia_contexte.periode_de_question("Bonjour, quel article se vend le mieux ?", date(2026, 11, 30)) is None


def test_gain_ou_perte_admin(magasin):
    with magasin["app"].test_request_context():
        texte = ia_contexte.donnees_completes(magasin["admin"], "Ai-je gagné ou perdu hier ?")
    bloc = texte[texte.index("RÉSULTAT (GAIN OU PERTE)"):]
    periode = next(l for l in bloc.splitlines() if l.startswith("PÉRIODE DEMANDÉE — hier"))
    # Vente d'hier : 3 000 HT pour 3 articles achetés 600 → marge 1 200.
    assert "ventes nettes 3 000 FCFA HT" in periode and "marge brute 1 200 FCFA" in periode and "GAIN" in periode
    assert "Résultat mois par mois" in bloc


def test_gerant_sans_resultat(magasin):
    with magasin["app"].test_request_context():
        texte = ia_contexte.donnees_completes(magasin["gerant"], "J'ai gagné combien hier ?")
    assert "MES VENTES — PÉRIODE DEMANDÉE (hier" in texte and "réservés à l'administrateur" in texte
    assert "RÉSULTAT (GAIN OU PERTE)" not in texte and "coût d'achat des articles vendus" not in texte
