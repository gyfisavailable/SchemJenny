"""SchemJenny — AI 结论的锚点校验

AI 会编。所以它说的每一句话都必须**落回一个真实存在的对象**上。

校验规则（逐条硬性）：

1. 每条结论必须带 ``anchors``，且至少包含一个 ``ref`` 或 ``net``
2. 引用的每个 ``ref`` 必须是设计里真实存在的位号
3. 引用的每个 ``net`` 必须是设计里真实存在的网名
4. 结论的 ``rule`` 必须落在允许的规则家族里（防止模型自创规则名）
5. 与脚本已有发现重复的，标记 ``duplicate`` 而不是当成新发现

校验不通过的结论**不进入报告**，但会保留在 ``rejected`` 里供审计——
"AI 说了什么、为什么被丢掉"本身就是可复核的证据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .conn import Netlist
from .ir import SchematicIR

ALLOWED_RULES = {
    "AI.TOPOLOGY",   # 拓扑/结构合理性
    "AI.PARAM",      # 参数取值是否合适
    "AI.INTENT",     # 命名/注释与实际连接是否一致
    "AI.ANOMALY",    # 整体异常（孤岛、异常网络）
}
ALLOWED_SEVERITY = {"error", "warning", "info"}


@dataclass
class Verdict:
    finding: dict[str, Any]
    status: str                       # accepted | rejected | duplicate
    problems: list[str] = field(default_factory=list)
    resolved: dict[str, Any] = field(default_factory=dict)


@dataclass
class AnchorIndex:
    refs: dict[str, Any]              # 位号 -> Part
    nets: dict[str, list[str]]        # 网名 -> 引脚
    primitives: dict[str, Any]        # primitiveId -> Part/Wire

    @classmethod
    def from_design(cls, ir: SchematicIR, netlist: Netlist) -> "AnchorIndex":
        refs = {p.ref: p for p in ir.parts if p.is_real and p.ref}
        prims: dict[str, Any] = {}
        for p in ir.parts:
            if p.primitive_id:
                prims[p.primitive_id] = p
        for w in ir.wires:
            prims[w.id] = w
        return cls(refs=refs, nets=dict(netlist.nets), primitives=prims)


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if v is not None]
    return []


def verify_findings(
    findings: Any,
    index: AnchorIndex,
    script_findings: list[dict[str, Any]] | None = None,
) -> tuple[list[Verdict], list[Verdict], dict[str, Any]]:
    """校验 AI 结论。

    返回 ``(accepted, rejected, summary)``。``duplicate`` 的结论放在 rejected 里，
    但在 summary 中单独计数。
    """
    script_findings = script_findings or []
    script_keys = {
        (str(f.get("rule", "")), str(f.get("message", ""))[:40]) for f in script_findings
    }

    if isinstance(findings, dict):
        findings = findings.get("findings")
    if not isinstance(findings, list):
        return [], [], {"total": 0, "accepted": 0, "rejected": 0, "duplicate": 0,
                        "note": "AI 输出不是 findings 数组"}

    accepted: list[Verdict] = []
    rejected: list[Verdict] = []
    dup = 0

    for raw in findings:
        problems: list[str] = []
        if not isinstance(raw, dict):
            rejected.append(Verdict(finding={"raw": str(raw)[:200]}, status="rejected",
                                    problems=["结论不是对象"]))
            continue

        rule = str(raw.get("rule") or "").strip()
        severity = str(raw.get("severity") or "warning").strip().lower()
        anchors = raw.get("anchors") if isinstance(raw.get("anchors"), dict) else {}
        refs = _as_str_list(anchors.get("refs"))
        nets = _as_str_list(anchors.get("nets"))

        if rule not in ALLOWED_RULES:
            problems.append(f"规则名不在允许集合：{rule!r}")
        if severity not in ALLOWED_SEVERITY:
            problems.append(f"严重度非法：{severity!r}")

        bad_refs = [r for r in refs if r not in index.refs]
        bad_nets = [n for n in nets if n not in index.nets]
        if bad_refs:
            problems.append(f"引用了不存在的位号：{bad_refs}")
        if bad_nets:
            problems.append(f"引用了不存在的网名：{bad_nets}")
        if not refs and not nets:
            problems.append("没有任何锚点（ref/net 均为空）")

        # 与脚本结论重复
        msg = str(raw.get("title") or raw.get("reason") or "")
        if any(msg and msg[:40] == key[1] for key in script_keys if key[1]):
            dup += 1
            rejected.append(Verdict(finding=raw, status="duplicate",
                                    problems=["与脚本结论重复"]))
            continue

        if problems:
            rejected.append(Verdict(finding=raw, status="rejected", problems=problems))
            continue

        resolved = {
            "parts": {r: {"partId": index.refs[r].primitive_id,
                          "xy": [index.refs[r].x, index.refs[r].y],
                          "page": index.refs[r].page,
                          "value": index.refs[r].value} for r in refs},
            "nets": {n: index.nets[n][:24] for n in nets},
        }
        accepted.append(Verdict(finding=raw, status="accepted", resolved=resolved))

    summary = {
        "total": len(findings),
        "accepted": len(accepted),
        "rejected": len(rejected) - dup,
        "duplicate": dup,
    }
    return accepted, rejected, summary
