"""知识卡与 L2 器件契约的验收

    python tests/test_cards.py <有卡的工程.eprj3> [<无卡工程.eprj3> ...]
"""

from __future__ import annotations

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from schir import Project, build_ir, solve
from schir.cards import (
    SEVERITY_BY_REVIEW,
    build_skeleton,
    load_cards,
    match_card,
    normalize_part,
    validate_card,
)
from schir.checks import run_l0, run_l1
from schir.checks.l2 import run_l2

CARDS_DIR = os.path.join(ROOT, "scripts", "schir", "cards")
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}  {detail}")
        FAILED.append(name)


# ---------------------------------------------------------------------------

def test_loading() -> list:
    print("卡片加载与校验")
    cards = load_cards(CARDS_DIR)
    check("能加载到卡片", len(cards) >= 5, f"{len(cards)} 张")
    bad = [(c.part, validate_card(c)) for c in cards if validate_card(c)]
    check("所有卡片通过 schema 校验", not bad, str(bad[:2]))
    names = {c.part for c in cards}
    check("含 SGM5100", "SGM5100" in names, str(names))
    check("含 STM32F103C8T6", "STM32F103C8T6" in names, str(names))
    check("含 ADA4937-1", "ADA4937-1" in names, str(names))
    check("含 LD39050", "LD39050" in names, str(names))
    return cards


def test_matching(cards) -> None:
    print("料号匹配")
    sgm = next(c for c in cards if c.part == "SGM5100")
    stm = next(c for c in cards if c.part == "STM32F103C8T6")
    check("归一化去掉斜杠与连字符",
          normalize_part("SGM5100XTDE8G/TR") == "SGM5100XTDE8GTR")
    check("短料号能匹配长料号",
          match_card(sgm, "SGM5100XTVJ32G/TR"), "SGM5100 vs SGM5100XTVJ32G/TR")
    check("完全一致能匹配", match_card(stm, "STM32F103C8T6"))
    check("不相关料号不匹配", not match_card(sgm, "STM32F103C8T6"))
    check("空值不匹配", not match_card(sgm, ""))
    check("模板值不匹配", not match_card(sgm, "={Value}"))
    check("过短料号不匹配", not match_card(sgm, "SGM1"))


def test_severity() -> None:
    print("卡片可信度 -> 结论严重度")
    check("已复核 + 高置信 -> error", SEVERITY_BY_REVIEW[(True, "high")] == "error")
    check("已复核 + 低置信 -> info（不确定的不该报警）",
          SEVERITY_BY_REVIEW[(True, "low")] == "info")
    check("未复核 + 高置信 -> warning", SEVERITY_BY_REVIEW[(False, "high")] == "warning")
    check("未复核 + 低置信 -> info", SEVERITY_BY_REVIEW[(False, "low")] == "info")

    cards = load_cards(CARDS_DIR)
    tps = next((c for c in cards if c.part.startswith("TPS7A2033")), None)
    if tps:
        check("未复核的 TPS7A2033 卡片只给 warning 及以下",
              tps.severity in ("warning", "info"), tps.severity)
        req = tps.requirements[0]
        check("单条要求的置信度可覆盖卡片级",
              tps.severity_for({"confidence": "low"}) in ("warning", "info"))


def test_skeleton() -> None:
    print("骨架生成（缺卡时给 Agent 用）")
    sk = build_skeleton(
        "ADA4937-1YCPZ-RL",
        ["+IN", "-IN", "+OUT", "-OUT", "+VS", "-VS", "VOCM", "PD#", "FB"],
        manufacturer="ADI",
        datasheet="https://example.com/ds.pdf",
    )
    check("骨架带 schema", sk.get("schema") == "schemjenny.device_card/1")
    check("骨架默认未复核", sk.get("reviewed") is False)
    check("骨架默认低置信", sk.get("confidence") == "low")
    check("电源脚被识别并生成去耦待办",
          any(r["kind"] == "decoupling" for r in sk["requirements"]), str(sk["requirements"][:2]))
    check("控制脚被识别并生成电平待办",
          any(r["kind"] == "control_level" for r in sk["requirements"]))
    check("待办条目都标了 TBD",
          all("TBD" in json.dumps(r, ensure_ascii=False) for r in sk["requirements"]))
    check("带 _todo 提示", "_todo" in sk)
    # 骨架必须能通过 schema 校验（否则 Agent 填完也用不了）
    from schir.cards import _coerce_card

    card = _coerce_card(sk)
    problems = [p for p in validate_card(card) if "TBD" not in p]
    check("骨架结构合法（TBD 不计）", not problems, str(problems[:3]))


# ---------------------------------------------------------------------------

def test_l2(eprj3: str, cards) -> None:
    name = os.path.basename(os.path.dirname(eprj3))
    print(f"L2 器件契约：{name}")
    proj = Project.open(eprj3)
    ir = build_ir(proj)
    nl = solve(ir)
    l0 = run_l0(ir, nl)
    l1 = run_l1(ir, nl)
    l2, missing = run_l2(ir, nl, cards)

    print(f"    L0 {len(l0)} 条 / L1 {len(l1)} 条 / L2 {len(l2)} 条 / 缺卡 {len(missing)} 颗")
    for i in l2[:5]:
        print(f"      [{i.severity}] {i.rule}  {i.message}")

    # 按工程断言
    if "SGM5100" in name:
        rules = {i.rule for i in l2}
        check(f"{name}：命中 L2.CONTROL_LEVEL（SHDN 被拉高）",
              "L2.CONTROL_LEVEL" in rules, str(rules))
        check(f"{name}：已无缺卡（5 张卡覆盖全部 IC）", not missing,
              str([m["part"] for m in missing][:3]))

        # LD39050 输出电容：手册要求 1~22uF，板上只有 100nF×3
        ldo = [i for i in l2 if i.rule == "L2.DECOUPLING"
               and i.subject.get("ref") == "U4" and i.subject.get("pin") == "4"]
        check(f"{name}：检出 LDO 输出电容不足（LD39050 要求 1~22uF）", bool(ldo),
              str([i.message[:50] for i in l2 if i.rule == "L2.DECOUPLING"]))

        # ADA4937 的 PD 接 3V3，符合"≥2V 使能"，不应报
        pd = [i for i in l2 if i.rule == "L2.CONTROL_LEVEL"
              and i.subject.get("ref") == "U2"]
        check("ADA4937 的 PD 接高电平合规，不误报", not pd, str([i.message[:40] for i in pd]))

        # MODE 由 R1(20k)/R2(10k) 分压 = 1/3VDD，属于手册允许档位，**不应报警**
        from schir.checks.l1 import _build_ctx
        from schir.checks.l2 import _dc_ratio, _find_pin

        ctx = _build_ctx(ir, nl)
        u1 = ctx.parts["U1"]
        mode_pin = _find_pin(u1, "MODE")
        ratio = _dc_ratio(ctx, u1, mode_pin) if mode_pin else None
        check("MODE 分压比算得 1/3（20k:10k）",
              ratio is not None and abs(ratio - 1 / 3) < 0.02, f"{ratio}")
        check("MODE 分压合法时不报 LEVEL_RATIO",
              "L2.LEVEL_RATIO" not in rules, str(rules))

        # 标注值与料号不符：按用途分级，默认手工焊接只给 info
        for mode, expect_sev, should_exist in (
            ("hand", "info", True), ("smt", "warning", True), ("off", None, False)
        ):
            got = [i for i in run_l1(ir, nl, bom_mode=mode) if i.rule == "L1.VALUE_MISMATCH"]
            if should_exist:
                check(f"bom-mode={mode}：检出且严重度为 {expect_sev}",
                      bool(got) and all(i.severity == expect_sev for i in got),
                      f"{[i.severity for i in got][:3]}")
            else:
                check(f"bom-mode={mode}：不检查", not got, f"{len(got)} 条")

        merged = [i for i in run_l1(ir, nl) if i.rule == "L1.VALUE_MISMATCH" and "却被用在" in i.message]
        check("标注值不符按料号聚合（不是逐位号刷屏）", bool(merged), "未聚合")
        check("提示里说明了「手工焊接可忽略」",
              all("手工焊接" in (i.fix or "") for i in merged), "措辞缺失")

    if "stm32" in name.lower():
        check(f"{name}：L2 零命中（设计符合 STM32 契约）", not l2,
              str([i.rule for i in l2]))
        check(f"{name}：无标注值与料号不符",
              not [i for i in l1 if i.rule == "L1.VALUE_MISMATCH"],
              str([i.message[:40] for i in l1 if i.rule == "L1.VALUE_MISMATCH"][:2]))

    # 缺卡清单结构
    for m in missing:
        if not {"part", "ref", "pinNames"} <= set(m):
            check(f"{name}：缺卡条目结构完整", False, str(m)[:80])
            break
    else:
        check(f"{name}：缺卡条目结构完整", True)

    return l2, missing


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    cards = test_loading()
    test_matching(cards)
    test_severity()
    test_skeleton()

    for path in sys.argv[1:]:
        if os.path.isfile(path):
            test_l2(path, cards)

    print()
    if FAILED:
        print(f">>> {len(FAILED)} 项失败：{FAILED}")
        return 1
    print(">>> 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
