# Loader directory

Put the three leaked OPPO/OnePlus SM8650 files here:

```
OPPO_SM8650_New_Chimera_V1.0.21_patch5.melf   programmer
OPPO_8Gen3_Digest.elf                          signed VIP digest table
OPPO_8Gen3_Sign.bin                            signature
```

They are not committed to the repository and are **not included in the release
ZIP** (proprietary/leaked material). You must provide them yourself. No backup
images are included in the release either; run `backup` on your own tablet.

The script accepts different filenames with `--programmer`, `--digest` and
`--sign`.

Verify the directory with:

```bash
python opd2403.py doctor
```
