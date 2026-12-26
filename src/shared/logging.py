"""统一使用 AstrBot 日志，并在输出前清理敏感信息。"""
import os
import re
import sys
import traceback

try:
    from astrbot.api import logger as _astrbot_logger
except ImportError:
    # 仅在脱离 AstrBot 的单元测试 / 开发环境触发（检测到 astrbot.api 不可用）。
    # 刻意不引入 logging 模块，改用极简 fallback：默认静默，
    # 设 STEAM_MONITOR_TEST_LOG=1 时输出到 stderr，便于测试排查。
    class _MinimalLogger:
        def _log(self, level, message, *args, **kwargs):
            try:
                if os.environ.get("STEAM_MONITOR_TEST_LOG") != "1":
                    return
                text = str(message)
                if args:
                    try:
                        text = text % args if "%" in text else text + " " + " ".join(str(a) for a in args)
                    except Exception:
                        text = f"{text} {args}"
                print(f"[steam_status_monitor][{level}] {text}", file=sys.stderr)
            except Exception:
                pass

        def debug(self, message, *args, **kwargs):
            self._log("DEBUG", message, *args)

        def info(self, message, *args, **kwargs):
            self._log("INFO", message, *args)

        def warning(self, message, *args, **kwargs):
            self._log("WARN", message, *args)

        warn = warning

        def error(self, message, *args, **kwargs):
            self._log("ERROR", message, *args)

        def exception(self, message, *args, **kwargs):
            self._log("ERROR", message, *args)

    _astrbot_logger = _MinimalLogger()


_SENSITIVE_QUERY = re.compile(
    r"(?i)([?&](?:key|api_?key|apikey|token|access_token|secret|password)=)([^&#\s]+)"
)
_BEARER = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)(\S+)")
_URL_USERINFO = re.compile(r"(?i)(\b(?:https?|socks[45]h?)://)[^/\s?#]+@")
_registered_secrets = set()


def register_sensitive_values(*values):
    """注册运行时密钥，确保它们不会出现在后续日志中。"""
    for value in values:
        if value:
            text = str(value)
            if len(text) >= 4:
                _registered_secrets.add(text)


def format_exception(exc):
    """把异常格式化成可读文本。httpx 超时等类型的 str() 经常为空。"""
    name = type(exc).__name__
    text = str(exc).strip()
    return f"{name}: {text}" if text else name


def redact_sensitive(value):
    """清理 URL 查询密钥、Bearer Token、代理认证及已注册密钥。"""
    text = str(value)
    text = _SENSITIVE_QUERY.sub(r"\1******", text)
    text = _BEARER.sub(r"\1******", text)
    text = _URL_USERINFO.sub(r"\1******:******@", text)
    for secret in sorted(_registered_secrets, key=len, reverse=True):
        text = text.replace(secret, "******")
    return text


class RedactingLogger:
    def __init__(self, delegate):
        self._delegate = delegate

    def _log(self, level, message, *args, **kwargs):
        text = str(message)
        if args:
            try:
                text %= args
            except (TypeError, ValueError, KeyError):
                text = f"{text} {args}"
        exc_info = kwargs.pop("exc_info", None)
        if exc_info:
            if isinstance(exc_info, BaseException):
                exc_info = (type(exc_info), exc_info, exc_info.__traceback__)
            elif not isinstance(exc_info, tuple):
                exc_info = sys.exc_info()
            if exc_info[0] is not None:
                text += "\n" + "".join(traceback.format_exception(*exc_info)).rstrip()
        # Never pass exc_info to the delegate: it would format the raw exception again.
        return getattr(self._delegate, level)(redact_sensitive(text), **kwargs)

    def debug(self, message, *args, **kwargs):
        return self._log("debug", message, *args, **kwargs)

    def info(self, message, *args, **kwargs):
        return self._log("info", message, *args, **kwargs)

    def warning(self, message, *args, **kwargs):
        return self._log("warning", message, *args, **kwargs)

    warn = warning

    def error(self, message, *args, **kwargs):
        return self._log("error", message, *args, **kwargs)

    def exception(self, message, *args, **kwargs):
        kwargs.setdefault("exc_info", True)
        return self._log("error", message, *args, **kwargs)


logger = RedactingLogger(_astrbot_logger)
