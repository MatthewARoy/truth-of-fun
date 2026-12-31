"""Integration checks for city presets and radius search.

Needs a real Postgres+PostGIS (the filter is a ``ST_DWithin`` query), so it
skips automatically when the database is unreachable — same pattern as
``test_health_db.py``. Backend CI provides a PostGIS service container.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app.api import discovery
from app.core.config import get_settings
from app.main import app
from app.models.event import Event
from app.services.concierge import parse_intent_prompt

SF_LAT, SF_LNG = 37.7749, -122.4194


def _database_reachable() -> bool:
    engine = create_engine(
        get_settings().database_url, connect_args={"connect_timeout": 2}
    )
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
    finally:
        engine.dispose()


pytestmark = pytest.mark.skipif(
    not _database_reachable(),
    reason=(
        "Postgres is not reachable at DATABASE_URL — "
        "start it with `make db-up` to run this integration test"
    ),
)


@pytest.fixture
def seeded_events():
    """Two events on SF's centroid: one exact, one an unresolved-venue guess."""
    engine = create_engine(get_settings().database_url)
    start_at = datetime.now(timezone.utc) + timedelta(days=3)
    rows = [
        ("geo-confidence-exact", 1.0),
        ("geo-confidence-guess", 0.3),
    ]
    with engine.begin() as connection:
        for title, confidence in rows:
            connection.execute(
                text(
                    "INSERT INTO events (title, start_at, source_name, source_tier,"
                    " location, categories, tags, status, attendee_count,"
                    " location_confidence, is_free, created_at, updated_at)"
                    " VALUES (:title, :start_at, 'test', 2,"
                    " ST_SetSRID(ST_MakePoint(:lng, :lat), 4326), '[]', '[]',"
                    " 'scheduled', 0, :confidence, false, now(), now())"
                ),
                {
                    "title": title,
                    "start_at": start_at,
                    "lat": SF_LAT,
                    "lng": SF_LNG,
                    "confidence": confidence,
                },
            )
    yield
    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM events WHERE source_name = 'test'")
        )
    engine.dispose()


def _titles(response) -> set[str]:
    return {event["title"] for event in response.json()}


def test_radius_search_excludes_low_confidence_locations(seeded_events) -> None:
    """A 0.3-confidence point is a city-centroid guess, not a place to search on."""
    client = TestClient(app)
    response = client.get(
        "/events",
        params={
            "lat": SF_LAT,
            "lng": SF_LNG,
            "radius_miles": 5,
            "limit": 200,
        },
    )

    assert response.status_code == 200
    titles = _titles(response)
    assert "geo-confidence-exact" in titles
    assert "geo-confidence-guess" not in titles


def test_radius_search_can_opt_into_low_confidence_locations(seeded_events) -> None:
    """Callers that want the guesses can lower the threshold explicitly."""
    client = TestClient(app)
    response = client.get(
        "/events",
        params={
            "lat": SF_LAT,
            "lng": SF_LNG,
            "radius_miles": 5,
            "min_location_confidence": 0,
            "limit": 200,
        },
    )

    assert response.status_code == 200
    assert "geo-confidence-guess" in _titles(response)


@pytest.fixture
def city_weekend(isolated_events_session):
    session = isolated_events_session

    def show(title, point, *, address=None, confidence=0.9, start="2026-10-03T19:30:00-07:00"):
        event = Event(
            title=title, venue_name="SFJAZZ Center - SF Jazz" if title == "Hiromi" else None,
            raw_address=address, source_name="test", source_tier=2,
            location=f"POINT({point})", location_confidence=confidence,
            start_at=datetime.fromisoformat(start),
        )
        session.add(event)
        session.flush()
        return event.id

    ids = {
        "sat": show("Hiromi", "-122.4214 37.7762", address="201 Franklin Street"),
        "sun": show("Hiromi", "-122.4214 37.7762", address="201 Franklin Street",
                    start="2026-10-04T19:00:00-07:00"),
        "oakland": show(
            "San Francisco on tour", "-122.2711 37.8044", address="Club, San Francisco, CA",
        ),
        "sacramento": show("San Francisco orchestra", "-121.4944 38.5816"),
        "sj": show("Concert", "-121.8863 37.3382"),
        "unknown": show("San Francisco on tour", "-122.4194 37.7749", confidence=0.3),
        "city_only": show(
            "Open house", "-122.4194 37.7749", confidence=0.3,
            address="Hall, San Francisco, CA", start="2026-10-02T13:00:00-07:00",
        ),
        "south_sf": show("Workshop", "-122.4194 37.7749", confidence=0.3,
                         address="Hall, South San Francisco, CA"),
    }
    session.expire_all()
    return ids


def test_city_presets_use_location_before_display_text(city_weekend):
    weekend = city_weekend
    client = TestClient(app)

    def search(**filters):
        response = client.get("/events", params={
            "include_past": True, "start_at": "2026-10-02T00:00:00-07:00",
            "end_at": "2026-10-04T23:59:59-07:00", **filters,
        })
        assert response.status_code == 200
        assert int(response.headers["X-Total-Count"]) == len(response.json())
        return {event["id"]: event for event in response.json()}

    assert set(search()) == set(weekend.values())
    radius = dict(lat=37.7749, lng=-122.4194, radius_miles=35)
    shows = {weekend["sat"], weekend["sun"]}
    assert set(search(**radius)) == shows | {weekend["oakland"]}
    sf = search(location_preset="sf")
    assert set(sf) == shows | {weekend["city_only"]}
    assert sf[weekend["city_only"]]["location_confidence"] == 0.3
    assert set(search(location_preset="sf", **radius)) == shows
    assert set(search(location_preset="oakland")) == {weekend["oakland"]}
    assert set(search(location_preset="san_jose")) == {weekend["sj"]}


@pytest.mark.parametrize("city", ["SF", "San Francisco"])
@pytest.mark.parametrize(("day", "key"), [("Saturday", "sat"), ("Sunday", "sun")])
def test_concierge_uses_city_boundaries(city_weekend, monkeypatch, city, day, key):
    # Freeze the parser clock at the weekend reported in #45.
    async def parse(query):
        return parse_intent_prompt(query, now=datetime.fromisoformat("2026-10-02T09:00:00-07:00"))

    monkeypatch.setattr(discovery, "parse_intent_async", parse)
    response = TestClient(app).post(
        "/concierge/itinerary", json={"query": f"date night in {city} this {day}"},
    )
    assert response.status_code == 200
    assert response.json()["anchor_event_id"] == city_weekend[key]
