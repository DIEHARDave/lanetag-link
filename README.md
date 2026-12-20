# LaneTag Link

**Early work in progress.** What works so far: finding printers, adding
them, and checking and fixing Moonraker access. Readers, scales and the
Station's printer methods come next.

LaneTag Link will be a small program for a PC, a NAS or a Docker host that
does what LaneTag Station Wi-Fi does on an ESP32. It reads and writes
filament tags and weighs spools. It finds your printers, and it sends each
scan to the right printer slot or to Spoolman. You use it from a web page.

- **On your PC:** open `http://localhost` in any browser. It needs no
  certificate and no browser add-ons, and it works with the LaneTag Bridge,
  PN532 boards, ACR122U-style readers and Bluetooth kitchen scales.
- **On a server or in a container:** the same, plus https options for
  using it from other PCs.
- **Inside PrintWarden:** the same code gives PrintWarden and Pegboard
  printer access without browser security problems.

See [docs/design.md](docs/design.md).

## Running it (from source, for now)

Python 3.10 or newer:

```
python -m venv .venv
.venv/bin/pip install -e .            # Windows: .venv\Scripts\pip install -e .
.venv/bin/lanetag-link                # opens http://localhost:7140/
```

Options: `--port`, `--settings <folder>`, `--no-browser`. Settings are kept
in your user's app settings folder (shown on the page).

## Printer access ("Fix access")

Two settings in each printer's Moonraker decide who can talk to it:

- **trusted_clients**: Link needs this computer in it (or a Moonraker API
  key), or Moonraker answers it with "401 Unauthorized".
- **cors_domains**: web pages that call printers straight from your
  browser, such as [Pegboard](https://projects.die-hard.net/tools/pegboard/),
  must be listed, or the browser blocks them. List those pages under
  **Settings** on Link's page.

**Fix access** shows the exact change before making it, then:

1. When Moonraker already lets Link in, Link makes the change **through
   Moonraker**: it reads the config files, edits the right one, keeps a
   backup next to it (`*.bak-lanetag-link-<time>`), and restarts
   Moonraker. No SSH needed.
2. When Moonraker doesn't let Link in yet, Link makes the same change
   **over SSH**. Enter the printer's SSH user and password (or a key file)
   under **Edit**. Link saves the printer's SSH host key on the first
   connection and refuses to connect if it changes.

Link picks the file the firmware leaves alone: `mod_data/user.moonraker.conf`
on Zmod, a new `extended/moonraker/92_lanetag_link.cfg` on the Snapmaker U1
extended firmware, else the file that sets the option now. It never
removes an entry, and it won't restart Moonraker while the printer prints.

Passwords and API keys stay on your computer in `secrets.json` (readable by
your user only) and are never sent back to the page.

## Tests

```
.venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest
```

## License

GPL-3.0, see [LICENSE](LICENSE).
