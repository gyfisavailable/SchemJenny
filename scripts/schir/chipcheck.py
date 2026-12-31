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


def is_compatible_multi_unit(
    existing_parts: list[Any],
    candidate_part: Any,
) -> tuple[bool, str]:
    """判断 ``candidate_part`` 能否作为 ``existing_parts`` 同一颗芯片的新增子单元/Bank。

    与 ``l0._is_multipart_chip`` 和 ``group_problems`` 口径完全一致：
    1. ``Device`` / ``Manufacturer Part`` 一致（至少有一个非空且不冲突）；
    2. ``part_id`` 不与已有单元重复（同一子单元/Bank 不能放两份）；
    3. 引脚号集合与所有已有单元完全互斥（同一物理引脚不能出现在两个单元里）。
    """
    if not existing_parts:
        return True, ""
    all_parts = list(existing_parts) + [candidate_part]
    devices = {str((p.properties or {}).get("Device") or "").strip() for p in all_parts} - {""}
    mparts = {str((p.properties or {}).get("Manufacturer Part") or "").strip() for p in all_parts} - {""}
    if len(devices) > 1:
        return False, f"Device 不一致（{', '.join(sorted(devices))}）"
    if len(mparts) > 1:
        return False, f"Manufacturer Part 不一致（{', '.join(sorted(mparts))}）"
    if not devices and not mparts:
        return False, "缺少 Device / Manufacturer Part 信息，无法确认为同一颗多单元芯片"

    cand_pid = str(getattr(candidate_part, "part_id", "") or "").strip()
    for p in existing_parts:
        prev_pid = str(getattr(p, "part_id", "") or "").strip()
        if cand_pid and prev_pid and cand_pid == prev_pid:
            return False, f"子单元 {cand_pid} 已存在于 {getattr(p, 'page', '')}"

    existing_pins: dict[str, str] = {}
    for p in existing_parts:
        for pin in getattr(p, "pins", ()) or ():
            num = str(getattr(pin, "number", "") or "").strip()
            if num:
                existing_pins[num] = getattr(p, "page", "")
    overlap = sorted({
        str(getattr(pin, "number", "") or "").strip()
        for pin in getattr(candidate_part, "pins", ()) or ()
        if str(getattr(pin, "number", "") or "").strip() in existing_pins
    })
    if overlap:
        sample = "、".join(overlap[:5]) + ("…" if len(overlap) > 5 else "")
        return False, f"引脚 {sample} 与已有单元重叠"
    return True, ""


def same_board_parts_by_ref(
    ir: Any,
    ref: str,
    target_page: str = "",
) -> list[Any]:
    """返回与 ``target_page`` 属于同一块板（或同原理图）的同位号真实器件列表。"""
    proj = getattr(ir, "project", None)
    page_board: dict[str, str] = {}
    page_sch: dict[str, str] = {}
    if proj is not None:
        for pg in getattr(proj, "pages", ()) or ():
            page_board[pg.key] = str(getattr(pg, "board", "") or "")
            page_sch[pg.key] = str(getattr(pg, "schematic", "") or "")
    target_board = page_board.get(target_page, "")
    target_sch = page_sch.get(target_page, "") or (
        target_page.split("/", 1)[0] if "/" in target_page else ""
    )
    out: list[Any] = []
    for p in getattr(ir, "real_parts", ()) or ():
        if p.ref != ref:
            continue
        if target_page:
            pb = page_board.get(p.page, "")
            ps = page_sch.get(p.page, "") or (p.page.split("/", 1)[0] if "/" in p.page else "")
            if target_board and pb:
                if pb != target_board:
                    continue
            elif target_sch and ps and ps != target_sch:
                continue
        out.append(p)
    return out


def shared_unique_id_for_ref(
    ir: Any,
    ref: str,
    target_page: str = "",
) -> str:
    """查找同板上同位号已有单元的 Unique ID（用于跨页多单元绑定同一物理封装）。"""
    for p in same_board_parts_by_ref(ir, ref, target_page=target_page):
        uid = str((p.properties or {}).get("Unique ID") or "").strip()
        if uid:
            return uid
    return ""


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
