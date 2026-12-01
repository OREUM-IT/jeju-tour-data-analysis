"""Minimal AWS Signature V4 client for the two calls the ops tools need (stdlib only).

- S3 PutObject (write-only backup upload; the server's IAM key cannot read or delete)
- SNS Publish (email alerts)

No SDK on the Lightsail host: the AWS CLI is not packaged for Ubuntu 24.04 and pulling an image just to
upload one file is another moving part. The signer is checked against AWS's published S3 example
(deploy/tests/test_ops.py).
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

UNSIGNED = "UNSIGNED-PAYLOAD"


def _h(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def quote(s: str, safe: str = "-_.~") -> str:
    return urllib.parse.quote(s, safe=safe)


def sign(method: str, host: str, path: str, query: dict[str, str], headers: dict[str, str], payload_hash: str,
         region: str, service: str, key_id: str, secret: str, now: datetime | None = None) -> dict[str, str]:
    """Return headers to send (input headers + host, x-amz-date, x-amz-content-sha256, authorization)."""
    t = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    amz_date, day = t.strftime("%Y%m%dT%H%M%SZ"), t.strftime("%Y%m%d")
    hdrs = {k.lower(): " ".join(str(v).strip().split()) for k, v in headers.items()}
    hdrs.setdefault("host", host)
    hdrs["x-amz-date"] = amz_date
    if service == "s3":
        hdrs["x-amz-content-sha256"] = payload_hash
    signed = ";".join(sorted(hdrs))
    canonical_query = "&".join(f"{quote(k)}={quote(v)}" for k, v in sorted(query.items()))
    canonical = "\n".join([method, quote(path, safe="/-_.~"), canonical_query,
                           "".join(f"{k}:{hdrs[k]}\n" for k in sorted(hdrs)), signed, payload_hash])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = _h(_h(_h(_h(("AWS4" + secret).encode(), day), region), service), "aws4_request")
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    hdrs["authorization"] = f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, SignedHeaders={signed}, Signature={sig}"
    return hdrs


class AwsError(RuntimeError):
    def __init__(self, status: int, detail: str):
        super().__init__(f"HTTP {status}: {detail}")
        self.status, self.detail = status, detail


def _code(body: bytes) -> str:
    """AWS error code only (<Code>…</Code>) — never echo the whole body (it can carry request ids/paths)."""
    text = body.decode("utf-8", "replace")
    a, b = text.find("<Code>"), text.find("</Code>")
    return text[a + 6:b][:80] if 0 <= a < b else text[:80].replace("\n", " ")


class Aws:
    def __init__(self, region: str, key_id: str, secret: str, endpoint_s3: str | None = None,
                 endpoint_sns: str | None = None, timeout: float = 600):
        self.region, self.key_id, self.secret, self.timeout = region, key_id, secret, timeout
        # Test hooks: plain http endpoints of a local fake
        self.endpoint_s3, self.endpoint_sns = endpoint_s3, endpoint_sns
        self.ctx = ssl.create_default_context()

    def _open(self, req: urllib.request.Request):
        try:
            return urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx if req.full_url.startswith("https") else None)
        except urllib.error.HTTPError as e:
            raise AwsError(e.code, _code(e.read())) from None
        except (urllib.error.URLError, OSError) as e:  # 주소를 못 찾음(버킷 이름·리전 오타) · 연결 실패
            raise AwsError(0, f"연결 실패 {urllib.parse.urlsplit(req.full_url).hostname}: {getattr(e, 'reason', e)}") from None

    def put_object(self, bucket: str, key: str, path: str, content_type: str = "application/octet-stream") -> dict:
        """Single PUT (≤5 GB) of a local file. SSE-S3 requested explicitly; payload hash signed (no streaming)."""
        size = os.path.getsize(path)
        if size > 5 * 1024 ** 3:
            raise AwsError(0, "file over 5 GB — single PUT limit")
        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        payload_hash = digest.hexdigest()
        host = f"{bucket}.s3.{self.region}.amazonaws.com"
        base = self.endpoint_s3 or f"https://{host}"
        path_part = "/" + key
        headers = sign("PUT", host, path_part, {}, {"content-type": content_type, "content-length": str(size),
                                                     "x-amz-server-side-encryption": "AES256"},
                       payload_hash, self.region, "s3", self.key_id, self.secret)
        headers.pop("host")
        with open(path, "rb") as f:
            req = urllib.request.Request(base + quote(path_part, safe="/-_.~"), data=f, method="PUT", headers=headers)
            with self._open(req) as r:
                return {"status": r.status, "etag": (r.headers.get("ETag") or "").strip('"'), "bytes": size, "sha256": payload_hash}

    def sns_publish(self, topic_arn: str, subject: str, message: str) -> dict:
        # 주제가 있는 리전으로 보낸다 (arn:aws:sns:<region>:<account>:<name>) — 버킷과 다른 리전이어도 된다
        parts = topic_arn.split(":")
        region = parts[3] if len(parts) == 6 and parts[3] else self.region
        host = f"sns.{region}.amazonaws.com"
        base = self.endpoint_sns or f"https://{host}"
        body = urllib.parse.urlencode({"Action": "Publish", "Version": "2010-03-31", "TopicArn": topic_arn,
                                       "Subject": subject[:100], "Message": message[:200_000]}).encode()
        headers = sign("POST", host, "/", {}, {"content-type": "application/x-www-form-urlencoded; charset=utf-8"},
                       hashlib.sha256(body).hexdigest(), region, "sns", self.key_id, self.secret)
        headers.pop("host")
        req = urllib.request.Request(base + "/", data=body, method="POST", headers=headers)
        with self._open(req) as r:
            text = r.read().decode("utf-8", "replace")
            a, b = text.find("<MessageId>"), text.find("</MessageId>")
            return {"status": r.status, "messageId": text[a + 11:b] if 0 <= a < b else None}
