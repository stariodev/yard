"""Compose projects. Yard sets the env; the apply image runs docker-compose on the files as they are."""

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from app.server.podman import Podman
from app.server.store import App, Deployed
from app.shared import YardError, deploy_container, ensure_file, short_sha

if TYPE_CHECKING:
    from app.server.store import Config

log = logging.getLogger("yard")

APPLY_DIR = "/usr/local/share/yard/apply"
if not Path(APPLY_DIR).is_dir():
    APPLY_DIR = str(Path(__file__).resolve().parents[2] / "ops" / "apply")
APP_COMPOSE = f"{APPLY_DIR}/app.compose.yml"
BUILD_COMPOSE = f"{APPLY_DIR}/build.compose.yml"
COMPOSE_NAMES = ("compose.yml", "compose.yaml", "ops/compose.yml", "ops/compose.yaml")
DOCKERFILES = ("Containerfile", "Dockerfile", "ops/Containerfile", "ops/Dockerfile")
# 4 bytes a character at most: the tail stays under the 128 KiB of one argv string on Linux.
_LOG_CHARS = 30_000


def image_tag(name: str, sha: str, template: str = "") -> str:
    tag = f"localhost/{name}:{short_sha(sha)}"
    return f"{tag}-{template}" if template else tag


@dataclass(slots=True)
class Project:
    name: str
    files: list[str]
    env: dict[str, str]
    image: str = ""


def plan_image(app: App, revision: str, template: str = "") -> str:
    """The image a deploy runs: a local tag for a repo app, the digest for an image app, none for a URL app."""
    if app.repo:
        return image_tag(app.name, revision, template)
    if app.image:
        return f"{app.image.split('@', 1)[0]}@{revision}"
    return ""


def run_env(config: Config, app: App, checkout: Path, image: str, sha: str) -> dict[str, str]:
    """The values the compose files interpolate. The same names reach the apply container as process env."""
    data = config.data(app.name)
    data.mkdir(parents=True, exist_ok=True)
    env = {
        "PROJECT_NAME": app.name,
        "IMAGE": image,
        "SHA": sha,
        "CHECKOUT": str(checkout),
        "DATA_DIR": str(data),
        "APP_ENV": str(config.env(app.name)),
    }
    if app.name == "yard":
        # ops/compose.yml binds these host paths.
        sock = config.podman_socket
        env["YARD_ROOT"] = str(config.root)
        env["YARD_PODMAN_SOCK"] = sock
        env["YARD_PODMAN_DIR"] = str(Path(sock).parent)
    return env


def project(config: Config, app: App, plan: Deployed) -> Project:
    """The project a deploy or purge runs, with the image it runs.

    kind "containerfile" composes Yard's app+build files; "image" composes app
    only; "compose" runs the file itself: the clone path or the fetched copy.
    """
    checkout = config.clone(app.name) if app.repo else config.app_dir(app.name)
    env = run_env(config, app, checkout, plan.image, plan.revision)
    ensure_file(config.env(app.name))
    if plan.kind == "containerfile":
        files = [APP_COMPOSE, BUILD_COMPOSE]
        # A written Containerfile lives beside the clone; a repo one is a path in it.
        written = plan.runs.startswith("yard:")
        env["DOCKERFILE"] = str(config.app_dir(app.name) / "Containerfile") if written else plan.runs
        env["YARD_FILES"] = "1"
    elif plan.kind == "image":
        files = [APP_COMPOSE]
        env["YARD_FILES"] = "1"
    elif not app.repo:
        files = [str(config.compose_copy(app.name, plan.revision))]
    else:
        files = [str(checkout / plan.runs)]
    return Project(app.name, files, env, plan.image)


def saved_project(config: Config, app: App, plan: Deployed | None) -> Project | None:
    """The project for a purge from the running plan; None when its files are gone."""
    if plan is None or not plan.revision:
        return None
    if app.repo and not (config.clone(app.name) / ".git").exists():
        return None
    if not app.repo and plan.kind == "compose" and not config.compose_copy(app.name, plan.revision).is_file():
        return None
    return project(config, app, plan)


async def run(
    config: Config,
    app: str,
    command: str,
    project: Project | None,
    *,
    labels: dict[str, str] | None = None,
    log: list[str] | None = None,
    on_line: Callable[[str], None] | None = None,
) -> int:
    """Start the deploy container, follow its log, and return its exit code. `watch` bounds the build."""
    mark = secrets.token_hex(8)
    skip = await start(config, app, command, project, labels=labels or {}, log=log or [], mark=mark)
    return await watch(config, app, on_line or (lambda _line: None), skip=skip, started=time.time(), mark=mark)


class TimedOut(YardError):
    """The deploy container built past `config.deploy_seconds`, and Yard stopped it."""


# A deploy container from before the per-deploy mark prints this when compose starts to replace containers.
UP_LINE = "== start "
# How long the stop of a timed-out deploy container may take: Podman's 10 s grace and room for a slow host.
STOP_SECONDS = 60.0


def is_up_line(line: str, mark: str) -> bool:
    """The line apply.sh prints when the build and the pull are over and compose replaces the containers.

    It ends with the deploy's mark, which only apply.sh knows: a build that prints "== start ..." does not end
    the limit. A container with no mark (started by an older Yard) prints the plain line.
    """
    return line.startswith(UP_LINE) and (line.endswith(f" [{mark}]") if mark else True)


async def watch(
    config: Config,
    app: str,
    on_line: Callable[[str], None],
    *,
    skip: int = 0,
    started: float | None = None,
    mark: str = "",
) -> int:
    """Follow the deploy container to its exit code.

    The build and the pull may run `config.deploy_seconds` from `started` (a unix time; now when None). Past
    that, Yard stops the container and raises TimedOut: a hung build held the app's deploy lock for good. The
    limit ends at the up line (see `is_up_line`): `up --wait` has its own limit, and a kill in the middle of `up`
    or of the revert could leave the app half replaced while the record names the plan before it.
    """
    upping = False

    def shown(line: str) -> None:
        nonlocal upping
        upping = upping or is_up_line(line, mark)
        on_line(line)

    async def to_end() -> int:
        await follow(config, app, shown, skip=skip)
        return await wait(config, app)

    task = asyncio.ensure_future(to_end())
    try:
        limit = config.deploy_seconds
        if limit:
            left = limit - (time.time() - (time.time() if started is None else started))
            await asyncio.wait({task}, timeout=max(0.0, left))
            # The follow may not have replayed the log yet (a Yard that restarts past the limit): read it first.
            if not task.done() and not upping and not await _past_up(config, app, mark):
                task.cancel()
                await asyncio.wait({task})
                message = f"{deploy_container(app)} built past {limit:g} s (YARD_DEPLOY_SECONDS); Yard stopped it"
                on_line(f"!! {message}")
                await _stop(config, app, message)
                raise TimedOut(504, "deploy_timeout", message)
        return await task
    finally:
        if not task.done():
            task.cancel()


async def _past_up(config: Config, app: str, mark: str) -> bool:
    """True when the deploy container's log so far holds the up line. A log that cannot be read says no."""
    try:
        async with asyncio.timeout(STOP_SECONDS):
            text = await logs(config, app)
    except TimeoutError, YardError:
        return False
    return any(is_up_line(line, mark) for line in text.splitlines())


async def logs(config: Config, app: str) -> str:
    """The deploy container's log so far."""
    _code, text = await _podman(config).stream("logs", deploy_container(app))
    return text


async def _stop(config: Config, app: str, why: str) -> None:
    """Stop the container and wait for its end, both bounded: a wedged Podman must not keep the lock."""
    try:
        async with asyncio.timeout(STOP_SECONDS):
            await stop(config, app)
            await wait(config, app)
    except TimeoutError:
        raise YardError(
            502,
            "podman",
            f"{why}, but it did not stop in {STOP_SECONDS:g} s",
            help_text=f"Stop it on the host: sudo -u yard podman stop {deploy_container(app)}",
        ) from None


async def start(
    config: Config,
    app: str,
    command: str,
    project: Project | None,
    *,
    labels: dict[str, str],
    log: list[str],
    mark: str = "",
) -> int:
    """Start `deploy-<name>` detached: `up`, `purge`, or `fail` (print the log, exit 1).

    The container prints `log` first, so its own log is the whole deploy. Returns how many lines
    of `log` it prints, so a follower can skip the ones it has.
    """
    podman = _podman(config)
    # Without -f, Podman refuses a running container: a running deploy container is the deploy lock,
    # and the `run` below then fails on the name.
    await podman.stream("rm", deploy_container(app))
    text = "\n".join(log)[-_LOG_CHARS:]
    argv = ["run", "-d", "--name", deploy_container(app)]
    # The mark: apply.sh prints it in its up line and unsets it before the build. The label keeps it for a
    # Yard that follows this container after a restart.
    marked = {**labels, "mark": mark} if mark else labels
    for key in sorted(marked):
        argv += ["--label", f"yard.{key}={marked[key]}"]
    if mark:
        argv += ["-e", f"YARD_MARK={mark}"]
    argv += ["--network", "yard", "-v", f"{config.podman_socket}:/run/podman/podman.sock"]
    argv += ["-v", f"{config.root}:{config.root}", "-e", f"YARD_LOG={text}"]
    if project is not None:
        argv += ["-e", f"COMPOSE_PROJECT_NAME={app}", "-e", f"COMPOSE_FILE={':'.join(project.files)}"]
        argv += [arg for key in sorted(project.env) for arg in ("-e", f"{key}={project.env[key]}")]
    await podman.run(*argv, "localhost/yard-apply", command, timeout=60)
    return text.count("\n") + 1 if text else 0


async def follow(config: Config, app: str, on_line: Callable[[str], None], *, skip: int = 0) -> None:
    """Stream the log of the deploy container from its first line until it stops. The first `skip` lines stay out."""
    seen = 0

    def shown(line: str) -> None:
        nonlocal seen
        seen += 1
        if seen > skip:
            on_line(line)

    await _podman(config).stream("logs", "-f", deploy_container(app), on_line=shown)


async def stop(config: Config, app: str) -> None:
    """Stop the deploy container. Its shell is PID 1 and ignores SIGTERM, so Podman kills it after the grace time."""
    await _podman(config).stream("stop", deploy_container(app))


async def wait(config: Config, app: str) -> int:
    """The exit code of the deploy container, once it stops."""
    code, text = await _podman(config).stream("wait", deploy_container(app))
    try:
        return int(text.strip().splitlines()[-1])
    except ValueError, IndexError:
        raise YardError(502, "podman", f"podman wait {deploy_container(app)}: {text.strip() or code}") from None


async def build_apply(config: Config) -> tuple[int, str]:
    """Rebuild the apply image. The layer cache makes a no-change build fast, and each yard upgrade is a new process."""
    return await _podman(config).stream(
        "build", "-t", "localhost/yard-apply", "-f", f"{APPLY_DIR}/Containerfile", APPLY_DIR
    )


def _podman(config: Config) -> Podman:
    return Podman(config.podman_bin, remote=config.remote)
