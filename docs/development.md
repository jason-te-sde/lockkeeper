# Development

Everything below runs without a Jira account or model keys unless noted.

```sh
uv run pytest -q                      # no database or keys needed
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest tests/safety -q         # the safety gate; rewrites results/safety-gate.json
uv run pytest -m mcp -q               # tests that spawn the stdio MCP server
scripts/pgtest.sh start               # throwaway Postgres on port 55433
LOCKKEEPER_TEST_DSN=$(scripts/pgtest.sh dsn) uv run pytest -m integration -q
scripts/pgtest.sh stop
cd web && npm run lint && npm run typecheck && npm test && npm run build
scripts/clean_clone.sh                # fresh clone, locked install, tests, web build
```
