# 器件知识卡 · 规范与工作流

知识卡解决原理图检查的第三层：不是“连上了吗”，而是“符合这颗芯片的要求吗”。

## 为什么需要

去耦、上拉、限流等通用规则能覆盖大量问题，但覆盖不了芯片特有约束。例如某 ADC 的 `SHDN` 是高有效关断，被 10k 上拉到 3V3：连通性完全正确，没有悬空、冲突或单端网，但芯片一直处于关断状态。

`SHDN` 的极性有时能从引脚名推断，但“REFH 需要多大驱动能力”“VOUT 需要多大电容”“MODE 允许哪些分压档位”必须查手册。

因此每颗常用芯片使用一张 JSON 卡，把手册约束变成可执行、可评审、可累积的检查条款。

## 卡片格式

一个文件一张卡，默认放在 `scripts/schir/cards/`。

```json
{
  "schema": "schemjenny.device_card/1",
  "part": "SGM5100",
  "aliases": ["SGM5100XTVJ32G/TR"],
  "manufacturer": "SGMICRO",
  "category": "adc",
  "reviewed": true,
  "confidence": "high",
  "sources": ["SGM5100/SGM5101 Datasheet, PIN DESCRIPTION, p.3-4"],
  "pins": {
    "SHDN": {"function": "shutdown", "active": "high"},
    "VDD": {"function": "power"},
    "REFH": {"function": "reference"},
    "VCM": {"function": "output", "note": "共模输出，供后级驱动器使用"}
  },
  "requirements": [
    {
      "kind": "control_level",
      "pin": "SHDN",
      "expect": "low",
      "confidence": "high",
      "why": "SHDN 高有效关断；手册要求正常工作接 GND"
    }
  ]
}
```

### 字段

| 字段 | 作用 |
|---|---|
| `part` / `aliases` | 料号与别名。匹配时归一化后做完全相等或前缀包含 |
| `manufacturer` / `category` | 厂商与器件类别，便于人工检索 |
| `reviewed` | 是否已人工复核；未复核的卡结论一律降级 |
| `confidence` | `high` / `medium` / `low`，可被单条 requirement 覆盖 |
| `sources` | 依据来源（手册章节、页码、实测、用户确认）；没有来源不要写 high |
| `pins` | 引脚功能与有效电平，用于文档和后续扩展 |
| `requirements` | 可执行的检查条款 |

## 支持的 requirement

| kind | 参数 | 检查什么 |
|---|---|---|
| `control_level` | `pin`, `expect: low\|high` | 该脚必须被固定在指定电平 |
| `pull` | `pin`, `direction: up\|down` | 该脚所在网络需要上拉/下拉电阻 |
| `decoupling` | `pin`, `min`, `to` | 该脚网络需要容值 ≥ `min` 的电容接到 `to` |
| `pin_to_pin` | `pin`, `other` | 同芯片两个脚必须在同一网络 |
| `no_connect` | `pin` | 该脚必须悬空 |
| `level_ratio` | `pin`, `allowed`, `tolerance` | 该脚分压比必须落在允许档位之一 |

`decoupling` 的 `to` 可以是 `GND`，也可以是同芯片的另一引脚名。`level_ratio` 用分压比判定：

```text
ratio = R_down / (R_up + R_down)
```

原理图里通常没有电压值，但有电阻值，所以按比例检查比按绝对电压更可靠。

## 严重度映射

| reviewed | confidence | 结论严重度 |
|---|---|---|
| true | high | error |
| true | medium | warning |
| true | low | info |
| false | high | warning |
| false | medium | warning |
| false | low | info |

设计意图：

- 已复核 + 高置信 = 手册明文要求，违反就是错，给 error。
- 草稿卡 = 尚未核实，可能理解有误，只提示，不判死。
- 单条 requirement 可以覆盖卡片级置信度：一张卡里可以同时有“已确认的高置信条款”和“待核实的低置信条款”，不必为一条不确定把整张卡降级。

## 工作流

```text
体检
  ↓
发现缺卡（--list-missing）
  ↓
脚本生成骨架（引脚已归类，TBD 待填）
  ↓
读手册填写 requirements / sources
  ↓
人工复核 → reviewed: true
  ↓
放入 cards/ → 下次体检自动生效
```

### 1. 列出缺卡

```bash
python "<skill-dir>/scripts/schcheck.py" "<工程.eprj3>" --list-missing
```

脚本会打印缺卡芯片、位号、厂商和手册链接，并在工程同目录生成 `cards_draft.json`。

### 1.5 自检卡片（不需要工程）

填完卡后先跑这一步，能立刻发现结构与自洽问题：

```bash
python "<skill-dir>/scripts/schcheck.py" --check-cards
python "<skill-dir>/scripts/schcheck.py" --check-cards --cards <目录>
```

`--check-cards` 检查三类问题：

| 类别 | 具体 |
|---|---|
| 结构 | `kind` 未知、`requirements` 缺 `pin`/`min`/`other`/`allowed`、`confidence` 非法 |
| 自洽 | `reviewed: true` 却仍留着 `TBD`（矛盾状态：声明复核过但结论没填） |
| 来源 | `confidence: high` 却没有 `sources`（违反规范第 1 条） |

退出码 0 = 全部通过，1 = 有问题。**读手册的 agent 应当把这一步当作交付前的必跑项。**

> 注意：`load_cards` 要求**一个文件一张卡**。把所有卡塞进一个 JSON 数组文件会读不到
> （会被静默跳过，`--check-cards` 报"目录为空"）。文件名建议用小写料号。

### 2. 填写骨架

骨架只做两件事：把引脚名归类、把显然该查的项列成待办。**不填结论**。

```json
{
  "schema": "schemjenny.device_card/1",
  "part": "ADA4937-1YCPZ-RL",
  "reviewed": false,
  "confidence": "low",
  "pins": {
    "+VS": {"function": "power"},
    "-VS": {"function": "ground"},
    "PD#": {"function": "control", "active": "TBD"},
    "VOCM": {"function": "TBD"}
  },
  "requirements": [
    {"kind": "decoupling", "pin": "+VS", "min": "TBD", "to": "GND",
     "why": "TODO：查手册确认去耦容值"},
    {"kind": "control_level", "pin": "PD#", "expect": "TBD",
     "why": "TODO：查手册确认有效电平与正常工作电平"}
  ],
  "_todo": [
    "把 TBD 全部替换成手册里的实际结论",
    "补充上拉/下拉、基准、输出带载、时序约束等条款",
    "填 sources 指向手册的具体章节或页码",
    "复核后 reviewed=true，confidence 按把握程度设为 high/medium/low"
  ]
}
```

### 3. 填卡原则

1. **没有来源就不写 high**：`sources` 必须能指到手册章节、实测记录或用户确认。
2. **不确定就标 low**：低置信只提示，不会误伤。
3. **宁可少写一条，不要写错一条**：一张卡写错会导致每次体检都误报，比没卡更糟。
4. **TBD 必须清干净再 `reviewed: true`**：带 TBD 的条款会被规则跳过，但留在卡里容易误导。
5. **区分“缺陷”和“设计取舍”**：手册允许悬空/不接的，不要写成强制要求。例如 ADA4937 的 VOCM 内部偏置，悬空是标准做法。

## 实例：SGM5100 的两类约束

### 控制脚极性

手册说明 `SHDN=1` 进入 nap/sleep 模式、输出高阻；正常工作应接 GND。

```json
{
  "kind": "control_level",
  "pin": "SHDN",
  "expect": "low",
  "confidence": "high",
  "why": "SHDN 高有效关断；手册要求正常工作接 GND"
}
```

### 多档分压

手册只允许 MODE 为 `GND / 1/3 VDD / 2/3 VDD / VDD`。这种“必须是若干档位之一”的约束用 `level_ratio`：

```json
{
  "kind": "level_ratio",
  "pin": "MODE",
  "allowed": [0, 0.333, 0.667, 1.0],
  "tolerance": 0.08,
  "confidence": "high"
}
```

## 当前内置卡

| 卡片 | 厂商 | 状态 | 主要条款 |
|---|---|---|---|
| `SGM5100` | SG Micro | 已复核 / high | SHDN 低、nOE 低、MODE 分压档位、VDD/OVDD 去耦、VCM/REFH/REFL 电容 |
| `STM32F103C8T6` | ST | 已复核 / high | NRST 高、BOOT0 下拉、VDDA 去耦 |
| `TPS7A2033` | TI | 未复核 / low | EN 电平待核、NC 悬空 |
| `ADA4937-1` | ADI | 已复核 / high | PD 高、+VS 去耦；VOCM 可悬空 |
| `LD39050` | ST | 已复核 / high | EN 高、VOUT 需 1–22uF、NC 悬空 |

## 与其他层的关系

```text
L0 连通性    几何/网表，零误报      ← 不依赖卡片
L1 电气常识  通用规则，warning      ← 不依赖卡片
L2 器件契约  知识卡驱动             ← 依赖卡片
AI 语义审查  审查包 + 锚点校验      ← 卡片未覆盖时兜底
```

有知识卡覆盖的控制脚，以 L2 为准，自动去掉 L1 的同一条启发式结论；L1 只在没卡时兜底。

卡片能表达的用 L2 确定性检查；卡片没覆盖但看起来不对的，交给 AI 提候选；两者都覆盖不了的，不假装知道。
