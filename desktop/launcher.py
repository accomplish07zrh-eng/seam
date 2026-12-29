"""GUI and console entry points for the Windows portable distribution."""
import asyncio
import ctypes
import sys
from pathlib import Path

from seam.desktop import launch, serve
from seam.isolation import default_seam_home

if __name__ == "__main__":
    ctypes.windll.kernel32.SetDllDirectoryW(None)
    if sys.argv[1:2] == ["--broker"]:
        asyncio.run(serve(Path(sys.argv[2])))
    elif getattr(sys, "frozen", False) and Path(sys.executable).stem.lower() == "seam":
        from seam.cli import main

        sys.exit(main())
    else:
        try:
            launch(default_seam_home(), Path.cwd(), sys.argv[1:])
        except (SystemExit, Exception) as error:
            ctypes.windll.user32.MessageBoxW(None, f"启动失败，请检查 {default_seam_home()}\\desktop.log\n{error}", "Seam", 16)
