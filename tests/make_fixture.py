"""从真实工程派生压力测试样本（多页 / 大规模）

做法：把真实图页复制成多份，每份给位号加后缀；按需给网名也加后缀。

  * ``--isolate-nets``  网名也加后缀 -> 各副本互相独立
                        预期网表 = 原网表 × 副本数（可精确比对）
  * 不加 ``--isolate-nets``  网名保持不变 -> 副本之间同名并网
                        用于验证**跨页合并**

用法：
    python tests/make_fixture.py <源工程.eprj3> <输出目录> --copies 5 [--isolate-nets]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from schir import Project, logdoc

RENAME_KEYS = {"Designator", "NET", "Global Net Name", "Name"}


def _split_line(line: str) -> tuple[dict, str] | None:
    pos = line.find("||")
    if pos < 0:
        return None
    try:
        shell = json.loads(line[:pos])
    except json.JSONDecodeError:
        return None
    if not isinstance(shell, dict):
        return None
    payload = line[pos + 2:]
    if payload.endswith("|"):
        payload = payload[:-1]
    return shell, payload


def _join_line(shell: dict, payload: str) -> str:
    return json.dumps(shell, ensure_ascii=False, separators=(",", ":")) + "||" + payload + "|"


def transform_page(
    src_path: str,
    dst_path: str,
    suffix: str,
    page_title: str,
    isolate_nets: bool,
) -> dict:
    """复制一个图页并改名，返回统计信息。"""
    text = logdoc.read_text(src_path)
    lines = text.split("\n")

    # 第一遍：收集器件 id / 导线 id（用于限定改名范围）
    comp_ids: set[str] = set()
    wire_ids: set[str] = set()
    for line in lines:
        parsed = _split_line(line.rstrip("\r"))
        if not parsed:
            continue
        shell, payload = parsed
        if not payload:
            continue
        if shell.get("type") == "COMPONENT" and shell.get("id"):
            comp_ids.add(shell["id"])
        elif shell.get("type") == "WIRE" and shell.get("id"):
            wire_ids.add(shell["id"])

    # 第二遍：改写
    out_lines: list[str] = []
    renamed_refs = 0
    renamed_nets = 0
    for line in lines:
        raw = line.rstrip("\r")
        parsed = _split_line(raw) if raw.strip() else None
        if not parsed:
            out_lines.append(raw)
            continue
        shell, payload = parsed
        if not payload:
            out_lines.append(raw)
            continue
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            out_lines.append(raw)
            continue
        if not isinstance(data, dict):
            out_lines.append(raw)
            continue

        typ = shell.get("type")
        parent = data.get("parentId")
        key = data.get("key")
        changed = False

        if typ == "META" and data.get("title"):
            data["title"] = page_title
            changed = True
        elif typ == "ATTR" and parent and key:
            raw_value = data.get("value")
            # 空网名表示"无名导线"，不是网名，绝不能加后缀
            if key == "Designator" and parent in comp_ids:
                data["value"] = f"{raw_value or ''}{suffix}"
                renamed_refs += 1
                changed = True
            elif key == "Global Net Name" and raw_value and isolate_nets:
                data["value"] = f"{raw_value}{suffix}"
                renamed_nets += 1
                changed = True
            elif key == "NET" and parent in wire_ids and isolate_nets and raw_value:
                data["value"] = f"{raw_value}{suffix}"
                renamed_nets += 1
                changed = True

        if changed:
            new_payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            out_lines.append(_join_line(shell, new_payload))
        else:
            out_lines.append(raw)

    with open(dst_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(out_lines))

    return {"refs": renamed_refs, "nets": renamed_nets}


def build(src_eprj3: str, out_root: str, copies: int, isolate_nets: bool) -> str:
    """把**全部图页**复制 copies 份，生成派生工程。

    复制全部页而不是只复制最大的页：这样派生工程 = 源工程 × copies，
    预期结果可以由"源工程自身的求解结果"线性推出，不必依赖官方网表。
    """
    proj = Project.open(src_eprj3)

    out_name = f"{proj.name}_x{copies}" + ("_iso" if isolate_nets else "_merge")
    out_dir = os.path.join(out_root, out_name)
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)

    # 索引：复制并改名（图页清单由文件扫描得出，无需改 profile）
    index_name = f"{out_name}.eprj3"
    with open(proj.path, encoding="utf-8") as fh:
        index = json.load(fh)
    index["name"] = out_name
    with open(os.path.join(out_dir, index_name), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(index, fh, ensure_ascii=False, indent=2)

    # 每个原理图目录只需一份 ecfg
    copied_cfg: set[str] = set()

    total = {"refs": 0, "nets": 0, "pages": 0}
    for i in range(1, copies + 1):
        suffix = f"_{i}"
        for page in proj.pages:
            sch_dir = os.path.join(out_dir, "sch", page.schematic)
            os.makedirs(sch_dir, exist_ok=True)
            if page.schematic not in copied_cfg:
                ecfg = os.path.join(os.path.dirname(page.path), f"{page.schematic}.ecfg")
                if os.path.isfile(ecfg):
                    shutil.copy(ecfg, sch_dir)
                copied_cfg.add(page.schematic)

            stem = os.path.splitext(os.path.basename(page.path))[0]
            dst = os.path.join(sch_dir, f"{stem}_{i}.esch2")
            stats = transform_page(page.path, dst, suffix, f"{page.page}{i}", isolate_nets)
            total["refs"] += stats["refs"]
            total["nets"] += stats["nets"]
            total["pages"] += 1

    print(f"已生成：{os.path.join(out_dir, index_name)}")
    print(f"  母版图页：{[p.key for p in proj.pages]}")
    print(f"  副本数：{copies}   总图页：{total['pages']}   "
          f"位号改名 {total['refs']} 处   网名改名 {total['nets']} 处")
    print(f"  模式：{'网名隔离（各副本独立）' if isolate_nets else '网名保留（跨页并网）'}")
    return os.path.join(out_dir, index_name)


def main() -> int:
    ap = argparse.ArgumentParser(description="从真实工程派生多页 / 大规模测试样本")
    ap.add_argument("source", help="源工程 .eprj3")
    ap.add_argument("outdir", help="输出目录")
    ap.add_argument("--copies", type=int, default=5)
    ap.add_argument("--isolate-nets", action="store_true", help="网名也加后缀，各副本互相独立")
    args = ap.parse_args()
    build(args.source, args.outdir, args.copies, args.isolate_nets)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
