"""新建一块板子（板 + 原理图目录 + 首页 P1）。

工程里"板子"的登记分散在三处，必须一起做：

* ``profile.boards``      —— 板 uuid / 标题 / zIndex
* ``profile.schematics``  —— 原理图 uuid / 名称 / 所属 board
* ``profile.sheets``      —— 图页 uuid / 标题 / schematic_uuid

文件侧：``sch/<schematic>/<name>.ecfg``（DOCHEAD(docType=SCH) + META，
META.board 指向板 uuid）与 首页 ``p1.esch2``（图纸/标题栏从现有页复制）。
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import time
import uuid

from . import logdoc
from . import writer
from .project import Project


def _new_page_lines(src_blocks, page_block, frame, *, page_uuid: str, page_title: str,
                    schematic_uuid: str, schematic_dir: str, project, now_ms: int):
    head = page_block.head or {}
    counter = [0]

    def next_ticket() -> int:
        counter[0] += 1
        return counter[0]

    lines: list[str] = []
    if frame:
        wanted = {frame[3], frame[4]}
        for block in src_blocks:
            if block.doc_type == "BLOB":
                lines.extend(writer._copy_block_lines(block, next_ticket))
            elif block.doc_type in ("SYMBOL", "DEVICE") and block.uuid in wanted:
                lines.extend(writer._copy_block_lines(block, next_ticket))

    head_payload = {
        "docType": "SCH_PAGE",
        "client": head.get("client") or "",
        "uuid": page_uuid,
        "updateTime": now_ms,
        "version": str(now_ms),
        "editVersion": head.get("editVersion") or "4.1.123",
        "user": {},
    }
    lines.append(writer._dochead_line(next_ticket(), head_payload))
    lines.append(writer.record_line(
        "CANVAS", next_ticket(), "CANVAS",
        {"originX": 0, "originY": 0, "yAxisDirection": "up"},
    ))
    lines.append(writer.record_line(
        "META", next_ticket(), "META",
        {"title": page_title, "schematic": schematic_uuid, "source": "", "zIndex": 1},
    ))
    if frame:
        lines.extend(writer._frame_lines(
            frame, page_uuid, page_title, 1, 1, project, schematic_dir, next_ticket,
        ))
    return lines


def create_board(project, title: str, *, schematic_name: str | None = None,
                 page_title: str = "P1"):
    """新建一块板（含一个原理图目录和首页 P1）。返回新页的 PageRef。"""
    full = Project.open(project.path)
    if not full.pages:
        raise RuntimeError("工程里没有可作图框模板的图页")
    src = full.pages[0]
    src_blocks = logdoc.split_documents(logdoc.load_records(src.path))
    page_block = next((b for b in src_blocks if b.doc_type == "SCH_PAGE"), None)
    if page_block is None:
        raise RuntimeError("模板页缺少 SCH_PAGE 块")
    frame = writer._page_frame_info(page_block)

    board_uuid = uuid.uuid4().hex[:16]
    schematic_uuid = uuid.uuid4().hex[:16]
    sname = schematic_name or "".join(
        ch if (ch.isalnum() or ch in "_-") else "_" for ch in title) or "Schematic"
    sch_root = os.path.join(full.root, "sch")
    base = os.path.join(sch_root, sname)
    if os.path.exists(base):
        raise RuntimeError(f"原理图目录已存在：{base}")
    os.makedirs(base)

    now_ms = int(time.time() * 1000)
    page_uuid = uuid.uuid4().hex[:16]

    # .ecfg：DOCHEAD(docType SCH) + META(board)
    ecfg_path = os.path.join(base, sname + ".ecfg")
    ecfg_lines = [
        writer._dochead_line(13, {
            "docType": "SCH",
            "client": (page_block.head or {}).get("client") or "c20b89e90cea993f",
            "uuid": schematic_uuid,
            "updateTime": now_ms, "version": str(now_ms),
            "editVersion": (page_block.head or {}).get("editVersion") or "4.1.123",
            "user": {},
        }),
        writer.record_line("META", 15, "META", {
            "title": sname, "board": board_uuid, "zIndex": None,
        }),
    ]
    with open(ecfg_path, "w", encoding="utf-8", newline="") as fh:
        fh.write("\n".join(ecfg_lines) + "\n")

    # 首页：图框用新板标题（_frame_lines 取 index 里第一个 board title）
    idx_path = full.path
    with open(idx_path, encoding="utf-8") as fh:
        idx = json.load(fh)
    profile = idx.setdefault("profile", {})
    boards = profile.setdefault("boards", {})
    zs = [int(v.get("zIndex") or 0) for v in boards.values() if isinstance(v, dict)]
    board_item = {"uuid": board_uuid, "title": title,
                  "zIndex": (max(zs) if zs else 0) + 1}
    mem_index = copy.deepcopy(idx)
    mem_profile = mem_index.setdefault("profile", {})
    mem_profile.setdefault("boards", {})
    mem_profile["boards"] = {board_uuid: board_item,
                             **{k: v for k, v in mem_profile["boards"].items() if k != board_uuid}}
    frame_proj = copy.copy(full)
    frame_proj.index = mem_index

    lines = _new_page_lines(
        src_blocks, page_block, frame,
        page_uuid=page_uuid, page_title=page_title,
        schematic_uuid=schematic_uuid, schematic_dir=sname,
        project=frame_proj, now_ms=now_ms,
    )
    page_path = os.path.join(base, "p1.esch2")
    with open(page_path, "w", encoding="utf-8", newline="") as fh:
        fh.write("\n".join(lines) + "\n")

    # 索引登记
    boards[board_uuid] = board_item
    schematics = profile.setdefault("schematics", {})
    schematics[schematic_uuid] = {
        "uuid": schematic_uuid, "name": sname, "board": board_uuid,
        "version": str(now_ms), "updateTime": now_ms,
    }
    sheets = profile.setdefault("sheets", {})
    sheets[page_uuid] = {
        "uuid": page_uuid, "title": page_title, "schematic_uuid": schematic_uuid,
        "zIndex": 1, "source": "", "version": str(now_ms), "updateTime": now_ms,
    }
    idx["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    for key in ("ticket", "g_ticket"):
        if isinstance(idx.get(key), int):
            idx[key] += 1
    backup = idx_path + f".schemjenny-{time.strftime('%Y%m%d-%H%M%S')}.bak"
    shutil.copy2(idx_path, backup)
    tmp = idx_path + ".schemjenny.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        json.dump(idx, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, idx_path)

    reopened = Project.open(idx_path)
    page = next(p for p in reopened.pages if p.key == f"{sname}/{page_title}")
    return page
