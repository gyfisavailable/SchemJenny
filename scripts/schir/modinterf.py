"""模块接口：把一级分区抽象成「带端口的模块」/ 模块契约。

模块（一级分区）之间的连接全部由**边界网络**体现：一条网络在模块内
有引脚、同时在模块外（别的模块或其它页）也有引脚，它就是该模块的一个
端口。模块内部可以任意重构，只要保证：

* 端口网络名不变；
* 每个端口网络上，模块外的引脚（外部引脚）不变；
* 模块内至少还有一个引脚接在该端口网络上。

``module_interfaces`` 负责把一张页面上的分区算成上面这种 ModuleInterface；
``diff_ports`` 用来在替换/重建后校验接口是否仍然一致。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import build_ir
from .autopart import InferredPartition, infer_partitions
from .conn import solve
from .patterns import is_power


@dataclass
class Port:
    net: str
    internal_pins: list[str] = field(default_factory=list)
    external_pins: list[str] = field(default_factory=list)
    external_modules: list[str] = field(default_factory=list)
    power: bool = False
    direction: str = "unknown"      # in / out / bidir / power / unknown

    def to_dict(self) -> dict[str, Any]:
        return {
            "net": self.net,
            "direction": self.direction,
            "power": self.power,
            "internal_pins": self.internal_pins,
            "external_pins": self.external_pins,
            "external_modules": self.external_modules,
        }


@dataclass
class ModuleInterface:
    kind: str
    label: str
    refs: list[str] = field(default_factory=list)
    ports: list[Port] = field(default_factory=list)
    internal_nets: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.kind,
            "label": self.label,
            "refs": self.refs,
            "ports": [p.to_dict() for p in self.ports],
            "internal_nets": self.internal_nets,
        }

    def port(self, net: str) -> Port | None:
        return next((p for p in self.ports if p.net == net), None)


def _split_pin(item: str) -> tuple[str, str] | None:
    if "." in item:
        ref, num = item.split(".", 1)
        return ref, num
    if "-" in item:
        ref, num = item.rsplit("-", 1)
        return ref, num
    return None


def _direction_of(part_pins: list, pin_numbers: list[str]) -> str:
    types = set()
    for pin in part_pins:
        if pin.number in pin_numbers and pin.pin_type:
            types.add(str(pin.pin_type).upper())
    kinds = {t for t in types if t in ("IN", "OUT", "BI", "BIDIR", "POWER")}
    if not kinds:
        return "unknown"
    if kinds == {"IN"}:
        return "in"
    if kinds == {"OUT"}:
        return "out"
    if kinds & {"POWER"}:
        return "power"
    return "bidir"


def partitions_from_regions(project, page: str) -> list[InferredPartition]:
    """按页上已有 RECT 分区框得到模块列表（与功能推断二选一）。"""
    ir = build_ir(project)
    out: list[InferredPartition] = []
    for r in ir.regions:
        if r.page != page:
            continue
        refs = [p.ref for p in ir.parts
                if p.page == page and p.is_real and p.region_id == r.id]
        if not refs:
            # 兜底：按坐标落在框内
            refs = [p.ref for p in ir.parts
                    if p.page == page and p.is_real and r.contains(p.x, p.y)]
        if not refs:
            continue
        out.append(InferredPartition(
            kind=f"REGION:{r.label or r.id}",
            label=r.label or r.id,
            refs=sorted(refs),
        ))
    return out


def module_interfaces(project, page: str,
                      partitions: list[InferredPartition] | None = None,
                      use_regions: bool = False
                      ) -> list[ModuleInterface]:
    """算一页上所有模块（一级分区）的端口 / 接口。

    默认按功能推断分区（``autopart.infer_partitions``）；页上确实有手画
    RECT 分区框时传 ``use_regions=True`` 按框分模块。也可以直接传 partitions。
    """
    # 多板工程：单页分析只在它所属的板内算网表，避免跨板同名网/位号合并
    project = project.for_page(page) if hasattr(project, "for_page") else project
    ir = build_ir(project)
    nl = solve(ir)
    parts = {p.ref: p for p in ir.parts if p.page == page and p.is_real}
    if not parts:
        return []
    if partitions is None and use_regions:
        partitions = partitions_from_regions(project, page)
    if partitions is None or not partitions:
        partitions = infer_partitions(project, page)

    mod_of: dict[str, int] = {}
    for idx, m in enumerate(partitions):
        for ref in m.refs:
            if ref in parts:
                mod_of[ref] = idx

    # 网络集合：命名网 + 未命名连通分量
    net_groups: list[tuple[str, list[str]]] = list(nl.nets.items())
    net_groups += [(f"__unnamed_{i}", pins) for i, pins in enumerate(nl.unnamed)]

    result = [ModuleInterface(kind=m.kind, label=m.label, refs=list(m.refs))
              for m in partitions]

    for net, pins in net_groups:
        by_mod: dict[int, list[tuple[str, str]]] = {}
        externals: list[tuple[str, str]] = []      # 不属于本页任何模块的引脚（含其它页）
        for item in pins:
            sp = _split_pin(item)
            if sp is None:
                continue
            ref, num = sp
            idx = mod_of.get(ref)
            if idx is None:
                externals.append((ref, num))
            else:
                by_mod.setdefault(idx, []).append((ref, num))

        for idx, mine in by_mod.items():
            others = [p for j, lst in by_mod.items() if j != idx for p in lst]
            # 端口：模块内本网有脚 + 本网还连到模块外
            if not (others or externals):
                if net not in result[idx].internal_nets:
                    result[idx].internal_nets.append(net)
                continue
            port = Port(net=net, power=bool(is_power(net)))
            port.internal_pins = sorted(f"{r}.{n}" for r, n in mine)
            port.external_pins = sorted(set(f"{r}.{n}" for r, n in others + externals))
            port.external_modules = sorted({
                result[j].kind for j, lst in by_mod.items() if j != idx
            })
            part = parts.get(mine[0][0])
            port.direction = "power" if port.power else _direction_of(
                part.pins if part else [], [n for _r, n in mine])
            result[idx].ports.append(port)

    # 端口按“电源在后、信号在前”排序，方便阅读
    for m in result:
        m.ports.sort(key=lambda p: (p.power, p.net))
        m.internal_nets.sort()
    return result


def _contract_of(mod: ModuleInterface) -> dict[str, dict]:
    """把接口压成「net -> 外部引脚」的契约（忽略模块内引脚）。"""
    return {p.net: {"external_pins": p.external_pins, "power": p.power}
            for p in mod.ports}


def diff_ports(before: ModuleInterface, after: ModuleInterface) -> list[str]:
    """对比换模块前后的接口，返回问题列表（空 = 接口保持一致）。

    允许的情况：新模块的内部网可以变；端口集合必须一致；
    每个端口的外部引脚必须一致。
    """
    problems: list[str] = []
    b = _contract_of(before)
    a = _contract_of(after)
    for net in sorted(set(b) - set(a)):
        problems.append(f"端口 {net} 丢失（原外部引脚 {b[net]['external_pins']}）")
    for net in sorted(set(a) - set(b)):
        problems.append(f"多出新端口 {net}（外部引脚 {a[net]['external_pins']}）")
    for net in sorted(set(a) & set(b)):
        if sorted(a[net]["external_pins"]) != sorted(b[net]["external_pins"]):
            problems.append(
                f"端口 {net} 外部引脚变了：{b[net]['external_pins']} -> {a[net]['external_pins']}")
    return problems


def interface_from_dict(d: dict) -> ModuleInterface:
    """从契约 JSON 的一个 module 对象还原 ModuleInterface。"""
    ports = [
        Port(
            net=str(p.get("net") or ""),
            internal_pins=list(p.get("internal_pins") or []),
            external_pins=list(p.get("external_pins") or []),
            external_modules=list(p.get("external_modules") or []),
            power=bool(p.get("power")),
            direction=str(p.get("direction") or "unknown"),
        )
        for p in (d.get("ports") or [])
    ]
    return ModuleInterface(
        kind=str(d.get("id") or d.get("kind") or ""),
        label=str(d.get("label") or ""),
        refs=list(d.get("refs") or []),
        ports=ports,
        internal_nets=list(d.get("internal_nets") or []),
    )


def interfaces_from_contract(payload: dict) -> dict[str, ModuleInterface]:
    """把 schmodule.py --json 导出的契约还原成 {kind: ModuleInterface}。"""
    out: dict[str, ModuleInterface] = {}
    for m in payload.get("modules") or []:
        if isinstance(m, dict):
            mi = interface_from_dict(m)
            key = mi.kind or mi.label
            if key:
                out[key] = mi
    return out
