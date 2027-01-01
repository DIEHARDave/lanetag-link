<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/logo/lanetag-link-logo-dark.svg">
  <img alt="LaneTag Link" src="docs/logo/lanetag-link-logo.svg" width="520">
</picture>

# LaneTag Link

> **Part of the LaneTag family:** see how the readers, plugins, hub and OrcaSlicer plugin work together at [projects.die-hard.net/lanetag](https://projects.die-hard.net/lanetag).

**Early work in progress.** What works so far: finding printers, adding
them, checking and fixing Moonraker access, and a PN532 or LaneTag Bridge
reader whose scans go to printers with LaneTag for Klipper. PC/SC readers,
Bluetooth scales, writing tags and the Station's other printer methods come
next.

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

## The page

Link's page follows LaneTag Station Wi-Fi's: the same look and the same
**Scan**, **Printers** and **Settings** tabs (Write tag comes later), so
what you know from the Station works here.

- **Scan:** pick a printer under **Send scans to**. Each scan goes there as
  a raw read, the way the Station sends it: the printer's LaneTag for
  Klipper decodes it, looks it up in Spoolman and asks for a slot on its
  screen. The slot tiles work as on the Station: click one to put a waiting
  spool in it, or to send every scan there (**Ask** goes back to the
  printer asking). With a scale, the **Scale** card shows the weight.
- **Printers:** your printers with their **Access**, found printers, and
  **Spoolman**. Names come from Fluidd, else Mainsail, else the name you
  entered, as in PrintWarden and Pegboard. **Find Spoolman** asks each
  printer which Spoolman its Moonraker uses and fills in the most used one.
- **Settings:** the **NFC reader** (a PN532 board in HSU/UART mode or a
  LaneTag Bridge on a USB serial port; **Find reader** tries the likely
  ports, Bridges first), the **Scale** (a second Bridge for its scale only,
  and when weights go to Spoolman), and the web pages Fix access allows.

**Web pages that use Link** (Settings): a page such as Pegboard can use
Link's reader, scale and printers once paired. It asks; Link's page shows
the request with a code that the asking page shows too; you allow it. Only
pages listed there may ask (https://projects.die-hard.net by default). A
paired page can read printers on Link's list through Link (a fixed set of
Moonraker reads: status, objects, lane data, webcams, files list, update
status, config files), send scans and weights, and pick slots. Changes to
printers through Link need a box ticked for that page: **change files**
(plugin installs, layouts), **G-code and prints**, or **restarts and
updates**. Link's own settings are never open to other pages. **Remove**
takes it all back.

The Workshop tools (PrintWarden Lite, Printer Plugins Manager, HelixScreen
Layout Editor, Spool Rack) use Link when the browser can't reach a printer
(its `cors_domains` doesn't list the page): reads are tried again through
Link; changes go through Link only for printers known to need it, never as
a second try. The same for Spoolman (the one in Pegboard's Settings…, which
Pegboard shares with Link): reads through Link always, changes to spools and
filaments with the **Change spools and filaments in Spoolman** box.

With Spoolman set, Link looks each scan's spool up (the spool the tag
names, else the one its UID is bound to) and sends the weight on the scale
to it, by lanetag-klipper's rules: the first settled weight of 50 g or more
within 2 minutes of the scan, again when it changes, and never a spool
still on the pan from the last one. Spoolman takes the empty spool's
weight off, so set it on the spool or filament in Spoolman.

The reader and tag code is lanetag-klipper's, copied into
`lanetag_link/vendor/lanetag` by `tools/sync-lanetag.sh` (`SOURCE` says
which version). Change it in lanetag-klipper and sync; only
`vendor/lanetag/transport/` (pyserial in place of termios and usbfs) is
Link's own.

## Security

- Desktop: Link listens on 127.0.0.1 only and answers only its own names
  (localhost), so other computers and DNS rebinding can't reach it.
- Inside PrintWarden: Host names that DNS rebinding can't use only (IP
  addresses, `.local` and single-word names; more in `LANETAG_LINK_HOSTS`).
  Like PrintWarden itself it has no login: anyone on your network can use it.
- Other web pages: only listed ones may ask to pair; pairing takes your
  Allow on Link's page with a matching code; a paired page gets a fixed set
  of routes, reads, and only the kinds of changes you tick for it. Printers
  and a Spoolman a page shares (private addresses only) wait for your
  approval. Only paired pages may show Link's page in a frame, and there
  pairing, permissions, approvals, Settings and Fix access open only in
  Link's own tab.
- The proxies pass plain paths only (no encoded or `..` segments), no
  repeated query keys, config-file reads only with the files permission,
  and never answer anything a browser would run as a page.
- Saved passwords and API keys never follow a printer or Station to a new
  address. Fix access writes only what its diff showed, and over SSH only
  `.conf`/`.cfg` files outside system folders.

## LaneTag Stations

Link can be the page for a LaneTag Station Wi-Fi on the network: add it
under **Printers > LaneTag Stations** (**Find Stations** looks for them on
the network; a Station with a page password doesn't say what it is, so add
that one by its address and password), then pick it under **Reader** on the
Scan tab. The Scan tab then
shows the Station's last scan, its printers, slots and scale, and its buttons
work on the Station, with all the Station's printer methods (Bambu, Creality
CFS, Anycubic ACE, Qidi, Flashforge stock...). The Station keeps its own
printers and settings: change those on its own page (linked there). Link
passes on only what the Station's Scan tab does, never its settings, Wi-Fi
or firmware. A headless Link (no readers of its own) shows the Scan tab as
soon as it has a Station.

**Headless:** Settings > This computer > "Use tag readers and a scale on this
computer" off: no USB ports opened, no Scan tab (unless a Station is set up),
no reader settings. The default inside PrintWarden.

## An Android phone as the reader (Pegboard)

An Android phone doesn't need Link. In Chrome,
[Pegboard](https://projects.die-hard.net/tools/pegboard/#lanetag)'s
**LaneTag** tab reads and writes spool tags with the phone's own NFC and
talks to the printers (LaneTag for Klipper) and Spoolman itself.

With Link running, the phone can also be a reader for it, so its scans show
on Link's page with the others. Connect Pegboard to Link (LaneTag tab > **Use
LaneTag Link instead**, then Connect), and a bar sits above Link's page
(**Without Link** goes back):

- **Scan tags:** hold a spool's tag to the back of the phone. Pegboard hands
  it to Link, which decodes it and sends it on like a USB reader's scan: to
  the printer and slot set on the Scan tab, and to Spoolman.
- **Write a spool…:** type a Spoolman spool number and hold a tag to the
  phone. Link builds the same OpenSpool record a Station or LaneTag for
  Klipper writes (the short form on a small NTAG213, which may leave the
  spool ID out; Pegboard says what it left out).

It needs Chrome on Android and an https page, which is why it is Pegboard's
tab on projects.die-hard.net and not Link's own page or a PrintWarden
server's (both http). The phone reads the tag's NFC records and serial
number: OpenSpool, OpenPrintTag, Spoolman links and other NDEF tags decode
fully; MIFARE Classic tags (Bambu, Creality, ...) give only their serial
number, which finds a spool whose `card_uids` list it. iPhones can't do this
(Safari has no Web NFC).

## Inside PrintWarden

PrintWarden mounts Link at `/lanetag/` when its image is built with it (see
PrintWarden's README, "LaneTag Link"). Its Pegboard then shows a LaneTag tab
with no pairing (same server) and shares its printer list with Link. In a
container, set **This computer's address on the printers' network** and
**More networks to search** under Settings: Docker gives Link an address of
its own. `make_app(..., embedded=True)` is that mode.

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
