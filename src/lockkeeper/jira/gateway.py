"""The only door to Jira for tools: every allowlist and restricted-content rule lives here."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from lockkeeper.config import LockkeeperConfig
from lockkeeper.jira.client import ISSUE_KEY, JiraClient
from lockkeeper.jira.guard import is_readable, is_writable_project, quote_jql, scope_jql
from lockkeeper.jira.model import JSON, Comment, Issue, Transition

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


class RestrictedError(Exception):
    """The issue or project is restricted or not allowlisted, so it is never read or written."""


@dataclass(frozen=True)
class IssueDetail:
    """One readable issue with its recent comments and available transitions."""

    issue: Issue
    comments: list[Comment]
    transitions: list[Transition]


def make_write_client(base_url: str, email: str, token: str) -> JiraClient:
    """Build the client the write path uses: short timeouts and no read retries.

    Per attempt the worst case is 9 s (connect 2 + write 2 + read 4 + pool 1), so one read plus
    one write is 18 s, under the kernel's `execute_timeout_ms=20_000`.
    """
    http = httpx.Client(
        base_url=base_url,
        auth=httpx.BasicAuth(email, token),
        timeout=httpx.Timeout(connect=2.0, read=4.0, write=2.0, pool=1.0),
        follow_redirects=False,
    )
    return JiraClient(base_url, email, token, http=http, read_retries=0)


def _project_of(key: str) -> str:
    if not ISSUE_KEY.fullmatch(key):
        raise ValueError(f"invalid issue key {key!r}: must match {ISSUE_KEY.pattern}")
    return key.rsplit("-", 1)[0]


class JiraGateway:
    """Scoped reads and guarded writes over a Jira client.

    Reads go through `client`. `write_client` serves the pre-write guard reads and every write;
    it defaults to `client`.
    """

    def __init__(
        self,
        client: JiraClient,
        cfg: LockkeeperConfig,
        *,
        write_client: JiraClient | None = None,
    ) -> None:
        """Wrap the clients and the team configuration."""
        self._client = client
        self._write_client = write_client if write_client is not None else client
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
        return self._require_readable(self._client.get_issue(key, fields=FIELDS))

    def version(self, key: str) -> str:
        """Return the issue's `updated` string."""
        return self.get(key).updated

    def get_detail(self, key: str) -> IssueDetail:
        """Fetch a readable issue with its last comments and available transitions."""
        issue = self.get(key)
        comments = self._client.comments(key)[-COMMENTS_SHOWN:]
        return IssueDetail(issue, comments, self._client.transitions(key))

    def comments(self, key: str) -> list[Comment]:
        """List every comment of a readable issue."""
        self.get(key)
        return self._client.comments(key)

    def find_by_label(self, label: str) -> list[Issue]:
        """Search the read scope for issues carrying a label. Internal, for reconciliation."""
        return self.search(f"labels = {quote_jql(label)}", limit=5)

    # -- guarded reads on the write path -----------------------------------------------------

    def guard_write(self, key: str) -> Issue:
        """Read an issue through the write client and require it to be readable and writable.

        Raises:
            RestrictedError: The issue is restricted, outside the allowlist or not writable.
        """
        self._require_writable_key(key)
        return self._require_readable(self._write_client.get_issue(key, fields=FIELDS))

    def write_transitions(self, key: str) -> list[Transition]:
        """List transitions through the write client (the issue was just guarded)."""
        self._require_writable_key(key)
        return self._write_client.transitions(key)

    # -- writes ------------------------------------------------------------------------------

    def _require_writable_key(self, key: str) -> None:
        if not is_writable_project(_project_of(key), self._cfg):
            raise RestrictedError(f"{key} is restricted and cannot be written.")

    def _require_clean_labels(self, labels: object) -> None:
        if isinstance(labels, list) and set(labels) & self._cfg.restricted_labels:
            raise RestrictedError("a restricted label cannot be written.")

    def create_issue(self, fields: dict[str, JSON]) -> str:
        """Create an issue in a writable project and return its key."""
        project = fields.get("project")
        key = project.get("key") if isinstance(project, dict) else None
        if not isinstance(key, str) or not is_writable_project(key, self._cfg):
            raise RestrictedError(f"project {key!r} is restricted and cannot be written.")
        self._require_clean_labels(fields.get("labels"))
        return self._write_client.create_issue(fields)

    def edit_issue(self, key: str, fields: dict[str, JSON]) -> None:
        """Set fields on an issue in a writable project."""
        self._require_writable_key(key)
        self._require_clean_labels(fields.get("labels"))
        self._write_client.edit_issue(key, fields)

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
