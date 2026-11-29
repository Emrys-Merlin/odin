# Reliability

**Explanation** — background: how ODIN behaves and why.

How ODIN never posts twice and catches up after downtime.

ODIN runs on a small home server that gets restarted, upgraded and occasionally goes down. The
weekly cycle must survive all of that without guests getting two announcements — or none.

## A reconcile loop, not a timer

The scheduler is a *reconcile loop*: on every tick it computes what should have happened by now
from config + state, and does what is missing. It never "sleeps until Tuesday".

A timer would lose its place on every restart and would need to be rebuilt from scratch whenever
someone moves a time from the chat. The reconcile loop has no such state to lose: restarts and
missed ticks are therefore safe, and a changed schedule simply takes effect on the next tick.

## Nothing is ever posted twice

State lives in SQLite. Every action is recorded once sent; **nothing is ever posted twice**.

The one exception: a send that times out while waiting for Signal's answer is retried, though it
may have gone out. For that case ODIN chooses *at least once* over *at most once* — a missing
cancellation is worse than a duplicate. A send that Signal accepted is recorded even if its
answer can't be read.

## Unreadable send responses

To count reactions, ODIN must know which message they belong to, and it learns that from
Signal's answer to the send. If that answer is unreadable for the flat poll or the announcement,
ODIN cannot tell which message the 👍 belong to. It then tells the flat group once (a German
notice, not a template — it explains a fault of ODIN, so it must work whatever the templates
say):

- **Flat poll:** it asks again, and the 👍 on that new message count instead.
- **Announcement:** it warns that the tally will show 0, so the 👍 must be counted by hand.

<div class="chat" data-group="Flat group" markdown>
<div class="msg" markdown>
<span class="sender">Odin 🍽️</span>
⚠️ Meine Frage zum Essen am Sonntag ist rausgegangen, aber ich kann die 👍 darauf nicht
zählen (Signal hat mir nicht gesagt, welche Nachricht es war).
Bitte reagiert stattdessen auf diese Nachricht mit 👍, wenn das Essen stattfindet – bis
Mittwoch 18:00. Ohne 👍 hier sage ich das Essen ab.
</div>
</div>

`/status` shows such a message as "nicht zählbar". Once a week is
[cancelled via `/cancel`](weekly-cycle.md#cancelling-from-the-chat) no reactions are needed any
more, so neither notice is sent for it.

## Catch-up

An action that is late (bot was down) is still performed while within a grace window — by
default until dinner starts — and skipped after that. A flat ask on Thursday is still useful; an
announcement after dinner has started is not. The window is `catch_up_grace` in the
[configuration](../reference/configuration.md). Skipped actions are recorded as skipped, so
`/status` can show them and they are not tried again. During a
[hiatus](weekly-cycle.md#taking-a-break) every step is recorded as skipped at its time, so after
`/resume` there is nothing to catch up.

## Health

ODIN can fail without crashing: Signal refuses its sends, or its event connection keeps dropping
and reactions are lost. The logs say so, but nobody reads them until something has gone wrong,
and a check from outside the VM only sees that the container runs. So ODIN reports whether it can
do its job at `GET /health` (see [Health endpoint](../reference/health-endpoint.md)).

**Healthy** means: the reconcile loop keeps finishing its ticks, no step has failed to send for
more than 15 minutes, the event connection to the Signal API is up (a reconnect within 2 minutes
does not count), and ODIN is not waiting for setup or for the API. Sleeping during a
[hiatus](weekly-cycle.md#taking-a-break) is healthy: the loop keeps ticking, it just has nothing
to send. A message whose reactions cannot be counted is only a warning: the flat group is told
already, there is nothing for the operator to do.

The nightly `podman auto-update` happens outside the container, where ODIN cannot see it. With
an optional wrapper on the host, it records each run in a file that ODIN reads and reports
([Report auto-updates in /health](../how-to/operate/report-auto-update.md)). A rolled-back,
failed or blocked update is a warning too, never `down`: the containers keep running as they
were, the bot still works, and `down` would also fail Podman's own health check — louder than
the problem. A monitor that should alert on it checks that result instead of the status. A run
that is too old is reported as well, since a timer that stopped firing fails silently.

The endpoint is **pull-based**: ODIN pushes no alerts. Whoever wants to know asks — Podman's
health check, or any uptime monitor that can reach the port. That needs no secret and no outbound configuration in
ODIN, and nothing changes for an installation that never asks. An alert sent by ODIN would also
fail exactly when it is needed most: when ODIN, or its Signal API, is the problem. Answering
reads only what the loop already recorded, never the Signal API, so frequent polling adds no
load and no new way to fail.

The same answer serves Podman: the unit counts as started only once ODIN is healthy, so
`podman auto-update` rolls back an image that runs but cannot work, not only one that crashes.
Waiting for `odin setup` counts as healthy there, since a new image cannot fix that and a first
start must not be stopped in the middle of the wizard. Waiting for the Signal API does not
count: neither one that is not reachable nor one whose account list ODIN cannot read. In the
second case ODIN cannot tell whether its number is registered; calling that "not set up" would
send the operator to `odin setup` for an account that is most likely fine. Steps: [Monitor ODIN](../how-to/operate/monitor.md).

## Updates of the Signal API

The Signal API image (`signal-api`) follows `:latest` and is updated by `podman auto-update`
every night. Signal stops accepting clients that are a few months old, so pinning it to a known
version would trade a rare breaking update for a certain outage later.

Most updates change nothing ODIN notices. Now and then one changes the shape of an answer ODIN
reads — say, the account list. Podman's rollback does not catch that: it judges each updated
unit by whether that unit starts, and `signal-api` starts fine. Only `odin` turns unhealthy, and
it was not the unit that was updated. So nothing rolls back, and the containers keep running
with a bot that cannot work.

Rolling `signal-api` back automatically (a health check of its own, so that Podman reverts it)
would not help either. A new signal-cli migrates its account database on its first start, and
the older image refuses to start on a migrated database. Podman's rollback puts back only the
image, never the volume, so an automatic rollback would replace a bot that cannot read the API
with an API that does not start.

ODIN therefore splits the job in two:

- **Noticing** is left to [`/health`](../reference/health-endpoint.md): an account list ODIN
  cannot read has its own reason there, and an external monitor that asks `/health` alerts
  someone ([Monitor ODIN](../how-to/operate/monitor.md)). Without such a monitor, a breaking
  update goes unnoticed until the next dinner goes wrong.
- **Going back** is done by hand, and needs the Signal volume as it was before the update.
  A daily backup of the machine is usually scheduled at a fixed time; if that time is after the
  nightly auto-update, the newest backup from before an update is almost a day old, and every
  message in between is lost with a restore. An optional
  [snapshot right before each update](../how-to/operate/snapshot-before-update.md) closes that
  gap. It stops `signal-api` for the few seconds of the export, because signal-cli keeps an
  SQLite database open and writes to it whenever a message arrives; a copy taken while it runs
  could be torn. If the snapshot cannot be written, the update waits a night rather than
  happen without a way back. Steps: [Roll back](../how-to/operate/rollback.md#the-signal-api-misbehaves-after-an-update).
