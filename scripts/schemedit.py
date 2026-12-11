"""SchemJenny 区域化原理图编辑/设计 CLI（默认 dry-run）

用法：
    python scripts/schemedit.py <工程.eprj3> --spec edit.json
    python scripts/schemedit.py <工程.eprj3> --spec edit.json --json plan.json
    python scripts/schemedit.py <工程.eprj3> --spec edit.json --apply --yes

spec 示例：
{
  "page": "Schematic1/P1",
  "region": "Linear regulators",
  "operations": [
    {"op": "add_component", "template": "C5", "ref": "C30", "value": "1uF",
     "x": 600, "y": 300},
    {"op": "add_wire", "points": [[580, 300], [560, 300]], "net": "VOUT"},
    {"op": "add_text", "text": "新增去耦", "x": 600, "y": 330}
  ]
}

也可以新建分区后再在其中放置：
{
  "page": "Schematic1/P1",
  "operations": [
    {"op": "add_region", "label": "New block", "bbox": [1200, 225, 1500, 500]},
    {"op": "add_component", "region": "New block", "template": "C5",
     "ref": "C30", "x": 1250, "y": 300}
  ]
}
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from schir import Project
from schir.edit import apply_edits, plan_edits
from schir.checks.report import write_json


def _print_plan(plan) -> None:
    print(f"工程：{plan.project.name}")
    print(f"图页：{plan.page}")
    print(f"默认分区：{plan.region or '—'}")
    print(f"操作：{len(plan.operations)} 项")
    for idx, op in enumerate(plan.operations, start=1):
        print(f"\n  [{idx}] {op.kind}")
        print(f"      {op.summary}")
        if op.region:
            print(f"      分区：{op.region}")
    if plan.warnings:
        print("\n提示：")
        for w in plan.warnings:
            print(f"  · {w}")
    if plan.errors:
        print("\n错误：")
        for e in plan.errors:
            print(f"  · {e}")


def main() -> int:
    ap = argparse.ArgumentParser(description="SchemJenny 区域化原理图编辑（默认 dry-run）")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--spec", required=True, help="编辑 spec JSON")
    ap.add_argument("--json", help="输出编辑计划 JSON")
    ap.add_argument("--apply", action="store_true", help="执行编辑（必须同时给 --yes）")
    ap.add_argument("--yes", action="store_true", help="确认写入")
    ap.add_argument("--cards", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                    "schir", "cards"),
                    help="知识卡目录")
    ap.add_argument("--bom-mode", choices=["hand", "smt", "off"], default="hand")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if not os.path.isfile(args.project):
        print(f"工程不存在：{args.project}", file=sys.stderr)
        return 2
    if not os.path.isfile(args.spec):
        print(f"spec 不存在：{args.spec}", file=sys.stderr)
        return 2
    with open(args.spec, encoding="utf-8") as fh:
        try:
            spec = json.load(fh)
        except json.JSONDecodeError as exc:
            print(f"spec 不是合法 JSON：{exc}", file=sys.stderr)
            return 2
    if not isinstance(spec, dict):
        print("spec 顶层必须是对象", file=sys.stderr)
        return 2

    project = Project.open(args.project)
    plan = plan_edits(project, spec)

    if args.json:
        write_json(args.json, plan.to_dict())
        print(f"编辑计划：{os.path.abspath(args.json)}")
    if not args.quiet:
        _print_plan(plan)

    if not plan.ok:
        return 2
    if not args.apply:
        print("\n这是 dry-run。确认后加 --apply --yes 执行。")
        return 0
    if not args.yes:
        print("\n拒绝写入：--apply 必须同时给 --yes。", file=sys.stderr)
        return 2

    result = apply_edits(project, plan, args.cards, args.bom_mode)
    if result.backup:
        print(f"\n备份：{result.backup}")
    if result.new_issues:
        print("\n设计后新增问题（允许设计进行中，但请确认）：")
        for msg in result.new_issues:
            print(f"  · {msg}")
    if not result.ok:
        print(f"\n编辑失败并已回滚：{result.error}", file=sys.stderr)
        for msg in result.fatal:
            print(f"  结构性错误：{msg}", file=sys.stderr)
        return 1

    print("\n编辑完成：新增记录已写入，解析复验通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
