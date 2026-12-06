> Example norms. Replace with your team's own.

# Labels

## ui

Use `ui` for layout, styling, copy and interaction problems that the user sees on screen.

## browser

Use `browser` when a bug appears only in one browser, such as Safari, Firefox or Chrome. Name the
browser and its version in the description.

## backend

Use `backend` for API, database and server errors, including slow responses.

## regression

Use `regression` for behaviour that used to work and broke in a recent release.

## customer-reported and tech-debt

Use `customer-reported` when a customer raised the problem. Support links the ticket.

Use `tech-debt` for cleanup work that does not change behaviour, such as refactors and upgrades.

## confidential

The `confidential` label marks restricted issues. lockkeeper never reads them. Do not add it to
ordinary bugs.
