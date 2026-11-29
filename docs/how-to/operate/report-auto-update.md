# Report auto-updates in /health

**How-to guide** — steps for one task you already know you want to do.

Let ODIN's health endpoint tell you when the nightly `podman auto-update` rolled back, failed or
was blocked, so a monitor can alert you.

Without this, a failed or rolled-back update shows only in the host's journal: ODIN runs in a
container and cannot see it. A small wrapper around `podman auto-update` writes the result to a
file that ODIN reads and reports under `auto_update` in `/health`, as a warning that never makes
ODIN `down`. What the files do exactly:
[Auto-update status](../../reference/deployment-units.md#auto-update-status); what `/health`
says: [Auto-update](../../reference/health-endpoint.md#auto-update).

!!! note "Assumed setup"

    Commands run as the `odin` user (`sudo machinectl shell odin@`), with files where
    [First deployment](../../tutorials/first-deployment.md) puts them: see
    [Host layout](../../reference/deployment-units.md#host-layout). Adjust the paths if your
    setup differs. Automatic updates are on ([Upgrade](upgrade.md#turn-on-automatic-updates)).

## Install the wrapper

1. Install the script and the drop-in from the clone of the repo, and create the directory that
   is mounted into the container:

    ```bash
    git -C ~/odin-src pull
    install -D -m 755 ~/odin-src/deploy/systemd/odin-auto-update-status ~/.local/bin/odin-auto-update-status
    install -D -m 644 \
        ~/odin-src/deploy/systemd/podman-auto-update.service.d/odin-auto-update-status.conf \
        ~/.config/systemd/user/podman-auto-update.service.d/odin-auto-update-status.conf
    mkdir -p ~/odin/host-status
    ```

2. Give the `odin` container the read-only mount of `~/odin/host-status`. If your
   `~/.config/containers/systemd/odin.container` has no `host-status` line yet, copy the unit
   from the repo. This overwrites local edits to it, e.g. a pinned `Image=` from a
   [rollback](rollback.md); make them again afterwards.

    ```bash
    grep host-status ~/.config/containers/systemd/odin.container \
        || cp ~/odin-src/deploy/quadlet/odin.container ~/.config/containers/systemd/
    ```

3. Reload systemd, restart ODIN, and check that the drop-in is picked up:

    ```bash
    systemctl --user daemon-reload
    systemctl --user restart odin
    systemctl --user cat podman-auto-update.service
    ```

    The output ends with the drop-in: an empty `ExecStart=`, then
    `ExecStart=…/odin-auto-update-status run` and
    `ExecStopPost=-…/odin-auto-update-status stop-post`. With the
    [snapshot](snapshot-before-update.md) installed, its drop-in with `ExecStartPre=` is listed
    too; the two work together.

## Check that it works

Run the update once by hand, through the service, so the wrapper runs as it will at night.
This is a real auto-update: whatever is pending is updated now.

```bash
systemctl --user start podman-auto-update.service
cat ~/odin/host-status/auto-update.json
podman exec odin odin health
```

The file shows `"result": "ok"` and each container (`odin`, `signal-api`) with `true` or `false`. `odin health` prints `up`
and no `warning:` line about `podman auto-update`. With the health port
[published](monitor.md#publish-the-port), the body shows the same under `auto_update`:

```bash
curl -s http://127.0.0.1:8081/health
```

Until the first run, `result` is `unknown`.

## Get alerted

Add a check on `auto_update.result` to your monitor:
[Monitor ODIN](monitor.md#alert-on-a-failed-auto-update).

## When it reports a problem

The warning in `/health` (and in `podman exec odin odin health`) names the result; the journal
has the details:

```bash
journalctl --user -u podman-auto-update -e
```

| `result` | What to do |
|---|---|
| `rolled_back` | The new image of the named container did not start or get healthy, and the old one runs again. Nothing is broken now; find out why ([Roll back](rollback.md)) and wait for a fixed release. |
| `failed` | Look for the error in the journal: a registry not reachable, a full disk, a unit that failed to start. The next night tries again. |
| `blocked` | A step before the update failed, usually the [snapshot](snapshot-before-update.md#when-the-snapshot-fails). Nothing was updated. |
| `stale` | No run was recorded for two days: check that `podman-auto-update.timer` is listed in `systemctl --user list-timers`, and that the drop-in is still installed. |

The warning stays until the next run ends well. To clear it right away once the cause is
fixed, run the update by hand as above.

## Remove it

```bash
rm ~/.config/systemd/user/podman-auto-update.service.d/odin-auto-update-status.conf
rm ~/.local/bin/odin-auto-update-status ~/odin/host-status/auto-update.json
systemctl --user daemon-reload
```

`podman auto-update` runs directly again, and `/health` reports `unknown`. The mount in
`odin.container` can stay; the directory stays empty.
