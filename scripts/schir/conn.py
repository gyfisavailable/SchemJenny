"""SchemJenny — 连接性求解器（引脚为中心）

核心认知：**网名是"声明"，不是"证据"。**

一根自称 BIAS9V 的导线，如果端点没碰到引脚，那个引脚照样没连上。
所以判定必须从引脚出发，而不是从导线出发。

三条规则（缺一不可，实测得出）：
  1. 几何共点：引脚坐标与导线顶点重合 -> 相连
  2. 导线自带 net 名 -> 赋予该导线组
  3. 电源旗标（单脚器件）的名字即网名 -> 赋予它所在的导线组
  外加：同名全局并网（受 UNIVERSAL 配置约束）

漏掉第 3 条时，GND 和 +12V 整条网会凭空消失——这两条网不是靠导线连的，是靠旗标连的。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable

from .ir import Part, Pin, SchematicIR, Wire
from .project import UniversalSettings

Node = tuple[str, int, int]   # ('P', part_index, pin_index) 或 ('W', wire_index, 0)


class _UnionFind:
    __slots__ = ("parent",)

    def __init__(self) -> None:
        self.parent: dict[Node, Node] = {}

    def find(self, x: Node) -> Node:
        self.parent.setdefault(x, x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a: Node, b: Node) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb

    def groups(self) -> dict[Node, list[Node]]:
        out: dict[Node, list[Node]] = defaultdict(list)
        for node in list(self.parent):
            out[self.find(node)].append(node)
        return out


@dataclass
class Netlist:
    """求解结果。net 名 -> 引脚列表（"REF-PIN" 形式）。"""

    nets: dict[str, list[str]] = field(default_factory=dict)
    unnamed: list[list[str]] = field(default_factory=list)
    conflicts: dict[str, list[str]] = field(default_factory=dict)
    floating: list[str] = field(default_factory=list)
    floating_nc: list[str] = field(default_factory=list)   # 引脚名即 NC，未连接属正常

    @property
    def net_count(self) -> int:
        return len(self.nets)

    def sizes(self) -> list[int]:
        return sorted((len(v) for v in self.nets.values()), reverse=True)

    def all_pin_sets(self, exclude_nc: bool = True) -> list[frozenset[str]]:
        """所有连通分量（含无名组与冲突组），用于**分区比对**。

        分区比对忽略网名，只问"谁和谁连在一起"——在没有网名的图页上，
        这是唯一有意义的正确性判据。
        """
        nc = set(self.floating_nc) if exclude_nc else set()
        out: list[frozenset[str]] = []
        for bucket in (self.nets.values(), self.unnamed, self.conflicts.values()):
            for group in bucket:
                s = frozenset(group) - nc
                if s:
                    out.append(s)
        return out


def _pin_label(part: Part, pin: Pin) -> str:
    return f"{part.ref}-{pin.number}"


def solve(ir: SchematicIR, universal: UniversalSettings | None = None) -> Netlist:
    uf = _UnionFind()
    universal = universal or ir.project.universal

    parts = ir.parts
    wires = ir.wires

    # ---- 1) 建立坐标 -> 节点索引 -----------------------------------------
    # ⚠️ 几何共点必须**按页隔离**：不同图页是两张独立的画布，
    #    第 1 页的 (585,305) 和第 2 页的 (585,305) 没有任何关系。
    #    跨页连接只应通过网名 / 端口发生，不能靠坐标巧合。
    verts_by_wire: list[set[tuple[float, float]]] = []
    point_to_nodes: dict[tuple[str, float, float], list[Node]] = defaultdict(list)

    for wi, w in enumerate(wires):
        node: Node = ("W", wi, 0)
        uf.find(node)
        pts = w.vertices
        verts_by_wire.append(pts)
        for pt in pts:
            point_to_nodes[(w.page, pt[0], pt[1])].append(node)

    for pi, part in enumerate(parts):
        for ni, pin in enumerate(part.pins):
            node: Node = ("P", pi, ni)
            uf.find(node)
            point_to_nodes[(part.page, pin.x, pin.y)].append(node)

    # ---- 2) 几何共点即相连 -----------------------------------------------
    for nodes in point_to_nodes.values():
        first = nodes[0]
        for other in nodes[1:]:
            uf.union(first, other)

    # 2 脚短接符号（Short-Symbol）把其两个引脚所接的导线并成同一网络。
    # 它不是器件（kind=sheet，无位号），不参与网表引脚统计，只做 net-tie 桥接。
    for pi, part in enumerate(parts):
        if part.kind != "sheet" or len(part.pins) != 2:
            continue
        uf.union(("P", pi, 0), ("P", pi, 1))

    # ---- 3) 网名来源：导线 net + 旗标名 -----------------------------------
    name_to_nodes: dict[str, list[Node]] = defaultdict(list)
    for wi, w in enumerate(wires):
        if w.net:
            name_to_nodes[w.net].append(("W", wi, 0))
    for pi, part in enumerate(parts):
        if part.is_flag and part.value:
            for ni, _ in enumerate(part.pins):
                name_to_nodes[part.value].append(("P", pi, ni))

    # ---- 4) 同名全局并网（受工程配置约束）--------------------------------
    if universal.wire_multiple_net or universal.default_net_name:
        for nodes in name_to_nodes.values():
            first = nodes[0]
            for other in nodes[1:]:
                uf.union(first, other)

    # ---- 5) 归并成网络 ---------------------------------------------------
    netlist = Netlist()
    groups = uf.groups()

    # 每个连通分量上的网名集合
    names_of: dict[Node, set[str]] = defaultdict(set)
    for name, nodes in name_to_nodes.items():
        for n in nodes:
            names_of[uf.find(n)].add(name)

    # 每个连通分量上的真实引脚
    pins_of: dict[Node, list[str]] = defaultdict(list)
    for pi, part in enumerate(parts):
        if not part.is_real:
            continue
        for ni, pin in enumerate(part.pins):
            root = uf.find(("P", pi, ni))
            pins_of[root].append(_pin_label(part, pin))

    for root, labels in pins_of.items():
        names = sorted(names_of.get(root, set()))
        if not names:
            netlist.unnamed.append(sorted(labels))
        elif len(names) == 1:
            netlist.nets.setdefault(names[0], []).extend(labels)
        else:
            # 同一条连通分量上出现多个网名：短路或误并，单独记录
            key = "/".join(names)
            netlist.conflicts[key] = sorted(labels)

    # ---- 6) 悬空引脚：不触及任何导线、也没有旗标 -------------------------
    touched: set[Node] = set()
    for nodes in point_to_nodes.values():
        if len(nodes) > 1:
            touched.update(nodes)
    for pi, part in enumerate(parts):
        if not part.is_real:
            continue
        for ni, pin in enumerate(part.pins):
            node = ("P", pi, ni)
            if node not in touched:
                label = _pin_label(part, pin)
                netlist.floating.append(label)
                if pin.is_nc_name:
                    netlist.floating_nc.append(label)

    # 合并重复标签、排序，便于比对
    for name in list(netlist.nets):
        netlist.nets[name] = sorted(set(netlist.nets[name]))
    netlist.floating.sort()
    netlist.floating_nc.sort()
    return netlist


def compare_partitions(
    netlist: Netlist, official: dict[str, list[str]], exclude_nc: bool = True
) -> dict:
    """**分区比对**：忽略网名，只问"谁和谁连在一起"。

    为什么需要它：图页上可以完全没有网名（新画的页、复制过来的电路），
    这时 EDA 会给网络自动命名（`$1N30` 之类），按名字比必然对不上。
    但"引脚分组"是电气语义本身，与命名无关——这才是正确的正确性判据。
    """
    mine = set(netlist.all_pin_sets(exclude_nc=exclude_nc))
    theirs = {frozenset(v) for v in official.values()}
    only_mine = sorted(mine - theirs, key=len, reverse=True)
    only_official = sorted(theirs - mine, key=len, reverse=True)
    return {
        "match": mine == theirs,
        "count_mine": len(mine),
        "count_official": len(theirs),
        "common": len(mine & theirs),
        "only_mine": [sorted(s) for s in only_mine],
        "only_official": [sorted(s) for s in only_official],
    }


def compare(netlist: Netlist, official: dict[str, list[str]]) -> dict:
    """与官方网表比对：逐网比引脚集合。"""
    mine = {k: set(v) for k, v in netlist.nets.items()}
    theirs = {k: set(v) for k, v in official.items()}

    only_mine = sorted(set(mine) - set(theirs))
    only_theirs = sorted(set(theirs) - set(mine))
    diff = {}
    for name in sorted(set(mine) & set(theirs)):
        if mine[name] != theirs[name]:
            diff[name] = {
                "only_mine": sorted(mine[name] - theirs[name]),
                "only_theirs": sorted(theirs[name] - mine[name]),
            }
    return {
        "match": not only_mine and not only_theirs and not diff,
        "net_count_mine": len(mine),
        "net_count_official": len(theirs),
        "only_mine": only_mine,
        "only_official": only_theirs,
        "pin_diff": diff,
        "sizes_mine": sorted((len(v) for v in mine.values()), reverse=True),
        "sizes_official": sorted((len(v) for v in theirs.values()), reverse=True),
    }
