"""
自定义策略 (策略实验室) —— 存储 / 加载 / 契约校验 / 数据需求 / NAS 同步

设计原则 (见 docs/05-strategy-api.md):
  - 策略只产出信号 (选股代码列表 或 SignalEvent); 数据补全、撮合、成本、风控全在平台层。
  - 安全口径: 仅本地自用, 允许 import; 靠 exec + 线程超时 + 异常隔离, 不做 AST 白名单。
    运行失败绝不影响 Streamlit 主进程与既有模拟账户。
  - 两套契约:
      函数式:  select(snap: dict, **params) -> list[code]
      类式:    class X(BaseStrategy): on_bar(event)->SignalEvent; 可选 on_tick(event)
"""
import os
import json
import time
import hashlib
import threading
import traceback

import data_store

# 平台标准数据需求 (策略未声明 DATA_NEEDS 时的默认): 日线 + 260 交易日深度
DEFAULT_NEEDS = {"datasets": ["daily_bar"], "lookback_days": 260}
# 支持的数据集白名单: 声明未知数据集 → 保存时报「数据源不支持」
SUPPORTED_DATASETS = {
    "daily_bar", "fundamental", "dividend",
    "etf_quote_ext", "etf_capital", "etf_margin", "etf_index_val", "macro_series",
}
# exec / 调用超时 (秒)
EXEC_TIMEOUT = 30          # 加载/校验时执行顶层代码的超时
BACKTEST_TIMEOUT = 120     # 回测运行超时 (调用方用)
TICK_TIMEOUT = 30          # 模拟推进单次回调超时

# 加载结果缓存: (name, version) -> {"kind","func"|"cls","params","data_needs"}
# 避免每轮 tick 重复 exec; version 变更即失效。
_load_cache = {}


def code_sha1(code: str) -> str:
    """源码指纹 (回测缓存键的一部分, 改代码必重算)"""
    return hashlib.sha1((code or "").encode("utf-8")).hexdigest()[:12]


# ==================== exec + 超时隔离 ====================

def _exec_with_timeout(code: str, ns: dict, timeout: int = EXEC_TIMEOUT):
    """在独立线程里 exec 用户代码, 超时抛 TimeoutError。
    顶层死循环 / 超长 import 只挂这个线程, 不拖垮主进程 (daemon 线程随进程回收)。"""
    box = {"err": None}

    def _run():
        try:
            exec(compile(code, "<custom_strategy>", "exec"), ns)
        except BaseException as e:      # noqa: BLE001  用户代码任意异常都要捕获回传
            box["err"] = e

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"策略代码执行超时 (>{timeout}s), 疑似顶层死循环")
    if box["err"] is not None:
        raise box["err"]


def _make_namespace():
    """受限 globals: 注入平台基类与常用库, 保留 __builtins__ (本地自用口径)"""
    import numpy as np
    import pandas as pd
    from backtest_engine import BaseStrategy, SignalEvent, MarketBarEvent
    return {
        "__name__": "custom_strategy_user",
        "np": np, "pandas": pd, "pd": pd,
        "BaseStrategy": BaseStrategy,
        "SignalEvent": SignalEvent,
        "MarketBarEvent": MarketBarEvent,
    }


def _call_with_timeout(fn, args=(), kwargs=None, timeout: int = TICK_TIMEOUT):
    """在独立线程调用策略回调 (on_bar/on_tick/select), 超时抛 TimeoutError。"""
    kwargs = kwargs or {}
    box = {"ret": None, "err": None}

    def _run():
        try:
            box["ret"] = fn(*args, **kwargs)
        except BaseException as e:      # noqa: BLE001
            box["err"] = e

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"策略回调执行超时 (>{timeout}s)")
    if box["err"] is not None:
        raise box["err"]
    return box["ret"]


# ==================== 契约校验 ====================

def validate(code: str) -> dict:
    """语法 + 契约校验。返回 {ok, kind, params, data_needs, error}。
    kind: 'func' | 'class' | None (不合格)。不入库, 仅供保存/载入前检查。"""
    if not (code or "").strip():
        return {"ok": False, "kind": None, "params": {}, "data_needs": None,
                "error": "策略代码为空"}
    try:
        compile(code, "<custom_strategy>", "exec")
    except SyntaxError as e:
        return {"ok": False, "kind": None, "params": {}, "data_needs": None,
                "error": f"语法错误 (第 {e.lineno} 行): {e.msg}"}

    ns = _make_namespace()
    try:
        _exec_with_timeout(code, ns)
    except TimeoutError as e:
        return {"ok": False, "kind": None, "params": {}, "data_needs": None, "error": str(e)}
    except Exception as e:      # noqa: BLE001
        return {"ok": False, "kind": None, "params": {}, "data_needs": None,
                "error": f"代码执行异常: {type(e).__name__}: {e}"}

    from backtest_engine import BaseStrategy

    # 优先识别类式: 找 BaseStrategy 的非内置子类
    cls = None
    for v in ns.values():
        if isinstance(v, type) and issubclass(v, BaseStrategy) and v is not BaseStrategy:
            cls = v
            break
    if cls is not None:
        if cls.on_bar is BaseStrategy.on_bar:
            return {"ok": False, "kind": "class", "params": {}, "data_needs": None,
                    "error": "类式策略必须重写 on_bar(event) 方法 (当前继承的是基类空实现)"}
        params = dict(getattr(cls, "params", {}) or {})
        needs = getattr(cls, "DATA_NEEDS", None) or ns.get("DATA_NEEDS")
        return {"ok": True, "kind": "class", "params": params,
                "data_needs": _normalize_needs(needs), "error": ""}

    # 函数式: 必须有 select(snap, **params)
    fn = ns.get("select")
    if callable(fn):
        params = _func_default_params(fn)
        needs = ns.get("DATA_NEEDS")
        return {"ok": True, "kind": "func", "params": params,
                "data_needs": _normalize_needs(needs), "error": ""}

    return {"ok": False, "kind": None, "params": {}, "data_needs": None,
            "error": "未找到策略入口: 需定义 select(snap, **params) 函数, "
                     "或继承 BaseStrategy 并实现 on_bar(event) 的类"}


def _func_default_params(fn) -> dict:
    """从 select 函数签名提取参数默认值 (排除 snap), 作为账户表单来源"""
    import inspect
    out = {}
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return out
    for name, p in sig.parameters.items():
        if name == "snap" or p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        if p.default is not inspect.Parameter.empty:
            out[name] = p.default
    return out


def _normalize_needs(needs) -> dict:
    """DATA_NEEDS 归一化 + 白名单校验; 未知数据集抛 ValueError"""
    if not needs:
        return dict(DEFAULT_NEEDS)
    ds = list(needs.get("datasets", DEFAULT_NEEDS["datasets"]))
    unknown = [d for d in ds if d not in SUPPORTED_DATASETS]
    if unknown:
        raise ValueError("数据源不支持: " + ", ".join(unknown) +
                         " (可用: " + ", ".join(sorted(SUPPORTED_DATASETS)) + ")")
    return {"datasets": ds, "lookback_days": int(needs.get("lookback_days",
            DEFAULT_NEEDS["lookback_days"]))}


# ==================== CRUD ====================

def list_strategies() -> list[dict]:
    """策略列表 (不含 code 正文, 供下拉/列表)"""
    conn = data_store.get_conn()
    try:
        rows = conn.execute(
            "SELECT name,kind,params,data_needs,version,updated_at "
            "FROM custom_strategy ORDER BY updated_at DESC").fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        out.append({"name": r[0], "kind": r[1],
                    "params": json.loads(r[2] or "{}"),
                    "data_needs": json.loads(r[3] or "null"),
                    "version": r[4], "updated_at": r[5]})
    return out


def get_strategy(name: str):
    """取单个策略全文; 不存在返回 None"""
    conn = data_store.get_conn()
    try:
        r = conn.execute(
            "SELECT id,name,kind,code,params,data_needs,version,updated_at "
            "FROM custom_strategy WHERE name=?", (name,)).fetchone()
    finally:
        conn.close()
    if not r:
        return None
    return {"id": r[0], "name": r[1], "kind": r[2], "code": r[3],
            "params": json.loads(r[4] or "{}"),
            "data_needs": json.loads(r[5] or "null"),
            "version": r[6], "updated_at": r[7]}


def save_strategy(name: str, code: str, sync_nas: bool = True) -> dict:
    """校验 → upsert → version+1 → (可选) 推送 NAS。
    校验失败返回 {ok:False, error}; 成功返回 {ok:True, name,kind,version,sync}。"""
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "策略名不能为空"}
    v = validate(code)
    if not v["ok"]:
        return {"ok": False, "error": v["error"]}

    now = time.strftime("%Y-%m-%d %H:%M:%S")
    conn = data_store.get_conn()
    try:
        old = conn.execute("SELECT version FROM custom_strategy WHERE name=?",
                           (name,)).fetchone()
        new_ver = (old[0] + 1) if old else 1
        conn.execute(
            "INSERT OR REPLACE INTO custom_strategy "
            "(name,kind,code,params,data_needs,version,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,COALESCE((SELECT created_at FROM custom_strategy WHERE name=?),?),?)",
            (name, v["kind"], code,
             json.dumps(v["params"], ensure_ascii=False),
             json.dumps(v["data_needs"], ensure_ascii=False),
             new_ver, name, now, now))
        conn.commit()
    finally:
        conn.close()
    _load_cache.pop((name, 0), None)
    _load_cache.clear()      # 简单起见全清, 本地自用频率低

    sync = {"ok": True, "msg": ""}
    if sync_nas:
        sync = sync_to_nas(name)
    return {"ok": True, "name": name, "kind": v["kind"],
            "version": new_ver, "params": v["params"],
            "data_needs": v["data_needs"], "sync": sync}


def delete_strategy(name: str) -> dict:
    """删除策略; 有模拟账户在用则拦截。"""
    conn = data_store.get_conn()
    try:
        used = conn.execute(
            "SELECT COUNT(*) FROM paper_account WHERE strategy=? AND status!='closed'",
            (f"custom:{name}",)).fetchone()[0]
        if used:
            return {"ok": False, "error": f"有 {used} 个模拟账户在用该策略, 请先关闭后再删除"}
        conn.execute("DELETE FROM custom_strategy WHERE name=?", (name,))
        conn.commit()
    finally:
        conn.close()
    _load_cache.clear()
    return {"ok": True}


# ==================== 加载可调用对象 ====================

def load_callable(name: str):
    """按名加载策略, 返回 (entry, meta)。
    entry: kind='func' → select 函数; kind='class' → 策略类。
    meta: {"kind","params","data_needs","version","code_sha1"}。
    带 (name,version) 缓存, 避免每轮 tick 重复 exec。"""
    row = get_strategy(name)
    if not row:
        raise KeyError(f"策略不存在: {name}")
    key = (name, row["version"])
    if key in _load_cache:
        return _load_cache[key]["entry"], _load_cache[key]["meta"]

    ns = _make_namespace()
    _exec_with_timeout(row["code"], ns)
    from backtest_engine import BaseStrategy
    if row["kind"] == "class":
        entry = None
        for v in ns.values():
            if isinstance(v, type) and issubclass(v, BaseStrategy) and v is not BaseStrategy:
                entry = v
                break
        if entry is None:
            raise ValueError(f"策略 {name} 未找到 BaseStrategy 子类")
    else:
        entry = ns.get("select")
        if not callable(entry):
            raise ValueError(f"策略 {name} 未找到 select 函数")

    meta = {"kind": row["kind"], "params": row["params"],
            "data_needs": row["data_needs"] or dict(DEFAULT_NEEDS),
            "version": row["version"], "code_sha1": code_sha1(row["code"])}
    _load_cache[key] = {"entry": entry, "meta": meta}
    return entry, meta


def entry_from_code(code: str):
    """直接从源码取策略入口 (未保存的编辑器内容回测用)。返回 (entry, kind)。"""
    ns = _make_namespace()
    _exec_with_timeout(code, ns)
    from backtest_engine import BaseStrategy
    for v in ns.values():
        if isinstance(v, type) and issubclass(v, BaseStrategy) and v is not BaseStrategy:
            return v, "class"
    fn = ns.get("select")
    if callable(fn):
        return fn, "func"
    raise ValueError("未找到策略入口: 需 select(snap,**params) 函数或 BaseStrategy 子类")


def build_instance(name: str, params: dict):
    """类式策略实例化 (注入用户参数); 函数式返回 (None, select_fn)。
    返回 (instance_or_None, fn_or_None, meta)。"""
    entry, meta = load_callable(name)
    merged = dict(meta["params"])
    merged.update(params or {})
    if meta["kind"] == "class":
        try:
            inst = entry(**merged)
        except TypeError:
            # 策略 __init__ 不接受关键字参数时, 退化为无参构造 + 属性注入
            inst = entry()
            for k, val in merged.items():
                setattr(inst, k, val)
        return inst, None, meta
    return None, entry, meta


# ==================== 数据需求检查 (T3) ====================

def check_data_needs(needs: dict, symbols: list = None) -> dict:
    """按 DATA_NEEDS 计算缺口。只读检查, 不下载。
    返回 {ok, gaps:[{dataset, need, have, action}], message}。
    lookback_days: 用 daily_bar 的覆盖日期判断; datasets 非日线: 检查表是否有数据。"""
    needs = needs or dict(DEFAULT_NEEDS)
    gaps = []
    conn = data_store.get_conn()
    try:
        for ds in needs.get("datasets", []):
            if ds == "daily_bar":
                look = int(needs.get("lookback_days", DEFAULT_NEEDS["lookback_days"]))
                # 用 coverage 表估算全市场最近覆盖日期
                row = conn.execute(
                    "SELECT MAX(end_date) FROM data_coverage WHERE dataset='daily_bar'").fetchone()
                have_end = row[0] if row and row[0] else None
                # 粗略: 覆盖终点距今的交易日数 < lookback → 需要回补深度
                import datetime as _dt
                today = _dt.date.today()
                if have_end:
                    try:
                        hd = _dt.date.fromisoformat(str(have_end)[:10])
                        span = (today - hd).days
                    except Exception:
                        span = 0
                    # 近似交易日: 自然日 * 5/7
                    approx_td = int(span * 5 / 7)
                    if approx_td > 5 or have_end < today.strftime("%Y-%m-%d"):
                        gaps.append({"dataset": "daily_bar",
                                     "need": f"最近 {look} 交易日",
                                     "have": f"覆盖至 {have_end}",
                                     "action": "plan_bars"})
            else:
                cnt = conn.execute(f"SELECT COUNT(*) FROM {ds}").fetchone()[0]
                if cnt == 0:
                    gaps.append({"dataset": ds, "need": "有数据",
                                 "have": "空表", "action": f"sync:{ds}"})
    finally:
        conn.close()
    return {"ok": len(gaps) == 0, "gaps": gaps,
            "message": ("数据齐备" if not gaps
                        else f"发现 {len(gaps)} 处数据缺口, 已可排队补全")}


def report_to_tasks(gaps: list) -> int:
    """把缺口写入 data_task 队列 (页面不直接下载, 由 Worker 消费)。返回入队条数。"""
    n = 0
    for g in gaps:
        ds = g["dataset"]
        try:
            if ds == "daily_bar":
                data_store.task_create("daily_bar", {"reason": "custom_strategy_needs"})
                n += 1
            elif ds == "fundamental":
                data_store.task_create("fundamental", {"reason": "custom_strategy_needs"})
                n += 1
            # 其他数据集: Worker 已有盘后 sync 步骤覆盖, 不单独建任务
        except Exception:
            continue
    return n


# ==================== NAS 同步 (T4) ====================

def _nas_client():
    """复用 deploy_update 的连接配置 (nas_conf.py 或环境变量)"""
    try:
        import nas_conf
        return dict(host=nas_conf.NAS_HOST, port=getattr(nas_conf, "NAS_PORT", 22),
                    user=nas_conf.NAS_USER, password=nas_conf.NAS_PASSWORD)
    except ImportError:
        return dict(host=os.environ["NAS_HOST"],
                    port=int(os.environ.get("NAS_PORT", 22)),
                    user=os.environ.get("NAS_USER", "root"),
                    password=os.environ["NAS_PASSWORD"])


def sync_to_nas(name: str) -> dict:
    """把单个策略行推送到 NAS 容器内 stock.db (docker exec + base64 防转义)。
    失败仅返回告警, 不抛异常 (本地保存为准)。"""
    row = get_strategy(name)
    if not row:
        return {"ok": False, "msg": "策略不存在"}
    payload = {"name": row["name"], "kind": row["kind"], "code": row["code"],
               "params": json.dumps(row["params"], ensure_ascii=False),
               "data_needs": json.dumps(row["data_needs"], ensure_ascii=False),
               "version": row["version"], "updated_at": row["updated_at"]}
    b64 = _b64(json.dumps(payload, ensure_ascii=False))
    # NAS 容器内执行的 python: 读 base64 → upsert custom_strategy
    remote = (
        "import base64,json,sqlite3;"
        f"d=json.loads(base64.b64decode('{b64}').decode('utf-8'));"
        "c=sqlite3.connect('/app/data/stock.db');"
        "c.execute('CREATE TABLE IF NOT EXISTS custom_strategy("
        "id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT UNIQUE,kind TEXT,code TEXT,"
        "params TEXT,data_needs TEXT,version INTEGER,created_at TEXT,updated_at TEXT)');"
        "c.execute('INSERT OR REPLACE INTO custom_strategy"
        "(name,kind,code,params,data_needs,version,updated_at) VALUES(?,?,?,?,?,?,?)',"
        "(d['name'],d['kind'],d['code'],d['params'],d['data_needs'],d['version'],d['updated_at']));"
        "c.commit();c.close();print('OK')"
    )
    rb64 = _b64(remote)
    try:
        import paramiko
        cfg = _nas_client()
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(cfg["host"], port=cfg["port"], username=cfg["user"],
                    password=cfg["password"], timeout=15)
        try:
            cmd = f"docker exec tommyquant python -c \"import base64;exec(base64.b64decode('{rb64}').decode())\""
            _, out, err = ssh.exec_command(cmd, timeout=30)
            res = (out.read().decode(errors="replace") + err.read().decode(errors="replace")).strip()
        finally:
            ssh.close()
        if "OK" in res:
            return {"ok": True, "msg": "已同步 NAS"}
        return {"ok": False, "msg": f"NAS 同步异常: {res[:120]}"}
    except Exception as e:      # noqa: BLE001
        return {"ok": False, "msg": f"NAS 同步失败 (本地已保存): {type(e).__name__}: {e}"}


def _b64(s: str) -> str:
    import base64
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


class _Pos:
    """轻量持仓视图 (对象属性访问, 与回测 Position 同构: .code/.qty/.cost)"""
    __slots__ = ("code", "name", "qty", "cost")

    def __init__(self, code, name, qty, cost):
        self.code, self.name, self.qty, self.cost = code, name, qty, cost


class _PortfolioView:
    """模拟推进注入的 portfolio 替身, 仅暴露 .positions (list[_Pos])"""
    def __init__(self, positions):
        self.positions = positions


class TickEvent:
    """盘中 tick 事件 (仅模拟实盘推进时传给 on_tick; 回测不产生)
    date: 当日; snapshot: 最新日线截面; prices: {code: 实时价}; positions: list[_Pos]"""
    def __init__(self, date, snapshot, prices, positions):
        self.date = date
        self.snapshot = snapshot
        self.prices = prices
        self.positions = positions


# ==================== 模板 (供编辑器一键载入) ====================

TEMPLATE_FUNC = '''# 函数式策略: 返回选中的代码列表 (≤ top_n 只)
# snap: {code: {因子名: 值}}  当日全市场截面, 因子见 docs/05-strategy-api.md
DATA_NEEDS = {"datasets": ["daily_bar"], "lookback_days": 260}

def select(snap, top_n=3, min_ret20=5.0):
    rows = []
    for code, f in snap.items():
        r20 = f.get("ret_20")
        cap = f.get("cap_yi")
        if r20 is None or cap is None:
            continue
        if r20 >= min_ret20 and 20 <= cap <= 300:
            rows.append((code, r20))
    rows.sort(key=lambda x: -x[1])          # 动量降序
    return [c for c, _ in rows[:top_n]]
'''

TEMPLATE_CLASS = '''# 类式策略: 完整建仓 / 调仓 / 止损逻辑
# 持仓统一读 self.portfolio.positions (回测与模拟同构, 每项含 .code/.qty/.cost)
from backtest_engine import BaseStrategy, SignalEvent

class MyStrategy(BaseStrategy):
    name = "我的策略"
    params = {"top_n": 3, "weight_fraction": 0.75}
    DATA_NEEDS = {"datasets": ["daily_bar", "fundamental"], "lookback_days": 300}

    def on_bar(self, event):
        snap = event.snapshot or {}
        if not snap:
            return None
        # 候选: 站上 MA20 且 20 日动量为正, 按动量排序取 top_n
        cand = []
        for code, f in snap.items():
            if f.get("above_ma20") and (f.get("ret_20") or 0) > 0:
                cand.append((code, f.get("ret_20") or 0))
        cand.sort(key=lambda x: -x[1])
        picks = [c for c, _ in cand[:self.top_n]]
        # 持仓中不在新目标的 → 卖出 (引擎/模拟均按 buys 等权建仓到 weight_fraction)
        held = [p.code for p in self.portfolio.positions]
        sells = [c for c in held if c not in picks]
        return SignalEvent(date=event.date, buys=picks, sells=sells,
                           sell_reasons={c: "策略换股" for c in sells})
'''

TEMPLATE_CLASS_TICK = '''# 类式策略 + 盘中止损 (on_tick 仅模拟实盘推进时调用; 回测只跑 on_bar)
from backtest_engine import BaseStrategy, SignalEvent

class StopLossStrategy(BaseStrategy):
    name = "止损策略"
    params = {"top_n": 2, "weight_fraction": 0.75, "stop_loss": 0.08}
    DATA_NEEDS = {"datasets": ["daily_bar"], "lookback_days": 260}

    def on_bar(self, event):
        snap = event.snapshot or {}
        cand = sorted(((c, f.get("ret_20") or 0) for c, f in snap.items()
                       if f.get("above_ma20")), key=lambda x: -x[1])
        picks = [c for c, _ in cand[:self.top_n]]
        held = [p.code for p in self.portfolio.positions]
        sells = [c for c in held if c not in picks]
        return SignalEvent(date=event.date, buys=picks, sells=sells,
                           sell_reasons={c: "排名跌出" for c in sells})

    def on_tick(self, event):
        # event.positions: list[.code/.qty/.cost]  event.prices: {code: 实时价}
        sells, reasons = [], {}
        for p in event.positions:
            px = event.prices.get(p.code)
            if px and p.cost and (px / p.cost - 1) <= -self.stop_loss:
                sells.append(p.code)
                reasons[p.code] = f"盘中止损{-self.stop_loss:.0%}"
        if not sells:
            return None
        return SignalEvent(date=event.date, sells=sells, sell_reasons=reasons)
'''

TEMPLATE_BLANK = '''# 自定义策略 —— 在此编写
# 函数式: 定义 select(snap, **params) -> list[code]
# 类式:   继承 BaseStrategy 实现 on_bar(event) -> SignalEvent (可选 on_tick)
# 可用因子与完整说明见 docs/05-strategy-api.md
DATA_NEEDS = {"datasets": ["daily_bar"], "lookback_days": 260}


def select(snap, top_n=3):
    picks = []
    for code, f in snap.items():
        # TODO: 在此写选股条件, f 为该股当日因子字典
        pass
    return picks[:top_n]
'''

TEMPLATES = [
    ("函数式·动量选股", "func", TEMPLATE_FUNC),
    ("类式·建仓调仓", "class", TEMPLATE_CLASS),
    ("类式·盘中止损", "class", TEMPLATE_CLASS_TICK),
]
