<p align="center">
  <img src="docs/banner.svg" alt="AI voice receptionist: a Sent voice agent that answers calls, books the visit and texts a confirmation" width="100%">
</p>

# AI voice receptionist

This repository is a phone receptionist for a small business. It answers calls to a Sent number, finds out what the caller wants, offers real free times, books one, confirms the details aloud, hangs up politely and texts the caller a confirmation through the Sent API. Sent does the speech to text and text to speech. A language model that you choose drives the conversation, and the app enforces every business rule in code.

It runs in two ways that share the same code. Always on, on Render or in Docker, the app connects out to Sent. Serverless, on Vercel, Sent connects in to the app for each call.

<p>
  <a href="https://github.com/sentdm-examples/ai-voice-receptionist/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/sentdm-examples/ai-voice-receptionist/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Python 3.12" src="https://img.shields.io/badge/Python-3.12-3776ab?logo=python&logoColor=white">
  <img alt="mypy strict" src="https://img.shields.io/badge/mypy-strict-2a6db2.svg">
  <img alt="sentdm 0.57.0" src="https://img.shields.io/badge/sentdm-0.57.0-266df0.svg">
  <img alt="sentdm-voice-agents 0.2.0" src="https://img.shields.io/badge/sentdm--voice--agents-0.2.0-266df0.svg">
  <img alt="License MIT" src="https://img.shields.io/badge/license-MIT-green.svg">
</p>

**Key Sent integration files**

- [`receptionist/voice.py`](receptionist/voice.py) connects to Sent with the Voice Agents SDK and maps each call event to the conversation.
- [`receptionist/voice_server.py`](receptionist/voice_server.py) serves `/voice/ws` for the agent that Sent dials, and [`receptionist/handshake.py`](receptionist/handshake.py) verifies the signed handshake.
- [`receptionist/sentclient.py`](receptionist/sentclient.py) is the only module that imports the Sent SDK: texts, voice agents, numbers, webhooks and templates.
- [`receptionist/webhooks.py`](receptionist/webhooks.py) and [`receptionist/verify.py`](receptionist/verify.py) verify `call.*` and message events and apply them once.
- [`receptionist/webcall.py`](receptionist/webcall.py) picks the number for a browser call and mints the voice token through `sentclient.py`.
- [`receptionist/cli.py`](receptionist/cli.py) creates the voice agent, binds a number, registers the webhook and runs `doctor`.

## The problem

A small office misses calls while the staff are with a patient or a customer. A voicemail box loses most of those callers, and a generic phone bot cannot see the calendar, so it either refuses to book or invents a time. The next problem is trust: a language model that is allowed to decide opening hours or to read other people's bookings will, sooner or later, be talked into it by a caller.

## What this repo solves

| Problem | How the repo handles it |
| --- | --- |
| Callers reach voicemail | The assistant answers every call on a Sent voice number, up to a limit you set. |
| The bot invents availability | `find_slots` reads the real calendar, and the prompt forbids naming a time that the tool did not return. |
| Double bookings | A database primary key on every five minutes of an active appointment makes an overlap impossible, on SQLite and on Postgres. |
| Rules left to the model | Hours, closed days, minimum notice, booking horizon, one appointment per number, phone validation and text idempotency are checked in code. |
| Prompt injection by voice | A caller can only act on appointments of their own caller ID, and no tool accepts a phone number or an appointment id. |
| The model is slow or down | The assistant apologises once and transfers to the front desk, or hangs up politely when there is none. |
| The text fails after the booking | The booking stays, the caller is told that the text did not go through, and the admin page offers a resend. |
| Not knowing if the setup works | `doctor` and the readiness card test the key, the numbers, the agent, the binding, the webhook, the model and the text template against the real account. |

**Contents:** [Demo](#demo) · [How it works](#how-it-works) · [Choose where to run it](#choose-where-to-run-it) · [Features](#features) · [Stack](#stack) · [Quick start](#quick-start) · [Screenshots](#screenshots) · [Behaviour](#behaviour) · [Key integration points](#key-integration-points) · [Failure behavior](#failure-behavior) · [Security design](#security-design) · [Configuration](#configuration) · [API](#api) · [Project layout](#project-layout) · [Deploying](#deploying) · [Deploy on Vercel](#deploy-on-vercel) · [Requirements](#requirements) · [What was tested](#what-was-tested) · [FAQ](#faq)

## Demo

<p align="center">
  <img src="docs/demo.gif" alt="A scroll through the admin page with its stats, readiness card, call list and appointments, then an open call transcript and an appointment whose confirmation text failed" width="800">
</p>

The recording scrolls through the admin page of a dental office: the counts, the readiness card, a call with its transcript and an appointment whose confirmation text failed. The calls come from [`scripts/seed_demo.py`](scripts/seed_demo.py), so you can open the same page on your own machine.

To try a conversation without a phone, run `python -m receptionist.cli chat`. It uses your model key and makes no connection to Sent.

```text
$ python -m receptionist.cli chat
Receptionist: Thank you for calling Maple Street Dental. This is the virtual receptionist. How can I help you today?
You: I need a cleaning this week
Receptionist: (the model answers here)
```

## How it works

The app speaks the Sent voice protocol in one of two ways. Always on, it holds one WebSocket open to Sent. Serverless, Sent opens one WebSocket to the app for each call. Either way Sent answers each call on a bound number, turns speech into text and sends it to the app. The app asks a language model what to say, runs the booking tools and sends the text back for Sent to speak.

![Sequence of one call](docs/flow.svg)

1. **The call starts.** A caller dials a bound number. Sent sends `session.start` to the app. In always on mode it arrives on the WebSocket that the app holds open. In serverless mode Sent first opens a WebSocket to `/voice/ws` and signs the handshake with the agent's signing secret. Sent closes it after `session.end`.
2. **The app greets.** It says the greeting. Each `user.said` frame becomes a turn for the language model.
3. **The model decides.** It answers with text and tool calls. The app runs the tools, which enforce the rules, and returns plain text results.
4. **The app books.** A booking writes the appointment and its units in one transaction. Then the app sends the confirmation text with an idempotency key built from the appointment id.
5. **The call ends.** The model says goodbye and calls `end_call`. The `hangup` tool runs after the goodbye has played.
6. **The log updates.** Sent posts `call.*` and message events to the webhook. They update the call log and the text status.

| Part | File |
| --- | --- |
| Sent connection, one task per call | `receptionist/voice.py` (always on), `receptionist/voice_server.py` (serverless), `receptionist/calls.py` |
| Conversation engine | `receptionist/conversation.py` |
| Tools and their rules | `receptionist/tools.py`, `receptionist/appointments.py`, `receptionist/schedule.py` |
| Language model clients | `receptionist/llm.py`, `receptionist/providers.py` |
| System prompt written for speech | `receptionist/prompt.txt` |
| Text confirmation | `receptionist/sms.py`, `receptionist/sentclient.py` |
| Webhooks and call log | `receptionist/webhooks.py`, `receptionist/calllog.py`, `receptionist/messages.py` |
| Admin page and API | `receptionist/api.py`, `receptionist/static/` |
| Readiness checks | `receptionist/readiness.py` |
| Call from your browser | `receptionist/webcall.py`, `receptionist/static/js/webcall.js`, `receptionist/static/vendor/sent-voice-client/` |

## Choose where to run it

The conversation engine, the tools, the admin page and the webhook are the same in both modes. Only the way a call reaches the app differs, and `VOICE_MODE` selects it.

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

Always on is the simplest setup and needs no public address to take calls. Serverless runs only when a call or a page request arrives, and it ends a call at the function limit. [Deploying](#deploying) has the steps for each.

## Features

The assistant books, reschedules and cancels by voice, texts the confirmation to the caller ID or to another number that it reads back digit by digit, transfers to the front desk and handles corrections, interruptions, silence, long calls and several calls at once. The admin page lists calls with transcripts, appointments with text status and a readiness card. A Call from your browser card places a call to the assistant from the admin page with the computer microphone, so a first try needs no phone and no tunnel. See [docs/features.md](docs/features.md) for the full list.

## Stack

| Layer | Choice |
| --- | --- |
| Runtime | Python 3.12, one asyncio loop for the web app and the Sent agent, or a Vercel Function that Sent dials for each call |
| Web | FastAPI and uvicorn, static HTML and plain JavaScript modules |
| Voice | `sentdm-voice-agents==0.2.0`, a text session with voice `emma` and language `en-US` |
| Messages | `sentdm==0.57.0` |
| Sent conformance harness | The harness in [sentdm/sent-dm-voice-protocol](https://github.com/sentdm/sent-dm-voice-protocol) (protocol 1.0.0, 17 scenarios) was run against the app in always on mode, with a made up key and no connection to Sent. The app connected, the harness accepted the handshake, and 1 scenario passed (the heartbeat). The other 16 failed at the first step that expects the fixed reply of the SDK's own conformance agent, such as `Hello from the conformance agent.` or the `echo` command, which a receptionist that greets as Maple Street Dental does not give. The frames the app sent passed the harness's schema checks, but that does not make the run a pass. The harness only listens for an agent that connects out and says that Sent dialing a `websocket_url` with a signed handshake is not covered, so the `/voice/ws` route could not be tested with it. |
| Language model | Anthropic Messages API or any OpenAI compatible endpoint, over `httpx` |
| Storage | SQLAlchemy 2 on SQLite, or Postgres when `DATABASE_URL` is set. Serverless mode needs Postgres |
| Checks | Ruff, mypy strict, pytest (940 tests), a prose check, pip-audit, CodeQL |

## Prerequisites

- Python 3.12 or newer.
- A Sent account with phone calls enabled by Sent, at least one voice number and an SMS sender. See [docs/going-live.md](docs/going-live.md).
- A language model key.
- A public HTTPS address for the webhook. This is optional for a first try in always on mode, because the app connects out to Sent. The webhook adds the call events and the text statuses. Serverless mode needs a public address for the calls themselves, which Vercel gives to every deployment.

## Quick start

### Try it in your browser

A call from the admin page needs no phone, no carrier and no tunnel. The app connects out to Sent over a WebSocket, and the browser calls the voice number of the agent through the Sent voice client.

```bash
git clone https://github.com/sentdm-examples/ai-voice-receptionist.git
cd ai-voice-receptionist
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

1. Edit `.env` and set `SENT_DM_API_KEY`, `LLM_API_KEY` (with `LLM_PROVIDER` when the key is not an Anthropic key), `FRONT_DESK_NUMBER` and an `ADMIN_PASSWORD` of at least 10 characters.
2. Create the voice agent. The command saves `SENT_VOICE_AGENT_ID` to `.env`.

   ```bash
   python -m receptionist.cli agent create
   ```

3. Bind one of your voice numbers to the agent. `python -m receptionist.cli number list` shows the numbers of the account.

   ```bash
   python -m receptionist.cli number bind +12125550123
   ```

4. Start the app.

   ```bash
   python -m receptionist
   ```

5. Open http://localhost:8000, sign in with the admin password and click **Call** in the Call from your browser card. Allow the microphone when the browser asks.

The terminal prints `connected to voice.sent.dm` when the agent is ready. The card turns to Connected when the assistant picks up, and a call to a bound number can take up to an hour to follow a new binding. Run `python -m receptionist.cli doctor` to see the state of every part. The Browser call check says whether the number can take a call from the page.

#### What to expect on a browser call

- The call goes out as the voice number of the agent and to the same number, so the assistant answers it like any other call.
- Each call leg costs a few cents from the Sent balance. Sent refuses a call when the balance is zero or below.
- The page asks for the microphone. Browsers allow it on `localhost` and on HTTPS addresses only.
- The assistant hears short sentences best. Pause after each one.
- The booking is saved and listed on the page. The confirmation text goes to the caller ID, which in this test is the voice number of the agent. That number cannot receive texts, so Sent reports the text as failed. A real caller gets the text on their own phone.

### Add the webhook

The webhook is optional. It needs a public HTTPS address, such as a tunnel while you develop, and adds the call events and the text statuses to the admin page.

```bash
python -m receptionist.cli templates
python -m receptionist.cli webhook register https://your-address.example.com
python -m receptionist.cli doctor
```

`webhook register` saves `SENT_DM_WEBHOOK_SECRET` to `.env` with owner-only permissions. Restart the app after it.

### Take a real phone call

Once `doctor` shows that the number routes to the agent, call the voice number from any phone. The terminal prints lines such as these:

```text
INFO sentdm_voice_agents connected to voice.sent.dm
INFO receptionist Call call_... started from +1 *** *** 0100.
```

## Screenshots

The screenshots come from the running admin page with the sample data of [`scripts/seed_demo.py`](scripts/seed_demo.py) for a fictional dental office. Every name and phone number in them is fictional, and the page masks the numbers in its lists.

<table>
  <tr>
    <td width="50%"><img src="docs/screenshots/overview.png" alt="Admin page with call and appointment counts and a readiness card where every check is OK"></td>
    <td width="50%"><img src="docs/screenshots/calls.png" alt="Call list with the caller, the outcome, the length and the start time of each call"></td>
  </tr>
  <tr>
    <td align="center">The counts and the readiness card show whether the assistant can take calls.</td>
    <td align="center">Each call shows its outcome and length, and the tabs filter booked and transferred calls.</td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/screenshots/call-transcript.png" alt="Call details with a transcript of the conversation and the tool calls the assistant made"></td>
    <td width="50%"><img src="docs/screenshots/appointments.png" alt="Appointment list with the text status of each booking, one of them failed"></td>
  </tr>
  <tr>
    <td align="center">A call opens with its transcript, the tool calls and the events from Sent.</td>
    <td align="center">Each appointment shows the status of its confirmation text.</td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/screenshots/failed-text.png" alt="Appointment details with a failed text, the reason from Sent and a Resend text button"></td>
    <td width="50%"><img src="docs/screenshots/sign-in.png" alt="Admin sign-in page with a password field"></td>
  </tr>
  <tr>
    <td align="center">A failed text shows the reason from Sent and a Resend text button.</td>
    <td align="center">The admin page sits behind a sign-in page.</td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/screenshots/browser-call.png" alt="The Call from your browser card with the receptionist number, a status, Call and Hang up buttons and four notes"></td>
    <td width="50%"></td>
  </tr>
  <tr>
    <td align="center">The Call from your browser card places a test call with no phone and no carrier.</td>
    <td></td>
  </tr>
</table>

To open the same page on your own machine, install the dev dependencies, build the sample database and start the app on it. Sign in with the password `preview-only`.

```bash
python scripts/seed_demo.py --db /tmp/demo.db
python scripts/seed_demo.py --db /tmp/demo.db --serve
```

The second command listens on port 8000 and takes `--port` to change it. The script refuses to overwrite an existing database file, so use a new path for each run.

## Behaviour

| Situation | What happens |
| --- | --- |
| Caller wants a time | `find_slots` returns real free times in the business time zone, and the model offers at most three. |
| Caller dictates another mobile number | `book_appointment` refuses to book until the digits were read back, then the same call books and texts that number. |
| Caller names a weekday and a date that disagree | `find_slots`, `book_appointment` and `reschedule_appointment` accept an optional `weekday`. A mismatch is refused before anything is written, and the text names the real weekday of the date so the model can confirm it with the caller. |
| Caller asks to move or cancel | Only the appointment of the caller ID is found, and a reschedule sends a new text with a new idempotency key. |
| Caller withholds the number | Tools that need it refuse, and the assistant offers the front desk. |
| Caller asks for a person | The assistant says one sentence and uses the `transfer` tool to the front desk number. |
| Caller corrects the last words | `said.correction` clears queued speech and the last utterance is answered again. |
| Caller talks over the assistant | Queued speech is cleared and a stale model answer is dropped. |
| Silence | The assistant asks once whether the caller is still there, then ends the call. |

Hours use the form `mon-fri 09:00-17:00; sat 09:00-13:00`, and services use `Name:minutes`. Daylight saving days skip times that do not exist and list repeated local times once.

## Key integration points

Idempotent text, no pinned channel, template fallback (`receptionist/sms.py`, `receptionist/sentclient.py`):

```python
base = f"appointment-{appointment.id}-r{appointment.revision}"
return base if appointment.sms_attempts == 0 else f"{base}-a{appointment.sms_attempts}"
```

The agent record that Sent expects (`agent_body` in `receptionist/sentclient.py`) names a text session, voice `emma`, the tools `hangup` and `transfer`, the front desk as transfer target and fallback, and the call limits.

Double booking is prevented by the database, not by a check (`receptionist/models.py`):

```python
class AppointmentUnit(Base):
    unit: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
```

The signature check reuses the scheme of the webhook receivers repo: an HMAC over `id.timestamp.body`, both header families and a five minute window (`receptionist/verify.py`).

The handshake of a call that Sent dials is signed the same way, with the agent id, the timestamp and an empty body, and the key is the base64 decoded `signing_secret` of the agent (`receptionist/handshake.py`).

## Failure behavior

| What goes wrong | What the app does |
| --- | --- |
| The language model fails or times out | One apology, then a transfer to the front desk, or a goodbye and hangup when none is set. |
| The model calls an unknown tool or sends bad arguments | The error goes back to the model as plain text and the call continues. |
| The text fails after a booking | The booking stays. The caller is told, and the admin page shows the reason and a resend button. |
| The text is accepted but cannot be saved | The send counts as sent and the error is logged. |
| The caller hangs up during a booking | The booking and its text finish, and nothing else is spoken. Nothing is booked if the tool had not started. |
| The Sent connection drops | The SDK reconnects and resumes the session. A session that cannot resume is marked `session_lost`. |
| The connection of a call that Sent dialled drops | The call is stored as `session_lost` and Sent follows the fallback of the agent, because that session cannot be resumed. |
| A call reaches the function limit | Sent ends the call at the call limit of the agent, which is below the function limit. A function that is cut off anyway leaves the call as `session_lost` or `shutdown`, and the webhook finishes it. |
| Sent refuses the connection | The status on the admin page says why, and the app retries every two minutes. |
| More calls than `MAX_CONCURRENT_CALLS` | The extra call hears a busy line and is transferred or ended. |
| A webhook is delivered twice or out of order | The event id is stored in the same transaction as its effect, and statuses never move backwards. |
| A webhook fails to process | The transaction rolls back, the app answers 500 and Sent delivers it again. |

## Security design

The webhook signature is checked in constant time over the raw body. The handshake of a call that Sent dials is signed too, and the app refuses it before the upgrade when the signature, the time, the agent or the event id is wrong. The admin page uses a signed `HttpOnly` cookie and a login lockout. The model never receives a full caller number, and no tool takes a phone number or an id from the model. See [docs/security.md](docs/security.md).

## Configuration

| Variable | Meaning |
| --- | --- |
| `SENT_DM_API_KEY` | The Sent API key. It authenticates the WebSocket and the REST calls. |
| `SENT_VOICE_AGENT_ID` | The voice agent that this app serves. `agent create` saves it. |
| `SENT_DM_WEBHOOK_SECRET` | The signing secret of the webhook. `webhook register` saves it. |
| `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL` | `anthropic` or `openai`, the key, the model and an optional compatible base URL. |
| `FRONT_DESK_NUMBER` | The E.164 number for transfers and the fallback. |
| `BUSINESS_NAME`, `BUSINESS_TIMEZONE`, `BUSINESS_HOURS`, `SERVICES`, `CLOSED_DATES` | The business that the assistant speaks for. |
| `ADMIN_PASSWORD` | Locks the admin page. Without it the page is open and the app warns. |
| `DATABASE_URL` | Postgres URL. SQLite in `data/` when empty. `POSTGRES_URL` and `POSTGRES_URL_NON_POOLING` are read when it is empty, and `postgres://` and `postgresql://` addresses with `?sslmode=require` work. |
| `VOICE_MODE` | `connect`, the default, or `serve`. In `serve` mode Sent dials this app and the app opens no connection. It is `serve` on Vercel unless set. |
| `SENT_VOICE_SIGNING_SECRET` | `serve` mode: the signing secret of the agent, which Sent shows once. `agent create --websocket-url` saves it. |
| `PUBLIC_BASE_URL` | `serve` mode, optional: the public address of the app, so `doctor` can compare it with the `websocket_url` of the agent. |
| `MAX_CALL_SECONDS` | The longest call. 600 in `connect` mode and 270 in `serve` mode when empty. |

See [.env.example](.env.example) for the rest.

## API

| Endpoint | Purpose |
| --- | --- |
| `POST /webhooks/sent` | Signed Sent events. |
| `GET /healthz` | Liveness. |
| `GET /api/config` | Public business name, hours and services. |
| `POST /api/admin/login`, `POST /api/admin/logout`, `GET /api/admin/session` | Admin session. |
| `GET /api/admin/summary`, `GET /api/admin/readiness` | Counts and the readiness checks. |
| `GET /api/admin/web-call` | Whether a browser call is possible, the number it calls and the reason when it is not. |
| `POST /api/admin/web-call/token` | A short-lived voice token as plain text for the browser, limited to 10 requests a minute. |
| `GET /sw.js` | The service worker of the voice client, served from the site root. |
| `WebSocket /voice/ws` | The call that Sent dials in serverless mode. Needs the signed handshake, and answers `401` before the upgrade when it fails. |
| `GET /api/admin/calls`, `GET /api/admin/calls/{id}` | Calls and one transcript. |
| `GET /api/admin/appointments`, `GET /api/admin/appointments/{id}` | Appointments and one detail. |
| `POST /api/admin/appointments/{id}/resend-text` | Sends a failed text again. |

```bash
curl -X POST http://localhost:8000/api/admin/login -H 'content-type: application/json' -d '{"password":"..."}' -c jar
curl -b jar http://localhost:8000/api/admin/calls
```

## Project layout

```text
ai-voice-receptionist/
├── app.py                         The entry point that Vercel loads, in serve mode
├── vercel.json                    Vercel function settings: duration and files to include
├── .vercelignore                  Files that Vercel does not upload
├── receptionist/                  The app: engine, tools, rules, Sent clients, webhooks, admin API
│   ├── static/                    Admin page
│   │   ├── js/webcall.js          The Call from your browser card
│   │   └── vendor/
│   │       └── sent-voice-client/ The pinned Sent voice client bundle, its licenses and sw.js
│   ├── templates/                 The two SMS templates
│   ├── voice.py                   The connection that the app opens to Sent in always on mode
│   ├── voice_server.py            The /voice/ws route that Sent dials in serverless mode
│   ├── handshake.py               Handshake verification, replay guard and the websocket_url check
│   ├── vercel.py                  Builds the app for Vercel and explains a bad setting
│   ├── webcall.py                 Picks the number for a browser call and mints its token
│   └── prompt.txt                 The system prompt
├── tests/                         pytest suite with a fake call, a fake model and stand-in servers
├── scripts/
│   ├── lint_prose.py              The prose check
│   └── seed_demo.py               Sample data and a demo server for the screenshots
└── docs/                          Features, security, going live, assets
```

## Deploying

### Always on: Render or Docker

In always on mode (`VOICE_MODE=connect`, the default) the app holds a WebSocket open to Sent, so it needs a process that keeps running. Render and Docker fit. A platform that stops the process between requests does not fit this mode. Use the serverless mode on [Vercel](#deploy-on-vercel) there.

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/sentdm-examples/ai-voice-receptionist)

```bash
docker build -t ai-voice-receptionist .
docker run --env-file .env -p 8000:8000 -v receptionist-data:/app/data ai-voice-receptionist
```

Go-live checklist: set `ADMIN_PASSWORD`, serve over HTTPS, use Postgres or a persistent disk, run one instance, register the webhook for the real domain, finish 10DLC for US numbers and rotate any key that leaked. Stopping the app closes the WebSocket with code 1000, so live calls follow the agent fallback.

## Deploy on Vercel

[![Deploy with Vercel](https://vercel.com/button)](https://vercel.com/new/clone?repository-url=https%3A%2F%2Fgithub.com%2Fsentdm-examples%2Fai-voice-receptionist&env=SENT_DM_API_KEY%2CLLM_API_KEY%2CADMIN_PASSWORD&envDescription=The%20Sent%20API%20key%2C%20a%20language%20model%20key%20and%20an%20admin%20password%20of%20at%20least%2010%20characters&envLink=https%3A%2F%2Fgithub.com%2Fsentdm-examples%2Fai-voice-receptionist%23configuration&project-name=ai-voice-receptionist&repository-name=ai-voice-receptionist)

Vercel runs the app as one Python function. For every call, Sent opens a WebSocket to `wss://YOUR-PROJECT.vercel.app/voice/ws`, and the function keeps it open until the call ends.

You need a Vercel account and a Sent account with calls enabled.

### 1. Deploy

Click the button and fill in the three values it asks for:

- `SENT_DM_API_KEY`
- `LLM_API_KEY`
- `ADMIN_PASSWORD`, at least 10 characters

The first deploy shows a 503 error that says `DATABASE_URL` is missing. That is expected, and the next step fixes it.

### 2. Add a database

Vercel keeps no files between requests, so the app stores its data in Postgres.

1. Open the **Storage** tab of the project.
2. Create a **Neon** Postgres database and connect it to the project.
3. Redeploy from the **Deployments** tab.

Vercel sets `DATABASE_URL` and `POSTGRES_URL` for you, and the app creates its tables on the first request. Pick the same region for the database and the function, so each query stays fast.

### 3. Create the agent

Run this on your own computer. First copy the production domain of your project: open **Settings**, then **Domains**, and copy the address that ends in `.vercel.app`. Use that address and not the link of a single deployment. Vercel protects those links with a sign-in page, and Sent cannot get past it.

```bash
git clone https://github.com/sentdm-examples/ai-voice-receptionist.git
cd ai-voice-receptionist
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

Open `.env` and set `SENT_DM_API_KEY`, `FRONT_DESK_NUMBER` and your business details. Then create the agent:

```bash
python -m receptionist.cli agent create --websocket-url wss://YOUR-PROJECT.vercel.app/voice/ws
```

The command writes `SENT_VOICE_AGENT_ID` and `SENT_VOICE_SIGNING_SECRET` to `.env`. It never prints the secret, and Sent shows it only once. If you lose it, `python -m receptionist.cli agent rotate-secret` makes a new one.

### 4. Give Vercel the agent settings

In the project, open **Settings**, then **Environment Variables**. Add the variables below and redeploy.

| Variable | Value |
| --- | --- |
| `SENT_VOICE_AGENT_ID` | From `.env`. |
| `SENT_VOICE_SIGNING_SECRET` | From `.env`. |
| `TRUST_PROXY` | `1`. The login lockout and the secure cookie then use the address that Vercel forwards. |
| `FRONT_DESK_NUMBER`, `BUSINESS_NAME`, `BUSINESS_TIMEZONE`, `BUSINESS_HOURS`, `SERVICES`, `LLM_PROVIDER` | Your business and model, as in `.env.example`. |
| `MAX_CALL_SECONDS` | Optional. Calls last 270 seconds when empty. |

You do not need to set `VOICE_MODE`. On Vercel it is `serve` automatically.

### 5. Bind a number

Send the calls of one of your voice numbers to the agent:

```bash
python -m receptionist.cli number bind +12125550123
```

### 6. Try it

Open the production address, sign in with the admin password and click **Call** in the Call from your browser card. A call to a new binding can take up to an hour to start routing.

### Optional: the webhook

The webhook adds Sent's call events and the status of each text to the call log. It also closes a call that the function limit cut off.

```bash
python -m receptionist.cli templates
python -m receptionist.cli webhook register https://YOUR-PROJECT.vercel.app
```

The second command saves `SENT_DM_WEBHOOK_SECRET` to `.env`. Add it to the Vercel variables and redeploy.

### Optional: check the setup

Add `VOICE_MODE=serve` and `PUBLIC_BASE_URL=https://YOUR-PROJECT.vercel.app` to the local `.env`, then run:

```bash
python -m receptionist.cli doctor
```

The **Voice endpoint** check confirms that the secret is set and that the agent dials your address. It does not place a call. The readiness card on the deployed page runs the same check. Set `PUBLIC_BASE_URL` there only if you use a custom domain.

### Call length

A function stops after 300 seconds on the Hobby plan and after 800 seconds on Pro. `vercel.json` sets `maxDuration` to `max`, which is the limit of your plan. The app starts wrapping up the call 20 seconds before it.

A function that has been idle needs a moment to wake up. Sent gives up on a connection that is not accepted within 5 seconds, and the call then follows the agent's fallback number.

## Requirements

- Sent support must enable phone calls for the account (support@sent.dm). On an account without it, creating an agent works and connecting returns `403` ("voice is not enabled for the account"), which the app shows as `refused` on the admin page.
- A voice number with calls on, bound to the agent. Calls follow the binding within about an hour.
- Optional: a webhook subscribed to `call` and `message` events. Without it the call log and the text statuses stay empty.
- A language model key, for example an Anthropic key or any OpenAI compatible endpoint.
- An SMS sender and an approved confirmation template, and US 10DLC registration for US delivery.

## What was tested

| Area | Result |
| --- | --- |
| Test suite | The tests run the conversation, tools, appointment rules, webhooks and both connection modes on SQLite and Postgres 17 with scripted stand-ins. |
| Always on mode, real Sent account | A call placed from the admin page reached the agent, booked an appointment through the tools and stored the transcript and the call events. |
| Serverless mode, real Sent account | Sent dialed the `/voice/ws` route of the app through a tunnel. The handshake was accepted, the greeting was spoken, a tool ran and the call completed. |
| Vercel deployment | The app was deployed to a Vercel production domain with a Neon Postgres database. A signed WebSocket client played Sent: a wrong signature and a stale timestamp were refused with `401`, a valid handshake was accepted in under half a second, the assistant greeted the caller, and a spoken booking was saved to the database and shown on the admin page. A call placed by Sent to the Vercel deployment itself was not checked. |
| Render and Docker | `render.yaml` passes Render's published schema, and the Docker image from the `Dockerfile` starts, answers `/healthz` and serves the admin page. A deployment on Render itself was not made. |
| Language model | An OpenAI compatible endpoint answered live. The Anthropic client was tested against a local stand-in only. |
| Confirmation text | A text sent to the voice number of the same account failed, which is expected because that number cannot receive texts. Delivery to a real phone was not checked. |

## FAQ

**Can I run it on Vercel?**

Yes. Set `VOICE_MODE=serve`, which is the default on Vercel, give the agent a `websocket_url` that points at `/voice/ws`, and add Postgres. Vercel Functions serve WebSockets on every plan. Each call is one WebSocket on one function instance, and nothing is kept in memory between calls. [Deploy on Vercel](#deploy-on-vercel) has the steps.

**What happens when a call is longer than the function limit?**

Vercel closes a connection when its function reaches the maximum duration, 300 seconds on Hobby and 800 on Pro. The app stays below it. The agent's call limit defaults to 270 seconds in serverless mode, so Sent ends the call with `max_duration` first, and the assistant starts to wrap up 20 seconds earlier: on the caller's next turn it says that the call reached its time limit and transfers to the front desk, or says goodbye. On Pro, raise `MAX_CALL_SECONDS` up to 780 and run `agent update` so the agent has the same limit. If a function is cut off anyway, the call is stored as `session_lost` or `shutdown`, and Sent follows the fallback of the agent, because a connection that Sent opened cannot be resumed.

**Why does the agent say Sent dials this app?**

In serverless mode the app holds no connection to Sent, so there is nothing to show as connected. The admin page says Sent dials this app when the agent id and the signing secret are set, and says the agent is not running when one of them is missing. The Voice endpoint check in `doctor` and on the readiness card tests the same things and compares the address of the agent with the address of the app. The count of active calls comes from the call log.

**Can I use another language model?**

Yes. Set `LLM_PROVIDER=openai` and `LLM_BASE_URL` to any OpenAI compatible chat completions endpoint.

**Do I need a tunnel?**

Not to try always on mode, and not to deploy on Vercel. In always on mode the app opens the WebSocket to Sent itself, and the browser card talks to Sent through the app, so `localhost` is enough. Only the webhook needs a public address there. In serverless mode the deployment already has a public `https` address, which is what Sent dials. To try serverless mode on your own machine you would need a tunnel to port 8000, because Sent only dials public `wss` addresses.

**Why does a browser call fail with `callback_timeout`?**

The voice number has a callback URL, and Sent asks that address what to do with the call. When the address is dead or slow, the call fails with `callback_timeout`. The Browser call check in `doctor` and on the readiness card names the number. Bind a number without a callback URL, or remove the callback URL in the Sent dashboard.

**What does a browser call cost?**

A few cents for each call leg to a phone number, taken from the Sent balance. Sent refuses the call with `insufficient_balance` when the balance is zero or below.

**Why did the confirmation text fail in my browser test?**

The browser call goes out as the voice number of the agent, so the app sees that number as the caller and sends the text to it. A voice number cannot receive texts, and Sent reports a routing error. The booking itself is saved. A caller on a real phone gets the text on their own number.

**Does it record calls?**

No. Sent cannot record a call that an agent answers, and the app stores only the transcript lines it sees.

**Can two instances run together?**

In always on mode, not yet: one instance holds the connection, and the in-process call limit is per instance. In serverless mode, yes. Every call is its own connection and any instance can take it. The active call count reads the call log, so every instance reports the same number. The replay guard for handshakes, the login lockout and the limit on browser call tokens live in the memory of one instance, so across instances they are a best effort. The call log also refuses a second call under a session id that already ran.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT, see [LICENSE](LICENSE).
