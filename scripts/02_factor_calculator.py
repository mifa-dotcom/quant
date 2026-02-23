from __future__ import annotations

import argparse
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

import _vendor_bootstrap  # noqa: F401
import pandas as pd
import pandas_ta as ta


@dataclass
class FactorResult:
    code: str
    status: str
    rows: int
    message: str = ""


class FactorFactory:
    """
    Build MACD + KDJ factors from 30m parquet data and generate no-leakage signals.
    """

    def __init__(self, base_dir: str | Path = r"E:\a_shujuhuice") -> None:
        self.base_dir = Path(base_dir)
        self.min30_dir = self.base_dir / "data_base" / "min30"
        self.factor_dir = self.base_dir / "factor_lib" / "macd_kdj"
        self.results_dir = self.base_dir / "results"

        self.factor_dir.mkdir(parents=True, exist_ok=True)
        self.results_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _to_float32(df: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
        for col in columns:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce").astype("float32")
        return df

    @staticmethod
    def _compute_factor_frame(df: pd.DataFrame) -> pd.DataFrame:
        work = df.copy()
        work["timestamp"] = pd.to_datetime(work["timestamp"], errors="coerce")
        work = work.dropna(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
        if work.empty:
            return pd.DataFrame()

        for col in ["open", "high", "low", "close", "volume"]:
            work[col] = pd.to_numeric(work[col], errors="coerce")
        work = work.dropna(subset=["open", "high", "low", "close", "volume"])
        if work.empty:
            return pd.DataFrame()

        macd_df = ta.macd(work["close"], fast=12, slow=26, signal=9)
        stoch_df = ta.stoch(work["high"], work["low"], work["close"], k=9, d=3, smooth_k=3)
        if macd_df is None or stoch_df is None or macd_df.empty or stoch_df.empty:
            return pd.DataFrame()

        work["macd"] = pd.to_numeric(macd_df.iloc[:, 0], errors="coerce")
        work["macd_hist"] = pd.to_numeric(macd_df.iloc[:, 1], errors="coerce")
        work["macd_signal"] = pd.to_numeric(macd_df.iloc[:, 2], errors="coerce")
        work["k"] = pd.to_numeric(stoch_df.iloc[:, 0], errors="coerce")
        work["d"] = pd.to_numeric(stoch_df.iloc[:, 1], errors="coerce")
        work["j"] = 3 * work["k"] - 2 * work["d"]

        work = work.dropna(subset=["macd", "macd_hist", "macd_signal", "k", "d", "j"])
        if work.empty:
            return pd.DataFrame()

        # MACD golden cross on bar t means:
        # macd[t] > macd_signal[t] and macd[t-1] <= macd_signal[t-1]
        macd_cross_up = (work["macd"] > work["macd_signal"]) & (
            work["macd"].shift(1) <= work["macd_signal"].shift(1)
        )
        cond_now = macd_cross_up & (work["j"] < 30)

        # No lookahead:
        # signal at bar t uses condition observed on previous bar t-1.
        work["signal_macd_kdj"] = cond_now.astype("int8").shift(1).fillna(0).astype("int8")

        work = FactorFactory._to_float32(
            work,
            [
                "open",
                "high",
                "low",
                "close",
                "volume",
                "amount",
                "macd",
                "macd_hist",
                "macd_signal",
                "k",
                "d",
                "j",
            ],
        )
        return work.reset_index(drop=True)

    def calculate_single(self, code: str, incremental: bool = True) -> FactorResult:
        code = str(code).zfill(6)
        src_path = self.min30_dir / f"{code}.parquet"
        dst_path = self.factor_dir / f"{code}.parquet"
        if not src_path.exists():
            return FactorResult(code=code, status="skip", rows=0, message="source_not_found")

        try:
            src_df = pd.read_parquet(src_path)
            if src_df.empty:
                return FactorResult(code=code, status="skip", rows=0, message="source_empty")
        except Exception as exc:  # noqa: BLE001
            return FactorResult(code=code, status="error", rows=0, message=f"read_source_failed: {exc}")

        if incremental and dst_path.exists():
            try:
                old_df = pd.read_parquet(dst_path, columns=["timestamp"])
                old_max = pd.to_datetime(old_df["timestamp"], errors="coerce").max()
                src_max = pd.to_datetime(src_df["timestamp"], errors="coerce").max()
                if pd.notna(old_max) and pd.notna(src_max) and old_max >= src_max:
                    return FactorResult(code=code, status="skip", rows=len(old_df), message="already_latest")
            except Exception:
                pass

        try:
            factor_df = self._compute_factor_frame(src_df)
            if factor_df.empty:
                return FactorResult(code=code, status="skip", rows=0, message="factor_empty")
            factor_df.to_parquet(dst_path, index=False, compression="snappy")
            return FactorResult(code=code, status="ok", rows=len(factor_df), message="saved")
        except Exception as exc:  # noqa: BLE001
            return FactorResult(code=code, status="error", rows=0, message=f"calc_save_failed: {exc}")

    def calculate_all(
        self,
        codes: Optional[Iterable[str]] = None,
        incremental: bool = True,
        sleep_seconds: float = 0.02,
    ) -> pd.DataFrame:
        if codes is None:
            work_codes = [p.stem for p in sorted(self.min30_dir.glob("*.parquet"))]
        else:
            work_codes = [str(c).zfill(6) for c in codes]

        results: list[FactorResult] = []
        total = len(work_codes)
        for idx, code in enumerate(work_codes, start=1):
            result = self.calculate_single(code=code, incremental=incremental)
            results.append(result)
            print(f"[{idx}/{total}] {code} -> {result.status} | rows={result.rows} | {result.message}")
            time.sleep(sleep_seconds)
        return pd.DataFrame([r.__dict__ for r in results])


# Backward compatibility alias for old imports/usages.
FactorCalculator = FactorFactory


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MACD/KDJ factor factory with strict anti-lookahead signal")
    parser.add_argument("--base-dir", default=r"E:\a_shujuhuice", help="project root directory")
    parser.add_argument("--code", default=None, help="single code, e.g. 000001")
    parser.add_argument("--limit", type=int, default=None, help="process only first N symbols")
    parser.add_argument("--full-refresh", action="store_true", help="ignore incremental skip")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    factory = FactorFactory(base_dir=args.base_dir)

    if args.code:
        result = factory.calculate_single(code=args.code, incremental=not args.full_refresh)
        print(result)
        return

    all_codes = [p.stem for p in sorted((Path(args.base_dir) / "data_base" / "min30").glob("*.parquet"))]
    if args.limit is not None:
        all_codes = all_codes[: args.limit]

    summary_df = factory.calculate_all(codes=all_codes, incremental=not args.full_refresh)
    summary_path = Path(args.base_dir) / "results" / "factor_summary.csv"
    summary_df.to_csv(summary_path, index=False, encoding="utf-8-sig")
    print(f"summary saved: {summary_path}")


if __name__ == "__main__":
    main()
