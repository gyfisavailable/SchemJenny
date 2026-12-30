# 分区规范：一级分区与二级分区

分区不是装饰。一级分区决定**图面上可读、可评审、可重建、可复用**的功能边界；
二级分区决定**一级分区内部由模板控制的相对布局**。让模型自由发挥时，同样的电路
会得到粒度、层级、命名各不相同的分区，结果既不可比较也不可复用。本规范给出
默认约定，并由 `scripts/schpartition.py` 与 `schdesign.py` 自动校验。

```bash
# 校验已有工程的图面一级分区
python "<skill-dir>/scripts/schpartition.py" "<工程.eprj3>"
python "<skill-dir>/scripts/schpartition.py" "<工程.eprj3>" --page Schematic1/P3

# 校验 design.json 的二级分组
python "<skill-dir>/scripts/schpartition.py" "<工程.eprj3>" --spec design.json

# 功能区一级分区拆分规划（只读）：判断现有分区/整页要不要拆成多个一级分区
python "<skill-dir>/scripts/schpart.py" "<工程.eprj3>" --plan --page Schematic1/P5
python "<skill-dir>/scripts/schpart.py" "<工程.eprj3>" --plan --page Schematic1/P5 \
    --region "2019 电赛综合测评：NE555 信号源 + LM324 信号处理" --json split.json

# 在 schdesign / schrebuild 的 dry-run 计划里也会自动校验并列出问题
```

## 1. 两级分区的分工

| 层级 | 形态 | 作用 | 谁决定 |
|---|---|---|---|
| 一级分区 | 图面上的 `RECT` 框 + `TEXT` 标签 | 功能块边界：可独立理解、重建、复用 | 设计者（AI/人）先定，脚本检查 |
| 二级分区 | 不画框；`layout_groups` + 模板槽位 | 一级区内部的布局组，决定相对位置 | AI 选模板并分配器件 |

**先分区，再器件和连线**：设计 spec 先写一级区名与二级组（成员/模板），再写器件表与网络表。
不要先写网络再临时补分组。

## 2. 一级分区规范

一级分区是**可独立命名、独立理解、独立重建和复用**的功能单元。判断依据是“这个区
能否完成一个有意义的功能”，不要按模拟/数字器件一刀切（数字内部也要按多个时钟源、
逻辑块、ADC/DAC、主控、接口等划分）。

`schpart.py --plan` 输出 `schemjenny.primary_partitions/1` 结构化拆分规划：
- 先按核心器件/拓扑找“叶子功能块”（定时器/晶振时钟源/运放级/比较器/稳压器/
  ADC/DAC/逻辑/主控/接口），外围件按非全局电源网归属，仅电源地的器件按位置兜底；
- 同颗物理多单元芯片（如 LM324 的 U42A..D）不拆到多个一级区；
- 同一条模拟信号流上的运放/比较器级合并为 `analog_chain`，给出 `signal_flow`
  主链顺序和 `left_to_right` 布局策略；
- 多个独立功能区时 `decision="split"`，并列出每个候选区的成员、对外端口（跨区
  边界网）、布局策略与证据；只有一个核心+外围时 `decision="keep"`。

| 规则 | 要求 | 检查 |
|---|---|---|
| 一区一核心 | 一个主芯片或一个主导功能件（LDO、变压器、连接器组）；同区第二颗主芯片时拆分，或用二级组明确隔离并说明 | warning `L1.REGION_MULTI_CHIP` |
| 必要外围随核心 | 去耦、晶振、复位、上下拉/配置、局部滤波跟随主芯片，**不单独划一级区** | 人工 / 命名检查 |
| 电源按级划分 | 按变换级或电源域划分（如 `5V→3.3V 电源`、`1.8V 电源`），不按“所有电容/电阻/电源器件”划分 | warning `L1.PARTITION_NAME_DEVICE_TYPE` |
| 接口归属 | 连接器跟随其服务的功能块；服务全板的公共接口可单列 `对外接口` | 人工 |
| 全覆盖、互斥 | 页面上每个真实器件恰好属于一个一级区；允许暂存区，但暂存区不参与正式重建 | warning `L1.PARTITION_UNASSIGNED`；error `L0.PARTITION_OVERLAP` |
| 跨区规则 | 跨区信号只用同名网络，不画跨区导线；电源走全局电源网 | L0 体检 |
| 规模阈值 | 典型 5–40 个器件；超过 **60** 个器件或超出 L 档框（480×360）就拆分；每页建议 ≤ **6** 个一级区，超出换页 | warning `L1.PARTITION_TOO_LARGE` / `L1.PARTITION_REGION_COUNT` / `L1.PARTITION_SIZE` |
| 页面主题 | 一页一个主题（一个子系统或一组电源域）；信号从左向右，电源从上向下或从左向右 | 人工 |
| 命名 | 稳定、唯一、功能化：`ZYNQ 核心`、`1V8 降压`、`AD9361 射频`、`SDR 数字接口`；避免 `区1`、`左区`、`电源` 这类占位或位置名 | warning `L1.PARTITION_NAME_PLACEHOLDER` / `L1.PARTITION_NAME_EMPTY` |

空框、无名字的分区框都会被提示；分区框互相重叠是 error。

## 3. 二级分区规范

二级分区是**一级区内部、围绕一个核心子电路或拓扑的可复用布局单元**，对应一个内置模板。

| 规则 | 要求 | 检查 |
|---|---|---|
| 一组一模板 | 每组对应一个内置模板（`chip_core` / `chip_container` / 晶振模板 / `reset_block` / `ldo_3pin` / `led_branch` / `decoupling_row` / `opamp` / `series_parallel` / 排针模板 / `series_chain` 等） | warning `L1.PARTITION_GROUP_NO_TEMPLATE` |
| 一一级区一中心组 | 每个一级区恰好一个中心/锚定组（`place: center`）；其余是外围子组 | error `L0.PARTITION_MULTI_CENTER`；warning `L1.PARTITION_NO_CENTER` |
| 全覆盖且互斥 | 一级区内每个器件恰好属于一个二级组；未知位号、跨组重复、空组都要报错 | error `L0.PARTITION_UNKNOWN_REF` / `L0.PARTITION_GROUP_OVERLAP` / `L0.PARTITION_GROUP_EMPTY`；warning `L1.PARTITION_UNASSIGNED` |
| 成员一致 | `members` 与 `slots` 同时给出时必须一致 | error `L0.PARTITION_SLOTS_MISMATCH` |
| 命名唯一 | 组名不重复、不与一级区同名 | error `L0.PARTITION_GROUP_DUPLICATE`；warning `L1.PARTITION_NAME_SAME_AS_REGION` |
| 粒度 | 每个一级区典型 2–6 组；重点子电路（时钟、复位、电源级、接口）单独成组 | warning `L1.PARTITION_GROUP_COUNT` |
| 不按器件类型分组 | 不把“所有电阻/所有电容/所有 LED”归成一组；按功能或拓扑分组 | warning `L1.PARTITION_NAME_DEVICE_TYPE` |
| 未归类件的去向 | 去耦、上下拉、配置电阻并入主芯片组，或单列具名的 `配置/上下拉` 组；不允许没有说明的成员 | warning `L1.PARTITION_UNASSIGNED` |
| 命名 | 功能或拓扑名：`主芯片核心`、`8MHz 晶振`、`复位`、`5V→3.3V LDO`、`电源入口` | warning `L1.PARTITION_NAME_PLACEHOLDER` |
| 位置 | `place` / `zone` 交给模板或芯片容器自动分配；手动 `zone` 只作例外 | — |

### 推荐写法

```json
{
  "page": "Schematic1/P3",
  "region": "MCU 核心",
  "partition_policy": "strict",
  "components": [
    {"ref": "U1", "template": "U1"},
    {"ref": "C1", "template": "C1"}, {"ref": "C2", "template": "C1"},
    {"ref": "Y1", "template": "Y1"}, {"ref": "C3", "template": "C1"}, {"ref": "C4", "template": "C1"},
    {"ref": "R1", "template": "R1"}, {"ref": "SW1", "template": "SW1"}, {"ref": "C5", "template": "C1"},
    {"ref": "J1", "template": "J1"}
  ],
  "nets": {"3V3": ["C1.1", "C2.1", "R1.1"], "GND": ["C1.2", "C2.2", "C5.2", "SW1.2"], "NRST": ["R1.2", "SW1.1", "C5.1", "U1.7"]},
  "layout_groups": [
    {"label": "主芯片核心", "template": "chip_core", "place": "center",
     "slots": {"U1": "chip", "C1": "chip", "C2": "chip"}},
    {"label": "8MHz 晶振", "template": "crystal_2pin",
     "slots": {"Y1": "xtal", "C3": "cap", "C4": "cap"}},
    {"label": "复位", "template": "reset_block",
     "slots": {"R1": "pullup", "SW1": "button", "C5": "cap"}},
    {"label": "SWD/UART", "template": "header_pins_right",
     "slots": {"J1": "pins"}}
  ]
}
```

反例：

- `{"label": "左区", ...}`、`{"label": "组1", ...}` —— 位置名/占位名；
- `{"label": "所有电容", "members": ["C1", "C2", "C3"]}` —— 按器件类型分组；
- 同一个位号出现在两个组里 —— 归属冲突；
- 两个组都写 `"place": "center"` —— 锚点不明确；
- 组引用了 `components` 里没有的位号 —— 拼写错误被静默忽略是旧行为，现在是 error。

## 4. `partition_policy`

| 值 | 行为 |
|---|---|
| 省略 / `"default"` | 结构性错误（error）拦截；规范类问题（warning）只提示 |
| `"strict"` | 规范类 warning（未分组、占位命名、纯器件类型命名、无中心组、组数/分区数超阈值、缺模板）升级为 error，spec 不合格时 `schdesign` 拒绝生成计划 |

正式 spec 建议写 `"partition_policy": "strict"`；老 spec 不写时行为与以前兼容。

## 5. 在哪些入口生效

| 入口 | 行为 |
|---|---|
| `schpartition.py` | 独立只读校验；`--spec` 查二级分组，否则查工程图面一级分区 |
| `schdesign.py` / `build_design_plan` | 计划阶段自动校验 spec 的 `layout_groups`；error 进 `plan.errors`（拒绝生成），warning 进 `plan.warnings`；结构化结果在 `plan.partition_issues`（`--json` 输出同名字段） |
| `schrebuild.py` | 重建前对本一级分区跑命名 / 一区多芯片 / 规模提示，作为 `plan.warnings` |
| `schreplace.py` / 库器件两阶段设计 | 走 `build_design_plan`，自动生效 |
| `schcheck.py` | 仍保留原有 `L1.REGION_MULTI_CHIP`；分区命名/规模/未分组规则统一由 `schpartition.py` 给出，避免与体检的既有规则重复计数 |

## 6. 规则速查

| 规则 | 级别 | 说明 |
|---|---|---|
| `L0.PARTITION_GROUP_BAD` | error | layout_groups 不是数组 / 元素不是对象 |
| `L0.PARTITION_GROUP_NO_LABEL` | error | 二级组缺 label |
| `L0.PARTITION_GROUP_DUPLICATE` | error | 二级组重名 |
| `L0.PARTITION_GROUP_EMPTY` | error | 二级组没有成员 |
| `L0.PARTITION_UNKNOWN_REF` | error | 组引用了 components 里没有的位号 |
| `L0.PARTITION_SLOTS_MISMATCH` | error | members 与 slots 不一致 |
| `L0.PARTITION_GROUP_OVERLAP` | error | 一个器件属于多个二级组 |
| `L0.PARTITION_MULTI_CENTER` | error | 多个 `place: center` |
| `L0.PARTITION_OVERLAP` | error | 图面分区框重叠 |
| `L1.PARTITION_UNASSIGNED` | warning | 有器件不属于任何组/分区 |
| `L1.PARTITION_NAME_PLACEHOLDER` | warning | 占位/位置/纯编号名 |
| `L1.PARTITION_NAME_DEVICE_TYPE` | warning | 纯器件类型名 |
| `L1.PARTITION_NAME_EMPTY` | warning | 一级分区没有名称 |
| `L1.PARTITION_NAME_SAME_AS_REGION` | warning | 二级组与一级区同名 |
| `L1.PARTITION_NO_CENTER` | warning | 没有中心组 |
| `L1.PARTITION_GROUP_NO_TEMPLATE` | warning | 二级组没写模板 |
| `L1.PARTITION_GROUP_COUNT` | warning | 二级组数 > 6 |
| `L1.PARTITION_REGION_COUNT` | warning | 每页一级分区 > 6 |
| `L1.PARTITION_TOO_LARGE` | warning | 一级区器件数 > 60 |
| `L1.PARTITION_SIZE` | warning | 分区框小于按引脚数建议的档位 |
| `L1.PARTITION_REGION_EMPTY` | warning | 空分区框 |
| `L1.REGION_MULTI_CHIP` | warning | 一级区多个主芯片 |

阈值是默认建议：`MAX_PARTS_PER_REGION=60`、`MAX_REGIONS_PER_PAGE=6`、
`MAX_GROUPS_PER_REGION=6`（`scripts/schir/partition_rules.py`）。
