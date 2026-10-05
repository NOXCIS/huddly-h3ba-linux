import idapro
idapro.open_database('binaries/huddlyipcam.sys', True)
import idaapi
idaapi.auto_wait()
import ida_bytes
import binascii
import struct

def guid_str(b):
    d1, d2, d3 = struct.unpack('<IHH', b[:8])
    return f'{d1:08x}-{d2:04x}-{d3:04x}-{b[8]:02x}{b[9]:02x}-{b[10:16].hex()}'

KNOWN = {
    '05589f80-c356-11ce-bf01-00aa0055595a': 'KSDATAFORMAT_SPECIFIER_VIDEOINFO',
    '73646976-0000-0010-8000-00aa00389b71': 'KSDATAFORMAT_TYPE_VIDEO',
    'e436eb78-524f-11ce-9f53-0020af0ba770': 'MEDIASUBTYPE? (MJPG assoc)',
    '47504a4d-0000-0010-8000-00aa00389b71': 'KSDATAFORMAT_SUBTYPE_MJPG',
    '3353554a-0000-0010-8000-00aa00389b71': 'KSDATAFORMAT_SUBTYPE_JPEG',
    '3032344d-0000-0010-8000-00aa00389b71': 'KSDATAFORMAT_SUBTYPE_M420',
    '59555832-0000-0010-8000-00aa00389b71': 'KSDATAFORMAT_SUBTYPE_YUY2',
    '3138564e-0000-0010-8000-00aa00389b71': 'KSDATAFORMAT_SUBTYPE_NV18?',
    '3233564e-0000-0010-8000-00aa00389b71': 'KSDATAFORMAT_SUBTYPE_NV12',
    '31435648-0000-0010-8000-00aa00389b71': 'KSDATAFORMAT_SUBTYPE_H264',
    '05589f81-c356-11ce-bf01-00aa0055595a': 'KSDATAFORMAT_SPECIFIER_VIDEOINFO2',
}

start = 0x140014500
end = 0x140015000
ea = start
while ea < end:
    b = ida_bytes.get_bytes(ea, 16)
    if b:
        g = guid_str(b)
        if g in KNOWN:
            print(f'{ea:#x}  GUID {g}  {KNOWN[g]}')
    ea += 4

print('---- raw dump 0x140014e00-0x140015000 ----')
for a in range(0x140014e00, 0x140015000, 16):
    chunk = ida_bytes.get_bytes(a, 16) or b''
    print(f'{a:#x}  {binascii.hexlify(chunk).decode()}  {chunk}')

idapro.close_database(False)
