import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import httpx

from fdu_mcp import library, library_occupancy, live, performance


class LibraryMetrics(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stats = performance.Activity()
        self.addCleanup(performance.activity.reset, performance.activity.set(self.stats))

    async def test_http_metrics_count_failures_without_retry(self):
        client = AsyncMock()
        client.post.side_effect = [
            httpx.Response(200, json={"code": 0, "data": {}}),
            httpx.ReadTimeout("fixture"),
            httpx.Response(401),
        ]
        with patch.object(performance, "monotonic", side_effect=[1, 1.02, 2, 2.04, 3, 3.01]):
            await library.read_api(client, "fixture", library.LIST_PATH, {})
            with self.assertRaises(httpx.ReadTimeout):
                await library.read_api(client, "fixture", library.DATE_PATH, {})
            with self.assertRaises(library.SourceError):
                await library.read_api(client, "fixture", library.SEAT_PATH, {})
        self.assertEqual((client.post.await_count, self.stats.requests, self.stats.in_flight), (3, 3, 0))
        self.assertEqual((self.stats.network_ms, self.stats.network_wall_ms), (70, 70))

    async def test_occupancy_metrics_skip_invalid_input(self):
        with patch.object(httpx.AsyncClient, "post", side_effect=[
                httpx.Response(200, json={"code": 1, "data": []}), httpx.ReadTimeout("fixture")]) as post:
            self.assertEqual((await library_occupancy.query(" ")).status, "invalid_input")
            self.assertEqual((await library_occupancy.query()).status, "empty")
            self.assertEqual((await library_occupancy.query()).status, "request_failed")
        self.assertEqual((post.await_count, self.stats.requests), (2, 2))

    async def test_area_catalog_cache_does_not_add_requests(self):
        client = AsyncMock()
        client.post.return_value = httpx.Response(200, json={"code": 0, "data": {
            "count": 1, "list": [{"id": 101, "name": "A", "type_name": "普通座位"}]}})
        query = live.LibraryQuery(source="library", day="2042-09-08")
        with TemporaryDirectory() as tmp, patch.object(library, "_area_cache", {}):
            for _ in range(2):
                result = await library.lookup(client, "fixture", query, root=Path(tmp))
                self.assertEqual(result.status, "ok")
        self.assertEqual((client.post.await_count, self.stats.requests, self.stats.page_cache_hits), (1, 1, 1))
