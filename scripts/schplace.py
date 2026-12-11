"""SchemJenny — 从嘉立创 EDA 综合库搜索并放置器件。

解决“design.json 必须先有模板位号”的限制：直接按关键字/LCSC 编号
搜索器件库，再通过 SCH_SourcePrimitiveComponent.add 放置。

默认只搜索、不放置；--apply --yes 才写入。
要求工程已经在嘉立创 EDA 中打开（或用 lceda-pro open 打开）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def _cli() -> str:
    env = os.environ.get("LCEDA_CLI")
    if env:
        return env
    for candidate in (
        r"D:\嘉立创EDA\lceda-pro\lceda-pro.exe",
        r"C:\Program Files\LCEDA\lceda-pro\lceda-pro.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    found = shutil.which("lceda-pro")
    if found:
        return found
    raise FileNotFoundError("找不到 lceda-pro，请设置环境变量 LCEDA_CLI")


def _sessions() -> list[dict]:
    out = subprocess.run(
        [_cli(), "session", "list"], capture_output=True, text=True, encoding="utf-8"
    )
    raw = out.stdout.strip()
    start = raw.find("{")
    if start < 0:
        raise RuntimeError(f"无法读取 EDA 会话：{out.stderr or raw[:200]}")
    data = json.loads(raw[start:])
    return data.get("value", [])


def _pick_session(project: str, session: str) -> str:
    if session:
        return session
    sessions = [s for s in _sessions() if s.get("status") == "alive"]
    if not sessions:
        raise RuntimeError("没有打开的 EDA 会话；请先在嘉立创 EDA 打开工程")
    target = Path(project).resolve()
    for s in sessions:
        path = s.get("path")
        if path:
            try:
                if Path(path).resolve() == target:
                    return s["sessionId"]
            except OSError:
                pass
    stem = Path(project).stem.lower()
    matches = [s for s in sessions if stem in (s.get("title") or "").lower()]
    if len(matches) == 1:
        return matches[0]["sessionId"]
    if not matches and len(sessions) == 1:
        return sessions[0]["sessionId"]
    listing = "\n".join(f"  {s['sessionId']}  {s.get('title')}" for s in sessions)
    raise RuntimeError(f"无法唯一定位工程 {stem}，请用 --session 指定：\n{listing}")


JS = r"""
const args = __CLI__.args;
const project = await eda.dmt_Project.getCurrentProjectInfo();
if (!project) throw new Error('没有当前工程');
const sch = (project.data || [])
  .map(b => b.schematic)
  .find(s => s && s.name === args.schematic);
if (!sch) throw new Error('找不到原理图 ' + args.schematic);
const page = (sch.page || []).find(p => p.name === args.page)
  || (sch.page || []).find(p => String(p.name || '').toLowerCase() === String(args.page || '').toLowerCase());
if (!page) throw new Error('找不到图页 ' + args.page);

let items = [];
if (args.resolvedItem) {
  items = [{ name: args.resolvedItem.name, libraryUuid: args.resolvedItem.libraryUuid }];
} else if (args.lcsc) {
  items = await eda.lib_Device.getByLcscIds([args.lcsc]);
} else {
  items = await eda.lib_Device.search(args.query, undefined, undefined, undefined, args.limit || 10, 1);
}
items = (items || []).map(x => ({
  name: x.name,
  supplierId: x.supplierId,
  uuid: x.uuid,
  libraryUuid: x.libraryUuid,
  symbol: x.symbol,
  footprint: x.footprint,
}));
if (!args.apply) {
  let geometry = null;
  if (args.geometry && items.length) {
    try {
      geometry = await eda.lib_Symbol.getGeometry(items[0].symbol.uuid, items[0].symbol.libraryUuid);
    } catch (e) {}
  }
  return { mode: 'search', projectId: project.uuid, page: args.page, candidates: items, geometry };
}

let item = args.resolvedItem ? items[0] : null;
if (!item && args.name) item = items.find(x => x.name === args.name);
if (!item && args.lcsc) item = items.find(x => String(x.supplierId || '').toUpperCase() === String(args.lcsc).toUpperCase());
if (!item && items.length === 1) item = items[0];
if (!item) throw new Error('候选不唯一，请用 --name 或 --lcsc 指定：' + JSON.stringify(items.map(x => x.name)));
let geometry = null;
if (item.symbol && item.symbol.uuid) {
  try {
    geometry = await eda.lib_Symbol.getGeometry(item.symbol.uuid, item.symbol.libraryUuid);
  } catch (e) {}
}
const res = await eda.sch_SourcePrimitiveComponent.add({
  projectId: project.uuid,
  schematicName: sch.name,
  pageName: page.name,
  libraryUuid: item.libraryUuid,
  name: item.name,
  x: args.x,
  y: args.y,
  designator: args.designator || undefined,
  rotation: args.rotation || 0,
  mirror: !!args.mirror,
});
if (!res || res.ok !== true) throw new Error('放置失败：' + JSON.stringify(res));
try {
  await eda.sch_SourceDocument.waitForPersistReady({ projectId: project.uuid });
} catch (e) {
  // 落盘等待失败不否定已经写入，交给调用方复核
}
return { mode: 'place', item, geometry, result: res };
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="从嘉立创 EDA 综合库搜索/放置器件")
    ap.add_argument("--project", required=True, help="工程 .eprj3 路径（用于匹配已打开会话）")
    ap.add_argument("--page", required=True, help="图页名，例如 P5")
    ap.add_argument("--schematic", default="Schematic1", help="原理图名，默认 Schematic1")
    ap.add_argument("--query", default="", help="器件搜索关键字（临时搜索；设计阶段请用 schlib）")
    ap.add_argument("--lcsc", default="", help="立创 C 编号，如 C8734（临时搜索）")
    ap.add_argument("--resolved", default="", help="design.resolved.json；从设计阶段解析结果放置")
    ap.add_argument("--ref", default="", help="--resolved 时指定要放置的位号")
    ap.add_argument("--name", default="", help="候选不唯一时指定器件名")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--x", type=float, default=None, help="器件锚点 X（--apply 必填）")
    ap.add_argument("--y", type=float, default=None, help="器件锚点 Y（--apply 必填）")
    ap.add_argument("--geometry", action="store_true", help="dry-run 时输出首个候选的符号几何")
    ap.add_argument("--designator", default="", help="指定位号；省略由 EDA 分配")
    ap.add_argument("--rotation", type=float, default=0.0)
    ap.add_argument("--mirror", action="store_true")
    ap.add_argument("--session", default="", help="EDA session id")
    ap.add_argument("--apply", action="store_true", help="真正放置")
    ap.add_argument("--yes", action="store_true", help="确认写入")
    args = ap.parse_args()

    if not args.resolved and not args.query and not args.lcsc:
        ap.error("必须给 --resolved，或 --query/--lcsc")
    if args.resolved and not args.ref:
        ap.error("--resolved 必须同时给 --ref")
    if args.apply and not args.yes:
        ap.error("--apply 必须同时给 --yes")
    if args.apply and (args.x is None or args.y is None):
        ap.error("--apply 必须给 --x/--y（器件锚点，不是外形中心）")

    resolved_item = None
    if args.resolved:
        resolved = json.loads(Path(args.resolved).read_text(encoding="utf-8"))
        comp = next((c for c in resolved.get("components", []) if c.get("ref") == args.ref), None)
        if comp is None:
            ap.error(f"--resolved 中找不到位号 {args.ref}")
        lib = comp.get("library") or {}
        item = lib.get("item") or {}
        if lib.get("source") != "library" or not item.get("libraryUuid") or not item.get("name"):
            ap.error(f"{args.ref} 未解析成库器件；请先运行 schlib.py")
        resolved_item = {"libraryUuid": item["libraryUuid"], "name": item["name"]}
        if not args.designator:
            args.designator = args.ref

    session = _pick_session(args.project, args.session)
    payload = {
        "schematic": args.schematic,
        "page": args.page,
        "query": args.query,
        "lcsc": args.lcsc,
        "name": args.name,
        "limit": args.limit,
        "x": args.x,
        "y": args.y,
        "designator": args.designator,
        "rotation": args.rotation,
        "mirror": args.mirror,
        "apply": args.apply,
        "geometry": args.geometry,
        "resolvedItem": resolved_item,
    }
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
        fh.write(JS)
        code_path = fh.name
    try:
        out = subprocess.run(
            [_cli(), "invoke", "--session", session,
             "--code-file", code_path, "--args", json.dumps(payload, ensure_ascii=False)],
            capture_output=True, text=True, encoding="utf-8",
        )
    finally:
        Path(code_path).unlink(missing_ok=True)

    raw = out.stdout.strip()
    start = raw.find("{")
    if start < 0:
        print(out.stderr or raw, file=sys.stderr)
        return 1
    data = json.loads(raw[start:])
    if not data.get("ok"):
        print(json.dumps(data, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    value = data.get("value") or {}
    if not args.apply:
        print(f"工程：{value.get('projectId')}  图页：{value.get('page')}")
        print(f"候选 {len(value.get('candidates', []))} 个：")
        for i, item in enumerate(value.get("candidates", []), 1):
            print(f"  [{i}] {item.get('name')}  {item.get('supplierId')}  lib={item.get('libraryUuid')}")
        if value.get("geometry"):
            print("\n首个候选符号几何：")
            print(json.dumps(value["geometry"], ensure_ascii=False, indent=2)[:4000])
        print("\n这是搜索 dry-run；确认后加 --apply --yes 放置。")
        return 0
    print("已放置：")
    print(json.dumps(value, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
