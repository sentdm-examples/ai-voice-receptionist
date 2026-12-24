<p align="center">
  <img src="docs/banner.svg" alt="AI voice receptionist: an after hours maintenance line that triages tenant calls, logs a work order and texts the ticket number" width="100%">
</p>

# AI voice receptionist

An after hours maintenance line for property managers. A tenant calls a Sent number. The assistant says it is an AI, asks four safety questions, logs a work order with an urgency and texts the ticket number through the Sent API. An emergency is put through to the on-call number. Sent does speech to text and text to speech, a language model of your choice drives the conversation, and the app enforces the safety and triage rules in code, so a prompt change cannot remove them.

The same code runs in two modes. Always on (Render, Docker): the app connects out to Sent. Serverless (Vercel): Sent connects in to the app for each call.

<p>
  <a href="https://github.com/sentdm-examples/ai-voice-receptionist/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/sentdm-examples/ai-voice-receptionist/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Python 3.12" src="https://img.shields.io/badge/Python-3.12-3776ab?logo=python&logoColor=white">
  <img alt="mypy strict" src="https://img.shields.io/badge/mypy-strict-2a6db2.svg">
  <img alt="sentdm 0.57.0" src="https://img.shields.io/badge/sentdm-0.57.0-266df0.svg">
  <img alt="sentdm-voice-agents 0.2.0" src="https://img.shields.io/badge/sentdm--voice--agents-0.2.0-266df0.svg">
  <img alt="License MIT" src="https://img.shields.io/badge/license-MIT-green.svg">
</p>

Key Sent integration files:

- [`receptionist/voice.py`](receptionist/voice.py) connects with the Voice Agents SDK and maps call events to the conversation.
- [`receptionist/voice_server.py`](receptionist/voice_server.py) serves `/voice/ws`; [`receptionist/handshake.py`](receptionist/handshake.py) verifies the signed handshake.
- [`receptionist/sentclient.py`](receptionist/sentclient.py) is the only module that imports the Sent SDK.
- [`receptionist/webhooks.py`](receptionist/webhooks.py) and [`receptionist/verify.py`](receptionist/verify.py) verify and apply `call.*` and message events once.
- [`receptionist/webcall.py`](receptionist/webcall.py) and [`receptionist/cli.py`](receptionist/cli.py) cover the browser call token and the setup commands (agent, number, webhook, templates, `doctor`).

**Contents:** [Demo](#demo) · [How it works](#how-it-works) · [Choose where to run it](#choose-where-to-run-it) · [Tenant rules](#tenant-rules) · [Quick start](#quick-start) · [Screenshots](#screenshots) · [Configuration](#configuration) · [API](#api) · [Project layout](#project-layout) · [Deploy](#deploy) · [Testing](#testing) · [FAQ](#faq)

Other docs: [features and failure behavior](docs/features.md), [going live](docs/going-live.md), [security](docs/security.md), [contributing](CONTRIBUTING.md).

## Demo

<p align="center">
  <img src="docs/demo.gif" alt="A scroll through the admin page with its stats, readiness card, call list and work orders, then a ticket and a call transcript" width="800">
</p>

The recording scrolls through the admin page of the deployed app after a real emergency call on 2026-12-09: the dashboard, the ticket and the call transcript. There is no audio of the call.

`python -m receptionist.cli chat` plays a pretend call with your model key. It does not connect to Sent and sends no texts.

```text
$ python -m receptionist.cli chat
Receptionist: Thank you for calling Cedar Court Apartments. This is the AI maintenance assistant. What is wrong?
You: The kitchen sink is leaking
Receptionist: (the model answers here, starting with the safety questions)
```

## How it works

In always on mode the app holds one WebSocket open to Sent. In serverless mode Sent opens one WebSocket to the app for each call. Either way Sent answers on a bound number, sends the caller's speech as text, and speaks the text the app sends back.

![Sequence of one call](docs/flow.svg)

1. A tenant dials a bound number and Sent sends `session.start`. In serverless mode Sent first opens a WebSocket to `/voice/ws` and signs the handshake with the agent's signing secret. Sent closes it after `session.end`.
2. The app says the greeting, which names the property company and says the caller is talking to an AI. The assistant asks the four safety questions one at a time. Each `user.said` frame becomes a model turn.
3. The model answers with text and tool calls. The app runs the tools, which enforce the rules, and returns plain text results.
4. `report_issue` writes the work order in one transaction, applies the triage rules and the duplicate window, and sends the ticket text with an idempotency key built from the ticket number and revision.
5. A yes to a safety question, or a rule with the action `transfer`, puts the call through to the on-call number. The action `alert` texts the on-call number and leaves the call alone.
6. The model says goodbye and calls `end_call`. The `hangup` tool runs after the goodbye has played.
7. Sent posts `call.*` and message events to the webhook, which update the call log and the text status.

| Part | File |
| --- | --- |
| Sent connection, one task per call | `receptionist/voice.py` (always on), `receptionist/voice_server.py` (serverless), `receptionist/calls.py` |
| Conversation engine | `receptionist/conversation.py` |
| Tools and their rules | `receptionist/tools.py`, `receptionist/workorders.py`, `receptionist/office_messages.py`, `receptionist/schedule.py` |
| Language model clients | `receptionist/llm.py`, `receptionist/providers.py` |
| System prompt | `receptionist/prompt.txt`, `receptionist/prompt.py` |
| Ticket texts | `receptionist/sms.py`, `receptionist/sentclient.py`, `receptionist/templates/` |
| Webhooks and call log | `receptionist/webhooks.py`, `receptionist/calllog.py`, `receptionist/messages.py` |
| Admin page and API | `receptionist/api.py`, `receptionist/static/` |
| Readiness checks | `receptionist/readiness.py` |
| Browser call | `receptionist/webcall.py`, `receptionist/static/js/webcall.js`, `receptionist/static/vendor/sent-voice-client/` |

Stack: Python 3.12 with one asyncio loop, FastAPI and uvicorn, static HTML with plain JavaScript modules, `sentdm-voice-agents==0.2.0` (text session, voice `emma`, language `en-US`), `sentdm==0.57.0`, SQLAlchemy 2 on SQLite or Postgres, and `httpx` clients for the Anthropic Messages API and any OpenAI compatible endpoint.

## Choose where to run it

`VOICE_MODE` selects how a call reaches the app. The engine, tools, admin page and webhook are the same in both modes.

| | Always on | Serverless |
| --- | --- | --- |
| Where | Render, Docker or any machine that keeps a process running | Vercel |
| `VOICE_MODE` | `connect`, the default | `serve`, the default on Vercel |
| Who opens the WebSocket | The app connects out to Sent and holds it | Sent dials the app, one WebSocket to `/voice/ws` for each call |
| Public address for calls | Not needed | Required: an `https` address on a public host |
| Database | SQLite or Postgres | Postgres, because a function keeps no files |
| Longest call | `MAX_CALL_SECONDS`, 600 by default | 270 by default. A function stops after 300 seconds on Hobby and 800 on Pro |
| Instances | One | As many as the traffic needs |
| Agent record at Sent | No `websocket_url` | A `websocket_url` and a signing secret |
| Create the agent with | `python -m receptionist.cli agent create` | `python -m receptionist.cli agent create --websocket-url wss://YOUR-PROJECT.vercel.app/voice/ws` |

## Tenant rules

The rules live in code and do not depend on the prompt. [docs/features.md](docs/features.md) lists the rest of the behavior and what happens when something fails.

- The assistant asks four safety questions first: gas smell, carbon monoxide alarm, water near an outlet or the breaker box, fire, smoke or sparking. `report_issue` refuses a report that lacks one of the four answers as a real true or false.
- Any yes makes the work order an emergency and puts the call through to the on-call number, whatever category or urgency the model chose. When an argument of the report is refused, the transfer still happens.
- `ON_CALL_SCHEDULE` sets one on-call number per weekday, such as `Mon-Thu:+12125550100; Fri-Sun:+12125550101`, with the same day syntax as `BUSINESS_HOURS`. Each weekday may appear once and each number needs the full international form. The app refuses to start on a malformed entry and names it. A day without an entry uses `ON_CALL_NUMBER`. Calls from 00:00 to 05:59 in `BUSINESS_TIMEZONE` count for the previous weekday's shift, because that shift started the evening before, and calls from 06:00 onward count for the current weekday. The same number is used for a transfer, the emergency transfer in the tools and an urgent ticket alert.
- `MAINTENANCE_RULES` holds entries of the form `Category label:urgency:action`, separated by semicolons. The urgency is `emergency`, `urgent` or `routine`. The action is `transfer`, `alert` or `next_day`, and an emergency always transfers. The app refuses to start on a malformed entry and names it.
- `transfer` puts the call through after one short safety line. `alert` texts the on-call number through the `work_order_alert` template. `next_day` leaves the ticket for the office.
- Without an on-call number for the day an emergency goes to the front desk while the office is open, and is otherwise logged and flagged. If the transfer does not connect, or the caller hangs up while it rings, the ticket stays and is flagged `needs_office`.
- The Sent agent must list the front desk and every on-call number as transfer targets. `agent create` and `agent update` set them, and `doctor` warns when one is missing.
- A second report from the same number for the same unit and category inside `DUPLICATE_WINDOW_MINUTES` (120 by default) joins the open ticket, with no new ticket and no new text.
- A tenant reads only the tickets of the number they call from. `check_my_request` takes no argument, and no tool accepts a ticket number. The only phone number that a tool accepts is the optional callback note of `report_issue`, and it is never used to look up a ticket.
- The ticket text and every status text go to the caller ID, never to a number that the model supplies. A caller with a hidden number gets no text, and the assistant reads the ticket number aloud. `report_issue` takes an optional `callback_phone` that is checked as E.164 and kept as a note for the office. It is shown on the admin page, receives no text and is not in the on-call alert, which shows the ticket, unit, category, description and the caller ID. The unit allows only letters, digits, spaces, `#` and `-`, so it cannot carry a link. The ticket text uses `work_order_confirmation`, once per ticket revision. A failed text stays on the work order, and the admin page offers a resend.
- One caller ID can make `MAX_TICKETS_PER_NUMBER_PER_HOUR` new tickets in an hour (5 by default). Past that, `report_issue` refuses with a plain message and sends no text, and an emergency is still logged and put through. Calls with a hidden caller ID share one count. A repeat report that joins an open ticket does not count.
- A status change in the admin page (open, in progress, scheduled, resolved, cancelled) starts a new revision and sends `work_order_update` once.
- `BUSINESS_HOURS` decide when a caller with a request that is not about repairs can be put through to `FRONT_DESK_NUMBER`. Hours use the form `mon-fri 09:00-17:00; sat 09:00-13:00`.
- A caller who wants the office about leasing, rent or a complaint can leave a message when the office is closed or nobody picks up. `leave_message` stores it as a message record with a reference such as `MSG-2001`, the caller's name, a topic (`leasing`, `rent`, `complaint` or `other`), the text (1 to 600 characters) and an optional callback number. The tool is offered at every hour, and the office reads the message on the next business day. The admin page lists messages and marks them open or handled.
- A message is always kept under the caller ID of the call, because the tool has no argument for it. The callback number is checked as E.164, kept as a note for the office and never texted, and `leave_message` sends no text at all. No tool reads a message back, so a caller cannot read what another number left. One caller ID can leave `MAX_MESSAGES_PER_NUMBER_PER_HOUR` messages in an hour (5 by default), and calls with a hidden caller ID share one count.

Sample defaults, to be replaced with the rules of the real company (set them in `MAINTENANCE_RULES`, with `BUSINESS_HOURS`, `FRONT_DESK_NUMBER` and `ON_CALL_NUMBER`):

| Category | Urgency | Action |
| --- | --- | --- |
| Gas smell or carbon monoxide alarm | emergency | transfer |
| Fire, smoke or sparking | emergency | transfer |
| Active flooding | emergency | transfer |
| No heat | urgent | alert |
| Lockout | urgent | alert |
| Appliance or fixture | routine | next_day |
| Clogged sink or toilet | routine | next_day |
| Pests | routine | next_day |

## Quick start

Needs Python 3.12, a Sent account with phone calls enabled (see [docs/going-live.md](docs/going-live.md)), a voice number, an SMS sender and a language model key. The webhook is optional for a first try in always on mode, because the app connects out to Sent.

```bash
git clone https://github.com/sentdm-examples/ai-voice-receptionist.git
cd ai-voice-receptionist
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

1. Edit `.env` and set `SENT_DM_API_KEY`, `LLM_API_KEY` (with `LLM_PROVIDER` when the key is not an Anthropic key), `BUSINESS_NAME`, `ON_CALL_NUMBER`, `FRONT_DESK_NUMBER` and an `ADMIN_PASSWORD` of at least 10 characters.
2. Create the voice agent. The command saves `SENT_VOICE_AGENT_ID` to `.env`.

   ```bash
   python -m receptionist.cli agent create
   ```

3. Bind a voice number to the agent. `python -m receptionist.cli number list` shows the numbers of the account.

   ```bash
   python -m receptionist.cli number bind +12125550123
   ```

4. Start the app with `python -m receptionist`.
5. Open http://localhost:8000, sign in and click Call in the Call from your browser card. Allow the microphone when the browser asks.

The terminal prints `connected to voice.sent.dm` when the agent is ready. A new binding can take up to an hour to route calls. `python -m receptionist.cli doctor` reports the state of every part, including whether the number can take a browser call.

A browser call goes out as the agent's voice number and costs a few cents per leg. The ticket text then goes to that number, which cannot receive texts, so Sent reports a routing error. Set `BROWSER_CALL_TEXT_NUMBER` to a phone you control to receive the text instead. [docs/going-live.md](docs/going-live.md#trying-a-browser-call) lists the details, including that an emergency dials `ON_CALL_NUMBER` for real.

### Webhook and templates

The webhook needs a public HTTPS address (a tunnel works in development). It adds call events and text statuses to the admin page. The templates are required for ticket texts, which are blocked until Sent approves them.

```bash
python -m receptionist.cli templates
python -m receptionist.cli webhook register https://your-address.example.com
python -m receptionist.cli doctor
```

`templates` creates `work_order_confirmation`, `work_order_update` and `work_order_alert` and submits them for review. A template that exists as a draft, for example because Sent refused the first submission, is submitted again. Run the command once more after a rate limit message. `webhook register` saves `SENT_DM_WEBHOOK_SECRET` to `.env` with owner-only permissions. Restart the app after it. An account that created `work_order_alert` earlier must recreate it, see [Existing deployments](#existing-deployments).

When `doctor` shows that the number routes to the agent, call it from any phone. The terminal prints `INFO sentdm_voice_agents connected to voice.sent.dm`, then `INFO receptionist Call call_... started from +1 *** *** 0100.`

## Screenshots

The screenshots and the recording come from the deployed admin page after a real emergency call on 2026-12-09. The page masks numbers in its lists.

The Messages section is not in the recording. `python scripts/seed_demo.py` seeds three simulated messages for it.

<table>
  <tr>
    <td width="33%"><img src="docs/screenshots/overview.png" alt="Admin dashboard with call counts, open work orders, emergencies, the readiness card and the work order list"></td>
    <td width="33%"><img src="docs/screenshots/work-orders.png" alt="The work order list with urgency, status, text delivery and a needs the office badge on each ticket"></td>
    <td width="33%"><img src="docs/screenshots/work-order-detail.png" alt="A work order dialog with the description, the safety answers, the status buttons and the text history"></td>
  </tr>
  <tr>
    <td>Counts, readiness card and work orders.</td>
    <td>Urgency, status and text delivery, with a badge when the office has to step in.</td>
    <td>A ticket with its safety answers, text history and status buttons.</td>
  </tr>
  <tr>
    <td width="33%"><img src="docs/screenshots/call-details.png" alt="Call details with a transcript of the conversation and the tool calls the assistant made"></td>
    <td width="33%"><img src="docs/screenshots/sign-in.png" alt="The admin sign-in page with a password field"></td>
    <td width="33%"></td>
  </tr>
  <tr>
    <td>A call with its transcript, tool calls and Sent events.</td>
    <td>The sign-in page.</td>
    <td></td>
  </tr>
</table>

To open the same page locally, run `python scripts/seed_demo.py --db /tmp/demo.db`, then the same command with `--serve` (port 8000, `--port` changes it). The password is `preview-only`. The script refuses to overwrite an existing database file.

## Configuration

Every setting is an environment variable, and [.env.example](.env.example) lists the same variables. A value in the environment overrides `.env`, and an empty value counts as unset.

| Variable | Meaning |
| --- | --- |
| `SENT_DM_API_KEY` | The Sent API key. It authenticates the WebSocket and the REST calls. |
| `SENT_DM_WEBHOOK_SECRET` | The signing secret of the webhook. `webhook register` saves it. |
| `SENT_SANDBOX` | `true` makes Sent validate texts without delivering them. `false` by default. |
| `SENT_BASE_URL`, `SENT_VOICE_URL` | Optional: other addresses for the Sent REST API and the voice service. Empty uses the SDK default. |
| `SENT_VOICE_AGENT_ID`, `SENT_VOICE_AGENT_NAME` | The voice agent that this app serves, which `agent create` saves, and optionally the name it gives the agent. |
| `SENT_VOICE_SIGNING_SECRET` | `serve` mode: the signing secret of the agent, which Sent shows once. `agent create --websocket-url` saves it. |
| `VOICE_MODE` | `connect`, the default, or `serve`. In `serve` mode Sent dials this app and the app opens no connection. It is `serve` on Vercel unless set. |
| `VOICE_NAME`, `VOICE_LANGUAGE` | The voice of the assistant and its language. `emma` and `en-US` by default. |
| `PUBLIC_BASE_URL` | `serve` mode, optional: the public address of the app, so `doctor` can compare it with the `websocket_url` of the agent. |
| `BUSINESS_NAME` | The property company the assistant speaks for, 2 to 40 characters. `Cedar Court Apartments` by default. Tenants hear it, so set your own. |
| `BUSINESS_TIMEZONE` | The time zone of the office hours. `America/New_York` by default. |
| `BUSINESS_HOURS` | The office hours, such as `mon-fri 09:00-17:00; sat 09:00-13:00`. |
| `CLOSED_DATES` | Comma separated dates when the office is closed, such as `2026-12-25`. |
| `DEFAULT_COUNTRY_CODE` | The country code for numbers that a caller says without one. `+1` by default. |
| `FRONT_DESK_NUMBER` | The E.164 number of the office, for requests that are not about maintenance and as the fallback when there is no on-call number. |
| `ON_CALL_NUMBER` | The E.164 number that emergencies are put through to and that urgent tickets are texted to, and the fallback for days without an `ON_CALL_SCHEDULE` entry. |
| `ON_CALL_SCHEDULE` | Optional weekday on-call numbers, such as `Mon-Thu:+12125550100; Fri-Sun:+12125550101`. Each weekday may appear once and each number must be a full international number. Calls from 00:00 to 05:59 in `BUSINESS_TIMEZONE` count for the previous weekday's shift, because that shift started the evening before, and calls from 06:00 onward count for the current weekday. |
| `BROWSER_CALL_TEXT_NUMBER` | Optional E.164 number that receives the ticket texts of a call from the admin page, which has no caller phone. Empty by default, so the text goes to the caller ID and fails. Leave it empty in production. Only a call whose caller ID is the voice number that was called uses it, and a real caller is always texted at their own caller ID. |
| `MAINTENANCE_RULES` | The triage rules, as `Category label:urgency:action` entries separated by semicolons. The sample defaults are in [Tenant rules](#tenant-rules). |
| `DUPLICATE_WINDOW_MINUTES` | How long a second report for the same unit and category joins the open ticket. 120 by default. |
| `MAX_TICKETS_PER_NUMBER_PER_HOUR` | The most new tickets that one caller ID can make in an hour, from 1 to 100. 5 by default. Past it `report_issue` refuses and sends no text, and an emergency is still put through. |
| `MAX_MESSAGES_PER_NUMBER_PER_HOUR` | The most messages that one caller ID can leave for the office in an hour, from 1 to 100. 5 by default. Past it `leave_message` refuses and saves nothing. Calls with a hidden caller ID share one count. No text is sent for a message. |
| `GREETING` | Optional: the first sentence of the call. It should say that the caller is talking to an AI, and `doctor` warns when it does not. |
| `MAX_TURNS` | The most turns in one call. 40 by default. |
| `MAX_CALL_SECONDS` | The longest call. 600 in `connect` mode and 270 in `serve` mode when empty. |
| `MAX_CONCURRENT_CALLS` | The most calls at once for one instance. 5 by default. |
| `MAX_UTTERANCE_CHARS` | The longest caller utterance that is sent to the model. 500 by default. |
| `CALL_RETENTION_DAYS` | How many days to keep ended calls, with their transcripts and events. 0 by default, which keeps everything. 3650 at most. |
| `SILENCE_SECONDS` | How long a caller can be silent before the assistant asks if they are still there. 20 by default. |
| `FILLER_SECONDS` | How long the model can take before the assistant says "One moment." 4 by default. |
| `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL` | `anthropic` or `openai`, the key, the model and an optional compatible base URL. |
| `LLM_TIMEOUT_SECONDS`, `LLM_MAX_RETRIES` | The total time budget for one model answer and the retries for transient errors. 12 and 2 by default. |
| `LLM_BREAKER_THRESHOLD`, `LLM_BREAKER_COOLDOWN_SECONDS` | Consecutive outages (1 to 20) that open the model circuit breaker, and seconds (0 to 600) before a probe runs. 3 and 30 by default. |
| `TEMPLATE_WORK_ORDER`, `TEMPLATE_WORK_ORDER_UPDATE`, `TEMPLATE_WORK_ORDER_ALERT` | The names of the ticket text, the status update text and the on-call alert text. |
| `ADMIN_PASSWORD` | Locks the admin page and its API. At least 10 characters. The app refuses to start with a shorter or an empty one, except for a local run where `HOST` is `127.0.0.1`, `::1` or `localhost`, outside Vercel and outside `serve` mode. There an empty password leaves the page open and the app warns. |
| `TRUST_PROXY` | The number of proxies in front of the app, such as `1`, so the login lockout and the secure cookie use the forwarded address. Empty means none, except on Vercel, where it is `1` unless set. A value that is set wins, so `0` switches it off. Set it only when a proxy overwrites `X-Forwarded-For` and `X-Forwarded-Proto`, because the app believes them. |
| `DATABASE_URL` | Postgres URL. SQLite in `data/` when empty. `POSTGRES_URL` and `POSTGRES_URL_NON_POOLING` are read when it is empty, and `postgres://` and `postgresql://` addresses with `?sslmode=require` work. |
| `POSTGRES_URL`, `POSTGRES_URL_NON_POOLING` | Fallbacks for `DATABASE_URL`, which Vercel sets when a Postgres database is connected. |
| `VERCEL`, `VERCEL_URL`, `VERCEL_PROJECT_PRODUCTION_URL`, `VERCEL_BRANCH_URL` | Set by Vercel. `VERCEL` makes `serve` the default mode, and the address variables tell the app and `doctor` which host names are its own. Do not set them by hand. |
| `HOST`, `PORT` | The address and port of the web server. `127.0.0.1` and `8000` by default, and `0.0.0.0` in the Docker image. |

## API

| Endpoint | Purpose |
| --- | --- |
| `POST /webhooks/sent` | Signed Sent events. |
| `GET /healthz` | Liveness. |
| `GET /` and `GET /login` | The admin page and its sign-in page. |
| `GET /sw.js` | The service worker of the voice client, served from the site root. |
| `WebSocket /voice/ws` | The call that Sent dials in serverless mode. Needs the signed handshake, and answers `401` before the upgrade when it fails. |
| `GET /api/config` | Public business name, time zone, sandbox flag, hours and front desk. |
| `GET /api/admin/session` | Whether the browser holds a valid admin session. |
| `POST /api/admin/login`, `POST /api/admin/logout` | Start and end the admin session. |
| `GET /api/admin/summary` | Counts: calls today, active calls, open work orders, open messages, open emergencies, tickets that need the office and failed texts. |
| `GET /api/admin/readiness` | The readiness checks. |
| `GET /api/admin/web-call` | Whether a browser call is possible, the number it calls and the reason when it is not. |
| `POST /api/admin/web-call/token` | A short-lived voice token as plain text for the browser, limited to 10 requests a minute. |
| `GET /api/admin/calls`, `GET /api/admin/calls/{id}` | Calls and one transcript, with the work orders and messages of that call. |
| `GET /api/admin/work-orders`, `GET /api/admin/work-orders/{ticket}` | Work orders sorted by urgency and then newest, and one detail. |
| `POST /api/admin/work-orders/{ticket}/status` | Sets the status and sends the status update text. |
| `POST /api/admin/work-orders/{ticket}/resend-text` | Sends a failed ticket text again. |
| `GET /api/admin/messages`, `GET /api/admin/messages/{reference}` | Messages that callers left for the office, open ones first and then the newest, and one detail with the full text. |
| `POST /api/admin/messages/{reference}/status` | Sets a message to `open` or `handled`. Sends no text. |

```bash
curl -X POST http://localhost:8000/api/admin/login -H 'content-type: application/json' -d '{"password":"..."}' -c jar
curl -b jar http://localhost:8000/api/admin/work-orders
```

## Project layout

```text
ai-voice-receptionist/
├── app.py                         The entry point that Vercel loads, in serve mode
├── vercel.json                    Vercel function settings: duration and files to include
├── .vercelignore                  Files that Vercel does not upload
├── render.yaml                    Render blueprint
├── Dockerfile                     The image for Render or Docker
├── docker-entrypoint.sh           Starts the app in the container
├── pyproject.toml                 Package, dependencies and tool settings
├── .env.example                   Every setting with its default
├── receptionist/                  The app: engine, tools, rules, Sent clients, webhooks, admin API
│   ├── static/                    Admin page
│   │   ├── index.html             The dashboard with the work order and message lists and dialogs
│   │   ├── login.html             The sign-in page
│   │   ├── css/app.css            Styles
│   │   ├── js/                    Dashboard, calls, work orders, messages, readiness and browser call modules
│   │   └── vendor/
│   │       └── sent-voice-client/ The pinned Sent voice client bundle, its licenses and sw.js
│   ├── templates/                 The three ticket text templates
│   ├── voice.py                   The connection that the app opens to Sent in always on mode
│   ├── voice_server.py            The /voice/ws route that Sent dials in serverless mode
│   ├── handshake.py               Handshake verification, replay guard and the websocket_url check
│   ├── vercel.py                  Builds the app for Vercel and explains a bad setting
│   ├── webcall.py                 Picks the number for a browser call and mints its token
│   ├── workorders.py              Work orders: tickets, duplicates, status changes, own number access
│   ├── office_messages.py         Office messages: the record a caller leaves for the office, status, hourly limit
│   ├── schedule.py                Office hours, closed dates and the triage rules
│   └── prompt.txt                 The system prompt of the maintenance line
├── tests/                         pytest suite with a fake call, a fake model and stand-in servers
├── scripts/
│   ├── lint_prose.py              The prose check
│   └── seed_demo.py               Sample data and a demo server for the screenshots
└── docs/                          Features, security, going live, assets
```

## Deploy

Pick the mode first, as described in [Choose where to run it](#choose-where-to-run-it).

| Where | Mode | Needs |
| --- | --- | --- |
| Render or Docker, always on | `VOICE_MODE=connect` | A process that keeps running, one instance |
| Vercel, serverless | `VOICE_MODE=serve` | Postgres and a public `https` address |

<p>
  <a href="https://render.com/deploy?repo=https://github.com/sentdm-examples/ai-voice-receptionist"><img src="https://render.com/images/deploy-to-render-button.svg" alt="Deploy to Render"></a>
  <a href="https://vercel.com/new/clone?repository-url=https%3A%2F%2Fgithub.com%2Fsentdm-examples%2Fai-voice-receptionist&env=SENT_DM_API_KEY%2CLLM_API_KEY%2CADMIN_PASSWORD&envDescription=The%20Sent%20API%20key%2C%20a%20language%20model%20key%20and%20an%20admin%20password%20of%20at%20least%2010%20characters&envLink=https%3A%2F%2Fgithub.com%2Fsentdm-examples%2Fai-voice-receptionist%23configuration&project-name=ai-voice-receptionist&repository-name=ai-voice-receptionist"><img src="https://vercel.com/button" alt="Deploy with Vercel"></a>
</p>

Every path needs a Sent account with phone calls enabled ([docs/going-live.md](docs/going-live.md)). Run the commands below on your own computer after the [Quick start](#quick-start) install, with `SENT_DM_API_KEY` set in `.env`.

### Render

The blueprint in `render.yaml` creates one Docker web service on the Starter plan with `/healthz` as its health check, `LLM_PROVIDER=anthropic`, `BUSINESS_NAME`, `BUSINESS_TIMEZONE` and `TRUST_PROXY=1` preset. It creates no database and no disk.

1. Deploy with the button and fill in `SENT_DM_API_KEY`, `LLM_API_KEY`, `ADMIN_PASSWORD` (at least 10 characters), `ON_CALL_NUMBER`, `FRONT_DESK_NUMBER` and `DATABASE_URL`. Leave `SENT_VOICE_AGENT_ID` and `SENT_DM_WEBHOOK_SECRET` empty for now. Without `DATABASE_URL` the app uses SQLite inside the container and loses it on every deploy, so use a Postgres URL or add a disk.
2. On your computer run the setup commands. `agent create` saves `SENT_VOICE_AGENT_ID` and `webhook register` saves `SENT_DM_WEBHOOK_SECRET` to `.env`. Copy both to the Render environment, which restarts the service.

```bash
python -m receptionist.cli agent create
python -m receptionist.cli number bind +12125550123
python -m receptionist.cli webhook register https://YOUR-SERVICE.onrender.com
python -m receptionist.cli templates
python -m receptionist.cli doctor
```

### Docker

```bash
docker build -t ai-voice-receptionist .
docker run --env-file .env -p 8000:8000 -v receptionist-data:/app/data ai-voice-receptionist
curl http://localhost:8000/healthz
```

The volume keeps the SQLite file. The image also has a built-in healthcheck on `/healthz`. The image binds `0.0.0.0`, so `ADMIN_PASSWORD` is required. Run `agent create`, `number bind`, `webhook register` (it needs a public HTTPS address), `templates` and `doctor` as in the Render step, then restart the container after the two saved values change. More in [docs/going-live.md](docs/going-live.md#docker).

### Vercel

Postgres is required, because a function keeps no files. The first deploy answers `503` until `DATABASE_URL` exists.

1. Deploy with the button and fill in `SENT_DM_API_KEY`, `LLM_API_KEY` and `ADMIN_PASSWORD` (at least 10 characters).
2. In the Storage tab of the project, create and connect a Neon Postgres database. Vercel sets `DATABASE_URL` and the app creates its tables on the first request.
3. Create the agent with the production domain (not the link of a single deployment, which has a sign-in page Sent cannot pass):

   ```bash
   python -m receptionist.cli agent create --websocket-url wss://YOUR-PROJECT.vercel.app/voice/ws
   ```

4. Under Settings, Environment Variables, add `SENT_VOICE_AGENT_ID` and `SENT_VOICE_SIGNING_SECRET` from `.env`, plus `ON_CALL_NUMBER`, `FRONT_DESK_NUMBER` and the business settings. `VOICE_MODE` and `TRUST_PROXY` need no value on Vercel. Redeploy.
5. Run the rest:

   ```bash
   python -m receptionist.cli number bind +12125550123
   python -m receptionist.cli webhook register https://YOUR-PROJECT.vercel.app
   python -m receptionist.cli templates
   python -m receptionist.cli doctor
   ```

   Add the new `SENT_DM_WEBHOOK_SECRET` to the Vercel variables and redeploy. `doctor` needs `VOICE_MODE=serve` and `PUBLIC_BASE_URL=https://YOUR-PROJECT.vercel.app` in the local `.env` to check the Voice endpoint.

A call ends after 270 seconds by default, because a function stops at 300 seconds on Hobby. The full steps and limits are in [docs/going-live.md](docs/going-live.md#vercel).

### After a deploy

1. Open the app address, sign in and check that every readiness item is OK.
2. Bind a voice number. A new binding can take up to an hour to route calls.
3. Click Call in the Call from your browser card and talk to the assistant.
4. When a call fails, run `doctor`, read the logs of the service or function, and check the call log on the admin page. [docs/going-live.md](docs/going-live.md) lists the usual causes.

### Existing deployments

The `work_order_alert` template has the variables `business_name`, `ticket_number`, `unit`, `category`, `tenant_name`, `caller_id` and `description`. Sent approves a template as it was submitted, so an account that created an earlier version with a `callback_phone` variable must recreate it: remove the old template in the Sent dashboard and run `python -m receptionist.cli templates` again.

The app creates the `office_messages` table the first time it starts after an update, the same way it creates its other tables, and keeps every existing row. No command is needed.

## Testing

```bash
pytest
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/receptionist_test pytest
```

The suite needs no Sent key and no model key. On SQLite it must report 1723 passed and 2 skipped, the two that need a Postgres server. The second command runs them, and it drops and recreates the app tables in that database, so point it at a throwaway one. CI also runs the suite on Postgres 17. [CONTRIBUTING.md](CONTRIBUTING.md) lists every check.

The tests use scripted stand-ins and cover the conversation engine, tools and safety rules, triage rules, work orders, office messages, admin routes, webhooks and the handshake, serve and connect modes, the templates command and the demo seed.

The dated runs against a real Sent account and the known gaps are in the [verification log](docs/going-live.md#what-has-been-verified).

## FAQ

**What happens when a call is longer than the function limit?**

Vercel closes a connection at the function's maximum duration, 300 seconds on Hobby and 800 on Pro. The agent's call limit defaults to 270 seconds in serverless mode, so Sent ends the call with `max_duration` first. The assistant starts to wrap up 20 seconds earlier: on the caller's next turn it says the call reached its time limit and transfers, or says goodbye. On Pro, raise `MAX_CALL_SECONDS` up to 780 and run `agent update` so the agent has the same limit. If a function is cut off anyway, the call is stored as `session_lost` or `shutdown` and Sent follows the agent's fallback, because a connection that Sent opened cannot be resumed.

**Why does the admin page say Sent dials this app?**

In serverless mode the app holds no connection to Sent, so there is nothing to show as connected. The page says Sent dials this app when the agent id and signing secret are set, and says the agent is not running when one is missing. The Voice endpoint check in `doctor` and on the readiness card tests the same things and compares the agent's address with the app's. The active call count comes from the call log.

**What if no one is on call?**

Leave `ON_CALL_NUMBER` and `ON_CALL_SCHEDULE` empty. `doctor` and the startup output warn about it. An emergency then goes to the front desk while the office is open. When the office is closed the ticket is logged and flagged `needs_office`, and the assistant tells the caller to dial 911 if anyone is in danger. With `ON_CALL_SCHEDULE` set, leave `ON_CALL_NUMBER` set too so days without an entry still reach a person.

**Do I need a tunnel?**

Not for always on mode and not for Vercel. In always on mode the app opens the WebSocket itself, and the browser card talks to Sent through the app, so `localhost` is enough. Only the webhook needs a public address. To try serverless mode on your own machine a tunnel to port 8000 is needed, because Sent dials only public `wss` addresses.

**Why does a browser call fail with `callback_timeout`?**

The voice number has a callback URL, Sent asks it what to do with the call, and the address is dead or slow. The Browser call check in `doctor` and on the readiness card names the number. Bind a number without a callback URL, or remove the callback URL in the Sent dashboard.

**Does it record calls?**

No. Sent cannot record a call that an agent answers, and the app stores only the transcript lines it sees.

**Can two instances run together?**

Not in always on mode: one instance holds the connection, and the call limit is per instance. In serverless mode yes, since every call is its own connection. The active call count reads the call log, so every instance reports the same number. The handshake replay guard, the login lockout and the browser token limit live in the memory of one instance, so across instances they are a best effort. The call log also refuses a second call under a session id that already ran. Calls that start in the same second carry the same handshake signature, so the guard lets one signature through up to `MAX_CONCURRENT_CALLS` times in the two seconds after its first use, and once after that.

## License

MIT, see [LICENSE](LICENSE).
