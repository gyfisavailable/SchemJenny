"""跨工程“抄电路”：把源工程图页导入目标工程并做受控改造。

为什么单独做成一条流程
----------------------
从已有工程里搬现成的功能块（射频前端、电源、接口……）比从零设计更可靠，
但直接复制 `.esch2` 会撞上四件事：

1. 源页引用的 SYMBOL / DEVICE / FOOTPRINT / BLOB 是**内嵌子文档**，不跟着拷过去，
   EDA 打开就是一堆缺符号的器件；
2. 记录 id（``e123``）和 ``parentId`` / ``lineGroup`` 只在页内唯一，整页搬过去会
   和已有记录撞 id；
3. 位号（``U2``、``C70``）会和目标工程已有位号重复；
4. 网名、电源短接符（Short-Symbol）、NC 配置电阻这些是**源工程**的约定，
   目标板往往要改名、去短接、按目标引脚重新连。

本模块把上面四件事做成一条可复验的流程，配合 ``schcopy.py`` 使用：

* 导入：新建目标页 → 拷子文档 → 重编记录 id → 位号避让 → 拷内容；
* 页内改造：去网络短接符（2 脚 Short-Symbol）、改值、网名重映射；
* 目标页改造：删指定器件（连同专属导线/旗标）、改网名、按引脚改网；
* 写后复验：逐页比对连通性分组、冲突数、被删器件是否消失。

所有写操作都只在 ``apply`` 时发生；默认 dry-run 只打印计划。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from . import logdoc
from . import writer as W
from .conn import solve
from .ir import build_ir
from .project import Project

FORMAT = "schemjenny.copy/1"


# ---------------------------------------------------------------------------
# 记录模型
# ---------------------------------------------------------------------------


class RecModel:
    """可变的页记录视图：按类型取、按 parentId 取属性、删整器件/整导线。"""

    def __init__(self, items: list[dict[str, Any]]):
        self.items = items
        self.dead: set[tuple[str, str]] = set()

    def live(self) -> list[dict[str, Any]]:
        return [it for it in self.items if (it["type"], it["id"]) not in self.dead]

    def attrs(self, parent_id: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for it in self.live():
            if it["type"] == "ATTR" and it["pl"].get("parentId") == parent_id:
                out[str(it["pl"].get("key"))] = it
        return out

    def comps(self) -> list[dict[str, Any]]:
        return [it for it in self.live() if it["type"] == "COMPONENT"]

    def comps_by_ref(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for it in self.comps():
            d = self.attrs(it["id"]).get("Designator")
            if d is not None:
                out[str(d["pl"].get("value"))] = it
        return out

    def remove_comp(self, cid: str) -> None:
        """删器件：COMPONENT + 它的全部 ATTR 子记录（含针脚级 ``cid-pinId``）。"""
        for it in list(self.live()):
            if it["type"] == "COMPONENT" and it["id"] == cid:
                self.dead.add((it["type"], it["id"]))
            elif it["type"] == "ATTR":
                par = str(it["pl"].get("parentId") or "")
                if par == cid or par.startswith(cid + "-"):
                    self.dead.add((it["type"], it["id"]))

    def remove_wire(self, wid: str) -> None:
        """删导线：WIRE + 它的 LINE 线段 + 挂在它上面的 ATTR。"""
        for it in list(self.live()):
            if it["type"] == "WIRE" and it["id"] == wid:
                self.dead.add((it["type"], it["id"]))
            elif it["type"] == "LINE" and it["pl"].get("lineGroup") == wid:
                self.dead.add((it["type"], it["id"]))
            elif it["type"] == "ATTR" and it["pl"].get("parentId") == wid:
                self.dead.add((it["type"], it["id"]))


def final_items(block: logdoc.DocBlock) -> list[dict[str, Any]]:
    """按行日志折叠规则取页面最终记录（最大 ticket 胜出，空载荷=删除）。"""
    best: dict[tuple[str, str], tuple[int, int, Any]] = {}
    for r in block.records:
        key = (r.type, r.id)
        prev = best.get(key)
        if prev is None or r.ticket >= prev[0]:
            best[key] = (r.ticket, r.line_no, r.payload())
    items = []
    for (typ, ident), (_tk, ln, pl) in best.items():
        if pl is None:
            continue
        items.append({"type": typ, "id": ident, "pl": pl, "ln": ln})
    items.sort(key=lambda it: it["ln"])
    return items


def _read_page(path: str) -> tuple[list[str], list[logdoc.DocBlock], logdoc.DocBlock]:
    with open(path, encoding="utf-8") as fh:
        lines = fh.read().split("\n")
    blocks = logdoc.split_documents(logdoc.load_records(path))
    pb = next(b for b in blocks if b.doc_type == "SCH_PAGE")
    return lines, blocks, pb


def _slice_block(lines: list[str], blocks: list[logdoc.DocBlock], idx: int) -> list[str]:
    start = blocks[idx].start_line - 1
    end = blocks[idx + 1].start_line - 1 if idx + 1 < len(blocks) else len(lines)
    seg = list(lines[start:end])
    while seg and seg[-1].strip() == "":
        seg.pop()
    return seg


def page_geometry(ir, page_key: str):
    """页几何：pin 坐标 → [(part_id, kind)]；part_id → [(pin_no,x,y)]；wire → 顶点集。"""
    pin_owner: dict[tuple[float, float], list[tuple[str, str]]] = defaultdict(list)
    part_pins: dict[str, list[tuple[str, float, float]]] = defaultdict(list)
    for part in ir.parts:
        if part.page != page_key:
            continue
        for q in part.pins:
            pin_owner[(float(q.x), float(q.y))].append((part.primitive_id, part.kind))
            part_pins[part.primitive_id].append((q.number, float(q.x), float(q.y)))
    wire_vertices: dict[str, set[tuple[float, float]]] = {}
    for w in ir.wires:
        if w.page != page_key:
            continue
        pts = set()
        for a, b in w.segments:
            pts.add((float(a[0]), float(a[1])))
            pts.add((float(b[0]), float(b[1])))
        wire_vertices[w.id] = pts
    return pin_owner, part_pins, wire_vertices


# ---------------------------------------------------------------------------
# 文本/属性变换
# ---------------------------------------------------------------------------


def rename_attr_values(model: RecModel, mapping: dict[str, str]) -> int:
    """按网名映射改 ATTR：导线 NET、旗标 Global Net Name / Name。"""
    n = 0
    if not mapping:
        return 0
    for it in model.live():
        if it["type"] != "ATTR":
            continue
        pl = it["pl"]
        if pl.get("key") in ("NET", "Global Net Name", "Name") and pl.get("value") in mapping:
            pl["value"] = mapping[pl["value"]]
            n += 1
    return n


def apply_set_values(model: RecModel, values: dict[str, str]) -> int:
    """改器件值（按位号定位，改 Value / Name 属性）。返回改动的器件数。"""
    n = 0
    by_ref = model.comps_by_ref()
    for ref, new in (values or {}).items():
        comp = by_ref.get(ref)
        if comp is None:
            continue
        a = model.attrs(comp["id"])
        changed = False
        for key in ("Value", "Name"):
            it = a.get(key)
            if it is None or it["pl"].get("value") in (None, ""):
                continue
            if it["pl"]["value"] != new:
                it["pl"]["value"] = new
                changed = True
        n += int(changed)
    return n


def prune_orphan_lines(model: RecModel) -> int:
    """去掉 lineGroup 指向不存在 WIRE 的孤立 LINE 记录。"""
    wire_ids = {it["id"] for it in model.live() if it["type"] == "WIRE"}
    n = 0
    for it in list(model.live()):
        if it["type"] == "LINE" and it["pl"].get("lineGroup") not in wire_ids:
            model.dead.add(("LINE", it["id"]))
            n += 1
    return n


def _drop_floating_flags(model: RecModel, kept_pts: set[tuple[float, float]],
                         kept_comp_pts: set[tuple[float, float]]) -> int:
    n = 0
    for it in list(model.comps()):
        if "Global Net Name" not in model.attrs(it["id"]):
            continue
        pt = (float(it["pl"].get("x") or 0), float(it["pl"].get("y") or 0))
        if pt in kept_pts or pt in kept_comp_pts:
            continue
        model.remove_comp(it["id"])
        n += 1
    return n


def _kept_points(model: RecModel, ir, page_key: str, drop_ids: set[str]):
    """删除后仍被「活导线」或「活器件引脚」占用的坐标集合。

    用模型里**活着的 LINE 记录**（不是 IR 的原始导线）算坐标，这样剪掉的
    线段不会被误当成还在。
    """
    live_wires = {it["id"] for it in model.live() if it["type"] == "WIRE"}
    kept_wire_pts: set[tuple[float, float]] = set()
    for it in model.live():
        if it["type"] != "LINE" or it["pl"].get("lineGroup") not in live_wires:
            continue
        pl = it["pl"]
        kept_wire_pts.add((float(pl.get("startX") or 0), float(pl.get("startY") or 0)))
        kept_wire_pts.add((float(pl.get("endX") or 0), float(pl.get("endY") or 0)))
    kept_comp_pts: set[tuple[float, float]] = set()
    for part in ir.parts:
        if part.page != page_key or part.primitive_id in drop_ids:
            continue
        if part.kind not in ("component", "sheet"):
            continue
        for q in part.pins:
            kept_comp_pts.add((float(q.x), float(q.y)))
    return kept_wire_pts, kept_comp_pts


def strip_net_ties(model: RecModel, ir, page_key: str) -> dict[str, int]:
    """删掉 2 脚网络短接符（Short-Symbol）并清掉它专用的无网名短线。

    短接符在源工程里只是「把两条网名并成一个网络」的记号；导到目标工程后
    两侧网名已经合并/重命名，短接符本身没有意义，留着只会让图面出现孤立符号。

    处理方式：
    * 短接符两个脚各自接的导线：若整根线**不碰任何真器件引脚**（纯网名 stub /
      无网名短线）→ 整根删；
    * 其余导线：只剪掉接到短接符脚的那一段，**但必须保证剪完以后这根线
      还有线段、并且还挂在器件引脚或旗标上、网名不会丢**；否则整根保留
      （留着一段悬空线头，但连接和网名都还在）；
    * 短接符器件本身删除；最后清掉失去锚点的电源旗标。
    """
    tie_ids = {p.primitive_id for p in ir.parts
               if p.page == page_key and p.kind == "sheet" and len(p.pins) == 2}
    if not tie_ids:
        return {"ties": 0, "drop_wires": 0, "cut_segments": 0, "float_flags": 0,
                "trim_segments": 0}

    _, part_pins, wire_vertices = page_geometry(ir, page_key)
    comp_pin_pts: dict[str, set[tuple[float, float]]] = {}
    flag_pts: set[tuple[float, float]] = set()
    for part in ir.parts:
        if part.page != page_key:
            continue
        if part.kind == "component":
            comp_pin_pts[part.primitive_id] = {(float(q.x), float(q.y)) for q in part.pins}
        elif part.kind == "flag":
            for q in part.pins:
                flag_pts.add((float(q.x), float(q.y)))
    all_comp_pts = set()
    for pts in comp_pin_pts.values():
        all_comp_pts |= pts

    tie_pts: set[tuple[float, float]] = set()
    for cid in tie_ids:
        for _num, x, y in part_pins.get(cid, ()):
            tie_pts.add((float(x), float(y)))

    def touches_comp(wid: str) -> bool:
        return bool(wire_vertices.get(wid, set()) & all_comp_pts)

    drop_wires: set[str] = set()
    for wid, verts in wire_vertices.items():
        if not (verts & tie_pts):
            continue
        # 只碰短接符、不碰真器件的导线都是「网名 stub」：短接符去掉后它们只是
        # 悬在空中的标签，整根删掉（另一侧网名仍由器件/旗标自己的标签承载）。
        if not touches_comp(wid):
            drop_wires.add(wid)

    for wid in drop_wires:
        model.remove_wire(wid)
    for cid in tie_ids:
        model.remove_comp(cid)

    # 按导线分组取 LINE，试剪后检查「还挂得上东西」才真剪
    lines_by_wire: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in model.live():
        if it["type"] == "LINE":
            lines_by_wire[it["pl"].get("lineGroup")].append(it)

    def seg_pts(it: dict[str, Any]):
        pl = it["pl"]
        return ((float(pl.get("startX") or 0), float(pl.get("startY") or 0)),
                (float(pl.get("endX") or 0), float(pl.get("endY") or 0)))

    named_wires = {it["pl"].get("parentId") for it in model.live()
                   if it["type"] == "ATTR" and it["pl"].get("key") == "NET"}

    cut = 0
    for wid, segs in lines_by_wire.items():
        if wid in drop_wires:
            continue
        hit = [s for s in segs if set(seg_pts(s)) & tie_pts]
        if not hit:
            continue
        remain = [s for s in segs if s not in hit]
        if not remain:
            continue
        remain_pts: set[tuple[float, float]] = set()
        for s in remain:
            remain_pts.update(seg_pts(s))
        if not (remain_pts & (all_comp_pts | flag_pts)):
            continue
        has_name = wid in named_wires or bool(remain_pts & flag_pts)
        if not has_name:
            continue
        for s in hit:
            model.dead.add(("LINE", s["id"]))
            cut += 1
        if not any(it["type"] == "LINE" and it["pl"].get("lineGroup") == wid
                   for it in model.live()):
            model.remove_wire(wid)

    kept_pts, kept_comp_pts = _kept_points(model, ir, page_key, tie_ids)
    nflag = _drop_floating_flags(model, kept_pts, kept_comp_pts)
    ntrim = trim_loose_wire_ends(model, ir, page_key, tie_ids)
    return {"ties": len(tie_ids), "drop_wires": len(drop_wires),
            "cut_segments": cut, "float_flags": nflag, "trim_segments": ntrim}


def trim_loose_wire_ends(model: RecModel, ir, page_key: str,
                         exclude_ids: set[str] | None = None) -> int:
    """剪掉导线末端的死头线段。

    删掉短接符/器件后，原来的导线常剩下「一头挂在引脚上、另一头悬空」的
    短段。处理规则：
    * 有线段可剪且剪完还有剩余线段 → 只剪悬空那段（网名/连接都保留）；
    * 剪完仍有悬空端、且这根线**没有网名** → 整根删掉（它只是死头）；
    * 有网名的线即使只剩一段也不整根删（网名就是连接本身）。
    返回剪掉/删掉的线段数。
    """
    exclude = set(exclude_ids or ())
    anchors: set[tuple[float, float]] = set()
    for part in ir.parts:
        if part.page != page_key or part.primitive_id in exclude:
            continue
        for q in part.pins:
            anchors.add((round(float(q.x), 4), round(float(q.y), 4)))

    def seg_pt(it: dict[str, Any], which: int) -> tuple[float, float]:
        pl = it["pl"]
        if which == 0:
            return (round(float(pl.get("startX") or 0), 4),
                    round(float(pl.get("startY") or 0), 4))
        return (round(float(pl.get("endX") or 0), 4),
                round(float(pl.get("endY") or 0), 4))

    live_wires = {it["id"] for it in model.live() if it["type"] == "WIRE"}
    segs_by_wire: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in model.live():
        if it["type"] == "LINE" and it["pl"].get("lineGroup") in live_wires:
            segs_by_wire[it["pl"]["lineGroup"]].append(it)
    named = {it["pl"].get("parentId") for it in model.live()
             if it["type"] == "ATTR" and it["pl"].get("key") == "NET"}
    pts_by_wire = {wid: {seg_pt(s, 0) for s in segs} | {seg_pt(s, 1) for s in segs}
                   for wid, segs in segs_by_wire.items()}

    def loose_points(wid: str, segs: list[dict[str, Any]]) -> set[tuple[float, float]]:
        deg: dict[tuple[float, float], int] = defaultdict(int)
        for s in segs:
            deg[seg_pt(s, 0)] += 1
            deg[seg_pt(s, 1)] += 1
        out = set()
        for pt, d in deg.items():
            if d != 1 or pt in anchors:
                continue
            if any(pt in p for w, p in pts_by_wire.items() if w != wid):
                continue
            out.add(pt)
        return out

    total = 0
    for wid, segs in list(segs_by_wire.items()):
        remaining = list(segs)
        removed: list[dict[str, Any]] = []
        while remaining:
            loose = loose_points(wid, remaining)
            if not loose:
                break
            drop = [s for s in remaining
                    if seg_pt(s, 0) in loose or seg_pt(s, 1) in loose]
            if len(drop) >= len(remaining):
                break
            remaining = [s for s in remaining if s not in drop]
            removed.extend(drop)
        still_loose = loose_points(wid, remaining) if remaining else set()
        if remaining and still_loose and wid not in named:
            model.remove_wire(wid)
            total += len(segs)
            continue
        for s in removed:
            model.dead.add(("LINE", s["id"]))
        total += len(removed)
    return total


def drop_components(model: RecModel, ir, page_key: str, refs: list[str]) -> dict[str, int]:
    """删指定器件，连同只属于它们的导线与失去锚点的旗标。"""
    by_ref = model.comps_by_ref()
    drop_ids = {by_ref[r]["id"] for r in refs if r in by_ref}
    if not drop_ids:
        return {"dropped_parts": 0, "dropped_wires": 0, "float_flags": 0}

    _, part_pins, wire_vertices = page_geometry(ir, page_key)
    dropped_pins: set[tuple[float, float]] = set()
    for pid in drop_ids:
        dropped_pins |= {(float(x), float(y)) for _n, x, y in part_pins.get(pid, ())}
    kept_pins: set[tuple[float, float]] = set()
    for part in ir.parts:
        if part.page != page_key or part.kind != "component" or part.primitive_id in drop_ids:
            continue
        kept_pins |= {(float(q.x), float(q.y)) for q in part.pins}

    drop_wires = set()
    for wid, verts in wire_vertices.items():
        if not (verts & dropped_pins):
            continue
        if verts & kept_pins:
            continue
        drop_wires.add(wid)

    for cid in drop_ids:
        model.remove_comp(cid)
    for wid in drop_wires:
        model.remove_wire(wid)

    kept_pts, kept_comp_pts = _kept_points(model, ir, page_key, drop_ids)
    nflag = _drop_floating_flags(model, kept_pts, kept_comp_pts)
    ntrim = trim_loose_wire_ends(model, ir, page_key, drop_ids)
    return {"dropped_parts": len(drop_ids), "dropped_wires": len(drop_wires),
            "float_flags": nflag, "trim_segments": ntrim}


def rename_nets_at_pins(model: RecModel, ir, page_key: str,
                        pin_nets: dict[str, dict[str, str]]) -> dict[str, int]:
    """按器件引脚改网名：把接在该引脚上的导线/旗标改到目标网。

    ``pin_nets`` = ``{ref: {pin_name_or_number: new_net}}``；同名多脚（如
    VCCO_35 有 6 个脚）会全部改。
    """
    n_wire = n_flag = 0
    parts_by_ref: dict[str, list[Any]] = defaultdict(list)
    for part in ir.parts:
        if part.page == page_key and part.kind == "component":
            parts_by_ref[part.ref].append(part)
    page_wires = []
    for w in ir.wires:
        if w.page != page_key:
            continue
        pts = {(float(a[0]), float(a[1])) for a, b in w.segments}
        pts |= {(float(b[0]), float(b[1])) for a, b in w.segments}
        page_wires.append((w, pts))

    for ref, pin_map in (pin_nets or {}).items():
        parts = parts_by_ref.get(ref, [])
        if not parts:
            continue
        for pin_key, new_net in pin_map.items():
            hit_pts: set[tuple[float, float]] = set()
            for part in parts:
                for q in part.pins:
                    if q.name == pin_key or q.number == pin_key:
                        hit_pts.add((float(q.x), float(q.y)))
            if not hit_pts:
                continue
            for w, pts in page_wires:
                if not (pts & hit_pts):
                    continue
                for it in model.live():
                    if it["type"] == "ATTR" and it["pl"].get("parentId") == w.id \
                            and it["pl"].get("key") == "NET" \
                            and it["pl"].get("value") != new_net:
                        it["pl"]["value"] = new_net
                        n_wire += 1
                for part in ir.parts:
                    if part.page != page_key or part.kind != "flag":
                        continue
                    if (float(part.x), float(part.y)) not in pts:
                        continue
                    for it in model.live():
                        if it["type"] == "ATTR" and it["pl"].get("parentId") == part.primitive_id \
                                and it["pl"].get("key") in ("Global Net Name", "Name") \
                                and it["pl"].get("value") != new_net:
                            it["pl"]["value"] = new_net
                            n_flag += 1
    return {"wire_labels": n_wire, "flags": n_flag}


# ---------------------------------------------------------------------------
# 位号 / id 重排
# ---------------------------------------------------------------------------


_REF_RE = re.compile(r"^([A-Za-z]+)(\d+)$")


def collect_refs(items: list[dict[str, Any]]) -> list[str]:
    refs = []
    for it in items:
        if it["type"] == "ATTR" and it["pl"].get("key") == "Designator":
            v = it["pl"].get("value")
            if v:
                refs.append(str(v))
    return refs


def plan_ref_map(src_refs_by_page: list[list[str]], target_refs: set[str],
                 offset: int = 50) -> dict[str, str]:
    """给导入器件分配不与目标冲突的位号。

    规则：某个前缀只要有一个位号与目标已有位号冲突，就把该前缀**整组**重编，
    起点 = 目标该前缀最大号 + offset，保持成片连续、便于追溯。
    """
    tgt_max: dict[str, int] = defaultdict(int)
    for r in target_refs:
        m = _REF_RE.match(r or "")
        if m:
            tgt_max[m.group(1)] = max(tgt_max[m.group(1)], int(m.group(2)))
    all_src = [r for refs in src_refs_by_page for r in refs]
    renumber_prefixes = set()
    for r in all_src:
        if r in target_refs:
            m = _REF_RE.match(r)
            if m:
                renumber_prefixes.add(m.group(1))

    mapping: dict[str, str] = {}
    next_num: dict[str, int] = {}
    used = set(target_refs)
    for refs in src_refs_by_page:
        for r in refs:
            m = _REF_RE.match(r)
            if not m:
                continue
            prefix = m.group(1)
            if prefix not in renumber_prefixes or r in mapping:
                continue
            if prefix not in next_num:
                next_num[prefix] = tgt_max.get(prefix, 0) + offset
            while True:
                cand = f"{prefix}{next_num[prefix]}"
                next_num[prefix] += 1
                if cand not in used:
                    break
            used.add(cand)
            mapping[r] = cand
    # 没有数字后缀的位号（例如 POWER、VCM）：与目标撞名时加 _<n> 后缀
    for refs in src_refs_by_page:
        for r in refs:
            if _REF_RE.match(r) or r in mapping or r not in target_refs:
                continue
            k = 1
            while f"{r}_{k}" in used:
                k += 1
            cand = f"{r}_{k}"
            used.add(cand)
            mapping[r] = cand
    return mapping


def apply_ref_map(model: RecModel, mapping: dict[str, str]) -> int:
    n = 0
    for it in model.live():
        if it["type"] == "ATTR" and it["pl"].get("key") == "Designator":
            v = it["pl"].get("value")
            if v in mapping:
                it["pl"]["value"] = mapping[v]
                n += 1
    return n


def renumber_unique_ids(model: RecModel, start: int, prefix: str = "gge") -> int:
    n = start
    for it in model.live():
        if it["type"] == "ATTR" and it["pl"].get("key") == "Unique ID":
            n += 1
            it["pl"]["value"] = f"{prefix}{n}"
    return n


def remap_source_ids(items: list[dict[str, Any]], page_seed: str) -> None:
    """给导入记录生成新的页内唯一 id，并修正 parentId / lineGroup / groupId。"""

    def nid(typ: str, old: str) -> str:
        h = hashlib.sha1(f"{page_seed}:{typ}:{old}".encode("utf-8")).hexdigest()[:12]
        return "s" + h

    idmap = {}
    for it in items:
        if it["id"] is None:
            continue
        idmap[it["id"]] = nid(it["type"], it["id"])

    def mp(val: str) -> str:
        if val in idmap:
            return idmap[val]
        if isinstance(val, str) and "-" in val:
            base, _, rest = val.partition("-")
            if base in idmap:
                return idmap[base] + "-" + rest
        return val

    for it in items:
        if it["id"] in idmap:
            it["id"] = idmap[it["id"]]
        pl = it["pl"]
        if isinstance(pl, dict):
            for key in ("parentId", "lineGroup"):
                if isinstance(pl.get(key), str):
                    pl[key] = mp(pl[key])
            if isinstance(pl.get("groupId"), str) and pl["groupId"]:
                pl["groupId"] = mp(pl["groupId"])


# ---------------------------------------------------------------------------
# 页文件写入
# ---------------------------------------------------------------------------


def _doc_slices(src_path: str, existing_uuids: set[str]) -> tuple[list[str], list[str]]:
    lines, blocks, _pb = _read_page(src_path)
    out: list[str] = []
    added: list[str] = []
    have = set(existing_uuids)
    for i, b in enumerate(blocks):
        if b.doc_type not in ("SYMBOL", "DEVICE", "FOOTPRINT", "BLOB"):
            continue
        uid = b.uuid
        if uid in have:
            continue
        have.add(uid)
        out.extend(_slice_block(lines, blocks, i))
        added.append(f"{b.doc_type}:{uid}")
    return out, added


def write_page(page_path: str, items: list[dict[str, Any]],
               extra_slices: list[str] | None = None) -> None:
    """重写页文件：保留非页内嵌文档，附加 extra_slices，页块按 items 重建。"""
    lines, blocks, pb = _read_page(page_path)
    page_idx = next(i for i, b in enumerate(blocks) if b.doc_type == "SCH_PAGE")
    out: list[str] = []
    for i, b in enumerate(blocks):
        if i == page_idx:
            continue
        out.extend(_slice_block(lines, blocks, i))
    if extra_slices:
        out.extend(extra_slices)
    head = dict(pb.head)
    out.append(W._dochead_line(1, head))
    ticket = 1
    for it in items:
        ticket += 1
        out.append(W.record_line(it["type"], ticket, it["id"], it["pl"]))
    text = "\n".join(out) + "\n"
    tmp = page_path + ".schcopy.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    os.replace(tmp, page_path)


def _page_uuid(path: str) -> str:
    _lines, _blocks, pb = _read_page(path)
    return str((pb.head or {}).get("uuid") or "")


def _patch_index_title(project_path: str, page_uuid: str, title: str,
                       z_index: int | None = None) -> None:
    with open(project_path, encoding="utf-8") as fh:
        idx = json.load(fh)
    sh = (idx.get("profile", {}).get("sheets") or {}).get(page_uuid)
    if sh is None:
        raise RuntimeError("索引里找不到新页 uuid " + page_uuid)
    sh["title"] = title
    if z_index is not None:
        sh["zIndex"] = z_index
    tmp = project_path + ".schcopy.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        json.dump(idx, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, project_path)


def _max_z_index(project_path: str) -> int:
    with open(project_path, encoding="utf-8") as fh:
        idx = json.load(fh)
    vals = [int(v.get("zIndex") or 0) for v in (idx.get("profile", {}).get("sheets") or {}).values()]
    return max(vals, default=0)


def _set_page_number(items: list[dict[str, Any]], number: int) -> None:
    for it in items:
        if it["type"] == "META" and it["id"] == "META" and isinstance(it["pl"], dict):
            it["pl"]["zIndex"] = number
        if it["type"] == "ATTR" and it["pl"].get("key") == "@Page No":
            it["pl"]["value"] = str(number)


def _set_page_title(items: list[dict[str, Any]], title: str) -> None:
    for it in items:
        if it["type"] == "META" and it["id"] == "META" and isinstance(it["pl"], dict):
            it["pl"]["title"] = title
        if it["type"] == "ATTR" and it["pl"].get("key") == "@Page Name":
            it["pl"]["value"] = title


def _frame_dims(block: logdoc.DocBlock) -> dict[str, Any]:
    st = block.state()
    attrs: dict[str, dict[str, Any]] = {}
    for (t, i), v in st.items():
        if t == "ATTR" and isinstance(v, dict) and v.get("parentId"):
            attrs.setdefault(v["parentId"], {})[v.get("key")] = v.get("value")
    for (t, i), v in st.items():
        if t == "COMPONENT" and isinstance(v, dict):
            a = attrs.get(i, {})
            if "Page Size" in a and "Symbol" in a:
                return {k: a.get(k) for k in ("Width", "Height", "Page Size")}
    return {}


def _source_frame_id(model: RecModel) -> str | None:
    for it in model.comps():
        if "Page Size" in model.attrs(it["id"]):
            return it["id"]
    return None


# ---------------------------------------------------------------------------
# 计划与执行
# ---------------------------------------------------------------------------


@dataclass
class CopyPlan:
    target: str
    source: str
    pages: list[dict[str, Any]] = field(default_factory=list)
    target_edits: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": FORMAT,
            "target": self.target,
            "source": self.source,
            "pages": self.pages,
            "target_edits": self.target_edits,
            "warnings": self.warnings,
            "errors": self.errors,
        }


def _norm_spec(spec: dict[str, Any]) -> dict[str, Any]:
    src = spec.get("source")
    if isinstance(src, dict):
        src = src.get("project") or src.get("path") or ""
    spec = dict(spec)
    spec["source"] = str(src or "")
    return spec


def _page_specs(spec: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for p in spec.get("pages") or []:
        if not isinstance(p, dict):
            continue
        out.append({
            "title": str(p.get("title") or "").strip(),
            "source_page": str(p.get("source_page") or "").strip(),
            "net_map": dict(p.get("net_map") or {}),
            "set_values": dict(p.get("set_values") or {}),
            "strip_ties": bool(p.get("strip_ties", False)),
            "drop_refs": list(p.get("drop_refs") or []),
        })
    return out


def _resolve_page(project: Project, key_or_title: str):
    """按页 key（Schematic/P1）或页标题（P1）找页；标题重名时报错。"""
    for p in project.pages:
        if p.key == key_or_title:
            return p
    hits = [p for p in project.pages if p.page == key_or_title]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise KeyError(f"页标题 {key_or_title!r} 在多张原理图里重名，请用 page key")
    return None


def plan_copy(target: Project, spec: dict[str, Any]) -> CopyPlan:
    """只读：校验 spec，列出要新建的页。"""
    spec = _norm_spec(spec)
    plan = CopyPlan(target=target.path, source=spec["source"])
    src_path = spec["source"]
    if not src_path or not os.path.isfile(src_path):
        plan.errors.append(f"source 工程不存在：{src_path!r}")
        return plan
    src_proj = Project.open(src_path)

    titles = {p.page for p in target.pages}
    seen = set()
    for ps in _page_specs(spec):
        if not ps["title"]:
            plan.errors.append("pages[] 缺少 title")
            continue
        if ps["title"] in seen:
            plan.errors.append(f"pages[] title 重复：{ps['title']}")
        seen.add(ps["title"])
        if ps["title"] in titles:
            plan.errors.append(f"目标工程已存在页面 {ps['title']!r}")
        if not ps["source_page"]:
            plan.errors.append(f"页面 {ps['title']!r} 缺少 source_page")
            continue
        try:
            found = _resolve_page(src_proj, ps["source_page"])
        except KeyError as exc:
            plan.errors.append(str(exc))
            continue
        if found is None:
            plan.errors.append(f"源工程找不到页面 {ps['source_page']!r}")
        else:
            plan.pages.append({"title": ps["title"], "source_page": found.key,
                               "source_title": found.page})

    for te in spec.get("target") or []:
        key = str(te.get("page") or "").strip()
        try:
            found = _resolve_page(target, key)
        except KeyError as exc:
            plan.errors.append(str(exc))
            continue
        if found is None:
            plan.errors.append(f"target 页不存在：{key!r}")
        else:
            plan.target_edits.append({"page": found.key})
    return plan


def _load_source_page(src_proj: Project, ps: dict[str, Any]) -> dict[str, Any]:
    pg = _resolve_page(src_proj, ps["source_page"])
    lines, blocks, pb = _read_page(pg.path)
    items = final_items(pb)
    return {
        "page": pg, "path": pg.path, "blocks": blocks, "pb": pb,
        "items": items, "ir": build_ir(src_proj.restrict(pages=[pg.key])),
    }


def _transform_source(model: RecModel, ir, page_key: str, ps: dict[str, Any]) -> dict[str, Any]:
    info: dict[str, Any] = {}
    if ps["set_values"]:
        info["set_values"] = apply_set_values(model, ps["set_values"])
    if ps["strip_ties"]:
        info["strip_ties"] = strip_net_ties(model, ir, page_key)
    if ps["drop_refs"]:
        info["drop_refs"] = drop_components(model, ir, page_key, ps["drop_refs"])
    if ps["net_map"]:
        info["renamed"] = rename_attr_values(model, ps["net_map"])
    info["orphan_lines_pruned"] = prune_orphan_lines(model)
    return info


def _target_edit_model(proj: Project, pg, te: dict[str, Any]):
    _lines, _blocks, pb = _read_page(pg.path)
    items = final_items(pb)
    model = RecModel(items)
    ir = build_ir(proj.restrict(pages=[pg.key]))
    info: dict[str, Any] = {}
    if te.get("set_values"):
        info["set_values"] = apply_set_values(model, dict(te["set_values"]))
    if te.get("drop_refs"):
        info["drop_refs"] = drop_components(model, ir, pg.key, list(te["drop_refs"]))
    if te.get("net_map"):
        info["renamed"] = rename_attr_values(model, dict(te["net_map"]))
    if te.get("pin_nets"):
        info["pin_nets"] = rename_nets_at_pins(model, ir, pg.key, dict(te["pin_nets"]))
    info["orphan_lines_pruned"] = prune_orphan_lines(model)
    return model, info


def preview_copy(target_path: str, spec: dict[str, Any]) -> dict[str, Any]:
    """dry-run：不写文件，算出每页会做什么、位号怎么改。"""
    spec = _norm_spec(spec)
    target = Project.open(target_path)
    plan = plan_copy(target, spec)
    out: dict[str, Any] = {"format": FORMAT, "target": target_path,
                           "source": spec["source"], "pages": [], "target_edits": [],
                           "errors": list(plan.errors), "warnings": list(plan.warnings)}
    if not plan.ok:
        return out
    src_proj = Project.open(spec["source"])
    page_specs = _page_specs(spec)
    src_refs = []
    loaded = []
    for ps in page_specs:
        sd = _load_source_page(src_proj, ps)
        sd["items"] = copy.deepcopy(sd["items"])
        loaded.append((ps, sd))
        src_refs.append(collect_refs(sd["items"]))
    target_refs = {c.ref for c in build_ir(target).real_parts}
    ref_map = plan_ref_map(src_refs, target_refs, offset=int(spec.get("renumber_offset", 50)))
    out["ref_map"] = ref_map
    for ps, sd in loaded:
        model = RecModel(sd["items"])
        info = _transform_source(model, sd["ir"], sd["page"].key, ps)
        info["source_items"] = len(model.live())
        out["pages"].append({"title": ps["title"], "source_page": sd["page"].key,
                             "info": info})
    for te in spec.get("target") or []:
        pg = _resolve_page(target, str(te.get("page") or ""))
        _model, info = _target_edit_model(target, pg, te)
        out["target_edits"].append({"page": pg.key, "info": info})
    return out


def apply_copy(target_path: str, spec: dict[str, Any],
               backup_root: str | None = None) -> dict[str, Any]:
    """执行“抄电路”：建页 → 拷子文档 → 重编 → 变换 → 目标页改造 → 复验。"""
    spec = _norm_spec(spec)
    src_path = spec["source"]
    report: dict[str, Any] = {
        "format": FORMAT, "ok": False, "source": src_path, "target": target_path,
        "pages": [], "target_edits": [], "verify": {}, "errors": [], "warnings": [],
    }
    if not src_path or not os.path.isfile(src_path):
        report["errors"].append(f"source 工程不存在：{src_path!r}")
        return report

    target = Project.open(target_path)
    plan = plan_copy(target, spec)
    if not plan.ok:
        report["errors"] = list(plan.errors)
        return report
    src_proj = Project.open(src_path)
    page_specs = _page_specs(spec)

    baseline_conflicts = len(solve(build_ir(target)).conflicts)

    backup_dir = backup_root or (target_path + f".schcopy-{time.strftime('%Y%m%d-%H%M%S')}")
    if not os.path.isdir(backup_dir):
        shutil.copytree(target.root, backup_dir)
    report["backup"] = backup_dir

    # 读源页、算位号映射（映射基于「导入前」的目标位号）
    src_data: dict[str, dict[str, Any]] = {}
    src_refs_by_page: list[list[str]] = []
    for ps in page_specs:
        sd = _load_source_page(src_proj, ps)
        src_data[ps["title"]] = sd
        src_refs_by_page.append(collect_refs(sd["items"]))
    target_refs = {c.ref for c in build_ir(target).real_parts}
    ref_map = plan_ref_map(src_refs_by_page, target_refs,
                           offset=int(spec.get("renumber_offset", 50)))
    report["ref_map"] = ref_map

    uid_start = int(spec.get("unique_id_start", 6001))
    uid_prefix = str(spec.get("unique_id_prefix", "gge"))
    next_z = _max_z_index(target_path) + 1
    for ps in page_specs:
        title = ps["title"]
        sd = src_data[title]
        model = RecModel(sd["items"])
        info = _transform_source(model, sd["ir"], sd["page"].key, ps)
        apply_ref_map(model, ref_map)
        uid_start = renumber_unique_ids(model, uid_start, uid_prefix)

        frame_id = _source_frame_id(RecModel(sd["items"]))
        keep: list[dict[str, Any]] = []
        for it in model.live():
            if it["type"] in ("CANVAS", "META", "ELE_PLACEHOLDER"):
                continue
            if frame_id and it["id"] == frame_id:
                continue
            if frame_id and it["type"] == "ATTR":
                par = str(it["pl"].get("parentId") or "")
                if par == frame_id or par.startswith(frame_id + "-"):
                    continue
            keep.append(it)

        pproj = Project.open(target_path)
        page = W.create_page(pproj)
        _t_lines, t_blocks, t_pb = _read_page(page.path)
        t_items = final_items(t_pb)
        _set_page_title(t_items, title)
        _set_page_number(t_items, next_z)
        dims = _frame_dims(sd["pb"])
        for it in t_items:
            if it["type"] == "ATTR" and it["pl"].get("key") in dims:
                it["pl"]["value"] = dims[it["pl"].get("key")]
        remap_source_ids(keep, f"{title}:{_page_uuid(page.path)}")
        existing_uuids = {b.uuid for b in t_blocks if b.uuid}
        slices, added = _doc_slices(sd["path"], existing_uuids)
        write_page(page.path, t_items + keep, extra_slices=slices)
        _patch_index_title(target_path, _page_uuid(page.path), title, z_index=next_z)
        next_z += 1
        info["source_items"] = len(keep)
        info["docs_added"] = len(added)
        report["pages"].append({"title": title, "page": page.key,
                                "path": page.path, "info": info})
        print(f"created {title}: page={page.key} items={len(keep)} docs={len(added)} {info}")

    for te in spec.get("target") or []:
        proj = Project.open(target_path)
        pg = _resolve_page(proj, str(te.get("page") or ""))
        if pg is None:
            report["errors"].append(f"target 页不存在：{te.get('page')!r}")
            continue
        model, info = _target_edit_model(proj, pg, te)
        write_page(pg.path, model.live())
        report["target_edits"].append({"page": pg.key, "info": info})
        print(f"edited {pg.key}: {info}")

    report["verify"] = verify_copy(target_path, page_specs, ref_map, src_proj,
                                   baseline_conflicts=baseline_conflicts)
    report["ok"] = not report["errors"] and report["verify"].get("ok", False)
    return report


def verify_copy(target_path: str, page_specs: list[dict[str, Any]],
                ref_map: dict[str, str], src_proj: Project,
                baseline_conflicts: int = 0) -> dict[str, Any]:
    """逐导入页做连通性分组比对：源页每组引脚在目标工程里必须仍连在一起。

    比较用**分组**而不是网名：源页短接符/网名合并后名字会变，但「谁和谁相连」
    是不变量。目标网表是整工程求解的，这里只看属于该页器件的引脚。
    """
    target = Project.open(target_path)
    ir = build_ir(target)
    nl = solve(ir)
    out: dict[str, Any] = {
        "ok": True,
        "conflicts": len(nl.conflicts),
        "conflicts_before": baseline_conflicts,
        "pages": {},
    }
    if len(nl.conflicts) > baseline_conflicts:
        out["ok"] = False
        out["conflict_names"] = sorted(nl.conflicts)[:20]

    actual_groups: list[frozenset[str]] = []
    for bucket in (nl.nets.values(), nl.unnamed, nl.conflicts.values()):
        for g in bucket:
            actual_groups.append(frozenset(g))

    for ps in page_specs:
        title = ps["title"]
        pg = next((p for p in target.pages if p.page == title), None)
        if pg is None:
            out["ok"] = False
            out["pages"][title] = {"ok": False, "error": "目标页不存在"}
            continue
        page_ir = build_ir(target.restrict(pages=[pg.key]))
        page_pins = {f"{c.ref}-{q.number}" for c in page_ir.real_parts for q in c.pins}
        page_refs = {c.ref for c in page_ir.real_parts}

        src_key = ps["source_page"]
        s_ir = build_ir(src_proj.restrict(pages=[src_key]))
        s_nl = solve(s_ir)
        expected: list[frozenset[str]] = []
        for bucket in (s_nl.nets.values(), s_nl.unnamed, s_nl.conflicts.values()):
            for g in bucket:
                mapped = set()
                for x in g:
                    ref, _, pin = x.partition("-")
                    mapped.add(f"{ref_map.get(ref, ref)}-{pin}")
                mapped &= page_pins          # 被 drop_refs 删掉的引脚不参与比对
                if mapped:
                    expected.append(frozenset(mapped))

        target_groups: list[frozenset[str]] = []
        for g in actual_groups:
            sub = frozenset(x for x in g if x.partition("-")[0] in page_refs)
            if sub:
                target_groups.append(sub)

        split = []
        for eg in expected:
            if len(eg) < 2:
                continue
            if not any(eg <= tg for tg in target_groups):
                split.append(sorted(eg))
        extra = [sorted(tg) for tg in target_groups
                 if len(tg) >= 2 and not any(eg <= tg for eg in expected)]
        ok = not split
        out["pages"][title] = {
            "ok": ok,
            "expected_groups": len([g for g in expected if len(g) >= 2]),
            "target_groups": len([g for g in target_groups if len(g) >= 2]),
            "split": split[:10],
            "merged_or_extra": extra[:10],
        }
        if not ok:
            out["ok"] = False
    return out


def load_spec(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)
