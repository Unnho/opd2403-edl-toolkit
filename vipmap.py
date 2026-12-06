#!/usr/bin/env python3
# Authors: Ahaan (Unnho), OpenCode
"""Map OPPO/OnePlus VIP digest entries to (lun, start, sectors) access labels.

The signed digest table (Digest.elf) is the access list a VIP-protected
firehose target enforces.  It contains one group per physical LUN followed by a
group for the logical partitions inside ``super``.  Each entry carries the
permission flags (w, r, e, c, s) and the sector range the target authorises for
that label:

* a partition that is not listed, or listed with ``r:0``, cannot be read;
* one listed with ``w:0`` cannot be written.

The leaked generic SM8650 table matches OPD2403 on LUN0-LUN4 exactly, but its
LUN5 layout is from another model (OnePlus 12).  There the Pad 2 reserves are
still covered by *other* readable entries of the same LUN, so we can read them
by passing the covering label instead of the partition's own name.
"""
import struct

MAGIC = 0x7CEF0312
HEADER_OFFSET = 0xE8


def parse(path):
    """Return the digest as a list of per-group entry lists."""
    with open(path, "rb") as f:
        data = f.read()
    magic, _ver, entries_off, num, _tblsize, entsize = struct.unpack_from(
        "<IIIIII", data, HEADER_OFFSET)
    if magic != MAGIC:
        raise ValueError("not an SVIP digest table: magic %#x" % magic)
    base = HEADER_OFFSET + entries_off
    rows = []
    for i in range(num):
        off = base + i * entsize
        name = data[off:off + 32].split(b"\0")[0].decode("utf-8", "replace")
        w, r, e, c, s = struct.unpack_from("<IIIII", data, off + 64)
        start, sectors = struct.unpack_from("<QQ", data, off + 84)
        rows.append({"name": name, "w": w, "r": r, "e": e, "c": c, "s": s,
                     "start": start, "sectors": sectors})
    groups, cur = [], []
    for row in rows:
        if row["name"] == "PrimaryGPT" and cur:
            groups.append(cur)
            cur = []
        cur.append(row)
    groups.append(cur)
    return groups


class VipMap:
    def __init__(self, path):
        self.groups = parse(path)
        # groups 0..5 are LUN0..LUN5, group 6 is the logical super set
        self.luns = {i: g for i, g in enumerate(self.groups[:6])}

    def entries(self, lun):
        return self.luns.get(lun, [])

    def covering(self, lun, start, sectors, need="r"):
        """Entries whose authorised range fully covers [start, start+sectors)."""
        end = start + sectors
        out = []
        for e in self.entries(lun):
            if e["sectors"] == 0 or not e[need]:
                continue
            if e["start"] <= start and end <= e["start"] + e["sectors"]:
                out.append(e)
        out.sort(key=lambda e: e["sectors"])
        return out

    def chunks(self, lun, start, sectors, need="r"):
        """Split [start, start+sectors) into (offset, length, label) chunks.

        Returns None if some part of the range is not covered by an entry with
        the required permission.  Entries may overlap, so always take the one
        that reaches furthest from the current position.
        """
        end = start + sectors
        pos = start
        out = []
        entries = [e for e in self.entries(lun) if e["sectors"] and e[need]]
        while pos < end:
            best = None
            best_end = pos
            for e in entries:
                e_end = e["start"] + e["sectors"]
                if e["start"] <= pos < e_end and e_end > best_end:
                    best, best_end = e, e_end
            if best is None:
                return None
            take = min(end, best_end) - pos
            out.append((pos - start, take, best["name"]))
            pos += take
        return out
