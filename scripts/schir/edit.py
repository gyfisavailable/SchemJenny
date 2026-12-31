"""SchemJenny — 区域约束的原理图编辑/设计

与 `fix.py` 的区别：

* `fix.py` 修的是**已有问题**，要求“目标问题消失且不新增 error/warning”。
* `edit.py` 做的是**新增/改动设计**，允许新器件暂时悬空，因此只拦截结构性错误
  （重复位号、网络冲突、电源短路、引脚落在导线中段等），其余作为“设计进行中”
  的新问题报告，不自动回滚。

所有操作都以功能分区（RECT）为单位：

* 新增器件：必须落在目标分区内，且所有引脚都在分区内。
* 新增导线：所有折点都在分区内，线段必须水平或垂直。
* 新增文字：锚点在分区内。
* 新增分区：新建 RECT，可带 TEXT 标签；默认不允许与已有分区重叠。

写入仍然只追加记录，不改既有记录；写入前备份，写后重解析验证。
"""

from __future__ import annotations

import json
import math
import os
import shutil
from dataclasses import dataclass, field
from typing import Any, Iterable

from .checks.l0 import Issue
from .conn import solve
from .fix import check_project
from .ir import Region, SchematicIR, build_ir, region_size_for_pins, transform_point
from .patterns import is_gnd
from .project import Project
from .writer import (
    PageContext,
    append_page_lines,
    delete_line,
    import_document_blocks,
    load_page_context,
    new_id,
    record_line,
)


FATAL_NEW_RULES = {
    "L0.DUP_DESIGNATOR",
    "L0.NO_DESIGNATOR",
    "L0.NET_CONFLICT",
    "L0.POWER_SHORT",
    "L0.NC_CONNECTED",
    "L0.PIN_ON_SEGMENT",
}

# 新分区默认布局区：与现有图纸的绘图区一致；右下留出标题栏/边距
PAGE_BOUNDS = (10.0, 225.0, 1160.0, 815.0)
REGION_GAP = 20.0


@dataclass
class DocImport:
    source_page: str
    uuids: list[str] = field(default_factory=list)


@dataclass
class EditOperation:
    kind: str
    summary: str
    page: str
    region: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "op": self.kind,
            "summary": self.summary,
            "page": self.page,
            "region": self.region,
            "data": self.data,
        }


@dataclass
class EditPlan:
    project: Project
    page: str
    region: str
    operations: list[EditOperation] = field(default_factory=list)
    records: list[str] = field(default_factory=list)
    doc_imports: list[DocImport] = field(default_factory=list)
    expected_refs: list[str] = field(default_factory=list)
    #: ref -> 本批放置的 part_id 集合。多单元器件（同一 ref 的 .1/.2）允许多个；
    #: 非多单元的同名放置仍是位号重复。
    expected_ref_parts: dict[str, set[str]] = field(default_factory=dict)
    expected_ref_regions: dict[str, str] = field(default_factory=dict)
    expected_region_ids: list[str] = field(default_factory=list)
    expected_region_labels: list[str] = field(default_factory=list)
    expected_nets: list[str] = field(default_factory=list)
    expected_flags: list[dict[str, Any]] = field(default_factory=list)
    #: 被移动器件的新位姿：ref -> {"x","y","rotation","mirror","page"}
    expected_moves: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: 原地旋转（不移动引脚）后的 expected rotation：primitive_id -> rotation
    expected_rotations: dict[str, float] = field(default_factory=dict)
    #: 被删除导线（WIRE 记录 id），写后必须从 IR 里消失
    expected_wire_deletes: list[str] = field(default_factory=list)
    #: 被删除器件/旗标（COMPONENT 记录 id），写后必须从 IR 里消失
    expected_component_deletes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "schemjenny.edit_plan/1",
            "project": self.project.name,
            "page": self.page,
            "region": self.region,
            "ok": self.ok,
            "operations": [o.to_dict() for o in self.operations],
            "expected": {
                "refs": self.expected_refs,
                "regions": self.expected_region_ids,
                "nets": self.expected_nets,
                "flags": self.expected_flags,
            },
            "warnings": self.warnings,
            "errors": self.errors,
        }


@dataclass
class EditResult:
    ok: bool
    backup: str = ""
    new_issues: list[str] = field(default_factory=list)
    fatal: list[str] = field(default_factory=list)
    error: str = ""


# ---------------------------------------------------------------------------
# 规划
# ---------------------------------------------------------------------------


def plan_edits(project: Project, spec: dict[str, Any]) -> EditPlan:
    ir = build_ir(project)
    page_key = str(spec.get("page") or "")
    default_region = str(spec.get("region") or "")
    raw_ops = spec.get("operations")
    plan = EditPlan(project=project, page=page_key, region=default_region)

    if not isinstance(raw_ops, list) or not raw_ops:
        plan.errors.append("spec.operations 必须是非空数组")
        return plan

    # 推断图页：显式 page > region 所在页 > 唯一页
    if not page_key and default_region:
        matches = [r for r in ir.regions if _region_matches(r, default_region)]
        if len(matches) == 1:
            page_key = matches[0].page
        elif len(matches) > 1:
            plan.errors.append(f"分区名 {default_region!r} 在多个图页出现，请显式指定 page")
        else:
            plan.errors.append(f"找不到分区：{default_region!r}")
    if not page_key:
        if len(project.pages) == 1:
            page_key = project.pages[0].key
        else:
            plan.errors.append("无法推断图页，请显式指定 page")
    if plan.errors:
        return plan
    plan.page = page_key
    page = next((p for p in project.pages if p.key == page_key), None)
    if page is None:
        plan.errors.append(f"找不到图页：{page_key}")
        return plan
    ctx = load_page_context(project, page_key)
    if ctx is None:
        plan.errors.append(f"找不到 SCH_PAGE 块：{page_key}")
        return plan

    regions = [r for r in ir.regions if r.page == page_key]
    pending_regions: list[Region] = []
    zbase = _next_z(ctx)
    ticket = ctx.max_ticket + 1
    records: list[str] = []
    #: 本批操作里已被 clear_region 清空的分区 id。
    #: 后续 add_component 遇到这些分区里的同名位号时应当放行——
    #: 那个同名器件已经在本批里被删掉了，再 add 是重建的正常形态。
    cleared_regions: set[str] = set()

    for idx, raw in enumerate(raw_ops, start=1):
        if not isinstance(raw, dict):
            plan.errors.append(f"operations[{idx}] 不是对象")
            continue
        kind = str(raw.get("op") or raw.get("kind") or "").strip()
        region_ref = str(raw.get("region") or default_region or "").strip()

        if kind == "add_region":
            page_bounds = ir.page_bounds(page_key)
            region, recs, zbase = _plan_add_region(
                page_key, raw, regions + pending_regions, zbase, ticket, idx, plan,
                bounds=page_bounds,
            )
            if region:
                pending_regions.append(region)
                plan.expected_region_ids.append(region.id)
                plan.expected_region_labels.append(region.label)
                plan.region = plan.region or region.label or region.id
                # 一级分区「一区一主芯片」提示：看新框里已有的真器件
                from .semantics import is_chip as _is_chip
                inside = [pt for pt in ir.parts if pt.page == page_key
                          and pt.is_real and region.contains(pt.x, pt.y)
                          and pt.region_id not in cleared_regions]
                chips = sorted({pt.ref for pt in inside if _is_chip(pt)})
                if len(chips) > 1:
                    plan.warnings.append(
                        f"一级分区 {region.label or region.id} 内有 {len(chips)} 个主芯片"
                        f"（{'、'.join(chips[:8])}）；建议一区一主芯片（拆分区或用 layout_groups 划二级分区）")
            records.extend(recs)
            if region:
                plan.operations.append(
                    EditOperation(
                        kind=kind,
                        summary=f"新建分区 {region.label or region.id} "
                                f"({region.x1:g},{region.y1:g})-({region.x2:g},{region.y2:g})",
                        page=page_key,
                        region=region.label or region.id,
                        data={"bbox": [region.x1, region.y1, region.x2, region.y2]},
                    )
                )
            continue

        # 删除导线不需要分区：wire id 在本页内唯一，而且被删的线可能跨分区
        # （旧布线留下的长线），强行要求 region 只会逼用户编造一个。
        if kind == "delete_wire":
            wire_id = str(raw.get("wire") or raw.get("id") or "").strip()
            recs, err = _plan_delete_wire(ctx, wire_id, ticket, idx)
            if err:
                plan.errors.append(err)
                continue
            records.extend(recs)
            plan.expected_wire_deletes.append(wire_id)
            plan.operations.append(
                EditOperation(
                    kind=kind,
                    summary=f"删除导线 {wire_id}",
                    page=page_key,
                    region="",
                    data={"wire": wire_id},
                )
            )
            continue

        if kind == "delete_component":
            recs, cid, err = _plan_delete_component(ctx, ir, raw, ticket, idx)
            if err:
                plan.errors.append(err)
                continue
            records.extend(recs)
            plan.expected_component_deletes.append(cid)
            plan.operations.append(
                EditOperation(
                    kind=kind,
                    summary=f"删除器件 {cid}",
                    page=page_key,
                    region="",
                    data={"id": cid, "ref": raw.get("ref")},
                )
            )
            continue

        if kind == "set_attr":
            recs, err = _plan_set_attr(ctx, raw, ticket, idx)
            if err:
                plan.errors.append(err)
                continue
            records.extend(recs)
            plan.operations.append(
                EditOperation(
                    kind=kind,
                    summary=f"改属性 {raw.get('id') or raw.get('component')}"
                            f".{raw.get('key')} → {raw.get('value')!r}",
                    page=page_key,
                    region="",
                    data={"id": raw.get("id") or raw.get("component"),
                          "key": raw.get("key"), "value": raw.get("value")},
                )
            )
            continue

        if kind == "move_component":
            recs, ref, moved_pid, err = _plan_move_component(
                ctx, ir, raw, region_ref, ticket, idx
            )
            if err:
                plan.errors.append(err)
                continue
            records.extend(recs)
            move_key = (
                ref if (ref and ref not in plan.expected_moves)
                else f"{ref}#{moved_pid or idx}"
            )
            plan.expected_moves[move_key] = {
                "ref": ref,
                "id": moved_pid,
                "part_id": str(raw.get("part_id") or ""),
                "x": float(raw.get("x")), "y": float(raw.get("y")),
                "rotation": float(raw.get("rotation") or 0),
                "mirror": bool(raw.get("mirror")),
                "page": page_key,
            }
            plan.operations.append(
                EditOperation(
                    kind=kind,
                    summary=f"移动 {ref} 到 ({float(raw.get('x')):g},{float(raw.get('y')):g}) "
                            f"rot={float(raw.get('rotation') or 0):g}",
                    page=page_key,
                    region=region_ref,
                    data={k: raw.get(k) for k in ("ref", "x", "y", "rotation", "mirror")},
                )
            )
            continue

        if kind == "rotate_component":
            recs, cid, err = _plan_rotate_component(ctx, ir, raw, ticket, idx)
            if err:
                plan.errors.append(err)
                continue
            records.extend(recs)
            plan.expected_rotations[cid] = float(raw.get("rotation") or 0)
            plan.operations.append(
                EditOperation(
                    kind=kind,
                    summary=f"旋转 {raw.get('ref') or cid} 到 {float(raw.get('rotation') or 0):g}°",
                    page=page_key,
                    region="",
                    data={"id": cid, "ref": raw.get("ref"),
                          "rotation": float(raw.get("rotation") or 0)},
                )
            )
            continue

        if not region_ref:
            plan.errors.append(f"operations[{idx}] 缺少 region")
            continue
        region = _resolve_region(regions + pending_regions, region_ref, page_key)
        if region is None:
            plan.errors.append(f"operations[{idx}] 找不到分区：{region_ref!r}")
            continue

        if kind == "remove_region":
            recs, err = _plan_remove_region(ctx, ir, region, raw, ticket, idx)
            if err:
                plan.errors.append(err)
                continue
            records.extend(recs)
            # 同一批里后续 add_region 可以在原位重建同名分区：
            # 从候选集中摘掉已删除的旧框，避免 "同名候选 2 个" 解析失败。
            if region in regions:
                regions.remove(region)
            plan.operations.append(
                EditOperation(
                    kind=kind,
                    summary=f"删除分区框 {region.label or region.id}",
                    page=page_key,
                    region=region.label or region.id,
                    data={"id": region.primitive_id or region.id},
                )
            )
            continue

        if kind == "clear_region":
            recs, parts_gone, ids_gone, wires_gone, skipped, _err = _plan_clear_region(
                ctx, ir, region, raw, ticket, idx
            )
            ticket += len(recs)
            records.extend(recs)
            plan.expected_component_deletes.extend(ids_gone)
            plan.expected_wire_deletes.extend(wires_gone)
            for wid in skipped:
                plan.warnings.append(
                    f"分区 {region.label or region.id}：导线 {wid} 有顶点越界，"
                    "可能是跨区连线，已跳过（请手工确认）"
                )
            plan.operations.append(
                EditOperation(
                    kind=kind,
                    summary=f"清空分区 {region.label or region.id}："
                            f"{len(parts_gone)} 器件、{len(wires_gone)} 线",
                    page=page_key,
                    region=region.label or region.id,
                    data={"parts": parts_gone, "wires": wires_gone,
                          "skipped_wires": skipped},
                )
            )
            cleared_regions.add(region.id)
            continue

        if kind == "add_component":
            # 该分区在这一批里先被 clear_region 清空过 → 分区内同名位号会被清理；
            # 同时支持多单元/多 Bank 芯片跨页或同批放置不同子单元（如 LM324.1/.3、BANK500/BANK501）。
            ref0 = str(raw.get("ref") or "").strip()
            raw = {**raw, "_cleared_regions": set(cleared_regions)}
            if region.id in cleared_regions:
                raw["_region_cleared_before"] = True
            elif ref0:
                old_parts = [p for p in ir.parts
                             if p.ref == ref0 and p.page == page_key and p.is_real]
                if old_parts and all(p.region_id in cleared_regions for p in old_parts):
                    raw["_region_cleared_before"] = True
            _tpl_part, _tpl_ref, _tpl_err = _resolve_add_template(ir, raw)
            if _tpl_err or _tpl_part is None:
                plan.errors.append(f"operations[{idx}] {_tpl_err}")
                continue
            new_part_id = str(_tpl_part.part_id or "")
            eff_ref = ref0 or _tpl_ref
            prev_parts = plan.expected_ref_parts.get(eff_ref, set())
            if ref0 and ref0 in plan.expected_refs:
                # 同一位号再次 add：只允许多单元/多 Bank 器件的不同子单元（同 Device 且引脚不重叠，
                # 兼容 BANK500/BANK501 这类不含 '.' 的命名 Bank 符号）。
                from .chipcheck import is_compatible_multi_unit
                prev_tpls = [
                    p for p in ir.real_parts
                    if p.part_id in prev_parts
                    and ((p.properties or {}).get("Device") == (_tpl_part.properties or {}).get("Device")
                         or p.ref == _tpl_part.ref)
                ]
                by_pid_prev = {p.part_id: p for p in prev_tpls}
                ok_multi, _reason = is_compatible_multi_unit(list(by_pid_prev.values()), _tpl_part)
                if not ok_multi:
                    prefix = new_part_id.rsplit(".", 1)[0] if "." in new_part_id else ""
                    ok_multi = bool(prefix) and all(
                        p != new_part_id and p.rsplit(".", 1)[0] == prefix
                        for p in prev_parts
                    )
                if not ok_multi:
                    plan.errors.append(
                        f"operations[{idx}] 同一批操作里位号重复：{raw.get('ref')}")
                    continue
            recs, ref, err = _plan_add_component(
                project, ctx, ir, raw, region, zbase, ticket, idx, plan
            )
            if err:
                plan.errors.append(err)
                continue
            records.extend(recs)
            if ref not in plan.expected_refs:
                plan.expected_refs.append(ref)
            plan.expected_ref_parts.setdefault(ref, set()).add(new_part_id)
            plan.expected_ref_regions[ref] = region.id
            plan.operations.append(
                EditOperation(
                    kind=kind,
                    summary=f"放置 {ref}（模板 {raw.get('template')}）到 {region.label or region.id}",
                    page=page_key,
                    region=region.label or region.id,
                    data={
                        "ref": ref,
                        "template": raw.get("template"),
                        "value": raw.get("value"),
                        "x": raw.get("x"),
                        "y": raw.get("y"),
                    },
                )
            )
            continue

        if kind == "add_flag":
            recs, net, x, y, err = _plan_add_flag(
                project, ctx, ir, raw, region, zbase, ticket, idx, plan
            )
            if err:
                plan.errors.append(err)
                continue
            records.extend(recs)
            plan.expected_flags.append({"net": net, "x": x, "y": y})
            plan.operations.append(
                EditOperation(
                    kind=kind,
                    summary=f"在 {region.label or region.id} 放电源旗标 {net}",
                    page=page_key,
                    region=region.label or region.id,
                    data={"template": raw.get("template"), "net": net, "x": x, "y": y},
                )
            )
            continue

        if kind == "add_wire":
            recs, net, err = _plan_add_wire(raw, region, zbase, ticket, idx)
            if err:
                plan.errors.append(err)
                continue
            records.extend(recs)
            if net:
                plan.expected_nets.append(net)
            plan.operations.append(
                EditOperation(
                    kind=kind,
                    summary=f"在 {region.label or region.id} 放导线"
                            + (f"（网络 {net}）" if net else ""),
                    page=page_key,
                    region=region.label or region.id,
                    data={"points": raw.get("points"), "net": net},
                )
            )
            continue

        if kind == "add_text":
            rec, err = _plan_add_text(raw, region, zbase, ticket, idx)
            if err:
                plan.errors.append(err)
                continue
            records.append(rec)
            plan.operations.append(
                EditOperation(
                    kind=kind,
                    summary=f"在 {region.label or region.id} 加文字：{raw.get('text')!r}",
                    page=page_key,
                    region=region.label or region.id,
                    data={"text": raw.get("text"), "x": raw.get("x"), "y": raw.get("y")},
                )
            )
            continue

        if kind == "move_component":
            recs, ref, err = _plan_move_component(
                ctx, ir, raw, region, ticket, idx
            )
            if err:
                plan.errors.append(err)
                continue
            records.extend(recs)
            plan.expected_moves[ref] = {
                "x": float(raw.get("x")), "y": float(raw.get("y")),
                "rotation": float(raw.get("rotation") or 0),
                "mirror": bool(raw.get("mirror")),
                "page": region.page,
            }
            plan.operations.append(
                EditOperation(
                    kind=kind,
                    summary=f"移动 {ref} 到 ({float(raw.get('x')):g},{float(raw.get('y')):g}) "
                            f"rot={float(raw.get('rotation') or 0):g}",
                    page=page_key,
                    region=region.label or region.id,
                    data={k: raw.get(k) for k in ("ref", "x", "y", "rotation", "mirror")},
                )
            )
            continue

        plan.errors.append(f"operations[{idx}] 未知操作：{kind!r}")

    plan.records = records
    return plan


def _region_matches(region: Region, ref: str) -> bool:
    return ref in (region.id, region.label)


def _resolve_region(regions: Iterable[Region], ref: str, page: str) -> Region | None:
    candidates = [r for r in regions if r.page == page and _region_matches(r, ref)]
    if len(candidates) == 1:
        return candidates[0]
    return None


def _next_z(ctx: PageContext) -> int:
    z = 0
    for payload in ctx.state.values():
        if isinstance(payload, dict):
            try:
                z = max(z, int(payload.get("zIndex") or 0))
            except (TypeError, ValueError):
                pass
    return z + 1


def _bbox(raw: Any) -> tuple[float, float, float, float] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    xa, xb = sorted((x1, x2))
    ya, yb = sorted((y1, y2))
    if xa == xb or ya == yb:
        return None
    return xa, ya, xb, yb


def _overlap(a: Region, x1: float, y1: float, x2: float, y2: float) -> bool:
    return x1 < a.x2 and x2 > a.x1 and y1 < a.y2 and y2 > a.y1


def _find_free_position(
    regions: list[Region],
    width: float,
    height: float,
    bounds: tuple[float, float, float, float] = PAGE_BOUNDS,
    gap: float = REGION_GAP,
) -> tuple[float, float] | None:
    """按“先向下叠、再向右排”的顺序找一个不重叠的位置。"""
    bx1, by1, bx2, by2 = bounds
    candidates: list[tuple[float, float]] = [(bx1, by1)]
    for region in sorted(regions, key=lambda r: (r.y1, r.x1)):
        candidates.append((region.x1, region.y2 + gap))
        candidates.append((region.x2 + gap, region.y1))
    seen: set[tuple[float, float]] = set()
    for x, y in candidates:
        if (x, y) in seen:
            continue
        seen.add((x, y))
        if x < bx1 or y < by1 or x + width > bx2 or y + height > by2:
            continue
        if any(_overlap(r, x, y, x + width, y + height) for r in regions):
            continue
        return x, y
    return None


def _plan_remove_region(
    ctx: PageContext,
    ir: SchematicIR,
    region: Region,
    raw: dict[str, Any],
    ticket: int,
    idx: int,
) -> tuple[list[str], str | None]:
    """删除一个一级分区框：RECT 本体 + 框内的标签 TEXT。

    为什么需要它：`add_region` 能建但删不掉。实际用起来会卡住两件事——

    * 分区放不下外围子块时要换成更大的框，旧框删不掉就只能重开图页；
    * 反复试布局会在页面上留下一堆空框。

    ``clear_region`` 只清**内容**（器件/导线/旗标）不动框本身，两者互补。

    安全约束：框里还有器件时默认拒绝，要求先 ``clear_region`` 或显式
    ``force``。否则删掉框会让器件失去归属，后续所有按分区的操作都找不到它们。
    """
    pid = region.primitive_id or region.id
    if not pid:
        return [], f"operations[{idx}] 该分区没有 primitive_id，无法删除"

    inside = [p for p in ir.parts
              if p.page == region.page and p.is_real
              and region.contains(p.x, p.y)]
    if inside and not raw.get("force"):
        names = "、".join(sorted(p.ref for p in inside)[:5])
        return [], (f"operations[{idx}] 分区 {region.label or pid} 内还有 "
                    f"{len(inside)} 个器件（{names}…）；先 clear_region 或加 force")

    recs = [delete_line("RECT", ticket, pid)]
    # 标签文字：落在框内、且内容与分区标签一致的 TEXT
    wanted = {t for t in (region.texts or []) if t}
    if region.label:
        wanted.add(region.label)
    for (typ, ident), payload in ctx.state.items():
        if typ != "TEXT" or not isinstance(payload, dict) or not ident:
            continue
        text = str(payload.get("text") or payload.get("value") or "").strip()
        if text and text in wanted:
            recs.append(delete_line("TEXT", ticket, ident))
    return recs, None


def _plan_add_region(
    page: str,
    raw: dict[str, Any],
    existing: list[Region],
    zbase: int,
    ticket: int,
    idx: int,
    plan: EditPlan,
    bounds: tuple[float, float, float, float] = PAGE_BOUNDS,
) -> tuple[Region | None, list[str], int]:
    bbox = _bbox(raw.get("bbox"))
    tier = ""
    if bbox is None:
        if "pins" not in raw and "pinCount" not in raw:
            plan.errors.append(
                f"operations[{idx}] add_region 需要 bbox，或给 pins 让系统按 S/M/L 规划尺寸"
            )
            return None, [], zbase
        try:
            pins = int(raw.get("pins", raw.get("pinCount")))
        except (TypeError, ValueError):
            plan.errors.append(f"operations[{idx}] pins 必须是整数")
            return None, [], zbase
        tier, width, height = region_size_for_pins(pins)
        position = raw.get("position") or raw.get("at")
        if isinstance(position, (list, tuple)) and len(position) == 2:
            try:
                px, py = float(position[0]), float(position[1])
            except (TypeError, ValueError):
                plan.errors.append(f"operations[{idx}] position 必须是 [x,y]")
                return None, [], zbase
        else:
            found = _find_free_position(existing, width, height, bounds=bounds)
            if found is None:
                plan.errors.append(
                    f"operations[{idx}] 当前页放不下 {tier} 分区框（{width:g}×{height:g}）；"
                    f"请用 schpage.py --resize {page} --size A3 --apply --yes 放大当前图页，"
                    f"或用 schpage.py --pins {pins} --size auto 新建更大图页"
                )
                return None, [], zbase
            px, py = found
        bbox = (px, py, px + width, py + height)
    x1, y1, x2, y2 = bbox
    if any(_overlap(r, x1, y1, x2, y2) for r in existing):
        if not raw.get("allow_overlap"):
            plan.errors.append(f"operations[{idx}] 新分区与已有分区重叠；如确需嵌套请加 allow_overlap=true")
            return None, [], zbase
    label = str(raw.get("label") or "").strip()
    rid = new_id(f"{page}:region:{label}:{x1}:{y1}:{x2}:{y2}:{idx}")
    region = Region(id=rid, page=page, x1=x1, y1=y1, x2=x2, y2=y2, label=label)
    payload = {
        "radiusX": 0, "radiusY": 0,
        "dotX1": x1, "dotX2": x2, "dotY1": y2, "dotY2": y1,
        "strokeColor": None, "strokeStyle": None, "fillColor": None,
        "strokeWidth": None, "fillStyle": None, "rotation": 0,
        "text": {"x": 0, "y": 0, "align": None, "zIndex": None, "locked": None,
                 "groupId": None, "fillColor": None, "strikeout": None,
                 "color": None, "rotation": 0},
        "zIndex": zbase,
        "locked": False,
        "yAxisDirection": "up",
    }
    recs = [record_line("RECT", ticket, rid, payload)]
    zbase += 1
    if label:
        recs.append(_text_record(page, ticket, label, x1 + 5, y2 - 5, zbase, idx))
        zbase += 1
    return region, recs, zbase


def _resolve_add_template(ir: SchematicIR, raw: dict[str, Any]
                          ) -> tuple[Any, str, str | None]:
    """解析 add_component 的模板：支持多单元器件按单元挑选。

    ``template`` 写位号（如 U20）；多单元器件同一 ref 有多个 PART，
    用 ``template_part_id``（LM358P8.2）、``subpart``（".2" / "2"）或
    ``unit`` 指定单元。返回 (Part, 规范化模板位号, 错误)。
    """
    template_ref = str(raw.get("template") or "").strip()
    want_part = str(raw.get("template_part_id") or raw.get("subpart")
                    or raw.get("unit") or "").strip()
    candidates = [p for p in ir.parts
                  if p.ref == template_ref and p.is_real]
    if not candidates and template_ref:
        candidates = [p for p in ir.parts if p.part_id == template_ref and p.is_real]
    template = None
    if want_part:
        template = next((p for p in candidates if p.part_id == want_part), None)
        if template is None:
            suffix = want_part.lstrip(".")
            template = next((p for p in candidates
                             if p.part_id.endswith("." + suffix)
                             or p.part_id.split(".")[-1] == suffix), None)
        if template is None:
            return None, template_ref, (
                f"模板 {template_ref!r} 没有单元 {want_part!r}；"
                f"可用：{'、'.join(sorted(p.part_id for p in candidates)) or '无'}"
            )
    else:
        template = candidates[0] if candidates else None
    if template is None or not template.is_real:
        return None, template_ref, f"找不到元件模板：{template_ref!r}"
    return template, (template.ref or template_ref), None


def _plan_add_component(
    project: Project,
    ctx: PageContext,
    ir: SchematicIR,
    raw: dict[str, Any],
    region: Region,
    zbase: int,
    ticket: int,
    idx: int,
    plan: EditPlan,
) -> tuple[list[str], str, str | None]:
    template, template_ref, err = _resolve_add_template(ir, raw)
    if err or template is None:
        return [], "", f"operations[{idx}] {err}"
    if not template.pins:
        return [], "", f"operations[{idx}] 模板 {template_ref} 没有引脚，不能克隆"

    src_ctx = ctx
    if template.page != region.page:
        src_ctx = load_page_context(project, template.page)
        if src_ctx is None:
            return [], "", f"operations[{idx}] 找不到模板所在图页：{template.page}"
        uuids = _component_doc_uuids(src_ctx, template)
        if not uuids:
            return [], "", f"operations[{idx}] 模板 {template_ref} 没有可复制的符号/封装文档"
        plan.doc_imports.append(DocImport(source_page=template.page, uuids=uuids))

    try:
        x = float(raw.get("x"))
        y = float(raw.get("y"))
    except (TypeError, ValueError):
        return [], "", f"operations[{idx}] add_component 需要数值 x/y"
    if not region.contains(x, y):
        return [], "", (
            f"operations[{idx}] 元件锚点 ({x:g},{y:g}) 在分区外"
            f"（不在 {region.label or region.id} 内）"
        )
    rotation = float(raw.get("rotation", template.rotation) or 0)
    mirror = bool(raw.get("mirror", template.mirror))
    value = raw.get("value")
    if value is None:
        value = template.value

    ref = str(raw.get("ref") or "").strip() or _next_ref(ir, template_ref)
    # 同一批操作里先前已有 clear_region 清空的分区内的同名器件会被删除；
    # 若在同板其它页/区仍有同名器件，则按多单元/多 Bank 芯片一致性判据检查：
    # 同 Device/Manufacturer Part、不同 part_id 且引脚互斥 → 合法跨页多单元放置，自动继承 Unique ID。
    cleared_before = bool(raw.get("_region_cleared_before"))
    cleared_set = set(raw.get("_cleared_regions") or ())
    deleted_ids = set(plan.expected_component_deletes) | {
        str(pid) for pid in (raw.get("_replaced_part_ids") or ()) if pid
    }
    from .chipcheck import is_compatible_multi_unit, same_board_parts_by_ref, shared_unique_id_for_ref
    same_board_hits = [
        p for p in same_board_parts_by_ref(ir, ref, target_page=region.page)
        if p.primitive_id not in deleted_ids
        and not (p.page == region.page and (
            (cleared_before and region.contains(p.x, p.y))
            or (p.region_id in cleared_set)
        ))
    ]
    shared_uid = str(raw.get("unique_id") or "").strip()
    if same_board_hits:
        ok_mu, mu_reason = is_compatible_multi_unit(same_board_hits, template)
        if not ok_mu:
            return [], "", f"operations[{idx}] 位号已存在：{ref}（{mu_reason}）"
        inherited_uid = shared_unique_id_for_ref(ir, ref, target_page=region.page)
        if inherited_uid and not shared_uid:
            shared_uid = inherited_uid

    # 所有引脚必须落在目标分区内
    for pin in template.pins:
        dx, dy = _local_offset(template, pin)
        rx, ry = transform_point(dx, dy, 0, 0, rotation, mirror)
        px, py = x + rx, y + ry
        if not region.contains(px, py):
            return [], "", (
                f"operations[{idx}] {ref}.{pin.number} 落在分区外："
                f"({px:g},{py:g}) 不在 {region.label or region.id}"
            )

    component = src_ctx.state.get(("COMPONENT", template.primitive_id))
    if not isinstance(component, dict):
        return [], "", f"operations[{idx}] 找不到模板 COMPONENT 记录"

    new_comp_id = new_id(
        f"{region.page}:{ref}:{template.part_id}:component:{ticket}:{idx}"
    )
    if any(ident == new_comp_id for _typ, ident in ctx.state) and not cleared_before:
        # id 由 page:ref 推导（刻意的：同 seed 同 id，便于重放）。
        # 但若这批里先 clear_region 删掉了同名器件，那个 id 的文件记录已被
        # 置空，重新用同一个 id 写回去正是"重建"该器件，不算冲突。
        return [], "", f"operations[{idx}] 生成 id 冲突：{new_comp_id}"

    comp_payload = dict(component)
    comp_payload["x"] = x
    comp_payload["y"] = y
    comp_payload["rotation"] = rotation
    comp_payload["isMirror"] = mirror
    comp_payload["zIndex"] = zbase
    if "locked" in comp_payload:
        comp_payload["locked"] = False
    recs = [record_line("COMPONENT", ticket, new_comp_id, comp_payload)]

    has_value_attr = False
    has_uid_attr = False
    value_from_name = False     # Name 是 ={Value} 这类模板，Value 才是真值来源
    for (typ, ident), payload in src_ctx.state.items():
        if not isinstance(payload, dict) or payload.get("parentId") != template.primitive_id:
            continue
        child = dict(payload)
        child["parentId"] = new_comp_id
        if child.get("x") is not None and child.get("y") is not None:
            dx, dy = _local_xy(template, float(child["x"]), float(child["y"]))
            rx, ry = transform_point(dx, dy, 0, 0, rotation, mirror)
            child["x"] = x + rx
            child["y"] = y + ry
        key = str(child.get("key") or "")
        if key == "Designator":
            child["value"] = ref
        elif key == "Unique ID":
            child["value"] = shared_uid or new_comp_id[:8]
            has_uid_attr = True
        elif key == "Value":
            child["value"] = value
            has_value_attr = True
        elif key == "Name":
            old = child.get("value")
            if isinstance(old, str) and old.startswith("={"):
                value_from_name = True
            elif isinstance(old, str) and old and value:
                child["value"] = value
        new_child_id = new_id(
            f"{region.page}:{ref}:{template.part_id}:{typ}:{ident}"
        )
        recs.append(record_line(typ, ticket, new_child_id, child))
    if shared_uid and not has_uid_attr:
        recs.append(record_line(
            "ATTR", ticket,
            new_id(f"{region.page}:{ref}:{template.part_id}:ATTR:UniqueID"),
            {
                "x": None, "y": None, "rotation": None,
                "color": None, "fontFamily": None, "fontSize": None,
                "fontWeight": None, "italic": None, "underline": None, "align": None,
                "value": shared_uid, "keyVisible": False, "valueVisible": False,
                "key": "Unique ID", "fillColor": None, "parentId": new_comp_id,
                "zIndex": None, "yAxisDirection": "up",
            },
        ))
    if value not in (None, "") and not has_value_attr and value_from_name:
        # 模板本身没有 Value 属性记录、但 Name 是 ={Value}（按参数取值的电阻电容）：
        # 补一条 Value，否则 add_component 给的 value 会被静默丢弃。
        # 像 LM358P8 这种 Name 直接就是料号的器件不能补——多单元符号里
        # 两个单元的属性集合必须一致，补了一条会触发 EDA DRC INCONPARTATTR。
        base = next((dict(p) for p in src_ctx.state.values()
                     if isinstance(p, dict) and p.get("parentId") == template.primitive_id
                     and p.get("key")), None)
        if base is not None:
            base.update({"parentId": new_comp_id, "key": "Value", "value": value,
                         "keyVisible": False, "valueVisible": True, "x": x, "y": y})
            recs.append(record_line("ATTR", ticket,
                                    new_id(f"{region.page}:{ref}:{template.part_id}:ATTR:Value"), base))
    return recs, ref, None


def _plan_set_attr(ctx, raw: dict[str, Any], ticket: int, idx: int):
    """改已存在对象的一个 ATTR 值：同 id 追加更高 ticket 的记录（覆盖语义）。

    用于“直接改电源旗标的网络名”：旗标的 ``Global Net Name`` / ``Name``。
    ``id`` 是 COMPONENT 记录的 id（旗标无位号，按 id 指定）。
    """
    cid = str(raw.get("id") or raw.get("component") or "").strip()
    key = str(raw.get("key") or "").strip()
    if not cid or not key:
        return [], f"operations[{idx}] set_attr 需要 id（组件 id）与 key"
    hits = [(ident, payload) for (typ, ident), payload in ctx.state.items()
            if typ == "ATTR" and isinstance(payload, dict) and ident
            and payload.get("parentId") == cid and payload.get("key") == key]
    if not hits:
        return [], f"operations[{idx}] 组件 {cid} 上没有属性 {key!r}"
    recs: list[str] = []
    for k, (ident, payload) in enumerate(hits):
        p2 = dict(payload)
        p2["value"] = raw.get("value")
        recs.append(record_line("ATTR", ticket + k, ident, p2))
    return recs, None


def _plan_move_component(
    ctx: PageContext,
    ir: SchematicIR,
    raw: dict[str, Any],
    region_ref: str,
    ticket: int,
    idx: int,
) -> tuple[list[str], str, str, str | None]:
    """把已存在的器件搬到新位姿（追加 COMPONENT 覆盖，同 id 更大 ticket）。

    两件事一起做，缺一不可：

    1. **重写 COMPONENT**（新 x/y/rotation/isMirror）；
    2. **删掉原本接在该器件引脚上的导线**。

    第 2 点不是可选项：器件一走，旧导线的端点还停在旧坐标，成为孤立线段，
    器件的新引脚又正好压在别的线上——L0 会报 `ORPHAN_PART` + `PIN_ON_SEGMENT`，
    而 `PIN_ON_SEGMENT` 是致命规则（导线从中段穿过不算连通），写入会整体回滚。

    Designator / Name 这些 ATTR 带**绝对坐标**，必须跟着变换，
    否则器件动了、文字留在原地。
    """
    ref = str(raw.get("ref") or "").strip()
    want_id = str(raw.get("id") or raw.get("primitive_id") or "").strip()
    want_part = str(raw.get("part_id") or raw.get("template_part_id") or raw.get("unit") or "").strip()
    part = None
    if want_id:
        part = next((p for p in ir.real_parts if p.primitive_id == want_id), None)
    if part is None:
        page_hits = [p for p in ir.real_parts if p.ref == ref and p.page == ctx.page.key]
        if want_part and page_hits:
            part = next((p for p in page_hits if p.part_id == want_part), None)
            if part is None:
                suf = want_part.lstrip(".")
                part = next(
                    (p for p in page_hits
                     if p.part_id.endswith("." + suf) or p.part_id.split(".")[-1] == suf),
                    None,
                )
        if part is None and page_hits:
            part = page_hits[0]
    if part is None:
        part = ir.part_by_ref(ref)
    if part is None or not part.is_real:
        return [], "", "", f"operations[{idx}] 找不到已放置器件 {ref!r}"
    if part.page != ctx.page.key:
        return [], "", "", (
            f"operations[{idx}] {ref} 在 {part.page}，不在目标图页 {ctx.page.key}"
        )
    try:
        x = float(raw.get("x"))
        y = float(raw.get("y"))
    except (TypeError, ValueError):
        return [], "", "", f"operations[{idx}] move_component 需要数值 x/y"
    rotation = float(raw.get("rotation", part.rotation) or 0)
    mirror = bool(raw.get("mirror", part.mirror))

    region = None
    if region_ref:
        region = next((r for r in ir.regions
                       if r.page == ctx.page.key and _region_matches(r, region_ref)), None)
        if region is None:
            return [], "", "", f"operations[{idx}] 找不到分区：{region_ref!r}"
        if not region.contains(x, y):
            return [], "", "", (
                f"operations[{idx}] {ref} 新锚点 ({x:g},{y:g}) 在分区外"
                f"（不在 {region.label or region.id} 内）"
            )
        for pin in part.pins:
            dx, dy = _local_offset(part, pin)
            rx, ry = transform_point(dx, dy, 0, 0, rotation, mirror)
            px, py = x + rx, y + ry
            if not region.contains(px, py):
                return [], "", "", (
                    f"operations[{idx}] 移动后 {ref}.{pin.number} 落在分区外："
                    f"({px:g},{py:g}) 不在 {region.label or region.id}"
                )

    component = ctx.state.get(("COMPONENT", part.primitive_id))
    if not isinstance(component, dict):
        return [], "", "", f"operations[{idx}] 找不到 {ref} 的 COMPONENT 记录"

    comp_payload = dict(component)
    comp_payload["x"] = x
    comp_payload["y"] = y
    comp_payload["rotation"] = rotation
    comp_payload["isMirror"] = mirror
    recs = [record_line("COMPONENT", ticket, part.primitive_id, comp_payload)]

    delta = rotation - float(part.rotation or 0)
    for (typ, ident), payload in ctx.state.items():
        if not isinstance(payload, dict) or payload.get("parentId") != part.primitive_id:
            continue
        if payload.get("x") is None or payload.get("y") is None:
            continue
        # ATTR 的 x/y 是绝对坐标：先逆变换到符号局部，再按新位姿正变换
        lx, ly = _local_xy(part, float(payload["x"]), float(payload["y"]))
        rx, ry = transform_point(lx, ly, 0, 0, rotation, mirror)
        child = dict(payload)
        child["x"] = x + rx
        child["y"] = y + ry
        if child.get("rotation") is not None and abs(delta) > 1e-9:
            child["rotation"] = (float(child["rotation"]) + delta) % 360.0
        recs.append(record_line(typ, ticket, ident, child))

    # 删掉原本接在该器件引脚上的导线（同一次写入里，ticket 递增保证删除生效）
    pin_xy = {(round(p.x, 3), round(p.y, 3)) for p in part.pins}
    for wire in ir.wires:
        if wire.page != ctx.page.key:
            continue
        touched = {(round(vx, 3), round(vy, 3)) for vx, vy in wire.vertices} & pin_xy
        if not touched:
            continue
        ticket += 1
        recs.append(delete_line("WIRE", ticket, wire.id))
        for (typ, ident), payload in ctx.state.items():
            if not isinstance(payload, dict) or not ident:
                continue
            if typ == "LINE" and payload.get("lineGroup") == wire.id:
                ticket += 1
                recs.append(delete_line(typ, ticket, ident))
            elif typ == "ATTR" and payload.get("parentId") == wire.id:
                ticket += 1
                recs.append(delete_line(typ, ticket, ident))
    return recs, ref, part.primitive_id, None


def _plan_rotate_component(
    ctx: PageContext,
    ir: SchematicIR,
    raw: dict[str, Any],
    ticket: int,
    idx: int,
) -> tuple[list[str], str, str | None]:
    """原地旋转一个器件（只改 rotation，不动锚点、不动导线）。

    旗标这类单脚器件旋转不会改变引脚位置，因此不需要删线；用于把 GND /
    电源旗标按连接线方向转正。多脚器件请用 move_component（旋转会改引脚位置）。
    ATTR 的文字坐标与旋转角跟着一起转（旗标的 Name/Symbol 在符号外侧）。
    """
    cid = str(raw.get("id") or raw.get("component") or "").strip()
    ref = str(raw.get("ref") or "").strip()
    target = None
    if cid:
        target = next((p for p in ir.parts if p.primitive_id == cid), None)
    elif ref:
        target = ir.part_by_ref(ref)
    if target is None:
        return [], "", f"operations[{idx}] 找不到要旋转的器件（ref={ref!r} id={cid!r}）"
    if target.page != ctx.page.key:
        return [], "", f"operations[{idx}] {ref or cid} 不在目标图页 {ctx.page.key}"
    if len(target.pins) > 1:
        return [], "", (
            f"operations[{idx}] {target.ref or cid} 有多个引脚，旋转会改引脚位置；"
            "请用 move_component 一起更新位置和导线"
        )
    rotation = float(raw.get("rotation") or 0)
    component = ctx.state.get(("COMPONENT", target.primitive_id))
    if not isinstance(component, dict):
        return [], "", f"operations[{idx}] 找不到 COMPONENT 记录：{target.primitive_id}"
    comp_payload = dict(component)
    old_rot = float(component.get("rotation") or 0)
    comp_payload["rotation"] = rotation
    recs = [record_line("COMPONENT", ticket, target.primitive_id, comp_payload)]

    delta = rotation - old_rot
    ox, oy = target.x, target.y
    for (typ, ident), payload in ctx.state.items():
        if not isinstance(payload, dict) or payload.get("parentId") != target.primitive_id:
            continue
        if payload.get("x") is None or payload.get("y") is None:
            continue
        child = dict(payload)
        dx = float(payload["x"]) - ox
        dy = float(payload["y"]) - oy
        # 绕锚点旋转 delta（与器件旋转同向）
        rad = math.radians(delta)
        c, s = math.cos(rad), math.sin(rad)
        nx, ny = ox + dx * c - dy * s, oy + dx * s + dy * c
        child["x"] = round(nx, 2)
        child["y"] = round(ny, 2)
        if child.get("rotation") is not None:
            child["rotation"] = (float(child["rotation"]) + delta) % 360.0
        recs.append(record_line(typ, ticket, ident, child))
    return recs, target.primitive_id, None


def _plan_delete_wire(
    ctx: PageContext,
    wire_id: str,
    ticket: int,
    idx: int,
) -> tuple[list[str], str | None]:
    """删除一根导线：WIRE 本体 + 它的 LINE 线段 + 挂在它上面的 ATTR。

    IR 只按 WIRE 记录装配导线（LINE 靠 `lineGroup` 归属），所以只删 WIRE 也能
    让导线从网表里消失。但文件里会留下孤立的 LINE / ATTR 垃圾，额定重跑会一直
    累积——一并删除，让日志保持干净。
    """
    if not wire_id:
        return [], f"operations[{idx}] delete_wire 需要 wire id"
    wire = ctx.state.get(("WIRE", wire_id))
    if not isinstance(wire, dict):
        return [], f"operations[{idx}] 找不到导线 {wire_id!r}"

    recs = [delete_line("WIRE", ticket, wire_id)]
    for (typ, ident), payload in ctx.state.items():
        if not isinstance(payload, dict) or not ident:
            continue
        if typ == "LINE" and payload.get("lineGroup") == wire_id:
            recs.append(delete_line(typ, ticket, ident))
        elif typ == "ATTR" and payload.get("parentId") == wire_id:
            recs.append(delete_line(typ, ticket, ident))
    return recs, None


def _plan_clear_region(
    ctx: PageContext,
    ir: SchematicIR,
    region: Region,
    raw: dict[str, Any],
    ticket: int,
    idx: int,
) -> tuple[list[str], list[str], list[str], list[str], list[str], str | None]:
    """清空一个一级分区：删掉区内全部器件、导线、旗标。

    这是 ``template`` 模式**分区级重建**的前置步骤。没有它只能整页重建：
    `add_component` 遇到同页同名器件会报「位号重复」，而手工列 ref 删除
    漏一个就前功尽弃（实测漏了 C301 就直接失败）。

    删除判据：

    * **器件**：锚点在分区内。真实器件需要 ``force`` 语义，这里内部代劳
      （既然明确要求清空这个分区，就是授权删除区内的东西）。
    * **导线**：**全部顶点**都在分区内才删。只要有一个顶点越界就跳过并记 warning
      ——那条线连着区外的电路，删了会把隔壁弄断。
    * **旗标**：锚点在分区内即删（旗标只承载网名，布线器会按新位置重放）。

    ``keep_refs`` 可以点名保护某些位号（例如重建完要复用的模板实例）。
    """
    keep = {str(r) for r in (raw.get("keep_refs") or [])}
    recs: list[str] = []
    dropped_parts: list[str] = []
    dropped_ids: list[str] = []
    dropped_wires: list[str] = []
    skipped_wires: list[str] = []

    def in_region(x: float, y: float) -> bool:
        return region.contains(x, y)

    # ---- 导线：全顶点在区内才动
    for wire in ir.wires:
        if wire.page != ctx.page.key:
            continue
        if not all(in_region(vx, vy) for vx, vy in wire.vertices):
            if any(in_region(vx, vy) for vx, vy in wire.vertices):
                skipped_wires.append(wire.id)
            continue
        wire_recs, err = _plan_delete_wire(ctx, wire.id, ticket, idx)
        if err:
            continue
        ticket += len(wire_recs)
        recs.extend(wire_recs)
        dropped_wires.append(wire.id)

    # ---- 器件与旗标
    for part in list(ir.parts):
        if part.page != ctx.page.key:
            continue
        if not part.is_real and not part.is_flag:
            continue          # 图框/图页符号不动
        if not in_region(part.x, part.y):
            continue
        if part.ref and part.ref in keep:
            continue
        # 多单元器件（如 U21 = LM358P8.1/.2）的各单元共享位号，但 primitive_id 不同。
        # 按 ref 删会永远命中 ir.part_by_ref() 的第一个单元，留下其余单元悬空；
        # 所以优先按 primitive_id 定位，ref 只作没有 id 时的兜底。
        target = ({"id": part.primitive_id} if part.primitive_id
                  else {"ref": part.ref})
        target["force"] = True
        part_recs, cid, err = _plan_delete_component(ctx, ir, target, ticket, idx)
        if err or not cid:
            continue
        ticket += len(part_recs)
        recs.extend(part_recs)
        dropped_parts.append(part.ref or cid)
        dropped_ids.append(cid)

    return recs, dropped_parts, dropped_ids, dropped_wires, skipped_wires, None


def _plan_delete_component(
    ctx: PageContext,
    ir: SchematicIR,
    raw: dict[str, Any],
    ticket: int,
    idx: int,
) -> tuple[list[str], str, str | None]:
    """删除一个器件（或电源旗标）：COMPONENT + 它的全部 ATTR 子记录。

    主要用途是 ``existing`` 模式清理**旧电源旗标**：器件重排后，按旧坐标放的
    旗标会变成一堆孤立符号浮在空白处。旗标只承载网名，删掉后布线器会重新放。

    只允许删**旗标**和显式指定 ``ref`` 的器件——无条件删器件太危险，
    必须写清楚删谁。
    """
    ref = str(raw.get("ref") or "").strip()
    cid = str(raw.get("id") or raw.get("component") or "").strip()

    target = None
    if cid:
        target = next((p for p in ir.parts if p.primitive_id == cid), None)
    elif ref:
        target = ir.part_by_ref(ref)
    if target is None:
        return [], "", f"operations[{idx}] 找不到要删除的器件（ref={ref!r} id={cid!r}）"
    if target.page != ctx.page.key:
        return [], "", f"operations[{idx}] {ref or cid} 不在目标图页 {ctx.page.key}"
    if not target.is_flag and not raw.get("force"):
        return [], "", (
            f"operations[{idx}] {target.ref} 是真器件，删除需要显式 force: true；"
            "只有电源旗标能默认删除"
        )

    component = ctx.state.get(("COMPONENT", target.primitive_id))
    if not isinstance(component, dict):
        return [], "", f"operations[{idx}] 找不到 COMPONENT 记录：{target.primitive_id}"

    recs = [delete_line("COMPONENT", ticket, target.primitive_id)]
    for (typ, ident), payload in ctx.state.items():
        if not isinstance(payload, dict) or not ident:
            continue
        par = str(payload.get("parentId") or "")
        # 器件自身的属性（parentId == 器件 id）以及**针脚级属性**
        # （parentId == "<器件 id>-<针脚本地 id>"：Pin Name / Pin Number /
        #  NO_CONNECT（未用脚的 X 标记）…）。漏掉针脚级属性，删器件后 EDA 里
        # 会留下孤立的针脚文字 / X 标记——IR 不建模它们，体检也发现不了。
        if typ == "ATTR" and (par == target.primitive_id
                              or par.startswith(f"{target.primitive_id}-")):
            ticket += 1
            recs.append(delete_line(typ, ticket, ident))
    return recs, target.primitive_id, None


def _local_xy(part, x: float, y: float) -> tuple[float, float]:
    dx, dy = x - part.x, y - part.y
    if part.mirror:
        dx = -dx
    rad = math.radians(-(part.rotation or 0))
    cos_r, sin_r = math.cos(rad), math.sin(rad)
    lx = dx * cos_r - dy * sin_r
    ly = dx * sin_r + dy * cos_r
    return lx, ly


def _local_offset(part, pin) -> tuple[float, float]:
    """引脚在符号局部坐标里的偏移（未旋转、未镜像）。

    **优先用符号定义的原始坐标**（`Pin.local_x/local_y`）。从绝对坐标反推会带上
    页面坐标 `_round` 归格的 0.3 误差，足以让移动后的引脚落在导线中段、
    触发 `L0.PIN_ON_SEGMENT` 整页回滚。
    """
    lx0 = getattr(pin, "local_x", None)
    ly0 = getattr(pin, "local_y", None)
    if lx0 is not None and ly0 is not None:
        return lx0, ly0
    return _local_xy(part, pin.x, pin.y)


def _component_doc_uuids(ctx: PageContext, template) -> list[str]:
    """找出元件引用的 SYMBOL / DEVICE / FOOTPRINT 子文档。"""
    comp = ctx.state.get(("COMPONENT", template.primitive_id))
    if not isinstance(comp, dict):
        return []
    children = [
        payload for (typ, _ident), payload in ctx.state.items()
        if typ == "ATTR" and isinstance(payload, dict)
        and payload.get("parentId") == template.primitive_id
    ]
    by_key = {str(p.get("key") or ""): p.get("value") for p in children}
    symbol = str(by_key.get("Symbol") or "")
    device = str(by_key.get("Device") or "")
    footprint = str(by_key.get("Footprint") or "")
    if not device:
        raw = (comp.get("attrs") or {}).get("DeviceName")
        if isinstance(raw, str):
            try:
                device = str((json.loads(raw) or {}).get("uuid") or "")
            except json.JSONDecodeError:
                device = ""
    if device and not footprint:
        dev_block = next((b for b in ctx.blocks if b.uuid == device), None)
        if dev_block is not None:
            meta = dev_block.state().get(("META", "META"))
            if isinstance(meta, dict):
                footprint = str((meta.get("attributes") or {}).get("Footprint") or "")
    if not symbol and template.part_id:
        # 通用符号（如 CapAcitance.1 / 电阻.1）没有 Symbol 属性，靠 partId 兜底：
        # 找源页里 PART/PIN 的 partId 与模板相同的 SYMBOL 文档——克隆到别的页
        # 时必须把它一起导入，否则新页上的器件没有引脚定义（IR 里 pins 为空）。
        for b in ctx.blocks:
            if b.doc_type != "SYMBOL" or not b.uuid:
                continue
            st = b.state()
            if any(isinstance(v, dict) and v.get("partId") == template.part_id
                   for (typ, _ident), v in st.items() if typ in ("PIN", "PART")):
                symbol = b.uuid
                break
    return [x for x in (symbol, device, footprint) if x]


def _next_ref(ir: SchematicIR, template_ref: str) -> str:
    prefix = "".join(ch for ch in template_ref if ch.isalpha()) or "U"
    nums = []
    for p in ir.real_parts:
        if p.ref.startswith(prefix):
            tail = p.ref[len(prefix):]
            if tail.isdigit():
                nums.append(int(tail))
    return f"{prefix}{max(nums, default=0) + 1}"


def _flag_std_base(net: str) -> float:
    """标准电源/接地旗标在 rotation=0 时的原生延伸方向（地朝下 270°、电源朝上 90°）。"""
    return 270.0 if is_gnd(net) else 90.0


def _flag_base_angle(flag_part) -> float | None:
    """读取旗标符号文档里引脚的原生旋转角（0=+X, 90=+Y, 180=-X, 270=-Y）。"""
    pins = getattr(flag_part, "pins", None) or []
    if pins and getattr(pins[0], "rotation", None) is not None:
        return float(pins[0].rotation) % 360.0
    return None


def _plan_add_flag(
    project: Project,
    ctx: PageContext,
    ir: SchematicIR,
    raw: dict[str, Any],
    region: Region,
    zbase: int,
    ticket: int,
    idx: int,
    plan: EditPlan,
) -> tuple[list[str], str, float, float, str | None]:
    """克隆一个电源旗标（3V3 / GND / +12V / +24V 等），放到目标分区。

    若工程里暂无同名旗标，但目标网属于标准电源轨或地轨（``is_synthesizable_flag_net``），
    则自动克隆同极性电源/地旗标符号（如复用 ``Power-5V`` 克隆 ``+12V``/``+24V``），
    并显式写入 ``Name`` 与 ``Global Net Name`` 实例属性——与嘉立创 EDA 手工修改电源符号一致。
    """
    from .patterns import is_gnd as _is_gnd_net, is_synthesizable_flag_net

    template_name = str(raw.get("template") or raw.get("net") or "").strip()
    if not template_name:
        return [], "", 0.0, 0.0, f"operations[{idx}] add_flag 需要 template 或 net"
    flags = [f for f in ir.flags if f.value == template_name]
    synthesized = False
    if not flags and is_synthesizable_flag_net(template_name):
        want_gnd = _is_gnd_net(template_name)
        flags = [f for f in ir.flags if _is_gnd_net(f.value) == want_gnd]
        synthesized = bool(flags)
    if not flags:
        return [], "", 0.0, 0.0, (
            f"operations[{idx}] 工程里没有 {template_name!r} 的电源旗标符号。"
            "电源符号的网名固定在器件文档里、无法复用；"
            f"若 {template_name!r} 并非电源网，请改用网名标签"
            "（避开 VCC/VDD/GND/VREF 等字样）"
        )
    net_hint = str(raw.get("net") or template_name).strip()
    std_base = _flag_std_base(net_hint)
    target_board = region.page.split("/", 1)[0]

    def _tmpl_rank(f) -> tuple[int, int, int, int]:
        base = _flag_base_angle(f)
        non_std = 0 if (base is None or abs((base - std_base) % 360.0) < 1e-6) else 1
        same_page = 0 if f.page == region.page else 1
        same_board = 0 if f.page.split("/", 1)[0] == target_board else 1
        # 合成电源旗标时优先选标准 +5V/+3V3/GND 符号
        pref_val = 0 if str(f.value or "").upper() in ("+5V", "+3V3", "GND") else 1
        return (non_std, same_page, same_board, pref_val)

    template = min(flags, key=_tmpl_rank)
    try:
        x = float(raw.get("x"))
        y = float(raw.get("y"))
    except (TypeError, ValueError):
        return [], "", 0.0, 0.0, f"operations[{idx}] add_flag 需要数值 x/y"
    if not region.contains(x, y):
        return [], "", 0.0, 0.0, (
            f"operations[{idx}] 旗标位置 ({x:g},{y:g}) 在分区外"
        )
    net = str(raw.get("net") or template.value).strip()
    src_ctx = ctx
    if template.page != region.page:
        src_ctx = load_page_context(project, template.page)
        if src_ctx is None:
            return [], "", 0.0, 0.0, f"operations[{idx}] 找不到旗标所在图页：{template.page}"
        uuids = _component_doc_uuids(src_ctx, template)
        if uuids:
            plan.doc_imports.append(DocImport(source_page=template.page, uuids=uuids))
    component = src_ctx.state.get(("COMPONENT", template.primitive_id))
    if not isinstance(component, dict):
        return [], "", 0.0, 0.0, f"operations[{idx}] 找不到旗标 COMPONENT 记录"

    # 同样带票号：否则重建时同位置的旗标会复用上一版被删旗标的 id，
    # 写后校验"被删旗标必须消失"就会误报（实测 P1）。
    new_comp_id = new_id(f"{region.page}:flag:{net}:{x}:{y}:{idx}:{ticket}")
    comp_payload = dict(component)
    comp_payload["x"] = x
    comp_payload["y"] = y
    base_angle = _flag_base_angle(template)
    if raw.get("rotation") is not None:
        std_rot = float(raw.get("rotation") or 0) % 360.0
        if base_angle is not None:
            actual_rot = (std_rot + std_base - base_angle) % 360.0
        else:
            actual_rot = std_rot
        actual_mirror = bool(raw.get("mirror", False))
    else:
        actual_rot = float(template.rotation or 0) % 360.0
        actual_mirror = bool(raw.get("mirror", template.mirror))
    comp_payload["rotation"] = actual_rot
    comp_payload["isMirror"] = actual_mirror
    comp_payload["zIndex"] = zbase
    recs = [record_line("COMPONENT", ticket, new_comp_id, comp_payload)]

    eff_base = base_angle if base_angle is not None else std_base
    target_dir = (eff_base + actual_rot) % 360.0
    wrote_global_net = False
    name_attr_xy: tuple[float, float] | None = None
    for (typ, ident), payload in src_ctx.state.items():
        if not isinstance(payload, dict) or payload.get("parentId") != template.primitive_id:
            continue
        child = dict(payload)
        child["parentId"] = new_comp_id
        key = str(child.get("key") or "")
        if child.get("x") is not None and child.get("y") is not None:
            dx, dy = _local_xy(template, float(child["x"]), float(child["y"]))
            rx, ry = transform_point(dx, dy, 0, 0, actual_rot, actual_mirror)
            child["x"] = x + rx
            child["y"] = y + ry
        if child.get("rotation") is not None and key in ("Name", "Global Net Name"):
            if abs(target_dir - 90.0) < 1e-6 or abs(target_dir - 270.0) < 1e-6:
                child["rotation"] = 0
            else:
                delta = actual_rot - float(template.rotation or 0)
                child["rotation"] = int(round((float(child["rotation"]) + delta) % 180.0)) % 180
        if key in ("Name", "Global Net Name"):
            child["value"] = net
            if key == "Name" and child.get("x") is not None and child.get("y") is not None:
                name_attr_xy = (float(child["x"]), float(child["y"]))
            if key == "Global Net Name":
                wrote_global_net = True
        elif key == "Unique ID":
            child["value"] = new_comp_id[:8]
        recs.append(record_line(typ, ticket, new_id(f"{new_comp_id}:{typ}:{ident}"), child))
    # 若原模板实例未携带 Global Net Name 属性（部分工程模板仅挂在 DEVICE 属性上），
    # 合成新电压轨旗标时必须显式补一条 Global Net Name 实例 ATTR，确保 EDA 与 IR 都识别为新网名。
    if (synthesized or net != template.value) and not wrote_global_net:
        gx, gy = name_attr_xy if name_attr_xy is not None else (x, y)
        recs.append(record_line(
            "ATTR",
            ticket,
            new_id(f"{new_comp_id}:ATTR:global_net"),
            {
                "x": gx, "y": gy, "rotation": 0,
                "color": None, "fontFamily": None, "fontSize": None,
                "fontWeight": None, "italic": None, "underline": None, "align": "CENTER_BOTTOM",
                "value": net, "keyVisible": False, "valueVisible": False,
                "key": "Global Net Name", "fillColor": None, "parentId": new_comp_id,
                "zIndex": zbase + 1, "yAxisDirection": "up",
            },
        ))
    return recs, net, x, y, None


def _plan_add_wire(
    raw: dict[str, Any],
    region: Region,
    zbase: int,
    ticket: int,
    idx: int,
) -> tuple[list[str], str, str | None]:
    points_raw = raw.get("points")
    if not isinstance(points_raw, list) or len(points_raw) < 2:
        return [], "", f"operations[{idx}] add_wire 需要至少两个点"
    points: list[tuple[float, float]] = []
    for p in points_raw:
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            return [], "", f"operations[{idx}] 导线点必须是 [x,y]"
        try:
            x, y = float(p[0]), float(p[1])
        except (TypeError, ValueError):
            return [], "", f"operations[{idx}] 导线点必须是数值"
        if not region.contains(x, y):
            return [], "", f"operations[{idx}] 导线点 ({x:g},{y:g}) 在分区外"
        points.append((x, y))
    for a, b in zip(points, points[1:]):
        if a[0] != b[0] and a[1] != b[1]:
            return [], "", f"operations[{idx}] 导线线段必须水平或垂直：{a} -> {b}"

    net = str(raw.get("net") or "").strip()
    # 种子带上**票号**：line-log 的 ticket 每写一次就增长，于是同一几何的导线
    # 在两次写入之间拿到不同 id。否则重建时新导线会复用上一版被删导线的 id，
    # 写后校验"被删导线必须消失"就会误报（实测 P1：一条 20 单位短线）。
    wire_id = new_id(f"{region.page}:wire:{ticket}:{idx}:{points}")
    recs = [
        record_line("WIRE", ticket, wire_id, {"zIndex": zbase}),
    ]
    for a, b in zip(points, points[1:]):
        line_id = new_id(f"{wire_id}:line:{a}:{b}")
        recs.append(
            record_line(
                "LINE", ticket, line_id,
                {
                    "fillColor": None, "fillStyle": None,
                    "strokeColor": None, "strokeStyle": None, "strokeWidth": None,
                    "startX": a[0], "startY": a[1], "endX": b[0], "endY": b[1],
                    "lineGroup": wire_id, "yAxisDirection": "up",
                },
            )
        )
    if net:
        # 扇出 stub（单脚端口 / 网名标签）：points[0] 为引脚端、points[1] 为外伸端。
        # 使用立创 EDA 原生对齐枚举让网名远离引脚向外生长，避免芯片左侧引脚的网名向右压住芯片本体。
        p0, p1 = points[0], points[1]
        if raw.get("stub") and len(points) == 2:
            dx_w, dy_w = p1[0] - p0[0], p1[1] - p0[1]
            if abs(dx_w) >= abs(dy_w):
                off = min(4.0, abs(dx_w) * 0.4)
                if dx_w < 0:
                    tx, ty, trot, talign = p0[0] - off, p0[1], 0, "RIGHT_BOTTOM"
                else:
                    tx, ty, trot, talign = p0[0] + off, p0[1], 0, "LEFT_BOTTOM"
            else:
                off = min(4.0, abs(dy_w) * 0.4)
                if dy_w > 0:
                    tx, ty, trot, talign = p0[0], p0[1] + off, 90, "LEFT_BOTTOM"
                else:
                    tx, ty, trot, talign = p0[0], p0[1] - off, 90, "RIGHT_BOTTOM"
        else:
            # 普通直连导线：挑最长段（优先水平段）中点居中标注
            best_seg = max(
                zip(points, points[1:]),
                key=lambda s: (
                    1 if abs(s[0][1] - s[1][1]) < 1e-6 else 0,
                    abs(s[1][0] - s[0][0]) + abs(s[1][1] - s[0][1]),
                ),
            )
            sa, sb = best_seg
            tx = (sa[0] + sb[0]) / 2.0
            ty = (sa[1] + sb[1]) / 2.0
            trot = 0 if abs(sa[1] - sb[1]) < 1e-6 else 90
            talign = "CENTER_BOTTOM"
        recs.append(
            record_line(
                "ATTR", ticket, new_id(f"{wire_id}:net"),
                {
                    "x": tx, "y": ty, "rotation": trot,
                    "color": None, "fontFamily": None, "fontSize": None,
                    "fontWeight": None, "italic": None, "underline": None, "align": talign,
                    "value": net, "keyVisible": False, "valueVisible": True,
                    "key": "NET", "fillColor": None, "parentId": wire_id,
                    "zIndex": 3, "yAxisDirection": "up",
                },
            )
        )
    recs.append(
        record_line(
            "ATTR", ticket, new_id(f"{wire_id}:relevance"),
            {
                "x": None, "y": None, "rotation": None,
                "color": None, "fontFamily": None, "fontSize": None,
                "fontWeight": None, "italic": None, "underline": None, "align": None,
                "value": "[]", "keyVisible": None, "valueVisible": None,
                "key": "Relevance", "fillColor": None, "parentId": wire_id,
                "zIndex": 2, "yAxisDirection": "up",
            },
        )
    )
    return recs, net, None


def _plan_add_text(
    raw: dict[str, Any],
    region: Region,
    zbase: int,
    ticket: int,
    idx: int,
) -> tuple[str, str | None]:
    text = str(raw.get("text") or "").strip()
    if not text:
        return "", f"operations[{idx}] add_text 需要 text"
    try:
        x = float(raw.get("x"))
        y = float(raw.get("y"))
    except (TypeError, ValueError):
        return "", f"operations[{idx}] add_text 需要数值 x/y"
    if not region.contains(x, y):
        return "", f"operations[{idx}] 文字位置 ({x:g},{y:g}) 在分区外"
    return _text_record(region.page, ticket, text, x, y, zbase, idx), None


def _text_record(
    page: str, ticket: int, text: str, x: float, y: float, zbase: int, idx: int
) -> str:
    tid = new_id(f"{page}:text:{idx}:{text}:{x}:{y}")
    return record_line(
        "TEXT", ticket, tid,
        {
            "x": x, "y": y, "rotation": 0, "color": None,
            "fontFamily": None, "fontSize": 14, "fontWeight": False,
            "italic": False, "underline": False, "strikeout": None,
            "align": "LEFT_BOTTOM", "value": text, "fillColor": None,
            "zIndex": zbase, "locked": False, "yAxisDirection": "up",
        },
    )


# ---------------------------------------------------------------------------
# 应用与验证
# ---------------------------------------------------------------------------


def _rebuilt_ids(plan: EditPlan, after_ir, rebuilt_refs: set[str]) -> set[str]:
    """本批里被删掉、又用同一位号重建的器件 id。

    `rebuild` 模式先 `clear_region` 删掉分区内全部器件，再按新布局 add 回来。
    器件的 id 由 `page:ref` 推导，所以重建出来的 id 和删掉的完全一样 ——
    写后校验里"必须消失"的断言会误判。这里把这部分 id 摘出来放行。
    """
    return {p.primitive_id for p in after_ir.parts if p.ref in rebuilt_refs}


def apply_edits(project: Project, plan: EditPlan, cards_dir: str, bom_mode: str = "hand",
                keep_on_error: bool = False) -> EditResult:
    result = EditResult(ok=False)
    if not plan.ok:
        result.error = "计划存在错误，拒绝写入"
        return result
    if not plan.records:
        result.error = "没有可写入的记录"
        return result

    page = next((p for p in project.pages if p.key == plan.page), None)
    if page is None:
        result.error = f"找不到图页：{plan.page}"
        return result
    page_path = page.path

    before_issues, _ir, _nl = check_project(project, cards_dir, bom_mode)
    before_sigs = {_issue_sig(i) for i in before_issues}

    backup = ""
    try:
        for imp in plan.doc_imports:
            doc_backup = import_document_blocks(
                project, plan.page, imp.source_page, imp.uuids
            )
            if doc_backup and not backup:
                backup = doc_backup
        page_backup = append_page_lines(
            project, plan.page, plan.records, make_backup=not bool(backup)
        )
        if page_backup and not backup:
            backup = page_backup
        result.backup = backup
        after_project = Project.open(project.path)
        # 多板工程：传入的若是按板/按页收窄的 Project（只看部分页），写后复验也必须
        # 在同一个页面范围内做——否则别的板的既有问题会被当成“新增”触发回滚。
        if len(after_project.pages) != len(project.pages):
            keep = [p.key for p in project.pages]
            after_project = after_project.restrict(pages=keep)
        after_ir = build_ir(after_project)
        after_nl = solve(after_ir)
        after_issues, _ir2, _nl2 = check_project(after_project, cards_dir, bom_mode)

        # 1) 新增器件（含跨页多单元的精确 part_id）必须出现在目标图页
        for ref in plan.expected_refs:
            expected_pids = plan.expected_ref_parts.get(ref) or set()
            page_matches = [
                p for p in after_ir.real_parts
                if p.ref == ref and p.page == plan.page
            ]
            if not page_matches:
                raise RuntimeError(f"新增器件未出现在 {plan.page}：{ref}")
            for pid in expected_pids:
                if pid and not any(p.part_id == pid for p in page_matches):
                    raise RuntimeError(f"新增多单元器件未出现：{ref}（{pid}）")
        # 2) 新增分区必须存在
        for rid in plan.expected_region_ids:
            if not any(r.id == rid for r in after_ir.regions):
                raise RuntimeError(f"新增分区未出现：{rid}")
        # 3) 新增器件必须落在目标图页的指定分区（跨页多单元只校验目标页上的新增单元）
        for ref, rid in plan.expected_ref_regions.items():
            expected_pids = plan.expected_ref_parts.get(ref) or set()
            target = next((r for r in after_ir.regions if r.id == rid), None)
            cands = [
                p for p in after_ir.real_parts
                if p.ref == ref and p.page == plan.page
                and (not expected_pids or p.part_id in expected_pids)
            ]
            if not cands:
                raise RuntimeError(f"新增器件未出现：{ref}")
            for part in cands:
                if part.region_id == rid:
                    continue
                if target is not None and target.contains(part.x, part.y):
                    continue
                raise RuntimeError(f"{ref}（{part.part_id}）未归入目标分区 {rid}")
        # 4) 新增电源旗标必须存在
        for flag in plan.expected_flags:
            if not any(
                f.is_flag and f.value == flag["net"]
                and f.x == flag["x"] and f.y == flag["y"]
                for f in after_ir.flags
            ):
                raise RuntimeError(f"新增电源旗标未出现：{flag['net']} @ ({flag['x']},{flag['y']})")
        # 5) 被移动器件必须真的到了新位姿（按 primitive_id / (page, ref, part_id) 精准定位）
        for mkey, want in plan.expected_moves.items():
            m_ref = str(want.get("ref") or mkey)
            m_id = str(want.get("id") or "")
            m_pid = str(want.get("part_id") or "")
            m_page = str(want.get("page") or plan.page)
            part = None
            if m_id:
                part = next((p for p in after_ir.real_parts if p.primitive_id == m_id), None)
            if part is None:
                cands = [p for p in after_ir.real_parts if p.ref == m_ref and p.page == m_page]
                if m_pid and cands:
                    part = next((p for p in cands if p.part_id == m_pid), None)
                if part is None and cands:
                    part = cands[0]
            if part is None:
                part = after_ir.part_by_ref(m_ref)
            if part is None:
                raise RuntimeError(f"移动后器件消失：{m_ref}")
            if (abs(part.x - want["x"]) > 0.01 or abs(part.y - want["y"]) > 0.01
                    or abs((part.rotation or 0) - want["rotation"]) > 0.01
                    or bool(part.mirror) != bool(want["mirror"])):
                raise RuntimeError(
                    f"{m_ref} 未移动到目标位姿：实际 ({part.x:g},{part.y:g}) "
                    f"rot={part.rotation:g}，期望 ({want['x']:g},{want['y']:g}) "
                    f"rot={want['rotation']:g}"
                )
        # 5c) 跨页/同页多单元芯片一致性校验：确认同位号多单元仍属同一物理芯片且引脚无冲突
        from .chipcheck import check_chip_identity
        touched_refs = set(plan.expected_refs) | {
            str(w.get("ref") or k) for k, w in plan.expected_moves.items()
        }
        page_board = next((p.board for p in after_project.pages if p.key == plan.page), "")
        for tref in sorted(touched_refs):
            id_probs = check_chip_identity(after_project, board=(page_board or None), ref=tref)
            if id_probs:
                raise RuntimeError(f"多单元芯片一致性校验失败：{'；'.join(id_probs)}")
        # 5b) 原地旋转的器件（旗标）必须到了目标角度
        for cid, want_rot in plan.expected_rotations.items():
            part = next((p for p in after_ir.parts if p.primitive_id == cid), None)
            if part is None:
                raise RuntimeError(f"旋转后器件消失：{cid}")
            if abs((part.rotation or 0) - want_rot) > 0.01:
                raise RuntimeError(
                    f"{part.ref or cid} 未旋转到 {want_rot:g}°：实际 {part.rotation:g}°")
        # 6) 被删除导线必须从 IR 里消失
        surviving = {w.id for w in after_ir.wires}
        for wire_id in plan.expected_wire_deletes:
            if wire_id in surviving:
                raise RuntimeError(f"导线未删除：{wire_id}")
        # 7) 被删除器件/旗标必须从 IR 里消失
        #
        # 例外：本批里**重建**的位号会以同一个 id 重新出现（id 由 page:ref 推导）。
        # 那不算"没删掉"，而是"删了又建"。用 expected_refs 区分这两者。
        rebuilt = set(plan.expected_refs)
        surviving_parts = {p.primitive_id for p in after_ir.parts}
        surviving_refs = {p.ref for p in after_ir.parts}
        for cid in plan.expected_component_deletes:
            if cid in surviving_parts and cid not in _rebuilt_ids(
                    plan, after_ir, rebuilt):
                raise RuntimeError(f"器件未删除：{cid}")
        # 指定网络不强制存在：设计过程中可以先放一段带网名的导线，稍后再接引脚。
        # 如果网名真的没生效，报告里的 UNNAMED_NET / SINGLE_PIN_NET 会提示。

        new_issues = [
            i for i in after_issues if _issue_sig(i) not in before_sigs
        ]
        result.new_issues = [f"{i.severity.upper()} {i.rule}: {i.message}" for i in new_issues]
        fatal = [i for i in new_issues if i.rule in FATAL_NEW_RULES]
        result.fatal = [f"{i.rule}: {i.message}" for i in fatal]
        if fatal:
            raise RuntimeError("编辑后出现结构性错误")
        result.ok = True
        return result
    except Exception as exc:
        result.error = str(exc)
        if backup and os.path.exists(backup) and not keep_on_error:
            shutil.copy2(backup, page_path)
        return result


def _issue_sig(issue: Issue) -> tuple[str, str, str, str]:
    subject = issue.subject or {}
    return (
        issue.rule,
        str(subject.get("ref") or ""),
        str(subject.get("pin") or ""),
        str((issue.evidence or {}).get("net") or ""),
    )
