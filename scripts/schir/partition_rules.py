"""分区规范校验（一级分区 + 二级分区）。

对应 ``references/partition-guide.md``。两类入口：

* :func:`validate_spec_partitions` —— 设计 spec（design.json）里的二级分组：
  成员覆盖 / 互斥、未知位号、重名、空组、slots 与 members 不一致、中心组数量、
  命名启发式、组数阈值；
* :func:`check_project_partitions` —— 已有工程的图面分区：分区框重叠、未分组
  器件、命名、尺寸档位、一区多主芯片、每页分区数。

严重度约定：

* ``error`` —— 结构性错误，必须改（未知位号、重复归属、组重名、空组……）；
* ``warning`` —— 规范建议，可放行但会在报告里提示（命名、阈值、未分组……）。

spec 里写 ``"partition_policy": "strict"`` 时，规范类 warning 升级为 error。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from .ir import SchematicIR, region_size_for_pins
from .semantics import is_chip

FORMAT = "schemjenny.partition/1"

# ---- 阈值（默认建议，项目可在 spec 里覆盖）--------------------------------
MAX_PARTS_PER_REGION = 60       # 超过建议拆成多个一级区
MAX_REGIONS_PER_PAGE = 6        # 每页建议最多几个一级区
MAX_GROUPS_PER_REGION = 6       # 每个一级区建议最多几个二级组

# 升级为 error 的规范类规则（strict 策略下）
_STRICT_UPGRADE = {
    "L1.PARTITION_UNASSIGNED",
    "L1.PARTITION_NAME_PLACEHOLDER",
    "L1.PARTITION_NAME_DEVICE_TYPE",
    "L1.PARTITION_NO_CENTER",
    "L1.PARTITION_GROUP_COUNT",
    "L1.PARTITION_REGION_COUNT",
    "L1.PARTITION_GROUP_NO_TEMPLATE",
}


@dataclass
class PartitionIssue:
    rule: str
    severity: str               # error | warning
    message: str
    page: str = ""
    subject: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "severity": self.severity,
            "message": self.message,
            "page": self.page,
            "subject": self.subject,
        }


# ---------------------------------------------------------------------------
# 命名启发式
# ---------------------------------------------------------------------------

_PLACEHOLDER_RE = re.compile(
    r"^(?:"
    r"(?:区|区域|分区|组|块|部分|模块|group|block|region|part|section|area)[-_ ]?\d*"
    r"|(?:左|右|上|下|中|前|后)(?:区|侧|边|半|部分|块)?"
    r"|[A-Za-z]\d*"
    r"|(?:未命名|无名|新分区|新建|临时|暂存|备份|复制|测试|默认)(?:区域|分区|组|块)?\d*"
    r"|(?:test|tmp|temp|debug|draft|copy|default)(?:[-_ ]?\d+)?"
    r")$",
    re.IGNORECASE,
)

_DEVICE_WORDS = (
    "电容", "电阻", "电感", "二极管", "三极管", "晶体管", "mos管", "mos",
    "led", "排针", "排母", "连接器", "接插件", "插座", "芯片", "集成电路",
    "ic", "器件", "元件", "阻容",
)
_DEVICE_PREFIX = ("所有", "全部", "其他", "其余", "各类", "各种", "这些", "那些")
_DEVICE_SUFFIX = ("区域", "分区", "部分", "区", "组", "类", "器件", "元件", "块")
_DEVICE_JOIN = ("和", "与", "及", "/", "、", "+", " ", "　")


def name_is_placeholder(label: str) -> bool:
    """占位名 / 位置名 / 纯编号：区1、左区、A、test、未命名……"""
    text = str(label or "").strip()
    if not text:
        return False
    return bool(_PLACEHOLDER_RE.match(text))


def name_is_device_type(label: str) -> bool:
    """纯器件类型名：所有电容、电阻区、LED……（没有功能语义）。"""
    text = str(label or "").strip().lower().replace(" ", "")
    if not text:
        return False
    changed = True
    while changed:
        changed = False
        for p in _DEVICE_PREFIX:
            if text.startswith(p) and len(text) > len(p):
                text = text[len(p):]
                changed = True
        for s in _DEVICE_SUFFIX:
            if text.endswith(s) and len(text) > len(s):
                text = text[: -len(s)]
                changed = True
    for j in _DEVICE_JOIN:
        text = text.replace(j, "")
    if not text:
        return False
    rest = text
    for w in sorted(_DEVICE_WORDS, key=len, reverse=True):
        rest = rest.replace(w, "")
    return rest == ""


# ---------------------------------------------------------------------------
# spec 级：二级分组
# ---------------------------------------------------------------------------


def _refs_from_slots(slots: Any, known: set[str]) -> list[str]:
    """从 slots 的三种写法里抽出位号（只认 known 里存在的位号）。"""
    found: list[str] = []
    if isinstance(slots, list):
        for item in slots:
            if isinstance(item, dict) and item.get("ref"):
                ref = str(item["ref"]).strip()
                if ref in known:
                    found.append(ref)
    elif isinstance(slots, dict):
        for key, val in slots.items():
            k = str(key).strip()
            if isinstance(val, str):
                v = val.strip()
                # ref->slot 写法：key 是位号；slot->ref 写法：val 是位号
                if k in known:
                    found.append(k)
                elif v in known:
                    found.append(v)
            elif isinstance(val, (list, tuple)):
                for r in val:
                    if str(r).strip() in known:
                        found.append(str(r).strip())
    seen: set[str] = set()
    out: list[str] = []
    for r in found:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out


def _refs_of(group: dict[str, Any], known: set[str] | None = None) -> list[str]:
    """组成员：直接 members / slots 加上嵌套 children 的成员（模板容器的子块）.

    ``members`` 里的位号即使是未知的也保留，让后续未知位号校验报出来；
    只有从 ``slots`` 反推时才用 ``known`` 过滤，因为键/值里混着槽位名。
    """
    out: list[str] = []

    def add(ref: Any) -> None:
        text = str(ref).strip()
        if text and text not in out:
            out.append(text)

    for r in (group.get("members") or []):
        add(r)
    slots = group.get("slots") if group.get("slots") is not None else group.get("assign")
    if slots is not None:
        for r in _refs_from_slots(slots, known or set()):
            add(r)
    for child in (group.get("children") or []):
        if isinstance(child, dict):
            for r in _refs_of(child, known):
                add(r)
    return out


def _child_refs_of(group: dict[str, Any], known: set[str] | None = None) -> set[str]:
    """children 里的成员位号（不含父组自己的 slots/members）。"""
    out: set[str] = set()
    for child in (group.get("children") or []):
        if isinstance(child, dict):
            out.update(_refs_of(child, known))
    return out


def validate_spec_partitions(spec: dict[str, Any], component_refs: Iterable[str],
                             region_label: str = "") -> list[PartitionIssue]:
    """校验 design.json 的 layout_groups；返回问题列表（不改 spec）。"""
    refs = [str(r) for r in component_refs]
    known = set(refs)
    policy = str(spec.get("partition_policy") or "").strip().lower()
    strict = policy == "strict"
    issues: list[PartitionIssue] = []

    def add(rule: str, severity: str, message: str, **subject: Any) -> None:
        if strict and severity == "warning" and rule in _STRICT_UPGRADE:
            severity = "error"
        issues.append(PartitionIssue(rule=rule, severity=severity, message=message,
                                     page=str(spec.get("page") or ""), subject=subject))

    raw_groups = spec.get("layout_groups")
    if raw_groups is None:
        raw_groups = spec.get("groups")
    if raw_groups is None:
        return issues
    if not isinstance(raw_groups, list):
        add("L0.PARTITION_GROUP_BAD", "error", "layout_groups 必须是数组")
        return issues

    seen_labels: dict[str, int] = {}
    owner: dict[str, list[str]] = {}
    centers: list[str] = []
    labels: list[str] = []

    for idx, raw in enumerate(raw_groups):
        if not isinstance(raw, dict):
            add("L0.PARTITION_GROUP_BAD", "error", f"layout_groups[{idx}] 不是对象")
            continue
        label = str(raw.get("label") or "").strip()
        if not label:
            add("L0.PARTITION_GROUP_NO_LABEL", "error",
                f"layout_groups[{idx}] 缺少 label（二级分区必须有名字）", index=idx)
            continue
        labels.append(label)
        if label in seen_labels:
            add("L0.PARTITION_GROUP_DUPLICATE", "error",
                f"二级分区重名：{label!r}（第 {seen_labels[label] + 1} 个与第 {idx + 1} 个）",
                label=label)
        seen_labels.setdefault(label, idx)

        declared_members = [
            str(r).strip() for r in (raw.get("members") or []) if str(r).strip()
        ]
        members = _refs_of(raw, known)
        slots = raw.get("slots") if raw.get("slots") is not None else raw.get("assign")
        slot_refs = _refs_from_slots(slots, known)
        child_refs = _child_refs_of(raw, known)

        if declared_members and slot_refs:
            only_m = [r for r in declared_members if r not in slot_refs]
            only_s = [r for r in slot_refs if r not in declared_members]
            if only_m or only_s:
                parts = []
                if only_m:
                    parts.append("members 有而 slots 没有：" + "、".join(only_m))
                if only_s:
                    parts.append("slots 有而 members 没有：" + "、".join(only_s))
                add("L0.PARTITION_SLOTS_MISMATCH", "error",
                    f"二级分区 {label!r} 的 members 与 slots 不一致（" + "；".join(parts) + "）",
                    label=label)

        effective = list(dict.fromkeys((members or slot_refs) + sorted(child_refs)))
        if not effective:
            add("L0.PARTITION_GROUP_EMPTY", "error",
                f"二级分区 {label!r} 没有成员（members 和 slots 都为空）", label=label)
            continue

        unknown = [r for r in effective if r not in known]
        if unknown:
            add("L0.PARTITION_UNKNOWN_REF", "error",
                f"二级分区 {label!r} 引用了 components 里没有的位号：{'、'.join(unknown)}",
                label=label, refs=unknown)

        for r in effective:
            if r in known:
                owner.setdefault(r, []).append(label)

        if not raw.get("template"):
            add("L1.PARTITION_GROUP_NO_TEMPLATE", "warning",
                f"二级分区 {label!r} 未指定 template，将按 series_parallel 处理；"
                "建议显式写模板", label=label)

        if str(raw.get("place") or "").strip() == "center":
            centers.append(label)

        if name_is_placeholder(label):
            add("L1.PARTITION_NAME_PLACEHOLDER", "warning",
                f"二级分区名 {label!r} 是占位/位置/纯编号名，建议改成功能或拓扑名"
                "（如 主芯片核心、8MHz 晶振、复位）", label=label)
        elif name_is_device_type(label):
            add("L1.PARTITION_NAME_DEVICE_TYPE", "warning",
                f"二级分区名 {label!r} 是纯器件类型名，建议按功能或拓扑命名",
                label=label)
        if region_label and not region_label.startswith("__") and label == region_label:
            add("L1.PARTITION_NAME_SAME_AS_REGION", "warning",
                f"二级分区名与一级分区同名：{label!r}", label=label)

    # 重复归属
    for ref in sorted(owner):
        if len(owner[ref]) > 1:
            add("L0.PARTITION_GROUP_OVERLAP", "error",
                f"位号 {ref} 同时属于多个二级分区：{'、'.join(owner[ref])}"
                "（每个器件只能属于一个二级组）",
                ref=ref, groups=owner[ref])

    if raw_groups:
        if len(raw_groups) > MAX_GROUPS_PER_REGION:
            add("L1.PARTITION_GROUP_COUNT", "warning",
                f"二级分区有 {len(raw_groups)} 个（建议 ≤{MAX_GROUPS_PER_REGION}），"
                "确认是否把同类小组拆得过细")
        if not centers:
            add("L1.PARTITION_NO_CENTER", "warning",
                "没有 place=center 的中心组，将按最大器件自动选锚点；"
                "建议显式指定中心组")
        elif len(centers) > 1:
            add("L0.PARTITION_MULTI_CENTER", "error",
                f"有 {len(centers)} 个 place=center 的中心组：{'、'.join(centers)}；"
                "一个一级分区只能有一个中心组", groups=centers)
        unassigned = [r for r in refs if r not in owner]
        if unassigned:
            add("L1.PARTITION_UNASSIGNED", "warning",
                f"有 {len(unassigned)} 个器件不在任何二级分区："
                f"{'、'.join(unassigned[:12])}{'…' if len(unassigned) > 12 else ''}"
                "；请归入中心组或外围子组，或说明保留自动布局",
                refs=unassigned)
    return issues


# ---------------------------------------------------------------------------
# 工程级：已有图面分区
# ---------------------------------------------------------------------------


def _rects_overlap(a, b) -> bool:
    return (min(a.x2, b.x2) - max(a.x1, b.x1) > 1e-6
            and min(a.y2, b.y2) - max(a.y1, b.y1) > 1e-6)


def check_project_partitions(ir: SchematicIR, page: str | None = None,
                             strict: bool = False) -> list[PartitionIssue]:
    """校验已有工程的图面一级分区；返回问题列表。"""
    issues: list[PartitionIssue] = []

    def add(rule: str, severity: str, message: str, pg: str = "", **subject: Any) -> None:
        if strict and severity == "warning":
            severity = "error"
        issues.append(PartitionIssue(rule=rule, severity=severity, message=message,
                                     page=pg, subject=subject))

    pages = [page] if page else sorted({r.page for r in ir.regions} | {p.page for p in ir.real_parts})
    for pg in pages:
        regions = [r for r in ir.regions if r.page == pg]
        parts = [p for p in ir.real_parts if p.page == pg]

        # 框重叠
        for i in range(len(regions)):
            for j in range(i + 1, len(regions)):
                a, b = regions[i], regions[j]
                if _rects_overlap(a, b):
                    add("L0.PARTITION_OVERLAP", "error",
                        f"分区框重叠：{a.label or a.id[:8]!r} 与 {b.label or b.id[:8]!r}",
                        pg, region=a.id, other=b.id)

        if regions and len(regions) > MAX_REGIONS_PER_PAGE:
            add("L1.PARTITION_REGION_COUNT", "warning",
                f"本页有 {len(regions)} 个一级分区（建议 ≤{MAX_REGIONS_PER_PAGE}），"
                "考虑换页或合并", pg)

        for r in regions:
            label = (r.label or "").strip()
            rparts = [p for p in parts if p.region_id == r.id]
            if not label:
                add("L1.PARTITION_NAME_EMPTY", "warning",
                    f"分区 {r.id[:8]} 没有名称，建议补一个功能名", pg, region=r.id)
            elif name_is_placeholder(label):
                add("L1.PARTITION_NAME_PLACEHOLDER", "warning",
                    f"一级分区名 {label!r} 是占位/位置/纯编号名，建议改成功能名"
                    "（如 1V8 降压、AD9361 射频）", pg, region=r.id)
            elif name_is_device_type(label):
                add("L1.PARTITION_NAME_DEVICE_TYPE", "warning",
                    f"一级分区名 {label!r} 是纯器件类型名，建议按功能或电源域命名",
                    pg, region=r.id)

            if not rparts:
                add("L1.PARTITION_REGION_EMPTY", "warning",
                    f"一级分区 {label or r.id[:8]!r} 是空框（没有器件）", pg, region=r.id)
                continue

            if len(rparts) > MAX_PARTS_PER_REGION:
                add("L1.PARTITION_TOO_LARGE", "warning",
                    f"一级分区 {label or r.id[:8]!r} 有 {len(rparts)} 个器件"
                    f"（建议 ≤{MAX_PARTS_PER_REGION}），考虑拆分", pg, region=r.id)

            chips = sorted({p.ref for p in rparts if is_chip(p)})
            if len(chips) > 1:
                add("L1.REGION_MULTI_CHIP", "warning",
                    f"一级分区 {label or r.id[:8]!r} 内有 {len(chips)} 个主芯片"
                    f"（{'、'.join(chips[:8])}）；布局只把其中一个当 anchor，"
                    "建议拆分区或用二级分组各放一颗", pg, region=r.id, chips=chips)

            pins = sum(len(p.pins) for p in rparts)
            tier, tw, th = region_size_for_pins(pins)
            if r.width + 1e-6 < tw or r.height + 1e-6 < th:
                add("L1.PARTITION_SIZE", "warning",
                    f"一级分区 {label or r.id[:8]!r} 为 {r.width:g}×{r.height:g}，"
                    f"按 {pins} 脚建议 {tier} {tw:g}×{th:g}", pg, region=r.id)

        unassigned = [p for p in parts if not p.region_id]
        if regions and unassigned:
            refs = sorted({p.ref for p in unassigned})
            add("L1.PARTITION_UNASSIGNED", "warning",
                f"有 {len(unassigned)} 个器件不在任何一级分区："
                f"{'、'.join(refs[:12])}{'…' if len(refs) > 12 else ''}",
                pg, refs=refs)
    return issues


def summarize(issues: list[PartitionIssue]) -> dict[str, int]:
    return {
        "errors": sum(1 for i in issues if i.severity == "error"),
        "warnings": sum(1 for i in issues if i.severity == "warning"),
    }
