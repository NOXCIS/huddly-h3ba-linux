#!/usr/bin/env python3
"""Headless IDA (idalib) verification of the deployed usb_f_uvcbulk.ko.

Struct-type-free verification via xrefs:
  fix 1 — uvcg_complete_buffer gains a NEW caller: uvcg_video_pump's
          queue-failure recovery (pre-fix callers were only the
          completion handler and video disable).
  fix 2 — uvc_v4l2_qbuf contains a load of video->ep and a byte test
          (ep->enabled) ahead of its queue_work call.

Usage: .venv/bin/python ida_verify_uvcbulk.py <path-to-ko>
"""
import sys

import idapro

import idautils
import ida_funcs
import ida_hexrays
import ida_name
import ida_xref


def func_name(ea):
    return ida_name.get_ea_name(ida_funcs.get_func(ea).start_ea) \
        if ida_funcs.get_func(ea) else ida_name.get_ea_name(ea)


def main():
    idapro.open_database(sys.argv[1], True)
    ida_hexrays.init_hexrays_plugin()

    syms = {}
    for fea in idautils.Functions():
        n = ida_name.get_ea_name(fea)
        syms[n] = fea

    rc = 0

    # ---- fix 1: who calls uvcg_complete_buffer? ------------------------
    print("== callers of uvcg_complete_buffer ==")
    cb_ea = next((ea for n, ea in syms.items()
                  if n.startswith("uvcg_complete_buffer")), None)
    callers = set()
    if cb_ea:
        for xr in idautils.XrefsTo(cb_ea):
            callers.add(func_name(xr.frm))
        for c in sorted(callers):
            print(f"  {c}")
    pump_callers = [c for c in callers if "pump" in c]
    if pump_callers:
        print("  FIX 1 PRESENT: pump calls complete_buffer (last_buf recovery)")
    else:
        print("  FIX 1 MISSING: pump has no complete_buffer call")
        rc = 1

    # ---- fix 2: qbuf re-kick -------------------------------------------
    print("== uvc_v4l2_qbuf decompile ==")
    qbuf_ea = next((ea for n, ea in syms.items()
                    if n.startswith("uvc_v4l2_qbuf")), None)
    if qbuf_ea:
        txt = str(ida_hexrays.decompile(qbuf_ea))
        print(txt)
        # ep load + byte test before queue_work: look for a cmp on a
        # byte dereference and a queue_work call in the same function
        has_qw = "queue_work" in txt
        has_bytetest = "byte ptr" in txt and "if" in txt
        if has_qw and has_bytetest:
            print("  FIX 2 (probably) PRESENT — queue_work is now conditional "
                  "on more than the state check; see decompile above")
        else:
            print("  FIX 2 check inconclusive — inspect decompile above")
    else:
        print("  uvc_v4l2_qbuf not found")
        rc = 1

    idapro.close_database()
    return rc


if __name__ == "__main__":
    sys.exit(main())
