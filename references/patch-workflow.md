# 已有原理图的按需修改（属性级 + 增删 + 连接级）与差量校验

不同于 `design-workflow.md` 的"从零画一块"或 `edit-workflow.md` 的"分区重建"，
本流程处理**在已有电路上按需求做小改动**：改阻值、换封装、改网名，增删少量
元件，或断开/改接某个引脚，并证明**只改了该改的**。

三类操作：

* **属性级**（不碰几何）：`set_value` / `set_attr` / `rename_net`
* **元件级**（小规模增删）：`add_part` / `add_group` / `delete_part` / `connect_pin`
* **连接级**（断脚/改接）：`disconnect_pin` / `rewire_pin` / `trim_wire`

## 0. 布局原则

- **对已有原理图修改，尽量不动原有布局**：不移动既有器件、不绕动既有导线。
- **新增电路另找位置**：`add_group` 用布局模板定相对位置与朝向（如 `led_branch`
  / `series_chain` / `row_2pin` / `decoupling_row`），自动在分区内找不与现有
  器件/导线重叠的空位；组内连接画实线（同列/同行且无阻碍时），对外连接用
  「短引线 + 网名」。
- 想让新增电路紧凑可读，就给它选合适的模板：**朝向对齐后，连线就是直线**，
  不需要绕障布线。

## 1. 两个概念

**网表差量（delta）**——改前改后各拍一张快照，比出：

* 器件：新增 / 删除 / 改值 / 改封装 / 移动；
* 网络：新增 / 消失 / 成员变化 / **改名**（成员相同、名字不同单独识别）。

**期望契约（expect）**——在 spec 里写"我认为这次改动应该产生什么差量"。
写入后自动比对，不符就回滚。

## 2. patch spec

```json
{
  "page": "Schematic1/P5",
  "region": "MCU Test",
  "ops": [
    {"kind": "set_value",  "ref": "C3", "value": "1uF"},
    {"kind": "set_attr",   "ref": "U2", "key": "Footprint", "value": "SOT-223"},
    {"kind": "rename_net", "from": "NRST", "to": "MCU_RESET"},
    {"kind": "add_part", "ref": "C500", "value": "100nF",
     "template": "C301", "x": 950, "y": 500, "rotation": 90,
     "connect": {"1": "+3V3", "2": "GND"}},
    {"kind": "delete_part", "ref": "R9"}
  ],
  "expect": {
    "values": {"C3": "1uF"},
    "footprints": {"U2": "SOT-223"},
    "nets_renamed": {"NRST": "MCU_RESET"},
    "parts_added": ["C500"],
    "parts_removed": ["R9"]
  }
}
```

### op 类型

| kind | 字段 | 说明 |
|---|---|---|
| `set_value` | `ref`、`value` | 改器件值。同时处理 `Name`/`Value` 的三种存法（字面值 / `={Value}` 模板 / Name 为空） |
| `set_attr` | `ref`、`key`、`value` | 改**已有**属性（Footprint、Manufacturer Part…）。属性不存在会报错，不会新建 |
| `rename_net` | `from`、`to` | 改网名：改该页所有 `NET` 属性值等于 `from` 的导线 |
| `add_part` | `ref`、`template`、`x`、`y`、`rotation`、可选 `value`/`mirror`/`connect` | 克隆已有器件符号放一颗新器件。`connect` 是 `{引脚号: 网名}`，按网名生成短导线并入已有的网 |
| `add_group` | `template`、`slots`、`symbol`、可选 `value`/`nets`/`at`/`place` | **小块新增走模板**：`slots` 是 `{ref: 槽位名}`（如 `{"R1":"resistor","D1":"led"}`），`symbol` 是 `{ref: 克隆源位号}`，`nets` 是 `{网名: ["REF.PIN", …]}`。位置/朝向由模板算；不写 `at` 时自动找空位；组内有 ≥2 脚的网画实线（直线/L 形，避开引脚与已有导线），只有 1 脚的网用短引线并入已有网——**电源/地用旗标符号，其余用网名** |
| `delete_part` | `ref` 或 `id` | 删一颗器件（或旗标；旗标 ref 为空时用图元 `id`），并清理它连着的导线：只连着它的线整条删掉；还连着别的引脚的线**剪掉通向被删器件的那一段**（保留其余部分），线路出现分支等无法安全裁剪时保留并提示 |
| `trim_wire` | `wire` | 单独给一条导线剪枝：把悬空端头裁掉（清理历史遗留的断头） |
| `connect_pin` | `pin`、`net` | 给**已有引脚**引一段带网名的短线：把没有网名的悬空脚（如 MCU 引脚）并进一条网。出线方向按引脚贴本体的哪条边（`geom.exit_dirs`） |
| `disconnect_pin` | `pin`、可选 `force` | 断开某脚：删掉贴着该脚的导线。**导线还连着别的真器件引脚时默认拒绝执行**并报出连着谁；加 `force: true` 才连带对方一起断开（会给出 warning） |
| `rewire_pin` | `pin`、`net`、可选 `force` | 改接某脚到另一条网 = 先断开（同上规则）+ 再从该脚引一段带新网名的短线 |

`add_part` 的 `template` 必须是工程里已有的器件（克隆源），且引脚必须落在分区内；
`region` 可写在顶层，也可写在单个 op 上。

**电源/地接线习惯**：`add_part` 的 `connect`、`add_group` 的单脚网、`connect_pin`、
`rewire_pin` 在接到电源/地（`+3V3` / `GND` / `+5V` / `VCC` 等）时，若工程里有
该网的旗标符号，会自动放一个**旗标**（`add_flag`）而不是在导线上写网名：

* 导线只画到旗标处，**不带 `NET` 属性**——网名由旗标自身给出；
* 旗标朝向按 `patterns.flag_rotation(net, dx, dy)` 计算（方向是从引脚到旗标）；
* 工程里没有对应旗标符号的网（或普通信号网）仍用导线上的 `NET` 属性。

### expect 字段

| 字段 | 校验内容 |
|---|---|
| `values` | 值恰好变成这些（多改一个也会报） |
| `footprints` | 封装恰好变成这些 |
| `nets_renamed` | 网改名恰好是这些 |
| `parts_added` | 新增器件恰好是这些 |
| `parts_removed` | 删除器件恰好是这些 |
| `final_nets` | 改后这些网的**最终成员**恰好是给定的引脚列表（适合断脚/改接） |
| `net_contains` | 改后这些网**至少包含**这些引脚（适合网很大、只想确认加进去了） |
| `floating` | 改后这些引脚应悬空（不在任何有名网、也不在任何 ≥2 脚的无名组里） |
| `connectivity_unchanged` | 没有新增/消失/成员变化的网（属性级操作用） |
| `geometry_unchanged` | 没有器件增删或移动（属性级操作用） |

不写任何一条 expect = 不做校验（不建议）。

## 3. 命令

```bash
# dry-run（默认）：只打印计划
python scripts/schpatch.py "<工程.eprj3>" --spec patch.json

# 写入（必须显式确认）
python scripts/schpatch.py "<工程.eprj3>" --spec patch.json --apply --yes

# 差量结果存成 JSON
python scripts/schpatch.py "<工程.eprj3>" --spec patch.json --apply --yes --json delta.json
```

写入流程：

```
属性级：拍快照 → 追加 ATTR 记录（同 id、更高 ticket）→ 重建 IR → 拍快照
           → 算差量 → 对 expect 校验 → 不符则恢复原文件

结构级：把 add_part/delete_part 翻译成 edit 的操作（add_component / delete_component
        / add_wire / delete_wire）→ 先 plan_edits → apply_edits（edit 自带写后校验）
        → 再算差量校验 expect → 不符则把所有图页恢复原文件
```

## 4. 已知边界

* **电源/地网不能改名**：`VCC`/`GND` 的网名来自电源符号的器件文档，
  不是导线上的 `NET` 属性。`rename_net` 只改后者；非电源网才适用。
* **只做小规模**：增删几颗器件可以；整块重排、换封装（引脚数变化）、大范围
  增删仍走 `design-workflow.md` / `edit-workflow.md`。
* **`add_part` 的连接是"短引线 + 网名"**：不是自动布线到已有引脚。
  它靠网名并入已有网（`+3V3` / `GND` / 已有信号网名）。
* **网名是全工程共享的**：新给一条网起名时，如果别的图页已有同名网，会被合并成同一条网
  （P5 的 `PC13` 会并到 P1 的 `PC13`）。只想在本页用，就起页内唯一名（如 `P5_PC13`）。
* **`delete_part` 只删悬空导线**：一条导线还连着别的器件引脚时保留并提示。
  删完留下的悬空引脚 / 悬空旗标不会自动清理，会在 L0 检查里暴露出来。
* **`set_attr` 不改符号**：只改属性值；换符号/换封装外形是另一回事。
* **值改了，封装与料号不会跟着变**：改完值后若要 BOM 一致，需自行再用
  `set_attr` 改 `Footprint`/`Manufacturer Part`。
