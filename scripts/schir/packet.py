"""SchemJenny — 审查包（Review Packet）

**AI 不读原始文件，读审查包。** 理由有三：

1. 输入有界：一块 500 器件的板子，`.esch2` 有几十万行，直接喂给模型既贵又不可靠。
2. 词汇受控：包内显式给出 `anchor_vocabulary`（允许引用的位号与网名），
   模型只能在这份白名单里说话，从源头压掉"编造一个不存在的 U9"。
3. 事实预加工：引脚角色、器件类型、网络成员都已经算好，
   模型不需要从几何坐标去猜"这个脚是不是 VDD"。

分层预算：先给骨架（器件 + 网络名与引脚数），预算够再补细节（引脚角色、属性）。
超预算就降级而不是截断成半截 JSON——**宁可少给，不可给错**。
"""

from __future__ import annotations

from typing import Any

from .conn import Netlist
from .ir import SchematicIR, region_size_for_pins
from .semantics import PartSemantics, analyze

SCHEMA = "schemjenny.review_packet/1"

# 默认预算（字符数）。中文约 1 字符≈0.6 token，6 万字符 ≈ 2 万 token。
DEFAULT_BUDGET = 60_000

from .semantics import net_kind as _net_kind


def _fmt_value(sem: PartSemantics) -> str:
    v = sem.value
    if not v.ok:
        return sem.value.raw or ""
    si = v.si or 0.0
    if v.kind == "capacitance":
        for unit, scale in (("uF", 1e-6), ("nF", 1e-9), ("pF", 1e-12)):
            if si >= scale * 0.999:
                return f"{si / scale:g}{unit}"
    if v.kind == "resistance":
        if si >= 1e6:
            return f"{si / 1e6:g}M"
        if si >= 1e3:
            return f"{si / 1e3:g}k"
        return f"{si:g}R"
    if v.kind == "inductance":
        return f"{si / 1e-6:g}uH"
    if v.kind == "frequency":
        if si >= 1e6:
            return f"{si / 1e6:g}MHz"
        return f"{si / 1e3:g}kHz"
    return sem.value.raw


# ---------------------------------------------------------------------------
# 构建
# ---------------------------------------------------------------------------

def build_packet(
    ir: SchematicIR,
    netlist: Netlist,
    script_findings: list[dict[str, Any]] | None = None,
    budget: int = DEFAULT_BUDGET,
) -> dict[str, Any]:
    sem = analyze(ir)
    part_by_ref: dict[str, Any] = {}
    for part in ir.parts:
        if not part.is_real:
            continue
        key = part.ref or part.primitive_id
        part_by_ref[key] = part

    # ---- 网络：先按引脚数排序，电源/地优先保留明细 ----
    nets_sorted = sorted(netlist.nets.items(), key=lambda kv: (-len(kv[1]), kv[0]))

    parts_out: list[dict[str, Any]] = []
    for key, part in part_by_ref.items():
        s = sem.get(key)
        item: dict[str, Any] = {
            "ref": part.ref,
            "kind": s.kind if s else "unknown",
            "value": _fmt_value(s) if s else part.value,
            "page": part.page,
            "pinCount": len(part.pins),
            "region": part.region_label or part.region_id or "",
        }
        parts_out.append(item)

    regions_out: list[dict[str, Any]] = []
    for region in ir.regions:
        parts = [p for p in ir.parts if p.is_real and p.region_id == region.id]
        pins = sum(len(p.pins) for p in parts)
        if pins:
            tier, width, height = region_size_for_pins(pins)
            suggested = {"suggestedTier": tier, "suggestedSize": [width, height]}
        else:
            suggested = {"suggestedTier": "", "suggestedSize": []}
        regions_out.append({
            **region.to_dict(),
            "partCount": len(parts),
            "parts": [p.ref for p in parts],
            "pinCount": pins,
            **suggested,
        })

    nets_out: list[dict[str, Any]] = [
        {"name": name, "kind": _net_kind(name), "pinCount": len(pins)}
        for name, pins in nets_sorted
    ]

    packet: dict[str, Any] = {
        "schema": SCHEMA,
        "project": {
            "name": ir.project.name,
            "pages": [p.key for p in ir.project.pages],
        },
        "stats": {
            "parts": len(part_by_ref),
            "nets": netlist.net_count,
            "unnamedNets": len(netlist.unnamed),
            "floatingPins": len(netlist.floating),
            "wires": ir.stats.get("wires", 0),
            "regions": len(ir.regions),
        },
        "regions": regions_out,
        "parts": parts_out,
        "nets": nets_out,
        "script_findings": script_findings or [],
        "anchor_vocabulary": {
            "refs": sorted(part_by_ref),
            "nets": sorted(netlist.nets),
        },
    }

    # ---- 预算控制：先补细节，超了再从骨架里砍 ----
    def size() -> int:
        return len(str(packet))

    # 第 1 级：引脚角色（IC 优先）
    for item in sorted(parts_out, key=lambda x: 0 if x["kind"] == "ic" else 1):
        if size() > budget * 0.75:
            break
        key = item["ref"] or ""
        s = sem.get(key)
        part = part_by_ref.get(key)
        if not s or not part:
            continue
        roles: dict[str, list[str]] = {}
        for pin in part.pins:
            role = s.roles.get(pin.number, "OTHER")
            if role in ("OTHER",):
                continue
            roles.setdefault(role, []).append(pin.number)
        if roles:
            item["roles"] = roles

    # 第 2 级：网络成员明细（电源/地优先，最多前 40 条）
    if size() < budget * 0.85:
        for entry in nets_out[:40]:
            if size() > budget * 0.95:
                break
            entry["pins"] = netlist.nets[entry["name"]][:24]

    # 第 3 级：器件属性（只给有意义的几个键）
    if size() < budget * 0.9:
        for item in parts_out:
            if size() > budget * 0.98:
                break
            part = part_by_ref.get(item["ref"] or "")
            if not part:
                continue
            props = {
                k: part.prop(k)
                for k in ("LCSC Part Name", "Manufacturer Part", "Supplier Footprint")
                if part.prop(k)
            }
            if props:
                item["props"] = props

    # ---- 降级：如果骨架本身就超预算，逐级砍（白名单始终保留完整）----
    truncated = False
    if size() > budget:
        truncated = True
        # ① 去掉所有 props
        for item in parts_out:
            item.pop("props", None)
    if size() > budget:
        # ② 去掉网络成员明细
        for entry in nets_out:
            entry.pop("pins", None)
    if size() > budget:
        # ③ 去掉引脚角色
        for item in parts_out:
            item.pop("roles", None)
    if size() > budget:
        # ④ 去掉器件的 page / pinCount（保留 ref/kind/value 三要素）
        for item in parts_out:
            item.pop("page", None)
            item.pop("pinCount", None)
    if size() > budget:
        # ⑤ 网络只留"电源/地 + 引脚数最多"的前 N 条
        keep = [n for n in nets_out if n["kind"] in ("power", "ground")]
        keep += [n for n in nets_out if n not in keep][: max(0, 60 - len(keep))]
        packet["nets"] = nets_out = keep
    if size() > budget:
        # ⑥ 器件只留前 N 条（白名单仍是全量，模型仍可引用未列出的位号）
        packet["parts"] = parts_out = parts_out[:120]

    packet["budget"] = {
        "limit": budget,
        "used": size(),
        "truncated": truncated or size() > budget,
        "degraded": truncated,
    }
    packet["instructions"] = (
        "你是硬件原理图审查员。请只依据本包内的事实作答，"
        "**只能引用 anchor_vocabulary 中列出的位号与网名**；"
        "不得引用未列出的对象，不得臆测未提供的信息。"
        "每条结论必须给出 anchors（至少一个 ref 或 net），否则会被丢弃。"
        "不要重复 script_findings 里已列出的问题。"
        "parts[].region 与 regions[] 给出功能分区，可用来判断同一功能块内的设计意图。"
    )
    return packet


def to_json(packet: dict[str, Any]) -> str:
    import json

    return json.dumps(packet, ensure_ascii=False, indent=1)
