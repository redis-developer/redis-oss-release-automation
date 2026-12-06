"""Tests for Slack block limits in SlackStatePrinter."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, List, Tuple, Union
from unittest.mock import MagicMock

import pytest

from redis_release.bht.state import Package, ReleaseState, Workflow
from redis_release.config import Config
from redis_release.models import SlackFormat
from redis_release.state_display import (
    DisplayModelGeneric,
    Section,
    Step,
    StepStatus,
)
from redis_release.state_slack import (
    SLACK_MAX_BLOCKS,
    SlackStatePrinter,
    fit_block_limit,
)

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config.yaml"


def _all_succeeded(
    self: DisplayModelGeneric, package: Package, workflow: Workflow
) -> Tuple[StepStatus, List[Union[Step, Section]]]:
    return (
        StepStatus.SUCCEEDED,
        [
            Section(name="Build Workflow", is_workflow=True),
            Step(name="Get result", status=StepStatus.SUCCEEDED),
        ],
    )


@pytest.fixture
def printer() -> Iterator[MagicMock]:
    def make(slack_format: SlackFormat) -> SlackStatePrinter:
        p = SlackStatePrinter("xoxb-test", "C123", slack_format=slack_format)
        p.client = MagicMock()
        p.client.chat_postMessage.return_value = {"ts": "1.0", "channel": "C123"}
        created.append(p)
        return p

    created: List[SlackStatePrinter] = []
    yield make  # type: ignore[misc]
    for p in created:
        p.stop()


def _full_release_state() -> ReleaseState:
    state = ReleaseState.from_config(Config.from_yaml(CONFIG_PATH))
    state.meta.tag = "8.12.1"
    state.meta.ephemeral.last_started_at = datetime.now(timezone.utc)
    state.meta.ephemeral.last_ended_at = datetime.now(timezone.utc)
    state.packages["clientimage"].build.result = {"client_test_image": "img:tag"}
    return state


@pytest.mark.parametrize("slack_format", list(SlackFormat))
def test_full_release_fits_block_limit(
    printer, monkeypatch: pytest.MonkeyPatch, slack_format: SlackFormat
) -> None:
    monkeypatch.setattr(DisplayModelGeneric, "get_workflow_status", _all_succeeded)
    p = printer(slack_format)

    blocks = [b for b in p.make_blocks(_full_release_state()) if b is not None]

    assert len(blocks) <= SLACK_MAX_BLOCKS


def test_fit_block_limit_truncates_with_note() -> None:
    blocks = [{"type": "divider"} for _ in range(SLACK_MAX_BLOCKS + 10)]

    result = fit_block_limit(blocks)  # type: ignore[arg-type]

    assert len(result) == SLACK_MAX_BLOCKS
    note = result[-1]
    assert note is not None and note["type"] == "context"
    assert "11 more blocks omitted" in note["elements"][0]["text"]


def test_fit_block_limit_drops_none_and_keeps_small_lists() -> None:
    blocks = [{"type": "divider"}, None, {"type": "divider"}]

    assert fit_block_limit(blocks) == [{"type": "divider"}, {"type": "divider"}]


def test_update_message_sends_at_most_limit(printer) -> None:
    p = printer(SlackFormat.DEFAULT)
    blocks = [{"type": "divider"} for _ in range(SLACK_MAX_BLOCKS * 2)]

    p.update_message(blocks)  # type: ignore[arg-type]
    p.update_message(blocks)  # type: ignore[arg-type]

    posted = p.client.chat_postMessage.call_args.kwargs["blocks"]
    updated = p.client.chat_update.call_args.kwargs["blocks"]
    assert len(posted) == SLACK_MAX_BLOCKS
    assert len(updated) == SLACK_MAX_BLOCKS
