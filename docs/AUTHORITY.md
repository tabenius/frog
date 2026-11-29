# Per-instance authority sync (Dash ↔ Frog)

Frog is the authority for its own tasks. Dash federates a **bounded, read-only
observation** of one Frog instance; it is not a global master and it never
supplies task semantics. Normal writes continue to go through the local model
backend (`frog task …`, `frog lock …`, …). `frog authority` only moves the
observation and does not change the write path.

The wire contract is `frog.authority.v1` carrying a
`frog.kanban-projection.v0` `state`. Its `digest` is
`sha256:` + SHA-256 of canonical JSON of `state` (recursively sorted keys,
no whitespace, UTF-8). `base_revision` is required on push and absent from
pull responses. Bounds: 256 KiB per request/response, at most 200 cards, 200
repositories and 50 events, plus the existing bounded-string/link limits used
by Dash's `validFrog`. Unknown top-level fields and future schemas fail closed.

`observed_at` comes from the newest underlying Frog task/event timestamp, not
from wall-clock polling time, so an unchanged board is idempotent. On a
transition from an older cached observation, the cached timestamp is retained
once to keep the sequence monotone.

## Configuration

Settings resolve in this order (later wins):

1. defaults: `mode=off`, `fallback_local=false`, `interval_seconds=30`,
   `workspace=local`, `instance_id=""`;
2. an `authority:` section in the main Frog config (`--config` / `FROG_CONFIG`
   / `~/.config/frog/config.yaml`);
3. the dedicated `~/.config/frog/authority.json` (override per command with
   `--authority-config`);
4. `FROG_AUTHORITY_MODE`, `FROG_AUTHORITY_URL`,
   `FROG_AUTHORITY_TOKEN_FILE`, `FROG_AUTHORITY_WORKSPACE`,
   `FROG_AUTHORITY_INSTANCE_ID` and `FROG_AUTHORITY_FALLBACK_LOCAL`.

```json
{
  "mode": "dash",
  "url": "https://dash.ragbaz.cc",
  "token_file": "/home/xyzzy/.config/frog/sysop-authority-token",
  "workspace": "local",
  "instance_id": "934adeda-25ec-49cf-b9e2-9a4c7e83be6c",
  "fallback_local": false,
  "interval_seconds": 30
}
```

`mode` is `off` (default), `dash` or `local`. `instance_id` is required in
`dash` mode and must match the Dash instance bound to the credential; it is
configured explicitly and is never inferred from Frog's box id. With no
authority config the commands are inert or explicit no-ops; no existing command
changes behaviour.
`FROG_HOME` relocates the default config and state-cache directory. Only the
token **file path** is configured: a raw credential in argv, a URL, a config
file or an environment variable is never accepted.

### Credential

Use the Dash issue endpoint (`POST /api/frog-authority/credentials`) with a
signed-in account holding the `connector` grant on the instance. It returns the
`frg_<key_id>_<secret>` credential once. Store it in a regular file owned by
the current user with mode `0600`; only a SHA-256 hash is stored server-side.
Frog refuses symlinks, group/world-readable files and malformed credentials,
and never prints the token (HTTP errors are redacted before output).

Transport mirrors `FROG_MODEL_TOKEN`: HTTPS only, except plain HTTP to
loopback; no redirects, no proxies, no credentials or query in the URL, and a
256 KiB body cap. The credential travels only in an `Authorization: Bearer`
header.

## Commands

```sh
frog authority status                    # configured mode + last observation, no state
frog authority push                      # push local projection with base_revision
frog authority pull                      # fetch/render/cache the federated projection
frog authority sync --once                # pull, reconcile, push if local is newer
frog authority sync --loop                # repeat at interval_seconds
frog authority pull --json                # full envelope + state + board snapshot
```

`--json` uses the ordinary global flag and may be placed before or after the
subcommand. `sync --loop` stops on interrupt, on a hard refusal (401/403,
schema/digest, conflict) or, in tests, on an injected stop signal.

### Read path and fallback

`mode=dash` prefers `GET pull` and stores the projection in an owner-only local
cache (`~/.config/frog/authority-state.json`, or `FROG_HOME`). A conditional
`If-None-Match` request may return 304 and reuse that cache. `mode=local`
reads the local model backend directly. In `dash` mode, a transport or
Dash-unavailable failure (unreachable, 5xx, 429) is reported; only when
`fallback_local=true` does Frog explicitly switch to the local model backend
and mark the result `source: "local-frog", fallback: true`. Authentication,
permission, schema, digest and conflict failures **never** fall back.

### Write path and conflicts

A push builds the projection from the local model authority and sends the
cache's last observed `base_revision` (0 for the first push). On success the
cache records the returned revision/digest. The projection revision is derived
from the cached envelope revision, not only from the highest card revision: a
new card starts at revision 0, so a changed observation at the same card
revision gets a fresh envelope revision. Content that already matches Dash at a
higher envelope revision is treated as unchanged, not pushed again. If Dash
answers `409 stale_base`, the engine pulls the newer snapshot, caches it and
refuses the push when the remote observation is newer or equally fresh. It
retries once with a fresh base only when the local observation is genuinely
newer. There is no deletion propagation and no silent overwrite.

## Boundaries and deviations

- The existing read-only `frog-kanban` projection and MCP contract are
  unchanged. Pulled state is rendered through Frog's existing `_board_frame`
  and cached as JSON; a pull never writes tasks into AGENTS.db.
- This repository has no `frog kanban --from-json` subcommand (the historical
  `kanban` view lives in Rebekah/Dash). The closest safe equivalent is
  `frog authority pull` (human board or `--json` with `state` and `board`),
  which reuses `projection_to_board_snapshot` rather than a second task model.
- No raw DB paths, private task bodies, workspace identifiers beyond the bound
  credential workspace, or credentials are included in the pushed state.
- Dash-side credential issuance/revocation, migrations, auditing and the
  `sysop` Rebekah instance are owned by their respective repositories; this
  document covers the Frog client only.
