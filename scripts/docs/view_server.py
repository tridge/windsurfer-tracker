"""Serve the docs branch's WebUI locally for reading the guides before they're public.
    python3 scripts/docs/view_server.py [PORT]      (default 8642) -> http://localhost:PORT/
Only /api/events is fetched from the live site (the public event list)."""
import http.server, functools, sys, os, urllib.request
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'WebUI')
class H(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.split('?')[0] == '/api/events':
            try:
                data = urllib.request.urlopen('https://wstracker.org/api/events', timeout=10).read()
                self.send_response(200); self.send_header('Content-Type', 'application/json')
                self.end_headers(); self.wfile.write(data)
            except Exception as e:
                self.send_error(502, str(e))
            return
        super().do_GET()
    def end_headers(self):
        self.send_header('Cache-Control', 'no-cache')
        super().end_headers()
    def log_message(self, *a): pass
port = int(sys.argv[1]) if len(sys.argv) > 1 else 8642
http.server.ThreadingHTTPServer(('127.0.0.1', port), functools.partial(H, directory=ROOT)).serve_forever()
