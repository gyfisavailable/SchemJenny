"""L1 电气常识层规则

与 L0 的区别：L0 只问"几何/网表自洽吗"，L1 要问"设计合理吗"。
因此 L1 **一律给 warning**，不给 error：

    L1 的判据是启发式的（"这个上拉阻值合理吗"），误报风险远高于 L0。
    G6 ① 卡的是"error 误报 = 0"，把 L1 放在 warning 层，
    既保住验收指标，也符合"error 只给一定是错的"这个原则。

每条规则都要回答一句话：**一块正常工作的板子会不会合法地出现这种情况？**
会的话就得加豁免条件，否则宁可不上。
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable

from ..conn import Netlist
from ..ir import Part, Pin, SchematicIR
from ..semantics import PartSemantics, analyze, net_kind, parse_value, part_kind, pin_role
from .l0 import SEVERITY_ORDER, Issue

# 判定阈值
MIN_DECOUPLING = 10e-9     # 去耦电容最小容值 10nF（低于此不算去耦）
RESET_BOOT_ROLES = ("RESET", "BOOT")
I2C_ROLES = ("I2C_SCL", "I2C_SDA")

# 能"提供"电源的器件类型
SOURCE_KINDS = ("connector", "header", "battery", "ferrite_bead", "inductor")


@dataclass
class _Ctx:
    """一次 L1 运行需要的全部索引。"""

    ir: SchematicIR
    netlist: Netlist
    sem: dict[str, PartSemantics]
    parts: dict[str, Part]                 # 位号 -> Part
    pin_net: dict[str, str]                # "REF-PIN" -> 网名
    net_parts: dict[str, list[Part]]       # 网名 -> 该网上的器件（去重）

    def nets_of(self, part: Part) -> dict[str, str]:
        """器件每个引脚所在的网络（引脚号 -> 网名）。"""
        out: dict[str, str] = {}
        for pin in part.pins:
            n = self.pin_net.get(f"{part.ref}-{pin.number}")
            if n:
                out[pin.number] = n
        return out

    def kind_of(self, part: Part) -> str:
        s = self.sem.get(part.ref or part.primitive_id)
        return s.kind if s else part_kind(part)

    def roles_of(self, part: Part) -> dict[str, str]:
        s = self.sem.get(part.ref or part.primitive_id)
        return s.roles if s else {p.number: pin_role(p.name) for p in part.pins}

    def parts_on(self, net: str) -> list[Part]:
        return self.net_parts.get(net, [])

    def resistors_bridging(self, net: str) -> list[tuple[Part, str]]:
        """返回把 net 连到别处的电阻，附带另一端所在网络。"""
        out: list[tuple[Part, str]] = []
        for part in self.parts_on(net):
            if self.kind_of(part) != "resistor":
                continue
            nets = self.nets_of(part)
            others = [n for n in nets.values() if n != net]
            for other in others:
                out.append((part, other))
        return out

    def caps_to_ground(self, net: str) -> list[Part]:
        """把 net 与地相连的电容——这才是真正的去耦。"""
        out: list[Part] = []
        for part in self.parts_on(net):
            if self.kind_of(part) != "capacitor":
                continue
            s = self.sem.get(part.ref or part.primitive_id)
            if s and s.value.ok and (s.value.si or 0) < MIN_DECOUPLING:
                continue
            nets = self.nets_of(part)
            if any(n != net and net_kind(n) == "ground" for n in nets.values()):
                out.append(part)
        return out


def _build_ctx(ir: SchematicIR, netlist: Netlist) -> _Ctx:
    sem = analyze(ir)
    parts = {p.ref or p.primitive_id: p for p in ir.parts if p.is_real}
    pin_net: dict[str, str] = {}
    net_parts: dict[str, list[Part]] = defaultdict(list)

    def _register(name: str, pins: list[str]) -> None:
        for label in pins:
            pin_net[label] = name
            ref = label.rsplit("-", 1)[0]
            part = parts.get(ref)
            if part and part not in net_parts[name]:
                net_parts[name].append(part)

    for name, pins in netlist.nets.items():
        _register(name, pins)
    # ⚠️ 无名网络也必须登记：控制脚（SHDN/EN 等）经常连在无名网上，
    # 只索引有名网络会让 `nets_of` 返回空，规则直接跳过 —— 静默漏报。
    for idx, group in enumerate(netlist.unnamed):
        _register(f"<unnamed:{idx}>", group)
    for key, pins in netlist.conflicts.items():
        _register(f"<conflict:{key}>", pins)

    return _Ctx(ir=ir, netlist=netlist, sem=sem, parts=parts,
                pin_net=pin_net, net_parts=dict(net_parts))


# ---------------------------------------------------------------------------
# 1) 电源脚缺去耦
# ---------------------------------------------------------------------------

def _check_decoupling(ctx: _Ctx) -> list[Issue]:
    """每个 IC 的 POWER 脚所在网络，应当有容值 ≥10nF 的电容接到地。

    豁免：该网络上有别的 IC 的 POWER 脚也无所谓——按**网络**判定，一条网一次。
    """
    by_net: dict[str, list[str]] = defaultdict(list)   # 电源网 -> 缺去耦的 IC 位号
    for ref, part in ctx.parts.items():
        if ctx.kind_of(part) != "ic":
            continue
        roles = ctx.roles_of(part)
        nets = ctx.nets_of(part)
        power_nets = {nets[num] for num, role in roles.items()
                      if role == "POWER" and num in nets}
        for net in power_nets:
            if net_kind(net) == "ground":
                continue
            if not ctx.caps_to_ground(net):
                by_net[net].append(ref)

    issues: list[Issue] = []
    for net, refs in by_net.items():
        issues.append(
            Issue(
                rule="L1.DECOUPLING_MISSING",
                severity="warning",
                page=ctx.parts[refs[0]].page if refs else "",
                message=f"电源网络 {net} 上没有容值 ≥10nF 的去耦电容（涉及 {'、'.join(refs)}）",
                fix=f"在 {net} 与地之间就近放置 100nF（必要时再并 1–10uF）",
                subject={"kind": "net", "names": [net], "refs": refs},
                location={"primitiveId": ctx.parts[refs[0]].primitive_id,
                          "xy": [ctx.parts[refs[0]].x, ctx.parts[refs[0]].y]} if refs else {},
                evidence={"net": net, "pins": ctx.netlist.nets.get(net, [])[:12]},
            )
        )
    return issues


# ---------------------------------------------------------------------------
# 2) I2C 缺上拉
# ---------------------------------------------------------------------------

def _check_i2c_pullup(ctx: _Ctx) -> list[Issue]:
    """I2C 网络上应当有上拉到电源的电阻。"""
    issues: list[Issue] = []
    seen: set[str] = set()
    for ref, part in ctx.parts.items():
        roles = ctx.roles_of(part)
        nets = ctx.nets_of(part)
        for num, role in roles.items():
            if role not in I2C_ROLES or num not in nets:
                continue
            net = nets[num]
            if net in seen:
                continue
            has_pullup = any(
                net_kind(other) == "power" for _, other in ctx.resistors_bridging(net)
            )
            if has_pullup:
                continue
            seen.add(net)
            issues.append(
                Issue(
                    rule="L1.I2C_NO_PULLUP",
                    severity="warning",
                    page=part.page,
                    message=f"I2C 网络 {net} 上没有上拉电阻（引脚 {ref}.{num} 角色为 {role}）",
                    fix=f"在 {net} 与电源之间加 2.2k–10k 上拉（标准模式 4.7k 常用）",
                    subject={"kind": "net", "names": [net], "refs": [ref]},
                    location={"primitiveId": part.primitive_id, "xy": [part.x, part.y]},
                    evidence={"net": net, "pins": ctx.netlist.nets.get(net, [])[:12]},
                )
            )
    return issues


# ---------------------------------------------------------------------------
# 3) 复位 / BOOT 脚没有确定电平
# ---------------------------------------------------------------------------

def _check_reset_boot(ctx: _Ctx) -> list[Issue]:
    """RESET / BOOT 脚需要有上拉或下拉给出确定电平。

    豁免：该网络上有别的 IC 引脚（例如专用复位芯片在驱动它），说明电平由器件保证。
    """
    issues: list[Issue] = []
    seen: set[tuple[str, str]] = set()
    for ref, part in ctx.parts.items():
        if ctx.kind_of(part) != "ic":
            continue
        roles = ctx.roles_of(part)
        nets = ctx.nets_of(part)
        for num, role in roles.items():
            if role not in RESET_BOOT_ROLES or num not in nets:
                continue
            net = nets[num]
            key = (net, role)
            if key in seen:
                continue
            if role == "BOOT":
                # 开关电源（SMPS）的自举电容脚 BOOT/BST 接自举电容而非上下拉电阻，豁免 MCU BOOT0 检查
                from ..symredraw import detect_symbol_profile
                if detect_symbol_profile([(str(p.number), str(p.name or "")) for p in part.pins]) == "smps":
                    if any(ctx.kind_of(p) == "capacitor" for p in ctx.parts_on(net)):
                        continue
            resistors = ctx.resistors_bridging(net)
            if resistors:
                continue
            others = [p for p in ctx.parts_on(net) if p.ref != ref and ctx.kind_of(p) == "ic"]
            if others:
                continue
            seen.add(key)
            issues.append(
                Issue(
                    rule="L1.RESET_BOOT_FLOATING",
                    severity="warning",
                    page=part.page,
                    message=f"{role} 引脚 {ref}.{num} 所在网络 {net} 没有上拉或下拉，电平不确定",
                    fix=f"给 {net} 加 10k 上拉或下拉（按芯片手册要求选择方向）",
                    subject={"kind": "net", "names": [net], "refs": [ref], "role": role},
                    location={"primitiveId": part.primitive_id, "xy": [part.x, part.y]},
                    evidence={"net": net, "pins": ctx.netlist.nets.get(net, [])[:12]},
                )
            )
    return issues


# ---------------------------------------------------------------------------
# 4) LED 没有限流电阻
# ---------------------------------------------------------------------------

def _check_led_resistor(ctx: _Ctx) -> list[Issue]:
    """LED 的两端网络里都没有电阻，且没有其它器件在驱动 —— 缺少限流。

    豁免：由恒流驱动 IC 直接驱动的 LED（网络上有别的 IC 引脚）不报。
    """
    issues: list[Issue] = []
    for ref, part in ctx.parts.items():
        if ctx.kind_of(part) != "led":
            continue
        nets = set(ctx.nets_of(part).values())
        if not nets:
            continue
        # 只看"非地"网络：GND 上通常挂着一堆电阻，拿它当限流证据会漏报
        live = {n for n in nets if net_kind(n) != "ground"}
        if not live:
            continue
        if any(ctx.kind_of(p) == "resistor" for n in live for p in ctx.parts_on(n)):
            continue
        others = [
            p for n in live for p in ctx.parts_on(n)
            if p.ref != ref and ctx.kind_of(p) in ("ic", "transistor")
        ]
        if others:
            continue
        issues.append(
            Issue(
                rule="L1.LED_NO_RESISTOR",
                severity="warning",
                page=part.page,
                message=f"LED {ref} 所在网络（{'、'.join(sorted(nets))}）没有限流电阻",
                fix="串接 220Ω–2kΩ 限流电阻，或确认由恒流驱动",
                subject={"kind": "part", "ref": ref, "value": part.value},
                location={"primitiveId": part.primitive_id, "xy": [part.x, part.y]},
                evidence={"nets": sorted(nets)},
            )
        )
    return issues


# ---------------------------------------------------------------------------
# 5) 电源网络没有源
# ---------------------------------------------------------------------------

def _check_power_source(ctx: _Ctx) -> list[Issue]:
    """电源网络上应当有"源"：连接器 / 电池 / 稳压器输出 / 磁珠或电感引入。

    豁免：网络上有 VOUT 角色的引脚（稳压器输出）也算源。
    """
    issues: list[Issue] = []
    for net in ctx.netlist.nets:
        if net_kind(net) != "power":
            continue
        parts = ctx.parts_on(net)
        if not parts:
            continue
        has_source = False
        for part in parts:
            if ctx.kind_of(part) in SOURCE_KINDS:
                has_source = True
                break
            nets = ctx.nets_of(part)
            for pin in part.pins:
                if nets.get(pin.number) != net:
                    continue
                name = str(pin.name or "").upper()
                # 稳压器的输出脚才是源；VIN 是负载，不能算
                if name.startswith(("VOUT", "OUT", "VDD_OUT")):
                    has_source = True
                    break
            if has_source:
                break
        if has_source:
            continue
        issues.append(
            Issue(
                rule="L1.POWER_NET_NO_SOURCE",
                severity="warning",
                page=parts[0].page,
                message=f"电源网络 {net} 上找不到供电来源（无连接器 / 稳压器输出 / 磁珠引入）",
                fix=f"确认 {net} 由哪里供电；若由板外提供，应通过连接器引入",
                subject={"kind": "net", "names": [net]},
                location={"primitiveId": parts[0].primitive_id,
                          "xy": [parts[0].x, parts[0].y]},
                evidence={"net": net, "pins": ctx.netlist.nets.get(net, [])[:12],
                          "refs": [p.ref for p in parts]},
            )
        )
    return issues


# ---------------------------------------------------------------------------
# 6) 原理图标注值与所选料号不一致
# ---------------------------------------------------------------------------

_DESC_VALUE_RE = re.compile(
    r"(?:阻值|容值)[:：]\s*([0-9.]+\s*(?:[pnuμmkKMG]?)\s*(?:F|H|Ω|R))", re.I
)
_LCSC_VALUE_RE = re.compile(
    r"([0-9.]+\s*(?:[pnuμmkKMG]?)\s*(?:F|H|Ω))", re.I
)
_MISMATCH_TOLERANCE = 0.05


def _value_from_props(part: Part) -> tuple[str, str]:
    """从料号属性里抠出标称值。返回 ``(原文, 来源字段)``。"""
    desc = part.prop("Description")
    m = _DESC_VALUE_RE.search(desc)
    if m:
        return m.group(1), "Description"
    lcsc = part.prop("LCSC Part Name")
    m = _LCSC_VALUE_RE.search(lcsc)
    if m:
        return m.group(1), "LCSC Part Name"
    return "", ""


def _check_value_mismatch(ctx: _Ctx, severity: str = "info") -> list[Issue]:
    """原理图上标注的值与实际所选料号不一致。

    ⚠️ **这不是原理图的电气缺陷，是 BOM 层的风险。** 定位必须说清楚：

    在 EDA 里画阻容，常见做法是「复制一个已有器件 / 点放置按钮 → 再改成设计值」，
    料号是复制时一并带过来的**残留**。手工焊接只看阻值和焊盘尺寸，料号无所谓，
    所以这种"不一致"对原型阶段完全无害。

    但对 SMT 贴片是致命的：贴片机按 BOM 的料号上料，
    图纸写 62Ω、料号是 1kΩ，做出来就是 1kΩ。

    因此严重度由调用方按用途决定：
      ``smt``  -> warning（要下单，必须对齐）
      ``hand`` -> info（手工焊接可忽略，但提醒一句"交 SMT 前要改"）
      ``off``  -> 不检查

    这类问题靠连通性、靠电气常识都查不出来，只有把"标注值"和"料号描述"对起来看才行。
    """
    issues: list[Issue] = []
    for ref, part in ctx.parts.items():
        sem = ctx.sem.get(ref)
        if not sem or not sem.value.ok:
            continue
        if sem.kind not in ("capacitor", "resistor", "inductor"):
            continue
        raw, source = _value_from_props(part)
        if not raw:
            continue
        other = parse_value(raw)
        if not other.ok or other.kind != sem.value.kind:
            continue
        a, b = sem.value.si or 0.0, other.si or 0.0
        if a <= 0 or b <= 0:
            continue
        if abs(a - b) / max(a, b) <= _MISMATCH_TOLERANCE:
            continue
        issues.append(
            Issue(
                rule="L1.VALUE_MISMATCH",
                severity=severity,
                page=part.page,
                message=(
                    f"{ref} 原理图标注 {part.value}，但所选料号 "
                    f"{part.prop('Manufacturer Part') or '（未填）'} 实际是 {raw}"
                    f"（依据 {source}）"
                ),
                fix=(
                    f"若交 SMT 贴片：确认 {ref} 应为 {part.value} 还是 {raw}，换成对应料号；"
                    f"手工焊接可忽略（只看标注值选件）"
                ),
                subject={"kind": "part", "ref": ref, "value": part.value,
                         "mpn": part.prop("Manufacturer Part"), "actual": raw},
                location={"primitiveId": part.primitive_id, "xy": [part.x, part.y]},
                evidence={"schematic": part.value, "partValue": raw, "source": source,
                          "lcsc": part.prop("LCSC Part Name")},
            )
        )
    return issues


def _merge_value_mismatch(issues: list[Issue]) -> list[Issue]:
    """按料号聚合「标注值与料号不符」。

    单个位号报一条会刷屏，而真相往往是**同一个料号被复制粘贴到了很多位号上**。
    聚合成一条才能看出这个模式：一个 4.7nF 的料号被当成 100nF / 2.2uF / 1uF 用了 8 次。
    """
    from collections import Counter

    groups: dict[tuple[str, str], list[Issue]] = {}
    out: list[Issue] = []
    for issue in issues:
        if issue.rule != "L1.VALUE_MISMATCH":
            out.append(issue)
            continue
        key = (str(issue.subject.get("mpn")), str(issue.subject.get("actual")))
        groups.setdefault(key, []).append(issue)

    for (mpn, actual), group in groups.items():
        if len(group) == 1:
            out.append(group[0])
            continue
        vals = Counter(str(i.subject.get("value")) for i in group)
        refs = [str(i.subject.get("ref")) for i in group]
        head = group[0]
        head.message = (
            f"料号 {mpn or '（未填）'} 实际是 {actual}，却被用在 {len(refs)} 个位号上"
            f"（{'、'.join(refs)}），而这些位号的标注值分别是："
            + "、".join(f"{v}×{n}" for v, n in vals.most_common())
        )
        head.fix = (
            f"若交 SMT 贴片：逐个确认 {'、'.join(refs)} 的真实需求值并换成对应料号；"
            f"手工焊接可忽略（按标注值选件，只需焊盘尺寸对得上）"
        )
        head.subject = {"kind": "part", "mpn": mpn, "actual": actual, "refs": refs}
        head.evidence = {
            "mpn": mpn,
            "partValue": actual,
            "refs": refs,
            "schematicValues": dict(vals),
            "lcsc": head.evidence.get("lcsc"),
        }
        out.append(head)
    return out


# ---------------------------------------------------------------------------
# 7) 控制脚被固定在"关断 / 复位"状态
# ---------------------------------------------------------------------------

# 控制类引脚：这些脚的电平决定芯片"工作"还是"不工作"
_CONTROL_PINS = {
    "SHUTDOWN": ("SHDN", "SD", "PD", "PWDN", "STBY", "STANDBY", "SLEEP"),
    "RESET": ("RST", "RESET", "NRST", "MCLR", "POR", "RSTB"),
}


def _control_kind(name: str) -> str | None:
    """判断引脚是不是"控制脚"，返回 SHUTDOWN / RESET / None。"""
    raw = str(name or "").upper().replace("#", "").replace("/", "").replace("~", "").strip()
    if not raw:
        return None
    for kind, aliases in _CONTROL_PINS.items():
        for alias in aliases:
            a = alias.upper()
            if raw == a or raw.lstrip("N") == a.lstrip("N"):
                return kind
    return None


def _is_active_low(name: str) -> bool:
    """从引脚名推断有效电平。

    EDA 惯例：`#` / `~` / `/` / 前导 `N` 表示低有效。
    例如 `NRST` 低有效复位、`PD#` 低有效关断、`SHDN` 高有效关断。
    """
    up = str(name or "").upper()
    if "#" in up or "~" in up or "/" in up:
        return True
    if up.startswith(("N", "_")):
        return True
    if up.endswith("_N"):
        return True
    return False


def _dc_level(ctx: _Ctx, part: Part, pin: Pin) -> str:
    """推断引脚被固定到的直流电平：high / low / divider / driven / unknown。"""
    net = ctx.nets_of(part).get(pin.number)
    if not net:
        return "unknown"
    kind = net_kind(net)
    if kind == "power":
        return "high"
    if kind == "ground":
        return "low"

    bridges = ctx.resistors_bridging(net)
    to_power = [r for r, other in bridges if net_kind(other) == "power"]
    to_ground = [r for r, other in bridges if net_kind(other) == "ground"]
    if to_power and to_ground:
        return "divider"
    if to_power:
        return "high"
    if to_ground:
        return "low"

    # 有别的 IC 在驱动这个网络 —— 电平可控，不算"被固定"
    if any(ctx.kind_of(p) == "ic" and p.ref != part.ref for p in ctx.parts_on(net)):
        return "driven"
    return "unknown"


def _check_control_pins(ctx: _Ctx) -> list[Issue]:
    """控制脚被固定在"关断 / 复位"状态 —— 芯片实际上不工作。

    这是**连通性检查抓不到**的一类问题：线连对了，电平反了。

    典型场景：ADC 的 SHDN 是高有效关断，却被 10k 上拉到 3V3，
    于是芯片一直处于关断状态，而原理图看起来完全正常。

    判据三步：识别控制脚 -> 从引脚名推断有效电平 -> 推断它被固定到的高低电平。
    只在"电平 == 有效电平"时报，措辞留有余地（极性依据是引脚名惯例，
    个别芯片可能相反，需以手册为准）。
    """
    issues: list[Issue] = []
    for ref, part in ctx.parts.items():
        if ctx.kind_of(part) != "ic":
            continue
        for pin in part.pins:
            kind = _control_kind(pin.name)
            if not kind:
                continue
            level = _dc_level(ctx, part, pin)
            if level in ("unknown", "driven", "divider"):
                continue
            active_low = _is_active_low(pin.name)
            asserted = (level == "low") if active_low else (level == "high")
            if not asserted:
                continue

            net = ctx.nets_of(part).get(pin.number, "")
            how = "直接接到" if net_kind(net) in ("power", "ground") else "经电阻接到"
            state = "关断" if kind == "SHUTDOWN" else "复位"
            issues.append(
                Issue(
                    rule="L1.CONTROL_PIN_HELD_OFF",
                    severity="warning",
                    page=part.page,
                    message=(
                        f"{ref}.{pin.number}（{pin.name}）{how}"
                        f"{'高' if level == 'high' else '低'}电平，"
                        f"按引脚名推断为{'低' if active_low else '高'}有效{state}，"
                        f"芯片可能一直处于{state}状态"
                    ),
                    fix=(
                        f"把 {ref}.{pin.number} 改接到{'地' if active_low else '电源'}，"
                        f"或交由 MCU 控制；若该脚实际极性相反，以手册为准"
                    ),
                    subject={"kind": "pin", "ref": ref, "pin": pin.number,
                             "pinName": pin.name, "function": kind},
                    location={"primitiveId": pin.primitive_id, "xy": [pin.x, pin.y]},
                    evidence={
                        "net": net,
                        "level": level,
                        "activeLow": active_low,
                        "pins": ctx.netlist.nets.get(net, [])[:12],
                    },
                )
            )
    return issues


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def _check_region_chip_count(ctx: _Ctx) -> list[Issue]:
    """一级分区（RECT 框）内建议只放一个主芯片。

    布局器只把一个主芯片当 anchor（按信号就近摆其它器件）；同区再放一个同级
    芯片，它会被当成外围件（比如两颗同型号 LDO，一颗居中、一颗像外围）——
    既不好看也不好读。这里给 warning（启发式，不是 error）：建议拆分区，或用
    layout_groups 在一级分区里划二级分区、每颗一颗。
    """
    from ..semantics import is_chip

    by_region: dict[str, list[Part]] = defaultdict(list)
    for p in ctx.ir.real_parts:
        if p.region_id:
            by_region[p.region_id].append(p)
    regions = {r.id: r for r in ctx.ir.regions}
    out: list[Issue] = []
    for rid, parts in by_region.items():
        chips = sorted({p.ref for p in parts if is_chip(p)})
        if len(chips) <= 1:
            continue
        r = regions.get(rid)
        page = r.page if r else parts[0].page
        label = (r.label or rid) if r else rid
        out.append(Issue(
            rule="L1.REGION_MULTI_CHIP",
            severity="warning",
            page=page,
            message=(f"一级分区 {label!r} 内有 {len(chips)} 个主芯片（{'、'.join(chips[:8])}）——"
                     "布局只把其中一个当 anchor，其余会像外围器件；建议一区一主芯片"),
            fix="拆成多个一级分区，或在一级分区内用 layout_groups 划二级分区各放一颗芯片",
            subject={"kind": "region", "region": rid, "label": label, "chips": chips},
            evidence={"chips": chips},
        ))
    return out


def run_l1(ir: SchematicIR, netlist: Netlist, bom_mode: str = "hand") -> list[Issue]:
    ctx = _build_ctx(ir, netlist)
    issues: list[Issue] = []
    issues += _check_region_chip_count(ctx)
    issues += _check_decoupling(ctx)
    issues += _check_i2c_pullup(ctx)
    issues += _check_reset_boot(ctx)
    issues += _check_led_resistor(ctx)
    issues += _check_power_source(ctx)
    if bom_mode != "off":
        sev = "warning" if bom_mode == "smt" else "info"
        issues += _merge_value_mismatch(_check_value_mismatch(ctx, severity=sev))
    issues += _check_control_pins(ctx)
    issues.sort(key=lambda i: (SEVERITY_ORDER.get(i.severity, 9), i.rule, i.message))
    return issues
