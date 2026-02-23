from __future__ import annotations

import argparse
import csv
import copy
import importlib.util
import os
import queue
import re
import subprocess
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

import tkinter.messagebox as messagebox

import _vendor_bootstrap  # noqa: F401
import customtkinter as ctk
import yaml


APP_VERSION = "2026.02.23.1"


def build_version_label() -> str:
    stamp_path = Path(sys.executable) if getattr(sys, "frozen", False) else Path(__file__)
    build_from = "exe" if getattr(sys, "frozen", False) else "src"
    try:
        build_time = datetime.fromtimestamp(stamp_path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except OSError:
        build_time = "unknown"
    return f"v{APP_VERSION} | build {build_time} ({build_from})"


BG_COLOR = "#F5F5F7"
CARD_COLOR = "#FFFFFF"
BORDER_COLOR = "#E6E6EB"
TEXT_COLOR = "#1D1D1F"
MUTED_COLOR = "#6E6E73"
PRIMARY_COLOR = "#0071E3"
PRIMARY_HOVER = "#0062C3"
SECONDARY_COLOR = "#E5E5EA"
SECONDARY_HOVER = "#D6D6DC"
CODE_BG = "#FBFBFD"
LOG_BG = "#FFFFFF"

UI_FONT = "Microsoft YaHei UI"
CODE_FONT = "Consolas"

CODE_PLACEHOLDER = """#  请在此处粘贴您的量化策略 Python 代码
# 支持方式：
# 1) 编写 customize(config) 函数
# 2) 提供 CONFIG_PATCH 字典配置
#
# 可用因子数据字段示例：
# signal_macd_kdj, macd, macd_signal, k, d, j, close, volume, turnover
"""

PICK_CODE_PLACEHOLDER = """# 选股代码模板（右侧输入框）
# 必须提供函数：pick(df)
# 参数 df 是某一时点的全市场截面（每行一只股票，包含 code 与因子列）
# 返回值支持：
# 1) DataFrame（包含 code 列，且已按你的规则排序）
# 2) list[str]（股票代码列表）
#
# 示例：
# def pick(df):
#     d = df.copy()
#     d = d[d["signal_macd_kdj"].fillna(0) == 1]
#     d = d.sort_values(["turnover", "volume"], ascending=[False, False])
#     return d
"""

STRATEGY_TEMPLATE = '''# =========================
# 给 AI 的写作硬约束（请保留）
# =========================
# 1) 必须保留这些函数名：
#    initialize / market_open / _detect_second_buy / _detect_third_buy /
#    _get_daily_bars / _find_fractals / after_market_close
# 2) 必须使用 g.stage 状态机，且只允许 '2nd' 和 '3rd'
# 3) 卖出后状态流转必须闭环：2nd -> 3rd，3rd -> 2nd
# 4) 取持仓必须用 positions.get，避免空仓 WARNING
# 5) 数据频率固定 daily，复权方式固定 fq='pre'
#
# 下面是可直接复用的参考实现（聚宽风格）：

# 导入函数库
from jqdata import *
import talib  # 引入技术指标库，用于计算 MACD


## --- 初始化函数 ---
def initialize(context):
    set_benchmark('000300.XSHG')
    # 【修复1】关闭真实价格，使用前复权价格撮合，防止分红除权导致误触止损
    set_option('use_real_price', False)
    log.set_level('order', 'info')

    # 标的：宁德时代
    g.security = '300750.XSHE'

    g.stop_price = None  # 止损价
    g.highest_price = 0  # 记录持仓期间最高价（用于移动止盈）

    # 状态机：'2nd' (二买), '3rd' (三买)
    if not hasattr(g, 'stage'):
        g.stage = '2nd'

    run_daily(market_open, time='open')
    run_daily(after_market_close, time='after_close')


## --- 核心交易逻辑 ---
def market_open(context):
    security = g.security
    # 获取数据：增加到 300 天以确保 MACD 计算稳定
    df = _get_daily_bars(context, security, count=300)
    if df is None or len(df) < 100:
        return

    current_price = df['close'].iloc[-1]
    cash = context.portfolio.available_cash

    # 【修复2】安全获取持仓，消除满屏 WARNING 报错
    pos = context.portfolio.positions.get(security, None)
    has_position = pos is not None and pos.total_amount > 0

    # ==========================
    # 1. 持仓管理（卖出逻辑）
    # ==========================
    if has_position:
        # 更新持仓期间最高价
        if current_price > g.highest_price:
            g.highest_price = current_price
            # 移动止盈逻辑：最高价回撤 8% 止盈
            new_stop = g.highest_price * 0.92
            # 止损价只能上移，不能下移
            if g.stop_price is None or new_stop > g.stop_price:
                g.stop_price = new_stop

        # 触发止损/止盈
        if g.stop_price and current_price < g.stop_price:
            log.info("【卖出】现价 %.2f < 止损价 %.2f，落袋为安/止损" % (current_price, g.stop_price))
            order_target(security, 0)

            # 【修复3】状态机完美闭环：二买去三买，三买必须回二买
            if g.stage == '2nd':
                g.stage = '3rd'
                log.info(">>> 二买交易结束，切换至三买监测")
            elif g.stage == '3rd':
                g.stage = '2nd'
                log.info(">>> 三买交易结束，走势终结，重置回二买监测")
            return

        # 时间止损逻辑
        if g.stage == '3rd':
            hold_days = (context.current_dt - pos.init_time).days
            pnl = (current_price - pos.avg_cost) / pos.avg_cost
            if hold_days > 20 and pnl < 0.05:
                log.info("【时间止损】三买埋伏 20 天未爆发，主动离场")
                order_target(security, 0)
                # 【修复3补漏】时间止损后，也要切回二买寻找大底
                g.stage = '2nd'
                log.info(">>> 三买时间止损，重置回二买监测")
                return

    # ==========================
    # 2. 开仓管理（买入逻辑）
    # ==========================
    if not has_position:
        if g.stage == '2nd':
            sig = _detect_second_buy(df)
            if sig['buy']:
                log.info("【二买开仓】形态+MACD确认，买入 %s" % security)
                order_value(security, cash)
                # 初始止损设为前低
                g.stop_price = sig['stop']
                g.highest_price = current_price

        elif g.stage == '3rd':
            sig = _detect_third_buy(df)
            if sig['buy']:
                log.info("【三买开仓】突破回踩确认，买入 %s" % security)
                order_value(security, cash)
                # 三买止损比较紧，设为压力位下方一点点
                g.stop_price = sig['stop'] * 0.98
                g.highest_price = current_price


## --- 信号算法函数 ---
def _detect_second_buy(df):
    """
    二买：形态上底抬高 + MACD 辅助判断
    """
    tops, bottoms = _find_fractals(df)
    if len(tops) < 2 or len(bottoms) < 2:
        return {'buy': False, 'stop': None}

    lows = df['low'].values
    highs = df['high'].values
    closes = df['close'].values

    # 计算 MACD
    dif, dea, macd_hist = talib.MACD(closes, fastperiod=12, slowperiod=26, signalperiod=9)

    l2_idx = bottoms[-1]
    l1_idx = bottoms[-2]

    # 1. 形态：底分型抬高
    if lows[l2_idx] <= lows[l1_idx]:
        return {'buy': False, 'stop': None}

    # 2. 中间必须有一个顶
    between_tops = [t for t in tops if l1_idx < t < l2_idx]
    if not between_tops:
        return {'buy': False, 'stop': None}
    h1_val = highs[between_tops[-1]]

    # MACD 过滤
    macd_ok = (dif[-1] > dea[-1]) or (dif[-1] > dif[-2])

    # 触发条件：价格突破颈线 h1 + MACD 健康
    if closes[-1] > h1_val and macd_ok:
        return {'buy': True, 'stop': lows[l2_idx], 'trigger': h1_val}

    return {'buy': False, 'stop': None}


def _detect_third_buy(df):
    """
    三买：突破回踩 + MACD 不破位
    """
    highs = df['high'].values
    lows = df['low'].values
    closes = df['close'].values

    # 计算 MACD
    dif, dea, macd_hist = talib.MACD(closes, fastperiod=12, slowperiod=26, signalperiod=9)

    # 模拟中枢压力位 (60日高点)
    press_level = max(highs[-60:-15])

    # 1. 之前有过显著突破
    has_broken = any(closes[-15:-3] > press_level * 1.05)

    # 2. 回踩不破压力位
    current_low = min(lows[-3:])
    retrace_ok = current_low > press_level

    # MACD 过滤
    macd_strong = dif[-1] > -0.5

    # 3. 企稳信号：今日收阳
    is_up = closes[-1] > closes[-2]

    if has_broken and retrace_ok and is_up and macd_strong:
        return {'buy': True, 'stop': press_level}

    return {'buy': False, 'stop': None}


## --- 基础工具函数 ---
def _get_daily_bars(context, security, count=300):
    return get_price(
        security,
        end_date=context.previous_date,
        count=count,
        frequency='daily',
        fields=['open', 'high', 'low', 'close'],
        skip_paused=True,
        fq='pre',
    )


def _find_fractals(df):
    highs = df['high'].values
    lows = df['low'].values
    tops, bottoms = [], []
    for i in range(1, len(df) - 1):
        if highs[i] > highs[i - 1] and highs[i] > highs[i + 1]:
            tops.append(i)
        if lows[i] < lows[i - 1] and lows[i] < lows[i + 1]:
            bottoms.append(i)
    return tops, bottoms


def after_market_close(context):
    pass
'''

PICK_TEMPLATE = '''# =========================
# 选股示例：与左侧回测策略保持同一买入思想
# 目标：让 AI 一眼看懂“如何把二买/三买逻辑写成 pick(df)”
# =========================
import pandas as pd


def pick(df):
    """
    输入: 全市场截面 DataFrame（每行一只股票）
    输出: DataFrame（必须包含 code 列）或 list[str]
    """
    d = df.copy()
    if "code" not in d.columns:
        raise ValueError("缺少 code 列")

    # 二买信号：对应左侧 _detect_second_buy 的“形态 + MACD 已确认”
    if "signal_macd_kdj" in d.columns:
        second_buy = d["signal_macd_kdj"].fillna(0).astype(float) == 1
    else:
        second_buy = pd.Series(False, index=d.index)

    # 三买信号：对应左侧 _detect_third_buy 的“MACD 不弱 + 当日企稳”
    if {"macd", "macd_signal"}.issubset(d.columns):
        macd_ok = d["macd"].fillna(-999) > d["macd_signal"].fillna(-999)
    else:
        macd_ok = pd.Series(False, index=d.index)

    if {"open", "close"}.issubset(d.columns):
        up_day = d["close"] > d["open"]
    else:
        up_day = pd.Series(True, index=d.index)

    third_buy = macd_ok & up_day

    # 与回测买入一致：满足“二买或三买”
    picked = d[second_buy | third_buy].copy()

    # 排序：优先成交额/成交量/MACD
    sort_cols = [c for c in ["turnover", "volume", "macd"] if c in picked.columns]
    if sort_cols:
        picked = picked.sort_values(sort_cols, ascending=[False] * len(sort_cols))

    keep_cols = ["code"] + [c for c in ["name", "close", "turnover", "volume", "macd", "macd_signal"] if c in picked.columns]
    return picked[keep_cols]
'''

MARKET_CYCLE_TEXT = """【A股历史牛熊周期划分参考】
熊市 (2009.08 - 2013.06) | 3478点 ➔ 1849点 (4年)
  原因：刺激政策退出，经济增速换挡，遭遇“钱荒”。
第六轮牛市 (2014.07 - 2015.06) | 2000点 ➔ 5178点 (1年)
  原因：“杠杆牛”。场外配资盛行，并购重组活跃，全面降息降准。
熊市 (2015.06 - 2016.01) | 5178点 ➔ 2638点 (7个月)
  原因：监管严查场外配资引发去杠杆踩踏，遭遇“熔断”。
第七轮牛市 (2016.01 - 2018.01) | 2638点 ➔ 3587点 (2年)
  原因：“慢牛/蓝筹牛”。供给侧改革，外资持续流入。
熊市 (2018.01 - 2019.01) | 3587点 ➔ 2440点 (1年)
  原因：中美贸易摩擦升级，国内金融去杠杆。
第八轮牛市 (2019.01 - 2021.02) | 2440点 ➔ 3731点 (2年)
  原因：“结构牛”。疫情后全球宽松，资金集中“茅指数”。
熊市 (2021.02 - 2024.02) | 3731点 ➔ 2635点 (3年)
  原因：美联储激进加息，国内房地产调整，资金流出。
当前周期 (2024.02 - 至今) | 2635点 ➔ 震荡上行
  原因：国家队入市，货币与财政政策发力，进入新一轮周期。"""


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = deep_merge(dict(base[key]), value)
        else:
            base[key] = value
    return base


def normalize_datetime(raw: str, as_end: bool) -> str:
    text = raw.strip()
    if not text:
        raise ValueError("时间不能为空")
    try:
        dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        try:
            dt = datetime.strptime(text, "%Y-%m-%d")
            if as_end:
                dt = dt.replace(hour=23, minute=59, second=59)
        except ValueError as exc:
            raise ValueError(f"时间格式错误：{text}，支持 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS") from exc
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _looks_like_project_root(path: Path) -> bool:
    return (path / "strategy.yaml").exists() and (path / "scripts" / "05_strategy_engine.py").exists()


def detect_base_dir(cli_base_dir: str | None) -> Path:
    if cli_base_dir:
        return Path(cli_base_dir)

    cwd = Path.cwd()
    if _looks_like_project_root(cwd):
        return cwd

    exe_dir = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    candidates = [exe_dir] + list(exe_dir.parents[:5])
    for one in candidates:
        if _looks_like_project_root(one):
            return one
    return Path(r"E:\a_shujuhuice")


class AppleStyleBacktestApp(ctk.CTk):
    def __init__(self, base_dir: Path) -> None:
        super().__init__()

        self.base_dir = base_dir
        self.version_label = build_version_label()
        mpl_dir = self.base_dir / ".mplconfig"
        mpl_dir.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("MPLCONFIGDIR", str(mpl_dir))
        self.results_dir = self.base_dir / "results"
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_config_path = self.results_dir / "_runtime_strategy_from_gui.yaml"
        self.default_strategy_path = self.base_dir / "strategy.yaml"

        self.log_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.is_running = False
        self.worker_thread: threading.Thread | None = None
        self.code_placeholder_active = False
        self.pick_code_placeholder_active = False

        self.hide_panel_job: str | None = None
        self.fade_job: str | None = None
        self.panel_target_visible = False

        self._setup_window()
        self._build_layout()
        self._init_market_panel()
        self.append_log(f"GUI {self.version_label}")
        self._poll_queue()

    def _setup_window(self) -> None:
        ctk.set_appearance_mode("light")
        ctk.set_default_color_theme("blue")
        self.title("量化策略回测平台")
        self.title(f"{self.title()} | {self.version_label}")
        self.geometry("1320x840")
        self.minsize(1120, 700)
        self.configure(fg_color=BG_COLOR)
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build_layout(self) -> None:
        self.container = ctk.CTkFrame(self, fg_color=BG_COLOR)
        self.container.pack(fill="both", expand=True, padx=16, pady=12)

        header = ctk.CTkFrame(self.container, fg_color=BG_COLOR)
        header.pack(fill="x", pady=(0, 8))

        ctk.CTkLabel(
            header,
            text="量化策略回测",
            font=ctk.CTkFont(family=UI_FONT, size=30, weight="bold"),
            text_color=TEXT_COLOR,
        ).pack(side="left")

        self.auto_env_button = ctk.CTkButton(
            header,
            text="自动配置环境",
            command=self.start_auto_setup_env,
            font=ctk.CTkFont(family=UI_FONT, size=12, weight="bold"),
            fg_color=SECONDARY_COLOR,
            hover_color=SECONDARY_HOVER,
            text_color=TEXT_COLOR,
            corner_radius=12,
            height=30,
            width=112,
        )
        self.auto_env_button.pack(side="right", padx=(0, 8))
        self._bind_smooth_hover(self.auto_env_button, SECONDARY_COLOR, SECONDARY_HOVER)

        self.market_chip = ctk.CTkLabel(
            header,
            text="A股牛熊周期  ⓘ",
            font=ctk.CTkFont(family=UI_FONT, size=13, weight="bold"),
            text_color=PRIMARY_COLOR,
            fg_color=CARD_COLOR,
            corner_radius=16,
            padx=12,
            pady=6,
        )
        self.market_chip.pack(side="right", padx=(8, 0))
        self.market_chip.bind("<Enter>", self._on_market_hover_enter)
        self.market_chip.bind("<Leave>", self._on_market_hover_leave)

        self._build_form_card()
        self._build_dual_code_card()
        self._build_log_card_cn()
        self._build_status_bar()

    def _build_form_card(self) -> None:
        form_card = ctk.CTkFrame(
            self.container,
            fg_color=CARD_COLOR,
            corner_radius=20,
            border_width=1,
            border_color=BORDER_COLOR,
        )
        form_card.pack(fill="x", pady=(2, 8))

        form_grid = ctk.CTkFrame(form_card, fg_color="transparent")
        form_grid.pack(fill="x", padx=18, pady=12)
        form_grid.grid_columnconfigure(1, weight=1)
        form_grid.grid_columnconfigure(2, minsize=280)

        ctk.CTkLabel(
            form_grid,
            text="基础工作目录",
            font=ctk.CTkFont(family=UI_FONT, size=14, weight="bold"),
            text_color=TEXT_COLOR,
        ).grid(row=0, column=0, sticky="w", pady=(2, 10), padx=(0, 10))

        self.base_dir_entry = ctk.CTkEntry(
            form_grid,
            fg_color="#F9F9FB",
            border_color=BORDER_COLOR,
            corner_radius=10,
            text_color=MUTED_COLOR,
            font=ctk.CTkFont(family=UI_FONT, size=13),
        )
        self.base_dir_entry.grid(row=0, column=1, sticky="ew", pady=(2, 10))
        self.base_dir_entry.insert(0, str(self.base_dir))
        self.base_dir_entry.configure(state="disabled")

        ctk.CTkLabel(
            form_grid,
            text="回测起始时间",
            font=ctk.CTkFont(family=UI_FONT, size=14, weight="bold"),
            text_color=TEXT_COLOR,
        ).grid(row=1, column=0, sticky="w", pady=6, padx=(0, 10))

        self.start_entry = ctk.CTkEntry(
            form_grid,
            fg_color="#FFFFFF",
            border_color=BORDER_COLOR,
            corner_radius=10,
            text_color=TEXT_COLOR,
            font=ctk.CTkFont(family=UI_FONT, size=14),
            placeholder_text="例如：2026-01-01 00:00:00",
        )
        self.start_entry.grid(row=1, column=1, sticky="ew", pady=6)
        self.start_entry.insert(0, "2026-01-01 00:00:00")

        ctk.CTkLabel(
            form_grid,
            text="回测结束时间",
            font=ctk.CTkFont(family=UI_FONT, size=14, weight="bold"),
            text_color=TEXT_COLOR,
        ).grid(row=2, column=0, sticky="w", pady=6, padx=(0, 10))

        self.end_entry = ctk.CTkEntry(
            form_grid,
            fg_color="#FFFFFF",
            border_color=BORDER_COLOR,
            corner_radius=10,
            text_color=TEXT_COLOR,
            font=ctk.CTkFont(family=UI_FONT, size=14),
            placeholder_text="例如：2026-12-31 23:59:59",
        )
        self.end_entry.grid(row=2, column=1, sticky="ew", pady=6)
        self.end_entry.insert(0, "2026-12-31 23:59:59")

        ctk.CTkLabel(
            form_grid,
            text="选股时间",
            font=ctk.CTkFont(family=UI_FONT, size=14, weight="bold"),
            text_color=TEXT_COLOR,
        ).grid(row=3, column=0, sticky="w", pady=6, padx=(0, 10))

        self.pick_time_entry = ctk.CTkEntry(
            form_grid,
            fg_color="#FFFFFF",
            border_color=BORDER_COLOR,
            corner_radius=10,
            text_color=TEXT_COLOR,
            font=ctk.CTkFont(family=UI_FONT, size=14),
            placeholder_text="例如：2026-02-13 15:00:00",
        )
        self.pick_time_entry.grid(row=3, column=1, sticky="ew", pady=6)
        self.pick_time_entry.insert(0, "2026-02-13 15:00:00")

        ctk.CTkLabel(
            form_grid,
            text="选股数量 TopN",
            font=ctk.CTkFont(family=UI_FONT, size=14, weight="bold"),
            text_color=TEXT_COLOR,
        ).grid(row=4, column=0, sticky="w", pady=6, padx=(0, 10))

        self.pick_top_n_entry = ctk.CTkEntry(
            form_grid,
            fg_color="#FFFFFF",
            border_color=BORDER_COLOR,
            corner_radius=10,
            text_color=TEXT_COLOR,
            font=ctk.CTkFont(family=UI_FONT, size=14),
            placeholder_text="例如：5",
        )
        self.pick_top_n_entry.grid(row=4, column=1, sticky="ew", pady=6)
        self.pick_top_n_entry.insert(0, "5")

        self.rebuild_manifest_var = ctk.BooleanVar(value=False)
        self.rebuild_switch = ctk.CTkCheckBox(
            form_grid,
            text="重建数据索引",
            variable=self.rebuild_manifest_var,
            font=ctk.CTkFont(family=UI_FONT, size=13),
            text_color=TEXT_COLOR,
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER,
            border_color=BORDER_COLOR,
        )
        self.rebuild_switch.grid(row=5, column=1, sticky="w", pady=(8, 0))

        button_col = ctk.CTkFrame(form_grid, fg_color="transparent")
        button_col.grid(row=0, column=2, rowspan=6, sticky="nsew", padx=(20, 0))
        button_col.grid_columnconfigure((0, 1), weight=1)

        self.run_button = ctk.CTkButton(
            button_col,
            text="▶ 运行策略回测",
            command=self.start_backtest,
            font=ctk.CTkFont(family=UI_FONT, size=14, weight="bold"),
            fg_color=PRIMARY_COLOR,
            hover_color=PRIMARY_HOVER,
            text_color="#FFFFFF",
            corner_radius=14,
            height=36,
        )
        self.run_button.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self._bind_smooth_hover(self.run_button, PRIMARY_COLOR, PRIMARY_HOVER)

        self.template_button = self._make_secondary_button(button_col, "加载策略模板", self.load_template)
        self.template_button.grid(row=1, column=0, sticky="ew", padx=(0, 6), pady=(0, 8))

        self.results_button = self._make_secondary_button(button_col, "查看回测结果", self.open_results_dir)
        self.results_button.grid(row=1, column=1, sticky="ew", padx=(6, 0), pady=(0, 8))

        self.runtime_button = self._make_secondary_button(button_col, "打开运行配置", self.open_runtime_yaml)
        self.pick_button = self._make_secondary_button(button_col, "执行选股", self.start_stock_pick)
        self.pick_button.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self.pick_latest_button = self._make_secondary_button(
            button_col,
            "更新最新数据",
            self.start_update_latest_data,
        )
        self.pick_latest_button.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self.runtime_button.grid(row=4, column=0, columnspan=2, sticky="ew")

    def _make_secondary_button(self, parent: ctk.CTkFrame, text: str, command: Any) -> ctk.CTkButton:
        button = ctk.CTkButton(
            parent,
            text=text,
            command=command,
            font=ctk.CTkFont(family=UI_FONT, size=13),
            fg_color=SECONDARY_COLOR,
            hover_color=SECONDARY_HOVER,
            text_color=TEXT_COLOR,
            corner_radius=12,
            border_width=0,
            height=32,
        )
        self._bind_smooth_hover(button, SECONDARY_COLOR, SECONDARY_HOVER)
        return button

    def _build_code_card(self) -> None:
        code_card = ctk.CTkFrame(
            self.container,
            fg_color=CARD_COLOR,
            corner_radius=20,
            border_width=1,
            border_color=BORDER_COLOR,
        )
        code_card.pack(fill="both", expand=True, pady=(0, 8))

        ctk.CTkLabel(
            code_card,
            text="策略代码输入区",
            font=ctk.CTkFont(family=UI_FONT, size=16, weight="bold"),
            text_color=TEXT_COLOR,
        ).pack(anchor="w", padx=18, pady=(10, 6))

        self.code_textbox = ctk.CTkTextbox(
            code_card,
            fg_color=CODE_BG,
            text_color=TEXT_COLOR,
            border_width=1,
            border_color=BORDER_COLOR,
            corner_radius=14,
            font=ctk.CTkFont(family=CODE_FONT, size=13),
            wrap="none",
        )
        self.code_textbox.pack(fill="both", expand=True, padx=18, pady=(0, 10))
        self.code_textbox.bind("<FocusIn>", self._on_code_focus_in)
        self.code_textbox.bind("<FocusOut>", self._on_code_focus_out)
        self._show_code_placeholder()

    def _build_dual_code_card(self) -> None:
        code_card = ctk.CTkFrame(
            self.container,
            fg_color=CARD_COLOR,
            corner_radius=20,
            border_width=1,
            border_color=BORDER_COLOR,
        )
        code_card.pack(fill="both", expand=True, pady=(0, 8))

        ctk.CTkLabel(
            code_card,
            text="策略代码输入区",
            font=ctk.CTkFont(family=UI_FONT, size=16, weight="bold"),
            text_color=TEXT_COLOR,
        ).pack(anchor="w", padx=18, pady=(10, 6))

        code_grid = ctk.CTkFrame(code_card, fg_color="transparent")
        code_grid.pack(fill="both", expand=True, padx=18, pady=(0, 10))
        code_grid.grid_columnconfigure(0, weight=1)
        code_grid.grid_columnconfigure(1, weight=1)
        code_grid.grid_rowconfigure(1, weight=1)

        left_header = ctk.CTkFrame(code_grid, fg_color="transparent")
        left_header.grid(row=0, column=0, sticky="ew", padx=(0, 8), pady=(0, 6))
        left_header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            left_header,
            text="策略回测代码输入区",
            font=ctk.CTkFont(family=UI_FONT, size=14, weight="bold"),
            text_color=TEXT_COLOR,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            left_header,
            text="复制",
            width=64,
            height=30,
            corner_radius=10,
            fg_color=SECONDARY_COLOR,
            hover_color=SECONDARY_HOVER,
            text_color=TEXT_COLOR,
            command=self.copy_backtest_code,
            font=ctk.CTkFont(family=UI_FONT, size=12),
        ).grid(row=0, column=1, sticky="e")

        right_header = ctk.CTkFrame(code_grid, fg_color="transparent")
        right_header.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=(0, 6))
        right_header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            right_header,
            text="策略选股代码输入区",
            font=ctk.CTkFont(family=UI_FONT, size=14, weight="bold"),
            text_color=TEXT_COLOR,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            right_header,
            text="复制",
            width=64,
            height=30,
            corner_radius=10,
            fg_color=SECONDARY_COLOR,
            hover_color=SECONDARY_HOVER,
            text_color=TEXT_COLOR,
            command=self.copy_pick_code,
            font=ctk.CTkFont(family=UI_FONT, size=12),
        ).grid(row=0, column=1, sticky="e")

        self.backtest_code_textbox = ctk.CTkTextbox(
            code_grid,
            fg_color=CODE_BG,
            text_color=TEXT_COLOR,
            border_width=1,
            border_color=BORDER_COLOR,
            corner_radius=14,
            font=ctk.CTkFont(family=CODE_FONT, size=13),
            wrap="none",
        )
        self.backtest_code_textbox.grid(row=1, column=0, sticky="nsew", padx=(0, 8))
        self.backtest_code_textbox.bind("<FocusIn>", self._on_code_focus_in)
        self.backtest_code_textbox.bind("<FocusOut>", self._on_code_focus_out)

        self.pick_code_textbox = ctk.CTkTextbox(
            code_grid,
            fg_color=CODE_BG,
            text_color=TEXT_COLOR,
            border_width=1,
            border_color=BORDER_COLOR,
            corner_radius=14,
            font=ctk.CTkFont(family=CODE_FONT, size=13),
            wrap="none",
        )
        self.pick_code_textbox.grid(row=1, column=1, sticky="nsew", padx=(8, 0))
        self.pick_code_textbox.bind("<FocusIn>", self._on_pick_code_focus_in)
        self.pick_code_textbox.bind("<FocusOut>", self._on_pick_code_focus_out)

        # compatibility: existing backtest flow still reads self.code_textbox
        self.code_textbox = self.backtest_code_textbox
        self._show_code_placeholder()
        self._show_pick_code_placeholder()

    def _build_log_card_cn(self) -> None:
        log_card = ctk.CTkFrame(
            self.container,
            fg_color=CARD_COLOR,
            corner_radius=20,
            border_width=1,
            border_color=BORDER_COLOR,
        )
        log_card.pack(fill="x", expand=False)

        log_header = ctk.CTkFrame(log_card, fg_color="transparent")
        log_header.pack(fill="x", padx=18, pady=(10, 6))
        log_header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            log_header,
            text="运行日志",
            font=ctk.CTkFont(family=UI_FONT, size=16, weight="bold"),
            text_color=TEXT_COLOR,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            log_header,
            text="复制",
            width=64,
            height=28,
            corner_radius=10,
            fg_color=SECONDARY_COLOR,
            hover_color=SECONDARY_HOVER,
            text_color=TEXT_COLOR,
            command=self.copy_log_text,
            font=ctk.CTkFont(family=UI_FONT, size=12),
        ).grid(row=0, column=1, sticky="e")

        self.log_textbox = ctk.CTkTextbox(
            log_card,
            fg_color=LOG_BG,
            text_color=TEXT_COLOR,
            border_width=1,
            border_color=BORDER_COLOR,
            corner_radius=14,
            font=ctk.CTkFont(family=CODE_FONT, size=12),
            wrap="word",
            height=132,
        )
        self.log_textbox.pack(fill="x", expand=False, padx=18, pady=(0, 10))
        self.log_textbox.configure(state="disabled")

    def _build_log_card(self) -> None:
        log_card = ctk.CTkFrame(
            self.container,
            fg_color=CARD_COLOR,
            corner_radius=20,
            border_width=1,
            border_color=BORDER_COLOR,
        )
        log_card.pack(fill="x", expand=False)

        ctk.CTkLabel(
            log_card,
            text="运行日志",
            font=ctk.CTkFont(family=UI_FONT, size=16, weight="bold"),
            text_color=TEXT_COLOR,
        ).pack(anchor="w", padx=18, pady=(10, 6))

        self.log_textbox = ctk.CTkTextbox(
            log_card,
            fg_color=LOG_BG,
            text_color=TEXT_COLOR,
            border_width=1,
            border_color=BORDER_COLOR,
            corner_radius=14,
            font=ctk.CTkFont(family=CODE_FONT, size=12),
            wrap="word",
            height=132,
        )
        self.log_textbox.pack(fill="x", expand=False, padx=18, pady=(0, 10))
        self.log_textbox.configure(state="disabled")

    def _build_status_bar(self) -> None:
        self.status_var = ctk.StringVar(value="就绪")
        status_row = ctk.CTkFrame(self.container, fg_color="transparent")
        status_row.pack(fill="x", pady=(6, 0))

        status = ctk.CTkLabel(
            status_row,
            textvariable=self.status_var,
            font=ctk.CTkFont(family=UI_FONT, size=13),
            text_color=MUTED_COLOR,
        )
        status.pack(side="left")

        ctk.CTkLabel(
            status_row,
            text=self.version_label,
            font=ctk.CTkFont(family=CODE_FONT, size=11),
            text_color=MUTED_COLOR,
        ).pack(side="right")

    def _bind_smooth_hover(self, button: ctk.CTkButton, base_color: str, hover_color: str) -> None:
        # 手动插值颜色，做出更柔和的 hover 过渡，而不是瞬时切换。
        def on_enter(_event: Any) -> None:
            self._animate_button_color(button, base_color, hover_color)

        def on_leave(_event: Any) -> None:
            self._animate_button_color(button, hover_color, base_color)

        button.bind("<Enter>", on_enter)
        button.bind("<Leave>", on_leave)

    def _animate_button_color(
        self,
        button: ctk.CTkButton,
        from_color: str,
        to_color: str,
        steps: int = 8,
        delay_ms: int = 14,
    ) -> None:
        def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
            value = hex_color.strip("#")
            return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)

        def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
            return "#{:02x}{:02x}{:02x}".format(*rgb)

        r1, g1, b1 = hex_to_rgb(from_color)
        r2, g2, b2 = hex_to_rgb(to_color)

        def step(i: int) -> None:
            t = i / max(steps, 1)
            r = int(r1 + (r2 - r1) * t)
            g = int(g1 + (g2 - g1) * t)
            b = int(b1 + (b2 - b1) * t)
            button.configure(fg_color=rgb_to_hex((r, g, b)))
            if i < steps:
                self.after(delay_ms, lambda: step(i + 1))

        step(0)

    def _show_code_placeholder(self) -> None:
        # 模拟 placeholder：无输入时显示灰色引导文本，获得焦点后自动清空。
        self.code_textbox.delete("1.0", "end")
        self.code_textbox.insert("1.0", CODE_PLACEHOLDER)
        self.code_textbox.configure(text_color=MUTED_COLOR)
        self.code_placeholder_active = True

    def _on_code_focus_in(self, _event: Any) -> None:
        if self.code_placeholder_active:
            self.code_textbox.delete("1.0", "end")
            self.code_textbox.configure(text_color=TEXT_COLOR)
            self.code_placeholder_active = False

    def _on_code_focus_out(self, _event: Any) -> None:
        content = self.code_textbox.get("1.0", "end-1c").strip()
        if not content:
            self._show_code_placeholder()

    def _show_pick_code_placeholder(self) -> None:
        self.pick_code_textbox.delete("1.0", "end")
        self.pick_code_textbox.insert("1.0", PICK_CODE_PLACEHOLDER)
        self.pick_code_textbox.configure(text_color=MUTED_COLOR)
        self.pick_code_placeholder_active = True

    def _on_pick_code_focus_in(self, _event: Any) -> None:
        if self.pick_code_placeholder_active:
            self.pick_code_textbox.delete("1.0", "end")
            self.pick_code_textbox.configure(text_color=TEXT_COLOR)
            self.pick_code_placeholder_active = False

    def _on_pick_code_focus_out(self, _event: Any) -> None:
        content = self.pick_code_textbox.get("1.0", "end-1c").strip()
        if not content:
            self._show_pick_code_placeholder()

    def _copy_text_to_clipboard(self, text: str, tip: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(text)
        self.append_log(tip)

    def copy_backtest_code(self) -> None:
        text = self.backtest_code_textbox.get("1.0", "end-1c")
        self._copy_text_to_clipboard(text, "已复制回测代码")

    def copy_pick_code(self) -> None:
        text = self.pick_code_textbox.get("1.0", "end-1c")
        self._copy_text_to_clipboard(text, "已复制选股代码")

    def copy_log_text(self) -> None:
        text = self.log_textbox.get("1.0", "end-1c")
        self._copy_text_to_clipboard(text, "已复制运行日志")

    def _init_market_panel(self) -> None:
        # 悬浮牛熊面板使用无边框 Toplevel，并配合 alpha 做淡入淡出。
        self.market_panel = ctk.CTkToplevel(self)
        self.market_panel.withdraw()
        self.market_panel.overrideredirect(True)
        self.market_panel.attributes("-topmost", True)
        self.market_panel.attributes("-alpha", 0.0)
        self.market_panel.configure(fg_color=BG_COLOR)

        panel_shell = ctk.CTkFrame(
            self.market_panel,
            fg_color="#FFFFFF",
            border_width=1,
            border_color="#DADAE0",
            corner_radius=16,
        )
        panel_shell.pack(fill="both", expand=True, padx=1, pady=1)

        text_label = ctk.CTkLabel(
            panel_shell,
            text=MARKET_CYCLE_TEXT,
            justify="left",
            anchor="nw",
            text_color=TEXT_COLOR,
            font=ctk.CTkFont(family=UI_FONT, size=12),
        )
        text_label.pack(fill="both", expand=True, padx=14, pady=12)

        self.market_panel.bind("<Enter>", self._on_market_hover_enter)
        self.market_panel.bind("<Leave>", self._on_market_hover_leave)
        panel_shell.bind("<Enter>", self._on_market_hover_enter)
        panel_shell.bind("<Leave>", self._on_market_hover_leave)
        text_label.bind("<Enter>", self._on_market_hover_enter)
        text_label.bind("<Leave>", self._on_market_hover_leave)

    def _on_market_hover_enter(self, _event: Any) -> None:
        self.panel_target_visible = True
        if self.hide_panel_job:
            self.after_cancel(self.hide_panel_job)
            self.hide_panel_job = None
        self._show_market_panel()

    def _on_market_hover_leave(self, _event: Any) -> None:
        self.panel_target_visible = False
        if self.hide_panel_job:
            self.after_cancel(self.hide_panel_job)
        self.hide_panel_job = self.after(120, self._hide_market_panel)

    def _show_market_panel(self) -> None:
        width = 520
        height = 390
        self.update_idletasks()
        x = self.market_chip.winfo_rootx() - width + self.market_chip.winfo_width()
        y = self.market_chip.winfo_rooty() + self.market_chip.winfo_height() + 8
        self.market_panel.geometry(f"{width}x{height}+{x}+{y}")
        self.market_panel.deiconify()
        self.market_panel.lift()
        self._fade_panel(target_alpha=0.96)

    def _hide_market_panel(self) -> None:
        if self.panel_target_visible:
            return
        self._fade_panel(target_alpha=0.0, on_done=self.market_panel.withdraw)

    def _fade_panel(self, target_alpha: float, on_done: Any | None = None) -> None:
        if self.fade_job:
            self.after_cancel(self.fade_job)
            self.fade_job = None

        current = float(self.market_panel.attributes("-alpha"))
        step = 0.12 if target_alpha > current else -0.12

        def tick() -> None:
            nonlocal current
            current += step
            done = (step > 0 and current >= target_alpha) or (step < 0 and current <= target_alpha)
            if done:
                self.market_panel.attributes("-alpha", max(0.0, min(1.0, target_alpha)))
                if on_done:
                    on_done()
                return
            self.market_panel.attributes("-alpha", max(0.0, min(1.0, current)))
            self.fade_job = self.after(16, tick)

        tick()

    def on_close(self) -> None:
        if self.is_running:
            if not messagebox.askyesno("确认", "回测仍在运行，确定要退出吗？"):
                return
        try:
            self.market_panel.destroy()
        except Exception:
            pass
        self.destroy()

    def append_log(self, text: str) -> None:
        self.log_textbox.configure(state="normal")
        self.log_textbox.insert("end", text + "\n")
        self.log_textbox.see("end")
        self.log_textbox.configure(state="disabled")

    def load_template(self) -> None:
        self.backtest_code_textbox.configure(text_color=TEXT_COLOR)
        self.backtest_code_textbox.delete("1.0", "end")
        self.backtest_code_textbox.insert("1.0", STRATEGY_TEMPLATE)
        self.code_placeholder_active = False

        self.pick_code_textbox.configure(text_color=TEXT_COLOR)
        self.pick_code_textbox.delete("1.0", "end")
        self.pick_code_textbox.insert("1.0", PICK_TEMPLATE)
        self.pick_code_placeholder_active = False

        self.append_log("已同步加载回测模板与选股模板。")

    def open_results_dir(self) -> None:
        self.results_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(str(self.results_dir))

    def open_runtime_yaml(self) -> None:
        if not self.runtime_config_path.exists():
            messagebox.showinfo("提示", f"未找到运行配置：{self.runtime_config_path}")
            return
        os.startfile(str(self.runtime_config_path))

    def _start_stock_pick_legacy_1(self, use_latest: bool = False) -> None:
        if self.is_running:
            messagebox.showwarning("鎻愮ず", "浠诲姟姝ｅ湪杩愯锛岃绋嶅€欍€?")
            return

        try:
            top_n = self._parse_top_n(self.pick_top_n_entry.get())
            target_time = None if use_latest else normalize_datetime(self.pick_time_entry.get(), as_end=False)
        except Exception as exc:
            messagebox.showerror("鍙傛暟閿欒", str(exc))
            return

        self.set_running_state(True)
        if use_latest:
            self.append_log(f"寮€濮嬪懡浠ら€夎偂锛歍opN={top_n}锛屾椂闂翠负 latest available")
        else:
            self.append_log(f"寮€濮嬪懡浠ら€夎偂锛歍opN={top_n}锛屾椂闂翠负 {target_time}")

        self.worker_thread = threading.Thread(
            target=self._run_stock_pick_worker,
            args=(target_time, top_n),
            daemon=True,
        )
        self.worker_thread.start()

    # Override with clean Chinese UI text/messages.
    def _start_stock_pick_legacy_2(self, use_latest: bool = False) -> None:
        if self.is_running:
            messagebox.showwarning("提示", "任务正在运行，请稍后。")
            return

        try:
            top_n = self._parse_top_n(self.pick_top_n_entry.get())
            target_time = None if use_latest else normalize_datetime(self.pick_time_entry.get(), as_end=False)
        except Exception as exc:
            messagebox.showerror("参数错误", str(exc))
            return

        self.set_running_state(True)
        if use_latest:
            self.append_log(f"开始命令选股：TopN={top_n}，时间=最新可用时点")
        else:
            self.append_log(f"开始命令选股：TopN={top_n}，时间={target_time}")

        self.worker_thread = threading.Thread(
            target=self._run_stock_pick_worker,
            args=(target_time, top_n),
            daemon=True,
        )
        self.worker_thread.start()

    def start_stock_pick(self, use_latest: bool = False) -> None:
        if self.is_running:
            messagebox.showwarning("提示", "任务正在运行，请稍后。")
            return

        try:
            top_n = self._parse_top_n(self.pick_top_n_entry.get())
            target_time = None if use_latest else normalize_datetime(self.pick_time_entry.get(), as_end=False)
            pick_code = self.pick_code_textbox.get("1.0", "end-1c").strip()
            if self.pick_code_placeholder_active or not pick_code:
                raise ValueError("请先在右侧输入选股代码")
        except Exception as exc:
            messagebox.showerror("参数错误", str(exc))
            return

        self.set_running_state(True)
        if use_latest:
            self.append_log(f"开始命令选股：TopN={top_n}，时间=最新可用时点")
        else:
            self.append_log(f"开始命令选股：TopN={top_n}，时间={target_time}")

        self.worker_thread = threading.Thread(
            target=self._run_stock_pick_worker,
            args=(target_time, top_n, pick_code),
            daemon=True,
        )
        self.worker_thread.start()

    def start_update_latest_data(self) -> None:
        if self.is_running:
            messagebox.showwarning("提示", "任务正在运行，请稍后。")
            return

        self.set_running_state(True)
        self.append_log("开始更新最新数据：日线 + 30分钟 + 因子（增量模式）")
        self.worker_thread = threading.Thread(
            target=self._run_update_latest_data_worker,
            daemon=True,
        )
        self.worker_thread.start()

    def start_auto_setup_env(self) -> None:
        if self.is_running:
            messagebox.showwarning("提示", "任务正在运行，请稍后。")
            return

        script_path = self.base_dir / "scripts" / "auto_setup_env.ps1"
        if not script_path.exists():
            messagebox.showerror("脚本缺失", f"未找到自动配置脚本：{script_path}")
            return

        self.set_running_state(True)
        self.append_log(f"开始自动配置环境：{script_path}")
        self.worker_thread = threading.Thread(
            target=self._run_auto_setup_worker,
            args=(str(script_path),),
            daemon=True,
        )
        self.worker_thread.start()

    def start_backtest(self) -> None:
        if self.is_running:
            messagebox.showwarning("提示", "回测正在运行，请稍候。")
            return

        try:
            start_time = normalize_datetime(self.start_entry.get(), as_end=False)
            end_time = normalize_datetime(self.end_entry.get(), as_end=True)
            if start_time > end_time:
                raise ValueError("回测起始时间不能晚于回测结束时间")
        except Exception as exc:
            messagebox.showerror("时间输入错误", str(exc))
            return

        user_code = self.backtest_code_textbox.get("1.0", "end-1c").strip()
        if self.code_placeholder_active or not user_code:
            messagebox.showerror("策略代码缺失", "请先在策略代码输入区粘贴 Python 策略代码。")
            return

        self.set_running_state(True)
        self.append_log("────────────────────────────────────────────────────────")
        self.append_log(f"开始回测：{start_time} 到 {end_time}")

        self.worker_thread = threading.Thread(
            # 回测在后台线程运行，避免主界面卡死。
            target=self._run_backtest_worker,
            args=(user_code, start_time, end_time, bool(self.rebuild_manifest_var.get())),
            daemon=True,
        )
        self.worker_thread.start()

    def set_running_state(self, running: bool) -> None:
        self.is_running = running
        if running:
            self.run_button.configure(state="disabled")
            self.pick_button.configure(state="disabled")
            self.pick_latest_button.configure(state="disabled")
            if hasattr(self, "auto_env_button"):
                self.auto_env_button.configure(state="disabled")
            self.status_var.set("运行中...")
        else:
            self.run_button.configure(state="normal")
            self.pick_button.configure(state="normal")
            self.pick_latest_button.configure(state="normal")
            if hasattr(self, "auto_env_button"):
                self.auto_env_button.configure(state="normal")
            self.status_var.set("就绪")

    def _run_stock_pick_worker(self, target_time: str | None, top_n: int, pick_code: str) -> None:
        try:
            effective_target = target_time or self._detect_latest_picker_time()
            cross_df = self._build_pick_cross_section(effective_target)
            picked_df = self._apply_pick_code(cross_df, pick_code, top_n)
            codes = picked_df["code"].astype(str).tolist() if not picked_df.empty else []
            self._save_pick_outputs(effective_target, picked_df, codes)
            self.log_queue.put(
                (
                    "pick_done",
                    {
                        "target_time": effective_target,
                        "top_n": top_n,
                        "codes": codes,
                    },
                )
            )
        except Exception:
            self.log_queue.put(("error", traceback.format_exc()))

    @staticmethod
    def _status_counts(summary_df: Any) -> dict[str, int]:
        if summary_df is None or getattr(summary_df, "empty", True):
            return {}
        if "status" not in summary_df.columns:
            return {}
        counts = summary_df["status"].astype(str).value_counts(dropna=False).to_dict()
        return {str(k): int(v) for k, v in counts.items()}

    def _run_update_latest_data_worker(self) -> None:
        try:
            fetcher_cls = self._load_data_fetcher_cls()
            factor_factory_cls = self._load_factor_factory_cls()

            fetcher = fetcher_cls(base_dir=self.base_dir)
            self.log_queue.put(("log", "正在拉取全市场股票列表..."))
            codes = fetcher.get_a_share_codes()
            if not codes:
                raise RuntimeError("未获取到股票列表，无法更新数据")
            self.log_queue.put(("log", f"股票池数量：{len(codes)}"))

            self.log_queue.put(("log", "开始增量更新日线数据..."))
            daily_df = fetcher.fetch_all_daily(codes=codes, incremental=True, max_workers=8)
            daily_path = self.results_dir / "fetch_daily_summary.csv"
            daily_df.to_csv(daily_path, index=False, encoding="utf-8-sig")
            daily_counts = self._status_counts(daily_df)
            self.log_queue.put(("log", f"日线更新完成：{daily_counts}"))

            self.log_queue.put(("log", "开始增量更新30分钟数据..."))
            min30_df = fetcher.fetch_all_30m(codes=codes, incremental=True, max_workers=8)
            min30_path = self.results_dir / "fetch_summary.csv"
            min30_df.to_csv(min30_path, index=False, encoding="utf-8-sig")
            min30_counts = self._status_counts(min30_df)
            self.log_queue.put(("log", f"30分钟更新完成：{min30_counts}"))

            self.log_queue.put(("log", "开始增量更新因子..."))
            factor_factory = factor_factory_cls(base_dir=self.base_dir)
            min30_codes = [p.stem for p in sorted((self.base_dir / "data_base" / "min30").glob("*.parquet"))]
            factor_df = factor_factory.calculate_all(codes=min30_codes, incremental=True)
            factor_path = self.results_dir / "factor_summary.csv"
            factor_df.to_csv(factor_path, index=False, encoding="utf-8-sig")
            factor_counts = self._status_counts(factor_df)
            self.log_queue.put(("log", f"因子更新完成：{factor_counts}"))

            self.log_queue.put(
                (
                    "update_done",
                    {
                        "daily": daily_counts,
                        "min30": min30_counts,
                        "factor": factor_counts,
                    },
                )
            )
        except Exception:
            self.log_queue.put(("error", traceback.format_exc()))

    def _run_auto_setup_worker(self, script_path: str) -> None:
        try:
            cmd = [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                script_path,
                "-BaseDir",
                str(self.base_dir),
            ]
            self.log_queue.put(("log", "执行环境配置脚本..."))
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.base_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                msg = line.strip()
                if msg:
                    self.log_queue.put(("log", msg))
            ret = proc.wait()
            if ret != 0:
                raise RuntimeError(f"自动配置环境失败，退出码={ret}")
            self.log_queue.put(("env_setup_done", {"venv": str(self.base_dir / '.venv' / 'Scripts' / 'python.exe')}))
        except Exception:
            self.log_queue.put(("error", traceback.format_exc()))

    def _build_pick_cross_section(self, target_time: str):
        picker_cls = self._load_stock_picker_cls()
        picker = picker_cls(base_dir=self.base_dir)
        try:
            import pandas as pd
        except Exception as exc:
            raise RuntimeError("缺少 pandas，无法执行选股") from exc

        target_ts = pd.to_datetime(target_time, errors="coerce")
        if pd.isna(target_ts):
            raise ValueError(f"无效的选股时间: {target_time}")

        rows: list[dict[str, Any]] = []
        for one_path in sorted(picker.factor_dir.glob("*.parquet")):
            row = picker_cls._read_exact_row(one_path, target_ts)
            if row is None:
                continue
            data = row.to_dict()
            data["code"] = str(one_path.stem).zfill(6)
            rows.append(data)

        if not rows:
            raise RuntimeError(f"在 {target_time} 未找到可选股截面数据")

        df = pd.DataFrame(rows)
        if "code" not in df.columns:
            raise RuntimeError("截面数据缺少 code 列")
        return df

    def _apply_pick_code(self, cross_df, pick_code: str, top_n: int):
        try:
            import pandas as pd
        except Exception as exc:
            raise RuntimeError("缺少 pandas，无法执行选股代码") from exc

        safe_builtins: dict[str, Any] = {
            "abs": abs,
            "all": all,
            "any": any,
            "enumerate": enumerate,
            "filter": filter,
            "map": map,
            "min": min,
            "max": max,
            "round": round,
            "len": len,
            "sum": sum,
            "range": range,
            "sorted": sorted,
            "zip": zip,
            "int": int,
            "float": float,
            "str": str,
            "bool": bool,
            "dict": dict,
            "list": list,
            "set": set,
            "tuple": tuple,
            "print": print,
            "__import__": __import__,
        }

        scope: dict[str, Any] = {"__builtins__": safe_builtins, "pd": pd}
        exec(compile(pick_code, "<user_pick_code>", "exec"), scope, scope)

        pick_fn = scope.get("pick")
        if not callable(pick_fn):
            raise ValueError("选股代码必须提供 pick(df) 函数")

        result = pick_fn(cross_df.copy())
        if result is None:
            raise ValueError("pick(df) 不能返回空，请返回 DataFrame 或 list")

        if isinstance(result, pd.DataFrame):
            out_df = result.copy()
        elif isinstance(result, (list, tuple, set)):
            out_df = pd.DataFrame({"code": [str(x).zfill(6) for x in result]})
        else:
            raise ValueError("pick(df) 返回值类型不支持，仅支持 DataFrame 或 list")

        if "code" not in out_df.columns:
            raise ValueError("选股结果缺少 code 列")

        out_df["code"] = out_df["code"].astype(str).str.zfill(6)
        out_df = out_df.drop_duplicates(subset=["code"], keep="first").head(top_n).reset_index(drop=True)
        return out_df

    def _save_pick_outputs(self, target_time: str, picked_df, codes: list[str]) -> None:
        stamp = datetime.strptime(target_time, "%Y-%m-%d %H:%M:%S").strftime("%Y%m%d_%H%M%S")
        csv_path = self.results_dir / f"picked_{stamp}.csv"
        txt_path = self.results_dir / f"picked_codes_{stamp}.txt"
        picked_df.to_csv(csv_path, index=False, encoding="utf-8-sig")
        txt_path.write_text("\n".join(codes), encoding="utf-8")

    def _run_backtest_worker(self, user_code: str, start_time: str, end_time: str, rebuild_manifest: bool) -> None:
        try:
            if self._is_jq_style_strategy(user_code):
                self.log_queue.put(("log", "检测到聚宽(JQData)策略，已切换本地兼容回测模式（无需 jqdata/talib）。"))
                jq_params = self._extract_jq_style_params(user_code=user_code)
                metrics = self._run_jq_style_backtest(
                    security=jq_params["security"],
                    initial_stage=jq_params["initial_stage"],
                    start_time=start_time,
                    end_time=end_time,
                )
                self.log_queue.put(("done", metrics))
                return

            # 1) 加载默认配置 2) 套用用户代码 3) 写运行配置 4) 调用策略引擎。
            base_config = self._load_default_strategy()
            runtime_config = self._apply_user_code(base_config=base_config, user_code=user_code)
            self.runtime_config_path.write_text(
                yaml.safe_dump(runtime_config, sort_keys=False, allow_unicode=True),
                encoding="utf-8",
            )
            self.log_queue.put(("log", f"已生成运行配置：{self.runtime_config_path}"))

            strategy_engine_cls = self._load_strategy_engine_cls()
            engine = strategy_engine_cls(base_dir=self.base_dir, config_path=self.runtime_config_path)
            metrics = engine.run(start_date=start_time, end_date=end_time, rebuild_manifest=rebuild_manifest)

            self.log_queue.put(("done", metrics))
        except Exception:
            self.log_queue.put(("error", traceback.format_exc()))

    @staticmethod
    def _is_jq_style_strategy(user_code: str) -> bool:
        text = user_code or ""
        markers = [
            "from jqdata import *",
            "def initialize(",
            "order_value(",
            "order_target(",
            "run_daily(",
        ]
        hit = sum(1 for one in markers if one in text)
        return hit >= 2

    @staticmethod
    def _extract_jq_style_params(user_code: str) -> dict[str, str]:
        text = user_code or ""
        security = "300750"
        initial_stage = "2nd"

        sec_match = re.search(r"g\.security\s*=\s*['\"]\s*([0-9]{6})(?:\.[A-Za-z]+)?\s*['\"]", text)
        if sec_match:
            security = sec_match.group(1)

        stage_match = re.search(r"g\.stage\s*=\s*['\"]\s*(2nd|3rd)\s*['\"]", text)
        if stage_match:
            initial_stage = stage_match.group(1)

        return {"security": security, "initial_stage": initial_stage}

    def _run_jq_style_backtest(
        self,
        security: str,
        initial_stage: str,
        start_time: str,
        end_time: str,
    ) -> dict[str, Any]:
        jq_cls = self._load_jq_backtester_cls()
        bt = jq_cls(
            base_dir=self.base_dir,
            security=security,
        )
        metrics = bt.run(
            start_date=start_time,
            end_date=end_time,
            initial_stage=initial_stage,
        )
        return metrics

    @staticmethod
    def _parse_top_n(raw: str) -> int:
        text = (raw or "").strip()
        if not text:
            return 5
        value = int(text)
        if value <= 0:
            raise ValueError("TopN 必须大于 0")
        return value

    def _detect_latest_picker_time(self) -> str:
        manifest_path = self.results_dir / "factor_manifest.csv"
        latest_dt: datetime | None = None

        if manifest_path.exists():
            with manifest_path.open("r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    raw = str(row.get("end_ts", "")).strip()
                    if not raw:
                        continue
                    try:
                        one = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
                    except ValueError:
                        continue
                    if latest_dt is None or one > latest_dt:
                        latest_dt = one

        if latest_dt is not None:
            return latest_dt.strftime("%Y-%m-%d %H:%M:%S")

        picker_cls = self._load_stock_picker_cls()
        picker = picker_cls(base_dir=self.base_dir)
        try:
            import pandas as pd
        except Exception as exc:
            raise RuntimeError("缺少 pandas，无法解析最新时间") from exc

        for one_path in sorted(picker.factor_dir.glob("*.parquet")):
            try:
                df = pd.read_parquet(one_path, columns=["timestamp"])
            except Exception:
                continue
            if df.empty or "timestamp" not in df.columns:
                continue
            ts = pd.to_datetime(df["timestamp"], errors="coerce").dropna()
            if ts.empty:
                continue
            one = ts.max().to_pydatetime()
            if latest_dt is None or one > latest_dt:
                latest_dt = one

        if latest_dt is None:
            raise RuntimeError("未能从因子文件中找到最新时间")
        return latest_dt.strftime("%Y-%m-%d %H:%M:%S")

    def _load_default_strategy(self) -> dict[str, Any]:
        if not self.default_strategy_path.exists():
            raise FileNotFoundError(f"找不到策略配置文件：{self.default_strategy_path}")
        cfg = yaml.safe_load(self.default_strategy_path.read_text(encoding="utf-8")) or {}
        if not isinstance(cfg, dict):
            raise ValueError("strategy.yaml 顶层结构必须是字典")
        return cfg

    def _apply_user_code(self, base_config: dict[str, Any], user_code: str) -> dict[str, Any]:
        safe_builtins: dict[str, Any] = {
            "abs": abs,
            "all": all,
            "any": any,
            "enumerate": enumerate,
            "filter": filter,
            "map": map,
            "min": min,
            "max": max,
            "round": round,
            "len": len,
            "sum": sum,
            "range": range,
            "sorted": sorted,
            "zip": zip,
            "int": int,
            "float": float,
            "str": str,
            "bool": bool,
            "dict": dict,
            "list": list,
            "set": set,
            "tuple": tuple,
            "print": print,
            "__import__": __import__,
        }
        scope: dict[str, Any] = {"__builtins__": safe_builtins}
        exec(compile(user_code, "<user_strategy_code>", "exec"), scope, scope)

        if callable(scope.get("customize")):
            candidate = copy.deepcopy(base_config)
            result = scope["customize"](candidate)
            final_cfg = candidate if result is None else result
        elif isinstance(scope.get("CONFIG_PATCH"), dict):
            final_cfg = deep_merge(copy.deepcopy(base_config), scope["CONFIG_PATCH"])
        elif isinstance(scope.get("CONFIG"), dict):
            final_cfg = scope["CONFIG"]
        else:
            final_cfg = copy.deepcopy(base_config)
            buy_expr = scope.get("BUY_EXPR")
            sell_expr = scope.get("SELL_EXPR")
            if isinstance(buy_expr, str):
                final_cfg.setdefault("conditions", {})
                final_cfg["conditions"]["buy"] = buy_expr
            if isinstance(sell_expr, str):
                final_cfg.setdefault("conditions", {})
                final_cfg["conditions"]["sell"] = sell_expr
            if not isinstance(buy_expr, str) and not isinstance(sell_expr, str):
                raise ValueError("代码必须提供 customize(config)、CONFIG_PATCH、CONFIG、BUY_EXPR 或 SELL_EXPR。")

        if not isinstance(final_cfg, dict):
            raise ValueError("策略配置必须是字典类型")
        return final_cfg

    def _load_strategy_engine_cls(self):
        script_path = self.base_dir / "scripts" / "05_strategy_engine.py"
        if not script_path.exists():
            raise FileNotFoundError(f"找不到回测引擎文件：{script_path}")

        scripts_dir = str(script_path.parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)

        module_name = "strategy_engine_runtime"
        spec = importlib.util.spec_from_file_location(module_name, script_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载模块：{script_path}")
        module = importlib.util.module_from_spec(spec)
        # Python 3.13 下 dataclass 在执行期会访问 sys.modules[cls.__module__]。
        # 动态加载前先注册可避免 AttributeError: NoneType has no attribute '__dict__'。
        sys.modules[module_name] = module
        spec.loader.exec_module(module)

        strategy_engine_cls = getattr(module, "StrategyEngine", None)
        if strategy_engine_cls is None:
            raise RuntimeError("05_strategy_engine.py 中未找到 StrategyEngine 类")
        return strategy_engine_cls

    def _load_jq_backtester_cls(self):
        script_path = self.base_dir / "scripts" / "06_jq_style_backtest.py"
        if not script_path.exists():
            raise FileNotFoundError(f"找不到 JQ 回测引擎文件：{script_path}")

        scripts_dir = str(script_path.parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)

        module_name = "jq_style_backtest_runtime"
        spec = importlib.util.spec_from_file_location(module_name, script_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载模块：{script_path}")
        module = importlib.util.module_from_spec(spec)
        # 见 _load_strategy_engine_cls 中的说明；JQ 引擎里也有 dataclass。
        sys.modules[module_name] = module
        spec.loader.exec_module(module)

        jq_backtester_cls = getattr(module, "JQStyleBacktester", None)
        if jq_backtester_cls is None:
            raise RuntimeError("06_jq_style_backtest.py 中未找到 JQStyleBacktester 类")
        return jq_backtester_cls

    def _load_stock_picker_cls(self):
        script_path = self.base_dir / "scripts" / "03_stock_picker.py"
        if not script_path.exists():
            raise FileNotFoundError(f"未找到选股脚本：{script_path}")

        scripts_dir = str(script_path.parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)

        module_name = "stock_picker_runtime"
        spec = importlib.util.spec_from_file_location(module_name, script_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载模块：{script_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)

        stock_picker_cls = getattr(module, "CrossSectionalPicker", None)
        if stock_picker_cls is None:
            raise RuntimeError("03_stock_picker.py 中未找到 CrossSectionalPicker 类")
        return stock_picker_cls

    def _load_data_fetcher_cls(self):
        script_path = self.base_dir / "scripts" / "01_data_fetcher.py"
        if not script_path.exists():
            raise FileNotFoundError(f"未找到数据抓取脚本：{script_path}")

        scripts_dir = str(script_path.parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)

        module_name = "data_fetcher_runtime"
        spec = importlib.util.spec_from_file_location(module_name, script_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载模块：{script_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)

        fetcher_cls = getattr(module, "DataFetcher", None)
        if fetcher_cls is None:
            raise RuntimeError("01_data_fetcher.py 中未找到 DataFetcher 类")
        return fetcher_cls

    def _load_factor_factory_cls(self):
        script_path = self.base_dir / "scripts" / "02_factor_calculator.py"
        if not script_path.exists():
            raise FileNotFoundError(f"未找到因子脚本：{script_path}")

        scripts_dir = str(script_path.parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)

        module_name = "factor_factory_runtime"
        spec = importlib.util.spec_from_file_location(module_name, script_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载模块：{script_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)

        factor_factory_cls = getattr(module, "FactorFactory", None)
        if factor_factory_cls is None:
            raise RuntimeError("02_factor_calculator.py 中未找到 FactorFactory 类")
        return factor_factory_cls

    def _poll_queue(self) -> None:
        # 主线程轮询队列，安全更新 UI。
        while True:
            try:
                event, payload = self.log_queue.get_nowait()
            except queue.Empty:
                break

            if event == "log":
                self.append_log(str(payload))
            elif event == "pick_done":
                info = payload if isinstance(payload, dict) else {}
                target_time = str(info.get("target_time", ""))
                top_n = int(info.get("top_n", 0))
                codes = info.get("codes", [])
                if not isinstance(codes, list):
                    codes = []
                self.append_log(f"命令选股完成：TopN={top_n}，时间={target_time}")
                self.append_log(f"选股结果：{codes}")
                self.set_running_state(False)
                messagebox.showinfo("完成", f"选股已完成，命中 {len(codes)} 只")
            elif event == "update_done":
                info = payload if isinstance(payload, dict) else {}
                self.append_log("最新数据更新完成。")
                self.append_log(f"日线汇总：{info.get('daily', {})}")
                self.append_log(f"30分钟汇总：{info.get('min30', {})}")
                self.append_log(f"因子汇总：{info.get('factor', {})}")
                self.set_running_state(False)
                messagebox.showinfo("完成", "最新数据已更新完成，可直接执行选股/回测。")
            elif event == "env_setup_done":
                info = payload if isinstance(payload, dict) else {}
                self.append_log("自动配置环境完成。")
                self.append_log(f"建议解释器：{info.get('venv', '')}")
                self.set_running_state(False)
                messagebox.showinfo("完成", "自动配置环境已完成。")
            elif event == "done":
                metrics = payload if isinstance(payload, dict) else {}
                self.append_log("回测完成。")
                self.append_log(self._format_metrics_zh(metrics))
                self.set_running_state(False)
                messagebox.showinfo("完成", "回测已完成，可点击“查看回测结果”。")
            elif event == "error":
                self.append_log("回测失败，详细错误如下：")
                self.append_log(str(payload))
                self.set_running_state(False)
                messagebox.showerror("运行失败", "请查看运行日志中的报错详情。")

        self.after(120, self._poll_queue)

    @staticmethod
    def _format_metrics_zh(metrics: dict[str, Any]) -> str:
        if not metrics:
            return "未返回指标结果。"

        initial_cash = float(metrics.get("initial_cash", 0.0))
        final_equity = float(metrics.get("final_equity", 0.0))
        total_return = float(metrics.get("total_return", 0.0))
        benchmark_return = float(metrics.get("benchmark_return", 0.0))
        excess_return = float(metrics.get("excess_return", 0.0))
        max_drawdown = float(metrics.get("max_drawdown", 0.0))
        win_rate = float(metrics.get("win_rate", 0.0))
        closed_trades = int(metrics.get("total_closed_trades", 0))

        if excess_return > 0:
            benchmark_cmp = "跑赢大盘"
        elif excess_return < 0:
            benchmark_cmp = "跑输大盘"
        else:
            benchmark_cmp = "与大盘持平"

        return (
            f"初始资金：{initial_cash:,.2f}\n"
            f"最终资金：{final_equity:,.2f}\n"
            f"收益率：{total_return:.2%}\n"
            f"基准收益率：{benchmark_return:.2%}\n"
            f"相对收益：{excess_return:.2%}（{benchmark_cmp}）\n"
            f"最大回撤：{max_drawdown:.2%}\n"
            f"胜率：{win_rate:.2%}\n"
            f"平仓交易数：{closed_trades}"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="苹果风中文量化回测界面")
    parser.add_argument("--base-dir", default=None, help="项目根目录")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    app = AppleStyleBacktestApp(base_dir=detect_base_dir(args.base_dir))
    app.mainloop()


if __name__ == "__main__":
    main()
