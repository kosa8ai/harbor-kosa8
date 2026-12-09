# harbor-kosa8

**[kosa8](https://kosa8.com): Zero Trust cybersecurity infrastructure for AI agents.** Every agent sealed in its own microVM. Every action verified and recorded.

A [kosa8 Cloud](https://kosa8.com) environment for [Harbor](https://github.com/harbor-framework/harbor), the framework that runs Terminal-Bench and other agent benchmarks. Harbor loads it as a custom environment through an import path, so no change to Harbor is needed.

Each trial gets its own kosa8 Cloud sandbox, created when the trial starts and deleted when it ends. Tasks run in their own image, Dockerfile or Docker Compose project.

## Install

Install it into the same Python environment as Harbor:

```bash
uv tool install harbor --with harbor-kosa8
# or, in a project:
uv add harbor harbor-kosa8
```

Create an API key in the kosa8 Cloud dashboard and export it:

```bash
export KOSA8_API_KEY=k8c_live_...
```

## Usage

```bash
harbor run \
  -d terminal-bench@2.0 \
  -a claude-code -m anthropic/claude-sonnet-4-6 \
  -e harbor_kosa8:Kosa8Environment \
  -n 8
```

or in a job config:

```json
{
  "environment": {
    "import_path": "harbor_kosa8:Kosa8Environment",
    "kwargs": { "ttl_s": 7200 }
  }
}
```

Options go through `--ek key=value` (`--environment-kwarg`), for example `--ek size=4x8 --ek region=us-ash1`.

### How a task's environment is run

The environment picks a mode for each task (`--ek mode=...` overrides it):

| Mode | Used for | What happens |
|---|---|---|
| `image` | Tasks with `[environment].docker_image` (all of Terminal-Bench 2.0) | The sandbox boots from the task's image: its WORKDIR, ENV and user are honoured, and the whole filesystem persists between commands, so a package installed in one step is there in the next. Start takes about 5 s. |
| `docker` | Tasks with only `environment/Dockerfile`, and Docker Compose tasks | The sandbox runs Docker. Harbor's own compose files build and start the task's services inside it (`main` plus any sidecars), exactly as with Harbor's local docker environment. |
| `template` | `--ek mode=template` | The kosa8 template's own image (`--ek template=python`). |

Docker mode starts from a "docker base" snapshot (a sandbox with dockerd already running) that the first trial makes once per org and size, named `kosa8-docker-base-v1-<size>-<image>`, so later trials start in seconds instead of about 100 s. `--ek reuse_docker_base=false` boots cold each time; delete the snapshot with `kosa8 cloud snapshots rm` when you no longer need it (it is billed as snapshot storage, about 4.3 GB).

Network policies are applied: Harbor's default (public internet) opens egress; `NO_NETWORK` and allow-lists are applied with the sandbox's egress policy, and changed live when Harbor asks. In docker mode the policy is applied after images are built and pulled.

## Options

| Option | Default | Meaning |
|---|---|---|
| `mode` | `auto` | `auto`, `image`, `docker` or `template` (see above). |
| `image` | none | Boot every task from this image instead of the task's (image mode). |
| `use_task_image` | `true` | `false` uses the template instead of the task image. |
| `size` | from the task's cpus and memory | Sandbox size, such as `2x4` or `4x8`. Docker mode needs at least `2x4`. |
| `disk_gb` | size default | Disk for the sandbox. |
| `template` | `"python"` | kosa8 Cloud template for template mode. |
| `docker_host_image` | kosa8 universal image | Image of the sandbox that runs Docker. |
| `reuse_docker_base` | `true` | Start docker mode from the shared docker base snapshot. |
| `region` | org default | Region id, such as `us-ash1`. |
| `ttl_s` | `21600` | Seconds until kosa8 Cloud deletes the sandbox even if the trial never stops it. |
| `sleep_after_s` | org default | Idle seconds before the sandbox sleeps (`0` = never). |
| `persist_dirs`, `persist_workdir` | see template mode | Template mode only: directories kept on `/workspace` between commands. |
| `workspace` | `/workspace` | The sandbox's persistent disk. |
| `stream` | none | Unset: streamed exec when the host offers it. `false`: buffered only. `true`: require streaming. |
| `base_url` | `KOSA8_CLOUD_URL` or `https://api.kosa8.com` | API address. |

Creates that meet `no_capacity` or the org's running limit are retried with backoff (up to about a minute).

## What is supported

| `BaseEnvironment` method | Support |
|---|---|
| `start`, `stop(delete)` | Yes. `--no-delete` keeps the sandbox; `ttl_s` still deletes it later. |
| `exec(command, cwd, env, timeout_sec, user)` | Yes, in every mode. The timeout is enforced inside the sandbox with `timeout -s KILL`. |
| `upload_file`, `upload_dir`, `download_file`, `download_dir` | Yes. Directories travel as a tar archive. |
| Dockerfile-only and Docker Compose tasks | Yes (docker mode), including sidecar services (`service_exec`, `stop_service`). |
| Network policies (`NO_NETWORK`, allow-lists, live changes) | Yes. |
| GPUs, Windows | No. |

## Limits

- Image mode needs `sh` in the image (distroless images do not work); `timeout` is used when present.
- Docker mode builds the task's images inside each trial's sandbox; there is no cross-trial cache of task images yet, so a heavy Dockerfile is built once per trial.
- Snapshots stay on the host that made them; if that host has no room the environment rebuilds the docker base or boots cold.

## Tests

```bash
uv sync --group test
uv run pytest
```

The tests run against an in-process fake of the kosa8 Cloud API (`tests/fake_cloud.py`) that executes each command for real, so they need no network or key. Docker mode is tested with a fake `docker` CLI (`tests/fakedocker`). They pass on Harbor 0.25.0 and 0.28.0. Optional runs:

```bash
# the transport in a Linux userland like the python template
kosa8 run -d --name k8test python:3.12-alpine sleep 3600
KOSA8_TEST_CONTAINER=k8test uv run pytest tests/test_transport.py

# image mode, docker mode and files on kosa8 Cloud itself (creates and deletes its sandboxes)
KOSA8_API_KEY=k8c_live_... uv run pytest tests/test_live.py
```

## License

MIT
