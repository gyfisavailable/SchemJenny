"""通用模块替换：接口契约 + 模块内用现有 design 工作流重建。

一次模块替换 = 「换掉这个功能块内部的网表」+「分区内重新布局布线」。

流程
----
1. 识别旧模块（``autopart`` 推断出的 kind/中文名，或 spec 里直接给 ``refs``），
   算旧契约：端口（边界网）+ 外部引脚（``modinterf``）。
2. 预检新方案：每个旧端口网必须在新 ``nets`` 里至少有一个新器件引脚。
3. 删旧件（``partpatch`` → ``edit``，会修剪导线），并清掉模块区域内悬空的电源旗标。
4. 用 ``design.build_design_plan`` 在**模块自己的子区域**里复用整套布局/布线
   （模板槽位 / 脚本布局 / 布线器 / 旗标）。子区域不是真实 RECT → 通过
   ``region_override`` 传入，落盘时改写为包含它的真实分区。
5. 单引脚端口网（模板/布线只处理 ≥2 脚的网）：单独补一段网名短线或旗标。
6. 写入后重新算契约，``diff_ports`` 必须为空；否则恢复页面文件并报错。

spec 字段
---------
``page`` / ``module``（kind 或中文名）/ ``refs``（显式给成员，可选）/
``components`` / ``nets`` / ``layout_groups``（design.json 同款）/
``area``（可选，[x1,y1,x2,y2]；默认旧模块器件包围盒外扩 PAD）/

``components`` 用 design.json 的 ``template`` 写法（工程里已有器件的位号）：
换型的器件型号先在工程里（任意页）有模板即可；完全新的 LCSC 器件仍可先用
lcsc_lib 注入文档后再当模板。
"""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field
from typing import Any

from . import build_ir
from .conn import solve
from .autopart import InferredPartition, _part_box
from .design import _pin_abs, _pin_dir, build_design_plan
from .edit import apply_edits, plan_edits
from .geom import point_seg_dist
from .ir import Region
from .modinterf import ModuleInterface, diff_ports, module_interfaces
from .partpatch import build_edit_spec
from .patterns import flag_rotation
from .project import Project

PAD = 24.0
STUB = 10.0


@dataclass
class ReplaceResult:
    ok: bool = False
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    before: ModuleInterface | None = None
    after: ModuleInterface | None = None
    applied: bool = False
    rolled_back: bool = False
    old_refs: list[str] = field(default_factory=list)
    new_refs: list[str] = field(default_factory=list)
    area: tuple[float, float, float, float] | None = None
    region: str = ""
    lost_ports: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "applied": self.applied, "rolled_back": self.rolled_back,
            "problems": self.problems, "warnings": self.warnings,
            "before": self.before.to_dict() if self.before else None,
            "after": self.after.to_dict() if self.after else None,
            "old_refs": self.old_refs, "new_refs": self.new_refs,
            "area": list(self.area) if self.area else None,
            "region": self.region,
        }


def _orphan_wire_ids(ir, page: str) -> set[str]:
    """该页上「整条几何连通分量里没有任何真实器件引脚」的导线 id 集合。

    ``partpatch.delete_part`` 只剪与引脚相连的导线；剪完可能留下带网名、
    但已不接任何引脚的导线（连通分量里也没有引脚）。这类线 L0.DANGLING_WIRE
    只查**无名**线，所以体检发现不了——搬走器件后原页会看到它们。
    """
    ws = [w for w in ir.wires if w.page == page and w.segments]
    if not ws:
        return set()
    parent = list(range(len(ws)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    seen: dict[tuple[float, float], int] = {}
    for i, w in enumerate(ws):
        for a, b in w.segments:
            for pt in (a, b):
                key = (round(pt[0], 1), round(pt[1], 1))
                if key in seen:
                    union(i, seen[key])
                else:
                    seen[key] = i
    # 连通口径必须与 conn.solve 一致：**顶点共点**才算相接，引脚落在导线
    # 中段不算（EDA 规则亦然，否则 L0.PIN_ON_SEGMENT 类问题会被误判连通）。
    pin_keys = {(round(q.x, 1), round(q.y, 1)) for c in ir.parts
                if c.page == page and c.is_real for q in c.pins}
    groups: dict[int, list] = {}
    for i, w in enumerate(ws):
        groups.setdefault(find(i), []).append(w)
    out: set[str] = set()
    for g in groups.values():
        hit = any(
            (round(a[0], 1), round(a[1], 1)) in pin_keys
            or (round(b[0], 1), round(b[1], 1)) in pin_keys
            for w in g for a, b in w.segments)
        if not hit:
            out.update(w.id for w in g)
    return out


def _strip_internal_net_labels(project, page: str, keep_names: set[str],
                               refs: set[str]) -> list[str]:
    """删掉「模块内部网」的网名标签（导线上的 NET 属性），只保留端口网名。

    design 的 nets 必须带名字（布线器按名字归组），但名字写到导线上后会变成
    EDA 里的标签文字。对「只连模块内部引脚」的网来说，名字只是冗余标注
    （几何上本来就通——布线器连的是导线），删掉更清爽。返回被清掉的网名。
    """
    from .writer import append_page_lines, delete_line, load_page_context
    ir = build_ir(project)
    nl = solve(ir)
    ctx = load_page_context(project, page)
    if ctx is None:
        return []
    candidates: set[str] = set()
    for w in ir.wires:
        if w.page != page or not w.net or w.net in keep_names:
            continue
        pins = nl.nets.get(w.net) or []
        if not pins:
            continue
        if all(str(x).rsplit("-", 1)[0] in refs for x in pins):
            candidates.add(w.net)
    if not candidates:
        return []
    wire_ids = {i for (t, i) in ctx.state if t == "WIRE"}
    lines: list[str] = []
    ticket = ctx.max_ticket + 1
    for (typ, ident), payload in ctx.state.items():
        if typ != "ATTR" or not isinstance(payload, dict):
            continue
        if str(payload.get("key") or "").upper() != "NET":
            continue
        if (payload.get("parentId") in wire_ids
                and str(payload.get("value") or "") in candidates):
            lines.append(delete_line("ATTR", ticket, ident))
            ticket += 1
    if lines:
        append_page_lines(project, page, lines, make_backup=True)
    return sorted(candidates)


def _find_old(project, page: str, spec: dict):
    """返回 (InferredPartition, ModuleInterface)。"""
    refs = [str(r).strip() for r in (spec.get("refs") or []) if str(r).strip()]
    name = str(spec.get("module") or "").strip()
    if refs:
        ip = InferredPartition(kind=name or "__module__", label=name or "模块",
                               refs=sorted(refs))
        return ip, module_interfaces(project, page, partitions=[ip])[0]
    if not name:
        raise ValueError("spec 需要 module（模块 kind 或中文名）或 refs")
    mods = module_interfaces(project, page)
    m = next((x for x in mods if x.kind == name or x.label == name), None)
    if m is None:
        names = "、".join(f"{x.label}{x.kind}" for x in mods) or "（无）"
        raise ValueError(f"页 {page} 找不到模块 {name!r}；现有模块：{names}")
    return InferredPartition(kind=m.kind, label=m.label, refs=list(m.refs)), m


def _precheck(spec: dict, before: ModuleInterface) -> list[str]:
    probs: list[str] = []
    comps = [c for c in (spec.get("components") or []) if isinstance(c, dict)]
    refs = {str(c.get("ref") or "").strip() for c in comps} - {""}
    if not refs:
        probs.append("components 为空")
    nets = spec.get("nets") or {}
    if not isinstance(nets, dict):
        nets = {}
    for p in before.ports:
        pins = nets.get(p.net) or []
        inside = [str(x) for x in pins if str(x).split(".")[0] in refs]
        if not inside:
            probs.append(f"新方案没有把任何引脚接到旧端口 {p.net}（端口会丢）")
    return probs


def _module_area(ir, page: str, refs: list[str], spec: dict):
    if spec.get("area"):
        try:
            a = [float(v) for v in spec["area"]]
        except (TypeError, ValueError):
            raise ValueError("area 需要数值 [x1,y1,x2,y2]") from None
        if len(a) != 4 or a[2] <= a[0] or a[3] <= a[1]:
            raise ValueError("area 需要 [x1,y1,x2,y2]，且 x1<x2、y1<y2")
        return (a[0], a[1], a[2], a[3])
    boxes = []
    for r in refs:
        part = next((c for c in ir.parts
                     if c.page == page and c.ref == r and c.is_real), None)
        if part is not None:
            boxes.append(_part_box(part, PAD))
    if not boxes:
        raise ValueError("找不到旧模块器件，无法计算重建区域")
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _enclosing_region(ir, page: str, area):
    x1, y1, x2, y2 = area
    eps = 1e-6
    cands = [r for r in ir.regions if r.page == page
             and r.x1 <= x1 + eps and r.y1 <= y1 + eps
             and r.x2 >= x2 - eps and r.y2 >= y2 - eps]
    if not cands:
        return None
    return min(cands, key=lambda r: (r.x2 - r.x1) * (r.y2 - r.y1))


def _dangling_flags(ir, page: str, area):
    x1, y1, x2, y2 = area
    out = []
    wires = [w for w in ir.wires if w.page == page]
    for f in ir.flags:
        if f.page != page:
            continue
        if not (x1 <= f.x <= x2 and y1 <= f.y <= y2):
            continue
        touched = any(point_seg_dist((f.x, f.y), a, b) <= 1.0
                      for w in wires for a, b in w.segments)
        if not touched:
            out.append(f)
    return out


def _apply_ops(project, page: str, region_label: str, ops, cards_dir, what: str):
    plan = plan_edits(project, {"page": page, "region": region_label,
                                "operations": ops})
    if plan.errors:
        raise ValueError(f"{what}：" + "；".join(plan.errors[:4]))
    res = apply_edits(project, plan, cards_dir)
    if not res.ok:
        raise ValueError(f"{what}失败：" + (getattr(res, "error", "") or ""))
    return res


def replace_module(project: Project, spec: dict, cards_dir: str,
                   apply: bool = False) -> ReplaceResult:
    res = ReplaceResult()
    page = str(spec.get("page") or "")
    if not page:
        res.problems.append("spec 需要 page")
        return res
    # target_page：把模块「搬」到另一张图页重建（不写则原地重建）
    target_page = str(spec.get("target_page") or page) or page
    # 多板工程：只在图页所属的板内算网表/查器件/做契约，避免跨板同名网与位号合并
    project = project.for_page(page) if hasattr(project, "for_page") else project
    ir = build_ir(project)
    try:
        old_part, before = _find_old(project, page, spec)
    except ValueError as exc:
        res.problems.append(str(exc))
        return res
    res.before = before
    res.old_refs = sorted(old_part.refs)

    comps = [c for c in (spec.get("components") or []) if isinstance(c, dict)]
    res.new_refs = sorted({str(c.get("ref") or "").strip() for c in comps} - {""})

    res.problems.extend(_precheck(spec, before))
    try:
        area = _module_area(ir, page, old_part.refs, spec)
    except ValueError as exc:
        res.problems.append(str(exc))
        return res
    res.area = area
    region = _enclosing_region(ir, target_page, area)
    if region is None:
        res.problems.append(f"模块区域 {list(area)} 不在任何 RECT 分区内")
        return res
    res.region = region.label or region.id
    if res.problems:
        return res
    if not apply:
        res.ok = True
        return res

    idx = str(project.path)
    page_rec = next(p for p in project.pages if p.key == page)
    target_rec = next((p for p in project.pages if p.key == target_page), None)
    if target_rec is None:
        res.problems.append(f"找不到目标图页：{target_page}（跨页重建需要目标页已存在）")
        return res
    with open(page_rec.path, "rb") as fh:
        text_before = fh.read()
    text_before_target = b""
    if target_rec.path != page_rec.path:
        with open(target_rec.path, "rb") as fh:
            text_before_target = fh.read()

    try:
        # 1) 设计计划：在删旧件之前生成（模板可能就是旧模块自己的位号，
        #    删掉之后模板就找不到了）。
        design_spec = {k: v for k, v in spec.items()
                       if k not in ("module", "area", "refs", "label", "region",
                                    "target_page")}
        design_spec["page"] = target_page
        design_spec.pop("layout_mode", None)          # 不走整分区 rebuild
        cc = [dict(c) for c in (design_spec.get("components") or [])
              if isinstance(c, dict)]
        for c in cc:
            c.pop("existing", None)
        design_spec["components"] = cc

        area_region = Region(
            id="__module_area__", page=target_page,
            x1=area[0], y1=area[1], x2=area[2], y2=area[3],
            label="__module_area__",
        )
        dplan = build_design_plan(project, design_spec,
                                  region_override=area_region,
                                  allow_existing_refs=set(old_part.refs))
        if dplan.errors:
            raise ValueError("布局/布线失败：" + "；".join(dplan.errors[:4]))
        res.warnings.extend(str(w) for w in dplan.warnings[:30])

        # 2) 删旧件的 edit ops（partpatch delete_part：删器件 + 修剪导线）。
        #    注意：若本批把模块搬到了新分区（area 在新 region 里），旧器件仍在旧分区，
        #    裁剪旧导线生成的 add_wire 必须用「旧分区」而不是 res.region，否则
        #    plan_edits 会判定导线点在分区外。取旧器件所在分区。
        old_region_ref = res.region
        old_regions = {p.region_id for p in ir.parts
                       if p.page == page and p.is_real and p.ref in set(old_part.refs)}
        old_region = next((r for r in ir.regions
                           if r.page == page and r.id in old_regions), None)
        if old_region is not None:
            old_region_ref = old_region.label or old_region.id
        built = build_edit_spec(project, {
            "page": page, "region": old_region_ref,
            "ops": [{"kind": "delete_part", "ref": r} for r in old_part.refs],
        })
        if built.errors:
            raise ValueError("删除旧模块：" + "；".join(built.errors[:4]))
        del_ops = [dict(o) for o in (built.edit_spec.get("operations") or [])]
        res.warnings.extend(built.warnings)

        # 3) 预先算出删完后会悬空的旗标（整页：旧模块可能在别处留下旗标，
        #    不能只看新的 area；只删“本来有连接、被这次删除弄断”的）
        deleted_wires = {str(o.get("wire")) for o in del_ops
                         if o.get("op") == "delete_wire"}
        all_wires = [w for w in ir.wires if w.page == page]
        remaining = [w for w in all_wires if w.id not in deleted_wires]
        old_refs_set = set(old_part.refs)
        all_pins = [(q.x, q.y) for c in ir.parts
                    if c.page == page and c.is_real for q in c.pins]
        rem_pins = [(q.x, q.y) for c in ir.parts
                    if c.page == page and c.is_real and c.ref not in old_refs_set
                    for q in c.pins]

        def _conn(flag, wires, pins) -> bool:
            if any(point_seg_dist((flag.x, flag.y), a, b) <= 1.0
                   for w in wires for a, b in w.segments):
                return True
            return any(abs(flag.x - px) <= 0.6 and abs(flag.y - py) <= 0.6
                       for px, py in pins)

        dead_flags = []
        for f in ir.flags:
            if f.page != page:
                continue
            if not _conn(f, all_wires, all_pins):   # 本来就悬空：不是我们弄的，不动
                continue
            if _conn(f, remaining, rem_pins):
                continue
            dead_flags.append(f)
        flag_ops = [{"op": "delete_component", "id": f.primitive_id, "force": True}
                    for f in dead_flags]
        if dead_flags:
            res.warnings.append(f"清理 {len(dead_flags)} 个悬空旗标")

        # 4) 设计 plan 的 ops：同批里先删旧件 → 允许同位号重建
        ops = [dict(o) for o in (dplan.edit_spec.get("operations") or [])]
        for o in ops:
            if o.get("op") == "add_component":
                o["_region_cleared_before"] = True

        # 5) 单引脚端口网：补网名短线 / 旗标
        flag_nets = {f.value for f in ir.flags}
        new_refs = {c.ref for c in dplan.components}
        nets_spec = design_spec.get("nets") or {}
        for net, pins in nets_spec.items():
            inside = [str(x) for x in (pins or [])
                      if str(x).split(".")[0] in new_refs]
            if len(inside) != 1:
                continue
            ref, num = inside[0].split(".", 1)
            comp = next(c for c in dplan.components if c.ref == ref)
            try:
                x, y = _pin_abs(comp, num)
            except (IndexError, StopIteration, AttributeError):
                continue
            dx, dy = _pin_dir(comp, num)
            bx, by = x + dx * STUB, y + dy * STUB
            if net in flag_nets:
                # 电源网：引线（不带网名，靠旗标给网名）+ 旗标
                ops.append({"op": "add_wire", "points": [[x, y], [bx, by]],
                            "net": ""})
                ops.append({"op": "add_flag", "template": net, "net": net,
                            "x": bx, "y": by,
                            "rotation": flag_rotation(net, dx, dy)})
            else:
                ops.append({"op": "add_wire",
                            "points": [[x, y], [bx, by]], "net": net})

        for o in ops:
            if isinstance(o, dict) and o.get("region"):
                o["region"] = res.region

        # 6) 写入
        #    同一页：合成一个计划（先删旧件、清旗标，再重建+端口补线），
        #            同批里先删后建，允许同位号重建。
        #    跨页（target_page）：旧页删旧件/清旗标；目标页建设计+端口补线。
        #    两步写入都带备份，失败时把两页一起还原。
        if target_page == page:
            all_ops = del_ops + flag_ops + ops
            plan = plan_edits(project, {"page": page, "region": res.region,
                                        "operations": all_ops})
            if plan.errors:
                raise ValueError("编辑计划：" + "；".join(plan.errors[:4]))
            er = apply_edits(project, plan, cards_dir)
            if not er.ok:
                raise ValueError("写入失败：" + (getattr(er, "error", "") or ""))
        else:
            # 两个计划都在删旧件之前生成：add_component 要按模板 ref 在 IR 里找模板，
            # 而模板很可能就是旧模块里的器件（删完再 plan_edits 就找不到了）。
            del_plan = plan_edits(project, {"page": page, "region": old_region_ref,
                                            "operations": del_ops + flag_ops})
            if del_plan.errors:
                raise ValueError("删除旧模块计划：" + "；".join(del_plan.errors[:4]))
            add_plan = plan_edits(project, {"page": target_page, "region": res.region,
                                            "operations": ops})
            if add_plan.errors:
                raise ValueError("新页设计计划：" + "；".join(add_plan.errors[:4]))
            der = apply_edits(project, del_plan, cards_dir)
            if not der.ok:
                raise ValueError("删除旧模块写入失败：" + (getattr(der, "error", "") or ""))
            aer = apply_edits(project, add_plan, cards_dir)
            if not aer.ok:
                raise ValueError("新页写入失败：" + (getattr(aer, "error", "") or ""))
        res.applied = True

        # 6b) 清孤立导线：删旧件只剪与引脚相连的线，可能留下带网名但整条连通
        #     分量已无真实引脚的导线（L0.DANGLING_WIRE 只查无名线，发现不了）。
        #     只删「本次新增」的孤立导线（搬页后旧页残留 U2_LDO_IN / DRV_IN_P…）。
        _post = Project.open(idx)
        _post = _post.for_page(page) if hasattr(_post, "for_page") else _post
        _post_ir = build_ir(_post)
        _cleaned = 0
        for _pg in sorted({page, target_page}):
            _extra = _orphan_wire_ids(_post_ir, _pg) - _orphan_wire_ids(ir, _pg)
            if not _extra:
                continue
            _pj = _post if _pg == page else (
                _post.for_page(_pg) if hasattr(_post, "for_page") else _post)
            _cplan = plan_edits(_pj, {
                "page": _pg,
                "operations": [{"op": "delete_wire", "wire": w}
                               for w in sorted(_extra)],
            })
            if _cplan.errors:
                raise ValueError("清理孤立导线计划：" + "；".join(_cplan.errors[:4]))
            _cr = apply_edits(_pj, _cplan, cards_dir)
            if not _cr.ok:
                raise ValueError("清理孤立导线失败：" + (getattr(_cr, "error", "") or ""))
            _cleaned += len(_extra)
        if _cleaned:
            res.warnings.append(f"清理 {_cleaned} 根孤立导线（删件残留）")

        # 6c) 清除模块内部网的网名标签：只保留端口网名（外部网）。
        #     设计 nets 里的名字只是布线归组用；内部网名写到导线上就是多余标签，
        #     原设计里这些内部网本来是无名的。端口网名（跨模块连接）必须保留。
        _post2 = Project.open(idx)
        _post2 = _post2.for_page(page) if hasattr(_post2, "for_page") else _post2
        _keep = {p.net for p in before.ports}
        _stripped = _strip_internal_net_labels(_post2, target_page, _keep,
                                               set(res.new_refs))
        if _stripped:
            res.warnings.append("清除内部网名标签：" + "、".join(_stripped))

        # 7) 契约校验
        project = Project.open(idx)
        after_part = InferredPartition(kind=old_part.kind, label=old_part.label,
                                       refs=list(res.new_refs))
        after = module_interfaces(project, target_page, partitions=[after_part])[0]
        res.after = after
        diffs = diff_ports(before, after)
        if diffs:
            raise ValueError("接口契约不一致：" + "；".join(diffs))

        res.ok = True
    except Exception as exc:  # noqa: BLE001
        res.problems.append(str(exc))
        try:
            with open(page_rec.path, "wb") as fh:
                fh.write(text_before)
            if target_rec.path != page_rec.path and text_before_target:
                with open(target_rec.path, "wb") as fh:
                    fh.write(text_before_target)
            res.rolled_back = True
        except OSError:
            pass
        res.ok = False
    return res
