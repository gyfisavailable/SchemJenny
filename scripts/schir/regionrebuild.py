"""一级分区「重建」标准步骤：自动找更宽松的位置；本页放不下就自动新建图页。

背景：`schreplace` 原地重建时分区尺寸往往卡得很紧，布局挤。这里的做法：

1. 取该分区里的真实器件（refs）与模块接口契约；
2. 估算所需面积：按引脚总数分档（`region_size_for_pins`）再乘宽松系数
   （默认 1.5），且不小于原分区尺寸；
3. 在当前图页找一块**不与其他分区/器件/导线重叠**、尺寸够大的空位；
   找不到就自动新建一张图页（同原理图/同板），建同名分区；
4. 用现有设计管线（`modreplace.replace_module`，`target_page` + `area`）把
   该分区重建过去（自动生成 spec：同 ref 模板 + 端口网名 + 内部无名网临时名）；
5. 成功后删除旧分区框。

CLI: ``python scripts/schrebuild.py <工程> --page P1 --region <标签> [--apply --yes]``
"""

from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass, field
from typing import Any

from . import build_ir
from .autopart import InferredPartition, _part_box
from .conn import solve
from .edit import apply_edits, plan_edits
from .ir import Region, page_canvas_for_size, recommend_page_size, region_size_for_pins
from .modinterf import ModuleInterface, module_interfaces
from .modreplace import replace_module
from .project import Project
from .writer import create_page, load_page_context

#: 面积宽松系数：need = tier_size * ROOMY_SCALE（且不小于原分区尺寸）
ROOMY_SCALE = 1.5
#: 分区框内留给设计用 area 的内缩
AREA_INSET = 20.0


@dataclass
class RebuildPlan:
    ok: bool = False
    page: str = ""
    region: str = ""
    refs: list[str] = field(default_factory=list)
    before: ModuleInterface | None = None
    need: tuple[float, float] | None = None
    target_page: str = ""
    new_page: bool = False
    page_size: str = ""
    new_label: str = ""
    bbox: tuple[float, float, float, float] | None = None
    area: tuple[float, float, float, float] | None = None
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: 功能区拆分规划（只读分析）：判断本一级分区是否其实包含多个功能区。
    primary_partition_plan: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "page": self.page, "region": self.region,
            "refs": self.refs, "need": list(self.need) if self.need else None,
            "target_page": self.target_page, "new_page": self.new_page,
            "page_size": self.page_size,
            "new_label": self.new_label,
            "bbox": list(self.bbox) if self.bbox else None,
            "area": list(self.area) if self.area else None,
            "problems": self.problems, "warnings": self.warnings,
            "primary_partition_plan": self.primary_partition_plan,
        }


def _resolve_region(ir, page: str, ref: str) -> Region | None:
    return next((r for r in ir.regions
                 if r.page == page and (r.label == ref or r.id == ref)), None)


def _page_bounds(ir, page: str) -> tuple[float, float, float, float] | None:
    pb = ir.page_bounds(page) if hasattr(ir, "page_bounds") else None
    regs = [r for r in ir.regions if r.page == page]
    if not regs and pb is None:
        return None
    if pb is None:
        return (min(r.x1 for r in regs), min(r.y1 for r in regs),
                max(r.x2 for r in regs), max(r.y2 for r in regs))
    if not regs:
        return pb
    return (
        min(pb[0], min(r.x1 for r in regs)),
        min(pb[1], min(r.y1 for r in regs)),
        max(pb[2], max(r.x2 for r in regs)),
        max(pb[3], max(r.y2 for r in regs)),
    )


def _rect_hits(x: float, y: float, w: float, h: float, ir, page: str) -> bool:
    x2, y2 = x + w, y + h
    for r in ir.regions:
        if r.page == page and x < r.x2 and x2 > r.x1 and y < r.y2 and y2 > r.y1:
            return True
    for c in ir.parts:
        if c.page != page or not c.is_real:
            continue
        b = _part_box(c, 0)
        if x < b[2] and x2 > b[0] and y < b[3] and y2 > b[1]:
            return True
    for w0 in ir.wires:
        if w0.page != page:
            continue
        for a, b in w0.segments:
            if x < max(a[0], b[0]) and x2 > min(a[0], b[0]) \
                    and y < max(a[1], b[1]) and y2 > min(a[1], b[1]):
                return True
    return False


def _find_free_rect(ir, page: str, w: float, h: float, step: float = 10.0):
    """在当前页（现有分区的并集范围内）找一块 w×h 的空位，左上优先。"""
    bounds = _page_bounds(ir, page)
    if bounds is None:
        return None
    bx1, by1, bx2, by2 = bounds
    x = bx1
    while x + w <= bx2:
        y = by1
        while y + h <= by2:
            if not _rect_hits(x, y, w, h, ir, page):
                return (x, y)
            y += step
        x += step
    return None


def _build_spec(project, page: str, refs: list[str], ir, nl,
                parts: list | None = None) -> dict[str, Any]:
    """同模板重建 spec；多单元器件按单元展开，内部用唯一临时位号布局后写回同位号。

    ``refs`` 保留原始（可能重复）位号列表用于旧模块识别；``parts`` 必须是本分区里
    的真实 Part。每个单元有不同 ``part_id`` 和引脚集合，布局阶段用别名区分，
    写回操作仍使用原 ref + ``template_part_id`` + 共享 ``unique_id``。
    """
    refs_set = set(refs)
    if parts is None:
        parts = [c for c in ir.real_parts
                 if c.page == page and c.ref in refs_set]
    parts = sorted((c for c in parts if c.is_real),
                   key=lambda c: (c.ref, c.part_id))
    if not parts:
        raise ValueError(f"重建区域没有可用器件：{sorted(refs_set)}")

    by_ref: dict[str, list] = {}
    for part in parts:
        by_ref.setdefault(part.ref, []).append(part)
    all_units_by_ref: dict[str, int] = {}
    for part in ir.real_parts:
        if part.ref in by_ref:
            all_units_by_ref[part.ref] = all_units_by_ref.get(part.ref, 0) + 1

    used = {str(c.ref) for c in ir.real_parts if c.ref}
    aliases: dict[tuple[str, str], str] = {}
    for ref in sorted(by_ref):
        group = by_ref[ref]
        for i, part in enumerate(group, start=1):
            if len(group) == 1:
                alias = ref
            else:
                n = i
                alias = f"{ref}__u{n}"
                while alias in used:
                    n += 1
                    alias = f"{ref}__u{n}"
                used.add(alias)
            aliases[(part.primitive_id or f"{ref}:{part.part_id}")] = alias

    # 引脚 → 内部别名。多单元芯片在封装上引脚应无重叠；真遇到重叠就明确报错，
    # 不能猜 unit，否则重建会静默接到错误单元。
    pin_alias: dict[tuple[str, str], str] = {}
    in_parts_keys: set[tuple[str, str, str]] = set()
    for part in parts:
        in_parts_keys.add((part.ref, part.part_id, part.primitive_id))
        alias = aliases[part.primitive_id or f"{part.ref}:{part.part_id}"]
        for pin in part.pins:
            key = (part.ref, str(pin.number))
            old = pin_alias.get(key)
            if old is not None and old != alias:
                raise ValueError(
                    f"位号 {part.ref} 的多个单元共用引脚 {pin.number}，无法唯一映射重建网表")
            pin_alias[key] = alias

    # 同板其它页/其它分区的同位号子单元引脚：重建本区时应跳过，不能当作未知引脚报错。
    other_unit_pins: set[tuple[str, str]] = set()
    for part in ir.real_parts:
        if part.ref not in by_ref:
            continue
        if (part.ref, part.part_id, part.primitive_id) in in_parts_keys:
            continue
        for pin in part.pins:
            other_unit_pins.add((part.ref, str(pin.number)))

    from .chipcheck import shared_unique_id_for_ref
    board_scope = ""
    if project is not None and page:
        pg_obj = next((p for p in getattr(project, "pages", ()) or () if p.key == page), None)
        if pg_obj is not None:
            board_scope = str(getattr(pg_obj, "board", "") or getattr(pg_obj, "schematic", "") or "")
    if not board_scope:
        board_scope = page.split("/", 1)[0] if "/" in page else page

    components: list[dict[str, Any]] = []
    for ref in sorted(by_ref):
        group = by_ref[ref]
        all_units = all_units_by_ref.get(ref, 1)
        unique_id = ""
        if all_units > 1:
            for part in group:
                unique_id = str(part.properties.get("Unique ID") or "").strip()
                if unique_id:
                    break
            if not unique_id and hasattr(ir, "parts"):
                unique_id = shared_unique_id_for_ref(ir, ref, target_page=page)
            if not unique_id:
                unique_id = hashlib.sha1(
                    f"rebuild:{board_scope}:{ref}".encode("utf-8")).hexdigest()[:8]
        for part in group:
            alias = aliases[part.primitive_id or f"{ref}:{part.part_id}"]
            item: dict[str, Any] = {
                "ref": alias,
                "final_ref": ref,
                "template": ref,
            }
            if all_units > 1:
                item["template_part_id"] = part.part_id
                item["unique_id"] = unique_id
            components.append(item)

    def _collect_inside(pins: list[str]) -> list[str]:
        inside: list[str] = []
        for x in pins:
            ref, num = x.rsplit("-", 1)
            if ref not in by_ref:
                continue
            alias = pin_alias.get((ref, num))
            if alias is not None:
                inside.append(f"{alias}.{num}")
            elif (ref, num) in other_unit_pins:
                continue
            else:
                raise ValueError(f"找不到 {ref}.{num} 对应单元，无法重建网表")
        return inside

    nets: dict[str, list[str]] = {}
    for name, pins in nl.nets.items():
        inside = _collect_inside(pins)
        if inside:
            nets[name] = inside
    ni = 0
    for group in nl.unnamed:
        inside = _collect_inside(group)
        if len(inside) >= 2:
            name = f"REG_N{ni}"
            while name in nets:
                ni += 1
                name = f"REG_N{ni}"
            nets[name] = inside
            ni += 1

    return {
        "page": page,
        "refs": list(refs),
        "components": components,
        "nets": nets,
    }


def plan_rebuild(project, page: str, region_ref: str,
                 scale: float = ROOMY_SCALE) -> RebuildPlan:
    plan = RebuildPlan(page=page, region=region_ref)
    project = project.for_page(page) if hasattr(project, "for_page") else project
    ir = build_ir(project)
    nl = solve(ir)
    region = _resolve_region(ir, page, region_ref)
    if region is None:
        plan.problems.append(f"页 {page} 上找不到分区 {region_ref!r}")
        return plan
    plan.region = region.label or region.id
    parts = [c for c in ir.real_parts if c.page == page and c.region_id == region.id]
    plan.refs = sorted(c.ref for c in parts)
    if not plan.refs:
        plan.problems.append(f"分区 {plan.region!r} 里没有器件")
        return plan

    plan.before = module_interfaces(
        project, page, partitions=[InferredPartition(
            kind="__region__", label=region.label or region.id, refs=plan.refs)])[0]

    # 功能区拆分建议：一个一级区内含多个可独立命名的功能区时，整区重建会把
    # 模拟/时钟/电源等不同布局语义混在一起（例如 NE555 与后级运放链）。
    try:
        from .funcpart import plan_primary_partitions
        fp = plan_primary_partitions(project, page, region_ref=region.id)
        plan.primary_partition_plan = fp
        if fp.get("decision") == "split":
            labels = "；".join(
                f"{p.get('label')}（{len(p.get('members') or [])} 件）"
                for p in fp.get("primary_partitions") or []
            )
            plan.warnings.append(
                "L1.PRIMARY_SPLIT：一级分区 "
                f"{region.label or region.id!r} 包含 {len(fp.get('primary_partitions') or [])} "
                f"个可独立命名/独立布局的功能区：{labels}；建议先按功能区拆成多个"
                "一级分区，再分别布局/重建（可用 schpart.py --plan 查看拆分方案）"
            )
    except Exception as exc:  # 规划失败不阻塞既有重建流程
        plan.warnings.append(f"功能区拆分分析失败：{exc}")

    # 分区规范（references/partition-guide.md）：重建前提示本区的命名/一区多芯片/规模问题。
    # 只提示不拦截——重建本身不改一级分区边界，这些是给设计者的建议。
    from .partition_rules import check_project_partitions
    for _pi in check_project_partitions(ir, page=page):
        if _pi.subject.get("region") != region.id:
            continue
        plan.warnings.append(f"{_pi.rule}：{_pi.message}")

    pins = sum(len(c.pins) for c in parts)
    _tier, w0, h0 = region_size_for_pins(pins)
    need_w = max(w0 * scale, region.x2 - region.x1)
    need_h = max(h0 * scale, region.y2 - region.y1)
    plan.need = (need_w, need_h)

    pos = _find_free_rect(ir, page, need_w, need_h)
    if pos is not None:
        x, y = pos
        plan.target_page = page
        plan.new_label = f"{region.label or region.id} (重建)"
        plan.bbox = (x, y, x + need_w, y + need_h)
    else:
        plan.new_page = True
        # 新页：按所需宽高与引脚数自动挑选 A4 / A3 / A2 / A1，用整页式宽裕大分区
        target_sz = recommend_page_size(
            total_pins=pins,
            partition_count=1,
            min_width=need_w + 20.0,
            min_height=need_h + 20.0,
        )
        plan.page_size = target_sz
        cx1, cy1, cx2, cy2 = page_canvas_for_size(target_sz)
        x, y = cx1, cy1
        w = max(need_w, min(cx2 - cx1, max(1000.0, need_w)))
        h = max(need_h, min(cy2 - cy1, max(600.0, need_h)))
        plan.bbox = (x, y, x + w, y + h)
        plan.new_label = region.label or region.id
        plan.warnings.append(
            f"当前页放不下 {need_w:g}×{need_h:g} 的分区，将自动新建 {target_sz} 图页")
    a = plan.bbox
    plan.area = (a[0] + AREA_INSET, a[1] + AREA_INSET, a[2] - AREA_INSET, a[3] - AREA_INSET)
    plan.ok = True
    return plan


def rebuild_region(project, page: str, region_ref: str, cards_dir: str,
                   scale: float = ROOMY_SCALE, apply: bool = False) -> dict[str, Any]:
    """执行（或 dry-run）分区重建：自动选位 / 自动新建页。"""
    plan = plan_rebuild(project, page, region_ref, scale=scale)
    out: dict[str, Any] = {"plan": plan.to_dict(), "ok": False,
                           "applied": False, "result": None}
    if not plan.ok:
        return out
    if not apply:
        out["ok"] = True
        return out

    project = project.for_page(page) if hasattr(project, "for_page") else project
    idx = project.path
    old_page = next(p for p in project.pages if p.key == page)
    old_text = open(old_page.path, "rb").read()
    new_page_path = None
    try:
        # 1) 目标分区框：同页找空位 / 新页
        target_page = plan.target_page
        if plan.new_page:
            pg = create_page(project, title=None, page_size=plan.page_size or None)
            target_page = pg.key
            new_page_path = pg.path
            project = Project.open(idx).for_page(page)
        ir = build_ir(project)
        ops = [{"op": "add_region", "label": plan.new_label,
                "bbox": list(plan.bbox)}]
        pl = plan_edits(project, {"page": target_page, "operations": ops})
        if pl.errors:
            raise RuntimeError("建分区失败：" + "；".join(pl.errors[:4]))
        r = apply_edits(project, pl, cards_dir)
        if not r.ok:
            raise RuntimeError("建分区写入失败：" + (r.error or ""))

        # 2) 生成 spec 并重建（跨页/同页均可）
        project = Project.open(idx).for_page(page)
        ir = build_ir(project)
        nl = solve(ir)
        current_region = _resolve_region(ir, page, plan.region)
        current_parts = [
            c for c in ir.real_parts
            if c.page == page and current_region is not None
            and c.region_id == current_region.id
        ]
        spec = _build_spec(project, page, plan.refs, ir, nl, parts=current_parts)
        spec["old_part_ids"] = [p.primitive_id for p in current_parts if p.primitive_id]
        spec["target_page"] = target_page
        spec["area"] = list(plan.area)
        res = replace_module(project, spec, cards_dir, apply=True)
        if not res.ok:
            raise RuntimeError("重建失败：" + "；".join(res.problems[:3]))
        out["result"] = res.to_dict()

        # 3) 删除旧分区框（现在应为空）
        project = Project.open(idx).for_page(page)
        pl2 = plan_edits(project, {"page": page, "operations": [
            {"op": "remove_region", "region": plan.region}]})
        if not pl2.errors:
            apply_edits(project, pl2, cards_dir)
        else:
            out["warning"] = "旧分区框未删除：" + "；".join(pl2.errors[:2])

        out["target_page"] = target_page
        out["new_label"] = plan.new_label
        out["ok"] = True
        out["applied"] = True
        return out
    except Exception as exc:  # noqa: BLE001
        try:
            with open(old_page.path, "wb") as fh:
                fh.write(old_text)
        except OSError:
            pass
        out["problems"] = [str(exc)]
        return out
