"""Regression tests for the create-only local recipe transport."""
import asyncio
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock
import sys
import pytest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components/speidel_braumeister"))
from kit_client import KitBusyError, KitClient, KitError, origin_for


RECIPE = {"name": "HBAC Test", "style": "Weizen", "brew": {"rests": [{"temperature": 62, "duration": 30}]},
          "additions": [], "fermentation": [], "maturation": [], "notes": ""}


class FixtureKit(KitClient):
    def __init__(self):
        self._operation_lock = asyncio.Lock()
        self._password = "test"
        self._owns_session = False
        self._display_sessions = 0
        self._session = Mock()
        self.remote_owner = None
        self.session_calls = []
        self.inputs = []
        self.old = str(uuid4())
        self.new = str(uuid4())
        self.stored = {self.old: {"uuid": self.old, "name": "Bestand", "style": "Pils", "revision": "3"}}
        self.posts = 0
        self.lose_reply = self.wrong_readback = False

    async def _json(self, path, query=None):
        assert self.remote_owner == "ha"
        await asyncio.sleep(0)
        if path == "/status":
            return {"control": True, "width": 800, "height": 480}
        if path == "/recipes":
            items = list(self.stored.values())
            idx = query["offset"]
            return {"items": items[idx:idx+1], "next": idx + 1 if idx + 1 < len(items) else -1}
        if path == "/recipes/new":
            return {"uuid": self.new, "revision": "", "readOnly": False, "brewing": True}
        if path == "/recipes/item":
            item = deepcopy(self.stored[query["uuid"]])
            if self.wrong_readback:
                item["brew"]["rests"] = []
            return item
        raise AssertionError(path)

    async def _request(self, method, path, *, body=None, **kwargs):
        if path == "/login":
            self.session_calls.append("login")
            if self.remote_owner is not None:
                return 409, b"", {}
            self.remote_owner = "ha"
            return 200, b"", {}
        assert self.remote_owner == "ha"
        if path == "/logout":
            self.session_calls.append("logout")
            self.remote_owner = None
            return 204, b"", {}
        if path == "/frame":
            return 200, b"frame", {"ETag": "1", "X-Speidel-Control": "1"}
        if path == "/input":
            self.inputs.append(body)
            return 200, b"{}", {}
        assert (method, path) == ("POST", "/recipes/save")
        self.posts += 1
        assert body["uuid"] not in self.stored
        self.stored[body["uuid"]] = {**body, "revision": "1"}
        if self.lose_reply:
            raise KitError("Timeout")
        return 200, b"", {}


class TestAddSingle:
    @pytest.mark.asyncio
    async def test_login_check_poll_and_upload_share_the_single_session(self):
        kit = FixtureKit()
        assert (await kit.status())["control"]
        frame, recipe = await asyncio.gather(kit.frame(None), kit.add_recipe(RECIPE))
        assert frame == (b"frame", "1")
        assert recipe["result"] == "confirmed"
        assert kit.remote_owner is None
        assert kit.session_calls == ["login", "logout"] * 3

    @pytest.mark.asyncio
    async def test_visible_panel_shares_login_and_drops_expired_input(self):
        kit = FixtureKit()
        press = {"kind": "down", "x": 20, "y": 20}
        async with kit.display_session():
            assert await kit.display_frame(None) == (b"frame", "1", True)
            assert (await kit.add_recipe(RECIPE))["result"] == "confirmed"
            with pytest.raises(KitError, match="abgelaufen"):
                await kit.display_input(press, asyncio.get_running_loop().time() - 0.1)
            assert not kit.inputs
            await kit.display_input(press, asyncio.get_running_loop().time() + 1)
            assert kit.inputs == [press]
            assert kit.session_calls == ["login"]
        assert kit.session_calls == ["login", "logout"]
        with pytest.raises(KitError, match="beendet"):
            await kit.display_input(press, None)
        assert len(kit.inputs) == 1

    @pytest.mark.asyncio
    async def test_occupied_browser_session_is_not_logged_out_or_written(self):
        kit = FixtureKit()
        kit.remote_owner = "browser"
        with pytest.raises(KitBusyError):
            await kit.add_recipe(RECIPE)
        assert kit.session_calls == ["login"]
        assert kit.remote_owner == "browser"
        assert kit.posts == 0

    @pytest.mark.asyncio
    async def test_preserves_stock_on_lost_response_and_retry(self):
        kit = FixtureKit()
        original = deepcopy(kit.stored[kit.old])
        kit.lose_reply = True
        answer = await kit.add_recipe(RECIPE)
        assert (answer["result"], answer["before"], answer["after"]) == ("confirmed", 1, 2)
        assert kit.stored[kit.old] == original
        assert (await kit.add_recipe(RECIPE))["result"] == "already_exists"
        assert kit.posts == 1

    @pytest.mark.asyncio
    async def test_concurrent_calls_are_idempotent(self):
        kit = FixtureKit()
        results = await asyncio.gather(kit.add_recipe(RECIPE), kit.add_recipe(RECIPE))
        assert {r["result"] for r in results} == {"confirmed", "already_exists"}
        assert kit.posts == 1

    @pytest.mark.asyncio
    async def test_rejects_existing_or_caller_supplied_id(self):
        kit = FixtureKit()
        kit.new = kit.old
        with pytest.raises(KitError):
            await kit.add_recipe(RECIPE)
        with pytest.raises(KitError):
            await kit.add_recipe({**RECIPE, "uuid": kit.old})
        with pytest.raises(KitError):
            await kit.add_recipe({**RECIPE, "brew":{"rests":[{"id":kit.old}]}})
        assert kit.posts == 0

    @pytest.mark.asyncio
    async def test_mismatch_does_not_confirm_or_repeat(self):
        kit = FixtureKit()
        kit.wrong_readback = True
        assert (await kit.add_recipe(RECIPE))["result"] == "outcome_unknown"
        assert kit.posts == 1

    def test_device_origin(self):
        assert origin_for("https://KIT.local:8443/") == "https://kit.local:8443"
        for invalid in ("http://kit", "https://user@kit", "https://kit/r", "https://kit?redirect=x"):
            with pytest.raises(ValueError):
                origin_for(invalid)
