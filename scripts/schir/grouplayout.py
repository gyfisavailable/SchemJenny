"""二级分区（逻辑组）布局：让连接脚同轴，尽量零折弯直连。

思路
----
传统做法是「按类型摆器件，再让布线器去连」。这样连接脚几乎不可能同轴，
两脚网只能退回网名标签，走线也要绕。

这里反过来：**布局为布线服务**。

1. 主芯片先固定，排针贴边。
2. 其余器件按逻辑组逐个放置；放置一个器件时，把它「连到已放置器件的信号脚」
   当作硬约束——枚举旋转/镜像/方向/间距，让它的连接脚落在伙伴脚的出线方向上，
   并且**同轴**（零折弯）；不行再退到 L 形（一折）。
3. 每个候选都算一遍代价：折弯数、线长、与已放置器件重叠、越界、
   直连线段被别的器件挡住、与已规划连线交叉。取最优。
4. 组内器件的连接脚如果落在同一条线上，3 脚以上的网络自然形成主干线，
   不需要网名。

放置顺序按「与已放置集合共享信号网的数量」贪心展开，等价于一次 BFS，
保证每个器件总能找到一个已放置的伙伴。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from .geom import (
    PAD, abs_rect, body_bbox, est_cost, exit_dirs, manhattan, pin_bbox,
    point_seg_dist, rects_overlap, rotated_offsets, seg_hits_rect,
)
from .patterns import is_power, is_gnd, flag_rotation

#: 连接脚之间的直线距离候选（沿伙伴出线方向）。
GAP_STEPS = (20.0, 30.0, 40.0, 55.0, 70.0, 90.0, 120.0, 160.0, 210.0, 280.0)
#: L 形放置时的切向偏移候选。
SIDE_STEPS = (15.0, 30.0, 45.0, 65.0, 90.0)
ROTATIONS = (0.0, 90.0, 180.0, 270.0)

W_BEND = 100.0
W_SIDE = 30.0
W_LEN = 1.0
W_CROSS = 400.0
#: 出线通道惩罚默认关闭：密集引脚场里几乎必然挡到几个脚，开了反而把器件推到更差的位置。
#: 需要时按工程调大（每次按被挡脚数累加，总量封顶 W_CORRIDOR_CAP）。
W_CORRIDOR = 0.0
W_CORRIDOR_CAP = 240.0
W_PIN = 2500.0
W_BLOCK = 3000.0
W_OUT = 5000.0
W_OVERLAP = 10000.0

#: 其它引脚出线通道的长度；器件停在这段通道上会让那个脚没法出线。
CORRIDOR = 30.0

MARGIN = 8.0


def _perp(d: tuple[float, float]) -> tuple[tuple[float, float], tuple[float, float]]:
    return ((0.0, 1.0), (0.0, -1.0)) if d[0] != 0 else ((1.0, 0.0), (-1.0, 0.0))


def _neg(d: tuple[float, float]) -> tuple[float, float]:
    return (-d[0], -d[1])


def _cross(a: tuple[float, float], b: tuple[float, float],
           c: tuple[float, float], d: tuple[float, float]) -> bool:
    """两线段是否真正相交（端点接触不算，那是可以接受的 T 接）。"""

    def ccw(p, q, r):
        return (r[1] - p[1]) * (q[0] - p[0]) - (q[1] - p[1]) * (r[0] - p[0])

    if a == c or a == d or b == c or b == d:
        return False
    return ((ccw(c, d, a) > 0) != (ccw(c, d, b) > 0)) and \
           ((ccw(a, b, c) > 0) != (ccw(a, b, d) > 0))


@dataclass
class _Geom:
    """某个器件在给定朝向下的引脚几何（相对锚点）。"""
    offs: dict[str, tuple[float, float]]
    exits: dict[str, tuple[float, float]]
    bbox: tuple[float, float, float, float]
    body: tuple[float, float, float, float] | None


@dataclass
class Placed:
    ref: str
    comp: Any
    rotation: float
    mirror: bool
    x: float
    y: float
    pins: dict[str, tuple[float, float]]
    exits: dict[str, tuple[float, float]]
    rect: tuple[float, float, float, float]
    body: tuple[float, float, float, float] | None


class GroupLayout:
    """按连接关系摆放器件。"""

    def __init__(self, nets: dict[str, list[str]], region,
                 extra_rects: Iterable[tuple[float, float, float, float]] = (),
                 margin: float = MARGIN,
                 gap_steps: tuple[float, ...] | None = None) -> None:
        self.nets = nets
        self.region = region
        self.margin = margin
        self.gap_steps = gap_steps or GAP_STEPS
        self.inner = (region.x1 + margin, region.y1 + margin,
                      region.x2 - margin, region.y2 - margin)
        self.extra_rects = list(extra_rects)
        self.pin_net: dict[tuple[str, str], str] = {}
        for net, pins in nets.items():
            for item in pins:
                if "." not in item:
                    continue
                ref, num = item.split(".", 1)
                self.pin_net[(ref, num)] = net
        self.placed: dict[str, Placed] = {}
        self.segs: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
        self._geom_cache: dict[tuple[str, float, bool], _Geom] = {}

    # ------------------------------------------------------------------ 几何
    def _geom(self, comp, rotation: float, mirror: bool) -> _Geom:
        key = (comp.ref, rotation, mirror)
        hit = self._geom_cache.get(key)
        if hit is None:
            hit = _Geom(
                offs=rotated_offsets(comp.part, rotation, mirror),
                exits=exit_dirs(comp.part, rotation, mirror),
                bbox=pin_bbox(comp.part, rotation, mirror),
                body=body_bbox(comp.part, rotation, mirror),
            )
            self._geom_cache[key] = hit
        return hit

    def _obstacle_rects(self, skip: set[str]) -> list[tuple[float, float, float, float]]:
        return [p.rect for r, p in self.placed.items() if r not in skip] + self.extra_rects

    def _obstacle_bodies(self, skip: set[str]):
        return [p.body for r, p in self.placed.items() if r not in skip and p.body]

    def _inside(self, rect) -> bool:
        i = self.inner
        return i[0] <= rect[0] and rect[2] <= i[2] and i[1] <= rect[1] and rect[3] <= i[3]

    def _anchor_inside(self, x: float, y: float) -> bool:
        """器件锚点必须落在分区内——写入层按锚点校验归属。"""
        return self.region.contains(x, y)

    # ------------------------------------------------------------------ 伙伴
    def _signal_partners(self, comp) -> list[tuple[str, str, tuple[float, float], tuple[float, float]]]:
        """comp 的信号脚与已放置器件的连接对：(net, own_pin, partner_xy, partner_exit)。"""
        out = []
        for num in (p.number for p in comp.part.pins):
            net = self.pin_net.get((comp.ref, num))
            if not net or is_power(net):
                continue
            for item in self.nets.get(net, []):
                ref, pnum = item.split(".", 1)
                if ref == comp.ref:
                    continue
                pl = self.placed.get(ref)
                if pl is None or pnum not in pl.pins:
                    continue
                out.append((net, num, pl.pins[pnum], pl.exits[pnum]))
        return out

    def _own_signal_pins(self, comp) -> list[str]:
        return [p.number for p in comp.part.pins
                if (net := self.pin_net.get((comp.ref, p.number))) and not is_power(net)]

    # ------------------------------------------------------------------ 候选
    def _candidates(self, comp, geom: _Geom, rot: float, mirror: bool):
        """生成 (cost, x, y, 折弯, 主路径) 候选。"""
        partners = self._signal_partners(comp)
        own_pins = self._own_signal_pins(comp)
        results = []
        if not partners:
            return results

        for net, own_num, pxy, pexit in partners:
            if own_num not in geom.offs:
                continue
            ox, oy = geom.offs[own_num]
            oexit = geom.exits[own_num]
            # --- 0 折：沿伙伴出线方向直连
            #     相向出线最理想；侧向出线也允许（原理图里常见），但要记代价。
            for gap in self.gap_steps:
                tx, ty = pxy[0] + pexit[0] * gap, pxy[1] + pexit[1] * gap
                side = 0 if oexit == _neg(pexit) else 1
                results.append((0, side, tx - ox, ty - oy, [pxy, (tx, ty)], net))
            # --- 1 折：L 形，伙伴沿出线方向走 s，自己在垂直方向接进来
            for n in _perp(pexit):
                for s in self.gap_steps:
                    for t in SIDE_STEPS:
                        cx, cy = pxy[0] + pexit[0] * s, pxy[1] + pexit[1] * s
                        tx, ty = cx + n[0] * t, cy + n[1] * t
                        side = 0 if oexit == _neg(n) else 1
                        results.append((1, side, tx - ox, ty - oy,
                                        [pxy, (cx, cy), (tx, ty)], net))
        return results

    def _trunk_span(self, net: str, path: list[tuple[float, float]],
                    comp, geom: _Geom, x: float, y: float):
        """这条连接所在的主干线范围：把同网络已放置/本器件的脚沿轴向取包络。"""
        pts = [p for p in path]
        for item in self.nets.get(net, []):
            ref, num = item.split(".", 1)
            if ref == comp.ref:
                if num in geom.offs:
                    ox, oy = geom.offs[num]
                    pts.append((x + ox, y + oy))
                continue
            pl = self.placed.get(ref)
            if pl is not None and num in pl.pins:
                pts.append(pl.pins[num])
        a, b = path[0], path[-1]
        if abs(a[1] - b[1]) < 1e-6:      # 水平
            return (min(p[0] for p in pts), a[1]), (max(p[0] for p in pts), a[1])
        if abs(a[0] - b[0]) < 1e-6:      # 竖直
            return (a[0], min(p[1] for p in pts)), (a[0], max(p[1] for p in pts))
        return None

    def _score(self, comp, geom: _Geom, x: float, y: float,
               bends: int, side: int, path: list[tuple[float, float]], net: str,
               main_pin: str) -> float:
        rect = abs_rect(geom.bbox, x, y)
        cost = W_BEND * bends + W_SIDE * side
        if not self._inside(rect):
            cost += W_OUT
        if not self._anchor_inside(x, y):
            cost += W_OUT
        for o in self._obstacle_rects({comp.ref}):
            if rects_overlap(rect, o, tol=2.0):
                cost += W_OVERLAP
        pins = {n: (x + ox, y + oy) for n, (ox, oy) in geom.offs.items()}

        # 主连线（含它所在的主干线）不能压到别的引脚，也不能穿过别的器件本体
        segs = list(zip(path, path[1:]))
        span = self._trunk_span(net, path, comp, geom, x, y)
        if span:
            segs.append(span)
        for a, b in segs:
            for body in self._obstacle_bodies({comp.ref}):
                if seg_hits_rect(a, b, body):
                    cost += W_BLOCK
                    break
            for ref, pl in self.placed.items():
                if ref == comp.ref:
                    continue
                for num, xy in pl.pins.items():
                    if xy == a or xy == b:
                        continue
                    if point_seg_dist(xy, a, b) <= 1.0:
                        cost += W_PIN
                        break
            for num, xy in pins.items():
                if num == main_pin or xy == a or xy == b:
                    continue
                if point_seg_dist(xy, a, b) <= 1.0:
                    cost += W_PIN
            for snet, sa, sb in self.segs:
                if snet != net and _cross(a, b, sa, sb):
                    cost += W_CROSS

        # 不要停在别的引脚的出线通道上（那个脚会没法出线，只能退回网名）
        blocked = 0
        for ref, pl in self.placed.items():
            if ref == comp.ref:
                continue
            for num, xy in pl.pins.items():
                if self.pin_net.get((ref, num)) == net:
                    continue
                ex, ey = pl.exits[num]
                if seg_hits_rect(xy, (xy[0] + ex * CORRIDOR, xy[1] + ey * CORRIDOR), rect):
                    blocked += 1
        cost += min(W_CORRIDOR * blocked, W_CORRIDOR_CAP)
        cost += W_LEN * sum(manhattan(a, b) for a, b in zip(path, path[1:]))

        # 其它信号脚：估算各自需要的折弯与线长
        for num in self._own_signal_pins(comp):
            if num == main_pin:
                continue
            nnet = self.pin_net.get((comp.ref, num))
            best = None
            for item in self.nets.get(nnet, []):
                ref, pnum = item.split(".", 1)
                if ref == comp.ref:
                    continue
                pl = self.placed.get(ref)
                if pl is None or pnum not in pl.pins:
                    continue
                b, s, d = est_cost(pl.pins[pnum], pl.exits[pnum],
                                   pins[num], geom.exits[num])
                cand = (W_BEND * b + W_SIDE * s + W_LEN * d, b, s, d)
                if best is None or cand < best:
                    best = cand
            if best:
                cost += best[0]
        return cost

    # ------------------------------------------------------------------ 放置
    def place(self, comp) -> bool:
        """把 comp 放到与已放置器件连接最顺的位置。"""
        partners = self._signal_partners(comp)
        if not partners:
            return False
        best = None
        for rot in ROTATIONS:
            for mirror in (False, True):
                geom = self._geom(comp, rot, mirror)
                for bends, side, x, y, path, net in self._candidates(comp, geom, rot, mirror):
                    own = path[-1]
                    # 找到这条路径对应的自身引脚
                    main_pin = next(
                        (n for n, (ox, oy) in geom.offs.items()
                         if abs(x + ox - own[0]) < 1e-6 and abs(y + oy - own[1]) < 1e-6),
                        None)
                    cost = self._score(comp, geom, x, y, bends, side, path, net, main_pin or "")
                    key = (cost, rot, mirror, x, y)
                    if best is None or key < best[0]:
                        best = (key, rot, mirror, x, y, path, net)
        if best is None:
            return False
        _key, rot, mirror, x, y, path, net = best
        self._commit(comp, rot, mirror, x, y)
        for a, b in zip(path, path[1:]):
            self.segs.append((net, a, b))
        return True

    def _commit(self, comp, rot: float, mirror: bool, x: float, y: float) -> Placed:
        geom = self._geom(comp, rot, mirror)
        comp.rotation, comp.mirror = rot, mirror
        comp.bbox = geom.bbox
        comp.x, comp.y = x, y
        pl = Placed(
            ref=comp.ref, comp=comp, rotation=rot, mirror=mirror, x=x, y=y,
            pins={n: (x + ox, y + oy) for n, (ox, oy) in geom.offs.items()},
            exits=geom.exits,
            rect=abs_rect(geom.bbox, x, y),
            body=abs_rect(geom.body, x, y) if geom.body else None,
        )
        self.placed[comp.ref] = pl
        return pl

    def reserve(self, rect) -> None:
        self.extra_rects.append(rect)

    def place_fixed(self, comp, x: float, y: float, rot: float, mirror: bool) -> Placed:
        return self._commit(comp, rot, mirror, x, y)

    def place_free_row(self, comps: list, center_x: float, top: float,
                       gap: float = 28.0) -> list:
        """没有信号连接的器件（去耦、纯电源件）：排成一行，水平等距。

        两个边界问题必须处理，否则器件会落到分区外、写入层直接拒绝：

        1. **整行比分区还宽**时要换行。实测 17 器件的 RF 检波器页，无信号
           排针被排到最后一行，行宽超出右边界。
        2. **行的起点要夹进分区**。原来只在纵向（`y`）找空位，一旦横向
           越界就永远修不好——`x` 从头到尾没被改过。
        """
        placed = []
        if not comps:
            return placed

        widths = []
        for c in comps:
            g = self._geom(c, c.rotation, c.mirror)
            widths.append(g.bbox[2] - g.bbox[0])

        # 按可用宽度切成若干行
        avail = max(self.inner[2] - self.inner[0], 1.0)
        rows: list[tuple[list, float]] = []
        cur: list = []
        cur_w = 0.0
        for c, w in zip(comps, widths):
            need = w if not cur else cur_w + gap + w
            if cur and need > avail:
                rows.append((cur, cur_w))
                cur, cur_w = [c], w
            else:
                cur.append(c)
                cur_w = need
        if cur:
            rows.append((cur, cur_w))

        row_h = 0.0
        for c in comps:
            g = self._geom(c, c.rotation, c.mirror)
            row_h = max(row_h, g.bbox[3] - g.bbox[1])
        row_pitch = row_h + 20.0

        for row_index, (row, total) in enumerate(rows):
            # 起点 = 居中后夹进分区，保证整行都在内部
            lo = self.inner[0]
            hi = max(lo, self.inner[2] - total)
            cursor = min(max(center_x - total / 2, lo), hi)
            row_top = top - row_index * row_pitch
            for c in row:
                g = self._geom(c, c.rotation, c.mirror)
                x = cursor - g.bbox[0]
                y = row_top - g.bbox[3]
                rect = abs_rect(g.bbox, x, y)
                if not self._inside(rect) or not self._anchor_inside(x, y) or any(
                        rects_overlap(rect, o, tol=2.0) for o in self._obstacle_rects({c.ref})):
                    # 纵向找空行；x 已被夹进分区，这里只需调 y
                    ok = False
                    for shift in range(1, 40):
                        for sign in (-1, 1):
                            yy = y + sign * shift * 20.0
                            r2 = abs_rect(g.bbox, x, yy)
                            if self._inside(r2) and self._anchor_inside(x, yy) and not any(
                                    rects_overlap(r2, o, tol=2.0)
                                    for o in self._obstacle_rects({c.ref})):
                                y = yy
                                ok = True
                                break
                        if ok:
                            break
                    if not ok:
                        # 这一颗放不下：不再整体放弃，继续尝试后面的
                        continue
                placed.append(self._commit(c, c.rotation, c.mirror, x, y))
                cursor += (g.bbox[2] - g.bbox[0]) + gap
        return placed


# ====================================================================== 编排
HEADER_PREFIXES = ("J", "CN", "H", "USB")


def _median(values: list[float]) -> float:
    vals = sorted(values)
    if not vals:
        return 0.0
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2


def _is_header(comp) -> bool:
    return comp.ref.upper().startswith(HEADER_PREFIXES)


def _flag_rotation(net: str, dx: float, dy: float) -> float:
    """电源/接地旗标朝向。实现在 patterns.flag_rotation，这里只做委托。"""
    return flag_rotation(net, dx, dy)


def _place_anchor(gl: GroupLayout, anchor) -> None:
    inner = gl.inner
    geom = gl._geom(anchor, anchor.rotation, anchor.mirror)
    h = geom.bbox[3] - geom.bbox[1]
    w = geom.bbox[2] - geom.bbox[0]
    cy = (gl.region.y1 + gl.region.y2) / 2 + 40
    top = min(inner[3], cy + h / 2)
    left = (inner[0] + inner[2]) / 2 - w / 2
    gl.place_fixed(anchor, left - geom.bbox[0], top - geom.bbox[3],
                   anchor.rotation, anchor.mirror)


def _reserve_power_flags(gl: GroupLayout, anchor, flag_slots: list) -> None:
    """给主芯片的电源脚预留旗标槽，避免器件/信号线压在旗标上。"""
    pl = gl.placed[anchor.ref]
    inner = gl.inner
    for num, (px, py) in sorted(pl.pins.items()):
        net = gl.pin_net.get((anchor.ref, num))
        if not net or not is_power(net):
            continue
        dx, dy = pl.exits[num]
        for dist in (14, 20, 26, 32, 40, 48, 56, 64, 72, 80):
            fx, fy = px + dx * dist, py + dy * dist
            rect = (fx - 12, fy - 12, fx + 12, fy + 12)
            if not (inner[0] <= rect[0] and rect[2] <= inner[2] and
                    inner[1] <= rect[1] and rect[3] <= inner[3]):
                continue
            if any(rects_overlap(rect, o, tol=0.0) for o in gl._obstacle_rects(set())):
                continue
            gl.reserve(rect)
            flag_slots.append({
                "ref": anchor.ref, "pin": num, "net": net,
                "x": fx, "y": fy, "rotation": _flag_rotation(net, dx, dy),
            })
            break


def _place_headers(gl: GroupLayout, headers: list) -> None:
    region = gl.region
    inner = gl.inner
    for h in sorted(headers, key=lambda c: (-len(c.part.pins), c.ref)):
        pairs = []
        for num in (p.number for p in h.part.pins):
            net = gl.pin_net.get((h.ref, num))
            if not net or is_power(net):
                continue
            for item in gl.nets.get(net, []):
                ref, pnum = item.split(".", 1)
                if ref == h.ref:
                    continue
                pl = gl.placed.get(ref)
                if pl is None or pnum not in pl.pins:
                    continue
                pairs.append((num, pl.pins[pnum], pl.exits[pnum]))

        left_votes = sum(1 for _n, _xy, e in pairs if e[0] < 0)
        right_votes = sum(1 for _n, _xy, e in pairs if e[0] > 0)
        side = "left" if left_votes > right_votes else "right"
        want = (1.0, 0.0) if side == "left" else (-1.0, 0.0)

        best = None
        for rot in ROTATIONS:
            for mirror in (False, True):
                g = gl._geom(h, rot, mirror)
                facing = sum(1 for n, _xy, _e in pairs if g.exits.get(n) == want)
                uniq = len({g.exits[n] for n, _xy, _e in pairs if n in g.exits})
                key = (-facing, uniq, rot, mirror)
                if best is None or key < best[0]:
                    best = (key, rot, mirror)
        _key, rot, mirror = best
        g = gl._geom(h, rot, mirror)

        target_y = _median([xy[1] for _n, xy, _e in pairs]) if pairs else None
        own_y = _median([g.offs[n][1] for n, _xy, _e in pairs if n in g.offs]) if pairs else None
        if side == "left":
            x = inner[0] - g.bbox[0]
        else:
            x = inner[2] - g.bbox[2]
        y = (target_y - own_y) if target_y is not None and own_y is not None else \
            (inner[1] + inner[3]) / 2 - (g.bbox[1] + g.bbox[3]) / 2
        # 符号锚点可能落在本体之外（排针的锚点在引脚列外侧），写入层按锚点校验归属，
        # 所以这里把锚点夹回分区内。
        x = min(max(x, region.x1), region.x2)
        y = min(max(y, region.y1), region.y2)
        rect = abs_rect(g.bbox, x, y)
        if not gl._inside(rect) or any(
                rects_overlap(rect, o, tol=2.0) for o in gl._obstacle_rects({h.ref})):
            placed = False
            for shift in range(1, 30):
                for sign in (-1, 1):
                    yy = y + sign * shift * 20.0
                    r2 = abs_rect(g.bbox, x, yy)
                    if gl._inside(r2) and not any(
                            rects_overlap(r2, o, tol=2.0) for o in gl._obstacle_rects({h.ref})):
                        y = yy
                        placed = True
                        break
                if placed:
                    break
        gl.place_fixed(h, x, y, rot, mirror)


def _signal_links_to_chip(gl: GroupLayout, comps: list, chip_ref: str) -> int:
    n = 0
    for c in comps:
        for num in (p.number for p in c.part.pins):
            net = gl.pin_net.get((c.ref, num))
            if not net or is_power(net):
                continue
            if any(item.split(".", 1)[0] == chip_ref for item in gl.nets.get(net, [])):
                n += 1
    return n


def layout_design(components: list, nets: dict[str, list[str]], region,
                  groups: list[dict[str, Any]] | None = None,
                  flag_slots: list[dict[str, Any]] | None = None,
                  anchor: Any | None = None,
                  gap_steps: tuple[float, ...] | None = None) -> dict[str, Any]:
    """主流程：主芯片固定 → 排针贴边 → 其余按逻辑组做引脚对齐布局。

    返回 ``{"anchor": ref, "unplaced": [ref...], "free_rows": [ref...]}``。
    """
    groups = groups or []
    flag_slots = flag_slots if flag_slots is not None else []
    by_ref = {c.ref: c for c in components}
    gl = GroupLayout(nets, region, gap_steps=gap_steps)

    anchor = anchor or max(components, key=lambda c: (len(c.part.pins), c.ref))
    _place_anchor(gl, anchor)
    _reserve_power_flags(gl, anchor, flag_slots)

    headers = [c for c in components if _is_header(c) and c is not anchor]
    _place_headers(gl, headers)

    grouped: set[str] = set()
    ordered_groups: list[list] = []
    for g in groups:
        members = [by_ref[r] for r in g.get("members", []) if r in by_ref and by_ref[r] is not anchor]
        members = [m for m in members if not _is_header(m)]
        if members:
            ordered_groups.append(members)
            grouped.update(m.ref for m in members)
    loose = [c for c in components
             if c is not anchor and not _is_header(c) and c.ref not in grouped]
    for c in loose:
        ordered_groups.append([c])

    ordered_groups.sort(
        key=lambda ms: (-_signal_links_to_chip(gl, ms, anchor.ref),
                        -sum(len(m.part.pins) for m in ms),
                        ms[0].ref))

    unplaced: list[str] = []
    free: list = []
    for members in ordered_groups:
        remaining = list(members)
        while remaining:
            # 贪心：先放「与已放置集合共享信号脚最多」的器件
            def score(c):
                return (-len(gl._signal_partners(c)), -len(c.part.pins), c.ref)
            remaining.sort(key=score)
            c = remaining.pop(0)
            if gl.place(c):
                continue
            # 本轮放不下（没有信号伙伴，或全部候选都撞车）：先攒着，稍后成行摆放
            free.append(c)
            # 避免死循环：把剩下的也一起挪到 free
            free.extend(remaining)
            break

    # 没有信号连接的器件：排成行，贴着主芯片下方
    if free:
        chip = gl.placed[anchor.ref]
        row_top = chip.rect[1] - 40
        for c in free:
            g = gl._geom(c, c.rotation, c.mirror)
            if g.bbox[3] - g.bbox[1] > (g.bbox[2] - g.bbox[0]):
                # 竖放
                for rot in (90.0, 270.0):
                    g2 = gl._geom(c, rot, c.mirror)
                    if g2.bbox[3] - g2.bbox[1] > g2.bbox[2] - g2.bbox[0]:
                        c.rotation = rot
                        break
        placed_rows = gl.place_free_row(free, (chip.rect[0] + chip.rect[2]) / 2, row_top)
        for c in free:
            if c.ref not in gl.placed:
                unplaced.append(c.ref)

    return {"anchor": anchor.ref, "unplaced": unplaced,
            "free_rows": [c.ref for c in free if c.ref in gl.placed]}

