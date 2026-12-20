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

import os
import shutil
from dataclasses import dataclass, field
from typing import Any

from . import build_ir
from .autopart import InferredPartition, _part_box
from .conn import solve
from .edit import apply_edits, plan_edits
from .ir import Region, region_size_for_pins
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
    new_label: str = ""
    bbox: tuple[float, float, float, float] | None = None
    area: tuple[float, float, float, float] | None = None
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "page": self.page, "region": self.region,
            "refs": self.refs, "need": list(self.need) if self.need else None,
            "target_page": self.target_page, "new_page": self.new_page,
            "new_label": self.new_label,
            "bbox": list(self.bbox) if self.bbox else None,
            "area": list(self.area) if self.area else None,
            "problems": self.problems, "warnings": self.warnings,
        }


def _resolve_region(ir, page: str, ref: str) -> Region | None:
    return next((r for r in ir.regions
                 if r.page == page and (r.label == ref or r.id == ref)), None)


def _page_bounds(ir, page: str) -> tuple[float, float, float, float] | None:
    regs = [r for r in ir.regions if r.page == page]
    if not regs:
        return None
    return (min(r.x1 for r in regs), min(r.y1 for r in regs),
            max(r.x2 for r in regs), max(r.y2 for r in regs))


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


def _build_spec(project, page: str, refs: list[str], ir, nl) -> dict[str, Any]:
    """同 ref 模板 + 端口网名 + 内部无名网（>=2 脚）临时名；单脚无名网忽略。"""
    mod = set(refs)
    nets: dict[str, list[str]] = {}
    for name, pins in nl.nets.items():
        inside = [x for x in pins if x.split("-")[0] in mod]
        if inside:
            nets[name] = inside
    ni = 0
    for group in nl.unnamed:
        inside = [x for x in group if x.split("-")[0] in mod]
        if len(inside) >= 2:
            name = f"REG_N{ni}"
            while name in nets:
                ni += 1
                name = f"REG_N{ni}"
            nets[name] = inside
            ni += 1

    def conv(x: str) -> str:
        r, p = x.rsplit("-", 1)
        return f"{r}.{p}"

    return {
        "page": page,
        "refs": list(refs),
        "components": [{"ref": r, "template": r} for r in refs],
        "nets": {k: [conv(x) for x in v] for k, v in nets.items()},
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
        # 新页：用同 label 的大分区（整页式宽裕）
        x, y = 10.0, 20.0
        w = max(need_w, 1000.0)
        h = max(need_h, 600.0)
        plan.bbox = (x, y, x + w, y + h)
        plan.new_label = region.label or region.id
        plan.warnings.append(
            f"当前页放不下 {need_w:g}×{need_h:g} 的分区，将自动新建图页")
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
            pg = create_page(project, title=None)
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
        spec = _build_spec(project, page, plan.refs, ir, nl)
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
