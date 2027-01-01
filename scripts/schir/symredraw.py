"""SchemJenny — 芯片原理图符号按功能重排（引脚归组 / 纵向拉伸）引擎。

保持芯片主体方框的水平宽度不变（仅按需纵向拉伸），将分散在符号两侧的同功能引脚
（如开关电源芯片的 VIN / SW / BST / FB / MODE / EN / SS / PGOOD / GND / EP）
按电气流向与功能分组重排到合理一侧并留出组间距：

* **封装与网表映射 100% 不变**：只改 `SYMBOL` 子文档中主体 `RECT`、`PART.BBOX`、
  `PIN` 的坐标/角度及其子 `Pin Name` / `Pin Number` / `Pin Type` 位置；
  所有 `Pin Number`、`Pin Name`、`Device`、`Footprint`、`Unique ID` 原封不动。
* **防跨页污染**：若同一 `Symbol UUID` 已被工程其它图页引用，则自动克隆一份新的
  `Symbol UUID` 仅绑定到目标图页的目标器件，绝不破坏其它图页已连好的导线。
* **严格写后校验与回滚**：落盘后重新解析工程 IR，校验引脚集合 1:1 无增删、
  新局部坐标精确命中且位于 10 单位栅格上；任一检查不通过立即字节级回滚。
"""

from __future__ import annotations

import copy
import hashlib
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from typing import Any

from . import logdoc
from .ir import build_ir
from .project import Project
from .writer import _dochead_line, load_page_context, record_line

PIN_PITCH = 10.0
GROUP_GAP = 10.0
BODY_MARGIN_Y = 10.0
DEFAULT_PIN_LEN = 10.0

# 立创 EDA 专业版标准符号引脚文字偏移（实测来自原生库与手绘符号）
_LEFT_NAME_DX = 3.7
_LEFT_NUM_DX = -0.5
_RIGHT_NAME_DX = -3.7
_RIGHT_NUM_DX = 0.5
_NAME_DY = -5.91498
_NUM_DY = -0.91498


@dataclass
class PinRedrawItem:
    pin_id: str
    number: str
    name: str
    length: float
    side: str               # "left" | "right"
    group: str
    old_x: float
    old_y: float
    old_rotation: float
    new_x: float = 0.0
    new_y: float = 0.0
    new_rotation: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "pin_id": self.pin_id,
            "number": self.number,
            "name": self.name,
            "side": self.side,
            "group": self.group,
            "old": [self.old_x, self.old_y, self.old_rotation],
            "new": [self.new_x, self.new_y, self.new_rotation],
        }


@dataclass
class SymbolRedrawPlan:
    ok: bool = False
    page: str = ""
    ref: str = ""
    part_id: str = ""
    component_id: str = ""
    symbol_uuid: str = ""
    new_symbol_uuid: str = ""
    clone_symbol: bool = False
    profile: str = "auto"
    old_rect: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    new_rect: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    pins: list[PinRedrawItem] = field(default_factory=list)
    left_rows: list[PinRedrawItem | None] = field(default_factory=list)
    right_rows: list[PinRedrawItem | None] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # 内部执行元数据
    _rect_id: str = ""
    _part_rec_id: str = ""
    _comp_x: float = 0.0
    _comp_y: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "page": self.page,
            "ref": self.ref,
            "part_id": self.part_id,
            "symbol_uuid": self.symbol_uuid,
            "new_symbol_uuid": self.new_symbol_uuid,
            "clone_symbol": self.clone_symbol,
            "profile": self.profile,
            "old_rect": list(self.old_rect),
            "new_rect": list(self.new_rect),
            "pin_count": len(self.pins),
            "pins": [p.to_dict() for p in self.pins],
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


@dataclass
class SymbolRedrawResult:
    ok: bool = False
    applied: bool = False
    rolled_back: bool = False
    error: str = ""
    backup: str | None = None
    plan: SymbolRedrawPlan | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "applied": self.applied,
            "rolled_back": self.rolled_back,
            "error": self.error,
            "backup": self.backup,
            "plan": self.plan.to_dict() if self.plan else None,
        }


def _nat_key(text: str) -> tuple[Any, ...]:
    parts = re.split(r"(\d+)", str(text or ""))
    return tuple(int(p) if p.isdigit() else p.upper() for p in parts)


def _norm_name(name: str) -> str:
    s = str(name or "").strip().upper()
    # 去掉前缀反相符/下划线及内部反相井号（如 ON#/OFF -> ON/OFF）以便关键词匹配
    s = re.sub(r"^[~!/\\]+", "", s)
    return s.replace("#", "")


def _token_matches(name: str, exact: tuple[str, ...], prefixes: tuple[str, ...] = ()) -> bool:
    n = _norm_name(name)
    if not n:
        return False
    if n in exact:
        return True
    for pre in prefixes:
        if n.startswith(pre):
            rest = n[len(pre):]
            if not rest or rest[0] in ("_", "-", "/", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9"):
                return True
    return False


def detect_symbol_profile(pins: list[tuple[str, str]]) -> str:
    """根据引脚名自动识别芯片功能分组策略（``smps`` / ``ldo`` / ``generic``）。"""
    names = [_norm_name(nm) for _num, nm in pins]
    has_sw = any(
        _token_matches(nm, ("SW", "PH", "LX", "PHASE", "VSW", "SWC", "SWE", "OUTPUT", "L1", "L2"),
                       ("SW", "PH", "LX", "VSW"))
        for nm in names
    )
    has_bst = any(
        _token_matches(nm, ("BST", "BOOT", "BS", "CBST", "VBST", "BOOTSTRAP"), ("BST", "BOOT"))
        for nm in names
    )
    has_fb = any(
        _token_matches(nm, ("FB", "FEEDBACK", "VSENSE", "VOS", "VFB", "ADJ"), ("FB", "FEEDBACK", "VSENSE", "VFB"))
        for nm in names
    )
    has_vin = any(
        _token_matches(nm, ("VIN", "PVIN", "AVIN", "VSUP", "IN", "V_IN"), ("VIN", "PVIN", "AVIN"))
        for nm in names
    )
    if (has_sw and (has_vin or has_fb or has_bst)) or (has_bst and has_fb):
        return "smps"

    # LDO / 线性稳压器：3~12 脚，同时具备 VIN/IN 与 VOUT/OUT，无差分/总线数字脚，
    # 且绝大多数引脚属于线性稳压器典型引脚集合。
    if 3 <= len(pins) <= 12 and has_vin:
        has_vout = any(
            _token_matches(nm, ("VOUT", "PVOUT", "AVOUT", "OUT", "V_OUT"), ("VOUT", "PVOUT", "AVOUT"))
            for nm in names
        )
        has_non_ldo = any(
            ("+" in nm or "-" in nm)
            or _token_matches(
                nm,
                ("SDA", "SCL", "TX", "RX", "TXD", "RXD", "MOSI", "MISO", "SCLK", "CS", "NSS",
                 "CLK", "XTAL", "OSC", "D+", "D-", "DP", "DM", "CANH", "CANL", "IN+", "IN-"),
                ("GPIO", "PA", "PB", "PC", "PD", "IO", "AIN", "ADC", "DAC", "PWM", "CH"),
            )
            for nm in names
        )
        if has_vout and not has_non_ldo:
            ldo_hits = sum(1 for nm in names if _is_ldo_known_pin(nm))
            non_empty = sum(1 for nm in names if nm)
            if non_empty >= 3 and ldo_hits >= max(3, int(non_empty * 0.8 + 0.999)):
                return "ldo"

    return "generic"


def _is_ldo_known_pin(norm_name: str) -> bool:
    """判断归一化后的引脚名是否属于典型 LDO / 线性稳压器引脚集合。"""
    n = norm_name
    if not n:
        return False
    if n in ("ADJ(GND)", "GND(ADJ)", "GND/ADJ", "ADJ/GND", "NR/FB", "FB/NR", "NR/SS", "SS/NR", "ON/OFF"):
        return True
    parts = [t for t in re.split(r"[\s/()]+", n) if t]
    if not parts:
        return False
    known_exact = {
        "VIN", "PVIN", "AVIN", "VSUP", "IN", "V_IN", "VDD", "VCC",
        "VOUT", "PVOUT", "AVOUT", "OUT", "V_OUT",
        "GND", "AGND", "PGND", "DGND", "SGND", "VSS", "COM",
        "EN", "ENA", "CE", "SHDN", "RUN", "ONOFF", "UVLO", "UV", "BIAS", "ILIM",
        "FB", "FEEDBACK", "VFB", "VSENSE", "VOS", "SENSE", "SNS", "OUTS", "ADJ",
        "NR", "BYP", "CBYP", "BP", "SS", "TRK", "SET",
        "PGOOD", "PG", "PGFB", "POK", "PWRGD", "FAULT", "STAT", "FLG", "NPG",
        "EP", "EPAD", "PAD", "DAP", "THERMAL", "EXP", "TAB", "POWERPAD", "PPAD", "EXPOSED",
        "NC", "DNC", "N.C.",
    }
    known_prefixes = (
        "VIN", "PVIN", "AVIN", "VOUT", "PVOUT", "AVOUT",
        "GND", "AGND", "PGND", "EN", "SHDN", "FB", "VFB", "VSENSE",
        "PG", "PGOOD", "POK", "EP", "NC", "DNC",
    )
    return all(_token_matches(tok, tuple(known_exact), known_prefixes) for tok in parts)


def classify_pin_ldo(name: str, number: str) -> tuple[str, int, int, str, bool]:
    """LDO / 线性稳压器芯片引脚功能分类。

    返回 ``(side, group_rank, sub_rank, group_label, gap_before)``：
    - 左侧（上→下）：VIN/IN → (空) → EN/CE/SHDN/BIAS → (空) → EP/NC
    - 右侧（上→下）：VOUT/OUT → (空) → FB/ADJ/NR/BYP/SET → (空) → PG/FAULT → (空) → GND
    """
    n = _norm_name(name)

    # 复合脚特判：AMS1117 等 SOT-223 的 ADJ(GND)/GND/ADJ 放右侧底部，固定版当 GND、可调版接右侧分压均顺手
    if n in ("ADJ(GND)", "GND(ADJ)", "GND/ADJ", "ADJ/GND"):
        return ("right", 40, 1, "gnd", True)
    if n in ("NR/FB", "FB/NR", "NR/SS", "SS/NR"):
        return ("right", 20, 0, "fb", True)

    # 左侧：输入电源 VIN/IN
    if _token_matches(n, ("VIN", "PVIN", "AVIN", "VSUP", "SUP", "IN", "V_IN", "VDD", "VCC"),
                      ("VIN", "PVIN", "AVIN", "VSUP")):
        return ("left", 10, 0, "vin", False)

    # 左侧：使能与偏置控制 EN/CE/SHDN/BIAS/ILIM
    if _token_matches(n, ("EN", "ENA", "RUN", "CE", "SHDN", "ON/OFF", "ONOFF", "UVLO", "EN/UV"),
                      ("EN", "ENA", "SHDN", "UVLO")):
        return ("left", 20, 0, "ctrl", True)
    if _token_matches(n, ("BIAS", "VBIAS", "ILIM", "OCSET"), ("BIAS", "ILIM")):
        return ("left", 20, 1, "ctrl", True)

    # 左侧底部：EP 散热焊盘 & NC
    if _token_matches(n, ("EP", "EPAD", "PAD", "DAP", "THERMAL", "EXP", "TAB", "POWERPAD", "PPAD", "EXPOSED"),
                      ("EP", "EPAD", "THERMAL", "POWERPAD")):
        return ("left", 30, 0, "ep_nc", True)
    if _token_matches(n, ("NC", "DNC", "N/C", "N.C."), ("NC", "DNC")):
        return ("left", 30, 1, "ep_nc", True)

    # 右侧顶部：输出电源 VOUT/OUT
    if _token_matches(n, ("VOUT", "PVOUT", "AVOUT", "OUT", "V_OUT"),
                      ("VOUT", "PVOUT", "AVOUT")):
        return ("right", 10, 0, "vout", False)

    # 右侧中上部：反馈 / 调节 / 降噪旁路（FB/ADJ/SENSE/OUTS/NR/BYP/SET/SS）
    if _token_matches(n, ("FB", "FEEDBACK", "VFB", "VSENSE", "VOS", "SENSE", "SNS", "OUTS", "ADJ",
                          "SET", "NR", "BYP", "CBYP", "BP", "SS", "SS/TR", "TRK"),
                      ("FB", "FEEDBACK", "VFB", "VSENSE", "VOS", "NR", "BYP", "SS")):
        return ("right", 20, 0, "fb", True)

    # 右侧中下部：电源良好 / 状态输出 PGOOD/PG/FAULT
    if _token_matches(n, ("PGOOD", "PG", "POK", "PWRGD", "FAULT", "STAT", "FLG", "NPG"),
                      ("PGOOD", "PG", "POK", "PWRGD", "FAULT")):
        return ("right", 30, 0, "status", True)

    # 右侧底部：地脚 GND/AGND/PGND
    if _token_matches(n, ("AGND", "SGND", "GND_A"), ("AGND", "SGND")):
        return ("right", 40, 0, "gnd", True)
    if _token_matches(n, ("GND", "PGND", "DGND", "VSS", "AVSS", "DVSS", "COM"),
                      ("GND", "PGND", "DGND", "VSS")):
        return ("right", 40, 1, "gnd", True)

    return ("right", 35, 0, "other", True)


def classify_pin_smps(name: str, number: str) -> tuple[str, int, int, str, bool]:
    """开关电源（Buck/Boost/DCDC）芯片引脚功能分类。

    返回 ``(side, group_rank, sub_rank, group_label, gap_before)``：
    - 左侧（上→下）：VCC/VREG → VIN → (空) → MODE/EN/SS/COMP → (空) → EP/NC
    - 右侧（上→下）：BST → (空) → SW → FB → (空) → PGOOD → (空) → AGND/GND/PGND
    """
    n = _norm_name(name)

    # 四开关 Buck-Boost 双电感桥脚（L1 放左上、L2 放右上，顶部架设电感 L 零交叉）
    if _token_matches(n, ("L1", "SW1", "LX1", "PH1")):
        return ("left", 5, 0, "sw1", False)
    if _token_matches(n, ("L2", "SW2", "LX2", "PH2")):
        return ("right", 5, 0, "sw2", False)

    # 右侧：自举 BST/BOOT/BS
    if _token_matches(n, ("BST", "BOOT", "BS", "CBST", "VBST", "BOOTSTRAP"), ("BST", "BOOT")):
        return ("right", 10, 0, "bst", False)

    # 右侧：开关节点 SW/PH/LX
    if _token_matches(n, ("SW", "PH", "LX", "PHASE", "VSW", "SWC", "SWE", "OUTPUT"),
                      ("SW", "PH", "LX", "VSW")):
        return ("right", 20, 0, "sw", True)

    # 右侧：同步 Boost 功率输出脚 VOUT（位于 SW 与 FB 之间，留空隙清晰分隔）
    if _token_matches(n, ("VOUT", "PVOUT", "AVOUT"), ("VOUT", "PVOUT")):
        return ("right", 21, 0, "vout", True)

    # 右侧：反馈 FB/VSENSE/FEEDBACK（紧跟在 SW / VOUT 下方，与手绘工业惯例一致）
    if _token_matches(n, ("FB", "FEEDBACK", "VFB", "VSENSE", "VOS", "SENSE", "ADJ"),
                      ("FB", "FEEDBACK", "VFB", "VSENSE", "VOS")):
        return ("right", 22, 0, "fb", False)

    # 右侧：电源良好 / 状态输出 PGOOD/PG
    if _token_matches(n, ("PGOOD", "PG", "POK", "PWRGD", "FAULT", "STAT", "FLG", "nPG", "NPG"),
                      ("PGOOD", "PG", "POK", "PWRGD", "FAULT")):
        return ("right", 30, 0, "status", True)

    # 左侧：内部 LDO / 辅助供电 VCC/VREG（位于 VIN 顶部，与 VIN 紧邻）
    if _token_matches(n, ("VCC", "VREG", "VREG5", "INTVCC", "DRVCC", "AVCC", "PVCC", "LDO", "BIAS", "BP"),
                      ("VCC", "VREG", "INTVCC", "DRVCC")):
        return ("left", 10, 0, "vcc", False)

    # 左侧：主输入电源 VIN/PVIN/AVIN/VINA
    if _token_matches(n, ("VIN", "PVIN", "AVIN", "VINA", "VSUP", "SUP", "IN", "V_IN", "VDD"),
                      ("VIN", "PVIN", "AVIN", "VSUP")):
        sub = 1 if n == "VINA" else 0
        return ("left", 11, sub, "vin", False)

    # 左侧：控制/配置输入（MODE/FREQ/PS/SYNC -> EN/RUN -> SS/TRK -> COMP/ILIM）
    if _token_matches(n, ("MODE", "FREQ", "FSW", "RT", "SYNC", "CLK", "OSC", "RT/CLK", "AAM", "FSEL",
                          "PS/SYNC", "PS", "PFM", "PWM"),
                      ("MODE", "FREQ", "FSW", "RT", "SYNC")):
        return ("left", 20, 0, "ctrl", True)
    if _token_matches(n, ("EN", "ENA", "RUN", "CE", "SHDN", "ON/OFF", "ONOFF", "UVLO"),
                      ("EN", "ENA", "SHDN", "UVLO")):
        return ("left", 20, 1, "ctrl", True)
    if _token_matches(n, ("SS", "SS/TR", "TRK", "TRACK", "SOFT", "CSS"),
                      ("SS", "TRK", "TRACK")):
        return ("left", 20, 2, "ctrl", True)
    if _token_matches(n, ("COMP", "ITH", "ILIM", "CS", "ISEN", "OCSET"),
                      ("COMP", "ILIM", "ISEN")):
        return ("left", 20, 3, "ctrl", True)

    # 左侧底部：EP 散热焊盘 / PowerPAD & NC
    if _token_matches(n, ("EP", "EPAD", "PAD", "DAP", "THERMAL", "EXP", "TAB", "POWERPAD", "PPAD", "EXPOSED"),
                      ("EP", "EPAD", "THERMAL", "POWERPAD")):
        return ("left", 30, 0, "ep_nc", True)
    if _token_matches(n, ("NC", "DNC", "N/C", "N.C."), ("NC", "DNC")):
        return ("left", 30, 1, "ep_nc", True)

    # 右侧底部：地脚（AGND/SGND 在前，GND/PGND/VSS 在后）
    if _token_matches(n, ("AGND", "SGND", "GND_A"), ("AGND", "SGND")):
        return ("right", 40, 0, "gnd", True)
    if _token_matches(n, ("GND", "PGND", "DGND", "VSS", "AVSS", "DVSS", "COM"),
                      ("GND", "PGND", "DGND", "VSS")):
        return ("right", 40, 1, "gnd", True)

    # 兜底：其它未识别引脚放右侧状态区下方，确保零遗漏
    return ("right", 35, 0, "other", True)


def classify_pin_generic(name: str, number: str) -> tuple[str, int, int, str, bool]:
    """通用 IC（LDO/ADC/MCU/接口等）引脚功能分类。"""
    n = _norm_name(name)
    if _token_matches(n, ("VIN", "VDD", "VCC", "AVDD", "DVDD", "PVDD", "VCCA", "VCCB", "VREF", "VREFP", "VREFN"),
                      ("VIN", "VDD", "VCC", "AVDD", "DVDD", "VREF")):
        return ("left", 10, 0, "power", False)
    if _token_matches(n, ("EN", "NRST", "RST", "RESET", "SHDN", "BOOT", "BOOT0", "BOOT1", "MODE", "CLK", "XTAL", "OSC"),
                      ("EN", "NRST", "RST", "RESET", "BOOT", "MODE", "CLK", "XTAL", "OSC")):
        return ("left", 20, 0, "ctrl", True)
    if _token_matches(n, ("IN", "RX", "RXD", "SDI", "MOSI", "DIN", "SCL", "SDA", "SCLK", "CS", "NSS", "SYNC"),
                      ("IN", "AIN", "RX", "SDI", "DIN", "CS", "SCLK")):
        return ("left", 30, 0, "in", True)
    if _token_matches(n, ("OUT", "VOUT", "TX", "TXD", "SDO", "MISO", "DOUT"),
                      ("OUT", "VOUT", "TX", "SDO", "DOUT", "AOUT")):
        return ("right", 10, 0, "out", False)
    if _token_matches(n, ("PGOOD", "PG", "INT", "IRQ", "DRDY", "STAT", "FAULT"),
                      ("PGOOD", "PG", "INT", "IRQ", "DRDY")):
        return ("right", 20, 0, "status", True)
    if _token_matches(n, ("AGND", "DGND", "SGND", "PGND", "GND", "VSS", "AVSS", "DVSS"),
                      ("AGND", "DGND", "PGND", "GND", "VSS")):
        sub = 0 if n.startswith(("AGND", "SGND")) else 1
        return ("right", 40, sub, "gnd", True)
    if _token_matches(n, ("EP", "EPAD", "PAD", "DAP", "NC", "DNC"), ("EP", "NC", "DNC")):
        sub = 0 if n.startswith(("EP", "PAD", "DAP")) else 1
        return ("left", 40, sub, "ep_nc", True)
    return ("right", 30, 0, "io", True)


def _find_symbol_block(ctx, part) -> tuple[logdoc.DocBlock | None, str]:
    """按器件 Symbol UUID（回退 part_id）定位本页内的 SYMBOL 子文档块。"""
    sym_uuid = str((part.properties or {}).get("Symbol") or "").strip()
    if sym_uuid:
        blk = next((b for b in ctx.blocks if b.doc_type == "SYMBOL" and b.uuid == sym_uuid), None)
        if blk is not None:
            return blk, sym_uuid
    for blk in ctx.blocks:
        if blk.doc_type != "SYMBOL":
            continue
        st = blk.state()
        if any(typ == "PART" and ident == part.part_id for (typ, ident) in st):
            return blk, blk.uuid
    return None, sym_uuid


def _find_body_rect(state: dict[tuple[str | None, str | None], Any], part_id: str) -> tuple[str, tuple[float, float, float, float]] | None:
    """找符号主体最大矩形 RECT（作为水平宽度基准）。"""
    best: tuple[float, str, tuple[float, float, float, float]] | None = None
    for (typ, ident), val in state.items():
        if typ != "RECT" or not isinstance(val, dict) or not ident:
            continue
        pid = str(val.get("partId") or "")
        if part_id and pid and pid != part_id:
            continue
        x1 = float(val.get("dotX1") or 0.0)
        y1 = float(val.get("dotY1") or 0.0)
        x2 = float(val.get("dotX2") or 0.0)
        y2 = float(val.get("dotY2") or 0.0)
        rx1, rx2 = min(x1, x2), max(x1, x2)
        ry1, ry2 = min(y1, y2), max(y1, y2)
        area = (rx2 - rx1) * (ry2 - ry1)
        if area <= 0:
            continue
        if best is None or area > best[0]:
            best = (area, ident, (rx1, ry1, rx2, ry2))
    if best is None:
        return None
    return best[1], best[2]


def _build_side_rows(
    entries: list[tuple[int, int, str, bool, PinRedrawItem]],
) -> list[PinRedrawItem | None]:
    """按 group_rank 组装一侧从上到下的行序列（None 表示 10 单位组间空隙）。"""
    if not entries:
        return []
    entries.sort(key=lambda e: (e[0], e[1], _nat_key(e[4].number), e[4].name))
    rows: list[PinRedrawItem | None] = []
    prev_group_rank: int | None = None
    prev_glabel = ""
    for group_rank, _sub, glabel, gap_before, item in entries:
        if prev_group_rank is not None and group_rank != prev_group_rank and (
            gap_before or prev_glabel in ("sw1", "sw2")
        ):
            rows.append(None)
        rows.append(item)
        prev_group_rank = group_rank
        prev_glabel = glabel
    return rows


def _apply_custom_layout(
    raw_items: list[PinRedrawItem],
    custom_layout: dict[str, Any],
) -> tuple[list[PinRedrawItem | None], list[PinRedrawItem | None], list[str]]:
    """按用户显式给的 left/right 分组列表排布引脚。"""
    errors: list[str] = []
    by_num = {p.number: p for p in raw_items}
    by_name: dict[str, list[PinRedrawItem]] = {}
    for p in sorted(raw_items, key=lambda x: _nat_key(x.number)):
        by_name.setdefault(_norm_name(p.name), []).append(p)
    used: set[str] = set()

    def build(side: str) -> list[PinRedrawItem | None]:
        groups = custom_layout.get(side) or []
        rows: list[PinRedrawItem | None] = []
        for gi, grp in enumerate(groups):
            if not isinstance(grp, list):
                errors.append(f"custom_layout.{side}[{gi}] 必须是引脚列表")
                continue
            added_any = False
            for tok in grp:
                s = str(tok).strip()
                picked: PinRedrawItem | None = None
                if s in by_num and by_num[s].pin_id not in used:
                    picked = by_num[s]
                else:
                    cands = [p for p in by_name.get(_norm_name(s), []) if p.pin_id not in used]
                    if cands:
                        picked = cands[0]
                if picked is None:
                    errors.append(f"custom_layout.{side} 找不到或重复引用引脚：{s!r}")
                    continue
                if gi > 0 and not added_any and rows and rows[-1] is not None:
                    rows.append(None)
                picked.side = side
                picked.group = f"{side}_{gi}"
                used.add(picked.pin_id)
                rows.append(picked)
                added_any = True
        return rows

    left_rows = build("left")
    right_rows = build("right")
    missing = [f"{p.number}({p.name})" for p in raw_items if p.pin_id not in used]
    if missing:
        errors.append(f"custom_layout 遗漏引脚：{'、'.join(missing)}")
    return left_rows, right_rows, errors


def plan_symbol_redraw(
    project: Project,
    page: str,
    ref: str,
    *,
    profile: str = "auto",
    custom_layout: dict[str, Any] | None = None,
    force_clone: bool = False,
) -> SymbolRedrawPlan:
    """规划芯片符号引脚重排（只读 dry-run，不修改磁盘文件）。"""
    plan = SymbolRedrawPlan(page=page, ref=ref, profile=profile)
    ir = build_ir(project)
    candidates = [p for p in ir.real_parts if p.page == page and p.ref == ref]
    if not candidates:
        plan.errors.append(f"图页 {page} 上找不到器件：{ref}")
        return plan
    if len(candidates) > 1:
        plan.errors.append(
            f"图页 {page} 上 {ref} 有 {len(candidates)} 个子单元（多单元符号暂不支持整符号重排）"
        )
        return plan
    part = candidates[0]
    plan.part_id = part.part_id
    plan.component_id = part.primitive_id
    plan._comp_x = part.x
    plan._comp_y = part.y

    ctx = load_page_context(project, page)
    if ctx is None:
        plan.errors.append(f"无法读取图页上下文：{page}")
        return plan

    sym_block, sym_uuid = _find_symbol_block(ctx, part)
    if sym_block is None:
        plan.errors.append(f"找不到 {ref} 对应的内嵌 SYMBOL 文档（Symbol={sym_uuid!r}, part_id={part.part_id!r}）")
        return plan
    plan.symbol_uuid = sym_block.uuid

    state = sym_block.state()
    part_ids = {
        str(val.get("partId") or "")
        for (typ, _ident), val in state.items()
        if typ == "PIN" and isinstance(val, dict) and val.get("partId")
    }
    if len(part_ids) > 1:
        plan.errors.append(f"{ref} 是多单元符号（含 {len(part_ids)} 个 PART），暂不支持单块引脚重排")
        return plan

    rect_hit = _find_body_rect(state, part.part_id)
    if rect_hit is None:
        plan.errors.append(f"{ref} 的符号缺少主体 RECT 矩形，无法保持宽度纵向拉伸重排")
        return plan
    rect_id, old_rect = rect_hit
    plan._rect_id = rect_id
    plan.old_rect = old_rect

    # 找对应 PART 记录 id
    part_rec_id = next(
        (ident for (typ, ident), val in state.items()
         if typ == "PART" and ident == part.part_id),
        "",
    )
    if not part_rec_id:
        part_rec_id = next(
            (ident for (typ, ident), _val in state.items() if typ == "PART" and ident),
            "",
        )
    plan._part_rec_id = part_rec_id

    # 收集全部 PIN 及其 Pin Name / Pin Number
    attrs_by_parent: dict[str, dict[str, str]] = {}
    for (typ, _ident), val in state.items():
        if typ != "ATTR" or not isinstance(val, dict):
            continue
        pid = str(val.get("parentId") or "")
        if pid:
            attrs_by_parent.setdefault(pid, {})[str(val.get("key") or "")] = str(val.get("value") or "")

    raw_items: list[PinRedrawItem] = []
    for (typ, ident), val in state.items():
        if typ != "PIN" or not isinstance(val, dict) or not ident:
            continue
        if part.part_id and val.get("partId") and str(val.get("partId")) != part.part_id:
            continue
        amap = attrs_by_parent.get(ident, {})
        raw_items.append(PinRedrawItem(
            pin_id=ident,
            number=amap.get("Pin Number", ""),
            name=amap.get("Pin Name", ""),
            length=float(val.get("length") or DEFAULT_PIN_LEN),
            side="left",
            group="",
            old_x=float(val.get("x") or 0.0),
            old_y=float(val.get("y") or 0.0),
            old_rotation=float(val.get("rotation") or 0.0),
        ))

    if len(raw_items) < 3:
        plan.errors.append(f"{ref} 引脚数仅 {len(raw_items)} 个，无需重排")
        return plan

    # 检查跨页共享：若其它图页也在用同一 Symbol UUID，必须克隆新 Symbol 避免污染其它页
    other_users = [
        p for p in ir.real_parts
        if p.page != page and str((p.properties or {}).get("Symbol") or "") == sym_block.uuid
    ]
    same_page_others = [
        p for p in ir.real_parts
        if p.page == page and p.primitive_id != part.primitive_id
        and str((p.properties or {}).get("Symbol") or "") == sym_block.uuid
    ]
    if force_clone or other_users or same_page_others:
        plan.clone_symbol = True
        seed = f"symredraw:{page}:{part.primitive_id}:{sym_block.uuid}"
        plan.new_symbol_uuid = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]
        if other_users:
            pages = sorted({p.page for p in other_users})
            plan.warnings.append(
                f"原符号 {sym_block.uuid} 已被其它图页引用（{'、'.join(pages)}），"
                f"将克隆独立符号 {plan.new_symbol_uuid} 仅用于 {page}/{ref}"
            )
        elif same_page_others:
            refs = sorted({p.ref for p in same_page_others})
            plan.warnings.append(
                f"原符号 {sym_block.uuid} 已被同页其它器件引用（{'、'.join(refs)}），"
                f"将克隆独立符号 {plan.new_symbol_uuid} 仅用于 {ref}"
            )
    else:
        plan.clone_symbol = False
        plan.new_symbol_uuid = sym_block.uuid

    # 分组排序
    eff_profile = profile.lower().strip() if profile else "auto"
    if custom_layout is not None:
        eff_profile = "custom"
        left_rows, right_rows, c_errs = _apply_custom_layout(raw_items, custom_layout)
        if c_errs:
            plan.errors.extend(c_errs)
            return plan
    else:
        if eff_profile == "auto":
            eff_profile = detect_symbol_profile([(p.number, p.name) for p in raw_items])
        if eff_profile in ("smps", "buck", "dcdc"):
            classifier = classify_pin_smps
        elif eff_profile == "ldo":
            classifier = classify_pin_ldo
        else:
            classifier = classify_pin_generic
        left_entries: list[tuple[int, int, str, bool, PinRedrawItem]] = []
        right_entries: list[tuple[int, int, str, bool, PinRedrawItem]] = []
        for item in raw_items:
            side, grank, srank, glabel, gap_before = classifier(item.name, item.number)
            item.side = side
            item.group = glabel
            if side == "left":
                left_entries.append((grank, srank, glabel, gap_before, item))
            else:
                right_entries.append((grank, srank, glabel, gap_before, item))
        left_rows = _build_side_rows(left_entries)
        right_rows = _build_side_rows(right_entries)

    plan.profile = eff_profile
    plan.left_rows = left_rows
    plan.right_rows = right_rows

    # 保持原水平宽度（x1, x2 不动）；但对原本上下出脚导致的超窄竖条框（如 40 宽 SOT-23-5 / SOT-223 LDO），
    # 改为左右出脚时自动保底扩宽到足够容纳两侧 Pin Name 文字的最小 10 栅格宽度，避免文字居中相撞。
    x1, _old_y1, x2, _old_y2 = old_rect
    if left_rows and right_rows:
        max_l_ch = max((len(str(p.name or "")) for p in left_rows if p is not None), default=2)
        max_r_ch = max((len(str(p.name or "")) for p in right_rows if p is not None), default=2)
        min_w = max(60.0, float(((int((max_l_ch + max_r_ch) * 5.5 + 16.0) + 9) // 10) * 10))
        cur_w = x2 - x1
        if eff_profile == "ldo" and cur_w < min_w:
            cx_rect = round(((x1 + x2) / 2.0) / 10.0) * 10.0
            half_w = min_w / 2.0
            # 确保半宽落在 10 栅格上（奇数 10 倍宽时右偏 5 -> 取偶数 10 倍保证两侧都在 10 栅格）
            if int(min_w) % 20 != 0:
                min_w += 10.0
                half_w = min_w / 2.0
            x1 = cx_rect - half_w
            x2 = cx_rect + half_w
    n_rows = max(len(left_rows), len(right_rows), 1)
    # 顶部第一行 y：对齐到 10 单位整栅格，尽量贴近居中（如 13 行 -> +50 .. -70）
    top_y = float(round((n_rows - 1) / 2.0) - (1 if n_rows % 2 == 1 and n_rows >= 11 else 0)) * PIN_PITCH
    # 保证最高引脚与最低引脚相对于 0 基本对称
    bot_y = top_y - (n_rows - 1) * PIN_PITCH
    new_y2 = top_y + BODY_MARGIN_Y
    new_y1 = bot_y - BODY_MARGIN_Y
    plan.new_rect = (x1, new_y1, x2, new_y2)

    # 统一水平引脚长度：若原符号存在底边短 EP 引脚（如 MP1584 侧边长 20、底边 EP 长 10），
    # 搬到左侧后应与主侧边引脚对齐，避免缩进半格。
    from collections import Counter
    len_counts = Counter(p.length for p in raw_items if p.length > 0)
    unified_len = len_counts.most_common(1)[0][0] if len_counts else DEFAULT_PIN_LEN

    placed: list[PinRedrawItem] = []
    for row_idx, item in enumerate(left_rows):
        if item is None:
            continue
        py = top_y - row_idx * PIN_PITCH
        item.length = unified_len
        item.new_x = x1 - item.length
        item.new_y = py
        item.new_rotation = 0.0
        placed.append(item)
    for row_idx, item in enumerate(right_rows):
        if item is None:
            continue
        py = top_y - row_idx * PIN_PITCH
        item.length = unified_len
        item.new_x = x2 + item.length
        item.new_y = py
        item.new_rotation = 180.0
        placed.append(item)

    if len(placed) != len(raw_items):
        plan.errors.append(f"内部一致性错误：输入 {len(raw_items)} 脚，排布 {len(placed)} 脚")
        return plan

    plan.pins = placed
    plan.ok = True
    return plan


def _pin_attr_updates(
    x1: float,
    x2: float,
    item: PinRedrawItem,
    attr_payload: dict[str, Any],
) -> dict[str, Any]:
    """根据引脚所在侧与新坐标更新 Pin Name / Pin Number / Pin Type 的 ATTR 载荷。"""
    key = str(attr_payload.get("key") or "")
    out = dict(attr_payload)
    if key == "Pin Name":
        if item.side == "left":
            out["x"] = round(x1 + _LEFT_NAME_DX, 5)
            out["align"] = "LEFT_BOTTOM"
        else:
            out["x"] = round(x2 + _RIGHT_NAME_DX, 5)
            out["align"] = "RIGHT_BOTTOM"
        out["y"] = round(item.new_y + _NAME_DY, 5)
        out["rotation"] = 0
    elif key == "Pin Number":
        if item.side == "left":
            out["x"] = round(x1 + _LEFT_NUM_DX, 5)
            out["align"] = "RIGHT_BOTTOM"
        else:
            out["x"] = round(x2 + _RIGHT_NUM_DX, 5)
            out["align"] = "LEFT_BOTTOM"
        out["y"] = round(item.new_y + _NUM_DY, 5)
        out["rotation"] = 0
    elif key == "Pin Type":
        out["x"] = item.new_x
        out["y"] = item.new_y
        out["rotation"] = 0
    return out


def apply_symbol_redraw(
    project: Project,
    plan: SymbolRedrawPlan,
    *,
    make_backup: bool = True,
) -> SymbolRedrawResult:
    """将 SymbolRedrawPlan 安全落盘到 `.esch2`，并做写后 IR 严格核验（失败即回滚）。"""
    res = SymbolRedrawResult(plan=plan)
    if not plan.ok:
        res.error = "重排计划存在错误：" + "；".join(plan.errors)
        return res

    ctx = load_page_context(project, plan.page)
    if ctx is None:
        res.error = f"找不到目标图页：{plan.page}"
        return res
    sym_block = next(
        (b for b in ctx.blocks if b.doc_type == "SYMBOL" and b.uuid == plan.symbol_uuid),
        None,
    )
    if sym_block is None:
        res.error = f"找不到 SYMBOL 块：{plan.symbol_uuid}"
        return res

    page_path = ctx.page.path
    with open(page_path, "rb") as fh:
        original_bytes = fh.read()

    if make_backup and os.environ.get("SCHIR_KEEP_BACKUP") == "1":
        backup = page_path + (
            f".schemjenny-{time.strftime('%Y%m%d-%H%M%S')}"
            f"-{time.time_ns() % 1_000_000:06d}.bak"
        )
        shutil.copy2(page_path, backup)
        res.backup = backup

    x1, y1, x2, y2 = plan.new_rect
    pin_by_id = {p.pin_id: p for p in plan.pins}
    sym_state = sym_block.state()

    try:
        text = original_bytes.decode("utf-8")
        lines = text.split("\n")
        ticket = ctx.max_ticket + 100

        def next_ticket() -> int:
            nonlocal ticket
            ticket += 1
            return ticket

        # 构造 SYMBOL 块中需要更新的 RECT / PART / PIN / ATTR 记录
        updated_sym_payloads: dict[tuple[str, str], dict[str, Any]] = {}
        rect_payload = sym_state.get(("RECT", plan._rect_id))
        if isinstance(rect_payload, dict):
            rp = dict(rect_payload)
            rp["dotX1"] = x1
            rp["dotX2"] = x2
            rp["dotY1"] = y1
            rp["dotY2"] = y2
            updated_sym_payloads[("RECT", plan._rect_id)] = rp

        if plan._part_rec_id:
            part_payload = sym_state.get(("PART", plan._part_rec_id))
            if isinstance(part_payload, dict):
                pp = dict(part_payload)
                pp["BBOX"] = [x1, y1, x2, y2]
                updated_sym_payloads[("PART", plan._part_rec_id)] = pp

        for pid, item in pin_by_id.items():
            pin_payload = sym_state.get(("PIN", pid))
            if not isinstance(pin_payload, dict):
                raise RuntimeError(f"SYMBOL 块中缺少 PIN {pid}")
            np = dict(pin_payload)
            np["x"] = item.new_x
            np["y"] = item.new_y
            np["length"] = item.length
            np["rotation"] = item.new_rotation
            updated_sym_payloads[("PIN", pid)] = np

        for (typ, ident), val in sym_state.items():
            if typ != "ATTR" or not isinstance(val, dict) or not ident:
                continue
            parent = str(val.get("parentId") or "")
            if parent in pin_by_id:
                updated_sym_payloads[("ATTR", ident)] = _pin_attr_updates(
                    x1, x2, pin_by_id[parent], val,
                )

        # 同时收集 SCH_PAGE 里需要更新的 COMPONENT 属性（克隆时改 Symbol UUID + 调整 Designator/Name 避免压框）
        sch_updates: list[str] = []
        comp_attrs = ctx.attrs.get(plan.component_id, {})
        if plan.clone_symbol:
            sym_attr = comp_attrs.get("Symbol")
            if sym_attr is not None:
                aid, apayload = sym_attr
                new_ap = dict(apayload)
                new_ap["value"] = plan.new_symbol_uuid
                sch_updates.append(record_line("ATTR", next_ticket(), aid, new_ap))
            else:
                aid = hashlib.sha1(
                    f"symredraw_attr:{plan.page}:{plan.component_id}:{plan.new_symbol_uuid}".encode("utf-8")
                ).hexdigest()[:16]
                sch_updates.append(record_line("ATTR", next_ticket(), aid, {
                    "x": None, "y": None, "rotation": 0, "color": None,
                    "value": plan.new_symbol_uuid, "keyVisible": False, "valueVisible": False,
                    "key": "Symbol", "parentId": plan.component_id, "zIndex": 40,
                    "locked": False, "yAxisDirection": "up",
                }))
        # 若 Designator / Name 文字落进拉伸后的新矩形框内，顺手挪到框外
        for key_name, want_y in (
            ("Designator", plan._comp_y + y2 + 5.0),
            ("Name", plan._comp_y + y1 - 15.0),
        ):
            hit = comp_attrs.get(key_name)
            if hit is None:
                continue
            aid, apayload = hit
            if apayload.get("x") is None or apayload.get("y") is None:
                continue
            ay = float(apayload["y"])
            if (plan._comp_y + y1 - 2.0) <= ay <= (plan._comp_y + y2 + 2.0):
                new_ap = dict(apayload)
                new_ap["y"] = round(want_y, 3)
                sch_updates.append(record_line("ATTR", next_ticket(), aid, new_ap))

        if not plan.clone_symbol:
            # 原地追加覆盖记录到 SYMBOL 块末尾（保留日志追加语义）
            sym_append = [
                record_line(typ, next_ticket(), ident, payload)
                for (typ, ident), payload in updated_sym_payloads.items()
            ]
            # 先插靠后的 SCH_PAGE 更新，再插靠前的 SYMBOL 更新，避免行号偏移
            if sch_updates:
                sch_insert = ctx.block.records[-1].line_no if ctx.block.records else ctx.block.start_line
                if sch_insert > 0 and lines[sch_insert - 1].strip() and not lines[sch_insert - 1].endswith("|"):
                    lines[sch_insert - 1] += "|"
                lines[sch_insert:sch_insert] = sch_updates

            sym_insert = sym_block.records[-1].line_no if sym_block.records else sym_block.start_line
            if sym_insert > 0 and lines[sym_insert - 1].strip() and not lines[sym_insert - 1].endswith("|"):
                lines[sym_insert - 1] += "|"
            lines[sym_insert:sym_insert] = sym_append
        else:
            # 克隆新 SYMBOL 块插在 SCH_PAGE 之前，并更新目标器件的 Symbol ATTR
            new_head = copy.deepcopy(sym_block.head)
            new_head["uuid"] = plan.new_symbol_uuid
            cloned_lines = [_dochead_line(next_ticket(), new_head)]
            emitted_keys: set[tuple[str, str]] = set()
            for rec in sym_block.records:
                if rec.deleted:
                    continue
                payload = rec.payload()
                if not isinstance(payload, dict):
                    continue
                k = (rec.type or "", rec.id or "")
                if k in updated_sym_payloads:
                    if k in emitted_keys:
                        continue
                    cloned_lines.append(record_line(k[0], next_ticket(), k[1], updated_sym_payloads[k]))
                    emitted_keys.add(k)
                else:
                    cloned_lines.append(record_line(k[0], next_ticket(), k[1], payload))
            for k, payload in updated_sym_payloads.items():
                if k not in emitted_keys:
                    cloned_lines.append(record_line(k[0], next_ticket(), k[1], payload))

            # 先插靠后的 SCH_PAGE 更新
            if sch_updates:
                sch_insert = ctx.block.records[-1].line_no if ctx.block.records else ctx.block.start_line
                if sch_insert > 0 and lines[sch_insert - 1].strip() and not lines[sch_insert - 1].endswith("|"):
                    lines[sch_insert - 1] += "|"
                lines[sch_insert:sch_insert] = sch_updates

            # 再把克隆的 SYMBOL 块插在 SCH_PAGE 之前
            insert_before_sch = ctx.block.start_line - 1
            lines[insert_before_sch:insert_before_sch] = cloned_lines

        new_text = "\n".join(lines)
        if not new_text.endswith("\n"):
            new_text += "\n"
        tmp = page_path + ".schemjenny.tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            fh.write(new_text)
        os.replace(tmp, page_path)

        # ---- 写后严格校验 ----
        after_proj = Project.open(str(project.path))
        after_ir = build_ir(after_proj)
        after_part = next(
            (p for p in after_ir.real_parts
             if p.page == plan.page and p.primitive_id == plan.component_id),
            None,
        )
        if after_part is None:
            raise RuntimeError(f"写后找不到目标器件：{plan.page}/{plan.ref}")

        want_pairs = {(p.number, p.name) for p in plan.pins}
        got_pairs = {(str(p.number), str(p.name)) for p in after_part.pins}
        if want_pairs != got_pairs or len(after_part.pins) != len(plan.pins):
            raise RuntimeError(
                f"引脚集合变化：期望 {len(plan.pins)} 脚，实际 {len(after_part.pins)} 脚"
            )

        want_by_num = {p.number: p for p in plan.pins}
        for pin in after_part.pins:
            exp = want_by_num.get(str(pin.number))
            if exp is None:
                raise RuntimeError(f"出现未知引脚号：{pin.number}")
            if abs(pin.local_x - exp.new_x) > 0.05 or abs(pin.local_y - exp.new_y) > 0.05:
                raise RuntimeError(
                    f"引脚 {pin.number}({pin.name}) 局部坐标不符："
                    f"实际 ({pin.local_x:g},{pin.local_y:g})，期望 ({exp.new_x:g},{exp.new_y:g})"
                )

        res.ok = True
        res.applied = True
        return res
    except Exception as exc:  # noqa: BLE001
        try:
            with open(page_path, "wb") as fh:
                fh.write(original_bytes)
            res.rolled_back = True
        except OSError:
            pass
        res.error = str(exc)
        return res


def format_redraw_preview(plan: SymbolRedrawPlan) -> str:
    """生成直观的文本预览（左右引脚对照 + 主体尺寸变化）。"""
    ox1, oy1, ox2, oy2 = plan.old_rect
    nx1, ny1, nx2, ny2 = plan.new_rect
    pin_len = plan.pins[0].length if plan.pins else DEFAULT_PIN_LEN
    lines = [
        f"器件：{plan.page} / {plan.ref}（{plan.part_id}）  profile={plan.profile}",
        f"符号：{plan.symbol_uuid}"
        + (f" -> 克隆新符号 {plan.new_symbol_uuid}" if plan.clone_symbol else "（原地更新）"),
        f"主体方框：[{ox1:g}, {oy1:g}, {ox2:g}, {oy2:g}] ({ox2 - ox1:g}×{oy2 - oy1:g})"
        f"  ->  [{nx1:g}, {ny1:g}, {nx2:g}, {ny2:g}] ({nx2 - nx1:g}×{ny2 - ny1:g})",
        f"引脚总数：{len(plan.pins)}（全部保留，封装映射不变）",
        "",
        f"  {'左侧引脚 (x=' + str(int(nx1 - pin_len)) + ')':<28s} | {'右侧引脚 (x=' + str(int(nx2 + pin_len)) + ')':<28s}",
        "  " + "-" * 28 + "-+-" + "-" * 28,
    ]
    n_rows = max(len(plan.left_rows), len(plan.right_rows))
    for i in range(n_rows):
        l_item = plan.left_rows[i] if i < len(plan.left_rows) else None
        r_item = plan.right_rows[i] if i < len(plan.right_rows) else None
        l_txt = f"y={l_item.new_y:+4.0f}  [{l_item.number:>2s}] {l_item.name:<10s} ({l_item.group})" if l_item else ""
        r_txt = f"y={r_item.new_y:+4.0f}  [{r_item.number:>2s}] {r_item.name:<10s} ({r_item.group})" if r_item else ""
        lines.append(f"  {l_txt:<28s} | {r_txt:<28s}")
    if plan.warnings:
        lines.append("")
        lines.append("提示：")
        for w in plan.warnings:
            lines.append(f"  · {w}")
    return "\n".join(lines)
