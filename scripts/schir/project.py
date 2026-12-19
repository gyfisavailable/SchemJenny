"""SchemJenny — .eprj3 文件夹工程访问层

目录结构（W1 实测）：

    MyProject/
    ├── MyProject.eprj3          # 工程索引：普通 JSON（不是日志格式）
    ├── sch/<原理图名>/<图页名>.esch2
    ├── sch/<原理图名>/<原理图名>.ecfg
    ├── pcb/<PCB名>.epcb2
    └── panel/<面板名>.epan2

索引里的 ``config.settings.UNIVERSAL`` 是连通性求解的**第一输入**：
``wireMultipleNet`` / ``netLabelCrossPageConnection`` / ``netFlagCrossLayerConnection``
等开关直接决定网名怎么合并，不能默认。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any

from . import logdoc


@dataclass(slots=True)
class PageRef:
    schematic: str
    page: str
    path: str
    board: str = ""

    @property
    def key(self) -> str:
        return f"{self.schematic}/{self.page}"


@dataclass(slots=True)
class UniversalSettings:
    """工程级连通性开关（来自索引文件 config.settings.UNIVERSAL.data）。"""

    allow_lib_rename: bool = True
    default_net_name: bool = True
    wire_multiple_net: bool = True
    net_flag_cross_layer: bool = True
    net_label_cross_page: bool = True
    bus_generate_net_class: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "UniversalSettings":
        d = data or {}
        return cls(
            allow_lib_rename=bool(d.get("allowLibRename", True)),
            default_net_name=bool(d.get("defaultNetName", True)),
            wire_multiple_net=bool(d.get("wireMultipleNet", True)),
            net_flag_cross_layer=bool(d.get("netFlagCrossLayerConnection", True)),
            net_label_cross_page=bool(d.get("netLabelCrossPageConnection", True)),
            bus_generate_net_class=bool(d.get("busGenerateNetClass", True)),
        )


@dataclass
class Project:
    path: str
    index: dict[str, Any]
    universal: UniversalSettings
    pages: list[PageRef] = field(default_factory=list)

    # ---- 构造 -------------------------------------------------------------

    @classmethod
    def open(cls, eprj3_path: str) -> "Project":
        eprj3_path = os.path.abspath(eprj3_path)
        if not os.path.isfile(eprj3_path):
            raise FileNotFoundError(f"工程索引不存在：{eprj3_path}")
        with open(eprj3_path, encoding="utf-8") as fh:
            index = json.load(fh)
        root = os.path.dirname(eprj3_path)
        # 老格式：config 是 dict（settings.UNIVERSAL.data 里放连通性开关）；
        # 新版 EDA v4 的 folder 工程：config 是一段行日志字符串（BOARD/ CONFIG 文档），
        # 里面没有 UNIVERSAL 设置 → 用默认值。
        cfg = index.get("config")
        if isinstance(cfg, str):
            try:
                cfg = json.loads(cfg)
            except (ValueError, TypeError):
                cfg = None
        universal_data = None
        if isinstance(cfg, dict):
            universal_data = (cfg.get("settings") or {}).get("UNIVERSAL", {}).get("data")
        universal = UniversalSettings.from_dict(universal_data)
        proj = cls(path=eprj3_path, index=index, universal=universal)
        proj.pages = proj._discover_pages(root)
        return proj

    def _discover_pages(self, root: str) -> list[PageRef]:
        """扫描 sch/<原理图>/<图页>.esch2。

        图页名优先取文件内 META.title（与 EDA 内显示一致），否则退回文件名。
        """
        pages: list[PageRef] = []
        sch_root = os.path.join(root, "sch")
        if not os.path.isdir(sch_root):
            return pages
        for schematic in sorted(os.listdir(sch_root)):
            sdir = os.path.join(sch_root, schematic)
            if not os.path.isdir(sdir):
                continue
            board = self._board_of_schematic(sdir)
            for fn in sorted(os.listdir(sdir)):
                if not fn.lower().endswith(".esch2"):
                    continue
                fpath = os.path.join(sdir, fn)
                page_name = self._page_title(fpath) or os.path.splitext(fn)[0]
                pages.append(PageRef(schematic=schematic, page=page_name,
                                     path=fpath, board=board))
        return pages

    @staticmethod
    def _board_of_schematic(sdir: str) -> str:
        """从原理图目录的 ``.ecfg`` 里取 META.board（板 uuid）。

        新版多板工程：``sch/<原理图>/<原理图>.ecfg`` 的 META 带 ``board`` 字段，
        指向索引 ``profile.boards`` 里的一块板。旧工程没有这个字段 → 返回 ""。
        """
        try:
            cfgs = [f for f in os.listdir(sdir) if f.lower().endswith(".ecfg")]
        except OSError:
            return ""
        for fn in sorted(cfgs):
            try:
                text = open(os.path.join(sdir, fn), encoding="utf-8").read()
            except OSError:
                continue
            for line in text.splitlines():
                if "||" not in line:
                    continue
                head, _, payload = line.partition("||")
                try:
                    h = json.loads(head)
                except (ValueError, TypeError):
                    continue
                if not isinstance(h, dict) or h.get("type") != "META":
                    continue
                try:
                    pl = json.loads(payload.rstrip("|"))
                except (ValueError, TypeError):
                    continue
                if isinstance(pl, dict) and pl.get("board"):
                    return str(pl["board"])
        return ""

    # ---- 板级过滤 ---------------------------------------------------------

    def board_titles(self) -> dict[str, str]:
        """board uuid -> 标题（来自 index.profile.boards）。"""
        prof = self.index.get("profile") or {}
        boards = prof.get("boards") if isinstance(prof, dict) else None
        out: dict[str, str] = {}
        if isinstance(boards, dict):
            for uid, b in boards.items():
                if isinstance(b, dict):
                    out[str(uid)] = str(b.get("title") or uid)
        return out

    def boards(self) -> list[dict[str, Any]]:
        """返回 [{uuid, title, pages:[page key...]}]（按页序）。"""
        titles = self.board_titles()
        order: list[str] = []
        pages_of: dict[str, list[str]] = {}
        for pg in self.pages:
            bid = pg.board or ""
            if bid not in pages_of:
                pages_of[bid] = []
                order.append(bid)
            pages_of[bid].append(pg.key)
        out = []
        for bid in order:
            out.append({"uuid": bid,
                        "title": titles.get(bid) or (bid or "（未分板）"),
                        "pages": pages_of[bid]})
        return out

    def board_of_page(self, page_key: str) -> str:
        pg = next((p for p in self.pages if p.key == page_key), None)
        return pg.board if pg is not None else ""

    def restrict(self, board: str | None = None,
                 pages: list[str] | None = None) -> "Project":
        """只保留某块板（uuid 或标题，大小写不敏感）或指定页的 Project 视图。"""
        sel = list(self.pages)
        if board:
            want = board.strip().lower()
            titles = self.board_titles()
            hit_uuid = [p.board for p in sel
                        if p.board and p.board.lower() == want]
            hit_title = [p.board for p in sel
                         if (titles.get(p.board) or "").lower() == want]
            target = (hit_uuid or hit_title or [""])[0]
            if not target:
                known = "、".join(f"{b['title']}({b['uuid']})" for b in self.boards())
                raise ValueError(f"找不到板 {board!r}；现有板：{known}")
            sel = [p for p in sel if p.board == target]
        if pages:
            want_keys = set(pages)
            sel = [p for p in sel if p.key in want_keys]
        return Project(path=self.path, index=self.index,
                       universal=self.universal, pages=sel)

    def for_page(self, page_key: str) -> "Project":
        """按图页所属的板收窄：多板工程里做单页分析时不要跨板合并。"""
        b = self.board_of_page(page_key)
        if not b:
            return self
        return self.restrict(board=b)

    @staticmethod
    def _page_title(path: str) -> str | None:
        """取图页文档（SCH_PAGE）的 META.title。

        注意：文件开头往往是内嵌的符号 / 封装子文档，直接取"第一个 META"
        会拿到符号标题（例如 Drawing-Symbol_A4），必须先按 DOCHEAD 切分。
        """
        blocks = logdoc.split_documents(logdoc.iter_records(path))
        for block in logdoc.page_blocks(blocks):
            meta = block.state().get(("META", "META"))
            if isinstance(meta, dict):
                title = meta.get("title")
                if isinstance(title, str) and title:
                    return title
        return None

    # ---- 便捷属性 ---------------------------------------------------------

    @property
    def root(self) -> str:
        return os.path.dirname(self.path)

    @property
    def name(self) -> str:
        return self.index.get("name") or os.path.splitext(os.path.basename(self.path))[0]

    @property
    def project_uuid(self) -> str | None:
        """源数据接口需要的 projectId（注意：不是索引里的任何字段，需由 EDA 提供）。"""
        return self.index.get("uuid") or self.index.get("project_uuid")

    def duplicate_sheets(self) -> dict[str, list[str]]:
        """索引里**同一标题**对应多个 uuid：title -> [uuid...]。

        这种状态会让 EDA 客户端为"有名字但文件不存在"的条目补一张**同名空白页**，
        表现为"重建图页后多出一张空白的同名页"。工具链不该把这种索引交出去，
        写索引前应先用 ``writer.clean_index`` 对齐。
        """
        sheets = (self.index.get("profile") or {}).get("sheets") or {}
        by_title: dict[str, list[str]] = {}
        for uid, item in sheets.items():
            title = str((item or {}).get("title") or "")
            if title:
                by_title.setdefault(title, []).append(uid)
        return {t: uids for t, uids in by_title.items() if len(uids) > 1}
