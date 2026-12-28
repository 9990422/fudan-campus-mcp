import asyncio
from contextlib import asynccontextmanager, closing, nullcontext
from datetime import datetime
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from fdu_mcp import browser, library, live, performance


class LibraryPrecheck(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.req = live.LibraryQuery(source="library", day="2042-09-08", area_id="101",
                                     start_time="09:00", end_time="12:00", any_seat=True)
        self.stats = performance.Activity()
        self.addCleanup(performance.activity.reset, performance.activity.set(self.stats))
        self.context = AsyncMock()
        self.page = self.context.new_page.return_value
        self.page.url = library.HOME
        self.page.evaluate.return_value = "fresh"
        self.opens = 0
        self.paths = []
        self.times = [{"id": 2, "start": "09:00:00", "end": "12:00:00", "status": 1}]
        self.seats = [{"name": "001", "status": 1, "in_label": 1}]
        self.failure = None
        self.change = False
        self.browser_calls = 0
        self.submit = AsyncMock(return_value=library.Result(status="ok", message="fixture"))
        self.enterContext(patch.object(library, "_area_cache", {}))
        self.enterContext(patch.object(library, "_recent_open_slot", None))
        self.enterContext(patch.object(live, "relay", return_value=None))
        self.enterContext(patch.object(browser, "state_dir", return_value=self.root))
        self.enterContext(patch.object(browser, "profile_lock", return_value=nullcontext(self.root)))
        self.enterContext(patch.object(browser, "browser", self.launch))
        self.enterContext(patch.object(browser, "navigate", return_value=Mock(ok=True)))
        self.enterContext(patch.object(library.http_session, "direct_client", side_effect=self.client))
        self.enterContext(patch.object(library, "_select_button", return_value=object()))
        self.enterContext(patch.object(library, "_confirm", self.submit))
        library.save_token(self.root, "old")

    @asynccontextmanager
    async def launch(self, root):
        self.browser_calls += 1
        if self.change:
            self.seats.clear()
        yield self.context

    def client(self, **kwargs):
        self.opens += 1
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    async def handle(self, request):
        path = request.url.path
        self.paths.append(path)
        self.assertEqual(request.headers["authorization"], "bearerfresh" if self.browser_calls else "bearerold")
        if self.failure and not self.browser_calls:
            if self.failure == "timeout":
                await asyncio.sleep(1)
            return httpx.Response(self.failure)
        data = {
            library.LIST_PATH: {"count": 1, "list": [{"id": 101, "name": "A", "type_name": "普通座位"}]},
            library.DATE_PATH: [{"day": self.req.day, "times": self.times}],
            library.SEAT_PATH: self.seats,
            library.MY_SEAT_PATH: [],
        }
        return httpx.Response(200, json={"code": int(path != library.LIST_PATH), "data": data[path]})

    async def test_empty_and_closed_skip_browser_and_write(self):
        self.seats.clear()
        self.assertEqual((await library.query(self.req)).status, "empty")
        named = self.req.model_copy(update={"any_seat": False, "seat": "077"})
        self.assertEqual((await library.query(named)).status, "unavailable")
        self.times[0]["status"] = 0
        self.assertEqual((await library.query(self.req)).status, "unavailable")
        self.assertEqual(self.paths.count(library.DATE_PATH), 3)
        self.assertEqual(self.paths.count(library.SEAT_PATH), 2)
        self.assertEqual(self.browser_calls, 0)
        self.assertEqual(set(self.stats.phases_ms), {"precheck"})
        self.submit.assert_not_awaited()

    async def test_immediate_follow_up_skips_preview_but_rechecks_in_browser(self):
        read = self.req.model_copy(update={"any_seat": False})
        self.assertEqual((await library.query(read)).status, "ok")
        self.paths.clear()
        self.change = True
        self.assertEqual((await library.query(self.req)).status, "empty")
        self.assertEqual(self.browser_calls, 1)
        self.assertNotIn("precheck", self.stats.phases_ms)
        self.assertEqual(self.paths.count(library.SEAT_PATH), 1)
        self.submit.assert_not_awaited()

    async def test_hint_cannot_skip_other_slot_or_stale_query(self):
        read = self.req.model_copy(update={"any_seat": False})
        self.assertEqual((await library.query(read)).status, "ok")
        other = self.req.model_copy(update={"start_time": "10:00"})
        self.assertEqual((await library.query(other)).status, "unavailable")
        with patch.object(library, "monotonic", return_value=library.monotonic() + 31):
            self.seats.clear()
            self.assertEqual((await library.query(self.req)).status, "empty")
        self.assertEqual(self.browser_calls, 0)
        self.submit.assert_not_awaited()

    async def test_recheck_changes_before_submit(self):
        self.change = True
        self.assertEqual((await library.query(self.req)).status, "empty")
        self.assertEqual(self.paths.count(library.SEAT_PATH), 2)
        self.submit.assert_not_awaited()

    async def test_confirm_once_and_extract_timings(self):
        self.assertEqual((await library.query(self.req)).status, "ok")
        self.submit.assert_awaited_once()
        self.assertEqual(self.browser_calls, 1)
        self.assertEqual(self.paths.count(library.MY_SEAT_PATH), 1)
        self.assertEqual(self.stats.requests, len(self.paths))
        self.assertEqual(set(self.stats.phases_ms), set(performance.LIBRARY_PHASES) - {"uis"})
        self.assertEqual(library.load_token(self.root), "fresh")

    async def test_expired_preview_falls_back_once_no_write_retry(self):
        self.failure = 401
        self.submit.return_value = library.Result(status="booking_unknown", message="fixture")
        self.assertEqual((await library.query(self.req)).status, "booking_unknown")
        self.submit.assert_awaited_once()
        self.assertEqual(self.browser_calls, 1)
        self.assertNotIn(library.MY_SEAT_PATH, self.paths)

    async def test_timeout_falls_back_once(self):
        self.failure = "timeout"
        with patch.object(library, "PRECHECK_SECONDS", .01):
            self.assertEqual((await library.query(self.req)).status, "ok")
        self.assertEqual(self.browser_calls, 1)
        self.assertEqual(self.stats.in_flight, 0)
        self.submit.assert_awaited_once()

    async def test_no_session_keeps_original_path(self):
        (self.root / library.SESSION_FILE).unlink()
        self.assertEqual((await library.query(self.req)).status, "ok")
        self.assertEqual(self.opens, 1)
        self.assertNotIn("precheck", self.stats.phases_ms)
        self.submit.assert_awaited_once()

    async def test_preview_server_failure_not_mistaken_for_empty(self):
        self.failure = 503
        self.assertEqual((await library.query(self.req)).status, "request_failed")
        self.assertEqual(self.browser_calls, 0)
        self.submit.assert_not_awaited()

    async def test_verification_redirect_stops_flow(self):
        async def redirect(*args, **kwargs):
            self.page.url = library.H5 + "#/pageVerify"
            return AsyncMock()
        self.page.wait_for_function.side_effect = redirect
        self.assertEqual((await library.query(self.req)).status, "login_required")
        self.submit.assert_not_awaited()

    def test_latest_phases_are_bounded_private_and_old_writer_compatible(self):
        tool = "fudan_library_book_seat"
        event = (tool, datetime.now(library.TZ).isoformat(), "ok", 1200, 0, 11, "browser", 1, 3, 15, 0)
        for ms in range(4):
            performance.record(self.root, event, phases_ms={"startup": ms, "unexpected": "private"})
        self.assertNotIn("last_live", performance.history(self.root)[tool])
        self.assertEqual(performance.history(self.root, 1)[tool]["last_live"]["phases_ms"], {"startup": 3})
        with closing(sqlite3.connect(self.root / performance.JOURNAL)) as db, db:
            self.assertEqual(db.execute("SELECT count(*) FROM library_timing").fetchone()[0], 1)
            db.execute("INSERT INTO calls VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)", event)
        self.assertNotIn("phases_ms", performance.history(self.root, 1)[tool]["last_live"])
        with closing(sqlite3.connect(self.root / performance.JOURNAL)) as db, db:
            db.execute("DELETE FROM calls")
            self.assertEqual(db.execute("SELECT count(*) FROM library_timing").fetchone()[0], 0)
