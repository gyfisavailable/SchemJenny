"""SchemJenny — 芯片符号引脚功能重排 CLI（默认 dry-run；--apply --yes 写入）。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.schir import Project  # noqa: E402
from scripts.schir.symredraw import (  # noqa: E402
    apply_symbol_redraw,
    format_redraw_preview,
    plan_symbol_redraw,
)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="按引脚功能重排芯片原理图符号（保持主体宽度不变、纵向拉长并分组），封装映射 100% 不变。",
    )
    ap.add_argument("project", help="工程 .eprj3 路径")
    ap.add_argument("--page", required=True, help="目标图页 key（如 Schematic1/p10）")
    ap.add_argument("--ref", required=True, help="目标芯片位号（如 U100）")
    ap.add_argument(
        "--profile",
        default="auto",
        choices=("auto", "smps", "buck", "dcdc", "ldo", "generic"),
        help="分组策略（默认 auto：自动识别开关电源 / LDO / 通用 IC）",
    )
    ap.add_argument("--layout", default="", help="可选：自定义左右分组 JSON 文件路径")
    ap.add_argument("--clone", action="store_true", help="强制克隆独立 Symbol UUID（不改原符号）")
    ap.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    ap.add_argument("--apply", action="store_true", help="执行落盘写入")
    ap.add_argument("--yes", action="store_true", help="确认执行写入（与 --apply 配套）")
    args = ap.parse_args()

    custom_layout = None
    if args.layout:
        custom_layout = json.loads(Path(args.layout).read_text(encoding="utf-8"))

    project = Project.open(args.project)
    plan = plan_symbol_redraw(
        project,
        args.page,
        args.ref,
        profile=args.profile,
        custom_layout=custom_layout,
        force_clone=args.clone,
    )
    if not plan.ok:
        if args.json:
            print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
        else:
            print("规划失败：")
            for err in plan.errors:
                print(f"  · {err}")
        return 1

    if not args.apply:
        if args.json:
            print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(format_redraw_preview(plan))
            print("\n这是 dry-run；确认后加 --apply --yes 写入。")
        return 0

    if not args.yes:
        print("写入需要同时指定 --apply --yes。", file=sys.stderr)
        return 2

    res = apply_symbol_redraw(project, plan)
    if args.json:
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_redraw_preview(plan))
        if res.ok:
            print("\n符号重绘已写入并通过写后引脚与坐标核验。")
        else:
            print(f"\n写入失败（rolled_back={res.rolled_back}）：{res.error}", file=sys.stderr)
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
