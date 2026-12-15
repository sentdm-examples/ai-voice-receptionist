# Security design

## Callers

Everything a caller says is a request from the public. The system prompt says so, and the code does not depend on the prompt. No tool accepts a ticket number from the model, and every lookup uses the caller ID that Sent reported, so a caller with a hidden number reads no ticket.

The one phone number that a tool accepts is the optional `callback_phone` of `report_issue`. It must be a complete E.164 number. It is stored as a note for the office and shown on the admin page. It is never an address for a text and never the key of a lookup, and the on-call alert does not show it.

Every ticket text and every status text goes to the caller ID (`ctx.caller`, stored as `phone` on the work order). A call with a hidden caller ID makes a ticket and no text, and the assistant reads the ticket number aloud. Because the model cannot choose a recipient, a spoken instruction such as "text this other number" cannot make the app send a text to a third party.

The one exception is set by the operator. When `BROWSER_CALL_TEXT_NUMBER` is set and the caller ID of a call is the voice number that was called, which is what a call from the admin page looks like, the ticket texts go to that number instead and the work order stores it as the text recipient. The confirmation, the status update texts and the admin resend all use the stored recipient. The model and the caller never set it, a real caller is still texted only at the caller ID, and a hidden caller ID still gets no text. The duplicate rule, the hourly cap and `check_my_request` still use the caller ID. Leave the variable empty in production.

The on-call alert shows the ticket number, unit, category, tenant name, the caller ID (or `hidden`) and the first 100 characters of the description on one line. The unit allows only letters, digits, spaces, `#` and `-`, up to 30 characters, so it cannot carry a link. The name allows only letters, spaces, hyphens, apostrophes and periods.

The model sees the last four digits of the caller number, never the full number. Numbers are masked in logs and list views and shown in full only in the detail dialogs behind the admin login.

One caller ID can make `MAX_TICKETS_PER_NUMBER_PER_HOUR` new tickets in an hour (5 by default). Past that, `report_issue` returns a tool error, makes no ticket and sends no text. A report that joins an open ticket is not counted. Calls with a hidden caller ID share one count, so hiding the number is no way round the limit. An emergency is never refused: it is logged, the transfer happens, and no text is sent for it. The count lives in the database, so every instance applies it. It is a limit on one number, not on a campaign that uses many numbers.

`leave_message` stores a message for the office under the caller ID of the call (`ctx.caller`, empty when the number is hidden). The tool has no argument for the caller ID, so a spoken instruction cannot file a message under another number. The model cannot read messages: no tool lists, reads or searches them, and the tool result carries only the reference of the message that was just saved, so a caller cannot learn what another number left. There is no recipient to control either. The tool sends no text, and nothing in the message code calls the text gateway. The optional callback number must be a complete E.164 number, is kept as a note for the office, appears only behind the admin login and is never an address for anything. The name goes through the same check as the name on a work order. The text is 1 to 600 characters, and a control or format character, such as a line break or a right to left override, is refused. The admin page shows the text as text, never as markup.

One caller ID can leave `MAX_MESSAGES_PER_NUMBER_PER_HOUR` messages in an hour (5 by default). Past that, `leave_message` returns a tool error and saves nothing. Calls with a hidden caller ID share one count. The count lives in the database, so every instance applies it, and on Postgres calls from one number take turns through an advisory lock. That lock has not been exercised against a real Postgres server.

## Tenant rules

`report_issue` needs the four safety answers as real booleans. Any yes makes the work order an emergency and starts the transfer, even when the model chose another category. When an argument of such a call is refused, the transfer still happens with plain stand-in values.

A tenant reaches tickets only through the caller ID. `check_my_request` takes no argument. The only code that changes a ticket after it is logged is the admin page, behind the login, and its status change starts a new revision and texts the recipient stored on the ticket, which is the caller ID unless the operator set `BROWSER_CALL_TEXT_NUMBER` for a call from the admin page.

The admin page, behind the login, is also the only code that changes the status of an office message.

A second report joins an open ticket only from the same number. On Postgres, reports from one number take turns through an advisory lock. That lock has not been exercised against a real Postgres server.

## Call data retention

Every call keeps a row with the caller number, the transcript turns and the call events. By default they are kept forever, so existing deployments lose nothing on upgrade. Set `CALL_RETENTION_DAYS` to a number of days and the hourly pruner deletes calls that ended longer ago than that, together with their transcript and events, in small batches with the oldest first. A call that has not ended is never deleted. Work orders and office messages are business records and are not touched, even when they came from a deleted call. They keep its `call_id` as a plain reference. Webhook events are pruned after 30 days regardless of this setting.

## Webhooks

Signatures are checked in constant time over the raw body with the secret Sent returned. Both `webhook-*` and `x-webhook-*` headers are read, and requests more than five minutes from the clock are refused.

The table of seen events is keyed on a SHA-256 digest of the signed id and the body, which are the values the signature covers. The key is stored in the same transaction as the effect of the event, so a repeat changes nothing and a failure rolls back. The `x-webhook-event-id` header is not signed, so the app does not read it: a captured request that is sent again under another value of that header, or with the other header family, is a duplicate. A retry of one event carries the same body, so it is a duplicate too.

## Connections that Sent opens

In serverless mode the app refuses the handshake with `401` before the upgrade unless all of these hold:

- The three `X-Webhook-ID`, `X-Webhook-Timestamp` and `X-Webhook-Signature` headers are present.
- The timestamp is within five minutes of the clock, in either direction.
- The signature is the HMAC-SHA256 of `agent id.timestamp.` with an empty payload, keyed with the base64 decoded `SENT_VOICE_SIGNING_SECRET`, compared in constant time.
- The signed agent id is the configured agent.
- The signed id, the timestamp and the signature that matched were not accepted before. Only a handshake that passed the signature takes its key, so a forged request cannot use up a key. The `X-Webhook-Event-ID` header is not signed, so it is not read, and changing or removing it does not make a captured handshake new. The entries of the signature header that did not match are not part of the key either.

The signature covers only the agent id and the timestamp, which has a resolution of one second, so calls that start in the same second carry the same signature. A key therefore allows up to `MAX_CONCURRENT_CALLS` uses in the two seconds after its first use, and one use after that. A captured handshake that is replayed inside those two seconds can still connect, up to the call limit, so the guard limits the damage of a replay and does not rule out one made at once. A replay after that window is refused.

The set of used keys lives in the memory of one function instance and holds at most 2,048 keys for ten minutes, so across instances it is a best effort. The call log is the second check: a second `session.start` with a session id that already ran is closed with code 1008. An app without the signing secret answers `503` to every handshake. After `agent rotate-secret` the old secret stops signing at once, so rotate at a quiet moment and update the deployed variable straight away.

The `websocket_url` of an agent is checked before it goes to Sent: `wss`, a public host, and no user name, password, query or fragment, so no secret belongs in the address.

The login lockout and the browser token limit also live in memory, so they apply per function instance.

## Admin access

`ADMIN_PASSWORD` must have at least 10 characters. Settings validation raises an error and the app does not start with a shorter or an empty one, unless all of these hold: `HOST` is `127.0.0.1`, `::1` or `localhost`, the app is not on Vercel, and `VOICE_MODE` is not `serve`. In that local case an empty password leaves the admin page open and the app warns at startup. The Docker image binds `0.0.0.0`, so it always needs a password.

With a password, every admin API sits behind a signed `HttpOnly`, `SameSite=Lax` cookie valid for 12 hours. A cookie that is not a run of at most 12 ASCII digits, a dot and a signature is refused with `401`. Five failed logins in five minutes from one address are refused.

A request that is not a read (`POST` on the login, the logout and every admin change) is refused with `403` when it carries an `Origin` header whose host is not the host of the request. A request without `Origin` is allowed, because a browser sends the header on every cross-site `POST`, and the other clients that send none are not a cross-site risk. `SameSite=Lax` stays as the first defence.

`TRUST_PROXY` is the number of proxies in front of the app. When it is empty the app ignores `X-Forwarded-For` and `X-Forwarded-Proto`, except on Vercel, where it defaults to `1` so that the login lockout and the secure cookie see the client and not the Vercel edge. A value that is set wins, so `TRUST_PROXY=0` switches it off. When the proxy count is set, the server started by `python -m receptionist` accepts the forwarded headers from any address, so the app should be reachable only through the proxy.

## Browser policy headers

Every response carries `Content-Security-Policy`:

```
default-src 'self'; style-src 'self'; img-src 'self' data:;
connect-src 'self' wss: https://api.sent.dm https://*.api.sinch.com https://rtc.sinch.com;
frame-ancestors 'none'
```

The admin pages load their own script, style, font and image files, and the markup has no inline style or script, so the policy needs no `unsafe-inline` and no `unsafe-eval`. The `connect-src` list is wider than `'self' wss:` because the vendored voice client of the browser call card fetches from the Sent API (`https://api.sent.dm`, the token exchange and call events) and from the Sinch calling engine that Sent uses (`https://*.api.sinch.com` and `https://rtc.sinch.com`). The call audio goes over WebRTC, which the policy does not cover. The hosts were read from the vendored bundle. The policy has not been run against a real browser call, so a change of the voice client may need a change here.

`Strict-Transport-Security: max-age=31536000` is sent only when the request is HTTPS, as seen by the app or through `X-Forwarded-Proto` when `TRUST_PROXY` is set. The other headers are `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and `Referrer-Policy: no-referrer`.

## Secrets and logs

Keys come from environment variables. `agent create --websocket-url` and `agent rotate-secret` save the signing secret to `.env` with mode 0600 and never print it, because Sent shows it once. The API key goes only as a bearer token on the WebSocket handshake and as `x-api-key` on REST calls, never in a URL or a log line.

Every database engine is created with `hide_parameters=True`, so a database error in the log names the statement and never the phone numbers, names and descriptions that were bound to it.

## Other measures

A body size limit, static files confined to their folder, and a limit of three texts per call.
