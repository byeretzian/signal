# Signal MCP server

`signal_app.mcp_server` exposes Signal's catalog and growth analytics to MCP clients over stdio.
It is a thin adapter: each tool calls the same typed functions the API uses, so no SQL or formulas
are duplicated here.

## Tools

| Tool | What it returns |
| --- | --- |
| `lookup_artist` | An artist already in Signal's catalog, found by MusicBrainz ID. Returns an error if the artist has not been added. |
| `verified_artist_growth` | `listener_count` or `listen_count` growth between two dates, using only ListenBrainz observations recorded on exactly those dates. If either date is missing, the status is `insufficient_data` rather than an estimate. |

Both tools are marked read-only. Chain them: call `lookup_artist` to get Signal's `id`, then pass
it as `artist_id` to `verified_artist_growth`.

## Read-only database role

The server only needs `SELECT` on three tables. Every session also runs
`SET TRANSACTION READ ONLY`, but give it a login that cannot write either way. As the database
owner on Postgres:

```sql
CREATE ROLE signal_mcp LOGIN PASSWORD '<choose a strong password>';
GRANT USAGE ON SCHEMA public TO signal_mcp;
GRANT SELECT ON artists, artist_external_ids, artist_metric_snapshots TO signal_mcp;
```

On Neon, create the role in the console or with the SQL above, then copy its connection string.

## Running it

Install the optional dependency and point the server at the read-only login:

```bash
pip install '.[mcp]'
export SIGNAL_MCP_DATABASE_URL='postgresql+psycopg://signal_mcp:<password>@<host>/<db>?sslmode=require'
python -m signal_app.mcp_server
```

The server refuses to start without `SIGNAL_MCP_DATABASE_URL`. It never falls back to
`DATABASE_URL`, so it cannot pick up the owner login by accident. For a local try-out, a SQLite
URL such as `sqlite:///./signal.db` works too.

## Client setup

Claude Code:

```bash
claude mcp add signal \
  --env SIGNAL_MCP_DATABASE_URL='postgresql+psycopg://signal_mcp:<password>@<host>/<db>?sslmode=require' \
  -- /path/to/signal/.venv/bin/python -m signal_app.mcp_server
```

Claude Desktop or any other client with a JSON config:

```json
{
  "mcpServers": {
    "signal": {
      "command": "/path/to/signal/.venv/bin/python",
      "args": ["-m", "signal_app.mcp_server"],
      "env": {
        "SIGNAL_MCP_DATABASE_URL": "postgresql+psycopg://signal_mcp:<password>@<host>/<db>?sslmode=require"
      }
    }
  }
}
```

Use the absolute path to the Python interpreter where Signal is installed. Clients do not run your
shell profile, so a bare `python` may resolve to a different environment.

## Tests

`tests/integration/test_mcp_server.py` covers both tools in-process, including the error for an
unknown artist. It also launches the real server over stdio against a seeded SQLite file, then lists
the tools and calls each one. The tests skip when the `mcp` extra is not installed.
