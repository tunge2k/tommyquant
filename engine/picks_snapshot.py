# -*- coding: utf-8 -*-
"""今日选股快照 (issue #39): 盘后 16:35 预热落库, 页面直读

页面每次 rerun 都会把选股重跑一遍 (ML 涨停概率要对全市场约 6500 只打分),
手机端打开就一直转圈。这里给选股加一层 SQLite 缓存 (pick_cache),
与 warm_web_backtests 同一范式:
  - update_worker 盘后 16:35 对全部选股策略预热写库;
  - 页面先读缓存 (毫秒级), 未命中或用户点「🔄 重新选股」才现算并回写。

策略清单动态取自 ui.constants.PICK_STRATEGIES —— 以后新增策略自动纳入预热,
不需要改本模块。
"""
import hashlib
import json
import math
import os

import pandas as pd

PICK_TOP_N = 15          # 页面展示条数 (views/picks.py 与预热共用)


def all_pick_strategies() -> tuple:
    """「今日选股」页的全部策略 (动态读取, 含以后新增的策略)"""
    from ui.constants import PICK_STRATEGIES
    return tuple(PICK_STRATEGIES)


def _etf_strategies() -> tuple:
    from ui.constants import PICK_ETF_STRATEGIES
    return tuple(PICK_ETF_STRATEGIES)


def default_pick_params(strategy: str, ss=None) -> dict:
    """选股候选参数 (页面与预热共用同一套 session 键)

    ss: 传 st.session_state (页面) 时取用户当前参数; 传 None 时用默认值 (Worker 预热)。
    参数一变 params_key 就变, 不会拿旧参数的结果冒充新参数。
    """
    if strategy not in _etf_strategies():
        return {"top_n": 50}
    from ui.constants import BT_PARAM_DEFAULTS as D
    g = ss.get if ss is not None else (lambda k, d=None: d)
    return {
        "top_n": 50,
        "mom_days": int(g("etf_mom_days", D["etf_mom_days"])),
        "min_amount": float(g("etf_min_amount", D["etf_min_amount"])),
        "min_history": int(g("etf_min_history", D["etf_min_history"])),
        "max_dd_threshold": float(g("etf_max_dd_th", D["etf_max_dd_th"])) / 100.0,
        "require_ma60_up": bool(g("etf_ma60_up", D["etf_ma60_up"])),
        "ret20_min": float(g("etf_ret20_min", D["etf_ret20_min"])),
        "ret60_min": float(g("etf_ret60_min", D["etf_ret60_min"])),
    }


def _ml_model_sig() -> str:
    """ML 模型文件最新修改时间: 模型换代后旧快照自动失效"""
    try:
        import ml_limit_up
        d = ml_limit_up.MODEL_DIR
        ts = [os.path.getmtime(os.path.join(d, f)) for f in os.listdir(d)]
        return str(int(max(ts))) if ts else "-"
    except Exception:
        return "-"


def params_key(strategy: str, params: dict = None) -> str:
    """缓存键: 策略 + 参数 (+ ML 模型版本), 任一变化即失效"""
    raw = json.dumps({"s": strategy, "p": params or {},
                      "ml": _ml_model_sig() if strategy == "ML涨停概率" else ""},
                     sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def compute_picks(strategy: str, feat: dict, params: dict = None,
                  top_n: int = PICK_TOP_N) -> pd.DataFrame:
    """按策略现算今日选股 (页面与 Worker 共用同一分派, 避免两边口径漂移)"""
    from .facade import get_today_picks
    from .universe import STRATEGIES
    if not feat:
        return pd.DataFrame()
    if strategy == "ML涨停概率":
        from .pick_adapters import ml_pick_codes
        return get_today_picks(feat, selected=ml_pick_codes(feat, top_n), top_n=top_n)
    if strategy == "ETF调仓策略":
        from .pick_adapters import rebalance_rank
        return get_today_picks(feat, selected=rebalance_rank(feat, top_n), top_n=top_n)
    if strategy == "ETF网格策略":
        from .pick_adapters import grid_rank
        return get_today_picks(feat, selected=grid_rank(feat, top_n), top_n=top_n)
    fn = STRATEGIES.get(strategy)
    if fn is None:
        return pd.DataFrame()
    return get_today_picks(feat, fn, strategy_params=dict(params or {"top_n": 50}),
                           top_n=top_n)


def _jsonable(v):
    """DataFrame 单元格 → JSON 原生类型 (numpy 标量/NaN 都要转, 否则 json.dumps 失败)"""
    if v is None:
        return None
    if not isinstance(v, (str, bytes)) and hasattr(v, "item"):
        try:
            v = v.item()            # numpy 标量 → Python 原生
        except Exception:
            return str(v)
    if isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    return str(v)


def _to_rows(df: pd.DataFrame) -> list:
    return [{k: _jsonable(v) for k, v in r.items()} for r in df.to_dict("records")]


def _record_run(strategy: str, picks: pd.DataFrame) -> None:
    """落 pick_record (供模拟持仓/胜率跟踪); 只在真实计算时写一次, rerun 不重复写"""
    try:
        import data_store
        _pid = data_store.save_run("pick", strategy, {"top_n": PICK_TOP_N},
                                   {"count": len(picks)})
        data_store.save_picks(_pid, picks)
    except Exception:
        pass


def load_or_compute(strategy: str, feat: dict, params: dict = None,
                    top_n: int = PICK_TOP_N, force: bool = False) -> tuple:
    """缓存优先: 命中直接返回快照; 未命中 / force=True 才现算并回写

    返回 (picks, meta); meta = {"origin": cache|fresh|empty, "pick_date", "created_at"}
    """
    import data_store
    params = dict(params or {})
    pk = params_key(strategy, params)
    if not force:
        rec = data_store.get_pick_cache(strategy, pk)
        if rec and rec.get("rows"):
            df = pd.DataFrame(rec["rows"])
            if not df.empty:
                return df, {"origin": "cache", "pick_date": rec.get("pick_date"),
                            "created_at": rec.get("created_at")}
    picks = compute_picks(strategy, feat, params, top_n=top_n)
    if picks.empty:
        return picks, {"origin": "empty", "pick_date": None, "created_at": None}
    pick_date = str(picks["date"].iloc[0])[:10]
    created = None
    try:
        # issue #40 P1-6: 原漏传第 5 参 fingerprint → pick_cache.fingerprint 100% NULL,
        # 无法判断快照是否沿用旧行情。补传数据指纹, 写入后校验非空。
        fp = data_store.data_fingerprint()
        created = data_store.save_pick_cache(strategy, pick_date, pk, _to_rows(picks), fp)
    except Exception:
        pass
    _record_run(strategy, picks)
    return picks, {"origin": "fresh", "pick_date": pick_date, "created_at": created}


def warm_all(feat: dict, log=None) -> dict:
    """盘后预热: 全部选股策略各算一次并落 pick_cache (动态遍历, 新增策略自动纳入)"""
    import time
    out = {}
    for s in all_pick_strategies():
        t0 = time.time()
        try:
            picks, meta = load_or_compute(s, feat, default_pick_params(s), force=True)
            out[s] = {"rows": len(picks), "pick_date": meta.get("pick_date"),
                      "sec": round(time.time() - t0, 1)}
        except Exception as e:
            out[s] = {"error": f"{type(e).__name__}: {e}"}
        if log:
            log(f"选股快照 {s}: {out[s]}")
    return out
