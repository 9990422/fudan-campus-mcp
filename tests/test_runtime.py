import asyncio
from contextlib import redirect_stdout
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from time import monotonic
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from fdu_mcp import (__main__ as entry, browser, elearning, forum_vpn, grab, live, academic, overview, parsers,
                     runtime, services)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "chromium").mkdir()
        browser.save_routes(self.root, {"jwgl": browser.JWGL})
        scope = patch.object(browser, "state_dir", return_value=self.root)
        scope.start()
        self.addCleanup(scope.stop)
        self.server = entry.server
        await self.server.prepare(serving=True)
        self.addAsyncCleanup(self.server.prepare)

    async def test_shared_semester_expiry_and_clear(self):
        name = "fudan_jw_semesters"
        sample = academic.Result(status="ok",message="ok",fetched_at=datetime.now(parsers.TZ))
        with patch.object(academic, "query", return_value=sample) as fetch:
            await self.server.call_tool(name, {})
            await self.server.prepare(serving=True)
            await self.server.call_tool(name, {})
            self.assertEqual(fetch.await_count, 1)
            await self.server.call_tool(name, {"refresh": True})
            browser.clear_browser(self.root)
            await self.server.call_tool(name, {})
            self.assertEqual(fetch.await_count, 3)

    async def test_cooldown_is_per_tool_and_expires(self):
        name = "fudan_jw_semesters"
        fail = academic.Result(status="request_failed", message="timeout")
        with patch.object(academic, "query", return_value=fail) as fetch:
            for _ in range(3):
                await self.server.call_tool(name, {})
            with self.assertRaisesRegex(Exception, "20"):
                await self.server.call_tool(name, {})
            self.assertEqual(fetch.await_count, 3)
            self.assertFalse(self.server._backoff.blocked("other"))
            with patch.object(runtime, "monotonic", return_value=monotonic()+30):
                await self.server.call_tool(name, {})
            self.assertEqual(fetch.await_count, 4)

    def test_clear_session_drops_forum_login_and_reports_kept_tasks(self):
        (self.root / "chromium").chmod(0o700)
        token = forum_vpn.token_file(self.root)
        forum_vpn.save_token(token, {"access": "mock-access", "refresh": "mock-refresh"})
        later = grab._stamp(grab.now() + timedelta(days=1))
        grab.save_tasks([grab.Task(id=status, day="2042-09-08", venue_name="mock", times=[], phone="13800138000",
                                   status=status, fire_at=later) for status in ("scheduled", "failed")])

        def clear():
            output = io.StringIO()
            with patch.object(sys, "argv", ["fdu_mcp", "clear-session", "--yes"]), redirect_stdout(output):
                entry.main()
            return output.getvalue()

        self.assertIn("还有 1 个未执行的任务保留", clear())
        self.assertFalse(token.exists())
        self.assertFalse((self.root / "chromium").exists())
        self.assertEqual([task.id for task in grab.load_tasks()], ["scheduled"])
        self.assertEqual(grab.cancel("scheduled").status, "ok")
        self.assertIn("已清除抢场任务记录", clear())
        self.assertEqual(grab.load_tasks(), [])

    @unittest.skipUnless(sys.platform == "linux", "Linux profile")
    def test_reuse_filtered_session_and_clear(self):
        key = services._jwgl_session_key(self.root)
        self.assertIsNotNone(key)
        cookie = dict(domain="fdjwgl.fudan.edu.cn", name="mock", value="mock", expires=-1)
        auth = dict(cookie, domain="id.fudan.edu.cn")
        session = services._JwglSession(key, monotonic()+500, [cookie, auth])
        services._remember_direct(self.root,session)
        path = self.root / "jwgl-direct.json"
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertEqual(services._restore_direct(self.root,key).cookies,[cookie])
        self.assertIsNone(services._restore_direct(self.root,(*key, "changed")))
        with patch.object(services,"time",return_value=10**10):
            self.assertIsNone(services._restore_direct(self.root,key))
        browser.clear_browser(self.root)
        self.assertFalse(path.exists())

    @unittest.skipUnless(os.name=="posix", "flock")
    async def test_slot_releases_on_cancel(self):
        ready = asyncio.Event()
        async def own():
            async with runtime.slot(self.root,"check"):
                ready.set()
                await asyncio.Event().wait()
        first = asyncio.create_task(own())
        await ready.wait()
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(.12), runtime.slot(self.root,"check"):
                self.fail()
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        async with asyncio.timeout(1), runtime.slot(self.root,"check"):
            pass

    async def test_low_resource_guard(self):
        with patch.object(runtime,"available_mib",return_value=90):
            self.assertTrue(runtime.low())
            runtime.allow_launch()
            token=runtime.managed.set(True)
            try:
                with self.assertRaises(parsers.SourceError):
                    runtime.allow_launch()
            finally:
                runtime.managed.reset(token)

    async def test_cancelled_browser_is_released(self):
        context = SimpleNamespace(close=AsyncMock(),cookies=AsyncMock(return_value=[]),
                                  set_extra_http_headers=AsyncMock())
        pw = AsyncMock()
        pw.__aenter__.return_value=SimpleNamespace(chromium=SimpleNamespace(
            launch_persistent_context=AsyncMock(return_value=context)))
        with patch.object(browser,"async_playwright",return_value=pw), patch.object(browser,"prepare_browser",return_value=self.root):
            async with browser.idle_browser_pool() as pool:
                with self.assertRaises(asyncio.CancelledError):
                    async with browser.browser(self.root,reusable=True):
                        raise asyncio.CancelledError()
                self.assertIsNone(pool.context)
                context.close.assert_awaited_once()
                pw.__aexit__.assert_awaited_once()

    async def test_canvas_existing_session_does_not_wait_for_browser(self):
        cookie = dict(domain=elearning.HOST,name="mock",value="mock",expires=-1)
        (self.root / elearning.SESSION_FILE).write_text(json.dumps({"cookies":[cookie]}))
        client = AsyncMock()
        client.storage_state.return_value={"cookies":[cookie]}
        sample = elearning.Result(status="ok",message="ok")
        with (patch.object(runtime,"low",return_value=False),
              patch.object(live,"relay",return_value=None),
              patch.object(elearning.http_session,"new_context",return_value=client),
              patch.object(elearning,"read",return_value=sample),
              patch.object(browser,"browser",side_effect=AssertionError)):
            async with self.server._profile, asyncio.timeout(2):
                _,result = await self.server.call_tool("fudan_elearning_courses",{})
                self.assertEqual(result["status"],"ok")
            client.dispose.assert_awaited_once()

    async def test_expired_canvas_reenters_exclusive_lane_once(self):
        cookie = dict(domain=elearning.HOST,name="mock",value="mock",expires=-1)
        path = self.root / elearning.SESSION_FILE
        path.write_text(json.dumps({"cookies":[cookie]}))
        async def recover(*args):
            self.assertTrue(self.server._profile.locked())
            self.assertFalse(path.exists())
            return elearning.Result(status="ok",message="ok")
        with (patch.object(runtime,"low",return_value=False),
              patch.object(live,"relay",return_value=None),
              patch.object(elearning.http_session,"new_context",return_value=AsyncMock()),
              patch.object(elearning,"read",side_effect=elearning.login_required()) as read,
              patch.object(browser,"browser"),
              patch.object(elearning,"in_browser",side_effect=recover) as recover_call):
            _,result = await self.server.call_tool("fudan_elearning_courses",{})
            self.assertEqual(result["status"],"ok")
            self.assertFalse(self.server._profile.locked())
            read.assert_awaited_once()
            recover_call.assert_awaited_once()

    async def forum_reads(self, *, low=False, session=True):
        """Four forum reads at once: how many ran together, and whether each of them had to wait for its turn."""
        if session:
            forum_vpn.save_private_json(forum_vpn.token_file(self.root).with_name("gateway-session.json"), [])
        active, seen = 0, []

        async def found(*_args, **_kwargs):
            nonlocal active
            active += 1
            seen.append((active, self.server._profile.locked(), runtime.forum_fast.get() is not None))
            await asyncio.sleep(.02)
            active -= 1
            return []

        with patch.dict(os.environ, {"FDU_FORUM_CONNECTION": "webvpn"}), patch.object(runtime, "low", return_value=low), \
                patch.object(live, "relay", return_value=None), patch.object(forum_vpn, "read", side_effect=found):
            async with asyncio.timeout(5):
                calls = await asyncio.gather(*(self.server.call_tool("fudan_forum_latest", {"limit": limit}) for limit in range(1, 5)))
        self.assertEqual({data["status"] for _, data in calls}, {"empty"})
        return max(count for count, *_ in seen), {tuple(flags) for _, *flags in seen}

    async def test_forum_does_not_wait_for_the_school(self):
        async with self.server._profile:
            self.assertEqual(await self.forum_reads(), (3, {(True, True)}))

    async def test_forum_takes_its_turn_without_a_session(self):
        self.assertEqual(await self.forum_reads(session=False), (1, {(True, False)}))
        self.assertFalse(self.server._profile.locked())

    async def test_forum_needs_a_turn_in_low_memory_only_for_the_browser(self):
        async with self.server._profile, self.server._pressure:
            self.assertEqual(await self.forum_reads(low=True), (3, {(True, True)}))

        async def recover(*_args, **_kwargs):
            await runtime.forum_fast.get()()
            self.assertTrue(self.server._profile.locked() and self.server._pressure.locked())
            return []

        with patch.dict(os.environ, {"FDU_FORUM_CONNECTION": "webvpn"}), patch.object(runtime, "low", return_value=True), \
                patch.object(live, "relay", return_value=None), patch.object(forum_vpn, "read", side_effect=recover), \
                patch.object(browser, "discard_pooled_browser") as discard:
            _, data = await self.server.call_tool("fudan_forum_latest", {})
        self.assertEqual(data["status"], "empty")
        discard.assert_awaited_once()
        self.assertFalse(self.server._profile.locked() or self.server._pressure.locked())

    async def test_assignment_only_overlaps_teaching_system_but_not_another_canvas_read(self):
        (self.root / elearning.SESSION_FILE).write_text("{}")
        peak = active = 0

        async def found(*args, **kwargs):
            nonlocal active, peak
            self.assertTrue(self.server._canvas.locked())
            self.assertIsNotNone(runtime.elearning_fast.get())
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(.01)
            active -= 1
            return [], [overview.report(overview.ASSIGNMENTS, entries=[])]

        with patch.object(runtime, "low", return_value=False), patch.object(live, "relay", return_value=None), \
                patch.object(overview, "saved_assignment_source", side_effect=found), \
                patch.object(browser, "browser", side_effect=AssertionError):
            async with self.server._profile, asyncio.timeout(2):
                calls = await asyncio.gather(
                    self.server.call_tool("fudan_academic_overview", {"view": "assignments"}),
                    self.server.call_tool("fudan_academic_overview", {"window": "overdue"}),
                )
        self.assertEqual([data["status"] for _, data in calls], ["empty", "empty"])
        self.assertEqual(peak, 1)

    async def test_ddl_recovery_acquires_exclusive_lane_once(self):
        (self.root / elearning.SESSION_FILE).write_text("{}")

        async def recover(*_, **kwargs):
            self.assertTrue(self.server._profile.locked())
            self.assertTrue(self.server._canvas.locked())
            return [], [overview.report(overview.ASSIGNMENTS, entries=[])]

        with patch.object(runtime, "low", return_value=False), patch.object(live, "relay", return_value=None), \
                patch.object(overview, "saved_assignment_source", return_value=None) as saved, \
                patch.object(overview, "assignment_source", side_effect=recover), patch.object(browser, "browser"):
            _, data = await self.server.call_tool("fudan_academic_overview", {"view": "assignments"})
            self.assertEqual(data["status"], "empty")
            saved.assert_awaited_once()
        self.assertFalse(self.server._profile.locked())
        self.assertFalse(self.server._canvas.locked())

    async def test_low_memory_keeps_ddl_exclusive(self):
        (self.root / elearning.SESSION_FILE).write_text("{}")

        async def found(*args, **kwargs):
            self.assertTrue(self.server._profile.locked())
            self.assertIsNone(runtime.elearning_fast.get())
            return [], [overview.report(overview.ASSIGNMENTS, entries=[])]

        with patch.object(runtime, "low", return_value=True), patch.object(live, "relay", return_value=None), \
                patch.object(overview, "saved_assignment_source", side_effect=found):
            _, data = await self.server.call_tool("fudan_academic_overview", {"view": "assignments"})
            self.assertEqual(data["status"], "empty")

    async def test_concurrent_ddl_snapshot_replacement_discards_results(self):
        path = self.root / elearning.SESSION_FILE
        path.write_text(json.dumps({"cookies": [{"name": "a", "domain": elearning.HOST, "value": "a"}]}))

        async def swapped(*args, **kwargs):
            path.write_text("{}")
            return [], [overview.report(overview.ASSIGNMENTS, entries=[])]

        with patch.object(runtime, "low", return_value=False), patch.object(live, "relay", return_value=None), \
                patch.object(elearning.http_session, "new_context", return_value=AsyncMock()), \
                patch.object(overview, "assignment_source", side_effect=swapped), \
                patch.object(browser, "browser", side_effect=AssertionError):
            _, data = await self.server.call_tool("fudan_academic_overview", {"view": "assignments"})
        self.assertEqual(data["status"], "login_required")
        self.assertEqual(path.read_text(), "{}")

    async def test_low_memory_serializes_public_reads(self):
        from fdu_mcp import notices
        running = peak = 0
        async def fetch(*args):
            nonlocal running, peak
            running += 1
            peak = max(peak,running)
            await asyncio.sleep(.05)
            running -= 1
            return notices.Result(status="empty",message="empty")
        with patch.object(runtime,"available_mib",return_value=180), patch.object(notices,"query",side_effect=fetch):
            await asyncio.gather(*(self.server.call_tool("fudan_jw_notices",{"limit":n}) for n in [1,2]))
        self.assertEqual(peak,1)

    async def test_optional_limit_keeps_truncation_signal(self):
        item = elearning.Item(id="1",course_id="1",title="example",url="https://example.org/")
        with patch.object(elearning,"query",return_value=elearning.Result(
                status="ok", message="ok",items=[item,item])):
            _,data=await self.server.call_tool("fudan_elearning_course_updates",{"course_id":"1","limit":1})
            self.assertTrue(data["truncated"])
            self.assertEqual(len(data["items"]),1)
