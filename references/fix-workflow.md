# 受控修正 · 计划、写入与回滚

SchemJenny 的修正不是“让 AI 重画”，而是**受约束的图元级覆盖**：

```text
体检发现问题
  ↓
生成修正计划（dry-run，默认不改文件）
  ↓
人工审阅操作清单
  ↓
--apply --yes 写入（追加记录，不改既有记录）
  ↓
重跑体检复验
  ↓
目标问题消失且不新增 error/warning → 完成
否则自动回滚
```

## 命令

```bash
# 只生成计划，不写入
python "<skill-dir>/scripts/schfix.py" "<工程.eprj3>"

# 输出计划 JSON
python "<skill-dir>/scripts/schfix.py" "<工程.eprj3>" --json fix-plan.json

# 执行全部可自动修正项
python "<skill-dir>/scripts/schfix.py" "<工程.eprj3>" --apply --yes

# 只执行某一项
python "<skill-dir>/scripts/schfix.py" "<工程.eprj3>" --apply --yes --only fix-01
```

`--apply` 必须同时给 `--yes`，否则拒绝写入。

## 当前支持的修复

### 1. `SET_FLAG_NET`：控制脚极性接反

适用：`L2.CONTROL_LEVEL`，且同时满足：

- 知识卡要求低电平，实际被固定在**高**电平；
- 控制脚所在网络通过一个**两脚电阻**接到电源；
- 电阻的电源端通过**唯一一根导线**连接到一个**局部电源旗标**；
- 该旗标只服务这个电阻（不是一整段局部电源轨的入口）。

做法：把旗标的 `Name` 与 `Global Net Name` 覆盖为 `GND`，让上拉变下拉。

不自动处理“应为高、实际为低”：那需要判断该接哪条电源轨，风险更高。

### 2. `SET_VALUE`：去耦容值不足

适用：`L2.DECOUPLING`，且同时满足：

- 目标引脚所在网络已经有电容接到地；
- 电容值已知，但低于知识卡要求的下限；
- 只需要提高容值，不需要新增器件或改线。

做法：把该电容的 `Value` 覆盖为知识卡要求的下限。`Name` 是实际值（不是 `={Value}` 模板）时同步覆盖。

注意：这只保证**电气值**满足要求，不保证 BOM 料号同步。若交 SMT，仍需人工换成对应料号；`--bom-mode smt` 会继续提示 `VALUE_MISMATCH`。

## 明确不自动处理

| 问题 | 原因 |
|---|---|
| `L0.FLOATING_PIN` 排针/测试点 | 不知道设计意图，自动连线可能接错 |
| `L0.NET_CONFLICT` / `POWER_SHORT` | 需要判断保留哪条网名、断开哪段 |
| `L0.PIN_ON_SEGMENT` / `NEAR_MISS` | 需要几何修复，当前批次未实现 |
| `L2.DECOUPLING` 但网络上没有电容 | 需要新增器件、符号、封装和走线 |
| 缺卡芯片 | 先读手册建卡，不能猜结论 |
| AI 候选问题 | AI 只出候选，不能自动改图 |

这些会进入计划的 `skipped`，并说明原因。

## 写入语义

- 只追加 `ATTR` 覆盖记录，不重写既有记录。
- 同 `(type, id)` 取 ticket 最大者；新记录 ticket = 文件当前最大 ticket + 1。
- 插入位置在 `SCH_PAGE` 块末尾，不写到符号/封装子文档里。
- 如果原文件最后一条记录缺少行尾 `|`（编辑器 EOF 容忍），追加前会补上；这是唯一会触碰既有字节的情况。
- 追加后补一个文件末尾换行，避免格式校验器把最后一条记录误判为“载荷未结束”。
- 写入前对每个受影响图页各备份一次：`p1.esch2.schemjenny-YYYYmmdd-HHMMSS-xxxxxx.bak`。

## 复验与回滚

写入后：

1. 重新打开工程，重跑 L0 / L1 / L2。
2. 目标规则对应的原问题必须消失。
3. 不允许新增 `error` / `warning`（`L1.VALUE_MISMATCH` 是 BOM 提示，单独忽略）。
4. 任一条件不满足 → 用备份恢复所有受影响图页，返回失败。

复验通过后，计划再次运行应当为空（幂等）。

## 计划 JSON

```json
{
  "schema": "schemjenny.fix_plan/1",
  "project": "SGM5100_AIG",
  "operations": [
    {
      "id": "fix-01",
      "kind": "SET_FLAG_NET",
      "issue": "L2.CONTROL_LEVEL",
      "target": "5e886e1f1cf9fa4b (3V3→GND)",
      "description": "将 R6 的电源端从 3V3 改接 GND，使 U1.10（SHDN）为低电平",
      "page": "Schematic1/P1",
      "region": "MODE:1/3VDD ---> 偏移二进制 / 2/3VDD ---> 二进制补码",
      "risk": "low",
      "anchors": {"refs": ["U1", "R6"], "nets": ["3V3", "GND"]},
      "edits": [
        {"record": "c83ff24ee168032d", "key": "Name", "old": "3V3", "new": "GND"},
        {"record": "faa737cce7b104dd", "key": "Global Net Name", "old": "3V3", "new": "GND"}
      ]
    }
  ],
  "skipped": [
    {
      "issue": "L0.FLOATING_PIN",
      "target": "H1.1",
      "reason": "悬空脚没有可推断的目标网络，自动连线可能接错；需人工指定"
    }
  ]
}
```

## 风险分级

| risk | 含义 | 建议 |
|---|---|---|
| `low` | 只改网络归属，不新增/删除器件 | 可直接审阅后执行 |
| `medium` | 修改已有器件值，可能影响 BOM | 确认封装/料号后再执行 |

`--apply` 会执行计划中的全部操作；想逐步来就用 `--only fix-01`。

## 边界

- 修正只覆盖当前已实现的两种操作，不承诺修完所有问题。
- 修正不替代人工评审；写后仍建议在 EDA 中打开确认。
- 修正不处理 PCB、封装、BOM 选型。
- 原工程默认不动：建议先在副本上跑，确认后再对原工程执行。
