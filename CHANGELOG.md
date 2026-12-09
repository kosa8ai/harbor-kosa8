# Changelog

## 0.3.0

- Tasks run in their own environment. With `docker_image` (all of Terminal-Bench 2.0) the sandbox boots from that image and keeps its whole filesystem between commands, so packages installed in one step are there later (0.2 ran each command in a fresh container and lost them). Start takes about 5 s.
- Dockerfile-only and Docker Compose tasks run with Docker inside the sandbox, through Harbor's own compose files (`main` plus sidecars, `service_exec`, `stop_service`). A shared docker base snapshot per org and size makes later starts take seconds.
- New options: `mode`, `size`, `disk_gb`, `docker_host_image`, `reuse_docker_base`. `exec(user=...)` is honoured.
- Network policies: public, `NO_NETWORK`, allow-lists (hostnames, wildcards, IPv4 addresses and CIDRs), and live changes.
- Creates that meet `no_capacity` or the org's running limit are retried with backoff.
- Client: `create_sandbox` takes `size`, `image`, `persistent`, `docker`, `egress`, `snapshot`, `disk_gb` and a wait; new `set_egress`, `create_snapshot`, `list_snapshots`, `delete_snapshot`.

## 0.2.0

First release on PyPI.

- The bundled kosa8 Cloud client is brought up to the current API: commands run in the sandbox's own container where the host offers it; files under `/workspace` go through the files API (up to 8 MiB per request, larger files in parts), with permissions checked as the sandbox user; buffered exec takes `timeout_s` up to 90 s, and streamed exec is used when the host offers it.
- Typed errors, exported from `harbor_kosa8`: `Kosa8PaymentRequiredError` (402, with `upgrade_url` and `agent_message`), `Kosa8OrgFrozenError` (423), `Kosa8RateLimitError` (429, with `retry_after`), `Kosa8ExecTimeoutError` (an exec cut off by the API's time limit; still a `Kosa8TimeoutError`) and `Kosa8NotSupportedError` (501).
- `create_sandbox` checks `ttl_s` (60 s to 90 days) and takes `delete_after` (Unix ms or ISO 8601).
- New client methods, sync and async: `update_sandbox`, `list_sandboxes` / `iter_sandboxes`, `list_files`, `create_checkpoint`, `list_checkpoints`, `rewind_sandbox` and `fork_sandbox`.
- The client (`_kosa8.py`) is the same file as in `langchain-kosa8` 0.2.0.

## 0.1.0

- First version: the kosa8 Cloud Harbor environment (`Kosa8Environment`). Not published to PyPI.
