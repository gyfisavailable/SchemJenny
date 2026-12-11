"""SchemJenny 新建原理图页 CLI（默认 dry-run）

用途：当现有图页已经放不下新的功能分区时，新建一张图页，并在其中创建
第一个分区外框。新页会复制源页的图纸/标题栏，不复制电路内容。

用法：
    python scripts/schpage.py <工程.eprj3> --title P2 --region "New block" \
        --pins 12
    python scripts/schpage.py <工程.eprj3> --title P2 --region "New block" \
        --pins 12 --apply --yes
    python scripts/schpage.py <工程.eprj3> --title P2 --region "New block" \
        --bbox 10 225 400 500 --apply --yes
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from schir import Project, region_size_for_pins
from schir.edit import apply_edits, plan_edits
from schir.writer import create_page


def main() -> int:
    ap = argparse.ArgumentParser(description="SchemJenny 新建原理图页（默认 dry-run）")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--title", help="新页标题，例如 P2；省略时自动取下一个编号")
    ap.add_argument("--region", help="新页上第一个分区名称")
    ap.add_argument("--bbox", nargs=4, type=float, metavar=("X1", "Y1", "X2", "Y2"),
                    help="新分区范围；与 --pins 二选一")
    ap.add_argument("--pins", type=int,
                    help="新分区引脚总数；按 S/M/L 自动选择框大小")
    ap.add_argument("--apply", action="store_true", help="执行新建（必须同时给 --yes）")
    ap.add_argument("--yes", action="store_true", help="确认写入")
    ap.add_argument("--prune", action="store_true",
                    help="只清理工程索引：删孤儿条目、按标题去重、补登记漏索引的页")
    ap.add_argument("--cards", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                    "schir", "cards"))
    ap.add_argument("--bom-mode", choices=["hand", "smt", "off"], default="hand")
    args = ap.parse_args()

    if not os.path.isfile(args.project):
        print(f"工程不存在：{args.project}", file=sys.stderr)
        return 2

    if args.prune:
        from schir.writer import clean_index
        project = Project.open(args.project)
        # dry-run 只读：只有显式 --apply 才写盘
        report, backup = clean_index(project, write=args.apply)
        print(f"工程：{project.name}")
        print(f"索引清理：{report.summary()}")
        for uid, title in report.orphan_removed:
            print(f"  孤儿 -{uid} {title}")
        for uid, title in report.duplicate_removed:
            print(f"  重名 -{uid} {title}")
        for uid, old, new in report.title_fixed:
            print(f"  标题 {uid}: {old!r} -> {new!r}")
        for uid, title in report.registered:
            print(f"  补登记 +{uid} {title}")
        if not args.apply:
            print("\n这是 dry-run。确认后加 --apply 执行（不需要 --yes）。")
            return 0
        print(f"已写入备份：{backup}" if backup else "索引本来干净，未改动")
        return 0

    if args.region and not args.bbox and args.pins is None:
        print("给了 --region 就必须给 --bbox 或 --pins", file=sys.stderr)
        return 2

    bbox = args.bbox
    if args.region and bbox is None and args.pins is not None:
        tier, width, height = region_size_for_pins(args.pins)
        bbox = [10.0, 225.0, 10.0 + width, 225.0 + height]
        print(f"按 {args.pins} 脚选择分区档位：{tier}（{width:g}×{height:g}）")

    project = Project.open(args.project)
    title = args.title or "下一张图页"
    print(f"工程：{project.name}")
    print(f"新图页：{title}")
    if args.region:
        print(f"首个分区：{args.region}  bbox={bbox}")
    print("新页会复制源页的图纸/标题栏（SYMBOL + DEVICE + 图片 BLOB），不复制电路内容。")

    if not args.apply:
        print("\n这是 dry-run。确认后加 --apply --yes 执行。")
        return 0
    if not args.yes:
        print("\n拒绝写入：--apply 必须同时给 --yes。", file=sys.stderr)
        return 2

    try:
        page = create_page(project, title=args.title)
    except Exception as exc:
        print(f"\n新建图页失败：{exc}", file=sys.stderr)
        return 1
    print(f"\n新页已创建：{page.key}")
    print(f"文件：{page.path}")

    if args.region:
        project2 = Project.open(args.project)
        spec = {
            "page": page.key,
            "operations": [
                {"op": "add_region", "label": args.region, "bbox": bbox},
            ],
        }
        plan = plan_edits(project2, spec)
        if not plan.ok:
            print("\n分区计划失败：", file=sys.stderr)
            for err in plan.errors:
                print(f"  · {err}", file=sys.stderr)
            return 1
        result = apply_edits(project2, plan, args.cards, args.bom_mode)
        if not result.ok:
            print(f"\n分区写入失败：{result.error}", file=sys.stderr)
            return 1
        print(f"分区已创建：{args.region}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
