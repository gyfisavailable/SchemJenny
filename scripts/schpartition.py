"""SchemJenny 分区规范校验 CLI（只读）。

校验对象二选一：

* 工程已有图面分区（一级分区 RECT 框）：
    python scripts/schpartition.py "<工程.eprj3>"
    python scripts/schpartition.py "<工程.eprj3>" --page Schematic1/P3
* 设计 spec 的二级分组（design.json 的 layout_groups）：
    python scripts/schpartition.py "<工程.eprj3>" --spec design.json

规则见 references/partition-guide.md。默认只读；``--strict`` 时 warning 也算失败。
退出码：0 通过；1 有问题；2 参数/读取错误。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from schir import Project, build_ir                          # noqa: E402
from schir.partition_rules import (                          # noqa: E402
    FORMAT,
    check_project_partitions,
    summarize,
    validate_spec_partitions,
)


def _print_issues(issues, out=sys.stdout) -> None:
    for i in issues:
        where = f" · {i.page}" if i.page else ""
        print(f"  [{i.severity:7s}] {i.rule}{where}  {i.message}", file=out)


def _emit_json(path: str, payload: dict) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print(f"已写 {path}")


def main() -> int:
    ap = argparse.ArgumentParser(description="SchemJenny 分区规范校验（只读）")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--page", help="只检查这一页（页 key，如 Schematic1/P3）")
    ap.add_argument("--spec", help="检查 design.json 的 layout_groups（二级分区）")
    ap.add_argument("--strict", action="store_true", help="warning 也算失败")
    ap.add_argument("--json", help="把结果写成 JSON")
    args = ap.parse_args()

    if not os.path.isfile(args.project):
        print(f"工程不存在：{args.project}", file=sys.stderr)
        return 2

    if args.spec:
        if not os.path.isfile(args.spec):
            print(f"spec 不存在：{args.spec}", file=sys.stderr)
            return 2
        with open(args.spec, encoding="utf-8") as fh:
            try:
                spec = json.load(fh)
            except json.JSONDecodeError as exc:
                print(f"spec 不是合法 JSON：{exc}", file=sys.stderr)
                return 2
        comps = [str(c.get("ref") or "").strip()
                 for c in (spec.get("components") or []) if isinstance(c, dict)]
        comps = [c for c in comps if c]
        issues = validate_spec_partitions(spec, comps,
                                          region_label=str(spec.get("region") or ""))
        scope = f"design spec {args.spec}"
        payload = {
            "schema": FORMAT,
            "scope": "spec",
            "spec": os.path.abspath(args.spec),
            "issues": [i.to_dict() for i in issues],
            "summary": summarize(issues),
        }
    else:
        project = Project.open(args.project)
        ir = build_ir(project)
        issues = check_project_partitions(ir, page=args.page, strict=args.strict)
        scope = f"工程 {project.name}" + (f" · 页 {args.page}" if args.page else "")
        payload = {
            "schema": FORMAT,
            "scope": "project",
            "project": os.path.abspath(args.project),
            "page": args.page,
            "issues": [i.to_dict() for i in issues],
            "summary": summarize(issues),
        }

    print(f"分区校验：{scope}")
    if issues:
        _print_issues(issues)
    counts = payload["summary"]
    print(f"结论：错误 {counts['errors']} · 警告 {counts['warnings']}")
    if args.json:
        _emit_json(args.json, payload)

    if counts["errors"] > 0:
        return 1
    if args.strict and counts["warnings"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
