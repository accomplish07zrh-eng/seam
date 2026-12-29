"""Build the GUI and the stdio client against the same sealed distribution."""
from pathlib import Path

root = Path(SPECPATH).parent
a = Analysis([str(root / "desktop/launcher.py")], pathex=[str(root)],
             excludes=["numpy", "PIL", "pydantic", "matplotlib", "IPython", "scipy"])
pyz = PYZ(a.pure)
icon = str(Path(DISTPATH) / "Seam/nsh/icon.ico")
gui = EXE(pyz, a.scripts, [], exclude_binaries=True, name="SeamDesktop", console=False, icon=icon)
client = EXE(pyz, a.scripts, [], exclude_binaries=True, name="seam", console=True, icon=icon)
coll = COLLECT(gui, client, a.binaries, a.datas, name="SeamDesktop")
