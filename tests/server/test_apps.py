"""Apps: records, deploys, checks and their debounce, the migration, and prune. Adapters stay stubbed."""

import asyncio
import hashlib
import json
import os
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from app.server import apps, compose, git, sources, status
from app.server.detect import STAMP
from app.server.forges import Forge, GitHub
from app.server.podman import Podman
from app.server.store import Deployed
from app.server.yard import Tip, Yard
from app.shared import YardError
from tests.server.conftest import FakeCaddy, make_yard


def _clone(yard: Yard, name: str) -> Path:
    """A clone dir with one commit. The HEAD is the deploy sha."""
    root = yard.config.clone(name)
    root.mkdir(parents=True)
    (root / "Containerfile").write_text("FROM scratch\n")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Yard",
        "GIT_AUTHOR_EMAIL": "yard@example.com",
        "GIT_COMMITTER_NAME": "Yard",
        "GIT_COMMITTER_EMAIL": "yard@example.com",
    }
    subprocess.run(["git", "-C", str(root), "init", "-b", "main"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "one"], check=True, capture_output=True, env=env)
    return root


OK_LOG = "== build localhost/heldso:abc\nbuilt 2026-10-05T10:00:00Z\n== started localhost/heldso:abc\n"


class _Apply:
    """Stands in for the deploy container: compose.start, compose.follow, and compose.wait on a fake host.

    A started container prints `text` and exits with `code`; a `fail` container exits 1.
    """

    def __init__(self, code: int = 0, text: str = OK_LOG) -> None:
        self.calls: list[dict] = []
        self.code = code
        self.text = text
        self.host: _Podman | None = None

    async def start(self, config, app, command, project, *, labels, log, mark: str = "") -> int:
        assert self.host is not None
        self.calls.append(
            {"command": command, "app": app, "project": project, "labels": labels, "log": list(log), "mark": mark}
        )
        self.host.record(app, {**labels, "mark": mark} if mark else labels, 0, running=True)
        self.host.pending[app] = ("", 1) if command == "fail" else (self.text, self.code)
        return len(log)

    async def follow(self, config, app, on_line, *, skip: int = 0) -> None:
        assert self.host is not None
        # A container this fake started prints its text; any other is a running deploy that a deploy follows.
        found = self.host.pending.pop(app, None)
        if found is None:
            self.host.events.append(("follow", app))
        text, code = found or ("== the running deploy\n", 0)
        for line in text.splitlines():
            on_line(line)
        self.host.finish(app, code)

    async def wait(self, config, app) -> int:
        assert self.host is not None
        return next(item["ExitCode"] for item in self.host.containers if item["Names"] == [f"deploy-{app}"])


def _connect(monkeypatch: pytest.MonkeyPatch, token: str = "oit_x") -> None:
    """Every forge connected, with a canned token."""
    monkeypatch.setattr(Forge, "connected", lambda self: True)

    async def fake_token(self, repo: str = ""):
        return token

    monkeypatch.setattr(Forge, "token", fake_token)


def _deploy_yard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "heldso", **kw):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app(name, "https://origin.cursor.com/org/app")
    clone = _clone(yard, name)
    _connect(monkeypatch)
    _host, recorder = _hosted(yard, monkeypatch, **kw)

    async def fake_sync(_clone, url, ref, token=""):
        return git.head(clone)

    monkeypatch.setattr(git, "sync", fake_sync)
    return yard, recorder


def _hosted(yard: Yard, monkeypatch: pytest.MonkeyPatch, apply: _Apply | None = None, **kw) -> tuple[_Podman, _Apply]:
    """A fake host: each deploy leaves `deploy-<name>`, and `ps` lists it."""
    host = _Podman(**kw)
    yard.podman = host
    recorder = apply or _Apply()
    recorder.host = host
    monkeypatch.setattr(compose, "start", recorder.start)
    monkeypatch.setattr(compose, "follow", recorder.follow)
    monkeypatch.setattr(compose, "wait", recorder.wait)
    return host, recorder


async def _round(yard: Yard) -> None:
    """One timer round of the check worker: every app, side by side."""
    await asyncio.gather(*(apps.check(yard, app.name) for app in yard.store.list_apps()))


async def _plan(yard: Yard, name: str) -> Deployed | None:
    return await status.get_plan(yard, yard.store.app(name))


async def test_deploy_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    outcome = await apps.deploy(yard, "heldso", cause="push", actor="webhook:origin")
    assert outcome.status == "ok"
    assert outcome.image.startswith("localhost/heldso:")
    assert recorder.calls[0]["command"] == "up"
    # The deploy container carries the record.
    sha = git.head(yard.config.clone("heldso"))
    assert recorder.calls[0]["labels"] == {
        "revision": sha,
        "image": outcome.image,
        "runs": "Containerfile",
        "kind": "containerfile",
        "reason": "found Containerfile",
        "cause": "push",
        "actor": "webhook:origin",
    }
    assert await _plan(yard, "heldso") == Deployed(
        revision=sha, runs="Containerfile", kind="containerfile", reason="found Containerfile", image=outcome.image
    )


async def test_deploy_apply_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app")
    _clone(yard, "heldso")
    _connect(monkeypatch)
    _hosted(yard, monkeypatch, _Apply(code=1, text="build failed\n"))

    async def fake_sync(clone, url, ref, token=""):
        return git.head(clone)

    monkeypatch.setattr(git, "sync", fake_sync)
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "failed"
    assert "apply exited 1" in outcome.error
    assert await _plan(yard, "heldso") is None


async def test_deploy_yard_runs_like_any_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A deploy of Yard replaces this process; the detached container finishes on the host."""
    yard, recorder = _deploy_yard(tmp_path, monkeypatch, name="yard")
    outcome = await apps.deploy(yard, "yard")
    assert outcome.status == "ok"
    assert recorder.calls[0]["command"] == "up"


async def test_deploy_needs_a_repo(tmp_path: Path):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.podman = _Podman()
    yard.store.create_app("yard")
    outcome = await apps.deploy(yard, "yard")
    assert outcome.status == "failed"
    assert "yard app set --repo" in "\n".join(yard.deploys["yard"].lines)


async def test_deploy_needs_a_forge(tmp_path: Path):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.podman = _Podman()
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app")
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "failed"
    assert outcome.error == "origin is not connected. Run yard forge setup origin."


async def test_deploy_skips(tmp_path: Path):
    yard = make_yard(tmp_path)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app")
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "skipped"


async def test_deploy_missing_app(tmp_path: Path):
    yard = make_yard(tmp_path)
    outcome = await apps.deploy(yard, "ghost")
    assert outcome.status == "failed"


async def test_deploy_reverted_when_the_gate_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app")
    _clone(yard, "heldso")
    _connect(monkeypatch)
    _hosted(yard, monkeypatch, _Apply(code=3, text="== revert localhost/heldso:old\n"))

    async def fake_sync(clone, url, ref, token=""):
        return git.head(clone)

    monkeypatch.setattr(git, "sync", fake_sync)
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "reverted"


async def test_a_deploy_labels_the_plan_before_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The second deploy's labels name the plan the first one left, so a failure still names the running plan."""
    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    sha = git.head(yard.config.clone("heldso"))
    await apps.deploy(yard, "heldso")
    recorder.code = 1
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "failed"
    labels = recorder.calls[1]["labels"]
    assert labels["before.revision"] == sha and labels["before.kind"] == "containerfile"
    assert await _plan(yard, "heldso") == Deployed(
        revision=sha, runs="Containerfile", kind="containerfile", reason="found Containerfile", image=outcome.image
    )


async def test_auto_guard_pins_a_moved_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A deploy whose auto answer moves from a template to compose.yml fails with the pin message."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app")
    clone = _stario_clone(yard, "heldso")
    _connect(monkeypatch)
    _host, recorder = _hosted(yard, monkeypatch)

    async def fake_sync(_c, url, ref, token=""):
        return git.head(clone)

    monkeypatch.setattr(git, "sync", fake_sync)
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "ok"
    found_dep = await _plan(yard, "heldso")
    assert found_dep is not None and found_dep.runs == "yard:python-uv"
    # The repo grows a compose.yml: auto would switch kinds. Refuse and ask for a pin.
    (clone / "compose.yml").write_text("services: {}\n")
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "failed"
    assert "auto found compose.yml (compose); the last deploy ran yard:python-uv (containerfile)" in outcome.error
    assert "yard app set --runs compose.yml" in "\n".join(yard.deploys["heldso"].lines)
    assert recorder.calls[1]["command"] == "fail"  # the guard fails before the apply


async def test_first_deploy_writes_the_template_containerfile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    clone = _stario_clone(yard, "heldso")
    (clone / "Containerfile").unlink()

    async def fake_sync(_c, url, ref, token=""):
        return git.head(clone)

    monkeypatch.setattr(git, "sync", fake_sync)
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "ok"
    deployed = await _plan(yard, "heldso")
    assert deployed is not None
    assert deployed.runs == "yard:python-uv" and deployed.template
    stored = (yard.config.app_dir("heldso") / "Containerfile").read_text()
    assert stored.startswith("# Written by Yard")
    assert recorder.calls[0]["project"].env["DOCKERFILE"] == str(yard.config.app_dir("heldso") / "Containerfile")
    assert f"-{deployed.template}" in outcome.image


async def test_template_image_tag_carries_the_stamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    clone = _stario_clone(yard, "heldso")
    (clone / "Containerfile").unlink()

    async def fake_sync(_c, url, ref, token=""):
        return git.head(clone)

    monkeypatch.setattr(git, "sync", fake_sync)
    outcome = await apps.deploy(yard, "heldso")
    sha12 = git.head(clone)[:12]
    deployed = await _plan(yard, "heldso")
    assert deployed is not None
    assert outcome.image == f"localhost/heldso:{sha12}-{deployed.template}"


async def test_deploy_runs_path_missing_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", runs="deploy/x.yml")
    _clone(yard, "heldso")
    _connect(monkeypatch)
    _host, recorder = _hosted(yard, monkeypatch)

    async def fake_sync(clone, url, ref, token=""):
        return git.head(clone)

    monkeypatch.setattr(git, "sync", fake_sync)
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "failed"
    assert "deploy/x.yml is not a file" in outcome.error
    # The apply never ran, so a `fail` deploy container records the deploy and prints its lines.
    call = recorder.calls[0]
    assert call["command"] == "fail" and call["project"] is None
    assert call["labels"]["revision"] == git.head(yard.config.clone("heldso"))
    assert "deploy/x.yml is not a file" in call["labels"]["error"]
    assert call["log"][0].startswith("== sync") and call["log"][-1].startswith("!! ")


async def test_deploy_image_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("db", image="postgres:17")
    _host, recorder = _hosted(yard, monkeypatch)

    async def fake_digest(ref):
        return "sha256:" + "d" * 64

    monkeypatch.setattr(sources, "digest", fake_digest)
    outcome = await apps.deploy(yard, "db")
    assert outcome.status == "ok"
    found = recorder.calls[0]["project"]
    assert found.files == [compose.APP_COMPOSE]
    assert found.env["IMAGE"] == f"postgres:17@sha256:{'d' * 64}"
    assert found.env["SKIP_BUILD"] == "1"
    deployed = await _plan(yard, "db")
    assert deployed is not None
    assert deployed.revision == "sha256:" + "d" * 64
    assert deployed.image == f"postgres:17@sha256:{'d' * 64}" and deployed.kind == "image"


async def test_deploy_image_registry_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("db", image="postgres:17")
    _hosted(yard, monkeypatch)

    async def fake_digest(ref):
        raise YardError(502, "registry", "postgres:17: not found")

    monkeypatch.setattr(sources, "digest", fake_digest)
    outcome = await apps.deploy(yard, "db")
    assert outcome.status == "failed"
    assert "not found" in outcome.error
    assert await _plan(yard, "db") is None


URL_BODY = b"services:\n  app:\n    image: x\n    networks:\n      - yard\n"


async def test_deploy_url_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("umami", compose_url="https://example.com/umami.yml")
    _host, recorder = _hosted(yard, monkeypatch)
    stale = tmp_path / "apps" / "umami" / "compose" / "000000000000.yml"
    stale.parent.mkdir(parents=True)
    stale.write_text("old\n")

    async def fake_fetch(url):
        return URL_BODY

    monkeypatch.setattr(sources, "fetch_file", fake_fetch)
    outcome = await apps.deploy(yard, "umami")
    assert outcome.status == "ok"
    revision = "sha256:" + hashlib.sha256(URL_BODY).hexdigest()
    copy = tmp_path / "apps" / "umami" / "compose" / f"{revision[7:19]}.yml"
    assert copy.is_file()
    found = recorder.calls[0]["project"]
    assert found.files == [str(copy)]
    assert found.env["SKIP_BUILD"] == "1"
    assert "PREVIOUS_COMPOSE_FILE" not in found.env
    deployed = await _plan(yard, "umami")
    assert deployed is not None
    assert deployed.revision == revision and deployed.kind == "compose"
    # The deploy prunes the copies that are neither running nor new.
    assert not stale.exists()

    outcome = await apps.deploy(yard, "umami")
    assert outcome.status == "ok"
    assert recorder.calls[1]["project"].env["PREVIOUS_COMPOSE_FILE"] == str(copy)


async def test_deploy_url_refuses_a_containerfile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("umami", compose_url="https://example.com/umami.yml")
    _hosted(yard, monkeypatch)

    async def fake_fetch(url):
        return b"FROM scratch\n"

    monkeypatch.setattr(sources, "fetch_file", fake_fetch)
    outcome = await apps.deploy(yard, "umami")
    assert outcome.status == "failed"
    assert "a Containerfile needs a repo to build" in outcome.error


async def test_deploy_url_refuses_a_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("umami", compose_url="https://example.com/umami.yml")
    _hosted(yard, monkeypatch)

    async def fake_fetch(url):
        return b"services:\n  app:\n    build: .\n"

    monkeypatch.setattr(sources, "fetch_file", fake_fetch)
    outcome = await apps.deploy(yard, "umami")
    assert outcome.status == "failed"
    assert "cannot build" in outcome.error


PS_HELDSO = (
    '[{"Names":["heldso-app-1"],"State":"running","Image":"localhost/heldso:abc",'
    '"Labels":{"com.docker.compose.project":"heldso","com.docker.compose.service":"app"}}]'
)


def _delete_yard(tmp_path: Path, *, ps: str = "[]") -> tuple[Yard, FakeCaddy]:
    yard = make_yard(tmp_path)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app")
    yard.podman = _Podman(ps=ps)
    caddy = FakeCaddy()
    yard.caddy = caddy
    return yard, caddy


async def test_delete_refuses_the_yard_app(tmp_path: Path):
    yard = make_yard(tmp_path)
    yard.store.create_app("yard")
    with pytest.raises(YardError) as caught:
        await apps.delete(yard, "yard")
    assert caught.value.status == 400
    assert caught.value.code == "forbidden"


async def test_delete_removes_the_site_first(tmp_path: Path):
    yard, caddy = _delete_yard(tmp_path, ps=PS_HELDSO)
    yard.config.site("heldso").parent.mkdir(parents=True)
    yard.config.site("heldso").write_text("heldso.example.com {\n}\n")
    yard.config.site("other").write_text("other.example.com {\n}\n")
    removed = await apps.delete(yard, "heldso")
    assert removed.name == "heldso"
    assert removed.hosts == ["heldso.example.com"]
    assert removed.caddy_error == ""
    assert not yard.config.site("heldso").exists()
    assert yard.config.site("other").exists()
    assert caddy.loads == 1


async def test_delete_keeps_going_when_caddy_refuses(tmp_path: Path):
    yard, _caddy = _delete_yard(tmp_path, ps=PS_HELDSO)
    yard.config.site("heldso").parent.mkdir(parents=True)
    yard.config.site("heldso").write_text("heldso.example.com {\n}\n")
    yard.caddy = FakeCaddy(refuse="caddy POST /load: no socket")
    removed = await apps.delete(yard, "heldso")
    assert "no socket" in removed.caddy_error
    assert yard.store.list_apps() == []


async def test_delete_purges_from_the_deploy_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("db", image="postgres:17")
    host, recorder = _hosted(yard, monkeypatch)
    host.record("db", {"revision": "sha256:" + "a" * 64, "runs": "postgres:17", "kind": "image"}, 0)
    yard.caddy = FakeCaddy()
    await apps.delete(yard, "db")
    assert recorder.calls and recorder.calls[0]["command"] == "purge"
    assert recorder.calls[0]["project"].files == [compose.APP_COMPOSE]


class _Podman(Podman):
    """ps and `image exists` answers for the deploy. `record` adds the deploy container a deploy leaves."""

    def __init__(self, ps: str = "[]", has_image: bool = False) -> None:
        super().__init__("podman", False)
        self.containers: list[dict] = json.loads(ps)
        self.has_image = has_image
        # ("run", app) for each deploy container, ("follow", app) for each joined one, in order.
        self.events: list[tuple[str, str]] = []
        # The (text, exit code) of each started container that no follower has read yet.
        self.pending: dict[str, tuple[str, int]] = {}

    def finish(self, app: str, code: int) -> None:
        """The running deploy container of the app exits with this code."""
        for item in self.containers:
            if item["Names"] == [f"deploy-{app}"]:
                item.update(State="exited", ExitCode=code)

    def record(self, app: str, labels: dict[str, str], code: int, *, running: bool = False) -> None:
        name = f"deploy-{app}"
        self.events.append(("run", app))
        self.containers = [item for item in self.containers if item["Names"] != [name]]
        self.containers.append(
            {
                "Names": [name],
                "State": "running" if running else "exited",
                "ExitCode": 0 if running else code,
                "Labels": {f"yard.{key}": value for key, value in labels.items()},
            }
        )

    async def run(self, *args: str, timeout=None) -> str:
        if args[:1] == ("ps",):
            return json.dumps(self.containers)
        if args[:2] == ("image", "exists"):
            if not self.has_image:
                raise YardError(502, "podman", "podman image exists: no such image")
            return ""
        return "[]"


def _deploy_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "heldso", apply: _Apply | None = None, **kw
) -> tuple[Yard, _Apply]:
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app(name, "https://github.com/org/app")
    clone = _clone(yard, name)
    _connect(monkeypatch)
    _host, recorder = _hosted(yard, monkeypatch, apply, **kw)

    async def fake_sync(_clone, url, ref, token=""):
        return git.head(clone)

    monkeypatch.setattr(git, "sync", fake_sync)
    return yard, recorder


async def test_deploy_reuses_a_local_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard, recorder = _deploy_yard(tmp_path, monkeypatch, has_image=True)
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "ok"
    assert recorder.calls[0]["project"].env["SKIP_BUILD"] == "1"


async def test_deploy_without_the_image_builds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard, recorder = _deploy_yard(tmp_path, monkeypatch, has_image=False)
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "ok"
    assert "SKIP_BUILD" not in recorder.calls[0]["project"].env


NOW = time.time()

IMAGES = json.dumps(
    [
        {"Names": ["localhost/app:ne11"], "Created": int(NOW - 30 * 86400), "Size": 100},
        {"Names": ["localhost/app:0ld"], "Created": int(NOW - 30 * 86400), "Size": 110},
        {"Names": ["localhost/app:st4le"], "Created": int(NOW - 30 * 86400), "Size": 400},
        {"Names": ["localhost/app:fr3sh"], "Created": int(NOW - 2 * 86400), "Size": 500},
        {"Names": ["localhost/busy:t4g"], "Created": int(NOW - 30 * 86400), "Size": 600},
        {"Names": ["docker.io/library/caddy:2"], "Created": int(NOW - 30 * 86400), "Size": 700},
        {"Names": ["localhost/yard-apply"], "Created": int(NOW - 30 * 86400), "Size": 800},
    ]
)


def _yard(tmp_path: Path) -> Yard:
    yard = make_yard(tmp_path, podman_bin="podman")
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main")
    return yard


class _Fake(Podman):
    """The prune host. `system df` shrinks by 1000 bytes after the first call."""

    def __init__(self, images: str = IMAGES) -> None:
        super().__init__("podman", False)
        self.images = images
        self.calls: list[tuple[str, ...]] = []
        self.removed: list[str] = []

    async def run(self, *args: str, timeout=None) -> str:
        self.calls.append(args)
        if args[:1] == ("ps",):
            return (
                '[{"Names":["heldso-app-1"],"State":"running","Image":"localhost/app:ne11",'
                '"Labels":{"com.docker.compose.project":"heldso","com.docker.compose.service":"app"}}]'
            )
        if args[:2] == ("images", "-q"):
            return "aaa\nbbb\n"
        if args[:1] == ("images",):
            return self.images
        if args[:2] == ("image", "prune"):
            return "aaa\nbbb\nccc\n"
        if args[:2] == ("system", "df"):
            size = 5000 if sum(call[:2] == ("system", "df") for call in self.calls) == 1 else 4000
            return json.dumps([{"Type": "Images", "RawSize": size, "RawReclaimable": 0}])
        if args[:1] == ("rmi",):
            self.removed.append(args[1])
            if args[1] == "localhost/busy:t4g":
                raise YardError(502, "podman", "podman rmi localhost/busy:t4g: image is in use")
            return ""
        return "[]"


def test_prune_removes_what_no_app_needs(tmp_path: Path):
    yard = _yard(tmp_path)
    fake = _Fake()
    yard.podman = fake
    found = asdict(asyncio.run(apps.prune(yard, 7, False)))
    images = {row["tag"]: row["kept"] for row in found["images"]}
    assert set(images) == {"localhost/app:0ld", "localhost/app:st4le", "localhost/busy:t4g"}
    assert images["localhost/busy:t4g"] == "image is in use"
    assert fake.removed == ["localhost/app:0ld", "localhost/app:st4le", "localhost/busy:t4g"]
    # Podman prunes the untagged build images older than the days; the store shrank by 1000 bytes.
    assert ("image", "prune", "-f", "--external", "--filter", "until=168h") in fake.calls
    assert found["untagged"] == 3
    assert found["freed"] == 1000


def test_a_refused_untagged_prune_still_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Production, 2026-11-04: Podman removed part of the untagged images, then answered 500.

    The report says why, the store size still counts, and the prune event still lands.
    """
    yard = _yard(tmp_path)
    fake = _Fake()
    real_run = fake.run

    async def refusing(*args: str, timeout=None) -> str:
        if args[:2] == ("image", "prune"):
            fake.calls.append(args)
            raise YardError(
                502, "podman", "podman image prune -f: Error: image used by 5738: image is in use by a container"
            )
        return await real_run(*args, timeout=timeout)

    monkeypatch.setattr(fake, "run", refusing)
    yard.podman = fake
    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(apps.journal, "send", lambda config, event, message, **fields: sent.append((event, fields)))
    found = asdict(asyncio.run(apps.prune(yard, 7, False)))
    assert found["untagged_error"] == "Error: image used by 5738: image is in use by a container"
    assert found["freed"] == 1000
    assert sent and sent[0][0] == "prune" and sent[0][1]["untagged_error"] == found["untagged_error"]


def test_prune_keeps_the_newest_three_of_an_app(tmp_path: Path):
    """Ten builds today: the running one and the three newest stay; the six others go."""
    yard = _yard(tmp_path)
    builds = [{"Names": [f"localhost/app:b{n}"], "Created": int(NOW - n * 600), "Size": 300} for n in range(10)]
    builds.append({"Names": ["localhost/app:ne11"], "Created": int(NOW - 7200), "Size": 300})
    fake = _Fake(json.dumps(builds))
    yard.podman = fake
    found = asdict(asyncio.run(apps.prune(yard, 7, False)))
    assert sorted(row["tag"] for row in found["images"]) == [f"localhost/app:b{n}" for n in range(3, 10)]


def test_prune_dry_run_removes_nothing(tmp_path: Path):
    yard = _yard(tmp_path)
    fake = _Fake()
    yard.podman = fake
    found = asdict(asyncio.run(apps.prune(yard, 7, True)))
    assert found["dry"]
    assert found["untagged"] == 2
    assert found["freed"] == 0
    assert not fake.removed
    assert not any(call[:2] in (("image", "prune"), ("system", "df")) for call in fake.calls)


def _stario_clone(yard: Yard, name: str) -> Path:
    clone = yard.config.clone(name)
    clone.mkdir(parents=True, exist_ok=True)
    (clone / "pyproject.toml").write_text('[project]\ndependencies = ["stario>=5"]\n')
    (clone / "uv.lock").write_text("lock")
    (clone / "app").mkdir()
    (clone / "app" / "main.py").write_text("")
    subprocess.run(["git", "-C", str(clone), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(clone), "-c", "user.email=t@t", "-c", "user.name=t", "add", "."],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(clone), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "one"],
        check=True,
        capture_output=True,
    )
    return clone


async def test_a_running_deploy_counts_as_tried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """While deploy-yard runs, the check sees its revision as tried. After exit 0 that revision runs."""
    yard, recorder = _deploy_github(tmp_path, monkeypatch, name="yard")
    sha = git.head(yard.config.clone("yard"))
    host = recorder.host
    assert host is not None
    host.record("yard", {"revision": sha, "runs": "Containerfile", "kind": "containerfile"}, 0, running=True)
    monkeypatch.setattr(git, "remote_tip", lambda *a, **kw: asyncio.sleep(0, sha))
    await apps.check(yard, "yard")
    assert not recorder.calls
    host.finish("yard", 0)
    plan = await _plan(yard, "yard")
    assert plan is not None and plan.revision == sha


async def test_check_forge_mints_a_token_per_installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Two accounts on one forge each get their owner's token to ls-remote."""
    yard = make_yard(tmp_path)
    yard.store.create_app("heldso", "https://github.com/Bobowski/app", ref="main", trigger="push")
    yard.store.create_app("other", "https://github.com/stariodev/tool", ref="main", trigger="push")
    github = yard.forge_named("github")
    github.save(
        app_id="42",
        installations=[
            {"id": "101", "account": "Bobowski", "selection": "all"},
            {"id": "202", "account": "stariodev", "selection": "all"},
        ],
    )
    minted: list[str] = []

    async def fake_token(self, repo: str = ""):
        minted.append(repo)
        return f"tok:{repo}"

    seen: list[tuple[str, str]] = []

    async def fake_tip(_clone, url, ref, token=""):
        seen.append((url, token))
        return "same123"

    async def fake_deploy(host, name, **_):
        return None

    monkeypatch.setattr(GitHub, "token", fake_token)
    monkeypatch.setattr(git, "remote_tip", fake_tip)
    monkeypatch.setattr(apps, "deploy", fake_deploy)
    monkeypatch.setattr(Forge, "connected", lambda self: True)
    yard.podman = _Podman()
    await _round(yard)
    assert sorted(minted) == ["https://github.com/Bobowski/app", "https://github.com/stariodev/tool"]
    assert sorted(seen) == [
        ("https://github.com/Bobowski/app.git", "tok:https://github.com/Bobowski/app"),
        ("https://github.com/stariodev/tool.git", "tok:https://github.com/stariodev/tool"),
    ]


async def test_check_all_deploys_a_moved_tip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    yard.store.create_app("manual-app", "https://origin.cursor.com/org/other", ref="main", trigger="manual")
    yard.podman = _Podman()
    _connect(monkeypatch)

    tips = {"heldso": "abc123"}
    deployed: list[str] = []

    async def fake_tip(clone, url, ref, token=""):
        return tips.get(clone.parent.name, "")

    async def fake_deploy(host, name, **_):
        deployed.append(name)
        return None

    monkeypatch.setattr(git, "remote_tip", fake_tip)
    monkeypatch.setattr(apps, "deploy", fake_deploy)
    await _round(yard)
    assert deployed == ["heldso"]
    assert yard.tips["heldso"].revision == "abc123"


async def test_a_round_does_not_wait_on_a_slow_deploy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Two moved apps: web deploys while build still builds. Each check lists the containers once."""
    yard = make_yard(tmp_path)
    yard.store.create_app("build", "https://origin.cursor.com/org/build", ref="main", trigger="push")
    yard.store.create_app("web", "https://origin.cursor.com/org/web", ref="main", trigger="push")
    host = _Podman()
    calls: list[tuple[str, ...]] = []
    real_run = host.run

    async def counted(*args: str, timeout=None) -> str:
        calls.append(args)
        return await real_run(*args, timeout=timeout)

    monkeypatch.setattr(host, "run", counted)
    yard.podman = host
    _connect(monkeypatch)
    gate = asyncio.Event()
    started: list[str] = []

    async def fake_tip(clone, url, ref, token=""):
        return "abc123"

    async def fake_deploy(host, name, **_):
        started.append(name)
        if name == "build":
            await gate.wait()
        return None

    monkeypatch.setattr(git, "remote_tip", fake_tip)
    monkeypatch.setattr(apps, "deploy", fake_deploy)
    round_ = asyncio.ensure_future(_round(yard))
    for _ in range(20):
        await asyncio.sleep(0)
    assert sorted(started) == ["build", "web"]
    assert not round_.done()
    gate.set()
    await round_
    assert [args[0] for args in calls].count("ps") == 2


async def test_a_waiting_deploy_keeps_the_running_job(tmp_path: Path):
    """A second deploy waits on the lock. Until it holds it, the running job stays the one a follower reads."""
    yard = make_yard(tmp_path)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main")
    async with yard.lock("heldso"):
        first = apps._new_job(yard, "heldso", "manual", "")
        waiting = asyncio.ensure_future(apps.deploy(yard, "heldso"))
        await asyncio.sleep(0)
        assert yard.deploys["heldso"] is first
    await waiting
    assert yard.deploys["heldso"] is not first


async def test_a_new_runs_deploys_once_at_the_next_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """`yard app set --runs ops/compose.yml` on a push app: the commit is the same, but the plan moved.

    The next check deploys it. When that deploy fails, the check does not try the same plan again.
    """
    yard = make_yard(tmp_path)
    yard.store.create_app(
        "heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push", runs="ops/compose.yml"
    )
    _connect(monkeypatch)
    deployed: list[str] = []

    async def fake_tip(clone, url, ref, token=""):
        return "same123"

    async def fake_deploy(host, name, **_):
        deployed.append(name)
        return None

    monkeypatch.setattr(git, "remote_tip", fake_tip)
    monkeypatch.setattr(apps, "deploy", fake_deploy)
    host = _Podman()
    host.record("heldso", {"revision": "same123", "runs": "compose.yml", "kind": "compose"}, 0)
    yard.podman = host
    await _round(yard)
    assert deployed == ["heldso"]

    # The deploy of the new plan failed: the old plan still runs, and the tried one is not tried again.
    labels = {"revision": "same123", "runs": "ops/compose.yml", "kind": "compose"}
    host.record("heldso", {**labels, "before.revision": "same123", "before.runs": "compose.yml"}, 1)
    await _round(yard)
    assert deployed == ["heldso"]


async def test_an_auto_app_ignores_the_resolved_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Auto records the answer it resolved; the check compares the commit only, as before."""
    yard = make_yard(tmp_path)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    _connect(monkeypatch)

    async def fake_tip(clone, url, ref, token=""):
        return "same123"

    async def fake_deploy(host, name, **_):
        raise AssertionError("no deploy")

    monkeypatch.setattr(git, "remote_tip", fake_tip)
    monkeypatch.setattr(apps, "deploy", fake_deploy)
    host = _Podman()
    host.record("heldso", {"revision": "same123", "runs": "compose.yml", "kind": "compose"}, 0)
    yard.podman = host
    await _round(yard)


async def test_check_all_skips_an_unchanged_tip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    _connect(monkeypatch)

    async def fake_tip(clone, url, ref, token=""):
        return "same123"

    async def fake_deploy(host, name, **_):
        raise AssertionError("no deploy")

    monkeypatch.setattr(git, "remote_tip", fake_tip)
    monkeypatch.setattr(apps, "deploy", fake_deploy)
    host = _Podman()
    host.record("heldso", {"revision": "same123", "runs": "Containerfile", "kind": "containerfile"}, 0)
    yard.podman = host
    await _round(yard)
    assert yard.tips["heldso"].revision == "same123"


async def test_a_check_without_origin_reads_no_tip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    seen: list[str] = []

    async def fake_tip(clone, url, ref, token=""):
        seen.append("tip")
        return "abc"

    monkeypatch.setattr(git, "remote_tip", fake_tip)
    await _round(yard)
    assert seen == []
    assert yard.forges["origin.cursor.com"].last_check == ""
    assert "origin is not connected" in yard.tips["heldso"].error


async def test_check_repo_deploys_only_that_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    yard.store.create_app("other", "https://origin.cursor.com/org/other", ref="main", trigger="push")
    yard.podman = _Podman()
    _connect(monkeypatch)
    deployed: list[str] = []

    async def fake_tip(clone, url, ref, token=""):
        return "newsha"

    async def fake_deploy(host, name, **_):
        deployed.append(name)
        return None

    monkeypatch.setattr(git, "remote_tip", fake_tip)
    monkeypatch.setattr(apps, "deploy", fake_deploy)
    apps.check_repo(yard, "https://origin.cursor.com/org/app", "webhook:origin")
    assert yard.wanted == {"heldso": ("push", "webhook:origin")} and yard.wake.is_set()
    await apps.check(yard, "heldso", cause="push", actor="webhook:origin")
    assert deployed == ["heldso"]


async def test_the_worker_checks_an_app_once_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Three pushes while a check runs: that app checks once more after it, not three times."""
    yard = make_yard(tmp_path)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main")
    gate = asyncio.Event()
    seen: list[tuple[str, str]] = []

    async def fake_check(_yard, name, *, cause="check", actor="check"):
        seen.append((name, cause))
        await gate.wait()

    monkeypatch.setattr(apps, "check", fake_check)
    worker = asyncio.ensure_future(apps.loop(yard))
    apps.want(yard, ["heldso"], "push", "webhook:origin")
    for _ in range(5):
        await asyncio.sleep(0)
    assert seen == [("heldso", "push")]
    for _ in range(3):
        apps.want(yard, ["heldso"], "push", "webhook:origin")
        await asyncio.sleep(0)
    assert seen == [("heldso", "push")]
    gate.set()
    for _ in range(10):
        await asyncio.sleep(0)
    assert seen == [("heldso", "push"), ("heldso", "push")]
    assert not yard.wanted and not yard.checking
    worker.cancel()


async def test_the_worker_survives_a_failed_round(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A round that cannot list the apps logs it; the next round still runs."""
    yard = make_yard(tmp_path, check_seconds=0.01)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app")
    real = yard.store.list_apps
    calls: list[str] = []

    def flaky():
        calls.append("list")
        if len(calls) == 1:
            raise OSError("apps/ is not readable")
        return real()

    seen: list[str] = []

    async def fake_check(_yard, name, *, cause="check", actor="check"):
        seen.append(name)

    monkeypatch.setattr(yard.store, "list_apps", flaky)
    monkeypatch.setattr(apps, "check", fake_check)
    worker = asyncio.ensure_future(apps.loop(yard))
    for _ in range(50):
        await asyncio.sleep(0.005)
        if seen:
            break
    worker.cancel()
    assert len(calls) >= 2 and seen[:1] == ["heldso"]


async def test_check_template_moved_deploys_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A new template stamp deploys a push app once; the tried pair is not retried."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    clone = _stario_clone(yard, "heldso")
    _connect(monkeypatch)
    tip_sha = git.head(clone)
    # The apply "fails" (code 1), so the old plan runs; the tried pair on the record stops a retry.
    host, recorder = _hosted(yard, monkeypatch, _Apply(code=1, text="boom"))
    labels = {"revision": tip_sha, "runs": "yard:python-uv", "kind": "containerfile", "template": "oldtpl12"}
    host.record("heldso", labels, 0)

    async def fake_tip(_c, url, ref, token=""):
        return tip_sha

    monkeypatch.setattr(git, "remote_tip", fake_tip)

    async def fake_sync(_c, url, ref, token=""):
        return tip_sha

    monkeypatch.setattr(git, "sync", fake_sync)
    await _round(yard)  # template moved -> deploy -> fails
    assert len(recorder.calls) == 1
    await _round(yard)  # same (tip, template): tried, no second deploy
    assert len(recorder.calls) == 1
    assert recorder.calls[0]["labels"]["template"] == STAMP
    plan = await _plan(yard, "heldso")
    assert plan is not None and plan.template == "oldtpl12"


async def test_check_source_image_and_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("db", trigger="push", image="postgres:17")
    yard.store.create_app("site", trigger="manual", compose_url="https://example.com/x.yml")
    calls = []

    async def fake_digest(ref):
        calls.append(ref)
        return "sha256:" + "e" * 64

    async def fake_fetch(url):
        calls.append(url)
        return b"body\n"

    monkeypatch.setattr(sources, "digest", fake_digest)
    monkeypatch.setattr(sources, "fetch_file", fake_fetch)
    _hosted(yard, monkeypatch)
    yard.forges = {}
    await _round(yard)
    assert yard.tips["db"].revision == "sha256:" + "e" * 64
    assert yard.tips["site"].revision.startswith("sha256:")
    # push app deployed; manual app only updated tips
    assert await _plan(yard, "db") is not None
    assert await _plan(yard, "site") is None


async def test_check_source_error_and_clear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("db", trigger="push", image="postgres:17")
    _hosted(yard, monkeypatch)

    async def fail(ref):
        raise YardError(502, "registry", "postgres:17: boom")

    monkeypatch.setattr(sources, "digest", fail)
    yard.forges = {}
    await _round(yard)
    assert yard.tips["db"].error == "postgres:17: boom"
    assert await _plan(yard, "db") is None

    async def ok(ref):
        return "sha256:" + "a" * 64

    monkeypatch.setattr(sources, "digest", ok)
    await _round(yard)
    assert yard.tips["db"].error == ""


async def test_check_source_of_two_url_apps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("a", trigger="manual", compose_url="https://example.com/x.yml")
    yard.store.create_app("b", trigger="manual", compose_url="https://example.com/x.yml")
    calls = []

    async def fake_fetch(url):
        calls.append(url)
        return b"body\n"

    monkeypatch.setattr(sources, "fetch_file", fake_fetch)
    yard.forges = {}
    await _round(yard)
    assert calls == ["https://example.com/x.yml"] * 2
    assert yard.tips["a"].revision == yard.tips["b"].revision


async def test_source_deploy_failed_is_not_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("db", trigger="push", image="postgres:17")
    revision = "sha256:" + "a" * 64

    async def fake_digest(ref):
        return revision

    monkeypatch.setattr(sources, "digest", fake_digest)
    host, _failing = _hosted(yard, monkeypatch, _Apply(code=1, text="boom"))
    yard.forges = {}
    await _round(yard)
    assert await _plan(yard, "db") is None
    recorder = _Apply(code=0)
    _hosted(yard, monkeypatch, recorder)
    yard.podman = host
    recorder.host = host
    await _round(yard)
    assert not recorder.calls
    newer = "sha256:" + "b" * 64

    async def fake_digest2(ref):
        return newer

    monkeypatch.setattr(sources, "digest", fake_digest2)
    await _round(yard)
    assert recorder.calls


async def test_check_plan_failure_is_not_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A push app whose plan fails deploys once; the same tip is not retried."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", runs="missing.yml", ref="main", trigger="push")
    clone = _clone(yard, "heldso")
    tip_sha = git.head(clone)
    _connect(monkeypatch)

    async def fake_tip(_c, url, ref, token=""):
        return tip_sha

    async def fake_sync(_c, url, ref, token=""):
        return tip_sha

    monkeypatch.setattr(git, "remote_tip", fake_tip)
    monkeypatch.setattr(git, "sync", fake_sync)
    _host, recorder = _hosted(yard, monkeypatch)
    await _round(yard)  # plan fails: missing.yml is not a file
    assert [call["command"] for call in recorder.calls] == ["fail"]
    await _round(yard)
    assert len(recorder.calls) == 1
    assert "missing.yml is not a file" in recorder.calls[0]["labels"]["error"]


async def test_check_auto_guard_failure_is_not_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A new commit whose answer moves (compose -> template) fails the guard once; the tried plan stops a retry."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    clone = _stario_clone(yard, "heldso")
    tip_sha = git.head(clone)
    _connect(monkeypatch)
    host, recorder = _hosted(yard, monkeypatch)
    host.record("heldso", {"revision": "a" * 40, "runs": "compose.yml", "kind": "compose"}, 0)

    async def fake_tip(_c, url, ref, token=""):
        return tip_sha

    async def fake_sync(_c, url, ref, token=""):
        return tip_sha

    monkeypatch.setattr(git, "remote_tip", fake_tip)
    monkeypatch.setattr(git, "sync", fake_sync)
    await _round(yard)
    assert [call["command"] for call in recorder.calls] == ["fail"]  # the guard failed before the apply
    await _round(yard)
    assert len(recorder.calls) == 1  # and it did not retry the tried plan
    assert host.containers[-1]["ExitCode"] == 1
    assert host.containers[-1]["Labels"]["yard.before.runs"] == "compose.yml"


async def test_check_url_containerfile_is_not_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A URL body that is a Containerfile fails once; the same body is not retried."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("umami", trigger="push", compose_url="https://example.com/x.yml")
    calls = []

    async def fake_fetch(url):
        calls.append(url)
        return b"FROM scratch\n"

    monkeypatch.setattr(sources, "fetch_file", fake_fetch)
    host, _recorder = _hosted(yard, monkeypatch)
    yard.forges = {}
    await _round(yard)  # classify fails: a Containerfile needs a repo
    assert yard.tips["umami"].error == ""
    assert await _plan(yard, "umami") is None
    assert host.containers[-1]["Labels"]["yard.revision"].startswith("sha256:")
    assert len(calls) == 2  # the check and the deploy
    await _round(yard)
    assert len(calls) == 3  # the check only: no new deploy attempt


async def test_a_deploy_writes_a_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard, _recorder = _deploy_yard(tmp_path, monkeypatch)
    outcome = await apps.deploy(yard, "heldso")
    job = yard.deploys["heldso"]
    assert outcome.status == "ok"
    assert job.status == "ok" and job.ended and job.record is not None
    assert job.record["status"] == "ok"
    assert job.lines[0] == "== sync https://origin.cursor.com/org/app main"
    assert any(line.startswith("== runs ") for line in job.lines)
    assert job.lines[-1].startswith(("== ", "hint:", "  ", "Set ", "Or ", "Then "))
    assert job.id and job.cause == "manual"


async def test_start_deploy_returns_the_running_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard, _recorder = _deploy_yard(tmp_path, monkeypatch)
    gate = asyncio.Event()

    follow = compose.follow

    async def slow(*a, **kw):
        gate.set()
        await asyncio.sleep(0.05)
        await follow(*a, **kw)

    monkeypatch.setattr(compose, "follow", slow)
    job = apps.start_deploy(yard, "heldso")
    assert job.status == "running"
    await gate.wait()
    assert apps.start_deploy(yard, "heldso").id == job.id
    await asyncio.sleep(0.1)
    assert job.status == "ok"


async def test_apply_lines_reach_the_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    yard, _recorder = _deploy_yard(tmp_path, monkeypatch)
    await apps.deploy(yard, "heldso")
    lines = yard.deploys["heldso"].lines
    assert "== build localhost/heldso:abc" in lines
    assert lines.index("== build localhost/heldso:abc") < lines.index("== started localhost/heldso:abc")


def test_job_lines_trim_keeps_the_offset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A follower mid-stream loses no line when the buffer trims at JOB_LINES."""
    import app.server.yard as yard_mod

    monkeypatch.setattr(yard_mod, "JOB_LINES", 5)
    job = apps._new_job(make_yard(tmp_path), "x", "manual", "")
    for index in range(7):
        job.push(f"l{index}")
    # Follower pass 1 reads every unseen line (only the last 5 are buffered).
    seen, got = 0, []
    start = max(0, len(job.lines) - (job.pushed - seen))
    got += job.lines[start:]
    seen = job.pushed
    for index in range(7, 12):
        job.push(f"l{index}")
    # Pass 2 emits exactly the five new lines — no repeats, tail complete.
    start = max(0, len(job.lines) - (job.pushed - seen))
    got += job.lines[start:]
    assert len(got) == len(set(got))
    assert got == [f"l{i}" for i in range(2, 12)]


async def test_a_very_long_apply_line_still_deploys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    long_line = "x" * (100 * 1024)
    yard, _recorder = _deploy_yard(tmp_path, monkeypatch, apply=_Apply(text=long_line + "\n"))
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "ok"
    assert long_line in yard.deploys["heldso"].lines


class _Dies(_Apply):
    """The deploy container starts, then the Yard process dies: the follow never returns."""

    async def follow(self, config, app, on_line, *, skip: int = 0) -> None:
        raise asyncio.CancelledError


async def test_a_deploy_reports_its_rev_after_yard_dies_mid_deploy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Production, 2026-11-02 21:28: Yard swapped itself while stario-site deployed b3550ab.

    The old process died before the deploy ended. The deploy container still finished
    on the host, and its labels and exit code give the new rev to the next process.
    """
    yard, recorder = _deploy_yard(tmp_path, monkeypatch, name="stario-site")
    host = recorder.host
    assert host is not None
    clone = yard.config.clone("stario-site")
    old = git.head(clone)
    assert (await apps.deploy(yard, "stario-site")).status == "ok"
    (clone / "README").write_text("two\n")
    for args in (["add", "."], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "two"]):
        subprocess.run(["git", "-C", str(clone), *args], check=True, capture_output=True)
    new = git.head(clone)
    monkeypatch.setattr(compose, "follow", _Dies().follow)
    with pytest.raises(asyncio.CancelledError):
        await apps.deploy(yard, "stario-site")
    plan = await _plan(yard, "stario-site")
    assert plan is not None and plan.revision == old  # the old rev runs while the apply runs

    host.containers[-1].update(State="exited", ExitCode=0)  # the apply ends on the host
    fresh = Yard(yard.config, yard.store)
    fresh.podman = host
    plan = await _plan(fresh, "stario-site")
    assert plan is not None
    assert plan == Deployed(
        revision=new, runs="Containerfile", kind="containerfile", reason="found Containerfile", image=plan.image
    )

    async def no_deploy(*args, **kw):
        raise AssertionError("deployed the same revision again")

    monkeypatch.setattr(apps, "deploy", no_deploy)
    monkeypatch.setattr(git, "remote_tip", lambda *a, **kw: asyncio.sleep(0, new))
    await apps.check(fresh, "stario-site")


async def test_a_running_deploy_container_is_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Production, 2026-11-02 21:25 to 21:28: each push replaced the running deploy-yard.

    A push while deploy-yard runs follows it and never replaces it. When it ends,
    the check runs again and deploys the newer tip once.
    """
    yard, recorder = _deploy_github(tmp_path, monkeypatch, name="yard")
    host = recorder.host
    assert host is not None
    old = "a" * 40
    new = git.head(yard.config.clone("yard"))
    host.record("yard", {"revision": old, "runs": "Containerfile", "kind": "containerfile"}, 0, running=True)
    host.events.clear()
    monkeypatch.setattr(git, "remote_tip", lambda *a, **kw: asyncio.sleep(0, new))
    await apps.check(yard, "yard", cause="push", actor="webhook:github")
    assert host.events == [("follow", "yard")]
    # The followed deploy ran an older revision: the follower asks the worker for another check.
    assert yard.wanted == {"yard": ("check", "check")}
    await apps.check(yard, "yard", cause="push", actor="webhook:github")
    assert host.events == [("follow", "yard"), ("run", "yard")]
    assert [call["labels"]["revision"] for call in recorder.calls] == [new]
    assert recorder.calls[0]["labels"]["before.revision"] == old

    # The new deploy runs for the tip: a second push follows nothing and runs nothing.
    host.events.clear()
    await apps.check(yard, "yard", cause="push", actor="webhook:github")
    assert host.events == []
    assert len(recorder.calls) == 1


async def test_a_deploy_request_joins_the_running_deploy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """After a restart the job is gone, but the container runs: the request follows its log to its end."""
    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    host = recorder.host
    assert host is not None
    host.record("heldso", {"revision": "b" * 40, "image": "localhost/heldso:bbbbbbbbbbbb"}, 0, running=True)

    async def no_sync(*args, **kw):
        raise AssertionError("synced the clone under a running build")

    monkeypatch.setattr(git, "sync", no_sync)
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "ok" and "heldso" in yard.wanted
    assert outcome.image == "localhost/heldso:bbbbbbbbbbbb"
    assert "== the running deploy" in yard.deploys["heldso"].lines
    assert not recorder.calls


async def test_a_crash_in_the_plan_is_recorded_and_not_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A repo file that trips a detector with a plain exception still leaves the fail record; the tip is not retried."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    clone = _clone(yard, "heldso")
    (clone / "Containerfile").unlink()
    # A TOML string where the detectors read a table.
    (clone / "pyproject.toml").write_text('project = "broken"\n')
    (clone / "uv.lock").write_text("version = 1\n")
    tip_sha = git.head(clone)
    _connect(monkeypatch)
    syncs = []

    async def fake_tip(_c, url, ref, token=""):
        return tip_sha

    async def fake_sync(_c, url, ref, token=""):
        syncs.append(ref)
        return tip_sha

    monkeypatch.setattr(git, "remote_tip", fake_tip)
    monkeypatch.setattr(git, "sync", fake_sync)
    _host, recorder = _hosted(yard, monkeypatch)
    await _round(yard)
    assert [call["command"] for call in recorder.calls] == ["fail"]
    assert recorder.calls[0]["labels"]["revision"] == tip_sha
    assert recorder.calls[0]["labels"]["error"]
    await _round(yard)
    assert len(syncs) == 1


async def test_delete_refuses_while_a_deploy_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A delete during a deploy found no plan to purge, and the deploy then started the containers of a gone app."""
    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    yard.caddy = FakeCaddy()
    entered, release = asyncio.Event(), asyncio.Event()
    follow = compose.follow

    async def gated(*args, **kw):
        entered.set()
        await release.wait()
        await follow(*args, **kw)

    monkeypatch.setattr(compose, "follow", gated)
    job = apps.start_deploy(yard, "heldso")
    await entered.wait()
    with pytest.raises(YardError) as caught:
        await apps.delete(yard, "heldso")
    assert caught.value.status == 409
    assert yard.store.app("heldso").name == "heldso"
    release.set()
    while job.status == "running":
        await asyncio.sleep(0.01)
    assert job.status == "ok"
    await apps.delete(yard, "heldso")
    assert [call["command"] for call in recorder.calls] == ["up", "purge"]
    assert yard.store.list_apps() == []


async def test_delete_refuses_while_a_deploy_container_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """After a Yard restart no lock is held, but the running deploy container still is the deploy."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("db", image="postgres:17")
    host, recorder = _hosted(yard, monkeypatch)
    host.record("db", {"revision": "sha256:" + "a" * 64, "kind": "image"}, 0, running=True)
    yard.caddy = FakeCaddy()
    with pytest.raises(YardError) as caught:
        await apps.delete(yard, "db")
    assert caught.value.status == 409
    assert not recorder.calls
    host.finish("db", 0)
    await apps.delete(yard, "db")
    assert [call["command"] for call in recorder.calls] == ["purge"]


async def test_a_deploy_does_not_start_blind_when_podman_ps_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A `podman ps` that fails (a timeout under a heavy build) read as "no containers". The deploy then ran
    with no plan before it: no revert image for a failed up, and its labels dropped what the app runs."""
    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    sha = git.head(yard.config.clone("heldso"))
    first = await apps.deploy(yard, "heldso")
    assert first.status == "ok"
    host = recorder.host
    assert host is not None
    real_run = host.run
    failed = []

    async def flaky(*args, timeout=None):
        if args[:1] == ("ps",) and not failed:
            failed.append(args)
            raise YardError(502, "podman", "podman ps -a --format json: timed out")
        return await real_run(*args, timeout=timeout)

    monkeypatch.setattr(host, "run", flaky)
    recorder.code = 1
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "failed"
    assert "timed out" in outcome.error
    # No deploy container started on a blind read: the record still names what runs.
    assert len(recorder.calls) == 1
    plan = await _plan(yard, "heldso")
    assert plan is not None and plan.revision == sha


async def test_delete_stops_when_podman_ps_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A failed `podman ps` read as no containers: the delete found no plan, ran no purge, and removed the record."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("db", image="postgres:17")
    host, recorder = _hosted(yard, monkeypatch)
    host.record("db", {"revision": "sha256:" + "a" * 64, "kind": "image"}, 0)
    yard.caddy = FakeCaddy()
    real_run = host.run

    async def down(*args, timeout=None):
        if args[:1] == ("ps",):
            raise YardError(502, "podman", "podman ps -a --format json: timed out")
        return await real_run(*args, timeout=timeout)

    monkeypatch.setattr(host, "run", down)
    with pytest.raises(YardError) as caught:
        await apps.delete(yard, "db")
    assert caught.value.status == 502
    assert yard.store.app("db").name == "db"
    monkeypatch.setattr(host, "run", real_run)
    await apps.delete(yard, "db")
    assert [call["command"] for call in recorder.calls] == ["purge"]


async def test_delete_reports_a_failed_purge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A purge that exits non-zero leaves the containers up. The delete went on and said nothing."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("db", image="postgres:17")
    host, recorder = _hosted(yard, monkeypatch, _Apply(code=1, text="Error: no such network\n"))
    host.record("db", {"revision": "sha256:" + "a" * 64, "kind": "image"}, 0)
    yard.caddy = FakeCaddy()
    removed = await apps.delete(yard, "db")
    assert [call["command"] for call in recorder.calls] == ["purge"]
    assert removed.purge_error == "the purge exited 1; read why: yard logs deploy-db"
    assert yard.store.list_apps() == []


def _hang_the_build(monkeypatch: pytest.MonkeyPatch, recorder: _Apply, *lines: str) -> dict:
    """The next followed deploy container prints `lines` and then hangs until compose.stop ends it (exit 137).

    "{mark}" in a line becomes the deploy's mark, as apply.sh prints it.

    Every later container (the `fail` record) runs as the fake host runs it. `state` counts the stops.
    """
    host = recorder.host
    assert host is not None
    state: dict[str, Any] = {"stops": 0, "hung": True}
    stopped = asyncio.Event()
    real_follow = recorder.follow

    async def follow(config, app, on_line, *, skip: int = 0) -> None:
        if not state["hung"]:
            await real_follow(config, app, on_line, skip=skip)
            return
        state["hung"] = False
        host.pending.pop(app, None)
        mark = next(item for item in host.containers if item["Names"] == [f"deploy-{app}"])["Labels"].get("yard.mark")
        for line in lines:
            on_line(line.replace("{mark}", mark or ""))
        await stopped.wait()

    async def stop(config, app) -> None:
        state["stops"] += 1
        host.finish(app, 137)
        stopped.set()

    monkeypatch.setattr(compose, "follow", follow)
    monkeypatch.setattr(compose, "stop", stop)
    state["release"] = stopped
    return state


async def test_a_hung_deploy_is_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A build that hangs held the app's deploy lock for good: no check or deploy of the app ran again."""
    from dataclasses import replace

    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    yard.config = replace(yard.config, deploy_seconds=0.2)
    state = _hang_the_build(monkeypatch, recorder, "== build localhost/heldso:abc")
    outcome = await asyncio.wait_for(apps.deploy(yard, "heldso"), 5)
    assert state["stops"] == 1
    assert outcome.status == "failed"
    assert outcome.error == "deploy-heldso built past 0.2 s (YARD_DEPLOY_SECONDS); Yard stopped it"
    # The fail container is the record: it names the tried plan and keeps the plan before it.
    assert [call["command"] for call in recorder.calls] == ["up", "fail"]
    assert recorder.calls[1]["labels"]["error"] == outcome.error
    assert not yard.lock("heldso").locked()


async def test_a_disk_error_in_the_plan_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An OSError (a full disk) is the host, not the repo: no fail record, and the next check deploys."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    clone = _clone(yard, "heldso")
    sha = git.head(clone)
    _connect(monkeypatch)

    async def tip(*args, **kw):
        return sha

    monkeypatch.setattr(git, "remote_tip", tip)
    monkeypatch.setattr(git, "sync", tip)
    _host, recorder = _hosted(yard, monkeypatch)
    real_plan = apps._plan
    full = {"on": True}

    def plan(*args, **kw):
        if full["on"]:
            raise OSError(28, "No space left on device")
        return real_plan(*args, **kw)

    monkeypatch.setattr(apps, "_plan", plan)
    await _round(yard)
    assert recorder.calls == []
    assert "No space left on device" in "\n".join(yard.deploys["heldso"].lines)
    full["on"] = False
    await _round(yard)
    assert [call["command"] for call in recorder.calls] == ["up"]


async def test_a_running_deploy_container_is_bounded_after_a_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """After a Yard restart the follow of a hung deploy-<name> had no limit: it held the lock, and delete got 409."""
    from dataclasses import replace

    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    yard.config = replace(yard.config, deploy_seconds=0.2)
    yard.caddy = FakeCaddy()
    host = recorder.host
    assert host is not None
    host.record("heldso", {"revision": "a" * 40, "kind": "containerfile", "runs": "Containerfile"}, 0, running=True)
    state = _hang_the_build(monkeypatch, recorder, "== build localhost/heldso:aaaaaaaaaaaa")
    outcome = await asyncio.wait_for(apps.deploy(yard, "heldso"), 5)
    assert state["stops"] == 1
    assert outcome.status == "failed"
    assert outcome.sha == "a" * 40
    assert "built past 0.2 s" in outcome.error
    assert not yard.lock("heldso").locked()
    # The follower asks no new check: the stopped revision counts as tried.
    assert "heldso" not in yard.wanted
    await apps.delete(yard, "heldso")


async def test_the_limit_counts_from_the_container_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A deploy container that started an hour ago is past a 30-minute limit at once."""
    from datetime import UTC, datetime, timedelta

    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    host = recorder.host
    assert host is not None
    host.record("heldso", {"revision": "a" * 40, "kind": "containerfile", "runs": "Containerfile"}, 0, running=True)
    host.containers[-1]["StartedAt"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    state = _hang_the_build(monkeypatch, recorder, "== build localhost/heldso:aaaaaaaaaaaa")
    begun = time.monotonic()
    outcome = await asyncio.wait_for(apps.deploy(yard, "heldso"), 5)
    assert time.monotonic() - begun < 1
    assert state["stops"] == 1
    assert "built past 1800 s" in outcome.error


async def test_the_limit_does_not_stop_compose_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Once apply.sh starts compose, a stop could leave the app half replaced: `up --wait` has its own limit."""
    from dataclasses import replace

    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    yard.config = replace(yard.config, deploy_seconds=0.1)
    state = _hang_the_build(
        monkeypatch, recorder, "== build localhost/heldso:abc", "== pull", "== start localhost/heldso:abc [{mark}]"
    )
    task = asyncio.ensure_future(apps.deploy(yard, "heldso"))
    await asyncio.sleep(0.4)
    assert not task.done() and state["stops"] == 0
    # compose up ends by itself.
    assert recorder.host is not None
    recorder.host.finish("heldso", 0)
    state["release"].set()
    outcome = await asyncio.wait_for(task, 5)
    assert outcome.status == "ok" and state["stops"] == 0


async def test_a_stop_that_hangs_still_frees_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A wedged Podman: the stop and the wait after it are bounded too."""
    from dataclasses import replace

    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    yard.config = replace(yard.config, deploy_seconds=0.1)
    _hang_the_build(monkeypatch, recorder, "== build localhost/heldso:abc")

    async def wedged(config, app) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(compose, "stop", wedged)
    monkeypatch.setattr(compose, "STOP_SECONDS", 0.2)
    outcome = await asyncio.wait_for(apps.deploy(yard, "heldso"), 5)
    assert outcome.status == "failed"
    assert "did not stop in 0.2 s" in outcome.error
    assert not yard.lock("heldso").locked()


async def test_a_timed_out_revision_is_not_retried_and_says_why(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A build that hangs would hang on every check: the revision counts as tried, and the record says so."""
    yard = make_yard(tmp_path, skip_deploy=False, deploy_seconds=0.2)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    clone = _clone(yard, "heldso")
    sha = git.head(clone)
    _connect(monkeypatch)

    async def tip(*args, **kw):
        return sha

    monkeypatch.setattr(git, "remote_tip", tip)
    monkeypatch.setattr(git, "sync", tip)
    _host, recorder = _hosted(yard, monkeypatch)
    _hang_the_build(monkeypatch, recorder, "== build localhost/heldso:abc")
    await _round(yard)
    await _round(yard)
    await _round(yard)
    assert [call["command"] for call in recorder.calls] == ["up", "fail"]
    record = await status.last_deploy(yard, "heldso")
    assert record is not None and record.status == "failed"
    assert record.error == "deploy-heldso built past 0.2 s (YARD_DEPLOY_SECONDS); Yard stopped it"


async def test_the_delete_refusal_names_the_way_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A hung deploy container blocks the delete: the answer names the command that stops it."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("db", image="postgres:17")
    host, _recorder = _hosted(yard, monkeypatch)
    host.record("db", {"revision": "sha256:" + "a" * 64, "kind": "image"}, 0, running=True)
    with pytest.raises(YardError) as caught:
        await apps.delete(yard, "db")
    assert "sudo -u yard podman stop deploy-db" in caught.value.help_text


@pytest.mark.parametrize("runs", ["", "Containerfile"])
async def test_a_branch_gone_from_the_remote_is_a_check_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runs: str
):
    """remote_tip answers "" for a deleted branch. That read as a moved revision: a failed deploy replaced the
    good record, and with an explicit runs a new fail container came on every check."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push", runs=runs)
    clone = _clone(yard, "heldso")
    sha = git.head(clone)
    _connect(monkeypatch)
    state = {"tip": sha}

    async def tip(*args, **kw):
        return state["tip"]

    async def sync(*args, **kw):
        if not state["tip"]:
            raise YardError(502, "git", "fatal: couldn't find remote ref main")
        return sha

    monkeypatch.setattr(git, "remote_tip", tip)
    monkeypatch.setattr(git, "sync", sync)
    _host, recorder = _hosted(yard, monkeypatch)
    await _round(yard)
    state["tip"] = ""
    for _ in range(3):
        await _round(yard)
    assert [call["command"] for call in recorder.calls] == ["up"]
    record = await status.last_deploy(yard, "heldso")
    assert record is not None and record.status == "ok" and record.sha == sha
    assert yard.tips["heldso"].error == "main is not a branch or a tag on https://origin.cursor.com/org/app"


def _pinned_remote(tmp_path: Path) -> tuple[Path, Path, str]:
    """A real bare remote: main with a Containerfile, tag v1 on its first commit. Returns (remote, work, sha)."""
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Yard",
        "GIT_AUTHOR_EMAIL": "yard@example.com",
        "GIT_COMMITTER_NAME": "Yard",
        "GIT_COMMITTER_EMAIL": "yard@example.com",
    }
    work, remote = tmp_path / "work", tmp_path / "remote.git"
    work.mkdir()

    def run(*args: str, cwd: Path = work) -> str:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout

    run("init", "-b", "main")
    (work / "Containerfile").write_text("FROM scratch\n")
    run("add", ".")
    run("commit", "-m", "one")
    run("tag", "v1")
    run("init", "--bare", str(remote), cwd=tmp_path)
    run("push", str(remote), "main", "v1")
    return remote, work, run("rev-parse", "HEAD").strip()


@pytest.mark.parametrize("pin", ["v1", "sha"])
async def test_an_app_on_a_tag_or_a_sha_checks_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: str):
    """A tag or a full sha has a tip: no check error, no deploy on every check, and a manual deploy works."""
    remote, _work, sha = _pinned_remote(tmp_path)
    yard = make_yard(tmp_path / "yard", skip_deploy=False)
    ref = sha if pin == "sha" else pin
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref=ref, trigger="push")
    _connect(monkeypatch)
    monkeypatch.setattr(apps, "clone_url", lambda repo: str(remote))
    _host, recorder = _hosted(yard, monkeypatch)
    for _ in range(3):
        await _round(yard)
    assert yard.tips["heldso"].error == ""
    assert yard.tips["heldso"].revision == sha
    assert [call["command"] for call in recorder.calls] == ["up"]
    assert recorder.calls[0]["labels"]["revision"] == sha
    outcome = await apps.deploy(yard, "heldso")
    assert outcome.status == "ok" and outcome.sha == sha


async def test_a_moved_tag_deploys_the_new_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    remote, work, sha = _pinned_remote(tmp_path)
    yard = make_yard(tmp_path / "yard", skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="v1", trigger="push")
    _connect(monkeypatch)
    monkeypatch.setattr(apps, "clone_url", lambda repo: str(remote))
    _host, recorder = _hosted(yard, monkeypatch)
    await _round(yard)
    env = {**os.environ, "GIT_COMMITTER_NAME": "Y", "GIT_COMMITTER_EMAIL": "y@e", "GIT_AUTHOR_NAME": "Y"}
    env["GIT_AUTHOR_EMAIL"] = "y@e"
    (work / "readme.txt").write_text("two\n")
    for args in (["add", "."], ["commit", "-m", "two"], ["tag", "-f", "v1"], ["push", "-f", str(remote), "v1"]):
        subprocess.run(["git", *args], cwd=work, check=True, capture_output=True, env=env)
    newer = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True).stdout.strip()
    await _round(yard)
    await _round(yard)
    assert [call["labels"]["revision"] for call in recorder.calls] == [sha, newer]


async def test_a_deleted_branch_is_a_check_error_with_real_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    remote, work, sha = _pinned_remote(tmp_path)
    yard = make_yard(tmp_path / "yard", skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    _connect(monkeypatch)
    monkeypatch.setattr(apps, "clone_url", lambda repo: str(remote))
    _host, recorder = _hosted(yard, monkeypatch)
    await _round(yard)
    subprocess.run(["git", "-C", str(remote), "update-ref", "-d", "refs/heads/main"], check=True, capture_output=True)
    await _round(yard)
    await _round(yard)
    assert [call["command"] for call in recorder.calls] == ["up"]
    assert yard.tips["heldso"].error.startswith("main is not a branch or a tag")


async def test_a_build_line_like_the_up_line_does_not_end_the_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A build that prints '== start db migration' and then hangs switched the limit off: the lock stayed held."""
    from dataclasses import replace

    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    yard.config = replace(yard.config, deploy_seconds=0.2)
    lines = ("STEP 3/5: RUN ./prepare.sh", "== start db migration")
    state = _hang_the_build(monkeypatch, recorder, *lines)

    async def logs(config, app) -> str:
        return "\n".join(lines)

    monkeypatch.setattr(compose, "logs", logs)
    outcome = await asyncio.wait_for(apps.deploy(yard, "heldso"), 5)
    assert state["stops"] == 1
    assert "built past 0.2 s" in outcome.error
    assert not yard.lock("heldso").locked()


async def test_a_restart_past_the_limit_reads_the_log_before_it_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """After a restart, a deploy container that started 31 minutes ago is in `up --wait`. The watch decided before
    `podman logs -f` replayed the history, and stopped it in the middle of up."""
    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    assert recorder.host is not None
    host: _Podman = recorder.host
    mark = "0123456789abcdef"
    labels = {"revision": "a" * 40, "kind": "containerfile", "runs": "Containerfile", "mark": mark}
    host.record("heldso", labels, 0, running=True)
    host.containers[-1]["StartedAt"] = int(time.time()) - 31 * 60
    history = ["== build localhost/heldso:aaaaaaaaaaaa", "built", f"== start localhost/heldso:aaaaaaaaaaaa [{mark}]"]
    healthy = asyncio.Event()
    stops: list[str] = []

    async def follow(config, app, on_line, *, skip: int = 0) -> None:
        await asyncio.sleep(0.05)  # the subprocess starts, then prints the history
        for line in history:
            on_line(line)
        await healthy.wait()  # up --wait waits for the health check
        host.finish(app, 0)

    async def logs(config, app) -> str:
        return "\n".join(history)

    async def stop(config, app) -> None:
        stops.append(app)

    monkeypatch.setattr(compose, "follow", follow)
    monkeypatch.setattr(compose, "logs", logs)
    monkeypatch.setattr(compose, "stop", stop)
    task = asyncio.ensure_future(apps.deploy(yard, "heldso"))
    await asyncio.sleep(0.3)
    assert not task.done() and stops == []
    healthy.set()
    outcome = await asyncio.wait_for(task, 5)
    assert stops == [] and outcome.status == "ok"


async def test_the_check_watches_a_deploy_container_that_no_task_watches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A Yard restart in the middle of a stop left a hung deploy-<name> that nothing bounded: the revision did
    not move, so no check followed it, and every delete answered 409."""
    from datetime import UTC, datetime, timedelta

    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    yard.store.update_app("heldso", trigger="manual")
    yard.caddy = FakeCaddy()
    host = recorder.host
    assert host is not None
    host.record("heldso", {"revision": "a" * 40, "kind": "containerfile", "runs": "Containerfile"}, 0, running=True)
    host.containers[-1]["StartedAt"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    state = _hang_the_build(monkeypatch, recorder, "== build localhost/heldso:aaaaaaaaaaaa")

    async def logs(config, app) -> str:
        return "== build localhost/heldso:aaaaaaaaaaaa"

    monkeypatch.setattr(compose, "logs", logs)
    await asyncio.wait_for(_round(yard), 5)
    assert state["stops"] == 1
    record = await status.last_deploy(yard, "heldso")
    assert record is not None and "built past 1800 s" in record.error
    await apps.delete(yard, "heldso")


async def test_an_oserror_in_the_plan_is_retried_and_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """A repo that commits a directory named Containerfile retried on every check, with no record, no tip error,
    and nothing in the server log."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    clone = _clone(yard, "heldso")
    sha = git.head(clone)
    _connect(monkeypatch)
    syncs = []

    async def tip(*args, **kw):
        return sha

    async def sync(*args, **kw):
        syncs.append(1)
        return sha

    monkeypatch.setattr(git, "remote_tip", tip)
    monkeypatch.setattr(git, "sync", sync)
    _host, recorder = _hosted(yard, monkeypatch)

    def plan(*args, **kw):
        raise IsADirectoryError(21, "Is a directory", str(clone / "Containerfile"))

    monkeypatch.setattr(apps, "_plan", plan)
    caplog.set_level("WARNING", logger="yard")
    for round_ in range(1, 4):
        caplog.clear()
        await _round(yard)
        assert len(syncs) == round_
        assert "Is a directory" in yard.tips["heldso"].error
        assert any("Is a directory" in record.getMessage() for record in caplog.records)
    assert recorder.calls == []


async def test_a_full_sha_missing_on_the_remote_fails_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A sha ref is its own tip, so the sync failure left no tried revision: a new fail record on every check."""
    yard = make_yard(tmp_path, skip_deploy=False)
    missing = "f" * 40
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref=missing, trigger="push")
    _clone(yard, "heldso")
    _connect(monkeypatch)

    async def sync(*args, **kw):
        raise YardError(502, "git", "fatal: remote error: upload-pack: not our ref " + missing)

    monkeypatch.setattr(git, "sync", sync)
    _host, recorder = _hosted(yard, monkeypatch)
    for _ in range(3):
        await _round(yard)
    assert [call["command"] for call in recorder.calls] == ["fail"]
    assert recorder.calls[0]["labels"]["revision"] == missing
    assert "not our ref" in recorder.calls[0]["labels"]["error"]


@pytest.mark.parametrize("trigger", ["manual", "push"])
async def test_the_check_only_follows_a_deploy_that_ends_in_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str
):
    """The check saw an unwatched deploy-<name> and called deploy(). When the container ended between the check's
    ps and the deploy's own, the deploy synced and ran `up` of the tip, which nobody asked for."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger=trigger)
    clone = _clone(yard, "heldso")
    sha = git.head(clone)
    _connect(monkeypatch)
    syncs = []

    async def tip(*args, **kw):
        return sha

    async def sync(*args, **kw):
        syncs.append(1)
        return sha

    monkeypatch.setattr(git, "remote_tip", tip)
    monkeypatch.setattr(git, "sync", sync)
    host, recorder = _hosted(yard, monkeypatch)
    host.record("heldso", {"revision": sha, "kind": "containerfile", "runs": "Containerfile"}, 0, running=True)
    real_run = host.run
    reads = []

    async def run(*args, timeout=None):
        out = await real_run(*args, timeout=timeout)
        if args[:1] == ("ps",):
            reads.append(1)
            if len(reads) == 1:
                host.finish("heldso", 0)  # the deploy ends right after the check's ps
        return out

    monkeypatch.setattr(host, "run", run)
    await apps.check(yard, "heldso")
    assert recorder.calls == [] and syncs == []
    assert host.events == [("run", "heldso")]  # only the record above; nothing followed or started
    # The next check reads the tip as usual.
    assert "heldso" in yard.wanted


async def test_a_deploy_error_stays_until_a_round_ends_with_a_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The tip error of an OSError round was cleared when the next round read the tip, so a status read during
    that round's sync and plan showed no error for an app that fails every round."""
    yard = make_yard(tmp_path, skip_deploy=False)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app", ref="main", trigger="push")
    clone = _clone(yard, "heldso")
    sha = git.head(clone)
    _connect(monkeypatch)
    during: list[str] = []

    async def tip(*args, **kw):
        return sha

    async def sync(*args, **kw):
        during.append(yard.tips["heldso"].error)
        return sha

    monkeypatch.setattr(git, "remote_tip", tip)
    monkeypatch.setattr(git, "sync", sync)
    _host, recorder = _hosted(yard, monkeypatch)
    real_plan = apps._plan
    full = {"on": True}

    def plan(*args, **kw):
        if full["on"]:
            raise OSError(28, "No space left on device")
        return real_plan(*args, **kw)

    monkeypatch.setattr(apps, "_plan", plan)
    await _round(yard)
    await _round(yard)
    assert "No space left on device" in during[1]
    full["on"] = False
    await _round(yard)
    assert "No space left on device" in during[2]
    assert yard.tips["heldso"].error == ""
    assert [call["command"] for call in recorder.calls] == ["up"]


async def test_a_kept_deploy_error_clears_when_the_tip_goes_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An OSError stops the deploy of tip B; the owner force-pushes back to A, the commit that runs. Nothing is
    due, no deploy runs, and the kept error stayed for good."""
    yard, recorder = _deploy_yard(tmp_path, monkeypatch)
    sha_a = git.head(yard.config.clone("heldso"))
    assert (await apps.deploy(yard, "heldso")).status == "ok"
    state: dict[str, str] = {"tip": "b" * 40}

    async def tip(*args, **kw):
        return state["tip"]

    monkeypatch.setattr(git, "remote_tip", tip)
    monkeypatch.setattr(git, "sync", tip)

    def plan(*args, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(apps, "_plan", plan)
    await _round(yard)
    assert "No space left on device" in yard.tips["heldso"].error
    state["tip"] = sha_a
    await _round(yard)
    assert yard.tips["heldso"].error == ""
    assert [call["command"] for call in recorder.calls] == ["up"]


async def _worker_task(yard) -> asyncio.Task:
    gate = asyncio.Event()
    task = asyncio.get_running_loop().create_task(gate.wait(), name="checks")
    yard.tasks.append(task)
    return task


async def test_health_is_the_check_worker_and_never_an_app(tmp_path: Path):
    """A failed app, a source error, or a missing healthcheck does not count; only Yard's own worker does."""
    yard = make_yard(tmp_path, boot=True, check_seconds=300.0, deploy_seconds=1800.0)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app")
    yard.tips["heldso"] = Tip(error="git: repository not found")
    assert apps.problems(yard) == ["the check worker stopped"]

    worker = await _worker_task(yard)
    yard.round_at = time.monotonic()
    assert apps.problems(yard) == []

    yard.round_at = time.monotonic() - 661
    assert apps.problems(yard) == ["no check round for 661 s"]

    yard.round_at = time.monotonic()
    yard.check_since["heldso"] = time.monotonic() - 2701
    assert apps.problems(yard) == ["1 check running past 2700 s"]

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    assert apps.problems(yard) == ["the check worker stopped"]


async def test_health_lets_a_check_run_forever_with_no_deploy_limit(tmp_path: Path):
    yard = make_yard(tmp_path, boot=True, deploy_seconds=0.0)
    worker = await _worker_task(yard)
    yard.round_at = time.monotonic()
    yard.check_since["heldso"] = time.monotonic() - 10 * 24 * 3600
    assert apps.problems(yard) == []
    worker.cancel()


async def test_the_worker_keeps_its_pulse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Each round moves round_at; a check is in check_since only while it runs."""
    yard = make_yard(tmp_path, check_seconds=0.01)
    yard.store.create_app("heldso", "https://origin.cursor.com/org/app")
    gate = asyncio.Event()
    seen: list[dict[str, float]] = []

    async def fake_check(_yard, name, *, cause="check", actor="check"):
        seen.append(dict(yard.check_since))
        await gate.wait()

    monkeypatch.setattr(apps, "check", fake_check)
    worker = asyncio.ensure_future(apps.loop(yard))
    for _ in range(50):
        await asyncio.sleep(0.005)
        if seen:
            break
    first = yard.round_at
    assert first and list(seen[0]) == ["heldso"]
    gate.set()
    for _ in range(50):
        await asyncio.sleep(0.005)
        if yard.round_at > first and not yard.check_since:
            break
    worker.cancel()
    assert yard.round_at > first
