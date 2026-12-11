# 电路语义层与布局意图（第二阶段原型）

这份文档把老师建议里的“电路语义层”落到当前工程：先把网表提升成
**Semantic IR**，再生成 **Layout Intent**，最后由几何引擎执行。AI 不写坐标，
也不直接改 EPRJ3。

## 1. 当前实现边界

已经有：

- `.eprj3 / .esch2` 解析、IR、网表求解；
- 器件/引脚/网络连接关系；
- 模式识别（去耦、晶振、LED 支路、上拉、排针、稳压器）；
- 区域化布局/布线引擎；
- 网表复验、格式校验、备份回滚。

新增原型：

- `scripts/schir/semantic.py`：Semantic IR + Layout Intent 生成；
- `scripts/schsemantic.py`：只读 CLI。
  （本地测试覆盖在 `tests/`，不随 Skill 分发。）

它**不**写 EDA 文件，适合先验证“AI 是否理解电路”。

## 2. 三级语义

### 2.1 元件级

```json
{
  "ref": "R101",
  "type": "resistor",
  "value": "10k",
  "pins": {"1": "+3V3", "2": "NRST"},
  "semantic": {
    "role": "pull_up",
    "function": "bias",
    "importance": "high",
    "confidence": 0.90,
    "evidence": ["电阻一端接电源"]
  },
  "partition": "复位"
}
```

当前角色：

| role | 判定依据 |
|---|---|
| `mcu` | 多脚 U 器件 |
| `crystal` / `load_cap` | 晶振模式 |
| `decoupling_cap` | 电容跨电源/GND |
| `pull_up` / `pull_down` | 电阻接电源/GND + 信号 |
| `current_limit` / `led` | LED 支路 |
| `header` | J/CN/H/USB |
| `regulator` | 型号/值含 LDO/BOOST/1117 等 |

### 2.2 功能模块级

```json
{
  "id": "CLOCK",
  "name": "时钟电路",
  "function": "clock",
  "components": ["Y101", "C101", "C102"],
  "external_nets": ["GND"],
  "internal_nets": ["OSC_IN", "OSC_OUT"],
  "importance": "high",
  "confidence": 0.95,
  "layout_style": "compact",
  "evidence": ["晶振 + 负载电容连接 OSC 网络"]
}
```

模块 ID：

- `MCU_CORE`
- `CLOCK`
- `RESET`
- `BOOT_CONFIG`
- `POWER_DECOUPLING`
- `REGULATOR`（含 boost）
- `LED`
- `HEADER`
- `MISC`

### 2.3 分区级

一级分区直接使用人工 RECT 大框（可见）：

```text
MCU Test
```

二级分区是逻辑布局组（不可见）：

```text
MCU Test
├── MCU 核心
├── 晶振
├── 复位
├── LED
├── 排针 J102
└── 排针 J101
```

`MCU Test` 是唯一可见的一级分区；`MCU 核心/晶振/复位/LED/排针` 只存在于
Semantic IR / Layout Intent / design spec 的 `layout_groups` 中，不画 RECT。

## 3. Layout Intent

AI/程序只输出相对关系，不输出绝对坐标：

```json
{
  "schema": "schemjenny.layout_intent/1",
  "module_layout": [
    {"module": "MCU_CORE", "anchor": "center"},
    {"module": "CLOCK", "relative_to": "MCU_CORE", "position": "left", "distance": "near"},
    {"module": "POWER_DECOUPLING", "relative_to": "MCU_CORE", "position": "below", "distance": "near"}
  ],
  "component_layout": [
    {"component": "Y101", "relative_to": "U101", "position": "left"},
    {"component": "C101", "relative_to": "Y101", "position": "left"}
  ],
  "connections": {
    "prefer_direct_wire": ["OSC_IN", "OSC_OUT"],
    "prefer_label": []
  },
  "constraints": {
    "hard": ["器件不越界", "器件不重叠", "MCU 居中"],
    "soft": ["模块靠近 MCU", "电源在上", "GND 在下", "减少交叉"]
  }
}
```

关系词表：

`LEFT_OF / RIGHT_OF / ABOVE / BELOW / NEAR / CENTERED_WITH / GROUP_WITH / FIXED_POSITION / ALIGN_PINS / KEEP_DISTANCE`

当前实现用 `left/right/above/below/center/edge/near/far`，后续可映射到正式关系词。

## 4. 审核器

`build_semantic()` 返回 `issues`，先做程序审核：

- 模块引用了不存在的器件；
- 器件被分配到多个模块；
- 有器件遗漏；
- 没有 `MCU_CORE`。

后续应补：

- 分区边界；
- 相对位置冲突；
- 电源脚被当信号输入；
- 同一网络被拆成多个网络；
- 低置信度模块强制人工确认。

## 5. CLI

```bash
python "<skill-dir>/scripts/schsemantic.py" <工程.eprj3> \
  --page Schematic1/P5 \
  --partition "MCU Test" \
  --outdir <输出目录>
```

输出（`--outdir` 由调用者指定，下面是示意）：

```text
<输出目录>/semantic.json
<输出目录>/layout_intent.json
```

P5 结果：

```text
MCU_CORE          MCU 核心   U101
CLOCK             时钟电路   C101, C102, Y101
POWER_DECOUPLING  电源去耦   C301–C304
LED               指示灯     D101, R103
HEADER            排针/接口  J101, J102
RESET             复位电路   R101
```

意图：

```text
CLOCK              left   MCU_CORE   near
RESET              left   MCU_CORE   near
POWER_DECOUPLING   below  MCU_CORE   near
LED                right  MCU_CORE   near
HEADER             edge   MCU_CORE   near
```

## 6. 与老师建议的对应关系

| 老师建议 | 当前状态 |
|---|---|
| 不把整份网表直接交给模型 | 已做：规则/模式先识别，AI 只做歧义确认 |
| 元件级角色/重要性/置信度 | 已做原型 |
| 功能模块级划分 | 已做 MCU 原型 |
| 分区级容器 | 已做：一级 RECT 可见，二级逻辑组不画框 |
| 不输出绝对坐标 | 已做：Layout Intent 只含相对关系 |
| 布局审核器 | 已做基础版，待补冲突/边界/网络检查 |
| 模块级→模块内布局 | 已有模块排序和关键器件关系；几何求解仍由现有引擎 |
| 布局模板库 | 已有 MCU/晶振/去耦/LED/排针风格；待独立成模板 |
| Source API / 不并发写 EPRJ3 | **未做**：当前仍走文件写入，需下一阶段接 API |
| 增量修改状态 | **未做**：目前每次从网表重建 |
| 视觉可读性评价 | **未做** |

## 7. 建议的下一步

1. **补齐 Semantic IR 审核**：分区边界、模块冲突、网络完整性。
2. **把 `schdesign` 改成消费 Layout Intent**，而不是直接消费 design.json。
3. **模块级布局求解**：先模块矩形，后模块内部；Sugiyama/碰撞检测从简。
4. **布局模板库**：MCU 核心、晶振、复位、去耦、LED、排针、LDO/BOOST。
5. **增量状态**：持久化 semantic/partition/layout 状态，只重排受影响模块。
6. **EDA Source API**：用 `SCH_SourcePin.getGeometry()` 取真实引脚几何，避免自己算旋转/镜像。
7. **测试集**：先收 10 个 MCU/电源/运放小块，再扩到 30–50 个。

## 8. 设计原则

- AI 输出“是什么、怎么摆”的约束，不输出坐标。
- 电气正确性由网表比较/DRC 决定；视觉可读性单独评价。
- 低置信度结果不强行套模板，保留为普通子图，等人工确认。
- 分区、模块、元件归属持久化，不每次重新推断。
- 先做 MCU 分区原型，成熟后再扩电源/模拟/接口。
