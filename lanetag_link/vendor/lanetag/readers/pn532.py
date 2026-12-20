"""NXP PN532 over HSU (UART), usually on a board with a USB-serial bridge
(CH340, CP2102, PL2303, FTDI) or wired to one. ISO 14443A only: NTAG /
Ultralight, MIFARE Classic and ISO-DEP (Type 4). The PN532 cannot read
ISO 15693 (OpenPrintTag) tags; use a PN5180 or an ACR1552U for those.

PN532 boards must be switched to HSU/UART mode (both DIP switches off on
the common red and blue boards)."""

import json
import logging
import time

from ..tag import TECH_ISO14443A
from ..transport.serial_port import SerialError
from ..transport.usb_serial import make_port
from .base import CardSession, Reader, ReaderError

LOGGER = logging.getLogger("lanetag_klipper")

_PREAMBLE = b"\x00\x00\xff"
_ACK = b"\x00\x00\xff\x00\xff\x00"
# Long enough of a 0x55 run to wake a PN532 from power-down in HSU mode.
_WAKEUP = b"\x55\x55" + b"\x00" * 14

CMD_GET_FIRMWARE_VERSION = 0x02
CMD_SAM_CONFIGURATION = 0x14
CMD_RF_CONFIGURATION = 0x32
CMD_IN_DATA_EXCHANGE = 0x40
CMD_IN_COMMUNICATE_THRU = 0x42
CMD_IN_LIST_PASSIVE_TARGET = 0x4A
CMD_IN_RELEASE = 0x52

# LaneTag Bridge (lanetag-bridge) commands: a real PN532 answers them with a
# syntax error. The bridge's docs/protocol.md describes them.
CMD_BRIDGE_INFO = 0xF0
CMD_GET_CONFIG = 0xF6
CMD_SET_CONFIG = 0xF8
CMD_SCALE_STATUS = 0xFC
CMD_SCALE_CONTROL = 0xFE
BRIDGE_MAGIC = b"RFIDNFC2USB"
# BridgeInfo flags (protocol 2 and later): a scale is set up on the bridge;
# the firmware reads Bluetooth scales.
BRIDGE_HAS_SCALE = 0x02
BRIDGE_BLUETOOTH = 0x04

MIFARE_READ = 0x30
NTAG_WRITE = 0xA2
MIFARE_AUTH_A = 0x60
MIFARE_AUTH_B = 0x61

# Polls in a row that must miss a card before it counts as removed; one
# missed poll is often just the card at the edge of the field.
REMOVAL_MISSES = 2


class Pn532Error(IOError):
    """The PN532 answered wrongly or not at all (often: no card in range)."""


class Pn532LinkError(ReaderError):
    """The serial link failed (adapter unplugged); the reader is reopened."""


# Failed commands in a row after which the PN532 is reopened.
MAX_FAILURES = 5


class Pn532(object):
    """PN532 command layer on a serial port."""

    def __init__(self, port):
        self.port = port
        # Bytes received but not consumed yet: the ACK and the response
        # often arrive in the same read.
        self._rx = bytearray()

    def wake(self):
        """Wake the PN532 into normal mode (no SAM). After power-up it is in
        LowVbat mode and accepts only SAMConfiguration, sent right behind
        the 0x55 wakeup run (as libnfc does); other commands go unanswered."""
        self.command(CMD_SAM_CONFIGURATION, b"\x01\x14\x01", timeout=0.5, wake=True)

    def command(self, cmd, params=b"", timeout=1.0, wake=False):
        """Send a command and return the response data after the response
        code, or raise Pn532Error. wake sends the wakeup run in front."""
        body = bytes([0xD4, cmd]) + bytes(params)
        length = len(body)
        frame = (_PREAMBLE + bytes([length, (-length) & 0xFF]) + body
                 + bytes([(-sum(body)) & 0xFF, 0x00]))
        if wake:
            frame = _WAKEUP + frame
        self.port.flush_input()
        del self._rx[:]
        try:
            self.port.write(frame)
            ack = self._read_frame(min(timeout, 0.5))
            if ack != "ack":
                raise Pn532Error("PN532 did not acknowledge command 0x%02X" % cmd)
            response = self._read_frame(timeout)
        except SerialError as exc:
            raise Pn532LinkError(str(exc))
        if response in (None, "ack"):
            raise Pn532Error("PN532 did not answer command 0x%02X" % cmd)
        if len(response) < 2 or response[0] != 0xD5 or response[1] != cmd + 1:
            raise Pn532Error("PN532 sent an unexpected response to 0x%02X" % cmd)
        return response[2:]

    def _read_frame(self, timeout):
        """'ack', the frame body (TFI onwards), or None on timeout."""
        deadline = time.monotonic() + timeout
        buf = self._rx
        while True:
            start = buf.find(_PREAMBLE)
            if start >= 0 and len(buf) >= start + 5:
                length, lcs = buf[start + 3], buf[start + 4]
                if length == 0 and lcs == 0xFF:
                    del buf[:start + 6]
                    return "ack"
                if (length + lcs) & 0xFF != 0:
                    del buf[:start + 1]   # not a frame start; resync
                    continue
                end = start + 5 + length + 2
                if len(buf) >= end:
                    body = bytes(buf[start + 5:start + 5 + length])
                    checksum = buf[start + 5 + length]
                    del buf[:end]
                    if (sum(body) + checksum) & 0xFF != 0:
                        raise Pn532Error("PN532 frame checksum error")
                    if body == b"\x7f":
                        raise Pn532Error("PN532 reported a syntax error")
                    return body
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            buf += self.port.read(64, remaining)


class Pn532Session(CardSession):
    def __init__(self, reader, target):
        self.reader = reader
        self.tech = TECH_ISO14443A
        self.uid = target["uid"]
        self.atqa = target["atqa"]
        self.sak = target["sak"]

    def _exchange(self, data, timeout=1.0):
        try:
            resp = self.reader.chip.command(CMD_IN_DATA_EXCHANGE, b"\x01" + data, timeout)
        except Pn532Error:
            return None
        if not resp or resp[0] & 0x3F:
            return None
        return resp[1:]

    def type2_read(self, page):
        data = self._exchange(bytes([MIFARE_READ, page]))
        return data if data is not None and len(data) >= 16 else None

    def type2_write(self, page, data):
        return self._exchange(bytes([NTAG_WRITE, page]) + bytes(data[:4])) is not None

    def mifare_auth(self, block, key, key_b=False):
        cmd = MIFARE_AUTH_B if key_b else MIFARE_AUTH_A
        return self._exchange(bytes([cmd, block]) + key + self.uid[-4:]) is not None

    def mifare_read(self, block):
        return self.type2_read(block)

    def reselect(self):
        target = self.reader.list_target()
        return target is not None and target["uid"] == self.uid

    def apdu(self, command):
        return self._exchange(command, timeout=2.0)


class Pn532Reader(Reader):
    chip_type = "pn532"

    def __init__(self, path, baud=115200, keysets_for_uid=None):
        Reader.__init__(self, keysets_for_uid)
        self.path = path
        self.baud = baud
        self.port = None
        self.chip = None
        self.firmware = None
        self.name = "PN532 on %s" % path
        self._present = None
        self._misses = 0
        self._failures = 0
        # A LaneTag Bridge: its BridgeInfo fields, None for a plain PN532.
        self.bridge = None

    def open(self):
        self.port = make_port(self.path, self.baud)
        try:
            self.port.open()
            self.chip = Pn532(self.port)
            self.chip.wake()
            fw = self.chip.command(CMD_GET_FIRMWARE_VERSION, timeout=0.5)
            if len(fw) < 4 or fw[0] != 0x32:
                raise Pn532Error("%s: not a PN532 (IC 0x%02X)" % (self.path, fw[0] if fw else 0))
            self.firmware = "%d.%d" % (fw[1], fw[2])
            # Few passive activation retries, so a poll without a card
            # returns in tens of milliseconds instead of blocking.
            self.chip.command(CMD_RF_CONFIGURATION, b"\x05\xff\x01\x02")
        except (SerialError, Pn532Error) as exc:
            self.close()
            raise Pn532LinkError(str(exc))
        self.name = "PN532 v%s on %s" % (self.firmware, self.path)
        self.bridge = self._bridge_info()
        if self.bridge is not None:
            self.name = "LaneTag Bridge %s (%s) on %s" % (
                self.bridge.get("firmware", "?"), self.bridge.get("reader") or "no reader chip", self.path)

    def _bridge_info(self):
        """The LaneTag Bridge's BridgeInfo as a dict ("protocol", "flags",
        "firmware", "board", "reader", "scale", ...), or None for a PN532."""
        try:
            data = self.chip.command(CMD_BRIDGE_INFO, timeout=0.3)
        except Pn532Error:
            return None
        if not data.startswith(BRIDGE_MAGIC) or len(data) < len(BRIDGE_MAGIC) + 3:
            return None
        rest = data[len(BRIDGE_MAGIC):]
        info = {}
        for item in rest[3:].decode("ascii", "replace").split(";"):
            if "=" in item:
                key, value = item.split("=", 1)
                info[key] = value
        info["protocol"] = bytearray(rest)[0]
        info["flags"] = bytearray(rest)[2]
        return info

    def has_scale(self):
        """The bridge has a scale set up (an HX711 or a Bluetooth scale)."""
        return bool(self.bridge and self.bridge.get("protocol", 0) >= 2
                    and self.bridge.get("flags", 0) & BRIDGE_HAS_SCALE)

    def scale_status(self):
        """The bridge's scale: {"state", "grams", "settled", "moves", ...}
        (lanetag-bridge docs/protocol.md, FC), or None without a scale."""
        if not self.has_scale():
            return None
        try:
            return json.loads(self.chip.command(CMD_SCALE_STATUS, timeout=0.5).decode("utf-8"))
        except Pn532Error as exc:
            LOGGER.debug("lanetag_klipper: scale status: %s", exc)
            return None
        except ValueError:
            return None

    def scale_capable(self):
        """A bridge whose firmware has the scale (protocol 2 and later)."""
        return bool(self.bridge and self.bridge.get("protocol", 0) >= 2)

    def bridge_settings(self):
        """The bridge's settings (reader and scale halves of F6), or None."""
        if not self.bridge:
            return None
        try:
            settings = json.loads(self.chip.command(CMD_GET_CONFIG, timeout=0.5).decode("utf-8"))
            if self.scale_capable():
                settings.update(json.loads(
                    self.chip.command(CMD_GET_CONFIG, b"\x01", timeout=0.5).decode("utf-8")))
            return settings
        except (Pn532Error, ValueError) as exc:
            LOGGER.debug("lanetag_klipper: bridge settings: %s", exc)
            return None

    def set_bridge_settings(self, changes):
        """Change the bridge's settings (F8). Returns "" (the bridge then
        restarts, and the reader is opened again) or the bridge's reason."""
        if not self.bridge:
            return "the reader is not a LaneTag Bridge"
        body = json.dumps(changes, separators=(",", ":")).encode("utf-8")
        if len(body) > 250:
            return "too many settings at once"
        try:
            resp = self.chip.command(CMD_SET_CONFIG, body, timeout=1.0)
        except Pn532Error as exc:
            return str(exc)
        if not resp:
            return "no answer from the bridge"
        return "" if bytearray(resp)[0] == 0 else resp[1:].decode("utf-8", "replace")

    def scale_nearby(self):
        """The Bluetooth scales the bridge saw lately: [{name, address, rssi,
        why}], [] when none or not a Bluetooth scale."""
        if not self.has_scale():
            return []
        try:
            found = json.loads(self.chip.command(CMD_SCALE_STATUS, b"\x01", timeout=0.5).decode("utf-8"))
        except (Pn532Error, ValueError):
            return []
        return found if isinstance(found, list) else []

    def scale_command(self, command):
        """Tare ({"tare": True}) or calibrate ({"calibrate": grams}) the
        bridge's scale. Returns "" or the bridge's reason for refusing."""
        if not self.has_scale():
            return "the reader has no scale"
        try:
            resp = self.chip.command(CMD_SCALE_CONTROL, json.dumps(command).encode("utf-8"), timeout=3.0)
        except Pn532Error as exc:
            return str(exc)
        if not resp:
            return "no answer from the bridge"
        return "" if bytearray(resp)[0] == 0 else resp[1:].decode("utf-8", "replace")

    def close(self):
        if self.port is not None:
            self.port.close()
        self.port = None
        self.chip = None

    def list_target(self):
        try:
            resp = self.chip.command(CMD_IN_LIST_PASSIVE_TARGET, b"\x01\x00", timeout=1.0)
        except Pn532Error as exc:
            # Usually no card; a PN532 that stopped answering is reopened.
            self._failures += 1
            LOGGER.debug("lanetag_klipper: PN532 list target: %s", exc)
            if self._failures >= MAX_FAILURES:
                raise Pn532LinkError("PN532 on %s stopped answering" % self.path)
            return None
        self._failures = 0
        if not resp or resp[0] == 0 or len(resp) < 6:
            return None
        uid_len = resp[5]
        return {
            "atqa": bytes(resp[2:4]),
            "sak": resp[4],
            "uid": bytes(resp[6:6 + uid_len]),
        }

    def poll(self):
        if self.chip is None:
            raise ReaderError("PN532 is not open")
        target = self.list_target()
        if target is None:
            self._misses += 1
            if self._misses >= REMOVAL_MISSES:
                self._present = None
            return None
        self._misses = 0
        if target["uid"] == self._present:
            self._release()
            return None
        tag = self.read_card(Pn532Session(self, target))
        self._release()
        if tag is not None and not tag.incomplete:
            self._present = target["uid"]
        return tag

    def _release(self):
        try:
            self.chip.command(CMD_IN_RELEASE, b"\x00", timeout=0.3)
        except Pn532Error:
            pass

    def describe(self):
        return self.name


def probe(path, baud=115200):
    """True when a PN532 answers on path."""
    reader = Pn532Reader(path, baud)
    try:
        reader.open()
        return True
    except ReaderError:
        return False
    finally:
        reader.close()
