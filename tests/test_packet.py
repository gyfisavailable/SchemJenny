"""审查包 + 锚点校验的单测

    python tests/test_packet.py <工程.eprj3>
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from schir import Project, build_ir, solve
from schir.anchor import ALLOWED_RULES, AnchorIndex, verify_findings
from schir.checks import run_l0
from schir.packet import build_packet, to_json

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  [PASS] {name}")
    else:
        print(f"  [FAIL] {name}  {detail}")
        FAILED.append(name)


# ---------------------------------------------------------------------------

def test_packet(ir, netlist, script_findings) -> dict:
    print("审查包")
    pk = build_packet(ir, netlist, script_findings)

    for key in ("schema", "project", "stats", "parts", "nets", "anchor_vocabulary", "instructions"):
        check(f"含字段 {key}", key in pk)

    refs = set(pk["anchor_vocabulary"]["refs"])
    nets = set(pk["anchor_vocabulary"]["nets"])
    real_refs = {p.ref for p in ir.parts if p.is_real and p.ref}
    check("白名单位号覆盖全部真器件", refs == real_refs, f"{len(refs)} vs {len(real_refs)}")
    check("白名单网名覆盖全部网络", nets == set(netlist.nets), f"{len(nets)} vs {netlist.net_count}")

    check("器件条目都有必需字段",
          all({"ref", "kind", "value", "page", "pinCount"} <= set(p) for p in pk["parts"]))
    check("网络条目都有必需字段",
          all({"name", "kind", "pinCount"} <= set(n) for n in pk["nets"]))
    check("网络成员明细只引用白名单内位号",
          all(p.split("-")[0] in refs for n in pk["nets"] for p in n.get("pins", [])))

    used = pk["budget"]["used"]
    check("预算未超限", used <= pk["budget"]["limit"], f"{used} > {pk['budget']['limit']}")

    # 小预算应当触发降级：可选细节被砍掉
    tight = build_packet(ir, netlist, script_findings, budget=3000)
    no_roles = not any("roles" in p for p in tight["parts"])
    no_props = not any("props" in p for p in tight["parts"])
    check("小预算时降级：去掉 roles/props", no_roles and no_props,
          f"roles={not no_roles} props={not no_props}")
    check("小预算时标记 degraded", tight["budget"]["degraded"] is True,
          str(tight["budget"]))
    check("降级后白名单仍完整",
          set(tight["anchor_vocabulary"]["refs"]) == refs,
          "白名单被削减")

    # 可序列化
    try:
        to_json(pk)
        ok = True
    except Exception:
        ok = False
    check("可序列化为 JSON", ok)
    return pk


def test_anchor(ir, netlist) -> None:
    print("锚点校验")
    index = AnchorIndex.from_design(ir, netlist)
    some_ref = sorted(index.refs)[0]
    some_net = sorted(index.nets, key=lambda n: -len(index.nets[n]))[0]

    good = {
        "rule": "AI.TOPOLOGY",
        "severity": "warning",
        "title": "测试结论",
        "reason": "理由",
        "anchors": {"refs": [some_ref], "nets": [some_net]},
    }
    accepted, rejected, summary = verify_findings([good], index)
    check("合法结论被接受", len(accepted) == 1 and not rejected, f"{summary}")
    check("接受时解析出定位信息",
          accepted and accepted[0].resolved["parts"][some_ref]["partId"],
          str(accepted[0].resolved if accepted else None))

    cases = [
        ("不存在的位号", {"rule": "AI.TOPOLOGY", "anchors": {"refs": ["U999"]}}),
        ("不存在的网名", {"rule": "AI.PARAM", "anchors": {"nets": ["NOT_A_NET"]}}),
        ("没有任何锚点", {"rule": "AI.ANOMALY", "anchors": {}}),
        ("自创规则名", {"rule": "AI.MAGIC", "anchors": {"refs": [some_ref]}}),
        ("非法严重度", {"rule": "AI.INTENT", "severity": "fatal", "anchors": {"refs": [some_ref]}}),
    ]
    for label, raw in cases:
        acc, rej, _ = verify_findings([raw], index)
        check(f"拒绝：{label}", not acc and len(rej) == 1, f"acc={len(acc)} rej={len(rej)}")

    # 混合输入：一条合法 + 一条瞎编
    acc, rej, summary = verify_findings([good, cases[0][1]], index)
    check("混合输入只保留合法结论", len(acc) == 1 and len(rej) == 1, str(summary))
    check("拒绝原因可审计", rej and "不存在的位号" in rej[0].problems[0], str(rej[0].problems if rej else []))

    # 非法结构
    acc, rej, summary = verify_findings("not a list", index)
    check("非数组输入不崩", acc == [] and summary["total"] == 0)

    # 与脚本结论重复
    script = [{"rule": "L0.NEAR_MISS", "message": "引脚 Q4.1 与最近导线端点相距 10 mil"}]
    dup = {"rule": "AI.TOPOLOGY", "title": "引脚 Q4.1 与最近导线端点相距 10 mil",
           "anchors": {"refs": [some_ref]}}
    acc, rej, summary = verify_findings([dup], index, script)
    check("识别出与脚本重复的结论", summary["duplicate"] == 1, str(summary))


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    proj = Project.open(sys.argv[1])
    ir = build_ir(proj)
    netlist = solve(ir)
    findings = [i.to_dict() for i in run_l0(ir, netlist)]
    test_packet(ir, netlist, findings)
    test_anchor(ir, netlist)
    print()
    if FAILED:
        print(f">>> {len(FAILED)} 项失败：{FAILED}")
        return 1
    print(">>> 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
