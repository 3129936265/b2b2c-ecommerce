# -*- coding: utf-8 -*-
"""领域层：纯 Python，零第三方依赖。

这一层不 import fastapi / sqlalchemy / redis，任何框架替换都不影响这里的逻辑，
所以它可以脱离全部依赖运行单元测试——这也是本项目最先交付、最先验证的部分。
"""
from . import commission, inventory, money, split, state_machine

__all__ = ["money", "split", "state_machine", "inventory", "commission"]
