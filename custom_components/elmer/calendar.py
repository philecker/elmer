"""One calendar: what is due, and what has been done.

Two kinds of event on it. A routine still to do sits on the day it is due — on
today for as long as it is late, so it stays in front of you rather than
scrolling off into last week. Anything done sits on the day it was done, with
a check mark in front of its name. Home Assistant draws days gone by at half
strength, which is what makes most of the second kind look finished.

Read-only on purpose. Dragging a routine to Thursday could mean snooze it,
change its schedule, or correct when it was last done, and nothing in the drag
says which.

Nothing is kept here. Every event is worked out from the store when Home
Assistant asks, so there is no second copy to fall out of step.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import schedule
from .const import DOMAIN
from .entity import ElmerEntity
from .store import ElmerStore

# In front of the name of anything done. Empty it and the mark is gone.
COMPLETED_MARK = "✓ "

# How far ahead to work out routines that come round on known dates. Nobody
# scrolls further, and a request for the year 9999 should not be obliged.
_HORIZON = timedelta(days=366 * 5)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([ElmerCalendar(hass.data[DOMAIN][entry.entry_id], entry)])


def _day(value: date) -> str:
    """Mar 14, 2027"""
    return f"{value:%b} {value.day}, {value.year}"


def _days(n: int) -> str:
    return f"{n} day{'' if n == 1 else 's'}"


def _lines(*parts: str | None) -> str | None:
    return "\n".join(p for p in parts if p) or None


def _cost(value: object) -> str:
    """A cost as it was typed, or nothing for nothing. The panel's costText."""
    text = str(value or "").strip()
    digits = "".join(c for c in text if c.isdigit() or c in ".-")
    try:
        return "" if float(digits) == 0 else text
    except ValueError:
        return text


class ElmerCalendar(ElmerEntity, CalendarEntity):
    """Everything with a day to it."""

    # Named for its device, which is Elmer: calendar.elmer.
    _attr_name = None
    _attr_icon = "mdi:calendar-check"

    def __init__(self, store: ElmerStore, entry: ConfigEntry) -> None:
        super().__init__(store, entry)
        self._attr_unique_id = f"{entry.entry_id}_calendar"

    @property
    def event(self) -> CalendarEvent | None:
        """The next thing to do, which is what makes the calendar on or off.

        Only what is still to do. The calendar is on when something is due or
        late today, and having already done something today is not that.
        """
        rows = [r for r in self._store.rows() if r["state"]["daysLeft"] is not None]
        if not rows:
            return None
        row = min(rows, key=lambda r: r["state"]["daysLeft"])
        return self._due_event(
            row, max(row["state"]["due"], schedule.today()), first=True
        )

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        first = dt_util.as_local(start_date).date()
        # The end is not included, so a range ending at midnight stops the day before.
        last = dt_util.as_local(end_date - timedelta(microseconds=1)).date()
        events = self._due(first, last)
        if self._store.data["settings"].get("calendarCompleted", True):
            events += self._completed(first, last)
        return sorted(events, key=lambda e: e.start)

    # -- still to do ---------------------------------------------------------

    def _due(self, first: date, last: date) -> list[CalendarEvent]:
        until = min(last, dt_util.now().date() + _HORIZON)
        out = []
        for row in self._store.rows():
            days = schedule.due_days(row["task"], row["state"], schedule.to_day(until))
            for i, day in enumerate(days):
                if day >= schedule.to_day(first):
                    out.append(self._due_event(row, day, first=i == 0))
        return out

    def _due_event(self, row: dict, day: str, *, first: bool) -> CalendarEvent:
        task, state = row["task"], row["state"]
        return self._event(
            day,
            self._title(task.get("name"), (row["equipment"] or {}).get("name")),
            _lines(
                (row["equipment"] or {}).get("name"),
                # Only the next one counts down. "In 4 days" under next year's
                # would be wrong, and it needs nothing said about it.
                self._when(state) if first else None,
                self._needs(task) if first else None,
            ),
            uid=f"{task['id']}_{day}",
        )

    def _when(self, state: dict) -> str:
        left = state["daysLeft"]
        if left < 0:
            was = schedule.parse_day(state["due"])
            return f"{_days(-left)} overdue. It was due {_day(was)}."
        text = "Due today" if left == 0 else f"Due in {_days(left)}"
        return f"Snoozed. {text}" if state.get("snoozedUntil") else text

    def _needs(self, task: dict) -> str | None:
        """What it uses, and how many of each are on the shelf."""
        parts = []
        for used in task.get("partsUsed") or []:
            supply = self._store.supply(used.get("supplyId"))
            if supply:
                parts.append(
                    f"{used.get('quantity') or 1} × {supply.get('name')}"
                    f" ({supply.get('quantity') or 0} on hand)"
                )
        return f"Needs {', '.join(parts)}" if parts else None

    # -- done ----------------------------------------------------------------

    def _completed(self, first: date, last: date) -> list[CalendarEvent]:
        out = []
        show_cost = self._store.data["settings"].get("showHistoryCost", True)
        for entry in self._store.data["log"]:
            done = schedule.parse_day(entry.get("doneOn"))
            if done is None or not first <= done <= last:
                continue
            # The live name while there is one, so a rename reads through, and
            # the one it was logged under once the thing itself is gone.
            owner = (self._store.equipment(entry.get("equipmentId")) or {}).get("name")
            owner = owner or entry.get("equipmentName")
            cost = _cost(entry.get("cost")) if show_cost else ""
            out.append(
                self._event(
                    schedule.to_day(done),
                    COMPLETED_MARK + self._title(entry.get("taskName"), owner),
                    _lines(
                        owner,
                        f"Done by {entry['by']}" if entry.get("by") else None,
                        f"Cost {cost}" if cost else None,
                        self._took(entry),
                        entry.get("notes"),
                    ),
                    uid=str(entry.get("id")),
                )
            )
        return out

    def _took(self, entry: dict) -> str | None:
        parts = []
        for used in entry.get("usedParts") or []:
            supply = self._store.supply(used.get("supplyId"))
            if supply:
                parts.append(f"{used.get('quantity') or 1} × {supply.get('name')}")
        return f"Used {', '.join(parts)}" if parts else None

    # -- both ----------------------------------------------------------------

    def _title(self, name: str | None, owner: str | None) -> str:
        """The routine's name, with whose it is when the name alone won't do.

        "Replace Filter" is enough while there is one of them. With one on the
        furnace and another on the refrigerator it is written the way the
        elmer.complete action already asks for it: "Furnace: Replace Filter".
        """
        name = str(name or "").strip() or "Routine"
        same = sum(
            1
            for t in self._store.data["tasks"]
            if str(t.get("name") or "").strip().lower() == name.lower()
        )
        return f"{owner}: {name}" if owner and same > 1 else name

    @staticmethod
    def _event(day: str, summary: str, description: str | None, uid: str) -> CalendarEvent:
        start = schedule.parse_day(day)
        return CalendarEvent(
            start=start,
            end=start + timedelta(days=1),
            summary=summary,
            description=description,
            uid=uid,
        )
