# 器件知识卡 · 建卡任务自带包

你要做的事：**读芯片数据手册，为每颗芯片写一张 JSON 知识卡**，把手册里的硬性约束
变成可机器检查的条款。这个包里包含你需要的全部东西，不依赖其它代码或工程文件。

```
card-authoring/
├── README.md              ← 本文件，先读这个
├── cardtool.py            ← 自包含工具：生成骨架 / 校验 / 拆分
├── spec/device-cards.md   ← 完整规范（格式、严重度、填卡原则）
└── examples/*.json        ← 5 张真实卡片，照着写
```

---

## 为什么需要知识卡

通用规则（去耦、上拉、复位）覆盖不了芯片特有约束。真实例子：

> 某 ADC 的 `SHDN` 是高有效关断，被 10k 上拉到 3V3。连通性完全正确——
> 没有悬空、没有冲突、没有单端网——但芯片一直处于关断状态。

这类问题只能靠手册。知识卡就是把手册结论固化成可执行条款，让体检脚本能查出来。

---

## 卡片格式

**一个文件一张卡**，文件名用小写料号（如 `ams1117.json`）。

```json
{
  "schema": "schemjenny.device_card/1",
  "part": "SGM5100",
  "aliases": ["SGM5100XTVJ32G/TR", "SGM5101"],
  "manufacturer": "SG Micro",
  "category": "adc",
  "reviewed": false,
  "confidence": "low",
  "sources": ["SGM5100/SGM5101 Datasheet, PIN DESCRIPTION, p.3-4"],
  "pins": {
    "SHDN": {"function": "shutdown", "active": "high"},
    "VDD":  {"function": "power"},
    "REFH": {"function": "reference", "note": "3、4 两脚需短接"}
  },
  "requirements": [
    {
      "kind": "control_level",
      "pin": "SHDN",
      "expect": "low",
      "confidence": "high",
      "why": "手册：SHDN=1 进入 nap/sleep 且输出高阻，正常工作须接 GND"
    }
  ]
}
```

**只有 `part` 是必需的**，其余字段都有默认值。

### 字段

| 字段 | 说明 |
|---|---|
| `part` | 料号。匹配时归一化后做完全相等或前缀包含（卡 `SGM5100` 能匹配 `SGM5100XTDE8GTR`） |
| `aliases` | 别名/订购型号，随意加 |
| `manufacturer` / `category` | 便于人工检索，不影响检查 |
| `reviewed` | **是否已人工复核**。未复核的卡结论一律降级，不会误伤 |
| `confidence` | `high` / `medium` / `low`，可被单条 requirement 覆盖 |
| `sources` | 依据来源。**没有来源不要写 `high`** |
| `pins` | 引脚功能与有效电平 |
| `requirements` | 可执行的检查条款 ← 核心 |

---

## 六种可执行条款

| kind | 参数 | 检查什么 |
|---|---|---|
| `control_level` | `pin`, `expect: low\|high` | 该脚必须被固定在指定电平 |
| `pull` | `pin`, `direction: up\|down` | 该脚所在网络需要上拉/下拉电阻 |
| `decoupling` | `pin`, `min`, `to` | 该脚网络需要容值 ≥ `min` 的电容接到 `to` |
| `pin_to_pin` | `pin`, `other` | 同芯片两个脚必须在同一网络 |
| `no_connect` | `pin` | 该脚必须悬空 |
| `level_ratio` | `pin`, `allowed`, `tolerance` | 该脚分压比必须落在允许档位之一 |

几个要点：

- **`decoupling` 的 `to` 可以是 `GND`，也可以是同芯片另一引脚名。**
  见 `examples/sgm5100.json` 里 REFH→REFL 的用法。
- **`level_ratio` 用电阻分压比判定**：`ratio = R_down / (R_up + R_down)`。
  原理图里通常没有电压值但有阻值，所以按比例比按绝对电压可靠。
- **每条都可以带 `why`**，写清依据，方便复核。

---

## 严重度映射

| `reviewed` | `confidence` | 结论严重度 |
|---|---|---|
| true | high | **error** |
| true | medium | warning |
| true | low | info |
| false | high | warning |
| false | medium | warning |
| false | low | info |

设计意图：

- **已复核 + 高置信 = 手册明文要求，违反就是错**（error）
- **草稿卡 = 尚未核实，可能理解有误，只提示**（warning/info）
- **单条 requirement 可以覆盖卡片级 confidence** —— 一张卡里可以混着
  "已确认的高置信条款"和"待核实的低置信条款"，不必为一条不确定把整张卡降级

---

## 工作流

### 步骤 1：拿骨架

如果上游给了 `cards_draft.json`（数组文件），先拆成单文件：

```bash
python cardtool.py split cards_draft.json --out ./cards
```

如果没有草稿，自己按料号+引脚名生成：

```bash
python cardtool.py skeleton --part AMS1117-3.3 \
    --pins GND,VIN,VOUT,EN \
    --manufacturer "Advanced Monolithic Systems" \
    --out ./cards/ams1117.json
```

骨架只做两件事：**按引脚名归类**、**把显然该查的项列成 TBD 待办**。它不填任何结论。

骨架的归类规则（基于引脚名前缀）：

| 前缀 | 归为 | 自动生成的条款 |
|---|---|---|
| `GND/VSS/VSSA/AGND/DGND/EP/VEE` | ground | 无 |
| `VDD/VCC/VBAT/VIN/VDDA/AVDD/VDDIO` | power | `decoupling` 待填 |
| `SHDN/SD/PD/PWDN/STBY/SLEEP/EN/NRST/RST/RESET/BOOT` | control | `control_level` 待填 |

其余（`VOUT`、`SW`、`FB`、`LX`、`BST`、`COMP`、`ADJ`…）会归成 `TBD`，**由你手工填**。

### 步骤 2：查手册填条款

对着手册逐条填 `requirements`。填的时候：

- `min` 用容值字符串（`"100nF"`、`"2.2uF"`）
- `expect` 只能是 `low` / `high`
- `direction` 只能是 `up` / `down`
- `why` 写依据，最好带页码

### 步骤 3：自检（**交付前必跑**）

```bash
python cardtool.py check --dir ./cards
```

必须全部 ✓，退出码 0。

### 步骤 4：改进成熟度

复核确认后：

- 把 `reviewed` 改成 `true`
- 按把握程度设 `confidence`
- 确保 `sources` 能指到手册章节/页码

---

## 五个填卡原则（重要）

1. **没有来源就不写 `high`**
   `sources` 必须能指到手册章节、页码、实测记录或用户确认。

2. **不确定就标 `low`**
   低置信只提示，不会误伤工程。

3. **宁可少写一条，不要写错一条**
   一张卡写错会导致每次体检都误报，**比没卡更糟**。

4. **`TBD` 必须清干净再 `reviewed: true`**
   带 TBD 的条款会被规则跳过。工具会拦下"标了 reviewed 却留 TBD"的矛盾状态。

5. **区分"缺陷"和"设计取舍"**
   手册允许悬空/不接的，**不要写成强制要求**。
   例：ADA4937 的 `VOCM` 内部偏置，悬空是标准做法，就别写 `no_connect` 之外的强制项。

---

## `check` 会拦下什么

| 类别 | 具体 |
|---|---|
| 结构 | `kind` 未知、`requirements` 缺 `pin`/`min`/`other`/`allowed`、`confidence` 非法 |
| 自洽 | `reviewed: true` 却仍留 `TBD` |
| 来源 | `confidence: high` 却没有 `sources` |

例子：

```
✗ BAD-KIND   · requirements[0].kind 未知：'nonexistent'
✗ BAD-NOSRC  · confidence=high 但没有 sources（规范第 1 条）
✗ BAD-PIN    · requirements[0] 缺少 pin
✗ BAD-TBD    · 已标 reviewed=true 但仍有 TBD：requirements[0].min 仍是 TBD
✓ GOOD       high，已复核
```

---

## ⚠ 一个必须知道的坑

**一文件一张卡。** 把所有卡塞进一个 JSON 数组文件，会被**静默跳过**——
`check` 会报"目录为空"，而你不知道为什么。

如果手上是数组文件，先 `split`。

---

## 照着写：五个现成例子

| 例子 | 展示什么 |
|---|---|
| `examples/sgm5100.json` | **最完整**。六种 kind 里用了五种；`decoupling.to` 指向另一引脚；`level_ratio` 多档判定 |
| `examples/stm32f103c8t6.json` | 最简：三条条款（复位电平、BOOT 下拉、VDDA 去耦） |
| `examples/ld39050.json` | LDO：EN 极性 + VOUT 容值范围 + NC 悬空 |
| `examples/ada4937.json` | 展示了「悬空是标准做法」怎么表达（VOCM 不写强制项） |
| `examples/tps7a2033.json` | **草稿卡**范例：`reviewed:false` + TBD，只提示不判死 |

**第一次写卡，先完整读一遍 `examples/sgm5100.json`。**

---

## 常见芯片的着手点

| 类别 | 优先写什么 |
|---|---|
| **LDO**（AMS1117、LM1117、TLV700…） | VOUT 输出电容（最常见原理图缺陷）、EN 极性、固定/可调版本差异、VIN 去耦 |
| **MCU**（STM32 全系、CH32、ESP32…） | BOOT/NRST/VDDA 三件套、去耦数量、调试口需要什么 |
| **接口**（CH340、MAX3232、CP2102…） | V3/VCC 去耦、是否必须接、电荷泵电容 |
| **运放/ADC**（ADA48xx、SGM51xx…） | 使能/关断脚极性、基准与共模脚电容、NC 脚悬空 |
| **电源开关/MOSFET** | 栅极驱动电平、下拉必要性 |

---

## 交付

把填好的卡放进指定的卡片目录（通常是 `scripts/schir/cards/`），文件名用小写料号。

交付前最后跑一次：

```bash
python cardtool.py check --dir <卡片目录>
```

全 ✓ 才算完成。
