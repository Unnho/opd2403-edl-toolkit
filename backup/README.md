# Backup directory

`opd2403.py backup` writes here:

```
backup/
  manifest.json      authoritative entry list (lun, start, sectors, sha256)
  manifest.sha256    `sha256sum -c` compatible list
  gpt_live.txt       human-readable live GPT
  images/lun0/...    raw partition and GPT images
  images/lun1/...
  ...
```

`opd2403.py restore` reads `manifest.json` and `images/` from here.

Do not edit the manifest. The images contain device-unique key material; keep
this directory private.

The repository ships this directory empty (`.gitkeep`) because the images are
large and sensitive. The release ZIP contains the real backup.
