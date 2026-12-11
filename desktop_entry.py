"""Backend local de Lumistok Desktop (point d'entrée PyInstaller).

L'application de bureau lance ce programme (binaire ``lumistok-backend``) avec :
- LUMISTOK_LOCAL=1
- DATABASE_URL=sqlite:///<dossier de données>/lumistok.db
- LUMISTOK_DATA_DIR=<dossier de données>
- LUMISTOK_PORT=47307
- les clés de local.env (JWT_SECRET_KEY, SECRET_KEY) ;
- LUMISTOK_PARENT_PID : le programme s'arrête quand ce processus disparaît.

Il sert l'API sur 127.0.0.1 seulement, avec waitress. Prêt quand
GET /sync/health répond 200.

Construction (voir lumistok-backend.spec) :
    pip install -r requirements.txt pyinstaller
    pyinstaller --noconfirm lumistok-backend.spec
"""

import os
import secrets
import sys


def _dossier_donnees():
    dossier = os.environ.get("LUMISTOK_DATA_DIR")
    if not dossier:
        if sys.platform == "win32":
            dossier = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "Lumistok")
        else:
            base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
            dossier = os.path.join(base, "lumistok")
    return os.path.abspath(dossier)


def _charger_cles(dossier):
    """Clés de signature : celles de l'environnement, sinon de local.env
    (créé avec des valeurs aléatoires s'il n'existe pas encore)."""
    chemin = os.path.join(dossier, "local.env")
    if os.path.exists(chemin):
        with open(chemin, encoding="utf-8") as fichier:
            for ligne in fichier:
                ligne = ligne.strip()
                if ligne and not ligne.startswith("#") and "=" in ligne:
                    cle, valeur = ligne.split("=", 1)
                    os.environ.setdefault(cle.strip(), valeur.strip().strip('"').strip("'"))
    manquantes = [cle for cle in ("JWT_SECRET_KEY", "SECRET_KEY") if len(os.environ.get(cle, "")) < 32]
    if manquantes:
        with open(chemin, "a", encoding="utf-8") as fichier:
            for cle in manquantes:
                valeur = secrets.token_hex(48)
                os.environ[cle] = valeur
                fichier.write(f"{cle}={valeur}\n")
        try:
            os.chmod(chemin, 0o600)
        except OSError:
            pass


_PARENT_INITIAL = os.getppid()


def _processus_vivant(pid):
    if sys.platform == "win32":
        import ctypes
        noyau = ctypes.windll.kernel32
        poignee = noyau.OpenProcess(0x1000 | 0x00100000, False, pid)  # QUERY_LIMITED_INFORMATION | SYNCHRONIZE
        if not poignee:
            return False
        try:
            return noyau.WaitForSingleObject(poignee, 0) == 0x102  # WAIT_TIMEOUT : toujours en vie
        finally:
            noyau.CloseHandle(poignee)
    # Lancé directement par l'appli : rattaché à un autre parent = appli fermée.
    if pid == _PARENT_INITIAL and os.getppid() != pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _surveiller_parent():
    """Quitte quand l'application de bureau (LUMISTOK_PARENT_PID) n'existe plus."""
    try:
        pid = int(os.environ.get("LUMISTOK_PARENT_PID") or 0)
    except ValueError:
        return
    if pid <= 0:
        return
    import threading
    import time

    def boucle():
        while _processus_vivant(pid):
            time.sleep(2)
        os._exit(0)

    threading.Thread(target=boucle, name="surveillance-parent", daemon=True).start()


def main():
    dossier = _dossier_donnees()
    os.makedirs(os.path.join(dossier, "uploads"), exist_ok=True)
    os.environ["LUMISTOK_LOCAL"] = "1"
    os.environ["LUMISTOK_DATA_DIR"] = dossier
    os.environ.setdefault("DATABASE_URL", "sqlite:///" + os.path.join(dossier, "lumistok.db").replace("\\", "/"))
    _charger_cles(dossier)
    # Les chemins relatifs (fichiers audio, .env) visent le dossier de données,
    # jamais le dossier temporaire de PyInstaller.
    os.chdir(dossier)
    _surveiller_parent()

    from app import create_app
    from waitress import serve

    app = create_app()
    port = int(os.environ.get("LUMISTOK_PORT") or 47307)
    print(f"Lumistok backend local sur http://127.0.0.1:{port}", flush=True)
    serve(app, host="127.0.0.1", port=port, threads=8, ident="Lumistok")


if __name__ == "__main__":
    main()
