"""Tests for the order in which the Colota webhook applies fixes."""

from http import HTTPStatus

import pytest
from homeassistant.const import CONF_WEBHOOK_ID
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache,
)

from custom_components.colota.const import DOMAIN

WEBHOOK_ID = "colota-test"
TRACKER = "device_tracker.phone"
BATTERY = "sensor.phone_battery"
CHARGING = "binary_sensor.phone_charging"

# Two places away from the test home zone
CITY = (52.5200, 13.4050)
ZONE = (52.4000, 13.2000)


def _fix(position: tuple[float, float], **fields) -> dict:
    """Return a payload with Colota's default field names."""
    return {"tid": "phone", "lat": position[0], "lon": position[1], "acc": 10, **fields}


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    """Add a Colota config entry without setting it up."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_WEBHOOK_ID: WEBHOOK_ID})
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def post(hass: HomeAssistant, hass_client_no_auth, entry: MockConfigEntry):
    """Set up the entry and return a function that posts one fix to its webhook."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = await hass_client_no_auth()

    async def _post(payload: dict) -> int:
        resp = await client.post(f"/api/webhook/{WEBHOOK_ID}", json=payload)
        await hass.async_block_till_done()
        return resp.status

    return _post


def _position(hass: HomeAssistant) -> tuple[float, float]:
    state = hass.states.get(TRACKER)
    return (state.attributes["latitude"], state.attributes["longitude"])


async def test_older_fix_does_not_move_entities_back(hass: HomeAssistant, post) -> None:
    """A fix that arrives after a newer one must not undo it (issue #27).

    Colota sends queued fixes concurrently, so an older fix can arrive last. Applying it
    pulled the tracker back into the zone the phone had just left, and the battery and
    charging sensors fed from the same fix went back with it.
    """
    now = int(dt_util.utcnow().timestamp())
    await post(_fix(CITY, tst=now, batt=40, bs=1))

    status = await post(_fix(ZONE, tst=now - 60, batt=80, bs=2))

    # Any other status makes Colota send the skipped fix again on every sync
    assert status == HTTPStatus.OK
    assert _position(hass) == CITY
    assert hass.states.get(BATTERY).state == "40"
    assert hass.states.get(CHARGING).state == "off"


async def test_newer_fix_is_applied(hass: HomeAssistant, post) -> None:
    """The guard skips only older fixes, so normal tracking keeps moving the tracker."""
    now = int(dt_util.utcnow().timestamp())
    await post(_fix(ZONE, tst=now - 60))

    await post(_fix(CITY, tst=now))

    assert _position(hass) == CITY


async def test_fix_without_timestamp_is_applied(hass: HomeAssistant, post) -> None:
    """A fix without tst can't be ordered, and dropping it would lose valid updates."""
    now = int(dt_util.utcnow().timestamp())
    await post(_fix(ZONE, tst=now))

    await post(_fix(CITY))

    assert _position(hass) == CITY


async def test_fix_from_wrong_clock_does_not_block_later_fixes(
    hass: HomeAssistant, post
) -> None:
    """One fix dated a day ahead must not freeze the tracker until that day comes."""
    now = int(dt_util.utcnow().timestamp())
    await post(_fix(ZONE, tst=now + 86400))

    await post(_fix(CITY, tst=now))

    assert _position(hass) == CITY


async def test_restored_fix_time_skips_older_fix_after_restart(
    hass: HomeAssistant, hass_client_no_auth, entry: MockConfigEntry
) -> None:
    """After a restart, a backlog still on its way must not pull the tracker back either."""
    now = int(dt_util.utcnow().timestamp())
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "phone")}, name="phone"
    )
    mock_restore_cache(
        hass,
        [
            State(
                TRACKER,
                "not_home",
                {"latitude": CITY[0], "longitude": CITY[1], "gps_accuracy": 10, "timestamp": now},
            )
        ],
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = await hass_client_no_auth()

    await client.post(f"/api/webhook/{WEBHOOK_ID}", json=_fix(ZONE, tst=now - 60))
    await hass.async_block_till_done()

    assert _position(hass) == CITY
