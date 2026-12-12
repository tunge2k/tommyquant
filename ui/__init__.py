"""ui 包: 前端共享层 (i18n / theme / constants / data / charts / widgets)

页面模块用 `from ui import *` 取全部共享名; __all__ 显式列出含下划线名。
"""
from ui.i18n import *   # noqa
from ui.theme import *   # noqa
from ui.constants import *   # noqa
from ui.data import *   # noqa
from ui.charts import *   # noqa
from ui.widgets import *   # noqa
from ui.constants import _parse_series, _parse_codes   # noqa
from ui.constants import _bt_settings_snapshot, _load_bt_settings, _persist_bt_settings, _restore_bt_settings, _settings_from_params, _restore_cost_settings, _APPLY_KEYS, _init_session_defaults, _load_bt_settings_once   # noqa
from ui.data import _cost_str, _bt_params, _bt_sig, _run_backtest_params, _bt_result_from_rec, load_or_run_backtest, _goto, run_backtest_auto, fastbt   # noqa
from ui.charts import _em_secid, _fmt_px, _pc, _benchmark_align, _bench_extra, _metric_panel, _chart_equity, _chart_drawdown, _chart_daily   # noqa
from ui.widgets import _render_etf_rebalance_validation, _render_etf_grid_validation, _render_top_nav, _MARKET_CARDS_HTML, _POSITIONS_HTML, _PICKS_HTML, _LIVE_HOLDINGS_HTML, _auto_height, _class_strategy_from_state, _make_segment_runner, _scan_values, _render_robust_panel, ROBUST_SCAN_PARAMS   # noqa

# 页面块常用的根级模块与第三方名
import streamlit as st   # noqa
import pandas as pd   # noqa
import numpy as np   # noqa
import plotly.graph_objects as go   # noqa
from plotly.subplots import make_subplots   # noqa
from datetime import datetime, timedelta   # noqa
import os   # noqa
import json   # noqa
import time   # noqa
import threading   # noqa
import shutil   # noqa
import sqlite3   # noqa
import data_store   # noqa
import news_fetcher   # noqa
import perf_report   # noqa
import price_limits   # noqa
import robust_backtest as rb   # noqa
import bt_best_state as bbs   # noqa
from backtest_engine import (   # noqa
    STRATEGIES, run_backtest, get_today_picks,
    serialize_result, deserialize_result,
    MarketCapStrategy,
)
from world_map_countries import COUNTRY_PATHS, TRACKED_COUNTRIES   # noqa

__all__ = [
    # i18n
    "FLAT_NAV", "MAIN_PAGES", "STRATEGY_SUBPAGES", "MORE_SUBPAGES", "I18N",
    "lang", "t", "page_label", "hero",
    # theme
    "fmt_money", "market_colors", "paint_colors", "inject_css",
    # constants
    "VISIBLE_STRATEGIES", "CLASS_STRATEGIES", "STRATEGY_NAMES", "DASH_STRATEGIES",
    "PICK_STRATEGIES", "PICK_ETF_STRATEGIES",
    "SWEEP_TUNABLES", "CLOSE_TIME_DISPLAY", "FILL_REASON_LABELS",
    "_parse_series", "_parse_codes",
    "DEFAULT_END", "DEFAULT_START_MC", "DEFAULT_START_ETF", "DEFAULT_START_ERC",
    "DEFAULTS", "BT_PARAM_DEFAULTS",
    "_bt_settings_snapshot", "_load_bt_settings", "_persist_bt_settings",
    "_restore_bt_settings", "_settings_from_params", "_restore_cost_settings",
    "_APPLY_KEYS", "_init_session_defaults", "_load_bt_settings_once",
    # data
    "DATA_FINGERPRINT", "get_feat_data", "require_data", "request_strategy_data",
    "get_cost_params", "get_limit_rules", "_cost_str", "_bt_params", "_bt_sig",
    "_run_backtest_params", "_bt_result_from_rec", "load_or_run_backtest", "_goto",
    "run_backtest_auto", "fastbt",
    # charts
    "_em_secid", "_fmt_px", "_pc", "_benchmark_align", "_bench_extra",
    "_metric_panel", "_chart_equity", "_chart_drawdown", "_chart_daily",
    # widgets
    "_render_etf_rebalance_validation", "_render_etf_grid_validation",
    "_render_top_nav", "_MARKET_CARDS_HTML", "_POSITIONS_HTML", "_PICKS_HTML",
    "_LIVE_HOLDINGS_HTML", "_auto_height", "_class_strategy_from_state",
    "_make_segment_runner", "_scan_values", "_render_robust_panel",
    "ROBUST_SCAN_PARAMS",
    # 根级模块
    "st", "pd", "np", "go", "make_subplots", "datetime", "timedelta",
    "os", "json", "time", "threading", "shutil", "sqlite3",
    "data_store", "news_fetcher", "perf_report", "price_limits", "rb", "bbs",
    "STRATEGIES", "run_backtest", "get_today_picks", "serialize_result",
    "deserialize_result", "MarketCapStrategy", "COUNTRY_PATHS", "TRACKED_COUNTRIES",
]
