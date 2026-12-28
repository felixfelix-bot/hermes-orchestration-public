#!/usr/bin/env python3
"""Run commands on a marginal serial console with retries.

Some boards (notably the GL-E750 with a USB-C dock) have a console whose
host->device path drops characters. This runner types each command slowly,
resets the line with Ctrl-C, and retries until the output looks like a shell
response. It is deliberately forgiving: the goal is to get a command executed,
not to parse the console.

Usage:
    serial_typing_run.py /dev/ttyE750 < commands.txt
    printf 'ip a\n' | serial_typing_run.py /dev/ttyE750

Env:
    SERIAL_BAUD       default 115200
    SERIAL_DELAY      seconds per character, default 0.35
    SERIAL_ATTEMPTS   default 10
    SERIAL_READ       seconds to read after CR, default 2.5
"""
from __future__ import annotations

import os
import sys
import termios
import time

DEV = sys.argv[1] if len(sys.argv) > 1 else "/dev/ttyE750"
BAUD = getattr(termios, f"B{os.environ.get('SERIAL_BAUD', '115200')}")
DELAY = float(os.environ.get("SERIAL_DELAY", "0.35"))
ATTEMPTS = int(os.environ.get("SERIAL_ATTEMPTS", "10"))
READ = float(os.environ.get("SERIAL_READ", "2.5"))


def open_console(dev: str) -> int:
    fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0
    attrs[4] = BAUD
    attrs[5] = BAUD
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIOFLUSH)
    return fd


def drain(fd: int, seconds: float) -> str:
    buf = b""
    end = time.time() + seconds
    while time.time() < end:
        try:
            data = os.read(fd, 4096)
            if data:
                buf += data
                end = time.time() + 0.5
        except BlockingIOError:
            time.sleep(0.03)
    return buf.decode("utf-8", "replace").replace("\r", "")


def reset(fd: int) -> None:
    for _ in range(2):
        os.write(fd, b"\x03")
        time.sleep(0.2)
    os.write(fd, b"\r")
    time.sleep(0.6)
    drain(fd, 0.6)


def type_line(fd: int, line: str) -> None:
    os.write(fd, b"\x15")  # kill line
    time.sleep(0.2)
    for ch in line:
        os.write(fd, ch.encode())
        time.sleep(DELAY)
    time.sleep(0.4)
    os.write(fd, b"\r")
    time.sleep(0.5)


def run(fd: int, cmd: str) -> str:
    out = ""
    for attempt in range(1, ATTEMPTS + 1):
        reset(fd)
        type_line(fd, cmd)
        out = drain(fd, READ)
        if out.strip() and any(p in out for p in ("#", "$", ">", "\n")):
            return out
        if attempt % 3 == 0:
            print(f"[{cmd!r}: attempt {attempt}/{ATTEMPTS}]", file=sys.stderr)
    return out


def main() -> int:
    commands = [line.rstrip("\n") for line in sys.stdin if line.strip()]
    if not commands:
        print("no commands on stdin", file=sys.stderr)
        return 64
    fd = open_console(DEV)
    try:
        for cmd in commands:
            print(f"### {cmd}")
            print(run(fd, cmd).strip())
            print()
    finally:
        os.close(fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
