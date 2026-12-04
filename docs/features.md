# Features

## Two ways to connect

- Always on (`VOICE_MODE=connect`): the app connects out to Sent and holds one WebSocket. It runs on Render, in Docker or on any machine.
- Serverless (`VOICE_MODE=serve`): Sent opens one WebSocket to `/voice/ws` for each call. The app runs on Vercel, keeps nothing in memory between calls and needs Postgres.
- Both share the conversation engine, the tools, the call log, the admin page and the webhook, so a call produces the same transcript, bookings and confirmation text either way.

## Calls

- The assistant greets the caller with the business name and answers in the voice `emma`, language `en-US`.
- It books, reschedules and cancels an appointment found by the caller ID.
- It texts the confirmation to the caller ID, or to a mobile number that the caller dictates. The number is checked as E.164 and read back digit by digit before the booking.
- It transfers to the front desk when asked or when it cannot help, and hangs up politely after a goodbye.
- It handles `said.correction`, interruptions, empty speech, very long utterances, silence, a turn limit and a call length limit.
- It says "One moment." when the model takes longer than `FILLER_SECONDS`.
- Several calls run at the same time with separate state, up to `MAX_CONCURRENT_CALLS`.

## Rules in code

- Opening hours per weekday with several windows, closed dates, a slot grid, a minimum notice and a booking horizon.
- Daylight saving days skip times that do not exist and list repeated times once.
- No double booking, also between services of different lengths.
- One active appointment per caller number. A past appointment stops counting.
- Names are limited to 2 to 30 letters with spaces, hyphens, apostrophes and periods.
- A call can send at most three texts.
- `find_slots`, `book_appointment` and `reschedule_appointment` take an optional `weekday` next to the date. When the weekday the caller said does not match the date, the tool changes nothing and tells the model the real weekday of that date. Results name the weekday and the date in words, for example Tuesday, December 8.

## Language model

- One small protocol in `receptionist/llm.py`: messages in, text and tool calls out.
- Anthropic Messages API and OpenAI compatible chat completions, over `httpx`, with a total time budget, retries for transient errors and plain error kinds.
- Tools: `find_slots`, `book_appointment`, `find_my_appointment`, `reschedule_appointment`, `cancel_appointment`, `transfer_to_front_desk`, `end_call`.

## Admin page

- Counts, a readiness card, calls with transcripts and events, appointments with text status and a resend button. In serverless mode the count of active calls comes from the call log, and the agent status says that Sent dials this app.
- A Call from your browser card places a call to the assistant with the computer microphone. The API key stays on the server, which mints a short-lived token for each call.
- Numbers are masked in lists and shown in full only in the detail dialogs.

## Command line

`agent create|update|show|delete|rotate-secret` (with `--websocket-url` for an agent that Sent dials and `--connect` to make an agent dial in again), `number list|bind|unbind`, `webhook register|test`, `templates`, `chat`, `doctor` and `run`.
