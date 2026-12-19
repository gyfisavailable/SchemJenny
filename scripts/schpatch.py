"""对已有原理图做按需求的修改，带差量校验（默认 dry-run）。

两类操作：

* 属性级：``set_value`` / ``set_attr`` / ``rename_net``（不碰几何，走 patch.py）
* 结构级：``add_part`` / ``delete_part``（小规模元件增删，走 partpatch.py → edit.py）

写后按 spec 里的 ``expect`` 偏差量比对，不通过自动回滚。

    python scripts/schpatch.py "<工程.eprj3>" --spec patch.json
    python scripts/schpatch.py "<工程.eprj3>" --spec patch.json --apply --yes
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

from schir import Project                          # noqa: E402
from schir.partpatch import STRUCT_KINDS, apply_part_patch, build_edit_spec  # noqa: E402
from schir.patch import apply_patch, plan_patch   # noqa: E402


def _is_structural(spec: dict) -> bool:
    return any(str(op.get("kind") or "") in STRUCT_KINDS
               for op in (spec.get("ops") or []) if isinstance(op, dict))


def _report_delta(d) -> None:
    print("差量：")
    for line in d.summary():
        print(f"  {line}")


def main() -> int:
    ap = argparse.ArgumentParser(description="按需求修改已有原理图（默认 dry-run）")
    ap.add_argument("project", help="工程索引 .eprj3")
    ap.add_argument("--spec", required=True, help="patch spec JSON")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--json", help="把差量结果写为 JSON")
    args = ap.parse_args()

    spec = json.load(open(args.spec, encoding="utf-8"))
    project = Project.open(args.project)

    if _is_structural(spec):
        return _run_structural(project, spec, args)

    plan = plan_patch(project, spec)
    print(f"补丁：页 {plan.page}，操作 {len(plan.ops)} 条")
    for op in plan.ops:
        print(f"  · {op.kind:10s} {op.summary}")
    for w in plan.warnings:
        print(f"  ~ {w}")
    if plan.errors:
        print("错误：")
        for e in plan.errors:
            print(f"  - {e}")
        return 1

    if not args.apply:
        res = apply_patch(project, plan, dry=True)
        print(f"dry-run：将追加 {res['applied']} 条 ATTR 记录（未写入）")
        return 0 if res["ok"] else 1

    if not args.yes:
        print("需要 --apply --yes 才会写入")
        return 2

    res = apply_patch(project, plan, dry=False)
    d = res.get("delta")
    if d is not None:
        _report_delta(d)
    if res["rolled_back"]:
        print("已回滚（校验未通过）")
    for p in res["problems"]:
        print(f"  ✗ {p}")
    print("写入成功" if res["ok"] else "写入失败")
    return _write_json(args, res)


def _run_structural(project, spec: dict, args) -> int:
    print(f"结构补丁：页 {spec.get('page')}，操作 {len(spec.get('ops') or [])} 条")
    built = build_edit_spec(project, spec)
    for op in built.edit_spec.get("operations") or []:
        desc = op.get("op")
        if desc == "add_component":
            print(f"  · add_component {op.get('ref')} ({op.get('value')}) @"
                  f"({op.get('x')},{op.get('y')}) rot={op.get('rotation')}")
        elif desc == "add_wire":
            print(f"  · add_wire      {op.get('net')}  {op.get('points')}")
        elif desc == "delete_wire":
            print(f"  · delete_wire   {str(op.get('wire'))[:12]}")
        elif desc == "delete_component":
            print(f"  · delete_component {op.get('ref')}")
        elif desc == "add_flag":
            print(f"  · add_flag      {op.get('net')} @({op.get('x')},{op.get('y')})"
                  f" rot={op.get('rotation')}")
    for w in built.warnings:
        print(f"  ~ {w}")
    if built.errors:
        print("错误：")
        for e in built.errors:
            print(f"  - {e}")
        return 1

    if not args.apply:
        res = apply_part_patch(project, spec, dry=True)
        print(f"dry-run：将执行 {len(res['operations'])} 个操作（未写入）")
        return 0 if res["ok"] else 1

    if not args.yes:
        print("需要 --apply --yes 才会写入")
        return 2

    res = apply_part_patch(project, spec, dry=False)
    d = res.get("delta")
    if d is not None:
        _report_delta(d)
    if res["rolled_back"]:
        print("已回滚（校验未通过）")
    for p in res["problems"]:
        print(f"  ✗ {p}")
    print("写入成功" if res["ok"] else "写入失败")
    return _write_json(args, res)


def _write_json(args, res: dict) -> int:
    if args.json:
        d = res.get("delta")
        out = {"ok": res["ok"], "rolled_back": res["rolled_back"],
               "problems": res["problems"],
               "delta": d.to_dict() if d is not None else None}
        with open(args.json, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
