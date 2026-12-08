# Security design

## Callers are untrusted

Everything a caller says is treated as a request from the public. The system prompt says so, and the code does not depend on the prompt. No tool accepts a phone number or an appointment id from the model. Every lookup uses the caller ID that Sent reported. A caller with a hidden number cannot book, find, move or cancel anything.

## Privacy towards the model

The model sees the last four digits of the caller number, never the full number. Numbers are masked in logs and in list views, and shown in full only in the detail dialogs behind the admin login.

## Call data retention

Every call keeps a row with the caller number, the transcript turns and the call events. By default they are kept forever, so existing deployments lose nothing on upgrade. Set `CALL_RETENTION_DAYS` to a number of days and the hourly pruner deletes calls that ended longer ago than that, together with their transcript and events, in small batches with the oldest first. A call that has not ended is never deleted. Appointments are business records and are not touched, even when they came from a deleted call. Webhook events are pruned after 30 days regardless of this setting.

## Webhooks

Signatures are checked in constant time over the raw body with the secret that Sent returned. Both `webhook-*` and `x-webhook-*` headers are read. Requests more than five minutes from the clock are refused. The event id is stored in the same transaction as its effect, so a repeat changes nothing and a failure rolls back.

## Connections that Sent opens

In serverless mode Sent opens the WebSocket, and the app refuses the handshake before the upgrade with `401` unless all of these hold. The four `X-Webhook-*` headers are present. The timestamp is within five minutes of the clock, in either direction. The signature is the HMAC-SHA256 of `agent id.timestamp.` with an empty payload, keyed with the base64 decoded `SENT_VOICE_SIGNING_SECRET`, and it is compared in constant time. The signed agent id is the configured agent. The event id was not accepted before. Only a handshake that passed the signature takes its event id, so a forged request cannot use up an id.

The set of used event ids lives in the memory of one function instance and holds at most 2,048 ids for ten minutes, so across instances it is a best effort. The call log is the second check: a second `session.start` with a session id that already ran is closed with code 1008. An app without the signing secret answers `503` to every handshake. After `agent rotate-secret` the old secret stops signing at once, so rotate at a quiet moment and update the deployed variable straight away.

The `websocket_url` of an agent is checked before it is sent to Sent: `wss`, a public host, no user name, no password, no query and no fragment, so no secret belongs in the address.

Rate limits that live in memory, the login lockout and the limit on browser call tokens, apply per function instance in serverless mode.

## Admin access

When `ADMIN_PASSWORD` is set, every admin API sits behind a signed `HttpOnly`, `SameSite=Lax` cookie valid for 12 hours. Five failed logins in five minutes from one address are refused. Without a password the page is open and the app warns at startup.

## Secrets

Keys come from environment variables. `agent create --websocket-url` and `agent rotate-secret` save the signing secret to `.env` with mode 0600 and never print it, because Sent shows it once. The API key is sent only as a bearer token on the WebSocket handshake and as `x-api-key` on REST calls, never in a URL or a log line. `.env` is written with mode 0600.

## Other measures

Security headers on every response, a body size limit, static files confined to their folder, and a limit of three texts per call.
