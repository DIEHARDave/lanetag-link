"""Generate the LaneTag Link (lanetag-link) logos from LaneTag Station Wi-Fi's.

Usage: python make_logo.py LANETAG_LOGO_DIR Poppins-Bold.ttf OUTPUT_DIR [CHROME]

LANETAG_LOGO_DIR is LaneTag's docs/logo (lanetag-logo.svg, lanetag-mark.svg).
Link keeps LaneTag's spool and reader card; the ESP32 board at the cable end
becomes a laptop (Link runs on a computer, or in PrintWarden on a server)
with a chain link on its screen. LaneTag's tag and Wi-Fi arcs are dropped,
the orange accent becomes Link's green, and a "LINK" tag sits under the
wordmark (LaneTag's canvas and wordmark size are kept, so the family logos
line up). The tag is Poppins Bold (SIL OFL), converted to outlines like
LaneTag's wordmark. With CHROME (path to Chrome), it also renders PNG
previews. Needs fontTools. Based on lanetag-helixscreen's make_logo.py.
"""
import os
import re
import subprocess
import sys
import tempfile

from fontTools.pens.boundsPen import BoundsPen
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

SRC, FONT, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
CHROME = sys.argv[4] if len(sys.argv) > 4 else None

INK = "#1b2632"
SLATE_D = "#243241"
SLATE = "#3a4e63"
GREY = "#c8d0d8"
WHITE = "#ffffff"
DARK_TEXT = "#eef2f6"
SCREEN = "#0d141c"
GREEN = "#1fa463"      # Link's accent (LaneTag's orange in its logo)
GREEN_D = "#137544"
# LaneTag's orange -> Link green
ACCENT = {"#f28a1e": GREEN, "#c9650f": GREEN_D}
TITLE = "<title>LaneTag Link (lanetag-link)</title>"


def f(v):
    s = "%.2f" % v
    s = s.rstrip("0").rstrip(".")
    return "0" if s == "-0" else s


def append(svg, content):
    head, tail = svg.rsplit("</svg>", 1)
    return head + content + "\n</svg>" + tail


def recolor(svg):
    for old, new in ACCENT.items():
        svg = svg.replace(old, new)
    return svg


def chain(cx, cy, size):
    """Two interlocked rounded links at 45 degrees, Link's sign."""
    lw, lh = size * 0.62, size * 0.32
    off = lw * 0.3
    sw = size * 0.11
    o = ['<g id="chain" transform="rotate(-45 %s %s)" fill="none" stroke-width="%s">' % (f(cx), f(cy), f(sw))]
    for dx, color in ((-off, GREEN), (off, WHITE)):
        o.append('<rect x="%s" y="%s" width="%s" height="%s" rx="%s" stroke="%s"/>'
                 % (f(cx + dx - lw / 2), f(cy - lh / 2), f(lw), f(lh), f(lh / 2), color))
    o.append("</g>")
    return "\n".join(o)


def laptop(cx, cy, w, h, angle, gid="laptop"):
    """A laptop: the lid with its screen (a chain link on it) and the base below."""
    x, y = cx - w / 2, cy - h / 2
    bezel = max(5., w * 0.06)
    dx, dy, dw, dh = x + bezel, y + bezel, w - 2 * bezel, h - 2 * bezel
    bh = h * 0.17                      # base thickness
    over = w * 0.11                    # the base sticks out past the lid
    base = "M%s %sH%sL%s %sQ%s %s %s %sH%sQ%s %s %s %sZ" % (
        f(x - over * 0.4), f(y + h), f(x + w + over * 0.4),
        f(x + w + over), f(y + h + bh * 0.7),
        f(x + w + over), f(y + h + bh), f(x + w + over - bh * 0.3), f(y + h + bh),
        f(x - over + bh * 0.3),
        f(x - over), f(y + h + bh), f(x - over), f(y + h + bh * 0.7))
    o = ['<g id="%s" transform="rotate(%s %s %s)">' % (gid, f(angle), f(cx), f(cy)),
         # offset shadow, like the spool's rim
         '<rect x="%s" y="%s" width="%s" height="%s" rx="%s" fill="%s" stroke="%s" stroke-width="3"/>'
         % (f(x + w * 0.05), f(y + h * 0.05), f(w), f(h), f(w * 0.07), GREEN_D, INK),
         '<rect x="%s" y="%s" width="%s" height="%s" rx="%s" fill="%s" stroke="%s" stroke-width="3"/>'
         % (f(x), f(y), f(w), f(h), f(w * 0.07), SLATE_D, INK),
         '<rect x="%s" y="%s" width="%s" height="%s" rx="%s" fill="%s"/>'
         % (f(dx), f(dy), f(dw), f(dh), f(w * 0.03), SCREEN),
         chain(dx + dw / 2, dy + dh / 2, min(dw, dh) * 1.05),
         '<path d="%s" fill="%s" stroke="%s" stroke-width="3" stroke-linejoin="round"/>' % (base, SLATE, INK),
         '<rect x="%s" y="%s" width="%s" height="%s" rx="%s" fill="%s"/>'
         % (f(cx - w * 0.12), f(y + h + bh * 0.18), f(w * 0.24), f(bh * 0.3), f(bh * 0.15), GREY),
         "</g>"]
    return "\n".join(o)


def text_path(text, x, baseline, size, color, path_id, tracking=0.02):
    font = TTFont(FONT)
    gs, cmap = font.getGlyphSet(), font.getBestCmap()
    s = size / font["head"].unitsPerEm
    px, ds = x, []
    for ch in text:
        pen = SVGPathPen(gs, ntos=f)
        gs[cmap[ord(ch)]].draw(TransformPen(pen, (s, 0, 0, -s, px, baseline)))
        ds.append(pen.getCommands())
        px += gs[cmap[ord(ch)]].width * s + tracking * size
    return '<path id="%s" fill="%s" d="%s"/>' % (path_id, color, "".join(ds)), px - x - tracking * size


def wordmark_ink():
    """Ink box of LaneTag's wordmark (LaneTag make_logo.py: x 444, baseline 244, size 128, tracking -0.01)."""
    font = TTFont(FONT)
    gs, cmap = font.getGlyphSet(), font.getBestCmap()
    s = 128 / font["head"].unitsPerEm
    pen_x, box = 444, None
    for ch in "LaneTag":
        g = gs[cmap[ord(ch)]]
        bp = BoundsPen(gs)
        g.draw(TransformPen(bp, (s, 0, 0, -s, pen_x, 244)))
        if bp.bounds:
            b = bp.bounds
            box = b if box is None else (min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3]))
        pen_x += g.width * s - 0.01 * 128
    return box


def tag(word):
    """Green tag under the wordmark, right-aligned with its ink, like the family's other tags."""
    size, pad_x, h, gap = 40, 16, 56, 18
    _, _, x1, y1 = wordmark_ink()
    _, w = text_path(word, 0, 0, size, WHITE, "word-tag")
    tw = w + 2 * pad_x
    x, top = x1 - tw, y1 + gap
    glyphs, _ = text_path(word, x + pad_x, top + h / 2 + 0.35 * size, size, WHITE, "word-" + word.lower())
    rect = '<rect x="%s" y="%s" width="%s" height="%d" rx="12" fill="%s"/>' % (f(x), f(top), f(tw), h, GREEN)
    return '<g id="%s-tag">\n%s\n%s\n</g>' % (word.lower(), rect, glyphs)


def lockup(src_svg, lane_color):
    svg = recolor(src_svg)
    d = re.search(r'<g id="cable".*?<path d="([^"]+)"', svg, re.S).group(1)
    nums = [float(v) for v in re.findall(r"-?\d+(?:\.\d+)?", d)]
    ax, ay = nums[-2], nums[-1]           # the cable's free end
    w, h = 124, 84
    pc = laptop(ax + 20, ay + h / 2 - 2, w, h, 4)
    svg, n = re.subn(r'<g id="esp32".*?\n</g>\n', pc + "\n", svg, count=1, flags=re.S)
    if not n:
        raise SystemExit("no esp32 group in " + SRC)
    svg = re.sub(r'(<path id="word-lane" fill=")[^"]+', r"\g<1>" + lane_color, svg)
    svg = svg.replace("<title>LaneTag</title>", TITLE)
    return append(svg, tag("LINK"))


def write(name, svg):
    with open(os.path.join(OUT, name), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(svg)
    print("wrote", name)


def render(name, width, height, background):
    """PNG preview at twice the size, with headless Chrome."""
    svg_path = os.path.abspath(os.path.join(OUT, name))
    png = os.path.abspath(os.path.join(OUT, name.replace(".svg", ".png")))
    page = os.path.join(tempfile.mkdtemp(), "page.html")
    with open(page, "w", encoding="utf-8") as fh:
        fh.write('<html><body style="margin:0;background:%s"><img src="file:///%s" width="%d" height="%d">'
                 "</body></html>" % (background, svg_path.replace("\\", "/"), width * 2, height * 2))
    subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--allow-file-access-from-files",
                    "--user-data-dir=" + tempfile.mkdtemp(),
                    "--window-size=%d,%d" % (width * 2, height * 2), "--screenshot=" + png,
                    "file:///" + page.replace("\\", "/")], check=True, capture_output=True)
    print("rendered", os.path.basename(png))


src = open(os.path.join(SRC, "lanetag-logo.svg"), encoding="utf-8").read()
# LaneTag's own tag and Wi-Fi arcs belong to LaneTag Station Wi-Fi only
src = re.sub(r'<g id="(?:esp32-tag|wifi)"[^>]*>.*?</g>\n?', "", src, flags=re.S)
src = re.sub(r"<title>[^<]*</title>", "<title>LaneTag</title>", src)
write("lanetag-link-logo.svg", lockup(src, SLATE_D))
write("lanetag-link-logo-dark.svg", lockup(src, DARK_TEXT))

# The mark: LaneTag's spool with the laptop at its lower right.
mark = recolor(open(os.path.join(SRC, "lanetag-mark.svg"), encoding="utf-8").read())
mark = mark.replace("<title>LaneTag</title>", TITLE)
write("lanetag-link-mark.svg", append(mark, laptop(296, 296, 160, 108, 4)))

if CHROME:
    render("lanetag-link-logo.svg", 1018, 400, "#ffffff")
    render("lanetag-link-logo-dark.svg", 1018, 400, "#0d1117")
    render("lanetag-link-mark.svg", 400, 400, "#ffffff")
