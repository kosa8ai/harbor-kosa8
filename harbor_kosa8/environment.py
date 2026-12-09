"""kosa8 Cloud environment for Harbor.

Use it with ``harbor run -e harbor_kosa8:Kosa8Environment``.

How a task runs (``--ek mode=auto``, the default):

* A task with ``[environment].docker_image`` (every Terminal-Bench 2 task)
  boots a sandbox whose root filesystem is that image ("image" mode). Every
  command runs in that one long-lived container, so packages the agent
  installs anywhere (``/usr/local``, ``apt-get``) are there for the next
  command and for the verifier.
* A task that ships only ``environment/Dockerfile``, or a
  ``docker-compose.yaml`` (or ``--extra-docker-compose`` files), runs with
  Docker inside the sandbox ("docker" mode): kosa8's universal image with
  ``docker: true``, Harbor's own compose files, ``docker compose build`` and
  ``up``, and commands through ``docker compose exec`` into ``main``.
* ``--ek use_task_image=false`` (or ``mode=template``) runs on a kosa8
  template's own image, as 0.1 did.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import tempfile
import uuid
from pathlib import Path
from typing import Any, Literal, override

from harbor.constants import MAIN_SERVICE_NAME
from harbor.environments.base import BaseEnvironment, ExecResult
from harbor.environments.capabilities import EnvironmentCapabilities
from pydantic import BaseModel, ConfigDict, Field

try:  # Harbor after 0.25.0 validates --ek options through `options_model`.
    from harbor.environments.options import EnvironmentOptions

    _HARBOR_OPTIONS = True
except ImportError:  # Harbor 0.25.0 passes --ek values to __init__ as keywords.

    class EnvironmentOptions(BaseModel):  # type: ignore[no-redef]
        model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    _HARBOR_OPTIONS = False
from harbor.environments.definition import should_use_prebuilt_docker_image
from harbor.environments.dind_compose import DinDComposeOps
from harbor.environments.docker import (
    COMPOSE_BUILD_PATH,
    COMPOSE_NO_NETWORK_PATH,
    COMPOSE_PREBUILT_PATH,
    ENV_COMPOSE_NAME,
    RESOURCES_COMPOSE_NAME,
    self_bind_mount,
    write_mounts_compose_file,
    write_resources_compose_file,
)
from harbor.environments.docker.compose_env import (
    ComposeInfraEnvVars,
    legacy_log_mount_env_vars,
    merge_compose_env,
)
from harbor.environments.tar_transfer import (
    extract_dir_from_bytes,
    pack_dir_to_bytes,
    remote_pack_command,
    remote_unpack_command,
)
from harbor.models.task.config import NetworkMode, NetworkPolicy
from harbor.models.trial.config import ResourceMode

from harbor_kosa8._docker import (
    DOCKER_HOST_IMAGE,
    DOCKER_SIZES,
    IMAGE_SIZES,
    DockerVM,
    create_docker_sandbox,
    create_with_retry,
    size_for,
)
from harbor_kosa8._kosa8 import (
    DEFAULT_WORKSPACE,
    UNSAFE_PERSIST_DIRS,
    AsyncKosa8Client,
    ExecOutput,
    Kosa8Error,
    Kosa8TimeoutError,
    SandboxSession,
    adrive,
    afiles_put,
)

ENVIRONMENT_TYPE = "kosa8"

Mode = Literal["auto", "image", "docker", "template"]

# Template mode only: a template sandbox runs each command in a fresh
# container over /workspace, so these are kept on the workspace disk.
DEFAULT_PERSIST_DIRS: tuple[str, ...] = (
    "/tmp",
    "/root",
    "/logs",
    "/tests",
    "/solution",
    "/installed-agent",
)

_ROOT = ("root", "0")


class Kosa8EnvironmentOptions(EnvironmentOptions):
    """Options for ``--ek`` / ``environment.kwargs``."""

    mode: Mode = Field(
        default="auto",
        description=(
            "auto: the task's docker_image when it has one, else Docker in the sandbox for its Dockerfile or "
            "compose file. image: boot the sandbox from the image. docker: always build and run with Docker in "
            "the sandbox. template: a kosa8 template's own image."
        ),
    )
    template: str = Field(default="python", description="kosa8 Cloud template key for template mode.")
    region: str | None = Field(default=None, description="Region id such as us-ash1; the org default when unset.")
    use_task_image: bool = Field(default=True, description="False is mode=template (the 0.1 behaviour).")
    image: str | None = Field(default=None, description="Image to boot instead of the task's docker_image (image mode).")
    size: str | None = Field(
        default=None, description="Sandbox size such as 2x4; by default the smallest that fits the task's cpus and memory."
    )
    disk_gb: int | None = Field(default=None, description="Data disk in GB (default 32).")
    docker_host_image: str = Field(default=DOCKER_HOST_IMAGE, description="Image of the sandbox that runs Docker (docker mode).")
    reuse_docker_base: bool = Field(
        default=True,
        description="Start docker-mode sandboxes from a saved snapshot with dockerd running (seconds, not minutes).",
    )
    ttl_s: int | None = Field(default=6 * 3600, description="Seconds until kosa8 Cloud deletes the sandbox even if stop() never runs.")
    sleep_after_s: int | None = Field(default=None, description="Idle seconds before the sandbox sleeps (0 = never).")
    persist_dirs: list[str] = Field(
        default_factory=lambda: list(DEFAULT_PERSIST_DIRS),
        description="Template mode: directories kept on the sandbox's /workspace disk between commands.",
    )
    persist_workdir: bool = Field(default=True, description="Template mode: also keep the task's working directory on the workspace disk.")
    workspace: str = Field(default=DEFAULT_WORKSPACE, description="The sandbox's persistent disk.")
    stream: bool | None = Field(
        default=None,
        description="None: streamed exec when the host offers it; False: buffered only; True: require streaming.",
    )
    base_url: str | None = Field(default=None, description="API address; defaults to KOSA8_CLOUD_URL or https://api.kosa8.com.")


def egress_for(policy: NetworkPolicy) -> dict[str, Any]:
    """kosa8's egress policy for a Harbor network policy."""
    if policy.network_mode == NetworkMode.PUBLIC:
        return {"internet": True}
    if policy.network_mode == NetworkMode.NO_NETWORK:
        return {"internet": False}
    allow = [h if ("/" in h or not _is_ipv4(h)) else f"{h}/32" for h in policy.allowed_hosts]
    return {"internet": False, "allow": allow}


def _is_ipv4(h: str) -> bool:
    parts = h.split(".")
    return len(parts) == 4 and all(p.isdigit() for p in parts)


def _as_user(command: str, user: str | int | None) -> str:
    """Run command as user from a root shell (image and template modes)."""
    if user is None or str(user) in _ROOT:
        return command
    u = shlex.quote(str(user))
    c = shlex.quote(command)
    if str(user).isdigit():
        return f"exec setpriv --reuid={u} --regid=$(id -g {u} 2>/dev/null || echo {u}) --init-groups sh -c {c}"
    return f"if command -v runuser >/dev/null 2>&1; then exec runuser -u {u} -- sh -c {c}; else exec su -s /bin/sh {u} -c {c}; fi"


def _result(out: ExecOutput, timeout_sec: int | None) -> ExecResult:
    if out.timed_out:
        raise RuntimeError(f"Command timed out after {timeout_sec} seconds")
    return ExecResult(stdout=out.stdout, stderr=out.stderr, return_code=out.exit_code if out.exit_code is not None else -1)


class Kosa8Environment(BaseEnvironment):
    """A Harbor environment backed by a kosa8 Cloud sandbox.

    Needs ``KOSA8_API_KEY``. Each trial gets its own sandbox, deleted at
    stop. See the module docstring and the README for the three modes.
    """

    options_model = Kosa8EnvironmentOptions
    options: Kosa8EnvironmentOptions

    @classmethod
    @override
    def preflight(cls, kwargs: dict[str, Any] | None = None) -> None:  # type: ignore[override]
        if _HARBOR_OPTIONS:
            super().preflight(kwargs)  # type: ignore[call-arg]
        else:
            super().preflight()
            Kosa8EnvironmentOptions.model_validate(kwargs or {})
        if not os.environ.get("KOSA8_API_KEY", "").strip():
            raise SystemExit("kosa8 Cloud needs an API key: export KOSA8_API_KEY=k8c_live_...")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if not _HARBOR_OPTIONS:
            fields = Kosa8EnvironmentOptions.model_fields
            self.options = Kosa8EnvironmentOptions(**{k: kwargs.pop(k) for k in list(kwargs) if k in fields})
        # Settled by _validate_definition (in the base __init__) and again in start().
        self._mode: Mode = "image"
        self._client: AsyncKosa8Client | None = None
        self._sandbox_id: str | None = None
        self._vm: DockerVM | None = None
        self._dind: _Kosa8DinD | None = None
        super().__init__(*args, **kwargs)
        self._session = self._make_session(extra_dirs=())

    @staticmethod
    @override
    def type() -> str:
        return ENVIRONMENT_TYPE

    @property
    @override
    def capabilities(self) -> EnvironmentCapabilities:
        fields = EnvironmentCapabilities.model_fields
        caps = {
            "disable_internet": True,
            "network_allowlist": True,
            "network_allowlist_hostnames": True,
            "network_allowlist_wildcard_hostnames": True,
            "network_allowlist_ipv4_addresses": True,
            "network_allowlist_ipv4_cidrs": True,
            "dynamic_network_policy": True,
            "docker_compose": True,
        }
        return EnvironmentCapabilities(**{k: v for k, v in caps.items() if k in fields})

    @property
    def _uses_compose(self) -> bool:
        # Read by the base __init__ before _validate_definition settles the mode.
        return self._pick_mode(force_build=False) == "docker"

    @property
    def sandbox_id(self) -> str | None:
        """The kosa8 sandbox id, once started."""
        return self._sandbox_id

    @property
    def mode(self) -> Mode:
        """The mode this trial runs in: image, docker or template."""
        return self._mode

    # Mode --------------------------------------------------------------------

    def _image(self) -> str | None:
        return self.options.image or self.task_env_config.docker_image

    def _has_compose(self) -> bool:
        return (self.environment_dir / "docker-compose.yaml").exists() or bool(self.extra_docker_compose_paths)

    def _pick_mode(self, *, force_build: bool) -> Mode:
        o = self.options
        if o.mode == "template" or (o.mode == "auto" and not o.use_task_image):
            return "template"
        if o.mode in ("image", "docker"):
            return o.mode
        if self._has_compose():
            return "docker"
        if o.image:
            return "image"
        if should_use_prebuilt_docker_image(self.environment_dir, docker_image=self.task_env_config.docker_image, force_build=force_build):
            return "image"
        return "docker"

    def _make_session(self, extra_dirs: tuple[str, ...]) -> SandboxSession:
        if self._mode != "template":
            # One long-lived container: nothing to keep on the workspace disk.
            return SandboxSession(workspace=self.options.workspace, persist_dirs=(), start_in_workspace=False)
        ws = self.options.workspace.rstrip("/")
        dirs: list[str] = []
        for d in [*self.options.persist_dirs, *extra_dirs]:
            d = d.rstrip("/")
            if not d.startswith("/") or d in UNSAFE_PERSIST_DIRS or d in dirs:
                continue
            if d == ws or d.startswith(ws + "/") or ws.startswith(d + "/"):
                continue
            dirs.append(d)
        return SandboxSession(workspace=self.options.workspace, persist_dirs=tuple(dirs), start_in_workspace=False)

    def _make_client(self) -> AsyncKosa8Client:
        return AsyncKosa8Client(base_url=self.options.base_url, stream=self.options.stream)

    def _size(self, sizes: tuple[str, ...]) -> str:
        if self.options.size:
            return self.options.size
        return size_for(self._effective_cpus, self._effective_memory_mb, sizes)

    @override
    def _validate_definition(self) -> None:
        self._mode = self._pick_mode(force_build=False)
        self._check_definition()

    def _check_definition(self) -> None:
        if self._mode == "image" and not self._image():
            raise ValueError("mode=image needs [environment].docker_image in task.toml or --ek image=<ref>.")
        if self._mode == "docker" and not (
            (self.environment_dir / "Dockerfile").exists() or self._has_compose() or self.task_env_config.docker_image
        ):
            raise FileNotFoundError(f"{self.environment_dir} has no Dockerfile or docker-compose.yaml for kosa8's docker mode.")

    def _require(self) -> tuple[AsyncKosa8Client, str]:
        if self._client is None or self._sandbox_id is None:
            raise RuntimeError("kosa8 sandbox is not running; call start() first")
        return self._client, self._sandbox_id

    async def _run(self, op: Any) -> Any:
        client, sid = self._require()
        return await adrive(op, lambda req: client.exec(sid, req), afiles_put(client, self._session, sid))

    # Lifecycle ---------------------------------------------------------------

    @override
    async def start(self, force_build: bool) -> None:
        self._mode = self._pick_mode(force_build=force_build)
        self._session = self._make_session(extra_dirs=())
        self._check_definition()
        self._client = self._make_client()
        o = self.options
        egress = egress_for(self._network_policy)
        name = f"harbor-{self.environment_name}"[:64].rstrip("-.") or "harbor"
        name = "".join(c if c.isalnum() or c in "._-" else "-" for c in name)
        try:
            if self._mode == "docker":
                box, self._vm = await create_docker_sandbox(
                    self._client,
                    size=self._size(DOCKER_SIZES),
                    image=o.docker_host_image,
                    region=o.region,
                    ttl_s=o.ttl_s,
                    sleep_after_s=o.sleep_after_s,
                    name=name,
                    reuse_base=o.reuse_docker_base,
                    disk_gb=o.disk_gb,
                    workspace=o.workspace,
                )
                self._sandbox_id = box["id"]
            elif self._mode == "image":
                box = await create_with_retry(
                    self._client,
                    region=o.region,
                    size=self._size(IMAGE_SIZES),
                    image=self._image(),
                    persistent=True,
                    egress=egress,
                    disk_gb=o.disk_gb,
                    ttl_s=o.ttl_s,
                    sleep_after_s=o.sleep_after_s,
                    name=name,
                    wait_s=900.0,
                )
                self._sandbox_id = box["id"]
            else:
                box = await create_with_retry(
                    self._client, template=o.template, region=o.region, egress=egress, sleep_after_s=o.sleep_after_s, ttl_s=o.ttl_s
                )
                self._sandbox_id = box["id"]
        except BaseException:
            await self._client.aclose()
            self._client = None
            raise
        self.logger.debug(f"Created kosa8 sandbox {self._sandbox_id} ({self._mode} mode)")
        try:
            if self._mode == "docker":
                assert self._vm is not None
                self._dind = _Kosa8DinD(self, self._vm)
                await self._dind.start(force_build)
                if egress != {"internet": True}:
                    # Built and pulled with the internet open; now the task's own policy.
                    await self._client.set_egress(self._sandbox_id, egress)
                return
            workdir = self.task_env_config.workdir
            if self._mode == "template":
                if not workdir:
                    r = await self.exec("pwd", timeout_sec=60)
                    workdir = (r.stdout or "/").strip() or "/"
                if o.persist_workdir:
                    self._session = self._make_session(extra_dirs=(workdir,))
            if self.task_env_config.workdir:
                await self.exec(f"mkdir -p {shlex.quote(self.task_env_config.workdir)}", cwd="/", timeout_sec=60, user="root")
            await self.ensure_dirs(self._mount_targets(writable_only=True))
            await self._upload_environment_dir_after_start()
        except BaseException:
            await self._delete_quietly()
            raise

    @override
    async def stop(self, delete: bool) -> None:
        if self._sandbox_id is None:
            return
        if not delete:
            self.logger.info(f"Keeping kosa8 sandbox {self._sandbox_id} (delete=False)")
        else:
            await self._delete_quietly()
        if self._client is not None:
            await self._client.aclose()
        self._client = None
        self._sandbox_id = None
        self._vm = None
        self._dind = None

    async def _delete_quietly(self) -> None:
        if self._client is None or self._sandbox_id is None:
            return
        try:
            await self._client.delete_sandbox(self._sandbox_id)
        except Kosa8Error as e:
            self.logger.error(f"Could not delete kosa8 sandbox {self._sandbox_id}: {e}")

    @override
    async def _apply_network_policy(self, network_policy: NetworkPolicy) -> None:
        client, sid = self._require()
        await client.set_egress(sid, egress_for(network_policy))

    # Exec --------------------------------------------------------------------

    @override
    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        user = self._resolve_user(user)
        env = self._merge_env(env)
        if self._dind is not None:
            return await self._dind.exec(command, cwd=cwd or self.task_env_config.workdir, env=env, timeout_sec=timeout_sec, user=user)
        op = self._session.command_op(
            _as_user(command, user),
            cwd=cwd or self.task_env_config.workdir,
            env=env,
            timeout=timeout_sec,
        )
        try:
            out = await self._run(op)
        except Kosa8TimeoutError as e:
            raise RuntimeError(f"Command did not finish within kosa8 Cloud's request time ({e}).") from e
        return _result(out, timeout_sec)

    # Files -------------------------------------------------------------------

    def _spill(self, kind: str) -> str:
        return f"{self.options.workspace.rstrip('/')}/.kosa8-run/{kind}-{uuid.uuid4().hex[:12]}.tar.gz"

    @override
    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        if self._dind is not None:
            return await self._dind.upload_file(source_path, target_path)
        data = await asyncio.to_thread(Path(source_path).read_bytes)
        err = await self._run(self._session.upload_op(target_path, data))
        if err is not None:
            raise RuntimeError(f"Failed to upload {source_path} to {target_path}: {err}")

    @override
    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        if self._dind is not None:
            return await self._dind.upload_dir(source_dir, target_dir)
        buf = await asyncio.to_thread(pack_dir_to_bytes, source_dir, compress=True)
        archive = self._spill("upload")
        err = await self._run(self._session.upload_op(archive, buf.getvalue()))
        if err is not None:
            raise RuntimeError(f"Failed to upload {source_dir}: {err}")
        result = await self.exec(
            f"{remote_unpack_command(archive, target_dir)}; rc=$?; rm -f {shlex.quote(archive)}; exit $rc",
            cwd="/",
            timeout_sec=300,
            user="root",
        )
        if result.return_code != 0:
            raise RuntimeError(f"Failed to extract upload into {target_dir!r}: {result.stderr or result.stdout}")

    @override
    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        if self._dind is not None:
            return await self._dind.download_file(source_path, target_path)
        got = await self._run(self._session.download_op(source_path))
        if got.error == "file_not_found":
            raise FileNotFoundError(f"No such file in the kosa8 sandbox: {source_path}")
        if got.error is not None:
            raise RuntimeError(f"Failed to download {source_path}: {got.error}")
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_bytes, got.content or b"")

    @override
    async def download_dir(self, source_dir: str, target_dir: Path | str) -> None:
        if self._dind is not None:
            return await self._dind.download_dir(source_dir, target_dir)
        archive = self._spill("download")
        result = await self.exec(
            f"mkdir -p {shlex.quote(os.path.dirname(archive))} && {remote_pack_command(source_dir, archive)}",
            cwd="/",
            timeout_sec=300,
            user="root",
        )
        try:
            if result.return_code != 0:
                raise RuntimeError(f"Failed to pack {source_dir!r}: {result.stderr or result.stdout}")
            got = await self._run(self._session.download_op(archive))
            if got.error is not None:
                raise RuntimeError(f"Failed to download {source_dir!r}: {got.error}")
            await asyncio.to_thread(extract_dir_from_bytes, got.content or b"", target_dir)
        finally:
            await self.exec(f"rm -f {shlex.quote(archive)}", cwd="/", timeout_sec=30, user="root")

    # Compose services (docker mode) -----------------------------------------

    async def service_exec(  # type: ignore[override]
        self,
        command: str,
        *,
        service: str | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        if self.is_main_service(service) or self._dind is None:
            return await super().service_exec(command, service=service, cwd=cwd, env=env, timeout_sec=timeout_sec, user=user)
        return await self._dind.exec(command, cwd=cwd, env=env, timeout_sec=timeout_sec, user=user, service=service)

    async def service_download_file(self, source_path: str, target_path: Path | str, *, service: str | None = None) -> None:  # type: ignore[override]
        if self.is_main_service(service) or self._dind is None:
            return await super().service_download_file(source_path, target_path, service=service)
        await self._dind.download_file(source_path, target_path, service=service)

    async def service_download_dir(self, source_dir: str, target_dir: Path | str, *, service: str | None = None) -> None:  # type: ignore[override]
        if self.is_main_service(service) or self._dind is None:
            return await super().service_download_dir(source_dir, target_dir, service=service)
        await self._dind.download_dir(source_dir, target_dir, service=service)

    async def stop_service(self, service: str) -> None:
        if self._dind is None:
            return await super().stop_service(service)
        await self._dind.stop_service(service)


class _Kosa8DinD(DinDComposeOps):
    """Harbor's compose files, run by dockerd inside the kosa8 sandbox.

    The sandbox is the Docker host: compose files go to /harbor/compose, the
    task's environment directory to /harbor/environment, and log directories
    are bound at the same path on the sandbox and in ``main`` (self-bind), so
    logs are read straight from the sandbox.
    """

    _COMPOSE_DIR = "/harbor/compose"
    _ENVIRONMENT_DIR = "/harbor/environment"
    _MOUNTS_COMPOSE_NAME = "docker-compose-mounts.json"
    _SELF_BIND_LOG_DIRS = True
    _CP_FILE_TIMEOUT_SEC = 300
    _CP_DIR_TIMEOUT_SEC = 600

    def __init__(self, env: Kosa8Environment, vm: DockerVM) -> None:
        self._env = env
        self._vm = vm
        self._use_prebuilt = False

    # Primitives --------------------------------------------------------------

    @override
    async def _host_exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        return _result(await self._vm.run(command, timeout=timeout_sec), timeout_sec)

    @override
    async def _compose_exec(self, subcommand: list[str], timeout_sec: int | None = None) -> ExecResult:
        out = await self._vm.run(self._compose_cmd(subcommand), env=self._compose_env_vars(), timeout=timeout_sec)
        return _result(out, timeout_sec)

    @override
    async def _stage_file_to_host(self, source_path: Path | str, host_path: str) -> None:
        await self._vm.put(host_path, await asyncio.to_thread(Path(source_path).read_bytes))

    @override
    async def _stage_dir_to_host(self, source_dir: Path | str, host_dir: str) -> None:
        await self._vm.upload_tree(source_dir, host_dir, skip=())

    @override
    async def _fetch_file_from_host(self, host_path: str, target_path: Path | str) -> None:
        got = await self._vm.get(host_path)
        if got.error == "file_not_found":
            raise FileNotFoundError(f"No such file in the kosa8 sandbox: {host_path}")
        if got.error is not None:
            raise RuntimeError(f"Failed to download {host_path}: {got.error}")
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_bytes, got.content or b"")

    @override
    async def _fetch_dir_from_host(self, host_dir: str, target_dir: Path | str) -> None:
        await self._vm.download_tree(host_dir, target_dir)

    # Compose -----------------------------------------------------------------

    @property
    def _project_name(self) -> str:
        name = "".join(c if c.isalnum() or c in "_-" else "-" for c in self._env.session_id.lower())
        return name.strip("-_") or "harbor"

    def _infra_env_vars(self) -> dict[str, str]:
        env = self._env
        memory_mb = env._effective_memory_mb
        out = ComposeInfraEnvVars(
            main_image_name=_image_name(f"hb__{env.environment_name}"),
            context_dir=self._ENVIRONMENT_DIR,
            prebuilt_image_name=env.task_env_config.docker_image if self._use_prebuilt else None,
            cpus=env._effective_cpus,
            memory=f"{memory_mb}M" if memory_mb else None,
        ).to_env_dict()
        out.update(legacy_log_mount_env_vars(self._volumes(), host_value="target"))
        return out

    def _compose_env_vars(self) -> dict[str, str]:
        return merge_compose_env(user_env=self._env._startup_env(), infra_env=self._infra_env_vars(), logger=self._env.logger)

    def _extra_compose_targets(self) -> list[str]:
        return [f"{self._COMPOSE_DIR}/docker-compose-extra-{i}.yaml" for i, _ in enumerate(self._env.extra_docker_compose_paths)]

    def _compose_file_flags(self) -> list[str]:
        files = [
            f"{self._COMPOSE_DIR}/{RESOURCES_COMPOSE_NAME}",
            f"{self._COMPOSE_DIR}/{'docker-compose-prebuilt.yaml' if self._use_prebuilt else 'docker-compose-build.yaml'}",
            f"{self._COMPOSE_DIR}/{self._MOUNTS_COMPOSE_NAME}",
        ]
        if (self._env.environment_dir / "docker-compose.yaml").exists():
            files.append(f"{self._ENVIRONMENT_DIR}/docker-compose.yaml")
        files += self._extra_compose_targets()
        files.append(f"{self._COMPOSE_DIR}/{ENV_COMPOSE_NAME}")
        flags: list[str] = []
        for f in files:
            flags += ["-f", f]
        return flags

    def _compose_cmd(self, subcommand: list[str]) -> str:
        return shlex.join(
            [
                "docker",
                "compose",
                "-p",
                self._project_name,
                "--project-directory",
                self._ENVIRONMENT_DIR,
                *self._compose_file_flags(),
                *subcommand,
            ]
        )

    def _volumes(self) -> list[Any]:
        return [self_bind_mount(m) if m.get("type") == "bind" else m for m in self._env._mounts]

    async def _stage_json(self, name: str, write: Any) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / name
            write(p)
            if p.exists():
                await self._stage_file_to_host(p, f"{self._COMPOSE_DIR}/{name}")

    async def start(self, force_build: bool) -> None:
        env = self._env
        for path in (COMPOSE_BUILD_PATH, COMPOSE_PREBUILT_PATH, COMPOSE_NO_NETWORK_PATH):
            await self._stage_file_to_host(path, f"{self._COMPOSE_DIR}/{path.name}")
        await self._stage_json(
            RESOURCES_COMPOSE_NAME,
            lambda p: write_resources_compose_file(
                p,
                cpu_request=env._resource_request_value("cpu", auto_mode=ResourceMode.REQUEST),
                cpu_limit=env._resource_limit_value("cpu", auto_mode=ResourceMode.REQUEST),
                memory_request_mb=env._resource_request_value("memory", auto_mode=ResourceMode.REQUEST),
                memory_limit_mb=env._resource_limit_value("memory", auto_mode=ResourceMode.REQUEST),
            ),
        )
        await self._stage_env_compose_file(self._COMPOSE_DIR)
        if env.environment_dir.is_dir():
            await self._stage_dir_to_host(env.environment_dir, self._ENVIRONMENT_DIR)
        else:
            await self._host_exec(f"mkdir -p {shlex.quote(self._ENVIRONMENT_DIR)}")
        for source, target in zip(env.extra_docker_compose_paths, self._extra_compose_targets(), strict=True):
            await self._stage_file_to_host(source, target)
        volumes = self._volumes()
        await self._stage_json(self._MOUNTS_COMPOSE_NAME, lambda p: write_mounts_compose_file(p, volumes))
        binds = [v["source"] for v in volumes if v.get("type") == "bind"]
        if binds:
            q = " ".join(shlex.quote(s) for s in binds)
            await self._host_exec(f"mkdir -p {q} && chmod 777 {q}", timeout_sec=60)

        self._use_prebuilt = should_use_prebuilt_docker_image(
            env.environment_dir, docker_image=env.task_env_config.docker_image, force_build=force_build
        )
        build_timeout = round(env.task_env_config.build_timeout_sec or 1800)
        result = await self._compose_exec(["build"], timeout_sec=build_timeout)
        if result.return_code != 0:
            raise RuntimeError(f"docker compose build failed: {_tail(result)}")
        result = await self._compose_exec(["up", "-d"], timeout_sec=max(600, build_timeout))
        if result.return_code != 0:
            raise RuntimeError(f"docker compose up failed: {_tail(result)}")
        for _ in range(60):
            r = await self._compose_exec(["exec", "-T", MAIN_SERVICE_NAME, "true"], timeout_sec=30)
            if r.return_code == 0:
                break
            await asyncio.sleep(2)
        else:
            raise RuntimeError("the main container is not running after docker compose up")
        await env._upload_environment_dir_after_start()


def _tail(r: ExecResult) -> str:
    return ((r.stdout or "") + "\n" + (r.stderr or "")).strip()[-4000:]


def _image_name(name: str) -> str:
    out = "".join(c if c.isalnum() or c in "._-" else "-" for c in name.lower()).strip("._-")
    return out or "hb-main"
