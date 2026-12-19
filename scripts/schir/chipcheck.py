"""多单元/多页大器件的「同一颗芯片」校验。

ZYNQ 这类大器件在原理图里常被拆成多个符号单元（partId 形如
``XC7Z010-1CLG400C.1`` / ``.2`` / …，或自制的 ``BANK500`` / ``BANK501``），
分散在不同页/不同 bank 上，位号相同（如都叫 U7）。修改某个 bank 电路之后，
要确认这些单元**仍然属于同一颗芯片**：

* 位号相同（按 (板, ref) 分组）；
* Device 一致 / Manufacturer Part 一致；
* 各单元的引脚号互不重叠（同一物理引脚不应出现在两个单元里）；
* 同一引脚号在多个单元里名字一致。

``chip_groups`` 负责分组，``check_chip_identity`` 返回问题列表（空 = 通过）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import build_ir


@dataclass
class ChipUnit:
    page: str
    part_id: str
    device: str = ""
    manufacturer_part: str = ""
    pins: list[tuple[str, str]] = field(default_factory=list)  # (number, name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "part_id": self.part_id,
            "device": self.device,
            "manufacturer_part": self.manufacturer_part,
            "pins": len(self.pins),
        }


@dataclass
class ChipGroup:
    ref: str
    board: str
    title: str = ""
    units: list[ChipUnit] = field(default_factory=list)

    @property
    def multi(self) -> bool:
        return len(self.units) > 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "board": self.board,
            "multipart": self.multi,
            "units": [u.to_dict() for u in self.units],
        }


def _identity(part) -> tuple[str, str]:
    pr = part.properties or {}
    return (str(pr.get("Device") or ""), str(pr.get("Manufacturer Part") or ""))


def chip_groups(project, board: str | None = None) -> list[ChipGroup]:
    """按 (板, 位号) 把同一颗芯片的多个单元归成一组。"""
    if board:
        project = project.restrict(board=board)
    ir = build_ir(project)
    page_board = {p.key: p.board for p in project.pages}
    titles = project.board_titles()

    groups: dict[tuple[str, str], ChipGroup] = {}
    for part in ir.parts:
        if not part.is_real:
            continue
        bid = page_board.get(part.page, "")
        key = (bid, part.ref)
        g = groups.get(key)
        if g is None:
            g = ChipGroup(ref=part.ref, board=bid,
                          title=titles.get(bid, bid))
            groups[key] = g
        dev, mp = _identity(part)
        g.units.append(ChipUnit(
            page=part.page, part_id=part.part_id,
            device=dev, manufacturer_part=mp,
            pins=[(str(pin.number), str(pin.name or "")) for pin in part.pins],
        ))
    return sorted(groups.values(), key=lambda g: (g.board, g.ref))


def group_problems(g: ChipGroup) -> list[str]:
    """检查一个多单元芯片组是否仍然是同一颗芯片。"""
    problems: list[str] = []
    if not g.multi:
        return problems
    devices = {u.device for u in g.units if u.device}
    if len(devices) > 1:
        problems.append(f"Device 不一致：{sorted(devices)}")
    mparts = {u.manufacturer_part for u in g.units if u.manufacturer_part}
    if len(mparts) > 1:
        problems.append(f"Manufacturer Part 不一致：{sorted(mparts)}")
    if not devices and not mparts:
        problems.append("没有 Device / Manufacturer Part 信息，无法确认是同一颗芯片")

    seen: dict[str, tuple[str, str]] = {}
    for u in g.units:
        for num, name in u.pins:
            if num in seen:
                prev_page, prev_name = seen[num]
                if prev_name != name:
                    problems.append(
                        f"引脚号 {num} 冲突：{prev_page} 叫 {prev_name!r}，{u.page} 叫 {name!r}")
                else:
                    problems.append(f"引脚号 {num} 在 {prev_page} 与 {u.page} 重复")
            else:
                seen[num] = (u.page, name)
    return problems


def check_chip_identity(project, board: str | None = None,
                        ref: str | None = None) -> list[str]:
    out: list[str] = []
    for g in chip_groups(project, board):
        if ref and g.ref != ref:
            continue
        if not g.multi:
            continue
        for p in group_problems(g):
            out.append(f"{g.ref}: {p}")
    return out
