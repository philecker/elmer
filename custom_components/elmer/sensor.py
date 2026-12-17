"""Sensors, so the rest of Home Assistant can act on this.

The panel is the place to read and edit. Entities exist for the other half:
automations, dashboards, and voice. A handful of summary sensors cover the
house, and each routine gets one sensor whose state is the number of days until
it is due — negative when overdue — grouped under a device per piece of
equipment so the furnace's routines sit together. Each of those devices also
says when it was last serviced and when it is next due, as dates.

Days-until is the state rather than the due date because it is what a condition
wants to compare: ``below: 0`` is overdue and ``below: 7`` is next week, with no
template needed. The date is an attribute for display.

Routines added in the panel appear as entities without a restart. A deleted one
goes unavailable rather than vanishing, because an entity that disappears takes
any automation referring to it down silently; this way the automation shows a
clearly unavailable entity instead. Removing it for good is a job for the entity
registry, which is where people expect to do that.
"""

from __future__ import annotations

from datetime import date

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import schedule
from .const import CATEGORIES, DOMAIN
from .entity import (
    ElmerEntity,
    ElmerRoutineEntity,
    async_follow,
    equipment_device_info,
)
from .store import ElmerStore, is_animal

STATUS_ICON = {
    "overdue": "mdi:alert-circle",
    "due": "mdi:clock-alert-outline",
    "new": "mdi:help-circle-outline",
    "done": "mdi:check-all",
    "ok": "mdi:check-circle-outline",
    "paused": "mdi:pause-circle-outline",
}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    store: ElmerStore = hass.data[DOMAIN][entry.entry_id]

    async_add_entities(
        [
            ElmerCountSensor(store, entry, "overdue", "Overdue", "mdi:alert-circle"),
            ElmerCountSensor(store, entry, "due", "Due soon", "mdi:clock-alert-outline"),
            # The third number a dashboard card wants, and the only one of the
            # three that was not already published. Counts routines that are
            # neither late nor nearly due; paused and never-done ones are in
            # neither, so the three do not add up to every routine on purpose.
            ElmerCountSensor(store, entry, "ok", "On track", "mdi:check-circle-outline"),
            ElmerCountSensor(store, entry, "lowStock", "Parts to reorder", "mdi:package-variant"),
            ElmerCountSensor(store, entry, "partsShort", "Parts short", "mdi:cart-alert"),
            ElmerNextDueSensor(store, entry),
        ]
    )

    async_follow(
        store,
        entry,
        lambda: (t.get("id") for t in store.data["tasks"]),
        lambda ids: async_add_entities(ElmerRoutineSensor(store, entry, i) for i in ids),
    )

    def with_routines() -> set[str]:
        """Equipment and animals that have a device page, which takes a routine."""
        return {
            t["equipmentId"]
            for t in store.data["tasks"]
            if t.get("equipmentId") and store.equipment(t["equipmentId"])
        }

    async_follow(
        store,
        entry,
        with_routines,
        lambda ids: async_add_entities(
            cls(store, entry, i)
            for i in ids
            for cls in (ElmerLastServicedSensor, ElmerEquipmentNextDueSensor)
        ),
    )


class ElmerCountSensor(ElmerEntity, SensorEntity):
    """How many things are in a given state."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "items"

    def __init__(self, store, entry, key: str, name: str, icon: str) -> None:
        super().__init__(store, entry)
        self._key = key
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = f"{entry.entry_id}_{key}"

    @property
    def native_value(self) -> int:
        return self._store.counts().get(self._key, 0)

    @property
    def extra_state_attributes(self) -> dict:
        """The names behind the number, so a notification can say what is wrong."""
        if self._key == "lowStock":
            items = [
                {
                    "name": s.get("name"),
                    "quantity": s.get("quantity"),
                    "reorderAt": s.get("reorderAt"),
                    "status": schedule.stock_status(s),
                }
                for s in self._store.data["supplies"]
                if schedule.stock_status(s) != "ok"
            ]
            return {"parts": items, "names": [i["name"] for i in items]}

        if self._key == "partsShort":
            items = self._store.parts_short()
            return {
                "parts": items,
                # Ready to drop into a notification without a template:
                # "2 × 20x25x1 MERV 11".
                "names": [f"{i['short']} × {i['name']}" for i in items],
            }

        rows = [r for r in self._store.rows() if r["state"]["status"] == self._key]
        items = [
            {
                "name": r["task"].get("name"),
                "equipment": (r["equipment"] or {}).get("name"),
                "due": r["state"]["due"],
                "days_left": r["state"]["daysLeft"],
            }
            for r in rows
        ]
        return {
            "routines": items,
            "names": [
                f"{i['equipment']}: {i['name']}" if i["equipment"] else i["name"] for i in items
            ],
        }


class ElmerNextDueSensor(ElmerEntity, SensorEntity):
    """The soonest thing that isn't already overdue — one glanceable number."""

    _attr_name = "Next due"
    _attr_icon = "mdi:calendar-clock"
    _attr_native_unit_of_measurement = "d"

    def __init__(self, store, entry) -> None:
        super().__init__(store, entry)
        self._attr_unique_id = f"{entry.entry_id}_next_due"

    def _next(self) -> dict | None:
        upcoming = [
            r
            for r in self._store.rows()
            if r["state"]["daysLeft"] is not None and r["state"]["daysLeft"] >= 0
        ]
        upcoming.sort(key=lambda r: r["state"]["daysLeft"])
        return upcoming[0] if upcoming else None

    @property
    def native_value(self) -> int | None:
        row = self._next()
        return row["state"]["daysLeft"] if row else None

    @property
    def extra_state_attributes(self) -> dict:
        row = self._next()
        if not row:
            return {}
        return {
            "routine": row["task"].get("name"),
            "equipment": (row["equipment"] or {}).get("name"),
            "due": row["state"]["due"],
        }


class ElmerEquipmentSensor(ElmerEntity, SensorEntity):
    """A date about one piece of equipment or one animal as a whole.

    A date rather than a timestamp, because a day is what Elmer records. A
    timestamp would need a time of day made up for it, and Home Assistant would
    then report that made-up time as "15 hours ago".
    """

    _attr_device_class = SensorDeviceClass.DATE

    def __init__(self, store: ElmerStore, entry: ConfigEntry, equipment_id: str) -> None:
        super().__init__(store, entry)
        self._equipment_id = equipment_id

    @property
    def _record(self) -> dict | None:
        return self._store.equipment(self._equipment_id)

    @property
    def available(self) -> bool:
        return self._record is not None

    @property
    def device_info(self) -> DeviceInfo:
        return equipment_device_info(self._store, self._entry, self._record)


class ElmerLastServicedSensor(ElmerEquipmentSensor):
    """The last day anything was done to it.

    Routines marked done and Service Log or Care Log entries alike: a repair is
    a service whether or not it was on a schedule.
    """

    _attr_icon = "mdi:calendar-check"

    def __init__(self, store: ElmerStore, entry: ConfigEntry, equipment_id: str) -> None:
        super().__init__(store, entry, equipment_id)
        self._attr_unique_id = f"{entry.entry_id}_{equipment_id}_last_serviced"
        # Nobody services a dog.
        self._attr_name = "Last care" if is_animal(self._record) else "Last serviced"

    @property
    def native_value(self) -> date | None:
        latest = self._store.last_service(self._equipment_id)
        return schedule.parse_day(latest["doneOn"]) if latest else None

    @property
    def extra_state_attributes(self) -> dict:
        latest = self._store.last_service(self._equipment_id)
        if not latest:
            return {}
        return {"what": latest["what"], "done_by": latest["by"]}


class ElmerEquipmentNextDueSensor(ElmerEquipmentSensor):
    """The day its most pressing routine is due, in the past if that one is late."""

    _attr_name = "Next due"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, store: ElmerStore, entry: ConfigEntry, equipment_id: str) -> None:
        super().__init__(store, entry, equipment_id)
        self._attr_unique_id = f"{entry.entry_id}_{equipment_id}_next_due"

    def _next(self) -> dict | None:
        # Paused routines and finished ones have no days left, and are not due.
        rows = [
            r
            for r in self._store.rows()
            if r["task"].get("equipmentId") == self._equipment_id
            and r["state"]["daysLeft"] is not None
        ]
        return min(rows, key=lambda r: r["state"]["daysLeft"], default=None)

    @property
    def native_value(self) -> date | None:
        row = self._next()
        return schedule.parse_day(row["state"]["due"]) if row else None

    @property
    def extra_state_attributes(self) -> dict:
        row = self._next()
        if not row:
            return {}
        return {
            "routine": row["task"].get("name"),
            "status": row["state"]["status"],
            "days_left": row["state"]["daysLeft"],
        }


class ElmerRoutineSensor(ElmerRoutineEntity, SensorEntity):
    """Days until this routine is due. Negative means overdue."""

    _attr_native_unit_of_measurement = "d"

    def __init__(self, store: ElmerStore, entry: ConfigEntry, task_id: str) -> None:
        super().__init__(store, entry, task_id)
        self._attr_unique_id = f"{entry.entry_id}_{task_id}"

    @property
    def native_value(self) -> int | None:
        task = self._task
        if not task:
            return None
        return schedule.task_state(task, self._store.due_soon_days)["daysLeft"]

    @property
    def icon(self) -> str:
        task = self._task
        if not task:
            return "mdi:help-circle-outline"
        state = schedule.task_state(task, self._store.due_soon_days)
        return STATUS_ICON.get(state["status"], "mdi:wrench-outline")

    @property
    def extra_state_attributes(self) -> dict:
        task = self._task
        if not task:
            return {}
        state = schedule.task_state(task, self._store.due_soon_days)
        eq = self._store.equipment(task.get("equipmentId")) or {}
        months = task.get("months") or []
        return {
            "status": state["status"],
            "paused": bool(task.get("paused")),
            # Present whether or not it is asleep, so an automation can ask
            # when it wakes without having to notice the status first.
            "snoozed_until": task.get("snoozedUntil") or None,
            "due": state["due"],
            "last_done": task.get("lastDone"),
            # A seasonal routine still has an interval stored, so that
            # switching back does not lose it, but it is not what makes the
            # routine due — so it is not reported as though it were. The two
            # attributes are never both set, and `seasonal` says which.
            "seasonal": bool(months),
            "months": list(months) or None,
            "interval": (
                None if months else f"{task.get('intervalCount')} {task.get('intervalUnit')}"
            ),
            "progress": round(state["progress"], 3),
            "equipment": eq.get("name"),
            "location": eq.get("location"),
            "category": CATEGORIES.get(eq.get("category")),
            "part_number": eq.get("partNumber") or None,
            "routine_id": self._task_id,
        }
