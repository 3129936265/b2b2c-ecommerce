# -*- coding: utf-8 -*-
"""统一业务异常。HTTP 层把它映射成 {code, msg}，不抛裸 HTTPException。"""


class BizError(Exception):
    code: int = 40000
    msg: str = "业务处理失败"

    def __init__(self, code: int | None = None, msg: str | None = None):
        # 防呆：BizError("提示文字") 这种写法一定会把人坑一次——
        # code 变成字符串后，异常处理器里再拿它跟 HTTP 状态码比较就崩成 500。
        # 这里把字符串参数自动当成 msg，代价是丢一个错误码，好过整个请求 500。
        if isinstance(code, str) and msg is None:
            msg, code = code, None
        if code is not None:
            self.code = code
        if msg is not None:
            self.msg = msg
        super().__init__(f"[{self.code}] {self.msg}")


class ParamError(BizError):
    code = 40001
    msg = "参数错误"


class NotFound(BizError):
    code = 40401
    msg = "资源不存在"


class Forbidden(BizError):
    code = 40301
    msg = "无权访问"


class Conflict(BizError):
    code = 40901
    msg = "状态冲突，请刷新后重试"


class Unauthorized(BizError):
    code = 40101
    msg = "未登录或登录已过期"


class StockShortage(BizError):
    code = 40009
    msg = "库存不足"


class RateLimited(BizError):
    """限流。必须回 429 而不是 400：前端/网关据此做退避重试，语义不能混。"""
    code = 42901
    msg = "请求过于频繁"
