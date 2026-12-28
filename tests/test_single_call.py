import json
from datetime import datetime, timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from jsonschema import Draft202012Validator
from fdu_mcp import __main__ as app, academic, browser, elearning as el, live, parsers, services


class SingleCallTests(IsolatedAsyncioTestCase):
    async def test_catalog(self):
        await app.server.prepare(serving=True)
        self.addAsyncCleanup(app.server.prepare)
        tools = {t.name: t for t in await app.server.list_tools()}
        for name, tool in tools.items():
            out = tool.outputSchema
            if out:
                Draft202012Validator.check_schema(out)
                for ref in json.dumps(out).split("#/$defs/")[1:]:
                    self.assertIn(ref.split('"')[0], out["$defs"], name)
                self.assertTrue(set(out.get("required", ())) <= out["properties"].keys())
        semesters = tools["fudan_jw_semesters"].outputSchema
        self.assertNotIn("lessons", semesters["properties"])
        self.assertIn("week", semesters["properties"])
        self.assertIn("lessons", app.server._catalog["fudan_jw_semesters"].outputSchema["properties"])
        self.assertNotIn("reviews", tools["fudan_forum_messages"].outputSchema["properties"])
        self.assertIn("divisions", tools["fudan_forum_divisions"].outputSchema["properties"])
        self.assertNotIn("items", tools["fudan_forum_divisions"].outputSchema["properties"])
        self.assertIn("items", tools["fudan_forum_post"].outputSchema["properties"])
        self.assertNotIn("divisions", tools["fudan_forum_post"].outputSchema["properties"])
        self.assertNotIn("AssignmentDetail", tools["fudan_elearning_courses"].outputSchema.get("$defs", {}))
        detail = tools["fudan_elearning_assignment_detail"]
        self.assertIn("assignment_title", detail.inputSchema["properties"])
        self.assertIn("AssignmentDetail", detail.outputSchema["$defs"])

    async def test_semesters_single_parse_and_holiday(self):
        today = datetime.now(parsers.TZ).date()
        monday = today - timedelta(days=today.weekday()+7)
        for offset, expected in [(7, 2), (-1, None)]:
            terms = {"1": {"startDate": (monday - timedelta(days=1)).isoformat(),
                           "endDate": (today + timedelta(days=offset)).isoformat()}}
            with patch.object(browser, "read_routes", return_value={"jwgl": browser.JWGL}), \
                    patch.object(services, "timetable_page", AsyncMock(return_value="page")), \
                    patch.object(parsers, "semester_entries", return_value=("1", terms)) as load:
                query = live.AcademicQuery(source="academic", operation="semesters")
                result = await academic.read(None, None, query, api_only=True)
            load.assert_called_once_with("page")
            self.assertEqual((result.status, result.week, result.day), ("ok", expected, today))
            self.assertTrue(result.semesters[0].current)

    async def test_name_lookup_and_direct_id_agree(self):
        course = {"id": 11, "name": "数据结构"}
        item = {"id": 83, "course_id": 11, "name": "练习１", "description": "<p>test</p>"}
        async def run(query):
            return await el.read(None, query)
        with patch.object(el, "query", side_effect=run), patch.object(el, "fetch_json",
                side_effect=[([course], ""), ([item], ""), (item, ""), (item, "")]) as fetch:
            by_name = await app.fudan_elearning_assignment_detail(course_name="数据", assignment_title="练习1")
            self.assertEqual(fetch.await_count, 3)
            by_id = await app.fudan_elearning_assignment_detail("11", "83")
            self.assertEqual(fetch.await_count, 4)
        self.assertEqual(by_name.items, by_id.items)
        self.assertEqual(by_name.items[0].detail.instructions, "test")

    async def test_invalid_arguments_never_reach_school(self):
        with patch.object(el, "query") as upstream:
            for args in ({}, {"course_name":"a", "course_id":"1", "assignment_id":"1"},
                         {"course_id":"1", "assignment_id":"2", "assignment_title":"q"},
                         {"course_id":"1", "assignment_title":"  "}, {"course_name":"a"}):
                result = await app.fudan_elearning_assignment_detail(**args)
                self.assertEqual(result.status, "invalid_input")
            upstream.assert_not_called()

    async def test_ambiguous_courses_no_assignment_reads(self):
        courses = [el.Item(id=str(i), course_id=str(i), title="lab", url="") for i in (1, 2)]
        with patch.object(el, "query", return_value=el.Result(status="ok", message="", items=courses)) as read:
            result = await app.fudan_elearning_assignment_detail(course_name="lab", assignment_title="quiz")
            read.assert_awaited_once()
            self.assertEqual(result.status, "invalid_input")
            self.assertEqual(result.items, courses)

    async def test_no_prefetch_past_ninth_title_match(self):
        op = live.ElearningQuery(source="elearning", operation="assignment_detail", course_id="1", keyword="quiz")
        first = [{"id":i,"name":"Quiz"} for i in range(1,9)]
        second = [{"id":9,"name":"Ｑuiz"}]
        with patch.object(el,"fetch_json",side_effect=[
                (first,'<?page=2>; rel="next"'),(second,'<?page=3>; rel="next"')]) as fetch:
            result = await el.read(None,op)
            self.assertEqual((result.status,result.truncated,fetch.await_count),("invalid_input",True,2))
            self.assertEqual([item.id for item in result.items],list(map(str,range(1,9))))

    async def test_single_title_checks_all_pages_before_detail(self):
        op = live.ElearningQuery(source="elearning", operation="assignment_detail", course_id="1", keyword="quiz")
        row = {"id":1,"name":"Quiz"}
        first = ([row],'<?page=2>; rel="next"')
        with patch.object(el,"fetch_json",side_effect=[first,([{"id":2,"name":"other"}],""),(row,"")]) as fetch:
            result = await el.read(None,op)
            self.assertEqual((result.status,fetch.await_count),("ok",3))
            self.assertIn("/assignments/1?",fetch.await_args.args[1])
        with patch.object(el,"fetch_json",side_effect=[first,([{"id":2,"name":"quiz"}],"")]) as fetch:
            result = await el.read(None,op)
            self.assertEqual((result.status,len(result.items),fetch.await_count),("invalid_input",2,2))

    async def test_title_ambiguity_does_not_hide_invalid_page_shape(self):
        op = live.ElearningQuery(source="elearning", operation="assignment_detail", course_id="1", keyword="quiz")
        rows = [{"id":i,"name":"Quiz"} for i in range(1,10)] + [None]
        with patch.object(el,"fetch_json",return_value=(rows,"")):
            with self.assertRaises(parsers.SourceError) as err:
                await el.read(None,op)
            self.assertEqual(err.exception.status,"structure_changed")

    async def test_no_silent_first_match_or_cross_course(self):
        op = live.ElearningQuery(source="elearning", operation="assignment_detail", course_id="1", keyword="quiz")
        rows = [{"id": i, "name":"Quiz"} for i in range(1, 11)]
        with patch.object(el, "fetch_json", side_effect=[(rows, ""), ([], ""), ([dict(rows[0], course_id=2)], "")]) as fetch:
            matches = await el.read(None, op)
            self.assertEqual((matches.status, len(matches.items), matches.truncated), ("invalid_input", 8, True))
            self.assertEqual((await el.read(None, op)).status, "empty")
            with self.assertRaises(parsers.SourceError):
                await el.read(None, op)
            self.assertEqual(fetch.await_count, 3)
