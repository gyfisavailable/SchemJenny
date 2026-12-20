"""外部电路识别结果的导入契约（``schemjenny.circuit/1``）。

**本工具不识别手册/图片里的电路。** 识别的活儿交给别的 skill，这里只定义
"识别结果长什么样"，以及怎么把它接进本工具已有的布局/布线管线。

契约刻意做得很小——识别器只需要给出"有哪些器件、谁连谁"：

.. code-block:: json

    {
      "format": "schemjenny.circuit/1",
      "name": "MC1496 平衡调制器",
      "source": "MC1496.pdf Fig.25",
      "parts": [
        {"ref": "U1", "value": "MC1496", "symbol": "mc1496dr2g"},
        {"ref": "R1", "value": "1.0k", "symbol": "res"}
      ],
      "nets": [
        {"name": "VCC", "pins": ["R1.1", "U1.6"]},
        {"name": "", "pins": ["R2.2", "C1.1"]}
      ],
      "ports": ["VCC"],
      "uncertain": [{"net": "", "note": "中心偏置网络待确认"}]
    }

可选字段：

* ``symbol``  器件符号名（匹配工程里已有器件用），缺省用 ``value`` 匹配；
* ``x``/``y``/``rotation``/``mirror``  识别器若带出了相对位置就一并传；
* ``ports``    对外端口（网名）；
* ``uncertain`` 识别器自认为是猜测的部分——**保留下来**，转成 spec 时写进
  warnings，让人只核对这些。

转换产物是 ``schdesign`` 能直接吃的 design spec：
``components``（ref + 克隆模板）+ ``nets``。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

FORMAT = "schemjenny.circuit/1"


@dataclass
class ImportReport:
    ok: bool = True
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    resolved: dict[str, str] = field(default_factory=dict)   # ref -> 模板 ref
    unresolved: list[str] = field(default_factory=list)


def load(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def validate(doc: dict[str, Any]) -> ImportReport:
    """结构校验。不碰工程，只看契约本身对不对。"""
    rep = ImportReport()
    if not isinstance(doc, dict):
        rep.ok = False
        rep.errors.append("顶层必须是对象")
        return rep

    fmt = doc.get("format")
    if fmt and fmt != FORMAT:
        rep.warnings.append(f"format 不是 {FORMAT}：{fmt!r}")

    parts = doc.get("parts")
    if not isinstance(parts, list) or not parts:
        rep.ok = False
        rep.errors.append("parts 必须是非空数组")
        parts = []

    refs: set[str] = set()
    for i, p in enumerate(parts):
        if not isinstance(p, dict):
            rep.errors.append(f"parts[{i}] 不是对象")
            continue
        ref = str(p.get("ref") or "").strip()
        if not ref:
            rep.errors.append(f"parts[{i}] 缺少 ref")
            continue
        if ref in refs:
            rep.errors.append(f"位号重复：{ref}")
        refs.add(ref)

    nets = doc.get("nets")
    if not isinstance(nets, list) or not nets:
        rep.ok = False
        rep.errors.append("nets 必须是非空数组")
        nets = []

    seen_pin: dict[str, int] = {}
    for i, n in enumerate(nets):
        if not isinstance(n, dict):
            rep.errors.append(f"nets[{i}] 不是对象")
            continue
        pins = n.get("pins")
        if not isinstance(pins, list) or len(pins) < 1:
            rep.errors.append(f"nets[{i}] 至少要有一个引脚")
            continue
        if len(pins) == 1:
            # 单脚网常见于"对外端口"，不算错，提示一下
            rep.warnings.append(f"nets[{i}] 只有 1 个引脚（可能是对外端口）")
        for pin in pins:
            s = str(pin)
            if "." not in s:
                rep.errors.append(f"nets[{i}] 引脚格式应为 REF.PIN：{s!r}")
                continue
            ref = s.split(".", 1)[0]
            if ref not in refs:
                rep.errors.append(f"nets[{i}] 引用了未声明的器件 {ref}")
            if s in seen_pin:
                rep.warnings.append(
                    f"引脚 {s} 同时出现在 nets[{seen_pin[s]}] 与 nets[{i}]")

            seen_pin.setdefault(s, i)

    ports = doc.get("ports") or []
    names = {str(n.get("name") or "") for n in nets if isinstance(n, dict)}
    for pt in ports:
        if str(pt) not in names:
            rep.warnings.append(f"ports 中的 {pt!r} 不在任何网名里")

    if rep.errors:
        rep.ok = False
    return rep


def _symbol_index(project) -> dict[str, str]:
    """工程里现成可克隆的器件：符号名/值 → 位号。"""
    from . import build_ir

    ir = build_ir(project)
    idx: dict[str, str] = {}
    for c in ir.parts:
        if not c.is_real:
            continue
        for key in (c.value,):
            if key:
                idx.setdefault(str(key).strip().lower(), c.ref)
    return idx


def to_design_spec(doc: dict[str, Any], project, page: str,
                   region: str, layout_mode: str = "template",
                   ) -> tuple[dict[str, Any], ImportReport]:
    """把识别结果转成 ``schdesign`` 吃的 design spec。"""
    rep = validate(doc)
    if not rep.ok:
        return {}, rep

    idx = _symbol_index(project)
    comps: list[dict[str, Any]] = []
    for p in doc.get("parts") or []:
        ref = str(p.get("ref")).strip()
        want = [str(p.get("symbol") or "").strip(),
                str(p.get("value") or "").strip()]
        tpl = None
        for key in want:
            if key and key.lower() in idx:
                tpl = idx[key.lower()]
                break
        if tpl is None:
            rep.unresolved.append(f"{ref}（{p.get('value') or p.get('symbol')}）")
            continue
        rep.resolved[ref] = tpl
        comp = {"ref": ref, "template": tpl}
        for k in ("x", "y", "rotation", "mirror"):
            if k in p:
                comp[k] = p[k]
        comps.append(comp)

    nets: dict[str, list[str]] = {}
    anon = 0
    for n in doc.get("nets") or []:
        name = str(n.get("name") or "").strip()
        if not name:
            anon += 1
            name = f"N{anon:02d}"
        nets[name] = [str(x) for x in n.get("pins") or []]

    for u in doc.get("uncertain") or []:
        note = u.get("note") if isinstance(u, dict) else str(u)
        rep.warnings.append(f"识别器标注为存疑：{note}")

    layout_groups = list(doc.get("layout_groups") or [])
    if layout_mode == "template" and not layout_groups:
        # 纯识别结果（circuit.json）没有二级分区模板 → 退到脚本布局；
        # 否则 schdesign 会拒绝：「layout_mode=template 需要 layout_groups 至少有一个二级分区」
        layout_mode = "script"
        rep.warnings.append("没有 layout_groups：layout_mode 由 template 退回 script")
    spec = {
        "page": page,
        "region": region,
        "layout_mode": layout_mode,
        "components": comps,
        "nets": nets,
        "layout_groups": layout_groups,
    }
    return spec, rep


def report_lines(rep: ImportReport) -> list[str]:
    out: list[str] = []
    if rep.errors:
        out.append("错误：")
        out += [f"  - {e}" for e in rep.errors]
    if rep.unresolved:
        out.append("工程里找不到对应符号（需先放置或补库）：")
        out += [f"  - {u}" for u in rep.unresolved]
    if rep.warnings:
        out.append("提示：")
        out += [f"  - {w}" for w in rep.warnings]
    if rep.ok and not rep.unresolved:
        out.append(f"可用：解析 {len(rep.resolved)} 个器件")
    return out
