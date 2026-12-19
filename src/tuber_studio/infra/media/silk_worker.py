"""One-shot native codec. A malformed frame cannot bring down the inbox process."""

import io
import sys

import pysilk


class BoundedOutput(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > int(sys.argv[2]):
            raise ValueError("audio too long")
        return super().write(data)


if __name__ == "__main__":
    source = io.BytesIO(sys.stdin.buffer.read())
    output = BoundedOutput()
    if sys.argv[1] == "encode":
        pysilk.encode(source, output, 24000, 24000, tencent=True)
    else:
        pysilk.decode(source, output, 24000)
    sys.stdout.buffer.write(output.getvalue())
