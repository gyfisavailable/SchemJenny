"""L1 规则验收：真板零误报 + 注入缺陷全检出

L1 是启发式规则，**"跑出来 0 条"不能证明它对**——可能是规则根本没生效。
所以每条规则都必须有一个注入用例把它"打醒"。

    python tests/test_l1.py <工程.eprj3>
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from schir import Project, build_ir, solve
from schir.checks import run_l0, run_l1, summarize
from test_l0 import PageDoc

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}  {detail}")
        FAILED.append(name)


# ---------------------------------------------------------------------------
# 变体构建
# ---------------------------------------------------------------------------

def build_variant(src: str, tmp: str, tag: str, mutate, page_hint: str | None = None) -> str:
    proj = Project.open(src)
    name = f"{proj.name}_{tag}"
    dst = os.path.join(tmp, name)
    shutil.copytree(proj.root, dst)
    old_index = os.path.join(dst, os.path.basename(proj.path))
    new_index = os.path.join(dst, f"{name}.eprj3")
    os.rename(old_index, new_index)
    with open(new_index, encoding="utf-8") as fh:
        index = json.load(fh)
    index["name"] = name
    with open(new_index, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(index, fh, ensure_ascii=False, indent=2)

    variant = Project.open(new_index)
    page = (
        next((p for p in variant.pages if p.key == page_hint), None)
        if page_hint
        else max(variant.pages, key=lambda p: os.path.getsize(p.path))
    )
    ir = build_ir(variant)
    ctx = {
        "page": page.key,
        "ir": ir,
        "pins": {p.ref: [(x.number, x.x, x.y) for x in p.pins]
                 for p in ir.parts if p.page == page.key and p.is_real},
    }
    doc = PageDoc(page.path)
    mutate(doc, ctx)
    doc.save(page.path)
    return new_index


def run_all(eprj3: str):
    proj = Project.open(eprj3)
    ir = build_ir(proj)
    nl = solve(ir)
    return run_l0(ir, nl) + run_l1(ir, nl), ir, nl


# ---------------------------------------------------------------------------
# 注入工具
# ---------------------------------------------------------------------------

def _disconnect(doc: PageDoc, points: set[tuple[float, float]]) -> int:
    """删掉端点落在给定坐标上的线段，等效于把该点断开。"""
    removed = 0
    for idx, shell, data, a, b in _segments(doc):
        if a in points or b in points:
            doc.drop(idx)
            removed += 1
    return removed


def _segments(doc: PageDoc):
    for idx, shell, data in doc.records("LINE"):
        yield (idx, shell, data,
               (float(data.get("startX", 0)), float(data.get("startY", 0))),
               (float(data.get("endX", 0)), float(data.get("endY", 0))))


def _pin_point(ctx, ref: str, number: str):
    for num, x, y in ctx["pins"].get(ref, []):
        if num == number:
            return (x, y)
    raise RuntimeError(f"找不到引脚 {ref}.{number}")


# ---------------------------------------------------------------------------
# 五条注入
# ---------------------------------------------------------------------------

def inject_decoupling(doc: PageDoc, ctx) -> str:
    """把所有电容的值改成 1nF（低于 10nF 阈值），使去耦判定失效。"""
    n = 0
    for idx, shell, data in doc.records("ATTR", "Name"):
        if not data.get("parentId"):
            continue
        val = str(data.get("value") or "")
        if any(u in val for u in ("uF", "nF", "pF")):
            data["value"] = "1nF"
            doc.replace_payload(idx, data)
            n += 1
    if not n:
        raise RuntimeError("没有可改的电容值")
    return f"{n} 个电容改为 1nF"


def _rename_pin_anywhere(doc: PageDoc, old: str, new: str) -> bool:
    """引脚名定义在**符号子文档**里，不在主图页块内，所以要扫整个文件。"""
    for idx in range(len(doc.lines)):
        line = doc.lines[idx]
        parsed = doc._parse(line.rstrip("\r")) if line.strip() else None
        if not parsed:
            continue
        shell, payload = parsed
        if shell.get("type") != "ATTR" or not payload:
            continue
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("key") == "Pin Name" and data.get("value") == old:
            data["value"] = new
            doc.replace_payload(idx, data)
            return True
    return False


def inject_i2c_no_pullup(doc: PageDoc, ctx) -> str:
    """把某个 MCU 引脚名改成 SCL，使其角色变为 I2C_SCL，而该网络没有上拉。"""
    candidates = ["PA15", "PA12", "PA11", "PA10", "PB3", "PB4", "PB5"]
    for old in candidates:
        if _rename_pin_anywhere(doc, old, "SCL"):
            return f"{old} 改名为 SCL"
    raise RuntimeError("找不到可改名的引脚")


def inject_reset_floating(doc: PageDoc, ctx) -> str:
    """断开 NRST 上的上拉电阻，使复位网络没有确定电平。"""
    for ref in ("R1",):
        if ref not in ctx["pins"]:
            continue
        for num, x, y in ctx["pins"][ref]:
            removed = _disconnect(doc, {(x, y)})
            if removed:
                return f"断开 {ref}.{num}（{removed} 段）"
    raise RuntimeError("找不到复位上拉电阻")


def inject_led_no_resistor(doc: PageDoc, ctx) -> str:
    """断开 LED 串联的限流电阻。"""
    for ref in ("R3", "R4"):
        if ref not in ctx["pins"]:
            continue
        for num, x, y in ctx["pins"][ref]:
            removed = _disconnect(doc, {(x, y)})
            if removed:
                return f"断开 {ref}.{num}（{removed} 段）"
    raise RuntimeError("找不到 LED 限流电阻")


def inject_power_no_source(doc: PageDoc, ctx) -> str:
    """断开**所有**连接器的全部引脚，使电源网络失去供电来源。

    只断一个引脚不够：+3V3 上同时挂着 J1/J3/J4，断一个还有别的。
    """
    points: set[tuple[float, float]] = set()
    for ref in ("J1", "J2", "J3", "J4"):
        for _, x, y in ctx["pins"].get(ref, []):
            points.add((x, y))
    if not points:
        raise RuntimeError("找不到连接器")
    removed = _disconnect(doc, points)
    if not removed:
        raise RuntimeError("连接器引脚上没有可断的线段")
    return f"断开 {len(points)} 个连接器引脚（{removed} 段）"


def inject_control_pin_held_off(doc: PageDoc, ctx) -> str:
    """把 NRST（低有效复位）改名成 SHDN（高有效关断）。

    该网络上本来就有 10k 上拉到 +3V3 —— 改名后就成了"高有效关断被拉高"，
    等价于 SGM5100 上 SHDN 接 3V3 那个真实缺陷。
    """
    for old in ("NRST", "RST", "RESET"):
        if _rename_pin_anywhere(doc, old, "SHDN"):
            return f"{old} 改名为 SHDN（该网络经电阻上拉到电源）"
    raise RuntimeError("找不到复位引脚")


INJECTIONS = [
    ("DECOUPLING_MISSING", inject_decoupling, "L1.DECOUPLING_MISSING"),
    ("I2C_NO_PULLUP", inject_i2c_no_pullup, "L1.I2C_NO_PULLUP"),
    ("RESET_BOOT_FLOATING", inject_reset_floating, "L1.RESET_BOOT_FLOATING"),
    ("LED_NO_RESISTOR", inject_led_no_resistor, "L1.LED_NO_RESISTOR"),
    ("POWER_NET_NO_SOURCE", inject_power_no_source, "L1.POWER_NET_NO_SOURCE"),
    ("CONTROL_PIN_HELD_OFF", inject_control_pin_held_off, "L1.CONTROL_PIN_HELD_OFF"),
]


# ---------------------------------------------------------------------------

def test_baseline(eprj3: str) -> None:
    print("基线：真板零误报")
    issues, ir, nl = run_all(eprj3)
    s = summarize(issues)
    l1 = [i for i in issues if i.rule.startswith("L1.")]
    print(f"    {ir.stats['parts_real']} 器件 / 错误 {s['error']} 警告 {s['warning']} 提示 {s['info']}")
    if l1:
        for i in l1[:6]:
            print(f"      L1 命中：{i.rule}  {i.message}")
    check("error = 0", s["error"] == 0, f"{[i.rule for i in issues if i.severity=='error'][:3]}")
    check("L1 无命中（干净板子）", not l1, f"{[i.rule for i in l1][:5]}")


def test_injections(eprj3: str, tmp: str) -> None:
    print("注入缺陷：逐类检出")
    for tag, mutator, expect in INJECTIONS:
        try:
            variant = build_variant(eprj3, tmp, tag.lower(), mutator)
        except RuntimeError as exc:
            print(f"  [SKIP] {tag}: {exc}")
            continue
        issues, _, _ = run_all(variant)
        rules = {i.rule for i in issues}
        check(f"注入 {tag} → 检出 {expect}", expect in rules,
              f"期望 {expect}，实际 {sorted(r for r in rules if r.startswith('L1.'))}")


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    eprj3 = sys.argv[1]
    test_baseline(eprj3)
    tmp = tempfile.mkdtemp(prefix="schemjenny_l1_")
    try:
        test_injections(eprj3, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print()
    if FAILED:
        print(f">>> {len(FAILED)} 项失败：{FAILED}")
        return 1
    print(">>> 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
