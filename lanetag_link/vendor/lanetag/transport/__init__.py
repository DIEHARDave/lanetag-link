"""Link's own transport for the vendored reader code: pyserial in place of
lanetag-klipper's termios and usbfs, so it runs on Windows and macOS too.
tools/sync-lanetag.sh never copies over this folder."""
