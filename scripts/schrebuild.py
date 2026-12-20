"""分区重建标准步骤（自动选位 / 本页放不下自动新建图页）。

    python scripts/schrebuild.py "<工程.eprj3>" --page 170MSPSADC/P1 \\
        --region "Input Resistance is Differential 30Ω / LTC2220UP"
    python scripts/schrebuild.py ... --apply --yes

流程：算宽松面积 → 当前页找空位（不与其他分区/器件/导线重叠）→ 找不到就新建图页
→ 建新分区 → 跨页/同页 schreplace 重建 → 删旧分区框。
默认 dry-run，只打印计划。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

from schir import Project                                  # noqa: E402
from schir.regionrebuild import (                          # noqa: E402
    ROOMY_SCALE,
    plan_rebuild,
    rebuild_region,
)


def main() -> int:
    ap = argparse.ArgumentParser(description="分区重建：自动选更宽松的位置，放不下自动新建图页")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--page", required=True, help="原分区所在页，如 170MSPSADC/P1")
    ap.add_argument("--region", required=True, help="分区 label（或 region id）")
    ap.add_argument("--scale", type=float, default=ROOMY_SCALE,
                    help=f"面积宽松系数（默认 {ROOMY_SCALE}）")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--json", help="把结果写为 JSON")
    args = ap.parse_args()

    project = Project.open(args.project)
    plan = plan_rebuild(project, args.page, args.region, scale=args.scale)
    if not plan.ok:
        print("错误：")
        for p in plan.problems:
            print(f"  - {p}")
        return 1

    print(f"分区：{plan.region}  ({plan.page})")
    print(f"成员：{len(plan.refs)} 个  {' '.join(plan.refs)}")
    print(f"所需面积：{plan.need[0]:g} × {plan.need[1]:g}（宽松系数 {args.scale:g}）")
    if plan.new_page:
        print(f"位置：当前页放不下 → 将新建图页，分区「{plan.new_label}」"
              f" bbox={tuple(int(v) for v in plan.bbox)}")
    else:
        print(f"位置：当前页空位 → 新分区「{plan.new_label}」"
              f" bbox={tuple(int(v) for v in plan.bbox)}")
    print(f"设计区：{tuple(int(v) for v in plan.area)}")
    for w in plan.warnings:
        print(f"  ~ {w}")

    if not args.apply:
        print("这是 dry-run。确认后加 --apply --yes 执行。")
        return 0
    if not args.yes:
        print("需要 --apply --yes 才会写入。")
        return 2

    out = rebuild_region(project, args.page, args.region,
                         cards_dir=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                "scripts", "schir", "cards"),
                         scale=args.scale, apply=True)
    if args.json:
        with open(args.json, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    if out.get("ok"):
        print(f"✓ 重建完成：{plan.region} → {out.get('target_page')} / {out.get('new_label')}")
        return 0
    print("重建失败：")
    for p in out.get("problems") or []:
        print(f"  ✗ {p}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
