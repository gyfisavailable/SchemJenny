"""SchemJenny 网表驱动设计 CLI（默认 dry-run）

AI 只写 design.json：
{
  "page": "Schematic1/P2",
  "region": "LED Test",
  "components": [
    {"ref": "LED1", "template": "POWER"},
    {"ref": "R101", "template": "R10", "value": "1k"}
  ],
  "nets": {
    "3V3": ["R101.2"],
    "GND": ["LED1.1"],
    "LED1_A": ["LED1.2", "R101.1"]
  }
}

脚本负责：模式识别、分区尺寸检查、器件摆放、wire-first 混合布线、网表复验。
不要求 AI 提供坐标或导线折点。

库器件先走设计阶段：
    python scripts/schlib.py --project <工程.eprj3> --spec design.json --apply
    python scripts/schdesign.py <工程.eprj3> --spec design.resolved.json --apply --yes

`schdesign` 检测到 `library.source == "library"` 时会：
1. 算布局（模板器件 + 库器件统一坐标）；
2. 库器件用 EDA API 放置；
3. 模板器件/功能框走文件写入；
4. 全部器件就位后，再对现有器件布线并复验。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from schir import Project, build_ir
from schir.design import build_design_plan, verify_design
from schir.edit import apply_edits, plan_edits


def _print_plan(design) -> None:
    region_label = design.region.label or design.region.id if design.region else ""
    print(f"工程：{design.project.name}")
    print(f"图页：{design.page}")
    print(f"分区：{region_label}")
    mode_text = {
        "template": "模板（二级分区槽位）",
        "existing": "沿用已存在器件 + 重新布局",
        "script": "脚本求解",
    }.get(design.layout_mode, design.layout_mode)
    print(f"布局路线：{mode_text}")
    print(f"器件：{len(design.components)}")
    for c in design.components:
        print(f"  {c.ref:6s} {c.template:10s} {c.value:12s} rot={c.rotation:g} @({c.x:g},{c.y:g})")
    if design.layout_report:
        print("二级分区模板：")
        for group in design.layout_report:
            print(f"  {group['label']:12s} 模板={group['template']:18s} 方位={group['place']}")
            for slot in group.get("slots") or []:
                if slot.get("x") is None:
                    print(f"    {slot['slot']:14s} -> {slot['ref']}（保持原位，留给人工布局）")
                    continue
                print(f"    {slot['slot']+'#'+str(slot['index']):14s} -> {slot['ref']:6s} "
                      f"@({slot['x']:g},{slot['y']:g}) rot={slot['rotation']:g}"
                      f"{' mirror' if slot.get('mirror') else ''}")
    if design.power_flag_slots:
        print("芯片电源旗标优先占位：")
        for slot in design.power_flag_slots:
            print(f"  {slot['ref']}.{slot['pin']} {slot['net']} @({slot['x']:g},{slot['y']:g})")
    if design.layout_groups:
        print("二级逻辑分区（不画框）：")
        for g in design.layout_groups:
            print(f"  {g['label']:8s} {', '.join(g['members'])}")
    if design.library_placements:
        print("库器件放置：")
        for p in design.library_placements:
            print(f"  {p['ref']:6s} {p.get('name',''):20s} @({p['x']:g},{p['y']:g}) rot={p['rotation']:g}")
    if design.patterns:
        print("模式：" + "、".join(f"{p.kind}({'/'.join(p.parts)})" for p in design.patterns))
    print(f"网络：{len(design.expected_nets)}")
    for net, pins in design.expected_nets.items():
        print(f"  {net:16s} {'、'.join(pins)}")
    print(f"编辑操作：{len(design.edit_spec.get('operations') or [])}")
    if getattr(design, "quality", None):
        q = design.quality
        m = q.get("metrics") or {}
        print(
            f"\n质量评估：评级 {q.get('grade', '?')}"
            f"（交叉={m.get('cross', 0)} 折弯={m.get('bends', 0)} "
            f"网名退化={len(m.get('label_nets') or [])} "
            f"近距平行={m.get('near_parallel', 0)} 短折={m.get('short_jogs', 0)} "
            f"反向出线={m.get('reversed_exits', 0)} 贴脚旗标={m.get('pin_attached_flags', 0)} "
            f"线长={m.get('length', 0):g}）"
        )
        if q.get("hints"):
            print("优化建议：")
            for h in q["hints"]:
                print(f"  · {h}")
    if design.warnings:
        print("\n提示：")
        for w in design.warnings:
            print(f"  · {w}")
    if design.errors:
        print("\n错误：")
        for e in design.errors:
            print(f"  · {e}")


def _apply_one(project, design, args) -> int:
    edit_plan = plan_edits(project, design.edit_spec)
    if not edit_plan.ok:
        print("\n编辑计划失败：", file=sys.stderr)
        for err in edit_plan.errors:
            print(f"  · {err}", file=sys.stderr)
        return 2
    result = apply_edits(project, edit_plan, args.cards, args.bom_mode,
                         keep_on_error=bool(getattr(args, "no_rollback", False)))
    if result.backup:
        print(f"\n备份：{result.backup}")
    if not result.ok:
        print(f"\n设计写入失败{'（已保留现场）' if getattr(args, 'no_rollback', False) else '并已回滚'}：{result.error}", file=sys.stderr)
        for msg in result.fatal:
            print(f"  结构性错误：{msg}", file=sys.stderr)
        return 1
    return 0


def _place_library(args, design) -> int:
    if not design.library_placements:
        return 0
    place = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schplace.py")
    for item in design.library_placements:
        cmd = [
            sys.executable, place,
            "--project", args.project,
            "--page", item["page_name"],
            "--schematic", item["schematic"],
            "--resolved", args.spec,
            "--ref", item["ref"],
            "--designator", item["ref"],
            "--x", f"{item['x']:g}", "--y", f"{item['y']:g}",
            "--rotation", f"{item['rotation']:g}",
            "--apply", "--yes",
        ]
        if item.get("mirror"):
            cmd.append("--mirror")
        if getattr(args, "session", ""):
            cmd.extend(["--session", args.session])
        print(f"放置库器件 {item['ref']} @({item['x']:g},{item['y']:g}) …")
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
        if res.returncode != 0:
            print(res.stdout, file=sys.stderr)
            print(res.stderr, file=sys.stderr)
            return 1
    return 0


def _run_library_design(project, spec, args) -> int:
    layout = build_design_plan(project, spec, route_nets=False)
    layout.warnings = [w for w in layout.warnings if w != "仅布局，未布线"]
    layout.warnings.insert(0, "两阶段：库器件用 EDA API 放置，模板器件文件写入，最后统一布线")
    if not args.quiet:
        _print_plan(layout)
    if not layout.ok:
        return 2
    if not args.apply:
        print("\n这是 dry-run。库器件会先用 EDA API 放置，再写模板器件/布线。")
        return 0
    if not args.yes:
        print("\n拒绝写入：--apply 必须同时给 --yes。", file=sys.stderr)
        return 2

    # 1) 库器件先按布局坐标用 EDA API 放置
    rc = _place_library(args, layout)
    if rc:
        return rc

    # 2) 模板器件和功能框走文件写入
    if layout.edit_spec.get("operations"):
        rc = _apply_one(project, layout, args)
        if rc:
            return rc
    if args.layout_only:
        print(f"\n仅布局完成：{len(layout.components)} 个器件已摆放，未布线。")
        return 0

    # 3) 全部器件已存在，第二遍只布线
    route_spec = {
        "page": spec.get("page"),
        "region": spec.get("region"),
        "components": [{"ref": c.ref, "existing": True} for c in layout.components],
        "nets": spec.get("nets", {}),
        "layout_groups": spec.get("layout_groups") or layout.auto_layout_groups or [],
    }
    after = Project.open(args.project)
    after_ir = build_ir(after)
    route = build_design_plan(after, route_spec, route_nets=True)
    if not route.ok:
        print("\n布线计划失败：", file=sys.stderr)
        for err in route.errors:
            print(f"  · {err}", file=sys.stderr)
        return 2

    # 第二遍布局应与第一遍一致；不一致说明现有器件位置和布线坐标会错位
    for c in route.components:
        actual = after_ir.part_by_ref(c.ref)
        if actual is None:
            print(f"\n布线失败：找不到已放置器件 {c.ref}", file=sys.stderr)
            return 2
        if abs(actual.x - c.x) > 0.1 or abs(actual.y - c.y) > 0.1:
            print(f"\n布线失败：{c.ref} 布局位置 ({c.x:g},{c.y:g}) 与实际 "
                  f"({actual.x:g},{actual.y:g}) 不一致", file=sys.stderr)
            return 2

    rc = _apply_one(after, route, args)
    if rc:
        return rc
    net_errors = verify_design(Project.open(args.project), route.expected_nets)
    if net_errors:
        print("\n网表校验失败：", file=sys.stderr)
        for err in net_errors:
            print(f"  · {err}", file=sys.stderr)
        return 1
    print(f"\n设计完成：{len(layout.components)} 个器件、"
          f"{len(route.expected_nets)} 个网络，网表校验通过。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="SchemJenny 网表驱动设计（默认 dry-run）")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--spec", help="design.json（--templates 时可省略）")
    ap.add_argument("--templates", action="store_true",
                    help="打印二级分区布局模板清单（JSON），供挑选模板与槽位")
    ap.add_argument("--json", help="输出设计计划 JSON")
    ap.add_argument("--apply", action="store_true", help="执行设计（必须同时给 --yes）")
    ap.add_argument("--yes", action="store_true", help="确认写入")
    ap.add_argument("--no-rollback", action="store_true", help="结构校验失败时保留写入现场，不回滚")
    ap.add_argument("--layout-only", action="store_true", help="只摆器件，不布线")
    ap.add_argument("--no-auto-groups", action="store_true",
                    help="关闭纯网表自动推导 layout_groups，强制沿用旧脚本布局")
    ap.add_argument("--dump-groups", default="",
                    help="将自动推导（或当前生效）的 layout_groups 导出为 JSON 文件")
    ap.add_argument("--cards", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                    "schir", "cards"))
    ap.add_argument("--bom-mode", choices=["hand", "smt", "off"], default="hand")
    ap.add_argument("--session", default="", help="EDA session id（库器件放置用）")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if args.templates:
        from schir.templates import template_catalog
        print(json.dumps(template_catalog(), ensure_ascii=False, indent=2))
        return 0
    if not args.spec:
        print("缺少 --spec（或改用 --templates 查看模板清单）", file=sys.stderr)
        return 2
    if not os.path.isfile(args.project):
        print(f"工程不存在：{args.project}", file=sys.stderr)
        return 2
    with open(args.spec, encoding="utf-8") as fh:
        try:
            spec = json.load(fh)
        except json.JSONDecodeError as exc:
            print(f"design 不是合法 JSON：{exc}", file=sys.stderr)
            return 2
    if not isinstance(spec, dict):
        print("design 顶层必须是对象", file=sys.stderr)
        return 2
    if args.no_auto_groups:
        spec["auto_layout"] = False

    project = Project.open(args.project)
    # 多板工程：按 spec 的目标页收窄到同一块板，避免别的板上同号器件（U4）被当成模板
    if spec.get("page") and hasattr(project, "for_page"):
        project = project.for_page(str(spec["page"]))
    uses_library = any(
        isinstance(c, dict) and (c.get("library") or {}).get("source") == "library"
        for c in spec.get("components", [])
    )
    if uses_library:
        return _run_library_design(project, spec, args)
    design = build_design_plan(project, spec, route_nets=not args.layout_only)
    if not args.quiet:
        _print_plan(design)
    if args.dump_groups:
        dumped = design.auto_layout_groups or spec.get("layout_groups") or spec.get("groups") or []
        with open(args.dump_groups, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(dumped, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        print(f"分组模板：{os.path.abspath(args.dump_groups)}")
    if args.json:
        with open(args.json, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({
                "schema": "schemjenny.design_plan/1",
                "layoutOnly": args.layout_only,
                "page": design.page,
                "region": design.region.label or design.region.id if design.region else "",
                "components": [
                    {"ref": c.ref, "template": c.template, "value": c.value,
                     "priority": c.priority, "x": c.x, "y": c.y, "rotation": c.rotation}
                    for c in design.components
                ],
                "nets": design.expected_nets,
                "patterns": [
                    {"kind": p.kind, "parts": p.parts, "anchor": p.anchor}
                    for p in design.patterns
                ],
                "layout_groups": design.layout_groups,
                "auto_layout_groups": design.auto_layout_groups,
                "layout_mode": design.layout_mode,
                "layout_report": design.layout_report,
                "power_flag_slots": design.power_flag_slots,
                "quality": design.quality,
                "edit_spec": design.edit_spec,
                "warnings": design.warnings,
                "errors": design.errors,
                "partition_issues": design.partition_issues,
            }, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        print(f"设计计划：{os.path.abspath(args.json)}")

    if not design.ok:
        return 2
    if not args.apply:
        print("\n这是 dry-run。确认后加 --apply --yes 执行。")
        return 0
    if not args.yes:
        print("\n拒绝写入：--apply 必须同时给 --yes。", file=sys.stderr)
        return 2

    edit_plan = plan_edits(project, design.edit_spec)
    if not edit_plan.ok:
        print("\n编辑计划失败：", file=sys.stderr)
        for err in edit_plan.errors:
            print(f"  · {err}", file=sys.stderr)
        return 2

    result = apply_edits(project, edit_plan, args.cards, args.bom_mode,
                         keep_on_error=bool(getattr(args, "no_rollback", False)))
    if result.backup:
        print(f"\n备份：{result.backup}")
    if not result.ok:
        print(f"\n设计写入失败{'（已保留现场）' if getattr(args, 'no_rollback', False) else '并已回滚'}：{result.error}", file=sys.stderr)
        for msg in result.fatal:
            print(f"  结构性错误：{msg}", file=sys.stderr)
        return 1

    if args.layout_only:
        print(f"\n仅布局完成：{len(design.components)} 个器件已摆放，未布线。")
        return 0

    _verify_proj = Project.open(args.project)
    if design.page and hasattr(_verify_proj, "for_page"):
        _verify_proj = _verify_proj.for_page(design.page)
    net_errors = verify_design(_verify_proj, design.expected_nets)
    if net_errors:
        print("\n网表校验失败，已尝试回滚：", file=sys.stderr)
        for err in net_errors:
            print(f"  · {err}", file=sys.stderr)
        page = next((p for p in Project.open(args.project).pages if p.key == design.page), None)
        if result.backup and page and os.path.exists(result.backup) and not getattr(args, "no_rollback", False):
            shutil.copy2(result.backup, page.path)
        return 1

    if result.new_issues:
        print("\n设计后新增问题（允许设计进行中）：")
        for msg in result.new_issues:
            print(f"  · {msg}")
    print(f"\n设计完成：{len(design.components)} 个器件、{len(design.expected_nets)} 个网络，网表校验通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
