from __future__ import annotations

import argparse
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

import _vendor_bootstrap  # noqa: F401
import akshare as ak
import pandas as pd


@dataclass
class FetchResult:
    code: str
    status: str
    rows: int
    message: str = ""


class DataFetcher:
    def __init__(
        self,
        base_dir: str | Path = r"E:\a_shujuhuice",
        max_retries: int = 3,
        retry_sleep: float = 1.5,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.max_retries = max_retries
        self.retry_sleep = retry_sleep

        self.min30_dir = self.base_dir / "data_base" / "min30"
        self.daily_dir = self.base_dir / "data_base" / "daily"
        self.factor_dir = self.base_dir / "factor_lib"
        self.results_dir = self.base_dir / "results"

        self.create_directories()

    def create_directories(self) -> None:
        for directory in (self.min30_dir, self.daily_dir, self.factor_dir, self.results_dir):
            directory.mkdir(parents=True, exist_ok=True)

    def get_a_share_codes(self) -> list[str]:
        spot_df = ak.stock_zh_a_spot_em()
        if spot_df.empty:
            return []

        code_candidates = ["\u4ee3\u7801", "code", "symbol"]
        name_candidates = ["\u540d\u79f0", "name"]

        code_col = next((c for c in code_candidates if c in spot_df.columns), spot_df.columns[0])
        name_col = next((c for c in name_candidates if c in spot_df.columns), None)

        work = spot_df[[code_col] + ([name_col] if name_col else [])].copy()
        work[code_col] = work[code_col].astype(str).str.zfill(6)
        work = work[work[code_col].str.match(r"^\d{6}$", na=False)]
        if name_col:
            name_series = work[name_col].astype(str).str.upper()
            work = work[~name_series.str.contains("ST", na=False)]

        # Keep SH/SZ A-share code ranges and drop BSE ranges.
        work = work[work[code_col].str.startswith(("0", "3", "6"))]
        work = work.drop_duplicates(subset=[code_col]).sort_values(code_col)

        stock_info_path = self.base_dir / "data_base" / "stock_info.csv"
        work.to_csv(stock_info_path, index=False, encoding="utf-8-sig")
        return work[code_col].tolist()

    def _download_30m(self, code: str, start_date: str, end_date: str) -> pd.DataFrame:
        last_error: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                return ak.stock_zh_a_hist_min_em(
                    symbol=code,
                    period="30",
                    adjust="qfq",
                    start_date=start_date,
                    end_date=end_date,
                )
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < self.max_retries:
                    time.sleep(self.retry_sleep * attempt)
                else:
                    raise RuntimeError(f"{code} download failed: {last_error}") from exc
        return pd.DataFrame()

    def _download_daily(self, code: str, start_date: str, end_date: str) -> pd.DataFrame:
        last_error: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                return ak.stock_zh_a_hist(
                    symbol=code,
                    period="daily",
                    start_date=start_date,
                    end_date=end_date,
                    adjust="qfq",
                )
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < self.max_retries:
                    time.sleep(self.retry_sleep * attempt)
                else:
                    raise RuntimeError(f"{code} daily download failed: {last_error}") from exc
        return pd.DataFrame()

    @staticmethod
    def _normalize_min30(df: pd.DataFrame) -> pd.DataFrame:
        if df.empty:
            return df

        rename_map = {
            "\u65f6\u95f4": "timestamp",
            "\u65e5\u671f": "timestamp",
            "\u5f00\u76d8": "open",
            "\u6536\u76d8": "close",
            "\u6700\u9ad8": "high",
            "\u6700\u4f4e": "low",
            "\u6210\u4ea4\u91cf": "volume",
            "\u6210\u4ea4\u989d": "amount",
            "\u632f\u5e45": "amplitude",
            "\u6da8\u8dcc\u5e45": "pct_chg",
            "\u6da8\u8dcc\u989d": "chg",
            "\u6362\u624b\u7387": "turnover",
        }
        df = df.rename(columns=rename_map).copy()

        if "timestamp" not in df.columns:
            df = df.rename(columns={df.columns[0]: "timestamp"})

        required = ["timestamp", "open", "high", "low", "close", "volume"]
        optional = ["amount", "amplitude", "pct_chg", "chg", "turnover"]
        keep_cols = [c for c in (required + optional) if c in df.columns]
        df = df[keep_cols].copy()

        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
        for col in [c for c in keep_cols if c != "timestamp"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
            if col in {"open", "high", "low", "close", "volume"}:
                df[col] = df[col].astype("float32")

        df = df.dropna(subset=required).drop_duplicates(subset=["timestamp"], keep="last")
        return df.sort_values("timestamp").reset_index(drop=True)

    @staticmethod
    def _normalize_daily(df: pd.DataFrame) -> pd.DataFrame:
        if df.empty:
            return df

        rename_map = {
            "\u65e5\u671f": "timestamp",
            "\u5f00\u76d8": "open",
            "\u6536\u76d8": "close",
            "\u6700\u9ad8": "high",
            "\u6700\u4f4e": "low",
            "\u6210\u4ea4\u91cf": "volume",
            "\u6210\u4ea4\u989d": "amount",
            "\u632f\u5e45": "amplitude",
            "\u6da8\u8dcc\u5e45": "pct_chg",
            "\u6da8\u8dcc\u989d": "chg",
            "\u6362\u624b\u7387": "turnover",
        }
        work = df.rename(columns=rename_map).copy()
        if "timestamp" not in work.columns:
            work = work.rename(columns={work.columns[0]: "timestamp"})

        required = ["timestamp", "open", "high", "low", "close", "volume"]
        optional = ["amount", "amplitude", "pct_chg", "chg", "turnover"]
        keep_cols = [c for c in (required + optional) if c in work.columns]
        work = work[keep_cols].copy()

        work["timestamp"] = pd.to_datetime(work["timestamp"], errors="coerce")
        for col in [c for c in keep_cols if c != "timestamp"]:
            work[col] = pd.to_numeric(work[col], errors="coerce")
            if col in {"open", "high", "low", "close", "volume"}:
                work[col] = work[col].astype("float32")

        work = work.dropna(subset=required).drop_duplicates(subset=["timestamp"], keep="last")
        return work.sort_values("timestamp").reset_index(drop=True)

    def fetch_single_30m(
        self,
        code: str,
        default_start_date: str = "2000-01-01 09:30:00",
        end_date: Optional[str] = None,
        incremental: bool = True,
    ) -> FetchResult:
        code = str(code).zfill(6)
        file_path = self.min30_dir / f"{code}.parquet"
        effective_end = end_date or pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S")

        old_df = pd.DataFrame()
        fetch_start = default_start_date

        try:
            if file_path.exists() and incremental:
                old_df = pd.read_parquet(file_path)
                if not old_df.empty and "timestamp" in old_df.columns:
                    old_df["timestamp"] = pd.to_datetime(old_df["timestamp"], errors="coerce")
                    old_df = old_df.dropna(subset=["timestamp"]).sort_values("timestamp")
                    if not old_df.empty:
                        next_ts = old_df["timestamp"].max() + pd.Timedelta(minutes=30)
                        now_ts = pd.Timestamp.now().floor("min")
                        if next_ts > now_ts:
                            return FetchResult(code=code, status="skip", rows=len(old_df), message="already_latest")
                        fetch_start = next_ts.strftime("%Y-%m-%d %H:%M:%S")
        except Exception as exc:  # noqa: BLE001
            return FetchResult(code=code, status="error", rows=0, message=f"read_existing_failed: {exc}")

        try:
            raw_df = self._download_30m(code=code, start_date=fetch_start, end_date=effective_end)
            new_df = self._normalize_min30(raw_df)
        except Exception as exc:  # noqa: BLE001
            if "Length mismatch" in str(exc):
                return FetchResult(code=code, status="skip", rows=len(old_df), message="empty_from_api")
            return FetchResult(code=code, status="error", rows=0, message=str(exc))

        if new_df.empty and file_path.exists():
            return FetchResult(code=code, status="skip", rows=len(old_df), message="no_new_rows")
        if new_df.empty and not file_path.exists():
            return FetchResult(code=code, status="skip", rows=0, message="empty_from_api")

        try:
            merged = new_df if old_df.empty else pd.concat([old_df, new_df], ignore_index=True)
            merged = merged.drop_duplicates(subset=["timestamp"], keep="last")
            merged = merged.sort_values("timestamp").reset_index(drop=True)

            for col in ["open", "high", "low", "close", "volume"]:
                if col in merged.columns:
                    merged[col] = pd.to_numeric(merged[col], errors="coerce").astype("float32")
            merged = merged.dropna(subset=["timestamp", "open", "high", "low", "close", "volume"])

            merged.to_parquet(file_path, index=False, compression="snappy")
            return FetchResult(code=code, status="ok", rows=len(merged), message="saved")
        except Exception as exc:  # noqa: BLE001
            return FetchResult(code=code, status="error", rows=0, message=f"save_failed: {exc}")

    def fetch_all_30m(
        self,
        codes: Optional[Iterable[str]] = None,
        default_start_date: str = "2000-01-01 09:30:00",
        end_date: Optional[str] = None,
        incremental: bool = True,
        sleep_seconds: float = 0.2,
        max_workers: int = 1,
    ) -> pd.DataFrame:
        work_codes = list(codes) if codes is not None else self.get_a_share_codes()
        results: list[FetchResult] = []

        if max_workers <= 1:
            for idx, code in enumerate(work_codes, start=1):
                result = self.fetch_single_30m(
                    code=code,
                    default_start_date=default_start_date,
                    end_date=end_date,
                    incremental=incremental,
                )
                results.append(result)
                print(
                    f"[{idx}/{len(work_codes)}] {result.code} -> {result.status} | "
                    f"rows={result.rows} | {result.message}"
                )
                time.sleep(sleep_seconds)
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(
                        self.fetch_single_30m,
                        code=code,
                        default_start_date=default_start_date,
                        end_date=end_date,
                        incremental=incremental,
                    ): str(code).zfill(6)
                    for code in work_codes
                }
                for idx, future in enumerate(as_completed(futures), start=1):
                    code = futures[future]
                    try:
                        result = future.result()
                    except Exception as exc:  # noqa: BLE001
                        result = FetchResult(code=code, status="error", rows=0, message=f"worker_failed: {exc}")
                    results.append(result)
                    print(
                        f"[{idx}/{len(work_codes)}] {result.code} -> {result.status} | "
                        f"rows={result.rows} | {result.message}"
                    )

        return pd.DataFrame([r.__dict__ for r in results])

    def fetch_single_daily(
        self,
        code: str,
        default_start_date: str = "2012-01-01",
        end_date: Optional[str] = None,
        incremental: bool = True,
    ) -> FetchResult:
        code = str(code).zfill(6)
        file_path = self.daily_dir / f"{code}.parquet"
        end_ts = pd.to_datetime(end_date or pd.Timestamp.now().strftime("%Y-%m-%d"), errors="coerce")
        if pd.isna(end_ts):
            return FetchResult(code=code, status="error", rows=0, message="invalid_end_date")
        effective_end = end_ts.strftime("%Y%m%d")

        old_df = pd.DataFrame()
        start_ts = pd.to_datetime(default_start_date, errors="coerce")
        if pd.isna(start_ts):
            return FetchResult(code=code, status="error", rows=0, message="invalid_start_date")
        fetch_start = start_ts.strftime("%Y%m%d")

        try:
            if file_path.exists() and incremental:
                old_df = pd.read_parquet(file_path)
                if not old_df.empty and "timestamp" in old_df.columns:
                    old_df["timestamp"] = pd.to_datetime(old_df["timestamp"], errors="coerce")
                    old_df = old_df.dropna(subset=["timestamp"]).sort_values("timestamp")
                    if not old_df.empty:
                        next_day = old_df["timestamp"].max() + pd.Timedelta(days=1)
                        today = pd.Timestamp.now().normalize()
                        if next_day > today:
                            return FetchResult(code=code, status="skip", rows=len(old_df), message="already_latest")
                        fetch_start = next_day.strftime("%Y%m%d")
        except Exception as exc:  # noqa: BLE001
            return FetchResult(code=code, status="error", rows=0, message=f"read_existing_failed: {exc}")

        try:
            raw_df = self._download_daily(code=code, start_date=fetch_start, end_date=effective_end)
            new_df = self._normalize_daily(raw_df)
        except Exception as exc:  # noqa: BLE001
            return FetchResult(code=code, status="error", rows=0, message=str(exc))

        if not old_df.empty and not new_df.empty and "timestamp" in old_df.columns and "timestamp" in new_df.columns:
            old_max = pd.to_datetime(old_df["timestamp"], errors="coerce").max()
            new_max = pd.to_datetime(new_df["timestamp"], errors="coerce").max()
            if pd.notna(old_max) and pd.notna(new_max) and new_max <= old_max:
                return FetchResult(code=code, status="skip", rows=len(old_df), message="no_new_rows")

        if new_df.empty and file_path.exists():
            return FetchResult(code=code, status="skip", rows=len(old_df), message="no_new_rows")
        if new_df.empty and not file_path.exists():
            return FetchResult(code=code, status="skip", rows=0, message="empty_from_api")

        try:
            merged = new_df if old_df.empty else pd.concat([old_df, new_df], ignore_index=True)
            merged = merged.drop_duplicates(subset=["timestamp"], keep="last")
            merged = merged.sort_values("timestamp").reset_index(drop=True)
            for col in ["open", "high", "low", "close", "volume"]:
                if col in merged.columns:
                    merged[col] = pd.to_numeric(merged[col], errors="coerce").astype("float32")
            merged = merged.dropna(subset=["timestamp", "open", "high", "low", "close", "volume"])
            merged.to_parquet(file_path, index=False, compression="snappy")
            return FetchResult(code=code, status="ok", rows=len(merged), message="saved")
        except Exception as exc:  # noqa: BLE001
            return FetchResult(code=code, status="error", rows=0, message=f"save_failed: {exc}")

    def fetch_all_daily(
        self,
        codes: Optional[Iterable[str]] = None,
        default_start_date: str = "2012-01-01",
        end_date: Optional[str] = None,
        incremental: bool = True,
        sleep_seconds: float = 0.05,
        max_workers: int = 1,
    ) -> pd.DataFrame:
        work_codes = list(codes) if codes is not None else self.get_a_share_codes()
        results: list[FetchResult] = []

        if max_workers <= 1:
            for idx, code in enumerate(work_codes, start=1):
                result = self.fetch_single_daily(
                    code=code,
                    default_start_date=default_start_date,
                    end_date=end_date,
                    incremental=incremental,
                )
                results.append(result)
                print(
                    f"[{idx}/{len(work_codes)}] {result.code} -> {result.status} | "
                    f"rows={result.rows} | {result.message}"
                )
                time.sleep(sleep_seconds)
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(
                        self.fetch_single_daily,
                        code=code,
                        default_start_date=default_start_date,
                        end_date=end_date,
                        incremental=incremental,
                    ): str(code).zfill(6)
                    for code in work_codes
                }
                for idx, future in enumerate(as_completed(futures), start=1):
                    code = futures[future]
                    try:
                        result = future.result()
                    except Exception as exc:  # noqa: BLE001
                        result = FetchResult(code=code, status="error", rows=0, message=f"worker_failed: {exc}")
                    results.append(result)
                    print(
                        f"[{idx}/{len(work_codes)}] {result.code} -> {result.status} | "
                        f"rows={result.rows} | {result.message}"
                    )

        return pd.DataFrame([r.__dict__ for r in results])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="A-share data downloader with checkpoint resume")
    parser.add_argument("--base-dir", default=r"E:\a_shujuhuice", help="project root directory")
    parser.add_argument("--proxy", default=None, help="proxy url, e.g. http://127.0.0.1:10808")
    parser.add_argument("--freq", default="30m", choices=["30m", "daily", "both"], help="data frequency")
    parser.add_argument("--code", default=None, help="single code, e.g. 000001")
    parser.add_argument("--start-date", default="2000-01-01 09:30:00", help="download start date/datetime")
    parser.add_argument("--end-date", default=None, help="download end date/datetime, default now")
    parser.add_argument("--limit", type=int, default=None, help="process only first N symbols")
    parser.add_argument("--start-index", type=int, default=0, help="start index for code slicing (0-based, inclusive)")
    parser.add_argument("--end-index", type=int, default=None, help="end index for code slicing (0-based, exclusive)")
    parser.add_argument("--workers", type=int, default=1, help="parallel workers for batch mode")
    parser.add_argument("--full-refresh", action="store_true", help="ignore checkpoint resume")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.proxy:
        os.environ["HTTP_PROXY"] = args.proxy
        os.environ["HTTPS_PROXY"] = args.proxy
    fetcher = DataFetcher(base_dir=args.base_dir)

    if args.code:
        if args.freq == "30m":
            result = fetcher.fetch_single_30m(
                code=args.code,
                default_start_date=args.start_date,
                end_date=args.end_date,
                incremental=not args.full_refresh,
            )
            print(result)
        elif args.freq == "daily":
            result = fetcher.fetch_single_daily(
                code=args.code,
                default_start_date=args.start_date,
                end_date=args.end_date,
                incremental=not args.full_refresh,
            )
            print(result)
        else:
            result_30 = fetcher.fetch_single_30m(
                code=args.code,
                default_start_date=args.start_date,
                end_date=args.end_date,
                incremental=not args.full_refresh,
            )
            result_d = fetcher.fetch_single_daily(
                code=args.code,
                default_start_date=args.start_date,
                end_date=args.end_date,
                incremental=not args.full_refresh,
            )
            print(result_30)
            print(result_d)
        return

    codes = fetcher.get_a_share_codes()
    if args.start_index and args.start_index > 0:
        codes = codes[args.start_index :]
    if args.end_index is not None:
        end = max(args.end_index - max(args.start_index, 0), 0)
        codes = codes[:end]
    if args.limit is not None:
        codes = codes[: args.limit]

    if args.freq == "30m":
        summary_df = fetcher.fetch_all_30m(
            codes=codes,
            default_start_date=args.start_date,
            end_date=args.end_date,
            incremental=not args.full_refresh,
            max_workers=max(args.workers, 1),
        )
        summary_path = Path(args.base_dir) / "results" / "fetch_summary.csv"
        summary_df.to_csv(summary_path, index=False, encoding="utf-8-sig")
        print(f"summary saved: {summary_path}")
    elif args.freq == "daily":
        summary_df = fetcher.fetch_all_daily(
            codes=codes,
            default_start_date=args.start_date,
            end_date=args.end_date,
            incremental=not args.full_refresh,
            max_workers=max(args.workers, 1),
        )
        summary_path = Path(args.base_dir) / "results" / "fetch_daily_summary.csv"
        summary_df.to_csv(summary_path, index=False, encoding="utf-8-sig")
        print(f"summary saved: {summary_path}")
    else:
        summary_30 = fetcher.fetch_all_30m(
            codes=codes,
            default_start_date=args.start_date,
            end_date=args.end_date,
            incremental=not args.full_refresh,
            max_workers=max(args.workers, 1),
        )
        summary_d = fetcher.fetch_all_daily(
            codes=codes,
            default_start_date=args.start_date,
            end_date=args.end_date,
            incremental=not args.full_refresh,
            max_workers=max(args.workers, 1),
        )
        summary_30_path = Path(args.base_dir) / "results" / "fetch_summary.csv"
        summary_d_path = Path(args.base_dir) / "results" / "fetch_daily_summary.csv"
        summary_30.to_csv(summary_30_path, index=False, encoding="utf-8-sig")
        summary_d.to_csv(summary_d_path, index=False, encoding="utf-8-sig")
        print(f"summary saved: {summary_30_path}")
        print(f"summary saved: {summary_d_path}")


if __name__ == "__main__":
    main()
