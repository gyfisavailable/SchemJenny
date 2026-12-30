"""SchemJenny — 器件语义层

L0 只看几何与网表，不需要知道"这个引脚是干嘛的"。L1 与 AI 审查都需要，
所以这里把原始字段归一化成三样东西：

    parse_value("100nF")      -> ParsedValue(kind="capacitance", si=1e-7)
    pin_role("OSC_IN")        -> "XTAL_IN"
    part_kind(ref="C3", ...)  -> "capacitor"

设计原则：**宁可判 unknown，也不要猜错**。误判一个引脚角色，会让 L1 规则整片误报。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from .ir import Part, Pin, SchematicIR

# ---------------------------------------------------------------------------
# 值解析
# ---------------------------------------------------------------------------

_SI_PREFIX = {
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "μ": 1e-6,
    "m": 1e-3,
    "": 1.0,
    "k": 1e3,
    "K": 1e3,
    "M": 1e6,
    "G": 1e9,
}

_VALUE_RE = re.compile(
    r"^\s*(?P<num>\d+(?:\.\d+)?)\s*(?P<prefix>[pnuμmkKMG]?)\s*(?P<unit>[FfHhΩRr]|Hz|ohm|Ω|V|A)\s*$"
)

# 电阻常省略单位：10K / 4.7k / 1M / 1R2 / 4k7
_RES_BARE_RE = re.compile(r"^\s*(?P<num>\d+(?:\.\d+)?)\s*(?P<prefix>[kKmMRr])\s*$")
_RES_INFIX_RE = re.compile(r"^\s*(?P<whole>\d+)(?P<prefix>[pnuμmkKMG])(?P<frac>\d+)\s*(?:[ΩRr])?\s*$")


@dataclass(frozen=True)
class ParsedValue:
    raw: str
    kind: str        # capacitance | resistance | inductance | frequency | voltage | current | unknown
    si: float | None  # 归一化后的 SI 值（法拉 / 欧姆 / 亨利 / 赫兹 / 伏 / 安）

    @property
    def ok(self) -> bool:
        return self.si is not None


_UNIT_KIND = {
    "f": "capacitance",
    "h": "inductance",
    "ω": "resistance",
    "r": "resistance",
    "ohm": "resistance",
    "hz": "frequency",
    "v": "voltage",
    "a": "current",
}


def parse_value(raw: str) -> ParsedValue:
    """解析元件标称值。

    覆盖常见写法：22uF / 100nF / 20pF / 10K / 4.7k / 1M / 0R / 8MHz / 3.3V。
    解析不了就返回 unknown——**绝不猜**。
    """
    text = (raw or "").strip()
    if not text:
        return ParsedValue(text, "unknown", None)

    m = _VALUE_RE.match(text)
    if not m:
        # 电阻省略单位：10K / 4.7k / 1M / 1R
        mb = _RES_BARE_RE.match(text)
        if mb:
            prefix = mb.group("prefix")
            return ParsedValue(text, "resistance", float(mb.group("num")) * _SI_PREFIX.get(prefix, 1.0))
        # 电阻中缀写法：4k7 / 1R2
        mi = _RES_INFIX_RE.match(text)
        if mi:
            whole, prefix, frac = mi.groups()
            num = float(f"{whole}.{frac}")
            return ParsedValue(text, "resistance", num * _SI_PREFIX.get(prefix, 1.0))
        return ParsedValue(text, "unknown", None)

    num = float(m.group("num"))
    prefix = m.group("prefix")
    unit = m.group("unit")
    kind = _UNIT_KIND.get(unit.lower(), "unknown")
    if kind == "unknown":
        return ParsedValue(text, "unknown", None)
    return ParsedValue(text, kind, num * _SI_PREFIX.get(prefix, 1.0))


# ---------------------------------------------------------------------------
# 引脚角色
# ---------------------------------------------------------------------------

# 顺序有意义：先匹配到的胜出。键是**归一化后**的引脚名。
_PIN_ROLE_MAP: list[tuple[str, tuple[str, ...]]] = [
    ("NC", ("NC", "N.C.", "N/C")),
    ("XTAL_IN", ("OSC_IN", "XTAL_IN", "XIN", "OSC1", "XI")),
    ("XTAL_OUT", ("OSC_OUT", "XTAL_OUT", "XOUT", "OSC2", "XO")),
    ("RESET", ("NRST", "RST", "RESET", "MCLR", "NMI")),
    ("BOOT", ("BOOT0", "BOOT1", "BOOT")),
    ("SWDIO", ("SWDIO", "JTMS", "DIO")),
    ("SWCLK", ("SWCLK", "JTCK", "CLK_SW")),
    ("I2C_SCL", ("SCL", "I2C_SCL", "IIC_SCL")),
    ("I2C_SDA", ("SDA", "I2C_SDA", "IIC_SDA")),
    ("SPI_SCK", ("SCK", "SPI_SCK", "SCLK")),
    ("SPI_MOSI", ("MOSI", "SDI", "SPI_MOSI")),
    ("SPI_MISO", ("MISO", "SDO", "SPI_MISO")),
    ("SPI_CS", ("CS", "NSS", "SS", "SPI_CS")),
    ("UART_TX", ("TXD", "TX", "UART_TX", "TXD1", "USART_TX")),
    ("UART_RX", ("RXD", "RX", "UART_RX", "RXD1", "USART_RX")),
    ("USB_DM", ("USB_DM", "D-", "DM")),
    ("USB_DP", ("USB_DP", "D+", "DP")),
    ("ANALOG", ("AIN", "ADC", "VREF", "REFOUT", "REFIN", "AINP", "AINN")),
    ("POWER", ("VDD", "VCC", "VBAT", "VIN", "VOUT", "VDDA", "AVDD", "VDDIO", "V+", "VREF+")),
    ("GROUND", ("GND", "VSS", "VSSA", "AGND", "DGND", "V-", "0V", "GNDA")),
]


def _normalize_pin_name(name: str) -> str:
    """去掉 # / 空格 / 括号，转大写。

    EDA 里常见写法：`#DRDY#DOUT`、`P0.1`、`PA9/USART1_TX`。
    对带 `/` 的复合名只取第一段做判定，避免误归类。
    """
    text = (name or "").strip().upper()
    text = text.split("/")[0].strip()
    text = text.replace("#", "").replace(" ", "").replace("(", "").replace(")", "")
    return text


def pin_role(name: str) -> str:
    """把引脚名归一化成角色。判不出来返回 ``OTHER``。

    复合名（`PA9/USART1_TX`）先用**整名**试一遍，再退回第一段——
    否则会把 `USART1_TX` 这样的有效信息丢掉。
    """
    norm = _normalize_pin_name(name)
    if not norm:
        return "OTHER"

    # NC 用整名匹配（NC / NC1 / NC_2）
    if re.fullmatch(r"(NC|N\.?C\.?|N/C)[-_]?\d*", norm):
        return "NC"

    for role, aliases in _PIN_ROLE_MAP:
        if norm in aliases:
            return role

    # 复合名：任一段命中即采用
    raw = (name or "").strip().upper().replace("#", "").replace(" ", "")
    if "/" in raw:
        for seg in raw.split("/"):
            for role, aliases in _PIN_ROLE_MAP:
                if seg in aliases:
                    return role

    # 前缀式匹配（VDD_1 / GNDA）
    for role, aliases in _PIN_ROLE_MAP:
        for alias in aliases:
            if alias and norm.startswith(alias) and role in ("POWER", "GROUND"):
                return role
    return "OTHER"


# ---------------------------------------------------------------------------
# 器件类型
# ---------------------------------------------------------------------------

_REF_PREFIX = {
    "C": "capacitor",
    "R": "resistor",
    "L": "inductor",
    "FB": "ferrite_bead",
    "D": "diode",
    "LED": "led",
    "Q": "transistor",
    "U": "ic",
    "IC": "ic",
    "Y": "crystal",
    "X": "crystal",
    "J": "connector",
    "P": "connector",
    "CN": "connector",
    "H": "header",
    "SW": "switch",
    "S": "switch",
    "TP": "testpoint",
    "F": "fuse",
    "K": "relay",
    "M": "module",
    "BT": "battery",
}

_LED_HINTS = ("LED", "KT-", "WS2812", "灯")


def _ref_prefix(ref: str) -> str:
    m = re.match(r"^([A-Za-z]+)", (ref or "").strip())
    return (m.group(1) or "").upper() if m else ""


def part_kind(part: Part) -> str:
    """推断器件类型。

    优先级：位号前缀 -> 引脚角色 + 值形态兜底。
    位号前缀是硬件行业约定，比任何启发式都可靠；但**未赋值位号**（`U?`）要靠兜底。
    """
    prefix = _ref_prefix(part.ref)
    if prefix:
        # 长前缀优先（FB / LED / SW / TP / CN / BT）
        for n in (4, 3, 2, 1):
            if prefix[:n] in _REF_PREFIX:
                kind = _REF_PREFIX[prefix[:n]]
                if kind == "diode" and any(h in (part.value or "").upper() for h in _LED_HINTS):
                    return "led"
                return kind

    # 兜底：看引脚角色与值
    roles = {pin_role(p.name) for p in part.pins}
    if "POWER" in roles and "GROUND" in roles:
        return "ic"
    parsed = parse_value(part.value)
    if parsed.kind == "capacitance":
        return "capacitor"
    if parsed.kind == "resistance":
        return "resistor"
    if parsed.kind == "inductance":
        return "inductor"
    if parsed.kind == "frequency":
        return "crystal"
    return "unknown"


_CHIP_REF = re.compile(r"^(?:U|IC)\d")


def is_chip(part: Part) -> bool:
    """是否「主芯片」：位号 U/IC+数字（排针/连接器/二极管/海量阻容都不算）。

    不用 ``part_kind(part) == "ic"``：USB1（Type-C）这类位号会被引脚启发式
    判成 ic；2 脚排针即便位号叫 ``U8``/``U10``（如 ``HX PZ2.54-1x2P``）也不算主芯片。
    多单元芯片（同 ref 出现多次，如 ZYNQ 的 U7 单元）要按位号去重。
    """
    ref = (part.ref or "").upper().strip()
    if not _CHIP_REF.match(ref):
        return False
    val = f"{part.value or ''} {part.part_id or ''}".upper()
    if len(part.pins) <= 2 and any(k in val for k in ("PZ2.54", "HEADER", "PINHEADER", "1X2", "2X1", "HDR")):
        return False
    return True


# ---------------------------------------------------------------------------
# 网络性质
# ---------------------------------------------------------------------------

_GROUND_HINTS = ("GND", "AGND", "DGND", "PGND", "EARTH", "VSS")
_POWER_PREFIX = ("VCC", "VDD", "VBUS", "VBAT", "VIN", "VOUT", "VREF", "AVDD", "DVDD", "IOVDD")
_RAIL_RE = re.compile(r"^\d+V\d*$")     # 3V3 / 5V / 12V / 1V8


def net_kind(name: str) -> str:
    """按网名判断网络性质：power / ground / signal。

    ⚠️ **不能只看"含不含 +"**：`AIN+` / `VIN+` / `D+` 都是信号名，
    早先的 `"+" in name` 会把模拟输入 `AIN+` 误判成电源网络，
    进而误报"电源网络没有源"。

    判据收紧为：以 `+` **开头**、以电源前缀开头、或整体形如 `3V3`。
    这只是**命名启发**，不能代替引脚角色——判断电源脚要用 `pin_role`。
    """
    up = (name or "").upper().strip()
    if not up:
        return "signal"
    if any(h in up for h in _GROUND_HINTS):
        return "ground"
    if up.startswith("+"):
        return "power"
    if up.startswith(_POWER_PREFIX):
        return "power"
    if _RAIL_RE.match(up):
        return "power"
    return "signal"


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------

@dataclass
class PartSemantics:
    ref: str
    kind: str
    value: ParsedValue
    roles: dict[str, str]      # 引脚号 -> 角色

    def pins_with_role(self, part: Part, role: str) -> list[Pin]:
        return [p for p in part.pins if self.roles.get(p.number) == role]


def analyze(ir: SchematicIR) -> dict[str, PartSemantics]:
    """为每个真器件产出语义信息，键是位号（位号重复时用 primitive_id 兜底）。"""
    out: dict[str, PartSemantics] = {}
    for part in ir.parts:
        if not part.is_real:
            continue
        key = part.ref or part.primitive_id
        out[key] = PartSemantics(
            ref=part.ref,
            kind=part_kind(part),
            value=parse_value(part.value),
            roles={p.number: pin_role(p.name) for p in part.pins},
        )
    return out
