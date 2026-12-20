"""``lanetag-link``: start Link and open its page."""

from __future__ import annotations

import argparse
import webbrowser
from pathlib import Path

from aiohttp import web

from . import __version__
from .store import Store
from .web import make_app


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="lanetag-link", description="LaneTag Link " + __version__)
    ap.add_argument("--port", type=int, help="port for the page (default: from settings, else 7140)")
    ap.add_argument("--settings", type=Path, help="settings folder (default: the user's app settings folder)")
    ap.add_argument("--no-browser", action="store_true", help="don't open the page in a browser")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    store = Store(args.settings)
    port = args.port or int(store.config["port"])
    url = f"http://localhost:{port}/"
    print(f"LaneTag Link {__version__}: {url}  (settings in {store.folder})", flush=True)

    async def opened(app):
        if not args.no_browser:
            webbrowser.open(url)

    app = make_app(store, port)
    app.on_startup.append(opened)
    # Local mode: this computer only. Network mode (https) comes later.
    web.run_app(app, host="127.0.0.1", port=port, print=None)


if __name__ == "__main__":
    main()
