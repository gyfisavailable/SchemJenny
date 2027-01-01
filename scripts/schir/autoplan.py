"""纯网表自动推导模板分组、多单元自动展开与 dry-run 质量评估。

面向弱模型友好设计：
1. ``expand_multi_unit_spec`` —— AI 只写一颗多单元芯片（如 ``U42``）及全部引脚网表，
   脚本按引脚号自动拆成 ``U42__u1..uN`` + 共享 ``unique_id``，不再要求 AI 手工拆分；
2. ``infer_layout_groups`` —— 当 spec 未提供 ``layout_groups`` 时，按网表拓扑自动
   推导运放级联 / 偏置分压 / 电位器分压链 / 小芯片直连容器等模板分组；
3. ``auto_detect_opamp_cascades`` —— 已有多个运放分组但漏写 ``align_to`` 时自动补齐级联；
4. ``assess_design_quality`` —— 基于 ``router.route_aesthetics`` 与模板结构输出
   评级（A/B/C）与可直接抄改的优化建议，帮助弱模型在 1~2 轮 dry-run 内收敛。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import replace
from typing import Any

from .patterns import detect_patterns, is_gnd, is_power
from .router import RouteResult, route_aesthetics
from .semantics import is_chip as _is_chip
from .templates import _opamp_pin_roles

#: 脚数不超过此阈值的功能 IC（NE555 / LDO / DC-DC / 比较器等）默认启用组内直连。
SMALL_IC_MAX_PINS = 16
#: 常见本地生成的参考/偏置网名（非全局供电旗标时按局部偏置网处理，不视为外部电源轨）。
_LOCAL_BIAS_TOKENS = ("VREF", "VCM", "VBIAS", "VMID", "BIAS", "REF")


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def _split_pin(text: str) -> tuple[str, str]:
    s = str(text)
    if "." in s:
        ref, num = s.rsplit(".", 1)
        return ref, num
    if "-" in s:
        ref, num = s.rsplit("-", 1)
        return ref, num
    return s, ""


def _is_local_bias_name(net: str) -> bool:
    u = net.strip().upper()
    return any(tok in u for tok in _LOCAL_BIAS_TOKENS)


def _is_rail(net: str, flag_templates: set[str] | None = None) -> bool:
    if not net:
        return False
    if is_gnd(net):
        return True
    if flag_templates and net in flag_templates:
        return True
    if _is_local_bias_name(net):
        return False
    return is_power(net)


def _is_vcc(net: str, flag_templates: set[str] | None = None) -> bool:
    return _is_rail(net, flag_templates) and not is_gnd(net)


_OPAMP_MODEL_TOKENS = (
    "LM324", "LM358", "LM2904", "LM2902", "LM393", "LM339", "LM741",
    "TL07", "TL08", "NE5532", "NE5534", "OPA", "OP07", "OP27", "OP37",
    "MCP60", "MCP62", "SGM8", "SGM358", "SGM324", "GS85", "GS358",
    "AD80", "AD82", "AD86", "LT1", "LTC6", "MAX4", "INA", "OPAMP",
)


def _is_opamp_comp(comp: Any) -> bool:
    """判断器件是否为运放/比较器单元（排除 3 脚电位器及 NE555/MCU 等普通多脚芯片）。

    ``_opamp_pin_roles`` 带 1/2/3 脚序兜底，不能直接拿来判别“是不是运放”，
    必须先用引脚数 + 引脚名（含明确 +/- 差分输入）或型号关键词过滤。
    """
    ref = (getattr(comp, "final_ref", "") or comp.ref).upper()
    if ref.startswith(("RV", "VR", "POT", "R", "C", "L", "D", "Q", "M", "J", "P", "H", "SW", "K", "Y", "X", "T", "F")):
        return False
    pins = list(getattr(comp.part, "pins", []) or [])
    if not (3 <= len(pins) <= 8):
        return False
    if not _is_chip(replace(comp.part, ref=(getattr(comp, "final_ref", "") or comp.ref))):
        return False
    names = [str(getattr(p, "name", "") or "").upper().replace(" ", "") for p in pins]
    has_plus = any(nm == "+" or ("IN" in nm and "+" in nm) or nm.endswith("+") for nm in names)
    has_minus = any(nm in ("-", "−") or ("IN" in nm and ("-" in nm or "−" in nm)) or nm.endswith(("-", "−")) for nm in names)
    text = " ".join([
        str(getattr(comp, "value", "") or ""),
        str(getattr(comp.part, "value", "") or ""),
        str(getattr(comp.part, "part_id", "") or ""),
    ]).upper()
    is_known_model = any(tok in text for tok in _OPAMP_MODEL_TOKENS)
    if not ((has_plus and has_minus) or (len(pins) <= 5 and is_known_model)):
        return False
    roles = _opamp_pin_roles(comp.part)
    return all(k in roles for k in ("in_p", "in_n", "out"))


def _is_resistor_ref(ref: str) -> bool:
    u = ref.upper()
    return (u.startswith("R") and not u.startswith("RV") and not u.startswith("RN")) or u.startswith("PR")


def _is_cap_ref(ref: str) -> bool:
    u = ref.upper()
    return u.startswith("C") and not u.startswith("CON") and not u.startswith("CN")


def _collect_refs_in_groups(groups: list[Any]) -> set[str]:
    refs: set[str] = set()
    for g in groups or []:
        if not isinstance(g, dict):
            continue
        for r in g.get("members") or []:
            refs.add(str(r))
        slots = g.get("slots") or {}
        if isinstance(slots, dict):
            for k, v in slots.items():
                if isinstance(v, list):
                    for item in v:
                        refs.add(str(item))
                elif isinstance(v, str):
                    refs.add(str(k))
                    refs.add(str(v))
        if g.get("children"):
            refs.update(_collect_refs_in_groups(g["children"]))
    return refs


def _build_pin_maps(
    nets: dict[str, list[str]],
    valid_refs: set[str],
) -> tuple[dict[str, dict[str, str]], dict[str, list[tuple[str, str]]]]:
    comp_pin_net: dict[str, dict[str, str]] = {r: {} for r in valid_refs}
    net_pins: dict[str, list[tuple[str, str]]] = {}
    for net, items in (nets or {}).items():
        if not isinstance(items, list):
            continue
        n_str = str(net)
        for item in items:
            ref, num = _split_pin(item)
            if ref in valid_refs and num:
                comp_pin_net[ref][num] = n_str
                net_pins.setdefault(n_str, []).append((ref, num))
    return comp_pin_net, net_pins


def _comp_nets(ref: str, comp_pin_net: dict[str, dict[str, str]]) -> set[str]:
    return {n for n in comp_pin_net.get(ref, {}).values() if n}


def _two_pin_nets(ref: str, comp_pin_net: dict[str, dict[str, str]]) -> tuple[str, str] | None:
    pins = comp_pin_net.get(ref, {})
    vals = list(pins.values())
    if len(vals) != 2:
        return None
    return vals[0], vals[1]


def _chain_endpoints_of_part(
    comp: Any,
    comp_pin_net: dict[str, dict[str, str]],
) -> tuple[tuple[str, str], str] | None:
    """返回一个无源件（2 脚或 3 脚电位器）在串联链上的两个端脚网络及可选抽头网。

    返回值：``((end_net_a, end_net_b), tap_net)``；无法作为串联链节点返回 None。
    - 2 脚件：两端即它的两脚网，``tap_net=""``；
    - 3 脚电位器（如 3296W：脚 1/3 共线、脚 2 抽头）：通过局部坐标找共线的两只端脚，
      其余那只为抽头；若抽头与某端脚短接在同一网（变阻器接法，如 NE555 的 RV71），
      仍返回两只端脚的网络。
    """
    pins = list(comp.part.pins)
    pnet = comp_pin_net.get(comp.ref, {})
    if len(pins) == 2:
        n0 = pnet.get(str(pins[0].number), "")
        n1 = pnet.get(str(pins[1].number), "")
        if n0 and n1 and n0 != n1:
            return ((n0, n1), "")
        return None
    if len(pins) == 3:
        # 找共线的两只端脚（同 local_x 或同 local_y 且坐标不同）
        coords: list[tuple[str, float, float]] = []
        for p in pins:
            lx = getattr(p, "local_x", None)
            ly = getattr(p, "local_y", None)
            if lx is None or ly is None:
                lx, ly = float(p.x - comp.part.x), float(p.y - comp.part.y)
            coords.append((str(p.number), float(lx), float(ly)))
        pair: tuple[str, str] | None = None
        tap: str | None = None
        for i in range(3):
            for j in range(i + 1, 3):
                n_i, xi, yi = coords[i]
                n_j, xj, yj = coords[j]
                if (abs(xi - xj) <= 1e-6 and abs(yi - yj) > 1e-6) or (
                    abs(yi - yj) <= 1e-6 and abs(xi - xj) > 1e-6
                ):
                    k = 3 - i - j
                    n_k, xk, yk = coords[k]
                    if (abs(xi - xj) <= 1e-6 and abs(xk - xi) > 1e-6) or (
                        abs(yi - yj) <= 1e-6 and abs(yk - yi) > 1e-6
                    ):
                        pair = (n_i, n_j)
                        tap = n_k
                        break
            if pair is not None:
                break
        if pair is None or tap is None:
            return None
        na = pnet.get(pair[0], "")
        nb = pnet.get(pair[1], "")
        nt = pnet.get(tap, "")
        if na and nb and na != nb:
            return ((na, nb), nt)
    return None


def _find_vcc_gnd_chains(
    candidates: list[Any],
    comp_pin_net: dict[str, dict[str, str]],
    flag_templates: set[str] | None,
    *,
    target_net: str = "",
    require_nets: set[str] | None = None,
    min_len: int = 3,
    allow_pot_len2: bool = True,
    allow_divider_len2: bool = False,
) -> list[tuple[list[str], str, str]]:
    """在候选无源件中搜索 ``VCC -> ... -> GND`` 竖直串联链（支持 2 脚件与 3 脚电位器）。

    返回按长度降序、位号字典序排列的 ``[(ordered_refs, vcc_net, gnd_net), ...]``。
    """
    info: dict[str, tuple[tuple[str, str], str, bool]] = {}
    adj_net: dict[str, list[str]] = {}
    for c in candidates:
        res = _chain_endpoints_of_part(c, comp_pin_net)
        if res is None:
            continue
        (na, nb), tap = res
        is_pot = len(c.part.pins) == 3
        info[c.ref] = ((na, nb), tap, is_pot)
        adj_net.setdefault(na, []).append(c.ref)
        adj_net.setdefault(nb, []).append(c.ref)

    results: list[tuple[list[str], str, str]] = []
    # 从挂在 VCC 上的端件出发做无环 DFS 到 GND
    starts = sorted(
        r for r, ((na, nb), _tap, _pot) in info.items()
        if _is_vcc(na, flag_templates) or _is_vcc(nb, flag_templates)
    )

    def _dfs(
        path: list[str],
        cur_net: str,
        vcc_net: str,
        visited_nets: set[str],
    ) -> None:
        if is_gnd(cur_net):
            has_pot = any(info[r][2] for r in path)
            is_res_div = (
                allow_divider_len2
                and len(path) == 2
                and all(_is_resistor_ref(r) for r in path)
            )
            need_min = 2 if ((allow_pot_len2 and has_pot) or is_res_div) else min_len
            if len(path) < need_min:
                return
            touched: set[str] = set()
            for r in path:
                (na, nb), tap, _ = info[r]
                touched.update(x for x in (na, nb, tap) if x)
            if target_net and target_net not in touched:
                return
            if require_nets is not None and not (touched & require_nets):
                return
            results.append((list(path), vcc_net, cur_net))
            return
        if _is_rail(cur_net, flag_templates):
            return
        for nxt in sorted(adj_net.get(cur_net, [])):
            if nxt in path:
                continue
            (na, nb), _tap, _ = info[nxt]
            other = nb if na == cur_net else na
            if other in visited_nets:
                continue
            path.append(nxt)
            visited_nets.add(other)
            _dfs(path, other, vcc_net, visited_nets)
            visited_nets.remove(other)
            path.pop()

    for r in starts:
        (na, nb), _tap, _ = info[r]
        for vcc_cand, nxt_net in ((na, nb), (nb, na)):
            if _is_vcc(vcc_cand, flag_templates) and not _is_vcc(nxt_net, flag_templates):
                _dfs([r], nxt_net, vcc_cand, {vcc_cand, nxt_net})

    # 去重并按（含目标网/含电位器/长度/字典序）排序
    seen: set[tuple[str, ...]] = set()
    uniq: list[tuple[list[str], str, str]] = []
    for path, vcc_n, gnd_n in sorted(
        results,
        key=lambda item: (
            -int(any(info[r][2] for r in item[0])),
            -len(item[0]),
            item[0],
        ),
    ):
        key = tuple(path)
        if key not in seen:
            seen.add(key)
            uniq.append((path, vcc_n, gnd_n))
    return uniq


# ---------------------------------------------------------------------------
# 1. 多单元器件自动拆分
# ---------------------------------------------------------------------------

def expand_multi_unit_spec(
    ir: Any,
    spec: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """纯网表多单元自动拆分：单条 ``{"ref": "U42", "template": "U42"}`` 自动展开。

    不修改入参 ``spec``；当 spec 的 ``layout_groups``/``groups`` 已显式引用原位号
    时跳过拆分，避免破坏手工布局配置。
    """
    raw_comps = spec.get("components")
    raw_nets = spec.get("nets")
    if not isinstance(raw_comps, list) or not isinstance(raw_nets, dict):
        return spec, []

    group_specs = spec.get("layout_groups") or spec.get("groups") or []
    manual_refs = _collect_refs_in_groups(group_specs)
    used_refs = {
        str(c.get("ref") or "").strip()
        for c in raw_comps if isinstance(c, dict) and c.get("ref")
    }
    page = str(spec.get("page") or "")
    layout_mode = str(spec.get("layout_mode") or "").strip().lower()
    # 板级作用域标识：同一原理图/板的多张图页共享同一默认 unique_id，
    # 这样多单元/多 Bank 芯片跨页分次调用 schdesign 时也能自动绑定同一物理封装。
    board_scope = ""
    proj = getattr(ir, "project", None)
    if proj is not None and page:
        pg_obj = next((p for p in getattr(proj, "pages", ()) or () if p.key == page), None)
        if pg_obj is not None:
            board_scope = str(getattr(pg_obj, "board", "") or getattr(pg_obj, "schematic", "") or "")
    if not board_scope:
        board_scope = page.split("/", 1)[0] if "/" in page else page

    from .chipcheck import shared_unique_id_for_ref

    new_comps: list[Any] = []
    pin_remap: dict[tuple[str, str], str] = {}
    notes: list[str] = []
    changed = False

    for raw in raw_comps:
        if not isinstance(raw, dict):
            new_comps.append(raw)
            continue
        ref = str(raw.get("ref") or "").strip()
        tpl = str(raw.get("template") or "").strip()
        final_ref = str(raw.get("final_ref") or ref).strip()
        # 即使调用方已显式指定 unit / template_part_id，也自动继承同板已有单元的 Unique ID
        if (
            ref
            and (raw.get("template_part_id") or raw.get("unit"))
            and not raw.get("unique_id")
            and not raw.get("existing")
            and not raw.get("library")
        ):
            inherited = shared_unique_id_for_ref(ir, final_ref, target_page=page)
            if inherited:
                item = dict(raw)
                item["unique_id"] = inherited
                new_comps.append(item)
                changed = True
                continue
        if (
            not ref
            or not tpl
            or ref in manual_refs
            or raw.get("template_part_id")
            or raw.get("unit")
            or raw.get("final_ref")
            or raw.get("existing")
            or raw.get("library")
        ):
            new_comps.append(raw)
            continue

        # 找同模板的全部真实子单元（按 part_id 去重并排序）
        by_pid: dict[str, Any] = {}
        for p in getattr(ir, "parts", ()):
            if not getattr(p, "is_real", False):
                continue
            if p.ref == tpl or p.part_id == tpl:
                by_pid.setdefault(str(p.part_id), p)
        units = [by_pid[k] for k in sorted(by_pid)]
        if len(units) < 2:
            new_comps.append(raw)
            continue

        pin_to_unit: dict[str, Any] = {}
        overlap = False
        for u in units:
            for pin in u.pins:
                pnum = str(pin.number)
                if pnum in pin_to_unit and pin_to_unit[pnum].part_id != u.part_id:
                    overlap = True
                    break
                pin_to_unit[pnum] = u
            if overlap:
                break
        if overlap:
            new_comps.append(raw)
            continue

        used_unit_pids: set[str] = set()
        for items in raw_nets.values():
            if not isinstance(items, list):
                continue
            for item in items:
                r_item, pnum = _split_pin(item)
                if r_item == ref and pnum in pin_to_unit:
                    used_unit_pids.add(str(pin_to_unit[pnum].part_id))

        referenced_units = [u for u in units if str(u.part_id) in used_unit_pids]
        if not referenced_units:
            new_comps.append(raw)
            continue

        shared_uid = str(raw.get("unique_id") or "").strip()
        if not shared_uid:
            # 优先继承同板已有同位号单元的 Unique ID（支持跨页多单元/多 Bank 绑定同一物理芯片）
            shared_uid = shared_unique_id_for_ref(ir, ref, target_page=page)
        if not shared_uid and layout_mode == "rebuild" and ref == tpl:
            for u in units:
                uid_val = str((u.properties or {}).get("Unique ID") or "").strip()
                if uid_val:
                    shared_uid = uid_val
                    break
        if not shared_uid:
            shared_uid = hashlib.sha1(
                f"auto:{board_scope}:{ref}".encode("utf-8")
            ).hexdigest()[:8]

        # 本页仅使用多单元芯片中的 1 个子单元（如跨页放单个运放单元或单个 FPGA Bank）：
        # 直接回填精确的 template_part_id 与跨页共享 unique_id，不改位号别名。
        if len(referenced_units) == 1:
            u = referenced_units[0]
            item = dict(raw)
            item["template_part_id"] = str(u.part_id)
            item["unique_id"] = shared_uid
            new_comps.append(item)
            notes.append(f"自动匹配多单元芯片 {ref} 子单元 {u.part_id}（Unique ID={shared_uid}）")
            changed = True
            continue

        aliases: list[str] = []
        for idx, u in enumerate(referenced_units, start=1):
            n = idx
            alias = f"{ref}__u{n}"
            while alias in used_refs:
                n += 1
                alias = f"{ref}__u{n}"
            used_refs.add(alias)
            aliases.append(alias)
            item = dict(raw)
            item["ref"] = alias
            item["final_ref"] = ref
            item["template"] = tpl
            item["template_part_id"] = str(u.part_id)
            item["unique_id"] = shared_uid
            new_comps.append(item)
            for pin in u.pins:
                pin_remap[(ref, str(pin.number))] = alias

        notes.append(f"自动拆分多单元器件 {ref} -> {'、'.join(aliases)}")
        changed = True

    if not changed:
        return spec, []

    new_nets: dict[str, list[str]] = {}
    for net, items in raw_nets.items():
        if not isinstance(items, list):
            new_nets[net] = items
            continue
        remapped: list[str] = []
        for item in items:
            r_item, pnum = _split_pin(item)
            alias = pin_remap.get((r_item, pnum))
            remapped.append(f"{alias}.{pnum}" if alias else str(item))
        new_nets[net] = remapped

    out = dict(spec)
    out["components"] = new_comps
    out["nets"] = new_nets
    return out, notes


# ---------------------------------------------------------------------------
# 2. 运放级联自动补全（Convention over Configuration）
# ---------------------------------------------------------------------------

def _opamp_group_amp_ref(group: dict[str, Any]) -> str:
    slots = group.get("slots") or {}
    if isinstance(slots, dict):
        if isinstance(slots.get("amp"), str):
            return str(slots["amp"])
        for k, v in slots.items():
            if v == "amp":
                return str(k)
    members = group.get("members") or []
    return str(members[0]) if len(members) == 1 else ""


def auto_detect_opamp_cascades(
    group_specs: list[dict[str, Any]],
    components: list[Any],
    nets: dict[str, list[str]],
    flag_templates: set[str] | None = None,
) -> list[dict[str, Any]]:
    """为未写 ``align_to`` 的同排运放级联组自动补齐 ``align_to`` / ``align``。

    不修改入参；已显式声明 ``align_to`` / ``cascade_after`` / ``place``（如
    ``above`` / ``below`` / ``left``）的组保持原样。
    """
    if not group_specs:
        return []
    comp_by_ref = {c.ref: c for c in components}
    comp_pin_net, _ = _build_pin_maps(nets, set(comp_by_ref))
    copied = [dict(g) if isinstance(g, dict) else g for g in group_specs]

    opamp_tpls = {"opamp", "sk_filter", "mfb_filter"}
    stage_out_nets: list[set[str]] = []
    stage_in_nets: list[set[str]] = []

    for g in copied:
        if not isinstance(g, dict) or str(g.get("template") or "") not in opamp_tpls:
            stage_out_nets.append(set())
            stage_in_nets.append(set())
            continue
        amp_ref = _opamp_group_amp_ref(g)
        comp = comp_by_ref.get(amp_ref)
        if comp is None:
            stage_out_nets.append(set())
            stage_in_nets.append(set())
            continue
        roles = _opamp_pin_roles(comp.part)
        pnet = comp_pin_net.get(amp_ref, {})
        out_net = pnet.get(roles.get("out", ""), "")
        in_nets = {
            pnet.get(roles.get(r, ""), "")
            for r in ("in_p", "in_n")
            if roles.get(r)
        }
        in_nets = {n for n in in_nets if n and not _is_rail(n, flag_templates)}
        outs = {out_net} if (out_net and not _is_rail(out_net, flag_templates)) else set()

        # 把 at=="out" 子块（如级间串联电阻 R708: OUTF1 -> LP2）另一端的网也算作级输出
        for ch in g.get("children") or []:
            if not isinstance(ch, dict):
                continue
            at = str(ch.get("at") or ch.get("position") or "").strip().lower()
            ch_refs = _collect_refs_in_groups([ch])
            if at == "out":
                for r in ch_refs:
                    for n in _comp_nets(r, comp_pin_net):
                        if n and not _is_rail(n, flag_templates):
                            outs.add(n)
            elif at in ("in+", "in-", "shunt+", "shunt-"):
                for r in ch_refs:
                    for n in _comp_nets(r, comp_pin_net):
                        if n and not _is_rail(n, flag_templates):
                            in_nets.add(n)
        stage_out_nets.append(outs)
        stage_in_nets.append(in_nets)

    for i, g in enumerate(copied):
        if not isinstance(g, dict) or str(g.get("template") or "") not in opamp_tpls:
            continue
        if g.get("align_to") or g.get("cascade_after"):
            continue
        place = str(g.get("place") or "").strip().lower()
        if place in ("above", "below", "left", "center", "zone"):
            continue
        if not stage_in_nets[i]:
            continue
        for j in range(i - 1, -1, -1):
            if not stage_out_nets[j]:
                continue
            if stage_out_nets[j] & stage_in_nets[i]:
                prev_label = str(copied[j].get("label") or "").strip()
                if prev_label:
                    g["align_to"] = prev_label
                    g.setdefault("align", "amp")
                    g.setdefault("place", "right")
                break
    return copied


# ---------------------------------------------------------------------------
# 3. 纯网表自动推导 layout_groups
# ---------------------------------------------------------------------------

def _unit_display_label(comp: Any) -> str:
    final = getattr(comp, "final_ref", "") or comp.ref
    pid = getattr(comp, "template_part_id", "") or getattr(comp.part, "part_id", "")
    if final != comp.ref and "." in pid:
        suffix = pid.rsplit(".", 1)[-1]
        if suffix.isdigit():
            idx = int(suffix)
            if 1 <= idx <= 26:
                return f"{final}{chr(ord('A') + idx - 1)}"
    return comp.ref


def _infer_opamp_groups(
    opamps: list[Any],
    passives: list[Any],
    comp_pin_net: dict[str, dict[str, str]],
    net_pins: dict[str, list[tuple[str, str]]],
    flag_templates: set[str] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    claimed: set[str] = set()
    passive_by_ref = {c.ref: c for c in passives}
    opamp_refs = {u.ref for u in opamps}

    # 提取每个运放各角色的网络
    amp_info: dict[str, dict[str, str]] = {}
    for u in opamps:
        roles = _opamp_pin_roles(u.part)
        pnet = comp_pin_net.get(u.ref, {})
        amp_info[u.ref] = {
            role: pnet.get(str(num), "")
            for role, num in roles.items()
        }

    # Step 1: 识别共享偏置分压网络（如 VREF：VCC -> R704 -> VREF -> R705 -> GND + C705）
    bias_groups: list[dict[str, Any]] = []
    bias_nets: set[str] = set()
    for net in sorted(net_pins):
        if _is_rail(net, flag_templates):
            continue
        r_tops: list[tuple[str, str]] = []
        r_bots: list[tuple[str, str]] = []
        byp_caps: list[tuple[str, str]] = []
        for ref, _pnum in net_pins[net]:
            if ref in claimed or ref not in passive_by_ref:
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or net not in pair:
                continue
            other = pair[1] if pair[0] == net else pair[0]
            if _is_resistor_ref(ref) and _is_vcc(other, flag_templates):
                r_tops.append((ref, other))
            elif _is_resistor_ref(ref) and is_gnd(other):
                r_bots.append((ref, other))
            elif _is_cap_ref(ref) and is_gnd(other):
                byp_caps.append((ref, other))
        if not r_tops or not r_bots:
            continue
        div_refs = {r for r, _ in r_tops} | {r for r, _ in r_bots} | {r for r, _ in byp_caps}
        external_refs = {ref for ref, _ in net_pins[net] if ref not in div_refs}
        if not external_refs:
            continue
        # 若该偏置网只喂单颗运放的单个输入脚，且无其他外部连接，也允许归成偏置组；
        # 典型如 VREF 同时接 R706 和 U42D.12。
        vcc_net = r_tops[0][1]
        gnd_net = r_bots[0][1]
        members = sorted(div_refs)
        claimed.update(members)
        bias_nets.add(net)
        bias_groups.append({
            "label": f"{net} 偏置",
            "template": "series_parallel",
            "members": members,
            "source": vcc_net,
            "sink": gnd_net,
            "place": "below",
        })

    # Step 2: 识别级间串联耦合件与级联有向边
    in_net_to_amps: dict[str, list[str]] = {}
    for u in opamps:
        for role in ("in_p", "in_n"):
            n = amp_info[u.ref].get(role, "")
            if n and not _is_rail(n, flag_templates) and n not in bias_nets:
                in_net_to_amps.setdefault(n, []).append(u.ref)

    cascade_edges: dict[str, list[str]] = {u.ref: [] for u in opamps}
    interstage_out: dict[str, list[tuple[str, str]]] = {u.ref: [] for u in opamps}

    for u in sorted(opamps, key=lambda c: c.ref):
        out_n = amp_info[u.ref].get("out", "")
        in_n = amp_info[u.ref].get("in_n", "")
        if not out_n or _is_rail(out_n, flag_templates) or out_n in bias_nets:
            continue
        # 直接相连：u.out == v.in_p / v.in_n
        for v_ref in in_net_to_amps.get(out_n, []):
            if v_ref != u.ref and v_ref not in cascade_edges[u.ref]:
                cascade_edges[u.ref].append(v_ref)
        # 通过单颗 2 脚无源件级联：u.out -> p -> v.in_p / v.in_n
        for ref, _pnum in net_pins.get(out_n, []):
            if ref in claimed or ref not in passive_by_ref:
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or out_n not in pair:
                continue
            other = pair[1] if pair[0] == out_n else pair[0]
            if not other or _is_rail(other, flag_templates) or other in bias_nets or other == in_n:
                continue
            targets = [v for v in in_net_to_amps.get(other, []) if v != u.ref]
            if targets:
                claimed.add(ref)
                interstage_out[u.ref].append((ref, other))
                for v_ref in targets:
                    if v_ref not in cascade_edges[u.ref]:
                        cascade_edges[u.ref].append(v_ref)

    # Step 3: 为每个运放归类外围槽位（feedback / out / 分压链 / shunt / in）
    # 电源去耦电容不塞进 opamp 的 v+/v- 子槽（避免挤占反馈回路与信号走线走廊），
    # 统一在后面归集为独立的顶层 decoupling_row 分组放到运放链下方。
    opamp_groups: dict[str, dict[str, Any]] = {}
    opamp_supply_rails: list[str] = []
    opamp_supply_seen: set[str] = set()
    for u in sorted(opamps, key=lambda c: c.ref):
        info = amp_info[u.ref]
        in_p = info.get("in_p", "")
        in_n = info.get("in_n", "")
        out_n = info.get("out", "")
        v_p = info.get("v_p", "")
        v_n = info.get("v_n", "")
        ulabel = _unit_display_label(u)
        children: list[dict[str, Any]] = []

        # 3a. 反馈网络（in_n <-> out，非跟随器）
        if in_n and out_n and in_n != out_n:
            fb_refs: list[str] = []
            for ref in sorted(passive_by_ref):
                if ref in claimed:
                    continue
                pair = _two_pin_nets(ref, comp_pin_net)
                if pair is not None and set(pair) == {in_n, out_n}:
                    fb_refs.append(ref)
            if fb_refs:
                claimed.update(fb_refs)
                children.append({
                    "label": f"{ulabel} 反馈",
                    "template": "series_parallel",
                    "members": fb_refs,
                    "source": in_n,
                    "sink": out_n,
                    "at": "feedback",
                })

        # 3b. 输出串联耦合 + 输出接地负载
        has_out_coupler = False
        if interstage_out[u.ref]:
            has_out_coupler = True
            for ref, far_net in interstage_out[u.ref]:
                children.append({
                    "label": f"{ref} 输出串联",
                    "template": "series_parallel",
                    "members": [ref],
                    "source": out_n,
                    "sink": far_net,
                    "at": "out",
                })
        if out_n and not _is_rail(out_n, flag_templates):
            for ref, _pnum in sorted(net_pins.get(out_n, [])):
                if ref in claimed or ref not in passive_by_ref:
                    continue
                pair = _two_pin_nets(ref, comp_pin_net)
                if pair is None or out_n not in pair:
                    continue
                other = pair[1] if pair[0] == out_n else pair[0]
                if is_gnd(other) or len(net_pins.get(other, [])) == 1:
                    claimed.add(ref)
                    children.append({
                        "label": f"{ref} 输出负载",
                        "template": "series_parallel",
                        "members": [ref],
                        "source": out_n,
                        "sink": other,
                        "at": "below" if has_out_coupler else "out",
                    })
                    if not has_out_coupler:
                        has_out_coupler = True

        # 3c. 输入端竖直分压链（含 3 脚电位器，如 R711 -> RV72 -> R712 接 VTH -> U42C.9）
        for role_net, at_slot in ((in_n, "in-"), (in_p, "in+")):
            if not role_net or _is_rail(role_net, flag_templates) or role_net in bias_nets:
                continue
            unclaimed_list = [c for r, c in passive_by_ref.items() if r not in claimed]
            chains = _find_vcc_gnd_chains(
                unclaimed_list, comp_pin_net, flag_templates,
                target_net=role_net, min_len=3, allow_pot_len2=True,
            )
            if chains:
                chain_refs, vcc_n, gnd_n = chains[0]
                claimed.update(chain_refs)
                children.append({
                    "label": f"{ulabel} 分压链",
                    "template": "series_chain",
                    "at": at_slot,
                    "members": chain_refs,
                    "slots": {"cell": chain_refs},
                    "pin_gap": 20,
                    "source": vcc_n,
                    "sink": gnd_n,
                })

        # 3d. 输入端分路接地电容（shunt+ / shunt-）
        for role_net, shunt_slot in ((in_p, "shunt+"), (in_n, "shunt-")):
            if not role_net or _is_rail(role_net, flag_templates) or role_net in bias_nets:
                continue
            shunt_refs: list[str] = []
            gnd_name = "GND"
            for ref, _pnum in sorted(net_pins.get(role_net, [])):
                if ref in claimed or ref not in passive_by_ref:
                    continue
                if not _is_cap_ref(ref):
                    continue
                pair = _two_pin_nets(ref, comp_pin_net)
                if pair is None or role_net not in pair:
                    continue
                other = pair[1] if pair[0] == role_net else pair[0]
                if is_gnd(other):
                    shunt_refs.append(ref)
                    gnd_name = other
            if shunt_refs:
                claimed.update(shunt_refs)
                children.append({
                    "label": f"{'/'.join(shunt_refs)} 输入分路",
                    "template": "series_parallel",
                    "members": shunt_refs,
                    "source": role_net,
                    "sink": gnd_name,
                    "at": shunt_slot,
                })

        # 3e. 输入端水平串联/偏置网络（最多 2 跳，如 R706 + R707 接 LP1）
        for role_net, at_slot in ((in_p, "in+"), (in_n, "in-")):
            if not role_net or _is_rail(role_net, flag_templates) or role_net in bias_nets:
                continue
            in_refs: list[str] = []
            frontier = [role_net]
            seen_nets = {role_net}
            far_candidates: list[str] = []
            for _depth in range(2):
                next_frontier: list[str] = []
                for cur_n in frontier:
                    for ref, _pnum in sorted(net_pins.get(cur_n, [])):
                        if ref in claimed or ref in in_refs or ref not in passive_by_ref:
                            continue
                        pair = _two_pin_nets(ref, comp_pin_net)
                        if pair is None or cur_n not in pair:
                            continue
                        other = pair[1] if pair[0] == cur_n else pair[0]
                        # 避免把另一级运放输出网吸进来
                        other_amps = {r for r, _ in net_pins.get(other, []) if r in opamp_refs and r != u.ref}
                        if other_amps and other not in bias_nets:
                            continue
                        in_refs.append(ref)
                        if not other or _is_rail(other, flag_templates) or other in bias_nets:
                            if other:
                                far_candidates.append(other)
                        elif len(net_pins.get(other, [])) <= 2:
                            far_candidates.append(other)
                            if other not in seen_nets:
                                seen_nets.add(other)
                                next_frontier.append(other)
                        else:
                            if other not in seen_nets:
                                seen_nets.add(other)
                                next_frontier.append(other)
                frontier = next_frontier
            if in_refs:
                claimed.update(in_refs)
                # 选一个外部端网作 source：优先偏置网/电源网，否则 1 脚端网，否则非 role_net
                src_net = ""
                for cand in far_candidates:
                    if cand in bias_nets or _is_rail(cand, flag_templates):
                        src_net = cand
                        break
                if not src_net:
                    # 找只在 in_refs 中出现 1 次且非 role_net 的网（如 S_IN）
                    net_deg: dict[str, int] = {}
                    for r in in_refs:
                        for n in _comp_nets(r, comp_pin_net):
                            net_deg[n] = net_deg.get(n, 0) + 1
                    leaves = [n for n, d in sorted(net_deg.items()) if d == 1 and n != role_net]
                    src_net = leaves[0] if leaves else (far_candidates[0] if far_candidates else "")
                child: dict[str, Any] = {
                    "label": f"{'/'.join(in_refs)} 输入网络",
                    "template": "series_parallel",
                    "members": sorted(in_refs),
                    "at": at_slot,
                }
                if src_net and src_net != role_net:
                    child["source"] = src_net
                    child["sink"] = role_net
                children.append(child)

        # 3f. 记录运放电源轨，供后面统一归集为独立 decoupling_row（避免塞在运放反馈/输入走廊内）
        for rail_net in (v_p, v_n):
            if rail_net and _is_vcc(rail_net, flag_templates) and rail_net not in opamp_supply_seen:
                opamp_supply_seen.add(rail_net)
                opamp_supply_rails.append(rail_net)

        opamp_groups[u.ref] = {
            "label": ulabel,
            "template": "opamp",
            "slots": {u.ref: "amp"},
            "children": children,
        }

    # Step 4: 找最长级联链作为主水平链
    best_chain: list[str] = []

    def _longest_from(node: str, visited: set[str]) -> list[str]:
        best = [node]
        for nxt in sorted(cascade_edges.get(node, [])):
            if nxt in visited:
                continue
            cand = [node] + _longest_from(nxt, visited | {nxt})
            if len(cand) > len(best) or (len(cand) == len(best) and cand < best):
                best = cand
        return best

    for u in sorted(opamps, key=lambda c: c.ref):
        cand = _longest_from(u.ref, {u.ref})
        if len(cand) > len(best_chain) or (len(cand) == len(best_chain) and cand < best_chain):
            best_chain = cand

    groups: list[dict[str, Any]] = []
    chain_set = set(best_chain)
    for idx, ref in enumerate(best_chain):
        g = dict(opamp_groups[ref])
        if idx == 0:
            g["place"] = "center"
        else:
            g["place"] = "right"
            g["align_to"] = opamp_groups[best_chain[idx - 1]]["label"]
            g["align"] = "amp"
        groups.append(g)

    for u in sorted(opamps, key=lambda c: c.ref):
        if u.ref in chain_set:
            continue
        g = dict(opamp_groups[u.ref])
        g["place"] = "below"
        groups.append(g)

    groups.extend(bias_groups)

    # 运放电源去耦电容统一放独立 decoupling_row（置于运放链下方，远离反馈与信号走线）
    for rail_net in opamp_supply_rails:
        rail_caps: list[str] = []
        for ref, _pnum in sorted(net_pins.get(rail_net, [])):
            if ref in claimed or ref not in passive_by_ref or not _is_cap_ref(ref):
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is not None and rail_net in pair:
                other = pair[1] if pair[0] == rail_net else pair[0]
                if is_gnd(other) and ref not in rail_caps:
                    rail_caps.append(ref)
        if rail_caps:
            claimed.update(rail_caps)
            groups.append({
                "label": f"{'/'.join(rail_caps)} 电源去耦",
                "template": "decoupling_row",
                "slots": {r: "cap" for r in rail_caps},
                "place": "below",
            })

    leftover = sorted(r for r in passive_by_ref if r not in claimed)
    if leftover:
        groups.append({
            "label": "外围元件",
            "template": "series_parallel",
            "members": leftover,
            "place": "below",
        })

    chain_text = " -> ".join(opamp_groups[r]["label"] for r in best_chain)
    notes = [
        f"自动推导运放模板分组：{len(opamps)} 级运放"
        + (f"（主级联链：{chain_text}）" if len(best_chain) >= 2 else "")
        + (f"，含 {len(bias_groups)} 组偏置分压" if bias_groups else "")
    ]
    return groups, notes


def _infer_boost_converter_group(
    chip: Any,
    passives: list[Any],
    comp_pin_net: dict[str, dict[str, str]],
    net_pins: dict[str, list[tuple[str, str]]],
    flag_templates: set[str] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """纯网表自动识别 Boost 升压开关电源拓扑（异步外置二极管 / 同步内置 VOUT）并推导 ``boost_converter`` 模板。"""
    from .symredraw import classify_pin_smps, detect_symbol_profile

    pin_pairs = [(str(p.number), str(getattr(p, "name", "") or "")) for p in chip.part.pins]
    if detect_symbol_profile(pin_pairs) != "smps":
        return [], []

    c_pnet = comp_pin_net.get(chip.ref, {})
    passive_by_ref = {c.ref: c for c in passives}

    pins_by_group: dict[str, list[tuple[str, str, str]]] = {}
    for p in chip.part.pins:
        pnum = str(p.number)
        pname = str(getattr(p, "name", "") or "")
        net = c_pnet.get(pnum, "")
        _side, _gr, _sr, glabel, _gap = classify_pin_smps(pname, pnum)
        pins_by_group.setdefault(glabel, []).append((pnum, pname, net))

    vin_net = next((n for _num, _nm, n in pins_by_group.get("vin", []) if n), "")
    sw_nets = [n for _num, _nm, n in pins_by_group.get("sw", []) if n]
    if not vin_net or not sw_nets:
        return [], []
    sw_net = sw_nets[0]

    # Boost 核心判据：2 脚功率电感 L* 连接 VIN <-> SW
    ind_ref = ""
    for ref, _pnum in sorted(net_pins.get(sw_net, [])):
        if ref not in passive_by_ref or not str(ref).upper().startswith("L"):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is not None and set(pair) == {vin_net, sw_net}:
            ind_ref = ref
            break
    if not ind_ref:
        return [], []

    # 识别输出网 VOUT：优先同步 Boost 芯片自带 VOUT 引脚，其次异步 Boost 整流二极管 D*(SW <-> VOUT)
    rect_diode = ""
    sync_vout = False
    vout_net = next(
        (n for _num, _nm, n in pins_by_group.get("vout", []) if n and n not in (vin_net, sw_net) and not is_gnd(n)),
        "",
    )
    if vout_net:
        sync_vout = True
    else:
        for ref, _pnum in sorted(net_pins.get(sw_net, [])):
            if ref not in passive_by_ref or not str(ref).upper().startswith("D"):
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or sw_net not in pair:
                continue
            other = pair[1] if pair[0] == sw_net else pair[0]
            if other and other != vin_net and not is_gnd(other):
                rect_diode = ref
                vout_net = other
                break
    if not vout_net:
        return [], []

    bst_net = next((n for _num, _nm, n in pins_by_group.get("bst", []) if n), "")
    fb_net = next((n for _num, _nm, n in pins_by_group.get("fb", []) if n), "")
    vcc_net = next((n for _num, _nm, n in pins_by_group.get("vcc", []) if n), "")
    gnd_net = next((n for _num, _nm, n in pins_by_group.get("gnd", []) if n and is_gnd(n)), "GND")

    claimed: set[str] = {chip.ref, ind_ref}
    if rect_diode:
        claimed.add(rect_diode)

    # 1. BST 自举支路（同步 Boost 如 TPS61088）
    bst_series: list[str] = []
    if bst_net:
        direct_bst = [
            ref for ref, _ in sorted(net_pins.get(bst_net, []))
            if ref in passive_by_ref and ref not in claimed
            and (pair := _two_pin_nets(ref, comp_pin_net)) is not None
            and set(pair) == {bst_net, sw_net}
        ]
        if direct_bst:
            bst_series = [direct_bst[0]]
            claimed.add(direct_bst[0])
        else:
            for r1, _ in sorted(net_pins.get(bst_net, [])):
                if r1 not in passive_by_ref or r1 in claimed:
                    continue
                p1 = _two_pin_nets(r1, comp_pin_net)
                if p1 is None or bst_net not in p1:
                    continue
                mid = p1[1] if p1[0] == bst_net else p1[0]
                if not mid or mid == sw_net or is_gnd(mid):
                    continue
                r2_hits = [
                    r2 for r2, _ in sorted(net_pins.get(mid, []))
                    if r2 in passive_by_ref and r2 not in claimed and r2 != r1
                    and (p2 := _two_pin_nets(r2, comp_pin_net)) is not None
                    and set(p2) == {mid, sw_net}
                ]
                if r2_hits:
                    bst_series = [r1, r2_hits[0]]
                    claimed.update(bst_series)
                    break

    # 2. FB 反馈分压网络（VOUT <-> FB <-> GND + 可选 Cff）
    fb_top = ""
    fb_bot = ""
    fb_cff = ""
    if fb_net:
        for ref, _ in sorted(net_pins.get(fb_net, [])):
            if ref in claimed or ref not in passive_by_ref:
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or fb_net not in pair:
                continue
            other = pair[1] if pair[0] == fb_net else pair[0]
            if other == vout_net:
                if _is_resistor_ref(ref) and not fb_top:
                    fb_top = ref
                elif _is_cap_ref(ref) and not fb_cff:
                    fb_cff = ref
            elif is_gnd(other) and _is_resistor_ref(ref) and not fb_bot:
                fb_bot = ref
        for r_fb in (fb_top, fb_bot, fb_cff):
            if r_fb:
                claimed.add(r_fb)

    # 3. 输入电容 Cin（VIN <-> GND）与输出电容 Cout（VOUT <-> GND）
    cin: list[str] = []
    for ref, _ in sorted(net_pins.get(vin_net, [])):
        if ref in claimed or ref not in passive_by_ref or not _is_cap_ref(ref):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is not None and vin_net in pair:
            other = pair[1] if pair[0] == vin_net else pair[0]
            if is_gnd(other) and ref not in cin:
                cin.append(ref)
    cin.sort(key=lambda r: (_parse_cap_farads(passive_by_ref[r].value), r))
    claimed.update(cin)

    cout: list[str] = []
    for ref, _ in sorted(net_pins.get(vout_net, [])):
        if ref in claimed or ref not in passive_by_ref or not _is_cap_ref(ref):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is not None and vout_net in pair:
            other = pair[1] if pair[0] == vout_net else pair[0]
            if is_gnd(other) and ref not in cout:
                cout.append(ref)
    claimed.update(cout)

    # 4. VCC / VREG 内部 LDO 旁路电容
    vcc_caps: list[str] = []
    if vcc_net:
        for ref, _ in sorted(net_pins.get(vcc_net, [])):
            if ref in claimed or ref not in passive_by_ref or not _is_cap_ref(ref):
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is not None and vcc_net in pair:
                other = pair[1] if pair[0] == vcc_net else pair[0]
                if is_gnd(other) and ref not in vcc_caps:
                    vcc_caps.append(ref)
        claimed.update(vcc_caps)

    # 5. 左侧控制脚外围（EN / FSW / MODE / SS / COMP 串联 RC / ILIM）
    ctrl_branches: list[dict[str, Any]] = []
    for pnum, pname, pnet in pins_by_group.get("ctrl", []):
        if not pnet or _is_rail(pnet, flag_templates) or pnet in (vin_net, vout_net, vcc_net, sw_net):
            continue
        tops: list[tuple[str, str]] = []
        bots: list[str] = []
        series_shunt: tuple[str, str, str] | None = None
        for ref, _ in sorted(net_pins.get(pnet, [])):
            if ref in claimed or ref not in passive_by_ref:
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or pnet not in pair:
                continue
            other = pair[1] if pair[0] == pnet else pair[0]
            if is_gnd(other):
                bots.append(ref)
            elif other:
                if (series_shunt is None
                        and not _is_rail(other, flag_templates)
                        and other not in (vin_net, vout_net, vcc_net, sw_net)):
                    mid_peers = [
                        r2 for r2, _ in sorted(net_pins.get(other, []))
                        if r2 != ref and r2 in passive_by_ref and r2 not in claimed
                    ]
                    if len(mid_peers) == 1 and len(net_pins.get(other, [])) == 2:
                        p2 = _two_pin_nets(mid_peers[0], comp_pin_net)
                        if p2 is not None and other in p2:
                            o2 = p2[1] if p2[0] == other else p2[0]
                            if is_gnd(o2):
                                series_shunt = (ref, mid_peers[0], other)
                                continue
                tops.append((ref, other))
        if series_shunt is not None:
            r1, r2, mid = series_shunt
            claimed.update([r1, r2])
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "series_shunt", "top_ref": r1, "bot_ref": r2, "mid_net": mid,
            })
        elif tops and bots:
            tref, tnet = tops[0]
            bref = bots[0]
            claimed.update([tref, bref])
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "divider", "top_ref": tref, "bot_ref": bref, "top_net": tnet,
            })
        elif bots:
            bref = bots[0]
            claimed.add(bref)
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "shunt", "bot_ref": bref,
            })
        elif tops:
            tref, tnet = tops[0]
            claimed.add(tref)
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "pull", "top_ref": tref, "top_net": tnet,
            })

    # 6. 右侧状态输出上拉（PGOOD / PG）
    pgood_pulls: list[dict[str, Any]] = []
    for pnum, pname, pnet in pins_by_group.get("status", []):
        if not pnet or _is_rail(pnet, flag_templates):
            continue
        for ref, _ in sorted(net_pins.get(pnet, [])):
            if ref in claimed or ref not in passive_by_ref or not _is_resistor_ref(ref):
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or pnet not in pair:
                continue
            other = pair[1] if pair[0] == pnet else pair[0]
            if other and not is_gnd(other):
                claimed.add(ref)
                pgood_pulls.append({
                    "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                    "ref": ref, "pull_net": other,
                })
                break

    members = [chip.ref] + sorted(r for r in claimed if r != chip.ref)
    boost_group: dict[str, Any] = {
        "label": f"{chip.ref} Boost 升压电源",
        "template": "boost_converter",
        "place": "center",
        "members": members,
        "boost_roles": {
            "chip": chip.ref,
            "vin_net": vin_net,
            "sw_net": sw_net,
            "vout_net": vout_net,
            "bst_net": bst_net,
            "fb_net": fb_net,
            "vcc_net": vcc_net,
            "gnd_net": gnd_net,
            "inductor": ind_ref,
            "rect_diode": rect_diode,
            "sync_vout": sync_vout,
            "bst_series": bst_series,
            "fb_top": fb_top,
            "fb_bot": fb_bot,
            "fb_cff": fb_cff,
            "cin": cin,
            "cout": cout,
            "vcc_caps": vcc_caps,
            "ctrl_branches": ctrl_branches,
            "pgood_pulls": pgood_pulls,
        },
    }
    mode_tag = "同步" if sync_vout else f"异步 D={rect_diode}"
    groups = [boost_group]
    notes = [
        f"自动推导 Boost 升压电源功率流模板：{chip.ref}（{mode_tag}，L={ind_ref}，"
        f"Cin={len(cin)}、Cout={len(cout)}、控制支路={len(ctrl_branches)}）"
    ]

    rem = [c for c in passives if c.ref not in claimed]
    if rem:
        extra_decs = [c for c in rem if _is_decoupling_cap(c, comp_pin_net, flag_templates)]
        if extra_decs:
            groups.append({
                "label": "辅助去耦电容",
                "template": "decoupling_row",
                "place": "below",
                "members": [c.ref for c in extra_decs],
                "slots": {c.ref: "cap" for c in extra_decs},
            })
            claimed.update(c.ref for c in extra_decs)
        rem2 = [c for c in rem if c.ref not in claimed]
        if rem2:
            groups.append({
                "label": "辅助外围",
                "template": "passive_row",
                "place": "below",
                "members": [c.ref for c in rem2],
                "slots": {c.ref: "part" for c in rem2},
            })
    return groups, notes


def _is_aux_ic_comp(
    comp: Any,
    comp_pin_net: dict[str, dict[str, str]],
    flag_templates: set[str] | None = None,
) -> bool:
    """判断是否为辅助稳压器 / 电压基准源小芯片（如 TPS7A2033 / AMS1117 / REF2925）。"""
    ref = str(comp.ref or "").upper()
    if not ref.startswith(("U", "VR", "REG")):
        return False
    n_pins = len(comp.part.pins)
    if n_pins < 3 or n_pins > 7:
        return False
    val = f"{comp.value or ''} {getattr(comp.part, 'part_id', '')}".upper()
    if any(k in val for k in (
        "TPS7", "AMS1117", "LM1117", "LD390", "XC620", "ME621", "RT901",
        "LDO", "REG", "REF29", "REF30", "REF31", "REF50", "TL431", "LM4040", "VREF",
    )):
        return True
    # 拓扑兜底：3~5 脚 U* 芯片若引脚全接电源/地/参考电源名（如 VREF / DVDD / VDD_LDO），视为辅助电源芯片
    pnet = comp_pin_net.get(comp.ref, {})
    has_gnd = any(is_gnd(n) for n in pnet.values())
    has_pwr = any(_is_vcc(n, flag_templates) for n in pnet.values())
    non_rail = [n for n in pnet.values() if n and not _is_rail(n, flag_templates)]
    if has_gnd and has_pwr and len(non_rail) <= 1:
        return True
    return False


def _infer_single_ic_groups(
    chip: Any,
    passives: list[Any],
    headers: list[Any],
    comp_pin_net: dict[str, dict[str, str]],
    net_pins: dict[str, list[tuple[str, str]]],
    flag_templates: set[str] | None,
    patterns: list[Any],
    aux_ics: list[Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    small_ic = len(chip.part.pins) <= SMALL_IC_MAX_PINS
    chip_sig_nets = {
        n for n in _comp_nets(chip.ref, comp_pin_net)
        if n and not _is_rail(n, flag_templates)
    }
    claimed: set[str] = {chip.ref}
    passive_by_ref = {c.ref: c for c in passives}
    header_refs = {h.ref for h in headers}
    children: list[dict[str, Any]] = []

    chip_pin_side: dict[str, str] = {}
    for p in chip.part.pins:
        lx = getattr(p, "local_x", None)
        if lx is None:
            lx = p.x - chip.part.x
        chip_pin_side[str(p.number)] = "left" if lx < 0 else "right"

    # 0. 辅助小芯片（LDO 稳压器 / 电压基准源，如 TPS7A2033 / REF2925）及其输入/输出电容
    aux_list = sorted(aux_ics or [], key=lambda c: c.ref)
    aux_refs = {a.ref for a in aux_list}
    for aux in aux_list:
        if aux.ref in claimed:
            continue
        claimed.add(aux.ref)
        aux_pnet = comp_pin_net.get(aux.ref, {})
        aux_nets = {n for n in aux_pnet.values() if n and not is_gnd(n)}
        # 区分输出网（通常是未接外部总线/连接器或专供局部的网，如 DVDD_3V3 / VDD_LDO / VREF）
        # 与输入电源网（如 +5V）
        in_nets: set[str] = set()
        out_nets: set[str] = set()
        for p in aux.part.pins:
            n = aux_pnet.get(str(p.number), "")
            if not n or is_gnd(n):
                continue
            pname = str(p.name or "").upper()
            if any(k in pname for k in ("OUT", "VOUT", "VREF")) and "IN" not in pname:
                out_nets.add(n)
            elif any(k in pname for k in ("IN", "VIN", "EN", "VDD", "VCC")):
                in_nets.add(n)
        # 若引脚名未能区分，用网络特征补判
        for n in aux_nets:
            if n not in in_nets and n not in out_nets:
                if n.upper() in ("+5V", "5V", "VIN", "VBUS", "VBAT"):
                    in_nets.add(n)
                else:
                    out_nets.add(n)
        out_nets -= in_nets
        # 吸附输出电容（专属该输出网 <-> GND/AGND）与输入电容（最多 2 颗）
        cin_caps: list[str] = []
        cout_caps: list[str] = []
        for ref in sorted(passive_by_ref):
            if ref in claimed or not _is_cap_ref(ref):
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None:
                continue
            na, nb = pair
            other = nb if is_gnd(na) else (na if is_gnd(nb) else "")
            if not other:
                continue
            if other in out_nets and len(cout_caps) < 2:
                cout_caps.append(ref)
            elif other in in_nets and len(cin_caps) < 2:
                # 若输入网也是主芯片的供电网，且总去耦电容超过 1 颗，只给辅助芯片分 1 颗输入电容
                if len(cin_caps) < 1 or other not in _comp_nets(chip.ref, comp_pin_net):
                    cin_caps.append(ref)
        claimed.update(cin_caps)
        claimed.update(cout_caps)
        slots_map: dict[str, str] = {aux.ref: "regulator"}
        for r in cin_caps:
            slots_map[r] = "cin"
        for r in cout_caps:
            slots_map[r] = "cout"
        # 仅当输出网是模拟参考/局部信号（非电源轨名如 DVDD/VDD/VCC）时贴主芯片侧边，
        # 否则（如 LDO 输出 DVDD_3V3 / VDD_LDO）优先放芯片上方，不与密集信号脚抢内圈。
        sig_out_sides = [
            chip_pin_side.get(pnum, "")
            for on in out_nets
            if not _is_rail(on, flag_templates) and not any(
                k in on.upper() for k in ("VDD", "VCC", "3V3", "5V", "PWR")
            )
            for r_pin, pnum in net_pins.get(on, [])
            if r_pin == chip.ref
        ]
        if sig_out_sides:
            aux_place = "left" if sig_out_sides.count("left") > sig_out_sides.count("right") else "right"
        else:
            aux_place = "above"
        children.append({
            "label": f"{aux.ref} 电源基准",
            "template": "ldo_3pin",
            "slots": slots_map,
            "place": aux_place,
            "priority": 85,
        })

    # 1. 晶振组（来自 patterns.detect_patterns）
    for pat in patterns:
        if pat.kind != "crystal":
            continue
        parts = [r for r in pat.parts if r in passive_by_ref and r not in claimed]
        if len(parts) == 3:
            claimed.update(parts)
            children.append({
                "label": f"{parts[0]} 晶振",
                "template": "crystal_2pin",
                "members": parts,
            })

    # 1b. 复位块（1 颗上拉电阻 VCC <-> net + 按键 SW* 与电容 C* 并联 net <-> GND）
    for ref in sorted(passive_by_ref):
        if ref in claimed or not str(ref).upper().startswith(("SW", "KEY", "BTN")):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is None:
            continue
        na, nb = pair
        rst_net = nb if is_gnd(na) else (na if is_gnd(nb) else "")
        if not rst_net or rst_net not in chip_sig_nets:
            continue
        pull_rs = [
            r for r, _ in net_pins.get(rst_net, [])
            if r in passive_by_ref and r not in claimed and _is_resistor_ref(r)
            and any(_is_vcc(n, flag_templates) for n in _comp_nets(r, comp_pin_net))
        ]
        shunt_cs = [
            r for r, _ in net_pins.get(rst_net, [])
            if r in passive_by_ref and r not in claimed and _is_cap_ref(r)
            and any(is_gnd(n) for n in _comp_nets(r, comp_pin_net))
        ]
        if len(pull_rs) == 1 and len(shunt_cs) == 1:
            rst_members = [pull_rs[0], ref, shunt_cs[0]]
            claimed.update(rst_members)
            children.append({
                "label": f"{rst_net} 复位",
                "template": "reset_block",
                "slots": {
                    pull_rs[0]: "pullup",
                    ref: "button",
                    shunt_cs[0]: "cap",
                },
                "priority": 90,
            })

    # 1c. LED 支路（来自 patterns.detect_patterns：限流电阻 + LED）
    for pat in patterns:
        if pat.kind != "led_branch":
            continue
        parts = [r for r in pat.parts if r in passive_by_ref and r not in claimed]
        if len(parts) != 2:
            continue
        r_ref = next((r for r in parts if _is_resistor_ref(r)), "")
        d_ref = next((r for r in parts if r != r_ref), "")
        if not r_ref or not d_ref:
            continue
        claimed.update(parts)
        led_nets = {
            n for r in parts for n in _comp_nets(r, comp_pin_net)
            if n and not _is_rail(n, flag_templates)
        }
        led_child: dict[str, Any] = {
            "label": f"{d_ref} 指示灯",
            "template": "led_branch",
            "slots": {r_ref: "resistor", d_ref: "led"},
            "priority": 60,
        }
        if not (led_nets & chip_sig_nets):
            # 纯电源指示灯（VCC -> LED -> R -> GND）：不落入 keep 原地不动，统一放下方
            led_child["place"] = "below"
        children.append(led_child)

    # 2. 电源去耦电容（VCC <-> GND 且不碰芯片信号网）
    dec_caps: list[str] = []
    dec_vcc_nets: set[str] = set()
    for ref in sorted(passive_by_ref):
        if ref in claimed or not _is_cap_ref(ref):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is None:
            continue
        na, nb = pair
        if _is_vcc(na, flag_templates) and is_gnd(nb):
            dec_caps.append(ref)
            dec_vcc_nets.add(na)
        elif _is_vcc(nb, flag_templates) and is_gnd(na):
            dec_caps.append(ref)
            dec_vcc_nets.add(nb)
    if dec_caps:
        claimed.update(dec_caps)
        # 去耦电容只接电源/GND、无需连回主芯片信号脚：统一放到芯片下方（远离左右密集信号走廊），
        # 并设较低优先级（35），先让晶振/复位/串联链/信号外设占满芯片近身位置。
        dec_child: dict[str, Any] = {
            "label": f"{'/'.join(dec_caps)} 电源去耦",
            "template": "decoupling_row",
            "slots": {r: "cap" for r in dec_caps},
            "place": "below",
            "priority": 35,
        }
        children.append(dec_child)

    # 2.5 差分双轨滤波/去耦二级分区（diff_filter）：
    #     跨接并联件（如 C1||C2 或 C28）+ 两端外接支路（如 C3/C4 或 R26/R27），
    #     先聚成刚体 Fragment 再由容器整体旋转/镜像/平移。
    def _extract_diff_filters() -> None:
        df_idx = 0
        while True:
            rem_pairs: dict[str, tuple[str, str]] = {}
            n2r: dict[str, list[str]] = {}
            bridges: dict[tuple[str, str], list[str]] = {}
            for ref in sorted(passive_by_ref):
                if ref in claimed or ref in header_refs:
                    continue
                pair = _two_pin_nets(ref, comp_pin_net)
                if pair is None:
                    continue
                na, nb = pair
                rem_pairs[ref] = (na, nb)
                n2r.setdefault(na, []).append(ref)
                n2r.setdefault(nb, []).append(ref)
                if not _is_rail(na, flag_templates) and not _is_rail(nb, flag_templates):
                    key = (na, nb) if na <= nb else (nb, na)
                    bridges.setdefault(key, []).append(ref)
            picked = None
            for (na, nb), b_refs in sorted(
                bridges.items(), key=lambda kv: (-len(kv[1]), kv[0]),
            ):
                b_set = set(b_refs)
                local_claimed = set(b_set)

                def _walk(start_n: str) -> list[str]:
                    arm: list[str] = []
                    cur = start_n
                    while True:
                        cands = sorted(r for r in n2r.get(cur, []) if r not in local_claimed)
                        if len(cands) != 1:
                            break
                        r0 = cands[0]
                        pa, pb = rem_pairs[r0]
                        nxt = pb if pa == cur else pa
                        local_claimed.add(r0)
                        arm.append(r0)
                        if _is_rail(nxt, flag_templates) or nxt in chip_sig_nets:
                            break
                        cur = nxt
                    return arm

                arm_a = _walk(na)
                arm_b = _walk(nb)
                if not arm_a or not arm_b:
                    continue
                # 差分双轨对称性校验：两端支路远端需同属「接地去耦」（如 C3/C4->GND）
                # 或同属「接芯片信号」（如 R26/R27->OUTN/OUTP），避免把单端串联链
                # （一端 GND、一端芯片信号，如 R8-R30-R5）误判为差分滤波。
                def _arm_far_net(start_n: str, arm: list[str]) -> str:
                    cur = start_n
                    for r_step in arm:
                        pa, pb = rem_pairs[r_step]
                        cur = pb if pa == cur else pa
                    return cur

                far_a = _arm_far_net(na, arm_a)
                far_b = _arm_far_net(nb, arm_b)
                sym_gnd = is_gnd(far_a) and is_gnd(far_b)
                sym_sig = (far_a in chip_sig_nets) and (far_b in chip_sig_nets)
                if not (sym_gnd or sym_sig):
                    continue
                all_refs = sorted(b_set | set(arm_a) | set(arm_b))
                touched_chip_nets = {
                    n for r in all_refs for n in rem_pairs[r] if n in chip_sig_nets
                }
                if len(touched_chip_nets) < 2:
                    continue
                picked = (na, nb, all_refs, touched_chip_nets)
                break
            if picked is None:
                break
            na, nb, all_refs, touched_chip_nets = picked
            claimed.update(all_refs)
            df_idx += 1
            df_sides = [
                chip_pin_side.get(pnum, "")
                for tn in touched_chip_nets
                for r_pin, pnum in net_pins.get(tn, [])
                if r_pin == chip.ref
            ]
            df_child: dict[str, Any] = {
                "label": f"{na}/{nb} 差分滤波" if df_idx == 1 else f"差分滤波{df_idx}",
                "template": "diff_filter",
                "members": all_refs,
                "priority": 94,
            }
            if df_sides:
                df_child["place"] = "left" if df_sides.count("left") >= df_sides.count("right") else "right"
            children.append(df_child)

    _extract_diff_filters()

    # 3. VCC -> ... -> GND 竖直定时/分压串联链（如 NE555 的 R701->R702->RV71->C703，
    #    或 SGM5100 的 MODE 引脚 R1->R2 2电阻分压）
    chain_idx = 0
    chain_pin_sides: set[str] = set()

    while True:
        unclaimed_list = [c for r, c in passive_by_ref.items() if r not in claimed]
        chains = _find_vcc_gnd_chains(
            unclaimed_list, comp_pin_net, flag_templates,
            require_nets=chip_sig_nets, min_len=3,
            allow_pot_len2=True, allow_divider_len2=True,
        )
        if not chains:
            break
        chain_refs, vcc_n, gnd_n = chains[0]
        claimed.update(chain_refs)
        chain_nets = {n for r in chain_refs for n in _comp_nets(r, comp_pin_net) if n in chip_sig_nets}
        for n in chain_nets:
            for r_pin, pnum in net_pins.get(n, []):
                if r_pin == chip.ref and pnum in chip_pin_side:
                    chain_pin_sides.add(chip_pin_side[pnum])
        chain_idx += 1
        label = "定时分压链" if chain_idx == 1 else f"定时分压链{chain_idx}"
        children.append({
            "label": label,
            "template": "series_chain",
            "members": chain_refs,
            "slots": {"cell": chain_refs},
            "pin_gap": 20,
            "source": vcc_n,
            "sink": gnd_n,
            "priority": 86,
        })

    # 3.5 GND 端接的水平输入/反馈串联链（如全差分运放的 GND->R8->R30->R5、GND->R4->R31->R7）
    sig_chain_idx = 0
    while True:
        rem_pairs2: dict[str, tuple[str, str]] = {}
        n2r2: dict[str, list[str]] = {}
        for ref in sorted(passive_by_ref):
            if ref in claimed or ref in header_refs:
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is not None:
                rem_pairs2[ref] = pair
                n2r2.setdefault(pair[0], []).append(ref)
                n2r2.setdefault(pair[1], []).append(ref)
        header_sig_nets = {
            n for h_r in header_refs
            for n in _comp_nets(h_r, comp_pin_net)
            if n and not _is_rail(n, flag_templates) and n not in chip_sig_nets
        }
        best_sig_chain: tuple[list[str], str, str] | None = None
        for ref in sorted(rem_pairs2):
            na, nb = rem_pairs2[ref]
            if (is_gnd(na) or na in header_sig_nets) and not _is_rail(nb, flag_templates):
                gnd_n, cur = na, nb
            elif (is_gnd(nb) or nb in header_sig_nets) and not _is_rail(na, flag_templates):
                gnd_n, cur = nb, na
            else:
                continue
            path = [ref]
            visited_n = {gnd_n, cur}
            end_net = cur
            while True:
                nxts = sorted(r for r in n2r2.get(cur, []) if r not in path)
                if len(nxts) != 1:
                    break
                r_next = nxts[0]
                pa, pb = rem_pairs2[r_next]
                other = pb if pa == cur else pa
                if other in visited_n or _is_rail(other, flag_templates):
                    break
                path.append(r_next)
                visited_n.add(other)
                cur = other
                end_net = other
            if len(path) >= 2 and end_net in chip_sig_nets:
                if best_sig_chain is None or len(path) > len(best_sig_chain[0]):
                    best_sig_chain = (path, gnd_n, end_net)
        if best_sig_chain is None:
            break
        s_refs, gnd_n, end_net = best_sig_chain
        claimed.update(s_refs)
        sig_chain_idx += 1
        sc_sides = [
            chip_pin_side.get(pnum, "")
            for r_s in s_refs
            for n_s in _comp_nets(r_s, comp_pin_net)
            if n_s in chip_sig_nets
            for r_pin, pnum in net_pins.get(n_s, [])
            if r_pin == chip.ref
        ]
        sc_child: dict[str, Any] = {
            "label": f"输入反馈链{sig_chain_idx}",
            "template": "series_parallel",
            "members": s_refs,
            "source": gnd_n,
            "sink": end_net,
            "axis": "x",
            "pin_gap": 14,
            "priority": 92 - sig_chain_idx,
        }
        if sc_sides:
            sc_child["place"] = "left" if sc_sides.count("left") >= sc_sides.count("right") else "right"
        children.append(sc_child)

    # 4. 排针 / 同轴 / USB 连接器
    header_side_map: dict[str, str] = {}
    for h in sorted(headers, key=lambda c: c.ref):
        if h.ref in claimed:
            continue
        claimed.add(h.ref)
        h_nets = {n for n in _comp_nets(h.ref, comp_pin_net) if n and not _is_rail(n, flag_templates)}
        left_hits = sum(
            1
            for n in (h_nets & chip_sig_nets)
            for r_pin, pnum in net_pins.get(n, [])
            if r_pin == chip.ref and chip_pin_side.get(pnum) == "left"
        )
        right_hits = sum(
            1
            for n in (h_nets & chip_sig_nets)
            for r_pin, pnum in net_pins.get(n, [])
            if r_pin == chip.ref and chip_pin_side.get(pnum) == "right"
        )
        if left_hits == 0 and right_hits == 0:
            # 经 1~2 级无源件连到芯片某侧引脚时（如 SMA -> R31 -> U2.-IN、U10 -> R12 -> U9.9）
            for n in h_nets:
                for r_nbr, _ in net_pins.get(n, []):
                    if r_nbr in passive_by_ref:
                        for n2 in _comp_nets(r_nbr, comp_pin_net):
                            for r_pin, pnum in net_pins.get(n2, []):
                                if r_pin == chip.ref:
                                    if chip_pin_side.get(pnum) == "left":
                                        left_hits += 1
                                    elif chip_pin_side.get(pnum) == "right":
                                        right_hits += 1
        on_left = left_hits > right_hits
        h_side = "left" if on_left else "right"
        header_side_map[h.ref] = h_side
        tpl_h = "header_pins_right" if on_left else "header_pins_left"
        h_child: dict[str, Any] = {
            "label": f"{h.ref} 接口",
            "template": tpl_h,
            "slots": {h.ref: "pins"},
            "place": h_side,
            "priority": 75,
        }
        # 接口/排针统一贴所在侧边框（避免挤入内圈与串联电阻/电容打架）
        h_child["strict"] = True
        children.append(h_child)

    # 5. 其余外围无源件
    diff_filter_sides = {
        ch.get("place") for ch in children
        if ch.get("template") == "diff_filter" and ch.get("place")
    }
    for ref in sorted(passive_by_ref):
        if ref in claimed or ref in header_refs:
            continue
        comp = passive_by_ref[ref]
        claimed.add(ref)
        if len(comp.part.pins) == 2:
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is not None:
                na, nb = pair
                # 芯片信号网放 source，远端（外部端口 / GND）放 sink
                if nb in chip_sig_nets and na not in chip_sig_nets:
                    src, sink = nb, na
                else:
                    src, sink = na, nb
                child: dict[str, Any] = {
                    "label": ref,
                    "template": "series_parallel",
                    "members": [ref],
                    "source": src,
                    "sink": sink,
                }
                # 单芯片脚外伸端口件（如 C704: UO1_SQ -> S_IN）或单脚上下拉电阻标 radial；
                # 若独立单脚滤波电容（如 C702: CONT -> GND）与高竖链或差分滤波器同侧，不抢占 radial。
                chip_pins_on_src = [p for r, p in net_pins.get(src, []) if r == chip.ref]
                if src in chip_sig_nets and len(chip_pins_on_src) == 1:
                    other_passives_on_src = [
                        r for r, _ in net_pins.get(src, [])
                        if r != chip.ref and r != ref
                    ]
                    p_side = chip_pin_side.get(chip_pins_on_src[0], "")
                    if len(net_pins.get(sink, [])) <= 1:
                        child["radial"] = True
                    elif _is_resistor_ref(ref) and _is_rail(sink, flag_templates) and not other_passives_on_src:
                        child["axis"] = "x"
                        child["radial"] = True
                    elif _is_cap_ref(ref) and is_gnd(sink) and not other_passives_on_src:
                        if small_ic and p_side and p_side in chain_pin_sides:
                            child["place"] = "below"
                        elif p_side and p_side in diff_filter_sides:
                            # 与差分滤波器同侧时（如 ADA4937 的 C7 与 R26/R27/C28）：
                            # 竖放排在差分滤波器旁，不抢占其内圈中心位
                            child["axis"] = "y"
                            child["place"] = p_side
                            child["priority"] = 78
                        else:
                            child["radial"] = True
                elif src not in chip_sig_nets and sink not in chip_sig_nets:
                    # 未直连主芯片的串联件（如 USB 电源保险丝 F1: VCC <-> +5V）：
                    # 统一放芯片下方电源区，避免挤进左右信号走廊阻塞主芯片到接口的连线。
                    child["place"] = "below"
                    child["priority"] = 55
                children.append(child)
                continue
        branch_child: dict[str, Any] = {
            "label": ref,
            "template": "pin_branch",
            "members": [ref],
            "slots": {ref: "cell"},
        }
        # 2 脚件一端接主芯片信号网、另一端悬空（如 ADS1256 的 6 颗 SPI 串联匹配电阻）：
        # 标为 radial，严格对齐各自芯片脚并自动水平错位扇出，不抢占普通侧位。
        if len(comp.part.pins) == 2:
            c_sigs = [n for n in _comp_nets(ref, comp_pin_net) if n in chip_sig_nets]
            if len(c_sigs) == 1:
                chip_pins_on = [p for r, p in net_pins.get(c_sigs[0], []) if r == chip.ref]
                if len(chip_pins_on) == 1:
                    branch_child["radial"] = True
        children.append(branch_child)

    container: dict[str, Any] = {
        "label": f"{chip.ref} 核心",
        "template": "chip_container",
        "place": "center",
        "members": [chip.ref],
        "slots": {chip.ref: "chip"},
        "children": children,
    }
    # 小芯片（<=16脚）或无大型排针且内部连接外围器件的信号网较少（<=12条，如 ADC/全差分运放）时默认导线直连；
    # 带大型排针（>=10脚，如 MCU 最小系统 J1/J2）的大芯片保持网名标签，但贴身局部子块
    # （晶振、复位、单脚上下拉电阻如 BOOT0）通过 direct_nets 用导线直连芯片脚。
    internal_sig_nets = {
        n for n in chip_sig_nets
        if any(r != chip.ref for r, _ in net_pins.get(n, []))
    }
    has_big_header = any(len(h.part.pins) >= 10 for h in headers)
    use_wire_direct = small_ic or (
        not has_big_header and len(internal_sig_nets) <= 12 and len(children) <= 14
    )
    fanout_sig_nets = chip_sig_nets - internal_sig_nets
    if use_wire_direct:
        container["wire_direct"] = True
        # 芯片带有大量单脚信号端口扇出（如拆分区后的 MCU/ADC）时，预留 75 单位扇出走廊，
        # 让 35~45 单位扇出线与外围电路之间保持清晰留白；中大芯片留 50，小芯片留 40。
        if len(fanout_sig_nets) >= 4:
            container["side_gap"] = 75
            container["ring_gap"] = 60
        elif len(chip.part.pins) >= 16:
            container["side_gap"] = 50
            container["ring_gap"] = 45
        else:
            container["side_gap"] = 30
            container["ring_gap"] = 30
    else:
        if len(fanout_sig_nets) >= 4:
            container["side_gap"] = 75
            container["ring_gap"] = 60
        local_direct: set[str] = set()
        for ch in children:
            tpl_c = str(ch.get("template") or "")
            if tpl_c not in ("crystal_2pin", "reset_block") and not ch.get("radial"):
                continue
            ch_refs = list(ch.get("members") or []) + list((ch.get("slots") or {}).keys())
            for r_ch in ch_refs:
                for n_ch in _comp_nets(r_ch, comp_pin_net):
                    if n_ch in chip_sig_nets:
                        # 跳过同时连到大排针的共享总线网（如 PC13），只直连纯局部控制网
                        if not any(r_n in header_refs for r_n, _ in net_pins.get(n_ch, [])):
                            local_direct.add(n_ch)
        if local_direct:
            container["direct_nets"] = sorted(local_direct)

    note = (
        f"自动推导芯片容器模板：{chip.ref}（{len(chip.part.pins)} 脚"
        + ("，默认直连" if use_wire_direct else "")
        + f"），共 {len(children)} 个子块"
    )
    return [container], [note]


def _parse_cap_farads(value: str) -> float:
    """粗略解析电容值（用于输入电容排序：小容值高频电容最靠近 VIN 引脚）。"""
    s = str(value or "").strip().lower()
    m = re.search(r"(\d+(?:\.\d+)?)\s*(pf|nf|uf|µf|μf|mf|f)", s)
    if not m:
        return 1e-6
    val = float(m.group(1))
    unit = m.group(2)
    scale = {"pf": 1e-12, "nf": 1e-9, "uf": 1e-6, "µf": 1e-6, "μf": 1e-6, "mf": 1e-3, "f": 1.0}
    return val * scale.get(unit, 1e-6)


def _infer_buck_converter_group(
    chip: Any,
    passives: list[Any],
    comp_pin_net: dict[str, dict[str, str]],
    net_pins: dict[str, list[tuple[str, str]]],
    flag_templates: set[str] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """纯网表自动识别 Buck 开关电源拓扑并推导 ``buck_converter`` 功率流模板。"""
    from .symredraw import classify_pin_smps, detect_symbol_profile

    pin_pairs = [(str(p.number), str(getattr(p, "name", "") or "")) for p in chip.part.pins]
    if detect_symbol_profile(pin_pairs) != "smps":
        return [], []

    c_pnet = comp_pin_net.get(chip.ref, {})
    passive_by_ref = {c.ref: c for c in passives}

    # 按 SMPS 引脚角色归类芯片引脚与对应网络
    pins_by_group: dict[str, list[tuple[str, str, str]]] = {}
    for p in chip.part.pins:
        pnum = str(p.number)
        pname = str(getattr(p, "name", "") or "")
        net = c_pnet.get(pnum, "")
        _side, _gr, _sr, glabel, _gap = classify_pin_smps(pname, pnum)
        pins_by_group.setdefault(glabel, []).append((pnum, pname, net))

    sw_nets = [n for _num, _nm, n in pins_by_group.get("sw", []) if n]
    if not sw_nets:
        return [], []
    sw_net = sw_nets[0]

    # 必须有一颗接在 SW 上的 2 脚电感 L*（另一端不是 VIN 且不是 GND；接 VIN↔SW 属于 Boost）
    vin_net = next((n for _num, _nm, n in pins_by_group.get("vin", []) if n), "")
    ind_ref = ""
    vout_net = ""
    for ref, _pnum in sorted(net_pins.get(sw_net, [])):
        if ref not in passive_by_ref:
            continue
        if not str(ref).upper().startswith("L"):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is None or sw_net not in pair:
            continue
        other = pair[1] if pair[0] == sw_net else pair[0]
        if other and not is_gnd(other) and other != vin_net:
            ind_ref = ref
            vout_net = other
            break
    if not ind_ref or not vout_net:
        return [], []

    bst_net = next((n for _num, _nm, n in pins_by_group.get("bst", []) if n), "")
    fb_net = next((n for _num, _nm, n in pins_by_group.get("fb", []) if n), "")
    vcc_net = next((n for _num, _nm, n in pins_by_group.get("vcc", []) if n), "")
    gnd_net = next((n for _num, _nm, n in pins_by_group.get("gnd", []) if n and is_gnd(n)), "GND")

    claimed: set[str] = {chip.ref, ind_ref}

    # 1. BST 自举支路：直接 Cbst (BST <-> SW) 或 2 跳 Rbst + Cbst (BST -> mid -> SW)
    bst_series: list[str] = []
    if bst_net:
        direct_bst = [
            ref for ref, _ in sorted(net_pins.get(bst_net, []))
            if ref in passive_by_ref and ref not in claimed
            and (pair := _two_pin_nets(ref, comp_pin_net)) is not None
            and set(pair) == {bst_net, sw_net}
        ]
        if direct_bst:
            bst_series = [direct_bst[0]]
            claimed.add(direct_bst[0])
        else:
            # 2 跳串联：BST -> Rbst -> mid -> Cbst -> SW
            for r1, _ in sorted(net_pins.get(bst_net, [])):
                if r1 not in passive_by_ref or r1 in claimed:
                    continue
                p1 = _two_pin_nets(r1, comp_pin_net)
                if p1 is None or bst_net not in p1:
                    continue
                mid = p1[1] if p1[0] == bst_net else p1[0]
                if not mid or mid == sw_net or is_gnd(mid):
                    continue
                r2_hits = [
                    r2 for r2, _ in sorted(net_pins.get(mid, []))
                    if r2 in passive_by_ref and r2 not in claimed and r2 != r1
                    and (p2 := _two_pin_nets(r2, comp_pin_net)) is not None
                    and set(p2) == {mid, sw_net}
                ]
                if r2_hits:
                    bst_series = [r1, r2_hits[0]]
                    claimed.update(bst_series)
                    break

    # 2. 可选异步续流二极管（D* 接 SW <-> GND）
    catch_diode = ""
    for ref, _ in sorted(net_pins.get(sw_net, [])):
        if ref in claimed or ref not in passive_by_ref:
            continue
        if not str(ref).upper().startswith("D"):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is not None and sw_net in pair:
            other = pair[1] if pair[0] == sw_net else pair[0]
            if is_gnd(other):
                catch_diode = ref
                claimed.add(ref)
                break

    # 3. 反馈分压网络（FB_TOP: VOUT <-> FB，FB_BOT: FB <-> GND，可选前馈电容 Cff: VOUT <-> FB）
    fb_top = ""
    fb_bot = ""
    fb_cff = ""
    if fb_net:
        for ref, _ in sorted(net_pins.get(fb_net, [])):
            if ref in claimed or ref not in passive_by_ref:
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or fb_net not in pair:
                continue
            other = pair[1] if pair[0] == fb_net else pair[0]
            if other == vout_net:
                if _is_resistor_ref(ref) and not fb_top:
                    fb_top = ref
                elif _is_cap_ref(ref) and not fb_cff:
                    fb_cff = ref
            elif is_gnd(other) and _is_resistor_ref(ref) and not fb_bot:
                fb_bot = ref
        for r_fb in (fb_top, fb_bot, fb_cff):
            if r_fb:
                claimed.add(r_fb)

    # 4. 输入电容 Cin（VIN <-> GND，小容值高频电容排在最靠近芯片的位置）与输出电容 Cout（VOUT <-> GND）
    cin: list[str] = []
    if vin_net:
        for ref, _ in sorted(net_pins.get(vin_net, [])):
            if ref in claimed or ref not in passive_by_ref or not _is_cap_ref(ref):
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is not None and vin_net in pair:
                other = pair[1] if pair[0] == vin_net else pair[0]
                if is_gnd(other) and ref not in cin:
                    cin.append(ref)
        cin.sort(key=lambda r: (_parse_cap_farads(passive_by_ref[r].value), r))
        claimed.update(cin)

    cout: list[str] = []
    for ref, _ in sorted(net_pins.get(vout_net, [])):
        if ref in claimed or ref not in passive_by_ref or not _is_cap_ref(ref):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is not None and vout_net in pair:
            other = pair[1] if pair[0] == vout_net else pair[0]
            if is_gnd(other) and ref not in cout:
                cout.append(ref)
    claimed.update(cout)

    # 5. VCC / VREG 内部 LDO 旁路电容（vcc_net <-> GND）
    vcc_caps: list[str] = []
    if vcc_net:
        for ref, _ in sorted(net_pins.get(vcc_net, [])):
            if ref in claimed or ref not in passive_by_ref or not _is_cap_ref(ref):
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is not None and vcc_net in pair:
                other = pair[1] if pair[0] == vcc_net else pair[0]
                if is_gnd(other) and ref not in vcc_caps:
                    vcc_caps.append(ref)
        claimed.update(vcc_caps)

    # 6. 左侧控制脚外围（MODE / EN / SS / COMP：分压 / 接地电容 / 串联 RC 补偿 / 单上拉）
    ctrl_branches: list[dict[str, Any]] = []
    for pnum, pname, pnet in pins_by_group.get("ctrl", []):
        if not pnet or _is_rail(pnet, flag_templates) or pnet in (vin_net, vout_net, vcc_net, sw_net):
            continue
        tops: list[tuple[str, str]] = []
        bots: list[str] = []
        series_shunt: tuple[str, str, str] | None = None
        for ref, _ in sorted(net_pins.get(pnet, [])):
            if ref in claimed or ref not in passive_by_ref:
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or pnet not in pair:
                continue
            other = pair[1] if pair[0] == pnet else pair[0]
            if is_gnd(other):
                bots.append(ref)
            elif other:
                # 检查是否为 2 跳串联对地补偿（如 MP1584 COMP -> R_comp -> mid -> C_comp -> GND）
                if (series_shunt is None
                        and not _is_rail(other, flag_templates)
                        and other not in (vin_net, vout_net, vcc_net, sw_net)):
                    mid_peers = [
                        r2 for r2, _ in sorted(net_pins.get(other, []))
                        if r2 != ref and r2 in passive_by_ref and r2 not in claimed
                    ]
                    if len(mid_peers) == 1 and len(net_pins.get(other, [])) == 2:
                        p2 = _two_pin_nets(mid_peers[0], comp_pin_net)
                        if p2 is not None and other in p2:
                            o2 = p2[1] if p2[0] == other else p2[0]
                            if is_gnd(o2):
                                series_shunt = (ref, mid_peers[0], other)
                                continue
                tops.append((ref, other))
        if series_shunt is not None:
            r1, r2, mid = series_shunt
            claimed.update([r1, r2])
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "series_shunt", "top_ref": r1, "bot_ref": r2, "mid_net": mid,
            })
        elif tops and bots:
            tref, tnet = tops[0]
            bref = bots[0]
            claimed.update([tref, bref])
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "divider", "top_ref": tref, "bot_ref": bref, "top_net": tnet,
            })
        elif bots:
            bref = bots[0]
            claimed.add(bref)
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "shunt", "bot_ref": bref,
            })
        elif tops:
            tref, tnet = tops[0]
            claimed.add(tref)
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "pull", "top_ref": tref, "top_net": tnet,
            })

    # 7. 右侧状态输出上拉（PGOOD / PG）
    pgood_pulls: list[dict[str, Any]] = []
    for pnum, pname, pnet in pins_by_group.get("status", []):
        if not pnet or _is_rail(pnet, flag_templates):
            continue
        for ref, _ in sorted(net_pins.get(pnet, [])):
            if ref in claimed or ref not in passive_by_ref or not _is_resistor_ref(ref):
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or pnet not in pair:
                continue
            other = pair[1] if pair[0] == pnet else pair[0]
            if other and not is_gnd(other):
                claimed.add(ref)
                pgood_pulls.append({
                    "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                    "ref": ref, "pull_net": other,
                })
                break

    members = [chip.ref] + sorted(r for r in claimed if r != chip.ref)
    buck_group: dict[str, Any] = {
        "label": f"{chip.ref} Buck 开关电源",
        "template": "buck_converter",
        "place": "center",
        "members": members,
        "buck_roles": {
            "chip": chip.ref,
            "vin_net": vin_net,
            "sw_net": sw_net,
            "vout_net": vout_net,
            "bst_net": bst_net,
            "fb_net": fb_net,
            "vcc_net": vcc_net,
            "gnd_net": gnd_net,
            "inductor": ind_ref,
            "bst_series": bst_series,
            "catch_diode": catch_diode,
            "cin": cin,
            "cout": cout,
            "fb_top": fb_top,
            "fb_bot": fb_bot,
            "fb_cff": fb_cff,
            "vcc_caps": vcc_caps,
            "ctrl_branches": ctrl_branches,
            "pgood_pulls": pgood_pulls,
        },
    }
    groups: list[dict[str, Any]] = [buck_group]
    leftover = sorted(r for r in passive_by_ref if r not in claimed)
    if leftover:
        groups.append({
            "label": "外围元件",
            "template": "series_parallel",
            "members": leftover,
            "place": "below",
        })
    note = (
        f"自动推导 Buck 开关电源功率流模板：{chip.ref}（L={ind_ref}，"
        f"Cin={len(cin)}、Cout={len(cout)}、控制支路={len(ctrl_branches)}）"
    )
    return groups, [note]


def _is_connector_comp(
    comp: Any,
    comp_pin_net: dict[str, dict[str, str]],
    flag_templates: set[str] | None = None,
) -> bool:
    """判断是否为排针/同轴/USB/射频连接器（避免把 SMA 5脚座或 2脚排针误判成主芯片）。"""
    ref = str(comp.ref or "").upper()
    val = f"{comp.value or ''} {getattr(comp.part, 'part_id', '')}".upper()
    if re.match(r"^(RF|SMA|CON|CN|J|P|H|USB)\d*$", ref) and len(comp.part.pins) >= 2:
        return True
    if any(k in val for k in ("PZ2.54", "HEADER", "PINHEADER", "HDR", "USB-", "U-USB", "SMA")):
        return True
    if re.search(r"\b[12]X\d+P?\b", val) and len(comp.part.pins) <= 40:
        return True
    if len(comp.part.pins) >= 4:
        pnet = comp_pin_net.get(comp.ref, {})
        gnd_cnt = sum(1 for n in pnet.values() if is_gnd(n))
        sig_nets = {n for n in pnet.values() if n and not _is_rail(n, flag_templates)}
        if gnd_cnt * 2 > len(comp.part.pins) and len(sig_nets) <= 1:
            return True
    return False


def infer_layout_groups(
    components: list[Any],
    nets: dict[str, list[str]],
    flag_templates: set[str] | None = None,
    patterns: list[Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """纯网表自动推导 ``layout_groups``。

    - 运放电路（1 颗或多颗运放单元、无其他多脚主芯片）→ ``opamp`` + 级联 + 偏置 + 电位器分压链；
    - 单主芯片电路（如 NE555 / LDO / MCU）→ ``chip_container`` + 串联链 + 去耦 + 外围子块；
    - 纯无源/简单分立电路或多主芯片混合区 → 返回空列表，交给既有脚本/阵列布局。
    """
    if len(components) < 2:
        return [], []
    comp_by_ref = {c.ref: c for c in components}
    comp_pin_net, net_pins = _build_pin_maps(nets, set(comp_by_ref))

    if patterns is None:
        patterns = detect_patterns(
            [replace(c.part, ref=c.ref) for c in components],
            {k: v for k, v in (nets or {}).items() if isinstance(v, list) and len(v) >= 2},
        )
    header_refs = {
        r for p in patterns if p.kind == "header" for r in p.parts
    }

    opamps: list[Any] = []
    headers: list[Any] = []
    other_ics: list[Any] = []
    passives: list[Any] = []

    for c in components:
        if _is_opamp_comp(c):
            opamps.append(c)
        elif c.ref in header_refs or _is_connector_comp(c, comp_pin_net, flag_templates):
            headers.append(c)
        elif len(c.part.pins) >= 4:
            other_ics.append(c)
        else:
            passives.append(c)

    if opamps and not other_ics:
        return _infer_opamp_groups(opamps, passives, comp_pin_net, net_pins, flag_templates)
    # 独立小分区（如主动一级分区拆分出的 3 脚电压基准 U12、晶振时钟 X6/Y1、纯对外接口 J1~J4/USB1~5）
    if not other_ics and not opamps:
        small_aux = [c for c in passives if _is_aux_ic_comp(c, comp_pin_net, flag_templates)]
        if len(small_aux) == 1:
            rem_p = [c for c in passives if c.ref != small_aux[0].ref]
            if not headers:
                ldo_groups, ldo_notes = _infer_ldo_regulator_group(
                    small_aux[0], rem_p, comp_pin_net, net_pins, flag_templates,
                )
                if ldo_groups:
                    return ldo_groups, ldo_notes
            return _infer_single_ic_groups(
                small_aux[0], rem_p, headers, comp_pin_net, net_pins, flag_templates, patterns,
            )
        # 纯晶振时钟区（1 颗晶振 + 2 颗负载电容）
        crystals = [p for p in patterns if p.kind == "crystal" and len(p.parts) == 3]
        if len(crystals) == 1 and not headers and set(crystals[0].parts) == {c.ref for c in passives}:
            c_refs = list(crystals[0].parts)
            return [{
                "label": f"{c_refs[0]} 晶振时钟",
                "template": "crystal_2pin",
                "members": c_refs,
                "place": "center",
            }], [f"自动推导独立晶振模板：{c_refs[0]}（Pi 型晶振）"]
        # 独立按键/复位电路区（如 SW1 + 上拉电阻 R9 + 去抖电容 C20，或多颗独立按键）
        if not headers and passives:
            p_by_ref = {c.ref: c for c in passives}
            sw_refs = [
                c.ref for c in sorted(passives, key=lambda x: x.ref)
                if re.match(r"^(?:SW|KEY|BTN)\d*$", str(c.ref or ""), re.I)
            ]
            if sw_refs:
                btn_groups: list[dict[str, Any]] = []
                btn_claimed: set[str] = set()
                for sw_ref in sw_refs:
                    if sw_ref in btn_claimed:
                        continue
                    pair = _two_pin_nets(sw_ref, comp_pin_net)
                    if pair is None:
                        continue
                    na, nb = pair
                    sig_net = nb if is_gnd(na) else (na if is_gnd(nb) else "")
                    if not sig_net or _is_rail(sig_net, flag_templates):
                        continue
                    pull_rs = [
                        r for r, _ in net_pins.get(sig_net, [])
                        if r in p_by_ref and r not in btn_claimed and _is_resistor_ref(r)
                        and any(_is_vcc(n, flag_templates) for n in _comp_nets(r, comp_pin_net))
                    ]
                    shunt_cs = [
                        r for r, _ in net_pins.get(sig_net, [])
                        if r in p_by_ref and r not in btn_claimed and _is_cap_ref(r)
                        and any(is_gnd(n) for n in _comp_nets(r, comp_pin_net))
                    ]
                    if len(pull_rs) == 1 and len(shunt_cs) == 1:
                        btn_claimed.update([pull_rs[0], sw_ref, shunt_cs[0]])
                        btn_groups.append({
                            "label": f"{sig_net} 复位按键" if any(w in sig_net.upper() for w in ("RST", "RESET")) else f"{sig_net} 按键",
                            "template": "reset_block",
                            "slots": {
                                pull_rs[0]: "pullup",
                                sw_ref: "button",
                                shunt_cs[0]: "cap",
                            },
                            "place": "center",
                        })
                    elif len(pull_rs) == 1 and not shunt_cs:
                        btn_claimed.update([pull_rs[0], sw_ref])
                        btn_groups.append({
                            "label": f"{sig_net} 按键",
                            "template": "series_parallel",
                            "members": [pull_rs[0], sw_ref],
                            "axis": "y",
                            "place": "center",
                        })
                if btn_groups and btn_claimed == set(p_by_ref):
                    return btn_groups, [
                        f"自动推导独立按键/复位模板：{'/'.join(sw_refs)}"
                    ]
        # 纯对外接口区（全部为排针/USB 连接器）
        if headers and not passives:
            sorted_h = sorted(headers, key=lambda c: (-len(c.part.pins), c.ref))
            h_groups: list[dict[str, Any]] = []
            for h in sorted_h:
                h_groups.append({
                    "label": f"{h.ref} 接口",
                    "template": "header_pins_left",
                    "slots": {h.ref: "pins"},
                    "place": "right",
                })
            return h_groups, [f"自动推导对外接口阵列模板：{'/'.join(h.ref for h in sorted_h)}"]
    if other_ics and not opamps:
        # 把 <=3 脚的辅助基准源（如 REF2925 / TL431）从 passives 中分离到 aux_ics
        sorted_ics = sorted(other_ics, key=lambda c: (-len(c.part.pins), c.ref))
        main_ic = sorted_ics[0]
        extra_ics = sorted_ics[1:]
        # 情况 1：单主芯片；情况 2：一颗主导主芯片（>=8 脚）+ 若干辅助电源/基准小芯片（<=7 脚）
        if not extra_ics or (
            len(main_ic.part.pins) >= 8
            and all(
                len(a.part.pins) <= 7
                and len(main_ic.part.pins) >= 2 * len(a.part.pins)
                and _is_aux_ic_comp(a, comp_pin_net, flag_templates)
                for a in extra_ics
            )
        ):
            small_aux = [
                c for c in passives
                if _is_aux_ic_comp(c, comp_pin_net, flag_templates)
            ]
            small_aux_refs = {c.ref for c in small_aux}
            rem_passives = [c for c in passives if c.ref not in small_aux_refs]
            if not extra_ics and not small_aux and not headers:
                bb_groups, bb_notes = _infer_buck_boost_converter_group(
                    main_ic, rem_passives, comp_pin_net, net_pins, flag_templates,
                )
                if bb_groups:
                    return bb_groups, bb_notes
                buck_groups, buck_notes = _infer_buck_converter_group(
                    main_ic, rem_passives, comp_pin_net, net_pins, flag_templates,
                )
                if buck_groups:
                    return buck_groups, buck_notes
                boost_groups, boost_notes = _infer_boost_converter_group(
                    main_ic, rem_passives, comp_pin_net, net_pins, flag_templates,
                )
                if boost_groups:
                    return boost_groups, boost_notes
                ldo_groups, ldo_notes = _infer_ldo_regulator_group(
                    main_ic, rem_passives, comp_pin_net, net_pins, flag_templates,
                )
                if ldo_groups:
                    return ldo_groups, ldo_notes
            return _infer_single_ic_groups(
                main_ic, rem_passives, headers, comp_pin_net, net_pins,
                flag_templates, patterns, aux_ics=extra_ics + small_aux,
            )
    return [], []


def _infer_buck_boost_converter_group(
    chip: Any,
    passives: list[Any],
    comp_pin_net: dict[str, dict[str, str]],
    net_pins: dict[str, list[tuple[str, str]]],
    flag_templates: set[str] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """纯网表自动识别四开关 Buck-Boost 升降压拓扑（如 TPS63020：电感 L 跨接 L1/SW1 <-> L2/SW2）。"""
    from .symredraw import classify_pin_smps, detect_symbol_profile

    pin_pairs = [(str(p.number), str(getattr(p, "name", "") or "")) for p in chip.part.pins]
    if detect_symbol_profile(pin_pairs) != "smps":
        return [], []

    c_pnet = comp_pin_net.get(chip.ref, {})
    passive_by_ref = {c.ref: c for c in passives}

    pins_by_group: dict[str, list[tuple[str, str, str]]] = {}
    for p in chip.part.pins:
        pnum = str(p.number)
        pname = str(getattr(p, "name", "") or "")
        net = c_pnet.get(pnum, "")
        _side, _gr, _sr, glabel, _gap = classify_pin_smps(pname, pnum)
        pins_by_group.setdefault(glabel, []).append((pnum, pname, net))

    sw1_nets = [n for _num, _nm, n in pins_by_group.get("sw1", []) if n]
    sw2_nets = [n for _num, _nm, n in pins_by_group.get("sw2", []) if n]
    if not sw1_nets or not sw2_nets:
        return [], []
    sw1_net = sw1_nets[0]
    sw2_net = sw2_nets[0]
    if sw1_net == sw2_net:
        return [], []

    # 核心判据：2 脚功率电感 L* 跨接 SW1(L1) <-> SW2(L2)
    ind_ref = ""
    for ref, _pnum in sorted(net_pins.get(sw1_net, [])):
        if ref not in passive_by_ref or not str(ref).upper().startswith("L"):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is not None and set(pair) == {sw1_net, sw2_net}:
            ind_ref = ref
            break
    if not ind_ref:
        return [], []

    vin_net = next((n for _num, _nm, n in pins_by_group.get("vin", []) if n), "")
    vout_net = next((n for _num, _nm, n in pins_by_group.get("vout", []) if n and n != vin_net and not is_gnd(n)), "")
    fb_net = next((n for _num, _nm, n in pins_by_group.get("fb", []) if n), "")
    vcc_net = next((n for _num, _nm, n in pins_by_group.get("vcc", []) if n), "")
    gnd_net = next((n for _num, _nm, n in pins_by_group.get("gnd", []) if n and is_gnd(n)), "GND")
    if not vin_net or not vout_net:
        return [], []

    claimed: set[str] = {chip.ref, ind_ref}

    # 1. FB 反馈分压网络（VOUT <-> FB <-> GND + 可选 Cff）
    fb_top = ""
    fb_bot = ""
    fb_cff = ""
    if fb_net:
        for ref, _ in sorted(net_pins.get(fb_net, [])):
            if ref in claimed or ref not in passive_by_ref:
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or fb_net not in pair:
                continue
            other = pair[1] if pair[0] == fb_net else pair[0]
            if other == vout_net:
                if _is_resistor_ref(ref) and not fb_top:
                    fb_top = ref
                elif _is_cap_ref(ref) and not fb_cff:
                    fb_cff = ref
            elif is_gnd(other) and _is_resistor_ref(ref) and not fb_bot:
                fb_bot = ref
        for r_fb in (fb_top, fb_bot, fb_cff):
            if r_fb:
                claimed.add(r_fb)

    # 2. 输入电容 Cin 与输出电容 Cout
    cin: list[str] = []
    for ref, _ in sorted(net_pins.get(vin_net, [])):
        if ref in claimed or ref not in passive_by_ref or not _is_cap_ref(ref):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is not None and vin_net in pair:
            other = pair[1] if pair[0] == vin_net else pair[0]
            if is_gnd(other) and ref not in cin:
                cin.append(ref)
    cin.sort(key=lambda r: (_parse_cap_farads(passive_by_ref[r].value), r))
    claimed.update(cin)

    cout: list[str] = []
    for ref, _ in sorted(net_pins.get(vout_net, [])):
        if ref in claimed or ref not in passive_by_ref or not _is_cap_ref(ref):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is not None and vout_net in pair:
            other = pair[1] if pair[0] == vout_net else pair[0]
            if is_gnd(other) and ref not in cout:
                cout.append(ref)
    claimed.update(cout)

    # 3. VCC 旁路电容
    vcc_caps: list[str] = []
    if vcc_net:
        for ref, _ in sorted(net_pins.get(vcc_net, [])):
            if ref in claimed or ref not in passive_by_ref or not _is_cap_ref(ref):
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is not None and vcc_net in pair:
                other = pair[1] if pair[0] == vcc_net else pair[0]
                if is_gnd(other) and ref not in vcc_caps:
                    vcc_caps.append(ref)
        claimed.update(vcc_caps)

    # 4. 左侧控制脚外围（PS/SYNC、EN、SS、COMP 等）
    ctrl_branches: list[dict[str, Any]] = []
    for pnum, pname, pnet in pins_by_group.get("ctrl", []):
        if not pnet or _is_rail(pnet, flag_templates) or pnet in (vin_net, vout_net, vcc_net, sw1_net, sw2_net):
            continue
        tops: list[tuple[str, str]] = []
        bots: list[str] = []
        series_shunt: tuple[str, str, str] | None = None
        for ref, _ in sorted(net_pins.get(pnet, [])):
            if ref in claimed or ref not in passive_by_ref:
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or pnet not in pair:
                continue
            other = pair[1] if pair[0] == pnet else pair[0]
            if is_gnd(other):
                bots.append(ref)
            elif other:
                if (series_shunt is None
                        and not _is_rail(other, flag_templates)
                        and other not in (vin_net, vout_net, vcc_net, sw1_net, sw2_net)):
                    mid_peers = [
                        r2 for r2, _ in sorted(net_pins.get(other, []))
                        if r2 != ref and r2 in passive_by_ref and r2 not in claimed
                    ]
                    if len(mid_peers) == 1 and len(net_pins.get(other, [])) == 2:
                        p2 = _two_pin_nets(mid_peers[0], comp_pin_net)
                        if p2 is not None and other in p2:
                            o2 = p2[1] if p2[0] == other else p2[0]
                            if is_gnd(o2):
                                series_shunt = (ref, mid_peers[0], other)
                                continue
                tops.append((ref, other))
        if series_shunt is not None:
            r1, r2, mid = series_shunt
            claimed.update([r1, r2])
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "series_shunt", "top_ref": r1, "bot_ref": r2, "mid_net": mid,
            })
        elif tops and bots:
            tref, tnet = tops[0]
            bref = bots[0]
            claimed.update([tref, bref])
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "divider", "top_ref": tref, "bot_ref": bref, "top_net": tnet,
            })
        elif bots:
            bref = bots[0]
            claimed.add(bref)
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "shunt", "bot_ref": bref,
            })
        elif tops:
            tref, tnet = tops[0]
            claimed.add(tref)
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "pull", "top_ref": tref, "top_net": tnet,
            })

    # 5. 右侧状态输出上拉（PG / PGOOD）
    pgood_pulls: list[dict[str, Any]] = []
    for pnum, pname, pnet in pins_by_group.get("status", []):
        if not pnet or _is_rail(pnet, flag_templates):
            continue
        for ref, _ in sorted(net_pins.get(pnet, [])):
            if ref in claimed or ref not in passive_by_ref or not _is_resistor_ref(ref):
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or pnet not in pair:
                continue
            other = pair[1] if pair[0] == pnet else pair[0]
            if other and not is_gnd(other):
                claimed.add(ref)
                pgood_pulls.append({
                    "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                    "ref": ref, "pull_net": other,
                })
                break

    members = [chip.ref] + sorted(r for r in claimed if r != chip.ref)
    bb_group: dict[str, Any] = {
        "label": f"{chip.ref} Buck-Boost 升降压电源",
        "template": "buck_boost_converter",
        "place": "center",
        "members": members,
        "buck_boost_roles": {
            "chip": chip.ref,
            "vin_net": vin_net,
            "sw1_net": sw1_net,
            "sw2_net": sw2_net,
            "vout_net": vout_net,
            "fb_net": fb_net,
            "vcc_net": vcc_net,
            "gnd_net": gnd_net,
            "inductor": ind_ref,
            "fb_top": fb_top,
            "fb_bot": fb_bot,
            "fb_cff": fb_cff,
            "cin": cin,
            "cout": cout,
            "vcc_caps": vcc_caps,
            "ctrl_branches": ctrl_branches,
            "pgood_pulls": pgood_pulls,
        },
    }
    groups = [bb_group]
    notes = [
        f"自动推导四开关 Buck-Boost 升降压功率流模板：{chip.ref}（L={ind_ref}，"
        f"Cin={len(cin)}、Cout={len(cout)}、控制支路={len(ctrl_branches)}）"
    ]
    rem = [c for c in passives if c.ref not in claimed]
    if rem:
        extra_decs = [c for c in rem if _is_decoupling_cap(c, comp_pin_net, flag_templates)]
        if extra_decs:
            groups.append({
                "label": "辅助去耦电容",
                "template": "decoupling_row",
                "place": "below",
                "members": [c.ref for c in extra_decs],
                "slots": {c.ref: "cap" for c in extra_decs},
            })
            claimed.update(c.ref for c in extra_decs)
        rem2 = [c for c in rem if c.ref not in claimed]
        if rem2:
            groups.append({
                "label": "辅助外围",
                "template": "passive_row",
                "place": "below",
                "members": [c.ref for c in rem2],
                "slots": {c.ref: "part" for c in rem2},
            })
    return groups, notes


def _infer_ldo_regulator_group(
    chip: Any,
    passives: list[Any],
    comp_pin_net: dict[str, dict[str, str]],
    net_pins: dict[str, list[tuple[str, str]]],
    flag_templates: set[str] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """纯网表自动识别 LDO / 线性稳压器拓扑（固定输出、带 EN/PG/NR、可调 FB/ADJ 分压 + 纹波电容）。"""
    from .symredraw import classify_pin_ldo, detect_symbol_profile

    pin_pairs = [(str(p.number), str(getattr(p, "name", "") or "")) for p in chip.part.pins]
    if detect_symbol_profile(pin_pairs) != "ldo":
        return [], []

    c_pnet = comp_pin_net.get(chip.ref, {})
    passive_by_ref = {c.ref: c for c in passives}

    pins_by_group: dict[str, list[tuple[str, str, str]]] = {}
    for p in chip.part.pins:
        pnum = str(p.number)
        pname = str(getattr(p, "name", "") or "")
        net = c_pnet.get(pnum, "")
        _side, _gr, _sr, glabel, _gap = classify_pin_ldo(pname, pnum)
        pins_by_group.setdefault(glabel, []).append((pnum, pname, net))

    vin_net = next((n for _num, _nm, n in pins_by_group.get("vin", []) if n and not is_gnd(n)), "")
    vout_net = next((n for _num, _nm, n in pins_by_group.get("vout", []) if n and n != vin_net and not is_gnd(n)), "")
    if not vin_net or not vout_net:
        return [], []

    # 识别地网与 FB/ADJ/NR/SET 反馈或旁路网
    # 注意：AMS1117-ADJ 的 ADJ(GND) 脚在 symredraw 中归 gnd 组，但若其实际连到非 GND 网则按 fb_net 处理
    fb_net = next(
        (n for _num, _nm, n in pins_by_group.get("fb", []) if n and not is_gnd(n) and n not in (vin_net, vout_net)),
        "",
    )
    if not fb_net:
        for _num, nm, n in pins_by_group.get("gnd", []):
            if n and not is_gnd(n) and n not in (vin_net, vout_net) and "ADJ" in nm.upper():
                fb_net = n
                break
    gnd_net = next((n for _num, _nm, n in pins_by_group.get("gnd", []) if n and is_gnd(n)), "GND")

    claimed: set[str] = {chip.ref}

    # 1. FB/ADJ/NR/SET 外围：分压电阻 (fb_top, fb_bot)、可选前馈电容 (fb_cff)、可选对地旁路/纹波电容 (fb_shunts)
    fb_top = ""
    fb_bot = ""
    fb_cff = ""
    fb_shunts: list[str] = []
    if fb_net:
        for ref, _ in sorted(net_pins.get(fb_net, [])):
            if ref in claimed or ref not in passive_by_ref:
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or fb_net not in pair:
                continue
            other = pair[1] if pair[0] == fb_net else pair[0]
            if other == vout_net:
                if _is_resistor_ref(ref) and not fb_top:
                    fb_top = ref
                elif _is_cap_ref(ref) and not fb_cff:
                    fb_cff = ref
            elif is_gnd(other):
                if _is_resistor_ref(ref) and not fb_bot:
                    fb_bot = ref
                elif _is_cap_ref(ref) or _is_resistor_ref(ref):
                    fb_shunts.append(ref)
        for r_fb in (fb_top, fb_bot, fb_cff):
            if r_fb:
                claimed.add(r_fb)
        claimed.update(fb_shunts)

    # 2. 输入电容 Cin（小容值靠近芯片，大容值靠外）
    cin: list[str] = []
    for ref, _ in sorted(net_pins.get(vin_net, [])):
        if ref in claimed or ref not in passive_by_ref or not _is_cap_ref(ref):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is not None and vin_net in pair:
            other = pair[1] if pair[0] == vin_net else pair[0]
            if is_gnd(other) and ref not in cin:
                cin.append(ref)
    cin.sort(key=lambda r: (_parse_cap_farads(passive_by_ref[r].value), r))
    claimed.update(cin)

    # 3. 输出电容 Cout
    cout: list[str] = []
    for ref, _ in sorted(net_pins.get(vout_net, [])):
        if ref in claimed or ref not in passive_by_ref or not _is_cap_ref(ref):
            continue
        pair = _two_pin_nets(ref, comp_pin_net)
        if pair is not None and vout_net in pair:
            other = pair[1] if pair[0] == vout_net else pair[0]
            if is_gnd(other) and ref not in cout:
                cout.append(ref)
    cout.sort(key=lambda r: (_parse_cap_farads(passive_by_ref[r].value), r))
    claimed.update(cout)

    # 4. 左侧控制脚外围（EN/CE/SHDN/BIAS/ILIM 等）
    ctrl_branches: list[dict[str, Any]] = []
    for pnum, pname, pnet in pins_by_group.get("ctrl", []):
        if not pnet or _is_rail(pnet, flag_templates) or pnet in (vin_net, vout_net, fb_net):
            continue
        tops: list[tuple[str, str]] = []
        bots: list[str] = []
        for ref, _ in sorted(net_pins.get(pnet, [])):
            if ref in claimed or ref not in passive_by_ref:
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or pnet not in pair:
                continue
            other = pair[1] if pair[0] == pnet else pair[0]
            if is_gnd(other):
                bots.append(ref)
            elif other:
                tops.append((ref, other))
        if tops and bots:
            tref, tnet = tops[0]
            bref = bots[0]
            claimed.update([tref, bref])
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "divider", "top_ref": tref, "bot_ref": bref, "top_net": tnet,
            })
        elif bots:
            bref = bots[0]
            claimed.add(bref)
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "shunt", "bot_ref": bref,
            })
        elif tops:
            tref, tnet = tops[0]
            claimed.add(tref)
            ctrl_branches.append({
                "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                "kind": "pull", "top_ref": tref, "top_net": tnet,
            })

    # 5. 右侧状态输出上拉（PG / PGOOD / FAULT）
    pgood_pulls: list[dict[str, Any]] = []
    for pnum, pname, pnet in pins_by_group.get("status", []):
        if not pnet or _is_rail(pnet, flag_templates):
            continue
        for ref, _ in sorted(net_pins.get(pnet, [])):
            if ref in claimed or ref not in passive_by_ref or not _is_resistor_ref(ref):
                continue
            pair = _two_pin_nets(ref, comp_pin_net)
            if pair is None or pnet not in pair:
                continue
            other = pair[1] if pair[0] == pnet else pair[0]
            if other and not is_gnd(other):
                claimed.add(ref)
                pgood_pulls.append({
                    "pin_num": pnum, "pin_name": pname, "pin_net": pnet,
                    "ref": ref, "pull_net": other,
                })
                break

    members = [chip.ref] + sorted(r for r in claimed if r != chip.ref)
    unclaimed = sorted(r for r in passive_by_ref if r not in claimed)
    members.extend(unclaimed)

    ldo_group: dict[str, Any] = {
        "label": f"{chip.ref} LDO 线性稳压电源",
        "template": "ldo_regulator",
        "place": "center",
        "members": members,
        "ldo_roles": {
            "chip": chip.ref,
            "vin_net": vin_net,
            "vout_net": vout_net,
            "fb_net": fb_net,
            "gnd_net": gnd_net,
            "fb_top": fb_top,
            "fb_bot": fb_bot,
            "fb_cff": fb_cff,
            "fb_shunts": fb_shunts,
            "cin": cin,
            "cout": cout,
            "ctrl_branches": ctrl_branches,
            "pgood_pulls": pgood_pulls,
        },
    }
    mode_tag = "可调" if (fb_top and fb_bot) else ("低噪/旁路" if (fb_net and (fb_bot or fb_shunts)) else "固定")
    return [ldo_group], [
        f"自动推导 LDO 线性稳压模板：{chip.ref}（{mode_tag}，{vin_net} -> {vout_net}）"
    ]


# ---------------------------------------------------------------------------
# 4. dry-run 质量评估与可执行优化建议
# ---------------------------------------------------------------------------

def assess_design_quality(
    plan: Any,
    routed: RouteResult | None,
    group_specs: list[dict[str, Any]],
    components: list[Any],
    expected_nets: dict[str, list[str]],
    flag_templates: set[str] | None = None,
) -> dict[str, Any]:
    """统计一次布局/布线的质量指标，并产出可供弱模型直接采纳的优化建议。"""
    if routed is not None:
        aes = route_aesthetics(routed, components, expected_nets)
        label_nets = sorted(routed.label_nets)
    else:
        aes = {
            "labels": 0, "cross": 0, "bends": 0, "length": 0.0,
            "near_parallel": 0, "short_jogs": 0, "wrong_exits": 0,
            "reversed_exits": 0,
        }
        label_nets = []

    pin_attached_flags = sum(
        1 for w in (getattr(plan, "warnings", None) or [])
        if "放不下旗标，已贴脚放置" in str(w)
    )
    metrics = {
        "labels": int(aes.get("labels") or 0),
        "label_nets": label_nets,
        "cross": int(aes.get("cross") or 0),
        "bends": int(aes.get("bends") or 0),
        "length": float(aes.get("length") or 0.0),
        "near_parallel": int(aes.get("near_parallel") or 0),
        "short_jogs": int(aes.get("short_jogs") or 0),
        "wrong_exits": int(aes.get("wrong_exits") or 0),
        "reversed_exits": int(aes.get("reversed_exits") or 0),
        "pin_attached_flags": pin_attached_flags,
    }

    has_big_ic = any(len(c.part.pins) > SMALL_IC_MAX_PINS for c in components)
    effective_labels = 0 if has_big_ic else len(label_nets)
    cross = metrics["cross"]
    reversed_exits = metrics["reversed_exits"]

    if cross <= 2 and reversed_exits == 0 and effective_labels <= 1 and pin_attached_flags <= 2:
        grade = "A"
    elif cross <= 6 and reversed_exits <= 2 and effective_labels <= 3:
        grade = "B"
    else:
        grade = "C"

    hints: list[str] = []
    comp_by_ref = {c.ref: c for c in components}
    comp_pin_net, _ = _build_pin_maps(expected_nets, set(comp_by_ref))

    # 建议 1：小芯片 chip_container 显式关了 wire_direct 且出现较多网名退化
    for g in group_specs or []:
        if not isinstance(g, dict):
            continue
        if not str(g.get("template") or "").startswith("chip_container"):
            continue
        chip_ref = ""
        slots = g.get("slots") or {}
        if isinstance(slots, dict):
            chip_ref = next(
                (str(k) for k, v in slots.items() if v == "chip"),
                str(slots.get("chip") or ""),
            )
        chip = comp_by_ref.get(chip_ref)
        if chip is not None and len(chip.part.pins) <= SMALL_IC_MAX_PINS:
            if g.get("wire_direct") is False and len(label_nets) >= 2:
                hints.append(
                    f"分组 {g.get('label')!r} 的主芯片 {chip.ref} 仅 {len(chip.part.pins)} 脚"
                    f"却关闭了 wire_direct（退回 {len(label_nets)} 条网名），建议设 \"wire_direct\": true"
                )
        # 建议 2：chip_container 中多颗独立单件其实构成 VCC->...->GND 串联链
        single_passive_refs: list[Any] = []
        for ch in g.get("children") or []:
            if not isinstance(ch, dict):
                continue
            if str(ch.get("template") or "") == "series_chain":
                continue
            ch_refs = _collect_refs_in_groups([ch])
            if len(ch_refs) == 1:
                r0 = next(iter(ch_refs))
                if r0 in comp_by_ref and len(comp_by_ref[r0].part.pins) <= 3:
                    single_passive_refs.append(comp_by_ref[r0])
        if len(single_passive_refs) >= 3:
            chains = _find_vcc_gnd_chains(
                single_passive_refs, comp_pin_net, flag_templates,
                min_len=3, allow_pot_len2=False,
            )
            if chains:
                chain_refs = chains[0][0]
                hints.append(
                    f"分组 {g.get('label')!r} 中的 {'→'.join(chain_refs)} 构成电源到地串联链，"
                    "建议合并为单个 \"template\": \"series_chain\" 子块减少折线"
                )

    # 建议 3：多个运放组存在级联信号却未对齐
    opamp_groups = [
        g for g in (group_specs or [])
        if isinstance(g, dict) and str(g.get("template") or "") in ("opamp", "sk_filter", "mfb_filter")
    ]
    if len(opamp_groups) >= 2:
        auto_casc = auto_detect_opamp_cascades(opamp_groups, components, expected_nets, flag_templates)
        for orig, aug in zip(opamp_groups, auto_casc):
            if not orig.get("align_to") and not orig.get("cascade_after") and aug.get("align_to"):
                hints.append(
                    f"运放组 {orig.get('label')!r} 与前级 {aug['align_to']!r} 存在级联信号，"
                    f"建议加 \"align_to\": \"{aug['align_to']}\" 实现等高直连"
                )

    # 建议 4：逆向穿体出线 / 交叉 / 网名退化
    if reversed_exits > 0:
        hints.append(f"存在 {reversed_exits} 处反向穿体出线，建议适当放大间距或调整子块方位")
    if cross >= 4:
        hints.append(f"导线交叉 {cross} 处，建议调整外围子块方位或适当放宽分区尺寸")
    if not has_big_ic and len(label_nets) >= 2:
        hints.append(
            f"有 {len(label_nets)} 条信号网退回网名标签（{'、'.join(label_nets)}），"
            "可考虑加 direct_nets、开启 wire_direct 或缩小 side_gap"
        )

    # 建议 5：走了 script 路线但其实可自动推导模板
    if getattr(plan, "layout_mode", "") == "script" and not group_specs:
        inferred, _ = infer_layout_groups(components, expected_nets, flag_templates)
        if inferred:
            hints.append(
                "当前使用基础脚本布局，但该网表可匹配内置模板；建议开启 auto_layout"
                "（去掉 --no-auto-groups，或用 --dump-groups 导出推荐的 layout_groups）"
            )

    return {
        "grade": grade,
        "metrics": metrics,
        "auto_planned": bool(getattr(plan, "auto_layout_groups", None)),
        "hints": hints,
    }
