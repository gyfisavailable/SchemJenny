"""分区级布局：每个逻辑分区独立套模板，再组装到图纸。

设计目标
--------
* 分区是布局的最小单位，不再让一个全局布局器同时决定所有组。
* 分区模板决定：元件顺序、方向、内部端口、电源旗标位置。
* 组装器只负责把一个已经算好的 PartitionLayout 放进 zone，不改变内部结构。
* 电源旗标是 TemplateElement，和元件一起参与 bbox/重叠计算，不再由布线器事后补。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .patterns import is_power
from .twoterm import Term, build_topology, layout_topology

FLAG_SIZE = (20.0, 20.0)
FLAG_GAP = 16.0


@dataclass
class FlagElement:
    net: str
    ref: str
    pin: str
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0
    width: float = FLAG_SIZE[0]
    height: float = FLAG_SIZE[1]

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (self.x - self.width / 2, self.y - self.height / 2,
                self.x + self.width / 2, self.y + self.height / 2)


@dataclass
class PartitionLayout:
    label: str
    template: str
    components: list[Any]
    flags: list[FlagElement] = field(default_factory=list)
    ports: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    zone: list[float] | None = None

    def translate(self, dx: float, dy: float) -> None:
        for c in self.components:
            c.x += dx; c.y += dy
        for f in self.flags:
            f.x += dx; f.y += dy
        x0, y0, x1, y1 = self.bbox
        self.bbox = (x0 + dx, y0 + dy, x1 + dx, y1 + dy)


def _pin_xy(comp: Any, number: str) -> tuple[float, float]:
    for pin in comp.part.pins:
        if pin.number == number:
            return comp.x + pin.x, comp.y + pin.y
    raise KeyError(f"{comp.ref}.{number}")


class PartitionTemplate:
    name = "generic"

    def layout(self, label: str, comps: list[Any], nets: dict[str, list[str]],
               zone: list[float] | None = None) -> PartitionLayout:
        raise NotImplementedError


class SeriesParallelTemplate(PartitionTemplate):
    name = "series_parallel"

    def layout(self, label: str, comps: list[Any], nets: dict[str, list[str]],
               zone: list[float] | None = None) -> PartitionLayout:
        # 1. 同组统一方向，避免并联支路一横一竖
        counts: dict[float, int] = {}
        for c in comps:
            r = round(float(getattr(c, "rotation", 0.0))) % 360
            counts[r] = counts.get(r, 0) + 1
        target = max(counts, key=lambda r: counts[r]) if counts else 0.0
        for c in comps:
            if round(float(getattr(c, "rotation", 0.0))) % 360 != target:
                c.rotation = target
                if hasattr(c, "bbox") and hasattr(c.part, "pins"):
                    from .design import _bbox  # 延迟导入，避免循环
                    c.bbox = _bbox(c.part, c.rotation, getattr(c, "mirror", False))

        # 2. 串并联树；不可约时返回 generic 标记
        term, source, sink = build_topology(comps, nets)
        if term is None:
            return PartitionLayout(label, "generic", comps, bbox=_bbox_of(comps), zone=zone)
        layout_topology(term, comps)

        # 3. 电源旗标：作为分区元素，按 pin 向外放
        flags: list[FlagElement] = []
        seen: set[tuple[str, str]] = set()
        for comp in comps:
            for pin in comp.part.pins:
                token = f"{comp.ref}.{pin.number}"
                net = next((n for n, pins in nets.items() if token in pins), "")
                if not net or not is_power(net):
                    continue
                key = (net, comp.ref, pin.number)
                if key in seen:
                    continue
                seen.add(key)
                px, py = _pin_xy(comp, pin.number)
                # 电源朝上，地朝下；旗标放在引脚外侧
                dy = -1.0 if net.upper() == "GND" else 1.0
                fx, fy = px, py + dy * (FLAG_GAP + FLAG_SIZE[1] / 2)
                flags.append(FlagElement(net=net, ref=comp.ref, pin=pin.number,
                                         x=fx, y=fy,
                                         rotation=180.0 if net.upper() == "GND" else 0.0))

        # 4. bbox 包含旗标；ports 记录每网在分区内的引脚
        ports: dict[str, list[tuple[str, str]]] = {}
        for net, pins in nets.items():
            inside = []
            for item in pins:
                if "." in item:
                    ref, num = item.split(".", 1)
                    if any(c.ref == ref for c in comps):
                        inside.append((ref, num))
            if inside:
                ports[net] = inside
        bbox = _bbox_with_flags(comps, flags)
        return PartitionLayout(label, self.name, comps, flags, ports, bbox, zone)


class GenericTemplate(PartitionTemplate):
    name = "generic"

    def layout(self, label: str, comps: list[Any], nets: dict[str, list[str]],
               zone: list[float] | None = None) -> PartitionLayout:
        """无模板时的独立分区布局：按 x 顺序排，旗标仍作为元素。"""
        cursor = 0.0
        for c in sorted(comps, key=lambda x: x.ref):
            x0, _, _, _ = c.bbox
            c.x = cursor - x0
            cursor += (c.bbox[2] - c.bbox[0]) + 20.0
        flags: list[FlagElement] = []
        ports: dict[str, list[tuple[str, str]]] = {}
        for net, pins in nets.items():
            inside = []
            for item in pins:
                if "." in item:
                    ref, num = item.split(".", 1)
                    if any(c.ref == ref for c in comps):
                        inside.append((ref, num))
            if inside:
                ports[net] = inside
        bbox = _bbox_of(comps)
        return PartitionLayout(label, self.name, comps, flags, ports, bbox, zone)


def _bbox_of(comps: list[Any]) -> tuple[float, float, float, float]:
    xs0 = [c.x + c.bbox[0] for c in comps]
    ys0 = [c.y + c.bbox[1] for c in comps]
    xs1 = [c.x + c.bbox[2] for c in comps]
    ys1 = [c.y + c.bbox[3] for c in comps]
    return (min(xs0), min(ys0), max(xs1), max(ys1))


def _bbox_with_flags(comps: list[Any], flags: list[FlagElement]) -> tuple[float, float, float, float]:
    boxes = [_bbox_of(comps)] if comps else []
    boxes += [f.bbox for f in flags]
    if not boxes:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


class PartitionEngine:
    """每个 group 独立布局，再按 zone/顺序组装。"""

    def __init__(self, nets: dict[str, list[str]]):
        self.nets = nets
        self.templates: dict[str, PartitionTemplate] = {
            "series_parallel": SeriesParallelTemplate(),
            "generic": GenericTemplate(),
        }

    def layout_groups(self, groups: list[dict[str, Any]], fallback=None) -> list[PartitionLayout]:
        result: list[PartitionLayout] = []
        for g in groups:
            name = str(g.get("template") or "series_parallel")
            tpl = self.templates.get(name, self.templates["series_parallel"])
            p = tpl.layout(str(g["label"]), list(g["comps"]), self.nets, g.get("zone"))
            if p.template == "generic" and fallback is not None:
                # 没有分区模板的组先走旧布局，避免裸 Generic 造成重叠
                fallback(g)
                p = PartitionLayout(str(g["label"]), "generic", list(g["comps"]),
                                    [], {}, _bbox_of(list(g["comps"])), g.get("zone"))
            result.append(p)
        return result

    def assemble(self, layouts: list[PartitionLayout]) -> list[PartitionLayout]:
        """按 zone 组装；无 zone 的块顺序排到右侧。"""
        placed: list[PartitionLayout] = []
        next_x = 0.0
        for p in layouts:
            if p.zone and len(p.zone) == 4:
                zx0, zy0, zx1, zy1 = map(float, p.zone)
                w, h = p.bbox[2] - p.bbox[0], p.bbox[3] - p.bbox[1]
                dx = (zx0 + zx1 - w) / 2 - p.bbox[0]
                dy = (zy0 + zy1 - h) / 2 - p.bbox[1]
            else:
                dx = next_x - p.bbox[0]
                dy = -p.bbox[1]
                next_x += (p.bbox[2] - p.bbox[0]) + 40.0
            p.translate(dx, dy)
            placed.append(p)
        return placed
