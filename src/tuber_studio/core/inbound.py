"""Origin declared by a channel adapter. A user session is not proof of a human identity."""

from enum import StrEnum


class InboundKind(StrEnum):
    USER = "user"
    SYSTEM = "system"
    SERVICE = "service"
    GROUP = "group"
    SELF = "self"
    UNKNOWN = "unknown"
