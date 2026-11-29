# Roll back

**How-to guide** — steps for one task you already know you want to do.

Go back to an earlier image.

!!! note "Assumed setup"

    Commands run as the `odin` user (`sudo machinectl shell odin@`), with files where
    [First deployment](../../tutorials/first-deployment.md) puts them: see
    [Host layout](../../reference/deployment-units.md#host-layout). Adjust the paths if your
    setup differs.

## A new image does not start

Nothing to do: when a unit fails to start after an update, `podman auto-update` puts the previous
image back by itself. For `odin`, "started" means healthy (`Notify=healthy`): an image whose bot
runs but stays unhealthy for 15 minutes — say, it never reaches the Signal API, never finishes a
tick or never opens its event connection — is rolled back too. Check that it did:

```bash
journalctl --user -u podman-auto-update
podman exec odin odin --version
```

## A release starts but misbehaves

Pin the last good version. Exact version tags never move, so auto-update leaves a pinned unit
alone.

1. Find the last good version on the repo's
   [Releases](https://github.com/Emrys-Merlin/odin/releases) page. Read the release notes of the
   versions you skip back over: an older version may not read a database changed by a newer
   one (see [Schema version](../../reference/state-database.md#schema-version)).
2. Set it in `~/.config/containers/systemd/odin.container`:

    ```ini
    Image=ghcr.io/emrys-merlin/odin:0.4.0
    ```

3. Reload and restart:

    ```bash
    systemctl --user daemon-reload && systemctl --user restart odin
    podman exec odin odin --version
    ```

Once a fixed release is out, set `Image=` back to the major tag (`ghcr.io/emrys-merlin/odin:0`)
the same way, so auto-update follows releases again.

## The Signal API misbehaves after an update

Podman does not roll `signal-api` back by itself when its update breaks ODIN: `signal-api` starts
fine, only `odin` turns unhealthy ([why](../../explanation/reliability.md#updates-of-the-signal-api)).
An [external monitor](monitor.md) on `/health` is what tells you. Go back to the previous image
by hand.

1. Find the tag to go back to. If you [take snapshots before updates](snapshot-before-update.md),
   the `.txt` file of the snapshot taken right before the update (normally the newest one in
   `~/odin/snapshots/`) names the version that ran before it:

    ```bash
    ls ~/odin/snapshots/
    cat ~/odin/snapshots/odin-signal-20261129-000105.txt
    ```

    Use its `BUILD_VERSION` as the tag. Otherwise pick the tag before the current one on
    [Docker Hub](https://hub.docker.com/r/bbernhard/signal-cli-rest-api/tags);
    `podman exec odin odin setup --status` shows the current version.

2. Pin it in `~/.config/containers/systemd/signal-api.container`, so that auto-update does not
   pull the new image again:

    ```ini
    Image=docker.io/bbernhard/signal-cli-rest-api:0.101
    ```

3. Reload and restart:

    ```bash
    systemctl --user daemon-reload && systemctl --user restart signal-api
    podman exec odin odin health
    ```

    If `odin health` says `up` (after a minute), you are done.

4. If `signal-api` does not stay up and its log (`journalctl --user -u signal-api -e`) shows

    ```text
    java.sql.SQLException: Database has been updated by a newer signal-cli version
    ```

    the update has migrated the account database, and the older image cannot read it. Put the
    Signal volume back as it was before the update:
    [restore one volume from a tarball](backup-restore.md#restore-one-volume-from-a-tarball)
    with the snapshot taken right before the update (the `.tar` next to the `.txt` from step 1),
    or else with your newest backup from before the update. Keep the pinned image from step 2.
    Messages that arrived after the snapshot or backup was taken are lost with the restore.

    Without any copy from before the update, go back to `:latest` instead and wait for an ODIN
    release that supports the new version.

5. Unpin it — `Image=docker.io/bbernhard/signal-cli-rest-api:latest`, then step 3 again — as
   soon as an ODIN release supports the new Signal API version (its release notes say so; ODIN
   itself updates through auto-update). Do not wait long: Signal stops accepting clients that
   are a few months old. The new image migrates the database again on its first start, which is
   fine now.

## Roll back the whole machine

For a bad change that is not about the image (a broken database, a botched edit on the
machine), restore a backup instead: the whole machine from your host's backup (on Proxmox:
[restore the whole VM](backup-restore.md#restore-the-whole-vm)), or a single volume
[from a tarball](backup-restore.md#restore-one-volume-from-a-tarball).
