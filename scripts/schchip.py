"""多单元大器件的「同一颗芯片」校验（默认只看多单元组）。

    python scripts/schchip.py "<工程.eprj3>"
    python scripts/schchip.py "<工程.eprj3>" --board ZYNQ7020_V1
    python scripts/schchip.py "<工程.eprj3>" --board ZYNQ7020_V1 --ref U7 --json chip.json

同一位号在一块板里被拆成多个符号单元（如 ZYNQ 的 U7：BANK34/35、DDR3、POWER…）
时，检查它们是否还属于同一颗芯片：Device / Manufacturer Part 一致、引脚号不重叠、
同引脚号名字不冲突。改完某个 bank 电路后跑一遍。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

from schir import Project                                   # noqa: E402
from schir.chipcheck import chip_groups, group_problems     # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="多单元大器件的同一颗芯片校验")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--board", help="只看某块板（标题或 uuid）")
    ap.add_argument("--ref", help="只看某个位号（如 U7）")
    ap.add_argument("--json", help="把结果写为 JSON")
    ap.add_argument("--all", action="store_true", help="连单单元器件也列出")
    args = ap.parse_args()

    project = Project.open(args.project)
    if args.board:
        try:
            project = project.restrict(board=args.board)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    groups = chip_groups(project)
    if args.ref:
        groups = [g for g in groups if g.ref == args.ref]
    shown = [g for g in groups if g.multi or args.all]
    if not shown:
        print("没有多单元器件组（同板同 ref 出现多次才算）")
        return 0

    bad = 0
    for g in shown:
        probs = group_problems(g) if g.multi else []
        if probs:
            bad += 1
        head = f"[{g.title}] {g.ref}"
        if g.multi:
            ids = " / ".join(dict.fromkeys(
                u.manufacturer_part or u.device for u in g.units))
            head += f"  {len(g.units)} 个单元  {ids}"
        print(head)
        for u in g.units:
            print(f"    {u.page:28s} {u.part_id:32s} {len(u.pins):3d} 脚")
        if g.multi:
            print("    ✓ 同一颗芯片" if not probs else "    ✗ " + "；".join(probs))
    print(f"\n共 {len(shown)} 组，{bad} 组有问题。")

    if args.json:
        payload = [g.to_dict() for g in shown]
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        print(f"已写 {args.json}")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
