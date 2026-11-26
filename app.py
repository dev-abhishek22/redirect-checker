import asyncio
import csv
import hashlib
import io
import tempfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import streamlit as st

import redirect_checker as checker


SAMPLE_CSV = (
    "campaign name,Location,url\n"
    "Example campaign,US,https://example.com\n"
    'Multiple countries,"US DE",https://example.com\n'
)


def main():
    st.set_page_config(page_title="Redirect checker", page_icon="↗", layout="wide")
    st.title("Redirect checker")
    st.write("Upload your campaign CSV, check its redirects, and download the results.")
    st.caption("Checks use the Bright Data credentials in this project's .env file.")

    with st.expander("CSV format and example"):
        st.write(
            "Include campaign name, Location, and url columns. Extra columns are "
            "preserved. Use country codes such as US or IN; multiple countries "
            "in a Location cell create separate checks."
        )
        st.code(SAMPLE_CSV, language="csv")
        st.download_button(
            "Download example CSV", SAMPLE_CSV, "campaign_template.csv", "text/csv"
        )

    uploaded = st.file_uploader("Upload a campaign CSV", type=["csv"])
    if uploaded is None:
        st.session_state.pop("run_result", None)
        st.info("Choose a CSV file to get started.")
        return

    data = uploaded.getvalue()
    fingerprint = hashlib.sha256(data).hexdigest()
    previous = st.session_state.get("run_result")
    if previous and previous["fingerprint"] != fingerprint:
        st.session_state.pop("run_result", None)

    try:
        headers, columns, rows = checker.read_csv(
            io.StringIO(data.decode("utf-8-sig"), newline="")
        )
    except (ValueError, UnicodeError, csv.Error) as exc:
        st.error(f"Cannot read this CSV: {checker.error_message(exc)}")
        st.caption("Export your file as a comma-separated CSV using UTF-8 encoding.")
        return

    total = sum(
        len(checker.location_targets(row.get(columns["location"]) or ""))
        for row in rows
    )
    st.success(f"{uploaded.name}: {len(rows)} input rows · {total} country checks")
    with st.expander("Preview uploaded rows", expanded=True):
        st.dataframe(
            [{name: row.get(name) or "" for name in headers} for row in rows[:20]],
            width="stretch",
        )
        if len(rows) > 20:
            st.caption("Showing the first 20 rows. All rows will be checked.")

    with st.form("check_settings"):
        worker_column, timeout_column, settle_column = st.columns(3)
        workers = worker_column.selectbox("Concurrent checks", [4, 8])
        timeout = timeout_column.number_input(
            "Timeout per check (seconds)", min_value=1.0, value=90.0, step=5.0
        )
        settle_seconds = settle_column.number_input(
            "Wait after last navigation (seconds)",
            min_value=0.1,
            value=15.0,
            step=1.0,
            help="Wait this long for another redirect before recording the destination.",
        )
        start = st.form_submit_button(
            "Start redirect check", type="primary", disabled=not rows
        )

    if not rows:
        st.warning("This file only has headers. Add campaign rows before starting.")

    if start:
        if not 0 < settle_seconds < timeout:
            st.error("The wait after last navigation must be less than the timeout.")
        else:
            st.session_state.pop("run_result", None)
            progress = st.progress(0.0, text=f"Starting {total} checks…")
            latest = st.empty()

            def on_result(completed, count, result):
                progress.progress(completed / count, text=f"{completed} of {count} checks finished")
                latest.text(
                    f"{result[columns['campaign name']]} "
                    f"({result['proxy_country'] or result[columns['location']]}): "
                    f"{result['result']} · HTTP {result['http_status'] or 'unknown'}"
                )

            with tempfile.TemporaryDirectory(prefix="redirect-checker-") as directory:
                source = Path(directory) / "input.csv"
                output = Path(directory) / "results.csv"
                source.write_bytes(data)
                args = SimpleNamespace(
                    input=str(source), output=str(output), workers=workers,
                    timeout=timeout, settle_seconds=settle_seconds,
                )
                run_error = ""
                try:
                    asyncio.run(checker.run(args, on_result=on_result))
                except Exception as exc:
                    run_error = checker.error_message(exc)
                if output.exists():
                    st.session_state["run_result"] = {
                        "fingerprint": fingerprint,
                        "csv": output.read_bytes(),
                        "error": run_error,
                    }
                elif run_error:
                    st.error(f"Check could not start: {run_error}")

    result = st.session_state.get("run_result")
    if result and result["fingerprint"] == fingerprint:
        finished = list(csv.DictReader(io.StringIO(result["csv"].decode("utf-8-sig"))))
        if result["error"]:
            st.error(f"Run stopped: {result['error']}. Completed rows can be downloaded below.")
        else:
            st.success(f"Finished {len(finished)} country checks. Your results are ready.")
        counts = Counter(row["result"] for row in finished)
        for column, name in zip(st.columns(3), ("opened", "timeout", "error")):
            column.metric(name.title(), counts[name])
        st.caption("Opened means a destination responded. Check its HTTP status separately.")
        st.download_button(
            "Download results CSV", result["csv"],
            "redirect_results.csv", "text/csv", type="primary",
        )
        st.dataframe(finished, width="stretch")
        st.caption("Download your results before refreshing or closing this page.")


if __name__ == "__main__":
    main()
