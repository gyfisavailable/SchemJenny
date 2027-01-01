# 二级分区模板布局 · 工作流

## 为什么换路线

旧路线让脚本自己求解布局（`grouplayout.py`）：把「连接脚与伙伴脚同轴」当硬约束，
逐个器件枚举 `旋转 × 镜像 × 方向 × 间距`，用代价函数选最优。

它在**小组**（晶振、LED 支路）上有效，但在真实分区上暴露三个结构性问题：

1. **候选空间爆炸**：48 脚芯片 + 20 脚排针时，候选组合多到只能靠拍脑袋定权重，
   改一个权重，另一个组就变差，没有收敛点。
2. **不可复现**：位置由「谁先被贪心选中」决定，加一颗电容就可能让整片布局洗牌。
3. **不可评审**：没有人能从代码里读出「晶振应该在芯片左边」这种设计意图；
   出了问题只能调权重试。

新路线把**相对位置**这一层从算法里拿出来，变成可读、可评审、可积累的模板：

```text
AI：选模板 + 把器件分配到具名槽位（谁在哪个槽）
脚本：槽位 -> 坐标；枚举朝向让引脚朝对方向；组间按 place 拼装；布线；复验
```

这正是老师建议里「布局模板应当作为长期积累的核心资产」那条的落点，
也是 `docs/老师的建议.txt` §4.2「给每种功能模块定义布局风格」的具体实现。

## design.json 写法

```json
{
  "page": "Schematic1/P5",
  "region": "MCU Test",
  "layout_mode": "template",
  "components": [
    {"ref": "U101", "template": "U1", "value": "STM32F103C8T6"},
    {"ref": "Y101", "template": "Y1", "value": "8MHz"},
    {"ref": "C101", "template": "C1", "value": "20pF"},
    {"ref": "C102", "template": "C1", "value": "20pF"}
  ],
  "nets": {
    "OSC_IN": ["C101.1", "U101.5", "Y101.1"],
    "OSC_OUT": ["C102.1", "U101.6", "Y101.2"],
    "+3V3": ["U101.1"],
    "GND": ["C101.2", "C102.2", "U101.8"]
  },
  "layout_groups": [
    {"label": "MCU 核心", "template": "chip_core", "place": "center",
     "slots": {"U101": "chip"}},
    {"label": "晶振", "template": "crystal_2pin", "place": "left",
     "slots": {"Y101": "xtal", "C101": "cap", "C102": "cap"}}
  ]
}
```

`layout_mode` 可以省略：出现 `slots`、或 `template` 名命中内置模板时自动走模板路线，
否则保持旧的脚本求解，老 spec 行为不变。

### 二级分区字段

| 字段 | 必填 | 说明 |
|---|---|---|
| `label` | ✓ | 二级分区名；只用于布局与报告，不画可见框 |
| `template` | ✓ | 内置模板名（见下表） |
| `slots` | ✓ | 器件到槽位的分配，三种写法等价（见下） |
| `members` | | 可省略：缺省时从 `slots` 反推，避免同一批位号写两遍 |
| `place` | | `left` / `right` / `above` / `below` / `edge_left` / … / `center`；缺省取模板默认方位 |
| `zone` | | `[x1,y1,x2,y2]`；给了就钉死绝对区域，不再参与自动拼装 |

二级分组的写法与命名规范见 `references/partition-guide.md`：一组一模板、一级区恰好
一个 `place: center` 中心组、组内成员覆盖且互斥、不按器件类型分组。`schdesign` 的
计划阶段会自动校验（`partition_policy: strict` 可把规范类 warning 升为 error）。

### slots 的三种写法

```json
"slots": {"Y101": "xtal", "C101": "cap", "C102": "cap"}   // 位号 -> 槽位
"slots": {"xtal": "Y101", "cap": ["C101", "C102"]}        // 槽位 -> 位号（可数组）
"slots": [{"ref": "C101", "slot": "cap"}, ...]            // 数组形式
```

键同形（既是槽位名又是位号）时按**槽位名**解释——模板槽位名是受控词汇，位号不是。

`repeat: true` 的槽位可接纳多个器件，第 i 个实例的坐标是 `(x + i·step.x, y + i·step.y)`，
顺序由书写顺序决定。

## 内置模板

| 模板 | 槽位 | 语义 | 布局方式 |
|---|---|---|---|
| `buck_converter` | 无（纯网表自动推导） | **Buck 同步/异步降压电源功率流**：左 `VCC`/`VIN`+`Cin` 与控制阶梯，右 `BST`+`SW`+续流二极管+`L`+`FB`+`Cout`+`PGOOD` | buck_converter |
| `boost_converter` | 无（纯网表自动推导） | **Boost 异步/同步升压电源功率流**：左 `Cin` 抬升至顶部母线，芯片上方水平电感 `L(VIN↔SW)`，右接整流二极管或芯片 `VOUT` 引脚群 + `FB` + `Cout` | boost_converter |
| `buck_boost_converter` | 无（纯网表自动推导） | **四开关 Buck-Boost 升降压功率流**（如 TPS63020）：芯片正上方拱架电感 `L(L1↔L2)`，左 `VIN`/`Cin`+控制阶梯，右 `VOUT`/`FB`/`Cout`+`PG` | buck_boost_converter |
| `ldo_regulator` | 无（纯网表自动推导） | **LDO / 线性稳压电源功率流**（如 AMS1117/TLV755P/TPS73601/LM317）：左 `VIN`/`Cin`+`EN` 控制支路，右 `VOUT`+可选 `FB/ADJ` 分压与纹波电容+`Cout`+`PG` | ldo_regulator |
| `chip_core` | `chip` | 主芯片居中，其余组围着它拼装 | slots |
| `chip_container` | `chip` + `children` | **芯片容器**：外围子块按信号脚所在侧自动分配，优先级抢占 + 就近降级 | chip_container |
| `chip_container_below` | `chip` + `children` | 同上，但只接电源的子块统一放到芯片正下方 | chip_container |
| `opamp` | `amp` + `children` | **运放通用容器**（参照手工模板页）：运放居中，子块用 `at` 占位（in+/in-/shunt+/shunt-/feedback/out/v+ /v-/left/right/above/below），每个位置可套串并联等任意模板 | opamp |
| `series_parallel` | 无（只有 `members` 即可） | 通用两脚件串并联网络：按网表推导拓扑，入口/出口可用 `source`/`sink` 指定，也用于 opamp 的子块 | series_parallel |
| `crystal_2pin` | `xtal`(series)、`cap`(shunt, repeat) | **两脚无源晶振 Pi 网络**：晶振横放居中，负载电容竖放两侧、GND 朝下 | series_parallel |
| `osc_4pin_passive` | `xtal`、`cap`(repeat) | **四脚无源晶振**：2 电极脚各带一颗负载电容到 GND，2 外壳地脚各自接地 | osc_4pin_passive |
| `osc_4pin_active` | `osc`、`cap`(可选)、`series`(可选) | **四脚有源晶振**：左 VCC(+去耦电容)/EN，右 OUT(+源端匹配电阻)/GND | osc_4pin_active |
| `reset_block` | `pullup`、`button`、`cap` | **串并联复合**：R 串在电源与 NRST 之间，SW 与 C 在 NRST 与 GND 之间并联 | series_parallel |
| `led_branch` | `resistor`、`led` | 限流电阻在上、LED 在下，电源朝上、GND 朝下 | slots |
| `decoupling_row` | `cap`(repeat) | 去耦电容一排，电源朝上、GND 朝下（默认远置芯片下方留出信号走廊） | slots |
| `diff_filter` | 无（只给 `members`） | 差分跨接 + 对地滤波（如 ADC 基准 `REFH/REFL` 跨接并联电容 + 两侧对地横放电容，左右侧自动镜像） | diff_filter |
| `header_pins_left` | `pins` | 排针引脚朝左（放分区右侧，引脚朝内） | slots |
| `header_pins_right` | `pins` | 排针引脚朝右（放分区左侧，引脚朝内） | slots |
| `ldo_3pin` | `regulator`、`cin`、`cout` | 三端稳压，输入/输出电容分列两侧 | slots |
| `series_chain` | `cell`(repeat) | 两脚件竖向串联，电源在上、GND 在下 | slots |
| `row_2pin` | `cell`(repeat) | 两脚件横排兜底 | slots |

列出当前版本：

```bash
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" --templates
```

### 间距参数（`pin_gap` / `branch_gap`）

两个值都是**净间隙**（器件本体之间的空隙），不是引脚间距：

| 参数 | 含义 | 默认 | 实测下限 |
|---|---|---|---|
| `pin_gap` | 串联链上相邻器件沿主轴的净间隙 | 30 | 22（R/SW 净隙只剩 2） |
| `branch_gap` | 并联支路之间的净间隙 | 46 | 随符号宽度变化 |

`crystal_2pin` 覆盖成 `pin_gap=30` / `branch_gap=0`：晶振两侧电容**贴着本体边缘**排，
整组宽 140。`reset_block` 用 `pin_gap=30`（R/SW 净隙 10）/ `branch_gap=40`。

> **晶振的 `branch_gap` 同时决定"两颗电容相距多远"。**
> 电容挂在晶振的两个引脚上，而晶振两脚相距 40 是符号固定的，
> 所以两电容间距 = 晶振跨度 + 2×`branch_gap`，只有 `branch_gap` 可调。
> 竖放时：20 → 相隔 100（偏散）、12 → 84、**0 → 60（贴边，推荐）**。
>
> `branch_gap=0` 让**引脚占位框**相贴，但符号本体之间仍有 22 单位实距——
> 引脚包围盒带 PAD（外扩 10），"占位相贴"不等于"画在一起"。
> 有测试锁住这一点，防止将来调成负值把电容压进晶振。

调参时可以写一个和 `probe/tune_gaps.py` 类似的扫描脚本（本地开发脚本，**不随 Skill 分发**），
它会报每档的净间隙与是否重叠：

```bash
# 需要本地开发树（含 probe/），装包用户没有这个目录
python probe/tune_gaps.py "<工程.eprj3>"
```

自己扫的话，只要对模板的 `branch_gap` 逐档改值、跑一次
`schdesign.py --layout-only`，再用 `--json` 导出的计划比对坐标即可。

## 两种组内布局方式

模板的 `topology` 决定组内器件怎么摆。`topology` 是**注册表**，不是硬编码分支：

```python
@register_topology("bridge")
def _layout_bridge(ctx: SolveContext) -> Fragment: ...
```

新增形态只需要写一个 solver 并注册，`_plan_group` 的分派代码不用动。
`get_template` 会在取模板时校验 `topology` 是否已注册，拼错立即报错并列出现有选项。

| topology | 谁决定位置 | 适用 |
|---|---|---|
| `slots`（默认） | 模板里的槽位坐标 / `after`+`side` 相对关系 | 芯片、排针、去耦排、晶振 |
| `series_parallel` | 从**网表**推串并联树，按引脚级对齐 | 复位、分压、RC 滤波、LED 支路 |
| `bridge_4arm` | 从**网表**推四臂桥角色，摆成矩形 | 惠斯通电桥、整流桥、H 桥 |
| `opamp` | 运放单元居中，子块按 `at` 指定位置（输入串联/分路、反馈、输出串联、电源） | 单运放 / 双、四运放的每个单元 |

## bridge_4arm：四臂桥

桥式的四臂**不可串并联约简**——两个基本环共享同一根横臂，`build_topology`
对整流桥直接返回 `None`，对 H 桥虽能约简但会画成两列、丢掉"中点交叉"这个惯例。
所以判断依据不是"代数能否约简"，而是"这块电路属于哪种惯例画法"。

画成矩形（教科书惯例）：

```text
rail_up ┌───┬───────┬───┐
        │  arm_a_up  arm_b_up
        ├─ mid_a ── mid_b ─┤      ← cross 横臂
        │  arm_a_dn  arm_b_dn
rail_dn └───┴───────┴───┘
```

模板**不需要 slots**（`requires_slots=False`）：五个器件的角色全部由网表推导。
AI 只列 `members`：

```json
{"label": "电桥", "template": "bridge_4arm", "place": "center",
 "members": ["R501", "R502", "R503", "R504", "R505"]}
```

识别规则：

1. 恰好 5 个两脚件；
2. 恰好 2 个中点网络（各连 3 个脚：两个臂 + 横臂）；
3. 恰好 1 个器件跨接两个中点 → 横臂；
4. 剩下 2 条网络是供电轨（各连 2 个臂的另一脚），非 GND 的那条朝上。

关键几何：

- **横臂的引脚间距决定两列间距**——横臂两端正好落在两个中点上，零短接线；
  `column_gap` 只能撑更宽（代价是补水平短接），不能压得比横臂还窄；
- 上下臂的中点脚必须与横臂**同高**（精确共线），否则中点出现台阶线；
- 臂的朝向由 `exit_dirs` 反查：中点脚朝内、供电轨脚朝外。
  符号不支持该朝向时直接报错，不静默画歪。

### 中点可以是无名网络

用户新画的桥往往完全没有网名，只有连接关系。要求先手工命名才能自动布局，
是把工具的约束推给用户。所以 solver 吃 `net_groups`：

```python
net_pin_groups(ir)   # {"+3V3": [...], "GND": [...], "unnamed#3": [...], ...}
```

有名网络用网名当标识，无名组用 `unnamed#k`（按排序编址，保证可复现）。
**有名网络优先**：`net_groups` 只做兜底，不会覆盖 spec 里声明的网名。

## Solver 契约：Fragment

每种 solver 都返回同一个 `Fragment`，上层拼装只看这个结构：

```python
@dataclass
class Fragment:
    comps:    list          # 已摆好 x/y/rotation/mirror 的器件
    bbox:     tuple         # 与 comps 一起算好的包围盒
    anchors:  dict[str, list[tuple[float, float]]]   # 网络 -> 该网在本片段内的引脚
    entries:  list[dict]    # 报告用的槽位落点
    instances: list[tuple]  # (slot, index, ref)
```

`anchors` 是让「模板调用模板」成立的关键。之前 solver 只返回 `(instances, entries)`，
内部算出的引脚位置被丢掉，上层只能按**包围盒中心**对齐——
晶振符号高度一变就错位。有了 anchors，父模板才能说
「把晶振的 `OSC_IN` 锚点对到 U1.5 左侧 30 单位」。

`Fragment.translate(dx, dy)` 会同时搬 comps、bbox、anchors、entries，
所以子块被父模板整体平移后，锚点自动跟着走，不需要重新计算。

包围盒把**符号锚点**一起包进来（排针的锚点落在引脚包围盒之外），
因为写入层按锚点判定器件归属，漏掉会让拼装后的锚点被推出分区。

## series_parallel：串并联复合结构

复位电路不是"三个器件并排"，而是一个两端口网络：

```text
+3V3 ──[R]──┬── NRST ──┬──[SW]──┐
            │          │        │
            └──────────┴──[C]───┴── GND
```

写模板时只需要声明**成员与语义**，拓扑由脚本从 `nets` 推导：

```python
Template(
    name="reset_block",
    topology="series_parallel",   # 关键
    axis="y",                      # 串联主轴：电源在上
    pin_gap=40.0,                  # 串联相邻器件「引脚到引脚」的距离
    branch_gap=46.0,               # 并联支路之间的横向间隙
    slots=(
        Slot("pullup", "上拉电阻", aim=(("power", "up"), ("signal", "down"))),
        Slot("button", "按键",     aim=(("signal", "up"), ("gnd", "down"))),
        Slot("cap",    "去抖电容", aim=(("signal", "up"), ("gnd", "down"))),
    ),
)
```

脚本做的事：

1. `twoterm.build_topology` 从网表推出 `series(R, parallel(SW, C))`；
2. 每个器件按 `aim` + "入口朝上游、出口朝下游" 定朝向；
3. 递归摆放，**按引脚而非包围盒对齐**：
   - `series`：上一级的 out 引脚沿主轴偏移 `pin_gap`，成为下一级的 in 引脚锚点；
   - `parallel`：所有支路的 in 引脚落在**同一条线**上（共同节点必须精确共线）。
4. 出口端（GND）各自落位，由布线器各挂一个 GND 旗标。
   并联支路**不强行两端齐平**——SW 符号高 80、C 高 60，两端同时对齐在几何上不可能，
   原理图惯例就是信号端对齐、地端各自接地符号。

两个必须记住的坑：

- **不能相信 element 自带的 in/out 方向**。`build_topology` 里的方向取自符号引脚书写顺序，
  SW1 符号的 `pin2` 写在 `pin1` 前面，就会被记成 `GND→NRST`；方向反了以后脚本会把
  GND 脚放到 NRST 位置，器件整个翻过来叠在一起。入口网必须由拓扑流**显式下发**。
- **不能按包围盒对齐**。符号高度不同、本体中心不在引脚中点，中心对齐后引脚差 10 个单位，
  节点上就出现台阶线，看图时认不出这是一个节点。

`series_parallel` 只接受两脚器件（串并联是对两端口网络的定义），
遇到三脚件会直接报错；组内器件无法约成单一两端网络时也报错，并提示改用 `topology="slots"`。

> 不可约简的例子：整流桥（4 只二极管成环）。`build_topology` 会返回 `None`，
> 这类电路必须自己写 `bridge` solver，不能被 S/P 顺带处理。

### 晶振 Pi 网络：没有电源网也要能约简

两脚无源晶振 + 两颗负载电容是最常见的 Pi 网络：

```text
OSC_IN ──┬──[Y]──┬── OSC_OUT
         │       │
        [C1]    [C2]
         │       │
        GND     GND
```

等价于 `parallel(C1, series(Y, C2))`。但**组内只有 GND 和两个信号网**，
常规惯例（"非 GND 电源网 → GND"）必然失败。所以 S/P solver 多了一层
**信号链端点推断**（`_infer_signal_endpoints`）：

- 汇端取 GND；
- 源端取"排除 GND 后、连接数最多且在排序上最靠前"的网。

Pi 网络里两个信号网是对称的，选哪个当源端只决定左右镜像，电气上完全等价。
判据用**排序**而不是遍历顺序，保证同一份工程每次得到相同布局。

### shunt_attach：分路件挂节点，不沿主轴堆

Pi 网络在 S/P 树里是 `parallel(C1, series(Y, C2))`。若按字面实现，
`series(Y, C2)` 会把 C2 当成"串联链的下一级"堆在 Y 下面 —— C2.1 因此比 Y.2
低一整个 `pin_gap`，两条接口线高低不齐。接芯片时表现为导线连拐三个弯，
正是"晶振和芯片连接杂乱"的根源。

模板开 `shunt_attach=True` 后，**一端接 GND 的器件不推进主轴**，
而是横贴在它所在节点的旁边，引脚与该节点同高：

```text
OSC_IN ──┬──[Y]──┬── OSC_OUT      ← 两条接口线各自同高
        [C1]    [C2]
         │       │
        GND     GND
```

实现要点：挂点必须是**节点本身的坐标**（上一级的出口点），
不能用 `cur` —— 那个变量已经按 `pin_gap` 让出距离给下一级了。

### 偏移必须从本体边缘算，不能从引脚算

分路件的横向偏移量要从**上游器件的本体边缘**量起，不能从引脚量起。

引脚到本体边缘有一段内缩（晶振符号是 10 单位）。从引脚偏移时，
左右两侧的视觉间隙会差出一个内缩量 —— 实测是 18 vs 8，看起来一边挨着、一边空着：

```text
改前（从引脚偏移，branch_gap=40）
  [C101 20宽]←30→[   Y101 60宽   ]←20→[C102 20宽]     左 30 / 右 20

改后（从本体边缘偏移，branch_gap=20）
  [C101 20宽]←20→[   Y101 60宽   ]←20→[C102 20宽]     左 20 / 右 20
```

`_SpNode.head_box` 记住「链首器件的本体矩形」，`place_shunt(..., along=head_box)`
按边缘算偏移。这样 `branch_gap` 就是**净间隙**，可以直接按视觉需要调。

配套的另一个坑：`parallel` 里**两条支路都接 GND** 时（复位电路是
`parallel(C, SW)`），没有主干可贴，必须退回普通并排 —— 否则 `first` 一直是
`None`，布局直接崩。

### 晶振单独成区、离芯片远一点

晶振组可以用 `zone` 固定到一个独立区域：

```json
{"label": "晶振", "template": "crystal_2pin", "place": "zone",
 "zone": [140, 720, 340, 820],
 "members": ["Y101", "C101", "C102"]}
```

实测效果：晶振在左上角独立成排（`175~305, 770~785`），距芯片约 350 单位；
芯片侧只剩两条带 `OSC_IN` / `OSC_OUT` 标签的短 stub，不再有跨越全图的绕线。

> 远距离连接**必须**走网名：跨组超过 `CROSS_GROUP_SPAN`（`40.0`）时布线器自动改用网名，
> 这也是这里想要的结果 —— 单独成区的电路不该用长导线硬连。

## 四脚晶振：无源与有源是两种拓扑

四脚封装里引脚是**按角色**命名的，无源和有源完全不同，而且不同厂家编号顺序不一样。
所以角色一律从**网表**推，绝不按引脚号写死。

### `osc_4pin_passive`：四脚无源

2 个电极脚 + 2 个外壳地脚（对角分布），每电极一颗负载电容到 GND：

```text
[C_a]──┬── X(4pin) ──┬──[C_b]
       │             │
      GND           GND
```

识别判据：恰好 2 个非 GND 脚 + 2 个 GND 脚。不满足就报错并提示改用
`osc_4pin_active`——两个模板互相指路，比单纯报"识别失败"有用。

电极在封装里是对角的，两颗电容因此**一高一低、各向左右直接引出**（零折弯）。

### `osc_4pin_active`：四脚有源

VCC / GND / OUT / EN 各一个，左侧电源、右侧输出：

```text
[C]  VCC ┌─────────┐ OUT  [R]── CLK_OUT
 │   EN  │  OSC    │ GND
GND      └─────────┘      GND
```

识别顺序（重要）：

1. **GND** —— 网络角色是 GND；
2. **VCC** —— 网名属于电源，**或**该网挂着「另一端接 GND 的电容」（去耦电容）；
3. **OUT** —— 该网通向一个两脚串联器件（源端匹配电阻），或是点名的信号网；
4. **EN** —— 剩下的那个。

**两个可选件**：`series`（源端匹配电阻，如 33Ω）与 `cap`（电源去耦）。
它们缺席时**不许报错**——是设计选择，不是拓扑必需品。检测只在"存在"时用它们做判据。
四种组合（有/无 × 有/无）都有测试。

**使能脚**接地 / 拉高 / 悬空都可能，模板只保证它有朝外的空间，
接什么由网表决定，**模板不替设计者做主**。

#### 悬空的判据要排除电源与 GND

判"某脚是否悬空"时看"该网在组内连了几个脚"是不够的：电源和 GND 靠**全局旗标**
并网，在组内通常只有 1 个脚。把 VCC 当成悬空脚，整块电路就认不出电源了。

所以判据是：`没有网名`，或 `既不是电源/GND、且组内连接数 < 2`。

#### 有源晶振的 VCC 网最好起名

如果 VCC 网既没有名字、组内又没有去耦电容，就无法把 VCC 与 EN 区分开。
这时只有"唯一剩下的非 GND 脚没有歧义"的宽松情况下才能工作，否则会报错并
建议给电源网起名（`+3V3` 之类）或保留去耦电容。

> 实测参考页里 X4 的电源旗标 `Global Net Name` 是 `null`、`Device` 为空串，
> 也就是说**那条 VCC 网其实没有名字**（符号名是 3V3 但没带网名）。
> solver 靠"挂着 C36 到 GND"这个特征认出了 VCC，所以能跑通；
> 但把 C36 去掉后就认不出了。建议在 EDA 里给该网起名。

#### 实测：参考页 X4 的角色识别

```text
VCC  pin4  ← C36.1 挂着到 GND 的去耦电容
GND  pin2  ← 全局 GND
OUT  pin3  ← 通向 R38（源端匹配电阻）
EN   pin1  ← 完全悬空（用户当时的意图就是悬空）
```

四个脚全部识别正确。注意 `unnamed#k` 的编号是**按整页排序**生成的，
不是"本组的第 k 个"——参考页上有三组无源晶振，所以 X4 的 VCC 是
`unnamed#8` 而不是 `#7`。写网名映射前必须把整页网络列出来核对，
否则会把别的组的网当成这组的（这个坑踩过一次）。

#### 实测：写入页面时的网格冲突（已修）

布局本身没问题，但 `existing` 模式写入时反复被
`L0.PIN_ON_SEGMENT` 拦下、整页回滚。追到根因是**三方网格不一致**：

| 来源 | 坐标 |
|---|---|
| 求解器输出 | 锚点 y=721.6 → 引脚 741.8 |
| 反推的局部偏移 | 20.2（应为 20.0）→ 引脚 741.5 |
| 布线器写线 | 741.8 → 吸附成 742.0（0.5 网格） |

三者差 0.3~0.5，引脚落在导线**中段**（`t≈0.03`），触发致命规则。

**根因**：`local_pin_offsets` / `_local_offset` 用**页面上已归格的绝对引脚**
反推符号局部坐标。页面坐标经过 `_round` 归到 0.5 网格，反推必然带 0.3 量级误差。

**修法**：`Pin` 新增 `local_x` / `local_y`，在 IR 构建时直接从符号定义写入；
两个偏移函数都优先读它，缺失时才退回反推（兼容老工程与手工构造的 Part）。

修完后 `existing` 模式在已布线页面上一次通过——同一操作修复前连续失败 3 次。
本地测试（`tests/` 不随 Skill 分发）专门锁这条：含「反推会漂」和
「`geom` 与 `design` 两套实现必须一致」两组断言。

### 串联顺序不能信 children 的排列

`build_topology` 的 `_normalize` 只看 element 自带的 `in_net`/`out_net`，
而那个方向取自符号引脚书写顺序，可能是反的（复位电路的 SW1 就踩过）。
S/P 布局在 `walk` 和 `place` 两个阶段都改成**按 cur_net 贪心挑下一级**，
顺序错了也能自己找回来。

### 按拓扑角色自动认领器件（`Slot.role`）

`requires_slots=False` 的模板（晶振、桥式）不给 `slots`，而是按角色认领：

| role | 判据 | 例子 |
|---|---|---|
| `series` | 两端都不接 GND / 电源 | 晶振本体 |
| `shunt` | 恰好一端接 GND | 负载电容 |

判据只看网络角色，**不看位号前缀**（`Y`/`C` 这类命名习惯因工程而异）。
认领结果按位号排序，保证可复现。

晶振模板因此只需要列 members：

```json
{"label": "晶振", "template": "crystal_2pin", "place": "left",
 "members": ["Y101", "C101", "C102"]}
```

`members` **仍然必填** —— 角色由网表推导，但"哪些器件参与这个组"是设计意图，
网表里推不出来。

## 运放通用模板：opamp

运放电路都是"一个运放单元 + 挂在各引脚上的网络"：输入串联/分压/RC、反馈网络、
输出串联/负载、电源去耦……把**运放本体**和**每个位置挂的子电路**分开处理，
就能用同一个模板覆盖同相/反相放大、跟随器、积分/微分、有源滤波等大部分接法。

模板的几何参照工程里手工画的 **《运放通用模板》** 页（`SGM5100_AIG`）：

```text
                ┌─ feedback（反馈网络，水平，跨接 OUT ↔ IN-）─┐
                │                  V+                          │
  in- ──[in-]──●── IN- ──┤opamp├── OUT ───[out]── VOUT
  in+ ──[in+]──●── IN+ ──┤     ├── V-
               │
          shunt+（输入节点下方，竖直）
```

- 输入串联位在运放左侧、与对应输入脚同高，靠运放一侧的端口距引脚 `1.25·gap`；
- 分路位竖直放在输入节点（输入脚左侧 `0.5·gap`）下方，顶端端口比输入脚低 `0.375·gap`；
- 反馈位水平放在运放上方（中心在运放中心上方 `2·gap`），水平居中于运放；
- 输出串联位在运放右侧、与输出脚同高，靠运放一侧的端口距引脚 `0.625·gap`；
- `gap` 取模板 `side_gap`（默认 40），即输入串联位中心离运放中心 110、分路位 -60/-45、
  反馈位 0/+80、输出串联位 +85——与手工模板页的偏移一致。

`opamp` 模板是容器类：`slots` 只指定运放单元，具体电路写在 `children`，
每个子块用 `at` 占位并套任意模板（最常用的是 `series_parallel`）：

```json
{
  "label": "U1A 运放单元", "template": "opamp", "place": "center",
  "slots": {"U1A": "amp"},
  "children": [
    {"label": "IN+ 串联", "template": "series_parallel", "at": "in+", "members": ["R10"]},
    {"label": "IN- 串联", "template": "series_parallel", "at": "in-", "members": ["R11"]},
    {"label": "IN+ 分路", "template": "series_parallel", "at": "shunt+", "members": ["R12"]},
    {"label": "反馈网络", "template": "series_parallel", "at": "feedback", "members": ["R14"]},
    {"label": "输出串联", "template": "series_parallel", "at": "out", "members": ["R13"]},
    {"label": "电源去耦", "template": "series_parallel", "at": "v+", "members": ["C10"]}
  ]
}
```

`at` 的取值与含义：

| at | 位置 | 对齐规则 |
|---|---|---|
| `in+` / `in-` | 运放左侧 | 输入串联位：靠运放一侧的端口与输入脚同高，端口距引脚 `1.25·gap` |
| `shunt+` / `shunt-` | 输入节点下方 | 分路位：竖直，顶端端口落在输入脚左侧 `0.5·gap`、下方 `0.375·gap` |
| `feedback` | 运放上方 | 反馈位：水平居中于运放中心，中心高 `2·gap`；左端口接 IN-、右端口接 OUT |
| `out` | 运放右侧 | 输出串联位：靠运放一侧的端口与输出脚同高，端口距引脚 `0.625·gap` |
| `v+` / `v-` | 运放上方 / 下方 | 电源位：与电源脚**同列**（去耦等） |
| `left` / `right` / `above` / `below` | 纯方位兜底 | 子块只共享一个信号网时也沿该网对齐 |

要点的实现：

- **引脚角色靠引脚名识别**（`IN+` / `IN-` / `OUT` / `V+` / `V-`，兼容 `IN A+`、
  `VINA-`、`VOUTA` 这类带通道后缀的写法）；名称不足以区分时按常见双/四运放脚序兜底；
- **占位件可任意替换**：`in+/in-/shunt+/shunt-/feedback/out` 每个位置都接受任意子模板
  （`series_parallel` / `decoupling_row` / 子 `opamp` 等），占位电阻可以换成电容、
  串联 RC、并联网络或任何两脚件；
- **`series_parallel` 子块自动定向**：输入/输出/反馈位自动改用 `axis="x"`（水平展开），
  分路位保持 `axis="y"`（竖直）；未写 `source/sink` 时按子网络端点与运放实际网名补全，
  反馈网络按手工画法取 **IN- → OUT** 方向；
- **`at` 可省略**：按共享网推断——同时接 IN-/OUT 的为 `feedback`，只接 IN- 的为 `in-`，
  只接 IN+ 的为 `in+`，只接 OUT 的为 `out`，只接 V+/V- 的为 `v+`/`v-`；
- 同一位置可写多个子块（如 `in-` 同时挂输入串联与分路），按精确位置优先、冲突时就近避让；
- 组间拼装按 `place` 决定整组落位；多个运放组在分区里按 left/right/above/below 排开。

**一键生成脚本 `scripts/schopamp.py`**：把上面的 spec 写成 JSON（`units[]` 描述每个
运放单元：`ref` + `unit` + `as` + `place` + `children`；`components[]` 描述外围件；
`nets` 是网络表），脚本负责 `opamp` 模板布局 → `router.route` 布线 → 生成 schemedit
操作 → `set_attr`/写入，默认 dry-run。`rebuild: true` 时先 `clear_region` 再重建；
多单元器件克隆自工程里已有同型号单元（`opamp_template`），各单元共享 `opamp_unique_id`
（可写单个字符串，或 `{"U31": "gge101", "U32": "gge102"}` 这样的 位号→UID 映射；
都不写时按 页:位号 派生）。`groups[]` 可附加通用分组（如 `series_parallel` 的电源
去耦组：`label/template/place/members/source/sink`）；`filters[]` 里写 `sk_filter` /
`mfb_filter` 时，对应的运放单元在 `units[]` 里写 `"group": false`，`slots` 直接用
布局期位号（`U31A`/`U31B`）。

```bash
python "<skill-dir>/scripts/schopamp.py" "<工程.eprj3>" --spec opamp_app.json
python "<skill-dir>/scripts/schopamp.py" "<工程.eprj3>" --spec opamp_app.json --apply --yes
```

**运放上下翻转 `flip: true`**：组上写 `"flip": true`，运放符号做上下翻转
（`rotation=180` + `mirror=true`：输入脚仍在左侧，**+/- 互换**）。翻转后模板自动跟换：

- `in+`/`in-` 串联位跟着对应输入脚的 y 走；
- `shunt+`/`shunt-` 从输入脚所在的一侧向外挂（原来 IN- 向上、IN+ 向下，翻后反过来）；
- `feedback` 与 `v+`/`v-` 去耦位跟到 IN- / 电源脚所在一侧。

```json
{"label": "U2A 反相放大", "template": "opamp", "flip": true,
 "slots": {"U2A": "amp"}, "children": [...]}
```

## 滤波器架构模板：sk_filter / mfb_filter

不用手画，几何已内置；只需在 spec 里指定 `slots`（槽位→器件）和网表即可。
两者都只接受两脚件放 `z1..` 槽（电阻/电容/电感/0Ω）。

### Sallen-Key（SK，`template: "sk_filter"`）

运放用**同相输入 IN+**。结构：`Vin —Z1— 节点A —Z2— IN+`，
`Z3: IN+节点→GND/参考`，`Z4: 节点A→OUT`；可选增益网络 `rf (IN-→OUT)`、`rg (IN-→GND)`。
低通时 Z1/Z2 用 R、Z3/Z4 用 C；高通把 R/C 对调即可，模板不改。
**默认画法：同相端 `+` 在上、反相端 `-` 在下**（运放 `rotation=180 + mirror`，上下翻转）。
组上显式写 `"flip": false` 可恢复 `+` 在下、`-` 在上。

```json
{"label": "SK 二阶低通", "template": "sk_filter", "place": "center",
 "slots": {"U2B": "amp", "R1": "z1", "R2": "z2", "C1": "z3", "C2": "z4"},
 "members": []}
```

槽位：`amp`（运放单元）、`z1`、`z2`、`z3`、`z4`（必填）、`rf`、`rg`（可选）。
几何（相对运放中心，默认 `+` 在上；参照通用拓扑图）：输入链在 IN+ 行（`y=+10`）左侧
（z2 中心 -90、z1 中心 -160）；**z3 从 IN+ 节点竖直向下挂 35（中心 `(-60, -25)`）**；
**z4 横跨顶部**（中心 `(-75, +75.3)`，有 rf 时再向上让 15）。Z3 始终向下、Z4 始终在上方，
不随 `flip` 换侧；`flip: false` 只把运放恢复为 `+` 在下、`-` 在上（输入链/反馈位仍在原处，
IN- 所在一侧分路时 `rg` 自动避让）。
上面的 z4 偏移对照 `SGM5100_AIG` 的 p3 页用户手工微调后的位置标定（`_SK_Z4_OFFSET`）。

**单位增益跟随器回线（`wire_hints`）**：SK 的 `IN-` 与 `OUT` 同网（跟随器）时，
模板给该网一条固定走线——从 OUT 向上、沿运放**上方**绕行
（水平段 `y = max(amp.y + _SK_FOLLOWER_LOOP_RISE, body_top + 30.0)`，避开 3 脚运放三角本体），
再沿 IN- 引脚的 x 列接入 IN-；若网络含落在运放水平跨度内的分支脚（如 `R709.1`），
分支先水平引出到目标 x 列再竖直接入，避免穿体。路由器 `route(..., wire_hints=...)` 优先按给定
折线直连（`Fragment.wire_hints` → `LayoutResult.wire_hints`；`design.py` 与 `schopamp.py` 均自动透传），
不满足覆盖/避障检查时退回常规自动布线。

### 多重反馈（MFB / Rauch，`template: "mfb_filter"`）

运放用**反相输入 IN-**。结构：`Vin —Z1— 节点X —Z2— IN-`，
`Z3: 节点X→OUT`，`Z4: 节点X→GND`，`Z5: IN-→OUT`。
低通时 Z1/Z2/Z3 用 R、Z4/Z5 用 C；高通 R/C 对调。

```json
{"label": "MFB 二阶低通", "template": "mfb_filter", "place": "center", "flip": false,
 "slots": {"U2A": "amp", "R3": "z1", "R4": "z2", "R5": "z3", "C3": "z4", "C4": "z5"}}
```

槽位：`amp`、`z1`、`z2`、`z3`、`z4`、`z5`（全部必填）。
几何（对照 p3 页：输入链在 IN- 行左侧，z2 -90、z1 -160；z4 相对 **IN- 引脚** 中心偏移
`(-88, -43)`（向下）；**z3 与 z2 同 x（中心 `(-90, +92)`，在 R612 正上方）**；
**z5 竖直放在运放上方，轴线对齐运放 IN- 引脚（`x = in_n.x = amp.x - 40`）、中心
`(-40, +72)`**——上边引脚（OUT 端）恰好落在 z3 水平轴线高度（`amp.y + 92 - 20 = amp.y + 72`），
下边引脚（IN- 端）再向下接到 IN- 的横向导线。`rotation=90`：IN- 端在下、OUT 端在上；
`flip: true` 时 `rotation=270`、移到运放下方 `(-40, -72)`，z3 同样 y 取反。
对应常量 `_MFB_Z4_INN_OFFSET` / `_MFB_Z3_OFFSET` / `_MFB_Z5_OFFSET`。

两个模板都已在 `SGM5100_AIG` 实工程 p3 页实测（SK + MFB 低通，同一颗 LM358 的两个
单元）：布局 0 警告、布线 0 断脚、网表与期望一致。上述偏移量即对照该页用户手工微调
后的元件位置标定，单测 `tests/test_filter_templates.py` 锁定；`flip` 也由单测覆盖。
`schopamp.py` 的 `filters[]` 字段直接消费这两个模板（`"group": false` 的运放单元交给
`filters` 摆放）。

**多运放（双/四运放）**：LCEDA 里一颗双运放是同一符号的两个子部件
（`LM358P8.1`、`LM358P8.2`，位号同为 U20、`Unique ID` 与业务属性相同），
符号里带电源脚的通常只有 `.1` 单元。模板本身一次只摆一个**单元**：
为每个单元各建一个 `opamp` 组，只把该单元自己的 `in+/in-/out` 和（若有）电源脚
挂到对应位置即可。四运放 `LM324.1..4` 同理。布局时用临时的单元位号
（如 `U20A`/`U20B`），写工程时再映射回位号 `U20` 并指定 `subPartName`。

> 已实测（原工程 `SGM5100_AIG`）：按手工模板页的偏移摆位后，`in+`/`in-`/`shunt+`/
> `feedback`/`out` 五个位置与手工画的 `R10`~`R14` 相对运放的偏移逐项一致（-110/-10、
> -110/+10、-60/-45、0/+80、+85/0）；EDA 正常显示 U20.1 / U20.2，DRC 无
> `INCONPARTATTR`/`DUP_DESIGNATOR`。

## 多级级联：align_to —— 运放同高、级间直连导线

多级运放（前级放大/滤波 → 后级…）可以**分级分别绘制**，再由组间拼装把前后级
放到同一高度并直接连起来，信号通路成为一条直线：

```json
"layout_groups": [
  {"label": "第1级 SK 低通", "template": "sk_filter", "place": "center",
   "slots": {"U1A": "amp", "R1": "z1", "R2": "z2", "C1": "z3", "C2": "z4"}},
  {"label": "第2级 SK 低通", "template": "sk_filter",
   "align_to": "第1级 SK 低通", "align": "amp",
   "slots": {"U1B": "amp", "R3": "z1", "R4": "z2", "C3": "z3", "C4": "z4"}}
]
```

- **`align_to`**：参照组的 label（也可写 `cascade_after`）。该组整组放到参照组
  右侧（间隙 = 组间 `GAP` = 60），并保持基准同高；
- **`align`**：`amp`（默认）——让两组的运放本体同高；`ports` ——让两组共享的
  信号网端口同高；
- 支持链式：第 3 级 `align_to` 第 2 级即可；参照组必须已放置（`assemble` 按依赖
  关系排队，找不到参照组时退回普通 `place` 并给出提示）；
- 右边放不下时向右按 10 单位逐格找空位，仍放不下则退回通用避让并警告。

`schopamp.py` 还会**自动识别级联**：spec 里按信号流顺序写组（`units[]`/`filters[]`），
若前级运放的输出网出现在后级组里，就自动给后级加 `align_to` + `align: "amp"`，
并把该级间网加入路由器 `direct_nets` —— 跨组也用**导线直连**而不是两个网名
标签隔空相连（`route(..., direct_nets={...})`）。可写 `"cascade": false` 关闭自动。

```json
"filters": [
  {"label": "第1级 SK 低通", "template": "sk_filter", "place": "center", "slots": {...}},
  {"label": "第2级 SK 低通", "template": "sk_filter", "slots": {...}}
]
```

上面的写法（不写 `align_to`）在 `schopamp.py` 里会自动识别成级联（两级的输出网
`OUT1` 同时接到第 2 级输入电阻）。报告里的 `cascade` 字段列出识别到的级联链路
（`from` / `to` / `net`）。手动 `templates.plan_layout` 调用不会自动识别，需显式写
`align_to`。

> 已实测（探针副本`级联演示`页）：两级 SK 低通由 `schopamp.py` 自动级联，相关单测
> 全部通过；两级运放锚点 y 相同，`OUT1` 由一根导线从前级输出脚直连后级输入电阻
> （1 个折点），布线 0 断脚、网表正确。

## 芯片容器：优先级抢占 + 就近降级

`chip_container` 把芯片居中，外围子块按**信号脚所在的侧**自动分配。

### 侧位分配

| 情况 | 处理 |
|---|---|
| 用户显式写了 `place` / `side` | 照办（优先级最高） |
| 有**信号脚**接芯片 | 放到那些脚所在的侧 |
| 只接电源/GND，或完全悬空 | 按模板 `power_place`：`keep`（保持原位）或 `below`（芯片下方） |

**只看信号网**：电源与 GND 靠全局旗标并网，所有组都共享；拿它判侧会得出
"每组都在所有侧"的荒谬结论。

**模板的 `default_place` 不算显式**：`place_explicit` 记录"这是用户写的还是模板兜底值"。
`bridge_4arm` 默认 `below`，若当成设计意图会把电桥硬拽到芯片下面。

### 优先级抢占

子块按优先级排队，高的先挑位置：

```
显式 priority（若给）
  或 模板基础分：晶振/振荡器 95 · 复位 90 · 去耦 80 · LED 50 · 电桥 40 · 排针 30
  + 接芯片信号 → +30
  + 既无信号也无电源（悬空）→ 压到 10
```

显式 `place` 的子块排在所有自动判定的前面——那是设计意图，不能被抢占。

### 就近降级：四侧平等参与，且优先选空侧

**关键认知**：每个二级分区对外只通过**网名**连接，组内是自洽的一坨。
一旦接受"对外走网名"，这个子块放哪一侧都不影响电气正确性——
放对侧只是多一个标签，而放不下时硬塞会逼出跨列长导线。

候选枚举是**四侧全部平等参与**，排序偏好：

```
侧占用数（空侧优先） → 是否本侧 → 圈层（内圈优先） → 是否对齐接口脚
```

「侧占用数」排在最前是关键。同一侧堆三组会把导线挤成一团——
实测晶振和复位都挤在芯片左边时，复位的 NRST 要横穿晶振的线才能到芯片。
改成空侧优先后，复位自动移到右侧，交叉立刻减少。

### 小芯片直连（`wire_direct`）与径向直连（`radial`）

大芯片（MCU / FPGA / ADC，脚数 > 16）的外围子块默认各自成桶，跨桶连接自动用网名标签；
但对脚数少的小型功能 IC（如 NE555 / LDO / DC-DC，脚数 `<= 16`），满屏网名可读性反而差：

- **`wire_direct: true`**（对 `<= 16` 脚小芯片**默认自动生效**，显式写 `false` 可关闭）：
  芯片与全部子块共用父桶，组内信号网全部直接画导线；未显式写间距时默认收紧 `side_gap=30 / ring_gap=30`。
- **子块 `"radial": true`**：用于大芯片容器里“顺着单个芯片引脚朝外放”的直连子块（如单脚滤波/耦合电容）；
  非径向子块仍按 `child_label` 分桶走网名，而芯片到 `radial` 子块的信号网自动加入 `direct_nets` 画直连导线。

### 子块朝向：让**接口脚**贴着芯片

- **3 脚电位器自动对齐与水平镜像**：`series_chain` 等步进槽位按**实际接线引脚轴线**对齐
  （消除非对称 3 脚电位器按包围盒中心对齐产生的 7.5 单位折线）；当竖直放置的 3 脚电位器滑臂
  背对运放或芯片时，`_face_tap_pins_horizontally` 只翻转三脚件的 `mirror`（按嘉立创 EDA
  实测变换 $S_x \cdot R(\theta)$ 保持 `rotation` 与电源上/GND 下极性不变，不镜像同排两脚电阻）。

子块的朝向由模板按**自身结构**定义，容器把它放到哪一侧是另一件事。
两者不匹配就会出现「本该贴芯片的主体被推到最外侧」。

晶振组就是典型：模板让晶振居中、两颗负载电容分列两侧。整体转 90° 还是 270°
都能把它竖起来，但只有**一个方向**能让晶振本体贴着芯片、电容排在它外面：

```text
正确（rotate 270）        错误（rotate 90）
  [C101]                     [C101]
[Y101] ─→ 芯片   ←─ [Y]    [晶振被推到最外侧]
  [C102]                     [C102]
```

**判据不写死角度**，而是直接量：把「接芯片的那些脚」的坐标按每种旋转算一遍，
取「在朝向芯片方向上投影之和」最大的那个（`_best_child_rotation`）。
坐标用解析旋转，不动真对象，所以可以廉价地试四个方向。

这样换芯片、换符号、换封装都不用改配置。

### 排针：只翻 180°，不参与四向旋转

排针是单排引脚的长条，转 90° 会变成横躺，与「竖在芯片一侧」的基本形态冲突。
所以它**排除**在上述四向定向之外，只保留「背对就翻 180°」。

### 子块整体旋转：`rotate`（手动覆盖）

子块仍可带 `"rotate": 90`（或 180 / 270）手动指定朝向，在自动定向**之前**应用。
自动定向会在它基础上继续纠正，所以一般不必写——留着是为了特殊场合硬性指定。

实现要点：**镜像是与旋转反交换的**（`R(θ)·M = M·R(-θ)`），所以

* 不镜像：`rot' = rot + θ`
* 镜像：　`rot' = rot - θ`

镜像位本身不变。写错这一条，旋转后的器件引脚会镜像翻反。

旋转后锚点**从引脚偏移重算**，不直接转坐标——符号的 `(rot, mirror)` 才是权威，
直接转点会在镜像件上与器件几何失配。

### 布线：容器子块按**子块**分桶
容器的 slot 名写成 `子块名|侧圈:槽位`，`design.py` 用 `child_label`
把每个子块登记成独立的分区标签。

不这么做，布线器会以为整个容器是一组，把相隔数百单位的跨侧连接**硬画成导线**，
绕满整幅图；登记后它们走网名，图上立刻清爽。

### 两个必须注意的时序

**① 对齐目标必须在芯片居中之后算。** 用居中前的坐标会得到整页偏移的 target——
实测晶振被推到图页角落、复位跑到芯片下方。

**② 净空判定用 `_has_clearance`，不要用 `_overlaps(tol=)`。**
`tol` 的语义是"允许真实重叠 N 个单位"，不是"要求间隙 N"。
写反了子块之间会真的叠 16 个单位。这个坑在本项目里已经踩过三次。

### 只平移子块，不重排组内

晶振的 C/Y/C2 相对关系仍由 `series_parallel` 决定。这正是 `Fragment` 契约的用途：
容器拿到的是一块已排好、带锚点的刚体，只做整体平移。

`chip_container` 的子块由容器摆好后，**不再参与组间拼装**（否则会被当成独立组再搬一次）。

### 悬空组与"保持原位"

只接电源或完全悬空的组默认 `power_place=keep`：**不动**，留给人工手动布局。

全新构建时（`orig_poses` 全是原点）"保持原位"没有参照，此时退回芯片下方，
绝不把器件留在原点——那会让整页越界。

### design.json 写法

```json
{
  "label": "MCU 总装",
  "template": "chip_container",
  "slots": {"U101": "chip"},
  "children": [
    {"label": "晶振", "template": "crystal_2pin", "members": ["Y101","C101","C102"]},
    {"label": "复位", "template": "reset_block",
     "slots": {"R101": "pullup", "SW101": "button", "C103": "cap"}},
    {"label": "排针 J102", "template": "header_pins_left", "slots": {"J102": "pins"}},
    {"label": "电源去耦", "template": "decoupling_row", "place": "below",
     "slots": {"C301": "cap", "C302": "cap", "C303": "cap", "C304": "cap"}},
    {"label": "LED", "template": "led_branch",
     "slots": {"R103": "resistor", "D101": "led"}},
    {"label": "排针 J101", "template": "header_pins_right", "slots": {"J101": "pins"}},
    {"label": "电桥", "template": "bridge_4arm", "members": ["R5","R6","R7","R8","R9"]}
  ]
}
```

`children` 的每个元素与 `layout_groups` 同构，**可以是任意模板**（含嵌套容器）。
子块里可选 `place`（强制方位）与 `priority`（覆盖默认优先级）。

### 网络来源要去重合并

`net_pin_groups` 给出工程里的**全量连通组**（含名网与 `unnamed#k`），
spec 的 `nets` 给出设计意图。两者经常描述**同一组引脚**：
图页上没起名的连通组是 `unnamed#0`，spec 里叫它 `OSC_IN`。

若简单 `dict.update` 合并，两份会同时存在，而 `twoterm._pin_nets` 用
`next(...)` 取**第一个**匹配 —— dict 顺序决定结果，于是
`build_topology(source="OSC_IN")` 会因为引脚被判到 `unnamed#0` 而失败。

**判据是「共享引脚」，不是「引脚集完全相同」。**
电气上一个引脚只属于一个网络，所以两边只要有交集就必然是同一网。

早先只比完全同集，遇到「spec 声明的网比图上连通组多出引脚」就失效：

```text
图上 unnamed#10 = [R38.2, X4.3]
spec OSC_OUT    = [R38.2, X4.3, U1.6]   ← 多了芯片脚
```

两者不同集 → 并存 → `_pin_net_map` 里后写者覆盖 → 子块内看到的仍是
`unnamed#10` → **容器认不出这组接了芯片的 OSC_OUT**，把它当"只接电源"处理，
摆到错误的一侧（实测被误判到 below）。

规则：spec 声明的网名优先，相交的连通组把引脚并入声明名（取并集）；
与任何声明网都不相交的连通组原样保留。

## 重建粒度：一级分区 vs 整页

写操作从一开始就是**分区隔离**的：`move_component` / `add_component` / `add_wire`
都要求锚点和每个引脚落在分区内，`_wires_to_drop` 遇到顶点越界的线拒绝删除并报错。
所以「重建一个一级分区」不会波及同页别的分区。

### 三种布局路线

| `layout_mode` | 产出 | 用途 |
|---|---|---|
| `existing` | `move_component` + 删旧线/旗标 | 器件都在，只重新摆位 |
| `template` | `add_component` | 全新页，或页上没同名器件 |
| **`rebuild`** | **`clear_region` + `add_component`** | **重建一个一级分区** |

`rebuild` 是这次新增的。它解决的问题：`template` 撞同页同名器件会报「位号重复」，
而手工列 ref 删漏一个就前功尽弃（实测漏了 C301 就整批失败）。

### `clear_region` 操作

```json
{"op": "clear_region", "region": "四脚有源晶振的一般模板", "keep_refs": []}
```

一条命令处理三件事：

1. 删**区内器件**（锚点在分区内；真实器件内部代劳 `force`）
2. 删**区内导线**——判据是**全部顶点**都在分区内。有顶点越界就跳过并记 warning
   （那条线连着区外电路，删了会把隔壁弄断）
3. 删**区内旗标**（只承载网名，布线器会按新位置重放）

`keep_refs` 可点名保护某些位号。

### `rebuild` 的语义

```json
{"page": "...", "region": "某个一级分区", "layout_mode": "rebuild",
 "components": [...], "nets": {...}, "layout_groups": [...]}
```

内部固定三步：**清空分区 → 按新布局重放复数器件 → 重布线**。

关键设计：**spec 不必区分「已存在」与「新建」**。整个分区会被清掉重放，
所以全部器件一律按新建处理，同一份 spec 连跑两次都成立（有幂等测试）。

为此要放行三处本来会报错的地方：

* 位号查重（`add_component` 发现 IR 里已有同名器件）
* 生成 id 冲突（id 由 `page:ref` 推导，重建必然撞）
* 写后校验「被删器件必须消失」（重建会以同一 id 重新出现）

三处都靠**同批次台账**判断：本批里先清空过这个分区，就视为「删了又建」而非
「没删掉」。台账是本地的 `cleared_regions` 集合，不跨批次残留。

> 注意 `crystal_2pin` 这类 S/P 模板的 `source`/`sink` 是模板内固定值，
> spec 的 `source` 字段不会覆盖它。测试里想用 S/P 模板需给模板本身配好端点，
> 否则会报「无法约成单一的两端串并联网络」。

## 槽位语义 aim

模板用**语义**而不是引脚号写朝向要求：

```python
Slot("cap", x=-70, y=40, rot=(90, 270), aim=(("gnd", "down"),), repeat=True)
```

`aim` 的键：

| 键 | 含义 |
|---|---|
| `gnd` | 该器件的 GND 引脚 |
| `power` | 该器件的电源引脚（含 `VDD_LDO`、`+5V` 这类自定义电源名） |
| `signal` | 非电源、非 GND 引脚 |
| `pins` | 所有引脚（排针用） |
| `"3"` | 指定引脚号 |

值只能取 `up` / `down` / `left` / `right`。脚本按网表反查真实引脚号，
所以 AI 不需要知道符号内部引脚排布——换符号也不会写错。

## 脚本做了什么

1. **校验**：未知模板、未注册的 `topology`、未知槽位、成员漏分配、非 repeat 槽位塞多个器件，
   一律报错（`TemplateError`），错误信息直接列出可用模板/槽位/拓扑。
   AI 输出错不会静默降级成丑陋布局。
2. **槽位到坐标**：槽位坐标是本体中心，y 轴向上，单位 10 mil。
3. **朝向求解**：枚举 `rot × mirror`，打分排序
   `aim 满足度 > 与已放置伙伴同轴 > 距离近 > 不镜像 > 模板首选朝向`。
   镜像排在朝向之前作为 tie-break：同排器件镜像会让符号文字翻转，看起来不齐。
4. **组间拼装**：
   - 锚定组（`place: center`）水平居中、略高于分区中线；
   - 其余组按「与芯片共享的信号网数」排序，共享多的先占内圈；
   - 同侧已有组时，新组沿该侧**向外再叠一层**（`boundary`），而不是抢同一列；
   - 每组沿自由轴**滑动对齐接口脚**：让 OSC_IN 的电容脚与 MCU 的 OSC_IN 脚同高，
     网络才能一条直线过去；
   - 组是刚体：组内相对关系拼装时不动，只做整体平移。
5. **布线**：交给 `router.py`，与旧路线完全一致；跨二级分区的长连接优先用网名。

## 一个必须记住的坑

`geom.rects_overlap(a, b, tol)` 的 `tol` 是**允许的真实重叠量**，不是「要求的最小间隙」。
早期拼装写成 `rects_overlap(rect, placed, tol=gap)`，本意是「留 30 单位间隙」，
实际效果是「允许重叠 30 单位」，复位组和晶振组在图上真实叠了 10 个单位。
现在统一走 `_has_clearance(rect, placed, gap)`：把 rect 外扩 gap 再判是否相交。

### 两脚件的本体不能是零厚度

`geom.body_bbox` 原来「任一方向太薄就整块退回引脚包围盒」，而电阻/电容的引脚共线，
垂直方向原始厚度为 0 → 本体是**零厚度矩形**。`_seg_rect` 把「端点落在矩形内」
判成相交，于是导线只要接到引脚上就算「压到本体」，三脚网的主干被迫外绕 20 单位。

这个 bug 在桥式电桥上暴露得最彻底：两个中点各连 3 个脚，主干本该是一条竖线，
结果绕成了方框。现在按方向分别内缩，太薄的维度按 `BODY_MIN_THICKNESS=12`
居中撑开，本体是一条有厚度的「棍」。

修完顺带让 MCU 布局也变好了：线长 1394.8→1374.8，导线 42→40。

## 布线阶段：长连接用网名

模板只决定器件位置；「这段连接该画导线还是该挂网名」由布线器按**二级分区**决定：

| 情况 | 处理 |
|---|---|
| 同网所有脚在同一个二级分区（或开启 `wire_direct` / `direct_nets`） | 整网画导线 |
| 跨二级分区，且桶间距 ≤ `CROSS_GROUP_SPAN`（`40.0`） | 各组内部画导线，生成树把代表脚连起来 |
| 跨二级分区，且桶间距 > `CROSS_GROUP_SPAN`（`40.0`） | **组内画导线，每组只挂一个网名标签** |

### 一级分区整体排布与纯网表自动推导

- **整区全局居中（`_recenter_assembled`）**：多二级分区全部落位后，对无显式 `zone` / `keep`
  的整体组合做一次刚体居中平移（对齐 0.5 网格），平衡上下左右留白，避免底部器件贴边迫使
  最下方 `GND` 旗标横挤到侧面。
- **长信号链多排并排换行（`_split_cascade_rows`）**：线性 `align_to` 级联链超出分区宽度（或 ≥4 级
  单排间距被迫压到 `<20` 且两排高度充裕，或显式指定 `chain_max_per_row`）时，自动按最少排数
  均衡拆成多排水平链路（上排左→右、下排左→右，如 4 级拆 2+2、6 级拆 3+3）。排内相邻级继续
  进 `direct_nets` 直连，换行衔接处（`chain_row` 不同）自动用匹配网名标签。
- **纯网表自动推导与质量评估（`scripts/schir/autoplan.py`）**：spec 省略 `layout_groups` 时，
  `schdesign.py` 默认自动拆分多单元芯片并按网表拓扑推导运放级联 / 偏置分压 / 电位器竖链 /
  小芯片容器模板（可用 `--dump-groups` 导出微调、`--no-auto-groups` 关闭），并在 dry-run
  输出质量评级（A/B/C）与可执行优化建议。

按桶拆而不是整网一刀切：NRST 有 4 个脚（复位组 R/C/SW 共节点 + 芯片 1 个）。
整网退回网名要挂 4 个标签，组内本该直接短接的 3 个脚也变成各自贴名字；
按桶拆开后组内只画导线、每组 1 个标签，2 个标签就够。

详见 `design-workflow.md` 的「混合布线」一节。

## 实测（STM32F103C8T6，15 器件 / 10 网络 / 1110×680 分区）
同一份 spec，只切换 `layout_mode`：

| 指标 | 脚本求解 | 模板（晶振走 slots） | 模板（晶振走 S/P） |
|---|---|---|---|
| 网名标签导线 | 6 | 10 | 10 |
| 交叉 | 6 | 7 | **2** |
| 折弯 | **3** | 7 | **3** |
| 线长 | 1777 | 1374.8 | **1194** |
| 断网 | 0 | 0 | 0 |
| 器件重叠 / 越界 | 0 / 0 | 0 / 0 | 0 / 0 |

晶振从「写死槽位坐标」改成「走 S/P」后，同一份 spec 的交叉 7→2、折弯 7→3、
线长 1374.8→1194 —— 因为 S/P 按**引脚级**对齐，晶振两端和负载电容的引脚
天然落在同一水平线上，导线不需要绕。

显式给 `slots` 与按 `role` 自动认领的结果完全一致（同一组指标），
说明"角色推导"没有引入偏差。

> 早期表格里的"模板槽位"列是晶振还在用硬编码坐标时的数据，保留作对照。

## 顺带修掉的几何 bug

`geom.exit_dirs` 原按「引脚离包围盒哪条边最近」判出线方向。两脚件竖起来之后，
引脚离左右边和上下边一样近，会一律返回水平方向，于是
「电源脚朝上、GND 脚朝下」整排失效——同排四颗去耦电容朝向随机，旗标上下乱飞。
两脚件现在直接按「另一脚指向本脚」定轴。

## 复现实验（开发者本地）

> 本节的 `probe/` 目录**不随 Skill 分发**，只在本地开发树里存在。
> 装包用户能用的只有最后一行的 `schdesign.py`。
> 想自己做 A/B 对照，用 `schdesign.py --layout-only --json <文件>` 导出计划，
> 再比对两次的坐标即可，不必依赖这些脚本。

```bash
# ---- 以下需要本地开发树（含 probe/）----

# A/B 对照（只读，不写工程）
python probe/layout_ab.py "<工程.eprj3>" --spec probe/stm32_template_design.json \
    --outdir probe/ab
# 产物：probe/ab/script.png、probe/ab/template.png、probe/ab/ab.json

# 页面重置成「只有底板 + 一个分区框」（反复跑 A/B 用）
python probe/reset_page.py "<工程.eprj3>" --title P5 --region "MCU Test" \
    --bbox 10 150 1120 830

# ---- 装包用户可用 ----

# 正式写入（先看 dry-run 计划，确认后加 --apply --yes）
python "<skill-dir>/scripts/schdesign.py" "<工程.eprj3>" \
    --spec design.json --apply --yes
```

## 电源功率流模板（`buck_converter` / `boost_converter` / `buck_boost_converter` / `ldo_regulator`）

开关电源无需手工写 `layout_groups` 或槽位：先用 `scripts/schsym.py` 将原库芯片符号按功能重排为左入右出（或四开关 `L1`/`L2` 顶部双桥脚），再将纯网表交给 `schdesign.py`，`autoplan.py` 会按电感 `L` 与开关节点的连接拓扑唯一自动判定：

| 模板 | 纯网表自动判据 | 典型能量流几何 | 已实测真实 LCSC 芯片（全部评级 A / 0 交叉） |
|---|---|---|---|
| `buck_converter` | `L` 接 `SW ↔ VOUT`（`VOUT ≠ VIN`） | 左 `VCC`/`VIN`+`Cin`（紧凑 5~9 脚自动上抬避让控制脚）+ 下方控制阶梯（支持 `COMP` 串联 RC）→ 芯片 → 右 `BST` + `SW` + 可选异步续流二极管（`FB` 自动绕底避让） + `L` → `FB` 分压（可选 `Cff`）→ `Cout` + `PGOOD` | `TPS568230`、`MP1584`、`TPS5430`、`LM2596`、`SY8089`、`TPS563201` |
| `boost_converter` | `L` 接 `VIN ↔ SW` | 左 `Cin` 抬升至顶部母线（有 `VCC` 旁路时 `VIN` 从旁路外侧绕升）→ 芯片正上方电感 `L` → 异步右接水平整流二极管 `D(SW→VOUT)` 或同步由芯片独立 `VOUT` 引脚群出线 → `FB` → `Cout` | `MT3608`、`XL6009`、`TPS61088` |
| `buck_boost_converter` | `L` 跨接同芯片双桥脚 `L1/SW1 ↔ L2/SW2` | 芯片正上方电感 `L` 对称拱接左上 `L1` 与右上 `L2`；左中 `VIN/VINA`+`Cin` + 下方控制阶梯；右中 `VOUT` → `FB` → `Cout` + 下方 `PG` | `TPS63020` |
| `ldo_regulator` | 3~12 脚 LDO 引脚画像（含 `VIN/IN` + `VOUT/OUT`，无开关脚） | 左 `VIN` 总线直连 `Cin`（有 `EN` 时自动上抬避让）+ 下方 `EN` 支路；右 `VOUT` 多脚汇流直连可选 `FB/ADJ` 分压（含前馈/纹波电容）或 `NR/SET` 旁路 + `Cout` + `PG` | `AMS1117`、`TLV755P`、`TPS73601`、`LM317` |

布线与视觉细节均由脚本自动处理：
- 工程中尚无的输入/输出供电轨（如 `+12V`/`+24V`/`VBAT`）自动克隆同极性电源旗标并写入 `Name` 与 `Global Net Name`，母线端头直接挂旗标；
- `BST`/`SW`/`FB`/`EN`(本地分压)/`SS`/`MODE`/`COMP`/`L1`/`L2`、`VCC`(单电容旁路) 等单芯片局部无源直连网自动省略多余导线网名，仅保留跨段供电（如 `VREG5`）与状态输出（如 `PGOOD_5V`/`PG_3V3`）。

## 边界

- **晶振已覆盖**：两脚无源（Pi 网络）、四脚无源、四脚有源。
  四脚有源的两个可选件（串联电阻、去耦电容）按"存在即参与判据、缺席即跳过"处理。
- 模板只解决「相对位置」；绝对坐标仍可能因分区太小而被挤到不理想处，
  此时返回 warning 而不是报错。
- 电源旗标不参与避让：芯片四周旗标槽若参与避让，二级分区会被整片推离芯片，
  晶振/复位就摆不回该在的位置。旗标由布线器在剩余空间就近放，放不下时明确报
  「已贴脚放置」。
- 不做模拟退火/全局搜索；模板 + 贪心拼装的确定性比最优性更重要。
- 未覆盖的电路结构（运放反馈、差分、电源树）需要新增模板，不要指望通用兜底。
