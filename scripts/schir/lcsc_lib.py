"""LCSC 器件数据包 → 工程图页文档（离线格式转换，不发网络请求）。

把调用方已提供的器件 bundle（device JSON + symbol ``dataStr``）转成 ``.esch2``
的行日志记录：

* ``symbol_block_lines``   —— SYMBOL 块（图形/引脚/属性 + META）
* ``device_block_lines``   —— DEVICE 块（器件参数 META）
* ``component_lines``      —— 放置用的 COMPONENT + 子 ATTR 记录

bundle 内的名称、描述、引脚名等属于第三方内容，只当数据处理。
字段映射对照的是页里 EDA 自己导入的 LCSC 符号（例如 C1591 电容），
所以每条记录的字段名/形态都与真实工程文件一致。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

CLIENT = "937f3ab73c42ebe8"
EDIT_VERSION = "3.2.91"


def new_uuid() -> str:
    return uuid.uuid4().hex[:16]


def _fallback_part_id(dev: dict) -> str:
    """LCSC 里个别符号的 PART id 是空串（例：TYPE-C 16P QTWT）——按显示名生成一个。"""
    name = str(dev.get("display_title") or dev.get("title") or "LCSC_PART")
    safe = re.sub(r"[^0-9A-Za-z_+\-.]", "_", name).strip("_") or "LCSC_PART"
    return safe + ".1"


def _record(typ: str, ticket: int, ident: str | None, payload: dict) -> str:
    head: dict[str, Any] = {"type": typ, "ticket": ticket}
    if ident is not None:
        head["id"] = ident
    return (json.dumps(head, ensure_ascii=False, separators=(",", ":"))
            + "||"
            + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            + "|")


def _zindex(ident: Any, fallback: int) -> int:
    s = str(ident or "")
    if len(s) > 1 and s[0] == "e" and s[1:].isdigit():
        return int(s[1:])
    return fallback


def parse_symbol_doc(data_str: str):
    """解析 LCSC 的 symbol dataStr；返回 (arrs, part_id, bbox)。"""
    arrs: list[list[Any]] = []
    for ln in (data_str or "").split("\n"):
        ln = ln.strip()
        if not ln:
            continue
        try:
            a = json.loads(ln)
        except Exception:      # noqa: BLE001
            continue
        if isinstance(a, list) and a:
            arrs.append(a)
    part = next((a for a in arrs if a[0] == "PART"), None)
    if part is None:
        raise ValueError("LCSC 符号文档里没有 PART 行")
    part_id = str(part[1])
    meta = part[2] if len(part) > 2 and isinstance(part[2], dict) else {}
    bbox = list(meta.get("BBOX") or [0, 0, 0, 0])
    return arrs, part_id, bbox


# ---------------------------------------------------------------------------
# dataStr 元素 → 工程记录载荷
# ---------------------------------------------------------------------------


def _align_from_style(style: list | None) -> str:
    """LCSC FONTSTYLE 末位 = 水平对齐：0=左，1=中，2=右。

    EDA 原生符号的 Pin Number 是 ``RIGHT_BOTTOM``（文字从本体边缘向左伸，
    压在引脚线上方）；早先这里对所有 ATTR 硬编码 ``LEFT_BOTTOM``，引脚编号
    就从本体边缘向右伸进芯片本体，和 Pin Name 文字重叠（也压到旁边走线）。
    """
    if not style:
        return "LEFT_BOTTOM"
    last = style[-1]
    h = {0: "LEFT", 1: "CENTER", 2: "RIGHT"}.get(last, "LEFT")
    return f"{h}_BOTTOM"


def _attr_payload(part_id: str, a: list, z: int,
                 styles: dict[str, list] | None = None) -> dict:
    parent = str(a[2] or "") if len(a) > 2 else ""
    key = str(a[3]) if len(a) > 3 else ""
    val = a[4] if len(a) > 4 else ""
    kv = bool(a[5]) if len(a) > 5 else False
    vv = bool(a[6]) if len(a) > 6 else False
    x = a[7] if len(a) > 7 else None
    y = a[8] if len(a) > 8 else None
    rot = a[9] if len(a) > 9 else 0
    style_id = str(a[10]) if len(a) > 10 else ""
    align = _align_from_style((styles or {}).get(style_id))
    key = {"NAME": "Pin Name", "NUMBER": "Pin Number"}.get(key, key)
    return {
        "partId": part_id, "groupId": "", "locked": False, "zIndex": z,
        "parentId": parent, "key": key, "value": val,
        "keyVisible": kv, "valueVisible": vv,
        "x": x, "y": y, "rotation": rot or 0,
        "color": None, "fillColor": None, "fontFamily": None, "fontSize": None,
        "strikeout": False, "underline": False, "italic": False, "fontWeight": False,
        "align": align, "version": "2.0", "yAxisDirection": "up",
    }


def _pin_payload(part_id: str, a: list, z: int) -> dict:
    return {
        "partId": part_id, "groupId": "", "locked": False, "zIndex": z,
        "display": bool(a[2]) if len(a) > 2 else True,
        "x": a[4], "y": a[5],
        "length": a[6] if len(a) > 6 else 10,
        "rotation": (a[7] or 0) if len(a) > 7 else 0,
        "color": None, "pinShape": "NONE", "yAxisDirection": "up",
    }


def _rect_payload(part_id: str, a: list, z: int) -> dict:
    return {
        "partId": part_id, "groupId": "", "locked": False, "zIndex": z,
        "dotX1": a[2], "dotY1": a[3], "dotX2": a[4], "dotY2": a[5],
        "radiusX": a[6] if len(a) > 6 else 0,
        "radiusY": a[7] if len(a) > 7 else 0,
        "rotation": (a[8] or 0) if len(a) > 8 else 0,
        "strokeColor": None, "strokeStyle": None, "fillColor": None,
        "strokeWidth": None, "fillStyle": None, "yAxisDirection": "up",
    }


def _ellipse_payload(part_id: str, a: list, z: int) -> dict:
    # 工程里 radiusY 是负的（对照 EDA 自己导入的 MC1496 符号）
    return {
        "partId": part_id, "groupId": "", "locked": False, "zIndex": z,
        "centerX": a[2], "centerY": a[3],
        "radiusX": a[4], "radiusY": -a[5],
        "rotation": (a[6] or 0) if len(a) > 6 else 0,
        "strokeColor": None, "strokeStyle": None, "fillColor": None,
        "strokeWidth": None, "fillStyle": None, "yAxisDirection": "up",
    }


def _poly_payload(part_id: str, a: list, z: int) -> dict:
    flat = a[2] if len(a) > 2 else []
    pts = [{"x": flat[i], "y": flat[i + 1]}
           for i in range(0, len(flat) - 1, 2)]
    return {
        "partId": part_id, "groupId": "", "locked": False, "zIndex": z,
        "points": pts, "closed": bool(a[3]) if len(a) > 3 else False,
        "strokeColor": None, "strokeStyle": None, "fillColor": None,
        "strokeWidth": None, "fillStyle": None, "yAxisDirection": "up",
    }


def _circle_payload(part_id: str, a: list, z: int) -> dict:
    # LCSC: ["CIRCLE", id, cx, cy, radius, style, ?]
    return {
        "partId": part_id, "groupId": "", "locked": False, "zIndex": z,
        "centerX": a[2], "centerY": a[3], "radius": a[4],
        "strokeColor": None, "strokeStyle": None, "fillColor": None,
        "strokeWidth": None, "fillStyle": None, "yAxisDirection": "up",
    }


_CONVERTERS = {
    "ATTR": _attr_payload,
    "PIN": _pin_payload,
    "RECT": _rect_payload,
    "ELLIPSE": _ellipse_payload,
    "CIRCLE": _circle_payload,
    "POLY": _poly_payload,
}
_SKIP = {"DOCTYPE", "HEAD", "LINESTYLE", "FONTSTYLE"}


def _tags_of(dev: dict) -> list[str]:
    tags = dev.get("tags")
    out: list[str] = []
    if isinstance(tags, dict):
        for k in ("parent_tag", "child_tag"):
            t = tags.get(k) or {}
            nm = t.get("name_cn") or t.get("name")
            if nm:
                out.append(str(nm))
    elif isinstance(tags, list):
        out = [str(t) for t in tags]
    return out


def symbol_block_lines(bundle: dict, doc_uuid: str | None = None):
    """返回 (lines, doc_uuid, part_id)。"""
    sym = bundle.get("symbol") or {}
    arrs, part_id, bbox = parse_symbol_doc(sym.get("dataStr") or "")
    styles = {str(a[1]): a for a in arrs if a[0] == "FONTSTYLE"}
    dev = bundle.get("device") or {}
    if not part_id:
        part_id = _fallback_part_id(dev)
    src_uuid = ((bundle.get("fetched") or {}).get("symbol_uuid")
                or (dev.get("symbol") or {}).get("uuid") or "")
    owner = ((dev.get("owner") or {}).get("uuid") or "")
    doc_uuid = doc_uuid or new_uuid()
    now = int(time.time() * 1000)
    tk = 0

    def nxt() -> int:
        nonlocal tk
        tk += 1
        return tk

    lines: list[str] = [
        _record("DOCHEAD", nxt(), None, {
            "docType": "SYMBOL", "client": CLIENT, "uuid": doc_uuid,
            "updateTime": now, "version": str(now), "editVersion": EDIT_VERSION,
            "user": {"uuid": doc_uuid}}),
        _record("CANVAS", nxt(), "CANVAS",
                {"originX": 0, "originY": 0, "yAxisDirection": "up"}),
        _record("PART", nxt(), part_id, {"BBOX": bbox, "title": part_id}),
    ]

    seq = 0
    for a in arrs:
        typ = str(a[0])
        if typ in _SKIP or typ == "PART":
            continue
        conv = _CONVERTERS.get(typ)
        if conv is None:
            continue
        seq += 1
        ident = str(a[1]) if len(a) > 1 else f"e{seq}"
        z = _zindex(ident, seq)
        if typ == "ATTR":
            payload = _attr_payload(part_id, a, z, styles)
        else:
            payload = conv(part_id, a, z)
        lines.append(_record(typ, nxt(), ident, payload))

    meta = {
        "title": str(dev.get("display_title") or dev.get("title") or ""),
        "description": str(dev.get("description") or ""),
        "tags": _tags_of(dev),
        "docType": 2,
        "source": f"{src_uuid}|{owner}",
    }
    lines.append(_record("META", nxt(), "META", meta))
    return lines, doc_uuid, part_id


def device_block_lines(bundle: dict, doc_uuid: str, sym_doc_uuid: str):
    """返回 DEVICE 块的行（DOCHEAD + META）。"""
    dev = bundle.get("device") or {}
    src_uuid = dev.get("uuid") or (bundle.get("fetched") or {}).get("device_uuid") or ""
    owner = ((dev.get("owner") or {}).get("uuid") or "")
    attrs = dict(dev.get("attributes") or {})
    attrs["Symbol"] = sym_doc_uuid
    attrs["Footprint"] = ""
    now = int(time.time() * 1000)
    head = _record("DOCHEAD", 1, None, {
        "docType": "DEVICE", "client": CLIENT, "uuid": doc_uuid,
        "updateTime": now, "version": str(now), "editVersion": EDIT_VERSION,
        "user": {"uuid": doc_uuid}})
    meta = _record("META", 2, "META", {
        "title": str(dev.get("display_title") or dev.get("title") or ""),
        "tags": _tags_of(dev),
        "source": f"{src_uuid}|{owner}",
        "images": dev.get("images") or [],
        "attributes": attrs,
    })
    return [head, meta]


def component_lines(bundle: dict, *, ref: str, x: float, y: float,
                    rotation: float = 0.0, mirror: bool = False,
                    sym_doc_uuid: str = "", dev_doc_uuid: str = "",
                    ticket_start: int = 1, value: str | None = None,
                    zindex: int | None = None):
    """COMPONENT + 子 ATTR 的记录行（ticket 从 ticket_start 开始递增）。"""
    sym = bundle.get("symbol") or {}
    _arrs, part_id, bbox = parse_symbol_doc(sym.get("dataStr") or "")
    dev = bundle.get("device") or {}
    if not part_id:
        part_id = _fallback_part_id(dev)
    attrs = dict(dev.get("attributes") or {})

    comp_id = new_uuid()
    comp_payload = {
        "partId": part_id, "x": x, "y": y, "rotation": rotation,
        "isMirror": bool(mirror), "attrs": {},
        "zIndex": zindex if zindex is not None else 1,
        "yAxisDirection": "up",
    }
    lines = [_record("COMPONENT", ticket_start, comp_id, comp_payload)]
    tk = ticket_start

    def nxt() -> int:
        nonlocal tk
        tk += 1
        return tk

    # 组装属性表：设备属性 + 放置相关字段
    table: dict[str, Any] = {}
    table["Symbol"] = sym_doc_uuid
    table["Device"] = dev_doc_uuid
    table["Unique ID"] = comp_id[:8]
    table["Add into BOM"] = str(attrs.get("Add into BOM") or "yes")
    table["Convert to PCB"] = str(attrs.get("Convert to PCB") or "yes")
    table["Designator"] = ref
    table["Footprint"] = ""
    for k in ("Name", "Value"):
        if attrs.get(k) not in (None, ""):
            table[k] = attrs[k]
    if value is not None:
        table["Name"] = value
        table["Value"] = value
    for k, v in attrs.items():
        if k in ("Symbol", "Designator", "Footprint"):
            continue
        table.setdefault(k, v)
    for k in ("Reuse Block", "Group ID", "Channel ID"):
        table.setdefault(k, None)

    bw = float(bbox[2]) - float(bbox[0])
    bh = float(bbox[3]) - float(bbox[1])
    for i, (key, val) in enumerate(table.items()):
        shown = key in ("Designator", "Name")
        if key == "Designator":
            tx, ty = x + float(bbox[0]), y + float(bbox[3])
        elif key == "Name":
            tx, ty = x + float(bbox[0]), y + float(bbox[1]) - 10.0
        else:
            tx, ty = None, None
        lines.append(_record("ATTR", nxt(), new_uuid(), {
            "x": tx, "y": ty, "rotation": 0,
            "color": None, "fontFamily": None, "fontSize": None,
            "fontWeight": False, "italic": False, "underline": False,
            "align": None, "value": val,
            "keyVisible": None,
            "valueVisible": True if shown else None,
            "key": key, "fillColor": None,
            "parentId": comp_id, "zIndex": i + 1, "locked": False,
            "yAxisDirection": "up",
        }))
    return lines, comp_id


# ---------------------------------------------------------------------------
# 注入图页
# ---------------------------------------------------------------------------


def inject_blocks(project, page_key: str, blocks: list[list[str]]) -> int:
    """把若干文档块（每块一组行）插到目标页 SCH_PAGE 块之前。返回插入行数。"""
    page = next((p for p in project.pages if p.key == page_key), None)
    if page is None:
        raise RuntimeError(f"找不到图页 {page_key}")
    from .writer import load_page_context

    ctx = load_page_context(project, page_key)
    if ctx is None:
        raise RuntimeError(f"找不到 SCH_PAGE 块：{page_key}")
    insert_at = ctx.block.start_line - 1          # 0-based line index
    path = page.path
    with open(path, "rb") as fh:
        text = fh.read().decode("utf-8")
    rows = text.split("\n")
    flat = [ln for blk in blocks for ln in blk]
    if insert_at > 0 and rows[insert_at - 1].strip() and not rows[insert_at - 1].endswith("|"):
        rows[insert_at - 1] += "|"
    rows[insert_at:insert_at] = flat
    new_text = "\n".join(rows)
    if not new_text.endswith("\n"):
        new_text += "\n"
    tmp = path + ".schemjenny.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(new_text)
    import os
    os.replace(tmp, path)
    return len(flat)
