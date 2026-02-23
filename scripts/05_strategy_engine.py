from __future__ import annotations

import argparse
import ast
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import _vendor_bootstrap  # noqa: F401
import numpy as np
import pandas as pd
import yaml


@dataclass
class Position:
    code: str
    shares: int
    entry_time: pd.Timestamp
    entry_price: float
    entry_cost: float
    bars_held: int = 0
    last_price: float = 0.0


@dataclass
class Order:
    code: str
    side: str  # BUY / SELL
    signal_time: pd.Timestamp
    exec_time: pd.Timestamp
    reason: str
    rank: int | None = None


class ExpressionEvaluator:
    SAFE_NODE_TYPES = (
        ast.Expression,
        ast.BoolOp,
        ast.BinOp,
        ast.UnaryOp,
        ast.Compare,
        ast.Call,
        ast.Attribute,
        ast.Subscript,
        ast.Slice,
        ast.Tuple,
        ast.List,
        ast.IfExp,
        ast.Name,
        ast.Load,
        ast.Constant,
        ast.And,
        ast.Or,
        ast.Not,
        ast.Add,
        ast.Sub,
        ast.Mult,
        ast.Div,
        ast.Mod,
        ast.Pow,
        ast.FloorDiv,
        ast.USub,
        ast.UAdd,
        ast.Eq,
        ast.NotEq,
        ast.Gt,
        ast.GtE,
        ast.Lt,
        ast.LtE,
    )

    def __init__(self, expr: str) -> None:
        self.expr = (expr or "").strip()
        self._code: Any = None
        if self.expr:
            tree = ast.parse(self.expr, mode="eval")
            for node in ast.walk(tree):
                if not isinstance(node, self.SAFE_NODE_TYPES):
                    raise ValueError(f"unsupported expression node: {type(node).__name__}")
            self._code = compile(tree, "<strategy_expr>", "eval")

    def evaluate(self, context: dict[str, Any], helpers: dict[str, Any]) -> bool:
        if not self._code:
            return False
        env = dict(helpers)
        env.update(context)
        try:
            return bool(eval(self._code, {"__builtins__": {}}, env))
        except Exception:
            return False


class StrategyEngine:
    def __init__(self, base_dir: str | Path, config_path: str | Path) -> None:
        self.base_dir = Path(base_dir)
        self.config_path = self._resolve_path(config_path)
        self.results_dir = self.base_dir / "results"
        self.data_base_dir = self.base_dir / "data_base"
        macd_kdj_dir = self.base_dir / "factor_lib" / "macd_kdj"
        self.factor_dir = macd_kdj_dir if macd_kdj_dir.exists() else (self.base_dir / "factor_lib")

        self.results_dir.mkdir(parents=True, exist_ok=True)
        self._load_config()
        self.helpers = self._build_helpers()

    def _resolve_path(self, value: str | Path) -> Path:
        path = Path(value)
        if path.is_absolute():
            return path
        return self.base_dir / path

    def _load_config(self) -> None:
        if not self.config_path.exists():
            raise FileNotFoundError(f"strategy config not found: {self.config_path}")
        cfg = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}

        self.engine_cfg = cfg.get("engine", {})
        self.conditions_cfg = cfg.get("conditions", {})
        self.risk_cfg = cfg.get("risk", {})
        self.ranking_cfg = cfg.get("ranking", {})
        self.exec_cfg = cfg.get("execution", {})
        self.analysis_cfg = cfg.get("analysis", {})

        self.initial_cash = float(self.engine_cfg.get("initial_cash", 100000.0))
        self.buy_commission = float(self.engine_cfg.get("buy_commission", 0.0002))
        self.sell_commission = float(self.engine_cfg.get("sell_commission", 0.0002))
        self.stamp_duty = float(self.engine_cfg.get("stamp_duty", 0.001))
        self.slippage_bps = float(self.engine_cfg.get("slippage_bps", 0.0))
        self.lot_size = int(self.engine_cfg.get("lot_size", 100))
        self.max_positions = int(self.engine_cfg.get("max_positions", 1))
        self.buy_mode = str(self.engine_cfg.get("buy_mode", "pick_rank_only"))
        self.per_trade_cash_pct = float(self.engine_cfg.get("per_trade_cash_pct", 0.95))
        self.top_k = int(self.engine_cfg.get("top_k", 5))
        self.pick_rank = int(self.engine_cfg.get("pick_rank", 1))
        self.rebalance_times = {str(t) for t in self.engine_cfg.get("rebalance_times", [])}
        self.sell_check_mode = str(self.engine_cfg.get("sell_check", "every_bar"))
        self.force_close_at_end = bool(self.engine_cfg.get("force_close_at_end", True))

        self.use_manifest = bool(self.engine_cfg.get("use_manifest", True))
        self.rebuild_manifest_default = bool(self.engine_cfg.get("rebuild_manifest", False))
        self.manifest_path = self._resolve_path(self.engine_cfg.get("manifest_path", "results/factor_manifest.csv"))
        self.blacklist_path = self._resolve_path(
            self.engine_cfg.get("blacklist_file", "results/blacklist_codes.txt")
        )
        self.max_codes = self.engine_cfg.get("max_codes")
        self.max_codes = int(self.max_codes) if self.max_codes is not None else None

        self.benchmark_symbol = str(self.engine_cfg.get("benchmark_symbol", "sh000300"))
        self.benchmark_name = str(self.engine_cfg.get("benchmark_name", "Benchmark"))

        self.buy_expr = ExpressionEvaluator(str(self.conditions_cfg.get("buy", "")))
        self.sell_expr = ExpressionEvaluator(str(self.conditions_cfg.get("sell", "")))

        self.stop_loss_pct = self.risk_cfg.get("stop_loss_pct")
        self.stop_loss_pct = float(self.stop_loss_pct) if self.stop_loss_pct is not None else None
        self.take_profit_pct = self.risk_cfg.get("take_profit_pct")
        self.take_profit_pct = float(self.take_profit_pct) if self.take_profit_pct is not None else None
        self.max_hold_bars = self.risk_cfg.get("max_hold_bars")
        self.max_hold_bars = int(self.max_hold_bars) if self.max_hold_bars is not None else None

        self.ranking_fields = self.ranking_cfg.get("fields", [])
        if not isinstance(self.ranking_fields, list):
            self.ranking_fields = []

        self.check_tradable = bool(self.exec_cfg.get("check_tradable", True))
        self.block_buy_on_limit_up = bool(self.exec_cfg.get("block_buy_on_limit_up", True))
        self.block_sell_on_limit_down = bool(self.exec_cfg.get("block_sell_on_limit_down", False))
        self.limit_up_pct = float(self.exec_cfg.get("limit_up_pct", 9.8))
        self.limit_down_pct = float(self.exec_cfg.get("limit_down_pct", -9.8))

        self.plot_enabled = bool(self.analysis_cfg.get("plot", True))
        self.segment_cfg = self.analysis_cfg.get("segments", [])
        if not isinstance(self.segment_cfg, list):
            self.segment_cfg = []

    @staticmethod
    def _build_helpers() -> dict[str, Any]:
        def _is_nan(x: Any) -> bool:
            return bool(pd.isna(x))

        def _nz(x: Any, fallback: float = 0.0) -> float:
            if pd.isna(x):
                return float(fallback)
            return float(x)

        def _between(x: Any, left: float, right: float) -> bool:
            if pd.isna(x):
                return False
            xv = float(x)
            return float(left) <= xv <= float(right)

        def _cross_up(curr_a: Any, curr_b: Any, prev_a: Any, prev_b: Any) -> bool:
            if any(pd.isna(v) for v in [curr_a, curr_b, prev_a, prev_b]):
                return False
            return float(curr_a) > float(curr_b) and float(prev_a) <= float(prev_b)

        def _cross_down(curr_a: Any, curr_b: Any, prev_a: Any, prev_b: Any) -> bool:
            if any(pd.isna(v) for v in [curr_a, curr_b, prev_a, prev_b]):
                return False
            return float(curr_a) < float(curr_b) and float(prev_a) >= float(prev_b)

        return {
            "abs": abs,
            "min": min,
            "max": max,
            "round": round,
            "isnan": _is_nan,
            "nz": _nz,
            "between": _between,
            "cross_up": _cross_up,
            "cross_down": _cross_down,
            "math": math,
            "np": np,
        }

    def _load_blacklist(self) -> set[str]:
        if not self.blacklist_path.exists():
            return set()
        codes = set()
        for line in self.blacklist_path.read_text(encoding="utf-8").splitlines():
            code = line.strip()
            if not code:
                continue
            digits = "".join(ch for ch in code if ch.isdigit())
            if digits:
                codes.add(digits.zfill(6))
        return codes

    def _build_manifest(self) -> pd.DataFrame:
        rows: list[dict[str, Any]] = []
        files = sorted(self.factor_dir.glob("*.parquet"))
        total = len(files)
        for idx, fp in enumerate(files, start=1):
            code = fp.stem.zfill(6)
            try:
                ts_df = pd.read_parquet(fp, columns=["timestamp"])
                ts = pd.to_datetime(ts_df["timestamp"], errors="coerce").dropna().sort_values()
                if ts.empty:
                    continue
                rows.append(
                    {
                        "code": code,
                        "path": str(fp),
                        "rows": int(len(ts)),
                        "start_ts": ts.iloc[0],
                        "end_ts": ts.iloc[-1],
                        "file_size": int(fp.stat().st_size),
                    }
                )
            except Exception:
                continue
            if idx % 500 == 0 or idx == total:
                print(f"[manifest] {idx}/{total}")

        manifest_df = pd.DataFrame(rows)
        if not manifest_df.empty:
            manifest_df = manifest_df.sort_values("code").reset_index(drop=True)
            manifest_df.to_csv(self.manifest_path, index=False, encoding="utf-8-sig")
        return manifest_df

    def _load_manifest(self, rebuild_manifest: bool) -> pd.DataFrame:
        do_rebuild = rebuild_manifest or self.rebuild_manifest_default
        if do_rebuild or (not self.manifest_path.exists()):
            return self._build_manifest()
        try:
            df = pd.read_csv(self.manifest_path)
            if df.empty:
                return self._build_manifest()
            return df
        except Exception:
            return self._build_manifest()

    def _candidate_codes(self, start_ts: pd.Timestamp, end_ts: pd.Timestamp, rebuild_manifest: bool) -> list[str]:
        blacklist = self._load_blacklist()
        if self.use_manifest:
            manifest_df = self._load_manifest(rebuild_manifest=rebuild_manifest)
            if manifest_df.empty:
                return []
            manifest_df["start_ts"] = pd.to_datetime(manifest_df["start_ts"], errors="coerce")
            manifest_df["end_ts"] = pd.to_datetime(manifest_df["end_ts"], errors="coerce")
            manifest_df = manifest_df.dropna(subset=["start_ts", "end_ts"])
            overlap = (manifest_df["start_ts"] <= end_ts) & (manifest_df["end_ts"] >= start_ts)
            codes = manifest_df.loc[overlap, "code"].astype(str).str.zfill(6).tolist()
        else:
            codes = [p.stem.zfill(6) for p in sorted(self.factor_dir.glob("*.parquet"))]

        if blacklist:
            codes = [c for c in codes if c not in blacklist]
        if self.max_codes is not None:
            codes = codes[: self.max_codes]
        return codes

    @staticmethod
    def _to_float32(df: pd.DataFrame) -> pd.DataFrame:
        for col in df.columns:
            if col == "timestamp":
                continue
            if pd.api.types.is_float_dtype(df[col]):
                df[col] = df[col].astype("float32")
            elif pd.api.types.is_integer_dtype(df[col]):
                continue
            elif pd.api.types.is_object_dtype(df[col]):
                converted = pd.to_numeric(df[col], errors="coerce")
                if converted.notna().sum() > 0:
                    df[col] = converted.astype("float32")
        return df

    def _load_code_frame(self, code: str, start_ts: pd.Timestamp, end_ts: pd.Timestamp) -> pd.DataFrame:
        fp = self.factor_dir / f"{code}.parquet"
        if not fp.exists():
            return pd.DataFrame()
        try:
            df = pd.read_parquet(fp)
        except Exception:
            return pd.DataFrame()
        if df.empty or "timestamp" not in df.columns:
            return pd.DataFrame()

        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
        df = df.dropna(subset=["timestamp"]).sort_values("timestamp").drop_duplicates(subset=["timestamp"], keep="last")
        if df.empty:
            return pd.DataFrame()

        df = df[(df["timestamp"] >= start_ts) & (df["timestamp"] <= end_ts)].copy()
        if df.empty:
            return pd.DataFrame()

        df = self._to_float32(df)
        if "open" not in df.columns or "close" not in df.columns:
            return pd.DataFrame()
        df = df.dropna(subset=["open", "close"])
        if df.empty:
            return pd.DataFrame()

        df["next_timestamp"] = df["timestamp"].shift(-1)
        return df.set_index("timestamp")

    @staticmethod
    def _max_drawdown(equity_series: pd.Series) -> float:
        if equity_series.empty:
            return 0.0
        running_max = equity_series.cummax()
        dd = equity_series / running_max - 1.0
        return float(dd.min())

    @staticmethod
    def _get_next_exec_time(row: pd.Series) -> pd.Timestamp | None:
        nxt = row.get("next_timestamp")
        if pd.isna(nxt):
            return None
        return pd.to_datetime(nxt, errors="coerce")

    def _is_tradable(self, row: pd.Series, side: str) -> bool:
        if not self.check_tradable:
            return True
        open_px = pd.to_numeric(row.get("open"), errors="coerce")
        close_px = pd.to_numeric(row.get("close"), errors="coerce")
        volume = pd.to_numeric(row.get("volume", np.nan), errors="coerce")
        if pd.isna(open_px) or pd.isna(close_px) or open_px <= 0 or close_px <= 0:
            return False
        if not pd.isna(volume) and volume <= 0:
            return False

        pct_chg = pd.to_numeric(row.get("pct_chg", np.nan), errors="coerce")
        if side == "BUY" and self.block_buy_on_limit_up and (not pd.isna(pct_chg)):
            if float(pct_chg) >= self.limit_up_pct:
                return False
        if side == "SELL" and self.block_sell_on_limit_down and (not pd.isna(pct_chg)):
            if float(pct_chg) <= self.limit_down_pct:
                return False
        return True

    def _load_benchmark(self, start_date: pd.Timestamp, end_date: pd.Timestamp) -> pd.DataFrame:
        bench_dir = self.data_base_dir / "benchmark"
        bench_dir.mkdir(parents=True, exist_ok=True)
        bench_path = bench_dir / f"{self.benchmark_symbol}_daily.parquet"

        bench_df = pd.DataFrame()
        if bench_path.exists():
            try:
                bench_df = pd.read_parquet(bench_path)
            except Exception:
                bench_df = pd.DataFrame()

        if bench_df.empty:
            try:
                import akshare as ak  # lazy import to keep runtime usable when akshare is unavailable

                raw = ak.stock_zh_index_daily_em(symbol=self.benchmark_symbol)
                raw["date"] = pd.to_datetime(raw["date"], errors="coerce")
                bench_df = raw[["date", "close"]].dropna().sort_values("date").reset_index(drop=True)
                bench_df.to_parquet(bench_path, index=False, compression="snappy")
            except Exception:
                return pd.DataFrame()

        if "date" not in bench_df.columns:
            return pd.DataFrame()
        bench_df["date"] = pd.to_datetime(bench_df["date"], errors="coerce")
        bench_df["close"] = pd.to_numeric(bench_df["close"], errors="coerce")
        bench_df = bench_df.dropna(subset=["date", "close"]).sort_values("date").reset_index(drop=True)
        if bench_df.empty:
            return pd.DataFrame()

        left = start_date.normalize() - pd.Timedelta(days=7)
        right = end_date.normalize() + pd.Timedelta(days=7)
        return bench_df[(bench_df["date"] >= left) & (bench_df["date"] <= right)].copy()

    def _compute_segment_metrics(
        self,
        equity_df: pd.DataFrame,
        trade_df: pd.DataFrame,
    ) -> pd.DataFrame:
        if not self.segment_cfg:
            return pd.DataFrame()

        rows: list[dict[str, Any]] = []
        for seg in self.segment_cfg:
            name = str(seg.get("name", "segment"))
            seg_start = pd.to_datetime(seg.get("start"), errors="coerce")
            seg_end = pd.to_datetime(seg.get("end"), errors="coerce")
            if pd.isna(seg_start) or pd.isna(seg_end):
                continue

            cut = equity_df[(equity_df["timestamp"] >= seg_start) & (equity_df["timestamp"] <= seg_end)].copy()
            if cut.empty:
                rows.append(
                    {
                        "segment": name,
                        "start": seg_start,
                        "end": seg_end,
                        "bars": 0,
                        "strategy_return": 0.0,
                        "benchmark_return": 0.0,
                        "excess_return": 0.0,
                        "max_drawdown": 0.0,
                        "total_closed_trades": 0,
                        "wins": 0,
                        "win_rate": 0.0,
                    }
                )
                continue

            eq0 = float(cut["equity"].iloc[0])
            eq1 = float(cut["equity"].iloc[-1])
            strategy_return = (eq1 / eq0 - 1.0) if eq0 > 0 else 0.0

            if "benchmark_curve" in cut.columns and cut["benchmark_curve"].notna().any():
                b0 = float(cut["benchmark_curve"].dropna().iloc[0])
                b1 = float(cut["benchmark_curve"].dropna().iloc[-1])
                benchmark_return = (b1 / b0 - 1.0) if b0 > 0 else 0.0
            else:
                benchmark_return = 0.0

            max_dd = self._max_drawdown(cut["equity"])
            seg_trades = pd.DataFrame()
            if not trade_df.empty and "trade_time" in trade_df.columns and "side" in trade_df.columns:
                seg_trades = trade_df[
                    (trade_df["side"] == "SELL")
                    & (trade_df["trade_time"] >= seg_start)
                    & (trade_df["trade_time"] <= seg_end)
                ]
            total_closed = int(len(seg_trades))
            wins = int((pd.to_numeric(seg_trades.get("pnl", 0), errors="coerce") > 0).sum()) if total_closed else 0
            win_rate = float(wins / total_closed) if total_closed > 0 else 0.0

            rows.append(
                {
                    "segment": name,
                    "start": seg_start,
                    "end": seg_end,
                    "bars": int(len(cut)),
                    "strategy_return": float(strategy_return),
                    "benchmark_return": float(benchmark_return),
                    "excess_return": float(strategy_return - benchmark_return),
                    "max_drawdown": float(max_dd),
                    "total_closed_trades": total_closed,
                    "wins": wins,
                    "win_rate": float(win_rate),
                }
            )
        return pd.DataFrame(rows)

    def _plot_outputs(self, equity_df: pd.DataFrame) -> None:
        if equity_df.empty:
            return
        try:
            mpl_dir = self.base_dir / ".mplconfig"
            mpl_dir.mkdir(parents=True, exist_ok=True)
            os.environ["MPLCONFIGDIR"] = str(mpl_dir)
            import matplotlib.pyplot as plt

            fig1 = plt.figure(figsize=(12, 5))
            ax1 = fig1.add_subplot(111)
            ax1.plot(equity_df["timestamp"], equity_df["equity"], label="Strategy", linewidth=1.6)
            if "benchmark_equity" in equity_df.columns and equity_df["benchmark_equity"].notna().any():
                ax1.plot(
                    equity_df["timestamp"],
                    equity_df["benchmark_equity"],
                    label=self.benchmark_name,
                    linewidth=1.2,
                    alpha=0.9,
                )
            ax1.set_title("Strategy vs Benchmark Equity")
            ax1.legend()
            ax1.grid(alpha=0.25)
            fig1.tight_layout()
            fig1.savefig(self.results_dir / "strategy_equity_vs_benchmark.png", dpi=140)
            plt.close(fig1)

            run_max = equity_df["equity"].cummax()
            drawdown = equity_df["equity"] / run_max - 1.0
            fig2 = plt.figure(figsize=(12, 3.8))
            ax2 = fig2.add_subplot(111)
            ax2.fill_between(equity_df["timestamp"], drawdown, 0, alpha=0.35)
            ax2.plot(equity_df["timestamp"], drawdown, linewidth=0.8)
            ax2.set_title("Strategy Drawdown")
            ax2.grid(alpha=0.25)
            fig2.tight_layout()
            fig2.savefig(self.results_dir / "strategy_drawdown.png", dpi=140)
            plt.close(fig2)
        except Exception as exc:
            print(f"[plot] skipped: {exc}")

    def run(self, start_date: str | None, end_date: str | None, rebuild_manifest: bool) -> dict[str, float]:
        start_ts = pd.to_datetime(start_date, errors="coerce") if start_date else pd.NaT
        end_ts = pd.to_datetime(end_date, errors="coerce") if end_date else pd.NaT
        if pd.isna(start_ts) or pd.isna(end_ts):
            mf = self._load_manifest(rebuild_manifest=rebuild_manifest)
            if mf.empty:
                raise RuntimeError("factor manifest is empty")
            mf["start_ts"] = pd.to_datetime(mf["start_ts"], errors="coerce")
            mf["end_ts"] = pd.to_datetime(mf["end_ts"], errors="coerce")
            if pd.isna(start_ts):
                start_ts = mf["start_ts"].min()
            if pd.isna(end_ts):
                end_ts = mf["end_ts"].max()
        if pd.isna(start_ts) or pd.isna(end_ts) or start_ts >= end_ts:
            raise ValueError("invalid backtest time range")

        codes = self._candidate_codes(start_ts=start_ts, end_ts=end_ts, rebuild_manifest=rebuild_manifest)
        if not codes:
            raise RuntimeError("no candidate codes available")

        data_map: dict[str, pd.DataFrame] = {}
        timeline_set: set[pd.Timestamp] = set()
        total = len(codes)
        for idx, code in enumerate(codes, start=1):
            df = self._load_code_frame(code=code, start_ts=start_ts, end_ts=end_ts)
            if df.empty:
                continue
            data_map[code] = df
            timeline_set.update(df.index.tolist())
            if idx % 400 == 0 or idx == total:
                print(f"[load] {idx}/{total}, loaded={len(data_map)}")
        if not data_map:
            raise RuntimeError("no factor data loaded for current date range")

        timeline = sorted(t for t in timeline_set if (t >= start_ts and t <= end_ts))
        if not timeline:
            raise RuntimeError("timeline is empty after loading factor data")

        positions: dict[str, Position] = {}
        pending_orders: dict[pd.Timestamp, list[Order]] = {}
        cash = float(self.initial_cash)

        trade_logs: list[dict[str, Any]] = []
        pick_logs: list[dict[str, Any]] = []
        equity_logs: list[dict[str, Any]] = []

        def _schedule(order: Order) -> None:
            pending_orders.setdefault(order.exec_time, []).append(order)

        for ts in timeline:
            queue = pending_orders.pop(ts, [])
            for od in queue:
                df = data_map.get(od.code)
                if df is None or ts not in df.index:
                    continue
                row = df.loc[ts]

                if not self._is_tradable(row=row, side=od.side):
                    continue
                open_px = float(pd.to_numeric(row.get("open"), errors="coerce"))
                if open_px <= 0:
                    continue

                if od.side == "BUY":
                    if od.code in positions:
                        continue
                    if len(positions) >= self.max_positions:
                        continue
                    buy_px = open_px * (1.0 + self.slippage_bps / 10000.0)
                    per_budget = cash * self.per_trade_cash_pct
                    unit_cost = buy_px * (1.0 + self.buy_commission)
                    lot = max(self.lot_size, 1)
                    shares = int(per_budget // unit_cost)
                    shares = (shares // lot) * lot
                    if shares <= 0:
                        continue
                    total_cost = shares * unit_cost
                    if total_cost > cash:
                        continue
                    cash -= total_cost
                    positions[od.code] = Position(
                        code=od.code,
                        shares=shares,
                        entry_time=ts,
                        entry_price=buy_px,
                        entry_cost=total_cost,
                        bars_held=0,
                        last_price=float(pd.to_numeric(row.get("close"), errors="coerce")),
                    )
                    trade_logs.append(
                        {
                            "code": od.code,
                            "side": "BUY",
                            "signal_time": od.signal_time,
                            "trade_time": ts,
                            "price": buy_px,
                            "shares": shares,
                            "cash_after": cash,
                            "reason": od.reason,
                            "rank": od.rank,
                        }
                    )
                else:
                    pos = positions.get(od.code)
                    if pos is None:
                        continue
                    sell_px = open_px * (1.0 - self.slippage_bps / 10000.0)
                    proceeds = pos.shares * sell_px * (1.0 - self.sell_commission - self.stamp_duty)
                    cash += proceeds
                    pnl = proceeds - pos.entry_cost
                    pnl_pct = pnl / pos.entry_cost if pos.entry_cost > 0 else 0.0
                    trade_logs.append(
                        {
                            "code": od.code,
                            "side": "SELL",
                            "signal_time": od.signal_time,
                            "trade_time": ts,
                            "price": sell_px,
                            "shares": pos.shares,
                            "cash_after": cash,
                            "reason": od.reason,
                            "entry_time": pos.entry_time,
                            "entry_price": pos.entry_price,
                            "entry_cost": pos.entry_cost,
                            "exit_proceeds": proceeds,
                            "pnl": pnl,
                            "pnl_pct": pnl_pct,
                            "holding_bars": pos.bars_held,
                        }
                    )
                    del positions[od.code]

            for code, pos in list(positions.items()):
                df = data_map.get(code)
                if df is None or ts not in df.index:
                    continue
                row = df.loc[ts]
                close_px = pd.to_numeric(row.get("close"), errors="coerce")
                if not pd.isna(close_px) and float(close_px) > 0:
                    pos.last_price = float(close_px)
                pos.bars_held += 1

            sell_check_now = self.sell_check_mode == "every_bar" or ts.strftime("%H:%M:%S") in self.rebalance_times
            queued_sell_codes = {
                od.code for arr in pending_orders.values() for od in arr if od.side == "SELL"
            }
            for code, pos in list(positions.items()):
                df = data_map.get(code)
                if df is None or ts not in df.index:
                    continue
                row = df.loc[ts]
                close_px = float(pd.to_numeric(row.get("close"), errors="coerce"))
                if close_px <= 0:
                    continue

                holding_ret = close_px / pos.entry_price - 1.0
                context = row.to_dict()
                context.update(
                    {
                        "entry_price": pos.entry_price,
                        "bars_held": pos.bars_held,
                        "holding_return": holding_ret,
                    }
                )

                reason = None
                if (self.stop_loss_pct is not None) and (holding_ret <= -self.stop_loss_pct):
                    reason = "stop_loss"
                elif (self.take_profit_pct is not None) and (holding_ret >= self.take_profit_pct):
                    reason = "take_profit"
                elif (self.max_hold_bars is not None) and (pos.bars_held >= self.max_hold_bars):
                    reason = "max_hold"
                elif sell_check_now and self.sell_expr.evaluate(context=context, helpers=self.helpers):
                    reason = "sell_condition"

                if reason and code not in queued_sell_codes:
                    next_ts = self._get_next_exec_time(row=row)
                    if next_ts is not None:
                        _schedule(
                            Order(
                                code=code,
                                side="SELL",
                                signal_time=ts,
                                exec_time=next_ts,
                                reason=reason,
                            )
                        )

            if ts.strftime("%H:%M:%S") in self.rebalance_times:
                queued_buy_codes = {
                    od.code for arr in pending_orders.values() for od in arr if od.side == "BUY"
                }
                free_slots = self.max_positions - len(positions) - len(queued_buy_codes)
                if free_slots > 0:
                    candidate_rows: list[dict[str, Any]] = []
                    for code, df in data_map.items():
                        if code in positions or code in queued_buy_codes:
                            continue
                        if ts not in df.index:
                            continue
                        row = df.loc[ts]
                        ctx = row.to_dict()
                        if not self.buy_expr.evaluate(context=ctx, helpers=self.helpers):
                            continue
                        next_ts = self._get_next_exec_time(row=row)
                        if next_ts is None:
                            continue

                        rec: dict[str, Any] = {"code": code, "next_ts": next_ts}
                        for rf in self.ranking_fields:
                            field = str(rf.get("field", "")).strip()
                            if not field:
                                continue
                            rec[field] = pd.to_numeric(row.get(field, np.nan), errors="coerce")
                        candidate_rows.append(rec)

                    if candidate_rows:
                        cand_df = pd.DataFrame(candidate_rows)
                        sort_cols: list[str] = []
                        asc_list: list[bool] = []
                        for rf in self.ranking_fields:
                            field = str(rf.get("field", "")).strip()
                            if not field or field not in cand_df.columns:
                                continue
                            sort_cols.append(field)
                            asc_list.append(bool(rf.get("ascending", False)))
                        sort_cols.append("code")
                        asc_list.append(True)
                        for col in sort_cols:
                            if col in cand_df.columns and col != "code":
                                cand_df[col] = pd.to_numeric(cand_df[col], errors="coerce")
                        cand_df = cand_df.sort_values(sort_cols, ascending=asc_list, na_position="last").reset_index(drop=True)
                        cand_df["rank"] = np.arange(1, len(cand_df) + 1, dtype="int32")

                        if self.buy_mode == "pick_rank_only":
                            idx = max(self.pick_rank - 1, 0)
                            selected = cand_df.iloc[[idx]].copy() if idx < len(cand_df) else pd.DataFrame()
                        else:
                            take_n = min(free_slots, self.top_k, len(cand_df))
                            selected = cand_df.head(take_n).copy()

                        selected_codes = set(selected["code"].tolist()) if not selected.empty else set()
                        for _, row in cand_df.iterrows():
                            pick_logs.append(
                                {
                                    "timestamp": ts,
                                    "code": row["code"],
                                    "rank": int(row["rank"]),
                                    "selected": int(row["code"] in selected_codes),
                                }
                            )
                        for _, row in selected.iterrows():
                            _schedule(
                                Order(
                                    code=str(row["code"]),
                                    side="BUY",
                                    signal_time=ts,
                                    exec_time=pd.to_datetime(row["next_ts"]),
                                    reason="buy_condition_ranked",
                                    rank=int(row["rank"]),
                                )
                            )

            market_value = 0.0
            for code, pos in positions.items():
                df = data_map.get(code)
                if df is not None and ts in df.index:
                    close_px = pd.to_numeric(df.loc[ts].get("close"), errors="coerce")
                    if not pd.isna(close_px) and float(close_px) > 0:
                        pos.last_price = float(close_px)
                market_value += pos.shares * pos.last_price
            equity = cash + market_value
            equity_logs.append(
                {
                    "timestamp": ts,
                    "cash": cash,
                    "market_value": market_value,
                    "equity": equity,
                    "holding_codes": ";".join(sorted(positions.keys())),
                    "num_positions": len(positions),
                }
            )

        if self.force_close_at_end and positions:
            end_ts_actual = timeline[-1]
            for code, pos in list(positions.items()):
                px = pos.last_price
                if px <= 0:
                    continue
                proceeds = pos.shares * px * (1.0 - self.sell_commission - self.stamp_duty)
                cash += proceeds
                pnl = proceeds - pos.entry_cost
                pnl_pct = pnl / pos.entry_cost if pos.entry_cost > 0 else 0.0
                trade_logs.append(
                    {
                        "code": code,
                        "side": "SELL",
                        "signal_time": end_ts_actual,
                        "trade_time": end_ts_actual,
                        "price": px,
                        "shares": pos.shares,
                        "cash_after": cash,
                        "reason": "force_close_end",
                        "entry_time": pos.entry_time,
                        "entry_price": pos.entry_price,
                        "entry_cost": pos.entry_cost,
                        "exit_proceeds": proceeds,
                        "pnl": pnl,
                        "pnl_pct": pnl_pct,
                        "holding_bars": pos.bars_held,
                    }
                )
                del positions[code]
            equity_logs.append(
                {
                    "timestamp": timeline[-1],
                    "cash": cash,
                    "market_value": 0.0,
                    "equity": cash,
                    "holding_codes": "",
                    "num_positions": 0,
                }
            )

        equity_df = pd.DataFrame(equity_logs).drop_duplicates(subset=["timestamp"], keep="last")
        equity_df = equity_df.sort_values("timestamp").reset_index(drop=True)
        trade_df = pd.DataFrame(trade_logs)
        if not trade_df.empty:
            trade_df["trade_time"] = pd.to_datetime(trade_df["trade_time"], errors="coerce")
            trade_df["signal_time"] = pd.to_datetime(trade_df["signal_time"], errors="coerce")
        pick_df = pd.DataFrame(pick_logs)

        bench_df = self._load_benchmark(start_date=equity_df["timestamp"].min(), end_date=equity_df["timestamp"].max())
        benchmark_return = 0.0
        if not bench_df.empty:
            bench_df["date"] = bench_df["date"].dt.normalize()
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
            "num_symbols_loaded": int(len(data_map)),
            "bars": int(len(equity_df)),
        }

        metric_df = pd.DataFrame([metrics])
        segment_df = self._compute_segment_metrics(equity_df=equity_df, trade_df=trade_df)

        equity_df.to_csv(self.results_dir / "strategy_equity_curve.csv", index=False, encoding="utf-8-sig")
        trade_df.to_csv(self.results_dir / "strategy_trade_log.csv", index=False, encoding="utf-8-sig")
        pick_df.to_csv(self.results_dir / "strategy_pick_log.csv", index=False, encoding="utf-8-sig")
        metric_df.to_csv(self.results_dir / "strategy_metrics.csv", index=False, encoding="utf-8-sig")
        segment_df.to_csv(self.results_dir / "strategy_segment_metrics.csv", index=False, encoding="utf-8-sig")

        if self.plot_enabled:
            self._plot_outputs(equity_df=equity_df)

        return metrics


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generalized multi-asset strategy backtest engine")
    parser.add_argument("--base-dir", default=r"E:\a_shujuhuice", help="project root directory")
    parser.add_argument("--config", default="strategy.yaml", help="strategy yaml path")
    parser.add_argument("--start-date", default=None, help="start datetime, e.g. 2026-01-01 00:00:00")
    parser.add_argument("--end-date", default=None, help="end datetime, e.g. 2026-12-31 23:59:59")
    parser.add_argument("--rebuild-manifest", action="store_true", help="rebuild factor manifest before run")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    engine = StrategyEngine(base_dir=args.base_dir, config_path=args.config)
    metrics = engine.run(
        start_date=args.start_date,
        end_date=args.end_date,
        rebuild_manifest=args.rebuild_manifest,
    )
    print(pd.DataFrame([metrics]).to_string(index=False))


if __name__ == "__main__":
    main()
