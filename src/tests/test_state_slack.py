"""Tests for Slack block limits in SlackStatePrinter."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Union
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
    init_slack_printer,
)

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config.yaml"

Blocks = List[Optional[Dict[str, Any]]]
PrinterFactory = Callable[[SlackFormat], Tuple[SlackStatePrinter, MagicMock]]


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
def printer() -> Iterator[PrinterFactory]:
    created: List[SlackStatePrinter] = []

    def make(slack_format: SlackFormat) -> Tuple[SlackStatePrinter, MagicMock]:
        p = SlackStatePrinter("xoxb-test", "C123", slack_format=slack_format)
        client = MagicMock()
        client.chat_postMessage.return_value = {"ts": "1.0", "channel": "C123"}
        p.client = client
        created.append(p)
        return p, client

    yield make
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
    printer: PrinterFactory,
    monkeypatch: pytest.MonkeyPatch,
    slack_format: SlackFormat,
) -> None:
    monkeypatch.setattr(DisplayModelGeneric, "get_workflow_status", _all_succeeded)
    p, _ = printer(slack_format)

    blocks = [b for b in p.make_blocks(_full_release_state()) if b is not None]

    assert len(blocks) <= SLACK_MAX_BLOCKS


def test_fit_block_limit_truncates_with_note() -> None:
    blocks: Blocks = [{"type": "divider"} for _ in range(SLACK_MAX_BLOCKS + 10)]

    result = fit_block_limit(blocks)

    assert len(result) == SLACK_MAX_BLOCKS
    note = result[-1]
    assert note["type"] == "context"
    assert "11 more blocks omitted" in note["elements"][0]["text"]


def test_fit_block_limit_drops_none_and_keeps_small_lists() -> None:
    blocks: Blocks = [{"type": "divider"}, None, {"type": "divider"}]

    assert fit_block_limit(blocks) == [{"type": "divider"}, {"type": "divider"}]


def test_update_message_sends_at_most_limit(printer: PrinterFactory) -> None:
    p, client = printer(SlackFormat.DEFAULT)
    blocks: Blocks = [{"type": "divider"} for _ in range(SLACK_MAX_BLOCKS * 2)]

    p.update_message(blocks)
    p.update_message(blocks)

    posted = client.chat_postMessage.call_args.kwargs["blocks"]
    updated = client.chat_update.call_args.kwargs["blocks"]
    assert len(posted) == SLACK_MAX_BLOCKS
    assert len(updated) == SLACK_MAX_BLOCKS


def test_init_slack_printer_stops_queue_thread_on_initial_post_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = ReleaseState.from_config(Config(version=1, packages={}))
    stopped = False

    def fail_update_message(self: SlackStatePrinter, blocks: object) -> bool:
        raise RuntimeError("slack post failed")

    original_stop = SlackStatePrinter.stop

    def track_stop(self: SlackStatePrinter, timeout: Optional[float] = None) -> None:
        nonlocal stopped
        stopped = True
        original_stop(self, timeout)

    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setattr(SlackStatePrinter, "update_message", fail_update_message)
    monkeypatch.setattr(SlackStatePrinter, "stop", track_stop)

    with pytest.raises(RuntimeError, match="slack post failed"):
        init_slack_printer(None, "C123", state=state)

    assert stopped is True
