"""Translate the current task's preference only for advertised model capabilities."""

from .reasoning import requested_effort


def reasoning_options(enabled, efforts, *, responses=False):
    options = {} if enabled is None else {"chat_template_kwargs": {"enable_thinking": enabled}}
    effort = requested_effort()
    if enabled is not False and effort in efforts:
        if responses:
            options["reasoning"] = {"effort": effort}
        else:
            options["reasoning_effort"] = effort
    return options
