"""L0 规则验收：真板零误报 + 注入缺陷全检出

两部分：
  1. 基线：在能正常工作的真板上，**error 与 warning 都必须为 0**
  2. 注入：逐类人为制造缺陷，要求被对应规则检出，且定位准确

注入做法：复制工程 -> 改一个图页文件 -> 重新体检。改动只发生在临时副本上。

用法：
    python tests/test_l0.py <工程.eprj3>
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from schir import Project, build_ir, solve
from schir.checks import run_l0, summarize

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}  {detail}")
        FAILED.append(name)


# ---------------------------------------------------------------------------
# 图页文档读写（保留原始行，只改被注入的那几行）
# ---------------------------------------------------------------------------

class PageDoc:
    """一个图页文件。

    ⚠️ 文件里除主图页外还有内嵌的符号 / 封装子文档（也含 LINE / ATTR），
    注入必须**只作用在 SCH_PAGE 文档块内**，否则改的是符号图形而不是电路。
    """

    def __init__(self, path: str):
        self.path = path
        with open(path, "rb") as fh:
            text = fh.read().decode("utf-8", errors="replace")
        self.lines: list[str] = text.split("\n")
        self.start, self.end = self._page_block_range()

    def _page_block_range(self) -> tuple[int, int]:
        heads: list[tuple[int, dict]] = []
        for idx, line in enumerate(self.lines):
            parsed = self._parse(line.rstrip("\r")) if line.strip() else None
            if not parsed:
                continue
            shell, payload = parsed
            if shell.get("type") != "DOCHEAD" or not payload:
                continue
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                continue
            heads.append((idx, data if isinstance(data, dict) else {}))
        for n, (idx, data) in enumerate(heads):
            if data.get("docType") == "SCH_PAGE":
                end = heads[n + 1][0] if n + 1 < len(heads) else len(self.lines)
                return idx, end
        return 0, len(self.lines)

    def _parse(self, line: str):
        pos = line.find("||")
        if pos < 0:
            return None
        try:
            shell = json.loads(line[:pos])
        except json.JSONDecodeError:
            return None
        payload = line[pos + 2:]
        if payload.endswith("|"):
            payload = payload[:-1]
        return shell, payload

    def records(self, typ: str, key: str | None = None):
        """产出 (行号, shell, payload dict)，**仅限主图页块内**。"""
        for idx in range(self.start, self.end):
            line = self.lines[idx]
            parsed = self._parse(line.rstrip("\r")) if line.strip() else None
            if not parsed:
                continue
            shell, payload = parsed
            if shell.get("type") != typ or not payload:
                continue
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            if key is not None and data.get("key") != key:
                continue
            yield idx, shell, data

    def replace_payload(self, idx: int, data: dict) -> None:
        parsed = self._parse(self.lines[idx].rstrip("\r"))
        if not parsed:
            return
        shell, _ = parsed
        self.lines[idx] = (
            json.dumps(shell, ensure_ascii=False, separators=(",", ":"))
            + "||"
            + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            + "|"
        )

    def drop(self, idx: int) -> None:
        self.lines[idx] = ""

    def append(self, typ: str, ident: str, ticket: int, data: dict) -> None:
        shell = {"type": typ, "ticket": ticket, "id": ident}
        self.lines.append(
            json.dumps(shell, ensure_ascii=False, separators=(",", ":"))
            + "||"
            + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            + "|"
        )

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(self.lines))


def build_variant(src_eprj3: str, tmp_root: str, tag: str, mutate, page_hint: str | None = None) -> str:
    """复制工程，对一个图页施加 mutate(doc, ctx)，返回新工程索引路径。

    图页选择：优先选**带网名最多的页**（否则网名类注入无从下手）；
    其次选最大的页。
    """
    proj = Project.open(src_eprj3)
    name = f"{proj.name}_{tag}"
    dst = os.path.join(tmp_root, name)
    shutil.copytree(proj.root, dst)
    new_index = os.path.join(dst, os.path.basename(proj.path))
    renamed_index = os.path.join(dst, f"{name}.eprj3")
    os.rename(new_index, renamed_index)
    with open(renamed_index, encoding="utf-8") as fh:
        index = json.load(fh)
    index["name"] = name
    with open(renamed_index, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(index, fh, ensure_ascii=False, indent=2)

    variant = Project.open(renamed_index)
    # 选页：网名多者优先
    def named_count(p):
        return sum(1 for _, _, d in PageDoc(p.path).records("ATTR", "NET") if d.get("value"))

    if page_hint:
        page = next((p for p in variant.pages if p.key == page_hint), None) or max(
            variant.pages, key=lambda p: (named_count(p), os.path.getsize(p.path))
        )
    else:
        page = max(variant.pages, key=lambda p: (named_count(p), os.path.getsize(p.path)))

    ir = build_ir(variant)
    from collections import Counter
    seg_touch: Counter = Counter()
    net_wire_count: Counter = Counter()
    for w in ir.wires:
        if w.page != page.key:
            continue
        if w.net:
            net_wire_count[w.net] += 1
        for a, b in w.segments:
            seg_touch[a] += 1
            seg_touch[b] += 1
    pin_points = {
        (p.x, p.y)
        for part in ir.parts
        if part.page == page.key
        for p in part.pins
    }
    ctx = {
        "page": page.key,
        "single_seg_pins": {pt for pt in pin_points if seg_touch.get(pt, 0) == 1},
        "multi_wire_nets": [n for n, c in net_wire_count.items() if c >= 2],
        "wire_nets": sorted({w.net for w in ir.wires if w.page == page.key and w.net}),
        "net_points": {
            name: [pt for w in ir.wires if w.page == page.key and w.net == name for pt in w.vertices]
            for name in {w.net for w in ir.wires if w.page == page.key and w.net}
        },
        "nc_points": [
            (p.x, p.y)
            for part in ir.parts
            if part.page == page.key
            for p in part.pins
            if p.is_nc_name
        ],
        "two_pin_parts": [
            (part.primitive_id, [(p.x, p.y) for p in part.pins])
            for part in ir.parts
            if part.page == page.key and part.is_real and len(part.pins) == 2
        ],
        "flag_points": {
            name: [(p.x, p.y) for p in ir.parts if p.page == page.key and p.is_flag and p.value == name]
            for name in {p.value for p in ir.parts if p.page == page.key and p.is_flag and p.value}
        },
        "pin_points": {
            (p.x, p.y)
            for part in ir.parts
            if part.page == page.key
            for p in part.pins
        },
        "named_nets": sorted(
            {w.net for w in ir.wires if w.page == page.key and w.net}
            | {p.value for p in ir.parts if p.page == page.key and p.is_flag and p.value}
        ),
        "flag_nets": sorted(
            {p.value for p in ir.parts if p.page == page.key and p.is_flag and p.value}
        ),
    }
    doc = PageDoc(page.path)
    mutate(doc, ctx)
    doc.save(page.path)
    return renamed_index


def run_check(eprj3: str):
    proj = Project.open(eprj3)
    ir = build_ir(proj)
    nl = solve(ir)
    return run_l0(ir, nl), ir, nl


# ---------------------------------------------------------------------------
# 基线
# ---------------------------------------------------------------------------

def test_baseline(eprj3: str) -> None:
    print("基线：真板零误报")
    issues, ir, nl = run_check(eprj3)
    s = summarize(issues)
    print(f"    {ir.stats['parts_real']} 器件 / {len(proj_pages(eprj3))} 页 / "
          f"错误 {s['error']} 警告 {s['warning']} 提示 {s['info']}")
    check("error = 0（G6 ①）", s["error"] == 0,
          f"{[i.rule for i in issues if i.severity == 'error'][:3]}")
    check("warning = 0（正常板子不该有告警）", s["warning"] == 0,
          f"{[i.rule for i in issues if i.severity == 'warning'][:3]}")
    # 定位准确性：所有带 primitiveId 的问题都能在图页里查到该 id
    ids = set()
    for p in proj_pages(eprj3):
        for _, shell, _ in PageDoc(p.path).records("COMPONENT"):
            ids.add(shell.get("id"))
        for _, shell, _ in PageDoc(p.path).records("WIRE"):
            ids.add(shell.get("id"))
    bad = []
    for i in issues:
        pid = i.location.get("primitiveId")
        if not pid:
            continue
        base = pid.split("-")[0]
        if base not in ids:
            bad.append(pid)
    check("问题定位的图元 id 都能在文件中查到", not bad, f"{bad[:3]}")


def proj_pages(eprj3: str):
    return Project.open(eprj3).pages


# ---------------------------------------------------------------------------
# 注入用例
# ---------------------------------------------------------------------------

def _segments(doc: PageDoc):
    """产出 (行号, shell, data, (sx,sy), (ex,ey))。"""
    for idx, shell, data in doc.records("LINE"):
        sx, sy = float(data.get("startX", 0)), float(data.get("startY", 0))
        ex, ey = float(data.get("endX", 0)), float(data.get("endY", 0))
        yield idx, shell, data, (sx, sy), (ex, ey)


def inject_near_miss(doc: PageDoc, ctx) -> str:
    """把"端点正好落在引脚上"的一段线整体垂直平移 1 单位（10 mil），制造假连接。

    必须整段平移：线段只能是水平或垂直，单端偏移会变成斜线，属于非法几何。
    """
    pins = ctx["single_seg_pins"]
    for idx, shell, data, (sx, sy), (ex, ey) in _segments(doc):
        if (sx, sy) in pins and sy == ey:            # 横线，纵移
            data["startY"] = sy + 1
            data["endY"] = ey + 1
            doc.replace_payload(idx, data)
            return f"线段 {shell.get('id')} 纵移 1 单位"
        if (sx, sy) in pins and sx == ex:            # 竖线，横移
            data["startX"] = sx + 1
            data["endX"] = ex + 1
            doc.replace_payload(idx, data)
            return f"线段 {shell.get('id')} 横移 1 单位"
        if (ex, ey) in pins and sy == ey:
            data["startY"] = sy - 1
            data["endY"] = ey - 1
            doc.replace_payload(idx, data)
            return f"线段 {shell.get('id')} 纵移 -1 单位"
        if (ex, ey) in pins and sx == ex:
            data["startX"] = sx - 1
            data["endX"] = ex - 1
            doc.replace_payload(idx, data)
            return f"线段 {shell.get('id')} 横移 -1 单位"
    raise RuntimeError("找不到端点落在引脚上的线段")


def inject_pin_on_segment(doc: PageDoc, ctx) -> str:
    """把一段"止于引脚"的线沿原方向延长 10 单位，使该引脚落在**线段中段**。"""
    pins = ctx["single_seg_pins"]
    for idx, shell, data, (sx, sy), (ex, ey) in _segments(doc):
        if (ex, ey) in pins and sy == ey:
            step = 10 if ex > sx else -10
            data["endX"] = ex + step
            doc.replace_payload(idx, data)
            return f"线段 {shell.get('id')} 终点延长 {step}"
        if (ex, ey) in pins and sx == ex:
            step = 10 if ey > sy else -10
            data["endY"] = ey + step
            doc.replace_payload(idx, data)
            return f"线段 {shell.get('id')} 终点延长 {step}"
    raise RuntimeError("找不到止于引脚的线段")


def inject_dup_designator(doc: PageDoc, ctx) -> str:
    seen = None
    for idx, shell, data in doc.records("ATTR", "Designator"):
        if not data.get("parentId"):
            continue
        if seen is None:
            seen = data.get("value")
            continue
        data["value"] = seen
        doc.replace_payload(idx, data)
        return f"把位号改成重复的 {seen}"
    raise RuntimeError("找不到两个带位号的器件")


def inject_no_designator(doc: PageDoc, ctx) -> str:
    for idx, shell, data in doc.records("ATTR", "Designator"):
        if data.get("parentId"):
            old = data.get("value")
            data["value"] = ""
            doc.replace_payload(idx, data)
            return f"清空位号 {old}"
    raise RuntimeError("找不到位号")


def _rename_flag(doc: PageDoc, src: str, dst: str) -> str:
    """把某个电源旗标的网名改掉——旗标与导线同处一个连通分量，改名即制造多网名。"""
    for idx, shell, data in doc.records("ATTR", "Global Net Name"):
        if data.get("value") == src:
            data["value"] = dst
            doc.replace_payload(idx, data)
            return f"旗标 {src} 改名为 {dst}"
    raise RuntimeError(f"找不到网名为 {src} 的旗标")


def _append_wire(doc: PageDoc, p1, p2, net: str | None = None) -> None:
    """追加一段 L 形导线（两段轴对齐线段），把 p1 与 p2 连起来。"""
    import uuid

    wid = uuid.uuid4().hex[:16]
    doc.append("WIRE", wid, 90000, {"groupId": "", "locked": False, "zIndex": 200})
    mid = (p2[0], p1[1])
    segs = []
    if p1 != mid:
        segs.append((p1, mid))
    if mid != p2:
        segs.append((mid, p2))
    for k, (a, b) in enumerate(segs):
        doc.append(
            "LINE",
            uuid.uuid4().hex[:16],
            90000 + k,
            {
                "lineGroup": wid,
                "startX": a[0], "startY": a[1],
                "endX": b[0], "endY": b[1],
                "strokeColor": None, "strokeStyle": None, "fillColor": None,
                "strokeWidth": None, "fillStyle": None, "yAxisDirection": "up",
            },
        )
    if net:
        doc.append(
            "ATTR",
            uuid.uuid4().hex[:16],
            90000,
            {"parentId": wid, "key": "NET", "value": net, "x": p1[0], "y": p1[1],
             "groupId": "", "locked": False, "zIndex": 201, "yAxisDirection": "up"},
        )


def inject_net_conflict(doc: PageDoc, ctx) -> str:
    """追加一段导线，把两条不同网名的网络连起来 —— 制造网名冲突。"""
    pts = ctx["net_points"]
    names = [n for n in ctx["wire_nets"] if pts.get(n)]
    if len(names) < 2:
        raise RuntimeError(f"可用网名不足：{names}")
    a, b = names[0], names[1]
    _append_wire(doc, pts[a][0], pts[b][0])
    return f"连接 {a} 与 {b}"


def inject_power_short(doc: PageDoc, ctx) -> str:
    """追加一段导线，把地旗标与电源旗标连起来 —— 制造电源地短接。"""
    fp = ctx["flag_points"]
    ground = next((n for n in fp if "GND" in n.upper() and fp[n]), None)
    power = next((n for n in fp if (n.startswith("+") or "VCC" in n.upper()) and fp[n]), None)
    if not ground or not power:
        raise RuntimeError(f"找不到电源/地旗标：{list(fp)}")
    _append_wire(doc, fp[ground][0], fp[power][0])
    return f"连接 {ground} 与 {power}"


def inject_remove_wire(doc: PageDoc, ctx) -> str:
    """删掉一根带网名的导线（含其全部线段），制造悬空引脚。"""
    names = ctx.get("wire_nets") or []
    if not names:
        raise RuntimeError("没有带网名的导线")
    target_name = names[0]
    target = None
    for idx, shell, data in doc.records("ATTR", "NET"):
        if data.get("value") == target_name and data.get("parentId"):
            target = data["parentId"]
            break
    if not target:
        raise RuntimeError("找不到目标导线")

    removed = 0
    for j, line in enumerate(doc.lines):
        parsed = doc._parse(line.rstrip("\r")) if line.strip() else None
        if not parsed:
            continue
        sh, pl = parsed
        if sh.get("type") == "LINE" and pl:
            try:
                d = json.loads(pl)
            except json.JSONDecodeError:
                continue
            if d.get("lineGroup") == target:
                doc.drop(j)
                removed += 1
        elif sh.get("type") == "WIRE" and sh.get("id") == target:
            doc.drop(j)
    return f"删除导线 {target[:8]}（{target_name}，{removed} 段）"


# ---------------------------------------------------------------------------
# 注入驱动
# ---------------------------------------------------------------------------

def inject_nc_connected(doc: PageDoc, ctx) -> str:
    """给一个 NC 引脚接一小段线，制造"NC 脚被连"。"""
    pts = ctx.get("nc_points") or []
    if not pts:
        raise RuntimeError("本页没有 NC 引脚")
    p = pts[0]
    _append_wire(doc, p, (p[0] + 20, p[1]))
    return f"给 NC 引脚 ({p[0]},{p[1]}) 接线"


def inject_dangling_wire(doc: PageDoc, ctx) -> str:
    """追加一根没有网名、两端都不接对象的孤立导线。"""
    pts = ctx.get("pin_points") or set()
    if not pts:
        raise RuntimeError("没有引脚可参照")
    anchor = sorted(pts)[0]
    far = (anchor[0] + 400, anchor[1] + 400)
    _append_wire(doc, far, (far[0] + 30, far[1]))
    return f"在 ({far[0]},{far[1]}) 处追加孤立导线"


def inject_orphan_part(doc: PageDoc, ctx) -> str:
    """删掉某个两脚器件的全部连线，制造孤立器件。"""
    cands = ctx.get("two_pin_parts") or []
    if not cands:
        raise RuntimeError("没有两脚器件")
    part_id, pts = cands[0]
    target_pts = set(pts)
    removed = 0
    for j in range(doc.start, doc.end):
        line = doc.lines[j]
        parsed = doc._parse(line.rstrip("\r")) if line.strip() else None
        if not parsed:
            continue
        sh, pl = parsed
        if sh.get("type") != "LINE" or not pl:
            continue
        try:
            d = json.loads(pl)
        except json.JSONDecodeError:
            continue
        a = (float(d.get("startX", 0)), float(d.get("startY", 0)))
        b = (float(d.get("endX", 0)), float(d.get("endY", 0)))
        if a in target_pts or b in target_pts:
            doc.drop(j)
            removed += 1
    if not removed:
        raise RuntimeError("该器件没有可删的连线")
    return f"删除器件 {part_id[:8]} 的 {removed} 段连线"


INJECTIONS = [
    ("NEAR_MISS", inject_near_miss, "L0.NEAR_MISS"),
    ("PIN_ON_SEGMENT", inject_pin_on_segment, "L0.PIN_ON_SEGMENT"),
    ("DUP_DESIGNATOR", inject_dup_designator, "L0.DUP_DESIGNATOR"),
    ("NO_DESIGNATOR", inject_no_designator, "L0.NO_DESIGNATOR"),
    ("NET_CONFLICT", inject_net_conflict, "L0.NET_CONFLICT"),
    ("POWER_SHORT", inject_power_short, "L0.POWER_SHORT"),
    ("REMOVE_WIRE", inject_remove_wire, "L0.FLOATING_PIN"),
    ("NC_CONNECTED", inject_nc_connected, "L0.NC_CONNECTED"),
    ("DANGLING_WIRE", inject_dangling_wire, "L0.DANGLING_WIRE"),
    ("ORPHAN_PART", inject_orphan_part, "L0.ORPHAN_PART"),
]


def test_injections(eprj3: str, tmp: str) -> None:
    print("注入缺陷：逐类检出")
    for tag, mutator, expect_rule in INJECTIONS:
        hint = None
        if tag == "NC_CONNECTED":
            base_ir = build_ir(Project.open(eprj3))
            hint = next(
                (pt.page for pt in base_ir.parts if any(x.is_nc_name for x in pt.pins)),
                None,
            )
        try:
            variant = build_variant(eprj3, tmp, tag.lower(), mutator, hint)
        except RuntimeError as exc:
            print(f"  [SKIP] {tag}: {exc}")
            continue
        issues, _, _ = run_check(variant)
        rules = {i.rule for i in issues}
        hit = expect_rule in rules
        detail = f"期望 {expect_rule}，实际 {sorted(rules)}"
        check(f"注入 {tag} → 检出 {expect_rule}", hit, detail)


# ---------------------------------------------------------------------------

def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    eprj3 = sys.argv[1]
    test_baseline(eprj3)
    tmp = tempfile.mkdtemp(prefix="schemjenny_l0_")
    try:
        test_injections(eprj3, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILED:
        print(f">>> {len(FAILED)} 项失败：{FAILED}")
        return 1
    print(">>> 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
