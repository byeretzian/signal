from __future__ import annotations

import sys
import uuid
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session

pytest.importorskip("mcp")

from mcp import Client
from mcp.client.stdio import StdioServerParameters

import signal_app
from signal_app.db import Base
from signal_app.mcp_server import create_mcp_server
from signal_app.models import Artist, ArtistExternalId, ArtistMetricSnapshot

MUSICBRAINZ_ID = "a74b1b7f-71a5-4011-9441-d0b5e4122711"
TOOLS = {"lookup_artist", "verified_artist_growth"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def seeded(tmp_path: Path) -> tuple[str, uuid.UUID]:
    """A file-backed SQLite catalog with one artist and two ListenBrainz observations."""
    url = f"sqlite:///{tmp_path / 'signal.db'}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        artist = Artist(name="Test Artist")
        session.add(artist)
        session.flush()
        session.add_all(
            [
                ArtistExternalId(
                    artist_id=artist.id, provider="musicbrainz", external_id=MUSICBRAINZ_ID
                ),
                ArtistMetricSnapshot(
                    artist_id=artist.id,
                    snapshot_date=date(2026, 1, 1),
                    source="listenbrainz",
                    listener_count=1_000,
                ),
                ArtistMetricSnapshot(
                    artist_id=artist.id,
                    snapshot_date=date(2026, 1, 31),
                    source="listenbrainz",
                    listener_count=1_250,
                ),
            ]
        )
        session.commit()
        artist_id = artist.id
    engine.dispose()
    return url, artist_id


@pytest.fixture
def engine(seeded: tuple[str, uuid.UUID]) -> Engine:
    return create_engine(seeded[0])


def growth_args(artist_id: uuid.UUID) -> dict[str, str]:
    return {"artist_id": str(artist_id), "start_date": "2026-01-01", "end_date": "2026-01-31"}


@pytest.mark.anyio
async def test_tools_return_catalog_data(engine: Engine, seeded: tuple[str, uuid.UUID]) -> None:
    artist_id = seeded[1]
    async with Client(create_mcp_server(engine)) as client:
        tools = await client.list_tools()
        assert {tool.name for tool in tools.tools} == TOOLS
        assert all(tool.annotations and tool.annotations.read_only_hint for tool in tools.tools)

        artist = await client.call_tool("lookup_artist", {"musicbrainz_id": MUSICBRAINZ_ID})
        assert not artist.is_error
        assert artist.structured_content is not None
        assert artist.structured_content["name"] == "Test Artist"

        growth = await client.call_tool("verified_artist_growth", growth_args(artist_id))
        assert not growth.is_error
        assert growth.structured_content is not None
        assert growth.structured_content["status"] == "ok"
        assert growth.structured_content["absolute_change"] == 250


@pytest.mark.anyio
async def test_unknown_artist_is_a_tool_error(engine: Engine) -> None:
    async with Client(create_mcp_server(engine)) as client:
        result = await client.call_tool("lookup_artist", {"musicbrainz_id": str(uuid.uuid4())})
    assert result.is_error


@pytest.mark.anyio
async def test_stdio_transport_lists_and_calls_every_tool(
    seeded: tuple[str, uuid.UUID],
) -> None:
    url, artist_id = seeded
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "signal_app.mcp_server"],
        env={
            "SIGNAL_MCP_DATABASE_URL": url,
            # The child process imports signal_app from the same checkout as this test.
            "PYTHONPATH": str(Path(signal_app.__file__).parents[1]),
        },
    )
    async with Client(params) as client:
        tools = await client.list_tools()
        assert {tool.name for tool in tools.tools} == TOOLS

        artist = await client.call_tool("lookup_artist", {"musicbrainz_id": MUSICBRAINZ_ID})
        assert not artist.is_error

        growth = await client.call_tool("verified_artist_growth", growth_args(artist_id))
        assert not growth.is_error
        assert growth.structured_content is not None
        assert growth.structured_content["percentage_change"] == 25.0
