"""A button per routine: mark it done from a device page or a dashboard.

Pressing one is ticking the routine off in the panel — it is logged as done
today and its supplies come off the shelf — so it goes through the same
function, and Undo in the panel takes it back.
"""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import schedule
from .const import DOMAIN
from .entity import ElmerRoutineEntity, async_follow
from .store import ElmerStore


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    store: ElmerStore = hass.data[DOMAIN][entry.entry_id]
    async_follow(
        store,
        entry,
        lambda: (t.get("id") for t in store.data["tasks"]),
        lambda ids: async_add_entities(ElmerDoneButton(store, entry, i) for i in ids),
    )


class ElmerDoneButton(ElmerRoutineEntity, ButtonEntity):
    """Marks one routine done, today."""

    _attr_icon = "mdi:check-circle-outline"

    def __init__(self, store: ElmerStore, entry: ConfigEntry, task_id: str) -> None:
        super().__init__(store, entry, task_id)
        self._attr_unique_id = f"{entry.entry_id}_{task_id}_done"

    @property
    def available(self) -> bool:
        """Not once a one-time routine is done: there is nothing left to do."""
        task = self._task
        return task is not None and not schedule.finished(task)

    async def async_press(self) -> None:
        task = self._task
        if not task:
            raise ServiceValidationError("That routine is no longer in Elmer")
        # No routine comes round twice in a day, so a second press is a double
        # tap, or somebody else in the house who had not seen the first. Taking
        # the supplies off the shelf again would be wrong both times.
        if task.get("lastDone") == schedule.today():
            raise ServiceValidationError(
                f"{task.get('name') or 'This routine'} is already marked done today"
            )
        await self._store.async_complete(self._task_id)
