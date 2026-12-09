"""The app records, the deploy, the checks, and prune. The yard record is ensured at boot."""

import hashlib
import logging
import secrets
import shutil
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from app.server import compose, detect, git, journal, podman, sites, sources, status
from app.server.detect import STAMP, Plan
from app.server.forges import Forge
from app.server.status import Record
from app.server.store import App, Config, Deployed
from app.server.yard import Job, Tip, Yard
from app.shared import YardError, app_container, atomic_write, clone_url, deploy_container, ensure_file, now

log = logging.getLogger("yard")


def ensure_host(yard: Yard) -> None:
    """The yard app record. Its compose runs the app and Caddy."""
    ensure_file(yard.config.env("yard"))
    try:
        yard.store.app("yard")
    except YardError as exc:
        if exc.status != 404:
            raise
        yard.store.create_app("yard", trigger="manual")


def create(yard: Yard, name: str, *, actor: str = "", **source: str) -> App:
    """A new app. `source` holds repo, ref, runs, image, compose_url, and trigger."""
    app = yard.store.create_app(name, **source)
    ensure_file(yard.config.env(app.name))
    _journal_app(yard, "app.create", app, actor)
    return app


def update(yard: Yard, name: str, *, actor: str = "", **changes: str | None) -> App:
    app = yard.store.update_app(name, **changes)
    _journal_app(yard, "app.update", app, actor)
    return app


def _journal_app(yard: Yard, event: str, app: App, actor: str) -> None:
    journal.send(
        yard.config,
        event,
        f"app {app.name} {event.split('.')[1]}d",
        app=app.name,
        repo=app.repo,
        ref=app.ref,
        runs=app.runs,
        image=app.image,
        compose_url=app.compose_url,
        trigger=app.trigger,
        actor=actor,
    )


@dataclass(slots=True)
class Removed:
    """What a delete did. caddy_error is set when Caddy refused the load without the site file;
    purge_error when the purge failed, so the app's containers may still run."""

    name: str
    hosts: list[str] = field(default_factory=list)
    caddy_error: str = ""
    purge_error: str = ""


async def delete(yard: Yard, name: str, *, actor: str = "") -> Removed:
    if name == "yard":
        raise YardError(
            400,
            "forbidden",
            "the yard app runs Yard itself",
            help_text="To stop Yard, run: sudo -u yard podman stop yard-app-1 on the host.",
        )
    app = yard.store.app(name)
    lock = yard.lock(name)
    # A failed read stops the delete: with no plan there is no purge, and the containers would keep running.
    listed = podman.parse_ps(await yard.podman.run("ps", "-a", "--format", "json"))
    running = listed.get(deploy_container(name))
    # A purge in the middle of a deploy finds no plan, and the deploy then starts the containers of an app
    # that is gone. The deploy ends first; the lock keeps a new one from starting during the delete.
    if lock.locked() or (running is not None and running.running):
        raise YardError(
            409,
            "deploy_running",
            f"a deploy of {name} is running",
            help_text=(
                f"Delete the app when it ends: yard app logs --deploy -f --app {name}."
                f" A deploy that hangs stops on the host: sudo -u yard podman stop {deploy_container(name)}"
            ),
        )
    async with lock:
        # The site goes first, so Caddy never dials a container that is gone.
        removed = Removed(name, hosts=await sites.list_hosts(yard, name))
        removed.caddy_error = await sites.remove_site(yard, name, actor=actor)

        project = compose.saved_project(yard.config, app, status.running_plan(app, listed))
        if project is not None:
            # A purge that fails does not keep the app: a broken compose file would make it undeletable.
            # The answer says so, with the container whose log tells why.
            try:
                code = await compose.run(yard.config, name, "purge", project)
            except Exception as exc:
                log.warning("purge %s: %s", name, exc)
                removed.purge_error = exc.message if isinstance(exc, YardError) else str(exc)
            else:
                if code:
                    removed.purge_error = f"the purge exited {code}; read why: yard logs {deploy_container(name)}"

        yard.store.delete_app(name)
        directory = yard.config.app_dir(name)
        if directory.exists():
            shutil.rmtree(directory)
    journal.send(yard.config, "app.delete", f"app {name} deleted", app=name, actor=actor)
    return removed


# --- Deploy -------------------------------------------------------------------------------------
#
# A deploy runs one container, deploy-<name>. Yard prepares the plan (sync, detect, pull, fetch),
# then starts the container detached, follows its log, and reads its exit code. The container's
# labels and log are the only record. A running deploy container is the deploy lock.


def start_deploy(yard: Yard, name: str, *, cause: str = "manual", actor: str = "") -> Job:
    """The running job for the app, or a new deploy spawned in the background."""
    running = yard.deploys.get(name)
    if running is not None and running.status == "running":
        return running
    job = _new_job(yard, name, cause, actor)
    yard.spawn(_run(yard, job))
    return job


async def deploy(yard: Yard, name: str, *, cause: str = "manual", actor: str = "") -> Record:
    """Deploy what the source says now, and return the record of the deploy container."""
    return await _run(yard, _new_job(yard, name, cause, actor))


def _new_job(yard: Yard, name: str, cause: str, actor: str) -> Job:
    """A new job. It replaces the app's job only when that one has ended; `_run` takes the slot
    once it holds the lock, so a follower of the running deploy keeps its job."""
    job = Job(id=secrets.token_hex(4), app=name, cause=cause, actor=actor, started=now())
    running = yard.deploys.get(name)
    if running is None or running.status != "running":
        yard.deploys[name] = job
    return job


# The tip error of a deploy that an OSError stopped. It stays until a deploy ends with a result.
_PREPARE_ERROR = "the deploy stopped before the apply, and the next check tries again"


async def _run(yard: Yard, job: Job) -> Record:
    try:
        async with yard.lock(job.app):
            yard.deploys[job.app] = job
            record = await _deploy(yard, job)
        tip = yard.tips.get(job.app)
        if tip is not None and tip.error.startswith(_PREPARE_ERROR):
            tip.error = ""
    except Exception as exc:
        job.push(f"!! {exc}")
        record = _memory_record(job, "failed", str(exc))
    job.end(asdict(record))
    return record


async def _deploy(yard: Yard, job: Job) -> Record:
    config, name = yard.config, job.app
    app = yard.store.app(name)
    if config.skip_deploy:
        job.push("YARD_SKIP_DEPLOY is set. Deploy did not run.")
        return _memory_record(job, "skipped")
    # A failed read stops the deploy: "no containers" would lose the running deploy (the lock) and the plan
    # before this one (the revert image and the record of what runs). The next check tries again.
    listed = podman.parse_ps(await yard.podman.run("ps", "-a", "--format", "json"))
    running = listed.get(deploy_container(name))
    if running is not None and running.running:
        job.push(f"== {deploy_container(name)} is running. This deploy follows it.")
        return await _follow(yard, job, running)
    before = status.running_plan(app, listed) or Deployed()
    target = Deployed()
    try:
        project = await _prepare(yard, app, job, before, target)
    except Exception as exc:
        # The apply never runs. The deploy container still records this deploy: its log is the lines above.
        # A repo file can trip a detector with a plain error; that fails this plan the same way, so the
        # check does not try the same revision again. An OSError (a full disk) is the host, not the repo:
        # it leaves no record, so the next check tries again.
        if isinstance(exc, OSError):
            # The retry must not hide the cause: the server log and the source row of the doctor show it.
            error = f"{_PREPARE_ERROR}: {exc}"
            log.warning("%s deploy: %s", name, error)
            yard.tips.setdefault(name, Tip()).error = error
            raise
        error = str(exc) if isinstance(exc, YardError) else f"{type(exc).__name__}: {exc}"
        job.push(f"!! {error}")
        return await _record_failure(yard, job, _labels(job, target, before, error), error)
    labels = _labels(job, target, before)
    try:
        await compose.run(config, name, "up", project, labels=labels, log=job.lines, on_line=job.push)
    except compose.TimedOut as exc:
        # Stopped in its build: nothing was replaced, so the plan before still runs. The record says why,
        # and the check does not try this revision again: a build that hangs would hang on every check.
        return await _record_failure(yard, job, _labels(job, target, before, exc.message), exc.message)
    return await _read_record(yard, job)


async def _record_failure(yard: Yard, job: Job, labels: dict[str, str], error: str) -> Record:
    """A deploy that ended before the apply did its work: the `fail` container records it with `error`."""
    try:
        await compose.run(yard.config, job.app, "fail", None, labels=labels, log=job.lines)
    except YardError as failed:
        log.warning("deploy record %s: %s", job.app, failed.message)
        return _memory_record(job, "failed", error)
    return await _read_record(yard, job)


async def _follow(yard: Yard, job: Job, running: podman.Container) -> Record:
    """Follow a running deploy container to its end. After a Yard restart this is the only watch on that build:
    its limit counts from its start."""
    name = job.app
    started = running.started.timestamp() if running.started else None
    try:
        await compose.watch(yard.config, name, job.push, started=started, mark=running.labels.get("mark", ""))
    except compose.TimedOut as exc:
        labels = {key: value for key, value in running.labels.items() if key != "mark"}
        return await _record_failure(yard, job, {**labels, "error": exc.message}, exc.message)
    # The deploy it followed may run an older revision: check again.
    want(yard, [name])
    return await _read_record(yard, job)


async def follow_running(yard: Yard, name: str, *, cause: str = "check", actor: str = "check") -> None:
    """The check's path for a deploy container that no task watches: follow it while it runs. It never starts a
    deploy: a container that ended in the meantime leaves nothing to do."""
    async with yard.lock(name):
        listed = podman.parse_ps(await yard.podman.run("ps", "-a", "--format", "json"))
        running = listed.get(deploy_container(name))
        if running is None or not running.running:
            # It ended in the meantime: the next check reads the tip as usual.
            want(yard, [name])
            return
        job = Job(id=secrets.token_hex(4), app=name, cause=cause, actor=actor, started=now())
        yard.deploys[name] = job
        job.push(f"== {deploy_container(name)} is running. Yard follows it.")
        try:
            record = await _follow(yard, job, running)
        except Exception as exc:
            job.push(f"!! {exc}")
            record = _memory_record(job, "failed", str(exc))
        job.end(asdict(record))


async def _prepare(yard: Yard, app: App, job: Job, before: Deployed, target: Deployed) -> compose.Project:
    """Resolve the source into `target` and build the project. `target` keeps what is known when this fails,
    so the check loop does not try the same revision again."""
    config = yard.config
    if app.repo:
        job.push(f"== sync {app.repo} {app.ref}")
        forge = yard.forge(app.repo)
        forge.require_connected()
        if git.FULL_SHA.fullmatch(app.ref):
            # A sha ref is its own tip, so it is the tried revision even when the remote lacks it: a failed
            # sync then fails once, not on every check.
            target.revision = app.ref
        target.revision = await git.sync(
            config.clone(app.name), clone_url(app.repo), app.ref, await forge.token(app.repo)
        )
        target.runs = app.runs
        target.template = STAMP if app.runs.startswith("yard:") else ""
        plan = _plan(yard, app, before)
        target.runs, target.kind, target.reason, target.template = plan.answer, plan.kind, plan.reason, plan.template
        job.push(f"== runs {plan.answer} ({plan.kind}" + (f"; {plan.reason}" if plan.reason else "") + ")")
    elif app.image:
        job.push(f"== pull {app.image}")
        target.revision, target.kind = await sources.digest(app.image), "image"
    elif app.compose_url:
        job.push(f"== fetch {app.compose_url}")
        body = await sources.fetch_file(app.compose_url)
        target.revision, target.kind = "sha256:" + hashlib.sha256(body).hexdigest(), "compose"
        _save_compose_copy(config, app, body, target.revision, before.revision)
    else:
        raise YardError(
            400,
            "no_source",
            f"app {app.name} has no source",
            help_text="Set one: yard app set --repo URL, --image NAME:TAG, or --compose-url URL",
        )
    target.image = compose.plan_image(app, target.revision, target.template)
    try:
        project = compose.project(config, app, target)
    except OSError as exc:
        raise YardError(502, "compose", str(exc)) from exc
    # Only a repo app builds, and a sha whose image is still local skips the build.
    if not app.repo or await _image_exists(yard, target.image):
        project.env["SKIP_BUILD"] = "1"
    # A failed `up --wait` puts the previous project back up.
    previous_copy = config.compose_copy(app.name, before.revision) if app.compose_url and before.revision else None
    if previous_copy is not None and previous_copy.is_file():
        project.env["PREVIOUS_COMPOSE_FILE"] = str(previous_copy)
    elif not app.compose_url and before.image and before.image != target.image:
        project.env["PREVIOUS_IMAGE"] = before.image
    return project


def _save_compose_copy(config: Config, app: App, body: bytes, revision: str, before: str) -> None:
    """Check a fetched compose file and keep it. The copy that runs now stays too: a revert needs it."""
    text = body.decode("utf-8", "replace")
    if detect.classify(text) != "compose":
        raise YardError(502, "detect", "a Containerfile needs a repo to build; a URL can name a compose file")
    if detect.BUILD_LINE.search(text):
        raise YardError(
            502,
            "detect",
            "a compose file from a URL cannot build: there is no checkout",
            help_text="Build the image elsewhere, or give the app a repo.",
        )
    copy = config.compose_copy(app.name, revision)
    atomic_write(copy, text)
    keep = {copy, config.compose_copy(app.name, before)} if before else {copy}
    for path in copy.parent.glob("*.yml"):
        if path not in keep:
            path.unlink()


def _labels(job: Job, target: Deployed, before: Deployed, error: str = "") -> dict[str, str]:
    """The deploy container's labels: the whole record, set when the container is created.

    `status.running_plan` reads the new plan on exit 0 and the `before.` plan otherwise.
    """
    labels = {"cause": job.cause, "actor": job.actor, "error": (error.splitlines() or [""])[0]}
    for item in fields(Deployed):
        labels[item.name] = getattr(target, item.name)
        labels[f"before.{item.name}"] = getattr(before, item.name)
    return {key: value for key, value in labels.items() if value}


async def _read_record(yard: Yard, job: Job) -> Record:
    found = status.deploy_record(await status.list_containers(yard), job.app)
    return found or _memory_record(job, "failed", f"lost {deploy_container(job.app)} while it ran")


def _memory_record(job: Job, outcome: str, error: str = "") -> Record:
    """The record of a deploy that left no deploy container."""
    return Record(job.app, "", "", outcome, job.cause, job.actor, "", error, job.started, now())


async def exposed_port(yard: Yard, name: str) -> int:
    """The one tcp port the running app container exposes; 0 when it is not exactly one."""
    try:
        return podman.parse_port(await yard.podman.run("inspect", app_container(name), "--format", "json"))
    except Exception:
        return 0


def _plan(yard: Yard, app: App, previous: Deployed) -> Plan:
    """What the app runs at this commit: the record's runs, or the auto resolve."""
    plan = detect.plan_for(yard.config.clone(app.name), app.name, app.runs)
    # The auto guard: a silent change of answer asks for a pin instead. All templates count as one answer.
    if not app.runs and previous.runs and _answer(previous.runs) != _answer(plan.answer):
        raise YardError(
            502,
            "detect",
            f"auto found {plan.answer} ({plan.kind}); the last deploy ran {previous.runs} ({previous.kind})",
            help_text=f"Pin one: yard app set --runs {plan.answer}   or   yard app set --runs {previous.runs}",
        )
    if plan.generated:
        atomic_write(yard.config.app_dir(app.name) / "Containerfile", plan.generated)
    return plan


def _answer(runs: str) -> str:
    return "template" if runs.startswith("yard:") else runs


def app_file(config: Config, app: App, deployed: Deployed | None, which: str) -> str:
    """The file a `yard app cat` prints: the compose files or the Containerfile of the running project."""
    if which not in ("compose", "containerfile"):
        raise YardError(404, "no_file", f"no file {which}", help_text="The files are compose and containerfile.")
    if deployed is None:
        raise YardError(
            404,
            "no_file",
            f"{app.name} has no {which} yet",
            help_text=f"The app answers after the first deploy: yard app deploy --app {app.name}",
        )
    project = compose.project(config, app, deployed)
    if which == "compose":
        paths = [Path(path) for path in project.files]
    else:
        if "DOCKERFILE" not in project.env:
            raise YardError(
                404,
                "no_file",
                f"{app.name} builds no image from a Containerfile that Yard knows",
                help_text=f"yard app cat compose --app {app.name}",
            )
        paths = [Path(project.env["CHECKOUT"]) / project.env["DOCKERFILE"]]
    clone = config.clone(app.name).resolve()
    for path in paths:
        # A file of the clone stays in it: a committed symlink must not print a host file.
        if path.is_relative_to(config.clone(app.name)) and not path.resolve().is_relative_to(clone):
            raise YardError(404, "no_file", f"{path.name} of {app.name} points outside the clone")
    missing = [path for path in paths if not path.is_file()]
    if missing:
        raise YardError(
            404,
            "no_file",
            f"{missing[0].name} of {app.name} is missing",
            help_text=f"Deploy again: yard app deploy --app {app.name}",
        )
    if len(paths) == 1:
        return paths[0].read_text()
    return "\n".join(f"# {path.name}\n{path.read_text()}" for path in paths)


async def _image_exists(yard: Yard, image: str) -> bool:
    """True when podman already holds the tag. A podman failure means build."""
    try:
        await yard.podman.run("image", "exists", image)
    except YardError:
        return False
    return True


# --- Checks -------------------------------------------------------------------------------------
#
# One worker checks the apps. The timer asks for every app; a webhook asks for the apps of one repo.
# Each app has at most one check at a time, and a request during that check runs once after it.


def want(yard: Yard, names: list[str], cause: str = "check", actor: str = "check") -> None:
    """Ask the worker to check these apps."""
    for name in names:
        yard.wanted[name] = (cause, actor)
    yard.wake.set()


async def loop(yard: Yard) -> None:
    """The check worker."""
    yard.round_at = time.monotonic()
    due = yard.round_at + yard.config.check_seconds
    while await yard.pause(max(0.0, due - time.monotonic()), yard.wake):
        yard.wake.clear()
        try:
            if time.monotonic() >= due:
                yard.round_at = time.monotonic()
                due = yard.round_at + yard.config.check_seconds
                for app in yard.store.list_apps():
                    yard.wanted.setdefault(app.name, ("check", "check"))
            for name in [name for name in yard.wanted if name not in yard.checking]:
                cause, actor = yard.wanted.pop(name)
                yard.check_since[name] = time.monotonic()
                yard.checking[name] = yard.spawn(_check_one(yard, name, cause, actor))
        except Exception as exc:
            log.warning("check: %s", exc)


# A check reads the source, then may sync and deploy: the deploy limit plus this margin bounds it.
_CHECK_MARGIN = 600.0


def problems(yard: Yard) -> list[str]:
    """Why Yard itself does not work; empty when it works. GET /health answers 503 with these.

    Only Yard's own state counts: the app store and the check worker. A broken app, a forge, DNS, or a
    host check is a row of `yard status --full`, never a reason to restart Yard. The text is public, so it
    names no app.
    """
    found = []
    try:
        yard.store.list_apps()
    except Exception as exc:
        log.warning("health: the app store: %s", exc)
        found.append("the app store is not readable")
    if not yard.config.boot:
        return found
    worker = next((task for task in yard.tasks if task.get_name() == "checks"), None)
    if worker is None or worker.done():
        return [*found, "the check worker stopped"]
    clock = time.monotonic()
    # A round starts every check_seconds; two missed rounds and a minute is no longer a slow round.
    if yard.round_at and clock - yard.round_at > 2 * yard.config.check_seconds + 60:
        found.append(f"no check round for {int(clock - yard.round_at)} s")
    # YARD_DEPLOY_SECONDS=0 lets a deploy, and so its check, run forever.
    if yard.config.deploy_seconds > 0:
        limit = yard.config.deploy_seconds + yard.config.check_seconds + _CHECK_MARGIN
        stuck = sum(1 for since in yard.check_since.values() if clock - since > limit)
        if stuck:
            found.append(f"{stuck} check{'s' if stuck > 1 else ''} running past {int(limit)} s")
    return found


async def _check_one(yard: Yard, name: str, cause: str, actor: str) -> None:
    try:
        await check(yard, name, cause=cause, actor=actor)
    except Exception as exc:
        log.warning("%s check: %s", name, exc)
    finally:
        yard.checking.pop(name, None)
        yard.check_since.pop(name, None)
        if name in yard.wanted:
            yard.wake.set()


async def check(yard: Yard, name: str, *, cause: str = "check", actor: str = "check") -> None:
    """Read the source revision. A push app whose revision moved deploys once."""
    try:
        app = yard.store.app(name)
    except YardError:
        return
    try:
        listed: dict[str, podman.Container] | None = podman.parse_ps(
            await yard.podman.run("ps", "-a", "--format", "json")
        )
    except YardError:
        listed = None
    running = listed.get(deploy_container(name)) if listed is not None else None
    if running is not None and running.running and not yard.lock(name).locked():
        # A deploy container that no task watches (Yard restarted during it, or during its stop): follow it with
        # the same limit, so a hung one ends instead of blocking deletes until someone deploys by hand.
        await follow_running(yard, name, cause=cause, actor=actor)
        return
    tip = yard.tips.setdefault(name, Tip())
    try:
        tip.revision = await _revision(yard, app)
        # A good read clears a source error. A deploy error stays while this round deploys again, so a
        # status read in between still shows why the last round failed.
        if not tip.error.startswith(_PREPARE_ERROR):
            tip.error = ""
    except Exception as exc:
        tip.error = exc.message if isinstance(exc, YardError) else str(exc)
        log.warning("%s source: %s", name, tip.error)
        return
    if (
        listed is not None
        and tip.error.startswith(_PREPARE_ERROR)
        and not _moved(app, status.running_plan(app, listed), tip.revision)
    ):
        # The tip is what runs (a push went back): no deploy is due, so the error of the last one is over.
        tip.error = ""
    if app.trigger != "push":
        return
    if listed is None:
        listed = podman.parse_ps(await yard.podman.run("ps", "-a", "--format", "json"))
    moved = _moved(app, status.running_plan(app, listed), tip.revision)
    # The last try is on the deploy container too, so a restart does not retry a failed plan.
    if not moved or not _moved(app, status.tried_plan(listed, name), tip.revision):
        return
    journal.send(yard.config, "check.moved", f"{name} {moved} moved", app=name, tip=tip.revision)
    await deploy(yard, name, cause=cause, actor=actor)


async def _revision(yard: Yard, app: App) -> str:
    """The newest revision of the source: a commit, an image digest, or the sha256 of a compose file."""
    if app.repo:
        forge = yard.forge(app.repo)
        forge.require_connected()
        token = await forge.token(app.repo)
        tip = await git.remote_tip(yard.config.clone(app.name), clone_url(app.repo), app.ref, token)
        forge.last_check = now()
        if not tip:
            # A ref gone from the remote (a deleted branch) is a check error: a deploy would only fail and
            # replace the good record.
            raise YardError(
                502,
                "no_branch",
                f"{app.ref} is not a branch or a tag on {app.repo}",
                help_text=f"Push it, or follow another: yard app set --app {app.name} --ref BRANCH",
            )
        return tip
    if app.image:
        return await sources.digest(app.image)
    if app.compose_url:
        return "sha256:" + hashlib.sha256(await sources.fetch_file(app.compose_url)).hexdigest()
    raise YardError(400, "no_source", f"app {app.name} has no source")


def _moved(app: App, plan: Deployed | None, revision: str) -> str:
    """What moved since the plan: commit, image, file, runs, or template. "" when nothing did."""
    if plan is None or plan.revision != revision:
        return "commit" if app.repo else "image" if app.image else "file"
    if app.runs and plan.runs != app.runs:
        return "runs"
    if status.template_moved(plan):
        return "template"
    return ""


def check_repo(yard: Yard, repo: str, actor: str) -> None:
    """The webhook path: ask for a check of the push apps on one repo."""
    names = [app.name for app in yard.store.list_apps() if app.repo.lower() == repo.lower() and app.trigger == "push"]
    want(yard, names, "push", actor)


def want_installations(yard: Yard, forge: Forge) -> None:
    """The webhook path: refresh the forge's installations. An Origin delivery carries no signature, so a burst
    of deliveries costs one refresh, and one more after it when a delivery came in while it ran.
    A forge with no app has nothing to refresh."""
    if not forge.app_id:
        return
    yard.installs_wanted.add(forge.name)
    if forge.name not in yard.installing:
        yard.installing[forge.name] = yard.spawn(_refresh_wanted(yard, forge))


async def _refresh_wanted(yard: Yard, forge: Forge) -> None:
    try:
        while forge.name in yard.installs_wanted:
            yard.installs_wanted.discard(forge.name)
            # Any failure (a raw TimeoutError from urllib) ends this refresh, not the loop: a delivery that
            # came in during it still gets its refresh.
            try:
                await refresh_installations(yard, forge)
            except Exception as exc:
                log.warning("%s installation: %s", forge.name, exc)
    finally:
        yard.installing.pop(forge.name, None)


async def refresh_installations(yard: Yard, forge: Forge) -> str:
    """Ask the forge for the app's installations and save them. Returns the error text, "" when it answered."""
    try:
        installations = await forge.find_installations()
    except YardError as exc:
        log.warning("%s installation: %s", forge.name, exc)
        return str(exc)
    if installations:
        journal.send(
            yard.config,
            "forge.installation",
            f"{forge.name} installation",
            forge=forge.name,
            accounts=",".join(str(entry.get("account") or "") for entry in installations),
            installations=",".join(str(entry.get("id") or "") for entry in installations),
        )
    return ""


async def prune_loop(yard: Yard) -> None:
    """The daily prune. The first run waits ten minutes so the boot deploys settle."""
    if not await yard.pause(600):
        return
    while True:
        try:
            found = await prune(yard, yard.config.prune_days, False, actor="auto")
        except Exception as exc:
            log.warning("prune: %s", exc)
            yard.last_prune_error = str(exc)
        else:
            yard.last_prune = now()
            yard.last_prune_freed = found.freed
            yard.last_prune_error = ""
        if not await yard.pause(24 * 3600):
            return


# The newest images of each app that a prune keeps beyond the running one, for a rollback by hand.
KEEP_IMAGES = 3


@dataclass(slots=True)
class Image:
    tag: str
    bytes: int
    kept: str = ""


@dataclass(slots=True)
class Report:
    images: list[Image] = field(default_factory=list)
    # The bytes the image store shrank by. A dry run frees nothing.
    freed: int = 0
    days: int = 0
    dry: bool = False
    # The untagged build images older than `days`, removed. A dry run finds the ones that are untagged now;
    # Podman's prune also takes the parents that it leaves untagged, so the real count can be higher.
    untagged: int = 0
    # Why `podman image prune` stopped part way; "" when it finished.
    untagged_error: str = ""


async def prune(yard: Yard, days: int, dry: bool, *, actor: str = "") -> Report:
    """Remove the app images no container uses, then the untagged build images older than `days`.

    Each app keeps its running image and its newest KEEP_IMAGES. One app that deploys many times a
    day keeps only those: every build copies its venv into a layer of its own. An untagged image
    newer than `days` stays: it is the build cache of the next deploy.
    """
    listed = podman.parse_ps(await yard.podman.run("ps", "-a", "--format", "json"))
    keep_images = {item.image for item in listed.values()}
    cutoff = time.time() - days * 86400
    until = f"until={days * 24}h"
    result = Report(days=days, dry=dry)
    before = 0 if dry else await _image_bytes(yard)

    newest: dict[str, int] = {}
    tagged = podman.parse_images(await yard.podman.run("images", "--format", "json"))
    tagged.sort(key=lambda image: image.created.timestamp() if image.created else 0, reverse=True)
    for image in tagged:
        if not image.name.startswith("localhost/") or image.name == "localhost/yard-apply":
            continue
        repo = image.name.rpartition(":")[0]
        rank = newest[repo] = newest.get(repo, -1) + 1
        old = not image.created or image.created.timestamp() < cutoff
        if image.name in keep_images or (rank < KEEP_IMAGES and not old):
            continue
        kept = ""
        if not dry:
            try:
                await yard.podman.run("rmi", image.name)
            except YardError as exc:
                # Podman refuses an image a container uses. The refusal is a kept reason.
                kept = exc.message.removeprefix(f"podman rmi {image.name}: ").splitlines()[-1].strip()
        result.images.append(Image(image.name, image.size, kept))

    if dry:
        found = await yard.podman.run("images", "-q", "--filter", "dangling=true", "--filter", until)
        result.untagged = len(found.split())
        return result
    # Podman's own prune: dangling images older than `days`. --external also takes the ones a build
    # container left by a stopped build still names; a refusal stops it part way, and the report says so.
    try:
        removed = await yard.podman.run("image", "prune", "-f", "--external", "--filter", until, timeout=600)
        result.untagged = len(removed.split())
    except YardError as exc:
        # The message is "podman <args>: <podman's text>"; the report keeps Podman's last line.
        result.untagged_error = (exc.message.partition(": ")[2] or exc.message).splitlines()[-1].strip()
        log.warning("prune: %s", exc.message)
    result.freed = max(0, before - await _image_bytes(yard))
    count = sum(1 for image in result.images if not image.kept)
    journal.send(
        yard.config,
        "prune",
        f"pruned {count} images and {result.untagged} untagged",
        count=str(count),
        untagged=str(result.untagged),
        untagged_error=result.untagged_error,
        freed=str(result.freed),
        actor=actor,
    )
    return result


async def _image_bytes(yard: Yard) -> int:
    """The size of the image store; 0 when Podman does not say."""
    try:
        found = podman.parse_system_df(await yard.podman.run("system", "df", "--format", "json"))
    except YardError:
        return 0
    return found[0] if found else 0
