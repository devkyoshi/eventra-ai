"""Tests for the Venue & Logistics Agent — Member 2.

Covers the LLM narrative merge (which must tolerate malformed model output)
as well as the existing fallback path.
"""

from __future__ import annotations

from datetime import datetime

import pytest

import event_planner.agents.venue as venue_agent
from event_planner.agents.venue import (
    _coerce_venue_id,
    _index_narratives,
    venue_node,
)
from event_planner.llm.client import LLMError
from event_planner.state.event_state import (
    EventRequirements,
    Venue,
    WeatherInfo,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_venue(venue_id: int, name: str) -> Venue:
    return Venue(
        id=venue_id,
        name=name,
        capacity_min=20,
        capacity_max=120,
        price_per_day_lkr=75_000,
        amenities=["projector", "wifi"],
        location="Colombo 5",
        description="Test venue.",
        fit_score=0.8,
        source="venue_db",
        latitude=6.893,
        longitude=79.8612,
    )


@pytest.fixture
def requirements() -> EventRequirements:
    return EventRequirements(
        event_type="tech_meetup",
        attendee_count=50,
        location="Colombo",
        budget_lkr=250_000,
        event_date=datetime(2027, 5, 15, 9, 0),
        duration_hours=6,
        special_requirements=[],
    )


@pytest.fixture
def venues() -> list[Venue]:
    return [
        _make_venue(26, "Stein Studios Event Hall"),
        _make_venue(14, "IIT Auditorium"),
        _make_venue(11, "Hatch Works Event Space"),
    ]


@pytest.fixture
def weather() -> WeatherInfo:
    return WeatherInfo(
        date="2027-05-15",
        temperature_c=29.0,
        precipitation_probability=10,
        conditions="Mainly clear",
        is_outdoor_friendly=True,
    )


@pytest.fixture
def run_venue(monkeypatch, venues, weather, requirements):
    """Run venue_node with DB and weather calls stubbed out."""
    monkeypatch.setattr(venue_agent, "search_venues", lambda **kwargs: venues)
    monkeypatch.setattr(
        venue_agent, "get_weather_forecast", lambda **kwargs: weather
    )
    return lambda: venue_node({"requirements": requirements})


# ---------------------------------------------------------------------------
# venue_node integration (LLM mocked via conftest mock_llm fixture)
# ---------------------------------------------------------------------------


def test_venue_node_tolerates_narrative_missing_venue_id(mock_llm, run_venue):
    """Regression: a narrative without venue_id must not crash the request."""
    mock_llm.return_value = {
        "venues": [
            {
                "venue_id": 26,
                "pros": ["Great AV setup"],
                "cons": ["Limited parking"],
                "weather_advisory": "Clear and warm.",
            },
            {
                "venue_id": 14,
                "pros": ["Central location"],
                "cons": [],
                "weather_advisory": "Clear and warm.",
            },
            {
                # No venue_id / id at all — this used to raise KeyError.
                "pros": ["Orphaned narrative"],
                "cons": [],
                "weather_advisory": "Clear and warm.",
            },
        ]
    }

    result = run_venue()

    options = result["venue_options"]
    assert [rec.venue.id for rec in options] == [26, 14, 11]
    assert options[0].pros == ["Great AV setup"]
    assert options[1].pros == ["Central location"]
    assert options[2].pros == []


def test_venue_node_accepts_alternate_id_key_and_string_ids(mock_llm, run_venue):
    """The model sometimes uses "id" or a numeric string instead of venue_id."""
    mock_llm.return_value = {
        "venues": [
            {
                "id": 26,
                "pros": ["Alternate key"],
                "cons": [],
                "weather_advisory": "",
            },
            {
                "venue_id": "14",
                "pros": ["String id"],
                "cons": [],
                "weather_advisory": "",
            },
            {
                "venue_id": 999,
                "pros": ["Unknown venue"],
                "cons": [],
                "weather_advisory": "",
            },
        ]
    }

    options = run_venue()["venue_options"]

    assert options[0].pros == ["Alternate key"]
    assert options[1].pros == ["String id"]
    assert options[2].pros == []


def test_venue_node_tolerates_non_list_venues(mock_llm, run_venue):
    """A malformed top-level shape must degrade, not raise."""
    mock_llm.return_value = {"venues": "not-a-list"}

    options = run_venue()["venue_options"]

    assert len(options) == 3
    assert all(rec.pros == [] and rec.cons == [] for rec in options)


def test_venue_node_llm_error_uses_template_fallback(mock_llm, run_venue):
    """LLMError still produces template pros/cons for every venue."""
    mock_llm.side_effect = LLMError("Ollama unreachable")

    options = run_venue()["venue_options"]

    assert len(options) == 3
    assert all(rec.pros for rec in options)
    assert all(rec.cons for rec in options)


def test_venue_node_passes_schema_validator(mock_llm, run_venue):
    """The venue agent asks the LLM client to validate the response shape."""
    mock_llm.return_value = {"venues": []}

    run_venue()

    assert mock_llm.call_args.kwargs["validator"] is venue_agent._venue_response_problems


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (26, 26),
        ("26", 26),
        (" 26 ", 26),
        (26.0, 26),
        (True, None),
        ("abc", None),
        ("--5", None),
        (None, None),
        ([], None),
    ],
)
def test_coerce_venue_id(value, expected):
    assert _coerce_venue_id(value) == expected


def test_index_narratives_drops_unknown_duplicate_and_malformed():
    raw = {
        "venues": [
            {"venue_id": 1, "pros": ["ok"], "cons": ["c"], "weather_advisory": "a"},
            {"venue_id": 2, "pros": "wrong-type", "cons": None},
            {"venue_id": 3, "pros": ["unknown"], "cons": []},
            {"venue_id": 1, "pros": ["duplicate"], "cons": []},
            "not-an-object",
            42,
        ]
    }

    by_id, skipped = _index_narratives(raw, {1, 2})

    assert sorted(by_id) == [1, 2]
    assert by_id[1]["pros"] == ["ok"]
    assert by_id[2]["pros"] == []
    assert by_id[2]["weather_advisory"] == ""
    assert len(skipped) == 4


def test_index_narratives_handles_non_dict_response():
    by_id, skipped = _index_narratives("not json", {1})

    assert by_id == {}
    assert skipped == ["response is not a JSON object"]
