"""记录层残留（无主记录）的扫描与清理。

IR 只建模器件/导线/旗标/分区，但 EDA 页面里还有两类“子记录”，删父对象时
必须一起删掉，否则 EDA 上会留下可见的残渣：

* **器件针脚级 ATTR**：``parentId == "<器件 id>-<针脚本地 id>"``，例如
  ``Pin Name`` / ``Pin Number`` / ``NO_CONNECT``（未用脚上的 X 标记）——
  删器件只删 ``parentId == 器件 id`` 的属性就会漏掉这些；
* **导线的子记录**：``LINE``（``lineGroup == wire id``）与挂在导线上的
  ``ATTR``（``NET`` 等）。

本模块按页扫描“父已不存在的子记录”，可由 ``schcheck`` 报告，也可清理。
"""

from __future__ import annotations

from typing import Any

from . import logdoc
from .writer import append_page_lines, delete_line, load_page_context


def _page_state(project, page_key: str):
    ctx = load_page_context(project, page_key)
    return ctx


def orphan_records(project, page_key: str) -> list[tuple[str, str, str]]:
    """返回该页上父记录已不存在的子记录 [(type, id, reason)]。"""
    ctx = _page_state(project, page_key)
    if ctx is None:
        return []
    state = ctx.state
    comp_ids = {i for (t, i) in state if t == "COMPONENT"}
    wire_ids = {i for (t, i) in state if t == "WIRE"}
    out: list[tuple[str, str, str]] = []
    for (typ, ident), val in state.items():
        if not isinstance(val, dict):
            continue
        par = str(val.get("parentId") or "")
        if typ == "ATTR":
            if not par:
                continue                      # 页级属性（_NETLABEL_ 等），无父属正常
            if par in comp_ids or par in wire_ids:
                continue
            if "-" in par and par.split("-", 1)[0] in comp_ids:
                continue                      # 针脚级属性，父在
            out.append((typ, ident, f"parentId {par} 不存在"))
        elif typ == "LINE":
            lg = str(val.get("lineGroup") or "")
            if lg and lg not in wire_ids:
                out.append((typ, ident, f"lineGroup {lg} 不存在"))
    return out


def clean_orphans(project, page_key: str) -> int:
    """删除该页上的无主记录，返回删除条数。"""
    recs = orphan_records(project, page_key)
    if not recs:
        return 0
    ctx = _page_state(project, page_key)
    ticket = ctx.max_ticket + 1
    lines = []
    for typ, ident, _why in recs:
        lines.append(delete_line(typ, ticket, ident))
        ticket += 1
    append_page_lines(project, page_key, lines, make_backup=True)
    return len(recs)
