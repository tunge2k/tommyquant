# -*- coding: utf-8 -*-
"""QMT (迅投) 行情推送可行性验证脚本 (只读, 不下单)

用途
----
与 tools/ptrade_probe.py 同一套验证目标 (主推延迟 / 行情真实性 / 字段完整度),
但走迅投 xtquant 路线:

  1. xtquant 能否连上 QMT 客户端的行情服务 (connect rc == 0)
  2. 主推延迟: 订阅 tick 后, 价格变化到本地可见的间隔
  3. 行情真实性: 与腾讯免费源对价 (UAT/模拟环境的行情可能与真实市场有偏差)
  4. 字段完整度: bidGrp/offerGrp (买卖十档) 等是否有真实值

运行前提
--------
  1. QMT 客户端已启动并已登录, **且登录时勾选了【极简模式】**
     (官方 FAQ: "客户端是否以极简模式登录（登录qmt系统时需要勾选极简模式）";
      券商定制版可能裁掉这个选项, 此时 connect 会返回 -1)
  2. Python 版本: xtquant 官方支持 3.6~3.12, 但实测当前安装的
     xtquant 250807 已带 cp313 原生扩展 (xtpythonclient.cp313-win_amd64.pyd),
     Python 3.13 可正常导入。优先用 3.11~3.12, 3.13 也可运行。

     py -3.11 tools\\qmt_probe.py --compare

安全边界
--------
本脚本**只调行情接口** (subscribe_quote / get_full_tick), 不调任何下单接口。
不读账号密码 —— xtquant 连的是客户端本地服务, 鉴权由已登录的 QMT 负责。

实测结论 (2026-12-02, 详见 docs/05-operations.md 第 5 节)
----------------------------------------------------------
  - 本机存在两套 QMT:
      A) 国金定制版 `D:\\国金QMT交易端模拟` —— 登录框**没有【极简模式】选项**
         ("极简模式" 中文串在 LoginDialog.dll 里搜不到, 但 slot_startMini 代码在),
         标准模式登录后 xtquant 服务端口 (国金 config/xtdata.ini 写 58670) 不监听,
         connect 返回 -1 => 需券商开通极简模式/MiniQMT 权限。
         客户端唯一监听的 51314 是 server_tradecom_ai (交易通道), 协议与 xtquant 不匹配。
      B) 光大证券标准迅投 QMT `D:\\光大证券金阳光QMT实盘` —— bin.x64 下**有**
         XtMiniQmt.exe / miniquote.exe / minibroker.exe (极简服务组件齐全),
         LoginDialog.dll 同样含 setMiniLoginFuc / slot_startMini 代码。
         但整个安装目录搜不到「极简」中文串, 且 userdata_mini 尚未生成,
         说明: 要么登录框同样裁掉了该入口, 要么登录后才动态创建 userdata_mini。
         => 需登录一次才能进一步判定。
  - connect rc = -1 的根因统一为「xtquant 服务端口未监听」, 即未以极简模式启动。

退出码
------
  0 = 验证通过
  1 = 参数/环境错误 (含 xtquant 不可导入)
  2 = xtquant 连不上 QMT (客户端未开极简模式 / 未登录)
  3 = 已连接但订阅后拿不到行情数据
"""
from __future__ import print_function

import argparse
import os
import sys
import time

# 腾讯免费源 (对价用), 仅标准库实现
TENCENT_URL = "https://qt.gtimg.cn/q="


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg))
    sys.stdout.flush()


def qmt_to_tx(code):
    """QMT 代码格式 -> 腾讯代码格式 (600000.SH -> sh600000)"""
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
    """腾讯行情 (对价用)。codes 为 QMT 格式 600000.SH -> sh600000"""
    import urllib.request
    url = TENCENT_URL + ",".join(qmt_to_tx(c) for c in codes)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    raw = urllib.request.urlopen(req, timeout=8).read().decode("gbk", errors="replace")
    return parse_tencent(raw)


def _discover_qmt_paths():
    """自动探测 QMT 安装目录 (找 userdata_mini / userdata)

    常见安装位置: D:\\国金QMT交易端模拟、D:\\光大证券金阳光QMT实盘 等。
    可用 QMT_HOME 环境变量直接指定。
    """
    cands = []
    env = os.environ.get("QMT_HOME")
    if env:
        cands.append(env)
    for base in ("C:\\", "D:\\", "E:\\"):
        if not os.path.isdir(base):
            continue
        try:
            for name in os.listdir(base):
                p = os.path.join(base, name)
                if os.path.isdir(p) and ("QMT" in name.upper() or "迅投" in name
                                        or "极速" in name or "金阳光" in name):
                    cands.append(p)
        except OSError:
            continue
    return cands


def _candidate_data_dirs():
    """列出所有候选的行情服务数据目录, userdata_mini 优先

    xtquant 官方 FAQ: 极简模式(用户数据目录)为 <安装目录>\\userdata_mini。
    未以极简模式登录过的客户端不会生成该目录, 此时退而用 userdata 试连。
    """
    mini, plain = [], []
    for base in _discover_qmt_paths():
        for sub, bucket in (("userdata_mini", mini), ("userdata", plain)):
            p = os.path.join(base, sub)
            if os.path.isdir(p):
                bucket.append(p)
    return mini + plain


def main():
    ap = argparse.ArgumentParser(description="QMT 行情推送可行性验证 (只读)")
    ap.add_argument("--codes", default="600000.SH,000001.SZ,510300.SH",
                    help="标的代码, QMT 格式 (600000.SH / 000001.SZ)")
    ap.add_argument("--path", default="",
                    help="QMT 的 userdata_mini 目录 (默认自动探测)")
    ap.add_argument("--wait", type=int, default=30,
                    help="等待行情到达的最长秒数 (默认 30)")
    ap.add_argument("--compare", action="store_true", help="与腾讯免费源对价")
    args = ap.parse_args()

    codes = [c.strip() for c in args.codes.split(",") if c.strip()]

    try:
        import xtquant
        from xtquant.xttrader import XtQuantTrader
        from xtquant.xtdata import subscribe_quote, get_full_tick
    except Exception as e:
        log("导入 xtquant 失败: %s: %s" % (type(e).__name__, e))
        log("  -> xtquant 官方支持 3.6~3.12; 当前安装的版本若缺对应 cpXXX 原生扩展"
            "会报 No module named 'xtquant.IPythonApiClient'")
        return 1

    dirs = [args.path] if args.path else _candidate_data_dirs()
    if not dirs:
        log("找不到 QMT 的 userdata_mini 目录, 请用 --path 指定")
        log("  -> 候选安装位置:")
        for c in _discover_qmt_paths():
            log("     %s" % c)
        return 1
    log("候选数据目录: %s" % ", ".join(dirs))
    log("标的: %s" % ", ".join(codes))

    # 逐个候选目录尝试连接: 同一 session 两次 connect 之间必须超过 3 秒,
    # 所以 session 每次都换新值, 且两次连接之间 sleep 3.5 秒
    trader = None
    for i, path in enumerate(dirs):
        session = int(time.time() * 1000) % 100000 + i
        log("connect path=%s (session=%d) ..." % (path, session))
        t = XtQuantTrader(path, session)
        rc = t.connect()
        log("connect rc = %s" % rc)
        if rc == 0:
            trader = t
            break
        if i < len(dirs) - 1:
            time.sleep(3.5)
    if trader is None:
        log("  -> xtquant 连不上 QMT。官方 FAQ 的原因:")
        log("     1) 登录 QMT 时必须勾选【极简模式】(券商定制版可能裁掉了这个选项)")
        log("     2) path 要指向安装目录下的 userdata_mini")
        log("     3) 同一 session 两次 connect 之间需间隔 >3 秒")
        log("     4) 客户端必须处于已登录状态, 且极简服务进程(miniquote/XtMiniQmt)已启动")
        return 2

    log("已连接, is_connected=%s" % trader.is_connected())

    log("订阅 tick ...")
    subscribe_quote(codes, period="tick")

    log("等待行情 (最多 %ds) ..." % args.wait)
    t0 = time.time()
    last = {}
    ticks = {}
    while time.time() - t0 < args.wait:
        try:
            ticks = get_full_tick(codes) or {}
        except Exception as e:
            log("get_full_tick 异常: %s: %s" % (type(e).__name__, e))
            time.sleep(1.0)
            continue
        valid = {c: d for c, d in ticks.items()
                 if isinstance(d, dict) and d.get("lastPrice")}
        if valid:
            log(">>> 收到行情 (%.1f 秒)" % (time.time() - t0))
            for c, d in valid.items():
                px = d.get("lastPrice")
                if last.get(c) != px:
                    if last.get(c) is not None:
                        log("  价格变化 %s: %s -> %s" % (c, last.get(c), px))
                    last[c] = px
            break
        time.sleep(1.0)

    if not ticks:
        log("!! 未取到任何行情")
        return 3

    print("\n========== 行情快照 ==========")
    for c in codes:
        d = (ticks or {}).get(c) or {}
        if not d:
            log("  %s: 无数据" % c)
            continue
        log("  %s last=%s open=%s high=%s low=%s vol=%s amount=%s time=%s"
            % (c, d.get("lastPrice"), d.get("openPrice"), d.get("highPrice"),
               d.get("lowPrice"), d.get("volume"), d.get("amount"), d.get("time")))
        bid = d.get("bidGrp") or []
        offer = d.get("offerGrp") or []
        log("      委买 %d 档 / 委卖 %d 档" % (len(bid), len(offer)))
        if bid:
            log("      委买1: %s" % (bid[0],))
        if offer:
            log("      委卖1: %s" % (offer[0],))

    if args.compare:
        print("\n========== 与腾讯免费源对价 ==========")
        try:
            tx = fetch_tencent(codes)
        except Exception as e:
            log("腾讯源取数失败: %s: %s" % (type(e).__name__, e))
            tx = {}
        for c in codes:
            d = (ticks or {}).get(c) or {}
            if not d.get("lastPrice"):
                log("  %s: QMT 无数据" % c)
                continue
            t = tx.get(qmt_to_tx(c))
            if not t:
                log("  %s: 腾讯源无数据" % c)
                continue
            diff = abs(float(d["lastPrice"]) - t["price"])
            verdict = "一致" if diff < 0.011 else ("!! 不一致" if diff > 0.05 else "接近")
            log("  %s QMT=%.3f 腾讯=%.3f 差=%.3f  [%s]"
                % (c, float(d["lastPrice"]), t["price"], diff, verdict))

    log("验证完成 (只读, 未下任何委托)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
