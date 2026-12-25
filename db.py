"""SQLite 连接与建表 (data_store 拆分: db 模块) —— 从 data_store.py 迁出, 行为不变

表设计见 SCHEMA_SQL_* 常量; init_db 保持幂等 (CREATE IF NOT EXISTS + ALTER 兼容段)。
"""
import os
import sqlite3
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "stock.db")
CSV_DIR = os.path.join(BASE_DIR, "cache")

os.makedirs(DATA_DIR, exist_ok=True)


def _apply_perf_pragmas(conn) -> None:
    """issue #35: 库已到 1,959 MB / 1,180 万行, 加大页缓存与 mmap 降低切页冷读"""
    try:
        conn.execute("PRAGMA cache_size=-262144")      # 256 MB
        conn.execute("PRAGMA mmap_size=268435456")     # 256 MB
        # INSERT OR REPLACE 的隐式删除默认不触发 DELETE 触发器, 会让统计计数只增不减
        conn.execute("PRAGMA recursive_triggers=ON")
        # issue #40 评论: 回填/批量 UPDATE 与其它写者(ML 循环/update_worker)并发时
        # 直接抛 database is locked; 等待 30s 再报错, 短写事务可自然错峰。
        conn.execute("PRAGMA busy_timeout=30000")
    except sqlite3.Error:
        pass


def get_conn() -> sqlite3.Connection:
    """普通连接。journal_mode=WAL 是库文件的持久设置, 只在 init_db 里设一次,

    每次 connect 都执行会拿写锁探测 (issue #35 P0.4 / #36 契约门禁)。
    """
    conn = sqlite3.connect(DB_PATH)
    _apply_perf_pragmas(conn)
    return conn


def get_ro_conn() -> sqlite3.Connection:
    """只读连接 (issue #35): 不探测写锁 / 不设 journal_mode, 供页面统计类查询

    PRAGMA journal_mode=WAL 需要拿写锁探测, 页面每次 rerun 都执行一次属无谓开销;
    统计查询全部走只读连接, 库文件缺失时退回普通连接 (首次启动建表前的调用方)。
    """
    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    except sqlite3.Error:
        return get_conn()
    _apply_perf_pragmas(conn)
    return conn


# ==================== issue #35: 库统计增量计数 ====================
# 背景: daily_bar 已 1,180 万行, db_stats 的 COUNT(*) 冷读 28.6 s; 页面每次切换
# 标签都 rerun 一次, 叠加 30 s TTL 过期就卡死。改为单行/小表计数 + 触发器同步:
#   data_count  : ('bars', N) 与 daily_bar 行数严格相等 (INSERT/DELETE 触发器维护)
#   data_symbol : 已登记标的集合, 行数 = COUNT(DISTINCT symbol)
# 触发器写在写库事务内, 断电 / 回滚随事务一起恢复, 不需要额外的对账任务。
def get_ro_conn_at(path: str) -> sqlite3.Connection:
    """issue #40: 按路径开只读连接 (uri mode=ro), 供数据页临时查库窗口用

    与 get_ro_conn 同语义但接受白名单路径; 连接层只读 + 调用方只发 SELECT,
    双重保证不可能写库。
    """
    conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=0", uri=True)
    _apply_perf_pragmas(conn)
    return conn


SCHEMA_SQL_STATS = """
    CREATE TABLE IF NOT EXISTS data_count (
        name TEXT PRIMARY KEY,
        n    INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS data_symbol (
        symbol TEXT PRIMARY KEY
    );
    CREATE TRIGGER IF NOT EXISTS trg_daily_bar_ins AFTER INSERT ON daily_bar
    BEGIN
        INSERT INTO data_count(name, n) VALUES ('bars', 1)
            ON CONFLICT(name) DO UPDATE SET n = n + 1;
        INSERT OR IGNORE INTO data_symbol(symbol) VALUES (NEW.symbol);
    END;
    CREATE TRIGGER IF NOT EXISTS trg_daily_bar_del AFTER DELETE ON daily_bar
    BEGIN
        UPDATE data_count SET n = n - 1 WHERE name = 'bars';
    END;
"""


def seed_data_stats(conn=None) -> bool:
    """精确统计一次 daily_bar 行数/标的并落 data_count / data_symbol。

    幂等: 已有 bars 计数时直接返回 False。BEGIN IMMEDIATE 先拿写锁, 保证
    「COUNT 快照」与「触发器接管计数」之间没有并发插入的空档。
    返回是否真的做了一次种子统计。
    """
    own = conn is None
    if own:
        conn = get_conn()
    try:
        if conn.execute("SELECT 1 FROM data_count WHERE name='bars'").fetchone():
            # 计数已在, 只补可能缺失的标的集合 (老库升级 / 手工清理)
            if (not conn.execute("SELECT 1 FROM data_symbol LIMIT 1").fetchone()
                    and conn.execute("SELECT 1 FROM daily_bar LIMIT 1").fetchone()):
                conn.execute("INSERT OR IGNORE INTO data_symbol(symbol) "
                             "SELECT DISTINCT symbol FROM daily_bar")
                conn.commit()
            return False
        conn.commit()                     # 结束可能的隐式事务, 才能显式 BEGIN IMMEDIATE
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute("SELECT 1 FROM data_count WHERE name='bars'").fetchone():
                conn.rollback()
                return False
            n = conn.execute("SELECT COUNT(*) FROM daily_bar").fetchone()[0]
            conn.execute("INSERT OR REPLACE INTO data_count(name, n) VALUES ('bars', ?)", (n,))
            conn.execute("INSERT OR IGNORE INTO data_symbol(symbol) "
                         "SELECT DISTINCT symbol FROM daily_bar")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return True
    except sqlite3.Error:
        return False
    finally:
        if own:
            conn.close()


def rebuild_data_stats(conn=None) -> dict:
    """精确重算并覆盖统计计数 (对账兜底, 供 Worker 启动时调用)。

    触发器只保证本库写入路径的增量正确; 若历史上有别的连接用 INSERT OR REPLACE
    且未开 recursive_triggers, 计数会偏高。这里精确重算一次并覆盖, 返回
    {"bars", "symbols"}。全表 COUNT 约 28 s, 只允许在 Worker 后台线程执行;
    计数读取不加写锁 (避免阻塞实时快照写库), 写回只用一次事务。
    """
    own = conn is None
    if own:
        conn = get_conn()
    try:
        n = conn.execute("SELECT COUNT(*) FROM daily_bar").fetchone()[0]
        syms = [r[0] for r in conn.execute("SELECT DISTINCT symbol FROM daily_bar")]
        conn.execute("INSERT OR REPLACE INTO data_count(name, n) VALUES ('bars', ?)", (n,))
        conn.execute("DELETE FROM data_symbol")
        conn.executemany("INSERT OR IGNORE INTO data_symbol(symbol) VALUES (?)",
                         [(s,) for s in syms])
        conn.commit()
        return {"bars": n, "symbols": len(syms)}
    finally:
        if own:
            conn.close()


# ==================== 建表 SQL (从 init_db 外置, 顺序: 核心表 → ETF 表 → 模拟盘表) ====================
SCHEMA_SQL_CORE = """
    CREATE TABLE IF NOT EXISTS daily_bar (
        symbol            TEXT NOT NULL,
        date              TEXT NOT NULL,
        open REAL, high REAL, low REAL, close REAL,
        volume REAL, amount REAL,
        outstanding_share REAL, turnover REAL,
        PRIMARY KEY (symbol, date)
    );
    CREATE INDEX IF NOT EXISTS idx_bar_date ON daily_bar(date);

    CREATE TABLE IF NOT EXISTS news (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        date TEXT, source TEXT, symbol TEXT,
        title TEXT, content TEXT, sentiment REAL,
        title_hash TEXT,         -- 标题hash, 用于多源去重
        source_time TEXT,        -- 各源自身发布时间, 用于保留最早来源
        link TEXT                -- 原文链接
    );
    CREATE INDEX IF NOT EXISTS idx_news_date ON news(date);

    CREATE TABLE IF NOT EXISTS strategy_run (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_time TEXT, kind TEXT,          -- kind: backtest / pick
        strategy TEXT, params TEXT,        -- JSON
        metrics TEXT                       -- JSON 绩效
    );

    CREATE TABLE IF NOT EXISTS pick_record (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER, symbol TEXT, pick_date TEXT,
        close REAL, ret_20 REAL, cap_yi REAL, turnover_pct REAL,
        FOREIGN KEY(run_id) REFERENCES strategy_run(id)
    );

    CREATE TABLE IF NOT EXISTS download_log (
        symbol TEXT PRIMARY KEY,
        status TEXT, rows INTEGER,
        first_date TEXT, last_date TEXT, updated_at TEXT
    );

    CREATE TABLE IF NOT EXISTS backtest_cache (
        cache_key TEXT PRIMARY KEY,
        strategy TEXT, params TEXT,
        fingerprint TEXT,             -- 数据指纹(股票数+日期范围), 数据更新后自动失效
        payload TEXT,                 -- JSON: metrics + curve + calendar
        created_at TEXT
    );

    -- ===== 今日选股快照 (issue #39): 盘后 16:35 预热落库, 页面直读 =====
    CREATE TABLE IF NOT EXISTS pick_cache (
        strategy    TEXT NOT NULL,
        pick_date   TEXT NOT NULL,    -- 选股所用数据日 YYYY-MM-DD
        params_key  TEXT NOT NULL,    -- 策略参数指纹 (参数变 → 自动换键, 不复用旧结果)
        fingerprint TEXT,             -- 生成时的数据指纹 (仅审计留痕)
        rows        TEXT,             -- JSON: 结果行 (含 pe/eps/roe 等展示字段)
        created_at  TEXT,
        PRIMARY KEY (strategy, pick_date, params_key)
    );

    -- ===== 回测结果 (按策略+参数指纹保存, 参数不变时页面直接回显) =====
    CREATE TABLE IF NOT EXISTS backtest_result (
        strategy  TEXT NOT NULL,
        param_sig TEXT NOT NULL,      -- 参数签名 (含初始资金/区间/成本/策略参数)
        params    TEXT,               -- JSON: 参数明细
        fingerprint TEXT,             -- 运行时的数据指纹
        payload   TEXT,               -- JSON: curve/trades/fills/holdings/performance
        created_at TEXT,
        PRIMARY KEY (strategy, param_sig)
    );

    -- ===== 历史最优回测 (每策略一条, 新结果更差时提示用户, 避免误覆盖) =====
    CREATE TABLE IF NOT EXISTS best_backtest (
        strategy     TEXT PRIMARY KEY,
        metric_name  TEXT,            -- 比较指标, 默认 total_return
        metric_value REAL,
        params       TEXT,            -- JSON: 产生最优结果的参数
        settings     TEXT,            -- JSON: 完整配置快照(全部回测设置项)
        fingerprint  TEXT,
        payload      TEXT,            -- JSON: 最优结果完整数据
        created_at   TEXT
    );

    -- ===== 最优参数恢复确认记录 (审计用: 还原动作 + 逐项核对 + 复现验证) =====
    CREATE TABLE IF NOT EXISTS param_restore_log (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy    TEXT,
        restored_at TEXT,
        metric_name TEXT,
        best_metric REAL,
        new_metric  REAL,
        matched     INTEGER,          -- 1=复现一致
        detail      TEXT,             -- JSON: 逐项参数核对 + 指标对比
        params      TEXT,
        settings    TEXT
    );

    -- ===== 数据覆盖索引: 每个标的已同步到哪个区间 (只补缺口) =====
    CREATE TABLE IF NOT EXISTS data_coverage (
        dataset    TEXT NOT NULL,     -- daily_bar / fundamental / realtime
        symbol     TEXT NOT NULL,
        start_date TEXT,
        end_date   TEXT,
        rows       INTEGER DEFAULT 0,
        updated_at TEXT,
        PRIMARY KEY (dataset, symbol)
    );

    -- ===== 财务数据 (季报) =====
    CREATE TABLE IF NOT EXISTS fundamental (
        symbol       TEXT NOT NULL,
        report_date  TEXT NOT NULL,   -- 报告期 20250930
        ann_date     TEXT,            -- 公告日
        eps          REAL,
        bps          REAL,            -- 每股净资产
        revenue      REAL,            -- 营业收入
        net_profit   REAL,            -- 归母净利润
        revenue_yoy  REAL,            -- 营收同比 %
        profit_yoy   REAL,            -- 净利同比 %
        roe          REAL,            -- 净资产收益率 %
        gross_margin REAL,            -- 销售毛利率 %
        debt_ratio   REAL,            -- 资产负债率 %
        goodwill     REAL,            -- 商誉 (万元, Tushare balancesheet; issue #40 回填)
        goodwill_ratio REAL,          -- 商誉/归母权益 % (口径: total_hldr_eqy_exc_min_int)
        -- issue #40 P0-1: 历史报告期 pe_ttm/pb/total_mv 由 backfill_fundamental_valuation
        -- 按「≤报告期末最后交易日」从研究库 zt_daily_basic 回填 (PIT 可用);
        -- 最新一期可能混有 ensure_fundamentals 的实时快照 (无 PIT 性) → ML 特征禁用。
        pe_ttm       REAL,
        pb           REAL,
        total_mv     REAL,            -- 总市值 (元)
        industry     TEXT,
        updated_at   TEXT,
        PRIMARY KEY (symbol, report_date)
    );
    CREATE INDEX IF NOT EXISTS idx_fund_report ON fundamental(report_date);

    -- ===== 实时行情快照 (模拟交易用) =====
    CREATE TABLE IF NOT EXISTS realtime_quote (
        symbol    TEXT NOT NULL,
        ts        TEXT NOT NULL,      -- YYYY-MM-DD HH:MM:SS
        price     REAL, pct REAL,
        open REAL, high REAL, low REAL, pre_close REAL,
        volume    REAL, amount REAL, turnover REAL,
        PRIMARY KEY (symbol, ts)
    );
    CREATE INDEX IF NOT EXISTS idx_rt_symbol ON realtime_quote(symbol, ts);

    -- ===== 策略驱动的数据任务队列 =====
    CREATE TABLE IF NOT EXISTS data_task (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        dataset   TEXT,               -- daily_bar / fundamental / realtime
        params    TEXT,               -- JSON: symbols/start/end
        status    TEXT,               -- pending / running / done / failed
        progress  TEXT,
        message   TEXT,
        created_at TEXT,
        finished_at TEXT
    );
"""

SCHEMA_SQL_ETF = """
    CREATE TABLE IF NOT EXISTS etf_meta (
        symbol      TEXT PRIMARY KEY,   -- sh510300
        secu_code   TEXT,               -- 510300
        inner_code  TEXT,               -- 基金内码 (fund-daily-quote.fundobject 回填)
        fund_name   TEXT,
        updated_at  TEXT
    );

    CREATE TABLE IF NOT EXISTS etf_quote_ext (
        symbol          TEXT NOT NULL,
        date            TEXT NOT NULL,
        turnover_value  REAL,           -- 成交额(元)
        turnover_volume REAL,           -- 成交量(股)
        turnover_rate   REAL,           -- 换手率(%)
        avg_price       REAL,
        change_pct      REAL,
        range_pct       REAL,
        discount_ratio  REAL,           -- 贴水率(%)
        premium_ratio   REAL,           -- 溢价率(%)
        is_suspend      INTEGER,
        updated_at      TEXT,
        PRIMARY KEY (symbol, date)
    );

    CREATE TABLE IF NOT EXISTS etf_capital (
        symbol          TEXT NOT NULL,
        date            TEXT NOT NULL,
        unit_nv         REAL,           -- 单位净值(元)
        close_price     REAL,
        exchange_shares REAL,           -- 场内份额(份)
        market_scale    REAL,           -- 规模(元)
        net_sub_shares  REAL,           -- 净申购份额(份)
        finance_net_buy REAL,           -- 融资净买入(元)
        finance_balance REAL,           -- 融资余额(元)
        near3_netbuy    REAL,
        near5_netbuy    REAL,
        near20_netbuy   REAL,
        near60_netbuy   REAL,
        updated_at      TEXT,
        PRIMARY KEY (symbol, date)
    );

    CREATE TABLE IF NOT EXISTS etf_margin (
        symbol              TEXT NOT NULL,
        date                TEXT NOT NULL,
        finance_buy         REAL,       -- 融资买入额(元)
        finance_refund      REAL,       -- 融资偿还额(元)
        finance_net_buy     REAL,       -- 融资净买入额(元)
        security_sell_vol   REAL,       -- 融券卖出量
        security_refund_vol REAL,       -- 融券偿还量
        security_net_sell_vol REAL,     -- 融券净卖出量
        finance_balance     REAL,       -- 期末融资余额(元)
        security_balance    REAL,       -- 期末融券余额
        security_volume     REAL,       -- 期末融券余量
        finance_pct         REAL,       -- 融资余额占流通市值(%)
        security_pct        REAL,       -- 融券余额占流通市值(%)
        updated_at          TEXT,
        PRIMARY KEY (symbol, date)
    );

    CREATE TABLE IF NOT EXISTS etf_share_daily (
        symbol     TEXT NOT NULL,
        date       TEXT NOT NULL,
        shares     REAL,           -- 场内份额(份), 上交所官方 (深市暂无)
        nav        REAL,           -- 单位净值(元), 东财
        updated_at TEXT,
        PRIMARY KEY (symbol, date)
    );

    CREATE TABLE IF NOT EXISTS etf_market_flow (
        date       TEXT NOT NULL,
        category   TEXT NOT NULL,       -- all/stock/bond/commodity/monetary/qdii
        buy_value  REAL,
        sell_value REAL,
        net_value  REAL,
        etf_count  INTEGER,
        updated_at TEXT,
        PRIMARY KEY (date, category)
    );

    CREATE INDEX IF NOT EXISTS idx_quote_ext_date  ON etf_quote_ext(date);
    CREATE INDEX IF NOT EXISTS idx_capital_date    ON etf_capital(date);
    CREATE INDEX IF NOT EXISTS idx_share_date      ON etf_share_daily(date);
    CREATE INDEX IF NOT EXISTS idx_margin_date     ON etf_margin(date);

    CREATE TABLE IF NOT EXISTS etf_valuation (
        symbol        TEXT NOT NULL,
        report_date   TEXT NOT NULL,
        total_mv      REAL,             -- 持仓总市值(亿元, 原始口径)
        negotiable_mv REAL,
        pe_ttm        REAL,
        pb            REAL,
        dividend_ratio REAL,
        updated_at    TEXT,
        PRIMARY KEY (symbol, report_date)
    );

    -- ETF 分红记录 (后复权用): 新浪 fund_etf_dividend_sina 的「日期 + 累计分红」
    CREATE TABLE IF NOT EXISTS etf_dividend (
        symbol      TEXT NOT NULL,
        date        TEXT NOT NULL,      -- 除息日 YYYY-MM-DD
        cum_div     REAL,               -- 累计分红(元/份, 自成立以来)
        updated_at  TEXT,
        PRIMARY KEY (symbol, date)
    );
    -- 分红同步进度: 无分红的 ETF 也要留痕, 否则每天重复请求
    CREATE TABLE IF NOT EXISTS etf_dividend_sync (
        symbol      TEXT PRIMARY KEY,
        events      INTEGER,
        updated_at  TEXT
    );

    -- ===== 掘金权威分红/折算事件 (时序, 由 GetDividendsSnapshot 批量拉取) =====
    -- 用途 1: 补齐 etf_dividend 缺失的现金分红 (新浪源只覆盖部分标的)
    -- 用途 2: share_div_ratio 提供份额折算的权威比例, 用于校验 _adjust_fund_splits
    --   的启发式推断 (只做校验告警, 不改回测推断逻辑)
    CREATE TABLE IF NOT EXISTS gm_dividend_event (
        symbol       TEXT NOT NULL,
        date         TEXT NOT NULL,     -- 事件日 YYYY-MM-DD
        cash_div     REAL,              -- 单次每股现金分红 (元/份)
        share_ratio  REAL,              -- 份额折算比例 (0=无折算); 价格跳变 ≈ 1/share_ratio
        updated_at   TEXT,
        PRIMARY KEY (symbol, date)
    );
    CREATE INDEX IF NOT EXISTS idx_gm_div_event_date ON gm_dividend_event(date);

    -- 掘金分红同步新鲜度 (独立于新浪的 etf_dividend_sync, 避免两边互相喂饱)
    CREATE TABLE IF NOT EXISTS gm_dividend_sync (
        symbol      TEXT PRIMARY KEY,
        events      INTEGER,
        updated_at  TEXT
    );

    -- 份额折算校验告警: 启发式推断 vs 掘金权威 share_ratio 的差异清单
    -- kind: missed_by_heuristic(权威有折算但启发式漏检) / extra_by_heuristic(启发式误判)
    --       / ratio_mismatch(双方都检出但比例不符)
    CREATE TABLE IF NOT EXISTS gm_split_alert (
        symbol      TEXT NOT NULL,
        date        TEXT NOT NULL,
        kind        TEXT NOT NULL,
        detail      TEXT,               -- JSON 明细
        updated_at  TEXT,
        PRIMARY KEY (symbol, date, kind)
    );
    CREATE INDEX IF NOT EXISTS idx_gm_split_alert_kind ON gm_split_alert(kind);

    -- ===== 掘金复权因子 (标的级快照, 非时序) =====
    -- 掘金 GetInstruments 返回的 adj_factor 是当前值, 一天一次即可;
    -- 用途: 为 ETF 份额折算提供权威校验 (替代 _adjust_fund_splits 的启发式推断)
    CREATE TABLE IF NOT EXISTS gm_adj_factor (
        symbol      TEXT PRIMARY KEY,   -- 项目符号: sh600519
        adj_factor  REAL,               -- 掘金权威复权因子
        sec_type    INTEGER,            -- 1=股票 2=ETF 3=指数 7=可转债 8=其它
        updated_at  TEXT
    );

    -- ETF 名称 (选品池按名称识别「跨境/港股」)
    CREATE TABLE IF NOT EXISTS etf_name (
        symbol      TEXT PRIMARY KEY,
        name        TEXT,
        updated_at  TEXT
    );

    -- ETF -> 跟踪指数映射 (蛋卷估值口径; 可人工覆盖)
    CREATE TABLE IF NOT EXISTS etf_index_map (
        symbol      TEXT PRIMARY KEY,
        index_code  TEXT NOT NULL,      -- SH000300 / NDX / HKHSI ...
        index_name  TEXT,               -- 沪深300 / 纳指100 / 恒生指数
        source      TEXT,               -- danjuan / manual
        updated_at  TEXT
    );

    -- 跟踪指数 PE/PB 历史 (周频; 供 ETF 估值类排序指标 as-of 查询)
    CREATE TABLE IF NOT EXISTS etf_index_val (
        symbol      TEXT NOT NULL,
        date        TEXT NOT NULL,      -- YYYY-MM-DD (蛋卷周频日期)
        pe          REAL,
        pb          REAL,
        index_code  TEXT,
        updated_at  TEXT,
        PRIMARY KEY (symbol, date)
    );
    CREATE INDEX IF NOT EXISTS idx_index_val_date ON etf_index_val(date);
"""

SCHEMA_SQL_PAPER = """
    CREATE TABLE IF NOT EXISTS paper_account (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        name            TEXT,
        strategy        TEXT NOT NULL,
        params          TEXT,               -- JSON: 建仓时的策略参数快照
        fee             TEXT,               -- JSON: 继承自「参数设置」的费率快照
        initial_capital REAL,
        cash            REAL,
        created_at      TEXT,
        start_date      TEXT,               -- 建仓基准日 YYYY-MM-DD
        status          TEXT DEFAULT 'active',   -- active / paused
        last_tick       TEXT,
        last_daily_date TEXT                -- 选股类策略最后一次按日线推进的日期
    );

    CREATE TABLE IF NOT EXISTS paper_position (
        account_id  INTEGER NOT NULL,
        code        TEXT NOT NULL,
        name        TEXT,
        qty         INTEGER DEFAULT 0,
        cost        REAL,                   -- 持仓均价 (含买入成交价)
        entry_date  TEXT,
        ref_price   REAL,                   -- 上次成交价 (网格/调仓触发基准)
        mb          INTEGER DEFAULT 0,      -- 当前连续买入计数
        ms          INTEGER DEFAULT 0,      -- 当前连续卖出计数
        last_dir    TEXT DEFAULT '',        -- 上次成交方向 buy/sell
        sig_dir     TEXT DEFAULT '',        -- 去抖: 上轮越阈方向 up/down (空=未触发)
        sig_cnt     INTEGER DEFAULT 0,      -- 去抖: 连续同向越阈次数
        PRIMARY KEY (account_id, code)
    );

    CREATE TABLE IF NOT EXISTS paper_trade (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id  INTEGER NOT NULL,
        ts          TEXT,                   -- 成交时间 YYYY-MM-DD HH:MM:SS
        trade_date  TEXT,                   -- 成交日 YYYY-MM-DD
        code        TEXT,
        name        TEXT,
        side        TEXT,                   -- buy / sell
        price       REAL,
        qty         INTEGER,
        amount      REAL,                   -- 成交金额 (不含费用)
        fee         REAL,                   -- 佣金+印花税+过户费+滑点+冲击
        pnl         REAL DEFAULT 0,         -- 卖出已实现盈亏 (扣费后)
        reason      TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_paper_trade ON paper_trade(account_id, id);
"""


def init_db():
    conn = get_conn()
    # WAL 是持久设置: 建库时设一次即可, 之后所有连接自动沿用 (issue #36 契约)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    conn.executescript(SCHEMA_SQL_CORE)
    conn.executescript(SCHEMA_SQL_ETF)
    conn.executescript(SCHEMA_SQL_PAPER)
    # issue #35: 统计计数表 + 触发器 (幂等), 首次建表时精确种子一次
    conn.executescript(SCHEMA_SQL_STATS)
    conn.commit()
    seed_data_stats(conn)
    # daily_bar 兼容升级: 加 asset_type 列 (stock/etf)
    try:
        conn.execute("ALTER TABLE daily_bar ADD COLUMN asset_type TEXT DEFAULT 'stock'")
    except Exception:
        pass  # 列已存在
    # news 兼容升级: 加 title_hash + source_time 列 (多源去重)
    for col, default in [("title_hash", ""), ("source_time", "")]:
        try:
            conn.execute(f"ALTER TABLE news ADD COLUMN {col} TEXT DEFAULT '{default}'")
        except Exception:
            pass
    conn.execute("CREATE INDEX IF NOT EXISTS idx_news_hash ON news(title_hash)")
    # fundamental 兼容升级: 加 bps 列
    try:
        conn.execute("ALTER TABLE fundamental ADD COLUMN bps REAL")
    except Exception:
        pass
    # fundamental 兼容升级: 不良标的识别字段 (每股经营现金流/营业利润/ST标记)
    for col, typ in (("ocf_per_share", "REAL"), ("operating_profit", "REAL"),
                     ("is_st", "INTEGER")):
        try:
            conn.execute(f"ALTER TABLE fundamental ADD COLUMN {col} {typ}")
        except Exception:
            pass
    # fundamental 兼容升级: 财务健康/现金流字段 (issue #16)
    #   ocf_to_revenue = 经营现金流净额/营业收入×100 (季度批接口派生)
    #   ebt/fin_exp    = 利润总额/财务费用 (ROIC 中间量, 存列供个股明细回填时联算)
    #   current_ratio/quick_ratio/fcff/roic = 个股维度报表回填派生
    for col, typ in (("ocf_to_revenue", "REAL"), ("ebt", "REAL"), ("fin_exp", "REAL"),
                     ("current_ratio", "REAL"), ("quick_ratio", "REAL"),
                     ("fcff", "REAL"), ("roic", "REAL")):
        try:
            conn.execute(f"ALTER TABLE fundamental ADD COLUMN {col} {typ}")
        except Exception:
            pass
    # ===== 分红送配记录 (长期不分红识别) =====
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dividend (
            symbol       TEXT NOT NULL,
            report_date  TEXT NOT NULL,   -- 报告期 20241231 (财年口径)
            cash_div_ps  REAL,            -- 每股现金分红 (元)
            ann_date     TEXT,            -- 公告日 (预案/实施最早公告)
            updated_at   TEXT,
            PRIMARY KEY (symbol, report_date)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_div_ann ON dividend(ann_date)")
    # 应用配置 KV 表 (代理 / 新闻源开关 等)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            key   TEXT PRIMARY KEY,
            value TEXT,
            updated_at TEXT
        )
    """)
    # ===== 宏观序列 (AKShare 主源 + 中债官方备份 + whatsid 第三参考) =====
    # 同一序列可来自多个 source 并存, 供页面三源互验; 仅展示用, 不接入策略触发
    conn.execute("""
        CREATE TABLE IF NOT EXISTS macro_series (
            series     TEXT NOT NULL,   -- gdp_yoy / cpi_yoy / m2_yoy / treasury_10y / all_market_pe ...
            date       TEXT NOT NULL,   -- YYYY-MM-DD (月度/季度序列取周期末日)
            value      REAL,
            source     TEXT NOT NULL,   -- akshare / chinabond / whatsid
            updated_at TEXT,
            PRIMARY KEY (series, date, source)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_macro_series ON macro_series(series, date)")
    # ===== 自定义策略 (策略实验室: 函数式/类式, 存源码全文, 供回测与模拟推进加载) =====
    # name 唯一; version 每次保存 +1 (账户引用记录 used_version 供溯源)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS custom_strategy (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL UNIQUE,
            kind       TEXT NOT NULL,          -- 'func' 函数式 / 'class' 类式(BaseStrategy)
            code       TEXT NOT NULL,          -- 源码全文
            params     TEXT,                   -- JSON: 参数默认值 (表单来源)
            data_needs TEXT,                   -- JSON: DATA_NEEDS 声明
            version    INTEGER NOT NULL DEFAULT 1,
            created_at TEXT, updated_at TEXT
        )
    """)
    # 升级: 旧库补 link 列
    try:
        conn.execute("ALTER TABLE news ADD COLUMN link TEXT")
    except Exception:
        pass
    # 升级: best_backtest 补 settings 列 (完整配置快照, 老库自动迁移)
    try:
        _cols = [r[1] for r in conn.execute("PRAGMA table_info(best_backtest)")]
        if "settings" not in _cols:
            conn.execute("ALTER TABLE best_backtest ADD COLUMN settings TEXT")
    except Exception:
        pass
    # paper_account 兼容升级: 记录最近一次推进结果 / 未成交原因 (界面诊断用)
    try:
        conn.execute("ALTER TABLE paper_account ADD COLUMN last_tick_msg TEXT")
    except Exception:
        pass
    # 跨进程推进租约 (网页线程与 update_worker 都会推进, 用时间戳互斥避免重复下单)
    try:
        conn.execute("ALTER TABLE paper_account ADD COLUMN tick_lock REAL")
    except Exception:
        pass
    # paper_position 去抖字段: 网格/调仓触发需连续两轮同向越阈, 抑制瞬时穿刺假信号
    try:
        conn.execute("ALTER TABLE paper_position ADD COLUMN sig_dir TEXT DEFAULT ''")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE paper_position ADD COLUMN sig_cnt INTEGER DEFAULT 0")
    except Exception:
        pass
    conn.commit()
    conn.close()
# ==================== 应用配置 (代理 / 新闻源) ====================

def get_setting(key: str, default=None) -> str | None:
    conn = get_conn()
    row = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row[0] if row else default


def set_setting(key: str, value: str) -> None:
    from datetime import datetime
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES (?,?,?)",
        (key, value, datetime.now().isoformat(timespec="seconds")))
    conn.commit()
    conn.close()


def get_all_settings() -> dict:
    conn = get_conn()
    rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
    conn.close()
    return dict(rows)


# ==================== 宏观序列 (展示用, 不接入策略) ====================

def macro_upsert(series: str, points: list, source: str) -> int:
    """批量写入宏观序列 points=[(YYYY-MM-DD, value), ...], 幂等 REPLACE"""
    if not points:
        return 0
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = [(series, d, float(v), source, now) for d, v in points
            if d and v is not None]
    if not rows:
        return 0
    conn = get_conn()
    conn.executemany(
        "INSERT OR REPLACE INTO macro_series (series, date, value, source, updated_at) "
        "VALUES (?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return len(rows)


def macro_history(series: str, source: str | None = None,
                  limit: int = 5000) -> list[tuple]:
    """序列历史 [(date, value, source), ...] 按日期升序; source=None 取全部源"""
    conn = get_conn()
    if source:
        rows = conn.execute(
            "SELECT date, value, source FROM macro_series WHERE series=? AND source=? "
            "ORDER BY date DESC LIMIT ?", (series, source, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT date, value, source FROM macro_series WHERE series=? "
            "ORDER BY date DESC LIMIT ?", (series, limit)).fetchall()
    conn.close()
    return list(reversed(rows))


def macro_latest() -> dict:
    """各序列各源的最新值 {series: {source: (date, value)}} —— 页面指标卡 + 三源互验"""
    conn = get_conn()
    rows = conn.execute("""
        SELECT m.series, m.source, m.date, m.value
        FROM macro_series m
        JOIN (SELECT series, source, MAX(date) AS d
              FROM macro_series GROUP BY series, source) t
          ON m.series=t.series AND m.source=t.source AND m.date=t.d
    """).fetchall()
    conn.close()
    out: dict = {}
    for s, src, d, v in rows:
        out.setdefault(s, {})[src] = (d, v)
    return out


# ==================== 掘金数据源健康度 (失效告警) ====================

def mark_gm_source(ok: bool) -> None:
    """记录掘金数据源调用结果: 连续失败计数 + 当前连败起始日

    ok=True 清零; ok=False 计数 +1, 起始日缺失时记为今天。
    页面据此提示「掘金源连续 N 日无成功」(TODO_掘金 P1-1)。
    """
    now = datetime.now().isoformat(timespec="seconds")
    if ok:
        set_setting("gm_fail_count", "0")
        set_setting("gm_fail_since", "")
        return
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key='gm_fail_since'").fetchone()
        if not row or not row[0]:
            set_setting("gm_fail_since", now[:10])
        try:
            n = int(get_setting("gm_fail_count", "0") or 0) + 1
        except ValueError:
            n = 1
        set_setting("gm_fail_count", str(n))
    finally:
        conn.close()


def gm_source_health() -> dict:
    """掘金源健康度: {ok, fail_count, fail_days}

    fail_days = 当前连败起始日距今天数; >=3 视为「3 日零成功」需页面提示。
    无失败记录返回 ok=True。
    """
    since = get_setting("gm_fail_since", "") or ""
    if not since:
        return {"ok": True, "fail_count": 0, "fail_days": 0}
    try:
        days = (datetime.now() - datetime.fromisoformat(since)).days
    except ValueError:
        days = 0
    try:
        count = int(get_setting("gm_fail_count", "0") or 0)
    except ValueError:
        count = 0
    return {"ok": days < 3, "fail_count": count, "fail_days": max(days, 0)}
