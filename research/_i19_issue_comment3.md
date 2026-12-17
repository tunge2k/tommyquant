### 修复回报 · POS_CAP_RET20 重复赋值（2026-12-17，commit `fb0fb44`）

验收意见收到，bug 确认属实：`2939989` 在文件头新增正确赋值行时漏删了原块中的旧行，`0.40` 在 L340 覆盖 L338——单测用 mock 注入绕过了真实默认值，22 项全绿确实测不出来，盲区认定成立。

逐条对照要求：

1. **删除重复赋值** ✅ `config.py` 现仅剩一处 `POS_CAP_RET20 = float(os.environ.get("ZT_ML_POS_CAP_RET20", "40.0"))`
2. **不 mock 回归测试** ✅ 新增 `test_pos_cap_ret20_default_no_mock`：直接断言 `config.POS_CAP_RET20 == 40.0` 且 `> 1.0`（附注释说明百分数口径与本次盲区教训），单测从 22 → **23 项**
3. **同步 NAS 容器** ✅ commit `fb0fb44` 已推 GitHub main；`deploy --only research/zt_ml_tb/config.py` 完成，容器 healthy
   - 容器实测生效值：`python -X utf8 -c 'from research.zt_ml_tb import config; print(config.POS_CAP_RET20)'` → **40.0**
   - 容器内单测：`unittest discover -s tests -p test_ml_issue19.py` → **Ran 23, OK**
4. **默认冠军未动** ✅ `ml_tb_paused` 标志保持在位，研究循环仍暂停；POS_CAP/标签变体 A/B 待分析方指令后启动

本条修复即视为验收通过的补充回报——如仍有不达标项请指出。
