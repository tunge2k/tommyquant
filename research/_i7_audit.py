# -*- coding: utf-8 -*-
"""复核 triple 标签成交逻辑: 证明 UP/DN 记录的是「最后触碰日」而非「首次触碰日」,
并用冠军数据集真实样本量化 ret_tb 与首触口径的偏差."""
import sys
sys.path.insert(0, "deploy_libs")
from nas_conf import NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD
import paramiko

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(NAS_HOST, NAS_PORT, NAS_USER, NAS_PASSWORD)
sftp = ssh.open_sftp()

REMOTE = r"""
# -*- coding: utf-8 -*-
import glob, json
import numpy as np, pandas as pd, sqlite3

UP, DN, W = 0.20, 0.10, 30

# ---------- 1) 合成样本: 现逻辑 vs 首触逻辑 ----------
# 打分日 T 后: D1..D30。构造: D2 同时触 TP+20% 和 SL-10%(tie, 应保守判亏),
# D6 再触 SL 一次; TP 只触 D2 一次。现逻辑: UP=2, DN=6 -> UP<DN 判赢(+20%)。
# 首触逻辑: fu=2, fd=2, tie -> 判亏(-10%)。
dates = ['D%d' % i for i in range(1, 31)]
hi = np.full(30, 9.0); lo = np.full(30, 9.0)
E = 10.0
hi[1] = 12.5; lo[1] = 8.5          # D2 双触 (tie)
lo[5] = 8.5                        # D6 再触 SL
u_last = np.full(30, 9); d_last = np.full(30, 9)
fu = fd = 9
for k in range(1, 31):
    if hi[k-1] >= E*(1+UP): u_last[k-1] = k; fu = min(fu, k) if fu == 9 else fu
    if lo[k-1] <= E*(1-DN): d_last[k-1] = k; fd = min(fd, k) if fd == 9 else fd
u_first = 9 if fu == 9 else fu
d_first = 9 if fd == 9 else fd
# 简化: 直接按 build 的公式用最后触碰标量
UL = 2 if (hi >= E*1.2).any() else 9
DL = 6 if (lo <= E*0.9).any() else 9   # 最后一次在 D6
ret_last = UP if UL < DL else -DN
ret_first = UP if fu < fd else (-DN if fd <= fu else 0.0)
print('[合成] 现逻辑(最后触碰): UP=%d DN=%d -> ret=%+.2f' % (UL, DL, ret_last))
print('[合成] 首触逻辑: fu=%d fd=%d -> ret=%+.2f (tie 应保守判亏)' % (fu, fd, ret_first))

# ---------- 2) 真实数据量化 ----------
cands = glob.glob('/app/data/zt_research/ml_tb_dataset_w30_u20_d10_triple_v1*.parquet')
print('数据集:', cands)
df = pd.read_parquet(cands[0], columns=['symbol','date','entry_date','exit_date','ret_tb','max_ret','days_held'])
rng = np.random.default_rng(7)
samp = df.sample(min(60000, len(df)), random_state=7)
syms = sorted(samp['symbol'].unique())
c = sqlite3.connect('/app/data/zt_research/zt_research.db', timeout=300)
ph = ','.join('?'*len(syms))
bars = pd.read_sql('SELECT symbol,date,open,high,low,close FROM zt_daily_bar WHERE symbol IN (%s) ORDER BY symbol,date' % ph, c, params=syms)
print('bars 行:', len(bars))
g = {s: d for s, d in bars.groupby('symbol', sort=False)}
for s, d in g.items():
    d['_i'] = np.arange(len(d))
idx = {s: dict(zip(d['date'], d['_i'])) for s, d in g.items()}
arr = {s: (d['open'].to_numpy(float), d['high'].to_numpy(float), d['low'].to_numpy(float), d['close'].to_numpy(float)) for s, d in g.items()}

n_ok = 0; diff_win = 0; diff_loss = 0
sum_last = 0.0; sum_first = 0.0
win_last = 0.0; win_first = 0.0
for r in samp.itertuples(index=False):
    s = r.symbol
    if s not in idx: continue
    d0 = idx[s].get(r.entry_date)
    if d0 is None: continue
    o, h, l, cl = arr[s]
    E = o[d0]
    if not np.isfinite(E) or E <= 0: continue
    fu = fd = 9
    for k in range(1, W+1):
        j = d0 + k
        if j >= len(h): break
        if fu == 9 and h[j] >= E*(1+UP): fu = k
        if fd == 9 and l[j] <= E*(1-DN): fd = k
        if fu != 9 and fd != 9: break
    jw = min(d0+W, len(cl)-1)
    if fu < fd: rf = UP
    elif fd < fu: rf = l[d0+fd]/E - 1 if False else -DN
    elif fu < 9: rf = -DN
    else: rf = cl[jw]/E - 1
    rl = float(r.ret_tb)
    n_ok += 1
    sum_last += rl; sum_first += rf
    win_last += (rl > 0.15); win_first += (rf > 0.15)
    if rl > rf + 0.05: diff_win += 1     # 存储明显好于首触(乐观偏差)
    if rf > rl + 0.05: diff_loss += 1    # 存储明显差于首触(悲观偏差)
print('[真实] 样本 %d | 均值 ret_tb=%.4f vs 首触=%.4f | 差=%.4f' % (n_ok, sum_last/n_ok, sum_first/n_ok, (sum_last-sum_first)/n_ok))
print('[真实] 胜率(>+15%%): 存储 %.3f vs 首触 %.3f' % (win_last/n_ok, win_first/n_ok))
print('[真实] 存储偏乐观样本占比: %.3f | 偏悲观: %.3f | 一致: %.3f' % (diff_win/n_ok, diff_loss/n_ok, 1-(diff_win+diff_loss)/n_ok))
"""
with sftp.open("/tmp/_i7_audit.py", "w") as f:
    f.write(REMOTE.encode("utf-8"))
sftp.close()
print(ssh.exec_command("docker cp /tmp/_i7_audit.py tommyquant:/app/_i7_audit.py && rm -f /tmp/_i7_audit.py")[1].read().decode())
_, o, e = ssh.exec_command("docker exec tommyquant python -X utf8 /app/_i7_audit.py", timeout=580)
print(o.read().decode("utf-8", "replace"))
print(e.read().decode("utf-8", "replace")[-2000:])
ssh.close()
