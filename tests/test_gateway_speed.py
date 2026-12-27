from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from fdu_mcp import browser, credentials, forum_vpn as vpn, http_session, runtime, webvpn_cas
from fdu_mcp.parsers import SourceError


def route(value):
    return dict(name="route", value=value, domain=webvpn_cas.VPN_HOST, path="/",
                expires=-1, httpOnly=False, secure=True)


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
