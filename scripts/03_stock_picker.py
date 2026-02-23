from __future__ import annotations

import argparse
from pathlib import Path
from typing import Optional

import _vendor_bootstrap  # noqa: F401
import pandas as pd


class CrossSectionalPicker:
    """
    Scan all factor parquet files at one timestamp and select codes where signal_macd_kdj == 1.
    No-lookahead rule:
    - For each stock, only the exact row at target_datetime is read for decision and ranking.
    """

    def __init__(
        self,
        base_dir: str | Path = r"E:\a_shujuhuice",
        target_datetime: Optional[str] = None,
    ) -> None:
        self.base_dir = Path(base_dir)
        # Keep compatibility with current project layout.
        macd_kdj_dir = self.base_dir / "factor_lib" / "macd_kdj"
        self.factor_dir = macd_kdj_dir if macd_kdj_dir.exists() else (self.base_dir / "factor_lib")
        self.results_dir = self.base_dir / "results"
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.target_datetime = target_datetime

    @staticmethod
    def _read_exact_row(file_path: Path, target_ts: pd.Timestamp) -> Optional[pd.Series]:
        try:
            df = pd.read_parquet(file_path)
            if df.empty or "timestamp" not in df.columns:
                return None
            df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
            hit = df[df["timestamp"] == target_ts]
            if hit.empty:
                return None
            # if duplicated timestamps exist, use last row of that timestamp
            return hit.iloc[-1]
        except Exception:
            return None

    def pick(self, target_datetime: Optional[str] = None, top_n: int = 5) -> list[str]:
        effective_target = target_datetime or self.target_datetime
        if not effective_target:
            raise ValueError("target_datetime is required")
        target_ts = pd.to_datetime(effective_target, errors="coerce")
        if pd.isna(target_ts):
            raise ValueError(f"Invalid target_datetime: {effective_target}")

        rows: list[dict] = []
        for file_path in sorted(self.factor_dir.glob("*.parquet")):
            row = self._read_exact_row(file_path, target_ts)
            if row is None:
                continue
            signal_val = int(pd.to_numeric(row.get("signal_macd_kdj", 0), errors="coerce") or 0)
            if signal_val != 1:
                continue

            turnover_val = float(pd.to_numeric(row.get("turnover", float("nan")), errors="coerce"))
            volume_val = float(pd.to_numeric(row.get("volume", float("nan")), errors="coerce"))

            rows.append(
                {
                    "code": str(file_path.stem).zfill(6),
                    "turnover": turnover_val,
                    "volume": volume_val,
                }
            )

        if not rows:
            codes: list[str] = []
        else:
            result_df = pd.DataFrame(rows)
            # Rank by turnover first (if available), then volume.
            result_df["turnover"] = pd.to_numeric(result_df["turnover"], errors="coerce")
            result_df["volume"] = pd.to_numeric(result_df["volume"], errors="coerce")
            result_df["sort_turnover"] = result_df["turnover"].fillna(-1e12)
            result_df["sort_volume"] = result_df["volume"].fillna(-1e12)
            result_df = result_df.sort_values(
                by=["sort_turnover", "sort_volume", "code"],
                ascending=[False, False, True],
            )
            codes = result_df["code"].head(top_n).tolist()

            out_df = result_df.drop(columns=["sort_turnover", "sort_volume"])
            out_path = self.results_dir / f"picked_{target_ts.strftime('%Y%m%d_%H%M%S')}.csv"
            out_df.to_csv(out_path, index=False, encoding="utf-8-sig")

        list_path = self.results_dir / f"picked_codes_{target_ts.strftime('%Y%m%d_%H%M%S')}.txt"
        list_path.write_text("\n".join(codes), encoding="utf-8")
        return codes


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Cross-sectional stock picker at one timestamp")
    parser.add_argument("--base-dir", default=r"E:\a_shujuhuice", help="project root directory")
    parser.add_argument("--target-datetime", required=True, help="e.g. 2023-05-10 10:30:00")
    parser.add_argument("--top-n", type=int, default=5, help="max number of picked codes")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    picker = CrossSectionalPicker(base_dir=args.base_dir, target_datetime=args.target_datetime)
    codes = picker.pick(top_n=args.top_n)
    print(codes)


if __name__ == "__main__":
    main()
