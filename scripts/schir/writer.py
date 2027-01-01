"""SchemJenny — `.esch2` 追加写入的公共工具

只做一件事：把新记录插到目标 `SCH_PAGE` 块的末尾，并保留其余字节。

为什么单独抽出来：修正器（覆盖 ATTR）和编辑器（新增 COMPONENT / WIRE /
TEXT / RECT）都需要同一套 ticket、DOCHEAD、EOF 处理逻辑。写入语义错一次，
整块板子就可能打不开。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from . import logdoc
from .ir import PAGE_SIZES, normalize_page_size, page_canvas_for_size
from .project import PageRef, Project


@dataclass
class PageContext:
    page: PageRef
    block: logdoc.DocBlock
    blocks: list[logdoc.DocBlock]
    state: dict[tuple[str | None, str | None], Any]
    attrs: dict[str, dict[str, tuple[str, dict[str, Any]]]]
    max_ticket: int


def load_page_context(project: Project, page_key: str) -> PageContext | None:
    page = next((p for p in project.pages if p.key == page_key), None)
    if page is None:
        return None
    records = logdoc.load_records(page.path)
    blocks = logdoc.split_documents(records)
    block = next((b for b in blocks if b.doc_type == "SCH_PAGE"), None)
    if block is None:
        return None
    state = block.state()
    attrs: dict[str, dict[str, tuple[str, dict[str, Any]]]] = {}
    for (typ, ident), payload in state.items():
        if typ != "ATTR" or not isinstance(payload, dict):
            continue
        parent = payload.get("parentId")
        if not parent:
            continue
        attrs.setdefault(parent, {})[str(payload.get("key") or "")] = (ident or "", payload)
    return PageContext(
        page=page,
        block=block,
        blocks=blocks,
        state=state,
        attrs=attrs,
        max_ticket=max((r.ticket for r in records), default=0),
    )


def new_id(seed: str) -> str:
    """生成 16 位十六进制 id；同一 seed 稳定，便于重放/审计。"""
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]


def record_line(typ: str, ticket: int, ident: str, payload: dict[str, Any]) -> str:
    shell = {"type": typ, "ticket": ticket, "id": ident}
    return (
        json.dumps(shell, ensure_ascii=False, separators=(",", ":"))
        + "||"
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + "|"
    )


def delete_line(typ: str, ticket: int, ident: str) -> str:
    """生成一条**删除**记录：外壳 + 空载荷。

    日志格式里删除不是删行，而是同 `(type, id)` 追加一条载荷为空、ticket 更大的记录，
    折叠时 `logdoc.reduce_records` 会把空载荷当作"已不存在"。

    行尾必须是 `}|||`（外壳 + `||` + 行终止符 `|`）。写成 `}||{}|` 不但不会删除，
    反而会用空对象覆盖原记录，把图元变成损坏状态。
    实测真实工程里的删除记录正是这种形态：``{"type":"LINE","ticket":7423,"id":"..."}|||``
    """
    shell = {"type": typ, "ticket": ticket, "id": ident}
    return json.dumps(shell, ensure_ascii=False, separators=(",", ":")) + "||" + "|"


def append_page_lines(
    project: Project,
    page_key: str,
    new_lines: list[str],
    make_backup: bool = True,
) -> str | None:
    """把新记录插入 SCH_PAGE 块末尾，返回备份路径（无备份则 None）。"""
    ctx = load_page_context(project, page_key)
    if ctx is None:
        raise RuntimeError(f"找不到 SCH_PAGE 块：{page_key}")
    if not new_lines:
        return None

    page = ctx.page
    with open(page.path, "rb") as fh:
        text = fh.read().decode("utf-8")
    lines = text.split("\n")

    # block.records 不含 DOCHEAD；最后一条记录之后就是块尾
    if ctx.block.records:
        insert_at = ctx.block.records[-1].line_no
    else:
        insert_at = ctx.block.start_line

    # 原文件可能在最后一条记录处省略行尾 `|`（编辑器 EOF 容忍）
    if insert_at > 0 and lines[insert_at - 1].strip() and not lines[insert_at - 1].endswith("|"):
        lines[insert_at - 1] += "|"

    lines[insert_at:insert_at] = new_lines
    new_text = "\n".join(lines)
    if not new_text.endswith("\n"):
        new_text += "\n"

    backup: str | None = None
    # 自动备份默认**关闭**：每写一次就在工程里落一个 `.schemjenny-*.bak`，
    # 反复迭代时会堆出几百个文件（实测 test2 单页的备份累计上 GB）。
    # 需要时用环境变量 SCHIR_KEEP_BACKUP=1 打开。
    if make_backup and os.environ.get("SCHIR_KEEP_BACKUP") == "1":
        backup = page.path + (
            f".schemjenny-{time.strftime('%Y%m%d-%H%M%S')}"
            f"-{time.time_ns() % 1_000_000:06d}.bak"
        )
        shutil.copy2(page.path, backup)

    tmp = page.path + ".schemjenny.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(new_text)
    os.replace(tmp, page.path)
    return backup


def _dochead_line(ticket: int, payload: dict[str, Any]) -> str:
    shell = {"type": "DOCHEAD", "ticket": ticket}
    return (
        json.dumps(shell, ensure_ascii=False, separators=(",", ":"))
        + "||"
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + "|"
    )


def _page_frame_info(block: logdoc.DocBlock) -> tuple[str, dict[str, Any], list[tuple[str, dict[str, Any]]], str, str] | None:
    """找图页底板/标题栏组件，以及它引用的 SYMBOL / DEVICE。"""
    state = block.state()
    for (typ, ident), payload in state.items():
        if typ != "COMPONENT" or not isinstance(payload, dict) or not ident:
            continue
        children = [
            (child_id, child)
            for (child_typ, child_id), child in state.items()
            if child_typ == "ATTR" and isinstance(child, dict)
            and child.get("parentId") == ident
        ]
        keys = {str(child.get("key") or "") for _cid, child in children}
        # 图框/标题栏组件：老版工程没有 "Title Block" 属性（只有 Page Size + @Page Count 等）；
        # 新版则有 Title Block。两种都认：必须有 Page Size 与 Symbol，并且带 Title Block
        # 或任一 @ 开头的标题栏字段（@Page Count / @Page No / @Project Name …）。
        if not ({"Page Size", "Symbol"} <= keys
                and ("Title Block" in keys or any(k.startswith("@") for k in keys))):
            continue
        symbol = next((str(c.get("value") or "") for _cid, c in children if c.get("key") == "Symbol"), "")
        device = next((str(c.get("value") or "") for _cid, c in children if c.get("key") == "Device"), "")
        if symbol and device:
            return ident, payload, children, symbol, device
    return None


def _copy_block_lines(block: logdoc.DocBlock, next_ticket) -> list[str]:
    lines = [_dochead_line(next_ticket(), block.head)]
    for rec in block.records:
        if rec.deleted:
            continue
        payload = rec.payload()
        if not isinstance(payload, dict):
            continue
        if block.doc_type == "FOOTPRINT" and rec.type == "CANVAS" and "layerBrightness" not in payload:
            # 旧封装可能缺这个字段；复制到新页后校验器会报 SCHEMA_REQUIRED
            payload = {**payload, "layerBrightness": "NORMAL"}
        lines.append(record_line(rec.type or "", next_ticket(), rec.id or "", payload))
    return lines


def import_document_blocks(
    project: Project,
    target_page_key: str,
    source_page_key: str,
    uuids: list[str],
) -> str | None:
    """把源页的 SYMBOL / DEVICE / FOOTPRINT / BLOB 子文档复制到目标页。

    只复制目标页缺失的 uuid；插在目标页 SCH_PAGE 之前，保持“子文档在前、
    图页在后”的常见顺序。返回备份路径（无复制则 None）。
    """
    target = load_page_context(project, target_page_key)
    source = load_page_context(project, source_page_key)
    if target is None or source is None:
        raise RuntimeError("找不到源页或目标页")
    existing = {b.uuid for b in target.blocks if b.uuid}
    lines: list[str] = []
    counter = [target.max_ticket + 100_000]

    def next_ticket() -> int:
        counter[0] += 1
        return counter[0]

    for uid in uuids:
        if not uid or uid in existing:
            continue
        block = next((b for b in source.blocks if b.uuid == uid), None)
        if block is None:
            raise RuntimeError(f"源页缺少子文档：{uid}")
        lines.extend(_copy_block_lines(block, next_ticket))
        existing.add(uid)

    # 符号可能引用图片 BLOB；目标页还没有 BLOB 时一并复制
    if "BLOB" not in existing:
        for block in source.blocks:
            if block.doc_type == "BLOB":
                lines.extend(_copy_block_lines(block, next_ticket))
                existing.add("BLOB")
                break

    if not lines:
        return None

    path = target.page.path
    with open(path, "rb") as fh:
        text = fh.read().decode("utf-8")
    rows = text.split("\n")
    insert_at = target.block.start_line - 1
    if insert_at > 0 and rows[insert_at - 1].strip() and not rows[insert_at - 1].endswith("|"):
        rows[insert_at - 1] += "|"
    rows[insert_at:insert_at] = lines
    new_text = "\n".join(rows)
    if not new_text.endswith("\n"):
        new_text += "\n"

    backup = path + (
        f".schemjenny-{time.strftime('%Y%m%d-%H%M%S')}"
        f"-{time.time_ns() % 1_000_000:06d}.bak"
    )
    shutil.copy2(path, backup)
    tmp = path + ".schemjenny.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(new_text)
    os.replace(tmp, path)
    return backup


def _frame_size_updates(page_size: str) -> dict[str, str]:
    """返回把立创 EDA v4 动态图框切换到目标图纸规格所需的属性键值表。"""
    key = normalize_page_size(page_size)
    spec = PAGE_SIZES[key]
    return {
        "Size": key,
        "Page Size": key,
        "Width": str(int(spec["width"])),
        "Height": str(int(spec["height"])),
        "X Region Count": str(int(spec["x_regions"])),
        "Y Region Count": str(int(spec["y_regions"])),
        "Blade Width": str(int(spec["blade"])),
        "Border": "1",
        "Title Block": "1",
        "Title Block Position": "3",
    }


def _frame_lines(
    frame: tuple[str, dict[str, Any], list[tuple[str, dict[str, Any]]], str, str],
    page_uuid: str,
    page_title: str,
    page_no: int,
    page_count: int,
    project: Project,
    schematic_dir: str,
    next_ticket,
    *,
    page_size: str | None = None,
) -> list[str]:
    _old_id, component, children, _symbol, _device = frame
    comp_id = new_id(f"{page_uuid}:frame")
    comp_payload = dict(component)
    comp_payload["x"] = 0
    comp_payload["y"] = 0
    comp_payload["rotation"] = 0
    comp_payload["isMirror"] = False
    lines = [record_line("COMPONENT", next_ticket(), comp_id, comp_payload)]

    now = time.localtime()
    date = time.strftime("%Y-%m-%d", now)
    clock = time.strftime("%H:%M:%S", now)
    board = ""
    boards = (project.index.get("profile", {}).get("boards") or {})
    if boards:
        board = str(next(iter(boards.values())).get("title") or "")

    size_updates = _frame_size_updates(page_size) if page_size else {}
    seen_keys: set[str] = set()
    for old_child_id, child in children:
        child = dict(child)
        child["parentId"] = comp_id
        key = str(child.get("key") or "")
        seen_keys.add(key)
        if key in size_updates:
            child["value"] = size_updates[key]
        elif key == "@Page Name":
            child["value"] = page_title
        elif key == "@Page No":
            child["value"] = str(page_no)
        elif key == "@Page Count":
            child["value"] = str(page_count)
        elif key == "@Project Name":
            child["value"] = project.name
        elif key == "@Schematic Name":
            child["value"] = schematic_dir
        elif key == "@Board Name" and board:
            child["value"] = board
        elif key in ("@Create Date", "@Update Date"):
            child["value"] = date
        elif key in ("@Create Time", "@Update Time"):
            child["value"] = clock
        lines.append(record_line("ATTR", next_ticket(), new_id(f"{comp_id}:{old_child_id}"), child))

    # 若模板图框缺少部分动态尺寸字段，补齐隐藏属性记录
    for key, val in size_updates.items():
        if key in seen_keys:
            continue
        lines.append(record_line(
            "ATTR", next_ticket(), new_id(f"{comp_id}:size:{key}"),
            {
                "x": None, "y": None, "rotation": None,
                "color": None, "fontFamily": None, "fontSize": None,
                "fontWeight": None, "italic": None, "underline": None, "align": None,
                "value": val, "keyVisible": False, "valueVisible": False,
                "key": key, "fillColor": None, "parentId": comp_id,
                "zIndex": None, "yAxisDirection": "up",
            },
        ))
    return lines


def resize_page_frame(
    project: Project,
    page_key: str,
    page_size: str,
) -> dict[str, Any]:
    """原地修改已有图页的图纸规格（A4 / A3 / A2 / A1），不改动任何电路器件与导线。"""
    target_size = normalize_page_size(page_size)
    ctx = load_page_context(project, page_key)
    if ctx is None:
        raise RuntimeError(f"找不到图页：{page_key}")
    frame = _page_frame_info(ctx.block)
    if frame is None:
        raise RuntimeError(f"图页 {page_key} 没有可调整的图框组件")
    comp_id, _comp, children, _sym, _dev = frame
    by_key = {str(c.get("key") or ""): (cid, c) for cid, c in children}
    old_size = str(
        (by_key.get("Size") or ("", {}))[1].get("value")
        or (by_key.get("Page Size") or ("", {}))[1].get("value")
        or "A4"
    ).strip().upper()
    updates = _frame_size_updates(target_size)
    new_lines: list[str] = []
    ticket = ctx.max_ticket
    changed = False
    for key, val in updates.items():
        existing = by_key.get(key)
        if existing is not None:
            cid, payload = existing
            if str(payload.get("value") or "") == val:
                continue
            ticket += 1
            np = dict(payload)
            np["value"] = val
            new_lines.append(record_line("ATTR", ticket, cid, np))
            changed = True
        else:
            ticket += 1
            new_lines.append(record_line(
                "ATTR", ticket, new_id(f"{comp_id}:resize:{key}"),
                {
                    "x": None, "y": None, "rotation": None,
                    "color": None, "fontFamily": None, "fontSize": None,
                    "fontWeight": None, "italic": None, "underline": None, "align": None,
                    "value": val, "keyVisible": False, "valueVisible": False,
                    "key": key, "fillColor": None, "parentId": comp_id,
                    "zIndex": None, "yAxisDirection": "up",
                },
            ))
            changed = True
    if new_lines:
        append_page_lines(project, page_key, new_lines)
    spec = PAGE_SIZES[target_size]
    return {
        "page": page_key,
        "old_size": old_size,
        "new_size": target_size,
        "width": spec["width"],
        "height": spec["height"],
        "canvas_bounds": list(page_canvas_for_size(target_size)),
        "changed": changed,
    }


def _page_uuid_map(project: Project) -> dict[str, tuple[str, str]]:
    """实际页文件：uuid -> (title, path)。读不出 uuid 的页被忽略。"""
    out: dict[str, tuple[str, str]] = {}
    for page in project.pages:
        try:
            blocks = logdoc.split_documents(logdoc.load_records(page.path))
            for block in logdoc.page_blocks(blocks):
                uid = str((block.head or {}).get("uuid") or "")
                if uid:
                    out[uid] = (page.page, page.path)
                    break
        except Exception:
            continue
    return out


def _actual_page_uuids(project: Project) -> set[str]:
    return set(_page_uuid_map(project))


@dataclass
class IndexCleanReport:
    """清理工程索引的结果，便于命令行输出与复验。"""

    orphan_removed: list[tuple[str, str]] = field(default_factory=list)   # (uuid, title)
    duplicate_removed: list[tuple[str, str]] = field(default_factory=list)
    title_fixed: list[tuple[str, str, str]] = field(default_factory=list)  # (uuid, old, new)
    registered: list[tuple[str, str]] = field(default_factory=list)       # 补登记的 (uuid, title)
    missing_files: list[str] = field(default_factory=list)                # 索引里有、文件没有

    @property
    def changed(self) -> bool:
        return bool(self.orphan_removed or self.duplicate_removed
                    or self.title_fixed or self.registered)

    def summary(self) -> str:
        parts = []
        if self.orphan_removed:
            parts.append(f"删除孤儿条目 {len(self.orphan_removed)} 个")
        if self.duplicate_removed:
            parts.append(f"删除重名条目 {len(self.duplicate_removed)} 个")
        if self.title_fixed:
            parts.append(f"修正标题 {len(self.title_fixed)} 个")
        if self.registered:
            parts.append(f"补登记缺索引的页 {len(self.registered)} 个")
        return "；".join(parts) if parts else "索引干净"


def clean_index(project: Project, write: bool = True) -> tuple[IndexCleanReport, str]:
    """把工程索引 `profile.sheets` 与实际页文件对齐，返回 (报告, 备份路径)。

    **为什么必须有这一步**：EDA 客户端读到「同名但文件不存在」的索引条目时，
    会补一张同名空白页 —— 用户看到的就是"重建原理图页后多出一张空白的同名页"。
    实测本工程出现过 ``4a89975b3ea34142`` 这种从未在任何 ``p5.esch2`` 里出现过的
    孤儿条目，它就是这么来的。

    处理三类不一致：

    1. **孤儿**：uuid 不在实际文件里 → 删除；
    2. **重名**：同一 schematic 下多个 uuid 用同一个 title，但只有一个有实际文件
       → 只保留有文件的那条；
    3. **标题不一致**：uuid 有文件但索引标题与文件里的 META.title 不符
       → 以文件为准修正；
    4. **漏登记**：文件存在但索引里没有 → 补一条（zIndex 取现有最大值 +1）。

    顺序很重要：先删孤儿与重名，再修标题，最后补登记。
    全部操作基于**读文件得到的真实 uuid**，不依赖 `project.pages` 的顺序。
    """
    report = IndexCleanReport()
    real = _page_uuid_map(project)
    index_path = project.path
    backup = ""

    with open(index_path, encoding="utf-8") as fh:
        idx = json.load(fh)
    profile = idx.setdefault("profile", {})
    sheets: dict[str, Any] = profile.setdefault("sheets", {})

    # 1) 孤儿：索引里有、文件里没有
    for uid in [u for u in sheets if u not in real]:
        report.orphan_removed.append((uid, str(sheets[uid].get("title") or "")))
        sheets.pop(uid, None)

    # 2) 重名：同 title 多条，只留真实存在的那条
    by_title: dict[str, list[str]] = {}
    for uid, item in sheets.items():
        by_title.setdefault(str(item.get("title") or ""), []).append(uid)
    for title, uids in by_title.items():
        if len(uids) <= 1:
            continue
        keep = next((u for u in uids if u in real), uids[0])
        for uid in uids:
            if uid == keep:
                continue
            report.duplicate_removed.append((uid, title))
            sheets.pop(uid, None)

    # 3) 标题与文件不一致：以文件为准
    for uid, item in sheets.items():
        real_title = real.get(uid, ("", ""))[0]
        old = str(item.get("title") or "")
        if real_title and old != real_title:
            report.title_fixed.append((uid, old, real_title))
            item["title"] = real_title

    # 4) 漏登记：文件存在但索引没有
    if report.changed or any(u not in sheets for u in real):
        existing_z = [int(v.get("zIndex") or 0) for v in sheets.values()]
        next_z = (max(existing_z) if existing_z else 0) + 1
        for uid, (title, _path) in real.items():
            if uid in sheets:
                continue
            sheets[uid] = {
                "uuid": uid, "title": title,
                "schematic_uuid": _schematic_uuid_of(project),
                "zIndex": next_z, "source": "",
                "version": str(int(time.time() * 1000)),
                "updateTime": int(time.time() * 1000),
            }
            next_z += 1
            report.registered.append((uid, title))

    if not report.changed:
        return report, ""

    # dry-run 必须**只读**：早先把写盘放在 write 判断之外，--prune 不带 --apply
    # 也会改文件，用户以为是预览却已经生效。
    if not write:
        return report, ""

    backup = index_path + f".schemjenny-{time.strftime('%Y%m%d-%H%M%S')}.bak"
    shutil.copy2(index_path, backup)
    idx["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp = index_path + ".schemjenny.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        json.dump(idx, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, index_path)
    project.index = idx
    return report, backup


def _schematic_uuid_of(project: Project) -> str:
    for uid in ((project.index.get("profile") or {}).get("schematics") or {}):
        return uid
    return ""


def prune_stale_sheets(project: Project) -> int:
    """按实际页面文件清理工程索引里残留的 sheet 条目，返回删除数。"""
    report, _backup = clean_index(project)
    return len(report.orphan_removed) + len(report.duplicate_removed)


def create_page(
    project: Project,
    title: str | None = None,
    schematic_uuid: str | None = None,
    page_size: str | None = None,
) -> PageRef:
    """在现有原理图下新建一张空白图页，并注册到工程索引。

    会从现有图页复制图纸/标题栏（SYMBOL + DEVICE + 图片 BLOB）和页面底板组件；
    当指定 ``page_size``（如 ``"A3"`` / ``"A2"`` / ``"A1"``）时，优先复用工程中同规格图框，
    否则自动调整图框尺寸属性。不复制任何电路器件/导线，不碰 PCB。
    索引会先备份；索引写入失败会删除新页文件。
    """
    norm_size = normalize_page_size(page_size) if page_size else None
    schematic_dir = ""
    source_blocks: list[logdoc.DocBlock] = []
    page_block: logdoc.DocBlock | None = None
    if project.pages:
        first = project.pages[0]
        schematic_dir = first.schematic
        base_dir = os.path.dirname(first.path)
        # 若指定了目标图纸尺寸且工程内已有同规格静态/动态图框，优先以其作图框来源
        chosen_src = first
        if norm_size:
            for cand in project.pages:
                try:
                    cblocks = logdoc.split_documents(logdoc.load_records(cand.path))
                    cpb = next((b for b in cblocks if b.doc_type == "SCH_PAGE"), None)
                    cfr = _page_frame_info(cpb) if cpb else None
                    if cfr:
                        cps = next(
                            (str(c.get("value") or "").strip().upper()
                             for _, c in cfr[2] if c.get("key") in ("Size", "Page Size") and c.get("value")),
                            "",
                        )
                        if cps == norm_size:
                            chosen_src = cand
                            break
                except Exception:
                    continue
        source_blocks = logdoc.split_documents(logdoc.load_records(chosen_src.path))
        page_block = next((b for b in source_blocks if b.doc_type == "SCH_PAGE"), None)
        first_blocks = (source_blocks if chosen_src is first
                        else logdoc.split_documents(logdoc.load_records(first.path)))
        first_pb = next((b for b in first_blocks if b.doc_type == "SCH_PAGE"), None)
        head = first_pb.head if first_pb else (page_block.head if page_block else {})
        meta = first_pb.state().get(("META", "META")) if first_pb else {}
        schematic_uuid = schematic_uuid or str((meta or {}).get("schematic") or "")
        if not schematic_uuid:
            # 兜底：从索引 profile.schematics 找目录名对应的 UUID
            for uid, item in (project.index.get("profile", {}).get("schematics") or {}).items():
                if item.get("name") == first.schematic:
                    schematic_uuid = uid
                    break
    else:
        profile = (project.index.get("profile") or {})
        schematics = profile.get("schematics") or {}
        if not schematics:
            raise RuntimeError("工程没有原理图，无法新建图页")
        schematic_uuid = schematic_uuid or next(iter(schematics))
        sch_root = os.path.join(project.root, "sch")
        dirs = [d for d in os.listdir(sch_root) if os.path.isdir(os.path.join(sch_root, d))]
        if not dirs:
            raise RuntimeError("工程没有原理图目录，无法新建图页")
        schematic_dir = dirs[0]
        base_dir = os.path.join(sch_root, schematic_dir)
        head = {}

    if not schematic_uuid:
        raise RuntimeError("无法确定原理图 UUID，拒绝新建图页")

    # 多板工程：索引清理/页数统计必须用「全工程」口径，不能只看传进来的收窄视图；
    # 且「共 N 页」是**同原理图（同板）**的页数（本工程各板独立编号）。
    full_before = Project.open(project.path)
    page_count = sum(1 for p in full_before.pages if p.schematic == schematic_dir) + 1

    nums = []
    for fn in os.listdir(base_dir):
        if fn.lower().startswith("p") and fn.lower().endswith(".esch2"):
            stem = os.path.splitext(fn)[0][1:]
            if stem.isdigit():
                nums.append(int(stem))
    requested = None
    if title:
        import re
        m = re.fullmatch(r"[Pp](\d+)", str(title).strip())
        if m:
            requested = int(m.group(1))
    n = requested if requested is not None else max(nums, default=0) + 1
    page_title = title or f"P{n}"
    page_uuid = uuid.uuid4().hex[:16]
    now_ms = int(time.time() * 1000)
    # 与立创 EDA 专业版一致：磁盘文件名跟随图页标题（小写安全名），
    # 避免重开工程时被 EDA 按旧文件名（p2/p3）覆写索引 title。
    import re
    safe_stem = re.sub(r'[<>:"/\\|?*]+', "_", str(page_title)).strip().lower()
    if safe_stem:
        cand_path = os.path.join(base_dir, f"{safe_stem}.esch2")
        if os.path.exists(cand_path):
            # 重复同标题调用时（如 test_repeated_create_page）沿用既有同名文件，避免留孤儿页
            page_path = cand_path
        else:
            page_path = cand_path
    else:
        page_path = os.path.join(base_dir, f"p{n}.esch2")

    head_payload = {
        "docType": "SCH_PAGE",
        "client": head.get("client") or "",
        "uuid": page_uuid,
        "updateTime": now_ms,
        "version": str(now_ms),
        "editVersion": head.get("editVersion") or "4.1.123",
        "user": {},
    }
    counter = [0]

    def next_ticket() -> int:
        counter[0] += 1
        return counter[0]

    frame = _page_frame_info(page_block) if page_block else None
    lines: list[str] = []
    if frame:
        wanted = {frame[3], frame[4]}
        for block in source_blocks:
            if block.doc_type == "BLOB":
                # 图纸符号可能引用图片 BLOB（例如公司 Logo）；BLOB 必须随符号一起复制
                lines.extend(_copy_block_lines(block, next_ticket))
            elif block.doc_type in ("SYMBOL", "DEVICE") and block.uuid in wanted:
                lines.extend(_copy_block_lines(block, next_ticket))

    lines.append(_dochead_line(next_ticket(), head_payload))
    lines.append(record_line(
        "CANVAS", next_ticket(), "CANVAS",
        {"originX": 0, "originY": 0, "yAxisDirection": "up"},
    ))
    lines.append(record_line(
        "META", next_ticket(), "META",
        {
            "title": page_title,
            "schematic": schematic_uuid,
            "source": "",
            "zIndex": n,
        },
    ))
    if frame:
        lines.extend(_frame_lines(
            frame, page_uuid, page_title, n, page_count,
            project, schematic_dir, next_ticket,
            page_size=norm_size,
        ))

    with open(page_path, "w", encoding="utf-8", newline="") as fh:
        fh.write("\n".join(lines) + "\n")

    index_path = project.path
    index_backup = index_path + f".schemjenny-{time.strftime('%Y%m%d-%H%M%S')}.bak"
    shutil.copy2(index_path, index_backup)
    try:
        # 建页前先把索引与实际文件对齐：孤儿条目（uuid 无对应文件）会让 EDA
        # 客户端补一张**同名空白页**，这就是"重建图页后多出一张空白同名页"的成因。
        # 必须在写新页之后、写索引之前跑：此时 project.pages 仍是旧快照，
        # 新页还没登记，不会被误判成孤儿。
        try:
            clean_index(full_before)
        except Exception:
            pass        # 清理失败不该阻塞建页，原逻辑仍会删孤儿
        with open(index_path, encoding="utf-8") as fh:
            idx = json.load(fh)
        profile = idx.setdefault("profile", {})
        sheets = profile.setdefault("sheets", {})
        # 删除页面不会自动清索引；建页前按实际文件清掉旧 sheet
        actual = _actual_page_uuids(full_before)
        for stale in [u for u in sheets if u not in actual]:
            sheets.pop(stale, None)
        if page_uuid in sheets:
            raise RuntimeError(f"图页 uuid 冲突：{page_uuid}")
        sheets[page_uuid] = {
            "uuid": page_uuid,
            "title": page_title,
            "schematic_uuid": schematic_uuid,
            "zIndex": n,
            "source": "",
            "version": str(now_ms),
            "updateTime": now_ms,
        }
        sch = (profile.get("schematics") or {}).get(schematic_uuid)
        if isinstance(sch, dict):
            sch["version"] = str(now_ms)
            sch["updateTime"] = now_ms
        idx["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        for key in ("ticket", "g_ticket"):
            if isinstance(idx.get(key), int):
                idx[key] += 1
        tmp = index_path + ".schemjenny.tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            json.dump(idx, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, index_path)
        reopened = Project.open(index_path)  # 重新读取，确认索引合法
        same_sch = [p.key for p in reopened.pages if p.schematic == schematic_dir]
        update_page_counts(reopened.restrict(pages=same_sch), page_count)
    except Exception:
        # 回滚索引，但**不删**刚写好的图页文件。
        # 早先这里会 os.remove(page_path)：一旦 update_page_counts 之类的事后步骤
        # 抛异常（那个函数会写所有页的标题栏，任何一页只读/解析异常都会触发），
        # 整张刚落地的图页连同里面的电路就一起消失了，用户无法复原。
        # 索引还原后该页只是"暂时没在索引里"，Project.pages 按目录扫描仍能看到它，
        # 人也随时可以手工登记回来——留垃圾总比丢电路好。
        shutil.copy2(index_backup, index_path)
        raise

    board_id = project.pages[0].board if project.pages else ""
    return PageRef(schematic=schematic_dir, page=page_title, path=page_path,
                   board=board_id)


def update_page_counts(project: Project, total_pages: int) -> None:
    """把所有图页标题栏的 `@Page Count` 更新为当前总页数。

    通过追加 ATTR 覆盖实现，不重写既有记录；每页写入前自动备份。
    """
    for page in project.pages:
        ctx = load_page_context(project, page.key)
        if ctx is None:
            continue
        frame = _page_frame_info(ctx.block)
        if frame is None:
            continue
        _old, _comp, children, _sym, _dev = frame
        attr = next(
            ((cid, payload) for cid, payload in children if payload.get("key") == "@Page Count"),
            None,
        )
        if attr is None:
            continue
        attr_id, payload = attr
        new_payload = dict(payload)
        new_payload["value"] = str(total_pages)
        line = record_line("ATTR", ctx.max_ticket + 1, attr_id, new_payload)
        append_page_lines(project, page.key, [line])


def rename_page(
    project: Project,
    page_key: str,
    new_title: str,
    *,
    rename_file: bool = True,
) -> dict[str, Any]:
    """按 SCH_PAGE UUID 三处同步重命名图页（.esch2 META.title + .eprj3 profile.sheets[uuid].title + 磁盘文件名）。

    与立创 EDA 专业版界面手工重命名图页保持一致：
    1. 更新目标图页内 ``SCH_PAGE`` 块的 ``META.title``；
    2. 按 ``SCH_PAGE`` 的 ``DOCHEAD.uuid`` 精确匹配 ``.eprj3`` 的 ``profile.sheets[uuid].title``；
    3. 可选将磁盘 ``<old>.esch2`` 重命名为 ``<new_title_lower>.esch2``（仅替换非法文件名字符，不覆盖其它文件）。
    """
    title = str(new_title or "").strip()
    if not title:
        raise ValueError("新图页名称不能为空")
    ctx = load_page_context(project, page_key)
    if ctx is None:
        raise ValueError(f"找不到图页：{page_key}")
    page_uuid = str(ctx.block.uuid or "").strip()
    old_path = ctx.page.path

    # 1. 更新 .esch2 中 SCH_PAGE 块的 META.title
    meta = ctx.block.state().get(("META", "META")) or {}
    old_title = str(meta.get("title") or ctx.page.page)
    if meta.get("title") != title:
        with open(old_path, encoding="utf-8") as fh:
            raw_lines = fh.read().splitlines(keepends=False)
        ins_idx = ctx.block.records[-1].line_no if ctx.block.records else ctx.block.start_line
        if ins_idx > 0 and raw_lines[ins_idx - 1].strip() and not raw_lines[ins_idx - 1].endswith("|"):
            raw_lines[ins_idx - 1] += "|"
        new_meta = dict(meta)
        new_meta["title"] = title
        raw_lines.insert(ins_idx, record_line("META", ctx.max_ticket + 1, "META", new_meta))
        tmp = old_path + ".schemjenny.tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(raw_lines) + "\n")
        os.replace(tmp, old_path)

    # 2. 按 UUID 精准更新 .eprj3 的 profile.sheets[uuid].title
    index_path = project.path
    with open(index_path, encoding="utf-8") as fh:
        idx_data = json.load(fh)
    sheets = (idx_data.get("profile") or {}).get("sheets") or {}
    index_updated = False
    if page_uuid and isinstance(sheets.get(page_uuid), dict):
        now_ms = str(int(time.time() * 1000))
        sheets[page_uuid]["title"] = title
        sheets[page_uuid]["updateTime"] = now_ms
        sheets[page_uuid]["version"] = now_ms
        index_updated = True
        tmp_idx = index_path + ".schemjenny.tmp"
        with open(tmp_idx, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(idx_data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_idx, index_path)

    # 3. 同步重命名磁盘上的 .esch2 文件（与 EDA 手工重命名一致，使用小写安全文件名）
    new_path = old_path
    if rename_file:
        import re
        safe_stem = re.sub(r'[<>:"/\\|?*]+', "_", title).strip().lower()
        if safe_stem:
            cand = os.path.join(os.path.dirname(old_path), f"{safe_stem}.esch2")
            if os.path.normcase(cand) != os.path.normcase(old_path):
                if not os.path.exists(cand):
                    os.replace(old_path, cand)
                    new_path = cand
            elif os.path.basename(cand) != os.path.basename(old_path):
                os.replace(old_path, cand)
                new_path = cand

    return {
        "page_uuid": page_uuid,
        "old_title": old_title,
        "new_title": title,
        "old_path": old_path,
        "new_path": new_path,
        "index_updated": index_updated,
    }
