"""Minimal S3-compatible client (AWS Signature V4), stdlib only.

Cloudflare R2: endpoint https://<account-id>.r2.cloudflarestorage.com, region "auto",
path-style. AWS S3: regional endpoint https://s3.<region>.amazonaws.com, region such as
us-west-2 or us-east-1, virtual-hosted-style (bucket in the Host, key as the URI).

DX8_S3_ADDRESSING_STYLE (auto, virtual, path). auto uses virtual-hosted-style for
standard *.amazonaws.com endpoints when the bucket is one DNS label with no dots, and
path-style for R2, custom hosts, IP addresses, and local endpoints.
"""
import datetime
import hashlib
import hmac
import http.client
import ipaddress
import re
import urllib.parse
import xml.etree.ElementTree as ET

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_STYLES = ("auto", "virtual", "path")
_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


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


def canonical_request(method, canonical_uri, query, headers, payload_hash):
    """Return (canonical_request, signed_headers). headers: every one of them is signed."""
    h = {k.lower(): " ".join(str(v).split()) for k, v in headers.items()}
    names = sorted(h)
    canon_headers = "".join("%s:%s\n" % (n, h[n]) for n in names)
    signed = ";".join(names)
    # Canonical headers already end in \n; the SigV4 template adds one more before SignedHeaders.
    creq = "\n".join([method, canonical_uri, query, canon_headers, signed, payload_hash])
    return creq, signed


def signature(method, canonical_uri, query, headers, payload_hash, secret, region, service, amzdate):
    """Return (signature_hex, signed_headers, scope). headers: dict (all of them are signed)."""
    creq, signed = canonical_request(method, canonical_uri, query, headers, payload_hash)
    datestamp = amzdate[:8]
    scope = "%s/%s/%s/aws4_request" % (datestamp, region, service)
    sts = "\n".join(["AWS4-HMAC-SHA256", amzdate, scope, hashlib.sha256(creq.encode()).hexdigest()])
    k = _hmac(("AWS4" + secret).encode(), datestamp)
    for part in (region, service, "aws4_request"):
        k = _hmac(k, part)
    return hmac.new(k, sts.encode(), hashlib.sha256).hexdigest(), signed, scope


def _is_ip(hostname):
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        return False


def _dns_label(label):
    return bool(label) and bool(_LABEL.match(label))


def virtual_host_bucket(bucket, allow_dots):
    """True when bucket can sit in a Host name. auto forbids dots (TLS wildcard / path-style fallback)."""
    if not bucket or not isinstance(bucket, str) or len(bucket) < 3 or len(bucket) > 63:
        return False
    if not allow_dots:
        return "." not in bucket and _dns_label(bucket)
    return all(_dns_label(part) for part in bucket.split("."))


def aws_api_endpoint(hostname):
    """Standard AWS S3 API hosts (*.amazonaws.com). Not R2, not *.amazonaws.com.cn, not IPs."""
    host = (hostname or "").lower().rstrip(".")
    if not host or _is_ip(host):
        return False
    return host == "amazonaws.com" or host.endswith(".amazonaws.com")


def resolve_addressing(style, hostname, bucket):
    """Return 'virtual' or 'path'. style is auto, virtual, or path."""
    style = (style or "auto").strip().lower()
    if style not in _STYLES:
        raise ValueError("addressing style must be auto, virtual, or path (got %r)" % style)
    if style == "path":
        return "path"
    if style == "auto":
        if aws_api_endpoint(hostname) and virtual_host_bucket(bucket, allow_dots=False):
            return "virtual"
        return "path"
    if _is_ip(hostname):
        raise ValueError("virtual-hosted-style cannot be used with an IP endpoint (%s)" % hostname)
    if not virtual_host_bucket(bucket, allow_dots=True):
        raise ValueError("bucket %r cannot be used as a virtual-hosted DNS name" % bucket)
    return "virtual"


def format_host(hostname, port, scheme):
    """Host header value. Default ports (80, 443) are omitted, as SigV4 requires."""
    shown = "[%s]" % hostname if ":" in hostname else hostname
    default = 443 if scheme == "https" else 80
    if port and int(port) != default:
        return "%s:%s" % (shown, int(port))
    return shown


class S3Client:
    def __init__(self, endpoint, bucket, access_key, secret_key, region="auto", timeout=60, addressing="auto"):
        u = urllib.parse.urlparse(endpoint)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("bad endpoint %r" % endpoint)
        self.scheme = u.scheme
        self.hostname = u.hostname  # lowercase, no brackets, no port
        self.port = u.port
        self.base = (u.path or "").rstrip("/")
        self.bucket = bucket
        self.ak, self.sk = access_key, secret_key
        self.region = ((region or "auto").strip().lower()) or "auto"
        self.addressing = ((addressing or "auto").strip().lower()) or "auto"
        self.style = resolve_addressing(self.addressing, self.hostname, self.bucket)
        self.timeout = timeout
        # Kept for callers that read the endpoint host. Virtual requests connect to request_host.
        self.host = format_host(self.hostname, self.port, self.scheme)

    def _conn_port(self):
        default = 443 if self.scheme == "https" else 80
        if self.port in (None, default):
            return None
        return int(self.port)

    def _target_host(self):
        """Hostname to connect to (no port, no brackets). Virtual-hosted puts the bucket here."""
        if self.style == "virtual":
            return "%s.%s" % (self.bucket, self.hostname)
        return self.hostname

    def _canonical_uri(self, key):
        key = key or ""
        if self.style == "virtual":
            path = self.base
            if key:
                path += "/" + key
            if not path.startswith("/"):
                path = "/" + path if path else "/"
        else:
            path = self.base + "/" + self.bucket
            if key:
                path += "/" + key
            if not path.startswith("/"):
                path = "/" + path
        return quote_path(path)

    def prepare(self, method, key="", body=b"", headers=None, query=None, now=None):
        """Signed request, no I/O. Host, URI, query, and Authorization match what request() sends."""
        body = body or b""
        tcp_host = self._target_host()
        port = self._conn_port()
        host_header = format_host(tcp_host, self.port, self.scheme)
        uri = self._canonical_uri(key)
        q = canonical_query(query or {})
        amzdate = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
        phash = hashlib.sha256(body).hexdigest() if body else EMPTY_SHA256
        signed_hdrs = {"host": host_header, "x-amz-content-sha256": phash, "x-amz-date": amzdate}
        signed_hdrs.update({k.lower(): v for k, v in (headers or {}).items()})
        sig, signed, scope = signature(method, uri, q, signed_hdrs, phash, self.sk, self.region, "s3", amzdate)
        creq, _ = canonical_request(method, uri, q, signed_hdrs, phash)
        wire = dict(signed_hdrs)
        wire["authorization"] = "AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s" % (self.ak, scope, signed, sig)
        wire["content-length"] = str(len(body))
        return {
            "method": method,
            "scheme": self.scheme,
            "addressing": self.style,
            "region": self.region,
            "hostname": tcp_host,
            "port": port,
            "host": host_header,
            "uri": uri,
            "query": q,
            "target": uri + ("?" + q if q else ""),
            "url": "%s://%s%s%s" % (self.scheme, host_header, uri, ("?" + q if q else "")),
            "headers": wire,
            "body": body,
            "payload_hash": phash,
            "signed_headers": signed,
            "scope": scope,
            "canonical_request": creq,
            "signature": sig,
        }

    def request(self, method, key="", body=b"", headers=None, query=None, now=None):
        prep = self.prepare(method, key, body, headers, query, now)
        cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        if prep["port"]:
            conn = cls(prep["hostname"], prep["port"], timeout=self.timeout)
        else:
            conn = cls(prep["hostname"], timeout=self.timeout)
        try:
            conn.request(prep["method"], prep["target"], body=prep["body"] if prep["body"] else None, headers=prep["headers"])
            r = conn.getresponse()
            data = r.read()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, data
        except (OSError, http.client.HTTPException) as e:
            raise NetworkError("%s %s: %s" % (method, key or "/", e))
        finally:
            conn.close()

    def put(self, key, data, content_type="application/octet-stream", if_none_match=False):
        """PUT an object. Returns 'created' or 'exists'.

        if_none_match sends If-None-Match: * and signs it. AWS S3 and Cloudflare R2 both
        return 412 Precondition Failed when the key already exists; that is 'exists', not
        an error, and it is not retried. A 409 ConditionalRequestConflict (AWS documents
        this as a race during a conditional PUT) is raised so the caller can retry.
        """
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
            try:
                root = ET.fromstring(b)
            except ET.ParseError as e:
                raise S3Error(st, "LIST xml: %s" % e)
            ns = root.tag.split("}")[0] + "}" if root.tag.startswith("{") else ""
            for c in root.findall(ns + "Contents"):
                key_el = c.find(ns + "Key")
                size_el = c.find(ns + "Size")
                if key_el is None or key_el.text is None or size_el is None or size_el.text is None:
                    raise S3Error(st, "LIST missing Key or Size")
                yield key_el.text, int(size_el.text)
            if (root.findtext(ns + "IsTruncated") or "").lower() != "true":
                return
            token = root.findtext(ns + "NextContinuationToken")
            if not token:
                return
