# Signal API fixtures

Response and WebSocket message shapes of signal-cli-rest-api (`MODE=json-rpc`) used by the
parsing and REST client tests. Phone numbers, UUIDs and group IDs are made up.

**Not recorded from real Signal.** Cloud sessions cannot reach Signal, so these files were built
by hand from the sources of signal-cli-rest-api (`src/api/api.go`, `src/client/client.go`,
`src/client/jsonrpc2.go`) and signal-cli (`RegisterCommand`, `VerifyCommand`, `CommandUtil`,
`RegistrationManagerImpl`, `SignalJsonRpcCommandHandler`), as of 2026-10. Check them against
real responses when the bot is registered and fix the files (and the matching code) where they
differ:

- `errors.json` — error responses of the admin endpoints (all HTTP 400 with
  `{"error": "<message>"}`, plus a 429 and a non-JSON body). Each `case` has a test in
  `tests/test_signal_errors.py`. The full messages are guesses around the substrings ODIN
  matches on; only the substrings matter.
- `about.json` — `GET /v1/about`.
- `accounts.json`, `accounts_objects.json` — `GET /v1/accounts`: a list of numbers up to
  signal-cli-rest-api 0.101, a list of objects since 0.102. The second object is an account
  without a number (`"number": null`). The object form was taken from a real 0.102 response
  (2026-11, issue #167), with the values made up.
- `direct_message.json` — a direct (non-group) text message as received on `/v1/receive`.
- `text_message.json`, `group_reply_jsonrpc.json` — group text messages; the second is a reply
  (`quote`) from a sender with a hidden number, wrapped in a JSON-RPC notification.
- `sync_message_jsonrpc.json` — a group message sent from another device of ODIN's own account
  (`syncMessage.sentMessage`); ODIN ignores it.
- `groups.json` — the third group (`Buchclub`, `"member": false`) is one ODIN is only invited to.
