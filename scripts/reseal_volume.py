#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""reseal_volume.py — 卷级验收证据重签（坑 196 唯一修复入口）

任何手工修复（改判据、补页图、重跑某阶段）之后，必须用本脚本重跑门控与冒烟，
由脚本把结构化证据追加进 out/run.log。禁止手工往 run.log 写验收字样——
手工写出来的"全绿"与真跑出来的"全绿"在文本上无法区分，证据即失效。

用法：
    python reseal_volume.py <卷目录> [--dry-run]
    python reseal_volume.py volumes/JS2026-INST-03

退出码：0 = 双绿且证据已落盘；1 = 未通过（不写证据）；2 = 环境/参数问题。
"""
import os
import re
import subprocess
import sys

GATE_RE = re.compile(r"九门结果:\s*(\d+)\s*PASS\s*/\s*(\d+)\s*FAIL")
SMOKE_RE = re.compile(r"冒烟全绿\s*(\d+)\s*/\s*(\d+)")
MARK = "=== RESEAL ==="


def run(cmd, cwd):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry = "--dry-run" in sys.argv
    if len(args) != 1:
        print("用法: python reseal_volume.py <卷目录> [--dry-run]")
        return 2
    vdir = os.path.abspath(args[0])
    if not os.path.isdir(vdir):
        print("卷目录不存在:", vdir)
        return 2
    gate = os.path.join(vdir, "scripts", "gate.py")
    smoke = os.path.join(vdir, "scripts", "smoke_front.mjs")
    runlog = os.path.join(vdir, "out", "run.log")
    for f in (gate, smoke):
        if not os.path.exists(f):
            print("缺脚本:", f)
            return 2

    py = os.environ.get("QUOTA_PY") or sys.executable
    print(">>> 门控:", vdir)
    rc_g, out_g = run([py, "-u", gate], vdir)
    m = GATE_RE.search(out_g)
    if not m:
        print(out_g[-1500:])
        print("驳回：门控输出里没有「九门结果」，不能据此判定通过")
        return 1
    n_pass, n_fail = int(m.group(1)), int(m.group(2))
    print("    九门 %d PASS / %d FAIL" % (n_pass, n_fail))
    if n_fail or n_pass != 9 or rc_g != 0:
        print(out_g[-1500:])
        print("驳回：门控未全绿，不写验收证据")
        return 1

    print(">>> 冒烟:", vdir)
    rc_s, out_s = run(["node", smoke], vdir)
    ms = SMOKE_RE.search(out_s)
    if not ms:
        print(out_s[-1500:])
        print("驳回：冒烟输出里没有「冒烟全绿」，不能据此判定通过")
        return 1
    n_ok, n_all = int(ms.group(1)), int(ms.group(2))
    print("    冒烟 %d/%d" % (n_ok, n_all))
    if n_ok != n_all or rc_s != 0:
        print(out_s[-1500:])
        print("驳回：冒烟未全绿，不写验收证据")
        return 1

    block = "\n%s\n九门结果: %d PASS / %d FAIL\n冒烟全绿 %d/%d\n" % (
        MARK, n_pass, n_fail, n_ok, n_all)
    if dry:
        print("--- dry-run，拟追加 ---" + block)
        return 0

    os.makedirs(os.path.dirname(runlog), exist_ok=True)
    before = 0
    if os.path.exists(runlog):
        before = open(runlog, encoding="utf-8").read().count(MARK)
    with open(runlog, "a", encoding="utf-8", newline="\n") as f:
        f.write(block)
    # 回读校验：证据块必须新增恰好一次（用前后计数差，不做自比较）
    after = open(runlog, encoding="utf-8").read().count(MARK)
    if after != before + 1:
        print("驳回：证据回读失败，MARK 次数 %d -> %d（应为 +1）" % (before, after))
        return 1
    print("已重签：%s（九门 %d/9，冒烟 %d/%d）" % (runlog, n_pass, n_ok, n_all))
    return 0


if __name__ == "__main__":
    sys.exit(main())
