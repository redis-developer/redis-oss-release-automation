from typing import Optional

import pytest

from redis_release.bht.state import ReleaseState
from redis_release.config import Config
from redis_release.state_slack import SlackStatePrinter, init_slack_printer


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
