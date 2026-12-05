"""Authenticated access to one touchscreen controller's local remote interface."""

import asyncio
import hashlib
import json
import logging
import ssl
from contextlib import asynccontextmanager
from copy import deepcopy
from urllib.parse import urlsplit
from uuid import UUID

import aiohttp


KIT_MODE = "upgrade_kit"
MAX_RESPONSE = 3 * 1024 * 1024
_LOGGER = logging.getLogger(__name__)


class KitError(Exception):
    """Local device or transport error, safe to show in Home Assistant."""


class KitAuthError(KitError):
    """The device rejected its local password."""


class KitCertificateError(KitError):
    """The peer no longer presents the certificate the user accepted."""


class KitBusyError(KitError):
    """Another local client is using the single remote session."""


def origin_for(address):
    url = urlsplit(address.strip())
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment or url.path not in ("", "/")):
        raise ValueError("An HTTPS device address with no path is required.")
    hostname = url.hostname.encode("idna").decode("ascii").lower()
    if any(c.isspace() or c in "/\\@?#%" for c in hostname):
        raise ValueError("Invalid host")
    port = url.port if url.port is not None else 443
    if not 1 <= port <= 65535:
        raise ValueError("Invalid port")
    host = f"[{hostname}]" if ":" in hostname else hostname
    return f"https://{host}:{port}"


async def certificate_fingerprint(origin):
    """Discover the public certificate for display before asking for a password."""
    url = urlsplit(origin)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    async with asyncio.timeout(7):
        _, writer = await asyncio.open_connection(url.hostname, url.port, ssl=ctx, server_hostname=url.hostname)
        try:
            peer = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            return hashlib.sha256(peer).hexdigest()
        finally:
            writer.close()
            await writer.wait_closed()


def _uuid(value):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError) as err:
        raise KitError("Das Kit hat keine gültige Rezept-ID geliefert.") from err


def _same_fields(expected, actual):
    """Ignore server-assigned row IDs and metadata, retain all requested values."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            k in actual and _same_fields(v, actual[k]) for k, v in expected.items() if k != "id"
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and len(expected) == len(actual) and all(
            _same_fields(a, b) for a, b in zip(expected, actual)
        )
    return expected == actual


def _contains_identity(value):
    if isinstance(value, list):
        return any(_contains_identity(item) for item in value)
    if isinstance(value, dict):
        return any(key in {"uuid", "revision", "readOnly"} or key == "id" and item not in ("", None)
                   or _contains_identity(item) for key, item in value.items())
    return False


class KitClient:
    def __init__(self, origin, fingerprint, password):
        self.origin = origin_for(origin)
        self._fingerprint = aiohttp.Fingerprint(bytes.fromhex(fingerprint))
        self._password = password
        # The controller accepts a session cookie even when addressed by IP.
        # This jar belongs only to this kit; it is never shared with HA or the cloud.
        self._session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True),
                                              timeout=aiohttp.ClientTimeout(total=8))
        self._operation_lock = asyncio.Lock()
        self._owns_session = False
        self._display_sessions = 0

    async def close(self):
        async with self._operation_lock:
            try:
                await self._release_session()
            finally:
                await self._session.close()

    @asynccontextmanager
    async def _operation(self):
        async with self._operation_lock:
            if not self._owns_session:
                await self._login()
            try:
                yield
            finally:
                if not self._display_sessions:
                    await self._release_session()

    @asynccontextmanager
    async def display_session(self):
        """Share the single device login with polling and HBAC while the display is open."""
        async with self._operation_lock:
            self._display_sessions += 1
        try:
            yield
        finally:
            async with self._operation_lock:
                self._display_sessions -= 1
                if not self._display_sessions:
                    await self._release_session()

    async def _release_session(self):
        if not self._owns_session:
            return
        try:
            status, _, _ = await self._request("POST", "/logout", body={})
        except KitError:
            _LOGGER.warning("Local Upgrade-Kit sign-out could not be confirmed")
            return
        if status in (200, 204, 401):
            self._session.cookie_jar.clear()
            self._owns_session = False
        else:
            _LOGGER.warning("Local Upgrade-Kit sign-out returned HTTP %d", status)

    async def _request(self, method, path, *, query=None, body=None, headers=None):
        request_headers = dict(headers or {})
        if body is not None:
            request_headers["X-Speidel-Remote"] = "1"
            request_headers["Origin"] = self.origin
        try:
            async with self._session.request(method, self.origin + path, params=query, json=body,
                    headers=request_headers, ssl=self._fingerprint, allow_redirects=False) as response:
                status = response.status
                if status >= 300 and status != 304:
                    return status, b"", {}
                payload = bytearray()
                async for part in response.content.iter_chunked(65536):
                    payload.extend(part)
                    if len(payload) > MAX_RESPONSE:
                        raise KitError("Die Antwort des Kits ist zu groß.")
                return status, bytes(payload), response.headers
        except aiohttp.ServerFingerprintMismatch as err:
            raise KitCertificateError("Das TLS-Zertifikat des Kits hat sich geändert.") from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise KitError("Das lokale Upgrade-Kit antwortet nicht.") from err

    async def _login(self):
        status, _, _ = await self._request("POST", "/login", body={"password": self._password})
        if status == 409:
            raise KitBusyError("Am Upgrade-Kit ist eine andere lokale Websitzung angemeldet.")
        if status in (401, 403):
            raise KitAuthError("Das Kit hat die lokale Anmeldung abgelehnt.")
        if status not in (200, 204):
            raise KitError(f"Lokale Anmeldung: HTTP {status}.")
        self._owns_session = True

    async def _get(self, path, query=None, headers=None):
        result = await self._request("GET", path, query=query, headers=headers)
        if result[0] == 401:
            self._owns_session = False
            self._session.cookie_jar.clear()
            await self._login()
            result = await self._request("GET", path, query=query, headers=headers)
        if result[0] == 401:
            raise KitAuthError("Die lokale Sitzung wurde abgelehnt.")
        if result[0] not in (200, 304):
            raise KitError(f"Lokale Leseanfrage: HTTP {result[0]}.")
        return result

    async def _json(self, path, query=None):
        _, data, _ = await self._get(path, query)
        try:
            result = json.loads(data)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (ValueError, UnicodeError) as err:
            raise KitError("Ungültige JSON-Antwort vom Kit.") from err

    async def status(self):
        async with self._operation():
            return await self._status()

    async def _status(self):
        result = await self._json("/status")
        if (result.get("width"), result.get("height")) != (800, 480):
            raise KitError("Unbekanntes Displayformat.")
        return result

    async def frame(self, etag):
        data, tag, _ = await self.display_frame(etag)
        return data, tag

    async def display_frame(self, etag):
        async with self._operation():
            status, data, headers = await self._get("/frame", headers={"If-None-Match": etag} if etag else {})
            control = headers.get("X-Speidel-Control") == "1"
            if status == 304:
                return None, etag, control
            return data, headers.get("ETag"), control

    async def display_input(self, event, deadline):
        """Send an input event once, to the same signed-in session as the live frame."""
        async with self._operation_lock:
            if not self._display_sessions or not self._owns_session:
                raise KitError("Die lokale Displaysitzung ist beendet.")
            if deadline is not None and asyncio.get_running_loop().time() > deadline:
                raise KitError("Die Eingabe ist abgelaufen.")
            code, _, _ = await self._request("POST", "/input", body=event)
            if code == 403:
                raise KitError("Am Kit ist „Bedienen erlauben“ ausgeschaltet.")
            if code == 401:
                self._owns_session = False
                self._session.cookie_jar.clear()
            if not 200 <= code < 300:
                raise KitError(f"Das Kit hat die Eingabe nicht bestätigt (HTTP {code}).")

    async def _recipes(self):
        items = {}
        offset = 0
        while True:
            page = await self._json("/recipes", {"offset": offset})
            if not isinstance(page.get("items"), list):
                raise KitError("Die Rezeptliste ist unvollständig.")
            for row in page["items"]:
                if not isinstance(row, dict):
                    raise KitError("Ungültiger Eintrag in der Rezeptliste.")
                uid = _uuid(row.get("uuid"))
                if not isinstance(row.get("name"), str):
                    raise KitError("Der Rezeptname fehlt in der Liste.")
                if uid in items:
                    raise KitError("Die Rezeptliste hat sich beim Lesen geändert.")
                items[uid] = (row["name"], row.get("style"), row.get("date"), row.get("revision"))
            following = page.get("next")
            if following == -1:
                return items
            if type(following) is not int or following <= offset or not page["items"]:
                raise KitError("Unvollständige Seitennummerierung in der Rezeptliste.")
            offset = following

    async def add_recipe(self, recipe):
        """Only POST a server-issued, unused draft. Never edit or retry a save."""
        fields = {"name", "style", "notes", "brew", "fermentation", "maturation", "additions"}
        if (set(recipe) != fields or _contains_identity(recipe) or not isinstance(recipe.get("name"), str)
                or not recipe["name"].strip()):
            raise KitError("Ungültiges Rezept für die Neuanlage.")
        async with self._operation():
            if (await self._status()).get("control") is not True:
                raise KitError("Am Kit muss „Bedienen erlauben“ aktiv sein.")
            before = await self._recipes()
            if any(row[0].strip().casefold() == recipe["name"].strip().casefold() for row in before.values()):
                return {"result": "already_exists", "name": recipe["name"]}
            draft = await self._json("/recipes/new")
            uid = _uuid(draft.get("uuid"))
            if (uid in before or draft.get("revision") != "" or draft.get("readOnly") is not False
                    or draft.get("brewing") is not True):
                raise KitError("Das Gerät hat keinen freien neuen Rezeptentwurf geliefert.")
            draft.update(deepcopy(recipe))
            receipt = {"uuid": uid, "name": recipe["name"], "before": len(before)}
            try:
                code, _, _ = await self._request("POST", "/recipes/save", body=draft)
                if 400 <= code < 500:
                    return {**receipt, "result": "rejected", "http_status": code}
            except KitError:
                # The device may have committed the POST before the connection failed.
                pass
            try:
                after = await self._recipes()
                if uid in after:
                    stored = await self._json("/recipes/item", {"uuid": uid})
                    if (_uuid(stored.get("uuid")) == uid and stored.get("revision")
                            and _same_fields(recipe, stored)
                            and len(after) == len(before) + 1
                            and all(after.get(key) == row for key, row in before.items())):
                        return {**receipt, "result": "confirmed", "after": len(after)}
            except KitError:
                pass
            return {**receipt, "result": "outcome_unknown"}
