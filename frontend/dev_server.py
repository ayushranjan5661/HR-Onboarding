"""Local static server for the frontend: `python dev_server.py [port]` (default 5500).

Same as `python -m http.server`, plus "Cache-Control: no-cache", so the browser
re-checks every page on each visit. Without it, browsers keep stale HTML for
pages seen before, and changes (new scripts, sidebar items) don't appear until
a hard refresh on each page. Unchanged files still come back as a quick 304.
"""
import os
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer


class NoCacheHandler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 5500
    root = os.path.dirname(os.path.abspath(__file__))
    server = ThreadingHTTPServer(("", port), partial(NoCacheHandler, directory=root))
    print(f"Serving {root} on http://localhost:{port} (no-cache)")
    server.serve_forever()
