#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Authors: Ahaan (Unnho), OpenCode
"""OPD2403 (OnePlus Pad 2) EDL toolkit.

One command for the whole lifecycle of a boot-critical or full backup:

  backup          read boot-critical partitions (--critical, default) or
                  every partition on the device (--full)
  restore         validate the target, confirm, then write a backup back
  erase-userdata  erase userdata (and optionally metadata)
  verify          verify the backup files offline (sha256; --deep adds
                  GPT CRC/layout and image-content checks)
  info            show what is in a backup
  doctor          check the local EDL checkout, loader files and USB state

`--critical` backs up only the bootloader, firmware, calibration and identity
partitions.  `--full` additionally backs up the system userspace partitions
(super, rawdump, logdump and every other GPT entry) but deliberately skips
userdata; it can still be tens of gigabytes.  `userdata` and `devinfo` are
never backed up or restored unless `--userdata` / `--dinfo` is passed
explicitly.  `persist` is backed up normally but is opt-in for restore:
pass `--persist` to write it.  Backup and restore send a reset when they
succeed; pass `--no-reboot` to leave the tablet in EDL mode.

The toolkit never edits the bkerler/edl checkout.  It imports the normal,
unmodified edlclient package and installs the OPPO/OnePlus "EnableVip"
firehose extension at runtime from vipfirehose.py.

Layout (the two directories the user copies around):

  loader/   OPPO_SM8650_New_Chimera_V1.0.21_patch5.melf
            OPPO_8Gen3_Digest.elf
            OPPO_8Gen3_Sign.bin
  backup/   manifest.json, manifest.sha256 and images/lunN/*.bin

Run `opd2403.py --help` or `opd2403.py <command> --help` for details.
"""
from __future__ import annotations

import argparse
import binascii
import builtins
import hashlib
import json
import os
import platform
import re
import shutil
import struct
import sys
import time
import types

VERSION = "1.4.0"
SECTOR = 4096

DEVINFO_LABEL = "devinfo"
USERDATA_LABEL = "userdata"
PERSIST_LABEL = "persist"
SCOPE_CRITICAL = "critical"
SCOPE_USER = "user"
SCOPE_DEVICE = "device"
SCOPE_DATA = "data"
SCOPE_GPT = "gpt"

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PLAN = os.path.join(HERE, "partition_plan.json")
DEFAULT_LOADER_DIR = os.path.join(HERE, "loader")
DEFAULT_BACKUP_DIR = os.path.join(HERE, "backup")

PROGRAMMER_NAME = "OPPO_SM8650_New_Chimera_V1.0.21_patch5.melf"
DIGEST_NAME = "OPPO_8Gen3_Digest.elf"
SIGN_NAME = "OPPO_8Gen3_Sign.bin"

# Bootloader LUNs first, then firmware, then the main LUN, then reserves.
LUN_ORDER = {1: 0, 2: 0, 3: 1, 4: 2, 0: 3, 5: 4}

# Labels that are readable/writable on this target even though the leaked
# generic SM8650 digest has no exact LUN5 entry for them.  They are only used
# after a direct-label attempt and after the digest's covering entries.
FALLBACK_READ = ("persist", "oplusreserve1", "oplusreserve5", "oplusdycnvbk",
                 "oplusstanvbk_a", "oplusstanvbk_b", "modemst1", "fsg", "ssd")
FALLBACK_WRITE = FALLBACK_READ

_EDL_PATCHED = False
_EDL_MODULES = None


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)


def die(message, code=2):
    sys.stdout.flush()
    eprint("error: %s" % message)
    raise SystemExit(code)


def human_bytes(n):
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024.0 or unit == "TiB":
            return "%.2f %s" % (n, unit)
        n /= 1024.0
    return "%.2f TiB" % n


def sha256_file(path, chunk=4 * 1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def file_is_zero(path, chunk=1024 * 1024):
    """True when a file contains only zero bytes (used for persist safety)."""
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                return True
            if block.strip(b"\x00"):
                return False


def safe_rm(path):
    try:
        if os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# EDL import + runtime VIP patch
# ---------------------------------------------------------------------------

def _find_edl_dir(explicit=None):
    candidates = [
        explicit,
        os.environ.get("EDL_DIR"),
        os.path.join(HERE, "edl"),
        os.path.expanduser("~/edl"),
        os.path.join(os.getcwd(), "edl"),
        "/root/edl",
    ]
    for candidate in candidates:
        if candidate and os.path.isdir(os.path.join(candidate, "edlclient")):
            return os.path.abspath(candidate)
    die("could not find the EDL checkout. Pass --edl-dir /path/to/edl "
        "(the directory that contains edlclient/ and edl.py), or run "
        "./setup.sh once.")


def usb_help():
    """Platform-specific advice for a missing or inaccessible USB device."""
    if sys.platform.startswith("darwin"):
        return ("On macOS install libusb (brew install libusb), use a data "
                "cable and make sure no other program is using the device. "
                "No udev rules are needed.")
    if sys.platform.startswith("win"):
        return ("On Windows install the Qualcomm USB driver, use a data "
                "cable and make sure no other program is using the device.")
    return ("On Linux you may need the Qualcomm udev rule "
            "(Drivers/51-edl.rules in the EDL checkout) and membership of "
            "the plugdev/dialout group.")


def load_edl(edl_dir=None):
    """Import the unmodified edlclient and install the VIP extension.

    The bkerler/edl checkout is used exactly as it is on disk.  We only
    replace the firehose class in memory.  Two small compatibility details:

    * edlclient/edl.py parses sys.argv with docopt at import time, so we hide
      our own argv while importing it;
    * some upstream snapshots use ModuleType before importing it from types;
      injecting it into builtins keeps that snapshot importable without
      touching the checkout.
    """
    global _EDL_PATCHED, _EDL_MODULES

    if _EDL_MODULES is not None:
        return _EDL_MODULES

    builtins.ModuleType = types.ModuleType  # noqa: B003 - upstream snapshot workaround

    edl_dir = _find_edl_dir(edl_dir)
    for path in (HERE, edl_dir):
        if path not in sys.path:
            sys.path.insert(0, path)

    old_argv = sys.argv
    sys.argv = [old_argv[0]]
    try:
        import edlclient.Library.api as api_mod
        import edlclient.Library.firehose as fh_mod
        import edlclient.Library.firehose_client as fc_mod
        import vipfirehose
    finally:
        sys.argv = old_argv

    if not _EDL_PATCHED:
        # firehose_client imported the class by value; patch both modules so
        # every new client gets the VIP-aware implementation.
        fh_mod.firehose = vipfirehose.firehose
        fc_mod.firehose = vipfirehose.firehose

        original_init = fc_mod.firehose_client.__init__

        def _init_with_vip(self, arguments, cdc, sahara, loglevel, printer):
            original_init(self, arguments, cdc, sahara, loglevel, printer)
            cfg = self.cfg
            cfg.OPPO_VIP = bool(arguments.get("--vip", False)) or bool(
                arguments.get("--vip-digest"))
            cfg.OPPO_VIPDigest = arguments.get("--vip-digest") or ""
            cfg.OPPO_VIPSign = arguments.get("--vip-sign") or ""
            cfg.OPPO_VIPLabel = arguments.get("--vip-label") or ""

        fc_mod.firehose_client.__init__ = _init_with_vip
        _EDL_PATCHED = True

    _EDL_MODULES = (api_mod, fh_mod, fc_mod, vipfirehose)
    return _EDL_MODULES


def loader_paths(args):
    directory = os.path.abspath(args.loader_dir)
    programmer = os.path.join(directory, args.programmer or PROGRAMMER_NAME)
    digest = os.path.join(directory, args.digest or DIGEST_NAME)
    sign = os.path.join(directory, args.sign or SIGN_NAME)
    return directory, programmer, digest, sign


def check_loader(args, need_digest=True):
    directory, programmer, digest, sign = loader_paths(args)
    missing = []
    if not os.path.isfile(programmer):
        missing.append(programmer)
    if need_digest and not os.path.isfile(digest):
        missing.append(digest)
    if need_digest and not os.path.isfile(sign):
        missing.append(sign)
    if missing:
        die("loader files are missing:\n  " + "\n  ".join(missing) +
            "\nCopy the three leaked OPPO files into %s (see loader/README.md)."
            % directory)
    for path in (programmer, digest, sign):
        if need_digest and os.path.getsize(path) == 0:
            die("loader file is empty: %s" % path)
    return programmer, digest, sign


def build_edl_args(api_mod, args, programmer, digest, sign):
    values = dict(api_mod.EDL_ARGS)
    values.update({
        "--loader": programmer,
        "--memory": "ufs",
        "--maxpayload": "0x100000",
        "--pagesperblock": None,
        "--sectorsize": None,
        "--debugmode": bool(args.debug),
        "--vid": args.vid,
        "--pid": args.pid,
        "--skipstorageinit": False,
        "--skipwrite": False,
        "--skipresponse": False,
        "--serial": False,
        "--portname": None,
        "--serial_number": None,
        "--devicemodel": None,
        "--vip-table-path": None,
        "--create-digests": None,
        "--vip": True,
        "--vip-digest": digest,
        "--vip-sign": sign,
        "--vip-label": None,
        "--skipinitialread": True,
        "<command>": None,
    })
    return values


def connect(args):
    """Connect to the tablet in EDL and return the edl_api object."""
    programmer, digest, sign = check_loader(args)
    api_mod, _fh_mod, _fc_mod, _vip = load_edl(args.edl_dir)
    api = api_mod.edl_api(build_edl_args(api_mod, args, programmer, digest, sign))

    print("Waiting for device in EDL mode (%s:%s) ..." % (args.vid, args.pid))
    print("If it does not appear: power off, then hold Vol- and plug USB.")
    status = api.init()
    if status not in (0, None) or api.edl is None or api.edl.fh is None:
        try:
            api.deinit()
        except Exception:
            pass
        die("EDL connect failed (status=%r). Check the cable and that the "
            "tablet is in EDL mode. %s" % (status, usb_help()))
    return api


def firehose(api):
    return api.fh().firehose


def reset_device(api):
    """Ask the bootloader to reset, leaving EDL mode."""
    print("\nSending reset ...")
    try:
        api.reset()
        print("  reset sent; the tablet should reboot.")
        return True
    except Exception as err:  # pylint: disable=broad-except
        print("  reset failed: %s" % err)
        return False


# ---------------------------------------------------------------------------
# GPT / digest helpers
# ---------------------------------------------------------------------------

def read_gpt(api, lun):
    """Read the primary GPT of a LUN, with the LUN0 label fallback."""
    fh = firehose(api)
    data, gpt = fh.get_gpt(lun, 0, 0, 0)
    if gpt is None and lun == 0:
        # The leaked digest has no LUN0 GPT entry on some units; a readable
        # LUN0 label is accepted by this target.
        data, gpt = fh.get_gpt(lun, 0, 0, 0, label="ssd")
    return data, gpt


def live_layout(gpt):
    return {name: (int(p.sector), int(p.sectors))
            for name, p in gpt.partentries.items()}


def gpt_as_list(gpt):
    return [{"name": name, "start": int(p.sector), "sectors": int(p.sectors)}
            for name, p in gpt.partentries.items()]


def sanitize_label(label):
    """Make a GPT label safe to use as a filename."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", label)


def entry_scope(entry):
    """Return critical/user/device/data/gpt for old and new manifests."""
    if entry.get("kind", "").startswith("gpt_"):
        return SCOPE_GPT
    scope = entry.get("scope")
    if scope:
        return scope
    if entry.get("label") == DEVINFO_LABEL:
        return SCOPE_DEVICE
    if entry.get("label") == USERDATA_LABEL:
        return SCOPE_DATA
    return SCOPE_CRITICAL


def is_devinfo(entry):
    return entry.get("label") == DEVINFO_LABEL or entry_scope(entry) == SCOPE_DEVICE


def is_userdata(entry):
    return entry.get("label") == USERDATA_LABEL or entry_scope(entry) == SCOPE_DATA


def is_persist(entry):
    return entry.get("label") == PERSIST_LABEL


def find_live_part(live, label):
    """Find a partition by label in the live GPT map."""
    for lun in sorted(live, key=int):
        gpt = live.get(lun)
        if gpt is None:
            continue
        part = gpt.partentries.get(label)
        if part is not None:
            return int(lun), part
    return None


def free_space(path):
    """Free bytes on the filesystem that will hold path."""
    probe = os.path.abspath(path)
    while not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    return shutil.disk_usage(probe).free


def _part_dict(lun, label, start, sectors, file_path=None, scope=SCOPE_CRITICAL):
    return {
        "lun": int(lun),
        "label": label,
        "start": int(start),
        "sectors": int(sectors),
        "bytes": int(sectors) * SECTOR,
        "file": file_path or ("lun%d/%s.bin" % (int(lun), sanitize_label(label))),
        "scope": scope,
    }


def _check_opt_in(only, include_devinfo, include_userdata,
                  include_persist=False):
    if only and DEVINFO_LABEL in only and not include_devinfo:
        die("devinfo is excluded by default; add --dinfo to include it.")
    if only and USERDATA_LABEL in only and not include_userdata:
        die("userdata is excluded by default; add --userdata to include it.")
    if only and PERSIST_LABEL in only and not include_persist:
        die("persist is excluded by default; add --persist to include it.")


def _part_scope(lun, name, critical_keys):
    if name == DEVINFO_LABEL:
        return SCOPE_DEVICE
    if name == USERDATA_LABEL:
        return SCOPE_DATA
    if (int(lun), name) in critical_keys:
        return SCOPE_CRITICAL
    return SCOPE_USER


def _add_opt_in(parts, live, label, scope, flag):
    if any(p["label"] == label for p in parts):
        return
    found = find_live_part(live, label)
    if found is None:
        die("%s was given but the live GPT has no %s partition." % (flag, label))
    lun, part = found
    parts.append(_part_dict(
        lun, label, part.sector, part.sectors, scope=scope))


def build_backup_parts(plan, mode, live, include_devinfo, only,
                       include_userdata=False):
    """Build the exact partition list for a critical or full backup."""
    _check_opt_in(only, include_devinfo, include_userdata)

    critical_keys = {(int(p["lun"]), p["label"]) for p in plan["partitions"]}
    parts = []

    if mode == "critical":
        for part in plan["partitions"]:
            if part["label"] in (DEVINFO_LABEL, USERDATA_LABEL):
                continue
            item = _part_dict(
                part["lun"], part["label"], part["start"], part["sectors"],
                part.get("file"), SCOPE_CRITICAL)
            parts.append(item)
    else:
        for lun in sorted(live, key=int):
            gpt = live.get(lun)
            if gpt is None:
                continue
            for name, part in gpt.partentries.items():
                if name == DEVINFO_LABEL and not include_devinfo:
                    continue
                if name == USERDATA_LABEL and not include_userdata:
                    continue
                parts.append(_part_dict(
                    lun, name, part.sector, part.sectors,
                    scope=_part_scope(lun, name, critical_keys)))

    if include_devinfo:
        _add_opt_in(parts, live, DEVINFO_LABEL, SCOPE_DEVICE, "--dinfo")
    if include_userdata:
        _add_opt_in(parts, live, USERDATA_LABEL, SCOPE_DATA, "--userdata")

    if only:
        parts = [p for p in parts if p["label"] in only]
        if not parts:
            die("--only matched no partition (mode=%s). "
                "Use --full for userspace partitions." % mode)

    parts.sort(key=lambda p: (LUN_ORDER.get(int(p["lun"]), 9), int(p["start"])))
    return parts


def estimate_parts(plan, mode, include_devinfo, only,
                   include_userdata=False):
    """Offline estimate used by backup --dry-run.

    The stock plan stores zero sectors for the live-sized tail partitions
    (userdata/last_parti), so a full offline estimate is a lower bound.
    """
    _check_opt_in(only, include_devinfo, include_userdata)
    critical_keys = {(int(p["lun"]), p["label"]) for p in plan["partitions"]}
    parts = []
    if mode == "critical":
        for part in plan["partitions"]:
            if part["label"] in (DEVINFO_LABEL, USERDATA_LABEL):
                continue
            parts.append(_part_dict(
                part["lun"], part["label"], part["start"], part["sectors"],
                scope=SCOPE_CRITICAL))
    else:
        for lun_s, entries in plan.get("gpt_full", {}).items():
            lun = int(lun_s)
            for entry in entries:
                name = entry["name"]
                if name == DEVINFO_LABEL and not include_devinfo:
                    continue
                if name == USERDATA_LABEL and not include_userdata:
                    continue
                parts.append(_part_dict(
                    lun, name, entry["start"], entry["sectors"],
                    scope=_part_scope(lun, name, critical_keys)))

    for label, enabled, scope in (
            (DEVINFO_LABEL, include_devinfo, SCOPE_DEVICE),
            (USERDATA_LABEL, include_userdata, SCOPE_DATA)):
        if enabled and not any(p["label"] == label for p in parts):
            for lun_s, entries in plan.get("gpt_full", {}).items():
                for entry in entries:
                    if entry["name"] == label:
                        parts.append(_part_dict(
                            int(lun_s), label, entry["start"],
                            entry["sectors"], scope=scope))

    if only:
        parts = [p for p in parts if p["label"] in only]
        if not parts:
            die("--only matched no partition (mode=%s). "
                "Use --full for userspace partitions." % mode)
    parts.sort(key=lambda p: (LUN_ORDER.get(int(p["lun"]), 9), int(p["start"])))
    return parts


def digest_entry(vip, lun, label):
    if vip is None:
        return None
    for entry in vip.entries(lun):
        if entry["name"] == label:
            return entry
    return None


def is_protected(vip, lun, label, permission):
    entry = digest_entry(vip, lun, label)
    return bool(entry is not None and entry.get(permission) == 0)


# ---------------------------------------------------------------------------
# read / write / erase with VIP label fallbacks
# ---------------------------------------------------------------------------

def _read_attempt(api, lun, start, sectors, path, label):
    try:
        ok = firehose(api).cmd_read(
            lun, start, sectors, path,
            display=(sectors * SECTOR > 8 * 1024 * 1024), label=label)
    except Exception as err:  # pylint: disable=broad-except
        eprint("    read error (%s): %s" % (label, err))
        return False
    if not ok:
        return False
    expected = sectors * SECTOR
    try:
        actual = os.path.getsize(path)
    except OSError:
        return False
    if actual != expected:
        eprint("    short read (%s): %d != %d bytes" % (label, actual, expected))
        return False
    return True


def dump_one(api, lun, start, sectors, path, label=None, vip=None):
    """Read a sector range, trying the direct label and digest fallbacks."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    safe_rm(tmp)
    tried = set()

    def attempt(lab):
        if not lab or lab in tried:
            return False
        tried.add(lab)
        safe_rm(tmp)
        return _read_attempt(api, lun, start, sectors, tmp, lab)

    if attempt(label):
        os.replace(tmp, path)
        return True

    if vip is not None:
        for entry in vip.covering(lun, start, sectors, need="r"):
            if attempt(entry["name"]):
                print("      read via covering label %s" % entry["name"])
                os.replace(tmp, path)
                return True

        chunks = vip.chunks(lun, start, sectors, need="r")
        if chunks and len(chunks) > 1:
            parts = []
            good = True
            for offset, length, lab in chunks:
                part = tmp + ".%d" % offset
                safe_rm(part)
                if not _read_attempt(api, lun, start + offset, length, part, lab):
                    print("      chunk %s at +%d denied" % (lab, offset))
                    good = False
                    break
                parts.append(part)
            if good:
                with open(tmp, "wb") as out:
                    for part in parts:
                        with open(part, "rb") as src:
                            shutil.copyfileobj(src, out)
                        safe_rm(part)
                if os.path.getsize(tmp) == sectors * SECTOR:
                    print("      read via %d covering chunks" % len(chunks))
                    os.replace(tmp, path)
                    return True
            for part in parts:
                safe_rm(part)

    # Last resort: this target accepts a readable label and still reads the
    # requested sector range (it does not enforce the label's upper bound).
    for lab in FALLBACK_READ:
        if attempt(lab):
            print("      read via fallback label %s" % lab)
            os.replace(tmp, path)
            return True

    safe_rm(tmp)
    return False


def write_range(api, lun, start, sectors, path, label, vip):
    """Write a file, returning (ok, reason).

    reason is "protected" when the digest explicitly forbids writing the
    partition (ocdt).  In that case the factory copy is intentionally left
    untouched.
    """
    if is_protected(vip, lun, label, "w"):
        return False, "protected"

    fh = firehose(api)
    tried = set()

    def attempt(lab):
        if not lab or lab in tried:
            return False
        tried.add(lab)
        try:
            return bool(fh.cmd_program(lun, start, path, label=lab))
        except Exception as err:  # pylint: disable=broad-except
            eprint("    write error (%s): %s" % (lab, err))
            return False

    if attempt(label):
        return True, None

    if vip is not None:
        for entry in vip.covering(lun, start, sectors, need="w"):
            if attempt(entry["name"]):
                print("    write via covering label %s" % entry["name"])
                return True, None

        chunks = vip.chunks(lun, start, sectors, need="w")
        if chunks and len(chunks) > 1:
            good = True
            with open(path, "rb") as src:
                for offset, length, lab in chunks:
                    src.seek(offset * SECTOR)
                    block = src.read(length * SECTOR)
                    if len(block) != length * SECTOR:
                        good = False
                        break
                    try:
                        ok = fh.cmd_program_buffer(
                            lun, start + offset, block, label=lab)
                    except Exception as err:  # pylint: disable=broad-except
                        eprint("    write error (%s): %s" % (lab, err))
                        ok = False
                    if not ok:
                        good = False
                        break
            if good:
                print("    write via %d covering chunks" % len(chunks))
                return True, None

    for lab in FALLBACK_WRITE:
        if attempt(lab):
            print("    write via fallback label %s" % lab)
            return True, None

    return False, "denied"


def read_range(api, lun, start, sectors, path, label, vip):
    """Read a range for restore --verify (same fallbacks as dump_one)."""
    return dump_one(api, lun, start, sectors, path, label=label, vip=vip)


def erase_range(api, lun, start, sectors, label, vip):
    """Erase a range.  Only the direct label and digest-covering entries."""
    if is_protected(vip, lun, label, "e"):
        return False, "protected"

    fh = firehose(api)

    def attempt(lab, at, count):
        try:
            return bool(fh.cmd_erase(lun, at, count, label=lab))
        except Exception as err:  # pylint: disable=broad-except
            eprint("    erase error (%s): %s" % (lab, err))
            return False

    if attempt(label, start, sectors):
        return True, None

    if vip is not None:
        for entry in vip.covering(lun, start, sectors, need="e"):
            if attempt(entry["name"], start, sectors):
                print("    erase via covering label %s" % entry["name"])
                return True, None

        chunks = vip.chunks(lun, start, sectors, need="e")
        if chunks and len(chunks) > 1:
            for offset, length, lab in chunks:
                if not attempt(lab, start + offset, length):
                    return False, "denied"
            print("    erase via %d covering chunks" % len(chunks))
            return True, None

    return False, "denied"


# ---------------------------------------------------------------------------
# backup
# ---------------------------------------------------------------------------

def cmd_backup(args):
    plan = load_json(args.plan)
    mode = getattr(args, "mode", "critical")
    include_devinfo = bool(getattr(args, "dinfo", False))
    include_userdata = bool(getattr(args, "userdata", False))
    only = set(x for x in (args.only or "").split(",") if x)

    if args.dry_run:
        parts = estimate_parts(plan, mode, include_devinfo, only,
                               include_userdata)
        total = sum(int(p["bytes"]) for p in parts)
        print("Backup plan for %s (%s)"
              % (plan.get("market_name"), plan.get("device")))
        print("  mode       : %s" % mode)
        print("  source OTA : %s" % plan.get("source_ota"))
        print("  partitions : %d" % len(parts))
        print("  known size : %s" % human_bytes(total))
        if mode == "full":
            print("  full mode  : every live GPT partition on LUN0-LUN5")
            print("               except userdata and devinfo")
            print("  note       : last_parti is sized from the live device;")
            print("               the offline estimate is a lower bound")
        print("  devinfo    : %s"
              % ("included (--dinfo)" if include_devinfo
                 else "skipped (use --dinfo to include)"))
        print("  userdata   : %s"
              % ("included (--userdata)" if include_userdata
                 else "skipped (use --userdata to include)"))
        print("  + 12 GPT regions (primary + backup for LUN0..5)")
        print("  backup dir : %s" % os.path.abspath(args.backup_dir))
        for lun in range(6):
            n = len([p for p in parts if int(p["lun"]) == lun])
            if n:
                print("  LUN%d       : %d partitions" % (lun, n))
        return 0

    check_loader(args)
    api = connect(args)
    try:
        vip = None
        try:
            import vipmap
            vip = vipmap.VipMap(loader_paths(args)[2])
        except Exception as err:  # pylint: disable=broad-except
            print("WARN: could not parse the VIP digest table: %s" % err)

        print("\nReading live GPT ...")
        live = {}
        gpt_data = {}
        for lun in range(6):
            data, gpt = read_gpt(api, lun)
            live[lun] = gpt
            gpt_data[lun] = data
            if gpt is None:
                die("LUN %d: could not read the live GPT. Nothing was written." % lun)
            print("  LUN %d: %d partitions, %d sectors (%s)"
                  % (lun, len(gpt.partentries), gpt.totalsectors,
                     human_bytes(gpt.totalsectors * SECTOR)))

        errors, warnings = validate_plan(plan, live)
        for warning in warnings:
            print("  WARN  " + warning)
        if errors:
            print("\nLIVE GPT DOES NOT MATCH THE STOCK OTA LAYOUT:")
            for error in errors:
                print("  ERROR " + error)
            if not args.force:
                die("aborting before reading. Use --force only if you are sure.")
            print("\n--force given: continuing with the live partition offsets.")

        parts = build_backup_parts(plan, mode, live, include_devinfo, only,
                                   include_userdata)
        total = sum(int(p["sectors"]) * SECTOR for p in parts)

        backup_dir = os.path.abspath(args.backup_dir)
        images = os.path.join(backup_dir, "images")
        os.makedirs(images, exist_ok=True)

        missing = 0
        for part in parts:
            expected = int(part["sectors"]) * SECTOR
            path = os.path.join(images, part["file"])
            if not (os.path.isfile(path) and os.path.getsize(path) == expected):
                missing += expected
        free = free_space(backup_dir)

        print("\nBackup mode: %s" % mode)
        print("  partitions : %d" % len(parts))
        print("  size       : %s" % human_bytes(total))
        if mode == "full":
            print("  WARNING    : full backups include super and every other")
            print("               system partition; allow tens of gigabytes.")
        if include_devinfo:
            print("  devinfo    : INCLUDED (--dinfo)")
        else:
            print("  devinfo    : skipped (use --dinfo to include)")
        if include_userdata:
            print("  userdata   : INCLUDED (--userdata)")
        else:
            print("  userdata   : skipped (use --userdata to include)")
        if missing > free and not args.force:
            die("not enough free space in %s: need about %s, have %s. "
                "Free space, use another --backup-dir, or pass --force."
                % (backup_dir, human_bytes(missing), human_bytes(free)))
        if missing > free:
            print("  WARN       : free space is %s, need about %s (--force)"
                  % (human_bytes(free), human_bytes(missing)))

        entries = []
        failures = []
        started = time.time()

        def record(kind, lun, label, start, sectors, path, scope):
            size = os.path.getsize(path)
            digest = sha256_file(path)
            entries.append({
                "kind": kind,
                "lun": int(lun),
                "label": label,
                "start": int(start),
                "sectors": int(sectors),
                "bytes": size,
                "file": os.path.relpath(path, images),
                "sha256": digest,
                "scope": scope,
            })
            print("  ok  %-24s %10s  %s"
                  % (label, human_bytes(size), digest[:16]))

        print("\nDumping GPT regions ...")
        for lun in range(6):
            gpt = live[lun]
            data = gpt_data[lun] or b""
            if not data or len(data) % SECTOR:
                failures.append("gpt_main%d" % lun)
                print("  FAILED gpt_main%d (short/invalid GPT data)" % lun)
            else:
                path = os.path.join(images, "lun%d" % lun, "gpt_main%d.bin" % lun)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as out:
                    out.write(data)
                record("gpt_main", lun, "gpt_main%d" % lun, 0,
                       len(data) // SECTOR, path, SCOPE_GPT)

            bstart = int(gpt.totalsectors) - 5
            path = os.path.join(images, "lun%d" % lun, "gpt_backup%d.bin" % lun)
            if dump_one(api, lun, bstart, 5, path, label="BackupGPT", vip=vip):
                record("gpt_backup", lun, "gpt_backup%d" % lun, bstart, 5,
                       path, SCOPE_GPT)
            else:
                failures.append("gpt_backup%d" % lun)
                print("  FAILED gpt_backup%d" % lun)

        print("\nDumping %d partitions (%s) ..."
              % (len(parts), human_bytes(total)))
        for index, part in enumerate(parts, 1):
            lun = int(part["lun"])
            label = part["label"]
            start = int(part["start"])
            sectors = int(part["sectors"])
            expected = sectors * SECTOR
            path = os.path.join(images, part["file"])

            if (not args.no_resume and os.path.isfile(path)
                    and os.path.getsize(path) == expected):
                print("  [%d/%d] skip %s (already present)"
                      % (index, len(parts), label))
                record("partition", lun, label, start, sectors, path,
                       part["scope"])
                continue

            print("  [%d/%d] read %-24s LUN%d %10s ..."
                  % (index, len(parts), label, lun, human_bytes(expected)))
            if dump_one(api, lun, start, sectors, path, label=label, vip=vip):
                record("partition", lun, label, start, sectors, path,
                       part["scope"])
            else:
                failures.append(label)
                print("  FAILED %s" % label)

        try:
            chip_serial = firehose(api).serial
        except Exception:
            chip_serial = None

        manifest = {
            "tool": "opd2403.py",
            "tool_version": VERSION,
            "device": plan.get("device"),
            "market_name": plan.get("market_name"),
            "codename": plan.get("codename"),
            "platform": plan.get("platform"),
            "sector_size": SECTOR,
            "source_ota": plan.get("source_ota"),
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "chip_serial": chip_serial,
            "backup_mode": mode,
            "includes_devinfo": include_devinfo,
            "includes_userdata": include_userdata,
            "totalsectors": {str(lun): int(gpt.totalsectors)
                             for lun, gpt in live.items() if gpt is not None},
            "gpt_full": {str(lun): gpt_as_list(gpt)
                         for lun, gpt in live.items() if gpt is not None},
            "entries": entries,
            "failures": failures,
        }
        manifest_path = os.path.join(backup_dir, "manifest.json")
        write_json(manifest_path, manifest)
        with open(os.path.join(backup_dir, "manifest.sha256"), "w",
                  encoding="utf-8") as out:
            for entry in entries:
                out.write("%s  images/%s\n"
                          % (entry["sha256"], entry["file"].replace(os.sep, "/")))
        with open(os.path.join(backup_dir, "gpt_live.txt"), "w",
                  encoding="utf-8") as out:
            for lun in range(6):
                gpt = live[lun]
                out.write("\n=== LUN %d ===\n" % lun)
                if gpt is None:
                    out.write("UNREADABLE\n")
                    continue
                for name, part in gpt.partentries.items():
                    out.write("  %-28s start=%-10d sectors=%-9d\n"
                              % (name, part.sector, part.sectors))

        print("\nDone in %.1f s" % (time.time() - started))
        print("  backup   : %s" % backup_dir)
        print("  manifest : %s" % manifest_path)
        if failures:
            print("  FAILED   : %s" % ", ".join(failures))
            if getattr(args, "reboot", True):
                print("  not rebooting because the backup has failures.")
            return 1
        print("  all %d files dumped and hashed." % len(entries))
        if getattr(args, "reboot", True):
            reset_device(api)
        else:
            print("  left the tablet in EDL mode (--no-reboot).")
        return 0
    finally:
        try:
            api.deinit()
        except Exception:
            pass


def validate_plan(plan, live):
    """Compare the live GPT against the stock OTA layout."""
    errors, warnings = [], []
    for lun_s, stock_parts in plan["gpt_full"].items():
        lun = int(lun_s)
        gpt = live.get(lun)
        if gpt is None:
            errors.append("LUN %d: could not read live GPT" % lun)
            continue
        live_map = live_layout(gpt)
        stock_map = {p["name"]: (int(p["start"]), int(p["sectors"]))
                     for p in stock_parts}
        for name, (start, sectors) in stock_map.items():
            if name not in live_map:
                errors.append("LUN %d: partition %s is missing on device"
                              % (lun, name))
                continue
            live_start, live_sectors = live_map[name]
            if live_start != start:
                errors.append("LUN %d: %s starts at %d, expected %d"
                              % (lun, name, live_start, start))
            elif sectors and live_sectors != sectors:
                errors.append("LUN %d: %s has %d sectors, expected %d"
                              % (lun, name, live_sectors, sectors))
        for name in live_map:
            if name not in stock_map:
                warnings.append("LUN %d: device has extra partition %s (ignored)"
                                % (lun, name))
    return errors, warnings


# ---------------------------------------------------------------------------
# restore
# ---------------------------------------------------------------------------

def entry_label(entry):
    kind = entry.get("kind", "partition")
    if kind == "gpt_main":
        return "PrimaryGPT"
    if kind == "gpt_backup":
        return "BackupGPT"
    return entry["label"]


def entry_key(entry):
    """Identity of an entry; labels alone are not unique (last_parti)."""
    return (int(entry["lun"]), entry_label(entry))


def check_source_hashes(entries, images):
    """Hash the selected source images and return the ones that do not match."""
    bad = []
    for index, entry in enumerate(entries, 1):
        path = os.path.join(images, entry["file"])
        print("  [%d/%d] %-24s LUN%d  "
              % (index, len(entries), entry_label(entry), entry["lun"]),
              end="", flush=True)
        actual = sha256_file(path)
        if actual != entry["sha256"]:
            bad.append((entry, actual))
            print("MISMATCH")
        else:
            print("ok")
    return bad


def order_key(entry):
    return (LUN_ORDER.get(int(entry["lun"]), 9), int(entry["start"]))


def load_manifest(backup_dir):
    path = os.path.join(os.path.abspath(backup_dir), "manifest.json")
    if not os.path.isfile(path):
        die("manifest.json not found in %s. Run `backup` first or point "
            "--backup-dir at the backup folder." % os.path.abspath(backup_dir))
    return path, load_json(path)


def preflight_restore(api, entries, gpt_entries, with_gpt):
    """Prove the selected targets exist at the recorded offset and size.

    Reads the live GPT once per LUN and compares every partition label,
    start sector and sector count with the backup manifest.  When the GPT
    itself is being rewritten, the layout may legitimately differ, so only
    capacity and GPT placement are checked.
    """
    errors, warnings = [], []
    checked = 0
    cache = {}

    def live_gpt(lun):
        if lun not in cache:
            _data, gpt = read_gpt(api, lun)
            cache[lun] = gpt
        return cache[lun]

    for entry in entries:
        lun = int(entry["lun"])
        label = entry_label(entry)
        start = int(entry["start"])
        sectors = int(entry["sectors"])
        gpt = live_gpt(lun)
        if gpt is None:
            errors.append("LUN %d: could not read the live GPT" % lun)
            continue
        total = int(gpt.totalsectors)
        if start < 0 or sectors <= 0 or start + sectors > total:
            errors.append("LUN %d: %s range %d+%d is outside the %d-sector LUN"
                          % (lun, label, start, sectors, total))
            continue
        if with_gpt:
            checked += 1
            continue
        part = gpt.partentries.get(label)
        if part is None:
            errors.append("LUN %d: %s is missing on the device" % (lun, label))
            continue
        live_start = int(part.sector)
        live_sectors = int(part.sectors)
        if live_start != start:
            errors.append("LUN %d: %s is at sector %d, backup expects %d"
                          % (lun, label, live_start, start))
        elif live_sectors != sectors:
            errors.append("LUN %d: %s has %d sectors, backup expects %d"
                          % (lun, label, live_sectors, sectors))
        else:
            checked += 1

    if with_gpt:
        for entry in gpt_entries:
            lun = int(entry["lun"])
            start = int(entry["start"])
            sectors = int(entry["sectors"])
            gpt = live_gpt(lun)
            if gpt is None:
                errors.append("LUN %d: could not read the live GPT" % lun)
                continue
            total = int(gpt.totalsectors)
            if entry.get("kind") == "gpt_backup":
                expected = total - sectors
                if start != expected:
                    errors.append("LUN %d: backup GPT is at sector %d, this "
                                  "device expects %d" % (lun, start, expected))
                    continue
            elif start != 0:
                errors.append("LUN %d: primary GPT starts at %d, not 0"
                              % (lun, start))
                continue
            if start + sectors > total:
                errors.append("LUN %d: GPT range %d+%d is outside the %d-sector "
                              "LUN" % (lun, start, sectors, total))
                continue
            checked += 1

    return errors, warnings, checked, cache


def verify_entry(api, entry, vip, tmpdir, chunk_sectors=16384):
    """Read an entry back in chunks and compare its sha256.

    Chunking keeps restore --verify usable for a full userdata image without
    needing a second copy of the image on disk.
    """
    digest = hashlib.sha256()
    sectors = int(entry["sectors"])
    start = int(entry["start"])
    lun = int(entry["lun"])
    label = entry_label(entry)
    if entry.get("kind") == "gpt_main":
        # dump_one uses cmd_read, but the primary GPT is normally read with
        # get_gpt (the same path the backup used).  Compare that data instead.
        data, gpt = read_gpt(api, lun)
        if gpt is None or not data:
            return False, "GPT readback"
        if len(data) != int(entry["bytes"]):
            return False, "GPT size mismatch"
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            return False, "sha mismatch"
        return True, None
    tmp = os.path.join(tmpdir, "readback.bin")
    try:
        for offset in range(0, sectors, chunk_sectors):
            count = min(chunk_sectors, sectors - offset)
            safe_rm(tmp)
            if not read_range(api, lun, start + offset, count, tmp, label, vip):
                return False, "readback"
            if os.path.getsize(tmp) != count * SECTOR:
                return False, "short read"
            with open(tmp, "rb") as src:
                while True:
                    block = src.read(4 * 1024 * 1024)
                    if not block:
                        break
                    digest.update(block)
    finally:
        safe_rm(tmp)
    if digest.hexdigest() != entry["sha256"]:
        return False, "sha mismatch"
    return True, None


def cmd_restore(args):
    manifest_path, manifest = load_manifest(args.backup_dir)
    backup_dir = os.path.dirname(manifest_path)
    images = os.path.join(backup_dir, "images")

    mode = getattr(args, "mode", "critical")
    include_devinfo = bool(getattr(args, "dinfo", False))
    include_userdata = bool(getattr(args, "userdata", False))
    include_persist = bool(getattr(args, "persist", False))
    only = set(x for x in (args.only or "").split(",") if x)
    all_entries = [e for e in manifest["entries"]
                   if e.get("kind", "partition") == "partition"]
    gpt_entries = [e for e in manifest["entries"]
                   if e.get("kind") in ("gpt_main", "gpt_backup")]

    required = ("lun", "start", "sectors", "bytes", "file", "sha256")
    for entry in all_entries + gpt_entries:
        missing = [key for key in required if key not in entry]
        if missing:
            die("manifest entry %r LUN%s is missing %s; the backup is damaged."
                % (entry.get("label", "?"), entry.get("lun", "?"),
                   ", ".join(missing)))

    _check_opt_in(only, include_devinfo, include_userdata, include_persist)

    if only:
        entries = [e for e in all_entries if e["label"] in only]
        if not entries:
            die("--only matched no partition in %s" % manifest_path)
    elif mode == "full":
        entries = list(all_entries)
    else:
        entries = [e for e in all_entries if entry_scope(e) != SCOPE_USER]

    has_devinfo = any(is_devinfo(e) for e in all_entries)
    has_userdata = any(is_userdata(e) for e in all_entries)
    has_persist = any(is_persist(e) for e in all_entries)
    if not include_devinfo:
        entries = [e for e in entries if not is_devinfo(e)]
    if not include_userdata:
        entries = [e for e in entries if not is_userdata(e)]
    if not include_persist:
        entries = [e for e in entries if not is_persist(e)]

    entries.sort(key=order_key)
    gpt_entries.sort(key=lambda e: (0 if e["kind"] == "gpt_main" else 1,
                                    int(e["lun"])))

    todo = []
    if args.with_gpt:
        todo.extend(gpt_entries)
    todo.extend(entries)

    problems = []
    for entry in todo:
        path = os.path.join(images, entry["file"])
        if not os.path.isfile(path):
            problems.append("missing %s" % path)
        elif os.path.getsize(path) != int(entry["bytes"]):
            problems.append("size mismatch %s (%d != %d)"
                            % (path, os.path.getsize(path), entry["bytes"]))

    total = sum(int(e["bytes"]) for e in todo)
    print("Restore plan for %s (%s)"
          % (manifest.get("market_name"), manifest.get("device")))
    print("  backup       : %s" % backup_dir)
    print("  backup mode  : %s"
          % (manifest.get("backup_mode") or "critical (legacy)"))
    print("  restore mode : %s%s"
          % (mode, " (--only)" if only else ""))
    print("  source check : %s"
          % ("skipped (--skip-source-check)" if args.skip_source_check
             else "sha256 before writing"))
    print("  reboot       : %s"
          % ("yes" if getattr(args, "reboot", True)
             else "no (--no-reboot)"))
    print("  entries      : %d%s"
          % (len(todo), " (GPT included)" if args.with_gpt else ""))
    if not args.with_gpt:
        print("  GPT          : not rewritten (add --with-gpt if needed)")
    print("  total bytes  : %s" % human_bytes(total))
    print("  backup date  : %s" % manifest.get("created"))
    print("  chip serial  : %s" % manifest.get("chip_serial"))
    recorded_failures = manifest.get("failures") or []
    if recorded_failures:
        print("  WARNING      : backup recorded failed reads: %s"
              % ", ".join(str(x) for x in recorded_failures))
        print("                 selected entries are still hash-checked")
    if mode == "full" and not only:
        if any(entry_scope(e) == SCOPE_USER for e in entries):
            print("  WARNING      : full restore overwrites super and other")
            print("                 system userspace partitions")
        if any(is_userdata(e) for e in entries):
            print("  WARNING      : full restore overwrites userdata (--userdata)")
    devinfo_selected = any(is_devinfo(e) for e in entries)
    userdata_selected = any(is_userdata(e) for e in entries)
    if has_devinfo and not include_devinfo:
        print("  devinfo      : skipped (use --dinfo to restore it)")
    elif include_devinfo and devinfo_selected:
        print("  devinfo      : INCLUDED (--dinfo)")
    elif include_devinfo and not has_devinfo:
        print("  devinfo      : not present in this backup")
    elif include_devinfo:
        print("  devinfo      : skipped (not selected by --only)")
    if has_userdata and not include_userdata:
        print("  userdata     : skipped (use --userdata to restore it)")
    elif include_userdata and userdata_selected:
        print("  userdata     : INCLUDED (--userdata)")
    elif include_userdata and not has_userdata:
        print("  userdata     : not present in this backup")
    elif include_userdata:
        print("  userdata     : skipped (not selected by --only)")
    persist_selected = any(is_persist(e) for e in entries)
    if has_persist and not include_persist:
        print("  persist      : skipped (use --persist to restore it)")
    elif include_persist and persist_selected:
        print("  persist      : INCLUDED (--persist)")
    elif include_persist and has_persist:
        print("  persist      : skipped (not selected by --only)")
    elif include_persist:
        print("  persist      : not present in this backup")
    if persist_selected:
        print("  WARNING      : persist holds device-unique calibration data")
    persist_zero = False
    persist_entry = next((e for e in entries if is_persist(e)), None)
    if persist_entry is not None:
        persist_path = os.path.join(images, persist_entry["file"])
        if os.path.isfile(persist_path):
            persist_zero = file_is_zero(persist_path)
            if persist_zero:
                print("  WARNING      : persist image is all zero")
    if args.dry_run:
        for entry in todo:
            print("  LUN%-2d %-28s sector %-10d %8s"
                  % (entry["lun"], entry["label"], entry["start"],
                     human_bytes(entry["bytes"])))
        if problems:
            print("\nWARNING: backup set is incomplete:")
            for problem in problems:
                print("  " + problem)
        return 0

    if problems:
        print("Backup set is incomplete:")
        for problem in problems:
            print("  " + problem)
        die("refusing to restore from an incomplete backup.")

    if persist_zero and not args.force:
        die("persist image is all zero; refusing to write it without --force.")

    if not args.skip_source_check:
        print("\nChecking backup source hashes before writing ...")
        bad_hashes = check_source_hashes(todo, images)
        if bad_hashes:
            for entry, actual in bad_hashes:
                print("  MISMATCH %-24s LUN%d expected %s got %s"
                      % (entry_label(entry), entry["lun"], entry["sha256"],
                         actual))
            die("backup image hash mismatch; refusing to write. Run "
                "`verify` and make a fresh backup, or use "
                "--skip-source-check if you really mean it.")

    check_loader(args)
    api = connect(args)
    try:
        vip = None
        try:
            import vipmap
            vip = vipmap.VipMap(loader_paths(args)[2])
        except Exception as err:  # pylint: disable=broad-except
            print("WARN: could not parse the VIP digest table: %s" % err)

        try:
            live_serial = firehose(api).serial
        except Exception:
            live_serial = None
        wanted_serial = manifest.get("chip_serial")
        if (not args.force and wanted_serial is not None
                and live_serial is not None):
            if int(live_serial) != int(wanted_serial):
                die("chip serial mismatch: device=%s backup=%s "
                    "(use --force to override)" % (live_serial, wanted_serial))

        print("\nValidating the target device ...")
        errors, warnings, checked, _cache = preflight_restore(
            api, entries, gpt_entries, args.with_gpt)
        for warning in warnings:
            print("  WARN  " + warning)
        luns = sorted({int(entry["lun"]) for entry in todo})
        print("  LUNs         : %s" % ", ".join(str(lun) for lun in luns))
        if errors:
            print("Target validation failed:")
            for error in errors:
                print("  ERROR " + error)
            if not args.force:
                die("device does not match the backup at these targets. "
                    "Nothing was written; use --force only if you are sure.")
            print("  --force given: continuing despite preflight errors.")
        else:
            print("  %d target(s) exist at the recorded offset and size."
                  % checked)

        noninteractive = bool(getattr(args, "noninteractive", False)
                              or getattr(args, "yes", False))
        if not noninteractive:
            if not sys.stdin.isatty():
                die("no terminal for confirmation; use --noninteractive to "
                    "flash without a prompt.")
            prompt = ("\nType 'yes' to flash %d entr%s to the tablet: "
                      % (len(todo), "y" if len(todo) == 1 else "ies"))
            try:
                answer = input(prompt)
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("yes", "y"):
                print("Aborted; nothing was written.")
                return 1
        else:
            print("  noninteractive: starting the flash.")

        started = time.time()
        failures, protected = [], set()
        for index, entry in enumerate(todo, 1):
            path = os.path.join(images, entry["file"])
            label = entry_label(entry)
            print("  [%d/%d] write %-24s LUN%d sector %-10d %8s"
                  % (index, len(todo), label, entry["lun"],
                     entry["start"], human_bytes(entry["bytes"])))
            ok, reason = write_range(
                api, int(entry["lun"]), int(entry["start"]),
                int(entry["sectors"]), path, label, vip)
            if not ok:
                if entry.get("kind", "").startswith("gpt_"):
                    die("GPT write failed (%s, LUN%d, %s); aborting before "
                        "partition writes."
                        % (label, entry["lun"], reason))
                if reason == "protected":
                    protected.add(entry_key(entry))
                    print("    write-protected by the VIP digest; "
                          "keeping the factory copy")
                else:
                    failures.append("%s (LUN%d: %s)"
                                    % (label, entry["lun"], reason))
                    print("    FAILED (%s)" % reason)

        if args.verify:
            print("\nVerifying (reading everything back) ...")
            verify_dir = os.path.join(backup_dir, ".verify")
            os.makedirs(verify_dir, exist_ok=True)
            try:
                for index, entry in enumerate(todo, 1):
                    if entry_key(entry) in protected:
                        continue
                    ok, why = verify_entry(api, entry, vip, verify_dir)
                    if not ok:
                        failures.append("%s (LUN%d: %s)"
                                        % (entry_label(entry), entry["lun"],
                                           why))
                        print("    FAILED %s LUN%d (%s)"
                              % (entry_label(entry), entry["lun"], why))
                    else:
                        print("    ok %-24s LUN%d"
                              % (entry_label(entry), entry["lun"]))
            finally:
                safe_rm(verify_dir)

        print("\nDone in %.1f s" % (time.time() - started))
        if protected:
            print("Write-protected (factory copy kept): %s"
                  % ", ".join("%s LUN%d" % (label, lun)
                              for lun, label in sorted(protected)))
        if failures:
            print("FAILED: %s" % ", ".join(failures))
            if getattr(args, "reboot", True):
                print("Not rebooting because the restore has failures.")
            return 1
        print("All requested partitions restored.")
        if getattr(args, "reboot", True):
            reset_device(api)
        else:
            print("Left the tablet in EDL mode (--no-reboot).")
        return 0
    finally:
        try:
            api.deinit()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# erase userdata
# ---------------------------------------------------------------------------

def cmd_erase_userdata(args):
    if args.dry_run:
        extra = " and metadata" if args.include_metadata else ""
        print("Dry run: would read the live GPT and erase userdata%s." % extra)
        print("Nothing was connected or erased. Re-run with --yes to do it.")
        return 0

    check_loader(args)
    api = connect(args)
    try:
        vip = None
        try:
            import vipmap
            vip = vipmap.VipMap(loader_paths(args)[2])
        except Exception as err:  # pylint: disable=broad-except
            print("WARN: could not parse the VIP digest table: %s" % err)

        print("\nReading live GPT ...")
        live = {}
        for lun in range(6):
            _data, gpt = read_gpt(api, lun)
            live[lun] = gpt
            if gpt is None:
                die("LUN %d: could not read the live GPT. Nothing was erased." % lun)

        targets = []
        for wanted in (["userdata"] + (["metadata"] if args.include_metadata else [])):
            found = None
            for lun in range(6):
                gpt = live.get(lun)
                if gpt is not None and wanted in gpt.partentries:
                    found = (lun, gpt.partentries[wanted])
                    break
            if found is None:
                if wanted == "userdata":
                    die("userdata partition not found in the live GPT.")
                print("  WARN: %s partition not found; skipping" % wanted)
                continue
            targets.append((wanted, found[0], found[1]))

        print("Erase targets:")
        for name, lun, part in targets:
            print("  %-12s LUN%d sector %-10d %s"
                  % (name, lun, int(part.sector), human_bytes(int(part.sectors) * SECTOR)))

        if args.dry_run:
            return 0
        if not args.yes:
            die("refusing to erase without --yes. This destroys user data.")

        failures = []
        for name, lun, part in targets:
            print("  erasing %s (LUN%d, %d sectors) ..."
                  % (name, lun, int(part.sectors)))
            ok, reason = erase_range(api, lun, int(part.sector),
                                     int(part.sectors), name, vip)
            if not ok:
                failures.append(name)
                print("    FAILED (%s)" % reason)
            else:
                print("    erased")

        if args.reset and not failures:
            print("\nSending reset ...")
            try:
                api.reset()
            except Exception as err:  # pylint: disable=broad-except
                print("  reset failed: %s" % err)

        if failures:
            print("FAILED: %s" % ", ".join(failures))
            return 1
        print("User data erased. Android will recreate userdata on next boot.")
        return 0
    finally:
        try:
            api.deinit()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# offline deep checks
# ---------------------------------------------------------------------------

GPT_MAGIC = b"EFI PART"


def _parse_gpt_image(path):
    """Parse one gpt_mainN.bin/gpt_backupN.bin file.

    Returns the header fields and the partition list.  Both the header CRC and
    the entry-array CRC are verified, and the entry array is located by its
    CRC instead of by a fixed offset (the primary and backup layouts differ).
    """
    with open(path, "rb") as src:
        data = src.read()
    pos = data.find(GPT_MAGIC)
    if pos < 0:
        raise ValueError("no EFI PART signature")
    if pos + 92 > len(data):
        raise ValueError("truncated GPT header")
    revision, header_size, header_crc = struct.unpack_from("<III", data,
                                                            pos + 8)
    if revision != 0x00010000:
        raise ValueError("unexpected GPT revision 0x%08x" % revision)
    if header_size < 92 or header_size > 4096 or pos + header_size > len(data):
        raise ValueError("bad GPT header size %d" % header_size)
    header_crc_calc = binascii.crc32(
        data[pos:pos + 16] + b"\x00\x00\x00\x00"
        + data[pos + 20:pos + header_size]) & 0xFFFFFFFF
    if header_crc_calc != header_crc:
        raise ValueError("header CRC mismatch")
    current_lba, backup_lba, first_usable, last_usable = struct.unpack_from(
        "<QQQQ", data, pos + 24)
    entries_lba, = struct.unpack_from("<Q", data, pos + 72)
    num_entries, entry_size, entries_crc = struct.unpack_from(
        "<III", data, pos + 80)
    if entry_size < 128 or entry_size % 8 or not 1 <= num_entries <= 4096:
        raise ValueError("bad GPT entry geometry")
    entry_len = num_entries * entry_size
    entries_off = None
    for candidate in (pos + SECTOR, pos - entry_len, 0, SECTOR):
        if 0 <= candidate <= len(data) - entry_len:
            got = binascii.crc32(
                data[candidate:candidate + entry_len]) & 0xFFFFFFFF
            if got == entries_crc:
                entries_off = candidate
                break
    if entries_off is None:
        raise ValueError("entry array CRC mismatch")
    parts = []
    for index in range(num_entries):
        entry = data[entries_off + index * entry_size:
                     entries_off + (index + 1) * entry_size]
        if entry[:16] == b"\x00" * 16:
            continue
        start, end = struct.unpack_from("<QQ", entry, 32)
        name = entry[56:128].decode("utf-16-le", "replace").split("\x00")[0]
        parts.append((name, start, end - start + 1))
    return {
        "current_lba": current_lba,
        "backup_lba": backup_lba,
        "first_usable": first_usable,
        "last_usable": last_usable,
        "entries_lba": entries_lba,
        "num_entries": num_entries,
        "entry_size": entry_size,
        "parts": parts,
    }


def _image_tags(path):
    """Recognise the content of a partition image from its first 64 KiB."""
    with open(path, "rb") as src:
        head = src.read(64 * 1024)
    tags = set()
    if not head.strip(b"\x00"):
        tags.add("zeros")
    if head[:4] == b"\x7fELF":
        tags.add("elf")
    if head[:8] == b"ANDROID!":
        tags.add("android_boot")
    if head[:8] == b"VNDRBOOT":
        tags.add("vendor_boot")
    if head[:4] in (b"AVB0", b"AVBf"):
        tags.add("avb")
    if head[:4] in (b"DTBO", b"\xd7\xb7\xab\x1e"):
        tags.add("dtbo")
    if head[:4] in (b"TDCO", b"OCDT"):
        tags.add("ocdt")
    if b"gDla" in head[4096:8192] or b"LP_METADATA" in head:
        tags.add("super")
    if head[1080:1082] == b"\x53\xef":
        tags.add("ext4")
    if head[1024:1028] == b"\x10\x20\xf5\xf2":
        tags.add("f2fs")
    if (head[3:11] in (b"MSDOS5.0", b"MSWIN4.1", b"BSD4.4  ")
            or head[54:57] == b"FAT" or head[82:90] == b"FAT32   "):
        tags.add("fat")
    if head[:4] == b"DDPH" or b"SPLASH" in head[:256]:
        tags.add("splash")
    if b"PTBL" in head[:256]:
        tags.add("qweslic")
    if head[:4] == b"IMTL":
        tags.add("imtl")
    if b"PHOENIX" in head[:256]:
        tags.add("phoenix")
    if b"OEM~~OEM" in head[:256]:
        tags.add("oemst")
    if b"versionrelease" in head[:256]:
        tags.add("cdt_version")
    return tags


def _expected_tags(label):
    """Magic bytes a healthy image for this label must contain."""
    if label.startswith("xbl_sc_"):
        return set()
    if re.match(r"^(xbl|abl|aop|aop_config|tz|hyp|uefi|uefisecapp|"
                r"keymaster|devcfg|qupfw|imagefv|shrm|cpucp|cpucp_dtb|"
                r"featenabler|oplus_sec|xbl_ramdump|secdata|storsec)(_|$)",
                label):
        return {"elf"}
    if label in ("apdp", "apdpb"):
        return {"elf"}
    if label.startswith(("boot_", "init_boot_", "recovery_")):
        return {"android_boot"}
    if label.startswith("vendor_boot"):
        return {"vendor_boot"}
    if label.startswith("vbmeta"):
        return {"avb"}
    if label.startswith("dtbo"):
        return {"dtbo"}
    if label == "super":
        return {"super"}
    if label.startswith(("modem", "bluetooth")):
        return {"fat"}
    if label in ("qmcs", "spunvm"):
        return {"fat"}
    if label in ("persist", "metadata", "dsp_a", "dsp_b"):
        return {"ext4", "f2fs"}
    if label == "logfs":
        return {"fat", "ext4", "f2fs"}
    if label == "ocdt":
        return {"ocdt"}
    return set()


def _primary_tag(tags):
    for tag in ("elf", "android_boot", "vendor_boot", "avb", "dtbo", "super",
                "ext4", "f2fs", "fat", "ocdt", "splash", "qweslic", "imtl",
                "phoenix", "oemst", "cdt_version"):
        if tag in tags:
            return tag
    return "zeros" if "zeros" in tags else "unknown"


def deep_verify(manifest, images, check_entries=None):
    """Check GPT CRCs/layout and the content signature of every image.

    This complements the sha256 check: a file can match its manifest hash and
    still contain the wrong kind of data (for example, a truncated read that
    happened to be hashed).  The checks here are structural and deliberately
    conservative: only well-known partition types must have a known magic.
    """
    if check_entries is None:
        check_entries = manifest["entries"]
    problems = []
    notes = []
    by_key = {(int(entry["lun"]), entry["label"]): entry
              for entry in manifest["entries"]}
    gpt_full = {str(lun): {part["name"]: part for part in parts}
                for lun, parts in manifest.get("gpt_full", {}).items()}
    totals = manifest.get("totalsectors", {})

    if manifest.get("failures"):
        problems.append("manifest records failed reads: %s"
                        % ", ".join(manifest["failures"]))
    has_userdata = any(entry["label"] == USERDATA_LABEL
                       for entry in manifest["entries"])
    has_devinfo = any(entry["label"] == DEVINFO_LABEL
                      for entry in manifest["entries"])
    if "includes_userdata" in manifest:
        if manifest["includes_userdata"] and not has_userdata:
            problems.append("manifest says userdata is included but has no "
                            "entry")
        if not manifest["includes_userdata"] and has_userdata:
            problems.append("userdata entry present without includes_userdata")
    if "includes_devinfo" in manifest:
        if manifest["includes_devinfo"] and not has_devinfo:
            problems.append("manifest says devinfo is included but has no "
                            "entry")
        if not manifest["includes_devinfo"] and has_devinfo:
            problems.append("devinfo entry present without includes_devinfo")

    gpt_ok = 0
    gpt_total = 0
    for lun_s in sorted(gpt_full, key=int):
        lun = int(lun_s)
        gpt_total += 1
        main_entry = by_key.get((lun, "gpt_main%d" % lun))
        backup_entry = by_key.get((lun, "gpt_backup%d" % lun))
        if not main_entry or not backup_entry:
            problems.append("LUN%d: missing GPT image in manifest" % lun)
            continue
        try:
            main = _parse_gpt_image(os.path.join(images, main_entry["file"]))
            backup = _parse_gpt_image(os.path.join(images,
                                                   backup_entry["file"]))
        except Exception as err:  # pylint: disable=broad-except
            problems.append("LUN%d: %s" % (lun, err))
            continue
        expected_backup = None
        if str(lun) in totals:
            expected_backup = int(totals[str(lun)]) - 1
        if main["current_lba"] != 1:
            problems.append("LUN%d: primary GPT current LBA is not 1" % lun)
        if backup["backup_lba"] != 1:
            problems.append("LUN%d: backup GPT alternate LBA is not 1" % lun)
        if expected_backup is not None:
            if main["backup_lba"] != expected_backup:
                problems.append("LUN%d: primary GPT backup LBA is wrong" % lun)
            if backup["current_lba"] != expected_backup:
                problems.append("LUN%d: backup GPT current LBA is wrong" % lun)
        main_parts = sorted(main["parts"])
        backup_parts = sorted(backup["parts"])
        if main_parts != backup_parts:
            problems.append("LUN%d: primary and backup GPT entries differ" % lun)
            continue
        gpt_ok += 1

        plan = gpt_full[lun_s]
        seen = set()
        for name, start, sectors in main_parts:
            seen.add(name)
            expected = plan.get(name)
            if expected is None:
                problems.append("LUN%d: live GPT has unknown partition %s"
                                % (lun, name))
                continue
            if int(expected["start"]) != start:
                problems.append("LUN%d %s: GPT start %d != plan %d"
                                % (lun, name, start, expected["start"]))
            if int(expected["sectors"]) and int(expected["sectors"]) != sectors:
                problems.append("LUN%d %s: GPT sectors %d != plan %d"
                                % (lun, name, sectors, expected["sectors"]))
        for name, expected in plan.items():
            if int(expected["sectors"]) and name not in seen:
                problems.append("LUN%d: plan partition %s missing from GPT"
                                % (lun, name))

    counts = {}
    for entry in check_entries:
        if entry.get("kind", "partition") != "partition":
            continue
        label = entry["label"]
        path = os.path.join(images, entry["file"])
        if not os.path.isfile(path):
            continue  # the sha256 pass already reports this
        if os.path.getsize(path) != int(entry["bytes"]):
            continue
        tags = _image_tags(path)
        primary = _primary_tag(tags)
        counts[primary] = counts.get(primary, 0) + 1
        expected = _expected_tags(label)
        if expected and not tags.intersection(expected):
            problems.append("%s: content looks like %s, expected %s"
                            % (label, primary, "/".join(sorted(expected))))
        if "zeros" in tags and label in ("frp", "dinfo", "toolsfv",
                                         "oplusreserve2"):
            notes.append("%s is all zero (may be normal on some units)"
                         % label)
        plan = gpt_full.get(str(entry["lun"]), {}).get(label)
        if plan:
            if int(plan["start"]) != int(entry["start"]):
                problems.append("%s: image start %d != plan %d"
                                % (label, entry["start"], plan["start"]))
            if (int(plan["sectors"])
                    and int(plan["sectors"]) != int(entry["sectors"])):
                problems.append("%s: image sectors %d != plan %d"
                                % (label, entry["sectors"], plan["sectors"]))
        if int(entry["sectors"]) * SECTOR != int(entry["bytes"]):
            problems.append("%s: bytes != sectors * %d" % (label, SECTOR))

    print("\nContent checks (--deep):")
    print("  GPT    : %d/%d primary+backup pairs agree, CRCs OK"
          % (gpt_ok, gpt_total))
    print("  images : %s"
          % ", ".join("%d %s" % (counts[tag], tag)
                      for tag in sorted(counts)))
    for note in notes:
        print("  note   : %s" % note)
    return problems


# ---------------------------------------------------------------------------
# offline commands
# ---------------------------------------------------------------------------

def cmd_verify(args):
    manifest_path, manifest = load_manifest(args.backup_dir)
    backup_dir = os.path.dirname(manifest_path)
    images = os.path.join(backup_dir, "images")
    only = set(x for x in (args.only or "").split(",") if x)
    entries = manifest["entries"]
    if only:
        entries = [e for e in entries if e["label"] in only]
        if not entries:
            die("--only matched no entry in %s" % manifest_path)

    bad = []
    total = 0
    for index, entry in enumerate(entries, 1):
        path = os.path.join(images, entry["file"])
        total += int(entry["bytes"])
        if not os.path.isfile(path):
            bad.append("%s: missing" % entry["label"])
            print("  MISSING %s" % path)
            continue
        size = os.path.getsize(path)
        if size != int(entry["bytes"]):
            bad.append("%s: size %d != %d" % (entry["label"], size, entry["bytes"]))
            print("  BAD SIZE %s" % entry["label"])
            continue
        if args.quick:
            if index % 16 == 0 or index == len(entries):
                print("  checked %d/%d" % (index, len(entries)))
            continue
        digest = sha256_file(path)
        if digest != entry["sha256"]:
            bad.append("%s: sha256 mismatch" % entry["label"])
            print("  MISMATCH %s" % entry["label"])
        elif index % 16 == 0 or index == len(entries):
            print("  ok %d/%d" % (index, len(entries)))

    if getattr(args, "deep", False):
        bad.extend("deep: " + problem
                   for problem in deep_verify(manifest, images, entries))

    print("\nBackup: %s" % backup_dir)
    print("  files  : %d" % len(entries))
    print("  bytes  : %s" % human_bytes(total))
    if bad:
        print("  RESULT : FAIL (%d problems)" % len(bad))
        for problem in bad:
            print("    " + problem)
        return 1
    print("  RESULT : OK")
    return 0


def cmd_info(args):
    manifest_path, manifest = load_manifest(args.backup_dir)
    backup_dir = os.path.dirname(manifest_path)
    entries = manifest["entries"]
    partitions = [e for e in entries
                  if e.get("kind", "partition") == "partition"]
    gpts = [e for e in entries if e.get("kind", "").startswith("gpt_")]
    total = sum(int(e["bytes"]) for e in entries)
    counts = {}
    for entry in entries:
        scope = entry_scope(entry)
        counts[scope] = counts.get(scope, 0) + 1
    print("Backup: %s" % backup_dir)
    print("  device       : %s (%s)" % (manifest.get("market_name"),
                                        manifest.get("device")))
    print("  codename     : %s" % manifest.get("codename"))
    print("  platform     : %s" % manifest.get("platform"))
    print("  created      : %s" % manifest.get("created"))
    print("  chip serial  : %s" % manifest.get("chip_serial"))
    print("  source OTA   : %s" % manifest.get("source_ota"))
    print("  backup mode  : %s"
          % (manifest.get("backup_mode") or "critical (legacy)"))
    print("  devinfo      : %s"
          % ("included" if counts.get(SCOPE_DEVICE) else "not included"))
    print("  userdata     : %s"
          % ("included" if counts.get(SCOPE_DATA) else "not included"))
    print("  entries      : %d (%d partitions + %d GPT regions)"
          % (len(entries), len(partitions), len(gpts)))
    print("  scopes       : %d critical, %d userspace, %d userdata, %d GPT, "
          "%d devinfo"
          % (counts.get(SCOPE_CRITICAL, 0), counts.get(SCOPE_USER, 0),
             counts.get(SCOPE_DATA, 0), counts.get(SCOPE_GPT, 0),
             counts.get(SCOPE_DEVICE, 0)))
    print("  total bytes  : %s" % human_bytes(total))
    print("  failures     : %s" % (", ".join(manifest.get("failures") or []) or "none"))
    print("  LUN totals   :")
    for lun, sectors in sorted(manifest.get("totalsectors", {}).items(),
                               key=lambda kv: int(kv[0])):
        print("    LUN%s: %d sectors (%s)" % (lun, sectors,
                                              human_bytes(int(sectors) * SECTOR)))
    return 0


def cmd_doctor(args):
    ok = True
    print("OPD2403 toolkit %s" % VERSION)
    print("  python      : %s" % sys.version.split()[0])
    print("  platform    : %s %s" % (platform.system(), platform.machine()))
    print("  script      : %s" % os.path.abspath(__file__))

    try:
        edl_dir = _find_edl_dir(args.edl_dir)
        print("  EDL checkout: %s" % edl_dir)
    except SystemExit:
        print("  EDL checkout: NOT FOUND")
        return 1

    try:
        _api_mod, _fh_mod, fc_mod, vipfirehose = load_edl(edl_dir)
        patched = fc_mod.firehose is vipfirehose.firehose
        print("  VIP runtime : %s" % ("OK" if patched else "FAILED"))
        if not patched:
            ok = False
    except Exception as err:  # pylint: disable=broad-except
        print("  VIP runtime : FAILED (%s)" % err)
        ok = False

    directory, programmer, digest, sign = loader_paths(args)
    print("  loader dir  : %s" % directory)
    for name, path in (("programmer", programmer), ("digest", digest),
                       ("signature", sign)):
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            print("    %-10s: OK (%s)" % (name, human_bytes(os.path.getsize(path))))
        else:
            print("    %-10s: MISSING %s" % (name, path))
            ok = False

    plan_path = os.path.abspath(args.plan)
    if os.path.isfile(plan_path):
        try:
            plan = load_json(plan_path)
            print("  plan        : OK (%d critical partitions; "
                  "devinfo/userdata opt-in)" % len(plan["partitions"]))
        except Exception as err:  # pylint: disable=broad-except
            print("  plan        : BAD (%s)" % err)
            ok = False
    else:
        print("  plan        : MISSING %s" % plan_path)
        ok = False

    manifest_path = os.path.join(os.path.abspath(args.backup_dir), "manifest.json")
    if os.path.isfile(manifest_path):
        try:
            manifest = load_json(manifest_path)
            print("  backup      : OK (%d entries, %s)"
                  % (len(manifest["entries"]),
                     human_bytes(sum(int(e["bytes"]) for e in manifest["entries"]))))
        except Exception as err:  # pylint: disable=broad-except
            print("  backup      : BAD (%s)" % err)
            ok = False
    else:
        print("  backup      : not present yet (%s)" % manifest_path)

    try:
        import usb.core
        device = usb.core.find(idVendor=int(args.vid, 16), idProduct=int(args.pid, 16))
        if device is None:
            print("  USB device  : not connected (%s:%s)" % (args.vid, args.pid))
        else:
            print("  USB device  : FOUND (%s:%s)" % (args.vid, args.pid))
    except Exception as err:  # pylint: disable=broad-except
        print("  USB device  : could not query (%s)" % err)
        print("                %s" % usb_help())

    print("\nResult: %s" % ("OK" if ok else "PROBLEMS FOUND"))
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# argument parsing
# ---------------------------------------------------------------------------

def add_common(parser):
    parser.add_argument("--edl-dir", default=None,
                        help="path to the unmodified bkerler/edl checkout "
                             "(default: $EDL_DIR, ./edl, ~/edl)")
    parser.add_argument("--loader-dir", default=DEFAULT_LOADER_DIR,
                        help="directory with the programmer, digest and signature "
                             "(default: %(default)s)")
    parser.add_argument("--programmer", default=None,
                        help="programmer filename inside --loader-dir "
                             "(default: %s)" % PROGRAMMER_NAME)
    parser.add_argument("--digest", default=None,
                        help="signed digest filename inside --loader-dir "
                             "(default: %s)" % DIGEST_NAME)
    parser.add_argument("--sign", default=None,
                        help="signature filename inside --loader-dir "
                             "(default: %s)" % SIGN_NAME)
    parser.add_argument("--backup-dir", default=DEFAULT_BACKUP_DIR,
                        help="backup directory (default: %(default)s)")
    parser.add_argument("--plan", default=DEFAULT_PLAN,
                        help="partition plan JSON (default: %(default)s)")
    parser.add_argument("--vid", default="05c6",
                        help="USB vendor id in hex (default: %(default)s)")
    parser.add_argument("--pid", default="9008",
                        help="USB product id in hex (default: %(default)s)")
    parser.add_argument("--debug", action="store_true",
                        help="enable EDL debug logging (writes log.txt)")


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    add_common(common)

    parser = argparse.ArgumentParser(
        prog="opd2403.py",
        description="OnePlus Pad 2 (OPD2403) EDL backup/restore toolkit. "
                    "Uses a normal unmodified bkerler/edl checkout and installs "
                    "the OPPO VIP handshake at runtime.",
        epilog="Examples:\n"
               "  opd2403.py doctor\n"
               "  opd2403.py backup --dry-run\n"
               "  opd2403.py backup                  # critical (default)\n"
               "  opd2403.py backup --full           # system, no userdata\n"
               "  opd2403.py backup --dinfo           # include devinfo\n"
               "  opd2403.py backup --userdata        # include user data\n"
               "  opd2403.py verify\n"
               "  opd2403.py restore --dry-run\n"
               "  opd2403.py restore                 # validate + ask first\n"
               "  opd2403.py restore --noninteractive  # no prompt\n"
               "  opd2403.py restore --full          # system, no userdata\n"
               "  opd2403.py restore --with-gpt\n"
               "  opd2403.py erase-userdata --yes\n"
               "\nPut the three leaked OPPO files in ./loader and the backup in "
               "./backup (see loader/README.md and backup/README.md).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common])
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command", metavar="command")

    p = sub.add_parser("backup", parents=[common],
                       help="read critical or full device partitions",
                       description="Read boot-critical partitions by default. "
                                   "Use --full for every GPT partition except "
                                   "userdata. Read-only: never programs "
                                   "or erases.")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--critical", dest="mode", action="store_const",
                       const="critical",
                       help="bootloader/firmware/calibration only (default)")
    group.add_argument("--full", dest="mode", action="store_const",
                       const="full",
                       help="every live GPT partition except userdata "
                            "(super, rawdump, logdump, ...)")
    p.add_argument("--dinfo", action="store_true",
                   help="include the devinfo partition (excluded by default)")
    p.add_argument("--userdata", action="store_true",
                   help="include userdata (excluded by default)")
    p.add_argument("--dry-run", action="store_true",
                   help="print the plan without connecting")
    p.add_argument("--only", default="",
                   help="comma separated partition labels (GPT is always dumped)")
    p.add_argument("--no-resume", action="store_true",
                   help="re-dump files even if a correct-size file exists")
    p.add_argument("--force", action="store_true",
                   help="continue despite a GPT mismatch or low disk space")
    reboot = p.add_mutually_exclusive_group()
    reboot.add_argument("--reboot", dest="reboot", action="store_true",
                        help="send a reset when the backup finishes (default)")
    reboot.add_argument("--no-reboot", dest="reboot", action="store_false",
                        help="leave the tablet in EDL mode")
    p.set_defaults(func=cmd_backup, mode="critical", reboot=True)

    p = sub.add_parser("restore", parents=[common],
                       help="validate, confirm and write a backup to the tablet",
                       description="Validate the live GPT, show the plan, ask "
                                   "for confirmation, then write. Critical is "
                                   "the default; use --full to also restore "
                                   "system userspace partitions.")
    p.add_argument("--noninteractive", "--yes", dest="noninteractive",
                   action="store_true",
                   help="flash without the interactive 'yes' prompt "
                        "(--yes is accepted as an alias)")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--critical", dest="mode", action="store_const",
                       const="critical",
                       help="restore bootloader/firmware/calibration only "
                            "(default)")
    group.add_argument("--full", dest="mode", action="store_const",
                       const="full",
                       help="restore every entry except persist, userdata and "
                            "devinfo")
    p.add_argument("--dinfo", action="store_true",
                   help="also restore devinfo (excluded by default)")
    p.add_argument("--userdata", action="store_true",
                   help="also restore userdata (excluded by default)")
    p.add_argument("--persist", action="store_true",
                   help="also restore persist calibration data (excluded by "
                        "default)")
    p.add_argument("--with-gpt", action="store_true",
                   help="rewrite the primary and backup GPT first")
    p.add_argument("--only", default="",
                   help="comma separated partition labels (overrides mode)")
    p.add_argument("--verify", action="store_true",
                   help="read everything back and compare sha256")
    p.add_argument("--skip-source-check", action="store_true",
                   help="do not sha256 the source images before writing "
                        "(not recommended)")
    reboot = p.add_mutually_exclusive_group()
    reboot.add_argument("--reboot", dest="reboot", action="store_true",
                        help="reboot when the restore finishes (default)")
    reboot.add_argument("--no-reboot", dest="reboot", action="store_false",
                        help="leave the tablet in EDL mode")
    reboot.add_argument("--reset", dest="reboot", action="store_true",
                        help=argparse.SUPPRESS)
    p.add_argument("--force", action="store_true",
                   help="skip the chip serial and target validation checks")
    p.add_argument("--dry-run", action="store_true",
                   help="print the plan without connecting")
    p.set_defaults(func=cmd_restore, mode="critical", reboot=True)

    p = sub.add_parser("erase-userdata", parents=[common],
                       help="erase userdata (optionally metadata)",
                       description="Erase userdata on the tablet. Requires --yes.")
    p.add_argument("--yes", action="store_true", help="really erase")
    p.add_argument("--include-metadata", action="store_true",
                   help="also erase the metadata partition")
    p.add_argument("--reset", action="store_true",
                   help="send a firehose reset at the end")
    p.add_argument("--dry-run", action="store_true",
                   help="print the erase targets without connecting")
    p.set_defaults(func=cmd_erase_userdata)

    p = sub.add_parser("verify", parents=[common],
                       help="verify backup files offline (sha256)",
                       description="Verify every file listed in manifest.json.")
    p.add_argument("--only", default="", help="comma separated labels")
    p.add_argument("--quick", action="store_true", help="check sizes only")
    p.add_argument("--deep", action="store_true",
                   help="also check GPT CRCs and image signatures")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("info", parents=[common],
                       help="show what is in a backup",
                       description="Print manifest summary without touching the device.")
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("doctor", parents=[common],
                       help="check EDL, loader files and USB state",
                       description="Check the local setup without connecting to the tablet.")
    p.set_defaults(func=cmd_doctor)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 2
    try:
        return args.func(args)
    except KeyboardInterrupt:
        eprint("\ninterrupted")
        return 130
    except SystemExit:
        raise
    except Exception as err:  # pylint: disable=broad-except
        eprint("error: %s" % err)
        if getattr(args, "debug", False):
            import traceback
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
