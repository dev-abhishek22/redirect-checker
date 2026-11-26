import argparse
import asyncio
import csv
import math
import os
import re
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

OUTPUT_COLUMNS = ["proxy_country", "final_url", "http_status", "redirected", "result", "error"]
HTTP_403_MAX_ATTEMPTS = 3
COUNTRY_ALIASES = {
    "uae": "ae",
    "united arab emirates": "ae",
    "uk": "gb",
    "united kingdom": "gb",
    "usa": "us",
    "united states": "us",
    "australia": "au",
    "saudi arabia": "sa",
    "saudiarabia": "sa",
    "south africa": "za",
    "mexico": "mx",
    "poland": "pl",
    "canada": "ca",
    "india": "in",
    "germany": "de",
    "france": "fr",
    "hungary": "hu",
    "estonia": "ee",
    "greece": "gr",
    "bulgaria": "bg",
    "austria": "at",
    "brazil": "br",
    "spain": "es",
    "sweden": "se",
    "ireland": "ie",
    "italy": "it",
    "portugal": "pt",
    "romania": "ro",
    "colombia": "co",
}


def country_code(location):
    value = " ".join(location.casefold().split())
    value = COUNTRY_ALIASES.get(value, value)
    if not re.fullmatch(r"[a-z]{2}", value):
        raise ValueError(
            f"Unknown location {location!r}; use a two-letter country code"
        )
    return value


def location_targets(location):
    words = re.split(r"[\s,;/|]+", location.strip().casefold())
    targets, index = [], 0
    while index < len(words):
        for size in range(min(4, len(words) - index), 0, -1):
            name = " ".join(words[index:index + size])
            if name in COUNTRY_ALIASES or (size == 1 and re.fullmatch(r"[a-z]{2}", name)):
                targets.append(country_code(name))
                index += size
                break
        else:
            targets.append(words[index])
            index += 1
    return list(dict.fromkeys(targets))


def create_proxy(location, config):
    return {
        "server": config["server"],
        "username": f"{config['username']}-country-{country_code(location)}"
        f"-session-{uuid.uuid4().hex}",
        "password": config["password"],
    }


def error_message(exc):
    message = str(exc)
    for name in ("BRIGHTDATA_USERNAME", "BRIGHTDATA_PASSWORD"):
        secret = os.getenv(name)
        if secret:
            message = message.replace(secret, "[redacted]")
    return " ".join(message.split())[:500]


def read_csv(source):
    reader = csv.DictReader(source)
    headers = reader.fieldnames or []
    normalized = [name.strip().casefold().replace("_", " ") for name in headers]
    if len(normalized) != len(set(normalized)):
        raise ValueError("CSV column names must be unique")
    if not {"campaign name", "location", "url"}.issubset(normalized):
        raise ValueError("CSV needs columns: campaign name, Location, url")
    if set(normalized) & {name.replace("_", " ") for name in OUTPUT_COLUMNS}:
        raise ValueError("Input CSV already contains reserved output columns")
    columns = dict(zip(normalized, headers))
    return headers, columns, list(reader)


def read_input(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        return read_csv(source)


async def follow_redirects(page, url, settle_seconds, result):
    state = {"request": None, "response": None, "loading": False, "ready": False,
             "error": "", "activity": time.monotonic()}

    def is_main(request):
        return request.is_navigation_request() and request.frame == page.main_frame

    def on_request(request):
        if is_main(request):
            state.update(
                request=request, response=None, loading=True, error="", activity=time.monotonic()
            )

    def on_response(response):
        if is_main(response.request) and response.request == state["request"]:
            state["response"] = response
            state["activity"] = time.monotonic()

    def on_frame(frame):
        if frame == page.main_frame:
            if urlsplit(frame.url).scheme not in {"http", "https"}:
                return
            if not state["loading"] and frame.url == result["final_url"]:
                return
            response = state["response"]
            if state["loading"]:
                if not (response and response.url.split("#", 1)[0]
                        == frame.url.split("#", 1)[0]):
                    if result["final_url"]:
                        result["final_url"] = frame.url
                    return
                result["http_status"] = response.status
                state["ready"] = False
            result["final_url"] = frame.url
            state["loading"] = False
            state["activity"] = time.monotonic()

    def on_ready():
        if not state["loading"] and page.url == result["final_url"]:
            state["ready"] = True
            if urlsplit(page.url).hostname == urlsplit(url).hostname:
                state["activity"] = time.monotonic()

    def on_failed(request):
        if is_main(request) and request == state["request"]:
            state.update(
                error=f"Navigation failed for {request.url}: "
                      f"{request.failure or 'No response'}",
                loading=False,
                activity=time.monotonic(),
            )

    listeners = {
        "request": on_request,
        "response": on_response,
        "domcontentloaded": on_ready,
        "framenavigated": on_frame,
        "requestfailed": on_failed,
    }
    for event, handler in listeners.items():
        page.on(event, handler)
    try:
        try:
            await page.goto(url, wait_until="commit", timeout=0)
        except Exception as exc:
            if state["request"] is None or page.is_closed():
                raise
            if not state["error"] and "net::ERR_ABORTED" not in str(exc):
                state["error"] = str(exc)

        while True:
            if page.is_closed():
                raise RuntimeError("Browser page closed before navigation completed")
            quiet = time.monotonic() - state["activity"] >= settle_seconds
            if quiet and state["error"]:
                raise RuntimeError(state["error"])
            if (quiet and not state["loading"] and result["final_url"]
                    and isinstance(result["http_status"], int)
                    and (state["ready"] or urlsplit(result["final_url"]).hostname
                         != urlsplit(url).hostname)):
                result["result"] = "opened"
                return
            await asyncio.sleep(0.1)
    finally:
        if state["loading"] and state["request"]:
            result["error"] = f"Waiting for {state['request'].url}"
        for event, handler in listeners.items():
            page.remove_listener(event, handler)


async def check_row(
    browser,
    raw,
    headers,
    columns,
    config,
    args,
    location=None,
    http_403_max_attempts=HTTP_403_MAX_ATTEMPTS,
):
    result = {name: raw.get(name) or "" for name in headers}
    result.update(proxy_country="", final_url="", http_status="", redirected="",
                  result="error", error="")
    context = page = None

    async def open_link():
        nonlocal context, page
        if raw.get(None):
            raise ValueError("Extra CSV values; quote fields containing commas")
        url = result[columns["url"]].strip()
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(
                "URL must start with http:// or https:// and include a hostname"
            )
        selected_location = result[columns["location"]] if location is None else location
        result["proxy_country"] = country_code(selected_location)
        for attempt in range(http_403_max_attempts):
            result.update(final_url="", http_status="", redirected="",
                          result="error", error="")
            proxy = create_proxy(result["proxy_country"], config)
            context = await browser.new_context(proxy=proxy)
            page = await context.new_page()
            await follow_redirects(page, url, args.settle_seconds, result)
            if result["http_status"] != 403 or attempt == http_403_max_attempts - 1:
                return
            with suppress(Exception):
                await context.close()
            context = page = None

    try:
        await asyncio.wait_for(open_link(), timeout=args.timeout)
    except asyncio.TimeoutError:
        waiting = result["error"]
        result.update(
            result="timeout",
            error=error_message(
                f"Check timed out after {args.timeout:g} seconds"
                + (f"; {waiting}" if waiting else "")
                + ("; final_url is the last page reached" if result["final_url"]
                   else "; no page was reached")
            ),
        )
    except Exception as exc:
        result.update(result="error", error=error_message(exc))
    finally:
        if result["final_url"]:
            result["redirected"] = (
                "yes" if result["final_url"] != result[columns["url"]].strip() else "no"
            )
        if context:
            with suppress(Exception):
                await context.close()
    return result


async def run(args, on_result=None):
    load_dotenv(Path(__file__).resolve().with_name(".env"), override=False)
    source, output = Path(args.input).resolve(), Path(args.output).resolve()
    if source == output or (output.exists() and source.samefile(output)):
        raise ValueError("Input and output must be different files")
    headers, columns, rows = read_input(source)
    output.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        with output.open("w", encoding="utf-8-sig", newline="") as target:
            csv.DictWriter(target, fieldnames=headers + OUTPUT_COLUMNS).writeheader()
        print(f"No data rows; wrote headers to {output}")
        return

    for name in ("BRIGHTDATA_USERNAME", "BRIGHTDATA_PASSWORD"):
        if not os.getenv(name):
            raise ValueError(f"Set {name} in .env or export it before running")
    config = {
        "server": f"http://{os.getenv('BRIGHTDATA_HOST', 'brd.superproxy.io')}:"
        f"{os.getenv('BRIGHTDATA_PORT', '44445')}",
        "username": os.environ["BRIGHTDATA_USERNAME"],
        "password": os.environ["BRIGHTDATA_PASSWORD"],
    }
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise RuntimeError(
            "Install Playwright first: python -m pip install playwright"
        ) from None

    checks = [(raw, location) for raw in rows
              for location in location_targets(raw.get(columns["location"]) or "")]
    work = iter(enumerate(checks, start=1))
    completed = 0
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            with output.open("w", encoding="utf-8-sig", newline="") as target:
                writer = csv.DictWriter(target, fieldnames=headers + OUTPUT_COLUMNS)
                writer.writeheader()
                target.flush()

                async def worker():
                    nonlocal completed
                    for number, (raw, location) in work:
                        result = await check_row(
                            browser, raw, headers, columns, config, args, location=location
                        )
                        writer.writerow(result)
                        target.flush()
                        completed += 1
                        if on_result is not None:
                            on_result(completed, len(checks), result)
                        print(
                            f"[{number}/{len(checks)}] {result[columns['campaign name']]} "
                            f"({result['proxy_country'] or location}): "
                            f"{result['result']} (HTTP {result['http_status'] or 'unknown'})",
                            flush=True,
                        )

                tasks = [
                    asyncio.create_task(worker())
                    for _ in range(min(args.workers, len(checks)))
                ]
                try:
                    await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await browser.close()
    print(f"Finished {len(checks)} checks for {len(rows)} input rows. Results: {output}")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Check CSV links through country-targeted Bright Data proxies. Python 3.10+."
    )
    parser.add_argument("--input", default="link.csv", help="Input CSV path (default: link.csv)")
    parser.add_argument(
        "--output", default="redirect_results.csv", help="Output CSV path"
    )
    parser.add_argument(
        "--workers", "--concurrency", type=int, choices=(4, 8), default=4
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=90,
        help="Maximum seconds per country check (default: 90)",
    )
    parser.add_argument(
        "--settle-seconds",
        type=float,
        default=15,
        help="Seconds without main-page navigation (default: 15)",
    )
    args = parser.parse_args(argv)
    if (
        not all(math.isfinite(v) for v in (args.timeout, args.settle_seconds))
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
        print(f"Error: {error_message(exc)}", file=sys.stderr)
        sys.exit(1)
