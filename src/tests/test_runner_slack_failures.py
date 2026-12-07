"""Slack reporting must not stop release execution or hide release errors."""

from typing import Tuple, cast
from unittest.mock import MagicMock, Mock

import pytest
from py_trees.behaviours import Success
from slack_sdk.errors import SlackApiError

from redis_release.bht import tree as runner
from redis_release.bht.state import ReleaseState
from redis_release.config import Config
from redis_release.models import ReleaseArgs, SlackArgs
from redis_release.state_slack import SlackStatePrinter


RunnerSetup = Tuple[Config, ReleaseArgs, MagicMock, Mock]


@pytest.fixture
def setup_runner(monkeypatch: pytest.MonkeyPatch) -> RunnerSetup:
    state = ReleaseState()
    manager = MagicMock()
    manager.__enter__.return_value = manager
    manager.state = state
    manager.default_state.return_value = state
    monkeypatch.setattr(runner, "StateManager", Mock(return_value=manager))
    monkeypatch.setattr(runner, "create_token_provider_from_env", Mock())
    monkeypatch.setattr(runner, "GitHubClientAsync", Mock())
    monkeypatch.setattr(runner, "arrange_packages_list", Mock(return_value=[]))
    monkeypatch.setattr(
        runner, "create_root_node", Mock(return_value=Success("release"))
    )
    monkeypatch.setattr(runner, "log_tree_state_with_markup", Mock())
    monkeypatch.setattr(runner, "print_state", Mock())
    printer = Mock()
    monkeypatch.setattr(runner, "init_slack_printer", Mock(return_value=printer))
    args = ReleaseArgs(
        release_tag="8.12.1",
        slack_args=SlackArgs(bot_token="unused", channel_id="CTEST"),
    )
    return Config(version=1, packages={}), args, manager, printer


@pytest.mark.parametrize(
    "error",
    [
        ValueError("table too large"),
        SlackApiError("post failed", {"error": "invalid_blocks"}),
        RuntimeError("initialization failed"),
    ],
)
def test_initialization_failure_allows_release(
    setup_runner: RunnerSetup, error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    config, args, manager, printer = setup_runner
    cast(Mock, runner.init_slack_printer).side_effect = error
    with runner.initialize_tree_and_state(config, args, storage=Mock()) as (tree, _):
        tree.tick()
        tree.tick()
        assert tree.count == 2
    assert manager.sync.call_count == 3
    assert "continuing without Slack reporting" in caplog.text
    printer.add_status.assert_not_called()
    cast(Mock, runner.print_state).assert_called_once()


def test_tick_failure_allows_later_tick_and_report(
    setup_runner: RunnerSetup, caplog: pytest.LogCaptureFixture
) -> None:
    config, args, manager, printer = setup_runner
    printer.add_status.side_effect = [ValueError("table too large"), None, None]
    with runner.initialize_tree_and_state(config, args, storage=Mock()) as (tree, _):
        tree.tick()
        tree.tick()
        assert tree.count == 2
    assert printer.add_status.call_count == 3
    printer.stop.assert_called_once()
    assert manager.sync.call_count == 3
    assert "continuing release" in caplog.text


@pytest.mark.parametrize("release_fails", [False, True])
def test_final_report_failure_stops_real_worker(
    setup_runner: RunnerSetup, release_fails: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, args, manager, _ = setup_runner
    printer = SlackStatePrinter("unused", "CTEST")
    monkeypatch.setattr(
        printer, "make_blocks", Mock(side_effect=ValueError("table too large"))
    )
    cast(Mock, runner.init_slack_printer).return_value = printer
    try:

        def run() -> None:
            with runner.initialize_tree_and_state(config, args, storage=Mock()):
                if release_fails:
                    raise RuntimeError("original release failure")

        if release_fails:
            with pytest.raises(RuntimeError, match="original release failure"):
                run()
        else:
            run()
        assert not printer._queue_thread.is_alive()
        assert manager.state.meta.ephemeral.last_ended_at is not None
        cast(Mock, runner.print_state).assert_called_once()
    finally:
        if printer._queue_thread.is_alive():
            printer.stop()


def test_state_sync_failure_still_propagates_and_stops_printer(
    setup_runner: RunnerSetup,
) -> None:
    config, args, manager, printer = setup_runner
    manager.sync.side_effect = RuntimeError("storage unavailable")
    with pytest.raises(RuntimeError, match="storage unavailable"):
        with runner.initialize_tree_and_state(config, args, storage=Mock()):
            pass
    printer.stop.assert_called_once()


def test_stop_failure_does_not_mask_release_failure(
    setup_runner: RunnerSetup, caplog: pytest.LogCaptureFixture
) -> None:
    config, args, manager, printer = setup_runner
    printer.stop.side_effect = RuntimeError("stop failed")
    with pytest.raises(RuntimeError, match="original release failure"):
        with runner.initialize_tree_and_state(config, args, storage=Mock()):
            raise RuntimeError("original release failure")
    assert "Failed to stop Slack printer" in caplog.text
    cast(Mock, runner.print_state).assert_called_once()
