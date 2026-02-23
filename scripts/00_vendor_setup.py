from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
import zipfile
from pathlib import Path


DEFAULT_PACKAGES = [
    "numpy",
    "pandas",
    "pyarrow",
    "PyYAML",
    "matplotlib",
    "customtkinter",
    "openpyxl",
    "akshare",
    "pandas_ta",
    "beautifulsoup4",
    "soupsieve",
    "html5lib",
    "webencodings",
    "xlrd",
    "tabulate",
    "decorator",
    "curl_cffi",
    "py-mini-racer",
    "jsonpath-ng",
    "ply",
    "fastparquet",
    "cramjam",
    "fsspec",
    "packaging",
]


def wheel_score(filename: str) -> int:
    lower = filename.lower()
    if not lower.endswith(".whl"):
        return -1
    is_free_threaded = "t" in getattr(sys, "abiflags", "")
    # Avoid choosing cp313t wheels on regular CPython 3.13 builds.
    if "cp313t" in lower and not is_free_threaded:
        return -1
    # On free-threaded builds, prefer cp313t and avoid cp313-only wheels.
    if is_free_threaded and "cp313-" in lower and "cp313t" not in lower and "none-any" not in lower and "abi3" not in lower:
        return -1
    if any(x in lower for x in ["macosx", "manylinux", "musllinux", "linux", "arm64", "aarch64"]):
        if "win_amd64" not in lower and "none-any" not in lower:
            return -1

    score = 0
    if "win_amd64" in lower:
        score += 100
    if "cp313" in lower:
        score += 30
    if "abi3" in lower and "win_amd64" in lower:
        score += 20
    if "py3-none-any" in lower:
        score += 10
    if "py2.py3-none-any" in lower:
        score += 8
    if "none-any" in lower:
        score += 5
    return score


def download_and_extract(package: str, cache_dir: Path, vendor_dir: Path) -> str:
    with urllib.request.urlopen(f"https://pypi.org/pypi/{package}/json", timeout=60) as resp:
        data = json.load(resp)
    wheels = [u for u in data.get("urls", []) if u.get("filename", "").endswith(".whl")]
    if not wheels:
        return f"{package}: no wheel found"

    best = max(wheels, key=lambda u: wheel_score(u["filename"]))
    if wheel_score(best["filename"]) < 0:
        return f"{package}: no compatible wheel"

    wheel_path = cache_dir / best["filename"]
    if not wheel_path.exists():
        with urllib.request.urlopen(best["url"], timeout=240) as resp:
            wheel_path.write_bytes(resp.read())

    with zipfile.ZipFile(wheel_path, "r") as zf:
        zf.extractall(vendor_dir)
    return f"{package}: ok ({best['filename']})"


def write_shims(vendor_dir: Path) -> None:
    numba_dir = vendor_dir / "numba"
    numba_dir.mkdir(parents=True, exist_ok=True)
    (numba_dir / "__init__.py").write_text(
        "from typing import Any, Callable\n\n"
        "def njit(*args: Any, **kwargs: Any):\n"
        "    def decorator(func: Callable[..., Any]):\n"
        "        return func\n"
        "    if args and callable(args[0]) and len(args) == 1 and not kwargs:\n"
        "        return args[0]\n"
        "    return decorator\n",
        encoding="utf-8",
    )
    (vendor_dir / "jsonpath.py").write_text(
        "from jsonpath_ng.ext import parse\n\n"
        "def jsonpath(obj, expr):\n"
        "    try:\n"
        "        return [m.value for m in parse(expr).find(obj)]\n"
        "    except Exception:\n"
        "        return False\n",
        encoding="utf-8",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Setup local .vendor dependencies without pip install")
    parser.add_argument("--base-dir", default=r"E:\a_shujuhuice", help="project root directory")
    parser.add_argument("--proxy", default=None, help="proxy url, e.g. http://127.0.0.1:10808")
    parser.add_argument("--check-only", action="store_true", help="only print planned packages")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    base_dir = Path(args.base_dir)
    cache_dir = base_dir / ".vendor_cache"
    vendor_dir = base_dir / ".vendor"
    cache_dir.mkdir(parents=True, exist_ok=True)
    vendor_dir.mkdir(parents=True, exist_ok=True)

    if args.proxy:
        os.environ["HTTP_PROXY"] = args.proxy
        os.environ["HTTPS_PROXY"] = args.proxy
        print(f"proxy={args.proxy}")

    if args.check_only:
        print("packages:")
        for p in DEFAULT_PACKAGES:
            print(f"- {p}")
        return

    for package in DEFAULT_PACKAGES:
        try:
            print(download_and_extract(package, cache_dir, vendor_dir))
        except Exception as exc:  # noqa: BLE001
            print(f"{package}: fail ({exc})")

    write_shims(vendor_dir)
    print("vendor setup finished")


if __name__ == "__main__":
    main()
