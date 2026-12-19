"""悬空引脚等「设计意图」豁免：AI 判定为设计上悬空 → 把错误降级为警告。

文件格式（``schemwaivers/1``）::

    {
      "schema": "schemwaivers/1",
      "waivers": [
        {"rule": "L0.FLOATING_PIN", "page": "ZYNQ7020_1/DDR3",
         "ref": "U7", "pins": ["P1", "P3"], "reason": "16 位 DDR 只用低 16 位",
         "confidence": "high"},
        {"ref": "CN1", "pins": ["7", "8"], "reason": "连接器空脚", "confidence": "medium"}
      ]
    }

字段：

* ``rule``：默认 ``L0.FLOATING_PIN``（只支持引脚级 issue 的降级）；
* ``page``：可选；给了就只匹配该页（多板工程里同 ref 可能在不同板重复）；
* ``ref`` + ``pins``：要豁免的引脚；``pins`` 省略 = 该 ref 的所有匹配 issue；
* ``reason``：AI 判定理由（写进消息与 evidence）；
* ``confidence``：high / medium / low（仅供阅读，不改变行为）。
"""

from __future__ import annotations

import json
from typing import Any

DEFAULT_RULE = "L0.FLOATING_PIN"


def load_waivers(path: str) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    items = data.get("waivers") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for w in items:
        if not isinstance(w, dict):
            continue
        ref = str(w.get("ref") or "").strip()
        if not ref:
            continue
        pins = w.get("pins")
        if pins is None and w.get("pin") is not None:
            pins = [w.get("pin")]
        pins = [str(p) for p in (pins or [])]
        out.append({
            "rule": str(w.get("rule") or DEFAULT_RULE).strip() or DEFAULT_RULE,
            "page": str(w.get("page") or "").strip(),
            "ref": ref,
            "pins": pins,
            "reason": str(w.get("reason") or ""),
            "confidence": str(w.get("confidence") or ""),
        })
    return out


def match_waiver(issue, waivers: list[dict[str, Any]]) -> dict[str, Any] | None:
    subj = getattr(issue, "subject", None) or {}
    if subj.get("kind") != "pin":
        return None
    for w in waivers:
        if w["rule"] != issue.rule:
            continue
        if w["page"] and w["page"] != issue.page:
            continue
        if w["ref"] != subj.get("ref"):
            continue
        if w["pins"] and str(subj.get("pin")) not in w["pins"]:
            continue
        return w
    return None


#: 可交给 AI 审查的 error 规则（引脚级）。判定为设计意图后写 waiver → 降级为 warning。
REVIEWABLE_RULES = ("L0.FLOATING_PIN",)


def draft_waivers(issues: list) -> dict[str, Any]:
    """把可审查的 error 汇成 waivers 草稿（reason / confidence 留空，由 AI 填）。

    按 (rule, page, ref) 分组，输出 pins + pin_names 便于 AI 判断是否设计意图；
    另附逐 pin 的 candidates 明细（message / partId 等）。
    """
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    detail: list[dict[str, Any]] = []
    for i in issues:
        if getattr(i, "severity", "") != "error" or i.rule not in REVIEWABLE_RULES:
            continue
        subj = getattr(i, "subject", None) or {}
        if subj.get("kind") != "pin":
            continue
        page = i.page
        ref = str(subj.get("ref") or "")
        pin = str(subj.get("pin") or "")
        if not ref or not pin:
            continue
        key = (i.rule, page, ref)
        g = groups.get(key)
        if g is None:
            g = {"rule": i.rule, "page": page, "ref": ref,
                 "pins": [], "pin_names": {}, "reason": "", "confidence": ""}
            groups[key] = g
        if pin not in g["pins"]:
            g["pins"].append(pin)
        name = subj.get("pinName")
        if name:
            g["pin_names"][pin] = str(name)
        detail.append({"rule": i.rule, "page": page, "ref": ref, "pin": pin,
                       "pinName": name, "partId": subj.get("partId"),
                       "message": i.message})
    waivers = list(groups.values())
    return {
        "schema": "schemwaivers/1",
        "note": ("AI 审查草稿：逐条填写 reason（为何设计上可悬空）与 confidence"
                 "（high/medium/low）；确认后用 schcheck --waivers 本文件降级为 warning"),
        "count": len(waivers),
        "waivers": waivers,
        "candidates": detail,
    }


def apply_waivers(issues: list, waivers: list[dict[str, Any]]):
    """命中豁免的 error 降级为 warning；返回 (issues, 被降级的列表)。"""
    applied = []
    for iss in issues:
        if iss.severity != "error":
            continue
        w = match_waiver(iss, waivers)
        if w is None:
            continue
        iss.severity = "warning"
        ev = dict(iss.evidence or {})
        ev["waived"] = True
        ev["waive_reason"] = w["reason"]
        if w["confidence"]:
            ev["waive_confidence"] = w["confidence"]
        iss.evidence = ev
        if w["reason"]:
            iss.message = f"{iss.message}（AI 判定设计悬空：{w['reason']}）"
        applied.append(iss)
    return issues, applied
