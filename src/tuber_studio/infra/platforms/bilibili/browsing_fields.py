"""Validated fields shared by the browsing adapter and its feeds."""

from .client import PlatformReadError, _positive_id


def _integer(value, *, minimum=0, maximum=2**63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise PlatformReadError("invalid", "平台返回的数量或时间无效")
    return value


def _identifier(value):
    try:
        return _positive_id(value)
    except ValueError:
        raise PlatformReadError("invalid", "平台返回的标识无效") from None


def _text(value, maximum=100000):
    if not isinstance(value, str) or len(value) > maximum:
        raise PlatformReadError("invalid", "平台返回的文本无效或过大")
    return value
