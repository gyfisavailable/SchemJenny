"""SchemJenny — 中立中间表示（IR）构建

为什么需要 IR：EDA 的图元模型 ≠ 电气模型。改版必须在**电气层**思考
（这条网连了谁），却必须在**图元层**落地（这根导线画在哪）。IR 是两者之间的桥。

数据表：
  parts      器件（含位号、值、位置、旋转、绝对引脚坐标、所属功能分区）
  nets       网络（网名 -> 引脚集合，求解器产出）
  primitives 图元（WIRE / LINE / ATTR ...，0-diff 比对的原子单位）
  regions    功能分区（RECT 黑线框 + 框内 TEXT 标签，不参与电气）
  constraints 约束（本期预留：差分对 / 等长 / 锁定标记）

三条实测得出的硬规则：
  1. 必须按 DOCHEAD 切分子文档（一个 .esch2 里可有 39 个内嵌文档）
  2. 位号只取 parentId 非空的 Designator 属性（符号库里的 `Q?` 占位符要过滤）
  3. 器件三分类：引脚数 0=图框、1=电源旗标、>=2=真器件
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
import json
import re
from typing import Any, Iterable

from . import logdoc
from .project import PageRef, Project

# 原理图坐标单位 = 10 mil
MIL_PER_UNIT = 10.0


@dataclass(slots=True)
class Pin:
    number: str
    name: str
    x: float
    y: float
    pin_type: str | None = None
    local_id: str | None = None
    primitive_id: str = ""      # 复合 id：<器件 id>-<引脚局部 id>
    #: 引脚在**符号定义**里的局部坐标（未旋转、未镜像）。
    #:
    #: 为什么不能从 ``x/y`` 反推：``x/y`` 是按坐标经过 ``_round`` 归到 0.5 网格后
    #: 的页面绝对值，反推出来的局部偏移会带 0.3 的舍入误差。那个误差足以让
    #: 求解器算出的引脚坐标和布线器吸附后的导线端点差半个网格，
    #: 引脚就落在导线上"中段"，触发 `L0.PIN_ON_SEGMENT` 把整页回滚。
    #: 存原始定义值就绕过了这道舍入。
    local_x: float | None = None
    local_y: float | None = None
    #: 引脚在符号定义里的原生旋转角（度，逆时针：0=+X, 90=+Y, 180=-X, 270=-Y）。
    #: 电源/接地旗标据此判断符号原生延伸方向，以兼容嘉立创原生库与 AD 导入库。
    rotation: float | None = None

    @property
    def xy(self) -> tuple[float, float]:
        return (self.x, self.y)

    @property
    def has_local(self) -> bool:
        return self.local_x is not None and self.local_y is not None

    @property
    def is_nc_name(self) -> bool:
        """引脚名是否表示 No-Connect。

        实测：CS1238 的 3 个 NC 脚 `Pin Type` 也是 `Undefined`，文件里没有专门的
        NC 标记图元，只能按引脚名判定。命名变体包括 NC / N.C. / N/C / NC1 / NC_1。
        """
        import re

        return bool(re.fullmatch(r"(NC|N\.?C\.?|N/C)[-_]?\d*", (self.name or "").strip(), re.I))


@dataclass(slots=True)
class Part:
    ref: str                    # 位号（C10 / J1 / Q3）；图框为空串
    value: str                  # 值 / 名称（22uF / +12V）
    part_id: str
    x: float
    y: float
    rotation: float
    mirror: bool
    kind: str                   # 'component' | 'flag' | 'sheet'
    pins: list[Pin] = field(default_factory=list)
    page: str = ""
    primitive_id: str = ""      # 文件里 COMPONENT 记录的 id，用于问题定位
    properties: dict[str, Any] = field(default_factory=dict)   # 全量属性（Footprint/LCSC/...）
    region_id: str = ""         # 所在功能分区（RECT）id；没有分区时为空
    region_label: str = ""      # 分区标签（优先取框内 TEXT）

    @property
    def is_flag(self) -> bool:
        return self.kind == "flag"

    @property
    def is_real(self) -> bool:
        return self.kind == "component"

    def prop(self, key: str) -> str:
        val = self.properties.get(key)
        return str(val) if val is not None else ""


@dataclass(slots=True)
class Wire:
    """一根导线（WIRE 组）。

    存**真实线段**而不是折线：导线可以分叉（T 型），单条折线表达不了。
    连通性只依赖顶点集合，因此分叉不影响求解；但改版写入必须按真实线段操作。
    """

    id: str
    net: str | None
    segments: list[tuple[tuple[float, float], tuple[float, float]]]
    page: str = ""

    @property
    def vertices(self) -> set[tuple[float, float]]:
        out: set[tuple[float, float]] = set()
        for a, b in self.segments:
            out.add(a)
            out.add(b)
        return out

    @property
    def is_branching(self) -> bool:
        """顶点度数 >2 即分叉（T 型并入）。"""
        degree: dict[tuple[float, float], int] = {}
        for a, b in self.segments:
            degree[a] = degree.get(a, 0) + 1
            degree[b] = degree.get(b, 0) + 1
        return any(d > 2 for d in degree.values())


REGION_TIERS: tuple[tuple[str, int, float, float], ...] = (
    ("S", 20, 240.0, 180.0),
    ("M", 50, 360.0, 270.0),
    ("L", 120, 480.0, 360.0),
    ("XL", 10**9, 760.0, 560.0),
)

#: 标准 ISO 图纸尺寸（坐标单位：1 单位 = 10 mil = 0.254 mm，实测对齐立创 EDA 专业版）。
PAGE_SIZES: dict[str, dict[str, Any]] = {
    "A4": {"width": 1170.0, "height": 825.0, "x_regions": 6, "y_regions": 4, "blade": 10.0},
    "A3": {"width": 1655.0, "height": 1170.0, "x_regions": 8, "y_regions": 6, "blade": 10.0},
    "A2": {"width": 2340.0, "height": 1655.0, "x_regions": 12, "y_regions": 8, "blade": 10.0},
    "A1": {"width": 3310.0, "height": 2340.0, "x_regions": 16, "y_regions": 12, "blade": 10.0},
}
PAGE_SIZE_ORDER: tuple[str, ...] = ("A4", "A3", "A2", "A1")
TITLE_BLOCK_HEIGHT = 190.0


def normalize_page_size(size: str | None) -> str:
    """把图纸规格归一为 A4 / A3 / A2 / A1；非法值抛出 ValueError。"""
    key = str(size or "").strip().upper()
    if key in PAGE_SIZES:
        return key
    raise ValueError(f"不支持的图纸尺寸：{size!r}；可选：{'、'.join(PAGE_SIZE_ORDER)}")


def page_canvas_for_size(
    size: str = "A4",
    *,
    margin: float = 5.0,
    title_block_height: float = TITLE_BLOCK_HEIGHT,
) -> tuple[float, float, float, float]:
    """返回指定图纸规格的安全全宽有效画布 (x1, y1, x2, y2)（避开边框与右下角标题栏）。"""
    spec = PAGE_SIZES[normalize_page_size(size)]
    blade = float(spec["blade"])
    x1 = blade + margin
    y1 = max(blade + margin, title_block_height + margin)
    x2 = float(spec["width"]) - blade - margin
    y2 = float(spec["height"]) - blade - margin
    return (x1, y1, x2, y2)


def recommend_page_size(
    total_pins: int = 0,
    partition_count: int = 1,
    *,
    max_part_pins: int = 0,
    min_width: float = 0.0,
    min_height: float = 0.0,
) -> str:
    """按电路规模与所需宽高自动推荐最小够用的标准图纸尺寸（A4 / A3 / A2 / A1）。"""
    # 规模档位上限（保守留余量，避免中小型电路被不必要放大，超大电路自动升 A3/A2/A1）
    limits: dict[str, tuple[int, int, int]] = {
        "A4": (140, 5, 80),
        "A3": (320, 10, 160),
        "A2": (650, 18, 320),
        "A1": (10**9, 10**9, 10**9),
    }
    for name in PAGE_SIZE_ORDER:
        x1, y1, x2, y2 = page_canvas_for_size(name)
        cw, ch = x2 - x1, y2 - y1
        max_pins, max_parts, max_single = limits[name]
        if (
            cw >= min_width
            and ch >= min_height
            and total_pins <= max_pins
            and partition_count <= max_parts
            and max_part_pins <= max_single
        ):
            return name
    return "A1"


def region_size_for_pins(pin_count: int) -> tuple[str, float, float]:
    """按分区内引脚总数选择分区框档位。

    S：≤20 脚，240×180
    M：21–50 脚，360×270
    L：51–120 脚，480×360
    XL：>120 脚，760×560（超大芯片/高密模块，建议配 A3 及以上图纸）

    这是新建设计用的默认档位，不强行改动已有分区。
    """
    try:
        pins = max(0, int(pin_count))
    except (TypeError, ValueError):
        pins = 0
    for name, limit, width, height in REGION_TIERS:
        if pins <= limit:
            return name, width, height
    return "XL", 760.0, 560.0


@dataclass(slots=True)
class Region:
    """功能分区框。

    原理图里的黑线方框通常不是电路图元，只是视觉分区。它们以 ``RECT``
    记录存在，**不能**当成导线参与连通性求解。这里单独建表，用于：

    * 按功能块组织器件（报告、审查包）
    * 让 AI 知道"这一组器件属于同一个功能区域"
    * 后续按区域定位修改，而不是在整页里盲找

    标签优先取框内的 ``TEXT`` 记录；没有文字时保留空标签，不猜名字。
    """

    id: str
    page: str
    x1: float
    y1: float
    x2: float
    y2: float
    label: str = ""
    source: str = "RECT"
    primitive_id: str = ""
    texts: list[str] = field(default_factory=list)

    @property
    def width(self) -> float:
        return max(0.0, self.x2 - self.x1)

    @property
    def height(self) -> float:
        return max(0.0, self.y2 - self.y1)

    @property
    def area(self) -> float:
        return self.width * self.height

    def contains(self, x: float, y: float, tol: float = 0.5) -> bool:
        return (
            self.x1 - tol <= x <= self.x2 + tol
            and self.y1 - tol <= y <= self.y2 + tol
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "page": self.page,
            "label": self.label,
            "bbox": [self.x1, self.y1, self.x2, self.y2],
            "source": self.source,
            "texts": self.texts,
        }


@dataclass
class SchematicIR:
    project: Project
    parts: list[Part] = field(default_factory=list)
    wires: list[Wire] = field(default_factory=list)
    regions: list[Region] = field(default_factory=list)
    nets: dict[str, list[Pin]] = field(default_factory=dict)
    stats: dict[str, Any] = field(default_factory=dict)

    @property
    def real_parts(self) -> list[Part]:
        return [p for p in self.parts if p.is_real]

    @property
    def flags(self) -> list[Part]:
        return [p for p in self.parts if p.is_flag]

    def part_by_ref(self, ref: str) -> Part | None:
        for p in self.parts:
            if p.ref == ref:
                return p
        return None

    def page_frame_info(self, page: str) -> dict[str, Any]:
        """读取指定图页的图框规格与外框宽高（未检测到图框时回退到 A4）。"""
        for p in self.parts:
            if p.page != page or p.kind != "sheet":
                continue
            props = p.properties or {}
            if not ({"Page Size", "Size", "Width", "Height"} & set(props)):
                continue
            raw_size = str(props.get("Size") or props.get("Page Size") or "").strip().upper()
            size_name = raw_size if raw_size in PAGE_SIZES else ""
            w_val = None
            h_val = None
            try:
                if props.get("Width") not in (None, ""):
                    w_val = float(props["Width"])
                if props.get("Height") not in (None, ""):
                    h_val = float(props["Height"])
            except (TypeError, ValueError):
                w_val = h_val = None
            try:
                blade = float(props.get("Blade Width") or 10.0)
            except (TypeError, ValueError):
                blade = 10.0
            if w_val and h_val and w_val > 200 and h_val > 200:
                if not size_name:
                    for cand, spec in PAGE_SIZES.items():
                        if abs(spec["width"] - w_val) <= 20 and abs(spec["height"] - h_val) <= 20:
                            size_name = cand
                            break
                return {
                    "size": size_name or "Custom",
                    "width": w_val,
                    "height": h_val,
                    "blade": blade,
                    "has_title_block": str(props.get("Title Block") or "1") != "0",
                    "dynamic": props.get("Width") not in (None, "") and props.get("Height") not in (None, ""),
                }
            if size_name:
                spec = PAGE_SIZES[size_name]
                return {
                    "size": size_name,
                    "width": float(spec["width"]),
                    "height": float(spec["height"]),
                    "blade": blade,
                    "has_title_block": str(props.get("Title Block") or "1") != "0",
                    "dynamic": False,
                }
        spec = PAGE_SIZES["A4"]
        return {
            "size": "A4",
            "width": float(spec["width"]),
            "height": float(spec["height"]),
            "blade": float(spec["blade"]),
            "has_title_block": True,
            "dynamic": False,
        }

    def page_bounds(
        self,
        page: str,
        *,
        margin: float = 0.0,
        title_block_height: float = TITLE_BLOCK_HEIGHT,
    ) -> tuple[float, float, float, float]:
        """返回指定图页的安全可用画布范围 (x1, y1, x2, y2)。"""
        info = self.page_frame_info(page)
        blade = float(info["blade"])
        th = title_block_height if info.get("has_title_block", True) else blade
        x1 = blade + margin
        y1 = max(blade + margin, th + margin)
        x2 = float(info["width"]) - blade - margin
        y2 = float(info["height"]) - blade - margin
        return (x1, y1, x2, y2)


# ---------------------------------------------------------------------------
# 几何变换
# ---------------------------------------------------------------------------

def transform_point(
    px: float, py: float, ox: float, oy: float, rotation: float, mirror: bool
) -> tuple[float, float]:
    """把符号内的相对引脚坐标变换到图页绝对坐标。

    约定（实测校验）：先**逆时针**旋转 rotation 度，再按 isMirror 镜像 x，最后平移
    （等价于 ``S_x · R(θ)``）。C10 校验：(-15,0) rot=270 -> (0,15)，
    加 (585,290) -> (585,305)，与 EDA API 一致。
    """
    rad = math.radians(rotation)
    cos_r, sin_r = math.cos(rad), math.sin(rad)
    rx = px * cos_r - py * sin_r
    ry = px * sin_r + py * cos_r
    if mirror:
        rx = -rx
    return (ox + rx, oy + ry)


def _round(v: float) -> float:
    """坐标归一到 0.5 单位网格，消除浮点噪声（原理图本身以 10mil 为格）。"""
    return round(v * 2) / 2


# ---------------------------------------------------------------------------
# 索引构建
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class _PinDef:
    local_id: str
    x: float
    y: float
    number: str
    name: str
    pin_type: str | None
    rotation: float | None = None


def _build_part_pin_index(blocks: Iterable[logdoc.DocBlock]) -> dict[str, list[_PinDef]]:
    """从全部内嵌文档里收集 符号 -> 引脚定义。

    ⚠️ **必须按符号文档 uuid 建索引，不能按 partId。**

    实测：同一工程里 4 个不同的 SYMBOL 块共用同一个 `partId`
    （`pid8a0e77bacb214e`：图框 0 脚、AMS1117 4 脚、两个网络旗标各 1 脚）。
    按 partId 索引会把它们混成一个"6 脚符号"，给 AMS1117 凭空多出两个幻影引脚。

    同时保留 partId 索引作为兜底：老工程（v2.0 迁移）里 partId 就是符号名，
    且部分器件可能缺 `Symbol` 属性。
    """
    index: dict[str, list[_PinDef]] = {}
    for block in blocks:
        state = block.state()
        attrs_by_parent: dict[str, dict[str, Any]] = {}
        for (typ, ident), val in state.items():
            if typ != "ATTR" or not isinstance(val, dict):
                continue
            parent = val.get("parentId")
            if not parent:
                continue
            attrs_by_parent.setdefault(parent, {})[val.get("key", "")] = val.get("value")

        # 一个符号文档里可以有**多个 PART**（多单元器件 U1A/U1B 就是这样，
        # 我们自己派生的"符号变体"也利用了这一点）。所以引脚必须**按 partId 分组**，
        # 不能整块一把抓——否则器件会拿到所有 PART 的引脚（实测 14 脚变 28 脚）。
        pins: list[_PinDef] = []
        pins_by_part: dict[str, list[_PinDef]] = {}
        for (typ, ident), val in state.items():
            if typ != "PIN" or not isinstance(val, dict):
                continue
            attrs = attrs_by_parent.get(ident, {})
            pindef = _PinDef(
                local_id=ident or "",
                x=float(val.get("x") or 0),
                y=float(val.get("y") or 0),
                number=str(attrs.get("Pin Number", "")),
                name=str(attrs.get("Pin Name", "")),
                pin_type=attrs.get("Pin Type"),
                rotation=(
                    float(val["rotation"]) % 360.0
                    if val.get("rotation") is not None else None
                ),
            )
            pins.append(pindef)
            part_id = val.get("partId")
            if part_id:
                pins_by_part.setdefault(str(part_id), []).append(pindef)

        if not pins:
            continue
        # 主索引：符号文档 uuid（**只在单 PART 时**可用，多 PART 时语义不明确）
        if block.uuid and len(pins_by_part) <= 1:
            index[block.uuid] = pins
        # 按 partId 索引：每个 PART 只给**自己的**引脚
        for pid, plist in pins_by_part.items():
            index.setdefault(pid, plist)
    return index


def _classify_component(attrs: dict[str, Any], symbol_pins: int = 0) -> str:
    """按属性判定器件类型。

    ⚠️ **不能用 partId 或引脚数直接判定**：实测发现同一工程里 24 个电源旗标与 1 个图框
    共用同一个 partId（`pid8a0e77bacb214e`），按 partId 分类会把它们全判成真器件。

    ⚠️ **也不能用值的真假判定**：位号被清空（值为 `""`）的器件仍然是器件，
    只是"未赋值"——按真值判断会被误判成图框，连带 `NO_DESIGNATOR` 永远不触发。

    判据（按优先级）：

      1. 有 ``Global Net Name`` 键        -> 电源旗标
      2. 有 ``Designator`` 键            -> 真器件
      3. 只有 ``Name``、且符号恰好 1 个脚 -> **另一种编码的电源旗标**
         （SGM5100 工程就是这种：旗标只有 Name，没有 Global Net Name。
          漏判会让"引脚正好落在旗标上"的连线被误报成悬空）
      4. 其余                             -> 图框 / 纯图形
    """
    if "Global Net Name" in attrs:
        return "flag"
    if "Designator" in attrs:
        return "component"
    if symbol_pins == 1 and str(attrs.get("Name") or "").strip():
        return "flag"
    return "sheet"


_TEMPLATE_RE = re.compile(r"^=\{\s*([^}]+?)\s*\}$")


def _resolve_value(attrs: dict[str, Any]) -> str:
    """解析器件"值"。

    值有三种存法，都必须覆盖（实测每块工程都可能混用）：

    1. ``Name`` 直接就是值：``"22uF"``
    2. ``Name`` 是变量模板，真值在对应属性里：``Name="={Value}"`` + ``Value="100nF"``
    3. **``Name`` 为空**，真值只在 ``Value`` 里：``Name=None`` + ``Value="20k"``

    第 3 种最容易漏 —— 漏了会让整块板子的阻容值全部读成空，
    连带所有去耦/上拉检查都变成"无法核对"。
    """
    name = str(attrs.get("Name") or "").strip()

    m = _TEMPLATE_RE.match(name)
    if m:
        key = m.group(1)
        for candidate in (key, "Value", "Comment", "Manufacturer Part", "LCSC Part Name"):
            val = attrs.get(candidate)
            if val not in (None, ""):
                return str(val)
        return ""

    if name:
        return name

    # Name 缺失：退回 Value / Comment / LCSC 名称
    for candidate in ("Value", "Comment", "LCSC Part Name"):
        val = attrs.get(candidate)
        if val not in (None, ""):
            return str(val)
    return ""


# ---------------------------------------------------------------------------
# 主构建流程
# ---------------------------------------------------------------------------

def _build_device_attr_index(blocks: Iterable[logdoc.DocBlock]) -> dict[str, dict[str, Any]]:
    """从**器件文档**收集默认属性：器件名 -> {属性名: 值}。

    为什么必须有这一层：EDA 自己放的网络标识（接地/电源符号）在**实例**上
    不写 ``Global Net Name``，只把 ``Name`` 设成字符串 ``"None"``（"未设置"），
    真值在器件文档的 ``attributes`` 里：

        Ground-GND : {"Name": "GND",  "Global Net Name": "GND"}
        Power-5V   : {"Name": "+5V",  "Global Net Name": "+5V"}

    只读实例属性时这些符号既没有 ``Global Net Name``、引脚又取不到，
    于是被判成 `sheet`（图框）——**整页的 GND 符号就被当成图形丢掉了**：
    重排时既不清理也不重放，它们留在旧坐标上，位置全错。

    索引键同时收 ``title`` 与 ``attributes.Name``，实测两者都可能被当作器件名引用。
    """
    index: dict[str, dict[str, Any]] = {}
    for block in blocks:
        for (_typ, _ident), val in block.state().items():
            if _typ != "META" or not isinstance(val, dict):
                continue
            attrs = val.get("attributes")
            if not isinstance(attrs, dict) or not attrs:
                continue
            for key in (val.get("title"), attrs.get("Name")):
                k = str(key or "").strip()
                if k:
                    index.setdefault(k, dict(attrs))
    return index


def _build_device_uuid_index(blocks: Iterable[logdoc.DocBlock]) -> dict[str, dict[str, Any]]:
    """DEVICE 文档 uuid -> 默认属性。

    有些工程（如从外部导入的 LCEDA 页）实例上只写了 ``Device`` uuid 而**没有**
    ``DeviceName``；``_device_name_of`` 取不到名字，GND/电源符号就拿不到器件文档里的
    ``Global Net Name``，被误判成无引脚的图框（整页地网络会断）。这里按 uuid 兜底。
    """
    index: dict[str, dict[str, Any]] = {}
    for block in blocks:
        if block.doc_type != "DEVICE":
            continue
        meta = block.state().get(("META", "META"))
        if not isinstance(meta, dict):
            continue
        attrs = meta.get("attributes")
        if isinstance(attrs, dict) and attrs and block.uuid:
            index[str(block.uuid)] = dict(attrs)
    return index


def _is_unset(val: Any) -> bool:
    """属性是否"未设置"。EDA 把未设置的属性写成字符串 ``"None"``。"""
    if val is None:
        return True
    return str(val).strip() in ("", "None", "null", "NULL")


def _device_name_of(attrs: dict[str, Any]) -> str:
    """从 COMPONENT 的 ``DeviceName`` 里取器件名（JSON 字符串）。"""
    raw = attrs.get("DeviceName")
    if not raw:
        return ""
    if isinstance(raw, dict):
        return str(raw.get("name") or "").strip()
    text = str(raw).strip()
    if text.startswith("{"):
        try:
            return str(json.loads(text).get("name") or "").strip()
        except (ValueError, TypeError):
            return ""
    return text


def build_ir(project: Project, pages: Iterable[PageRef] | None = None) -> SchematicIR:
    """构建整工程的 IR（逐页遍历后合并，不假设单页）。"""
    ir = SchematicIR(project=project)
    targets = list(pages) if pages is not None else project.pages

    total_blocks = 0
    for page in targets:
        records = logdoc.load_records(page.path)
        blocks = logdoc.split_documents(records)
        total_blocks += len(blocks)
        pin_index = _build_part_pin_index(blocks)
        device_attrs = _build_device_attr_index(blocks)
        device_by_uuid = _build_device_uuid_index(blocks)

        for block in logdoc.page_blocks(blocks):
            _consume_page(ir, page, block.state(), pin_index, device_attrs,
                          device_by_uuid)

    ir.stats = {
        "pages": len(targets),
        "doc_blocks": total_blocks,
        "parts_total": len(ir.parts),
        "parts_real": len(ir.real_parts),
        "parts_flag": len(ir.flags),
        "parts_sheet": len([p for p in ir.parts if p.kind == "sheet"]),
        "wires": len(ir.wires),
        "wires_branching": len([w for w in ir.wires if w.is_branching]),
        "segments": sum(len(w.segments) for w in ir.wires),
        "pins": sum(len(p.pins) for p in ir.parts),
        "regions": len(ir.regions),
    }
    return ir


def _consume_page(
    ir: SchematicIR,
    page: PageRef,
    state: dict[tuple[str | None, str | None], Any],
    pin_index: dict[str, list[_PinDef]],
    device_attrs: dict[str, dict[str, Any]] | None = None,
    device_by_uuid: dict[str, dict[str, Any]] | None = None,
) -> None:
    # ---- 属性反查表：parentId -> {key: value} -----------------------------
    attrs: dict[str, dict[str, Any]] = {}
    for (typ, ident), val in state.items():
        if typ != "ATTR" or not isinstance(val, dict):
            continue
        parent = val.get("parentId")
        if not parent:
            continue
        attrs.setdefault(parent, {})[val.get("key", "")] = val.get("value")

    # ---- 器件 -------------------------------------------------------------
    for (typ, ident), val in state.items():
        if typ != "COMPONENT" or not isinstance(val, dict):
            continue
        part_id = val.get("partId") or ""
        # 器件属性有两个来源，必须都收：
        #   ① COMPONENT 载荷自带的 `attrs`（DeviceName / Footprints / Devices …）
        #   ② parentId 指向本器件的 ATTR 子记录（Name / Symbol / Designator …）
        # 早先只收 ②，而 `DeviceName` 只在 ① 里 —— 于是查不到器件文档，
        # EDA 放的 GND/电源符号拿不到 `Global Net Name`，被判成图框丢掉。
        own = dict(val.get("attrs") or {})
        own.update(attrs.get(ident or "", {}))

        # 合并器件文档的默认属性：实例上"未设置"（通常是字符串 "None"）的键
        # 回落到器件文档。EDA 放的 GND/电源符号靠这一步才能拿到
        # `Global Net Name`（见 _build_device_attr_index）。
        dev_name = _device_name_of(own)
        defaults = device_attrs.get(dev_name) if (device_attrs and dev_name) else None
        if not defaults and device_by_uuid:
            # 外部导入页实例只有 Device uuid、没有 DeviceName —— 按 uuid 取默认属性
            defaults = device_by_uuid.get(str(own.get("Device") or ""))
        if defaults:
            own = {**defaults,
                   **{k: v for k, v in own.items() if not _is_unset(v)}}

        # 先按符号 uuid 取引脚定义（缺失时退回 partId），再据此分类
        symbol_key = str(own.get("Symbol") or "")
        pin_defs = pin_index.get(symbol_key) if symbol_key else None
        if pin_defs is None:
            pin_defs = pin_index.get(part_id, [])
        kind = _classify_component(own, len(pin_defs))

        # 位号：只认 parentId 指向本器件的 Designator（符号库里的 Q?/U? 已天然排除）
        ref = str(own.get("Designator") or "")
        value = _resolve_value(own) if kind != "flag" else str(
            own.get("Global Net Name") or _resolve_value(own) or ""
        )

        ox = float(val.get("x") or 0)
        oy = float(val.get("y") or 0)
        rot = float(val.get("rotation") or 0)
        mirror = bool(val.get("isMirror"))

        if kind == "flag":
            # 电源旗标的连接点就是元件坐标本身（实测 24/24 落在导线顶点上）
            flag_pin_rot = pin_defs[0].rotation if pin_defs else None
            pins = [
                Pin(
                    number="1",
                    name=value,
                    x=_round(ox),
                    y=_round(oy),
                    primitive_id=f"{ident}-1" if ident else "",
                    rotation=flag_pin_rot,
                )
            ]
        elif kind == "sheet":
            # 2 脚「短接符号」（Short-Symbol）没有位号、不属于器件，但电气上是
            # 把两条导线并成一个网络。给它 2 个引脚，供连接性求解器按 net-tie 处理；
            # 其余图框/端口没有 2 脚，仍保持无引脚。
            if len(pin_defs) == 2:
                pins = []
                for pd in pin_defs:
                    ax, ay = transform_point(pd.x, pd.y, ox, oy, rot, mirror)
                    pins.append(
                        Pin(
                            number=pd.number,
                            name=pd.name,
                            x=_round(ax),
                            y=_round(ay),
                            pin_type=pd.pin_type,
                            local_id=pd.local_id,
                            primitive_id=f"{ident}-{pd.local_id}" if ident and pd.local_id else "",
                            local_x=pd.x,
                            local_y=pd.y,
                        )
                    )
            else:
                pins = []
        else:
            pins = []
            for pd in pin_defs:
                ax, ay = transform_point(pd.x, pd.y, ox, oy, rot, mirror)
                pins.append(
                    Pin(
                        number=pd.number,
                        name=pd.name,
                        x=_round(ax),
                        y=_round(ay),
                        pin_type=pd.pin_type,
                        local_id=pd.local_id,
                        primitive_id=f"{ident}-{pd.local_id}" if ident and pd.local_id else "",
                        # 保留**符号定义**的局部坐标，供 `local_pin_offsets` 直接用。
                        # 反推会带上页面坐标归格的舍入误差（实测 0.3），
                        # 那个误差足以让引脚落在导线中段、触发致命规则。
                        local_x=pd.x,
                        local_y=pd.y,
                    )
                )

        ir.parts.append(
            Part(
                ref=ref,
                value=value,
                part_id=part_id,
                x=ox,
                y=oy,
                rotation=rot,
                mirror=mirror,
                kind=kind,
                pins=pins,
                page=page.key,
                primitive_id=ident or "",
                properties=dict(own),
            )
        )

    # ---- 导线 -------------------------------------------------------------
    lines_by_group: dict[str, list[dict]] = {}
    for (typ, ident), val in state.items():
        if typ == "LINE" and isinstance(val, dict):
            group = val.get("lineGroup")
            if group:
                lines_by_group.setdefault(group, []).append(val)

    for (typ, ident), val in state.items():
        if typ != "WIRE" or not isinstance(val, dict) or not ident:
            continue
        segs = lines_by_group.get(ident, [])
        net = attrs.get(ident, {}).get("NET")
        ir.wires.append(
            Wire(
                id=ident,
                net=str(net) if net else None,
                segments=_segments_from_lines(segs),
                page=page.key,
            )
        )

    # ---- 功能分区（RECT）与框内标签（TEXT）--------------------------------
    regions = _regions_from_state(state, page.key)
    if regions:
        ir.regions.extend(regions)
        _assign_part_regions(ir, page.key, regions)


def _regions_from_state(
    state: dict[tuple[str | None, str | None], Any], page: str
) -> list[Region]:
    """读取页面里的 RECT 功能分区，并用框内 TEXT 作为标签。

    注意：RECT 只是视觉框，**不参与**连通性求解；不要把它当导线。
    """
    regions: list[Region] = []
    for (typ, ident), val in state.items():
        if typ != "RECT" or not isinstance(val, dict):
            continue
        try:
            x1 = float(val.get("dotX1") or 0)
            x2 = float(val.get("dotX2") or 0)
            y1 = float(val.get("dotY1") or 0)
            y2 = float(val.get("dotY2") or 0)
        except (TypeError, ValueError):
            continue
        xa, xb = sorted((_round(x1), _round(x2)))
        ya, yb = sorted((_round(y1), _round(y2)))
        if xa == xb or ya == yb:
            continue
        regions.append(
            Region(
                id=ident or f"region-{len(regions) + 1}",
                page=page,
                x1=xa,
                y1=ya,
                x2=xb,
                y2=yb,
                primitive_id=ident or "",
            )
        )

    if not regions:
        return regions

    texts: list[tuple[float, float, str]] = []
    for (typ, _ident), val in state.items():
        if typ != "TEXT" or not isinstance(val, dict):
            continue
        text = str(val.get("value") or "").strip()
        if not text:
            continue
        try:
            texts.append((float(val.get("x") or 0), float(val.get("y") or 0), text))
        except (TypeError, ValueError):
            continue

    for region in regions:
        # 嵌套分区：父框只取不属于更小分区的文字，避免把子分区标签拼进父标签
        smaller = [r for r in regions if r is not region and r.area < region.area]
        inside = [
            (x, y, text)
            for x, y, text in texts
            if region.contains(x, y)
            and not any(child.contains(x, y) for child in smaller)
        ]
        # 从上到下、从左到右，保留去重后的文字
        inside.sort(key=lambda item: (-item[1], item[0]))
        region.texts = list(dict.fromkeys(text for _x, _y, text in inside))
        region.label = " / ".join(region.texts)
    return regions


def _assign_part_regions(ir: SchematicIR, page: str, regions: list[Region]) -> None:
    """按器件锚点把器件归入功能分区；重叠时取面积最小的框。"""
    for part in ir.parts:
        if part.page != page:
            continue
        hits = [r for r in regions if r.contains(part.x, part.y)]
        if not hits:
            continue
        region = min(hits, key=lambda r: (r.area, r.id))
        part.region_id = region.id
        part.region_label = region.label


def _segments_from_lines(lines: list[dict]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """把同组的 LINE 记录转成真实线段（保留分叉，不做折线串接）。"""
    out: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for seg in lines:
        a = (_round(float(seg.get("startX") or 0)), _round(float(seg.get("startY") or 0)))
        b = (_round(float(seg.get("endX") or 0)), _round(float(seg.get("endY") or 0)))
        if a == b:
            continue
        out.append((a, b))
    return out
