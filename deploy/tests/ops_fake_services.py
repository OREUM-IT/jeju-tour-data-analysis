"""Local stand-ins for S3 PutObject, SNS Publish and the Kakao OAuth/memo APIs (tests only).

  python3 ops_fake_services.py <dir> <port>     # serves until killed; writes <dir>/requests.jsonl, S3 objects under <dir>/s3/
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import urllib.parse


class Handler(BaseHTTPRequestHandler):
    root: Path
    lock = threading.Lock()
    refresh_count = 0

    def log_message(self, *a):  # quiet
        pass

    def _record(self, kind: str, **kw):
        with self.lock, open(self.root / "requests.jsonl", "a") as f:
            f.write(json.dumps({"kind": kind, **kw}, ensure_ascii=False) + "\n")

    def _json(self, code: int, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):  # S3 path-style through our endpoint: /<key>
        n = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(n)
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("AWS4-HMAC-SHA256 Credential=") or "x-amz-content-sha256" not in self.headers:
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b"<Error><Code>SignatureDoesNotMatch</Code></Error>")
            return
        key = urllib.parse.unquote(self.path.lstrip("/"))
        dest = self.root / "s3" / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        self._record("s3-put", key=key, bytes=len(data), sse=self.headers.get("x-amz-server-side-encryption"))
        self.send_response(200)
        self.send_header("ETag", '"fake"')
        self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        form = urllib.parse.parse_qs(self.rfile.read(n).decode())
        one = {k: v[0] for k, v in form.items()}
        if self.path == "/" and one.get("Action") == "Publish":  # SNS
            self._record("sns", subject=one.get("Subject"), message=one.get("Message"), topic=one.get("TopicArn"),
                         signed=self.headers.get("Authorization", "").startswith("AWS4-HMAC-SHA256"))
            body = b"<PublishResponse><PublishResult><MessageId>m-1</MessageId></PublishResult></PublishResponse>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/oauth/token":
            if one.get("grant_type") == "authorization_code":
                if one.get("code") != "good-code":
                    return self._json(400, {"error": "invalid_grant", "error_code": "KOE320"})
                self._record("kakao-token", grant="code")
                return self._json(200, {"access_token": "at-1", "expires_in": 21599, "refresh_token": "rt-1",
                                        "refresh_token_expires_in": 5183999})
            Handler.refresh_count += 1
            self._record("kakao-token", grant="refresh", refresh_token=one.get("refresh_token"))
            # second refresh rotates the refresh token, like Kakao does once < 1 month is left
            out = {"access_token": f"at-r{Handler.refresh_count}", "expires_in": 21599}
            if Handler.refresh_count >= 2:
                out.update(refresh_token=f"rt-{Handler.refresh_count}", refresh_token_expires_in=5183999)
            return self._json(200, out)
        elif self.path == "/v2/api/talk/memo/default/send":
            tmpl = json.loads(one.get("template_object", "{}"))
            self._record("kakao-send", auth=self.headers.get("Authorization"), text=tmpl.get("text"))
            return self._json(200, {"result_code": 0})
        else:
            self._json(404, {"error": "not found"})


def serve(root: Path, port: int) -> ThreadingHTTPServer:
    root.mkdir(parents=True, exist_ok=True)
    Handler.root = root
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def records(root: Path) -> list[dict]:
    p = root / "requests.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


if __name__ == "__main__":
    srv = serve(Path(sys.argv[1]), int(sys.argv[2]))
    threading.Event().wait()
