from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fdu_mcp import course_index, overview, parsers, performance, services


class QueryReuse(unittest.IsolatedAsyncioTestCase):
    async def test_use_validated_page_only_once_on_exact_host(self):
        ctx = SimpleNamespace(verified_page="verified")
        base = services.b.JWGL
        with patch.object(services.b, "get_body", AsyncMock(return_value="fresh")) as fetch:
            self.assertEqual(await services.timetable_page(ctx, None, "https://example.org"), "fresh")
            self.assertEqual(await services.timetable_page(ctx, None, base), "verified")
            self.assertEqual(await services.timetable_page(ctx, None, base), "fresh")
            self.assertEqual(fetch.await_count, 2)

    async def test_course_index_expires_and_isolates_sessions(self):
        ctx = SimpleNamespace(request=None, course_key="a")
        courses = SimpleNamespace(status="ok", items=[SimpleNamespace(course_id="1", title="math", course_code="01")])
        with patch.object(course_index, "_entry", None), \
                patch.object(overview.elearning, "read", AsyncMock(return_value=courses)) as read:
            for key, keyword, count in (("a", None, 1), ("a", "math", 1), ("a", "new", 2),
                                        ("b", None, 3), (None, None, 4)):
                ctx.course_key = key
                await overview._ddl_courses(ctx, None, keyword)
                self.assertEqual(read.await_count, count)
            ctx.course_key = "b"
            course_index._entry = ("b", 0, courses)
            await overview._ddl_courses(ctx, None, None)
            self.assertEqual(read.await_count, 5)

    def test_idle_login_timing_preserved_after_cache_hit(self):
        now = datetime.now(parsers.TZ)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for ago, mode, login in [(120, "http", 0), (5, "http", 420), (0, "shared_cache", 0)]:
                at = (now - timedelta(seconds=ago)).isoformat()
                performance.record(root, ("query", at, "ok", 500, 1, 42, mode, 0, 1, 60, login))
            row = performance.history(root, 1)["query"]
            self.assertEqual(row["after_idle"]["login_ms"], 420)
            self.assertEqual(row["last_live"]["login_ms"], 420)
            self.assertEqual(row["login_calls"], 1)
            self.assertNotIn("after_idle", performance.history(root)["query"])
