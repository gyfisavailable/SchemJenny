"""L0 结构层检查规则

设计约束：**零误报**。每条规则都要能回答"一块正常工作的板子会不会合法地出现这种情况？"
如果会，就只能给 warning 或 info，绝不能给 error。

实测得到的两个取舍：
  * **不做「封装缺失」检查**：真实文件里 `Footprint` 属性的值恒为 `None`
    （封装信息挂在 DEVICE 子文档里，实例属性上取不到），按它判定会 42/42 全误报。
  * **不做「值为空」检查**：连接器、测试点、图框的 value 本来就可能是空或非电气量。

严重度分级：
  error   一定是错的（悬空、假连接、网名冲突、位号问题、孤立器件）
  warning 大概率要看一下（NC 脚被连、单端网）
  info    建议改进（无名悬空导线、自动网名）
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable

from ..conn import Netlist
from ..ir import Part, Pin, SchematicIR, Wire

# 近失判定阈值：≤5 单位 = 50 mil 视为"看着连了其实没连"
NEAR_MISS_LIMIT = 5.0
# 共线判定容差（单位=10mil）
COLLINEAR_EPS = 0.5

POWER_HINTS = ("+", "VCC", "VDD", "VBUS", "VIN", "VOUT", "3V3", "5V", "12V", "VBAT", "VREF")
GROUND_HINTS = ("GND", "AGND", "DGND", "PGND", "EARTH", "VSS")

SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}


@dataclass
class Issue:
    rule: str
    severity: str
    page: str
    message: str
    fix: str = ""
    subject: dict[str, Any] = field(default_factory=dict)
    location: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "severity": self.severity,
            "page": self.page,
            "subject": self.subject,
            "location": self.location,
            "evidence": self.evidence,
            "message": self.message,
            "fix": self.fix,
        }


# ---------------------------------------------------------------------------
# 几何工具
# ---------------------------------------------------------------------------

def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _dist_point_segment(
    p: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> tuple[float, float]:
    """点到线段的最短距离，以及该点在参数轴上的位置 t（0=起点, 1=终点）。"""
    dx, dy = b[0] - a[0], b[1] - a[1]
    seg2 = dx * dx + dy * dy
    if seg2 == 0:
        return _dist(p, a), 0.0
    t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / seg2
    tc = max(0.0, min(1.0, t))
    proj = (a[0] + tc * dx, a[1] + tc * dy)
    return _dist(p, proj), t


def _is_power(name: str) -> bool:
    up = (name or "").upper()
    return any(h in up for h in POWER_HINTS)


def _is_ground(name: str) -> bool:
    up = (name or "").upper()
    return any(h in up for h in GROUND_HINTS)


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def run_l0(ir: SchematicIR, netlist: Netlist) -> list[Issue]:
    issues: list[Issue] = []
    issues += _check_pin_geometry(ir, netlist)
    issues += _check_nc_connected(ir, netlist)
    issues += _check_net_conflicts(netlist)
    issues += _check_single_pin_nets(netlist)
    issues += _check_orphan_parts(ir, netlist)
    issues += _check_designators(ir)
    issues += _check_dangling_wires(ir)
    issues += _check_residues(ir)
    issues += _check_unnamed_nets(netlist)
    issues.sort(key=lambda i: (SEVERITY_ORDER.get(i.severity, 9), i.page, i.rule))
    return issues


def _check_residues(ir: SchematicIR) -> list[Issue]:
    """记录层残留：删器件/删线后留下的无主子记录（IR 看不到，EDA 会显示）。

    典型是针脚级 ATTR（``parentId == "<comp>-<pin>"`` 的 Pin Name / Pin Number /
    NO_CONNECT X 标记）与 ``lineGroup`` 指向已删 WIRE 的 LINE。它们不影响网表，
    所以 L0 原有规则查不到，只能在 I/O 层（页面 state）里查。
    """
    issues: list[Issue] = []
    project = getattr(ir, "project", None)
    if project is None:
        return issues
    try:
        from ..residue import orphan_records
    except Exception:          # pragma: no cover
        return issues
    for page in project.pages:
        try:
            recs = orphan_records(project, page.key)
        except Exception:      # 单页解析异常不打断整个体检
            continue
        if not recs:
            continue
        issues.append(Issue(
            rule="L0.RESIDUE",
            severity="warning",
            page=page.key,
            message=(f"页内有 {len(recs)} 条无主记录（删器件/删线残留的针脚属性、"
                     "NO_CONNECT X 标记、LINE 等；IR 看不到但 EDA 会显示）"),
            fix="清理无主记录（schir.residue.clean_orphans）或修正删除流程",
            subject={"kind": "residue", "page": page.key, "count": len(recs)},
            evidence={"records": [list(r) for r in recs[:40]]},
        ))
    return issues


# ---------------------------------------------------------------------------
# 1) 引脚几何：引脚落在导线中段 / 近失 / 悬空
# ---------------------------------------------------------------------------

def _check_pin_geometry(ir: SchematicIR, netlist: Netlist) -> list[Issue]:
    """四类"看着连了其实没连"，按严重程度从高到低判定：

    * PIN_ON_SEGMENT  引脚落在导线**中段**——EDA 规则里导线穿过连接点不算连通
    * NEAR_MISS       引脚离导线端点很近但没对上（典型 10 mil）
    * FLOATING_PIN    引脚周围什么都没有，或**只连到一段死路导线**

    ⚠️ 最后一条容易漏：引脚搭在一根"另一端什么都没接"的导线上时，
    几何上它是"被触及"的，但整个连通分量里只有它自己 —— 电气上完全孤立。
    只看"有没有被触及"会漏掉这种。
    """
    issues: list[Issue] = []
    # 完全没被触及的
    isolated = set(netlist.floating) - set(netlist.floating_nc)
    # 只和自己成一个组（无名、且组里只有 1 个引脚）—— 同样是孤立
    for group in netlist.unnamed:
        if len(group) == 1:
            label = group[0]
            if label not in netlist.floating_nc:
                isolated.add(label)
    if not isolated:
        return issues

    segs_by_page: dict[str, list[tuple[tuple[float, float], tuple[float, float], Wire]]] = {}
    for w in ir.wires:
        bucket = segs_by_page.setdefault(w.page, [])
        for a, b in w.segments:
            bucket.append((a, b, w))

    for part in ir.parts:
        if not part.is_real:
            continue
        segs = segs_by_page.get(part.page, [])
        for pin in part.pins:
            label = f"{part.ref}-{pin.number}"
            if label not in isolated:
                continue
            p = (pin.x, pin.y)
            subject = {
                "kind": "pin",
                "ref": part.ref,
                "pin": pin.number,
                "pinName": pin.name,
                "partId": part.primitive_id,
            }

            # --- 引脚落在某段中段 ---
            on_seg = None
            for a, b, w in segs:
                if not (min(a[0], b[0]) - 1 <= p[0] <= max(a[0], b[0]) + 1
                        and min(a[1], b[1]) - 1 <= p[1] <= max(a[1], b[1]) + 1):
                    continue
                d, t = _dist_point_segment(p, a, b)
                if d <= COLLINEAR_EPS and 0.01 < t < 0.99:
                    on_seg = (a, b, w, d, t)
                    break
            if on_seg:
                a, b, w, d, t = on_seg
                issues.append(
                    Issue(
                        rule="L0.PIN_ON_SEGMENT",
                        severity="error",
                        page=part.page,
                        message=(
                            f"引脚 {part.ref}.{pin.number}（{pin.name}）落在导线 {w.id[:8]} 的中段，"
                            f"EDA 规则中导线从连接点穿过**不算连通**"
                        ),
                        fix=f"在该点打断导线，使 ({pin.x},{pin.y}) 成为线段端点",
                        subject=subject,
                        location={"primitiveId": pin.primitive_id, "xy": [pin.x, pin.y]},
                        evidence={
                            "wireId": w.id,
                            "segment": [[a[0], a[1]], [b[0], b[1]]],
                            "offsetOnSegment": round(t, 3),
                        },
                    )
                )
                continue

            # --- 近失：离最近导线端点很近但没对上 ---
            best_pt = None
            best_d = float("inf")
            for a, b, w in segs:
                for v in (a, b):
                    dd = _dist(p, v)
                    if dd < best_d:
                        best_d, best_pt = dd, v
            if best_pt is not None and 0 < best_d <= NEAR_MISS_LIMIT:
                issues.append(
                    Issue(
                        rule="L0.NEAR_MISS",
                        severity="error",
                        page=part.page,
                        message=(
                            f"引脚 {part.ref}.{pin.number}（{pin.name}）与最近导线端点相距 "
                            f"{best_d * 10:.0f} mil，电气上未连接"
                        ),
                        fix=f"将导线端点对齐到 ({pin.x},{pin.y})",
                        subject=subject,
                        location={"primitiveId": pin.primitive_id, "xy": [pin.x, pin.y]},
                        evidence={
                            "nearest": [best_pt[0], best_pt[1]],
                            "distance": round(best_d, 2),
                            "unit": "10mil",
                        },
                    )
                )
                continue

            # --- 完全悬空 / 只连死路导线 ---
            touched = best_pt is not None and best_d <= COLLINEAR_EPS
            issues.append(
                Issue(
                    rule="L0.FLOATING_PIN",
                    severity="error",
                    page=part.page,
                    message=(
                        f"引脚 {part.ref}.{pin.number}（{pin.name}）只连到一段死路导线，"
                        f"电气上仍然孤立"
                        if touched else
                        f"引脚 {part.ref}.{pin.number}（{pin.name}）没有连接任何导线"
                    ),
                    fix="补连线，或标记 No-Connect",
                    subject=subject,
                    location={"primitiveId": pin.primitive_id, "xy": [pin.x, pin.y]},
                    evidence={
                        "touchedDeadEndWire": touched,
                        "nearestDistance": None if best_pt is None else round(best_d, 2),
                    },
                )
            )
    return issues


# ---------------------------------------------------------------------------
# 2) NC 脚被连接
# ---------------------------------------------------------------------------

def _check_nc_connected(ir: SchematicIR, netlist: Netlist) -> list[Issue]:
    """NC 脚**悬空是正常的**，被连了线才是问题——所以这里要反过来查。"""
    floating = set(netlist.floating)
    issues: list[Issue] = []
    for part in ir.parts:
        if not part.is_real:
            continue
        for pin in part.pins:
            if not pin.is_nc_name:
                continue
            label = f"{part.ref}-{pin.number}"
            if label in floating:
                continue
            issues.append(
                Issue(
                    rule="L0.NC_CONNECTED",
                    severity="warning",
                    page=part.page,
                    message=f"引脚 {part.ref}.{pin.number} 标为 NC 却接了线，请确认是否误接",
                    fix="断开该引脚，或把引脚名改为实际功能名",
                    subject={"kind": "pin", "ref": part.ref, "pin": pin.number,
                             "pinName": pin.name, "partId": part.primitive_id},
                    location={"primitiveId": pin.primitive_id, "xy": [pin.x, pin.y]},
                    evidence={"net": next((n for n, pins in netlist.nets.items() if label in pins), None)},
                )
            )
    return issues


# ---------------------------------------------------------------------------
# 3) 网名冲突 / 电源地短接
# ---------------------------------------------------------------------------

def _check_net_conflicts(netlist: Netlist) -> list[Issue]:
    issues: list[Issue] = []
    for names, pins in netlist.conflicts.items():
        parts = names.split("/")
        is_short = any(_is_power(n) for n in parts) and any(_is_ground(n) for n in parts)
        rule = "L0.POWER_SHORT" if is_short else "L0.NET_CONFLICT"
        issues.append(
            Issue(
                rule=rule,
                severity="error",
                page="",
                message=(
                    f"{'电源与地短接' if is_short else '同一连通分量上出现多个网名'}："
                    f"{names}（涉及 {len(pins)} 个引脚）"
                ),
                fix="检查是否有导线误接 / 网名误标，必要时拆开连接",
                subject={"kind": "net", "names": parts, "pins": pins[:20]},
                location={},
                evidence={"pinCount": len(pins), "netNames": parts},
            )
        )
    return issues


# ---------------------------------------------------------------------------
# 4) 单端网
# ---------------------------------------------------------------------------

def _check_single_pin_nets(netlist: Netlist) -> list[Issue]:
    """只有一个引脚的"有名网络"——多半是漏连，但也可能是测试点，所以只给 warning。"""
    issues: list[Issue] = []
    for name, pins in netlist.nets.items():
        if len(pins) == 1:
            issues.append(
                Issue(
                    rule="L0.SINGLE_PIN_NET",
                    severity="warning",
                    page="",
                    message=f"网络 {name} 只有 1 个引脚（{pins[0]}），疑似漏连",
                    fix="补全该网络的其余连接，或确认它是有意的测试点",
                    subject={"kind": "net", "names": [name], "pins": pins},
                    location={},
                    evidence={"pinCount": 1},
                )
            )
    return issues


# ---------------------------------------------------------------------------
# 5) 孤立器件
# ---------------------------------------------------------------------------

def _check_orphan_parts(ir: SchematicIR, netlist: Netlist) -> list[Issue]:
    floating = set(netlist.floating)
    issues: list[Issue] = []
    for part in ir.parts:
        if not part.is_real or not part.pins:
            continue
        labels = [f"{part.ref}-{p.number}" for p in part.pins]
        if all(lb in floating for lb in labels):
            issues.append(
                Issue(
                    rule="L0.ORPHAN_PART",
                    severity="error",
                    page=part.page,
                    message=f"器件 {part.ref}（{part.value}）的 {len(labels)} 个引脚全部悬空",
                    fix="检查是否漏连线，或该器件是否为多余的复制残留",
                    subject={"kind": "part", "ref": part.ref, "value": part.value,
                             "partId": part.primitive_id},
                    location={"primitiveId": part.primitive_id, "xy": [part.x, part.y]},
                    evidence={"pinCount": len(labels)},
                )
            )
    return issues


# ---------------------------------------------------------------------------
# 6) 位号
# ---------------------------------------------------------------------------

def _is_multipart_chip(parts: list[Part]) -> bool:
    """同一位号的多个器件是否为**同一颗芯片的多个符号单元**。

    判据（与 ``chipcheck`` 的一致性检查一致）：
    * Device 或 Manufacturer Part 一致（有值且唯一）；
    * 各单元引脚号互不重叠（同一物理引脚不应出现在两个单元里）。

    ZYNQ 这类大器件会拆成 ``XC7Z010-1CLG400C.1/.2/…`` 或 ``BANK500``/``BANK501``
    等单元、位号相同（都叫 U7）——这不算重复位号。
    """
    if len(parts) < 2:
        return False
    devices = {(p.properties or {}).get("Device") for p in parts} - {None, ""}
    mparts = {(p.properties or {}).get("Manufacturer Part") for p in parts} - {None, ""}
    if len(devices) > 1 or len(mparts) > 1:
        return False
    if not devices and not mparts:
        return False
    seen: set[str] = set()
    for p in parts:
        for pin in p.pins:
            if pin.number in seen:
                return False
            seen.add(pin.number)
    return True


def _check_designators(ir: SchematicIR) -> list[Issue]:
    issues: list[Issue] = []
    seen: dict[str, list[Part]] = {}
    for part in ir.parts:
        if not part.is_real:
            continue
        ref = (part.ref or "").strip()
        if not ref or "?" in ref:
            issues.append(
                Issue(
                    rule="L0.NO_DESIGNATOR",
                    severity="error",
                    page=part.page,
                    message=f"器件（{part.value or part.part_id}）位号未赋值：{ref or '<空>'}",
                    fix="在 EDA 里重新编号（设计 → 标注）",
                    subject={"kind": "part", "ref": ref, "value": part.value,
                             "partId": part.primitive_id},
                    location={"primitiveId": part.primitive_id, "xy": [part.x, part.y]},
                    evidence={"designator": ref},
                )
            )
            continue
        seen.setdefault(ref, []).append(part)

    for ref, parts in seen.items():
        if len(parts) > 1:
            if _is_multipart_chip(parts):
                # 同一位号的多个符号单元 = 同一颗多单元芯片（如 ZYNQ 的 6 个 bank 单元），
                # Device/Manufacturer Part 一致且引脚号不重叠 —— 不算重复位号。
                continue
            issues.append(
                Issue(
                    rule="L0.DUP_DESIGNATOR",
                    severity="error",
                    page=parts[0].page,
                    message=f"位号 {ref} 被 {len(parts)} 个器件重复使用",
                    fix="重新编号，保证位号唯一",
                    subject={"kind": "part", "ref": ref,
                             "partIds": [p.primitive_id for p in parts]},
                    location={"primitiveId": parts[0].primitive_id,
                              "xy": [parts[0].x, parts[0].y]},
                    evidence={"count": len(parts),
                              "positions": [[p.x, p.y] for p in parts]},
                )
            )
    return issues


# ---------------------------------------------------------------------------
# 7) 无名悬空导线
# ---------------------------------------------------------------------------

def _check_dangling_wires(ir: SchematicIR) -> list[Issue]:
    """端点**在全局连通图上**不接任何对象、且整根导线没有网名 —— 纯残留。

    注意不能只看导线自身的度数：一根导线的端点可能落在引脚上、或与另一根导线
    共享坐标，那就不算悬空。有网名的短线是合法的"网名 stub"（靠同名全局并网），
    也不能报。
    """
    # 每个坐标上的"对象数"（引脚 + 导线顶点），按页隔离
    occupancy: dict[tuple[str, float, float], int] = {}
    for w in ir.wires:
        for pt in w.vertices:
            key = (w.page, pt[0], pt[1])
            occupancy[key] = occupancy.get(key, 0) + 1
    for part in ir.parts:
        for pin in part.pins:
            key = (part.page, pin.x, pin.y)
            occupancy[key] = occupancy.get(key, 0) + 1

    issues: list[Issue] = []
    for w in ir.wires:
        if w.net or not w.segments:
            continue
        degree: dict[tuple[float, float], int] = {}
        for a, b in w.segments:
            degree[a] = degree.get(a, 0) + 1
            degree[b] = degree.get(b, 0) + 1
        loose = [
            pt for pt, d in degree.items()
            if d == 1 and occupancy.get((w.page, pt[0], pt[1]), 0) <= 1
        ]
        if not loose:
            continue
        issues.append(
            Issue(
                rule="L0.DANGLING_WIRE",
                severity="info",
                page=w.page,
                message=f"导线 {w.id[:8]} 没有网名，且有 {len(loose)} 个端点未连接任何对象",
                fix="删除该导线，或补上连接 / 网名",
                subject={"kind": "wire", "wireId": w.id},
                location={"primitiveId": w.id, "xy": [loose[0][0], loose[0][1]]},
                evidence={"looseEnds": [[p[0], p[1]] for p in loose]},
            )
        )
    return issues


# ---------------------------------------------------------------------------
# 8) 无名网络
# ---------------------------------------------------------------------------

def _check_unnamed_nets(netlist: Netlist) -> list[Issue]:
    """有引脚但完全没有网名的网络。

    为什么不用"自动网名（$1N30）"判定：自动网名只存在于 EDA **导出的网表**里，
    我们直接从文件解析时看到的是"没有网名"。所以按无名网络报才是有意义的。
    """
    groups = [g for g in netlist.unnamed if len(g) >= 2]
    if not groups:
        return []
    sample = ["、".join(g[:4]) for g in groups[:3]]
    return [
        Issue(
            rule="L0.UNNAMED_NET",
            severity="info",
            page="",
            message=f"有 {len(groups)} 条网络没有网名，可读性与可维护性较差",
            fix="为关键网络补上网名（如 I2C_SCL、VREF）",
            subject={"kind": "net", "count": len(groups)},
            location={},
            evidence={"count": len(groups), "sample": sample},
        )
    ]
