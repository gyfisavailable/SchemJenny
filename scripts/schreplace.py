"""通用模块替换（默认 dry-run）：接口契约预检 + 分区内用 design 工作流重建。

    python scripts/schreplace.py "<工程.eprj3>" --spec replace.json
    python scripts/schreplace.py "<工程.eprj3>" --spec replace.json --apply --yes
    python scripts/schreplace.py "<工程.eprj3>" --spec replace.json --json result.json

spec 示例::

    {
      "page": "Schematic1/P1",
      "module": "REGULATOR",                       // 模块 kind 或中文名
      "components": [                              // design.json 同款
        {"ref": "U2", "template": "U2"},
        {"ref": "C38", "template": "C37", "value": "1uF"}
      ],
      "nets": {
        "+5V": ["U2.1", "U2.3", "C38.2"],
        "GND": ["U2.2", "C38.1"],
        "VDD_LDO": ["U2.5"]
      },
      "layout_groups": [ {"label": "LDO", "members": ["U2", "C38"]} ],
      "area": [520, 540, 780, 700]                 // 可选：重建落点
    }

流程：旧模块契约 → 预检端口 → 删旧件/清旗标 → design 布局布线 → 单脚端口补
stub/旗标 → 写入 → 重新算契约 diff_ports 必须为空，否则恢复页面文件。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

from schir import Project                         # noqa: E402
from schir.modreplace import replace_module      # noqa: E402


def _print_mod(mod) -> None:
    print(f"  [{mod.label}] ({mod.kind}) refs: {' '.join(mod.refs)}")
    for p in mod.ports:
        to = "/".join(p.external_modules) or "页外"
        kind = "电源" if p.power else "信号"
        print(f"    {kind} {p.net}: 内 {len(p.internal_pins)} 脚 · 外 "
              f"{len(p.external_pins)} 脚 → {to}")


def main() -> int:
    ap = argparse.ArgumentParser(description="模块替换（默认 dry-run）")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--spec", required=True, help="替换 spec JSON（design.json 同款 + module）")
    ap.add_argument("--cards", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "scripts", "schir", "cards"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--json", help="把结果写为 JSON")
    args = ap.parse_args()

    with open(args.spec, encoding="utf-8") as fh:
        spec = json.load(fh)
    if args.apply and not args.yes:
        print("需要 --apply --yes 才会写入")
        return 2

    res = replace_module(Project.open(args.project), spec, args.cards,
                         apply=bool(args.apply and args.yes))
    if res.before:
        print("旧模块契约：")
        _print_mod(res.before)
    print(f"重建区域 area={res.area}  region={res.region or '-'}")
    print(f"旧成员: {' '.join(res.old_refs)}  →  新成员: {' '.join(res.new_refs)}")
    for w in res.warnings[:20]:
        print(f"  ~ {w}")
    if res.problems:
        print("问题：")
        for p in res.problems:
            print(f"  ✗ {p}")
    if res.after:
        print("替换后契约：")
        _print_mod(res.after)
    if res.ok:
        print("✓ 模块替换完成，接口契约一致" if res.applied else
              "✓ 预检通过（dry-run，未写入）")
    elif res.rolled_back:
        print("已回滚（页面文件已恢复）")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(res.to_dict(), fh, ensure_ascii=False, indent=2)
        print(f"已写 {args.json}")
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
