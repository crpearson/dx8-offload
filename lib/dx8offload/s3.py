"""Minimal S3-compatible client (AWS Signature V4), stdlib only.

Works with Cloudflare R2 (endpoint https://<account>.r2.cloudflarestorage.com, region "auto"),
AWS S3, Backblaze B2, MinIO. Path-style addressing: <endpoint>/<bucket>/<key>.
"""
import datetime
import hashlib
import hmac
import http.client
import urllib.parse
import xml.etree.ElementTree as ET

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class S3Error(Exception):
    def __init__(self, status, msg=""):
        Exception.__init__(self, "HTTP %s %s" % (status, msg))
        self.status = status


class NetworkError(Exception):
    pass


def _hmac(key, msg):
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def quote_path(p):
    return urllib.parse.quote(p, safe="/~")


def canonical_query(params):
    items = sorted((urllib.parse.quote(str(k), safe="~"), urllib.parse.quote(str(v), safe="~")) for k, v in params.items())
    return "&".join("%s=%s" % kv for kv in items)


def signature(method, canonical_uri, query, headers, payload_hash, secret, region, service, amzdate):
    """Return (signature_hex, signed_headers, scope). headers: dict (all of them are signed)."""
    h = {k.lower(): " ".join(str(v).split()) for k, v in headers.items()}
    names = sorted(h)
    canon_headers = "".join("%s:%s\n" % (n, h[n]) for n in names)
    signed = ";".join(names)
    creq = "\n".join([method, canonical_uri, query, canon_headers, signed, payload_hash])
    datestamp = amzdate[:8]
    scope = "%s/%s/%s/aws4_request" % (datestamp, region, service)
    sts = "\n".join(["AWS4-HMAC-SHA256", amzdate, scope, hashlib.sha256(creq.encode()).hexdigest()])
    k = _hmac(("AWS4" + secret).encode(), datestamp)
    for part in (region, service, "aws4_request"):
        k = _hmac(k, part)
    return hmac.new(k, sts.encode(), hashlib.sha256).hexdigest(), signed, scope


class S3Client:
    def __init__(self, endpoint, bucket, access_key, secret_key, region="auto", timeout=60):
        u = urllib.parse.urlparse(endpoint)
        if u.scheme not in ("http", "https") or not u.netloc:
            raise ValueError("bad endpoint %r" % endpoint)
        self.scheme, self.host = u.scheme, u.netloc
        self.base = u.path.rstrip("/")
        self.bucket, self.ak, self.sk = bucket, access_key, secret_key
        self.region, self.timeout = region, timeout

    def request(self, method, key="", body=b"", headers=None, query=None, now=None):
        body = body or b""
        path = "%s/%s" % (self.base, self.bucket)
        if key:
            path += "/" + key
        uri = quote_path(path)
        q = canonical_query(query or {})
        amzdate = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
        phash = hashlib.sha256(body).hexdigest() if body else EMPTY_SHA256
        hdr = {"host": self.host, "x-amz-content-sha256": phash, "x-amz-date": amzdate}
        hdr.update({k.lower(): v for k, v in (headers or {}).items()})
        sig, signed, scope = signature(method, uri, q, hdr, phash, self.sk, self.region, "s3", amzdate)
        hdr["authorization"] = "AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s" % (self.ak, scope, signed, sig)
        hdr["content-length"] = str(len(body))
        cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        conn = cls(self.host, timeout=self.timeout)
        try:
            conn.request(method, uri + ("?" + q if q else ""), body=body if body else None, headers=hdr)
            r = conn.getresponse()
            data = r.read()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, data
        except (OSError, http.client.HTTPException) as e:
            raise NetworkError("%s %s: %s" % (method, key or "/", e))
        finally:
            conn.close()

    def put(self, key, data, content_type="application/octet-stream", if_none_match=False):
        """PUT an object. Returns 'created' or 'exists' (412 on If-None-Match). Raises S3Error otherwise."""
        h = {"content-type": content_type}
        if if_none_match:
            h["if-none-match"] = "*"
        st, _, b = self.request("PUT", key, data, h)
        if st in (200, 201, 204):
            return "created"
        if st == 412 and if_none_match:
            return "exists"
        raise S3Error(st, b[:300].decode("utf-8", "replace"))

    def head(self, key):
        st, h, _ = self.request("HEAD", key)
        if st == 200:
            return h
        if st == 404:
            return None
        raise S3Error(st, "HEAD " + key)

    def get(self, key):
        st, _, b = self.request("GET", key)
        if st == 200:
            return b
        raise S3Error(st, "GET %s %s" % (key, b[:200].decode("utf-8", "replace")))

    def list(self, prefix=""):
        """Yield (key, size) for all objects under prefix (ListObjectsV2, paginated)."""
        token = None
        while True:
            q = {"list-type": "2", "prefix": prefix}
            if token:
                q["continuation-token"] = token
            st, _, b = self.request("GET", "", query=q)
            if st != 200:
                raise S3Error(st, "LIST " + prefix + " " + b[:200].decode("utf-8", "replace"))
            root = ET.fromstring(b)
            ns = root.tag.split("}")[0] + "}" if root.tag.startswith("{") else ""
            for c in root.findall(ns + "Contents"):
                yield c.find(ns + "Key").text, int(c.find(ns + "Size").text)
            if (root.findtext(ns + "IsTruncated") or "").lower() == "true":
                token = root.findtext(ns + "NextContinuationToken")
            else:
                return
