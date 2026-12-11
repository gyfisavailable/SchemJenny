#!/usr/bin/env python3
"""器件知识卡工具（自包含，只用标准库）。

给"读手册填写知识卡"的 agent 用。不需要工程文件，不需要 SchemJenny 的其它模块。

用法：

    # 校验一个目录里的全部卡片（交付前必跑）
    python cardtool.py check
    python cardtool.py check --dir ./cards

    # 从一个料号 + 引脚名生成骨架（引脚名从手册或原理图里抄）
    python cardtool.py skeleton --part AMS1117-3.3 \
        --pins GND,VIN,VOUT --manufacturer "Advanced Monolithic Systems"

    # 从 schcheck.py --list-missing 生成的 cards_draft.json 批量转成单文件卡
    python cardtool.py split cards_draft.json --out ./cards

    # 列出目录里有什么卡
    python cardtool.py list

退出码：0 通过 / 1 有问题 / 2 参数或读取错误
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# 卡片模型（与 SchemJenny 的 scripts/schir/cards.py 保持一致）
# ---------------------------------------------------------------------------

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

    def severity_for(self, req: dict[str, Any] | None) -> str:
        conf = str((req or {}).get("confidence") or self.confidence).lower()
        return SEVERITY_BY_REVIEW.get((self.reviewed, conf), "warning")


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
    """读目录下全部 *.json，**一个文件一张卡**。

    塞成数组的文件会被静默跳过——这是最常见的"卡片没生效"原因。
    """
    cards: list[DeviceCard] = []
    if not os.path.isdir(directory):
        return cards
    for fn in sorted(os.listdir(directory)):
        if not fn.lower().endswith(".json"):
            continue
        path = os.path.join(directory, fn)
        try:
            with open(path, encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, list):
            print(f"⚠ {fn}: 是数组文件，会被整个跳过。请拆成一文件一张卡"
                  f"（可运行 split 子命令）", file=sys.stderr)
            continue
        if not isinstance(data, dict) or not data.get("part"):
            continue
        cards.append(_coerce_card(data, path))
    return cards


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------

def validate_card(card: DeviceCard) -> list[str]:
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


def check_dir(directory: str) -> int:
    cards = load_cards(directory)
    if not cards:
        print(f"目录为空或不存在：{os.path.abspath(directory)}", file=sys.stderr)
        print("提示：卡片必须一文件一张卡（JSON 对象），不能用数组文件。", file=sys.stderr)
        return 2

    problems = 0
    for card in cards:
        name = card.part or "(无 part)"
        issues = list(validate_card(card))

        todos: list[str] = []
        for idx, req in enumerate(card.requirements):
            for key in ("min", "expect", "direction"):
                if str((req or {}).get(key) or "").strip().upper() == "TBD":
                    todos.append(f"requirements[{idx}].{key} 仍是 TBD")
        for pin, info in (card.pins or {}).items():
            if str((info or {}).get("function") or "").strip().upper() == "TBD" \
                    or str((info or {}).get("active") or "").strip().upper() == "TBD":
                todos.append(f"pins[{pin}] 仍有 TBD")

        if card.reviewed and todos:
            issues.append("已标 reviewed=true 但仍有 TBD：" + "；".join(todos[:3])
                          + ("…" if len(todos) > 3 else ""))
        if card.confidence == "high" and not card.sources:
            issues.append("confidence=high 但没有 sources（规范第 1 条：没有来源不写 high）")

        if issues:
            problems += len(issues)
            print(f"✗ {name}  ({os.path.basename(card.path or '')})")
            for msg in issues:
                print(f"    · {msg}")
        else:
            extra = f"，另有 {len(todos)} 处 TBD（未标 reviewed，可接受）" if todos else ""
            print(f"✓ {name}  {card.confidence}"
                  f"{'，已复核' if card.reviewed else '，草稿'}{extra}")

    print()
    if problems:
        print(f"共 {len(cards)} 张卡，发现 {problems} 个问题。")
        return 1
    print(f"共 {len(cards)} 张卡，全部通过。")
    return 0


# ---------------------------------------------------------------------------
# 骨架
# ---------------------------------------------------------------------------

_POWER_LIKE = ("VDD", "VCC", "VBAT", "VIN", "VDDA", "AVDD", "VDDIO", "+")
_GROUND_LIKE = ("GND", "VSS", "VSSA", "AGND", "DGND", "EP", "VEE", "-")
_CONTROL_LIKE = ("SHDN", "SD", "PD", "PWDN", "STBY", "SLEEP", "EN", "NRST", "RST", "RESET", "BOOT")


def build_skeleton(part_number: str, pin_names: Iterable[str],
                   manufacturer: str = "", datasheet: str = "") -> dict[str, Any]:
    """按引脚名归类，生成只含 TBD 的骨架。**不填结论**。"""
    pins: dict[str, dict[str, Any]] = {}
    requirements: list[dict[str, Any]] = []
    for name in sorted({str(n) for n in pin_names if str(n).strip()}):
        up = name.upper()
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


def _safe_filename(part: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", part).lower() or "card"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="器件知识卡工具（自包含）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help="校验目录里的全部卡片")
    p_check.add_argument("--dir", default=".", help="卡片目录（默认当前目录）")

    p_list = sub.add_parser("list", help="列出目录里的卡片摘要")
    p_list.add_argument("--dir", default=".")

    p_sk = sub.add_parser("skeleton", help="按料号+引脚名生成骨架")
    p_sk.add_argument("--part", required=True)
    p_sk.add_argument("--pins", required=True, help="逗号分隔的引脚名")
    p_sk.add_argument("--manufacturer", default="")
    p_sk.add_argument("--datasheet", default="")
    p_sk.add_argument("--out", help="写入文件（默认打印到 stdout）")

    p_split = sub.add_parser("split", help="把数组形式的 cards_draft.json 拆成单文件卡")
    p_split.add_argument("draft", help="cards_draft.json 路径")
    p_split.add_argument("--out", required=True, help="输出目录")

    args = ap.parse_args()

    if args.cmd == "check":
        return check_dir(args.dir)

    if args.cmd == "list":
        cards = load_cards(args.dir)
        if not cards:
            print(f"目录为空或不存在：{os.path.abspath(args.dir)}", file=sys.stderr)
            return 2
        for c in cards:
            print(f"{c.part:24s} {c.manufacturer[:18]:18s} "
                  f"{c.confidence:6s} {'已复核' if c.reviewed else '草稿':4s} "
                  f"{len(c.requirements):2d} 条")
        print(f"\n共 {len(cards)} 张。")
        return 0

    if args.cmd == "skeleton":
        pins = [p.strip() for p in args.pins.split(",") if p.strip()]
        card = build_skeleton(args.part, pins, args.manufacturer, args.datasheet)
        text = json.dumps(card, ensure_ascii=False, indent=2)
        if args.out:
            with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text + "\n")
            print(f"骨架已写入：{os.path.abspath(args.out)}")
            print("下一步：查手册把 TBD 填掉，然后跑 check 自检。")
        else:
            print(text)
        return 0

    if args.cmd == "split":
        if not os.path.isfile(args.draft):
            print(f"文件不存在：{args.draft}", file=sys.stderr)
            return 2
        with open(args.draft, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        items = data if isinstance(data, list) else [data]
        os.makedirs(args.out, exist_ok=True)
        n = 0
        for item in items:
            if not isinstance(item, dict) or not item.get("part"):
                continue
            path = os.path.join(args.out, _safe_filename(str(item["part"])) + ".json")
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(item, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            print(f"写入 {os.path.basename(path)}")
            n += 1
        print(f"\n共拆分 {n} 张卡到 {os.path.abspath(args.out)}")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
