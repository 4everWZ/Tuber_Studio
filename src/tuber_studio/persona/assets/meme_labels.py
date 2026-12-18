"""Canonical interaction labels shared by gallery persistence and retrieval."""

import re

from pydantic import Field, field_validator

from ...core.models import StrictModel


class MemeInteractionLabels(StrictModel):
    action_description: str = Field(default="", max_length=200)
    emotion_progression: str = Field(default="", max_length=200)
    interaction_direction: str = Field(default="", max_length=200)
    relationship_context: str = Field(default="", max_length=200)

    @field_validator("action_description", "emotion_progression", "interaction_direction", "relationship_context")
    @classmethod
    def normalize_interaction(cls, value):
        if re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError("互动标签不能包含控制字符")
        return value.strip()


INTERACTION_LABEL_FIELDS = frozenset(MemeInteractionLabels.model_fields)
