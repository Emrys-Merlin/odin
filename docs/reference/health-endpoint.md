# Health endpoint

**Reference** — exact facts to look up.

`GET /health`: whether ODIN can do its job, for Podman's health check and external monitors.

`odin run` serves it on all interfaces inside the container, on port `ODIN_HEALTH_PORT` (default
`8081`, `0` turns it off; see [Configuration](configuration.md#environment-variables)). The pod
publishes nothing by default; see [Deployment units](deployment-units.md#odinpod). `odin health`
asks it from inside the container (see [CLI](cli.md)). Why it works this way:
[Reliability](../explanation/reliability.md#health).

## Requests

| Request | Status |
|---|---|
| `GET /health` (a query string is ignored) | `200` when up, `503` when down |
| `/health` with any other method | `405`, with `Allow: GET` |
| any other path | `404` |
| a request that is not HTTP | `400` |
| a request not complete within 5 s | connection closed, no answer |

Answering reads only what the bot recorded; it never calls the Signal API. Every answer is JSON
and closes the connection.

## Body

```json
{
  "status": "down",
  "reasons": ["announcement for week 2026-10-25 unsent for 40 min (SignalApiError)"],
  "warnings": [],
  "setup_pending": false,
  "version": "0.9.0",
  "auto_update": {"last_run": "2026-10-25T00:04:51Z", "result": "ok", "units": {"odin": "false", "signal-api": "true"}}
}
```

| Field | Type | Meaning |
|---|---|---|
| `status` | string | `up` (HTTP 200) or `down` (HTTP 503). Down exactly when `reasons` is not empty. |
| `reasons` | list of strings | Why ODIN is down, see [Reasons](#reasons). |
| `warnings` | list of strings | Problems that leave the status `up`, see [Warnings](#warnings). |
| `setup_pending` | boolean | `true` while ODIN only waits for `odin setup`: not set up, a wizard running, or the number not registered. `odin health --setup-ok` counts that as healthy. `false` while ODIN waits for the Signal API (not reachable, or its account list unreadable). |
| `version` | string | The running ODIN version. |
| `auto_update` | object | The last `podman auto-update` on the host, see [Auto-update](#auto-update). Never changes `status`. |

The body holds no personal data: no phone numbers, group IDs, names or message texts — only step
names, dates, durations, error class names and the host's systemd unit names.

## Reasons

Durations are whole minutes, rounded down. `<step>` is one of `flat_ask`, `nudge`,
`announcement`, `cancellation`, `tally`, `flat_ask_retry`, `announcement_notice`,
`hiatus_notice`, `introduction`; `<week>` is the dinner date of the week (`2026-10-25`).

| Reason | Down when |
|---|---|
| `starting` | ODIN has just started: it has not yet checked whether it is set up, or the bot has not finished its first reconcile tick. |
| `not ready: <why>` | `odin run` waits. `<why>` is the reason it logs: `no flat group chosen` (or dinner, or both), `odin setup is running`, `SIGNAL_NUMBER is not registered with the Signal API` (all `setup_pending`), `the Signal API is not reachable`, or `the Signal API lists its accounts in an unexpected format` (see below). |
| `last reconcile tick finished <n> min ago` | No tick has finished for more than 3 tick intervals (3 min), and no tick is in progress for less than that. |
| `no reconcile tick finished since the bot started <n> min ago` | The same, before the first tick. |
| `<step> for week <week> unsent for <n> min (<Error>)` | Sending the step has failed for more than 15 minutes, counted from its first failed attempt. `<Error>` is the class of the latest error, e.g. `SignalApiError`, `ConnectError`, `ReadTimeout`. Gone as soon as the step is sent or recorded as skipped. |
| `Signal event connection not up yet` | The bot's WebSocket to the Signal API has not been up since the bot started. |
| `Signal event connection down for <n> min` | The WebSocket has been down for more than 2 minutes; reactions are missed meanwhile. |

While `not ready` is the reason, it is the only one.

`the Signal API lists its accounts in an unexpected format`: `GET /v1/accounts` of the Signal
API answered, but in a form this ODIN version cannot read: not a list, or a non-empty list none
of whose items is a string or an object whose `number` is a string or `null`. ODIN then cannot tell whether
`SIGNAL_NUMBER` is registered, so it neither runs nor asks for `odin setup`. ODIN reads both
forms known so far: a list of numbers (signal-cli-rest-api up to 0.101) and a list of objects
with a `number` field (0.102 and later; accounts without a number are ignored). At log level
`DEBUG` the log shows the shape of the response (types and object keys, no values).

During a hiatus (`/hiatus`, see [The weekly cycle](../explanation/weekly-cycle.md#taking-a-break))
the weekly steps are recorded as skipped and nothing is sent, so none of them can be unsent:
ODIN stays `up`.

For the two steps that are not weekly, `<week>` is the dinner week of the chat command that
triggered them: for `hiatus_notice` the week in which the hiatus started, for `introduction` the
week in which `/introduce` was sent (see
[The weekly cycle](../explanation/weekly-cycle.md#introducing-odin)). A failed introduction is
retried every tick until it is posted.

## Warnings

| Warning | When |
|---|---|
| `<step> for week <week> sent, but its reactions cannot be counted` | The flat poll (`flat_ask`) or the announcement of the current week went out, but Signal's answer could not be read, so ODIN cannot count the 👍 on it. The flat group was told (see [Reliability](../explanation/reliability.md#unreadable-send-responses)). Not shown for a cancelled week, nor for the flat poll once a retry is tracked. |
| `podman auto-update at <time> rolled back: <units>` | `auto_update.result` is `rolled_back`. `<units>`: the containers Podman rolled back, comma-separated. |
| `podman auto-update at <time> failed: <units>` | `auto_update.result` is `failed`. `<units>`: the containers whose update did not end well; without them (`… failed`) `podman auto-update` failed as a whole, or was stopped. |
| `podman auto-update at <time> was blocked before it ran` | `auto_update.result` is `blocked`. |
| `podman auto-update has not run for <n> h (last run <time>: <result>)` | `auto_update.result` is `stale`. `<n>`: whole hours, rounded down; `<result>`: the result of that last run. |

`<time>` is the `last_run` of the status file, in UTC (`2026-10-25T00:04:51Z`). The bot's own
warnings come first. The auto-update warning is shown also while ODIN is `down`.

## Auto-update

What the host recorded about its last `podman auto-update`. ODIN runs in a container and cannot
see the host's systemd units, so it reads a status file that an optional wrapper on the host
writes ([Auto-update status](deployment-units.md#auto-update-status); installing it:
[Report auto-updates in /health](../how-to/operate/report-auto-update.md)). The file is read on
every request; it is small and local, so answering still calls nothing outside the container.

```json
"auto_update": {
  "last_run": "2026-10-25T00:04:51Z",
  "result": "rolled_back",
  "units": {"odin": "rolled back", "signal-api": "false"}
}
```

| Field | Type | Meaning |
|---|---|---|
| `last_run` | string or `null` | When the host recorded the run, UTC, `YYYY-MM-DDTHH:MM:SSZ`. `null` while `result` is `unknown`. |
| `result` | string | See below. |
| `units` | object | Each auto-update container, by name, and Podman's `Updated` value for it: `true` (updated), `false` (up to date), `rolled back`, `failed`. Empty when `podman auto-update` failed as a whole, was blocked, or while `result` is `unknown`. |

| `result` | Means | Warning |
|---|---|---|
| `ok` | The last run ended well: every container updated or already up to date. | no |
| `rolled_back` | A container was updated, did not start (or not get healthy), and Podman put the previous image back. Nothing failed otherwise. | yes |
| `failed` | A container's update failed, or `podman auto-update` failed as a whole (the registry not reachable, …) or was stopped before it recorded a result. | yes |
| `blocked` | The update did not run: a step before it failed, e.g. the [snapshot of the Signal volume](../how-to/operate/snapshot-before-update.md). | yes |
| `stale` | The last recorded run is older than `ODIN_AUTO_UPDATE_MAX_AGE` (default 48 h): the timer no longer runs, or the wrapper is no longer used. `last_run` and `units` are those of that run. | yes |
| `unknown` | No status file at `ODIN_AUTO_UPDATE_STATUS`, or one ODIN cannot read: a setup without the wrapper. A malformed file is logged once as a warning. | no |

A run that did not end well is a **warning only**: it never makes ODIN `down`. A failed or
rolled-back update leaves the running containers as they were, and `down` would also fail
Podman's own health check of `odin`. To be alerted, check `result` with a monitor:
[Monitor ODIN](../how-to/operate/monitor.md#alert-on-a-failed-auto-update). The body separates
keys from values with `": "`, and `result` is the only key of that name, so a keyword monitor
can look for the text `"result": "ok"`.
