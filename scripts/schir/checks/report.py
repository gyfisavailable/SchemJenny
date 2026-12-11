"""检查报告输出：JSON（机器可读）与 Markdown（人读）"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any, Iterable

from ..conn import Netlist
from ..ir import SchematicIR, region_size_for_pins
from .l0 import SEVERITY_ORDER, Issue

SEVERITY_LABEL = {"error": "错误", "warning": "警告", "info": "提示"}


def summarize(issues: Iterable[Issue]) -> dict[str, int]:
    c = Counter(i.severity for i in issues)
    return {
        "error": c.get("error", 0),
        "warning": c.get("warning", 0),
        "info": c.get("info", 0),
        "total": sum(c.values()),
    }


def _region_entry(ir: SchematicIR, region) -> dict[str, Any]:
    parts = [p for p in ir.real_parts if p.region_id == region.id]
    pins = sum(len(p.pins) for p in parts)
    if pins:
        tier, width, height = region_size_for_pins(pins)
        suggested = {"suggestedTier": tier, "suggestedSize": [width, height]}
    else:
        suggested = {"suggestedTier": "", "suggestedSize": []}
    return {
        **region.to_dict(),
        "partCount": len(parts),
        "parts": [p.ref for p in parts],
        "pinCount": pins,
        **suggested,
    }


def to_dict(issues: list[Issue], project, ir: SchematicIR, netlist: Netlist) -> dict[str, Any]:
    return {
        "tool": "SchemJenny",
        "version": getattr(__import__("schir"), "__version__", ""),
        "project": {
            "name": project.name,
            "pages": [p.key for p in project.pages],
        },
        "stats": ir.stats,
        "regions": [_region_entry(ir, region) for region in ir.regions],
        "netlist": {
            "named_nets": netlist.net_count,
            "unnamed_groups": len(netlist.unnamed),
            "conflicts": len(netlist.conflicts),
            "floating_pins": len(netlist.floating),
            "floating_nc": len(netlist.floating_nc),
        },
        "summary": summarize(issues),
        "issues": [i.to_dict() for i in issues],
    }


def to_markdown(
    issues: list[Issue],
    project,
    ir: SchematicIR,
    netlist: Netlist,
    ai_accepted: list | None = None,
    ai_rejected: list | None = None,
) -> str:
    s = summarize(issues)
    ai_accepted = ai_accepted or []
    ai_rejected = ai_rejected or []
    lines: list[str] = []
    lines.append(f"# SchemJenny 体检报告 · {project.name}")
    lines.append("")
    lines.append(f"- 图页：{'、'.join(p.key for p in project.pages)}")
    lines.append(
        f"- 器件：{ir.stats.get('parts_real', 0)} 个（另有电源旗标 {ir.stats.get('parts_flag', 0)}、"
        f"图框 {ir.stats.get('parts_sheet', 0)}）"
    )
    lines.append(
        f"- 图元：导线 {ir.stats.get('wires', 0)} 根 / 线段 {ir.stats.get('segments', 0)} 段 / "
        f"引脚 {ir.stats.get('pins', 0)} 个"
    )
    lines.append(
        f"- 网络：有名 {netlist.net_count} 条，无名 {len(netlist.unnamed)} 组"
    )
    if ir.regions:
        lines.append(f"- 功能分区：{len(ir.regions)} 个")
    lines.append("")
    head = f"## 结论：脚本 错误 {s['error']} · 警告 {s['warning']} · 提示 {s['info']}"
    if ai_accepted:
        head += f" ｜ AI 补充 {len(ai_accepted)} 条"
    lines.append(head)
    lines.append("")
    if ai_rejected:
        lines.append(
            f"> AI 另有 {len(ai_rejected)} 条结论未通过锚点校验，已丢弃（明细见附录）。"
        )
        lines.append("")

    if ir.regions:
        lines.append("## 功能分区")
        lines.append("")
        lines.append("| 区域 | 范围 | 器件 | 引脚 | 建议 |")
        lines.append("|---|---|---|---|---|")
        for idx, region in enumerate(ir.regions, start=1):
            label = region.label or f"未命名区域 {idx}"
            entry = _region_entry(ir, region)
            bbox = f"({region.x1:g},{region.y1:g})–({region.x2:g},{region.y2:g})"
            if entry["suggestedTier"]:
                suggest = (
                    f"{entry['suggestedTier']} "
                    f"{entry['suggestedSize'][0]:g}×{entry['suggestedSize'][1]:g}"
                )
            else:
                suggest = "—"
            lines.append(
                f"| {label} | {bbox} | {entry['partCount']} | {entry['pinCount']} | {suggest} |"
            )
        lines.append("")

    if not issues and not ai_accepted:
        lines.append("未发现问题。")
        return "\n".join(lines)

    if issues:
        by_rule = Counter(i.rule for i in issues)
        lines.append("### 脚本规则命中")
        lines.append("")
        lines.append("| 规则 | 数量 |")
        lines.append("|---|---|")
        for rule, n in sorted(by_rule.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"| `{rule}` | {n} |")
        lines.append("")

    for sev in ("error", "warning", "info"):
        group = [i for i in issues if i.severity == sev]
        if not group:
            continue
        lines.append(f"## 脚本 · {SEVERITY_LABEL[sev]}（{len(group)}）")
        lines.append("")
        for i in group:
            where = f"`{i.page}`" if i.page else ""
            region = ""
            ref = (i.subject or {}).get("ref")
            if ref:
                part = ir.part_by_ref(str(ref))
                if part and part.region_label:
                    region = f" · {part.region_label}"
            loc = ""
            if i.location.get("xy"):
                xy = i.location["xy"]
                loc = f" @ ({xy[0]}, {xy[1]})"
            lines.append(f"### `{i.rule}` {where}{region}{loc}")
            lines.append("")
            lines.append(f"- **问题**：{i.message}")
            if i.fix:
                lines.append(f"- **建议**：{i.fix}")
            if i.location.get("primitiveId"):
                lines.append(f"- **图元**：`{i.location['primitiveId']}`")
            if i.subject.get("ref"):
                subj = f"{i.subject['ref']}"
                if i.subject.get("pin"):
                    subj += f".{i.subject['pin']}"
                lines.append(f"- **对象**：{subj}")
            if i.evidence:
                ev = json.dumps(i.evidence, ensure_ascii=False)
                if len(ev) > 300:
                    ev = ev[:300] + "…"
                lines.append(f"- **证据**：`{ev}`")
            lines.append("")

    if ai_accepted:
        lines.append(f"## AI 语义审查（{len(ai_accepted)}，需人工确认）")
        lines.append("")
        for v in ai_accepted:
            f = v.finding
            refs = "、".join(v.resolved.get("parts", {}).keys()) or "—"
            nets = "、".join(v.resolved.get("nets", {}).keys()) or "—"
            lines.append(f"### `{f.get('rule')}` {f.get('title', '')}")
            lines.append("")
            if f.get("reason"):
                lines.append(f"- **理由**：{f['reason']}")
            if f.get("fix"):
                lines.append(f"- **建议**：{f['fix']}")
            lines.append(f"- **涉及器件**：{refs}")
            lines.append(f"- **涉及网络**：{nets}")
            lines.append(f"- **来源**：AI 推理（启发式，非确定性规则）")
            lines.append("")

    if ai_rejected:
        lines.append("## 附录 · 未通过锚点校验的 AI 结论")
        lines.append("")
        lines.append("| 结论 | 状态 | 原因 |")
        lines.append("|---|---|---|")
        for v in ai_rejected:
            title = str(v.finding.get("title") or v.finding.get("raw") or "")[:40]
            lines.append(f"| {title} | {v.status} | {'；'.join(v.problems)} |")
        lines.append("")
    return "\n".join(lines)


def write_json(path: str, data: dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)


def write_text(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
