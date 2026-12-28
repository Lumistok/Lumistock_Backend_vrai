"""Synchronisation : chaque rôle envoie ce que ses écrans permettent, et rien d'autre."""
from datetime import datetime, timedelta

import pytest
from bson import ObjectId

from app import create_app
from database.codec import from_row, to_row
from database.schema import tables
from database.sync import SYNC_TABLES
from extensions import db
from routes.sync_routes import ligne_json
from tests.test_config import TestConfig
from utils.jwt_token import generate_token

T0 = datetime(2026, 11, 1, 8)


def _application():
    application = create_app(TestConfig)
    from utils.rate_limit import tout_reinitialiser
    tout_reinitialiser()
    with application.app_context():
        db.create_all()
    return application


class Cote:
    """Le serveur ou l'ordinateur : mêmes données au départ, puis chacun travaille de son côté."""

    def __init__(self):
        self.app = _application()
        self.web = self.app.test_client()

    def appeler(self, methode, chemin, qui, statut=(200, 201), **corps):
        with self.app.app_context():
            jeton = generate_token(user_id=str(qui["_id"]), role=qui["role"])
        r = self.web.open(chemin, method=methode, headers={"Authorization": f"Bearer {jeton}"}, **corps)
        assert r.status_code in statut, (chemin, r.status_code, r.get_json())
        return r.get_json()

    def lignes(self, nom):
        with self.app.app_context(), db.connection() as connexion:
            return {ligne["_id"]: ligne_json(tables[nom], ligne) for ligne in connexion.execute(tables[nom].select()).mappings()}

    def fiche(self, nom, identifiant):
        with self.app.app_context():
            return db.tables[nom].find_one({"_id": ObjectId(str(identifiant))})

    def changer(self, table, identifiant, /, **champs):
        with self.app.app_context():
            db.tables[table].update_one({"_id": ObjectId(str(identifiant))}, {"$set": {**champs, "updated_at": datetime.utcnow()}})


class Boutique:
    def __init__(self):
        self.serveur, self.poste = Cote(), Cote()
        magasin, autre = ObjectId(), ObjectId()
        base = {"created_at": T0, "updated_at": T0}
        self.magasin, self.autre = magasin, autre
        documents = [("magasin", {"_id": m, "denomination": n, "is_active": True, "country_code": "CM", "devise": "XAF", **base})
                     for m, n in ((magasin, "Ici"), (autre, "Ailleurs"))]
        self.comptes = {}
        for nom, role, m, plus in (("admin", "admin", magasin, {}), ("manager", "manager", magasin, {}), ("gerant", "gerant", magasin, {}),
                                   ("gerant2", "gerant", magasin, {}), ("caissier", "caissier", magasin, {}), ("voisin", "admin", autre, {})):
            compte = {"_id": ObjectId(), "name": nom, "first_name": "T", "email": f"{nom}@b.test", "password": f"empreinte-{nom}",
                      "role": role, "magasin_id": m, "is_active": True, **plus, **base}
            self.comptes[nom] = compte
            documents.append(("users", compte))
        lot = {"id": "lot1", "date": T0, "quantite_initiale": 60.0, "quantite_restante": 60.0, "prix_unitaire": 50.0, "origine": "stock"}
        self.riz, self.ailleurs, self.client = ObjectId(), ObjectId(), ObjectId()
        documents += [
            ("produits", {"_id": self.riz, "nom": "Riz", "prix": 100.0, "prix_achat": 50.0, "quantite": 40, "quantite_initiale": 40, "unite": "kg",
                          "etat": "en stock", "magasin_id": magasin, "mouvements_stock": [], "lots": [lot], **base}),
            ("produits", {"_id": self.ailleurs, "nom": "Sel", "prix": 10.0, "prix_achat": 5.0, "quantite": 5, "unite": "kg",
                          "magasin_id": autre, "mouvements_stock": [], **base}),
            ("clients", {"_id": self.client, "nom": "Awa", "telephone": "690000000", "magasin_id": magasin, "montant_en_caisse": 0.0, **base}),
        ]
        documents += [("stocks_livreur", {"_id": ObjectId(), "livreur_id": self.comptes[g]["_id"], "produit_id": self.riz, "quantite": 10, **base})
                      for g in ("gerant", "gerant2")]
        for cote in (self.serveur, self.poste):
            with cote.app.app_context():
                for nom, document in documents:
                    with db.connection(write=True) as connexion:
                        connexion.execute(tables[nom].insert().values(**to_row(tables[nom], document)))
        self.recu = {nom: self.poste.lignes(nom) for nom in SYNC_TABLES}

    def modifiees(self):
        """Lignes changées sur l'ordinateur, comme le moteur de synchronisation les envoie."""
        lignes = []
        for nom, regle in SYNC_TABLES.items():
            if regle["direction"] == "pull":
                continue
            for identifiant, ligne in self.poste.lignes(nom).items():
                avant = self.recu[nom].get(identifiant)
                if avant == ligne:
                    continue
                entree = {"table": nom, "row": ligne}
                if avant:
                    entree["avant"] = {c: v for c, v in avant.items() if ligne[c] != v}
                    entree["base"] = {c: avant[c] for c in regle.get("counters", [])}
                lignes.append(entree)
        return lignes

    def envoyer(self, qui, lignes=None, statut=(200,), ancienne=False):
        lignes = self.modifiees() if lignes is None else lignes
        if ancienne:
            lignes = [{c: v for c, v in ligne.items() if c != "avant"} for ligne in lignes]
        corps = {"rows": lignes, **({} if ancienne else {"push_id": str(ObjectId())})}
        return self.serveur.appeler("POST", "/sync/push", self.comptes[qui], statut, json=corps)

    def vendre(self, cote, qui, quantite, paye=None):
        chemin = "/livraisons" if qui.startswith("gerant") else "/admin_or_manager/livraisons"
        paye = quantite * 100 if paye is None else paye
        return cote.appeler("POST", chemin, self.comptes[qui], json={
            "client_id": str(self.client), "produits": [{"produit_id": str(self.riz), "quantite": quantite, "prix": 100}],
            "statut_paiement": "payé" if paye == quantite * 100 else "partiellement payé" if paye else "non payé",
            "methode_paiement": "cash", "montant_paye": paye,
            "paiements": [{"methode": "cash", "montant": paye}] if paye else []})["livraison_id"]


@pytest.fixture
def b():
    boutique = Boutique()
    yield boutique
    for cote in (boutique.serveur, boutique.poste):
        with cote.app.app_context():
            db.engine.dispose()


def _refus(reponse):
    return {(r["table"], r["reason"]) for r in reponse["rejected"]}


# ------------------------------------------------------------------ chaque rôle garde ce qu'il peut faire
def test_journee_du_gerant(b):
    pc, gerant = b.poste, b.comptes["gerant"]
    b.vendre(pc, "gerant", 2)
    credit = b.vendre(pc, "gerant", 3, paye=100)
    pc.appeler("POST", f"/livraisons/ajouter-paiement/{credit}", gerant, json={"montant": 50, "methode": "cash"})
    annulee = b.vendre(pc, "gerant", 1)
    pc.appeler("DELETE", f"/livraisons/{annulee}", gerant, json={"motif": "erreur"})
    pc.appeler("POST", "/clients/create", gerant, data={"nom": "Bala", "telephone": "691111111", "ville": "Douala", "quartier": "Akwa"},
               content_type="multipart/form-data")
    pc.appeler("POST", "/stock-livreur/retour-magasin", gerant, json={"produits": [{"produit_id": str(b.riz), "quantite": 2}]})

    assert b.envoyer("gerant")["rejected"] == []
    for cote in (b.serveur, pc):
        article = cote.fiche("produits", b.riz)
        assert article["quantite"] == 42 and article["lots"][0]["quantite_restante"] == 55 and article["prix_achat"] == 50
        stock = next(s for s in cote.lignes("stocks_livreur").values() if s["livreur_id"] == str(gerant["_id"]))
        assert stock["quantite"] == 3
        assert cote.fiche("livraisons", credit)["montant_paye"] == 150
        assert cote.fiche("livraisons", annulee)["deleted_at"]


def test_annuler_plus_tard_rend_le_stock_du_gerant(b):
    vente = b.vendre(b.poste, "gerant", 4)
    b.envoyer("gerant")
    b.recu = {nom: b.serveur.lignes(nom) for nom in SYNC_TABLES}
    b.poste.appeler("DELETE", f"/livraisons/{vente}", b.comptes["gerant"], json={"motif": "erreur"})
    assert b.envoyer("gerant")["rejected"] == []
    assert sorted(s["quantite"] for s in b.serveur.lignes("stocks_livreur").values()) == [10, 10]


def test_retour_d_un_client_du_gerant(b):
    vente = b.vendre(b.poste, "gerant", 4)
    b.envoyer("gerant")
    b.recu = {nom: b.serveur.lignes(nom) for nom in SYNC_TABLES}
    # Même sans le droit de modifier ou d'annuler une vente.
    b.serveur.changer("magasin", b.magasin, permissions_roles={"ventes.modifier": [], "ventes.annuler": []})
    b.poste.appeler("POST", "/livraisons/retour", b.comptes["gerant"], json={
        "livraison_id": vente, "livreur_id": str(b.comptes["gerant"]["_id"]), "motif": "abîmé",
        "produits": [{"produit_id": str(b.riz), "quantite": 1, "is_conditionne": False}]})
    assert b.envoyer("gerant")["rejected"] == []
    assert b.serveur.fiche("livraisons", vente)["montant_total"] == 300


def test_journee_du_manager(b):
    pc, manager = b.poste, b.comptes["manager"]
    b.vendre(pc, "manager", 5)
    pc.appeler("PUT", f"/produits/{b.riz}", manager, data={"prix": "120"}, content_type="multipart/form-data")
    pc.appeler("POST", f"/produits/{b.riz}/approvisionner", manager, json={"quantite": 10, "prix_achat": 60})
    pc.appeler("POST", "/fournisseurs", manager, json={"nom": "Grossiste", "telephone": "690000001", "ville": "Douala"})
    pc.appeler("POST", "/charges/", manager, json={"nom": "Loyer", "montant": 5000, "categorie": "Loyer"})
    assert b.envoyer("manager")["rejected"] == []
    article = b.serveur.fiche("produits", b.riz)
    assert (article["quantite"], article["prix"], len(article["lots"])) == (45, 120, 2)


def test_ventes_du_caissier_envoyees_par_le_manager(b):
    caissier = b.comptes["caissier"]
    b.poste.appeler("POST", "/caisse/session/ouvrir", caissier, json={"fond_initial": 0})
    b.poste.appeler("POST", "/caisse/ventes", caissier, json={
        "produits": [{"produit_id": str(b.riz), "quantite": 2, "prix": 100}], "statut_paiement": "payé",
        "paiements": [{"methode": "cash", "montant": 200}]})
    assert b.envoyer("manager")["rejected"] == []
    assert b.serveur.fiche("produits", b.riz)["quantite"] == 38


# ------------------------------------------------------------------ rien de plus que ses écrans
def _article(b, **champs):
    b.poste.changer("produits", b.riz, **champs)


@pytest.mark.parametrize("champs", [{"prix": 1.0}, {"prix_achat": 1.0}, {"quantite": 90}, {"quantite": 1}, {"nom": "X"},
                                    {"lots": []}, {"deleted_at": datetime(2026, 12, 1)}])
def test_gerant_ne_change_pas_un_article(b, champs):
    _article(b, **champs)
    avant = b.serveur.fiche("produits", b.riz)
    assert _refus(b.envoyer("gerant")) == {("produits", "droits_insuffisants")}
    b.envoyer("gerant", ancienne=True, statut=(403,))
    assert b.serveur.fiche("produits", b.riz) == avant
    # L'administrateur se connecte sur le même ordinateur : la modification part.
    assert b.envoyer("admin")["rejected"] == []


@pytest.mark.parametrize("qui", ["gerant", "manager"])
def test_reglages_du_magasin(b, qui):
    b.poste.changer("magasin", b.magasin, permissions_roles={"produits.creer": ["manager"]}, denomination="Autre nom")
    assert _refus(b.envoyer(qui)) == {("magasin", "droits_insuffisants")}
    assert "permissions_roles" not in b.serveur.fiche("magasin", b.magasin)


def test_licence_decidee_par_le_serveur(b):
    b.poste.changer("magasin", b.magasin, licence={"plan": "illimité"}, denomination="Nouveau nom")
    assert b.envoyer("admin")["rejected"] == []
    magasin = b.serveur.fiche("magasin", b.magasin)
    assert "licence" not in magasin and magasin["denomination"] == "Nouveau nom"


def test_droit_retire_au_manager(b):
    for cote in (b.serveur, b.poste):
        cote.changer("magasin", b.magasin, permissions_roles={"produits.modifier": [], "produits.importer": []})
    b.recu = {nom: b.poste.lignes(nom) for nom in SYNC_TABLES}
    _article(b, prix=1.0)
    assert _refus(b.envoyer("manager")) == {("produits", "droits_insuffisants")}


def test_gerant_et_les_autres(b):
    """Ni la vente d'un autre, ni son stock, ni le sien sans vente, ni les finances, ni une suppression."""
    vente = b.vendre(b.poste, "gerant2", 1)
    b.envoyer("admin")
    b.recu = {nom: b.poste.lignes(nom) for nom in SYNC_TABLES}
    b.poste.changer("livraisons", vente, montant_paye=0.0)
    with b.poste.app.app_context():
        for stock in list(db.tables.stocks_livreur.find({})):
            db.tables.stocks_livreur.update_one({"_id": stock["_id"]}, {"$set": {"quantite": 99, "updated_at": datetime.utcnow()}})
        db.tables.charges.insert_one({"nom": "X", "montant": 1.0, "magasin_id": b.magasin, "date_charge": datetime.utcnow(),
                                      "created_at": datetime.utcnow(), "updated_at": datetime.utcnow()})
        db.tables.clients.delete_one({"_id": b.client})
    reponse = b.envoyer("gerant")
    assert reponse["applied"] == []
    assert _refus(reponse) == {(t, "droits_insuffisants") for t in ("livraisons", "stocks_livreur", "charges", "sync_deletions")}


def test_journal_d_audit_ecrit_par_le_serveur_seulement(b):
    ligne = {"_id": str(ObjectId()), "action": "store.update", "magasin_id": str(b.magasin)}
    reponse = b.envoyer("admin", [{"table": "audit_logs", "row": ligne}])
    assert reponse["applied"] == [] and ligne["_id"] not in b.serveur.lignes("audit_logs")
    noms = [t["name"] for t in b.serveur.appeler("GET", "/sync/schema", b.comptes["admin"])["tables"]]
    assert "audit_logs" not in noms


def test_periode_cloturee(b):
    vente = b.vendre(b.poste, "admin", 2)
    b.envoyer("admin")
    b.recu = {nom: b.poste.lignes(nom) for nom in SYNC_TABLES}
    b.serveur.changer("magasin", b.magasin, compta_date_verrouillage=datetime.utcnow() + timedelta(days=1))
    b.poste.appeler("DELETE", f"/livraisons/{vente}", b.comptes["admin"], json={"motif": "erreur"})
    lignes = [ligne for ligne in b.modifiees() if ligne["table"] == "livraisons"]
    assert _refus(b.envoyer("admin", lignes)) == {("livraisons", "periode_cloturee")}
    b.envoyer("admin", lignes, ancienne=True, statut=(403,))
    b.serveur.changer("magasin", b.magasin, compta_date_verrouillage=None)
    assert b.envoyer("admin", lignes)["rejected"] == []


# ------------------------------------------------------------------ chaque boutique chez elle
def test_une_fiche_ne_change_pas_de_boutique(b):
    ici = b.recu["produits"][str(b.riz)]
    champs = {**ici["_extra"]["dict"], "magasin_id": {"oid": str(b.autre)}, "_id": {"oid": str(b.ailleurs)}}
    ligne = {**ici, "updated_at": datetime.utcnow().isoformat(), "nom": "Riz long", "_extra": {"dict": champs}}
    for identifiant in (str(b.riz), str(ObjectId())):
        for sans in (ligne["_meta"], {**ligne["_meta"], "fields": [c for c in ligne["_meta"]["fields"] if c != "magasin_id"]}):
            b.envoyer("admin", [{"table": "produits", "row": {**ligne, "_id": identifiant, "_meta": sans}}])
            fiche = b.serveur.fiche("produits", identifiant)
            assert fiche is None or (str(fiche["magasin_id"]), str(fiche["_id"])) == (str(b.magasin), identifiant)
    chez_lui = b.serveur.appeler("GET", "/produits", b.comptes["voisin"])
    assert [p["nom"] for p in chez_lui] == ["Sel"]


def test_une_fiche_ne_designe_pas_celle_d_une_autre_boutique(b):
    with b.poste.app.app_context():
        db.tables.stocks_livreur.insert_one({"livreur_id": b.comptes["gerant"]["_id"], "produit_id": b.ailleurs, "quantite": 1,
                                             "created_at": T0, "updated_at": T0})
        db.tables.approvisionnements.insert_one({"livreur_id": b.comptes["gerant"]["_id"], "magasin_id": b.magasin,
                                                 "produits": [{"produit_id": b.ailleurs, "quantite": 1}], "created_at": T0, "updated_at": T0})
    assert _refus(b.envoyer("admin")) == {("stocks_livreur", "autre_magasin"), ("approvisionnements", "autre_magasin")}


# ------------------------------------------------------------------ ce que l'ordinateur reçoit
def _comptes_recus(b, qui, version=None, depuis=None):
    chemin = "/sync/pull?limit=2000" + (f"&v={version}" if version else "") + (f"&since={depuis}" if depuis else "")
    lignes = b.serveur.appeler("GET", chemin, b.comptes[qui])["rows"]
    noms = {str(c["_id"]): nom for nom, c in b.comptes.items()}
    return {noms[li["row"]["_id"]]: li["row"] for li in lignes if li["table"] == "users"}, lignes


def test_mots_de_passe_chiffres(b):
    for qui in ("admin", "manager", "gerant"):
        recus, lignes = _comptes_recus(b, qui, version=2)
        assert set(recus) == {"admin", "manager", "gerant", "gerant2", "caissier"}
        assert "empreinte-" not in str(lignes) and len({r["_version_mot_de_passe"] for r in recus.values()}) == 5
    # Versions déjà installées : la leur et celles des comptes gérés, sans effacer les autres.
    attendus = {"admin": {"admin", "manager", "gerant", "gerant2", "caissier"}, "manager": {"manager", "gerant", "gerant2", "caissier"},
                "gerant": {"gerant"}}
    for qui, noms in attendus.items():
        recus, _ = _comptes_recus(b, qui)
        assert {nom for nom, r in recus.items() if r.get("password")} == noms
        assert all("password" not in r for nom, r in recus.items() if nom not in noms)
        assert set(_comptes_recus(b, qui, depuis="2030-01-01")[0]) == {qui}


def test_version_du_mot_de_passe(b):
    """Même version à la connexion et dans les comptes reçus ; elle change avec le mot de passe."""
    recus, _ = _comptes_recus(b, "admin", version=2)
    for qui in ("admin", "caissier"):  # le caissier ne synchronise pas, mais son mot de passe s'enregistre
        mien = b.serveur.appeler("GET", "/sync/compte", b.comptes[qui])
        assert mien == {"_id": str(b.comptes[qui]["_id"]), "version_mot_de_passe": recus[qui]["_version_mot_de_passe"]}
    b.serveur.changer("users", b.comptes["caissier"]["_id"], password="empreinte-nouvelle")
    assert b.serveur.appeler("GET", "/sync/compte", b.comptes["caissier"])["version_mot_de_passe"] != recus["caissier"]["_version_mot_de_passe"]
    assert b.serveur.app.test_client().get("/sync/compte").status_code == 401


def test_un_gerant_ne_recoit_pas_les_finances(b):
    with b.serveur.app.app_context():
        db.tables.charges.insert_one({"nom": "Loyer", "montant": 1.0, "magasin_id": b.magasin, "created_at": T0, "updated_at": T0})
    assert b.serveur.appeler("GET", "/sync/pull", b.comptes["gerant"])["restreint"] is True
    assert b.serveur.appeler("GET", "/sync/pull", b.comptes["manager"])["restreint"] is False
    assert "charges" in {li["table"] for li in _comptes_recus(b, "manager", 2)[1]}
    assert "charges" not in {li["table"] for li in _comptes_recus(b, "gerant", 2)[1]}


# ------------------------------------------------------------------ les deux côtés ont travaillé pendant la coupure
def test_prix_change_en_ligne_garde_apres_une_vente_hors_ligne(b):
    b.serveur.changer("produits", b.riz, prix=130.0)
    b.vendre(b.poste, "admin", 3)
    assert b.envoyer("admin")["rejected"] == []
    article = b.serveur.fiche("produits", b.riz)
    assert (article["prix"], article["quantite"]) == (130, 37)


def test_lots_apres_des_ventes_des_deux_cotes(b):
    b.vendre(b.poste, "admin", 10)
    b.vendre(b.serveur, "admin", 20)
    assert b.envoyer("admin")["rejected"] == []
    article = b.serveur.fiche("produits", b.riz)
    assert article["quantite"] == 10 and article["lots"][0]["quantite_restante"] == 30


def test_lot_epuise_des_deux_cotes():
    from services.valorisation_service import fusionner_lots
    def lots(*restes):
        return [{"id": str(i), "date": T0 + timedelta(days=i), "quantite_initiale": 10.0, "quantite_restante": r, "prix_unitaire": 1.0}
                for i, r in enumerate(restes)]
    # 10 + 10 en stock ; 8 vendus de chaque côté, au plus ancien d'abord.
    assert [x["quantite_restante"] for x in fusionner_lots(lots(2.0, 10.0), lots(2.0, 10.0), lots(10.0, 10.0), "FIFO")] == [0.0, 4.0]
    recu = lots(10.0, 10.0) + [{**lots(5.0)[0], "id": "neuf"}]
    assert [x["quantite_restante"] for x in fusionner_lots(lots(4.0, 10.0), recu, lots(10.0, 10.0), "CMUP")] == [4.0, 10.0, 5.0]


def test_vente_reglee_moitie_ici_moitie_en_ligne(b):
    vente = b.vendre(b.poste, "admin", 10, paye=0)
    b.envoyer("admin")
    b.recu = {nom: b.poste.lignes(nom) for nom in SYNC_TABLES}
    for cote in (b.poste, b.serveur):
        cote.appeler("POST", f"/livraisons/ajouter-paiement/{vente}", b.comptes["admin"], json={"montant": 500, "methode": "cash"})
    assert b.envoyer("admin")["rejected"] == []
    fiche = b.serveur.fiche("livraisons", vente)
    assert (fiche["montant_paye"], fiche["statut_paiement"], fiche["statut_livraison"], len(fiche["paiements"])) == (1000, "payé", "livrée", 2)


def test_ancienne_version_garde_les_ventes_du_gerant(b):
    """Version 1.1.0 : son prix périmé ne remplace pas celui du serveur, sa vente passe."""
    b.serveur.changer("produits", b.riz, prix=130.0)
    b.vendre(b.poste, "gerant", 2)
    b.envoyer("gerant", ancienne=True)
    assert b.serveur.fiche("produits", b.riz)["prix"] == 130
    assert sorted(s["quantite"] for s in b.serveur.lignes("stocks_livreur").values()) == [8, 10]
    assert len(b.serveur.lignes("livraisons")) == 1


def test_formes_enregistrees_intactes(b):
    """La remise en forme d'une ligne reçue ne change rien à une ligne normale."""
    from routes.sync_routes import _ligne_sql
    b.vendre(b.poste, "admin", 2)
    for nom in SYNC_TABLES:
        with b.poste.app.app_context(), db.connection() as connexion:
            for ligne in connexion.execute(tables[nom].select()).mappings():
                assert from_row(tables[nom], _ligne_sql(tables[nom], ligne_json(tables[nom], ligne))) == from_row(tables[nom], ligne)
