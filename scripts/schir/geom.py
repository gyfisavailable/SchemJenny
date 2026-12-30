"""符号几何工具：引脚局部偏移、旋转后偏移、包围盒、引脚出线方向。

`design.py` / `grouplayout.py` / `router.py` 共用，避免各处重复实现导致漂移。

约定（与 `ir.transform_point` 一致）：先逆时针旋转，再按 mirror 镜像 x，最后平移。
"""

from __future__ import annotations

import math
from typing import Iterable

from .ir import Part, transform_point

#: 引脚包围盒外扩量；布局时用它做器件占位，避免器件贴太近。
PAD = 10.0
#: 两脚共线无源件（电阻/电容/电感/二极管）的各向异性外扩量：
#: 引脚端头本身已在本体外 8~10 单位处，沿引脚轴向只需留 4 单位（避免 60×20
#: 过大占位挤压布局），垂直本体方向留 7 单位（总厚 14，完整包住 8~10 本体）。
PAD_2PIN_ALONG = 4.0
PAD_2PIN_ACROSS = 7.0
#: 器件本体相对引脚包围盒向内收缩量；导线不允许穿过收缩后的矩形。
BODY_INSET = 8.0
#: 本体最小厚度。两脚件的引脚共线，垂直方向原始厚度为 0，
#: 零厚度会让「端点落在本体上」永远成立（见 body_bbox 的说明）。
BODY_MIN_THICKNESS = 12.0


def local_pin_offsets(part: Part) -> list[tuple[str, float, float]]:
    """把引脚换回符号局部坐标（未旋转、未镜像）。

    **优先用符号定义里的原始局部坐标**（`Pin.local_x/local_y`）。
    从页面绝对坐标反推会带上 ``_round`` 的 0.5 网格归格误差（实测 0.3），
    这个误差会让「求解器算的引脚」和「布线器吸附的导线端点」差半个网格，
    引脚于是落在导线段中段，触发 `L0.PIN_ON_SEGMENT` 把整页回滚。

    老工程 / 手工构造的 Part 可能没有 `local_*`，此时退回反推，行为与以前一致。
    """
    out: list[tuple[str, float, float]] = []
    rad = math.radians(-(part.rotation or 0))
    cos_r, sin_r = math.cos(rad), math.sin(rad)
    for pin in part.pins:
        # getattr 兜底：测试里的假 Pin 可能没这两个字段
        if getattr(pin, "local_x", None) is not None and getattr(pin, "local_y", None) is not None:
            out.append((pin.number, pin.local_x, pin.local_y))
            continue
        dx, dy = pin.x - part.x, pin.y - part.y
        if part.mirror:
            dx = -dx
        lx = dx * cos_r - dy * sin_r
        ly = dx * sin_r + dy * cos_r
        out.append((pin.number, lx, ly))
    return out


def rotated_offsets(part: Part, rotation: float, mirror: bool) -> dict[str, tuple[float, float]]:
    """给定朝向时，每个引脚相对器件锚点的偏移。"""
    return {
        num: transform_point(lx, ly, 0.0, 0.0, rotation, mirror)
        for num, lx, ly in local_pin_offsets(part)
    }


def pin_bbox(part: Part, rotation: float, mirror: bool,
             pad: float = PAD) -> tuple[float, float, float, float]:
    """引脚包围盒（相对锚点），外扩 ``pad``。

    对两脚共线器件（电阻/电容等），默认采用更贴合真实符号轮廓的紧凑外扩
    （沿引脚轴向 ``PAD_2PIN_ALONG=4``、垂直方向 ``PAD_2PIN_ACROSS=7``），
    避免把 40 单位长的阻容撑成 60×20 导致紧邻元件互相挤压。
    """
    offs = rotated_offsets(part, rotation, mirror)
    if not offs:
        return (-pad, -pad, pad, pad)
    xs = [o[0] for o in offs.values()]
    ys = [o[1] for o in offs.values()]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    # 单排排针/连接器：所有引脚共线且偏离符号锚点（如 1x20 排针引脚在 x=-20、本体在 x=-10..+10）。
    # 把符号锚点 0.0 也纳入外包盒，避免本体背侧被截掉导致相邻排针重叠或通道过窄。
    if len(offs) >= 2:
        if abs(x1 - x0) <= 1e-6 and abs(x0) > 1e-6:
            return (min(x0, 0.0) - pad, y0 - pad, max(x1, 0.0) + pad, y1 + pad)
        if abs(y1 - y0) <= 1e-6 and abs(y0) > 1e-6:
            return (x0 - pad, min(y0, 0.0) - pad, x1 + pad, max(y1, 0.0) + pad)
    if len(offs) == 2 and abs(pad - PAD) < 1e-9:
        if abs(y1 - y0) <= 1e-6 and x1 - x0 >= 10.0:
            return (x0 - PAD_2PIN_ALONG, y0 - PAD_2PIN_ACROSS,
                    x1 + PAD_2PIN_ALONG, y1 + PAD_2PIN_ACROSS)
        if abs(x1 - x0) <= 1e-6 and y1 - y0 >= 10.0:
            return (x0 - PAD_2PIN_ACROSS, y0 - PAD_2PIN_ALONG,
                    x1 + PAD_2PIN_ACROSS, y1 + PAD_2PIN_ALONG)
    return (x0 - pad, y0 - pad, x1 + pad, y1 + pad)


def body_bbox(part: Part, rotation: float, mirror: bool,
              inset: float = BODY_INSET,
              min_thickness: float = BODY_MIN_THICKNESS) -> tuple[float, float, float, float] | None:
    """器件本体矩形（相对锚点）；导线不得穿过。单脚器件返回 None。

    ⚠️ **两个方向必须独立处理**。电阻/电容这类两脚件的引脚共线，
    引脚包围盒在垂直方向厚度为 0；早先的实现「任一方向太薄就整块退回引脚包围盒」，
    结果两脚件的本体是**零厚度矩形**。而 `_seg_rect` 把"端点落在矩形内"判成相交，
    于是导线只要接到引脚上就算"压到本体"，三脚网的主干被迫向外绕 20 单位——
    桥式电桥的两个中点上一度因此绕成了方框。

    现在按方向分别内缩，太薄的维度按 `min_thickness` 居中撑开，
    本体就是一条有厚度的"棍"，接在引脚上的线不再算穿体。
    """
    offs = rotated_offsets(part, rotation, mirror)
    if len(offs) < 2:
        return None
    xs = [o[0] for o in offs.values()]
    ys = [o[1] for o in offs.values()]
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    # 单排排针/连接器：引脚全在一条边（如 x=-20），本体在引脚到符号原点（及背侧）之间。
    # 若按引脚包围盒居中内缩，本体会错误地盖在引脚线上，而真正本体区域 (-10..+10) 反而空着，
    # 导致导线/stub 往反方向直接穿过排针本体。
    if abs(x1 - x0) <= 1e-6 and abs(x0) > 1e-6:
        d = 1.0 if x0 > 0 else -1.0
        near = x0 - d * inset
        far = (-d * max(10.0, min_thickness / 2.0)
               if abs(x0) > inset else near - d * min_thickness)
        return (min(near, far), y0 - 4.0, max(near, far), y1 + 4.0)
    if abs(y1 - y0) <= 1e-6 and abs(y0) > 1e-6:
        d = 1.0 if y0 > 0 else -1.0
        near = y0 - d * inset
        far = (-d * max(10.0, min_thickness / 2.0)
               if abs(y0) > inset else near - d * min_thickness)
        return (x0 - 4.0, min(near, far), x1 + 4.0, max(near, far))
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    hw = max((x1 - x0) / 2.0 - inset, min_thickness / 2.0)
    hh = max((y1 - y0) / 2.0 - inset, min_thickness / 2.0)

    # 3 脚运放/比较器子单元（无电源脚，如 LM324.2）的两只输入脚在一条竖边、
    # 输出脚在对面竖边，引脚包围盒在 y 方向只有 ±10。按 BODY_INSET=8 内缩后
    # hh 会变成 6，而该子单元实际画出的三角形顶点在 ±20.5；于是 y=±10 的
    # 输入脚高度完全没有本体保护，水平导线会直接横穿三角形。这类符号的
    # 上/下边没有引脚，y 方向不需要留出线余量，恢复到至少覆盖三角形半高。
    if (len(offs) == 3 and x1 - x0 >= 40.0 and y1 - y0 <= 30.0
            and all(abs(px - x0) <= 1e-6 or abs(px - x1) <= 1e-6
                    for px, _py in offs.values())):
        hh = max((y1 - y0) / 2.0 + 10.5, 20.5)
    # 90°/270° 旋转后几何转置：两只引脚在一条横边、另一只在对面横边，
    # 同样按上述理由恢复 x 方向的本体半宽。
    elif (len(offs) == 3 and y1 - y0 >= 40.0 and x1 - x0 <= 30.0
            and all(abs(py - y0) <= 1e-6 or abs(py - y1) <= 1e-6
                    for _px, py in offs.values())):
        hw = max((x1 - x0) / 2.0 + 10.5, 20.5)
    return (cx - hw, cy - hh, cx + hw, cy + hh)


def exit_dirs(part: Part, rotation: float, mirror: bool) -> dict[str, tuple[float, float]]:
    """每个引脚的出线方向（单位轴向量）。

    判据是「引脚贴着引脚包围盒的哪条边」：距离哪条边最近就朝哪边出。
    四角引脚距离相等时优先水平出线，与 `design._pin_dir` 的多脚芯片约定一致。

    **两脚件必须单独处理**：把电阻/电容竖起来之后，引脚距离左右边和上下边一样近，
    按「最近边」判定会一律返回水平，于是「电源脚朝上、GND 脚朝下」这类模板意图
    整排失效（同一排电容朝向随机）。两脚件的物理事实是引脚沿本体轴线伸出，
    所以直接用「另一脚指向本脚」的方向。
    """
    offs = rotated_offsets(part, rotation, mirror)
    if not offs:
        return {}
    xs = [o[0] for o in offs.values()]
    ys = [o[1] for o in offs.values()]
    span_x, span_y = max(xs) - min(xs), max(ys) - min(ys)

    # 引脚**排成一条线**的器件（排针、连接器）：出线方向垂直于那一排。
    #
    # 不能走下面的"最近边"判据：那一排上的引脚到左右（或上下）两条边的距离
    # 全是 0，平局时一律返回 -x，于是排针无论怎么转都朝左——容器把排针放到
    # 芯片左侧后，引脚正好背对芯片，导线只能绕一圈。
    #
    # 方向用**符号原点相对引脚排的偏移**判断：封装把原点放在本体里、引脚在外侧，
    # 所以 (引脚 - 原点) 的垂直分量就是引脚伸出的方向。
    # 电阻/电容这类两脚件的引脚排在原点所在的轴线上，垂直分量是 0，不会误判。
    if len(offs) >= 2 and (span_x < 1e-6 or span_y < 1e-6):
        if span_x < 1e-6:                     # 引脚排竖直 → 出线沿 x
            perp = sum(o[0] for o in offs.values())
            if abs(perp) > 1e-6:
                d = (1.0 if perp > 0 else -1.0, 0.0)
                return {num: d for num in offs}
        else:                                  # 引脚排水平 → 出线沿 y
            perp = sum(o[1] for o in offs.values())
            if abs(perp) > 1e-6:
                d = (0.0, 1.0 if perp > 0 else -1.0)
                return {num: d for num in offs}

    if len(offs) == 2:
        (na, a_xy), (nb, b_xy) = list(offs.items())
        dx, dy = b_xy[0] - a_xy[0], b_xy[1] - a_xy[1]
        if abs(dx) >= abs(dy):
            axis = (1.0 if dx >= 0 else -1.0, 0.0)
        else:
            axis = (0.0, 1.0 if dy >= 0 else -1.0)
        return {na: (-axis[0], -axis[1]), nb: axis}
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    out: dict[str, tuple[float, float]] = {}
    for num, (px, py) in offs.items():
        d_left, d_right = px - x0, x1 - px
        d_bottom, d_top = py - y0, y1 - py
        horiz = min(d_left, d_right)
        vert = min(d_bottom, d_top)
        if horiz <= vert + 1e-6:
            out[num] = (-1.0, 0.0) if d_left <= d_right else (1.0, 0.0)
        else:
            out[num] = (0.0, -1.0) if d_bottom <= d_top else (0.0, 1.0)
    return out


def two_terminal_exits(part: Part, rotation: float, mirror: bool,
                       terminals: list[str]) -> dict[str, tuple[float, float]]:
    """按「只接入 2 个脚」把器件当两脚件时的出线方向。

    多脚封装里只接两脚（如 4 脚轻触开关只用 1/2 脚）时，几何上的四角引脚
    出线永远水平，使模板的 ``aim: signal up / gnd down`` 无法满足、并排定位
    也把悬空脚算进去。电气上它就是两端口器件：两个接入脚沿自身轴线各自向外
    出线（与 ``exit_dirs`` 对两脚件的处理一致），其余悬空脚保留原方向。
    """
    exits = exit_dirs(part, rotation, mirror)
    if len(terminals) != 2:
        return exits
    offs = rotated_offsets(part, rotation, mirror)
    if len(offs) == 2:
        xs = [o[0] for o in offs.values()]
        ys = [o[1] for o in offs.values()]
        # 2 脚单排排针（如 1x2 排针引脚在 (-20, ±5)）：两脚共线且偏离锚点轴线，
        # 属于同侧出线连接器，不能覆盖成电阻/电容那样的两端反向出线。
        if (abs(max(xs) - min(xs)) < 1e-6 and abs(sum(xs)) > 1e-6) or (
            abs(max(ys) - min(ys)) < 1e-6 and abs(sum(ys)) > 1e-6
        ):
            return exits
    a, b = terminals
    if a not in offs or b not in offs:
        return exits
    ax, ay = offs[a]
    bx, by = offs[b]
    dx, dy = bx - ax, by - ay
    if abs(dx) < 1e-9 and abs(dy) < 1e-9:
        return exits
    if abs(dx) >= abs(dy):
        axis = (1.0 if dx > 0 else -1.0, 0.0)
    else:
        axis = (0.0, 1.0 if dy > 0 else -1.0)
    out = dict(exits)
    out[a] = (-axis[0], -axis[1])
    out[b] = axis
    return out


def abs_rect(rect: tuple[float, float, float, float], x: float, y: float) -> tuple[float, float, float, float]:
    return (rect[0] + x, rect[1] + y, rect[2] + x, rect[3] + y)


def rects_overlap(a: tuple[float, float, float, float],
                  b: tuple[float, float, float, float], tol: float = 0.0) -> bool:
    return (min(a[2], b[2]) - max(a[0], b[0]) > tol and
            min(a[3], b[3]) - max(a[1], b[1]) > tol)


def seg_hits_rect(a: tuple[float, float], b: tuple[float, float],
                  rect: tuple[float, float, float, float]) -> bool:
    """线段是否与矩形相交（含端点落在矩形内）。"""
    x0, y0, x1, y1 = rect
    for p in (a, b):
        if x0 <= p[0] <= x1 and y0 <= p[1] <= y1:
            return True
    if abs(a[0] - b[0]) < 1e-9:  # 竖线
        x = a[0]
        return x0 <= x <= x1 and not (max(a[1], b[1]) < y0 or min(a[1], b[1]) > y1)
    if abs(a[1] - b[1]) < 1e-9:  # 横线
        y = a[1]
        return y0 <= y <= y1 and not (max(a[0], b[0]) < x0 or min(a[0], b[0]) > x1)
    edges = [((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)),
             ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))]

    def ccw(p, q, r):
        return (r[1] - p[1]) * (q[0] - p[0]) - (q[1] - p[1]) * (r[0] - p[0])

    def inter(p1, p2, p3, p4):
        return ((ccw(p3, p4, p1) > 0) != (ccw(p3, p4, p2) > 0)) and \
               ((ccw(p1, p2, p3) > 0) != (ccw(p1, p2, p4) > 0))

    return any(inter(a, b, c, d) for c, d in edges)


def manhattan(a: tuple[float, float], b: tuple[float, float]) -> float:
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def point_seg_dist(p: tuple[float, float], a: tuple[float, float],
                   b: tuple[float, float]) -> float:
    """点到线段的距离。"""
    px, py = p
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 < 1e-9:
        return ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return ((px - (ax + t * dx)) ** 2 + (py - (ay + t * dy)) ** 2) ** 0.5


def est_cost(p: tuple[float, float], e_p: tuple[float, float],
             q: tuple[float, float], e_q: tuple[float, float]) -> tuple[int, int, float]:
    """估计 p→q 正交连线的 (折弯数, 侧向出线数, 线长)。

    侧向出线指连线没有沿引脚自己的出线方向进出——原理图里允许，
    但不如顺着出线方向好看，所以单独记一项，权重低于一个折弯。
    """
    dx, dy = q[0] - p[0], q[1] - p[1]
    adx, ady = abs(dx), abs(dy)
    if ady < 1e-6:
        bends = 0
        arrive = (1.0 if dx > 0 else -1.0, 0.0)
    elif adx < 1e-6:
        bends = 0
        arrive = (0.0, 1.0 if dy > 0 else -1.0)
    elif e_p[0] != 0 and dx * e_p[0] > 0:
        bends = 1
        arrive = (0.0, 1.0 if dy > 0 else -1.0)
    elif e_p[1] != 0 and dy * e_p[1] > 0:
        bends = 1
        arrive = (1.0 if dx > 0 else -1.0, 0.0)
    else:
        bends = 2
        arrive = (1.0 if dx > 0 else -1.0, 0.0)
    sideways = 0 if e_q == (-arrive[0], -arrive[1]) else 1
    return bends, sideways, adx + ady


def est_bends(p: tuple[float, float], e_p: tuple[float, float],
              q: tuple[float, float], e_q: tuple[float, float]) -> int:
    """只取折弯数（兼容旧调用）。"""
    return est_cost(p, e_p, q, e_q)[0]


def dominant_exit_dir(part, rotation: float, mirror: bool = False):
    """多脚件的主要出线方向：引脚最多的那一侧（单位向量）。

    排针 / Type-C 这类多脚件通常只有一侧有大量引脚；布局时让这一侧
    朝向电路内部，连线更短也更顺。没有引脚时返回 None。
    """
    dirs = exit_dirs(part, rotation, mirror)
    if not dirs:
        return None
    counts: dict[tuple[float, float], int] = {}
    for d in dirs.values():
        k = (round(float(d[0]), 3), round(float(d[1]), 3))
        counts[k] = counts.get(k, 0) + 1
    return max(counts, key=counts.get)


def inward_rotation(part, allowed=(0.0, 90.0, 180.0, 270.0),
                    target=None, pos=None, mirror: bool = False) -> float:
    """在候选旋转里选一个：让主要引脚侧朝 target 方向。

    ``target`` 是电路内部参考点，``pos`` 是器件位置；不给时退化为第一个候选。
    """
    best = None
    for rot in allowed:
        dom = dominant_exit_dir(part, rot, mirror)
        if dom is None:
            continue
        score = 0.0
        if target is not None and pos is not None:
            vx, vy = target[0] - pos[0], target[1] - pos[1]
            n = (vx * vx + vy * vy) ** 0.5 or 1.0
            score = dom[0] * vx / n + dom[1] * vy / n
        if best is None or score > best[0] + 1e-9:
            best = (score, rot)
    return best[1] if best is not None else allowed[0]
