# PyInstaller spec for the Windows executable: one windowed .exe with a tray icon.
# Build from the repository root, with the package and its "tray" extra installed:
#   python packaging/windows/make_icon.py
#   pyinstaller packaging/windows/better-drops-miner.spec
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

here = Path(SPECPATH).resolve()
package = here.parents[1] / "src" / "better_drops_miner"

a = Analysis(
    [str(here / "launcher.py")],
    pathex=[str(package.parent)],
    # constants._resource_path looks for these under the unpacked _MEIPASS folder
    datas=[(str(package / "web"), "web"), (str(package / "lang"), "lang")],
    hiddenimports=[
        # pystray picks its backend at runtime
        "pystray._win32",
        *collect_submodules("browser_cookie3"),
        *collect_submodules("Cryptodome"),
    ],
    excludes=["tkinter"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="BetterDropsMiner",
    icon=str(here / "icon.ico"),
    console=False,
    upx=False,
)
