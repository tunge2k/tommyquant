# -*- coding: utf-8 -*-
"""PTrade 行情推送可行性验证脚本 (只读, 不下单)

用途
----
一次性回答三个问题:
  1. PTrade 主推延迟到底多少? (官方文档称 "一般大于3秒", 需实测)
  2. UAT (交易端测试版) 推的行情是否与真实市场一致? (与腾讯源对价)
  3. 买卖十档 (offer_grp / bid_grp) 等字段是否真的有值?

运行前提
--------
  1. PTrade 客户端已启动并**已登录柜台**, 且在跑脚本期间**保持运行**
     (官方: "使用PTQuant的程序前需要先启动PTrade客户端";
      PTQuant 靠进程内授权通信, 客户端退出则引擎立刻失联)
  2. 用 PTrade 自带解释器运行 (Python 3.7, 与 PTradeQuantCore.cp37 匹配):

     "d:\\gjzq\\ptrade_UAT\\Libs\\Python\\Libs\\Python\\python3\\python.exe" ^
         tools\\ptrade_probe.py --codes 600000.XSHG,000001.XSHE --compare

  3. 不要用系统 Python 3.13: PTradeQuantCore 是 cp37-win_amd64 原生扩展, 加载不了。
     也不要直接跑 Libs\\Python\\python3.exe (那是外层启动器, 会挂起)。

实测结论 (2026-12-02, 详见 docs/05-operations.md 第 5 节)
----------------------------------------------------------
  - 引擎与柜台通道本身是通的: T2 柜台 180.169.107.19:8907 TCP 可达,
    日志有「连接到柜台成功」, ZeroMQ 有应答 (function_id=4001)。
  - 但客户端**登录未完成时会自行退出**, 表现为 get_engine() 阻塞;
    本脚本用子线程限时等待, 超时即退出码 2, 不会挂死。
  - 客户端未就绪时柜台侧返回「请求数据为空」, 是登录态问题而非网络问题。
  - 因此本脚本的定位是**一次性探针**: 客户端登录成功后跑一遍拿到结论即可,
    不是常驻服务。真要接入需另写常驻订阅进程 (Windows 侧) + 转发到 NAS。

安全边界
--------
本脚本**只调用行情接口** (stocks_subscribe / get_snapshot), 不调用任何下单接口
(order / async_order / cancel_order 一律不碰)。账号密码也完全不需要:
PTQuant 走进程内授权通信, 鉴权由已登录的 PTrade 客户端负责。

退出码
------
  0 = 验证通过 (有主推数据且字段可用)
  1 = 参数/环境错误
  2 = PTrade 客户端未启动或未登录 (引擎连不上)
  3 = 已连接但超时内没有收到主推快照
"""
from __future__ import print_function

import argparse
import json
import os
import sys
import threading
import time

# PTrade 内置解释器与 API 目录 (本机安装位置, 可用环境变量覆盖)
PTRADE_HOME = os.environ.get("PTRADE_HOME", r"d:\gjzq\ptrade_UAT")
API_DIR = os.path.join(PTRADE_HOME, "Libs", "Python", "api")

if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

# 腾讯免费源 (对价用), 仅标准库实现, 避免在 PTrade 的 3.7 环境里装第三方包
TENCENT_URL = "https://qt.gtimg.cn/q="


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg))
    sys.stdout.flush()


def ptrade_to_tx(code):
    """PTrade 代码格式 -> 腾讯代码格式 (600000.XSHG -> sh600000)"""
    num, mkt = code.split(".")
    return ("sh" if mkt.upper() in ("XSHG", "SH") else "sz") + num


def parse_tencent(raw):
    """解析腾讯行情报文 (纯函数, 便于单测)

    报文形如: v_sh600000="1~浦发银行~600000~10.32~10.33~...~";
    字段按 ~ 分隔, 索引含义见 rt_feed.py 的实测布局。
    """
    out = {}
    for line in raw.strip().split("\n"):
        if '="' not in line:
            continue
        head, body = line.split('="', 1)
        sym = head.strip()
        if sym.startswith("v_"):
            sym = sym[2:]
        f = body.rstrip('";').split("~")
        if len(f) < 33:
            continue
        try:
            out[sym] = {
                "price": float(f[3]),
                "pre_close": float(f[4]),
                "pct": float(f[32]),
                "volume_lots": float(f[6]),
                "ts": f[30],
            }
        except (ValueError, IndexError):
            continue
    return out


def fetch_tencent(codes):
    """腾讯行情 (对价用)。codes 为 PTrade 格式 600000.XSHG -> sh600000"""
    import urllib.request
    url = TENCENT_URL + ",".join(ptrade_to_tx(c) for c in codes)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    raw = urllib.request.urlopen(req, timeout=8).read().decode("gbk", errors="replace")
    return parse_tencent(raw)


def check_engine(timeout=20):
    """连接 PTrade 引擎; 失败时返回 None 并打印指引

    get_engine() 在 PTrade 客户端未就绪时会**无限阻塞** (等 ZeroMQ 握手),
    所以必须放到子线程里限时等待, 否则脚本会挂死。
    """
    try:
        import PTradeQuantApi as api
    except Exception as e:
        log("加载 PTradeQuantCore 失败: %s: %s" % (type(e).__name__, e))
        log("  -> 请用 PTrade 自带解释器运行 (Python 3.7):")
        log("     %s" % os.path.join(
            PTRADE_HOME, "Libs", "Python", "Libs", "Python", "python3", "python.exe"))
        return None, None
    log("PTradeQuantCore 加载成功")

    box = {}

    def _work():
        try:
            box["engine"] = api.get_engine()
        except Exception as e:
            box["err"] = e

    t = threading.Thread(target=_work, name="engine", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        log("连接 PTrade 引擎超时 (%ds)" % timeout)
        log("  -> PTrade 客户端未就绪。请确认:")
        log("     1) PTrade.exe 已启动 (窗口标题应为登录界面, 完成登录后再跑本脚本)")
        log("     2) 客户端已登录**柜台** (仅打开主界面不算)")
        log("     3) 当前在交易时段 (9:30-11:30 / 13:00-15:00)")
        return None, None
    if "err" in box:
        log("连接 PTrade 引擎失败: %s: %s" % (type(box["err"]).__name__, box["err"]))
        log("  -> 请确认 PTrade 客户端已启动并已登录柜台")
        return None, None
    engine = box["engine"]
    log("引擎连接成功, is_connected=%s" % engine.is_connected())
    return api, engine


def describe(snap):
    """把快照 dict 压成可读摘要"""
    if not snap:
        return "空"
    parts = []
    for code, d in sorted(snap.items()):
        if not isinstance(d, dict):
            parts.append("%s=非dict(%r)" % (code, type(d).__name__))
            continue
        bits = []
        for k, label in (("last_px", "现价"), ("px_change_rate", "涨幅"),
                         ("preclose_px", "昨收"), ("open_px", "今开"),
                         ("high_px", "最高"), ("low_px", "最低"),
                         ("wavg_px", "均价"), ("business_amount", "成交量"),
                         ("business_balance", "成交额"), ("business_count", "笔数"),
                         ("current_amount", "现手"), ("up_px", "涨停"),
                         ("down_px", "跌停"), ("vol_ratio", "量比"),
                         ("turnover_ratio", "换手"), ("trade_status", "状态"),
                         ("hsTimeStamp", "时间戳"), ("entrust_rate", "委比"),
                         ("entrust_diff", "委差"), ("total_bidqty", "委买量"),
                         ("total_offerqty", "委卖量"), ("circulation_amount", "流通股本"),
                         ("trade_mins", "交易分钟")):
            if k in d and d[k] not in (None, ""):
                bits.append("%s=%s" % (label, d[k]))
        parts.append("%s: %s" % (code, ", ".join(bits) if bits else "字段全空"))
    return "\n    ".join(parts)


def depth_summary(snap, code):
    """十档深度摘要"""
    d = (snap or {}).get(code) or {}
    out = []
    for key, label in (("bid_grp", "委买"), ("offer_grp", "委卖")):
        grp = d.get(key) or {}
        if not isinstance(grp, dict) or not grp:
            out.append("%s: 空" % label)
            continue
        try:
            keys = sorted(grp.keys(), reverse=True)
        except Exception:
            keys = list(grp.keys())
        rows = []
        for k in keys[:3]:
            v = grp[k]
            if isinstance(v, (list, tuple)) and v:
                rows.append("%s档 价=%s 量=%s" % (k, v[0], v[1] if len(v) > 1 else "?"))
        out.append("%s: %d档 %s" % (label, len(grp), " / ".join(rows)))
    return "\n    ".join(out)


def call_with_timeout(fn, timeout=20, default=None):
    """限时调用 PTrade 接口 (这些接口在柜台未就绪时会阻塞, 且内置 90s 重试)

    返回 (ok, result_or_error)
    """
    box = {}

    def _work():
        try:
            box["v"] = fn()
        except Exception as e:
            box["e"] = e

    t = threading.Thread(target=_work, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return False, "调用超时 (%ds), 柜台可能未就绪" % timeout
    if "e" in box:
        return False, box["e"]
    return True, box.get("v", default)


def main():
    ap = argparse.ArgumentParser(description="PTrade 行情推送可行性验证 (只读)")
    ap.add_argument("--codes", default="600000.XSHG,000001.XSHE,510300.XSHG",
                    help="标的代码, PTrade 格式 (600000.XSHG / 000001.XSHE), 逗号分隔")
    ap.add_argument("--wait", type=int, default=60,
                    help="等待主推到达的最长秒数 (默认 60)")
    ap.add_argument("--interval", type=float, default=2.0,
                    help="轮询间隔秒 (默认 2)")
    ap.add_argument("--compare", action="store_true",
                    help="与腾讯免费源对价 (需外网)")
    ap.add_argument("--json", dest="json_out", default="",
                    help="把原始快照存到指定 JSON 文件")
    args = ap.parse_args()

    codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    log("标的: %s" % ", ".join(codes))
    log("PTRADE_HOME=%s" % PTRADE_HOME)

    api, engine = check_engine()
    if api is None:
        return 2

    # --- 订阅 (只读行情) ---
    log("订阅标的 ...")
    ok, res = call_with_timeout(lambda: api.stocks_subscribe(codes), timeout=25)
    if not ok:
        log("订阅失败: %s" % res)
        return 1
    log("订阅指令已发出 (服务端主推到本进程内存)")

    # --- 轮询等待主推 ---
    log("等待主推到达 (最多 %ds, 官方文档称订阅后延迟一般 >3s) ..." % args.wait)
    t0 = time.time()
    last = {}
    got = False
    first_seen = None
    while time.time() - t0 < args.wait:
        ok, snap = call_with_timeout(lambda: api.get_snapshot(codes), timeout=15)
        if not ok:
            log("get_snapshot 失败: %s" % snap)
            time.sleep(args.interval)
            continue

        # 判定"收到主推": 至少一只标的有有效现价
        valid = {c: d for c, d in (snap or {}).items()
                 if isinstance(d, dict) and d.get("last_px")}
        if valid:
            if not got:
                first_seen = time.time() - t0
                got = True
                log(">>> 收到主推! 首包延迟 = %.1f 秒" % first_seen)
            # 变化检测
            for c, d in valid.items():
                px = d.get("last_px")
                if last.get(c) != px:
                    if last.get(c) is not None:
                        log("价格变化 %s: %s -> %s" % (c, last.get(c), px))
                    last[c] = px
            if time.time() - t0 > 3:
                break
        else:
            log("  尚未收到主推 (%ds) ..." % (time.time() - t0))
        time.sleep(args.interval)

    if not got:
        log("!! %ds 内未收到任何主推快照" % args.wait)
        log("   排查: 1) 柜台是否已登录成功 (UAT 测试版需登录测试账号)")
        log("         2) 是否在交易时段 (9:30-11:30 / 13:00-15:00)")
        log("         3) 标的代码格式是否为 600000.XSHG")
        call_with_timeout(lambda: api.stocks_unsubscribe(codes), timeout=10)
        return 3

    # --- 输出快照 ---
    ok, snap = call_with_timeout(lambda: api.get_snapshot(codes), timeout=15)
    if not ok:
        log("读取最终快照失败: %s" % snap)
        return 3
    print("\n========== 快照内容 ==========")
    print(describe(snap))
    print("\n========== 买卖十档 ==========")
    for c in codes:
        print("  %s:" % c)
        print("    " + depth_summary(snap, c))

    # --- 时间戳解读 ---
    print("\n========== 主推时间戳 ==========")
    for c, d in sorted((snap or {}).items()):
        if isinstance(d, dict) and d.get("hsTimeStamp"):
            ts = float(d["hsTimeStamp"])
            # hsTimeStamp 通常为毫秒时间戳; 兼容秒
            if ts > 1e11:
                ts /= 1000.0
            print("  %s hsTimeStamp=%s -> %s (本地差 %.1f 秒)"
                  % (c, d["hsTimeStamp"], time.strftime("%H:%M:%S", time.localtime(ts)),
                     time.time() - ts))

    if args.json_out:
        with open(args.json_out, "w") as f:
            json.dump(snap, f, ensure_ascii=False, indent=2, default=str)
        log("原始快照已存: %s" % args.json_out)

    # --- 与腾讯源对价 ---
    if args.compare:
        print("\n========== 与腾讯免费源对价 ==========")
        try:
            tx = fetch_tencent(codes)
        except Exception as e:
            log("腾讯源取数失败: %s: %s" % (type(e).__name__, e))
            tx = {}
        for c in codes:
            d = (snap or {}).get(c)
            if not isinstance(d, dict) or not d.get("last_px"):
                log("  %s: PTrade 无数据" % c)
                continue
            key = ptrade_to_tx(c)
            t = tx.get(key)
            if not t:
                log("  %s: 腾讯源无数据" % c)
                continue
            diff = abs(float(d["last_px"]) - t["price"])
            verdict = "一致" if diff < 0.011 else ("!! 不一致" if diff > 0.05 else "接近")
            log("  %s PTrade=%.3f 腾讯=%.3f 差=%.3f  [%s]  PTrade涨幅=%s 腾讯涨幅=%s"
                % (c, float(d["last_px"]), t["price"], diff, verdict,
                   d.get("px_change_rate"), t["pct"]))

    call_with_timeout(lambda: api.stocks_unsubscribe(codes), timeout=10)
    log("验证完成 (已取消订阅, 未下任何委托)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
