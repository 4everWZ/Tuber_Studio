"""Tests for outfit_guidance override and backward-compatible fallback in workstation_images."""

from __future__ import annotations

import base64

from tuber_studio.persona.assets.workstation_images import ImageBrief, image_payload


def test_image_payload_prefers_non_empty_outfit_guidance_and_keeps_fallback():
    data = b"fake-png-bytes"
    encoded = base64.b64encode(data).decode("ascii")

    mature_brief = ImageBrief(variant="mature", kind="scene", prompt="在阳台看海")
    q_brief = ImageBrief(variant="q", kind="reaction", prompt="鼓脸生气")

    # 1. Explicit non-empty outfit_guidance takes precedence
    custom_payload = image_payload(
        mature_brief,
        data,
        character_id="whale",
        outfit_guidance="  Use custom winter coat guidance with a white scarf.  ",
    )
    assert custom_payload["reference_image_base64"] == encoded
    assert custom_payload["prompt"].startswith("Draw one finished illustration of this character in the following scene: 在阳台看海\n")
    assert "Use custom winter coat guidance with a white scarf." in custom_payload["prompt"]
    assert "no inward knee collapse" in custom_payload["prompt"]
    assert "no inward-pointing toes" in custom_payload["prompt"]
    assert "Mary Jane" not in custom_payload["prompt"]

    # 2. None or whitespace-only outfit_guidance falls back to whale mature guidance
    fallback_mature = image_payload(mature_brief, data, character_id="whale")
    assert "Mary Jane" in fallback_mature["prompt"]
    assert "pelvis" in fallback_mature["prompt"]

    blank_mature = image_payload(mature_brief, data, character_id="whale", outfit_guidance="   \n ")
    assert blank_mature == fallback_mature

    # 3. Other combinations fall back to generic character design guidance + reaction framing
    reaction_payload = image_payload(q_brief, data, character_id="whale", outfit_guidance=None)
    assert reaction_payload["prompt"].startswith("Draw a single reaction sticker:")
    assert "Multiple views depict the same individual." in reaction_payload["prompt"]

    other_mature = image_payload(mature_brief, data, character_id="starlight", outfit_guidance="")
    assert "Multiple views depict the same individual." in other_mature["prompt"]
    assert "Mary Jane" not in other_mature["prompt"]
