"""The court clock: a moveable offset shared through the state directory."""

from datetime import UTC, datetime, timedelta

import pytest

from governed_case_agents.core.clock import CourtClock


def test_the_offset_is_shared_through_the_file_and_only_grows(tmp_path):
    clock = CourtClock(tmp_path / "clock.json")
    assert clock.offset == timedelta(0)
    clock.advance(timedelta(days=31))
    assert CourtClock(tmp_path / "clock.json").offset == timedelta(days=31)
    assert clock.now() - datetime.now(UTC) > timedelta(days=30)
    with pytest.raises(ValueError):
        clock.advance(timedelta(days=-1))


def test_advance_to_never_moves_the_clock_back(tmp_path):
    clock = CourtClock(tmp_path / "clock.json")
    target = datetime.now(UTC) + timedelta(days=10)
    assert clock.advance_to(target) >= target
    clock.advance_to(target - timedelta(days=5))
    assert clock.offset >= timedelta(days=9)


def test_a_damaged_file_reads_as_no_offset(tmp_path):
    (tmp_path / "clock.json").write_text("not json", encoding="utf-8")
    assert CourtClock(tmp_path / "clock.json").offset == timedelta(0)
