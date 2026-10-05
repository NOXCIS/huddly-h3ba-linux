import idapro
idapro.open_database('binaries/huddlyipcam.sys', True)
import idaapi
idaapi.auto_wait()
import ida_bytes
import struct

def u32s(ea, n):
    b = ida_bytes.get_bytes(ea, n * 4) or b''
    return list(struct.unpack(f'<{n}I', b))

def guids(ea, n):
    out = []
    for i in range(n):
        b = ida_bytes.get_bytes(ea + i * 16, 16) or b''
        d1, d2, d3 = struct.unpack('<IHH', b[:8])
        out.append(f'{d1:08x}-{d2:04x}-{d3:04x}-{b[8]:02x}{b[9]:02x}-{b[10:16].hex()}')
    return out

for name, base in [('rangeA', 0x140014660), ('rangeB', 0x140014780)]:
    print(f'==== {name} @ {base:#x} ====')
    hdr = u32s(base, 4)
    print(f'  FormatSize={hdr[0]} Flags={hdr[1]:#x} SampleSize={hdr[2]} Reserved={hdr[3]}')
    for i, g in enumerate(guids(base + 16, 3)):
        print(f'  GUID[{i}] {g}')
    # KS_DATARANGE_VIDEO follows (72-byte KSDATAFORMAT = 8+48? actually 8+16*3=56 ->0x38)
    v = base + 0x38
    rc = u32s(v, 8)
    print(f'  rcSource=({rc[0]},{rc[1]},{rc[2]},{rc[3]}) rcTarget=({rc[4]},{rc[5]},{rc[6]},{rc[7]})')
    avg_lo, avg_hi, bmisize, w, h = struct.unpack('<IIIII', ida_bytes.get_bytes(v + 32, 20) or b'')
    print(f'  AvgTimePerFrame={avg_lo + (avg_hi << 32)} ({avg_lo / 1e7:.2f}s = {1e7 / avg_lo if avg_lo else 0:.2f} fps)')
    print(f'  bmiHeader: biSize={bmisize} biWidth={w} biHeight={h}')
    comp = struct.unpack('<I', ida_bytes.get_bytes(v + 52, 4) or b'')[0]
    print(f'  biCompression={comp:#010x} {struct.pack("<I", comp)}')

idapro.close_database(False)
