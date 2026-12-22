"""共享渲染器: 顶部导航 / ETF 校验 / HTML 模板 / 稳健性面板 (拆分自 streamlit_app.py)"""
import streamlit as st
import pandas as pd
import numpy as np
import robust_backtest as rb
from backtest_engine import STRATEGIES, run_backtest, MarketCapStrategy
from ui.i18n import lang, page_label, MAIN_PAGES, STRATEGY_SUBPAGES, MORE_SUBPAGES   # 拆分后本模块独立可导入, 必须显式引入
from ui.data import get_cost_params, get_limit_rules, run_backtest_auto

def _render_etf_rebalance_validation(result: dict, params: dict):
    """「ETF调仓策略」内置校验: 回测年限 / 初始仓位 / 调仓规则 逐项判定 + meta 摘要"""
    try:
        import etf_rebalance as _erc
    except Exception:
        return
    meta = result.get("meta") or {}
    if meta:
        _eff = meta.get("rank_metric_effective", params.get("rank_metric", ""))
        _fb = meta.get("rank_metric_fallback_reason")
        st.caption(
            f"排序指标：{_eff}" + (f"（自动回退：{_fb}）" if _fb else "")
            + f" · 回测年限 {float(meta.get('years', 0)):.1f} 年"
            + f" · 定期换股 {meta.get('annual_swaps', 0)} 次"
            + f" · 偏差调仓 {meta.get('deviation_trades', 0)} 笔"
            + (f" · 资金不足跳过 {meta['cash_short_skips']} 次"
               if meta.get("cash_short_skips") else "")
            + f" · 初始仓位 {float(meta.get('initial_position_ratio', 0)) * 100:.1f}%"
            + f" · 标的池 {meta.get('universe_size', 0)} 只")
        # 现金安全垫保护: 参数 + 触发统计 + 逐次审计记录
        _cg = meta.get("cash_guard") or {}
        _cg_log = meta.get("cash_guard_log") or []
        if _cg.get("enabled"):
            st.caption(
                f"🛡 现金安全垫保护：预警 {float(_cg.get('mult', 0)):.1f}×单次偏差调仓需求"
                f"（阈值 {float(_cg.get('threshold', 0)):,.0f} 元）"
                f" · 触发 {int(_cg.get('triggers', 0) or 0)} 次"
                + (f" · 额外卖出 {float(_cg.get('extra_sell_amount', 0)):,.0f} 元"
                   if _cg_log else "")
                + f" · 单次额外上限 {float(_cg.get('max_extra', 0)):.0%}")
            if _cg_log:
                with st.expander(f"🛡 现金保护触发记录（{len(_cg_log)} 次）", expanded=False):
                    _cg_df = pd.DataFrame(_cg_log).rename(columns={
                        "date": "日期", "code": "标的", "trigger_cash": "触发时余额",
                        "threshold": "预警阈值", "planned_qty": "原计划卖出(股)",
                        "extra_qty": "额外卖出(股)", "actual_qty": "实际卖出(股)",
                        "extra_ratio": "额外比例", "extra_value": "补足现金",
                        "target_position": "目标仓位", "position_pct_after": "执行后仓位",
                        "cash_after": "执行后余额", "cash_ratio_after": "执行后现金比例",
                        "unit_need": "单次调仓需求", "mult": "预警倍数",
                    })
                    _cols = [c for c in ("日期", "标的", "触发时余额", "预警阈值",
                                         "原计划卖出(股)", "额外卖出(股)", "实际卖出(股)",
                                         "额外比例", "补足现金", "目标仓位", "执行后仓位",
                                         "执行后余额") if c in _cg_df.columns]
                    _show = _cg_df[_cols].copy()
                    if "额外比例" in _show.columns:
                        _show["额外比例"] = _show["额外比例"].apply(
                            lambda v: f"{float(v):.0%}")
                    if "目标仓位" in _show.columns:
                        _show["目标仓位"] = _show["目标仓位"].apply(
                            lambda v: f"{float(v):.0%}")
                    if "执行后仓位" in _show.columns:
                        _show["执行后仓位"] = _show["执行后仓位"].apply(
                            lambda v: f"{float(v):.0%}")
                    st.dataframe(_show, width="stretch", hide_index=True)
    try:
        checks = _erc.validate_result(result, params)
    except Exception as _e:
        st.warning(f"校验模块执行失败：{_e}")
        return
    if not checks:
        return
    with st.expander("✅ 内置校验（回测年限 / 仓位 / 调仓规则）", expanded=True):
        rows = [{"校验项": c.get("name", ""),
                 "结果": "✅ 通过" if c.get("passed") else "❌ 未通过",
                 "详情": c.get("detail", "")} for c in checks]
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)


def _render_etf_grid_validation(result: dict, params: dict):
    """「ETF网格策略」内置校验: 回测年限 / 底仓 / 价格触发 / 整数成交 逐项判定 + meta 摘要"""
    try:
        import etf_grid
    except Exception:
        return
    meta = result.get("meta") or {}
    if meta:
        st.caption(
            f"固定标的 {', '.join(meta.get('selected_codes') or []) or '无'}"
            + f" · 回测年限 {float(meta.get('years', 0)):.1f} 年"
            + f" · 网格买入 {meta.get('grid_buys', 0)} 笔 / 卖出 {meta.get('grid_sells', 0)} 笔"
            + (f" · 分母非正跳过 {meta['denominator_skips']} 次"
               if meta.get("denominator_skips") else "")
            + (f" · 现金不足跳过 {meta['cash_short_skips']} 次"
               if meta.get("cash_short_skips") else "")
            + f" · 初始底仓 {float(meta.get('initial_position_ratio', 0)) * 100:.1f}%"
            + f" · 标的池 {meta.get('universe_size', 0)} 只")
    try:
        checks = etf_grid.validate_grid_result(result, params)
    except Exception as _e:
        st.warning(f"校验模块执行失败：{_e}")
        return
    if not checks:
        return
    with st.expander("✅ 内置校验（回测年限 / 底仓 / 网格规则）", expanded=True):
        rows = [{"校验项": c.get("name", ""),
                 "结果": "✅ 通过" if c.get("passed") else "❌ 未通过",
                 "详情": c.get("detail", "")} for c in checks]
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)


def _render_top_nav(cur_page: str, subtitle: str = None, cfg_toggle=None):
    """页面顶部: 页面标题 h3 + (可选) subtitle caption + (可选) 工具按钮 + 分隔线.

    所有页面用同一套头部, 取代之前「_render_top_nav 胶囊 + hero-banner」双重头部。
    """
    page_title_map = {}
    for k, zh, _ in MAIN_PAGES:
        page_title_map[k] = zh
    for k, zh, _ in STRATEGY_SUBPAGES + MORE_SUBPAGES:
        page_title_map[k] = zh
    title = page_title_map.get(cur_page, page_label(cur_page))

    cols = st.columns([1, 1]) if cfg_toggle else st.columns([1])
    with cols[0]:
        st.markdown(f"### {title}")
        if subtitle:
            st.caption(subtitle)
    if cfg_toggle:
        with cols[1]:
            if st.button("⚙️ 设置", key="top_cfg"):
                cfg_toggle()
    st.markdown("---")




# ==================== 各页面渲染 ====================

_MARKET_CARDS_HTML = r"""
<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>
  * { box-sizing: border-box; }
  body { margin:0; background:#0e1422; font-family:'Inter',-apple-system,BlinkMacSystemFont,
                   'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif;
         display:flex; flex-direction:column; }
  /* ---- 世界地图: 横向填满容器, 纵向按 viewBox 比例 (1000:500=2:1) 等比缩放 ---- */
  .mapwrap { position:relative; border:1px solid rgba(148,176,214,.14);
             border-radius:12px; background:linear-gradient(180deg,#101a2c,#0e1422); padding:2px 4px;
             container-type: inline-size;
             /* flex 列容器里 margin:auto 会放弃拉伸按内容收缩, 必须显式 width:100%,
                否则容器塌缩到 padding 宽度 (曾实测 9.6px), 地图 0×0 不可见 */
             width:100%; max-width:960px; margin:0 auto; }
  .mapinner { position:relative; }
  svg.ww { width:100%; height:auto; display:block; }
  .ctx path { fill:#121a29; stroke:#1d283c; stroke-width:.45; stroke-linejoin:round; }
  .cty { fill:#263146; stroke:#3a4a66; stroke-width:.7; stroke-linejoin:round; cursor:pointer;
         transition:fill .3s ease, stroke .3s ease; }
  .cty:hover { filter:brightness(1.6) !important; }
  /* 开盘中: 整块国家明暗脉冲呼吸 (只调明度不调色相, 保留涨跌底色) */
  .cty.live { animation:breathe 1.9s ease-in-out infinite alternate; }
  @keyframes breathe { from { filter:brightness(.72); } to { filter:brightness(1.5); } }
  .mk { cursor:pointer; }
  .mk circle { stroke:#d9a441; fill:rgba(217,164,65,.45); stroke-width:1.2; transition:fill .25s; }
  .mk:hover circle { filter:brightness(1.5) !important; }
  .mk.live circle { animation:breathe 1.9s ease-in-out infinite alternate; }
  /* 国名随地图容器宽度等比缩放: 手机窄屏不再只看到国名看不到地图
     (cqw=容器宽度百分比, 不支持时退回 vw) */
  .cname { position:absolute; transform:translate(-50%,-50%);
           font-size: clamp(5px, 1.35vw, 12px);
           font-size: clamp(5px, 1.35cqw, 12px); font-weight:600;
           color:#a9b8dc; pointer-events:none; text-shadow:0 1px 3px #000; letter-spacing:.2px; }
  /* ---- 悬停浮层: 该国全部指数实时行情 ---- */
  .tipbox { position:absolute; z-index:20; min-width:200px; display:none;
            background:rgba(12,14,34,.97); border:1px solid rgba(148,176,214,.28);
            border-radius:10px; padding:8px 10px; box-shadow:0 8px 24px rgba(0,0,0,.55);
            pointer-events:none; font-variant-numeric:tabular-nums; }
  .tbh { font-size:12px; font-weight:700; color:#9fc6e0; margin-bottom:5px;
         display:flex; justify-content:space-between; gap:10px; }
  .tbh span:last-child { font-weight:400; color:#6b7596; font-size:10px; }
  .tbr { display:flex; justify-content:space-between; gap:14px; font-size:11.5px; line-height:1.7; }
  .tbr .n { color:#b6c2d6; }
  .hint { position:absolute; right:9px; bottom:4px; font-size:10px; color:#6b7596; }
  /* ---- 商品/汇率/加密 胶囊 ---- */
  /* 胶囊单行横向滚动: 手机窄屏不换行, 避免堆叠 5 行挤高组件 */
  .chips { display:flex; flex-wrap:nowrap; gap:6px; margin-top:8px; flex:none;
           overflow-x:auto; scrollbar-width:thin; -webkit-overflow-scrolling:touch;
           touch-action:pan-x; overscroll-behavior-x:contain; }
  .chip { display:flex; align-items:center; gap:6px; background:#141c2c; cursor:pointer;
          white-space:nowrap; flex:0 0 auto;
          border:1px solid rgba(148,176,214,.18); border-radius:999px; padding:4px 10px;
          font-size:11.5px; color:#b6c2d6; font-variant-numeric:tabular-nums;
          transition:border-color .15s, box-shadow .15s; }
  .chip:hover { border-color:#4aa8d8; box-shadow:0 0 10px rgba(74,168,216,.18); }
  .chip b { font-weight:600; }
  .foot { margin-top:6px; font-size:10.5px; color:#6b7596; flex:none; }
  /* ---- K线面板 (点击国家后就地展开, 不占额外高度) ---- */
  .chartwrap { display:none; border:1px solid rgba(148,176,214,.22); border-radius:12px;
               background:linear-gradient(180deg,#101a2c,#0e1422); padding:6px 10px 2px;
               flex:1; min-height:0; }
  .chartwrap.on { display:flex; flex-direction:column; }
  .chead { display:flex; align-items:center; justify-content:space-between; margin-bottom:4px; }
  .chead .t { font-size:13px; font-weight:700; color:#9fc6e0; }
  .mx { cursor:pointer; color:#8b95b5; font-size:13px; padding:1px 7px; border-radius:6px; }
  .mx:hover { background:#1c263a; color:#fff; }
  .mbar { display:flex; flex-wrap:wrap; gap:6px; margin-bottom:4px; }
  .tg { font-size:11px; padding:2px 9px; border-radius:999px; cursor:pointer;
        border:1px solid #2c3c66; color:#b6c2d6; user-select:none; }
  .tg.on { background:rgba(74,168,216,.14); border-color:#4aa8d8; color:#9fc6e0; }
  canvas { width:100%; flex:1; min-height:0; display:block; }
  .mfoot { font-size:10px; color:#5c6688; text-align:right; }
  /* 窄屏: 地图保持按屏宽等比缩放、整幅可见 (不放大、不横向滑动);
     组件下方空白由 fitFrame 按内容高度自适应 iframe 消除,
     胶囊行本身单行横向滚动 (见 .chips) */
  @media (max-width:700px){
    .hint { display:none; }   /* 触屏无悬停, 省掉右下角提示 */
    /* 手机组件高度有限: 打开 K 线时收起地图, 高度让给图表 */
    body:has(.chartwrap.on) .mapwrap { display:none; }
  }
</style></head><body>
<div class="mapwrap" id="mapwrap">
  <div class="mapinner" id="mapinner">
  <svg class="ww" viewBox="0 0 1000 500" preserveAspectRatio="xMidYMid meet" aria-label="世界主要市场国家分布图">
    <g class="ctx">__CTX_PATHS__</g>
    <g class="trk">__TRK_PATHS__</g>
    <g class="mk" data-c="香港"><circle cx="817" cy="192" r="4.2"/></g>
    <g class="mk" data-c="新加坡"><circle cx="788" cy="246" r="4.2"/></g>
  </svg>
__LABELS__
  <div class="hint">悬停查看 · 点击看 K 线</div>
  <div class="tipbox" id="tipbox"></div>
  </div>
</div>
<div class="chips" id="chips"></div>
<div class="foot" id="meta">连接行情中...</div>
<div class="chartwrap" id="chartwrap">
  <div class="chead"><span class="t" id="mtitle">K 线</span><span class="mx" id="mclose">✕ 关闭</span></div>
  <div class="mbar" id="mbar"></div>
  <canvas id="mcv" width="1480" height="476"></canvas>
  <div class="mfoot" id="mfoot"></div>
</div>
<script>
const ITEMS = __ITEMS__;
const PALETTE = __PALETTE__;
const UP="#dc2626", DOWN="#16a34a", FLAT="#64748b";
const STATE = {};
/* 用后端兜底行情预填, 首屏即可按涨跌着色, 不必等 2 秒刷新 */
ITEMS.forEach(function(it){ if(it.price) STATE[it.code]={price:it.price,pct:it.pct}; });
function fmtPrice(v){ return v>=10000 ? v.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2}) : v.toFixed(2); }
function arrow(p){ return p>0?"▲":(p<0?"▼":"—"); }
function colorOf(p){ return p>0?UP:(p<0?DOWN:FLAT); }
function itemsOf(c){ return ITEMS.filter(function(it){ return it.group === c; }); }
/* ---- 国家按实时涨跌着色: 色系内各国色阶不同 (PALETTE 由后端按语言注入) ---- */
function shadeColor(hex, amt){
  var c = String(hex).replace('#',''); if(c.length !== 6) return hex;
  var num = parseInt(c, 16);
  var r = Math.max(0, Math.min(255, (num >> 16) + amt));
  var g = Math.max(0, Math.min(255, ((num >> 8) & 0xff) + amt));
  var b = Math.max(0, Math.min(255, (num & 0xff) + amt));
  return '#' + ((1 << 24) | (r << 16) | (g << 8) | b).toString(16).slice(1);
}
function countryPct(c){
  var its = itemsOf(c), s = 0, n = 0;
  its.forEach(function(it){ var st = STATE[it.code]; if(st && st.price){ s += st.pct; n++; } });
  return n ? s / n : null;
}
function paintCountries(){
  document.querySelectorAll('.cty[data-c],.mk').forEach(function(el){
    var c = el.getAttribute('data-c'); if(!c) return;
    var p = countryPct(c), col;
    if(p === null){ col = PALETTE.flat; }
    else if(p > 0.001){ col = (typeof PALETTE.up === 'string') ? PALETTE.up : (PALETTE.up[c] || PALETTE.flat); }
    else if(p < -0.001){ col = (typeof PALETTE.down === 'string') ? PALETTE.down : (PALETTE.down[c] || PALETTE.flat); }
    else { col = PALETTE.flat; }
    var circ = (el.tagName === 'g') ? el.querySelector('circle') : null;
    if(circ){ circ.style.fill = col; circ.style.stroke = shadeColor(col, 55); }
    else { el.style.fill = col; el.style.stroke = shadeColor(col, 45); }
  });
}
/* ---- 悬停浮层: 国家 -> 该国全部指数 ---- */
function buildTip(c){
  const rows = itemsOf(c).map(function(it){
    const s = STATE[it.code];
    const px = (s && s.price) ? fmtPrice(s.price) : '--';
    const pct = (s && s.price) ? (arrow(s.pct)+Math.abs(s.pct).toFixed(2)+'%') : '--';
    const col = (s && s.price) ? colorOf(s.pct) : '#5c6688';
    return '<div class="tbr"><span class="n">'+it.name+'</span>'+
           '<span><span style="color:#9fb0d6">'+px+'</span> '+
           '<span style="color:'+col+';font-weight:600">'+pct+'</span></span></div>';
  }).join('');
  const t = new Date().toLocaleTimeString('zh-CN',{hour12:false});
  return '<div class="tbh"><span>'+c+'</span><span>'+t+'</span></div>'+
         (rows || '<div class="tbr"><span class="n">暂无行情</span></div>');
}
function showTip(c, ev){
  const box = document.getElementById('tipbox');
  if(!itemsOf(c).length) return;
  box.dataset.c = c;
  box.innerHTML = buildTip(c);
  box.style.display = 'block';
  const wrap = document.getElementById('mapinner').getBoundingClientRect();
  let x = ev.clientX - wrap.left + 14, y = ev.clientY - wrap.top + 10;
  const bw = box.offsetWidth, bh = box.offsetHeight;
  if(x + bw > wrap.width - 4) x = ev.clientX - wrap.left - bw - 12;
  if(y + bh > wrap.height - 4) y = Math.max(2, wrap.height - bh - 6);
  box.style.left = Math.max(2, x) + 'px';
  box.style.top = Math.max(2, y) + 'px';
}
function hideTip(){ document.getElementById('tipbox').style.display = 'none'; }
/* ---- K线面板 ---- */
let CH = { code:'', name:'', group:'', klt:101, bars:[], view:null, hov:-1 };   // view: 滚轮缩放可视窗口 {i0,i1}, null=全量; hov: 悬停K线索引
function barHtml(){
  const ps = [['日K',101],['周K',102],['月K',103]];
  let html = itemsOf(CH.group).map(function(x){
    return '<span class="tg'+(x.code===CH.code?' on':'')+'" data-code="'+x.code+'">'+x.name+'</span>';
  }).join('');
  html += '<span style="width:8px"></span>';
  html += ps.map(function(p){
    return '<span class="tg'+(p[1]===CH.klt?' on':'')+'" data-klt="'+p[1]+'">'+p[0]+'</span>';
  }).join('');
  const box = document.getElementById('mbar');
  box.innerHTML = html;
  box.querySelectorAll('[data-code]').forEach(function(el){
    el.onclick = function(){
      const it = ITEMS.find(function(x){ return x.code === el.dataset.code; });
      if(it) openChart(it.group, it);
    };
  });
  box.querySelectorAll('[data-klt]').forEach(function(el){
    el.onclick = function(){ CH.klt = Number(el.dataset.klt); CH.view = null; CH.hov = -1; barHtml(); loadK(); };
  });
}
function openChart(group, it){
  CH = {code:it.code, name:it.name, group:group, klt:CH.klt||101, bars:[], view:null, hov:-1};
  document.getElementById('mtitle').textContent = group + ' · ' + it.name;
  document.getElementById('mfoot').textContent = '加载中...';
  document.getElementById('mapwrap').style.display = 'none';
  document.getElementById('chips').style.display = 'none';
  document.getElementById('chartwrap').classList.add('on');
  barHtml(); loadK(); fitFrame();
}
function closeChart(){
  document.getElementById('chartwrap').classList.remove('on');
  document.getElementById('mapwrap').style.display = '';
  document.getElementById('chips').style.display = '';
  fitFrame();
}
function loadK(){
  const it = ITEMS.find(function(x){ return x.code === CH.code; });
  if(!it) return;
  if(it.btc){ loadCryptoK(); return; }
  const url = 'https://push2his.eastmoney.com/api/qt/stock/kline/get?secid='+it.code+
              '&fields1=f1,f2,f3,f4,f5&fields2=f51,f52,f53,f54,f55,f56,f57'+
              '&klt='+CH.klt+'&fqt=1&end=20500101&lmt=180';
  emLoad(url).then(function(j){
    const kl = (j && j.data && j.data.klines) || [];
    if(!kl.length){ document.getElementById('mfoot').textContent = '⚠️ K线数据获取失败'; return; }
    CH.bars = kl.map(function(s){
      const a = s.split(',');
      return {d:a[0], o:+a[1], c:+a[2], h:+a[3], l:+a[4], v:+a[5]};
    });
    drawK();
  });
}
function loadCryptoK(){
  const inst = CH.code === 'BTC' ? 'BTC-USDT' : 'ETH-USDT';
  const bar = CH.klt===103 ? '1M' : (CH.klt===102 ? '1W' : '1D');
  fetch('https://www.okx.com/api/v5/market/candles?instId='+inst+'&bar='+bar+'&limit=180')
    .then(function(r){ return r.json(); })
    .then(function(j){
      const rows = (j && j.data) || [];
      CH.bars = rows.map(function(a){
        return {d:new Date(Number(a[0])).toISOString().slice(0,10),
                o:+a[1], h:+a[2], l:+a[3], c:+a[4], v:+a[5]};
      }).reverse();
      drawK();
    })
    .catch(function(){ document.getElementById('mfoot').textContent = '⚠️ K线数据获取失败'; });
}
function drawK(){
  const cv = document.getElementById('mcv'), ctx = cv.getContext('2d');
  const W = cv.width, H = cv.height, PL = 62, PR = 8, PT = 10, PB = 26;
  ctx.clearRect(0,0,W,H);
  const bars = CH.bars;
  if(!bars.length) return;
  /* 可视窗口 [i0,i1): 滚轮缩放后只画这段, CH.view=null 时为全量 */
  let i0 = 0, i1 = bars.length;
  if(CH.view){
    i0 = Math.max(0, Math.min(bars.length-1, CH.view.i0));
    i1 = Math.max(i0+1, Math.min(bars.length, CH.view.i1));
  }
  const vn = i1 - i0;
  let hi = -Infinity, lo = Infinity;
  for(let i=i0;i<i1;i++){ const b = bars[i]; if(b.h>hi)hi=b.h; if(b.l<lo)lo=b.l; }
  const pad = (hi-lo)*0.06 || 1;
  hi += pad; lo -= pad;
  const y = function(v){ return PT + (hi-v)/(hi-lo)*(H-PT-PB); };
  const cw = (W-PL-PR)/vn;
  const xOf = function(i){ return PL + (i-i0)*cw + cw/2; };
  ctx.font = '19px Inter,"PingFang SC",sans-serif';
  ctx.lineWidth = 1;
  for(let i=0;i<=4;i++){
    const v = lo + (hi-lo)*i/4, yy = y(v);
    ctx.strokeStyle = 'rgba(120,140,180,.16)';
    ctx.beginPath(); ctx.moveTo(PL, yy); ctx.lineTo(W-PR, yy); ctx.stroke();
    ctx.fillStyle = '#5c6688'; ctx.fillText(v.toFixed(2), 5, yy+6);
  }
  const dstep = Math.max(1, Math.floor(vn/6));
  for(let i=i0;i<i1;i++){
    if((i-i0)%dstep===0){ ctx.fillStyle = '#5c6688'; ctx.fillText(bars[i].d.slice(2), PL+(i-i0)*cw-16, H-6); }
  }
  for(let i=i0;i<i1;i++){
    const b = bars[i], cx = xOf(i);
    const col = b.c >= b.o ? UP : DOWN;
    ctx.strokeStyle = col; ctx.fillStyle = col;
    ctx.beginPath(); ctx.moveTo(cx, y(b.h)); ctx.lineTo(cx, y(b.l)); ctx.stroke();
    const top = y(Math.max(b.o,b.c)), bot = y(Math.min(b.o,b.c));
    const bw = Math.max(1.5, cw*0.62);
    if(bot-top < 1){ ctx.fillRect(cx-bw/2, top, bw, 1); }
    else if(b.c >= b.o){ ctx.strokeRect(cx-bw/2, top, bw, bot-top); }
    else { ctx.fillRect(cx-bw/2, top, bw, bot-top); }
  }
  /* 悬停十字光标 + OHLC 信息框 (光标所在K线的当日数据) */
  if(CH.hov >= i0 && CH.hov < i1){
    const b = bars[CH.hov], cx = xOf(CH.hov);
    ctx.save();
    ctx.strokeStyle = 'rgba(150,170,210,.7)'; ctx.setLineDash([4,4]); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(cx, PT); ctx.lineTo(cx, H-PB); ctx.stroke();
    ctx.restore();
    const pc = CH.hov > 0 ? bars[CH.hov-1].c : b.o;
    const pct = pc ? (b.c/pc - 1)*100 : 0;
    const lines = [b.d,
      '开 '+b.o.toFixed(2)+'   收 '+b.c.toFixed(2),
      '高 '+b.h.toFixed(2)+'   低 '+b.l.toFixed(2),
      '涨跌 '+(pct>0?'+':'')+pct.toFixed(2)+'%   量 '+(b.v/10000).toFixed(2)+'万手'];
    const boxW = 250, boxH = 4*24 + 12;
    let bx = cx + 16;
    if(bx + boxW > W - 4) bx = cx - 16 - boxW;
    const by = PT + 8;
    ctx.fillStyle = 'rgba(10,14,34,.94)';
    ctx.strokeStyle = 'rgba(120,140,180,.4)';
    ctx.beginPath();
    if(ctx.roundRect){ ctx.roundRect(bx, by, boxW, boxH, 8); } else { ctx.rect(bx, by, boxW, boxH); }
    ctx.fill(); ctx.stroke();
    ctx.font = '16px Inter,"PingFang SC",sans-serif';
    ctx.textAlign = 'left'; ctx.textBaseline = 'top';
    lines.forEach(function(s, i){
      ctx.fillStyle = i === 0 ? '#9fb0d6' : (i === 3 ? (pct>=0?'#f87171':'#4ade80') : '#e8edf8');
      ctx.fillText(s, bx + 12, by + 8 + i*24);
    });
  }
  const last = bars[bars.length-1];
  document.getElementById('mfoot').textContent =
    last.d+'  开 '+last.o.toFixed(2)+'  高 '+last.h.toFixed(2)+
    '  低 '+last.l.toFixed(2)+'  收 '+last.c.toFixed(2)+
    '  (共 '+bars.length+' 根'+(vn < bars.length ? ' · 可视 '+vn+' 根' : '')+')';
}
document.getElementById('mclose').onclick = closeChart;
/* 滚轮横向缩放: 以光标所在K线为锚点; mcv 固定1480px画布被CSS拉伸, 客户端坐标按比例换算 */
document.getElementById('mcv').addEventListener('wheel', function(e){
  const bars = CH.bars;
  if(!bars.length) return;
  e.preventDefault();
  const n = bars.length;
  const rect = this.getBoundingClientRect();
  const scale = this.width / (rect.width || this.width);   // 画布坐标 / CSS坐标
  const PL = 62, PR = 8;
  let i0 = 0, i1 = n;
  if(CH.view){
    i0 = Math.max(0, Math.min(n-1, CH.view.i0));
    i1 = Math.max(i0+1, Math.min(n, CH.view.i1));
  }
  const cnt = i1 - i0;
  const dy = e.deltaMode === 1 ? e.deltaY * 16 : (e.deltaMode === 2 ? e.deltaY * 400 : e.deltaY);
  const factor = Math.exp(dy * 0.005);   // 上滚放大看细节, 下滚缩小看全局
  const px = (e.clientX - rect.left) * scale;
  const anchor = i0 + (px - PL) / ((this.width - PL - PR) / cnt);   // 光标锚点(连续索引)
  const frac = (anchor - i0) / cnt;
  let nc = Math.round(cnt * factor);
  nc = Math.max(20, Math.min(n, nc));
  if(nc >= n){ CH.view = null; }
  else {
    let ni0 = Math.round(anchor - frac * nc);
    if(ni0 < 0) ni0 = 0;
    if(ni0 + nc > n) ni0 = n - nc;
    CH.view = {i0: ni0, i1: ni0 + nc};
    if(CH.hov >= 0){ CH.hov = Math.max(ni0, Math.min(ni0 + nc - 1, CH.hov)); }
  }
  drawK();
}, {passive:false});
/* 悬停十字光标: 光标所在K线显示当日 OHLC/涨跌/量 (mcv 固定1480px画布, 客户端坐标按比例换算) */
document.getElementById('mcv').addEventListener('mousemove', function(e){
  const bars = CH.bars;
  if(!bars.length) return;
  const n = bars.length;
  const rect = this.getBoundingClientRect();
  const scale = this.width / (rect.width || this.width);
  const PL = 62, PR = 8;
  let i0 = 0, i1 = n;
  if(CH.view){
    i0 = Math.max(0, Math.min(n-1, CH.view.i0));
    i1 = Math.max(i0+1, Math.min(n, CH.view.i1));
  }
  const cw = (this.width - PL - PR) / (i1 - i0);
  const px = (e.clientX - rect.left) * scale;
  let idx = i0 + Math.floor((px - PL) / cw);
  if(idx < i0) idx = i0;
  if(idx > i1 - 1) idx = i1 - 1;
  if(idx !== CH.hov){ CH.hov = idx; drawK(); }
});
document.getElementById('mcv').addEventListener('mouseleave', function(){
  if(CH.hov !== -1){ CH.hov = -1; drawK(); }
});
/* ---- 实时行情 ---- */
function setMeta(txt){ document.getElementById('meta').textContent = txt; }
function emLoad(url){
  return new Promise(function(res){
    var n='__emcb'+((emLoad._i=(emLoad._i||0)+1));
    var s=document.createElement('script');
    window[n]=function(d){res(d);try{delete window[n];}catch(e){}s.remove();};
    s.onerror=function(){res(null);try{delete window[n];}catch(e){}s.remove();};
    s.src=url+(url.indexOf('?')>=0?'&':'?')+'cb='+n;
    document.head.appendChild(s);
    setTimeout(function(){if(window[n]){res(null);try{delete window[n];}catch(e){}s.remove();}},6000);
  });
}
function paintChip(it){
  /* 服务端预填兜底: 手机网络直连东财/OKX 可能失败, 先渲染缓存值 */
  var st = STATE[it.code];
  if(!st || !st.price) return;
  var v = document.getElementById('cp_'+it.code), c = document.getElementById('cc_'+it.code);
  if(v){ v.textContent = fmtPrice(st.price); v.style.color = colorOf(st.pct); }
  if(c){ c.textContent = arrow(st.pct)+Math.abs(st.pct).toFixed(2)+'%'; c.style.color = colorOf(st.pct); }
}
function renderChips(){
  const others = ITEMS.filter(function(it){ return it.group === '其他'; });
  const box = document.getElementById('chips');
  box.innerHTML = others.map(function(it){
    return '<div class="chip" data-code="'+it.code+'"><span>'+it.flag+' '+it.name+'</span>'+
           '<b id="cp_'+it.code+'">--</b><span id="cc_'+it.code+'" style="color:#5c6688">--</span></div>';
  }).join('');
  others.forEach(paintChip);
  box.querySelectorAll('.chip').forEach(function(el){
    el.onclick = function(){
      const it = ITEMS.find(function(x){ return x.code === el.dataset.code; });
      if(it) openChart('其他', it);
    };
  });
}
function apply(code, price, pct){
  STATE[code] = {price:price, pct:pct};
  const v = document.getElementById('cp_'+code), c = document.getElementById('cc_'+code);
  if(v){ v.textContent = fmtPrice(price); v.style.color = colorOf(pct); }
  if(c){ c.textContent = arrow(pct)+Math.abs(pct).toFixed(2)+'%'; c.style.color = colorOf(pct); }
  const tb = document.getElementById('tipbox');
  if(tb.style.display === 'block' && tb.dataset.c) tb.innerHTML = buildTip(tb.dataset.c);
  paintCountries();
}
/* 腾讯行情兜底: 东财被风控/断连时用 qt.gtimg.cn 覆盖 A股/美股/港股 (9 个核心标的)。
   脚本执行后直接在 window 上挂 v_s_xxx 变量, 无需 JSONP 回调 */
const TX_MAP = {
  '1.000001':'s_sh000001', '0.399001':'s_sz399001', '0.399006':'s_sz399006',
  '1.000300':'s_sh000300', '100.DJIA':'s_usDJI', '100.SPX':'s_usINX',
  '100.NDX':'s_usNDX', '100.HSI':'s_hkHSI', '124.HSTECH':'s_hkHSTECH'
};
function loadTx(done){
  const codes = Object.keys(TX_MAP).filter(function(c){
    return ITEMS.some(function(i){ return i.code === c; }); });
  if(!codes.length){ done(false); return; }
  let got = false;
  const s = document.createElement('script');
  s.src = 'https://qt.gtimg.cn/q=' + codes.map(function(c){ return TX_MAP[c]; }).join(',') +
          '&_=' + Date.now();
  s.onload = function(){
    codes.forEach(function(c){
      const v = window['v_' + TX_MAP[c]];
      if(!v) return;
      const f = v.split('~');
      const p = parseFloat(f[3]), pct = parseFloat(f[5]);
      if(p > 0 && !isNaN(pct)){ apply(c, p, pct); got = true; }
    });
    done(got);
  };
  s.onerror = function(){ done(false); };
  document.body.appendChild(s);
}
let _em_cool_until = 0;   /* 全部失败后退避 60s, 避免每 2 秒硬撞风控越撞越黑 */
function pull(){
  if(Date.now() < _em_cool_until) return;
  const ids = ITEMS.filter(function(i){ return i.code.indexOf('.') > 0; })
                   .map(function(i){ return i.code; }).join(',');
  if(!ids) return;
  const q = '/api/qt/ulist.np/get?secids='+ids+
            '&fields=f1,f2,f3,f12,f13,f14&_='+Date.now();
  /* 多个东财 CDN 节点轮换: 手机网络/风控可能对单个节点返回空数据 */
  const hosts = ['https://push2.eastmoney.com',
                 'https://19.push2.eastmoney.com',
                 'https://60.push2.eastmoney.com'];
  let hi = 0;
  function failAll(){
    loadTx(function(ok){
      if(ok){
        const t = new Date().toLocaleTimeString('zh-CN',{hour12:false});
        setMeta('🕒 '+t+' 更新 · 腾讯行情兜底 (A股/美股/港股) · 点击看 K 线');
      } else {
        _em_cool_until = Date.now() + 60000;
        setMeta('📡 浏览器直连行情不可用，正在显示服务端缓存（刷新页面自动更新）');
      }
    });
  }
  function attempt(){
    emLoad(hosts[hi] + q).then(function(j){
      const rows = (j && j.data && j.data.diff) || [];
      if(!rows.length){
        if(++hi < hosts.length){ attempt(); return; }
        failAll();
        return;
      }
      rows.forEach(function(qq){
        if(qq.f2 === '-' || qq.f2 === undefined) return;
        const dec = Number(qq.f1) || 2;
        const p = Number(qq.f2) / Math.pow(10, dec);
        apply(qq.f13 + '.' + qq.f12, p, (Number(qq.f3) || 0) / 100);
      });
      const t = new Date().toLocaleTimeString('zh-CN',{hour12:false});
      setMeta('🕒 '+t+' 更新 · 悬停国家看行情 · 点击看 K 线 · 2 秒刷新（东方财富 / OKX）');
    }).catch(function(){
      if(++hi < hosts.length){ attempt(); return; }
      failAll();
    });
  }
  attempt();
}
function pullCrypto(inst, code){
  fetch('https://www.okx.com/api/v5/market/ticker?instId='+inst)
    .then(function(r){ return r.json(); })
    .then(function(j){
      const d = j && j.data && j.data[0];
      if(!d) return;
      const p = Number(d.last), o = Number(d.open24h);
      if(p && o) apply(code, p, (p / o - 1) * 100);
    })
    .catch(function(){});
}
/* 各国交易时段 (北京时间, 分钟; 夏令时近似取夏季口径, 与既有欧洲口径一致) */
const SESSIONS = {
  "中国":     [[570,690],[780,900]],
  "香港":     [[570,720],[780,960]],
  "台湾":     [[540,810]],
  "新加坡":   [[540,720],[780,1020]],
  "日本":     [[480,690],[750,900]],
  "韩国":     [[480,930]],
  "澳大利亚": [[480,840]],
  "泰国":     [[660,810],[900,1050]],
  "印尼":     [[600,750],[870,1010]],
  "马来西亚": [[540,750],[870,1020]],
  "越南":     [[600,750],[840,960]],
  "德国":     [[900,1410]],
  "法国":     [[900,1410]],
  "瑞士":     [[900,1410]],
  "荷兰":     [[900,1410]],
  "西班牙":   [[900,1410]],
  "英国":     [[960,1470]],
  "美国":     [[1290,1440],[0,240]],
  "巴西":     [[1260,1440],[0,270]],
  "墨西哥":   [[1350,1440],[0,300]]
};
function bjClock(){
  const d = new Date(Date.now() + 8*3600*1000);
  return {dow:d.getUTCDay(), min:d.getUTCHours()*60+d.getUTCMinutes()};
}
function isOpen(c){
  const s = SESSIONS[c];
  if(!s) return false;
  const k = bjClock();
  if(k.dow === 0 || k.dow === 6) return false;
  return s.some(function(w){ return k.min >= w[0] && k.min < w[1]; });
}
function paintSessions(){
  document.querySelectorAll('.cty,.mk').forEach(function(el){
    if(isOpen(el.dataset.c)) el.classList.add('live'); else el.classList.remove('live');
  });
}
/* 绑定交互 */
document.querySelectorAll('.cty,.mk').forEach(function(el){
  el.addEventListener('mouseenter', function(e){ showTip(el.dataset.c, e); });
  el.addEventListener('mousemove', function(e){ showTip(el.dataset.c, e); });
  el.addEventListener('mouseleave', hideTip);
  el.addEventListener('click', function(){
    hideTip();
    const its = itemsOf(el.dataset.c);
    if(its.length) openChart(el.dataset.c, its[0]);
  });
});
renderChips(); paintCountries(); pull(); pullCrypto('BTC-USDT','BTC'); pullCrypto('ETH-USDT','ETH'); paintSessions();
setInterval(pull, 2000);
setInterval(function(){ pullCrypto('BTC-USDT','BTC'); pullCrypto('ETH-USDT','ETH'); }, 5000);
setInterval(paintSessions, 30000);
/* ---- iframe 高度自适应: 内容(地图+胶囊+脚注/开K线面板)始终完整可见 ----
   Streamlit 组件协议 setFrameHeight。必须测量**实际内容底部**:
   document.scrollHeight 在 body 被撑高时(如 620 兜底)会虚报, 造成手机端大片空白 */
function fitFrame(){
  try{
    var b = 0;
    var cw = document.getElementById('chartwrap');
    if(cw && cw.classList.contains('on')) b = cw.getBoundingClientRect().bottom;
    else{
      var ch = document.getElementById('chips'), f = document.getElementById('meta');
      b = Math.max(ch ? ch.getBoundingClientRect().bottom : 0,
                   f ? f.getBoundingClientRect().bottom : 0);
    }
    var h = Math.ceil(b + 12);
    /* 合理性保护: 布局自反馈时测量值会暴涨到上万像素, 直接放弃调整,
       否则 iframe 会被撑到几万像素 (曾实测 21025px) */
    if (h < 200 || h > 720) return;
    /* Streamlit 的 html() 是静态帧, 会忽略 setFrameHeight 消息;
       同源 iframe 可直接改 frameElement 高度, 两路都试 */
    try{ if(window.frameElement) window.frameElement.style.height = h + 'px'; }catch(e){}
    window.parent.postMessage({isStreamlitMessage:true, type:'streamlit:setFrameHeight', height:h}, '*');
  }catch(e){}
}
window.addEventListener('load', function(){ fitFrame(); setTimeout(fitFrame, 300); setTimeout(fitFrame, 1200); });
window.addEventListener('resize', fitFrame);
/* ---- 胶囊行缓慢自动往返滚动 ----
   一行放不下时自动左右巡游 (约 18px/s, 单程十几秒); 手动触摸/悬停暂停 8s/3s */
(function(){
  const el = document.getElementById('chips');
  if(!el) return;
  let dir = 1, paused = 0;
  el.addEventListener('touchstart', function(){ paused = Date.now() + 8000; }, {passive:true});
  el.addEventListener('mouseenter', function(){ paused = Date.now() + 3000; });
  function step(){
    const max = el.scrollWidth - el.clientWidth;
    if(max > 10 && Date.now() > paused){
      el.scrollLeft += dir * 0.3;
      if(el.scrollLeft >= max - 1) dir = -1;
      if(el.scrollLeft <= 1) dir = 1;
    }
    requestAnimationFrame(step);
  }
  requestAnimationFrame(step);
})();
</script></body></html>
"""


def _auto_height(n_rows: int, row_px: int = 35, header_px: int = 38,
                 min_h: int = 140, max_h: int = 520) -> int:
    """表格高度随内容自适应

    少量数据时不留大片空白, 超出上限后才出现内部滚动条。
    row_px 为单行高度(含分隔线), header_px 为表头高度。
    """
    return int(max(min_h, min(header_px + row_px * max(int(n_rows), 1), max_h)))


_POSITIONS_HTML = r"""
<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>
  * { box-sizing: border-box; }
  body { margin:0; font-family:'Inter',-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif; color:#1a1f2e; }
  .sum { display:grid; grid-template-columns:repeat(4,1fr); gap:10px; margin-bottom:10px; }
  .m { background:#fff; border:1px solid #e8ecf1; border-radius:12px; padding:8px 14px;
       box-shadow:0 1px 2px rgba(17,24,39,.04); }
  .m .l { font-size:11px; color:#64748b; font-weight:500; text-transform:none; }
  .m .v { font-size:17px; font-weight:700; font-variant-numeric:tabular-nums; letter-spacing:-0.01em; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; background:#fff;
          border-radius:12px; overflow:hidden; box-shadow:0 1px 2px rgba(17,24,39,.04); }
  th { background:#f1f5f9; color:#475569; font-weight:600; font-size:11px;
       padding:8px 10px; border-bottom:1px solid #e8ecf1; text-align:right; white-space:nowrap; }
  th:nth-child(-n+2), td:nth-child(-n+2) { text-align:left; }
  td { padding:7px 10px; border-bottom:1px solid #f1f5f9; text-align:right;
       font-variant-numeric:tabular-nums; font-size:12.5px; }
  tr:nth-child(even) { background:#f8fafc; }
  tr:hover { background:#f1f5f9; }
  .meta { font-size:11px; color:#94a3b8; margin-top:8px; font-variant-numeric:tabular-nums; }
  /* 响应式 */
  @media (max-width: 768px) {
    .sum { grid-template-columns:repeat(2,1fr); gap:6px; margin-bottom:8px; }
    .m { padding:6px 8px; border-radius:10px; }
    .m .l { font-size:10.5px; }
    .m .v { font-size:15px; }
    table { font-size:11px; display:block; overflow-x:auto; -webkit-overflow-scrolling:touch;
            border-radius:10px; }
    th, td { padding:5px 6px; font-size:10.5px; }
  }
  @media (max-width: 480px) {
    .sum { gap:5px; }
    .m .v { font-size:14px; }
  }
</style></head><body>
<div class="sum" id="sum"></div>
<table id="tbl"></table>
<div class="meta" id="meta"></div>
<script>
const ROWS = __ROWS__;
const RT = {};
const UP="#dc2626", DOWN="#16a34a", FLAT="#64748b";
function money(v){ return v.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2}); }
/* ETF 场内基金价格惯例保留 3 位小数 (如 1.928), 股票 2 位 */
function isEtf(c){ var s=String(c||'').toLowerCase(); if(s.indexOf('sh')===0||s.indexOf('sz')===0||s.indexOf('bj')===0) s=s.slice(2); return /^(15|16|50|51|52|56|58)/.test(s); }
function px(v, c){ return (v==null||!isFinite(v)) ? '-' : (isEtf(c) ? v.toFixed(3) : v.toFixed(2)); }
function colorOf(v){ return v>0?UP:(v<0?DOWN:FLAT); }
function build(){
  let cost=0, mv=0, rt=0;
  const hdr='<thead><tr><th>代码</th><th>选股日</th><th>买入价</th><th>最新价</th>'+
            '<th>股数</th><th>市值</th><th>浮盈</th><th>浮盈%</th></tr></thead>';
  const body = ROWS.map(function(r){
    const p = RT[r.q] || r.last;
    if(RT[r.q]) rt++;
    const c = r.shares*r.buy, m = r.shares*p, pnl = m-c, pct = (p/r.buy-1)*100;
    cost += c; mv += m;
    const col = colorOf(pnl);
    return '<tr><td>'+r.c+'</td><td>'+r.date+'</td><td>'+px(r.buy, r.c)+'</td>'+
           '<td style="font-weight:600;color:'+col+'">'+px(p, r.c)+'</td>'+
           '<td>'+r.shares+'</td><td>'+money(m)+'</td>'+
           '<td style="color:'+col+'">'+money(pnl)+'</td>'+
           '<td style="color:'+col+'">'+pct.toFixed(2)+'%</td></tr>';
  }).join('');
  document.getElementById('tbl').innerHTML = hdr+'<tbody>'+body+'</tbody>';

  const totalPnl = mv-cost, totalPct = cost ? totalPnl/cost*100 : 0;
  document.getElementById('sum').innerHTML =
    '<div class="m"><div class="l">持仓数量</div><div class="v">'+ROWS.length+' 只</div></div>'+
    '<div class="m"><div class="l">投入成本</div><div class="v">'+money(cost)+'</div></div>'+
    '<div class="m"><div class="l">当前市值</div><div class="v">'+money(mv)+'</div></div>'+
    '<div class="m"><div class="l">总浮盈 (未含费)</div><div class="v" style="color:'+colorOf(totalPnl)+'">'+
    money(totalPnl)+' <span style="font-size:12px">'+totalPct.toFixed(2)+'%</span></div></div>';

  const t = new Date().toLocaleTimeString('zh-CN',{hour12:false});
  document.getElementById('meta').textContent = rt
    ? '🔵 '+rt+' 只实时行情 · '+t+' 更新 · 每 2 秒自动刷新（与东方财富同一数据源）'
    : '⚪ 非交易时段或行情未连接 · 显示最新收盘价';
}
/* 东财 push2 接口用 JSONP 方式请求: 绕过浏览器 CORS 限制(fetch 会报 net::ERR_FAILED) */
function emLoad(url){
  return new Promise(function(res){
    var n='__emcb'+((emLoad._i=(emLoad._i||0)+1));
    var s=document.createElement('script');
    window[n]=function(d){res(d);try{delete window[n];}catch(e){}s.remove();};
    s.onerror=function(){res(null);try{delete window[n];}catch(e){}s.remove();};
    s.src=url+(url.indexOf('?')>=0?'&':'?')+'cb='+n;
    document.head.appendChild(s);
    setTimeout(function(){if(window[n]){res(null);try{delete window[n];}catch(e){}s.remove();}},6000);
  });
}
function pull(){
  var ids = ROWS.map(function(r){return r.q;});
  if(!ids.length) return;
  // 分片请求: 每片最多 50 个 secid, 避免 URL 过长
  var chunks = [];
  for(var i=0;i<ids.length;i+=50) chunks.push(ids.slice(i,i+50));
  Promise.all(chunks.map(function(g){
    return emLoad('https://push2.eastmoney.com/api/qt/ulist.np/get?secids='+g.join(',')+
      '&fields=f1,f2,f3,f12,f13,f14&_='+Date.now())
      .then(function(j){ return (j && j.data && j.data.diff) || []; })
      .catch(function(){ return []; });
  })).then(function(groups){
    groups.forEach(function(rows){
      rows.forEach(function(q){
        if(q.f2 === '-' || q.f2 === undefined) return;
        var dec = Number(q.f1) || 2;
        RT[q.f13 + '.' + q.f12] = Number(q.f2) / Math.pow(10, dec);
      });
    });
    try { build(); } catch(e) {}
  });
}
build(); pull(); setInterval(pull, 2000);
</script></body></html>
"""


_PICKS_HTML = r"""
<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>
  * { box-sizing: border-box; }
  body { margin:0; font-family:'Inter',-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif; color:#1a1f2e; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; background:#fff;
          border-radius:12px; overflow:hidden; box-shadow:0 1px 2px rgba(17,24,39,.04); }
  th { background:#f1f5f9; color:#475569; font-weight:600; font-size:11px;
       padding:8px 10px; border-bottom:1px solid #e8ecf1; text-align:right; white-space:nowrap; }
  th:nth-child(-n+2), td:nth-child(-n+2), th:nth-last-child(-n+2), td:nth-last-child(-n+2) { text-align:left; }
  td { padding:7px 10px; border-bottom:1px solid #f1f5f9; text-align:right;
       font-variant-numeric:tabular-nums; white-space:nowrap; font-size:12.5px; }
  tr:nth-child(even) { background:#f8fafc; }
  tr:hover { background:#f1f5f9; }
  .pos { color:#dc2626; font-weight:600; } .neg { color:#16a34a; font-weight:600; } .flat { color:#64748b; }
  .meta { font-size:11px; color:#94a3b8; margin-top:8px; font-variant-numeric:tabular-nums; }
  tbody tr[data-q] { cursor:pointer; }
  tbody tr.sel { background:#e0edff !important; box-shadow:inset 3px 0 0 #2563eb; }
  /* K线面板 */
  .chart { margin-top:10px; background:#fff; border:1px solid #eef2f7; border-radius:12px;
           padding:8px 10px 4px; box-shadow:0 1px 2px rgba(17,24,39,.04); }
  .chart-head { display:flex; align-items:center; justify-content:space-between;
                gap:8px; margin-bottom:2px; }
  .chart-title { font-size:12.5px; font-weight:600; color:#334155;
                 white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .tabs { display:flex; gap:4px; flex:0 0 auto; }
  .tabs button { border:1px solid #e2e8f0; background:#f8fafc; color:#475569;
                 font-size:11px; padding:3px 9px; border-radius:6px; cursor:pointer;
                 font-family:inherit; }
  .tabs button.on { background:#2563eb; border-color:#2563eb; color:#fff; }
  canvas { display:block; width:100%; }
  /* 响应式 */
  @media (max-width: 768px) {
    table { display:block; overflow-x:auto; -webkit-overflow-scrolling:touch;
            border-radius:10px; font-size:11px; }
    th, td { padding:5px 6px; font-size:10.5px; white-space:nowrap; }
  }
</style></head><body>
<table id="tbl"></table>
<div class="meta" id="meta"></div>
<div class="chart">
  <div class="chart-head">
    <div class="chart-title" id="chart-title">📈 点击上方任意标的，查看其K线走势</div>
    <div class="tabs">
      <button data-klt="101" class="on">日线</button>
      <button data-klt="102">周线</button>
      <button data-klt="103">月线</button>
    </div>
  </div>
  <canvas id="cv" style="height:330px"></canvas>
</div>
<script>
const ROWS = __ROWS__;
const RT = {};
const KL = {};                 // K线缓存: secid|klt -> {name, arr}
const PRELOAD = __KLINES__;    // 预置 K 线 (来自本地库, 避免东财 push2his 在 iframe 内被拒)
let SEL = null, KLT = 101, CUR = null, HOV = -1;
/* 滚轮缩放的可视窗口 {i0,i1} (左闭右开), null=全量显示; 以光标位置为锚点横向缩放 */
let VIEW = null;
const ZOOM_MIN = 20;   // 放大后至少保留的K线根数

function money(v){ return (v==null||!isFinite(v)) ? '-' : v.toFixed(2); }
/* ETF 价格惯例 3 位小数 (如 1.928), 股票 2 位 */
function isEtf(c){ var s=String(c||'').toLowerCase(); if(s.indexOf('sh')===0||s.indexOf('sz')===0||s.indexOf('bj')===0) s=s.slice(2); return /^(15|16|50|51|52|56|58)/.test(s); }
function px2(v, c){ return (v==null||!isFinite(v)) ? '-' : (isEtf(c) ? v.toFixed(3) : v.toFixed(2)); }
function cls(v){ return v>0?'pos':(v<0?'neg':'flat'); }

function build(){
  const hdr = '<thead><tr><th>代码</th><th>选股价</th><th>现价</th><th>涨跌%</th>'+
              '<th>5日%</th><th>20日%</th><th>换手%</th><th>流通市值(亿)</th>'+
              '<th title="季报 EPS 估算；亏损股显示「亏损」；无数据显示 -">PE</th>'+
              '<th>ROE%</th><th>行业</th><th>信号</th></tr></thead>';
  let rt = 0;
  const body = ROWS.map(function(r){
    const q = RT[r.q];
    if(q !== undefined) rt++;
    const px = q !== undefined ? q : r.c0;
    const chg = q !== undefined && r.c0 ? (q/r.c0-1)*100 : null;
    const selCls = (SEL && SEL.q === r.q) ? ' class="sel"' : '';
    return '<tr data-q="'+r.q+'" data-c="'+r.c+'"'+selCls+'>'+
      '<td>'+r.c+'</td><td>'+px2(r.c0, r.c)+'</td>'+
      '<td class="'+(chg===null?'flat':cls(chg))+'" style="font-weight:600">'+px2(px, r.c)+'</td>'+
      '<td class="'+(chg===null?'flat':cls(chg))+'">'+(chg===null?'-':(chg>0?'+':'')+chg.toFixed(2)+'%')+'</td>'+
      '<td class="'+cls(r.r5)+'">'+(r.r5==null?'-':r.r5.toFixed(2)+'%')+'</td>'+
      '<td class="'+cls(r.r20)+'">'+(r.r20==null?'-':r.r20.toFixed(2)+'%')+'</td>'+
      '<td>'+money(r.to)+'</td><td>'+money(r.cap)+'</td>'+
      '<td>'+(r.pn ? '亏损' : money(r.pe))+'</td>'+
      '<td>'+money(r.roe)+'</td><td>'+r.ind+'</td><td>'+r.sig+'</td></tr>';
  }).join('');
  document.getElementById('tbl').innerHTML = hdr+'<tbody>'+body+'</tbody>';
  const t = new Date().toLocaleTimeString('zh-CN',{hour12:false});
  document.getElementById('meta').textContent = (rt
    ? '🔵 '+rt+' 只实时报价 · '+t+' 更新 · 每 2 秒自动刷新（与东方财富同一数据源）'
    : '⚪ 非交易时段或行情未连接 · 现价显示选股日收盘价') + ' · 点击行看K线';
}

/* 东财 push2 接口用 JSONP 方式请求: 绕过浏览器 CORS 限制(fetch 会报 net::ERR_FAILED) */
function emLoad(url){
  return new Promise(function(res){
    var n='__emcb'+((emLoad._i=(emLoad._i||0)+1));
    var s=document.createElement('script');
    window[n]=function(d){res(d);try{delete window[n];}catch(e){}s.remove();};
    s.onerror=function(){res(null);try{delete window[n];}catch(e){}s.remove();};
    s.src=url+(url.indexOf('?')>=0?'&':'?')+'cb='+n;
    document.head.appendChild(s);
    setTimeout(function(){if(window[n]){res(null);try{delete window[n];}catch(e){}s.remove();}},6000);
  });
}
function pull(){
  const ids = ROWS.map(function(r){return r.q;}).join(',');
  if(!ids) return;
  emLoad('https://push2.eastmoney.com/api/qt/ulist.np/get?secids='+ids+
        '&fields=f1,f2,f3,f12,f13,f14&_='+Date.now())
    .then(function(j){
      const rows = (j && j.data && j.data.diff) || [];
      rows.forEach(function(q){
        if(q.f2 === '-' || q.f2 === undefined) return;
        const dec = Number(q.f1) || 2;
        RT[q.f13 + '.' + q.f12] = Number(q.f2) / Math.pow(10, dec);
      });
      try { build(); } catch(e) {}
    })
    .catch(function(){});
}

/* ---------- K线 ---------- */
const PERIODS = {101:'日线', 102:'周线', 103:'月线'};

function setTitle(txt){ document.getElementById('chart-title').textContent = txt; }

function select(q, c){
  if(SEL && SEL.q === q && CUR){ return; }   // 已选中同一标的
  SEL = {q:q, c:c}; HOV = -1; CUR = null; VIEW = null;
  build(); draw();
  loadKline();
}

function loadKline(){
  if(!SEL) return;
  const key = SEL.q + '|' + KLT;
  if(KL[key]){ CUR = KL[key]; renderTitle(); draw(); return; }
  // 优先使用本地预置 K 线 (东财 push2his 接口在 Streamlit iframe 内会被拒)
  if(PRELOAD[key] && PRELOAD[key].arr && PRELOAD[key].arr.length){
    KL[key] = PRELOAD[key];
    CUR = KL[key]; renderTitle(); draw();
    return;
  }
  setTitle('⏳ ' + PERIODS[KLT] + ' K线加载中 · ' + SEL.c + ' ...');
  const url = 'https://push2his.eastmoney.com/api/qt/stock/kline/get?secid='+SEL.q+
    '&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57&klt='+KLT+
    '&fqt=1&end=20500101&lmt=260&_='+Date.now();
  emLoad(url)
    .then(function(j){
      const d = j && j.data;
      if(!d || !d.klines || !d.klines.length){
        if(SEL && SEL.q+'|'+KLT === key){ CUR = null; setTitle('⚠️ ' + SEL.c + ' 暂无K线数据'); draw(); }
        return;
      }
      const arr = d.klines.map(function(s){
        const p = s.split(',');
        return {d:p[0], o:+p[1], c:+p[2], h:+p[3], l:+p[4], v:+p[5]};
      });
      KL[key] = {name:d.name || '', arr:arr};
      if(!SEL || SEL.q+'|'+KLT !== key) return;   // 用户已切换标的/周期
      CUR = KL[key]; renderTitle(); draw();
    })
    .catch(function(){
      if(SEL && SEL.q+'|'+KLT === key){ setTitle('⚠️ ' + SEL.c + ' K线加载失败，请稍后重试'); }
    });
}

function renderTitle(){
  if(!CUR || !SEL) return;
  setTitle('📈 ' + (CUR.name ? CUR.name : '') + ' ' + SEL.c + ' · ' + PERIODS[KLT] +
           ' · 前复权 · 共 ' + CUR.arr.length + ' 根');
}

function maOf(a, n){
  const out = new Array(a.length).fill(null);
  let s = 0;
  for(let i=0;i<a.length;i++){
    s += a[i];
    if(i>=n) s -= a[i-n];
    if(i>=n-1) out[i] = s/n;
  }
  return out;
}

/* 可视窗口换算: 返回 [i0,i1) 左闭右开区间, VIEW=null 时为全量 */
function visRange(n){
  if(!VIEW) return [0, n];
  const a = Math.max(0, Math.min(n-1, VIEW.i0));
  const b = Math.max(a+1, Math.min(n, VIEW.i1));
  return [a, b];
}

function draw(){
  const cv = document.getElementById('cv');
  if(!cv) return;
  const W = cv.clientWidth || 760, H = 330;
  const dpr = window.devicePixelRatio || 1;
  cv.width = Math.round(W*dpr); cv.height = Math.round(H*dpr);
  const g = cv.getContext('2d');
  g.setTransform(dpr,0,0,dpr,0,0);
  g.clearRect(0,0,W,H);
  g.font = '11px Inter,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif';

  if(!CUR || !CUR.arr || CUR.arr.length < 2){
    g.fillStyle = '#94a3b8'; g.textAlign = 'center'; g.textBaseline = 'middle';
    g.fillText(SEL ? '暂无K线数据' : '👆 点击上方任一标的，查看其K线走势', W/2, H/2);
    return;
  }

  const arr = CUR.arr, n = arr.length;
  const vr = visRange(n), i0 = vr[0], i1 = vr[1], vn = i1 - i0;
  /* 当前标的为 ETF 时价格保留 3 位小数 (场内基金惯例) */
  const isEtfSel = SEL ? isEtf(SEL.c) : false;
  const fp = function(v){ return isEtfSel ? v.toFixed(3) : v.toFixed(2); };
  const PL = 6, PR = 52, PT = 22, PB = 18;
  const volH = Math.round((H - PT - PB) * 0.20);
  const priceH = H - PT - PB - volH - 10;
  const plotW = W - PL - PR;
  const step = plotW / vn;
  const bw = Math.max(1, Math.min(step * 0.64, 26));
  const xOf = function(i){ return PL + (i-i0)*step + step/2; };

  let hi = -Infinity, lo = Infinity;
  for(let i=i0;i<i1;i++){ if(arr[i].h > hi) hi = arr[i].h; if(arr[i].l < lo) lo = arr[i].l; }
  const padP = (hi-lo)*0.06 || Math.max(hi*0.01, 0.01);
  hi += padP; lo -= padP;
  const yOf = function(p){ return PT + (hi-p)/(hi-lo)*priceH; };

  /* 网格 + 右侧价格刻度 */
  g.strokeStyle = '#eef2f7';
  g.fillStyle = '#94a3b8'; g.textAlign = 'left'; g.textBaseline = 'middle';
  for(let i=0;i<=4;i++){
    const y = PT + priceH*i/4;
    g.beginPath(); g.moveTo(PL,y); g.lineTo(PL+plotW,y); g.stroke();
    g.fillText(fp(hi - (hi-lo)*i/4), PL+plotW+6, y);
  }

  /* 蜡烛 (红涨绿跌) */
  for(let i=i0;i<i1;i++){
    const k = arr[i], x = xOf(i);
    const col = k.c >= k.o ? '#ef4444' : '#16a34a';
    g.strokeStyle = col; g.fillStyle = col;
    g.beginPath(); g.moveTo(x, yOf(k.h)); g.lineTo(x, yOf(k.l)); g.lineWidth = 1; g.stroke();
    const y1 = yOf(Math.max(k.o, k.c)), y2 = yOf(Math.min(k.o, k.c));
    g.fillRect(x - bw/2, y1, bw, Math.max(1, y2-y1));
  }

  /* 成交量 */
  let maxV = 0;
  for(let i=i0;i<i1;i++) if(arr[i].v > maxV) maxV = arr[i].v;
  const yV = function(v){ return H - PB - (maxV ? v/maxV*volH : 0); };
  for(let i=i0;i<i1;i++){
    const k = arr[i], x = xOf(i);
    g.fillStyle = k.c >= k.o ? 'rgba(239,68,68,.5)' : 'rgba(22,163,74,.5)';
    g.fillRect(x - bw/2, yV(k.v), bw, (H-PB) - yV(k.v));
  }

  /* 均线 */
  const closes = arr.map(function(k){ return k.c; });
  const MAS = [[5,'#f59e0b'],[10,'#3b82f6'],[20,'#a855f7'],[60,'#0f766e']];
  const maData = MAS.map(function(m){ return {n:m[0], col:m[1], v:maOf(closes, m[0])}; });
  maData.forEach(function(item){
    g.strokeStyle = item.col; g.lineWidth = 1.2;
    g.beginPath();
    let started = false;
    for(let i=i0;i<i1;i++){
      if(item.v[i] == null) continue;
      const y = yOf(item.v[i]);
      if(!started){ g.moveTo(xOf(i), y); started = true; } else { g.lineTo(xOf(i), y); }
    }
    g.stroke();
  });
  g.lineWidth = 1;

  /* 均线图例 */
  let lx = PL + 2;
  g.textAlign = 'left'; g.textBaseline = 'top';
  maData.forEach(function(item){
    const last = item.v[i1-1];
    const txt = 'MA' + item.n + ' ' + (last==null ? '-' : fp(last));
    g.fillStyle = item.col;
    g.fillText(txt, lx, 4);
    lx += g.measureText(txt).width + 12;
  });

  /* 底部日期 (按可视区间均分) */
  g.fillStyle = '#94a3b8'; g.textBaseline = 'top';
  const cnt = Math.min(6, vn);
  for(let i=0;i<cnt;i++){
    const idx = cnt > 1 ? i0 + Math.round(i*(vn-1)/(cnt-1)) : i0;
    g.textAlign = i === 0 ? 'left' : (i === cnt-1 ? 'right' : 'center');
    const x = Math.max(PL, Math.min(xOf(idx), PL+plotW));
    g.fillText(arr[idx].d, x, H-PB+4);
  }

  /* 最新价标签 (仅当末根在可视窗口内) */
  if(n-1 >= i0 && n-1 < i1){
    const lk = arr[n-1], ly = yOf(lk.c);
    g.fillStyle = lk.c >= lk.o ? '#ef4444' : '#16a34a';
    g.fillRect(PL+plotW+2, ly-8, PR-4, 16);
    g.fillStyle = '#fff'; g.textAlign = 'left'; g.textBaseline = 'middle';
    g.fillText(fp(lk.c), PL+plotW+6, ly);
  }

  /* 十字光标 + 信息框 */
  if(HOV >= i0 && HOV < i1){
    const k = arr[HOV], x = xOf(HOV);
    g.save();
    g.strokeStyle = '#94a3b8'; g.setLineDash([3,3]);
    g.beginPath(); g.moveTo(x, PT); g.lineTo(x, H-PB); g.stroke();
    g.restore();
    const pc = HOV > 0 ? arr[HOV-1].c : k.o;
    const pct = pc ? (k.c/pc - 1)*100 : 0;
    const lines = [k.d,
      '开 ' + fp(k.o) + '   收 ' + fp(k.c),
      '高 ' + fp(k.h) + '   低 ' + fp(k.l),
      '涨跌 ' + (pct>0?'+':'') + pct.toFixed(2) + '%   量 ' + (k.v/10000).toFixed(2) + '万手'];
    const boxW = 148, boxH = 4*15 + 8;
    let bx = x + 12;
    if(bx + boxW > W - 4) bx = x - 12 - boxW;
    let by = PT + 6;
    g.fillStyle = 'rgba(15,23,42,.88)';
    g.beginPath();
    if(g.roundRect){ g.roundRect(bx, by, boxW, boxH, 6); } else { g.rect(bx, by, boxW, boxH); }
    g.fill();
    g.fillStyle = '#fff'; g.textAlign = 'left'; g.textBaseline = 'top';
    lines.forEach(function(s, i){
      g.fillStyle = i === 0 ? '#cbd5e1' : (i === 3 ? (pct>=0?'#f87171':'#4ade80') : '#e2e8f0');
      g.fillText(s, bx + 8, by + 5 + i*15);
    });
  }
}

/* ---------- 交互 ---------- */
document.getElementById('tbl').addEventListener('click', function(e){
  const tr = e.target && e.target.closest ? e.target.closest('tr[data-q]') : null;
  if(!tr) return;
  select(tr.getAttribute('data-q'), tr.getAttribute('data-c'));
});

Array.prototype.forEach.call(document.querySelectorAll('.tabs button'), function(b){
  b.addEventListener('click', function(){
    const v = Number(b.getAttribute('data-klt'));
    if(v === KLT) return;
    KLT = v;
    Array.prototype.forEach.call(document.querySelectorAll('.tabs button'), function(x){
      if(x === b){ x.classList.add('on'); } else { x.classList.remove('on'); }
    });
    HOV = -1; VIEW = null;
    if(SEL){ CUR = null; loadKline(); } else { draw(); }
  });
});

const cvEl = document.getElementById('cv');
cvEl.addEventListener('mousemove', function(e){
  if(!CUR || !CUR.arr || CUR.arr.length < 2) return;
  const rect = this.getBoundingClientRect();
  const W = this.clientWidth, PL = 6, PR = 52, n = CUR.arr.length;
  const vr = visRange(n), i0 = vr[0];
  const step = (W - PL - PR) / (vr[1] - i0);
  let idx = i0 + Math.floor((e.clientX - rect.left - PL) / step);
  if(idx < 0) idx = 0;
  if(idx > n-1) idx = n-1;
  if(idx !== HOV){ HOV = idx; draw(); }
});
cvEl.addEventListener('mouseleave', function(){ if(HOV !== -1){ HOV = -1; draw(); } });
/* 滚轮横向缩放: 以光标所在K线为锚点放大/缩小可视区间 (阻止页面随之滚动) */
cvEl.addEventListener('wheel', function(e){
  if(!CUR || !CUR.arr || CUR.arr.length < 2) return;
  e.preventDefault();
  const n = CUR.arr.length;
  const rect = this.getBoundingClientRect();
  const W = this.clientWidth, PL = 6, PR = 52;
  const vr = visRange(n), r0 = vr[0], cnt = vr[1] - r0;
  const dy = e.deltaMode === 1 ? e.deltaY * 16 : (e.deltaMode === 2 ? e.deltaY * 400 : e.deltaY);
  const factor = Math.exp(dy * 0.005);   // 上滚(deltaY<0)放大看细节, 下滚缩小看全局
  // 光标对应的连续K线索引(锚点)及其在窗口中的相对位置, 缩放后保持不变
  const anchor = r0 + (e.clientX - rect.left - PL) / ((W - PL - PR) / cnt);
  const frac = (anchor - r0) / cnt;
  let nc = Math.round(cnt * factor);
  nc = Math.max(ZOOM_MIN, Math.min(n, nc));
  if(nc >= n){ VIEW = null; }
  else {
    let ni0 = Math.round(anchor - frac * nc);
    if(ni0 < 0) ni0 = 0;
    if(ni0 + nc > n) ni0 = n - nc;
    VIEW = {i0: ni0, i1: ni0 + nc};
    if(HOV >= 0){ HOV = Math.max(ni0, Math.min(ni0 + nc - 1, HOV)); }
  }
  draw();
}, {passive:false});
window.addEventListener('resize', function(){ draw(); });

build(); pull(); setInterval(pull, 1000);
/* 默认选中第一个标的, 避免K线面板长期显示空白占位; 无标的时整块收起 */
if(ROWS.length){ select(ROWS[0].q, ROWS[0].c); }
else { var _ch = document.querySelector('.chart'); if(_ch){ _ch.style.display = 'none'; } }
draw();
</script></body></html>
"""


_LIVE_HOLDINGS_HTML = r"""
<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>
  * { box-sizing: border-box; }
  body { margin:0; font-family:'Inter',-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif; color:#1a1f2e; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; background:#fff;
          border-radius:12px; overflow:hidden; box-shadow:0 1px 2px rgba(17,24,39,.04); }
  th { background:#f1f5f9; color:#475569; font-weight:600; font-size:11px;
       padding:8px 10px; border-bottom:1px solid #e8ecf1; text-align:right; }
  th:nth-child(-n+2), td:nth-child(-n+2) { text-align:left; }
  td { padding:7px 10px; border-bottom:1px solid #f1f5f9; text-align:right;
       font-variant-numeric:tabular-nums; font-size:12.5px; }
  tr:nth-child(even) { background:#f8fafc; }
  tr:hover { background:#f1f5f9; }
  .pos { color:#dc2626; font-weight:600; } .neg { color:#16a34a; font-weight:600; } .flat { color:#64748b; }
  .meta { font-size:11px; color:#94a3b8; margin-top:8px; font-variant-numeric:tabular-nums; }
  /* 响应式 */
  @media (max-width: 768px) {
    table { display:block; overflow-x:auto; -webkit-overflow-scrolling:touch;
            border-radius:10px; font-size:11px; }
    th, td { padding:5px 6px; font-size:10.5px; white-space:nowrap; }
  }
</style></head><body>
<table id="tbl"></table>
<div class="meta" id="meta"></div>
<script>
const ROWS = __ROWS__;
const RT = {};
function money(v){ return (v==null||!isFinite(v)) ? '-' : v.toFixed(2); }
/* ETF 价格惯例 3 位小数 (如 1.928), 股票 2 位 */
function isEtf(c){ var s=String(c||'').toLowerCase(); if(s.indexOf('sh')===0||s.indexOf('sz')===0||s.indexOf('bj')===0) s=s.slice(2); return /^(15|16|50|51|52|56|58)/.test(s); }
function px2(v, c){ return (v==null||!isFinite(v)) ? '-' : (isEtf(c) ? v.toFixed(3) : v.toFixed(2)); }
function cls(v){ return v>0?'pos':(v<0?'neg':'flat'); }
function build(){
  const hdr='<thead><tr><th>代码</th><th>选股日</th><th>买入价</th><th>现价</th><th>涨跌%</th></tr></thead>';
  let rt=0;
  const body = ROWS.map(function(r){
    const q = RT[r.q];
    if(q !== undefined) rt++;
    const px = q !== undefined ? q : r.buy;
    const chg = r.buy ? (px/r.buy-1)*100 : 0;
    return '<tr><td>'+r.c+'</td><td>'+r.date+'</td><td>'+px2(r.buy, r.c)+'</td>'+
      '<td class="'+cls(chg)+'" style="font-weight:600">'+px2(px, r.c)+'</td>'+
      '<td class="'+cls(chg)+'">'+(chg>0?'+':'')+chg.toFixed(2)+'%</td></tr>';
  }).join('');
  document.getElementById('tbl').innerHTML = hdr+'<tbody>'+body+'</tbody>';
  const t = new Date().toLocaleTimeString('zh-CN',{hour12:false});
  document.getElementById('meta').textContent = rt
    ? '🔵 '+rt+' 只实时报价 · '+t+' 更新 · 每 2 秒自动刷新（与东方财富同一数据源）'
    : '⚪ 非交易时段或行情未连接 · 显示选股日收盘价';
}
/* 东财 push2 接口用 JSONP 方式请求: 绕过浏览器 CORS 限制(fetch 会报 net::ERR_FAILED) */
function emLoad(url){
  return new Promise(function(res){
    var n='__emcb'+((emLoad._i=(emLoad._i||0)+1));
    var s=document.createElement('script');
    window[n]=function(d){res(d);try{delete window[n];}catch(e){}s.remove();};
    s.onerror=function(){res(null);try{delete window[n];}catch(e){}s.remove();};
    s.src=url+(url.indexOf('?')>=0?'&':'?')+'cb='+n;
    document.head.appendChild(s);
    setTimeout(function(){if(window[n]){res(null);try{delete window[n];}catch(e){}s.remove();}},6000);
  });
}
function pull(){
  var ids = ROWS.map(function(r){return r.q;});
  if(!ids.length) return;
  // 分片请求: 每片最多 50 个 secid, 避免 URL 过长
  var chunks = [];
  for(var i=0;i<ids.length;i+=50) chunks.push(ids.slice(i,i+50));
  Promise.all(chunks.map(function(g){
    return emLoad('https://push2.eastmoney.com/api/qt/ulist.np/get?secids='+g.join(',')+
      '&fields=f1,f2,f3,f12,f13,f14&_='+Date.now())
      .then(function(j){ return (j && j.data && j.data.diff) || []; })
      .catch(function(){ return []; });
  })).then(function(groups){
    groups.forEach(function(rows){
      rows.forEach(function(q){
        if(q.f2 === '-' || q.f2 === undefined) return;
        var dec = Number(q.f1) || 2;
        RT[q.f13 + '.' + q.f12] = Number(q.f2) / Math.pow(10, dec);
      });
    });
    try { build(); } catch(e) {}
  });
}
build(); pull(); setInterval(pull, 2000);
</script></body></html>
"""




ROBUST_SCAN_PARAMS = {
    "小市值轮动·戴维斯双击": [
        ("cap_max", "市值上限(亿)", 10, 100, 1, int, "sd_cap_max"),
        ("ret_20_min", "20日涨幅下限(%)", 2, 15, 0.5, float, "sd_ret20"),
        ("turn_min", "换手率下限(%)", 1, 10, 0.5, float, "sd_turn_min"),
        ("turn_max", "换手率上限(%)", 5, 40, 0.5, float, "sd_turn_max"),
    ],
    "动量+均线+小市值": [
        ("ret_20_min", "20日涨幅下限(%)", 1, 20, 0.5, float, "ret_20_min"),
        ("cap_max", "市值上限(亿)", 50, 500, 10, int, "cap_max"),
    ],
    "市值策略": [
        ("cap_max", "市值上限(亿)", 100, 500, 10, int, "mc_cap_max"),
        ("weight_fraction", "资金比例", 0.50, 1.00, 0.05, float, "mc_weight_frac"),
        ("rank_buffer", "排名缓冲", 0, 10, 1, int, "mc_rank_buffer"),
    ],
    "ETF策略": [
        ("etf_min_amount", "成交额下限(亿)", 0.01, 3.0, 0.01, float, "etf_min_amount"),
        ("weight_fraction", "资金比例", 0.50, 1.00, 0.05, float, "etf_weight_frac"),
        ("rank_buffer", "排名缓冲", 0, 10, 1, int, "etf_rank_buffer"),
    ],
}


def _class_strategy_from_state(strategy_key, ss, overrides: dict | None = None):
    """按当前界面参数 + 扫描覆盖值重建市值/ETF 策略"""
    o = dict(overrides or {})
    if strategy_key == "ETF策略":
        return MarketCapStrategy(
            top_n=int(o.pop("top_n", 0)) or int(ss.get("etf_top_n", 2)),
            pool_type="etf",
            universe=None,
            etf_mom_days=int(ss.get("etf_mom_days", 60)),
            etf_min_amount=o.get("etf_min_amount", ss.get("etf_min_amount", 0.01)),
            etf_min_history=int(ss.get("etf_min_history", 120)),
            weight_fraction=o.get("weight_fraction", ss.get("etf_weight_frac", 0.95)),
            cap_change_threshold=ss.get("etf_cap_chg_th", 0.04),
            rebalance_threshold=ss.get("etf_rebal_th", 0.05),
            ma30_lookback=ss.get("etf_ma30_lookback", 10),
            ma30_exit=ss.get("etf_ma30_exit", True),
            ma30_entry_weeks=ss.get("etf_entry_weeks", 2),
            ma30_exit_confirm_weeks=int(ss.get("etf_ma30_exit_confirm", 3)),
            ma30_exit_below=bool(ss.get("etf_ma30_exit_below", True)),
            etf_standin=bool(ss.get("etf_standin", False)),
            rebalance_mode=ss.get("etf_rebal_mode", "topk_drop"),
            rank_buffer=o.get("rank_buffer", ss.get("etf_rank_buffer", 5)),
            rank_swap=bool(ss.get("etf_rank_swap", False)),
            check_freq=ss.get("etf_check_freq", "weekly"),
            rank_check_freq=ss.get("etf_rank_check_freq", "yearly"),
            etf_premium_cap=float(ss.get("etf_premium_cap", 0.0) or 0.0),
            etf_flow_min=(float(ss.get("etf_flow_min", -3.0))
                          if ss.get("etf_flow_on") else None),
            etf_mkt_flow_guard=bool(ss.get("etf_mkt_flow_guard", False)),
            etf_mkt_flow_days=int(ss.get("etf_mkt_flow_days", 5)),
            etf_abs_mom_days=int(ss.get("etf_abs_mom_days", 60)),
            etf_abs_mom_min=float(ss.get("etf_abs_mom_min", 0.0)),
            etf_max_dd_threshold=float(ss.get("etf_max_dd_th", 30)) / 100.0,
            etf_require_ma60_up=bool(ss.get("etf_ma60_up", True)),
            etf_ret20_min=float(ss.get("etf_ret20_min", 0)),
            etf_ret60_min=float(ss.get("etf_ret60_min", 0)),
            etf_overseas_only=bool(ss.get("etf_overseas_only", True)),
        )
    top = int(o.pop("top_n", 0)) or int(ss.get("top_n", 3))
    return MarketCapStrategy(
        top_n=top, universe=None,
        cap_min=ss["mc_cap_min"], cap_max=o.get("cap_max", ss["mc_cap_max"]),
        weight_fraction=o.get("weight_fraction", ss["mc_weight_frac"]),
        cap_change_threshold=ss["mc_cap_chg_th"],
        rebalance_threshold=ss["mc_rebal_th"],
        min_listed_years=ss["mc_listed_yrs"],
        exclude_st=ss["mc_ex_st"], exclude_ocf_diverge=ss["mc_ex_ocf"],
        exclude_nonop_profit=ss["mc_ex_nonop"],
        exclude_no_dividend=ss["mc_ex_nodiv"],
        dividend_years=ss["mc_div_years"],
        ma30_lookback=ss.get("mc_ma30_lookback", 5),
        ma30_exit=ss.get("mc_ma30_exit", True),
        ma30_entry_weeks=ss.get("mc_entry_weeks", 2),
        rebalance_mode=ss.get("mc_rebal_mode", "topk_drop"),
        rank_buffer=o.get("rank_buffer", ss.get("mc_rank_buffer", 2)),
        rank_swap=bool(ss.get("mc_rank_swap", False)),
        ml_rank=bool(ss.get("mc_ml_rank", False)),
        ml_min_amount=float(ss.get("mc_ml_min_amount", 0.5) or 0),
    )


def _make_segment_runner(strategy_choice, feat_data, sp, ss, initial, hold, top,
                         lu_pct, use_class):
    cost, rules = get_cost_params(), get_limit_rules()

    def run_one(params, start, end):
        if use_class:
            strat = _class_strategy_from_state(strategy_choice, ss, params)
            return run_backtest(
                feat_data, strat, strategy_params={},
                initial_capital=initial, top_n=strat.n_slots, hold_days=hold,
                limit_up_pct=lu_pct, start_date=start, end_date=end,
                cost_params=cost, use_strategy_class=True, limit_rules=rules)
        p = dict(sp)
        p.update(params)
        return run_backtest_auto(
            feat_data, STRATEGIES[strategy_choice], strategy_params=p,
            initial_capital=initial, hold_days=hold, top_n=top,
            limit_up_pct=lu_pct, start_date=start, end_date=end,
            cost_params=cost, limit_rules=rules)

    return run_one


def _scan_values(center, lo, hi, step, cast, n: int = 5):
    """以当前值为中心生成 n 档 (约 ±30%), 并按上下界裁剪、去重"""
    span = max(abs(float(center)) * 0.30, float(step) * 2)
    raw = [center + span * x for x in np.linspace(-1.0, 1.0, int(n))]
    vals, seen = [], set()
    for v in raw:
        v = min(max(float(v), float(lo)), float(hi))
        v = round(round(v / step) * step, 4)
        v = cast(v)
        if v not in seen:
            seen.add(v)
            vals.append(v)
    return sorted(vals)


def _render_robust_panel(strategy_choice, feat_data, sp, ss, initial, hold, top,
                         lu_pct, use_class, start_date, end_date):
    cfg = ROBUST_SCAN_PARAMS.get(strategy_choice) or []
    if not cfg:
        return
    st.markdown("**参数稳健性检验**")
    st.caption("把回测区间等分为 K 段互不重叠的验证段，用 0.6×中位数 + 0.4×最差段选参；"
               "滚动样本外则在训练窗选参、在紧随其后的测试窗验证。两者都比单段区间冠军更抗过拟合。")

    c1, c2, c3, c4, c5 = st.columns([1.6, 1, 1, 1, 0.9])
    labels = [f"{c[1]}（当前 {ss.get(c[6], '-')}）" for c in cfg]
    if st.session_state.get("rb_param") not in labels:
        st.session_state["rb_param"] = labels[0]
    sel = c1.selectbox("扫描参数", labels, key="rb_param")
    idx = labels.index(sel)
    key, label, lo, hi, step, cast, sskey = cfg[idx]
    n_vals = c5.selectbox("扫描档位", [3, 5, 7], index=1, key="rb_grid_n",
                          help="档位越多结果越细，但回测次数线性增加")
    k = c2.number_input("验证段数 K", min_value=2, max_value=6, value=3, step=1,
                        format="%d", key="rb_k",
                        help="K 越大越严格，但每段交易日变少；区间过短会自动降 K")
    min_trades = c3.number_input("最小交易数", 5, 300, 30, 5, key="rb_min_trades",
                                 help="全部验证段累计交易数不足则直接判为不合格")
    # 主目标: 值保持英文键 (引擎按白名单匹配), 界面按语言显示中文/英文名
    _obj_labels = {
        "calmar": ("卡玛比率", "Calmar"),
        "sharpe": ("夏普比率", "Sharpe"),
        "sortino": ("索提诺比率", "Sortino"),
        "total_return": ("总收益率", "Total Return"),
        "max_drawdown": ("最大回撤", "Max Drawdown"),
    }
    objective = c4.selectbox(
        "主目标", list(_obj_labels), key="rb_objective",
        format_func=lambda v: _obj_labels[v][1] if lang() == "en" else _obj_labels[v][0])

    values = _scan_values(ss.get(sskey, lo), lo, hi, step, cast, n=n_vals)
    combos = [{key: v} for v in values]
    sig = (f"{strategy_choice}|{key}|{values}|{k}|{min_trades}|{objective}"
           f"|{start_date}|{end_date}|{initial}|{hold}|{top}|{use_class}")
    runner = _make_segment_runner(strategy_choice, feat_data, sp, ss, initial,
                                  hold, top, lu_pct, use_class)

    tab_k, tab_wf = st.tabs(["K 段稳健评估", "滚动样本外"])
    with tab_k:
        try:
            windows = rb.split_windows(start_date, end_date, k)
        except ValueError as e:
            st.error(str(e))
            return
        runs = len(combos) * len(windows)
        st.caption(f"扫描取值 {values} · {len(combos)} 组 × {len(windows)} 段 = {runs} 次分段回测")
        if st.button("▶ 运行 K 段稳健评估", key="rb_run_k", width="stretch"):
            prog = st.progress(0.0)
            ph = st.empty()

            def _cb(done, total, msg):
                prog.progress(min(done / max(total, 1), 1.0))
                ph.caption(msg)

            with st.spinner("稳健评估中..."):
                out = rb.run_robust_sweep(runner, combos, windows,
                                          objective=objective,
                                          min_trades=int(min_trades),
                                          on_progress=_cb)
            prog.empty()
            ph.empty()
            st.session_state["_rb_k"] = {"sig": sig, "out": out}

        cached = st.session_state.get("_rb_k")
        if cached and cached["sig"] == sig:
            out = cached["out"]
            champ = next((r for r in out["rows"] if not r["disqualified"]), None)
            if champ is None:
                st.warning("所有参数组合均不合格（交易数不足或有效段不足）")
            else:
                conv = rb.champion_convergence(out["rows"], len(out["windows"]))
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("稳健分", f"{champ['score']:.3f}")
                m2.metric("中位数 / 最差段", f"{champ['median']:.2f} / {champ['worst']:.2f}")
                m3.metric("累计交易数", f"{champ['trades']}")
                m4.metric("各段冠军一致性",
                          {"unanimous": "完全一致", "majority": "多数一致",
                           "scattered": "分散"}.get(conv["label"], "-"))
                show = []
                for r in out["rows"][:10]:
                    row = {"参数": ", ".join(f"{k}={v}" for k, v in r["params"].items()),
                           "稳健分": None if r["score"] is None else round(r["score"], 3),
                           "中位数": None if r["median"] is None else round(r["median"], 3),
                           "最差段": None if r["worst"] is None else round(r["worst"], 3),
                           "交易数": r["trades"], "结论": r["reason"] or "合格"}
                    for i, seg in enumerate(r["segments"]):
                        row[f"段{i + 1}"] = (None if seg["value"] is None
                                             else round(seg["value"], 3))
                    show.append(row)
                st.dataframe(pd.DataFrame(show), width="stretch", hide_index=True)
                st.caption(f"验证段: {', '.join(w['start'] + '~' + w['end'] for w in out['windows'])}")

    with tab_wf:
        f1, f2, f3 = st.columns(3)
        train_days = f1.selectbox("训练窗(天)", [365, 730, 1095], index=1, key="wf_train")
        test_days = f2.selectbox("测试窗(天)", [60, 90, 180], index=1, key="wf_test")
        folds = rb.generate_folds(start_date, end_date, train_days=train_days,
                                  test_days=test_days)
        runs = len(folds) * (len(combos) + 1)
        st.caption(f"{len(folds)} 折 × ({len(combos)} 组训练选参 + 1 次测试) = {runs} 次回测"
                   + ("，预计耗时较长，建议缩小日期范围或扫描档位" if runs > 60 else ""))
        if folds:
            st.dataframe(pd.DataFrame([{
                "折": i + 1,
                "训练窗": f"{f['train'][0].date()} ~ {f['train'][1].date()}",
                "测试窗": f"{f['test'][0].date()} ~ {f['test'][1].date()}",
            } for i, f in enumerate(folds)]), width="stretch", hide_index=True)
        if st.button("▶ 运行滚动样本外", key="rb_run_wf", width="stretch",
                     disabled=not folds):
            prog = st.progress(0.0)
            ph = st.empty()

            def _cb(done, total, msg):
                prog.progress(min(done / max(total, 1), 1.0))
                ph.caption(msg)

            with st.spinner("滚动样本外验证中..."):
                out = rb.run_walkforward(runner, combos, folds,
                                         objective=objective,
                                         min_trades=int(min_trades),
                                         on_progress=_cb)
            prog.empty()
            ph.empty()
            st.session_state["_rb_wf"] = {"sig": sig + f"|wf{train_days}|{test_days}", "out": out}

        cached_wf = st.session_state.get("_rb_wf")
        wf_sig = sig + f"|wf{train_days}|{test_days}"
        if cached_wf and cached_wf["sig"] == wf_sig:
            out = cached_wf["out"]
            n1, n2, n3, n4 = st.columns(4)
            n1.metric("样本外复利收益",
                      "-" if out["compounded_return"] is None
                      else f"{out['compounded_return']:+.2f}%")
            n2.metric("胜折占比",
                      "-" if out["consistency"] is None else f"{out['consistency'] * 100:.0f}%")
            n3.metric("IS→OOS 退化",
                      "-" if out["degradation_pct"] is None
                      else f"{out['degradation_pct']:.1f}%")
            n4.metric("有效折数", f"{out['valid_folds']}/{out['total_folds']}")
            rows = []
            for r in out["folds"]:
                rows.append({
                    "折": r["fold"],
                    "训练窗": " ~ ".join(r["train"]),
                    "测试窗": " ~ ".join(r["test"]),
                    "选中参数": (" - " if not r["params"]
                                else ", ".join(f"{k}={v}" for k, v in r["params"].items())),
                    "训练目标": None if r["is_value"] is None else round(r["is_value"], 3),
                    "样本外目标": None if r["oos_value"] is None else round(r["oos_value"], 3),
                    "样本外收益%": None if r["oos_return"] is None else round(r["oos_return"], 2),
                    "说明": r["reason"] or ("样本外" if not r["skipped"] else "跳过"),
                })
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
            st.caption("退化率 > 50% 通常说明参数过拟合训练窗；胜折占比低于 50% 说明策略不稳定。")


