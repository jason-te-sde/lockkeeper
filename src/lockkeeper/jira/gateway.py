"""The only door to Jira for tools: every allowlist and restricted-content rule lives here."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from lockkeeper.config import LockkeeperConfig
from lockkeeper.jira.client import (
    ISSUE_KEY,
    InvalidIssueKey,
    JiraClient,
    JiraError,
)
from lockkeeper.jira.guard import is_readable, is_writable_project, quote_jql, scope_jql
from lockkeeper.jira.model import JSON, Comment, Issue, Link, Transition

FIELDS = (
    "project",
    "issuetype",
    "summary",
    "description",
    "status",
    "priority",
    "labels",
    "components",
    "duedate",
    "assignee",
    "reporter",
    "updated",
    "issuelinks",
)
COMMENTS_SHOWN = 10
RESERVED_PREFIX = "lk-"


class RestrictedError(Exception):
    """The issue or project is restricted or not allowlisted, so it is never read or written."""


@dataclass(frozen=True)
class IssueDetail:
    """One readable issue with its recent comments and available transitions."""

    issue: Issue
    comments: list[Comment]
    transitions: list[Transition]
    links: list[Link]  # only links to issues confirmed readable


WRITE_READ_TIMEOUT_S = 4.0
"""How long the write client waits on one socket read; see `make_write_client`."""


def make_write_client(base_url: str, email: str, token: str) -> JiraClient:
    """Build the client the write path uses: short timeouts and no read retries.

    The connect (2 s), write (2 s) and pool (1 s) phases bound how long a request can wait
    before it is sent. The read timeout (4 s) limits each socket read, not the whole response,
    so the time to an answer is not bounded; the write path relies on `OutcomeUnknown` and
    reconciliation instead (see docs/design/jira-rest-notes.md, Timeouts).
    """
    http = httpx.Client(
        base_url=base_url,
        auth=httpx.BasicAuth(email, token),
        timeout=httpx.Timeout(connect=2.0, read=WRITE_READ_TIMEOUT_S, write=2.0, pool=1.0),
        follow_redirects=False,
    )
    return JiraClient(base_url, email, token, http=http, read_retries=0)


def _project_of(key: str) -> str:
    if not ISSUE_KEY.fullmatch(key):
        raise InvalidIssueKey(f"invalid issue key {key!r}: must match {ISSUE_KEY.pattern}")
    return key.rsplit("-", 1)[0]


class JiraGateway:
    """Scoped reads and guarded writes over a Jira client.

    Reads go through `client`. `write_client` serves the pre-write guard reads and every write.
    """

    def __init__(
        self,
        client: JiraClient,
        cfg: LockkeeperConfig,
        *,
        write_client: JiraClient,
    ) -> None:
        """Wrap the clients and the team configuration."""
        self._client = client
        self._write_client = write_client
        self._cfg = cfg

    @property
    def cfg(self) -> LockkeeperConfig:
        """The team configuration this gateway enforces."""
        return self._cfg

    # -- reads -------------------------------------------------------------------------------

    def _require_readable(self, issue: Issue) -> Issue:
        if not is_readable(issue.project, issue.labels, self._cfg):
            raise RestrictedError(f"{issue.key} is restricted and cannot be read.")
        return issue

    def search(self, jql: str, limit: int = 20) -> list[Issue]:
        """Run model-written JQL inside the read scope and drop anything unreadable.

        Raises:
            JqlRejected: The JQL cannot be scoped safely.
        """
        found = self._client.search(scope_jql(jql, self._cfg), fields=FIELDS, limit=limit)
        return [i for i in found if is_readable(i.project, i.labels, self._cfg)]

    def get(self, key: str) -> Issue:
        """Fetch one readable issue.

        Raises:
            RestrictedError: The issue is restricted or outside the allowlist.
        """
        project = _project_of(key)
        if not is_readable(project, (), self._cfg):
            raise RestrictedError(f"{key} is restricted and cannot be read.")
        return self._require_readable(self._client.get_issue(key, fields=FIELDS))

    def version(self, key: str) -> str:
        """Return the issue's `updated` string."""
        return self.get(key).updated

    def get_detail(self, key: str) -> IssueDetail:
        """Fetch a readable issue with its last comments and available transitions."""
        issue = self.get(key)
        comments = self._client.comments(key)[-COMMENTS_SHOWN:]
        transitions = self._client.transitions(key)
        return IssueDetail(issue, comments, transitions, self._readable_links(issue))

    def _readable_links(self, issue: Issue) -> list[Link]:
        """Keep a link only when its other end is confirmed readable.

        A restricted project is known from the key alone. A confidential label in an allowed
        project is only visible on the issue, so each distinct linked issue is fetched; a link
        whose issue cannot be fetched is dropped as well.
        """
        verdict: dict[str, bool] = {}
        for link in issue.links:
            other = link.other_key
            if other not in verdict:
                try:
                    self.get(other)
                    verdict[other] = True
                except (RestrictedError, JiraError, InvalidIssueKey):
                    verdict[other] = False
        return [link for link in issue.links if verdict[link.other_key]]

    def comments(self, key: str) -> list[Comment]:
        """List every comment of a readable issue."""
        self.get(key)
        return self._client.comments(key)

    def find_by_label(self, label: str) -> list[Issue]:
        """Search the read scope for issues carrying a label. Internal, for reconciliation."""
        return self.search(f"labels = {quote_jql(label)}", limit=5)

    def created_key_by_label(self, label: str) -> str | None:
        """Return the key of the issue carrying a lockkeeper idempotency label, if indexed.

        Internal, for reconciling a create whose answer was lost. The label is unique per
        action, so the search has no read scope: an issue that turned restricted after it
        was created must still be found, or the create would be repeated. Only the key
        leaves this method (only the labels are requested, never other content), and an
        unrelated label is refused.

        Raises:
            ValueError: The label is not a lockkeeper idempotency label.
        """
        if not label.startswith(RESERVED_PREFIX):
            raise ValueError("only an idempotency label can be looked up unscoped")
        found = self._client.search(f"labels = {quote_jql(label)}", fields=("labels",), limit=5)
        return found[0].key if found else None

    # -- guarded reads on the write path -----------------------------------------------------

    def guard_write(self, key: str) -> Issue:
        """Read an issue through the write client and require it to be readable and writable.

        Raises:
            RestrictedError: The issue is restricted, outside the allowlist or not writable.
        """
        self._require_writable_key(key)
        return self._require_readable(self._write_client.get_issue(key, fields=FIELDS))

    def write_comments(self, key: str) -> list[Comment]:
        """List comments through the write client (the issue was just guarded)."""
        self._require_writable_key(key)
        return self._write_client.comments(key)

    def write_transitions(self, key: str) -> list[Transition]:
        """List transitions through the write client (the issue was just guarded)."""
        self._require_writable_key(key)
        return self._write_client.transitions(key)

    # -- writes ------------------------------------------------------------------------------

    def _require_writable_key(self, key: str) -> None:
        if not is_writable_project(_project_of(key), self._cfg):
            raise RestrictedError(f"{key} is restricted and cannot be written.")

    def _require_clean_labels(self, labels: object, allowed: str | None = None) -> None:
        """Refuse restricted labels and every reserved `lk-` label except `allowed`."""
        if not isinstance(labels, list):
            return
        for label in labels:
            if label == allowed:
                continue
            if label in self._cfg.restricted_labels or (
                isinstance(label, str) and label.startswith(RESERVED_PREFIX)
            ):
                raise RestrictedError(f"label {label!r} is reserved or restricted.")

    def create_issue(self, fields: dict[str, JSON], *, idem_label: str | None = None) -> str:
        """Create an issue in a writable project and return its key.

        `idem_label` is the one reserved label the create may carry: its own marker.
        """
        project = fields.get("project")
        key = project.get("key") if isinstance(project, dict) else None
        if not isinstance(key, str) or not is_writable_project(key, self._cfg):
            raise RestrictedError(f"project {key!r} is restricted and cannot be written.")
        self._require_clean_labels(fields.get("labels"), idem_label)
        return self._write_client.create_issue(fields)

    def edit_issue(
        self, key: str, fields: dict[str, JSON], update: dict[str, JSON] | None = None
    ) -> None:
        """Set fields and apply label add/remove operations on an issue in a writable project."""
        self._require_writable_key(key)
        self._require_clean_labels(fields.get("labels"))
        if update is not None:
            ops = update.get("labels")
            for op in ops if isinstance(ops, list) else []:
                if isinstance(op, dict):
                    self._require_clean_labels(list(op.values()))
        self._write_client.edit_issue(key, fields, update)

    def add_comment(self, key: str, text: str) -> str:
        """Comment on an issue in a writable project and return the comment id."""
        self._require_writable_key(key)
        return self._write_client.add_comment(key, text)

    def transition(self, key: str, transition_id: str) -> None:
        """Move an issue in a writable project through the workflow."""
        self._require_writable_key(key)
        self._write_client.transition(key, transition_id)

    def assign(self, key: str, account_id: str | None) -> None:
        """Assign an issue in a writable project."""
        self._require_writable_key(key)
        self._write_client.assign(key, account_id)

    def link(self, type_name: str, inward_key: str, outward_key: str) -> None:
        """Link two issues that are both in writable projects."""
        self._require_writable_key(inward_key)
        self._require_writable_key(outward_key)
        self._write_client.link(type_name, inward_key, outward_key)
