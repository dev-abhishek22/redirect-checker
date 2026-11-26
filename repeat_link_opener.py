import argparse
import asyncio
import csv
import math
import os
import re
import sys
from pathlib import Path

from dotenv import load_dotenv

import redirect_checker as checker


FAILURE_STREAK_LIMIT = 3
OUTPUT_COLUMNS = [
    "proxy_country",
    "requested_opens",
    "attempted_opens",
    "successful_opens",
    "failed_opens",
    "skipped_opens",
    "stopped_early",
    "stop_reason",
    "last_final_url",
    "last_http_status",
    "last_result",
    "last_error",
]


def normalized_header(name):
    return name.strip().casefold().replace("_", " ")


def read_csv(source):
    headers, columns, rows = checker.read_csv(source)
    normalized = {normalized_header(name): name for name in headers}
    if "count" not in normalized:
        raise ValueError("CSV needs a count column containing the number of opens")

    reserved = {normalized_header(name) for name in OUTPUT_COLUMNS}
    conflicts = sorted(reserved.intersection(normalized))
    if conflicts:
        raise ValueError(
            "Input CSV already contains reserved output columns: "
            + ", ".join(conflicts)
        )

    columns["count"] = normalized["count"]
    return headers, columns, rows


def read_input(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        return read_csv(source)


def requested_opens(raw, count_column):
    value = (raw.get(count_column) or "").strip()
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise ValueError("count must be a positive whole number")
    return int(value)


def attempt_succeeded(result):
    try:
        status = int(result["http_status"])
    except (KeyError, TypeError, ValueError):
        return False
    return result.get("result") == "opened" and 200 <= status < 400


def attempt_failure_reason(result):
    if result.get("result") != "opened":
        return result.get("error") or result.get("result") or "Open failed"
    try:
        status = int(result["http_status"])
    except (KeyError, TypeError, ValueError):
        return "No HTTP response status"
    return f"HTTP {status}"


def empty_summary(raw, headers):
    result = {name: raw.get(name) or "" for name in headers}
    result.update(
        proxy_country="",
        requested_opens="",
        attempted_opens=0,
        successful_opens=0,
        failed_opens=0,
        skipped_opens="",
        stopped_early="no",
        stop_reason="",
        last_final_url="",
        last_http_status="",
        last_result="",
        last_error="",
    )
    return result


async def repeat_row(browser, raw, headers, columns, config, args, location=None):
    summary = empty_summary(raw, headers)
    try:
        target = requested_opens(raw, columns["count"])
    except Exception as exc:
        summary.update(last_result="input_error", last_error=checker.error_message(exc))
        return summary

    summary["requested_opens"] = target
    next_attempt = 1
    successful = failed = consecutive_failures = 0
    stop_scheduling = False
    last_attempt = None

    async def worker():
        nonlocal next_attempt, successful, failed, consecutive_failures
        nonlocal stop_scheduling, last_attempt

        while not stop_scheduling and next_attempt <= target:
            next_attempt += 1
            result = await checker.check_row(
                browser,
                raw,
                headers,
                columns,
                config,
                args,
                location=location,
                http_403_max_attempts=1,
            )
            last_attempt = result
            if result.get("proxy_country"):
                summary["proxy_country"] = result["proxy_country"]

            succeeded = attempt_succeeded(result)
            if succeeded:
                successful += 1
            else:
                failed += 1

            # Once the limit is reached, later in-flight completions are counted
            # but cannot restart scheduling for this URL.
            if not stop_scheduling:
                if succeeded:
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1
                    if consecutive_failures >= FAILURE_STREAK_LIMIT:
                        stop_scheduling = True

    tasks = [
        asyncio.create_task(worker())
        for _ in range(min(args.workers, target))
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    attempted = successful + failed
    skipped = target - attempted
    summary.update(
        attempted_opens=attempted,
        successful_opens=successful,
        failed_opens=failed,
        skipped_opens=skipped,
        stopped_early="yes" if skipped else "no",
        stop_reason=(
            f"{FAILURE_STREAK_LIMIT} consecutive failures" if skipped else ""
        ),
    )
    if last_attempt is not None:
        last_succeeded = attempt_succeeded(last_attempt)
        summary.update(
            last_final_url=last_attempt.get("final_url") or "",
            last_http_status=last_attempt.get("http_status") or "",
            last_result="opened" if last_succeeded else "failed",
            last_error="" if last_succeeded else attempt_failure_reason(last_attempt),
        )
    return summary


def proxy_config():
    for name in ("BRIGHTDATA_USERNAME", "BRIGHTDATA_PASSWORD"):
        if not os.getenv(name):
            raise ValueError(f"Set {name} in .env or export it before running")
    return {
        "server": f"http://{os.getenv('BRIGHTDATA_HOST', 'brd.superproxy.io')}:"
        f"{os.getenv('BRIGHTDATA_PORT', '44445')}",
        "username": os.environ["BRIGHTDATA_USERNAME"],
        "password": os.environ["BRIGHTDATA_PASSWORD"],
    }


async def run(args, on_result=None):
    load_dotenv(Path(__file__).resolve().with_name(".env"), override=False)
    source, output = Path(args.input).resolve(), Path(args.output).resolve()
    if source == output or (output.exists() and source.samefile(output)):
        raise ValueError("Input and output must be different files")

    headers, columns, rows = read_input(source)
    output.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = headers + OUTPUT_COLUMNS
    if not rows:
        with output.open("w", encoding="utf-8-sig", newline="") as target:
            csv.DictWriter(target, fieldnames=fieldnames).writeheader()
        print(f"No data rows; wrote headers to {output}")
        return

    config = proxy_config()
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise RuntimeError(
            "Install Playwright first: python -m pip install playwright"
        ) from None

    checks = [
        (raw, location)
        for raw in rows
        for location in checker.location_targets(raw.get(columns["location"]) or "")
    ]
    completed = 0
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            with output.open("w", encoding="utf-8-sig", newline="") as target:
                writer = csv.DictWriter(target, fieldnames=fieldnames)
                writer.writeheader()
                target.flush()

                for number, (raw, location) in enumerate(checks, start=1):
                    result = await repeat_row(
                        browser,
                        raw,
                        headers,
                        columns,
                        config,
                        args,
                        location=location,
                    )
                    writer.writerow(result)
                    target.flush()
                    completed += 1
                    if on_result is not None:
                        on_result(completed, len(checks), result)
                    print(
                        f"[{number}/{len(checks)}] "
                        f"{result[columns['campaign name']]} "
                        f"({result['proxy_country'] or location}): "
                        f"{result['successful_opens']} opened, "
                        f"{result['failed_opens']} failed, "
                        f"{result['skipped_opens'] or 0} skipped",
                        flush=True,
                    )
        finally:
            await browser.close()

    print(
        f"Finished {len(checks)} repeated checks for {len(rows)} input rows. "
        f"Results: {output}"
    )


def positive_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive whole number") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive whole number")
    return number


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=(
            "Open each CSV link repeatedly through country-targeted Bright Data "
            "proxies, stopping after three consecutive failures. Python 3.10+."
        )
    )
    parser.add_argument(
        "--input",
        default="link.csv",
        help="Input CSV path with a count column (default: link.csv)",
    )
    parser.add_argument(
        "--output", default="repeat_results.csv", help="Output CSV path"
    )
    parser.add_argument(
        "--workers",
        "--concurrency",
        type=positive_int,
        default=8,
        help="Maximum simultaneous opens for one link (default: 8)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=90,
        help="Maximum seconds per open (default: 90)",
    )
    parser.add_argument(
        "--settle-seconds",
        type=float,
        default=15,
        help="Seconds without main-page navigation (default: 15)",
    )
    args = parser.parse_args(argv)
    if (
        not all(math.isfinite(value) for value in (args.timeout, args.settle_seconds))
        or not 0 < args.settle_seconds < args.timeout
    ):
        parser.error("Use finite values with 0 < settle-seconds < timeout")
    return args


if __name__ == "__main__":
    try:
        asyncio.run(run(parse_args()))
    except KeyboardInterrupt:
        print("Stopped. Completed rows remain in the output CSV.", file=sys.stderr)
        sys.exit(130)
    except Exception as exc:
        print(f"Error: {checker.error_message(exc)}", file=sys.stderr)
        sys.exit(1)
