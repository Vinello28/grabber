# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller Specification for Grabber Desktop Executable.
Cross-platform packaging for Windows (.exe), macOS (.app), and Linux.
"""

import os
import re
import sys
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

block_cipher = None

root_dir = os.path.abspath(SPECPATH)

# Single source of truth for the app version (stamped from the git tag by CI before building)
with open(os.path.join(root_dir, 'src', 'core', 'version.py'), encoding='utf-8') as _f:
    _version_match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', _f.read(), re.M)
    app_version = _version_match.group(1) if _version_match else '0.0.0'

# 1. Collect Streamlit & Dependencies data files and metadata
# Bundle src/ui/app.py on disk for streamlit bootstrap.run(), while keeping compiled src modules in PYZ (optimize=1)
datas = [
    (os.path.join(root_dir, 'src', 'ui', 'app.py'), os.path.join('src', 'ui')),
    (os.path.join(root_dir, 'assets'), 'assets'),
]
datas += collect_data_files('streamlit')
datas += copy_metadata('streamlit')
datas += collect_data_files('certifi')
datas += collect_data_files('altair')

# 2. Hidden imports
hiddenimports = [
    'duckdb',
    'pyarrow',
    'pyarrow.parquet',
    'lxml',
    'lxml.etree',
    'streamlit',
    'streamlit.web.bootstrap',
    'pandas',
    'altair',
    'psutil',
    'certifi',
    'packaging',
    'packaging.version',
]
hiddenimports += collect_submodules('streamlit')
if sys.platform != 'linux':
    # Native window (pywebview); on Linux the app falls back to the system browser
    hiddenimports += collect_submodules('webview')
    datas += collect_data_files('webview')
    if sys.platform == 'win32':
        for _win_pkg in ('pythonnet', 'clr_loader'):
            try:
                datas += collect_data_files(_win_pkg)
            except Exception:
                pass
hiddenimports += collect_submodules('src')

# 3. Determine icon based on OS
if sys.platform == 'win32':
    icon_file = os.path.join(root_dir, 'assets', 'icon.ico')
elif sys.platform == 'darwin':
    icon_file = os.path.join(root_dir, 'assets', 'icon.icns')
else:
    icon_file = os.path.join(root_dir, 'assets', 'icon.png')

a = Analysis(
    [os.path.join(root_dir, 'desktop_entrypoint.py')],
    pathex=[root_dir],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    excludes=[
        'polars',
        '_polars_runtime_32',
        'matplotlib',
        'scipy',
        'torch',
        'tensorflow',
        'pytest',
        '_pytest',
        'IPython',
        'ipykernel',
        'jupyter',
        'PyQt5',
        'PyQt6',
        'PySide2',
        'PySide6',
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
    optimize=1,
)

# Strip pyarrow Flight RPC binaries (unused in local engine, saves ~23MB) and C++ header/test/cache files
# Note: libarrow_substrait must NOT be excluded as pyarrow.lib dynamically links against it.
a.binaries = [
    b for b in a.binaries
    if not ('pyarrow' in b[0].lower().replace('\\', '/') and 'flight' in b[0].lower())
]
a.datas = [
    d for d in a.datas
    if not d[0].endswith('.h')
    and '/tests/' not in d[0].replace('\\', '/')
    and '/__pycache__/' not in d[0].replace('\\', '/')
]


pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='Grabber',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_file if os.path.exists(icon_file) else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='Grabber',
)

# On macOS, generate native .app bundle
if sys.platform == 'darwin':
    app = BUNDLE(
        coll,
        name='Grabber.app',
        icon=icon_file if os.path.exists(icon_file) else None,
        bundle_identifier='com.grabber.bigdata',
        info_plist={
            'CFBundleName': 'Grabber',
            'CFBundleDisplayName': 'Grabber',
            'CFBundleGetInfoString': 'Grabber Big Data Analytical Engine',
            'CFBundleIdentifier': 'com.grabber.bigdata',
            'CFBundleVersion': app_version,
            'CFBundleShortVersionString': app_version,
            'NSHighResolutionCapable': True,
            'NSAppTransportSecurity': {'NSAllowsLocalNetworking': True},
        },
    )
