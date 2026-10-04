"""Load relay/app.py and edge modules by path (both dirs have an app.py)."""

import importlib.util
import os
import sys
from pathlib import Path

ROOT  = Path(__file__).resolve().parents[2]
TOKEN = "test-token"


def load_relay(max_pistes: int = 32):
    os.environ["RELAY_TOKEN"] = TOKEN
    os.environ["MAX_PISTES"]  = str(max_pistes)
    spec = importlib.util.spec_from_file_location("relay_app", ROOT / "relay" / "app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def edge_path():
    p = str(ROOT / "edge")
    if p not in sys.path:
        sys.path.insert(0, p)
