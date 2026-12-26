# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

block_cipher = None

wv_datas, wv_binaries, wv_hiddenimports = collect_all("webview")
bs4_datas, bs4_binaries, bs4_hiddenimports = collect_all("bs4")
lxml_datas, lxml_binaries, lxml_hiddenimports = collect_all("lxml")
cert_datas, cert_binaries, cert_hiddenimports = collect_all("certifi")

extra_datas = [
    ("web", "web"),
    ("favicon", "favicon"),
    ("erumi_config.json", "."),
]

a = Analysis(
    ["desktop_app.py"],
    pathex=[],
    binaries=wv_binaries + bs4_binaries + lxml_binaries + cert_binaries,
    datas=wv_datas + bs4_datas + lxml_datas + cert_datas + extra_datas,
    hiddenimports=wv_hiddenimports + bs4_hiddenimports + lxml_hiddenimports + cert_hiddenimports + [
        "http.server",
        "socketserver",
        "urllib.request",
        "web_server",
        "manga_scraper",
        "requests",
        "certifi",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="ErumiDesktop",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="favicon/favicon.ico",
)
