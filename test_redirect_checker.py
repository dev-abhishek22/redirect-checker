import asyncio
import base64
import csv
import io
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from urllib.error import HTTPError

import redirect_checker as checker

try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright = None


class LocalPage(BaseHTTPRequestHandler):
    lock = threading.Lock()
    active = peak_active = 0
    request_counts = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        with self.lock:
            LocalPage.request_counts[path] = LocalPage.request_counts.get(path, 0) + 1
            request_count = LocalPage.request_counts[path]
        status, body, headers = 200, "<h1>Landing page</h1>", {}
        if path == "/http":
            status, headers = 302, {"Location": "/final"}
        elif path == "/to-error":
            status, headers = 302, {"Location": "/error"}
        elif path == "/blocked-dom":
            body = '<script src="/slow-script"></script><h1>Reached</h1>'
        elif path == "/merchant-slow":
            status, headers = 302, {"Location": "http://merchant.test/blocked-dom"}
        elif path == "/delayed-parser":
            body = ('<script src="/slow-script"></script>'
                    '<script>location.href="http://merchant.test/final"</script>')
        elif path == "/slow-script":
            time.sleep(2)
            body = "/* slow asset */"
        elif path == "/javascript":
            body = "<script>setTimeout(() => location.href='/final', 100)</script>"
        elif path == "/immediate":
            body = "<script>location.replace('/final')</script>"
        elif path == "/meta":
            body = '<meta http-equiv="refresh" content="0; url=/final">'
        elif path == "/late":
            body = "<script>setTimeout(() => location.href='/final', 650)</script>"
        elif path == "/loop":
            body = "<script>setTimeout(() => location.reload(), 60)</script>"
        elif path == "/history-loop":
            body = "<script>setInterval(() => history.replaceState({}, '', location.href), 40)</script>"
        elif path == "/history-pending":
            body = ("<script>setInterval(() => history.replaceState({}, '', location.href), 40);"
                    "setTimeout(() => location.href='/slow', 80)</script>")
        elif path == "/broken":
            body = "<script>setTimeout(() => location.href='/drop', 100)</script>"
        elif path == "/drop":
            self.connection.close()
            self.close_connection = True
            return
        elif path == "/error":
            status, body = 404, "<h1>Not found</h1>"
        elif path == "/forbidden-twice":
            status = 403 if request_count < 3 else 200
        elif path == "/forbidden-always":
            status = 403
        elif path == "/slow":
            time.sleep(2)
        elif path == "/delay":
            with self.lock:
                LocalPage.active += 1
                LocalPage.peak_active = max(LocalPage.peak_active, LocalPage.active)
            time.sleep(0.3)
            with self.lock:
                LocalPage.active -= 1
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/javascript" if path == "/slow-script"
                         else "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


class LocalProxy(BaseHTTPRequestHandler):
    usernames = set()
    lock = threading.Lock()
    target_port = 0

    def log_message(self, *args):
        pass

    def do_GET(self):
        auth = self.headers.get("Proxy-Authorization", "")
        if not auth.startswith("Basic "):
            self.send_response(407)
            self.send_header("Proxy-Authenticate", 'Basic realm="local-test"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        username, password = base64.b64decode(auth[6:]).decode().split(":", 1)
        if password != "test-password":
            self.send_error(403)
            return
        with self.lock:
            self.usernames.add(username)
        target = urlsplit(self.path)
        if target.hostname not in {"campaign.test", "merchant.test"}:
            self.send_error(403)
            return
        url = f"http://127.0.0.1:{self.target_port}{target.path}"
        if target.query:
            url += f"?{target.query}"
        try:
            try:
                response = build_opener(ProxyHandler({}), NoRedirects()).open(Request(url), timeout=5)
            except HTTPError as exc:
                response = exc
            with response:
                data = response.read()
                self.send_response(response.status)
                for name in ("Content-Type", "Location"):
                    if response.headers.get(name):
                        self.send_header(name, response.headers[name])
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
        except Exception:
            self.close_connection = True


class InputTests(unittest.TestCase):
    def test_sample_country_names_and_saudi_arabia(self):
        self.assertEqual(checker.country_code(" UAE "), "ae")
        self.assertEqual(checker.country_code("SA"), "sa")
        self.assertEqual(checker.country_code("South Africa"), "za")
        self.assertEqual(checker.country_code("Hungary"), "hu")
        self.assertEqual(checker.country_code("Estonia"), "ee")
        self.assertEqual(checker.country_code("Saudiarabia"), "sa")
        self.assertEqual(checker.country_code("Greece"), "gr")
        self.assertEqual(checker.country_code("Brazil"), "br")

    def test_multiple_countries_and_regions(self):
        self.assertEqual(checker.location_targets("US DE IT ES"), ["us", "de", "it", "es"])
        self.assertEqual(checker.location_targets("Canada, Germany; Canada"), ["ca", "de"])
        self.assertEqual(checker.location_targets("United States / South Africa"), ["us", "za"])
        self.assertEqual(checker.location_targets("germany Hungary India Poland Portugal Romania Europe"),
                         ["de", "hu", "in", "pl", "pt", "ro", "europe"])

    def test_headers_aliases_and_duplicate_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.csv"
            path.write_text("campaign_name,LOCATION,url,notes\na,CA,https://example.com,keep me\n")
            headers, columns, rows = checker.read_input(path)
            self.assertEqual(columns["campaign name"], "campaign_name")
            self.assertIn("notes", headers)
            self.assertEqual(rows[0]["notes"], "keep me")
            path.write_text("campaign name,Location,url,URL\na,CA,x,y\n")
            with self.assertRaisesRegex(ValueError, "unique"):
                checker.read_input(path)

    def test_input_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.csv"
            content = "campaign name,Location,url\na,CA,https://example.com\n"
            path.write_text(content)
            args = checker.parse_args(["--input", str(path), "--output", str(path)])
            with self.assertRaisesRegex(ValueError, "different files"):
                asyncio.run(checker.run(args))
            self.assertEqual(path.read_text(), content)


@unittest.skipUnless(async_playwright, "Install Playwright and Chromium for browser tests")
class BrowserTests(unittest.IsolatedAsyncioTestCase):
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
        self.config = {"server": f"http://127.0.0.1:{self.proxy.server_port}",
                       "username": "test-user", "password": "test-password"}
        self.headers = ["campaign name", "Location", "url"]
        self.columns = dict(zip(("campaign name", "location", "url"), self.headers))
        self.args = SimpleNamespace(timeout=5, settle_seconds=0.3)

    async def asyncTearDown(self):
        await self.browser.close()
        await self.playwright.stop()

    async def check(self, path, location="CA"):
        raw = {"campaign name": "test", "Location": location,
               "url": f"http://campaign.test{path}"}
        return await checker.check_row(self.browser, raw, self.headers,
                                       self.columns, self.config, self.args)

    async def test_http_javascript_immediate_and_meta_redirects(self):
        for path in ("/http", "/javascript", "/immediate", "/meta", "/final"):
            with self.subTest(path=path):
                result = await self.check(path, "UAE")
                self.assertEqual(result["result"], "opened", result)
                self.assertEqual(result["final_url"], "http://campaign.test/final")
                self.assertEqual(result["http_status"], 200)
                self.assertEqual(result["error"], "")
                self.assertEqual(result["proxy_country"], "ae")
                self.assertEqual(result["redirected"], "no" if path == "/final" else "yes")

    async def test_http_error_and_failed_later_redirect(self):
        for path in ("/error", "/to-error"):
            with self.subTest(path=path):
                missing = await self.check(path)
                self.assertEqual(missing["result"], "opened", missing)
                self.assertEqual(missing["http_status"], 404)
                self.assertEqual(missing["final_url"], "http://campaign.test/error")
                self.assertEqual(missing["error"], "")
        broken = await self.check("/broken")
        self.assertEqual(broken["result"], "error", broken)
        self.assertEqual(broken["http_status"], 200, broken)
        self.assertEqual(broken["final_url"], "http://campaign.test/broken", broken)
        self.assertIn("/drop", broken["error"])
        failed = await self.check("/drop")
        self.assertEqual(failed["result"], "error", failed)
        self.assertEqual(failed["final_url"], "", failed)
        self.assertEqual(failed["http_status"], "", failed)

    async def test_403_retries_at_most_three_times_with_fresh_proxy_sessions(self):
        for path, expected_status in (("/forbidden-twice", 200),
                                      ("/forbidden-always", 403)):
            with self.subTest(path=path):
                with LocalPage.lock:
                    LocalPage.request_counts[path] = 0
                LocalProxy.usernames.clear()
                result = await self.check(path)
                self.assertEqual(result["result"], "opened", result)
                self.assertEqual(result["http_status"], expected_status, result)
                with LocalPage.lock:
                    self.assertEqual(LocalPage.request_counts[path], 3)
                self.assertEqual(len(LocalProxy.usernames), 3)

        with LocalPage.lock:
            LocalPage.request_counts["/error"] = 0
        LocalProxy.usernames.clear()
        result = await self.check("/error")
        self.assertEqual(result["http_status"], 404, result)
        with LocalPage.lock:
            self.assertEqual(LocalPage.request_counts["/error"], 1)
        self.assertEqual(len(LocalProxy.usernames), 1)

    async def test_response_is_captured_before_slow_scripts_finish(self):
        self.args.timeout, self.args.settle_seconds = 1, 0.2
        result = await self.check("/merchant-slow")
        self.assertEqual(result["result"], "opened", result)
        self.assertEqual(result["http_status"], 200)
        self.assertEqual(result["final_url"], "http://merchant.test/blocked-dom")

    async def test_starting_page_can_finish_its_redirect_scripts(self):
        self.args.timeout, self.args.settle_seconds = 4, 0.2
        result = await self.check("/delayed-parser")
        self.assertEqual(result["result"], "opened", result)
        self.assertEqual(result["http_status"], 200)
        self.assertEqual(result["final_url"], "http://merchant.test/final")

    async def test_unchanged_history_updates_do_not_delay_capture(self):
        self.args.timeout, self.args.settle_seconds = 1, 0.2
        result = await self.check("/history-loop")
        self.assertEqual(result["result"], "opened", result)
        self.assertEqual(result["http_status"], 200)
        self.assertEqual(result["final_url"], "http://campaign.test/history-loop")

    async def test_pending_redirect_preserves_last_document_and_names_waiting_url(self):
        self.args.timeout, self.args.settle_seconds = 0.8, 0.3
        result = await self.check("/history-pending")
        self.assertEqual(result["result"], "timeout", result)
        self.assertEqual(result["http_status"], 200, result)
        self.assertEqual(result["final_url"], "http://campaign.test/history-pending")
        self.assertIn("Waiting for http://campaign.test/slow", result["error"])

    async def test_late_redirect_and_loop_cannot_complete_at_timeout(self):
        self.args.timeout, self.args.settle_seconds = 1.4, 0.9
        late = await self.check("/late")
        self.assertEqual(late["result"], "timeout", late)
        self.assertEqual(late["http_status"], 200)
        self.assertEqual(late["final_url"], "http://campaign.test/final")
        self.args.timeout, self.args.settle_seconds = 0.8, 0.3
        loop = await self.check("/loop")
        self.assertEqual(loop["result"], "timeout", loop)

    async def test_cli_loads_project_env_and_preserves_exported_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            project, working = Path(directory) / "project", Path(directory) / "elsewhere"
            project.mkdir()
            working.mkdir()
            script = project / "redirect_checker.py"
            script.write_text(Path(checker.__file__).read_text())
            source, output = project / "input.csv", project / "output.csv"
            source.write_text("campaign name,Location,url\n"
                              "env-check,CA,http://campaign.test/final\n")
            (working / ".env").write_text("BRIGHTDATA_PASSWORD=wrong-working-directory\n")
            environment = {key: value for key, value in os.environ.items()
                           if not key.startswith("BRIGHTDATA_")
                           and key != "PYTHON_DOTENV_DISABLED"}
            for exported in (False, True):
                with self.subTest(exported_password=exported):
                    password = "wrong-file-password" if exported else "test-password"
                    (project / ".env").write_text(
                        "BRIGHTDATA_USERNAME='test-user'\n"
                        f"BRIGHTDATA_PASSWORD='{password}'\n"
                        "BRIGHTDATA_HOST=127.0.0.1\n"
                        f"BRIGHTDATA_PORT={self.proxy.server_port}\n")
                    child_environment = environment.copy()
                    if exported:
                        child_environment["BRIGHTDATA_PASSWORD"] = "test-password"
                    process = await asyncio.create_subprocess_exec(
                        sys.executable, str(script), "--input", str(source),
                        "--output", str(output), "--settle-seconds", "0.1",
                        cwd=working, env=child_environment,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                    try:
                        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=15)
                    finally:
                        if process.returncode is None:
                            process.kill()
                            await process.wait()
                    self.assertEqual(process.returncode, 0, stderr.decode())
                    with output.open(encoding="utf-8-sig", newline="") as target:
                        results = list(csv.DictReader(target))
                    self.assertEqual(len(results), 1)
                    self.assertEqual(results[0]["result"], "opened", stdout.decode())
                    self.assertEqual(results[0]["final_url"], "http://campaign.test/final")

    async def test_parallel_workers_country_proxies_and_bad_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            source, output = Path(directory) / "input.csv", Path(directory) / "output.csv"
            countries = ["UAE", "AU", "SA", "MX", "PL", "CA", "CA"]
            with source.open("w", newline="") as target:
                writer = csv.writer(target)
                writer.writerow(self.headers)
                for index, country in enumerate(countries):
                    writer.writerow([f"campaign-{index}", country, "http://campaign.test/delay"])
                writer.writerow(["bad-url", "CA", "not a url"])
                writer.writerow(["bad-location", "Unknown", "http://campaign.test/final"])
            args = checker.parse_args(["--input", str(source), "--output", str(output),
                                       "--workers", "8", "--settle-seconds", "0.3"])
            LocalPage.peak_active = 0
            LocalProxy.usernames.clear()
            progress = []
            with patch.dict(os.environ, {
                "BRIGHTDATA_USERNAME": "test-user", "BRIGHTDATA_PASSWORD": "test-password",
                "BRIGHTDATA_HOST": "127.0.0.1", "BRIGHTDATA_PORT": str(self.proxy.server_port),
            }):
                await checker.run(args, on_result=lambda done, total, row: progress.append(
                    (done, total, row["campaign name"])
                ))
            with output.open(encoding="utf-8-sig", newline="") as target:
                results = {row["campaign name"]: row for row in csv.DictReader(target)}
            self.assertEqual(len(results), 9)
            self.assertEqual([item[0] for item in progress], list(range(1, 10)))
            self.assertEqual({item[1] for item in progress}, {9})
            self.assertEqual({item[2] for item in progress}, set(results))
            self.assertEqual(results["bad-url"]["result"], "error")
            self.assertEqual(results["bad-location"]["result"], "error")
            for index in range(7):
                self.assertEqual(results[f"campaign-{index}"]["result"], "opened")
            self.assertGreaterEqual(LocalPage.peak_active, 2)
            self.assertEqual(len(LocalProxy.usernames), 7)
            for country in ("ae", "au", "sa", "mx", "pl", "ca"):
                self.assertTrue(any(f"-country-{country}-session-" in user
                                    for user in LocalProxy.usernames))

    async def test_browser_upload_runs_checks_and_keeps_download(self):
        try:
            from streamlit.testing.v1 import AppTest
        except ImportError:
            self.skipTest("Install Streamlit for the upload interface test")

        data = ("campaign name,Location,url,notes\n"
                "multi,Canada Germany,http://campaign.test/http,keep me\n"
                "bad-url,CA,not a URL,also keep\n").encode()
        uploaded = SimpleNamespace(name="campaigns.csv", getvalue=lambda: data)

        def use_app():
            with patch("streamlit.file_uploader", return_value=uploaded), patch.dict(os.environ, {
                "BRIGHTDATA_USERNAME": "test-user", "BRIGHTDATA_PASSWORD": "test-password",
                "BRIGHTDATA_HOST": "127.0.0.1", "BRIGHTDATA_PORT": str(self.proxy.server_port),
            }):
                app = AppTest.from_file(
                    str(Path(checker.__file__).with_name("app.py")), default_timeout=20
                ).run()
                app.number_input[1].set_value(0.2)
                app.button[0].click().run(timeout=20)
                self.assertFalse(app.exception)
                self.assertEqual(len(app.error), 0)
                download = app.session_state["run_result"]["csv"]
                results = list(csv.DictReader(io.StringIO(download.decode("utf-8-sig"))))
                self.assertEqual(len(results), 3)
                opened = [row for row in results if row["result"] == "opened"]
                self.assertEqual({row["proxy_country"] for row in opened}, {"ca", "de"})
                self.assertEqual({row["final_url"] for row in opened}, {"http://campaign.test/final"})
                self.assertEqual({row["notes"] for row in opened}, {"keep me"})
                self.assertEqual([metric.value for metric in app.metric], ["2", "0", "1"])
                app.run()
                self.assertEqual(app.session_state["run_result"]["csv"], download)
                self.assertFalse(app.exception)

        await asyncio.to_thread(use_app)

    async def test_cancel_keeps_completed_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            source, output = Path(directory) / "input.csv", Path(directory) / "output.csv"
            source.write_text("campaign name,Location,url\n"
                              "fast,CA,http://campaign.test/final\n"
                              "slow,CA,http://campaign.test/slow\n")
            args = checker.parse_args(["--input", str(source), "--output", str(output),
                                       "--settle-seconds", "0.3"])
            with patch.dict(os.environ, {
                "BRIGHTDATA_USERNAME": "test-user", "BRIGHTDATA_PASSWORD": "test-password",
                "BRIGHTDATA_HOST": "127.0.0.1", "BRIGHTDATA_PORT": str(self.proxy.server_port),
            }):
                task = asyncio.create_task(checker.run(args))
                try:
                    for _ in range(100):
                        await asyncio.sleep(0.05)
                        if output.exists() and "opened" in output.read_text():
                            break
                    else:
                        self.fail("A finished row was not flushed to the output")
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
            with output.open(encoding="utf-8-sig", newline="") as target:
                results = list(csv.DictReader(target))
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["campaign name"], "fast")
            self.assertEqual(results[0]["result"], "opened")

    async def test_each_country_is_checked_and_original_location_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            source, output = Path(directory) / "input.csv", Path(directory) / "output.csv"
            source.write_text("campaign name,Location,url\n"
                              "multi,Canada Germany Europe,http://campaign.test/final\n")
            args = checker.parse_args(["--input", str(source), "--output", str(output),
                                       "--settle-seconds", "0.1"])
            LocalProxy.usernames.clear()
            with patch.dict(os.environ, {
                "BRIGHTDATA_USERNAME": "test-user", "BRIGHTDATA_PASSWORD": "test-password",
                "BRIGHTDATA_HOST": "127.0.0.1", "BRIGHTDATA_PORT": str(self.proxy.server_port),
            }):
                await checker.run(args)
            with output.open(encoding="utf-8-sig", newline="") as target:
                results = list(csv.DictReader(target))
            self.assertEqual(len(results), 3)
            self.assertEqual({r["Location"] for r in results}, {"Canada Germany Europe"})
            opened = [r for r in results if r["result"] == "opened"]
            self.assertEqual({r["proxy_country"] for r in opened}, {"ca", "de"})
            errors = [r for r in results if r["result"] == "error"]
            self.assertEqual(len(errors), 1)
            self.assertIn("europe", errors[0]["error"])
            for country in ("ca", "de"):
                self.assertTrue(any(f"-country-{country}-session-" in user
                                    for user in LocalProxy.usernames))


if __name__ == "__main__":
    unittest.main()
