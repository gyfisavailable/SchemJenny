"""自动一级分区：给没有手画 RECT 框的原理图做功能分割（默认只推断不写）。

    python scripts/schpart.py "<工程.eprj3>" --page Schematic1/P1
    python scripts/schpart.py "<工程.eprj3>" --page Schematic1/P1 --json parts.json
    python scripts/schpart.py "<工程.eprj3>" --page Schematic1/P1 --apply --yes

``--apply`` 只有在各分区包围盒互不重叠、且页上没有已有分区框时才会写
RECT + 标签 TEXT；重叠会拒绝并列出冲突，需要先按分区重排。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

from schir import Project, build_ir                          # noqa: E402
from schir.autopart import infer_partitions, overlapping_pairs  # noqa: E402
from schir.edit import apply_edits, plan_edits              # noqa: E402


def _emit_json(path: str, parts, overlaps) -> None:
    payload = {
        "partitions": [p.to_dict() for p in parts],
        "overlaps": [list(x) for x in overlaps],
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    print(f"已写 {path}")


def main() -> int:
    ap = argparse.ArgumentParser(description="自动一级分区（默认只推断）")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--page", required=True, help="图页 key，如 Schematic1/P1")
    ap.add_argument("--json", help="把推断结果写为 JSON")
    ap.add_argument("--apply", action="store_true", help="把分区写成 RECT 框")
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()

    project = Project.open(args.project)
    parts = infer_partitions(project, args.page)
    overlaps = overlapping_pairs(parts)
    print(f"页 {args.page}：推断 {len(parts)} 个一级分区")
    for p in parts:
        bb = p.bbox
        bbs = f"({bb[0]:.0f},{bb[1]:.0f})-({bb[2]:.0f},{bb[3]:.0f})" if bb else "-"
        print(f"  [{p.label}] {bbs}  {len(p.refs)} 个: {' '.join(p.refs)}")
    if overlaps:
        print(f"注意：{len(overlaps)} 对分区框重叠（原图按功能混排，需先重排后才能写框）：")
        for a, b in overlaps:
            print(f"  - {a} × {b}")
    if args.json:
        _emit_json(args.json, parts, overlaps)

    if not args.apply:
        return 0
    if not args.yes:
        print("需要 --apply --yes 才会写入")
        return 2
    if overlaps:
        print("包围盒重叠，拒绝写框。")
        return 1
    ir_regions = [r for r in build_ir(project).regions
                  if r.page == args.page]
    if ir_regions:
        print(f"页上已有 {len(ir_regions)} 个分区框，不自动覆盖。")
        return 1

    ops = []
    for p in parts:
        if not p.bbox:
            continue
        ops.append({"op": "add_region", "label": p.label, "bbox": list(p.bbox)})
    plan = plan_edits(project, {"page": args.page, "operations": ops})
    if plan.errors:
        print("计划错误：")
        for e in plan.errors[:10]:
            print("  -", e)
        if not plan.ok:
            return 1
    cards = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "scripts", "schir", "cards")
    res = apply_edits(Project.open(args.project), plan, cards)
    print("写入成功" if res.ok else f"写入失败：{getattr(res, 'error', '')}")
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
