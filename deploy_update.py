"""
更新部署到 iStoreOS NAS (增量: 只传改动文件 + rebuild + 验证)
用法: py -3.13 deploy_update.py
"""
import sys, os, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "deploy_libs"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "deploy_libs", "scp-0.16.2"))
import paramiko
from scp import SCPClient

try:                                   # 本机私密配置 (不入库)
    import nas_conf
    NAS = dict(host=nas_conf.NAS_HOST, port=nas_conf.NAS_PORT,
               user=nas_conf.NAS_USER, password=nas_conf.NAS_PASSWORD)
except ImportError:                    # 或者走环境变量
    NAS = dict(host=os.environ["NAS_HOST"],
               port=int(os.environ.get("NAS_PORT", 22)),
               user=os.environ.get("NAS_USER", "root"),
               password=os.environ["NAS_PASSWORD"])
REMOTE_DIR = "/volume1/docker/limit-up-hunter"
LOCAL_DIR = os.path.dirname(os.path.abspath(__file__))

FILES = ["streamlit_app.py", "backtest_engine.py", "etf_rebalance.py",
         "etf_grid.py", "etf_adjust.py", "paper_trading.py", "fast_backtest.py",
         "price_limits.py", "robust_backtest.py",
         "data_store.py", "data_manager.py", "danjuan_source.py",
         # data_store 四拆产物 (2026-12-11): 必须随 data_store.py 同批上传,
         # 缺任一即容器内 import data_store 失败 (ModuleNotFoundError)
         "db.py", "etf_store.py", "downloaders.py", "feat_cache.py",
         "perf_report.py", "news_fetcher.py", "update_worker.py", "doh_patch.py",
         "htbr_source.py", "exchange_source.py", "ths_source.py", "ths_finance.py",
         "macro_source.py", "rt_feed.py",
         "custom_strategy.py",
         "ml_limit_up.py",
         "prod_export.py",
         "ml_monitor.py",
        "ml_achievement.py",
         "research/zt_ml_tb/__init__.py",
         "research/zt_ml_tb/__main__.py",
         "research/zt_ml_tb/config.py",
         "research/zt_ml_tb/features.py",
         "research/zt_ml_tb/build.py",
         "research/zt_ml_tb/train.py",
         "research/zt_ml_tb/sim.py",
  "research/zt_ml_tb/optuna_tune.py",
         "research/_i7_diag.py",
         "research/_i7_cash.py",
         "research/_i9_sim.py",
         "research/_ladder_cmp.py",
         "research/_i8_run.py",
         "research/i34_repair_turnover.py",
         "research/i34_consistency.py",
         "research/i34_probe_nan.py",
         "research/_i40_audit.py",
         "research/_i40_backfill.py",
         "zt_ml_auto.py",
         "zt_backfill.py",
         "models/ml_first_board.txt", "models/ml_first_board_meta.json",
         "models/ml_env_daily.csv",
         "world_map_countries.py",
         "gm_source.py",
         "backfill_stock_history.py",
         "gm_proto/__init__.py", "gm_proto/descriptors.py",
         "entrypoint.sh",
         "Dockerfile", "docker-compose.yml", "requirements.txt",
         "vectorbt_etf_backtest.py", "docs/vectorbt_etf_strategy.md",
         "docs/02-architecture.md", "docs/04-strategy-spec.md",
         "docs/05-strategy-api.md", "docs/05-operations.md",
         "docs/ths-api-integration.md",
         "docs/README.md"]

# 拆分出的前端包: ui/ (共享层) 与 views/ (页面实现) —— 自动收录, 防漏
# 注意: 页面目录不能叫 pages/, 否则被 Streamlit 当原生 multipage 目录自动发现 → 白屏
import glob as _glob
FILES += sorted(_glob.glob("ui/*.py")) + sorted(_glob.glob("views/*.py"))
# 常驻契约套件 (issue #36): 需随镜像发布, 才能在 /app 内跑 discover
FILES += sorted(_glob.glob("tests/contracts/*.py"))

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS["host"], port=NAS["port"], username=NAS["user"],
            password=NAS["password"], timeout=15)


def run(cmd, timeout=15):
    try:
        _, out, err = ssh.exec_command(cmd, timeout=timeout)
        return (out.read().decode(errors="replace") + err.read().decode(errors="replace")).strip()
    except Exception:
        return "(timeout)"


# 仅验证模式: py deploy_update.py --check
if "--check" in sys.argv:
    print("=== 验证模式 (不部署) ===")
    print("  容器:", run("docker ps --filter name=tommyquant --format 'table {{.Names}}\\t{{.Status}}\\t{{.Ports}}'", timeout=10))
    print("  健康:", run("curl -sf http://localhost:8501/_stcore/health 2>&1", timeout=10))
    print("  Worker日志:", run("docker logs tommyquant 2>&1 | tail -8", timeout=10))
    ssh.close()
    sys.exit(0)

# 作用范围: py deploy_update.py --only ths_source.py docs/ths-api-integration.md
# 只上传指定文件, 把无关的在途改动挡在本次部署之外
only = []
if "--only" in sys.argv:
    _idx = sys.argv.index("--only")
    only = [a.strip().replace("\\", "/") for a in sys.argv[_idx + 1:] if not a.startswith("--")]
    if not only:
        print("--only 需要至少一个文件路径")
        ssh.close()
        sys.exit(2)
    # 目录展开为其中全部 .py 文件 (如 --only ui pages)
    _expanded = []
    for _p in only:
        if os.path.isdir(os.path.join(LOCAL_DIR, _p)):
            _expanded += sorted(
                os.path.relpath(os.path.join(_r, _f), LOCAL_DIR).replace("\\", "/")
                for _r, _d, _fs in os.walk(os.path.join(LOCAL_DIR, _p))
                if "__pycache__" not in _r
                for _f in _fs if _f.endswith(".py"))
        else:
            _expanded.append(_p)
    only = _expanded
    FILES = only

print("=== 1. 上传更新文件%s ===" % (" (仅指定)" if only else ""))
scp = SCPClient(ssh.get_transport())
for f in FILES:
    p = os.path.join(LOCAL_DIR, f)
    if os.path.exists(p):
        remote_rel = f.replace("\\", "/")
        if "/" in remote_rel:
            run(f"mkdir -p {REMOTE_DIR}/{remote_rel.rsplit('/', 1)[0]}")
        scp.put(p, f"{REMOTE_DIR}/{remote_rel}")
        print(f"  ✅ {f}")

# engine/ 子包 (backtest_engine.py 拆分产物): 递归上传, 缺目录会导致容器启动报 ModuleNotFoundError
engine_src = os.path.join(LOCAL_DIR, "engine")
if os.path.isdir(engine_src):
    for root, dirs, files in os.walk(engine_src):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel = os.path.relpath(root, engine_src).replace("\\", "/")
        remote = f"{REMOTE_DIR}/engine" + ("" if rel == "." else "/" + rel)
        run(f"mkdir -p {remote}")
        for f in files:
            if f.endswith(".py"):
                scp.put(os.path.join(root, f), f"{remote}/{f}")
    print("  ✅ engine/ (回测引擎子包)")

if not only:
    # streamlit 主题配置 (需建目录)
    cfg = os.path.join(LOCAL_DIR, ".streamlit", "config.toml")
    if os.path.exists(cfg):
        run(f"mkdir -p {REMOTE_DIR}/.streamlit")
        scp.put(cfg, f"{REMOTE_DIR}/.streamlit/config.toml")
        print("  ✅ .streamlit/config.toml")

    # 华泰柏瑞技能运行时 (ETF 增强数据源): 只传代码/文档/配置, 不传 __pycache__
    vendor_src = os.path.join(LOCAL_DIR, "vendor", "htbr")
    if os.path.isdir(vendor_src):
        for root, dirs, files in os.walk(vendor_src):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            rel = os.path.relpath(root, vendor_src).replace("\\", "/")
            remote = f"{REMOTE_DIR}/vendor/htbr" + ("" if rel == "." else "/" + rel)
            run(f"mkdir -p {remote}")
            for f in files:
                if f.endswith((".py", ".md", ".json")):
                    scp.put(os.path.join(root, f), f"{remote}/{f}")
        print("  ✅ vendor/htbr (技能运行时)")

    # 凭据: 只读挂载到容器 /root/.htbr, 不进镜像与版本库
    cred_local = os.path.join(os.path.expanduser("~"), ".htbr", "credentials.json")
    if os.path.exists(cred_local):
        run(f"mkdir -p {REMOTE_DIR}/secrets")
        scp.put(cred_local, f"{REMOTE_DIR}/secrets/credentials.json")
        run(f"chmod 600 {REMOTE_DIR}/secrets/credentials.json")
        print("  ✅ secrets/credentials.json (只读挂载)")
    else:
        print("  ⚠ 未找到本机 ~/.htbr/credentials.json, 跳过凭据同步")

# 凭据: 写入远端 .env (已有则保留), 由 compose 的 ${KEY} 注入容器
_env_local = os.path.join(LOCAL_DIR, ".env")
_local_env = {}
if os.path.exists(_env_local):
    with open(_env_local, encoding="utf-8") as _fh:
        for _line in _fh:
            for _k in ("THS_API_KEY", "ZZSHARE_TOKEN", "TICKPLUS_TOKEN", "GM_TOKEN"):
                if _line.strip().startswith(_k + "="):
                    _local_env[_k] = _line.split("=", 1)[1].strip().strip('"').strip("'")
for _k in ("THS_API_KEY", "ZZSHARE_TOKEN", "TICKPLUS_TOKEN", "GM_TOKEN"):
    _v = _local_env.get(_k, "")
    if _v:
        if run(f"grep -q '^{_k}=' {REMOTE_DIR}/.env 2>/dev/null && echo yes || echo no") == "yes":
            print(f"  ℹ 远端 .env 已有 {_k}, 保留原值")
        else:
            run("touch %s/.env && printf '\\n%s=%%s\\n' '%s' >> %s/.env && chmod 600 %s/.env"
                % (REMOTE_DIR, _k, _v, REMOTE_DIR, REMOTE_DIR))
            print(f"  ✅ {_k} 已写入远端 .env")
    else:
        print(f"  ⚠ 本地未配置 {_k}, 跳过")


scp.close()

print("\n=== 2. 后台重建容器 ===")
# 记录旧容器 ID: 重建脚本是后台跑的, 旧容器在构建期间仍然 healthy,
# 必须等容器 ID 变化, 否则会把旧容器的健康检查当成部署成功
old_id = run("docker inspect -f '{{.Id}}' tommyquant 2>/dev/null", timeout=10)
run(f"cd {REMOTE_DIR} && docker compose up -d --build --force-recreate > /tmp/deploy.log 2>&1 &")
time.sleep(3)

print("\n=== 3. 等待构建/启动 ===")
for i in range(40):
    time.sleep(10)
    new_id = run("docker inspect -f '{{.Id}}' tommyquant 2>/dev/null", timeout=8)
    hc = run("curl -sf http://localhost:8501/_stcore/health 2>&1", timeout=8)
    running = run("docker ps --filter name=tommyquant --format '{{.Status}}'", timeout=8)
    replaced = bool(new_id) and new_id != old_id
    print(f"  [{(i+1)*10:>3}s] replaced={replaced} status={running or '...'} health={hc or '...'}")
    if replaced and hc == "ok":
        break

print("\n=== 4. 最终验证 ===")
print("  容器:", run("docker ps --filter name=tommyquant --format 'table {{.Names}}\\t{{.Status}}\\t{{.Ports}}'", timeout=10))
hc = run("curl -sf http://localhost:8501/_stcore/health 2>&1", timeout=10)
print("  健康:", hc)
if hc != "ok":
    print("\n  最近日志:")
    for line in run("tail -20 /tmp/deploy.log 2>/dev/null", timeout=10).splitlines():
        print("   ", line)

ssh.close()
print(f"\n🌐 http://{NAS['host']}:8501")
