# -*- mode: python ; coding: utf-8 -*-
# Backend local de Lumistok Desktop en un seul fichier (sidecar Tauri).
#
#   pip install -r requirements.txt pyinstaller
#   pyinstaller --noconfirm lumistok-backend.spec
#
# Résultat : dist/lumistok-backend (Linux) ou dist/lumistok-backend.exe (Windows),
# à renommer en lumistok-backend-<triple Rust>[.exe] pour Tauri.
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

hiddenimports = ["waitress"]
for paquet in ("routes", "services", "models", "utils", "schemas", "database"):
    hiddenimports += collect_submodules(paquet)

datas = [
    ("templates", "templates"),
    ("static", "static"),
    ("data/localites", "data/localites"),
]
for paquet in ("flasgger", "tzdata", "jsonschema_specifications"):
    datas += collect_data_files(paquet)

a = Analysis(
    ["desktop_entry.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["pytest", "_pytest", "coverage", "pytest_cov", "flask_testing", "faker", "tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="lumistok-backend",
    debug=False,
    strip=False,
    upx=False,
    console=True,
    runtime_tmpdir=None,
)
