"""两端口串联/并联拓扑模板。

把两脚元件看成有向边：一个引脚所在网络 -> 另一个引脚所在网络。
对网络图做串联合并和并联合并，得到 Element / Series / Parallel 树。
布局时串联沿一条轴依次排列，并联沿垂直轴分支排列，支持嵌套。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .patterns import is_power


@dataclass
class Term:
    kind: str                       # element | series | parallel
    ref: str = ""
    children: list["Term"] = field(default_factory=list)
    in_net: str = ""
    out_net: str = ""


def terminal_pins(comp: Any, pin_net: dict[tuple[str, str], str]) -> list[str]:
    """实际接在网上的引脚号（悬空脚不算）。

    多脚封装里只接两脚的器件（典型：4 脚轻触开关只接 NRST/GND）——模板的
    两脚件判据、朝向、可选件识别都只看这些引脚，悬空脚不参与。
    """
    return [p.number for p in comp.part.pins
            if pin_net.get((comp.ref, p.number))]


def is_two_terminal(comp: Any, pin_net: dict[tuple[str, str], str]) -> bool:
    """电气上是不是「两脚件」：只有 2 个脚接入电路，且落在 2 个不同网络上。

    只看**接入电路**的脚数，不看符号总脚数：4 脚轻触开关只接 2 脚时，
    串并联 / 桥式 / 选配件检测（去耦电容、串联匹配电阻）都按两脚件处理。
    多脚芯片（如 48 脚 MCU、四脚晶振的 2 电极 + 2 地）不符合。
    """
    pins = terminal_pins(comp, pin_net)
    if len(pins) != 2:
        return False
    a = pin_net.get((comp.ref, pins[0]))
    b = pin_net.get((comp.ref, pins[1]))
    return bool(a and b and a != b)


def two_terminal_pins(comp: Any, pin_net: dict[tuple[str, str], str]) -> list[str]:
    """两脚件的两个接入引脚号；不是两脚件时返回空列表。"""
    return terminal_pins(comp, pin_net) if is_two_terminal(comp, pin_net) else []


def _pin_nets(comp: Any, nets: dict[str, list[str]]) -> tuple[str, str] | None:
    """器件电气上是两端元件时返回 (net_a, net_b)，否则 None。

    支持多脚但只有两个脚接入电路的器件（如 4 脚轻触开关：两个脚接
    NRST/GND，另两个脚悬空）——复位块因此能整个归一个二级分区，不必把
    按键拆出去。判据是「接入电路的引脚恰好 2 个」（两脚同网短路由调用方
    处理，例如 build_topology 会跳过它）。
    """
    attached: list[str] = []
    for pin in comp.part.pins:
        token = f"{comp.ref}.{pin.number}"
        net = next((n for n, pins in nets.items() if token in pins), "")
        if net:
            attached.append(net)
    if len(attached) != 2:
        return None
    return attached[0], attached[1]


def _connected(nodes: set[str], edges: list[tuple[str, str, Term]], source: str, sink: str) -> bool:
    adj: dict[str, set[str]] = {n: set() for n in nodes}
    for a, b, _t in edges:
        adj[a].add(b); adj[b].add(a)
    seen = {source}; stack = [source]
    while stack:
        n = stack.pop()
        if n == sink:
            return True
        for m in adj[n]:
            if m not in seen:
                seen.add(m); stack.append(m)
    return False


def build_topology(components: list[Any], nets: dict[str, list[str]],
                   source: str = "", sink: str = "") -> tuple[Term | None, str, str]:
    """构建串联/并联树；无法约成单一两端网络时返回 None。"""
    edges: list[tuple[str, str, Term]] = []
    for c in components:
        pair = _pin_nets(c, nets)
        if pair is None:
            return None, source, sink
        a, b = pair
        if a == b:
            continue
        edges.append((a, b, Term("element", ref=c.ref, in_net=a, out_net=b)))
    if not edges:
        return None, source, sink

    nodes = {x for a, b, _ in edges for x in (a, b)}
    if not source or source not in nodes:
        source = next((n for n in nodes if is_power(n) and n.upper() != "GND"), "")
    if not sink or sink not in nodes:
        sink = next((n for n in nodes if n.upper() == "GND"), "")
    if not source or not sink or source == sink or not _connected(nodes, edges, source, sink):
        return None, source, sink

    # 反复做并联合并和内部二度节点串联合并
    while True:
        changed = False
        # 1) 同端点并联
        by_pair: dict[frozenset[str], list[tuple[str, str, Term]]] = {}
        for e in edges:
            by_pair.setdefault(frozenset((e[0], e[1])), []).append(e)
        new_edges: list[tuple[str, str, Term]] = []
        for group in by_pair.values():
            if len(group) == 1:
                new_edges.append(group[0])
            else:
                a, b = group[0][0], group[0][1]
                kids = [e[2] for e in group]
                new_edges.append((a, b, Term("parallel", children=kids, in_net=a, out_net=b)))
                changed = True
        edges = new_edges

        # 2) 内部二度节点串联
        deg: dict[str, int] = {n: 0 for n in nodes}
        for a, b, _ in edges:
            deg[a] += 1; deg[b] += 1
        internal = [n for n, d in deg.items() if d == 2 and n not in (source, sink)]
        if internal:
            v = internal[0]
            inc = [(a, b, t) for a, b, t in edges if a == v or b == v]
            if len(inc) == 2:
                e1, e2 = inc
                # 统一成 e1: u->v, e2: v->w
                u1, v1, t1 = e1
                if v1 == v:
                    u = u1
                else:
                    u, t1 = v1, Term("element", ref=t1.ref, children=t1.children,
                                    in_net=t1.out_net, out_net=t1.in_net) if t1.kind == "element" else t1
                    # 非 element 的 in/out 交换交给布局方向处理；这里仅记录端点
                u2, v2, t2 = e2
                w = v2 if u2 == v else u2
                term = Term("series", children=[t1, t2], in_net=u, out_net=w)
                edges = [e for e in edges if e != e1 and e != e2]
                edges.append((u, w, term))
                changed = True
        if not changed:
            break

    if len(edges) == 1:
        a, b, term = edges[0]
        term.in_net, term.out_net = source, sink
        _normalize(term)
        _flatten_series(term)
        return term, source, sink
    return None, source, sink


def _normalize(term: Term) -> None:
    """把 series 子节点按源→汇顺序摆正，避免布局时回头。"""
    for ch in term.children:
        _normalize(ch)
    if term.kind == "series" and len(term.children) >= 2 and term.in_net:
        if term.children[0].in_net != term.in_net:
            for i, ch in enumerate(term.children):
                if ch.in_net == term.in_net:
                    term.children.insert(0, term.children.pop(i))
                    break
                if ch.out_net == term.in_net:
                    ch.in_net, ch.out_net = ch.out_net, ch.in_net
                    term.children.insert(0, term.children.pop(i))
                    break


def _flatten_series(term: Term) -> None:
    """把嵌套 series 拉平，保证每个元件都按同一个中心距排。"""
    for ch in term.children:
        _flatten_series(ch)
    if term.kind == "series":
        flat: list[Term] = []
        for ch in term.children:
            if ch.kind == "series":
                flat.extend(ch.children)
            else:
                flat.append(ch)
        term.children = flat


def _measure(term: Term, comps: dict[str, Any], axis: str,
             gap: float = 18.0, series_pitch: float = 44.0) -> tuple[float, float]:
    if term.kind == "element":
        c = comps[term.ref]
        x0, y0, x1, y1 = c.bbox
        return x1 - x0, y1 - y0
    sizes = [_measure(ch, comps, axis, gap, series_pitch) for ch in term.children]
    if term.kind == "series":
        # 直接按中心距控制：相邻块中心距 = series_pitch，允许 bbox 重叠
        gaps = []
        for (wa, ha), (wb, hb) in zip(sizes, sizes[1:]):
            a_axis = wa if axis == "x" else ha
            b_axis = wb if axis == "x" else hb
            gaps.append(series_pitch - (a_axis + b_axis) / 2)
        if axis == "x":
            return sum(w for w, _ in sizes) + sum(gaps), max(h for _, h in sizes)
        return max(w for w, _ in sizes), sum(h for _, h in sizes) + sum(gaps)
    # parallel：沿流动轴同宽，垂直轴堆叠
    if axis == "x":
        return max(w for w, _ in sizes), sum(h for _, h in sizes) + gap * (len(sizes) - 1)
    return sum(w for w, _ in sizes) + gap * (len(sizes) - 1), max(h for _, h in sizes)


def _set_center(comp: Any, cx: float, cy: float) -> None:
    x0, y0, x1, y1 = comp.bbox
    comp.x = cx - (x0 + x1) / 2
    comp.y = cy - (y0 + y1) / 2


def _place(term: Term, comps: dict[str, Any], left: float, bottom: float,
           w: float, h: float, axis: str, gap: float = 18.0,
           series_pitch: float = 44.0) -> None:
    if term.kind == "element":
        _set_center(comps[term.ref], left + w / 2, bottom + h / 2)
        return
    sizes = [_measure(ch, comps, axis, gap, series_pitch) for ch in term.children]
    if term.kind == "series":
        gaps = []
        for (wa, ha), (wb, hb) in zip(sizes, sizes[1:]):
            a_axis = wa if axis == "x" else ha
            b_axis = wb if axis == "x" else hb
            gaps.append(series_pitch - (a_axis + b_axis) / 2)
        if axis == "x":
            x = left
            for i, (ch, (cw, chh)) in enumerate(zip(term.children, sizes)):
                _place(ch, comps, x, bottom + (h - chh) / 2, cw, chh, axis, gap, series_pitch)
                x += cw + (gaps[i] if i < len(gaps) else 0)
        else:
            # 竖向串联：源在上，汇在下，顺序不回头
            y = bottom + h
            for i, (ch, (cw, chh)) in enumerate(zip(term.children, sizes)):
                y -= chh
                _place(ch, comps, left + (w - cw) / 2, y, cw, chh, axis, gap, series_pitch)
                y -= (gaps[i] if i < len(gaps) else 0)
        return
    # parallel：同一条流动轴上并列
    if axis == "x":
        y = bottom
        for ch, (cw, chh) in zip(term.children, sizes):
            _place(ch, comps, left + (w - cw) / 2, y, cw, chh, axis, gap, series_pitch)
            y += chh + gap
    else:
        x = left
        for ch, (cw, chh) in zip(term.children, sizes):
            _place(ch, comps, x, bottom + (h - chh) / 2, cw, chh, axis, gap, series_pitch)
            x += cw + gap


def layout_topology(term: Term, components: list[Any], axis: str = "",
                    series_pitch: float = 44.0) -> bool:
    comps = {c.ref: c for c in components}
    if not axis:
        # 以元件自身长轴决定流向：竖放元件走 y，横放元件走 x
        vertical = 0
        total = 0
        for c in components:
            x0, y0, x1, y1 = c.bbox
            total += 1
            if (y1 - y0) > (x1 - x0):
                vertical += 1
        axis = "y" if total and vertical * 2 >= total else "x"
    try:
        w, h = _measure(term, comps, axis, 18.0, series_pitch)
        _place(term, comps, 0.0, 0.0, w, h, axis, 18.0, series_pitch)
    except (KeyError, AttributeError):
        return False
    return True
