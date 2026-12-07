"""Slack display utilities for release state."""

import json
import logging
import os
import threading
from datetime import datetime, timezone
from queue import Queue
from time import sleep
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from redis_release.github_client_async import get_workflow_link

# Max number of slack status messages in queue
MAX_QUEUE_SIZE = 10

# Slack rejects messages with more blocks than this (invalid_blocks)
SLACK_MAX_BLOCKS = 50

from .bht.state import Package, ReleaseState, Workflow, WorkflowConclusion
from .models import PackageType, ReleaseType, SlackFormat
from .state_display import (
    DisplayModelGeneric,
    Section,
    Step,
    StepStatus,
    get_display_model,
)

logger = logging.getLogger(__name__)


def table_cell(text: str, url: Optional[str] = None) -> Dict[str, Any]:
    """Build a Slack table cell, optionally linking its text to a workflow."""
    if url:
        return {
            "type": "rich_text",
            "elements": [
                {
                    "type": "rich_text_section",
                    "elements": [{"type": "link", "text": text, "url": url}],
                }
            ],
        }
    return {"type": "raw_text", "text": text}


def table_cell_text(cell: Dict[str, Any]) -> str:
    """Extract visible text for table limit validation and previews."""
    if cell["type"] == "raw_text":
        return str(cell["text"])
    return "".join(
        e["text"] for section in cell["elements"] for e in section["elements"]
    )


def fit_block_limit(
    blocks: Sequence[Optional[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Drop None blocks and truncate to SLACK_MAX_BLOCKS with an omission note."""
    filtered = [b for b in blocks if b is not None]
    if len(filtered) <= SLACK_MAX_BLOCKS:
        return filtered

    kept = filtered[: SLACK_MAX_BLOCKS - 1]
    omitted = len(filtered) - len(kept)
    logger.warning(
        f"Slack message has {len(filtered)} blocks, truncating to {SLACK_MAX_BLOCKS}"
    )
    kept.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"_{omitted} more blocks omitted (Slack {SLACK_MAX_BLOCKS}-block limit)_",
                }
            ],
        }
    )
    return kept


def init_slack_printer(
    slack_token: Optional[str],
    slack_channel_id: Optional[str],
    thread_ts: Optional[str] = None,
    reply_broadcast: bool = False,
    slack_format: SlackFormat = SlackFormat.TABLE,
    state: Optional[ReleaseState] = None,
    state_name: Optional[str] = None,
) -> "SlackStatePrinter":
    """Initialize SlackStatePrinter with validation.

    Args:
        slack_token: Slack bot token (if None, uses SLACK_BOT_TOKEN env var)
        slack_channel_id: Slack channel ID to post to
        thread_ts: Optional thread timestamp to post messages in a thread
        reply_broadcast: If True and thread_ts is set, also show in main channel
        slack_format: Slack message format (table by default; default and compact are legacy formats)
        state: Optional release state to post initial message to create the thread
        state_name: Optional state name to include in the message

    Warning: if state is provided, and thread_ts is not provided, the state will
    be modified in-place by setting the thread_ts and channel_id. Initial message
    will be posted to the channel to create the thread.

    Returns:
        SlackStatePrinter instance

    Raises:
        ValueError: If channel_id is not provided or token is not available
    """
    if not slack_channel_id:
        raise ValueError("Slack channel ID is required")

    # Get token from argument or environment variable
    token = slack_token or os.environ.get("SLACK_BOT_TOKEN")
    if not token:
        raise ValueError(
            "Slack token not provided. Use slack_token argument or set SLACK_BOT_TOKEN environment variable"
        )

    slack_printer = SlackStatePrinter(
        token, slack_channel_id, thread_ts, reply_broadcast, slack_format, state_name
    )

    # If thread_ts is not provided, post initial message to create the thread
    # and save thread_ts to the state to make all subsequent posts by the
    # workflows to be in the same thread
    if state and thread_ts is None:
        logger.info(
            "Posting initial slack message to create a thread and save thread_ts to the release state"
        )
        try:
            blocks = slack_printer.make_blocks(state)
            slack_printer.update_message(blocks)
            if state.meta.ephemeral.slack_channel_id is None:
                state.meta.ephemeral.slack_channel_id = slack_channel_id
            if slack_printer.message_ts is not None:
                state.meta.ephemeral.slack_thread_ts = slack_printer.message_ts
        except Exception:
            slack_printer.stop()
            raise

    return slack_printer


class SlackStatePrinter:
    """Handles posting and updating release state to Slack channel."""

    def __init__(
        self,
        slack_token: str,
        slack_channel_id: str,
        thread_ts: Optional[str] = None,
        reply_broadcast: bool = False,
        slack_format: SlackFormat = SlackFormat.TABLE,
        state_name: Optional[str] = None,
    ):
        """Initialize the Slack printer.

        Args:
            slack_token: Slack bot token
            slack_channel_id: Slack channel ID to post messages to
            thread_ts: Optional thread timestamp to post messages in a thread
            reply_broadcast: If True and thread_ts is set, also show in main channel
            slack_format: Slack message format (table by default; default and compact are legacy formats)
            state_name: Optional state name to include in the message
        """
        self.client = WebClient(token=slack_token)
        self.channel_id: str = slack_channel_id
        self.thread_ts = thread_ts
        self.reply_broadcast = reply_broadcast
        self.slack_format = slack_format
        self.message_ts: Optional[str] = None
        self.last_blocks_json: Optional[str] = None
        self.started_at = datetime.now(timezone.utc)
        self.state_name = state_name
        self.message_queue: Queue[Optional[List[Optional[Dict[str, Any]]]]] = Queue()
        self._queue_thread = threading.Thread(target=self.process_queue, daemon=False)
        self._queue_thread.start()

    def get_message_permalink(self) -> Optional[str]:
        """Return a URL pointing to the posted slack message, or None if no
        message has been posted yet."""
        if self.message_ts is None:
            return None
        return (
            f"https://redis.slack.com/archives/{self.channel_id}/"
            f"p{self.message_ts.replace('.', '')}"
        )

    def log_message_url(self) -> None:
        """Log the URL of the posted slack message, if any."""
        permalink = self.get_message_permalink()
        if permalink:
            logger.info(f"Slack URL: [cyan]{permalink}[/cyan]")

    def format_package_name(
        self,
        package_name: str,
        package: Package,
        display_model: DisplayModelGeneric,
    ) -> str:
        formatted = package_name.capitalize()

        formatted = display_model.get_package_name(package) or formatted

        if package.meta.release_type == ReleaseType.PUBLIC:
            release_type_str = f" - public release"
            formatted = f"*{formatted}* {release_type_str}"
        else:
            formatted = f"*{formatted}*"

        return formatted

    def blocks_append(
        self,
        blocks: List[Union[Dict[str, Any], None]],
        block: Optional[List[Union[Dict[str, Any], None]]],
    ) -> None:
        if block is not None:
            for b in block:
                if isinstance(b, dict):
                    blocks.append(b)

    def blocks_prepend(
        self,
        blocks: List[Union[Dict[str, Any], None]],
        block: Optional[List[Union[Dict[str, Any], None]]],
    ) -> None:
        if block is not None:
            for b in reversed(block):
                if isinstance(b, dict):
                    blocks.insert(0, b)

    def make_header_blocks(
        self, state: ReleaseState, all_workflow_statuses: Set[StepStatus]
    ) -> List[Union[Dict[str, Any], None]]:
        blocks: List[Union[Dict[str, Any], None]] = []

        header_prefix = "Release"
        if state.meta.is_nightly_build:
            header_prefix = "Nightly Build"
        elif state.meta.is_custom_build:
            header_prefix = "Custom Build"

        aggregated_status = self.aggregate_status(all_workflow_statuses)
        status_emoji = self.get_step_status_emoji_with_name(aggregated_status)
        if (
            state.meta.ephemeral.last_ended_at is not None
            and aggregated_status == StepStatus.RUNNING
        ):
            status_emoji = (
                f"{self.get_step_status_emoji(StepStatus.INCORRECT)} Aborted?"
            )

        blocks.append(
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": f"{header_prefix} {state.meta.tag or 'N/A'} — {status_emoji}",
                },
            }
        )

        state_name_block = None
        if self.state_name:
            state_name_block = {
                "type": "context",
                "elements": [
                    {"type": "mrkdwn", "text": f"state-name: {self.state_name}"}
                ],
            }
        self.blocks_append(blocks, [state_name_block])

        started_str = ""
        ended_str = ""
        if state.meta.ephemeral.last_started_at:
            started_str = "*Started:* " + state.meta.ephemeral.last_started_at.strftime(
                "%Y-%m-%d %H:%M:%S %Z"
            )
        if state.meta.ephemeral.last_ended_at:
            ended_str = "*Ended:* " + state.meta.ephemeral.last_ended_at.strftime(
                "%Y-%m-%d %H:%M:%S %Z"
            )
        dates_str = " | ".join(x for x in [started_str, ended_str] if x)

        dates_block = None
        if dates_str:
            dates_block = {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": dates_str}],
            }
        self.blocks_append(blocks, [dates_block])

        return blocks

    def make_custom_build_blocks(
        self, state: ReleaseState
    ) -> List[Union[Dict[str, Any], None]]:
        """Inform about custom versions used in the build."""
        blocks: List[Union[Dict[str, Any], None]] = []

        display_model = DisplayModelGeneric()
        custom_versions = display_model.get_custom_versions(state)

        if not custom_versions:
            return blocks

        # Format custom versions as a list
        version_lines = [
            f"- {name}: {version}" for name, version in custom_versions.items()
        ]
        versions_text = "\n".join(version_lines)

        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"Redis and modules versions:\n{versions_text}",
                },
            }
        )

        return blocks

    def make_package_subheader_blocks(
        self,
        package: Package,
        formatted_name: str,
        build_status_emoji: str,
        publish_status_emoji: str,
    ) -> List[Optional[Dict[str, Any]]]:
        subheader_with_emojis = ""
        if self.slack_format == SlackFormat.DEFAULT:
            # Use "Test" label for test-only package types instead of "Build"
            build_label = (
                "Test"
                if package.meta.package_type
                in (PackageType.CLIENTTEST, PackageType.FORMULA)
                else "Build"
            )
            build_with_emoji = f"*{build_label}:* {build_status_emoji}"
            publish_with_emoji = ""
            if package.publish is not None:
                publish_with_emoji = f"*Publish:* {publish_status_emoji}"
            subheader_with_emojis = "  |  ".join(
                filter(bool, [build_with_emoji, publish_with_emoji])
            )

        build_status, _ = self.get_workflow_status_emoji(package, package.build)
        publish_status = StepStatus.NOT_STARTED
        if package.publish is not None:
            publish_status, _ = self.get_workflow_status_emoji(package, package.publish)

        package_status = self.aggregate_status({build_status, publish_status})
        package_status_emoji = self.get_step_status_emoji(package_status)

        return [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "\n".join(
                        [
                            f"{package_status_emoji} {formatted_name}",
                            subheader_with_emojis,
                        ]
                    ),
                },
            }
        ]

    def add_status(self, state: ReleaseState) -> None:
        """Build blocks from state and add to message queue.

        Args:
            state: The ReleaseState to display
        """
        blocks = self.make_blocks(state)
        self.message_queue.put(blocks)

    def stop(self, timeout: Optional[float] = None) -> None:
        """Stop the queue processing thread and wait for it to finish.

        Args:
            timeout: Maximum time to wait for the thread to finish (None = wait forever)
        """
        self.message_queue.put(None)  # Unblock the queue.get()
        self._queue_thread.join(timeout=timeout)

    def process_queue(self) -> None:
        """Process message queue in a background thread.

        This is to make updates look smoother.

        Gets blocks from queue in blocking mode and calls update_message.
        Skips updates if blocks haven't changed or queue size exceeds MAX_QUEUE_SIZE.
        """
        while True:
            blocks = self.message_queue.get(block=True)

            # Check for stop signal
            if blocks is None:
                break

            blocks_json = json.dumps(blocks, sort_keys=True)

            # Skip if blocks haven't changed
            if blocks_json == self.last_blocks_json:
                logger.debug("Slack message unchanged, skipping update")
                continue

            if self.message_queue.qsize() > MAX_QUEUE_SIZE:
                logger.debug(
                    f"Queue size {self.message_queue.qsize()} exceeds {MAX_QUEUE_SIZE}, skipping update"
                )
                continue
            try:
                self.update_message(blocks)
                self.last_blocks_json = blocks_json
                sleep(1)
            except Exception as e:
                logger.error(f"Error processing queue message: {e}")

    def update_message(
        self, blocks: List[Optional[Dict[str, Any]]], text: Optional[str] = None
    ) -> bool:
        """Post or update Slack message with blocks.

        Args:
            blocks: The blocks to display
            text: Optional fallback text for the message

        Returns:
            True if message was posted/updated, False otherwise
        """
        if text is None:
            text = "Release Status"

        slack_blocks = fit_block_limit(blocks)

        try:
            if self.message_ts is None:
                # Post new message
                kwargs: Dict[str, Any] = {
                    "channel": self.channel_id,
                    "text": text,
                    "blocks": slack_blocks,
                }

                # Add thread parameters if thread_ts is set
                if self.thread_ts:
                    kwargs["thread_ts"] = self.thread_ts
                    if self.reply_broadcast:
                        kwargs["reply_broadcast"] = True

                response = self.client.chat_postMessage(**kwargs)
                self.message_ts = response["ts"]
                # Update channel_id from response (authoritative)
                channel = response.get("channel")
                if isinstance(channel, str):
                    self.channel_id = channel
                logger.info(
                    f"Posted Slack message ts={self.message_ts}"
                    + (f" in thread {self.thread_ts}" if self.thread_ts else "")
                )
                self.log_message_url()
            else:
                # Update existing message
                self.client.chat_update(
                    channel=self.channel_id,
                    ts=self.message_ts,
                    text=text,
                    blocks=slack_blocks,
                )
                logger.debug(f"Updated Slack message ts={self.message_ts}")

            return True

        except SlackApiError as e:
            error_msg = getattr(e.response, "get", lambda x: "Unknown error")("error") if hasattr(e, "response") else str(e)  # type: ignore
            logger.error(f"Slack API error: {error_msg}")
            raise

    def make_blocks(self, state: ReleaseState) -> List[Optional[Dict[str, Any]]]:
        """Assemble all blocks for the Slack message."""
        if self.slack_format == SlackFormat.TABLE:
            return self.make_table_blocks(state)

        blocks: List[Optional[Dict[str, Any]]] = []

        self.blocks_append(blocks, self.make_custom_build_blocks(state))

        blocks.append({"type": "divider"})

        all_workflow_statuses: Set[StepStatus] = set()

        # Process each package
        for package_name, package in state.packages.items():
            display_model = get_display_model(package.meta)

            formatted_name = self.format_package_name(
                package_name, package, display_model
            )

            build_status, build_status_emoji = self.get_workflow_status_emoji(
                package, package.build
            )
            publish_status = StepStatus.NOT_STARTED
            publish_status_emoji = ""
            if package.publish is not None:
                publish_status, publish_status_emoji = self.get_workflow_status_emoji(
                    package, package.publish
                )

            all_workflow_statuses.update({build_status, publish_status})

            both_not_started = (
                build_status == StepStatus.NOT_STARTED
                and publish_status == StepStatus.NOT_STARTED
            )

            # Render an explicit line for intentionally skipped packages
            skip_message = package.meta.ephemeral.skip_message
            if both_not_started and skip_message:
                skip_emoji = self.get_step_status_emoji(StepStatus.NOT_STARTED)
                self.blocks_append(
                    blocks,
                    [
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": f"{skip_emoji} {formatted_name}\n_Skipped - {skip_message}_",
                            },
                        }
                    ],
                )
                continue

            # skip if both build and publish are not started
            if both_not_started:
                continue

            is_sucess = {build_status, publish_status}.issubset(
                {StepStatus.SUCCEEDED, StepStatus.NOT_STARTED}
            )

            self.blocks_append(
                blocks,
                self.make_package_subheader_blocks(
                    package, formatted_name, build_status_emoji, publish_status_emoji
                ),
            )

            if self.slack_format == SlackFormat.DEFAULT:
                self.blocks_append(blocks, self.make_package_details_blocks(package))
            elif self.slack_format == SlackFormat.COMPACT:
                self.blocks_append(
                    blocks,
                    self.make_package_details_blocks_compact(package, display_model),
                )

            # Add package result blocks if package is successful
            if is_sucess:
                self.blocks_append(
                    blocks, self.make_package_result_blocks(package_name, state)
                )

        self.blocks_prepend(
            blocks, self.make_header_blocks(state, all_workflow_statuses)
        )

        return blocks

    def make_table_workflow_cell(
        self, package: Package, workflow: Optional[Workflow], status: StepStatus
    ) -> Dict[str, Any]:
        if workflow is None:
            return table_cell("—")
        return table_cell(
            self.get_step_status_emoji_with_name(status),
            get_workflow_link(package.meta.repo, workflow.run_id),
        )

    def make_table_package_row(
        self, package_name: str, package: Package
    ) -> Tuple[List[Dict[str, Any]], Set[StepStatus]]:
        """Render a package or client test without changing release state."""
        model = get_display_model(package.meta)
        is_test = package.meta.package_type == PackageType.CLIENTTEST
        name = model.get_package_name(package) or package_name.capitalize()
        if package.meta.release_type == ReleaseType.PUBLIC:
            name += " · public"
        statuses: Set[StepStatus] = set()
        cells = []
        details = []
        for label, workflow in (
            ("Test" if is_test else "Build", package.build),
            ("Publish", package.publish),
        ):
            status = StepStatus.NOT_STARTED
            if workflow is not None:
                status, steps = model.get_workflow_status(package, workflow)
                statuses.add(status)
                if status not in (StepStatus.SUCCEEDED, StepStatus.NOT_STARTED):
                    current = next(
                        (
                            s
                            for s in steps
                            if isinstance(s, Step) and s.status != StepStatus.SUCCEEDED
                        ),
                        None,
                    )
                    if current:
                        detail = f"{label}: {current.name}"
                        if current.message:
                            detail += f" ({current.message})"
                        details.append(detail)
            cells.append(self.make_table_workflow_cell(package, workflow, status))

        if package.meta.ephemeral.skip_message and statuses == {StepStatus.NOT_STARTED}:
            cells = [table_cell("⚪ Skipped"), table_cell("—")]
            details = [package.meta.ephemeral.skip_message]
        if (
            package.meta.package_type == PackageType.CLIENTIMAGE
            and package.build.result
        ):
            image = package.build.result.get("client_test_image")
            if image:
                details.append(str(image))
        return [
            table_cell(name),
            *(cells[:1] if is_test else cells),
            table_cell("\n".join(details) or "—"),
        ], statuses

    def make_table_blocks(self, state: ReleaseState) -> List[Optional[Dict[str, Any]]]:
        """Render packages and client tests in separate, bounded Slack tables."""
        package_rows = [
            [table_cell(name) for name in ("Package", "Build", "Publish", "Details")]
        ]
        test_rows = [[table_cell(name) for name in ("Test", "Status", "Details")]]
        statuses: Set[StepStatus] = set()
        for name, package in state.packages.items():
            row, package_statuses = self.make_table_package_row(name, package)
            statuses.update(package_statuses)
            rows = (
                test_rows
                if package.meta.package_type == PackageType.CLIENTTEST
                else package_rows
            )
            rows.append(row)

        groups = [
            (title, rows)
            for title, rows in (("Packages", package_rows), ("Tests", test_rows))
            if len(rows) > 1
        ]
        for title, rows in groups:
            if len(rows) > 100:
                raise ValueError(
                    f"{title} table has {len(rows)} rows; Slack allows 100 including the header"
                )
        characters = sum(
            len(table_cell_text(cell))
            for _, rows in groups
            for row in rows
            for cell in row
        )
        if characters > 10000:
            raise ValueError(
                f"Tables have {characters} characters; Slack allows 10000 per message"
            )

        blocks = self.make_header_blocks(state, statuses)
        blocks.extend(self.make_custom_build_blocks(state))
        for title, rows in groups:
            blocks.append(
                {"type": "header", "text": {"type": "plain_text", "text": title}}
            )
            blocks.append(
                {
                    "type": "table",
                    "column_settings": [{"is_wrapped": True}]
                    + [{} for _ in rows[0][1:-1]]
                    + [{"is_wrapped": True}],
                    "rows": rows,
                }
            )
        return blocks

    def make_package_details_blocks(
        self, package: Package
    ) -> List[Optional[Dict[str, Any]]]:
        blocks: List[Optional[Dict[str, Any]]] = []

        build_link = get_workflow_link(package.meta.repo, package.build.run_id)
        build_details = self.collect_workflow_details_slack(
            package, package.build, build_link
        )
        publish_details = ""
        if package.publish is not None:
            publish_link = get_workflow_link(package.meta.repo, package.publish.run_id)
            publish_details = self.collect_workflow_details_slack(
                package,
                package.publish,
                publish_link,
            )

        if build_details or publish_details:
            elements = []
            if build_details:
                elements.append({"type": "mrkdwn", "text": build_details})
            if package.publish is not None and publish_details:
                elements.append({"type": "mrkdwn", "text": publish_details})
            blocks.append({"type": "context", "elements": elements})

        return blocks

    def make_package_details_blocks_compact(
        self, package: Package, display_model: DisplayModelGeneric
    ) -> List[Optional[Dict[str, Any]]]:
        blocks: List[Optional[Dict[str, Any]]] = []

        # Collect build workflow details
        build_link = get_workflow_link(package.meta.repo, package.build.run_id)
        build_workflow_status = display_model.get_workflow_status(
            package, package.build
        )

        build_section = ""
        build_step = ""
        if build_workflow_status[0] != StepStatus.NOT_STARTED:
            build_section, build_step = self.format_steps_compact(
                build_workflow_status[1], build_link
            )

        # Collect publish workflow details
        publish_section = ""
        publish_step = ""
        if package.publish is not None:
            publish_link = get_workflow_link(package.meta.repo, package.publish.run_id)
            publish_workflow_status = display_model.get_workflow_status(
                package, package.publish
            )
            if publish_workflow_status[0] != StepStatus.NOT_STARTED:
                publish_section, publish_step = self.format_steps_compact(
                    publish_workflow_status[1], publish_link
                )

        # Collect section names (left) and current steps (right), newline separated
        left_texts = []
        right_texts = []

        if build_section:
            left_texts.append(build_section)
        if build_step:
            right_texts.append(build_step)

        if publish_section:
            left_texts.append(publish_section)
        if publish_step:
            right_texts.append(publish_step)

        if left_texts or right_texts:
            elements = []
            if left_texts:
                elements.append({"type": "mrkdwn", "text": "\n".join(left_texts)})
            if right_texts:
                elements.append({"type": "mrkdwn", "text": "\n".join(right_texts)})
            blocks.append({"type": "context", "elements": elements})

        return blocks

    def make_package_result_blocks(
        self, package_name: str, state: ReleaseState
    ) -> Optional[List[Union[Dict[str, Any], None]]]:
        blocks: List[Union[Dict[str, Any], None]] = []
        if package_name == "clientimage":
            self.blocks_append(blocks, self.make_clientimage_result_blocks(state))
        return blocks

    def make_clientimage_result_blocks(
        self, state: ReleaseState
    ) -> Optional[List[Union[Dict[str, Any], None]]]:

        blocks: List[Union[Dict[str, Any], None]] = []

        # Client image result
        clientimage_package = state.packages.get("clientimage")
        if clientimage_package is not None:
            result = clientimage_package.build.result
            if result is not None:
                client_test_image = result.get("client_test_image")
                if client_test_image:
                    blocks.append(
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": f"```\n{client_test_image}\n```",
                            },
                        }
                    )

        return blocks

    def get_workflow_status_emoji(
        self, package: Package, workflow: Workflow
    ) -> Tuple[StepStatus, str]:
        display_model = get_display_model(package.meta)

        # Check workflow status
        workflow_status = display_model.get_workflow_status(package, workflow)
        return (
            workflow_status[0],
            self.get_step_status_emoji_with_name(workflow_status[0]),
        )

    def get_step_status_emoji(self, status: StepStatus) -> str:
        if status == StepStatus.SUCCEEDED:
            return "✅"
        elif status == StepStatus.RUNNING:
            return "⏳"
        elif status == StepStatus.FAILED:
            return "❌"
        elif status == StepStatus.NOT_STARTED:
            return "⚪"
        else:
            return "⚠️"

    def get_step_status_emoji_with_name(self, status: StepStatus) -> str:
        if status == StepStatus.SUCCEEDED:
            return f"{self.get_step_status_emoji(status)} Success"
        elif status == StepStatus.RUNNING:
            return f"{self.get_step_status_emoji(status)} In progress"
        elif status == StepStatus.NOT_STARTED:
            return f"{self.get_step_status_emoji(status)} Not started"
        elif status == StepStatus.INCORRECT:
            return f"️{self.get_step_status_emoji(status)} Invalid state"
        else:  # FAILED
            return f"{self.get_step_status_emoji(status)} Failed"

    def collect_workflow_details_slack(
        self,
        package: Package,
        workflow: Workflow,
        workflow_link: Optional[str],
    ) -> str:
        details: List[str] = []
        display_model = get_display_model(package.meta)

        workflow_status = display_model.get_workflow_status(package, workflow)
        # Add workflow details
        if workflow_status[0] != StepStatus.NOT_STARTED:
            details.extend(
                self.format_steps_for_slack(workflow_status[1], workflow_link)
            )

        return "\n".join(details)

    def format_steps_for_slack(
        self,
        steps: List[Union[Step, Section]],
        workflow_link: Optional[str],
    ) -> List[str]:
        details: List[str] = []

        for item in steps:
            if isinstance(item, Section):
                if item.is_workflow and workflow_link:
                    details.append(f"<{workflow_link}|*{item.name}*>")
                else:
                    details.append(f"*{item.name}*")
            elif isinstance(item, Step):
                if item.status == StepStatus.SUCCEEDED:
                    details.append(
                        f"{self.get_step_status_emoji(item.status)} {item.name}"
                    )
                elif item.status == StepStatus.RUNNING:
                    details.append(
                        f"{self.get_step_status_emoji(item.status)} {item.name}"
                    )
                elif item.status == StepStatus.NOT_STARTED:
                    details.append(
                        f"{self.get_step_status_emoji(item.status)} {item.name}"
                    )
                else:  # FAILED or INCORRECT
                    msg = f" ({item.message})" if item.message else ""
                    details.append(
                        f"{self.get_step_status_emoji(item.status)} {item.name}{msg}"
                    )
                    break

        return details

    def format_steps_compact(
        self,
        steps: List[Union[Step, Section]],
        workflow_link: Optional[str],
    ) -> Tuple[str, str]:
        """Format step details for Slack display in compact format.

        Returns:
            A tuple of (SectionName, CurrentStep)
        """
        current_section = ""
        current_step = ""

        for item in steps:
            if isinstance(item, Section):
                if item.is_workflow and workflow_link:
                    current_section = f"<{workflow_link}|*{item.name}*>"
                else:
                    current_section = f"*{item.name}*"
            elif isinstance(item, Step):
                if item.status == StepStatus.SUCCEEDED:
                    current_step = (
                        f"{self.get_step_status_emoji_with_name(item.status)}"
                    )
                    pass
                else:
                    msg = f" ({item.message})" if item.message else ""
                    current_step = (
                        f"{self.get_step_status_emoji(item.status)} {item.name}{msg}"
                    )
                    break

        return (current_section, current_step)

    def aggregate_status(self, statuses: Set[StepStatus]) -> StepStatus:
        """Return the most relevant status from a set of statuses of all workflow steps."""
        if StepStatus.RUNNING in statuses:
            return StepStatus.RUNNING
        elif StepStatus.FAILED in statuses:
            return StepStatus.FAILED
        elif StepStatus.SUCCEEDED in statuses:
            return StepStatus.SUCCEEDED
        return StepStatus.NOT_STARTED
