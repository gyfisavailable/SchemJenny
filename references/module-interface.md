# 模块接口（一级分区端口契约）

模块 = 一级分区（功能块）。模块可以内部重构 / 整体替换，但必须保持它和
其它模块之间的**接口**不变。接口在数据上就是一组**端口**：

```
端口 Port
  net                边界网络名（如 OSC_IN、+3V3）
  direction          in / out / bidir / power / unknown
  power              是否电源网
  internal_pins      模块内接在该网上的引脚（"U1.7"）
  external_pins      模块外接在该网上的引脚（别的模块 + 页外）
  external_modules   对端模块（kind 列表）
```

一条网络在模块内有引脚、同时模块外也有引脚 → 它就是该模块的一个端口。
只在模块内部出现的网络 == 内部网（`internal_nets`），不算接口。

## 契约（contract）文件

`schmodule.py --json` 导出的是「模块 + 端口」的快照：

```json
{
  "page": "Schematic1/P1",
  "modules": [
    {"id": "REGULATOR", "label": "电源转换", "refs": ["U2"],
     "ports": [{"net": "+5V", "direction": "power", "power": true,
                "internal_pins": ["U2.1"],
                "external_pins": ["J1.1", "..."],
                "external_modules": ["HEADER"]}],
     "internal_nets": []}
  ]
}
```

## 工作流

```bash
# 1) 没有手画框时先推断一级分区（功能分组）
python scripts/schpart.py "<工程.eprj3>" --page Schematic1/P1 --json parts.json

# 2) 导出模块接口契约
python scripts/schmodule.py "<工程.eprj3>" --page Schematic1/P1 --json contract.json

# 3) 改这个模块的内部（换器件 / 用模板重排 / 需要时按用户给定料号重新选型……）

# 4) 校验接口没被改坏（只比端口集合 + 每个端口的外部引脚）
python scripts/schmodule.py "<工程.eprj3>" --page Schematic1/P1 --check contract.json
```

`--check` 的判定（`modinterf.diff_ports`）：

* 端口丢失 / 多出端口 → ✗；
* 某端口 `external_pins` 变化 → ✗；
* `internal_pins` 变化（模块内部换了器件）→ 允许，不算问题；
* `internal_nets` 变化 → 允许。

退出码：0 = 全部一致；1 = 有模块对不上。

## 三种改造和接口的关系

| 改造 | 接口是否变 | 做法 |
|---|---|---|
| 换一个 LDO 方案（同封装/同脚序的替代料或不同 LDO） | 不变 | 新方案引脚接到原来的 VIN/VOUT/GND 端口网；契约一致即可 |
| 换一个接口（比如 Type-C 换别的连接器） | 不变（前提是端口集合一致） | 新连接器接回原端口网（USB_DP/USB_DM/+5V/GND …） |
| 给 ADC 输入加一级前级 | **要变** | 原 ADC_IN 网在插入点被拆成两段：前级输入仍叫 ADC_IN（对连接器），前级输出改叫新网（对 ADC 引脚）；这时要先显式改接口/拆网，再校验 |

前两种是「接口保持型替换」；第三种是「接口变更型改造」，需要额外提供
拆网/改网名操作（目前还没做）。

## 当前限制

* 端口以**网络**为粒度；同一网络上的多点连接算一个端口。
* `direction` 取自符号 pin_type（LCSC 符号大多是 Undefined → unknown），
  只有 `power` 标记是可靠的。
* 接口校验只比 net + external_pins；想按「功能语义」校验（如必须提供
  3.3V/500mA）还需要在契约里加电气参数（未做）。
* 模块分组的来源：`autopart.infer_partitions`（无框）或已有 RECT 分区。

## 通用模块替换（`schreplace.py`）

接口保持型的「换掉模块内部」已经做成一条命令，内部重建直接复用
`design.build_design_plan`（模板槽位 / 脚本布局 / 布线器 / 电源旗标）。

```bash
python scripts/schreplace.py "<工程.eprj3>" --spec replace.json          # 预检（dry-run）
python scripts/schreplace.py "<工程.eprj3>" --spec replace.json --apply --yes
python scripts/schreplace.py "<工程.eprj3>" --spec replace.json --json result.json
```

`replace.json` = design.json 同款 + `module`：

```json
{
  "page": "Schematic1/P1",
  "module": "REGULATOR",
  "components": [
    {"ref": "U2", "template": "U2"},
    {"ref": "C81", "template": "C37", "value": "1uF"}
  ],
  "nets": {
    "+5V": ["U2.1", "U2.3", "C81.2"],
    "GND": ["U2.2", "C81.1"],
    "VDD_LDO": ["U2.5"]
  },
  "layout_groups": [{"label": "LDO", "members": ["U2", "C81"]}],
  "area": [230, 540, 470, 680]
}
```

* `module`：autopart 推断出的模块 kind 或中文名（也可用 `refs` 显式给成员）；
* `components[].template`：工程里已有器件的位号（可在别的页）；完全新的
  LCSC 器件先注入符号文档/有模板后再用；
* `area`：可选，重建落点 `[x1,y1,x2,y2]`；默认旧模块器件包围盒外扩 24；
* `layout_mode` / `existing` 会被忽略（重建 = 全部按新建处理）。

流程（`schir/modreplace.py: replace_module`）：

1. 旧模块契约（端口 + 外部引脚）；
2. 预检：每个旧端口网在新 `nets` 里至少有一个新器件引脚 —— 否则直接报错；
3. **先**用 `build_design_plan` 在模块子区域（`region_override`）里算布局布线；
   模板可以是旧模块自己的位号（`allow_existing_refs`）；
4. 删旧件（`delete_part`，修剪导线）+ 预判并清掉区域里会悬空的旗标；
5. 与重建 ops 合并成**一个 edit 计划**（`_region_cleared_before` 允许同位号
   重建）；单引脚端口网（模板只处理 ≥2 脚的网）单独补网名短线 / 旗标；
6. 写入 → 用 `diff_ports` 重算契约（按新成员），不一致就恢复页面文件并报错。

已知边界：

* `components[].library` / `lcsc` 的库器件路径（走 EDA API 放）还没接进这条命令；
* 重建声明的新模块成员与 autopart 事后推断的成员可能不同（例如新加的去耦
  电容会被归到主控核心）——契约校验用的是 spec 里声明的新成员；
* 「接口变更型」（插入前级、拆网改名）仍要走手工操作并重新导出契约基线。
