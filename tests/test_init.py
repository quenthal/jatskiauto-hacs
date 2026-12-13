"""Setting up an entry and its sensor."""

from datetime import timedelta

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.jatskiauto.const import CONF_ROUTE_FILE, CONF_ROUTE_ID, CONF_STOP_INDEX, DOMAIN

from .fake_api import API, DATA_KEY, mock_api, mock_osrm

DATA = {CONF_API_KEY: DATA_KEY, CONF_ROUTE_FILE: "9001", CONF_ROUTE_ID: "99_100_1", "route_name": "REITTI 99_100_1 pe", CONF_STOP_INDEX: 1, "stop_name": "Keksitie 1"}


async def setup(hass):
    entry = MockConfigEntry(domain=DOMAIN, unique_id="99_100_1_1", data=DATA, title="Keksitie 1 (99_100_1)")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def test_setup_and_next_visit_sensor(hass, aioclient_mock, freezer):
    freezer.move_to("2027-06-04 17:30:00+03:00")
    mock_api(aioclient_mock)
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_next_visit")
    state = hass.states.get(entity_id)
    assert state.state == "2027-06-18T14:05:00+00:00"
    assert state.attributes["stop_name"] == "Keksitie 1"
    assert state.attributes["upcoming_visits"] == ["2027-06-18 17:05"]
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_setup_succeeds_when_api_down_and_recovers(hass, aioclient_mock, freezer):
    """A failing schedule fetch must not block setup; it is retried every 30 min in season."""
    freezer.move_to("2027-06-01 12:00:00+03:00")
    aioclient_mock.get(f"{API}/v1/public/route/search/", status=500)
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    next_visit = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_next_visit")
    status = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_status")
    assert hass.states.get(next_visit).state == "unavailable"
    assert hass.states.get(status).state == "unavailable"
    assert entry.runtime_data.route.update_interval == timedelta(minutes=30)

    aioclient_mock.clear_requests()
    mock_api(aioclient_mock)
    freezer.tick(timedelta(minutes=31))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(next_visit).state == "2027-06-04T14:05:00+00:00"
    assert hass.states.get(status).state == "scheduled"
    assert entry.runtime_data.route.update_interval == timedelta(hours=12)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_last_good_schedule_is_used_when_api_down(hass, aioclient_mock, freezer, hass_storage):
    freezer.move_to("2027-06-01 12:00:00+03:00")
    mock_api(aioclient_mock)
    entry = await setup(hass)
    freezer.tick(timedelta(seconds=10))
    async_fire_time_changed(hass)  # write the schedule cache
    await hass.async_block_till_done()
    assert hass_storage[f"jatskiauto.route.{entry.entry_id}"]["data"]["stops"]
    await hass.config_entries.async_unload(entry.entry_id)

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API}/v1/public/route/search/", status=500)
    aioclient_mock.get(f"{API}/v1/public/device/", status=500)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    next_visit = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_next_visit")
    state = hass.states.get(next_visit)
    assert state.state == "2027-06-04T14:05:00+00:00"
    assert state.attributes["schedule_update_ok"] is False
    status = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_status")
    assert hass.states.get(status).state == "scheduled"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_notice_after_a_day_of_failures_in_season(hass, aioclient_mock, freezer):
    from homeassistant.helpers import issue_registry as ir

    freezer.move_to("2027-06-01 12:00:00+03:00")
    aioclient_mock.get(f"{API}/v1/public/route/search/", status=500)
    entry = await setup(hass)
    issue_id = f"api_unavailable_{entry.entry_id}"
    for _ in range(50):  # 25 h in 30 min retries
        freezer.tick(timedelta(minutes=30))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    aioclient_mock.clear_requests()
    mock_api(aioclient_mock)
    freezer.tick(timedelta(minutes=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_winter_break_is_quiet(hass, aioclient_mock, freezer, caplog):
    """Nov-Feb the API answers with errors: no notice, rare retries, status 'off_season'."""
    from homeassistant.helpers import issue_registry as ir

    freezer.move_to("2026-12-05 12:00:00+02:00")
    aioclient_mock.get(f"{API}/v1/public/route/search/", status=500)
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.route.update_interval == timedelta(hours=6)
    for _ in range(12):  # 3 days
        freezer.tick(timedelta(hours=6))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"api_unavailable_{entry.entry_id}") is None
    calls = sum(1 for c in aioclient_mock.mock_calls if "/route/search/" in str(c[1]))
    assert calls <= 14
    status = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_status")
    assert hass.states.get(status).state == "off_season"
    # The closed API in winter is expected: nothing in the error log.
    assert "Error fetching jatskiauto" not in caplog.text
    await hass.config_entries.async_unload(entry.entry_id)


async def test_winter_keeps_last_schedule_without_errors(hass, aioclient_mock, freezer, caplog):
    """A schedule fetched in October stays visible all winter while the API answers 403."""
    freezer.move_to("2026-10-31 12:00:00+02:00")
    mock_api(aioclient_mock)
    entry = await setup(hass)
    next_visit = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_next_visit")
    assert hass.states.get(next_visit).state == "2027-06-04T14:05:00+00:00"
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API}/v1/public/route/search/", status=403, text="Forbidden (X)")
    aioclient_mock.get(f"{API}/v1/public/device/", status=403, text="Forbidden (X)")
    mock_osrm(aioclient_mock)
    freezer.move_to("2026-12-12 21:03:00+02:00")
    for _ in range(3):
        freezer.tick(timedelta(hours=12))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    state = hass.states.get(next_visit)
    assert state.state == "2027-06-04T14:05:00+00:00"
    assert state.attributes["schedule_update_ok"] is False
    assert "Error fetching jatskiauto" not in caplog.text
    await hass.config_entries.async_unload(entry.entry_id)


async def test_rejected_key_starts_reauth(hass, aioclient_mock):
    aioclient_mock.get(f"{API}/v1/public/route/search/", status=401)
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.LOADED  # entities wait; the key is asked again
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == ["reauth"]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_stop_order_change_is_followed(hass, aioclient_mock, freezer):
    """The season's stop list is reordered: the entry follows the stop by name."""
    freezer.move_to("2027-06-01 12:00:00+03:00")
    from .fake_api import STOPS_9001, mock_osrm

    reordered = {"features": [dict(f, properties={**f["properties"], "sequence_on_route": 3 - f["properties"]["sequence_on_route"]}) for f in STOPS_9001["features"]]}
    aioclient_mock.get(f"{API}/v1/public/route/search/", params={"routes": "9001"}, json=reordered)
    aioclient_mock.get(f"{API}/v1/public/device/", json={"features": []})
    mock_osrm(aioclient_mock)
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_STOP_INDEX] == 2  # "Keksitie 1" was index 1, is now index 2
    await hass.config_entries.async_unload(entry.entry_id)


async def test_missing_stop_raises_repair_issue(hass, aioclient_mock):
    from homeassistant.helpers import issue_registry as ir

    from .fake_api import mock_osrm

    aioclient_mock.get(f"{API}/v1/public/route/search/", params={"routes": "9001"}, json={"features": [
        {"geometry": {"coordinates": [25.0, 60.0]}, "properties": {"sequence_on_route": 0, "name_on_route": "Muu", "schedules": []}},
        {"geometry": {"coordinates": [25.01, 60.0]}, "properties": {"sequence_on_route": 1, "name_on_route": "Toinen", "schedules": []}},
    ]})
    aioclient_mock.get(f"{API}/v1/public/device/", json={"features": []})
    mock_osrm(aioclient_mock)
    entry = await setup(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"stop_missing_{entry.entry_id}") is not None
    status = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_status")
    assert hass.states.get(status).state == "no_visits"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_republished_route_file_is_found_by_route_id(hass, aioclient_mock):
    from .fake_api import ROUTES, STOPS_9001, mock_osrm

    aioclient_mock.get(f"{API}/v1/public/route/search/", params={"routes": "9001"}, json={"features": []})
    aioclient_mock.get(f"{API}/v1/public/route/search/", params={"routes": "9101"}, json=STOPS_9001)
    aioclient_mock.get(f"{API}/v1/public/route/", json=[{**ROUTES[0], "file": 9101}, *ROUTES[1:]])
    aioclient_mock.get(f"{API}/v1/public/device/", json={"features": []})
    mock_osrm(aioclient_mock)
    entry = await setup(hass)
    assert entry.data[CONF_ROUTE_FILE] == "9101"
    assert len(entry.runtime_data.route.data.stops) == 4
    await hass.config_entries.async_unload(entry.entry_id)


async def test_broken_cache_does_not_block_setup(hass, aioclient_mock, freezer, hass_storage):
    freezer.move_to("2027-06-01 12:00:00+03:00")
    entry = MockConfigEntry(domain=DOMAIN, unique_id="99_100_1_1", data=DATA, title="Keksitie 1 (99_100_1)")
    hass_storage[f"jatskiauto.route.{entry.entry_id}"] = {"version": 1, "minor_version": 1, "key": f"jatskiauto.route.{entry.entry_id}",
                                                         "data": {"stops": [{"bogus": 1}], "fetched_at": "nope"}}
    aioclient_mock.get(f"{API}/v1/public/route/search/", status=500)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    await hass.config_entries.async_unload(entry.entry_id)


async def test_empty_route_keeps_last_good_schedule(hass, aioclient_mock, freezer):
    freezer.move_to("2027-06-01 12:00:00+03:00")
    mock_api(aioclient_mock)
    entry = await setup(hass)
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API}/v1/public/route/search/", json={"features": []})
    aioclient_mock.get(f"{API}/v1/public/route/", json=[])
    aioclient_mock.get(f"{API}/v1/public/device/", json={"features": []})
    mock_osrm(aioclient_mock)
    freezer.tick(timedelta(hours=12, minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    route = entry.runtime_data.route
    assert route.last_update_success is False and len(route.data.stops) == 4
    assert route.update_interval == timedelta(minutes=30)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_outage_clock_survives_restart(hass, aioclient_mock, freezer):
    from homeassistant.helpers import issue_registry as ir

    freezer.move_to("2027-06-01 12:00:00+03:00")
    aioclient_mock.get(f"{API}/v1/public/route/search/", status=500)
    entry = await setup(hass)
    for _ in range(30):  # 15 h
        freezer.tick(timedelta(minutes=30))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    for _ in range(20):  # 10 h more: 25 h in total
        freezer.tick(timedelta(minutes=30))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"api_unavailable_{entry.entry_id}") is not None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_winter_break_clears_outage_notice_and_wakes_in_march(hass, aioclient_mock, freezer):
    from homeassistant.helpers import issue_registry as ir

    freezer.move_to("2026-10-30 12:00:00+02:00")
    aioclient_mock.get(f"{API}/v1/public/route/search/", status=500)
    entry = await setup(hass)
    issue_id = f"api_unavailable_{entry.entry_id}"
    for _ in range(52):  # 26 h: into November
        freezer.tick(timedelta(minutes=30))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    freezer.move_to("2026-11-02 12:00:00+02:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    for _ in range(2):
        freezer.tick(timedelta(hours=6))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    status = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_status")
    assert hass.states.get(status).state == "off_season"

    # March, the API still failing: the status no longer claims a winter break.
    freezer.move_to("2027-03-01 00:00:05+02:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(status).state == "unavailable"
    await hass.config_entries.async_unload(entry.entry_id)


def _cache(entry_id, data):
    return {"version": 1, "minor_version": 1, "key": f"jatskiauto.route.{entry_id}", "data": data}


async def test_naive_cached_timestamp_is_ignored(hass, aioclient_mock, freezer, hass_storage):
    from homeassistant.helpers import issue_registry as ir

    freezer.move_to("2027-06-01 12:00:00+03:00")
    entry = MockConfigEntry(domain=DOMAIN, unique_id="99_100_1_1", data=DATA, title="Keksitie 1 (99_100_1)")
    hass_storage[f"jatskiauto.route.{entry.entry_id}"] = _cache(entry.entry_id, {"failing_since": "2027-05-01T12:00:00"})
    aioclient_mock.get(f"{API}/v1/public/route/search/", status=500)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    # The naive clock was dropped: a fresh 24 h clock, no notice yet...
    issue_id = f"api_unavailable_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    for _ in range(50):  # ...and the notice works normally after 25 h.
        freezer.tick(timedelta(minutes=30))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_outage_clock_from_before_winter_starts_over(hass, aioclient_mock, freezer, hass_storage):
    """HA was off from an October outage to March: no instant notice in March."""
    from homeassistant.helpers import issue_registry as ir

    freezer.move_to("2027-03-02 12:00:00+02:00")
    entry = MockConfigEntry(domain=DOMAIN, unique_id="99_100_1_1", data=DATA, title="Keksitie 1 (99_100_1)")
    hass_storage[f"jatskiauto.route.{entry.entry_id}"] = _cache(entry.entry_id, {"failing_since": "2026-10-20T10:00:00+00:00"})
    aioclient_mock.get(f"{API}/v1/public/route/search/", status=500)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"api_unavailable_{entry.entry_id}") is None
    await hass.config_entries.async_unload(entry.entry_id)
