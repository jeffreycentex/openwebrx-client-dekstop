# SPDX-License-Identifier: GPL-3.0-or-later
# PyInstaller spec:  pyinstaller --noconfirm owrxremote.spec
# Produces two self-contained executables in dist/ on Windows and Linux,
# or a shared bundle at dist/OpenWebRX+ Remote.app on macOS:
#   "OpenWebRX+ Remote"   windowed GUI
#   "owrxremote-cli"      console program for --headless and 'ctl' (on Windows the GUI exe has no console)
import os
import runpy
import sys

from PyInstaller.utils.hooks import collect_submodules

hidden = collect_submodules("owrxremote")
for optional in ("samplerate", "av", "certifi"):
    try:
        __import__(optional)
        hidden.append(optional)
    except ImportError:
        print("NOTE: optional package %r not installed; build will lack it" % optional)

a = Analysis(
    ["run_owrxremote.py"],
    pathex=["."],
    hiddenimports=hidden,
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)
assets = os.path.join(SPECPATH, "assets")

if sys.platform == "darwin":
    gui = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="OpenWebRX+ Remote",
        console=False,
        upx=False,
    )
    cli = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="owrxremote-cli",
        console=True,
        upx=False,
    )
    coll = COLLECT(gui, cli, a.binaries, a.datas, name="OpenWebRX+ Remote", upx=False)
    version = runpy.run_path(os.path.join(SPECPATH, "owrxremote", "__init__.py"))["__version__"]
    icns = os.path.join(assets, "owrxremote.icns")
    # The shared collection can inherit the console launcher's background flag.
    app = BUNDLE(
        coll,
        name="OpenWebRX+ Remote.app",
        bundle_identifier="org.owrxremote.app",
        version=version,
        icon=icns if os.path.isfile(icns) else None,
        info_plist={
            "CFBundleVersion": version,
            "LSBackgroundOnly": False,
            "NSHighResolutionCapable": True,
        },
    )
else:
    ico = os.path.join(assets, "owrxremote.ico")
    icon = ico if (sys.platform == "win32" and os.path.isfile(ico)) else None
    gui = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        name="OpenWebRX+ Remote",
        console=False,
        upx=False,
        icon=icon,
    )
    cli = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        name="owrxremote-cli",
        console=True,
        upx=False,
    )
