# CSV redirect checker

A Python 3.10+ redirect checker with a terminal command and a local browser page
for CSV uploads. It opens campaign URLs through Bright Data country proxies,
with 4 or 8 concurrent workers. Each row gets its own isolated browser context
and sticky proxy session. It uses Playwright, python-dotenv, and Streamlit.

## Setup

Run these commands from this folder. Use Python 3.10 or newer; the example uses
the Python 3.12 available on your computer.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m playwright install chromium
```

Put the credentials for your Bright Data proxy zone in `.env` next to
`redirect_checker.py`:

```dotenv
BRIGHTDATA_USERNAME='brd-customer-YOUR_CUSTOMER-zone-YOUR_ZONE'
BRIGHTDATA_PASSWORD='YOUR_PROXY_PASSWORD'
```

Use the **base username**, without country or session suffixes. The zone must
support country targeting and sticky sessions. The script automatically loads
this `.env` file even when started from another folder. Variables already exported
in your shell take precedence. You do not need to source `.env`. Optional variables
`BRIGHTDATA_HOST` and `BRIGHTDATA_PORT` override `brd.superproxy.io:44445`.

## Upload a file in your browser

From this folder, install the requirements (including the new Streamlit interface)
and start the local page:

```sh
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m streamlit run app.py --server.address 127.0.0.1
```

Open **http://localhost:8501** if your browser does not open automatically.

1. Upload a **UTF-8 CSV** with `campaign name`, `Location`, and `url` columns.
   The page includes a downloadable example. Export Excel files as CSV first.
2. Review the preview and choose 4 or 8 workers. Adjust the timeout and redirect
   wait if needed; the wait must be shorter than the timeout.
3. Click **Start redirect check**. The page shows progress as country checks finish.
4. Click **Download results CSV** when the run finishes.

The page uses the same `.env` credentials and redirect logic as the terminal
script. Each run uses temporary input/output files, so your existing `link.csv`
and `redirect_results.csv` are not overwritten. Extra input columns are preserved.
Invalid CSV headers and empty uploads are caught before starting. Bad URLs and
unknown locations are recorded as row errors while other checks continue.

Keep the page open until the run finishes and download the results before
refreshing or closing it. Results stay available during widget changes; replacing
the upload with a different file clears the previous download. If a run fails
after saving rows, those completed rows can still be downloaded. Stop the local
server with Ctrl+C in the terminal.

The interface uses Streamlit's [file uploader](https://docs.streamlit.io/develop/api-reference/widgets/st.file_uploader)
and [download button](https://docs.streamlit.io/develop/api-reference/widgets/st.download_button).

## Run in the terminal

`link.csv` contains your campaign list and is the default input. `input.csv`
contains the original seven samples.

```sh
python redirect_checker.py --input link.csv --output redirect_results.csv --workers 4
```

For eight workers, change `--workers 4` to `--workers 8`. For slow campaigns:

```sh
python redirect_checker.py --input link.csv --workers 8 --timeout 120 --settle-seconds 20
```

The defaults are a 90-second timeout per country check and a 15-second window
without another main-page navigation. The starting page is allowed to finish
parsing and run its redirect scripts. After navigation leaves the starting host,
slow scripts and analytics do not need to finish before the URL can be recorded.
Input headers are case-insensitive; `campaign_name` is also accepted. Location
can be a two-letter ISO country code or one of the names in `COUNTRY_ALIASES`.
`UAE` maps to `ae`; `SA` means Saudi Arabia; South Africa is `ZA`.
Multiple countries in one Location cell produce one check per country, with the
original cell preserved and the selected code written to `proxy_country`.
`Europe` is a region; it produces a location error instead of guessing a country.

## Open each link repeatedly

`repeat_link_opener.py` uses the same browser, redirect handling, country proxy,
and fresh sticky-session selection as the redirect checker. Add a positive whole
number `count` column to the CSV:

```csv
campaign name,Location,url,count
tiendaPanini_MX/MM/Admitad_cm cravewraps,MX,https://scouthubs.com/category-1/tiendaPanini_MX_cravewrap/top,200
```

Then run:

```sh
python repeat_link_opener.py --input link.csv --output repeat_results.csv --workers 8
```

`--workers` is dynamic and accepts any positive whole number; it defaults to 8.
The `count` applies independently to every country produced by the Location cell.
Each logical attempt uses one new browser context and one fresh proxy session.

An attempt succeeds only when the browser reaches an HTTP 2xx or 3xx page.
HTTP 4xx/5xx responses, timeouts, invalid input, proxy errors, and navigation
errors are failures. A success resets the failure streak. As soon as three
failures finish consecutively, no new attempts are scheduled for that link and
the script moves to the next link after already-running workers finish. Those
in-flight results are included in the totals, so a concurrent run can record
more than three failures before stopping.

The repeat results preserve every input column and add:

| Column | Meaning |
| --- | --- |
| `proxy_country` | Country code selected for the repeated check |
| `requested_opens` | Target copied from the validated `count` value |
| `attempted_opens` | Opens that actually finished |
| `successful_opens` | Attempts that reached an HTTP 2xx or 3xx page |
| `failed_opens` | All other completed attempts |
| `skipped_opens` | Remaining opens skipped after the failure limit |
| `stopped_early` | `yes` when some requested opens were skipped |
| `stop_reason` | Reason remaining opens were skipped |
| `last_final_url` | Final URL from the last attempt to finish |
| `last_http_status` | HTTP status from the last attempt to finish |
| `last_result` | Normalized `opened`, `failed`, or `input_error` outcome |
| `last_error` | Failure detail for the last attempt, when applicable |

## Results

The output preserves all input columns and adds:

| Column | Meaning |
| --- | --- |
| `proxy_country` | Country code requested from the proxy for this check |
| `final_url` | Last URL actually reached by the main browser page; blank if none was reached |
| `http_status` | Response status for the document at `final_url`; blank if none was reached |
| `redirected` | `yes` if the final URL differs from the input URL, otherwise `no`; blank if none was reached |
| `result` | `opened`, `timeout`, or `error` |
| `error` | Reason for a timeout or connection/input error; blank for opened rows |

`opened` means a main-page destination responded and no further navigation was
observed during the quiet window. HTTP, JavaScript, and meta-refresh redirects
are followed by the browser. HTTP 200 means that page responded successfully;
it does not prove that an affiliate link reached the intended merchant.
A 403 or 404 still has a destination URL, so it is recorded as `opened` with its
actual HTTP status. Read that status separately from the capture result.
When a destination responds with HTTP 403, the checker makes up to three total
attempts, using a fresh browser context and proxy session for each attempt. The
three attempts share the check's timeout. If all attempts return 403, the final
result remains `opened` with HTTP 403. Other HTTP statuses are not retried.

Results are written and flushed as rows finish, **in completion order**. One
failed row does not stop the others. Ctrl+C keeps previously saved rows.
Running again overwrites the selected output file. Input and output must differ.

The timeout includes context setup and navigation observation; browser cleanup
can take additional time. A timeout can still have a final URL and HTTP status:
these belong to the last document reached while another redirect was pending.
A later connection failure also preserves the previous document's URL/status
and names the failed request in `error`. Timeouts name the pending URL when
another navigation is still loading. A check with no response keeps both
fields blank.

This checks the main page only. Popups and iframe destinations are excluded.
It does not verify an expected merchant, detect every CAPTCHA, or confirm the
proxy's exit country. Redirects scheduled beyond the quiet window can be missed;
increase both timing options if needed. Images and scripts remain enabled.

## Local verification

After installing Playwright and Chromium, run:

```sh
python -m unittest discover -s . -p 'test*.py' -v
```

The browser tests use a local HTTP server and a local authenticated proxy.
They do not need Bright Data credentials or open the campaign links.

The CLI test also checks automatic `.env` loading from another working directory
and verifies that exported credentials take precedence over `.env` values.
The interface tests cover CSV validation, settings validation, partial downloads,
results retained across page reruns, and a full upload run against the local proxy.

References: [Playwright proxy configuration](https://playwright.dev/python/docs/network),
[Bright Data sticky sessions](https://docs.brightdata.com/api-reference/proxy/rotate_ips).
