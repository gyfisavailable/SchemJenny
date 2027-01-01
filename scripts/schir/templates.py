"""二级分区布局模板：AI 说「谁进哪个槽」，脚本算坐标与朝向。

分工
----
* AI：给每个二级分区选模板，并把成员器件分配到具名槽位（ref -> slot）。
* 脚本：槽位 -> 局部坐标；枚举朝向让引脚朝对方向、与伙伴同轴；
  组间按 ``place`` 提示拼装进分区；布线、电源旗标、网表复验仍由
  ``router.py`` / ``design.py`` 完成。

为什么不再让脚本自己求解
------------------------
``grouplayout.py`` 用代价函数贪婪求解「连接脚同轴」。组里只有两三颗阻容时还行，
一旦出现 20 脚排针、48 脚芯片，候选空间爆炸，只能靠权重拍脑袋，结果既不可预期也不可复现。
模板把「相对位置」这一层固定下来，几何求解就退化成「朝向枚举 + 坐标代入」：
可复现、可评审、可复用，也是老师建议里「布局模板是长期积累的核心资产」的落点。

坐标约定
--------
* 槽位坐标是**器件本体中心**，y 轴向上，单位 10 mil，与工程网格一致。
* ``rot`` 是该槽位允许的朝向集合；两脚件的天然朝向是水平（0/180），
  竖向就是 90/270。空集合表示四向全开。
* ``aim`` 用语义而不是引脚号写：「GND 引脚朝下」「电源引脚朝上」「排针引脚朝左」。
  真实引脚号由脚本按网表反查，AI 不需要知道符号内部引脚排布。
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any, Iterable

from .geom import (abs_rect, body_bbox, exit_dirs, pin_bbox, rects_overlap,
                   rotated_offsets, two_terminal_exits)
from .patterns import is_power
from .twoterm import _pin_nets, is_two_terminal, terminal_pins


def _exits(comp, rot: float, mirror: bool,
           pin_net: dict[tuple[str, str], str]) -> dict[str, tuple[float, float]]:
    """器件出线方向：只接入 2 个脚时按两脚件轴线算（4 脚开关只用 1/2 脚）。"""
    return two_terminal_exits(comp.part, rot, mirror,
                              terminal_pins(comp, pin_net))

MARGIN = 8.0
#: 组与组之间的最小间隙。二级分区之间要留得宽一点（原 30 太挤，
#: 两个分区贴在一起读不清）；放不下时跨组连接改用网名标签。
GAP = 60.0
#: 组间拼装的扫描步长（10 mil 网格的整数倍，保证坐标可读）。
GRID = 20.0
#: 与 design.MARGIN 保持一致的分区边距。
#: `strict`（贴边）子块与分区边框之间的额外留白。
#: 只留 MARGIN（8）会让器体贴得像压在框线上，读图和后续走线都别扭。
BORDER_GAP = 24.0

DIRS: dict[str, tuple[float, float]] = {
    "right": (1.0, 0.0),
    "left": (-1.0, 0.0),
    "up": (0.0, 1.0),
    "down": (0.0, -1.0),
}

PLACES: tuple[str, ...] = (
    "center", "left", "right", "above", "below",
    "edge_left", "edge_right", "edge_top", "edge_bottom",
)

GND_NAMES = {"GND", "AGND", "DGND", "VSS", "VEE"}
#: 电源网络前缀。``is_power`` 只认固定集合，而真实工程里到处是 ``VDD_LDO``、``+5V``
#: 这类自定义电源名，所以这里再宽一层，避免"电源朝上"这条模板意图静默失效。
POWER_PREFIXES = ("VDD", "VCC", "VSS", "VBAT", "VIN", "VBUS", "VREF", "+")

#: 朝向打分的三个分量。aim 是模板意志，必须压过几何偏好。
W_AIM = 20.0
W_AXIAL = 6.0
W_DIST = 0.05
#: series_parallel 里「入口朝上游、出口朝下游」的偏好权重。
W_FLOW = 12.0
#: 多脚件「引脚多的一侧朝内」的偏好权重（低于 aim / 流程偏好）。
W_INWARD = 10.0


class TemplateError(ValueError):
    """模板引用或槽位分配不合规。AI 输出错误时直接报错，不静默降级。"""


# ---------------------------------------------------------------------------
# 模板定义
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Slot:
    """一个具名槽位。

    两种定位方式，按优先级：

    **相对定位（推荐，复合结构用）**：给 ``after`` + ``side``，
    坐标由脚本按参照槽位**器件实际尺寸**算出，间距自动，不需要人肉估高度。

    * ``after="pullup"``、``side="below"``：放在该槽位器件正下方
    * ``side="right"``：放正右侧，与参照器件**同高**
    * ``offset``：沿垂直于 side 的方向微调（below/above 时调横向，left/right 时调纵向）

    相对定位还会做**公共节点对齐**：若本槽位与参照槽位共享一个非 GND 网络
    （复位电路里的 NRST），就把两者的该网引脚对齐到同一条线，
    这样一条水平主干带两个分支就能连完，不用绕线。

    **绝对定位**：给 ``x`` / ``y``（本体中心，y 轴向上）。整组没有相对关系时用。

    ``repeat=True`` 的槽位可以接纳多个器件，第 i 个实例的坐标是
    ``(x + i*step.x, y + i*step.y)``；顺序由 AI 在 ``slots`` 里的书写顺序决定。
    """

    name: str
    desc: str = ""
    x: float = 0.0
    y: float = 0.0
    rot: tuple[float, ...] = ()
    aim: tuple[tuple[str, str], ...] = ()
    step: tuple[float, float] = (0.0, 0.0)
    repeat: bool = False
    #: 相对定位的参照槽位名；空表示绝对定位
    after: str = ""
    #: 相对参照槽位的方位
    side: str = "below"
    #: 垂直于 side 方向的微调量
    offset: float = 0.0
    #: 相对定位时与参照器件的间隙（单位 10 mil）
    gap: float = 24.0
    #: 拓扑角色，用于 ``requires_slots=False`` 时**自动认领**器件：
    #:   ``series`` 串在通路里的元件（两端都不接 GND / 电源）
    #:   ``shunt``  分路到地的元件（一端接 GND）
    #: 这样 AI 只列 members 就行，不用把"哪个是晶振、哪个是负载电容"再写一遍。
    role: str = ""

    @property
    def aim_map(self) -> dict[str, str]:
        return dict(self.aim)

    @property
    def relative(self) -> bool:
        return bool(self.after)

    def rotations(self) -> tuple[float, ...]:
        return self.rot or (0.0, 90.0, 180.0, 270.0)

    def at(self, index: int) -> tuple[float, float]:
        return (self.x + self.step[0] * index, self.y + self.step[1] * index)


@dataclass(frozen=True)
class Template:
    name: str
    desc: str
    slots: tuple[Slot, ...]
    default_place: str = "right"
    #: 组内布局方式：
    #:   ``slots``           按槽位坐标 / 相对关系摆（默认）
    #:   ``series_parallel`` 从网表推串并联树，按**引脚级对齐**摆
    #:   ``bridge_4arm``     从网表推四臂桥，按引脚级对齐摆成矩形
    topology: str = "slots"
    #: 串联主轴：``y`` 电源在上、GND 在下；``x`` 信号从左到右
    axis: str = "y"
    #: 串联相邻器件之间，一个的引脚到下一个的引脚的距离。
    #: 配合两脚件紧凑外扩 PAD_2PIN_ALONG=4，20 单位对应约 12 单位可见净间隙，
    #: 既紧凑不挤压，又留足接线空间。
    pin_gap: float = 20.0
    #: 并联支路之间的横向间隙
    branch_gap: float = 34.0
    #: 是否必须给 ``slots`` 分配。拓扑能把角色全部推导出来的模板可以置 False：
    #: 让 AI 只列 ``members``，少写一份必然与网表重复的信息。
    requires_slots: bool = True
    #: 桥式布局：中点上下偏移（中点到臂的中点引脚的距离）
    mid_offset: float = 25.0
    #: 桥式布局：两列的最小间距；0 表示「就用横臂自身的引脚间距」（推荐，零短接）
    column_gap: float = 0.0
    #: 串并联的源端/汇端网络。留空时按惯例推断（非 GND 的电源网 → GND）。
    #: 晶振这类**组内没有电源**的 Pi 网络必须显式指定，否则推断失败。
    source: str = ""
    sink: str = ""
    #: 分路器件（一端接 GND）**挂到链上节点**，而不是沿串联主轴堆下去。
    #:
    #: Pi 网络是典型例子：``parallel(C1, series(Y, C2))`` 里 C2 是挂在出口
    #: 节点 OSC_OUT 上的分路电容，不是"串联链的下一级"。按串联堆叠会让 C2.1
    #: 比 Y.2 低一整个 pin_gap，两个接口点因此高低不齐，接芯片时导线要连拐三个弯。
    #: 开启后分路器件横贴在节点所在的那条线下方，与节点引脚同高。
    shunt_attach: bool = False
    #: 容器模板：子块的布局方式见 ``children``。非容器模板此项为空。
    #: 容器只决定**子块整体放哪**，不重排子块内部——组内相对关系仍归子块自己的 solver。
    container: bool = False
    #: 容器：贴边间隙（子块外圈到芯片外圈的距离）
    side_gap: float = 40.0
    #: 容器：内圈与外圈之间的间距
    ring_gap: float = 40.0
    #: 容器：只接电源/GND 的子块（去耦、LED、独立子电路）默认放哪。
    #: ``below`` = 芯片下方；``keep`` = 保持原位不动。
    power_place: str = "keep"
    #: 容器类模板对外提供的位置名清单（供 children 的 ``at`` 引用，
    #: 也写进 catalog 给 AI 看）。非容器模板为空。
    positions: tuple[str, ...] = ()

    @property
    def slot_names(self) -> tuple[str, ...]:
        return tuple(s.name for s in self.slots)

    def slot(self, name: str) -> Slot:
        for s in self.slots:
            if s.name == name:
                return s
        raise TemplateError(
            f"模板 {self.name} 没有槽位 {name!r}；可用槽位：{'、'.join(self.slot_names)}"
        )

    def placement_order(self) -> tuple[Slot, ...]:
        """按相对定位依赖排出放置顺序（参照槽位必须先放）。

        存在循环引用时直接报错——静默取任意顺序会让布局随机漂移，
        而这种错误在图上表现为"莫名其妙的位置"，很难反查。
        """
        names = set(self.slot_names)
        for s in self.slots:
            if s.after and s.after not in names:
                raise TemplateError(
                    f"模板 {self.name} 的槽位 {s.name!r} 指向不存在的参照槽位 {s.after!r}；"
                    f"可用槽位：{'、'.join(sorted(names))}"
                )
            if s.after == s.name:
                raise TemplateError(f"模板 {self.name} 的槽位 {s.name!r} 不能以自己为参照")
            if s.relative and s.side not in ("below", "above", "left", "right"):
                raise TemplateError(
                    f"模板 {self.name} 的槽位 {s.name!r} 方位 {s.side!r} 非法；"
                    "只支持 below / above / left / right"
                )
        remaining = list(self.slots)
        ordered: list[Slot] = []
        seen: set[str] = set()
        while remaining:
            ready = [s for s in remaining if not s.after or s.after in seen]
            if not ready:
                chain = "、".join(f"{s.name}<-{s.after}" for s in remaining)
                raise TemplateError(f"模板 {self.name} 的槽位相对依赖成环：{chain}")
            for s in ready:
                ordered.append(s)
                seen.add(s.name)
                remaining.remove(s)
        return tuple(ordered)


def _slots(*slots: Slot) -> tuple[Slot, ...]:
    return tuple(slots)


TEMPLATES: tuple[Template, ...] = (
    Template(
        name="chip_core",
        desc="主芯片单独成组：芯片居中，外围二级分区围绕它拼装",
        default_place="center",
        slots=_slots(
            Slot("chip", "主芯片本体", 0.0, 0.0, rot=(0.0, 180.0)),
        ),
    ),
    Template(
        name="crystal_2pin",
        desc="两脚无源晶振 + 两颗负载电容（Pi 网络）：晶振横放居中，两颗电容竖放在两侧、"
             "GND 朝下；这是 parallel(C1, series(Y, C2)) 的拓扑，"
             "源端/汇端由模板指定（组内没有电源网，推断不出来）",
        default_place="left",
        topology="series_parallel",
        axis="y",
        pin_gap=30.0,
        # 负载电容到晶振本体的**净间隙**（从本体边缘算，不是从引脚）。
        #
        # 这个值同时决定"两颗电容相距多远"：电容挂在晶振的两个引脚上，
        # 而晶振两脚相距 40（符号固定），所以两电容的距离 = 晶振跨度 + 2×branch_gap。
        # 取 0 = 电容**贴着晶振本体边缘**排，不再留空档（用户要的紧凑效果）。
        # 再往负值走没有意义，只会让电容压进晶振。
        branch_gap=0.0,
        requires_slots=False,
        # C1/C2 是挂在 OSC_IN / OSC_OUT 节点上的分路电容，不是串联链的下一级。
        # 不挂节点，它们的引脚会比晶振低一整个 pin_gap，两条接口线高低不齐。
        shunt_attach=True,
        slots=_slots(
            Slot("xtal", "晶振（横放：两端分别接 OSC_IN / OSC_OUT）", role="series",
                 rot=(0.0, 180.0), aim=(("signal", "left"), ("signal", "right"))),
            Slot("cap", "负载电容（竖放，GND 朝下）", role="shunt", repeat=True,
                 rot=(90.0, 270.0), aim=(("gnd", "down"),)),
        ),
    ),
    Template(
        name="reset_block",
        desc="复位电路（串并联复合）：上拉电阻串在电源与 NRST 之间，按键与去抖电容在 "
             "NRST 与 GND 之间并联；拓扑从网表推导，入端引脚精确对齐、GND 各挂旗标",
        default_place="left",
        topology="series_parallel",
        axis="y",
        # 串联链（R → SW）的竖直间距（配合两脚件紧凑外扩 PAD_2PIN_ALONG=4）。
        pin_gap=20.0,
        # 并联支路（SW 与 C）的横向间距。
        branch_gap=32.0,
        slots=_slots(
            Slot("pullup", "复位上拉电阻（串在电源与 NRST 之间）",
                 0.0, 0.0, rot=(90.0, 270.0), aim=(("power", "up"), ("signal", "down"))),
            Slot("button", "复位按键（NRST → GND）",
                 0.0, 0.0, rot=(90.0, 270.0), aim=(("signal", "up"), ("gnd", "down"))),
            Slot("cap", "去抖电容（与按键并联：NRST → GND）",
                 0.0, 0.0, rot=(90.0, 270.0), aim=(("signal", "up"), ("gnd", "down"))),
        ),
    ),
    Template(
        name="osc_4pin_passive",
        desc="四脚无源晶振：两个电极脚各带一颗负载电容到 GND，两个外壳地脚各自接地；"
             "电极在封装里是对角分布的，两颗电容因此一高一低、各自水平直出（零折弯）",
        default_place="left",
        topology="osc_4pin_passive",
        requires_slots=False,
        branch_gap=15.0,
        slots=_slots(
            Slot("xtal", "四脚无源晶振（2 电极 + 2 外壳地）", rot=(0.0, 180.0)),
            Slot("cap", "负载电容（每电极一颗，接 GND）", repeat=True,
                 rot=(0.0, 180.0), aim=(("gnd", "left"),)),
        ),
    ),
    Template(
        name="osc_4pin_active",
        desc="四脚有源晶振：左侧 VCC（可带电源去耦电容）+ EN，右侧 OUT（可带源端匹配电阻）+ GND；"
             "EN 接地/拉高/悬空由设计决定，两个「可带」的器件都是可选项",
        default_place="left",
        topology="osc_4pin_active",
        requires_slots=False,
        # 从晶振**本体边缘**到附件本体边缘的净隙。
        #
        # 15 实测能稳定写入（本体间留有实距）；调到 20 会让布线的 GND 线
        # 恰好从 C36.2 引脚中段穿过，触发 `L0.PIN_ON_SEGMENT` 而整页回滚。
        # 占位框（含 PAD 外扩 10）在 15 时会压 3 个单位，但那是**软约束**：
        # 判碰撞看本体，本体之间是分开的。
        branch_gap=15.0,
        slots=_slots(
            Slot("osc", "四脚有源晶振（VCC/GND/OUT/EN）", rot=(0.0, 180.0)),
            Slot("cap", "电源去耦电容（可选，接 VCC 与 GND）", repeat=True),
            Slot("series", "源端匹配电阻（可选，如 33Ω，串在 OUT 上）"),
        ),
    ),
    Template(
        name="chip_container",
        desc="芯片容器：芯片居中，外围子块按**信号脚所在的侧**自动分配（左/右），"
             "只接电源或悬空的子块按 power_place 处理（below 或保持原位）；"
             "容器只平移子块，不重排组内",
        default_place="center",
        topology="chip_container",
        container=True,
        side_gap=50.0,
        ring_gap=50.0,
        # 只接电源/GND 或悬空的子块**保持原位**，留给人工布局
        power_place="keep",
        slots=_slots(
            Slot("chip", "主芯片（容器锚点）", 0.0, 0.0, rot=(0.0, 180.0)),
        ),
    ),
    Template(
        name="chip_container_below",
        desc="同 chip_container，但只接电源/GND 的子块（去耦、LED 等）统一放到芯片下方",
        default_place="center",
        topology="chip_container",
        container=True,
        side_gap=50.0,
        ring_gap=50.0,
        power_place="below",
        slots=_slots(
            Slot("chip", "主芯片（容器锚点）", 0.0, 0.0, rot=(0.0, 180.0)),
        ),
    ),
    Template(
        name="led_branch",
        desc="LED 支路：串联两脚件，接电源的一端在上、接地的一端在下"
             "（页面 +y 向上，故 resistor 槽 y=+40 在上、led 槽 y=-40 在下；"
             "实际哪个元件在上由网表决定，见 _fix_series_order）",
        default_place="right",
        slots=_slots(
            # aim 同时写「电源朝上」与「GND 朝下」：串联支路里元件的一端可能是电源、
            # 也可能是地（取决于接法）。只写 power 时，接地的那个解析不到任何 aim
            # 约束，朝向会随机——实测 R15 被转成 GND 朝上、与电路相反。
            Slot("resistor", "限流电阻（竖直，接电源的一端朝上 / 接地的一端朝下）",
                 0.0, 40.0, rot=(90.0, 270.0),
                 aim=(("power", "up"), ("gnd", "down"))),
            Slot("led", "发光二极管（竖直，阳极朝上、阴极朝下）", 0.0, -40.0,
                 rot=(90.0, 270.0), aim=(("power", "up"), ("gnd", "down"))),
        ),
    ),
    Template(
        name="decoupling_row",
        desc="去耦电容排：竖放一列，电源朝上、GND 朝下，贴在芯片下方",
        default_place="below",
        slots=_slots(
            Slot("cap", "去耦电容（竖放，电源朝上、GND 朝下）", 0.0, 0.0,
                 rot=(90.0, 270.0), aim=(("power", "up"), ("gnd", "down")),
                 step=(30.0, 0.0), repeat=True),
        ),
    ),
    Template(
        name="header_pins_left",
        desc="排针：竖排，引脚朝左（放在分区右侧，引脚朝内）",
        default_place="edge_right",
        slots=_slots(
            Slot("pins", "排针（引脚朝左）", 0.0, 0.0,
                 rot=(0.0, 180.0, 90.0, 270.0), aim=(("pins", "left"),)),
        ),
    ),
    Template(
        name="header_pins_right",
        desc="排针：竖排，引脚朝右（放在分区左侧，引脚朝内）",
        default_place="edge_left",
        slots=_slots(
            Slot("pins", "排针（引脚朝右）", 0.0, 0.0,
                 rot=(180.0, 0.0, 90.0, 270.0), aim=(("pins", "right"),)),
        ),
    ),
    Template(
        name="ldo_3pin",
        desc="三端稳压：芯片居中，输入/输出电容在两侧、GND 朝下",
        default_place="right",
        slots=_slots(
            Slot("regulator", "稳压芯片", 0.0, 0.0, rot=(0.0,)),
            Slot("cin", "输入电容（GND 朝下）", -95.0, 40.0,
                 rot=(90.0, 270.0), aim=(("gnd", "down"),),
                 step=(-30.0, 0.0), repeat=True),
            Slot("cout", "输出电容（GND 朝下）", 65.0, 40.0,
                 rot=(90.0, 270.0), aim=(("gnd", "down"),),
                 step=(30.0, 0.0), repeat=True),
        ),
    ),
    Template(
        name="row_2pin",
        desc="两脚件横排（无特定方向要求时的兜底模板）",
        default_place="below",
        slots=_slots(
            Slot("cell", "两脚器件（竖放，GND 朝下）", 0.0, 0.0,
                 rot=(90.0, 270.0), aim=(("gnd", "down"),),
                 step=(40.0, 0.0), repeat=True),
        ),
    ),
    Template(
        name="pin_branch",
        desc="芯片单端元件：只用**一个脚**接芯片（BOOT/模式上下拉电阻、偏置电容等）。"
             "横向放置，接芯片的那只脚朝向芯片、另一端朝外；"
             "容器会把它对齐到自己那个芯片脚。配合 children 的 each:true 逐个摆",
        default_place="right",
        # 关键：rot 只给 (0,180) → 元件是**横**的，引脚在 ±x 方向。
        # 不给 aim —— 哪只脚朝芯片由容器的 _best_child_rotation 按网表决定，
        # 写死 aim（如 gnd-down）会把它转成竖放，"正对芯片"就没了。
        slots=_slots(
            Slot("cell", "单端两脚元件（横向，接芯片端朝内）", 0.0, 0.0,
                 rot=(0.0, 180.0), step=(0.0, -40.0), repeat=True),
        ),
    ),
    Template(
        name="bridge_4arm",
        desc="四臂桥（惠斯通/整流桥）：两个中点左/右、两条供电轨上/下，横臂水平跨接中点；"
             "拓扑从网表推导，五件全部引脚级对齐成矩形",
        default_place="below",
        topology="bridge_4arm",
        requires_slots=False,
        column_gap=0.0,
        mid_offset=25.0,
        slots=_slots(
            Slot("arm", "四个桥臂（顺序无关，角色由网表推导）",
                 rot=(90.0, 270.0), repeat=True),
            Slot("cross", "横臂：跨接两个中点的那个器件", rot=(0.0, 180.0)),
        ),
    ),
    Template(
        name="series_chain",
        desc="两脚件竖向串联：电源在上、GND 在下",
        default_place="right",
        slots=_slots(
            Slot("cell", "串联器件（竖放）", 0.0, 0.0,
                 rot=(90.0, 270.0), aim=(("power", "up"), ("gnd", "down")),
                 step=(0.0, -60.0), repeat=True),
        ),
    ),
    Template(
        name="series_parallel",
        desc="通用串并联网络：两脚器件按网表自动推导串联/并联拓扑并引脚级对齐摆放。"
             "组上可写 source / sink 指定入口/出口网（不写则按电源→GND 或信号链推断）。"
             "适合放在 opamp 模板的 children 里当输入/反馈/输出网络",
        default_place="below",
        topology="series_parallel",
        requires_slots=False,
        slots=_slots(
            Slot("cell", "参与串并联的两脚器件（顺序由网表推导）", repeat=True),
        ),
    ),
    Template(
        name="diff_filter",
        desc="差分双轨滤波/去耦网络：跨接并联件（如 C1||C2 或 C28）竖直并联在上下两轨之间，"
             "两端外接支路（如 C3/C4 对地去耦或 R26/R27 串联输出电阻）水平精准对齐两轨引脚。"
             "整体作为刚体 Fragment，可由容器按接口脚自动旋转、水平镜像并平移到芯片引脚旁",
        default_place="left",
        topology="diff_filter",
        requires_slots=False,
        pin_gap=18.0,
        branch_gap=26.0,
        slots=_slots(
            Slot("cell", "参与差分双轨网络的两脚器件（跨接件与上下支路由网表自动推导）", repeat=True),
        ),
    ),
    Template(
        name="sk_filter",
        desc="Sallen-Key（SK）二阶有源滤波器架构（参照通用拓扑图）：运放同相输入，输入链 "
             "Z1→节点A→Z2→IN+，Z3 从 IN+ 节点**竖直向下**到 GND，Z4 横跨顶部（节点A→OUT）；"
             "可选增益网络 rf（IN-→OUT）、rg（IN-→GND）。低通时 Z1/Z2 用 R、Z3/Z4 用 C；"
             "高通时 R/C 对调。运放单元放 amp 槽，其余五颗两脚件按 z1/z2/z3/z4（+可选 rf/rg）"
             "分配。默认运放上下翻转（+ 在上、- 在下）；Z3 始终向下、Z4 始终在顶部。"
             "组上显式写 flip: false 可恢复 + 在下、- 在上。单位增益跟随器（IN- 与 OUT 同网）"
             "单位增益时，回线从运放本体上方绕行（wire_hints，水平段 >= amp.y + 100）。",
        default_place="center",
        topology="sk_filter",
        requires_slots=True,
        slots=_slots(
            Slot("amp", "运放单元（SK 用同相输入 IN+）"),
            Slot("z1", "输入串联位（VIN→节点A）", role="series"),
            Slot("z2", "串联位（节点A→IN+）", role="series"),
            Slot("z3", "分路位（IN+ 节点→GND）", role="shunt"),
            Slot("z4", "反馈位（节点A→OUT）", role="feedback"),
            Slot("rf", "可选：增益反馈电阻（IN-→OUT）", role="feedback"),
            Slot("rg", "可选：增益分压电阻（IN-→GND）", role="shunt"),
        ),
    ),
    Template(
        name="mfb_filter",
        desc="MFB（多重反馈/Rauch）二阶有源滤波器架构：运放反相输入。"
             "Z1 输入串联（VIN→节点X）、Z2（X→IN-）、Z3（X→OUT，位于 Z2 正上方）、"
             "Z4（X→GND）、Z5（IN-→OUT）**竖直**放在运放上方，轴线对齐 IN- 引脚、"
             "上边引脚与 Z3 轴线同高（电容 C2 竖放）。低通时 Z1/Z2/Z3 用 R、Z4/Z5 用 C；"
             "高通时 R/C 对调。运放放 amp 槽，其余五颗两脚件按 z1..z5 分配。"
             "组上写 flip: true 可把运放上下翻转（+/- 输入脚互换）。",
        default_place="center",
        topology="mfb_filter",
        requires_slots=True,
        slots=_slots(
            Slot("amp", "运放单元（MFB 用反相输入 IN-）"),
            Slot("z1", "输入串联位（VIN→节点X）", role="series"),
            Slot("z2", "串联位（节点X→IN-）", role="series"),
            Slot("z3", "反馈位（节点X→OUT）", role="feedback"),
            Slot("z4", "分路位（节点X→GND）", role="shunt"),
            Slot("z5", "反馈位（IN-→OUT）", role="feedback"),
        ),
    ),
    Template(
        name="buck_converter",
        desc="开关电源（Buck 同步/异步降压）专用功率流模板：严格按左→右能量流排布。"
             "左侧上方为 VCC 旁路与 VIN 输入电容并联排（小容值高频电容靠芯片），"
             "左侧下方按引脚由下而上阶梯排布 SS / EN / MODE / COMP 控制外围（零交叉）；"
             "芯片右侧上方为 BST 自举支路（支持单电容或 0Ω+电容），齐平 SW 引脚水平直出功率电感 L，"
             "电感右侧紧接 FB 反馈分压（直回芯片 FB 脚，可选并联前馈电容 Cff）与 Cout 输出电容并联排；"
             "右下方水平直出 PGOOD 上拉与集中 GND 汇流条。配合 schsym.py 重绘符号效果最佳。",
        default_place="center",
        topology="buck_converter",
        requires_slots=False,
        slots=_slots(
            Slot("chip", "Buck 开关电源主芯片", 0.0, 0.0, rot=(0.0,)),
            Slot("part", "Buck 外围器件（自动按网表归位）", 0.0, 0.0, repeat=True),
        ),
    ),
    Template(
        name="boost_converter",
        desc="开关电源（Boost 异步/同步升压）专用功率流模板：严格按左→上→右能量流排布。"
             "左侧为 Cin 输入电容排（顶脚抬高至顶部功率母线）与控制支路阶梯排布（EN/FSW/MODE/SS/COMP/ILIM）；"
             "电感 L（VIN↔SW）水平架于芯片上方功率桥，右侧竖直汇入 SW 引脚；"
             "异步 Boost 在 L 右侧水平接续整流肖特基二极管 D（SW→VOUT）再接 FB 分压与 Cout 并联排；"
             "同步 Boost（如 TPS61088）支持右侧 BOOT 自举支路，由芯片 VOUT 引脚群水平引出接 FB 分压与 Cout 并联排。",
        default_place="center",
        topology="boost_converter",
        requires_slots=False,
        slots=_slots(
            Slot("chip", "Boost 升压开关电源主芯片", 0.0, 0.0, rot=(0.0,)),
            Slot("part", "Boost 外围器件（自动按网表归位）", 0.0, 0.0, repeat=True),
        ),
    ),
    Template(
        name="buck_boost_converter",
        desc="开关电源（四开关 Buck-Boost 升降压，如 TPS63020/TPS63070）专用功率流模板："
             "功率电感 L（L1↔L2）水平拱架于芯片正上方，左侧 L1 与右侧 L2 对称竖直汇入芯片顶部双桥脚；"
             "左侧中上部为 VIN/VINA 输入电容并联排，左下方阶梯排布 PS/SYNC、EN 等控制支路；"
             "右侧中上部由 VOUT 水平直出 FB 反馈分压与 Cout 输出电容并联排，右下方水平直出 PG 上拉与 GND。",
        default_place="center",
        topology="buck_boost_converter",
        requires_slots=False,
        slots=_slots(
            Slot("chip", "Buck-Boost 开关电源主芯片", 0.0, 0.0, rot=(0.0,)),
            Slot("part", "Buck-Boost 外围器件（自动按网表归位）", 0.0, 0.0, repeat=True),
        ),
    ),
    Template(
        name="ldo_regulator",
        desc="LDO / 线性稳压电源左→右功率流模板：左侧 VIN 输入母线串联 Cin 电容排与 EN/SHDN 控制支路，"
             "LDO 居中，右侧 VOUT 输出母线串联可选 FB/ADJ 分压（及前馈/纹波电容）与 Cout 输出电容排，"
             "右下方排布 PG 状态上拉与 GND。",
        default_place="center",
        topology="ldo_regulator",
        requires_slots=False,
        slots=_slots(
            Slot("chip", "LDO 线性稳压主芯片", 0.0, 0.0, rot=(0.0,)),
            Slot("part", "LDO 外围器件（自动按网表归位）", 0.0, 0.0, repeat=True),
        ),
    ),
    Template(
        name="opamp",
        desc="运放通用模板（参照手工“运放通用模板”画法）：运放居中，输入在左、输出在右。"
             "children 用 at 指定占位：in+ / in-（输入串联位，水平、贴同侧引脚高度）、"
             "shunt+ / shunt-（输入节点分路位，竖直、在节点下方）、feedback（反馈网络位，"
             "运放上方水平跨接 OUT→IN-）、out（输出串联位，水平）、v+ / v-（电源去耦位）、"
             "left / right / above / below（通用兜底）。每个位置可套任意模板，包括"
             " series_parallel 串并联网络；空白位置可不填。适用于单运放或双/四运放的一个单元",
        default_place="center",
        topology="opamp",
        container=True,
        positions=("in+", "in-", "shunt+", "shunt-", "feedback", "out",
                   "v+", "v-", "left", "right", "above", "below"),
        slots=_slots(
            Slot("amp", "运放器件（单运放或双/四运放的一个子部件）", 0.0, 0.0, rot=(0.0,)),
        ),
    ),
)

TEMPLATE_MAP: dict[str, Template] = {t.name: t for t in TEMPLATES}


def template_names() -> tuple[str, ...]:
    return tuple(t.name for t in TEMPLATES)


def get_template(name: str) -> Template:
    tpl = TEMPLATE_MAP.get(str(name or ""))
    if tpl is None:
        raise TemplateError(
            f"未知模板 {name!r}；可用模板：{'、'.join(template_names())}"
        )
    # topology 在取得模板时校验，而不是在 import 期校验：
    # TEMPLATES 定义在 solver 注册之前，import 期校验会因为注册表还空着而全部失败。
    if tpl.topology not in TOPOLOGY_SOLVERS:
        raise TemplateError(
            f"模板 {tpl.name!r} 声明了未注册的 topology={tpl.topology!r}；"
            f"已注册：{'、'.join(topology_names())}"
        )
    return tpl


def template_catalog() -> list[dict[str, Any]]:
    """给 AI 审阅用的模板清单（含槽位的语义说明，不含绝对坐标以外的几何）。"""
    out = []
    for t in TEMPLATES:
        out.append({
            "name": t.name,
            "desc": t.desc,
            "topology": t.topology,
            "default_place": t.default_place,
            "slots": [
                {
                    "name": s.name,
                    "desc": s.desc,
                    "repeat": s.repeat,
                    "role": s.role,
                    "aim": s.aim_map,
                    "after": s.after,
                    "side": s.side if s.relative else "",
                }
                for s in t.slots
            ],
            "requires_slots": t.requires_slots,
            "source": t.source,
            "sink": t.sink,
            "positions": list(t.positions),
        })
    return out


# ---------------------------------------------------------------------------
# 网表辅助
# ---------------------------------------------------------------------------

def _pin_net_map(nets: dict[str, list[str]]) -> dict[tuple[str, str], str]:
    out: dict[tuple[str, str], str] = {}
    for net, pins in nets.items():
        for item in pins:
            if "." not in str(item):
                continue
            ref, num = str(item).split(".", 1)
            out[(ref, num)] = net
    return out


def _role_of(net: str | None) -> str:
    """引脚网络的角色：gnd / power / signal。"""
    if not net:
        return ""
    up = net.strip().upper()
    if up in GND_NAMES or up.endswith("GND"):
        return "gnd"
    if is_power(net) or up.startswith(POWER_PREFIXES):
        return "power"
    return "signal"


def _aim_pins(slot: Slot, comp, pin_net: dict[tuple[str, str], str]) -> dict[str, str]:
    """把语义 aim（gnd/power/signal/pins/引脚号）展开成 {引脚号: 方向}。"""
    out: dict[str, str] = {}
    for key, want in slot.aim_map.items():
        if want not in DIRS:
            raise TemplateError(
                f"模板 {slot.name} 的 aim 方向 {want!r} 非法；只支持 {'、'.join(DIRS)}"
            )
        if key == "pins":
            for pin in comp.part.pins:
                out[pin.number] = want
            continue
        for pin in comp.part.pins:
            if key in ("gnd", "power", "signal"):
                if _role_of(pin_net.get((comp.ref, pin.number))) == key:
                    out[pin.number] = want
            elif key == pin.number:
                out[pin.number] = want
    return out


def _members_from_slots(raw_group: dict[str, Any], tpl: Template) -> list[str]:
    """从 ``slots`` 写法反推成员列表（顺序：先按模板槽位，再按书写顺序）。"""
    raw = raw_group.get("slots")
    if raw is None:
        raw = raw_group.get("assign")
    if not raw:
        return []
    slot_names = set(tpl.slot_names)
    found: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("ref"):
                found.append(str(item["ref"]).strip())
    elif isinstance(raw, dict):
        for key, val in raw.items():
            k = str(key).strip()
            if isinstance(val, str):
                found.append(val.strip() if k in slot_names else k)
            elif isinstance(val, (list, tuple)):
                found.extend(str(r).strip() for r in val)
    seen: set[str] = set()
    out: list[str] = []
    for ref in found:
        if ref and ref not in seen:
            seen.add(ref)
            out.append(ref)
    return out


# ---------------------------------------------------------------------------
# 槽位分配
# ---------------------------------------------------------------------------

def normalize_assignment(raw_group: dict[str, Any], members: list[str],
                         tpl: Template) -> list[tuple[str, str]]:
    """把 ``slots`` 写法归一成 [(ref, slot_name)]，顺序即 repeat 槽位的实例顺序。

    支持三种写法（同一份 spec 里可以混用）：

    .. code-block:: json

        "slots": {"Y1": "xtal", "C1": "cap", "C2": "cap"}   // ref -> 槽位
        "slots": {"xtal": "Y1", "cap": ["C1", "C2"]}        // 槽位 -> ref(s)
        "slots": [{"ref": "C1", "slot": "cap"}, ...]        // 数组形式

    键同形（既是槽位名又是位号）时按**槽位名**解释，因为模板槽位名是受控词汇。
    """
    raw = raw_group.get("slots")
    if raw is None:
        raw = raw_group.get("assign")
    if raw is None or raw == {}:
        raise TemplateError(
            f"二级分区 {raw_group.get('label')!r} 用了模板 {tpl.name}，但没有给 slots 分配"
        )

    slot_names = set(tpl.slot_names)
    pairs: list[tuple[str, str]] = []
    if isinstance(raw, list):
        for idx, item in enumerate(raw, start=1):
            if not isinstance(item, dict):
                raise TemplateError(f"slots[{idx}] 必须是对象")
            ref = str(item.get("ref") or "").strip()
            slot = str(item.get("slot") or "").strip()
            if not ref or not slot:
                raise TemplateError(f"slots[{idx}] 需要 ref 与 slot")
            pairs.append((ref, slot))
    elif isinstance(raw, dict):
        for key, val in raw.items():
            k = str(key).strip()
            if isinstance(val, str):
                if k in slot_names:
                    pairs.append((val.strip(), k))
                else:
                    pairs.append((k, val.strip()))
            elif isinstance(val, (list, tuple)):
                if k not in slot_names:
                    raise TemplateError(
                        f"slots 里 {k!r} 的值是数组，只能挂在槽位名下；"
                        f"{tpl.name} 的槽位：{'、'.join(tpl.slot_names)}"
                    )
                pairs.extend((str(r).strip(), k) for r in val)
            else:
                raise TemplateError(f"slots[{k!r}] 的值必须是字符串或数组")
    else:
        raise TemplateError("slots 必须是对象或数组")

    # 校验
    known = set(members)
    seen: dict[str, int] = {}
    counts = Counter(slot for _ref, slot in pairs)
    for ref, slot in pairs:
        if slot not in slot_names:
            raise TemplateError(
                f"分区 {raw_group.get('label')!r} 引用了不存在的槽位 {slot!r}；"
                f"模板 {tpl.name} 的槽位：{'、'.join(tpl.slot_names)}"
            )
        if ref not in known:
            raise TemplateError(f"槽位 {slot} 的成员 {ref!r} 不在该分区 members 里")
        if seen.get(ref):
            raise TemplateError(f"{ref} 被分配到多个槽位")
        seen[ref] = 1
    for slot_name, n in counts.items():
        if n > 1 and not tpl.slot(slot_name).repeat:
            raise TemplateError(
                f"槽位 {slot_name} 不允许多个器件（需要一槽多件请在模板里标 repeat）"
            )
    missing = [m for m in members if not seen.get(m)]
    if missing:
        raise TemplateError(
            f"分区 {raw_group.get('label')!r} 有器件没有分配槽位：{'、'.join(missing)}"
        )
    return pairs


# ---------------------------------------------------------------------------
# 组内几何
# ---------------------------------------------------------------------------

def _orientation_candidates(comp, slot: Slot) -> list[tuple[float, bool]]:
    rots = slot.rotations()
    mirrors = (False, True) if len(comp.part.pins) <= 4 else (False,)
    return [(rot, mir) for rot in rots for mir in mirrors]


def _score_orientation(comp, rot: float, mirror: bool, slot_xy: tuple[float, float],
                       aim: dict[str, str], placed_pins: dict[str, list[tuple[float, float]]],
                       pin_net: dict[tuple[str, str], str]) -> tuple[float, float, float, float]:
    """打分：aim 满足度 > 与已放置伙伴同轴 > 距离近。"""
    offs = rotated_offsets(comp.part, rot, mirror)
    box = pin_bbox(comp.part, rot, mirror)
    exits = _exits(comp, rot, mirror, pin_net)
    cx = (box[0] + box[2]) / 2.0
    cy = (box[1] + box[3]) / 2.0
    pos = {num: (slot_xy[0] + ox - cx, slot_xy[1] + oy - cy) for num, (ox, oy) in offs.items()}

    aim_score = 0.0
    for num, want in aim.items():
        got = exits.get(num)
        aim_score += W_AIM if got == DIRS[want] else -W_AIM

    axial = 0.0
    dist = 0.0
    for num, xy in pos.items():
        net = pin_net.get((comp.ref, num))
        if not net or _role_of(net) == "gnd":
            continue
        best: tuple[int, float] | None = None
        for other in placed_pins.get(net, ()):   # 同网已放置伙伴
            d = abs(xy[0] - other[0]) + abs(xy[1] - other[1])
            same_row = abs(xy[1] - other[1]) < 1e-6
            same_col = abs(xy[0] - other[0]) < 1e-6
            cand = (0 if (same_row or same_col) else 1, d)
            if best is None or cand < best:
                best = cand
        if best is not None:
            axial += W_AXIAL if best[0] == 0 else 0.0
            dist += best[1]

    # 多脚件（排针 / Type-C …）：引脚多的一侧应朝内——朝已放置伙伴的
    # 分布中心（还没有伙伴时取模板原点）。没有显式 aim 时才启用，
    # 有 aim 的槽位方向已由模板指定。
    # 判据看**接入电路的脚**：4 脚轻触开关只接两脚时按两脚件处理，不算多脚件。
    inward = 0.0
    attached = terminal_pins(comp, pin_net)
    if len(attached) >= 4 and not aim:
        cnt = Counter((round(exits[n][0], 3), round(exits[n][1], 3))
                      for n in attached if n in exits)
        if cnt:
            side = cnt.most_common(1)[0][0]
            pts = [p for v in placed_pins.values() for p in v]
            if pts:
                tx = sum(p[0] for p in pts) / len(pts)
                ty = sum(p[1] for p in pts) / len(pts)
            else:
                tx, ty = 0.0, 0.0
            vx, vy = tx - slot_xy[0], ty - slot_xy[1]
            n = (vx * vx + vy * vy) ** 0.5 or 1.0
            inward = W_INWARD * (side[0] * vx + side[1] * vy) / n
    return (aim_score + inward, axial, dist, 0.0)


@dataclass
class Fragment:
    """一个二级分区布局产出的几何片段。

    这是模板系统的**唯一输出契约**：槽位、串并联、桥式……每种叶子形态各自算完，
    都归约成同一个 Fragment，上层拼装只看这个结构，不需要知道下面用的是哪种算法。

    ``anchors`` 是这次升级的关键：``net -> 该网络在本片段内的所有引脚绝对坐标``。
    有了它，上层才能把「子块某个网络的引脚」对准「父块某个引脚」。
    之前 solver 只返回 ``(instances, entries)``，内部算出来的引脚位置全被丢掉，
    所以只能按**包围盒中心**对齐——晶振符号高度一变就错位。
    """

    comps: list[Any]
    bbox: tuple[float, float, float, float]
    anchors: dict[str, list[tuple[float, float]]] = field(default_factory=dict)
    entries: list[dict[str, Any]] = field(default_factory=list)
    instances: list[tuple[Any, int, str]] = field(default_factory=list)
    #: 容器专用：**不归容器管**的器件（保持原位，留给人工布局）。
    #: 它们不在 ``comps`` 里，所以不会被容器平移；但也不算"未分配"。
    untouched: list[Any] = field(default_factory=list)
    #: 容器专用：保持原位的子块名，用于报告。
    kept_labels: list[str] = field(default_factory=list)
    #: solver 想告诉上层的提示（挤不下、保持原位等），由 plan_layout 汇总。
    warnings: list[str] = field(default_factory=list)
    #: 引脚→网络映射。``rotate`` 要用它从引脚偏移重算锚点。
    pin_net: dict[tuple[str, str], str] = field(default_factory=dict)
    #: 模板指定的走线路径（绝对坐标，随 translate/rotate/mirror 一起变换）：
    #: net -> [折线点列表]。有它的网由布线器按给定折线直连（不再自动找路），
    #: 用于把某些「约定俗成」的连线固定成固定走向（如 SK 跟随器从运放上方绕行）。
    wire_hints: dict[str, list[list[tuple[float, float]]]] = field(default_factory=dict)

    @property
    def width(self) -> float:
        return self.bbox[2] - self.bbox[0]

    @property
    def height(self) -> float:
        return self.bbox[3] - self.bbox[1]

    @property
    def center(self) -> tuple[float, float]:
        return ((self.bbox[0] + self.bbox[2]) / 2.0, (self.bbox[1] + self.bbox[3]) / 2.0)

    def translate(self, dx: float, dy: float) -> None:
        for comp in self.comps:
            comp.x += dx
            comp.y += dy
        for entry in self.entries:
            if entry.get("x") is None:
                continue
            entry["x"] = round(entry["x"] + dx, 2)
            entry["y"] = round(entry["y"] + dy, 2)
        for pins in self.anchors.values():
            for i, (px, py) in enumerate(pins):
                pins[i] = (round(px + dx, 2), round(py + dy, 2))
        for paths in self.wire_hints.values():
            for path in paths:
                for i, (px, py) in enumerate(path):
                    path[i] = (round(px + dx, 2), round(py + dy, 2))
        x0, y0, x1, y1 = self.bbox
        self.bbox = (x0 + dx, y0 + dy, x1 + dx, y1 + dy)

    def rotate(self, degrees: float) -> None:
        """把整个片段绕中心旋转（90° 的整数倍）。

        器件位姿、锚点、包围盒一起转。用途：

        * 晶振这类**横竖各有优劣**的子块，按芯片引脚走向挑一个更顺的朝向；
        * 排针让引脚朝向芯片，而不是朝外。

        位姿换算的关键：**镜像是与旋转反交换的**（``R(θ)·M = M·R(-θ)``），所以

        * 不镜像：``rot' = rot + θ``
        * 镜像：　``rot' = rot - θ``

        镜像位本身不变。写错这一条，旋转后的器件引脚会镜像翻反。
        """
        k = int(round(float(degrees) / 90.0)) % 4
        if k == 0:
            return
        theta = 90.0 * k
        cx, cy = self.center

        def rot_pt(px: float, py: float) -> tuple[float, float]:
            dx, dy = px - cx, py - cy
            for _ in range(k):
                dx, dy = -dy, dx
            return round(cx + dx, 2), round(cy + dy, 2)

        for comp in self.comps:
            comp.x, comp.y = rot_pt(comp.x, comp.y)
            old = float(comp.rotation or 0.0)
            comp.rotation = (old - theta if comp.mirror else old + theta) % 360.0
            comp.bbox = pin_bbox(comp.part, comp.rotation, comp.mirror)
        for entry in self.entries:
            if entry.get("x") is None:
                continue
            entry["x"], entry["y"] = rot_pt(entry["x"], entry["y"])
            old = float(entry.get("rotation") or 0.0)
            entry["rotation"] = (old - theta if entry.get("mirror") else old + theta) % 360.0
        for paths in self.wire_hints.values():
            for path in paths:
                for i, (px, py) in enumerate(path):
                    path[i] = rot_pt(px, py)
        # 锚点从**引脚偏移**重算，不直接转坐标：符号的 (rot,mirror) 才是权威，
        # 直接转点会在镜像件上与器件几何失配。
        self.anchors = {}
        for comp in self.comps:
            offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
            for num, (ox, oy) in offs.items():
                net = self.pin_net.get((comp.ref, num))
                if net:
                    self.anchors.setdefault(net, []).append(
                        (round(comp.x + ox, 2), round(comp.y + oy, 2))
                    )
        self.recompute_bbox()

    def mirror_x(self) -> None:
        """把整个片段左右镜像（绕自身中心的竖直轴）。

        为什么需要它：晶振这类"中间串联件 + 两端并联件"的子块，
        单纯**旋转**改不了并联件的朝向。80° 转过去以后，
        两颗负载电容的 GND 脚会指向芯片一侧（实测 ADS1256 就是），
        而旋转 180° 虽然能把它们甩到外侧，却会打乱引脚顺序导致走线交叉。

        镜像可以两全：并联件翻到外侧，串联件的引脚上下顺序不变。

        位姿换算：LCEDA Pro 的变换为 ``M(θ, m) = S_x^m · R(θ)``，左乘水平镜像
        ``S_x`` 得 ``S_x · S_x^m · R(θ) = S_x^(not m) · R(θ)``，所以

            ``rot' = rot``，``mirror' = not mirror``
        """
        if not self.comps:
            return
        cx, _cy = self.center

        def flip_pt(px: float) -> float:
            return round(2.0 * cx - px, 2)

        for comp in self.comps:
            comp.x = flip_pt(comp.x)
            comp.mirror = not comp.mirror
            comp.bbox = pin_bbox(comp.part, comp.rotation, comp.mirror)
        for entry in self.entries:
            if entry.get("x") is None:
                continue
            entry["x"] = flip_pt(entry["x"])
            entry["mirror"] = not entry.get("mirror")
        for paths in self.wire_hints.values():
            for path in paths:
                for i, (px, py) in enumerate(path):
                    path[i] = (flip_pt(px), py)
        # 锚点同样从引脚偏移重算（符号的 (rot,mirror) 才是权威）
        self.anchors = {}
        for comp in self.comps:
            offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
            for num, (ox, oy) in offs.items():
                net = self.pin_net.get((comp.ref, num))
                if net:
                    self.anchors.setdefault(net, []).append(
                        (round(comp.x + ox, 2), round(comp.y + oy, 2))
                    )
        self.recompute_bbox()

    def nets(self) -> set[str]:
        return set(self.anchors)

    def recompute_bbox(self) -> None:
        """器件被外部直接改过位姿后，重算 bbox 与 anchors。"""
        if not self.comps:
            return
        xs0 = [c.x + c.bbox[0] for c in self.comps]
        ys0 = [c.y + c.bbox[1] for c in self.comps]
        xs1 = [c.x + c.bbox[2] for c in self.comps]
        ys1 = [c.y + c.bbox[3] for c in self.comps]
        xs0.append(min(c.x for c in self.comps))
        xs1.append(max(c.x for c in self.comps))
        ys0.append(min(c.y for c in self.comps))
        ys1.append(max(c.y for c in self.comps))
        self.bbox = (min(xs0), min(ys0), max(xs1), max(ys1))

    def nearest_anchor(self, net: str,
                       target: tuple[float, float] | None = None
                       ) -> tuple[float, float] | None:
        """该网络在本片段内的一个引脚；给了 target 就取曼哈顿距离最近的那个。"""
        pins = self.anchors.get(net) or []
        if not pins:
            return None
        if target is None:
            return pins[0]
        return min(pins, key=lambda p: abs(p[0] - target[0]) + abs(p[1] - target[1]))

    def signal_anchors(self) -> dict[str, list[tuple[float, float]]]:
        return {n: p for n, p in self.anchors.items() if _role_of(n) == "signal"}


@dataclass
class SolveContext:
    """一次组内布局求解的全部输入。

    solver 只依赖这个结构，不再直接吃 ``(tpl, grouped, by_ref, pin_net, nets)``
    五个位置参数——新增一种形态时不用猜参数顺序，也不会因为加字段改所有调用点。
    """

    tpl: "Template"
    grouped: dict[str, list[str]]
    by_ref: dict[str, Any]
    pin_net: dict[tuple[str, str], str]
    nets: dict[str, list[str]]
    pins_by_ref: dict[str, list[str]] = field(default_factory=dict)
    #: 无名网络的引脚分组：合成标识 -> [REF.PIN]。真实工程的连通关系经常没有网名，
    #: 桥式这类"按连接形状识别"的拓扑必须能读它们，否则非得先手工命名才能布局。
    net_groups: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    #: 容器模板的子块 spec 列表（每个元素与 ``layout_groups`` 的元素同构）。
    children: list[dict[str, Any]] = field(default_factory=list)
    #: 子块回调：``fn(raw_child_spec) -> GroupPlan``。由 ``_plan_group`` 注入，
    #: 让容器能递归复用同一套模板解析，而不用把逻辑抄一遍。
    plan_child: Any = None
    #: 目标分区。容器要把芯片居中、把子块夹在分区内，需要知道边界。
    region: Any = None
    #: 全部器件在**任何 solver 动手之前**的位姿：ref -> (x, y, rotation, mirror)。
    #: 容器用它把"保持原位"的子块还原回去——子块 solver 都在原点附近排版，
    #: 不还原就等于把人家搬到原点去了。
    #: 存**锚点+朝向**而不是包围盒：包围盒口径（含不含 PAD）容易和 solver 不一致，
    #: 锚点是器件自身的属性，还原时不失真。
    orig_poses: dict[str, tuple[float, float, float, bool]] = field(default_factory=dict)
    #: 组级选项（来自 layout_groups 元素本身，不属于模板静态定义）：如
    #: ``flip=True`` 让运放上下翻转（+/- 输入脚位置互换）。
    options: dict[str, Any] = field(default_factory=dict)

    def ordered_refs(self) -> list[str]:
        """按槽位声明顺序（含相对依赖拓扑序）展开的位号列表。"""
        out: list[str] = []
        for slot in self.tpl.placement_order():
            out.extend(self.grouped.get(slot.name, []))
        return out


#: 组内布局方式注册表：``topology`` 名 -> solver。
#: 新增 bridge / ladder / star 时只要写一个 solver 并 ``@register_topology("...")``，
#: 不需要改动分派处（原来是 ``if tpl.topology == "series_parallel":`` 一行硬编码）。
TOPOLOGY_SOLVERS: dict[str, "SolverFn"] = {}


def register_topology(name: str):
    """把一个 solver 注册成 ``topology=<name>``。"""
    def deco(fn: "SolverFn") -> "SolverFn":
        TOPOLOGY_SOLVERS[str(name)] = fn
        return fn
    return deco


def topology_names() -> tuple[str, ...]:
    return tuple(sorted(TOPOLOGY_SOLVERS))


def get_topology_solver(name: str) -> "SolverFn":
    solver = TOPOLOGY_SOLVERS.get(str(name or ""))
    if solver is None:
        raise TemplateError(
            f"未知的组内布局方式 topology={name!r}；已注册：{'、'.join(topology_names())}"
        )
    return solver


@dataclass
class GroupPlan:
    label: str
    template: str
    place: str
    fragment: Fragment
    zone: list[float] | None = None
    #: ``place`` 是用户显式写的（True）还是模板默认值（False）。
    #: 容器只尊重**显式**的方位；模板默认值只是兜底，不能当成设计意图。
    place_explicit: bool = False
    #: 级联对齐：参照的已放置组 label（空 = 不参与级联对齐）。相当于「把这个组
    #: 放到参照组右侧，并与参照组等高」——多级运放级联时让信号通路成为一条直线。
    align_to: str = ""
    #: 级联对齐基准：``amp``（运放本体同高，默认）或 ``ports``（共享信号网的
    #: 端口同高）。只有写了 ``align_to`` 才生效。
    align: str = ""
    #: 多排并排级联链时的行号（0 = 顶排，1 = 第二排…；未参与级联链为 None）。
    chain_row: int | None = None
    #: 可选单排最大级数（0 = 自动按分区宽度决定）。
    chain_max_per_row: int = 0
    #: 显式锁定轴向（"x"/"y"）：容器定向时不旋转 90° 破坏用户显式指定的排布方向。
    locked_axis: str = ""

    @property
    def comps(self) -> list[Any]:
        return self.fragment.comps

    @property
    def entries(self) -> list[dict[str, Any]]:
        return self.fragment.entries

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return self.fragment.bbox

    @property
    def ports(self) -> dict[str, list[tuple[float, float]]]:
        """该组对外的接口引脚：net -> [(x, y)]，随 translate 一起更新。"""
        return self.fragment.anchors

    @property
    def width(self) -> float:
        return self.fragment.width

    @property
    def height(self) -> float:
        return self.fragment.height

    @property
    def center(self) -> tuple[float, float]:
        return self.fragment.center

    def translate(self, dx: float, dy: float) -> None:
        self.fragment.translate(dx, dy)

    def to_dict(self) -> dict[str, Any]:
        out = {
            "label": self.label,
            "template": self.template,
            "place": self.place,
            "align_to": self.align_to,
            "align": self.align,
            "bbox": [round(v, 2) for v in self.bbox],
            "ports": {net: len(pins) for net, pins in sorted(self.ports.items())},
            "slots": self.entries,
        }
        if self.chain_row is not None:
            out["chain_row"] = self.chain_row
        return out


def _slot_order(tpl: Template) -> tuple[Slot, ...]:
    """兼容旧调用：等价于 ``Template.placement_order()``。"""
    return tpl.placement_order()


def _probe_xy(slot: Slot, ref_comp) -> tuple[float, float]:
    """相对定位槽位在"还没定坐标"阶段的估计中心，只用于朝向打分。"""
    x0, y0, x1, y1 = abs_rect(ref_comp.bbox, ref_comp.x, ref_comp.y)
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    d = {"below": (0.0, -120.0), "above": (0.0, 120.0),
         "left": (-170.0, 0.0), "right": (170.0, 0.0)}[slot.side]
    return (cx + d[0] + (slot.offset if slot.side in ("below", "above") else 0.0),
            cy + d[1] + (slot.offset if slot.side in ("left", "right") else 0.0))


def _relative_xy(slot: Slot, comp, ref_comp,
                 align: tuple[str, float] | None = None) -> tuple[float, float]:
    """按参照器件的**实际包围盒**算相对坐标，间距自动跟随器件尺寸。

    这是复合布局的关键：上拉电阻、按键、电容的符号高度各不相同，
    写死绝对坐标必然重叠或拉出大缝；用尺寸推导就永远贴合。

    ``align`` = ``(net, 本器件该网引脚相对中心的偏移)``：并联支路只把中心对齐
    是不够的——按键符号 80 高、电容 60 高，中心齐了但引脚差 10 个单位，
    节点上就出现小台阶。给定 align 时改用**引脚对齐**，接头才是一条直线。
    """
    x0, y0, x1, y1 = abs_rect(ref_comp.bbox, ref_comp.x, ref_comp.y)
    ref_cx, ref_cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    w = comp.bbox[2] - comp.bbox[0]
    h = comp.bbox[3] - comp.bbox[1]
    gap = slot.gap
    if slot.side in ("below", "above"):
        cx = ref_cx + slot.offset
        if align is not None:
            ref_pin = align[2]          # 参照器件该网引脚（绝对坐标）
            own_off = align[1]          # 本器件该网引脚相对本体中心
            if ref_pin is not None:
                cx = ref_pin[0] - own_off[0]
        if slot.side == "below":
            return (cx, y0 - gap - h / 2.0)
        return (cx, y1 + gap + h / 2.0)

    cy = ref_cy + slot.offset
    if align is not None:
        ref_pin = align[2]
        own_off = align[1]
        if ref_pin is not None:
            cy = ref_pin[1] - own_off[1]
    if slot.side == "right":
        return (x1 + gap + w / 2.0, cy)
    return (x0 - gap - w / 2.0, cy)


def _align_for(slot: Slot, comp, ref_comp,
               pin_net: dict[tuple[str, str], str],
               pins_by_ref: dict[str, list[str]]) -> tuple:
    """为并联支路挑一个"节点网"做引脚对齐。

    只在两器件恰好共享**一个**带单脚的非 GND 网时对齐——那才是"同一个节点"。
    共享多个网（比如电源去耦排里每颗都接 +3V3/GND）时不做，否则会把
    同排电容按引脚高矮错开，反而更乱。
    """
    nets = _shared_signal_nets(comp.ref, ref_comp.ref, pin_net, pins_by_ref)
    if len(nets) != 1:
        return ()
    net = nets[0]
    own = _pin_offset_of_net(comp, comp.rotation, comp.mirror, net, pin_net)
    if own is None:
        return ()
    # _pin_offset_of_net 返回的是相对**包围盒中心**的偏移，而 ref_comp.x/y 是符号
    # 锚点；参照脚必须按「锚点 + 旋转后引脚偏移」直接算，否则不对称器件（如三脚
    # 电位器）会比实际引脚差半个包围盒。
    ref_offs = rotated_offsets(ref_comp.part, ref_comp.rotation, ref_comp.mirror)
    hits = [ref_offs[p.number] for p in ref_comp.part.pins
            if p.number in ref_offs
            and pin_net.get((ref_comp.ref, p.number)) == net]
    if len(hits) != 1:
        return ()
    ref_abs = (ref_comp.x + hits[0][0], ref_comp.y + hits[0][1])
    return ((net, own, ref_abs),)


def _pin_offset_of_net(comp, rot: float, mirror: bool, net: str,
                       pin_net: dict[tuple[str, str], str]) -> tuple[float, float] | None:
    """器件上某个网络的引脚相对本体中心的偏移；没有该网或用多脚时返回 None。"""
    offs = rotated_offsets(comp.part, rot, mirror)
    box = pin_bbox(comp.part, rot, mirror)
    cx = (box[0] + box[2]) / 2.0
    cy = (box[1] + box[3]) / 2.0
    hits = [(offs[p.number][0] - cx, offs[p.number][1] - cy)
            for p in comp.part.pins
            if p.number in offs and pin_net.get((comp.ref, p.number)) == net]
    if len(hits) != 1:
        return None
    return hits[0]


def _shared_signal_nets(comp_ref: str, ref_ref: str,
                        pin_net: dict[tuple[str, str], str],
                        pins_by_ref: dict[str, list[str]]) -> list[str]:
    """两个器件共享的信号网（排除 GND / 电源），用于并联支路的节点对齐。"""
    mine = {pin_net.get((comp_ref, n)) for n in pins_by_ref.get(comp_ref, [])}
    theirs = {pin_net.get((ref_ref, n)) for n in pins_by_ref.get(ref_ref, [])}
    common = {n for n in (mine & theirs) if n and _role_of(n) == "signal"}
    return sorted(common)


def _finalize(comps: list[Any], entries: list[dict[str, Any]],
              instances: list[tuple[Any, int, str]],
              pin_net: dict[tuple[str, str], str]) -> Fragment:
    """把已摆好坐标的 comps 收成一个 Fragment：包围盒 + 各网络的引脚锚点。

    包围盒必须把**符号锚点**一起包进来：排针的锚点落在引脚包围盒之外，
    而写入层按锚点判定器件归属，漏掉就会让拼装后的锚点被推出分区。
    """
    if not comps:
        raise TemplateError("布局结果为空：没有任何器件被摆放")
    xs0 = [c.x + c.bbox[0] for c in comps]
    ys0 = [c.y + c.bbox[1] for c in comps]
    xs1 = [c.x + c.bbox[2] for c in comps]
    ys1 = [c.y + c.bbox[3] for c in comps]
    xs0.append(min(c.x for c in comps))
    xs1.append(max(c.x for c in comps))
    ys0.append(min(c.y for c in comps))
    ys1.append(max(c.y for c in comps))
    bbox = (min(xs0), min(ys0), max(xs1), max(ys1))

    anchors: dict[str, list[tuple[float, float]]] = {}
    for comp in comps:
        offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
        for num, (ox, oy) in offs.items():
            net = pin_net.get((comp.ref, num))
            if net:
                anchors.setdefault(net, []).append(
                    (round(comp.x + ox, 2), round(comp.y + oy, 2))
                )
    return Fragment(comps=comps, bbox=bbox, anchors=anchors,
                    entries=entries, instances=instances, pin_net=dict(pin_net))


def _unique_pin_for_net(comp, offs: dict[str, tuple[float, float]], net: str,
                        pin_net: dict[tuple[str, str], str]) -> str | None:
    """器件上接在指定网络的**唯一**引脚号；没有或多脚同网时返回 None。"""
    hits = [num for num in offs if pin_net.get((comp.ref, num)) == net]
    return hits[0] if len(hits) == 1 else None


def _collinear_axis_offset(offs: dict[str, tuple[float, float]],
                           *, vertical: bool) -> float | None:
    """找共线两脚轴的偏移：竖件找相同 ox，横件找相同 oy。"""
    items = list(offs.values())
    for i, (x1, y1) in enumerate(items):
        for x2, y2 in items[i + 1:]:
            if vertical:
                if abs(x1 - x2) <= 1e-6 and abs(y1 - y2) > 1e-6:
                    return x1
            else:
                if abs(y1 - y2) <= 1e-6 and abs(x1 - x2) > 1e-6:
                    return y1
    return None


@register_topology("slots")
def _layout_slots(ctx: SolveContext) -> Fragment:
    """按槽位坐标 / 相对关系摆放（``topology="slots"``）。"""
    tpl = ctx.tpl
    by_ref = ctx.by_ref
    pin_net = ctx.pin_net
    pins_by_ref = ctx.pins_by_ref
    grouped = ctx.grouped

    instances: list[tuple[Slot, int, str]] = []
    for slot in tpl.placement_order():
        for idx, ref in enumerate(grouped.get(slot.name, [])):
            instances.append((slot, idx, ref))

    slot_refs: dict[str, list[str]] = {}
    placed_pins: dict[str, list[tuple[float, float]]] = {}
    entries: list[dict[str, Any]] = []

    for slot, idx, ref in instances:
        comp = by_ref[ref]
        aim = _aim_pins(slot, comp, pin_net)

        # 相对定位的槽位此刻还没有精确坐标，用参照器件中心沿方位外推一个探针点
        # ——aim 是主导项，同轴只是 tie-break。
        ref_comp = None
        if slot.relative:
            refs = slot_refs.get(slot.after) or []
            if not refs:
                raise TemplateError(
                    f"槽位 {slot.name} 参照的 {slot.after!r} 还没有器件可放"
                )
            ref_comp = by_ref[refs[min(idx, len(refs) - 1)]]
            probe = _probe_xy(slot, ref_comp)
        else:
            probe = slot.at(idx)

        rot, mirror = _pick_orientation(comp, slot, aim, probe, placed_pins, pin_net)
        comp.rotation, comp.mirror = rot, mirror
        comp.bbox = pin_bbox(comp.part, rot, mirror)

        if ref_comp is not None:
            xy = _relative_xy(slot, comp, ref_comp,
                              *_align_for(slot, comp, ref_comp, pin_net, pins_by_ref))
        else:
            xy = slot.at(idx)
        _set_center(comp, xy[0], xy[1])
        # 步进重复槽位（series_chain 等）按**实际引脚**做垂直/水平轴对齐，
        # 而不是按包围盒中心：三脚电位器的包围盒中心可能偏离端脚轴线半个符号宽
        # （3296W 的端脚在 x=0、滑臂在 x=-15 → 中心偏 -7.5），按中心对齐会让
        # 串联链在电位器处出现 7.5 的横向错位，相邻阻容就得绕弯。
        if ref_comp is None and slot.repeat:
            sx, sy = slot.step
            offs = rotated_offsets(comp.part, rot, mirror)
            prev_refs = slot_refs.get(slot.name) or []
            if abs(sx) <= 1e-6 and abs(sy) > 1e-6:
                # 竖直链：对齐 x
                aligned = False
                if idx > 0 and prev_refs:
                    prev = by_ref[prev_refs[-1]]
                    prev_offs = rotated_offsets(prev.part, prev.rotation, prev.mirror)
                    comp_nets = {pin_net.get((comp.ref, n), "") for n in offs}
                    prev_nets = {pin_net.get((prev.ref, n), "") for n in prev_offs}
                    shared = sorted(
                        (n for n in (comp_nets & prev_nets) if n),
                        key=lambda n: (0 if _role_of(n) == "signal" else 1, n),
                    )
                    for net in shared:
                        num = _unique_pin_for_net(comp, offs, net, pin_net)
                        pnum = _unique_pin_for_net(prev, prev_offs, net, pin_net)
                        if num is not None and pnum is not None:
                            comp.x = (prev.x + prev_offs[pnum][0]) - offs[num][0]
                            aligned = True
                            break
                if not aligned:
                    col_ox = _collinear_axis_offset(offs, vertical=True)
                    if col_ox is not None:
                        comp.x = xy[0] - col_ox
            elif abs(sy) <= 1e-6 and abs(sx) > 1e-6:
                # 水平链：对齐 y
                aligned = False
                if idx > 0 and prev_refs:
                    prev = by_ref[prev_refs[-1]]
                    prev_offs = rotated_offsets(prev.part, prev.rotation, prev.mirror)
                    comp_nets = {pin_net.get((comp.ref, n), "") for n in offs}
                    prev_nets = {pin_net.get((prev.ref, n), "") for n in prev_offs}
                    shared = sorted(n for n in (comp_nets & prev_nets)
                                    if n and _role_of(n) == "signal")
                    for net in shared:
                        num = _unique_pin_for_net(comp, offs, net, pin_net)
                        pnum = _unique_pin_for_net(prev, prev_offs, net, pin_net)
                        if num is not None and pnum is not None:
                            comp.y = (prev.y + prev_offs[pnum][1]) - offs[num][1]
                            aligned = True
                            break
                if not aligned:
                    col_oy = _collinear_axis_offset(offs, vertical=False)
                    if col_oy is not None:
                        comp.y = xy[1] - col_oy
        _record_pins(comp, rot, mirror, ref, pin_net, placed_pins)
        slot_refs.setdefault(slot.name, []).append(ref)
        entries.append({
            "slot": slot.name, "index": idx, "ref": ref,
            "x": round(comp.x, 2), "y": round(comp.y, 2),
            "rotation": rot, "mirror": mirror,
        })

    comps = [by_ref[ref] for _slot, _idx, ref in instances]
    return _finalize(comps, entries, instances, pin_net)


def _pick_orientation(comp, slot: Slot, aim: dict[str, str],
                      probe: tuple[float, float],
                      placed_pins: dict[str, list[tuple[float, float]]],
                      pin_net: dict[tuple[str, str], str],
                      extra=None) -> tuple[float, bool]:
    """枚举朝向取最优。``extra(rot, mirror) -> float`` 用于叠加额外偏好。"""
    best: tuple[Any, float, bool] | None = None
    for rot, mirror in _orientation_candidates(comp, slot):
        score = _score_orientation(comp, rot, mirror, probe, aim, placed_pins, pin_net)
        bonus = extra(rot, mirror) if extra else 0.0
        # tie-break 也要显式：先不镜像（镜像会让符号文字翻转，同排器件看起来不一致），
        # 再取模板列出的首选朝向。距离取整到 0.1，避免浮点噪声决定朝向。
        key = (round(score[0] + bonus, 3), score[1], round(-score[2], 1),
               0 if mirror else 1,
               1 if (slot.rot and abs(rot - slot.rot[0]) < 1e-6) else 0)
        if best is None or key > best[0]:
            best = (key, rot, mirror)
    assert best is not None
    _key, rot, mirror = best
    return rot, mirror


def _set_center(comp, cx: float, cy: float) -> None:
    """把器件本体中心放到 (cx, cy)。"""
    x0, y0, x1, y1 = comp.bbox
    comp.x = cx - (x0 + x1) / 2.0
    comp.y = cy - (y0 + y1) / 2.0


def _record_pins(comp, rot: float, mirror: bool, ref: str,
                 pin_net: dict[tuple[str, str], str],
                 sink: dict[str, list[tuple[float, float]]]) -> None:
    for num, (ox, oy) in rotated_offsets(comp.part, rot, mirror).items():
        net = pin_net.get((ref, num))
        if net:
            sink.setdefault(net, []).append((comp.x + ox, comp.y + oy))


# ---------------------------------------------------------------------------
# 串并联复合布局（topology="series_parallel"）
# ---------------------------------------------------------------------------

@dataclass
class _SpNode:
    """串并联树的摆放结果：包围盒 + 入口引脚 + 出口引脚 + 出口网络。

    ``head_box`` 是**链首器件（主干第一个 element）的本体矩形**。
    分路器件要贴在这个本体边缘上，而不是贴整段子树的包围盒：
    子树包围盒已经把分路件自己算进去了，拿它当基准会让两侧间隙互相挤压。
    """
    bbox: tuple[float, float, float, float]
    in_xy: tuple[float, float]
    out_xy: tuple[float, float]
    exit_net: str
    head_box: tuple[float, float, float, float] | None = None

    @property
    def along(self) -> tuple[float, float, float, float]:
        """分路件的贴靠基准：链首器件本体，缺失时退回整段包围盒。"""
        return self.head_box or self.bbox


def _infer_signal_endpoints(comps: list[Any],
                            pin_net: dict[tuple[str, str], str]
                            ) -> tuple[str, str] | None:
    """给**没有电源网**的两端口网络推断 (源端, 汇端)。

    典型场景是晶振 Pi 网络：组内只有 GND 和两个信号网。
    常规惯例（"非 GND 电源网 → GND"）必然失败，因为根本没有电源网。

    判据是纯图论的：汇端取 GND；源端取"排除 GND 后、连接数最多且在排序上最靠前"
    的那个网。Pi 网络里两个信号网是对称的——选哪个当源端只决定左右镜像，
    电气上完全等价（两颗负载电容通常同值）。

    必须**确定性**：用排序而不是遍历顺序，否则同一份工程两次跑出镜像布局。
    """
    ends: list[tuple[str, ...]] = []
    for comp in comps:
        # 只看真正接入电路的脚：多脚但只接两脚的器件（4 脚轻触开关）也按两脚件
        pins = terminal_pins(comp, pin_net)
        if len(pins) != 2:
            return None
        a = pin_net.get((comp.ref, pins[0]))
        b = pin_net.get((comp.ref, pins[1]))
        if not a or not b or a == b:
            return None
        ends.append((a, b))

    all_nets = {n for pair in ends for n in pair}
    gnd = sorted(n for n in all_nets if _role_of(n) == "gnd")
    if not gnd:
        return None
    sink = gnd[0]

    degree: dict[str, int] = {}
    for pair in ends:
        for n in pair:
            degree[n] = degree.get(n, 0) + 1
    candidates = sorted(
        (n for n in all_nets if n != sink and _role_of(n) != "power"),
        key=lambda n: (-degree[n], n),
    )
    if not candidates:
        return None
    return candidates[0], sink


def _auto_assign(tpl: "Template", by_ref: dict[str, Any],
                 pin_net: dict[tuple[str, str], str],
                 ) -> list[tuple["Slot", int, str]]:
    """没有 slots 分配时，按 ``Slot.role`` 把器件自动认领到槽位。

    判据只看网络角色，不看位号前缀（``Y``/``C`` 这类命名习惯因工程而异）：

    * ``series`` —— 两端都不接 GND / 电源，串在通路里（晶振本体）
    * ``shunt``  —— 恰好一端接 GND，是分路到地的元件（负载电容）

    认领结果按位号排序，保证可复现。
    """
    role_slots = [s for s in tpl.slots if s.role]
    generic = [s for s in tpl.slots if not s.role]

    def nets_of(ref: str) -> list[str]:
        return [pin_net[(ref, p.number)] for p in by_ref[ref].part.pins
                if (ref, p.number) in pin_net]

    def role_of(ref: str) -> str:
        nets = nets_of(ref)
        if not nets:
            return ""
        has_gnd = any(_role_of(n) == "gnd" for n in nets)
        has_power = any(_role_of(n) == "power" for n in nets)
        if has_gnd:
            return "shunt"
        if has_power:
            return ""            # 接电源的既不是串联主干也不是分路
        return "series" if len(nets) == len(set(nets)) else ""

    instances: list[tuple[Slot, int, str]] = []
    counters: dict[str, int] = {}
    unclaimed: list[str] = []
    for ref in sorted(by_ref):
        role = role_of(ref)
        slot = next((s for s in role_slots if s.role == role
                     and (s.repeat or counters.get(s.name, 0) == 0)), None)
        if slot is None:
            unclaimed.append(ref)
            continue
        idx = counters.get(slot.name, 0)
        counters[slot.name] = idx + 1
        instances.append((slot, idx, ref))

    if unclaimed:
        if not generic:
            raise TemplateError(
                f"模板 {tpl.name} 没有可认领 {'、'.join(unclaimed)} 的槽位；"
                f"可用角色：{'、'.join(sorted({s.role for s in role_slots})) or '无'}。"
                "请在 layout_groups 里显式给 slots 分配"
            )
        slot = generic[0]
        for ref in unclaimed:
            idx = counters.get(slot.name, 0)
            counters[slot.name] = idx + 1
            instances.append((slot, idx, ref))
    return instances


def merge_net_sources(groups: dict[str, list[tuple[str, str]]],
                      declared: dict[str, list[str]],
                      ) -> dict[str, list[str]]:
    """合并「工程全量连通组」与「spec 声明的 nets」。

    两者经常描述**同一组引脚**：工程里没网名的连通组是 ``unnamed#0``，
    spec 里给它起了名 ``OSC_IN``。若简单地 ``dict.update`` 合并，两份会同时存在，
    而 ``twoterm._pin_nets`` 用 ``next(...)`` 取**第一个**匹配 —— dict 顺序决定结果，
    于是 `build_topology(source="OSC_IN")` 会因为引脚被判到 `unnamed#0` 而失败。

    **判据是"共享引脚"而不是"引脚集完全相同"。**
    电气上一个引脚只属于一个网络，所以两边只要有交集就必然是同一网。
    早先只比完全同集，遇到"spec 声明的网比图上连通组多出芯片脚"就失效：

    * 图上 ``unnamed#10`` = [R38.2, X4.3]
    * spec ``OSC_OUT``   = [R38.2, X4.3, U1.6]   ← 多了芯片脚

    两者不同集，于是并存；``_pin_net_map`` 里后写者覆盖，子块内看到的网名仍是
    ``unnamed#10``，容器就认不出这组接了芯片的 OSC_OUT，把它当成"只接电源"处理。

    规则：**spec 声明的网名优先**，重合的连通组把引脚并入声明名（取并集）；
    与任何声明网都不相交的连通组原样保留（那是 spec 没提到的、图页上已有的连接）。
    """
    out: dict[str, list[str]] = {}
    for name, pins in (declared or {}).items():
        out[str(name)] = [str(p) for p in pins]

    def absorb(name: str, extra: list[str]) -> None:
        have = dict.fromkeys(out[name])
        for p in extra:
            have.setdefault(p, None)
        out[name] = list(have)

    # ① 声明网之间也可能重叠（spec 写得不够干净）：按出现顺序归并，保留先出现的名
    names = list(out)
    for i, later in enumerate(names):
        for earlier in names[:i]:
            if earlier not in out or later not in out:
                continue
            if set(out[earlier]) & set(out[later]):
                absorb(earlier, out.pop(later))

    # ② 图上的连通组：与哪个声明网共享引脚就并进它，否则原样保留
    for ident in sorted(groups or {}):
        norm = [f"{ref}.{num}" for ref, num in groups[ident]]
        host = next((n for n in out if set(out[n]) & set(norm)), None)
        if host is not None:
            absorb(host, norm)
        else:
            out.setdefault(ident, norm)
    return out


@register_topology("series_parallel")
def _layout_series_parallel(ctx: SolveContext) -> Fragment:
    """由网表推串并联树，然后按**引脚级对齐**摆放。

    为什么必须引脚级对齐：串并联的本体就是"谁的哪个脚接谁的哪个脚"。
    按包围盒对齐时，R 的 out 脚和 SW 的 in 脚会差几个单位（符号高度不同、
    本体中心不在引脚中点），中间就得补一小段台阶线，读图时看不出这是同一个节点。
    按引脚对齐后，串联链是一条直线，并联各支路的上端精确同高。

    拓扑从网表推导（``twoterm.build_topology``），不由 AI 指定——AI 已经在
    ``nets`` 里声明了谁和谁相连，再让它说一遍"这是串联"既冗余又容易不一致。
    """
    from .twoterm import build_topology

    tpl = ctx.tpl
    by_ref = ctx.by_ref
    # 网络表来源：工程全量连通组（含无名网络）+ spec 声明的 nets。
    # 同名/同集必须去重——详见 merge_net_sources 的说明。
    nets = merge_net_sources(ctx.net_groups or {}, ctx.nets)
    pin_net = _pin_net_map(nets)

    instances: list[tuple[Slot, int, str]] = []
    for slot in tpl.placement_order():
        for idx, ref in enumerate(ctx.grouped.get(slot.name, [])):
            instances.append((slot, idx, ref))
    if not instances:
        # requires_slots=False 的模板（如晶振）不给 slots：按 Slot.role 自动认领。
        # 用合并后的 pin_net（不是 ctx.pin_net）——无名网络也得看得见，
        # 否则真实电路里没起名的连接一律认不出来。
        instances = _auto_assign(tpl, by_ref, pin_net)
    slot_for: dict[str, Slot] = {ref: slot for slot, _idx, ref in instances}

    comps = [by_ref[ref] for _slot, _idx, ref in instances]
    if len(comps) < 1:
        raise TemplateError(
            f"模板 {tpl.name} 用 series_parallel 布局，至少需要 1 个器件，当前 0 个"
        )
    # 两端口判据：电气上只接在 2 个网上（允许 4 脚轻触开关这类多脚但只有两端
    # 接网的器件；四脚无源晶振有 2 电极 + 2 外壳地 = 3 网，仍会被拒绝，它另有模板）。
    odd = [c.ref for c in comps if _pin_nets(c, nets) is None]
    if odd:
        raise TemplateError(
            "series_parallel 布局只接受两脚器件（电气上只接在 2 个网上的两端口器件；"
            "四脚开关若只接 NRST/GND 也算）；"
            f"以下器件不是两端口：{'、'.join(odd)}"
        )

    # 模板可以显式指定源/汇；没给就按惯例推断（非 GND 电源网 → GND）。
    # 两者都失败时再走"信号链端点推断"：晶振这类 Pi 网络组内**没有电源网**，
    # 而且真实电路的网常常根本没有名字，写死 OSC_IN 之类的网名不可行。
    term, source, sink_net = build_topology(
        comps, nets, source=str(tpl.source or ""), sink=str(tpl.sink or "")
    )
    if term is None and not tpl.source:
        inferred = _infer_signal_endpoints(comps, pin_net)
        if inferred is not None:
            term, source, sink_net = build_topology(
                comps, nets, source=inferred[0], sink=inferred[1]
            )
    if term is None:
        hint = ""
        if not tpl.source:
            hint = ("；这组器件里既没有可当源端的电源网，也没能推断出信号链端点，"
                    "请给模板显式指定 source/sink")
        raise TemplateError(
            f"模板 {tpl.name}：{'、'.join(c.ref for c in comps)} 这组器件"
            "无法约成单一的两端串并联网络。请改用 topology=\"slots\"，"
            "或在 nets 里补齐连接（串并联要求每个器件两端都接网，且整体从源端到汇端连通）"
            + hint
        )

    # 每个元件记下它在树里的上下游网：朝向要"入口朝上游、出口朝下游"
    ends: dict[str, tuple[str, str]] = {}

    def walk(node, entry_net: str) -> None:
        """按拓扑流向下发入口网，不信任 element 自身记录的 in/out 方向。

        ``build_topology`` 里的 in_net/out_net 取自符号引脚书写顺序，
        SW1 这类符号 pin2 写在前面，就会被记成 GND→NRST。方向反了以后
        "把 GND 脚放到 NRST 位置"——器件会整个翻过来叠在一起。
        """
        if node.kind == "element":
            ends[node.ref] = (entry_net, _other_net(node.ref, entry_net, pin_net))
            return
        if node.kind == "series":
            cur = entry_net
            remaining = list(node.children)
            cur = entry_net
            while remaining:
                # 与 place 用同一套贪心顺序：children 的原始顺序不可信
                # （element 的 in/out 方向取自符号引脚书写顺序，可能是反的）。
                idx = next((i for i, ch in enumerate(remaining)
                            if _node_touches_net(ch, cur)), None)
                if idx is None:
                    raise TemplateError(
                        f"串联链接不上：没有下一级接在 {cur!r}；"
                        f"剩余 {'、'.join(_node_refs(ch) for ch in remaining)}"
                    )
                ch = remaining.pop(idx)
                walk(ch, cur)
                cur = (ends.get(ch.ref, ("", ""))[1] if ch.kind == "element"
                       else _sp_exit(ch, ends))
            return
        for ch in node.children:
            walk(ch, entry_net)

    def _sp_exit(node, ends_map: dict[str, tuple[str, str]]) -> str:
        if node.kind == "element":
            return ends_map.get(node.ref, ("", ""))[1]
        if node.kind == "series":
            return _sp_exit(node.children[-1], ends_map)
        return _sp_exit(node.children[0], ends_map)

    walk(term, source)
    for ref in ends:
        if not ends[ref][0] or not ends[ref][1]:
            comp = by_ref[ref]
            raise TemplateError(
                f"{comp.ref} 两端没有都接上网（{ends[ref][0] or '?'} → {ends[ref][1] or '?'}），"
                "无法参与串并联布局"
            )

    down = (0.0, -1.0) if tpl.axis == "y" else (1.0, 0.0)     # 下游方向
    up = (0.0, 1.0) if tpl.axis == "y" else (-1.0, 0.0)

    # ---- 1) 朝向：aim 优先，其次入口/出口朝上下游
    for comp in comps:
        slot = slot_for[comp.ref]
        aim = _aim_pins(slot, comp, pin_net)
        in_net, out_net = ends.get(comp.ref, ("", ""))

        def extra(rot: float, mirror: bool, comp=comp,
                  in_net=in_net, out_net=out_net) -> float:
            exits = _exits(comp, rot, mirror, pin_net)
            bonus = 0.0
            for num, direction in exits.items():
                net = pin_net.get((comp.ref, num))
                if net and net == in_net and in_net != out_net:
                    bonus += W_FLOW if direction == up else 0.0
                elif net and net == out_net and in_net != out_net:
                    bonus += W_FLOW if direction == down else 0.0
            return bonus

        rot, mirror = _pick_orientation(comp, slot, aim, (0.0, 0.0), {}, pin_net, extra)
        comp.rotation, comp.mirror = rot, mirror
        comp.bbox = pin_bbox(comp.part, rot, mirror)

    # ---- 2) 摆放：递归，把每个节点的入口引脚对到给定的锚点
    def pin_abs(comp, net: str) -> tuple[float, float] | None:
        offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
        for pin in comp.part.pins:
            if pin_net.get((comp.ref, pin.number)) == net and pin.number in offs:
                ox, oy = offs[pin.number]
                return (comp.x + ox, comp.y + oy)
        return None

    def place_shunt(node, at: tuple[float, float], node_net: str,
                    side: float, along: tuple[float, float, float, float] | None = None,
                    ) -> _SpNode:
        """把分路器件挂到 ``at`` 节点旁：非 GND 脚与节点**同高**并横向错开。

        横向错开而不是同 x：同 x 会和上游器件叠在一起。

        ⚠️ 偏移要**从上游器件的本体边缘算起**，不能从引脚算。
        引脚到本体边缘有一段内缩（晶振符号是 10 单位），两侧内缩一样时，
        从引脚偏移会让左右两侧的视觉间隙差出一个内缩量（实测 18 vs 8），
        看起来一边挨着、一边空着。给了 ``along``（上游本体矩形）就按边缘算，
        两侧间隙精确相等。
        """
        comp = by_ref[node.ref]
        own_in, own_out = ends[comp.ref]
        offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
        # 该器件接在节点上的那个脚（非 GND 侧）
        attach_pin = next((offs[p.number] for p in comp.part.pins
                           if p.number in offs
                           and pin_net.get((comp.ref, p.number)) == node_net), None)
        if attach_pin is None:
            raise TemplateError(
                f"{comp.ref} 上没有网络 {node_net!r} 的引脚，无法挂到该节点"
            )
        half_x = (comp.bbox[2] - comp.bbox[0]) / 2.0
        half_y = (comp.bbox[3] - comp.bbox[1]) / 2.0
        cx, cy = at
        # 挂点在上游本体的哪一侧，就往外挂哪一侧。
        # 依赖这个判断而不是"左右交替"：Pi 网络里 C1 接入口脚（本体左侧）、
        # C2 接出口脚（本体右侧），交替会把两颗电容叠到同一侧。
        if along is not None:
            if tpl.axis == "y":
                side = -1.0 if at[0] < (along[0] + along[2]) / 2.0 else 1.0
            else:
                side = -1.0 if at[1] < (along[1] + along[3]) / 2.0 else 1.0
        if tpl.axis == "y":
            if along is not None:
                edge = along[2] if side > 0 else along[0]
                cx = edge + side * (tpl.branch_gap + half_x)
            else:
                cx = at[0] + side * tpl.branch_gap
        else:
            if along is not None:
                edge = along[3] if side > 0 else along[1]
                cy = edge + side * (tpl.branch_gap + half_y)
            else:
                cy = at[1] + side * tpl.branch_gap
        comp.x = cx - attach_pin[0]
        comp.y = cy - attach_pin[1]
        box = abs_rect(comp.bbox, comp.x, comp.y)
        out = next(((comp.x + ox, comp.y + oy)
                    for p in comp.part.pins
                    for ox, oy in [offs.get(p.number, (None, None))]
                    if ox is not None and pin_net.get((comp.ref, p.number)) == own_out),
                   at)
        return _SpNode(box, at, out, own_out)

    def place(node, anchor: tuple[float, float], entry_net: str) -> _SpNode:
        if node.kind == "element":
            comp = by_ref[node.ref]
            own_in, own_out = ends[comp.ref]
            offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
            entry = next((offs[p.number] for p in comp.part.pins
                          if p.number in offs and pin_net.get((comp.ref, p.number)) == entry_net),
                         None)
            if entry is None:
                raise TemplateError(
                    f"{comp.ref} 上没有网络 {entry_net!r} 的引脚，无法作为串联入口"
                )
            comp.x = anchor[0] - entry[0]
            comp.y = anchor[1] - entry[1]
            box = abs_rect(comp.bbox, comp.x, comp.y)
            out = next(((comp.x + ox, comp.y + oy)
                        for p in comp.part.pins
                        for ox, oy in [offs.get(p.number, (None, None))]
                        if ox is not None and pin_net.get((comp.ref, p.number)) == own_out),
                       anchor)
            return _SpNode(box, anchor, out, own_out, head_box=box)

        if node.kind == "series":
            cur = anchor
            cur_net = entry_net
            boxes = []
            last: _SpNode | None = None
            # 分路器件的挂点：**当前节点的真实坐标**，不是推进后的入口。
            # cur 已经按 pin_gap 让出一段距离给下一级，直接拿它当挂点会让
            # 分路件的引脚比节点低一整个 pin_gap——正是要修的高低不齐。
            node_xy = anchor
            remaining = list(node.children)
            shunt_side = 1.0
            while remaining:
                # **不能信 children 的顺序**：build_topology 的 _normalize 只看
                # element 自带的 in/out，而那个方向取自符号引脚书写顺序，
                # 可能是反的（复位电路的 SW1 就踩过）。这里按"谁的端点接着
                # cur_net"贪心挑，顺序错了也能自己找回来。
                idx = next((i for i, ch in enumerate(remaining)
                            if _node_touches_net(ch, cur_net)), None)
                if idx is None:
                    raise TemplateError(
                        f"串联链接不上：找不连接到网络 {cur_net!r} 的下一级；"
                        f"剩余 {'、'.join(_node_refs(ch) for ch in remaining)}"
                    )
                child = remaining.pop(idx)

                if tpl.shunt_attach and _is_shunt_node(child, sink_net):
                    # 分路器件挂到**当前节点**旁，不推进主轴。
                    # Pi 网络的 C2 就属于这种：它挂在出口节点 OSC_OUT 上，
                    # 不是"串联链的下一级"。按串联堆下去会让 C2.1 比 Y.2 低一整个
                    # pin_gap，两个接口点高低不齐，接芯片时导线要连拐三个弯。
                    sub = place_shunt(child, node_xy, cur_net, shunt_side,
                                      last.along if last is not None else None)
                    boxes.append(sub.bbox)
                    shunt_side = -shunt_side
                    continue

                sub = place(child, cur, cur_net)
                boxes.append(sub.bbox)
                last = sub
                node_xy = sub.out_xy
                cur_net = sub.exit_net
                if tpl.axis == "y":
                    cur = (sub.out_xy[0], sub.out_xy[1] - tpl.pin_gap)
                else:
                    cur = (sub.out_xy[0] + tpl.pin_gap, sub.out_xy[1])
            assert last is not None
            return _SpNode(_merge(boxes), anchor, cur, cur_net,
                           head_box=(last.head_box or boxes[0]))

        # parallel：各支路入端必须在**同一条线上**（共同节点）
        #
        # 分路子节点（一端接 GND）不能一概按普通支路横向排开：
        #   * Pi 网络的 C1 挂在入口节点、C2 挂在出口节点，它俩要贴在**主干本体**
        #     左右两侧对称（按普通排法会一个贴上游、一个贴晶振，间隙差一个内缩量）；
        #   * 复位电路是 parallel(C, SW) —— 两条支路**都是**分路件，没有主干，
        #     这时仍按普通支路排开（沿垂直轴并排）。
        shunt_children = [ch for ch in node.children
                          if tpl.shunt_attach and _is_shunt_node(ch, sink_net)]
        trunk_children = [ch for ch in node.children if ch not in shunt_children]
        if not trunk_children:
            # 没有主干：退回普通排开
            shunt_children, trunk_children = [], list(node.children)

        boxes = []
        cursor = anchor[0] if tpl.axis == "y" else anchor[1]
        first: _SpNode | None = None
        for child in trunk_children:
            pos = (cursor, anchor[1]) if tpl.axis == "y" else (anchor[0], cursor)
            sub = place(child, pos, entry_net)
            boxes.append(sub.bbox)
            if first is None:
                first = sub
            if tpl.axis == "y":
                cursor = max(cursor, sub.bbox[2]) + tpl.branch_gap
            else:
                cursor = min(cursor, sub.bbox[1]) - tpl.branch_gap

        if shunt_children:
            base = first.along if first is not None else None
            if base is not None:
                center_x = (base[0] + base[2]) / 2.0
                for child in shunt_children:
                    # 挂点取该子节点接的那个网络在主干上的引脚位置；
                    # 取不到就用主干中心（左右各一半）。
                    at = anchor
                    side = 1.0
                    if tpl.axis == "y":
                        side = -1.0 if at[0] < center_x else 1.0
                    sub = place_shunt(child, at, entry_net, side, base)
                    boxes.append(sub.bbox)
                    if first is None:
                        first = sub

        assert first is not None
        # 并联块的出口是各支路汇合的下游节点，取第一条支路的出口作为代表
        return _SpNode(_merge(boxes), anchor, first.out_xy, first.exit_net,
                       head_box=first.along)

    root = place(term, (0.0, 0.0), source)

    # 平移到组内局部原点附近，交给组间拼装统一搬
    dx, dy = -root.bbox[0], -root.bbox[1]
    for comp in comps:
        comp.x += dx
        comp.y += dy

    entries: list[dict[str, Any]] = []
    for slot, idx, ref in instances:
        comp = by_ref[ref]
        entries.append({
            "slot": slot.name, "index": idx, "ref": ref,
            "x": round(comp.x, 2), "y": round(comp.y, 2),
            "rotation": comp.rotation, "mirror": comp.mirror,
        })
    return _finalize(comps, entries, instances, pin_net)


def _node_refs(node) -> str:
    """节点里包含的位号，用于报错信息。"""
    if node.kind == "element":
        return node.ref
    return "/".join(_node_refs(ch) for ch in node.children)


def _node_touches_net(node, net: str) -> bool:
    """该子树里是否有器件接在 ``net`` 上。

    用 element 自带的 ``in_net`` / ``out_net``（``build_topology`` 填的）判断：
    **方向**不可信，但**两端网名**是准的，足以用来排串联顺序。
    判断放宽到"子树里任意一处接上 net"就够——串联链接下去时，
    外层只需要挑对"下一级是哪个子树"，子树内部会用同样的规则继续拆。
    """
    if not net:
        return False
    if node.kind == "element":
        return net in (node.in_net, node.out_net)
    return any(_node_touches_net(ch, net) for ch in node.children)


def _is_shunt_node(node, sink_net: str) -> bool:
    """该节点是不是「挂到地」的分路器件。

    判据：单个 element，且它有一端接在汇端（GND）上。
    """
    if node.kind != "element":
        return False
    return sink_net in (node.in_net, node.out_net)


def _other_net(ref: str, net: str, pin_net: dict[tuple[str, str], str]) -> str:
    """两脚件上「另一个脚」的网络。"""
    others = {n for (r, _p), n in pin_net.items() if r == ref and n != net}
    return next(iter(others)) if len(others) == 1 else ""


# ---------------------------------------------------------------------------
# 四臂桥（惠斯通 / 整流桥）
# ---------------------------------------------------------------------------

@dataclass
class BridgeShape:
    """四臂桥的拓扑角色，全部从网表推出。

    ``mid_a`` / ``mid_b`` 是两个中点（各连 3 个脚：两臂 + 横臂）；
    ``rail_up`` / ``rail_down`` 是上下两条供电轨（各连 2 个脚）。
    四个臂按「挂哪个中点 + 接哪条轨」分成 arm_a_up / arm_b_up / arm_a_down / arm_b_down。
    """

    mid_a: str
    mid_b: str
    rail_up: str
    rail_down: str
    cross: str
    arm_a_up: str
    arm_b_up: str
    arm_a_down: str
    arm_b_down: str

    def arms(self) -> list[str]:
        return [self.arm_a_up, self.arm_b_up, self.arm_a_down, self.arm_b_down]


def _net_of_pin(pin_net: dict[tuple[str, str], str], ref: str, num: str,
                groups: dict[str, list[tuple[str, str]]] | None) -> str:
    """引脚所属网络的**标识**。

    不能只认网名：图页上大量连通关系没有网名（新画的电路、复制过来的电路）。
    四臂桥的中点在真实工程里往往就是无名网络，要求必须先手工命名才能自动布局，
    是把工具的约束推给用户。所以无名组用 ``unnamed#k`` 这种合成标识代替，
    电气语义（谁和谁连在一起）才是识别的依据。
    """
    net = pin_net.get((ref, num)) or ""
    if net:
        return net
    if groups:
        for ident, pins in groups.items():
            if (ref, num) in pins:
                return ident
    return ""

def _detect_bridge(comps: list[Any],
                   pin_net: dict[tuple[str, str], str],
                   groups: dict[str, list[tuple[str, str]]] | None = None) -> BridgeShape:
    """从网表识别四臂桥，识别不了就明确报错说明缺什么。

    为什么必须单独识别：四臂桥是**不可串并联约简**的经典结构
    （两个基本环共享同一根横臂）。``twoterm.build_topology`` 对整流桥
    直接返回 None，对 H 桥虽然能约简但会画成两列、丢掉"中点交叉"这个惯例。
    所以判断依据不是"代数能否约简"，而是"这块电路属于哪种惯例画法"。

    ``groups`` 提供无名网络的引脚分组（``solve(ir).unnamed`` 整理成的
    ``ident -> [REF.PIN]``），让没有网名的电路也能被识别。
    """
    refs = sorted(c.ref for c in comps)
    if len(refs) != 5:
        raise TemplateError(
            f"四臂桥需要 5 个器件（4 个臂 + 1 个横臂），当前 {len(refs)} 个：{'、'.join(refs)}"
        )
    ends: dict[str, tuple[str, str]] = {}
    net_pins: dict[str, list[tuple[str, str]]] = {}
    odd: list[str] = []
    for comp in comps:
        nets = []
        for pin in comp.part.pins:
            net = _net_of_pin(pin_net, comp.ref, pin.number, groups)
            if not net:
                # 悬空脚忽略：多脚件只接两脚时按两脚件处理（4 脚轻触开关等）
                continue
            nets.append(net)
            net_pins.setdefault(net, []).append((comp.ref, pin.number))
        if len(nets) != 2:
            odd.append(f"{comp.ref}({len(nets)}脚)")
            continue
        if nets[0] == nets[1]:
            raise TemplateError(f"{comp.ref} 的两个脚被短接在同一个网上（{nets[0]}）")
        ends[comp.ref] = (nets[0], nets[1])
    if odd:
        raise TemplateError(
            "四臂桥的每个器件都必须是两脚件（接入电路的脚恰为 2 个；"
            "多脚件只接两脚时也算）；"
            f"以下器件脚数不为 2：{'、'.join(odd)}"
        )

    mids = sorted(n for n, ps in net_pins.items() if len(ps) == 3)
    if len(mids) != 2:
        detail = "、".join(f"{n}({len(net_pins[n])}脚)" for n in sorted(net_pins))
        raise TemplateError(
            "四臂桥要求恰好 2 个中点网络（各连 3 个脚：两个臂 + 横臂），"
            f"当前识别到 {len(mids)} 个。各网络脚数：{detail}"
        )
    mid_a, mid_b = mids

    cross = [r for r, (x, y) in ends.items() if {x, y} == {mid_a, mid_b}]
    if len(cross) != 1:
        raise TemplateError(
            f"四臂桥要求恰好 1 个横臂跨接两个中点 {mid_a}/{mid_b}，当前 {len(cross)} 个"
        )
    cross_ref = cross[0]

    rails = sorted(n for n, ps in net_pins.items() if len(ps) == 2 and n not in (mid_a, mid_b))
    if len(rails) != 2:
        raise TemplateError(
            "四臂桥要求恰好 2 条供电轨（各连 2 个臂的另一个脚），"
            f"当前识别到 {len(rails)} 个：{'、'.join(rails) or '无'}"
        )

    def arm_on(mid: str, rail: str) -> str | None:
        for ref, pair in ends.items():
            if ref == cross_ref:
                continue
            if mid in pair and rail in pair:
                return ref
        return None

    def pick_up_rail() -> tuple[str, str]:
        """哪条轨朝上：优先非 GND 的电源网，其次按名字排序取稳定的一个。"""
        ordered = sorted(rails, key=lambda n: (0 if _role_of(n) == "power" else
                                              1 if _role_of(n) != "gnd" else 2, n))
        return ordered[0], ordered[1]

    rail_up, rail_down = pick_up_rail()

    found = {}
    for side, mid in (("a", mid_a), ("b", mid_b)):
        up = arm_on(mid, rail_up)
        down = arm_on(mid, rail_down)
        if up is None or down is None:
            raise TemplateError(
                f"中点 {mid} 没有同时连到上轨 {rail_up} 和下轨 {rail_down}，四臂桥识别失败"
            )
        found[side] = (up, down)

    return BridgeShape(
        mid_a=mid_a, mid_b=mid_b, rail_up=rail_up, rail_down=rail_down,
        cross=cross_ref,
        arm_a_up=found["a"][0], arm_b_up=found["b"][0],
        arm_a_down=found["a"][1], arm_b_down=found["b"][1],
    )


def _pin_dir_of_net(comp, rot: float, mirror: bool, net: str,
                    pin_net: dict[tuple[str, str], str]) -> tuple[float, float] | None:
    """该器件在给定朝向下，接 ``net`` 那个脚的出线方向。"""
    exits = _exits(comp, rot, mirror, pin_net)
    for pin in comp.part.pins:
        if pin_net.get((comp.ref, pin.number)) == net:
            return exits.get(pin.number)
    return None


def _orient_toward(comp, net: str, want: tuple[float, float],
                   pin_net: dict[tuple[str, str], str],
                   rots: tuple[float, ...] = (0.0, 90.0, 180.0, 270.0)) -> tuple[float, bool]:
    """挑一个朝向，让接 ``net`` 的脚朝 ``want`` 方向出线。

    引脚朝哪边是**几何事实**（见 `geom.exit_dirs`），不是偏好。
    桥式的可读性全靠"中点那侧朝内、供电轨那侧朝外"，方向错了线就得绕。
    """
    best: tuple[tuple[int, int, float], float, bool] | None = None
    for rot in rots:
        for mirror in (False, True):
            got = _pin_dir_of_net(comp, rot, mirror, net, pin_net)
            if got is None:
                continue
            key = (0 if got == want else 1, 0 if not mirror else 1, rot)
            if best is None or key < best[0]:
                best = (key, rot, mirror)
    if best is None:
        raise TemplateError(f"{comp.ref} 上找不到接 {net} 的引脚，无法定朝向")
    if best[0][0] != 0:
        raise TemplateError(
            f"{comp.ref} 没有能朝 {want} 出线的朝向；该符号的引脚方向可能不支持四臂桥画法"
        )
    _key, rot, mirror = best
    return rot, mirror


def _pin_abs_of_net(comp, net: str, pin_net: dict[tuple[str, str], str]
                    ) -> tuple[float, float]:
    offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
    for pin in comp.part.pins:
        if pin_net.get((comp.ref, pin.number)) == net and pin.number in offs:
            ox, oy = offs[pin.number]
            return (comp.x + ox, comp.y + oy)
    raise TemplateError(f"{comp.ref} 上没有接 {net} 的引脚")


def _pin_span(comp, rot: float, mirror: bool,
              pins: list[str] | None = None) -> tuple[float, float]:
    """两脚件在两个轴上的引脚间距。

    ``pins`` 给定时只看这些脚（多脚件只接两脚时按两脚件处理，悬空脚不参与）。
    """
    offs = rotated_offsets(comp.part, rot, mirror)
    keys = list(pins) if pins is not None else list(offs)
    pts = [offs[k] for k in keys if k in offs]
    if len(pts) != 2:
        return (0.0, 0.0)
    (ax, ay), (bx, by) = pts
    return (abs(bx - ax), abs(by - ay))


@register_topology("bridge_4arm")
def _layout_bridge_4arm(ctx: SolveContext) -> Fragment:
    """四臂桥：两个中点左/右，两条轨上/下，横臂水平跨接中点。

    画成矩形（教科书惯例）：

    ::

        rail_up ┌───┬───────┬───┐
                │  arm_a_up  arm_b_up
                ├─ mid_a ── mid_b ─┤      ← cross 横臂
                │  arm_a_dn  arm_b_dn
        rail_dn └───┴───────┴───┘

    关键几何：
    * **横臂的引脚间距决定两列间距**——这样横臂两端正好落在两个中点上，
      不用额外的短接线；
    * 上下臂的中点脚**必须与横臂同高**（精确共线），否则中点节点出现台阶线；
    * 上下臂与横臂之间留 ``mid_offset`` 的竖直空间，避免本体相碰。
    """
    tpl = ctx.tpl
    by_ref = ctx.by_ref

    # 把「无名网络分组」并进有效引脚-网络映射，让下游所有按网络找引脚的
    # 辅助函数（朝向、引脚坐标）无需各自再判一次有没有网名。
    pin_net = dict(ctx.pin_net)
    for ident, pins in (ctx.net_groups or {}).items():
        for ref, num in pins:
            pin_net.setdefault((ref, num), ident)

    comps = [by_ref[r] for r in sorted(by_ref)]
    shape = _detect_bridge(comps, pin_net)
    cross_comp = by_ref[shape.cross]

    # ---- 1) 朝向：横臂水平，四臂竖直且中点脚朝内
    cross_rot, cross_mirror = _orient_toward(cross_comp, shape.mid_a, (-1.0, 0.0), pin_net)
    cross_span_x, _ = _pin_span(cross_comp, cross_rot, cross_mirror,
                                terminal_pins(cross_comp, pin_net))

    up_dir, down_dir = (0.0, 1.0), (0.0, -1.0)
    orients: dict[str, tuple[float, bool]] = {shape.cross: (cross_rot, cross_mirror)}
    for ref in shape.arms():
        comp = by_ref[ref]
        is_up = ref in (shape.arm_a_up, shape.arm_b_up)
        mid = shape.mid_a if ref in (shape.arm_a_up, shape.arm_a_down) else shape.mid_b
        # 上臂：中点脚朝下（朝中点）；下臂：中点脚朝上
        want = down_dir if is_up else up_dir
        orients[ref] = _orient_toward(comp, mid, want, pin_net)

    for ref, (rot, mirror) in orients.items():
        comp = by_ref[ref]
        comp.rotation, comp.mirror = rot, mirror
        comp.bbox = pin_bbox(comp.part, rot, mirror)

    # ---- 2) 列间距：默认**等于横臂的引脚间距**，这样横臂两端正好落在两个中点上，
    #      零短接线、引脚精确共线。column_gap 只能把它撑更宽（代价是横臂两端
    #      要补水平短接），不能压得比横臂还窄——那会让横臂伸进臂的本体里。
    col_gap = max(cross_span_x, tpl.column_gap)
    x_left, x_right = -col_gap / 2.0, col_gap / 2.0

    # ---- 3) 以「横臂中心在原点、中点连线 y=0」为基准摆位
    mid_offset = tpl.mid_offset
    _set_center(cross_comp, 0.0, 0.0)

    for ref, mid, is_up in (
        (shape.arm_a_up, shape.mid_a, True),
        (shape.arm_b_up, shape.mid_b, True),
        (shape.arm_a_down, shape.mid_a, False),
        (shape.arm_b_down, shape.mid_b, False),
    ):
        comp = by_ref[ref]
        col_x = x_left if mid == shape.mid_a else x_right
        target_y = mid_offset if is_up else -mid_offset
        offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
        mid_pin = next(offs[p.number] for p in comp.part.pins
                       if pin_net.get((comp.ref, p.number)) == mid and p.number in offs)
        comp.x = col_x - mid_pin[0]
        comp.y = target_y - mid_pin[1]

    # ---- 4) 平移到局部原点附近，交给组间拼装
    xs = [c.x + c.bbox[0] for c in comps] + [c.x for c in comps]
    ys = [c.y + c.bbox[1] for c in comps] + [c.y for c in comps]
    dx, dy = -min(xs), -min(ys)
    for comp in comps:
        comp.x += dx
        comp.y += dy

    role_of = {
        shape.cross: "cross",
        shape.arm_a_up: "arm_a_up", shape.arm_b_up: "arm_b_up",
        shape.arm_a_down: "arm_a_down", shape.arm_b_down: "arm_b_down",
    }
    entries = [{
        "slot": role_of[c.ref], "index": 0, "ref": c.ref,
        "x": round(c.x, 2), "y": round(c.y, 2),
        "rotation": c.rotation, "mirror": c.mirror,
    } for c in comps]
    instances = [(None, 0, c.ref) for c in comps]
    return _finalize(comps, entries, instances, pin_net)


def _orient_2pin_toward(comp: Any, pin_net: dict[tuple[str, str], str],
                        net_a: str, dir_a: tuple[float, float],
                        net_b: str, dir_b: tuple[float, float]) -> None:
    """把两脚器件旋转至使 ``net_a`` 引脚朝向 ``dir_a``、``net_b`` 引脚朝向 ``dir_b``。"""
    allowed = (90.0, 270.0) if abs(dir_a[1]) > 0.5 else (0.0, 180.0)
    best_rot = allowed[0]
    best_score = -1e9
    for rot in allowed:
        offs = rotated_offsets(comp.part, rot, False)
        score = 0.0
        for p in comp.part.pins:
            n = pin_net.get((comp.ref, p.number), "")
            ox, oy = offs.get(p.number, (0.0, 0.0))
            if n == net_a:
                score += ox * dir_a[0] + oy * dir_a[1]
            elif n == net_b:
                score += ox * dir_b[0] + oy * dir_b[1]
        if score > best_score:
            best_score = score
            best_rot = rot
    comp.rotation = best_rot
    comp.mirror = False
    comp.bbox = pin_bbox(comp.part, comp.rotation, False)


def _pin_offset_of_net(comp: Any, pin_net: dict[tuple[str, str], str],
                       target_net: str) -> tuple[float, float]:
    offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
    for p in comp.part.pins:
        if pin_net.get((comp.ref, p.number)) == target_net and p.number in offs:
            return offs[p.number]
    return next(iter(offs.values()))


@register_topology("diff_filter")
def _layout_diff_filter(ctx: SolveContext) -> Fragment:
    """差分双轨滤波/去耦网络（跨接并联件竖放 + 上下支路水平对齐两端）。

    典型拓扑（两种均自动识别，无需手写槽位）：
    1. ADC 差分基准滤波：``C1 || C2`` 跨接 ``(REFH, REFL)``，``C3`` 接 ``(REFH, GND)``，``C4`` 接 ``(REFL, GND)``；
    2. 差分 RC 输出滤波：``C28`` 跨接 ``(AIN+, AIN-)``，``R26`` 接 ``(OUTN, AIN+)``，``R27`` 接 ``(OUTP, AIN-)``。

    规范姿态：跨接件竖直并联在右侧，上下支路水平向左延伸并精确对齐跨接件上下引脚；
    外层容器按接芯片的接口网自动决定保持、旋转或水平镜像。
    """
    tpl = ctx.tpl
    nets = merge_net_sources(ctx.net_groups or {}, ctx.nets)
    pin_net = _pin_net_map(nets)
    comps = [ctx.by_ref[ref] for ref in sorted(ctx.by_ref)]
    if len(comps) < 3:
        raise TemplateError(
            f"模板 diff_filter 至少需要 3 个两脚器件（跨接件 + 上下两支路），当前 {len(comps)} 个"
        )
    two_nets: dict[str, tuple[str, str]] = {}
    for c in comps:
        pair = _pin_nets(c, nets)
        if pair is None:
            raise TemplateError(
                f"模板 diff_filter 只接受两脚无源器件，{c.ref} 不是两端口器件"
            )
        two_nets[c.ref] = pair

    # 1. 识别跨接对 (net_a, net_b)：两端均为非电源/非地网，且两端各有组内支路件相连
    bridge_buckets: dict[tuple[str, str], list[str]] = {}
    net_to_refs: dict[str, list[str]] = {}
    for c in comps:
        na, nb = two_nets[c.ref]
        net_to_refs.setdefault(na, []).append(c.ref)
        net_to_refs.setdefault(nb, []).append(c.ref)
        if _role_of(na) == "signal" and _role_of(nb) == "signal":
            key = (na, nb) if na <= nb else (nb, na)
            bridge_buckets.setdefault(key, []).append(c.ref)

    best_pair: tuple[str, str] | None = None
    best_rank: tuple[int, int, int, tuple[str, str]] | None = None
    for (na, nb), b_refs in sorted(bridge_buckets.items()):
        b_set = set(b_refs)
        rem_a = [r for r in net_to_refs.get(na, []) if r not in b_set]
        rem_b = [r for r in net_to_refs.get(nb, []) if r not in b_set]
        if not rem_a or not rem_b:
            continue
        rank = (1 if (rem_a and rem_b) else 0, len(b_refs), len(rem_a) + len(rem_b), (na, nb))
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best_pair = (na, nb)

    if best_pair is None:
        raise TemplateError(
            f"模板 diff_filter 未能在 {'、'.join(c.ref for c in comps)} 中找到"
            "跨接在两条信号轨之间且两端均有支路的差分滤波结构"
        )

    net_a, net_b = best_pair
    bridge_refs = sorted(bridge_buckets[best_pair])
    claimed = set(bridge_refs)

    def _trace_arm(start_net: str) -> list[tuple[str, str, str]]:
        """从跨接轨沿组内未认领两脚件追踪一条支路：[(ref, in_net, out_net), ...]。"""
        arm: list[tuple[str, str, str]] = []
        cur = start_net
        while True:
            cands = sorted(r for r in net_to_refs.get(cur, []) if r not in claimed)
            if not cands:
                break
            r = cands[0]
            na, nb = two_nets[r]
            nxt = nb if na == cur else na
            claimed.add(r)
            arm.append((r, cur, nxt))
            if _role_of(nxt) != "signal":
                break
            cur = nxt
        return arm

    arm_a = _trace_arm(net_a)
    arm_b = _trace_arm(net_b)
    leftover = [c.ref for c in comps if c.ref not in claimed]
    if leftover:
        raise TemplateError(
            f"模板 diff_filter 中存在未归入跨接或双轨支路的器件：{'、'.join(leftover)}"
        )

    # 2. 跨接并联件竖直摆放（net_a 在上、net_b 在下）
    b_comps = [ctx.by_ref[r] for r in bridge_refs]
    for c in b_comps:
        _orient_2pin_toward(c, pin_net, net_a, (0.0, 1.0), net_b, (0.0, -1.0))

    ref_top = _pin_offset_of_net(b_comps[0], pin_net, net_a)[1]
    ref_bot = _pin_offset_of_net(b_comps[0], pin_net, net_b)[1]
    y_top, y_bot = max(ref_top, ref_bot), min(ref_top, ref_bot)

    cur_x = 0.0
    for idx, c in enumerate(b_comps):
        if idx > 0:
            prev = b_comps[idx - 1]
            min_step = (prev.bbox[2] - prev.bbox[0]) / 2.0 + (c.bbox[2] - c.bbox[0]) / 2.0 + 8.0
            cur_x += max(tpl.branch_gap, min_step)
        off_a = _pin_offset_of_net(c, pin_net, net_a)
        c.x = cur_x - off_a[0]
        c.y = y_top - off_a[1]

    leftmost_bridge_pin_x = min(
        c.x + _pin_offset_of_net(c, pin_net, net_a)[0] for c in b_comps
    )
    arm_gap = max(float(tpl.pin_gap or 18.0), 14.0)

    # 3. 上下支路水平向左延伸，内端精确对齐 (leftmost_bridge_pin_x - arm_gap, y_top / y_bot)
    def _place_arm(arm: list[tuple[str, str, str]], rail_y: float) -> None:
        pin_x = leftmost_bridge_pin_x - arm_gap
        for ref, in_net, out_net in arm:
            c = ctx.by_ref[ref]
            _orient_2pin_toward(c, pin_net, in_net, (1.0, 0.0), out_net, (-1.0, 0.0))
            off_in = _pin_offset_of_net(c, pin_net, in_net)
            off_out = _pin_offset_of_net(c, pin_net, out_net)
            c.x = pin_x - off_in[0]
            c.y = rail_y - off_in[1]
            pin_x = (c.x + off_out[0]) - arm_gap

    _place_arm(arm_a, y_top)
    _place_arm(arm_b, y_bot)

    # 4. 平移至局部正坐标原点附近
    xs = [c.x + c.bbox[0] for c in comps] + [c.x for c in comps]
    ys = [c.y + c.bbox[1] for c in comps] + [c.y for c in comps]
    dx, dy = -min(xs), -min(ys)
    for c in comps:
        c.x += dx
        c.y += dy

    role_map: dict[str, str] = {}
    for r in bridge_refs:
        role_map[r] = "bridge"
    for r, _, _ in arm_a:
        role_map[r] = "arm_a"
    for r, _, _ in arm_b:
        role_map[r] = "arm_b"
    entries = [{
        "slot": role_map[c.ref], "index": 0, "ref": c.ref,
        "x": round(c.x, 2), "y": round(c.y, 2),
        "rotation": c.rotation, "mirror": c.mirror,
    } for c in comps]
    instances = [(None, 0, c.ref) for c in comps]
    return _finalize(comps, entries, instances, pin_net)


def _merge(boxes: list[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    xs0 = [b[0] for b in boxes]
    ys0 = [b[1] for b in boxes]
    xs1 = [b[2] for b in boxes]
    ys1 = [b[3] for b in boxes]
    return (min(xs0), min(ys0), max(xs1), max(ys1))


# ---------------------------------------------------------------------------
# 芯片容器：芯片居中，外围子块按信号脚所在侧自动分配
# ---------------------------------------------------------------------------

@dataclass
class _ChildSlot:
    """容器里一个子块的放置决策。"""

    plan: Any                       # GroupPlan
    side: str                       # left / right / above / below / keep
    must_close: bool = False        # 是否"必须贴近"，占内圈
    ring: int = 1
    target: float | None = None     # 主接口脚对齐的坐标（left/right 用 y，above/below 用 x）
    priority: int = 50              # 抢占顺序：大的先挑位置
    #: AI 显式锁定这一侧：不允许降级到别的侧。
    #: 子块对外只靠网名连接时，换侧不影响电气正确性，但会打乱读图顺序
    #: （例：USB 拓展坞 4 个等价输出口该排成一列，被挤到四侧就难读了）。
    strict: bool = False
    #: 芯片单端元件（只有一个脚接芯片）：**直接对齐到它自己那个芯片脚**，
    #: 不参与侧位竞争。这类元件"贴着自己那只脚"才有意义，
    #: 按侧位容量去挤会把它们推离对应的引脚。
    radial: bool = False


def _expand_each(children: list[Any]) -> list[Any]:
    """把带 ``each: true`` 的子块展开成"每个器件一个子块"。

    为什么需要：芯片周围常见**只用一个脚接芯片**的元件（BOOT/模式的上下拉电阻、
    偏置电容等）。它们各自贴着**自己那个芯片脚**放才对，排成一行反而拉长走线。

    展开后每个元件都是独立子块，于是容器的既有机制自动生效：
    `_chip_facing_pins` 找到它接的那个芯片脚 → 设成对齐目标；
    `_best_child_rotation` 把"接芯片的那只脚"转向芯片。

    写法：

    .. code-block:: json

        {"label": "引脚电阻", "template": "pin_branch", "place": "right",
         "each": true, "members": ["R17", "R18", "R19"]}

    等价于写三个独立子块，但不用重复三遍。
    """
    out: list[Any] = []
    for raw in children:
        if not isinstance(raw, dict) or not raw.get("each"):
            out.append(raw)
            continue
        raw_slots = raw.get("slots") or {}
        members = [str(m) for m in (raw.get("members") or [])]
        if not members:
            members = [str(k) for k in raw_slots]
        # 取一个槽位名（展开后每块只放一个器件，槽位名沿用原来的）
        slot_name = "cell"
        if raw_slots:
            first = next(iter(raw_slots.values()))
            slot_name = str(first[0] if isinstance(first, (list, tuple)) and first
                            else first or "cell")
        base_label = str(raw.get("label") or "").strip()
        for ref in members:
            item = {k: v for k, v in raw.items() if k not in ("each", "members", "slots")}
            item["label"] = f"{base_label} {ref}".strip() or ref
            item["members"] = [ref]
            item["slots"] = {ref: slot_name}
            # 标记为"径向单端元件"：容器会把它们直接对齐到各自的芯片脚
            item["radial"] = True
            out.append(item)
    return out


def _chip_facing_pins(plan, chip_pin_net: dict[str, str],
                      chip_pins: dict[str, tuple[float, float]]
                      ) -> list[tuple[str, float, float]]:
    """子块里**接到芯片**的信号脚：[(net, 芯片脚 x, 芯片脚 y)]。

    只看信号网。电源/GND 靠全局旗标并网，所有组都共享 —— 拿它判断"该放哪侧"
    会得出每组都在所有侧的荒谬结论。
    """
    out: list[tuple[str, float, float]] = []
    for net, pins in plan.ports.items():
        if _role_of(net) != "signal":
            continue
        for num, (cx, cy) in chip_pins.items():
            if chip_pin_net.get(num) == net:
                out.append((net, cx, cy))
    return out


#: 容器子块优先级默认值（按模板/角色推断）。数字越大越先挑位置。
CHILD_PRIORITY = {
    "crystal_2pin": 95,
    "osc_4pin_passive": 95,
    "osc_4pin_active": 95,
    "reset_block": 90,
    "ldo_3pin": 85,
    "decoupling_row": 80,
    "decoupling_fanout": 80,
    "led_branch": 50,
    "bridge_4arm": 40,
}
HEADER_PRIORITY = 30


def _child_priority(plan, explicit: int | None = None,
                    has_signal: bool | None = None) -> int:
    """子块的抢占优先级。

    组成：

    * 显式 ``priority`` 最高，直接返回；
    * 模板基础分（晶振/振荡器 95、复位 90、去耦 80、LED 50、电桥 40…）；
    * **接芯片信号 +30**：接了信号说明组和芯片有实际连线，理应优先占内圈；
      只接电源的组（LED、电桥）不该把它们挤走；
    * 完全悬空的组（无信号也无电源连接）压到最低 10，最后才挑位置。
    """
    if explicit is not None:
        return int(explicit)
    tpl_name = str(getattr(plan, "template", "") or "")
    base = (HEADER_PRIORITY if tpl_name.startswith("header")
            else CHILD_PRIORITY.get(tpl_name, 60))
    if has_signal is None:
        return base
    if has_signal:
        return base + 30
    # 没有任何信号脚：看它有没有接电源（接电源 = 正常功能组，悬空 = 未使用）
    nets = set(plan.ports) if hasattr(plan, "ports") else set()
    live = any(_role_of(n) in ("power", "gnd") for n in nets)
    return base if live else 10


def _classify_child(plan, chip_pin_net: dict[str, str],
                    chip_pins: dict[str, tuple[float, float]],
                    power_place: str,
                    priority: int | None = None,
                    strict: bool = False,
                    radial: bool = False) -> _ChildSlot:
    """决定子块放哪一侧、要不要占内圈。"""
    hits = _chip_facing_pins(plan, chip_pin_net, chip_pins)

    prio = _child_priority(plan, priority, bool(hits))

    # 径向放置只对**真正的"单端接芯片"元件**生效：恰好一个脚落在芯片信号网上。
    #
    # 排除两类：
    # * 一个芯片脚都没有的（如 LED 限流支路：一端 +5V、一端 GND）——
    #   它们贴不贴芯片毫无意义，硬按"径向"放反而会被拉离原本的位置；
    # * 两个以上芯片脚的（晶振、串联匹配件）—— 它们需要的是与多个脚对齐，
    #   不是贴着某一个脚摆。
    if radial:
        chip_nets_hit = {net for net, _cx, _cy in hits}
        radial = len(chip_nets_hit) == 1

    # 1) 用户**显式**写的 side/place 优先。
    #    只看 place_explicit：模板的 default_place（如 bridge_4arm 的 below）
    #    是兜底值，不代表设计意图 —— 拿它当"指定放下方"会把电桥硬拽到芯片下面。
    if getattr(plan, "place_explicit", False):
        want = str(plan.place or "").strip()
        if want in ("left", "right", "above", "below"):
            return _ChildSlot(plan, want, must_close=bool(hits), priority=prio,
                              strict=strict, radial=radial)
        if want in ("keep", "center"):
            return _ChildSlot(plan, "keep", priority=prio, strict=strict, radial=radial)

    # 2) 有信号脚接芯片 → 按那些脚所在的侧（芯片左右分列，用 x 判断）
    if hits:
        left = sum(1 for _n, cx, _y in hits if cx < 0)
        side = "left" if left * 2 >= len(hits) else "right"
        # 排针是接口器件，可以放外圈；晶振/复位这类必须贴芯片
        must = not str(plan.template).startswith("header")
        return _ChildSlot(plan, side, must_close=must, priority=prio, strict=strict, radial=radial)

    # 3) 只接电源/GND，或完全悬空
    if power_place in ("left", "right", "above", "below"):
        return _ChildSlot(plan, power_place, priority=prio, strict=strict, radial=radial)
    return _ChildSlot(plan, "keep", priority=prio, strict=strict, radial=radial)


def _is_explicit_place(slot: "_ChildSlot") -> bool:
    """该子块的方位是用户显式指定的吗（而不是自动判定或模板默认值）。

    显式方位代表设计意图，抢占顺序要排在前面，不能被别的子块挤走。
    """
    return bool(getattr(slot.plan, "place_explicit", False))


def _pins_facing(plan) -> tuple[float, float]:
    """子块引脚的**主导朝向**（各引脚出线方向的合成）。

    用来判断"这个子块是不是把引脚对着芯片"。取多数方向而不是第一个，
    免得被个别反向引脚带偏；若存在既接信号又接多脚外壳地的连接器（如 SMA
    同轴座 4 脚 GND + 1 脚信号），优先以信号脚方向为准。
    """
    pin_net = getattr(getattr(plan, "fragment", None), "pin_net", None) or {}
    sig_tally: dict[tuple[float, float], int] = {}
    tally: dict[tuple[float, float], int] = {}
    for comp in plan.comps:
        dirs = exit_dirs(comp.part, comp.rotation, comp.mirror)
        for num, d in dirs.items():
            key = (round(d[0], 0), round(d[1], 0))
            tally[key] = tally.get(key, 0) + 1
            net = pin_net.get((comp.ref, str(num)), "")
            if net and _role_of(net) == "signal":
                sig_tally[key] = sig_tally.get(key, 0) + 1
    chosen = sig_tally or tally
    if not chosen:
        return (0.0, 0.0)
    # 同分时按方向字典序取，保证确定性
    return max(sorted(chosen), key=lambda k: chosen[k])


def _rot_about(px: float, py: float, cx: float, cy: float, k: int) -> tuple[float, float]:
    """把点绕 (cx,cy) 逆时针转 k×90°。"""
    dx, dy = px - cx, py - cy
    for _ in range(k % 4):
        dx, dy = -dy, dx
    return cx + dx, cy + dy


def _toward_chip(side: str, x: float, y: float) -> float:
    """点在「朝向芯片」方向上的投影：越大说明越靠近芯片那一侧。"""
    return {"left": x, "right": -x, "below": y, "above": -y}.get(side, 0.0)


def _order_score(plan, side: str, chip_nets: set[str],
                 chip_pin_net: dict[str, str] | None,
                 chip_pins: dict[str, tuple[float, float]] | None,
                 k: int, mirrored: bool = False) -> int:
    """按 k 旋转后，子块引脚与芯片引脚的**排列顺序**是否一致（越大越好 = 越少交叉）。

    为什么需要这一项：`_best_child_rotation` 只看"朝芯片方向的投影"，
    而晶振这种两脚对称的器件转 0° 和 180° 投影完全相同 —— 打平时它取前者，
    于是出现「芯片 XOUT 在下、晶振 pin1 在上」这种上下颠倒的接法，
    两条线必须交叉一次才能连上。实测 SL2.1A 页就是这样。

    判据只看**相对顺序**（不要求绝对对齐）：对每一对"接了芯片的脚"，
    比较子块侧的坐标差与芯片侧的坐标差符号；符号相反就是一次交叉。
    """
    if not chip_pin_net or not chip_pins:
        return 0
    cx, cy = plan.center
    # 沿边排序的轴：左右两侧的引脚是沿 y 排的，上下两侧沿 x 排
    horizontal = side in ("left", "right")
    axis = 1 if horizontal else 0
    rows: list[tuple[float, float]] = []       # (子块引脚坐标, 芯片引脚坐标)
    for net, pins in (plan.ports or {}).items():
        if net not in chip_nets or not pins:
            continue
        chip_xy = [chip_pins[n] for n, name in chip_pin_net.items()
                   if name == net and n in chip_pins]
        if not chip_xy:
            continue
        gx, gy = _rot_about(pins[0][0], pins[0][1], cx, cy, k)
        if mirrored:
            gx = 2.0 * cx - gx          # 左右镜像后 x 相对中心取反
        rows.append(((gx, gy)[axis], chip_xy[0][axis]))
    if len(rows) < 2:
        return 0
    cross = 0
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            g = rows[i][0] - rows[j][0]
            c = rows[i][1] - rows[j][1]
            if g * c < 0:
                cross += 1
    return -cross


def _best_child_rotation(plan, side: str, chip_nets: set[str],
                         chip_pin_net: dict[str, str] | None = None,
                         chip_pins: dict[str, tuple[float, float]] | None = None) -> int:
    """挑一个让「接芯片的那些脚」最贴近芯片侧、且**排列顺序一致**的旋转量（k×90°）。

    为什么需要它：子块的朝向是模板按**自身结构**定的，容器把它放到哪一侧是
    另一件事。晶振组就是这样——模板让晶振居中、两颗电容分列两侧；整体转 90°
    还是 270° 都能"竖起来"，但只有一个方向能让**晶振本体**贴着芯片、
    电容排在它外面。选错了就成了"电容夹在晶振和芯片中间"，走线全被挡住。

    判据不写死角度，而是直接量：把接芯片的脚的坐标按每种旋转算一遍，
    取「在朝向芯片方向上投影之和」最大的那个；投影打平时（对称器件转 180°
    投影不变）再按 `_order_score` 减少交叉。
    """
    pts: list[tuple[float, float]] = []
    for net, pins in (plan.ports or {}).items():
        if net in chip_nets:
            pts.extend(pins)
    if not pts:
        return 0, False
    cx, cy = plan.center

    # 只允许"引脚排列与所属边平行"的旋转。
    # 放在芯片左右侧时，接口脚应该竖着排，才能和芯片引脚一一对齐；
    # 转 90° 会让它们横躺（两脚同高），虽然"离芯片更近"却排不成一列。
    # 判据：先看 k=0 时这些脚的主轴，再据此只保留同奇的 k。
    #
    # **只有一个接口脚时不设限**：芯片单端元件（BOOT/模式电阻之类）只有一只脚
    # 接芯片，要的正是"横过来、那只脚正对芯片"；限定沿边平行反而会把它转成竖的，
    # 与"另一端朝外"的意图相反。
    interface_nets = {n for n in (plan.ports or {}) if n in chip_nets}
    if getattr(plan, "locked_axis", ""):
        # 用户显式指定了 axis="x"/"y"，只允许 0°/180° 保持轴向，不旋转 90° 掰弯
        allowed = (0, 2)
    elif len(interface_nets) >= 2:
        # 按「每个接口网的质心」判断接口排列主轴，避免单条水平轨上有多个同网引脚
        # （如 diff_filter 中 REFH 上有 C3/C1/C2 三个脚）拉大 len(xs) 误判成横向排列。
        net_centers: list[tuple[float, float]] = []
        for n in interface_nets:
            npins = (plan.ports or {}).get(n) or []
            if npins:
                net_centers.append((
                    sum(px for px, _ in npins) / len(npins),
                    sum(py for _, py in npins) / len(npins),
                ))
        span_x = max(x for x, _ in net_centers) - min(x for x, _ in net_centers)
        span_y = max(y for _, y in net_centers) - min(y for _, y in net_centers)
        vertical_pins = span_y >= span_x - 1e-6   # 接口网沿 y 分布 → 竖直排列
        horizontal_side = side in ("above", "below")
        # 左右侧要竖直排列；上下侧要水平排列。竖直 ⇔ k 为偶数
        want_vertical = not horizontal_side
        if vertical_pins != want_vertical:
            allowed = (1, 3)
        else:
            allowed = (0, 2)
    else:
        allowed = (0, 1, 2, 3)

    # 电源/接地脚的位置：它们**应该朝外**（远离芯片）。
    # 晶振组就是靠这一条定朝向的：两颗负载电容的 GND 脚若指向芯片，
    # 会直接插进芯片区域；旋转 180° 能甩到外侧但会打乱引脚顺序导致交叉，
    # 所以还要允许**镜像**（见 Fragment.mirror_x）。
    power_pts: list[tuple[float, float]] = []
    for net, pins in (plan.ports or {}).items():
        if net in chip_nets:
            continue
        if _role_of(net) in ("power", "gnd"):
            power_pts.extend(pins)

    def _xform(px: float, py: float, k: int, mirrored: bool) -> tuple[float, float]:
        rx, ry = _rot_about(px, py, cx, cy, k)
        if mirrored:
            rx = 2.0 * cx - rx
        return rx, ry

    best: tuple[tuple[int, float, float], int, bool] | None = None
    for k in allowed:
        for mirrored in (False, True):
            if mirrored and not _can_mirror(plan):
                continue
            # 先比「减少交叉」，再比「接口脚朝向芯片」，最后比「电源脚朝外」
            order = _order_score(plan, side, chip_nets, chip_pin_net, chip_pins, k,
                                 mirrored=mirrored)
            near = sum(_toward_chip(side, *_xform(px, py, k, mirrored))
                       for px, py in pts)
            away = 0.0
            if power_pts:
                away = -sum(_toward_chip(side, *_xform(px, py, k, mirrored))
                            for px, py in power_pts)
            key = (order, round(near, 6), round(away, 6))
            if best is None or key > best[0]:
                best = (key, k, mirrored)
    if best is None:
        return 0, False
    return best[1], best[2]


def _can_mirror(plan) -> bool:
    """这个子块可以整体镜像吗？

    只有**两脚件**（电阻/电容/晶振）镜像后语义不变。多脚器件（IC、连接器）
    镜像会把引脚顺序反过来，与符号库的画法不符，不能乱翻。
    """
    return all(len(c.part.pins) <= 2 for c in plan.comps)


def _face_tap_pins_horizontally(plan, target_nets: set[str],
                                want_dir: float) -> bool:
    """把竖直三脚分压/电位器的抽头水平翻向目标侧。

    竖直的两个端脚必须保持同一条竖线和原有上下顺序（电源上/GND 下），只把
    第三脚（滑臂/抽头）左右翻过去：按 ``M = S_x^m · R(θ)``，左乘 ``S_x`` 后
    ``rot' = rot, mirror' = not mirror``。只动三脚件、不动同排对称两脚件，
    避免把电阻电容全部镜像。返回是否发生了改动。
    """
    changed = False
    for comp in plan.comps:
        if len(comp.part.pins) != 3:
            continue
        offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
        if len(offs) != 3:
            continue
        nums = list(offs)
        pair: tuple[str, str] | None = None
        tap_num: str | None = None
        for i, n1 in enumerate(nums):
            for n2 in nums[i + 1:]:
                x1, y1 = offs[n1]
                x2, y2 = offs[n2]
                if abs(x1 - x2) <= 1e-6 and abs(y1 - y2) > 1e-6:
                    third = next((k for k in nums if k not in (n1, n2)), None)
                    if third is not None and abs(offs[third][0] - x1) > 1e-6:
                        pair = (n1, n2)
                        tap_num = third
                        break
            if pair is not None:
                break
        if pair is None or tap_num is None:
            continue
        n1, n2 = pair
        tap_net = plan.fragment.pin_net.get((comp.ref, tap_num), "")
        if not tap_net or tap_net not in target_nets:
            continue
        tap_dx = offs[tap_num][0] - offs[n1][0]
        if tap_dx * want_dir < -1e-6:
            new_rot = float(comp.rotation or 0.0) % 360.0
            new_mir = not comp.mirror
            new_offs = rotated_offsets(comp.part, new_rot, new_mir)
            # 安全校验：端脚 y 偏移不变（上下顺序/电源-地极性不变），且抽头确实翻向目标
            if (abs(new_offs[n1][1] - offs[n1][1]) <= 1e-6
                    and abs(new_offs[n2][1] - offs[n2][1]) <= 1e-6
                    and (new_offs[tap_num][0] - new_offs[n1][0]) * want_dir > 1e-6):
                axis_abs_x = comp.x + offs[n1][0]
                comp.x = round(axis_abs_x - new_offs[n1][0], 2)
                comp.rotation = new_rot
                comp.mirror = new_mir
                comp.bbox = pin_bbox(comp.part, new_rot, new_mir)
                for entry in plan.fragment.entries:
                    if entry.get("ref") == comp.ref:
                        entry["x"] = round(comp.x, 2)
                        entry["rotation"] = new_rot
                        entry["mirror"] = new_mir
                changed = True
    if changed:
        anchors: dict[str, list[tuple[float, float]]] = {}
        for comp in plan.comps:
            offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
            for num, (ox, oy) in offs.items():
                net = plan.fragment.pin_net.get((comp.ref, num))
                if net:
                    anchors.setdefault(net, []).append(
                        (round(comp.x + ox, 2), round(comp.y + oy, 2))
                    )
        plan.fragment.anchors = anchors
        plan.fragment.recompute_bbox()
    return changed


def _orient_child(plan, side: str, chip_nets: set[str] | None = None,
                  chip_pin_net: dict[str, str] | None = None,
                  chip_pins: dict[str, tuple[float, float]] | None = None) -> None:
    """让子块的**引脚/主体朝向芯片**。

    分两种情况：

    1. **接了芯片信号的子块**（晶振、复位…）：按 ``_best_child_rotation`` 选一个
       让接口脚最贴着芯片的朝向。这不是"锦上添花"，而是决定晶振本体在内侧
       还是外侧的关键。
    2. **没有信号锚点的排针**：模板把引脚做在某一侧，容器挪到别的侧之后引脚
       可能背对芯片，此时整体转 180°。

    其它只接电源/GND 的子块（去耦行等）**一律不动**：它们的引脚朝向是模板
    精心设计的（电源朝上、GND 朝下），整体转 180° 会把它们转坏。
    """
    if not plan.comps:
        return
    # 排针永远只有"翻 180°"这一种纠正：它是单排引脚的长条，转 90° 会变成横躺，
    # 与"竖在芯片一侧"的基本形态冲突。它接了信号也不该走下面的锚点定向。
    if str(plan.template).startswith("header"):
        want = {"left": (1.0, 0.0), "right": (-1.0, 0.0),
                "below": (0.0, 1.0), "above": (0.0, -1.0)}.get(side)
        if want is None:
            return
        cur = _pins_facing(plan)
        if abs(cur[0]) < 0.5 and abs(cur[1]) < 0.5:
            return
        if cur[0] * want[0] + cur[1] * want[1] < -0.5:
            plan.fragment.rotate(180.0)
        return
    # 三脚分压/电位器：即使模板 aim 决定整组不能旋转，也要把竖直端脚之间的
    # 滑臂水平翻向芯片侧（只翻三脚件，不破坏电源上/GND 下的竖排极性）。
    if chip_nets and side in ("left", "right"):
        want_dir = 1.0 if side == "left" else -1.0
        _face_tap_pins_horizontally(plan, chip_nets, want_dir)
    # 模板自带 aim（电源朝上 / GND 朝下 这类）的组**一律不转**：
    # 它们的竖排形态本身就是设计意图，旋转只会把它转坏。
    # 实测 P1 的用户 LED：R4+D2 这条链是 +3V3 → D2 → R4 → PC13，
    # 只有 PC13 一个接口脚，于是被当成"单端元件"横向摆平，
    # 两个 NLED_PC13 引脚还背对背，中间只能靠网名连。
    if _has_slot_aim(plan):
        return
    if chip_nets:
        k, mirrored = _best_child_rotation(plan, side, chip_nets,
                                           chip_pin_net, chip_pins)
        if k:
            plan.fragment.rotate(90.0 * k)
        if mirrored:
            plan.fragment.mirror_x()
        return
    # 其余（去耦行等）一律不动：引脚朝向是模板精心设计的
    # （电源朝上、GND 朝下），整体旋转会把它们转坏。


def _has_slot_aim(plan) -> bool:
    """这个子块的模板是否是"夹在电源轨之间的竖直梯子"？

    判据：模板给槽位写了 aim，且所有 aim 的角色**只有 power/gnd**。
    这类组（led_branch、series_chain、decoupling_row…）的竖排形态是
    模板作者写死的意图（电源朝上、GND 朝下），不该被容器的自动定向转成横躺。

    **晶振必须排除在外**：它的 aim 是 ``('signal','left'/'right')``，
    是横放器件，朝向必须由网表决定（否则两只脚会与芯片引脚顺序相反）。
    """
    try:
        tpl = get_template(str(plan.template))
    except Exception:
        return False
    slots = list(tpl.slots or ())
    aims = [tuple(slot.aim) for slot in slots if slot.aim]
    if not aims:
        return False
    for aim in aims:
        for role, _direction in aim:
            if role not in ("power", "gnd"):
                return False
    # 还必须是**竖排**结构（槽位在 y 上有层次，或重复步进沿 y）。
    # 只靠 aim 判断会误伤 `row_2pin`：它的 aim 是 ``('gnd','down')``，
    # 但那只是一个"两脚件竖放"的兜底朝向，整组是**横排**的一行。
    # 实测 test2 的晶振用 row_2pin，被误判成梯子后禁止旋转，朝向又反了。
    if len({round(slot.y, 3) for slot in slots}) > 1:
        return True
    return any((step[1] or 0.0) != 0.0 for step in (slot.step for slot in slots)
               if step)


def _fit_along(start: float, span: float, lo: float, hi: float,
               placed: list[tuple[float, float, float, float]],
               make_rect, clear: float) -> float | None:
    """在 [lo, hi] 里给跨度 span 找最近的空位，返回起点坐标。"""
    if span > hi - lo:
        return None
    ideal = min(max(start, lo), hi - span)
    for shift in (0, 10, -10, 20, -20, 30, -30, 45, -45, 60, -60,
                  80, -80, 100, -100, 130, -130, 170, -170):
        cand = ideal + shift
        if cand < lo or cand + span > hi:
            continue
        # ⚠️ 必须用 _has_clearance（外扩后判相交），不能用 _overlaps(..., tol=clear)：
        # tol 的语义是**允许真实重叠 clear 单位**，写反了会让子块互相压 16 个单位。
        if _has_clearance(make_rect(cand), placed, clear):
            return cand
    return None


@register_topology("chip_container")
def _layout_chip_container(ctx: SolveContext) -> Fragment:
    """芯片容器：芯片居中，外围子块按**信号脚所在的侧**自动分配。

    规则（优先级从高到低）：

    1. 子块显式给了 ``place`` / ``side`` → 照办；
    2. 子块有**信号脚**接到芯片 → 放到那些引脚所在的侧。
       非排针类判为「必须贴近」，优先占内圈；排针类是接口器件，可以外圈；
    3. 只接电源/GND 或完全悬空 → 按模板的 ``power_place``
       （``below`` = 芯片下方，``keep`` = 保持原位留给人工）。

    容器**只平移子块，不重排组内**：晶振的 C/Y/C2 相对关系仍由它自己的 solver
    决定。这正是 Fragment 契约的用途——容器拿到的是一块已排好、带锚点的刚体。

    主接口脚尽量与芯片脚同高（左/右）或同列（上/下）；对不齐时沿列滑动避让，
    仍放不下就报 warning，**不静默重叠**。
    """
    tpl = ctx.tpl
    region = ctx.region
    if region is None:
        raise TemplateError("chip_container 需要 region")
    by_ref = ctx.by_ref
    nets = merge_net_sources(ctx.net_groups or {}, ctx.nets)
    pin_net = _pin_net_map(nets)

    # ---- 芯片：slots 里第一个有成员的槽
    chip_name = ""
    for slot in tpl.slots:
        refs = ctx.grouped.get(slot.name) or []
        if refs:
            chip_name = refs[0]
            break
    if not chip_name and by_ref:
        chip_name = max(by_ref, key=lambda r: (len(by_ref[r].part.pins), r))
    if not chip_name:
        raise TemplateError("chip_container 找不到芯片：请给 slots 指定，或提供至少一个器件")
    chip = by_ref[chip_name]

    chip_rot = tpl.slots[0].rot[0] if tpl.slots and tpl.slots[0].rot else chip.rotation
    chip.rotation, chip.mirror = chip_rot, False
    chip.bbox = pin_bbox(chip.part, chip.rotation, chip.mirror)
    _set_center(chip, 0.0, 0.0)

    chip_offs = rotated_offsets(chip.part, chip.rotation, chip.mirror)
    chip_pins = {n: (chip.x + ox, chip.y + oy) for n, (ox, oy) in chip_offs.items()}
    chip_pin_net = {n: pin_net.get((chip.ref, n), "") for n in chip_offs}

    # ---- 递归规划子块（复用同一套模板解析）
    if ctx.plan_child is None:
        raise TemplateError("chip_container 需要 plan_child 回调来规划子块")
    # 子块 solver 都在原点附近排版，所以"保持原位"的子块必须显式挪回去。
    # 快照来自 ctx.orig_poses —— 那是**任何 solver 动手之前**的全量位姿，
    # 不能用 by_ref：容器的 by_ref 只含芯片本身（成员来自 slots）。
    orig_pose = dict(ctx.orig_poses or {})

    slots: list[_ChildSlot] = []
    used = {chip.ref}
    for raw in _expand_each(ctx.children or []):
        plan = ctx.plan_child(raw)
        used.update(c.ref for c in plan.comps)
        # 子块可自带 rotate：整体转 90° 的整数倍后再参与摆位。
        # 这是"晶振横竖切换""排针换向"的统一出口，不必改各模板内部实现，
        # 也不用为每种朝向再写一个模板。
        rot_deg = raw.get("rotate")
        if rot_deg:
            plan.fragment.rotate(float(rot_deg))
        slot = _classify_child(plan, chip_pin_net, chip_pins, tpl.power_place,
                               priority=raw.get("priority"),
                               strict=bool(raw.get("strict")),
                               radial=bool(raw.get("radial")))
        slots.append(slot)

    # 不归容器管的子块：逐个器件还原到原锚点与朝向（保持原位 = 一个字都不动）。
    # ``orig_poses`` 存的是**设计输入时**的位姿：
    #   * existing 模式 → 器件在图上的真实位置，还原即"不动"；
    #   * 全新构建 → 全是 (0,0)，此时"保持原位"没有参照，容器干脆不碰它，
    #     让后续流程处理，**绝不把它们挪到原点**。
    restored: list[str] = []
    for s in slots:
        if s.side != "keep" or not s.plan.comps:
            continue
        poses = [orig_pose.get(c.ref) for c in s.plan.comps]
        # "有参考位姿"的判据：**整组里至少有一个器件不在原点**。
        # 全新构建时所有器件都是 (0,0)，此时"保持原位"没有参照 ——
        # 退回芯片下方，绝不把器件留在原点（那会导致整页越界）。
        # 注意不能按"整组器件数 < 2"判断：4 颗去耦电容全在原点时也该走这条。
        meaningful = [p for p in poses
                      if p is not None and (abs(p[0]) > 1e-6 or abs(p[1]) > 1e-6)]
        if not meaningful:
            s.side = "below"
            continue
        for comp, pose in zip(s.plan.comps, poses):
            if pose is None:
                continue
            comp.x, comp.y, comp.rotation, comp.mirror = pose
            comp.bbox = pin_bbox(comp.part, comp.rotation, comp.mirror)
        s.plan.fragment.recompute_bbox()
        restored.append(s.plan.label)

    # 容器的决策就是最终决策，别让组间拼装再改一遍位置
    for s in slots:
        if s.side != "keep":
            s.plan.place = "zone"

    # ---- 芯片先放到分区中心；若左右子块宽度明显不对称且居中放不下，向空旷侧偏置
    chip_box = abs_rect(chip.bbox, chip.x, chip.y)
    chip_w = chip_box[2] - chip_box[0]
    cx0 = (region.x1 + region.x2) / 2.0
    cy0 = (region.y1 + region.y2) / 2.0
    inner_x0 = region.x1 + MARGIN
    inner_x1 = region.x2 - MARGIN
    left_slots = [s for s in slots if s.side == "left"]
    right_slots = [s for s in slots if s.side == "right"]
    left_need = 0.0
    if left_slots:
        left_strict = [s.plan.width + BORDER_GAP for s in left_slots if s.strict]
        left_inner = [s.plan.width for s in left_slots if not s.strict]
        left_need = (max(left_inner) + tpl.side_gap if left_inner else 0.0)
        if left_strict:
            left_need += max(left_strict) + tpl.ring_gap * 0.5
        elif len(left_inner) >= 3:
            left_need += min(left_inner) + tpl.ring_gap
    right_need = 0.0
    if right_slots:
        right_strict = [s.plan.width + BORDER_GAP for s in right_slots if s.strict]
        right_inner = [s.plan.width for s in right_slots if not s.strict]
        right_need = (max(right_inner) + tpl.side_gap if right_inner else 0.0)
        if right_strict:
            right_need += max(right_strict) + tpl.ring_gap * 0.5
        elif len(right_inner) >= 3:
            right_need += min(right_inner) + tpl.ring_gap
    half_avail = (inner_x1 - inner_x0 - chip_w) / 2.0
    if (left_need > half_avail or right_need > half_avail) and abs(left_need - right_need) > 10.0:
        # 仅在居中放不下时才偏移，平衡左右需求并保留另一侧至少 40 单位（容纳外部总线标签）
        min_edge = 40.0
        target_cx = inner_x0 + left_need + chip_w / 2.0
        alt_cx = inner_x1 - right_need - chip_w / 2.0
        if left_need + right_need + chip_w <= (inner_x1 - inner_x0):
            # 两侧都能完全放下：取留白居中点
            cx0 = (target_cx + alt_cx) / 2.0
        else:
            cx0 = cx0 + (left_need - right_need) / 2.0
        lo_cx = inner_x0 + chip_w / 2.0 + max(min_edge, right_need * 0.0)
        hi_cx = inner_x1 - chip_w / 2.0 - max(min_edge, right_need)
        if lo_cx <= hi_cx:
            cx0 = min(max(cx0, lo_cx), hi_cx)
        else:
            cx0 = min(max(cx0, inner_x0 + chip_w / 2.0 + 20.0),
                      inner_x1 - chip_w / 2.0 - 20.0)
        cx0 = round(cx0 * 2.0) / 2.0
    chip.x += cx0 - (chip_box[0] + chip_box[2]) / 2.0
    chip.y += cy0 - (chip_box[1] + chip_box[3]) / 2.0
    chip_box = abs_rect(chip.bbox, chip.x, chip.y)
    chip_pins = {n: (chip.x + ox, chip.y + oy) for n, (ox, oy) in chip_offs.items()}

    # ---- 主接口脚对齐目标（必须在**芯片居中之后**算：
    #      用居中前的坐标会得到整页错位的 target，晶振被推到图页角落）
    slot_sig_nets = {
        id(s): {n for n in (s.plan.ports or {}) if n and _role_of(n) == "signal"}
        for s in slots
    }
    for s in slots:
        hits = _chip_facing_pins(s.plan, chip_pin_net, chip_pins)
        if not hits:
            # 2-hop 信号网回溯：如 SMA 接口经耦合电容连到芯片（RF2 -> C35 -> U9.6），
            # 通过相邻子块共享的信号网追溯芯片引脚坐标，让多接口上下顺序与芯片脚一致。
            my_sigs = slot_sig_nets.get(id(s), set())
            if my_sigs:
                hop_hits: list[tuple[str, float, float]] = []
                for other in slots:
                    if other is s or not (my_sigs & slot_sig_nets.get(id(other), set())):
                        continue
                    hop_hits.extend(_chip_facing_pins(other.plan, chip_pin_net, chip_pins))
                if hop_hits:
                    hits = hop_hits
        if not hits and s.side in ("left", "right"):
            # 左右侧的去耦电容才对齐同侧芯片电源脚；上下侧去耦远置居中，不抢信号侧空间
            pwr_nets = {
                n for n in (s.plan.ports or {})
                if n and _role_of(n) == "power"
            }
            if pwr_nets:
                hits = [
                    (num, cx, cy)
                    for num, (cx, cy) in chip_pins.items()
                    if chip_pin_net.get(num) in pwr_nets
                    and (s.side not in ("left", "right")
                         or (s.side == "left" and cx < (chip_box[0] + chip_box[2]) / 2.0)
                         or (s.side == "right" and cx > (chip_box[0] + chip_box[2]) / 2.0))
                ]
        if not hits:
            continue
        if s.side in ("left", "right"):
            ys = sorted(cy for _n, _cx, cy in hits)
            s.target = ys[len(ys) // 2]
        else:
            xs = sorted(cx for _n, cx, _cy in hits)
            s.target = xs[len(xs) // 2]

    inner = (region.x1 + MARGIN, region.y1 + MARGIN,
             region.x2 - MARGIN, region.y2 - MARGIN)
    placed = [chip_box]
    warnings: list[str] = []

    # ---- 放置：优先级抢占 + 就近降级
    #
    # 每轮取**优先级最高**的未放子块，先试它的"理想位置"（贴着芯片、与接口脚对齐）。
    # 理想位置被占了就**降级**：不再要求贴着芯片脚，沿该侧滑动；再不行换外圈；
    # 最后试其它三侧。全都放不下才报 warning。
    #
    # 这样"必须贴近"只在**抢得到**的时候成立 —— 优先级高的先挑，
    # 优先级低的绕开，而不是把低优先级的硬塞到远离芯片的地方。
    def _check_anchors(s: _ChildSlot,
                       rect: tuple[float, float, float, float],
                       ) -> tuple[float, float, float, float] | None:
        """包围盒放得下还不够，**锚点也必须落在分区内**。

        写入层按器件锚点判断归属（`_plan_add_component` / `move_component`），
        而锚点不一定是包围盒中心 —— 20 脚排针的锚点就在一端。
        实测 P1：J1 的包围盒在分区内、锚点却在分区外，
        结果整批写入被拒（`J1 未归入目标分区`）。
        """
        dx = (rect[0] + rect[2]) / 2.0 - s.plan.center[0]
        dy = (rect[1] + rect[3]) / 2.0 - s.plan.center[1]
        for comp in s.plan.comps:
            nx, ny = comp.x + dx, comp.y + dy
            if not (inner[0] <= nx <= inner[2] and inner[1] <= ny <= inner[3]):
                return None
        return rect

    def try_place(s: _ChildSlot, side: str, ring: int,
                  align: bool, clearance: float | None = None,
                  ) -> tuple[float, float, float, float] | None:
        """在给定侧/圈里找一个空位；``align`` 决定是否对齐接口脚。

        ``clearance`` 可覆盖与该侧相邻子块的最小间距。**只靠网名连接的子块**
        本身不需要贴近任何东西，留大一点间距反而更好读（用户明确要求）。
        """
        w, h = s.plan.width, s.plan.height
        horizontal = side in ("left", "right")
        clear = tpl.side_gap * 0.4 if clearance is None else clearance
        # 该侧已占到的外缘（内圈 = 芯片边，外圈 = 已放子块的最外缘）
        if horizontal:
            edge = chip_box[0] if side == "left" else chip_box[2]
            if ring > 1:
                edges = [p[0] if side == "left" else p[2] for p in placed[1:]]
                if not edges:
                    return None
                edge = (min(edges) if side == "left" else max(edges))
            step = tpl.side_gap if ring == 1 else tpl.ring_gap
            step_cands = (
                tuple(dict.fromkeys((step, max(45.0, round(step * 0.7)), 30.0)))
                if ring == 1 and step > 30.0 else (step,)
            )
            want = (s.target if (align and s.target is not None)
                    else (chip_box[1] + chip_box[3]) / 2.0)
            for cur_step in step_cands:
                x_center = (edge - cur_step - w / 2.0 if side == "left"
                            else edge + cur_step + w / 2.0)
                # 外圈会一层层往外推，必须卡住分区边界，否则推到图页外面去
                if x_center - w / 2.0 < inner[0] or x_center + w / 2.0 > inner[2]:
                    continue
                start = _fit_along(
                    want - h / 2.0, h, inner[1], inner[3], placed,
                    lambda v, x=x_center, ww=w, hh=h: (x - ww / 2.0, v, x + ww / 2.0, v + hh),
                    clear)
                if start is None:
                    continue
                res_rect = _check_anchors(s, (x_center - w / 2.0, start,
                                              x_center + w / 2.0, start + h))
                if res_rect is not None:
                    return res_rect
            return None

        edge = chip_box[1] if side == "below" else chip_box[3]
        if ring > 1:
            edges = [p[1] if side == "below" else p[3] for p in placed[1:]]
            if not edges:
                return None
            edge = (min(edges) if side == "below" else max(edges))
        step = tpl.side_gap if ring == 1 else tpl.ring_gap
        if s.plan.template == "decoupling_row" and ring == 1:
            # 电源去耦电容远置，给芯片四周信号走线留足空间（空间宽裕时推向分区顶/底边空白带）
            far_edge_y = (
                inner[1] + BORDER_GAP + h / 2.0
                if side == "below"
                else inner[3] - BORDER_GAP - h / 2.0
            )
            near_y = (
                edge - max(step, 65.0) - h / 2.0
                if side == "below"
                else edge + max(step, 65.0) + h / 2.0
            )
            if side == "below":
                y_center = min(near_y, far_edge_y) if near_y >= inner[1] + h / 2.0 else max(edge - step - h / 2.0, inner[1] + h / 2.0)
                if y_center - h / 2.0 < inner[1]:
                    y_center = edge - step - h / 2.0
            else:
                y_center = max(near_y, far_edge_y) if near_y <= inner[3] - h / 2.0 else min(edge + step + h / 2.0, inner[3] - h / 2.0)
                if y_center + h / 2.0 > inner[3]:
                    y_center = edge + step + h / 2.0
        else:
            y_center = (edge - step - h / 2.0 if side == "below"
                        else edge + step + h / 2.0)
        if y_center - h / 2.0 < inner[1] or y_center + h / 2.0 > inner[3]:
            return None
        want = (s.target if (align and s.target is not None)
                else (chip_box[0] + chip_box[2]) / 2.0)
        start = _fit_along(
            want - w / 2.0, w, inner[0], inner[2], placed,
            lambda v, y=y_center, ww=w, hh=h: (v, y - hh / 2.0, v + ww, y + hh),
            clear)
        if start is None:
            return None
        return _check_anchors(s, (start, y_center - h / 2.0,
                                  start + w, y_center + h / 2.0))

    # 显式指定方位的信号子块先放；低优先级电源去耦排不抢信号子块的先手。
    pending = [s for s in slots if s.side not in ("keep",)]
    pending.sort(key=lambda s: (
        not (_is_explicit_place(s) and s.plan.template != "decoupling_row"),
        -s.priority,
        -s.plan.height,
        s.plan.label,
    ))
    # 各侧已占用的组数：用来把子块**散开**，避免同一侧堆成一团。
    side_usage: dict[str, int] = {}
    # 接芯片的信号网集合：用来判断子块该朝哪边转。
    chip_nets = {n for n in chip_pin_net.values() if n and _role_of(n) == "signal"}

    # ---- 芯片单端元件：**垂直严格对齐自己那个芯片脚**，重叠时水平扇出
    #
    # 这类元件只有一个脚接芯片（BOOT/模式的上下拉、偏置电容、串联匹配电阻），
    # 放在"自己那只脚"旁边才有意义。走普通侧位竞争会被别的子块挤走，
    # 反而拉长走线（实测 ADS1256 的 6 颗 33Ω 被挤到 400+ 单位外）。
    #
    # 避让只在**水平方向**做，纵向一律不动：
    # 芯片引脚间距 10，而 0603 电阻本体高 12 —— 严格对齐时相邻本体必然压 2 个单位。
    # 之前用沿边滑动（改 y）来避让，结果 6 颗电阻的纵向偏差越堆越大（最大 46），
    # 「对齐引脚」这个初衷就丢了。改成水平错位：像网名扇出那样，
    # 压住的那几颗往外挪一个本体长度，纵向仍精确落在引脚上。
    column_done: set[int] = set()
    radial = [s for s in pending if s.radial]
    if radial:
        radial.sort(key=lambda s: (s.target if s.target is not None else 0.0))
        for s in radial:
            side = s.side
            if side not in ("left", "right", "below", "above"):
                continue
            _orient_child(s.plan, side, chip_nets, chip_pin_net, chip_pins)
            w, h = s.plan.width, s.plan.height
            horizontal = side in ("left", "right")
            if horizontal:
                base_x = (chip_box[0] - tpl.side_gap - w / 2.0 if side == "left"
                          else chip_box[2] + tpl.side_gap + w / 2.0)
                yc = s.target if s.target is not None else (chip_box[1] + chip_box[3]) / 2.0
                step = w + 6.0                 # 一个本体长度 + 小间隙
                offsets = [0.0]
                for k in range(1, 8):
                    offsets.append(-k * step if side == "left" else k * step)
                best = None
                for off in offsets:
                    rect = (base_x + off - w / 2.0, yc - h / 2.0,
                            base_x + off + w / 2.0, yc + h / 2.0)
                    if rect[0] < inner[0] or rect[2] > inner[2]:
                        continue
                    if not any(rects_overlap(rect, o, tol=0.0) for o in placed):
                        best = rect
                        break
                    if best is None:
                        best = rect          # 兜底：记第一个越界内的位置
                rect = best if best is not None else (
                    base_x - w / 2.0, yc - h / 2.0, base_x + w / 2.0, yc + h / 2.0)
            else:
                base_y = (chip_box[1] - tpl.side_gap - h / 2.0 if side == "below"
                          else chip_box[3] + tpl.side_gap + h / 2.0)
                xc = s.target if s.target is not None else (chip_box[0] + chip_box[2]) / 2.0
                step = h + 6.0
                offsets = [0.0]
                for k in range(1, 8):
                    offsets.append(-k * step if side == "below" else k * step)
                best = None
                for off in offsets:
                    rect = (xc - w / 2.0, base_y + off - h / 2.0,
                            xc + w / 2.0, base_y + off + h / 2.0)
                    if rect[1] < inner[1] or rect[3] > inner[3]:
                        continue
                    if not any(rects_overlap(rect, o, tol=0.0) for o in placed):
                        best = rect
                        break
                    if best is None:
                        best = rect
                rect = best if best is not None else (
                    xc - w / 2.0, base_y - h / 2.0, xc + w / 2.0, base_y + h / 2.0)
            # 夹回分区内
            dx = 0.0
            dy = 0.0
            if rect[0] < inner[0]:
                dx = inner[0] - rect[0]
            elif rect[2] > inner[2]:
                dx = inner[2] - rect[2]
            if rect[1] < inner[1]:
                dy = inner[1] - rect[1]
            elif rect[3] > inner[3]:
                dy = inner[3] - rect[3]
            s.plan.translate((rect[0] + rect[2]) / 2.0 + dx - s.plan.center[0],
                             (rect[1] + rect[3]) / 2.0 + dy - s.plan.center[1])
            s.side = side
            s.ring = 1
            placed.append(s.plan.bbox)
            # 不计入 side_usage：径向元件是**贴着各自芯片脚**的，
            # 不代表这一侧被占掉了一个位置。算进去会让同侧的晶振/复位
            # 误以为没地方而逃到别的侧（实测 ADS1256 的晶振就被赶到右边）。
            column_done.add(id(s))

    # ---- 同一侧的 strict 子块**等距分布**
    #
    # 同侧 strict 子块：**先直接按等分带心定位并占位**，再让其余子块参与竞争。
    #
    # 只给 target 是不够的：后面的子块仍可能先抢占这些位置，把它们挤走
    # （实测 4 个输出口里有一个被挤到外圈、间距变成 135/15/170）。
    # 先占位就保证了"这一列就是这一列"。
    strict_by_side: dict[str, list[_ChildSlot]] = {}
    for s in pending:
        if s.strict and id(s) not in column_done:
            strict_by_side.setdefault(s.side, []).append(s)
    for side, group in strict_by_side.items():
        # 单个 strict 子块也走这条路径：排针这类接口器件本来就该贴在分区边框上，
        # 不必挤在芯片旁边（用户要求）。n==1 时等分点就是该侧的居中位置。
        # 多个同侧接口必须严格按它们对接的芯片引脚位置（s.target）升序排列，
        # 否则会按器件高度/名称乱排导致大量交叉（实测 SL2.1A 四口 USB 交叉 21 处）。
        group.sort(key=lambda s: (s.target if s.target is not None else 0.0, s.plan.label))
        horizontal = side in ("left", "right")
        lo, hi = (inner[1], inner[3]) if horizontal else (inner[0], inner[2])
        n = len(group)
        for j, s in enumerate(group):
            _orient_child(s.plan, side, chip_nets, chip_pin_net, chip_pins)
            w, h = s.plan.width, s.plan.height
            if n == 1 and s.target is not None:
                # 单个贴边接口尽量对齐它连到的芯片引脚位置，避免硬居中撞上内圈器件
                half_span = (h if horizontal else w) / 2.0
                center = min(max(s.target, lo + half_span), hi - half_span)
            else:
                center = lo + (hi - lo) * (j + 0.5) / n
            s.target = center
            # **贴分区边框**，而不是贴着芯片：
            # strict 子块只靠网名对外连接，不需要靠近任何东西；
            # 把边框这一圈让给它们，中间才腾得出来给必须贴近芯片的元件。
            if horizontal:
                xc = (inner[0] + BORDER_GAP + w / 2.0 if side == "left"
                      else inner[2] - BORDER_GAP - w / 2.0)
                rect = (xc - w / 2.0, center - h / 2.0, xc + w / 2.0, center + h / 2.0)
            else:
                yc = (inner[1] + BORDER_GAP + h / 2.0 if side == "below"
                      else inner[3] - BORDER_GAP - h / 2.0)
                rect = (center - w / 2.0, yc - h / 2.0, center + w / 2.0, yc + h / 2.0)
            # 沿边滑动避让：万一和已放下的东西重叠，就近找空位，别硬压上去
            if any(rects_overlap(rect, o, tol=0.0) for o in placed):
                span = w if horizontal else h
                low, high = (inner[0], inner[2]) if horizontal else (inner[1], inner[3])
                start = _fit_along(
                    (rect[0] if horizontal else rect[1]), span, low, high, placed,
                    (lambda v, y=yc, ww=w, hh=h: (v, y - hh / 2.0, v + ww, y + hh))
                    if horizontal else
                    (lambda v, x=xc, ww=w, hh=h: (x - ww / 2.0, v, x + ww / 2.0, v + hh)),
                    tpl.side_gap * 0.4)
                if start is not None:
                    if horizontal:
                        rect = (start, rect[1], start + w, rect[3])
                    else:
                        rect = (rect[0], start, rect[2], start + h)
                else:
                    warnings.append(
                        f"子块 {s.plan.label} 在 {side} 侧边框排不下，与其他元件重叠")
            # 越界就夹回可用范围，绝不把器件放到分区外
            dx = 0.0
            dy = 0.0
            if rect[0] < inner[0]:
                dx = inner[0] - rect[0]
            elif rect[2] > inner[2]:
                dx = inner[2] - rect[2]
            if rect[1] < inner[1]:
                dy = inner[1] - rect[1]
            elif rect[3] > inner[3]:
                dy = inner[3] - rect[3]
            s.plan.translate((rect[0] + rect[2]) / 2.0 + dx - s.plan.center[0],
                             (rect[1] + rect[3]) / 2.0 + dy - s.plan.center[1])
            s.side = side
            s.ring = 1
            placed.append(s.plan.bbox)
            side_usage[side] = side_usage.get(side, 0) + 1
            column_done.add(id(s))

    for s in pending:
        if id(s) in column_done:
            continue
        primary = s.side
        # 候选枚举：**四侧全部平等参与**，但用"这一侧已经放了几组"做首要惩罚。
        #
        # 为什么可以这样：每个二级分区对外只通过**网名**连接，组内是自洽的一坨。
        # 一旦接受"对外走网名"，这个子块放哪一侧都不影响电气正确性。
        #
        # 为什么要惩罚拥挤：同一侧堆三组会把导线挤成一团——晶振和复位都挤在芯片
        # 左边时，复位的 NRST 要横穿晶振的线才能到芯片。**空着的侧优先**，
        # 各组自然散开，交叉立刻减少（用户反馈的核心问题）。
        #
        # 排序：侧占用数 → 是否本侧 → 圈层 → 是否对齐接口脚 → 固定顺序（确定性）
        #
        # ``strict`` 时只在**本侧**挑位置：AI 明确要求"这 4 个等价输出口排成一列"
        # 就不能被容量逻辑挤到别的侧去，否则读图顺序全乱。
        side_order = ("left", "right", "below", "above")

        def _attempt(sides: tuple[str, ...]) -> tuple[str, int, tuple] | None:
            cands = []
            for side in side_order:
                if side not in sides:
                    continue
                for ring in (1, 2):
                    for align in (True, False):
                        cands.append((
                            # **本侧优先于空侧**：接了芯片信号的子块放对面，
                            # 走线必须横穿芯片或绕大圈。早先反过来（空侧优先）
                            # 是为了把各组散开，但有了外圈可用之后，本侧放得下就该放本侧。
                            0 if side == primary else 1,
                            side_usage.get(side, 0),      # 同为本侧时再比拥挤度
                            ring,                         # 内圈优先
                            0 if align else 1,            # 对齐优先
                            side_order.index(side),       # 确定性
                            side, ring, align,
                        ))
            cands.sort()
            for _u, _p, _r, _a, _i, side, ring, align in cands:
                # 朝向芯片：接了信号的要让**接口脚**贴着芯片（决定晶振本体在内侧
                # 还是外侧）；没接信号的排针则背对就翻 180°。
                # 必须在**试放之前**纠正：转向会改变宽高，先摆后转会让占位算错。
                _orient_child(s.plan, side, chip_nets, chip_pin_net, chip_pins)
                # 降级到别的侧 = 对外只靠网名连接，没有"贴近"的必要，
                # 反而应该拉开间距方便阅读（用户明确要求）。
                clearance = (tpl.side_gap * 1.4 if side != primary
                             else tpl.side_gap * 0.4)
                rect = try_place(s, side, ring, align, clearance=clearance)
                if rect is not None:
                    return side, ring, rect
            return None

        chosen = _attempt((primary,) if s.strict else side_order)
        if chosen is None and s.strict:
            # 本侧确实放不下：退回普通逻辑（宁可换侧，也不能把器件丢在原点）
            chosen = _attempt(side_order)
            if chosen is not None:
                warnings.append(
                    f"子块 {s.plan.label} 指定了 {primary} 侧但放不下（分区不够长），"
                    f"已临时换到 {chosen[0]} 侧；加高/加宽分区可保持成列")
        if chosen is None:
            # **兜底：沿分区底边找空位**。
            # 绝不能像早先那样 `continue` —— 那样子块会停在模板局部坐标（原点附近），
            # 写进工程就是一堆器件堆在 (0,0)，整批写入还会被拒
            # （实测 test2 的 4 颗 VBUS 电容就这样卡在 (0,0)/(40,0)/(80,0)）。
            warnings.append(f"子块 {s.plan.label} 在四侧都放不下，已排到分区底边")
            s.side = "below"
            _orient_child(s.plan, "below", chip_nets, chip_pin_net, chip_pins)
            w, h = s.plan.width, s.plan.height
            y_center = inner[1] + h / 2.0
            start = _fit_along(
                inner[0], w, inner[0], inner[2], placed,
                lambda v, y=y_center, ww=w, hh=h: (v, y - hh / 2.0, v + ww, y + hh),
                0.0)
            rect = (start if start is not None else inner[0], y_center - h / 2.0,
                    (start if start is not None else inner[0]) + w, y_center + h / 2.0)
            s.plan.translate(((rect[0] + rect[2]) / 2.0) - s.plan.center[0],
                             ((rect[1] + rect[3]) / 2.0) - s.plan.center[1])
            placed.append(s.plan.bbox)
            continue
        side, ring, rect = chosen
        s.side = side
        s.ring = ring
        s.plan.translate(((rect[0] + rect[2]) / 2.0) - s.plan.center[0],
                         ((rect[1] + rect[3]) / 2.0) - s.plan.center[1])
        placed.append(s.plan.bbox)
        side_usage[side] = side_usage.get(side, 0) + 1
        if side != primary:
            # 跨到对侧：对外连接必然走网名。这不是错误，只是提示人工复核。
            warnings.append(
                f"子块 {s.plan.label} 原定 {primary} 侧放不下，已移到 {side}（对外走网名）"
            )
        elif ring > 1:
            warnings.append(f"子块 {s.plan.label} 的理想位置被占，已放到 {side} 外圈")
    placed_comps = [chip] + [c for s in slots if s.side != "keep" for c in s.plan.comps]
    entries = [{
        "slot": "chip", "index": 0, "ref": chip.ref,
        "x": round(chip.x, 2), "y": round(chip.y, 2),
        "rotation": chip.rotation, "mirror": chip.mirror,
    }]
    for s in slots:
        if s.side == "keep":
            entries.append({"slot": "keep", "index": 0, "ref": s.plan.label,
                            "x": None, "y": None, "rotation": None, "mirror": None})
            continue
        for e in s.plan.entries:
            # slot 名写成 ``子块名|侧圈:槽位``。
            # 布线器靠 group_map 判断"跨二级分区"，容器里每个子块**本来就是**一个
            # 独立分区；若都归属容器一个标签，布线器会以为它们同组，
            # 于是把相隔数百单位的连接硬画成导线（绕满整幅图），而不是用网名。
            entry = {
                **e,
                "slot": f"{s.plan.label}|{s.side}{s.ring}:{e.get('slot') or ''}",
                "child_label": s.plan.label,
            }
            if s.radial:
                entry["radial"] = True
            entries.append(entry)

    frag = _finalize(placed_comps, entries, [(None, 0, c.ref) for c in placed_comps], pin_net)
    frag.warnings = list(warnings) + [
        f"子块 {s.plan.label} 保持原位（未接入芯片信号，留给人工布局）"
        for s in slots if s.side == "keep"
    ]
    frag.untouched = [c for s in slots if s.side == "keep" for c in s.plan.comps]
    frag.kept_labels = [s.plan.label for s in slots if s.side == "keep"]
    return frag


# ---------------------------------------------------------------------------
# 四脚晶振（无源 / 有源）
# ---------------------------------------------------------------------------

@dataclass
class OscShape:
    """四脚晶振的引脚角色。

    四脚封装里引脚是**按角色**而不是按位置命名的，且无源/有源完全不同：

    * 无源：2 个电极脚 + 2 个外壳地脚（对角分布）
    * 有源：VCC / GND / OUT / EN 各一个

    所以角色必须从**网表**推，不能按引脚号写死——不同厂家、不同封装的编号顺序不一样。
    """

    ref: str
    electrodes: dict[str, str] = field(default_factory=dict)   # 无源：脚 -> 网
    grounds: list[str] = field(default_factory=list)
    vcc: str = ""
    out: str = ""
    enable: str = ""
    pin_of: dict[str, str] = field(default_factory=dict)       # 角色 -> 脚号


def _osc_net(comp, num: str, pin_net: dict[tuple[str, str], str]) -> str:
    return pin_net.get((comp.ref, num)) or ""


def _detect_passive_osc(comps: list[Any],
                        pin_net: dict[tuple[str, str], str]) -> OscShape:
    """识别四脚**无源**晶振：2 个电极脚（接电容）+ 2 个外壳地脚。"""
    four = [c for c in comps if len(c.part.pins) == 4]
    if len(four) != 1:
        raise TemplateError(
            f"osc_4pin_passive 需要恰好 1 个四脚晶振，当前 {len(four)} 个："
            f"{'、'.join(c.ref for c in four) or '无'}"
        )
    xtal = four[0]
    shape = OscShape(ref=xtal.ref)
    for pin in xtal.part.pins:
        net = _osc_net(xtal, pin.number, pin_net)
        if not net:
            raise TemplateError(
                f"{xtal.ref}.{pin.number} 没有接网络；四脚晶振要求每个脚都接入网表"
            )
        if _role_of(net) == "gnd":
            shape.grounds.append(pin.number)
        else:
            shape.electrodes[pin.number] = net
    if len(shape.electrodes) != 2 or len(shape.grounds) != 2:
        detail = "、".join(
            f"{p.number}={_osc_net(xtal, p.number, pin_net) or '(未接)'}"
            for p in xtal.part.pins
        )
        raise TemplateError(
            "四脚**无源**晶振要求 2 个电极脚（非 GND）和 2 个外壳地脚（GND），"
            f"当前识别到 {len(shape.electrodes)} 电极 / {len(shape.grounds)} 地脚。"
            f"引脚：{detail}。若这是有源晶振，请改用 template=osc_4pin_active"
        )
    return shape


def _detect_active_osc(comps: list[Any],
                       pin_net: dict[tuple[str, str], str]
                       ) -> OscShape:
    """识别四脚**有源**晶振：VCC / GND / OUT / EN。

    判据（顺序很重要）：

    1. **GND**：网络角色是 GND；
    2. **VCC**：网络角色是电源，或该网挂着"另一端接 GND 的电容"（去耦电容）；
    3. **OUT**：网络通向一个两脚串联器件（源端匹配电阻）的另一端，或是点名的信号网；
    4. **EN**：剩下的那个（悬空 / 接 GND / 拉高 都可能，由设计决定）。

    可选件（串联电阻、去耦电容）**缺席时不许报错**——它们是设计选择，
    不是拓扑必需品。检测时只在"存在"时才用它们做判据。
    """
    four = [c for c in comps if len(c.part.pins) == 4]
    if len(four) != 1:
        raise TemplateError(
            f"osc_4pin_active 需要恰好 1 个四脚有源晶振，当前 {len(four)} 个："
            f"{'、'.join(c.ref for c in four) or '无'}"
        )
    osc = four[0]
    others = [c for c in comps if c is not osc]

    def net_touches_cap_to_gnd(net: str) -> bool:
        for c in others:
            if not is_two_terminal(c, pin_net):
                continue
            nets = [_osc_net(c, p, pin_net) for p in terminal_pins(c, pin_net)]
            if net in nets and any(_role_of(n) == "gnd" for n in nets if n):
                return True
        return False

    def net_leads_to_series(net: str) -> bool:
        for c in others:
            if not is_two_terminal(c, pin_net):
                continue
            nets = [_osc_net(c, p, pin_net) for p in terminal_pins(c, pin_net)]
            if net in nets and any(n and net not in (n,) for n in nets):
                return True
        return False

    shape = OscShape(ref=osc.ref)
    floats: list[str] = []
    counts: dict[str, int] = {}
    for (_r, _n), _v in pin_net.items():
        counts[_v] = counts.get(_v, 0) + 1
    for pin in osc.part.pins:
        net = _osc_net(osc, pin.number, pin_net)
        # 「悬空」的判据要排除电源/GND：它们靠全局旗标并网，**在组内通常只有 1 个脚**，
        # 把 VCC 当成悬空脚会让整块电路认不出电源。
        if not net or (_role_of(net) not in ("power", "gnd") and counts.get(net, 0) < 2):
            floats.append(pin.number)
            continue
        role = _role_of(net)
        if role == "gnd":
            shape.grounds.append(pin.number)
            shape.pin_of["gnd"] = pin.number
        elif role == "power" or net_touches_cap_to_gnd(net):
            if not shape.vcc:
                shape.vcc = net
                shape.pin_of["vcc"] = pin.number
        elif not shape.out and net_leads_to_series(net):
            shape.out = net
            shape.pin_of["out"] = pin.number

    # 剩下的信号脚当 OUT；再剩下的当 EN
    for pin in osc.part.pins:
        num = pin.number
        if num in shape.pin_of.values() or num in floats:
            continue
        net = _osc_net(osc, num, pin_net)
        if not shape.out:
            shape.out = net
            shape.pin_of["out"] = num
        elif not shape.enable:
            shape.enable = net
            shape.pin_of["enable"] = num

    # 悬空脚：唯一候选就是 EN（用户画的参考里 EN 就是悬空的）
    for num in floats:
        if not shape.enable:
            shape.enable = ""
            shape.pin_of["enable"] = num

    if not shape.vcc:
        detail = "、".join(
            f"{p.number}={_osc_net(osc, p.number, pin_net) or '(未接)'}"
            for p in osc.part.pins
        )
        raise TemplateError(
            "四脚**有源**晶振认不出电源脚。判据是「网名属于电源」或「该网挂着到 GND 的"
            "去耦电容」——两者都没有时无法区分 VCC 与 EN。"
            f"引脚：{detail}。"
            "请给 VCC 网络起名（如 +3V3），或保留电源去耦电容在组内。"
            "若这是无源晶振，请改用 template=osc_4pin_passive"
        )
    return shape


def _put_pin_at(comp, num: str, target: tuple[float, float]) -> None:
    """平移器件，使 ``num`` 这个脚落到 ``target``。"""
    ox, oy = rotated_offsets(comp.part, comp.rotation, comp.mirror)[num]
    comp.x = target[0] - ox
    comp.y = target[1] - oy


def _attach_sideways(comp, net: str, want: tuple[float, float],
                     pin_net: dict[tuple[str, str], str],
                     at: tuple[float, float]) -> str:
    """把两脚件的 ``net`` 脚朝 ``want`` 出线，并放到 ``at``。返回该脚号。"""
    rot, mirror = _orient_toward(comp, net, want, pin_net)
    comp.rotation, comp.mirror = rot, mirror
    comp.bbox = pin_bbox(comp.part, rot, mirror)
    num = next(p.number for p in comp.part.pins
               if pin_net.get((comp.ref, p.number)) == net)
    _put_pin_at(comp, num, at)
    return num


@register_topology("osc_4pin_passive")
def _layout_osc_4pin_passive(ctx: SolveContext) -> Fragment:
    """四脚无源晶振：两个电极各带一颗负载电容到 GND，两个外壳地脚各自接地。

    画法（对应用户参考页里最省折弯的一种）：

    ::

        [C_a]──┬──┐            ┌──┬──[C_b]
               │  X(4pin)     │
              GND └───────────┘ GND

    电极脚在封装里是**对角**分布的（左下 / 右上），所以两颗电容天然一高一低；
    每颗电容直接水平引出，零折弯——这正是参考页里 X1 的接法。
    """
    tpl = ctx.tpl
    by_ref = ctx.by_ref
    nets = merge_net_sources(ctx.net_groups or {}, ctx.nets)
    pin_net = _pin_net_map(nets)

    comps = [by_ref[r] for r in sorted(by_ref)]
    shape = _detect_passive_osc(comps, pin_net)
    xtal = by_ref[shape.ref]
    caps = [c for c in comps if c is not xtal]

    # 朝向：晶振按槽位首选朝向摆正；电容各自朝晶振出线
    slot = tpl.slots[0] if tpl.slots else Slot("xtal")
    xtal.rotation = slot.rot[0] if slot.rot else 0.0
    xtal.mirror = False
    xtal.bbox = pin_bbox(xtal.part, xtal.rotation, xtal.mirror)
    _set_center(xtal, 0.0, 0.0)

    offs = rotated_offsets(xtal.part, xtal.rotation, xtal.mirror)
    box = pin_bbox(xtal.part, xtal.rotation, xtal.mirror)
    body_left, body_right = box[0], box[2]

    used: set[str] = set()
    for num, net in sorted(shape.electrodes.items()):
        hit = [c for c in caps
               if c.ref not in used
               and any(pin_net.get((c.ref, p.number)) == net for p in c.part.pins)]
        if len(hit) != 1:
            raise TemplateError(
                f"电极 {xtal.ref}.{num}（网络 {net!r}）应恰好接 1 颗负载电容，"
                f"当前 {len(hit)} 颗：{'、'.join(c.ref for c in hit) or '无'}"
            )
        cap = hit[0]
        used.add(cap.ref)
        ex, ey = offs[num]
        px = xtal.x + ex
        py = xtal.y + ey
        # 电极在本体左侧就向左挂，右侧就向右挂。
        # 注意 ``want`` 是「该电容的电极脚朝哪边出线」——必须**朝向晶振**，
        # 也就是与摆放方向相反。写反了电容会翻过来、本体压到晶振上。
        side = -1.0 if ex < 0 else 1.0
        want = (-side, 0.0)
        target = (px + side * tpl.branch_gap, py)
        _attach_sideways(cap, net, want, pin_net, target)
        # 电容本体若压到晶振本体，往外推
        for _ in range(6):
            cbox = abs_rect(cap.bbox, cap.x, cap.y)
            overlap = not (cbox[2] <= body_left or cbox[0] >= body_right)
            if not overlap:
                break
            cap.x += side * 10.0

    entries = [{
        "slot": "xtal" if c is xtal else "cap", "index": 0, "ref": c.ref,
        "x": round(c.x, 2), "y": round(c.y, 2),
        "rotation": c.rotation, "mirror": c.mirror,
    } for c in comps]
    instances = [(None, 0, c.ref) for c in comps]
    return _finalize(comps, entries, instances, pin_net)


@register_topology("osc_4pin_active")
def _layout_osc_4pin_active(ctx: SolveContext) -> Fragment:
    """四脚有源晶振：左侧电源+使能，右侧输出+地。

    ::

        [C]  VCC ┌─────────┐ OUT  [R]── OUT
         │   EN  │  OSC    │ GND
        GND      └─────────┘      GND

    两个可选件：

    * ``series``（源端匹配电阻，如 33Ω）—— 有就接在 OUT 与外部之间，没有 OUT 直出；
    * ``cap``（电源去耦）—— 有就贴在 VCC 脚旁，没有就不放。

    使能脚按设计决定接地 / 拉高 / 悬空，布局上只保证它**朝外有空间**，
    具体接什么由网表决定，模板不替设计者做主。
    """
    tpl = ctx.tpl
    by_ref = ctx.by_ref
    nets = merge_net_sources(ctx.net_groups or {}, ctx.nets)
    pin_net = _pin_net_map(nets)

    comps = [by_ref[r] for r in sorted(by_ref)]
    shape = _detect_active_osc(comps, pin_net)
    osc = by_ref[shape.ref]
    others = [c for c in comps if c is not osc]

    slot = tpl.slots[0] if tpl.slots else Slot("osc")
    # 朝向：让 VCC/EN 落在左、OUT/GND 落在右。枚举四种朝向取"VCC 脚 x 最小"的那个。
    vcc_num = shape.pin_of.get("vcc")
    best: tuple[float, float] | None = None
    for rot in (slot.rot or (0.0, 180.0)):
        for mirror in (False, True):
            offs = rotated_offsets(osc.part, rot, mirror)
            if vcc_num not in offs:
                continue
            key = offs[vcc_num][0]          # 越小越好（VCC 在左）
            if best is None or key < best[0]:
                best = (key, rot, mirror)
    rot, mirror = (best[1], best[2]) if best else (0.0, False)
    osc.rotation, osc.mirror = rot, mirror
    osc.bbox = pin_bbox(osc.part, rot, mirror)
    _set_center(osc, 0.0, 0.0)

    offs = rotated_offsets(osc.part, osc.rotation, osc.mirror)
    box = pin_bbox(osc.part, osc.rotation, osc.mirror)
    osc_body = body_bbox(osc.part, osc.rotation, osc.mirror)
    # 贴靠基准用**本体矩形**，不用引脚包围盒：
    # 引脚盒含 PAD 外扩 10，从它算间隙会让本体实际相贴（实测 C36 压到 X4 上）。
    base = abs_rect(osc_body, osc.x, osc.y) if osc_body else abs_rect(box, osc.x, osc.y)

    def pin_xy(num: str) -> tuple[float, float]:
        ox, oy = offs[num]
        return (osc.x + ox, osc.y + oy)

    # ---- 去耦电容（可选）：挂在 VCC 脚外侧
    # 方向按参考图的惯例：电容**竖放**，电源脚朝上、GND 脚朝下；
    # 它和 VCC 脚之间是一条水平短线。若让电容横放，GND 会甩到最外侧，
    # 与「电源在上、GND 在下」的阅读习惯相反。
    cap = next((c for c in others
                if is_two_terminal(c, pin_net)
                and any(pin_net.get((c.ref, p.number)) == shape.vcc
                        for p in c.part.pins)), None)
    if cap is not None:
        vx, vy = pin_xy(vcc_num)
        side = -1.0 if vx <= 0 else 1.0
        # 不同符号的「天然朝向」不一样（有的电容符号本地就是竖的），
        # 所以不能写死 rots——让它在四个朝向里找"电源脚朝上"的那个；
        # 找不到（符号只支持水平出线）就退回水平引出。
        try:
            rot, mirror = _orient_toward(cap, shape.vcc, (0.0, 1.0), pin_net)
        except TemplateError:
            rot, mirror = _orient_toward(cap, shape.vcc, (-side, 0.0), pin_net)
        cap.rotation, cap.mirror = rot, mirror
        cap.bbox = pin_bbox(cap.part, rot, mirror)
        num = next(p.number for p in cap.part.pins
                   if pin_net.get((cap.ref, p.number)) == shape.vcc)
        # 偏移从**本体边缘**算：本体边缘 + branch_gap + 电容半宽
        # 半宽按 x 方向取（电容此时已定向）
        half_x = (cap.bbox[2] - cap.bbox[0]) / 2.0
        edge = base[0] if side < 0 else base[2]
        _put_pin_at(cap, num, (edge + side * (tpl.branch_gap + half_x), vy))

    # ---- 源端匹配电阻（可选）：横放在 OUT 脚外侧，与 OUT 脚同高
    res = next((c for c in others
                if is_two_terminal(c, pin_net) and c is not cap
                and any(pin_net.get((c.ref, p.number)) == shape.out
                        for p in c.part.pins)), None)
    if res is not None and shape.out:
        ox_, oy_ = pin_xy(shape.pin_of["out"])
        side = 1.0 if ox_ >= 0 else -1.0
        # 匹配电阻必须**横放**、与 OUT 脚同高：它是串联在输出通路上的，
        # 竖放会让一头翘到别的行去，那条水平引出线就得穿过晶振区。
        # 只在该器件的水平朝向（0/180）里挑，再按本体边缘定位。
        try:
            rot_r, mir_r = _orient_toward(res, shape.out, (-side, 0.0), pin_net,
                                          rots=(0.0, 180.0))
        except TemplateError:
            rot_r, mir_r = res.rotation, res.mirror
        res.rotation, res.mirror = rot_r, mir_r
        res.bbox = pin_bbox(res.part, rot_r, mir_r)
        num_r = next(p.number for p in res.part.pins
                     if pin_net.get((res.ref, p.number)) == shape.out)
        half_w = (res.bbox[2] - res.bbox[0]) / 2.0
        edge = base[2] if side > 0 else base[0]
        _put_pin_at(res, num_r, (edge + side * (tpl.branch_gap + half_w), oy_))

    entries = []
    for c in comps:
        if c is osc:
            role = "osc"
        elif c is cap:
            role = "cap"
        elif c is res:
            role = "series"
        else:
            role = "extra"
        entries.append({
            "slot": role, "index": 0, "ref": c.ref,
            "x": round(c.x, 2), "y": round(c.y, 2),
            "rotation": c.rotation, "mirror": c.mirror,
        })
    instances = [(None, 0, c.ref) for c in comps]
    return _finalize(comps, entries, instances, pin_net)


def _fix_series_order(pairs: list[tuple[str, str]], by_ref: dict[str, Any],
                      pin_net: dict[tuple[str, str], str],
                      tpl: Template,
                      warnings: list[str]) -> list[tuple[str, str]]:
    """两脚串联模板：按**网表**决定谁占上端槽位。

    坐标约定（很容易搞反，这里写死）：**页面 +y 向上**。
    渲染器是 ``screen_y = y2 - y``，所以 y 越大＝画得越高。
    据此 ``led_branch`` 的 ``resistor`` 槽（y=+40）在**上方**、``led`` 槽（y=-40）在下方，
    与模板文档「电阻在上、LED 在下」一致。

    但真实电路两种接法都有：

        +5V → R → LED → GND      （电阻在上，模板默认）
        +5V → LED → R → GND      （LED 在上，实测 SL2.1A 那页就是这种）

    后者按默认摆会出现「上端元件接不到电源、下端接不到地」，
    整条支路只能靠网名凑通，图形与电路相反。

    判据：**上端槽位里的元件应该有电源脚，下端槽位里的应该有地脚**；
    不满足就交换两个元件占的槽位。
    """
    if tpl.name != "led_branch" or len(pairs) != 2:
        return pairs
    by_slot = {slot: ref for ref, slot in pairs}
    top_ref = by_slot.get("resistor")   # y=+40 → 页面在上
    bottom_ref = by_slot.get("led")     # y=-40 → 页面在下
    if not top_ref or not bottom_ref:
        return pairs

    def roles(ref: str) -> set[str]:
        comp = by_ref.get(ref)
        if comp is None:
            return set()
        return {_role_of(pin_net.get((ref, pin.number)))
                for pin in comp.part.pins}

    # 顺序判据：比较两个元件**外侧那端**属于什么类型的网，按
    #
    #     power > signal > gnd
    #
    # 打分，分高者占上端。这一条能覆盖 LED 串电阻的所有常见接法：
    #
    #   * 电源 → R → LED → 引脚      （拉电流：引脚低电平点亮）
    #   * 引脚 → R → LED → 地        （灌电流：引脚高电平点亮）
    #   * 电源 → R → LED → 地        （不受控的电源指示灯）
    #   * 电源 → R →(中点接 PG)→ LED → 地
    #                                 （PG 开漏时中点被拉低，LED 点亮）
    #
    # 前三种都能由外侧网直接分出上下；第四种的外侧是电源与地，
    # 中点天然落在 R 与 LED 之间，顺序也不受影响。
    #
    # 早先按「上端必须有地脚才交换」判断，漏掉了第 2、4 类：
    # P1 的 PC13 指示灯是 +3V3 → LED → R → PC13，上端只有信号脚，
    # 规则不触发，LED 被压在电阻下面，共用的 NLED_PC13 要跨过元件本体（120 单位）。
    def outer_rank(ref: str) -> int:
        """该元件**外侧**（不与另一个元件相连的那端）的网类型打分。"""
        comp = by_ref.get(ref)
        if comp is None:
            return -1
        other = bottom_ref if ref == top_ref else top_ref
        shared = {pin_net.get((ref, pin.number)) for pin in comp.part.pins}
        mate = {pin_net.get((other, pin.number))
                for pin in (by_ref.get(other).part.pins if by_ref.get(other) else [])}
        # 与另一个元件共用的网就是"内侧"，剩下的才是外侧
        outer = [net for net in shared if net and net not in mate]
        if not outer:
            return -1
        best = 0
        for net in outer:
            role = _role_of(net)
            best = max(best, 2 if role == "power" else (0 if role == "gnd" else 1))
        return best

    top_rank, bottom_rank = outer_rank(top_ref), outer_rank(bottom_ref)
    if bottom_rank > top_rank:
        warnings.append(
            f"{tpl.name}：实际接法是「{bottom_ref} 在上、{top_ref} 在下」，"
            f"与模板默认的「电阻在上」相反，已自动交换槽位"
        )
        return [(bottom_ref, "resistor"), (top_ref, "led")]
    return pairs


# ---------------------------------------------------------------------------
# 运放通用模板（topology="opamp"）
# ---------------------------------------------------------------------------
#
# 运放有两种形态：单运放（一个符号 5/8 脚），以及双/四运放（一个符号里带多个
# 子部件，每个子部件是一个运放单元，例如 LM358P8.1/.2、LM324.1..4）。
# 一个运放单元对外只有 in+ / in- / out 三个信号脚（电源脚只在其中一个单元上）。
#
# 布局参照工程里手工画的《运放通用模板》页（SGM5100_AIG 的“运放通用模板”）：
#
#          ┌── feedback（反馈网络：水平，跨接 OUT ↔ IN-）──┐
#          │                V+                            │
#   in- ───┤ IN-  ──┤opamp├── OUT ──┤ out（输出串联位）──── VOUT
#   in+ ───┤ IN+  ──┤     ├── V-
#          shunt+（IN+ 节点下方，竖直）
#
#   * 输入串联位：放在输入引脚左侧，水平，端口与输入脚同高；器件外端朝左；
#   * 分路位：放在输入节点（脚左侧 20）下方，竖直，顶端朝节点；
#   * 反馈位：放在运放上方，水平，左端对 IN- 节点列、右端对 OUT 节点列；
#     （若网络很宽，以运放中心居中对齐，布线器就近下垂到两节点列）
#   * 输出串联位：放在输出脚右侧，水平，端口与输出脚同高；
#   * 电源位/通用方位沿用“就近找空位”的规则。
#
# positions 的取值：
#   in+ / in-           输入串联位（同相 / 反相输入）
#   shunt+ / shunt-     输入分路位（同相 / 反相输入节点到地/参考）
#   feedback            反馈网络位（输出 ↔ 反相输入）
#   out                 输出串联位
#   v+ / v-             正/负电源去耦位
#   left / right / above / below  通用兜底方位

OPAMP_POSITIONS: tuple[str, ...] = (
    "in+", "in-", "shunt+", "shunt-", "feedback", "out",
    "v+", "v-", "left", "right", "above", "below",
)

_OPAMP_AT_ROLE = {"in+": "in_p", "in-": "in_n", "out": "out", "v+": "v_p", "v-": "v_n"}

_OPAMP_AT_ALIASES = {
    "inp": "in+", "in_p": "in+", "in+": "in+", "noninv": "in+", "non-inv": "in+",
    "in+_series": "in+", "inp_series": "in+",
    "inn": "in-", "in_n": "in-", "in-": "in-", "inv": "in-",
    "in-_series": "in-", "inn_series": "in-",
    "shunt+": "shunt+", "shunt_p": "shunt+", "shunt_plus": "shunt+",
    "in+_shunt": "shunt+", "inp_shunt": "shunt+", "in_p_shunt": "shunt+",
    "shunt-": "shunt-", "shunt_n": "shunt-", "shunt_minus": "shunt-",
    "in-_shunt": "shunt-", "inn_shunt": "shunt-", "in_n_shunt": "shunt-",
    "feedback": "feedback", "fb": "feedback", "feedback_network": "feedback",
    "output": "out", "out": "out", "outp": "out", "vout": "out", "out_series": "out",
    "vcc": "v+", "vdd": "v+", "vp": "v+", "v+": "v+", "vs+": "v+", "power": "v+",
    "vee": "v-", "vss": "v-", "vn": "v-", "v-": "v-", "vs-": "v-", "gnd": "v-",
    "left": "left", "right": "right", "above": "above", "below": "below",
}

#: 参照手工模板的几何约定（全部乘模板 side_gap，默认 40）：
#:   in+/in-：靠运放一侧的端口放在引脚左侧 1.25·gap（=50）；
#:   out：靠运放一侧的端口放在引脚右侧 0.625·gap（=25）；
#:   shunt+/shunt-：节点在输入脚左侧 0.5·gap（=20），端口在节点下方
#:     0.375·gap（=15）；
#:   feedback：水平居中于运放中心，中心高度在运放中心上方 2·gap（=80）。
_OPAMP_INPUT_SERIES_RATIO = 1.25
_OPAMP_OUTPUT_SERIES_RATIO = 0.625
_OPAMP_NODE_OFFSET_RATIO = 0.5
_OPAMP_SHUNT_DROP_RATIO = 0.375
_OPAMP_FEEDBACK_Y_RATIO = 2.0
#: 需要水平展开（axis=x）的串联/反馈位
_OPAMP_SERIES_AXIS = {
    "in+": "x", "in-": "x", "out": "x", "feedback": "x",
    "shunt+": "y", "shunt-": "y",
}


def _opamp_side(at: str) -> str:
    if at in ("in+", "in-", "shunt+", "shunt-", "feedback", "left"):
        return "left"
    if at in ("out", "right"):
        return "right"
    if at in ("v+", "above"):
        return "above"
    return "below"


def _opamp_pin_roles(part) -> dict[str, str]:
    """识别一个运放单元（或单运放符号）的引脚角色：in_p / in_n / out / v_p / v_n。

    优先看引脚名（``IN+`` / ``IN-`` / ``OUT`` / ``V+`` / ``V-``，含 ``VINA+``
    ``VOUTA`` 这类带通道后缀的写法）；名称不足以区分时，按常见双/四运放的
    标准脚序兜底（1/2/3 → 单元 A 的 OUT/IN-/IN+，5/6/7 → 单元 B…）。
    """
    roles: dict[str, str] = {}
    pins = list(getattr(part, "pins", []) or [])

    def put(role: str, num: str) -> None:
        if role not in roles and any(str(p.number) == str(num) for p in pins):
            roles[role] = str(num)

    for pin in pins:
        num = str(pin.number)
        nm = str(getattr(pin, "name", "") or "").upper().replace(" ", "")
        if not nm:
            continue
        if "OUT" in nm:
            put("out", num)
        elif nm == "+" or ("IN" in nm and "+" in nm):
            put("in_p", num)
        elif nm in ("-", "−") or ("IN" in nm and ("-" in nm or "−" in nm)):
            put("in_n", num)
        elif nm.startswith(("VCC", "VDD")) or nm in ("V+", "VCC+", "VDD+", "VS+", "+VS", "+V", "VP"):
            put("v_p", num)
        elif nm.startswith(("VSS", "VEE", "GND")) or nm in ("V-", "VEE-", "VSS-", "VS-", "-VS", "-V", "VN"):
            put("v_n", num)

    nums = {str(p.number) for p in pins}
    # 常见封装脚序兜底（只在名称识别不到时补缺）
    if {"1", "2", "3"} <= nums:
        put("out", "1"); put("in_n", "2"); put("in_p", "3")
    if {"5", "6", "7"} <= nums and not ({"1", "2", "3"} & nums):
        put("in_p", "5"); put("in_n", "6"); put("out", "7")
    if {"8", "9", "10"} <= nums and not ({"1", "2", "3"} & nums):
        put("out", "8"); put("in_n", "9"); put("in_p", "10")
    if {"12", "13", "14"} <= nums and not ({"1", "2", "3"} & nums):
        put("in_p", "12"); put("in_n", "13"); put("out", "14")
    # 多单元符号的电源脚：双运放 8 脚（4/8），四运放 14 脚（4/11），单运放 8 脚（4/7）
    if {"4", "8"} <= nums:
        put("v_n", "4"); put("v_p", "8")
    elif {"4", "11"} <= nums:
        put("v_p", "4"); put("v_n", "11")
    return roles


def _opamp_infer_at(plan, amp_net: dict[str, str], role_pin: dict[str, str]) -> str:
    """children 没写 at 时，按共享网推断位置（参照手工模板的命名）。"""
    def net_of(role: str) -> str:
        return amp_net.get(role_pin.get(role, ""), "")

    shared = [r for r in ("in_p", "in_n", "out", "v_p", "v_n")
              if net_of(r) and net_of(r) in plan.ports]
    if "in_n" in shared and "out" in shared:
        return "feedback"
    if "in_n" in shared:
        return "in-"
    if "in_p" in shared:
        return "in+"
    if "out" in shared:
        return "out"
    if "v_p" in shared:
        return "v+"
    if "v_n" in shared:
        return "v-"
    return ""


def _opamp_series_endpoints(member_refs: list[str],
                            pin_net: dict[tuple[str, str], str],
                            amp_roles: dict[str, str]) -> tuple[str, str]:
    """给 opamp 的 series_parallel 子块推断 (source, sink)。

    判据完全是子网络的**图结构** + 运放引脚角色：

    * 只接在两个网上的网络（并联 R-C 反馈）：这两个网就是端点；
    * 三个网以上的串联链：度数为 1 的两个网是端点（中间节点度数为 2）；
    * 端点排序：``out`` 朝外 → GND 作为 sink → 运放输入作为 sink →
      电源作为 source → 其余按名字排序（保证可复现）。
    """
    ref_set = set(member_refs)
    per_ref_nets: dict[str, list[str]] = {}
    for (r, _pin), net in pin_net.items():
        if r in ref_set and net:
            per_ref_nets.setdefault(r, []).append(net)
    edges: set[frozenset[str]] = set()
    present: set[str] = set()
    for nets_of in per_ref_nets.values():
        present.update(nets_of)
        if len(nets_of) == 2 and nets_of[0] != nets_of[1]:
            edges.add(frozenset((nets_of[0], nets_of[1])))
    if len(present) < 2:
        return "", ""
    # 先把并联边并成一条、再把二度节点串联合并，剩下的度 1 节点就是两端子
    while True:
        deg: dict[str, int] = {}
        for edge in edges:
            for net in edge:
                deg[net] = deg.get(net, 0) + 1
        two = next((n for n, d in deg.items() if d == 2), None)
        if two is None:
            break
        incident = [e for e in edges if two in e]
        edges.difference_update(incident)
        if len(incident) == 2:
            ends = [next(x for x in e if x != two) for e in incident]
            if ends[0] != ends[1]:
                edges.add(frozenset(ends))
    deg = {}
    for edge in edges:
        for net in edge:
            deg[net] = deg.get(net, 0) + 1
    terminals = sorted(n for n, d in deg.items() if d == 1)
    nets = sorted(present)
    out_net = amp_roles.get("out", "")
    inn = amp_roles.get("in_n", "")
    inp = amp_roles.get("in_p", "")

    def order(a: str, b: str) -> tuple[str, str]:
        if out_net in (a, b):
            return out_net, (b if a == out_net else a)
        for net in (a, b):
            if _role_of(net) == "gnd":
                return (b if net == a else a), net
        for net in (inn, inp):
            if net and net in (a, b):
                return (b if net == a else a), net
        for net in (a, b):
            if _role_of(net) == "power":
                return net, (b if net == a else a)
        return (a, b) if a <= b else (b, a)

    ends = terminals
    if len(ends) == 2:
        return order(ends[0], ends[1])
    if len(nets) == 2:
        return order(nets[0], nets[1])
    # 三个以上网且端点不唯一：只认「out / 输入 / GND」中能唯一确定的一对
    if out_net and out_net in nets:
        rest = [n for n in nets if n != out_net]
        for cand in (inn, inp):
            if cand and cand in rest:
                return out_net, cand
        gnds = [n for n in rest if _role_of(n) == "gnd"]
        if len(gnds) == 1:
            return out_net, gnds[0]
    gnds = [n for n in nets if _role_of(n) == "gnd"]
    if len(gnds) == 1:
        powers = [n for n in nets if _role_of(n) == "power"]
        if len(powers) == 1:
            return powers[0], gnds[0]
    return "", ""


def _opamp_follower_hints(amp: Any, placed_comps: list[Any],
                          pin_net: dict[tuple[str, str], str],
                          role_pin: dict[str, str]) -> dict[str, list[list[tuple[float, float]]]]:
    """单位增益跟随器的反馈回线：从运放上方绕行，不横穿符号本体。

    当 IN- 与 OUT 是同一网时，给出 ``wire_hints``：OUT 向上到本体上方，
    沿顶部水平回到 IN- 列，再向下接入 IN-；同网的其他支路引脚
    （例如并联在输出/反相端的电阻）各自用独立折线接回最近的端点，
    这样 router 的 hint 覆盖检查能覆盖整个网络，而不会退回通用走线。
    其它运放（有外部反馈网络）不受影响。
    """
    out_num = role_pin.get("out", "")
    inn_num = role_pin.get("in_n", "")
    if not out_num or not inn_num:
        return {}
    out_net = pin_net.get((amp.ref, str(out_num)), "")
    inn_net = pin_net.get((amp.ref, str(inn_num)), "")
    if not out_net or out_net != inn_net:
        return {}
    out_xy = _filter_pin_xy(amp, str(out_num))
    inn_xy = _filter_pin_xy(amp, str(inn_num))
    if out_xy is None or inn_xy is None:
        return {}
    body = body_bbox(amp.part, amp.rotation, amp.mirror)
    top = max(out_xy[1], inn_xy[1])
    if body is not None:
        top = max(top, abs_rect(body, amp.x, amp.y)[3])
    guide_y = round(top + 30.0, 2)
    main = [out_xy, (out_xy[0], guide_y),
            (inn_xy[0], guide_y), inn_xy]
    paths = [main]
    seen = {out_xy, inn_xy}
    min_x = min(inn_xy[0], out_xy[0])
    max_x = max(inn_xy[0], out_xy[0])
    for comp in placed_comps:
        for pin in comp.part.pins:
            num = str(pin.number)
            if comp.ref == amp.ref and num in (str(out_num), str(inn_num)):
                continue
            if pin_net.get((comp.ref, num)) != out_net:
                continue
            xy = _filter_pin_xy(comp, num)
            if xy is None or xy in seen:
                continue
            seen.add(xy)
            target = inn_xy if xy[0] <= amp.x else out_xy
            path = [xy]
            if abs(xy[0] - target[0]) > 1e-6:
                if abs(xy[1] - target[1]) > 1e-6:
                    if min_x - 1e-6 <= xy[0] <= max_x + 1e-6:
                        # 支路引脚在运放正上/正下方：先横向从出线列绕出本体，
                        # 再竖向接到 out/in- 引脚，避免竖线直接穿过三角形。
                        path.append((target[0], xy[1]))
                    else:
                        path.append((xy[0], target[1]))
                path.append((target[0], target[1]))
            else:
                if abs(xy[1] - target[1]) > 1e-6:
                    path.append((xy[0], target[1]))
            if len(path) >= 2 and path[-1] != path[-2]:
                paths.append(path)
    return {out_net: paths}


@register_topology("opamp")
def _layout_opamp(ctx: SolveContext) -> Fragment:
    """运放通用容器（参照工程里手工画的《运放通用模板》）。

    children 用 ``at`` 占位；位置名与手工模板的画法一一对应：

    ==========  =====================================================
    at          摆法
    ==========  =====================================================
    in+ / in-   输入串联位：水平放在运放左侧，靠运放一侧的端口在输入脚
                左侧 ``1.25·gap``，与输入引脚同高（占位电阻中心离运放
                中心 ``1.75·gap + 20``）
    shunt+/-    输入分路位：竖直，顶端端口落在输入节点（输入脚左侧
                ``0.5·gap``）下方 ``0.375·gap``
    feedback    反馈位：水平放在运放上方、水平居中于运放中心；反馈
                网络左端口接 IN-、右端口接 OUT
    out         输出串联位：水平放在运放右侧，靠运放一侧的端口在输出脚
                右侧 ``0.625·gap``，与输出引脚同高
    v+ / v-     电源位：正 / 负电源去耦，贴电源脚上方 / 下方
    left / right / above / below  通用兜底：放到该侧最近空位
    ==========  =====================================================

    先按上述**相对运放**的坐标摆好全部子块，最后把整组平移到分区中心
    （若越界则贴到分区内），这样窄分区只是整组挪一下，不会把某个子块
    改成「最近空位」而破坏手工模板的相对关系。

    ``at`` 缺省时按子块成员接到的网推断；``series_parallel`` 子块在
    水平位自动用 ``axis="x"``，分路位保持 ``axis="y"``；未写
    ``source/sink`` 时按子网络端点自动补全，反馈网络取 IN- → OUT。
    """
    tpl = ctx.tpl
    region = ctx.region
    if region is None:
        raise TemplateError("opamp 模板需要 region（分区边界）")
    by_ref = ctx.by_ref
    amp_refs = [r for r in (ctx.grouped.get("amp") or []) if r in by_ref]
    if len(amp_refs) > 1:
        raise TemplateError(
            f"opamp 模板一次只放一个运放单元（收到 {'、'.join(amp_refs)}）；"
            "双/四运放的每个子部件请各建一个 opamp 组"
        )
    if not amp_refs:
        if not by_ref:
            raise TemplateError("opamp 模板没有器件：请给 slots 指定 amp")
        amp_refs = [max(by_ref, key=lambda r: (len(by_ref[r].part.pins), r))]
    amp = by_ref[amp_refs[0]]

    # 运放保持水平（输入在左、输出在右）；先放在分区中心作为参照原点。
    # ``flip: true`` 做上下翻转（镜像后再转 180°）：输入脚仍在左侧，但 +/- 互换
    # （美观/对齐需要时用）。
    flip = bool(ctx.options.get("flip"))
    amp.rotation, amp.mirror = (180.0, True) if flip else (0.0, False)
    amp.bbox = pin_bbox(amp.part, amp.rotation, amp.mirror)
    cx0 = (region.x1 + region.x2) / 2.0
    cy0 = (region.y1 + region.y2) / 2.0
    _set_center(amp, cx0, cy0)

    offs = rotated_offsets(amp.part, amp.rotation, amp.mirror)
    amp_pins = {str(n): (amp.x + ox, amp.y + oy) for n, (ox, oy) in offs.items()}
    nets = merge_net_sources(ctx.net_groups or {}, ctx.nets)
    pin_net = _pin_net_map(nets)
    amp_net = {n: pin_net.get((amp.ref, n), "") for n in amp_pins}

    roles = _opamp_pin_roles(amp.part)
    missing = [r for r in ("in_p", "in_n", "out") if r not in roles]
    if missing:
        detail = "、".join(f"{p.number}={getattr(p, 'name', '')!r}" for p in amp.part.pins)
        raise TemplateError(
            f"运放 {amp.ref} 的引脚无法识别出 {'/'.join(missing)}（引脚：{detail}）；"
            "引脚名需含 IN+/IN-/OUT（如 IN A+ / OUT B），或按标准双/四运放脚序"
        )
    role_pin = {r: str(num) for r, num in roles.items() if str(num) in amp_pins}
    amp_out_net = amp_net.get(role_pin.get("out", ""), "")
    amp_in_n_net = amp_net.get(role_pin.get("in_n", ""), "")
    amp_in_p_net = amp_net.get(role_pin.get("in_p", ""), "")
    positions = tuple(tpl.positions or OPAMP_POSITIONS)

    inner = (region.x1 + MARGIN, region.y1 + MARGIN,
             region.x2 - MARGIN, region.y2 - MARGIN)
    placed: list[tuple[float, float, float, float]] = [abs_rect(amp.bbox, amp.x, amp.y)]
    placed_comps: list[Any] = [amp]
    slot_of: dict[str, str] = {amp.ref: "amp"}
    warnings: list[str] = []
    gap = float(getattr(tpl, "side_gap", 40.0) or 40.0)
    if ctx.children and ctx.plan_child is None:
        raise TemplateError("opamp 模板有 children 但没有 plan_child 回调")

    # 信号/反馈子块优先占位，手工指定的 v+/v- 去耦子块后放，避免挤占反馈回路走廊
    ordered_children = [
        item for _idx, item in sorted(
            enumerate(ctx.children or []),
            key=lambda kv: (
                1 if isinstance(kv[1], dict) and _OPAMP_AT_ALIASES.get(
                    str(kv[1].get("at") or kv[1].get("position") or "").strip().lower(),
                    str(kv[1].get("at") or kv[1].get("position") or "").strip().lower(),
                ) in ("v+", "v-") else 0,
                kv[0],
            ),
        )
    ]

    for raw in ordered_children:
        if not isinstance(raw, dict):
            raise TemplateError("opamp 模板的 children 元素必须是对象")
        at_raw = str(raw.get("at") or raw.get("position") or "").strip().lower()
        at = _OPAMP_AT_ALIASES.get(at_raw, at_raw)
        if at_raw and at not in positions:
            raise TemplateError(
                f"opamp 子块 {raw.get('label') or ''!r} 的 at={at_raw!r} 不认识；"
                f"可用位置：{'、'.join(positions)}"
            )

        raw_for_plan = raw
        child_name = str(raw.get("template") or "").strip()
        child_tpl = None
        if child_name:
            try:
                child_tpl = get_template(child_name)
            except TemplateError:
                child_tpl = None
        member_refs = [str(m) for m in (raw.get("members") or [])]
        if not member_refs and child_tpl is not None:
            try:
                member_refs = _members_from_slots(raw, child_tpl)
            except TemplateError:
                member_refs = []

        # ``at`` 可省略：按子块成员接到的网与运放角色的交集推断。
        if not at and member_refs:
            child_nets = {pin_net.get((r, p.number), "")
                          for r in member_refs
                          for p in by_ref[r].part.pins if r in by_ref}
            child_nets.discard("")
            if amp_in_n_net and amp_in_n_net in child_nets \
                    and amp_out_net and amp_out_net in child_nets:
                at = "feedback"
            elif amp_in_n_net and amp_in_n_net in child_nets:
                at = "in-"
            elif amp_in_p_net and amp_in_p_net in child_nets:
                at = "in+"
            elif amp_out_net and amp_out_net in child_nets:
                at = "out"
            elif amp_net.get(role_pin.get("v_p", ""), "") in child_nets:
                at = "v+"
            elif amp_net.get(role_pin.get("v_n", ""), "") in child_nets:
                at = "v-"

        if child_tpl is not None and child_tpl.topology == "series_parallel":
            if not raw.get("source") and not raw.get("sink"):
                src, sink = _opamp_series_endpoints(
                    member_refs, pin_net,
                    {"out": amp_out_net, "in_n": amp_in_n_net, "in_p": amp_in_p_net},
                )
                # 反馈网络按手工画法：左端接 IN-、右端接 OUT
                if (at == "feedback" and src and sink
                        and {src, sink} == {amp_out_net, amp_in_n_net}):
                    src, sink = amp_in_n_net, amp_out_net
                if src and sink:
                    raw_for_plan = {**raw_for_plan, "source": src, "sink": sink}
            # 分路位挂向输入脚外侧（远离运放中心）：未翻转时 IN- 在上→向上、
            # IN+ 在下→向下；``flip: true`` 后 +/- 互换，方向也跟着换。
            # 做法是把串并联树的源/汇对调，让「靠输入脚那端」落在本体下方或
            # 上方，再用该端端口去对齐输入节点（见下面的 put_exact）。
            if (at in ("shunt+", "shunt-") and raw_for_plan.get("source")
                    and raw_for_plan.get("sink")):
                _role = _OPAMP_AT_ROLE.get(at.replace("shunt", "in"), "")
                _pin_num = role_pin.get(_role, "")
                _pin_xy = amp_pins.get(_pin_num)
                _above = _pin_xy is not None and _pin_xy[1] > amp.y
                if _above:
                    raw_for_plan = {
                        **raw_for_plan,
                        "source": raw_for_plan["sink"],
                        "sink": raw_for_plan["source"],
                    }
            axis = _OPAMP_SERIES_AXIS.get(at)
            if axis and not raw.get("axis"):
                raw_for_plan = {**raw_for_plan, "axis": axis}

        plan = ctx.plan_child(raw_for_plan)
        if raw.get("rotate"):
            plan.fragment.rotate(float(raw["rotate"]))

        if not at:
            at = _opamp_infer_at(plan, amp_net, role_pin)
        if not at:
            at = "below"
            warnings.append(f"运放子块 {plan.label} 未写 at，按默认放在下方")
        side = _opamp_side(at)
        want_dir = (1.0 if at in ("in+", "in-", "left")
                    else (-1.0 if at in ("out", "right") else 0.0))
        if want_dir:
            amp_sig_nets = {n for n in amp_net.values()
                            if n and _role_of(n) == "signal"}
            _face_tap_pins_horizontally(plan, amp_sig_nets, want_dir)
        w, h = plan.width, plan.height

        def port_pt(net, pick):
            pts = list(plan.ports.get(net) or []) if net else []
            return pick(pts) if pts else None

        def put_exact(net, pick, desired) -> bool:
            pt = port_pt(net, pick)
            if pt is None:
                return False
            plan.translate(desired[0] - pt[0], desired[1] - pt[1])
            return True

        def place_free(ideal, side_name) -> bool:
            clear = max(6.0, gap * 0.25)
            # 先以当前位置试一下（可能已由精确摆位放好）
            if not _overlaps(plan.bbox, placed, tol=0.0) and _inside_region(plan.bbox, inner):
                return True
            plan.place = side_name
            return _place_group(plan, ideal, inner, placed, clear)

        def _inside_region(rect, box):
            return (rect[0] >= box[0] - 1e-6 and rect[1] >= box[1] - 1e-6
                    and rect[2] <= box[2] + 1e-6 and rect[3] <= box[3] + 1e-6)

        # 精确摆位（相对运放），先不管分区边界——最后整组平移进分区
        if at in ("in+", "in-"):
            role = _OPAMP_AT_ROLE[at]
            num = role_pin.get(role, "")
            if not num:
                raise TemplateError(
                    f"opamp 子块 {plan.label!r} 指定 at={at}，但 {amp.ref} 这个单元"
                    f"没有对应的 {role} 引脚"
                )
            pin = amp_pins[num]
            ok = put_exact(
                amp_net[num], lambda pts: max(pts, key=lambda p: (p[0], p[1])),
                (pin[0] - gap * _OPAMP_INPUT_SERIES_RATIO, pin[1]),
            )
            if not ok:
                plan.translate((pin[0] - gap) - plan.bbox[2], pin[1] - plan.center[1])
        elif at in ("shunt+", "shunt-"):
            role = _OPAMP_AT_ROLE[at.replace("shunt", "in")]
            num = role_pin.get(role, "")
            if not num:
                raise TemplateError(
                    f"opamp 子块 {plan.label!r} 指定 at={at}，但 {amp.ref} 这个单元"
                    f"没有对应的 {role} 引脚"
                )
            pin = amp_pins[num]
            node_x = pin[0] - gap * _OPAMP_NODE_OFFSET_RATIO
            if pin[1] > amp.y:
                # 输入脚在符号上方：分路件从节点向上挂（flip 后 IN+ 会到上方）
                lift_y = pin[1] + gap * _OPAMP_SHUNT_DROP_RATIO
                ok = put_exact(
                    amp_net[num], lambda pts: min(pts, key=lambda p: (p[1], p[0])),
                    (node_x, lift_y),
                )
                if not ok:
                    plan.translate(node_x - plan.center[0], lift_y - plan.bbox[1])
            else:
                drop_y = pin[1] - gap * _OPAMP_SHUNT_DROP_RATIO
                ok = put_exact(
                    amp_net[num], lambda pts: max(pts, key=lambda p: (p[1], -p[0])),
                    (node_x, drop_y),
                )
                if not ok:
                    plan.translate(node_x - plan.center[0], drop_y - plan.bbox[3])
        elif at == "feedback":
            # 反馈画在 IN- 所在一侧（未翻转时在上方；flip 后 IN- 到下方，反馈也跟到下方）
            inn_pin = amp_pins.get(role_pin.get("in_n", ""))
            fb_sign = 1.0 if inn_pin is None or inn_pin[1] >= amp.y else -1.0
            fb_y = amp.y + fb_sign * gap * _OPAMP_FEEDBACK_Y_RATIO
            plan.translate(amp.x - plan.center[0], fb_y - plan.center[1])
        elif at == "out":
            num = role_pin.get("out", "")
            if not num:
                raise TemplateError(f"运放 {amp.ref} 没有识别到输出引脚")
            pin = amp_pins[num]
            ok = put_exact(
                amp_net[num], lambda pts: min(pts, key=lambda p: (p[0], p[1])),
                (pin[0] + gap * _OPAMP_OUTPUT_SERIES_RATIO, pin[1]),
            )
            if not ok:
                plan.translate((pin[0] + gap * 0.375) - plan.bbox[0],
                               pin[1] - plan.center[1])
        else:
            # v+/v- 与通用方位：贴电源脚 / 就近空位
            role = _OPAMP_AT_ROLE.get(at)
            target_net = ""
            if role:
                num = role_pin.get(role, "")
                if not num:
                    raise TemplateError(
                        f"opamp 子块 {plan.label!r} 指定 at={at}，但 {amp.ref} 这个单元"
                        f"没有对应的 {role} 引脚（电源脚通常只在多单元符号的 .1 单元上）"
                    )
                target_net = amp_net.get(num, "")
                tx, ty = amp_pins[num]
                if role in ("v_p", "v_n"):
                    # 电源脚随翻转换侧：去耦位也跟着换到电源脚所在一侧
                    side = "above" if ty >= amp.y else "below"
            elif side in ("left", "right"):
                tx, ty = amp.x, (amp.y - 20.0)
            else:
                tx, ty = amp.x, amp.y
            if not target_net:
                shared = [n for n in plan.ports
                          if n and n in set(amp_net.values())]
                if len(shared) == 1:
                    target_net = shared[0]
            cxc, cyc = plan.center
            align_delta = 0.0
            aligned = bool(target_net and target_net in plan.ports)
            if aligned:
                pts = plan.ports[target_net]
                if side == "left":
                    _px, py = max(pts, key=lambda p: (p[0], p[1]))
                    align_delta = ty - py
                elif side == "right":
                    _px, py = min(pts, key=lambda p: (p[0], p[1]))
                    align_delta = ty - py
                elif side == "above":
                    px, _py = min(pts, key=lambda p: (p[1], p[0]))
                    align_delta = tx - px
                else:
                    px, _py = max(pts, key=lambda p: (p[1], p[0]))
                    align_delta = tx - px
            if side == "left":
                ideal = (amp.x - 20 - gap - w / 2.0,
                         cyc + align_delta if aligned else ty)
            elif side == "right":
                ideal = (amp.x + 20 + gap + w / 2.0,
                         cyc + align_delta if aligned else ty)
            elif side == "above":
                ix = cxc + align_delta if aligned else tx
                base_y = amp.y + gap
                if role in ("v_p", "v_n"):
                    # 若同侧已有反馈网络等子块，去耦电容垂直外推越过反馈块，绝不横向挤入反馈走线走廊
                    pad_y = max(24.0, gap * 0.35)
                    for b in placed:
                        if b[3] > amp.y and b[0] < ix + w / 2.0 + 16.0 and b[2] > ix - w / 2.0 - 16.0:
                            base_y = max(base_y, b[3] + pad_y)
                ideal = (ix, base_y + h / 2.0)
            else:
                ix = cxc + align_delta if aligned else tx
                base_y = amp.y - gap
                if role in ("v_p", "v_n"):
                    pad_y = max(24.0, gap * 0.35)
                    for b in placed:
                        if b[1] < amp.y and b[0] < ix + w / 2.0 + 16.0 and b[2] > ix - w / 2.0 - 16.0:
                            base_y = min(base_y, b[1] - pad_y)
                ideal = (ix, base_y - h / 2.0)
            if not place_free(ideal, side):
                raise TemplateError(
                    f"opamp 子块 {plan.label!r}（{w:g}×{h:g}）在分区内放不下；"
                    "请放大分区或减少子块数量"
                )

        if at in ("in+", "in-", "shunt+", "shunt-", "feedback", "out"):
            # 精确摆位后若与其它块重叠，退回就近空位（保持电气正确优先）
            if _overlaps(plan.bbox, placed, tol=0.0):
                ideal = (plan.center[0], plan.center[1])
                plan.place = side
                if not _place_group(plan, ideal, inner, placed,
                                    max(10.0, gap * 0.25)):
                    raise TemplateError(
                        f"opamp 子块 {plan.label!r}（{w:g}×{h:g}）在分区内放不下；"
                        "请放大分区或减少子块数量"
                    )

        placed.append(plan.bbox)
        placed_comps.extend(plan.comps)
        for c in plan.comps:
            slot_of[c.ref] = f"{plan.label}|{at}:{_slot_of_entry(plan, c.ref)}"

    # ---- 整组平移：若手工模板的相对布局越出分区，整体挪到能放下的位置
    boxes = [abs_rect(c.bbox, c.x, c.y) for c in placed_comps]
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[2] for b in boxes)
    y1 = max(b[3] for b in boxes)
    dx = dy = 0.0
    if x0 < inner[0]:
        dx = inner[0] - x0
    elif x1 > inner[2]:
        dx = inner[2] - x1
    if y0 < inner[1]:
        dy = inner[1] - y0
    elif y1 > inner[3]:
        dy = inner[3] - y1
    if abs(dx) > 1e-6 or abs(dy) > 1e-6:
        for c in placed_comps:
            c.x += dx
            c.y += dy

    entries: list[dict[str, Any]] = []
    for i, comp in enumerate(placed_comps):
        entries.append({
            "slot": slot_of.get(comp.ref, ""), "index": i, "ref": comp.ref,
            "x": round(comp.x, 2), "y": round(comp.y, 2),
            "rotation": comp.rotation, "mirror": comp.mirror,
        })
    frag = _finalize(placed_comps, entries,
                     [(None, 0, c.ref) for c in placed_comps], pin_net)
    frag.wire_hints = _opamp_follower_hints(amp, placed_comps, pin_net, role_pin)
    frag.warnings = warnings
    return frag


def _slot_of_entry(plan, ref: str) -> str:
    """子块 plan 中某位号在本子块 entries 里的 slot 名。"""
    for e in plan.entries:
        if e.get("ref") == ref:
            return str(e.get("slot") or "")
    return ""


# ---------------------------------------------------------------------------
# 有源滤波器架构：Sallen-Key（SK） / 多重反馈（MFB）
# ---------------------------------------------------------------------------
# 两者都是「一个运放 + 若干两脚件」的固定架构。几何沿用 opamp 模板的相对位置
# 习惯（输入链在左侧同高、分路件竖直、反馈在 IN- 所在一侧），但每个槽位的
# 位置由架构决定，不是逐个手画坐标。
#
# 下面这几个偏移量是**对照用户在 SGM5100_AIG 的 p3 页手工微调后的实际位置**
# 标定的（相对运放锚点 / IN- 引脚，y 取符号「未翻转」朝向；flip 时 y 取反）。
# 改这里就能把模板几何对齐到新的手工画法：
#   SK z4 反馈件：中心在 amp + (-75, +75.3)
#   MFB z3：中心在 amp + (-90, +92)（R613 移到 R612 正上方）
#   MFB z4：中心在 IN- 引脚 + (-88, -43)
#   MFB z5：竖直放在运放上方，中心在 amp + (-40, +72)：轴线对齐运放 IN- 引脚，
#            上边引脚（OUT 端）落在 z3 的水平轴线高度（amp.y + 92 - 20 = amp.y + 72）
_SK_Z4_OFFSET = (-75.0, 75.3)
_SK_FOLLOWER_LOOP_RISE = 100.0   # 跟随器回线在本体上方绕行的最小水平段 y = amp.y + 100
_SK_FOLLOWER_LOOP_CLEARANCE = 30.0   # 回线水平段高于本体顶部的净空
_MFB_Z3_OFFSET = (-90.0, 92.0)
_MFB_Z4_INN_OFFSET = (-88.0, -43.0)
_MFB_Z5_OFFSET = (-40.0, 72.0)
#
# SK（同相输入）：
#   Vin —Z1— 节点A —Z2— IN+，Z3: IN+ 节点 → GND，Z4: 节点A → OUT；
#   可选增益 rf: IN- → OUT，rg: IN- → GND（unity 时 IN- 与 OUT 同网）。
# MFB（反相输入，Rauch）：
#   Vin —Z1— 节点X —Z2— IN-，Z3: 节点X → OUT，Z4: 节点X → GND，
#   Z5: IN- → OUT。
# 低通时 Z 槽里放 R/C 的组合即可；高通把 R、C 对调，模板不用改。


def _filter_pin_nets(comp, pin_net) -> set[str]:
    return {pin_net.get((comp.ref, str(p.number)), "")
            for p in comp.part.pins} - {""}


def _filter_shared_net(comps, pin_net) -> str:
    sets = [_filter_pin_nets(c, pin_net) for c in comps if c is not None]
    if not sets:
        return ""
    common = set.intersection(*sets)
    if not common:
        return ""
    sig = [n for n in common if _role_of(n) == "signal"]
    return sorted(sig or common)[0]


def _filter_other_net(comp, pin_net, exclude: str) -> str:
    for n in sorted(_filter_pin_nets(comp, pin_net)):
        if n != exclude:
            return n
    return ""


def _filter_orient(comp, pin_net, horizontal: bool,
                   sides: dict[str, str]) -> float:
    """按网表选两脚件朝向：让指定网络的引脚落在指定侧（left/right/top/bottom）。"""
    cands = (0.0, 180.0) if horizontal else (90.0, 270.0)
    pins = [str(p.number) for p in comp.part.pins]
    best = None
    for rot in cands:
        offs = rotated_offsets(comp.part, rot, False)
        score = 0
        for n in pins:
            net = pin_net.get((comp.ref, n), "")
            if not net:
                continue
            ox, oy = offs[n]
            if horizontal:
                if net == sides.get("left") and ox < 0:
                    score += 1
                if net == sides.get("right") and ox > 0:
                    score += 1
            else:
                if net == sides.get("top") and oy > 0:
                    score += 1
                if net == sides.get("bottom") and oy < 0:
                    score += 1
        if best is None or score > best[0]:
            best = (score, rot)
    return best[1] if best else cands[0]


def _filter_place(comp, pin_net, cx: float, cy: float, horizontal: bool,
                  sides: dict[str, str]) -> None:
    if len(comp.part.pins) != 2:
        raise TemplateError(
            f"{comp.ref} 有 {len(comp.part.pins)} 个引脚；滤波器模板的 z 槽"
            "只接受两脚无源件（电阻/电容/电感/0Ω）"
        )
    comp.mirror = False
    comp.rotation = _filter_orient(comp, pin_net, horizontal, sides)
    comp.bbox = pin_bbox(comp.part, comp.rotation, comp.mirror)
    _set_center(comp, cx, cy)


def _filter_pin_xy(comp, num: str) -> tuple[float, float] | None:
    """器件某个引脚的绝对坐标（与 design._pin_abs 同口径）。"""
    offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
    hit = offs.get(str(num))
    if hit is None:
        return None
    return (round(comp.x + hit[0], 4), round(comp.y + hit[1], 4))


def _filter_prepare(ctx: SolveContext, default_flip: bool = False):
    tpl = ctx.tpl
    region = ctx.region
    if region is None:
        raise TemplateError(f"{tpl.name} 模板需要 region（分区边界）")
    by_ref = ctx.by_ref
    amp_refs = [r for r in (ctx.grouped.get("amp") or []) if r in by_ref]
    if len(amp_refs) != 1:
        raise TemplateError(
            f"{tpl.name} 模板需要且只需要一个运放（amp 槽）；收到："
            f"{'、'.join(amp_refs) or '无'}"
        )
    amp = by_ref[amp_refs[0]]
    flip_opt = ctx.options.get("flip")
    flip = default_flip if flip_opt is None else bool(flip_opt)
    amp.rotation, amp.mirror = (180.0, True) if flip else (0.0, False)
    amp.bbox = pin_bbox(amp.part, amp.rotation, amp.mirror)
    cx0 = (region.x1 + region.x2) / 2.0
    cy0 = (region.y1 + region.y2) / 2.0
    _set_center(amp, cx0, cy0)
    offs = rotated_offsets(amp.part, amp.rotation, amp.mirror)
    amp_pins = {str(n): (amp.x + ox, amp.y + oy) for n, (ox, oy) in offs.items()}
    nets = merge_net_sources(ctx.net_groups or {}, ctx.nets)
    pin_net = _pin_net_map(nets)
    amp_net = {n: pin_net.get((amp.ref, n), "") for n in amp_pins}
    roles = _opamp_pin_roles(amp.part)
    missing = [r for r in ("in_p", "in_n", "out") if r not in roles]
    if missing:
        detail = "、".join(f"{p.number}={getattr(p, 'name', '')!r}"
                          for p in amp.part.pins)
        raise TemplateError(
            f"运放 {amp.ref} 的引脚无法识别出 {'/'.join(missing)}（引脚：{detail}）"
        )
    role_pin = {r: str(num) for r, num in roles.items() if str(num) in amp_pins}
    return {
        "amp": amp, "pin_net": pin_net, "amp_pins": amp_pins,
        "amp_net": amp_net, "role_pin": role_pin,
    }


def _filter_slot_comps(ctx: SolveContext, required: tuple[str, ...],
                       kind: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for slot in ctx.tpl.placement_order():
        if slot.name == "amp":
            continue
        refs = [r for r in (ctx.grouped.get(slot.name) or []) if r in ctx.by_ref]
        if refs:
            out[slot.name] = ctx.by_ref[refs[0]]
    missing = [s for s in required if s not in out]
    if missing:
        optional = [s.name for s in ctx.tpl.slots
                    if s.name != "amp" and s.name not in required]
        raise TemplateError(
            f"{kind} 模板缺少必需槽位 {'、'.join(missing)}；"
            f"可选槽位：{'、'.join(optional) or '无'}"
        )
    return out


def _filter_finish(ctx: SolveContext, comps: list[Any],
                   slot_of: dict[str, str], pin_net,
                   warnings: list[str] | None = None) -> Fragment:
    region = ctx.region
    inner = (region.x1 + MARGIN, region.y1 + MARGIN,
             region.x2 - MARGIN, region.y2 - MARGIN)
    boxes = [abs_rect(c.bbox, c.x, c.y) for c in comps]
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
    if (x1 - x0) > (inner[2] - inner[0]) or (y1 - y0) > (inner[3] - inner[1]):
        raise TemplateError(
            f"{ctx.tpl.name} 组尺寸 {x1 - x0:g}×{y1 - y0:g} 超出分区可用范围 "
            f"{inner[2] - inner[0]:g}×{inner[3] - inner[1]:g}；请放大分区"
        )
    dx = dy = 0.0
    if x0 < inner[0]:
        dx = inner[0] - x0
    elif x1 > inner[2]:
        dx = inner[2] - x1
    if y0 < inner[1]:
        dy = inner[1] - y0
    elif y1 > inner[3]:
        dy = inner[3] - y1
    if abs(dx) > 1e-6 or abs(dy) > 1e-6:
        for c in comps:
            c.x += dx
            c.y += dy
    entries = []
    for i, c in enumerate(comps):
        entries.append({
            "slot": slot_of.get(c.ref, ""), "index": i, "ref": c.ref,
            "x": round(c.x, 2), "y": round(c.y, 2),
            "rotation": c.rotation, "mirror": c.mirror,
        })
    frag = _finalize(comps, entries, [(None, 0, c.ref) for c in comps], pin_net)
    frag.warnings = list(warnings or [])
    return frag


@register_topology("sk_filter")
def _layout_sk_filter(ctx: SolveContext) -> Fragment:
    # SK 常用画法：同相端 + 在上、反相端 - 在下（运放上下翻转）。
    # 组上显式写 flip: false 可恢复 + 在下、- 在上。
    p = _filter_prepare(ctx, default_flip=True)
    amp = p["amp"]
    pin_net = p["pin_net"]
    amp_pins = p["amp_pins"]
    amp_net = p["amp_net"]
    role_pin = p["role_pin"]
    sc = _filter_slot_comps(ctx, ("z1", "z2", "z3", "z4"), "Sallen-Key")
    z1, z2, z3, z4 = sc["z1"], sc["z2"], sc["z3"], sc["z4"]
    rf, rg = sc.get("rf"), sc.get("rg")

    in_p = amp_pins[role_pin["in_p"]]
    in_n = amp_pins[role_pin["in_n"]]
    inp_net = amp_net.get(role_pin["in_p"], "")
    inn_net = amp_net.get(role_pin["in_n"], "")
    out_net = amp_net.get(role_pin["out"], "")
    s_fb = 1.0 if in_n[1] > amp.y else -1.0     # IN-/反馈在哪一侧

    node_a = _filter_shared_net([z1, z2, z4], pin_net) \
        or _filter_shared_net([z1, z2], pin_net)
    vin_net = _filter_other_net(z1, pin_net, node_a)
    z4_left = node_a or _filter_other_net(z4, pin_net, out_net)
    z4_right = out_net if out_net in _filter_pin_nets(z4, pin_net) \
        else _filter_other_net(z4, pin_net, z4_left)
    z3_far = _filter_other_net(z3, pin_net, inp_net)

    # 输入链：IN+ 左侧同高，z2 靠运放、z1 在更左
    _filter_place(z2, pin_net, in_p[0] - 50.0, in_p[1], True,
                  {"left": node_a, "right": inp_net})
    _filter_place(z1, pin_net, in_p[0] - 120.0, in_p[1], True,
                  {"left": vin_net, "right": node_a})
    # 分路件：从 IN+ 节点**向下**挂到 GND（参考 SK 通用拓扑：Z3 竖直接地，
    # 与运放是否翻转无关）
    _filter_place(z3, pin_net, in_p[0] - 20.0, in_p[1] - 35.0, False,
                  {"top": inp_net, "bottom": z3_far})
    # 反馈件：固定在运放**上方**，水平跨过顶部（参考通用拓扑：Z4 从节点A 到 OUT）。
    # 中心偏移按 p3 页手工微调后的位置标定（有 rf 增益网络时再向上让 15）
    _z4_dx, _z4_dy = _SK_Z4_OFFSET
    if rf is not None:
        _z4_dy += 15.0
    fb_y = amp.y + _z4_dy
    fb_x = amp.x + _z4_dx
    _filter_place(z4, pin_net, fb_x, fb_y, True,
                  {"left": z4_left, "right": z4_right})
    if rf is not None:
        _filter_place(rf, pin_net, amp.x, amp.y + s_fb * 80.0, True,
                      {"left": inn_net, "right": out_net})
    if rg is not None:
        rg_far = _filter_other_net(rg, pin_net, inn_net)
        # IN- 在下（翻转）时 Z3 也从输入节点向下挂，同一列会撞：rg 往左让开
        rg_dx = 80.0 if s_fb < 0 else 20.0
        _filter_place(
            rg, pin_net, in_n[0] - rg_dx, in_n[1] + s_fb * 35.0, False,
            ({"top": rg_far, "bottom": inn_net} if s_fb > 0
             else {"top": inn_net, "bottom": rg_far}))

    comps = [amp]
    slot_of: dict[str, str] = {amp.ref: "amp"}
    for name, comp in (("z1", z1), ("z2", z2), ("z3", z3), ("z4", z4),
                       ("rf", rf), ("rg", rg)):
        if comp is None:
            continue
        comps.append(comp)
        slot_of[comp.ref] = name
    warnings: list[str] = []
    if inp_net and inp_net not in _filter_pin_nets(z2, pin_net):
        warnings.append(
            f"Sallen-Key 提示：{z2.ref}（z2）没有接到运放 IN+ 网络 {inp_net!r}；"
            "请确认 z2 分配是否正确")
    frag = _filter_finish(ctx, comps, slot_of, pin_net, warnings)

    # 单位增益跟随器（IN- 与 OUT 同一网）：回线从运放本体**上方**绕行，
    # 从 OUT 向上到本体顶部以上，再沿本体上方水平回来接入 IN-，不横穿
    # 运放符号。只有在 z4 存在时做（没有反馈件占住顶部通道）。
    if (inn_net and out_net and inn_net == out_net
            and z4 is not None):
        out_num = role_pin.get("out", "")
        inn_num = role_pin.get("in_n", "")
        out_xy = _filter_pin_xy(amp, out_num)
        inn_xy = _filter_pin_xy(amp, inn_num)
        z4_out_num = next(
            (str(p.number) for p in z4.part.pins
             if pin_net.get((z4.ref, str(p.number))) == out_net), "")
        z4_out_xy = _filter_pin_xy(z4, z4_out_num) if z4_out_num else None
        if out_xy and inn_xy and z4_out_xy:
            body = body_bbox(amp.part, amp.rotation, amp.mirror)
            body_top = abs_rect(body, amp.x, amp.y)[3] if body else max(
                out_xy[1], inn_xy[1])
            loop_y = round(max(amp.y + _SK_FOLLOWER_LOOP_RISE,
                               body_top + _SK_FOLLOWER_LOOP_CLEARANCE), 2)
            # 回线从 OUT 向上、沿本体上方水平走到 IN- 外侧，再向下接入 IN-。
            # IN- 与 IN+ 在翻转符号上同一列；从 IN- 列直接向下会穿过 IN+ 引脚，
            # 因此垂直段落在 IN- 引脚左侧 8 单位，最后水平接入 IN-。
            rise_x = round(min(out_xy[0], inn_xy[0]) - 8.0, 2)
            loop = [out_xy, (out_xy[0], loop_y),
                    (rise_x, loop_y), (rise_x, inn_xy[1]), inn_xy]
            # z4 的输出引脚也是 OUT 网：从反馈件引脚接到 OUT 顶部/侧边，
            # 使 hint 覆盖整张 OUT 网；不会与 loop 相交成冗余线。
            z4_path = [(z4_out_xy[0], z4_out_xy[1]),
                       (out_xy[0], z4_out_xy[1]), out_xy]
            frag.wire_hints[out_net] = [z4_path, loop]
    return frag


def _buck_pin_xy_of_net(comp, pin_net: dict[tuple[str, str], str], net: str) -> tuple[float, float] | None:
    for p in comp.part.pins:
        if pin_net.get((comp.ref, str(p.number))) == net:
            return _filter_pin_xy(comp, str(p.number))
    return None


def _buck_place_by_pin(
    comp,
    pin_net: dict[tuple[str, str], str],
    horizontal: bool,
    sides: dict[str, str],
    anchor_side: str,
    anchor_xy: tuple[float, float],
) -> dict[str, tuple[float, float]]:
    """按精确目标引脚坐标放置两脚件，兼容任意引脚跨距与偏置原点。"""
    _filter_place(comp, pin_net, anchor_xy[0], anchor_xy[1], horizontal, sides)
    offs = rotated_offsets(comp.part, comp.rotation, comp.mirror)
    pts = [(comp.x + ox, comp.y + oy) for ox, oy in offs.values()]
    if anchor_side == "left":
        cur = min(pts, key=lambda p: (p[0], p[1]))
    elif anchor_side == "right":
        cur = max(pts, key=lambda p: (p[0], p[1]))
    elif anchor_side == "top":
        cur = max(pts, key=lambda p: (p[1], p[0]))
    else:
        cur = min(pts, key=lambda p: (p[1], p[0]))
    comp.x = round(comp.x + (anchor_xy[0] - cur[0]), 4)
    comp.y = round(comp.y + (anchor_xy[1] - cur[1]), 4)
    offs2 = rotated_offsets(comp.part, comp.rotation, comp.mirror)
    pts2 = [(round(comp.x + ox, 4), round(comp.y + oy, 4)) for ox, oy in offs2.values()]
    return {
        "left": min(pts2, key=lambda p: (p[0], p[1])),
        "right": max(pts2, key=lambda p: (p[0], p[1])),
        "top": max(pts2, key=lambda p: (p[1], p[0])),
        "bottom": min(pts2, key=lambda p: (p[1], p[0])),
    }


@register_topology("buck_converter")
def _layout_buck_converter(ctx: SolveContext) -> Fragment:
    """Buck 开关电源左→右功率流布局求解器（生成元件位姿与主干 wire_hints）。"""
    region = ctx.region
    if region is None:
        raise TemplateError("buck_converter 模板需要 region（分区边界）")
    by_ref = ctx.by_ref
    roles = ctx.options.get("buck_roles") or {}
    if not isinstance(roles, dict):
        roles = {}
    chip_ref = str(roles.get("chip") or "")
    chip_refs = [chip_ref] if chip_ref in by_ref else [
        r for r in (ctx.grouped.get("chip") or []) if r in by_ref
    ]
    if not chip_refs and by_ref:
        chip_refs = [max(by_ref.values(), key=lambda c: (len(c.part.pins), c.ref)).ref]
    if len(chip_refs) != 1:
        raise TemplateError(
            f"buck_converter 模板需要且只需要一颗主芯片（chip 槽）；收到：{'、'.join(chip_refs) or '无'}"
        )
    chip = by_ref[chip_refs[0]]
    chip.rotation, chip.mirror = 0.0, False
    chip.bbox = pin_bbox(chip.part, 0.0, False)
    cx0 = round((region.x1 + region.x2) / 2.0 / 5.0) * 5.0
    cy0 = round((region.y1 + region.y2) / 2.0 / 5.0) * 5.0
    _set_center(chip, cx0, cy0)

    nets = merge_net_sources(ctx.net_groups or {}, ctx.nets)
    pin_net = _pin_net_map(nets)

    offs = rotated_offsets(chip.part, 0.0, False)
    chip_pins = {str(n): (round(chip.x + ox, 4), round(chip.y + oy, 4)) for n, (ox, oy) in offs.items()}
    rx = max(xy[0] for xy in chip_pins.values())
    lx = min(xy[0] for xy in chip_pins.values())
    mid_x = (lx + rx) / 2.0

    def _chip_pins_for_net(net_name: str, prefer_side: str = "") -> list[tuple[str, tuple[float, float]]]:
        hits = [
            (num, xy) for num, xy in chip_pins.items()
            if net_name and pin_net.get((chip.ref, num)) == net_name
        ]
        if prefer_side == "right":
            rs = [h for h in hits if h[1][0] >= mid_x]
            if rs:
                hits = rs
        elif prefer_side == "left":
            ls = [h for h in hits if h[1][0] <= mid_x]
            if ls:
                hits = ls
        hits.sort(key=lambda h: (-h[1][1], h[0]))
        return hits

    vin_net = str(roles.get("vin_net") or "")
    sw_net = str(roles.get("sw_net") or "")
    vout_net = str(roles.get("vout_net") or "")
    bst_net = str(roles.get("bst_net") or "")
    fb_net = str(roles.get("fb_net") or "")
    vcc_net = str(roles.get("vcc_net") or "")
    gnd_net = str(roles.get("gnd_net") or "GND")

    placed_comps: list[Any] = [chip]
    placed_refs: set[str] = {chip.ref}
    slot_of: dict[str, str] = {chip.ref: "chip"}
    warnings: list[str] = []

    # ---- 1. 右侧功率通道：BST 自举 + SW 汇流 + 功率电感 L + FB 分压 + Cout 并联排 ----
    sw_hits = _chip_pins_for_net(sw_net, prefer_side="right")
    y_sw_top = sw_hits[0][1][1] if sw_hits else round(chip.y + 30.0, 4)
    sw_bus_x = round(rx + 12.0, 4)

    # 1a. BST 自举支路（支持 [Cbst] 或 [Rbst, Cbst] 串联）
    bst_refs = [r for r in (roles.get("bst_series") or []) if r in by_ref and r not in placed_refs]
    bst_hits = _chip_pins_for_net(bst_net, prefer_side="right")
    y_bst = bst_hits[0][1][1] if bst_hits else round(y_sw_top + 20.0, 4)
    if y_bst <= y_sw_top + 10.0:
        y_bst = round(y_sw_top + 20.0, 4)
    bst_drop_x = sw_bus_x
    if bst_refs:
        cur_x = round(sw_bus_x + 20.0, 4)
        prev_net = bst_net
        for idx_b, bref in enumerate(bst_refs):
            bcomp = by_ref[bref]
            bnets = [pin_net.get((bref, str(p.number)), "") for p in bcomp.part.pins]
            other_n = next((n for n in bnets if n != prev_net), sw_net)
            if idx_b == len(bst_refs) - 1 and sw_net in bnets:
                other_n = sw_net
            pts_b = _buck_place_by_pin(
                bcomp, pin_net, True, {"left": prev_net, "right": other_n},
                "left", (cur_x, y_bst),
            )
            placed_comps.append(bcomp)
            placed_refs.add(bref)
            slot_of[bref] = f"bst#{idx_b}"
            bst_drop_x = pts_b["right"][0]
            cur_x = round(bst_drop_x + 15.0, 4)
            prev_net = other_n

    # 1b. 可选异步 Buck 续流二极管（SW <-> GND）
    # 放在 rx + 48（sw_bus_x + 36），在芯片右侧 GND 旗标与二极管之间留出干净竖向走廊供 FB 绕底回芯
    diode_ref = str(roles.get("catch_diode") or "")
    diode_comp = by_ref.get(diode_ref) if (diode_ref and diode_ref not in placed_refs) else None
    if diode_comp is not None and len(diode_comp.part.pins) == 2:
        diode_x = round(sw_bus_x + 36.0, 4)
        _buck_place_by_pin(
            diode_comp, pin_net, False, {"top": sw_net, "bottom": gnd_net},
            "top", (diode_x, y_sw_top),
        )
        placed_comps.append(diode_comp)
        placed_refs.add(diode_ref)
        slot_of[diode_ref] = "catch_diode"

    # 1c. 功率电感 L（水平对齐 y_sw_top）
    ind_ref = str(roles.get("inductor") or "")
    ind_comp = by_ref.get(ind_ref) if (ind_ref and ind_ref not in placed_refs) else None
    l_left_x = round(max(bst_drop_x + 20.0, sw_bus_x + 40.0), 4)
    if diode_comp is not None:
        l_left_x = round(max(l_left_x, sw_bus_x + 68.0), 4)
    l_right_x = round(l_left_x + 40.0, 4)
    if ind_comp is not None and len(ind_comp.part.pins) == 2:
        pts_l = _buck_place_by_pin(
            ind_comp, pin_net, True, {"left": sw_net, "right": vout_net},
            "left", (l_left_x, y_sw_top),
        )
        l_right_x = pts_l["right"][0]
        placed_comps.append(ind_comp)
        placed_refs.add(ind_ref)
        slot_of[ind_ref] = "inductor"

    # 1d. 反馈分压（FB_TOP + FB_BOT + 可选前馈电容 Cff），紧跟电感右端，FB 直回芯片 FB 脚
    fb_top_ref = str(roles.get("fb_top") or "")
    fb_bot_ref = str(roles.get("fb_bot") or "")
    fb_cff_ref = str(roles.get("fb_cff") or "")
    fb_x = round(l_right_x + 35.0, 4)
    fb_right_edge = l_right_x
    fb_top_comp = by_ref.get(fb_top_ref) if (fb_top_ref and fb_top_ref not in placed_refs) else None
    fb_bot_comp = by_ref.get(fb_bot_ref) if (fb_bot_ref and fb_bot_ref not in placed_refs) else None
    fb_cff_comp = by_ref.get(fb_cff_ref) if (fb_cff_ref and fb_cff_ref not in placed_refs) else None
    if fb_top_comp is not None and len(fb_top_comp.part.pins) == 2:
        pts_ft = _buck_place_by_pin(
            fb_top_comp, pin_net, False, {"top": vout_net, "bottom": fb_net},
            "top", (fb_x, y_sw_top),
        )
        placed_comps.append(fb_top_comp)
        placed_refs.add(fb_top_ref)
        slot_of[fb_top_ref] = "fb_top"
        fb_right_edge = fb_x
        if fb_cff_comp is not None and len(fb_cff_comp.part.pins) == 2:
            cff_x = round(fb_x + 30.0, 4)
            _buck_place_by_pin(
                fb_cff_comp, pin_net, False, {"top": vout_net, "bottom": fb_net},
                "top", (cff_x, y_sw_top),
            )
            placed_comps.append(fb_cff_comp)
            placed_refs.add(fb_cff_ref)
            slot_of[fb_cff_ref] = "fb_cff"
            fb_right_edge = cff_x
        if fb_bot_comp is not None and len(fb_bot_comp.part.pins) == 2:
            fb_bot_top_y = round(pts_ft["bottom"][1] - 10.0, 4)
            _buck_place_by_pin(
                fb_bot_comp, pin_net, False, {"top": fb_net, "bottom": gnd_net},
                "top", (fb_x, fb_bot_top_y),
            )
            placed_comps.append(fb_bot_comp)
            placed_refs.add(fb_bot_ref)
            slot_of[fb_bot_ref] = "fb_bot"

    # 1e. 输出滤波电容并联排（Cout1..N）：顶脚齐平 y_sw_top，排在 FB 分压右侧
    cout_refs = [r for r in (roles.get("cout") or []) if r in by_ref and r not in placed_refs]
    cout_x = round(fb_right_edge + 40.0, 4)
    for idx_co, cref in enumerate(cout_refs):
        ccomp = by_ref[cref]
        if len(ccomp.part.pins) != 2:
            continue
        _buck_place_by_pin(
            ccomp, pin_net, False, {"top": vout_net, "bottom": gnd_net},
            "top", (cout_x, y_sw_top),
        )
        placed_comps.append(ccomp)
        placed_refs.add(cref)
        slot_of[cref] = f"cout#{idx_co}"
        cout_x = round(cout_x + 35.0, 4)

    # 1f. 右侧状态上拉（PGOOD/PG）：对齐引脚水平直出
    pgood_items = list(roles.get("pgood_pulls") or [])
    for idx_pg, pg in enumerate(pgood_items):
        pref = str(pg.get("ref") or "")
        pnum = str(pg.get("pin_num") or "")
        pnet = str(pg.get("pin_net") or "")
        pull_net = str(pg.get("pull_net") or "")
        if pref not in by_ref or pref in placed_refs or pnum not in chip_pins:
            continue
        pcomp = by_ref[pref]
        if len(pcomp.part.pins) != 2:
            continue
        py = chip_pins[pnum][1]
        _buck_place_by_pin(
            pcomp, pin_net, True, {"left": pnet, "right": pull_net},
            "left", (round(rx + 36.0, 4), py),
        )
        placed_comps.append(pcomp)
        placed_refs.add(pref)
        slot_of[pref] = f"pgood#{idx_pg}"

    # ---- 2. 左侧功率输入级：VCC 旁路 + VIN 汇流 + Cin 输入电容排 ----
    vin_hits = _chip_pins_for_net(vin_net, prefer_side="left")
    y_vin_top = vin_hits[0][1][1] if vin_hits else round(chip.y + 40.0, 4)
    vin_bus_x = round(lx - 12.0, 4)

    # 若芯片左侧存在控制支路且最高控制脚位于 Cin 垂向占用带内（小封装 5~9 脚 Buck 常见），
    # 将 Cin 母线整体上抬至最高控制脚上方 60 单位（底脚留足 20 单位净空供 GND 旗标与控制线），
    # 彻底避免 Cin 压住 EN/FREQ/COMP 器件或阻挡出线。
    ctrl_branches = list(roles.get("ctrl_branches") or [])
    ctrl_ys = [
        chip_pins[str(br.get("pin_num") or "")][1]
        for br in ctrl_branches
        if str(br.get("pin_num") or "") in chip_pins
    ]
    y_cin_top = y_vin_top
    if ctrl_ys and (y_vin_top - 40.0) < (max(ctrl_ys) + 10.0):
        y_cin_top = round(max(y_vin_top, max(ctrl_ys) + 60.0), 4)

    # 2a. VCC/VREG 内部 LDO 旁路电容：在 Cin 母线上方 20 单位处水平放置，绝不与 Cin 干涉
    vcc_refs = [r for r in (roles.get("vcc_caps") or []) if r in by_ref and r not in placed_refs]
    vcc_hits = _chip_pins_for_net(vcc_net, prefer_side="left")
    y_vcc = vcc_hits[0][1][1] if vcc_hits else round(y_cin_top + 10.0, 4)
    vcc_cap_y = round(max(y_vcc, y_cin_top + 20.0), 4)
    if vcc_refs:
        vcc_rx = round(vin_bus_x - 18.0, 4)
        for idx_v, vref in enumerate(vcc_refs):
            vcomp = by_ref[vref]
            if len(vcomp.part.pins) != 2:
                continue
            _buck_place_by_pin(
                vcomp, pin_net, True, {"right": vcc_net, "left": gnd_net},
                "right", (vcc_rx, round(vcc_cap_y + idx_v * 25.0, 4)),
            )
            placed_comps.append(vcomp)
            placed_refs.add(vref)
            slot_of[vref] = f"vcc_cap#{idx_v}"

    # 2b. 输入电容并联排（Cin）：顶脚齐平 y_cin_top，从右向左依次排开（小容值高频电容最贴近 VIN）
    cin_refs = [r for r in (roles.get("cin") or []) if r in by_ref and r not in placed_refs]
    cin_x = round(vin_bus_x - 33.0, 4)
    for idx_ci, cref in enumerate(cin_refs):
        ccomp = by_ref[cref]
        if len(ccomp.part.pins) != 2:
            continue
        _buck_place_by_pin(
            ccomp, pin_net, False, {"top": vin_net, "bottom": gnd_net},
            "top", (cin_x, y_cin_top),
        )
        placed_comps.append(ccomp)
        placed_refs.add(cref)
        slot_of[cref] = f"cin#{idx_ci}"
        cin_x = round(cin_x - 35.0, 4)

    # ---- 3. 左侧控制信号（SS / EN / MODE / COMP）：由下而上阶梯排布，数学保证 0 交叉 ----
    ctrl_branches.sort(key=lambda b: chip_pins.get(str(b.get("pin_num") or ""), (0.0, 0.0))[1])
    ctrl_x = round(lx - 35.0, 4)
    for idx_c, br in enumerate(ctrl_branches):
        pnum = str(br.get("pin_num") or "")
        pnet = str(br.get("pin_net") or "")
        kind = str(br.get("kind") or "")
        if pnum not in chip_pins:
            continue
        py = chip_pins[pnum][1]
        if kind == "shunt":
            sref = str(br.get("bot_ref") or "")
            if sref in by_ref and sref not in placed_refs and len(by_ref[sref].part.pins) == 2:
                _buck_place_by_pin(
                    by_ref[sref], pin_net, False, {"top": pnet, "bottom": gnd_net},
                    "top", (ctrl_x, py),
                )
                placed_comps.append(by_ref[sref])
                placed_refs.add(sref)
                slot_of[sref] = f"ctrl_shunt#{idx_c}"
                ctrl_x = round(ctrl_x - 55.0, 4)
        elif kind == "series_shunt":
            tref = str(br.get("top_ref") or "")
            bref = str(br.get("bot_ref") or "")
            mnet = str(br.get("mid_net") or "")
            if (tref in by_ref and bref in by_ref
                    and tref not in placed_refs and bref not in placed_refs
                    and len(by_ref[tref].part.pins) == 2 and len(by_ref[bref].part.pins) == 2):
                has_above_ctrl = any(
                    chip_pins.get(str(ob.get("pin_num") or ""), (0.0, -1e9))[1] > py + 0.5
                    for ob in ctrl_branches
                )
                top_y = round(py - 15.0, 4) if has_above_ctrl else py
                pts_r1 = _buck_place_by_pin(
                    by_ref[tref], pin_net, False, {"top": pnet, "bottom": mnet},
                    "top", (ctrl_x, top_y),
                )
                _buck_place_by_pin(
                    by_ref[bref], pin_net, False, {"top": mnet, "bottom": gnd_net},
                    "top", (ctrl_x, round(pts_r1["bottom"][1] - 10.0, 4)),
                )
                placed_comps.extend([by_ref[tref], by_ref[bref]])
                placed_refs.update([tref, bref])
                slot_of[tref] = f"ctrl_rc_top#{idx_c}"
                slot_of[bref] = f"ctrl_rc_bot#{idx_c}"
                ctrl_x = round(ctrl_x - 55.0, 4)
        elif kind == "divider":
            tref = str(br.get("top_ref") or "")
            bref = str(br.get("bot_ref") or "")
            tnet = str(br.get("top_net") or "")
            if (tref in by_ref and bref in by_ref
                    and tref not in placed_refs and bref not in placed_refs
                    and len(by_ref[tref].part.pins) == 2 and len(by_ref[bref].part.pins) == 2):
                # 若上方还有更高控制脚（如 MODE 在 EN 上方 10 单位），将分压电阻下沉 15 单位，
                # 给上方水平控制线留出充裕的本体净空，彻底杜绝绕顶交叉。
                has_above_ctrl = any(
                    chip_pins.get(str(ob.get("pin_num") or ""), (0.0, -1e9))[1] > py + 0.5
                    for ob in ctrl_branches
                )
                div_y = round(py - 15.0, 4) if has_above_ctrl else py
                _buck_place_by_pin(
                    by_ref[bref], pin_net, False, {"top": pnet, "bottom": gnd_net},
                    "top", (ctrl_x, div_y),
                )
                pts_top = _buck_place_by_pin(
                    by_ref[tref], pin_net, True, {"right": pnet, "left": tnet},
                    "right", (round(ctrl_x - 15.0, 4), div_y),
                )
                placed_comps.extend([by_ref[bref], by_ref[tref]])
                placed_refs.update([bref, tref])
                slot_of[bref] = f"ctrl_div_bot#{idx_c}"
                slot_of[tref] = f"ctrl_div_top#{idx_c}"
                ctrl_x = round(pts_top["left"][0] - 40.0, 4)
        elif kind == "pull":
            tref = str(br.get("top_ref") or "")
            tnet = str(br.get("top_net") or "")
            if tref in by_ref and tref not in placed_refs and len(by_ref[tref].part.pins) == 2:
                pts_p = _buck_place_by_pin(
                    by_ref[tref], pin_net, True, {"right": pnet, "left": tnet},
                    "right", (ctrl_x, py),
                )
                placed_comps.append(by_ref[tref])
                placed_refs.add(tref)
                slot_of[tref] = f"ctrl_pull#{idx_c}"
                ctrl_x = round(pts_p["left"][0] - 35.0, 4)

    # 兜底：若调用方把额外器件也放进了本组 members，沿下方整齐补排，避免遗漏
    leftover = [c for c in by_ref.values() if c.ref not in placed_refs]
    if leftover:
        bx = round(chip.x - 60.0, 4)
        by = round(min(xy[1] for xy in chip_pins.values()) - 70.0, 4)
        for idx_l, lcomp in enumerate(leftover):
            lcomp.rotation, lcomp.mirror = 0.0, False
            lcomp.bbox = pin_bbox(lcomp.part, 0.0, False)
            _set_center(lcomp, bx + idx_l * 55.0, by)
            placed_comps.append(lcomp)
            placed_refs.add(lcomp.ref)
            slot_of[lcomp.ref] = f"extra#{idx_l}"

    frag = _filter_finish(ctx, placed_comps, slot_of, pin_net, warnings)

    # ---- 4. 按落位后的最终精确坐标生成干净的正交 wire_hints ----
    final_chip_pins = {
        str(p.number): _filter_pin_xy(chip, str(p.number))
        for p in chip.part.pins
    }
    final_rx = max(xy[0] for xy in final_chip_pins.values() if xy is not None)
    final_lx = min(xy[0] for xy in final_chip_pins.values() if xy is not None)
    final_mid_x = (final_lx + final_rx) / 2.0

    def _final_chip_pins_for(net_name: str, prefer_side: str = "") -> list[tuple[float, float]]:
        pts = [
            xy for num, xy in final_chip_pins.items()
            if xy is not None and net_name and pin_net.get((chip.ref, num)) == net_name
        ]
        if prefer_side == "right":
            rs = [p for p in pts if p[0] >= final_mid_x]
            if rs:
                pts = rs
        elif prefer_side == "left":
            ls = [p for p in pts if p[0] <= final_mid_x]
            if ls:
                pts = ls
        pts.sort(key=lambda p: -p[1])
        return pts

    # 4a. SW 功率主干（同侧多脚汇流条 + 电感直连 + BST 支路垂直落点 + 可选续流二极管）
    sw_pts = _final_chip_pins_for(sw_net, prefer_side="right")
    if sw_net and sw_pts and ind_comp is not None:
        ind_sw_xy = _buck_pin_xy_of_net(ind_comp, pin_net, sw_net)
        if ind_sw_xy is not None:
            bus_x = round(final_rx + 12.0, 4)
            top_y = sw_pts[0][1]
            bot_y = sw_pts[-1][1]
            paths: list[list[tuple[float, float]]] = []
            for pxy in sw_pts:
                paths.append([pxy, (bus_x, pxy[1])])
            if len(sw_pts) >= 2:
                paths.append([(bus_x, bot_y), (bus_x, top_y)])
            paths.append([(bus_x, top_y), ind_sw_xy])
            if bst_refs:
                bst_sw_xy = _buck_pin_xy_of_net(by_ref[bst_refs[-1]], pin_net, sw_net)
                if bst_sw_xy is not None:
                    paths.append([bst_sw_xy, (bst_sw_xy[0], top_y)])
            if diode_comp is not None:
                d_sw_xy = _buck_pin_xy_of_net(diode_comp, pin_net, sw_net)
                if d_sw_xy is not None and abs(d_sw_xy[1] - top_y) > 0.1:
                    paths.append([d_sw_xy, (d_sw_xy[0], top_y)])
            frag.wire_hints[sw_net] = paths

    # 4b. BST 自举支路直连
    bst_pts = _final_chip_pins_for(bst_net, prefer_side="right")
    if bst_net and bst_pts and bst_refs:
        first_bst_xy = _buck_pin_xy_of_net(by_ref[bst_refs[0]], pin_net, bst_net)
        if first_bst_xy is not None:
            frag.wire_hints[bst_net] = [[bst_pts[0], first_bst_xy]]
        if len(bst_refs) >= 2:
            for a_ref, b_ref in zip(bst_refs, bst_refs[1:]):
                a_nets = {pin_net.get((a_ref, str(p.number)), "") for p in by_ref[a_ref].part.pins}
                b_nets = {pin_net.get((b_ref, str(p.number)), "") for p in by_ref[b_ref].part.pins}
                mid_ns = (a_nets & b_nets) - {"", sw_net, bst_net, gnd_net}
                for mn in sorted(mid_ns):
                    pa = _buck_pin_xy_of_net(by_ref[a_ref], pin_net, mn)
                    pb = _buck_pin_xy_of_net(by_ref[b_ref], pin_net, mn)
                    if pa and pb:
                        frag.wire_hints[mn] = [[pa, pb]]

    # 4c. FB 反馈回路直回芯片 FB 脚（异步 Buck 存在续流二极管时从二极管下方干净绕行，0 穿体 0 交叉）
    fb_pts = _final_chip_pins_for(fb_net, prefer_side="right")
    if fb_net and fb_pts and fb_top_comp is not None and fb_bot_comp is not None:
        ft_xy = _buck_pin_xy_of_net(fb_top_comp, pin_net, fb_net)
        fb_xy = _buck_pin_xy_of_net(fb_bot_comp, pin_net, fb_net)
        if ft_xy and fb_xy:
            jog_x = round(ft_xy[0] - 15.0, 4)
            if diode_comp is not None:
                d_bot_xy = _buck_pin_xy_of_net(diode_comp, pin_net, gnd_net)
                d_bot_y = d_bot_xy[1] if d_bot_xy is not None else round(fb_pts[0][1] - 30.0, 4)
                right_gnd_pts = _final_chip_pins_for(gnd_net, prefer_side="right")
                gnd_min_y = min((p[1] for p in right_gnd_pts), default=d_bot_y)
                under_y = round(min(d_bot_y - 35.0, gnd_min_y - 25.0, ft_xy[1] - 35.0), 4)
                fb_drop_x = round(final_rx + 28.0, 4)
                fpaths = [
                    [fb_pts[0], (fb_drop_x, fb_pts[0][1]), (fb_drop_x, under_y),
                     (jog_x, under_y), (jog_x, ft_xy[1]), ft_xy],
                    [ft_xy, fb_xy],
                ]
            else:
                fpaths = [
                    [fb_pts[0], (jog_x, fb_pts[0][1]), (jog_x, ft_xy[1]), ft_xy],
                    [ft_xy, fb_xy],
                ]
            if fb_cff_comp is not None:
                cff_xy = _buck_pin_xy_of_net(fb_cff_comp, pin_net, fb_net)
                if cff_xy:
                    fpaths.append([ft_xy, cff_xy])
            frag.wire_hints[fb_net] = fpaths

    # 4d. VOUT 输出母线（当 vout_net 不在 flag_templates 时由 hint 直连；在 flag_templates 时由 _route_power 合并）
    if vout_net and ind_comp is not None:
        vout_pts: list[tuple[float, float]] = []
        for cref_v in [ind_ref, fb_top_ref, fb_cff_ref] + cout_refs:
            if cref_v and cref_v in placed_refs:
                xy_v = _buck_pin_xy_of_net(by_ref[cref_v], pin_net, vout_net)
                if xy_v is not None:
                    vout_pts.append(xy_v)
        if len(vout_pts) >= 2:
            vout_pts.sort(key=lambda p: p[0])
            frag.wire_hints[vout_net] = [[vout_pts[0], vout_pts[-1]]]

    # 4e. VIN 输入母线（同侧多脚汇流条 + Cin 顶脚水平母线；远端 EN 上拉脚自动走网名标签）
    vin_pts = _final_chip_pins_for(vin_net, prefer_side="left")
    if vin_net and vin_pts and cin_refs:
        vbus_x = round(final_lx - 12.0, 4)
        vtop_y = vin_pts[0][1]
        vbot_y = vin_pts[-1][1]
        cin_top_pts = [
            xy for cr in cin_refs
            if (xy := _buck_pin_xy_of_net(by_ref[cr], pin_net, vin_net)) is not None
        ]
        if cin_top_pts:
            leftmost_x = min(p[0] for p in cin_top_pts)
            cin_top_y = cin_top_pts[0][1]
            vpaths: list[list[tuple[float, float]]] = []
            for pxy in vin_pts:
                vpaths.append([pxy, (vbus_x, pxy[1])])
            bus_top_y = max(vtop_y, cin_top_y)
            bus_bot_y = min(vbot_y, cin_top_y)
            if abs(bus_top_y - bus_bot_y) > 0.1:
                vpaths.append([(vbus_x, bus_bot_y), (vbus_x, bus_top_y)])
            vpaths.append([(vbus_x, cin_top_y), (leftmost_x, cin_top_y)])
            frag.wire_hints[vin_net] = vpaths

    # 4f. VCC 旁路直连（远端 MODE/PGOOD 上拉自动走网名标签）
    vcc_pts = _final_chip_pins_for(vcc_net, prefer_side="left")
    if vcc_net and vcc_pts and vcc_refs:
        first_vcc = _buck_pin_xy_of_net(by_ref[vcc_refs[0]], pin_net, vcc_net)
        if first_vcc is not None:
            vbus_x = round(final_lx - 12.0, 4)
            vp_paths: list[list[tuple[float, float]]] = [
                [vcc_pts[0], (vbus_x, vcc_pts[0][1]), (vbus_x, first_vcc[1]), first_vcc],
            ]
            for vref in vcc_refs[1:]:
                vx = _buck_pin_xy_of_net(by_ref[vref], pin_net, vcc_net)
                if vx is not None:
                    vp_paths.append([first_vcc, (first_vcc[0], vx[1]), vx])
            frag.wire_hints[vcc_net] = vp_paths

    # 4g. 左侧控制信号（SS / EN / MODE / COMP）与右侧 PGOOD 全部直连（下沉分压/串联 RC 自动补干净竖段）
    for br in ctrl_branches:
        pnum = str(br.get("pin_num") or "")
        pnet = str(br.get("pin_net") or "")
        kind = str(br.get("kind") or "")
        pxy = final_chip_pins.get(pnum)
        if not pnet or pxy is None:
            continue
        bot_ref = str(br.get("bot_ref") or "")
        top_ref = str(br.get("top_ref") or "")
        if kind == "series_shunt":
            mnet = str(br.get("mid_net") or "")
            t_pnet_xy = _buck_pin_xy_of_net(by_ref[top_ref], pin_net, pnet) if (top_ref and top_ref in placed_refs) else None
            t_mid_xy = _buck_pin_xy_of_net(by_ref[top_ref], pin_net, mnet) if (top_ref and top_ref in placed_refs and mnet) else None
            b_mid_xy = _buck_pin_xy_of_net(by_ref[bot_ref], pin_net, mnet) if (bot_ref and bot_ref in placed_refs and mnet) else None
            if t_pnet_xy is not None:
                frag.wire_hints[pnet] = (
                    [[pxy, (t_pnet_xy[0], pxy[1]), t_pnet_xy]]
                    if abs(t_pnet_xy[1] - pxy[1]) > 0.1 else [[pxy, t_pnet_xy]]
                )
            if mnet and t_mid_xy is not None and b_mid_xy is not None:
                frag.wire_hints[mnet] = [[t_mid_xy, b_mid_xy]]
            continue
        bot_xy = _buck_pin_xy_of_net(by_ref[bot_ref], pin_net, pnet) if (bot_ref and bot_ref in placed_refs) else None
        top_xy = _buck_pin_xy_of_net(by_ref[top_ref], pin_net, pnet) if (top_ref and top_ref in placed_refs) else None
        if bot_xy is not None and top_xy is not None:
            if abs(bot_xy[1] - pxy[1]) <= 0.1 and abs(top_xy[1] - pxy[1]) <= 0.1:
                pts_c = sorted([pxy, bot_xy, top_xy], key=lambda p: -p[0])
                frag.wire_hints[pnet] = [[pts_c[0], pts_c[-1]]]
            else:
                frag.wire_hints[pnet] = [[pxy, (bot_xy[0], pxy[1]), bot_xy, top_xy]]
        elif bot_xy is not None:
            frag.wire_hints[pnet] = [[pxy, (bot_xy[0], pxy[1]), bot_xy]] if abs(bot_xy[1] - pxy[1]) > 0.1 else [[pxy, bot_xy]]
        elif top_xy is not None:
            frag.wire_hints[pnet] = [[pxy, (top_xy[0], pxy[1]), top_xy]] if abs(top_xy[1] - pxy[1]) > 0.1 else [[pxy, top_xy]]

    for pg in pgood_items:
        pnum = str(pg.get("pin_num") or "")
        pnet = str(pg.get("pin_net") or "")
        pref = str(pg.get("ref") or "")
        pxy = final_chip_pins.get(pnum)
        if not pnet or pxy is None or pref not in placed_refs:
            continue
        xy_p = _buck_pin_xy_of_net(by_ref[pref], pin_net, pnet)
        if xy_p is not None:
            frag.wire_hints[pnet] = [[pxy, xy_p]]

    return frag


@register_topology("boost_converter")
def _layout_boost_converter(ctx: SolveContext) -> Fragment:
    """Boost 升压开关电源（异步外置二极管 / 同步内置 VOUT）功率流布局求解器。"""
    region = ctx.region
    if region is None:
        raise TemplateError("boost_converter 模板需要 region（分区边界）")
    by_ref = ctx.by_ref
    roles = ctx.options.get("boost_roles") or {}
    if not isinstance(roles, dict):
        roles = {}
    chip_ref = str(roles.get("chip") or "")
    chip_refs = [chip_ref] if chip_ref in by_ref else [
        r for r in (ctx.grouped.get("chip") or []) if r in by_ref
    ]
    if not chip_refs and by_ref:
        chip_refs = [max(by_ref.values(), key=lambda c: (len(c.part.pins), c.ref)).ref]
    if len(chip_refs) != 1:
        raise TemplateError(
            f"boost_converter 模板需要且只需要一颗主芯片（chip 槽）；收到：{'、'.join(chip_refs) or '无'}"
        )
    chip = by_ref[chip_refs[0]]
    chip.rotation, chip.mirror = 0.0, False
    chip.bbox = pin_bbox(chip.part, 0.0, False)
    cx0 = round((region.x1 + region.x2) / 2.0 / 5.0) * 5.0
    cy0 = round((region.y1 + region.y2) / 2.0 / 5.0) * 5.0
    _set_center(chip, cx0, cy0)

    nets = merge_net_sources(ctx.net_groups or {}, ctx.nets)
    pin_net = _pin_net_map(nets)

    offs = rotated_offsets(chip.part, 0.0, False)
    chip_pins = {str(n): (round(chip.x + ox, 4), round(chip.y + oy, 4)) for n, (ox, oy) in offs.items()}
    rx = max(xy[0] for xy in chip_pins.values())
    lx = min(xy[0] for xy in chip_pins.values())
    mid_x = (lx + rx) / 2.0
    chip_top = max(chip.bbox[3], max(xy[1] for xy in chip_pins.values()) + 10.0)

    def _chip_pins_for_net(net_name: str, prefer_side: str = "") -> list[tuple[str, tuple[float, float]]]:
        hits = [
            (num, xy) for num, xy in chip_pins.items()
            if net_name and pin_net.get((chip.ref, num)) == net_name
        ]
        if prefer_side == "right":
            rs = [h for h in hits if h[1][0] >= mid_x]
            if rs:
                hits = rs
        elif prefer_side == "left":
            ls = [h for h in hits if h[1][0] <= mid_x]
            if ls:
                hits = ls
        hits.sort(key=lambda h: (-h[1][1], h[0]))
        return hits

    vin_net = str(roles.get("vin_net") or "")
    sw_net = str(roles.get("sw_net") or "")
    vout_net = str(roles.get("vout_net") or "")
    bst_net = str(roles.get("bst_net") or "")
    fb_net = str(roles.get("fb_net") or "")
    vcc_net = str(roles.get("vcc_net") or "")
    gnd_net = str(roles.get("gnd_net") or "GND")
    sync_vout = bool(roles.get("sync_vout"))

    placed_comps: list[Any] = [chip]
    placed_refs: set[str] = {chip.ref}
    slot_of: dict[str, str] = {chip.ref: "chip"}
    warnings: list[str] = []

    vin_hits = _chip_pins_for_net(vin_net, prefer_side="left")
    y_vin_top = vin_hits[0][1][1] if vin_hits else round(chip.y + 30.0, 4)
    vcc_refs = [r for r in (roles.get("vcc_caps") or []) if r in by_ref and r not in placed_refs]
    vcc_hits = _chip_pins_for_net(vcc_net, prefer_side="left")
    y_vcc = vcc_hits[0][1][1] if vcc_hits else round(y_vin_top + 10.0, 4)

    ctrl_branches = list(roles.get("ctrl_branches") or [])
    ctrl_ys = [
        chip_pins[str(br.get("pin_num") or "")][1]
        for br in ctrl_branches
        if str(br.get("pin_num") or "") in chip_pins
    ]
    top_ctrl_y = max(ctrl_ys) if ctrl_ys else -1e9
    y_vcc_need = (y_vcc + 40.0) if vcc_refs else -1e9
    # 顶部功率母线高度：高于芯片顶部 25、高于最高控制脚 60（给 Cin 与 GND 旗标留净空）、高于 VCC 旁路 40
    y_power = round(max(chip_top + 25.0, y_vin_top + 25.0, top_ctrl_y + 60.0, y_vcc_need), 4)

    # ---- 1. 左侧功率输入级：VCC 旁路（如有） + VIN 抬升母线 + Cin 并联排 ----
    if vcc_refs:
        vcc_cap_y = round(y_vcc + 10.0, 4)
        vcc_rx = round(lx - 20.0, 4)
        leftmost_vcc_x = vcc_rx
        for idx_v, vref in enumerate(vcc_refs):
            vcomp = by_ref[vref]
            if len(vcomp.part.pins) != 2:
                continue
            pts_v = _buck_place_by_pin(
                vcomp, pin_net, True, {"right": vcc_net, "left": gnd_net},
                "right", (vcc_rx, round(vcc_cap_y + idx_v * 25.0, 4)),
            )
            leftmost_vcc_x = min(leftmost_vcc_x, pts_v["left"][0])
            placed_comps.append(vcomp)
            placed_refs.add(vref)
            slot_of[vref] = f"vcc_cap#{idx_v}"
        # VIN 从 VCC 旁路电容下方绕至其左端外侧再向上抬至 y_power，数学 0 交叉
        vin_bus_x = round(leftmost_vcc_x - 30.0, 4)
    else:
        vin_bus_x = round(lx - 15.0, 4)

    cin_refs = [r for r in (roles.get("cin") or []) if r in by_ref and r not in placed_refs]
    cin_x = round(vin_bus_x - 30.0, 4)
    for idx_ci, cref in enumerate(cin_refs):
        ccomp = by_ref[cref]
        if len(ccomp.part.pins) != 2:
            continue
        _buck_place_by_pin(
            ccomp, pin_net, False, {"top": vin_net, "bottom": gnd_net},
            "top", (cin_x, y_power),
        )
        placed_comps.append(ccomp)
        placed_refs.add(cref)
        slot_of[cref] = f"cin#{idx_ci}"
        cin_x = round(cin_x - 35.0, 4)

    # ---- 2. 顶部电感功率桥 L（VIN <-> SW） ----
    ind_ref = str(roles.get("inductor") or "")
    ind_comp = by_ref.get(ind_ref) if (ind_ref and ind_ref not in placed_refs) else None
    l_left_x = round(chip.x - 20.0, 4)
    l_right_x = round(chip.x + 20.0, 4)
    if ind_comp is not None and len(ind_comp.part.pins) == 2:
        pts_l = _buck_place_by_pin(
            ind_comp, pin_net, True, {"left": vin_net, "right": sw_net},
            "left", (l_left_x, y_power),
        )
        l_right_x = pts_l["right"][0]
        placed_comps.append(ind_comp)
        placed_refs.add(ind_ref)
        slot_of[ind_ref] = "inductor"

    # ---- 3. 右侧功率级：同步 Boost（BST + VOUT 引脚）或异步 Boost（整流二极管 D） + FB + Cout ----
    sw_hits = _chip_pins_for_net(sw_net, prefer_side="right")
    y_sw_top = sw_hits[0][1][1] if sw_hits else round(chip.y + 20.0, 4)
    sw_bus_x = round(rx + 12.0, 4)

    # 3a. 可选 BST 自举支路（同步 Boost 如 TPS61088）
    bst_refs = [r for r in (roles.get("bst_series") or []) if r in by_ref and r not in placed_refs]
    bst_hits = _chip_pins_for_net(bst_net, prefer_side="right")
    y_bst = bst_hits[0][1][1] if bst_hits else round(y_sw_top + 20.0, 4)
    bst_drop_x = sw_bus_x
    if bst_refs:
        cur_x = round(rx + 25.0, 4)
        prev_net = bst_net
        for idx_b, bref in enumerate(bst_refs):
            bcomp = by_ref[bref]
            bnets = [pin_net.get((bref, str(p.number)), "") for p in bcomp.part.pins]
            other_n = next((n for n in bnets if n != prev_net), sw_net)
            if idx_b == len(bst_refs) - 1 and sw_net in bnets:
                other_n = sw_net
            pts_b = _buck_place_by_pin(
                bcomp, pin_net, True, {"left": prev_net, "right": other_n},
                "left", (cur_x, y_bst),
            )
            placed_comps.append(bcomp)
            placed_refs.add(bref)
            slot_of[bref] = f"bst#{idx_b}"
            bst_drop_x = pts_b["right"][0]
            cur_x = round(bst_drop_x + 15.0, 4)
            prev_net = other_n

    # 3b. 异步整流二极管 D（SW -> VOUT，水平架于 y_power）或同步 VOUT 母线高度
    diode_ref = str(roles.get("rect_diode") or "")
    diode_comp = by_ref.get(diode_ref) if (diode_ref and diode_ref not in placed_refs) else None
    sw_drop_x = round(bst_drop_x, 4) if bst_refs else round(max(rx + 18.0, l_right_x + 20.0), 4)

    if diode_comp is not None and len(diode_comp.part.pins) == 2:
        d_left_x = round(sw_drop_x + 18.0, 4)
        pts_d = _buck_place_by_pin(
            diode_comp, pin_net, True, {"left": sw_net, "right": vout_net},
            "left", (d_left_x, y_power),
        )
        placed_comps.append(diode_comp)
        placed_refs.add(diode_ref)
        slot_of[diode_ref] = "rect_diode"
        y_vout_bus = y_power
        vout_start_x = pts_d["right"][0]
        fb_x = round(vout_start_x + 35.0, 4)
    else:
        vout_hits = _chip_pins_for_net(vout_net, prefer_side="right")
        y_vout_bus = vout_hits[0][1][1] if vout_hits else round(y_sw_top - 40.0, 4)
        vout_start_x = round(rx + 15.0, 4)
        fb_x = round(max(sw_drop_x + 45.0, rx + 95.0), 4)

    # 3c. 反馈分压（FB_TOP + 可选 Cff + FB_BOT），顶脚齐平 y_vout_bus
    fb_top_ref = str(roles.get("fb_top") or "")
    fb_bot_ref = str(roles.get("fb_bot") or "")
    fb_cff_ref = str(roles.get("fb_cff") or "")
    fb_right_edge = vout_start_x
    fb_top_comp = by_ref.get(fb_top_ref) if (fb_top_ref and fb_top_ref not in placed_refs) else None
    fb_bot_comp = by_ref.get(fb_bot_ref) if (fb_bot_ref and fb_bot_ref not in placed_refs) else None
    fb_cff_comp = by_ref.get(fb_cff_ref) if (fb_cff_ref and fb_cff_ref not in placed_refs) else None
    if fb_top_comp is not None and len(fb_top_comp.part.pins) == 2:
        pts_ft = _buck_place_by_pin(
            fb_top_comp, pin_net, False, {"top": vout_net, "bottom": fb_net},
            "top", (fb_x, y_vout_bus),
        )
        placed_comps.append(fb_top_comp)
        placed_refs.add(fb_top_ref)
        slot_of[fb_top_ref] = "fb_top"
        fb_right_edge = fb_x
        if fb_cff_comp is not None and len(fb_cff_comp.part.pins) == 2:
            cff_x = round(fb_x + 30.0, 4)
            _buck_place_by_pin(
                fb_cff_comp, pin_net, False, {"top": vout_net, "bottom": fb_net},
                "top", (cff_x, y_vout_bus),
            )
            placed_comps.append(fb_cff_comp)
            placed_refs.add(fb_cff_ref)
            slot_of[fb_cff_ref] = "fb_cff"
            fb_right_edge = cff_x
        if fb_bot_comp is not None and len(fb_bot_comp.part.pins) == 2:
            fb_bot_top_y = round(pts_ft["bottom"][1] - 10.0, 4)
            _buck_place_by_pin(
                fb_bot_comp, pin_net, False, {"top": fb_net, "bottom": gnd_net},
                "top", (fb_x, fb_bot_top_y),
            )
            placed_comps.append(fb_bot_comp)
            placed_refs.add(fb_bot_ref)
            slot_of[fb_bot_ref] = "fb_bot"

    # 3d. 输出电容并联排（Cout1..N）
    cout_refs = [r for r in (roles.get("cout") or []) if r in by_ref and r not in placed_refs]
    cout_x = round(fb_right_edge + 40.0, 4)
    for idx_co, cref in enumerate(cout_refs):
        ccomp = by_ref[cref]
        if len(ccomp.part.pins) != 2:
            continue
        _buck_place_by_pin(
            ccomp, pin_net, False, {"top": vout_net, "bottom": gnd_net},
            "top", (cout_x, y_vout_bus),
        )
        placed_comps.append(ccomp)
        placed_refs.add(cref)
        slot_of[cref] = f"cout#{idx_co}"
        cout_x = round(cout_x + 35.0, 4)

    # 3e. 右侧状态上拉（PGOOD）
    pgood_items = list(roles.get("pgood_pulls") or [])
    for idx_pg, pg in enumerate(pgood_items):
        pref = str(pg.get("ref") or "")
        pnum = str(pg.get("pin_num") or "")
        pnet = str(pg.get("pin_net") or "")
        pull_net = str(pg.get("pull_net") or "")
        if pref not in by_ref or pref in placed_refs or pnum not in chip_pins:
            continue
        pcomp = by_ref[pref]
        if len(pcomp.part.pins) != 2:
            continue
        py = chip_pins[pnum][1]
        _buck_place_by_pin(
            pcomp, pin_net, True, {"left": pnet, "right": pull_net},
            "left", (round(rx + 36.0, 4), py),
        )
        placed_comps.append(pcomp)
        placed_refs.add(pref)
        slot_of[pref] = f"pgood#{idx_pg}"

    # ---- 4. 左侧控制支路（由下而上阶梯排布，0 交叉） ----
    ctrl_branches.sort(key=lambda b: chip_pins.get(str(b.get("pin_num") or ""), (0.0, 0.0))[1])
    ctrl_x = round(lx - 35.0, 4)
    for idx_c, br in enumerate(ctrl_branches):
        pnum = str(br.get("pin_num") or "")
        pnet = str(br.get("pin_net") or "")
        kind = str(br.get("kind") or "")
        if pnum not in chip_pins:
            continue
        py = chip_pins[pnum][1]
        has_above_ctrl = any(
            chip_pins.get(str(ob.get("pin_num") or ""), (0.0, -1e9))[1] > py + 0.5
            for ob in ctrl_branches
        )
        if kind == "shunt":
            sref = str(br.get("bot_ref") or "")
            if sref in by_ref and sref not in placed_refs and len(by_ref[sref].part.pins) == 2:
                sh_y = round(py - 15.0, 4) if has_above_ctrl else py
                _buck_place_by_pin(
                    by_ref[sref], pin_net, False, {"top": pnet, "bottom": gnd_net},
                    "top", (ctrl_x, sh_y),
                )
                placed_comps.append(by_ref[sref])
                placed_refs.add(sref)
                slot_of[sref] = f"ctrl_shunt#{idx_c}"
                ctrl_x = round(ctrl_x - 50.0, 4)
        elif kind == "series_shunt":
            tref = str(br.get("top_ref") or "")
            bref = str(br.get("bot_ref") or "")
            mnet = str(br.get("mid_net") or "")
            if (tref in by_ref and bref in by_ref
                    and tref not in placed_refs and bref not in placed_refs
                    and len(by_ref[tref].part.pins) == 2 and len(by_ref[bref].part.pins) == 2):
                top_y = round(py - 15.0, 4) if has_above_ctrl else py
                pts_r1 = _buck_place_by_pin(
                    by_ref[tref], pin_net, False, {"top": pnet, "bottom": mnet},
                    "top", (ctrl_x, top_y),
                )
                _buck_place_by_pin(
                    by_ref[bref], pin_net, False, {"top": mnet, "bottom": gnd_net},
                    "top", (ctrl_x, round(pts_r1["bottom"][1] - 10.0, 4)),
                )
                placed_comps.extend([by_ref[tref], by_ref[bref]])
                placed_refs.update([tref, bref])
                slot_of[tref] = f"ctrl_rc_top#{idx_c}"
                slot_of[bref] = f"ctrl_rc_bot#{idx_c}"
                ctrl_x = round(ctrl_x - 50.0, 4)
        elif kind == "divider":
            tref = str(br.get("top_ref") or "")
            bref = str(br.get("bot_ref") or "")
            tnet = str(br.get("top_net") or "")
            if (tref in by_ref and bref in by_ref
                    and tref not in placed_refs and bref not in placed_refs
                    and len(by_ref[tref].part.pins) == 2 and len(by_ref[bref].part.pins) == 2):
                div_y = round(py - 15.0, 4) if has_above_ctrl else py
                _buck_place_by_pin(
                    by_ref[bref], pin_net, False, {"top": pnet, "bottom": gnd_net},
                    "top", (ctrl_x, div_y),
                )
                pts_top = _buck_place_by_pin(
                    by_ref[tref], pin_net, True, {"right": pnet, "left": tnet},
                    "right", (round(ctrl_x - 15.0, 4), div_y),
                )
                placed_comps.extend([by_ref[bref], by_ref[tref]])
                placed_refs.update([bref, tref])
                slot_of[bref] = f"ctrl_div_bot#{idx_c}"
                slot_of[tref] = f"ctrl_div_top#{idx_c}"
                ctrl_x = round(pts_top["left"][0] - 40.0, 4)
        elif kind == "pull":
            tref = str(br.get("top_ref") or "")
            tnet = str(br.get("top_net") or "")
            if tref in by_ref and tref not in placed_refs and len(by_ref[tref].part.pins) == 2:
                pull_y = round(py - 15.0, 4) if has_above_ctrl else py
                pts_p = _buck_place_by_pin(
                    by_ref[tref], pin_net, True, {"right": pnet, "left": tnet},
                    "right", (ctrl_x, pull_y),
                )
                placed_comps.append(by_ref[tref])
                placed_refs.add(tref)
                slot_of[tref] = f"ctrl_pull#{idx_c}"
                ctrl_x = round(pts_p["left"][0] - 35.0, 4)

    leftover = [c for c in by_ref.values() if c.ref not in placed_refs]
    if leftover:
        bx = round(chip.x - 60.0, 4)
        by = round(min(xy[1] for xy in chip_pins.values()) - 70.0, 4)
        for idx_l, lcomp in enumerate(leftover):
            lcomp.rotation, lcomp.mirror = 0.0, False
            lcomp.bbox = pin_bbox(lcomp.part, 0.0, False)
            _set_center(lcomp, bx + idx_l * 55.0, by)
            placed_comps.append(lcomp)
            placed_refs.add(lcomp.ref)
            slot_of[lcomp.ref] = f"extra#{idx_l}"

    frag = _filter_finish(ctx, placed_comps, slot_of, pin_net, warnings)

    # ---- 5. 生成精确正交 wire_hints ----
    final_chip_pins = {
        str(p.number): _filter_pin_xy(chip, str(p.number))
        for p in chip.part.pins
    }
    final_rx = max(xy[0] for xy in final_chip_pins.values() if xy is not None)
    final_lx = min(xy[0] for xy in final_chip_pins.values() if xy is not None)
    final_mid_x = (final_lx + final_rx) / 2.0

    def _final_chip_pins_for(net_name: str, prefer_side: str = "") -> list[tuple[float, float]]:
        pts = [
            xy for num, xy in final_chip_pins.items()
            if xy is not None and net_name and pin_net.get((chip.ref, num)) == net_name
        ]
        if prefer_side == "right":
            rs = [p for p in pts if p[0] >= final_mid_x]
            if rs:
                pts = rs
        elif prefer_side == "left":
            ls = [p for p in pts if p[0] <= final_mid_x]
            if ls:
                pts = ls
        pts.sort(key=lambda p: -p[1])
        return pts

    # 5a. VIN 输入母线（Cin 顶脚 + 芯片 VIN 脚 + 顶部电感左脚）
    vin_pts = _final_chip_pins_for(vin_net, prefer_side="left")
    ind_vin_xy = _buck_pin_xy_of_net(ind_comp, pin_net, vin_net) if ind_comp is not None else None
    if vin_net and vin_pts and ind_vin_xy is not None:
        cin_top_pts = [
            xy for cr in cin_refs
            if (xy := _buck_pin_xy_of_net(by_ref[cr], pin_net, vin_net)) is not None
        ]
        top_rail_y = ind_vin_xy[1]
        if vcc_refs:
            vcc_lefts = [
                xy[0] for vr in vcc_refs
                if (xy := _buck_pin_xy_of_net(by_ref[vr], pin_net, gnd_net)) is not None
            ]
            vbus_x = round((min(vcc_lefts) if vcc_lefts else final_lx - 60.0) - 30.0, 4)
        else:
            vbus_x = round(final_lx - 15.0, 4)
        vpaths: list[list[tuple[float, float]]] = []
        for pxy in vin_pts:
            vpaths.append([pxy, (vbus_x, pxy[1])])
        vbot_y = min(p[1] for p in vin_pts)
        vpaths.append([(vbus_x, vbot_y), (vbus_x, top_rail_y)])
        leftmost_x = min([p[0] for p in cin_top_pts] + [vbus_x])
        vpaths.append([(leftmost_x, top_rail_y), ind_vin_xy])
        frag.wire_hints[vin_net] = vpaths

    # 5b. VCC 旁路直连
    vcc_pts = _final_chip_pins_for(vcc_net, prefer_side="left")
    if vcc_net and vcc_pts and vcc_refs:
        first_vcc = _buck_pin_xy_of_net(by_ref[vcc_refs[0]], pin_net, vcc_net)
        if first_vcc is not None:
            vj_x = round(final_lx - 10.0, 4)
            vp_paths: list[list[tuple[float, float]]] = [
                [vcc_pts[0], (vj_x, vcc_pts[0][1]), (vj_x, first_vcc[1]), first_vcc],
            ]
            for vref in vcc_refs[1:]:
                vx = _buck_pin_xy_of_net(by_ref[vref], pin_net, vcc_net)
                if vx is not None:
                    vp_paths.append([first_vcc, (first_vcc[0], vx[1]), vx])
            frag.wire_hints[vcc_net] = vp_paths

    # 5c. SW 开关节点（L.right -> 下落总线 -> U.SW 全部引脚 + 可选 D.left / BST.right）
    sw_pts = _final_chip_pins_for(sw_net, prefer_side="right")
    ind_sw_xy = _buck_pin_xy_of_net(ind_comp, pin_net, sw_net) if ind_comp is not None else None
    if sw_net and sw_pts and ind_sw_xy is not None:
        spaths: list[list[tuple[float, float]]] = []
        sw_top_y = sw_pts[0][1]
        sw_bot_y = sw_pts[-1][1]
        if bst_refs:
            bst_sw_xy = _buck_pin_xy_of_net(by_ref[bst_refs[-1]], pin_net, sw_net)
            drop_x = bst_sw_xy[0] if bst_sw_xy is not None else round(final_rx + 65.0, 4)
            sbus_x = round(final_rx + 12.0, 4)
            spaths.append([ind_sw_xy, (drop_x, ind_sw_xy[1]), (drop_x, sw_top_y), (sbus_x, sw_top_y)])
            for pxy in sw_pts:
                spaths.append([pxy, (sbus_x, pxy[1])])
            if len(sw_pts) >= 2:
                spaths.append([(sbus_x, sw_bot_y), (sbus_x, sw_top_y)])
        else:
            drop_x = round(max(final_rx + 18.0, ind_sw_xy[0] + 20.0), 4)
            if diode_comp is not None:
                d_sw_xy = _buck_pin_xy_of_net(diode_comp, pin_net, sw_net)
                if d_sw_xy is not None:
                    spaths.append([ind_sw_xy, d_sw_xy])
                else:
                    spaths.append([ind_sw_xy, (drop_x, ind_sw_xy[1])])
            else:
                spaths.append([ind_sw_xy, (drop_x, ind_sw_xy[1])])
            spaths.append([(drop_x, ind_sw_xy[1]), (drop_x, sw_bot_y)])
            for pxy in sw_pts:
                spaths.append([pxy, (drop_x, pxy[1])])
        frag.wire_hints[sw_net] = spaths

    # 5d. BST 自举支路
    bst_pts = _final_chip_pins_for(bst_net, prefer_side="right")
    if bst_net and bst_pts and bst_refs:
        first_bst_xy = _buck_pin_xy_of_net(by_ref[bst_refs[0]], pin_net, bst_net)
        if first_bst_xy is not None:
            frag.wire_hints[bst_net] = [[bst_pts[0], first_bst_xy]]
        if len(bst_refs) >= 2:
            for a_ref, b_ref in zip(bst_refs, bst_refs[1:]):
                a_nets = {pin_net.get((a_ref, str(p.number)), "") for p in by_ref[a_ref].part.pins}
                b_nets = {pin_net.get((b_ref, str(p.number)), "") for p in by_ref[b_ref].part.pins}
                mid_ns = (a_nets & b_nets) - {"", sw_net, bst_net, gnd_net}
                for mn in sorted(mid_ns):
                    pa = _buck_pin_xy_of_net(by_ref[a_ref], pin_net, mn)
                    pb = _buck_pin_xy_of_net(by_ref[b_ref], pin_net, mn)
                    if pa and pb:
                        frag.wire_hints[mn] = [[pa, pb]]

    # 5e. VOUT 输出母线（同步芯片 VOUT 引脚群或异步 D.right -> FB_TOP + Cout1..N）
    if vout_net:
        vout_rail_pts: list[tuple[float, float]] = []
        for cref_v in [diode_ref, fb_top_ref, fb_cff_ref] + cout_refs:
            if cref_v and cref_v in placed_refs:
                xy_v = _buck_pin_xy_of_net(by_ref[cref_v], pin_net, vout_net)
                if xy_v is not None:
                    vout_rail_pts.append(xy_v)
        if sync_vout:
            vout_chip_pts = _final_chip_pins_for(vout_net, prefer_side="right")
            if vout_chip_pts and vout_rail_pts:
                vob_x = round(final_rx + 15.0, 4)
                vo_top = vout_chip_pts[0][1]
                vo_bot = vout_chip_pts[-1][1]
                vopaths: list[list[tuple[float, float]]] = []
                for pxy in vout_chip_pts:
                    vopaths.append([pxy, (vob_x, pxy[1])])
                if len(vout_chip_pts) >= 2:
                    vopaths.append([(vob_x, vo_bot), (vob_x, vo_top)])
                rightmost_x = max(p[0] for p in vout_rail_pts)
                vopaths.append([(vob_x, vo_top), (rightmost_x, vo_top)])
                frag.wire_hints[vout_net] = vopaths
        elif len(vout_rail_pts) >= 2:
            vout_rail_pts.sort(key=lambda p: p[0])
            frag.wire_hints[vout_net] = [[vout_rail_pts[0], vout_rail_pts[-1]]]

    # 5f. FB 反馈回路直回芯片 FB 脚
    fb_pts = _final_chip_pins_for(fb_net, prefer_side="right")
    if fb_net and fb_pts and fb_top_comp is not None and fb_bot_comp is not None:
        ft_xy = _buck_pin_xy_of_net(fb_top_comp, pin_net, fb_net)
        fb_xy = _buck_pin_xy_of_net(fb_bot_comp, pin_net, fb_net)
        if ft_xy and fb_xy:
            jog_x = round(ft_xy[0] - 15.0, 4)
            fpaths: list[list[tuple[float, float]]] = [
                [fb_pts[0], (jog_x, fb_pts[0][1]), (jog_x, ft_xy[1]), ft_xy],
                [ft_xy, fb_xy],
            ]
            if fb_cff_comp is not None:
                cff_xy = _buck_pin_xy_of_net(fb_cff_comp, pin_net, fb_net)
                if cff_xy:
                    fpaths.append([ft_xy, cff_xy])
            frag.wire_hints[fb_net] = fpaths

    # 5g. 左侧控制支路与右侧 PGOOD 直连
    for br in ctrl_branches:
        pnum = str(br.get("pin_num") or "")
        pnet = str(br.get("pin_net") or "")
        kind = str(br.get("kind") or "")
        pxy = final_chip_pins.get(pnum)
        if not pnet or pxy is None:
            continue
        bot_ref = str(br.get("bot_ref") or "")
        top_ref = str(br.get("top_ref") or "")
        if kind == "series_shunt":
            mnet = str(br.get("mid_net") or "")
            t_pnet_xy = _buck_pin_xy_of_net(by_ref[top_ref], pin_net, pnet) if (top_ref and top_ref in placed_refs) else None
            t_mid_xy = _buck_pin_xy_of_net(by_ref[top_ref], pin_net, mnet) if (top_ref and top_ref in placed_refs and mnet) else None
            b_mid_xy = _buck_pin_xy_of_net(by_ref[bot_ref], pin_net, mnet) if (bot_ref and bot_ref in placed_refs and mnet) else None
            if t_pnet_xy is not None:
                frag.wire_hints[pnet] = (
                    [[pxy, (t_pnet_xy[0], pxy[1]), t_pnet_xy]]
                    if abs(t_pnet_xy[1] - pxy[1]) > 0.1 else [[pxy, t_pnet_xy]]
                )
            if mnet and t_mid_xy is not None and b_mid_xy is not None:
                frag.wire_hints[mnet] = [[t_mid_xy, b_mid_xy]]
            continue
        bot_xy = _buck_pin_xy_of_net(by_ref[bot_ref], pin_net, pnet) if (bot_ref and bot_ref in placed_refs) else None
        top_xy = _buck_pin_xy_of_net(by_ref[top_ref], pin_net, pnet) if (top_ref and top_ref in placed_refs) else None
        if bot_xy is not None and top_xy is not None:
            if abs(bot_xy[1] - pxy[1]) <= 0.1 and abs(top_xy[1] - pxy[1]) <= 0.1:
                pts_c = sorted([pxy, bot_xy, top_xy], key=lambda p: -p[0])
                frag.wire_hints[pnet] = [[pts_c[0], pts_c[-1]]]
            else:
                frag.wire_hints[pnet] = [[pxy, (bot_xy[0], pxy[1]), bot_xy, top_xy]]
        elif bot_xy is not None:
            frag.wire_hints[pnet] = [[pxy, (bot_xy[0], pxy[1]), bot_xy]] if abs(bot_xy[1] - pxy[1]) > 0.1 else [[pxy, bot_xy]]
        elif top_xy is not None:
            frag.wire_hints[pnet] = [[pxy, (top_xy[0], pxy[1]), top_xy]] if abs(top_xy[1] - pxy[1]) > 0.1 else [[pxy, top_xy]]

    for pg in pgood_items:
        pnum = str(pg.get("pin_num") or "")
        pnet = str(pg.get("pin_net") or "")
        pref = str(pg.get("ref") or "")
        pxy = final_chip_pins.get(pnum)
        if not pnet or pxy is None or pref not in placed_refs:
            continue
        xy_p = _buck_pin_xy_of_net(by_ref[pref], pin_net, pnet)
        if xy_p is not None:
            frag.wire_hints[pnet] = [[pxy, xy_p]]

    return frag


@register_topology("buck_boost_converter")
def _layout_buck_boost_converter(ctx: SolveContext) -> Fragment:
    """四开关 Buck-Boost 升降压电源（L1-L-L2 顶部拱桥 + 左 VIN/控制 + 右 VOUT/FB/PG）布局求解器。"""
    region = ctx.region
    if region is None:
        raise TemplateError("buck_boost_converter 模板需要 region（分区边界）")
    by_ref = ctx.by_ref
    roles = ctx.options.get("buck_boost_roles") or {}
    if not isinstance(roles, dict):
        roles = {}
    chip_ref = str(roles.get("chip") or "")
    chip_refs = [chip_ref] if chip_ref in by_ref else [
        r for r in (ctx.grouped.get("chip") or []) if r in by_ref
    ]
    if not chip_refs and by_ref:
        chip_refs = [max(by_ref.values(), key=lambda c: (len(c.part.pins), c.ref)).ref]
    if len(chip_refs) != 1:
        raise TemplateError(
            f"buck_boost_converter 模板需要且只需要一颗主芯片（chip 槽）；收到：{'、'.join(chip_refs) or '无'}"
        )
    chip = by_ref[chip_refs[0]]
    chip.rotation, chip.mirror = 0.0, False
    chip.bbox = pin_bbox(chip.part, 0.0, False)
    cx0 = round((region.x1 + region.x2) / 2.0 / 5.0) * 5.0
    cy0 = round((region.y1 + region.y2) / 2.0 / 5.0) * 5.0
    _set_center(chip, cx0, cy0)

    nets = merge_net_sources(ctx.net_groups or {}, ctx.nets)
    pin_net = _pin_net_map(nets)

    offs = rotated_offsets(chip.part, 0.0, False)
    chip_pins = {str(n): (round(chip.x + ox, 4), round(chip.y + oy, 4)) for n, (ox, oy) in offs.items()}
    rx = max(xy[0] for xy in chip_pins.values())
    lx = min(xy[0] for xy in chip_pins.values())
    mid_x = (lx + rx) / 2.0
    chip_top = max(chip.bbox[3], max(xy[1] for xy in chip_pins.values()) + 10.0)

    def _chip_pins_for_net(net_name: str, prefer_side: str = "") -> list[tuple[str, tuple[float, float]]]:
        hits = [
            (num, xy) for num, xy in chip_pins.items()
            if net_name and pin_net.get((chip.ref, num)) == net_name
        ]
        if prefer_side == "right":
            rs = [h for h in hits if h[1][0] >= mid_x]
            if rs:
                hits = rs
        elif prefer_side == "left":
            ls = [h for h in hits if h[1][0] <= mid_x]
            if ls:
                hits = ls
        hits.sort(key=lambda h: (-h[1][1], h[0]))
        return hits

    vin_net = str(roles.get("vin_net") or "")
    sw1_net = str(roles.get("sw1_net") or "")
    sw2_net = str(roles.get("sw2_net") or "")
    vout_net = str(roles.get("vout_net") or "")
    fb_net = str(roles.get("fb_net") or "")
    gnd_net = str(roles.get("gnd_net") or "GND")

    placed_comps: list[Any] = [chip]
    placed_refs: set[str] = {chip.ref}
    slot_of: dict[str, str] = {chip.ref: "chip"}
    warnings: list[str] = []

    # ---- 1. 顶部电感拱桥 L（L1 <-> L2，水平居中架在芯片正上方） ----
    y_ind = round(chip_top + 25.0, 4)
    ind_ref = str(roles.get("inductor") or "")
    ind_comp = by_ref.get(ind_ref) if (ind_ref and ind_ref not in placed_refs) else None
    if ind_comp is not None and len(ind_comp.part.pins) == 2:
        _buck_place_by_pin(
            ind_comp, pin_net, True, {"left": sw1_net, "right": sw2_net},
            "left", (round(chip.x - 20.0, 4), y_ind),
        )
        placed_comps.append(ind_comp)
        placed_refs.add(ind_ref)
        slot_of[ind_ref] = "inductor"

    # ---- 2. 左侧功率输入级：VIN 母线 + Cin 并联排（与 L1 顶部竖线完全错开） ----
    vin_hits = _chip_pins_for_net(vin_net, prefer_side="left")
    y_vin_top = vin_hits[0][1][1] if vin_hits else round(chip.y + 20.0, 4)
    vin_bus_x = round(lx - 15.0, 4)

    ctrl_branches = list(roles.get("ctrl_branches") or [])
    ctrl_ys = [
        chip_pins[str(br.get("pin_num") or "")][1]
        for br in ctrl_branches
        if str(br.get("pin_num") or "") in chip_pins
    ]
    y_cin_top = y_vin_top
    if ctrl_ys and (y_vin_top - 40.0) < (max(ctrl_ys) + 15.0):
        y_cin_top = round(max(y_vin_top, max(ctrl_ys) + 60.0), 4)

    sw1_hits = _chip_pins_for_net(sw1_net, prefer_side="left")
    y_sw1_bot = sw1_hits[-1][1][1] if sw1_hits else round(y_vin_top + 20.0, 4)
    if y_cin_top >= y_sw1_bot - 10.0:
        vin_bus_x = round(lx - 30.0, 4)

    cin_refs = [r for r in (roles.get("cin") or []) if r in by_ref and r not in placed_refs]
    cin_x = round(vin_bus_x - 32.0, 4)
    for idx_ci, cref in enumerate(cin_refs):
        ccomp = by_ref[cref]
        if len(ccomp.part.pins) != 2:
            continue
        _buck_place_by_pin(
            ccomp, pin_net, False, {"top": vin_net, "bottom": gnd_net},
            "top", (cin_x, y_cin_top),
        )
        placed_comps.append(ccomp)
        placed_refs.add(cref)
        slot_of[cref] = f"cin#{idx_ci}"
        cin_x = round(cin_x - 35.0, 4)

    # ---- 3. 右侧功率输出级：VOUT 母线 + FB 分压 + Cout 并联排 + PG 上拉 ----
    vout_hits = _chip_pins_for_net(vout_net, prefer_side="right")
    y_vout_top = vout_hits[0][1][1] if vout_hits else round(chip.y + 20.0, 4)

    pgood_items = list(roles.get("pgood_pulls") or [])
    fb_x = round(rx + (115.0 if pgood_items else 65.0), 4)
    fb_right_edge = round(rx + 15.0, 4)
    fb_top_ref = str(roles.get("fb_top") or "")
    fb_bot_ref = str(roles.get("fb_bot") or "")
    fb_cff_ref = str(roles.get("fb_cff") or "")
    fb_top_comp = by_ref.get(fb_top_ref) if (fb_top_ref and fb_top_ref not in placed_refs) else None
    fb_bot_comp = by_ref.get(fb_bot_ref) if (fb_bot_ref and fb_bot_ref not in placed_refs) else None
    fb_cff_comp = by_ref.get(fb_cff_ref) if (fb_cff_ref and fb_cff_ref not in placed_refs) else None
    if fb_top_comp is not None and len(fb_top_comp.part.pins) == 2:
        pts_ft = _buck_place_by_pin(
            fb_top_comp, pin_net, False, {"top": vout_net, "bottom": fb_net},
            "top", (fb_x, y_vout_top),
        )
        placed_comps.append(fb_top_comp)
        placed_refs.add(fb_top_ref)
        slot_of[fb_top_ref] = "fb_top"
        fb_right_edge = fb_x
        if fb_cff_comp is not None and len(fb_cff_comp.part.pins) == 2:
            cff_x = round(fb_x + 30.0, 4)
            _buck_place_by_pin(
                fb_cff_comp, pin_net, False, {"top": vout_net, "bottom": fb_net},
                "top", (cff_x, y_vout_top),
            )
            placed_comps.append(fb_cff_comp)
            placed_refs.add(fb_cff_ref)
            slot_of[fb_cff_ref] = "fb_cff"
            fb_right_edge = cff_x
        if fb_bot_comp is not None and len(fb_bot_comp.part.pins) == 2:
            fb_bot_top_y = round(pts_ft["bottom"][1] - 10.0, 4)
            _buck_place_by_pin(
                fb_bot_comp, pin_net, False, {"top": fb_net, "bottom": gnd_net},
                "top", (fb_x, fb_bot_top_y),
            )
            placed_comps.append(fb_bot_comp)
            placed_refs.add(fb_bot_ref)
            slot_of[fb_bot_ref] = "fb_bot"

    cout_refs = [r for r in (roles.get("cout") or []) if r in by_ref and r not in placed_refs]
    cout_x = round(fb_right_edge + 40.0, 4)
    for idx_co, cref in enumerate(cout_refs):
        ccomp = by_ref[cref]
        if len(ccomp.part.pins) != 2:
            continue
        _buck_place_by_pin(
            ccomp, pin_net, False, {"top": vout_net, "bottom": gnd_net},
            "top", (cout_x, y_vout_top),
        )
        placed_comps.append(ccomp)
        placed_refs.add(cref)
        slot_of[cref] = f"cout#{idx_co}"
        cout_x = round(cout_x + 35.0, 4)

    for idx_pg, pg in enumerate(pgood_items):
        pref = str(pg.get("ref") or "")
        pnum = str(pg.get("pin_num") or "")
        pnet = str(pg.get("pin_net") or "")
        pull_net = str(pg.get("pull_net") or "")
        if pref not in by_ref or pref in placed_refs or pnum not in chip_pins:
            continue
        pcomp = by_ref[pref]
        if len(pcomp.part.pins) != 2:
            continue
        py = chip_pins[pnum][1]
        _buck_place_by_pin(
            pcomp, pin_net, True, {"left": pnet, "right": pull_net},
            "left", (round(rx + 32.0, 4), py),
        )
        placed_comps.append(pcomp)
        placed_refs.add(pref)
        slot_of[pref] = f"pgood#{idx_pg}"

    # ---- 4. 左侧控制支路（由下而上阶梯排布，0 交叉） ----
    ctrl_branches.sort(key=lambda b: chip_pins.get(str(b.get("pin_num") or ""), (0.0, 0.0))[1])
    ctrl_x = round(lx - 35.0, 4)
    for idx_c, br in enumerate(ctrl_branches):
        pnum = str(br.get("pin_num") or "")
        pnet = str(br.get("pin_net") or "")
        kind = str(br.get("kind") or "")
        if pnum not in chip_pins:
            continue
        py = chip_pins[pnum][1]
        has_above_ctrl = any(
            chip_pins.get(str(ob.get("pin_num") or ""), (0.0, -1e9))[1] > py + 0.5
            for ob in ctrl_branches
        )
        if kind == "shunt":
            sref = str(br.get("bot_ref") or "")
            if sref in by_ref and sref not in placed_refs and len(by_ref[sref].part.pins) == 2:
                sh_y = round(py - 15.0, 4) if has_above_ctrl else py
                _buck_place_by_pin(
                    by_ref[sref], pin_net, False, {"top": pnet, "bottom": gnd_net},
                    "top", (ctrl_x, sh_y),
                )
                placed_comps.append(by_ref[sref])
                placed_refs.add(sref)
                slot_of[sref] = f"ctrl_shunt#{idx_c}"
                ctrl_x = round(ctrl_x - 50.0, 4)
        elif kind == "series_shunt":
            tref = str(br.get("top_ref") or "")
            bref = str(br.get("bot_ref") or "")
            mnet = str(br.get("mid_net") or "")
            if (tref in by_ref and bref in by_ref
                    and tref not in placed_refs and bref not in placed_refs
                    and len(by_ref[tref].part.pins) == 2 and len(by_ref[bref].part.pins) == 2):
                top_y = round(py - 15.0, 4) if has_above_ctrl else py
                pts_r1 = _buck_place_by_pin(
                    by_ref[tref], pin_net, False, {"top": pnet, "bottom": mnet},
                    "top", (ctrl_x, top_y),
                )
                _buck_place_by_pin(
                    by_ref[bref], pin_net, False, {"top": mnet, "bottom": gnd_net},
                    "top", (ctrl_x, round(pts_r1["bottom"][1] - 10.0, 4)),
                )
                placed_comps.extend([by_ref[tref], by_ref[bref]])
                placed_refs.update([tref, bref])
                slot_of[tref] = f"ctrl_rc_top#{idx_c}"
                slot_of[bref] = f"ctrl_rc_bot#{idx_c}"
                ctrl_x = round(ctrl_x - 50.0, 4)
        elif kind == "divider":
            tref = str(br.get("top_ref") or "")
            bref = str(br.get("bot_ref") or "")
            tnet = str(br.get("top_net") or "")
            if (tref in by_ref and bref in by_ref
                    and tref not in placed_refs and bref not in placed_refs
                    and len(by_ref[tref].part.pins) == 2 and len(by_ref[bref].part.pins) == 2):
                div_y = round(py - 15.0, 4) if has_above_ctrl else py
                _buck_place_by_pin(
                    by_ref[bref], pin_net, False, {"top": pnet, "bottom": gnd_net},
                    "top", (ctrl_x, div_y),
                )
                pts_top = _buck_place_by_pin(
                    by_ref[tref], pin_net, True, {"right": pnet, "left": tnet},
                    "right", (round(ctrl_x - 15.0, 4), div_y),
                )
                placed_comps.extend([by_ref[bref], by_ref[tref]])
                placed_refs.update([bref, tref])
                slot_of[bref] = f"ctrl_div_bot#{idx_c}"
                slot_of[tref] = f"ctrl_div_top#{idx_c}"
                ctrl_x = round(pts_top["left"][0] - 40.0, 4)
        elif kind == "pull":
            tref = str(br.get("top_ref") or "")
            tnet = str(br.get("top_net") or "")
            if tref in by_ref and tref not in placed_refs and len(by_ref[tref].part.pins) == 2:
                pull_y = round(py - 15.0, 4) if has_above_ctrl else py
                pts_p = _buck_place_by_pin(
                    by_ref[tref], pin_net, True, {"right": pnet, "left": tnet},
                    "right", (ctrl_x, pull_y),
                )
                placed_comps.append(by_ref[tref])
                placed_refs.add(tref)
                slot_of[tref] = f"ctrl_pull#{idx_c}"
                ctrl_x = round(pts_p["left"][0] - 35.0, 4)

    leftover = [c for c in by_ref.values() if c.ref not in placed_refs]
    if leftover:
        bx = round(chip.x - 60.0, 4)
        by = round(min(xy[1] for xy in chip_pins.values()) - 70.0, 4)
        for idx_l, lcomp in enumerate(leftover):
            lcomp.rotation, lcomp.mirror = 0.0, False
            lcomp.bbox = pin_bbox(lcomp.part, 0.0, False)
            _set_center(lcomp, bx + idx_l * 55.0, by)
            placed_comps.append(lcomp)
            placed_refs.add(lcomp.ref)
            slot_of[lcomp.ref] = f"extra#{idx_l}"

    frag = _filter_finish(ctx, placed_comps, slot_of, pin_net, warnings)

    # ---- 5. 生成精确正交 wire_hints ----
    final_chip_pins = {
        str(p.number): _filter_pin_xy(chip, str(p.number))
        for p in chip.part.pins
    }
    final_rx = max(xy[0] for xy in final_chip_pins.values() if xy is not None)
    final_lx = min(xy[0] for xy in final_chip_pins.values() if xy is not None)
    final_mid_x = (final_lx + final_rx) / 2.0

    def _final_chip_pins_for(net_name: str, prefer_side: str = "") -> list[tuple[float, float]]:
        pts = [
            xy for num, xy in final_chip_pins.items()
            if xy is not None and net_name and pin_net.get((chip.ref, num)) == net_name
        ]
        if prefer_side == "right":
            rs = [p for p in pts if p[0] >= final_mid_x]
            if rs:
                pts = rs
        elif prefer_side == "left":
            ls = [p for p in pts if p[0] <= final_mid_x]
            if ls:
                pts = ls
        pts.sort(key=lambda p: -p[1])
        return pts

    sw1_pts = _final_chip_pins_for(sw1_net, prefer_side="left")
    sw2_pts = _final_chip_pins_for(sw2_net, prefer_side="right")
    ind_l1_xy = _buck_pin_xy_of_net(ind_comp, pin_net, sw1_net) if ind_comp is not None else None
    ind_l2_xy = _buck_pin_xy_of_net(ind_comp, pin_net, sw2_net) if ind_comp is not None else None
    if sw1_net and sw1_pts and ind_l1_xy is not None:
        l1_x = round(final_lx - 15.0, 4)
        l1_paths = [[pxy, (l1_x, pxy[1])] for pxy in sw1_pts]
        l1_paths.append([(l1_x, sw1_pts[-1][1]), (l1_x, ind_l1_xy[1]), ind_l1_xy])
        frag.wire_hints[sw1_net] = l1_paths
    if sw2_net and sw2_pts and ind_l2_xy is not None:
        l2_x = round(final_rx + 15.0, 4)
        l2_paths = [[pxy, (l2_x, pxy[1])] for pxy in sw2_pts]
        l2_paths.append([(l2_x, sw2_pts[-1][1]), (l2_x, ind_l2_xy[1]), ind_l2_xy])
        frag.wire_hints[sw2_net] = l2_paths

    vin_pts = _final_chip_pins_for(vin_net, prefer_side="left")
    if vin_net and vin_pts and cin_refs:
        cin_top_pts = [
            xy for cr in cin_refs
            if (xy := _buck_pin_xy_of_net(by_ref[cr], pin_net, vin_net)) is not None
        ]
        if cin_top_pts:
            cin_top_y = cin_top_pts[0][1]
            sw1_bot_y = sw1_pts[-1][1] if sw1_pts else (vin_pts[0][1] + 20.0)
            vbus_x = round(final_lx - (30.0 if cin_top_y >= sw1_bot_y - 10.0 else 15.0), 4)
            vpaths = [[pxy, (vbus_x, pxy[1])] for pxy in vin_pts]
            bus_top = max(vin_pts[0][1], cin_top_y)
            bus_bot = min(vin_pts[-1][1], cin_top_y)
            if abs(bus_top - bus_bot) > 0.1:
                vpaths.append([(vbus_x, bus_bot), (vbus_x, bus_top)])
            leftmost_x = min(p[0] for p in cin_top_pts)
            vpaths.append([(vbus_x, cin_top_y), (leftmost_x, cin_top_y)])
            frag.wire_hints[vin_net] = vpaths

    vout_pts = _final_chip_pins_for(vout_net, prefer_side="right")
    if vout_net and vout_pts:
        vout_rail_pts: list[tuple[float, float]] = []
        for cref_v in [fb_top_ref, fb_cff_ref] + cout_refs:
            if cref_v and cref_v in placed_refs:
                xy_v = _buck_pin_xy_of_net(by_ref[cref_v], pin_net, vout_net)
                if xy_v is not None:
                    vout_rail_pts.append(xy_v)
        if vout_rail_pts:
            vob_x = round(final_rx + 15.0, 4)
            vo_top = vout_pts[0][1]
            vo_bot = vout_pts[-1][1]
            vopaths = [[pxy, (vob_x, pxy[1])] for pxy in vout_pts]
            if len(vout_pts) >= 2:
                vopaths.append([(vob_x, vo_bot), (vob_x, vo_top)])
            rightmost_x = max(p[0] for p in vout_rail_pts)
            vopaths.append([(vob_x, vo_top), (rightmost_x, vo_top)])
            frag.wire_hints[vout_net] = vopaths

    fb_pts = _final_chip_pins_for(fb_net, prefer_side="right")
    if fb_net and fb_pts and fb_top_comp is not None and fb_bot_comp is not None:
        ft_xy = _buck_pin_xy_of_net(fb_top_comp, pin_net, fb_net)
        fb_xy = _buck_pin_xy_of_net(fb_bot_comp, pin_net, fb_net)
        if ft_xy and fb_xy:
            jog_x = round(ft_xy[0] - 15.0, 4)
            fpaths = [
                [fb_pts[0], (jog_x, fb_pts[0][1]), (jog_x, ft_xy[1]), ft_xy],
                [ft_xy, fb_xy],
            ]
            if fb_cff_comp is not None:
                cff_xy = _buck_pin_xy_of_net(fb_cff_comp, pin_net, fb_net)
                if cff_xy:
                    fpaths.append([ft_xy, cff_xy])
            frag.wire_hints[fb_net] = fpaths

    for br in ctrl_branches:
        pnum = str(br.get("pin_num") or "")
        pnet = str(br.get("pin_net") or "")
        kind = str(br.get("kind") or "")
        pxy = final_chip_pins.get(pnum)
        if not pnet or pxy is None:
            continue
        bot_ref = str(br.get("bot_ref") or "")
        top_ref = str(br.get("top_ref") or "")
        if kind == "series_shunt":
            mnet = str(br.get("mid_net") or "")
            t_pnet_xy = _buck_pin_xy_of_net(by_ref[top_ref], pin_net, pnet) if (top_ref and top_ref in placed_refs) else None
            t_mid_xy = _buck_pin_xy_of_net(by_ref[top_ref], pin_net, mnet) if (top_ref and top_ref in placed_refs and mnet) else None
            b_mid_xy = _buck_pin_xy_of_net(by_ref[bot_ref], pin_net, mnet) if (bot_ref and bot_ref in placed_refs and mnet) else None
            if t_pnet_xy is not None:
                frag.wire_hints[pnet] = (
                    [[pxy, (t_pnet_xy[0], pxy[1]), t_pnet_xy]]
                    if abs(t_pnet_xy[1] - pxy[1]) > 0.1 else [[pxy, t_pnet_xy]]
                )
            if mnet and t_mid_xy is not None and b_mid_xy is not None:
                frag.wire_hints[mnet] = [[t_mid_xy, b_mid_xy]]
            continue
        bot_xy = _buck_pin_xy_of_net(by_ref[bot_ref], pin_net, pnet) if (bot_ref and bot_ref in placed_refs) else None
        top_xy = _buck_pin_xy_of_net(by_ref[top_ref], pin_net, pnet) if (top_ref and top_ref in placed_refs) else None
        if bot_xy is not None and top_xy is not None:
            if abs(bot_xy[1] - pxy[1]) <= 0.1 and abs(top_xy[1] - pxy[1]) <= 0.1:
                pts_c = sorted([pxy, bot_xy, top_xy], key=lambda p: -p[0])
                frag.wire_hints[pnet] = [[pts_c[0], pts_c[-1]]]
            else:
                frag.wire_hints[pnet] = [[pxy, (bot_xy[0], pxy[1]), bot_xy, top_xy]]
        elif bot_xy is not None:
            frag.wire_hints[pnet] = [[pxy, (bot_xy[0], pxy[1]), bot_xy]] if abs(bot_xy[1] - pxy[1]) > 0.1 else [[pxy, bot_xy]]
        elif top_xy is not None:
            frag.wire_hints[pnet] = [[pxy, (top_xy[0], pxy[1]), top_xy]] if abs(top_xy[1] - pxy[1]) > 0.1 else [[pxy, top_xy]]

    for pg in pgood_items:
        pnum = str(pg.get("pin_num") or "")
        pnet = str(pg.get("pin_net") or "")
        pref = str(pg.get("ref") or "")
        pxy = final_chip_pins.get(pnum)
        if not pnet or pxy is None or pref not in placed_refs:
            continue
        xy_p = _buck_pin_xy_of_net(by_ref[pref], pin_net, pnet)
        if xy_p is not None:
            frag.wire_hints[pnet] = [[pxy, xy_p]]

    return frag


@register_topology("ldo_regulator")
def _layout_ldo_regulator(ctx: SolveContext) -> Fragment:
    """LDO / 线性稳压器左→右电源流布局求解器（左 Cin+EN -> LDO -> 右 VOUT+FB/ADJ+Cout）。"""
    region = ctx.region
    if region is None:
        raise TemplateError("ldo_regulator 模板需要 region（分区边界）")
    by_ref = ctx.by_ref
    roles = ctx.options.get("ldo_roles") or {}
    if not isinstance(roles, dict):
        roles = {}
    chip_ref = str(roles.get("chip") or "")
    chip_refs = [chip_ref] if chip_ref in by_ref else [
        r for r in (ctx.grouped.get("chip") or []) if r in by_ref
    ]
    if not chip_refs and by_ref:
        chip_refs = [max(by_ref.values(), key=lambda c: (len(c.part.pins), c.ref)).ref]
    if len(chip_refs) != 1:
        raise TemplateError(
            f"ldo_regulator 模板需要且只需要一颗主芯片（chip 槽）；收到：{'、'.join(chip_refs) or '无'}"
        )
    chip = by_ref[chip_refs[0]]
    chip.rotation, chip.mirror = 0.0, False
    chip.bbox = pin_bbox(chip.part, 0.0, False)
    cx0 = round((region.x1 + region.x2) / 2.0 / 5.0) * 5.0
    cy0 = round((region.y1 + region.y2) / 2.0 / 5.0) * 5.0
    _set_center(chip, cx0, cy0)

    nets = merge_net_sources(ctx.net_groups or {}, ctx.nets)
    pin_net = _pin_net_map(nets)

    offs = rotated_offsets(chip.part, 0.0, False)
    chip_pins = {str(n): (round(chip.x + ox, 4), round(chip.y + oy, 4)) for n, (ox, oy) in offs.items()}
    rx = max(xy[0] for xy in chip_pins.values())
    lx = min(xy[0] for xy in chip_pins.values())
    mid_x = (lx + rx) / 2.0

    def _chip_pins_for_net(net_name: str, prefer_side: str = "") -> list[tuple[str, tuple[float, float]]]:
        hits = [
            (num, xy) for num, xy in chip_pins.items()
            if net_name and pin_net.get((chip.ref, num)) == net_name
        ]
        if prefer_side == "right":
            rs = [h for h in hits if h[1][0] >= mid_x]
            if rs:
                hits = rs
        elif prefer_side == "left":
            ls = [h for h in hits if h[1][0] <= mid_x]
            if ls:
                hits = ls
        hits.sort(key=lambda h: (-h[1][1], h[0]))
        return hits

    vin_net = str(roles.get("vin_net") or "")
    vout_net = str(roles.get("vout_net") or "")
    fb_net = str(roles.get("fb_net") or "")
    gnd_net = str(roles.get("gnd_net") or "GND")

    placed_comps: list[Any] = [chip]
    placed_refs: set[str] = {chip.ref}
    slot_of: dict[str, str] = {chip.ref: "chip"}
    warnings: list[str] = []

    # ---- 1. 右侧输出级：VOUT 总线 + 可选 FB/ADJ 分压或 NR/SET 旁路 + Cout 输出电容排 ----
    from .patterns import is_gnd
    vout_hits = _chip_pins_for_net(vout_net, prefer_side="right")
    y_vout_top = vout_hits[0][1][1] if vout_hits else round(chip.y + 20.0, 4)
    has_right_gnd = any(
        xy[0] >= mid_x and is_gnd(pin_net.get((chip.ref, num), ""))
        for num, xy in chip_pins.items()
    )

    fb_top_ref = str(roles.get("fb_top") or "")
    fb_bot_ref = str(roles.get("fb_bot") or "")
    fb_cff_ref = str(roles.get("fb_cff") or "")
    fb_shunt_refs = [r for r in (roles.get("fb_shunts") or []) if r in by_ref and r not in placed_refs]

    fb_top_comp = by_ref.get(fb_top_ref) if (fb_top_ref and fb_top_ref not in placed_refs) else None
    fb_bot_comp = by_ref.get(fb_bot_ref) if (fb_bot_ref and fb_bot_ref not in placed_refs) else None
    fb_cff_comp = by_ref.get(fb_cff_ref) if (fb_cff_ref and fb_cff_ref not in placed_refs) else None

    # 若芯片右侧底部有 GND 脚，FB/Cout 留足横向净空给芯片 GND 短线与朝下旗标
    fb_x = round(rx + (58.0 if has_right_gnd else 45.0), 4)
    right_cursor_x = round(rx + (42.0 if has_right_gnd else 35.0), 4)
    fb_shunt_comps: list[Any] = []

    if fb_top_comp is not None and len(fb_top_comp.part.pins) == 2:
        pts_ft = _buck_place_by_pin(
            fb_top_comp, pin_net, False, {"top": vout_net, "bottom": fb_net},
            "top", (fb_x, y_vout_top),
        )
        placed_comps.append(fb_top_comp)
        placed_refs.add(fb_top_ref)
        slot_of[fb_top_ref] = "fb_top"
        right_cursor_x = fb_x
        if fb_cff_comp is not None and len(fb_cff_comp.part.pins) == 2:
            cff_x = round(fb_x + 30.0, 4)
            _buck_place_by_pin(
                fb_cff_comp, pin_net, False, {"top": vout_net, "bottom": fb_net},
                "top", (cff_x, y_vout_top),
            )
            placed_comps.append(fb_cff_comp)
            placed_refs.add(fb_cff_ref)
            slot_of[fb_cff_ref] = "fb_cff"
            right_cursor_x = cff_x
        fb_mid_y = round(pts_ft["bottom"][1] - 10.0, 4)
        if fb_bot_comp is not None and len(fb_bot_comp.part.pins) == 2:
            _buck_place_by_pin(
                fb_bot_comp, pin_net, False, {"top": fb_net, "bottom": gnd_net},
                "top", (fb_x, fb_mid_y),
            )
            placed_comps.append(fb_bot_comp)
            placed_refs.add(fb_bot_ref)
            slot_of[fb_bot_ref] = "fb_bot"
        shunt_x = round(right_cursor_x + 32.0, 4)
        for idx_s, sref in enumerate(fb_shunt_refs):
            scomp = by_ref[sref]
            if len(scomp.part.pins) != 2:
                continue
            _buck_place_by_pin(
                scomp, pin_net, False, {"top": fb_net, "bottom": gnd_net},
                "top", (shunt_x, fb_mid_y),
            )
            placed_comps.append(scomp)
            placed_refs.add(sref)
            slot_of[sref] = f"fb_shunt#{idx_s}"
            fb_shunt_comps.append(scomp)
            right_cursor_x = shunt_x
            shunt_x = round(shunt_x + 32.0, 4)
        cout_x = round(right_cursor_x + 40.0, 4)
    elif fb_bot_comp is not None or fb_shunt_refs:
        # 无 fb_top：固定输出低噪 LDO 的 NR/BYP 旁路电容，或 LT3045 的 SET 电阻+电容到 GND
        fb_hits = _chip_pins_for_net(fb_net, prefer_side="right")
        y_fb = fb_hits[0][1][1] if fb_hits else round(y_vout_top - 20.0, 4)
        shunt_list = ([fb_bot_ref] if fb_bot_comp is not None else []) + list(fb_shunt_refs)
        sx = fb_x
        for idx_s, sref in enumerate(shunt_list):
            if sref not in by_ref or sref in placed_refs:
                continue
            scomp = by_ref[sref]
            if len(scomp.part.pins) != 2:
                continue
            _buck_place_by_pin(
                scomp, pin_net, False, {"top": fb_net, "bottom": gnd_net},
                "top", (sx, y_fb),
            )
            placed_comps.append(scomp)
            placed_refs.add(sref)
            slot_of[sref] = f"fb_shunt#{idx_s}"
            fb_shunt_comps.append(scomp)
            right_cursor_x = sx
            sx = round(sx + 32.0, 4)
        cout_x = round(right_cursor_x + 40.0, 4)
    else:
        cout_x = round(rx + (52.0 if has_right_gnd else 40.0), 4)

    # 输出电容并联排（Cout）：顶脚严格对齐 y_vout_top，小电容靠内、大电容靠外
    cout_refs = [r for r in (roles.get("cout") or []) if r in by_ref and r not in placed_refs]
    for idx_co, cref in enumerate(cout_refs):
        ccomp = by_ref[cref]
        if len(ccomp.part.pins) != 2:
            continue
        _buck_place_by_pin(
            ccomp, pin_net, False, {"top": vout_net, "bottom": gnd_net},
            "top", (cout_x, y_vout_top),
        )
        placed_comps.append(ccomp)
        placed_refs.add(cref)
        slot_of[cref] = f"cout#{idx_co}"
        cout_x = round(cout_x + 35.0, 4)

    # 右侧状态上拉（PGOOD/PG）
    pgood_items = list(roles.get("pgood_pulls") or [])
    for idx_pg, pg in enumerate(pgood_items):
        pref = str(pg.get("ref") or "")
        pnum = str(pg.get("pin_num") or "")
        pnet = str(pg.get("pin_net") or "")
        pull_net = str(pg.get("pull_net") or "")
        if pref not in by_ref or pref in placed_refs or pnum not in chip_pins:
            continue
        pcomp = by_ref[pref]
        if len(pcomp.part.pins) != 2:
            continue
        py = chip_pins[pnum][1]
        pg_x = round(max(rx + 42.0, cout_x + 15.0) if (fb_top_comp is not None) else (rx + 42.0), 4)
        _buck_place_by_pin(
            pcomp, pin_net, True, {"left": pnet, "right": pull_net},
            "left", (pg_x, py),
        )
        placed_comps.append(pcomp)
        placed_refs.add(pref)
        slot_of[pref] = f"pgood#{idx_pg}"

    # ---- 2. 左侧输入级：先排 EN/SHDN/BIAS 控制支路，再在其左侧平齐 VIN 母线排 Cin ----
    # 这样 Cin 下方完全开阔，GND 旗标稳稳朝下，且 Cin — LDO — Cout 保持同一水平功率主干；
    # 若 EN 上拉电阻另一端就是 VIN（最常见），直接垂直并入上方 VIN 主干，消除多余输入电源旗标。
    vin_hits = _chip_pins_for_net(vin_net, prefer_side="left")
    y_vin_top = vin_hits[0][1][1] if vin_hits else round(chip.y + 20.0, 4)
    vin_bus_x = round(lx - 15.0, 4)

    ctrl_branches = list(roles.get("ctrl_branches") or [])
    ctrl_branches.sort(key=lambda b: chip_pins.get(str(b.get("pin_num") or ""), (0.0, 0.0))[1])
    ctrl_x = round(lx - 22.0, 4)
    ctrl_left_edge = lx
    ctrl_has_non_vin_left_flag = False
    vin_tap_refs: list[str] = []
    for idx_c, br in enumerate(ctrl_branches):
        pnum = str(br.get("pin_num") or "")
        pnet = str(br.get("pin_net") or "")
        kind = str(br.get("kind") or "")
        if pnum not in chip_pins:
            continue
        py = chip_pins[pnum][1]
        if kind == "shunt":
            sref = str(br.get("bot_ref") or "")
            if sref in by_ref and sref not in placed_refs and len(by_ref[sref].part.pins) == 2:
                _buck_place_by_pin(
                    by_ref[sref], pin_net, False, {"top": pnet, "bottom": gnd_net},
                    "top", (ctrl_x, py),
                )
                placed_comps.append(by_ref[sref])
                placed_refs.add(sref)
                slot_of[sref] = f"ctrl_shunt#{idx_c}"
                ctrl_left_edge = min(ctrl_left_edge, ctrl_x)
                ctrl_x = round(ctrl_x - 50.0, 4)
        elif kind == "divider":
            tref = str(br.get("top_ref") or "")
            bref = str(br.get("bot_ref") or "")
            tnet = str(br.get("top_net") or "")
            if (tref in by_ref and bref in by_ref
                    and tref not in placed_refs and bref not in placed_refs
                    and len(by_ref[tref].part.pins) == 2 and len(by_ref[bref].part.pins) == 2):
                _buck_place_by_pin(
                    by_ref[bref], pin_net, False, {"top": pnet, "bottom": gnd_net},
                    "top", (ctrl_x, py),
                )
                pts_t = _buck_place_by_pin(
                    by_ref[tref], pin_net, True, {"right": pnet, "left": tnet},
                    "right", (round(ctrl_x - 18.0, 4), py),
                )
                placed_comps.extend([by_ref[bref], by_ref[tref]])
                placed_refs.update([bref, tref])
                slot_of[bref] = f"ctrl_div_bot#{idx_c}"
                slot_of[tref] = f"ctrl_div_top#{idx_c}"
                left_x_t = pts_t["left"][0]
                ctrl_left_edge = min(ctrl_left_edge, left_x_t)
                if tnet == vin_net:
                    vin_tap_refs.append(tref)
                else:
                    ctrl_has_non_vin_left_flag = True
                ctrl_x = round(left_x_t - 35.0, 4)
        elif kind == "pull":
            tref = str(br.get("top_ref") or "")
            tnet = str(br.get("top_net") or "")
            if tref in by_ref and tref not in placed_refs and len(by_ref[tref].part.pins) == 2:
                pts_t = _buck_place_by_pin(
                    by_ref[tref], pin_net, True, {"right": pnet, "left": tnet},
                    "right", (ctrl_x, py),
                )
                placed_comps.append(by_ref[tref])
                placed_refs.add(tref)
                slot_of[tref] = f"ctrl_pull#{idx_c}"
                left_x_t = pts_t["left"][0]
                ctrl_left_edge = min(ctrl_left_edge, left_x_t)
                if tnet == vin_net:
                    vin_tap_refs.append(tref)
                else:
                    ctrl_has_non_vin_left_flag = True
                ctrl_x = round(left_x_t - 35.0, 4)

    cin_refs = [r for r in (roles.get("cin") or []) if r in by_ref and r not in placed_refs]
    if ctrl_left_edge < lx - 0.5:
        cin_gap = 58.0 if ctrl_has_non_vin_left_flag else 42.0
        cin_x = round(min(vin_bus_x - 30.0, ctrl_left_edge - cin_gap), 4)
    else:
        cin_x = round(vin_bus_x - 30.0, 4)
    for idx_ci, cref in enumerate(cin_refs):
        ccomp = by_ref[cref]
        if len(ccomp.part.pins) != 2:
            continue
        _buck_place_by_pin(
            ccomp, pin_net, False, {"top": vin_net, "bottom": gnd_net},
            "top", (cin_x, y_vin_top),
        )
        placed_comps.append(ccomp)
        placed_refs.add(cref)
        slot_of[cref] = f"cin#{idx_ci}"
        cin_x = round(cin_x - 35.0, 4)

    # 未被角色覆盖的剩余件兜底放芯片正下方
    leftover = [c for c in by_ref.values() if c.ref not in placed_refs]
    if leftover:
        bx = round(chip.x - 40.0, 4)
        by = round(min(xy[1] for xy in chip_pins.values()) - 70.0, 4)
        for idx_l, lcomp in enumerate(leftover):
            lcomp.rotation, lcomp.mirror = 0.0, False
            lcomp.bbox = pin_bbox(lcomp.part, 0.0, False)
            _set_center(lcomp, bx + idx_l * 55.0, by)
            placed_comps.append(lcomp)
            placed_refs.add(lcomp.ref)
            slot_of[lcomp.ref] = f"extra#{idx_l}"

    frag = _filter_finish(ctx, placed_comps, slot_of, pin_net, warnings)

    # ---- 3. 生成精确正交 wire_hints ----
    final_chip_pins = {
        str(p.number): _filter_pin_xy(chip, str(p.number))
        for p in chip.part.pins
    }
    final_rx = max(xy[0] for xy in final_chip_pins.values() if xy is not None)
    final_lx = min(xy[0] for xy in final_chip_pins.values() if xy is not None)
    final_mid_x = (final_lx + final_rx) / 2.0

    def _final_chip_pins_for(net_name: str, prefer_side: str = "") -> list[tuple[float, float]]:
        pts = [
            xy for num, xy in final_chip_pins.items()
            if xy is not None and net_name and pin_net.get((chip.ref, num)) == net_name
        ]
        if prefer_side == "right":
            rs = [p for p in pts if p[0] >= final_mid_x]
            if rs:
                pts = rs
        elif prefer_side == "left":
            ls = [p for p in pts if p[0] <= final_mid_x]
            if ls:
                pts = ls
        pts.sort(key=lambda p: -p[1])
        return pts

    # 3a. VIN 左侧输入总线（多 VIN 脚自动竖向汇流 + 水平贯通至最左侧 Cin + EN 上拉直并入主干）
    vin_pts = _final_chip_pins_for(vin_net, prefer_side="left")
    if vin_net and vin_pts and (cin_refs or vin_tap_refs):
        cin_top_pts = [
            xy for cr in cin_refs
            if (xy := _buck_pin_xy_of_net(by_ref[cr], pin_net, vin_net)) is not None
        ]
        tap_pts = [
            xy for tr in vin_tap_refs
            if tr in placed_refs and (xy := _buck_pin_xy_of_net(by_ref[tr], pin_net, vin_net)) is not None
        ]
        rail_y = cin_top_pts[0][1] if cin_top_pts else vin_pts[0][1]
        all_xs = [p[0] for p in cin_top_pts] + [p[0] for p in tap_pts]
        if all_xs:
            leftmost_x = min(all_xs)
            vbus_x = round(final_lx - 15.0, 4)
            vpaths: list[list[tuple[float, float]]] = []
            if len(vin_pts) == 1 and abs(vin_pts[0][1] - rail_y) <= 0.1:
                vpaths.append([vin_pts[0], (leftmost_x, rail_y)])
            else:
                for pxy in vin_pts:
                    vpaths.append([pxy, (vbus_x, pxy[1])])
                bus_top = max(vin_pts[0][1], rail_y)
                bus_bot = min(vin_pts[-1][1], rail_y)
                if abs(bus_top - bus_bot) > 0.1:
                    vpaths.append([(vbus_x, bus_bot), (vbus_x, bus_top)])
                vpaths.append([(vbus_x, rail_y), (leftmost_x, rail_y)])
            for txy in tap_pts:
                if abs(txy[1] - rail_y) > 0.1:
                    vpaths.append([txy, (txy[0], rail_y)])
            frag.wire_hints[vin_net] = vpaths

    # 3b. VOUT 右侧输出总线（多 VOUT 脚自动竖向汇流 + 水平贯通 FB_TOP / Cff / Cout，右端自动挂输出电源旗标）
    vout_pts = _final_chip_pins_for(vout_net, prefer_side="right")
    if vout_net and vout_pts:
        vout_rail_pts: list[tuple[float, float]] = []
        for cref_v in [fb_top_ref, fb_cff_ref] + cout_refs:
            if cref_v and cref_v in placed_refs:
                xy_v = _buck_pin_xy_of_net(by_ref[cref_v], pin_net, vout_net)
                if xy_v is not None:
                    vout_rail_pts.append(xy_v)
        if vout_rail_pts:
            vo_top = vout_pts[0][1]
            vo_bot = vout_pts[-1][1]
            rightmost_x = max(p[0] for p in vout_rail_pts)
            vob_x = round(final_rx + 15.0, 4)
            if len(vout_pts) == 1:
                frag.wire_hints[vout_net] = [[vout_pts[0], (rightmost_x, vo_top)]]
            else:
                vopaths = [[pxy, (vob_x, pxy[1])] for pxy in vout_pts]
                vopaths.append([(vob_x, vo_bot), (vob_x, vo_top)])
                vopaths.append([(vob_x, vo_top), (rightmost_x, vo_top)])
                frag.wire_hints[vout_net] = vopaths

    # 3c. FB/ADJ/NR/SET 反馈或旁路网络
    fb_pts = _final_chip_pins_for(fb_net, prefer_side="right")
    if fb_net and fb_pts:
        if fb_top_comp is not None and fb_bot_comp is not None:
            ft_xy = _buck_pin_xy_of_net(fb_top_comp, pin_net, fb_net)
            fb_xy = _buck_pin_xy_of_net(fb_bot_comp, pin_net, fb_net)
            if ft_xy and fb_xy:
                fpaths: list[list[tuple[float, float]]] = [[ft_xy, fb_xy]]
                if abs(fb_pts[0][1] - ft_xy[1]) <= 0.1:
                    fpaths.append([fb_pts[0], ft_xy])
                elif abs(fb_pts[0][1] - fb_xy[1]) <= 0.1:
                    fpaths.append([fb_pts[0], fb_xy])
                else:
                    jog_x = round(ft_xy[0] - 15.0, 4)
                    fpaths.append([fb_pts[0], (jog_x, fb_pts[0][1]), (jog_x, ft_xy[1]), ft_xy])
                if fb_cff_comp is not None:
                    cff_xy = _buck_pin_xy_of_net(fb_cff_comp, pin_net, fb_net)
                    if cff_xy:
                        fpaths.append([ft_xy, cff_xy])
                if fb_shunt_comps:
                    sh_pts = [
                        xy for sc in fb_shunt_comps
                        if (xy := _buck_pin_xy_of_net(sc, pin_net, fb_net)) is not None
                    ]
                    if sh_pts:
                        far_sh = max(sh_pts, key=lambda p: p[0])
                        fpaths.append([fb_xy, far_sh])
                frag.wire_hints[fb_net] = fpaths
        elif fb_shunt_comps:
            sh_pts = [
                xy for sc in fb_shunt_comps
                if (xy := _buck_pin_xy_of_net(sc, pin_net, fb_net)) is not None
            ]
            if sh_pts:
                far_sh = max(sh_pts, key=lambda p: p[0])
                if abs(fb_pts[0][1] - far_sh[1]) <= 0.1:
                    frag.wire_hints[fb_net] = [[fb_pts[0], far_sh]]
                else:
                    frag.wire_hints[fb_net] = [[fb_pts[0], (sh_pts[0][0], fb_pts[0][1]), sh_pts[0], far_sh]]

    # 3d. 左侧控制支路
    for br in ctrl_branches:
        pnum = str(br.get("pin_num") or "")
        pnet = str(br.get("pin_net") or "")
        pxy = final_chip_pins.get(pnum)
        if not pnet or pxy is None:
            continue
        bot_ref = str(br.get("bot_ref") or "")
        top_ref = str(br.get("top_ref") or "")
        bot_xy = _buck_pin_xy_of_net(by_ref[bot_ref], pin_net, pnet) if (bot_ref and bot_ref in placed_refs) else None
        top_xy = _buck_pin_xy_of_net(by_ref[top_ref], pin_net, pnet) if (top_ref and top_ref in placed_refs) else None
        if bot_xy is not None and top_xy is not None:
            if abs(bot_xy[1] - pxy[1]) <= 0.1 and abs(top_xy[1] - pxy[1]) <= 0.1:
                pts_c = sorted([pxy, bot_xy, top_xy], key=lambda p: -p[0])
                frag.wire_hints[pnet] = [[pts_c[0], pts_c[-1]]]
            else:
                frag.wire_hints[pnet] = [[pxy, (bot_xy[0], pxy[1]), bot_xy, top_xy]]
        elif bot_xy is not None:
            frag.wire_hints[pnet] = [[pxy, (bot_xy[0], pxy[1]), bot_xy]] if abs(bot_xy[1] - pxy[1]) > 0.1 else [[pxy, bot_xy]]
        elif top_xy is not None:
            frag.wire_hints[pnet] = [[pxy, (top_xy[0], pxy[1]), top_xy]] if abs(top_xy[1] - pxy[1]) > 0.1 else [[pxy, top_xy]]

    # 3e. 右侧状态输出上拉
    for pg in pgood_items:
        pnum = str(pg.get("pin_num") or "")
        pnet = str(pg.get("pin_net") or "")
        pref = str(pg.get("ref") or "")
        pxy = final_chip_pins.get(pnum)
        if not pnet or pxy is None or pref not in placed_refs:
            continue
        xy_p = _buck_pin_xy_of_net(by_ref[pref], pin_net, pnet)
        if xy_p is not None:
            frag.wire_hints[pnet] = [[pxy, xy_p]]

    return frag


@register_topology("mfb_filter")
def _layout_mfb_filter(ctx: SolveContext) -> Fragment:
    p = _filter_prepare(ctx)
    amp = p["amp"]
    pin_net = p["pin_net"]
    amp_pins = p["amp_pins"]
    amp_net = p["amp_net"]
    role_pin = p["role_pin"]
    sc = _filter_slot_comps(ctx, ("z1", "z2", "z3", "z4", "z5"), "MFB")
    z1, z2, z3, z4, z5 = (sc["z1"], sc["z2"], sc["z3"], sc["z4"], sc["z5"])

    in_n = amp_pins[role_pin["in_n"]]
    out_pin = amp_pins[role_pin["out"]]
    inn_net = amp_net.get(role_pin["in_n"], "")
    out_net = amp_net.get(role_pin["out"], "")
    s_n = 1.0 if in_n[1] > amp.y else -1.0     # IN-/反馈所在侧

    node_x = _filter_shared_net([z1, z2, z3, z4], pin_net) \
        or _filter_shared_net([z1, z2], pin_net)
    vin_net = _filter_other_net(z1, pin_net, node_x)
    z3_left = node_x or _filter_other_net(z3, pin_net, out_net)
    z3_right = out_net if out_net in _filter_pin_nets(z3, pin_net) \
        else _filter_other_net(z3, pin_net, z3_left)
    z4_far = _filter_other_net(z4, pin_net, node_x)
    z5_left = inn_net if inn_net in _filter_pin_nets(z5, pin_net) \
        else _filter_other_net(z5, pin_net, out_net)

    # 输入链：IN- 左侧同高，z2 靠运放、z1 更左
    _filter_place(z2, pin_net, in_n[0] - 50.0, in_n[1], True,
                  {"left": node_x, "right": inn_net})
    _filter_place(z1, pin_net, in_n[0] - 120.0, in_n[1], True,
                  {"left": vin_net, "right": node_x})
    # z4：从节点 X 向下挂（GND 侧朝下），偏移按 p3 页手工微调后的位置标定
    _z4_dx, _z4_dy = _MFB_Z4_INN_OFFSET
    _filter_place(z4, pin_net, in_n[0] + _z4_dx, in_n[1] - s_n * abs(_z4_dy),
                  False,
                  {"top": node_x, "bottom": z4_far})
    # z3：X→OUT 的反馈电阻，在 IN- 所在一侧的上/下方
    _z3_dx, _z3_dy = _MFB_Z3_OFFSET
    _filter_place(z3, pin_net, amp.x + _z3_dx, amp.y + s_n * _z3_dy, True,
                  {"left": z3_left, "right": z3_right})
    # z5：IN-→OUT 的反馈件（典型为低通的 C2），**竖放**在运放上方：
    # 轴线对齐运放 IN- 引脚（x = in_n.x），上边引脚（OUT 端）落在 z3 水平轴线上。
    _z5_dx, _z5_dy = _MFB_Z5_OFFSET
    _z5_sides = ({"top": out_net, "bottom": z5_left} if s_n > 0
                 else {"top": z5_left, "bottom": out_net})
    _filter_place(z5, pin_net, amp.x + _z5_dx, amp.y + s_n * _z5_dy, False,
                  _z5_sides)

    comps = [amp, z1, z2, z3, z4, z5]
    slot_of = {amp.ref: "amp", z1.ref: "z1", z2.ref: "z2",
               z3.ref: "z3", z4.ref: "z4", z5.ref: "z5"}
    warnings: list[str] = []
    if inn_net and inn_net not in _filter_pin_nets(z2, pin_net):
        warnings.append(
            f"MFB 提示：{z2.ref}（z2）没有接到运放 IN- 网络 {inn_net!r}；"
            "请确认 z2 分配是否正确")
    return _filter_finish(ctx, comps, slot_of, pin_net, warnings)


def _plan_group(raw_group: dict[str, Any], comps_by_ref: dict[str, Any],
                pin_net: dict[tuple[str, str], str], nets: dict[str, list[str]],
                net_groups: dict[str, list[tuple[str, str]]] | None = None,
                region=None,
                orig_poses: dict[str, tuple[float, float, float, bool]] | None = None,
                ) -> GroupPlan:
    label = str(raw_group.get("label") or "").strip()
    if not label:
        raise TemplateError("二级分区缺少 label")
    tpl_name = str(raw_group.get("template") or "").strip()
    if not tpl_name:
        raise TemplateError(f"二级分区 {label!r} 缺少 template")
    tpl = get_template(tpl_name)
    # 组上可按需覆盖模板参数：source/sink/axis 是串并联语义，side_gap 等是
    # 几何间距（小分区里可把 opamp 手工模板的间距整体等比缩小）。
    # 约定优于配置：chip_container 开启 wire_direct 时默认收紧为 30/30，显式值优先。
    if tpl.name.startswith("chip_container") and raw_group.get("wire_direct"):
        if not raw_group.get("side_gap"):
            tpl = replace(tpl, side_gap=30.0)
        if not raw_group.get("ring_gap"):
            tpl = replace(tpl, ring_gap=30.0)
    for _key in ("source", "sink", "axis", "side_gap", "ring_gap", "pin_gap", "branch_gap"):
        if raw_group.get(_key) and getattr(tpl, _key) != raw_group.get(_key):
            _val = raw_group.get(_key)
            if _key not in ("source", "sink", "axis"):
                _val = float(_val)
            tpl = replace(tpl, **{_key: _val})

    # members 可以显式给，也可以完全由 slots 推导——AI 不该把同一批位号写两遍。
    members = [str(r) for r in (raw_group.get("members") or [])]
    if not members:
        members = _members_from_slots(raw_group, tpl)
    if not members:
        if not tpl.requires_slots:
            raise TemplateError(
                f"二级分区 {label!r} 没有 members；模板 {tpl.name} 的器件角色由网表推导，"
                "但**仍需列出参与布局的器件位号**"
            )
        raise TemplateError(f"二级分区 {label!r} 没有 members，也没给 slots")
    pairs = normalize_assignment(raw_group, members, tpl) if tpl.requires_slots else []

    comps = []
    for ref in members:
        comp = comps_by_ref.get(ref)
        if comp is None:
            raise TemplateError(f"二级分区 {label!r} 引用了未定义器件 {ref!r}")
        comps.append(comp)
    by_ref = {c.ref: c for c in comps}
    pins_by_ref = {c.ref: [p.number for p in c.part.pins] for c in comps}

    # 串联类模板按网表校正上下顺序（见 _fix_series_order）：
    # 「电阻在上」只是模板默认，实际接法可能相反。
    group_warnings: list[str] = []
    if pairs:
        pairs = _fix_series_order(pairs, by_ref, pin_net, tpl, group_warnings)

    # 槽位实例：按**相对依赖拓扑序**展开，repeat 槽位按分配顺序
    grouped: dict[str, list[str]] = {}
    for ref, slot_name in pairs:
        grouped.setdefault(slot_name, []).append(ref)

    # 按 topology 查注册表分派。新增形态只要注册一个有同样签名的 solver，
    # 这里不用改——这是"底层模板可被上层复用、新模板可增量补充"的前提。
    solver = get_topology_solver(tpl.topology)
    children = raw_group.get("children") or []
    if children and not isinstance(children, list):
        raise TemplateError(f"二级分区 {label!r} 的 children 必须是数组")

    def _plan_child(raw_child: dict[str, Any]) -> "GroupPlan":
        """容器递归规划子块：与顶层走同一套解析，所以子块可以是任意模板。"""
        if not isinstance(raw_child, dict):
            raise TemplateError(f"分区 {label!r} 的 children 元素必须是对象")
        child = _plan_group(raw_child, comps_by_ref, pin_net, nets, net_groups, region,
                            orig_poses=orig_poses)
        # 子块的告警要冒泡到父块，否则像"串联顺序被自动交换"这种提示会被吞掉
        group_warnings.extend(child.fragment.warnings)
        return child

    frag = solver(SolveContext(
        tpl=tpl, grouped=grouped, by_ref=by_ref,
        pin_net=pin_net, nets=nets, pins_by_ref=pins_by_ref,
        net_groups=dict(net_groups or {}),
        children=list(children),
        plan_child=_plan_child if children else None,
        region=region,
        orig_poses=dict(orig_poses or {}),
        options={
            # 显式写了 flip/vertical_flip/mirror_y → bool；都没写 → None，
            # 让各模板决定自己的默认朝向（如 sk_filter 默认 + 在上、- 在下）。
            "flip": (bool(raw_group.get("flip")
                          or raw_group.get("vertical_flip")
                          or raw_group.get("mirror_y"))
                     if any(k in raw_group for k in
                            ("flip", "vertical_flip", "mirror_y"))
                     else None),
            "buck_roles": raw_group.get("buck_roles"),
            "boost_roles": raw_group.get("boost_roles"),
            "buck_boost_roles": raw_group.get("buck_boost_roles"),
            "ldo_roles": raw_group.get("ldo_roles"),
        },
    ))

    place = str(raw_group.get("place") or tpl.default_place or "right")
    # 记录"place 是用户显式写的还是模板默认值"。容器要区分这两者：
    # 模板默认 too 只是**兜底**（比如 bridge_4arm 默认 below），
    # 不能当成"用户指定放到下方"，否则只接电源的子块会被迫下移而不是保持原位。
    place_explicit = bool(raw_group.get("place"))
    zone = raw_group.get("zone") or raw_group.get("bbox")
    if zone is not None:
        if not (isinstance(zone, (list, tuple)) and len(zone) == 4):
            raise TemplateError(f"分区 {label!r} 的 zone 必须是 [x1,y1,x2,y2]")
        place = "zone"
        place_explicit = True
    plan = GroupPlan(label=label, template=tpl.name, place=place,
                     fragment=frag,
                     zone=[float(v) for v in zone] if zone else None)
    plan.place_explicit = place_explicit
    plan.chain_max_per_row = int(raw_group.get("chain_max_per_row") or 0)
    plan.locked_axis = str(raw_group.get("axis") or "").strip().lower()
    # 级联对齐：把本组放到参照组右侧并与其运放（或接口端口）同高
    plan.align_to = str(raw_group.get("align_to")
                        or raw_group.get("cascade_after") or "").strip()
    if plan.align_to:
        plan.align = str(raw_group.get("align") or "amp").strip().lower()
        if plan.align not in ("amp", "ports"):
            raise TemplateError(
                f"分区 {label!r} 的 align={plan.align!r} 不合法；只支持 amp / ports")
    # 组内产生的提示（如串联顺序被自动交换）要能传到上层报告里
    if group_warnings:
        frag.warnings.extend(group_warnings)
    # chip_container 的子块已经由容器在整块分区内摆好，不能再被组间拼装当独立组搬一次。
    # opamp 等「组内带 children」的模板仍由组间拼装决定整组落位（组内相对关系不动），
    # 否则多个运放组会全部堆在分区中心互相重叠。
    if children and tpl.topology == "chip_container":
        plan.place = "center"
    return plan


# ---------------------------------------------------------------------------
# 组间拼装
# ---------------------------------------------------------------------------

def _side_key(place: str) -> str | None:
    """把 place 归到四条边之一；左右两侧各只有一列，上下两侧各只有一行。"""
    if place in ("left", "edge_left"):
        return "left"
    if place in ("right", "edge_right"):
        return "right"
    if place in ("above", "edge_top"):
        return "above"
    if place in ("below", "edge_bottom"):
        return "below"
    return None


def _ideal_center(plan: GroupPlan, anchor: GroupPlan, inner: tuple[float, float, float, float],
                  gap: float, boundary: dict[str, float]) -> tuple[float, float]:
    """算该组的理想中心。

    ``edge_*`` 是**贴分区边**，与 ``left/right/above/below``（贴芯片边）是两回事：
    排针这类接口器件要靠图页边，否则会被挤到芯片旁边、占掉布线通道。
    同侧的第 n 个组沿该侧向外叠一层，而不是和第一个组抢同一列。
    """
    x1, y1, x2, y2 = inner
    ax0, ay0, ax1, ay1 = anchor.bbox
    acx, acy = anchor.center
    w, h = plan.width, plan.height
    place = plan.place

    if place == "edge_left":
        return (x1 + w / 2.0, boundary.get("edge_left", acy))
    if place == "edge_right":
        return (x2 - w / 2.0, boundary.get("edge_right", acy))
    if place == "edge_top":
        return (boundary.get("edge_top", acx), y2 - h / 2.0)
    if place == "edge_bottom":
        return (boundary.get("edge_bottom", acx), y1 + h / 2.0)

    side = _side_key(place) or "right"
    if side == "left":
        outer = boundary.get("left", ax0)
        return (outer - gap - w / 2.0, acy)
    if side == "right":
        outer = boundary.get("right", ax1)
        return (outer + gap + w / 2.0, acy)
    if side == "above":
        outer = boundary.get("above", ay1)
        return (acx, outer + gap + h / 2.0)
    if side == "below":
        outer = boundary.get("below", ay0)
        return (acx, outer - gap - h / 2.0)
    return (acx, acy)


def _push_boundary(boundary: dict[str, float], plan: GroupPlan, gap: float) -> None:
    """记录该组占掉的那一侧，后续同侧的组往外叠。

    贴边的组（edge_*）沿边**纵向**排开：第二个贴边组放到第一个的下方/上方，
    而不是横向挤进图页内——横向挤会占掉本该留给布线的通道。
    """
    x0, y0, x1, y1 = plan.bbox
    place = plan.place
    if place == "edge_left":
        boundary["edge_left"] = boundary.get("edge_left", plan.center[1]) - (y1 - y0) * 0.5 - gap
        return
    if place == "edge_right":
        boundary["edge_right"] = boundary.get("edge_right", plan.center[1]) - (y1 - y0) * 0.5 - gap
        return
    if place == "edge_top":
        boundary["edge_top"] = boundary.get("edge_top", plan.center[0]) + (x1 - x0) * 0.5 + gap
        return
    if place == "edge_bottom":
        boundary["edge_bottom"] = boundary.get("edge_bottom", plan.center[0]) + (x1 - x0) * 0.5 + gap
        return
    side = _side_key(place)
    if side is None:
        return
    if side == "left":
        boundary["left"] = min(boundary.get("left", x1), x0)
    elif side == "right":
        boundary["right"] = max(boundary.get("right", x0), x1)
    elif side == "above":
        boundary["above"] = max(boundary.get("above", y0), y1)
    elif side == "below":
        boundary["below"] = min(boundary.get("below", y1), y0)


def _shared_signal_count(plan: GroupPlan, anchor: GroupPlan) -> int:
    """该组与锚定组共享多少个信号网——共享越多，越该贴着芯片放。"""
    mine = {net for net in plan.ports if _role_of(net) == "signal"}
    theirs = {net for net in anchor.ports if _role_of(net) == "signal"}
    return len(mine & theirs)


def _side_axis(place: str) -> str | None:
    """该 place 下「可以自由滑动」的轴：左右置放滑 y，上下置放滑 x。"""
    if place in ("left", "right", "edge_left", "edge_right"):
        return "y"
    if place in ("above", "below", "edge_top", "edge_bottom"):
        return "x"
    return None

def _aligned_center(plan: GroupPlan, place: str,
                    partner_pins: dict[str, list[tuple[float, float]]]) -> float | None:
    """沿自由轴对齐接口脚后，该组「中心」应落在的坐标。

    老师建议里的「对齐接口」落到代码就是这一步：模板只决定同组的相对关系；
    组摆到芯片哪一侧之后，还要沿该侧滑动，让 OSC_IN 的负载电容脚与 MCU 的
    OSC_IN 脚同高，网络才能一条直线接过去，不必绕行。

    返回 None 表示该方位没有自由轴或没有可对齐的信号脚，调用方保持原居中。
    """
    axis = _side_axis(place)
    if axis is None or not partner_pins:
        return None
    idx = 1 if axis == "y" else 0
    cx, cy = plan.center
    center_axis = cy if axis == "y" else cx
    wanted: list[float] = []
    for net, pins in plan.ports.items():
        if _role_of(net) != "signal":
            continue
        partners = partner_pins.get(net) or []
        if not partners:
            continue
        mine = sorted(p[idx] - center_axis for p in pins)
        theirs = sorted(p[idx] for p in partners)
        # 单脚对单脚：直接对齐；多脚：对齐两组中位数，保证整体居中
        wanted.append(theirs[len(theirs) // 2] - mine[len(mine) // 2])
    if not wanted:
        return None
    wanted.sort()
    return wanted[len(wanted) // 2]


def _overlaps(rect: tuple[float, float, float, float],
              placed: Iterable[tuple[float, float, float, float]], tol: float = 0.0) -> bool:
    return any(rects_overlap(rect, other, tol=tol) for other in placed)


def _has_clearance(rect: tuple[float, float, float, float],
                   placed: Iterable[tuple[float, float, float, float]],
                   gap: float) -> bool:
    """rect 与所有已占位置之间至少留出 gap 的净空。

    ⚠️ 不能用 ``rects_overlap(..., tol=gap)`` 代替：那是在**允许真实重叠** gap 个单位，
    不是要求间隙。曾经这样写导致复位组和晶振组视觉上叠了 10 个单位。
    """
    x0, y0, x1, y1 = rect
    grown = (x0 - gap, y0 - gap, x1 + gap, y1 + gap)
    return not _overlaps(grown, placed, tol=0.0)


def _grid(a: float, b: float, step: float) -> list[float]:
    """[a, b] 上按 step 取候选位置，含两端。"""
    if b - a < step:
        return [a]
    out = [a + i * step for i in range(int((b - a) // step) + 1)]
    if out[-1] < b - 1e-9:
        out.append(b)
    return out


def _place_group(plan: GroupPlan, ideal: tuple[float, float],
                 inner: tuple[float, float, float, float],
                 placed: list[tuple[float, float, float, float]],
                 gap: float) -> bool:
    """把整组平移到离理想位置最近的空位（组是刚体，内部相对关系不动）。

    搜索顺序体现方位语义：左右置放的组**先固定列、再沿列滑动**，滑不动才换列；
    上下置放的组先固定行、再沿行滑动。逐格比欧氏距离会让组为了躲开几十单位
    就往芯片外侧多开一列，读图时就成了「同侧串联电路被拆到两列」。
    """
    x1, y1, x2, y2 = inner
    w, h = plan.width, plan.height
    if w > x2 - x1 or h > y2 - y1:
        return False
    axis = _side_axis(plan.place)
    cx, cy = plan.center
    want_x = ideal[0] - w / 2.0      # 理想左边界
    want_y = ideal[1] - h / 2.0      # 理想下边界
    xs = _grid(x1, x2 - w, GRID)
    ys = _grid(y1, y2 - h, GRID)

    def free(x: float, y: float) -> bool:
        return _has_clearance((x, y, x + w, y + h), placed, gap)

    # 在全部空位里取「离理想位置最近」，横向距离作为 tie-break 的更重项：
    # 左右置放的组被挤走时先在同一列上下滑动，实在不行才换列，
    # 否则同侧串联的两级电路会被拆到两列，读图时看不出是一路的。
    best: tuple[tuple[float, float], float, float] | None = None
    for x in xs:
        for y in ys:
            if not free(x, y):
                continue
            dx = abs(x - want_x)
            dy = abs(y - want_y)
            key = (round(dx + dy, 3), round(dx, 3))
            if axis == "x":     # 上下置放：优先在同一行左右滑动
                key = (round(dx + dy, 3), round(dy, 3))
            if best is None or key < best[0]:
                best = (key, x, y)
    if best is None:
        return False
    _key, bx, by = best
    plan.translate(bx - (cx - w / 2.0), by - (cy - h / 2.0))
    return True


def _collect_partner_pins(plans: Iterable[GroupPlan]) -> dict[str, list[tuple[float, float]]]:
    out: dict[str, list[tuple[float, float]]] = {}
    for plan in plans:
        for net, pins in plan.ports.items():
            out.setdefault(net, []).extend(pins)
    return out


def _plan_anchor_y(plan: GroupPlan) -> float:
    """组的「主器件」y：amp 槽（运放本体）优先，否则引脚数最多的器件。

    级联同高对齐用的就是它——两级运放放在同一高度，而不是让引脚去迁就。
    """
    for e in plan.entries:
        if str(e.get("slot") or "") == "amp":
            return float(e["y"])
    if plan.comps:
        main = max(plan.comps, key=lambda c: len(c.part.pins))
        return float(main.y)
    return float(plan.center[1])


def _place_cascade(plan: GroupPlan, ref_plan: GroupPlan, align: str,
                   inner: tuple[float, float, float, float],
                   placed: list[tuple[float, float, float, float]],
                   gap: float) -> bool:
    """把级联组放到参照组右侧并保持同高（整组刚体平移，不改组内关系）。

    返回 False 表示找不到不越界、不重叠的位置，由调用方退回通用避让。
    尝试前不修改 plan：只有确认落位成功才真正 translate，失败时调用方还能
    安全地退回通用避让而不会留下半移位的组。紧密区域里按候选间距逐级收缩，
    避免一个固定 GAP 就把整条级联链判死。
    """
    x1, y1, x2, y2 = inner
    w, h = plan.width, plan.height
    if align == "ports":
        partner = _collect_partner_pins([ref_plan])
        target = _aligned_center(plan, "right", partner)
        dy = (target - plan.center[1]) if target is not None else 0.0
    else:
        dy = _plan_anchor_y(ref_plan) - _plan_anchor_y(plan)
    y0 = plan.bbox[1] + dy
    gaps = sorted(
        {g for g in (gap, 45.0, 35.0, 30.0, 25.0, 20.0, 15.0, 10.0)
         if g <= gap + 1e-6},
        reverse=True,
    )
    for cand_gap in gaps:
        base_left = ref_plan.bbox[2] + cand_gap
        for step in range(0, 60):
            cand_left = base_left + step * 10.0
            if cand_left + w > x2 + 1e-6:
                break
            rect = (cand_left, y0, cand_left + w, y0 + h)
            if (y0 >= y1 - 1e-6 and y0 + h <= y2 + 1e-6
                    and _has_clearance(rect, placed, cand_gap)):
                plan.translate(cand_left - plan.bbox[0], dy)
                return True
    return False


def _split_cascade_rows(
    chain: list[GroupPlan],
    avail_w: float,
    cand_gaps: list[float],
    max_per_row: int = 0,
    prefer_wrap_below_gap: float = 0.0,
    avail_h: float = 0.0,
    row_gap_y: float = 40.0,
) -> list[tuple[list[GroupPlan], float]]:
    """把线性级联链切分成 1 排或多排并排水平链路（每排左→右、各排宽度尽量均衡）。

    - 单排能放下（且未触发 ``max_per_row`` 或长链挤压阈值）时返回单排；
    - 放不下时按最少排数 ``k`` 做动态规划切分，优先均衡各排总宽度与级数
      （例如 4 级拆成 2+2 而不是 3+1，6 级拆成 3+3）。
    """
    n = len(chain)
    if n == 0:
        return []

    def _fit_gap(slice_plans: list[GroupPlan]) -> float | None:
        if max_per_row > 0 and len(slice_plans) > max_per_row:
            return None
        sw = sum(p.width for p in slice_plans)
        ng = len(slice_plans) - 1
        if ng == 0:
            return cand_gaps[0] if sw <= avail_w + 1e-6 else None
        for g in cand_gaps:
            if sw + g * ng <= avail_w + 1e-6:
                return g
        return None

    single_gap = _fit_gap(chain)
    if single_gap is not None:
        # 4 级及以上长链若被迫挤到极窄间距、而分两排高度绰绰有余，则自动分排
        should_soft_wrap = (
            prefer_wrap_below_gap > 0.0
            and n >= 4
            and single_gap < prefer_wrap_below_gap - 1e-6
            and avail_h > 0.0
        )
        if not should_soft_wrap:
            return [(list(chain), single_gap)]

    # 按最少排数 k 搜索最均衡的切分方案
    start_k = 2 if n >= 2 else 1
    for k in range(start_k, n + 1):
        best_choice: tuple[tuple[float, int, float], list[tuple[list[GroupPlan], float]]] | None = None

        def _search(idx: int, rem_k: int, acc: list[tuple[list[GroupPlan], float]]) -> None:
            nonlocal best_choice
            if rem_k == 1:
                seg = chain[idx:]
                g = _fit_gap(seg)
                if g is None:
                    return
                cand = acc + [(seg, g)]
                widths = [sum(p.width for p in r) + rg * (len(r) - 1) for r, rg in cand]
                lens = [len(r) for r, _ in cand]
                min_g = min(rg for _, rg in cand)
                score = (round(max(widths) - min(widths), 2), max(lens) - min(lens), -min_g)
                if best_choice is None or score < best_choice[0]:
                    best_choice = (score, cand)
                return
            max_end = n - (rem_k - 1)
            if max_per_row > 0:
                max_end = min(max_end, idx + max_per_row)
            for end in range(idx + 1, max_end + 1):
                seg = chain[idx:end]
                g = _fit_gap(seg)
                if g is None:
                    break
                _search(end, rem_k - 1, acc + [(seg, g)])

        _search(0, k, [])
        if best_choice is not None:
            rows = best_choice[1]
            # 若是软换行（单排其实能放下），确认分排后的总高度真的放得下
            if single_gap is not None and avail_h > 0.0:
                stack_h = sum(
                    max(p.bbox[3] - _plan_anchor_y(p) for p in r)
                    + max(_plan_anchor_y(p) - p.bbox[1] for p in r)
                    for r, _ in rows
                ) + row_gap_y * (len(rows) - 1)
                if stack_h > avail_h + 1e-6:
                    return [(list(chain), single_gap)]
            return rows

    # 极端情况（单级本身就宽于分区）：每级独占一排
    if single_gap is not None:
        return [(list(chain), single_gap)]
    return [([p], cand_gaps[-1]) for p in chain]


def _recenter_assembled(
    plans: list[GroupPlan],
    region,
    margin: float,
) -> None:
    """全部二级分区落位后，将整体组合在一级分区内居中平衡上下左右留白。

    这样下方存在较矮/较高的子组（如比较器、偏置分压）时，不会把底部器件挤到
    分区底边而迫使最下方 GND 旗标横挤到侧面。有显式 ``zone`` 或 ``keep`` 组
    时跳过，尊重手工固定坐标。
    """
    if not plans:
        return
    if any((p.zone and len(p.zone) == 4) or p.place == "keep" for p in plans):
        return
    if any(e.get("x") is None for p in plans for e in p.entries):
        return

    x1, y1 = region.x1 + margin, region.y1 + margin
    x2, y2 = region.x2 - margin, region.y2 - margin
    u_x0 = min(p.bbox[0] for p in plans)
    u_y0 = min(p.bbox[1] for p in plans)
    u_x1 = max(p.bbox[2] for p in plans)
    u_y1 = max(p.bbox[3] for p in plans)

    # 单个二级分区在上下余量都充足时保留原有略偏上定位（避免无谓漂移既有单块基准）；
    # 多个二级分区组合、或单块底部/顶部贴边威胁旗标空间时，执行整区均衡居中。
    if len(plans) == 1:
        if (u_y0 - region.y1) >= 25.0 and (region.y2 - u_y1) >= 25.0:
            return

    raw_dx = ((x1 + x2) - (u_x0 + u_x1)) / 2.0
    snapped_x = round(raw_dx * 2.0) / 2.0
    if u_x1 - u_x0 <= (x2 - x1) + 1e-6:
        dx = snapped_x if (u_x0 + snapped_x >= x1 - 1e-6 and u_x1 + snapped_x <= x2 + 1e-6) else raw_dx
    else:
        dx = snapped_x

    raw_dy = ((y1 + y2) - (u_y0 + u_y1)) / 2.0
    snapped_y = round(raw_dy * 2.0) / 2.0
    if u_y1 - u_y0 <= (y2 - y1) + 1e-6:
        dy = snapped_y if (u_y0 + snapped_y >= y1 - 1e-6 and u_y1 + snapped_y <= y2 + 1e-6) else raw_dy
    else:
        dy = snapped_y

    if abs(dx) > 1e-6 or abs(dy) > 1e-6:
        for p in plans:
            p.translate(dx, dy)


def assemble(plans: list[GroupPlan], region, gap: float = GAP,
             margin: float = MARGIN, chain_max_per_row: int = 0) -> list[str]:
    """组间拼装：锚定组居中，其余组按 place 落位并沿侧边对齐接口脚。

    电源旗标不在这里预留位置：芯片四周的旗标槽一旦参与避让，二级分区会被
    整片推离芯片，晶振/复位这类"必须贴着引脚"的电路就摆不回该在的位置。
    旗标由布线器在剩余空间里就近放；放不下时它会明确报「已贴脚放置」。

    级联对齐：组上写 ``align_to: "<参照组 label>"`` 时，整组放到参照组右侧，
    并与参照组运放同高（``align: "amp"``，默认）或共享网端口同高
    （``align: "ports"``），多级运放级联的信号通路因此成为一条直线。
    当级联链总宽度超出分区可用宽度（或显式指定 ``chain_max_per_row``）时，
    自动切分为多排均衡的并排水平链路（上排左→右、下排左→右）。
    最后对无显式 ``zone`` 的整体组合做一次全局居中，平衡上下左右留白，
    避免最下方接地旗标被挤到侧面。
    """
    warnings: list[str] = []
    if not plans:
        return warnings
    x1, y1, x2, y2 = region.x1 + margin, region.y1 + margin, region.x2 - margin, region.y2 - margin

    anchor = next((p for p in plans if p.place == "center"), None)
    if anchor is None:
        anchor = max(plans, key=lambda p: max((len(c.part.pins) for c in p.comps), default=0))

    # 锚定组：默认水平居中、垂直按上方/下方子组高度预留空间（避免下方大组放不下），
    # 全部摆完后再由 _recenter_assembled 精确居中；显式写了 zone 的锚点留在 zone 内。
    if anchor.zone and len(anchor.zone) == 4:
        cx = (anchor.zone[0] + anchor.zone[2]) / 2.0
        cy = (anchor.zone[1] + anchor.zone[3]) / 2.0
    else:
        cx = region.x1 + region.width / 2.0
        below_h = max((p.height + gap for p in plans if p is not anchor and p.place == "below"), default=0.0)
        above_h = max((p.height + gap for p in plans if p is not anchor and p.place == "above"), default=0.0)
        base_cy = region.y1 + region.height / 2.0 + region.height * 0.08
        if below_h > above_h:
            want_cy = region.y1 + region.height / 2.0 + (below_h - above_h) / 2.0
            cy = max(base_cy, want_cy)
        elif above_h > below_h:
            cy = region.y1 + region.height / 2.0 - (above_h - below_h) / 2.0
        else:
            cy = base_cy
        half_h = anchor.height / 2.0
        cy = min(max(cy, y1 + half_h), y2 - half_h)
    ax, ay = anchor.center
    anchor.translate(cx - ax, cy - ay)

    placed: list[tuple[float, float, float, float]] = [anchor.bbox]
    placed_labels: set[str] = {anchor.label}
    by_label = {p.label: p for p in plans}
    boundary: dict[str, float] = {}

    # 级联链：从锚定组顺着 align_to 串成一条线性链（有显式 zone 的组自己落位，
    # 不参与链条）。单排能放下就保持水平一排；超宽或指定 chain_max_per_row 时
    # 自动分成多排均衡的并排水平链路。
    children_of: dict[str, list[GroupPlan]] = {}
    for p in plans:
        if not p.align_to or p.align_to == p.label:
            continue
        if p.zone and len(p.zone) == 4:
            continue
        children_of.setdefault(p.align_to, []).append(p)
    chain: list[GroupPlan] = [anchor]
    seen: set[str] = {anchor.label}
    cur = anchor
    while True:
        kids = children_of.get(cur.label, [])
        if len(kids) != 1:
            break
        nxt = kids[0]
        if nxt.label in seen:
            break
        chain.append(nxt)
        seen.add(nxt.label)
        cur = nxt

    eff_max_per_row = int(chain_max_per_row or anchor.chain_max_per_row or 0)
    cascade_gap_for: dict[str, float] = {}
    preplaced_chain: set[str] = set()
    if len(chain) >= 2:
        cand_gaps = [
            g for g in sorted(
                {gap, 45.0, 35.0, 30.0, 25.0, 20.0, 15.0, 10.0}, reverse=True)
            if g <= gap + 1e-6
        ]
        avail_w = (x2 - anchor.bbox[0]) if (anchor.zone and len(anchor.zone) == 4) else (x2 - x1)
        chain_labels = {p.label for p in chain}
        other_below_h = max(
            (p.height + gap for p in plans if p.label not in chain_labels and p.place == "below"),
            default=0.0,
        )
        other_above_h = max(
            (p.height + gap for p in plans if p.label not in chain_labels and p.place == "above"),
            default=0.0,
        )
        avail_h_for_chain = max(0.0, (y2 - y1) - other_below_h - other_above_h)

        rows = _split_cascade_rows(
            chain,
            avail_w,
            cand_gaps,
            max_per_row=eff_max_per_row,
            prefer_wrap_below_gap=(0.0 if (anchor.zone and len(anchor.zone) == 4) else 20.0),
            avail_h=avail_h_for_chain,
            row_gap_y=max(gap, 40.0),
        )

        if len(rows) == 1 or (anchor.zone and len(anchor.zone) == 4):
            row0, chain_gap = rows[0]
            sum_w = sum(p.width for p in chain)
            n_gaps = len(chain) - 1
            if not (anchor.zone and len(anchor.zone) == 4):
                total_w = sum_w + chain_gap * n_gaps
                target_left = x1 + max(0.0, (avail_w - total_w) / 2.0)
                anchor.translate(target_left - anchor.bbox[0], 0.0)
            # amp 对齐时按整条链的上下伸出量把锚点 y 夹进分区，避免后级越界。
            if all((p.align or "amp") != "ports" for p in chain[1:]):
                max_up = max(p.bbox[3] - _plan_anchor_y(p) for p in chain)
                max_down = max(_plan_anchor_y(p) - p.bbox[1] for p in chain)
                ay = _plan_anchor_y(anchor)
                min_ay = y1 + max_down + other_below_h
                max_ay = y2 - max_up - other_above_h
                if min_ay <= max_ay + 1e-6:
                    clamped_ay = min(max(ay, min_ay), max_ay)
                    if abs(clamped_ay - ay) > 1e-6:
                        anchor.translate(0.0, clamped_ay - ay)
                elif y1 + max_down <= y2 - max_up + 1e-6:
                    clamped_ay = min(max(ay, y1 + max_down), y2 - max_up)
                    if abs(clamped_ay - ay) > 1e-6:
                        anchor.translate(0.0, clamped_ay - ay)
            for p in chain:
                p.chain_row = 0
            placed = [anchor.bbox]
            cascade_gap_for = {p.label: chain_gap for p in chain[1:]}
        else:
            # 多排并排水平链路：各排左对齐到最宽排的居中左边，从上到下排列；
            # 排内同高直连，换行处交由布线器按匹配网名衔接。
            row_metrics: list[tuple[list[GroupPlan], float, float, float, float, float]] = []
            for row, r_gap in rows:
                r_up = max(p.bbox[3] - _plan_anchor_y(p) for p in row)
                r_down = max(_plan_anchor_y(p) - p.bbox[1] for p in row)
                r_w = sum(p.width for p in row) + r_gap * (len(row) - 1)
                row_metrics.append((row, r_gap, r_up, r_down, r_up + r_down, r_w))
            total_h_no_gap = sum(m[4] for m in row_metrics)
            n_row_gaps = len(rows) - 1
            row_gap_y = 10.0
            for cg in (max(gap, 40.0), 40.0, 35.0, 30.0, 25.0, 20.0, 15.0, 10.0):
                if total_h_no_gap + cg * n_row_gaps <= (y2 - y1) + 1e-6:
                    row_gap_y = cg
                    break
            stack_h = total_h_no_gap + row_gap_y * n_row_gaps
            if stack_h > (y2 - y1) + 1e-6:
                warnings.append(
                    f"级联链拆成 {len(rows)} 排后总高度 {stack_h:g} 超出分区可用高度 {y2 - y1:g}"
                )
            max_row_w = max(m[5] for m in row_metrics)
            stack_left = x1 + max(0.0, (avail_w - max_row_w) / 2.0)
            if other_below_h > 0.0 and stack_h + other_below_h <= (y2 - y1) + 1e-6:
                cur_top = y2 - max(0.0, ((y2 - y1) - (stack_h + other_below_h)) / 2.0)
            else:
                cur_top = y2 - max(0.0, ((y2 - y1) - stack_h) / 2.0)

            placed = []
            placed_labels = set()
            for r_idx, (row, r_gap, r_up, _r_down, r_h, _r_w) in enumerate(row_metrics):
                row_ay = cur_top - r_up
                cur_left = stack_left
                for p in row:
                    p.translate(cur_left - p.bbox[0], row_ay - _plan_anchor_y(p))
                    p.chain_row = r_idx
                    placed.append(p.bbox)
                    placed_labels.add(p.label)
                    preplaced_chain.add(p.label)
                    _push_boundary(boundary, p, gap)
                    cur_left = p.bbox[2] + r_gap
                cur_top -= r_h + row_gap_y

    pending = [p for p in plans if p is not anchor and p.label not in preplaced_chain]
    while pending:
        # 有 align_to 的组要等参照组就位后再放（级联链按依赖顺序展开）
        ready = [p for p in pending
                 if not p.align_to or p.align_to == p.label
                 or p.align_to in placed_labels
                 or p.align_to not in by_label]
        if not ready:
            ready = [pending[0]]
        # 级联链上的后级优先落位，别让无关的 above/below 组先抢走横向位置。
        ready.sort(key=lambda p: (0 if p.label in cascade_gap_for else 1,
                                  -_shared_signal_count(p, anchor),
                                  -(p.width * p.height), p.label))
        plan = ready[0]
        pending.remove(plan)

        w, h = plan.width, plan.height
        if w > x2 - x1 or h > y2 - y1:
            warnings.append(f"二级分区 {plan.label}（{w:g}×{h:g}）超出分区可用范围")
            continue
        if plan.zone and len(plan.zone) == 4:
            zx0, zy0, zx1, zy1 = plan.zone
            px, py = plan.center
            plan.translate((zx0 + zx1) / 2.0 - px, (zy0 + zy1) / 2.0 - py)
            if _overlaps(plan.bbox, placed, tol=0.0):
                warnings.append(f"二级分区 {plan.label} 的 zone 与其他分区重叠")
            placed.append(plan.bbox)
            placed_labels.add(plan.label)
            continue

        ref_plan = by_label.get(plan.align_to) if plan.align_to else None
        if ref_plan is not None and ref_plan.label in placed_labels:
            if _place_cascade(plan, ref_plan, plan.align or "amp",
                              (x1, y1, x2, y2), placed,
                              cascade_gap_for.get(plan.label, gap)):
                placed.append(plan.bbox)
                placed_labels.add(plan.label)
                _push_boundary(boundary, plan, gap)
                continue
            warnings.append(
                f"二级分区 {plan.label} 级联到 {ref_plan.label} 时放不下，已退回通用避让")
        elif plan.align_to:
            warnings.append(
                f"二级分区 {plan.label} 的 align_to={plan.align_to!r} 找不到可对齐的"
                "已放置组，按普通 place 放置")

        partner_pins = _collect_partner_pins([anchor])
        axis = _side_axis(plan.place)
        aligned = _aligned_center(plan, plan.place, partner_pins)
        placed_ok = False
        cand_place_gaps = sorted(
            {g for g in (gap, 30.0, 20.0, 15.0, 10.0) if g <= gap + 1e-6},
            reverse=True,
        )
        for cg in cand_place_gaps:
            ideal = _ideal_center(plan, anchor, (x1, y1, x2, y2), cg, boundary)
            if aligned is not None and axis == "y":
                ideal = (ideal[0], aligned)
            elif aligned is not None and axis == "x":
                ideal = (aligned, ideal[1])
            if _place_group(plan, ideal, (x1, y1, x2, y2), placed, cg):
                placed_ok = True
                break
        if not placed_ok:
            warnings.append(f"二级分区 {plan.label} 在分区内放不下，已保留在锚点附近")
        placed.append(plan.bbox)
        placed_labels.add(plan.label)
        _push_boundary(boundary, plan, gap)
    _recenter_assembled(plans, region, margin)
    return warnings


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

@dataclass
class LayoutResult:
    plans: list[GroupPlan] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: 模板给出的固定走线折线（最终坐标）：net -> [折线点列表]，交给 router
    wire_hints: dict[str, list[list[tuple[float, float]]]] = field(default_factory=dict)

    @property
    def report(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in self.plans]

    def slot_rows(self) -> list[tuple[str, str, str, float, float, float]]:
        rows = []
        for p in self.plans:
            for e in p.entries:
                rows.append((p.label, p.template, e["ref"], e["x"], e["y"], e["rotation"]))
        return rows


def net_pin_groups(ir, page: str = "") -> dict[str, list[tuple[str, str]]]:
    """把 IR 的**全部连通组**整理成 ``net_ident -> [(REF, PIN)]``。

    含有名网络（ident = 网名）与无名网络（ident = ``unnamed#k``）。

    为什么要这一层：模板的 ``nets`` 来自 design spec，只声明"这条设计意图要连谁"。
    但已存在的电路（把现有器件重新摆位）上还有大量 spec 没写的连接，
    而且新画的页常常完全没有网名。桥式/晶振这类**按连接形状识别**的拓扑必须读全量
    连接关系，否则要么认不出，要么要求用户先给每个中点手工命名。

    ⚠️ **必须按图页过滤**（``page``）。网表求解是全工程合并的：不同页上两根都叫
    ``OSC_IN`` 的网会被并成一条。不过滤的话，P1 页的晶振（Y1/C1/U1）会混进
    P5 页的晶振模板，`_infer_signal_endpoints` 就会拿到错误端点、
    `build_topology` 也会在两张页的器件间建边。

    无名组的 ident 按组内排序后的引脚标签编址，保证同一份工程每次得到相同标识
    ——布局必须可复现。
    """
    from .conn import solve

    netlist = solve(ir)
    page_of = {f"{p.ref}-{pin.number}": p.page for p in ir.parts for pin in p.pins}
    out: dict[str, list[tuple[str, str]]] = {}

    def add(ident: str, labels: list[str]) -> None:
        pins = []
        for label in sorted(labels):
            if page and page_of.get(label, page) != page:
                continue
            ref, num = label.split("-", 1)
            pins.append((ref, num))
        if pins:
            out[ident] = pins

    for net, labels in netlist.nets.items():
        add(net, labels)
    unnamed = [sorted(g) for g in netlist.unnamed if len(g) >= 2]
    for idx, group in enumerate(sorted(unnamed)):
        add(f"unnamed#{idx}", group)
    return out


def plan_layout(group_specs: list[dict[str, Any]], components: list[Any],
                nets: dict[str, list[str]], region,
                net_groups: dict[str, list[tuple[str, str]]] | None = None,
                chain_max_per_row: int = 0) -> LayoutResult:
    """模板模式总入口：组内按槽位落位，组间按 place 拼装。

    抛 ``TemplateError`` 表示 AI 输出不合规；返回结果里的 warnings 表示几何挤不下。

    ``net_groups`` 是**无名网络**的引脚分组（``ident -> [REF.PIN]``）。传了它，
    桥式这类"按连接形状识别"的拓扑才能在没有网名的电路上工作；不传则只认网名。
    """
    if not group_specs:
        raise TemplateError("layout_mode=template 需要 layout_groups 至少有一个二级分区")

    comps_by_ref = {c.ref: c for c in components}
    pin_net = _pin_net_map(nets)
    groups = dict(net_groups or {})
    # 快照**任何 solver 动手之前**的器件位姿：容器要用它把"保持原位"的子块还原。
    orig_poses = {
        c.ref: (c.x, c.y, float(c.rotation or 0.0), bool(c.mirror)) for c in components
    }

    grouped: set[str] = set()
    plans: list[GroupPlan] = []
    frag_warnings: list[str] = []
    for raw in group_specs:
        if not isinstance(raw, dict):
            raise TemplateError("layout_groups 的元素必须是对象")
        plan = _plan_group(raw, comps_by_ref, pin_net, nets, groups, region,
                           orig_poses=orig_poses)
        grouped.update(c.ref for c in plan.comps)
        # 容器会把"不归它管"的器件挂在 untouched 里：它们保持原位，但**算已分配**，
        # 否则模板模式会误报"这些器件没有二级分区"。
        grouped.update(c.ref for c in plan.fragment.untouched)
        frag_warnings.extend(plan.fragment.warnings)
        plans.append(plan)

    loose = [c.ref for c in components if c.ref not in grouped]
    if loose:
        raise TemplateError(
            "以下器件没有二级分区，模板模式要求全部器件都归属分区："
            + "、".join(sorted(loose))
        )

    result = LayoutResult(plans=plans)
    result.warnings.extend(frag_warnings)
    # 容器已经自己摆好全部子块，不能再走组间拼装（否则会被当成独立组再搬一次）
    if not any(p.fragment.untouched is not None and p.place == "center"
               and p.template.startswith("chip_container") for p in plans):
        result.warnings.extend(assemble(plans, region, chain_max_per_row=chain_max_per_row))
    else:
        # 混用容器与普通组时，普通组仍要拼装；容器组有 zone 也不用搬
        rest = [p for p in plans if not p.template.startswith("chip_container")]
        if rest:
            result.warnings.extend(assemble(rest, region, chain_max_per_row=chain_max_per_row))
    # 走线提示必须在 assemble 之后收：此时各组的 Fragment 已平移到最终位置，
    # 再收就不会把 assemble 的位移丢掉。
    for plan in plans:
        for net, paths in (plan.fragment.wire_hints or {}).items():
            result.wire_hints.setdefault(net, []).extend(
                [[tuple(p) for p in path] for path in paths])
    return result
