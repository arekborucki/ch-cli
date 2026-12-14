"""Minimal ClickHouse HTTP client: one POST per query, formatting done by the server."""

from __future__ import annotations

import http.client
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request

from ch_cli import __version__
from ch_cli.config import Profile


class QueryError(Exception):
    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


def _exception_block(data: bytes, tag: str | None) -> str | None:
    """The server's error text when it failed after the 200 status line was already sent.

    ClickHouse then appends `__exception__\r\n<tag>\r\n<message>\n<length> <tag>\r\n__exception__\r\n`
    to the body, with the random tag announced in the X-ClickHouse-Exception-Tag header.
    """
    if not tag:
        return None
    marker = b"__exception__\r\n" + tag.encode() + b"\r\n"
    start = data.find(marker)
    if start < 0:
        return None
    message = data[start + len(marker) :]
    message = re.sub(rb"\n\d+ " + re.escape(tag.encode()) + rb"\r\n__exception__\r\n$", b"", message)
    return message.decode(errors="replace").strip()


def _cut_off(received: bytes, tag: str | None) -> QueryError:
    reason = _exception_block(received, tag) or "the connection closed before the end of the response"
    code = m.group(1) if (m := re.match(r"Code: (\d+)", reason)) else None
    return QueryError(f"{reason}\nresult cut off after {len(received)} bytes; nothing was printed", code)


class Client:
    def __init__(self, profile: Profile, timeout: float = 130.0):
        self.profile = profile
        self.timeout = timeout
        # With ca_file only that bundle is trusted, not the system store; without it urllib's default applies.
        self._tls = ssl.create_default_context(cafile=profile.ca_file) if profile.ca_file else None

    def request(self, path: str, body: bytes | None = None, params: dict | None = None) -> bytes:
        query = urllib.parse.urlencode(params or {})
        url = f"{self.profile.url}{path}" + (f"?{query}" if query else "")
        req = urllib.request.Request(url, data=body, method="POST" if body is not None else "GET")
        # Credentials go in headers, never in the URL (proxies and server logs record URLs).
        req.add_header("X-ClickHouse-User", self.profile.user)
        if self.profile.password:
            req.add_header("X-ClickHouse-Key", self.profile.password)
        req.add_header("User-Agent", f"ch-cli/{__version__}")
        timed_out = QueryError(f"no answer from {self.profile.url} within {self.timeout:g} s (see --timeout)")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._tls) as resp:
                tag = resp.headers.get("X-ClickHouse-Exception-Tag")
                try:
                    data = resp.read()
                except http.client.IncompleteRead as e:
                    # A query that fails after the first block was sent: the status is already 200,
                    # so the server reports the error in the body and breaks the chunked stream.
                    raise _cut_off(e.partial, tag) from None
                if _exception_block(data, tag):
                    raise _cut_off(data, tag)
                return data
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace").strip()
            raise QueryError(text, e.headers.get("X-ClickHouse-Exception-Code")) from None
        except urllib.error.URLError as e:
            if isinstance(e.reason, TimeoutError):
                raise timed_out from None
            hint = ""
            if isinstance(e.reason, ssl.SSLCertVerificationError) and not self.profile.ca_file:
                hint = "\nhint: for a certificate signed by a private CA set ca_file, CH_CA_FILE or --ca-file"
            raise QueryError(f"cannot reach {self.profile.url}: {e.reason}{hint}") from None
        except TimeoutError:
            raise timed_out from None
        except (http.client.HTTPException, ConnectionError) as e:
            raise QueryError(f"connection to {self.profile.url} broke: {e!r}") from None

    def ping(self) -> str:
        return self.request("/ping").decode().strip()

    def query_bytes(
        self,
        sql: str,
        fmt: str = "JSONEachRow",
        settings: dict | None = None,
        query_params: dict | None = None,
    ) -> bytes:
        """Run a query and return the body as the server sent it (binary formats included)."""
        params = {"default_format": fmt, "log_comment": f"ch-cli/{__version__}"}
        if self.profile.database:
            params["database"] = self.profile.database
        params.update(settings or {})
        # `{name:Type}` placeholders in the SQL are filled by the server from `param_<name>`.
        params.update({f"param_{name}": value for name, value in (query_params or {}).items()})
        return self.request("/", body=sql.encode(), params=params)

    def query(self, sql: str, fmt: str = "JSONEachRow", settings: dict | None = None) -> str:
        return self.query_bytes(sql, fmt, settings).decode()
