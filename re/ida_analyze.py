#!/usr/bin/env python3
"""Headless IDA analysis: dump imports, strings, functions, GUIDs and
Hex-Rays decompilation for one PE binary.

Usage: python ida_analyze.py <binary> <outdir> [name-pattern-regex]
"""
import sys
import os
import re

import idapro

import idautils
import idaapi
import ida_funcs
import ida_name
import ida_segment
import ida_bytes
import ida_nalt
import ida_hexrays


def dump_imports(out):
    with open(out, "w") as f:
        nimps = ida_nalt.get_import_module_qty()
        for i in range(nimps):
            mod = ida_nalt.get_import_module_name(i) or f"mod{i}"
            f.write(f"== {mod} ==\n")
            def cb(ea, name, ordinal):
                f.write(f"  {ea:#x}  {name or ordinal}\n")
                return True
            ida_nalt.enum_import_names(i, cb)


def dump_strings(out):
    with open(out, "w") as f:
        for s in idautils.Strings():
            try:
                f.write(f"{s.ea:#x}  {str(s)}\n")
            except Exception:
                continue


def dump_functions(out):
    funcs = []
    for fea in idautils.Functions():
        name = ida_funcs.get_func_name(fea)
        f = ida_funcs.get_func(fea)
        funcs.append((fea, name, f.end_ea - f.start_ea if f else 0))
    with open(out, "w") as f:
        for ea, name, size in sorted(funcs):
            f.write(f"{ea:#x}  size={size:<6}  {name}\n")
    return funcs


GUID_KNOWN = {
    "e5323777-f976-4f5b-9b55-b94699c46e44": "KSCATEGORY_VIDEO_CAMERA",
    "65e8773d-8f56-11d0-a3b9-00a0c9223196": "KSCATEGORY_CAPTURE",
    "65e8773e-8f56-11d0-a3b9-00a0c9223196": "KSCATEGORY_RENDER",
    "a799a800-a46d-11d0-a18c-00a02401dcd4": "KSCATEGORY_VIDEO",
    "86d29296-123e-4aa0-98d6-9ea5a1cae671": "KSCATEGORY_SENSOR_CAMERA",
    "05933956-23fa-4f99-942d-59e4f5f529f9": "?",
    "1391d0dc-6a9b-4a7d-8cc4-7bbd6a1e2f7f": "?",
}


def looks_like_guid(b):
    if len(b) != 16:
        return False
    d1 = int.from_bytes(b[0:4], "little")
    d2 = int.from_bytes(b[4:6], "little")
    d3 = int.from_bytes(b[6:8], "little")
    if d1 == 0 or d1 == 0xFFFFFFFF:
        return False
    if d2 == 0 and d3 == 0:
        return False
    return True


def dump_guids(out):
    """Scan all segments for 16-byte values that look like GUIDs."""
    seen = {}
    for seg_ea in idautils.Segments():
        seg = ida_segment.getseg(seg_ea)
        if seg is None:
            continue
        ea = seg.start_ea
        end = seg.end_ea
        while ea + 16 <= end:
            b = ida_bytes.get_bytes(ea, 16)
            if b and looks_like_guid(b):
                d1 = int.from_bytes(b[0:4], "little")
                d2 = int.from_bytes(b[4:6], "little")
                d3 = int.from_bytes(b[6:8], "little")
                g = f"{d1:08x}-{d2:04x}-{d3:04x}-{b[8]:02x}{b[9]:02x}-" \
                    f"{b[10]:02x}{b[11]:02x}{b[12]:02x}{b[13]:02x}{b[14]:02x}{b[15]:02x}"
                seen.setdefault(g, []).append(ea)
            ea += 4  # GUIDs are often 4-aligned; step small and dedupe
    with open(out, "w") as f:
        for g, addrs in sorted(seen.items(), key=lambda kv: -len(kv[1])):
            known = GUID_KNOWN.get(g, "")
            addrs_s = " ".join(f"{a:#x}" for a in addrs[:6])
            f.write(f"{g}  x{len(addrs)}  {known}  {addrs_s}\n")


def decompile_all(outdir, funcs, pattern=None, limit=400):
    try:
        if not ida_hexrays.init_hexrays_plugin():
            print("Hex-Rays not available", file=sys.stderr)
            return 0
    except AttributeError:
        pass
    rx = re.compile(pattern) if pattern else None
    done = 0
    os.makedirs(outdir, exist_ok=True)
    index = []
    for fea, name, size in sorted(funcs, key=lambda t: t[0]):
        if rx and not rx.search(name):
            continue
        if done >= limit:
            index.append(f"# limit reached, stopping at {done} functions")
            break
        try:
            cf = ida_hexrays.decompile(fea)
            if cf is None:
                continue
            text = str(cf)
            safe = re.sub(r"[^A-Za-z0-9_+.@-]", "_", name)[:120]
            fn = f"{fea:#x}_{safe}.c"
            with open(os.path.join(outdir, fn), "w") as f:
                f.write(text)
            index.append(f"{fea:#x}  {name}  -> {fn}")
            done += 1
        except ida_hexrays.DecompilationFailure:
            continue
        except Exception as e:
            index.append(f"{fea:#x}  {name}  -> ERROR {e}")
    with open(os.path.join(outdir, "_index.txt"), "w") as f:
        f.write("\n".join(index))
    return done


def main():
    binary = sys.argv[1]
    outdir = sys.argv[2]
    pattern = sys.argv[3] if len(sys.argv) > 3 else None
    os.makedirs(outdir, exist_ok=True)

    print(f"[*] opening {binary}")
    idapro.open_database(binary, True)
    idaapi.auto_wait()

    base = os.path.join(outdir, os.path.basename(binary).rsplit(".", 1)[0])
    print("[*] dumping imports/strings/functions/guids")
    dump_imports(base + ".imports.txt")
    dump_strings(base + ".strings.txt")
    funcs = dump_functions(base + ".functions.txt")
    dump_guids(base + ".guids.txt")
    print(f"[+] {len(funcs)} functions")

    print("[*] decompiling")
    n = decompile_all(outdir + "/decomp", funcs, pattern)
    print(f"[+] decompiled {n} functions")

    idapro.close_database(False)
    print("[*] done")


if __name__ == "__main__":
    main()
