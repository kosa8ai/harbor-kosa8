"""Against kosa8 Cloud itself. Skipped unless KOSA8_API_KEY is set.

Creates one sandbox on the `python` template's own image and deletes it.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

from harbor_kosa8 import Kosa8Environment

pytestmark = pytest.mark.skipif(not os.environ.get("KOSA8_API_KEY"), reason="KOSA8_API_KEY is not set")


async def test_live_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "environment").mkdir()
    env = Kosa8Environment(
        environment_dir=tmp_path / "environment",
        environment_name="live",
        session_id="live__k8__env",
        trial_paths=TrialPaths(trial_dir=tmp_path / "trial"),
        task_env_config=EnvironmentConfig(workdir="/app"),
        use_task_image=False,
        ttl_s=1800,
    )
    await env.start(force_build=False)
    try:
        r = await env.exec("echo hello > note.txt && pwd && cat note.txt")
        assert r.return_code == 0
        assert r.stdout.splitlines() == ["/app", "hello"]
        r = await env.exec("cat /app/note.txt")  # a new container, same disk
        assert r.stdout.strip() == "hello"
        src = tmp_path / "in.bin"
        src.write_bytes(os.urandom(100_000))
        await env.upload_file(src, "/logs/agent/in.bin")
        await env.download_file("/logs/agent/in.bin", tmp_path / "out.bin")
        assert (tmp_path / "out.bin").read_bytes() == src.read_bytes()
    finally:
        await env.stop(delete=True)


async def test_live_task_image_keeps_installs_between_commands(tmp_path: Path) -> None:
    """Image mode: the sandbox boots from the task's docker_image, and a
    package installed by one command is there for the next."""
    (tmp_path / "environment").mkdir()
    env = Kosa8Environment(
        environment_dir=tmp_path / "environment",
        environment_name="live-image",
        session_id="live-image__k8__env",
        trial_paths=TrialPaths(trial_dir=tmp_path / "trial"),
        task_env_config=EnvironmentConfig(docker_image="ubuntu:24.04", workdir="/app"),
        ttl_s=1800,
    )
    assert env.mode == "image"
    await env.start(force_build=False)
    try:
        r = await env.exec(
            "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq jq >/dev/null && echo ok", timeout_sec=300
        )
        assert r.return_code == 0, r.stderr
        r = await env.exec("echo '{\"a\": 7}' | jq .a && pwd && grep -c Ubuntu /etc/os-release")
        assert r.stdout.split()[:2] == ["7", "/app"]
    finally:
        await env.stop(delete=True)


async def test_live_dockerfile_only_task(tmp_path: Path) -> None:
    """Docker mode: a task with only environment/Dockerfile is built inside the sandbox."""
    envdir = tmp_path / "environment"
    envdir.mkdir()
    (envdir / "Dockerfile").write_text("FROM python:3.12-slim\nWORKDIR /srv\nCOPY note.txt /srv/note.txt\n")
    (envdir / "note.txt").write_text("from the build context\n")
    env = Kosa8Environment(
        environment_dir=envdir,
        environment_name="live-docker",
        session_id="live-docker__k8__env",
        trial_paths=TrialPaths(trial_dir=tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
        ttl_s=1800,
    )
    assert env.mode == "docker"
    await env.start(force_build=False)
    try:
        r = await env.exec("cat note.txt && pip install -q cowsay==6.1 && echo installed")
        assert r.stdout.splitlines()[0] == "from the build context", r.stderr
        r = await env.exec("python -c 'import cowsay; print(cowsay.__name__)'")
        assert r.stdout.strip() == "cowsay"
        src = tmp_path / "in.bin"
        src.write_bytes(os.urandom(50_000))
        await env.upload_file(src, "/srv/in.bin")
        await env.download_file("/srv/in.bin", tmp_path / "out.bin")
        assert (tmp_path / "out.bin").read_bytes() == src.read_bytes()
    finally:
        await env.stop(delete=True)
