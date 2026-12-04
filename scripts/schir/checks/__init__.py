"""SchemJenny 检查规则

L0 = 结构层规则：只依赖 IR 与连通性，不需要器件手册，要求**零误报**。
L1 = 电气常识层（W4）：去耦、上拉、晶振、限流，需要器件元数据。
"""

from .l0 import Issue, run_l0
from .l1 import run_l1
from .report import summarize, to_dict, to_markdown

__all__ = ["Issue", "run_l0", "run_l1", "summarize", "to_dict", "to_markdown"]
