import csv
import io
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import redirect_checker as checker

try:
    from streamlit.testing.v1 import AppTest
except ImportError:
    AppTest = None


def upload(data):
    return SimpleNamespace(name="campaigns.csv", getvalue=lambda: data)


@unittest.skipUnless(AppTest, "Install Streamlit for interface tests")
class UploadTests(unittest.TestCase):
    def app(self):
        return AppTest.from_file(str(Path(__file__).with_name("app.py")), default_timeout=20)

    def test_bad_headers_and_encoding_cannot_start(self):
        for data in (b"url\nhttps://example.com\n", b"\xff\xfe"):
            with self.subTest(data=data), patch("streamlit.file_uploader", return_value=upload(data)):
                app = self.app().run()
                self.assertFalse(app.exception)
                self.assertIn("Cannot read this CSV", app.error[0].value)
                self.assertEqual(len(app.button), 0)

    def test_header_only_file_disables_start(self):
        with patch("streamlit.file_uploader", return_value=upload(b"campaign name,Location,url\n")):
            app = self.app().run()
            self.assertFalse(app.exception)
            self.assertTrue(app.button[0].disabled)
            self.assertIn("only has headers", app.warning[0].value)

    def test_invalid_wait_does_not_run_checker(self):
        data = b"campaign name,Location,url\nsample,US,https://example.com\n"
        with patch("streamlit.file_uploader", return_value=upload(data)), patch.object(checker, "run") as run:
            app = self.app().run()
            app.number_input[0].set_value(5.0)
            app.button[0].click().run()
            self.assertFalse(app.exception)
            self.assertIn("less than the timeout", app.error[0].value)
            run.assert_not_called()

    def test_partial_download_survives_rerun_and_clears_on_new_upload(self):
        data = b"campaign name,Location,url,notes\nsample,US,https://example.com,keep\n"

        async def interrupted_run(args, on_result):
            headers, columns, rows = checker.read_input(Path(args.input))
            result = dict(rows[0], proxy_country="us", final_url="https://example.com/final",
                          http_status=200, redirected="yes", result="opened", error="")
            with Path(args.output).open("w", encoding="utf-8-sig", newline="") as target:
                writer = csv.DictWriter(target, fieldnames=headers + checker.OUTPUT_COLUMNS)
                writer.writeheader()
                writer.writerow(result)
            on_result(1, 1, result)
            raise RuntimeError("Test interruption")

        with patch("streamlit.file_uploader", return_value=upload(data)), patch.object(
            checker, "run", side_effect=interrupted_run
        ) as run:
            app = self.app().run()
            app.button[0].click().run()
            self.assertFalse(app.exception)
            self.assertIn("Completed rows can be downloaded", app.error[0].value)
            result_bytes = app.session_state["run_result"]["csv"]
            saved = list(csv.DictReader(io.StringIO(result_bytes.decode("utf-8-sig"))))
            self.assertEqual(saved[0]["notes"], "keep")
            app.run()
            self.assertEqual(app.session_state["run_result"]["csv"], result_bytes)
            self.assertEqual(run.call_count, 1)

        with patch("streamlit.file_uploader", return_value=upload(data.replace(b"sample", b"new"))):
            app.run()
            self.assertNotIn("run_result", app.session_state)
            self.assertFalse(app.exception)


if __name__ == "__main__":
    unittest.main()
