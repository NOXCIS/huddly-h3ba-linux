import idapro
idapro.open_database('binaries/huddlyipcam.sys', True)
import idaapi
idaapi.auto_wait()
import ida_bytes
import struct

start, end = 0x140014600, 0x140014880
for a in range(start, end, 16):
    b = ida_bytes.get_bytes(a, 16) or b''
    vals = struct.unpack('<4I', b)
    txt = ''.join(chr(c) if 32 <= c < 127 else '.' for c in b)
    print(f'{a:#x}  ' + ' '.join(f'{v:8x}' for v in vals) + '  ' + txt)

idapro.close_database(False)
