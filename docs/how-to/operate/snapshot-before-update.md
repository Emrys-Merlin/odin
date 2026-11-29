# Snapshot the Signal volume before updates

**How-to guide** — steps for one task you already know you want to do.

Copy the `odin-signal` volume to a tarball right before `podman auto-update` updates the Signal
API, so that an update that breaks ODIN can be undone.

A new Signal API image can migrate the account database on its first start, and an older image
cannot read it afterwards. Podman's rollback puts back only the image, never the volume, and a
daily machine backup may be almost a day old by then. Why this matters:
[Reliability](../../explanation/reliability.md#updates-of-the-signal-api). What the files do
exactly: [Snapshot before auto-update](../../reference/deployment-units.md#snapshot-before-auto-update).

!!! note "Assumed setup"

    Commands run as the `odin` user (`sudo machinectl shell odin@`), with files where
    [First deployment](../../tutorials/first-deployment.md) puts them: see
    [Host layout](../../reference/deployment-units.md#host-layout). Adjust the paths if your
    setup differs. Automatic updates are on ([Upgrade](upgrade.md#turn-on-automatic-updates)).

## Install the snapshot

1. Install the script and the drop-in from the clone of the repo:

    ```bash
    git -C ~/odin-src pull
    install -D -m 755 ~/odin-src/deploy/systemd/odin-signal-snapshot ~/.local/bin/odin-signal-snapshot
    install -D -m 644 \
        ~/odin-src/deploy/systemd/podman-auto-update.service.d/odin-signal-snapshot.conf \
        ~/.config/systemd/user/podman-auto-update.service.d/odin-signal-snapshot.conf
    ```

2. Optional: to keep the tarballs elsewhere or keep more or fewer of them, edit the
   `Environment=` lines in
   `~/.config/systemd/user/podman-auto-update.service.d/odin-signal-snapshot.conf`.
3. Reload systemd and check that the drop-in is picked up:

    ```bash
    systemctl --user daemon-reload
    systemctl --user cat podman-auto-update.service
    ```

    The output ends with the drop-in, including its `ExecStartPre=` line.

## Check that it works

Take a snapshot by hand. Without `ODIN_SNAPSHOT_FORCE=1` the script takes one only when an
update of `signal-api` is pending:

```bash
ODIN_SNAPSHOT_FORCE=1 ~/.local/bin/odin-signal-snapshot
ls -l ~/odin/snapshots/
podman ps                                       # signal-api is "Up" again
```

The script prints `wrote /home/odin/odin/snapshots/odin-signal-….tar (…)`, and the directory
holds that tarball and a `.txt` file of the same name. `signal-api` was stopped for a few
seconds; ODIN reconnects by itself.

After the next night with a Signal API update, check the run and the snapshot:

```bash
journalctl --user -u podman-auto-update -e     # "odin-signal-snapshot: wrote …", then the update
ls -l ~/odin/snapshots/
```

The text file next to each tarball names the image it was taken under; its `BUILD_VERSION` is
the tag to pin when restoring the snapshot.

## When the snapshot fails

When the snapshot cannot be written (a full disk, a failed export), nothing is updated that
night — neither `signal-api` nor `odin` — and the unit is marked failed:

```bash
systemctl --user --failed                      # lists podman-auto-update.service
journalctl --user -u podman-auto-update -e     # the error from odin-signal-snapshot
```

Fix the cause; the next night updates as usual. To update right away without a snapshot, run
`podman auto-update` by hand: the drop-in only applies to the timer's service.

Do not leave it failing for long: Signal stops accepting clients that are a few months old. An
[external monitor](monitor.md) on `/health` only notices once ODIN itself stops working —
unless the [auto-update wrapper](report-auto-update.md) is installed too: then `/health` reports
the night as `blocked`, and a [check on it](monitor.md#alert-on-a-failed-auto-update) alerts.

## Keep an eye on the disk

Each snapshot is about as large as the volume. To see its size:

```bash
du -sh "$(podman volume inspect -f '{{.Mountpoint}}' odin-signal)"
du -sh ~/odin/snapshots
```

Snapshots are only taken before an update of `signal-api`, not every night, and only the newest
ones are kept, so the space they take stays a small multiple of the volume.

The tarballs contain ODIN's Signal account keys. The directory and the tarballs are readable by
`odin` only (mode `700` and `600`; tarballs left `644` by older versions of the script are set to
`600` on its next run). If the machine's backups include it, those backups need the same care as the volume itself
([Back up and restore](backup-restore.md)).

## Use a snapshot

[Roll back: The Signal API misbehaves after an update](rollback.md#the-signal-api-misbehaves-after-an-update).

## Remove it

```bash
rm ~/.config/systemd/user/podman-auto-update.service.d/odin-signal-snapshot.conf
rm ~/.local/bin/odin-signal-snapshot
systemctl --user daemon-reload
```

The snapshots in `~/odin/snapshots/` stay; delete them when you no longer need them.
