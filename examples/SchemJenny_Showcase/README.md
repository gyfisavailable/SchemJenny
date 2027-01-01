# SchemJenny 官方实测案例工程（`SchemJenny_Showcase`）

> `#嘉立创EDA AI生态热身赛` · 立创 EDA 专业版（LCEDA Pro）真实 `.eprj3` / `.epro` 实测案例集  
> **2 块板 · 23 张原理图页 · 354 个真实立创商城器件**，全部由 **SchemJenny** 纯网表自动布局布线、芯片符号功能重绘与受控编辑流程生成并复验。

## 快速打开与验证

### 1. 在立创 EDA 专业版中打开
- **方式一（推荐）**：从本仓库 [Releases](https://github.com/gyfisavailable/SchemJenny/releases) 下载单文件归档 `SchemJenny_Showcase.epro`（约 2.2 MB），在立创 EDA 专业版中直接 **文件 → 打开 / 导入**。
- **方式二**：克隆本仓库后，直接在立创 EDA 专业版中打开本目录下的 `schemjenny_showcase.eprj3`。

### 2. 用 SchemJenny 脚本一键体检复验
在仓库根目录运行：

```bash
# Board2（电源测试）：14 页全系列开关电源 + LDO，0 L0/L1/L2 错误
python scripts/schcheck.py examples/SchemJenny_Showcase/schemjenny_showcase.eprj3 --board Board2

# Board1（Schematic1）：9 页模拟 / 数字 / 高速 ADC / 跨页多单元重建案例
python scripts/schcheck.py examples/SchemJenny_Showcase/schemjenny_showcase.eprj3 --board Board1
```

---

## Board2（`电源测试`）：14 页全系列电源拓扑（全脚本自动设计）

全部 14 张电源图页均采用**先 `schsym.py` 功能重绘芯片引脚（左入右出 / 顶部双桥 / 窄框防叠字，100% 保留封装映射），再由纯网表 `components + nets` 交给 `schdesign.py` 全自动生成**，涵盖 Buck、Boost、Buck-Boost、LDO 四大电源家族，整板 `L0+L1+L2` 体检 **0 ERROR**、**0 交叉**、**0 多余局部网名**：

| 分类 | 图页名称 | 真实器件型号 | 拓扑与关键亮点 |
| :--- | :--- | :--- | :--- |
| **Buck 降压** | `TPS568230` | `TPS568230RJER` (QFN-18) | 12V→5V 同步 Buck，`BST`/`SW`/`VREG5`/`MODE`/`EN`/`SS`/`PGOOD` 全套外围 |
| **Buck 降压** | `MP1584` | `MP1584EN-LF-Z` | 24V→5V 异步 Buck + `SS34` 续流二极管 + `COMP` 竖直 RC 补偿网络 + 自动合成 `+24V` 旗标 |
| **Buck 降压** | `TPS5430` | `TPS5430DDAR` | 24V→5V 异步 Buck + `SS34` + `BOOT` 自举电容 |
| **Buck 降压** | `LM2596` | `LM2596S-ADJ` | 12V→5V 经典异步 Buck + 反馈分压 + `SS34` |
| **Buck 降压** | `SY8089` | `SY8089AAC` (SOT-23-5) | 5V→3.3V 紧凑 5 脚同步 Buck + `Cff` 前馈电容 |
| **Buck 降压** | `TPS563201` | `TPS563201DDCR` (SOT-23-6) | 12V→3.3V 紧凑 6 脚同步 Buck + `VBST` 自举 |
| **Boost 升压** | `MT3608` | `MT3608` (SOT-23-6) | 5V→12V 异步 Boost，顶部电感 + 水平整流二极管 `SS34` |
| **Boost 升压** | `XL6009` | `XL6009E1` | 5V→12V 异步 Boost（双 `SW` 脚自动竖向汇流） |
| **Boost 升压** | `TPS61088` | `TPS61088RHLR` (QFN-20) | 5V→12V 10A 同步 Boost（4×`SW` + 3×`VOUT` + `BOOT` + `VCC` + `COMP` RC + 5 路控制脚） |
| **Buck-Boost 升降压** | `TPS63020` | `TPS63020DSJR` | `VBAT`→3.3V 四开关升降压，功率电感水平拱架于 `L1`/`L2` 正上方 |
| **LDO 线性稳压** | `AMS1117` | `AMS1117-3.3` | 5V→3.3V 固定 LDO，乱序原库脚重绘 + `Cin — LDO — Cout` 一字水平对齐 |
| **LDO 线性稳压** | `TLV75533` | `TLV75533PDBVR` | 5V→3.3V 带 `EN` 固定 LDO，`EN` 上拉直并入 `+5V` 主干、`Cin` 正下方朝下 `GND` |
| **LDO 线性稳压** | `TPS73601` | `TPS73601DBVR` | 5V→3.3V 上下出脚窄框自动扩宽重绘 + `EN` + 可调 `FB` 分压 |
| **LDO 线性稳压** | `LM317` | `LM317EMP` | 12V→5V 经典可调稳压 + `ADJ` 分压与并联纹波抑制电容 |

---

## Board1（`Schematic1`）：9 页综合电路重建与架构能力案例

涵盖多分区主动规划、A3 大图幅自适应、芯片容器与去耦外移、四级运放级联、跨页多单元同一物理封装绑定等完整场景，全部页面重建前后 **100% 网表等价**、**0 死路导线**、**0 无主残留**：

| 图页名称 | 图幅 | 核心电路 | 展示能力点 |
| :--- | :---: | :--- | :--- |
| `SGM5100_高速ADC` | A3 | `SGM5100` ADC + `ADA4937` 差分驱动 + `TPS7A2033`/`LD39050` 双 LDO + 并行排阻排针 | A4 自动升级 A3；5 个规范一级分区（一区一主芯片）；高速模拟差分与双 LDO 电源 |
| `STM32F103_最小系统` | A3 | `STM32F103C8T6` + 8MHz 晶振 + 复位按键 + `TPS7A2033` LDO + 排针阵列 | 48 脚 MCU 扇出与网名精简；独立复位/晶振/接口/LDO 分区 |
| `ADS1256_精密ADC` | A4 | `ADS1256` 24 位 ADC + `REF2925` 基准 + `TPS7A2033` LDO + `X6` 晶振 | 精密模拟采样系统，`U12`/`U13` 自动套用 `ldo_regulator` 模板 |
| `SL2.1A_USB_HUB` | A4 | `SL2.1A` 四口 USB 2.0 集线器 + `USB1`~`USB5` | 主控核心 + 多路 USB 接口阵列分区 |
| `NE555_LM324_模拟信号链` | A4 | `NE555P` 时钟产生 + `LM324` 四级运放 + 双电位器（`RV71`/`RV72`） | 运放级联自动推导、电位器引脚对齐与串联偏置网络 |
| `AD8302_RF检波` | A4 | `AD8302` 射频增益相位检测 + 双 SMA 接口（`RF2`/`RF3`） | 射频模拟前端混合直连布线 |
| `多运放与LDO综合` | A4 | `LM324` 四级信号链 + `TPS7A2033` LDO + `LM358` 双运放偏置 | 同页多模拟子系统 + LDO 综合排布 |
| `跨页运放_前级U99AB` | A4 | 多单元 `U99`（`LM324`）A/B 前级单元 | 与后级页共享物理芯片 `Unique ID` 的跨页多单元放置与校验 |
| `跨页运放_后级U99CD` | A4 | 多单元 `U99`（`LM324`）C/D 后级单元 | 跨页信号无缝衔接（`STAGE2_OUT`）与多单元完整性复验 |

> 说明：`Board1` 中 `ADS1256_精密ADC` 的 SPI 串联匹配电阻外端（`R17`/`R21`/`R22`/`R24`/`R25`/`R28`）与 `SGM5100_高速ADC` 排针 `H1`/`H2` 的 1/2 脚为原参考模块保留的对外悬空端口，重建过程中 100% 原样保留。
