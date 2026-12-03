"""Socle commun de l'assistant IA : appel au fournisseur et données du magasin.

Deux responsabilités :

1. ``appeler_ia`` : un seul point d'appel au modèle (Groq), avec délai maximal,
   modèle configurable (GROQ_MODEL) et erreurs claires :
   - ``IANonConfiguree`` : pas de clé GROQ_API_KEY → l'IA est indisponible ;
   - ``IAErreur`` : le fournisseur n'a pas répondu ou a refusé la demande.
   Le détail technique est écrit dans le journal du serveur, jamais renvoyé
   à l'utilisateur.

2. ``faits_magasin`` / ``faits_gerant`` : les chiffres envoyés à l'IA. Ils
   viennent des mêmes calculs que le tableau de bord (même chiffre d'affaires,
   même marge, mêmes ruptures), sont limités en taille (quelques dizaines de
   lignes au lieu du catalogue entier) et mis en cache quelques minutes.
"""

import logging
import re
import os
import time as horloge
from datetime import datetime, timedelta

from bson import ObjectId

from extensions import db
from services.rapport_service import heure_locale
from utils.heure import maintenant as heure_magasin
from utils.pays import devise_magasin

journal = logging.getLogger(__name__)

# Modèles essayés dans l'ordre (le premier est celui de GROQ_MODEL s'il est défini).
# Groq retire régulièrement des modèles (llama-3.3-70b-versatile n'existe plus) :
# si un modèle est introuvable, le suivant est utilisé et mémorisé.
MODELE_PAR_DEFAUT = "openai/gpt-oss-120b"
MODELES_SECOURS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b")
_modele_actif = None
DELAI_REPONSE = 45  # secondes
DUREE_CACHE_FAITS = 5 * 60  # secondes
_cache_faits = {}


class IANonConfiguree(Exception):
    """La clé GROQ_API_KEY n'est pas définie."""

    message = ("L'assistant IA n'est pas configuré sur ce serveur. "
               "L'administrateur technique doit ajouter la clé GROQ_API_KEY dans le fichier backend/.env, puis redémarrer le serveur.")


class IAErreur(Exception):
    """Le fournisseur d'IA n'a pas pu répondre."""

    message = "L'assistant IA n'a pas pu répondre pour le moment. Réessayez dans quelques instants."


def _cle():
    cle = (os.getenv("GROQ_API_KEY") or "").strip()
    return None if not cle or cle == "your_groq_api_key_here" else cle


def modele():
    return _modele_actif or os.getenv("GROQ_MODEL") or MODELE_PAR_DEFAUT


def _modeles_a_essayer():
    vus, ordre = set(), []
    for m in (modele(), *MODELES_SECOURS):
        if m and m not in vus:
            vus.add(m)
            ordre.append(m)
    return ordre


def _options(nom_modele, max_tokens):
    """Les modèles « gpt-oss » raisonnent avant de répondre : effort réduit (plus rapide)
    et marge de jetons pour ce raisonnement, sinon la réponse serait coupée."""
    if nom_modele.startswith("openai/gpt-oss"):
        return {"reasoning_effort": "low", "max_tokens": max_tokens + 600}
    return {"max_tokens": max_tokens}


def ia_configuree():
    return _cle() is not None


def client_ia():
    """Client Groq prêt à l'emploi, ou None si la clé est absente."""
    cle = _cle()
    if not cle:
        return None
    from groq import Groq
    return Groq(api_key=cle, timeout=DELAI_REPONSE, max_retries=1)


_RAISONNEMENT = re.compile(r"<think>.*?(</think>|$)", re.S | re.I)


def _texte_reponse(reponse):
    """Texte de la réponse, sans le raisonnement que certains modèles (qwen3)
    écrivent entre balises <think> dans le contenu."""
    return _RAISONNEMENT.sub("", reponse.choices[0].message.content or "").strip()


def appeler_ia(messages, temperature=0.4, max_tokens=1200):
    """Envoie la conversation au modèle et renvoie le texte de la réponse.

    Une réponse coupée par la limite de jetons (fin « length ») est redemandée
    une fois avec deux fois plus de place : avant, la fin de l'analyse
    (sections entières) disparaissait sans avertissement.
    """
    global _modele_actif
    client = client_ia()
    if client is None:
        raise IANonConfiguree()
    derniere_erreur = None
    for nom_modele in _modeles_a_essayer():
        texte, limite = "", max_tokens
        try:
            for essai in range(2):
                reponse = client.chat.completions.create(
                    model=nom_modele, messages=messages, temperature=temperature, **_options(nom_modele, limite),
                )
                fin = getattr(reponse.choices[0], "finish_reason", None)
                texte = _texte_reponse(reponse) or texte
                if fin != "length":
                    break
                journal.warning("Réponse coupée du modèle « %s » (%s jetons), nouvel essai plus long.", nom_modele, limite)
                limite *= 2
        except Exception as exc:  # erreurs réseau, quota, clé refusée, demande trop longue…
            derniere_erreur = exc
            if getattr(exc, "status_code", None) == 404 or "model_not_found" in str(exc):
                journal.warning("Modèle IA « %s » indisponible, essai du suivant.", nom_modele)
                continue
            journal.exception("Appel à l'IA impossible : %s", exc)
            raise IAErreur() from exc
        if not texte:
            journal.error("Réponse vide du modèle « %s ».", nom_modele)
            raise IAErreur()
        if nom_modele != _modele_actif:
            _modele_actif = nom_modele
            journal.info("Modèle IA utilisé : %s", nom_modele)
        return texte
    journal.error("Aucun modèle IA disponible : %s", derniere_erreur)
    raise IAErreur() from derniere_erreur


# --------------------------------------------------------------------------- données du magasin
def _num(valeur):
    try:
        return float(valeur or 0)
    except (TypeError, ValueError):
        return 0.0


def _cache(cle, calcul):
    maintenant = horloge.monotonic()
    entree = _cache_faits.get(cle)
    if entree and maintenant - entree[0] < DUREE_CACHE_FAITS:
        return entree[1]
    valeur = calcul()
    _cache_faits[cle] = (maintenant, valeur)
    return valeur


def vider_cache():
    _cache_faits.clear()


def _classement_clients(ventes, limite=8):
    """Clients classés par chiffre d'affaires HT (ventes annulées et « Client divers » exclus).

    Renvoie deux listes : sur les 30 derniers jours et depuis la première vente.
    """
    from models.client_model import est_nom_client_par_defaut

    ventes = [v for v in ventes if v.get("deleted_at") is None and v.get("client_id")]
    ids = {v["client_id"] for v in ventes}
    noms = {str(c["_id"]): c.get("nom") or "Client" for c in db.tables.clients.find({"_id": {"$in": list(ids)}})
            if not est_nom_client_par_defaut(c.get("nom"))} if ids else {}
    depuis = datetime.utcnow() - timedelta(days=30)

    def classer(selection):
        cumul = {}
        for v in selection:
            cid = str(v["client_id"])
            if cid not in noms:
                continue
            ht = _num(v.get("montant_produits")) if v.get("montant_produits") is not None else _num(v.get("montant_total"))
            c = cumul.setdefault(cid, {"nom": noms[cid], "ca": 0.0, "ventes": 0, "reste": 0.0})
            c["ca"] += ht
            c["ventes"] += 1
            c["reste"] += max(_num(v.get("montant_total")) - _num(v.get("montant_paye")), 0)
        return [{**c, "ca": round(c["ca"], 2), "reste": round(c["reste"], 2)}
                for c in sorted(cumul.values(), key=lambda x: x["ca"], reverse=True)[:limite]]

    recentes = [v for v in ventes if (v.get("created_at") or datetime.min) >= depuis]
    return classer(recentes), classer(ventes)


def faits_magasin(magasin_id, jours=30):
    """Chiffres clés d'un magasin pour l'admin ou le manager (30 derniers jours)."""
    return _cache(("magasin", str(magasin_id), jours), lambda: _calculer_faits_magasin(str(magasin_id), jours))


def _calculer_faits_magasin(magasin_id, jours):
    from services.stats_admin_service import get_vue_ensemble_magasin
    from services.tableau_bord_service import onglet_stock, onglet_ventes

    vue = get_vue_ensemble_magasin(magasin_id, jours)
    stock = onglet_stock(magasin_id, jours)
    ventes = onglet_ventes(magasin_id, jours)
    k = vue["kpis"]

    # Prix de vente du catalogue inférieur au prix d'achat (le prix de vente est le champ « prix »).
    catalogue_a_perte = []
    for p in db.tables.produits.find({"magasin_id": ObjectId(magasin_id), "deleted_at": {"$exists": False}}):
        prix, achat = _num(p.get("prix")), _num(p.get("prix_achat"))
        if prix > 0 and achat > 0 and prix < achat:
            catalogue_a_perte.append({"nom": p.get("nom") or "Article", "prix_vente": prix, "prix_achat": achat})
    catalogue_a_perte.sort(key=lambda x: x["prix_achat"] - x["prix_vente"], reverse=True)

    produits_vendus = ventes["produits"]
    clients_periode, clients_toujours = _classement_clients(
        list(db.tables.livraisons.find({"magasin_id": ObjectId(magasin_id)})))
    nb_clients = sum(1 for c in db.tables.clients.find({"magasin_id": ObjectId(magasin_id)}, {"nom": 1, "deleted_at": 1})
                     if c.get("deleted_at") is None)
    return {
        "magasin": vue["magasin"]["denomination"],
        "devise": vue["magasin"]["devise"],
        "periode": f"{jours} derniers jours (du {vue['periode']['debut']} au {vue['periode']['fin']})",
        "ventes": {
            "chiffre_affaires_ht": k["chiffre_affaires"]["valeur"],
            "evolution_pct": k["chiffre_affaires"]["variation"],
            "nombre_ventes": k["ventes"]["valeur"],
            "panier_moyen": k["ventes"]["panier_moyen"],
            "encaisse": k["encaisse"]["valeur"],
            "marge_brute": k["marge"]["valeur"],
            "taux_marge_pct": k["marge"]["taux"],
            "resultat_net": k["resultat"]["valeur"],
            "charges": k["resultat"]["charges"],
            "retours": k["retours"]["montant"],
            "taux_retour_pct": ventes["kpis"]["taux_retour"],
            "meilleur_creneau": ventes["kpis"]["meilleur_creneau"],
        },
        "creances": {
            "total": k["creances"]["valeur"],
            "en_retard_plus_30j": k["creances"]["en_retard"],
            "principaux_debiteurs": [{"nom": d["nom"], "reste": d["reste"], "depuis_jours": d["jours"]} for d in vue["debiteurs"][:5]],
        },
        "clients": {
            "nombre": nb_clients,
            "meilleurs_periode": clients_periode,
            "meilleurs_depuis_toujours": clients_toujours,
        },
        "stock": {
            "valeur": stock["kpis"]["valeur_totale"],
            "produits": stock["kpis"]["produits"],
            "jours_de_stock": stock["kpis"]["jours_de_stock"],
            "ruptures_en_magasin": stock["kpis"]["ruptures"],
            "sous_seuil_alerte": stock["kpis"]["sous_seuil"],
            "produits_avec_seuil": stock["kpis"]["avec_seuil"],
            "produits_qui_dorment": stock["kpis"]["dormants"],
            "valeur_qui_dort": stock["kpis"]["valeur_dormante"],
            "vont_manquer": [{"nom": p["nom"], "jours_restants": p["jours"], "stock": p["stock"]} for p in stock["couverture"][:6]],
            "a_reapprovisionner": [{"nom": p["nom"], "quantite": p["quantite"]} for p in vue["stock"]["a_reapprovisionner"][:6]],
            "dorment": [{"nom": p["nom"], "valeur": p["valeur"], "jours_sans_vente": p["jours"]} for p in stock["dormants"][:5]],
            "categories_principales": [{"nom": c["nom"], "valeur": c["valeur"]} for c in stock["categories"][:5]],
        },
        "produits": {
            "meilleures_ventes": [{"nom": p["nom"], "quantite": p["quantite"], "ca": p["ca"], "taux_marge_pct": p["taux_marge"]}
                                  for p in produits_vendus[:6]],
            "vendus_sans_marge": [{"nom": p["nom"], "ca": p["ca"], "taux_marge_pct": p["taux_marge"]}
                                  for p in produits_vendus if p["taux_marge"] is not None and p["taux_marge"] <= 0][:6],
            "prix_catalogue_sous_achat": catalogue_a_perte[:6],
            "plus_retournes": [{"nom": p["nom"], "quantite": p["quantite"]} for p in ventes["retours_produits"][:4]],
        },
        "equipe": [{"nom": v["nom"], "role": v["role"], "ventes": v["ventes"], "ca": v["ca"]} for v in vue["vendeurs"][:6]],
    }


def faits_gerant(user_id, magasin_id):
    """Données d'un gérant : ses ventes, son stock en main, ses clients qui doivent de l'argent."""
    return _cache(("gerant", str(user_id)), lambda: _calculer_faits_gerant(str(user_id), str(magasin_id)))


def _calculer_faits_gerant(user_id, magasin_id):
    depuis = datetime.utcnow() - timedelta(days=30)
    oid = ObjectId(user_id)
    ventes = [v for v in db.tables.livraisons.find({"livreur_id": oid}) if v.get("deleted_at") is None]
    recentes = [v for v in ventes if v.get("created_at") and v["created_at"] >= depuis]
    prix = {str(p["_id"]): (p.get("nom") or "Article", _num(p.get("prix")))
            for p in db.tables.produits.find({"magasin_id": ObjectId(magasin_id)})}
    stock = []
    for s in db.tables.stocks_livreur.find({"livreur_id": oid}):
        q = _num(s.get("quantite"))
        if q > 0:
            nom, pu = prix.get(str(s.get("produit_id")), ("Article", 0))
            stock.append({"nom": nom, "quantite": q, "valeur_vente": q * pu})
    dettes = {}
    for v in ventes:
        reste = max(_num(v.get("montant_total")) - _num(v.get("montant_paye")), 0)
        if reste > 0.009 and v.get("client_id"):
            dettes[str(v["client_id"])] = dettes.get(str(v["client_id"]), 0) + reste
    clients = {str(c["_id"]): c.get("nom") or "Client"
               for c in db.tables.clients.find({"_id": {"$in": [ObjectId(c) for c in dettes]}})} if dettes else {}
    magasin = db.tables.magasin.find_one({"_id": ObjectId(magasin_id)}) or {}
    clients_periode, clients_toujours = _classement_clients(ventes)
    return {
        "magasin": magasin.get("denomination") or "",
        "devise": devise_magasin(magasin),
        "periode": "30 derniers jours",
        "mes_meilleurs_clients_periode": clients_periode,
        "mes_meilleurs_clients_depuis_toujours": clients_toujours,
        "mes_ventes": {
            "nombre": len(recentes),
            "chiffre_affaires_ht": round(sum(_num(v.get("montant_produits")) for v in recentes), 2),
            "encaisse": round(sum(_num(v.get("montant_paye")) for v in recentes), 2),
        },
        "mon_stock": sorted(stock, key=lambda x: x["valeur_vente"], reverse=True)[:10],
        "mes_clients_debiteurs": sorted(({"nom": clients.get(c, "Client"), "reste": round(r, 2)} for c, r in dettes.items()),
                                        key=lambda x: x["reste"], reverse=True)[:8],
    }


def faits_caissier(user):
    """Données d'un caissier : SES ventes et encaissements (aujourd'hui et 30 jours), sa caisse, ses crédits."""
    return _cache(("caissier", str(user["_id"])), lambda: _calculer_faits_caissier(user))


def _calculer_faits_caissier(user):
    from models.caisse_session_model import CaisseSessionModel
    from services import caisse_service

    magasin = db.tables.magasin.find_one({"_id": ObjectId(str(user["magasin_id"]))}) or {}
    jour = caisse_service.statistiques(user, "jour")
    mois = caisse_service.statistiques(user, "personnalisee",
                                       (heure_magasin() - timedelta(days=29)).isoformat(), heure_magasin().isoformat())
    session = CaisseSessionModel.session_ouverte(user["_id"])
    resume = caisse_service.resume_session(session) if session else None
    return {
        "magasin": magasin.get("denomination") or "",
        "devise": devise_magasin(magasin),
        "periode": "aujourd'hui et 30 derniers jours",
        "caissier": {
            "aujourdhui": {**jour["kpis"], "modes": jour["modes"]},
            "trente_jours": {**mois["kpis"], "modes": mois["modes"], "top_produits": mois["top_produits"][:6]},
            "caisse": {"ouverte": bool(session), "fond_initial": resume["fond_initial"] if resume else None,
                       "especes_attendues": resume["especes_attendues"] if resume else None},
            "credits": mois["credits"],
        },
    }


def faits_utilisateur(user):
    """Faits adaptés au rôle : magasin entier pour admin/manager, données personnelles sinon."""
    magasin_id = str(user["magasin_id"])
    if user.get("role") in ("admin", "manager"):
        return faits_magasin(magasin_id)
    if user.get("role") == "caissier":
        return faits_caissier(user)
    return faits_gerant(str(user["_id"]), magasin_id)


def _n(valeur, decimales=1):
    """Nombre à la française : 1 737 ; 7,5 ; 0 (pas de « .0 »)."""
    if valeur is None:
        return "—"
    v = round(float(valeur), decimales)
    texte = f"{v:,.{decimales}f}".replace(",", " ").replace(".", ",")
    return texte.rstrip("0").rstrip(",") if "," in texte else texte


def _montant(valeur, devise):
    if valeur is None:
        return "—"
    texte = f"{valeur:,.0f}".replace(",", " ") if float(valeur).is_integer() or devise in ("XAF", "XOF") else f"{valeur:,.2f}".replace(",", " ")
    return f"{texte} {'FCFA' if devise in ('XAF', 'XOF') else devise}"


def _ligne_client(m):
    def ligne(e):
        texte = f"{e['nom']} : {m(e['ca'])} sur {e['ventes']} vente(s)"
        return texte + (f", reste dû {m(e['reste'])}" if e.get("reste") else "")
    return ligne


def faits_en_texte(faits):
    """Version lisible et compacte des faits, à placer dans le message envoyé à l'IA."""
    d = faits.get("devise", "XAF")
    m = lambda v: _montant(v, d)  # noqa: E731
    lignes = [f"Magasin : {faits.get('magasin')} — période : {faits.get('periode')} — devise : {d}"]

    def liste(titre, elements, format_ligne):
        if elements:
            lignes.append(f"{titre} :")
            lignes.extend(f"  - {format_ligne(e)}" for e in elements)
        else:
            lignes.append(f"{titre} : aucun")

    if "ventes" in faits:
        v, c, s, p = faits["ventes"], faits["creances"], faits["stock"], faits["produits"]
        evo = f" ({'+' if v['evolution_pct'] > 0 else ''}{_n(v['evolution_pct'])} % vs période précédente)" if v["evolution_pct"] is not None else ""
        lignes += [
            f"Chiffre d'affaires HT : {m(v['chiffre_affaires_ht'])}{evo} sur {v['nombre_ventes']} vente(s), panier moyen {m(v['panier_moyen'])}",
            f"Encaissé : {m(v['encaisse'])}",
            f"Marge brute : {m(v['marge_brute'])} (taux {_n(v['taux_marge_pct'])} %)",
            f"Charges : {m(v['charges'])} — résultat net : {m(v['resultat_net'])}",
            f"Retours clients : {m(v['retours'])} ({_n(v['taux_retour_pct'])} % des ventes)",
            f"Créances clients : {m(c['total'])}, dont {m(c['en_retard_plus_30j'])} impayées depuis plus de 30 jours",
            f"Stock : {m(s['valeur'])} au prix d'achat pour {s['produits']} articles ; "
            f"{_n(s['jours_de_stock'], 0)} jours de ventes en stock",
            f"Ruptures en magasin : {s['ruptures_en_magasin']} ; sous seuil d'alerte : {s['sous_seuil_alerte']} "
            f"(seuil défini sur {s['produits_avec_seuil']} article(s)) ; stock qui dort (60 j sans vente) : "
            f"{s['produits_qui_dorment']} produit(s), {m(s['valeur_qui_dort'])}",
        ]
        if v.get("meilleur_creneau"):
            jours = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
            mc = v["meilleur_creneau"]
            lignes.append(f"Meilleur moment de vente : {jours[mc['jour']]} vers {mc['heure']} h")
        liste("Principaux clients débiteurs", c["principaux_debiteurs"],
              lambda e: f"{e['nom']} : {m(e['reste'])} (depuis {e['depuis_jours']} j)")
        cl = faits.get("clients") or {}
        if cl:
            lignes.append(f"Clients enregistrés : {cl['nombre']} (hors « Client divers », clients de passage)")
            liste("Meilleurs clients des 30 derniers jours (chiffre d'affaires HT, du plus grand au plus petit)",
                  cl["meilleurs_periode"], _ligne_client(m))
            liste("Meilleurs clients depuis l'ouverture (chiffre d'affaires HT, du plus grand au plus petit)",
                  cl["meilleurs_depuis_toujours"], _ligne_client(m))
        liste("Articles qui vont manquer (au rythme des ventes)", s["vont_manquer"],
              lambda e: f"{e['nom']} : environ {_n(e['jours_restants'])} jours de stock ({_n(e['stock'])} en stock)")
        liste("Articles en rupture ou sous seuil", s["a_reapprovisionner"], lambda e: f"{e['nom']} : {_n(e['quantite'])} en stock")
        liste("Articles qui dorment", s["dorment"], lambda e: f"{e['nom']} : {m(e['valeur'])} immobilisés, {e['jours_sans_vente']} j sans vente")
        liste("Catégories qui immobilisent le plus de stock", s["categories_principales"], lambda e: f"{e['nom']} : {m(e['valeur'])}")
        liste("Meilleures ventes", p["meilleures_ventes"],
              lambda e: f"{e['nom']} : {_n(e['quantite'])} unité(s), {m(e['ca'])}, marge {_n(e['taux_marge_pct'])} %")
        liste("Articles vendus sans marge (prix de vente ≤ coût d'achat)", p["vendus_sans_marge"],
              lambda e: f"{e['nom']} : {m(e['ca'])} vendus, marge {_n(e['taux_marge_pct'])} %")
        liste("Prix de vente du catalogue inférieurs au prix d'achat", p["prix_catalogue_sous_achat"],
              lambda e: f"{e['nom']} : vendu {m(e['prix_vente'])}, acheté {m(e['prix_achat'])}")
        liste("Articles les plus retournés", p["plus_retournes"], lambda e: f"{e['nom']} : {_n(e['quantite'])} unité(s)")
        liste("Ventes par membre de l'équipe", faits["equipe"], lambda e: f"{e['nom']} ({e['role']}) : {e['ventes']} vente(s), {m(e['ca'])}")
    elif "caissier" in faits:
        c = faits["caissier"]

        def bloc(titre, k):
            modes = ", ".join(f"{x['libelle']} {m(x['net'])}" for x in k["modes"]) or "aucun encaissement"
            lignes.append(f"{titre} : {k['ventes']} vente(s), chiffre d'affaires {m(k['chiffre_affaires'])}, "
                          f"{k['articles']} article(s), panier moyen {m(k['panier_moyen'])}, encaissé {m(k['encaisse'])} "
                          f"({modes}), {k['annulations']} annulation(s)")

        bloc("Mes ventes aujourd'hui", c["aujourdhui"])
        bloc("Mes ventes des 30 derniers jours", c["trente_jours"])
        caisse = c["caisse"]
        lignes.append("Ma caisse : " + (f"ouverte, fond de caisse {m(caisse['fond_initial'])}, espèces attendues "
                                        f"{m(caisse['especes_attendues'])}" if caisse["ouverte"] else "fermée"))
        liste("Mes articles les plus vendus (30 jours)", c["trente_jours"]["top_produits"],
              lambda e: f"{e['nom']} : {_n(e['quantite'])} unité(s), {m(e['chiffre_affaires'])}")
        lignes.append(f"Crédits en cours sur mes ventes : {m(c['credits']['total'])}")
        liste("Mes clients qui doivent encore de l'argent", c["credits"]["clients"], lambda e: f"{e['nom']} : {m(e['reste'])}")
    else:
        v = faits["mes_ventes"]
        lignes.append(f"Mes ventes : {v['nombre']} vente(s), {m(v['chiffre_affaires_ht'])} HT, {m(v['encaisse'])} encaissés")
        liste("Mon stock en main", faits["mon_stock"], lambda e: f"{e['nom']} : {_n(e['quantite'])} unité(s)")
        liste("Mes clients qui doivent de l'argent", faits["mes_clients_debiteurs"], lambda e: f"{e['nom']} : {m(e['reste'])}")
        liste("Mes meilleurs clients des 30 derniers jours (chiffre d'affaires HT)",
              faits.get("mes_meilleurs_clients_periode") or [], _ligne_client(m))
        liste("Mes meilleurs clients depuis le début (chiffre d'affaires HT)",
              faits.get("mes_meilleurs_clients_depuis_toujours") or [], _ligne_client(m))
    return "\n".join(lignes)


def date_locale_texte():
    maintenant = heure_locale(datetime.utcnow())
    jours = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
    return f"{jours[maintenant.weekday()]} {maintenant.strftime('%d/%m/%Y à %H:%M')}"


# --------------------------------------------------------------------------- détail par journée et stock complet
# Le résumé vocal parle de la VEILLE, et l'assistant répond aux questions avec
# le détail du stock : tout le stock du magasin (et celui des gérants) pour
# l'admin ou le manager, uniquement son propre stock pour un gérant.
ROLES_MAGASIN = ("admin", "manager")
LIMITE_ARTICLES = 120  # lignes d'inventaire par stock envoyées à l'IA au maximum


def _bornes_jour(decalage):
    """Début et fin (UTC, format enregistré) du jour local décalé : 0 = aujourd'hui, -1 = hier."""
    from utils.heure import vers_utc

    jour = (heure_magasin() + timedelta(days=decalage)).date()
    debut = datetime(jour.year, jour.month, jour.day)
    return jour, vers_utc(debut), vers_utc(debut + timedelta(days=1))


def _noms_utilisateurs(ids):
    ids = [ObjectId(str(i)) for i in ids if i]
    if not ids:
        return {}
    return {str(u["_id"]): " ".join(x for x in (u.get("first_name"), u.get("name")) if x).strip() or u.get("email") or "Utilisateur"
            for u in db.tables.users.find({"_id": {"$in": ids}})}


def _vendeur(v):
    return v.get("caissier_id") or v.get("livreur_id") or v.get("manager_id")


def _ventes_entre(user, debut, fin):
    """Ventes datées (comme la page Finance : date de livraison, sinon de création) entre deux instants UTC,
    pour tout le magasin (admin, manager) ou pour un gérant seulement."""
    filtre = {"date_livraison": {"$gte": debut - timedelta(days=1), "$lt": fin + timedelta(days=1)}}
    if user.get("role") in ROLES_MAGASIN:
        filtre["magasin_id"] = ObjectId(str(user["magasin_id"]))
    else:
        filtre["livreur_id"] = ObjectId(str(user["_id"]))
    return [v for v in db.tables.livraisons.find(filtre)
            if debut <= (v.get("date_livraison") or v.get("created_at") or datetime.min) < fin]


def _journee(user, decalage):
    """Ventes d'une journée : tout le magasin pour admin/manager, les siennes pour un gérant."""
    jour, debut, fin = _bornes_jour(decalage)
    toutes = _ventes_entre(user, debut, fin)
    ventes = [v for v in toutes if v.get("deleted_at") is None]

    articles, vendeurs, clients = {}, {}, {}
    for v in ventes:
        for ligne in v.get("produits") or []:
            nom = ligne.get("nom") or "Article"
            a = articles.setdefault(nom, {"nom": nom, "quantite": 0.0, "ca": 0.0})
            a["quantite"] += _num(ligne.get("quantite"))
            a["ca"] += _num(ligne.get("quantite")) * _num(ligne.get("prix"))
        cle = str(_vendeur(v) or "")
        e = vendeurs.setdefault(cle, {"ventes": 0, "ca": 0.0})
        e["ventes"] += 1
        e["ca"] += _num(v.get("montant_produits"))
        if v.get("client_id"):
            c = clients.setdefault(str(v["client_id"]), {"ca": 0.0, "reste": 0.0})
            c["ca"] += _num(v.get("montant_produits"))
            c["reste"] += max(_num(v.get("montant_total")) - _num(v.get("montant_paye")), 0)

    noms_vendeurs = _noms_utilisateurs(vendeurs)
    noms_clients = {str(c["_id"]): c.get("nom") or "Client"
                    for c in db.tables.clients.find({"_id": {"$in": [ObjectId(i) for i in clients]}})} if clients else {}
    return {
        "date": jour.strftime("%d/%m/%Y"),
        "nombre": len(ventes),
        "annulees": len(toutes) - len(ventes),
        "ca_ht": round(sum(_num(v.get("montant_produits")) for v in ventes), 2),
        "total_ttc": round(sum(_num(v.get("montant_total")) for v in ventes), 2),
        "encaisse": round(sum(_num(v.get("montant_paye")) for v in ventes), 2),
        "credit": round(sum(max(_num(v.get("montant_total")) - _num(v.get("montant_paye")), 0) for v in ventes), 2),
        "articles": sorted(articles.values(), key=lambda a: a["ca"], reverse=True),
        "vendeurs": sorted(({"nom": noms_vendeurs.get(k, "Vendeur"), **e} for k, e in vendeurs.items() if k),
                           key=lambda e: e["ca"], reverse=True),
        "clients": sorted(({"nom": noms_clients.get(k, "Client"), **c} for k, c in clients.items()),
                          key=lambda c: c["ca"], reverse=True)[:10],
    }


def journee_en_texte(user, decalage, titre, devise):
    j = _journee(user, decalage)
    m = lambda v: _montant(v, devise)  # noqa: E731
    portee = "tout le magasin" if user.get("role") in ROLES_MAGASIN else "mes ventes"
    lignes = [f"{titre} ({j['date']}, {portee}) : {j['nombre']} vente(s), chiffre d'affaires {m(j['ca_ht'])} HT "
              f"({m(j['total_ttc'])} TTC), encaissé {m(j['encaisse'])}, laissé à crédit {m(j['credit'])}, "
              f"{j['annulees']} vente(s) annulée(s)"]
    if j["articles"]:
        lignes.append("  Articles vendus :")
        lignes += [f"    - {a['nom']} : {_n(a['quantite'])} unité(s), {m(a['ca'])}" for a in j["articles"][:30]]
    if user.get("role") in ROLES_MAGASIN and j["vendeurs"]:
        lignes.append("  Ventes par vendeur :")
        lignes += [f"    - {e['nom']} : {e['ventes']} vente(s), {m(e['ca'])}" for e in j["vendeurs"]]
    if j["clients"]:
        lignes.append("  Clients servis :")
        lignes += [f"    - {c['nom']} : {m(c['ca'])}" + (f", reste dû {m(c['reste'])}" if c["reste"] > 0.009 else "")
                   for c in j["clients"]]
    return "\n".join(lignes)


def _sans_accents(texte):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", (texte or "").lower()) if unicodedata.category(c) != "Mn")


def _mots_question(question):
    """Mots significatifs d'une question (3 lettres ou plus), pour retrouver les articles cités."""
    vides = {"les", "des", "est", "une", "que", "qui", "quoi", "pour", "dans", "avec", "combien", "quel", "quelle",
             "quels", "quelles", "mon", "mes", "ton", "nos", "vos", "leur", "stock", "reste", "article", "articles",
             "produit", "produits", "vendu", "vendus", "hier", "aujourd", "hui", "magasin", "sont", "ont", "fait", "the"}
    return {m for m in re.findall(r"[a-z0-9]+", _sans_accents(question)) if len(m) >= 3 and m not in vides}


def _regrouper(lignes):
    """Fusionne les fiches de même nom et même prix (doublons de saisie) en additionnant les quantités."""
    groupes = {}
    for e in lignes:
        cle = (_sans_accents(e["nom"]).strip(), round(e["prix"], 2))
        g = groupes.setdefault(cle, {**e, "quantite": 0.0})
        g["quantite"] += e["quantite"]
    return list(groupes.values())


def _selection(lignes, question, limite):
    """Articles cités dans la question d'abord, puis les plus gros stocks (en valeur de vente)."""
    mots = _mots_question(question)
    cites = [e for e in lignes if mots and mots & set(re.findall(r"[a-z0-9]+", _sans_accents(e["nom"])))]
    reste = sorted((e for e in lignes if e not in cites), key=lambda e: e["quantite"] * e["prix"], reverse=True)
    return (cites + reste)[:limite], len(cites)


def stock_en_texte(user, devise, question=""):
    """Inventaire article par article : magasin + gérants pour admin/manager, son stock pour un gérant.

    Le magasin peut compter des centaines d'articles : on envoie ceux que cite
    la question et les plus gros stocks, pour rester sous la limite de taille
    acceptée par l'IA.
    """
    m = lambda v: _montant(v, devise)  # noqa: E731
    magasin_oid = ObjectId(str(user["magasin_id"]))
    produits = {str(p["_id"]): p for p in db.tables.produits.find({"magasin_id": magasin_oid})
                if p.get("deleted_at") is None}

    def ligne_stock(titre, entrees, avec_achat):
        total = sum(e["quantite"] * e["prix"] for e in entrees)
        choisis, nb_cites = _selection(entrees, question, LIMITE_ARTICLES)
        en_rupture = sum(1 for e in entrees if e["quantite"] <= 0)
        texte = [f"{titre} : {len(entrees)} article(s), {en_rupture} en rupture, valeur à la vente {m(total)}."]
        if len(choisis) < len(entrees):
            texte.append(f"  Liste partielle : {nb_cites} article(s) cité(s) dans la question puis les plus gros stocks "
                         f"({len(choisis)} sur {len(entrees)} ; le reste est dans l'écran Articles).")
        for e in choisis:
            achat = f", achat {m(e['achat'])}" if avec_achat else ""
            seuil = f", seuil {_n(e['seuil'])}" if e.get("seuil") else ""
            etat = " (RUPTURE)" if e["quantite"] <= 0 else ""
            texte.append(f"  - {e['nom']} : {_n(e['quantite'])}{etat}, vente {m(e['prix'])}{achat}{seuil}")
        return texte

    lignes = []
    if user.get("role") in ROLES_MAGASIN:
        articles = _regrouper([{"nom": p.get("nom") or "Article", "quantite": _num(p.get("quantite")), "prix": _num(p.get("prix")),
                                "achat": _num(p.get("prix_achat")), "seuil": p.get("seuil_alerte")} for p in produits.values()])
        lignes += ligne_stock("STOCK DU MAGASIN (quantité, prix de vente, prix d'achat, seuil d'alerte)", articles, True)
        gerants = [u for u in db.tables.users.find({"magasin_id": magasin_oid}) if u.get("role") in ("gerant", "livreur")]
        noms = _noms_utilisateurs([g["_id"] for g in gerants])
        for g in gerants:
            stock = _regrouper([{"nom": produits.get(str(s.get("produit_id")), {}).get("nom") or "Article",
                                 "quantite": _num(s.get("quantite")),
                                 "prix": _num(produits.get(str(s.get("produit_id")), {}).get("prix"))}
                                for s in db.tables.stocks_livreur.find({"livreur_id": g["_id"]}) if _num(s.get("quantite")) > 0])
            if stock:
                lignes += ligne_stock(f"STOCK DU GÉRANT {noms.get(str(g['_id']), 'Gérant')}", stock, False)
    else:
        stock = _regrouper([{"nom": produits.get(str(s.get("produit_id")), {}).get("nom") or "Article",
                             "quantite": _num(s.get("quantite")),
                             "prix": _num(produits.get(str(s.get("produit_id")), {}).get("prix"))}
                            for s in db.tables.stocks_livreur.find({"livreur_id": ObjectId(str(user["_id"]))})])
        lignes += ligne_stock("MON STOCK EN MAIN (quantité, prix de vente)", stock, False)
    return "\n".join(lignes)


def donnees_veille(user):
    """Données du compte rendu vocal : la journée d'hier et la situation actuelle (dettes, alertes de stock)."""
    faits = faits_utilisateur(user)
    devise = faits.get("devise", "XAF")
    m = lambda v: _montant(v, devise)  # noqa: E731
    lignes = [f"Magasin : {faits.get('magasin')} — devise : {devise}",
              journee_en_texte(user, -1, "VENTES D'HIER", devise),
              journee_en_texte(user, 0, "VENTES D'AUJOURD'HUI JUSQU'À MAINTENANT", devise),
              "SITUATION ACTUELLE :"]
    if user.get("role") in ROLES_MAGASIN:
        c, s = faits["creances"], faits["stock"]
        lignes.append(f"  Créances clients : {m(c['total'])}")
        lignes += [f"  - doit {m(d['reste'])} : {d['nom']}" for d in c["principaux_debiteurs"]]
        lignes += [f"  - en rupture ou sous seuil : {a['nom']} ({_n(a['quantite'])} en stock)" for a in s["a_reapprovisionner"]]
        lignes += [f"  - va manquer : {a['nom']} (environ {_n(a['jours_restants'])} jours de stock)" for a in s["vont_manquer"]]
    else:
        lignes += [f"  - doit {m(d['reste'])} : {d['nom']}" for d in faits["mes_clients_debiteurs"]]
        lignes += [f"  - stock bas : {a['nom']} ({_n(a['quantite'])} en main)" for a in faits["mon_stock"] if a["quantite"] <= 5]
    return "\n".join(lignes)


def donnees_completes(user, question=""):
    """Tout ce que l'assistant peut utiliser pour répondre à une question, selon le rôle."""
    faits = faits_utilisateur(user)
    devise = faits.get("devise", "XAF")
    blocs = [faits_en_texte(faits)]
    if user.get("role") != "caissier":
        blocs += [journee_en_texte(user, -1, "VENTES D'HIER", devise),
                  journee_en_texte(user, 0, "VENTES D'AUJOURD'HUI", devise),
                  stock_en_texte(user, devise, question)]
    if user.get("role") in ROLES_MAGASIN:
        blocs.append(resultats_en_texte(user, devise, question))
    elif user.get("role") != "caissier":
        blocs.append(ventes_periode_gerant(user, devise, question))
    return "\n\n".join(b for b in blocs if b)


# --------------------------------------------------------------------------- gain ou perte sur une période
# « Ai-je gagné ou perdu en octobre ? », « du 1er au 15 novembre ? », « le mois
# dernier ? » : la période citée est reconnue dans la question et son compte de
# résultat calculé comme la page Finance. L'admin et le manager reçoivent aussi
# le résultat mois par mois sur 12 mois. Le gérant ne voit pas les coûts
# d'achat : il reçoit ses ventes de la période, sans marge ni résultat.
MOIS = ["janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet", "aout", "septembre", "octobre", "novembre", "decembre"]
_MOIS_RE = "|".join(MOIS)
MOIS_AFFICHE = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"]


def _annee(texte, defaut):
    if not texte:
        return defaut
    a = int(texte)
    return a + 2000 if a < 100 else a


def _fin_mois(annee, mois):
    from calendar import monthrange
    from datetime import date
    return date(annee, mois, monthrange(annee, mois)[1])


def periode_de_question(question, aujourd_hui=None):
    """Période citée dans une question, en jours locaux : (premier jour, dernier jour, libellé), ou None."""
    from datetime import date

    auj = aujourd_hui or heure_magasin().date()
    q = " " + re.sub(r"\s+", " ", _sans_accents(question).replace("’", "'")) + " "
    q = re.sub(r"\b1er\b", "1", q)

    def mois_passe(m, annee_txt):
        """Un mois cité sans année est le dernier écoulé (« en décembre » en novembre = l'an dernier)."""
        a = _annee(annee_txt, auj.year)
        if not annee_txt and m > auj.month:
            a -= 1
        return a

    def jour_ok(a, m, j):
        try:
            return date(a, m, j)
        except ValueError:
            return None

    def resultat(debut, fin, libelle):
        if not debut or not fin:
            return None
        if debut > fin:
            debut, fin = fin, debut
        return debut, min(fin, auj), libelle

    # 1. Dates en chiffres : « du 01/10/2026 au 15/10/2026 », « entre le 1/10 et le 15/10 ».
    d = r"(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{2,4}))?"
    r = re.search(rf"(?:du|entre(?: le)?|de)\s+{d}\s+(?:au|et(?: le)?|a)\s+{d}", q)
    if r:
        a1, a2 = _annee(r[3], auj.year), _annee(r[6], _annee(r[3], auj.year))
        return resultat(jour_ok(a1, int(r[2]), int(r[1])), jour_ok(a2, int(r[5]), int(r[4])), f"du {r[1]}/{r[2]} au {r[4]}/{r[5]}")
    # 2. « du 1 octobre au 15 novembre 2026 », « du 1 au 15 novembre ».
    r = re.search(rf"(?:du|entre(?: le)?)\s+(\d{{1,2}})(?:\s+({_MOIS_RE}))?(?:\s+(\d{{4}}))?\s+(?:au|et(?: le)?)\s+(\d{{1,2}})\s+({_MOIS_RE})(?:\s+(\d{{4}}))?", q)
    if r:
        m2 = MOIS.index(r[5]) + 1
        a2 = mois_passe(m2, r[6])
        m1 = MOIS.index(r[2]) + 1 if r[2] else m2
        a1 = _annee(r[3], a2 - (1 if m1 > m2 else 0))
        return resultat(jour_ok(a1, m1, int(r[1])), jour_ok(a2, m2, int(r[4])), f"du {r[1]} {MOIS_AFFICHE[m1 - 1]} au {r[4]} {MOIS_AFFICHE[m2 - 1]} {a2}")
    # 3. Plage de mois : « de janvier à mars », « entre septembre et novembre 2026 ».
    r = re.search(rf"(?:de|d'|entre)\s*({_MOIS_RE})(?:\s+(\d{{4}}))?\s+(?:a|au|jusqu'a|et)\s+({_MOIS_RE})(?:\s+(\d{{4}}))?", q)
    if r:
        m1, m2 = MOIS.index(r[1]) + 1, MOIS.index(r[3]) + 1
        a2 = mois_passe(m2, r[4])
        a1 = _annee(r[2], a2 - (1 if m1 > m2 else 0))
        return resultat(date(a1, m1, 1), _fin_mois(a2, m2), f"de {MOIS_AFFICHE[m1 - 1]} {a1} à {MOIS_AFFICHE[m2 - 1]} {a2}")
    # 4. « les 90 derniers jours », « les 3 derniers mois », « ces 2 dernières semaines ».
    r = re.search(r"(\d{1,3})\s+(?:derniers?|dernieres?)\s+(jours?|semaines?|mois|ans?|annees?)", q) or \
        re.search(r"(?:depuis|sur|ces|les)\s+(\d{1,3})\s+(jours?|semaines?|mois|ans?|annees?)", q)
    if r:
        n, unite = int(r[1]), r[2]
        jours = n * (7 if unite.startswith("semaine") else 30 if unite == "mois" else 365 if unite[0] == "a" else 1)
        return resultat(auj - timedelta(days=jours - 1), auj, f"{n} derniers {unite}")
    # 5. Une date précise : « le 12/11 », « le 12 novembre 2026 ».
    r = re.search(r"\ble\s+(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{2,4}))?", q)
    if r:
        jour = jour_ok(_annee(r[3], auj.year), int(r[2]), int(r[1]))
        return resultat(jour, jour, f"le {r[1]}/{r[2]}")
    r = re.search(rf"\b(?:le\s+)?(\d{{1,2}})\s+({_MOIS_RE})(?:\s+(\d{{4}}))?", q)
    if r:
        m = MOIS.index(r[2]) + 1
        jour = jour_ok(mois_passe(m, r[3]), m, int(r[1]))
        return resultat(jour, jour, f"le {r[1]} {MOIS_AFFICHE[m - 1]}")
    # 6. Expressions courantes.
    lundi = auj - timedelta(days=auj.weekday())
    premier = auj.replace(day=1)
    mois_dernier_fin = premier - timedelta(days=1)
    expressions = [
        (r"avant[- ]hier", (auj - timedelta(days=2), auj - timedelta(days=2), "avant-hier")),
        (r"\bhier\b", (auj - timedelta(days=1), auj - timedelta(days=1), "hier")),
        (r"aujourd'?hui|\bce jour\b", (auj, auj, "aujourd'hui")),
        (r"semaine (?:derniere|passee|precedente)", (lundi - timedelta(days=7), lundi - timedelta(days=1), "la semaine dernière")),
        (r"cette semaine", (lundi, auj, "cette semaine")),
        (r"mois (?:dernier|passe|precedent)", (mois_dernier_fin.replace(day=1), mois_dernier_fin, "le mois dernier")),
        (r"\bce mois\b|mois en cours|mois-ci", (premier, auj, "ce mois-ci")),
        (r"(?:annee|an) (?:derniere|dernier|passee|passe|precedente)",
         (date(auj.year - 1, 1, 1), date(auj.year - 1, 12, 31), f"l'année {auj.year - 1}")),
        (r"cette annee|annee en cours|depuis (?:le )?(?:debut|1) (?:de l'annee|janvier)",
         (date(auj.year, 1, 1), auj, f"depuis le 1er janvier {auj.year}")),
        (r"depuis (?:le debut|l'ouverture|toujours|la creation)|\bau total\b|depuis que",
         (date(2000, 1, 1), auj, "depuis l'ouverture")),
    ]
    for motif, periode in expressions:
        if re.search(motif, q):
            return resultat(*periode)
    # 7. Un mois : « en octobre », « octobre 2025 ».
    r = re.search(rf"\b({_MOIS_RE})(?:\s+(\d{{4}}))?", q)
    if r:
        m = MOIS.index(r[1]) + 1
        a = mois_passe(m, r[2])
        return resultat(date(a, m, 1), _fin_mois(a, m), f"{MOIS_AFFICHE[m - 1]} {a}")
    # 8. Une année : « en 2025 ».
    r = re.search(r"\b(20\d{2})\b", q)
    if r:
        a = int(r[1])
        return resultat(date(a, 1, 1), date(a, 12, 31), f"l'année {a}")
    return None


def _ligne_resultat(libelle, r, m):
    charges = r["pertes"] + r["externes"] + r["impots"] + r["personnel"] + r["dotations"] + r["financieres"]
    verdict = "GAIN" if r["net"] > 0.5 else "PERTE" if r["net"] < -0.5 else "ÉQUILIBRE"
    taux = f" ({_n(r['marge'] / r['ca'] * 100)} %)" if r["ca"] else ""
    return (f"{libelle} : {r['ventes']} vente(s), ventes nettes {m(r['ca'])} HT, coût d'achat des articles vendus {m(r['cout'])}, "
            f"marge brute {m(r['marge'])}{taux}, charges {m(charges)}, impôt {m(r['impot'])} → résultat net {m(r['net'])} = {verdict}")


def _detail_charges(r, m):
    morceaux = [(r["externes"], "charges externes"), (r["personnel"], "personnel"), (r["impots"], "impôts et taxes"),
                (r["pertes"], "pertes de stock"), (r["dotations"], "amortissements"), (r["financieres"], "frais financiers")]
    detail = ", ".join(f"{nom} {m(v)}" for v, nom in morceaux if abs(v) > 0.5)
    return f"  Détail des charges : {detail or 'aucune charge enregistrée'}"


def resultats_en_texte(user, devise, question=""):
    """Compte de résultat (comme la page Finance) : période citée, puis mois par mois sur 12 mois."""
    from datetime import date, time as heure
    from services import compta_service

    magasin_id = str(user["magasin_id"])
    m = lambda v: _montant(v, devise)  # noqa: E731
    maintenant = heure_magasin()
    auj = maintenant.date()
    debut_12 = date(auj.year - (1 if auj.month < 12 else 0), (auj.month % 12) + 1, 1)
    lignes = ["RÉSULTAT (GAIN OU PERTE) — même calcul que la page Finance : ventes nettes − coût d'achat des articles vendus "
              "= marge brute ; marge − charges − impôt = résultat net (positif = gain, négatif = perte)."]

    periode = periode_de_question(question, auj) if question else None
    if periode:
        debut, fin, libelle = periode
        if debut < date(2000, 1, 2):
            premiere = min((v.get("created_at") for v in db.tables.livraisons.find({"magasin_id": ObjectId(magasin_id)})
                            if v.get("created_at")), default=None)
            debut = heure_locale(premiere).date() if premiere else auj
        d, f = datetime.combine(debut, heure.min), min(datetime.combine(fin, heure.max), maintenant)
        r = compta_service._resultat(compta_service._Contexte(magasin_id, d, f), d, f)
        lignes.append(_ligne_resultat(f"PÉRIODE DEMANDÉE — {libelle} (du {debut:%d/%m/%Y} au {fin:%d/%m/%Y})", r, m))
        lignes.append(_detail_charges(r, m))

    def calcul_mois():
        d0 = datetime.combine(debut_12, heure.min)
        ctx = compta_service._Contexte(magasin_id, d0, maintenant)
        sortie, courant = [], debut_12
        while courant <= auj:
            fin_m = _fin_mois(courant.year, courant.month)
            d, f = datetime.combine(courant, heure.min), min(datetime.combine(fin_m, heure.max), maintenant)
            sortie.append((f"{MOIS_AFFICHE[courant.month - 1]} {courant.year}" + (" (en cours)" if fin_m >= auj else ""),
                           compta_service._resultat(ctx, d, f)))
            courant = fin_m + timedelta(days=1)
        return sortie

    mois = _cache(("resultats", magasin_id, auj), calcul_mois)
    actifs = [(libelle, r) for libelle, r in mois if r["ventes"] or abs(r["net"]) > 0.5]
    vides = [libelle for libelle, r in mois if (libelle, r) not in actifs]
    lignes.append("Résultat mois par mois (12 derniers mois) :")
    lignes += [f"  - {_ligne_resultat(libelle, r, m)}" for libelle, r in actifs]
    if vides:
        lignes.append(f"  - Aucune vente ni charge : {', '.join(vides)}")
    return "\n".join(lignes)


def ventes_periode_gerant(user, devise, question=""):
    """Ventes d'un gérant sur la période citée (sans coûts d'achat : ni marge ni résultat pour ce rôle)."""
    from datetime import time as heure
    from utils.heure import vers_utc

    periode = periode_de_question(question) if question else None
    if not periode:
        return ""
    debut, fin, libelle = periode
    m = lambda v: _montant(v, devise)  # noqa: E731
    ventes = [v for v in _ventes_entre(user, vers_utc(datetime.combine(debut, heure.min)),
                                       vers_utc(datetime.combine(fin + timedelta(days=1), heure.min)))
              if v.get("deleted_at") is None]
    articles = {}
    for v in ventes:
        for l in v.get("produits") or []:
            a = articles.setdefault(l.get("nom") or "Article", [0.0, 0.0])
            a[0] += _num(l.get("quantite"))
            a[1] += _num(l.get("quantite")) * _num(l.get("prix"))
    lignes = [f"MES VENTES — PÉRIODE DEMANDÉE ({libelle}, du {debut:%d/%m/%Y} au {fin:%d/%m/%Y}) : {len(ventes)} vente(s), "
              f"chiffre d'affaires {m(sum(_num(v.get('montant_produits')) for v in ventes))} HT, "
              f"encaissé {m(sum(_num(v.get('montant_paye')) for v in ventes))}, "
              f"laissé à crédit {m(sum(max(_num(v.get('montant_total')) - _num(v.get('montant_paye')), 0) for v in ventes))}.",
              "  Le gain ou la perte (marge, résultat) se calcule avec les coûts d'achat, réservés à l'administrateur : "
              "pour ce rôle, réponds avec le chiffre d'affaires et l'encaissé, et dis que le résultat est visible par l'administrateur."]
    lignes += [f"  - {nom} : {_n(q)} unité(s), {m(ca)}" for nom, (q, ca) in sorted(articles.items(), key=lambda x: -x[1][1])[:20]]
    return "\n".join(lignes)
