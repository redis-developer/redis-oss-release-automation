"""Tests for the AMI package type: release gate, release type and debian wait."""

from typing import Optional

import pytest
from py_trees.common import Status

from redis_release.bht.behaviours_ami import (
    AwaitDebianPublish,
    DetectReleaseTypeAmi,
    NeedToReleaseAmi,
)
from redis_release.bht.state import PackageMeta, ReleaseMeta, Workflow
from redis_release.bht.tree_factory import get_factory
from redis_release.bht.tree_factory_ami import AmiFactory
from redis_release.models import PackageType, ReleaseType


def _gate(tag: Optional[str]) -> NeedToReleaseAmi:
    return NeedToReleaseAmi("Need To Release?", PackageMeta(), ReleaseMeta(tag=tag))


def _detect(tag: Optional[str]) -> DetectReleaseTypeAmi:
    return DetectReleaseTypeAmi(
        "Detect Release Type", PackageMeta(), ReleaseMeta(tag=tag)
    )


# tag -> does the AMI release run? (8.2.x GA only)
@pytest.mark.parametrize(
    "tag,expected",
    [
        ("8.2.0", True),
        ("8.2.11", True),
        ("8.2-rc1", False),
        ("8.2-m01", False),
        ("8.2.1-int1", False),
        ("8.0.5", False),
        ("8.4.0", False),
        ("8.12.0", False),
        ("9.2.0", False),
    ],
)
def test_gate_by_version(tag: str, expected: bool) -> None:
    behaviour = _gate(tag)
    behaviour.initialise()
    status = behaviour.update()
    if expected:
        assert status == Status.SUCCESS
        assert behaviour.package_meta.ephemeral.skip_message is None
    else:
        assert status == Status.FAILURE
        assert behaviour.package_meta.ephemeral.skip_message is not None
        assert "8.2.x" in behaviour.package_meta.ephemeral.skip_message


@pytest.mark.parametrize("tag", ["unstable", "custom-build-xyz", None])
def test_gate_does_not_release_other_tags(tag: Optional[str]) -> None:
    behaviour = _gate(tag)
    behaviour.initialise()
    assert behaviour.update() == Status.FAILURE


def test_gate_clears_stale_skip_message_when_running() -> None:
    behaviour = _gate("8.2.11")
    behaviour.package_meta.ephemeral.skip_message = "stale from a previous run"
    behaviour.initialise()
    assert behaviour.update() == Status.SUCCESS
    assert behaviour.package_meta.ephemeral.skip_message is None


def test_detect_ga_is_public() -> None:
    behaviour = _detect("8.2.11")
    behaviour.initialise()
    assert behaviour.update() == Status.SUCCESS
    assert behaviour.package_meta.release_type == ReleaseType.PUBLIC


@pytest.mark.parametrize("tag", ["8.2-rc1", "8.2.1-int1"])
def test_detect_rejects_non_ga(tag: str) -> None:
    behaviour = _detect(tag)
    behaviour.initialise()
    assert behaviour.update() == Status.FAILURE
    assert behaviour.package_meta.release_type is None


def test_detect_keeps_release_type_from_state() -> None:
    behaviour = _detect("8.2.11")
    behaviour.package_meta.release_type = ReleaseType.PUBLIC
    behaviour.initialise()
    assert behaviour.update() == Status.SUCCESS
    assert behaviour.package_meta.release_type == ReleaseType.PUBLIC


def _await(
    debian_status: Optional[Status], publish: Optional[Workflow]
) -> AwaitDebianPublish:
    debian_meta = PackageMeta()
    debian_meta.ephemeral.root_node_status = debian_status
    return AwaitDebianPublish(
        "Await Debian Publish", PackageMeta(), debian_meta, publish
    )


@pytest.mark.parametrize("debian_status", [None, Status.RUNNING])
def test_await_waits_while_debian_runs(debian_status: Optional[Status]) -> None:
    assert _await(debian_status, Workflow()).update() == Status.RUNNING


def test_await_succeeds_when_debian_published() -> None:
    publish = Workflow()
    publish.result = {"packages": []}
    assert _await(Status.SUCCESS, publish).update() == Status.SUCCESS


@pytest.mark.parametrize("publish", [None, Workflow()])
def test_await_fails_when_debian_did_not_publish(publish: Optional[Workflow]) -> None:
    assert _await(Status.FAILURE, publish).update() == Status.FAILURE


def test_factory_is_registered() -> None:
    assert isinstance(get_factory(PackageType.AMI), AmiFactory)
