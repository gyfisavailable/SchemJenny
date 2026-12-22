"""SchemJenny — 器件知识卡

原理图检查的第三层是**器件契约**：不是问"连上了吗"，而是问"符合这颗芯片的要求吗"。
这一层不可能靠启发式解决——`SHDN` 的极性还能从引脚名推，
"REFH 需要多大驱动能力""VCM 能带多大负载"必须看手册。

方案：**每颗常用芯片一张知识卡**。

* 卡片是**数据**，不是代码：可评审、可复现、可增量积累
* 卡片带 `reviewed` 与 `confidence`：**卡片可信度直接决定结论严重度**
  （已复核的卡 → error；未复核的草稿 → warning）
* 遇到没见过的芯片，脚本能列出缺卡清单并生成骨架，由 Agent 读手册填内容，
  人来复核后置 `reviewed: true`

卡片格式（JSON，零依赖）：

    {
      "schema": "schemjenny.device_card/1",
      "part": "SGM5100",
      "aliases": ["SGM5100XTDE8G/TR"],
      "manufacturer": "SGMICRO",
      "category": "adc",
      "reviewed": true,
      "confidence": "high",
      "sources": ["datasheet 9.3 节"],
      "pins": {
        "SHDN": {"function": "shutdown", "active": "high"}
      },
      "requirements": [
        {"kind": "control_level", "pin": "SHDN", "expect": "low",
         "why": "SHDN 高有效关断，拉高会让芯片常处于关断"}
      ]
    }

支持的 requirement.kind：

    control_level   引脚必须处于指定直流电平（low / high）
    pull            引脚需要上拉或下拉电阻（direction: up / down）
    decoupling      引脚所在网络需要容值 >= min 的电容接到 to 指定的网络
    pin_to_pin      两个引脚必须在同一网络（同一芯片内部的两脚）
    no_connect      引脚必须悬空（NC）
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

SCHEMA = "schemjenny.device_card/1"

REQUIREMENT_KINDS = {
    "control_level",   # pin, expect(low|high)
    "pull",            # pin, direction(up|down)
    "decoupling",      # pin, min, to
    "pin_to_pin",      # pin, other
    "no_connect",      # pin
    "level_ratio",     # pin, allowed[0..1], tolerance
}

SEVERITY_BY_REVIEW = {
    (True, "high"): "error",
    (True, "medium"): "warning",
    (True, "low"): "info",
    (False, "high"): "warning",
    (False, "medium"): "warning",
    (False, "low"): "info",
}


@dataclass
class DeviceCard:
    part: str
    aliases: list[str] = field(default_factory=list)
    manufacturer: str = ""
    category: str = ""
    reviewed: bool = False
    confidence: str = "medium"
    sources: list[str] = field(default_factory=list)
    pins: dict[str, dict[str, Any]] = field(default_factory=dict)
    requirements: list[dict[str, Any]] = field(default_factory=list)
    path: str = ""

    @property
    def severity(self) -> str:
        return self.severity_for(None)

    def severity_for(self, req: dict[str, Any] | None) -> str:
        """结论严重度：卡片级置信度可被**单条要求**覆盖。

        这样一张卡里可以混着写"已确认的高置信条款"和"待核实的推测条款"，
        前者给 error，后者只给 warning —— 不必为了一个不确定条款把整张卡降级。
        """
        conf = str((req or {}).get("confidence") or self.confidence).lower()
        return SEVERITY_BY_REVIEW.get((self.reviewed, conf), "warning")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "part": self.part,
            "aliases": self.aliases,
            "manufacturer": self.manufacturer,
            "category": self.category,
            "reviewed": self.reviewed,
            "confidence": self.confidence,
            "sources": self.sources,
            "pins": self.pins,
            "requirements": self.requirements,
        }


# ---------------------------------------------------------------------------
# 型号匹配
# ---------------------------------------------------------------------------

_NON_ALNUM = re.compile(r"[^A-Z0-9]")


def normalize_part(text: str) -> str:
    """归一化料号：大写、去掉非字母数字。

    `SGM5100XTDE8G/TR` -> `SGM5100XTDE8GTR`
    """
    return _NON_ALNUM.sub("", (text or "").upper())


def _looks_like_part_number(text: str) -> bool:
    """粗筛：至少 5 个字符、含数字、不是 `={Value}` 这种模板。"""
    if not text or text.startswith("={"):
        return False
    norm = normalize_part(text)
    return len(norm) >= 5 and any(c.isdigit() for c in norm)


def match_card(card: DeviceCard, part_number: str) -> bool:
    """判断卡片是否匹配某个料号。

    规则：归一化后完全相等，或一方是另一方的前缀（长度 ≥5）。
    例如卡 `SGM5100` 能匹配料号 `SGM5100XTDE8GTR`。
    """
    target = normalize_part(part_number)
    if len(target) < 5:
        return False
    for candidate in [card.part, *card.aliases]:
        norm = normalize_part(candidate)
        if len(norm) < 5:
            continue
        if target == norm:
            return True
        if target.startswith(norm) or norm.startswith(target):
            return True
    return False


# ---------------------------------------------------------------------------
# 读写与校验
# ---------------------------------------------------------------------------

def _coerce_card(data: dict[str, Any], path: str = "") -> DeviceCard:
    return DeviceCard(
        part=str(data.get("part") or ""),
        aliases=[str(a) for a in (data.get("aliases") or [])],
        manufacturer=str(data.get("manufacturer") or ""),
        category=str(data.get("category") or ""),
        reviewed=bool(data.get("reviewed")),
        confidence=str(data.get("confidence") or "medium").lower(),
        sources=[str(s) for s in (data.get("sources") or [])],
        pins=dict(data.get("pins") or {}),
        requirements=list(data.get("requirements") or []),
        path=path,
    )


def load_cards(directory: str) -> list[DeviceCard]:
    """加载知识卡。``directory`` 可以是目录，也可以是单个 JSON 文件。

    目录中的每个 ``*.json`` 可以是单张卡对象，也可以是卡对象数组；文件本身
    也可以直接指向一个合并后的数组文件（Agensi 打包把 61 张卡合并成
    ``cards/all.json``，避免超过平台的单次上传文件数限制）。
    """
    cards: list[DeviceCard] = []
    if os.path.isfile(directory):
        paths = [directory]
    elif os.path.isdir(directory):
        paths = [os.path.join(directory, fn) for fn in sorted(os.listdir(directory))
                 if fn.lower().endswith(".json")]
    else:
        return cards
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict) or not item.get("part"):
                continue
            cards.append(_coerce_card(item, path))
    return cards


def validate_card(card: DeviceCard) -> list[str]:
    """校验卡片本身是否合法。返回问题列表（空表示通过）。"""
    problems: list[str] = []
    if not card.part:
        problems.append("缺少 part")
    if card.confidence not in ("high", "medium", "low"):
        problems.append(f"confidence 非法：{card.confidence!r}")
    for idx, req in enumerate(card.requirements):
        if not isinstance(req, dict):
            problems.append(f"requirements[{idx}] 不是对象")
            continue
        kind = req.get("kind")
        if kind not in REQUIREMENT_KINDS:
            problems.append(f"requirements[{idx}].kind 未知：{kind!r}")
            continue
        if not req.get("pin"):
            problems.append(f"requirements[{idx}] 缺少 pin")
        # TBD 是骨架的合法占位符：结构对、内容待填，卡片会被标为未复核
        if kind == "control_level" and str(req.get("expect", "")).lower() not in ("low", "high", "tbd"):
            problems.append(f"requirements[{idx}].expect 必须是 low/high")
        if kind == "pull" and str(req.get("direction", "")).lower() not in ("up", "down", "tbd"):
            problems.append(f"requirements[{idx}].direction 必须是 up/down")
        if kind == "decoupling" and not req.get("min"):
            problems.append(f"requirements[{idx}] 缺少 min")
        if kind == "pin_to_pin" and not req.get("other"):
            problems.append(f"requirements[{idx}] 缺少 other")
        if kind == "level_ratio" and not isinstance(req.get("allowed"), list):
            problems.append(f"requirements[{idx}].allowed 必须是数组")
    return problems


# ---------------------------------------------------------------------------
# 骨架生成（给 Agent 填内容用）
# ---------------------------------------------------------------------------

_POWER_LIKE = ("VDD", "VCC", "VBAT", "VIN", "VDDA", "AVDD", "VDDIO", "+")
_GROUND_LIKE = ("GND", "VSS", "VSSA", "AGND", "DGND", "EP", "VEE", "-")
_CONTROL_LIKE = ("SHDN", "SD", "PD", "PWDN", "STBY", "SLEEP", "EN", "NRST", "RST", "RESET", "BOOT")


def build_skeleton(
    part_number: str,
    pin_names: Iterable[str],
    manufacturer: str = "",
    datasheet: str = "",
) -> dict[str, Any]:
    """为一张还没有卡的芯片生成骨架。

    骨架只做两件事：把引脚名归类、把显然该检查的项列成待确认条目。
    **不填结论**——结论必须来自手册。
    """
    pins: dict[str, dict[str, Any]] = {}
    requirements: list[dict[str, Any]] = []
    for name in sorted({str(n) for n in pin_names if str(n).strip()}):
        up = name.upper()
        # 先判地：`-VS` / `VEE` / `VSS` 都算地，避免被 `+`/`-` 前缀误分到电源
        if up.startswith(_GROUND_LIKE):
            pins[name] = {"function": "ground"}
        elif up.startswith(_POWER_LIKE):
            pins[name] = {"function": "power"}
            requirements.append(
                {"kind": "decoupling", "pin": name, "min": "TBD", "to": "GND",
                 "why": "TODO：查手册确认去耦容值"}
            )
        elif any(up.startswith(c) for c in _CONTROL_LIKE):
            pins[name] = {"function": "control", "active": "TBD"}
            requirements.append(
                {"kind": "control_level", "pin": name, "expect": "TBD",
                 "why": "TODO：查手册确认该脚的有效电平与正常工作电平"}
            )
        else:
            pins[name] = {"function": "TBD"}

    return {
        "schema": SCHEMA,
        "part": part_number,
        "aliases": [],
        "manufacturer": manufacturer,
        "category": "TBD",
        "reviewed": False,
        "confidence": "low",
        "sources": [datasheet] if datasheet else [],
        "pins": pins,
        "requirements": requirements,
        "_todo": [
            "把 TBD 全部替换成手册里的实际结论",
            "补充 requirements：上拉/下拉、基准、输出带载、时序约束等",
            "填 sources 指向手册的具体章节或页码",
            "复核后把 reviewed 置为 true，confidence 按把握程度设为 high/medium/low",
        ],
    }
