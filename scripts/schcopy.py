"""SchemJenny 跨工程“抄电路” CLI（默认 dry-run）

用途：把**参考工程**里现成的图页（电源、射频前端、接口、MCU 核心……）整页
导入目标工程，并在导入过程中做受控改造：位号避让、去网络短接符、改值、
网名重映射、删目标页上的旧器件、按引脚改网。写完自动做连通性复验。

用法：
    python scripts/schcopy.py <目标.eprj3> --spec copy.json            # dry-run 看计划
    python scripts/schcopy.py <目标.eprj3> --spec copy.json --apply --yes
    python scripts/schcopy.py <目标.eprj3> --spec copy.json --json report.json

spec 格式见 references/copy-workflow.md，最小示例：

    {
      "source": "参考工程.eprj3",
      "pages": [
        {"title": "AD9361", "source_page": "Schematic1_1/AD9363",
         "strip_ties": true,
         "net_map": {"VDD_INTERFACE": "1V8", "VDD_GPO": "3V3"},
         "set_values": {"R32": "0Ω"}}
      ],
      "target": [
        {"page": "Schematic1_3/BANK34/35",
         "drop_refs": ["U29", "HDR1"],
         "net_map": {"BIO_0": "P0_TX_D0"}},
        {"page": "Schematic1_3/POWER",
         "pin_nets": {"U1": {"VCCO_35": "1V8"}}}
      ]
    }
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from schir import Project                                        # noqa: E402
from schir.pagecopy import (                                     # noqa: E402
    apply_copy,
    load_spec,
    plan_copy,
    preview_copy,
)


def _print_preview(report: dict) -> None:
    if report.get("errors"):
        print("错误：", file=sys.stderr)
        for e in report["errors"]:
            print(f"  - {e}", file=sys.stderr)
    ref_map = report.get("ref_map") or {}
    if report.get("pages"):
        print(f"将新建 {len(report['pages'])} 页：")
        for p in report["pages"]:
            info = p.get("info") or {}
            bits = []
            if "strip_ties" in info:
                st = info["strip_ties"]
                bits.append(f"去短接符 {st['ties']}（删线 {st['drop_wires']}，"
                            f"剪段 {st['cut_segments']}，孤立旗标 {st['float_flags']}，"
                            f"修剪 {st.get('trim_segments', 0)}）")
            if "drop_refs" in info:
                dr = info["drop_refs"]
                bits.append(f"删器件 {dr['dropped_parts']}（导线 {dr['dropped_wires']}，"
                            f"修剪 {dr.get('trim_segments', 0)}）")
            if info.get("set_values"):
                bits.append(f"改值 {info['set_values']}")
            if info.get("renamed"):
                bits.append(f"网名重命名 {info['renamed']} 处")
            print(f"  {p['title']:16s} <- {p['source_page']:24s} "
                  f"{info.get('source_items', '?')} 条记录"
                  + ("  " + "；".join(bits) if bits else ""))
    if ref_map:
        by_prefix: dict[str, list[str]] = {}
        for old, new in ref_map.items():
            prefix = "".join(ch for ch in old if ch.isalpha())
            by_prefix.setdefault(prefix, []).append(f"{old}→{new}")
        print(f"位号重排 {len(ref_map)} 个：")
        for prefix in sorted(by_prefix):
            items = by_prefix[prefix]
            sample = "，".join(items[:4]) + ("…" if len(items) > 4 else "")
            print(f"  {prefix:4s} {len(items):3d} 个  {sample}")
    if report.get("target_edits"):
        print("目标页改造：")
        for t in report["target_edits"]:
            info = t.get("info") or {}
            bits = []
            if "drop_refs" in info:
                dr = info["drop_refs"]
                bits.append(f"删器件 {dr['dropped_parts']}（导线 {dr['dropped_wires']}，"
                            f"孤立旗标 {dr['float_flags']}，修剪 {dr.get('trim_segments', 0)}）")
            if info.get("renamed"):
                bits.append(f"网名重命名 {info['renamed']} 处")
            if info.get("pin_nets"):
                pn = info["pin_nets"]
                bits.append(f"按引脚改网：导线 {pn['wire_labels']}，旗标 {pn['flags']}")
            if info.get("set_values"):
                bits.append(f"改值 {info['set_values']}")
            print(f"  {t['page']:24s} " + ("；".join(bits) if bits else "（无变化）"))


def _print_apply(report: dict) -> None:
    if report.get("errors"):
        print("错误：", file=sys.stderr)
        for e in report["errors"]:
            print(f"  - {e}", file=sys.stderr)
    if report.get("backup"):
        print(f"备份：{report['backup']}")
    for p in report.get("pages") or []:
        print(f"新建页：{p['title']}  ({p['page']})  {p['info']}")
    for t in report.get("target_edits") or []:
        print(f"改造页：{t['page']}  {t['info']}")
    verify = report.get("verify") or {}
    if verify:
        print(f"复验：{'通过' if verify.get('ok') else '未通过'}"
              f"（网络冲突 {verify.get('conflicts_before', '?')} → {verify.get('conflicts', '?')}）")
        for title, v in (verify.get("pages") or {}).items():
            flag = "ok" if v.get("ok") else "SPLIT"
            print(f"  {title:16s} {flag}  期望分组 {v.get('expected_groups', '?')}  "
                  f"目标分组 {v.get('target_groups', '?')}")
            for g in (v.get("split") or [])[:3]:
                print(f"    分裂：{g}")
        for name in (verify.get("conflict_names") or [])[:10]:
            print(f"    新冲突：{name}")


def main() -> int:
    ap = argparse.ArgumentParser(description="跨工程“抄电路”：导入参考工程图页（默认 dry-run）")
    ap.add_argument("project", help="目标工程索引 .eprj3")
    ap.add_argument("--spec", required=True, help="复制 spec JSON")
    ap.add_argument("--apply", action="store_true", help="执行写入（必须同时给 --yes）")
    ap.add_argument("--yes", action="store_true", help="确认写入")
    ap.add_argument("--backup", help="备份目录（默认 <工程>.schcopy-<时间>）")
    ap.add_argument("--json", help="把计划/结果写成 JSON")
    args = ap.parse_args()

    if not os.path.isfile(args.project):
        print(f"工程不存在：{args.project}", file=sys.stderr)
        return 2
    spec = load_spec(args.spec)
    project = Project.open(args.project)
    print(f"工程：{project.name}")
    print(f"来源：{spec.get('source')}")

    if not args.apply:
        report = preview_copy(args.project, spec)
        _print_preview(report)
        if report.get("errors"):
            return 1
        print("\n这是 dry-run。确认后加 --apply --yes 执行。")
        if args.json:
            with open(args.json, "w", encoding="utf-8") as fh:
                json.dump(report, fh, ensure_ascii=False, indent=2)
        return 0

    if not args.yes:
        print("写入需要 --apply --yes 同时给出。", file=sys.stderr)
        return 2
    report = apply_copy(args.project, spec, backup_root=args.backup)
    _print_apply(report)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
