from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import langchain_openai
import pytest
from sqlalchemy.orm import Session

from signal_app.agent import GrowthAgent, OpenAIQuestionInterpreter, QuestionPlan
from signal_app.models import Artist, ArtistMetricSnapshot

CASES = Path(__file__).resolve().parents[2] / "evals" / "cases" / "milestone_1.jsonl"
SOURCE = "listenbrainz"
END_DATE = date(2026, 3, 31)


@pytest.mark.parametrize(
    "case",
    [json.loads(line) for line in CASES.read_text().splitlines() if line.strip()],
    ids=lambda case: case["id"],
)
def test_artist_growth_contract(
    case: dict[str, Any], session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FixtureModel:
        def with_structured_output(self, schema: type[QuestionPlan]) -> FixtureModel:
            assert schema is QuestionPlan
            return self

        def invoke(self, prompt: str) -> dict[str, Any]:
            assert case["question"] in prompt
            return case["model_response"]

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", lambda **_: FixtureModel())

    artist = Artist(name="Synthetic evaluation artist")
    session.add(artist)
    session.flush()
    observations = [
        ArtistMetricSnapshot(
            artist_id=artist.id,
            source=SOURCE,
            snapshot_date=date.fromisoformat(row["snapshot_date"]),
            listener_count=row.get("listener_count"),
            listen_count=row.get("listen_count"),
            provider_metadata={"fixture": "synthetic evaluation", "synthetic": True}
            if row.get("synthetic")
            else {"fixture": "synthetic evaluation simulating provider evidence"},
        )
        for row in case["snapshots"]
    ]
    session.add_all(observations)
    session.commit()
    snapshot_ids = {
        observation.snapshot_date.isoformat(): observation.id for observation in observations
    }

    result = GrowthAgent(
        session=session,
        interpreter=OpenAIQuestionInterpreter(model="fixture-model", api_key="unused"),
    ).run(
        question=case["question"],
        artist_id=artist.id,
        artist_name=artist.name,
        end_date=END_DATE,
        source=SOURCE,
    )

    assert result.status == case["expected_status"]
    assert case["answer_contains"] in result.answer
    if excluded := case.get("answer_excludes"):
        assert excluded not in result.answer

    if case["expected_tool"] is None:
        assert result.tools == []
        assert result.supporting_data is None
        assert result.sources == []
        return

    [tool] = result.tools
    assert tool.tool == case["expected_tool"] and tool.success
    assert tool.arguments == {"artist_id": str(artist.id), **case["expected_arguments"]}
    growth = result.supporting_data
    assert growth is not None and growth.artist_id == artist.id
    assert growth.metric == case["expected_arguments"]["metric"]
    assert growth.source == SOURCE and result.sources == [SOURCE]
    assert growth.percentage_change == case["expected_percentage_change"]
    assert growth.absolute_change == case["expected_absolute_change"]
    assert [growth.start.value, growth.end.value] == case["expected_values"]
    endpoints = [growth.start, growth.end]
    assert [endpoint.requested_date.isoformat() for endpoint in endpoints] == [
        case["expected_arguments"]["start_date"], case["expected_arguments"]["end_date"]
    ]
    for endpoint, expected_date in zip(endpoints, case["expected_dates"], strict=True):
        actual_date = endpoint.actual_date.isoformat() if endpoint.actual_date else None
        assert actual_date == expected_date
        assert endpoint.snapshot_id == snapshot_ids.get(expected_date)
