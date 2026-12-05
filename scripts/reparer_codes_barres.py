"""Remet en chiffres les codes-barres enregistrés déformés par un clavier AZERTY.

Un lecteur réglé en QWERTY sur un PC AZERTY tapait « èààà614155 » au lieu de
« 7000614155 ». Ces codes ne sont plus reconnus quand l'article est scanné
proprement. Ce script les corrige (articles et cartons).

    python -m scripts.reparer_codes_barres            # affiche seulement ce qui changerait
    python -m scripts.reparer_codes_barres --appliquer  # corrige, avec une sauvegarde JSON des anciens codes

Un code dont la version corrigée est déjà prise par un autre article du magasin
n'est pas modifié (il est signalé).
"""
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main(appliquer):
    from app import create_app
    from extensions import db
    from models.produit_model import normaliser_code_barre

    app = create_app()
    with app.app_context():
        changements, conflits = [], []
        par_magasin = {}
        for p in db.tables.produits.find({}):
            mag = str(p.get("magasin_id"))
            codes = par_magasin.setdefault(mag, {})
            for cle, code in [("produit", p.get("code_barre"))] + [
                    (f"cond:{c.get('_id')}", c.get("code_barre")) for c in p.get("conditionnements") or [] if isinstance(c, dict)]:
                if code:
                    codes.setdefault(str(code).strip(), []).append((str(p["_id"]), cle))
        for p in db.tables.produits.find({}):
            mag = str(p.get("magasin_id"))
            elements = [("produit", None, p.get("code_barre"))] + [
                ("cond", c, c.get("code_barre")) for c in p.get("conditionnements") or [] if isinstance(c, dict)]
            for genre, cond, code in elements:
                propre = normaliser_code_barre(code)
                if not code or propre == str(code).strip():
                    continue
                pris = [x for x in par_magasin[mag].get(propre, []) if x[0] != str(p["_id"])]
                ligne = {"produit_id": str(p["_id"]), "nom": p.get("nom"), "element": genre if not cond else f"carton {cond.get('nom')}",
                         "ancien": code, "nouveau": propre}
                (conflits if pris else changements).append(ligne)
        for c in changements:
            print(f"  {c['nom']} ({c['element']}) : {c['ancien']!r} -> {c['nouveau']!r}")
        for c in conflits:
            print(f"  CONFLIT, non modifié : {c['nom']} ({c['element']}) {c['ancien']!r} -> {c['nouveau']!r} déjà utilisé")
        print(f"{len(changements)} code(s) à corriger, {len(conflits)} conflit(s).")
        if not appliquer or not changements:
            return
        dossier = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
        os.makedirs(dossier, exist_ok=True)
        sauvegarde = os.path.join(dossier, f"codes_barres_avant_reparation_{datetime.now():%Y%m%d_%H%M%S}.json")
        with open(sauvegarde, "w", encoding="utf-8") as f:
            json.dump(changements, f, ensure_ascii=False, indent=2)
        from bson import ObjectId
        for c in changements:
            p = db.tables.produits.find_one({"_id": ObjectId(c["produit_id"])})
            if c["element"] == "produit":
                db.tables.produits.update_one({"_id": p["_id"]}, {"$set": {"code_barre": c["nouveau"]}})
            else:
                conds = p.get("conditionnements") or []
                for cond in conds:
                    if isinstance(cond, dict) and cond.get("code_barre") == c["ancien"]:
                        cond["code_barre"] = c["nouveau"]
                db.tables.produits.update_one({"_id": p["_id"]}, {"$set": {"conditionnements": conds}})
        print(f"Corrigé. Anciens codes sauvegardés dans {sauvegarde}")


if __name__ == "__main__":
    main("--appliquer" in sys.argv)
