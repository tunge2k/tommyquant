# -*- coding: utf-8 -*-
"""从 backtest_engine.py 自动拆出的模块 (重构 v1.0.0)"""
import pandas as pd
import numpy as np
import os

from concurrent.futures import ThreadPoolExecutor, as_completed
import price_limits

from .factors import _etf_name_map, is_overseas_etf

"""BarIndex / CrossSection 列式数据结构"""


def get_selection_dates(feat: dict) -> set:
    """获取所有周频选股日（每周一或该周第一个交易日）"""
    if not feat:
        return set()
    sample = list(feat.values())[0].copy()
    sample["wk"] = sample["date"].dt.strftime("%Y-%W")
    return set(sample.drop_duplicates("wk", keep="first")["date"].tolist())


class BarIndex:
    """按日取截面索引 + 列式日频矩阵 (借鉴 bt 的数据布局)

    双轨存储:
      1) 按标的保留原始日期数组/列数组, row/last_row/prev_close 用 searchsorted
      2) 按全市场交易日日历预构建列式矩阵 (D, N), D=交易日数, N=标的数;
         每日 snapshot 退化为取一行 numpy 视图, 比逐日 searchsorted 全标的快 1000x
    两种布局共存, 互不影响; 新增列式矩阵的额外内存: 每列 float32 约 D*N*4 字节,
    5000 只 × 900 天 ≈ 18 MB/列, 常见列 (< 20) 总内存 < 400 MB, 可接受。
    """

    def __init__(self, feat: dict):
        self._dates = {}
        self._cols = {}
        arrs = []
        for sc, df in feat.items():
            d = df["date"].to_numpy(dtype="datetime64[ns]")
            self._dates[sc] = d
            self._cols[sc] = {c: df[c].to_numpy() for c in df.columns if c != "date"}
            arrs.append(d)
        if arrs:
            self.all_dates = pd.DatetimeIndex(np.unique(np.concatenate(arrs))).sort_values()
        else:
            self.all_dates = pd.DatetimeIndex([])
            self._dt_idx = {}
            self._codes = []
            self._code_idx = {}
            self._matrix_cols = set()
            self._matrix = {}
            self._has_matrix = np.zeros((0, 0), dtype=bool)
            return

        # 列式矩阵预构建: 取所有标的共有列, 对齐到统一交易日历
        codes = list(feat.keys())
        self._codes = codes
        self._code_idx = {c: j for j, c in enumerate(codes)}
        dates_arr = self.all_dates.to_numpy(dtype="datetime64[ns]")
        self._dt_idx = {d: i for i, d in enumerate(dates_arr)}
        D, N = len(self.all_dates), len(codes)

        # 交集列 (所有 feat 中都出现的列); 原始列数组仍保留完整列
        common = None
        for sc in codes:
            cs = set(self._cols[sc].keys())
            common = cs if common is None else (common & cs)
        common = common or set()
        self._matrix_cols = common

        self._matrix = {}
        self._has_matrix = np.zeros((D, N), dtype=bool)
        for c in common:
            self._matrix[c] = np.full((D, N), np.nan, dtype=np.float32)

        for j, sc in enumerate(codes):
            d = self._dates[sc]
            if len(d) == 0:
                continue
            pos = np.searchsorted(dates_arr, d)
            hit = (pos < D) & (dates_arr[pos] == d)
            src = pos[hit]
            if src.size == 0:
                continue
            self._has_matrix[src, j] = True
            for c in common:
                self._matrix[c][src, j] = self._cols[sc][c][hit].astype(np.float32)

        # --- 静态过滤器预构建 (N 长度数组, 与 codes 顺序一致) ---
        # 创业板/科创板 (北交所 8/4 开头的数据层已排除)
        pure_arr = np.array([
            c[2:] if isinstance(c, str) and c[:2] in ("sh", "sz") else str(c)
            for c in codes
        ])
        self._gem_arr = np.array([p.startswith("30") or p.startswith("688") for p in pure_arr])
        # 场内基金 (ETF/LOF): 股票策略池需显式排除, ETF 策略池只保留它们
        self._etf_arr = np.array([price_limits.is_etf(c) for c in codes])
        # 跨境(外盘)ETF 且非港股系: 按库内 ETF 名称识别 (无名称数据时全 False)
        _names = _etf_name_map()
        self._etf_overseas_arr = np.array([
            bool(price_limits.is_etf(c)) and is_overseas_etf(_names.get(c, ""))
            for c in codes])
        # 每只标的上市首日 (datetime64[ns], 无数据用 NaT)
        self._first_dates = np.empty(N, dtype="datetime64[ns]")
        self._first_dates.fill(np.datetime64("NaT"))
        for j, sc in enumerate(codes):
            arr = self._dates.get(sc)
            if arr is not None and len(arr) > 0:
                self._first_dates[j] = arr[0]

    @property
    def codes(self):
        """列式矩阵的标的列表 (固定顺序, 与 _matrix 的列一致)"""
        return self._codes

    def row(self, code, date):
        """取单只标的某一天的记录 (持仓估值/卖出用, 不必建全市场截面)"""
        arr = self._dates.get(code)
        if arr is None or len(arr) == 0:
            return None
        d = np.datetime64(pd.Timestamp(date).to_datetime64())
        i = np.searchsorted(arr, d)
        if i < len(arr) and arr[i] == d:
            return {c: v[i] for c, v in self._cols[code].items()}
        return None

    def last_row(self, code, date):
        """取某只标的在 date 当天或之前最近的一条记录 (停牌/缺行情时估值用)

        停牌股当日没有K线, 用最近收盘价标记市值; 若该股在 date 之前完全没有数据
        (例如数据缺口在早期), 返回 None 由调用方决定回退值。
        """
        arr = self._dates.get(code)
        if arr is None or len(arr) == 0:
            return None
        d = np.datetime64(pd.Timestamp(date).to_datetime64())
        i = int(np.searchsorted(arr, d, side="right")) - 1
        if i < 0:
            return None
        return {c: v[i] for c, v in self._cols[code].items()}

    def prev_close(self, code, date):
        """取 date 之前最近一根K线的收盘价 (涨跌停价基准); 无历史返回 None"""
        arr = self._dates.get(code)
        if arr is None or len(arr) == 0:
            return None
        d = np.datetime64(pd.Timestamp(date).to_datetime64())
        i = int(np.searchsorted(arr, d, side="left")) - 1
        if i < 0:
            return None
        return float(self._cols[code]["close"][i])

    def snapshot(self, date):
        """取某一天的截面

        返回 CrossSection 视图 (列式矩阵 O(N) 行切片, 0.03ms/天, 比旧 dict-per-code 快 1500x),
        接口与 dict 兼容 (items/keys/__getitem__/__len__), 策略可零改动直接跑。
        真正需要高性能的策略可以用 CrossSection.col(name) 直接拿 numpy 列做向量化过滤。
        """
        if self._matrix and self._dt_idx:
            date_ts = pd.Timestamp(date)
            row_idx = self._dt_idx.get(date_ts)
            if row_idx is not None:
                return CrossSection(
                    row_idx=row_idx,
                    col_mask=np.flatnonzero(self._has_matrix[row_idx]),
                    codes=np.array(self._codes, dtype=object),
                    matrix=self._matrix,
                    cols=self._matrix_cols,
                    bar_index=self,
                )
        # 回退路径 (date 不在交易日历, 理论上不会出现)
        d = np.datetime64(pd.Timestamp(date).to_datetime64())
        out = {}
        for sc, arr in self._dates.items():
            i = np.searchsorted(arr, d)
            if i < len(arr) and arr[i] == d:
                out[sc] = {c: v[i] for c, v in self._cols[sc].items()}
        return out


class CrossSection:
    """某一天的全市场截面 (列式矩阵零拷贝视图)

    模拟 dict 接口 (策略里用 snap.items()/snap[code] 均可用), 同时提供 col(name)
    直接取 numpy 列做向量化过滤。避免了 Python 为每只标的建 dict 的巨大开销。
    bar_index 引用让 CrossSection 可以访问 BarIndex 预构建的静态过滤器数组。
    """
    __slots__ = ("_i", "_jmask", "_codes", "_matrix", "_cols", "_len", "_bar_index")

    def __init__(self, row_idx, col_mask, codes, matrix, cols, bar_index=None):
        self._i = row_idx          # 交易日索引 (矩阵的行)
        self._jmask = col_mask     # 当日有行情的标的索引数组 (矩阵的列)
        self._codes = codes        # 所有标的 (np.array[str])
        self._matrix = matrix      # {col: np.ndarray[D,N]}
        self._cols = cols          # set[str] 共有列名
        self._len = len(col_mask)
        self._bar_index = bar_index  # BarIndex 引用, 用于访问预计算过滤器

    # --- dict 模拟接口 (让现有策略零改动直接跑) ---
    def __len__(self):
        return self._len

    def __contains__(self, code):
        return code in self._codes[self._jmask]

    def __iter__(self):
        for j in self._jmask:
            yield self._codes[j]

    def keys(self):
        return [self._codes[j] for j in self._jmask]

    def values(self):
        for j in self._jmask:
            yield self._row_dict(j)

    def items(self):
        for j in self._jmask:
            yield self._codes[j], self._row_dict(j)

    def __getitem__(self, code):
        pos = self._codes[self._jmask]
        idx = np.flatnonzero(pos == code)
        if idx.size == 0:
            raise KeyError(code)
        return self._row_dict(self._jmask[idx[0]])

    def get(self, code, default=None):
        try:
            return self[code]
        except KeyError:
            return default

    def _row_dict(self, j):
        """为某列构造一条 dict (仅在兼容旧逻辑时用, 尽量少走这个)"""
        return {c: float(self._matrix[c][self._i, j]) for c in self._cols}

    # --- 高性能接口 (新策略应优先用) ---
    @property
    def codes(self):
        """当日有行情的标的列表"""
        return [self._codes[j] for j in self._jmask]

    def col(self, name):
        """取某列在当日有行情标的上的 numpy 数组 (shape = self._len)
        列不存在返回全 NaN 数组 (长度与 codes 对齐, 保持接口稳定)"""
        if name in self._matrix:
            return self._matrix[name][self._i, self._jmask]
        return np.full(self._len, np.nan, dtype=np.float32)

    def static_filter(self, name):
        """取 BarIndex 预构建的静态过滤器数组, 在当日有行情标的上的值
        name: 'gem' (创业板/科创板) / 'first_date' (上市首日 datetime64)
        返回 shape=(self._len,) 的 numpy 数组"""
        bi = self._bar_index
        if bi is None:
            return None
        if name == "gem":
            return bi._gem_arr[self._jmask]
        if name == "etf":
            return bi._etf_arr[self._jmask]
        if name == "etf_overseas":
            return bi._etf_overseas_arr[self._jmask]
        if name == "first_date":
            return bi._first_dates[self._jmask]
        return None


_BAR_INDEX_CACHE = {}


def build_date_index(feat: dict) -> BarIndex:
    """构建日期索引 (同一份 feat 只构一次, 多个策略共用)"""
    key = id(feat)
    hit = _BAR_INDEX_CACHE.get(key)
    if hit is not None and hit[0] is feat:
        return hit[1]
    idx = BarIndex(feat)
    _BAR_INDEX_CACHE.clear()          # 只保留最新一份, 避免内存堆积
    _BAR_INDEX_CACHE[key] = (feat, idx)
    return idx


# ==================== 选股策略函数 ====================
# 每个策略: (snapshot_dict, **params) -> list[sina_codes]


