from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import _vendor_bootstrap  # noqa: F401
import numpy as np
import pandas as pd
import pandas_ta as ta


@dataclass
class Position:
    shares: int
    init_time: pd.Timestamp
    avg_cost: float


class JQStyleBacktester:
    """
    Local equivalent for the provided JQ strategy logic:
    - Single symbol
    - stage state machine: 2nd -> 3rd
    - fractal + MACD-based entries
    - trailing stop and 3rd-stage time stop
    """

    def __init__(
        self,
        base_dir: str | Path = r"E:\a_shujuhuice",
        security: str = "300750",
        initial_cash: float = 100000.0,
        buy_commission: float = 0.0002,
        sell_commission: float = 0.0002,
        stamp_duty: float = 0.001,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.security = str(security).zfill(6)
        self.initial_cash = float(initial_cash)
        self.buy_commission = float(buy_commission)
        self.sell_commission = float(sell_commission)
        self.stamp_duty = float(stamp_duty)
        self.results_dir = self.base_dir / "results"
        self.daily_dir = self.base_dir / "data_base" / "daily"
        self.results_dir.mkdir(parents=True, exist_ok=True)

    def _load_daily(self) -> pd.DataFrame:
        fp = self.daily_dir / f"{self.security}.parquet"
        if not fp.exists():
            raise FileNotFoundError(f"daily file not found: {fp}")
        df = pd.read_parquet(fp)
        if df.empty:
            raise RuntimeError(f"daily file empty: {fp}")
        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
        for col in ["open", "high", "low", "close"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["timestamp", "open", "high", "low", "close"])
        df = df.sort_values("timestamp").drop_duplicates(subset=["timestamp"], keep="last").reset_index(drop=True)
        return df

    @staticmethod
    def _find_fractals(df: pd.DataFrame) -> tuple[list[int], list[int]]:
        highs = df["high"].to_numpy(dtype="float64")
        lows = df["low"].to_numpy(dtype="float64")
        tops: list[int] = []
        bottoms: list[int] = []
        for i in range(1, len(df) - 1):
            if highs[i] > highs[i - 1] and highs[i] > highs[i + 1]:
                tops.append(i)
            if lows[i] < lows[i - 1] and lows[i] < lows[i + 1]:
                bottoms.append(i)
        return tops, bottoms

    @staticmethod
    def _macd(df: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        macd_df = ta.macd(df["close"], fast=12, slow=26, signal=9)
        if macd_df is None or macd_df.empty:
            n = len(df)
            arr = np.full(n, np.nan, dtype="float64")
            return arr, arr.copy(), arr.copy()
        dif = pd.to_numeric(macd_df.iloc[:, 0], errors="coerce").to_numpy(dtype="float64")
        hist = pd.to_numeric(macd_df.iloc[:, 1], errors="coerce").to_numpy(dtype="float64")
        dea = pd.to_numeric(macd_df.iloc[:, 2], errors="coerce").to_numpy(dtype="float64")
        return dif, dea, hist

    def _detect_second_buy(self, df: pd.DataFrame) -> dict[str, Any]:
        tops, bottoms = self._find_fractals(df)
        if len(tops) < 2 or len(bottoms) < 2:
            return {"buy": False, "stop": None}

        lows = df["low"].to_numpy(dtype="float64")
        highs = df["high"].to_numpy(dtype="float64")
        closes = df["close"].to_numpy(dtype="float64")
        dif, dea, _ = self._macd(df)

        l2_idx = bottoms[-1]
        l1_idx = bottoms[-2]
        if lows[l2_idx] <= lows[l1_idx]:
            return {"buy": False, "stop": None}

        between_tops = [t for t in tops if l1_idx < t < l2_idx]
        if not between_tops:
            return {"buy": False, "stop": None}
        h1_val = highs[between_tops[-1]]

        if len(dif) < 2 or np.isnan(dif[-1]) or np.isnan(dea[-1]) or np.isnan(dif[-2]):
            return {"buy": False, "stop": None}
        macd_ok = (dif[-1] > dea[-1]) or (dif[-1] > dif[-2])

        if closes[-1] > h1_val and macd_ok:
            return {"buy": True, "stop": float(lows[l2_idx]), "trigger": float(h1_val)}
        return {"buy": False, "stop": None}

    def _detect_third_buy(self, df: pd.DataFrame) -> dict[str, Any]:
        highs = df["high"].to_numpy(dtype="float64")
        lows = df["low"].to_numpy(dtype="float64")
        closes = df["close"].to_numpy(dtype="float64")
        if len(closes) < 80:
            return {"buy": False, "stop": None}

        dif, _, _ = self._macd(df)
        if np.isnan(dif[-1]):
            return {"buy": False, "stop": None}

        press_level = float(np.max(highs[-60:-15]))
        has_broken = bool(np.any(closes[-15:-3] > press_level * 1.05))
        current_low = float(np.min(lows[-3:]))
        retrace_ok = current_low > press_level
        macd_strong = dif[-1] > -0.5
        is_up = closes[-1] > closes[-2]

        if has_broken and retrace_ok and is_up and macd_strong:
            return {"buy": True, "stop": press_level}
        return {"buy": False, "stop": None}

    @staticmethod
    def _max_drawdown(equity: pd.Series) -> float:
        if equity.empty:
            return 0.0
        run_max = equity.cummax()
        dd = equity / run_max - 1.0
        return float(dd.min())

    def _load_benchmark(self, start_ts: pd.Timestamp, end_ts: pd.Timestamp) -> pd.DataFrame:
        bench_dir = self.base_dir / "data_base" / "benchmark"
        bench_dir.mkdir(parents=True, exist_ok=True)
        bench_path = bench_dir / "sh000300_daily.parquet"

        bench_df = pd.DataFrame()
        if bench_path.exists():
            try:
                bench_df = pd.read_parquet(bench_path)
            except Exception:
                bench_df = pd.DataFrame()

        if bench_df.empty:
            try:
                import akshare as ak  # lazy import to avoid hard dependency at module import time

                raw = ak.stock_zh_index_daily_em(symbol="sh000300")
                raw["date"] = pd.to_datetime(raw["date"], errors="coerce")
                bench_df = raw[["date", "close"]].dropna().sort_values("date").reset_index(drop=True)
                bench_df.to_parquet(bench_path, index=False, compression="snappy")
            except Exception:
                return pd.DataFrame()

        if "date" not in bench_df.columns or "close" not in bench_df.columns:
            return pd.DataFrame()

        bench_df["date"] = pd.to_datetime(bench_df["date"], errors="coerce")
        bench_df["close"] = pd.to_numeric(bench_df["close"], errors="coerce")
        bench_df = bench_df.dropna(subset=["date", "close"]).sort_values("date").reset_index(drop=True)
        return bench_df[(bench_df["date"] >= start_ts) & (bench_df["date"] <= end_ts)].copy()

    def run(
        self,
        start_date: str = "2019-01-01",
        end_date: str | None = None,
        initial_stage: str = "2nd",
    ) -> dict[str, Any]:
        df_all = self._load_daily()
        start_ts = pd.to_datetime(start_date, errors="coerce")
        if pd.isna(start_ts):
            raise ValueError(f"invalid start_date: {start_date}")
        end_ts = pd.to_datetime(end_date, errors="coerce") if end_date else df_all["timestamp"].max()
        if pd.isna(end_ts):
            raise ValueError(f"invalid end_date: {end_date}")
        if end_ts < start_ts:
            raise ValueError("end_date is earlier than start_date")

        # Keep full history before start_date as warmup bars so short date ranges can still run.
        # Actual trading still starts from the user's start_date.
        df_all = df_all[df_all["timestamp"] <= end_ts].copy().reset_index(drop=True)
        if df_all.empty:
            raise RuntimeError("no data before end_date")

        start_candidates = np.where(df_all["timestamp"].to_numpy(dtype="datetime64[ns]") >= np.datetime64(start_ts))[0]
        if len(start_candidates) == 0:
            raise RuntimeError("no bars within selected date range")
        first_trade_idx_full = int(start_candidates[0])

        warmup_bars = 320
        slice_start = max(0, first_trade_idx_full - warmup_bars)
        df = df_all.iloc[slice_start:].copy().reset_index(drop=True)

        local_trade_candidates = np.where(df["timestamp"].to_numpy(dtype="datetime64[ns]") >= np.datetime64(start_ts))[0]
        if len(local_trade_candidates) == 0:
            raise RuntimeError("no bars within selected date range after warmup slice")
        first_trade_idx = int(local_trade_candidates[0])
        loop_start_idx = max(301, first_trade_idx)
        if loop_start_idx >= len(df):
            raise RuntimeError("not enough bars to start backtest after warmup")

        cash = float(self.initial_cash)
        position: Position | None = None
        stop_price: float | None = None
        highest_price = 0.0
        stage = "3rd" if initial_stage == "3rd" else "2nd"

        trade_logs: list[dict[str, Any]] = []
        equity_logs: list[dict[str, Any]] = []

        # i is today's trade day open. Signals only use data up to i-1 (previous_date).
        for i in range(loop_start_idx, len(df)):
            trade_day = df.iloc[i]
            open_px = float(trade_day["open"])
            if open_px <= 0:
                continue
            signal_df = df.iloc[:i].copy()
            if len(signal_df) < 100:
                continue

            current_price = float(signal_df["close"].iloc[-1])  # previous close

            # 1) Sell management
            if position is not None:
                if current_price > highest_price:
                    highest_price = current_price
                    new_stop = highest_price * 0.92
                    if (stop_price is None) or (new_stop > stop_price):
                        stop_price = new_stop

                sold = False
                sell_reason = ""

                if (stop_price is not None) and (current_price < stop_price):
                    sell_reason = "trailing_stop"
                    sold = True
                elif stage == "3rd":
                    hold_days = int((trade_day["timestamp"] - position.init_time).days)
                    pnl = (current_price - position.avg_cost) / position.avg_cost if position.avg_cost > 0 else 0.0
                    if hold_days > 20 and pnl < 0.05:
                        sell_reason = "time_stop"
                        sold = True

                if sold:
                    sell_px = open_px
                    proceeds = position.shares * sell_px * (1.0 - self.sell_commission - self.stamp_duty)
                    cash += proceeds
                    pnl_cash = proceeds - position.shares * position.avg_cost * (1.0 + self.buy_commission)
                    pnl_pct = pnl_cash / (position.shares * position.avg_cost * (1.0 + self.buy_commission))
                    trade_logs.append(
                        {
                            "code": self.security,
                            "side": "SELL",
                            "signal_date": trade_day["timestamp"],
                            "trade_date": trade_day["timestamp"],
                            "price": sell_px,
                            "shares": position.shares,
                            "reason": sell_reason,
                            "stage_before_sell": stage,
                            "entry_date": position.init_time,
                            "entry_price": position.avg_cost,
                            "pnl": pnl_cash,
                            "pnl_pct": pnl_pct,
                        }
                    )
                    if stage == "2nd":
                        stage = "3rd"
                    position = None
                    stop_price = None
                    highest_price = 0.0

            # 2) Buy management
            if position is None:
                sig: dict[str, Any] = {"buy": False, "stop": None}
                if stage == "2nd":
                    sig = self._detect_second_buy(signal_df)
                elif stage == "3rd":
                    sig = self._detect_third_buy(signal_df)

                if sig.get("buy", False):
                    buy_px = open_px
                    unit_cost = buy_px * (1.0 + self.buy_commission)
                    shares = int(cash // unit_cost)
                    shares = (shares // 100) * 100
                    if shares > 0:
                        cost = shares * unit_cost
                        cash -= cost
                        position = Position(
                            shares=shares,
                            init_time=pd.to_datetime(trade_day["timestamp"]),
                            avg_cost=buy_px,
                        )
                        stop_raw = sig.get("stop")
                        if stage == "2nd":
                            stop_price = float(stop_raw) if stop_raw is not None else None
                        else:
                            stop_price = float(stop_raw) * 0.98 if stop_raw is not None else None
                        highest_price = current_price
                        trade_logs.append(
                            {
                                "code": self.security,
                                "side": "BUY",
                                "signal_date": trade_day["timestamp"],
                                "trade_date": trade_day["timestamp"],
                                "price": buy_px,
                                "shares": shares,
                                "reason": "second_buy" if stage == "2nd" else "third_buy",
                                "stage": stage,
                                "stop_price_init": stop_price,
                            }
                        )

            market_value = 0.0
            if position is not None:
                market_value = position.shares * float(trade_day["close"])
            equity = cash + market_value
            equity_logs.append(
                {
                    "timestamp": trade_day["timestamp"],
                    "cash": cash,
                    "market_value": market_value,
                    "equity": equity,
                    "stage": stage,
                    "in_position": int(position is not None),
                    "stop_price": stop_price if stop_price is not None else np.nan,
                }
            )

        if position is not None and equity_logs:
            last_day = df.iloc[-1]
            px = float(last_day["close"])
            proceeds = position.shares * px * (1.0 - self.sell_commission - self.stamp_duty)
            cash += proceeds
            pnl_cash = proceeds - position.shares * position.avg_cost * (1.0 + self.buy_commission)
            pnl_pct = pnl_cash / (position.shares * position.avg_cost * (1.0 + self.buy_commission))
            trade_logs.append(
                {
                    "code": self.security,
                    "side": "SELL",
                    "signal_date": last_day["timestamp"],
                    "trade_date": last_day["timestamp"],
                    "price": px,
                    "shares": position.shares,
                    "reason": "force_close_end",
                    "stage_before_sell": stage,
                    "entry_date": position.init_time,
                    "entry_price": position.avg_cost,
                    "pnl": pnl_cash,
                    "pnl_pct": pnl_pct,
                }
            )
            equity_logs.append(
                {
                    "timestamp": last_day["timestamp"],
                    "cash": cash,
                    "market_value": 0.0,
                    "equity": cash,
                    "stage": stage,
                    "in_position": 0,
                    "stop_price": np.nan,
                }
            )

        equity_df = pd.DataFrame(equity_logs).drop_duplicates(subset=["timestamp"], keep="last")
        equity_df = equity_df.sort_values("timestamp").reset_index(drop=True)
        trade_df = pd.DataFrame(trade_logs)
        if not trade_df.empty:
            trade_df["trade_date"] = pd.to_datetime(trade_df["trade_date"], errors="coerce")
            trade_df["signal_date"] = pd.to_datetime(trade_df["signal_date"], errors="coerce")

        bench_df = self._load_benchmark(
            start_ts=pd.to_datetime(equity_df["timestamp"].min()).normalize(),
            end_ts=pd.to_datetime(equity_df["timestamp"].max()).normalize(),
        )
        benchmark_return = 0.0
        if not bench_df.empty:
            bench_df["date"] = pd.to_datetime(bench_df["date"], errors="coerce").dt.normalize()
            bench_df = bench_df.drop_duplicates(subset=["date"], keep="last").set_index("date")
            eq_dates = equity_df["timestamp"].dt.normalize()
            bench_close = bench_df["close"].reindex(eq_dates).ffill().to_numpy(dtype="float64")
            if len(bench_close) == len(equity_df) and np.isfinite(bench_close[0]) and bench_close[0] > 0:
                bench_curve = bench_close / bench_close[0]
                equity_df["benchmark_curve"] = bench_curve
                equity_df["benchmark_equity"] = bench_curve * self.initial_cash
                benchmark_return = float(bench_curve[-1] - 1.0)
            else:
                equity_df["benchmark_curve"] = np.nan
                equity_df["benchmark_equity"] = np.nan
        else:
            equity_df["benchmark_curve"] = np.nan
            equity_df["benchmark_equity"] = np.nan

        total_return = float(equity_df["equity"].iloc[-1] / self.initial_cash - 1.0) if not equity_df.empty else 0.0
        max_dd = self._max_drawdown(equity_df["equity"]) if not equity_df.empty else 0.0
        closed = trade_df[trade_df["side"] == "SELL"].copy() if not trade_df.empty else pd.DataFrame()
        wins = int((pd.to_numeric(closed.get("pnl", 0), errors="coerce") > 0).sum()) if not closed.empty else 0
        total_closed = int(len(closed))
        win_rate = float(wins / total_closed) if total_closed > 0 else 0.0

        metrics = {
            "security": self.security,
            "initial_cash": self.initial_cash,
            "final_equity": float(equity_df["equity"].iloc[-1]) if not equity_df.empty else self.initial_cash,
            "total_return": total_return,
            "benchmark_return": benchmark_return,
            "excess_return": total_return - benchmark_return,
            "max_drawdown": max_dd,
            "win_rate": win_rate,
            "total_closed_trades": total_closed,
            "wins": wins,
            "start_time": str(equity_df["timestamp"].iloc[0]) if not equity_df.empty else "",
            "end_time": str(equity_df["timestamp"].iloc[-1]) if not equity_df.empty else "",
            "final_stage": stage,
        }

        equity_path = self.results_dir / f"jq_style_{self.security}_equity_curve.csv"
        trade_path = self.results_dir / f"jq_style_{self.security}_trade_log.csv"
        metrics_path = self.results_dir / f"jq_style_{self.security}_metrics.csv"
        equity_df.to_csv(equity_path, index=False, encoding="utf-8-sig")
        trade_df.to_csv(trade_path, index=False, encoding="utf-8-sig")
        pd.DataFrame([metrics]).to_csv(metrics_path, index=False, encoding="utf-8-sig")
        return metrics


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Backtest the provided JQ-style single-symbol strategy")
    parser.add_argument("--base-dir", default=r"E:\a_shujuhuice", help="project root directory")
    parser.add_argument("--security", default="300750", help="stock code, e.g. 300750")
    parser.add_argument("--start-date", default="2019-01-01", help="backtest start date")
    parser.add_argument("--end-date", default=None, help="backtest end date")
    parser.add_argument("--initial-stage", default="2nd", choices=["2nd", "3rd"], help="initial stage")
    parser.add_argument("--initial-cash", type=float, default=100000.0, help="initial capital")
    parser.add_argument("--buy-commission", type=float, default=0.0002, help="buy commission")
    parser.add_argument("--sell-commission", type=float, default=0.0002, help="sell commission")
    parser.add_argument("--stamp-duty", type=float, default=0.001, help="stamp duty")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    bt = JQStyleBacktester(
        base_dir=args.base_dir,
        security=args.security,
        initial_cash=args.initial_cash,
        buy_commission=args.buy_commission,
        sell_commission=args.sell_commission,
        stamp_duty=args.stamp_duty,
    )
    metrics = bt.run(
        start_date=args.start_date,
        end_date=args.end_date,
        initial_stage=args.initial_stage,
    )
    print(pd.DataFrame([metrics]).to_string(index=False))


if __name__ == "__main__":
    main()
