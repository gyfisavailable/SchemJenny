"""SchemJenny — 原理图混合布线

wire-first：
* 电源/GND 走顶部/底部电源轨，每个引脚用竖线落到轨上；
* 两脚信号网优先直连/L/Z；
* 连不成、或三脚以上的信号网，才退回 stub + 网名。

所有几何检查都是确定性的：不穿引脚、不穿器件 bbox、不与其他网 T 接。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .design import DesignComponent, _pin_abs, _pin_dir, _stub_end
from .geom import body_bbox
from .ir import Region
from .patterns import is_power, is_gnd, flag_rotation

#: 线段落在**端点器件**本体内的长度上限。超过就当作横穿符号，不算正常出线。
#: 引脚在本体边缘、外扩 10 的引脚框内缩 8 得本体，正常出线段落在体内约 8 个单位。
BODY_THROUGH = 20.0


@dataclass
class RouteResult:
    operations: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    wire_nets: set[str] = field(default_factory=set)
    label_nets: set[str] = field(default_factory=set)
    #: 四周都被占用、最终没连上的引脚。这类候选必须重罚，否则评分会选出「网名更少但网络断了」的方案。
    unconnected: set[tuple[str, str]] = field(default_factory=set)
    #: 网名 -> 该网第一根 add_wire 在 operations 里的下标。用于事后补网名。
    first_wire_of: dict[str, int] = field(default_factory=dict)


def _seg_pt_dist(a, b, p) -> float:
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 < 1e-9:
        return ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return ((px - (ax + t * dx)) ** 2 + (py - (ay + t * dy)) ** 2) ** 0.5


def _seg_rect(a, b, rect) -> bool:
    x0, y0, x1, y1 = rect
    # 线段与矩形相交：端点在内，或与四条边相交
    for p in (a, b):
        if x0 <= p[0] <= x1 and y0 <= p[1] <= y1:
            return True
    edges = [((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)),
             ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))]

    def ccw(p, q, r):
        return (r[1] - p[1]) * (q[0] - p[0]) - (q[1] - p[1]) * (r[0] - p[0])

    def inter(p1, p2, p3, p4):
        return ((ccw(p3, p4, p1) > 0) != (ccw(p3, p4, p2) > 0)) and \
               ((ccw(p1, p2, p3) > 0) != (ccw(p1, p2, p4) > 0))

    return any(inter(a, b, c, d) for c, d in edges)


def _seg_inside_len(a, b, rect) -> float:
    """正交线段落在矩形内的长度。

    用来区分「从本体边缘出线」和「横穿本体」：引脚就在本体边上，
    出线段只有几个单位落在体内；真正穿过时会接近本体宽度。
    """
    x0, y0, x1, y1 = rect
    ax, ay = a
    bx, by = b
    if abs(ay - by) < 1e-9:          # 水平
        if not (y0 <= ay <= y1):
            return 0.0
        lo, hi = min(ax, bx), max(ax, bx)
        return max(0.0, min(hi, x1) - max(lo, x0))
    if abs(ax - bx) < 1e-9:          # 竖直
        if not (x0 <= ax <= x1):
            return 0.0
        lo, hi = min(ay, by), max(ay, by)
        return max(0.0, min(hi, y1) - max(lo, y0))
    # 斜线本项目不产生；退回布尔判断
    return float(x1 - x0 + y1 - y0) if _seg_rect(a, b, rect) else 0.0


def _crosses(a, b, c, d) -> bool:
    """两线段是否真正交叉（共享端点不算，那是可以接受的 T 接）。"""
    if a == c or a == d or b == c or b == d:
        return False

    def ccw(p, q, r):
        return (r[1] - p[1]) * (q[0] - p[0]) - (q[1] - p[1]) * (r[0] - p[0])

    return ((ccw(c, d, a) > 0) != (ccw(c, d, b) > 0)) and \
           ((ccw(a, b, c) > 0) != (ccw(a, b, d) > 0))


def _cross_point(a, b, c, d):
    """两条正交线段的交点（共享端点返回 None）。"""
    if a == c or a == d or b == c or b == d:
        return None
    a_h = abs(a[1] - b[1]) < 1e-9
    c_h = abs(c[1] - d[1]) < 1e-9
    if a_h == c_h:
        return None
    if a_h:
        y = a[1]
        x = c[0]
        if min(a[0], b[0]) - 1e-9 <= x <= max(a[0], b[0]) + 1e-9 and \
           min(c[1], d[1]) - 1e-9 <= y <= max(c[1], d[1]) + 1e-9:
            return (x, y)
        return None
    x = a[0]
    y = c[1]
    if min(c[0], d[0]) - 1e-9 <= x <= max(c[0], d[0]) + 1e-9 and \
       min(a[1], b[1]) - 1e-9 <= y <= max(a[1], b[1]) + 1e-9:
        return (x, y)
    return None


#: 走线交叉与「压在别的引脚出线通道上」的代价。
W_CROSS = 400.0
W_CORRIDOR = 120.0
CORRIDOR = 30.0
#: 跨二级分区时，超过这个距离（曼哈顿）的连接改用网名，不再拉长导线。
#: 收紧到 40：二级分区之间宁可各挂网名标签，也不为了拉线把两个分区挤在一起。
CROSS_GROUP_SPAN = 40.0
#: 同一组内也要拐两个弯、且跨度超过这个值时，同样改用网名。
LONG_WIRE_SPAN = 320.0
#: 端点吸附半径（坐标单位，1 单位 = 10 mil）。必须远小于引脚间距。
SNAP_TOL = 2.0


class Router:
    def __init__(
        self,
        components: list[DesignComponent],
        nets: dict[str, list[str]],
        region: Region,
        flag_templates: set[str] | None = None,
        skip_power_pins: set[tuple[str, str]] | None = None,
        extra_rects: list[tuple[float, float, float, float]] | None = None,
        groups: dict[str, str] | None = None,
        flag_slots: list[dict[str, Any]] | None = None,
    ) -> None:
        self.components = {c.ref: c for c in components}
        self.nets = nets
        self.region = region
        self.flag_templates = flag_templates or set()
        self.skip_power_pins = skip_power_pins or set()
        self.extra_rects = extra_rects or []
        self.groups = groups or {}
        self.flag_slots = {(s["ref"], str(s["pin"])): s for s in (flag_slots or [])}
        # 芯片电源旗标的引线在布线阶段才真正画出来，但信号线必须提前给它们让路，
        # 否则信号主干会横穿电源旗标引线。
        self.planned_segs: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
        for (ref, num), slot in self.flag_slots.items():
            comp = self.components.get(ref)
            if comp is None:
                continue
            try:
                px, py = _pin_abs(comp, num)
            except ValueError:
                continue
            fx, fy = float(slot["x"]), float(slot["y"])
            net = str(slot.get("net") or "")
            if abs(fx - px) < 1e-6 or abs(fy - py) < 1e-6:
                self.planned_segs.append((net, (px, py), (fx, fy)))
            else:
                self.planned_segs.append((net, (px, py), (fx, py)))
                self.planned_segs.append((net, (fx, py), (fx, fy)))
        self.pin_xy: dict[tuple[str, str], tuple[float, float]] = {}
        self.all_pins: dict[tuple[str, str], tuple[float, float]] = {}
        self.pin_net: dict[tuple[str, str], str] = {}
        self.bboxes = {c.ref: c.bbox for c in components}
        # 每个器件的引脚包围盒（不外扩），旗标/标签只要求不压到它。
        self.pin_boxes: dict[str, tuple[float, float, float, float]] = {}
        for c in components:
            xs = [_pin_abs(c, p.number)[0] for p in c.part.pins]
            ys = [_pin_abs(c, p.number)[1] for p in c.part.pins]
            if xs:
                self.pin_boxes[c.ref] = (min(xs), min(ys), max(xs), max(ys))
        # 导线只避开器件本体（引脚包围盒内缩），不避开外扩后的占位框；
        # 否则并排器件之间的走线通道会被自己的占位框堵死。
        self.bodies: dict[str, tuple[float, float, float, float]] = {}
        for c in components:
            body = body_bbox(c.part, c.rotation, c.mirror)
            if body is None:
                continue
            self.bodies[c.ref] = (body[0] + c.x, body[1] + c.y, body[2] + c.x, body[3] + c.y)
        self.wires: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
        self.flag_rects: list[tuple[float, float, float, float]] = []
        self.label_rects: list[tuple[float, float, float, float]] = []
        self.result = RouteResult()
        for comp in components:
            for pin in comp.part.pins:
                self.all_pins[(comp.ref, pin.number)] = _pin_abs(comp, pin.number)
        for net, pins in nets.items():
            for item in pins:
                ref, num = item.split(".", 1)
                comp = self.components.get(ref)
                if comp is None:
                    continue
                self.pin_xy[(ref, num)] = _pin_abs(comp, num)
                self.pin_net[(ref, num)] = net

    def _pin_on_seg(self, a, b, skip: set[tuple[str, str]]) -> bool:
        for key, p in self.all_pins.items():
            if key in skip:
                continue
            if _seg_pt_dist(a, b, p) <= 0.6:
                return True
        return False

    def _hits_bbox(self, a, b, skip_refs: set[str]) -> bool:
        for ref, rect in self.bodies.items():
            if ref in skip_refs:
                # 端点器件不能整个跳过：起点在本体内是正常出线，但一条线**横穿**
                # 本体不是。曾经整个跳过，导致排针与芯片引脚同高时，PA0–PA3
                # 直接拉一条直线穿过芯片符号。这里改成按"线段在体内长度"判断。
                if _seg_inside_len(a, b, rect) > BODY_THROUGH:
                    return True
                continue
            if _seg_rect(a, b, rect):
                return True
        for rect in self.extra_rects:
            # 电源旗标槽是按符号+文字估的 24×24 占位，实际符号小得多；
            # 走线只需要躲开符号本体，缩一圈再判，避免把通道堵死。
            if _seg_rect(a, b, (rect[0] + 4, rect[1] + 4, rect[2] - 4, rect[3] - 4)):
                return True
        return False

    def _t_hit(self, a, b, net: str) -> bool:
        for other, c, d in self.wires:
            if other == net:
                continue
            if (_seg_pt_dist(c, d, a) <= 0.6 or _seg_pt_dist(c, d, b) <= 0.6 or
                    _seg_pt_dist(a, b, c) <= 0.6 or _seg_pt_dist(a, b, d) <= 0.6):
                return True
        return False

    def _snap_point(self, p: tuple[float, float], net: str) -> tuple[float, float]:
        """把端点吸附到同网引脚或已有导线端点；只做轴向吸附，保持正交。

        半径取 SNAP_TOL=2 单位（20 mil），不是原来的 5。
        芯片引脚间距只有 100 mil（10 单位），吸附半径 5 单位时，
        一条本该落在引脚 A 上的线会被吸到相邻 4 个单位的引脚 B 上——
        电气上直接错连，而且图上看起来"差不多对"，最难发现。
        """
        x, y = p
        best = None
        for (ref, num), (px, py) in self.pin_xy.items():
            if self.pin_net.get((ref, num)) != net:
                continue
            if abs(px - x) <= SNAP_TOL and abs(py - y) <= SNAP_TOL:
                if abs(px - x) < 1e-6 or abs(py - y) < 1e-6:
                    d = abs(px - x) + abs(py - y)
                    if best is None or d < best[0]:
                        best = (d, (px, py))
        for wnet, a, b in self.wires:
            if wnet != net:
                continue
            for wx, wy in (a, b):
                if abs(wx - x) <= SNAP_TOL and abs(wy - y) <= SNAP_TOL:
                    if abs(wx - x) < 1e-6 or abs(wy - y) < 1e-6:
                        d = abs(wx - x) + abs(wy - y)
                        if best is None or d < best[0]:
                            best = (d, (wx, wy))
        return best[1] if best else p

    def _foreign_pin_at(self, pt: tuple[float, float],
                        net: str) -> tuple[str, str] | None:
        """该坐标上是否有**其它网**的引脚。

        `_clean` 拦不住这种情况：它计算 `skip_pins` 时把"线段端点上的引脚"
        排除掉了（正常布线里端点就是目标引脚，不排除的话每条线都算压脚）。
        于是标签 stub 的落点若正好是邻脚，检查会放行——
        实测 U4.13 的标签短线直接落到 U4.14 上，把 __anon_11/__anon_12 短接。
        """
        for key, xy in self.pin_xy.items():
            if abs(xy[0] - pt[0]) <= 0.6 and abs(xy[1] - pt[1]) <= 0.6:
                if self.pin_net.get(key, net) != net:
                    return key
        return None

    def _clean(self, points: list[tuple[float, float]], net: str,
               endpoint_refs: set[str],
               skip_pins: set[tuple[str, str]] | None = None) -> bool:
        if len(points) < 2:
            return False
        for p in points:
            if not self.region.contains(p[0], p[1]):
                return False
        if skip_pins is None:
            skip_pins = {(r, n) for (r, n), xy in self.pin_xy.items() if xy in (points[0], points[-1])}
        for a, b in zip(points, points[1:]):
            if a == b:
                continue
            if self._pin_on_seg(a, b, skip_pins):
                return False
            if self._hits_bbox(a, b, endpoint_refs):
                return False
            if self._t_hit(a, b, net):
                return False
        return True

    # ------------------------------------------------------------ 多脚网络
    def _plan_trunk(self, pts: list[tuple[tuple[str, str], tuple[float, float]]],
                    axis: str, coord: float, net: str):
        """把一个多脚网络布成「一条主干 + 每个脚一条支线」。

        axis="h" 表示水平主干（y=coord），"v" 表示竖直主干（x=coord）。
        返回 (bends, length, paths) 或 None。
        """
        branches: list[list[tuple[float, float]]] = []
        landings: list[float] = []
        bends = 0
        length = 0.0
        for key, p in pts:
            along = p[1] if axis == "h" else p[0]
            if abs(along - coord) < 1e-6:
                landings.append(p[0] if axis == "h" else p[1])
                continue
            variants: list[list[tuple[float, float]]] = []
            if axis == "h":
                variants.append([p, (p[0], coord)])
                for dx in (10.0, -10.0, 20.0, -20.0):
                    variants.append([p, (p[0] + dx, p[1]), (p[0] + dx, coord)])
            else:
                variants.append([p, (coord, p[1])])
                for dy in (10.0, -10.0, 20.0, -20.0):
                    variants.append([p, (p[0], p[1] + dy), (coord, p[1] + dy)])
            chosen = None
            for v in variants:
                if self._clean(v, net, {key[0]}, skip_pins=self._net_pins(net)):
                    chosen = v
                    break
            if chosen is None:
                return None
            branches.append(chosen)
            landings.append(chosen[-1][0] if axis == "h" else chosen[-1][1])
            bends += len(chosen) - 2
            length += sum(abs(a[0] - b[0]) + abs(a[1] - b[1])
                          for a, b in zip(chosen, chosen[1:]))
        if not landings:
            return None
        lo, hi = min(landings), max(landings)
        if hi - lo < 1e-6 and not branches:
            # 所有脚都落在主干上且共点：只需要把最远的两点连起来
            lo, hi = min(p[0] if axis == "h" else p[1] for _k, p in pts), \
                     max(p[0] if axis == "h" else p[1] for _k, p in pts)
        if hi - lo < 1e-6:
            return None
        # 主干必须**经过每一个落点**：连通性求解器只按顶点坐标并网，
        # 落在主干中段的分支端点不算节点，会被判成断网。
        stops = sorted({round(v, 3) for v in landings})
        if axis == "h":
            trunk = [(v, coord) for v in stops]
        else:
            trunk = [(coord, v) for v in stops]
        for a, b in zip(trunk, trunk[1:]):
            if not self._clean([a, b], net, set(), skip_pins=self._net_pins(net)):
                return None
        length += hi - lo
        paths = [trunk] + branches
        return bends, length, paths

    def _net_pins(self, net: str) -> set[tuple[str, str]]:
        return {(p.split(".", 1)[0], p.split(".", 1)[1]) for p in self.nets.get(net, [])}

    def _ugliness(self, paths: list[list[tuple[float, float]]], net: str) -> float:
        """一组走线的「不顺畅」代价：与异网导线交叉 + 压在别的引脚出线通道上。"""
        own = self._net_pins(net)
        cost = 0.0
        for path in paths:
            for a, b in zip(path, path[1:]):
                for wnet, c, d in self.wires + self.planned_segs:
                    if wnet != net and _crosses(a, b, c, d):
                        cost += W_CROSS
                for (ref, num), xy in self.all_pins.items():
                    if (ref, num) in own:
                        continue
                    comp = self.components.get(ref)
                    if comp is None:
                        continue
                    dx, dy = _pin_dir(comp, num)
                    if _crosses(a, b, xy, (xy[0] + dx * CORRIDOR, xy[1] + dy * CORRIDOR)):
                        cost += W_CORRIDOR
        return cost

    def _route_multi(self, keys: list[tuple[str, str]], net: str) -> bool:
        """3 脚以上网络：先试主干线，再试生成树，取更顺畅的一种。"""
        pts = [(k, self.pin_xy[k]) for k in keys if k in self.pin_xy]
        if len(pts) < 2:
            return True
        if len(pts) == 2:
            return self._route_two(pts[0][1], pts[1][1], net, {pts[0][0][0], pts[1][0][0]})

        coords_h = sorted({round(p[1], 3) for _k, p in pts})
        coords_v = sorted({round(p[0], 3) for _k, p in pts})
        best = None
        for axis, coords in (("h", coords_h), ("v", coords_v)):
            med = coords[len(coords) // 2]
            cand = set()
            for c in coords:
                for d in (0.0, 10.0, -10.0, 20.0, -20.0, 30.0, -30.0):
                    cand.add(round(c + d, 3))
            # 主干允许离引脚远一点：贴着一排引脚走线会横穿每个脚的出线
            for d in (0.0, 10.0, -10.0, 20.0, -20.0, 30.0, -30.0, 45.0, -45.0,
                      60.0, -60.0, 80.0, -80.0, 100.0, -100.0):
                cand.add(round(med + d, 3))
            for c in sorted(cand):
                if axis == "h":
                    if not (self.region.y1 <= c <= self.region.y2):
                        continue
                elif not (self.region.x1 <= c <= self.region.x2):
                    continue
                plan = self._plan_trunk(pts, axis, c, net)
                if plan is None:
                    continue
                bends, length, paths = plan
                trunk = paths[0]
                key = (self._ugliness(paths, net), bends, length, axis, c)
                if best is None or key < best[0]:
                    best = (key, paths)

        # 生成树方案：Prim，优先连最近的已连通脚。先快照，差就回滚。
        snap_wires = list(self.wires)
        snap_ops = len(self.result.operations)
        tree_ok = True
        connected = [pts[0]]
        rest = list(pts[1:])
        while rest:
            _d, a, b = min(
                ((abs(a[1][0] - b[1][0]) + abs(a[1][1] - b[1][1]), a, b)
                 for a in connected for b in rest),
                key=lambda t: t[0],
            )
            if not self._route_two(a[1], b[1], net, {a[0][0], b[0][0]},
                                  skip_pins=self._net_pins(net)):
                tree_ok = False
                break
            connected.append(b)
            rest.remove(b)
        tree_paths = [[a, b] for _n, a, b in self.wires[len(snap_wires):]]
        tree_ugly = self._ugliness(tree_paths, net) if tree_ok else None

        if best is None and not tree_ok:
            return False
        if best is not None and (not tree_ok or best[0][0] <= tree_ugly):
            # 回滚生成树，改用主干线
            self.wires = snap_wires
            del self.result.operations[snap_ops:]
            for path in best[1]:
                self._add(path, net, snap=False)
        return True

    def _split_points(self, a, b, net: str) -> list[tuple[float, float]]:
        """线段内部需要打断成顶点的位置。

        `conn.solve` 只按「顶点坐标完全重合」并网，落在导线中段的引脚/落点
        不算节点。所以同网引脚、同网导线端点与交叉点都必须变成顶点。
        """
        if a == b:
            return []
        pts: set[tuple[float, float]] = set()
        own = self._net_pins(net)
        for (ref, num), xy in self.all_pins.items():
            if (ref, num) not in own:
                continue
            if xy == a or xy == b:
                continue
            if _seg_pt_dist(a, b, xy) <= 0.6:
                pts.add(xy)
        for wnet, c, d in self.wires:
            if wnet != net:
                continue
            for p in (c, d):
                if p == a or p == b:
                    continue
                if _seg_pt_dist(a, b, p) <= 0.6:
                    pts.add(p)
            hit = _cross_point(a, b, c, d)
            if hit is not None:
                pts.add(hit)
        if not pts:
            return []
        axis = 0 if abs(a[0] - b[0]) > abs(a[1] - b[1]) else 1
        return sorted(pts, key=lambda p: p[axis])

    def _add(self, points: list[tuple[float, float]], net: str, label: bool = False,
             snap: bool = True) -> None:
        if snap:
            snapped = [self._snap_point(points[0], net)]
            for p in points[1:]:
                snapped.append(self._snap_point(p, net))
        else:
            # 多脚主干的几何已经逐段校验过，再吸附反而可能把落点从主干上拽走，
            # 造成「看着连上、求解器认为断开」。
            snapped = list(points)
        pts = [snapped[0]]
        for p in snapped[1:]:
            last = pts[-1]
            if p[0] != last[0] and p[1] != last[1]:
                # 吸附后若变成斜线，补一个正交拐点
                corner = (p[0], last[1])
                if corner != last:
                    pts.append(corner)
            if p != pts[-1]:
                pts.append(p)
        if len(pts) < 2:
            return
        # 把同网引脚/同网交点插成顶点，否则求解器不认这些连接
        expanded = [pts[0]]
        for a, b in zip(pts, pts[1:]):
            for mid in self._split_points(a, b, net):
                if mid != expanded[-1]:
                    expanded.append(mid)
            if b != expanded[-1]:
                expanded.append(b)
        pts = expanded
        # 只有“靠网名连接”的 stub 才写 NET 属性；直连导线和电源线都不写
        op_net = net if (label and not is_power(net)) else ""
        self.result.operations.append({
            "op": "add_wire", "points": [list(p) for p in pts], "net": op_net,
        })
        # 记下每个网的第一根导线：`run()` 末尾用它给"全靠直连、没写网名"的网补名字。
        # 不补的话，原本 `wire.net` 携带的网名会随着旧线一起被删掉——
        # 网表里 D4- 这类名字就凭空消失（实测 USB HUB 页丢了 11 个网名）。
        self.result.first_wire_of.setdefault(net, len(self.result.operations) - 1)
        # ``wire_nets`` 的语义是「网名已经落在图上的网」，只有真写了名字才算。
        # 原来这里无条件 add，导致补名逻辑以为该网已有名字而跳过（实测踩过）。
        if op_net:
            self.result.wire_nets.add(net)
        for a, b in zip(pts, pts[1:]):
            self.wires.append((net, a, b))

    def _route_two(self, a, b, net: str, refs: set[str],
                   skip_pins: set[tuple[str, str]] | None = None) -> bool:
        ax, ay = a
        bx, by = b
        cands: list[list[tuple[float, float]]] = []
        if ax == bx or ay == by:
            cands.append([a, b])
            # 同轴直连被中间引脚/器件挡住时，向两侧绕行
            if ax == bx:
                for off in (20, -20, 30, -30, 40, -40):
                    cands.append([a, (ax + off, ay), (ax + off, by), b])
            else:
                for off in (20, -20, 30, -30, 40, -40):
                    cands.append([a, (ax, ay + off), (bx, ay + off), b])
        else:
            cands.append([a, (bx, ay), b])
            cands.append([a, (ax, by), b])
            for off in (20, -20, 40, -40):
                my = round((ay + by) / 2 / 5) * 5 + off
                cands.append([a, (ax, my), (bx, my), b])
                mx = round((ax + bx) / 2 / 5) * 5 + off
                cands.append([a, (mx, ay), (mx, by), b])
        best = None
        for pts in cands:
            if not self._clean(pts, net, refs, skip_pins=skip_pins):
                continue
            length = sum(abs(p[0] - q[0]) + abs(p[1] - q[1]) for p, q in zip(pts, pts[1:]))
            key = (self._ugliness([pts], net), len(pts), length)
            if best is None or key < best[0]:
                best = (key, pts)
        if best is None:
            return False
        self._add(best[1], net)
        return True

    def _label_space(self, x: float, y: float, ref: str, strict: bool = True) -> bool:
        # 网名标签按 24×14 的矩形估算；只做外推避让，不做切向平移
        rect = (x - 12, y - 7, x + 12, y + 7)
        if not (self.region.x1 <= rect[0] and rect[2] <= self.region.x2 and
                self.region.y1 <= rect[1] and rect[3] <= self.region.y2):
            return False
        if not self._free_of_parts(rect, ref):
            return False
        if strict:
            # 严格模式：标签文字不压任何导线。放不下时再退到宽松模式——
            # 文字压在别的线上只是不好看，标签锚点落在异网导线上才是短接，
            # 那一条由 _clean / _t_hit 保证。
            for _net, a, b in self.wires:
                if _seg_rect(a, b, rect):
                    return False
        for r in self.flag_rects + self.label_rects:
            if min(rect[2], r[2]) - max(rect[0], r[0]) > 0 and \
               min(rect[3], r[3]) - max(rect[1], r[1]) > 0:
                return False
        return True

    def _free_of_parts(self, rect, ref: str) -> bool:
        """符号/标签矩形是否避开器件。

        对器件本体用 body 矩形（引脚框内缩），对自己只要求不压到引脚包围盒——
        旗标本来就贴在引脚旁边，用外扩 10 的占位框会把自己堵死。
        """
        for other, b in self.bodies.items():
            if other == ref:
                pin_box = self.pin_boxes.get(other)
                if pin_box and _seg_rect(rect[0:2], rect[2:4], pin_box):
                    return False
                continue
            if min(rect[2], b[2]) - max(rect[0], b[0]) > 2 and \
               min(rect[3], b[3]) - max(rect[1], b[1]) > 2:
                return False
        return True

    def _toward_net(self, key: tuple[str, str], net: str) -> tuple[float, float] | None:
        """本网其余引脚的重心相对本脚的方向（轴对齐单位向量）。

        网名 stub 只按引脚法向出线时，同侧多个网络的标签会全部挤在同一片空间里，
        还会横穿别人的布线通道。朝「该网另一端」出线，读图时标签方向也更有信息量。
        """
        others = [self.pin_xy[(r, n)] for p in self.nets.get(net, [])
                  for r, n in [p.split(".", 1)] if (r, n) in self.pin_xy and (r, n) != key]
        if not others:
            return None
        x, y = self.pin_xy[key]
        cx = sum(p[0] for p in others) / len(others)
        cy = sum(p[1] for p in others) / len(others)
        dx, dy = cx - x, cy - y
        if abs(dx) < 1e-6 and abs(dy) < 1e-6:
            return None
        if abs(dx) >= abs(dy):
            return (1.0 if dx > 0 else -1.0, 0.0)
        return (0.0, 1.0 if dy > 0 else -1.0)

    def _cross_count(self, a, b, net: str) -> int:
        """线段与异网已有导线 / 已规划线段的交叉数。"""
        n = 0
        for wnet, c, d in list(self.wires) + list(self.planned_segs):
            if wnet != net and _crosses(a, b, c, d):
                n += 1
        return n

    def _can_flag(self, net: str) -> bool:
        """这条网能不能用**电源旗标符号**表示。

        判据不能只看名字像不像电源：EDA 里电源旗标是**具体符号**
        （Ground-GND / Power-5V / Power-AGND），网名固定在符号文档里。
        页上没有 `VREF` 这个符号时，就算 `is_power("VREF")` 为真也放不出旗标 ——
        原图里 VREF 本来就是**网名标签**，不是电源符号。

        模拟电路尤其容易踩：VREF / VBIAS / AIN+ / VCM 之类都被关键字表判成电源，
        但页上只有 GND/+5V/AGND 三种符号，于是整页写入失败。

        判据以**旗标符号存在**为准：工程里既然有该网的旗标符号（flag_templates 来自
        实际放进页面的旗标），它就是电源网，不必再看名字像不像（D3V3/DVDD 这类
        带前缀的名字曾被 is_power 漏判，被当信号网沿芯片边布线，把一排引脚并进来）。
        """
        return net in self.flag_templates

    def _label_pin(self, key: tuple[str, str], net: str, flag: bool = False) -> None:
        # 能放旗标的电源网只允许旗标；单脚网络没有其他连接对象，不需要网名
        if self._can_flag(net) or len(self.nets.get(net, [])) < 2:
            return
        comp = self.components[key[0]]
        x, y = self.pin_xy[key]
        if comp.ref.upper().startswith(("J", "CN", "H", "USB")):
            # 排针引脚沿直线排列，法向取“朝向分区内部”，仍只做外推避让
            dx = 1.0 if comp.x < (self.region.x1 + self.region.x2) / 2 else -1.0
            dy = 0.0
        else:
            dx, dy = _pin_dir(comp, key[1])
        # 出线方向优先级：朝本网另一端 > 引脚法向 > 其余三个方向。
        # 朝对端能避免同侧一堆标签全往引脚法向堆，也少穿别人的通道。
        toward = self._toward_net(key, net)
        dirs: list[tuple[float, float]] = []
        for d in (toward, (dx, dy)):
            if d is not None and d not in dirs:
                dirs.append(d)
        for d in ((dx, dy), (dy, -dx), (-dy, dx), (-dx, -dy)):
            if d not in dirs:
                dirs.append(d)

        # 标签是最后放的：候选要通过避让检查，但没有"交叉"这道硬门槛，
        # 所以必须**显式**按交叉数排序，否则 stub 会横穿前一天布好的主干。
        # 先严格（文字不压任何导线），放不下再退宽松。
        chosen = None
        for strict in (True, False):
            best: tuple[tuple[int, int, float], tuple[float, float]] | None = None
            for rank, (ndx, ndy) in enumerate(dirs):
                lengths = (20, 32, 44, 56, 68, 80) if (ndx, ndy) in (toward, (dx, dy)) \
                    else (20, 32, 44, 10, 8, 5)
                for length in lengths:
                    ex, ey = x + ndx * length, y + ndy * length
                    if not self.region.contains(ex, ey):
                        continue
                    if not self._label_space(ex, ey, key[0], strict=strict):
                        continue
                    if self._foreign_pin_at((ex, ey), net) is not None:
                        continue
                    if not self._clean([(x, y), (ex, ey)], net, {key[0]}):
                        continue
                    key_rank = (self._cross_count((x, y), (ex, ey), net), rank, length)
                    if best is None or key_rank < best[0]:
                        best = (key_rank, (ex, ey))
                    break       # 同一方向上更长的只会更糟，取最近的可用点即可
            if best is not None:
                chosen = best[1]
                break
        if chosen is None:
            # 最后兜底：不再要求「标签文字不压导线」，但**必须**不和其他网相碰。
            #
            # 原来这里只判 `region.contains`，于是两个网可以从不同引脚外推到
            # **同一个点**，两条 stub 共端点 = 直接短接。实测 RF 检波器页的
            # __anon_11 与 __anon_12 就在 (249.5,724.5) 撞上，整页被
            # L0.NET_CONFLICT 回滚。宁可留一个未连引脚（会进 unconnected 报警），
            # 也绝不能写出短接。
            for ndx, ndy in dirs:
                for length in (12, 10, 8, 6, 14, 16, 18, 20):
                    ex, ey = x + ndx * length, y + ndy * length
                    if ex == x and ey == y:
                        continue
                    if self._foreign_pin_at((ex, ey), net) is not None:
                        continue
                    if not self._clean([(x, y), (ex, ey)], net, {key[0]}):
                        continue
                    chosen = (ex, ey)
                    self.result.warnings.append(
                        f"{key[0]}.{key[1]}（{net}）标签拥挤，已贴脚放置")
                    break
                if chosen is not None:
                    break
        if chosen is None:
            self.result.unconnected.add(key)
            self.result.warnings.append(
                f"{key[0]}.{key[1]}（{net}）四周都被占用，放不下网名标签")
            return
        ex, ey = chosen
        snapped = self._snap_point((ex, ey), net)
        if snapped != (ex, ey):
            # stub 已经吸附到同网引脚/导线，不需要再挂网名
            self._add([(x, y), snapped], net)
            return
        self.result.operations.append({
            "op": "add_wire", "points": [[x, y], [ex, ey]], "net": net,
        })
        self.label_rects.append((ex - 12, ey - 7, ex + 12, ey + 7))
        self.result.label_nets.add(net)
        if flag and net in self.flag_templates:
            self.result.operations.append({
                "op": "add_flag", "template": net, "net": net, "x": ex, "y": ey,
            })

    def _rail(self, net: str, pins: list[tuple[str, str]], top: bool, index: int) -> None:
        pins = [p for p in pins if p not in self.skip_power_pins]
        if not pins:
            return
        ys = [self.pin_xy[k][1] for k in pins]
        xs = sorted({self.pin_xy[k][0] for k in pins})
        if not xs:
            return
        rail_y = (self.region.y2 - 20 - index * 18) if top else (self.region.y1 + 20 + index * 18)
        x1, x2 = min(xs) - 10, max(xs) + 10
        if x1 < self.region.x1 or x2 > self.region.x2:
            x1, x2 = max(x1, self.region.x1), min(x2, self.region.x2)
        # 轨道按分支 x 拆段，避免引脚落在导线中段
        branch_x = [x1] + xs + [x2]
        for a, b in zip(branch_x, branch_x[1:]):
            if b > a:
                self._add([(a, rail_y), (b, rail_y)], net)
        for key in pins:
            x, y = self.pin_xy[key]
            if abs(y - rail_y) < 1e-6:
                continue
            if not self._route_two((x, y), (x, rail_y), net, {key[0]}):
                self._label_pin(key, net, flag=False)
        if net in self.flag_templates:
            self.result.operations.append({
                "op": "add_flag", "template": net, "net": net, "x": x1, "y": rail_y,
            })
        self.result.wire_nets.add(net)

    def _flag_rotation(self, net: str, dx: float, dy: float) -> float:
        """电源/接地旗标朝向。实现在 patterns.flag_rotation，这里只做委托。"""
        return flag_rotation(net, dx, dy)

    def _flag_space(self, x: float, y: float, ref: str = "") -> bool:
        rect = (x - 10, y - 10, x + 10, y + 10)
        if not (self.region.x1 <= rect[0] and rect[2] <= self.region.x2 and
                self.region.y1 <= rect[1] and rect[3] <= self.region.y2):
            return False
        if not self._free_of_parts(rect, ref):
            return False
        for _net, a, b in self.wires:
            if _seg_rect(a, b, rect):
                return False
        for r in self.flag_rects:
            # 旗标之间不允许重叠；靠得近时由候选位置横向错开
            if min(rect[2], r[2]) - max(rect[0], r[0]) > 0 and \
               min(rect[3], r[3]) - max(rect[1], r[1]) > 0:
                return False
        return True

    def _place_flag(self, key: tuple[str, str], net: str,
                    dx: float, dy: float) -> bool:
        if net not in self.flag_templates:
            return False
        x, y = self.pin_xy[key]
        slot = self.flag_slots.get(key)
        if slot is not None:
            fx, fy = float(slot["x"]), float(slot["y"])
            if fx != x or fy != y:
                pts = [(x, y), (fx, y), (fx, fy)] if fx != x and fy != y else [(x, y), (fx, fy)]
                # 槽位是布局阶段预留的，不再被自身槽位矩形挡住
                self._add(pts, net)
            self.result.operations.append({
                "op": "add_flag", "template": net, "net": net,
                "x": fx, "y": fy, "rotation": float(slot.get("rotation") or 0.0),
            })
            self.flag_rects.append((fx - 12, fy - 12, fx + 12, fy + 12))
            return True
        comp = self.components[key[0]]
        length = (dx * dx + dy * dy) ** 0.5 or 1.0
        ux, uy = dx / length, dy / length
        # 先沿引脚法向向外避让，不做切向平移；法向被占满时再试两个切向。
        # 相邻脚冲突时，靠不同外推距离把旗标/标签分开。
        dirs = [(ux, uy), (-uy, ux), (uy, -ux)]
        best = None
        for ddx, ddy in dirs:
            # 外推距离上限：原来是 80，会把旗标推到很远处、引线横穿芯片/引脚列。
            # 收到 38（≈380 mil）；放不下就交给上层兜底（贴脚旗标）。
            for dist in (14, 20, 26, 32, 38):
                fx, fy = x + ddx * dist, y + ddy * dist
                if not self._flag_space(fx, fy, key[0]):
                    continue
                if fx != x and fy != y:
                    pts = [(x, y), (fx, y), (fx, fy)]
                else:
                    pts = [(x, y), (fx, fy)]
                if not self._clean(pts, net, {key[0]}):
                    continue
                # 旗标引线尽量不横穿已有信号线：先比交叉，再比距离
                rank = (self._ugliness([pts], net), abs(fx - x) + abs(fy - y),
                        0 if (ddx, ddy) == (ux, uy) else 1)
                if best is None or rank < best[0]:
                    best = (rank, fx, fy, pts, ddx, ddy)
        if best is None:
            return False
        _rank, fx, fy, pts, ddx, ddy = best
        if fx != x or fy != y:
            self._add(pts, net)
        self.result.operations.append({
            "op": "add_flag", "template": net, "net": net,
            "x": fx, "y": fy,
            "rotation": self._flag_rotation(net, ddx, ddy),
        })
        self.flag_rects.append((fx - 12, fy - 12, fx + 12, fy + 12))
        self.result.wire_nets.add(net)
        return True

    def _bus_power_columns(self, net: str, keys: list[tuple[str, str]],
                           handled: set[tuple[str, str]]) -> None:
        """同网引脚在**同一竖列**时，汇成一条竖直总线 + 一个旗标。

        为什么必须有这一步：上面按"同一水平高度"合并只适用于横向排布的引脚，
        而 IC 的电源/地脚是**沿芯片边竖直排布**、每脚各占一个 Y，
        行合并永远不触发。实测 ADS1256：U7 有 10 个 AGND 脚，
        于是整页长出 14 个 AGND 旗标，右侧被一片接地符号淹没。

        写法就是常规原理图做法：每个脚拉一小段水平短线到外侧的总线，
        总线只在一端挂**一个**旗标。位置从引脚法向外推 12 单位，
        既避开芯片本体，也不会压到相邻列的引脚。
        """
        cols: dict[tuple[int, int], list[tuple[str, str]]] = {}
        for k in keys:
            if k in handled or k not in self.pin_xy:
                continue
            comp = self.components.get(k[0])
            if comp is None:
                continue
            dx, dy = _pin_dir(comp, k[1])
            # 只处理水平出线的竖列（上下出线的交给行合并/逐脚放置）
            if abs(dx) < 0.5 or abs(dy) > 0.5:
                continue
            cols.setdefault((round(self.pin_xy[k][0]), 1 if dx > 0 else -1), []).append(k)

        for (x, sign), col in cols.items():
            if len(col) < 3:
                continue
            col.sort(key=lambda k: self.pin_xy[k][1])
            ys = [self.pin_xy[k][1] for k in col]
            if ys[-1] - ys[0] > 220:
                continue
            bus_x = x + sign * 12.0
            # 先验证每根短线都不碰其它网，再真画；宁可退回逐脚放置也不造成短接
            if not all(self._clean([(self.pin_xy[k][0], self.pin_xy[k][1]),
                                    (bus_x, self.pin_xy[k][1])], net, {k[0]})
                       for k in col):
                continue
            if not self._clean([(bus_x, ys[0]), (bus_x, ys[-1])], net,
                               {k[0] for k in col}):
                continue
            for k in col:
                px, py = self.pin_xy[k]
                self._add([(px, py), (bus_x, py)], net)
            self._add([(bus_x, ys[0]), (bus_x, ys[-1])], net)
            handled.update(col)
            # 旗标挂在总线末端（用末端那只脚的外推位置），只挂一个
            end = col[0] if sign < 0 else col[-1]
            if not self._place_flag(end, net, sign, 0):
                self._place_flag(end, net, sign, 1)

    def _route_power(self) -> None:
        """最后放电源：同高度相邻脚合并成小总线，其余就近放旗标。

        只处理**能放旗标**的电源网（见 `_can_flag`）：页上没有对应符号的
        VREF/VBIAS 之类留给信号路径走网名标签，否则整页写入失败。
        """
        power_nets = [n for n in self.nets if self._can_flag(n) and len(self.nets[n]) >= 2]
        for net in power_nets:
            keys = [(p.split(".", 1)[0], p.split(".", 1)[1]) for p in self.nets[net]]
            keys = [k for k in keys if k in self.pin_xy]
            handled: set[tuple[str, str]] = set()
            # 同一水平高度、间距不大的电源脚合并成一条小总线
            rows: dict[int, list[tuple[str, str]]] = {}
            for k in keys:
                rows.setdefault(round(self.pin_xy[k][1]), []).append(k)
            for y, row in rows.items():
                if len(row) < 2:
                    continue
                row.sort(key=lambda k: self.pin_xy[k][0])
                xs = [self.pin_xy[k][0] for k in row]
                if max(xs) - min(xs) > 100:
                    continue
                for a, b in zip(xs, xs[1:]):
                    self._add([(a, y), (b, y)], net)
                handled.update(row)
                left = row[0]
                # 旗标跟随引脚出线方向；器件旋转保证电源脚朝上、地脚朝下
                # （见 grouplayout 的电源朝向打分），所以旗标自然不倒。
                fdy = -1 if is_gnd(net) else 1
                placed = self._place_flag(left, net, 0, fdy)
                if not placed:
                    for k in row:
                        if self._place_flag(k, net, *_pin_dir(self.components[k[0]], k[1])):
                            placed = True
                            break
                if not placed:
                    # 整行都放不下旗标（被信号线/器件占位）：至少贴脚放一个，
                    # 否则这根合并总线 net="" 又无旗标 → 该网失去网名（实测 3V3 丢端口）
                    k = row[0]
                    fx, fy = self.pin_xy[k]
                    pdx, pdy = _pin_dir(self.components[k[0]], k[1])
                    self.result.operations.append({
                        "op": "add_flag", "template": net, "net": net,
                        "x": fx, "y": fy,
                        "rotation": self._flag_rotation(net, pdx, pdy),
                    })
                    self.flag_rects.append((fx - 12, fy - 12, fx + 12, fy + 12))
                    self.result.warnings.append(f"电源脚 {k[0]}.{k[1]} 放不下旗标，已贴脚放置")
            # 竖排（IC 边缘）的电源/地脚汇成竖直总线，只挂一个旗标
            self._bus_power_columns(net, keys, handled)
            for k in keys:
                if k in handled:
                    continue
                dx, dy = _pin_dir(self.components[k[0]], k[1])
                if not self._place_flag(k, net, dx, dy):
                    # 电源不生成网名；极端情况下把旗标直接贴到引脚上
                    x, y = self.pin_xy[k]
                    self.result.operations.append({
                        "op": "add_flag", "template": net, "net": net,
                        "x": x, "y": y, "rotation": self._flag_rotation(net, dx, dy),
                    })
                    self.flag_rects.append((x - 12, y - 12, x + 12, y + 12))
                    self.result.warnings.append(f"电源脚 {k[0]}.{k[1]} 放不下旗标，已贴脚放置")

    def _buckets(self, keys: list[tuple[str, str]]) -> dict[str, list[tuple[str, str]]]:
        """按二级分区把同网引脚分桶。没有分组信息时返回单桶。"""
        buckets: dict[str, list[tuple[str, str]]] = {}
        for key in keys:
            label = self.groups.get(key[0]) or ""
            buckets.setdefault(label, []).append(key)
        return buckets

    def _bucket_distance(self, a: list[tuple[str, str]],
                         b: list[tuple[str, str]]) -> float:
        """两个桶之间最近的一对引脚的曼哈顿距离。"""
        pa = [self.pin_xy[k] for k in a if k in self.pin_xy]
        pb = [self.pin_xy[k] for k in b if k in self.pin_xy]
        if not pa or not pb:
            return 0.0
        return min(abs(p[0] - q[0]) + abs(p[1] - q[1]) for p in pa for q in pb)

    def _wire(self, keys: list[tuple[str, str]], net: str,
              skip_pins: set[tuple[str, str]] | None = None) -> bool:
        """把这组引脚用导线连起来（组内连接）。"""
        if len(keys) < 2:
            return True
        if len(keys) == 2:
            a, b = self.pin_xy[keys[0]], self.pin_xy[keys[1]]
            return self._route_two(a, b, net, {keys[0][0], keys[1][0]},
                                   skip_pins=skip_pins)
        return self._route_multi(keys, net)

    def _representative(self, bucket: list[tuple[str, str]],
                        others: list[list[tuple[str, str]]]) -> tuple[str, str]:
        """桶内挂网名标签的代表脚：离其他桶最近的那个。

        选最近的不是为了好看——标签挂在这一侧，读图的人能顺着它看出
        "这个节点要去对面那个组"，而不是在组内随便找个脚挂个名字。
        """
        best: tuple[float, tuple[str, str]] | None = None
        for key in bucket:
            xy = self.pin_xy.get(key)
            if xy is None:
                continue
            d = 0.0
            for other in others:
                pts = [self.pin_xy[k] for k in other if k in self.pin_xy]
                if pts:
                    d += min(abs(xy[0] - q[0]) + abs(xy[1] - q[1]) for q in pts)
            if best is None or d < best[0]:
                best = (d, key)
        return best[1] if best else bucket[0]

    def _route_signal_net(self, net: str, keys: list[tuple[str, str]]) -> None:
        """一个信号网的布线决策：组内导线、组间网名。

        为什么按二级分区拆桶而不是整网一刀切：
        NRST 有 4 个脚——复位组里 3 个（R/C/SW 共节点）+ 芯片 1 个。
        整网退回网名要挂 4 个标签，而且组内那 3 个本该直接短接的脚也变成
        "各自贴个名字"；按桶拆开后组内只画导线、每组只挂 1 个标签，2 个标签就够，
        图上还能看出"复位组是这一坨、芯片是那一坨"。
        """
        buckets = self._buckets(keys)
        if len(buckets) <= 1:
            # 单组（或没有分组信息）：整网走线，连不上才退回标签
            if not self._wire(keys, net):
                for key in keys:
                    self._label_pin(key, net, flag=False)
            return

        labels = sorted(buckets)
        groups = [buckets[label] for label in labels]

        # 相邻的组直接连：晶振紧贴芯片这种，导线比网名清楚
        near = all(
            self._bucket_distance(groups[i], groups[j]) <= CROSS_GROUP_SPAN
            for i in range(len(groups)) for j in range(i + 1, len(groups))
        )
        if near:
            for members in groups:
                if len(members) >= 2:
                    self._wire(members, net)
            # 用生成树把各桶的代表脚连成一片
            reps = [self._representative(g, [o for o in groups if o is not g]) for g in groups]
            connected = [reps[0]]
            rest = reps[1:]
            while rest:
                _d, a, b = min(
                    ((abs(self.pin_xy[a][0] - self.pin_xy[b][0]) +
                      abs(self.pin_xy[a][1] - self.pin_xy[b][1]), a, b)
                     for a in connected for b in rest),
                    key=lambda t: t[0],
                )
                if not self._route_two(self.pin_xy[a], self.pin_xy[b], net,
                                       {a[0], b[0]}, skip_pins=self._net_pins(net)):
                    break
                connected.append(b)
                rest.remove(b)
            if not rest:
                return
            # 有的代表脚连不上：已连成一串的那部分必须**留一个标签**，
            # 否则它们只有导线、没有名字，而另一侧挂的是标签——两边永远合不到一个网。
            self._label_pin(connected[0], net, flag=False)
            for key in rest:
                self._label_pin(key, net, flag=False)
            return

        # 组间远：组内导线，每组挂一个网名标签表示组间连接
        for members in groups:
            if len(members) >= 2:
                if not self._wire(members, net):
                    for key in members:
                        self._label_pin(key, net, flag=False)
        for members in groups:
            rep = self._representative(members, [o for o in groups if o is not members])
            self._label_pin(rep, net, flag=False)

    def run(self) -> RouteResult:
        # 只有"有旗标符号"的电源网走旗标路径；其余（VREF/VBIAS 这类命名电源）
        # 当普通信号网处理，用网名标签表达。判据见 `_can_flag`。
        power_nets = [n for n in self.nets if self._can_flag(n) and len(self.nets[n]) >= 2]
        signal_nets = [n for n in self.nets if n not in power_nets]

        # 先布信号，最后放电源；避免电源轨/旗标挡住信号线
        for net in signal_nets:
            keys = [(p.split(".", 1)[0], p.split(".", 1)[1]) for p in self.nets[net]]
            self._route_signal_net(net, keys)
        self._route_power()
        self._stamp_missing_net_names()
        return self.result

    def _stamp_missing_net_names(self) -> None:
        """给"全靠直连、没写网名"的网补上网名。

        为什么要补：原图里 `D4-` 这类信号网名是挂在**导线自己**的 `net` 属性上的。
        `existing` 模式会先删掉旧导线，再重新布；新布出来的直连线如果没写网名，
        那个名字就随着旧线一起消失了——网表从 23 个有名网变 21 个，
        D4-/D3-/D2-/D1- 全成了 `<unnamed>`。电气上还通，但设计语义丢了。

        补在**第一根导线**上而不是加标签：不改几何、不加视觉噪点，
        与原图"导线自带网名"的写法一致。能放旗标的电源网已有名字，不重复补；
        但没有旗标符号的 VREF/VBIAS 仍需要这一笔，否则重排后名字会丢。
        """
        for net, idx in self.result.first_wire_of.items():
            if net in self.result.wire_nets or net in self.result.label_nets:
                continue
            if self._can_flag(net):
                continue
            op = self.result.operations[idx]
            if op.get("op") != "add_wire" or op.get("net"):
                continue
            op["net"] = net
            self.result.wire_nets.add(net)


def score_route(result: RouteResult) -> tuple[int, int, int, int, float]:
    """给一次布线结果打分，越小越好。

    返回 (断开的引脚数, 网名标签数, 交叉数, 折弯数, 线长)。
    断开必须排第一：宁可多几个标签，也不能让网络断掉。
    """
    wires = [o for o in result.operations if o.get("op") == "add_wire"]
    labels = sum(1 for o in wires if o.get("net"))
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    bends = 0
    length = 0.0
    for o in wires:
        pts = [tuple(p) for p in o["points"]]
        bends += max(0, len(pts) - 2)
        for a, b in zip(pts, pts[1:]):
            segs.append((a, b))
            length += abs(a[0] - b[0]) + abs(a[1] - b[1])
    cross = sum(1 for i, (a1, b1) in enumerate(segs)
                for a2, b2 in segs[i + 1:] if _crosses(a1, b1, a2, b2))
    return (len(result.unconnected), labels, cross, bends, round(length, 1))


def rank_route(result: RouteResult) -> float:
    """把五元组折成一个标量，方便不同候选之间比较。

    标签权重 400 ≈ 4 个交叉：宁可多 3 个交叉，也不愿多一个网名标签；
    但不会为了省 1 个标签去多画 5 个交叉。断开的引脚权重远高于其它项。
    """
    broken, labels, cross, bends, length = score_route(result)
    return broken * 100000.0 + labels * 400.0 + cross * 100.0 + bends * 10.0 + length * 0.1


def route(
    components: list[DesignComponent],
    nets: dict[str, list[str]],
    region: Region,
    flag_templates: set[str] | None = None,
    skip_power_pins: set[tuple[str, str]] | None = None,
    extra_rects: list[tuple[float, float, float, float]] | None = None,
    groups: dict[str, str] | None = None,
    flag_slots: list[dict[str, Any]] | None = None,
) -> RouteResult:
    return Router(components, nets, region, flag_templates,
                  skip_power_pins, extra_rects, groups, flag_slots).run()
