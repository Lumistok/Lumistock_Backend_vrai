# Lumistok · API

API REST de [Lumistok](https://lumistok.com) : stock, ventes, caisse, clients, comptabilité, abonnements et synchronisation de l'application pour ordinateur.

**Python 3.10+ · Flask · SQLAlchemy · MySQL / MariaDB** (SQLite dans l'application pour ordinateur)

## Démarrer

```bash
python3 -m venv env && source env/bin/activate
pip install -r requirements.txt
cp .env.example .env                  # base de données et clés secrètes
python -m scripts.migrate_database    # crée ou met à jour le schéma
python run.py                         # http://localhost:3006
```

Avec Docker : `make build`.

## Tests

```bash
python -m pytest --no-cov
```

## Structure

| Chemin | Contenu |
|---|---|
| `routes` | Points d'entrée de l'API |
| `services` | Règles métier |
| `models`, `database` | Accès aux données, schéma et synchronisation |
| `schemas` | Validation des données reçues |
| `desktop_entry.py` | Serveur local de l'application pour ordinateur |

## Dépôts liés

- [Application](https://github.com/Lumistok/Lumistock_frontend_vrai) (web, Windows et Linux)
- Site public : [lumistok.com](https://lumistok.com)
