# Going live

Run `python -m receptionist.cli doctor` after each step. It tests the real account and says what is missing. In serverless mode its Voice endpoint check needs `VOICE_MODE=serve`, `SENT_VOICE_SIGNING_SECRET` and, to compare addresses, `PUBLIC_BASE_URL` in the local `.env`. It dials nothing.

1. Email support@sent.dm to enable phone calls for the account. Until then an agent can be created, but Sent answers `403` when the app connects.
2. Turn calls on for a voice number in the Sent dashboard. Leave its callback URL empty: a callback URL that does not answer makes a browser call fail with `callback_timeout`.
3. Run `python -m receptionist.cli agent create`. It creates a text agent with the tools `hangup` and `transfer`, the on-call number and the front desk as transfer targets, the on-call number as fallback, and the call limits. For Vercel run `agent create --websocket-url wss://YOUR-PROJECT.vercel.app/voice/ws` instead. The agent then has a `websocket_url`, the call limit is 270 seconds unless `MAX_CALL_SECONDS` is set, and the signing secret is printed once and saved as `SENT_VOICE_SIGNING_SECRET`. Set `SENT_VOICE_AGENT_ID` and `SENT_VOICE_SIGNING_SECRET` on Vercel and redeploy.
4. Run `python -m receptionist.cli number bind <number>`. Sent reads `routes_to` as `agent_pending` first, and calls follow the change within about an hour, so bind early.
5. Optional for a first try: run `python -m receptionist.cli webhook register https://your-address`. It needs a public HTTPS address, subscribes to `call` and `message` events and saves the signing secret.
6. Set `LLM_PROVIDER` and `LLM_API_KEY`.
7. Run `python -m receptionist.cli templates`. It creates `work_order_confirmation`, `work_order_update` and `work_order_alert` and submits them for review. Texts that use a template are blocked until Sent approves it. If one of them is still a draft because Sent refused the submission, run the command again: it submits the draft for review again.
8. Register 10DLC for texts to US phones.
9. Set `ADMIN_PASSWORD` to at least 10 characters (the app refuses to start without it, except on a local run), use HTTPS and Postgres, keep the on-call and front desk numbers current, and run one instance in always on mode. Vercel gets `TRUST_PROXY=1` by default. Behind another proxy set `TRUST_PROXY=1` yourself.

Before the first real call, set `BUSINESS_NAME`, `ON_CALL_NUMBER` and `FRONT_DESK_NUMBER`, and replace the sample `MAINTENANCE_RULES`. `doctor` checks the on-call number and the three templates. Test one call in each urgency and one transfer that nobody answers, and check that the ticket is flagged on the admin page. The authors tried a real emergency call with its transfer and a real ticket text, listed under [Real Sent account and deployments](#real-sent-account-and-deployments), and did not try a call that leaves an office message.

## Trying a browser call

The Call from your browser card on the admin page calls the agent's voice number with the computer microphone.

- The call goes out as the agent's voice number and to the same number, so the assistant answers it like any other call.
- Each call leg costs a few cents from the Sent balance. Sent refuses the call with `insufficient_balance` when the balance is zero or below.
- Browsers allow the microphone on `localhost` and on HTTPS only. The assistant hears short sentences best, so pause after each one.
- The work order is saved. The ticket text goes to the caller ID, which here is the agent's own voice number. That number cannot receive texts, so set `BROWSER_CALL_TEXT_NUMBER` to receive the text on a phone you control. Only a call from the admin page uses it. A real caller always gets the text on their own phone, so leave the variable empty in production.
- Saying the problem is an emergency starts a transfer to `ON_CALL_NUMBER`, which dials that number for real. Use a number that you control.

## Deploys and call length

In always on mode, stopping or redeploying the app closes the WebSocket, and live calls follow the agent fallback.

In serverless mode a connection stays on the deployment that accepted it until the call ends or the function reaches its limit, so a deploy does not cut a call. The limit is 300 seconds on Hobby and 800 on Pro. `vercel.json` sets `maxDuration` to `max`, and the app starts wrapping up 20 seconds before the limit. Keep `MAX_CALL_SECONDS` below it. On Pro, set at most 780 and run `python -m receptionist.cli agent update` so the agent has the same limit. A function that has been idle needs a moment to wake, and Sent gives up on a connection not accepted within 5 seconds, after which the call follows the agent's fallback number. The steps are under [Vercel](#vercel) below and in the [README](../README.md#vercel).

## Vercel

Vercel runs the app as one Python function. For every call Sent opens a WebSocket to `wss://YOUR-PROJECT.vercel.app/voice/ws`, and the function keeps it open until the call ends. This needs a Vercel account and a Sent account with calls enabled. The short version is in the [README](../README.md#vercel).

1. Deploy with the button and fill in `SENT_DM_API_KEY`, `LLM_API_KEY` and `ADMIN_PASSWORD` (at least 10 characters). The first deploy answers 503 because `DATABASE_URL` is missing.
2. Open the Storage tab of the project, create a Neon Postgres database, connect it and redeploy. Vercel sets `DATABASE_URL` and `POSTGRES_URL`, and the app creates its tables on the first request. Put the database and the function in the same region.
3. Copy the production domain from Settings, Domains (the address ending in `.vercel.app`). Do not use the link of a single deployment: Vercel puts a sign-in page in front of it that Sent cannot pass.
4. On your own computer, clone the repository, install it and copy `.env.example` to `.env` as in the [Quick start](../README.md#quick-start). Set `SENT_DM_API_KEY`, `ON_CALL_NUMBER`, `FRONT_DESK_NUMBER` and the business details, then create the agent:

   ```bash
   python -m receptionist.cli agent create --websocket-url wss://YOUR-PROJECT.vercel.app/voice/ws
   ```

   The command writes `SENT_VOICE_AGENT_ID` and `SENT_VOICE_SIGNING_SECRET` to `.env` and never prints the secret, which Sent shows once. `agent rotate-secret` makes a new one.
5. Under Settings, Environment Variables, add `SENT_VOICE_AGENT_ID` and `SENT_VOICE_SIGNING_SECRET` from `.env`, `ON_CALL_NUMBER`, `FRONT_DESK_NUMBER` and the business settings as in `.env.example`, and optionally `MAX_CALL_SECONDS` (270 when empty). Redeploy. `VOICE_MODE` needs no value, because it is `serve` on Vercel, and `TRUST_PROXY` needs none, because it is `1` on Vercel unless you set it.
6. Bind a number with `python -m receptionist.cli number bind +12125550123`.
7. Open the production address, sign in and click Call in the Call from your browser card. A new binding can take up to an hour to route calls.

The webhook and the templates are optional for a first try. The webhook adds Sent's call events and text statuses to the call log and finishes a call that the function limit cut off. The first command below submits the templates. The second saves `SENT_DM_WEBHOOK_SECRET` to `.env`: add it to the Vercel variables and redeploy.

```bash
python -m receptionist.cli templates
python -m receptionist.cli webhook register https://YOUR-PROJECT.vercel.app
```

Run `doctor` with `VOICE_MODE=serve` and `PUBLIC_BASE_URL=https://YOUR-PROJECT.vercel.app` in the local `.env` to check the Voice endpoint. The call limits and the wake-up time are described under [Deploys and call length](#deploys-and-call-length).

## Docker

Use the image on any machine that keeps a process running, including Render, which builds the same `Dockerfile`. The short version is in the [README](../README.md#docker).

```bash
docker build -t ai-voice-receptionist .
docker run --env-file .env -p 8000:8000 -v receptionist-data:/app/data ai-voice-receptionist
```

- `.env` holds the settings, as in `.env.example`. The image binds `0.0.0.0`, so `ADMIN_PASSWORD` must have at least 10 characters.
- The volume at `/app/data` keeps the SQLite file. With `DATABASE_URL` set to Postgres the volume is not needed.
- The image has a healthcheck that requests `/healthz` every 30 seconds. `curl http://localhost:8000/healthz` checks it by hand.
- Run one instance. Create the agent, bind the number and register the webhook as in the steps above. The webhook needs a public HTTPS address, so put the container behind a proxy that serves HTTPS and set `TRUST_PROXY=1` when that proxy overwrites `X-Forwarded-For` and `X-Forwarded-Proto`.
- Stopping the container closes the WebSocket with code 1000, and live calls follow the agent fallback.

## What has been verified

### Tests

- Scripted stand-ins exercise the conversation, tools, triage rules, work orders, office messages, admin routes, webhooks and both connection modes, on SQLite and, where needed, Postgres.
- The last full run on SQLite passed 1723 tests, with 2 skipped because they need a Postgres server. The CI runs the same suite on Postgres 17.
- The `BROWSER_CALL_TEXT_NUMBER` override is covered by the test suite with the scripted stand-ins only, and was not tried with a real call.
- The Anthropic client was tested against a local stand-in only.

### Real Sent account and deployments

Maintenance line:

- Verified through the test suite, simulated scripted calls, and a live Vercel deployment on 2026-12-08 and 2026-12-09. The deployment has a voice agent, a voice number bound to it and a registered webhook, and the readiness card shows every check OK except the on-call alert template.
- On 2026-12-08 a real call reached the agent (Sent lists it as 78 seconds, status COMPLETED).
- On 2026-12-09 a real call from the admin page reported a gas smell: the assistant asked the safety questions, logged emergency work order WO-1001 and transferred the call to the on-call phone, and the person who placed it reported that the transfer worked. The call log shows the call ended as transferred.
- A call from the admin page has the agent's own voice number as caller ID, so its ticket text goes to `BROWSER_CALL_TEXT_NUMBER` when that is set.
- The same day the app's own Sent client sent one ticket confirmation text with the approved `work_order_confirmation` template to a mobile phone, and Sent reported it as delivered with a price of 0.0878.
- The confirmation and status update templates are approved at Sent. The on-call alert template is a draft: Sent answered each review submission with a 429 `BUSINESS_002`, and `python -m receptionist.cli templates` submits it again.
- A text sent to the voice number of the same account failed on an earlier version, as expected, because that number cannot receive texts.

Docker:

- `render.yaml` passes Render's published schema.
- On 2026-12-09 the Docker image was built from the pull request branch, started in serve mode with test values, became healthy, answered `/healthz`, accepted the admin login, served the summary route and sent the content security policy.

Earlier versions, which have the same call path but are not the maintenance line:

- Always on mode, real Sent account: a call placed from the admin page reached the agent, ran the tools and stored the transcript and the call events.
- Serverless mode, real Sent account: Sent dialed the `/voice/ws` route through a tunnel. The handshake was accepted, the greeting was spoken, a tool ran and the call completed.
- Vercel deployment: deployed to a Vercel production domain with a Neon Postgres database. A signed WebSocket client played Sent: a wrong signature and a stale timestamp were refused with `401`, a valid handshake was accepted in under half a second, the assistant greeted the caller, and a spoken request was saved to the database and shown on the admin page.
- Language model: an OpenAI compatible endpoint answered live, on an earlier version.

Sent conformance harness:

- The harness in [sentdm/sent-dm-voice-protocol](https://github.com/sentdm/sent-dm-voice-protocol) (protocol 1.0.0, 17 scenarios) was run against an earlier version of this app in always on mode, with a made up key and no connection to Sent.
- The app connected, the harness accepted the handshake, and 1 scenario passed (the heartbeat). The other 16 failed at the first step that expects the fixed reply of the SDK's own conformance agent, such as `Hello from the conformance agent.` or the `echo` command, which a receptionist with its own greeting does not give.
- The frames the app sent passed the harness's schema checks, but that does not make the run a pass.
- The harness only listens for an agent that connects out and says that Sent dialing a `websocket_url` with a signed handshake is not covered, so the `/voice/ws` route could not be tested with it. The run was not repeated for the maintenance line.

### Not exercised yet

- A deployment on Render itself.
- A call placed by Sent to the Vercel deployment itself (checked only with a signed client, on an earlier version).
- The `BROWSER_CALL_TEXT_NUMBER` override with a real call.
- Approval of the on-call alert template.
- The conformance harness against the maintenance line.
- A ticket text from a real phone call to the caller's own phone.
- A real call that leaves an office message.
