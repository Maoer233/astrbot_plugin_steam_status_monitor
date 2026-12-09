"""插件网络客户端的 TLS 与代理公共配置。"""
import os
import ssl


_ssl_ca_file = ""
_ssl_context = None


def prepare_tls(ssl_ca_file=None):
    """构造并校验候选信任链，不改变已生效的配置。"""
    raw_path = str(ssl_ca_file or "").strip()
    path = os.path.abspath(os.path.expanduser(raw_path)) if raw_path else ""
    try:
        return path, ssl.create_default_context(cafile=path) if path else None
    except (OSError, ValueError) as exc:
        raise ValueError("自定义 CA 文件无法读取或不是有效的 PEM 证书") from exc


def apply_tls(settings):
    global _ssl_ca_file, _ssl_context
    _ssl_ca_file, _ssl_context = settings


def configure_tls(ssl_ca_file=None):
    """配置可信自定义 CA；空值表示继续使用系统默认信任链。"""
    apply_tls(prepare_tls(ssl_ca_file))


def get_ssl_ca_file():
    return _ssl_ca_file


def httpx_client_kwargs(proxy=None):
    kwargs = {"proxy": proxy}
    if _ssl_context is not None:
        kwargs["verify"] = _ssl_context
    return kwargs


def aiohttp_connector():
    import aiohttp

    return aiohttp.TCPConnector(ssl=_ssl_context) if _ssl_context is not None else None


def requests_verify():
    return _ssl_ca_file or True
