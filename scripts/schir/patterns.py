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

import re
from dataclasses import dataclass, field
from typing import Any

from .ir import Part

POWER_WORDS = {
    "GND", "AGND", "DGND", "VSS", "VEE", "VCC", "VDD", "VBAT", "VIN", "VBUS",
    "+3V3", "3V3", "+5V", "5V", "+12V", "12V", "VREF", "VDD_LDO",
    # 带前缀的数字/模拟/IO 电源（D3V3 之类不在形如 3V3 的数字式里）
    "D3V3", "DVDD", "AVDD", "IOVDD", "VDDIO", "DVCC", "AVCC", "VDDA", "VCCA",
    "DVDDIO", "VCCIO",
}

#: 形如 ``3V3`` / ``+12V`` / ``+24V`` / ``-5V`` / ``3.3V`` / ``5V``，或带字母前缀的 ``D3V3`` 这类电源名。
_RAIL_NUM_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?V\d*$|^[A-Z]{1,4}\d+V\d+$")

#: 模拟参考/偏置电压（习惯用网名标签而非电源旗标表示）。
_ANALOG_REF_NAMES = {"VREF", "VBIAS", "VCM", "VMID"}


def is_power(net: str) -> bool:
    up = str(net or "").strip().upper()
    if not up:
        return False
    return up in POWER_WORDS or bool(_RAIL_NUM_RE.match(up))


def is_synthesizable_flag_net(net: str) -> bool:
    """判断该网络是否适合在工程缺少同名旗标时，克隆同极性电源/地旗标符号自动生成。

    - 供电轨（``+12V``/``+24V``/``+3V3``/``1V8``/``VIN``/``VBUS``/``VBAT``/``VCC``/``VDD`` 等）
      与接地轨（``GND``/``AGND``/``PGND``/``DGND``/``VSS`` 等）返回 True；
    - 模拟参考/偏置（``VREF``/``VBIAS``/``VCM``/``VMID``）与普通信号网返回 False，
      仍保持网名标签风格，不强行换成电源旗标。
    """
    up = str(net or "").strip().upper()
    if not up or up in _ANALOG_REF_NAMES:
        return False
    return is_gnd(up) or is_power(up)


@dataclass
class Pattern:
    kind: str
    parts: list[str]
    anchor: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


#: 接地网络的固定集合。`AGND`/`DGND`/`VSS` 这些都是地，
#: 但 **不是** 电源——符号朝向要按地处理（横杠朝下），不能当电源翻到上面去。
GND_NAMES = {"GND", "AGND", "DGND", "VSS", "VEE"}


def flag_rotation(net: str, dx: float, dy: float) -> float:
    """电源/接地旗标的旋转角（90° 的整数倍）。

    ``(dx, dy)`` 是**从连线端点到旗标**的方向，旗标跟着引脚出线方向走：
    符号的横杠始终背向连接线（地朝下、电源朝上只由器件摆放方向来保证）。

    * 接地网（GND/AGND/DGND/VSS/…）：旗标在端点下方 → ``0``；
      在端点上方 → ``180``；水平时按左右给 ``90/270``。
    * 电源网（+3V3/VDD/…）：与地**相反**：旗标在端点上方 → ``0``。

    要让旗标自然朝上/朝下（而不是被旋转 180° 后倒过来），应由**器件旋转**
    保证：接电源的脚朝上、接地的脚朝下（见 `grouplayout` 的电源朝向打分）。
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

    # 晶振：Y/X（两脚无源，或四脚无源：2 电极 + 2 外壳地）+ 两颗负载电容到 GND
    for p in parts:
        if not _is_crystal(p) or p.ref in used:
            continue
        if len(p.pins) < 2:
            continue
        ns = _nets_of(p, pin_net)
        # 电极网：排除 GND（四脚无源晶振有 2 个外壳地脚）
        sig = [n for n in ns if n and n.upper() != "GND"]
        if len(sig) < 2:
            continue
        # 有源晶振（VCC/GND/OUT/EN）：带电源网，不是无源晶振 + 负载电容
        if any(is_power(n) for n in sig):
            continue
        caps = []
        for c in parts:
            if not _is_cap(c) or not _two_pin(c) or c.ref in used:
                continue
            cns = _nets_of(c, pin_net)
            # 必须有一端接在**电极网**（sig）上、另一端接 GND；
            # 不能拿 ns（含晶振自身的地脚）去比，否则任意去耦电容都会被认成负载电容。
            if any(n in sig for n in cns) and any(n.upper() == "GND" for n in cns):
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
            # 必须共享非电源/地的局部信号网，不能因为都接了 GND 或 +3V3 就错配成 LED 支路
            if any(n and not is_power(n) and n in ns for n in rns):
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
