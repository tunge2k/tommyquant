# -*- coding: utf-8 -*-
"""集中管理的魔法数字常量 (第二批技术债重构)

每条注明「用途 + 原出处」，改阈值只改这里，不散落在各模块。
"""

# ===== factors.py =====
# 份额折算识别阈值: 单日涨跌幅超过 +25% 视为份额折算 (1拆N)，低于 -20% 视为 N合1
FUND_SPLIT_UP_RATIO = 1.25        # factors.py L26: ratio > 1.25
FUND_SPLIT_DOWN_RATIO = 0.80      # factors.py L26: ratio < 0.80
# 市值单位换算: 股价(元) × 股本(股) = 总市值(元)，除以 1e8 得「亿元」
CAP_YI_DIVISOR = 1e8              # factors.py L115
# 量能放大倍数: 当日成交量 > 5日均量 × 1.5 视为放量
VOL_EXPAND_RATIO = 1.5            # factors.py L128
# 涨停阈值 fallback: 无板块信息时按主板 10% 涨停，留 0.5 个百分点容差
LIMIT_UP_THRESHOLD_FALLBACK = 9.5  # factors.py L125

# ===== events.py =====
# 冲击成本指数: 订单/当日成交额超阈值时 cost = amount × ratio^1.5
IMPACT_COST_EXPONENT = 1.5        # events.py L170

# ===== universe.py =====
# 年均日历天数 (含闰年): 日历天数 → 上市年限换算
DAYS_PER_YEAR = 365.25            # universe.py L141/L227
# 年均交易日数: K线根数 → 上市年限换算
TRADING_DAYS_PER_YEAR = 250       # universe.py L144
# 日历天 → 交易日折算系数 (250/365)
CALENDAR_TO_TRADING_DAYS = 250.0 / 365.0   # universe.py L337
# 周K重采样频率: 以周五为界的自然周
WEEKLY_RESAMPLE_FREQ = "W-FRI"    # universe.py L173
# 成交额单位换算: 元 → 亿元
AMOUNT_YI_DIVISOR = 1e8           # universe.py L308/L404

# ===== market_cap_strategy.py =====
# 市值策略默认市值区间 (亿元)
MARKET_CAP_MIN_DEFAULT = 15.0     # market_cap_strategy.py L72/L886
MARKET_CAP_MAX_DEFAULT = 200.0    # market_cap_strategy.py L73/L887
# 低买高卖价格触发阈值: 价格较上次成交价涨/跌 ≥ 4% 触发再平衡
CAP_CHANGE_THRESHOLD = 0.04       # market_cap_strategy.py L73
# 权重偏离触发阈值: 权重偏离 ≥ 5% 卖高买低
REBALANCE_THRESHOLD = 0.05        # market_cap_strategy.py L74

# ===== gm_source.py =====
# 掘金量化 gRPC 默认接入主机 (不可用时按序切换)
GM_DEFAULT_HOSTS = ["47.106.123.34:7521", "112.74.194.96:7071"]   # gm_source.py L28

# ===== htbr_source.py =====
# 华泰柏瑞本地配额硬闸: 网关每日 500 次，留 50 次余量给人工查询
HTBR_SAFE_LIMIT = 450             # htbr_source.py L29
