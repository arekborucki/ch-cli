# ch-cli

Small CLI for ClickHouse diagnostics over the HTTP interface: health, tables, replication, merges, mutations and slow queries, in one command each. No dependencies beyond the Python standard library.

## Install

```bash
uv tool install git+https://github.com/arekborucki/ch-cli
# or
pipx install git+https://github.com/arekborucki/ch-cli
```

Python 3.11+.

## Configure

Profiles live in `~/.config/ch-cli/config.toml` (`CH_CLI_CONFIG` overrides the path). See [examples/config.toml](examples/config.toml).

```toml
default = "prod"

[profiles.prod]
url = "http://clickhouse.example.internal:8123"
user = "readonly"
password_env = "CH_PROD_PASSWORD"   # or password_cmd = "<command that prints it>"
```

Passwords are never read from the file: a `password` key is rejected. Precedence for each value is flag, then environment, then profile:

| Value | Flag | Environment |
|---|---|---|
| profile | `-p, --profile` | `CH_PROFILE` |
| URL | `--url` | `CH_URL` |
| user | `--user` | `CH_USER` |
| password | | `CH_PASSWORD`, then `password_env`, then `password_cmd` |
| database | | `CH_DATABASE` |
| CA bundle | `--ca-file` | `CH_CA_FILE` |

`password_cmd` runs with the environment of the shell that started ch-cli. If the command needs a variable (an AWS profile for `kubectl`, a vault address), set it inside the command, e.g. `password_cmd = "AWS_PROFILE=ops kubectl ... | base64 -d"`, so it works from cron, CI and other tools as well.

For an `https://` URL the server certificate is verified against the system trust store. When it is signed by a private CA, point `ca_file` in the profile (or `--ca-file` / `CH_CA_FILE`) at that CA's PEM file; `~` is expanded, and then only that file is trusted for the profile. There is no option to turn verification off.

```toml
[profiles.tls]
url = "https://clickhouse.example.internal:8443"
user = "readonly"
password_env = "CH_PROD_PASSWORD"
ca_file = "~/.config/ch-cli/clickhouse-ca.crt"
```

Credentials are sent in the `X-ClickHouse-User` / `X-ClickHouse-Key` headers, not in the URL. Every query carries `log_comment = 'ch-cli/<version>'`, so it can be found in `system.query_log`.

Use a read-only user. A profile with `readonly = 2` still lets ch-cli set `log_comment`; fixed limits (`max_execution_time`, `max_result_rows`, `max_memory_usage`) are best enforced with `const` constraints, because `0` means unlimited and passes a `max` constraint.

## Commands

| Command | Shows |
|---|---|
| `ping` | whether the server answers (no auth) |
| `profiles` | configured profiles, `*` marks the default |
| `health` | version, uptime, readonly replicas, max replica delay, disk used %, pending/failing mutations, merges, running queries |
| `tables [-d DB] [-n N]` | tables by size: engine, rows, size, parts, last write, TTL |
| `fields TABLE` | columns: type, default, codec, compressed/uncompressed size, ratio, sorting key |
| `disk` | free/total/used % per disk |
| `fresh TABLE --ts COL [-w 5m] [--lookback 1d]` | newest row, lag in seconds, rows in the window: is data still arriving? Scans only `--lookback` |
| `replicas [--problems] [--min-delay 60]` | replication state per replicated table; `--problems` keeps readonly, expired, delayed or queue > 100 |
| `mutations [--all] [-n N]` | unfinished mutations (or recent ones) with the last failure |
| `merges` | running merges with progress and size |
| `slow [--since 1h] [--min-ms 1000] [-n N]` | slowest queries from `system.query_log` |
| `backups [--actions] [-n N]` | [clickhouse-backup](https://github.com/Altinity/clickhouse-backup) backups (full/increment, age, size, base) or recent runs with status and error |
| `sql [QUERY] [--param NAME=VALUE] [--setting NAME=VALUE]` | any query; reads stdin when omitted or `-` |

`disk`, `replicas`, `mutations`, `merges` and `slow` take `-c CLUSTER` to read every replica through `clusterAllReplicas` (a `host` column tells them apart). Without `-c` only the server behind the URL answers, which on a load-balanced service is a random replica, so use `-c` for `slow` and `mutations` on replicated clusters. `health` and `tables` always report the server that receives the query.

`backups` reads the integration tables (`system.backup_list`, `system.backup_actions`) that clickhouse-backup creates in server mode. They proxy its REST API, so they answer only on the server running the sidecar; behind a load balancer, retry or use `--url` for that server.

`sql --param` fills `{name:Type}` placeholders on the server, so values need no quoting or escaping in the shell:

```bash
ch-cli -p prod sql "SELECT count() FROM logs WHERE cluster = {c:String} AND ts > now() - INTERVAL {h:UInt32} HOUR" \
  --param c=mongodb-prod --param h=6
```

`sql --setting` passes a ClickHouse setting for that query (`--setting max_execution_time=30`). A read-only user can only change what its profile allows.

With `-H`, an empty result prints `(no rows)` on stderr; the default JSON output stays empty.

`--print-sql` prints the generated query instead of running it. Table and column names are validated and quoted, so they cannot inject SQL.

## Usage

```bash
ch-cli ping
ch-cli -p prod -H health
ch-cli -p prod -H tables -d analytics
ch-cli -p prod -H fields analytics.events
ch-cli -p prod -H fresh analytics.events --ts received_at -w 10m
ch-cli -p prod -H replicas -c main --problems
ch-cli -p prod -H slow --since 24h --min-ms 5000
ch-cli -p prod sql "SELECT version()" | jq
echo "SELECT 1" | ch-cli -p prod sql
ch-cli --print-sql slow
```

Output is `JSONEachRow` by default (one JSON object per line, easy to pipe into `jq`), `-H` prints a table, and `-f` takes any ClickHouse output format.

The result is written as the server sent it, so binary formats work: `ch-cli -f Parquet sql "..." > out.parquet`.

A query that fails after the server started sending rows (a time or memory limit reached halfway, for example) prints the server's error and exits `1`; the partial result is not printed. The same goes for a response that does not arrive within `--timeout`.

Exit codes: `0` success, `1` server or connection error (message on stderr), `2` configuration or argument error.

## License

Apache-2.0, see [LICENSE](LICENSE).

## Development

```bash
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
```
