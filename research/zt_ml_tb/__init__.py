# -*- coding: utf-8 -*-
"""涨停前择时 · 三重障碍 ML (zt_ml_tb 包入口, 从根目录单文件拆分而来)

子模块: config (参数) / features (特征) / build (数据集) / train (训练评估) /
sim (组合模拟)。本模块为兼容垫片: research 脚本与测试 `import zt_ml_tb as tb`
后访问的公开名 (常量/函数) 经 __getattr__ 动态转发到子模块。
可变实验开关 (FILL_MODE 等) 的写入请走 tb.config.<NAME>, 保证子模块读到新值。

命令 (容器内, cwd=/app):
  python -m research.zt_ml_tb build | train | sim | sweep | roll | cv | feat | all
"""
from __future__ import annotations

from . import config
from . import features, build, train, sim

_SUBMODULES = (config, features, build, train, sim)


def __getattr__(name):
    """zt_ml_tb 兼容垫片: 本模块未定义的名字按序到子模块查找"""
    for mod in _SUBMODULES:
        try:
            value = getattr(mod, name)
        except AttributeError:
            continue
        if value is not None or name in dir(mod):
            return value
    raise AttributeError(f"module 'research.zt_ml_tb' has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | {n for m in _SUBMODULES for n in dir(m)})
