"""SchemJenny — AI 原理图设计助手

面向既有工程的原理图**改版**与**自检**。

    from schir import Project, build_ir, solve

    proj = Project.open("MyBoard/MyBoard.eprj3")
    ir = build_ir(proj)
    netlist = solve(ir)

三层能力：
    L1 读得懂   logdoc + project + ir   —— 把"人画的图"变成"机器可推理的结构"
    L2 改得准   （W3+）变更规划 + 影响传播 + 约束锁定
    L3 证得清   conn + verify            —— 让"我没碰别的"成为可复核结论
"""

from .logdoc import DocBlock, Record, iter_records, load_records, reduce_records, split_documents
from .project import PageRef, Project, UniversalSettings
from .symredraw import (
    SymbolRedrawPlan,
    SymbolRedrawResult,
    apply_symbol_redraw,
    plan_symbol_redraw,
)
from .ir import (
    PAGE_SIZES,
    PAGE_SIZE_ORDER,
    Part,
    Pin,
    Region,
    SchematicIR,
    Wire,
    build_ir,
    normalize_page_size,
    page_canvas_for_size,
    recommend_page_size,
    region_size_for_pins,
    transform_point,
)
from .conn import Netlist, compare, compare_partitions, solve
from .funcpart import plan_primary_partitions, plan_primary_partitions_from_data

__all__ = [
    "DocBlock",
    "Record",
    "iter_records",
    "load_records",
    "reduce_records",
    "split_documents",
    "PageRef",
    "Project",
    "UniversalSettings",
    "Part",
    "Pin",
    "SchematicIR",
    "Wire",
    "Region",
    "PAGE_SIZES",
    "PAGE_SIZE_ORDER",
    "normalize_page_size",
    "page_canvas_for_size",
    "recommend_page_size",
    "region_size_for_pins",
    "build_ir",
    "transform_point",
    "Netlist",
    "solve",
    "compare",
    "compare_partitions",
    "plan_primary_partitions",
    "plan_primary_partitions_from_data",
]

__version__ = "0.1.0"
