# 内置器件知识卡

共 **65** 张（`schemjenny.device_card/1` 格式），`schcheck` / `schfix` / `edit`
等默认从本目录加载。

* 57 张来自常用器件资料卡整理（原目录 `D:\gyfworkshop\LCEDA\cards`，
  全部 `reviewed: true`）；其中 `STM32F103C8T6` 用字段更全的新版覆盖了旧卡。
* 4 张是原 skill 内置：`ADA4937-1`、`LD39050`、`SGM5100`、`TPS7A2033`。
* 4 张是开关电源三拓扑专项补充：`TPS568230`、`MP1584`、`TPS61088`、`TPS63020`（全部 `reviewed: true`）。

校验（结构 / 条款 / TBD / 来源）：

```bash
python scripts/schcheck.py --check-cards
```

## 覆盖型号

| 类别 | 卡片 |
|---|---|
| 运放 | LM324, LM358, LMV321, NE5532, OPA2188, OPA333, TL072, TLV9062 |
| 比较器 | LM393 |
| 仪表放大器 | AD620, INA333 |
| 差分放大器 | ADA4937-1 |
| LDO 线性稳压 | ADP151, AMS1117, LD39050, LM1117, LM317, LT3045, NCP1117, TLV755P, TPS736, TPS7A02, TPS7A2033 |
| DC-DC 开关电源 | LM2596, MC34063A, MP1584, TPS5430, TPS568230, TPS61088, TPS62130, TPS63020 |
| 基准源 | TL431 |
| MCU | ATmega328P, ESP32, MSP430G2553, RP2040, RP2350, STM32F030C8T6, STM32F103C8T6, STM32F407VGT6, STM32G030C8T6, STM32L431CBT6 |
| USB 转串口 | CH340, CH343, CP2102, CP2102N, MCP2200, MCP2221A, TUSB3410 |
| USB 桥 | MCP2210 |
| RS-232 收发器 | MAX232 |
| RS-485 收发器 | MAX485 |
| CAN 收发器 | MCP2557FD, SN65HVD230 |
| 逻辑/移位寄存器 | SN74HC595 |
| 电平转换 | TXS0108E |
| 数字隔离 | ADuM1201 |
| 传感器/检测 | ADXL345, BME280, DS18B20, INA219 |
| ADC | ADS1115, SGM5100 |
| 电机驱动 | DRV8871 |
| 音频功放 | TPA3116D2 |

## 说明

* `sources` 里的 `datasheet/...` 是原资料库（`../datasheet/`）的相对路径，
  PDF 不随 skill 分发；章节/页码用于人工核对。
* 卡片规范见 `references/device-cards.md`。
