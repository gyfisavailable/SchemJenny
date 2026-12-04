"""语义层单测：值解析 / 引脚角色 / 器件类型识别

不依赖具体工程也能跑；给了工程路径则额外校验真板上的识别结果。

    python tests/test_semantics.py [工程.eprj3 ...]
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from schir import Project, build_ir
from schir.ir import Part, Pin
from schir.semantics import analyze, parse_value, part_kind, pin_role

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}  {detail}")
        FAILED.append(name)


# ---------------------------------------------------------------------------

VALUE_CASES = [
    ("22uF", "capacitance", 22e-6),
    ("100nF", "capacitance", 100e-9),
    ("20pF", "capacitance", 20e-12),
    ("10uF", "capacitance", 10e-6),
    ("1uF", "capacitance", 1e-6),
    ("10K", "resistance", 10e3),
    ("10k", "resistance", 10e3),
    ("4.7k", "resistance", 4.7e3),
    ("1M", "resistance", 1e6),
    ("1k", "resistance", 1e3),
    ("0R", "resistance", 0.0),
    ("4k7", "resistance", 4.7e3),
    ("10uH", "inductance", 10e-6),
    ("8MHz", "frequency", 8e6),
    ("32.768kHz", "frequency", 32768.0),
]

UNKNOWN_CASES = ["1x20", "TS-1088-AR02016", "AMS1117-3.3", "STM32F103C8T6", ""]

PIN_CASES = [
    ("VDD", "POWER"), ("VCC", "POWER"), ("VBAT", "POWER"), ("VDDA", "POWER"),
    ("VOUT", "POWER"), ("VIN", "POWER"),
    ("GND", "GROUND"), ("VSS", "GROUND"), ("VSSA", "GROUND"), ("AGND", "GROUND"),
    ("SCL", "I2C_SCL"), ("SDA", "I2C_SDA"),
    ("NRST", "RESET"), ("RESET", "RESET"),
    ("BOOT0", "BOOT"),
    ("OSC_IN", "XTAL_IN"), ("OSC_OUT", "XTAL_OUT"), ("OSC1", "XTAL_IN"),
    ("SWDIO", "SWDIO"), ("SWCLK", "SWCLK"),
    ("SCK", "SPI_SCK"), ("MOSI", "SPI_MOSI"), ("MISO", "SPI_MISO"), ("CS", "SPI_CS"),
    ("TXD", "UART_TX"), ("RXD", "UART_RX"),
    ("NC", "NC"), ("NC1", "NC"),
    ("PA9", "OTHER"), ("1", "OTHER"), ("", "OTHER"),
]

# 器件类型：位号前缀是行业约定，比任何启发式可靠
KIND_CASES = [
    ("C3", "100nF", "capacitor"),
    ("R1", "10k", "resistor"),
    ("L1", "10uH", "inductor"),
    ("FB1", "600R", "ferrite_bead"),
    ("D1", "SS14", "diode"),
    ("LED1", "red", "led"),
    ("D2", "KT-0603G", "led"),          # 位号是 D 但值带 LED 型号
    ("Q1", "S9013", "transistor"),
    ("U1", "STM32F103C8T6", "ic"),
    ("IC1", "LM358", "ic"),
    ("Y1", "8MHz", "crystal"),
    ("X1", "32.768kHz", "crystal"),
    ("J1", "1x20", "connector"),
    ("P1", "2P", "connector"),
    ("CN1", "USB", "connector"),
    ("H1", "PWR", "header"),
    ("SW1", "TS-1088", "switch"),
    ("TP1", "TP", "testpoint"),
    ("F1", "500mA", "fuse"),
    ("K1", "SRD", "relay"),
    ("M1", "ESP32", "module"),
    ("BT1", "3.7V", "battery"),
]


def _fake_part(ref: str, value: str) -> Part:
    return Part(
        ref=ref, value=value, part_id="p", x=0, y=0, rotation=0, mirror=False,
        kind="component", pins=[Pin(number="1", name="1", x=0, y=0)],
    )


# ---------------------------------------------------------------------------

def test_values() -> None:
    print("值解析")
    for raw, kind, si in VALUE_CASES:
        p = parse_value(raw)
        ok = p.kind == kind and p.si is not None and abs(p.si - si) / max(abs(si), 1e-18) < 1e-6
        check(f"{raw} -> {kind}", ok, f"实际 {p.kind} {p.si}")
    for raw in UNKNOWN_CASES:
        p = parse_value(raw)
        check(f"{raw!r} 判为 unknown（不瞎猜）", p.kind == "unknown", f"实际 {p.kind} {p.si}")


def test_pin_roles() -> None:
    print("引脚角色")
    for name, role in PIN_CASES:
        got = pin_role(name)
        check(f"{name or '<空>'} -> {role}", got == role, f"实际 {got}")


def test_part_kinds() -> None:
    print("器件类型识别")
    for ref, value, kind in KIND_CASES:
        got = part_kind(_fake_part(ref, value))
        check(f"{ref}({value}) -> {kind}", got == kind, f"实际 {got}")


def test_real_board(eprj3: str) -> None:
    name = os.path.basename(os.path.dirname(eprj3))
    print(f"真板识别：{name}")
    proj = Project.open(eprj3)
    ir = build_ir(proj)
    sem = analyze(ir)
    unknown = [k for k, v in sem.items() if v.kind == "unknown"]
    print(f"    {len(sem)} 个器件，类型分布：")
    from collections import Counter
    for kind, n in Counter(v.kind for v in sem.values()).most_common():
        print(f"      {kind:14s} {n}")
    check(f"{name}：所有器件类型都能识别", not unknown, f"未识别：{unknown[:5]}")

    # 每个真器件都应至少有一个能归类的引脚角色（IC 类）
    ics = [v for v in sem.values() if v.kind == "ic"]
    if ics:
        no_role = [v.ref for v in ics if all(r == "OTHER" for r in v.roles.values())]
        check(f"{name}：IC 引脚角色有识别", not no_role, f"全 OTHER：{no_role[:3]}")


def main() -> int:
    test_values()
    test_pin_roles()
    test_part_kinds()
    for p in sys.argv[1:]:
        if os.path.isfile(p):
            test_real_board(p)
    print()
    if FAILED:
        print(f">>> {len(FAILED)} 项失败：{FAILED}")
        return 1
    print(">>> 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
