"""The SerialPort interface the vendored PN532 code expects (open, close,
write, read, read_exact, flush_input), on pyserial."""

import time

import serial


class SerialError(IOError):
    pass


class SerialPort(object):
    def __init__(self, path, baud=115200):
        self.path = path
        self.baud = baud
        self.port = None

    def open(self):
        port = serial.Serial()
        port.port = self.path
        port.baudrate = self.baud
        port.timeout = 0
        port.write_timeout = 1.0
        # Keep DTR/RTS low: some PN532 boards wire them to reset or power.
        # Set before open so the lines never pulse.
        port.dtr = False
        port.rts = False
        try:
            # exclusive: a second Link (or a terminal) cannot interleave.
            port.exclusive = True
        except (AttributeError, ValueError):
            pass  # not supported on Windows, where ports are exclusive anyway
        try:
            port.open()
            port.reset_input_buffer()
            port.reset_output_buffer()
        except (serial.SerialException, OSError, ValueError) as exc:
            try:
                port.close()
            except Exception:
                pass
            raise SerialError("%s: %s" % (self.path, exc))
        self.port = port

    def close(self):
        if self.port is not None:
            try:
                self.port.close()
            except Exception:
                pass
            self.port = None

    def _check(self):
        if self.port is None:
            raise SerialError("%s: not open" % self.path)

    def write(self, data, timeout=1.0):
        self._check()
        self.port.write_timeout = max(0.05, timeout)
        try:
            self.port.write(bytes(data))
            self.port.flush()
        except serial.SerialTimeoutException:
            raise SerialError("%s: write timed out" % self.path)
        except (serial.SerialException, OSError) as exc:
            raise SerialError("%s: %s" % (self.path, exc))

    def read(self, size, timeout):
        """Up to size bytes, waiting at most timeout for the first ones."""
        self._check()
        deadline = time.monotonic() + max(0.0, timeout)
        try:
            while True:
                waiting = self.port.in_waiting
                if waiting:
                    return self.port.read(min(size, waiting))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return b""
                # Short sleeps: pyserial has no select() on Windows.
                time.sleep(min(0.002, remaining))
        except (serial.SerialException, OSError) as exc:
            raise SerialError("%s: %s" % (self.path, exc))

    def read_exact(self, size, timeout):
        deadline = time.monotonic() + timeout
        buf = bytearray()
        while len(buf) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            buf += self.read(size - len(buf), remaining)
        return bytes(buf)

    def flush_input(self):
        self._check()
        try:
            self.port.reset_input_buffer()
        except (serial.SerialException, OSError) as exc:
            raise SerialError("%s: %s" % (self.path, exc))
