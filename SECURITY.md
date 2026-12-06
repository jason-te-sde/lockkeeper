# Security policy

## Supported versions

Only the latest release receives fixes.

## Reporting a vulnerability

Please report a vulnerability privately through GitHub: on the repository page, open the Security tab and choose "Report a vulnerability". Do not open a public issue for it.

Include the version, what you expected, what happened and a way to reproduce it. A failing case for the safety gate (`tests/safety`) is ideal.

You can expect an acknowledgement within a week. This is a small project maintained by one person, so fix times vary with severity.

## Scope

In scope: a way to make a write reach Jira without a matching approval, to make one approved action write twice, to read or write a restricted project or label, to make a tool send data to a host other than the configured Jira base URL, to read a secret from logs, errors, tool results or model context, or to make Jira or knowledge-base text act as an instruction.

The [threat model](docs/threat-model.md) lists the attacker model, the assumptions and the known limits. A finding that falls inside a documented limit is still welcome as a report but is not a new vulnerability.
