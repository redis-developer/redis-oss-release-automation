from typing import Optional

from py_trees.common import Status

from redis_release.bht.behaviours import LoggingAction
from redis_release.bht.state import PackageMeta, ReleaseMeta, Workflow
from redis_release.models import RedisVersion, ReleaseType

# The AWS Marketplace listing carries the 8.2 line only.
AMI_VERSION_LINE = (8, 2)


class DetectReleaseTypeAmi(LoggingAction):
    """The Marketplace has no pre-release channel, so only GA releases are public."""

    def __init__(
        self,
        name: str,
        package_meta: PackageMeta,
        release_meta: ReleaseMeta,
        log_prefix: str = "",
    ) -> None:
        self.release_meta = release_meta
        self.package_meta = package_meta
        self.release_version: Optional[RedisVersion] = None
        super().__init__(name=name, log_prefix=log_prefix)

    def initialise(self) -> None:
        if self.package_meta.release_type is not None:
            return
        if self.release_meta.tag is None or self.release_meta.tag == "unstable":
            return
        try:
            self.release_version = RedisVersion.parse(self.release_meta.tag)
        except ValueError as e:
            self.logger.error(f"Failed to parse release tag: {e}")

    def update(self) -> Status:
        result: Status = Status.FAILURE

        if self.package_meta.release_type is not None:
            result = Status.SUCCESS
            self.feedback_message = (
                f"Release type for AMI (from state): {self.package_meta.release_type}"
            )
        elif self.release_version is not None and self.release_version.is_ga:
            self.package_meta.release_type = ReleaseType.PUBLIC
            result = Status.SUCCESS
            self.feedback_message = (
                f"Detected release type for AMI: {self.package_meta.release_type}"
            )
        else:
            self.feedback_message = "AMI is released for GA versions only"

        if self.log_once(
            "release_type_detected", self.package_meta.ephemeral.log_once_flags
        ):
            if result == Status.SUCCESS:
                self.logger.info(f"[green]{self.feedback_message}[/green]")
            else:
                self.logger.error(f"[red]{self.feedback_message}[/red]")
        return result


class AwaitDebianPublish(LoggingAction):
    """Wait for the debian package to finish; the AMI installs it from packages.redis.io."""

    def __init__(
        self,
        name: str,
        package_meta: PackageMeta,
        debian_package_meta: PackageMeta,
        debian_publish_workflow: Optional[Workflow],
        log_prefix: str = "",
    ) -> None:
        self.package_meta = package_meta
        self.debian_package_meta = debian_package_meta
        self.debian_publish_workflow = debian_publish_workflow
        super().__init__(name=name, log_prefix=log_prefix)

    def update(self) -> Status:
        # None means debian has not been ticked yet.
        status = self.debian_package_meta.ephemeral.root_node_status
        if status is None or status == Status.RUNNING:
            self.feedback_message = "Waiting for debian package to be published"
            return Status.RUNNING

        if (
            self.debian_publish_workflow is not None
            and self.debian_publish_workflow.result is not None
        ):
            self.feedback_message = "Debian package is published"
            return Status.SUCCESS

        self.feedback_message = "Debian package was not published"
        if self.log_once("await_debian", self.package_meta.ephemeral.log_once_flags):
            self.logger.error(f"[red]{self.feedback_message}[/red]")
        return Status.FAILURE


# Conditions


class NeedToReleaseAmi(LoggingAction):
    """Release the AMI for GA versions of the 8.2 line only."""

    def __init__(
        self,
        name: str,
        package_meta: PackageMeta,
        release_meta: ReleaseMeta,
        log_prefix: str = "",
    ) -> None:
        self.package_meta = package_meta
        self.release_meta = release_meta
        self.release_version: Optional[RedisVersion] = None
        super().__init__(name=name, log_prefix=log_prefix)

    def initialise(self) -> None:
        if self.release_version is not None:
            return
        if self.release_meta.tag is None or self.release_meta.tag == "unstable":
            return
        try:
            self.release_version = RedisVersion.parse(self.release_meta.tag)
        except ValueError as e:
            self.logger.error(f"Failed to parse release tag: {e}")

    @staticmethod
    def _in_ami_line(version: RedisVersion) -> bool:
        return version.is_ga and (version.major, version.minor) == AMI_VERSION_LINE

    def update(self) -> Status:
        result: Status = Status.FAILURE
        line = f"{AMI_VERSION_LINE[0]}.{AMI_VERSION_LINE[1]}"

        if self.release_meta.tag is None:
            self.feedback_message = "Release tag is not set"
        elif self.release_meta.tag == "unstable":
            self.feedback_message = "Skip unstable release for AMI"
        elif self.release_version is None:
            self.feedback_message = "Failed to parse release version"
        elif not self._in_ami_line(self.release_version):
            self.feedback_message = f"Skip release for AMI {str(self.release_version)}: only {line}.x GA releases"
            self.package_meta.ephemeral.skip_message = self.feedback_message
        else:
            self.feedback_message = (
                f"Need to release AMI version {str(self.release_version)}"
            )
            self.package_meta.ephemeral.skip_message = None
            result = Status.SUCCESS

        if self.log_once("need_to_release", self.package_meta.ephemeral.log_once_flags):
            color_open = "" if result == Status.SUCCESS else "[yellow]"
            color_close = "" if result == Status.SUCCESS else "[/]"
            self.logger.info(f"{color_open}{self.feedback_message}{color_close}")
        return result
