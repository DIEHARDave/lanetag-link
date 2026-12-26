# LaneTag Link: design

Status: **draft, 2026-12-20. Nothing is built yet.**

LaneTag Link is a small program that sits between a browser and your
printers. It does on a PC, a NAS or a Docker host what LaneTag Station Wi-Fi
does on an ESP32. It reads tags and weighs spools, finds printers on the
network, and sends each scan to the right printer slot or to Spoolman. You
use it from a web page.

The same code also runs inside PrintWarden, so PrintWarden and the online
PrintWarden Lite / Pegboard page can talk to printers through it.

## Why

A web page alone can't do this job well:

- **Readers:**
  - Web Serial (the LaneTag Bridge, PN532 boards) and Web Bluetooth
    (kitchen scales) exist only in Chrome and Edge.
  - Chrome blocks USB smart-card readers (ACR122U and other PC/SC
    readers) from web pages.
  - Web NFC is Android-only.
- **Printers:**
  - Web Serial and Web Bluetooth only work on https or localhost pages,
    but printers speak plain http on the LAN.
  - An https page calling http printers runs into mixed-content blocking,
    Chrome's local-network permission rules and CORS. Moonraker needs
    `cors_domains`, and stock Flashforge port 8898 sends no CORS headers
    at all.
  - Several Station methods aren't http at all: Bambu and Anycubic use
    MQTT over TLS, and Creality uses a raw WebSocket on 9999. A browser
    can't speak those protocols to a printer.

A local program has none of these limits. It opens the readers itself and
talks to printers directly, and the browser becomes only the screen.

## Goals

- Do what Station Wi-Fi does, from a PC: read, write, weigh, and assign to
  a printer slot or to Spoolman, with the same printer methods.
- Work in any browser in local mode, not just Chrome and Edge.
- Find printers by itself (the Station's discovery, plus mDNS).
- Ship as a Windows .exe, a Mac app, a Linux binary or package, a
  multi-arch container image, and a Python package that PrintWarden
  imports.
- Need **no certificate** in the common case: the app and the browser on
  the same PC.
- Offer working https options for network mode.

## Not goals (for now)

- **A general HTTP proxy.** Link only talks to printers it found or was
  given, and only with the methods it knows.
- **Our own certificate service** (the `*.plex.direct` model). See
  [Certificates](#certificates): it is the last option, built only if
  people need it.
- **Phone app features.** The LaneTag App stays a separate plan, although
  it could later use Link as its server.
- **Cloud or internet access.** Link is a LAN tool.

## Modes

| | Local mode | Network mode |
|---|---|---|
| Runs on | The PC with the reader | A NAS, Docker host or PrintWarden server |
| Page served from | `http://localhost:PORT` (localhost counts as secure in browsers) | `https://link-host:PORT` |
| Certificate | none | needed (see below) |
| Who opens the reader | Link (serial, PC/SC, Bluetooth) | the browser (Web Serial, Web Bluetooth), on the PC where the reader is plugged in |
| Browsers | any | Chrome / Edge |
| Who talks to printers | Link | Link |
| Typical package | .exe, Mac app | container, PrintWarden |

In **network mode** the page sends the tag read straight from the reader to
Link, and Link decodes it. This is the same split the Station uses with
LaneTag for Klipper's remote API (`docs/remote-api.md` in lanetag-klipper),
so it needs one decoder, kept in Link.

A reader can also be plugged into the Link host itself, such as a Bridge on
the Docker host or a Pi. Link opens it directly in either mode, and then
the page needs no Web Serial.

## Architecture

```
 browser (any in local mode, Chrome/Edge for Web Serial in network mode)
    |  http(s) JSON API  +  event stream for scans, scale, discovery progress
    v
 +-------------------------- LaneTag Link ---------------------------+
 |  web: static page + /api/*  (Origin/Host checks, pairing token)    |
 |                                                                    |
 |  readers:  pn532 (serial: Bridge, PN532 on USB-UART)               |
 |            pcsc  (ACR122U & co.)                                   |
 |            raw reads POSTed by the page (network mode)             |
 |  scales:   Bridge FC ScaleStatus (HX711 or BLE on the Bridge)      |
 |            BLE kitchen scales (Renpho ES-SNG01, Etekcity, CA, ...) |
 |  decode:   tag formats (OpenSpool, Bambu, Creality, U1, Elegoo,    |
 |            TigerTag, OpenTag3D, OpenPrintTag, SpoolEase, ...)      |
 |  write:    OpenSpool / OpenPrintTag for Spoolman spools            |
 |  methods:  one module per Station printer method                   |
 |  spoolman: lookup by spool ID / Card UIDs / brand+material+color   |
 |  discovery: UDP (Flashforge, Bambu SSDP) + TCP sweep + mDNS        |
 |  certs:    local CA / ACME DNS-01 / Tailscale                      |
 +--------------------------------------------------------------------+
    |  HTTP (Moonraker 7125, Flashforge 8898), WebSocket (Creality 9999),
    v  MQTT/TLS (Bambu 8883, Anycubic 9883)
 printers + Spoolman
```

### Language: Python

- PrintWarden is Python, so it can import Link as a package instead of
  running a second service.
- The tag decoders and Spoolman matching already exist in Python in
  lanetag-klipper. spool_sync's vendored `nfc/` package also has PC/SC
  over ctypes winscard / pcsclite.
- Packaging is solved: PyInstaller builds the .exe and Mac app, and
  PrintWarden's Dockerfile and GitHub Action show the image pattern
  (ghcr.io, amd64 + arm64).

Go would give a smaller single binary, but it would mean rewriting the
decoders a third time (C++ on the Station, Python in Klipper, Go here). Not
worth it.

Libraries to check before use: `pyserial`, `bleak` (Bluetooth on
Windows/Mac/Linux), `pyscard` (PC/SC on all three, including macOS, which
spool_sync's ctypes code doesn't cover), an asyncio web framework
(aiohttp or Starlette), and `paho-mqtt` or `aiomqtt`.

### Sharing code with lanetag-klipper

Link needs lanetag-klipper's decoders and Spoolman matching. Two options:

1. **Vendor a copy** with a sync script, the way spool_sync did. This is
   simple, but the copies can drift apart.
2. **Split the decoders into their own package** that lanetag-klipper and
   Link both import. This is cleaner, but lanetag-klipper runs on old
   printer Pythons (3.7 on DeltaKit, 2.7-era klippy on the V400 host), so
   the shared package would have to keep that compatibility.

Start with 1 and move to 2 if they drift. Everything is GPL-3.0, like
LaneTag, lanetag-klipper and PrintWarden.

## API

**Reuse the Station's web API shape** (see the LaneTag README, "Web API"):
`/api/status`, `/api/config`, `/api/slots`, `/api/assign`,
`/api/fixed_slot`, `/api/discover`, `/api/spools`, `/api/filaments`,
`/api/write`, `/api/scale`, ...

Then the Station's existing page (`src/web_page.h`) could be served by Link
with small changes, and scripts written for the Station work against Link
too.

Additions:

| Endpoint | What |
|---|---|
| `GET /api/readers` | Readers Link can see (serial ports, PC/SC readers, BLE scales) and which are open |
| `POST /api/readers` | Open or close one |
| `POST /api/read` | Network mode: the page posts a raw read (UID, tag type, pages/blocks or NDEF) from a Web Serial reader; Link decodes it and treats it like its own scan |
| `POST /api/weight` | Network mode: the page posts a weight from a Web Bluetooth scale |
| `GET /api/events` | Server-sent events: scans, scale readings, discovery progress, write progress (the Station page polls; Link can push) |
| `GET /api/printers/{id}/...` | Read-only printer views that PrintWarden Lite / Pegboard need (status, lanes), relayed through Link |

The last row is the only "proxy" part, and it stays narrow. It allows a
fixed list of Moonraker reads (`/printer/objects/query`, `/server/info`,
lane_data, webcam config) for printers on Link's list. Arbitrary URLs are
never relayed.

## Readers and scales

- **PN532 over serial.** Covers the LaneTag Bridge (any chip behind it,
  shown as a PN532) and plain PN532 boards. Port lanetag-klipper's PN532
  code. Read, write and MIFARE key derivation work as on the Station. The
  Bridge's own commands (`FC ScaleStatus`, F0 config) are in
  `lanetag-bridge/docs/protocol.md`.
- **PC/SC.** ACR122U and other CCID readers. Reading has been tested with
  spool_sync on Windows. Writing through PC/SC is new.
- **BLE scales.** The same scales the Bridge and Station read. Port the
  frame parsers from the Station's `scale_frames.cpp`.
- **Bridge scale.** Read `FC ScaleStatus` on the same serial port as the
  reader.
- **Web Serial and Web Bluetooth, network mode only.** Put the PN532 and
  scale code in JavaScript in the page, and keep it minimal: the page reads
  the raw tag and Link decodes it. Writing in network mode works the same
  way in reverse (Link builds the pages and the browser writes them).

## Printers

Every Station method, ported from the Station's C++ (`src/printers.cpp`,
`bambu.cpp`, `creality.cpp`, `anycubic.cpp`, `mqtt.cpp`):

| Method | Transport |
|---|---|
| LaneTag for Klipper (Zmod, Kiln, DeltaKit, U1) | Moonraker HTTP: raw read to the plugin |
| Klipper: Happy Hare / AFC / Moonraker lane data | Moonraker HTTP |
| Zmod basic | Moonraker HTTP (`CHANGE_ZCOLOR`) |
| Flashforge stock | HTTP 8898 (`msConfig_cmd`, `/detail`) |
| Snapmaker U1: Extended / stock | Moonraker HTTP |
| Qidi Box | Moonraker HTTP (`SAVE_VARIABLE`) |
| Bambu LAN mode | MQTT over TLS 8883 |
| Anycubic ACE | LAN handshake 18910, then MQTT over TLS 9883 |
| Creality CFS | WebSocket 9999 |
| Spoolman only | Spoolman HTTP |

The C++ is the reference. Port each method with its tests, and check it on
the matching test printer before marking it done. Some methods can only be
checked if someone with that printer helps (Creality, Qidi, Anycubic);
mark them "needs testing" as the Station README does. The Station's Bambu
method is tested on a real printer; Link's own port of it still needs its
own run.

## Discovery

Port the Station's `src/discovery.cpp`:

- **Flashforge.** The UDP discovery that OrcaSlicer and Flashforge's own
  software send. The answer gives the name, product ID and serial number.
  Zmod with the native screen off doesn't answer, but the TCP sweep finds
  it.
- **Bambu.** Listen for SSDP NOTIFY on UDP 2021.
- **TCP sweep.** Probe the subnet on 7125 (Moonraker, then identify the
  printer from `/server/info` and `/printer/objects/list`) and on 9999
  (Creality). Retry hosts that didn't answer, more slowly, because Wi-Fi
  printers miss the first try.
- **New in Link: mDNS** (`_moonraker._tcp`, for Moonraker's zeroconf
  component when it's on). On a PC this is nearly free.
- **Many networks.** A PC can be on more than one network. Sweep each
  private /24 Link is on, and let the user add subnets.

**Containers** need `network_mode: host` to send and hear broadcasts. That
works on Linux (NAS, Docker host, PrintWarden's compose). Docker Desktop on
Windows and Mac handles host networking poorly, so point those users to
the .exe or the Mac app. Without host networking, the sweep and manually
added printers still work.

## Certificates

Only network mode needs one. Offer these, simplest first:

1. **Local CA (built in).** On first start, Link creates its own CA and a
   server certificate for its hostname and IPs. The page offers the CA
   file to download, with install steps for Windows, Mac, Linux, Chrome and
   Firefox (Firefox has its own certificate store). It works offline. It
   costs one install per PC and is awkward on phones.
2. **Your own domain (built in).** The user gives a domain and a DNS API
   token (Cloudflare first). Link gets a Let's Encrypt certificate by
   DNS-01 and renews it. The name has to point at Link's LAN IP, in the
   user's DNS or in Link's instructions.
3. **Tailscale (built in).** If Tailscale is on the host, Link uses
   `tailscale cert` for the machine's `*.ts.net` name.
4. **Our own name service (later, only if needed).** Each install gets
   `<id>.<our-domain>`, pointing to its LAN IP, and a real certificate
   through DNS-01 against a small DNS API that we run. The private key
   never leaves the device. Reasons to wait:
   - It's a service to run, secure and pay for forever.
   - Let's Encrypt limits certificates per registered domain per week.
     Many installs need the domain on the Public Suffix List, which takes
     weeks to months.
   - Routers and DNS filters with DNS-rebinding protection (pfSense,
     Unbound, Pi-hole, many ISP routers) block public names that resolve
     to private IPs. Plex has the same support problem.

Also to check: **Chrome's Local Network Access.** Recent Chrome versions
may let an https page call a LAN http address after a permission prompt.
If that works, PrintWarden Lite on the public site could call a local
Link without a certificate on Link. Test it before relying on it.

## Reader and scans (built, v0.1 work)

- PN532 / LaneTag Bridge over serial: lanetag-klipper's `readers/pn532.py`,
  `readers/base.py`, `tag.py`, `remote.py` and `decoders/`, vendored by
  `tools/sync-lanetag.sh` (option 1 above), on a pyserial port of Link's own.
  The reader runs in a thread; tags go to the event loop.
- Scans go to the printer picked under **Send to** as
  `POST /printer/lanetag_klipper/scan` (or the older plugin names), with an
  optional fixed slot; Link polls the object's `remote` for the outcome and
  offers the slot picker for `prompt`. `/api/events` (server-sent events)
  pushes scans and reader state to the page.
- Bridge scale: weight, tare and calibrate through the reader thread; a
  second Bridge can be opened for its scale only (role "scale", never polled
  for tags).
- Spoolman, direct (not through a printer's proxy): Find Spoolman collects
  each printer's `[spoolman] server` plus discovered servers. Scans are
  looked up by spool id or UID (vendored `spoolman.py` helpers) and weights
  sent with `PUT /spool/{id}/measure` by the vendored `ScaleSync` rules.
  Lookup tested against the real Spoolman; sending a weight only against a
  fake one so far.
- Tested: the scan body round-trips through lanetag-klipper's own
  `tag_from_json`; a synthetic OpenSpool tag sent to the C5 opened the slot
  prompt with the same decode, and cancel closed it. **Not yet tested with a
  real reader** (the Mac's FTDI port is not a PN532).
- Not yet: writing tags, PC/SC, BLE scales read by the PC itself, the
  Station's other methods.

## Paired web pages and the proxy (built, v0.1 work)

- Allowed origins (`pages`, default https://projects.die-hard.net) may ask
  to pair: `POST /api/pair {"name"}` → `{id, code}`; Link's page shows the
  request and code; Allow gives the page a token once through
  `GET /api/pair/{id}`. Tokens are stored as SHA-256 only and work only from
  the origin that paired. Requests carry `Authorization: Bearer` (or
  `?token=` on GET, for EventSource).
- CORS answers (with Chrome's `Access-Control-Allow-Private-Network`) go to
  allowed origins only, set in `on_response_prepare` so streams and errors
  get them too. Paired pages may use `pairing.PAGE_ROUTES` only.
- Proxy: `GET /api/printers/{id}/moonraker/{path}` for `PROXY_PATHS`
  (read-only) and database namespaces in `PROXY_NAMESPACES`.
- Tested: unit tests, and a page on another origin in real headless Chrome
  (pairing, status, printers, the C5 through the proxy, settings refused,
  events stream).
- By address: `/api/via/{host}/{port}/{path}` (GET, POST, DELETE) for
  printers on Link's list; Pegboard shares its list (`/api/printers/share`).
  Writes follow `pairing.WRITE_RULES`, each kind (files, printer, system)
  only with that page's grant, ticked on Link's page. Bodies are streamed.
- Pegboard: LaneTag tab (Link's page framed), Connect, Find printers with
  Link; the Workshop tools' shared fetch block retries blocked reads through
  Link and sends changes through Link only for printers known to need it.
- Tested live: AD5X-1 without the site in cors_domains shown in PrintWarden
  Lite through Link. Writes tested in Chrome against a fake Moonraker.
- Next: Link inside the PrintWarden container (another machine: https and a
  Host other than localhost); Spoolman through Link.

## Printer access (built, v0.1 work)

Link itself never needs `cors_domains` (it isn't a browser), but it needs
Moonraker to trust it (`trusted_clients`, or an API key). Web pages that
call printers from the browser (Pegboard, PrintWarden Lite) need
`cors_domains`. **Fix access** sets both:

- **Through Moonraker** when Link is trusted. `/server/config` lists the
  config files in reading order with their sections, and Link reads them
  from the `config` root. Moonraker names files relative to the folder of
  the file it was started with, or by absolute path, and that folder may be
  a symlink of the config root (Zmod: `/root/printer_data/config` →
  `/usr/data/config`) or a different folder (Kiln: started from
  `/run/moonraker/moonraker.conf`). So Link maps each listed file into the
  config root and accepts it only when the copy there has the same
  sections.
  - If every file maps, Link follows the include order itself
    (`moonconf.effective`, same rules as Moonraker's confighelper) and
    checks each candidate edit by re-reading the whole config with it.
  - If some don't map (Kiln's plugin files), it uses the live values from
    `/server/config` `orig`, and edits only a file read at or after the
    last `[authorization]` that either set the option or doesn't set it.
  - Upload with `/server/files/upload` (root `config`), back up with
    `/server/files/copy`, then `POST /server/restart` (in-process, so it
    works on Kiln without `managed_services`).
- **Over SSH** when Link isn't trusted yet. Plain `sh` commands (no SFTP:
  dropbear printers often lack it). It finds `moonraker.conf` from
  Moonraker's command line (`-c` / `-d`), else from known paths, and follows
  includes with `ls` + glob matching. It restarts Moonraker through
  systemd or `/etc/init.d/*moonraker*`, or with a restart command the user
  sets. Host keys: trust on first use, stored per printer.
- Both routes: a unified diff is shown first, and `apply` re-plans and
  refuses if the diff differs from the one the user saw. A backup is made,
  entries are only ever added, and Moonraker isn't restarted while
  printing or paused.

Tested 2026-12-20: dry-run plans on AD5X-1 and the C5 (Zmod), AD5X-2 and
the V400 (Kiln), the T1 and the U1, both routes where SSH logins were
known. A real apply through Moonraker on the T1 (one cors_domains entry,
backup, restart; Klipper stayed ready), then undone by hand. **Not yet
tested:** a real apply over SSH (and its Moonraker restart), and a printer
that doesn't trust Link.

If a change is written but Moonraker isn't restarted (a failed restart, or
an edit made by hand), the plan says "restart only" and apply just
restarts Moonraker.

## Security

Link controls printers. A web page on the internet, or another device on
the LAN, must not be able to drive it.

- **Local mode** listens on 127.0.0.1 only.
- **Host and Origin checks on every request.** Allow only the names and
  addresses Link serves on. This blocks DNS-rebinding attacks, where a
  hostile site makes the browser call localhost.
- **No arbitrary relaying.** Printers come from discovery or the user's
  list. Ports and paths are fixed per method.
- **Network mode is paired.** The page shows a code, the browser stores a
  token, and every API call carries it. PrintWarden can reuse its own
  login if it has one.
- **Secrets in a separate file:** printer check codes, Bambu access codes
  and DNS tokens are kept out of exports and logs.

## Packaging

| Package | Build | Notes |
|---|---|---|
| Python package | `pip install lanetag-link`; `lanetag-link` command | What PrintWarden imports |
| Windows .exe | PyInstaller in GitHub Actions | Tray icon, opens the browser on start, optional autostart |
| Mac app | PyInstaller (universal2 if the libraries allow) | Unsigned at first: the user right-clicks → Open. Signing and notarizing need an Apple Developer account. |
| Linux | the package, or the container | |
| Container | ghcr.io image, amd64 + arm64, like PrintWarden's | `network_mode: host`; `devices:` for a USB reader on the host |

Releases follow the usual model: `main` is work, `vX.Y.Z` tags are for
users, with `tools/release.sh` and the pre-push guard.

## PrintWarden

- PrintWarden imports Link and mounts its API under `/link/` (or
  `/api/link/`). It turns on discovery, the printer views and Spoolman by
  default. Readers and scales on the PrintWarden host are optional.
- Pegboard already looks for a same-origin `/api/status` to tell full
  PrintWarden from Lite. Lite could look for a Link the same way, on
  localhost or a saved address, and use it for printer access.
- PrintWarden's printer list and Link's printer list should be one list.
  Decide which program owns it (probably Link, with PrintWarden reading
  it).

## Phases

1. **Core in local mode.** API skeleton with security checks, PN532
   serial, the Bridge scale, decoders, Spoolman, the Moonraker-based
   methods, and discovery. Windows .exe. Test with the Bridge on the PC
   against AD5X-1, the C5, the T1 and the U1.
2. **Page.** Serve the Station page, or a new one that follows it. Add
   PC/SC and BLE scales.
3. **The other methods:** Flashforge stock, Bambu, Anycubic, Creality,
   Qidi.
4. **Container and PrintWarden module.**
5. **Network mode:** local CA, your own domain, Tailscale, pairing, and
   Web Serial / Web Bluetooth in the page.
6. **Our own name service**, only if users ask for it.

## Open questions

- **Name.** The naming plan reserves "Link mode" for a possible merged
  Station firmware setting (Wi-Fi or USB). Is "LaneTag Link" still right,
  given that PrintWarden uses it too and PrintWarden isn't a LaneTag
  product?
- ~~**Port.**~~ Decided: **7140** (clear of 7125, 7130, 7912, 8095, 8898).
- **Page.** Reuse the Station's page as-is, or write a new one? Reuse is
  faster. A new one could also fit Pegboard's look.
- **Printer list owner:** Link or PrintWarden.
- **Decoders.** Vendor them now, or split a shared package from
  lanetag-klipper first?
- **Mac signing.** Is an Apple Developer account worth it for a smooth
  Mac install?
