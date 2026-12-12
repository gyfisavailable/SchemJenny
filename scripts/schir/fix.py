"""SchemJenny — 受控修正（fix planning / apply）

设计原则：

* **默认只规划，不写入**：`plan_fixes()` 只产出可审阅的操作清单。
* **只做高置信修复**：控制脚极性接反、去耦容值不足；没有设计意图的悬空脚不猜。
* **写入是追加**：复用 `.esch2` 的追加式日志语义，不重写既有记录。
* **写后复验**：修正后重跑 L0/L1/L2，目标问题必须消失，且不能新增 error/warning。
* **失败可回滚**：写入前备份，复验失败自动恢复。

第一批操作只有两种：

* `SET_FLAG_NET`：把一个只服务单个上/下拉电阻的电源旗标改到目标网络（例如 3V3 → GND）。
* `SET_VALUE`：把已有的、接法正确的电容值提高到知识卡要求的下限。

不自动处理：悬空排针、网络冲突、缺少器件、需要新增走线/器件的修复。这些交给人工确认。
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import logdoc
from .checks.l0 import Issue, run_l0
from .checks.l1 import run_l1
from .checks.l2 import run_l2
from .cards import load_cards
from .conn import Netlist, solve
from .ir import Part, Pin, SchematicIR, build_ir
from .project import Project
from .semantics import net_kind, parse_value


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class AttrEdit:
    """覆盖一条 ATTR 记录的值（追加同 id、更高 ticket 的新记录）。"""

    record_id: str
    key: str
    old_value: Any
    new_value: Any


@dataclass
class FixOperation:
    op_id: str
    kind: str                       # SET_FLAG_NET | SET_VALUE
    issue_rule: str
    target: str
    description: str
    page: str
    edits: list[AttrEdit] = field(default_factory=list)
    anchors: dict[str, list[str]] = field(default_factory=dict)
    risk: str = "low"               # low | medium
    reason: str = ""
    region: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.op_id,
            "kind": self.kind,
            "issue": self.issue_rule,
            "target": self.target,
            "description": self.description,
            "page": self.page,
            "region": self.region,
            "risk": self.risk,
            "reason": self.reason,
            "anchors": self.anchors,
            "edits": [
                {"record": e.record_id, "key": e.key,
                 "old": e.old_value, "new": e.new_value}
                for e in self.edits
            ],
        }


@dataclass
class FixPlan:
    project: Project
    operations: list[FixOperation] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "schemjenny.fix_plan/1",
            "project": self.project.name,
            "operations": [o.to_dict() for o in self.operations],
            "skipped": self.skipped,
        }


@dataclass
class ApplyResult:
    ok: bool
    applied: list[str] = field(default_factory=list)
    backups: list[str] = field(default_factory=list)
    before: dict[str, int] = field(default_factory=dict)
    after: dict[str, int] = field(default_factory=dict)
    new_issues: list[str] = field(default_factory=list)
    remaining_targets: list[str] = field(default_factory=list)
    error: str = ""


# ---------------------------------------------------------------------------
# 设计索引
# ---------------------------------------------------------------------------


def _pin_label(part: Part, pin: Pin) -> str:
    return f"{part.ref}-{pin.number}"


def _pin(part: Part, number: str) -> Pin | None:
    for p in part.pins:
        if p.number == str(number):
            return p
    return None


def _group_maps(netlist: Netlist) -> tuple[dict[str, frozenset[str]], dict[frozenset[str], set[str]]]:
    """返回 引脚 -> 连通分量，以及 连通分量 -> 网名集合。"""
    pin_group: dict[str, frozenset[str]] = {}
    group_names: dict[frozenset[str], set[str]] = {}

    for name, pins in netlist.nets.items():
        group = frozenset(pins)
        group_names.setdefault(group, set()).add(name)
        for label in pins:
            pin_group[label] = group

    for idx, pins in enumerate(netlist.unnamed):
        group = frozenset(pins)
        group_names.setdefault(group, set())
        for label in pins:
            pin_group[label] = group

    for key, pins in netlist.conflicts.items():
        group = frozenset(pins)
        group_names.setdefault(group, set()).add(f"<conflict:{key}>")
        for label in pins:
            pin_group[label] = group

    return pin_group, group_names


def _ground_name(netlist: Netlist) -> str | None:
    grounds = [n for n in netlist.nets if net_kind(n) == "ground"]
    if not grounds:
        return None
    return "GND" if "GND" in grounds else sorted(grounds)[0]


def _flag_at(ir: SchematicIR, page: str, xy: tuple[float, float]) -> Part | None:
    flags = [p for p in ir.parts if p.is_flag and p.page == page and p.pins and p.pins[0].xy == xy]
    return flags[0] if len(flags) == 1 else None


def _wires_at(ir: SchematicIR, page: str, xy: tuple[float, float]):
    return [w for w in ir.wires if w.page == page and xy in w.vertices]


def _flag_is_local(ir: SchematicIR, flag: Part, other_pin: Pin) -> bool:
    """旗标是否只通过一根导线服务一个引脚。

    只有这种"局部旗标"才能安全改名；如果它是一整段局部电源轨的入口，
    改名会连带影响其他器件。
    """
    xy = flag.pins[0].xy
    wires = _wires_at(ir, flag.page, xy)
    if len(wires) != 1:
        return False
    wire = wires[0]
    if other_pin.xy not in wire.vertices:
        return False
    other_vertices = wire.vertices - {xy}
    if other_pin.xy not in other_vertices:
        return False
    pins_at = [
        p for part in ir.real_parts if part.page == flag.page
        for p in part.pins if p.xy in other_vertices
    ]
    return len(pins_at) == 1 and pins_at[0].xy == other_pin.xy


def _flag_on_wire_from(ir: SchematicIR, page: str, pin: Pin) -> Part | None:
    """从引脚出发，沿唯一一根导线找另一端的电源旗标。"""
    wires = _wires_at(ir, page, pin.xy)
    if len(wires) != 1:
        return None
    wire = wires[0]
    endpoints = wire.vertices - {pin.xy}
    if len(endpoints) != 1:
        return None
    flag = _flag_at(ir, page, next(iter(endpoints)))
    if flag is None:
        return None
    return flag if _flag_is_local(ir, flag, pin) else None


def _page_state(project: Project, page_key: str):
    page = next((p for p in project.pages if p.key == page_key), None)
    if page is None:
        return None, None, None
    blocks = logdoc.split_documents(logdoc.load_records(page.path))
    block = next((b for b in blocks if b.doc_type == "SCH_PAGE"), None)
    if block is None:
        return page, None, None
    state = block.state()
    attrs: dict[str, dict[str, tuple[str, dict[str, Any]]]] = {}
    for (typ, ident), payload in state.items():
        if typ != "ATTR" or not isinstance(payload, dict):
            continue
        parent = payload.get("parentId")
        if not parent:
            continue
        attrs.setdefault(parent, {})[str(payload.get("key") or "")] = (ident or "", payload)
    return page, block, attrs


def _attr_edit(attrs: dict, parent_id: str, key: str, new_value: Any) -> AttrEdit | None:
    item = attrs.get(parent_id, {}).get(key)
    if not item:
        return None
    record_id, payload = item
    old = payload.get("value")
    if old == new_value:
        return None
    return AttrEdit(record_id=record_id, key=key, old_value=old, new_value=new_value)


# ---------------------------------------------------------------------------
# 规划
# ---------------------------------------------------------------------------


def plan_fixes(project: Project, ir: SchematicIR, netlist: Netlist,
               issues: Iterable[Issue]) -> FixPlan:
    plan = FixPlan(project=project)
    pin_group, group_names = _group_maps(netlist)
    ground = _ground_name(netlist)

    ops: list[FixOperation] = []
    handled: set[tuple[str, str, str]] = set()

    for issue in issues:
        subject = issue.subject or {}
        ref = str(subject.get("ref") or "")
        pin_no = str(subject.get("pin") or "")
        sig = (issue.rule, ref, pin_no)
        if sig in handled:
            continue

        if issue.rule == "L2.CONTROL_LEVEL":
            op = _plan_control_level(project, ir, netlist, issue, pin_group, group_names, ground)
            if op:
                ops.append(op)
                handled.add(sig)
            else:
                plan.skipped.append(_skip(issue, "需要人工确认控制脚应接的电源/地，或上拉电阻不是局部旗标"))
            continue

        if issue.rule == "L2.DECOUPLING":
            op = _plan_decoupling(project, ir, netlist, issue, pin_group, group_names)
            if op:
                ops.append(op)
                handled.add(sig)
            else:
                plan.skipped.append(_skip(issue, "没有可安全改值的现有电容；需要新增器件或人工确认"))
            continue

        if issue.rule == "L0.FLOATING_PIN":
            plan.skipped.append(_skip(issue, "悬空脚没有可推断的目标网络，自动连线可能接错；需人工指定"))
            continue

        if issue.severity in ("error", "warning"):
            plan.skipped.append(_skip(issue, "当前修正器不处理该规则；需人工确认"))

    # 稳定编号
    for i, op in enumerate(ops, start=1):
        op.op_id = f"fix-{i:02d}"
    plan.operations = ops
    return plan


def _skip(issue: Issue, reason: str) -> dict[str, Any]:
    subject = issue.subject or {}
    return {
        "issue": issue.rule,
        "severity": issue.severity,
        "target": f"{subject.get('ref', '')}.{subject.get('pin', '')}".strip("."),
        "message": issue.message,
        "reason": reason,
    }


def _plan_control_level(
    project: Project,
    ir: SchematicIR,
    netlist: Netlist,
    issue: Issue,
    pin_group: dict[str, frozenset[str]],
    group_names: dict[frozenset[str], set[str]],
    ground: str | None,
) -> FixOperation | None:
    """控制脚被错误上拉/下拉：把一个局部电源旗标改到目标网络。

    只处理 `expect=low, level=high` 这一种：把上拉电阻的电源端从电源改到 GND。
    反向（应为高、实际为低）需要知道该接哪条电源轨，风险更高，暂不自动做。
    """
    subject = issue.subject or {}
    ref = str(subject.get("ref") or "")
    pin_no = str(subject.get("pin") or "")
    expect = str((issue.evidence or {}).get("expect") or "")
    level = str((issue.evidence or {}).get("level") or "")
    if issue.severity not in ("error", "warning"):
        return None
    if expect != "low" or level != "high" or not ground:
        return None

    part = ir.part_by_ref(ref)
    pin = _pin(part, pin_no) if part else None
    if part is None or pin is None:
        return None
    control_group = pin_group.get(_pin_label(part, pin))
    if control_group is None:
        return None

    candidates: list[tuple[Part, Pin, Part, str]] = []
    for candidate in ir.real_parts:
        if len(candidate.pins) != 2:
            continue
        kind = "resistor"
        # 用位号前缀粗筛，避免把电容/电感当电阻
        if not candidate.ref.upper().startswith("R"):
            continue
        p0, p1 = candidate.pins
        g0 = pin_group.get(_pin_label(candidate, p0))
        g1 = pin_group.get(_pin_label(candidate, p1))
        if g0 is None or g1 is None:
            continue
        if g0 == control_group and g1 != control_group:
            other = p1
            other_group = g1
        elif g1 == control_group and g0 != control_group:
            other = p0
            other_group = g0
        else:
            continue
        names = group_names.get(other_group, set())
        if len(names) != 1:
            continue
        other_net = next(iter(names))
        if net_kind(other_net) != "power":
            continue
        flag = _flag_on_wire_from(ir, part.page, other)
        if flag is None:
            continue
        candidates.append((candidate, other, flag, other_net))

    if len(candidates) != 1:
        return None

    resistor, other_pin, flag, old_net = candidates[0]
    page, _block, attrs = _page_state(project, part.page)
    if page is None or attrs is None:
        return None
    edits: list[AttrEdit] = []
    for key in ("Name", "Global Net Name"):
        edit = _attr_edit(attrs, flag.primitive_id, key, ground)
        if edit:
            edits.append(edit)
    if not edits:
        return None

    return FixOperation(
        op_id="",
        kind="SET_FLAG_NET",
        issue_rule=issue.rule,
        target=f"{flag.primitive_id} ({old_net}→{ground})",
        description=(
            f"将 {resistor.ref} 的电源端从 {old_net} 改接 {ground}，"
            f"使 {part.ref}.{pin.number}（{pin.name}）为低电平"
        ),
        page=part.page,
        edits=edits,
        anchors={"refs": [part.ref, resistor.ref], "nets": [old_net, ground]},
        risk="low" if issue.severity == "error" else "medium",
        reason=issue.message,
        region=part.region_label,
    )


def _plan_decoupling(
    project: Project,
    ir: SchematicIR,
    netlist: Netlist,
    issue: Issue,
    pin_group: dict[str, frozenset[str]],
    group_names: dict[frozenset[str], set[str]],
) -> FixOperation | None:
    """去耦不足：把已有、接法正确的电容值提高到下限。

    不新增器件；只改值。前提是电容已经一端接目标网络、另一端接地。
    """
    subject = issue.subject or {}
    ref = str(subject.get("ref") or "")
    pin_no = str(subject.get("pin") or "")
    evidence = issue.evidence or {}
    net = str(evidence.get("net") or "")
    min_text = str(evidence.get("min") or "")
    parsed_min = parse_value(min_text)
    if issue.severity not in ("error", "warning"):
        return None
    if not net or not parsed_min.ok or parsed_min.kind != "capacitance":
        return None

    target_group = None
    if net.startswith("<unnamed:"):
        try:
            idx = int(net.split(":", 1)[1].rstrip(">"))
            if 0 <= idx < len(netlist.unnamed):
                target_group = frozenset(netlist.unnamed[idx])
        except ValueError:
            target_group = None
    elif net.startswith("<conflict:"):
        key = net[len("<conflict:"):-1]
        if key in netlist.conflicts:
            target_group = frozenset(netlist.conflicts[key])
    else:
        if net in netlist.nets:
            target_group = frozenset(netlist.nets[net])

    if target_group is None:
        return None

    candidates: list[tuple[float, Part, Pin]] = []
    for candidate in ir.real_parts:
        if not candidate.ref.upper().startswith("C"):
            continue
        if len(candidate.pins) != 2:
            continue
        p0, p1 = candidate.pins
        g0 = pin_group.get(_pin_label(candidate, p0))
        g1 = pin_group.get(_pin_label(candidate, p1))
        if g0 is None or g1 is None:
            continue
        if g0 == target_group:
            other_group, other_pin = g1, p1
        elif g1 == target_group:
            other_group, other_pin = g0, p0
        else:
            continue
        names = group_names.get(other_group, set())
        if not any(net_kind(n) == "ground" for n in names):
            continue
        val = parse_value(candidate.value)
        if not val.ok or val.kind != "capacitance":
            continue
        if (val.si or 0) < (parsed_min.si or 0):
            candidates.append((val.si or 0, candidate, other_pin))

    if not candidates:
        return None

    # 选最接近下限的那颗，改动最小
    _, cap, other_pin = max(candidates, key=lambda x: (x[0], x[1].ref))
    page, _block, attrs = _page_state(project, cap.page)
    if page is None or attrs is None:
        return None

    edits: list[AttrEdit] = []
    value_edit = _attr_edit(attrs, cap.primitive_id, "Value", min_text)
    if value_edit:
        edits.append(value_edit)
    # Name 是实际值（不是 ={Value} 模板、也不是空）时同步更新
    name_item = attrs.get(cap.primitive_id, {}).get("Name")
    if name_item:
        _rid, payload = name_item
        old_name = payload.get("value")
        if isinstance(old_name, str) and old_name and not old_name.startswith("={") and old_name != min_text:
            edits.append(AttrEdit(record_id=_rid, key="Name", old_value=old_name, new_value=min_text))
    if not edits:
        return None

    ground = _ground_name(netlist) or "GND"
    return FixOperation(
        op_id="",
        kind="SET_VALUE",
        issue_rule=issue.rule,
        target=f"{cap.ref} ({cap.value}→{min_text})",
        description=(
            f"把 {cap.ref} 的容值从 {cap.value} 提高到 {min_text}，"
            f"满足 {ref}.{pin_no} 的去耦下限"
        ),
        page=cap.page,
        edits=edits,
        anchors={"refs": [ref, cap.ref], "nets": [net, ground]},
        risk="medium",
        reason=issue.message,
        region=cap.region_label,
    )


# ---------------------------------------------------------------------------
# 检查与写入
# ---------------------------------------------------------------------------


def check_project(project: Project, cards_dir: str, bom_mode: str = "hand"):
    ir = build_ir(project)
    netlist = solve(ir)
    issues = run_l0(ir, netlist)
    issues += run_l1(ir, netlist, bom_mode=bom_mode)
    cards = load_cards(cards_dir)
    l2_issues, _missing = run_l2(ir, netlist, cards)
    covered = {
        (i.subject.get("ref"), i.subject.get("pin"))
        for i in l2_issues if i.rule == "L2.CONTROL_LEVEL"
    }
    if covered:
        issues = [
            i for i in issues
            if not (i.rule == "L1.CONTROL_PIN_HELD_OFF"
                    and (i.subject.get("ref"), i.subject.get("pin")) in covered)
        ]
    issues += l2_issues
    return issues, ir, netlist


def _summary(issues: Iterable[Issue]) -> dict[str, int]:
    out = {"error": 0, "warning": 0, "info": 0}
    for issue in issues:
        out[issue.severity] = out.get(issue.severity, 0) + 1
    return out


def _issue_sig(issue: Issue) -> tuple[str, str, str, str]:
    subject = issue.subject or {}
    return (
        issue.rule,
        str(subject.get("ref") or ""),
        str(subject.get("pin") or ""),
        str((issue.evidence or {}).get("net") or ""),
    )


def _append_lines(page_path: str, block, new_lines: list[str]) -> None:
    """把新记录插入到指定 SCH_PAGE 块的末尾，保留其余字节。"""
    with open(page_path, "rb") as fh:
        text = fh.read().decode("utf-8")
    lines = text.split("\n")
    # block 的 records 不含 DOCHEAD；最后一条记录之后就是块尾
    if block.records:
        insert_at = block.records[-1].line_no  # 1-based line no -> 0-based insert after
    else:
        insert_at = block.start_line
    # 原文件可能在最后一条记录处省略行尾 `|`（编辑器 EOF 容忍）。
    # 追加新记录前必须补上，否则新记录会和最后一条旧记录粘在一起。
    if insert_at > 0 and lines[insert_at - 1].strip() and not lines[insert_at - 1].endswith("|"):
        lines[insert_at - 1] += "|"
    # 如果后面还有 DOCHEAD，插在它前面；否则追加到文件末尾
    lines[insert_at:insert_at] = new_lines
    new_text = "\n".join(lines)
    # 追加后给最后一条记录补一个换行：编辑器 EOF 可以没有，但格式校验器
    # 在文件被追加过之后会把"最后一行没有 LF"误判成载荷未结束。
    if new_lines and not new_text.endswith("\n"):
        new_text += "\n"
    tmp = page_path + ".schemjenny.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(new_text)
    os.replace(tmp, page_path)


def _record_line(ticket: int, record_id: str, payload: dict[str, Any]) -> str:
    shell = {"type": "ATTR", "ticket": ticket, "id": record_id}
    return (
        json.dumps(shell, ensure_ascii=False, separators=(",", ":"))
        + "||"
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + "|"
    )


def apply_plan(
    project: Project,
    plan: FixPlan,
    cards_dir: str,
    bom_mode: str = "hand",
    only: Iterable[str] | None = None,
    make_backup: bool = True,
) -> ApplyResult:
    selected = list(plan.operations)
    if only:
        wanted = set(only)
        selected = [op for op in selected if op.op_id in wanted]
    result = ApplyResult(ok=False, applied=[op.op_id for op in selected])
    if not selected:
        result.error = "没有选中的修正操作"
        return result

    before_issues, _ir, _nl = check_project(project, cards_dir, bom_mode)
    result.before = _summary(before_issues)
    before_sigs = {_issue_sig(i) for i in before_issues}
    target_rules = {op.issue_rule for op in selected}

    backups: list[str] = []
    backed_up: set[str] = set()
    # 回滚用**内存快照**，不再依赖磁盘 .bak：
    # 自动备份默认关闭（见 writer.py），而且失败时把原文写回才是真正的回滚。
    snapshots: dict[str, str] = {}
    try:
        for op in selected:
            page = next((p for p in project.pages if p.key == op.page), None)
            if page is None:
                raise RuntimeError(f"找不到图页：{op.page}")
            _page, block, _attrs = _page_state(project, op.page)
            if block is None:
                raise RuntimeError(f"找不到 SCH_PAGE 块：{op.page}")
            max_ticket = max((r.ticket for r in logdoc.load_records(page.path)), default=0)
            ticket = max_ticket + 1
            new_lines = []
            for edit in op.edits:
                # 直接按 record_id 查当前 payload 更可靠
                payload = _payload_by_record_id(block, edit.record_id)
                if payload is None:
                    raise RuntimeError(f"找不到属性记录：{edit.record_id}")
                payload = dict(payload)
                payload["value"] = edit.new_value
                new_lines.append(_record_line(ticket, edit.record_id, payload))
            if not new_lines:
                continue
            # 自动备份默认关闭（同 writer.py）：反复迭代会堆出成百上千个 .bak。
            # 需要时用 SCHIR_KEEP_BACKUP=1 打开。
            if (make_backup and page.path not in backed_up
                    and os.environ.get("SCHIR_KEEP_BACKUP") == "1"):
                backup = page.path + (
                    f".schemjenny-{time.strftime('%Y%m%d-%H%M%S')}"
                    f"-{time.time_ns() % 1_000_000:06d}.bak"
                )
                shutil.copy2(page.path, backup)
                backups.append(backup)
                backed_up.add(page.path)
            if page.path not in snapshots:
                with open(page.path, encoding="utf-8") as fh:
                    snapshots[page.path] = fh.read()
            _append_lines(page.path, block, new_lines)

        result.backups = backups
        # 重新打开工程，确保读到新状态
        after_project = Project.open(project.path)
        after_issues, _ir2, _nl2 = check_project(after_project, cards_dir, bom_mode)
        result.after = _summary(after_issues)
        after_sigs = {_issue_sig(i) for i in after_issues}

        # 目标规则必须消失（同规则不再出现在原来涉及的网络上）
        remaining = [i for i in after_issues if i.rule in target_rules
                     and _issue_sig(i) in {_issue_sig(b) for b in before_issues if b.rule in target_rules}]
        result.remaining_targets = [f"{i.rule}: {i.message}" for i in remaining]

        # 新增的 error/warning 不允许（VALUE_MISMATCH 是 BOM 提示，单独忽略）
        new_issues = [
            i for i in after_issues
            if _issue_sig(i) not in before_sigs
            and i.severity in ("error", "warning")
            and i.rule != "L1.VALUE_MISMATCH"
        ]
        result.new_issues = [f"{i.severity.upper()} {i.rule}: {i.message}" for i in new_issues]

        if result.remaining_targets or result.new_issues:
            raise RuntimeError("修正后复验失败")
        result.ok = True
        return result
    except Exception as exc:
        result.error = str(exc)
        # 回滚所有受影响页面：优先用内存快照（不依赖是否留了 .bak）
        for path, text in snapshots.items():
            try:
                with open(path, "w", encoding="utf-8", newline="") as fh:
                    fh.write(text)
            except OSError:
                pass
        for backup in backups:
            original = backup.rsplit(".schemjenny-", 1)[0]
            if os.path.exists(backup):
                shutil.copy2(backup, original)
        return result


def _payload_by_record_id(block, record_id: str) -> dict[str, Any] | None:
    for (typ, ident), payload in block.state().items():
        if typ == "ATTR" and ident == record_id and isinstance(payload, dict):
            return payload
    return None
