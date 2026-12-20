"""SchemJenny 体检 CLI（只读，不修改任何文件）

用法：
    python scripts/schcheck.py <工程.eprj3> [--json 报告.json] [--md 报告.md] [--strict]

退出码：
    0  无 error
    1  存在 error（--strict 时连 warning 也算）
    2  参数或读取错误
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from schir import Project, build_ir, region_size_for_pins, solve
from schir.anchor import AnchorIndex, verify_findings
from schir.cards import build_skeleton, load_cards, validate_card
from schir.checks import run_l0, run_l1, summarize, to_dict, to_markdown
from schir.checks.l2 import run_l2
from schir.checks.report import write_json, write_text
from schir.packet import build_packet


def _check_cards_only(cards_dir: str) -> int:
    """只校验知识卡目录，不读工程。

    给「另一个 agent 建卡」这个场景用：它填完卡后能立刻自检，
    不必先去跑一遍体检才发现条款写错。

    检查三件事：

    1. **结构合法性**（`validate_card`）：字段类型、kind 是否认识、必填参数在不在。
    2. **残留 TBD**：`min`/`expect`/`direction` 还是 ``TBD`` 说明结论没填。
       `validate_card` 把 TBD 当合法占位符，但**标了 reviewed 却留着 TBD** 是矛盾状态。
    3. **来源与置信度**：`confidence: high` 必须有 sources —— 规范里的第一条原则。
    """
    cards = load_cards(cards_dir)
    if not cards:
        print(f"知识卡目录为空或不存在：{os.path.abspath(cards_dir)}", file=sys.stderr)
        return 2

    problems = 0
    for card in cards:
        name = card.part or "(无 part)"
        issues = list(validate_card(card))

        # 残留 TBD
        todos: list[str] = []
        for idx, req in enumerate(card.requirements):
            for key in ("min", "expect", "direction"):
                if str((req or {}).get(key) or "").strip().upper() == "TBD":
                    todos.append(f"requirements[{idx}].{key} 仍是 TBD")
        for pin, info in (card.pins or {}).items():
            if str((info or {}).get("function") or "").strip().upper() == "TBD" \
                    or str((info or {}).get("active") or "").strip().upper() == "TBD":
                todos.append(f"pins[{pin}] 仍有 TBD")

        if card.reviewed and todos:
            issues.append(
                "已标 reviewed=true 但仍有 TBD：" + "；".join(todos[:3])
                + ("…" if len(todos) > 3 else "")
            )
        if card.confidence == "high" and not card.sources:
            issues.append("confidence=high 但没有 sources（规范第 1 条：没有来源不写 high）")

        if issues:
            problems += len(issues)
            print(f"✗ {name}  ({os.path.basename(card.path or '')})")
            for msg in issues:
                print(f"    · {msg}")
        else:
            extra = f"，另有 {len(todos)} 处 TBD（未标 reviewed，可接受）" if todos else ""
            print(f"✓ {name}  {card.confidence}"
                  f"{'，已复核' if card.reviewed else '，草稿'}{extra}")

    print()
    if problems:
        print(f"共 {len(cards)} 张卡，发现 {problems} 个问题。")
        return 1
    print(f"共 {len(cards)} 张卡，全部通过。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="SchemJenny 原理图体检（只读）")
    ap.add_argument("project", nargs="?", help="工程索引 .eprj3（--check-cards 时可省略）")
    ap.add_argument("--json", help="输出 JSON 报告路径")
    ap.add_argument("--md", help="输出 Markdown 报告路径")
    ap.add_argument("--packet", help="导出 AI 审查包（JSON）后退出")
    ap.add_argument("--ai-findings", help="合并 AI 结论（JSON），先做锚点校验")
    ap.add_argument("--strict", action="store_true", help="warning 也视为失败")
    ap.add_argument("--quiet", action="store_true", help="不打印明细")
    ap.add_argument("--l0-only", action="store_true", help="只跑 L0 结构规则，跳过 L1/L2")
    ap.add_argument("--bom-mode", choices=["hand", "smt", "off"], default="hand",
                    help="标注值与料号不符的判定口径：hand=手工焊接(提示) / smt=贴片(警告) / off=不查")
    ap.add_argument("--cards", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                    "schir", "cards"),
                    help="知识卡目录（默认 scripts/schir/cards）")
    ap.add_argument("--list-missing", action="store_true",
                    help="只列出没有知识卡的芯片，并给出骨架（供 Agent 读手册填写）")
    ap.add_argument("--regions", action="store_true",
                    help="只列出功能分区（RECT 方框）及其中的器件")
    ap.add_argument("--check-cards", action="store_true",
                    help="只校验知识卡本身（结构/条款/残留 TBD），不读工程")
    ap.add_argument("--board", help="只检查某块板（板标题或 uuid；多板工程用）")
    ap.add_argument("--waivers", help="『设计意图』豁免 JSON：命中的悬空引脚 error 降级为 warning")
    ap.add_argument("--waiver-draft", dest="waiver_draft", metavar="OUT",
                    help="导出可 AI 审查的 error 候选（悬空引脚等）为 waivers 草稿 JSON")
    args = ap.parse_args()

    if args.check_cards:
        return _check_cards_only(args.cards)

    if not os.path.isfile(args.project):
        print(f"工程不存在：{args.project}", file=sys.stderr)
        return 2

    project = Project.open(args.project)
    if args.board:
        try:
            project = project.restrict(board=args.board)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    ir = build_ir(project)
    netlist = solve(ir)
    issues = run_l0(ir, netlist)
    missing: list[dict] = []
    if not args.l0_only:
        issues = issues + run_l1(ir, netlist, bom_mode=args.bom_mode)
        cards = load_cards(args.cards)
        l2_issues, missing = run_l2(ir, netlist, cards)
        # 有知识卡覆盖的控制脚，以 L2（手册结论）为准，去掉 L1 的同一条启发式结论
        covered = {
            (i.subject.get("ref"), i.subject.get("pin"))
            for i in l2_issues if i.rule == "L2.CONTROL_LEVEL"
        }
        if covered:
            issues = [
                i for i in issues
                if not (i.rule == "L1.CONTROL_PIN_HELD_OFF"
                        and (i.subject.get("ref"), i.subject.get("pin")) in covered)
            ]
        issues = issues + l2_issues
    if args.waiver_draft:
        from schir.waivers import draft_waivers
        _draft = draft_waivers(issues)
        try:
            write_json(args.waiver_draft, _draft)
        except OSError as exc:
            print(f"waiver 草稿写入失败：{args.waiver_draft}：{exc}", file=sys.stderr)
            return 2
        print(f"AI 审查草稿：{os.path.abspath(args.waiver_draft)}"
              f"（{_draft['count']} 组 / {len(_draft['candidates'])} 条候选）")
        print("  → AI 逐条填 reason / confidence 后，用 --waivers 应用降级")
    if args.waivers:
        from schir.waivers import apply_waivers, load_waivers
        try:
            _waivers = load_waivers(args.waivers)
        except (OSError, ValueError) as exc:
            print(f"waivers 文件读取失败：{args.waivers}：{exc}", file=sys.stderr)
            return 2
        issues, _applied = apply_waivers(issues, _waivers)
        if _applied:
            print(f"已按豁免降级 {len(_applied)} 条（AI 判定设计悬空：error→warning）")
    s = summarize(issues)

    # ---- 只列功能分区 ----
    if args.regions:
        print(f"工程：{project.name}")
        print(f"功能分区：{len(ir.regions)} 个")
        for idx, region in enumerate(ir.regions, start=1):
            parts = [p.ref for p in ir.real_parts if p.region_id == region.id]
            pins = sum(len(p.pins) for p in ir.real_parts if p.region_id == region.id)
            label = region.label or "（未命名区域）"
            print(f"\n  [{idx}] {label}")
            print(f"      范围：({region.x1:g},{region.y1:g}) - ({region.x2:g},{region.y2:g})")
            if pins:
                tier, tw, th = region_size_for_pins(pins)
                print(f"      器件 {len(parts)}，引脚 {pins}，建议 {tier}（{tw:g}×{th:g}）")
            else:
                print(f"      器件 {len(parts)}，引脚 0（空分区，不推断档位）")
            print(f"      器件：{'、'.join(parts) or '—'}")
        if not ir.regions:
            print("未发现 RECT 功能分区。")
        return 0

    # ---- 只列缺卡清单 ----
    if args.list_missing:
        print(f"知识卡目录：{os.path.abspath(args.cards)}（已加载 {len(load_cards(args.cards))} 张）")
        if not missing:
            print("所有 IC 都有知识卡。")
            return 0
        print(f"缺少知识卡的芯片 {len(missing)} 颗：")
        for m in missing:
            print(f"  · {m['part'] or '(料号空)'}  [{m['ref']}]  厂商={m['manufacturer'] or '-'}")
            if m["datasheet"]:
                print(f"    手册：{m['datasheet']}")
        out = os.path.join(os.path.dirname(os.path.abspath(args.project)), "cards_draft.json")
        drafts = [
            build_skeleton(m["part"], m["pinNames"], m["manufacturer"], m["datasheet"])
            for m in missing
        ]
        write_json(out, drafts)
        print(f"\n骨架已生成：{os.path.abspath(out)}")
        print("下一步：按手册把 TBD 填掉，复核后 reviewed=true，放入知识卡目录。")
        return 0
    script_dicts = [i.to_dict() for i in issues]

    # ---- 只导出审查包 ----
    if args.packet:
        packet = build_packet(ir, netlist, script_dicts)
        write_json(args.packet, packet)
        print(f"审查包已导出：{os.path.abspath(args.packet)}")
        print(f"预算：{packet['budget']['used']} / {packet['budget']['limit']} 字符"
              f"{'（已降级）' if packet['budget'].get('degraded') else ''}")
        print(f"白名单：{len(packet['anchor_vocabulary']['refs'])} 位号 / "
              f"{len(packet['anchor_vocabulary']['nets'])} 网名")
        return 0

    # ---- AI 结论：锚点校验 ----
    ai_accepted: list = []
    ai_rejected: list = []
    ai_summary: dict = {}
    if args.ai_findings:
        if not os.path.isfile(args.ai_findings):
            print(f"AI 结论文件不存在：{args.ai_findings}", file=sys.stderr)
            return 2
        with open(args.ai_findings, encoding="utf-8") as fh:
            raw = json.load(fh)
        index = AnchorIndex.from_design(ir, netlist)
        ai_accepted, ai_rejected, ai_summary = verify_findings(raw, index, script_dicts)

    print(f"工程：{project.name}")
    print(f"图页：{'、'.join(p.key for p in project.pages)}")
    print(f"器件：{ir.stats['parts_real']} 真器件 / {ir.stats['parts_flag']} 旗标 / "
          f"{ir.stats['parts_sheet']} 图框")
    print(f"图元：{ir.stats['wires']} 导线 / {ir.stats['segments']} 线段 / {ir.stats['pins']} 引脚")
    if ir.regions:
        labels = "、".join(r.label or "未命名" for r in ir.regions)
        print(f"分区：{len(ir.regions)} 个（{labels}）")
    print(f"网络：{netlist.net_count} 有名 + {len(netlist.unnamed)} 无名")
    print(f"结论：错误 {s['error']} · 警告 {s['warning']} · 提示 {s['info']}")
    if ai_summary:
        print(f"AI 结论：采纳 {ai_summary.get('accepted', 0)} · "
              f"丢弃 {ai_summary.get('rejected', 0)} · 重复 {ai_summary.get('duplicate', 0)}")

    if not args.quiet:
        for sev in ("error", "warning", "info"):
            group = [i for i in issues if i.severity == sev]
            if not group:
                continue
            print(f"\n[{sev.upper()}] {len(group)} 条")
            for i in group[:15]:
                loc = ""
                if i.location.get("xy"):
                    xy = i.location["xy"]
                    loc = f" @({xy[0]},{xy[1]})"
                print(f"  · {i.rule}{loc}  {i.message}")
            if len(group) > 15:
                print(f"  … 其余 {len(group) - 15} 条见报告文件")
        if ai_accepted:
            print(f"\n[AI] {len(ai_accepted)} 条（需人工确认）")
            for v in ai_accepted:
                f = v.finding
                print(f"  · {f.get('rule')}  {f.get('title')}")
                print(f"      {f.get('reason', '')[:110]}")
        if ai_rejected:
            print(f"\n[AI 已丢弃] {len(ai_rejected)} 条")
            for v in ai_rejected[:5]:
                print(f"  · {str(v.finding.get('title'))[:50]} → {'；'.join(v.problems)}")

    if args.json:
        data = to_dict(issues, project, ir, netlist)
        if ai_summary:
            data["ai"] = {
                "summary": ai_summary,
                "accepted": [
                    {"finding": v.finding, "resolved": v.resolved} for v in ai_accepted
                ],
                "rejected": [
                    {"finding": v.finding, "status": v.status, "problems": v.problems}
                    for v in ai_rejected
                ],
            }
        write_json(args.json, data)
        print(f"\nJSON 报告：{os.path.abspath(args.json)}")
    if args.md:
        write_text(args.md, to_markdown(issues, project, ir, netlist, ai_accepted, ai_rejected))
        print(f"Markdown 报告：{os.path.abspath(args.md)}")

    if s["error"]:
        return 1
    if args.strict and s["warning"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
