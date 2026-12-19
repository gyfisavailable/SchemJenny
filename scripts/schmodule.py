"""模块接口查看 / 导出：一级分区的端口契约。

    python scripts/schmodule.py "<工程.eprj3>" --page Schematic1/P1
    python scripts/schmodule.py "<工程.eprj3>" --page Schematic1/P1 --module 电源转换
    python scripts/schmodule.py "<工程.eprj3>" --page Schematic1/P1 --json modules.json

契约里每个端口记录：网络名、方向、电源/信号、模块内引脚、模块外引脚、
对端模块。模块内部重构只要这份契约不变，外部连接就不受影响。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

from schir import Project                               # noqa: E402
from schir.modinterf import (diff_ports, interfaces_from_contract,  # noqa: E402
                             module_interfaces)


def _fmt_ports(ports, power: bool) -> str:
    xs = [p for p in ports if p.power == power]
    if not xs:
        return "-"
    bits = []
    for p in xs:
        to = "/".join(p.external_modules) or "页外"
        bits.append(f"{p.net}(内{len(p.internal_pins)}脚 → {to})")
    return ", ".join(bits)


def main() -> int:
    ap = argparse.ArgumentParser(description="查看/导出模块接口（一级分区端口契约）")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--page", required=True, help="图页 key，如 Schematic1/P1")
    ap.add_argument("--module", help="只看某个模块（kind 或中文名）")
    ap.add_argument("--json", help="导出契约 JSON 路径")
    ap.add_argument("--check", help="拿之前导出的契约 JSON 校验当前模块接口")
    ap.add_argument("--regions", action="store_true",
                    help="按页上已有 RECT 分区框分模块（默认按功能推断）")
    args = ap.parse_args()

    project = Project.open(args.project)

    if args.check:
        with open(args.check, encoding="utf-8") as fh:
            payload = json.load(fh)
        old = interfaces_from_contract(payload)
        now = {m.kind: m for m in module_interfaces(project, args.page, use_regions=args.regions)}
        bad = 0
        for kind, before in old.items():
            after = now.get(kind)
            if after is None:
                print(f"✗ {before.label or kind}：找不到该模块")
                bad += 1
                continue
            probs = diff_ports(before, after)
            if probs:
                bad += 1
                print(f"✗ {before.label or kind}：")
                for line in probs:
                    print(f"    - {line}")
            else:
                print(f"✓ {before.label or kind}：接口一致")
        return 0 if bad == 0 else 1

    mods = module_interfaces(project, args.page, use_regions=args.regions)
    if args.module:
        mods = [m for m in mods if m.kind == args.module or m.label == args.module]
        if not mods:
            print(f"找不到模块 {args.module!r}")
            return 1

    print(f"页 {args.page}：{len(mods)} 个模块")
    for m in mods:
        print(f"\n[{m.label}]  ({m.kind})  成员 {len(m.refs)}: {' '.join(m.refs)}")
        print(f"  信号端口: {_fmt_ports(m.ports, False)}")
        print(f"  电源端口: {_fmt_ports(m.ports, True)}")

    if args.json:
        payload = {"page": args.page,
                   "modules": [m.to_dict() for m in mods]}
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        print(f"\n已写 {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
