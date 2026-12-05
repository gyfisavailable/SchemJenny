---
name: schemjenny
description: "Audit and safely fix LCEDA Pro (立创EDA专业版) .eprj3 schematic projects for connectivity defects, electrical design issues, and device-specific requirements. This skill should be used when the user asks for 原理图体检 / 自检 / 审查 / 找错, floating pins, net conflicts, decoupling, I2C pull-ups, reset/BOOT, LED current limiting, AI semantic review with anchor validation, controlled fixes with dry-run and rollback, or creating and updating device knowledge cards from datasheets."
agent_created: true
license: MIT
---

# SchemJenny — 原理图体检与受控修正

## 用途

对已有的立创EDA专业版（LCEDA Pro）工程做体检，并支持**受控修正**。体检只读；修正默认 dry-run，只有显式 `--apply --yes` 才写入。

| 层 | 回答的问题 | 依据 | 结论性质 |
|---|---|---|---|
| L0 结构 | 真的连上了吗 | 几何 + 从文件重建的网表 | 确定性 error |
| L1 电气常识 | 符合通用设计惯例吗 | 去耦、上拉、复位、LED、电源规则 | 启发式 warning |
| L2 器件契约 | 符合**这颗芯片**的要求吗 | 器件知识卡（来自手册） | 按卡片可信度分级 |
| AI 语义审查 | 有没有脚本表达不了的异常 | 审查包 + 锚点校验 | 候选问题，需人工确认 |
| 功能分区 | 这组器件属于哪个功能块 | RECT 方框 + 框内 TEXT | 器件归组，不参与电气 |
| 受控修正 | 能不能安全地改 | 追加式 ATTR 覆盖 + 写后复验 | 目标问题消失且不新增 |

核心主张：**先证明“哪里有问题”，再只改该改的，并证明“其余没被动过”。**

## 适用场景

在以下情况使用本 Skill：

- 用户给出 `.eprj3` 工程，要求体检、自检、审查、找错、生成报告。
- 需要检查悬空引脚、10mil 假连接、网络冲突、电源短路、重复位号等连通性问题。
- 需要检查去耦、I2C 上拉、复位/BOOT、LED 限流、电源无源等电气常识问题。
- 需要按芯片手册核对 `SHDN`、`EN`、`NRST`、`BOOT0`、`VOUT` 电容、分压档位等器件契约。
- 需要让 AI 做语义审查，但要求结论必须锚定真实位号/网名、不能编造。
- 需要按图上的功能分区（黑线方框）理解器件归属，或按区域定位修改。
- 遇到知识卡未覆盖的芯片，需要从数据手册整理新卡。

不适用：

- Altium、KiCad 等其他 EDA 格式。
- PCB 布局布线、信号完整性、热设计、EMC 仿真。
- 从零生成新原理图；当前只支持有限的两类受控修复。
- 没有 `.eprj3` 工程、只有截图或 PDF 原理图的情况。

## 安装

本 Skill 遵循 Agent Skills 规范：只要目录根部有 `SKILL.md`，支持该规范的 Agent 都可以加载。将仓库放入所用 Agent 的 skills 目录，目录名建议与 `name` 一致：

```bash
git clone https://github.com/gyfisavailable/SchemJenny.git "<agent-skills-dir>/schemjenny"
```

不同 Agent 的 skills 目录位置不同，以所用 Agent 的文档为准。Windows 同理，放到该 Agent 配置的 skills 目录下即可。

依赖：**Python 3.10+，只用标准库**，不需要 `pip install`。放入后按所用 Agent 的方式重新加载技能。

本 Skill 不调用任何 Agent 专有 API，只通过 Python 脚本读写本地文件；任何能执行 Python 的 Agent 都可以使用。

下文用 `<skill-dir>` 表示包含本 `SKILL.md` 的目录。所有命令都从任意工作目录执行，只要给脚本绝对路径。

## 核心命令

```bash
# 基础体检（只读）
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>"

# 输出 JSON + Markdown 报告
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" \
  --json report.json --md report.md

# 只跑 L0 结构层（最快，适合先确认连通性）
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --l0-only

# 只列出功能分区（RECT 方框）及分区内的器件
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --regions

# BOM 口径：手工焊接 / SMT 贴片 / 不检查
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --bom-mode hand
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --bom-mode smt
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --bom-mode off

# 导出 AI 审查包
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --packet packet.json

# 合并 AI 结论（先做锚点校验）
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" \
  --ai-findings findings.json --json report.json --md report.md

# 列出缺知识卡的芯片，并生成骨架 cards_draft.json
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --list-missing

# 生成修正计划（默认 dry-run，不写文件）
python "<skill-dir>/scripts/schfix.py" "<工程.eprj3>"

# 执行修正（必须显式确认）
python "<skill-dir>/scripts/schfix.py" "<工程.eprj3>" --apply --yes

# 只执行某一项
python "<skill-dir>/scripts/schfix.py" "<工程.eprj3>" --apply --yes --only fix-01
```

`schcheck` 退出码：`0` 无 error；`1` 存在 error（`--strict` 时 warning 也算）；`2` 参数或读取错误。

## 工作流 A：常规体检

1. 确认输入是 `.eprj3` 工程索引，不是单个 `.esch2`。
2. 先跑基础体检。脚本会自行发现图页、解析 `.esch2`、重建网表，不依赖 EDA API 或官方网表。
3. 如果工程里有功能分区方框，先跑 `--regions` 看清每个区域包含哪些器件；报告和审查包也会带分区信息。
4. 按严重度处理：
   - **error**：优先修。L0 error 是几何/网表确定性问题；L2 error 是已复核知识卡明确违反手册要求。
   - **warning**：逐条确认。L1 是通用启发式，可能因设计意图而合法；L2 warning 可能来自未复核或中低置信卡片。
   - **info**：提示性信息，不代表缺陷。例如手工焊接模式下的标注值/料号不一致。
5. 需要交付时同时生成 `--json` 和 `--md`；JSON 用于后续处理，Markdown 用于人读。
6. 报告中的每条问题都带规则号、位号/引脚、位置和说明；有分区标签时也会标出所属功能区。不要把“规则没报”当成“设计一定正确”，只说明当前规则集未发现。

## 工作流 B：AI 语义审查

脚本覆盖不了所有情形，但 AI 会编。必须使用“审查包 → AI 结论 → 锚点校验”的闭环，**不要让 AI 直接读原始 `.esch2`**。

1. 导出审查包：

```bash
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --packet packet.json
```

2. 只阅读 `packet.json`。包内已经给出器件、网络、引脚角色、脚本结论和 `anchor_vocabulary`（允许引用的位号与网名白名单）。
3. 产出 `findings.json`，格式如下：

```json
{
  "findings": [
    {
      "rule": "AI.TOPOLOGY",
      "severity": "warning",
      "title": "VCM 网络两侧同名但未连通",
      "reason": "U1 的 VCM 输出只连到 C6 和测试点，U2 的 VOCM 在另一条同名网络上，二者没有电气连接。",
      "anchors": {
        "refs": ["U1", "U2"],
        "nets": ["VCM"]
      }
    }
  ]
}
```

硬性要求：

- `rule` 只能是 `AI.TOPOLOGY`、`AI.PARAM`、`AI.INTENT`、`AI.ANOMALY`。
- `severity` 只能是 `error`、`warning`、`info`。
- `anchors` 至少包含一个真实 `ref` 或 `net`，且必须来自 `anchor_vocabulary`。
- 不要重复 `script_findings` 中已有的问题；重复项会被标记为 `duplicate`。
- 只陈述审查包内能支持的事实。需要手册才能裁定的问题，交给 L2 知识卡或明确标为“需查手册”。

4. 合并并校验：

```bash
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" \
  --ai-findings findings.json --json report.json --md report.md
```

5. 解读结果：
   - `accepted`：锚点有效，作为**候选问题**展示，必须标注“需人工确认”，不能计入确定性验收指标。
   - `rejected`：编造位号/网名、规则名非法、缺少锚点等，不进入报告，但保留供审计。
   - `duplicate`：与脚本结论重复，单独计数。
   - 如果 AI 结论与数据手册冲突，**以手册和知识卡为准**。

详细格式与校验规则见 `references/ai-review.md`。

## 工作流 C：新芯片知识卡

遇到 L2 未覆盖的芯片时，按以下步骤增量积累，不要凭猜测填卡。

1. 列出缺卡并生成骨架：

```bash
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --list-missing
```

脚本会在工程同目录生成 `cards_draft.json`，其中引脚已归类，结论位置为 `TBD`。

2. 阅读芯片数据手册，把每条可执行约束填进 `requirements`。支持六种条款：

| kind | 参数 | 检查内容 |
|---|---|---|
| `control_level` | `pin`, `expect: low\|high` | 控制脚必须处于指定电平 |
| `pull` | `pin`, `direction: up\|down` | 需要上拉或下拉 |
| `decoupling` | `pin`, `min`, `to` | 引脚网络需要 ≥min 的电容接到 `to` |
| `pin_to_pin` | `pin`, `other` | 同芯片两脚必须同网 |
| `no_connect` | `pin` | 引脚必须悬空 |
| `level_ratio` | `pin`, `allowed`, `tolerance` | 分压比必须落在允许档位 |

3. 填写 `sources`，指向手册章节、页码或用户确认记录。没有来源就不要写 `confidence: high`。
4. 人工复核后，把卡片放入 `<skill-dir>/scripts/schir/cards/`（或用 `--cards <目录>` 指定自定义目录），并将 `reviewed` 置为 `true`。
5. 重新体检，确认新卡只命中预期问题、没有引入误报。

卡片完整规范、严重度映射和填卡原则见 `references/device-cards.md`。

## 工作流 D：受控修正

修正不是让 AI 重画，而是受约束的图元级覆盖。默认只生成计划，不写文件。

1. 先体检，确认问题与知识卡依据。
2. 生成修正计划：

```bash
python "<skill-dir>/scripts/schfix.py" "<工程.eprj3>" --json fix-plan.json
```

3. 审阅计划中的 `operations` 与 `skipped`：
   - `risk=low`：只改网络归属，不新增/删除器件。
   - `risk=medium`：修改已有器件值，可能影响 BOM。
   - `skipped`：没有设计意图或当前修正器不处理的问题，**不要强行自动改**。
4. 建议先在工程副本上执行：

```bash
python "<skill-dir>/scripts/schfix.py" "<副本.eprj3>" --apply --yes
```

5. 写入前自动备份；写入后重跑 L0/L1/L2。目标问题必须消失，且不能新增 error/warning，否则自动回滚。
6. 当前支持两类修复：
   - `SET_FLAG_NET`：控制脚被错误上拉到电源时，把局部电源旗标改到 GND（例如 SHDN 上拉改下拉）。
   - `SET_VALUE`：已有电容接法正确但容值低于知识卡下限时，把值提高到下限。

明确不自动处理：悬空排针/测试点、网络冲突、电源短路、引脚落在导线中段、需要新增器件或走线的修复。它们会进入 `skipped` 并说明原因。

详细操作类型、写入语义和回滚条件见 `references/fix-workflow.md`。

## 结果解读

### 严重度

| 来源 | error | warning | info |
|---|---|---|---|
| L0 | 确定性连通性缺陷 | — | 无名网络/悬空导线提示 |
| L1 | — | 通用电气常识问题 | 手工焊接下的 BOM 提示 |
| L2 | 已复核 + high 置信条款 | 已复核 medium/low、未复核 high/medium | 未复核 low |
| AI | 不应直接当 error 使用 | 候选问题，需人工确认 | 候选提示 |

### 常见规则

- **L0**：`PIN_ON_SEGMENT`（引脚落在导线中段）、`NEAR_MISS`（悬空脚附近有导线端点）、`FLOATING_PIN`（未连接或只连死路）、`NET_CONFLICT` / `POWER_SHORT`（同一连通分量多个网名）、`ORPHAN_PART`、`DUP_DESIGNATOR`、`NO_DESIGNATOR`、`NC_CONNECTED`、`SINGLE_PIN_NET`、`DANGLING_WIRE`、`UNNAMED_NET`。
- **L1**：`DECOUPLING_MISSING`、`I2C_NO_PULLUP`、`RESET_BOOT_FLOATING`、`LED_NO_RESISTOR`、`POWER_NET_NO_SOURCE`、`CONTROL_PIN_HELD_OFF`、`VALUE_MISMATCH`。
- **L2**：`CONTROL_LEVEL`、`PULL`、`DECOUPLING`、`DECOUPLING_UNVERIFIABLE`、`PIN_TO_PIN`、`NO_CONNECT`、`LEVEL_RATIO`。

### 两个容易误解的结论

- `VALUE_MISMATCH` 不是电气缺陷，是 BOM 风险。它通常来自“复制已有阻容器件再改设计值”的习惯；手工焊接默认只给 info，交 SMT 时用 `--bom-mode smt` 升为 warning。
- `DECOUPLING_UNVERIFIABLE` 表示“电容存在但容值没填，无法核对”，不是“缺少电容”。不要把它改写成缺件结论。

## 重要约束

- **体检只读**：`schcheck.py` 不修改工程。
- **修正必须显式确认**：`schfix.py` 默认 dry-run；`--apply` 必须同时给 `--yes`。
- **不猜设计意图**：悬空脚、网络冲突、缺器件不自动改；没有目标网络就不连线。
- **功能框不是电路**：`RECT` 只用于器件归组，绝不参与连通性求解；不要把它当导线。
- **写后必须复验**：目标问题未消失或新增 error/warning，自动用备份回滚。
- **不喂原始文件给 AI**：审查包才是有界、词汇受控的输入。
- **不把 AI 结论当判决**：AI 结论必须经过锚点校验，并标注人工确认；AI 候选不是修正输入。
- **不凭猜测写卡**：知识卡结论必须来自手册/实测/用户确认；不确定就留 `TBD` 或低置信。
- **不承诺全覆盖**：没有知识卡的芯片只做 L0/L1；规则集之外的问题可能漏检。
- **不做 PCB**：本 Skill 只处理原理图工程文件。

## 文件结构

```text
SKILL.md                    本文件
README.md                   GitHub 安装与简介
LICENSE                     MIT
scripts/
  schcheck.py               体检 CLI（只读）
  schfix.py                 修正 CLI（默认 dry-run）
  schir/
    logdoc.py               .eprj3 行式日志解析与状态还原
    project.py              工程索引 / 图页发现
    ir.py                   中立中间表示
    conn.py                 连接性求解
    semantics.py            引脚角色 / 器件类型 / 值解析
    packet.py               审查包
    anchor.py               AI 结论锚点校验
    cards.py                知识卡加载 / 校验 / 骨架
    fix.py                  修正计划 / 追加写入 / 复验回滚
    checks/                 L0 / L1 / L2 规则与报告
    cards/                  内置知识卡
references/
  device-cards.md           知识卡规范与工作流
  ai-review.md              审查包与 findings 格式
  fix-workflow.md           受控修正、写入语义与回滚
```

## 内置知识卡

当前包含：`SGM5100`、`STM32F103C8T6`、`TPS7A2033`、`ADA4937-1`、`LD39050`。卡片位于 `scripts/schir/cards/`，可继续增量添加。

## 参考

- 安装与项目简介：`README.md`
- 知识卡规范：`references/device-cards.md`
- AI 审查格式：`references/ai-review.md`
- 受控修正：`references/fix-workflow.md`
- 许可证：MIT
