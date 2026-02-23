from __future__ import annotations

import os
import sys
from pathlib import Path


def bootstrap_vendor_path() -> None:
    if os.environ.get("SKIP_VENDOR_BOOTSTRAP", "").strip() == "1":
        return
    project_root = Path(__file__).resolve().parents[1]
    vendor_dir = project_root / ".vendor"
    if vendor_dir.exists():
        vendor_path = str(vendor_dir)
        if vendor_path not in sys.path:
            sys.path.insert(0, vendor_path)


bootstrap_vendor_path()
