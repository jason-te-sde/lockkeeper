> Example norms. Replace with your team's own.

# Triage

## What a bug report needs

Every bug report states the steps to reproduce, the expected result, the actual result and the
environment. A report that lacks some of these is still filed: its description lists what is
missing, and the triager follows up with the reporter.

## Severity versus priority

Severity is how badly the product breaks. Priority is how soon we fix it. A cosmetic typo on the
home page has low severity but can still carry a high priority before a launch. The reporter
suggests a severity and the triager sets the priority.

## When to label regression

Add the `regression` label when the behaviour worked in an earlier release and broke in a later
one. Note the last known good version in a comment so the cause can be bisected.

## Duplicates

Search before filing. Link a duplicate to the original with a Duplicate link and close it.
