"""类型化错误层级 + 统一错误码。"""
from __future__ import annotations


class AppError(Exception):
    code = "INTERNAL"
    status = 500
    message = "服务器内部错误"

    def __init__(self, message: str | None = None, *, detail: object = None):
        self.message = message or self.message
        self.detail = detail
        super().__init__(self.message)

    def to_dict(self) -> dict:
        out = {"error": {"code": self.code, "message": self.message}}
        if self.detail is not None:
            out["error"]["detail"] = self.detail
        return out


class ConfigError(AppError):
    code, status, message = "CONFIG", 500, "配置错误"


class ValidationError(AppError):
    code, status, message = "VALIDATION", 400, "参数不合法"


class Unauthorized(AppError):
    code, status, message = "UNAUTHORIZED", 401, "需要登录"


class Forbidden(AppError):
    code, status, message = "FORBIDDEN", 403, "没有权限"


class NotFound(AppError):
    code, status, message = "NOT_FOUND", 404, "资源不存在"


class Conflict(AppError):
    code, status, message = "CONFLICT", 409, "资源冲突"


class ModelUnavailable(AppError):
    code, status, message = "MODEL_UNAVAILABLE", 503, "AI 模型尚未就绪"


class ScanBusy(AppError):
    code, status, message = "SCAN_BUSY", 409, "已有扫描任务正在运行"


class ExternalError(AppError):
    code, status, message = "EXTERNAL", 502, "外部依赖出错"
