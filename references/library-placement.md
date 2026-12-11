# 从嘉立创 EDA 综合库搜索并放置器件

解决“design.json 必须先有模板位号”的限制。

**搜索发生在设计阶段，不在放置阶段**：

```text
design.json（含 lcsc/query）
  → schlib.py 解析库器件、符号几何、引脚定义
  → design.resolved.json
  → 布局/布线
  → schplace.py 按 resolved 结果放置
  → 导出网表复验
```

放置阶段不再搜索；它只消费设计阶段已经确定的 `libraryUuid` + `name` + 引脚。

## 前提

工程已经在嘉立创 EDA 专业版中打开（GUI 或 `lceda-pro open`）。
这一步走 EDA Source API，不再直接改 `.esch2`。

## 设计阶段：解析器件库

`design.json` 可以直接写 LCSC 或搜索词：

```json
{
  "page": "Schematic1/P5",
  "region": "MCU Test",
  "components": [
    {"ref": "R900", "lcsc": "C25804", "value": "1k"},
    {"ref": "U2", "query": "MP1584EN", "name": "MP1584EN-LF-Z"}
  ],
  "nets": {
    "+3V3": ["R900.1"],
    "GND": ["R900.2"]
  }
}
```

```bash
python scripts/schlib.py \
  --project <工程.eprj3> \
  --spec design.json \
  --apply
```

输出 `design.resolved.json`：

- `library.item`：`libraryUuid` / `name` / `supplierId` / `symbol` / `footprint`
- `library.geometry`：包围盒、引脚坐标、所在边、长度
- `pins`：引脚号列表
- 校验 `nets` 里的 `REF.PIN` 是否真实存在

## 放置阶段：schdesign 两阶段

`schdesign` 已接入 resolved：

```bash
python scripts/schdesign.py <工程.eprj3> \
  --spec design.resolved.json \
  --apply --yes
```

它检测到 `library.source == "library"` 后：

1. 把模板器件和库器件统一算布局；
2. 库器件用 EDA API 放到算好的坐标；
3. 模板器件/功能框走文件写入；
4. 全部器件就位后，再对现有器件布线并复验。

`--layout-only` 只做到第 3 步。

也可以单独放置一个库器件：

```bash
python scripts/schplace.py \
  --project <工程.eprj3> \
  --page P5 \
  --resolved design.resolved.json \
  --ref R900 \
  --designator R900 \
  --x 100 --y 300 \
  --apply --yes
```

`--resolved` 模式不再搜索，直接用设计阶段确定的库身份。

## 临时搜索（调试用）

```bash
python scripts/schplace.py \
  --project <工程.eprj3> \
  --page P5 \
  --query "STM32F103C8T6" \
  --geometry
```

这不是主流程；正式设计请先 `schlib.py`。

## 参数说明

| 参数 | 说明 |
|---|---|
| `--project` | 工程路径，用于匹配已打开会话 |
| `--session` | 会话不唯一时显式指定 |
| `--page` | 图页名，如 P5 |
| `--schematic` | 原理图名，默认 Schematic1 |
| `--query` | 模糊搜索关键字 |
| `--lcsc` | 立创 C 编号，精确匹配 |
| `--name` | 候选不唯一时指定器件名 |
| `--x/--y` | 器件锚点；`--apply` 必填 |
| `--designator` | 指定位号；省略由 EDA 分配 |
| `--rotation` | 旋转角，默认 0 |
| `--mirror` | 是否镜像 |
| `--geometry` | dry-run 时输出符号几何 |

## 为什么坐标不是中心

`SCH_SourcePrimitiveComponent.add` 的 `x/y` 是**器件锚点**，不等于外形中心，
也不含引脚长度。正式布局前应先用：

```javascript
await eda.lib_Symbol.getGeometry(symbol.uuid, symbol.libraryUuid)
```

读取 `boundingBox`、`pins[].x/y/side/length`，再算锚点和出线方向。
`schplace.py --geometry` 已封装这一步。

## 已验证

在临时副本上放置 `0603WAF1002T5E`（LCSC C25804，1 kΩ 0603）：

```text
designator: R900
primitiveId: f3795f3445c37dcd
position: (100, 300)
pins: 1=(80,300), 2=(120,300)
```

关闭会话后重新解析 `.esch2` 能读到 R900，说明落盘成功。

## 已验证

- `schlib.py` 解析 C25804 → `0603WAF1002T5E`，引脚 `1/2`，几何 `1=(-20,0)`、`2=(20,0)`。
- `schplace.py --resolved` 在临时副本放置 R900/R901/R902，关闭会话后 `.esch2` 可读。

## 已验证（schdesign 两阶段）

临时副本、模板 + 库器件混合：

```text
C900  template  C1
R905  library   0603WAF1002T5E
```

结果：C900 (28,782)、R905 (72,797)，`NET_MIX` 包含 C900.1 / R905.1，网表校验通过。

## 下一步

- 布局引擎直接用 `library.geometry` 的包围盒/引脚，减少自己推算旋转/镜像。
- 写完 API 后补 `waitForAllDocsConsistent`，再做 DRC / 视觉评价。
- 增量修改时保留已解析的库身份，不重新搜索。
