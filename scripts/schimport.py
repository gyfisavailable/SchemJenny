"""把外部电路识别结果（schemjenny.circuit/1）导入为本工具的 design spec。

本工具不识别手册/图片里的电路；识别由别的 skill 完成，这里只负责接收：

    python scripts/schimport.py circuit.json --project P.eprj3 \\
        --page Schematic1/P1 --region REG_P1 --out design.json

输出的 design.json 可直接交给 ``schdesign.py --spec`` 走已有的布局/布线管线。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

from schir import Project                          # noqa: E402
from schir.import_circuit import (                 # noqa: E402
    FORMAT,
    load,
    report_lines,
    to_design_spec,
    validate,
)


def main() -> int:
    ap = argparse.ArgumentParser(description="导入外部电路识别结果（schemjenny.circuit/1）")
    ap.add_argument("circuit", help="识别结果 JSON")
    ap.add_argument("--project", help="工程索引 .eprj3（用于解析符号）")
    ap.add_argument("--page", default="", help="目标图页，如 Schematic1/P1")
    ap.add_argument("--region", default="", help="目标分区 label")
    ap.add_argument("--layout-mode", default="template",
                    choices=["template", "script", "existing", "rebuild"])
    ap.add_argument("--out", help="输出 design spec 路径（缺省只打印报告）")
    args = ap.parse_args()

    doc = load(args.circuit)
    if not args.project:
        rep = validate(doc)
        print(f"契约 {FORMAT}")
        for line in report_lines(rep):
            print(line)
        return 0 if rep.ok else 1

    project = Project.open(args.project)
    spec, rep = to_design_spec(doc, project, args.page, args.region, args.layout_mode)

    print(f"契约 {FORMAT}  名称 {doc.get('name')!r}  来源 {doc.get('source')!r}")
    print(f"器件 {len(doc.get('parts') or [])}  网 {len(doc.get('nets') or [])}")
    for line in report_lines(rep):
        print(line)

    if spec and args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(spec, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        print(f"\n已写出 {args.out}")
        print(f"下一步：python scripts/schdesign.py {args.project} --spec {args.out}")
    return 0 if rep.ok and not rep.unresolved else 1


if __name__ == "__main__":
    sys.exit(main())
