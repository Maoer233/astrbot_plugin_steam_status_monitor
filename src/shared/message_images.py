"""Create a bot reply that owns its image bytes until delivery."""

from astrbot.api.message_components import Image


def image_bytes_result(event, png):
    if not png:
        raise ValueError("没有可发送的图片数据")
    return event.chain_result([Image.fromBytes(png)])
