"""错误类别与全包唯一的业务异常。

`ErrorCategory` 是错误类别在代码里唯一的定义点；命令行、MCP 服务、记录与文档里的错误
类别都取自这里。
"""

from enum import StrEnum


class ErrorCategory(StrEnum):
    """对外暴露的错误类别，封闭的清单。"""

    CONFIG_INVALID = "config_invalid"
    AUTH_HELPER_FAILED = "auth_helper_failed"
    REQUEST_INVALID = "request_invalid"
    INPUT_MISSING = "input_missing"
    INPUT_UNDECODABLE = "input_undecodable"
    INPUT_TOO_LARGE = "input_too_large"
    NOT_FOUND = "not_found"
    APPROVAL_REQUIRED = "approval_required"
    TARGET_DENIED = "target_denied"
    GATEWAY_UNREACHABLE = "gateway_unreachable"
    UPSTREAM_INTERRUPTED = "upstream_interrupted"
    TIMEOUT = "timeout"
    RESPONSE_TOO_LARGE = "response_too_large"
    UPSTREAM_ERROR = "upstream_error"
    UPSTREAM_NO_IMAGE = "upstream_no_image"
    UPSTREAM_BAD_IMAGE = "upstream_bad_image"
    LIBRARY_ERROR = "library_error"
    CANCELLED = "cancelled"
    INTERNAL_ERROR = "internal_error"


# 以 ErrorCategory 的成员为键，所以排在这个类之后。
#: 每个类别的固定说明，构成 `PixelgateError.message_safe` 的前半。
_MESSAGES: dict[ErrorCategory, str] = {
    ErrorCategory.CONFIG_INVALID: "配置缺失、无法解析或者键不合法",
    ErrorCategory.AUTH_HELPER_FAILED: "凭据 helper 无法运行，或者输出的形态不对",
    ErrorCategory.REQUEST_INVALID: "入参的形态不合法",
    ErrorCategory.INPUT_MISSING: "输入图不存在",
    ErrorCategory.INPUT_UNDECODABLE: "输入图无法解码或格式不受支持",
    ErrorCategory.INPUT_TOO_LARGE: "输入图超出体积或像素上限",
    ErrorCategory.NOT_FOUND: "图号、批次号或预设名不存在",
    ErrorCategory.APPROVAL_REQUIRED: "大额或动用 credits，还没有授权",
    ErrorCategory.TARGET_DENIED: "请求的目标不是配置里的网关地址",
    ErrorCategory.GATEWAY_UNREACHABLE: "连不上网关，请求没有发出",
    ErrorCategory.UPSTREAM_INTERRUPTED: "请求已经发出，读响应时连接中断，结果未知",
    ErrorCategory.TIMEOUT: "请求已经发出，等待超时，结果未知",
    ErrorCategory.RESPONSE_TOO_LARGE: "请求已经发出，响应超出读取上限，结果未知",
    ErrorCategory.UPSTREAM_ERROR: "上游返回错误",
    ErrorCategory.UPSTREAM_NO_IMAGE: "上游的响应里没有图片",
    ErrorCategory.UPSTREAM_BAD_IMAGE: "上游返回的图片无法解码",
    ErrorCategory.LIBRARY_ERROR: "数据根的格式不符，或者写盘失败",
    ErrorCategory.CANCELLED: "这一批被取消，任务没有发出",
    ErrorCategory.INTERNAL_ERROR: "没有预料到的异常",
}


class PixelgateError(Exception):
    """全包唯一的业务异常，带错误类别与可以对外的说明。

    参数
    ----------
    category : ErrorCategory
        错误类别。
    detail : str | None
        接在固定说明之后的补充。只放路径、本包自己的键名与字段名、封闭清单里的取值与
        状态码这类内容；提示词、上游响应的原文、配置的取值与凭据一律不传入。
    http_status : int | None
        上游返回的状态码，只在上游明确返回错误时给出。

    说明
    ----------
    `message_safe` 由类别的固定说明加可选的 `detail` 组成，会进入记录、工具的结果与
    错误输出。
    """

    def __init__(
        self,
        category: ErrorCategory,
        *,
        detail: str | None = None,
        http_status: int | None = None,
    ) -> None:
        """记下类别与状态码，并由类别的固定说明与 `detail` 组成 `message_safe`。"""
        base = _MESSAGES[category]
        self.category = category
        self.http_status = http_status
        self.message_safe = base if detail is None else f"{base}：{detail}"
        super().__init__(self.message_safe)
