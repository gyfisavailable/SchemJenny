"""SchemJenny — 生成 MCU 分区的 Semantic IR 与 Layout Intent（只读，不写 EDA）。

用法：
  python scripts/schsemantic.py <工程.eprj3> --page Schematic1/P5 --partition "MCU Test"
  python scripts/schsemantic.py ... --outdir probe/semantic

输出：
  semantic.json      电路语义中间表示
  layout_intent.json 相对布局意图
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.schir import Project
from scripts.schir.semantic import build_semantic


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 Semantic IR + Layout Intent（只读）")
    ap.add_argument("project", help="工程 .eprj3 路径")
    ap.add_argument("--page", required=True, help="图页，例如 Schematic1/P5")
    ap.add_argument("--partition", default="", help="分区标签，例如 MCU Test")
    ap.add_argument("--outdir", default="probe/semantic", help="输出目录")
    args = ap.parse_args()

    project = Project.open(args.project)
    result = build_semantic(project, args.page, args.partition)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    sem_path = outdir / "semantic.json"
    intent_path = outdir / "layout_intent.json"
    sem_path.write_text(json.dumps(result.semantic, ensure_ascii=False, indent=2), encoding="utf-8")
    intent_path.write_text(json.dumps(result.intent, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"工程：{project.name}")
    print(f"图页：{args.page}")
    print(f"分区：{args.partition or '(整页)'}")
    print(f"器件：{len(result.semantic['components'])}")
    print("模块：")
    for mod in result.semantic["modules"]:
        print(f"  {mod['id']:18s} {mod['name']:8s} {', '.join(mod['components'])}")
    print("布局意图：")
    for item in result.intent["module_layout"]:
        rel = item.get("relative_to") or "-"
        print(f"  {item['module']:18s} {item['position']:6s} {rel:10s} {item['distance']}")
    print(f"语义输出：{sem_path}")
    print(f"意图输出：{intent_path}")
    if result.issues:
        print("\n审核问题：")
        for issue in result.issues:
            print(f"  · {issue}")
        return 1
    print("\n审核：通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
