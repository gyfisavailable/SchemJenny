"""SchemJenny — 原理图模式识别

只做“这是什么结构”的判断，不做坐标。当前覆盖 MCU/数字块最常见的几类：

* decoupling：电源脚旁的电容
* crystal：晶振 + 两颗负载电容
* led_branch：限流电阻 + LED
* pull：上拉/下拉电阻
* header：排针/连接器
* regulator：LDO/稳压器
* series：两脚器件之间的串联链

模式识别是布局和布线的输入；AI 可以在 design.json 里显式写 patterns，
脚本也会从网表自动推断。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .ir import Part

POWER_WORDS = {
    "GND", "AGND", "DGND", "VSS", "VEE", "VCC", "VDD", "VBAT", "VIN", "VBUS",
    "+3V3", "3V3", "+5V", "5V", "+12V", "12V", "VREF", "VDD_LDO",
}


@dataclass
class Pattern:
    kind: str
    parts: list[str]
    anchor: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


#: 接地网络的固定集合。`AGND`/`DGND`/`VSS` 这些都是地，
#: 但 **不是** 电源——符号朝向要按地处理（横杠朝下），不能当电源翻到上面去。
GND_NAMES = {"GND", "AGND", "DGND", "VSS", "VEE"}


def is_power(net: str) -> bool:
    return str(net or "").strip().upper() in POWER_WORDS


def flag_rotation(net: str, dx: float, dy: float) -> float:
    """电源/接地旗标的旋转角（90° 的整数倍）。

    ``(dx, dy)`` 是**从连线端点到旗标**的方向。

    * 接地网（GND/AGND/DGND/VSS/…）：符号横杠朝下。旗标在端点下方 → ``0``；
      在端点上方 → ``180``；水平时按左右给 ``90/270``。
    * 电源网（+3V3/VDD/…）：符号朝上，规则与地**相反**：旗标在端点上方 → ``0``。

    这条「地与电源互为镜像」的约定是三处调用方共用的，写错会让地符号倒画。
    """
    if is_gnd(net):
        if dy < 0:
            return 0.0
        if dy > 0:
            return 180.0
        return 90.0 if dx > 0 else 270.0
    if dy > 0:
        return 0.0
    if dy < 0:
        return 180.0
    return 270.0 if dx > 0 else 90.0


def is_gnd(net: str | None) -> bool:
    """这个网是不是地？名字命中固定集合或以 GND 结尾都算。"""
    up = str(net or "").strip().upper()
    if not up:
        return False
    return up in GND_NAMES or up.endswith("GND")


def _two_pin(part: Part) -> bool:
    return len(part.pins) == 2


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


def _nets_of(part: Part, pin_net: dict[tuple[str, str], str]) -> list[str]:
    return [pin_net.get((part.ref, p.number), "") for p in part.pins]


def _is_cap(part: Part) -> bool:
    return part.ref.upper().startswith("C")


def _is_res(part: Part) -> bool:
    return part.ref.upper().startswith("R")


def _is_led(part: Part) -> bool:
    up = part.ref.upper()
    return up.startswith(("LED", "D"))


def _is_crystal(part: Part) -> bool:
    return part.ref.upper().startswith(("Y", "X"))


def _is_header(part: Part) -> bool:
    return part.ref.upper().startswith(("J", "CN", "H", "USB"))


def _is_regulator(part: Part) -> bool:
    text = f"{part.value} {part.part_id}".upper()
    return any(word in text for word in ("1117", "LDO", "REGULATOR", "TPS7", "AMS1117"))


def detect_patterns(parts: list[Part], nets: dict[str, list[str]]) -> list[Pattern]:
    by_ref = {p.ref: p for p in parts}
    pin_net = _pin_net_map(nets)
    anchor = max(parts, key=lambda p: len(p.pins), default=None)
    patterns: list[Pattern] = []
    used: set[str] = set()

    # 去耦：电容一端电源、一端 GND
    for p in parts:
        if not _is_cap(p) or not _two_pin(p) or p.ref in used:
            continue
        ns = _nets_of(p, pin_net)
        if any(is_power(n) and n.upper() != "GND" for n in ns) and any(n.upper() == "GND" for n in ns):
            patterns.append(Pattern("decoupling", [p.ref], meta={"nets": ns}))
            used.add(p.ref)

    # 晶振：Y/X 两脚 + 两颗电容到 GND
    for p in parts:
        if not _is_crystal(p) or not _two_pin(p) or p.ref in used:
            continue
        ns = _nets_of(p, pin_net)
        if len([n for n in ns if n]) < 2:
            continue
        caps = []
        for c in parts:
            if not _is_cap(c) or not _two_pin(c) or c.ref in used:
                continue
            cns = _nets_of(c, pin_net)
            if any(n in ns for n in cns) and any(n.upper() == "GND" for n in cns):
                caps.append(c.ref)
        patterns.append(Pattern("crystal", [p.ref] + caps, anchor=anchor.ref if anchor else "",
                                meta={"nets": ns}))
        used.add(p.ref)
        used.update(caps)

    # LED 支路：LED + 串联电阻
    for p in parts:
        if not _is_led(p) or not _two_pin(p) or p.ref in used:
            continue
        ns = _nets_of(p, pin_net)
        mate = None
        for r in parts:
            if not _is_res(r) or not _two_pin(r) or r.ref in used or r.ref == p.ref:
                continue
            rns = _nets_of(r, pin_net)
            if any(n and n in ns for n in rns):
                mate = r
                break
        if mate:
            patterns.append(Pattern("led_branch", [mate.ref, p.ref],
                                    meta={"nets": ns + _nets_of(mate, pin_net)}))
            used.add(p.ref)
            used.add(mate.ref)

    # 上拉/下拉：电阻一端电源，另一端信号
    for p in parts:
        if not _is_res(p) or not _two_pin(p) or p.ref in used:
            continue
        ns = _nets_of(p, pin_net)
        if any(is_power(n) for n in ns) and any(n and not is_power(n) for n in ns):
            patterns.append(Pattern("pull", [p.ref], meta={"nets": ns}))
            used.add(p.ref)

    # 排针/连接器
    for p in parts:
        if _is_header(p) and p.ref not in used:
            patterns.append(Pattern("header", [p.ref], meta={"pins": len(p.pins)}))
            used.add(p.ref)

    # 稳压器
    for p in parts:
        if _is_regulator(p) and p.ref not in used:
            patterns.append(Pattern("regulator", [p.ref], meta={"value": p.value}))
            used.add(p.ref)

    # 剩余两脚器件：串联链候选
    for p in parts:
        if p.ref in used or not _two_pin(p):
            continue
        ns = _nets_of(p, pin_net)
        if len([n for n in ns if n]) == 2:
            patterns.append(Pattern("series", [p.ref], meta={"nets": ns}))
            used.add(p.ref)

    return patterns


def pattern_map(patterns: list[Pattern]) -> dict[str, Pattern]:
    out: dict[str, Pattern] = {}
    for pat in patterns:
        for ref in pat.parts:
            out[ref] = pat
    return out
