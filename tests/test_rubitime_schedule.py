from __future__ import annotations

from unittest.mock import Mock, call

import pytest

from app.config import Settings
from app.services.rubitime_schedule import (
    AVAILABLE_SLOT_COLOR_ID,
    AVAILABLE_SLOT_DESCRIPTION,
    AVAILABLE_SLOT_ID_PREFIX,
    AVAILABLE_SLOT_MARKER_KEY,
    AVAILABLE_SLOT_MARKER_VALUE,
    AVAILABLE_SLOT_STATUS,
    AVAILABLE_SLOT_SUMMARY,
    AVAILABLE_SLOT_TRANSPARENCY,
    RubitimeScheduleSyncService,
)


def _settings() -> Settings:
    return Settings(
        google_calendar_id="calendar@example.com",
        google_service_account_json="{}",
        google_event_color_id="5",
        google_include_attendees=False,
        rubitime_api_key="token",
        rubitime_branch_id=1,
        rubitime_cooperator_id=2,
        rubitime_service_id=3,
        rubitime_only_available=True,
        rubitime_service_duration_minutes=30,
        rubitime_sync_interval_seconds=300,
        event_timezone="Europe/Moscow",
        event_location="Москва, улица Мещерякова, 8, офис 5",
        log_level="INFO",
        app_host="0.0.0.0",
        app_port=8000,
    )


def test_parses_available_slots_from_rubitime_payload() -> None:
    service = RubitimeScheduleSyncService(_settings())
    payload = {
        "status": "ok",
        "message": "Success",
        "data": {
            "2024-04-19": {
                "11:00": {"available": False},
                "12:00": {"available": True},
                "13:00": {"available": True},
            }
        },
    }

    slots = service.parse_available_slots(payload)

    assert [slot.start.isoformat() for slot in slots] == [
        "2024-04-19T12:00:00+03:00",
        "2024-04-19T13:00:00+03:00",
    ]


def test_builds_google_event_for_available_slot() -> None:
    service = RubitimeScheduleSyncService(_settings())
    slot = service.parse_available_slots(
        {
            "status": "ok",
            "data": {"2024-04-19": {"12:00": {"available": True}}},
        }
    )[0]

    payload = service.build_event(slot)

    # Проверить формат ID (должен начинаться с available_)
    assert payload.event_id.startswith(AVAILABLE_SLOT_ID_PREFIX)
    assert payload.event_id == "available202404191200"
    
    assert payload.summary == AVAILABLE_SLOT_SUMMARY
    assert payload.description == AVAILABLE_SLOT_DESCRIPTION
    assert payload.color_id == AVAILABLE_SLOT_COLOR_ID
    assert payload.transparency == AVAILABLE_SLOT_TRANSPARENCY
    assert payload.status == AVAILABLE_SLOT_STATUS
    body = payload.to_calendar_body()
    assert body["transparency"] == AVAILABLE_SLOT_TRANSPARENCY
    assert body["status"] == AVAILABLE_SLOT_STATUS
    assert payload.start["dateTime"] == "2024-04-19T12:00:00+03:00"
    assert payload.end["dateTime"] == "2024-04-19T12:30:00+03:00"
    assert payload.extended_properties["private"][AVAILABLE_SLOT_MARKER_KEY] == AVAILABLE_SLOT_MARKER_VALUE


def test_hourly_availability_matches_four_hour_working_window() -> None:
    settings = _settings().model_copy(update={"rubitime_service_duration_minutes": 60})
    service = RubitimeScheduleSyncService(settings)
    slots = service.parse_available_slots(
        {
            "status": "ok",
            "data": {
                "2026-10-16": {
                    time: {"available": True}
                    for time in ("09:00", "10:00", "11:00", "12:00")
                }
            },
        }
    )
    assert len(slots) == 1
    event = service.build_event(slots[0]).to_calendar_body()
    assert event["start"]["dateTime"] == "2026-10-16T09:00:00+03:00"
    assert event["end"]["dateTime"] == "2026-10-16T13:00:00+03:00"


def test_hourly_availability_keeps_booked_hour_separate() -> None:
    settings = _settings().model_copy(update={"rubitime_service_duration_minutes": 60})
    slots = RubitimeScheduleSyncService(settings).parse_available_slots(
        {
            "status": "ok",
            "data": {
                "2026-10-16": {
                    "09:00": {"available": True},
                    "10:00": {"available": False},
                    "11:00": {"available": True},
                    "12:00": {"available": True},
                }
            },
        }
    )
    assert [(slot.start.hour, slot.end.hour) for slot in slots] == [(9, 10), (11, 13)]


def test_sync_uses_each_services_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUBITIME_SERVICE_DURATIONS", "101:90 102:60 103:30")
    durations = Settings.from_environ().rubitime_service_durations
    settings = _settings().model_copy(
        update={"rubitime_service_id": 0, "rubitime_service_durations": durations}
    )
    service = RubitimeScheduleSyncService(settings)
    starts_by_service = {
        101: ("19:30",),
        102: ("15:30", "19:30"),
        103: ("17:00", "19:30", "20:00"),
    }
    fetch_schedule = Mock(side_effect=lambda service_id: {
        "status": "ok",
        "data": {"2026-12-04": {
            start: {"available": True} for start in starts_by_service[service_id]
        }},
    })
    calendar = Mock()
    calendar.list_events.return_value = []
    sleep = Mock()
    monkeypatch.setattr(service, "fetch_schedule", fetch_schedule)
    monkeypatch.setattr("app.services.rubitime_schedule.CalendarService", Mock(return_value=calendar))
    monkeypatch.setattr("app.services.rubitime_schedule.sleep", sleep)

    result = service.sync_once()

    assert fetch_schedule.call_args_list == [call(101), call(102), call(103)]
    assert sleep.call_args_list == [call(5), call(5)]
    assert result["created_events"] == 3
    events = [args[1] for args, _ in calendar.insert_event.call_args_list]
    assert [(event.start["dateTime"], event.end["dateTime"]) for event in events] == [
        ("2026-12-04T15:30:00+03:00", "2026-12-04T16:30:00+03:00"),
        ("2026-12-04T17:00:00+03:00", "2026-12-04T17:30:00+03:00"),
        ("2026-12-04T19:30:00+03:00", "2026-12-04T21:00:00+03:00"),
    ]


def test_sync_preserves_calendar_when_one_service_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings().model_copy(update={"rubitime_service_durations": {101: 90, 102: 60}})
    service = RubitimeScheduleSyncService(settings)
    fetch_schedule = Mock(side_effect=[
        {"status": "ok", "data": {"2026-12-04": {"19:30": {"available": True}}}},
        {"status": "error", "message": "Unavailable"},
    ])
    calendar_factory = Mock()
    monkeypatch.setattr(service, "fetch_schedule", fetch_schedule)
    monkeypatch.setattr("app.services.rubitime_schedule.CalendarService", calendar_factory)
    monkeypatch.setattr("app.services.rubitime_schedule.sleep", Mock())

    with pytest.raises(ValueError, match="Unavailable"):
        service.sync_once()

    calendar_factory.assert_not_called()


def test_groups_consecutive_thirty_minute_slots_into_windows() -> None:
    service = RubitimeScheduleSyncService(_settings())
    payload = {
        "status": "ok",
        "data": {
            "2026-09-19": {
                "11:00": {"available": True},
                "11:30": {"available": True},
                "12:00": {"available": True},
                "12:30": {"available": True},
                "13:00": {"available": True},
                "13:30": {"available": True},
                "14:00": {"available": True},
                "16:00": {"available": True},
                "16:30": {"available": True},
            },
            "2026-09-20": {
                "13:00": {"available": True},
                "13:30": {"available": True},
                "14:00": {"available": True},
                "14:30": {"available": True},
                "15:00": {"available": True},
                "15:30": {"available": True},
            },
        },
    }

    slots = service.parse_available_slots(payload)

    assert [(slot.start.isoformat(), slot.end.isoformat()) for slot in slots] == [
        ("2026-09-19T11:00:00+03:00", "2026-09-19T14:30:00+03:00"),
        ("2026-09-19T16:00:00+03:00", "2026-09-19T17:00:00+03:00"),
        ("2026-09-20T13:00:00+03:00", "2026-09-20T16:00:00+03:00"),
    ]


def test_reconcile_does_not_write_unchanged_slots() -> None:
    service = RubitimeScheduleSyncService(_settings())
    slot = service.parse_available_slots(
        {"status": "ok", "data": {"2024-04-19": {"12:00": {"available": True}}}}
    )[0]
    existing = service.build_event(slot).to_calendar_body()
    existing["id"] = "available202404191200"

    class FakeCalendar:
        def __init__(self) -> None:
            self.deleted: list[str] = []
            self.inserted: list[str] = []
            self.updated: list[str] = []

        def list_events(self, **_: object) -> list[dict[str, object]]:
            return [existing]

        def insert_event(self, event_id: str, _: object) -> dict[str, object]:
            self.inserted.append(event_id)
            return {"id": event_id}

        def update_event(self, event_id: str, _: object) -> dict[str, object]:
            self.updated.append(event_id)
            return {"id": event_id}

        def delete_event(self, event_id: str) -> dict[str, object]:
            self.deleted.append(event_id)
            return {"google_event_id": event_id, "outcome": "deleted"}

    calendar = FakeCalendar()
    result = service.reconcile_slot_events(calendar, [slot])  # type: ignore[arg-type]

    assert result == {
        "created_events": 0,
        "updated_events": 0,
        "unchanged_events": 1,
        "deleted_events": 0,
        "failed_events": 0,
    }
    assert calendar.inserted == []
    assert calendar.updated == []
    assert calendar.deleted == []


def test_reconcile_creates_updates_and_deletes_only_diff() -> None:
    service = RubitimeScheduleSyncService(_settings())
    slots = service.parse_available_slots(
        {
            "status": "ok",
            "data": {
                "2024-04-19": {
                    "12:00": {"available": True},
                    "13:00": {"available": True},
                }
            },
        }
    )

    changed = service.build_event(slots[0]).to_calendar_body()
    changed["id"] = "available202404191200"
    changed["location"] = "Old location"
    stale = service.build_event(slots[0]).to_calendar_body()
    stale["id"] = "available202404181200"

    class FakeCalendar:
        def __init__(self) -> None:
            self.deleted: list[str] = []
            self.inserted: list[str] = []
            self.updated: list[str] = []
            self.list_kwargs: dict[str, object] = {}

        def list_events(self, **kwargs: object) -> list[dict[str, object]]:
            self.list_kwargs = kwargs
            return [changed, stale]

        def insert_event(self, event_id: str, _: object) -> dict[str, object]:
            self.inserted.append(event_id)
            return {"id": event_id}

        def update_event(self, event_id: str, _: object) -> dict[str, object]:
            self.updated.append(event_id)
            return {"id": event_id}

        def delete_event(self, event_id: str) -> dict[str, object]:
            self.deleted.append(event_id)
            return {"google_event_id": event_id, "outcome": "deleted"}

    calendar = FakeCalendar()
    result = service.reconcile_slot_events(calendar, slots)  # type: ignore[arg-type]

    assert result == {
        "created_events": 1,
        "updated_events": 1,
        "unchanged_events": 0,
        "deleted_events": 1,
        "failed_events": 0,
    }
    assert calendar.inserted == ["available202404191300"]
    assert calendar.updated == ["available202404191200"]
    assert calendar.deleted == ["available202404181200"]
    assert calendar.list_kwargs["private_extended_property"] == (
        "rubitime_source=rubitime_schedule"
    )
