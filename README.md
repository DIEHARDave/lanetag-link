# LaneTag Link

**Design stage. Nothing to install yet.**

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

## License

GPL-3.0, see [LICENSE](LICENSE).
