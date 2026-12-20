"""对已有原理图做"按需求"的属性级修改，并用差量证明只改了该改的。

第一批 op（不碰几何、不改拓扑）：

* ``set_value``  —— 改器件值（同时处理 Name/Value 的三种存法）；
* ``set_attr``   —— 改任意已有属性（Footprint、Manufacturer Part…）；
* ``rename_net`` —— 改网名（改所有带 ``NET`` 属性的导线）。

写入流程与 ``fix.py`` 同一套路：先算计划 → dry-run → 写前快照 → 追加式写入
→ 重建 IR → 差量比对 ``expect`` → 不通过则回滚。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

from . import build_ir
from .conn import solve
from .delta import check_expect, diff, take
from .fix import _append_lines, _page_state
from .logdoc import load_records

_TEMPLATE_RE = __import__("re").compile(r"^=\{(.+)\}$")


@dataclass
class PatchEdit:
    record_id: str
    old_value: Any
    new_value: Any


@dataclass
class PatchOp:
    kind: str
    summary: str
    edits: list[PatchEdit] = field(default_factory=list)


@dataclass
class PatchPlan:
    project: Any = None
    page: str = ""
    ops: list[PatchOp] = field(default_factory=list)
    expect: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _all_attrs(project, page_key: str):
    """该页 SCH_PAGE 块里所有 ATTR 记录：[(record_id, payload)]，含按 parent 索引的。"""
    page, block, attrs = _page_state(project, page_key)
    if block is None:
        return None, None, None
    state = block.state()
    all_attrs = [(ident, payload) for (typ, ident), payload in state.items()
                 if typ == "ATTR" and isinstance(payload, dict) and ident]
    return page, block, (attrs, all_attrs)


def plan_patch(project, spec: dict[str, Any]) -> PatchPlan:
    page_key = str(spec.get("page") or "")
    plan = PatchPlan(project=project, page=page_key, expect=dict(spec.get("expect") or {}))
    page, block, extra = _all_attrs(project, page_key)
    if page is None:
        plan.errors.append(f"找不到图页：{page_key}")
        return plan
    attrs_by_parent, all_attrs = extra
    ir = build_ir(project)
    parts = {c.ref: c for c in ir.parts if c.page == page_key and c.is_real}

    for i, raw in enumerate(spec.get("ops") or []):
        kind = str(raw.get("kind") or "")

        if kind == "set_value":
            ref = str(raw.get("ref") or "")
            comp = parts.get(ref)
            if comp is None:
                plan.errors.append(f"ops[{i}] 找不到器件 {ref}（页 {page_key}）")
                continue
            new = str(raw.get("value"))
            if comp.value == new:
                plan.warnings.append(f"ops[{i}] {ref} 的值已经是 {new}，跳过")
                continue
            edits = _edits_for_value(attrs_by_parent, comp, new)
            if not edits:
                plan.errors.append(f"ops[{i}] {ref} 上没有可改的 Value/Name 属性")
                continue
            plan.ops.append(PatchOp("set_value", f"{ref}: {comp.value} → {new}", edits))

        elif kind == "set_attr":
            ref = str(raw.get("ref") or "")
            key = str(raw.get("key") or "").strip()
            comp = parts.get(ref)
            if comp is None:
                plan.errors.append(f"ops[{i}] 找不到器件 {ref}")
                continue
            item = attrs_by_parent.get(comp.primitive_id, {}).get(key)
            if not item:
                plan.errors.append(f"ops[{i}] {ref} 上没有属性 {key!r}")
                continue
            rid, payload = item
            old = payload.get("value")
            if old == raw.get("value"):
                plan.warnings.append(f"ops[{i}] {ref}.{key} 已经是该值，跳过")
                continue
            plan.ops.append(PatchOp(
                "set_attr", f"{ref}.{key}: {old!r} → {raw.get('value')!r}",
                [PatchEdit(rid, old, raw.get("value"))]))

        elif kind == "rename_net":
            old_name = str(raw.get("from") or "")
            new_name = str(raw.get("to") or "")
            if not old_name or not new_name:
                plan.errors.append(f"ops[{i}] rename_net 需要 from/to")
                continue
            hits = [(rid, payload) for rid, payload in all_attrs
                    if payload.get("key") == "NET" and payload.get("value") == old_name]
            # 电源/地网的网名存在旗标实例的 "Global Net Name"（老工程可能只有 "Name"）
            # —— 改名要直接改旗标自身的这两条属性，否则只改导线会把网拆开。
            flag_ids: set[str] = set()
            flag_hits: list[tuple[str, dict]] = []
            for f in ir.flags:
                if f.page != page_key or str(f.value or "") != old_name:
                    continue
                kids = attrs_by_parent.get(f.primitive_id, {})
                for key in ("Global Net Name", "Name"):
                    item = kids.get(key)
                    if not item:
                        continue
                    rid, payload = item
                    if payload.get("value") == old_name:
                        flag_hits.append((rid, payload))
                        flag_ids.add(f.primitive_id)
            seen: set[str] = set()
            edits: list[PatchEdit] = []
            for rid, _payload in hits + flag_hits:
                if rid in seen:
                    continue
                seen.add(rid)
                edits.append(PatchEdit(rid, old_name, new_name))
            if not edits:
                plan.errors.append(
                    f"ops[{i}] 没有找到网名为 {old_name!r} 的 NET 属性或同名旗标")
                continue
            plan.ops.append(PatchOp(
                "rename_net",
                f"网 {old_name} → {new_name}（导线 {len(hits)} 处 + 旗标 {len(flag_ids)} 个）",
                edits))

        else:
            plan.errors.append(f"ops[{i}] 不支持的操作类型 {kind!r}")

    return plan


def _edits_for_value(attrs_by_parent: dict, comp, new: str) -> list[PatchEdit]:
    """改值要同时照顾 Name/Value 的三种存法（见 ir._resolve_value）。"""
    parent = comp.primitive_id
    out: list[PatchEdit] = []
    name_item = attrs_by_parent.get(parent, {}).get("Name")
    value_item = attrs_by_parent.get(parent, {}).get("Value")
    if name_item:
        rid, payload = name_item
        nm = str(payload.get("value") or "")
        if not _TEMPLATE_RE.match(nm) and nm.strip():
            # Name 就是字面值
            out.append(PatchEdit(rid, nm, new))
    if value_item:
        rid, payload = value_item
        old = payload.get("value")
        if old != new:
            out.append(PatchEdit(rid, old, new))
    if not name_item and not out and value_item is None:
        # Name 缺失且 Value 缺失：只有 Name 可能是空串 —— 那就改 Name
        item = attrs_by_parent.get(parent, {}).get("Name")
        if item:
            rid, payload = item
            out.append(PatchEdit(rid, payload.get("value"), new))
    return out


def _record_line(ticket: int, record_id: str, payload: dict[str, Any]) -> str:
    shell = {"type": "ATTR", "ticket": ticket, "id": record_id}
    return (json.dumps(shell, ensure_ascii=False, separators=(",", ":"))
            + "||" + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "|")


def apply_patch(project, plan: PatchPlan, dry: bool = False) -> dict[str, Any]:
    """执行补丁；写前快照 → 写入 → 差量校验 → 失败回滚。"""
    out: dict[str, Any] = {"ok": False, "applied": 0, "delta": None,
                           "problems": [], "rolled_back": False}

    if not plan.ok:
        out["problems"] = list(plan.errors)
        return out
    if not plan.ops:
        out["problems"] = ["没有可执行的修改（全部跳过或有错误）"]
        return out

    page_key = plan.page
    page, block, _extra = _all_attrs(project, page_key)
    if page is None or block is None:
        out["problems"] = [f"找不到图页块：{page_key}"]
        return out

    before = take(project, page_key)
    raw = open(page.path, "rb").read()

    max_ticket = max((r.ticket for r in load_records(page.path)), default=0)
    ticket = max_ticket
    lines: list[str] = []
    for op in plan.ops:
        for e in op.edits:
            ticket += 1
            # 取原载荷、只改 value
            payload = _payload_of(project, page_key, e.record_id)
            if payload is None:
                out["problems"] = [f"找不到记录 {e.record_id}"]
                return out
            payload = dict(payload)
            payload["value"] = e.new_value
            lines.append(_record_line(ticket, e.record_id, payload))

    if dry:
        out["ok"] = True
        out["applied"] = len(lines)
        out["lines"] = lines
        return out

    _append_lines(page.path, block, lines)
    try:
        after = take(project, page_key)
    except Exception as exc:                       # noqa: BLE001
        with open(page.path, "wb") as fh:
            fh.write(raw)
        out["problems"] = [f"写后读不回：{exc}"]
        out["rolled_back"] = True
        return out

    d = diff(before, after)
    problems = check_expect(d, plan.expect, after=after)
    out["delta"] = d
    out["applied"] = len(lines)

    if problems:
        with open(page.path, "wb") as fh:
            fh.write(raw)
        out["rolled_back"] = True
        out["problems"] = problems
        return out

    out["ok"] = True
    return out


def _payload_of(project, page_key: str, record_id: str):
    page, block, extra = _all_attrs(project, page_key)
    if page is None:
        return None
    attrs_by_parent, all_attrs = extra
    for rid, payload in all_attrs:
        if rid == record_id:
            return payload
    return None
