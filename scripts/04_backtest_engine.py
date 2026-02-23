from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

import _vendor_bootstrap  # noqa: F401
import numpy as np
import pandas as pd


@dataclass
class SegmentMetric:
    code: str
    start_date: str
    end_date: str
    total_return: float
    max_drawdown: float
    win_rate: float
    total_trades: int
    wins: int


class BacktestEngine:
    def __init__(
        self,
        base_dir: str | Path = r"E:\a_shujuhuice",
        buy_commission: float = 0.0002,
        sell_commission: float = 0.0002,
        stamp_duty: float = 0.001,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.factor_dir = self.base_dir / "factor_lib" / "macd_kdj"
        self.results_dir = self.base_dir / "results"
        self.buy_commission = buy_commission
        self.sell_commission = sell_commission
        self.stamp_duty = stamp_duty
        self.results_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _parse_segments(segments: str) -> list[tuple[str, str]]:
        pairs = []
        for token in segments.split(";"):
            token = token.strip()
            if not token:
                continue
            start, end = token.split(":")
            pairs.append((start.strip(), end.strip()))
        return pairs

    @staticmethod
    def _max_drawdown(equity: pd.Series) -> float:
        if equity.empty:
            return 0.0
        running_max = equity.cummax()
        drawdown = equity / running_max - 1.0
        return float(drawdown.min())

    @staticmethod
    def _build_trade_pairs(signal: pd.Series) -> tuple[np.ndarray, np.ndarray]:
        sig = pd.to_numeric(signal, errors="coerce").fillna(0).astype("int8").to_numpy()
        buy_idx = np.flatnonzero(sig == 1)
        sell_idx = np.flatnonzero(sig == -1)
        if buy_idx.size == 0 or sell_idx.size == 0:
            return np.array([], dtype=int), np.array([], dtype=int)

        pos = np.searchsorted(sell_idx, buy_idx, side="right")
        valid = pos < sell_idx.size
        if not np.any(valid):
            return np.array([], dtype=int), np.array([], dtype=int)

        buy_idx = buy_idx[valid]
        paired_sell = sell_idx[pos[valid]]

        prev_sell = np.maximum.accumulate(np.r_[-1, paired_sell[:-1]])
        keep = buy_idx > prev_sell
        return buy_idx[keep], paired_sell[keep]

    def _backtest_slice(self, code: str, df_slice: pd.DataFrame, start: str, end: str) -> SegmentMetric:
        if df_slice.empty:
            return SegmentMetric(code, start, end, 0.0, 0.0, 0.0, 0, 0)

        work = df_slice.copy().sort_values("timestamp").reset_index(drop=True)
        work["open"] = pd.to_numeric(work["open"], errors="coerce").astype("float64")
        work["signal"] = pd.to_numeric(work["signal"], errors="coerce").fillna(0).astype("int8")
        work = work.dropna(subset=["open"])
        if len(work) < 3:
            return SegmentMetric(code, start, end, 0.0, 0.0, 0.0, 0, 0)

        buy_idx, sell_idx = self._build_trade_pairs(work["signal"])
        if buy_idx.size == 0:
            return SegmentMetric(code, start, end, 0.0, 0.0, 0.0, 0, 0)

        entry_open = work["open"].to_numpy()[buy_idx]
        exit_open = work["open"].to_numpy()[sell_idx]
        trade_ret = (
            exit_open * (1.0 - self.sell_commission - self.stamp_duty)
            / (entry_open * (1.0 + self.buy_commission))
            - 1.0
        )

        entry_flag = np.zeros(len(work), dtype=np.int8)
        exit_flag = np.zeros(len(work), dtype=np.int8)
        entry_flag[buy_idx] = 1
        exit_flag[sell_idx] = 1

        position = np.cumsum(entry_flag) - np.cumsum(exit_flag)
        position = np.clip(position, 0, 1).astype("float64")

        open_next = work["open"].shift(-1)
        bar_ret = (open_next / work["open"] - 1.0).fillna(0.0).to_numpy()
        strategy_ret = position * bar_ret
        cost_ret = entry_flag * self.buy_commission + exit_flag * (self.sell_commission + self.stamp_duty)
        net_bar_ret = strategy_ret - cost_ret
        equity = pd.Series((1.0 + net_bar_ret).cumprod())

        total_return = float(equity.iloc[-1] - 1.0) if not equity.empty else 0.0
        max_dd = self._max_drawdown(equity)
        wins = int((trade_ret > 0).sum())
        total_trades = int(trade_ret.size)
        win_rate = float(wins / total_trades) if total_trades > 0 else 0.0

        return SegmentMetric(
            code=code,
            start_date=start,
            end_date=end,
            total_return=total_return,
            max_drawdown=max_dd,
            win_rate=win_rate,
            total_trades=total_trades,
            wins=wins,
        )

    def backtest_code(self, code: str, segments: Iterable[tuple[str, str]]) -> pd.DataFrame:
        code = str(code).zfill(6)
        factor_path = self.factor_dir / f"{code}.parquet"
        if not factor_path.exists():
            return pd.DataFrame()

        df = pd.read_parquet(factor_path)
        if df.empty:
            return pd.DataFrame()

        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
        df = df.dropna(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
        metrics: list[dict] = []

        for start, end in segments:
            start_ts = pd.to_datetime(start, errors="coerce")
            end_ts = pd.to_datetime(end, errors="coerce")
            if pd.isna(start_ts) or pd.isna(end_ts):
                continue
            segment_df = df[(df["timestamp"] >= start_ts) & (df["timestamp"] <= end_ts)].copy()
            metric = self._backtest_slice(code=code, df_slice=segment_df, start=start, end=end)
            metrics.append(metric.__dict__)

        return pd.DataFrame(metrics)

    def backtest_all(
        self,
        codes: Optional[Iterable[str]] = None,
        segments: Optional[Iterable[tuple[str, str]]] = None,
    ) -> pd.DataFrame:
        if segments is None:
            raise ValueError("segments is required")

        if codes is None:
            code_files = sorted(self.factor_dir.glob("*.parquet"))
            work_codes = [p.stem for p in code_files]
        else:
            work_codes = [str(c).zfill(6) for c in codes]

        all_metrics = []
        for code in work_codes:
            one = self.backtest_code(code=code, segments=segments)
            if not one.empty:
                all_metrics.append(one)
        if not all_metrics:
            return pd.DataFrame()
        return pd.concat(all_metrics, ignore_index=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Vectorized backtest engine")
    parser.add_argument("--base-dir", default=r"E:\a_shujuhuice", help="project root directory")
    parser.add_argument("--code", default=None, help="single code, e.g. 000001")
    parser.add_argument("--segments", default=None, help="segments like '2025-01-01:2025-06-30;2025-07-01:2025-12-31'")
    parser.add_argument("--start-date", default=None, help="single segment start date")
    parser.add_argument("--end-date", default=None, help="single segment end date")
    parser.add_argument("--limit", type=int, default=None, help="only first N codes")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    engine = BacktestEngine(base_dir=args.base_dir)

    if args.segments:
        segments = engine._parse_segments(args.segments)
    elif args.start_date and args.end_date:
        segments = [(args.start_date, args.end_date)]
    else:
        raise ValueError("Provide --segments or both --start-date and --end-date")

    if args.code:
        out_df = engine.backtest_code(code=args.code, segments=segments)
    else:
        code_files = sorted((Path(args.base_dir) / "factor_lib" / "macd_kdj").glob("*.parquet"))
        code_list = [p.stem for p in code_files]
        if args.limit is not None:
            code_list = code_list[: args.limit]
        out_df = engine.backtest_all(codes=code_list, segments=segments)

    output_path = Path(args.base_dir) / "results" / "backtest_metrics.csv"
    out_df.to_csv(output_path, index=False, encoding="utf-8-sig")
    print(f"rows={len(out_df)}, output={output_path}")
    if not out_df.empty:
        print(out_df.to_string(index=False))


if __name__ == "__main__":
    main()
