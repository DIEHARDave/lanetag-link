#!/bin/sh
# Copy the parts of lanetag-klipper that Link uses (tags, the PN532 reader,
# the decoders, the remote scan format, the scale rules, Spoolman helpers and
# the tag writer, for phones writing tags in Pegboard) into lanetag_link/vendor/lanetag.
#
#   tools/sync-lanetag.sh [path to lanetag-klipper]
#
# Default: ../lanetag-klipper next to this repo. Link's own files in the
# vendored package (transport/, which swaps termios and usbfs for pyserial)
# are never touched. Commit the result with the lanetag-klipper version it
# came from, which this script writes to vendor/lanetag/SOURCE.
set -eu

here=$(cd "$(dirname "$0")/.." && pwd)
src=${1:-"$here/../lanetag-klipper"}
pkg="$src/python/lanetag"
dst="$here/lanetag_link/vendor/lanetag"

[ -f "$pkg/tag.py" ] || { echo "no lanetag-klipper at $src" >&2; exit 1; }

FILES="
__init__.py
tag.py
remote.py
scale.py
spoolman.py
tag_writer.py
readers/base.py
readers/pn532.py
decoders/__init__.py
decoders/cbor.py
decoders/crypto.py
decoders/materials.py
decoders/ndef.py
decoders/open_formats.py
decoders/vendors.py
"

mkdir -p "$dst/readers" "$dst/decoders"
for f in $FILES; do
    cp "$pkg/$f" "$dst/$f"
done
# readers/__init__.py upstream imports every reader (CCID, SPI, ...); Link
# only has the PN532, so its own one stays empty.
: > "$dst/readers/__init__.py"
rm -rf "$dst/decoders/data"
cp -R "$pkg/decoders/data" "$dst/decoders/data"
find "$dst" -name __pycache__ -prune -exec rm -rf {} +

version=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$pkg/__init__.py")
commit=$(git -C "$src" rev-parse --short HEAD 2>/dev/null || echo unknown)
dirty=$(git -C "$src" status --porcelain -- python/lanetag 2>/dev/null | head -1)
printf 'lanetag-klipper %s (%s%s)\n' "$version" "$commit" "${dirty:+, with local changes}" > "$dst/SOURCE"
cat "$dst/SOURCE"
