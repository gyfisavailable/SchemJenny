"""一级分区拆分规划：把电路按**功能区**而不是器件类型分成可命名、可独立重建的功能块。

这不是“按模拟/数字二分”。判据是一个候选块能不能独立说明自己在完成什么功能、
有没有核心器件/核心拓扑、是否有一组相对清晰的对外端口、以及它与邻块是否应
分成两个可独立命名的一级区。

对外 API
--------
``plan_primary_partitions(project, page, region_ref=None)``
    读取工程并返回 ``schemjenny.primary_partitions/1`` 计划。只读，不写工程。

``plan_primary_partitions_from_data(parts, named_nets, unnamed_nets, ...)``
    纯数据入口，供测试或外部识别结果复用。

算法概要
--------
1. 按器件角色找出**功能核心**：定时器/振荡器、运放单元、比较器、稳压器、
   ADC/DAC、逻辑/主控、晶振时钟源、接口。多单元器件按 Part 单元参与图归属，
   但写到一级分区时按物理封装 ref 合并。
2. 外围两脚件按非全局电源网的最短路径归属到核心；纯去耦/只接电源地的器件
   用现有位置就近归属（证据会说明是空间兜底）。
3. 叶子功能块 = 一个核心单元 + 归属它的外围件。然后按以下规则合成一级区：
   * 同一物理封装的多单元（如 U42.1..4）不能拆到两个一级区；
   * 信号相连的运放/比较器级合成一条模拟信号链；
   * 信号相连的离散逻辑块合成数字逻辑块；
   * 定时器、时钟源、稳压器、转换器、主控、接口各自成为独立功能区。
4. 输出 ``decision=split|keep|review``、每个一级区的 ``layout_policy``、
   信号链顺序 ``signal_flow`` 和边界 ``ports``，供模型据此决定是否拆分。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from . import build_ir
from .conn import solve
from .patterns import detect_patterns, is_gnd

SCHEMA = "schemjenny.primary_partitions/1"

# ---------------------------------------------------------------------------
# 器件/网络语义
# ---------------------------------------------------------------------------

_GLOBAL_RAIL_NAMES = {
    "GND", "AGND", "DGND", "PGND", "EARTH", "VSS", "VEE",
    "VCC", "VDD", "VBAT", "VBUS", "DVCC", "AVCC", "VCCA", "DVDD",
    "AVDD", "IOVDD", "VDDIO", "VDD_LDO", "VCCIO",
}
_RAIL_RE = re.compile(r"^\+?\d+(?:\.\d+)?V\d*$|^[A-Z]{1,4}\d+V\d+$")
_LOCAL_REF_WORDS = ("VREF", "VBIAS", "VCM", "VMID", "VBASE", "VCOM", "REF", "BIAS")

_TIMER_WORDS = ("555", "TIMER", "TLC555", "LMC555", "NA555", "SE555", "ICM7555")
_COMPARATOR_WORDS = (
    "LM393", "LM339", "LM311", "LM2903", "LM2901", "LM211", "LM111",
    "TLV350", "TLV320", "TLV701", "COMPARATOR", "比较器",
)
_REGULATOR_WORDS = (
    "LDO", "REGULATOR", "AMS1117", "TPS7", "TPS6", "LM78", "LM317",
    "ME6211", "XC62", "MIC52", "MCP1700", "SPX3819", "RT9013", "LM2596",
    "MP1584", "MT2492", "TPS543", "TPS56", "LD390", "稳压",
)
_REFERENCE_WORDS = (
    "REF29", "REF30", "REF31", "REF32", "REF50", "TL431", "LM4040", "ADR4", "基准",
)
_CONVERTER_WORDS = (
    "ADC", "DAC", "ADS1", "ADS8", "ADS12", "CS1238", "MCP320", "MCP47",
    "MCP48", "LTC24", "LTC2", "AD76", "AD7", "DAC8", "模数转换", "数模转换",
)
_LOGIC_WORDS = (
    "SN74", "74HC", "74HCT", "74LVC", "74AHC", "74LS", "74ALS",
    "CD40", "CD45", "HEF4", "NC7", "LOGIC",
)
_CONTROLLER_WORDS = (
    "STM32", "ESP32", "ESP8266", "GD32", "AT32", "NRF5", "MSP430",
    "PIC", "AVR", "ZYNQ", "FPGA", "CPLD", "SOC", "M0", "M3", "M4",
)
_BUTTON_WORDS = (
    "TACT", "PUSHBUTTON", "BUTTON", "KEY_SW", "TS-1", "轻触", "按键",
)
_BUTTON_REF_RE = re.compile(r"^(?:SW|KEY|BTN)\d*$", re.I)
_SHORT_SW_REF_RE = re.compile(r"^(?:S|K)\d+$", re.I)
_PASSIVE_REF_RE = re.compile(r"^(?:R|RN|C|D|TVS|ESD|Z|FB)\d+", re.I)


def _is_button_part(part: Any) -> bool:
    """识别机械按键/轻触开关/复位按键（排除芯片、继电器、连接器等）。"""
    ref = str(getattr(part, "ref", "") or "").strip()
    up_ref = ref.upper()
    if not up_ref or up_ref.startswith(("U", "IC", "J", "CN", "CON", "USB", "Y", "X", "R", "C", "L")):
        return False
    pins = len(getattr(part, "pins", []) or [])
    if pins < 2 or pins > 6:
        return False
    text = _clean_text(part)
    if _BUTTON_REF_RE.match(up_ref):
        return True
    if _SHORT_SW_REF_RE.match(up_ref) and (_contains_any(text, _BUTTON_WORDS) or "SWITCH" in text or "KEY" in text):
        return True
    if _contains_any(text, _BUTTON_WORDS):
        return True
    return False

_OPAMP_KINDS = {"opamp", "comparator"}
_ANALOG_KINDS = {"opamp", "comparator"}


def _clean_text(part: Any) -> str:
    props = getattr(part, "properties", {}) or {}
    bits = [
        str(getattr(part, "value", "") or ""),
        str(getattr(part, "part_id", "") or ""),
        str(props.get("Manufacturer Part") or ""),
        str(props.get("Name") or ""),
        str(props.get("DeviceName") or ""),
    ]
    return " ".join(bits).upper()


def _norm_pin_name(name: Any) -> str:
    return re.sub(r"\s+", "", str(name or "")).upper().replace("−", "-")


def _pin_roles(part: Any) -> dict[str, Any]:
    """识别运放/定时器相关引脚角色（按引脚名，不按引脚号硬编码）。"""
    plus: list[str] = []
    minus: list[str] = []
    outs: list[str] = []
    timer_pins: list[str] = []
    for pin in getattr(part, "pins", []) or []:
        num = str(getattr(pin, "number", "") or "")
        nm = _norm_pin_name(getattr(pin, "name", ""))
        if not nm:
            continue
        if "OUT" in nm or nm in ("O", "Q"):
            outs.append(num)
        if (("IN" in nm and "+" in nm) or nm.endswith("+")
                or nm in ("+", "INP", "NONINV")):
            plus.append(num)
        if (("IN" in nm and "-" in nm) or nm.endswith("-")
                or nm in ("-", "INN", "INV")):
            minus.append(num)
        if any(k in nm for k in ("TRIG", "THRES", "DISCH", "CONT")):
            timer_pins.append(num)
    return {
        "in_p": plus[0] if plus else "",
        "in_n": minus[0] if minus else "",
        "out": outs[0] if outs else "",
        "timer_pins": timer_pins,
        "plus": plus,
        "minus": minus,
        "outs": outs,
    }


def _is_local_ref_net(net: _NetInfo) -> bool:
    if not net.named:
        return False
    up = net.name.upper()
    return any(w in up for w in _LOCAL_REF_WORDS)


def _is_global_rail_net(net: _NetInfo) -> bool:
    if not net.named:
        return False
    up = net.name.upper()
    if is_gnd(up):
        return True
    if up in _GLOBAL_RAIL_NAMES:
        return True
    if _RAIL_RE.match(up):
        return True
    if up.startswith(("VCC", "VDD", "AVDD", "DVDD", "VCCA", "VCCIO", "DVCC")):
        return True
    # VREF/VBIAS/VCM 等局部参考不是全局电源轨：它们要参与核心归属
    if any(w in up for w in _LOCAL_REF_WORDS):
        return False
    return False


def _net_kind(net: _NetInfo) -> str:
    if not net.named:
        return "signal"
    up = net.name.upper()
    if is_gnd(up):
        return "ground"
    if _is_global_rail_net(net):
        return "power"
    if any(w in up for w in _LOCAL_REF_WORDS):
        return "reference"
    return "signal"


@dataclass
class _NetInfo:
    id: str
    name: str
    named: bool
    pins: list[str]

    @property
    def kind(self) -> str:
        return _net_kind(self)

    @property
    def is_global_rail(self) -> bool:
        return _is_global_rail_net(self)

    @property
    def display(self) -> str:
        if self.named:
            return self.name
        return self.name or self.id


@dataclass
class _ComponentNode:
    key: str
    part: Any
    ref: str
    unit_label: str
    part_id: str
    pins: dict[str, str] = field(default_factory=dict)
    net_ids: set[str] = field(default_factory=set)
    core: "_CoreSpec | None" = None

    @property
    def pin_count(self) -> int:
        return len(getattr(self.part, "pins", []) or [])


@dataclass
class _CoreSpec:
    kind: str
    domain: str
    label: str
    confidence: float
    evidence: list[str]
    roles: dict[str, Any] = field(default_factory=dict)


@dataclass
class _LeafBlock:
    leaf_id: str
    kind: str
    domain: str
    label: str
    core_refs: list[str]
    unit_labels: list[str]
    core_keys: list[str]
    node_keys: list[str]
    refs: list[str]
    evidence: list[str]
    confidence: float
    role: str = ""
    input_nets: set[str] = field(default_factory=set)
    output_nets: set[str] = field(default_factory=set)
    downstream_nets: set[str] = field(default_factory=set)
    signal_nets: set[str] = field(default_factory=set)


# ---------------------------------------------------------------------------
# 输入整理
# ---------------------------------------------------------------------------

def _label_parts(label: str) -> tuple[str, str] | None:
    text = str(label or "")
    if "-" in text:
        ref, num = text.rsplit("-", 1)
        return ref, num
    if "." in text:
        ref, num = text.rsplit(".", 1)
        return ref, num
    return None


def _collect_net_infos(named: dict[str, list[str]],
                       unnamed: list[list[str]] | None = None) -> list[_NetInfo]:
    out: list[_NetInfo] = []
    for name, pins in named.items():
        out.append(_NetInfo(id=f"named:{name}", name=str(name), named=True,
                            pins=sorted(str(p) for p in pins)))
    if unnamed:
        groups = sorted((sorted(str(p) for p in g) for g in unnamed),
                        key=lambda g: tuple(g))
        for idx, pins in enumerate(groups, 1):
            out.append(_NetInfo(id=f"unnamed#{idx}", name=f"未命名网络 {idx}",
                                named=False, pins=pins))
    return out


def _pins_to_nets(parts: list[Any], nets: list[_NetInfo]
                  ) -> dict[tuple[str, str], str]:
    out: dict[tuple[str, str], str] = {}
    for net in nets:
        for label in net.pins:
            sp = _label_parts(label)
            if sp is not None:
                out[sp] = net.id
    return out


def _unit_label(part: Any, all_parts: list[Any]) -> str:
    ref = str(getattr(part, "ref", "") or "")
    same = [p for p in all_parts if str(getattr(p, "ref", "")) == ref]
    if len(same) <= 1:
        return ref
    pid = str(getattr(part, "part_id", "") or "")
    suffix = pid.rsplit(".", 1)[-1] if "." in pid else ""
    if suffix.isdigit() and 1 <= int(suffix) <= 26:
        return f"{ref}{chr(64 + int(suffix))}"
    return f"{ref}[{pid or 'unit'}]"


def _part_center(part: Any) -> tuple[float, float]:
    pins = list(getattr(part, "pins", []) or [])
    if pins:
        xs = [float(getattr(p, "x", 0.0) or 0.0) for p in pins]
        ys = [float(getattr(p, "y", 0.0) or 0.0) for p in pins]
        return (sum(xs) / len(xs), sum(ys) / len(ys))
    return (float(getattr(part, "x", 0.0) or 0.0),
            float(getattr(part, "y", 0.0) or 0.0))


# ---------------------------------------------------------------------------
# 核心分类
# ---------------------------------------------------------------------------

def _contains_any(text: str, words: tuple[str, ...]) -> bool:
    return any(w in text for w in words)


def _classify_core(part: Any, unit_label: str) -> _CoreSpec | None:
    ref = str(getattr(part, "ref", "") or "").strip()
    up_ref = ref.upper()
    pid = str(getattr(part, "part_id", "") or "")
    value = str(getattr(part, "value", "") or "")
    text = _clean_text(part)
    roles = _pin_roles(part)
    title = value or pid or ref

    if _contains_any(text, _TIMER_WORDS):
        label = "NE555 时钟产生" if "555" in text else f"{title} 定时/时钟产生"
        return _CoreSpec("timer", "mixed_signal", label, 0.95,
                         [f"{unit_label} 型号/文本命中定时器（{title}）"], roles)

    if _contains_any(text, _CONVERTER_WORDS):
        kind = "adc" if any(k in text for k in ("ADC", "ADS", "模数")) else (
            "dac" if any(k in text for k in ("DAC", "数模")) else "converter")
        label = (f"ADC 采样（{unit_label}）" if kind == "adc"
                 else f"DAC 输出（{unit_label}）" if kind == "dac"
                 else f"模数转换（{unit_label}）")
        return _CoreSpec(kind, "mixed_signal", label, 0.9,
                         [f"{unit_label} 型号/文本命中转换器（{title}）"], roles)

    if _contains_any(text, _REGULATOR_WORDS):
        return _CoreSpec("regulator", "power", f"电源转换（{unit_label}）", 0.9,
                         [f"{unit_label} 型号/文本命中稳压/电源（{title}）"], roles)

    if _contains_any(text, _REFERENCE_WORDS):
        return _CoreSpec("regulator", "power", f"电压基准（{unit_label}）", 0.9,
                         [f"{unit_label} 型号/文本命中电压基准（{title}）"], roles)

    has_opamp_pins = bool(roles["in_p"] and roles["in_n"] and roles["out"])
    if _contains_any(text, _COMPARATOR_WORDS):
        return _CoreSpec("comparator", "analog", f"{unit_label} 比较器", 0.9,
                         [f"{unit_label} 型号/文本命中比较器（{title}）"], roles)

    if has_opamp_pins:
        return _CoreSpec("opamp", "analog", f"{unit_label} 运放级", 0.88,
                         [f"{unit_label} 引脚名含 IN+/IN-/OUT（{title}）"], roles)

    if (up_ref.startswith(("Y", "X"))
            or _contains_any(text, ("CRYSTAL", "XTAL", "RESONATOR", "OSC", "TCXO"))):
        # 只有很小的可能性是普通连接器；Y/X 前缀按晶振/振荡器处理
        if len(getattr(part, "pins", []) or []) >= 2:
            return _CoreSpec("clock", "clock", f"晶振时钟（{unit_label}）", 0.9,
                             [f"{unit_label} 是晶振/时钟源（{title}）"], roles)

    if _contains_any(text, _LOGIC_WORDS):
        return _CoreSpec("logic", "digital", f"数字逻辑（{unit_label}）", 0.85,
                         [f"{unit_label} 型号/文本命中逻辑器件（{title}）"], roles)

    if (up_ref.startswith(("J", "CN", "USB", "CON"))
            or _contains_any(text, ("CONNECTOR", "HEADER", "连接器", "排针"))):
        return _CoreSpec("interface", "interface", f"对外接口（{unit_label}）", 0.85,
                         [f"{unit_label} 是连接器/排针"], roles)

    if up_ref.startswith(("U", "IC")) and ref:
        pins = len(getattr(part, "pins", []) or [])
        if pins >= 8:
            return _CoreSpec("controller", "digital", f"主控/数字核心（{unit_label}）",
                             0.78, [f"{unit_label} 为 {pins} 脚主芯片（{title}）"], roles)

    return None


# ---------------------------------------------------------------------------
# 图归属与叶子块
# ---------------------------------------------------------------------------

def _core_priority(kind: str) -> int:
    order = {
        "timer": 0, "opamp": 1, "comparator": 1, "regulator": 2,
        "adc": 2, "dac": 2, "converter": 2, "controller": 3,
        "logic": 3, "clock": 4, "interface": 5,
    }
    return order.get(kind, 9)


def _bfs_dist(start: str, adj: dict[str, set[str]]) -> dict[str, int]:
    dist = {start: 0}
    queue = [start]
    head = 0
    while head < len(queue):
        cur = queue[head]
        head += 1
        for nxt in sorted(adj.get(cur, ())):
            if nxt not in dist:
                dist[nxt] = dist[cur] + 1
                queue.append(nxt)
    return dist


def _direct_shared_core_pins(node: _ComponentNode, core: _ComponentNode,
                             nets: dict[str, _NetInfo]) -> int:
    shared_nets = {nid for nid in node.net_ids
                   if nid in core.net_ids and not nets[nid].is_global_rail}
    if not shared_nets:
        return 0
    count = 0
    for nid in shared_nets:
        met = nets[nid]
        for label in met.pins:
            sp = _label_parts(label)
            if sp is None:
                continue
            if sp[0] != core.ref:
                continue
            if any(str(pin.number) == sp[1] for pin in getattr(core.part, "pins", [])):
                count += 1
    return count


def _reachable_downstream(core_node: _ComponentNode, member_nodes: list[_ComponentNode],
                          start_nets: set[str], nets: dict[str, _NetInfo]) -> set[str]:
    frontier = {nid for nid in start_nets
                if nid in nets and nets[nid].kind == "signal"}
    changed = True
    while changed:
        changed = False
        for node in member_nodes:
            if node.key == core_node.key:
                continue
            node_sig = {nid for nid in node.net_ids
                        if nid in nets and nets[nid].kind == "signal"}
            if not node_sig:
                continue
            if node_sig & frontier:
                new = node_sig - frontier
                if new:
                    frontier.update(new)
                    changed = True
    return frontier


def _refine_opamp_leaf(leaf: _LeafBlock, core_node: _ComponentNode,
                       member_nodes: list[_ComponentNode],
                       nodes: dict[str, _ComponentNode],
                       nets: dict[str, _NetInfo]) -> None:
    roles = core_node.core.roles if core_node.core else {}
    in_p = roles.get("in_p", "")
    in_n = roles.get("in_n", "")
    out = roles.get("out", "")
    in_p_net = core_node.pins.get(str(in_p), "")
    in_n_net = core_node.pins.get(str(in_n), "")
    out_net = core_node.pins.get(str(out), "")
    leaf.input_nets = {n for n in (in_p_net, in_n_net)
                       if n and nets.get(n) and nets[n].kind == "signal"}
    leaf.output_nets = {n for n in (out_net,)
                        if n and nets.get(n) and nets[n].kind == "signal"}

    follower = bool(out_net and in_n_net and out_net == in_n_net)
    feedback_nodes: list[_ComponentNode] = []
    if not follower and out_net and in_n_net:
        for node in member_nodes:
            if node.key == core_node.key:
                continue
            sigs = {nid for nid in node.net_ids
                    if nid in nets and nets[nid].kind == "signal"}
            if out_net in sigs and in_n_net in sigs:
                feedback_nodes.append(node)

    if follower:
        leaf.role = "voltage_follower"
        leaf.label = f"{core_node.unit_label} 缓冲跟随"
    elif feedback_nodes:
        has_cap = any(str(n.ref).upper().startswith("C") for n in feedback_nodes)
        if has_cap:
            leaf.role = "integrator"
            leaf.label = f"{core_node.unit_label} 积分器"
        else:
            leaf.role = "feedback_amplifier"
            leaf.label = f"{core_node.unit_label} 反馈放大"
    elif in_p_net and in_n_net and out_net:
        # 运放单元没有任何输出→反相输入反馈：按比较器/开环级处理
        leaf.kind = "comparator"
        leaf.role = "comparator"
        leaf.label = f"{core_node.unit_label} 比较器"
        leaf.evidence.append(
            f"{core_node.unit_label} 无输出到反相输入的反馈，按比较器功能处理")
    else:
        leaf.role = "opamp"
        leaf.label = f"{core_node.unit_label} 运放级"

    leaf.downstream_nets = _reachable_downstream(
        core_node, member_nodes, leaf.output_nets, nets)
    leaf.signal_nets = {
        nid for node in member_nodes for nid in node.net_ids
        if nid in nets and nets[nid].kind == "signal"
    }
    leaf.output_nets = leaf.output_nets or set()
    leaf.input_nets = leaf.input_nets or set()


def _refine_simple_leaf(leaf: _LeafBlock, core_node: _ComponentNode,
                        member_nodes: list[_ComponentNode],
                        nets: dict[str, _NetInfo]) -> None:
    roles = core_node.core.roles if core_node.core else {}
    leaf.signal_nets = {
        nid for node in member_nodes for nid in node.net_ids
        if nid in nets and nets[nid].kind == "signal"
    }
    out = roles.get("out", "")
    out_net = core_node.pins.get(str(out), "")
    if out_net and nets.get(out_net) and nets[out_net].kind == "signal":
        leaf.output_nets = {out_net}
        leaf.downstream_nets = _reachable_downstream(
            core_node, member_nodes, {out_net}, nets)
    # 定时器的触发/门限脚是控制输入，不用于模拟级联方向
    leaf.input_nets = set()


def _merge_core_leaves(project_parts: list[Any], nodes: dict[str, _ComponentNode],
                       nets: list[_NetInfo], unnamed: list[list[str]] | None,
                       ) -> tuple[list[_LeafBlock], dict[str, str]]:
    net_by_id = {n.id: n for n in nets}
    scope_nodes = [nodes[k] for k in sorted(nodes)]
    preassigned: dict[str, str] = {}
    leaves: dict[str, _LeafBlock] = {}

    # 预识别晶振 + 负载电容；detect_patterns 需要一个 ref->part 唯一的结构，
    # 晶振/电容的位号不会多单元，因此用 scope_parts 足够。
    pattern_nets = {n.name if n.named else n.id: n.pins for n in nets}
    pats = detect_patterns([n.part for n in scope_nodes], pattern_nets)
    crystal_blocks: list[list[str]] = []
    for pat in pats:
        if pat.kind != "crystal":
            continue
        refs = list(dict.fromkeys(str(r) for r in pat.parts))
        keys = [n.key for n in scope_nodes if n.ref in refs]
        if not keys:
            continue
        core_ref = next((n.ref for n in scope_nodes
                         if n.key in keys and n.ref.upper().startswith(("Y", "X"))),
                        refs[0])
        label = f"晶振时钟（{core_ref}）"
        leaf_id = f"clock:{core_ref}"
        leaf = _LeafBlock(
            leaf_id=leaf_id, kind="clock", domain="clock", label=label,
            core_refs=[core_ref], unit_labels=[core_ref], core_keys=[],
            node_keys=keys, refs=sorted({n.ref for n in scope_nodes if n.key in keys}),
            evidence=[f"识别为晶振 + 负载电容时钟源（{core_ref}）"],
            confidence=0.95, role="crystal_oscillator",
            signal_nets={
                nid for n in scope_nodes if n.key in keys
                for nid in n.net_ids
                if nid in net_by_id and net_by_id[nid].kind == "signal"
            },
        )
        for k in keys:
            preassigned[k] = leaf_id
        leaves[leaf_id] = leaf

    # 预识别按键/复位电路（按键开关 + 同信号网上的上拉/下拉电阻、去抖电容、保护二极管）
    led_refs = {str(r) for p in pats if p.kind == "led_branch" for r in p.parts}
    for sw in scope_nodes:
        if sw.key in preassigned or not _is_button_part(sw.part):
            continue
        sw_sigs = {
            nid for nid in sw.net_ids
            if nid in net_by_id and not net_by_id[nid].is_global_rail
        }
        keys = [sw.key]
        if sw_sigs:
            for cand in scope_nodes:
                if cand.key == sw.key or cand.key in preassigned:
                    continue
                if cand.pin_count != 2 or cand.ref in led_refs:
                    continue
                if not _PASSIVE_REF_RE.match(cand.ref):
                    continue
                cand_sigs = {
                    nid for nid in cand.net_ids
                    if nid in net_by_id and not net_by_id[nid].is_global_rail
                }
                # 只收编跨接在该按键信号网与电源/地（或纯在该信号网内）的外围电阻/电容/保护管
                if cand_sigs and cand_sigs <= sw_sigs:
                    keys.append(cand.key)
        is_reset = any(
            any(w in net_by_id[nid].name.upper() for w in ("RST", "RESET"))
            for nid in sw_sigs if nid in net_by_id and net_by_id[nid].named
        )
        role = "reset_button" if is_reset else "button_circuit"
        label = (f"复位按键（{sw.ref}）" if is_reset else f"按键电路（{sw.ref}）")
        leaf_id = f"button:{sw.ref}"
        leaf = _LeafBlock(
            leaf_id=leaf_id, kind="button", domain="control", label=label,
            core_refs=[sw.ref], unit_labels=[sw.unit_label], core_keys=[sw.key],
            node_keys=keys, refs=sorted({n.ref for n in scope_nodes if n.key in keys}),
            evidence=[f"识别为{'复位' if is_reset else ''}按键电路（{sw.ref} 及 {len(keys) - 1} 个外围阻容）"],
            confidence=0.92, role=role,
            signal_nets={
                nid for n in scope_nodes if n.key in keys
                for nid in n.net_ids
                if nid in net_by_id and net_by_id[nid].kind == "signal"
            },
        )
        for k in keys:
            preassigned[k] = leaf_id
        leaves[leaf_id] = leaf

    # 核心种子
    for node in scope_nodes:
        if node.key in preassigned:
            continue
        core = _classify_core(node.part, node.unit_label)
        if core is not None:
            node.core = core

    core_nodes = [n for n in scope_nodes if n.core is not None]
    active_nodes = [n for n in scope_nodes if n.key not in preassigned]

    # 组件邻接：仅非全局电源轨
    adj: dict[str, set[str]] = {n.key: set() for n in active_nodes}
    by_net: dict[str, list[str]] = {}
    for node in active_nodes:
        for nid in node.net_ids:
            net = net_by_id.get(nid)
            if net is None or net.is_global_rail:
                continue
            by_net.setdefault(nid, []).append(node.key)
    for keys in by_net.values():
        uniq = sorted(set(keys))
        if len(uniq) < 2:
            continue
        for i, a in enumerate(uniq):
            for b in uniq[i + 1:]:
                adj[a].add(b)
                adj[b].add(a)

    # 每个核心的 BFS 距离
    dist_by_core: dict[str, dict[str, int]] = {}
    for core in core_nodes:
        # 不允许穿过另一个核心进入它的归属范围；截断在其它核心处
        dist: dict[str, int] = {core.key: 0}
        queue = [core.key]
        head = 0
        other_cores = {c.key for c in core_nodes if c.key != core.key}
        while head < len(queue):
            cur = queue[head]
            head += 1
            for nxt in sorted(adj.get(cur, ())):
                if nxt in dist:
                    continue
                if nxt in other_cores:
                    continue
                dist[nxt] = dist[cur] + 1
                queue.append(nxt)
        dist_by_core[core.key] = dist

    assignment: dict[str, str] = {}
    assign_method: dict[str, str] = {}
    for node in active_nodes:
        if node.core is not None:
            assignment[node.key] = node.key
            assign_method[node.key] = "core"
            continue
        best: tuple[Any, str] | None = None
        for core in core_nodes:
            d = dist_by_core.get(core.key, {}).get(node.key)
            if d is None:
                continue
            shared = _direct_shared_core_pins(node, core, net_by_id)
            key = (d, -shared, _core_priority(core.core.kind), core.key)
            if best is None or key < best[0]:
                best = (key, core.key)
        if best is not None:
            assignment[node.key] = best[1]
            assign_method[node.key] = "graph"
            continue
        # 纯电源/地或与所有核心都不连通：优先归属共享同一非地电源轨的非接口核心（如芯片/LDO），
        # 避免去耦电容（如 C14 / C33）被距离较近的纯排针/USB 接口抢走。
        if core_nodes:
            nx, ny = _part_center(node.part)
            node_pwr = {
                nid for nid in node.net_ids
                if nid in net_by_id and net_by_id[nid].kind == "power"
            }
            non_iface = [c for c in core_nodes if c.core.kind != "interface"]
            same_pwr_cores = [
                c for c in (non_iface or core_nodes)
                if node_pwr and (node_pwr & set(c.net_ids))
            ]
            # 若该电源轨只在少数非接口核心出现（如 1.8V 只连 U5、VDD_LDO 只连 U7），优先归属它们
            cand_cores = same_pwr_cores or non_iface or core_nodes
            best_core = None
            best_dist = None
            for core in cand_cores:
                cx, cy = _part_center(core.part)
                d2 = (nx - cx) ** 2 + (ny - cy) ** 2
                rank = (round(d2, 6), _core_priority(core.core.kind), core.key)
                if best_dist is None or rank < best_dist:
                    best_dist = rank
                    best_core = core
            if best_core is not None:
                assignment[node.key] = best_core.key
                assign_method[node.key] = "spatial"

    # 无线圈核心转换 >1 时：按信号连通分量切无源子块
    if not core_nodes:
        # 没有核心时，把通过非全局电源轨相连的器件各成一个无源块
        seen: set[str] = set()
        components: list[list[str]] = []
        for node in active_nodes:
            if node.key in seen:
                continue
            comp: list[str] = []
            stack = [node.key]
            seen.add(node.key)
            while stack:
                cur = stack.pop()
                comp.append(cur)
                for nxt in adj.get(cur, ()):
                    if nxt not in seen:
                        seen.add(nxt)
                        stack.append(nxt)
            components.append(comp)
        for idx, comp in enumerate(sorted(components, key=lambda c: sorted(c)), 1):
            comp_nodes = [nodes[k] for k in comp]
            refs = sorted({n.ref for n in comp_nodes})
            leaf_id = f"passive:{idx}"
            leaf = _LeafBlock(
                leaf_id=leaf_id, kind="passive", domain="passive",
                label=f"无源网络（{'、'.join(refs[:3])}{'…' if len(refs) > 3 else ''}）",
                core_refs=[], unit_labels=[], core_keys=[], node_keys=comp,
                refs=refs,
                evidence=["未识别到有源核心，按信号连通的元件组作为候选功能区"],
                confidence=0.45, role="passive_network",
            )
            leaves[leaf_id] = leaf
            for k in comp:
                assignment[k] = leaf_id
                assign_method[k] = "passive_component"

    # 核心 → 叶子；外围件按 assignment 归入叶子
    assigned_nodes: dict[str, list[_ComponentNode]] = {}
    core_by_key = {c.key: c for c in core_nodes}
    for key, leaf_id in assignment.items():
        assigned_nodes.setdefault(leaf_id, []).append(nodes[key])
    for core in core_nodes:
        members = [core] + [n for n in assigned_nodes.get(core.key, [])
                            if n.key != core.key]
        refs = sorted({n.ref for n in members})
        leaf = _LeafBlock(
            leaf_id=f"leaf:{core.key}", kind=core.core.kind,
            domain=core.core.domain, label=core.core.label,
            core_refs=[core.ref], unit_labels=[core.unit_label],
            core_keys=[core.key], node_keys=[n.key for n in members],
            refs=refs, evidence=list(core.core.evidence),
            confidence=core.core.confidence, role=core.core.kind,
        )
        n_graph = sum(1 for n in members if n.key != core.key
                      and assign_method.get(n.key) == "graph")
        n_spatial = sum(1 for n in members if n.key != core.key
                        and assign_method.get(n.key) == "spatial")
        if n_graph:
            leaf.evidence.append(f"按非全局电源网归属 {n_graph} 个外围器件")
        if n_spatial:
            leaf.evidence.append(
                f"{n_spatial} 个仅电源/地或孤立器件按现有位置就近归属")
        if leaf.kind in _OPAMP_KINDS:
            leaf.kind = core.core.kind
            _refine_opamp_leaf(leaf, core, members, nodes, net_by_id)
            if leaf.kind == "comparator" and core.core.kind == "opamp":
                leaf.domain = "analog"
        else:
            _refine_simple_leaf(leaf, core, members, net_by_id)
        leaves[leaf.leaf_id] = leaf

    return list(leaves.values()), assignment


# ---------------------------------------------------------------------------
# 合并与一级分区输出
# ---------------------------------------------------------------------------

def _union_find_leaf_merge(leaves: list[_LeafBlock],
                           nets: dict[str, _NetInfo]) -> list[list[_LeafBlock]]:
    parent = {l.leaf_id: l.leaf_id for l in leaves}
    by_id = {l.leaf_id: l for l in leaves}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # 1) 同一物理封装的多单元器件必须归属同一一级区
    ref_to_leaves: dict[str, list[str]] = {}
    for leaf in leaves:
        for ref in leaf.core_refs:
            ref_to_leaves.setdefault(ref, []).append(leaf.leaf_id)
    for ids in ref_to_leaves.values():
        for other in ids[1:]:
            union(ids[0], other)

    # 2) 信号相连的运放/比较器级 → 一条模拟信号链
    signal_nets = {nid for nid, net in nets.items() if net.kind == "signal"}
    leaf_signal = {l.leaf_id: set(l.signal_nets) & signal_nets for l in leaves}
    analog = [l for l in leaves if l.kind in _ANALOG_KINDS]
    for i, a in enumerate(analog):
        for b in analog[i + 1:]:
            if leaf_signal[a.leaf_id] & leaf_signal[b.leaf_id]:
                union(a.leaf_id, b.leaf_id)

    # 3) 信号相连的离散逻辑块 → 数字逻辑块
    logic = [l for l in leaves if l.kind == "logic"]
    for i, a in enumerate(logic):
        for b in logic[i + 1:]:
            if leaf_signal[a.leaf_id] & leaf_signal[b.leaf_id]:
                union(a.leaf_id, b.leaf_id)

    # 4) 同页多个对外接口（如 J1/J2/J3/J4 或 USB1~USB5）合并成一个对外接口分区，避免碎片化
    ifaces = [l for l in leaves if l.kind == "interface"]
    if len(ifaces) >= 2:
        for other in ifaces[1:]:
            union(ifaces[0].leaf_id, other.leaf_id)

    # 4b) 同页多个按键电路合并为一个按键电路分区，避免多按键碎片化
    buttons = [l for l in leaves if l.kind == "button"]
    if len(buttons) >= 2:
        for other in buttons[1:]:
            union(buttons[0].leaf_id, other.leaf_id)

    # 5) 仅 1 个器件的孤立晶振（无外挂负载电容，如 SL2.1A 的 X5）并回所连主芯片分区，不单拉 1 件小框
    for leaf in leaves:
        if leaf.kind == "clock" and len(leaf.refs) == 1:
            partners = [
                other for other in leaves
                if other.leaf_id != leaf.leaf_id
                and other.kind in ("controller", "adc", "dac", "converter", "timer")
                and (leaf_signal[leaf.leaf_id] & leaf_signal[other.leaf_id])
            ]
            if len(partners) == 1:
                union(partners[0].leaf_id, leaf.leaf_id)

    groups: dict[str, list[_LeafBlock]] = {}
    for leaf in leaves:
        groups.setdefault(find(leaf.leaf_id), []).append(by_id[leaf.leaf_id])
    return list(groups.values())


def _ordered_chains(leaves: list[_LeafBlock],
                    nets: dict[str, _NetInfo]) -> list[list[str]]:
    """按信号流对一组运放叶子排序，返回主链优先的链列表。"""
    ids = [l.leaf_id for l in leaves]
    if len(ids) <= 1:
        return [ids] if ids else []
    by_id = {l.leaf_id: l for l in leaves}
    signal_nets = {nid for nid, net in nets.items() if net.kind == "signal"}
    succ: dict[str, set[str]] = {i: set() for i in ids}
    for a in leaves:
        anets = set(a.downstream_nets) & signal_nets
        for b in leaves:
            if a.leaf_id == b.leaf_id:
                continue
            if (set(b.input_nets) & signal_nets) & anets:
                succ[a.leaf_id].add(b.leaf_id)

    paths: list[list[str]] = []

    def longest_from(start: str, seen: frozenset[str]) -> list[str]:
        best = [start]
        for nxt in sorted(succ.get(start, ())):
            if nxt in seen:
                continue
            cand = [start] + longest_from(nxt, seen | {nxt})
            if len(cand) > len(best) or (
                    len(cand) == len(best) and cand < best):
                best = cand
        return best

    remaining = set(ids)
    while remaining:
        sources = [i for i in ids if i in remaining
                   and not any(i in succ[p] for p in remaining if p != i)]
        if not sources:
            sources = sorted(remaining)
        candidates = [longest_from(s, frozenset({s})) for s in sources]
        candidates.sort(key=lambda p: (-len(p), p))
        chain = [i for i in candidates[0] if i in remaining]
        if not chain:
            chain = [min(remaining)]
        paths.append(chain)
        remaining.difference_update(chain)
    # 主链优先，再按链首位号稳定排序
    paths.sort(key=lambda p: (-len(p), p[0]))
    return paths


def _primary_identity(group: list[_LeafBlock], nets: dict[str, _NetInfo]) -> dict[str, Any]:
    kinds = [l.kind for l in group]
    core_refs = sorted({r for l in group for r in l.core_refs})
    refs = sorted({r for l in group for r in l.refs})
    unit_labels = sorted({u for l in group for u in l.unit_labels})
    has_opamp = any(k in _ANALOG_KINDS for k in kinds)

    if has_opamp:
        kind = "analog_chain" if len(group) > 1 else "opamp"
        domain = "analog"
        label = f"运放信号处理（{'/'.join(core_refs)}）" if core_refs else "运放信号处理"
        policy = "signal_flow_chain"
        templates = ["opamp", "series_parallel"]
        dirs = "left_to_right"
        axis = "x"
    elif all(k == "logic" for k in kinds):
        kind = "logic"
        domain = "digital"
        label = (f"数字逻辑（{'/'.join(core_refs)}）" if len(group) == 1
                 else "数字逻辑")
        policy = "logic_block"
        templates = ["chip_core", "series_parallel"]
        dirs = "left_to_right"
        axis = "x"
    elif all(k == "interface" for k in kinds):
        kind = "interface"
        domain = "interface"
        label = (f"对外接口（{'/'.join(core_refs)}）" if core_refs else "对外接口")
        policy = "interface_block"
        templates = ["header_pins_left", "header_pins_right"]
        dirs = "left_to_right"
        axis = "x"
    elif all(k == "button" for k in kinds):
        kind = "button"
        domain = "control"
        all_reset = all(l.role == "reset_button" for l in group)
        prefix = "复位按键" if all_reset else "按键电路"
        label = (f"{prefix}（{'/'.join(core_refs)}）" if core_refs else prefix)
        policy = "button_circuit"
        templates = ["reset_block", "series_parallel"]
        dirs = "left_to_right"
        axis = "y"
    elif len(group) > 1 and "clock" in kinds and any(
        k in ("controller", "adc", "dac", "converter", "timer") for k in kinds
    ) and all(
        k in ("controller", "adc", "dac", "converter", "timer", "clock") for k in kinds
    ):
        main_leaf = next(l for l in group if l.kind != "clock")
        kind, domain = main_leaf.kind, main_leaf.domain
        label = main_leaf.label
        policy = "converter_core" if kind in ("adc", "dac", "converter") else "core_with_peripherals"
        templates = ["chip_container", "decoupling_row", "crystal_2pin", "reset_block"]
        dirs = "left_to_right"
        axis = "x"
    elif len(group) == 1:
        l = group[0]
        kind, domain = l.kind, l.domain
        if l.kind == "timer":
            label = f"{l.label}（{'/'.join(core_refs)}）"
            policy, templates, dirs, axis = (
                "functional_core", ["chip_container", "series_parallel",
                                     "decoupling_row"], "left_to_right", "x")
        elif l.kind == "clock":
            label = l.label
            policy, templates, dirs, axis = (
                "clock_source", ["crystal_2pin", "osc_4pin_passive",
                                 "osc_4pin_active"], "left_to_right", "x")
        elif l.kind == "regulator":
            label = l.label
            policy, templates, dirs, axis = (
                "power_stage", ["ldo_3pin", "series_parallel"], "left_to_right", "x")
        elif l.kind in ("adc", "dac", "converter"):
            label = l.label
            policy, templates, dirs, axis = (
                "converter_core", ["chip_core", "decoupling_row"], "left_to_right", "x")
        elif l.kind == "controller":
            label = l.label
            policy, templates, dirs, axis = (
                "core_with_peripherals", ["chip_container", "decoupling_row",
                                          "crystal_2pin", "reset_block"],
                "left_to_right", "x")
        elif l.kind == "interface":
            label = l.label
            policy, templates, dirs, axis = (
                "interface_block", ["header_pins_left", "header_pins_right"],
                "left_to_right", "x")
        elif l.kind == "passive":
            label = l.label
            policy, templates, dirs, axis = (
                "passive_network", ["series_parallel"], "left_to_right", "x")
        else:
            label = l.label
            policy, templates, dirs, axis = (
                "functional_core", ["series_parallel"], "left_to_right", "x")
    else:
        kind = "mixed_function"
        domain = "mixed_signal"
        label = "混合功能块（" + "、".join(sorted(set(kinds))) + "）"
        policy, templates, dirs, axis = (
            "functional_core", ["series_parallel"], "left_to_right", "x")

    return {
        "kind": kind, "domain": domain, "label": label,
        "refs": refs, "core_refs": core_refs, "unit_labels": unit_labels,
        "layout_policy": policy, "suggested_templates": templates,
        "axis": axis, "flow_direction": dirs,
    }


def _ports_for_partition(partition_refs: list[str], all_refs_by_label: dict[str, str],
                         net_infos: dict[str, _NetInfo],
                         partition_label_by_ref: dict[str, str]) -> list[dict[str, Any]]:
    refs = set(partition_refs)
    out: list[dict[str, Any]] = []
    kind_order = {"signal": 0, "reference": 1, "power": 2, "ground": 3}
    for nid, net in net_infos.items():
        internal: list[str] = []
        external: list[str] = []
        external_refs: set[str] = set()
        for label in net.pins:
            sp = _label_parts(label)
            if sp is None:
                continue
            if sp[0] in refs:
                internal.append(f"{sp[0]}.{sp[1]}")
            else:
                external.append(f"{sp[0]}.{sp[1]}")
                external_refs.add(sp[0])
        if not internal or not external:
            continue
        ext_mods = sorted({partition_label_by_ref.get(r, "scope外/其他图页")
                           for r in external_refs})
        out.append({
            "net": net.name if net.named else net.id,
            "named": net.named,
            "kind": net.kind,
            "direction": ("power" if net.kind in ("power", "ground")
                          else "signal"),
            "internal_pins": sorted(internal),
            "external_pins": sorted(external),
            "external_partitions": ext_mods,
        })
    out.sort(key=lambda p: (kind_order.get(p["kind"], 9), not p["named"], p["net"]))
    return out


def _build_primary_partitions(leaves: list[_LeafBlock],
                              nets: dict[str, _NetInfo],
                              scope_refs: list[str]) -> list[dict[str, Any]]:
    merged = _union_find_leaf_merge(leaves, nets)
    # 将每个叶子所属的主分区映射，用于 ports 的 external_partitions
    provisional: list[dict[str, Any]] = []
    for i, group in enumerate(sorted(merged, key=lambda g: (
            _primary_identity(g, nets)["label"], sorted(l.leaf_id for l in g))), 1):
        identity = _primary_identity(group, nets)
        prov = {
            "id": f"p{i}", "leaves": group, **identity,
        }
        provisional.append(prov)

    ref_partition_label: dict[str, str] = {}
    for p in provisional:
        for r in p["refs"]:
            ref_partition_label[r] = p["label"]

    out: list[dict[str, Any]] = []
    for p in provisional:
        group: list[_LeafBlock] = p["leaves"]
        signal_flow: dict[str, Any] | None = None
        if p["kind"] in ("analog_chain", "opamp") or any(
                l.kind in _ANALOG_KINDS for l in group):
            chains = _ordered_chains(group, nets)
            by_leaf = {l.leaf_id: l for l in group}
            stages = []
            for lid in [x for chain in chains for x in chain]:
                leaf = by_leaf[lid]
                stages.append({
                    "leaf": lid,
                    "unit": leaf.unit_labels[0] if leaf.unit_labels else lid,
                    "label": leaf.label,
                    "function": leaf.role,
                    "kind": leaf.kind,
                    "input_nets": sorted(
                        nets[n].display for n in leaf.input_nets if n in nets),
                    "output_nets": sorted(
                        nets[n].display for n in leaf.output_nets if n in nets),
                })
            main_chain = chains[0] if chains else []
            if main_chain:
                p["layout_policy"] = "signal_flow_chain"
                p["flow_direction"] = "left_to_right"
            signal_flow = {
                "chains": [[by_leaf[x].unit_labels[0] if by_leaf[x].unit_labels
                            else x for x in c] for c in chains],
                "main_chain": [by_leaf[x].unit_labels[0]
                               if by_leaf[x].unit_labels else x for x in main_chain],
                "stage_order": [s["unit"] for s in stages],
                "stages": stages,
            }
        ports = _ports_for_partition(p["refs"], {}, nets, ref_partition_label)
        evidence: list[str] = []
        for leaf in group:
            for ev in leaf.evidence:
                if ev not in evidence:
                    evidence.append(ev)
        # 合并规则证据
        by_ref: dict[str, list[_LeafBlock]] = {}
        for leaf in group:
            for ref in leaf.core_refs:
                by_ref.setdefault(ref, []).append(leaf)
        for ref, ls in by_ref.items():
            if len(ls) > 1:
                units = [l.unit_labels[0] for l in ls if l.unit_labels]
                evidence.append(
                    f"同一物理芯片 {ref} 的 {len(ls)} 个单元（{'/'.join(units)}）"
                    "属于同一一级分区，不把多单元器件拆散")
        if signal_flow and len(group) > 1:
            evidence.append(
                "模拟运放级按信号流合并为一条处理链："
                + " → ".join(signal_flow["main_chain"]))
        conf = min([l.confidence for l in group] or [0.5])
        out.append({
            "id": p["id"],
            "label": p["label"],
            "kind": p["kind"],
            "domain": p["domain"],
            "members": p["refs"],
            "core_refs": p["core_refs"],
            "units": p["unit_labels"],
            "leaf_blocks": [l.leaf_id for l in group],
            "confidence": round(conf, 2),
            "ports": ports,
            "layout_policy": p["layout_policy"],
            "layout_hint": {
                "policy": p["layout_policy"],
                "axis": p.get("axis", "x"),
                "flow_direction": p.get("flow_direction", "left_to_right"),
                "suggested_templates": p.get("suggested_templates", []),
            },
            "signal_flow": signal_flow,
            "evidence": evidence,
        })
    return out


def _plan_from_parts(parts: list[Any], nets: list[_NetInfo], page: str,
                     scope_refs: list[str] | None,
                     region_info: dict[str, Any] | None) -> dict[str, Any]:
    # 只分析 scope 中的真实器件；net list 仍包含整块板/整页以保留外部端口
    scope_set = set(scope_refs) if scope_refs is not None else {
        str(getattr(p, "ref", "")) for p in parts}
    scope_parts = [p for p in parts if str(getattr(p, "ref", "")) in scope_set]
    if not scope_parts:
        return {
            "schema": SCHEMA, "page": page, "scope": region_info or {"kind": "page"},
            "decision": "keep", "confidence": 0.0, "reasons": ["没有可分析的真实器件"],
            "leaf_blocks": [], "primary_partitions": [], "split_actions": [],
            "coverage": {"all_refs": sorted(scope_set), "assigned_refs": [],
                         "unassigned_refs": sorted(scope_set)},
        }

    pin_net = _pins_to_nets(parts, nets)
    all_parts_by_ref = {str(getattr(p, "ref", "")): p for p in parts}
    nodes: dict[str, _ComponentNode] = {}
    for idx, part in enumerate(scope_parts):
        ref = str(getattr(part, "ref", "") or "")
        pid = str(getattr(part, "part_id", "") or "")
        primitive = str(getattr(part, "primitive_id", "") or "")
        key = primitive or f"{ref}:{pid}:{idx}"
        if key in nodes:
            key = f"{key}:{idx}"
        pins: dict[str, str] = {}
        for pin in getattr(part, "pins", []) or []:
            num = str(getattr(pin, "number", "") or "")
            nid = pin_net.get((ref, num))
            if nid is not None:
                pins[num] = nid
        nodes[key] = _ComponentNode(
            key=key, part=part, ref=ref,
            unit_label=_unit_label(part, scope_parts),
            part_id=pid, pins=pins, net_ids=set(pins.values()),
        )

    net_by_id = {n.id: n for n in nets}
    leaves, assignment = _merge_core_leaves(parts, nodes, nets, None)
    leaves_by_id = {l.leaf_id: l for l in leaves}
    primaries = _build_primary_partitions(leaves, net_by_id, sorted(scope_set))

    # ---- 校正 leaf output_nets 的展示（给 JSON 用） -----------------------
    leaf_dicts: list[dict[str, Any]] = []
    for leaf in sorted(leaves, key=lambda l: l.leaf_id):
        d = {
            "id": leaf.leaf_id,
            "kind": leaf.kind,
            "domain": leaf.domain,
            "label": leaf.label,
            "function": leaf.role,
            "members": leaf.refs,
            "units": leaf.unit_labels,
            "core_refs": leaf.core_refs,
            "confidence": round(leaf.confidence, 2),
            "evidence": leaf.evidence,
            "input_nets": sorted(net_by_id[n].display
                                 for n in leaf.input_nets if n in net_by_id),
            "output_nets": sorted(net_by_id[n].display
                                  for n in leaf.output_nets if n in net_by_id),
            "signal_nets": sorted(net_by_id[n].display
                                  for n in leaf.signal_nets if n in net_by_id),
        }
        leaf_dicts.append(d)

    assigned_refs = sorted({r for d in primaries for r in d["members"]})
    all_refs = sorted({str(getattr(p, "ref", "")) for p in scope_parts})
    unassigned = sorted(set(all_refs) - set(assigned_refs))
    n_core_partitions = sum(1 for p in primaries if p["core_refs"])
    if len(primaries) <= 1:
        decision = "keep"
        confidence = primaries[0]["confidence"] if primaries else 0.5
    elif n_core_partitions >= 2:
        decision = "split"
        confidence = round(min(p["confidence"] for p in primaries), 2)
    else:
        decision = "review"
        confidence = 0.5

    reasons: list[str] = []
    if primaries:
        desc = "、".join(f"{p['label']}（{p['kind']}，{len(p['members'])} 件）"
                         for p in primaries)
        reasons.append(f"识别到 {len(primaries)} 个功能区：{desc}")
    if decision == "split":
        reasons.append(
            "候选功能区各有独立核心/可命名功能，且不属于同一物理多单元封装，"
            "满足拆分为多个一级分区的条件")
    elif decision == "keep":
        reasons.append("只有一个功能区；外围器件均为该核心的附属网络，建议保持一个一级分区")
    else:
        reasons.append("存在无源/不确定块或多个候选，需人工确认后再拆分区")
    for p in primaries:
        if p["kind"] == "analog_chain":
            reasons.append(f"{p['label']}：模拟级联按信号流排列为 "
                           f"{' → '.join(p['signal_flow']['main_chain'])}")
    # 同一芯片多单元合并不拆的证据
    for p in primaries:
        for ev in p["evidence"]:
            if "同一物理芯片" in ev:
                reasons.append(ev)

    plan = {
        "schema": SCHEMA,
        "page": page,
        "scope": region_info or {"kind": "page", "ref_count": len(all_refs)},
        "decision": decision,
        "confidence": confidence,
        "reasons": reasons,
        "leaf_blocks": leaf_dicts,
        "primary_partitions": primaries,
        "split_actions": [
            {
                "action": "create_primary_partition",
                "label": p["label"],
                "members": p["members"],
                "kind": p["kind"],
                "ports": p["ports"],
                "layout_policy": p["layout_policy"],
                "notes": ["拆分后跨区连接只使用同名网络端口"],
            }
            for p in primaries
        ] if decision == "split" else [],
        "coverage": {
            "all_refs": all_refs,
            "assigned_refs": assigned_refs,
            "unassigned_refs": unassigned,
            "leaf_count": len(leaves),
        },
    }
    return plan


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

def plan_primary_partitions_from_data(
    parts: list[Any],
    named_nets: dict[str, list[str]],
    unnamed_nets: list[list[str]] | None = None,
    page: str = "",
    scope_refs: list[str] | None = None,
    region_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """纯数据入口（测试/外部识别结果可用）。"""
    nets = _collect_net_infos(named_nets, unnamed_nets)
    return _plan_from_parts(parts, nets, page, scope_refs, region_info)


def plan_primary_partitions(project, page: str,
                            region_ref: str | None = None) -> dict[str, Any]:
    """从工程读取 page（可限定某个现有 RECT 一级分区）并给出功能区拆分计划。"""
    view = project.for_page(page) if hasattr(project, "for_page") else project
    ir = build_ir(view)
    nl = solve(ir)
    named: dict[str, list[str]] = {str(k): list(v) for k, v in nl.nets.items()}
    unnamed: list[list[str]] = [list(v) for v in nl.unnamed]
    named_conflicts = {str(k): list(v) for k, v in nl.conflicts.items()}
    # 冲突网按命名网处理以便被看见（正常工程不会出现）
    for k, v in named_conflicts.items():
        named.setdefault(f"__conflict__:{k}", list(v))

    page_parts = [p for p in ir.real_parts if p.page == page]
    region_info: dict[str, Any] | None = None
    scope_refs: list[str] | None = None
    scope_parts = page_parts
    if region_ref:
        region = next((r for r in ir.regions
                       if r.page == page and (r.id == region_ref
                                              or r.label == region_ref)), None)
        if region is None:
            raise ValueError(f"页 {page} 上找不到分区 {region_ref!r}")
        parts_in_region = [p for p in ir.real_parts
                           if p.page == page
                           and (p.region_id == region.id
                                or region.contains(p.x, p.y))]
        scope_parts = parts_in_region
        scope_refs = sorted({p.ref for p in parts_in_region})
        region_info = {
            "kind": "region",
            "region_id": region.id,
            "region_label": region.label or region.id,
            "bbox": [round(region.x1, 2), round(region.y1, 2),
                     round(region.x2, 2), round(region.y2, 2)],
            "ref_count": len(scope_refs),
        }
    if scope_refs is None:
        scope_refs = sorted({p.ref for p in page_parts})

    # 用整块板的 Netlist 作为外部连接背景；只把该页器件作为可分组器件传入
    all_nets = _collect_net_infos(named, unnamed)
    # 注意：parts 需要包括全板器件吗？我们只需要 scope 内部的 Part 对象建立节点；
    # 但 _parts_to_nets 需要 pin_net 映射来自 all_nets（已由 Netlist 给出）。
    # _plan_from_parts 会按 scope_refs 筛选，所以传整页器件即可。
    plan = _plan_from_parts(scope_parts, all_nets, page, scope_refs, region_info)
    return plan


def layout_primary_bboxes(
    plan: dict[str, Any],
    canvas_bbox: tuple[float, float, float, float],
    parts_by_ref: dict[str, Any] | None = None,
    gap: float = 16.0,
) -> dict[str, list[float]]:
    """把 ``plan_primary_partitions`` 产出的一级分区列表切分成互不重叠的画布 RECT 框。

    按总引脚数与最大器件高度分配面积：
    - 1 个区：占满 canvas；
    - 2 个区：左右分栏；
    - 3~4 个区：若存在需要较高空间的接口区（如 20 脚排针），自动切 2×2 网格；
      否则主核心区占左列全高、其余辅助功能区在右列自上而下整齐堆叠；
    - ≥5 个区：按 2 列或 3 列网格均衡切分。
    """
    primaries = list(plan.get("primary_partitions") or [])
    if not primaries:
        return {}
    x1, y1, x2, y2 = (float(canvas_bbox[0]), float(canvas_bbox[1]),
                      float(canvas_bbox[2]), float(canvas_bbox[3]))
    W, H = x2 - x1, y2 - y1
    if len(primaries) == 1:
        return {primaries[0]["id"]: [round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)]}

    def _stats(p: dict[str, Any]) -> tuple[int, int, float]:
        refs = p.get("members") or []
        pins = 0
        max_h = 40.0
        for r in refs:
            part = (parts_by_ref or {}).get(r)
            if part is not None:
                ps = getattr(part, "pins", None) or []
                pins += len(ps)
                if ps:
                    ys = [float(getattr(pp, "local_y", 0.0) or 0.0) for pp in ps]
                    xs = [float(getattr(pp, "local_x", 0.0) or 0.0) for pp in ps]
                    span = max(max(ys) - min(ys), max(xs) - min(xs))
                    max_h = max(max_h, span + 40.0)
            else:
                pins += 2
        return len(refs), max(pins, 4), max_h

    ranked = sorted(
        primaries,
        key=lambda p: (
            0 if p.get("kind") in ("controller", "adc", "dac", "converter", "analog_chain", "opamp", "timer") else 1,
            -_stats(p)[1],
            -_stats(p)[0],
            p["id"],
        ),
    )

    out: dict[str, list[float]] = {}
    if len(ranked) == 2:
        p0, p1 = ranked
        w0_need = max(_stats(p0)[1], 16)
        w1_need = max(_stats(p1)[1], 12)
        frac = min(max(w0_need / (w0_need + w1_need), 0.45), 0.62)
        mid = round((x1 + (W - gap) * frac) * 2.0) / 2.0
        out[p0["id"]] = [round(x1, 1), round(y1, 1), mid, round(y2, 1)]
        out[p1["id"]] = [round(mid + gap, 1), round(y1, 1), round(x2, 1), round(y2, 1)]
        return out

    # ≥6 个区（常见于 A3/A2 大纸张多模块整页）：采用 2~3 行均衡网格，
    # 顶行放大核心 + 高接口，中下排按权重分列均分，避免右列堆成细长柱子。
    if len(ranked) >= 6:
        top_row = ranked[:2]
        rem = ranked[2:]
        n_lower_rows = 1 if len(rem) <= 4 else (2 if len(rem) <= 8 else 3)
        lower_rows: list[list[dict[str, Any]]] = []
        per_row = (len(rem) + n_lower_rows - 1) // n_lower_rows
        for i in range(0, len(rem), per_row):
            lower_rows.append(rem[i:i + per_row])
        all_rows = [top_row] + lower_rows
        row_weights = [
            max(max(_stats(p)[2] for p in row), 180.0 if ridx == 0 else 140.0)
            for ridx, row in enumerate(all_rows)
        ]
        if len(all_rows) >= 2:
            row_weights[0] = max(row_weights[0], sum(row_weights[1:]) * 0.72)
        avail_h = H - gap * (len(all_rows) - 1)
        total_rw = sum(row_weights) or 1.0
        cur_top = y2
        for ridx, (row, rwt) in enumerate(zip(all_rows, row_weights)):
            if ridx == len(all_rows) - 1:
                ry1 = y1
            else:
                rh = max(150.0, round((avail_h * rwt / total_rw) * 2.0) / 2.0)
                rem_min_h = 150.0 * (len(all_rows) - 1 - ridx) + gap * (len(all_rows) - 1 - ridx)
                ry1 = max(y1 + rem_min_h, cur_top - rh)
            avail_w = W - gap * (len(row) - 1)
            c_weights = [max(_stats(p)[1] + 8, _stats(p)[0] * 3) for p in row]
            total_cw = sum(c_weights) or 1
            cur_x = x1
            min_cw = min(220.0, avail_w / max(len(row), 1))
            for cidx, (cp, cwt) in enumerate(zip(row, c_weights)):
                if cidx == len(row) - 1:
                    cx2 = x2
                else:
                    rem_min_w = min_cw * (len(row) - 1 - cidx) + gap * (len(row) - 1 - cidx)
                    cw = max(min_cw, round((avail_w * cwt / total_cw) * 2.0) / 2.0)
                    cx2 = min(x2 - rem_min_w, cur_x + cw)
                out[cp["id"]] = [round(cur_x, 1), round(ry1, 1), round(cx2, 1), round(cur_top, 1)]
                cur_x = cx2 + gap
            cur_top = ry1 - gap
        return out

    # 3~5 个区：判断是否需要上大下小网格（例如 P2 中有高排针接口区 + 主核心区都需较大高度，
    # 下排横向排开电源转换、晶振时钟、复位按键等中小型辅助区）
    main_p = ranked[0]
    rest = ranked[1:]
    tall_rest = [
        p for p in rest
        if _stats(p)[2] >= 180.0 or _stats(p)[1] >= 28
        or (p.get("kind") == "interface" and _stats(p)[1] >= 16)
    ]
    if len(ranked) >= 4 and (tall_rest or len(ranked) >= 5):
        top_right = tall_rest[0] if tall_rest else rest[0]
        bottoms = [p for p in rest if p["id"] != top_right["id"]]
        top_frac = 0.67
        split_y = round((y1 + (H - gap) * (1.0 - top_frac)) * 2.0) / 2.0
        mid_top_x = round((x1 + (W - gap) * 0.56) * 2.0) / 2.0
        out[main_p["id"]] = [round(x1, 1), round(split_y + gap, 1), mid_top_x, round(y2, 1)]
        out[top_right["id"]] = [round(mid_top_x + gap, 1), round(split_y + gap, 1), round(x2, 1), round(y2, 1)]
        # 下排按权重横向切分（支持 2~4 个中小型辅助功能区整齐并排）
        avail_w = W - gap * (len(bottoms) - 1)
        b_weights = [max(_stats(p)[1] + 6, _stats(p)[0] * 3) for p in bottoms]
        total_bw = sum(b_weights) or 1
        cur_x = x1
        min_bw = min(220.0, avail_w / max(len(bottoms), 1))
        for idx, (bp, bw) in enumerate(zip(bottoms, b_weights)):
            if idx == len(bottoms) - 1:
                bx2 = x2
            else:
                rem_min = min_bw * (len(bottoms) - 1 - idx) + gap * (len(bottoms) - 1 - idx)
                w_i = max(min_bw, round((avail_w * bw / total_bw) * 2.0) / 2.0)
                bx2 = min(x2 - rem_min, cur_x + w_i)
            out[bp["id"]] = [round(cur_x, 1), round(y1, 1), round(bx2, 1), split_y]
            cur_x = bx2 + gap
        return out

    # 默认左主区 + 右纵叠
    main_frac = 0.56 if len(rest) <= 3 else 0.50
    mid_x = round((x1 + (W - gap) * main_frac) * 2.0) / 2.0
    out[main_p["id"]] = [round(x1, 1), round(y1, 1), mid_x, round(y2, 1)]
    avail_h = H - gap * (len(rest) - 1)
    weights = [max(_stats(p)[1] + 6, int(_stats(p)[2] / 6)) for p in rest]
    total_w = sum(weights) or 1
    cur_top = y2
    for idx, (p, wt) in enumerate(zip(rest, weights)):
        if idx == len(rest) - 1:
            box_y1 = y1
        else:
            h_i = max(130.0, round((avail_h * wt / total_w) * 2.0) / 2.0)
            box_y1 = max(y1 + 130.0 * (len(rest) - 1 - idx), cur_top - h_i)
        out[p["id"]] = [round(mid_x + gap, 1), round(box_y1, 1), round(x2, 1), round(cur_top, 1)]
        cur_top = box_y1 - gap
    return out
