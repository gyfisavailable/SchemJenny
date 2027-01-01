"""SchemJenny — 原理图混合布线

wire-first：
* 电源/GND 走顶部/底部电源轨，每个引脚用竖线落到轨上；
* 两脚信号网优先直连/L/Z；
* 连不成、或三脚以上的信号网，才退回 stub + 网名。

所有几何检查都是确定性的：不穿引脚、不穿器件 bbox、不与其他网 T 接。
"""

from __future__ import annotations

import re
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
    #: operations 下标 -> 真实所属网名（未写 net 属性的直连线/电源线也记录，供美观统计区分同网/异网）。
    wire_net_by_op: dict[int, str] = field(default_factory=dict)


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
#: 以下都是美观软惩罚，单次加罚都必须严格小于 W_CROSS：
#: 宁可多一个交叉，也不能靠美观项改变硬连通 / 交叉优先的决策。
#: 两条异网平行线段靠得比这个间距还近时罚分（仍算 1 个交叉更亏）。
WIRE_GAP = 8.0
W_PARALLEL_NEAR = 25.0
#: 走线贴进非端点器件本体外扩这个距离内时罚分。
BODY_CLEARANCE = 6.0
W_BODY_HUG = 18.0
#: 从引脚反向 / 侧向出线的罚分（反向再乘 2）。
W_WRONG_EXIT = 35.0
#: 路径内部出现比这个长度还短的段（小碎步）时罚分。
MIN_JOG = 8.0
W_SHORT_JOG = 15.0
#: 跨二级分区时，超过这个距离（曼哈顿）的连接改用网名，不再拉长导线。
#: 收紧到 40：二级分区之间宁可各挂网名标签，也不为了拉线把两个分区挤在一起。
CROSS_GROUP_SPAN = 40.0
#: 同一组内也要拐两个弯、且跨度超过这个值时，同样改用网名。
LONG_WIRE_SPAN = 320.0
#: 端点吸附半径（坐标单位，1 单位 = 10 mil）。必须远小于引脚间距。
SNAP_TOL = 2.0


def _parallel_near(a, b, c, d) -> bool:
    """两条正交线段是否平行、投影重叠，且垂直间距落在 (0, WIRE_GAP) 内。"""
    if a == b or c == d:
        return False
    a_h, c_h = abs(a[1] - b[1]) < 1e-9, abs(c[1] - d[1]) < 1e-9
    a_v, c_v = abs(a[0] - b[0]) < 1e-9, abs(c[0] - d[0]) < 1e-9
    if a_h and c_h:
        dist = abs(a[1] - c[1])
        overlap = min(max(a[0], b[0]), max(c[0], d[0])) - \
            max(min(a[0], b[0]), min(c[0], d[0]))
    elif a_v and c_v:
        dist = abs(a[0] - c[0])
        overlap = min(max(a[1], b[1]), max(c[1], d[1])) - \
            max(min(a[1], b[1]), min(c[1], d[1]))
    else:
        return False
    return overlap > 1e-6 and 1e-6 < dist < WIRE_GAP


def _seg_exit_dot(endpoint, neighbor, comp, num) -> float | None:
    """端点处「沿导线离开引脚」的方向与引脚外法向的点积（已归一化）。"""
    dx, dy = _pin_dir(comp, num)
    vx, vy = neighbor[0] - endpoint[0], neighbor[1] - endpoint[1]
    norm = (vx * vx + vy * vy) ** 0.5
    if norm < 1e-9:
        return None
    return (vx * dx + vy * dy) / norm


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
        direct_nets: set[str] | None = None,
        wire_hints: dict[str, list[list[tuple[float, float]]]] | None = None,
        external_nets: set[str] | None = None,
    ) -> None:
        self.components = {c.ref: c for c in components}
        self.nets = nets
        self.region = region
        self.flag_templates = flag_templates or set()
        #: 明确要求「跨组也用导线直连」的网（多级级联的级间网）
        self.direct_nets = direct_nets or set()
        #: 在本分区之外仍有连接（跨区/跨页）的网络名；直连导线上必须保留网名
        self.external_nets = external_nets or set()
        #: 模板指定的固定走线（net -> [折线点列表]）：这些网按给定折线直连
        #: （如 SK 跟随器从运放下方绕行），不再交给自动找路。
        self.wire_hints = {
            str(net): [[(float(p[0]), float(p[1])) for p in path]
                       for path in paths]
            for net, paths in (wire_hints or {}).items() if paths
        }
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
        used_rails: list[float] = []
        bends = 0
        length = 0.0
        for key, p in pts:
            along = p[1] if axis == "h" else p[0]
            if abs(along - coord) < 1e-6:
                landings.append(p[0] if axis == "h" else p[1])
                continue
            variants: list[list[tuple[float, float]]] = []
            comp = self.components.get(key[0])
            pdx, pdy = _pin_dir(comp, key[1]) if comp is not None else (0.0, 0.0)
            if axis == "h":
                variants.append([p, (p[0], coord)])
                if pdx < -0.5:
                    dxs = (-16.0, -24.0, -32.0, -40.0, -10.0, -20.0, -30.0, 10.0, 20.0, 30.0)
                elif pdx > 0.5:
                    dxs = (16.0, 24.0, 32.0, 40.0, 10.0, 20.0, 30.0, -10.0, -20.0, -30.0)
                else:
                    dxs = (10.0, -10.0, 20.0, -20.0, 32.0, -32.0)
                # 优先把同网已有支线用过的竖直导轨加入候选，避免隔几单位画双轨
                seen_rx: set[float] = set()
                for rx in used_rails:
                    rval = round(rx, 3)
                    if abs(rval - p[0]) > 1e-6 and rval not in seen_rx:
                        seen_rx.add(rval)
                        variants.append([p, (rval, p[1]), (rval, coord)])
                for dx in dxs:
                    rval = round(p[0] + dx, 3)
                    if rval not in seen_rx:
                        seen_rx.add(rval)
                        variants.append([p, (rval, p[1]), (rval, coord)])
            else:
                variants.append([p, (coord, p[1])])
                if pdy < -0.5:
                    dys = (-10.0, -20.0, -30.0, 10.0, 20.0, 30.0)
                elif pdy > 0.5:
                    dys = (10.0, 20.0, 30.0, -10.0, -20.0, -30.0)
                else:
                    dys = (10.0, -10.0, 20.0, -20.0, 30.0, -30.0)
                seen_ry: set[float] = set()
                for ry in used_rails:
                    rval = round(ry, 3)
                    if abs(rval - p[1]) > 1e-6 and rval not in seen_ry:
                        seen_ry.add(rval)
                        variants.append([p, (p[0], rval), (coord, rval)])
                for dy in dys:
                    rval = round(p[1] + dy, 3)
                    if rval not in seen_ry:
                        seen_ry.add(rval)
                        variants.append([p, (p[0], rval), (coord, rval)])
            best_v: tuple[tuple[int, float, int, float], list[tuple[float, float]]] | None = None
            for v in variants:
                if not self._clean(v, net, {key[0]}, skip_pins=self._net_pins(net)):
                    continue
                dot = _seg_exit_dot(v[0], v[1], comp, key[1]) if comp is not None else None
                # 反向折回器件本体内必须排在所有正向/侧向出线之后，
                # 否则多脚芯片的邻脚 corridor 罚分（2×120）会压过反向罚分（70），
                # 反而把线拽进芯片肚子里（实测 NE555 U41.2 踩过）。
                backward = 1 if (dot is not None and dot < -0.5) else 0
                v_len = sum(abs(a[0] - b[0]) + abs(a[1] - b[1])
                            for a, b in zip(v, v[1:]))
                # 严惩同网支线与已有支线近距平行（如相差 2 单位的假双轨），鼓励重合复用
                twin_pen = 0.0
                if len(v) == 3:
                    rail = v[1][0] if axis == "h" else v[1][1]
                    for ur in used_rails:
                        gap = abs(rail - ur)
                        if 0.05 < gap < 8.0:
                            twin_pen += 500.0
                v_key = (backward, self._ugliness([v], net) + twin_pen, len(v), v_len)
                if best_v is None or v_key < best_v[0]:
                    best_v = (v_key, v)
            if best_v is None:
                return None
            chosen = best_v[1]
            if len(chosen) == 3:
                rail_val = chosen[1][0] if axis == "h" else chosen[1][1]
                if not any(abs(rail_val - ur) <= 0.05 for ur in used_rails):
                    used_rails.append(rail_val)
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
        """一组走线的「不顺畅」代价：硬冲突 + 平行贴线 / 贴体 / 错误出线 / 小碎步。"""
        own = self._net_pins(net)
        cost = 0.0

        def _own_pin_at(pt: tuple[float, float]) -> tuple[str, str] | None:
            for key in own:
                xy = self.pin_xy.get(key)
                if xy is not None and abs(xy[0] - pt[0]) <= 1e-6 and \
                        abs(xy[1] - pt[1]) <= 1e-6:
                    return key
            return None

        for path in paths:
            if not path:
                continue
            # 路径两端所在器件即使被线贴近也不算「贴体」：引脚本来就要从本体边缘出线。
            end_refs = {ref for (ref, _num), xy in self.all_pins.items()
                        if any(abs(xy[0] - pt[0]) <= 1e-6 and
                               abs(xy[1] - pt[1]) <= 1e-6
                               for pt in (path[0], path[-1]))}
            segs = list(zip(path, path[1:]))
            for i, (a, b) in enumerate(segs):
                for wnet, c, d in self.wires + self.planned_segs:
                    if wnet == net:
                        continue
                    if _crosses(a, b, c, d):
                        cost += W_CROSS
                    # 与异网导线平行且贴得太近：不短路，但读图很乱
                    if _parallel_near(a, b, c, d):
                        cost += W_PARALLEL_NEAR
                for (ref, num), xy in self.all_pins.items():
                    if (ref, num) in own:
                        continue
                    comp = self.components.get(ref)
                    if comp is None:
                        continue
                    dx, dy = _pin_dir(comp, num)
                    if _crosses(a, b, xy, (xy[0] + dx * CORRIDOR, xy[1] + dy * CORRIDOR)):
                        cost += W_CORRIDOR
                # 贴进非端点器件本体的外扩安全区
                for ref, rect in self.bodies.items():
                    if ref in end_refs:
                        continue
                    expanded = (rect[0] - BODY_CLEARANCE, rect[1] - BODY_CLEARANCE,
                                rect[2] + BODY_CLEARANCE, rect[3] + BODY_CLEARANCE)
                    if _seg_rect(a, b, expanded):
                        cost += W_BODY_HUG
                # 路径内部的小碎步
                if 1 <= i <= len(segs) - 2:
                    if abs(a[0] - b[0]) + abs(a[1] - b[1]) < MIN_JOG:
                        cost += W_SHORT_JOG
            # 首尾两段：从引脚反向/侧向出线罚分
            if len(path) >= 2:
                for endpoint, neighbor in ((path[0], path[1]), (path[-1], path[-2])):
                    key = _own_pin_at(endpoint)
                    if key is None:
                        continue
                    comp = self.components.get(key[0])
                    if comp is None:
                        continue
                    dot = _seg_exit_dot(endpoint, neighbor, comp, key[1])
                    if dot is None:
                        continue
                    if dot < -0.5:
                        cost += W_WRONG_EXIT * 2.0
                    elif abs(dot) < 0.5:
                        cost += W_WRONG_EXIT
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
            for idx in [k for k in self.result.wire_net_by_op if k >= snap_ops]:
                del self.result.wire_net_by_op[idx]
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

    @staticmethod
    def _simplify_path(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
        """去掉连续重复点与共线中间点，只保留外端点。

        只做几何化简；同网引脚/交点会在随后的 `_split_points` 中重新插回，
        因此不会破坏 `conn.solve` 依赖的顶点重合连通规则。
        """
        out: list[tuple[float, float]] = []
        for p in points:
            if out and p == out[-1]:
                continue
            while len(out) >= 2:
                a, b = out[-2], out[-1]
                same_x = abs(a[0] - b[0]) <= 1e-9 and abs(b[0] - p[0]) <= 1e-9
                same_y = abs(a[1] - b[1]) <= 1e-9 and abs(b[1] - p[1]) <= 1e-9
                if not (same_x or same_y):
                    break
                out.pop()
            if not out or p != out[-1]:
                out.append(p)
        return out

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
        # 先做几何化简，再交给 `_split_points` 把同网引脚/交点重新插成顶点，
        # 这样既去掉共线碎点，又保持 `conn.solve` 需要的按顶点并网。
        pts = self._simplify_path(pts)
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
        # 只有“靠网名连接”的 stub/主干才写 NET 属性；有旗标的电源网不写
        op_net = net if (label and not self._can_flag(net)) else ""
        op_idx = len(self.result.operations)
        self.result.operations.append({
            "op": "add_wire", "points": [list(p) for p in pts], "net": op_net,
        })
        self.result.wire_net_by_op[op_idx] = net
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
                for off in (20, -20, 30, -30, 40, -40, 60, -60):
                    cands.append([a, (ax + off, ay), (ax + off, by), b])
            else:
                for off in (20, -20, 30, -30, 40, -40, 60, -60):
                    cands.append([a, (ax, ay + off), (bx, ay + off), b])
        else:
            cands.append([a, (bx, ay), b])
            cands.append([a, (ax, by), b])
            # off=0 是对称居中的 Z 形候选，排在最前；原实现漏掉了它。
            for off in (0, 10, -10, 20, -20, 40, -40, 60, -60):
                my = round((ay + by) / 2 / 5) * 5 + off
                cands.append([a, (ax, my), (bx, my), b])
                mx = round((ax + bx) / 2 / 5) * 5 + off
                cands.append([a, (mx, ay), (mx, by), b])
        # 识别两端引脚，严禁在存在合法正向出线路径时退化为倒插穿体出线
        end_pins: list[tuple[tuple[float, float], str, str]] = []
        for k, xy in self.pin_xy.items():
            if k[0] not in refs:
                continue
            if (abs(xy[0] - ax) <= 1e-6 and abs(xy[1] - ay) <= 1e-6) or (
                abs(xy[0] - bx) <= 1e-6 and abs(xy[1] - by) <= 1e-6
            ):
                end_pins.append((xy, k[0], k[1]))
        best = None
        for pts in cands:
            if not self._clean(pts, net, refs, skip_pins=skip_pins):
                continue
            rev_cnt = 0
            for ep, nbr in ((pts[0], pts[1]), (pts[-1], pts[-2])):
                for xy, r_ep, p_ep in end_pins:
                    if abs(xy[0] - ep[0]) <= 1e-6 and abs(xy[1] - ep[1]) <= 1e-6:
                        comp = self.components.get(r_ep)
                        if comp is not None:
                            dot = _seg_exit_dot(ep, nbr, comp, p_ep)
                            if dot is not None and dot < -0.5:
                                rev_cnt += 1
                        break
            length = sum(abs(p[0] - q[0]) + abs(p[1] - q[1]) for p, q in zip(pts, pts[1:]))
            key = (rev_cnt, self._ugliness([pts], net), len(pts), length)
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
        dx, dy = _pin_dir(comp, key[1])
        # 出线方向优先级：引脚物理法向优先；仅当本网另一端方向不与引脚法向相反
        # （避免反向穿过自身本体，如左侧引脚的排针朝右侧同伴穿体）时才提前参考 toward。
        toward = self._toward_net(key, net)
        dirs: list[tuple[float, float]] = [(dx, dy)]
        if toward is not None and toward != (-dx, -dy) and toward not in dirs:
            if abs(toward[0] * dx + toward[1] * dy) < 0.5:
                # 垂直方向放引脚法向之后，确保直出优先、不折弯穿排
                dirs.append(toward)
        for d in ((dy, -dx), (-dy, dx), (-dx, -dy)):
            if d not in dirs:
                dirs.append(d)

        # 标签是最后放的：候选要通过避让检查，但没有"交叉"这道硬门槛，
        # 所以必须**显式**按交叉数排序，否则 stub 会横穿前一天布好的主干。
        # 先严格（文字不压任何导线），放不下再退宽松。
        chosen = None
        for strict in (True, False):
            best: tuple[tuple[int, int, float], tuple[float, float]] | None = None
            for rank, (ndx, ndy) in enumerate(dirs):
                lengths = (30, 35, 44, 56, 68, 80, 20) if (ndx, ndy) in (toward, (dx, dy)) \
                    else (20, 30, 44, 10, 8, 5)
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
        op_idx = len(self.result.operations)
        self.result.operations.append({
            "op": "add_wire", "points": [[x, y], [ex, ey]], "net": net, "stub": True,
        })
        self.result.wire_net_by_op[op_idx] = net
        self.label_rects.append((ex - 12, ey - 7, ex + 12, ey + 7))
        self.result.label_nets.add(net)
        if flag and net in self.flag_templates:
            self.result.operations.append({
                "op": "add_flag", "template": net, "net": net,
                "x": ex, "y": ey,
                "rotation": self._flag_rotation(net, ex - x, ey - y),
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
            # 旗标挂在轨道左端、朝左（方向 = 从连线端点指向旗标）：GND 往左=270，
            # 电源往左=90；不给朝向时写入层会退回模板自身的旋转。
            self.result.operations.append({
                "op": "add_flag", "template": net, "net": net,
                "x": x1, "y": rail_y,
                "rotation": self._flag_rotation(net, -1.0, 0.0),
            })
        self.result.wire_nets.add(net)

    def _flag_rotation(self, net: str, dx: float, dy: float) -> float:
        """电源/接地旗标朝向。实现在 patterns.flag_rotation，这里只做委托。"""
        return flag_rotation(net, dx, dy)

    def _flag_space(
        self,
        x: float,
        y: float,
        ref: str = "",
        fdx: float = 0.0,
        fdy: float = 0.0,
    ) -> bool:
        # 符号物理本体只向 (fdx, fdy) 方向延伸，垂直于延伸方向的半宽仅 5~6（Power-5V 宽 10）；
        # 若固定用 ±10×±10 闭区间查导线，夹在标准 10 间距相邻引脚之间的电源/地脚会被误判撞线、
        # 被迫退化成贴脚旗标。按朝向收紧导线净空盒即可消除假碰撞，同时仍防止压线。
        if abs(fdx) > 0.5:
            sx = 1.0 if fdx > 0 else -1.0
            wire_rect = (
                x + (1.5 if sx > 0 else -10.0),
                y - 6.5,
                x + (10.0 if sx > 0 else -1.5),
                y + 6.5,
            )
            bound_rect = (
                x + (-2.0 if sx > 0 else -10.0),
                y - 7.5,
                x + (10.0 if sx > 0 else 2.0),
                y + 7.5,
            )
        elif abs(fdy) > 0.5:
            sy = 1.0 if fdy > 0 else -1.0
            wire_rect = (
                x - 7.0,
                y + (1.5 if sy > 0 else -10.0),
                x + 7.0,
                y + (10.0 if sy > 0 else -1.5),
            )
            bound_rect = (
                x - 8.5,
                y + (-2.0 if sy > 0 else -10.0),
                x + 8.5,
                y + (10.0 if sy > 0 else 2.0),
            )
        else:
            wire_rect = (x - 8.0, y - 8.0, x + 8.0, y + 8.0)
            bound_rect = (x - 10.0, y - 10.0, x + 10.0, y + 10.0)
        if not (self.region.x1 <= bound_rect[0] and bound_rect[2] <= self.region.x2 and
                self.region.y1 <= bound_rect[1] and bound_rect[3] <= self.region.y2):
            return False
        if not self._free_of_parts(bound_rect, ref):
            return False
        for _net, a, b in self.wires:
            if _seg_rect(a, b, wire_rect):
                return False
        flag_box = (x - 9.0, y - 9.0, x + 9.0, y + 9.0)
        for r in self.flag_rects:
            # 旗标之间不允许重叠；靠得近时由候选位置横向错开
            if min(flag_box[2], r[2]) - max(flag_box[0], r[0]) > 0 and \
               min(flag_box[3], r[3]) - max(flag_box[1], r[1]) > 0:
                return False
        return True

    def _place_flag_at(
        self,
        x: float,
        y: float,
        ref: str,
        net: str,
        dx: float,
        dy: float,
        *,
        skip_refs: set[str] | None = None,
    ) -> bool:
        """从指定坐标 ``(x, y)`` 外引并放置电源/接地旗标。

        电源（3V3/DVDD/+5V/…）与接地（GND/AGND/…）采用统一的顺线延伸策略：
        顺着走线趋势直线外推（0 折弯，上/下/左/右随引脚方向自然确定），
        仅尽量避免 180° 倒立（GND 朝上或电源朝下）；正前方被异网导线挡死时
        才启用短 L 型兜底，避免退化成贴脚旗标。
        """
        if net not in self.flag_templates:
            return False
        srefs = skip_refs if skip_refs is not None else ({ref} if ref else set())
        length = (dx * dx + dy * dy) ** 0.5 or 1.0
        ux, uy = dx / length, dy / length
        pref_y = -1.0 if is_gnd(net) else 1.0
        best = None

        def _try_candidate(pts: list[tuple[float, float]], fdx: float, fdy: float,
                           non_upright: int, off_axis: int) -> None:
            nonlocal best
            fx, fy = pts[-1]
            if not self._flag_space(fx, fy, ref, fdx, fdy):
                return
            if not self._clean(pts, net, srefs):
                return
            seg_len = sum(abs(a[0] - b[0]) + abs(a[1] - b[1])
                          for a, b in zip(pts, pts[1:]))
            ugly = self._ugliness([pts], net)
            cross_cnt = sum(
                1 for a, b in zip(pts, pts[1:])
                for wn, c, d in self.wires
                if wn != net and _crosses(a, b, c, d)
            )
            bend_cnt = max(0, len(pts) - 2)
            # 电源与接地统一顺着走线趋势延伸（0 折弯直出优先，仅避免 180° 倒立）
            inverted = 1 if non_upright >= 2 else 0
            rank = (cross_cnt, inverted, off_axis, bend_cnt, round(ugly, 2), round(seg_len, 2))
            if best is None or rank < best[0]:
                best = (rank, fx, fy, pts, fdx, fdy)

        # 1) 水平出线 L 型兜底候选：
        #    顺线直出（bend_cnt=0）优先胜出；仅在正前方被信号线挡死时兜底救场，避免贴脚旗标。
        if abs(ux) > 0.5:
            sx = 1.0 if ux > 0 else -1.0
            for h_dist in (10.0, 14.0, 18.0, 24.0):
                for v_dist in (10.0, 14.0, 18.0):
                    mx = x + sx * h_dist
                    fy = y + pref_y * v_dist
                    _try_candidate([(x, y), (mx, y), (mx, fy)], 0.0, pref_y, 0, 0)
        # 2) 竖直反向极性出线（如顶脚接 GND / 底脚接 VCC）：提供切向直出与短侧折，避免倒立
        elif abs(uy) > 0.5 and uy * pref_y < -0.5:
            for v_out in (8.0, 12.0, 18.0, 22.0):
                for h_side in (14.0, -14.0, 20.0, -20.0):
                    for v_turn in (10.0, 12.0, 16.0):
                        # 向侧边短拉后转向正立，若直接折回会撞本体则靠 _clean 筛掉
                        my = y + uy * v_out
                        mx = x + h_side
                        fy = my + pref_y * v_turn
                        _try_candidate([(x, y), (x, my), (mx, my), (mx, fy)],
                                       0.0, pref_y, 0, 1)

        # 3) 直线外推候选（沿法向或两个切向）
        dirs = [(ux, uy), (-uy, ux), (uy, -ux)]
        for ddx, ddy in dirs:
            rot = self._flag_rotation(net, ddx, ddy)
            non_upright = 0 if abs(rot) < 1e-6 else (1 if abs(rot - 180.0) > 1e-6 else 2)
            off_axis = 0 if (ddx, ddy) == (ux, uy) else 1
            for dist in (12.0, 14.0, 20.0, 26.0, 32.0, 38.0):
                fx, fy = x + ddx * dist, y + ddy * dist
                pts = [(x, y), (fx, y), (fx, fy)] if (fx != x and fy != y) else [(x, y), (fx, fy)]
                _try_candidate(pts, ddx, ddy, non_upright, off_axis)

        if best is None:
            return False
        _rank, fx, fy, pts, fdx, fdy = best
        if fx != x or fy != y:
            self._add(pts, net, snap=False)
        self.result.operations.append({
            "op": "add_flag", "template": net, "net": net,
            "x": fx, "y": fy,
            "rotation": self._flag_rotation(net, fdx, fdy),
        })
        self.flag_rects.append((fx - 12, fy - 12, fx + 12, fy + 12))
        self.result.wire_nets.add(net)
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
        return self._place_flag_at(x, y, key[0], net, dx, dy)

    def _bus_power_columns(self, net: str, keys: list[tuple[str, str]],
                           handled: set[tuple[str, str]]) -> None:
        """同网引脚在**同一竖列**且相邻紧靠时，汇成一条竖直总线 + 一个正立旗标。

        按相邻脚间距 ≤ 40 分簇，凡 ≥2 脚即合并（如 U1.32/U1.7 的 3V3、U1.33/U1.8
        的 GND、U2.5..8 的 3V3），并直接从总线末端外引挂旗标，绝不重画脚到总线的短线。
        """
        cols: dict[tuple[int, int], list[tuple[str, str]]] = {}
        for k in keys:
            if k in handled or k not in self.pin_xy:
                continue
            comp = self.components.get(k[0])
            if comp is None:
                continue
            dx, dy = _pin_dir(comp, k[1])
            sign = 0
            if abs(dx) >= 0.5 and abs(dy) <= 0.5:
                sign = 1 if dx > 0 else -1
            elif len(comp.part.pins) >= 6:
                # 多脚 IC 的四角引脚（如 SGM5100 U1.32 顶左角、U1.8 底左角）
                # 实际长在左/右竖边上，但 exit_dirs 因距上下边也为 0 会返回 (0, ±1)；
                # 按它所在 pin_boxes 的左/右边归入同侧竖列，即可与紧邻脚合并成总线。
                pbox = self.pin_boxes.get(k[0])
                px, _py = self.pin_xy[k]
                if pbox is not None and pbox[2] - pbox[0] >= 30.0:
                    if abs(px - pbox[0]) <= 0.5:
                        sign = -1
                    elif abs(px - pbox[2]) <= 0.5:
                        sign = 1
            if sign == 0:
                continue
            cols.setdefault((round(self.pin_xy[k][0]), sign), []).append(k)

        pref_y = -1.0 if is_gnd(net) else 1.0
        for (_xkey, sign), col in cols.items():
            if len(col) < 2:
                continue
            col.sort(key=lambda k: self.pin_xy[k][1])
            # 按相邻间距 <= 40 分簇，避免把芯片顶部和底部隔 150 单位的脚拉一条长线
            clusters: list[list[tuple[str, str]]] = []
            for k in col:
                if (not clusters
                        or self.pin_xy[k][1] - self.pin_xy[clusters[-1][-1]][1] > 40.0):
                    clusters.append([k])
                else:
                    clusters[-1].append(k)
            for cluster in clusters:
                if len(cluster) < 2:
                    continue
                ys = [self.pin_xy[k][1] for k in cluster]
                if ys[-1] - ys[0] > 220:
                    continue
                exact_x = self.pin_xy[cluster[0]][0]
                bus_x = exact_x + sign * 12.0
                skip_refs = {k[0] for k in cluster}
                # 先验证每根短线都不碰其它网，再真画；宁可退回逐脚放置也不造成短接
                if not all(self._clean([(self.pin_xy[k][0], self.pin_xy[k][1]),
                                        (bus_x, self.pin_xy[k][1])], net, {k[0]})
                           for k in cluster):
                    continue
                if not self._clean([(bus_x, ys[0]), (bus_x, ys[-1])], net, skip_refs):
                    continue
                for k in cluster:
                    px, py = self.pin_xy[k]
                    self._add([(px, py), (bus_x, py)], net, snap=False)
                self._add([(bus_x, ys[0]), (bus_x, ys[-1])], net, snap=False)
                handled.update(cluster)
                # 从总线末端直接外引挂 1 个正立旗标（GND 从底端朝下、电源从顶端朝上）；
                # 优先末端竖直外引，其次侧向外拉再折向正立，再试另一端，避免撞上邻脚旗标。
                end_y = ys[0] if pref_y < 0 else ys[-1]
                other_y = ys[-1] if pref_y < 0 else ys[0]
                end_ref = cluster[0][0] if pref_y < 0 else cluster[-1][0]
                placed = self._place_flag_at(
                    bus_x, end_y, end_ref, net, 0.0, pref_y, skip_refs=skip_refs,
                )
                if not placed:
                    placed = self._place_flag_at(
                        bus_x, end_y, end_ref, net, float(sign), 0.0, skip_refs=skip_refs,
                    )
                if not placed:
                    placed = self._place_flag_at(
                        bus_x, other_y, end_ref, net, float(sign), 0.0, skip_refs=skip_refs,
                    )
                if not placed:
                    # 极端情况：选不与已有旗标重叠的端点
                    fx, fy = bus_x, end_y
                    if not self._flag_space(fx, fy, end_ref) and self._flag_space(bus_x, other_y, end_ref):
                        fy = other_y
                    self.result.operations.append({
                        "op": "add_flag", "template": net, "net": net,
                        "x": fx, "y": fy,
                        "rotation": self._flag_rotation(net, 0.0, pref_y),
                    })
                    self.flag_rects.append((fx - 12, fy - 12, fx + 12, fy + 12))
                    self.result.wire_nets.add(net)

    def _route_power(self, power_nets: list[str]) -> None:
        """最后放电源：优先走模板给定的功率主干 wire_hints，再合并同高度相邻脚，其余就近放旗标。"""
        for net in power_nets:
            keys = [k for k in self._net_keys(net) if k not in self.skip_power_pins]
            handled: set[tuple[str, str]] = set()
            # 0. 若模板给出了功率主干 wire_hints（如 Buck 的 VIN 输入母线或 VOUT 输出母线），
            #    先整条走导线相连，并在主干外端（输入放左端、输出放右端）挂一枚电源旗标；
            #    未落在该主干上的远端辅助脚（如 EN 上拉电阻端）交由后续循环就近挂旗标。
            hint_paths = self.wire_hints.get(net) or []
            if hint_paths and keys and not is_gnd(net):
                norm_paths = [
                    self._orthogonal_path([(round(float(px), 4), round(float(py), 4)) for px, py in path])
                    for path in hint_paths if len(path) >= 2
                ]
                covered = [
                    k for k in keys
                    if (xy := self.pin_xy.get(k)) is not None
                    and any(self._pt_on_path(xy, path) for path in norm_paths)
                ]
                if len(covered) >= 2:
                    same_net_pins = set(covered)
                    all_clean = True
                    for path in norm_paths:
                        refs = {
                            k[0] for k in same_net_pins
                            if self._pt_on_path(self.pin_xy[k], path)
                        }
                        if not self._clean(path, net, refs, skip_pins=same_net_pins):
                            all_clean = False
                            break
                    if all_clean:
                        for path in norm_paths:
                            self._add(path, net, label=False, snap=False)
                        handled.update(covered)
                        # 判断主干朝左还是朝右延伸：若多脚 IC 在右端（如 VIN + Cin），旗标挂在最左端；
                        # 否则（如 L + FB + Cout 的 VOUT 母线）挂在最右端。
                        cov_by_x = sorted(covered, key=lambda k: (self.pin_xy[k][0], -self.pin_xy[k][1]))
                        ic_xs = [
                            self.pin_xy[k][0] for k in covered
                            if len(self.components[k[0]].part.pins) >= 4
                        ]
                        avg_all_x = sum(self.pin_xy[k][0] for k in covered) / len(covered)
                        is_left_bus = bool(ic_xs) and (sum(ic_xs) / len(ic_xs) > avg_all_x)
                        anchor = cov_by_x[0] if is_left_bus else cov_by_x[-1]
                        other_end = cov_by_x[-1] if is_left_bus else cov_by_x[0]
                        side_dx = -1.0 if is_left_bus else 1.0
                        placed = self._place_flag(anchor, net, 0.0, 1.0)
                        if not placed:
                            placed = self._place_flag(anchor, net, side_dx, 0.0)
                        if not placed:
                            placed = self._place_flag(other_end, net, 0.0, 1.0)
                        if not placed:
                            for k in cov_by_x:
                                if self._place_flag(k, net, *_pin_dir(self.components[k[0]], k[1])):
                                    placed = True
                                    break
                        if not placed:
                            fx, fy = self.pin_xy[anchor]
                            self.result.operations.append({
                                "op": "add_flag", "template": net, "net": net,
                                "x": fx, "y": fy,
                                "rotation": self._flag_rotation(net, 0.0, 1.0),
                            })
                            self.flag_rects.append((fx - 12, fy - 12, fx + 12, fy + 12))
                            self.result.warnings.append(f"电源脚 {anchor[0]}.{anchor[1]} 放不下旗标，已贴脚放置")
            # 同一水平高度、间距不大的电源脚合并成一条小总线：
            # 仅合并同精确 Y、不反向出线且不穿体/不碰异网的引脚（避免把芯片左右
            # 两侧同高电源脚如 U1.8/U1.20 或 U2.5/U2.12 用横线贯穿芯片本体焊在一起）。
            rows: dict[int, list[tuple[str, str]]] = {}
            for k in keys:
                if k in handled:
                    continue
                rows.setdefault(round(self.pin_xy[k][1] * 2), []).append(k)
            for _ykey, row in rows.items():
                if len(row) < 2:
                    continue
                row.sort(key=lambda k: self.pin_xy[k][0])
                # 按相邻水平间距 ≤ 95 分簇（支持电感 + 反馈 + 多颗并联输出电容形成完整水平母线）
                hclusters: list[list[tuple[str, str]]] = []
                for k in row:
                    if (not hclusters
                            or self.pin_xy[k][0] - self.pin_xy[hclusters[-1][-1]][0] > 95.0):
                        hclusters.append([k])
                    else:
                        hclusters[-1].append(k)
                for hrow in hclusters:
                    if len(hrow) < 2:
                        continue
                    xs = [self.pin_xy[k][0] for k in hrow]
                    ys_exact = [self.pin_xy[k][1] for k in hrow]
                    if max(xs) - min(xs) > 420.0 or max(ys_exact) - min(ys_exact) > 0.05:
                        continue
                    exact_y = ys_exact[0]
                    # 左端引脚朝左或右端引脚朝右时，水平横线会反向穿回器件本体
                    ldx, _ldy = _pin_dir(self.components[hrow[0][0]], hrow[0][1])
                    rdx, _rdy = _pin_dir(self.components[hrow[-1][0]], hrow[-1][1])
                    if ldx < -0.5 or rdx > 0.5:
                        continue
                    skip_refs = {k[0] for k in hrow}
                    if not all(
                        self._clean([(a, exact_y), (b, exact_y)], net, skip_refs)
                        for a, b in zip(xs, xs[1:])
                    ):
                        continue
                    for a, b in zip(xs, xs[1:]):
                        self._add([(a, exact_y), (b, exact_y)], net)
                    handled.update(hrow)
                    fdy = -1 if is_gnd(net) else 1
                    # 非 GND 功率母线（如 +5V 输出母线）优先在右端挂旗标，GND 优先在左端挂旗标
                    anchor = hrow[0] if is_gnd(net) else hrow[-1]
                    placed = self._place_flag(anchor, net, 0, fdy)
                    if not placed:
                        # 下方/上方被信号线挡住时，尝试从母线左端向左或右端向右平引挂旗标
                        side_cands = (
                            [(hrow[0], -1.0, 0.0), (hrow[-1], 1.0, 0.0)]
                            if is_gnd(net)
                            else [(hrow[-1], 1.0, 0.0), (hrow[0], -1.0, 0.0)]
                        )
                        for cand_k, sdx, sdy in side_cands:
                            if self._place_flag(cand_k, net, sdx, sdy):
                                placed = True
                                break
                    if not placed:
                        for k in hrow:
                            if self._place_flag(k, net, *_pin_dir(self.components[k[0]], k[1])):
                                placed = True
                                break
                    if not placed:
                        k = anchor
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

        # 相邻的组直接连：晶振紧贴芯片这种，导线比网名清楚；
        # 多级级联的级间网（direct_nets）强制按「相邻」处理，保证信号通路
        # 是一条实实在在的导线，而不是靠两个网名标签隔空相连。
        near = net in self.direct_nets or all(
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

    def _net_keys(self, net: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for p in self.nets.get(net, []):
            text = str(p)
            if "." in text:
                ref, num = text.split(".", 1)
            elif "-" in text:
                ref, num = text.rsplit("-", 1)
            else:
                continue
            if (ref, num) in self.pin_xy:
                out.append((ref, num))
        return out

    @staticmethod
    def _orthogonal_path(path: list[tuple[float, float]]) -> list[tuple[float, float]]:
        pts = [path[0]]
        for p in path[1:]:
            last = pts[-1]
            if p[0] != last[0] and p[1] != last[1]:
                corner = (p[0], last[1])
                if corner != last:
                    pts.append(corner)
            if p != pts[-1]:
                pts.append(p)
        return pts

    @staticmethod
    def _pt_on_path(xy: tuple[float, float],
                    path: list[tuple[float, float]], tol: float = 0.05) -> bool:
        x, y = xy
        for a, b in zip(path, path[1:]):
            if abs(a[0] - b[0]) <= 1e-6:
                if abs(x - a[0]) <= tol and min(a[1], b[1]) - tol <= y <= max(a[1], b[1]) + tol:
                    return True
            elif abs(a[1] - b[1]) <= 1e-6:
                if abs(y - a[1]) <= tol and min(a[0], b[0]) - tol <= x <= max(a[0], b[0]) + tol:
                    return True
        return False

    def _route_hinted_net(self, net: str, keys: list[tuple[str, str]]) -> bool:
        """按模板给定的折线路径布线（如 SK 跟随器、Buck 电源主干）。

        若折线覆盖该网全部引脚，直接全部走导线；若折线覆盖 ≥2 个主干引脚（如 Buck 的
        VIN/VREG5 局部主干）且存在少量远端辅助引脚（如 EN 上拉 / PGOOD 上拉），则主干
        标注网名、远端脚补短网名标签，避免长线横穿芯片或功率主干。任一段碰撞返回 False。
        """
        paths = self.wire_hints.get(net) or []
        if not paths or not keys:
            return False
        paths = [self._orthogonal_path([(round(float(px), 4), round(float(py), 4))
                                        for px, py in path])
                 for path in paths if len(path) >= 2]
        if not paths:
            return False
        covered: list[tuple[str, str]] = []
        uncovered: list[tuple[str, str]] = []
        for key in keys:
            xy = self.pin_xy.get(key)
            if xy is not None and any(self._pt_on_path(xy, path) for path in paths):
                covered.append(key)
            else:
                uncovered.append(key)
        if len(covered) < min(2, len(keys)):
            return False
        # 碰撞检查（先全部验证，再写入，避免半截状态）：
        # 同网所有落在路径上的引脚（含中间并联过脚）均允许穿过，异网引脚/本体严格拦截。
        same_net_pins = set(covered)
        for path in paths:
            refs = {
                key[0] for key in same_net_pins
                if self._pt_on_path(self.pin_xy[key], path)
            }
            if not self._clean(path, net, refs, skip_pins=same_net_pins):
                return False
        need_label = bool(uncovered)
        for idx_p, path in enumerate(paths):
            self._add(path, net, label=(need_label and idx_p == 0), snap=False)
        for key in uncovered:
            self._label_pin(key, net, flag=False)
        return True

    def run(self) -> RouteResult:
        # 旗标连接全局网络，即使当前分区只有一个脚也必须放置。
        # 无对应符号的网（如 VREF）仍走信号路径，单脚端口由调用方处理。
        power_nets: list[str] = []
        signal_nets: list[str] = []
        for net in self.nets:
            if self._can_flag(net):
                power_nets.append(net)
            else:
                signal_nets.append(net)

        # 带模板固定走线的信号网先布：它们占的通道后布的其他网会避让。
        for net in [n for n in signal_nets if n in self.wire_hints]:
            keys = self._net_keys(net)
            if not self._route_hinted_net(net, keys):
                self._route_signal_net(net, keys)
        # 先布信号，最后放电源；避免电源轨/旗标挡住信号线。
        # 剩余信号网按 (有效引脚数, 曼哈顿包围盒跨度, 网名) 排序：
        # 短小本地连接先占干净通道，长多脚网后布，避免它先挡住直连路径；
        # 末位用网名兜底，保证结果完全确定、可复现。
        def _net_order_key(net: str):
            keys = self._net_keys(net)
            pts = [self.pin_xy[k] for k in keys if k in self.pin_xy]
            if len(pts) < 2:
                span = 0.0
            else:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                span = (max(xs) - min(xs)) + (max(ys) - min(ys))
            return (len(keys), span, net)

        for net in sorted((n for n in signal_nets if n not in self.wire_hints),
                          key=_net_order_key):
            keys = self._net_keys(net)
            self._route_signal_net(net, keys)
        self._route_power(power_nets)
        self._dedupe_same_net_wires()
        self._split_same_net_junctions()
        self._stamp_missing_net_names()
        return self.result

    def _dedupe_same_net_wires(self) -> None:
        """合并同一网络内共线重叠的重复线段，避免同一条路被重复画两遍。

        只对确实存在共线重叠的网络重建精简线段，并在重建段中保留本网引脚
        作为顶点；随后的 `_split_same_net_junctions` 会再补齐全部 T 接交点。
        """
        by_net: dict[str, list[int]] = {}
        for idx, op in enumerate(self.result.operations):
            if op.get("op") != "add_wire" or op.get("stub"):
                continue
            net = self.result.wire_net_by_op.get(idx) or str(op.get("net") or "")
            if net and len(op.get("points") or []) >= 2:
                by_net.setdefault(net, []).append(idx)

        def _has_collinear_overlap(
            h_segs: list[tuple[float, float, float]],
            v_segs: list[tuple[float, float, float]],
        ) -> bool:
            for i, (y1, a1, b1) in enumerate(h_segs):
                for y2, a2, b2 in h_segs[i + 1:]:
                    if abs(y1 - y2) <= 0.05 and min(b1, b2) - max(a1, a2) > 0.05:
                        return True
            for i, (x1, a1, b1) in enumerate(v_segs):
                for x2, a2, b2 in v_segs[i + 1:]:
                    if abs(x1 - x2) <= 0.05 and min(b1, b2) - max(a1, a2) > 0.05:
                        return True
            return False

        def _merge_intervals(items: list[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
            buckets: dict[int, list[tuple[float, float, float]]] = {}
            for coord, lo, hi in items:
                buckets.setdefault(round(coord * 20), []).append((coord, lo, hi))
            merged: list[tuple[float, float, float]] = []
            for grp in buckets.values():
                grp.sort(key=lambda t: (t[1], t[2]))
                c0, cur_lo, cur_hi = grp[0]
                for _c, lo, hi in grp[1:]:
                    if lo <= cur_hi + 0.05:
                        cur_hi = max(cur_hi, hi)
                    else:
                        merged.append((c0, cur_lo, cur_hi))
                        cur_lo, cur_hi = lo, hi
                merged.append((c0, cur_lo, cur_hi))
            return merged

        replace_ops: dict[int, list[dict[str, Any]]] = {}
        drop_indices: set[int] = set()
        for net, idxs in by_net.items():
            h_segs: list[tuple[float, float, float]] = []
            v_segs: list[tuple[float, float, float]] = []
            other_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
            labeled_net = ""
            for idx in idxs:
                op = self.result.operations[idx]
                if op.get("net") and not labeled_net:
                    labeled_net = str(op["net"])
                pts = [tuple(map(float, p)) for p in op["points"]]
                for a, b in zip(pts, pts[1:]):
                    if abs(a[1] - b[1]) <= 1e-6 and abs(a[0] - b[0]) > 1e-6:
                        h_segs.append((a[1], min(a[0], b[0]), max(a[0], b[0])))
                    elif abs(a[0] - b[0]) <= 1e-6 and abs(a[1] - b[1]) > 1e-6:
                        v_segs.append((a[0], min(a[1], b[1]), max(a[1], b[1])))
                    elif a != b:
                        other_segs.append((a, b))
            if not _has_collinear_overlap(h_segs, v_segs):
                continue
            own_pins = [self.all_pins[k] for k in self._net_pins(net) if k in self.all_pins]
            new_ops: list[dict[str, Any]] = []
            for y, x0, x1 in _merge_intervals(h_segs):
                mids = sorted({
                    px for px, py in own_pins
                    if abs(py - y) <= 0.6 and x0 + 0.6 < px < x1 - 0.6
                })
                pts_out = [[x0, y]] + [[mx, y] for mx in mids] + [[x1, y]]
                new_ops.append({"op": "add_wire", "points": pts_out, "net": ""})
            for x, y0, y1 in _merge_intervals(v_segs):
                mids = sorted({
                    py for px, py in own_pins
                    if abs(px - x) <= 0.6 and y0 + 0.6 < py < y1 - 0.6
                })
                pts_out = [[x, y0]] + [[x, my] for my in mids] + [[x, y1]]
                new_ops.append({"op": "add_wire", "points": pts_out, "net": ""})
            for a, b in other_segs:
                new_ops.append({"op": "add_wire", "points": [list(a), list(b)], "net": ""})
            if new_ops and labeled_net:
                new_ops[0]["net"] = labeled_net
            replace_ops[idxs[0]] = new_ops
            drop_indices.update(idxs)

        if not drop_indices:
            return

        old_ops = self.result.operations
        old_wmap = self.result.wire_net_by_op
        new_ops_list: list[dict[str, Any]] = []
        new_wmap: dict[int, str] = {}
        new_first: dict[str, int] = {}
        for idx, op in enumerate(old_ops):
            if idx in replace_ops:
                net = old_wmap.get(idx) or str(op.get("net") or "")
                for nop in replace_ops[idx]:
                    nidx = len(new_ops_list)
                    new_ops_list.append(nop)
                    if net:
                        new_wmap[nidx] = net
                        new_first.setdefault(net, nidx)
            elif idx in drop_indices:
                continue
            else:
                nidx = len(new_ops_list)
                new_ops_list.append(op)
                if idx in old_wmap:
                    net = old_wmap[idx]
                    new_wmap[nidx] = net
                    new_first.setdefault(net, nidx)
        self.result.operations = new_ops_list
        self.result.wire_net_by_op = new_wmap
        self.result.first_wire_of = new_first

    def _split_same_net_junctions(self) -> None:
        """同网导线的 T 接/交点必须成为**已有导线**的顶点。

        `conn.solve` 只按顶点坐标并网：后画的支线把自己的端点插成顶点，
        但先画的那根横线仍只有两端顶点，于是支线「看着接上了」、求解器却判断开
        （P5 的 C706.1→LP1、R715 反馈就是这种情形，写后网表复验直接回滚）。
        收尾时统一把同网其它导线的顶点插进已有导线的线段里，重复到不再变化。
        """
        wires: list[tuple[int, str]] = []
        for idx, op in enumerate(self.result.operations):
            if op.get("op") != "add_wire":
                continue
            net = self.result.wire_net_by_op.get(idx) or op.get("net") or ""
            if net and len(op.get("points") or []) >= 2:
                wires.append((idx, net))
        changed = True
        while changed:
            changed = False
            for idx, net in wires:
                op = self.result.operations[idx]
                pts = [tuple(map(float, p)) for p in (op.get("points") or [])]
                if len(pts) < 2:
                    continue
                # 每条线段上需要插入的点
                mids: dict[int, set[tuple[float, float]]] = {}
                for jdx, jnet in wires:
                    if jnet != net or jdx == idx:
                        continue
                    jpts = [tuple(map(float, p)) for p in (self.result.operations[jdx].get("points") or []) if len(p) == 2]
                    # 1) T 接：另一条同网导线的顶点落在本段内部
                    for px, py in jpts:
                        for i, (a, b) in enumerate(zip(pts, pts[1:])):
                            if (px, py) == a or (px, py) == b:
                                continue
                            if abs(a[0] - b[0]) <= 1e-6:      # 竖直段
                                if (abs(px - a[0]) <= 0.6
                                        and min(a[1], b[1]) + 0.6 < py < max(a[1], b[1]) - 0.6):
                                    mids.setdefault(i, set()).add((a[0], py))
                            elif abs(a[1] - b[1]) <= 1e-6:    # 水平段
                                if (abs(py - a[1]) <= 0.6
                                        and min(a[0], b[0]) + 0.6 < px < max(a[0], b[0]) - 0.6):
                                    mids.setdefault(i, set()).add((px, a[1]))
                    # 2) 十字交点：另一条同网导线的垂直线段与本段正交相交
                    for ja, jb in zip(jpts, jpts[1:]):
                        j_vert = abs(ja[0] - jb[0]) <= 1e-6
                        j_horz = abs(ja[1] - jb[1]) <= 1e-6
                        if not (j_vert or j_horz):
                            continue
                        for i, (a, b) in enumerate(zip(pts, pts[1:])):
                            if j_vert and abs(a[1] - b[1]) <= 1e-6:
                                ix, iy = ja[0], a[1]
                                if (min(a[0], b[0]) + 0.6 < ix < max(a[0], b[0]) - 0.6
                                        and min(ja[1], jb[1]) - 0.6 <= iy <= max(ja[1], jb[1]) + 0.6):
                                    mids.setdefault(i, set()).add((ix, iy))
                            elif j_horz and abs(a[0] - b[0]) <= 1e-6:
                                ix, iy = a[0], ja[1]
                                if (min(a[1], b[1]) + 0.6 < iy < max(a[1], b[1]) - 0.6
                                        and min(ja[0], jb[0]) - 0.6 <= ix <= max(ja[0], jb[0]) + 0.6):
                                    mids.setdefault(i, set()).add((ix, iy))
                if not mids:
                    continue
                new_pts = [pts[0]]
                for i, (a, b) in enumerate(zip(pts, pts[1:])):
                    # 距起点 a 的曼哈顿距离天然单调递增（4 个方向一致）
                    extra = sorted(mids.get(i) or (),
                                   key=lambda p: abs(p[0] - a[0]) + abs(p[1] - a[1]))
                    for p in extra:
                        if p != new_pts[-1] and p != b:
                            new_pts.append(p)
                    new_pts.append(b)
                if new_pts != pts:
                    op["points"] = [list(p) for p in new_pts]
                    changed = True

    @staticmethod
    def _is_local_passive_comp(comp: DesignComponent) -> bool:
        """判断器件是否为局部无源/分立件（2 脚 R/C/L/D/F/Z/TVS/ESD/FB 或 3 脚电位器/双二极管）。"""
        n_pins = len(comp.part.pins)
        if n_pins < 2 or n_pins > 3:
            return False
        r_up = comp.ref.upper()
        if r_up.startswith(("RF", "RN")):
            return False
        if n_pins == 2:
            return r_up.startswith(("R", "C", "L", "D", "F", "Z", "TVS", "ESD"))
        # 3 脚仅允许电位器/可调电阻或双二极管等无源分立件
        return r_up.startswith(("RV", "VR", "POT", "D", "LED", "TVS", "ESD"))

    @staticmethod
    def _is_local_passive_ic_pin(pin_name: str) -> bool:
        """判断单芯片引脚是否属于局部无源网络脚（自举/开关/反馈/软启/模式/补偿/本地使能分压等）。

        注意：
        - 显式排除 ``PGOOD``/``PG``/``FAULT`` 等对外状态输出脚，以及 MCU ``BOOT0``/``BOOT1``
          （不剥离 ``BOOT`` 后的数字，避免误伤 ``BOOT0``）；
        - 纯数字引脚名（如 ``"1"``/``"2"``）一律返回 False，保守保留网名。
        """
        raw = str(pin_name or "").strip().upper()
        if not raw or raw.isdigit():
            return False
        exact_tokens = {
            # SMPS 自举/开关/反馈/软启/模式/补偿/限流/本地分压使能
            "BST", "BOOT", "BS", "CBST", "VBST", "BOOTSTRAP",
            "SW", "PH", "LX", "PHASE", "VSW", "SWC", "SWE", "OUTPUT", "L1", "L2",
            "FB", "FEEDBACK", "VFB", "VSENSE", "VOS", "SENSE", "ADJ",
            "SS", "TRK", "TRACK", "SOFT", "CSS",
            "MODE", "FREQ", "FSW", "RT", "CT", "AAM", "FSEL", "PS", "SYNC", "PFM", "PWM",
            "COMP", "ITH", "ILIM", "OCSET", "CS", "ISEN",
            "EN", "ENA", "RUN", "CE", "SHDN", "ONOFF", "UVLO",
            # LDO / 电荷泵 / 内部 LDO 局部旁路脚（若被拆分多处供电则已写网名，不会进本函数）
            "BYP", "NR", "CBYP", "CN", "SET", "SNS", "C+", "C-", "CAP+", "CAP-", "FLY+", "FLY-",
            "VREG", "VREG5", "INTVCC", "DRVCC", "VCC", "BIAS", "BP",
        }
        digit_strip_bases = {
            "BST", "SW", "PH", "LX", "VSW", "FB", "VFB", "VSENSE",
            "SS", "MODE", "FREQ", "FSW", "COMP", "ILIM", "ISEN", "CS", "EN",
        }
        norm = raw.replace("#", "").replace("ON/OFF", "ONOFF").replace("N/C", "NC")
        tokens = [t for t in re.split(r"[\s/_-]+", norm) if t]
        if not tokens:
            return False
        # 若含输出/状态/总线语义词，绝不省略（如 EN/PGOOD 或 FAULT）
        keep_tokens = {"PGOOD", "PG", "POK", "PWRGD", "FAULT", "STAT", "FLG", "NPG", "BOOT0", "BOOT1"}
        if any(t in keep_tokens for t in tokens):
            return False
        for tok in tokens:
            if tok in exact_tokens:
                return True
            stripped = tok.rstrip("0123456789")
            if stripped != tok and stripped in digit_strip_bases:
                return True
        return False

    def _is_redundant_local_net(self, net: str) -> bool:
        """判断是否属于“无需在直连导线上印出网名”的纯局部内部节点。

        满足以下全部前提时省略标注（注：本函数仅在整网已靠物理导线 100% 直连、
        无需网名拼接且无电源旗标时由 `_stamp_missing_net_names` 调用）：
        1. 非跨区/跨页网络（``net not in self.external_nets``）；
        2. 属于自动生成匿名网；或网名非电源轨/参考电压/测点（``is_power`` /
           ``VREF/VBIAS/VCM/VMID/VOUT/VIN/TP/TEST``）且满足以下之一：
           a. 纯无源/分立件之间的局部连线（如 ``NLED_PWR``、``Rbst-Cbst``、电阻-电位器）；
           b. 仅连 1 颗芯片 + 局部无源件，且该芯片在本网上的全部引脚均为局部无源功能脚
              （如 Buck/Boost/LDO 的 ``BST/SW/FB/EN/SS/MODE/COMP/RT/ILIM``）。
              对外状态输出（``PGOOD``）、MCU 启动脚（``BOOT0``）及跨芯片/跨连接器信号一律保留。
        """
        if net in self.external_nets:
            return False
        up = str(net or "").strip().upper()
        if not up:
            return True
        if up.startswith(("__ANON_", "AUTO_N", "N$", "NET_", "$")):
            return True
        if is_power(net) or any(w in up for w in ("VREF", "VBIAS", "VCM", "VMID", "VOUT", "VIN", "TEST", "TP")):
            return False
        pins = self.nets.get(net, [])
        if len(pins) < 2:
            return False

        passive_refs: set[str] = set()
        active_pins: dict[str, list[str]] = {}
        for item in pins:
            if "." in item:
                ref, pnum = item.split(".", 1)
            elif "-" in item:
                ref, pnum = item.rsplit("-", 1)
            else:
                return False
            comp = self.components.get(ref)
            if comp is None:
                return False
            if self._is_local_passive_comp(comp):
                passive_refs.add(ref)
            else:
                active_pins.setdefault(ref, []).append(pnum)

        # (a) 纯局部无源/分立件互连（如 R-LED、R-C、R-RV）
        if not active_pins:
            return len(passive_refs) >= 2

        # (b) 单颗 IC + 局部无源件，且芯片端全部引脚均为局部无源功能脚
        if len(active_pins) == 1 and passive_refs:
            ic_ref, ic_pnums = next(iter(active_pins.items()))
            ic_comp = self.components[ic_ref]
            pin_names = {str(p.number): str(getattr(p, "name", "") or "") for p in ic_comp.part.pins}
            return bool(ic_pnums) and all(
                self._is_local_passive_ic_pin(pin_names.get(pn, ""))
                for pn in ic_pnums
            )
        return False

    def _stamp_missing_net_names(self) -> None:
        """给"全靠直连、没写网名"的网补上网名。

        为什么要补：原图里 `D4-` 这类信号网名是挂在**导线自己**的 `net` 属性上的。
        `existing` 模式会先删掉旧导线，再重新布；新布出来的直连线如果没写网名，
        那个名字就随着旧线一起消失了——网表从 23 个有名网变 21 个，
        D4-/D3-/D2-/D1- 全成了 `<unnamed>`。电气上还通，但设计语义丢了。

        补在**第一根导线**上而不是加标签：不改几何、不加视觉噪点，
        与原图"导线自带网名"的写法一致。能放旗标的电源网已有名字，不重复补；
        纯无源/分立件之间的 2 脚局部内部串联节点（如 `NLED_PWR`）无跨区需求，
        也不必在图上印出多余网名；没有旗标符号的 VREF/VBIAS 及连芯片的信号网仍保留。
        """
        for net, idx in self.result.first_wire_of.items():
            if net in self.result.wire_nets or net in self.result.label_nets:
                continue
            if self._can_flag(net):
                continue
            if self._is_redundant_local_net(net):
                continue
            op = self.result.operations[idx]
            if op.get("op") != "add_wire" or op.get("net"):
                continue
            op["net"] = net
            self.result.wire_nets.add(net)


def route_aesthetics(
    result: RouteResult,
    components: list[DesignComponent] | dict[str, DesignComponent] | None = None,
    nets: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """统计一次布线结果的美观指标（前四项与 `score_route` 口径一致）。

    `near_parallel` 只统计异网平行且投影重叠、间距落在 (0, WIRE_GAP) 的线段对；
    `short_jogs` 统计路径内部短于 `MIN_JOG` 的段数；
    `wrong_exits` 仅在传入 components 与 nets 时计算，否则为 None。
    """
    wires = [o for o in result.operations if o.get("op") == "add_wire"]
    labels = sum(1 for o in wires if o.get("net"))
    segs: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    bends = 0
    length = 0.0
    short_jogs = 0
    for op_idx, o in enumerate(result.operations):
        if o.get("op") != "add_wire":
            continue
        pts = [tuple(p) for p in o["points"]]
        net = result.wire_net_by_op.get(op_idx) or str(o.get("net") or "") or f"__op_{op_idx}"
        bends += max(0, len(pts) - 2)
        seg_count = max(0, len(pts) - 1)
        for i, (a, b) in enumerate(zip(pts, pts[1:])):
            segs.append((net, a, b))
            length += abs(a[0] - b[0]) + abs(a[1] - b[1])
            if 1 <= i <= seg_count - 2:
                if abs(a[0] - b[0]) + abs(a[1] - b[1]) < MIN_JOG:
                    short_jogs += 1
    cross = sum(1 for i, (_n1, a1, b1) in enumerate(segs)
                for _n2, a2, b2 in segs[i + 1:]
                if _crosses(a1, b1, a2, b2))
    near_parallel = sum(
        1 for i, (n1, a1, b1) in enumerate(segs)
        for n2, a2, b2 in segs[i + 1:]
        if n1 != n2 and _parallel_near(a1, b1, a2, b2)
    )

    wrong_exits: int | None = None
    reversed_exits: int | None = None
    if components is not None and nets is not None:
        wrong_exits = 0
        reversed_exits = 0
        comp_map = components if isinstance(components, dict) else \
            {c.ref: c for c in components}
        pin_xy: dict[tuple[str, str], tuple[float, float]] = {}
        pin_net: dict[tuple[str, str], str] = {}
        for net, items in nets.items():
            for item in items:
                text = str(item)
                if "." in text:
                    ref, num = text.split(".", 1)
                elif "-" in text:
                    ref, num = text.rsplit("-", 1)
                else:
                    continue
                comp = comp_map.get(ref)
                if comp is None:
                    continue
                try:
                    pin_xy[(ref, num)] = _pin_abs(comp, num)
                except ValueError:
                    continue
                pin_net[(ref, num)] = str(net)
        for op_idx, o in enumerate(result.operations):
            if o.get("op") != "add_wire":
                continue
            pts = [tuple(p) for p in o["points"]]
            if len(pts) < 2:
                continue
            op_net = result.wire_net_by_op.get(op_idx) or str(o.get("net") or "")
            for endpoint, neighbor in ((pts[0], pts[1]), (pts[-1], pts[-2])):
                matched = None
                for key, xy in pin_xy.items():
                    if abs(xy[0] - endpoint[0]) <= 1e-6 and \
                            abs(xy[1] - endpoint[1]) <= 1e-6:
                        if op_net and pin_net.get(key) != op_net:
                            continue
                        matched = key
                        break
                if matched is None:
                    continue
                comp = comp_map.get(matched[0])
                if comp is None:
                    continue
                dot = _seg_exit_dot(endpoint, neighbor, comp, matched[1])
                if dot is None:
                    continue
                if dot < -0.5:
                    reversed_exits += 1
                    wrong_exits += 1
                elif abs(dot) < 0.5:
                    wrong_exits += 1

    return {
        "labels": labels,
        "cross": cross,
        "bends": bends,
        "length": round(length, 1),
        "near_parallel": near_parallel,
        "short_jogs": short_jogs,
        "wrong_exits": wrong_exits,
        "reversed_exits": reversed_exits,
    }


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
    direct_nets: set[str] | None = None,
    wire_hints: dict[str, list[list[tuple[float, float]]]] | None = None,
    external_nets: set[str] | None = None,
) -> RouteResult:
    return Router(components, nets, region, flag_templates,
                  skip_power_pins, extra_rects, groups, flag_slots,
                  direct_nets, wire_hints, external_nets).run()
