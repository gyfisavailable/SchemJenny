"""SchemJenny — 电路语义中间表示（Circuit Semantic Layer）

把“元件-引脚-网络”的网表提升成老师建议的三级结构：

1. 元件级：ref / type / pins / role / function / importance / confidence / evidence
2. 功能模块级：MCU_CORE / CLOCK / RESET / POWER_DECOUPLING / LED / HEADER ...
3. 分区级：人工 RECT 分区（可嵌套）

这里只做语义与相对布局意图，不写坐标、不碰 EPRJ3。布局引擎再把
Layout Intent 求解成实际几何。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from . import Project, build_ir, solve
from .ir import Part, Region
from .patterns import Pattern, detect_patterns, is_power


SEMANTIC_SCHEMA = "schemjenny.semantic_ir/1"
INTENT_SCHEMA = "schemjenny.layout_intent/1"


@dataclass
class SemanticResult:
    semantic: dict[str, Any]
    intent: dict[str, Any]
    issues: list[str] = field(default_factory=list)


def _pin_net_map(nets: dict[str, list[str]]) -> dict[tuple[str, str], str]:
    out: dict[tuple[str, str], str] = {}
    for net, pins in nets.items():
        for item in pins:
            if "." in item:
                ref, num = item.split(".", 1)
            elif "-" in item:
                ref, num = item.rsplit("-", 1)
            else:
                continue
            out[(ref, num)] = net
    return out


def _nets_of(part: Part, pin_net: dict[tuple[str, str], str]) -> dict[str, str]:
    return {p.number: pin_net.get((part.ref, p.number), "") for p in part.pins}


def _is_mcu(part: Part) -> bool:
    return len(part.pins) >= 16 and part.ref.upper().startswith("U")


def _part_type(part: Part) -> str:
    ref = part.ref.upper()
    value = (part.value or "").upper()
    if _is_mcu(part):
        return "microcontroller"
    if ref.startswith(("Y", "X")):
        return "crystal"
    if ref.startswith("R"):
        return "resistor"
    if ref.startswith("C"):
        return "capacitor"
    if ref.startswith("L"):
        return "inductor"
    if ref.startswith("D"):
        return "led" if "LED" in value or "0603" in value else "diode"
    if ref.startswith(("J", "CN", "H", "USB")):
        return "connector"
    if any(k in value for k in ("1117", "LDO", "REGULATOR", "BOOST", "TPS", "MP")):
        return "regulator"
    return "other"


def _module_meta(kind: str) -> tuple[str, str, str]:
    table = {
        "MCU_CORE": ("MCU 核心", "main_control", "critical"),
        "CLOCK": ("时钟电路", "clock", "high"),
        "RESET": ("复位电路", "reset", "high"),
        "BOOT_CONFIG": ("启动配置", "boot", "high"),
        "POWER_DECOUPLING": ("电源去耦", "power", "high"),
        "REGULATOR": ("电源转换", "power_conversion", "critical"),
        "LED": ("指示灯", "indicator", "normal"),
        "HEADER": ("排针/接口", "interface", "normal"),
        "SERIES": ("串联支路", "signal", "normal"),
        "MISC": ("其他", "misc", "normal"),
    }
    return table.get(kind, (kind, "misc", "normal"))


def _rel_position(dx: float, dy: float, threshold: float = 30.0) -> str:
    if abs(dx) >= abs(dy):
        if dx < -threshold:
            return "left"
        if dx > threshold:
            return "right"
    else:
        if dy > threshold:
            return "above"
        if dy < -threshold:
            return "below"
    return "center"


def _module_bbox(parts: list[Part]) -> tuple[float, float, float, float]:
    xs = [p.x for p in parts]
    ys = [p.y for p in parts]
    return min(xs), min(ys), max(xs), max(ys)


def build_semantic(project: Project, page: str, partition: str = "") -> SemanticResult:
    # 多板工程：单页分析只在它所属的板内算网表，避免跨板同名网/位号合并
    project = project.for_page(page) if hasattr(project, "for_page") else project
    ir = build_ir(project)
    nl = solve(ir)
    # 直连导线不写网名，solve 会放进 unnamed；语义分析也要看到这些连通分量
    sem_nets = dict(nl.nets)
    for idx, pins in enumerate(nl.unnamed):
        sem_nets[f"__unnamed_{idx}"] = pins
    pin_net = _pin_net_map(sem_nets)
    page_parts = [p for p in ir.real_parts if p.page == page]
    page_regions = [r for r in ir.regions if r.page == page]

    target: Region | None = None
    if partition:
        target = next((r for r in page_regions if r.label == partition or r.id == partition), None)
        if target is None:
            raise ValueError(f"找不到分区：{partition!r}")
    parts = [p for p in page_parts if target is None or target.contains(p.x, p.y)]
    if not parts:
        raise ValueError(f"分区内没有器件：{partition!r}")

    patterns = detect_patterns(parts, sem_nets)
    by_ref = {p.ref: p for p in parts}
    pmap: dict[str, Pattern] = {}
    for pat in patterns:
        for ref in pat.parts:
            pmap[ref] = pat

    # ---- 元件级语义 ----
    components: list[dict[str, Any]] = []
    for part in sorted(parts, key=lambda p: p.ref):
        ptype = _part_type(part)
        role = ptype
        function = "misc"
        importance = "normal"
        confidence = 0.80
        evidence: list[str] = []
        pat = pmap.get(part.ref)

        if ptype == "microcontroller":
            role, function, importance, confidence = "mcu", "main_control", "critical", 0.99
            evidence.append(f"{len(part.pins)} 脚主控器件")
        elif pat and pat.kind == "crystal" and ptype == "crystal":
            role, function, importance, confidence = "crystal", "clock", "high", 0.97
            evidence.append("与负载电容共同连接 OSC 网络")
        elif pat and pat.kind == "crystal" and ptype == "capacitor":
            role, function, importance, confidence = "load_cap", "clock", "high", 0.95
            evidence.append("晶振负载电容")
        elif pat and pat.kind == "decoupling":
            role, function, importance, confidence = "decoupling_cap", "power", "high", 0.95
            evidence.append("电容跨接电源与 GND")
        elif pat and pat.kind == "led_branch":
            if ptype == "resistor":
                role, function, confidence = "current_limit", "indicator", 0.92
                evidence.append("LED 串联限流电阻")
            else:
                role, function, confidence = "led", "indicator", 0.95
                evidence.append("LED 支路")
        elif pat and pat.kind == "pull":
            nets = [n for n in _nets_of(part, pin_net).values() if n]
            if any(n.upper() == "GND" for n in nets):
                role, function, confidence = "pull_down", "bias", 0.90
                evidence.append("电阻一端接 GND")
            else:
                role, function, confidence = "pull_up", "bias", 0.90
                evidence.append("电阻一端接电源")
        elif ptype == "connector":
            role, function, importance, confidence = "header", "interface", "normal", 0.95
            evidence.append("排针/连接器")
        elif ptype == "regulator":
            role, function, importance, confidence = "regulator", "power_conversion", "critical", 0.90
            evidence.append("稳压/升压器件")

        components.append({
            "ref": part.ref,
            "type": ptype,
            "value": part.value,
            "pins": _nets_of(part, pin_net),
            "semantic": {
                "role": role,
                "function": function,
                "importance": importance,
                "confidence": confidence,
                "evidence": evidence,
            },
            "partition": part.region_label,
        })

    # ---- 功能模块级语义 ----
    assigned: set[str] = set()
    modules: list[dict[str, Any]] = []

    def add_module(kind: str, comps: list[str], style: str = "", evidence: list[str] | None = None) -> str:
        name, function, importance = _module_meta(kind)
        mid = kind
        mod_parts = [by_ref[r] for r in comps if r in by_ref]
        if not mod_parts:
            return ""
        parts_assigned = [r for r in comps if r in by_ref]
        assigned.update(parts_assigned)
        nets: set[str] = set()
        for p in mod_parts:
            nets.update(n for n in _nets_of(p, pin_net).values() if n)
        external = sorted(n for n in nets if is_power(n))
        signals = sorted(n for n in nets if not is_power(n))
        modules.append({
            "id": mid,
            "name": name,
            "type": kind.lower(),
            "function": function,
            "components": sorted(parts_assigned),
            "inputs": signals[:8],
            "outputs": [],
            "external_nets": external,
            "internal_nets": signals,
            "importance": importance,
            "level": "secondary",
            "visible": False,
            "confidence": 0.95 if kind not in ("MISC", "SERIES") else 0.70,
            "layout_style": style,
            "evidence": evidence or [],
        })
        return mid

    mcu = next((p for p in parts if _is_mcu(p)), None)
    if mcu:
        add_module("MCU_CORE", [mcu.ref], "centralized", [f"最大器件 {mcu.ref}，{len(mcu.pins)} 脚"])

    def pat_parts(kind: str) -> list[str]:
        out: list[str] = []
        for pat in patterns:
            if pat.kind == kind:
                out.extend(pat.parts)
        return list(dict.fromkeys(out))

    clock = pat_parts("crystal")
    if clock:
        add_module("CLOCK", clock, "compact", ["晶振 + 负载电容连接 OSC 网络"])
    dec = pat_parts("decoupling")
    if dec:
        add_module("POWER_DECOUPLING", dec, "row_below", ["电容跨接电源与 GND"])
    led = pat_parts("led_branch")
    if led:
        add_module("LED", led, "compact", ["LED 串联限流电阻"])
    reg = pat_parts("regulator")
    if reg:
        add_module("REGULATOR", reg, "cascade", ["稳压/升压拓扑"])
    headers = pat_parts("header")
    if headers:
        add_module("HEADER", headers, "edge", ["排针/连接器"])

    # 复位 / 启动配置：按 MCU 的 NRST / BOOT0 网络识别上拉/下拉
    if mcu:
        mcu_pin_nets = _nets_of(mcu, pin_net)
        for p in parts:
            if p.ref == mcu.ref:
                continue
            if pmap.get(p.ref) and pmap[p.ref].kind == "pull":
                nets = set(_nets_of(p, pin_net).values())
                if any("NRST" in (pin.name or "").upper() for pin in mcu.pins
                       if mcu_pin_nets.get(pin.number) in nets):
                    add_module("RESET", [p.ref], "compact", ["上拉/下拉连接到 NRST"])
                elif any("BOOT" in (pin.name or "").upper() for pin in mcu.pins
                         if mcu_pin_nets.get(pin.number) in nets):
                    add_module("BOOT_CONFIG", [p.ref], "compact", ["上拉/下拉连接到 BOOT0"])

    rest = sorted(p.ref for p in parts if p.ref not in assigned)
    if rest:
        add_module("MISC", rest, "side", ["未归入明确功能模块"])

    # ---- 模块连接 ----
    comp_module: dict[str, str] = {}
    for mod in modules:
        for ref in mod["components"]:
            comp_module[ref] = mod["id"]
    connections: list[dict[str, Any]] = []
    for net, pins in sem_nets.items():
        if is_power(net):
            continue  # 电源/GND 作为模块 external_nets，不当模块间信号连接
        refs = {x.rsplit("-", 1)[0] if "-" in x else x.split(".", 1)[0] for x in pins}
        mids = sorted({comp_module[r] for r in refs if r in comp_module})
        if len(mids) >= 2:
            connections.append({
                "from": mids[0],
                "to": mids[1],
                "nets": [net],
                "net_type": "signal",
            })

    semantic = {
        "schema": SEMANTIC_SCHEMA,
        "project": project.name,
        "page": page,
        "partition": partition or (target.label if target else ""),
        "partitions": [
            {"id": r.id, "label": r.label, "level": "primary", "visible": True,
             "bbox": [r.x1, r.y1, r.x2, r.y2]}
            for r in page_regions
        ],
        "components": components,
        "modules": modules,
        "layout_groups": [
            {"label": m["name"], "members": m["components"],
             "level": "secondary", "visible": False}
            for m in modules
        ],
        "module_connections": connections,
    }

    intent = build_layout_intent(semantic, parts, by_ref)
    issues = validate_semantic(semantic, components, modules)
    return SemanticResult(semantic=semantic, intent=intent, issues=issues)


def build_layout_intent(semantic: dict[str, Any], parts: list[Part],
                        by_ref: dict[str, Part]) -> dict[str, Any]:
    modules = {m["id"]: m for m in semantic["modules"]}
    mcu = modules.get("MCU_CORE")
    mcu_part = by_ref.get(mcu["components"][0]) if mcu else None
    module_layout: list[dict[str, Any]] = []
    component_layout: list[dict[str, Any]] = []

    if mcu_part:
        for mid in ("MCU_CORE", "CLOCK", "RESET", "BOOT_CONFIG",
                    "POWER_DECOUPLING", "REGULATOR", "LED", "HEADER", "MISC"):
            mod = modules.get(mid)
            if not mod:
                continue
            mod_parts = [by_ref[r] for r in mod["components"] if r in by_ref]
            if not mod_parts:
                continue
            mx = sum(p.x for p in mod_parts) / len(mod_parts)
            my = sum(p.y for p in mod_parts) / len(mod_parts)
            dx, dy = mx - mcu_part.x, my - mcu_part.y
            position = "center" if mid == "MCU_CORE" else _rel_position(dx, dy)
            if mid == "HEADER" and mod_parts:
                left = any(p.x < mcu_part.x for p in mod_parts)
                right = any(p.x > mcu_part.x for p in mod_parts)
                position = "edge" if left and right else ("left" if left else "right")
            elif mid == "LED":
                position = "right" if dx > 0 else "left"
            distance = "near" if math.hypot(dx, dy) < 260 else "far"
            module_layout.append({
                "module": mid,
                "anchor": "center" if mid == "MCU_CORE" else "",
                "relative_to": "" if mid == "MCU_CORE" else "MCU_CORE",
                "position": position,
                "distance": distance,
                "style": mod.get("layout_style", ""),
            })

            # 模块内部关键器件关系
            if mid == "CLOCK":
                y = next((p for p in mod_parts if p.ref.upper().startswith(("Y", "X"))), None)
                if y:
                    component_layout.append({"component": y.ref, "relative_to": mcu_part.ref, "position": "left"})
                    for p in mod_parts:
                        if p.ref != y.ref:
                            component_layout.append({
                                "component": p.ref, "relative_to": y.ref,
                                "position": "left" if p.x < y.x else "right",
                            })
            elif mid == "POWER_DECOUPLING":
                for p in mod_parts:
                    component_layout.append({"component": p.ref, "relative_to": mcu_part.ref, "position": "below"})
            elif mid == "RESET":
                for p in mod_parts:
                    component_layout.append({"component": p.ref, "relative_to": mcu_part.ref, "position": "left"})
            elif mid == "LED":
                for p in mod_parts:
                    component_layout.append({"component": p.ref, "relative_to": mcu_part.ref, "position": "right"})
            elif mid == "HEADER":
                for p in mod_parts:
                    side = "left" if p.x < mcu_part.x else "right"
                    component_layout.append({"component": p.ref, "relative_to": mcu_part.ref, "position": side})

    hard = [
        "所有器件必须落在所属分区内",
        "器件之间不能重叠",
        "MCU_CORE 的主控器件居中",
        "晶振必须靠近 MCU 的 OSC 引脚",
        "去耦电容统一放在 MCU 下方",
    ]
    soft = [
        "功能模块靠近 MCU",
        "电源在上、GND 在下",
        "排针靠边",
        "减少连线交叉",
        "标签数量尽量少",
    ]
    return {
        "schema": INTENT_SCHEMA,
        "page": semantic["page"],
        "partition": semantic["partition"],
        "module_layout": module_layout,
        "component_layout": component_layout,
        "connections": {
            "prefer_direct_wire": [
                c["nets"][0] for c in semantic.get("module_connections", [])
                if c.get("net_type") == "signal"
            ][:20],
            "prefer_label": [
                c["nets"][0] for c in semantic.get("module_connections", [])
                if c.get("net_type") == "power"
            ][:20],
        },
        "constraints": {"hard": hard, "soft": soft},
    }


def validate_semantic(semantic: dict[str, Any], components: list[dict[str, Any]],
                      modules: list[dict[str, Any]]) -> list[str]:
    issues: list[str] = []
    refs = {c["ref"] for c in components}
    assigned: dict[str, int] = {}
    for mod in modules:
        for ref in mod["components"]:
            assigned[ref] = assigned.get(ref, 0) + 1
            if ref not in refs:
                issues.append(f"模块 {mod['id']} 引用了不存在的器件 {ref}")
    for ref, count in assigned.items():
        if count > 1:
            issues.append(f"器件 {ref} 被分配到多个模块")
    missing = sorted(refs - set(assigned))
    if missing:
        issues.append("未分配模块的器件：" + "、".join(missing))
    if not any(m["id"] == "MCU_CORE" for m in modules):
        issues.append("没有识别到 MCU_CORE")
    return issues
