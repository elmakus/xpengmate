"""Corrupt only compressed member data; keep a parseable ZIP directory."""
import io
import struct
import zipfile


def corrupt_member(data, codec):
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(output, "w", codec) as target:
        for name in source.namelist():
            target.writestr(name, source.read(name))
    damaged = bytearray(output.getvalue())
    start = 30 + sum(struct.unpack_from("<HH", damaged, 26))
    if codec == zipfile.ZIP_DEFLATED:
        damaged[start] = 7  # final block, reserved DEFLATE block type
    elif codec == zipfile.ZIP_LZMA:
        damaged[start + 9:start + 14] = b"\xff" * 5  # corrupt range decoder after LZMA properties
    else:
        raise ValueError("unsupported fixture codec")
    return damaged
