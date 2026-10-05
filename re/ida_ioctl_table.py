import idapro
idapro.open_database('binaries/huddlyipcam.sys', True)
import idaapi
idaapi.auto_wait()
import ida_bytes, ida_name


def ctl_code(c):
    dev = c >> 16
    acc = (c >> 14) & 3
    fn = (c >> 2) & 0xFFF
    meth = c & 3
    methods = ['METHOD_BUFFERED', 'METHOD_IN_DIRECT', 'METHOD_OUT_DIRECT', 'METHOD_NEITHER']
    access = {1: 'FILE_READ_ACCESS', 2: 'FILE_WRITE_ACCESS', 3: 'FILE_ANY_ACCESS'}.get(acc, hex(acc))
    return f'DEV={dev:#x} {access} FUNC={fn:#05x} {methods[meth]}'


base = 0x140014970
count = 0
for i in range(0x90):
    ea = base + i * 24
    raw = ida_bytes.get_bytes(ea, 24)
    if not raw:
        print(f'[{i:3}] <no bytes>')
        continue
    code = int.from_bytes(raw[0:4], 'little')
    handler = int.from_bytes(raw[16:24], 'little')
    if code == 0 and handler == 0:
        continue
    nm = ida_name.get_name(handler) or ''
    print(f'[{i:3}] code={code:#010x}  {ctl_code(code):48s} handler={handler:#x} {nm}')
    count += 1
print(f'total non-empty: {count}')
idapro.close_database(False)
