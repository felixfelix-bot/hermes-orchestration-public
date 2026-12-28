#!/usr/bin/env python3
"""Run a shell script on the MT6000 UART console, deterministically.

Replaces the screen-based runner: screen's log/hardcopy ordering raced the
output, which made captured results unreliable. This opens the tty directly,
logs in, uploads the payload base64-encoded in small chunks, and reads until an
end marker appears.

Serialized with flock so multiple agent contexts cannot drive the console at
the same time.

Usage (on the host that owns the adapter, currently node-f):
    mt6000_serial_run.py /path/to/script.sh
    printf 'uci show network\\n' | mt6000_serial_run.py -

Env:
    MT6000_SERIAL_DEV      default /dev/ttyUSB0
    MT6000_SERIAL_BAUD     default 115200
    MT6000_SERIAL_LOCK     default /run/lock/hermes-mt6000-serial.lock
    MT6000_SERIAL_TIMEOUT  default 120 (seconds)
    MT6000_CONSOLE_USER    default root
"""

from __future__ import annotations

import base64
import fcntl
import os
import re
import sys
import termios
import time

DEV = os.environ.get("MT6000_SERIAL_DEV", "/dev/ttyUSB0")
BAUD = int(os.environ.get("MT6000_SERIAL_BAUD", "115200"))
LOCK = os.environ.get("MT6000_SERIAL_LOCK", "/run/lock/hermes-mt6000-serial.lock")
TIMEOUT = float(os.environ.get("MT6000_SERIAL_TIMEOUT", "120"))
CONSOLE_USER = os.environ.get("MT6000_CONSOLE_USER", "root")

BEGIN = "__SERIAL_BEGIN__"
END = "__SERIAL_DONE__"

_baud = getattr(termios, f"B{BAUD}", None)
if _baud is None:
    sys.exit(f"ERROR: unsupported baud rate {BAUD}")


def read_payload(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


class Console:
    def __init__(self, dev: str) -> None:
        self.fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        attrs = termios.tcgetattr(self.fd)
        attrs[0] = 0  # iflag: raw, no CR/NL translation
        attrs[1] = 0  # oflag
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        attrs[3] = 0  # lflag: no echo, no canonical mode
        attrs[4] = _baud
        attrs[5] = _baud
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        termios.tcflush(self.fd, termios.TCIOFLUSH)
        self.buf = ""

    def write(self, data: str) -> None:
        os.write(self.fd, data.encode())

    def drain(self, idle: float = 0.4, max_time: float = 2.0) -> str:
        """Read until the line has been idle for `idle` seconds."""
        start = time.time()
        last = start
        chunk = ""
        while True:
            try:
                data = os.read(self.fd, 4096)
            except BlockingIOError:
                data = b""
            now = time.time()
            if data:
                text = data.decode("utf-8", "replace")
                chunk += text
                self.buf += text
                last = now
            elif now - last >= idle or now - start >= max_time:
                break
            else:
                time.sleep(0.05)
        return chunk

    def wait_for(self, needle: str, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if needle in self.buf:
                return True
            self.drain(idle=0.2, max_time=0.5)
        return needle in self.buf

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass


def main() -> int:
    if len(sys.argv) > 2:
        sys.exit("usage: mt6000_serial_run.py <script|->")
    src = sys.argv[1] if len(sys.argv) > 1 else "-"
    payload = read_payload(src)
    if not payload.strip():
        sys.exit("ERROR: empty command script")

    lock_fd = os.open(LOCK, os.O_WRONLY | os.O_CREAT, 0o664)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(f"ERROR: MT6000 serial mutex is held ({LOCK})")

    con = Console(DEV)
    try:
        # Wake the console and log in (empty root password on a fresh OMR image).
        con.write("\n")
        con.drain(idle=0.6, max_time=2.0)
        if "login:" in con.buf or "Password:" in con.buf:
            con.write(f"{CONSOLE_USER}\n")
            con.drain(idle=0.6, max_time=2.0)
        con.write("\n")
        con.drain(idle=0.6, max_time=2.0)

        b64 = base64.b64encode(payload.encode()).decode()
        con.write(": > /tmp/run.b64\n")
        con.drain(idle=0.2, max_time=1.0)
        for i in range(0, len(b64), 96):
            con.write(f"echo -n {b64[i:i + 96]} >> /tmp/run.b64\n")
            con.drain(idle=0.1, max_time=0.5)
        con.write("base64 -d /tmp/run.b64 > /tmp/run.sh\n")
        con.drain(idle=0.2, max_time=1.0)

        # Markers are quoted so the tty echo of the command itself never
        # contains the literal marker string.
        con.buf = ""
        con.write(
            "sh /tmp/run.sh > /tmp/run.out 2>&1; rc=$?; "
            "echo __SERIAL'_'BEGIN__; cat /tmp/run.out; "
            "echo __SERIAL_RC__=$rc; "
            "echo __SERIAL'_'DONE__\n"
        )

        if not con.wait_for(END, TIMEOUT):
            print(f"ERROR: timed out after {TIMEOUT}s waiting for the console", file=sys.stderr)
            print("--- last console output ---", file=sys.stderr)
            print(con.buf[-4000:], file=sys.stderr)
            return 124

        text = con.buf
        start = text.find(BEGIN)
        end = text.find(END, start + 1)
        if start < 0 or end < 0:
            print("ERROR: markers not found in console output", file=sys.stderr)
            print(text[-4000:], file=sys.stderr)
            return 65
        out = text[start + len(BEGIN):end]
        rc = 0
        match = re.search(r"__SERIAL_RC__=(\d+)", out)
        if match:
            rc = int(match.group(1))
            out = out[:match.start()]
        sys.stdout.write(out.lstrip("\r\n").replace("\r", ""))
        return rc
    finally:
        con.close()
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
