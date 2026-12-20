"""make_port for the vendored PN532 code: every port is a pyserial port
(lanetag-klipper's usb:<port> paths drive USB chips through usbfs, which
only Linux has; Link leaves that to the OS drivers)."""

from .serial_port import SerialPort


def make_port(path, baud=115200):
    return SerialPort(path, baud)
