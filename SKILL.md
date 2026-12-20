---
name: schemjenny
description: "Audit, fix, and edit LCEDA Pro (立创EDA专业版) .eprj3 schematic projects for connectivity defects, electrical design issues, and device-specific requirements. This skill should be used when the user asks for 原理图体检 / 自检 / 审查 / 找错, floating pins, net conflicts, decoupling, I2C pull-ups, reset/BOOT, LED current limiting, AI semantic review with anchor validation, controlled fixes with dry-run and rollback, region-scoped schematic editing or new design with component/wire/text placement, netlist-driven schematic design where AI supplies only components and nets while scripts handle placement and wiring, or creating and updating device knowledge cards from datasheets."
agent_created: true
license: MIT
---

# SchemJenny — 原理图体检、修正、区域化编辑与网表驱动设计

## 用途

对已有的立创EDA专业版（LCEDA Pro）工程做体检、受控修正，以及**以功能分区为边界的编辑/设计**。体检只读；修正和编辑默认 dry-run，只有显式 `--apply --yes` 才写入。

| 层 | 回答的问题 | 依据 | 结论性质 |
|---|---|---|---|
| L0 结构 | 真的连上了吗 | 几何 + 从文件重建的网表 | 确定性 error |
| L1 电气常识 | 符合通用设计惯例吗 | 去耦、上拉、复位、LED、电源规则 | 启发式 warning |
| L2 器件契约 | 符合**这颗芯片**的要求吗 | 器件知识卡（来自手册） | 按卡片可信度分级 |
| AI 语义审查 | 有没有脚本表达不了的异常 | 审查包 + 锚点校验 | 候选问题，需人工确认 |
| 一级分区 | 图面上可见的大功能块 | RECT 方框 + 框内 TEXT | 器件归组，不参与电气 |
| 二级分区 | 一级分区内的逻辑布局组 | 不画框；`layout_groups` + 模板槽位 | 模板决定相对位置，脚本算坐标 |
| 受控修正 | 能不能安全地改 | 追加式 ATTR 覆盖 + 写后复验 | 目标问题消失且不新增 |
| 区域化编辑 | 能不能在指定功能块内新建设计 | 区域约束 + 追加图元 + 结构复验 | 新器件/导线/文字落在区域内 |
| 网表驱动设计 | AI 只给器件和网络，能不能自动画到分区 | 设计意图 → 布局/连线脚本 → 网表复验 | 电气连接与期望网表一致 |
| 模板布局 | 相对位置由谁定 | 内置模板槽位 + 朝向求解 + 组间拼装 | 可复现、可评审、可积累 |

核心主张：**先证明“哪里有问题”，再只改该改的，并证明“其余没被动过”。**

**不在本 Skill 范围内**：从手册/图片识别电路（图像 → 网表）。这部分交给别的 skill；
本 Skill 只提供**导入接口**（`schemjenny.circuit/1`，见 `references/circuit-import.md`），
外部识别结果可以直接导入并接入已有的布局/布线管线。

## 开发约定（当前阶段）

- **允许结果不完美**：当前处于开发阶段，不要求每一次都得到"完美不出错"的结果。
  允许最后的结果暴露问题（报错、告警、可读性差、缺件等）——暴露出来再修，
  比为了"一次成功"而隐藏问题更有价值。
- **测试工程可直接改**：`stm32f103c8t6_AIG_copy` 等测试工程就是试验场，
  可以直接在其上修改/写入，**不需要备份**。需要保留回退点时用版本库或临时副本即可。
- **改已有图尽量不动原布局**：对已有原理图做修改时尽量不移动原有器件、不绕动
  原有导线；**新增电路另外找位置**（用模板定朝向与相对位置，在分区内找空位，
  见 `add_group`）。局部重排需专门流程，暂不支持。

## 适用场景

在以下情况使用本 Skill：

- 用户给出 `.eprj3` 工程，要求体检、自检、审查、找错、生成报告。
- 需要检查悬空引脚、10mil 假连接、网络冲突、电源短路、重复位号等连通性问题。
- 需要检查去耦、I2C 上拉、复位/BOOT、LED 限流、电源无源等电气常识问题。
- 需要按芯片手册核对 `SHDN`、`EN`、`NRST`、`BOOT0`、`VOUT` 电容、分压档位等器件契约。
- 需要让 AI 做语义审查，但要求结论必须锚定真实位号/网名、不能编造。
- 需要按图上的功能分区（黑线方框）理解器件归属，或按区域定位修改。
- 需要在指定功能分区内放置元件、放导线、加文字，或新建一个功能分区做新设计。
- 希望 AI 只写“器件 + 网络”的电气意图，由脚本自动摆放、连线、放网名/旗标。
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

# 区域化编辑/设计（默认 dry-run）
python "<skill-dir>/scripts/schemedit.py" "<工程.eprj3>" --spec edit.json

# 执行编辑
python "<skill-dir>/scripts/schemedit.py" "<工程.eprj3>" --spec edit.json --apply --yes

# 现有页放不下：新建一张图页，并在其中画第一个分区框
# 12 脚 → S；21–50 脚 → M；>50 脚 → L
python "<skill-dir>/scripts/schpage.py" "<工程.eprj3>" \
  --title P2 --region "New block" --pins 12 --apply --yes

# 清理工程索引：删孤儿条目 / 同名重复 / 补登记漏索引的页
# （重建图页后 EDA 多出一张同名空白页，根因就是索引里的孤儿条目）
python "<skill-dir>/scripts/schpage.py" "<工程.eprj3>" --prune
python "<skill-dir>/scripts/schpage.py" "<工程.eprj3>" --prune --apply

# 网表驱动设计：AI 只写器件 + 网络，脚本负责摆放/连线
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" --spec design.json
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" --spec design.json --layout-only --apply --yes
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" --spec design.json --apply --yes

# 二级分区模板布局：AI 只把器件分到具名槽位，坐标/朝向/拼装由脚本算
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" --templates
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" --spec design.template.json
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" --spec design.template.json --apply --yes

# 已有电路重新布局（不新建器件，只移动 + 删旧线）
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" --spec design.existing.json --apply --yes

# 按需修改已有原理图（改值/改属性/改网名 + 增删元件 + 断脚/改接，带差量校验；默认 dry-run）
python "<skill-dir>/scripts/schpatch.py" "<工程.eprj3>" --spec patch.json
python "<skill-dir>/scripts/schpatch.py" "<工程.eprj3>" --spec patch.json --apply --yes

# 导入外部识别结果（schemjenny.circuit/1，见 references/circuit-import.md）
python "<skill-dir>/scripts/schimport.py" circuit.json
python "<skill-dir>/scripts/schimport.py" circuit.json --project "<工程.eprj3>" \
    --page Schematic1/P1 --region REG_P1 --out design.json

# 自动一级分区：没有手画 RECT 框时按功能推断分区（默认只推断；--apply 要求框不重叠且页上无框）
python "<skill-dir>/scripts/schpart.py" "<工程.eprj3>" --page Schematic1/P1
python "<skill-dir>/scripts/schpart.py" "<工程.eprj3>" --page Schematic1/P1 --json parts.json
python "<skill-dir>/scripts/schpart.py" "<工程.eprj3>" --page Schematic1/P1 --apply --yes

# 分区规范校验（一级分区框 / design.json 的二级分组；只读，规则见 references/partition-guide.md）
python "<skill-dir>/scripts/schpartition.py" "<工程.eprj3>"
python "<skill-dir>/scripts/schpartition.py" "<工程.eprj3>" --page Schematic1/P3
python "<skill-dir>/scripts/schpartition.py" "<工程.eprj3>" --spec design.json

# 模块接口契约：导出各一级分区的端口（边界网 + 内外引脚 + 对端模块），改完内部后校验
# （见 references/module-interface.md）
python "<skill-dir>/scripts/schmodule.py" "<工程.eprj3>" --page Schematic1/P1 --json contract.json
python "<skill-dir>/scripts/schmodule.py" "<工程.eprj3>" --page Schematic1/P1 --check contract.json

# 通用模块替换（接口保持型）：按 design.json 的写法给新网表，在模块区域内复用布局/布线重建
python "<skill-dir>/scripts/schreplace.py" "<工程.eprj3>" --spec replace.json
python "<skill-dir>/scripts/schreplace.py" "<工程.eprj3>" --spec replace.json --apply --yes

# 分区重建（标准步骤）：自动找更宽松的位置（不重叠分区/器件/导线），
# 当前页放不下就自动新建图页；重建完删旧分区框（接口契约自动校验）
python "<skill-dir>/scripts/schrebuild.py" "<工程.eprj3>" --page 170MSPSADC/P1 --region "Linear regulators"
python "<skill-dir>/scripts/schrebuild.py" "<工程.eprj3>" --page 170MSPSADC/P1 --region "Linear regulators" --apply --yes

# 多板工程：按板过滤 / 多单元大器件（ZYNQ bank）同一颗芯片校验 / 悬空脚设计意图豁免
python "<skill-dir>/scripts/schchip.py" "<工程.eprj3>" --board ZYNQ7020_V1 --ref U7
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --board ZYNQ7020_V1 --waivers waivers.json

# 跨工程“抄电路”：把参考工程图页整页导入目标工程（位号避让/去短接符/改网名/删旧件，默认 dry-run）
python "<skill-dir>/scripts/schcopy.py" "<工程.eprj3>" --spec copy.json
python "<skill-dir>/scripts/schcopy.py" "<工程.eprj3>" --spec copy.json --apply --yes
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
5. **可设计意图的 error（如 `L0.FLOATING_PIN` 悬空脚）走 WAIVER 审查环节**，不要一律当缺陷（未用的复用脚、预留排针空脚等在设计上是成立的）：
   ```bash
   python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --board <板> --waiver-draft waivers.draft.json
   # AI 读草稿（含 pin_names / partId / message）逐条判断：设计上可接受就填 reason / confidence（high/medium/low）
   python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --board <板> --waivers waivers.draft.json
   ```
   命中的 error 降级为 warning（evidence 记 waived / waive_reason / waive_confidence）；剩下的 error 才是要修的。草稿格式 `schema=schemwaivers/1`，`waivers[]` 按 (rule,page,ref,pins) 匹配，`candidates[]` 是逐脚明细供 AI 审查。
6. 需要交付时同时生成 `--json` 和 `--md`；JSON 用于后续处理，Markdown 用于人读。
7. 报告中的每条问题都带规则号、位号/引脚、位置和说明；有分区标签时也会标出所属功能区。不要把“规则没报”当成“设计一定正确”，只说明当前规则集未发现。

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
4. **先自检，再交付**（不需要工程文件）：

```bash
python "<skill-dir>/scripts/schcheck.py" --check-cards
python "<skill-dir>/scripts/schcheck.py" --check-cards --cards <目录>
```

它会逐个报出：结构错误（未知 kind、缺必填参数）、`reviewed: true` 却留 TBD、
`confidence: high` 却没有 `sources`。全部通过时退出码 0，有问题时 1。

5. 复核后把卡片放入 `<skill-dir>/scripts/schir/cards/`（一文件一张卡，文件名用小写料号），
   并将 `reviewed` 置为 `true`。
6. 重新体检，确认新卡只命中预期问题、没有引入误报。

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

## 工作流 E：区域化编辑/设计

修改和新建设计都以功能分区（RECT 黑框）为单位。默认 dry-run，写入仍是追加记录。

1. 先确认目标分区：

```bash
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --regions
```

2. 写一个编辑 spec：

```json
{
  "page": "Schematic1/P1",
  "region": "Linear regulators",
  "operations": [
    {"op": "add_component", "template": "C5", "ref": "C30",
     "value": "1uF", "x": 700, "y": 400},
    {"op": "add_wire", "points": [[680, 400], [660, 400]], "net": "VOUT"},
    {"op": "add_text", "text": "新增去耦", "x": 700, "y": 430}
  ]
}
```

3. 生成计划并审阅：

```bash
python "<skill-dir>/scripts/schemedit.py" "<工程.eprj3>" --spec edit.json
```

4. 执行：

```bash
python "<skill-dir>/scripts/schemedit.py" "<工程.eprj3>" --spec edit.json --apply --yes
```

支持的操作：

- `add_component`：克隆工程里已有元件，放到目标分区；所有引脚必须在分区内。
- `add_wire`：在分区内放水平/垂直导线，可带网名。
- `add_text`：在分区内加文字。
- `add_region`：新建功能分区框，可带标签；后续操作可按标签引用。

验证规则：

- 所有新图元必须在目标分区内。
- 新器件必须能被解析出来，并归入目标分区。
- 新增结构性错误（重复位号、网络冲突、电源短路、NC 被接、引脚落在导线中段）→ 自动回滚。
- 新器件暂时悬空、单端网、无名网络 → 允许，作为“设计进行中”报告，不自动回滚。

如果当前页已经放不下新的分区框，新建一张图页：

```bash
python "<skill-dir>/scripts/schpage.py" "<工程.eprj3>" \
  --title P2 --region "New block" --pins 12 --apply --yes
```

新页会复制源页的图纸/标题栏（SYMBOL + DEVICE + 图片 BLOB）和页面底板，不复制电路内容；分区框是真正的 `RECT`，可以继续用 `schemedit.py` 在同一页上向下叠放。

分区框尺寸按引脚总数分档：

| 档位 | 引脚总数 | 默认尺寸 |
|---|---|---|
| S | ≤20 | 240×180 |
| M | 21–50 | 360×270 |
| L | >50 | 480×360 |

`add_region` 可以直接给 `pins` 让系统选档位并自动找空位；当前页放不下时会提示用 `schpage.py` 新建图页。

### 分区重建：自动选位 / 自动新建图页（标准步骤）

把一个一级分区的内容**重新布局布线**时，不要挤在原分区位置上，用 `schrebuild.py`：

```bash
python "<skill-dir>/scripts/schrebuild.py" "<工程.eprj3>" --page 170MSPSADC/P1 --region "<分区标签>"
python "<skill-dir>/scripts/schrebuild.py" "<工程.eprj3>" --page 170MSPSADC/P1 --region "<分区标签>" --apply --yes
```

- 面积：按分区引脚总数分档（`region_size_for_pins`）× 宽松系数（默认 1.5，`--scale` 可调），且不小于原分区尺寸；
- 位置：在当前页（现有分区并集范围内）按左上优先找不与其他分区/器件/导线重叠的空位；找不到就自动新建图页，建同名大分区；
- 重建走 `schreplace` 同网表流程（同 ref 模板 + 端口网名 + 内部无名网临时名，13 类悬空单脚不入网表）；
- 完成后自动删旧分区框；同页重建的新分区标签带 `(重建)` 后缀（避免重名），新页沿用原标签；
- 写后校验模块接口契约与网表，失败恢复原页文件。

新页支持分区框、文字，以及跨页克隆元件和电源旗标（自动复制 SYMBOL / DEVICE / FOOTPRINT / BLOB 子文档）。

明确不支持：移动/删除已有元件、自动布线、斜线导线、从零创建符号/封装、跨分区自动连线。详细 spec 与限制见 `references/edit-workflow.md`。

## 工作流 F：网表驱动设计（AI 只做电路设计）

放置元件和布线不应该让 AI 逐条写坐标。这条分工参考 yolopcb 的 `sch_build / sch_layout / label_connect`。正确分工：

```text
AI：器件 + 引脚 + 网络 + 分区意图
脚本：分区尺寸、摆放、旋转、stub、网名、旗标、写入、网表复验
```

`design.json` 示例：

```json
{
  "page": "Schematic1/P2",
  "region": "LED Test",
  "components": [
    {"ref": "LED1", "template": "POWER"},
    {"ref": "R101", "template": "R10", "value": "1k"}
  ],
  "nets": {
    "3V3": ["R101.2"],
    "GND": ["LED1.1"],
    "LED1_A": ["LED1.2", "R101.1"]
  }
}
```

```bash
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" --spec design.json
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" --spec design.json --layout-only --apply --yes
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" --spec design.json --apply --yes
```

脚本行为：

- 检查分区尺寸（S/M/L 按引脚总数）；
- 克隆模板并跨页复制符号/封装/BLOB；
- 模式识别：去耦、晶振、LED 支路、上拉/下拉、排针、稳压器；
- 引脚对齐布局（`scripts/schir/grouplayout.py`）：布局为布线服务，不再「按类型摆器件、再让布线器去连」，而是把「连接脚与伙伴脚同轴」当硬约束去摆。主芯片固定在分区中部偏上、排针贴边引脚朝内、芯片电源旗标先占槽；其余器件按 `layout_groups` 逐个放置，每放一个都枚举 `旋转 × 镜像 × 方向 × 间距`，让信号脚落在伙伴脚的出线方向上（0 折直连优先，其次 1 折 L 形，侧向出线允许但记代价）；代价 = 折弯 + 侧向出线 + 线长 + 重叠 + 越界 + 挡住直连 + 压别人引脚 + 与已规划连线交叉；锚点必须落在分区内（写入层按锚点校验归属）；无信号连接的器件（去耦、纯电源件）最后排成一行贴在芯片下方；
- 多候选 + 实际布线评分：布局对「连接脚间距」很敏感（贪心 + 离散候选），所以不靠手调权重——`LAYOUT_GAP_PRESETS` 里每组间距都真跑一遍布线，按 `断网数 → 网名标签数 → 交叉数 → 折弯数 → 线长` 取最优；断网权重远高于其它项；
- 混合布线 wire-first：先布信号、后放电源；二级分区内部尽量用导线，跨组的长连接（span >260）优先用网名；直连导线不写网名，电源线也不写网名（旗标承担网络名）；两脚信号网优先直连/L/Z，同轴被挡时向两侧绕行；三脚以上信号网走 trunk——「一条主干 + 每脚一条支线」，主干候选避开引脚出线通道，失败退 Prim 生成树，再失败才退回 stub + 网名；主干在每个分支落点处打断成顶点（连通性求解器只按顶点坐标并网，落在导线中段不算节点），导线也在同网引脚/同网交点处自动打断；导线只避开器件本体（引脚包围盒内缩 8），不避开外扩 10 的占位框；电源脚只在很近时合并成小总线，其余就近放旗标；网名标签先严格（文字不压任何导线）再退宽松，stub 兜底路径同样过碰撞检查；
- 写入后按“谁和谁连在一起”比对期望网表，网络被拆开或短接就回滚。

详细 schema、模式库、边界和下一步见 `references/design-workflow.md`。

## 工作流 I：二级分区模板布局（推荐）

旧路线让脚本自己求解布局（`grouplayout.py` 的代价函数贪婪求解）。它在小组上有效，
但遇到 48 脚芯片 + 20 脚排针时候选空间爆炸，只能靠拍脑袋定权重：改一个权重，
另一个组就变差，且不可复现、不可评审。新路线把「相对位置」从算法里拿出来，
变成可读、可评审、可积累的模板：

```text
AI：选模板 + 把器件分配到具名槽位
脚本：槽位 -> 坐标；枚举朝向让引脚朝对方向；组间按 place 拼装；布线；复验
```

```bash
# 列出内置模板与槽位（JSON）
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" --templates
```

```json
{
  "page": "Schematic1/P5", "region": "MCU Test", "layout_mode": "template",
  "components": [{"ref": "U101", "template": "U1"}, {"ref": "Y101", "template": "Y1"}],
  "nets": {"OSC_IN": ["C101.1", "U101.5", "Y101.1"], "GND": ["C101.2", "U101.8"]},
  "layout_groups": [
    {"label": "MCU 核心", "template": "chip_core", "place": "center", "slots": {"U101": "chip"}},
    {"label": "晶振", "template": "crystal_2pin", "place": "left",
     "slots": {"Y101": "xtal", "C101": "cap", "C102": "cap"}}
  ]
}
```

要点：

- `layout_mode` 可省略；出现 `slots` 或模板名时自动走模板路线，老 spec 行为不变。
- `layout_mode: existing` 表示**沿用已存在器件但重新布局**（器件全标 `existing: true`）：
  有 `layout_groups` 走模板，没有则退回脚本布局。产出 `move_component` 而非
  `add_component`，并自动删掉原本接在被移器件引脚上的旧导线——
  否则旧线端点留在旧坐标，新引脚压在别的线上会触发致命规则 `PIN_ON_SEGMENT`。
  不加 `layout_mode` 的 `existing: true` 仍是「位置不动，只补布线」。
  > 引脚偏移一律取 `Pin.local_x/local_y`（符号定义值），**不要从页面绝对值反推**：
  > 页面坐标被归到 0.5 网格，反推带 0.3 误差，会让引脚落在导线中段、整页回滚。
- `layout_mode: rebuild` = **重建一个一级分区**，spec 不必区分新旧器件：
  内部先 `clear_region` 清空整个分区（区内器件/导线/旗标），再按新布局重放。
  同一份 spec 连跑两次都成立。只碰目标分区，同页其它分区一字不动。
  `clear_region` 也可单独当编辑操作使用：`{"op": "clear_region", "region": "...", "keep_refs": []}`。
  删导线的判据是**全部顶点在分区内**；有顶点越界的线跳过并 warning（那是跨区连线）。
- `members` 可省略，从 `slots` 反推；`slots` 支持 `位号->槽位`、`槽位->位号(可数组)`、数组三种写法。
- 模板的 `topology` 决定组内怎么摆（**注册表机制**，新增形态不必改分派代码）：
  - `slots`（默认）：槽位坐标 / `after`+`side` 相对关系决定位置；
  - `series_parallel`：从**网表**推串并联树，按**引脚级**对齐摆放（复位、分压、RC 滤波、晶振）。
    写这类模板只需要声明成员与 `aim`，拓扑由脚本从 `nets` 推导，AI 不需要说"这是串联"。
    组内**没有电源网**的网络（晶振 Pi 网络）走「信号链端点推断」：汇端取 GND、
    源端取连接数最多的信号网，所以不必写死 `source="OSC_IN"`——真实电路的晶振网
    常常一个网名都没有。`Slot.role`（`series` / `shunt`）让脚本按**网络角色**认领器件，
    不看位号前缀，AI 只列 `members` 即可。
    `shunt_attach=True` 让分路件（一端接 GND）**挂在节点旁**而不是沿主轴堆下去——
    Pi 网络的 C2 挂 OSC_OUT 节点，两条接口线才各自同高。晶振组可用 `zone`
    单独成区、离芯片远一点，远距离连接会自动改用网名。
  - `osc_4pin_passive`：**四脚无源晶振**（2 电极脚 + 2 外壳地脚，对角分布），
    每电极一颗负载电容到 GND。电极位置从网表推，不按引脚号写死。
  - `osc_4pin_active`：**四脚有源晶振**（VCC/GND/OUT/EN），左电源右输出。
    源端匹配电阻与电源去耦电容都是**可选件**，缺席不报错；
    使能脚接地/拉高/悬空由设计决定，模板只保证它有朝外空间，不替设计者做主。
  - `chip_container`：**芯片容器**，子块写在 `children` 里（与 `layout_groups` 同构，可嵌套任意模板）。
    侧位自动分配：有信号脚按芯片脚所在侧，只接电源/悬空的按 `power_place`（`keep` 保持原位 / `below` 芯片下方）。
    优先级抢占 + 就近降级：高的先挑理想位置（贴芯片、对齐接口脚），被占就滑开、换外圈、换侧，
    **四侧平等参与且空侧优先**（对外走网名，放哪侧都电气正确；挤在同一侧会把导线缠成一团）。
    子块可用 `rotate: 90` 整体换向（晶振转竖直正对芯片脚），排针会自动转向芯片。
    子块朝向**自动**按「接口脚最贴芯片」选（晶振本体因此总在内侧、电容在外侧）；
    排针只翻 180° 不参与四向旋转；只接电源的子块一律不转。
  - `bridge_4arm`：从**网表**推四臂桥角色，摆成「两中点左右、两轨上下、横臂水平」的矩形
    （惠斯通电桥、整流桥、H 桥）。这类结构**不可串并联约简**，必须独立 solver。
    模板 `requires_slots=False`：五个器件的角色全部由网表推导，AI 只列 `members`。
    中点可以是**无名网络**（`net_groups` 用 `unnamed#k` 兜底），不要求先手工命名。
  - 每种 solver 都返回统一的 `Fragment`（comps + bbox + `anchors`），
    `anchors` 是「网络 -> 该网在本片段内的引脚坐标」。**这是模板能被上层模板调用的前提**：
    父模板拿到子块的锚点，才能把「子块某网引脚」对准「父块某引脚」，
    而不是只能按包围盒中心对齐。新增 `bridge` 等形态时，写一个 solver 注册即可。
- 槽位用**语义**写朝向要求（`aim: {"gnd": "down"}`、`{"power": "up"}`、`{"pins": "left"}`），
  真实引脚号由脚本按网表反查——AI 不需要知道符号内部排布。
- 组间拼装按「与芯片共享的信号网数」决定内圈/外圈，同侧多组向外叠层，
  并沿自由轴滑动让接口脚同高（OSC_IN 的电容脚对齐 MCU 的 OSC_IN 脚）。
- 未知模板/槽位、成员漏分配、非 repeat 槽位塞多件一律报错并列出可用槽位，不静默降级。
- `series_parallel` 只接受两脚件；无法约成两端网络时报错并提示改用 `slots`。

详见 `references/layout-templates.md`。

## 工作流 G：电路语义层原型（只读）

老师建议的第二阶段核心是“先理解电路，再规划布局”。当前原型：

```bash
python "<skill-dir>/scripts/schsemantic.py" "<工程.eprj3>" \
  --page Schematic1/P5 --partition "MCU Test" --outdir probe/semantic
```

输出：

- `semantic.json`：元件角色、功能模块、分区归属、模块连接；
- `layout_intent.json`：模块相对位置、关键器件关系、硬/软约束。

特点：

- 只读，不写 EDA 文件；
- 不输出绝对坐标，只输出 `left/right/below/near/edge` 等相对关系；
- 模块识别先由规则/模式完成，AI 只负责歧义确认；
- 低置信度结果保留 `confidence/evidence`，不强行套模板。

详细 schema、审核器和后续路线见 `references/semantic-layer.md`。

## 工作流 H：设计阶段选型，放置阶段消费

器件搜索属于**电路设计/网表阶段**，不属于放置阶段。

```text
design.json（lcsc/query）
  → schlib.py 解析库器件 + 引脚 + 几何
  → design.resolved.json
  → 布局/布线
  → schplace.py --resolved 放置
```

```bash
# 设计阶段：解析器件库，校验引脚
python "<skill-dir>/scripts/schlib.py" \
  --project "<工程.eprj3>" --spec design.json --apply

# 设计+放置+布线：schdesign 自动分两阶段
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" \
  --spec design.resolved.json --apply --yes

# 也可单独放置一个已解析库器件
python "<skill-dir>/scripts/schplace.py" \
  --project "<工程.eprj3>" --page P5 \
  --resolved design.resolved.json --ref R900 \
  --x 100 --y 300 --apply --yes
```

前面 `schplace.py --query/--lcsc` 只保留作临时搜索调试。
详见 `references/library-placement.md`。

## 工作流 J：跨工程“抄电路”（导入参考页并改造）

从已有工程里搬现成的功能块（电源、射频前端、接口、MCU 核心……）比自己从零画可靠。
`schcopy.py` 把这件事做成一条可复验的流程：新建目标页 → 拷内嵌符号/封装文档 →
位号避让重排 → 页内变换（改值 / 去网络短接符 / 删器件 / 改网名）→ 目标页改造
（删旧器件 / 改网名 / 按引脚改网）→ 写后连通性复验。

1. 写 `copy.json`（格式见 `references/copy-workflow.md`）：`source` 指向参考工程，
   `pages[]` 列出要导入的源页与新页标题，`target[]` 列出目标工程已有页要做的改造。
2. 先 dry-run 看计划：会新建几页、位号怎么改、每页删多少短接符/器件、改多少网名。
3. 确认后 `--apply --yes`；写前自动整目录备份，写后自动复验（连通分组 + 冲突数）。
4. 复验不过会返回非 0，按 `report["verify"]` 的 `split` / `conflict_names` 排查。

```bash
python "<skill-dir>/scripts/schcopy.py" "<工程.eprj3>" --spec copy.json
python "<skill-dir>/scripts/schcopy.py" "<工程.eprj3>" --spec copy.json --apply --yes
python "<skill-dir>/scripts/schcopy.py" "<工程.eprj3>" --spec copy.json --json report.json
```

要点：

- **spec 里写源位号**：页内变换（`set_values` / `drop_refs`）在重编号之前执行。
- **位号整组重编**：某个前缀只要与目标撞号，该前缀全部按「目标最大号 + offset」重排；
  `Unique ID` 与记录 id 同步重编，避免与目标页撞 id。
- **短接符（Short-Symbol）**：源工程用它把两条网名并网；导入后 `strip_ties` 删掉它，
  只碰短接符的网名 stub 整根删，其余导线只在「剪完还挂得上器件/旗标、网名不丢」时剪。
- **网名映射是全局字符串替换**：跨页连接靠同名网，涉及多页的网名每页都要写。
- **只改原理图**，不碰 PCB；改完需在 EDA 里同步。

详见 `references/copy-workflow.md`。

## 工作流 K：分区规范（一级 / 二级）

重建或新设计前，先按 `references/partition-guide.md` 定分区，再由脚本校验：

- **一级分区**（图面 `RECT` 框）：可独立命名、重建、复用的功能块。一区一核心；
  去耦/晶振/复位/上下拉随主芯片；电源按变换级划分；每区典型 5–40 件（>60 拆）、
  每页 ≤6 区；命名用功能名（`1V8 降压`、`AD9361 射频`），不用 `区1`/`左区`/`所有电容`。
- **二级分区**（`layout_groups` + 模板）：一级区内部围绕子电路/拓扑的布局组。
  一组一模板；一级区恰好一个 `place: center` 中心组；一级区内每个器件恰好属于一个组；
  `members` 与 `slots` 一致；组名不重复、不与一级区同名；不按器件类型分组。
- **先分区，再器件和网络**；重建时保留已有的一级区边界，只重排区内。
- 正式 spec 写 `"partition_policy": "strict"`：未分组、占位命名、纯器件类型命名、
  无中心组、组数/分区数超阈值、缺模板等规范类 warning 升级为 error，spec 不合格时
  `schdesign` 拒绝生成计划。
- `schdesign` / `schrebuild` 的计划阶段自动跑 spec 级校验；已有工程用 `schpartition.py` 检查。

```bash
python "<skill-dir>/scripts/schpartition.py" "<工程.eprj3>"
python "<skill-dir>/scripts/schpartition.py" "<工程.eprj3>" --page Schematic1/P3
python "<skill-dir>/scripts/schpartition.py" "<工程.eprj3>" --spec design.json
```

详见 `references/partition-guide.md`。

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
- **修正/编辑必须显式确认**：`schfix.py` / `schemedit.py` 默认 dry-run；`--apply` 必须同时给 `--yes`。
- **编辑以分区为边界**：新增器件、导线、文字都必须落在目标 RECT 内；跨分区不自动连线。
- **AI 不写几何**：网表驱动设计只接受器件/网络，坐标、旋转、导线折点由脚本算。
- **不猜设计意图**：悬空脚、网络冲突、缺器件不自动改；没有目标网络就不连线。
- **功能框不是电路**：`RECT` 只用于器件归组，绝不参与连通性求解；不要把它当导线。
- **写后必须复验**：修正要求目标问题消失且不新增 error/warning；编辑只回滚结构性错误，允许设计中的悬空。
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
  schemedit.py              区域化编辑/设计 CLI（默认 dry-run）
  schpage.py                新建图页 CLI（默认 dry-run）
  schcopy.py                跨工程“抄电路” CLI（默认 dry-run）
  schpartition.py           分区规范校验 CLI（只读）
  schdesign.py              网表驱动设计 CLI（默认 dry-run）
  schsemantic.py            语义 IR + 布局意图 CLI（只读）
  schlib.py                 设计阶段库解析（lcsc/query → resolved）
  schplace.py               放置 CLI（消费 resolved，EDA API）
  schir/
    logdoc.py               .eprj3 行式日志解析与状态还原
    project.py              工程索引 / 图页发现
    ir.py                   中立中间表示（含功能分区）
    conn.py                 连接性求解
    semantics.py            引脚角色 / 器件类型 / 值解析
    packet.py               审查包
    anchor.py               AI 结论锚点校验
    cards.py                知识卡加载 / 校验 / 骨架
    fix.py                  修正计划 / 复验回滚
    edit.py                 区域化编辑计划 / 克隆元件 / 放线 / 新建分区
    design.py               网表驱动布局 / 模式编排 / 网表复验
    patterns.py             去耦 / 晶振 / LED 支路 / 排针等模式识别
    templates.py            二级分区布局模板 / 槽位分配 / 朝向求解 / 组间拼装
    router.py               wire-first 混合布线 / 电源轨 / 标签回退
    writer.py               `.esch2` 追加写入公共工具
    pagecopy.py             跨工程图页导入 / 位号避让 / 短接符处理 / 写后复验
    partition_rules.py      分区规范校验（一级分区框 / 二级 layout_groups）
    checks/                 L0 / L1 / L2 规则与报告
    cards/                  内置知识卡
references/
  device-cards.md           知识卡规范与工作流
  ai-review.md              审查包与 findings 格式
  fix-workflow.md           受控修正、写入语义与回滚
  edit-workflow.md          区域化编辑 spec、操作与限制
  layout-templates.md       二级分区布局模板、槽位语义、组间拼装与实测
  copy-workflow.md          跨工程“抄电路” spec、导入规则与复验
  partition-guide.md        分区规范：一级/二级分区规则、命名、阈值与规则速查
```

## 内置知识卡

`scripts/schir/cards/` 下内置 **61 张**器件知识卡（运放/比较器/LDO/DC-DC/MCU/USB 转串口/RS-485/CAN/电平转换/传感器/ADC 等），其中 57 张来自常用器件资料卡整理，其余 4 张为原有（ADA4937-1、LD39050、SGM5100、TPS7A2033）。清单见 `scripts/schir/cards/README.md`，可继续增量添加；用 `python scripts/schcheck.py --check-cards` 校验。

## 参考

- 安装与项目简介：`README.md`
- 知识卡规范：`references/device-cards.md`
- AI 审查格式：`references/ai-review.md`
- 受控修正：`references/fix-workflow.md`
- 区域化编辑：`references/edit-workflow.md`
- 网表驱动设计：`references/design-workflow.md`
- 外部电路识别结果的导入接口：`references/circuit-import.md`
- 已有原理图的按需修改与差量校验：`references/patch-workflow.md`
- 跨工程“抄电路”：`references/copy-workflow.md`
- 分区规范（一级/二级）：`references/partition-guide.md`
- 许可证：MIT
