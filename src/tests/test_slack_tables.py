"""Production Slack table rendering and delivery contracts (no network calls)."""

import inspect
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Sequence, Type, cast
from unittest.mock import Mock

import pytest
from py_trees.common import Status

from redis_release.bht.state import (
    ClientImageMeta,
    ClientTestMeta,
    Package,
    PackageMeta,
    ReleaseState,
    Workflow,
)
from redis_release.cli_util import parse_slack_format
from redis_release.models import PackageType, SlackArgs, SlackFormat, WorkflowType
from redis_release.state_slack import (
    SlackStatePrinter,
    init_slack_printer,
    table_cell_text,
)


@pytest.fixture
def printer() -> Iterator[SlackStatePrinter]:
    printer = SlackStatePrinter("unused", "CTEST", thread_ts="123.456")
    printer.client = Mock()
    yield printer
    printer.stop()


def package(kind: PackageType = PackageType.DEBIAN, name: str = "Package") -> Package:
    meta_types: Dict[PackageType, Type[PackageMeta]] = {
        PackageType.CLIENTIMAGE: ClientImageMeta,
        PackageType.CLIENTTEST: ClientTestMeta,
    }
    meta_type = meta_types.get(kind, PackageMeta)
    return Package(
        meta=meta_type(
            package_type=kind, package_display_name=name, repo="redis/example"
        ),
        build=Workflow(workflow_type=WorkflowType.BUILD),
    )


def tables(blocks: Sequence[Optional[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    return [b for b in blocks if b and b["type"] == "table"]


def test_default_selection(printer: SlackStatePrinter) -> None:
    assert printer.slack_format == SlackFormat.TABLE
    assert SlackArgs().format == SlackFormat.TABLE
    assert parse_slack_format(None) == SlackFormat.TABLE
    assert parse_slack_format("TABLE") == SlackFormat.TABLE
    assert (
        inspect.signature(init_slack_printer).parameters["slack_format"].default
        == SlackFormat.TABLE
    )
    from redis_release.slack_bot import ReleaseBot, run_bot
    from redis_release.cli import release, status, slack_bot

    for entrypoint in (ReleaseBot, run_bot):
        assert (
            inspect.signature(entrypoint).parameters["slack_format"].default
            == SlackFormat.TABLE
        )
    for command in (release, status, slack_bot):
        option = inspect.signature(command).parameters["slack_format"].default
        assert parse_slack_format(option.default) == SlackFormat.TABLE


def test_grouping_and_not_started(printer: SlackStatePrinter) -> None:
    state = ReleaseState(
        packages={
            "formula": package(PackageType.FORMULA, "Formula"),
            "image": package(PackageType.CLIENTIMAGE, "Image"),
            "client": package(PackageType.CLIENTTEST, "Client"),
            "debian": package(name="Debian"),
        }
    )
    before = state.model_dump_json()
    rendered = tables(printer.make_blocks(state))
    assert [[table_cell_text(r[0]) for r in t["rows"]] for t in rendered] == [
        ["Package", "Formula", "Image", "Debian"],
        ["Test", "Client"],
    ]
    assert all(len(r) == 4 for r in rendered[0]["rows"])
    assert all(len(r) == 3 for r in rendered[1]["rows"])
    assert table_cell_text(rendered[0]["rows"][1][1]) == "⚪ Not started"
    assert table_cell_text(rendered[0]["rows"][1][2]) == "—"
    assert state.model_dump_json() == before


@pytest.mark.parametrize("kind", [PackageType.DEBIAN, PackageType.CLIENTTEST])
def test_empty_groups_omitted(printer: SlackStatePrinter, kind: PackageType) -> None:
    assert tables(printer.make_blocks(ReleaseState())) == []
    assert (
        len(tables(printer.make_blocks(ReleaseState(packages={"one": package(kind)}))))
        == 1
    )


def test_skips_image_results_and_workflow_links(printer: SlackStatePrinter) -> None:
    skipped = package()
    skipped.meta.ephemeral.skip_message = "Unsupported release"
    image = package(PackageType.CLIENTIMAGE)
    image.build.result = {"client_test_image": "registry/image:8.12.1"}
    linked = package()
    linked.build.run_id = 123
    linked.publish = Workflow(workflow_type=WorkflowType.PUBLISH, run_id=456)
    rows = tables(
        printer.make_blocks(
            ReleaseState(packages={"skip": skipped, "image": image, "linked": linked})
        )
    )[0]["rows"]
    assert table_cell_text(rows[1][1]) == "⚪ Skipped"
    assert table_cell_text(rows[1][-1]) == "Unsupported release"
    assert "registry/image:8.12.1" in table_cell_text(rows[2][-1])
    for cell, run_id in zip(rows[3][1:3], (123, 456)):
        assert (
            cell["elements"][0]["elements"][0]["url"]
            == f"https://github.com/redis/example/actions/runs/{run_id}"
        )


@pytest.mark.parametrize(
    "status,label", [(Status.RUNNING, "In progress"), (Status.FAILURE, "Failed")]
)
def test_active_workflow_details(
    printer: SlackStatePrinter, status: Status, label: str
) -> None:
    p = package()
    p.meta.ref = "main"
    p.build.triggered_at = datetime.now(timezone.utc)
    p.build.run_id = 123
    p.build.ephemeral.wait_for_completion = status
    p.build.ephemeral.wait_for_completion_message = "workflow detail"
    row = tables(printer.make_blocks(ReleaseState(packages={"one": p})))[0]["rows"][1]
    assert label in table_cell_text(row[1])
    assert table_cell_text(row[-1]) == "Build: Wait for completion (workflow detail)"


def test_row_limit_includes_header(printer: SlackStatePrinter) -> None:
    state = ReleaseState(packages={str(i): package() for i in range(99)})
    assert len(tables(printer.make_blocks(state))[0]["rows"]) == 100
    state.packages["overflow"] = package()
    with pytest.raises(ValueError, match="100 including the header"):
        printer.make_blocks(state)


def test_character_limit_combines_tables(printer: SlackStatePrinter) -> None:
    state = ReleaseState(
        packages={"package": package(), "test": package(PackageType.CLIENTTEST)}
    )
    initial = tables(printer.make_blocks(state))
    count = sum(
        len(table_cell_text(c)) for t in initial for row in t["rows"] for c in row
    )
    package_meta = state.packages["package"].meta
    assert package_meta.package_display_name is not None
    package_meta.package_display_name += "x" * (10000 - count)
    printer.make_blocks(state)  # Exactly the limit is valid.
    test_meta = state.packages["test"].meta
    assert test_meta.package_display_name is not None
    test_meta.package_display_name += "x"
    with pytest.raises(ValueError, match="10000 per message"):
        printer.make_blocks(state)


@pytest.mark.parametrize("format", [SlackFormat.DEFAULT, SlackFormat.COMPACT])
def test_explicit_legacy_formats(
    printer: SlackStatePrinter, format: SlackFormat
) -> None:
    printer.slack_format = parse_slack_format(format.value)
    p = package()
    p.meta.ephemeral.identify_ref = Status.RUNNING
    blocks = [
        b
        for b in printer.make_blocks(ReleaseState(packages={"one": p}))
        if b is not None
    ]
    assert not tables(blocks)
    assert any(b["type"] == "context" for b in blocks)
    sections = [b["text"]["text"] for b in blocks if b["type"] == "section"]
    assert any("*Package*" in text for text in sections)
    assert any("*Build:*" in text for text in sections) == (
        format == SlackFormat.DEFAULT
    )


def test_post_then_update_keeps_thread_and_message(printer: SlackStatePrinter) -> None:
    cast(Mock, printer.client.chat_postMessage).return_value = {
        "ts": "999.000",
        "channel": "CTEST",
    }
    state = ReleaseState(packages={"one": package()})
    first = printer.make_blocks(state)
    printer.update_message(first)
    call = cast(Mock, printer.client.chat_postMessage).call_args.kwargs
    assert call["thread_ts"] == "123.456"
    assert call["blocks"] == first
    state.packages["one"].meta.ephemeral.skip_message = "Skipped deliberately"
    second = printer.make_blocks(state)
    printer.update_message(second)
    cast(Mock, printer.client.chat_postMessage).assert_called_once()
    assert cast(Mock, printer.client.chat_update).call_args.kwargs == {
        "channel": "CTEST",
        "ts": "999.000",
        "text": "Release Status",
        "blocks": second,
    }
