"""Tests for the kosa8 Harbor environment against the fake kosa8 Cloud API (no network)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from harbor.environments.base import BaseEnvironment
from harbor.environments.factory import EnvironmentFactory
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths
from harbor.utils.import_path import import_class

from harbor_kosa8 import Kosa8Environment
from harbor_kosa8._kosa8 import AsyncKosa8Client
from tests.fake_cloud import FakeCloud


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeCloud:
    fake = FakeCloud()
    monkeypatch.setattr(
        Kosa8Environment,
        "_make_client",
        lambda self: AsyncKosa8Client(api_key=fake.api_key, http_client=fake.async_client(), stream=self.options.stream),
    )
    # The fake runs commands on this machine; keep them inside tmp_path.
    monkeypatch.chdir(tmp_path)
    return fake


def make_env(tmp_path: Path, *, docker_image: str | None = "python:3.12-alpine", **kwargs: object) -> Kosa8Environment:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    workdir = tmp_path / "app"
    workdir.mkdir(exist_ok=True)
    envdir = tmp_path / "environment"
    envdir.mkdir(exist_ok=True)
    opts: dict[str, object] = {"workspace": str(ws), "persist_dirs": [], "persist_workdir": False}
    opts.update(kwargs)
    return Kosa8Environment(
        environment_dir=envdir,
        environment_name="hello",
        session_id="hello__abc__env",
        trial_paths=TrialPaths(trial_dir=tmp_path / "trial"),
        task_env_config=EnvironmentConfig(docker_image=docker_image, workdir=str(workdir)),
        **opts,
    )


def test_import_path_loads_the_class() -> None:
    cls = import_class("harbor_kosa8:Kosa8Environment", base=BaseEnvironment, label="environment")
    assert cls is Kosa8Environment
    assert Kosa8Environment.type() == "kosa8"


def test_factory_creates_it_from_the_import_path(tmp_path: Path) -> None:
    (tmp_path / "environment").mkdir()
    env = EnvironmentFactory.create_environment_from_import_path(
        "harbor_kosa8:Kosa8Environment",
        environment_dir=tmp_path / "environment",
        environment_name="hello",
        session_id="hello__abc__env",
        trial_paths=TrialPaths(trial_dir=tmp_path / "trial"),
        task_env_config=EnvironmentConfig(docker_image="python:3.12-alpine"),
        template="node",
    )
    assert isinstance(env, Kosa8Environment)
    assert env.options.template == "node"


def test_options_are_validated(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        make_env(tmp_path, ttl_s="not a number")


def test_preflight_needs_an_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KOSA8_API_KEY", raising=False)
    with pytest.raises(SystemExit):
        Kosa8Environment.preflight()
    monkeypatch.setenv("KOSA8_API_KEY", "k8c_live_x")
    Kosa8Environment.preflight({"template": "python"})


def test_needs_an_image_or_a_dockerfile_unless_told_otherwise(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="Dockerfile"):
        make_env(tmp_path, docker_image=None)
    assert make_env(tmp_path, docker_image=None, use_task_image=False).mode == "template"
    with pytest.raises(ValueError, match="docker_image"):
        make_env(tmp_path, docker_image=None, mode="image")


async def test_start_exec_stop(cloud: FakeCloud, tmp_path: Path) -> None:
    env = make_env(tmp_path, ttl_s=600)
    assert env.mode == "image"
    await env.start(force_build=False)
    assert cloud.requests[0] == (
        "POST",
        "/v1/sandboxes",
        {
            "size": "1x2",
            "image": "python:3.12-alpine",
            "persistent": True,
            "egress": {"internet": True},
            "name": "harbor-hello",
            "ttl_s": 600,
        },
    )
    r = await env.exec("echo out; echo err >&2; pwd; exit 4", env={"A": "1"})
    assert r.return_code == 4
    assert r.stdout.splitlines()[0] == "out"
    assert Path(r.stdout.splitlines()[1]).resolve() == (tmp_path / "app").resolve()
    assert r.stderr == "err\n"
    execs = [b for (_, p, b) in cloud.requests if p.endswith("/exec")]
    # The sandbox is the image: no per-command image, nothing linked onto /workspace.
    assert all("image" not in b for b in execs)
    assert not any(".kosa8-persist" in " ".join(b["cmd"]) for b in execs)
    sid = env.sandbox_id
    await env.stop(delete=True)
    assert cloud.sandboxes[sid]["state"] == "deleted"


async def test_template_image_sends_no_image(cloud: FakeCloud, tmp_path: Path) -> None:
    env = make_env(tmp_path, use_task_image=False)
    await env.start(force_build=False)
    assert cloud.requests[0][2] == {"template": "python", "egress": {"internet": True}, "ttl_s": 21600}
    await env.exec("true")
    assert all("image" not in b for (_, p, b) in cloud.requests if p.endswith("/exec"))
    await env.stop(delete=True)


async def test_stop_without_delete_keeps_the_sandbox(cloud: FakeCloud, tmp_path: Path) -> None:
    env = make_env(tmp_path)
    await env.start(force_build=False)
    sid = env.sandbox_id
    await env.stop(delete=False)
    assert cloud.sandboxes[sid]["state"] == "running"


async def test_file_and_dir_transfer(cloud: FakeCloud, tmp_path: Path) -> None:
    env = make_env(tmp_path)
    await env.start(force_build=False)
    src = tmp_path / "local.bin"
    data = os.urandom(70_000)
    src.write_bytes(data)
    remote = str(tmp_path / "remote" / "f.bin")
    await env.upload_file(src, remote)
    out = tmp_path / "back" / "f.bin"
    await env.download_file(remote, out)
    assert out.read_bytes() == data

    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "a.txt").write_text("A")
    (tree / "sub" / "b.txt").write_text("B")
    rdir = str(tmp_path / "remote_tree")
    await env.upload_dir(tree, rdir)
    assert (Path(rdir) / "sub" / "b.txt").read_text() == "B"
    back = tmp_path / "tree_back"
    await env.download_dir(rdir, back)
    assert (back / "a.txt").read_text() == "A"
    assert (back / "sub" / "b.txt").read_text() == "B"
    assert not any((tmp_path / "ws" / ".kosa8-run").iterdir())

    with pytest.raises(FileNotFoundError):
        await env.download_file(str(tmp_path / "nope"), tmp_path / "x")
    await env.stop(delete=True)


async def test_timeout_raises(cloud: FakeCloud, tmp_path: Path) -> None:
    if not (Path("/usr/bin/timeout").exists() or Path("/bin/timeout").exists()):
        pytest.skip("no timeout binary on this machine")
    env = make_env(tmp_path)
    await env.start(force_build=False)
    with pytest.raises(RuntimeError, match="timed out"):
        await env.exec("sleep 5", timeout_sec=1)


async def test_host_request_limit_raises(cloud: FakeCloud, tmp_path: Path) -> None:
    env = make_env(tmp_path)
    await env.start(force_build=False)
    cloud.fail_exec_with = (502, {"error": "host_failed", "message": "exec failed on the host: The operation was aborted due to timeout"})
    with pytest.raises(RuntimeError, match="request time"):
        await env.exec("sleep 100")


async def test_failed_start_deletes_the_sandbox(cloud: FakeCloud, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = make_env(tmp_path)

    async def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("upload failed")

    monkeypatch.setattr(env, "_upload_environment_dir_after_start", boom)
    with pytest.raises(RuntimeError):
        await env.start(force_build=False)
    assert all(b["state"] == "deleted" for b in cloud.sandboxes.values())


def test_workdir_is_persisted_but_system_dirs_never(tmp_path: Path) -> None:
    env = make_env(tmp_path, persist_dirs=["/tmp", "/usr", "/"], use_task_image=False)
    s = env._make_session(extra_dirs=("/app", "/etc", "/ws-not"))
    assert tuple(s.persist_dirs) == ("/tmp", "/app", "/ws-not")


def test_unknown_options_are_rejected_on_newer_harbor(tmp_path: Path) -> None:
    from harbor_kosa8 import environment as m

    if not m._HARBOR_OPTIONS:
        pytest.skip("Harbor 0.25.0 passes unknown --ek keys through without checking them")
    with pytest.raises(ValueError, match="Unknown option"):
        make_env(tmp_path, nonsense=1)


# Modes, network policy and users ----------------------------------------------


def test_mode_follows_the_task_definition(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    assert env.mode == "image"
    (tmp_path / "environment" / "Dockerfile").write_text("FROM python:3.12-slim\n")
    assert make_env(tmp_path).mode == "image"  # docker_image wins unless force_build
    assert make_env(tmp_path, docker_image=None).mode == "docker"
    assert make_env(tmp_path)._pick_mode(force_build=True) == "docker"
    assert make_env(tmp_path, mode="docker").mode == "docker"
    (tmp_path / "environment" / "docker-compose.yaml").write_text("services: {}\n")
    assert make_env(tmp_path).mode == "docker"


def test_capabilities_and_network_policy() -> None:
    from harbor.models.task.config import NetworkMode, NetworkPolicy

    from harbor_kosa8.environment import egress_for

    caps = Kosa8Environment.capabilities.fget(None)  # type: ignore[attr-defined]
    assert caps.disable_internet and caps.network_allowlist and caps.dynamic_network_policy
    assert egress_for(NetworkPolicy()) == {"internet": True}
    assert egress_for(NetworkPolicy(network_mode=NetworkMode.NO_NETWORK)) == {"internet": False}
    allow = NetworkPolicy(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=["pypi.org", "*.github.com", "10.0.0.1", "10.1.0.0/16"])
    assert egress_for(allow) == {"internet": False, "allow": ["pypi.org", "*.github.com", "10.0.0.1/32", "10.1.0.0/16"]}


def test_as_user_wraps_only_other_users() -> None:
    from harbor_kosa8.environment import _as_user

    assert _as_user("id", None) == "id"
    assert _as_user("id", "root") == "id"
    assert _as_user("id", 0) == "id"
    assert "runuser -u agent -- sh -c id" in _as_user("id", "agent")
    assert "setpriv --reuid=1000" in _as_user("id", 1000)


async def test_network_policy_changes_go_to_the_egress_api(cloud: FakeCloud, tmp_path: Path) -> None:
    from harbor.models.task.config import NetworkMode, NetworkPolicy

    env = make_env(tmp_path)
    await env.start(force_build=False)
    await env.set_network_policy(NetworkPolicy(network_mode=NetworkMode.NO_NETWORK))
    assert ("PUT", f"/v1/sandboxes/{env.sandbox_id}/egress", {"internet": False}) in cloud.requests
    await env.stop(delete=True)


async def test_a_bigger_task_gets_a_bigger_sandbox(cloud: FakeCloud, tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.task_env_config.cpus = 4
    env.task_env_config.memory_mb = 6144
    await env.start(force_build=False)
    assert cloud.requests[0][2]["size"] == "4x8"
    await env.stop(delete=True)


# Docker mode --------------------------------------------------------------------

FAKE_DOCKER = Path(__file__).parent / "fakedocker"


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Put the fake docker CLI on PATH and keep Harbor's VM paths in tmp_path."""
    from harbor_kosa8 import environment as m

    monkeypatch.setenv("PATH", f"{FAKE_DOCKER}{os.pathsep}{os.environ['PATH']}")
    log = tmp_path / "docker.log"
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.setattr(m._Kosa8DinD, "_COMPOSE_DIR", str(tmp_path / "vm" / "compose"))
    monkeypatch.setattr(m._Kosa8DinD, "_ENVIRONMENT_DIR", str(tmp_path / "vm" / "environment"))
    return log


def docker_calls(log: Path) -> list[list[str]]:
    import json

    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def make_docker_env(tmp_path: Path, **kwargs: object) -> Kosa8Environment:
    envdir = tmp_path / "environment"
    envdir.mkdir(exist_ok=True)
    (envdir / "Dockerfile").write_text("FROM python:3.12-slim\nCOPY data.txt /data.txt\n")
    (envdir / "data.txt").write_text("context file\n")
    return make_env(tmp_path, docker_image=None, **kwargs)


async def test_dockerfile_task_builds_and_runs_in_the_sandbox(cloud: FakeCloud, docker: Path, tmp_path: Path) -> None:
    env = make_docker_env(tmp_path)
    assert env.mode == "docker"
    await env.start(force_build=False)
    creates = [b for (m, p, b) in cloud.requests if m == "POST" and p == "/v1/sandboxes"]
    # The first one boots the docker base cold and is saved; the trial's starts from the snapshot.
    assert creates[0]["docker"] is True and creates[0]["size"] == "2x4" and creates[0]["image"].startswith("kosa8-template/universal")
    assert creates[1]["snapshot"].startswith("snap_") and creates[1]["egress"] == {"internet": True}
    assert "docker" not in creates[1]
    builder = next(sid for sid, b in cloud.sandboxes.items() if b.get("docker"))
    assert cloud.sandboxes[builder]["state"] == "deleted"
    calls = docker_calls(docker)
    compose = [c for c in calls if c[:1] == ["compose"]]
    assert "build" in compose[0] and "up" in compose[1]
    assert (tmp_path / "vm" / "environment" / "data.txt").read_text() == "context file\n"
    build = next(c for c in calls if c[:1] == ["compose"] and "build" in c)
    assert any(f.endswith("docker-compose-build.yaml") for f in build)

    r = await env.exec("echo hi > f.txt && cat f.txt && echo $FOO", cwd=str(tmp_path), env={"FOO": "bar"})
    assert (r.return_code, r.stdout) == (0, "hi\nbar\n")
    last = docker_calls(docker)[-1]
    assert last[:1] == ["compose"] and "exec" in last and "main" in last
    assert ["-e", "FOO=bar"] == last[last.index("-e") : last.index("-e") + 2]

    src = tmp_path / "up.bin"
    src.write_bytes(os.urandom(5000))
    dst = str(tmp_path / "in-container" / "up.bin")
    await env.upload_file(src, dst)
    back = tmp_path / "back.bin"
    await env.download_file(dst, back)
    assert back.read_bytes() == src.read_bytes()
    sid = env.sandbox_id
    await env.stop(delete=True)
    assert cloud.sandboxes[sid]["state"] == "deleted"

    # A second trial reuses the docker base snapshot: no cold boot.
    env2 = make_docker_env(tmp_path)
    n = len(cloud.requests)
    await env2.start(force_build=False)
    later = [b for (m, p, b) in cloud.requests[n:] if m == "POST" and p == "/v1/sandboxes"]
    assert len(later) == 1 and "snapshot" in later[0]
    await env2.stop(delete=True)


async def test_docker_mode_without_the_base_snapshot_boots_cold(cloud: FakeCloud, docker: Path, tmp_path: Path) -> None:
    env = make_docker_env(tmp_path, reuse_docker_base=False, size="4x8")
    await env.start(force_build=False)
    creates = [b for (m, p, b) in cloud.requests if m == "POST" and p == "/v1/sandboxes"]
    assert len(creates) == 1 and creates[0]["docker"] is True and creates[0]["size"] == "4x8"
    assert not any(p.endswith("/snapshots") for (_, p, _) in cloud.requests)
    await env.stop(delete=True)


async def test_docker_mode_applies_the_network_policy_after_the_build(cloud: FakeCloud, docker: Path, tmp_path: Path) -> None:
    from harbor.models.task.config import NetworkMode, NetworkPolicy

    env = make_docker_env(tmp_path, reuse_docker_base=False)
    env._network_policy = NetworkPolicy(network_mode=NetworkMode.NO_NETWORK)
    await env.start(force_build=False)
    puts = [(p, b) for (m, p, b) in cloud.requests if m == "PUT" and p.endswith("/egress")]
    assert puts == [(f"/v1/sandboxes/{env.sandbox_id}/egress", {"internet": False})]
    await env.stop(delete=True)


async def test_a_failed_build_deletes_the_sandbox(cloud: FakeCloud, docker: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_COMPOSE_BUILD_EXIT", "1")
    env = make_docker_env(tmp_path, reuse_docker_base=False)
    with pytest.raises(RuntimeError, match="docker compose build failed"):
        await env.start(force_build=False)
    assert all(b["state"] == "deleted" for b in cloud.sandboxes.values())


async def test_a_deleted_base_snapshot_is_rebuilt(cloud: FakeCloud, docker: Path, tmp_path: Path) -> None:
    env = make_docker_env(tmp_path)
    await env.start(force_build=False)
    await env.stop(delete=True)
    for snap in cloud.snapshots.values():
        snap["state"] = "deleted"
    env2 = make_docker_env(tmp_path)
    await env2.start(force_build=False)
    assert len([s for s in cloud.snapshots.values() if s["state"] == "ready"]) == 1
    await env2.stop(delete=True)


async def test_compose_sidecars_are_reachable(cloud: FakeCloud, docker: Path, tmp_path: Path) -> None:
    envdir = tmp_path / "environment"
    envdir.mkdir(exist_ok=True)
    (envdir / "docker-compose.yaml").write_text("services:\n  db:\n    image: redis:7-alpine\n")
    env = make_env(tmp_path, reuse_docker_base=False)
    assert env.mode == "docker"
    await env.start(force_build=False)
    up = next(c for c in docker_calls(docker) if c[:1] == ["compose"] and "up" in c)
    assert any(f.endswith("environment/docker-compose.yaml") for f in up)
    assert any(f.endswith("docker-compose-prebuilt.yaml") for f in up)  # docker_image + compose: prebuilt main
    r = await env.service_exec("echo from-db", service="db")
    assert r.stdout == "from-db\n"
    assert "db" in docker_calls(docker)[-1]
    await env.stop(delete=True)
