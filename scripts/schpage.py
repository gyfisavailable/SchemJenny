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

from schir import (
    PAGE_SIZES,
    PAGE_SIZE_ORDER,
    Project,
    build_ir,
    normalize_page_size,
    page_canvas_for_size,
    recommend_page_size,
    region_size_for_pins,
)
from schir.edit import apply_edits, plan_edits
from schir.writer import create_page, resize_page_frame


def main() -> int:
    ap = argparse.ArgumentParser(description="SchemJenny 新建/调整原理图页（默认 dry-run）")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--title", help="新页标题，例如 P2；省略时自动取下一个编号")
    ap.add_argument("--resize", metavar="PAGE",
                    help="原地调整已有图页的图纸规格（如 Schematic1/P2），不动电路内容；需配合 --size")
    ap.add_argument("--size", choices=["A4", "A3", "A2", "A1", "auto"],
                    help="图纸尺寸（A4/A3/A2/A1，或 auto 按引脚/bbox 自动选择最小够用规格）")
    ap.add_argument("--region", help="新页上第一个分区名称")
    ap.add_argument("--bbox", nargs=4, type=float, metavar=("X1", "Y1", "X2", "Y2"),
                    help="新分区范围；与 --pins 二选一")
    ap.add_argument("--pins", type=int,
                    help="新分区引脚总数；按 S/M/L/XL 自动选择框大小")
    ap.add_argument("--apply", action="store_true", help="执行写入（必须同时给 --yes）")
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

    if args.resize:
        project = Project.open(args.project)
        ir = build_ir(project)
        if not any(p.key == args.resize for p in project.pages):
            print(f"找不到图页：{args.resize}", file=sys.stderr)
            return 2
        cur = ir.page_frame_info(args.resize)
        if not args.size or args.size == "auto":
            page_parts = [p for p in ir.real_parts if p.page == args.resize]
            total_pins = sum(len(p.pins) for p in page_parts)
            max_p = max((len(p.pins) for p in page_parts), default=0)
            part_cnt = max(1, len([r for r in ir.regions if r.page == args.resize]))
            target_size = recommend_page_size(
                total_pins=total_pins, partition_count=part_cnt, max_part_pins=max_p,
            )
            print(f"自动评估图页 {args.resize}（{len(page_parts)} 件 / {total_pins} 脚 / {part_cnt} 区）→ 推荐 {target_size}")
        else:
            target_size = normalize_page_size(args.size)
        spec = PAGE_SIZES[target_size]
        cb = page_canvas_for_size(target_size)
        print(f"工程：{project.name}")
        print(f"图页：{args.resize}  当前={cur['size']}（{cur['width']:g}×{cur['height']:g}） -> 目标={target_size}（{spec['width']:g}×{spec['height']:g}）")
        print(f"目标安全画布：{list(cb)}（{cb[2]-cb[0]:g}×{cb[3]-cb[1]:g}）")
        if not args.apply:
            print("\n这是 dry-run。确认后加 --apply --yes 执行。")
            return 0
        if not args.yes:
            print("\n拒绝写入：--apply 必须同时给 --yes。", file=sys.stderr)
            return 2
        res = resize_page_frame(project, args.resize, target_size)
        print(f"\n图页已调整：{res['page']} {res['old_size']} -> {res['new_size']}（{res['width']:g}×{res['height']:g}）")
        return 0

    if args.region and not args.bbox and args.pins is None:
        print("给了 --region 就必须给 --bbox 或 --pins", file=sys.stderr)
        return 2

    target_size: str | None = None
    if args.size == "auto":
        need_w = (args.bbox[2] - args.bbox[0]) if args.bbox else 0.0
        need_h = (args.bbox[3] - args.bbox[1]) if args.bbox else 0.0
        if args.pins is not None:
            _t, rw, rh = region_size_for_pins(args.pins)
            need_w = max(need_w, rw + 40.0)
            need_h = max(need_h, rh + 40.0)
        target_size = recommend_page_size(
            total_pins=args.pins or 0,
            partition_count=1,
            min_width=need_w,
            min_height=need_h,
        )
    elif args.size:
        target_size = normalize_page_size(args.size)

    bbox = args.bbox
    if args.region and bbox is None and args.pins is not None:
        tier, width, height = region_size_for_pins(args.pins)
        start_x, start_y = (10.0, 225.0) if (target_size in (None, "A4")) else (15.0, 195.0)
        bbox = [start_x, start_y, start_x + width, start_y + height]
        print(f"按 {args.pins} 脚选择分区档位：{tier}（{width:g}×{height:g}）")
        # 若自动分档超出 A4 且未显式指定尺寸，自动升到够用的图纸规格
        if target_size is None:
            a4_c = page_canvas_for_size("A4")
            if width > (a4_c[2] - a4_c[0]) or height > (a4_c[3] - a4_c[1]):
                target_size = recommend_page_size(
                    total_pins=args.pins, min_width=width + 40.0, min_height=height + 40.0,
                )

    project = Project.open(args.project)
    title = args.title or "下一张图页"
    print(f"工程：{project.name}")
    print(f"新图页：{title}" + (f"  图纸={target_size}（{PAGE_SIZES[target_size]['width']:g}×{PAGE_SIZES[target_size]['height']:g}）" if target_size else ""))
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
        page = create_page(project, title=args.title, page_size=target_size)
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
