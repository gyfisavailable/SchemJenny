"""SchemJenny — 网表驱动的原理图设计

设计边界（参考 yolopcb 的 sch_build / sch_layout / label_connect）：

* AI 只写 `design.json`：器件（ref/template/value）+ 网络（net -> pin 列表）。
* 脚本负责：模式识别、分区检查、器件摆放、wire-first 混合布线、网表复验。
* 坐标、导线折点、标签位置都不进入 AI 输入。

v2 采用“模式库 + 单候选 + wire-first”：
* 先识别去耦/晶振/LED 支路/上拉/排针/稳压器等结构；
* 电源/GND 走顶底轨，两脚信号网优先实际导线；
* 连不成或三脚以上信号网才退回 stub + 网名。
"""

from __future__ import annotations

import itertools
import math
import os
from dataclasses import dataclass, field, replace
from typing import Any

from .conn import Netlist, solve
from .geom import body_bbox, exit_dirs, inward_rotation, two_terminal_exits
from .ir import Part, Pin, Region, SchematicIR, build_ir, region_size_for_pins, transform_point
from .patterns import Pattern, detect_patterns, pattern_map, is_gnd, is_power, flag_rotation
from .project import Project
from .twoterm import _pin_nets, build_topology, layout_topology, terminal_pins


PAD = 10.0
MARGIN = 8.0
#: 行式布局的器件间距。原 4 太挤（器件贴在一起看不清）。
GAP = 20.0
STUB_LEN = 10.0
POWER_NETS = {
    "GND", "AGND", "DGND", "VSS", "VEE", "VCC", "VDD", "VBAT", "VIN", "VBUS",
    "+3V3", "3V3", "+5V", "5V", "+12V", "12V", "VREF",
}


@dataclass
class DesignComponent:
    ref: str
    template: str
    value: str
    part: Part
    rotation: float
    bbox: tuple[float, float, float, float]
    x: float = 0.0
    y: float = 0.0
    mirror: bool = False
    library: dict[str, Any] | None = None
    existing: bool = False
    priority: int = 0
    #: 内部布局用临时位号时，写回工程使用的最终位号（多单元器件共用同一最终位号）。
    final_ref: str = ""
    #: 模板的多单元 part_id（如 LM324_C2829425.2）；空串表示普通/首单元。
    template_part_id: str = ""
    #: 多单元芯片共享的 Unique ID，写回时原样传给 edit.add_component。
    unique_id: str = ""


@dataclass
class DesignPlan:
    project: Project
    page: str
    region: Region
    components: list[DesignComponent]
    nets: dict[str, list[str]]
    edit_spec: dict[str, Any]
    expected_nets: dict[str, list[str]]
    patterns: list[Pattern] = field(default_factory=list)
    layout_flags: list[dict[str, Any]] = field(default_factory=list)
    library_placements: list[dict[str, Any]] = field(default_factory=list)
    layout_groups: list[dict[str, Any]] = field(default_factory=list)
    power_flag_slots: list[dict[str, Any]] = field(default_factory=list)
    #: 模板模式的槽位分配结果（每个二级分区一个 dict，见 templates.GroupPlan.to_dict）
    layout_report: list[dict[str, Any]] = field(default_factory=list)
    layout_mode: str = "script"
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    #: 分区规范校验结果（结构化，见 partition_rules.validate_spec_partitions）
    partition_issues: list[dict[str, Any]] = field(default_factory=list)
    #: 纯网表自动推导出的二级分组（空列表表示未启用或使用手工 layout_groups）
    auto_layout_groups: list[dict[str, Any]] = field(default_factory=list)
    #: dry-run 布局/布线质量评估（评级、指标与可执行优化建议）
    quality: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors


def _is_power(net: str) -> bool:
    return net.strip().upper() in POWER_NETS


def _part_from_geometry(ref: str, value: str, info: dict[str, Any]) -> Part | None:
    """把 design.resolved.json 的 library.geometry 转成布局用的 Part。"""
    geom = info.get("geometry") or {}
    pins_raw = geom.get("pins") or []
    pins: list[Pin] = []
    for p in pins_raw:
        try:
            pins.append(Pin(
                number=str(p.get("pinNumber") or ""),
                name=str(p.get("pinName") or p.get("pinNumber") or ""),
                x=float(p.get("x") or 0),
                y=float(p.get("y") or 0),
            ))
        except (TypeError, ValueError):
            continue
    if not pins:
        return None
    return Part(
        ref=ref, value=value, part_id=ref,
        x=0.0, y=0.0, rotation=0.0, mirror=False,
        kind="component", pins=pins,
        properties={"library": info.get("item") or {}},
    )


def _default_rotation(ref: str, part: Part) -> float:
    up = ref.upper()
    if up.startswith("LED"):
        return 180.0
    if up.startswith(("R", "C", "L")):
        return 90.0
    return float(part.rotation or 0)


def _local_offset(part: Part, pin) -> tuple[float, float]:
    """引脚在符号局部坐标里的偏移（未旋转、未镜像）。

    **优先用符号定义的原始坐标**（`Pin.local_x/local_y`），不要从页面绝对值反推：
    页面坐标被 `_round` 归到 0.5 网格，反推会带 0.3 量级的舍入误差，
    足以让「器件新引脚」与「导线吸附端点」差半个网格，触发
    `L0.PIN_ON_SEGMENT` 把整页回滚。
    """
    lx0 = getattr(pin, "local_x", None)
    ly0 = getattr(pin, "local_y", None)
    if lx0 is not None and ly0 is not None:
        return lx0, ly0
    dx, dy = pin.x - part.x, pin.y - part.y
    if part.mirror:
        dx = -dx
    rad = math.radians(-(part.rotation or 0))
    cos_r, sin_r = math.cos(rad), math.sin(rad)
    lx = dx * cos_r - dy * sin_r
    ly = dx * sin_r + dy * cos_r
    return lx, ly


def _pin_offsets(part: Part) -> list[tuple[str, float, float]]:
    return [(p.number, *_local_offset(part, p)) for p in part.pins]


def _bbox(part: Part, rotation: float, mirror: bool) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []
    for _num, dx, dy in _pin_offsets(part):
        rx, ry = transform_point(dx, dy, 0, 0, rotation, mirror)
        xs.append(rx)
        ys.append(ry)
    if not xs:
        return (-PAD, -PAD, PAD, PAD)
    return (min(xs) - PAD, min(ys) - PAD, max(xs) + PAD, max(ys) + PAD)


def _fit_in_region(comp: "DesignComponent", region: "Region",
                   pad: float = 2.0) -> bool:
    """把器件挪进分区：锚点与**全部引脚**都要落在框内。

    为什么必须单独做这一步：`_place` 是按**本体包围盒**排行的，
    而写入层校验的是**锚点**（`_plan_move_component` 用 `region.contains(x,y)`）。
    器件的锚点常常不在本体中心——排针的锚点在本体左侧 12.5 单位，
    本体贴到分区左边界时锚点就已经出界了。实测 RF 检波器页的 U3：
    分区 x1=208，本体左缘 218，锚点却落在 205.5，写入直接拒绝。

    返回 False 表示这个器件比分区还大，挪不进去。
    """
    xs: list[float] = [comp.x]
    ys: list[float] = [comp.y]
    for pin in comp.part.pins:
        dx, dy = _local_offset(comp.part, pin)
        rx, ry = transform_point(dx, dy, 0, 0, comp.rotation, comp.mirror)
        xs.append(comp.x + rx)
        ys.append(comp.y + ry)

    lo_x, hi_x = region.x1 + pad, region.x2 - pad
    lo_y, hi_y = region.y1 + pad, region.y2 - pad
    if max(xs) - min(xs) > hi_x - lo_x or max(ys) - min(ys) > hi_y - lo_y:
        return False

    if min(xs) < lo_x:
        comp.x += lo_x - min(xs)
    elif max(xs) > hi_x:
        comp.x += hi_x - max(xs)
    if min(ys) < lo_y:
        comp.y += lo_y - min(ys)
    elif max(ys) > hi_y:
        comp.y += hi_y - max(ys)

    return (region.contains(comp.x, comp.y)
            and all(region.contains(comp.x + rx, comp.y + ry)
                    for rx, ry in ((transform_point(*_local_offset(comp.part, p),
                                                    0, 0, comp.rotation, comp.mirror))
                                   for p in comp.part.pins)))


def _orient_power_components(components: list[DesignComponent],
                             nets: dict[str, list[str]] | None) -> None:
    """两脚件旋转：接电源的脚朝上、接地的脚朝下。

    旗标跟随引脚出线方向旋转（``patterns.flag_rotation``），所以电源/地
    旗标要自然竖立，只能靠**器件旋转**让电源脚朝上、地脚朝下。
    只动两脚件；多脚芯片的朝向由布局决定。
    """
    pin_net: dict[tuple[str, str], str] = {}
    for net, pins in (nets or {}).items():
        for item in pins or []:
            text = str(item)
            if "." not in text:
                continue
            ref, num = text.split(".", 1)
            pin_net[(ref, num)] = str(net)
    for comp in components:
        # 两脚件判据看「接入电路的脚」：多脚件只接两脚（4 脚轻触开关）也按两脚件
        nums = terminal_pins(comp, pin_net)
        if len(nums) != 2:
            continue
        if pin_net.get((comp.ref, nums[0])) == pin_net.get((comp.ref, nums[1])):
            continue
        linked = [pin_net.get((comp.ref, num)) for num in nums]
        if not any(n and (is_gnd(n) or is_power(n)) for n in linked):
            continue
        best = None
        for rot in (0.0, 90.0, 180.0, 270.0):
            exits = two_terminal_exits(comp.part, rot, comp.mirror, nums)
            pen = 0.0
            for num in nums:
                net = pin_net.get((comp.ref, num))
                if not net:
                    continue
                _ex, ey = exits.get(num, (0.0, 0.0))
                if is_gnd(net):
                    pen += 0.0 if ey < -0.5 else (3.0 if ey > 0.5 else 1.0)
                elif is_power(net):
                    pen += 0.0 if ey > 0.5 else (3.0 if ey < -0.5 else 1.0)
            key = (pen, 0 if abs(rot - comp.rotation) < 1e-6 else 1, rot)
            if best is None or key < best[0]:
                best = (key, rot)
        if best is None:
            continue
        rot = best[1]
        if abs(rot - comp.rotation) > 1e-6:
            comp.rotation = rot
            comp.bbox = _bbox(comp.part, rot, comp.mirror)


def _place(components: list[DesignComponent], region: Region,
           nets: dict[str, list[str]] | None = None) -> None:
    """确定性行式布局：大件在前，行内从左到右，行间从上到下。"""
    _orient_power_components(components, nets)

    def rank(c: DesignComponent) -> tuple[int, str]:
        up = c.ref.upper()
        if up.startswith("U") or up.startswith("IC"):
            return (0, c.ref)
        if up.startswith("LED"):
            return (1, c.ref)
        if up.startswith(("R", "C", "L")):
            return (2, c.ref)
        return (3, c.ref)

    inner_x1 = region.x1 + MARGIN
    inner_x2 = region.x2 - MARGIN
    inner_y1 = region.y1 + MARGIN
    inner_y2 = region.y2 - MARGIN
    cursor_x = inner_x1
    row_top = inner_y2
    row_h = 0.0
    last_rank: int | None = None
    center_xy = ((inner_x1 + inner_x2) / 2.0, (inner_y1 + inner_y2) / 2.0)

    for comp in sorted(components, key=rank):
        if len(comp.part.pins) >= 4:
            # 多脚件（排针/Type-C…）：主要引脚侧朝区域中心（朝内）
            w0 = comp.bbox[2] - comp.bbox[0]
            h0 = comp.bbox[3] - comp.bbox[1]
            est = (cursor_x + w0 / 2.0, row_top - h0 / 2.0)
            rot = inward_rotation(comp.part, target=center_xy, pos=est,
                                  mirror=comp.mirror)
            if abs(rot - comp.rotation) > 1e-9:
                comp.rotation = float(rot)
                comp.bbox = _bbox(comp.part, comp.rotation, comp.mirror)
        x0, y0, x1, y1 = comp.bbox
        w, h = x1 - x0, y1 - y0
        if w > inner_x2 - inner_x1 or h > inner_y2 - inner_y1:
            raise ValueError(f"{comp.ref} 尺寸 {w:g}×{h:g} 超出分区")
        comp_rank = rank(comp)[0]
        if last_rank is not None and comp_rank != last_rank:
            cursor_x = inner_x1
            row_top -= row_h + GAP
            row_h = 0.0
        if cursor_x + w > inner_x2:
            cursor_x = inner_x1
            row_top -= row_h + GAP
            row_h = 0.0
        if row_top - h < inner_y1:
            raise ValueError(f"分区放不下：{comp.ref} 及后续器件")
        last_rank = comp_rank
        comp.x = cursor_x - x0
        comp.y = row_top - y1
        # 锚点/引脚可能出界（锚点常与本体左缘错开），挪进分区后再记账
        if not _fit_in_region(comp, region):
            raise ValueError(f"分区放不下：{comp.ref}")
        for pin in comp.part.pins:
            dx, dy = _local_offset(comp.part, pin)
            rx, ry = transform_point(dx, dy, 0, 0, comp.rotation, comp.mirror)
            if not region.contains(comp.x + rx, comp.y + ry):
                raise ValueError(f"{comp.ref}.{pin.number} 落在分区外")
        cursor_x += w + GAP
        row_h = max(row_h, h)


#: 连接脚间距候选组。布局结果对间距很敏感（贪心 + 离散候选），
#: 所以不靠手调权重，而是每组都真跑一遍布线，按结果打分取最优。
LAYOUT_GAP_PRESETS: tuple[tuple[float, ...], ...] = (
    (30.0, 40.0, 50.0, 65.0, 80.0, 100.0, 130.0, 165.0, 210.0, 280.0),
    (40.0, 50.0, 60.0, 75.0, 90.0, 110.0, 135.0, 170.0, 215.0, 285.0),
    (50.0, 60.0, 70.0, 85.0, 100.0, 120.0, 145.0, 175.0, 215.0, 285.0),
    (60.0, 70.0, 80.0, 95.0, 110.0, 130.0, 160.0, 200.0, 240.0, 290.0),
    (75.0, 85.0, 95.0, 110.0, 125.0, 145.0, 175.0, 215.0, 255.0, 300.0),
)

#: 走「多候选布局」(_best_layout：逐组间距真跑一遍布线打分取最优) 的 anchor 最小引脚数。
#: 原门槛 16 太高：5 脚 LDO 这类小芯片模块永远落到简单行式 _place，摆得挤。
#: 降到 5 后，小芯片模块也能享用多候选布局。
BEST_LAYOUT_MIN_PINS = 5


def _clone_components(components: list[DesignComponent]) -> list[DesignComponent]:
    return [replace(c) for c in components]


def _best_layout(components: list[DesignComponent], patterns: list[Pattern],
                 region: Region, expected: dict[str, list[str]],
                 spec: dict[str, Any], flag_templates: set[str],
                 group_map: dict[str, str]) -> tuple[list[dict[str, Any]], Any] | None:
    """多候选布局：每组间距都真跑一遍布线，按 (网名, 交叉, 折弯, 线长) 取最优。"""
    from .grouplayout import layout_design
    from .router import rank_route, route, score_route

    groups_spec = spec.get("layout_groups") or spec.get("groups") or []
    if not groups_spec:
        # 没有显式 layout_groups 时，把模式识别出的晶振电路（晶振+负载电容）
        # 当作二级分区块参与布局：否则个体贪心会把两个晶振电路互相插进对方
        # 的缝隙里（先放晶振、再放电容，第二个晶振已经占位后电容只能硬塞）。
        groups_spec = [
            {"label": f"crystal:{p.parts[0]}", "members": list(p.parts)}
            for p in patterns if p.kind == "crystal" and len(p.parts) >= 2
        ]
    best: tuple[float, tuple, list[DesignComponent], list[dict[str, Any]], Any] | None = None
    for preset in LAYOUT_GAP_PRESETS:
        trial = _clone_components(components)
        slots: list[dict[str, Any]] = []
        try:
            laid = layout_design(trial, expected, region, groups=groups_spec,
                                 flag_slots=slots, gap_steps=preset)
        except ValueError:
            continue
        if laid.get("unplaced"):
            # 有器件没摆进去（停在 (0,0)）：布线结果会引用旧坐标，
            # 写入时旗标/导线落到分区外。这一候选直接作废。
            continue
        slot_rects = [(s["x"] - 12, s["y"] - 12, s["x"] + 12, s["y"] + 12) for s in slots]
        routed = route(trial, expected, region, flag_templates,
                       extra_rects=slot_rects, groups=group_map, flag_slots=slots)
        rank = rank_route(routed)
        if best is None or rank < best[0]:
            best = (rank, score_route(routed), trial, slots, routed)
    if best is None:
        return None
    _rank, _score, winner, slots, routed = best
    # 把胜出方案的坐标写回原组件
    by_ref = {c.ref: c for c in winner}
    for c in components:
        w = by_ref.get(c.ref)
        if w is not None:
            c.x, c.y = w.x, w.y
            c.rotation, c.mirror, c.bbox = w.rotation, w.mirror, w.bbox
    return slots, routed


class _Placer:
    def __init__(self, region: Region) -> None:
        self.region = region
        self.occupied: list[tuple[float, float, float, float]] = []

    def _overlap(self, a, b) -> bool:
        return min(a[2], b[2]) - max(a[0], b[0]) > 4 and min(a[3], b[3]) - max(a[1], b[1]) > 4

    def try_place(self, comp: DesignComponent, left: float, top: float) -> bool:
        x0, y0, x1, y1 = comp.bbox
        w, h = x1 - x0, y1 - y0
        rect = (left, top - h, left + w, top)
        if rect[0] < self.region.x1 + MARGIN or rect[2] > self.region.x2 - MARGIN:
            return False
        if rect[1] < self.region.y1 + MARGIN or rect[3] > self.region.y2 - MARGIN:
            return False
        if any(self._overlap(rect, o) for o in self.occupied):
            return False
        comp.x = left - x0
        comp.y = top - y1
        for pin in comp.part.pins:
            dx, dy = _local_offset(comp.part, pin)
            rx, ry = transform_point(dx, dy, 0, 0, comp.rotation, comp.mirror)
            if not self.region.contains(comp.x + rx, comp.y + ry):
                return False
        self.occupied.append(rect)
        return True

    def try_place_xy(self, comp: DesignComponent, x: float, y: float) -> bool:
        if not self.region.contains(x, y):
            return False
        x0, y0, x1, y1 = comp.bbox
        return self.try_place(comp, x + x0, y + y1)

    def reserve(self, left: float, bottom: float, right: float, top: float) -> None:
        self.occupied.append((left, bottom, right, top))

    def place_row(self, comps: list[DesignComponent], left: float, top: float,
                  right: float, gap: float = GAP) -> float:
        cursor = left
        row_h = 0.0
        for comp in comps:
            x0, y0, x1, y1 = comp.bbox
            w, h = x1 - x0, y1 - y0
            if cursor + w > right:
                cursor = left
                top -= row_h + gap
                row_h = 0.0
            if not self.try_place(comp, cursor, top):
                raise ValueError(f"分区放不下：{comp.ref}")
            cursor += w + gap
            row_h = max(row_h, h)
        return top - row_h


def _collect_layout_groups(spec: dict[str, Any], components: list[DesignComponent]) -> list[dict[str, Any]]:
    by_ref = {c.ref: c for c in components}
    groups: list[dict[str, Any]] = []
    for raw in (spec.get("layout_groups") or spec.get("groups") or []):
        label = str(raw.get("label") or "").strip()
        members = [by_ref[r] for r in raw.get("members", []) if r in by_ref]
        if not label or not members:
            continue
        xs0, ys0, xs1, ys1 = [], [], [], []
        for c in members:
            x0, y0, x1, y1 = c.bbox
            xs0.append(c.x + x0); ys0.append(c.y + y0)
            xs1.append(c.x + x1); ys1.append(c.y + y1)
        pad = float(raw.get("pad", 8))
        groups.append({
            "label": label, "level": "secondary", "visible": False,
            "members": [c.ref for c in members], "comps": members,
            "priority": int(raw.get("priority", 0) or 0),
            "template": str(raw.get("template") or "series_parallel"),
            "place": str(raw.get("place") or ""),
            "gap": float(raw.get("gap", 30) or 30),
            "series_pitch": float(raw.get("series_pitch", 44) or 44),
            "zone": [float(v) for v in (raw.get("zone") or raw.get("bbox") or [])]
                    if (raw.get("zone") or raw.get("bbox")) else None,
            "slot": [float(v) for v in (raw.get("zone") or raw.get("bbox") or [])]
                    if (raw.get("zone") or raw.get("bbox")) else None,
            "bbox": [min(xs0) - pad, min(ys0) - pad, max(xs1) + pad, max(ys1) + pad],
        })
    return groups


def _arrange_group_connectivity(group: dict[str, Any],
                                nets: dict[str, list[str]]) -> None:
    """组内局部布局：共享信号网的器件更近，仅共享电源的稍远；保留朝向。"""
    comps: list[DesignComponent] = group["comps"]
    if len(comps) < 2:
        return
    pin_net: dict[tuple[str, str], set[str]] = {}
    for net, pins in nets.items():
        for item in pins:
            if "." not in item:
                continue
            ref, num = item.split(".", 1)
            pin_net.setdefault((ref, num), set()).add(net)

    def nets_of(c: DesignComponent) -> set[str]:
        out: set[str] = set()
        for p in c.part.pins:
            out |= pin_net.get((c.ref, p.number), set())
        return out

    anchor = max(comps, key=lambda c: (len(c.part.pins), c.priority, c.ref))

    def center(c: DesignComponent) -> tuple[float, float]:
        x0, y0, x1, y1 = c.bbox
        return c.x + (x0 + x1) / 2, c.y + (y0 + y1) / 2

    def half(c: DesignComponent) -> float:
        x0, y0, x1, y1 = c.bbox
        return ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5 / 2

    ax, ay = center(anchor)
    anchor_nets = nets_of(anchor)
    others = [c for c in comps if c is not anchor]
    scored = []
    for c in others:
        shared = anchor_nets & nets_of(c)
        signal = sum(1 for n in shared if not _is_power(n))
        power = len(shared) - signal
        scored.append((signal * 2 + (0.5 if power else 0), signal, c))
    scored.sort(key=lambda x: (-x[0], x[2].ref))

    for weight, signal, c in scored:
        cx, cy = center(c)
        vx, vy = cx - ax, cy - ay
        length = (vx * vx + vy * vy) ** 0.5
        if length < 1e-6:
            vx, vy, length = 1.0, 0.0, 1.0
        ux, uy = vx / length, vy / length
        # 信号连接越强越近；只有电源关系时放远一点
        desired = 55 + 35 / (1 + signal) if signal else 115
        desired = max(desired, half(anchor) + half(c) + 18)
        for _ in range(14):
            tx, ty = ax + ux * desired, ay + uy * desired
            dx, dy = tx - cx, ty - cy
            c.x += dx
            c.y += dy
            cx, cy = tx, ty
            # 与锚点/已处理成员重叠时继续沿同方向外推
            hit = False
            for o in comps:
                if o is c:
                    continue
                ox0, oy0, ox1, oy1 = o.x + o.bbox[0], o.y + o.bbox[1], o.x + o.bbox[2], o.y + o.bbox[3]
                nx0, ny0, nx1, ny1 = c.x + c.bbox[0], c.y + c.bbox[1], c.x + c.bbox[2], c.y + c.bbox[3]
                if min(nx1, ox1) - max(nx0, ox0) > 2 and min(ny1, oy1) - max(ny0, oy0) > 2:
                    hit = True
                    break
            if not hit:
                break
            desired += 12
    # 更新组 bbox
    xs0 = [c.x + c.bbox[0] for c in comps]; ys0 = [c.y + c.bbox[1] for c in comps]
    xs1 = [c.x + c.bbox[2] for c in comps]; ys1 = [c.y + c.bbox[3] for c in comps]
    group["bbox"] = [min(xs0) - 8, min(ys0) - 8, max(xs1) + 8, max(ys1) + 8]


def _arrange_group_flow(group: dict[str, Any], nets: dict[str, list[str]]) -> None:
    """组内按流向排：有电源/GND 的组上下排（电源上、GND 下），否则按信号输入左右排。"""
    comps: list[DesignComponent] = group["comps"]
    if len(comps) < 2:
        return
    pin_nets: dict[tuple[str, str], set[str]] = {}
    for net, pins in nets.items():
        for item in pins:
            if "." not in item:
                continue
            ref, num = item.split(".", 1)
            pin_nets.setdefault((ref, num), set()).add(net)
    comp_nets = {
        c.ref: {n for p in c.part.pins for n in pin_nets.get((c.ref, p.number), set())}
        for c in comps
    }
    power = {n for n in set().union(*comp_nets.values()) if _is_power(n) and n.upper() != "GND"}
    gnd = {n for n in set().union(*comp_nets.values()) if n.upper() == "GND"}
    vertical = bool(power and gnd)
    # 邻接：共享非 GND 网络
    adj: dict[str, set[str]] = {c.ref: set() for c in comps}
    for i, a in enumerate(comps):
        for b in comps[i + 1:]:
            shared = (comp_nets[a.ref] & comp_nets[b.ref]) - gnd
            if shared:
                adj[a.ref].add(b.ref); adj[b.ref].add(a.ref)

    anchor = max(comps, key=lambda c: (len(c.part.pins), c.priority, c.ref))
    levels: dict[str, int] = {}
    if vertical:
        seeds = [c for c in comps if comp_nets[c.ref] & power]
        for c in seeds:
            levels[c.ref] = 0
    else:
        # 信号组：最左/最输入侧的器件作为种子
        seed = min(comps, key=lambda c: (c.x, -c.priority, c.ref))
        levels[seed.ref] = 0
    for _ in range(len(comps) + 1):
        changed = False
        for ref, nbrs in adj.items():
            if ref in levels:
                continue
            vals = [levels[n] for n in nbrs if n in levels]
            if vals:
                levels[ref] = min(vals) + 1
                changed = True
        if not changed:
            break
    # 未分层的 GND 件放到底部
    max_level = max(levels.values(), default=0)
    for c in comps:
        if c.ref not in levels:
            levels[c.ref] = max_level + 1
            max_level = levels[c.ref]

    def center(c: DesignComponent) -> tuple[float, float]:
        x0, y0, x1, y1 = c.bbox
        return c.x + (x0 + x1) / 2, c.y + (y0 + y1) / 2

    ax, ay = center(anchor)
    a_level = levels.get(anchor.ref, 0)
    rows: dict[int, list[DesignComponent]] = {}
    for c in comps:
        rows.setdefault(levels[c.ref], []).append(c)

    for level, row in sorted(rows.items()):
        row = sorted(row, key=lambda c: (c is anchor, c.x, -c.priority, c.ref))
        if vertical:
            target_y = ay + (a_level - level) * 170
            for c in row:
                if c is anchor:
                    continue
                w = c.bbox[2] - c.bbox[0]
                # 同行围绕锚点中心横向排开
                idxc = row.index(c)
                dx = (idxc - (len(row) - 1) / 2) * (w + 30)
                tx, ty = ax + dx, target_y
                cx, cy = center(c)
                c.x += tx - cx; c.y += ty - cy
        else:
            target_x = ax + (level - a_level) * 150
            for idxc, c in enumerate(row):
                if c is anchor:
                    continue
                h = c.bbox[3] - c.bbox[1]
                dy = (idxc - (len(row) - 1) / 2) * (h + 30)
                tx, ty = target_x, ay + dy
                cx, cy = center(c)
                c.x += tx - cx; c.y += ty - cy
    xs0 = [c.x + c.bbox[0] for c in comps]; ys0 = [c.y + c.bbox[1] for c in comps]
    xs1 = [c.x + c.bbox[2] for c in comps]; ys1 = [c.y + c.bbox[3] for c in comps]
    group["bbox"] = [min(xs0) - 8, min(ys0) - 8, max(xs1) + 8, max(ys1) + 8]


def _arrange_group_two_terminal(group: dict[str, Any], nets: dict[str, list[str]]) -> bool:
    """所有成员都是两脚件时，尝试串并联模板；否则返回 False。

    两脚件判据是「接入电路的脚恰为 2 个」（`twoterm._pin_nets`）：多脚件只
    接两脚时按两脚件处理（4 脚轻触开关等），悬空脚不参与。
    """
    comps: list[DesignComponent] = group["comps"]
    if group.get("two_terminal") is False:
        return False
    if len(comps) < 2 or any(_pin_nets(c, nets) is None for c in comps):
        return False
    term, _source, _sink = build_topology(comps, nets)
    if term is None or term.kind not in ("series", "parallel"):
        return False
    # 同组统一主方向：优先多数派，平票取优先级最高的
    counts: dict[float, int] = {}
    for c in comps:
        r = round(c.rotation) % 360
        counts[r] = counts.get(r, 0) + 1
    best = max(counts.values())
    winner = next(c for c in comps if counts.get(round(c.rotation) % 360) == best)
    target = round(winner.rotation) % 360
    for c in comps:
        if round(c.rotation) % 360 != target:
            c.rotation = target
            c.bbox = _bbox(c.part, c.rotation, c.mirror)
    return layout_topology(term, comps, series_pitch=float(group.get("series_pitch", 44) or 44))


def _arrange_group_optimal(group: dict[str, Any], nets: dict[str, list[str]]) -> None:
    """组内排布最优解：锚点固定，枚举成员到锚点周围槽位的分配，按线长/越界/重叠评分。"""
    comps: list[DesignComponent] = group["comps"]
    if len(comps) < 2:
        return
    pin_net: dict[tuple[str, str], set[str]] = {}
    for net, pins in nets.items():
        for item in pins:
            if "." not in item:
                continue
            ref, num = item.split(".", 1)
            pin_net.setdefault((ref, num), set()).add(net)
    comp_nets = {c.ref: {n for p in c.part.pins for n in pin_net.get((c.ref, p.number), set())} for c in comps}
    anchor = max(comps, key=lambda c: (len(c.part.pins), c.priority, c.ref))
    others = [c for c in comps if c is not anchor]
    x0, y0, x1, y1 = anchor.bbox
    ax, ay = anchor.x + (x0 + x1) / 2, anchor.y + (y0 + y1) / 2

    def center(c): 
        a, b, d, e = c.bbox; return c.x + (a + d) / 2, c.y + (b + e) / 2
    def half(c):
        a, b, d, e = c.bbox; return ((d - a) ** 2 + (e - b) ** 2) ** 0.5 / 2
    a_half = half(anchor)
    # 锚点四周两层槽位：左右列、上下排；每个组员只占一个槽
    slots = []
    for layer in (1, 2):
        off = a_half + 35 + (layer - 1) * 90
        for dx, dy in ((1, 0), (-1, 0), (0, -1), (0, 1), (1, -1), (-1, -1), (1, 1), (-1, 1)):
            slots.append((ax + dx * off, ay + dy * off, dx, dy))
    # 足够的槽位；排序后按枚举分配
    if len(slots) < len(others):
        return

    def score(assign):
        pts = {anchor.ref: (ax, ay)}
        for c, (sx, sy, _dx, _dy) in zip(others, assign):
            pts[c.ref] = (sx, sy)
        total = 0.0
        # 组内线长：信号权重 1，电源/GND 0.35
        for net, pins in nets.items():
            names = {p.split(".", 1)[0] for p in pins if "." in p}
            inside = [r for r in names if r in pts]
            if len(inside) < 2:
                continue
            weight = 0.35 if _is_power(net) else 1.0
            for a, b in itertools.combinations(inside, 2):
                total += weight * (abs(pts[a][0] - pts[b][0]) + abs(pts[a][1] - pts[b][1]))
        # 越界/重叠惩罚
        rects = []
        for c, (sx, sy, _dx, _dy) in zip(others, assign):
            a, b, d, e = c.bbox
            r = (sx - (d - a) / 2, sy - (e - b) / 2, sx + (d - a) / 2, sy + (e - b) / 2)
            rects.append((c.ref, r))
            total += 0.2 * ((d - a) + (e - b))
        for i, (ra, a) in enumerate(rects):
            for rb, b in rects[i + 1:]:
                if min(a[2], b[2]) - max(a[0], b[0]) > 0 and min(a[3], b[3]) - max(a[1], b[1]) > 0:
                    total += 10000.0
        return total

    best = list(range(len(others)))
    best_score = score([slots[i] for i in best])
    if len(others) <= 5:
        for perm in itertools.permutations(range(len(slots)), len(others)):
            sc = score([slots[i] for i in perm])
            if sc < best_score:
                best_score, best = sc, list(perm)
    for c, i in zip(others, best):
        sx, sy, _dx, _dy = slots[i]
        cx, cy = center(c)
        c.x += sx - cx; c.y += sy - cy


def _pack_layout_groups(groups: list[dict[str, Any]], components: list[DesignComponent],
                        region: Region) -> None:
    """把二级分区当刚体容器：组内相对布局不动，整组平移避让。"""
    if not groups:
        return
    inner = (region.x1 + MARGIN, region.y1 + MARGIN, region.x2 - MARGIN, region.y2 - MARGIN)
    # 芯片所在组固定；其他组围绕它摆放
    anchor_group = max(groups, key=lambda g: max((len(c.part.pins) for c in g["comps"]), default=0))
    ordered = [anchor_group] + sorted(
        [g for g in groups if g is not anchor_group],
        key=lambda g: (-int(g.get("priority", 0)),
                       -(g["bbox"][2] - g["bbox"][0]) * (g["bbox"][3] - g["bbox"][1]),
                       g["label"]),
    )
    moved_refs = {r for g in groups for r in g["members"]}
    occupied = []
    for c in components:
        if c.ref in moved_refs:
            continue
        x0, y0, x1, y1 = c.bbox
        occupied.append((c.x + x0, c.y + y0, c.x + x1, c.y + y1))

    def overlaps(rect):
        for o in occupied:
            if min(rect[2], o[2]) - max(rect[0], o[0]) > 0 and \
               min(rect[3], o[3]) - max(rect[1], o[1]) > 0:
                return True
        return False

    def inside(rect):
        return inner[0] <= rect[0] and rect[2] <= inner[2] and inner[1] <= rect[1] and rect[3] <= inner[3]

    def place(g, pos) -> bool:
        x0, y0, x1, y1 = g["bbox"]
        dx, dy = pos[0] - x0, pos[1] - y0
        rect = (x0 + dx, y0 + dy, x1 + dx, y1 + dy)
        if not inside(rect) or overlaps(rect):
            return False
        for c in g["comps"]:
            c.x += dx
            c.y += dy
        g["bbox"] = list(rect)
        occupied.append(rect)
        return True

    # 锚点组和排针组保持原位：排针必须贴边，不能当普通容器搬走
    fixed_groups = {id(anchor_group)}
    for g in groups:
        if any(str(r).upper().startswith(("J", "CN", "H", "USB")) for r in g["members"]):
            fixed_groups.add(id(g))
    for g in groups:
        if id(g) in fixed_groups:
            occupied.append(tuple(g["bbox"]))
    a = anchor_group["bbox"]

    for g in ordered:
        if id(g) in fixed_groups:
            continue
        slot = g.get("slot")
        if slot and len(slot) == 4:
            # AI 指定的分区槽位优先级最高：直接整组放进槽位，不再参与抢占
            w, h = g["bbox"][2] - g["bbox"][0], g["bbox"][3] - g["bbox"][1]
            if inside((slot[0], slot[1], slot[0] + w, slot[1] + h)):
                x0, y0 = g["bbox"][0], g["bbox"][1]
                dx, dy = slot[0] - x0, slot[1] - y0
                for c in g["comps"]:
                    c.x += dx; c.y += dy
                g["bbox"] = [slot[0], slot[1], slot[0] + w, slot[1] + h]
                occupied.append(tuple(g["bbox"]))
                continue
        w, h = g["bbox"][2] - g["bbox"][0], g["bbox"][3] - g["bbox"][1]
        gap = float(g.get("gap", 30) or 30)
        by_side = {
            "left": (a[0] - gap - w, (a[1] + a[3] - h) / 2),
            "right": (a[2] + gap, (a[1] + a[3] - h) / 2),
            "below": ((a[0] + a[2] - w) / 2, a[1] - gap - h),
            "above": ((a[0] + a[2] - w) / 2, a[3] + gap),
            "center": (g["bbox"][0], g["bbox"][1]),
        }
        wanted = str(g.get("place") or "")
        order = [wanted] + [s for s in ("left", "below", "right", "above") if s != wanted]
        cands = [by_side[s] for s in order if s in by_side]
        cands.append((g["bbox"][0], g["bbox"][1]))
        if not any(place(g, p) for p in cands):
            # 网格扫描：找离原组中心最近的空位
            orig_cx = (g["bbox"][0] + g["bbox"][2]) / 2
            orig_cy = (g["bbox"][1] + g["bbox"][3]) / 2
            best = None
            for y in range(int(inner[1]), int(inner[3] - h) + 1, 20):
                for x in range(int(inner[0]), int(inner[2] - w) + 1, 20):
                    rect = (x, y, x + w, y + h)
                    if inside(rect) and not overlaps(rect):
                        d = (x + w / 2 - orig_cx) ** 2 + (y + h / 2 - orig_cy) ** 2
                        if best is None or d < best[0]:
                            best = (d, (x, y))
            if best:
                place(g, best[1])


def _apply_group_zones(spec: dict[str, Any], components: list[DesignComponent]) -> None:
    """AI 只给粗区域；脚本把组内布局结果放到区域内居中，细节仍归脚本。"""
    by_ref = {c.ref: c for c in components}
    for raw in (spec.get("layout_groups") or spec.get("groups") or []):
        zone = raw.get("zone") or raw.get("bbox")
        if not zone or len(zone) != 4:
            continue
        members = [by_ref[r] for r in raw.get("members", []) if r in by_ref]
        if not members:
            continue
        xs0 = [c.x + c.bbox[0] for c in members]
        xs1 = [c.x + c.bbox[2] for c in members]
        ys0 = [c.y + c.bbox[1] for c in members]
        ys1 = [c.y + c.bbox[3] for c in members]
        w, h = max(xs1) - min(xs0), max(ys1) - min(ys0)
        tx = (float(zone[0]) + float(zone[2]) - w) / 2
        ty = (float(zone[1]) + float(zone[3]) - h) / 2
        dx, dy = tx - min(xs0), ty - min(ys0)
        for c in members:
            c.x += dx; c.y += dy


def _place_led_array(components: list[DesignComponent], patterns: list[Pattern], region: Region) -> None:
    """LED 支路阵列：3V3 顶轨、GND 底轨，每列 R 在上、LED 在下。"""
    by_ref = {c.ref: c for c in components}
    branches = [p for p in patterns if p.kind == "led_branch"]
    if not branches:
        raise ValueError("没有 LED 支路模式")
    for pat in branches:
        for ref in pat.parts:
            comp = by_ref[ref]
            comp.rotation = 90.0
            comp.bbox = _bbox(comp.part, comp.rotation, comp.mirror)

    inner_x1, inner_x2 = region.x1 + MARGIN, region.x2 - MARGIN
    inner_y1, inner_y2 = region.y1 + MARGIN, region.y2 - MARGIN
    widths = []
    heights = []
    for pat in branches:
        r = by_ref[pat.parts[0]]
        d = by_ref[pat.parts[1]]
        widths.append(max(r.bbox[2] - r.bbox[0], d.bbox[2] - d.bbox[0]))
        heights.append((r.bbox[3] - r.bbox[1]) + 10 + (d.bbox[3] - d.bbox[1]))
    total_w = sum(widths) + 20 * (len(branches) - 1)
    if total_w > inner_x2 - inner_x1:
        raise ValueError(f"LED 阵列宽度 {total_w:g} 超出分区")
    if max(heights) > inner_y2 - inner_y1:
        raise ValueError("LED 支路高度超出分区")

    cursor = (inner_x1 + inner_x2 - total_w) / 2
    for pat, w, h in zip(branches, widths, heights):
        r = by_ref[pat.parts[0]]
        d = by_ref[pat.parts[1]]
        # R 顶部贴 3V3 轨，LED 在 R 下方，底部留 GND 轨
        r_top = inner_y2 - 25
        r.x = cursor + (w - (r.bbox[2] - r.bbox[0])) / 2 - r.bbox[0]
        r.y = r_top - r.bbox[3]
        d_top = r_top - (r.bbox[3] - r.bbox[1]) - 10
        d.x = cursor + (w - (d.bbox[2] - d.bbox[0])) / 2 - d.bbox[0]
        d.y = d_top - d.bbox[3]
        for comp in (r, d):
            for pin in comp.part.pins:
                dx, dy = _local_offset(comp.part, pin)
                rx, ry = transform_point(dx, dy, 0, 0, comp.rotation, comp.mirror)
                if not region.contains(comp.x + rx, comp.y + ry):
                    raise ValueError(f"{comp.ref}.{pin.number} 落在分区外")
        cursor += w + 20


def _priority_of(ref: str, part: Part) -> int:
    """布局优先级：芯片/电源相关最高，接口最低。"""
    r = ref.upper()
    if len(part.pins) >= 16 and r.startswith("U"):
        return 100
    if r.startswith(("U", "IC")):
        return 90
    if r.startswith(("Y", "X")):
        return 80
    if r.startswith("C"):
        return 70
    if r.startswith("R"):
        return 60
    if r.startswith("D"):
        return 50
    if r.startswith(("J", "CN", "H", "USB")):
        return 30
    return 20


def _place_mcu(
    components: list[DesignComponent],
    patterns: list[Pattern],
    region: Region,
    nets: dict[str, list[str]],
    flag_slots: list[dict[str, Any]] | None = None,
) -> None:
    """按连接关系摆 MCU 周边：器件贴近它连接的芯片引脚，而不是按类型堆在上下。"""
    by_ref = {c.ref: c for c in components}
    anchor = max(components, key=lambda c: len(c.part.pins))
    pmap = pattern_map(patterns)
    placer = _Placer(region)
    inner_x1, inner_x2 = region.x1 + MARGIN, region.x2 - MARGIN
    inner_y1, inner_y2 = region.y1 + MARGIN, region.y2 - MARGIN

    # 锚点居中偏上
    x0, y0, x1, y1 = anchor.bbox
    aw = x1 - x0
    anchor_top = inner_y2 - 150
    if not placer.try_place(anchor, (inner_x1 + inner_x2 - aw) / 2, anchor_top):
        raise ValueError(f"主器件 {anchor.ref} 放不下")
    a_left, a_right = anchor.x + x0, anchor.x + x1
    a_top, a_bottom = anchor.y + y1, anchor.y + y0
    a_cx, a_cy = (a_left + a_right) / 2.0, (a_top + a_bottom) / 2.0
    pin_pos: dict[str, tuple[float, float]] = {}
    for pin in anchor.part.pins:
        dx, dy = _local_offset(anchor.part, pin)
        rx, ry = transform_point(dx, dy, 0, 0, anchor.rotation, anchor.mirror)
        pin_pos[pin.number] = (anchor.x + rx, anchor.y + ry)

    def pin_side(pin_num: str) -> str:
        return "left" if pin_pos[pin_num][0] < anchor.x else "right"

    def comp_pin_net(comp: DesignComponent, num: str) -> str:
        for net, pins in nets.items():
            if f"{comp.ref}.{num}" in pins:
                return net
        return ""

    def flag_rotation(net: str, dx: float, dy: float) -> float:
        # 实现在 patterns.flag_rotation：三处调用方必须给出同一答案
        return flag_rotation(net, dx, dy)

    # 芯片所在二级分区：先给电源旗标占位，再按优先级摆其他器件
    if flag_slots is not None:
        for pin in anchor.part.pins:
            net = comp_pin_net(anchor, pin.number)
            if not _is_power(net):
                continue
            px, py = pin_pos[pin.number]
            # 旗标跟随引脚出线方向；器件旋转保证电源脚朝上、地脚朝下
            dx, dy = _pin_dir(anchor, pin.number)
            # 与 router._place_flag 同一上限 38：槽位放太远会让旗标引线横穿芯片
            for dist in (14, 20, 26, 32, 38):
                fx, fy = px + dx * dist, py + dy * dist
                rect = (fx - 12, fy - 12, fx + 12, fy + 12)
                if not (inner_x1 <= rect[0] and rect[2] <= inner_x2 and
                        inner_y1 <= rect[1] and rect[3] <= inner_y2):
                    continue
                if any(placer._overlap(rect, o) for o in placer.occupied):
                    continue
                placer.reserve(*rect)
                flag_slots.append({
                    "ref": anchor.ref, "pin": pin.number, "net": net,
                    "x": fx, "y": fy,
                    "rotation": flag_rotation(net, dx, dy),
                })
                break

    def choose_rotation(comp: DesignComponent, target_num: str, side: str,
                        allowed: tuple[float, ...] = (0.0, 90.0, 180.0, 270.0)) -> None:
        pin = next((p for p in comp.part.pins if p.number == target_num), None)
        if pin is None:
            return
        lx, ly = _local_offset(comp.part, pin)
        best = None
        for rot in allowed:
            rx, ry = transform_point(lx, ly, 0, 0, rot, comp.mirror)
            if side == "left":
                score = rx * 10 - abs(ry)
            else:
                score = -rx * 10 - abs(ry)
            if best is None or score > best[0]:
                best = (score, rot)
        if best is not None:
            comp.rotation = best[1]
            comp.bbox = _bbox(comp.part, comp.rotation, comp.mirror)

    def place_pin_at(comp: DesignComponent, side: str, target_y: float,
                     near_x: float, target_num: str) -> bool:
        choose_rotation(comp, target_num, side)
        pin = next((p for p in comp.part.pins if p.number == target_num), None)
        if pin is None:
            return False
        lx, ly = _local_offset(comp.part, pin)
        rx, ry = transform_point(lx, ly, 0, 0, comp.rotation, comp.mirror)
        x0, y0, x1, y1 = comp.bbox
        x = near_x - x1 if side == "left" else near_x - x0
        y = target_y - ry
        if placer.try_place_xy(comp, x, y):
            return True
        h = y1 - y0
        for dy in (h + GAP, -(h + GAP), 2 * (h + GAP), -2 * (h + GAP)):
            if placer.try_place_xy(comp, x, y + dy):
                return True
        for dx in (30, -30, 60, -60, 90, -90):
            if placer.try_place_xy(comp, x + dx, y):
                return True
        return False

    def conn_pins(comp: DesignComponent, include_power: bool = False) -> list[str]:
        out: list[str] = []
        for net, pins in nets.items():
            if not include_power and _is_power(net):
                continue
            mine = any(p.startswith(comp.ref + ".") for p in pins)
            theirs = [p.split(".", 1)[1] for p in pins if p.startswith(anchor.ref + ".")]
            if mine and theirs:
                out.extend(theirs)
        return sorted(set(out), key=lambda n: pin_pos[n][1], reverse=True) if out else []

    def conn_pairs(comp: DesignComponent) -> list[tuple[str, str]]:
        """(本器件引脚, 芯片引脚) 对；排除电源网。"""
        out: list[tuple[str, str]] = []
        for net, pins in nets.items():
            if _is_power(net):
                continue
            mine = [p.split(".", 1)[1] for p in pins if p.startswith(comp.ref + ".")]
            theirs = [p.split(".", 1)[1] for p in pins if p.startswith(anchor.ref + ".")]
            for m in mine:
                for t in theirs:
                    out.append((m, t))
        return out

    def place_near(comp: DesignComponent, side: str, target_y: float,
                   x_left: float, x_right: float,
                   deltas: tuple[float, ...] | None = None) -> bool:
        x0, y0, x1, y1 = comp.bbox
        w, h = x1 - x0, y1 - y0
        x = x_left if side == "left" else x_right - w
        center_top = target_y + h / 2
        if deltas is None:
            deltas = (0, h + GAP, -(h + GAP), 2 * (h + GAP), -2 * (h + GAP),
                      3 * (h + GAP), -3 * (h + GAP))
        for delta in deltas:
            if placer.try_place(comp, x, center_top + delta):
                return True
        return False

    def choose_header_orientation(h: DesignComponent, pairs: list[tuple[str, str]],
                                  side: str, allowed: tuple[float, ...]) -> None:
        best = None
        for rot in allowed:
            for mir in (False, True):
                h.rotation = rot
                h.mirror = mir
                h.bbox = _bbox(h.part, rot, mir)
                score = 0.0
                for hp, ap in pairs:
                    pin = next(p for p in h.part.pins if p.number == hp)
                    dx, dy = _local_offset(h.part, pin)
                    rx, ry = transform_point(dx, dy, 0, 0, rot, mir)
                    score += rx * 10 if side == "left" else -rx * 10
                ordered = sorted(pairs, key=lambda x: pin_pos[x[1]][1], reverse=True)
                ys = []
                for hp, _ap in ordered:
                    pin = next(p for p in h.part.pins if p.number == hp)
                    dx, dy = _local_offset(h.part, pin)
                    _rx, ry = transform_point(dx, dy, 0, 0, rot, mir)
                    ys.append(ry)
                score += sum(20 for a, b in zip(ys, ys[1:]) if a > b)
                if best is None or score > best[0]:
                    best = (score, rot, mir)
        if best:
            h.rotation, h.mirror = best[1], best[2]
            h.bbox = _bbox(h.part, h.rotation, h.mirror)

    # 2) 去耦电容：芯片下方统一竖排，水平等距；每颗上方电源旗标、下方 GND
    dec = [c for c in components if pmap.get(c.ref) and pmap[c.ref].kind == "decoupling"]
    dec.sort(key=lambda c: (-c.priority, c.ref))
    if dec:
        # 统一竖放：电源脚在上、GND 脚在下
        for cap in dec:
            power_pin = next(
                (p.number for p in cap.part.pins
                 if _is_power(comp_pin_net(cap, p.number)) and comp_pin_net(cap, p.number).upper() != "GND"),
                cap.part.pins[0].number,
            )
            pin = next(p for p in cap.part.pins if p.number == power_pin)
            lx, ly = _local_offset(cap.part, pin)
            best = None
            for rot in (90.0, 270.0):
                _rx, ry = transform_point(lx, ly, 0, 0, rot, cap.mirror)
                if best is None or ry > best[0]:
                    best = (ry, rot)
            if best:
                cap.rotation = best[1]
                cap.bbox = _bbox(cap.part, cap.rotation, cap.mirror)

        cap_w = max(c.bbox[2] - c.bbox[0] for c in dec)
        total_w = cap_w * len(dec) + 28 * (len(dec) - 1)
        if total_w > inner_x2 - inner_x1:
            raise ValueError(f"去耦电容排宽度 {total_w:g} 超出分区")
        row_top = a_bottom - 40
        cursor = (inner_x1 + inner_x2 - total_w) / 2
        for cap in dec:
            x0, y0, x1, y1 = cap.bbox
            w, h = x1 - x0, y1 - y0
            if not placer.try_place(cap, cursor, row_top):
                raise ValueError(f"去耦电容 {cap.ref} 放不下")
            cx = cap.x + (x0 + x1) / 2
            power_pin = next(
                (p.number for p in cap.part.pins
                 if _is_power(comp_pin_net(cap, p.number)) and comp_pin_net(cap, p.number).upper() != "GND"),
                cap.part.pins[0].number,
            )
            gnd_pin = next(
                (p.number for p in cap.part.pins
                 if comp_pin_net(cap, p.number).upper() == "GND"),
                cap.part.pins[-1].number,
            )
            power_net = comp_pin_net(cap, power_pin)
            gnd_net = comp_pin_net(cap, gnd_pin) or "GND"
            px, py = _pin_abs(cap, power_pin)
            gx, gy = _pin_abs(cap, gnd_pin)
            # 布局阶段不摆电源旗标；旗标在布线最后统一放置
            cursor += w + 28

    # 3) 晶振：竖直放，负载电容保持水平，放在晶振左侧
    for pat in [p for p in patterns if p.kind == "crystal"]:
        parts = [by_ref[r] for r in pat.parts if r in by_ref]
        if not parts:
            continue
        osc_nums = conn_pins(parts[0]) or [p.number for p in anchor.part.pins if "OSC" in p.name.upper()]
        if not osc_nums:
            continue
        target_num = osc_nums[0]
        target_y = pin_pos[target_num][1]
        side = pin_side(target_num)
        y_part = parts[0]
        y_pin = next(
            (p.number for p in y_part.part.pins
             if comp_pin_net(y_part, p.number) == comp_pin_net(anchor, target_num)),
            y_part.part.pins[0].number,
        )
        # 晶振竖直：目标脚在上，另一脚在下
        ypin = next(p for p in y_part.part.pins if p.number == y_pin)
        lx, ly = _local_offset(y_part.part, ypin)
        best = None
        for rot in (90.0, 270.0):
            _rx, ry = transform_point(lx, ly, 0, 0, rot, y_part.mirror)
            if best is None or ry > best[0]:
                best = (ry, rot)
        y_part.rotation = best[1] if best else 90.0
        y_part.bbox = _bbox(y_part.part, y_part.rotation, y_part.mirror)
        yx = a_left - 110 if side == "left" else a_right + 110
        yx = max(inner_x1 + 20, min(inner_x2 - 20, yx))
        yx0, yy0, yx1, yy1 = y_part.bbox
        ypin = next(p for p in y_part.part.pins if p.number == y_pin)
        lx, ly = _local_offset(y_part.part, ypin)
        _rx, ry = transform_point(lx, ly, 0, 0, y_part.rotation, y_part.mirror)
        y = target_y - ry
        if not placer.try_place_xy(y_part, yx - yx0, y):
            place_near(y_part, side, target_y, yx, yx + 40)
        y_left = y_part.x + y_part.bbox[0]
        y_right = y_part.x + y_part.bbox[2]
        # 两个负载电容保持水平，放在晶振左侧，分别对准晶振上/下脚
        y_pins = sorted(y_part.part.pins, key=lambda p: _pin_abs(y_part, p.number)[1], reverse=True)
        for j, comp in enumerate(parts[1:]):
            y_target = y_pins[min(j, len(y_pins) - 1)]
            cap_y = _pin_abs(y_part, y_target.number)[1]
            cap_pin = next(
                (p.number for p in comp.part.pins
                 if not _is_power(comp_pin_net(comp, p.number))),
                comp.part.pins[0].number,
            )
            cap_near = y_left - 8 if side == "left" else y_right + 8
            if not place_pin_at(comp, side, cap_y, cap_near, cap_pin):
                place_near(comp, side, cap_y, cap_near - 50, cap_near - 10)

    # 4) 上拉/下拉：贴它连接的信号脚
    for comp in components:
        if comp.x != 0 or comp.y != 0:
            continue
        if not pmap.get(comp.ref) or pmap[comp.ref].kind != "pull":
            continue
        pins = conn_pins(comp)
        if not pins:
            continue
        target_num = pins[0]
        target_y = pin_pos[target_num][1]
        side = pin_side(target_num)
        sig_pin = next(
            (p.number for p in comp.part.pins
             if not _is_power(comp_pin_net(comp, p.number))),
            comp.part.pins[0].number,
        )
        near_x = a_left - 12 if side == "left" else a_right + 12
        if not place_pin_at(comp, side, target_y, near_x, sig_pin):
            lanes = ((a_left - 70, a_left - 140, a_left - 200, a_left - 260)
                     if side == "left" else
                     (a_right + 20, a_right + 90, a_right + 150, a_right + 210))
            for x in lanes:
                if place_near(comp, side, target_y, x, x + 50):
                    break

    # 4b) 复位/去抖集群：NRST 上的按键、电容靠近上拉，形成完整复位电路
    nr_extra = [
        c for c in components
        if c.x == 0 and c.y == 0
        and any(comp_pin_net(c, p.number) == "NRST" for p in c.part.pins)
    ]
    nr_extra.sort(key=lambda c: (-c.priority, c.ref))
    for i, comp in enumerate(nr_extra):
        target_y = pin_pos.get("7", (0, 0))[1] + 80 + i * 55
        # 贴近 R101/复位上拉，形成局部簇，而不是丢到左侧远端车道
        if not place_near(comp, "left", target_y, a_left - 120, a_left - 40):
            if not place_near(comp, "left", target_y, a_left - 160, a_left - 100):
                raise ValueError(f"复位器件 {comp.ref} 放不下")

    # 5) LED 支路：没有芯片连接时放底部；有连接则贴对应脚
    branches = [p for p in patterns if p.kind == "led_branch"]
    cursor = a_left
    for pat in branches:
        r = by_ref.get(pat.parts[0])
        d = by_ref.get(pat.parts[1])
        if not r or not d or r.x != 0 or d.x != 0:
            continue
        pins = conn_pins(r) + conn_pins(d)
        if pins:
            target_num = pins[0]
            target_y = pin_pos[target_num][1]
            side = pin_side(target_num)
            place_near(r, side, target_y, a_left - 80 if side == "left" else a_right + 20, a_left - 20 if side == "left" else a_right + 80)
            place_near(d, side, target_y - 70, a_left - 80 if side == "left" else a_right + 20, a_left - 20 if side == "left" else a_right + 80)
        else:
            # 无 MCU 连接的 LED 支路放芯片右侧，避开下方去耦排
            if not placer.try_place(r, a_right + 30, a_bottom - 20):
                raise ValueError(f"LED 电阻 {r.ref} 放不下")
            if not placer.try_place(d, a_right + 30, a_bottom - 20 - (r.bbox[3] - r.bbox[1]) - 10):
                raise ValueError(f"LED {d.ref} 放不下")
            cursor = a_right + 30 + (r.bbox[2] - r.bbox[0]) + 30

    # 1) 排针：按它连接的芯片引脚侧贴边，并让连接脚与芯片脚同高
    headers = [c for c in components if pmap.get(c.ref) and pmap[c.ref].kind == "header"]
    headers.sort(key=lambda c: (-c.priority, -len(c.part.pins), c.ref))
    for idx, h in enumerate(headers):
        hx0, hy0, hx1, hy1 = h.bbox
        w = hx1 - hx0
        pairs = conn_pairs(h)
        if pairs:
            hp, ap = pairs[len(pairs) // 2]
            target_y = pin_pos[ap][1]
            side = pin_side(ap)
            hx0, hy0, hx1, hy1 = h.bbox
            allowed = (0.0, 180.0) if (hy1 - hy0) >= (hx1 - hx0) else (90.0, 270.0)
            choose_header_orientation(h, pairs, side, allowed)
            pin = next(p for p in h.part.pins if p.number == hp)
            dx, dy = _local_offset(h.part, pin)
            rx, ry = transform_point(dx, dy, 0, 0, h.rotation, h.mirror)
            hx0, hy0, hx1, hy1 = h.bbox
            x = inner_x1 - hx0 if side == "left" else inner_x2 - hx1
            x = max(region.x1, min(region.x2, x))
            y = target_y - ry
            if not placer.try_place_xy(h, x, y):
                for shift in (40, -40, 80, -80, 120, -120):
                    if placer.try_place_xy(h, x, y + shift):
                        break
                else:
                    raise ValueError(f"排针 {h.ref} 放不下")
        else:
            # 没有网络连接目标的排针：右侧排针引脚朝左（朝内）
            h.rotation = 0.0
            h.mirror = False
            h.bbox = _bbox(h.part, h.rotation, h.mirror)
            hx0, hy0, hx1, hy1 = h.bbox
            x = inner_x2 - MARGIN - hx1
            top = inner_y2 - hy1 - 100 - idx * (hy1 - hy0 + 20)
            if not placer.try_place_xy(h, x, top):
                raise ValueError(f"排针 {h.ref} 放不下")

    # 6) 其余件：底部兜底
    rest = [c for c in components if c.x == 0 and c.y == 0]
    rest.sort(key=lambda c: (0 if c.ref.upper().startswith("U") else 1, c.ref))
    if rest:
        rest_left = min(inner_x2 - 200, max(a_left + 200, inner_x1 + 180))
        # 多脚件（排针/Type-C…）：主要引脚侧朝主芯片（朝内）
        for comp in rest:
            if len(comp.part.pins) >= 4:
                w0 = comp.bbox[2] - comp.bbox[0]
                h0 = comp.bbox[3] - comp.bbox[1]
                est = (rest_left + w0 / 2.0, inner_y1 + 80 + h0 / 2.0)
                rot = inward_rotation(comp.part, target=(a_cx, a_cy), pos=est,
                                      mirror=comp.mirror)
                if abs(rot - comp.rotation) > 1e-9:
                    comp.rotation = float(rot)
                    comp.bbox = _bbox(comp.part, comp.rotation, comp.mirror)
        try:
            placer.place_row(rest, rest_left, inner_y1 + 80, inner_x2)
        except ValueError:
            # 次要器件不抢核心区；放旁边，布线连不通时由网名兜底
            for comp in rest:
                placed = False
                w = comp.bbox[2] - comp.bbox[0]
                for x in (inner_x2 - w, rest_left, inner_x1):
                    for top in (inner_y1 + 10, inner_y1 + 90, inner_y2 - 80):
                        if placer.try_place(comp, x, top):
                            placed = True
                            break
                    if placed:
                        break
                if not placed:
                    raise


def _pin_abs(comp: DesignComponent, number: str) -> tuple[float, float]:
    pin = next((p for p in comp.part.pins if p.number == number), None)
    if pin is None:
        raise ValueError(f"{comp.ref} 没有引脚 {number}")
    dx, dy = _local_offset(comp.part, pin)
    rx, ry = transform_point(dx, dy, 0, 0, comp.rotation, comp.mirror)
    # 旋转 90/270 的 cos/sin 不是精确 0/1（如 6.1e-17），引脚坐标带尾数噪声会把
    # 导线判成「非水平/垂直」而整批拒绝（plan_add_wire 要求 a[0]==b[0] 或 a[1]==b[1]）。
    # 坐标本身在 10 mil 网格上，归到 1e-4 不影响几何。
    return round(comp.x + rx, 4), round(comp.y + ry, 4)


def _pin_dir(comp: DesignComponent, number: str) -> tuple[float, float]:
    pin = next((p for p in comp.part.pins if p.number == number), None)
    if pin is None:
        return (1.0, 0.0)
    dx, dy = _local_offset(comp.part, pin)
    rx, ry = transform_point(dx, dy, 0, 0, comp.rotation, comp.mirror)
    if len(comp.part.pins) >= 2:
        all_pts = [
            transform_point(*_local_offset(comp.part, p), 0, 0, comp.rotation, comp.mirror)
            for p in comp.part.pins
        ]
        all_rx = [pt[0] for pt in all_pts]
        all_ry = [pt[1] for pt in all_pts]
        min_x, max_x = min(all_rx), max(all_rx)
        min_y, max_y = min(all_ry), max(all_ry)
        # 单排排针/连接器（如 1x20、1x4、1x2）：引脚共线且偏离符号原点，
        # 必须垂直于引脚排朝外扇出，绝不能顺着引脚排朝上下走线。
        if max_x - min_x <= 1e-6:
            perp = sum(all_rx)
            if abs(perp) > 1e-6:
                return (1.0 if perp > 0 else -1.0, 0.0)
        elif max_y - min_y <= 1e-6:
            perp = sum(all_ry)
            if abs(perp) > 1e-6:
                return (0.0, 1.0 if perp > 0 else -1.0)
        # 双排排针或双侧多脚器件（全部引脚落在左右两列或上下两行）
        if len(comp.part.pins) >= 4:
            if (max_x - min_x >= 10.0
                    and all(abs(px - min_x) <= 0.5 or abs(px - max_x) <= 0.5 for px in all_rx)):
                return (-1.0, 0.0) if abs(rx - min_x) <= 0.5 else (1.0, 0.0)
            if (max_y - min_y >= 10.0
                    and all(abs(py - min_y) <= 0.5 or abs(py - max_y) <= 0.5 for py in all_ry)):
                return (0.0, -1.0) if abs(ry - min_y) <= 0.5 else (0.0, 1.0)
        # 多脚芯片的侧边引脚必须水平出线；按引脚包围盒几何中心（而非符号原点）
        # 计算横向偏移，避免原点偏置的芯片（如 SGM5100 左脚 lx=-20、右脚 lx=+70）
        # 把一整列左侧引脚误判为上下出线。
        if len(comp.part.pins) >= 8:
            if max_x - min_x >= 40.0:
                if abs(rx - min_x) <= 0.5:
                    return (-1.0, 0.0)
                if abs(rx - max_x) <= 0.5:
                    return (1.0, 0.0)
                if abs(ry - min_y) <= 0.5:
                    return (0.0, -1.0)
                if abs(ry - max_y) <= 0.5:
                    return (0.0, 1.0)
            cx = (min_x + max_x) / 2.0
            cy = (min_y + max_y) / 2.0
            rx_c, ry_c = rx - cx, ry - cy
            if abs(rx_c) >= abs(ry_c):
                return (1.0 if rx_c > 0 else -1.0, 0.0)
            return (0.0, 1.0 if ry_c > 0 else -1.0)
    if abs(rx) >= abs(ry):
        return (1.0 if rx > 0 else -1.0, 0.0)
    return (0.0, 1.0 if ry > 0 else -1.0)


def _stub_end(x: float, y: float, dx: float, dy: float, region: Region) -> tuple[float, float]:
    for length in (STUB_LEN, 8.0, 5.0):
        ex, ey = x + dx * length, y + dy * length
        if region.contains(ex, ey):
            return ex, ey
    raise ValueError(f"引脚 ({x:g},{y:g}) 太靠分区边，放不下 stub")


def _layout_mode(spec: dict[str, Any], group_specs: list[Any]) -> str:
    """决定布局路线。

    * ``template``  —— 二级分区模板（槽位 / 串并联 / 桥式）
    * ``script``    —— 旧代价函数求解
    * ``existing``  —— 沿用已存在器件**但重新布局**：按 ``layout_groups`` 走模板，
      没有二级分区则退回脚本布局。产出的不是 ``add_component`` 而是
      ``move_component``（+ 删掉接在被移器件上的旧导线）。
    * ``rebuild``   —— **重建某个一级分区**：先按位号存在与否自动拆分，
      已存在的走 move、新建的走 add。不需要用户先手工清空分区，
      也不会碰分区外的任何东西。

    显式 ``layout_mode`` 优先；没写时按 spec 特征推断——出现 ``slots`` 或引用了
    内置模板名就走模板，否则保持旧路线，避免老 spec 行为漂移。
    """
    mode = str(spec.get("layout_mode") or "").strip().lower()
    if mode in ("template", "script", "existing", "rebuild"):
        return mode
    from .templates import TEMPLATE_MAP

    for group in group_specs:
        if not isinstance(group, dict):
            continue
        if group.get("slots") or group.get("assign"):
            return "template"
        if str(group.get("template") or "") in TEMPLATE_MAP:
            return "template"
    return "script"


def _wires_to_drop(ir: SchematicIR, page: str, refs: set[str],
                   region: Region,
                   extra_points: set[tuple[float, float]] | None = None,
                   ) -> tuple[list[str], list[str]]:
    """找出「旧导线里必须删掉的那几根」，以及「删不得的」。

    移动器件后，原图上接在它引脚上的导线全部失效：端点还停在旧坐标，
    既不属于任何器件，也会和重新布的线在图上叠成一团。

    ``extra_points`` 用来把**即将删除的旧旗标坐标**一并算进去：
    旗标不总是直接落在引脚上，它和引脚之间常有一小段引线；
    只按引脚找会漏掉这些线段，留下一堆无主的短线。

    删除范围**限定在分区内**：一根线只要有一个顶点落在分区外就拒绝删除并报错，
    而不是连带删掉隔壁电路的连线。宁可让用户先手工清理边界，也不静默扩大破坏面。
    """
    pin_xy: set[tuple[float, float]] = set(extra_points or ())
    for part in ir.parts:
        if part.page != page or part.ref not in refs:
            continue
        for pin in part.pins:
            pin_xy.add((round(pin.x, 3), round(pin.y, 3)))

    # 若 refs 覆盖了该分区内全部真实器件，属于整区重排：分区内所有旧导线（含此前
    # 残留的悬空旧总线/主干段）都应清理，避免叠在新走线上。
    region_real_refs = {
        p.ref for p in ir.parts
        if p.page == page and p.is_real and region.contains(p.x, p.y)
    }
    full_region_relayout = bool(region_real_refs) and region_real_refs.issubset(refs)

    page_wires = [w for w in ir.wires if w.page == page]
    wire_verts = {
        w.id: {(round(x, 3), round(y, 3)) for x, y in w.vertices}
        for w in page_wires
    }
    wire_inside = {
        w.id: all(region.contains(v[0], v[1]) for v in w.vertices)
        for w in page_wires
    }

    drop_ids: set[str] = set()
    blocked_ids: set[str] = set()
    if full_region_relayout:
        for w in page_wires:
            if not wire_verts[w.id]:
                continue
            if wire_inside[w.id]:
                drop_ids.add(w.id)
            elif wire_verts[w.id] & pin_xy:
                blocked_ids.add(w.id)
    else:
        # 局部重排：沿分区内导线顶点做 BFS 传播，连带清掉与被移器件/旧旗标相连的
        # 中间主干/电源竖总线，同时不碰未移动器件的连线。
        frontier = set(pin_xy)
        changed = True
        while changed:
            changed = False
            for w in page_wires:
                if w.id in drop_ids or w.id in blocked_ids:
                    continue
                if not (wire_verts[w.id] & frontier):
                    continue
                if wire_inside[w.id]:
                    drop_ids.add(w.id)
                    frontier.update(wire_verts[w.id])
                    changed = True
                else:
                    blocked_ids.add(w.id)

    drop = [w.id for w in page_wires if w.id in drop_ids]
    blocked = [
        f"{w.id}（{sum(1 for v in w.vertices if not region.contains(v[0], v[1]))} 个顶点在分区外）"
        for w in page_wires if w.id in blocked_ids
    ]
    return drop, blocked


def _flags_to_drop(ir: SchematicIR, page: str, region: Region) -> list[str]:
    """``existing`` 重排时要清掉的**旧电源旗标**（COMPONENT 记录 id）。

    旗标是单脚器件，坐标固定在引脚旁边。器件重排后旧旗标既接不上任何东西，
    也不会随器件移动——它们会变成一堆孤立符号浮在空白处（实测 P5 上 22→42 个，
    多出来的一半全是这种垃圾）。

    旗标只承载网名，删掉后布线器会按新位置重新放，所以清理是安全的。
    删除范围**限定在分区内**：分区外的旗标属于别的电路，不动。
    """
    out: list[str] = []
    for part in ir.flags:
        if part.page != page:
            continue
        if not region.contains(part.x, part.y):
            continue
        out.append(part.primitive_id)
    return out


def _template_group_map_and_direct_nets(
    layout_report: list[dict[str, Any]],
    group_specs: list[Any],
    comp_refs: set[str],
    expected: dict[str, list[str]],
    flag_templates: set[str],
    direct_nets: set[str] | None = None,
    comp_pin_counts: dict[str, int] | None = None,
) -> tuple[dict[str, str], set[str]]:
    """从模板布局报告推导布线器需要的 group_map 与级联直连网 direct_nets。

    只有 chip_container 的子块本身是独立分区（按 child_label 分桶）；opamp 等
    模板的槽位仍属于父分组，若按 child_label 拆桶会把同组器件判成跨分区，
    级间信号网因此退化成网名标签而不是导线。align_to / cascade_after 指向的
    前后级之间共享的信号网加入 direct_nets，强制按导线直连。

    约定优于配置：当 chip_container 未显式指定 wire_direct 且主芯片脚数 <= 16
    （小型功能 IC 如 NE555/LDO/DC-DC）时，默认按组内直连处理。
    """
    from .autoplan import SMALL_IC_MAX_PINS

    slot_group_map: dict[str, str] = {}
    raw_by_label = {
        str(g.get("label") or "").strip(): g
        for g in group_specs if isinstance(g, dict)
    }
    direct = {str(n) for n in (direct_nets or set()) if n}
    for group in layout_report:
        label = str(group.get("label") or "").strip()
        tpl_name = str(group.get("template") or "")
        raw_g = raw_by_label.get(label) or {}
        slots = group.get("slots") or []
        if tpl_name.startswith("chip_container"):
            for dn in (raw_g.get("direct_nets") or []):
                if dn:
                    direct.add(str(dn))
            if "wire_direct" in raw_g:
                wire_direct = bool(raw_g.get("wire_direct"))
            elif comp_pin_counts:
                _chip_refs = {
                    str(s["ref"]) for s in slots
                    if s.get("slot") == "chip" and s.get("ref") in comp_refs
                }
                wire_direct = bool(
                    _chip_refs
                    and max(comp_pin_counts.get(r, 999) for r in _chip_refs) <= SMALL_IC_MAX_PINS
                )
            else:
                wire_direct = False
            if wire_direct:
                # 小型功能 IC：整块容器共享父标签，组内信号网全部直连。
                for slot in slots:
                    ref = slot.get("ref")
                    if ref in comp_refs:
                        slot_group_map[ref] = label
            else:
                for slot in slots:
                    ref = slot.get("ref")
                    if ref not in comp_refs:
                        continue
                    child = str(slot.get("child_label") or "").strip()
                    slot_group_map[ref] = child or label
                chip_refs = {
                    str(s["ref"]) for s in slots
                    if s.get("slot") == "chip" and s.get("ref") in comp_refs
                }
                radial_refs = {
                    str(s["ref"]) for s in slots
                    if s.get("radial") and s.get("ref") in comp_refs
                }
                if chip_refs and radial_refs:
                    for net, pins in expected.items():
                        if net in flag_templates or is_power(net):
                            continue
                        rp = {str(p).split(".", 1)[0] for p in pins}
                        if (rp & chip_refs) and (rp & radial_refs):
                            direct.add(net)
        else:
            for slot in slots:
                ref = slot.get("ref")
                if ref in comp_refs:
                    slot_group_map[ref] = label
    refs_by_label: dict[str, set[str]] = {}
    row_by_label: dict[str, int | None] = {}
    for group in layout_report:
        label = str(group.get("label") or "").strip()
        row_by_label[label] = group.get("chain_row")
        refs_by_label[label] = {
            str(slot["ref"])
            for slot in (group.get("slots") or [])
            if slot.get("ref") in comp_refs
        }
    for g in group_specs:
        if not isinstance(g, dict):
            continue
        tgt = str(g.get("align_to") or g.get("cascade_after") or "").strip()
        if not tgt:
            continue
        g_label = str(g.get("label") or "").strip()
        # 多排并排级联链：换行衔接（上排右端 -> 下排左端）走匹配网名标签，
        # 不强拉横穿整区的回行长导线；同排相邻级继续走直连导线。
        row_g = row_by_label.get(g_label)
        row_t = row_by_label.get(tgt)
        if row_g is not None and row_t is not None and row_g != row_t:
            continue
        gref = refs_by_label.get(g_label, set())
        tref = refs_by_label.get(tgt, set())
        for net, pins in expected.items():
            if net in flag_templates or is_power(net):
                continue
            rp = {str(p).split(".", 1)[0] for p in pins}
            if (rp & gref) and (rp & tref):
                direct.add(net)
    return slot_group_map, direct


def build_design_plan(project: Project, spec: dict[str, Any], route_nets: bool = True,
                      region_override: Region | None = None,
                      allow_existing_refs: set[str] | None = None) -> DesignPlan:
    ir = build_ir(project)
    page = str(spec.get("page") or "")
    region_ref = str(spec.get("region") or "")
    raw_comps = spec.get("components")
    nets = spec.get("nets")
    plan = DesignPlan(project=project, page=page, region=None, components=[], nets={}, edit_spec={}, expected_nets={})  # type: ignore[arg-type]
    # 先定模式：后面所有 early-return 都要带上它，否则报告里显示成 script
    plan.layout_mode = _layout_mode(spec, spec.get("layout_groups") or spec.get("groups") or [])

    if not isinstance(raw_comps, list) or not raw_comps:
        plan.errors.append("components 必须是非空数组")
        return plan
    # 纯重排（existing）允许不给 nets：只是挪位置，不必重新声明连接关系。
    if not isinstance(nets, dict) or not nets:
        nets = {}
        if plan.layout_mode != "existing":
            plan.errors.append("nets 必须是非空对象")
            return plan

    from .autoplan import (
        assess_design_quality,
        auto_detect_opamp_cascades,
        expand_multi_unit_spec,
        infer_layout_groups,
    )
    spec, _mu_notes = expand_multi_unit_spec(ir, spec)
    raw_comps = spec.get("components")
    nets = spec.get("nets") or {}
    if _mu_notes:
        plan.warnings.extend(_mu_notes)

    if region_override is not None:
        # 模块替换：在「模块自己的子区域」里复用整套布局/布线，但那个子区域
        # 并不是页面上真实存在的 RECT 分区（落盘时归到包含它的真实分区里）。
        region = region_override
        page = page or region.page
    else:
        region = next((r for r in ir.regions if (r.id == region_ref or r.label == region_ref) and (not page or r.page == page)), None)
    if region is None:
        plan.errors.append(f"找不到分区：{region_ref!r}；先用 schpage.py 建页/分区")
        return plan
    plan.region = region
    plan.page = region.page

    components: list[DesignComponent] = []
    seen_refs: set[str] = set()
    for idx, raw in enumerate(raw_comps, start=1):
        if not isinstance(raw, dict):
            plan.errors.append(f"components[{idx}] 不是对象")
            continue
        ref = str(raw.get("ref") or "").strip()
        template_ref = str(raw.get("template") or "").strip()
        final_ref = str(raw.get("final_ref") or ref).strip()
        want_part = str(raw.get("template_part_id") or raw.get("unit") or "").strip()
        library = raw.get("library") if isinstance(raw.get("library"), dict) else None
        if library and library.get("source") != "library":
            library = None
        existing = bool(raw.get("existing")) or (
            plan.layout_mode == "existing" and not template_ref and not library
        )
        if not ref:
            plan.errors.append(f"components[{idx}] 需要 ref")
            continue
        if ref in seen_refs:
            plan.errors.append(f"位号重复：{ref}")
            continue
        if existing:
            # 优先在目标图页与目标分区内按 (ref, want_part) 定位，避免跨页多单元误拿到别的页的单元
            page_hits = [p for p in ir.real_parts if p.ref == ref and p.page == region.page]
            if not page_hits:
                page_hits = [p for p in ir.real_parts if p.ref == ref]
            template = None
            if want_part and page_hits:
                template = next((p for p in page_hits if p.part_id == want_part), None)
                if template is None:
                    suf = want_part.lstrip(".")
                    template = next(
                        (p for p in page_hits
                         if p.part_id.endswith("." + suf) or p.part_id.split(".")[-1] == suf),
                        None,
                    )
            if template is None and page_hits:
                in_reg = [p for p in page_hits if region.contains(p.x, p.y)]
                template = (in_reg[0] if in_reg else page_hits[0])
            if template is None or not template.is_real:
                plan.errors.append(f"existing 找不到已放置器件：{ref}")
                continue
            seen_refs.add(ref)
            rotation = float(raw.get("rotation", template.rotation) or 0)
            value = str(raw.get("value") if raw.get("value") is not None else template.value)
            components.append(DesignComponent(
                ref=ref, template=ref, value=value, part=template,
                rotation=template.rotation, bbox=_bbox(template, template.rotation, template.mirror),
                mirror=template.mirror, existing=True,
                x=template.x, y=template.y,
                template_part_id=template.part_id,
                unique_id=str((template.properties or {}).get("Unique ID") or ""),
            ))
            continue
        if library:
            if not template_ref:
                template_ref = ref
            if ir.part_by_ref(ref):
                plan.errors.append(f"位号重复：{ref}")
                continue
            part = _part_from_geometry(ref, str(raw.get("value") or ""), library)
            if part is None:
                plan.errors.append(f"library 没有可用引脚：{ref}")
                continue
            seen_refs.add(ref)
            rotation = float(raw.get("rotation", 0) or 0)
            components.append(DesignComponent(
                ref=ref, template=template_ref, value=part.value, part=part,
                rotation=rotation, bbox=_bbox(part, rotation, part.mirror),
                mirror=bool(raw.get("mirror", False)), library=library,
            ))
            continue
        if not template_ref:
            plan.errors.append(f"components[{idx}] 需要 ref 和 template（或 library）")
            continue
        candidates = [p for p in ir.parts if p.ref == template_ref and p.is_real]
        if not candidates and template_ref:
            candidates = [p for p in ir.parts if p.part_id == template_ref and p.is_real]
        template = None
        if want_part:
            template = next((p for p in candidates if p.part_id == want_part), None)
            if template is None:
                suffix = want_part.lstrip(".")
                template = next((p for p in candidates
                                 if p.part_id.endswith("." + suffix)
                                 or p.part_id.split(".")[-1] == suffix), None)
            if template is None:
                plan.errors.append(
                    f"模板 {template_ref!r} 没有单元 {want_part!r}；可用："
                    f"{'、'.join(sorted(p.part_id for p in candidates)) or '无'}")
                continue
        else:
            template = candidates[0] if candidates else None
        if template is None or not template.is_real:
            plan.errors.append(f"找不到模板：{template_ref!r}")
            continue

        check_ref = final_ref or ref
        from .chipcheck import is_compatible_multi_unit, same_board_parts_by_ref, shared_unique_id_for_ref
        existing_hits = same_board_parts_by_ref(ir, check_ref, target_page=region.page)
        comp_uid = str(raw.get("unique_id") or "").strip()
        if existing_hits and check_ref not in (allow_existing_refs or set()):
            if plan.layout_mode == "rebuild":
                outside = [
                    p for p in existing_hits
                    if p.page != region.page or not region.contains(p.x, p.y)
                ]
            else:
                outside = list(existing_hits)
            if outside:
                ok_mu, mu_reason = is_compatible_multi_unit(outside, template)
                if not ok_mu:
                    if plan.layout_mode == "rebuild":
                        plan.errors.append(
                            f"位号重复：{check_ref} 已存在于目标分区外（{outside[0].page}），"
                            f"且无法作为同一多单元芯片合并（{mu_reason}）"
                        )
                    else:
                        plan.errors.append(f"位号重复：{check_ref}（{mu_reason}）")
                    continue
                # 合法的跨页/跨区多单元放置：自动继承已有单元的 Unique ID 并锁定 part_id
                inherited_uid = shared_unique_id_for_ref(ir, check_ref, target_page=region.page)
                if inherited_uid:
                    if comp_uid and comp_uid != inherited_uid:
                        plan.errors.append(
                            f"{check_ref} 的 unique_id={comp_uid!r} 与已有跨页单元的 "
                            f"Unique ID={inherited_uid!r} 不一致"
                        )
                        continue
                    comp_uid = inherited_uid
                if not want_part:
                    want_part = template.part_id
        seen_refs.add(ref)
        rotation = float(raw.get("rotation", _default_rotation(ref, template)) or 0)
        value = str(raw.get("value") if raw.get("value") is not None else template.value)
        components.append(DesignComponent(
            ref=ref, template=template_ref, value=value, part=template,
            rotation=rotation, bbox=_bbox(template, rotation, template.mirror),
            mirror=template.mirror, final_ref=final_ref,
            template_part_id=(template.part_id if want_part else ""),
            unique_id=comp_uid,
        ))

    if plan.errors:
        return plan
    for comp in components:
        comp.priority = _priority_of(comp.ref, comp.part)
    plan.components = components

    # 「一级分区一主芯片」提示：同区有多个 U/IC 时，布局器只会把其中一个当
    # anchor（其余像外围件摆——比如两颗同型号 LDO）。建议拆分区 / 用 layout_groups。
    from .semantics import is_chip as _is_chip
    _chips = sorted({(c.final_ref or c.ref) for c in components
                     if _is_chip(replace(c.part, ref=(c.final_ref or c.ref)))})
    if len(_chips) > 1:
        plan.warnings.append(
            f"一级分区 {region.label or region.id} 内有 {len(_chips)} 个主芯片"
            f"（{'、'.join(_chips[:8])}）；布局只把其中一个当 anchor，建议一区一主芯片"
            "（拆分区，或用 layout_groups 划二级分区各放一颗）")

    total_pins = sum(len(c.part.pins) for c in components)
    tier, tw, th = region_size_for_pins(total_pins)
    if region.width + 1e-6 < tw or region.height + 1e-6 < th:
        plan.warnings.append(
            f"分区 {region.label or region.id} 为 {region.width:g}×{region.height:g}，"
            f"按 {total_pins} 脚建议 {tier} {tw:g}×{th:g}"
        )

    # 分区规范校验（references/partition-guide.md）：二级分组覆盖/互斥/命名/阈值。
    # 结构性错误直接拦下（不进入布局），规范类 warning 进 plan.warnings；
    # spec 里写 "partition_policy": "strict" 时规范类 warning 升级为 error。
    from .partition_rules import validate_spec_partitions
    for _pi in validate_spec_partitions(spec, [c.ref for c in components],
                                        region_label=region.label or region.id):
        plan.partition_issues.append(_pi.to_dict())
        (plan.errors if _pi.severity == "error" else plan.warnings).append(_pi.message)
    if plan.errors:
        return plan

    # 校验网表引脚存在
    comp_by_ref = {c.ref: c for c in components}
    expected: dict[str, list[str]] = {}
    topology_nets: dict[str, list[str]] = {}
    for net, pins in nets.items():
        if not isinstance(pins, list) or not pins:
            continue
        normalized_all = []
        for item in pins:
            text = str(item)
            if "." in text:
                ref, num = text.split(".", 1)
                if ref in comp_by_ref and any(p.number == num for p in comp_by_ref[ref].part.pins):
                    normalized_all.append(f"{ref}.{num}")
        if normalized_all:
            topology_nets[str(net)] = normalized_all
        if len(pins) < 2:
            continue
        normalized = []
        for item in pins:
            text = str(item)
            if "." not in text:
                plan.errors.append(f"网络 {net} 的引脚 {text!r} 不是 REF.PIN")
                continue
            ref, num = text.split(".", 1)
            comp = comp_by_ref.get(ref)
            if comp is None:
                plan.errors.append(f"网络 {net} 引用了未放置器件 {ref}")
                continue
            if not any(p.number == num for p in comp.part.pins):
                plan.errors.append(f"网络 {net} 引用了不存在的引脚 {text}")
                continue
            normalized.append(f"{ref}.{num}")
        if normalized:
            expected[str(net)] = normalized

    if plan.errors:
        return plan
    plan.expected_nets = {}
    final_by_ref = {c.ref: (c.final_ref or c.ref) for c in components}
    for net, pins in expected.items():
        mapped: list[str] = []
        for pin in pins:
            ref, num = pin.split(".", 1)
            mapped_pin = f"{final_by_ref.get(ref, ref)}.{num}"
            if mapped_pin not in mapped:
                mapped.append(mapped_pin)
        plan.expected_nets[net] = mapped

    patterns = detect_patterns(
        [replace(c.part, ref=c.ref) for c in components], expected
    )
    plan.patterns = patterns
    pmap_prio = pattern_map(patterns)
    for comp in components:
        pat = pmap_prio.get(comp.ref)
        if pat and pat.kind == "decoupling":
            comp.priority = 90
        elif pat and pat.kind == "crystal":
            comp.priority = 80
        elif pat and pat.kind == "pull":
            comp.priority = 65
        elif pat and pat.kind == "led_branch":
            comp.priority = 55
        elif pat and pat.kind == "header":
            comp.priority = 30

    group_map: dict[str, str] = {}
    for group in (spec.get("layout_groups") or spec.get("groups") or []):
        label = str(group.get("label") or "").strip()
        for ref in group.get("members", []):
            if label and ref in comp_by_ref:
                group_map[ref] = label

    group_specs = spec.get("layout_groups") or spec.get("groups") or []
    layout_mode = plan.layout_mode

    all_existing = all(c.existing for c in components) and len(components) == len(raw_comps)
    # ``existing`` 模式 = 「沿用已存在的器件，但重新布局」。
    # 和 `existing: true` 的区别：后者是"位置不动，只补布线"。
    relayout = layout_mode in ("existing", "rebuild")
    if layout_mode == "existing" and not all_existing:
        plan.errors.append(
            "layout_mode=existing 要求所有器件都标 existing: true"
            "（要新建器件请用 template / script 模式，或用 rebuild 自动判断）"
        )
        return plan
    pinned = all_existing and not relayout

    # ``rebuild``：重建**一个一级分区**。整个分区会被 clear_region 清掉后重放，
    # 所以 spec 里的器件**一律按新建处理**（不能标 existing——那会生成 move_component，
    # 而目标器件已被清空）。用户的 spec 不必区分新旧，同一份跑两次都成立。
    if layout_mode == "rebuild":
        for raw in raw_comps:
            if isinstance(raw, dict):
                raw.pop("existing", None)
        all_existing = False
        relayout = True
        pinned = False
        plan.warnings.append("rebuild：整个分区清空后重放，全部器件按新建处理")

    # 实际用哪种求解方式。``existing`` 只是"沿用已存在器件"这个维度，
    # 与"用模板还是脚本求解"是两件事：给了二级分区就用模板，否则先尝试纯网表
    # 自动推导模板（auto_layout 默认开启），推不出或模板放不下时安全回退脚本布局。
    explicit_mode = str(spec.get("layout_mode") or "").strip().lower()
    raw_group_specs = list(group_specs)
    auto_used = False
    if (
        not group_specs
        and spec.get("auto_layout", True)
        and explicit_mode != "script"
        and not pinned
    ):
        inferred, auto_notes = infer_layout_groups(
            components, topology_nets, {f.value for f in ir.flags}, patterns,
        )
        if inferred:
            group_specs = inferred
            plan.auto_layout_groups = inferred
            auto_used = True
            plan.warnings.extend(auto_notes)
            if plan.layout_mode == "script":
                plan.layout_mode = "template"
                layout_mode = "template"

    solver_mode = "template" if (layout_mode == "template"
                                 or (relayout and group_specs)) else "script"
    if relayout and solver_mode != "template":
        plan.warnings.append(f"layout_mode={layout_mode} 未给 layout_groups，改用脚本布局重排")

    tpl_wire_hints: dict[str, list[list[tuple[float, float]]]] = {}
    if not pinned and solver_mode == "template":
        # 模板模式：先补齐未显式声明的运放级联对齐，再由槽位决定相对位置、组间拼装
        from .templates import TemplateError, net_pin_groups, plan_layout

        group_specs = auto_detect_opamp_cascades(
            group_specs, components, topology_nets, {f.value for f in ir.flags},
        )
        try:
            tpl_result = plan_layout(
                group_specs, components, topology_nets, region,
                net_groups=net_pin_groups(ir, page=region.page),
                chain_max_per_row=int(spec.get("chain_max_per_row") or 0),
            )
            tpl_wire_hints = dict(tpl_result.wire_hints or {})
            plan.layout_report = tpl_result.report
            plan.warnings.extend(tpl_result.warnings)
        except TemplateError as exc:
            if auto_used:
                plan.warnings.append(f"自动推导模板未能放下，已回退脚本布局：{exc}")
                solver_mode = "script"
                group_specs = []
                plan.auto_layout_groups = []
                plan.layout_mode = explicit_mode or "script"
                layout_mode = plan.layout_mode
            else:
                plan.errors.append(str(exc))
                return plan

    routed = None
    if not pinned and solver_mode != "template":
        try:
            anchor = max(components, key=lambda c: len(c.part.pins))
            led_branches = [p for p in patterns if p.kind == "led_branch"]
            if led_branches and len(led_branches) * 2 == len(components):
                _place_led_array(components, patterns, region)
            elif len(anchor.part.pins) >= BEST_LAYOUT_MIN_PINS:
                # 多候选布局：每组间距都真跑一遍布线，按结果打分取最优
                picked = _best_layout(components, patterns, region, expected,
                                      spec, {f.value for f in ir.flags}, group_map)
                if picked is None:
                    # 所有间距候选都摆不下：退回行式布局（routed 留空，稍后按最终坐标布线）
                    _place(components, region, expected)
                    plan.warnings.append("多候选布局都放不下，退回行式布局")
                else:
                    plan.power_flag_slots, routed = picked
            else:
                _place(components, region, expected)
        except ValueError as exc:
            plan.errors.append(str(exc))
            return plan

    groups = _collect_layout_groups(spec, components)
    if not pinned and solver_mode != "template":
        if spec.get("partition_layout"):
            # 新架构：每个逻辑分区独立布局，再按 zone 组装
            from .partition import PartitionEngine
            engine = PartitionEngine(topology_nets)
            layouts = engine.assemble(engine.layout_groups(
                groups,
                fallback=lambda g: _arrange_group_optimal(g, expected),
            ))
            for p in layouts:
                for f in p.flags:
                    plan.power_flag_slots.append({
                        "net": f.net, "ref": f.ref, "pin": f.pin,
                        "x": f.x, "y": f.y, "rotation": f.rotation,
                    })
        else:
            for g in groups:
                if not _arrange_group_two_terminal(g, topology_nets):
                    _arrange_group_optimal(g, expected)
            _pack_layout_groups(groups, components, region)
            _apply_group_zones(spec, components)
        # 最后把越界器件夹回分区内，避免模板/zone 组合把锚点推出图纸
        for comp in components:
            x0, y0, x1, y1 = comp.bbox
            comp.x = min(max(comp.x, region.x1 + MARGIN - x0), region.x2 - MARGIN - x1)
            comp.y = min(max(comp.y, region.y1 + MARGIN - y0), region.y2 - MARGIN - y1)
    plan.layout_groups = [
        {k: v for k, v in g.items() if k != "comps"} for g in groups
    ]

    ops: list[dict[str, Any]] = []
    for comp in components:
        if comp.library:
            item = (comp.library.get("item") or {})
            plan.library_placements.append({
                "page": region.page,
                "schematic": region.page.split("/", 1)[0],
                "page_name": os.path.splitext(os.path.basename(
                    next(p.path for p in project.pages if p.key == region.page)
                ))[0],
                "ref": comp.ref,
                "libraryUuid": item.get("libraryUuid", ""),
                "name": item.get("name", ""),
                "x": comp.x,
                "y": comp.y,
                "rotation": comp.rotation,
                "mirror": comp.mirror,
            })
            continue
        if comp.existing:
            if relayout:
                # 重新布局：按精确的 comp.part 比对（兼容跨页多单元同位号），位置真变了才写覆盖记录
                was = comp.part
                moved = (
                    was is None
                    or abs(was.x - comp.x) > 0.01
                    or abs(was.y - comp.y) > 0.01
                    or abs((was.rotation or 0) - comp.rotation) > 0.01
                    or bool(was.mirror) != bool(comp.mirror)
                )
                if moved:
                    mv_op: dict[str, Any] = {
                        "op": "move_component",
                        "ref": comp.ref,
                        "x": comp.x,
                        "y": comp.y,
                        "rotation": comp.rotation,
                        "mirror": comp.mirror,
                        "region": region.label or region.id,
                    }
                    if was is not None and getattr(was, "primitive_id", ""):
                        mv_op["id"] = was.primitive_id
                    if comp.template_part_id or (was is not None and getattr(was, "part_id", "")):
                        mv_op["part_id"] = comp.template_part_id or was.part_id
                    ops.append(mv_op)
            continue
        op = {
            "op": "add_component",
            "template": comp.template,
            "ref": comp.final_ref or comp.ref,
            "value": comp.value,
            "x": comp.x,
            "y": comp.y,
            "rotation": comp.rotation,
            "mirror": comp.mirror,
        }
        if comp.template_part_id:
            op["template_part_id"] = comp.template_part_id
        if comp.unique_id:
            op["unique_id"] = comp.unique_id
        ops.append(op)

    if layout_mode == "rebuild":
        # 分区重建：**先整体清空该分区**，再按新布局重放。
        #
        # 为什么必须显式清空而不是逐个 move/add：
        # ① 新建器件会和分区内残留的同名器件撞位号；
        # ② 重建后**不再需要的**旧器件（上次布局多出来的）靠 move 删不掉；
        # ③ 旧导线/旗标停在旧坐标，会和重布的线叠成一团。
        # `clear_region` 一次处理这三件事，且严格按分区边界，区外一律不动。
        ops.insert(0, {
            "op": "clear_region",
            "region": region.label or region.id,
            "keep_refs": [],          # 重建会重新放置全部器件，无需保留
        })
        # 清空已把器件删了，后续不能再发 move_component（目标已不存在）。
        ops = [o for o in ops if o.get("op") != "move_component"]
        plan.warnings.append(
            f"rebuild：先清空分区 {region.label or region.id}，"
            f"再重新放置 {len(components)} 个器件"
        )

    if relayout and layout_mode != "rebuild":
        # 先删旧线、旧旗标，再布线：它们都还停在旧坐标，留着会和重新布的线叠在一起。
        # 删除范围限定在分区内，越界的线报告出来让用户自己处理。
        # rebuild 分支已经用 clear_region 整体清过一遍，这里跳过以免重复删除。
        moved_refs = {c.ref for c in components if c.existing}
        stale_flags = _flags_to_drop(ir, region.page, region)
        # 旧旗标的坐标也要算进"该删哪些线"：旗标和引脚之间常有一小段引线，
        # 只按引脚找会漏掉它们，留下一堆无主短线。
        flag_pts = {(round(f.x, 3), round(f.y, 3))
                    for f in ir.flags
                    if f.page == region.page and f.primitive_id in set(stale_flags)}
        drop, blocked = _wires_to_drop(ir, region.page, moved_refs, region,
                                       extra_points=flag_pts)
        for wire_id in drop:
            ops.append({"op": "delete_wire", "wire": wire_id})
        if blocked:
            plan.warnings.append(
                "以下旧导线接在被移动器件上、但伸出了分区，未删除（请手工清理）："
                + "、".join(blocked)
            )
        for cid in stale_flags:
            ops.append({"op": "delete_component", "id": cid})
        if stale_flags:
            plan.warnings.append(
                f"清理分区内 {len(stale_flags)} 个旧电源旗标，布线器会按新位置重放"
            )

    group_map: dict[str, str] = {}
    for group in (spec.get("layout_groups") or spec.get("groups") or []):
        label = str(group.get("label") or "").strip()
        for ref in group.get("members", []):
            if label and ref in comp_by_ref:
                group_map[ref] = label
    # 模板模式下 members 可以由 slots 推导，而布线器要靠 group_map 判断「跨二级分区」；
    # 漏掉会让排针到芯片数百单位的连接退化成一条横穿全图的导线，而不是网名。
    #
    # 容器的子块**本身就是一个独立分区**，所以带孩子名的 slot 要按子块名登记，
    # 而不是统统记到容器名下——否则布线器以为它们同组，会把跨侧的长连接硬画成导线。
    direct_nets: set[str] = {str(n) for n in (spec.get("direct_nets") or []) if n}
    from .patterns import is_synthesizable_flag_net
    flag_templates = {f.value for f in ir.flags}
    has_pwr_flag = any(not is_gnd(v) for v in flag_templates)
    has_gnd_flag = any(is_gnd(v) for v in flag_templates)
    for nn in list(expected) + list(topology_nets):
        if nn in flag_templates or not is_synthesizable_flag_net(nn):
            continue
        if (is_gnd(nn) and has_gnd_flag) or (not is_gnd(nn) and has_pwr_flag):
            flag_templates.add(nn)
    slot_group_map, direct_nets = _template_group_map_and_direct_nets(
        plan.layout_report,
        group_specs if solver_mode == "template" else [],
        set(comp_by_ref),
        expected,
        flag_templates,
        direct_nets,
        comp_pin_counts={c.ref: len(c.part.pins) for c in components},
    )
    group_map.update(slot_group_map)

    if route_nets:
        # 收集工程中在当前分区之外仍有引脚的网络名（跨区/跨页网必须在直连导线上保留网名）
        external_nets: set[str] = set()
        try:
            proj_nl = solve(ir, project.universal)
            local_refs = set(comp_by_ref)
            for nn, eps in proj_nl.nets.items():
                if any(ep.rsplit("-", 1)[0] not in local_refs for ep in eps):
                    external_nets.add(str(nn))
        except Exception:
            pass
        if routed is None:
            from .router import route  # 延迟导入，避免 router -> design 的循环依赖
            slot_rects = [
                (s["x"] - 12, s["y"] - 12, s["x"] + 12, s["y"] + 12)
                for s in plan.power_flag_slots
            ]
            routed = route(
                components, expected, region, flag_templates,
                extra_rects=slot_rects, groups=group_map,
                flag_slots=plan.power_flag_slots,
                direct_nets=direct_nets,
                wire_hints=tpl_wire_hints,
                external_nets=external_nets,
            )
        ops.extend(routed.operations)
        plan.warnings.extend(routed.warnings)
        if routed.label_nets:
            plan.warnings.append(
                "退回网名标签的网络：" + "、".join(sorted(routed.label_nets))
            )
        plan.quality = assess_design_quality(
            plan,
            routed,
            raw_group_specs if raw_group_specs else group_specs,
            components,
            expected,
            flag_templates,
        )
    else:
        plan.warnings.append("仅布局，未布线")

    if route_nets:
        # 单脚端口网（如 DO0/CLK+ 这类只有 1 个脚的模块边界网）：路由器只布 >=2 脚
        # 的网，这里补一小段 stub + 网名（有同名旗标符号的电源网用旗标），
        # 否则重建后这些端口没有名字/没连上（曾导致跨页标签悬空）。
        # 这些 stub 是布完线才补的——必须避让已有导线/引脚（否则会和别的网短接，
        # 实测 U1 的 NRST 走线落到 KEY stub 端点，触发 L0.NET_CONFLICT）。
        flag_nets = set(flag_templates)
        comp_bodies: list[tuple[str, tuple[float, float, float, float]]] = []
        for other in components:
            bb = body_bbox(other.part, other.rotation, other.mirror)
            if bb is not None:
                comp_bodies.append((
                    other.ref,
                    (bb[0] + other.x, bb[1] + other.y, bb[2] + other.x, bb[3] + other.y),
                ))

        def _stub_blocked(ax, ay, bx, by) -> bool:
            for o in ops:
                if o.get("op") == "add_wire":
                    pts = o.get("points") or []
                    for p1, p2 in zip(pts, pts[1:]):
                        if (max(min(ax, bx), min(p1[0], p2[0])) <=
                                min(max(ax, bx), max(p1[0], p2[0])) + 1e-6 and
                                max(min(ay, by), min(p1[1], p2[1])) <=
                                min(max(ay, by), max(p1[1], p2[1])) + 1e-6):
                            return True
                elif o.get("op") == "add_flag":
                    fx, fy = float(o.get("x", 0)), float(o.get("y", 0))
                    if (min(ax, bx) - 1 <= fx <= max(ax, bx) + 1 and
                            min(ay, by) - 1 <= fy <= max(ay, by) + 1):
                        return True
            for _ref, (rx0, ry0, rx1, ry1) in comp_bodies:
                if (max(min(ax, bx), rx0) <= min(max(ax, bx), rx1) + 1e-6 and
                        max(min(ay, by), ry0) <= min(max(ay, by), ry1) + 1e-6):
                    return True
            for other in components:
                for pin in other.part.pins:
                    try:
                        px, py = _pin_abs(other, pin.number)
                    except (AttributeError, ValueError, StopIteration, IndexError):
                        continue
                    if abs(px - ax) < 0.5 and abs(py - ay) < 0.5:
                        continue
                    if (min(ax, bx) - 0.6 <= px <= max(ax, bx) + 0.6 and
                            min(ay, by) - 0.6 <= py <= max(ay, by) + 0.6):
                        return True
            return False

        # 预计算每个器件同侧单脚信号端口的最大网名字符数，使同侧一排扇出线齐刷刷等长且足够容纳文字
        side_max_chars: dict[tuple[str, tuple[float, float]], int] = {}
        for net, pins in topology_nets.items():
            if len(pins) != 1 or net in flag_nets:
                continue
            ref, num = pins[0].split(".", 1)
            comp = comp_by_ref.get(ref)
            if comp is None:
                continue
            try:
                dd = _pin_dir(comp, num)
            except (IndexError, StopIteration, AttributeError, ValueError):
                continue
            k = (ref, dd)
            side_max_chars[k] = max(side_max_chars.get(k, 0), len(net))

        for net, pins in topology_nets.items():
            if len(pins) != 1:
                continue
            ref, num = pins[0].split(".", 1)
            comp = comp_by_ref.get(ref)
            if comp is None:
                continue
            try:
                x, y = _pin_abs(comp, num)
                dx, dy = _pin_dir(comp, num)
            except (IndexError, StopIteration, AttributeError, ValueError):
                continue
            placed = False
            # 单脚端口（含电源/接地与信号网名）：统一先沿引脚出线方向顺线直出，反方向放最后且禁止穿体
            dirs = [(dx, dy), (-dy, dx), (dy, -dx), (-dx, -dy)]
            is_flag = net in flag_nets
            if is_flag:
                len_cands = (STUB_LEN, 8.0, 5.0)
            else:
                # 信号端口扇出线：按同侧最长网名估算长度（30~40 单位），放不下时逐级回退
                mc = side_max_chars.get((ref, (dx, dy)), len(net))
                want = min(40.0, max(30.0, round((mc * 5.0 + 6.0) / 5.0) * 5.0))
                len_cands = tuple(dict.fromkeys((want, 35.0, 30.0, 25.0, 20.0, 15.0, STUB_LEN, 8.0, 5.0)))
            for sdx, sdy in dirs:
                for length in len_cands:
                    bx, by = x + sdx * length, y + sdy * length
                    if not region.contains(bx, by):
                        continue
                    # 端头沿外伸方向多探测 6 单位净距（仅在较长扇出线时启用），
                    # 避免扇出端头仅隔 1 单位紧贴相邻异网竖线造成视觉粘连。
                    tip_pad = 6.0 if (not is_flag and length >= 20.0) else 0.0
                    if _stub_blocked(x, y, bx + sdx * tip_pad, by + sdy * tip_pad):
                        continue
                    if is_flag:
                        ops.append({"op": "add_wire", "points": [[x, y], [bx, by]], "net": ""})
                        ops.append({"op": "add_flag", "template": net, "net": net,
                                    "x": bx, "y": by,
                                    "rotation": flag_rotation(net, sdx, sdy)})
                    else:
                        ops.append({"op": "add_wire", "points": [[x, y], [bx, by]], "net": net, "stub": True})
                    placed = True
                    break
                if placed:
                    break
            if not placed:
                plan.warnings.append(f"单脚端口 {net}：stub 各方向都被占，已跳过（保留悬空）")

    plan.edit_spec = {"page": region.page, "region": region.label or region.id, "operations": ops}
    return plan


def verify_design(project: Project, expected: dict[str, list[str]]) -> list[str]:
    """按“谁和谁连在一起”比对，不依赖网名。"""
    ir = build_ir(project)
    nl = solve(ir)
    pin_group: dict[str, frozenset[str]] = {}
    groups: list[frozenset[str]] = []
    for pins in nl.nets.values():
        g = frozenset(pins)
        groups.append(g)
        for p in g:
            pin_group[p] = g
    for pins in nl.unnamed:
        g = frozenset(pins)
        groups.append(g)
        for p in g:
            pin_group[p] = g
    for pins in nl.conflicts.values():
        g = frozenset(pins)
        groups.append(g)
        for p in g:
            pin_group[p] = g

    errors: list[str] = []
    expected_groups: list[tuple[str, frozenset[str]]] = []
    for net, pins in expected.items():
        actual = {p.replace(".", "-", 1) for p in pins}
        missing = [p for p in actual if p not in pin_group]
        if missing:
            errors.append(f"{net}: 引脚未出现在网表中：{', '.join(sorted(missing))}")
            continue
        gs = {pin_group[p] for p in actual}
        if len(gs) != 1:
            errors.append(f"{net}: 引脚没有连成同一个网络")
            continue
        g = next(iter(gs))
        expected_groups.append((net, g))

    for i, (net_a, g_a) in enumerate(expected_groups):
        for net_b, g_b in expected_groups[i + 1:]:
            if g_a & g_b:
                errors.append(f"{net_a} 与 {net_b} 被短接")
    return errors
