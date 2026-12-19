from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

if "DROPS_MINER_DATA_DIR" not in os.environ:
    os.environ["DROPS_MINER_DATA_DIR"] = tempfile.mkdtemp(
        prefix="better-drops-miner-tests-"
    )

DATA_DIR = Path(os.environ["DROPS_MINER_DATA_DIR"])
