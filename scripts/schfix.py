"""SchemJenny 受控修正 CLI（默认 dry-run）

用法：
    python scripts/schfix.py <工程.eprj3>
    python scripts/schfix.py <工程.eprj3> --json fix-plan.json
    python scripts/schfix.py <工程.eprj3> --apply --yes
    python scripts/schfix.py <工程.eprj3> --apply --yes --only fix-01

安全约束：
  * 不加 --apply 只输出计划，绝不改文件
  * --apply 必须同时给 --yes
  * 写入前自动备份；写后重跑体检，目标问题未消失或出现新 error/warning 就回滚
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from schir import Project
from schir.fix import apply_plan, check_project, plan_fixes
from schir.checks.report import write_json


def _print_plan(plan) -> None:
    print(f"工程：{plan.project.name}")
    print(f"可自动修正：{len(plan.operations)} 项")
    for op in plan.operations:
        print(f"\n  [{op.op_id}] {op.kind}  risk={op.risk}")
        if op.region:
            print(f"    分区：{op.region}")
        print(f"    {op.description}")
        print(f"    目标：{op.target}")
        for e in op.edits:
            print(f"      覆盖 {e.record_id} / {e.key}: {e.old_value!r} → {e.new_value!r}")
    if plan.skipped:
        print(f"\n需人工处理 / 暂不自动修正：{len(plan.skipped)} 项")
        for s in plan.skipped:
            target = s.get("target") or "-"
            print(f"  · {s['issue']}  {target}")
            print(f"      {s['reason']}")


def main() -> int:
    ap = argparse.ArgumentParser(description="SchemJenny 受控修正（默认 dry-run）")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--json", help="输出修正计划 JSON")
    ap.add_argument("--apply", action="store_true", help="执行修正（必须同时给 --yes）")
    ap.add_argument("--yes", action="store_true", help="确认执行写入")
    ap.add_argument("--only", action="append", default=[], metavar="FIX_ID",
                    help="只执行指定操作，可重复")
    ap.add_argument("--cards", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                    "schir", "cards"),
                    help="知识卡目录（默认 scripts/schir/cards）")
    ap.add_argument("--bom-mode", choices=["hand", "smt", "off"], default="hand",
                    help="标注值与料号不符的判定口径")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if not os.path.isfile(args.project):
        print(f"工程不存在：{args.project}", file=sys.stderr)
        return 2

    project = Project.open(args.project)
    issues, ir, netlist = check_project(project, args.cards, args.bom_mode)
    plan = plan_fixes(project, ir, netlist, issues)

    if args.json:
        write_json(args.json, plan.to_dict())
        print(f"修正计划：{os.path.abspath(args.json)}")

    if not args.quiet:
        _print_plan(plan)

    if not args.apply:
        if not plan.operations:
            print("\n没有可自动修正的问题。")
        else:
            print("\n这是 dry-run。确认后加 --apply --yes 执行。")
        return 0

    if not args.yes:
        print("\n拒绝写入：--apply 必须同时给 --yes。", file=sys.stderr)
        return 2

    if not plan.operations:
        print("\n没有可自动修正的问题，未写入。")
        return 0

    result = apply_plan(project, plan, args.cards, args.bom_mode, only=args.only or None)
    if result.backups:
        print("\n备份：")
        for b in result.backups:
            print(f"  {b}")
    print("\n复验：")
    print(f"  修正前：错误 {result.before.get('error', 0)} · "
          f"警告 {result.before.get('warning', 0)} · 提示 {result.before.get('info', 0)}")
    print(f"  修正后：错误 {result.after.get('error', 0)} · "
          f"警告 {result.after.get('warning', 0)} · 提示 {result.after.get('info', 0)}")

    if not result.ok:
        print(f"\n修正失败并已回滚：{result.error}", file=sys.stderr)
        for msg in result.remaining_targets:
            print(f"  未消失：{msg}", file=sys.stderr)
        for msg in result.new_issues:
            print(f"  新增：{msg}", file=sys.stderr)
        return 1

    print("\n修正完成，复验通过：目标问题已消失，未新增 error/warning。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
