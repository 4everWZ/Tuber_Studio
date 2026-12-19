"""Normalize declared usage limits for local and remote pack adapters."""

from typing import Literal


def manifest_scope(*declarations: dict | None) -> Literal["all_channels", "interaction_only"]:
    scopes = []
    for declaration in declarations:
        if not isinstance(declaration, dict):
            continue
        for level in (declaration, declaration.get("license")):
            if isinstance(level, dict) and "usage_scope" in level:
                scope = level["usage_scope"]
                if scope not in ("all_channels", "interaction_only"):
                    raise ValueError("未识别的图包用途范围，请核对清单 usage_scope")
                scopes.append(scope)
    return "interaction_only" if "interaction_only" in scopes else "all_channels"
