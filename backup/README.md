# Backup directory

`opd2403.py backup` writes here:

```
backup/
  manifest.json      authoritative entry list (lun, start, sectors, sha256, scope)
  manifest.sha256    `sha256sum -c` compatible list
  gpt_live.txt       human-readable live GPT
  images/lun0/...    raw partition and GPT images
  images/lun1/...
  ...
```

`opd2403.py backup` creates a **critical** backup by default. Add `--full` to
include system userspace partitions such as `super`, `rawdump` and `logdump`;
this is about 19 GiB. `userdata` and `devinfo` are excluded unless `--userdata`
or `--dinfo` is passed.

`opd2403.py restore` reads `manifest.json` and `images/` from here. It restores
the critical scope by default; pass `--full` to restore system userspace entries.
`persist`, `userdata` and `devinfo` are skipped unless you pass `--persist`,
`--userdata` or `--dinfo`. Before writing, restore re-hashes every selected
image and refuses to continue if one does not match `manifest.json`. It then
checks the live GPT: every target must exist on the expected LUN with the
recorded start sector and size, and then it asks you to type `yes`. Use
`--noninteractive` to skip the prompt. Restore reboots when it succeeds.

`opd2403.py backup` sends a reset when the backup succeeds. Pass `--no-reboot`
to leave the tablet in EDL mode; a backup with failures stays in EDL.

Verify the directory offline with:

```bash
../opd2403.py verify --deep
```

That re-reads every image and checks its size, SHA-256, both GPT copies and
its content signature. A healthy backup ends with `RESULT : OK`.

Do not edit the manifest. The images contain device-unique key material; keep
this directory private.

The repository and the release ZIP ship this directory empty because the images
are large and device-specific. Run `opd2403.py backup` to fill it with your own
tablet's images. A backup is only valid for the unit it was taken from.
