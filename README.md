# OPD2403 EDL toolkit

A single, self-contained backup/restore workflow for the **OnePlus Pad 2
(OPD2403, `caihong`, SM8650)** over Qualcomm EDL (USB `05c6:9008`).

By default it backs up only the **boot-critical** partitions, both A/B slots, the
bootloader chain, firmware and the device-unique calibration/identity areas.
Use `--full` to also back up every system userspace partition (`super`,
`rawdump`, `logdump`, `last_parti`, alignment partitions and anything else in
the live GPT). `userdata` is deliberately excluded from `--full`; it is only
included when you pass `--userdata`.

The `devinfo` partition is **never** included automatically. It is excluded
from both critical and full backups and from restores unless you pass `--dinfo`
explicitly.

The full system backup (without userdata) is roughly 19 GiB. Adding `--userdata`
makes it roughly 254 GiB because userdata is read raw.

Every backup is hashed into `manifest.json` as it is written. `verify --deep`
re-reads all of it offline and checks sizes, SHA-256, both GPT copies and the
content signatures, so you can prove the files are intact before relying on
them.

Backup and restore send a reset when they finish successfully, so the tablet
boots normally again. Use `--no-reboot` to leave it in EDL mode.

The toolkit uses a **normal, unmodified [bkerler/edl](https://github.com/bkerler/edl)
checkout**. It never edits `edl.py`, `api.py`, `firehose.py` or any other EDL
file. The OPPO/OnePlus `EnableVip` handshake is installed **at runtime** from
`vipfirehose.py`, which is imported by `opd2403.py`.

## Authors

- **Ahaan (Unnho)** — project owner, device testing, requirements, EDL
  procedure and release packaging.
- **OpenCode** — implementation, VIP firehose extension, backup/restore tooling
  and documentation.

See `AUTHORS.md`.

---

## Directory layout

```
opd2403-toolkit/
  opd2403.py          the only command you run
  vipfirehose.py      runtime VIP extension (do not run directly)
  vipmap.py           parser for the signed VIP digest table
  partition_plan.json stock OPD2403 layout used to validate the live GPT
  loader/             three leaked OPPO files (you provide these)
  backup/             manifest + images (created by `backup`)
```

The three loader files are:

```
loader/OPPO_SM8650_New_Chimera_V1.0.21_patch5.melf
loader/OPPO_8Gen3_Digest.elf
loader/OPPO_8Gen3_Sign.bin
```

`loader/` and `backup/` are the two directories you copy around. The repository
and the release ZIP ship `loader/` as a placeholder only: the three signed
loader files are **not** included, so put your own copies there. The release
also does **not** contain a backup. Run `backup` on your own tablet to create
`backup/images/`.

---

## Requirements

* Linux (tested on arm64) or macOS (Apple Silicon and Intel)
* Python 3.10+
* `pyusb`, `pyserial`, `docopt`, `lxml`, `pycryptodome`, `pycryptodomex`,
  `colorama`, `capstone`, `keystone-engine`, `pylzma`, `requests`, `passlib`,
  `Exscript`, `paramiko` (`keystone-engine` is optional and unavailable as an
  Apple Silicon wheel)
* A clone of `bkerler/edl` (tested at commit `2ce7cf2`)
* The tablet in EDL mode

Windows is not a supported host in this release. The bundled x86-64 `fastpwn`
is not used anywhere.

### Setup

The included script installs everything and works on Linux and macOS:

```bash
./setup.sh
```

It checks for Python 3.10+, clones the EDL checkout, installs the dependencies
into `./.venv`, and prints the exact commands to run next.

On macOS, install `libusb` first:

```bash
brew install libusb git
```

If you prefer to do it by hand:

```bash
git clone https://github.com/bkerler/edl.git edl
git -C edl submodule update --init --recursive
python3 -m venv .venv
./.venv/bin/pip install -U pip wheel
./.venv/bin/pip install -r edl/requirements.txt
```

On Apple Silicon the last command may fail while building `keystone-engine`;
remove that line from a copy of `requirements.txt` and retry. It is optional
and the backup/restore commands do not use it.

Then put the three files in `loader/` and run:

```bash
./.venv/bin/python opd2403.py doctor
```

`doctor` prints the platform, the EDL checkout, the loader files, the backup
state and whether `05c6:9008` is visible.

If you already have an EDL virtualenv, just use its Python and pass
`--edl-dir /path/to/edl`.

The script also works when `edlclient` is not installed: it inserts the
`--edl-dir` path at the front of `sys.path`. Besides `--edl-dir`, it looks at
`$EDL_DIR`, `./edl`, `~/edl` and the directory it was started from.

### macOS notes

* `brew install libusb` is required; `pyusb` uses it for USB access.
* No udev rules are needed. If the tablet is not found, check the cable, close
  any program that may have claimed the device, and run `doctor` again.
* If you downloaded the release ZIP, clear the quarantine flag once:

  ```bash
  xattr -dr com.apple.quarantine /path/to/OPD2403_Toolkit_*
  ```

* Python 3.12 or 3.11 gives the broadest wheel coverage. If a dependency has
  no wheel for the newest Python, run `PYTHON=python3.12 ./setup.sh`.
* `keystone-engine` has no Apple Silicon wheel and is optional upstream. The
  setup script skips it on arm64, because backup, restore and verify never use
  it. On x86_64 macOS it is installed normally.
* A large read (`super` is about 14 GiB) can fail with `Input/Output Error`,
  `Pipe error` or `No such device` if the port, cable or power drops. Use a
  direct USB-C data port (no hub), keep the Mac awake with
  `caffeinate -dimsu`, and rerun the same `backup --full` command: completed
  images are skipped and failed ones are retried. To isolate one partition,
  run `backup --full --only super`. Interrupted reads are written to `.part`
  files and are never counted as complete.

---

## Entering EDL mode

1. Power the tablet off.
2. Hold **Volume Down+Volume Up**.
3. Plug in USB.
4. The tablet appears as `05c6:9008`.

`doctor` prints whether the device is visible. On Linux you may need the usual
Qualcomm udev rule; the EDL project ships `Drivers/51-edl.rules`. On macOS you
only need `libusb`: `brew install libusb`.

---

## Backup

```bash
# critical backup (default): bootloader, firmware and calibration only
./.venv/bin/python opd2403.py backup

# full system backup: every live GPT partition except userdata
./.venv/bin/python opd2403.py backup --full

# include the otherwise-excluded devinfo partition
./.venv/bin/python opd2403.py backup --dinfo

# include the otherwise-excluded userdata partition (large)
./.venv/bin/python opd2403.py backup --userdata

# show the plan without connecting
./.venv/bin/python opd2403.py backup --dry-run
./.venv/bin/python opd2403.py backup --full --dry-run

# resume a partial backup (default); re-dump everything with:
./.venv/bin/python opd2403.py backup --no-resume

# only a few partitions (GPT is always included)
./.venv/bin/python opd2403.py backup --only boot_a,init_boot_a,xbl_a
./.venv/bin/python opd2403.py backup --full --only super,rawdump
```

What it does:

1. Connects with the VIP loader and runs the OPPO `EnableVip` handshake.
2. Reads the live GPT from all six LUNs.
3. Compares it with `partition_plan.json`. On a mismatch it aborts unless
   `--force` is given.
4. Dumps the primary GPT and the five-sector backup GPT for every LUN.
5. **`--critical`** dumps the 127 boot-critical partitions (the previous 128
   minus `devinfo`).
6. **`--full`** dumps every partition in the live GPT except `userdata` and
   `devinfo`: the critical set plus `super`, `rawdump`, `logdump`, `last_parti`,
   `ALIGN_TO_128K_*` and any other entry. This is roughly 19 GiB on an OPD2403.
   Add `--userdata` if you really want the raw user data as well.
7. Writes `backup/manifest.json`, `backup/manifest.sha256` and
   `backup/gpt_live.txt`.
8. Hashes every image while writing it. After the backup finishes, re-read it
   from disk and prove it is intact:

   ```bash
   ./.venv/bin/python opd2403.py verify --deep
   ```

9. Sends a reset when the backup succeeds, so the tablet leaves EDL mode. Pass
   `--no-reboot` to leave it in EDL. A backup with failures stays in EDL so you
   can retry.

`backup` only reads: it never calls `program` or `erase`.

Full backups need enough free space before they start. The script aborts if the
estimated missing bytes exceed the free space on the backup filesystem; pass
`--force` only if you know what you are doing.

The live LUN0 on this unit is larger than the stock OTA image. The backup
therefore uses the **live** GPT offsets and stores the live GPT bytes. The
manifest is the authoritative restore map, not the stock OTA.

`devinfo` is special: it is removed from the critical plan, skipped in full
mode, and only added when `--dinfo` is present. `userdata` is likewise skipped
in full mode unless `--userdata` is present. The manifest records every entry's
scope (`critical`, `user`, `data`, `device` or `gpt`) so restore can separate
them again.

Userspace reads (`super`, `rawdump`, and `userdata` when requested) go through
the same VIP fallback logic as the rest of the tool. If the target refuses a
range, that partition is listed in `failures` and the rest of the backup
continues; the manifest is still written so you can see exactly what succeeded.

---

## Verify

```bash
# full check: size + sha256 + GPT CRCs + image signatures (recommended)
./.venv/bin/python opd2403.py verify --deep

# fast size-only check (useful for a huge userdata backup)
./.venv/bin/python opd2403.py verify --quick

# check a subset
./.venv/bin/python opd2403.py verify --deep --only boot_a,vbmeta_a

# summary of the manifest
./.venv/bin/python opd2403.py info
```

`verify` reads every image listed in `manifest.json` back from disk and checks
its exact byte size and SHA-256. It does not need the tablet.

`--deep` adds structural checks:

* all six primary GPTs and all six backup GPTs parse, their header and
  entry-array CRCs are valid, and the primary and backup entries agree;
* every GPT partition's start sector and size match `manifest.json`;
* bootloader and firmware images still have their expected signature (`ELF`,
  `ANDROID!`, `VNDRBOOT`, `AVB0`, DTBO magic, LP metadata for `super`,
  ext4/f2fs/FAT filesystem magic, and so on);
* `manifest.json` does not claim a failed read and does not contain
  `userdata` or `devinfo` without the matching opt-in flag.

A healthy backup ends with `RESULT : OK`. Any mismatch prints the affected
partition and exits non-zero. The same hashes are in `manifest.sha256`, so the
standard tool works too:

```bash
cd backup
sha256sum -c manifest.sha256
```

**Why this matters:** `backup` hashes each file as it is written, but a hash
alone only proves that the file did not change after it was created. `--deep`
also proves that a boot image is really an Android boot image, that `super`
contains dynamic-partition metadata, that the modem image is a real FAT
filesystem, and that both copies of the GPT describe the same layout. A backup
that passes `verify --deep` is a sector-exact copy of what the tablet returned,
not a collection of truncated or empty files.

If `info` reports `failures`, the backup is incomplete: those partitions could
not be read. Reconnect the tablet, free space if needed, and run `backup` again
(use `--no-resume` to re-read everything).

---

## Restore

```bash
# show the plan (critical is the default)
./.venv/bin/python opd2403.py restore --dry-run

# validate the target and ask for confirmation before writing
./.venv/bin/python opd2403.py restore

# same plan, no prompt (for scripts)
./.venv/bin/python opd2403.py restore --noninteractive

# restore every entry from a full backup except persist, userdata and devinfo
./.venv/bin/python opd2403.py restore --full

# also restore persist calibration data (only if you really need to)
./.venv/bin/python opd2403.py restore --full --persist

# also restore userdata (only if the backup contains it)
./.venv/bin/python opd2403.py restore --userdata

# restore and rewrite the primary + backup GPT first
./.venv/bin/python opd2403.py restore --with-gpt

# restore a few partitions (overrides the mode)
./.venv/bin/python opd2403.py restore --only boot_a,init_boot_a

# also restore devinfo (only if the backup contains it)
./.venv/bin/python opd2403.py restore --dinfo

# write, read back in chunks and compare sha256 (then reboot)
./.venv/bin/python opd2403.py restore --verify
```

Restore modes:

* **`--critical` (default)** restores only entries with scope `critical`.
  Userspace, userdata and `persist` entries in a full backup are ignored
  (`persist` also needs its own flag, even in a critical restore).
* **`--full`** restores every partition in the manifest except `persist`,
  `userdata` and `devinfo`. On a full backup this overwrites `super` and the
  other system partitions, but leaves user data and calibration alone.
* **`--only`** selects exact labels and overrides the mode. `persist`,
  `userdata` and `devinfo` still require their explicit flag.

Safety checks before anything is written:

* every file must exist and have the recorded size;
* every selected image is re-hashed and compared with `manifest.json`; a
  mismatch aborts before the tablet is touched (`--skip-source-check` bypasses
  this, but only use it if you know the backup is good);
* the connected chip serial must match `manifest.json` (unless `--force`);
* the live GPT is read and every target is checked: the label must exist on the
  expected LUN, its start sector and sector count must match `manifest.json`,
  and its range must fit inside the LUN. With `--with-gpt`, only capacity and
  GPT placement are checked because the layout is about to be replaced;
* `persist` is skipped unless `--persist` is passed; a persist image that is
  entirely zero is refused unless `--force` is also passed;
* after validation, restore asks you to type `yes`. `--noninteractive` (or the
  legacy `--yes` alias) skips the prompt.

Restore never writes from an incomplete or corrupt backup: it checks sizes,
then SHA-256, then the chip serial, then the live GPT and every target offset
and size. Failures name the LUN and partition, and a GPT write failure aborts
before any partition is touched. With `--verify`, each written range is read
back in 64 MiB chunks and compared with the manifest hash. If the VIP digest
protects a partition, the factory copy is kept and restore continues.

Write order is bootloader LUN1/LUN2, then LUN3, LUN4, LUN0 and LUN5.

A successful restore sends a reset so the tablet reboots. If any write or
verification fails it stays in EDL so you can retry. Use `--no-reboot` to keep
it in EDL even after success.

### `persist` is opt-in only for restore

`persist` holds device-unique calibration data (Wi-Fi/Bluetooth MAC addresses,
sensor calibration and similar values). It **is** included in a normal backup,
but every restore mode filters it out unless `--persist` is passed. If you ask
for it explicitly (`--persist` or `--only persist --persist`), the normal
checks still apply. An all-zero persist image is refused unless `--force` is
also passed, because writing it would wipe the calibration.

You only need `--persist` when you are deliberately restoring that calibration
data, for example after replacing the partition or recovering a corrupted
`persist`. A normal system or full restore does not need it.

### `userdata` is opt-in only

`userdata` is filtered out of restore even when the manifest contains it. It is
only written when `--userdata` is passed. This keeps a normal full system
restore from overwriting the user's files. If you ask for it explicitly
(`--userdata` or `--only userdata --userdata`), the normal checks still apply.

### `devinfo` is opt-in only

`devinfo` is filtered out of restore even when the manifest contains it. It is
only written when `--dinfo` is passed. This prevents a routine restore from
silently changing the bootloader unlock/device-state information. If you ask
for it explicitly (`--dinfo` or `--only devinfo --dinfo`), the normal write
permission checks still apply.

Do not restore `devinfo` from a backup taken before an unlock/lock state change
unless reverting that state is exactly what you want.

### `ocdt` is write-protected

The leaked digest marks `ocdt` as `w:0`. The restore reports it as
**write-protected** and deliberately leaves the factory copy untouched. This is
expected and is not a failure. Everything else is written.

### `misc`, `oplusreserve2`, `oplusreserve3`

The digest marks these `r:0` under their own labels, but this target accepts a
read through an earlier readable label as long as the requested start sector is
inside that label's range. `backup` uses that fallback, so all three **are** in
the backup. The direct-label attempts log
`not allowed on external network`; that is expected and harmless.

---

## Erase user data

```bash
./.venv/bin/python opd2403.py erase-userdata --dry-run
./.venv/bin/python opd2403.py erase-userdata --yes
./.venv/bin/python opd2403.py erase-userdata --yes --include-metadata
./.venv/bin/python opd2403.py erase-userdata --yes --reset
```

This reads the live GPT, finds `userdata` (and optionally `metadata`), and
erases exactly those sectors. It is destructive and requires `--yes`.

---

## QFIL

The supported path is `opd2403.py`. QFIL does not perform the OPPO VIP
handshake by itself, so a plain QFIL flash of a VIP-protected unit will fail.
If you need a QFIL-compatible descriptor, the manifest contains the live
`start`, `sectors`, `lun` and filename for every entry; the legacy
`rawprogram_backup.xml` in older copies was built from the stock OTA and is not
authoritative for this unit.

---

## VIP digest limits

The leaked `OPPO_8Gen3_Digest.elf` is a signed SM8650 table from another model.
Its LUN0-LUN4 layout matches the Pad 2 exactly; its LUN5 layout is different.
The stock OTA ships its own unsigned `DigestsToSign_nv*.bin.mbn` tables, which
confirm the same policy but cannot be paired with the leaked signature.

Consequences on this unit:

| Partition | Digest permission | Result |
|---|---|---|
| `misc` | `r:0`, `w:1` | readable via fallback label; writable |
| `oplusreserve2` | `r:0`, `w:1` | readable via fallback label; writable |
| `oplusreserve3` | `r:0`, `w:1` | readable via fallback label; writable |
| `ocdt` | `w:0`, `r:1` | readable; restore keeps the factory copy |
| `devinfo` | excluded from the toolkit by default | only read/written with `--dinfo` |
| `DRIVER` | digest LUN5 offset differs | read/written via covering labels |
| `oplusreserve4` | not in digest | all-zero on this unit |

Do not erase `ocdt`; it contains factory calibration.

---

## Troubleshooting

**`could not find the EDL checkout`**  
Pass `--edl-dir /path/to/edl`, or set `EDL_DIR`.

**`loader files are missing`**  
Put the three files in `loader/` (or pass `--loader-dir`).

**`not enough free space`**  
A full system backup without userdata is about 19 GiB. Point `--backup-dir` at
a larger disk or free space first. `--force` bypasses the check but a truncated
backup is useless.

**`EDL connect failed`**  
Check the cable and that the tablet is in EDL mode. `doctor` shows whether
`05c6:9008` is visible and prints a platform-specific hint:

* **Linux** — install the Qualcomm udev rule from `Drivers/51-edl.rules` and
  add yourself to `plugdev`/`dialout`.
* **macOS** — install `libusb` (`brew install libusb`) and close anything else
  that may be using the device.

**`VIP img authentication failed ... 0x40000b`**  
This was a connect-timing bug in older local patches: the VIP banner had not
arrived before `<configure>` was sent. `vipfirehose.py` polls for the banner and
falls back to sending the digest handshake. If you see it, make sure you are
running this toolkit's `opd2403.py`, not a stale local EDL wrapper.

**`not allowed on external network`**  
Expected direct-label denial for `misc`/`oplusreserve2`/`oplusreserve3` and for
the mismatched LUN5 `DRIVER` range. The toolkit retries with a covering or
fallback label.

**`ocdt` restore says write-protected**  
Expected. The factory copy is kept.

**Python import error mentioning `ModuleType`**  
Some upstream EDL snapshots use `ModuleType` before importing it. The toolkit
injects `types.ModuleType` into `builtins` while importing EDL; the checkout on
disk is not modified.

---

## How the runtime patch works

`opd2403.py`:

1. inserts `--edl-dir` at the front of `sys.path`;
2. imports the normal `edlclient` package (hiding its own argv from EDL's
   import-time `docopt` call);
3. imports `vipfirehose.py` and assigns its `firehose` class to
   `edlclient.Library.firehose.firehose` and
   `edlclient.Library.firehose_client.firehose`;
4. wraps `firehose_client.__init__` to copy the VIP options into the config.

No file in the EDL checkout is written. `vipfirehose.py` is a GPLv3 derivative
of `edlclient/Library/firehose.py`; see `LICENSE` and the header of that file.

---

## Scope of the backup

**Critical (default)**

* 127 partitions across LUN0-LUN5, both A and B slots
* 12 GPT regions (primary + backup for each LUN)
* ~3.92 GiB of raw data
* `devinfo` excluded unless `--dinfo`
* `userdata` is never in a critical backup

**Full (`--full`)**

* every partition in the live GPT except `userdata` and `devinfo`, including
  `super`, `rawdump`, `logdump`, `last_parti` and `ALIGN_TO_128K_*`
* 12 GPT regions
* roughly 19 GiB on an OPD2403; the exact size comes from the live GPT
* `userdata` is only added with `--userdata`
* `devinfo` is only added with `--dinfo`

The critical backup deliberately excludes `super`, `userdata`, `rawdump`,
`logdump`, `last_parti`, alignment partitions and `devinfo`. The full backup
includes all of those except `userdata` and `devinfo`; both have explicit
opt-in flags. `persist` is included in both backup modes, but restore skips it
unless `--persist` is passed, so calibration data is not overwritten by a
normal restore.

The images contain device-unique key material (`persist`, modem calibration,
etc.). Treat every backup as private.
