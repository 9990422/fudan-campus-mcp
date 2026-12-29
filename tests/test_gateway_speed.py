import asyncio
import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from fdu_mcp import browser, credentials, forum_vpn as vpn, http_session, runtime, webvpn_cas
from fdu_mcp.parsers import SourceError


def route(value):
    return dict(name="route", value=value, domain=webvpn_cas.VPN_HOST, path="/",
                expires=-1, httpOnly=False, secure=True)


def access(name, seconds):
    """A token that says itself how long it lasts."""
    body = json.dumps({"name": name, "exp": time.time() + seconds}).encode()
    return "x." + base64.urlsafe_b64encode(body).decode().rstrip("=") + ".x"


class GatewaySpeedTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(browser, "state_dir", return_value=self.root))
        self.cache = vpn.token_file(self.root).with_name("gateway-session.json")
        vpn.save_private_json(self.cache, [route("old")])
        self.pool = await self.enterAsyncContext(browser.idle_browser_pool())
        await self.enterAsyncContext(http_session.connection_pools())
        self.addCleanup(runtime.managed.reset, runtime.managed.set(True))

    async def test_read_reuses_transport_but_refreshes_cookies_and_skips_browser(self):
        seen = []

        def handle(req):
            seen.append(req.headers.get("cookie"))
            if len(seen) == 1:
                return httpx.Response(302, headers={"location": browser.WEBVPN + "/login?cas_login=true"})
            return httpx.Response(200, json=[])

        with patch.object(httpx, "AsyncHTTPTransport", return_value=httpx.MockTransport(handle)) as transport, \
                patch.object(credentials, "read_credential", return_value='{"username":"stub","password":"stub"}'), \
                patch.object(webvpn_cas, "establish", return_value=[route("new")]) as renew, \
                patch.object(browser, "browser") as chromium:
            vpn.save_token(vpn.token_file(self.root), {"access": "stub", "refresh": "stub"})
            self.assertEqual(await vpn.read("/tags"), [])
            self.assertEqual(vpn.saved_vpn_cookies(self.root), [route("new")])
            vpn.save_private_json(self.cache, [route("other")])
            with patch.object(vpn, "save_private_json", wraps=vpn.save_private_json) as save:
                self.assertEqual(await vpn.read("/tags"), [])
                self.assertNotIn(self.cache, [call.args[0] for call in save.call_args_list])
            self.assertEqual(seen, ["route=old", "route=new", "route=other"])
            transport.assert_called_once()
            renew.assert_awaited_once()
            chromium.assert_not_called()

    async def test_manual_login_guard_and_post_keep_browser_path(self):
        async def load(context, root):
            return await vpn.with_vpn(context, root, vpn.FORUM + "/tags", post=post)

        with patch.object(vpn, "request_json", side_effect=SourceError("login_required", vpn.MISSING_VPN)), \
                patch.object(webvpn_cas, "establish") as renew:
            for post in (True, False):
                if not post:
                    self.cache.with_name("uis-manual-login-required").touch()
                with self.assertRaises(vpn.BrowserRequired):
                    await vpn._gateway_request([route("old")], load, self.root)
            renew.assert_not_called()

    async def test_write_timeout_never_retries_or_borrows_transport(self):
        load = AsyncMock(side_effect=TimeoutError)
        with patch.object(webvpn_cas, "probe_healthy_route") as probe, \
                patch.object(http_session, "new_context", wraps=http_session.new_context) as client:
            with self.assertRaises(TimeoutError):
                await vpn.read_with_session(load, retry_on_timeout=False)
            load.assert_awaited_once()
            self.assertIsNone(client.call_args.kwargs["scope"])
            probe.assert_not_called()

    async def test_failed_route_does_not_overwrite_last_session(self):
        with patch.object(webvpn_cas, "probe_healthy_route", return_value=route("candidate")):
            with self.assertRaises(TimeoutError):
                await vpn.read_with_session(AsyncMock(side_effect=TimeoutError))
            self.assertEqual(vpn.saved_vpn_cookies(self.root), [route("old")])

    async def test_idle_expiry_is_scoped_and_idle_socket_cap_is_unchanged(self):
        with patch.object(httpx, "AsyncHTTPTransport", wraps=httpx.AsyncHTTPTransport) as create:
            for system, expiry in (("jwgl", 65), ("elearning", 165), ("campus", 20), ("webvpn", 55)):
                async with http_session.direct_client(scope=(system, self.root)):
                    limits = create.call_args.kwargs["limits"]
                    self.assertEqual((limits.keepalive_expiry, limits.max_keepalive_connections), (expiry, 2))


class BesideTest(unittest.IsolatedAsyncioTestCase):
    """Forum reads while a query of the school holds the browser profile."""

    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(browser, "state_dir", return_value=self.root))
        self.cache = vpn.token_file(self.root).with_name("gateway-session.json")
        vpn.save_private_json(self.cache, [route("old")])
        self.valid = access("first", 900)
        vpn.save_token(vpn.token_file(self.root), {"access": self.valid, "refresh": "renewal"})
        await self.enterAsyncContext(browser.idle_browser_pool())
        await self.enterAsyncContext(http_session.connection_pools())
        self.addCleanup(runtime.managed.reset, runtime.managed.set(True))
        self.lane = AsyncMock()
        self.addCleanup(runtime.forum_fast.reset, runtime.forum_fast.set(self.lane))
        for name in ("VPN_AUTO_LOCK", "TOKEN_LOCK"):
            self.enterContext(patch.object(vpn, name, asyncio.Lock()))
        self.enterContext(patch.object(credentials, "read_credential", return_value='{"username":"stub","password":"stub"}'))
        self.chromium = self.enterContext(patch.object(browser, "browser"))
        self.asked = []

    def gateway(self, answer):
        async def handle(request):
            token = request.headers.get("authorization", "").removeprefix("Bearer ")
            self.asked.append((request.url.path.rsplit("/", 1)[-1], request.headers.get("cookie"), token))
            await asyncio.sleep(0)
            return answer(request, token)
        return patch.object(httpx, "AsyncHTTPTransport", return_value=httpx.MockTransport(handle))

    async def test_it_does_not_wait_and_leaves_the_session_alone(self):
        with self.gateway(lambda *_: httpx.Response(200, json=[])), browser.profile_lock():
            before = self.cache.read_bytes()
            self.assertEqual(await asyncio.gather(vpn.read("/tags"), vpn.read("/messages")), [[], []])
            self.assertEqual(self.cache.read_bytes(), before)
        self.assertIsNotNone(vpn.session_status(self.root)["observed_access_at"])
        self.lane.assert_not_awaited()
        self.chromium.assert_not_called()

    async def test_reads_that_find_the_session_over_sign_in_once(self):
        def answer(request, _token):
            if request.headers["cookie"] == "route=old":
                return httpx.Response(302, headers={"location": browser.WEBVPN + "/login?cas_login=true"})
            return httpx.Response(200, json=[])

        with self.gateway(answer), patch.object(webvpn_cas, "establish", return_value=[route("new")]) as renew, browser.profile_lock():
            self.assertEqual(await asyncio.gather(*(vpn.read("/tags") for _ in range(3))), [[]] * 3)
        renew.assert_awaited_once()
        self.assertEqual(vpn.saved_vpn_cookies(self.root), [route("new")])
        self.lane.assert_not_awaited()

    async def test_a_lapsed_token_is_renewed_first_and_once(self):
        vpn.save_token(vpn.token_file(self.root), {"access": access("old", -5), "refresh": "renewal"})
        fresh = access("second", 900)

        def answer(request, token):
            if request.url.path.endswith("/refresh"):
                return httpx.Response(200, json={"access": fresh, "refresh": "next"})
            return httpx.Response(200 if token == fresh else 401, json=[])

        with self.gateway(answer), browser.profile_lock():
            self.assertEqual(await asyncio.gather(vpn.read("/tags"), vpn.read("/messages")), [[], []])
        self.assertEqual([(name, token) for name, _, token in self.asked],
                         [("refresh", "renewal"), ("tags", fresh), ("messages", fresh)])
        self.assertEqual(vpn.tokens(json.loads(vpn.token_file(self.root).read_text())), (fresh, "next"))
        self.lane.assert_not_awaited()

    async def test_token_and_session_may_both_be_over(self):
        vpn.save_token(vpn.token_file(self.root), {"access": access("old", -5), "refresh": "renewal"})
        fresh = access("second", 900)

        def answer(request, token):
            if request.headers["cookie"] == "route=old":
                return httpx.Response(302, headers={"location": browser.WEBVPN + "/login?cas_login=true"})
            if request.url.path.endswith("/refresh"):
                return httpx.Response(200, json={"access": fresh, "refresh": "next"})
            return httpx.Response(200 if token == fresh else 401, json=[])

        with self.gateway(answer), patch.object(webvpn_cas, "establish", return_value=[route("new")]) as renew, browser.profile_lock():
            self.assertEqual(await vpn.read("/tags"), [])
        renew.assert_awaited_once()
        self.assertEqual([name for name, *_ in self.asked], ["refresh", "refresh", "tags"])
        self.chromium.assert_not_called()

    async def test_the_forum_may_refuse_a_token_that_looks_valid(self):
        fresh = access("second", 900)

        def answer(request, token):
            if request.url.path.endswith("/refresh"):
                return httpx.Response(200, json={"access": fresh, "refresh": "next"})
            return httpx.Response(200 if token == fresh else 401, json=[])

        with self.gateway(answer):
            self.assertEqual(await vpn.read("/tags"), [])
        self.assertEqual([token for *_, token in self.asked], [self.valid, "renewal", fresh])

    async def test_what_needs_the_browser_waits_for_its_turn(self):
        chrome = AsyncMock()
        self.chromium.return_value.__aenter__.return_value = chrome
        self.chromium.return_value.__aexit__.return_value = None

        async def load(context, _root):
            if context is not chrome:
                raise vpn.BrowserRequired
            self.lane.assert_awaited_once()
            return "ok"

        self.assertEqual(await vpn.read_with_session(load), "ok")

    async def test_a_turn_that_does_not_come_is_not_a_broken_line(self):
        self.lane.side_effect = TimeoutError
        with patch.object(vpn, "_gateway_request", side_effect=vpn.BrowserRequired) as request:
            with self.assertRaises(browser.ProfileBusy):
                await vpn.read("/tags")
        request.assert_awaited_once()

    async def test_a_newer_session_is_never_replaced(self):
        async def rotated(started, saved):
            vpn.save_private_json(self.cache, [route(started)])
            client = AsyncMock()
            client.storage_state.return_value = {"cookies": [route("rotated")]}
            context = vpn.GatewayRequest(client, beside=[route(started)])
            vpn.save_private_json(self.cache, [route(saved)])
            await vpn.remember_vpn(context, self.root)
            return vpn.saved_vpn_cookies(self.root)[0]["value"]

        self.assertEqual(await rotated("old", "old"), "rotated")
        self.assertEqual(await rotated("old", "newer"), "newer")
        with browser.profile_lock():
            self.assertEqual(await rotated("old", "old"), "old")

    async def test_a_silent_node_is_asked_once(self):
        seen = []

        async def load(context, _root):
            value = (await context.request.storage_state())["cookies"][0]["value"]
            seen.append((value, context.beside is not None))
            if value == "old":
                raise TimeoutError
            return "ok"

        with patch.object(webvpn_cas, "probe_healthy_route", return_value=route("healthy")):
            self.assertEqual(await vpn.read_with_session(load), "ok")
        self.assertEqual(seen, [("old", True), ("healthy", False)])
        self.lane.assert_awaited_once()

    def test_only_a_date_in_the_token_counts(self):
        self.assertTrue(vpn.lapsed(access("old", -1)))
        self.assertTrue(vpn.lapsed(access("soon", 5)))
        for token in (self.valid, "stub", "a.b.c", "a..c", "x." + base64.urlsafe_b64encode(b'{"exp": "soon"}').decode() + ".x",
                      "x." + base64.urlsafe_b64encode(b"[1]").decode() + ".x", ""):
            self.assertFalse(vpn.lapsed(token), token)
