"""自动一级分区：原理图没有手画 RECT 框时，按功能把器件分组。

一级分区在本工具里是「图页上可见的大功能块」（RECT + TEXT）。有些原理图
没有人工框，这时先做**功能推断**：

1. 用 ``patterns.detect_patterns`` 找到功能种子：主控（脚最多的 U/IC）、
   时钟（晶振 + 负载电容）、电源转换（稳压器）、指示灯（LED 支路）、
   接口（排针/连接器）；
2. 剩下的器件按**非电源信号网**归属到共享网络最多的功能块；
   去耦电容优先跟着它所在电源网的功能块（否则跟主控核心）；
3. 都不沾边的留在「其他」；
4. 每个分区算包围盒（全部引脚外扩 PAD）。

注意：这是**语义分组**。原图器件如果按别的规则摆过（比如 P1 上功能块
是混排的），各分区的几何包围盒会互相重叠——这时不能直接写成 RECT 框，
要么先按分区重排，要么人工确认。``overlapping_pairs`` 会把这些列出来。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import build_ir
from .conn import solve
from .geom import abs_rect, body_bbox
from .patterns import detect_patterns, is_power

PAD = 18.0

#: 归属时的优先级（数字越小越优先）：核心 > 电源 > 时钟 > LED > 接口
_PRIORITY = {"MCU_CORE": 0, "REGULATOR": 1, "CLOCK": 2, "LED": 3, "HEADER": 4,
             "MISC": 9}

_LABEL = {
    "MCU_CORE": "主控核心",
    "CLOCK": "时钟电路",
    "REGULATOR": "电源转换",
    "LED": "指示灯",
    "HEADER": "接口",
    "MISC": "其他",
}


@dataclass
class InferredPartition:
    kind: str
    label: str
    refs: list[str] = field(default_factory=list)
    bbox: tuple[float, float, float, float] | None = None
    confidence: float = 0.8
    evidence: list[str] = field(default_factory=list)
    merged_from: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label,
            "refs": self.refs,
            "bbox": list(self.bbox) if self.bbox else None,
            "confidence": self.confidence,
            "evidence": self.evidence,
            "merged_from": self.merged_from,
        }


def _split_pin(item: str) -> tuple[str, str] | None:
    if "." in item:
        ref, num = item.split(".", 1)
        return ref, num
    if "-" in item:
        ref, num = item.rsplit("-", 1)
        return ref, num
    return None


def _pin_net_map(nets: dict[str, list[str]]) -> dict[tuple[str, str], str]:
    out: dict[tuple[str, str], str] = {}
    for net, pins in nets.items():
        for item in pins:
            sp = _split_pin(item)
            if sp:
                out[sp] = net
    return out


def _part_box(part, pad: float = PAD) -> tuple[float, float, float, float]:
    xs = [float(p.x) for p in part.pins] or [part.x]
    ys = [float(p.y) for p in part.pins] or [part.y]
    bb = body_bbox(part, part.rotation, part.mirror)
    if bb is not None:
        bx = abs_rect(bb, part.x, part.y)
        xs += [bx[0], bx[2]]
        ys += [bx[1], bx[3]]
    return (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)


def _union_box(boxes):
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _boxes_overlap(a, b) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _pins_of_block(blk: InferredPartition, by_ref, pin_net) -> set[str]:
    out: set[str] = set()
    for ref in blk.refs:
        part = by_ref.get(ref)
        if part is None:
            continue
        for pin in part.pins:
            net = pin_net.get((ref, pin.number))
            if net:
                out.add(net)
    return out


def infer_partitions(project, page: str, pad: float = PAD) -> list[InferredPartition]:
    # 多板工程：单页分析只在它所属的板内算网表，避免跨板同名网/位号合并
    project = project.for_page(page) if hasattr(project, "for_page") else project
    ir = build_ir(project)
    parts = [p for p in ir.parts if p.page == page and p.is_real]
    if not parts:
        return []
    by_ref = {p.ref: p for p in parts}

    nl = solve(ir)
    nets: dict[str, list[str]] = dict(nl.nets)
    for idx, pins in enumerate(nl.unnamed):
        nets[f"__unnamed_{idx}"] = pins
    pin_net = _pin_net_map(nets)
    pats = detect_patterns(parts, nets)

    blocks: dict[str, InferredPartition] = {}
    claimed: dict[str, str] = {}

    def add(kind: str, refs: list[str], evidence: str, conf: float = 0.85):
        refs = [r for r in refs if r in by_ref and r not in claimed]
        if not refs:
            return
        blk = blocks.get(kind)
        if blk is None:
            blk = InferredPartition(kind=kind, label=_LABEL[kind],
                                    confidence=conf, evidence=[evidence])
            blocks[kind] = blk
        for r in refs:
            if r not in blk.refs:
                blk.refs.append(r)
            claimed.setdefault(r, kind)

    # --- 1) 主控核心：U/IC 前缀里引脚最多的（≥8 脚）
    u_like = [p for p in parts
              if p.ref.upper().startswith(("U", "IC")) and len(p.pins) >= 8]
    if u_like:
        anchor = max(u_like, key=lambda p: len(p.pins))
        add("MCU_CORE", [anchor.ref],
            f"最大器件 {anchor.ref}（{len(anchor.pins)} 脚）", 0.95)

    # --- 2) 模式种子
    for pat in pats:
        if pat.kind == "crystal":
            add("CLOCK", list(pat.parts), "晶振 + 负载电容", 0.95)
        elif pat.kind == "regulator":
            add("REGULATOR", list(pat.parts), "稳压/升压器件", 0.9)
        elif pat.kind == "led_branch":
            add("LED", list(pat.parts), "LED + 限流电阻", 0.9)
        elif pat.kind == "header":
            add("HEADER", list(pat.parts), "排针/连接器", 0.9)

    # --- 3) 剩余器件按信号网归属
    #   去耦电容（跨电源/GND）：优先跟它那条非 GND 电源网碰到的唯一功能块
    dec = {r for pat in pats if pat.kind == "decoupling" for r in pat.parts}
    pending = [p for p in parts if p.ref not in claimed]
    # 先处理有信号网连接的，后处理纯去耦
    pending.sort(key=lambda p: (p.ref in dec, -len(p.pins)))

    for part in pending:
        block_nets = {k: _pins_of_block(b, by_ref, pin_net)
                      for k, b in blocks.items()}
        own = {pin_net.get((part.ref, pin.number)) for pin in part.pins}
        own = {n for n in own if n and not is_power(n)}
        best: tuple[int, int, str] | None = None
        for kind, bnets in block_nets.items():
            shared = len(own & bnets)
            if shared:
                cand = (-shared, _PRIORITY.get(kind, 5), kind)
                if best is None or cand < best:
                    best = cand
        if best is not None:
            kind = best[2]
            add(kind, [part.ref], f"与 {kind} 共享 {best[0]*-1} 条信号网")
            continue
        if part.ref in dec:
            # 去耦电容：看它的电源网碰到哪个块
            pows = {pin_net.get((part.ref, pin.number)) for pin in part.pins}
            pows = {n for n in pows if n and n.upper() != "GND"}
            touching = [k for k, bnets in block_nets.items() if pows & bnets]
            if len(touching) == 1:
                add(touching[0], [part.ref], "去耦电容，接在该功能块电源网上")
            elif "MCU_CORE" in blocks:
                add("MCU_CORE", [part.ref], "去耦电容，归主控核心")
            elif "REGULATOR" in blocks:
                add("REGULATOR", [part.ref], "去耦电容，归电源转换")
            else:
                continue
            continue
        # 沾不上任何网 → 其他
        add("MISC", [part.ref], "未归入明确功能块", 0.5)

    result = list(blocks.values())
    # 归完以后再算一次各块的网络（后续可能还要用）
    for blk in result:
        boxes = [_part_box(by_ref[r], pad) for r in blk.refs if r in by_ref]
        blk.bbox = _union_box(boxes)
        blk.refs = sorted(blk.refs)
    # 合并去重后的「其他」证据
    order = ["MCU_CORE", "CLOCK", "REGULATOR", "LED", "HEADER", "MISC"]
    result.sort(key=lambda b: order.index(b.kind) if b.kind in order else 99)
    return result


def overlapping_pairs(parts: list[InferredPartition]) -> list[tuple[str, str]]:
    """返回 bbox 互相重叠的分区 label 对。"""
    out: list[tuple[str, str]] = []
    for i in range(len(parts)):
        for j in range(i + 1, len(parts)):
            a, b = parts[i].bbox, parts[j].bbox
            if a and b and _boxes_overlap(a, b):
                out.append((parts[i].label, parts[j].label))
    return out
