# Entry script for the PyInstaller build: the package's __main__ uses a
# relative import, which PyInstaller cannot run as a script.
from better_drops_miner.main import main

if __name__ == "__main__":
    raise SystemExit(main())
