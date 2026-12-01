"""宏观数据源 —— AKShare 主源 + 中债官方备份 + etf.whatsid.me 第三参考

三源定位 (与 TickPlus/通达信 的「一主一备」同思路, 但宏观只做展示):
  akshare   主源:   GDP/CPI/PPI/M2 (国家统计局口径) + 中美国债日频 (bond_zh_us_rate)
  chinabond 备份:   中债国债收益率曲线 10Y (官方, bond_china_yield 封装)
  whatsid   第三参: 10Y国债/全市场PE/红利股息率/融资余额 (个人站自算口径, 仅供互验)

设计约束:
  - 仅落库 + 页面展示, 不接入任何策略触发 (业务原则: 展示不违反低买高卖);
  - 单源失败不影响其他源 (各自独立 try, 返回各自行数);
  - 同一序列 (treasury_10y 等) 多 source 并存, 页面做三源互验。

运行: py -3.13 -X utf8 -c "import macro_source; print(macro_source.sync_macro())"
"""
from __future__ import annotations

import math
import re
from datetime import datetime

import data_store

WHATSID_MACRO_URL = "https://etf.whatsid.me/api/macro/history"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _is_num(v) -> bool:
    """有效数值 (排除 None/NaN/inf)"""
    try:
        return v is not None and math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def _quarter_end(label: str) -> str | None:
    """'2026年第1-3季度' / '2026年第1季度' -> 季度末日 YYYY-MM-DD"""
    m = re.match(r"(\d{4})年第1?-(\d)季度", label) or re.match(r"(\d{4})年第(\d)季度", label)
    if not m:
        return None
    year, q = int(m.group(1)), int(m.group(2))
    if not 1 <= q <= 4:
        return None
    return f"{year}-{q * 3:02d}-{['31', '30', '30', '31'][q - 1]}"


def _month_end(label: str) -> str | None:
    """'2026年10月份' / '2026.10' -> 月末 YYYY-MM-DD"""
    m = re.match(r"(\d{4})年(\d{1,2})月份", label)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
    else:
        m = re.match(r"(\d{4})\.(\d{1,2})$", str(label).strip())
        if not m:
            return None
        y, mo = int(m.group(1)), int(m.group(2))
    if not 1 <= mo <= 12:
        return None
    # 月末: 下月1日 - 1天
    if mo == 12:
        y2, m2 = y + 1, 1
    else:
        y2, m2 = y, mo + 1
    from datetime import timedelta
    return (datetime(y2, m2, 1) - timedelta(days=1)).strftime("%Y-%m-%d")


# ==================== 主源: AKShare ====================

def fetch_akshare() -> dict:
    """AKShare 主源: {series: [(date, value), ...]}, 单接口失败只丢该序列"""
    import akshare as ak
    out: dict = {}

    # GDP 同比 (季度)
    try:
        df = ak.macro_china_gdp()
        pts = []
        for _, r in df.iterrows():
            d = _quarter_end(str(r.get("季度", "")))
            v = r.get("国内生产总值-同比增长")
            if d and _is_num(v):
                pts.append((d, float(v)))
        if pts:
            out["gdp_yoy"] = pts
    except Exception:
        pass

    # CPI 同比 (月度, 全国当月)
    try:
        df = ak.macro_china_cpi()
        pts = []
        for _, r in df.iterrows():
            d = _month_end(str(r.get("月份", "")))
            v = r.get("全国-同比增长")
            if d and _is_num(v):
                pts.append((d, float(v)))
        if pts:
            out["cpi_yoy"] = pts
    except Exception:
        pass

    # PPI 同比 (月度)
    try:
        df = ak.macro_china_ppi()
        pts = []
        for _, r in df.iterrows():
            d = _month_end(str(r.get("月份", "")))
            v = r.get("当月同比增长")
            if d and _is_num(v):
                pts.append((d, float(v)))
        if pts:
            out["ppi_yoy"] = pts
    except Exception:
        pass

    # M2 同比 (月度); 接口名跨版本候选 (1.16=money_supply, 1.20=money_supply_em)
    try:
        df = None
        for name in ("macro_china_money_supply", "macro_china_money_supply_em",
                     "macro_china_money_supply_sina", "macro_china_supply_of_money"):
            fn = getattr(ak, name, None)
            if fn is None:
                continue
            try:
                df = fn()
                break
            except Exception:
                continue
        if df is not None:
            col = ("货币和准货币(M2)-同比增长" if "货币和准货币(M2)-同比增长" in df.columns
                   else "货币和准货币（广义货币M2）同比增长")
            date_col = "月份" if "月份" in df.columns else "统计时间"
            pts = []
            for _, r in df.iterrows():
                d = _month_end(str(r.get(date_col, "")))
                v = r.get(col)
                if d and _is_num(v):
                    pts.append((d, float(v)))
            if pts:
                out["m2_yoy"] = pts
    except Exception:
        pass

    # 中美国债收益率 + 利差 (日频); 接口名跨版本候选 (1.16=bond_zh_us_rate, 1.20=bond_zh_us_yield_em)
    try:
        df = None
        for name in ("bond_zh_us_rate", "bond_zh_us_yield_em"):
            fn = getattr(ak, name, None)
            if fn is None:
                continue
            try:
                df = fn()
                break
            except Exception:
                continue
        if df is None:
            raise RuntimeError("bond_zh_us_rate/bond_zh_us_yield_em 均不可用")
        cn, us, spread = [], [], []
        for _, r in df.iterrows():
            d = str(r.get("日期", ""))[:10]
            cv, uv = r.get("中国国债收益率10年"), r.get("美国国债收益率10年")
            if _is_num(cv):
                cn.append((d, float(cv)))
                if _is_num(uv):
                    us.append((d, float(uv)))
                    spread.append((d, round(float(cv) - float(uv), 4)))
        if cn:
            out["treasury_10y"] = cn
        if us:
            out["us_treasury_10y"] = us
        if spread:
            out["cn_us_spread_10y"] = spread
    except Exception:
        pass

    return out


# ==================== 备份: 中债官方 ====================

def fetch_chinabond() -> dict:
    """中债国债收益率曲线 10Y (官方), {treasury_10y: [(date, value)]}"""
    import akshare as ak
    out: dict = {}
    from datetime import timedelta
    end = datetime.now()
    start = end - timedelta(days=30)          # 备份只需近端, 主源断时窗口续补
    df = ak.bond_china_yield(start_date=start.strftime("%Y%m%d"),
                             end_date=end.strftime("%Y%m%d"))
    pts = []
    for _, r in df.iterrows():
        if str(r.get("曲线名称", "")) != "中债国债收益率曲线":
            continue
        d = str(r.get("日期", ""))[:10]
        v = r.get("10年")
        if _is_num(v):
            pts.append((d, float(v)))
    if pts:
        out["treasury_10y"] = pts
    return out


# ==================== 第三参考: whatsid ====================

_WHATSID_SERIES = {
    "treasury_10y": ("macro_history", "treasury_10y"),
    "all_market_pe": ("macro_history", "all_market_pe"),
    "csi_dividend_yield": ("macro_history", "csi_dividend_yield"),
    "margin_balance": ("macro_history", "margin_balance"),
    "margin_to_mcap": ("macro_history", "margin_to_mcap"),
}


def fetch_whatsid() -> dict:
    """whatsid macro/history: {series: [(date, value)]} (含 us_treasury 嵌套段)"""
    import requests
    r = requests.get(WHATSID_MACRO_URL, headers={"User-Agent": _UA}, timeout=30)
    r.raise_for_status()
    data = r.json()
    if not data.get("success", True):
        return {}
    mh = data.get("macro_history") or {}
    out: dict = {}
    for series, (_, key) in _WHATSID_SERIES.items():
        seg = mh.get(key) or {}
        pts = [(str(d), float(v)) for d, v in (seg.get("points") or [])
               if _is_num(v)]
        if pts:
            out[series] = pts
    # 美债 10Y (嵌套 us_treasury.ten_year)
    seg = ((mh.get("us_treasury") or {}).get("ten_year") or {})
    pts = [(str(d), float(v)) for d, v in (seg.get("points") or []) if _is_num(v)]
    if pts:
        out["us_treasury_10y"] = pts
    return out


# ==================== 同步入口 ====================

def sync_macro() -> dict:
    """三源依次拉取并落库, 各源独立容错; 返回 {source: 行数}"""
    stats: dict = {}
    for source, fn in (("akshare", fetch_akshare),
                       ("chinabond", fetch_chinabond),
                       ("whatsid", fetch_whatsid)):
        try:
            series_map = fn()
            n = 0
            for series, pts in series_map.items():
                n += data_store.macro_upsert(series, pts, source)
            stats[source] = n
        except Exception as e:
            stats[source] = f"失败: {e}"
    return stats
