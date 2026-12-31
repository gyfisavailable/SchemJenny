"""自动一级分区与功能区拆分规划。

传统模式：给没有手画 RECT 框的原理图做功能分割（默认只推断不写）。

    python scripts/schpart.py "<工程.eprj3>" --page Schematic1/P1
    python scripts/schpart.py "<工程.eprj3>" --page Schematic1/P1 --json parts.json
    python scripts/schpart.py "<工程.eprj3>" --page Schematic1/P1 --apply --yes

功能区拆分规划（只读，不写工程）：

    python scripts/schpart.py "<工程.eprj3>" --plan --page Schematic1/P5 \\
        --region "2019 电赛综合测评：NE555 信号源 + LM324 信号处理"
    python scripts/schpart.py "<工程.eprj3>" --plan --page Schematic1/P5 --json split.json

``--plan`` 判断一个现有分区（或整页）是否应拆成多个一级分区，输出候选一级区
（成员、端口、布局策略、信号流）及拆分理由，供模型决定下一步。
``--apply`` 只作用于传统推断模式：各分区包围盒互不重叠、且页上没有已有分区框
时才会写 RECT + 标签 TEXT；重叠会拒绝并列出冲突，需要先按分区重排。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

from schir import (                                           # noqa: E402
    PAGE_SIZES,
    PAGE_SIZE_ORDER,
    Project,
    build_ir,
    normalize_page_size,
    page_canvas_for_size,
    recommend_page_size,
)
from schir.autopart import infer_partitions, overlapping_pairs  # noqa: E402
from schir.edit import apply_edits, plan_edits              # noqa: E402
from schir.funcpart import layout_primary_bboxes, plan_primary_partitions  # noqa: E402
from schir.writer import resize_page_frame                   # noqa: E402


def _print_primary_plan(plan) -> None:
    scope = plan.get("scope") or {}
    if scope.get("kind") == "region":
        where = f"{scope.get('region_label')} ({scope.get('region_id')})"
    else:
        where = "整页"
    print(f"功能区拆分规划：{plan.get('page')} · {where}")
    decision = plan.get("decision", "")
    label = {"split": "建议拆分", "keep": "保持一个一级分区",
             "review": "需要人工确认"}.get(decision, decision)
    print(f"结论：{label}（decision={decision}，置信度 {plan.get('confidence')}）")
    for reason in plan.get("reasons") or []:
        print(f"  · {reason}")
    print("候选一级分区：")
    for p in plan.get("primary_partitions") or []:
        print(f"  [{p['id']}] {p['label']}  kind={p['kind']} domain={p['domain']} "
              f"policy={p['layout_policy']}")
        print(f"      成员({len(p['members'])}): {' '.join(p['members'])}")
        ports = p.get("ports") or []
        named_sig = [x["net"] for x in ports
                     if x["kind"] in ("signal", "reference")]
        if named_sig:
            print(f"      信号/参考端口: {', '.join(named_sig)}")
        power = [x["net"] for x in ports if x["kind"] in ("power", "ground")]
        if power:
            print(f"      电源端口: {', '.join(power)}")
        flow = p.get("signal_flow")
        if flow and flow.get("main_chain"):
            print(f"      信号链主路径: {' → '.join(flow['main_chain'])}")
        for ev in p.get("evidence") or []:
            if "同一物理芯片" in ev or "信号流" in ev:
                print(f"      - {ev}")
    print("叶子功能块：")
    for leaf in plan.get("leaf_blocks") or []:
        print(f"  - {leaf['label']} [{leaf['kind']}] units={'/'.join(leaf['units'])} "
              f"members={' '.join(leaf['members'])}")
    cov = plan.get("coverage") or {}
    if cov.get("unassigned_refs"):
        print(f"未覆盖器件：{' '.join(cov['unassigned_refs'])}")


def _emit_json(path: str, parts, overlaps) -> None:
    payload = {
        "partitions": [p.to_dict() for p in parts],
        "overlaps": [list(x) for x in overlaps],
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    print(f"已写 {path}")


def main() -> int:
    ap = argparse.ArgumentParser(description="自动一级分区与功能区拆分规划")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--page", required=True, help="图页 key，如 Schematic1/P1")
    ap.add_argument("--region", help="功能区拆分规划：限定现有的一级分区（label 或 id）")
    ap.add_argument("--plan", action="store_true",
                    help="只输出功能区一级分区拆分规划（只读）")
    ap.add_argument("--split-apply", action="store_true",
                    help="配合 --plan --yes：删除页面旧大框与旧导线/旗标，按功能规划写入多个新一级分区框（保留既有器件）")
    ap.add_argument("--emit-specs", help="配合 --plan：将每个新一级分区的纯网表 spec_*.json 导出到指定目录")
    ap.add_argument("--size", choices=["A4", "A3", "A2", "A1", "auto"],
                    help="配合 --plan：按指定图纸尺寸规划画布（auto 时自动在 A4 放不下时推荐升级 A3/A2）；"
                         "配合 --split-apply --yes 会先自动放大图框再拆框")
    ap.add_argument("--canvas", help="可选画布范围 x1,y1,x2,y2（默认按当前/目标图纸自动读取）")
    ap.add_argument("--json", help="把输出写为 JSON")
    ap.add_argument("--apply", action="store_true", help="把分区写成 RECT 框")
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()

    if args.apply and args.plan:
        print("--plan 是只读规划，不能同时使用 --apply（若要执行一级分区拆分请用 --plan --split-apply --yes）。", file=sys.stderr)
        return 2
    if args.split_apply and not args.plan:
        print("--split-apply 需要配合 --plan 使用。", file=sys.stderr)
        return 2
    if args.region and not args.plan:
        print("--region 需要配合 --plan 使用。", file=sys.stderr)
        return 2

    project = Project.open(args.project)
    if args.plan:
        try:
            plan = plan_primary_partitions(project, args.page, region_ref=args.region)
        except ValueError as exc:
            print(f"功能区拆分规划失败：{exc}", file=sys.stderr)
            return 2
        ir = build_ir(project)
        parts_list_by_ref: dict[str, list] = {}
        for pt in ir.real_parts:
            if pt.page == args.page:
                parts_list_by_ref.setdefault(pt.ref, []).append(pt)
        parts_by_ref = {ref: plist[0] for ref, plist in parts_list_by_ref.items()}

        cur_frame = ir.page_frame_info(args.page)
        cur_size = cur_frame["size"]
        page_real_parts = [pt for plist in parts_list_by_ref.values() for pt in plist]
        total_pins = sum(len(pt.pins) for pt in page_real_parts)
        max_part_pins = max((len(pt.pins) for pt in page_real_parts), default=0)
        part_count = len(plan.get("primary_partitions") or [])
        rec_size = recommend_page_size(
            total_pins=total_pins,
            partition_count=part_count,
            max_part_pins=max_part_pins,
        )
        plan["page_size"] = {
            "current": cur_size,
            "current_width": cur_frame["width"],
            "current_height": cur_frame["height"],
            "recommended": rec_size,
        }
        target_size: str | None = None
        if args.size == "auto":
            # 仅在推荐规格严格大于当前规格时自动升级，不自动缩小已有大纸张
            cur_idx = PAGE_SIZE_ORDER.index(cur_size) if cur_size in PAGE_SIZE_ORDER else 0
            rec_idx = PAGE_SIZE_ORDER.index(rec_size)
            if rec_idx > cur_idx:
                target_size = rec_size
        elif args.size:
            target_size = normalize_page_size(args.size)
        if target_size:
            plan["page_size"]["target"] = target_size

        if args.canvas:
            canvas = tuple(float(v) for v in args.canvas.split(","))
        elif target_size:
            canvas = page_canvas_for_size(target_size)
        else:
            canvas = ir.page_bounds(args.page, margin=5.0)
        bboxes = layout_primary_bboxes(plan, canvas, parts_by_ref)
        for p in plan.get("primary_partitions") or []:
            if p["id"] in bboxes:
                p["bbox"] = bboxes[p["id"]]
        _print_primary_plan(plan)
        print(
            f"图纸规格：当前 {cur_size}（{cur_frame['width']:g}×{cur_frame['height']:g}），"
            f"按规模（{len(parts_list_by_ref)} 件 / {total_pins} 脚 / {part_count} 区）推荐 {rec_size}"
            + (f" → 本次规划采用 {target_size}（{PAGE_SIZES[target_size]['width']:g}×{PAGE_SIZES[target_size]['height']:g}）"
               if target_size else "")
        )
        if not target_size and cur_size in PAGE_SIZE_ORDER and PAGE_SIZE_ORDER.index(rec_size) > PAGE_SIZE_ORDER.index(cur_size):
            print(f"提示：当前 {cur_size} 画布偏紧，建议加 --size {rec_size}（或 --size auto）放大图纸后再拆分。")
        if bboxes:
            print("规划一级分区框：")
            for p in plan.get("primary_partitions") or []:
                bb = p.get("bbox")
                if bb:
                    print(f"  [{p['id']}] {p['label']:24s} bbox={bb} ({bb[2]-bb[0]:g}x{bb[3]-bb[1]:g})")
        if args.json:
            with open(args.json, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(plan, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            print(f"已写 {args.json}")
        if args.emit_specs:
            from schir.conn import solve as _solve_conn
            nl = _solve_conn(ir, project.universal)
            pin_to_net: dict[str, str] = {}
            for nn, eps in nl.nets.items():
                for ep in eps:
                    pin_to_net[ep] = nn
            for uidx, eps in enumerate(nl.unnamed):
                if len(eps) < 2:
                    continue
                for ep in eps:
                    pin_to_net[ep] = f"AUTO_N{uidx + 1}"
            os.makedirs(args.emit_specs, exist_ok=True)
            for p in plan.get("primary_partitions") or []:
                members = list(p.get("members") or [])
                p_nets: dict[str, list[str]] = {}
                for ref in members:
                    for part in parts_list_by_ref.get(ref, ()):
                        for pin in part.pins:
                            nn = pin_to_net.get(f"{ref}-{pin.number}", "")
                            if nn:
                                p_nets.setdefault(nn, []).append(f"{ref}.{pin.number}")
                has_multi_unit = any(len(parts_list_by_ref.get(r, ())) > 1 for r in members)
                spec_obj = {
                    "page": args.page,
                    "region": p["label"],
                    "layout_mode": "rebuild" if has_multi_unit else "existing",
                    "components": [
                        ({"ref": r, "template": r} if has_multi_unit else {"ref": r, "existing": True})
                        for r in members
                    ],
                    "nets": {k: sorted(set(v)) for k, v in sorted(p_nets.items())},
                }
                slug = f"{args.page.split('/')[-1]}_{p['id']}"
                out_p = os.path.join(args.emit_specs, f"spec_{slug}.json")
                with open(out_p, "w", encoding="utf-8", newline="\n") as fh:
                    json.dump(spec_obj, fh, ensure_ascii=False, indent=2)
                    fh.write("\n")
                print(f"已导出分区 spec：{out_p}")
        if args.split_apply:
            if not args.yes:
                print("需要 --yes 才会执行一级分区拆框写入", file=sys.stderr)
                return 2
            if plan.get("decision") != "split":
                print(f"当前页规划结论为 {plan.get('decision')}，无需拆框。")
                return 0
            if target_size and target_size != cur_size:
                rres = resize_page_frame(project, args.page, target_size)
                print(
                    f"已自动升级图页图纸：{rres['page']} {rres['old_size']} -> {rres['new_size']}"
                    f"（{rres['width']:g}×{rres['height']:g}）"
                )
                project = Project.open(args.project)
                ir = build_ir(project)
            ops: list[dict] = []
            # 1) 删除旧大框（force=True 保留所有既有器件），2) 删除整页旧导线（防止跨新框残留）；
            # 注意：不在此处删光旧旗标，保留 AGND/VDD_LDO/VCC 等页面专属旗标模板供各分区 schdesign 克隆，
            # 各分区重排时 _flags_to_drop 会自动清理并重放。
            for r in ir.regions:
                if r.page == args.page:
                    ops.append({"op": "remove_region", "region": r.id, "force": True})
            for w in ir.wires:
                if w.page == args.page:
                    ops.append({"op": "delete_wire", "wire": w.id})
            # 3) 清理落在所有新分区框之外（缝隙/旧边界外）的旧旗标，但每种网名全工程至少保底留 1 个作克隆模板
            new_boxes = [
                tuple(float(v) for v in p["bbox"])
                for p in (plan.get("primary_partitions") or [])
                if p.get("bbox")
            ]
            flag_counts: dict[str, int] = {}
            for fl in ir.flags:
                flag_counts[fl.value] = flag_counts.get(fl.value, 0) + 1
            for fl in ir.flags:
                if fl.page != args.page:
                    continue
                in_any = any(
                    bx1 <= fl.x <= bx2 and by1 <= fl.y <= by2
                    for bx1, by1, bx2, by2 in new_boxes
                )
                if not in_any and flag_counts.get(fl.value, 0) > 1:
                    ops.append({"op": "delete_component", "id": fl.primitive_id})
                    flag_counts[fl.value] -= 1
            # 4) 写入规划好的多个不重叠一级分区框
            for p in plan.get("primary_partitions") or []:
                bb = p.get("bbox")
                if bb:
                    ops.append({"op": "add_region", "label": p["label"], "bbox": list(bb)})
            eplan = plan_edits(project, {"page": args.page, "operations": ops})
            if eplan.errors:
                print("拆框计划错误：", file=sys.stderr)
                for e in eplan.errors[:10]:
                    print("  -", e, file=sys.stderr)
                return 1
            cards = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schir", "cards")
            res = apply_edits(Project.open(args.project), eplan, cards, keep_on_error=True)
            print("拆框写入成功" if res.ok else f"拆框写入失败：{getattr(res, 'error', '')}")
            return 0 if res.ok else 1
        return 0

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
                         "schir", "cards")
    res = apply_edits(Project.open(args.project), plan, cards)
    print("写入成功" if res.ok else f"写入失败：{getattr(res, 'error', '')}")
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
