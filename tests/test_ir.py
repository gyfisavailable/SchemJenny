"""SchemJenny 自测：格式解析 / IR 构建 / 连接性求解

不依赖 pytest，直接运行：

    python tests/test_ir.py [工程.eprj3] [官方网表.net]

未提供参数时读取环境变量 SCHEMJENNY_PROJECT / SCHEMJENNY_NETLIST；
两者都缺失时只跑与具体工程无关的单元测试。
"""

from __future__ import annotations

import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from schir import Project, build_ir, compare, solve
from schir.ir import transform_point
from schir import logdoc

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}  {detail}")
        FAILED.append(name)


# ---------------------------------------------------------------------------
# 1. 几何变换（与 EDA API 实测值对齐）
# ---------------------------------------------------------------------------

def test_transform() -> None:
    print("几何变换")
    # C10：元件 (585,290) rot=270，相对引脚 (-15,0) -> 绝对 (585,305)
    check("C10 引脚 1", transform_point(-15, 0, 585, 290, 270, False) == (585, 305))
    # 相对引脚 (15,0) -> 绝对 (585,275)
    check("C10 引脚 2", transform_point(15, 0, 585, 290, 270, False) == (585, 275))
    # 未旋转时纯平移
    check("零旋转", transform_point(10, 20, 100, 200, 0, False) == (110, 220))


# ---------------------------------------------------------------------------
# 2. 日志解析
# ---------------------------------------------------------------------------

def test_logdoc(project: Project) -> None:
    print("日志解析")
    page = max(project.pages, key=lambda p: os.path.getsize(p.path))
    records = logdoc.load_records(page.path)
    blocks = logdoc.split_documents(records)
    pages = logdoc.page_blocks(blocks)

    check("能解析出记录", len(records) > 0, f"records={len(records)}")
    check("按 DOCHEAD 切出多个文档块", len(blocks) > 1, f"blocks={len(blocks)}")
    check("恰好一个 SCH_PAGE 文档", len(pages) == 1, f"pages={len(pages)}")

    # 状态还原：存活记录应少于原始记录（日志里有被覆盖 / 删除的旧行）
    state = pages[0].state()
    check("状态还原后记录数 <= 原始", len(state) <= len(pages[0].records))

    # 删除语义：空载荷不计入
    has_empty = any(r.deleted for r in pages[0].records)
    check("删除记录不进入状态", not any(v is None for v in state.values()) or not has_empty)


# ---------------------------------------------------------------------------
# 3. IR 构建
# ---------------------------------------------------------------------------

def test_ir(project: Project) -> None:
    print("IR 构建")
    ir = build_ir(project)
    st = ir.stats
    print(f"    统计: {st}")

    check("识别出真器件", st["parts_real"] > 0, str(st))
    check("识别出电源旗标", st["parts_flag"] > 0, str(st))
    check("真器件数 + 旗标数 + 图框数 == 器件总数",
          st["parts_real"] + st["parts_flag"] + st["parts_sheet"] == st["parts_total"])

    # 位号：不能出现符号库占位符
    refs = [p.ref for p in ir.real_parts]
    check("真器件都有位号", all(refs), f"缺位号: {[p.ref for p in ir.real_parts if not p.ref][:5]}")
    check("位号无占位符（Q?/U?/C?）",
          not any("?" in r for r in refs), f"含占位符: {[r for r in refs if '?' in r][:5]}")
    check("位号唯一", len(refs) == len(set(refs)), f"{len(refs)} vs {len(set(refs))}")

    # 旗标：名字必须是网名形态（非空）
    check("旗标都有网名", all(p.value for p in ir.flags))

    # 图元完整性
    check("导线都有线段", all(w.segments for w in ir.wires),
          f"空导线: {[w.id for w in ir.wires if not w.segments][:5]}")


# ---------------------------------------------------------------------------
# 4. 连接性求解（G1）
# ---------------------------------------------------------------------------

def parse_protel2(path: str) -> dict[str, list[str]]:
    text = io.open(path, encoding="utf-8").read().replace("\r", "")
    lines = [ln.strip() for ln in text.split("\n")]
    nets: dict[str, list[str]] = {}
    i = 0
    while i < len(lines):
        if lines[i] == "(":
            j, name, pins = i + 1, None, []
            while j < len(lines) and lines[j] != ")":
                token = lines[j]
                if token:
                    if name is None:
                        name = token
                    else:
                        pins.append(token.split()[0])
                j += 1
            if name:
                nets[name] = pins
            i = j
        i += 1
    return nets


def test_solve(project: Project, netlist_path: str) -> None:
    """G1：分区比对（电气语义）+ 同名网络比对（命名一致性）。"""
    print("连接性求解（G1）")
    from schir import compare_partitions

    ir = build_ir(project)
    netlist = solve(ir)
    official = parse_protel2(netlist_path)

    part = compare_partitions(netlist, official)
    print(f"    连通分量：求解 {part['count_mine']} / 官方 {part['count_official']} / 一致 {part['common']}")
    print(f"    有名网络 {netlist.net_count} + 无名组 {len(netlist.unnamed)}")
    if netlist.floating:
        print(f"    悬空引脚 {len(netlist.floating)}（其中 NC 脚 {len(netlist.floating_nc)}）")

    check("连通分量数与官方一致", part["count_mine"] == part["count_official"],
          f"{part['count_mine']} vs {part['count_official']}")
    check("引脚分组完全一致（分区比对）", part["match"],
          f"仅我有={part['only_mine'][:1]} 仅官方有={part['only_official'][:1]}")
    check("无网名冲突", not netlist.conflicts, f"{list(netlist.conflicts)[:3]}")

    # 悬空引脚只允许是 NC 脚
    non_nc = sorted(set(netlist.floating) - set(netlist.floating_nc))
    check("悬空引脚仅为 NC 脚", not non_nc, f"非 NC 悬空: {non_nc[:5]}")

    # 双方都有的网名，引脚集合必须一致
    common = set(netlist.nets) & set(official)
    mismatched = [n for n in common if set(netlist.nets[n]) != set(official[n])]
    check("同名网络的引脚集合一致", not mismatched, f"不一致: {mismatched[:3]}")
    print(f"    双方同名网络 {len(common)} 条，全部一致" if not mismatched else "")


def _rename_pin(label: str, suffix: str) -> str:
    """"C10-1" -> "C10_1-1" """
    ref, _, num = label.rpartition("-")
    return f"{ref}{suffix}-{num}"


def test_multipage(project: Project, copies: int = 3) -> None:
    """多页 / 规模：复制**全部图页**派生样本，预期由源工程自身线性推出。

    * 合并模式（网名不变）：有名网络数不变，每个同名网络的引脚数 × 副本数
    * 隔离模式（网名加后缀）：分区总数 × 副本数，且分区集合可与
      "源工程分区 × 副本（改名）"**精确比对**——不依赖官方网表
    """
    print("多页 / 规模（派生样本）")
    import tempfile
    import shutil

    import make_fixture

    base_ir = build_ir(project)
    base_nl = solve(base_ir)
    base_parts = base_ir.stats["parts_real"]
    base_named = {k: set(v) for k, v in base_nl.nets.items()}
    base_parts_sets = set(base_nl.all_pin_sets())

    tmp = tempfile.mkdtemp(prefix="schemjenny_fx_")
    try:
        # --- 合并模式 ---
        merged_path = make_fixture.build(project.path, tmp, copies, isolate_nets=False)
        merged = Project.open(merged_path)
        ir = build_ir(merged)
        nl = solve(ir)

        check("合并模式：图页数为原始 × 副本数",
              len(merged.pages) == len(project.pages) * copies,
              f"{len(merged.pages)} vs {len(project.pages) * copies}")
        check("合并模式：器件数为原始 × 副本数",
              ir.stats["parts_real"] == base_parts * copies,
              f"{ir.stats['parts_real']} vs {base_parts * copies}")
        check("合并模式：有名网络数不变",
              nl.net_count == len(base_named), f"{nl.net_count} vs {len(base_named)}")
        ok_sizes = all(
            len(nl.nets.get(name, [])) == len(pins) * copies
            for name, pins in base_named.items()
        )
        check("合并模式：每个同名网络引脚数 × 副本数", ok_sizes,
              f"{ {k: len(v) for k, v in list(nl.nets.items())[:3]} }")
        check("合并模式：无网名冲突", not nl.conflicts, f"{list(nl.conflicts)[:2]}")

        # --- 隔离模式（可精确比对）---
        iso_path = make_fixture.build(project.path, tmp, copies, isolate_nets=True)
        iso = Project.open(iso_path)
        ir2 = build_ir(iso)
        nl2 = solve(ir2)

        check("隔离模式：分区总数为原始 × 副本数",
              len(nl2.all_pin_sets()) == len(base_parts_sets) * copies,
              f"{len(nl2.all_pin_sets())} vs {len(base_parts_sets) * copies}")
        check("隔离模式：无网名冲突（页间未误并）", not nl2.conflicts, f"{list(nl2.conflicts)[:2]}")

        non_nc = sorted(set(nl2.floating) - set(nl2.floating_nc))
        check("隔离模式：悬空引脚仅为 NC 脚", not non_nc, f"{non_nc[:3]}")

        expected: set[frozenset[str]] = set()
        for i in range(1, copies + 1):
            suffix = f"_{i}"
            for group in base_parts_sets:
                expected.add(frozenset(_rename_pin(p, suffix) for p in group))
        actual = set(nl2.all_pin_sets())
        check("隔离模式：分区集合与『源分区 × 副本改名』完全一致",
              actual == expected,
              f"多 {len(actual - expected)} 少 {len(expected - actual)}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    eprj3 = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("SCHEMJENNY_PROJECT", "")
    net = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("SCHEMJENNY_NETLIST", "")

    test_transform()

    if not eprj3 or not os.path.isfile(eprj3):
        print("\n（未提供工程路径，跳过工程相关测试）")
    else:
        project = Project.open(eprj3)
        test_logdoc(project)
        test_ir(project)
        if net and os.path.isfile(net):
            test_solve(project, net)
            test_multipage(project)
        else:
            print("（未提供官方网表，跳过 G1 与多页测试）")

    print()
    if FAILED:
        print(f">>> {len(FAILED)} 项失败：{FAILED}")
        return 1
    print(">>> 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
