# OPD2403 EDL toolkit

A single, self-contained backup/restore workflow for the **OnePlus Pad 2
(OPD2403, `caihong`, SM8650)** over Qualcomm EDL (USB `05c6:9008`).

It backs up only the **boot-critical** partitions, both A/B slots, the bootloader
chain, firmware and the device-unique calibration/identity areas. It does **not**
back up `super`, `userdata`, `rawdump`, `logdump` or alignment padding.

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
ships them as placeholders. The release ZIP contains the toolkit and the three
signed loader files; it does **not** contain a backup. Run `backup` on your own
tablet to create `backup/images/`.

---

## Requirements

* Linux (tested on arm64; the bundled x86-64 `fastpwn` is not used)
* Python 3.10+
* `pyusb`, `pyserial`, `docopt`, `lxml`, `pycryptodome`, `pycryptodomex`,
  `colorama`, `capstone`, `keystone-engine`, `pylzma`, `requests`, `passlib`,
  `Exscript`, `paramiko`
* A clone of `bkerler/edl` (tested at commit `2ce7cf2`)
* The tablet in EDL mode

### Setup

```bash
git clone https://github.com/bkerler/edl.git edl
python3 -m venv .venv
./.venv/bin/pip install -U pip wheel
./.venv/bin/pip install -r edl/requirements.txt
```

Then put the three files in `loader/` and run:

```bash
./.venv/bin/python opd2403.py doctor
```

If you already have an EDL virtualenv, just use its Python and pass
`--edl-dir /path/to/edl`.

The script also works when `edlclient` is not installed: it inserts the
`--edl-dir` path at the front of `sys.path`.

---

## Entering EDL mode

1. Power the tablet off.
2. Hold **Volume Down+Volume Up**.
3. Plug in USB.
4. The tablet appears as `05c6:9008`.

`doctor` prints whether the device is visible. On Linux you may need the usual
Qualcomm udev rule; the EDL project ships `Drivers/51-edl.rules`.

---

## Backup

```bash
# show the plan without connecting
./.venv/bin/python opd2403.py backup --dry-run

# full backup (read-only)
./.venv/bin/python opd2403.py backup

# resume a partial backup (default); re-dump everything with:
./.venv/bin/python opd2403.py backup --no-resume

# only a few partitions (GPT is always included)
./.venv/bin/python opd2403.py backup --only boot_a,init_boot_a,xbl_a
```

What it does:

1. Connects with the VIP loader and runs the OPPO `EnableVip` handshake.
2. Reads the live GPT from all six LUNs.
3. Compares it with `partition_plan.json`. On a mismatch it aborts unless
   `--force` is given.
4. Dumps the primary GPT and the five-sector backup GPT for every LUN.
5. Dumps the 128 boot-critical partitions.
6. Writes `backup/manifest.json`, `backup/manifest.sha256` and
   `backup/gpt_live.txt`.

`backup` is strictly read-only: it never calls `program`, `erase` or `reset`.

The live LUN0 on this unit is larger than the stock OTA image. The backup
therefore uses the **live** GPT offsets and stores the live GPT bytes. The
manifest is the authoritative restore map, not the stock OTA.

---

## Verify

```bash
./.venv/bin/python opd2403.py verify
./.venv/bin/python opd2403.py verify --quick
./.venv/bin/python opd2403.py info
```

`verify` checks every file in `manifest.json` against its recorded size and
sha256. It does not need the tablet.

You can also use the standard tool:

```bash
cd backup
sha256sum -c manifest.sha256
```

---

## Restore

```bash
# show the plan
./.venv/bin/python opd2403.py restore --dry-run

# restore all partitions, keep the existing GPT
./.venv/bin/python opd2403.py restore --yes

# restore and rewrite the primary + backup GPT first
./.venv/bin/python opd2403.py restore --yes --with-gpt

# restore a few partitions
./.venv/bin/python opd2403.py restore --yes --only boot_a,init_boot_a

# write, read back, compare sha256, then reset
./.venv/bin/python opd2403.py restore --yes --verify --reset
```

Safety checks before anything is written:

* every file must exist and have the recorded size;
* the connected chip serial must match `manifest.json` (unless `--force`);
* the live GPT must match the backup's layout (unless `--force` or `--with-gpt`);
* `--yes` is required.

Write order is bootloader LUN1/LUN2, then LUN3, LUN4, LUN0 and LUN5.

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
| `DRIVER` | digest LUN5 offset differs | read/written via covering labels |
| `oplusreserve4` | not in digest | all-zero on this unit |

Do not erase `ocdt`; it contains factory calibration.

---

## Troubleshooting

**`could not find the EDL checkout`**  
Pass `--edl-dir /path/to/edl`, or set `EDL_DIR`.

**`loader files are missing`**  
Put the three files in `loader/` (or pass `--loader-dir`).

**`EDL connect failed`**  
Check the cable, the udev rule, and that the tablet is in EDL mode. `doctor`
shows whether `05c6:9008` is visible.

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

* 128 partitions across LUN0-LUN5, both A and B slots
* 12 GPT regions (primary + backup for each LUN)
* ~3.92 GiB of raw data

Excluded by design: `super`, `userdata`, `rawdump`, `logdump`, alignment
padding and `last_parti`.

The images contain device-unique key material (`persist`, `devinfo`, modem
calibration, etc.). Treat the backup as private.
