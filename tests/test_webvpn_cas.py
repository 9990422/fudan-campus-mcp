import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from fdu_mcp import credentials, webvpn_cas as cas


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_protected_forum_verifies_session_without_named_ticket_cookie(self):
        ticket = cas.WEBVPN + "/login?ticket=fixture"
        seen = []

        def handle(request):
            seen.append(request.url.path)
            if request.url.path == "/login":
                return httpx.Response(302, headers={
                    "Location": "/",
                    "Set-Cookie": "gateway=fixture-cookie; Path=/; Secure; HttpOnly",
                })
            self.assertEqual(request.headers["Cookie"], "gateway=fixture-cookie")
            if request.url.path == "/":
                return httpx.Response(200)
            self.assertEqual(str(request.url), cas.FORUM_GATEWAY + "/divisions")
            return httpx.Response(401, json={"detail": "fixture"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            cookies = await cas.redeem_ticket(client, ticket)
        self.assertEqual([cookie.name for cookie in cookies], ["gateway"])
        self.assertEqual(seen, ["/login", "/", httpx.URL(cas.FORUM_GATEWAY + "/divisions").path])

    async def test_timeout_restarts_with_a_fresh_client_and_ticket(self):
        tickets = [cas.WEBVPN + "/login?ticket=first", cas.WEBVPN + "/login?ticket=second"]
        with patch.object(cas, "issue_ticket", new_callable=AsyncMock, side_effect=tickets) as issue, \
                patch.object(cas, "select_healthy_route", new_callable=AsyncMock, return_value=True) as probe, \
                patch.object(cas, "redeem_ticket", new_callable=AsyncMock,
                             side_effect=[cas.CallbackTimeout("no_headers"), []]) as redeem, \
                patch.object(cas.asyncio, "sleep", new_callable=AsyncMock):
            await cas.establish(credentials.Credential("fixture", "fixture"))
        self.assertEqual([call.args[1] for call in redeem.await_args_list], tickets)
        self.assertEqual(probe.await_count, 2)
        self.assertIsNot(issue.await_args_list[0].args[0], issue.await_args_list[1].args[0])

    async def test_callback_failure_stages(self):
        for expected in ("no_headers", "no_cookie", "verification_failed"):
            with self.subTest(stage=expected):
                def handle(request):
                    if expected == "no_headers":
                        raise httpx.ReadTimeout("fixture")
                    if expected == "verification_failed" and request.url.path == "/login":
                        return httpx.Response(200, headers={"Set-Cookie": "gateway=fixture; Path=/"})
                    return httpx.Response(200, text="<html>fixture</html>")

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    with self.assertRaises(cas.CallbackTimeout) as error:
                        await cas.redeem_ticket(client, cas.WEBVPN + "/login?ticket=fixture")
                self.assertEqual(error.exception.stage, expected)

    async def test_extra_verification_does_not_retry(self):
        with patch.object(cas, "issue_ticket", new_callable=AsyncMock,
                          side_effect=cas.SourceError("login_required", cas.MANUAL)) as issue:
            with self.assertRaises(cas.SourceError) as error:
                await cas.establish(credentials.Credential("fixture", "fixture"))
        self.assertEqual(error.exception.status, "login_required")
        issue.assert_awaited_once()

    async def test_a_node_that_hangs_does_not_hold_up_the_next(self):
        asked, given_up = [], []

        async def handle(request):
            number = len(asked)
            asked.append(request.headers.get("cookie"))
            if number < 2:
                try:
                    await asyncio.Event().wait()
                finally:
                    given_up.append(number)
            return httpx.Response(302, headers=[("Set-Cookie", f"route=node{number}; Path=/"), ("Set-Cookie", f"session{number}=x; Path=/")])

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            client.cookies.set("route", "stale", domain=cas.VPN_HOST, path="/")
            async with asyncio.timeout(1):
                self.assertTrue(await cas.select_healthy_route(client, patience=.01))
            self.assertEqual((asked, sorted(given_up)), ([None] * 3, [0, 1]))
            self.assertEqual({cookie.name: cookie.value for cookie in cas.vpn_cookies(client)}, {"route": "node2", "session2": "x"})

    async def test_nodes_that_answer_together_do_not_share_cookies(self):
        answered = asyncio.Event()
        numbers = iter(range(9))

        async def handle(request):
            number = next(numbers)
            if number == 0:
                await answered.wait()
            answered.set()
            return httpx.Response(302, headers=[("Set-Cookie", f"route=node{number}; Path=/"), ("Set-Cookie", f"session{number}=x; Path=/")])

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            self.assertTrue(await cas.select_healthy_route(client, patience=.01))
            cookies = {cookie.name: cookie.value for cookie in cas.vpn_cookies(client)}
        self.assertEqual(len(cookies), 2)
        self.assertIn("session" + cookies["route"].removeprefix("node"), cookies)

    async def test_no_node_answers(self):
        calls = 0

        def handle(request):
            nonlocal calls
            calls += 1
            if calls % 2:
                raise httpx.ConnectTimeout("dead node")
            return httpx.Response(502)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            self.assertFalse(await cas.select_healthy_route(client, attempts=5, patience=.01))
        self.assertEqual(calls, 5)

    async def test_the_node_is_found_while_the_uis_checks_the_password(self):
        looking, stopped = asyncio.Event(), []

        async def look(client):
            looking.set()
            return True

        async def ticket(client, credential):
            await looking.wait()
            return cas.WEBVPN + "/login?ticket=fixture"

        with patch.object(cas, "issue_ticket", ticket), patch.object(cas, "select_healthy_route", look), \
                patch.object(cas, "redeem_ticket", new_callable=AsyncMock, return_value=[]) as redeem:
            async with asyncio.timeout(1):
                await cas.establish(credentials.Credential("fixture", "fixture"))
        redeem.assert_awaited_once()

        async def look_forever(client):
            looking.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.append(client.is_closed)

        async def refused(client, credential):
            await looking.wait()
            raise cas.SourceError("login_required", cas.MANUAL)

        looking.clear()
        with patch.object(cas, "issue_ticket", refused), patch.object(cas, "select_healthy_route", look_forever):
            async with asyncio.timeout(1):
                with self.assertRaises(cas.SourceError) as error:
                    await cas.establish(credentials.Credential("fixture", "fixture"))
        self.assertEqual((error.exception.status, stopped), ("login_required", [False]))

    async def test_select_healthy_route_skips_timeouts_and_pins_route_cookie(self):
        calls = 0

        def handle(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise httpx.ReadTimeout("dead node")
            return httpx.Response(302, headers={
                "Location": "https://id.fudan.edu.cn/authserver/login",
                "Set-Cookie": "route=healthy123; Path=/; HttpOnly",
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            client.cookies.set("route", "stale000", domain=cas.VPN_HOST, path="/")
            ok = await cas.select_healthy_route(client, attempts=4, probe_timeout=1.0)
            self.assertTrue(ok)
            self.assertEqual(calls, 2)
            self.assertEqual(client.cookies.get("route", domain=cas.VPN_HOST), "healthy123")
