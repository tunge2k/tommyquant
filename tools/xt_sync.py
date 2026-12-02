# -*- coding: utf-8 -*-
"""xtquant 数据采集与 NAS 同步工具 (Windows 侧运行)

背景
----
xtquant 的原生扩展只有 win_amd64, NAS 容器 (Linux) 内无法 import,
因此本工具在 Windows 上跑: 用 xt 账号连接迅投行情服务, 把日线写入本地
`stock.db`, 再通过 SSH 把增量推到 NAS 容器的 `stock.db`。

用途
----
补齐 2013-2020 的 ETF/股票日线缺口 (本地库 ETF 覆盖起点集中在 2020-01-01),
让 ETF 策略能回测到 2013-05-15 (首批跨境ETF上市日)。

用法
----
    py -3.13 tools\\xt_sync.py --check                 # 健康检查
    py -3.13 tools\\xt_sync.py --sync --type etf --start 2013-01-01
    py -3.13 tools\\xt_sync.py --sync --type all --start 2013-01-01 --push
    py -3.13 tools\\xt_sync.py --sync --type etf --push --no-download

参数
----
    --check       只做健康检查 (平台/Token/连接/权限)
    --sync        执行采集
    --type        etf | stock | all, 默认 etf
    --start/--end 采集区间, 默认 2013-01-01 ~ 今天
    --push        采集后把本地增量推送到 NAS 容器
    --no-download 跳过 download, 只取本地已缓存数据
    --dry-run     只报告不落库

凭据
----
Token 走环境变量 `XTQUANT_TOKEN` 或项目根 `.env`; NAS 凭据走 nas_conf.py。
两者都不会出现在日志里。
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import data_store          # noqa: E402
import xt_source            # noqa: E402


# ==================== 参数解析 ====================

def parse_args(argv=None):
    argv = list(argv if argv is not None else sys.argv[1:])
    a = {
        "check": "--check" in argv,
        "sync": "--sync" in argv,
        "type": "etf",
        "start": "2013-01-01",
        "end": time.strftime("%Y-%m-%d"),
        "push": "--push" in argv,
        "download": "--no-download" not in argv,
        "dry_run": "--dry-run" in argv,
    }
    if "--type" in argv:
        a["type"] = argv[argv.index("--type") + 1]
    if "--start" in argv:
        a["start"] = argv[argv.index("--start") + 1]
    if "--end" in argv:
        a["end"] = argv[argv.index("--end") + 1]
    return a


def log(msg: str) -> None:
    print(msg, flush=True)


# ==================== 标的清单 ====================

def list_symbols(kind: str) -> list[str]:
    """按类型取全部标的代码。

    ETF: 代码前缀 5x/15x/16x/56x/58x; 股票: 其余 A 股代码。
    数据源取自本地 daily_bar 已有的标的 (含已退市/新上市), 保证覆盖完整。
    """
    con = data_store.get_conn()
    rows = con.execute("SELECT DISTINCT symbol FROM daily_bar").fetchall()
    con.close()
    syms = [r[0] for r in rows if r and r[0]]
    if kind == "all":
        return sorted(syms)
    if kind == "etf":
        return sorted(s for s in syms if xt_source._guess_asset_type(s) == "etf")
    return sorted(s for s in syms if xt_source._guess_asset_type(s) == "stock")


# ==================== NAS 推送 ====================

def _b64(s: str) -> str:
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def push_to_nas(rows: list[dict]) -> dict:
    """把日线增量写入 NAS 容器内 stock.db。

    复用 custom_strategy.sync_to_nas 的通道 (paramiko + docker exec + base64),
    容器内以 executemany 批量写 daily_bar, 单事务提交。
    """
    if not rows:
        return {"ok": False, "msg": "无数据可推送"}
    try:
        import paramiko
        try:
            import nas_conf
            cfg = dict(host=nas_conf.NAS_HOST, port=getattr(nas_conf, "NAS_PORT", 22),
                       user=nas_conf.NAS_USER, password=nas_conf.NAS_PASSWORD)
        except ImportError:
            cfg = dict(host=os.environ["NAS_HOST"],
                       port=int(os.environ.get("NAS_PORT", 22)),
                       user=os.environ.get("NAS_USER", "root"),
                       password=os.environ["NAS_PASSWORD"])
    except Exception as ex:      # noqa: BLE001
        return {"ok": False, "msg": f"NAS 配置不可用: {type(ex).__name__}: {ex}"}

    payload = _b64(json.dumps(rows, ensure_ascii=False))
    remote = (
        "import base64,json,sqlite3;"
        f"d=json.loads(base64.b64decode('{payload}').decode('utf-8'));"
        "c=sqlite3.connect('/app/data/stock.db');"
        "c.executemany('INSERT OR REPLACE INTO daily_bar"
        "(symbol,date,open,high,low,close,volume,amount,outstanding_share,"
        "turnover,asset_type) VALUES(?,?,?,?,?,?,?,?,NULL,NULL,?)',"
        "[(r['symbol'],r['date'],r['open'],r['high'],r['low'],r['close'],"
        "r['volume'],r['amount'],r['asset_type']) for r in d]);"
        "c.commit();n=c.execute('SELECT COUNT(*) FROM daily_bar').fetchone()[0];"
        "c.close();print('OK',len(d),n)"
    )
    rb64 = _b64(remote)
    try:
        import paramiko
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(cfg["host"], port=cfg["port"], username=cfg["user"],
                    password=cfg["password"], timeout=20)
        try:
            cmd = (f"docker exec tommyquant python -c "
                   f"\"import base64;exec(base64.b64decode('{rb64}').decode())\"")
            _, out, err = ssh.exec_command(cmd, timeout=600)
            res = (out.read().decode(errors="replace")
                   + err.read().decode(errors="replace")).strip()
        finally:
            ssh.close()
        if "OK" in res:
            return {"ok": True, "msg": res}
        return {"ok": False, "msg": f"NAS 同步异常: {res[:200]}"}
    except Exception as ex:      # noqa: BLE001
        return {"ok": False, "msg": f"NAS 同步失败: {type(ex).__name__}: {ex}"}


def collect_push_rows(start: str, end: str, symbols: list[str]) -> list[dict]:
    """从本地库读取区间内日线, 转成 NAS 推送用的行格式。"""
    con = data_store.get_conn()
    marks = ",".join("?" * len(symbols)) if symbols else "''"
    sql = (f"SELECT symbol,date,open,high,low,close,volume,amount,asset_type "
           f"FROM daily_bar WHERE date>=? AND date<=? AND symbol IN ({marks})")
    rows = con.execute(sql, [start, end] + symbols).fetchall()
    con.close()
    return [{"symbol": r[0], "date": r[1], "open": r[2], "high": r[3], "low": r[4],
             "close": r[5], "volume": r[6], "amount": r[7],
             "asset_type": r[8] or "stock"} for r in rows]


# ==================== 主流程 ====================

def run_check() -> int:
    info = xt_source.health_check()
    log(json.dumps(info, ensure_ascii=False, indent=2))
    if info.get("available") and info.get("connected"):
        log("xtquant 路线可用")
        return 0
    log("xtquant 路线当前不可用, 见 errors 字段")
    return 1


def run_sync(args) -> int:
    syms = list_symbols(args["type"])
    log(f"标的数: {len(syms)} (type={args['type']})")
    if not syms:
        log("无标的可采集")
        return 1

    try:
        xt_source.connect()
    except xt_source.XtError as ex:
        log(f"连接失败: {ex}")
        return 2

    def progress(done, total, sym, n):
        if done % 50 == 0 or done == total:
            log(f"  [{done}/{total}] {sym} rows={n}")

    rep = xt_source.sync_daily_bars(
        syms, args["start"], args["end"], adjust="forward",
        do_download=args["download"], progress_cb=progress)

    log(json.dumps({k: v for k, v in rep.items() if k != "errors"},
                   ensure_ascii=False, indent=2))
    if rep["errors"]:
        log("错误 (前 10 条):")
        for e in rep["errors"][:10]:
            log("  " + str(e))
    if args["dry_run"]:
        log("dry-run: 未落库")
        return 0
    if rep["written"] == 0:
        log("无新增数据")
        return 3

    if args["push"]:
        log("推送 NAS ...")
        rows = collect_push_rows(args["start"], args["end"], syms)
        res = push_to_nas(rows)
        log(f"NAS 推送: {'成功' if res['ok'] else '失败'} - {res['msg']}")
        if not res["ok"]:
            return 4
    return 0


def main(argv=None) -> int:
    args = parse_args(argv)
    if args["check"]:
        return run_check()
    if args["sync"]:
        return run_sync(args)
    log(__doc__ or "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
