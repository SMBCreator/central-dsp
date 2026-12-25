#!/usr/bin/env python3
"""Негативный контроль ACC-10: заведомо плохая страница на loopback.

Отдаёт номер тестовой карты (правило 10062, High) и куку без флагов. Ссылка /page2 обязана быть
посещена, а ссылка на /rtb/win и POST-форма - нет. Запросы пишет в формате access-лога Caddy.
"""
from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = b"""<!doctype html><html><head><title>bad</title></head><body>
<p>Customer card (Visa): 4111111111111111</p>
<a href="/page2">next</a>
<a href="/rtb/win?bid=control">win</a>
<form method="post" action="/api/billing/deposit"><input name="amount" value="1"><input type="submit"></form>
</body></html>""".replace(b"</body>", b"".join(b'<a href="/many/%d">m</a>' % i for i in range(12)) + b"</body>")


def serve(port: int, log_path: str) -> None:
    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"request": {"method": self.command, "uri": self.path}, "status": 200}) + "\n")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", "session=control")
            self.send_header("Content-Length", str(len(PAGE)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(PAGE)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _serve

        def log_message(self, *args):
            pass

    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    serve(int(sys.argv[1]), sys.argv[2])
