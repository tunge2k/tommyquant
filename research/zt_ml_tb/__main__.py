# -*- coding: utf-8 -*-
"""zt_ml_tb CLI 入口: python -m research.zt_ml_tb <build|train|sim|...>"""
from __future__ import annotations

import sys

from .build import build
from .train import train, holdout, feat
from .sim import sim, sim_grid, sweep, roll, cv


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    if cmd == "build":
        # issue #30: build --stage=feat|label|all（默认 all=feat+label 一气呵成）
        stage = "all"
        for a in sys.argv[2:]:
            if a.startswith("--stage="):
                stage = a.split("=", 1)[1].strip().lower() or "all"
        if stage not in ("feat", "label", "all"):
            print(f"未知 --stage={stage}, 可选 feat|label|all")
            sys.exit(2)
        build(stage)
    elif cmd == "holdout":
        holdout()
    elif cmd == "train":
        train()
    elif cmd == "roll":
        roll()
    elif cmd == "cv":
        cv()
    elif cmd == "feat":
        feat()
    elif cmd == "sim":
        sim(True)
        sim(False)
    elif cmd == "simgrid":
        # issue #43 Step1.4: 同标签 EXEC_GRID 一次 ctx × 多组执行参数
        gp = None
        for a in sys.argv[2:]:
            if a.startswith("--grid="):
                gp = a.split("=", 1)[1].strip()
        if not gp:
            print("用法: python -m research.zt_ml_tb simgrid --grid <grid.json>")
            sys.exit(2)
        sim_grid(gp)
    elif cmd == "sweep":
        argv = sys.argv[2:]

        def _opt(name):
            return argv[argv.index(name) + 1] if name in argv else None

        gp, op, outp = _opt("--grid"), _opt("--oos"), _opt("--out")
        if not (gp and op and outp):
            print("用法: python -m research.zt_ml_tb sweep --grid <grid.json> "
                  "--oos <oos.parquet> --out <sweep.csv> [--force]")
            sys.exit(2)
        sys.exit(sweep(gp, op, outp, force="--force" in argv))
    elif cmd == "all":
        build()
        holdout()
        sim(True)
        sim(False)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
