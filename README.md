# SchemJenny

> 面向立创EDA专业版（LCEDA Pro）的原理图**只读体检** Skill。
> 看得懂、查得出、证得清：先找问题，再证明其余没被动过。

SchemJenny 是一个可直接安装的 Agent Skill。它解析 `.eprj3` 工程，从文件重建网表，按三层规则检查原理图，并支持“AI 审查包 + 锚点校验”的语义审查闭环。

当前版本只做体检，不修改工程，也不做 PCB。

## 能查什么

| 层 | 回答的问题 | 依据 | 结论 |
|---|---|---|---|
| L0 结构 | 真的连上了吗 | 几何 + 从文件重建的网表 | 确定性 error |
| L1 电气常识 | 符合通用设计惯例吗 | 去耦、上拉、复位、LED、电源规则 | 启发式 warning |
| L2 器件契约 | 符合这颗芯片的要求吗 | 器件知识卡（来自手册） | 按卡片可信度分级 |
| AI 语义审查 | 有没有脚本表达不了的异常 | 审查包 + 锚点校验 | 候选问题，需人工确认 |

典型能力：

- 发现 10mil 假连接、引脚落在导线中段、悬空引脚、死路导线。
- 发现网络冲突、电源短路、重复位号、NC 脚被误接。
- 检查去耦电容、I2C 上拉、RESET/BOOT、LED 限流、电源是否有源。
- 按芯片手册检查 `SHDN`、`EN`、`NRST`、`BOOT0`、`VOUT` 电容、分压档位等器件契约。
- 让 AI 只读结构化审查包，结论必须锚定真实位号/网名，编造内容会被拦截。

## 安装

本 Skill 遵循 Agent Skills 规范：只要目录根部有 `SKILL.md`，支持该规范的 Agent 都可以加载。把仓库放入所用 Agent 的 skills 目录：

```bash
git clone https://github.com/gyfisavailable/SchemJenny.git "<agent-skills-dir>/schemjenny"
```

确保 `SKILL.md` 位于 `schemjenny/` 根部。不同 Agent 的 skills 目录位置不同，以所用 Agent 的文档为准。

依赖：**Python 3.10+，只用标准库**，无需安装第三方包。放入后按所用 Agent 的方式重新加载技能。不依赖特定 Agent 的 API，任何能执行 Python 的 Agent 都可以使用。

## 快速开始

```bash
# 基础体检（只读）
python scripts/schcheck.py <工程.eprj3>

# 输出 JSON + Markdown 报告
python scripts/schcheck.py <工程.eprj3> --json report.json --md report.md

# 只跑 L0 结构层
python scripts/schcheck.py <工程.eprj3> --l0-only

# 交 SMT 前：把标注值与料号不符升为警告
python scripts/schcheck.py <工程.eprj3> --bom-mode smt
```

在 Agent 中调用时，建议给脚本绝对路径，例如：

```bash
python "<agent-skills-dir>/schemjenny/scripts/schcheck.py" "D:/board/board.eprj3"
```

## AI 语义审查

不要让 AI 直接读原始 `.esch2`。使用审查包：

```bash
# 1. 导出有界、词汇受控的审查包
python scripts/schcheck.py <工程.eprj3> --packet packet.json

# 2. 让 AI 只根据 packet.json 产出 findings.json
#    每条结论必须带 anchors.refs / anchors.nets

# 3. 合并并做锚点校验
python scripts/schcheck.py <工程.eprj3> \
  --ai-findings findings.json --json report.json --md report.md
```

AI 结论分三种结果：`accepted`（候选，需人工确认）、`rejected`（编造/缺锚点/规则非法）、`duplicate`（与脚本重复）。只有通过锚点校验的结论才会进入报告。

详细格式见 [`references/ai-review.md`](references/ai-review.md)。

## 器件知识卡

L2 的检查条款来自 JSON 知识卡，放在 `scripts/schir/cards/`。遇到没见过的芯片：

```bash
python scripts/schcheck.py <工程.eprj3> --list-missing
```

脚本会列出缺卡芯片并生成 `cards_draft.json`。按手册填写后，人工复核并置 `reviewed: true`，下次体检自动生效。

当前内置：`SGM5100`、`STM32F103C8T6`、`TPS7A2033`、`ADA4937-1`、`LD39050`。

卡片规范、严重度映射与填卡原则见 [`references/device-cards.md`](references/device-cards.md)。

## 结果怎么读

- **error**：优先修。L0 是几何/网表确定性问题；L2 是已复核知识卡明确违反手册要求。
- **warning**：逐条确认。L1 是通用启发式，可能因设计意图而合法。
- **info**：提示性信息。例如手工焊接模式下的“标注值与料号不符”只是 BOM 风险，不是电气缺陷。
- **AI accepted**：候选问题，必须人工确认，不计入确定性验收指标。

两个容易误解的结论：

- `VALUE_MISMATCH` 不是电气缺陷，是 BOM 风险。手工焊接默认只给 info，交 SMT 时用 `--bom-mode smt` 升为 warning。
- `DECOUPLING_UNVERIFIABLE` 表示“电容存在但容值没填，无法核对”，不是“缺少电容”。

## 边界

- 只支持立创EDA专业版 `.eprj3` 工程，不支持 Altium / KiCad。
- 只读，不修改工程文件；当前没有自动改版/写入能力。
- 只做原理图，不做 PCB、SI/PI、热设计或 EMC 仿真。
- 没有知识卡的芯片只做 L0/L1，L2 会提示缺卡。
- AI 只出候选问题，不替代确定性规则，也不替代人工评审。

## 目录结构

```text
SKILL.md                     Skill 入口与工作流
README.md                    安装与简介
LICENSE                      MIT
scripts/
  schcheck.py                体检 CLI
  schir/                     解析、IR、网表、语义、规则、知识卡
    cards/                   内置器件知识卡
references/
  device-cards.md            知识卡规范
  ai-review.md               审查包与锚点校验格式
```

## 设计取舍

- **从文件重建网表，而不是信任 ERC**：几何上差一点点的连接，ERC 查不出来。
- **不把“不一致”都当缺陷**：标注值与料号不符常常是复制器件的设计习惯残留，按 hand/smt 分级。
- **AI 不读原始文件**：审查包有界、词汇受控；结论必须锚定真实图元。
- **知识卡增量积累**：不追求全自动 PDF 解析，每颗芯片一张可评审的卡。
- **不假装知道**：没有卡、没有手册依据时，只提示，不判死。

## License

MIT
