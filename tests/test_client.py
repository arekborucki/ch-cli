import shutil
import ssl
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from ch_cli.cli import main
from ch_cli.client import Client, QueryError
from ch_cli.config import Profile

BINARY = b"PAR1\x80\xff\x00"


class FakeClickHouse(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        self._reply(200, b"Ok.\n")

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
        FakeClickHouse.seen.append({"body": body, "params": params, "headers": self.headers})
        if "midstream" in body:
            self._fail_after_rows(clean_end="clean" in body)
            return
        if "slow" in body:
            time.sleep(1)
        if "parquet" in body:
            self._reply(200, BINARY)
            return
        if "boom" in body:
            self.send_response(500)
            self.send_header("X-ClickHouse-Exception-Code", "62")
            self.end_headers()
            self.wfile.write(b"Code: 62. DB::Exception: Syntax error")
            return
        self._reply(200, b"" if "empty" in body else b'{"x":1}\n')

    def _fail_after_rows(self, clean_end):
        # What ClickHouse does when a query fails after the 200 status line is out: the error goes
        # into the body between tagged markers and the chunked stream is left unterminated.
        error = b"Code: 395. DB::Exception: limit reached. (SOME_ERROR)"
        tail = b"__exception__\r\nTAG\r\n" + error + b"\n%d TAG\r\n__exception__\r\n" % len(error)
        payload = b'{"x":1}\n' + tail
        self.wfile.write(
            b"HTTP/1.1 200 OK\r\nX-ClickHouse-Exception-Tag: TAG\r\nTransfer-Encoding: chunked\r\n\r\n"
            + b"%x\r\n" % len(payload)
            + payload
            + b"\r\n"
            + (b"0\r\n\r\n" if clean_end else b"")
        )
        self.close_connection = True

    def _reply(self, status, payload):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def server():
    FakeClickHouse.seen = []
    httpd = HTTPServer(("127.0.0.1", 0), FakeClickHouse)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def client(url):
    return Client(Profile(name="t", url=url, user="u", password="pw", database="db"))


def test_ping(server):
    assert client(server).ping() == "Ok."


def test_query_sends_credentials_in_headers_and_settings_in_params(server):
    assert client(server).query("SELECT 1") == '{"x":1}\n'
    req = FakeClickHouse.seen[0]
    assert req["body"] == "SELECT 1"
    assert req["headers"]["X-ClickHouse-User"] == "u"
    assert req["headers"]["X-ClickHouse-Key"] == "pw"
    assert req["params"]["default_format"] == "JSONEachRow"
    assert req["params"]["database"] == "db"
    assert req["params"]["log_comment"].startswith("ch-cli/")
    assert "pw" not in str(req["params"])


def test_query_error_carries_code(server):
    with pytest.raises(QueryError) as e:
        client(server).query("boom")
    assert e.value.code == "62"
    assert "Syntax error" in str(e.value)


def test_unreachable_server():
    with pytest.raises(QueryError, match="cannot reach"):
        Client(Profile(name="t", url="http://127.0.0.1:9", user="u", password=""), timeout=2).ping()


def test_cli_empty_result_says_no_rows_only_in_human_mode(server, monkeypatch, capsys):
    monkeypatch.setenv("CH_CLI_CONFIG", "/nonexistent")
    assert main(["--url", server, "-H", "sql", "empty"]) == 0
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "(no rows)\n")
    assert main(["--url", server, "sql", "empty"]) == 0
    assert capsys.readouterr() == ("", "")


def test_cli_human_format_and_exit_codes(server, monkeypatch, capsys):
    monkeypatch.setenv("CH_CLI_CONFIG", "/nonexistent")
    assert main(["--url", server, "-H", "sql", "SELECT 1"]) == 0
    assert FakeClickHouse.seen[-1]["params"]["default_format"] == "PrettyCompactMonoBlock"
    assert main(["--url", server, "sql", "boom"]) == 1
    assert "Syntax error" in capsys.readouterr().err


def test_backups_error_adds_hint(server, monkeypatch, capsys):
    monkeypatch.setenv("CH_CLI_CONFIG", "/nonexistent")
    monkeypatch.setattr("ch_cli.commands.backups", lambda limit: "boom")
    assert main(["--url", server, "backups"]) == 1
    assert "hint: backups needs the clickhouse-backup integration tables" in capsys.readouterr().err


@pytest.mark.parametrize("sql", ["midstream", "midstream clean"])
def test_error_after_first_rows_is_an_error_not_a_result(server, sql):
    with pytest.raises(QueryError) as e:
        client(server).query(sql)
    assert e.value.code == "395"
    assert "limit reached" in str(e.value)
    assert "cut off" in str(e.value)
    assert "__exception__" not in str(e.value)


def test_cli_cut_off_result_prints_nothing_and_exits_1(server, monkeypatch, capsys):
    monkeypatch.setenv("CH_CLI_CONFIG", "/nonexistent")
    assert main(["--url", server, "sql", "midstream"]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "limit reached" in out.err


def test_read_timeout_is_a_query_error(server):
    slow = Client(Profile(name="t", url=server, user="u", password=""), timeout=0.2)
    with pytest.raises(QueryError, match="within 0.2 s"):
        slow.query("slow")


def test_cli_timeout_exits_1_without_traceback(server, monkeypatch, capsys):
    monkeypatch.setenv("CH_CLI_CONFIG", "/nonexistent")
    assert main(["--url", server, "--timeout", "0.2", "sql", "slow"]) == 1
    assert "--timeout" in capsys.readouterr().err


def test_cli_binary_format_is_written_unchanged(server, monkeypatch, capfdbinary):
    monkeypatch.setenv("CH_CLI_CONFIG", "/nonexistent")
    assert main(["--url", server, "-f", "Parquet", "sql", "parquet"]) == 0
    assert capfdbinary.readouterr().out == BINARY


def test_cli_params_and_settings_go_to_the_server(server, monkeypatch, capsys):
    monkeypatch.setenv("CH_CLI_CONFIG", "/nonexistent")
    argv = [
        "--url",
        server,
        "sql",
        "SELECT {c:String}",
        "--param",
        "c=it's a=b",
        "--setting",
        "max_execution_time=5",
    ]
    assert main(argv) == 0
    params = FakeClickHouse.seen[-1]["params"]
    assert params["param_c"] == "it's a=b"
    assert params["max_execution_time"] == "5"
    assert FakeClickHouse.seen[-1]["body"] == "SELECT {c:String}"


@pytest.mark.parametrize("flag", ["--param", "--setting"])
@pytest.mark.parametrize("value", ["novalue", "bad name=1", "a;b=1"])
def test_cli_rejects_malformed_pairs(server, monkeypatch, capsys, flag, value):
    monkeypatch.setenv("CH_CLI_CONFIG", "/nonexistent")
    assert main(["--url", server, "sql", "SELECT 1", flag, value]) == 2
    assert FakeClickHouse.seen == []


@pytest.fixture
def tls_server(tmp_path):
    """The fake server over HTTPS, with a certificate signed by a throwaway private CA."""
    if not shutil.which("openssl"):
        pytest.skip("openssl not available")

    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=tmp_path, check=True, capture_output=True)

    # Python 3.13's OpenSSL rejects a CA without basicConstraints/keyUsage, so set them explicitly.
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=test CA",
            "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign",
            "-keyout", "ca.key", "-out", "ca.crt")  # fmt: skip
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=server", "-keyout", "server.key",
            "-out", "server.csr")  # fmt: skip
    (tmp_path / "san.cnf").write_text("subjectAltName=IP:127.0.0.1\n")
    openssl("x509", "-req", "-in", "server.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial",
            "-days", "1", "-extfile", "san.cnf", "-out", "server.crt")  # fmt: skip

    FakeClickHouse.seen = []
    httpd = HTTPServer(("127.0.0.1", 0), FakeClickHouse)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "server.crt", tmp_path / "server.key")
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"https://127.0.0.1:{httpd.server_port}", str(tmp_path / "ca.crt")
    httpd.shutdown()


def test_https_with_private_ca(tls_server):
    url, ca = tls_server
    profile = Profile(name="t", url=url, user="u", password="pw", ca_file=ca)
    assert Client(profile, timeout=5).ping() == "Ok."


def test_https_private_ca_without_ca_file_fails_with_hint(tls_server):
    url, _ = tls_server
    with pytest.raises(QueryError, match="(?s)certificate verify failed.*hint: .*ca_file"):
        Client(Profile(name="t", url=url, user="u", password="pw"), timeout=5).ping()


def test_cli_ca_file_flag(tls_server, monkeypatch, capsys):
    url, ca = tls_server
    monkeypatch.setenv("CH_CLI_CONFIG", "/nonexistent")
    assert main(["--url", url, "--ca-file", ca, "ping"]) == 0
    assert capsys.readouterr().out == "Ok.\n"
