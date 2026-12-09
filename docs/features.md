# Features

## Modes

- Always on (`VOICE_MODE=connect`): the app connects out to Sent and holds one WebSocket. It runs on Render, in Docker or on any machine.
- Serverless (`VOICE_MODE=serve`): Sent opens one WebSocket to `/voice/ws` for each call. The app runs on Vercel, keeps nothing in memory between calls and needs Postgres.

Both modes share the engine, tools, call log, admin page and webhook, so a call produces the same transcript, work orders and ticket text.

## Calls

- The assistant greets the tenant with the property company name, says it is an AI and speaks with the voice `emma`, language `en-US`.
- It asks the four safety questions first, then takes the unit, the name and a description, and logs one work order with a ticket number such as `WO-1001`.
- It texts the ticket to the caller ID and never to a number that the tenant or the model names. A tenant who wants the office to call another number can say it, and the app keeps it as a note on the ticket. A caller with a hidden number gets no text, and the assistant reads the ticket number aloud.
- It tells a tenant the state of their own tickets. A tenant who withholds the number gets no lookups, and the assistant takes the details for the office.
- It puts an emergency through to the on-call number. A request that is not about maintenance goes to the front desk during office hours.
- A caller who wants the office about leasing, rent or a complaint, when the office is closed or nobody picked up, can leave a message. `leave_message` stores a record with a reference such as `MSG-2001`, the caller's name, a topic (`leasing`, `rent`, `complaint` or `other`), the text and an optional callback number. It is kept under the caller ID of the call, sends no text and is read by the office on the next business day.
- `said.correction` clears queued speech and the last utterance is answered again. A caller who talks over the assistant clears queued speech and a stale model answer is dropped.
- After `SILENCE_SECONDS` of silence the assistant asks once whether the caller is still there, then ends the call.
- Empty speech, very long utterances, a turn limit and a call length limit are handled. "One moment." plays when the model takes longer than `FILLER_SECONDS`.
- Several calls run at once with separate state, up to `MAX_CONCURRENT_CALLS`.

## Rules in code

The rules are listed in the [README](../README.md#tenant-rules). Details that appear only here:

- A malformed `MAINTENANCE_RULES` entry stops the app at startup and the error names it.
- Opening hours allow several windows per weekday and closed dates. Daylight saving days are handled in the business time zone.
- Names are 2 to 30 letters with spaces, hyphens, apostrophes and periods.
- A call sends at most three texts.

## Language model

- `receptionist/llm.py` defines one small protocol: messages in, text and tool calls out.
- Clients for the Anthropic Messages API and OpenAI compatible chat completions run over `httpx`, with a total time budget, retries for transient errors and plain error kinds.
- Tools: `report_issue`, `check_my_request`, `leave_message` (offered at every hour), `transfer_to_front_desk` (office hours only) and `end_call`.

## Text and agent details

- A ticket text is keyed on the ticket number and its revision, so a retry never sends it twice. A resend after a failure gets a new key. The code is in `receptionist/sms.py` and `receptionist/sentclient.py`.
- `agent_body` in `receptionist/sentclient.py` builds the agent record: a text session, voice `emma`, the tools `hangup` and `transfer`, the on-call number and the front desk as transfer targets, the on-call number as fallback, and the call limits.
- The webhook signature check follows the webhook receivers repo: an HMAC over `id.timestamp.body`, both header families and a five minute window (`receptionist/verify.py`).
- The handshake of a call that Sent dials is signed the same way, over the agent id, the timestamp and an empty body, keyed with the base64 decoded `signing_secret` of the agent (`receptionist/handshake.py`).

## Admin page

- It shows counts, a readiness card, calls with transcripts and events, and work orders sorted by urgency and then newest. Each row shows the ticket, unit, category, status, text status and a Needs the office badge.
- The work order dialog shows the description, the safety answers and the text history, changes the status and resends a failed text.
- The Messages section follows the work orders. It has the tabs Open, Handled and All, and each row shows the reference, topic, name, masked number, time and status. The message dialog shows the full text, the caller ID and the callback number the caller gave, and a button that marks the message handled or opens it again. The Open messages card counts the open ones, and the call dialog lists the messages left on that call.
- In serverless mode the count of active calls comes from the call log, and the agent status says that Sent dials this app.
- The Call from your browser card places a call with the computer microphone. The API key stays on the server, which mints a short-lived token for each call.
- Numbers are masked in lists and shown in full only in the detail dialogs.

## Failures

| What goes wrong | What the app does |
| --- | --- |
| The language model fails or times out | One apology, then a transfer to the on-call number, or to the front desk when there is none, or a goodbye and hangup when neither is set. |
| The model calls an unknown tool or sends bad arguments | The error goes back to the model as plain text and the call continues. |
| The ticket text fails | The ticket stays. The failure is saved on the work order, the tenant hears the ticket number, and the admin page shows the reason with a resend button. |
| The text is accepted but cannot be saved | The send counts as sent and the error is logged. |
| The caller hangs up while a ticket is logged | The ticket and its text finish, and nothing else is spoken. Nothing is logged if the tool had not started. |
| The on-call transfer does not connect | The ticket stays and is flagged `needs_office`. The assistant says the office has been told and sends the caller to 911 when anyone is in danger. |
| No one can take an emergency | With no on-call number and a closed office, the ticket is logged and flagged `needs_office`. |
| A caller has already left the most messages one number may leave in an hour | `leave_message` refuses, saves nothing and sends no text. The assistant says the office has the earlier messages. Calls with a hidden caller ID share one count. |
| A message cannot be saved | The tool returns a plain failure to the model, which apologises and says the office will follow up. Nothing is half saved. |
| The Sent connection drops | The SDK reconnects and resumes the session. A session that cannot resume is marked `session_lost`. |
| The connection of a call that Sent dialed drops | The call is stored as `session_lost` and Sent follows the agent's fallback, because the session cannot be resumed. |
| A call reaches the function limit | Sent ends it at the agent's call limit, which is below the function limit. A function cut off anyway leaves the call as `session_lost` or `shutdown`, and the webhook finishes it. |
| Sent refuses the connection | The admin page says why, and the app retries every two minutes. |
| More calls than `MAX_CONCURRENT_CALLS` | The extra call hears a busy line and is transferred or ended. |
| A webhook is delivered twice or out of order | A digest of the signed id and the body of the event is stored in the same transaction as its effect, so a repeat changes nothing, even when an unsigned header was changed. Statuses never move backwards. |
| A webhook fails to process | The transaction rolls back, the app answers 500 and Sent delivers it again. |

## Command line

`agent create|update|show|delete|rotate-secret` (`--websocket-url` for an agent that Sent dials, `--connect` to make an agent dial in again), `number list|bind|unbind`, `webhook register|test`, `templates`, `chat`, `doctor` and `run`.

## What is verified

See [What has been verified](going-live.md#what-has-been-verified). The maintenance line has been verified through the test suite, simulated scripted calls, a live Vercel deployment, and real calls to that agent on 2026-12-08 and 2026-12-09, including an emergency that was transferred to the on-call phone.
