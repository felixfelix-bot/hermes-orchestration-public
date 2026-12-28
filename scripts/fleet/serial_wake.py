#!/usr/bin/env python3
"""Wake a serial console and wait for a prompt.

A serial console emits nothing until it receives a character, which makes a
healthy device look "absent". This sends CR, then (optionally) a command, and
prints what came back. Read-only unless a command is supplied.

Usage:
    serial_wake.py /dev/ttyE750
    serial_wake.py /dev/ttyE750 'id'
"""
from __future__ import annotations

import os
import sys
import termios
import time


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        return 64
    dev = sys.argv[1]
    cmd = sys.argv[2] if len(sys.argv) > 2 else ""
    fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0
    attrs[4] = termios.B115200
    attrs[5] = termios.B115200
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIOFLUSH)

    def drain(seconds: float) -> str:
        buf = b""
        end = time.time() + seconds
        while time.time() < end:
            try:
                data = os.read(fd, 4096)
                if data:
                    buf += data
                    end = time.time() + 0.6
            except BlockingIOError:
                time.sleep(0.05)
        return buf.decode("utf-8", "replace").replace("\r", "")

    os.write(fd, b"\r")
    out = drain(1.5)
    if cmd:
        for ch in cmd:
            os.write(fd, ch.encode())
            time.sleep(0.05)
        os.write(fd, b"\r")
        out += drain(2.0)
    os.close(fd)
    sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
