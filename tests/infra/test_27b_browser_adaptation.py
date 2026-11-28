from pathlib import Path

import pytest

from tuber_studio.infra.inference.responses_provider import EmptyResponseTurn, _turn
from tuber_studio.infra.platforms.bilibili.browser_comments import BilibiliBrowserCommentPublisher


def test_responses_turn_strips_leading_newlines_and_keeps_empty_guard():
    turn = _turn(
        {
            "id": "resp_1",
            "status": "completed",
            "output": [
                {"type": "reasoning", "status": "completed", "content": []},
                {
                    "type": "message",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "\n\n确实挺有梗的。"}],
                },
            ],
        },
        set(),
        1024,
    )
    assert turn.text == "确实挺有梗的。"

    with pytest.raises(EmptyResponseTurn):
        _turn(
            {
                "id": "resp_empty",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "\n\n   \n"}],
                    }
                ],
            },
            set(),
            1024,
        )


async def test_browser_comment_organic_warmup_runs_before_editor_focus(tmp_path: Path):
    events: list[tuple[str, object]] = []

    class FakeMouse:
        async def move(self, x: float, y: float, steps: int = 1) -> None:
            events.append(("mouse_move", (x, y, steps)))

    class FakeLocator:
        def __init__(self, name: str):
            self.name = name
            self.first = self

        async def wait_for(self, **kwargs) -> None:
            events.append(("wait_for", self.name))

        async def scroll_into_view_if_needed(self) -> None:
            events.append(("scroll_into_view", self.name))

    class FakePage:
        mouse = FakeMouse()

        def locator(self, selector: str) -> FakeLocator:
            return FakeLocator(selector)

        async def evaluate(self, script: str, arg=None):
            events.append(("evaluate", script))
            return None

    publisher = BilibiliBrowserCommentPublisher(
        sessdata="s",
        csrf="c",
        uid="1",
        profile_dir=tmp_path / "profile",
        dwell_range=(0.0, 0.0),
    )
    page = FakePage()
    host = page.locator("bili-comments").first
    await publisher._organic_warmup(page, host)

    assert events[0] == ("scroll_into_view", "bili-comments")
    assert any(name == "evaluate" and "scrollBy" in str(val) for name, val in events)
    assert any(name == "mouse_move" for name, _ in events)
