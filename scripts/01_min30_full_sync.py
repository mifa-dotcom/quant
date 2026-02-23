from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from pathlib import Path

import pandas as pd

import _vendor_bootstrap  # noqa: F401


def load_data_fetcher_class(base_dir: Path):
    module_path = base_dir / "scripts" / "01_data_fetcher.py"
    module_name = "data_fetcher_runtime_min30"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod.DataFetcher


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Resume-safe full-market 30m sync")
    parser.add_argument("--base-dir", default=r"E:\a_shujuhuice", help="project root directory")
    parser.add_argument("--start-date", default="2012-01-01 09:30:00", help="30m start datetime")
    parser.add_argument("--proxy", default=None, help="proxy url, e.g. http://127.0.0.1:10808")
    parser.add_argument("--max-codes", type=int, default=None, help="process only first N missing codes")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    base_dir = Path(args.base_dir)
    if args.proxy:
        os.environ["HTTP_PROXY"] = args.proxy
        os.environ["HTTPS_PROXY"] = args.proxy

    DataFetcher = load_data_fetcher_class(base_dir)
    fetcher = DataFetcher(base_dir=base_dir)
    all_codes = fetcher.get_a_share_codes()

    min30_dir = base_dir / "data_base" / "min30"
    min30_dir.mkdir(parents=True, exist_ok=True)
    existing = {p.stem for p in min30_dir.glob("*.parquet")}

    missing = [code for code in all_codes if code not in existing]
    if args.max_codes is not None:
        missing = missing[: args.max_codes]

    print(f"target={len(all_codes)} existing={len(existing)} pending={len(missing)}")
    if not missing:
        print("no missing codes, done")
        return

    progress_path = base_dir / "results" / "fetch_min30_full_progress.csv"
    progress_path.parent.mkdir(parents=True, exist_ok=True)

    rows = []
    if progress_path.exists():
        try:
            old = pd.read_csv(progress_path, dtype={"code": str})
            rows = old.to_dict(orient="records")
        except Exception:
            rows = []

    for idx, code in enumerate(missing, start=1):
        result = fetcher.fetch_single_30m(
            code=code,
            default_start_date=args.start_date,
            end_date=None,
            incremental=True,
        )
        rows.append(result.__dict__)

        if idx % 50 == 0 or idx == len(missing):
            df = pd.DataFrame(rows)
            df.to_csv(progress_path, index=False, encoding="utf-8-sig")
            counts = df["status"].value_counts(dropna=False).to_dict() if not df.empty else {}
            print(
                f"batch_progress={idx}/{len(missing)} "
                f"last={result.code}:{result.status}:{result.message} "
                f"status_counts={counts}"
            )

    print(f"saved progress: {progress_path}")


if __name__ == "__main__":
    main()
