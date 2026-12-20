"""小规模元件增删（patch 层的结构操作）。

只处理"少量、明确"的改动：

* ``add_part``    —— 放一颗器件（克隆已有符号），可选按网名接几条短线；
* ``delete_part`` —— 删一颗器件，并顺手删掉只连着它的悬空导线。

真正的记录生成与写后复验复用 ``edit.py``（它已经处理了 doc import、位号唯一、
分区边界、写后连通性校验与回滚）。本模块只做三件事：

1. 把"增删"翻译成 ``edit`` 的 operation 列表；
2. 给 ``add_part`` 的 ``connect`` 生成短导线（带 NET 属性，按网名并入已有网）；
3. 写后用 ``delta`` 校验 ``expect``，不符就把整页文件恢复原样。

不碰的情况：整块重排、换封装（引脚数变化）、大范围增删。那些走 ``design``。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from . import build_ir
from .delta import check_expect, diff, take
from .edit import apply_edits, plan_edits
from .geom import exit_dirs, point_seg_dist, rotated_offsets

CARDS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cards")
STRUCT_KINDS = ("add_part", "add_group", "delete_part", "connect_pin",
                "disconnect_pin", "rewire_pin", "trim_wire")
STUB = 10.0            # 引出短线长度
PIN_TOL = 0.8          # 判定引脚落在导线上


@dataclass
class BuildResult:
    edit_spec: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    deletions: list[str] = field(default_factory=list)


def _find_region(ir, page: str, ref: str):
    regions = [r for r in ir.regions if r.page == page]
    if ref:
        for r in regions:
            if ref in (r.id, r.label):
                return r
        return None
    if len(regions) == 1:
        return regions[0]
    return None


def _pin_world(part, x: float, y: float, rotation: float, mirror: bool):
    offs = rotated_offsets(part, rotation, mirror)
    return {str(num): (x + dx, y + dy) for num, (dx, dy) in offs.items()}, offs


def _stub(pin_xy, dxy):
    """从引脚向外引一小段（水平或垂直），返回 [起点, 终点]。

    ``dxy`` 是**出线方向**（单位轴向量，来自 ``geom.exit_dirs``）。
    不能拿"引脚相对本体的偏移"当方向——U101 的左侧引脚偏移是 (-85, 105)，
    偏移更大的 y 分量会导致向上引出，正好撞上正上方的相邻引脚（U101.1 = +3V3）。
    """
    px, py = pin_xy
    dx, dy = dxy
    if abs(dx) >= abs(dy) and dx != 0:
        return [px, py], [px + (STUB if dx > 0 else -STUB), py]
    if dy != 0:
        return [px, py], [px, py + (STUB if dy > 0 else -STUB)]
    return [px, py], [px + STUB, py]


def _wire_touches(wire, xy, tol: float = PIN_TOL) -> bool:
    for (x1, y1), (x2, y2) in wire.segments:
        if point_seg_dist(xy, (x1, y1), (x2, y2)) <= tol:
            return True
    return False


def _other_pin_positions(ir, page: str, skip_ref: str):
    out = []
    for p in ir.parts:
        if p.page != page or p.ref == skip_ref:
            continue
        offs = rotated_offsets(p, p.rotation, p.mirror)
        for pin in p.pins:
            dx, dy = offs[pin.number]
            out.append((p.x + dx, p.y + dy))
    return out


def _pin_xy(part, pno: str):
    """引脚世界坐标；引脚号不存在时返回 None。"""
    offs = rotated_offsets(part, part.rotation, part.mirror)
    if pno not in offs:
        return None
    dx, dy = offs[pno]
    return (part.x + dx, part.y + dy)


def _wires_at_pin(ir, page: str, xy):
    return [w for w in ir.wires if w.page == page and _wire_touches(w, xy)]


def _touches_other_real_pin(w, ir, page: str, ref: str, pno: str):
    """导线还连着别的是真器件引脚吗（不含目标脚和电源旗标）？返回那个脚。"""
    for c in ir.parts:
        if c.page != page or not c.is_real:
            continue
        offs = rotated_offsets(c, c.rotation, c.mirror)
        for q in c.pins:
            if c.ref == ref and q.number == pno:
                continue
            dx, dy = offs[q.number]
            if _wire_touches(w, (c.x + dx, c.y + dy)):
                return f"{c.ref}.{q.number}"
    return None


# ---------------------------------------------------------------------------
# 导线剪枝：删掉通向被删器件的悬空段，保留仍连着其他引脚/导线的部分
# ---------------------------------------------------------------------------


def _pt_key(p):
    return (round(float(p[0]), 3), round(float(p[1]), 3))


def _split_at_anchors(a, b, anchors):
    """把一条线段按落在它上面的锚点切开（锚点可能在线段中间）。"""
    pts = {_pt_key(a), _pt_key(b)}
    for anc in anchors:
        if point_seg_dist(anc, (a[0], a[1]), (b[0], b[1])) <= PIN_TOL:
            pts.add(_pt_key(anc))
    dx, dy = b[0] - a[0], b[1] - a[1]
    L2 = dx * dx + dy * dy
    if L2 < 1e-9:
        return []
    ordered = sorted(pts, key=lambda p: ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2)
    return [(x, y) for x, y in zip(ordered, ordered[1:]) if x != y]


def _prune_leaves(segments, anchors):
    """反复剪掉"非锚点叶子"，得到导线仍然必要的部分。

    ``anchors`` 是必须保持连接的点（其他器件引脚、其他导线的接触点）。
    返回 ``(path, changed)``：``path`` 是保留的折线顶点序列（``None`` = 整条可删）；
    ``changed=False`` 表示没剪掉任何东西（原样保留）。
    """
    anchor_keys = {_pt_key(a) for a in anchors}
    adj: dict = {}
    for a, b in segments:
        for x, y in _split_at_anchors(a, b, anchors):
            adj.setdefault(x, set()).add(y)
            adj.setdefault(y, set()).add(x)

    removed = False
    changed = True
    while changed:
        changed = False
        for v in list(adj):
            if v in anchor_keys:
                continue
            if len(adj[v]) == 1:
                u = next(iter(adj[v]))
                adj[u].discard(v)
                del adj[v]
                removed = True
                changed = True

    if not removed:
        return None, False
    edges = sum(len(ns) for ns in adj.values()) // 2
    if edges == 0:
        return None, True
    if any(len(ns) > 2 for ns in adj.values()):
        return None, False        # 有分支，放弃自动裁剪
    start = next((v for v in adj if len(adj[v]) == 1), None)
    if start is None:
        return None, False        # 环，放弃
    path = [start]
    prev, cur = None, start
    while True:
        nxt = [u for u in adj[cur] if u != prev]
        if not nxt:
            break
        prev, cur = cur, nxt[0]
        path.append(cur)
    if len(path) < 2:
        return None, True
    return path, True


def _wire_anchors(ir, page: str, w, skip_ref: str = ""):
    """导线上的锚点：其他器件（含旗标）引脚、其他导线的端点。"""
    out = []
    for c in ir.parts:
        if c.page != page or not c.ref:
            continue
        if skip_ref and c.ref == skip_ref:
            continue
        offs = rotated_offsets(c, c.rotation, c.mirror)
        for q in c.pins:
            dx, dy = offs[q.number]
            xy = (c.x + dx, c.y + dy)
            if _wire_touches(w, xy):
                out.append(xy)
    for w2 in ir.wires:
        if w2.page != page or w2.id == w.id:
            continue
        for a, b in w2.segments:
            for pt in (a, b):
                if _wire_touches(w, pt):
                    out.append(pt)
    return out


# ---------------------------------------------------------------------------
# 小块模板布局：模板定位置/朝向，自动找空位，组内连实线
# ---------------------------------------------------------------------------


def _seg_bbox_hit(a, b, c, d, eps: float = 0.5) -> bool:
    """两条轴对齐线段是否相交（用包围盒判定，轴对齐时等价）。"""
    return (min(a[0], b[0]) <= max(c[0], d[0]) + eps
            and min(c[0], d[0]) <= max(a[0], b[0]) + eps
            and min(a[1], b[1]) <= max(c[1], d[1]) + eps
            and min(c[1], d[1]) <= max(a[1], b[1]) + eps)


def _find_free_spot(ir, page: str, region, frag_bbox, margin: float = 14.0,
                    step: float = 20.0, pad: float = 8.0):
    """在分区内找一块不与现有器件/导线重叠的位置（返回新 bbox 的中心）。"""
    from .geom import abs_rect, body_bbox

    occ = []
    for c in ir.parts:
        if c.page != page:
            continue
        bb = body_bbox(c, c.rotation, c.mirror)
        if bb is None:
            continue
        b = abs_rect(bb, c.x, c.y)
        occ.append((b[0] - pad, b[1] - pad, b[2] + pad, b[3] + pad))
    for wobj in ir.wires:
        if wobj.page != page:
            continue
        for a, b in wobj.segments:
            occ.append((min(a[0], b[0]) - pad, min(a[1], b[1]) - pad,
                        max(a[0], b[0]) + pad, max(a[1], b[1]) + pad))

    w = frag_bbox[2] - frag_bbox[0]
    h = frag_bbox[3] - frag_bbox[1]
    x_lo = region.x1 + margin + w / 2.0
    x_hi = region.x2 - margin - w / 2.0
    y_lo = region.y1 + margin + h / 2.0
    y_hi = region.y2 - margin - h / 2.0
    if x_lo > x_hi or y_lo > y_hi:
        return None

    y = y_lo
    while y <= y_hi + 1e-6:
        x = x_lo
        while x <= x_hi + 1e-6:
            cand = (x - w / 2.0, y - h / 2.0, x + w / 2.0, y + h / 2.0)
            if not any(cand[0] < o[2] and o[0] < cand[2]
                       and cand[1] < o[3] and o[1] < cand[3] for o in occ):
                return (x, y)
            x += step
        y += step
    return None



def _emit_pin_net(ops: list[dict], ir, net: str, a, b, rlabel: str) -> None:
    """把一个引脚接到网：电源/地网优先用**旗标**（工程里有该网的旗标符号时）。

    习惯上电源/地用旗标符号（GND、+3V3 那种）：

    * 导线只画到旗标处，**不带 NET 属性**——网名由旗标自身给出；
    * 旗标旋转用 `patterns.flag_rotation(net, dx, dy)`，方向是**从连线端点到旗标**。

    没有对应旗标符号的网（或普通信号网）仍用导线上的 NET 属性。
    """
    from .patterns import flag_rotation, is_power

    net = str(net or "").strip()
    if net and is_power(net) and any(f.value == net for f in ir.flags):
        ops.append({"op": "add_wire", "points": [a, b], "region": rlabel})
        ops.append({"op": "add_flag", "template": net, "net": net,
                    "x": b[0], "y": b[1],
                    "rotation": flag_rotation(net, b[0] - a[0], b[1] - a[1]),
                    "region": rlabel})
        return
    ops.append({"op": "add_wire", "points": [a, b], "net": net,
                "region": rlabel})


def build_edit_spec(project, spec: dict[str, Any]) -> BuildResult:
    """把 patch 的增删操作翻译成 edit 的 operations。"""
    res = BuildResult()
    page = str(spec.get("page") or "")
    ir = build_ir(project)
    default_region = str(spec.get("region") or "")
    ops: list[dict[str, Any]] = []
    res.edit_spec = {"page": page, "operations": ops}

    if not page:
        res.errors.append("缺少 page")
        return res

    for i, raw in enumerate(spec.get("ops") or []):
        kind = str(raw.get("kind") or "")
        if kind == "add_part":
            ref = str(raw.get("ref") or "").strip()
            tpl_ref = str(raw.get("template") or "").strip()
            tpl = ir.part_by_ref(tpl_ref) if tpl_ref else None
            if tpl is None and ref:
                # 没给 template：按 value 找同型号的现成器件
                want = str(raw.get("value") or "")
                tpl = next((p for p in ir.parts
                            if p.is_real and p.page == page and p.value == want), None)
            if tpl is None:
                res.errors.append(f"ops[{i}] add_part 找不到可克隆的模板（template={tpl_ref!r}）")
                continue
            if not ref:
                res.errors.append(f"ops[{i}] add_part 需要 ref")
                continue
            region = _find_region(ir, page, str(raw.get("region") or default_region))
            if region is None:
                res.errors.append(f"ops[{i}] 找不到分区（region={raw.get('region')!r}）")
                continue
            try:
                x, y = float(raw.get("x")), float(raw.get("y"))
            except (TypeError, ValueError):
                res.errors.append(f"ops[{i}] add_part 需要数值 x/y")
                continue
            rotation = float(raw.get("rotation", tpl.rotation) or 0)
            mirror = bool(raw.get("mirror", tpl.mirror))
            value = raw.get("value", tpl.value)
            rlabel = region.label or region.id
            ops.append({"op": "add_component", "template": tpl_ref, "ref": ref,
                        "value": value, "x": x, "y": y, "rotation": rotation,
                        "mirror": mirror, "region": rlabel})
            connect = raw.get("connect") or {}
            if connect:
                pins, _offs = _pin_world(tpl, x, y, rotation, mirror)
                dirs = exit_dirs(tpl, rotation, mirror)
                for pin_no, net in connect.items():
                    if str(pin_no) not in pins:
                        res.errors.append(
                            f"ops[{i}] {ref} 没有引脚 {pin_no}（模板引脚：{sorted(pins)}）")
                        continue
                    a, b = _stub(pins[str(pin_no)], dirs[str(pin_no)])
                    if not (region.contains(*a) and region.contains(*b)):
                        res.errors.append(
                            f"ops[{i}] {ref}.{pin_no} 的引出线落在分区外 "
                            f"({a} → {b})")
                        continue
                    _emit_pin_net(ops, ir, str(net), a, b, rlabel)

        elif kind == "add_group":
            # 小块新增走模板：位置/朝向由模板算，自动找空位，组内连实线。
            tpl_name = str(raw.get("template") or "").strip()
            slots = raw.get("slots") or {}
            group_nets = raw.get("nets") or {}
            if not tpl_name or not isinstance(slots, dict) or not slots:
                res.errors.append(f"ops[{i}] add_group 需要 template 与 slots")
                continue
            region = _find_region(ir, page, str(raw.get("region") or default_region))
            if region is None:
                res.errors.append(f"ops[{i}] 找不到分区（region={raw.get('region')!r}）")
                continue
            rlabel = region.label or region.id

            from .design import DesignComponent
            from .templates import TemplateError, net_pin_groups, plan_layout

            symbol_map = raw.get("symbol") or {}
            value_map = raw.get("value") or {}
            comps = []
            bad = False
            for ref, _slotname in slots.items():
                ref = str(ref).strip()
                if ir.part_by_ref(ref):
                    res.errors.append(f"ops[{i}] add_group 位号已存在：{ref}")
                    bad = True
                    continue
                sym = str(symbol_map.get(ref) or "").strip()
                part = ir.part_by_ref(sym) if sym else None
                if part is None or not part.is_real:
                    res.errors.append(
                        f"ops[{i}] {ref} 需要 symbol（工程里已有的可克隆器件）")
                    bad = True
                    continue
                val = value_map.get(ref, part.value)
                comps.append(DesignComponent(
                    ref=ref, template=sym, value=str(val), part=part,
                    rotation=float(part.rotation or 0), bbox=(0, 0, 0, 0),
                    mirror=bool(part.mirror)))
            if bad:
                continue

            group_spec = {"label": raw.get("label") or f"grp{i}",
                          "template": tpl_name, "slots": dict(slots),
                          "place": raw.get("place") or "right"}
            try:
                lr = plan_layout([group_spec], comps, group_nets, region,
                                 net_groups=net_pin_groups(ir, page=page))
            except TemplateError as exc:
                res.errors.append(f"ops[{i}] 模板布局失败：{exc}")
                continue
            res.warnings.extend(w for w in lr.warnings if w not in res.warnings)
            frag = lr.plans[0].fragment
            fb = frag.bbox

            at = raw.get("at")
            if at is not None:
                try:
                    cx, cy = float(at[0]), float(at[1])
                except (TypeError, ValueError, IndexError):
                    res.errors.append(f"ops[{i}] at 需为 [x, y]")
                    continue
            else:
                spot = _find_free_spot(ir, page, region, fb)
                if spot is None:
                    res.errors.append(
                        f"ops[{i}] 分区里找不到放得下这块电路的空位")
                    continue
                cx, cy = spot
                res.warnings.append(f"ops[{i}] add_group 放在空位 ({cx:g},{cy:g})")
            dx = cx - (fb[0] + fb[2]) / 2.0
            dy = cy - (fb[1] + fb[3]) / 2.0

            placed = {}
            for c in frag.comps:
                x, y = c.x + dx, c.y + dy
                placed[c.ref] = (c.part, x, y, float(c.rotation or 0),
                                 bool(c.mirror))
                ops.append({"op": "add_component", "template": c.template,
                            "ref": c.ref, "value": c.value,
                            "x": x, "y": y,
                            "rotation": float(c.rotation or 0),
                            "mirror": bool(c.mirror), "region": rlabel})

            # 引脚坐标表（已有器件 + 新组）
            pin_points = []
            for c in ir.parts:
                if c.page != page or not c.is_real:
                    continue
                offs = rotated_offsets(c, c.rotation, c.mirror)
                for q in c.pins:
                    d = offs[q.number]
                    pin_points.append((f"{c.ref}.{q.number}",
                                       (c.x + d[0], c.y + d[1])))
            for ref, (part, x, y, rot, mir) in placed.items():
                offs = rotated_offsets(part, rot, mir)
                for q in part.pins:
                    d = offs[q.number]
                    pin_points.append((f"{ref}.{q.number}",
                                       (x + d[0], y + d[1])))
            pin_pos = dict(pin_points)
            wires_now = [seg for w in ir.wires if w.page == page
                         for seg in w.segments]

            for netname, pins in (group_nets or {}).items():
                inside = [str(p) for p in (pins or [])
                          if str(p).split(".")[0] in placed]
                if not inside:
                    continue
                if len(inside) == 1:
                    key = inside[0]
                    ref_i, pno_i = key.split(".", 1)
                    part_i, _xi, _yi, rot_i, mir_i = placed[ref_i]
                    dirs = exit_dirs(part_i, rot_i, mir_i)
                    a, b = _stub(pin_pos[key], dirs[pno_i])
                    if not (region.contains(*a) and region.contains(*b)):
                        res.errors.append(
                            f"ops[{i}] {key} 的引出线落在分区外 ({a} → {b})")
                        continue
                    _emit_pin_net(ops, ir, str(netname), a, b, rlabel)
                    continue

                for k in range(len(inside) - 1):
                    ka, kb = inside[k], inside[k + 1]
                    pa, pb = pin_pos.get(ka), pin_pos.get(kb)
                    if pa is None or pb is None:
                        res.errors.append(f"ops[{i}] 找不到引脚 {ka} / {kb}")
                        continue
                    if abs(pa[0] - pb[0]) < 1e-6 or abs(pa[1] - pb[1]) < 1e-6:
                        cands = [[pa, pb]]
                    else:
                        cands = [[pa, (pa[0], pb[1]), pb],
                                 [pa, (pb[0], pa[1]), pb]]
                    chosen, why = None, ""
                    for pts in cands:
                        segs = list(zip(pts, pts[1:]))
                        bad2 = None
                        for a2, b2 in segs:
                            if not (region.contains(*a2) and region.contains(*b2)):
                                bad2 = "出分区"
                                break
                            hit = next((lbl for lbl, xy in pin_points
                                        if lbl not in (ka, kb)
                                        and point_seg_dist(xy, a2, b2) <= PIN_TOL),
                                       None)
                            if hit:
                                bad2 = f"经过引脚 {hit}"
                                break
                            wseg = next((seg for seg in wires_now
                                         if _seg_bbox_hit(a2, b2, seg[0], seg[1])),
                                        None)
                            if wseg:
                                bad2 = f"穿过已有导线 {wseg}"
                                break
                        if bad2 is None:
                            chosen = pts
                            break
                        why = bad2
                    if chosen is None:
                        res.errors.append(
                            f"ops[{i}] {ka} ↔ {kb} 找不到干净的连线路径（{why}）")
                        continue
                    ops.append({"op": "add_wire",
                                "points": [[p[0], p[1]] for p in chosen],
                                "net": str(netname), "region": rlabel})
                    wires_now.extend(zip(chosen, chosen[1:]))

        elif kind == "connect_pin":
            # 给**已有引脚**引一段带网名的短线：把没有网名的悬空脚并进一条网
            # （新加器件的 connect 只覆盖它自己的引脚，接不到 MCU 引脚上）。
            pin_ref = str(raw.get("pin") or "").strip()
            net = str(raw.get("net") or "").strip()
            if "." not in pin_ref or not net:
                res.errors.append(f"ops[{i}] connect_pin 需要 pin='REF.N' 与 net")
                continue
            ref, pno = pin_ref.split(".", 1)
            target = ir.part_by_ref(ref)
            if target is None or target.page != page:
                res.errors.append(f"ops[{i}] connect_pin 找不到器件 {ref!r}（页 {page}）")
                continue
            offs = rotated_offsets(target, target.rotation, target.mirror)
            if pno not in offs:
                res.errors.append(f"ops[{i}] {ref} 没有引脚 {pno}")
                continue
            region = _find_region(ir, page, str(raw.get("region") or default_region))
            if region is None:
                res.errors.append(f"ops[{i}] 找不到分区（region={raw.get('region')!r}）")
                continue
            rlabel = region.label or region.id
            dx, dy = offs[pno]
            dirs = exit_dirs(target, target.rotation, target.mirror)
            a, b = _stub((target.x + dx, target.y + dy), dirs[pno])
            if not (region.contains(*a) and region.contains(*b)):
                res.errors.append(
                    f"ops[{i}] connect_pin {pin_ref} 的引出线落在分区外 ({a} → {b})")
                continue
            _emit_pin_net(ops, ir, net, a, b, rlabel)

        elif kind in ("disconnect_pin", "rewire_pin"):
            # 断脚：删掉贴着该脚的导线（仅当它不再连着别的真器件引脚）。
            # rewire 额外再从该脚引一段带新网名的短线。
            pin_ref = str(raw.get("pin") or "").strip()
            if "." not in pin_ref:
                res.errors.append(f"ops[{i}] {kind} 需要 pin='REF.N'")
                continue
            ref, pno = pin_ref.split(".", 1)
            target = ir.part_by_ref(ref)
            if target is None or target.page != page:
                res.errors.append(f"ops[{i}] {kind} 找不到器件 {ref!r}（页 {page}）")
                continue
            xy = _pin_xy(target, pno)
            if xy is None:
                res.errors.append(f"ops[{i}] {ref} 没有引脚 {pno}")
                continue
            if kind == "rewire_pin":
                _new_net = str(raw.get("net") or "").strip()
                _pin_obj = next((q for q in target.pins if q.number == pno), None)
                if _new_net and _pin_obj is not None:
                    from .fix import _flag_on_wire_from
                    from .patterns import is_power
                    _flag = _flag_on_wire_from(ir, page, _pin_obj)
                    if (_flag is not None and is_power(_new_net)
                            and any(f.value == _new_net for f in ir.flags)):
                        # 引脚经一根导线只接一个局部电源旗标 → 直接改旗标网名，
                        # 不删线、不新建旗标（“改连接 = 改电源旗标名”）。
                        ops.append({"op": "set_attr", "id": _flag.primitive_id,
                                    "key": "Global Net Name", "value": _new_net})
                        if "Name" in (_flag.properties or {}):
                            ops.append({"op": "set_attr", "id": _flag.primitive_id,
                                        "key": "Name", "value": _new_net})
                        res.warnings.append(
                            f"ops[{i}] {pin_ref} 经局部旗标接 {_flag.value} → "
                            f"直接改旗标网络名为 {_new_net}")
                        continue
            wires = _wires_at_pin(ir, page, xy)
            if not wires:
                res.warnings.append(f"ops[{i}] {pin_ref} 当前没有导线")
            blocked = False
            force = bool(raw.get("force"))
            for w in wires:
                other = _touches_other_real_pin(w, ir, page, ref, pno)
                if other:
                    if not force:
                        res.errors.append(
                            f"ops[{i}] {pin_ref} 的导线 {w.id[:12]} 还连着 {other}，"
                            "不能自动断开（先处理那条线；确需连同对方一起断开请加 force: true）")
                        blocked = True
                        continue
                    res.warnings.append(
                        f"ops[{i}] {pin_ref} 的导线 {w.id[:12]} 还连着 {other}，"
                        "已按 force 删除（对方引脚也会断开）")
                ops.append({"op": "delete_wire", "wire": w.id})
            if blocked or kind == "disconnect_pin":
                continue
            net = str(raw.get("net") or "").strip()
            if not net:
                res.errors.append(f"ops[{i}] rewire_pin 需要 net")
                continue
            region = _find_region(ir, page, str(raw.get("region") or default_region))
            if region is None:
                res.errors.append(f"ops[{i}] 找不到分区（region={raw.get('region')!r}）")
                continue
            rlabel = region.label or region.id
            dirs = exit_dirs(target, target.rotation, target.mirror)
            a, b = _stub(xy, dirs[pno])
            if not (region.contains(*a) and region.contains(*b)):
                res.errors.append(
                    f"ops[{i}] rewire_pin {pin_ref} 的引出线落在分区外 ({a} → {b})")
                continue
            _emit_pin_net(ops, ir, net, a, b, rlabel)

        elif kind == "delete_part":
            ref = str(raw.get("ref") or "").strip()
            cid = str(raw.get("id") or raw.get("component") or "").strip()
            target = None
            if cid:
                target = next((c for c in ir.parts if c.primitive_id == cid), None)
            elif ref:
                target = ir.part_by_ref(ref)
            if target is None:
                res.errors.append(
                    f"ops[{i}] delete_part 找不到器件 ref={ref!r} / id={cid!r}")
                continue
            if target.page != page:
                res.errors.append(f"ops[{i}] {ref or cid} 不在图页 {page}")
                continue
            if target.is_flag:
                res.warnings.append(f"ops[{i}] {ref or cid[:12]} 是电源旗标")
            ops.append({"op": "delete_component", "ref": ref,
                        "id": target.primitive_id, "force": True})

            # 删除后清理导线：
            # * 只连着这颗器件的导线 → 整条删掉；
            # * 还连着别的引脚的导线 → 把通向被删器件的悬空段**裁掉**，保留其余部分。
            offs = rotated_offsets(target, target.rotation, target.mirror)
            pin_xy = [(target.x + dx, target.y + dy) for dx, dy in offs.values()]
            others = _other_pin_positions(ir, page, ref)
            region = _find_region(ir, page, str(raw.get("region") or default_region))
            rlabel = (region.label or region.id) if region else ""
            for w in ir.wires:
                if w.page != page:
                    continue
                if not any(_wire_touches(w, p) for p in pin_xy):
                    continue
                if any(_wire_touches(w, q) for q in others):
                    anchors = _wire_anchors(ir, page, w, skip_ref=ref)
                    path, changed = _prune_leaves(w.segments, anchors)
                    if not changed:
                        res.warnings.append(
                            f"导线 {w.id[:12]} 还连着别的器件引脚，保留不动")
                        continue
                    if path is None:
                        ops.append({"op": "delete_wire", "wire": w.id})
                        res.deletions.append(w.id)
                        continue
                    if not region:
                        res.errors.append(
                            f"ops[{i}] 导线 {w.id[:12]} 需要裁剪但找不到分区")
                        continue
                    ops.append({"op": "delete_wire", "wire": w.id})
                    ops.append({"op": "add_wire",
                                "points": [[x, y] for x, y in path],
                                "net": str(w.net or ""), "region": rlabel})
                    res.deletions.append(w.id)
                    res.warnings.append(
                        f"导线 {w.id[:12]} 通向 {ref} 的悬空段已裁掉"
                        f"（保留 {len(path)} 个点）")
                    continue
                ops.append({"op": "delete_wire", "wire": w.id})
                res.deletions.append(w.id)

        elif kind == "trim_wire":
            # 单独给一条导线剪枝：把悬空端头裁掉（用于清理历史遗留的断头）
            wid = str(raw.get("wire") or raw.get("id") or "").strip()
            w = next((x for x in ir.wires if x.page == page and x.id == wid), None)
            if w is None:
                res.errors.append(f"ops[{i}] trim_wire 找不到导线 {wid!r}")
                continue
            anchors = _wire_anchors(ir, page, w)
            path, changed = _prune_leaves(w.segments, anchors)
            if not changed:
                res.warnings.append(f"ops[{i}] 导线 {wid[:12]} 没有可裁的悬空段")
                continue
            if path is None:
                ops.append({"op": "delete_wire", "wire": w.id})
                res.deletions.append(w.id)
                continue
            region = _find_region(ir, page, str(raw.get("region") or default_region))
            if region is None:
                res.errors.append(f"ops[{i}] 找不到分区（region={raw.get('region')!r}）")
                continue
            rlabel = region.label or region.id
            ops.append({"op": "delete_wire", "wire": w.id})
            ops.append({"op": "add_wire", "points": [[x, y] for x, y in path],
                        "net": str(w.net or ""), "region": rlabel})
            res.deletions.append(w.id)

        else:
            res.errors.append(f"ops[{i}] 不是结构操作：{kind!r}")

    return res


def apply_part_patch(project, spec: dict[str, Any], dry: bool = False) -> dict[str, Any]:
    """执行增删；写后按 ``expect`` 做差量校验，不符则恢复原文件。"""
    out: dict[str, Any] = {"ok": False, "delta": None, "problems": [],
                           "warnings": [], "rolled_back": False,
                           "operations": []}
    built = build_edit_spec(project, spec)
    out["warnings"] = list(built.warnings)
    out["operations"] = built.edit_spec.get("operations") or []
    if built.errors:
        out["problems"] = list(built.errors)
        return out

    plan = plan_edits(project, built.edit_spec)
    if plan.errors:
        out["problems"] = list(plan.errors)
        return out
    out["summaries"] = [op.summary for op in plan.operations]

    if dry:
        out["ok"] = True
        return out

    page_key = str(spec.get("page") or "")
    paths = [p.path for p in project.pages]
    saved = {p: open(p, "rb").read() for p in paths}
    before = take(project, page_key)

    res = apply_edits(project, plan, CARDS)
    if not res.ok:
        for p, b in saved.items():
            with open(p, "wb") as fh:
                fh.write(b)
        out["problems"] = [getattr(res, "error", "写入失败")]
        out["rolled_back"] = True
        return out

    after = take(project, page_key)
    d = diff(before, after)
    problems = check_expect(d, dict(spec.get("expect") or {}), after=after)
    out["delta"] = d
    if problems:
        for p, b in saved.items():
            with open(p, "wb") as fh:
                fh.write(b)
        out["problems"] = problems
        out["rolled_back"] = True
        return out

    out["ok"] = True
    return out
