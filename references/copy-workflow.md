# 跨工程“抄电路”：schcopy 工作流

从**参考工程**里把现成的功能块整页搬进目标工程，并在搬的过程中做受控改造。
典型场景：把某块参考板的电源/射频/接口/MCU 核心直接用到自己的板子上，
只改位号、改网名、删掉不要的器件、按目标引脚重新接。

命令：`scripts/schcopy.py`（默认 dry-run，`--apply --yes` 才写盘）。

```bash
python scripts/schcopy.py "<目标.eprj3>" --spec copy.json          # 只看计划
python scripts/schcopy.py "<目标.eprj3>" --spec copy.json --apply --yes
python scripts/schcopy.py "<目标.eprj3>" --spec copy.json --json report.json
```

## 1. spec 格式

```json
{
  "source": "D:\\...\\参考工程.eprj3",
  "renumber_offset": 50,
  "unique_id_start": 6001,
  "pages": [
    {
      "title": "AD9361",
      "source_page": "Schematic1_1/AD9363",
      "strip_ties": true,
      "set_values": {"R32": "0Ω"},
      "drop_refs": [],
      "net_map": {"VDD_INTERFACE": "1V8", "VDD_GPO": "3V3"}
    }
  ],
  "target": [
    {"page": "Schematic1_3/BANK34/35",
     "drop_refs": ["U29", "HDR1"],
     "net_map": {"BIO_0": "P0_TX_D0"}},
    {"page": "Schematic1_3/POWER",
     "pin_nets": {"U1": {"VCCO_35": "1V8"}}}
  ]
}
```

| 字段 | 说明 |
|---|---|
| `source` | 参考工程索引 `.eprj3` |
| `pages[].title` | 目标工程里的新页标题（必须不与现有页重名） |
| `pages[].source_page` | 源页：页 key（`Schematic1_1/AD9363`）或页标题（`AD9363`，重名时必须用 key） |
| `pages[].net_map` | 网名重映射（见下） |
| `pages[].set_values` | 改器件值：`{源位号: 新值}`，改的是 `Value` / `Name` 属性 |
| `pages[].strip_ties` | 删 2 脚网络短接符（Short-Symbol）及其专用短线 |
| `pages[].drop_refs` | 导入时直接不带的源页器件（源位号） |
| `target[]` | 对目标工程**已有页**的改造（见下） |
| `renumber_offset` | 位号重排起点 = 目标该前缀最大号 + offset，默认 50 |
| `unique_id_start` | `Unique ID` 重排起点，默认 6001 |

### target[] 的四种改造

| 字段 | 说明 |
|---|---|
| `drop_refs` | 删器件（连带只属于它的导线、失去锚点的电源旗标、悬空死头线段） |
| `net_map` | 按网名改：导线 `NET`、旗标 `Global Net Name` / `Name` |
| `pin_nets` | 按引脚改网：`{位号: {引脚名或引脚号: 新网名}}`，改接在该脚上的导线与旗标（同名多脚全部改） |
| `set_values` | 改器件值 |

## 2. 导入过程做了什么

1. **新建目标页**：`writer.create_page` 建空白页（复制目标页的图纸/标题栏），
   再把页标题、`@Page No`、`META.zIndex`、索引 `zIndex` 改成「现有最大页码 + 1」起的连续号。
2. **拷内嵌子文档**：源页的 SYMBOL / DEVICE / FOOTPRINT / BLOB 按 uuid 去重后拷入，
   目标已有同 uuid 的跳过（不覆盖）。
3. **页内变换**（在重编号之前，spec 里写的都是源位号）：
   `set_values` → `strip_ties` → `drop_refs` → `net_map` → 清孤立 LINE。
4. **位号避让**：某个前缀只要有一个位号与目标已有位号冲突，该前缀**整组**重编为
   目标最大号 + offset 起的连续号；无数字后缀的位号（如 `POWER`）撞名时加 `_1`。
5. **重编记录 id**：所有导入记录 id 换成 `s` 开头的哈希（按页+类型+旧 id 稳定生成），
   同步改 `parentId` / `lineGroup` / `groupId`（含 `cid-pinId` 形式）。
6. **重写页文件**：保留目标页原有内嵌文档，附加源页子文档，页块按「目标页图框 + 源页内容」
   重建；源页图框组件、CANVAS、META、ELE_PLACEHOLDER 不带。
7. **图框尺寸**：新页图框的 `Width` / `Height` / `Page Size` 沿用源页。

## 3. 删短接符（strip_ties）的规则

源工程常用 `Short-Symbol`（2 脚、无位号无网名的 sheet 类器件）把两条网名并成一个网络。
导入后两侧网名已经合并/重命名，短接符没有意义。处理：

- 只碰短接符、不碰任何真器件引脚的导线（纯网名 stub）→ **整根删**；
- 其余导线：只剪掉接到短接符脚的那一段，**且要求剪完还有线段、还挂在器件引脚或旗标上、
  网名不丢**；不满足就整根保留；
- 短接符器件删除；失去锚点的电源旗标删除；最后 `trim_loose_wire_ends` 剪掉
  「一头挂引脚、一头悬空」的死头线段（无网名的整根删，有网名的保留）。

## 4. 写后复验（verify）

`apply_copy` 自动复验，结果在 `report["verify"]`：

- **连通性分组比对**：源页每个连通分组（按引脚集合）映射到新位号后，必须在目标整工程
  网表里仍然连在一起；比较用分组而不是网名，所以改网名/去短接不影响判定。
  被 `drop_refs` 删掉的引脚不参与比对。
- **网络冲突数**：目标工程求解出的 `conflicts` 数量不得比导入前多。
- 任一项不过 → `ok=false`，CLI 返回非 0。

`--json` 可把预览/结果写成 JSON（含 `ref_map`、每页 `info`、`verify`）。

## 5. 注意

- 写盘前自动整目录备份到 `<工程>.schcopy-<时间>`（或 `--backup` 指定）。
- 页面 id 冲突、标题重复、源页不存在等会在 dry-run 阶段报错并阻止写入。
- 位号映射基于「导入前」目标位号集合；一次 spec 里多页一起算，不会互相撞号。
- 网名重映射是**全局字符串替换**（`NET` / `Global Net Name` / `Name`），
  同一页内同名网络会一起改；跨页连接靠同名网，所以涉及多页时每页都要写映射。
- 目标页改造是「读最终状态 → 改 → 重写页块」，不保留原页的追加日志历史；
  需要回滚就用备份目录。
- 只处理原理图页，不碰 PCB；改完需在 EDA 里同步 PCB。
