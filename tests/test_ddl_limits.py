import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from fdu_mcp import elearning, live, overview, parsers


class DeadlineLimits(IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime.now(parsers.TZ)
        self.args = SimpleNamespace(request=None), Path("."), self.now.date(), self.now.date()
        courses = [SimpleNamespace(course_id=str(i), title=f"class {i}", course_code=None) for i in range(1, 41)]
        self.enterContext(patch.object(overview, "_ddl_courses", return_value=courses))
        self.calendar = self.enterContext(patch.object(elearning, "calendar_assignment_courses",
                                                       side_effect=parsers.changed("old calendar")))
        self.original = elearning.deadline_items
        self.read = self.enterContext(patch.object(elearning, "deadline_items"))

    async def test_login_and_throttle_do_not_fan_out(self):
        for err in [elearning.login_required(), elearning.RateLimited("request_failed", "429")]:
            self.calendar.side_effect = err
            rows, reports = await overview.assignment_source(*self.args, saved_session=True)
            self.assertEqual((rows, len(reports), reports[0].status), ([], 1, err.status))
            self.read.assert_not_awaited()

    async def test_denial_does_not_retry_without_assignment_filter(self):
        for code in (401, 403, 429):
            req = AsyncMock()
            req.get.return_value = AsyncMock(status=code, headers={})
            req.get.return_value.json.return_value = {"status": "unauthorized"}
            op = live.ElearningQuery(source="elearning", operation="assignments", course_id="1")
            with patch.object(elearning, "rows", wraps=elearning.rows) as rows:
                with self.assertRaises((elearning.AccessDenied, elearning.RateLimited)):
                    await self.original(req, op, {"1": self.now})
                rows.assert_awaited_once()

    async def test_expiry_in_course_batch_stops_new_work(self):
        async def expired(*_):
            await asyncio.sleep(0)
            raise elearning.login_required()
        self.read.side_effect = expired
        rows, reports = await overview.assignment_source(*self.args, saved_session=True)
        self.assertEqual((rows, len(reports), reports[0].status), ([], 1, "login_required"))
        self.assertLessEqual(self.read.await_count, 4)

    async def test_compact_workers_preserve_order_and_partial_results(self):
        workers = set()

        async def fake(request, op, expected):
            workers.add(asyncio.current_task())
            await asyncio.sleep(0)
            if op.course_id == "8":
                raise elearning.RateLimited("request_failed", "429")
            return [SimpleNamespace(title="a", due_at=self.now, url="", submission_status="unknown")]

        self.read.side_effect = fake
        rows, reports = await overview.assignment_source(*self.args, saved_session=True)
        self.assertEqual(len(workers), 4)
        self.assertLessEqual(self.read.await_count, 11)
        self.assertEqual(len(rows) + len(reports) - 1, 40)
        self.assertEqual([r.course_id for r in rows[:7]], list(map(str, range(1, 8))))
        self.assertEqual(overview.assemble(*self.args[2:], rows, reports).status, "partial")

    async def test_timeout_cancels_all_workers_and_reports_missing_courses(self):
        workers = set()

        async def wait(*_):
            workers.add(asyncio.current_task())
            await asyncio.sleep(4)
        self.read.side_effect = wait
        with patch.object(overview, "ASSIGNMENT_BUDGET", .04):
            entries, failures = await overview.deadlines(*self.args, saved_session=True)
        self.assertEqual((entries, len(failures)), ([], 40))
        self.assertTrue(all(t.done() for t in workers))
