"""L2 器件契约层规则（知识卡驱动）

与 L1 的区别：L1 用**通用电气常识**判断（去耦、上拉、限流），
L2 用**这颗芯片自己的要求**判断（SHDN 必须拉低、BOOT0 必须下拉）。

L2 的所有判据都来自知识卡，不来自启发式。所以：

* 卡片已复核（`reviewed: true` + `confidence: high`）→ 结论给 **error**
* 卡片是草稿（未复核 / 低置信）→ 结论降级为 **warning / info**

**卡片可信度直接决定结论严重度**——这样既能让确定的问题硬起来，
又不会因为一张没填好的草稿把整块板子判死。
"""

from __future__ import annotations

from typing import Any, Iterable

from ..cards import DeviceCard, match_card
from ..conn import Netlist
from ..ir import Part, SchematicIR
from ..semantics import net_kind, parse_value
from .l0 import SEVERITY_ORDER, Issue
from .l1 import _Ctx, _build_ctx, _dc_level


def _part_number(part: Part) -> str:
    """取器件的料号：优先 Manufacturer Part，其次 value。"""
    for key in ("Manufacturer Part", "Supplier Part"):
        val = part.prop(key)
        if val and not val.startswith("={"):
            return val
    return part.value or ""


def _card_for(part: Part, cards: Iterable[DeviceCard]) -> DeviceCard | None:
    for number in (_part_number(part), part.value):
        if not number:
            continue
        for card in cards:
            if match_card(card, number):
                return card
    return None


def _find_pin(part: Part, pin_name: str):
    up = (pin_name or "").upper()
    for pin in part.pins:
        if (pin.name or "").upper() == up:
            return pin
    return None


def _net_of_pin(ctx: _Ctx, part: Part, pin) -> str | None:
    return ctx.nets_of(part).get(pin.number)


def _res_ohm(ctx: _Ctx, part: Part) -> float | None:
    """取电阻阻值（只认已填写的值，不从料号猜）。"""
    sem = ctx.sem.get(part.ref or part.primitive_id)
    if sem and sem.value.ok and sem.value.kind == "resistance":
        return sem.value.si
    return None


def _same_resistor(a: Part, b: Part) -> bool:
    """两个电阻是不是同一料号 —— 同料号即等值。

    很多工程只填料号不填值（`0402WGF1001TCE`），这时仍能判出等值分压，
    比直接放弃更有用。
    """
    mpn = a.prop("Manufacturer Part")
    return bool(mpn) and mpn == b.prop("Manufacturer Part")


def _dc_ratio(ctx: _Ctx, part: Part, pin) -> float | None:
    """推断引脚相对电源电压的比例（0..1）。用于判定分压落在哪一档。"""
    net = ctx.nets_of(part).get(pin.number)
    if not net:
        return None
    kind = net_kind(net)
    if kind == "power":
        return 1.0
    if kind == "ground":
        return 0.0

    bridges = ctx.resistors_bridging(net)
    up = [r for r, other in bridges if net_kind(other) == "power"]
    down = [r for r, other in bridges if net_kind(other) == "ground"]
    if up and down:
        ru, rd = up[0], down[0]
        vu, vd = _res_ohm(ctx, ru), _res_ohm(ctx, rd)
        if vu and vd:
            return vd / (vu + vd)
        if _same_resistor(ru, rd):
            return 0.5
        return None
    if up:
        return 1.0
    if down:
        return 0.0
    return None


def _check_level_ratio(ctx: _Ctx, part: Part, card: DeviceCard, req: dict) -> list[Issue]:
    """引脚必须落在若干合法电平档之一（例如 MODE 只允许 GND / 1/3VDD / 2/3VDD / VDD）。

    这是手册里很常见的一类约束：**中间值是未定义区**，分压取错就会掉进去。
    """
    pin = _find_pin(part, str(req.get("pin")))
    allowed = req.get("allowed")
    if pin is None or not isinstance(allowed, list) or not allowed:
        return []
    ratio = _dc_ratio(ctx, part, pin)
    if ratio is None:
        return []
    tol = float(req.get("tolerance") or 0.08)
    if any(abs(ratio - float(a)) <= tol for a in allowed):
        return []
    allowed_text = " / ".join(f"{float(a):g}VDD" for a in allowed)
    return [
        Issue(
            rule="L2.LEVEL_RATIO",
            severity=card.severity_for(req),
            page=part.page,
            message=(
                f"{part.ref}.{pin.number}（{pin.name}）被分压到 {ratio:.2f}VDD，"
                f"但 {card.part} 只允许 {allowed_text}"
            ),
            fix=req.get("why") or f"把 {pin.name} 改接到允许的电平档之一",
            subject={"kind": "pin", "ref": part.ref, "pin": pin.number,
                     "pinName": pin.name, "card": card.part},
            location={"primitiveId": pin.primitive_id, "xy": [pin.x, pin.y]},
            evidence={"net": ctx.nets_of(part).get(pin.number), "ratio": round(ratio, 3),
                      "allowed": allowed, "card": card.path or card.part},
        )
    ]


def _cap_between(
    ctx: _Ctx, net: str, other_net: str | None, min_si: float
) -> tuple[list[Part], list[Part]]:
    """找 net 上容值达标、且另一端接到 other_net（或地）的电容。

    返回 ``(达标电容, 容值未知的电容)``。

    为什么要把"容值未知"单独拿出来：工程里常见**值没填、只填了料号**的电容。
    这时电容确实存在、接法也对，只是没法核对容值 —— 应当报"无法确认"，
    而不是报"缺少电容"（那是误报）。
    """
    qualified: list[Part] = []
    unknown: list[Part] = []
    for candidate in ctx.parts_on(net):
        if ctx.kind_of(candidate) != "capacitor":
            continue
        nets = set(ctx.nets_of(candidate).values())
        if other_net is not None:
            if other_net not in nets:
                continue
        elif not any(n != net and net_kind(n) == "ground" for n in nets):
            continue
        sem = ctx.sem.get(candidate.ref or candidate.primitive_id)
        if not sem or not sem.value.ok:
            unknown.append(candidate)
            continue
        if (sem.value.si or 0) >= min_si:
            qualified.append(candidate)
    return qualified, unknown


# ---------------------------------------------------------------------------

def _check_control_level(ctx: _Ctx, part: Part, card: DeviceCard, req: dict) -> list[Issue]:
    pin = _find_pin(part, str(req.get("pin")))
    expect = str(req.get("expect") or "").lower()
    if pin is None or expect not in ("low", "high"):
        return []
    level = _dc_level(ctx, part, pin)
    if level in ("unknown", "divider", "driven"):
        return []
    if level == expect:
        return []
    net = _net_of_pin(ctx, part, pin) or ""
    return [
        Issue(
            rule="L2.CONTROL_LEVEL",
            severity=card.severity_for(req),
            page=part.page,
            message=(
                f"{part.ref}.{pin.number}（{pin.name}）被固定在{'高' if level == 'high' else '低'}电平，"
                f"但 {card.part} 要求为{'高' if expect == 'high' else '低'}"
            ),
            fix=req.get("why") or f"按手册把 {pin.name} 改接到{'电源' if expect == 'high' else '地'}",
            subject={"kind": "pin", "ref": part.ref, "pin": pin.number,
                     "pinName": pin.name, "card": card.part},
            location={"primitiveId": pin.primitive_id, "xy": [pin.x, pin.y]},
            evidence={"net": net, "level": level, "expect": expect,
                      "card": card.path or card.part, "reviewed": card.reviewed},
        )
    ]


def _check_pull(ctx: _Ctx, part: Part, card: DeviceCard, req: dict) -> list[Issue]:
    pin = _find_pin(part, str(req.get("pin")))
    direction = str(req.get("direction") or "").lower()
    if pin is None or direction not in ("up", "down"):
        return []
    net = _net_of_pin(ctx, part, pin)
    if not net:
        return []
    want = "power" if direction == "up" else "ground"
    if any(net_kind(other) == want for _, other in ctx.resistors_bridging(net)):
        return []
    return [
        Issue(
            rule="L2.PULL",
            severity=card.severity_for(req),
            page=part.page,
            message=(
                f"{part.ref}.{pin.number}（{pin.name}）所在网络缺少"
                f"{'上拉' if direction == 'up' else '下拉'}电阻（{card.part} 要求）"
            ),
            fix=req.get("why") or f"给 {pin.name} 加{'上' if direction == 'up' else '下'}拉电阻",
            subject={"kind": "pin", "ref": part.ref, "pin": pin.number,
                     "pinName": pin.name, "card": card.part},
            location={"primitiveId": pin.primitive_id, "xy": [pin.x, pin.y]},
            evidence={"net": net, "direction": direction,
                      "card": card.path or card.part},
        )
    ]


def _check_decoupling(ctx: _Ctx, part: Part, card: DeviceCard, req: dict) -> list[Issue]:
    pin = _find_pin(part, str(req.get("pin")))
    if pin is None:
        return []
    raw_min = req.get("min")
    if not isinstance(raw_min, str) or raw_min.upper() == "TBD":
        return []
    parsed = parse_value(raw_min)
    if not parsed.ok:
        return []
    net = _net_of_pin(ctx, part, pin)
    if not net:
        return []

    target = req.get("to")
    other_net: str | None = None
    if isinstance(target, str) and target.upper() not in ("GND", "GROUND"):
        other_pin = _find_pin(part, target)
        if other_pin is not None:
            other_net = _net_of_pin(ctx, part, other_pin)

    qualified, unknown = _cap_between(ctx, net, other_net, parsed.si or 0.0)
    if qualified:
        return []
    where = f"到 {target}" if target else "到地"
    if unknown:
        # 电容存在但容值未填 —— 只能提示"无法核对"，不能判它缺失
        return [
            Issue(
                rule="L2.DECOUPLING_UNVERIFIABLE",
                severity="info",
                page=part.page,
                message=(
                    f"{part.ref}.{pin.number}（{pin.name}）上有 {len(unknown)} 颗电容"
                    f"（{'、'.join(c.ref for c in unknown[:4])}），但容值未填写，无法核对是否 ≥{raw_min}"
                ),
                fix=f"补全 {'、'.join(c.ref for c in unknown[:4])} 的值后重新体检",
                subject={"kind": "pin", "ref": part.ref, "pin": pin.number,
                         "pinName": pin.name, "card": card.part},
                location={"primitiveId": pin.primitive_id, "xy": [pin.x, pin.y]},
                evidence={"net": net, "min": raw_min, "unknownCaps": [c.ref for c in unknown]},
            )
        ]
    return [
        Issue(
            rule="L2.DECOUPLING",
            severity=card.severity_for(req),
            page=part.page,
            message=(
                f"{part.ref}.{pin.number}（{pin.name}）所在网络缺少 ≥{raw_min} 的电容{where}"
                f"（{card.part} 要求）"
            ),
            fix=req.get("why") or f"在 {pin.name} 与 {target or '地'} 之间补一颗 ≥{raw_min} 的电容",
            subject={"kind": "pin", "ref": part.ref, "pin": pin.number,
                     "pinName": pin.name, "card": card.part},
            location={"primitiveId": pin.primitive_id, "xy": [pin.x, pin.y]},
            evidence={"net": net, "min": raw_min, "to": target,
                      "card": card.path or card.part},
        )
    ]


def _check_pin_to_pin(ctx: _Ctx, part: Part, card: DeviceCard, req: dict) -> list[Issue]:
    a = _find_pin(part, str(req.get("pin")))
    b = _find_pin(part, str(req.get("other")))
    if a is None or b is None:
        return []
    net_a = _net_of_pin(ctx, part, a)
    net_b = _net_of_pin(ctx, part, b)
    if not net_a or not net_b or net_a == net_b:
        return []
    return [
        Issue(
            rule="L2.PIN_TO_PIN",
            severity=card.severity_for(req),
            page=part.page,
            message=(
                f"{part.ref} 的 {a.name} 与 {b.name} 未连在一起"
                f"（{card.part} 要求两者同网）"
            ),
            fix=req.get("why") or f"把 {a.name} 与 {b.name} 短接",
            subject={"kind": "part", "ref": part.ref, "card": card.part},
            location={"primitiveId": part.primitive_id, "xy": [part.x, part.y]},
            evidence={"netA": net_a, "netB": net_b, "card": card.path or card.part},
        )
    ]


def _check_no_connect(ctx: _Ctx, part: Part, card: DeviceCard, req: dict) -> list[Issue]:
    pin = _find_pin(part, str(req.get("pin")))
    if pin is None:
        return []
    label = f"{part.ref}-{pin.number}"
    isolated = label in ctx.netlist.floating or any(
        g == [label] for g in ctx.netlist.unnamed
    )
    if isolated:
        return []
    return [
        Issue(
            rule="L2.NO_CONNECT",
            severity=card.severity_for(req),
            page=part.page,
            message=f"{part.ref}.{pin.number}（{pin.name}）被连接了，但 {card.part} 要求该脚悬空",
            fix="断开该引脚",
            subject={"kind": "pin", "ref": part.ref, "pin": pin.number,
                     "pinName": pin.name, "card": card.part},
            location={"primitiveId": pin.primitive_id, "xy": [pin.x, pin.y]},
            evidence={"card": card.path or card.part},
        )
    ]


_DISPATCH = {
    "control_level": _check_control_level,
    "pull": _check_pull,
    "decoupling": _check_decoupling,
    "pin_to_pin": _check_pin_to_pin,
    "no_connect": _check_no_connect,
    "level_ratio": _check_level_ratio,
}


# ---------------------------------------------------------------------------

def run_l2(
    ir: SchematicIR,
    netlist: Netlist,
    cards: list[DeviceCard],
) -> tuple[list[Issue], list[dict[str, Any]]]:
    """跑 L2。返回 ``(问题列表, 缺卡清单)``。

    缺卡清单交给上层（Agent）去读手册、生成骨架、人工复核。
    """
    ctx = _build_ctx(ir, netlist)
    issues: list[Issue] = []
    missing: list[dict[str, Any]] = []
    seen_missing: set[str] = set()

    for ref, part in ctx.parts.items():
        if ctx.kind_of(part) != "ic":
            continue
        card = _card_for(part, cards)
        if card is None:
            number = _part_number(part)
            key = number or part.value or ref
            if key not in seen_missing:
                seen_missing.add(key)
                missing.append(
                    {
                        "part": number or part.value or "",
                        "ref": ref,
                        "manufacturer": part.prop("Manufacturer"),
                        "datasheet": part.prop("Datasheet"),
                        "pinNames": [p.name for p in part.pins],
                    }
                )
            continue

        for req in card.requirements:
            handler = _DISPATCH.get(str(req.get("kind")))
            if handler is None:
                continue
            issues.extend(handler(ctx, part, card, req))

    issues = _merge_unverifiable(issues)
    issues.sort(key=lambda i: (SEVERITY_ORDER.get(i.severity, 9), i.rule, i.message))
    return issues, missing


def _merge_unverifiable(issues: list[Issue]) -> list[Issue]:
    """把同一颗芯片的「容值未填、无法核对」合并成一条。

    否则一颗芯片有 5 个电源脚就会刷 5 条同样的提示，把报告淹掉。
    """
    groups: dict[tuple[str, str], list[Issue]] = {}
    out: list[Issue] = []
    for issue in issues:
        if issue.rule != "L2.DECOUPLING_UNVERIFIABLE":
            out.append(issue)
            continue
        key = (str(issue.subject.get("ref")), str(issue.subject.get("card")))
        groups.setdefault(key, []).append(issue)

    for (ref, card_name), group in groups.items():
        first = group[0]
        labels = sorted({f"{i.subject.get('ref')}.{i.subject.get('pin')}" for i in group})
        caps = sorted({c for i in group for c in i.evidence.get("unknownCaps", [])})
        first.message = (
            f"{ref} 有 {len(group)} 条去耦要求（涉及 {'、'.join(labels)}）需按 {card_name} 核对，"
            f"但相关电容（{'、'.join(caps)}）容值未填写，无法核对"
        )
        first.fix = f"补全 {'、'.join(caps)} 的值后重新体检"
        first.evidence = {
            "pins": labels,
            "unknownCaps": caps,
            "requirements": [
                {"pin": i.subject.get("pin"), "min": i.evidence.get("min"),
                 "to": i.evidence.get("to")}
                for i in group
            ],
        }
        out.append(first)
    return out
