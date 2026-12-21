"""What every Elmer entity has in common: where it lives and when it repaints.

The devices are described here, once, because sensors, buttons and the calendar
all sit on them. Home Assistant merges what each entity says about its device,
so two descriptions that drifted apart would take turns being right.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from urllib.parse import quote

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, PANEL_TITLE, PANEL_URL
from .store import ElmerStore, is_animal

# Home Assistant used to link a device to its parent by identifier
# (``via_device``) and now wants the parent's registry id (``via_device_id``).
# The old way stops working in 2027.8, and the versions Elmer supports at the
# other end, back to 2025.7, refuse the new one as an unknown key. So ask the
# version that is running which it knows.
_VIA_DEVICE_ID = "via_device_id" in DeviceInfo.__annotations__


def panel_link(record_id: str | None = None) -> str:
    """A link into the panel, for a device page's **Visit** button.

    ``homeassistant://`` is Home Assistant's own scheme for "a page of mine",
    so it works at home, over Nabu Casa and in the apps without Elmer having
    to know the address any of them is using.
    """
    base = f"homeassistant://{PANEL_URL}"
    return f"{base}?record={quote(str(record_id), safe='')}" if record_id else base


@callback
def async_register_hub(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Make sure Elmer's own device exists, and return its registry id.

    Called before any entity is added, because the equipment devices name this
    one as their parent by id and an id has to exist to be named.
    """
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        name=PANEL_TITLE,
        manufacturer="Elmer",
        configuration_url=panel_link(),
    ).id


def hub_device_info(entry: ConfigEntry) -> DeviceInfo:
    """Elmer's own device, which holds whatever belongs to no equipment."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=PANEL_TITLE,
        manufacturer="Elmer",
        configuration_url=panel_link(),
    )


def equipment_device_info(store: ElmerStore, entry: ConfigEntry, eq: dict | None) -> DeviceInfo:
    """The device for a piece of equipment or an animal, or Elmer's own for neither.

    A routine with no equipment still needs a home, and the integration's own
    device is the sensible one — otherwise the entity is orphaned.

    An animal is a device of the same kind, with its breed where a machine has
    its model. Same identifier scheme either way, so a routine's entity never
    moves device because of what it belongs to.
    """
    if not eq:
        return hub_device_info(entry)
    animal = is_animal(eq)
    parent = (
        {"via_device_id": store.hub_device_id}
        if _VIA_DEVICE_ID
        else {"via_device": (DOMAIN, entry.entry_id)}
    )
    return DeviceInfo(
        identifiers={(DOMAIN, f"equipment_{eq['id']}")},
        name=eq.get("name") or ("Animal" if animal else "Equipment"),
        manufacturer=eq.get("brand") or "Elmer",
        model=(eq.get("breed") if animal else eq.get("model")) or None,
        serial_number=eq.get("serial") or None,
        suggested_area=eq.get("location") or None,
        configuration_url=panel_link(eq["id"]),
        **parent,
    )


@callback
def async_follow(
    store: ElmerStore,
    entry: ConfigEntry,
    ids: Callable[[], Iterable[str]],
    add: Callable[[list[str]], None],
) -> None:
    """Add entities for whatever ``ids`` names, now and as more turn up.

    Things made in the panel appear without a restart. Things deleted there go
    unavailable rather than vanishing, because an entity that disappears takes
    any automation referring to it down silently.
    """
    known: set[str] = set()

    @callback
    def sync() -> None:
        new = {i for i in ids() if i} - known
        if new:
            known.update(new)
            add(sorted(new))

    sync()
    entry.async_on_unload(store.add_listener(sync))


class ElmerEntity(Entity):
    """Shared plumbing: never polls, repaints when the store says so."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, store: ElmerStore, entry: ConfigEntry) -> None:
        self._store = store
        self._entry = entry

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._store.add_listener(self.async_write_ha_state))

    @property
    def device_info(self) -> DeviceInfo:
        return hub_device_info(self._entry)


class ElmerRoutineEntity(ElmerEntity):
    """Something that stands for one routine, on the device it belongs to."""

    def __init__(self, store: ElmerStore, entry: ConfigEntry, task_id: str) -> None:
        super().__init__(store, entry)
        self._task_id = task_id

    @property
    def _task(self) -> dict | None:
        return self._store.task(self._task_id)

    @property
    def available(self) -> bool:
        return self._task is not None

    @property
    def name(self) -> str | None:
        task = self._task
        return task.get("name") if task else None

    @property
    def device_info(self) -> DeviceInfo:
        eq = self._store.equipment((self._task or {}).get("equipmentId"))
        return equipment_device_info(self._store, self._entry, eq)
