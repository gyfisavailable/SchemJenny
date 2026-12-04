"""SchemJenny — .eprj3 行式日志解析与状态还原

格式要点（W1 实测确认）：
  * 每行形如 ``{"type":...,"ticket":...,"id":...}||{载荷}|``
  * 分隔符是 ``||``；**行终止符是 ``|`` + LF**（不是 CRLF）
  * 外壳键序固定 ``type -> ticket -> id``
  * 追加式日志：同 (type, id) 保留 ticket 最大者；载荷为空字符串表示已删除
  * DOCHEAD 没有 id，它是**块级**分界：一个文件里可以有多个内嵌文档
    （器件的符号 / 封装以内联子文档形式与主图页混在同一文件中）
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Iterable, Iterator

SEP = "||"


@dataclass(slots=True)
class Record:
    """一条原始记录（尚未参与状态归并）。"""

    line_no: int
    shell: dict
    payload_raw: str

    @property
    def type(self) -> str | None:
        return self.shell.get("type")

    @property
    def id(self) -> str | None:
        return self.shell.get("id")

    @property
    def ticket(self) -> int:
        tk = self.shell.get("ticket")
        return tk if isinstance(tk, int) else 0

    @property
    def deleted(self) -> bool:
        """载荷为空即视为删除（删除不删行，只把载荷置空）。"""
        return self.payload_raw == ""

    def payload(self) -> Any:
        if self.deleted:
            return None
        try:
            return json.loads(self.payload_raw)
        except json.JSONDecodeError:
            return None


def read_text(path: str) -> str:
    """按原始字节读入并保留换行符，便于做字节级比对。"""
    with open(path, "rb") as fh:
        return fh.read().decode("utf-8", errors="replace")


def iter_records(path: str) -> Iterator[Record]:
    """逐行产出记录。无法解析外壳的行会被跳过（不抛异常）。"""
    text = read_text(path)
    for no, line in enumerate(text.split("\n"), start=1):
        line = line.rstrip("\r")
        if not line.strip():
            continue
        pos = line.find(SEP)
        if pos < 0:
            continue
        try:
            shell = json.loads(line[:pos])
        except json.JSONDecodeError:
            continue
        if not isinstance(shell, dict):
            continue
        # 载荷 = 分隔符之后、去掉行尾那个 `|`
        payload = line[pos + len(SEP):]
        if payload.endswith("|"):
            payload = payload[:-1]
        yield Record(line_no=no, shell=shell, payload_raw=payload)


def load_records(path: str) -> list[Record]:
    return list(iter_records(path))


def reduce_records(records: Iterable[Record]) -> dict[tuple[str | None, str | None], Any]:
    """按最终一致性规则折叠日志。

    同 (type, id) 取 ticket 最大者；ticket 相同则后出现者胜出。
    载荷为空字符串的记录表示删除，不进入结果。
    """
    best: dict[tuple[str | None, str | None], tuple[int, Any]] = {}
    for rec in records:
        key = (rec.type, rec.id)
        prev = best.get(key)
        if prev is None or rec.ticket >= prev[0]:
            best[key] = (rec.ticket, rec.payload())
    return {k: v[1] for k, v in best.items() if v[1] is not None}


@dataclass(slots=True)
class DocBlock:
    """一个内嵌文档块（由 DOCHEAD 划分）。"""

    index: int
    start_line: int
    head: dict
    records: list[Record]

    @property
    def doc_type(self) -> str | None:
        return self.head.get("docType")

    @property
    def uuid(self) -> str | None:
        return self.head.get("uuid")

    def state(self) -> dict[tuple[str | None, str | None], Any]:
        return reduce_records(self.records)


def split_documents(records: Iterable[Record]) -> list[DocBlock]:
    """按 DOCHEAD 切分内嵌文档。

    一个 ``.esch2`` 里可能有几十个 DOCHEAD（器件的符号 / 封装是内联子文档），
    因此**不能**把整文件当成一张扁平图元表处理。
    """
    blocks: list[DocBlock] = []
    current: DocBlock | None = None
    for rec in records:
        if rec.type == "DOCHEAD":
            head = rec.payload() or {}
            current = DocBlock(
                index=len(blocks),
                start_line=rec.line_no,
                head=head,
                records=[],
            )
            blocks.append(current)
            continue
        if current is None:
            continue
        current.records.append(rec)
    return blocks


def page_blocks(blocks: Iterable[DocBlock]) -> list[DocBlock]:
    """筛出原理图图页文档（真正的电路所在）。"""
    return [b for b in blocks if b.doc_type == "SCH_PAGE"]
