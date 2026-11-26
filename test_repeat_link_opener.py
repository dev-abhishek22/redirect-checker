import argparse
import asyncio
import csv
import io
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import repeat_link_opener as opener
from test_redirect_checker import LocalPage, LocalProxy

try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright = None


def capture_result(status=200, result="opened", error=""):
    return {
        "proxy_country": "mx",
        "final_url": "https://example.com/final",
        "http_status": status,
        "result": result,
        "error": error,
    }


class InputTests(unittest.TestCase):
    def test_count_header_is_required_case_insensitively(self):
        data = io.StringIO(
            "campaign_name,Location,url,COUNT,notes\n"
            "sample,MX,https://example.com,200,keep\n"
        )
        headers, columns, rows = opener.read_csv(data)
        self.assertEqual(columns["count"], "COUNT")
        self.assertIn("notes", headers)
        self.assertEqual(opener.requested_opens(rows[0], columns["count"]), 200)

        with self.assertRaisesRegex(ValueError, "count column"):
            opener.read_csv(
                io.StringIO(
                    "campaign name,Location,url\n"
                    "sample,MX,https://example.com\n"
                )
            )

    def test_count_must_be_a_positive_whole_number(self):
        for value in ("", "0", "-1", "1.5", "many"):
            with self.subTest(value=value), self.assertRaisesRegex(
                ValueError, "positive whole number"
            ):
                opener.requested_opens({"count": value}, "count")
        self.assertEqual(opener.requested_opens({"count": " 8 "}, "count"), 8)

    def test_reserved_output_columns_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "reserved output columns"):
            opener.read_csv(
                io.StringIO(
                    "campaign name,Location,url,count,successful_opens\n"
                    "sample,MX,https://example.com,2,old\n"
                )
            )

    def test_dynamic_worker_count(self):
        self.assertEqual(opener.parse_args(["--workers", "3"]).workers, 3)
        self.assertEqual(opener.parse_args(["--workers", "12"]).workers, 12)
        for value in ("0", "-2", "1.5"):
            with self.subTest(value=value), self.assertRaises(SystemExit):
                opener.parse_args(["--workers", value])

    def test_success_classification_includes_http_errors(self):
        for status in (200, 204, 301, 399):
            with self.subTest(status=status):
                self.assertTrue(opener.attempt_succeeded(capture_result(status)))
        for result in (
            capture_result(400),
            capture_result(403),
            capture_result(404),
            capture_result(500),
            capture_result("", "timeout", "timed out"),
            capture_result("", "error", "proxy failed"),
            capture_result("not-a-status"),
        ):
            with self.subTest(result=result):
                self.assertFalse(opener.attempt_succeeded(result))


class RepeatRowTests(unittest.IsolatedAsyncioTestCase):
    headers = ["campaign name", "Location", "url", "count", "notes"]
    columns = {
        "campaign name": "campaign name",
        "location": "Location",
        "url": "url",
        "count": "count",
    }

    def raw(self, count):
        return {
            "campaign name": "sample",
            "Location": "MX",
            "url": "https://example.com",
            "count": str(count),
            "notes": "keep me",
        }

    async def test_success_resets_consecutive_failure_streak(self):
        outcomes = iter(
            [
                capture_result(500),
                capture_result(404),
                capture_result(200),
                capture_result(403),
                capture_result(500),
                capture_result(502),
                capture_result(200),
            ]
        )
        calls = []

        async def check(*args, **kwargs):
            calls.append(kwargs)
            return next(outcomes)

        args = SimpleNamespace(workers=1, timeout=5, settle_seconds=0.1)
        with patch.object(opener.checker, "check_row", side_effect=check):
            result = await opener.repeat_row(
                object(), self.raw(10), self.headers, self.columns, {}, args, "mx"
            )

        self.assertEqual(result["attempted_opens"], 6)
        self.assertEqual(result["successful_opens"], 1)
        self.assertEqual(result["failed_opens"], 5)
        self.assertEqual(result["skipped_opens"], 4)
        self.assertEqual(result["stopped_early"], "yes")
        self.assertEqual(result["stop_reason"], "3 consecutive failures")
        self.assertEqual(result["notes"], "keep me")
        self.assertTrue(all(call["http_403_max_attempts"] == 1 for call in calls))

    async def test_all_successes_use_requested_dynamic_concurrency(self):
        active = peak = calls = 0

        async def check(*args, **kwargs):
            nonlocal active, peak, calls
            calls += 1
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.005)
            active -= 1
            return capture_result(200)

        args = SimpleNamespace(workers=3, timeout=5, settle_seconds=0.1)
        with patch.object(opener.checker, "check_row", side_effect=check):
            result = await opener.repeat_row(
                object(), self.raw(25), self.headers, self.columns, {}, args, "mx"
            )

        self.assertEqual(calls, 25)
        self.assertEqual(peak, 3)
        self.assertEqual(result["successful_opens"], 25)
        self.assertEqual(result["failed_opens"], 0)
        self.assertEqual(result["skipped_opens"], 0)
        self.assertEqual(result["stopped_early"], "no")

    async def test_cutoff_is_sticky_while_in_flight_attempts_finish(self):
        calls = 0

        async def check(*args, **kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            return capture_result(500)

        args = SimpleNamespace(workers=8, timeout=5, settle_seconds=0.1)
        with patch.object(opener.checker, "check_row", side_effect=check):
            result = await opener.repeat_row(
                object(), self.raw(200), self.headers, self.columns, {}, args, "mx"
            )

        self.assertLessEqual(calls, args.workers + opener.FAILURE_STREAK_LIMIT - 1)
        self.assertEqual(result["attempted_opens"], calls)
        self.assertEqual(result["failed_opens"], calls)
        self.assertEqual(result["skipped_opens"], 200 - calls)
        self.assertEqual(result["stopped_early"], "yes")

    async def test_invalid_count_returns_an_input_error_without_opening(self):
        args = SimpleNamespace(workers=8, timeout=5, settle_seconds=0.1)
        with patch.object(opener.checker, "check_row") as check:
            result = await opener.repeat_row(
                object(), self.raw("bad"), self.headers, self.columns, {}, args, "mx"
            )
        check.assert_not_called()
        self.assertEqual(result["last_result"], "input_error")
        self.assertEqual(result["attempted_opens"], 0)


@unittest.skipUnless(async_playwright, "Install Playwright and Chromium for browser tests")
class BrowserRepeatTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.pages = ThreadingHTTPServer(("127.0.0.1", 0), LocalPage)
        LocalProxy.target_port = cls.pages.server_port
        cls.proxy = ThreadingHTTPServer(("127.0.0.1", 0), LocalProxy)
        for server in (cls.pages, cls.proxy):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for server in (cls.proxy, cls.pages):
            server.shutdown()
            server.server_close()

    async def asyncSetUp(self):
        self.playwright = await async_playwright().start()
        self.browser = await self.playwright.chromium.launch(headless=True)

    async def asyncTearDown(self):
        await self.browser.close()
        await self.playwright.stop()

    async def test_403_is_one_open_per_attempt_and_stops_after_three(self):
        path = "/forbidden-always"
        with LocalPage.lock:
            LocalPage.request_counts[path] = 0
        LocalProxy.usernames.clear()
        headers = ["campaign name", "Location", "url", "count"]
        columns = {
            "campaign name": "campaign name",
            "location": "Location",
            "url": "url",
            "count": "count",
        }
        raw = {
            "campaign name": "blocked",
            "Location": "MX",
            "url": f"http://campaign.test{path}",
            "count": "10",
        }
        config = {
            "server": f"http://127.0.0.1:{self.proxy.server_port}",
            "username": "test-user",
            "password": "test-password",
        }
        args = SimpleNamespace(workers=1, timeout=5, settle_seconds=0.1)

        result = await opener.repeat_row(
            self.browser, raw, headers, columns, config, args, "mx"
        )

        self.assertEqual(result["successful_opens"], 0)
        self.assertEqual(result["failed_opens"], 3)
        self.assertEqual(result["skipped_opens"], 7)
        self.assertEqual(result["last_http_status"], 403)
        with LocalPage.lock:
            self.assertEqual(LocalPage.request_counts[path], 3)
        self.assertEqual(len(LocalProxy.usernames), 3)

    async def test_run_writes_counts_for_each_country_and_preserves_columns(self):
        LocalProxy.usernames.clear()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.csv"
            output = Path(directory) / "output.csv"
            source.write_text(
                "campaign name,Location,url,count,notes\n"
                'multi,"MX CA",http://campaign.test/final,2,keep me\n'
            )
            args = SimpleNamespace(
                input=str(source), output=str(output), workers=2,
                timeout=5, settle_seconds=0.1,
            )
            environment = {
                "BRIGHTDATA_USERNAME": "test-user",
                "BRIGHTDATA_PASSWORD": "test-password",
                "BRIGHTDATA_HOST": "127.0.0.1",
                "BRIGHTDATA_PORT": str(self.proxy.server_port),
            }
            with patch.dict(os.environ, environment):
                await opener.run(args)

            with output.open(encoding="utf-8-sig", newline="") as target:
                results = list(csv.DictReader(target))

        self.assertEqual(len(results), 2)
        self.assertEqual({row["proxy_country"] for row in results}, {"mx", "ca"})
        self.assertEqual({row["successful_opens"] for row in results}, {"2"})
        self.assertEqual({row["failed_opens"] for row in results}, {"0"})
        self.assertEqual({row["skipped_opens"] for row in results}, {"0"})
        self.assertEqual({row["notes"] for row in results}, {"keep me"})
        self.assertEqual(len(LocalProxy.usernames), 4)


class RunValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_input_writes_complete_output_header(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.csv"
            output = Path(directory) / "output.csv"
            source.write_text("campaign name,Location,url,count\n")
            args = SimpleNamespace(
                input=str(source), output=str(output), workers=8,
                timeout=5, settle_seconds=0.1,
            )
            await opener.run(args)
            with output.open(encoding="utf-8-sig", newline="") as target:
                self.assertEqual(
                    next(csv.reader(target)),
                    ["campaign name", "Location", "url", "count"]
                    + opener.OUTPUT_COLUMNS,
                )

    async def test_input_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.csv"
            source.write_text(
                "campaign name,Location,url,count\n"
                "sample,MX,https://example.com,2\n"
            )
            args = SimpleNamespace(
                input=str(source), output=str(source), workers=8,
                timeout=5, settle_seconds=0.1,
            )
            with self.assertRaisesRegex(ValueError, "different files"):
                await opener.run(args)


if __name__ == "__main__":
    unittest.main()
