# 区域化编辑/设计 · 工作流

SchemJenny 的编辑不是“让 AI 重画整页”，而是**以功能分区为边界的追加式图元编辑**：

```text
选定功能分区
  ↓
生成编辑计划（默认 dry-run）
  ↓
人工审阅
  ↓
--apply --yes 追加写入
  ↓
重新解析 + 结构复验
  ↓
结构性错误 → 回滚；新器件暂时悬空 → 作为设计进行中报告
```

## 建页前必须保证索引干净

**症状**：重建原理图页后，EDA 里多出一张**名字相同但空白**的页。

**成因**：工程索引 `profile.sheets` 里存在「有标题、无对应文件」的条目
（实测出现过 `4a89975b3ea34142` 这种从未在任何 `p5.esch2` 里出现过的 uuid）。
EDA 客户端读到这类条目，会为它补一张同名空白页。

**处理**：

```bash
# 只看（dry-run，不改文件）
python "<skill-dir>/scripts/schpage.py" "<工程.eprj3>" --prune

# 执行清理
python "<skill-dir>/scripts/schpage.py" "<工程.eprj3>" --prune --apply
```

`clean_index` 处理四类不一致：

| 情况 | 处理 |
|---|---|
| 索引有 uuid、无文件 | 删除（孤儿，会诱发 EDA 补空白页） |
| 同一标题多个 uuid | 只保留**有实际文件**的那条 |
| 索引标题与文件 `META.title` 不符 | 以文件为准修正 |
| 文件存在但索引没有 | 补登记（否则 EDA 里看不到这张页） |

建页（`create_page`）与重置页（`probe/reset_page.py`）都会在写索引前自动跑一次，
所以正常流程不会积累孤儿。`--prune` 是历史遗留工程的修复入口。

## 命令

```bash
# 生成编辑计划（不写文件）
python "<skill-dir>/scripts/schemedit.py" "<工程.eprj3>" --spec edit.json

# 输出计划 JSON
python "<skill-dir>/scripts/schemedit.py" "<工程.eprj3>" --spec edit.json --json plan.json

# 执行
python "<skill-dir>/scripts/schemedit.py" "<工程.eprj3>" --spec edit.json --apply --yes
```

`--apply` 必须同时给 `--yes`。

## spec 格式

```json
{
  "page": "Schematic1/P1",
  "region": "Linear regulators",
  "operations": [
    {
      "op": "add_component",
      "template": "C5",
      "ref": "C30",
      "value": "1uF",
      "x": 700,
      "y": 400,
      "rotation": 180
    },
    {
      "op": "add_wire",
      "points": [[680, 400], [660, 400]],
      "net": "VOUT"
    },
    {
      "op": "add_text",
      "text": "新增去耦",
      "x": 700,
      "y": 430
    }
  ]
}
```

顶层 `region` 是该 spec 的默认分区；每个操作也可以单独写 `region` 覆盖。

## 支持的操作

### `add_component`

克隆一个**已有元件**的符号/封装/属性，放到目标分区内。

| 字段 | 必填 | 说明 |
|---|---|---|
| `template` | 是 | 被克隆的位号，例如 `C5` |
| `ref` | 否 | 新位号；省略时按模板前缀自动取下一个编号 |
| `value` | 否 | 新值；省略时沿用模板值 |
| `x`, `y` | 是 | 元件锚点，必须在目标分区内 |
| `rotation` | 否 | 默认沿用模板旋转 |
| `mirror` | 否 | 默认沿用模板镜像 |

约束：新元件的**所有引脚**都必须在目标分区内，否则计划直接报错。

模板可以来自其他图页：会自动把缺失的 `SYMBOL` / `DEVICE` / `FOOTPRINT` / `BLOB` 子文档复制到目标页。电源旗标 `add_flag` 同样支持跨页模板。

### `add_wire`

在目标分区内放一段导线。

| 字段 | 必填 | 说明 |
|---|---|---|
| `points` | 是 | 至少两个 `[x,y]` 折点，全部在分区内 |
| `net` | 否 | 网名；会生成 NET 属性 |

约束：每段线必须**水平或垂直**；不支持斜线。设计中的导线可以先不接引脚，后续再连。

### `add_text`

在目标分区内放文字。

| 字段 | 必填 | 说明 |
|---|---|---|
| `text` | 是 | 文字内容 |
| `x`, `y` | 是 | 锚点，必须在分区内 |

### `add_region`

新建一个功能分区框，可带文字标签。

```json
{
  "op": "add_region",
  "label": "New block",
  "pins": 32
}
```

也可以显式给范围：

```json
{
  "op": "add_region",
  "label": "New block",
  "bbox": [1200, 225, 1500, 500],
  "allow_overlap": false
}
```

- 给 `pins` 时按 S/M/L 自动选尺寸，并自动找空位；当前页放不下会提示用 `schpage.py` 新建图页。
- `bbox` 顺序是 `[x1, y1, x2, y2]`，内部会归一化为 min/max。
- 默认不允许与已有分区重叠；嵌套分区需显式 `allow_overlap: true`。
- 新分区可以在同一 spec 的后续操作中按 `label` 引用。

## 放不下时：新建图页

现有图页的分区框已经占满时，用 `schpage.py` 新建一张图页：

```bash
python "<skill-dir>/scripts/schpage.py" "<工程.eprj3>" \
  --title P2 --region "New block" --pins 12 --apply --yes
```

行为：

- 从第一张现有图页复制图纸/标题栏：`SYMBOL` + `DEVICE` + 图片 `BLOB`，以及页面底板组件（`Title Block` / `Page Size` 等属性）。
- 新页注册到 `.eprj3` 的 `profile.sheets`，`schematic_uuid` 指向真正的原理图 UUID，不是目录名。
- 同时用 `add_region` 画第一个 `RECT` 外框和标签。
- 之后可以继续用 `schemedit.py` 在同一页向下叠放更多分区框。

分区尺寸按引脚总数分档：

| 档位 | 引脚总数 | 默认尺寸 |
|---|---|---|
| S | ≤20 | 240×180 |
| M | 21–50 | 360×270 |
| L | >50 | 480×360 |

`schpage.py --pins N` 会自动选档位并放在新页左上角；`add_region` 也可以只给 `pins`，由系统自动找空位。

当前限制：新页支持分区框、文字、跨页克隆元件和电源旗标。

## 新建一个功能块的完整示例

```json
{
  "page": "Schematic1/P1",
  "operations": [
    {
      "op": "add_region",
      "label": "New block",
      "bbox": [1200, 225, 1500, 500]
    },
    {
      "op": "add_component",
      "region": "New block",
      "template": "C5",
      "ref": "C31",
      "value": "1uF",
      "x": 1250,
      "y": 300
    },
    {
      "op": "add_wire",
      "region": "New block",
      "points": [[1230, 300], [1210, 300]],
      "net": "NEW_NET"
    },
    {
      "op": "add_text",
      "region": "New block",
      "text": "New block",
      "x": 1250,
      "y": 330
    }
  ]
}
```

## 写入与复验

- 只追加记录，不重写既有记录。
- 写入前备份；写入后重新打开工程解析。
- 必须验证：
  - 新器件存在；
  - 新分区存在；
  - 新器件归入目标分区；
  - 没有新增结构性错误。
- 结构性错误（重复位号、网络冲突、电源短路、NC 被接、引脚落在导线中段）→ 自动回滚。
- 新器件暂时悬空、单端网、无名网络等 → 允许，作为“设计进行中”报告，不自动回滚。

## 明确不支持

- 移动/旋转已有元件（会牵扯已有连线，暂不做自动）。
- 删除元件/导线。
- 自动布线、自动扇出、差分对。
- 从零创建全新符号/封装；只能克隆工程里已有的元件。
- 斜线导线。
- 跨分区自动连线。
- 用独立 LINE 拼出来的功能框（当前只识别 RECT）。

## 与修正器的区别

| | `schfix.py` | `schemedit.py` |
|---|---|---|
| 目标 | 修已有问题 | 新增/改动设计 |
| 默认 | dry-run | dry-run |
| 写入 | 追加 ATTR 覆盖 | 追加 COMPONENT/WIRE/LINE/TEXT/RECT |
| 复验 | 目标问题消失且不新增 error/warning | 结构错误回滚，允许设计中的悬空 |
| 输入 | 自动从检查结果规划 | 显式 JSON spec |
| 区域 | 计划带区域标签 | 所有操作必须落在区域内 |
