# 外部电路识别结果的导入接口（`schemjenny.circuit/1`）

**本工具不识别手册/图片里的电路。** 识别由别的 skill 完成；这里定义"识别结果
应该长什么样"，以及怎么把它接进本工具已有的布局/布线管线。

识别产物 → 本工具 → EDA 里的原理图，中间只有两份文件：

```
circuit.json            （外部 skill 产出，格式见下）
   │  schimport.py 校验 + 解析符号
   ▼
design.json             （本工具的 design spec）
   │  schdesign.py 摆放 + 布线
   ▼
Schematic1/xxx.esch2
```

## 1. 契约：`circuit.json`

最小形态——**只要有器件和连接**：

```json
{
  "format": "schemjenny.circuit/1",
  "name": "MC1496 平衡调制器",
  "source": "MC1496.pdf Fig.25",
  "parts": [
    {"ref": "U1", "value": "MC1496", "symbol": "mc1496dr2g"},
    {"ref": "R1", "value": "1.0k"}
  ],
  "nets": [
    {"name": "VCC", "pins": ["R1.1", "U1.6"]},
    {"name": "", "pins": ["R2.2", "C1.1"]}
  ],
  "ports": ["VCC"],
  "uncertain": [{"net": "", "note": "中心偏置网络待确认"}]
}
```

### 字段

| 字段 | 必填 | 说明 |
|---|---|---|
| `format` | 建议 | `schemjenny.circuit/1`；不写只告警 |
| `name` / `source` | 否 | 人读信息，`source` 建议写到图号/页码，便于追溯 |
| `parts` | **是** | 至少一个；每个元素要有 `ref` |
| `parts[].value` | 否 | 器件值/型号。**符号解析优先用它匹配工程里已放置的器件** |
| `parts[].symbol` | 否 | 符号名，作为 `value` 匹配失败后的第二候选 |
| `parts[].x / y / rotation / mirror` | 否 | 识别器若带出了相对位置就一并传；没有也不影响导入 |
| `nets` | **是** | 至少一条；每条 `pins` 是 `"REF.PIN"` 字符串数组 |
| `nets[].name` | 否 | 留空则自动命名 `N01`、`N02`… |
| `ports` | 否 | 对外端口网名；不在任何网里时告警 |
| `uncertain` | 否 | **识别器自己认为是猜测的部分**，会原样转成 warnings，让人只核对这些 |

### 约定

* 引脚写成 `REF.PIN`，`PIN` 是符号上的引脚编号（字符串）。
* 一条网只有一个引脚是允许的（通常是"对外端口"），只告警不报错。
* 同一个引脚出现在两条网里 —— 告警（通常说明识别出错）。
* 网名建议沿用图上的标注；电源/地网用 `VCC`、`GND` 这类常见写法即可。

## 2. 导入

### 只校验契约（不需要工程）

```bash
python scripts/schimport.py circuit.json
```

### 校验 + 解析符号 + 产出 design spec

```bash
python scripts/schimport.py circuit.json \
    --project "<工程.eprj3>" \
    --page Schematic1/P1 --region REG_P1 \
    --out design.json
```

输出三类信息：

| 类别 | 含义 | 怎么办 |
|---|---|---|
| **错误** | 契约结构不合法 | 让识别 skill 改，或人工修 JSON |
| **缺符号** | 工程里没有能克隆的对应器件 | 先在工程里放一个该型号（或补库），再重跑 |
| **提示** | 单脚网、存疑标注、重复引脚 | 人看一眼 |

退出码：`0` 全部解析成功；`1` 有错误或缺符号。**缺符号时会照样写出 spec**，
方便先看还缺什么。

## 3. 接入布局/布线

```bash
python scripts/schdesign.py "<工程.eprj3>" --spec design.json
python scripts/schdesign.py "<工程.eprj3>" --spec design.json --apply --yes
```

`design.json` 就是本工具既有的 design spec（`components` + `nets` + 可选
`layout_groups`）。所以：

* **只给了网表**：`layout_mode` 用 `script`，脚本用代价函数自动摆；
* **同时给了分组/槽位**（识别器能认出"这是晶振、这是去耦行"）：
  `layout_mode` 用 `template`，在 `circuit.json` 里补 `layout_groups`，
  脚本按模板算坐标；
* **想先只摆器件不布线**：`schdesign.py ... --layout-only --apply --yes`。

## 4. 符号从哪来

导入只做**解析**，不负责**造符号**。解析规则是：拿 `value`（再退到 `symbol`）
去匹配工程里已放置的器件，命中就克隆它的符号。

所以工程里没有的型号，有两条路：

1. 在 EDA 里手动放一个该型号（一次），之后导入就能认出；
2. 从立创库取符号再注入。线上检索已跑通（`GET /api/szlcsc/eda/product/list`、
   `/api/devices/<uuid>`、`/api/components/<uuid>`，请求需带 `Origin` /
   `Referer` / `X-Requested-With`，否则返回 418），但"库格式 → 工程格式"的
   转换尚未提供，属于后续工作。

## 5. 一个已知的边界

导入进来的器件，其**引脚排布以工程里的符号为准**。如果手册里的画法把引脚
排得不一样（MC1496 就是：手册把 8/10 放左上、1/4 放左下、2/3 放顶部、14/5
放底部），需要先手工把符号的引脚排布改掉：改**同一个 PART** 的 PIN 记录可以；
新建一个 PART 变体会导致 EDA 丢弃该器件。

识别器若在 `circuit.json` 里带了 `x/y/rotation`，这些是**参考位置**，
`schdesign` 当前不直接采用（布局仍由脚本算）。需要"照手册原样摆"时，
把这几个坐标换算成 `layout_groups` 的槽位更稳。
