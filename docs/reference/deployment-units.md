# Deployment units

**Reference** — exact facts to look up.

The Quadlet units, volumes and container image tags.

ODIN runs as two containers in one podman pod, defined by the
[Quadlet](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html) files in
[`deploy/quadlet/`](https://github.com/Emrys-Merlin/odin/tree/main/deploy/quadlet). They are
written for rootless podman ≥ 5.0 under a dedicated user, installed in
`~/.config/containers/systemd/`. Installing them is part of
[First deployment](../tutorials/first-deployment.md).

## Host layout

Where [First deployment](../tutorials/first-deployment.md) puts things. The
[operate how-to guides](../how-to/operate/upgrade.md) assume this layout; if yours differs,
adjust their paths.

| What | Where |
|---|---|
| User running ODIN | `odin`, with lingering enabled; a shell as `odin`: `sudo machinectl shell odin@` (`sudo -u` and `su` give no `systemctl --user`) |
| Clone of this repo | `~/odin-src/` — source of the unit files and `config.example.toml` |
| Quadlet units | `~/.config/containers/systemd/` (`odin.pod`, `*.container`, `*.volume`) |
| Env file | `~/odin/odin.env`, mode `600` — see [`odin.env.example`](#odinenvexample) |
| Config file | `~/odin/config/config.toml`, optional avatar image next to it; mounted at `/config` |
| Named volumes | `odin-signal`, `odin-data` under `~/.local/share/containers/storage/volumes/` — see [Volumes and mounts](#volumes-and-mounts) |
| Host status | `~/odin/host-status/`, mounted read-only at `/host-status` — see [Volumes and mounts](#volumes-and-mounts) |
| Auto-update status (optional) | script `~/.local/bin/odin-auto-update-status`, drop-in `~/.config/systemd/user/podman-auto-update.service.d/odin-auto-update-status.conf`, file `~/odin/host-status/auto-update.json` — see [Auto-update status](#auto-update-status) |
| Snapshot before auto-update (optional) | script `~/.local/bin/odin-signal-snapshot`, drop-in `~/.config/systemd/user/podman-auto-update.service.d/odin-signal-snapshot.conf`, tarballs in `~/odin/snapshots/` — see [Snapshot before auto-update](#snapshot-before-auto-update) |

`~` is the home directory of `odin`.

## Files

| File | Defines | systemd service |
|---|---|---|
| `odin.pod` | the pod `odin-pod` | `odin-pod.service` |
| `signal-api.container` | the container `signal-api` (signal-cli-rest-api) | `signal-api.service` |
| `odin.container` | the container `odin` (the bot) | `odin.service` |
| `odin-signal.volume` | the named volume `odin-signal` | `odin-signal-volume.service` |
| `odin-data.volume` | the named volume `odin-data` | `odin-data-volume.service` |
| `odin.env.example` | template of the env file `~/odin/odin.env`; not a unit | — |

Every unit except the volumes has `WantedBy=default.target`, so it starts with the user's
systemd instance (at boot, with lingering enabled).

### `odin.pod`

| Setting | Value | Effect |
|---|---|---|
| `PodName` | `odin-pod` | Not `odin`: pods and containers share one name space, and the bot container is `odin`. |
| `PublishPort` | commented out: `127.0.0.1:8081:8081` | Opt-in: publishes the [health endpoint](health-endpoint.md) on one host address. See [Monitor ODIN](../how-to/operate/monitor.md#publish-the-port). |

Both containers share the pod's network namespace: `odin` reaches the Signal API at
`http://localhost:8080`. By default no port is published to the host.

### `signal-api.container`

| Setting | Value |
|---|---|
| `ContainerName` | `signal-api` |
| `Pod` | `odin.pod` |
| `Image` | `docker.io/bbernhard/signal-cli-rest-api:latest` |
| `AutoUpdate` | `registry` |
| `Environment` | `MODE=json-rpc` |
| `Volume` | `odin-signal.volume:/home/.local/share/signal-cli` |
| `Restart` / `RestartSec` | `always` / `10` |
| `TimeoutStartSec` | `900` (the first start pulls the image) |

### `odin.container`

| Setting | Value |
|---|---|
| `ContainerName` | `odin` |
| `Pod` | `odin.pod` |
| `Wants` / `After` | `signal-api.service` |
| `Image` | `ghcr.io/emrys-merlin/odin:0` — the major tag, see [Image tags](#image-tags) |
| `AutoUpdate` | `registry` |
| `EnvironmentFile` | `%h/odin/odin.env` |
| `Volume` | `%h/odin/config:/config:ro` |
| `Volume` | `odin-data.volume:/data` |
| `Volume` | `%h/odin/host-status:/host-status:ro` |
| `Environment` | `ODIN_AUTO_UPDATE_STATUS=/host-status/auto-update.json` |
| `HealthCmd` | `odin health --setup-ok` |
| `HealthInterval` | `30s` |
| `HealthTimeout` | `15s` |
| `HealthRetries` | `3` |
| `HealthStartPeriod` | `2m` |
| `Notify` | `healthy` |
| `ExecStartPre` | `/usr/bin/mkdir -p %h/odin/host-status` (so the mount never fails) |
| `Restart` / `RestartSec` | `always` / `10` |
| `TimeoutStartSec` | `900` (pulling the image and waiting for the first healthy check) |

`%h` is the home directory of the user running the units.

The health check asks the bot's [health endpoint](health-endpoint.md). `--setup-ok` counts
"waits for `odin setup`" (`setup_pending`) as healthy, so a first start before setup, or a
re-registration, is not stopped. Waiting for the Signal API is not `setup_pending`: an
unreachable API, or one whose account list ODIN cannot read (see
[Reasons](health-endpoint.md#reasons)), fails the check. Failed checks within the first 2
minutes do not count.
`Notify=healthy` makes `odin.service` count as started only once a check passed: until then
`systemctl --user start` / `restart odin` waits (at most `TimeoutStartSec`, then the start fails
and the unit restarts after `RestartSec`), and `podman auto-update` rolls back an image whose
unit does not get healthy in that time — also an ODIN image that cannot read the Signal API's
account list. An unhealthy container is not restarted once it has started (no
`HealthOnFailure=`); it only shows as `unhealthy` in `podman ps`. The rollback covers only the
unit that was updated: when an update of `signal-api` breaks ODIN (say, its account list in a
format ODIN cannot read), `signal-api` itself starts fine and stays, and `odin` only turns
`unhealthy`. The image's default command is `odin run`, which waits instead of exiting while
ODIN is not set up, so the container keeps
running and `podman exec -it odin odin setup` works.

### Volumes and mounts

| Host side | Container | Mounted in | Holds |
|---|---|---|---|
| volume `odin-signal` | `/home/.local/share/signal-cli` | `signal-api` | signal-cli data: ODIN's Signal account keys. Losing it means registering the number again. Must be backed up. |
| volume `odin-data` | `/data` | `odin` | the state database `odin.db`: sent actions, reactions, chat changes, the chosen group IDs |
| directory `~/odin/config` | `/config`, read-only | `odin` | `config.toml` and an optional avatar image next to it |
| directory `~/odin/host-status` | `/host-status`, read-only | `odin` | status files the host writes for ODIN: `auto-update.json` ([Auto-update status](#auto-update-status)). Empty without the optional wrapper. The directory is mounted, not the file, so a file replaced by a rename shows up in the container. |

Named volumes are created on the first start of their service and are not removed by stopping
or removing the containers. Backing them up: [Back up and restore](../how-to/operate/backup-restore.md).

### `odin.env.example`

Copied to `~/odin/odin.env` (mode `600`). Format: `KEY=value`, one per line, no quotes, no
spaces around `=`.

| Variable | In the example |
|---|---|
| `SIGNAL_NUMBER` | set, placeholder `+49XXXXXXXXXXX` |
| `FLAT_GROUP_ID`, `DINNER_GROUP_ID` | commented out |
| `ODIN_LOG_LEVEL` | commented out, `INFO` |
| `ODIN_HEALTH_PORT` | commented out, `8081` |

`SIGNAL_API_URL`, `ODIN_CONFIG` and `ODIN_DB` are not in the env file: the default URL and the
image presets fit the pod. All variables: [Configuration](configuration.md#environment-variables).

## Snapshot before auto-update

Optional, in
[`deploy/systemd/`](https://github.com/Emrys-Merlin/odin/tree/main/deploy/systemd): exports the
`odin-signal` volume to a tarball right before `podman auto-update` updates `signal-api`.
Installing it: [Snapshot the Signal volume before updates](../how-to/operate/snapshot-before-update.md).

| File in the repo | Installed as | Is |
|---|---|---|
| `odin-signal-snapshot` | `~/.local/bin/odin-signal-snapshot`, mode `755` | bash script that takes the snapshot |
| `podman-auto-update.service.d/odin-signal-snapshot.conf` | `~/.config/systemd/user/podman-auto-update.service.d/odin-signal-snapshot.conf` | systemd drop-in for podman's own `podman-auto-update.service` (user instance), started daily by `podman-auto-update.timer` |

### `odin-signal-snapshot.conf`

| Setting | Value | Effect |
|---|---|---|
| `Environment` | `ODIN_SNAPSHOT_DIR=%h/odin/snapshots` | where the tarballs go |
| `Environment` | `ODIN_SNAPSHOT_KEEP=5` | how many snapshots are kept |
| `ExecStartPre` | `%h/.local/bin/odin-signal-snapshot` | runs the script before `podman auto-update`; when it fails, `podman auto-update` does not run and the unit is `failed` |

### `odin-signal-snapshot`

Environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `ODIN_SNAPSHOT_DIR` | `~/odin/snapshots` | directory of the snapshots; created with mode `700` |
| `ODIN_SNAPSHOT_KEEP` | `5` | number of snapshots kept, newest first; a whole number ≥ 1 |
| `ODIN_SNAPSHOT_FORCE` | unset | `1`: take a snapshot without checking for a pending update |

What it does, in order:

1. Sets mode `600` on the `odin-signal-*.tar` already in `ODIN_SNAPSHOT_DIR` (earlier versions
   of the script left them `644`), on every run, also when it then takes no snapshot.
2. `signal-api.service` not active: exits 0, no snapshot (auto-update updates only running
   containers).
3. Checks `podman auto-update --dry-run`. No update pending for the container `signal-api`:
   exits 0, no snapshot. The check fails: takes the snapshot anyway.
4. Writes `odin-signal-<YYYYmmdd>-<HHMMSS>.txt`: `taken=` (time), `image=` and `image_id=` of the
   running `signal-api` container, and `BUILD_VERSION=` (the image's version, the Docker Hub tag)
   when the image sets it.
5. Stops `signal-api.service`, runs `podman volume export odin-signal` to
   `odin-signal-<YYYYmmdd>-<HHMMSS>.tar` (mode `600`, whatever mode podman would give it), starts
   `signal-api.service` again. It is started again also when the export fails.
6. Deletes all but the newest `ODIN_SNAPSHOT_KEEP` tarballs (with their `.txt` files) and
   leftover `*.part` files of failed runs.

Exit status: `0` when a snapshot was written or none was needed; non-zero when one was needed
but could not be written, or `ODIN_SNAPSHOT_KEEP` is invalid (`2`). Its messages start with
`odin-signal-snapshot:` and go to the journal of `podman-auto-update.service`.

The tarball has the format of `podman volume export`; restore it with `podman volume import`
([Restore one volume from a tarball](../how-to/operate/backup-restore.md#restore-one-volume-from-a-tarball)).

## Auto-update status

Optional, in
[`deploy/systemd/`](https://github.com/Emrys-Merlin/odin/tree/main/deploy/systemd): runs
`podman auto-update` through a wrapper that records how it went in a file ODIN reports under
`auto_update` in [`/health`](health-endpoint.md#auto-update). Installing it:
[Report auto-updates in /health](../how-to/operate/report-auto-update.md).

| File in the repo | Installed as | Is |
|---|---|---|
| `odin-auto-update-status` | `~/.local/bin/odin-auto-update-status`, mode `755` | bash script: the wrapper (`run`) and the recorder of blocked runs (`stop-post`) |
| `podman-auto-update.service.d/odin-auto-update-status.conf` | `~/.config/systemd/user/podman-auto-update.service.d/odin-auto-update-status.conf` | systemd drop-in for podman's own `podman-auto-update.service` (user instance) |

### `odin-auto-update-status.conf`

| Setting | Value | Effect |
|---|---|---|
| `Environment` | `ODIN_HOST_STATUS_DIR=%h/odin/host-status` | where the status file goes |
| `ExecStart` | empty, then `%h/.local/bin/odin-auto-update-status run` | replaces podman's `ExecStart=podman auto-update` (the empty line clears it first) |
| `ExecStopPost` | `-%h/.local/bin/odin-auto-update-status stop-post` | runs after every start of the unit, also when an `ExecStartPre=` failed; its own failure is ignored (`-`) |

podman's `ExecStartPost=podman image prune -f` stays and runs, as before, only after a run that
succeeded. The drop-in sets nothing that
[`odin-signal-snapshot.conf`](#odin-signal-snapshotconf) sets, so both can be installed: the
snapshot runs first (`ExecStartPre=`), then the update through the wrapper.

### `odin-auto-update-status`

| Command | Run as | Does |
|---|---|---|
| `run` | `ExecStart=` | Runs `podman auto-update --format '{{.ContainerName}} {{.Updated}}'`, prints its output to the journal, writes the status file and exits with the exit status of `podman auto-update` (so the unit fails exactly when it did without the wrapper). |
| `stop-post` | `ExecStopPost=` | Writes the status file only if `run` did not write it in this start of the unit (compared by systemd's `$INVOCATION_ID`): `blocked` when `run` never started and the unit did not succeed (`$SERVICE_RESULT`), `failed` when `run` started but was stopped before it wrote anything (a timeout). Otherwise leaves the file alone. |

| Variable | Default | Meaning |
|---|---|---|
| `ODIN_HOST_STATUS_DIR` | `~/odin/host-status` | directory of the status file; created if missing |

`result` of `run`, from the per-container output (not the exit status: `podman auto-update` exits
non-zero after a rollback too):

| Output of `podman auto-update` | `result` |
|---|---|
| a container `failed`, or any value other than `true`, `false`, `rolled back` | `failed` |
| otherwise a container `rolled back` | `rolled_back` |
| otherwise non-zero exit status (failed before or outside any container) | `failed` |
| otherwise | `ok` (also with no auto-update containers at all) |

### `auto-update.json`

Written to a temporary file in the same directory and renamed, so a reader never sees half a
file; mode `644`, so the container's user can read it. Messages of the script start with
`odin-auto-update-status:` and go to the journal of `podman-auto-update.service`.

```json
{"version": 1, "last_run": "2026-10-25T00:04:51Z", "result": "rolled_back", "units": {"odin": "rolled back", "signal-api": "false"}, "invocation": "5c0e…", "exit_status": 125}
```

| Key | Type | Meaning |
|---|---|---|
| `version` | number | Format version, `1`. |
| `last_run` | string | When the result was recorded, UTC, `YYYY-MM-DDTHH:MM:SSZ`. |
| `result` | string | `ok`, `rolled_back`, `failed` or `blocked`. |
| `units` | object | Container name → Podman's `Updated` value (`true`, `false`, `rolled back`, `failed`). Keyed by container, not by systemd unit: in a pod, Podman reports the pod's unit (`odin-pod.service`) for every container. Each name appears once; should Podman report a name twice, the worse value is kept (`failed` or any unknown value, then `rolled back`, `true`, `false`; the first on a tie). Empty for `blocked` and when no container was reported. |
| `invocation` | string | systemd's `$INVOCATION_ID` of the run (`manual-<pid>` outside systemd). |
| `exit_status` | number or string | From `run`: the exit status of `podman auto-update`. From `stop-post`: systemd's `$EXIT_STATUS`. |
| `service_result`, `exit_code` | string | From `stop-post` only: systemd's `$SERVICE_RESULT` and `$EXIT_CODE`. |

ODIN reads `last_run`, `result` and `units` and ignores other keys; a file without a valid
`last_run` (with a time zone) and `result` reads as `unknown`.

## Container image

`ghcr.io/emrys-merlin/odin`, public, built from
[`Containerfile`](https://github.com/Emrys-Merlin/odin/blob/main/Containerfile).

### Image tags

Every release `vX.Y.Z` pushes the same image under these tags:

| Tag | Example (`v0.4.2`) | Points to |
|---|---|---|
| `X.Y.Z` | `0.4.2` | exactly this release |
| `X.Y` | `0.4` | the latest release of `0.4` |
| `X` | `0` | the latest release of major version `0` |
| `latest` | `latest` | the latest release |
| commit SHA | full 40-character SHA | the image built from that commit of `main` |

Deployments follow the major tag (`:0` before going live, `:1` after), not `latest`:
`podman auto-update` then pulls new minor and patch releases but never a new major version.
A new major version means editing `Image=` in `odin.container`. `release:none` merges push no
image. How releases are made: [Release](../how-to/develop/release.md).

### Image presets

| Preset | Value |
|---|---|
| `ENTRYPOINT` | `odin` |
| `CMD` | `run` |
| `ODIN_CONFIG` | `/config/config.toml` |
| `ODIN_DB` | `/data/odin.db` |
| `VOLUME` | `/config`, `/data` |
| `USER` | `odin` (UID 1000, GID 1000); owns `/data` |
| `WORKDIR` | `/app` |
| `PYTHONUNBUFFERED` | `1` (logs reach stdout at once) |

Labels: `org.opencontainers.image.version` (the release version, `X.Y.Z`) and
`org.opencontainers.image.revision` (the commit SHA). An image built locally without
`--build-arg VERSION=…` reports version `0.0.0+unknown`.
