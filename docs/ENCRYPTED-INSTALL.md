# Encrypted-disk always-on install

An example for the always-on install on a small headless server (the planned
Fedora Server mini PC), from [security review 2026-11-24](https://github.com/chrisnock-personal/branchwarden/issues/26).
It closes the review's one red mark: *Data / backups encrypted: ❌ (disk)*.

Branchwarden seals secrets (the GitHub token and App key, webhook secrets and
URLs, the Teams morning-message webhooks) with AES-256-GCM in its own `keys`
volume, and `deploy/backup.sh` encrypts its backup with age. Neither protects
the Postgres data itself: PR titles, branch names, GitHub logins and review
history are in the database. Those are protected at rest by the disk, not by
Branchwarden. **Nothing in the application code has to change.**

This is a worked example, not something the repo can set up for you. The
commands were written for Fedora Server; check them against your own install,
and keep a way to reach the machine's console when automatic unlock fails.

## 1. Install Fedora Server with LUKS

In the Fedora installer, choose **Encrypt my data** for the disk and set a
strong passphrase. It creates a LUKS device under `/dev/mapper/` that holds
`/` (including `/home` and Podman's storage), so the Postgres named volumes
and `~/.config/branchwarden/branchwarden.env` are all on one encrypted tree.

If a second disk holds containers or backups, encrypt that too (for example
with `cryptsetup luksFormat` and an entry in `/etc/crypttab`) before pointing
Podman storage or the backup directory at it. Do not put the age private key
on an encrypted volume of the same machine: it must stay off the server.

Confirm what the installer built, before loading any data:

```sh
lsblk -f                       # a crypto_LUKS partition and its /dev/mapper/luks-… child
findmnt -T / -o SOURCE,FSTYPE  # SOURCE should be /dev/mapper/luks-…
findmnt -T /var/lib/containers -o SOURCE,FSTYPE
```

**Keep the install passphrase outside the server** (password manager or
printed in a safe). Without it, or a backup of the LUKS header, the disk's
contents are gone. A TPM slot is a convenience for normal boots, not a
replacement for a recovery key.

## 2. Unlock at boot without a keyboard

With Secure Boot enabled and the machine's TPM working, enroll the TPM so the
disk unlocks on every boot:

```sh
sudo systemd-cryptenroll --tpm2-device=auto /dev/nvme0n1p3   # the LUKS partition, not /dev/mapper/…
```

`systemd-cryptenroll` generates a random key for this slot; you are not asked
to type the disk passphrase again. By default it binds to PCR 7 (the Secure
Boot state). Adding PCRs that cover the boot loader or kernel means re-enrolling
after updates; only do that if you want that stricter policy and have a
console available when it trips.

The early boot stage must have the TPM module. On Fedora:

```sh
sudo dnf install tpm2-tss
echo 'add_dracutmodules+=" tpm2 "' | sudo tee /etc/dracut.conf.d/tpm2.conf
sudo dracut --force
```

Then make systemd try the TPM when it opens the volume. In `/etc/crypttab`,
add `tpm2-device=auto` to the options of the LUKS entry (`none` in the third
column), for example:

```text
luks-01234567-89ab-cdef-0123-456789abcdef UUID=01234567-… none discard,tpm2-device=auto
```

Alternatively pass `rd.luks.options=tpm2-device=auto` in the kernel command
line. Rebuild the initramfs again if you edit `/etc/crypttab`.

Re-enroll or remove the TPM slot after replacing the motherboard, updating
firmware, or turning Secure Boot on or off:

```sh
sudo systemd-cryptenroll --wipe-slot=tpm2 --tpm2-device=auto /dev/nvme0n1p3
```

The passphrase slot stays, so a failed TPM unlock still leaves a way in at
the console. A headless box needs IPMI, a KVM, or a keyboard and monitor for
that case; do not enrol a TPM on a machine you cannot reach when it fails.

Optional, for disaster recovery only: `cryptsetup luksHeaderBackup` writes a
copy of the LUKS header to a file. That file contains key material: encrypt it
and store it offline, never on the server or in the backups directory.

## 3. Check that the Podman volumes are on the encrypted filesystem

The quadlets use named volumes: `branchwarden_pgdata`, `branchwarden_keys` and
`branchwarden_certs`. Under rootful Podman, their data is under
`/var/lib/containers/storage/volumes/…`; under rootless Podman it is under
`~/.local/share/containers/storage/volumes/…`. Both are inside `/` when the
installer encrypts the whole disk. Verify the real mount points, not just the
assumption:

```sh
for v in branchwarden_pgdata branchwarden_keys branchwarden_certs; do
    path=$(podman volume inspect "$v" --format '{{.Mountpoint}}')
    printf '%s: %s\n' "$v" "$path"
    findmnt -T "$path" -o TARGET,SOURCE,FSTYPE
done
```

`SOURCE` must be a `/dev/mapper/luks-…` device (or another encrypted mapping).
Do the same for `.env` (`findmnt -T ~/.config/branchwarden/branchwarden.env`)
and for the backup output directory if it is on a separate filesystem.
Compose uses the same volume names, so moving an existing compose install to
quadlets does not move the data off the encrypted disk.

## 4. Backups and key handling

Use the encrypted backup described in the README's *Backups* section. The
server knows only the **public** age recipient; keep the private key on your
own machine or offline storage, and never in a backup on the server.

```sh
age-keygen -o branchwarden-backup.key                 # once, off the server; note the age1… public key
deploy/backup.sh -r age1… -o /backups --keep 14 \
    --db-container branchwarden-db                     # quadlets; drop the flag for compose
```

Start the backup from the directory containing the compose file and `deploy/`,
so the script finds `.env` and `version.py`. For the user quadlets, put the
systemd service and timer in `~/.config/systemd/user/` as shown in the README
and run `systemctl --user enable --now branchwarden-backup.timer`; a timer
that writes to `/backups` needs that directory writable by the user who runs
it. Keep the encrypted files off the server too if you can (rsync or object
storage): age means the remote store does not have to be trusted.

Test a restore occasionally, into a throwaway host or volume with the private
key, before you need it for real:

```sh
deploy/restore.sh -i branchwarden-backup.key --db-container branchwarden-db \
    --services "branchwarden-worker branchwarden-dashboard" \
    /path/to/branchwarden-20261115-020000.tar.age
```

If the private key is lost, generate a new pair and re-encrypt the existing
backups with the old key and the new recipient, then update the timer's `-r`
argument. If the LUKS passphrase is lost, a backup is the only way back: keep
both recovery materials in separate, durable places.

## 5. Recovery

- **Normal reboot:** the TPM slot unlocks the disk. Check with
  `findmnt -T / -o SOURCE` that the root is still on `/dev/mapper/luks-…`.
- **TPM or Secure Boot changed:** at the console, the Luks passphrase prompt
  accepts the install passphrase. Once in, re-enroll the TPM as above. A
  headless machine needs remote console access for this step.
- **New disk or new machine:** install Fedora Server with LUKS, copy the repo
  (or just the compose file and `deploy/`), restore the age-encrypted backup
  with `deploy/restore.sh`, and check `wanshape`-style health first: the
  dashboard's `/healthz`, the worker heartbeat and one full scan. Do not
  reuse an old `.env` whose `POSTGRES_PASSWORD` differs from the restored
  database's.
- **Disk taken out of the machine:** without the passphrase, recovery key or
  TPM of that machine, the Postgres data is unreadable. That is the point of
  the LUKS install; it does not protect against a root attacker on a running
  host, or against memory snapshots.

## 6. Checklist before putting data on it

- [ ] Fedora Server installed with **Encrypt my data**; `lsblk -f` shows LUKS.
- [ ] TPM enrolled, `tpm2-device=auto` in place, initramfs rebuilt, and a
      passphrase slot still present.
- [ ] Passphrase and (if made) LUKS header backup stored off the server.
- [ ] All three Podman volumes, `.env` and the backup directory resolve to an
      encrypted filesystem.
- [ ] Nightly age backup running, with the private key off the server; one
      restore has been tested.
- [ ] Console access available for a failed automatic unlock.

Nothing here has been run on the mini PC yet: it is the target configuration
for that install, not a report that it is already in place.
