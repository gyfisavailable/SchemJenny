"""G1 验收：重算网表 == 官方网表

用法：
    python tests/verify_g1.py <工程.eprj3> <官方网表.net>

官方网表由 EDA 导出（Protel2 格式）：
    eda.sch_Netlist.getNetlist('Protel2')
"""

from __future__ import annotations

import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from schir import Project, build_ir, compare, compare_partitions, solve


def parse_protel2(path: str) -> dict[str, list[str]]:
    """解析 Protel2 网表里的网络段：`(` 网名 引脚... `)`。"""
    text = io.open(path, encoding="utf-8").read().replace("\r", "")
    lines = [ln.strip() for ln in text.split("\n")]
    nets: dict[str, list[str]] = {}
    i = 0
    while i < len(lines):
        if lines[i] == "(":
            j = i + 1
            name: str | None = None
            pins: list[str] = []
            while j < len(lines) and lines[j] != ")":
                token = lines[j]
                if token:
                    if name is None:
                        name = token
                    else:
                        # Protel2 的引脚行形如 "C10-1 <封装>-1 <电气类型>"，只取第一个字段
                        pins.append(token.split()[0])
                j += 1
            if name:
                nets[name] = pins
            i = j
        i += 1
    return nets


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    eprj3, netfile = sys.argv[1], sys.argv[2]

    proj = Project.open(eprj3)
    print(f"工程：{proj.name}   图页：{[p.key for p in proj.pages]}")
    print(f"UNIVERSAL：wireMultipleNet={proj.universal.wire_multiple_net} "
          f"crossPage={proj.universal.net_label_cross_page}")

    ir = build_ir(proj)
    print("IR 统计：", ir.stats)

    netlist = solve(ir)
    official = parse_protel2(netfile)
    total_mine = sum(len(v) for v in netlist.nets.values())
    total_mine += sum(len(v) for v in netlist.unnamed)
    total_mine += sum(len(v) for v in netlist.conflicts.values())
    print(f"求解网络数：{netlist.net_count} 有名 + {len(netlist.unnamed)} 无名   "
          f"官方网络数：{len(official)}")
    print(f"求解引脚数：{total_mine}   官方引脚数：{sum(len(v) for v in official.values())}")
    if netlist.unnamed:
        print(f"无名网络组：{len(netlist.unnamed)}")
    if netlist.conflicts:
        print(f"网名冲突组：{list(netlist.conflicts)[:3]}")
    if netlist.floating:
        nc = set(netlist.floating_nc)
        print(f"悬空引脚：{len(netlist.floating)}（其中 NC 脚 {len(nc)}）")

    # ---- 分区比对（忽略网名，电气语义的正确判据）----
    part = compare_partitions(netlist, official)
    print("\n=== 分区比对（忽略网名）===")
    print(f"连通分量：求解 {part['count_mine']} / 官方 {part['count_official']} / 一致 {part['common']}")
    if part["match"]:
        print(">>> PASS：引脚分组完全一致")
    else:
        print(">>> FAIL")
        for s in part["only_mine"][:3]:
            print("  仅求解有：", s)
        for s in part["only_official"][:3]:
            print("  仅官方有：", s)

    # ---- 网名比对（仅在双方都有网名时有意义）----
    result = compare(netlist, official)
    print("\n=== 网名比对 ===")
    print("引脚分布（求解）:", result["sizes_mine"])
    print("引脚分布（官方）:", result["sizes_official"])
    if result["match"]:
        print(">>> PASS：逐网逐脚完全一致（含网名）")
    else:
        print(">>> 不一致（图页无网名时会必然出现，以分区比对为准）")
        if result["only_mine"]:
            print("  仅求解有：", result["only_mine"][:5])
        if result["only_official"]:
            print("  仅官方有：", result["only_official"][:5])

    return 0 if part["match"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
