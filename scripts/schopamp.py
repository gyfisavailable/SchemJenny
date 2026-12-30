"""SchemJenny — 运放/滤波器电路模板布局（纯文件写入）。

按 spec 描述运放单元（多单元器件按 unit 选子部件）、外围两脚件和滤波器
架构组（``sk_filter`` Sallen-Key / ``mfb_filter`` 多重反馈），脚本负责：
  1. 用 ``templates.plan_layout`` 按模板摆位（``opamp`` / ``sk_filter`` /
     ``mfb_filter``，几何见 ``references/layout-templates.md``）；
  2. 用 ``router.route`` 布线（组间走网名、电源放旗标）；
  3. 生成 schemedit 操作并调用 ``edit.plan_edits/apply_edits`` 写入。
支持 ``rebuild: true``（先 clear_region 再重建），多单元运放克隆自
工程里已有的同型号单元（``opamp_template``，例如 U20），不经过 EDA API。

spec 示例（JSON）：:

    {
      "page": "Schematic1/P2",
      "region": "运放应用：积分器 / 同相放大",
      "rebuild": true,
      "opamp_template": "U20",
      "opamp_unique_id": "gge81",
      "components": [
        {"ref": "R301", "template": "R6", "value": "10k"},
        {"ref": "C301", "template": "C8", "value": "100nF"}
      ],
      "units": [
        {"ref": "U21", "unit": ".1", "as": "U21A", "place": "center",
         "label": "U21A 积分器",
         "children": [
           {"label": "输入电阻", "template": "series_parallel", "at": "in-",
            "members": ["R301"]},
           {"label": "反馈电容", "template": "series_parallel", "at": "feedback",
            "members": ["C301"]}
         ]},
        {"ref": "U21", "unit": ".2", "as": "U21B", "place": "below",
         "label": "U21B 同相放大", "children": [...]}
      ],
      "filters": [
        {"label": "SK 二阶低通", "template": "sk_filter", "flip": true,
         "slots": {"U22A": "amp", "R1": "z1", "R2": "z2",
                   "C1": "z3", "C2": "z4"}}
      ],
      "nets": {
        "INT_IN": ["R301.1"],
        "INT_SUM": ["R301.2", "C301.1", "U21A.2"],
        ...
      },
      "ports": [
        {"net": "INT_IN", "ref": "R301", "pin": "1", "dx": -20, "dy": 0}
      ]
    }

``units[].as`` 是布局期临时位号（网络表用 ``U21A.8`` 这样的形式），
写工程时统一映射回 ``units[].ref``（如 U21）；同一颗多单元器件共享
``opamp_unique_id``，各单元用 ``opamp_template`` 对应子部件克隆。
``units[].group: false`` 表示该运放单元不单独按 opamp 模板成组，而是交给
``filters`` 里的 SK/MFB 组摆放（滤波器槽位用它的 ``as`` 位号）。
``filters[].flip: true`` / ``units[].flip: true`` 让运放符号上下翻转（+/- 互换）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import replace
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from schir import Project, build_ir  # noqa: E402
from schir import templates as T  # noqa: E402
from schir.design import DesignComponent  # noqa: E402
from schir.edit import apply_edits, plan_edits  # noqa: E402
from schir.geom import pin_bbox, rotated_offsets  # noqa: E402
from schir.router import route, score_route  # noqa: E402
from schir.writer import new_id  # noqa: E402


class OpampSpecError(RuntimeError):
    pass


def _clone_part(src, ref: str, value: str):
    return replace(src, ref=ref, value=value, x=0.0, y=0.0,
                   rotation=0.0, mirror=False)


def _design_comp(ref: str, tpl: str, value: str, part) -> DesignComponent:
    return DesignComponent(
        ref=ref, template=tpl, value=value, part=part,
        rotation=0.0, bbox=pin_bbox(part, 0.0, False), x=0.0, y=0.0,
    )


def _unit_part(ir, template_ref: str, want: str):
    candidates = [p for p in ir.parts if p.ref == template_ref and p.is_real]
    if not candidates:
        raise OpampSpecError(f"找不到运放模板 {template_ref!r}")
    if not want:
        return candidates[0]
    unit = str(want).strip()
    suffix = unit.split(".")[-1]
    for p in candidates:
        if p.part_id == unit or p.part_id.endswith("." + suffix):
            return p
    raise OpampSpecError(
        f"运放模板 {template_ref!r} 没有单元 {want!r}；"
        f"可用：{'、'.join(sorted(p.part_id for p in candidates))}"
    )


def _members_of_child(child: dict[str, Any]) -> list[str]:
    if not isinstance(child, dict):
        return []
    refs = [str(r) for r in (child.get("members") or [])]
    if refs:
        return refs
    tpl_name = str(child.get("template") or "")
    if not tpl_name:
        return []
    try:
        tpl = T.get_template(tpl_name)
        return [str(r) for r in T._members_from_slots(child, tpl)]
    except Exception:
        return []


def _uid_for(spec: dict[str, Any], final_ref: str) -> str:
    """唯一 ID：同一颗多单元器件的各单元共用；不同芯片必须不同。

    ``opamp_unique_id`` 可写单个字符串（spec 里只有一颗运放芯片时），也可以写
    ``{"U31": "gge101", "U32": "gge102"}`` 这样的映射；都不写时按 页:位号 派生。
    """
    given = spec.get("opamp_unique_id")
    if isinstance(given, dict):
        hit = str(given.get(final_ref) or given.get(str(final_ref)) or "").strip()
        if hit:
            return hit
    elif given:
        chip_refs = {str(u.get("ref") or "").strip()
                     for u in (spec.get("units") or []) if u.get("ref")}
        if len(chip_refs) <= 1:
            return str(given).strip()
    return hashlib.sha1(
        f"{spec.get('page', '')}:{final_ref}".encode("utf-8")
    ).hexdigest()[:8]


def _split_pin(text: str) -> tuple[str, str]:
    text = str(text)
    if "." in text:
        ref, num = text.rsplit(".", 1)
        return ref, num
    if "-" in text:
        ref, num = text.rsplit("-", 1)
        return ref, num
    return text, ""


def _detect_cascade(groups: list[dict[str, Any]],
                    group_refs: dict[str, set[str]],
                    components: list[Any],
                    nets: dict[str, list[str]]) -> list[dict[str, str]]:
    """自动识别级联关系：前级运放输出网出现在后级组里 → 后级 align_to 前级。

    只在组的声明顺序中向后找（按信号流顺序写 spec）。返回
    ``[{"from": 前级label, "to": 后级label, "net": 级间网}]``。
    """
    comp_by_ref = {c.ref: c for c in components}
    info: list[tuple[str, str, set[str]]] = []
    for g in groups:
        g_label = g["label"]
        slots = g.get("slots") or {}
        amp_ref = ""
        if isinstance(slots, dict):
            if isinstance(slots.get("amp"), str):
                amp_ref = slots["amp"]
            else:
                amp_ref = next(
                    (str(k) for k, v in slots.items() if v == "amp"), "")
        out_net = ""
        comp = comp_by_ref.get(amp_ref)
        if comp is not None:
            roles = T._opamp_pin_roles(comp.part)
            out_num = roles.get("out", "")
            if out_num:
                for net, pins in nets.items():
                    if any(_split_pin(pin) == (amp_ref, out_num) for pin in pins):
                        out_net = net
                        break
        nets_in_group: set[str] = set()
        for net, pins in nets.items():
            if any(_split_pin(pin)[0] in group_refs.get(g_label, set())
                   for pin in pins):
                nets_in_group.add(net)
        info.append((g_label, out_net, nets_in_group))
    links: list[dict[str, str]] = []
    for i, (g_label, _out, nets_i) in enumerate(info):
        if groups[i].get("align_to") or groups[i].get("cascade_after"):
            continue
        for j in range(i - 1, -1, -1):
            p_label, p_out, _pn = info[j]
            if p_out and p_out in nets_i:
                groups[i]["align_to"] = p_label
                groups[i].setdefault("align", "amp")
                links.append({"from": p_label, "to": g_label, "net": p_out})
                break
    return links


def build(project_path: str, spec: dict[str, Any]) -> tuple[dict, dict, Any]:
    """返回 (schemedit spec, 报告, LayoutResult)。不写文件。"""
    project = Project.open(project_path)
    ir = build_ir(project)
    page = str(spec.get("page") or "")
    region_ref = str(spec.get("region") or "")
    region = next((r for r in ir.regions
                   if (r.id == region_ref or r.label == region_ref)
                   and (not page or r.page == page)), None)
    creating = region is None
    if creating and not spec.get("region_bbox"):
        raise OpampSpecError(
            f"找不到分区 {region_ref!r}；新分区请给 region_bbox: [x1,y1,x2,y2]"
        )
    if creating:
        from types import SimpleNamespace
        x1, y1, x2, y2 = [float(v) for v in spec["region_bbox"]]
        region = SimpleNamespace(
            x1=x1, y1=y1, x2=x2, y2=y2, width=x2 - x1, height=y2 - y1,
            label=region_ref, id=region_ref, page=page,
            contains=lambda x, y, tol=0.5: (x1 - tol <= x <= x2 + tol
                                            and y1 - tol <= y <= y2 + tol),
        )
    label = region.label or region.id

    opamp_template = str(spec.get("opamp_template") or "").strip()
    units = spec.get("units") or []
    if units and not opamp_template:
        raise OpampSpecError("spec 有 units 时必须给 opamp_template（已有的同型号位号）")

    components: list[DesignComponent] = []
    final_ref: dict[str, str] = {}      # layout ref -> schematic ref
    part_id_of: dict[str, str] = {}     # layout ref -> 模板 part_id（多单元用）
    by_ref: dict[str, Any] = {p.ref: p for p in ir.parts if p.is_real}

    # 多单元运放：每个单元一个布局 Component（临时 ref = as）
    unit_final: dict[str, dict[str, Any]] = {}   # layout ref -> unit spec
    for spec_unit in units:
        final = str(spec_unit.get("ref") or "").strip()
        as_ref = str(spec_unit.get("as") or "").strip() or (final + str(spec_unit.get("unit") or ""))
        if not final or not as_ref:
            raise OpampSpecError("units 每项需要 ref 和 as")
        src = _unit_part(ir, opamp_template, str(spec_unit.get("unit") or ""))
        value = str(spec_unit.get("value") if spec_unit.get("value") is not None
                    else src.value)
        part = _clone_part(src, as_ref, value)
        components.append(_design_comp(as_ref, opamp_template, value, part))
        final_ref[as_ref] = final
        part_id_of[as_ref] = str(src.part_id)
        unit_final[as_ref] = spec_unit

    # 外围无源件：克隆工程里已有器件
    for raw in (spec.get("components") or []):
        if not isinstance(raw, dict):
            raise OpampSpecError("components 元素必须是对象")
        ref = str(raw.get("ref") or "").strip()
        tpl_ref = str(raw.get("template") or "").strip()
        if not ref or not tpl_ref:
            raise OpampSpecError("components 每项需要 ref 和 template")
        if ref in final_ref:
            raise OpampSpecError(f"位号重复：{ref}")
        src = by_ref.get(tpl_ref)
        if src is None:
            cand = [p for p in ir.parts if p.part_id == tpl_ref and p.is_real]
            src = cand[0] if cand else None
        if src is None or not src.is_real:
            raise OpampSpecError(f"找不到元件模板 {tpl_ref!r}")
        value = str(raw.get("value") if raw.get("value") is not None else src.value)
        part = _clone_part(src, ref, value)
        components.append(_design_comp(ref, tpl_ref, value, part))
        final_ref[ref] = ref

    # 布局分组：每个 opamp 单元一组；``"group": false`` 的单元不单独成组，
    # 交给 ``filters`` 里的 sk_filter / mfb_filter 组去摆。
    groups: list[dict[str, Any]] = []
    group_of_comp: dict[str, str] = {}
    group_refs: dict[str, set[str]] = {}
    for as_ref, spec_unit in unit_final.items():
        if spec_unit.get("group") is False:
            continue
        g_label = str(spec_unit.get("label") or f"{as_ref} 运放").strip()
        group = {
            "label": g_label,
            "template": "opamp",
            "place": str(spec_unit.get("place") or "center"),
            "slots": {as_ref: "amp"},
            "children": list(spec_unit.get("children") or []),
        }
        for key in ("side_gap", "pin_gap", "branch_gap", "zone",
                    "align_to", "cascade_after", "align"):
            if spec_unit.get(key) is not None:
                group[key] = spec_unit[key]
        if spec_unit.get("flip") is not None:
            group["flip"] = bool(spec_unit["flip"])
        groups.append(group)
        group_of_comp[as_ref] = g_label
        grefs = {as_ref}
        for child in group["children"]:
            for m in _members_of_child(child):
                group_of_comp[m] = g_label
                grefs.add(m)
        group_refs[g_label] = grefs

    # 滤波器架构组（SK / MFB）：slots 直接写「槽位→布局期位号」
    for fidx, raw_filter in enumerate(spec.get("filters") or [], start=1):
        if not isinstance(raw_filter, dict):
            raise OpampSpecError("filters 元素必须是对象")
        ftpl_name = str(raw_filter.get("template") or "").strip()
        if not ftpl_name:
            raise OpampSpecError(
                f"filters[{fidx}] 需要 template（sk_filter 或 mfb_filter）")
        try:
            ftpl = T.get_template(ftpl_name)
        except T.TemplateError as exc:
            raise OpampSpecError(str(exc)) from exc
        if not ftpl_name.endswith("_filter"):
            raise OpampSpecError(
                f"filters[{fidx}] 的 template={ftpl_name!r} 不是滤波器模板；"
                "可用：sk_filter、mfb_filter")
        raw_slots = raw_filter.get("slots")
        if not isinstance(raw_slots, dict) or not raw_slots:
            raise OpampSpecError(f"filters[{fidx}] 需要 slots（槽位→布局期位号）")
        g_label = str(raw_filter.get("label") or f"{ftpl_name} {fidx}").strip()
        # slots 统一成「槽位名→位号」，与模板 catalog 的写法一致
        slots: dict[str, Any] = {}
        for key, val in raw_slots.items():
            if key in ftpl.slot_names:
                slots[str(key)] = val
            elif val in ftpl.slot_names:
                slots[str(val)] = str(key)
            else:
                raise OpampSpecError(
                    f"filters[{fidx}] 槽位 {key!r}/{val!r} 都不在模板 {ftpl_name} "
                    f"的槽位里：{'、'.join(ftpl.slot_names)}")
        group = {
            "label": g_label,
            "template": ftpl_name,
            "place": str(raw_filter.get("place") or "center"),
            "slots": slots,
        }
        if raw_filter.get("flip") is not None:
            group["flip"] = bool(raw_filter["flip"])
        for key in ("zone", "align_to", "cascade_after", "align"):
            if raw_filter.get(key) is not None:
                group[key] = raw_filter[key]
        grefs = set()
        for vals in slots.values():
            for m in (vals if isinstance(vals, (list, tuple)) else [vals]):
                m = str(m)
                if m in group_of_comp:
                    raise OpampSpecError(
                        f"器件 {m} 同时属于分组 {group_of_comp[m]!r} 和 {g_label!r}")
                group_of_comp[m] = g_label
                grefs.add(m)
        group_refs[g_label] = grefs
        groups.append(group)

    nets = {str(k): [str(p) for p in v]
            for k, v in (spec.get("nets") or {}).items()}
    known = {c.ref for c in components}
    for net, pins in nets.items():
        for pin in pins:
            if "." not in pin:
                raise OpampSpecError(f"网络 {net} 的引脚 {pin!r} 不是 REF.PIN")
            ref = pin.split(".", 1)[0]
            if ref not in known:
                raise OpampSpecError(f"网络 {net} 引用了未定义器件 {ref}")
    # 额外通用分组（如电源去耦电容组）：直接透传给模板布局
    for gidx, raw_group in enumerate(spec.get("groups") or [], start=1):
        if not isinstance(raw_group, dict):
            raise OpampSpecError("groups 元素必须是对象")
        g = dict(raw_group)
        g_label = str(g.get("label") or f"分组 {gidx}").strip()
        g["label"] = g_label
        if not g.get("template"):
            raise OpampSpecError(f"groups[{gidx}] 需要 template")
        members = g.get("members") or []
        if not isinstance(members, list) or not members:
            raise OpampSpecError(f"groups[{gidx}]（{g_label}）需要 members 列表")
        for m in members:
            m = str(m)
            if m not in known:
                raise OpampSpecError(f"groups[{gidx}]（{g_label}）引用了未定义器件 {m!r}")
            if m in group_of_comp:
                raise OpampSpecError(
                    f"器件 {m} 同时属于分组 {group_of_comp[m]!r} 和 {g_label!r}")
            group_of_comp[m] = g_label
        group_refs[g_label] = {str(m) for m in members}
        groups.append(g)

    loose = [c.ref for c in components if c.ref not in group_of_comp]
    if loose:
        raise OpampSpecError(f"以下器件未进任何布局分组：{'、'.join(loose)}")

    # 多级级联：前级运放的输出网出现在后级组里 → 后级 auto 设 align_to，
    # 放到前级右侧且运放同高（想关闭在 spec 里写 "cascade": false）。
    # 显式写了 align_to 的组保留原设置，不再自动覆盖。
    cascade_links: list[dict[str, str]] = []
    if spec.get("cascade", True):
        cascade_links = _detect_cascade(groups, group_refs, components, nets)

    try:
        layout = T.plan_layout(groups, components, nets, region)
    except T.TemplateError as exc:
        raise OpampSpecError(str(exc)) from exc

    # 级间网列表：级联链的共享网强制用导线直连（不走「跨组挂网名」）
    direct_nets = {link["net"] for link in cascade_links if link.get("net")}
    for g in groups:
        tgt = g.get("align_to") or g.get("cascade_after")
        if not tgt:
            continue
        gref = group_refs.get(g["label"], set())
        tref = group_refs.get(tgt, set())
        for net, pins in nets.items():
            if T._role_of(net) != "signal":
                continue
            rp = {str(p).rsplit(".", 1)[0] for p in pins}
            if (rp & gref) and (rp & tref):
                direct_nets.add(net)

    # 布线：组映射用布局期位号；电源/地用工程里已有的旗标符号
    flag_templates = {f.value for f in ir.flags}
    route_groups = spec.get("route_groups")
    rgroups = (dict(route_groups) if isinstance(route_groups, dict)
               else group_of_comp)
    routed = route(components, nets, region,
                   flag_templates=flag_templates,
                   groups=rgroups,
                   direct_nets=direct_nets,
                   wire_hints=layout.wire_hints)

    # schemedit 操作
    ops: list[dict[str, Any]] = []
    if creating:
        ops.append({
            "op": "add_region", "region": label, "label": label,
            "bbox": [float(v) for v in spec["region_bbox"]],
        })
    elif spec.get("rebuild", True):
        ops.append({"op": "clear_region", "region": label, "keep_refs": []})

    for comp in components:
        if comp.ref in unit_final:
            final = final_ref[comp.ref]
            ops.append({
                "op": "add_component", "region": label,
                "ref": final, "template": opamp_template,
                "template_part_id": part_id_of[comp.ref],
                "value": comp.value,
                "x": round(comp.x, 2), "y": round(comp.y, 2),
                "rotation": comp.rotation, "mirror": comp.mirror,
                "unique_id": _uid_for(spec, final),
            })
        else:
            ops.append({
                "op": "add_component", "region": label,
                "ref": comp.ref, "template": comp.template,
                "value": comp.value,
                "x": round(comp.x, 2), "y": round(comp.y, 2),
                "rotation": comp.rotation, "mirror": comp.mirror,
            })
    for op in routed.operations:
        if op.get("op") == "add_wire":
            item = {"op": "add_wire", "region": label,
                    "points": op["points"]}
            if op.get("net"):
                item["net"] = op["net"]
            ops.append(item)
        elif op.get("op") == "add_flag":
            item = {"op": "add_flag", "region": label,
                    "template": op["template"], "net": op["net"],
                    "x": op["x"], "y": op["y"]}
            # 路由器按“从连线端点到旗标”的方向算好了朝向（GND 往下=0、
            # 往上=180、往右=90、往左=270；电源相反）。漏传会被写入层退回
            # 模板自身的旋转——页上第一个 GND 是同向时，整页都会朝同一方向。
            if op.get("rotation") is not None:
                item["rotation"] = float(op["rotation"])
            if op.get("mirror") is not None:
                item["mirror"] = bool(op["mirror"])
            ops.append(item)

    # 单脚输入端口：显式给 stub（ref.pin + 偏移）
    comp_by_ref = {c.ref: c for c in components}
    for port in (spec.get("ports") or []):
        net = str(port.get("net") or "").strip()
        ref = str(port.get("ref") or "").strip()
        pin = str(port.get("pin") or "").strip()
        comp = comp_by_ref.get(ref)
        if comp is None:
            raise OpampSpecError(f"ports 引用了未定义器件 {ref!r}")
        offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
        if pin not in offs:
            raise OpampSpecError(f"{ref} 没有引脚 {pin}")
        ox, oy = offs[pin]
        x0, y0 = comp.x + ox, comp.y + oy
        dx, dy = float(port.get("dx", 0) or 0), float(port.get("dy", 0) or 0)
        if dx == 0 and dy == 0:
            raise OpampSpecError(f"ports {ref}.{pin} 需要 dx/dy 之一非零")
        ops.append({"op": "add_wire", "region": label,
                    "points": [[round(x0, 2), round(y0, 2)],
                               [round(x0 + dx, 2), round(y0 + dy, 2)]],
                    "net": net})

    edit_spec = {"page": page or region.page, "region": label, "operations": ops}
    report = {
        "region": label,
        "layout": {
            "warnings": layout.warnings,
            "groups": [p.to_dict() for p in layout.plans],
        },
        "cascade": cascade_links,
        "routing": {
            "score": list(score_route(routed)),
            "unconnected": sorted(f"{r}.{n}" for r, n in routed.unconnected),
            "wire_nets": sorted(routed.wire_nets),
            "label_nets": sorted(routed.label_nets),
            "warnings": routed.warnings,
        },
        "edit_ops": len(ops),
    }
    return edit_spec, report, layout


def main() -> int:
    ap = argparse.ArgumentParser(
        description="按 opamp 布局模板生成运放电路（纯文件写入，默认 dry-run）")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--spec", required=True, help="运放电路 layout spec JSON")
    ap.add_argument("--out", default="", help="写出 schemedit spec JSON 的路径")
    ap.add_argument("--cards", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "schir", "cards"))
    ap.add_argument("--bom-mode", choices=["hand", "smt", "off"], default="hand")
    ap.add_argument("--apply", action="store_true", help="执行写入（需 --yes）")
    ap.add_argument("--yes", action="store_true", help="确认写入")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if not os.path.isfile(args.project):
        print(f"工程不存在：{args.project}", file=sys.stderr)
        return 2
    with open(args.spec, encoding="utf-8") as fh:
        spec = json.load(fh)
    if not isinstance(spec, dict):
        print("spec 顶层必须是对象", file=sys.stderr)
        return 2
    try:
        edit_spec, report, _layout = build(args.project, spec)
    except OpampSpecError as exc:
        print(f"运放模板布局失败：{exc}", file=sys.stderr)
        return 2

    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(edit_spec, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        print(f"已写 {args.out}")
    if not args.quiet:
        print(f"分区：{report['region']}")
        for grp in report["layout"]["groups"]:
            print(f"  · {grp['label']}  [{grp['template']}]  bbox={grp['bbox']}"
                  f"  place={grp['place']}")
        if report["layout"]["warnings"]:
            print("布局提示：")
            for w in report["layout"]["warnings"]:
                print("  !", w)
        r = report["routing"]
        print(f"布线：断脚 {len(r['unconnected'])}，评分 {r['score']}")
        if r["unconnected"]:
            print("  未连：", "、".join(r["unconnected"]))
        for w in r["warnings"]:
            print("  !", w)
        print(f"编辑操作：{report['edit_ops']} 项")

    if not args.apply:
        print("\n这是 dry-run。加 --apply --yes 写入。")
        return 0
    if not args.yes:
        print("--apply 需要同时给 --yes", file=sys.stderr)
        return 2
    project = Project.open(args.project)
    plan = plan_edits(project, edit_spec)
    if not plan.ok:
        print("编辑计划失败：", file=sys.stderr)
        for e in plan.errors:
            print("  ·", e, file=sys.stderr)
        return 2
    result = apply_edits(project, plan, args.cards, args.bom_mode)
    if result.new_issues:
        print("写入后新增问题：")
        for msg in result.new_issues:
            print("  ·", msg)
    if not result.ok:
        print(f"写入失败：{result.error}", file=sys.stderr)
        for msg in result.fatal:
            print("  ·", msg, file=sys.stderr)
        return 1
    print("写入完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
