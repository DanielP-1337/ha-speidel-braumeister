"""Several controllers sharing one Bridge, using only local HTTP test servers."""
import asyncio

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from test_bridge import DEVICE, DEVICE_HEADERS, make_bridge
from test_program_control import body
from test_recipe_upload import WEIZEN


KETTLE_A = "00000000000000AA"
KETTLE_B = "00000000000000BB"
THIRD = "00000000000000CC"


@pytest.fixture
async def fleet(bridge_module):
    cloud_ids = []
    cloud_replies = {}

    async def cloud_reply(request):
        device_id = (await request.read()).split(b";", 2)[1].decode().upper()
        cloud_ids.append(device_id)
        return web.Response(body=cloud_replies.get(device_id, bridge_module.LOCAL_ANSWER))

    cloud = web.Application()
    cloud.router.add_post("/braumeister/connect", cloud_reply)
    async with TestServer(cloud) as upstream:
        bridge, listener, api = await make_bridge(bridge_module, str(upstream.make_url("")),
            control_enabled=True, recipe_write_enabled=False, device_settings=[
                {"device_id": KETTLE_A.lower(), "recipe_write_enabled": True},
                {"device_id": KETTLE_B, "recipe_write_enabled": True, "manual_pump_enabled": True},
                {"device_id": THIRD, "forward_to_cloud": False, "allow_remote_heating": True},
            ])
        async with listener, api:
            async def post_form(payload):
                reply = await listener.post("/braumeister/connect", data=payload, headers=DEVICE_HEADERS)
                assert reply.status == 200
                return await reply.read()

            async def poll(device_id, state=101, count=2, flags="ph"):
                return await post_form(body(state, count=count, flags=flags).replace(DEVICE.encode(), device_id.encode()))

            try:
                yield bridge, api, poll, post_form, cloud_ids, cloud_replies
            finally:
                await bridge.close_session()


async def test_routing_inheritance_and_interleaved_keys(fleet, bridge_module):
    _, api, poll, post_form, cloud_ids, replies = fleet
    idle = bridge_module.LOCAL_ANSWER
    button_one = b"Start\r\n$k=1\r\nOK\r\nDone\r\n"
    cloud_error = b"Start\r\nERROR\r\nDone\r\n"
    replies[KETTLE_B] = cloud_error
    assert await poll(KETTLE_A) == idle
    assert await poll(KETTLE_B) == cloud_error
    assert await poll(THIRD.lower()) == idle
    await post_form(f"rz=header;{THIRD};0;".encode())
    assert cloud_ids == [KETTLE_A, KETTLE_B]

    async def key(target, action):
        return (await api.post("/api/control", json={"device_id": target, "action": action})).status

    statuses = await asyncio.gather(key(KETTLE_A, "open_settings"), key(KETTLE_B, "open_settings"),
                                    key(THIRD, "open_manual"))
    assert statuses == [202, 202, 202]
    assert await key(THIRD, "open_settings") == 409
    assert await poll(KETTLE_B) == cloud_error
    assert await poll(THIRD) == b"Start\r\n$k=2\r\nOK\r\nDone\r\n"
    assert await poll(KETTLE_A) == button_one
    await poll(THIRD, 4006)
    await poll(KETTLE_A, 8101)
    for target, result in [(KETTLE_A, "confirmed"), (KETTLE_B, "queued"), (THIRD, "confirmed")]:
        status = await (await api.get("/api/control", params={"device_id": target.lower()})).json()
        assert status["device_id"].upper() == target and status["result"] == result
    devices = (await (await api.get("/api/status")).json())["devices"]
    assert {device["device_id"].upper() for device in devices} == {KETTLE_A, KETTLE_B, THIRD}
    assert await key(THIRD, "pump_on") == 403
    assert await key(THIRD, "heater_on") == 202
    assert await key(KETTLE_A, "heater_on") == 403
    assert THIRD not in cloud_ids


async def test_two_uploads_keep_their_own_keys_counts_and_readback(fleet, bridge_module):
    _, api, poll, post_form, _, _ = fleet
    recipes = {KETTLE_A: {**WEIZEN, "name": "Weizen A"}, KETTLE_B: {**WEIZEN, "name": "Weizen B"}}
    for device_id in [KETTLE_A, KETTLE_B, THIRD]:
        await poll(device_id)
    jobs = {}
    for device_id, recipe in recipes.items():
        ready = await (await api.get("/api/recipes/readiness", params={"device_id": device_id})).json()
        assert ready["ready_for_upload"]
        response = await api.post("/api/recipes", json={"device_id": device_id.lower(), "recipes": [recipe]})
        assert response.status == 202
        jobs[device_id] = (await response.json())["job_id"]
        assert (await api.post("/api/control", json={"device_id": device_id, "action": "open_settings"})).status == 409
    assert (await api.post("/api/recipes", json={"device_id": THIRD, "recipes": [WEIZEN]})).status == 403
    assert (await api.post("/api/control", json={"device_id": THIRD, "action": "open_settings"})).status == 202
    assert b"$k=1" in await poll(THIRD)
    for device_id in reversed(recipes):
        assert b"$d=A" in await poll(device_id)
    for device_id, recipe in recipes.items():
        line = bridge_module.recipe_line(0, recipe)
        assert ("$rz=" + line).encode() in await poll(device_id, count=0)
        await poll(device_id, count=1)
        await post_form(f"rz=header;{device_id.lower()};0;\r\n{line};signature\r\n".encode())
    for device_id, job_id in jobs.items():
        result = await (await api.get("/api/recipes", params={"device_id": device_id, "job_id": job_id})).json()
        assert (result["result"], result["content_verification"]) == ("confirmed", "matched")
    assert (await api.get("/api/recipes", params={"device_id": KETTLE_A, "job_id": jobs[KETTLE_B]})).status == 404


def test_per_device_can_enable_cloud_and_control_when_defaults_are_off(bridge_module):
    bridge = bridge_module.Bridge({**bridge_module.DEFAULTS, "state_file": "", "forward_to_cloud": False,
                                  "device_settings": [{"device_id": KETTLE_A, "forward_to_cloud": True,
                                                       "control_enabled": True}]})
    for option in ("forward_to_cloud", "control_enabled"):
        assert bridge.any_enabled(option)
        assert bridge.settings_for(KETTLE_A)[option]
        assert not bridge.settings_for(KETTLE_B)[option]


@pytest.mark.parametrize("entries", [
    None, {},
    [{"device_id": KETTLE_A}, {"device_id": KETTLE_A.lower()}],
    [{"device_id": " "}], [{"device_id": KETTLE_A, "forward_to_cloud": "false"}],
    [{"device_id": KETTLE_A, "http_port": 80}],
])
def test_invalid_device_options_are_rejected(bridge_module, entries):
    with pytest.raises(ValueError):
        bridge_module.Bridge({**bridge_module.DEFAULTS, "device_settings": entries})
