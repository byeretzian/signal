from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from signal_app.analytics import GrowthResult, MetricName, calculate_growth
from signal_app.catalog import artist_to_read, find_musicbrainz_artist, get_artist
from signal_app.config import get_settings
from signal_app.db import create_database_engine
from signal_app.domain import ArtistRead


@contextmanager
def read_only_session(engine: Engine) -> Iterator[Session]:
    statements = {
        "postgresql": "SET TRANSACTION READ ONLY",
        "sqlite": "PRAGMA query_only = ON",
    }
    with Session(engine) as session:
        session.execute(text(statements[engine.dialect.name]))
        yield session


def create_mcp_server(engine: Engine) -> MCPServer:
    server = MCPServer("Signal")
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    @server.tool(annotations=read_only)
    def lookup_artist(musicbrainz_id: uuid.UUID) -> ArtistRead:
        """Find an artist already in Signal's catalog by MusicBrainz ID."""
        with read_only_session(engine) as session:
            artist = find_musicbrainz_artist(session, str(musicbrainz_id))
            if artist is None:
                raise ValueError("Artist is absent from Signal's catalog")
            return artist_to_read(artist)

    @server.tool(annotations=read_only)
    def verified_artist_growth(
        artist_id: uuid.UUID,
        start_date: date,
        end_date: date,
        metric: MetricName = "listener_count",
    ) -> GrowthResult:
        """Calculate growth from real ListenBrainz observations on both requested dates."""
        with read_only_session(engine) as session:
            get_artist(session, artist_id)
            return calculate_growth(
                session,
                artist_id=artist_id,
                start_date=start_date,
                end_date=end_date,
                metric=metric,
                source="listenbrainz",
                tolerance_days=0,
            )

    return server


def main() -> None:
    database_url = get_settings().signal_mcp_database_url
    if database_url is None:
        raise SystemExit("Set SIGNAL_MCP_DATABASE_URL to the read-only database connection")
    engine = create_database_engine(database_url.get_secret_value())
    try:
        create_mcp_server(engine).run(transport="stdio")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
