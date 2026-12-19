"""网表/器件差量（delta）——「改完之后证明只改了该改的」的地基。

任何一次"修改已有原理图"的写入，都应该能回答：

* 哪些器件被改了值 / 被换了封装 / 被移动了；
* 哪些网络成员变了 / 网名变了；
* 其余部分**逐条一致**。

本模块只做比较，不做写入：

    before = take(project, page)
    ... 执行修改 ...
    after = take(project, page)
    d = diff(before, after)
    problems = check_expect(d, spec.get("expect") or {})

比较分两层：

* **连接性**（名字无关）：网络成员集合的集合。改名不算连接变化；
* **命名**：同成员集合的网，名字是否变了。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import build_ir
from .conn import solve


@dataclass(frozen=True)
class PartSnap:
    ref: str
    value: str
    x: float
    y: float
    rotation: float
    mirror: bool
    footprint: str = ""


@dataclass
class Snapshot:
    page: str
    parts: dict[str, PartSnap] = field(default_factory=dict)
    nets: dict[str, frozenset[str]] = field(default_factory=dict)
    anon: list[frozenset[str]] = field(default_factory=list)


def take(project, page: str) -> Snapshot:
    """拍一张当前状态的快照（只取该页的器件与含该页引脚的网）。"""
    ir = build_ir(project)
    nl = solve(ir)

    parts: dict[str, PartSnap] = {}
    for c in ir.parts:
        if c.page != page or not c.is_real:
            continue
        parts[c.ref] = PartSnap(
            ref=c.ref,
            value=str(c.value or ""),
            x=round(float(c.x), 2),
            y=round(float(c.y), 2),
            rotation=float(c.rotation or 0.0),
            mirror=bool(c.mirror),
            footprint=str((c.properties or {}).get("Footprint") or ""),
        )

    refs = set(parts)

    def _in(pin: str) -> bool:
        return pin.split("-", 1)[0] in refs

    nets: dict[str, frozenset[str]] = {}
    for name, pins in nl.nets.items():
        keep = frozenset(p for p in pins if _in(p))
        if keep:
            nets[name] = keep

    anon: list[frozenset[str]] = []
    for group in nl.unnamed:
        keep = frozenset(p for p in group if _in(p))
        if len(keep) >= 2:
            anon.append(keep)

    return Snapshot(page=page, parts=parts, nets=nets, anon=sorted(anon, key=len))


@dataclass
class Delta:
    parts_added: list[str] = field(default_factory=list)
    parts_removed: list[str] = field(default_factory=list)
    value_changed: dict[str, tuple[str, str]] = field(default_factory=dict)
    footprint_changed: dict[str, tuple[str, str]] = field(default_factory=dict)
    moved: dict[str, str] = field(default_factory=dict)
    nets_added: dict[str, frozenset[str]] = field(default_factory=dict)
    nets_removed: dict[str, frozenset[str]] = field(default_factory=dict)
    nets_changed: dict[str, tuple[frozenset[str], frozenset[str]]] = field(default_factory=dict)
    nets_renamed: dict[str, str] = field(default_factory=dict)
    unchanged_nets: int = 0

    @property
    def connectivity_changed(self) -> bool:
        return bool(self.nets_added or self.nets_removed or self.nets_changed)

    @property
    def empty(self) -> bool:
        return not (self.parts_added or self.parts_removed or self.value_changed
                    or self.footprint_changed or self.moved or self.nets_added
                    or self.nets_removed or self.nets_changed or self.nets_renamed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "parts_added": self.parts_added,
            "parts_removed": self.parts_removed,
            "value_changed": self.value_changed,
            "footprint_changed": self.footprint_changed,
            "moved": self.moved,
            "nets_added": {k: sorted(v) for k, v in self.nets_added.items()},
            "nets_removed": {k: sorted(v) for k, v in self.nets_removed.items()},
            "nets_changed": {k: [sorted(a), sorted(b)]
                             for k, (a, b) in self.nets_changed.items()},
            "nets_renamed": self.nets_renamed,
            "unchanged_nets": self.unchanged_nets,
        }

    def summary(self) -> list[str]:
        out: list[str] = []
        if self.parts_added:
            out.append(f"新增器件：{', '.join(self.parts_added)}")
        if self.parts_removed:
            out.append(f"删除器件：{', '.join(self.parts_removed)}")
        for ref, (a, b) in self.value_changed.items():
            out.append(f"值：{ref}  {a} → {b}")
        for ref, (a, b) in self.footprint_changed.items():
            out.append(f"封装：{ref}  {a} → {b}")
        for ref, desc in self.moved.items():
            out.append(f"移动：{ref}  {desc}")
        for name, pins in self.nets_added.items():
            out.append(f"新增网：{name}  {sorted(pins)}")
        for name, pins in self.nets_removed.items():
            out.append(f"删除网：{name}  {sorted(pins)}")
        for name, (a, b) in self.nets_changed.items():
            out.append(f"网成员：{name}  {sorted(a)} → {sorted(b)}")
        for a, b in self.nets_renamed.items():
            out.append(f"网改名：{a} → {b}")
        if not out:
            out.append("无变化")
        out.append(f"未变化的网：{self.unchanged_nets} 条")
        return out


def diff(before: Snapshot, after: Snapshot) -> Delta:
    d = Delta()

    b_refs, a_refs = set(before.parts), set(after.parts)
    d.parts_added = sorted(a_refs - b_refs)
    d.parts_removed = sorted(b_refs - a_refs)

    for ref in sorted(b_refs & a_refs):
        b, a = before.parts[ref], after.parts[ref]
        if b.value != a.value:
            d.value_changed[ref] = (b.value, a.value)
        if b.footprint != a.footprint:
            d.footprint_changed[ref] = (b.footprint, a.footprint)
        parts = []
        if (b.x, b.y) != (a.x, a.y):
            parts.append(f"({b.x:g},{b.y:g}) → ({a.x:g},{a.y:g})")
        if b.rotation != a.rotation:
            parts.append(f"rot {b.rotation:g} → {a.rotation:g}")
        if b.mirror != a.mirror:
            parts.append(f"mirror {b.mirror} → {a.mirror}")
        if parts:
            d.moved[ref] = "; ".join(parts)

    # 网：先按网名对齐，再把"删一个 + 加一个但成员完全相同"识别成改名
    b_names, a_names = set(before.nets), set(after.nets)
    for name in sorted(b_names | a_names):
        if name in b_names and name in a_names:
            if before.nets[name] != after.nets[name]:
                d.nets_changed[name] = (before.nets[name], after.nets[name])
            else:
                d.unchanged_nets += 1
        elif name in b_names:
            d.nets_removed[name] = before.nets[name]
        else:
            d.nets_added[name] = after.nets[name]

    # 改名识别：成员集合一致、名字不同
    for old in list(d.nets_removed):
        pins = d.nets_removed[old]
        for new, apins in list(d.nets_added.items()):
            if apins == pins:
                d.nets_renamed[old] = new
                d.nets_removed.pop(old)
                d.nets_added.pop(new)
                break

    return d


def check_expect(d: Delta, expect: dict[str, Any],
                 after: "Snapshot | None" = None) -> list[str]:
    """按 ``expect`` 契约校验差量，返回问题列表（空 = 通过）。

    ``after`` 给出改后快照时，额外支持 ``final_nets``——直接比对某条网的
    最终成员（比"差量里是否出现某条记录"更适合断脚/改接这类操作）。
    """
    problems: list[str] = []

    if "final_nets" in expect:
        if after is None:
            problems.append("expect.final_nets 需要改后快照")
        else:
            for name, pins in (expect["final_nets"] or {}).items():
                got = sorted(after.nets.get(name, []))
                want = sorted(str(x) for x in pins)
                if got != want:
                    problems.append(
                        f"网 {name} 的最终成员应为 {want}，实际 {got}")

    if "net_contains" in expect:
        if after is None:
            problems.append("expect.net_contains 需要改后快照")
        else:
            for name, pins in (expect["net_contains"] or {}).items():
                got = set(after.nets.get(name, []))
                missing = [str(p) for p in pins if str(p) not in got]
                if missing:
                    problems.append(
                        f"网 {name} 应包含 {missing}，实际 {sorted(got)}")

    if "floating" in expect:
        if after is None:
            problems.append("expect.floating 需要改后快照")
        else:
            used: dict[str, str] = {}
            for name, pins in after.nets.items():
                for p in pins:
                    used.setdefault(p, name)
            for group in after.anon:
                for p in group:
                    used.setdefault(p, "<无名网>")
            for pin in (expect["floating"] or []):
                if str(pin) in used:
                    problems.append(
                        f"{pin} 应为悬空，但仍连在 {used[str(pin)]} 中")

    if "parts_added" in expect:
        want = sorted(str(x) for x in (expect["parts_added"] or []))
        if sorted(d.parts_added) != want:
            problems.append(
                f"新增器件应为 {want}，实际 {sorted(d.parts_added)}")

    if "parts_removed" in expect:
        want = sorted(str(x) for x in (expect["parts_removed"] or []))
        if sorted(d.parts_removed) != want:
            problems.append(
                f"删除器件应为 {want}，实际 {sorted(d.parts_removed)}")

    if "values" in expect:
        want = {str(k): str(v) for k, v in expect["values"].items()}
        got = {ref: new for ref, (_old, new) in d.value_changed.items()}
        for ref, val in want.items():
            if ref not in got:
                problems.append(f"期望 {ref} 的值改为 {val}，但没有变化")
            elif got[ref] != val:
                problems.append(f"{ref} 的值应为 {val}，实际变到 {got[ref]}")
        extra = sorted(set(got) - set(want))
        if extra:
            problems.append(f"意外的值变化：{', '.join(extra)}")

    if "footprints" in expect:
        want = {str(k): str(v) for k, v in expect["footprints"].items()}
        got = {ref: new for ref, (_old, new) in d.footprint_changed.items()}
        for ref, val in want.items():
            if got.get(ref) != val:
                problems.append(f"{ref} 的封装应改为 {val}，实际 {got.get(ref)!r}")
        extra = sorted(set(got) - set(want))
        if extra:
            problems.append(f"意外的封装变化：{', '.join(extra)}")

    if "nets_renamed" in expect:
        want = {str(k): str(v) for k, v in expect["nets_renamed"].items()}
        for old, new in want.items():
            if d.nets_renamed.get(old) != new:
                problems.append(f"期望网 {old} 改名为 {new}，实际 {d.nets_renamed.get(old)!r}")
        extra = sorted(set(d.nets_renamed) - set(want))
        if extra:
            problems.append(f"意外的网改名：{', '.join(extra)}")

    if expect.get("connectivity_unchanged"):
        for name, pins in d.nets_added.items():
            problems.append(f"出现了新网 {name}：{sorted(pins)}")
        for name, pins in d.nets_removed.items():
            problems.append(f"网 {name} 消失了：{sorted(pins)}")
        for name, (a, b) in d.nets_changed.items():
            problems.append(f"网 {name} 成员变了：{sorted(a)} → {sorted(b)}")

    if expect.get("geometry_unchanged"):
        if d.parts_added:
            problems.append(f"出现了新器件：{', '.join(d.parts_added)}")
        if d.parts_removed:
            problems.append(f"器件被删除：{', '.join(d.parts_removed)}")
        for ref, desc in d.moved.items():
            problems.append(f"器件被移动：{ref}  {desc}")

    return problems
