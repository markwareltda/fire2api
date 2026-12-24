<div align="center">

<img src="app/assets/fire2api-logo.svg" alt="Logo Fire2API" width="72">
<h1>Fire2API</h1>

<p><strong>Turn parameterized Firebird commands into authenticated HTTP APIs, without building a custom backend.</strong></p>

<img src="docs/assets/fire2api-security.png" alt="Fire2API secure API gateway" width="100%">

<p>
  <a href="https://fire2api.com/">Website</a>
  &nbsp;•&nbsp;
  <a href="https://fire2api.com/docs">Documentation</a>
</p>

</div>

Fire2API is an open-source FastAPI and NiceGUI application for exposing approved Firebird 3, 4, or 5 operations as secure HTTP endpoints. One instance connects to one external Firebird database, while a local SQLite metastore holds routes, parameter definitions, Access Keys, execution history, idempotency state, and administrative audit records.

## Key Capabilities

- Publish dynamic `GET`, `POST`, `PUT`, `PATCH`, and `DELETE` endpoints without maintaining a separate application for each integration.
- Configure routes in a responsive NiceGUI and Tailwind panel. The CodeMirror editor detects SQL binds and path placeholders. Review the typed parameters and save the complete route in one transaction.
- Accept typed `path`, `query`, and flat JSON `body` parameters while binding values through the Firebird driver.
- Enforce method-aware SQL rules that reject DDL, multiple statements, transaction control, and `EXECUTE BLOCK`.
- Separate administrative authentication from consumer Access Keys; only SHA-256 hashes and key prefixes are stored.
- Execute reads and writes in explicit transactions, with rollback for administrative tests, errors, and cancellation.
- Support optional 24-hour write idempotency, execution history, cancellation, rate limiting, and content-safe auditing.
- Generate OpenAPI documentation for public system endpoints and active dynamic routes while keeping the Admin API hidden.

## Quick Start

Fire2API expects an existing Firebird server that is reachable from the host or container. Use a dedicated Firebird account with only the permissions required by the routes you plan to expose.

### Docker Compose (recommended)

Requirements:

- Docker Engine or Docker Desktop with Docker Compose v2.
- Network access to a Firebird 3, 4, or 5 server.

#### 1. Create the environment file

[`docker-compose.yml`](docker-compose.yml) reads `stack.env`. The repository contains a [public template](stack.env). Use a private deployment copy outside Git or supply the values in [Portainer](#portainer-on-docker-standalone). Never commit credentials.

Generate an administrative key.

On Windows PowerShell:

```powershell
$bytes = New-Object byte[] 48
$rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
$rng.GetBytes($bytes)
[Convert]::ToBase64String($bytes)
$rng.Dispose()
```

On Linux:

```bash
openssl rand -base64 48
```

Set the following values in the deployment's private `stack.env`.

| Variable | Purpose |
|---|---|
| `HOST` | Host interface for the published Docker port, or the Python listen address when running natively. Defaults to `127.0.0.1`. |
| `PORT` | Application and published port. Defaults to `8000`. |
| `ADMIN_API_KEY` | Administrative secret with at least 32 characters. The public placeholder is rejected at startup. |
| `FIREBIRD_HOST` / `FIREBIRD_PORT` | Address of the Firebird server. |
| `FIREBIRD_DB_PATH` | Server-side database path or alias. |
| `FIREBIRD_USER` / `FIREBIRD_PASSWORD` | Least-privilege Firebird account. |
| `FIREBIRD_CHARSET` | Connection character set; defaults to `UTF8`. |
| `FIREBIRD_POOL_SIZE` / `FIREBIRD_MAX_OVERFLOW` | Up to 8 reusable connections plus 16 temporary connections by default. Budget for health checks as well as workers. |

The panel and API share one origin. Fire2API sends no CORS permissions for other origins. If a browser client needs cross-origin access, configure an explicit origin allowlist at the HTTPS proxy.

Five settings control execution and authentication limits.

| Variable | Default | Effect |
|---|---:|---|
| `QUERY_MAX_CONCURRENCY_GLOBAL` | 8 | Maximum simultaneous queries, capped by the Firebird pool size plus overflow. |
| `QUERY_MAX_CONCURRENCY_PER_TOKEN` | 2 | Maximum simultaneous queries for one Access Key. |
| `QUERY_MAX_ROWS_HARD` | 10000 | Maximum rows returned by one query. |
| `QUERY_FETCH_CHUNK_SIZE` | 200 | Maximum rows fetched per batch. |
| `AUTH_RATE_LIMIT_ATTEMPTS` | 10 | Failed attempts in 60 seconds before a 5-minute lockout. |

A query waits up to 300 ms for capacity (HTTP 429). Execution has a 60-second deadline (HTTP 504). A client disconnect triggers cancellation. A worker keeps its slot until it finishes, even if the driver cannot stop immediately.

Firebird transactions use snapshot isolation and wait up to five seconds for a conflicting lock. GET runs read-only. On Firebird 4 and 5 with a compatible client, the driver also sets a native statement timeout. On Firebird 3 the application deadline and native cancellation still apply. Pool checkout waits up to two seconds for an available connection. Network delays and server cleanup can outlast a request. [Firebird timeout behavior](https://www.firebirdsql.org/file/documentation/chunk/en/refdocs/fblangref50/fblangref50-management-timeouts.html).

Idle pooled attachments are expected. To investigate a suspected leak, check `MON$TRANSACTIONS` and `MON$STATEMENTS` from a separate monitoring connection. Refresh the monitoring transaction between samples. The application closes cursors, rolls back reads and failed work, and discards a connection if transaction finalization fails. A timeout during commit leaves the write outcome uncertain. Reconcile it before retrying.

Fire2API keeps the last 500 finished executions, limits request bodies to 1 MiB and expires admin sessions after 30 minutes.

#### 2. Build and start Fire2API

From the deployment directory, use [`--env-file stack.env`](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/) so Compose reads `HOST` and `PORT` for the port mapping. Shell variables override the file. The container always listens on `0.0.0.0` internally.

```bash
docker compose --env-file stack.env up -d
docker compose ps
docker compose logs -f app
```

Press `Ctrl+C` to leave the log stream. The `app` service builds `fire2api:local` from the checked-out source and stores the SQLite metastore in the `fire2api-data` named volume.

**Direct LAN access** works without a reverse proxy on a trusted private network. Choose the interface in your private `stack.env`, then rerun the Compose command.

| Setting | Reachability |
|---|---|
| `HOST=127.0.0.1` | Local host only. Suitable for a reverse proxy running on that host. |
| `HOST=192.168.1.30` | Example LAN address assigned to the Docker host. Clients use `http://192.168.1.30:8000/`. |
| `HOST=0.0.0.0` | All IPv4 interfaces, including any public interface. Restrict incoming traffic to the intended subnet at the network boundary. |

Plain HTTP carries credentials and data unencrypted. Prefer HTTPS even on shared internal networks. Never publish the HTTP port directly to the Internet. Check how your platform handles [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/).

#### 3. Verify the service

Replace `8000` with your configured `PORT`. For a specific LAN binding, replace `localhost` with that host IP.

- Admin panel: `http://localhost:8000/`
- Service health: `http://localhost:8000/health`
- Interactive API documentation: `http://localhost:8000/docs`

`GET /health` is the single health probe, including for Docker. It returns HTTP 200 (`healthy`) when SQLite responds, its Alembic revision matches the current head and Firebird responds. Otherwise it returns HTTP 503 (`unhealthy`). Both responses include `version`, boolean `checks` and the names of failed checks in `errors`. Update existing probes to this path before upgrading.

### Portainer on Docker Standalone

1. Build the image from the project root on the Docker host managed by Portainer with `docker build -t fire2api:local .`.
2. In [Portainer](https://docs.portainer.io/user/docker/stacks/add), open **Stacks → Add stack → Web editor** and paste [`docker-compose.yml`](docker-compose.yml).
3. In the editor, remove `build: .` and set `pull_policy: never` to use the local image.
4. Under **Environment variables**, choose **Load variables from .env file** and import [`stack.env`](stack.env). Replace the example admin key and Firebird settings in Portainer before deploying. Portainer supplies the stack's configured values to the container through `stack.env`.
5. Select **Deploy the stack** and check `/health` on the configured port from the Docker host.

### Native Python

Native installations require Python 3.11, 3.12, or 3.13 and the Firebird client library (`fbclient`) available to the process.

#### Windows PowerShell

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements-runtime.txt
Copy-Item stack.env .env
```

Generate an administrative key with the PowerShell command shown in the Docker section, place it in `.env`, and configure the Firebird connection. Then run `python main.py`.

#### Linux

Install the Firebird client package for your distribution first. On Debian and Ubuntu, the package is commonly available as `libfbclient2`.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements-runtime.txt
cp stack.env .env
```

Generate an administrative key with `openssl rand -base64 48`, place it in `.env`, and configure the Firebird connection. Then run `python main.py`.

For development and repository checks, install `requirements.txt` instead. It includes the runtime packages plus the test, type-checking, linting, and audit tools. The development lock includes `requirements-runtime.txt` so both environments share the same runtime versions.

### Testing Firebird transactions

Run `python -m pytest --cov --cov-report=term-missing` for the standard suite. To include the real engine tests, set the test-only environment variable `FIRE2API_TEST_FBCLIENT` to the full path of an embedded Firebird 3, 4 or 5 client library with the corresponding engine plugin. Run one client version per Python process.

```powershell
$env:FIRE2API_TEST_FBCLIENT = 'C:\Firebird-embedded\fbclient.dll'
python -m pytest -q tests/test_firebird_integration.py
```

The fixture creates a disposable database in the test directory with remote providers disabled. It checks the HTTP methods, idempotency, administrative rollback, lock contention, cancellation, pool reuse and the Firebird monitoring tables. These tests do not simulate network outages.

### Static website

The [public site](lp/index.html) includes a Portuguese and English home page, an interactive SQL-to-JSON example, guides, searchable documentation and a UUID generator. Build and preview it with the Python standard library from the repository root.

```bash
python lp/build.py
python -m http.server 8080 --bind 127.0.0.1 --directory lp/out
```

Open [the preview](http://127.0.0.1:8080/). Edit files under `lp/` and rebuild. The build checks internal links and anchors before replacing `lp/out/`. Register new pages in `lp/sitemap.xml` and new public assets in `lp/build.py`. In **Settings → Pages → Build and deployment**, select **GitHub Actions**. The [Pages workflow](.github/workflows/pages.yml) publishes only `lp/out/` on pushes to `main`. Directory indexes preserve deep links under `/fire2api/`.

### Versioning releases

Run the standalone versioning helper from the repository root with a completely clean Git working tree:

```bash
python version.py --major
python version.py --minor
python version.py --patch
python version.py 1.2.3
```

The options are mutually exclusive. The helper updates `[project].version` in `pyproject.toml`, creates a commit named `vX.Y.Z`, and adds the local tag `vX.Y.Z`. It does not push the commit or tag. The application reads this same value at startup for `/health`, OpenAPI, and the admin panel, including when running from the Docker image.

## Updating

The SQLite metastore contains route definitions, Access Keys, execution state, and audit records. Back it up before every update using a SQLite-consistent backup procedure, or stop the service before backing up the named volume.

When upgrading from the old `fire2api` service, stop it with `docker compose down` before replacing the Compose file. The new `app` service reuses the same port and named volume.

Keep your private `stack.env` when replacing the source. If upgrading from the previous Compose setup, copy your existing `.env` to `stack.env` in the private deployment directory and remove the old `compose.yaml` so Docker picks up `docker-compose.yml`. Native Python still uses `.env`.

```bash
docker compose --env-file stack.env up -d
docker compose ps
docker compose logs --tail=100 app
```

Compose rebuilds the local image, recreates the service when required, and preserves the named volume. Fire2API runs `alembic upgrade head` before loading services, routes, and the admin panel.

After the update, verify `/health` on the configured interface and port. Check existing `HOST=0.0.0.0` deployments before restarting. Sign in again to refresh the admin session marker. Review routes using reserved binds, GET locking clauses or complex validation rules before reloading.

> Do not run `docker compose down -v` during a normal update. The `-v` option deletes the named volume and therefore removes the metastore.

## Using the Admin Panel

1. Open `/` and sign in with `ADMIN_API_KEY`. `/admin` remains available as a compatibility redirect to `/`.
2. Create an Access Key for API consumers. The complete key is displayed once; store it securely before closing the dialog.
3. Create a route by choosing its path and HTTP method, then enter the Firebird SQL in the CodeMirror editor.
4. Review detected `{PATH}` placeholders and `:BINDS`. Names are stored and documented in uppercase but matched case-insensitively.
5. Configure every parameter as `string`, `integer`, `float`, `boolean`, `date`, or `datetime`, with a `path`, `query`, or `body` source.
6. Save the route. Route configuration and the complete parameter snapshot are validated and persisted atomically before dynamic routes reload.
7. Select **Testar** in the route list to run the saved operation with typed fields. Administrative tests roll back their transaction. Review procedures and triggers first. [Sequence changes](https://firebirdsql.org/file/documentation/html/en/firebirddocs/generatorguide/firebird-generator-guide.html) and [autonomous commits](https://firebirdsql.org/file/documentation/reference_manuals/reference_material/html/langrefupd25-psql-autonomous-trans.html) can persist.

Parameter detection adds missing drafts, requires path parameters and preserves existing settings. The editor keeps the original SQL intact when wrapping lines. Parameters removed manually in the editor are deleted only when the route is saved successfully.

## API and Authentication

Authenticated requests use the standard Bearer scheme:

```http
Authorization: Bearer <token>
```

- `ADMIN_API_KEY` protects `/api/base/admin/*`. Administrative endpoints are excluded from OpenAPI. The route list omits SQL. Use the authenticated route detail endpoint to edit a statement.
- Access Keys created in the metastore protect `/api/<route_path>`.
- Access Key values are stored only as SHA-256 hashes with a non-secret prefix; the complete value is shown only at creation.
- Manual Access Keys must contain 32 to 512 characters and no control characters. Supply one Authorization header. The admin session is bound to its browser session ID and gets a Secure cookie over HTTPS.

### System endpoints

| Endpoint | Purpose |
|---|---|
| `GET /health` | Checks the metastore, Alembic revision, and Firebird connection. |
| `GET /docs` | Swagger UI for public and dynamic endpoints. |
| `GET /openapi.json` | OpenAPI schema for public and dynamic endpoints. |

### Response contracts

Responses use a consistent `success`, `message`, `data`, and `meta` envelope.

- Reads return `data` as a list and include `meta.count` and `meta.execution_id`.
- Writes return `data.rows`, `data.affected_rows`, and `meta.execution_id`.
- Use a flat JSON object. Unknown, duplicate and nested fields, null required parameters, fractional integers and non-finite numeric inputs are rejected. Each validation regex is limited to 500 characters and a 25 ms match budget.
- Only GET accepts `LIMIT`, `OFFSET` and `ORDER_BY`. HTTP page numbers must use ASCII digits. Existing native pagination takes precedence. Extra ordering cannot override an existing outer order or target a top-level UNION. The application still caps fetched rows.

### SQL policy

| Method | Accepted operations |
|---|---|
| `GET` | `SELECT`, or a CTE ending in `SELECT` |
| `POST` | `INSERT` or `EXECUTE PROCEDURE` |
| `PUT` / `PATCH` | `UPDATE`, `MERGE`, `UPDATE OR INSERT`, or a procedure |
| `DELETE` | `DELETE` or a procedure |

DDL, multiple statements, transaction control, and `EXECUTE BLOCK` are rejected. SQL policy is an additional safeguard and does not replace least-privilege permissions on the Firebird account. Free-form input is never interpolated into SQL values.

Use named binds such as `:ID`. The driver receives positional parameters after the parser skips comments, quoted identifiers, literals and alternative Firebird quoting. The names `LIMIT`, `OFFSET`, `ORDER_BY` and the prefix `__F2A_` are reserved. GET rejects `WITH LOCK`.

### Write idempotency

Write routes may receive an optional `Idempotency-Key` header. Keys remain valid for 24 hours. Fire2API stores only SHA-256 hashes of the key, normalized payload, and response, together with state and execution ID. It keeps no request or response content.

A processed key, a different payload for the same key, a concurrent request, or an unavailable stored result returns HTTP 409 and never authorizes automatic replay. After dispatch, uncertain writes (including timeouts) retain the reservation until expiry. Check the database before retrying.

## Production and Internet Warning

For Internet access, keep `HOST=127.0.0.1` with a proxy on the Docker host. Terminate TLS at the perimeter and redirect HTTP to HTTPS. The Caddy example uses the default port. Adjust the hostname and upstream port for your deployment.

```caddyfile
api.example.com {
    reverse_proxy 127.0.0.1:8000
    header Strict-Transport-Security "max-age=31536000"
}
```

Also ensure that the Firebird server is not publicly reachable, restrict network access between Fire2API and Firebird, rotate credentials deliberately, and back up the metastore with a SQLite-consistent procedure.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Container exits during startup | Check `docker compose logs --tail=200 app` and replace the example `ADMIN_API_KEY` in the deployment's `stack.env`. |
| `/health` is unavailable | Check `docker compose ps`, the port mapping, host firewall, and application logs. |
| `/health` returns HTTP 503 | Check `errors` for metastore or migration failures. For `firebird`, verify Firebird host, port, database path or alias, credentials, network routing, and that `fbclient` is present for native installations. |
| Admin panel returns to login | Verify `ADMIN_API_KEY` and sign in again after 30 minutes. Each administrative action checks the session. |
| Access Key is rejected | Confirm that the key is active and that the complete one-time value was copied at creation. |
| Dynamic route is missing | Save and activate the route, define every detected placeholder and bind, then trigger the administrative refresh if needed. |
| Changes are not visible after an update | Run `docker compose --env-file stack.env up -d`, then inspect `docker compose ps` and the latest service logs. |
| Metastore appears empty | Confirm that the `fire2api-data` volume is mounted and that the stack was not removed with `docker compose down -v`. |

For vulnerability reports, follow [SECURITY.md](SECURITY.md). Contribution guidance is available in [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Fire2API is licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for attribution details. The vendored Inter font is distributed under the SIL Open Font License 1.1; its license is included at [`app/assets/fonts/OFL.txt`](app/assets/fonts/OFL.txt).
