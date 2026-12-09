"""Git on the host: one plain clone per app, synced from Origin."""

import asyncio
import os
import re
import subprocess
from pathlib import Path

from app.shared import YardError

# The fetch token never lands in argv or .git/config. The helper reads it from the env.
_CREDENTIAL = 'credential.helper=!f() { echo username=x-access-token; echo "password=$YARD_GIT_TOKEN"; }; f'


async def git(*args: str, cwd: Path | None = None, timeout: float | None = 60, token: str = "") -> str:
    """Run git with prompts off. Stderr joins stdout. A nonzero exit is a YardError."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    cmd = ["git"]
    if token:
        env["YARD_GIT_TOKEN"] = token
        cmd += ["-c", "credential.helper=", "-c", _CREDENTIAL]
    if cwd is not None:
        cmd.extend(("-C", str(cwd)))
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        if timeout is None:
            out, _ = await proc.communicate()
        else:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError as exc:
        proc.kill()
        raise YardError(502, "git", "git timed out") from exc
    text = (out or b"").decode(errors="replace").strip()
    if proc.returncode:
        raise YardError(502, "git", text or "git failed")
    return text


async def sync(clone: Path, url: str, ref: str, token: str = "") -> str:
    """Reset the clone to the remote tip of ref. Returns the new HEAD sha.

    The clone is never deleted: the yard app's Caddy mounts a file from it.
    """
    if not (clone / ".git").exists():
        clone.mkdir(parents=True, exist_ok=True)
        await git("init", cwd=clone)
        await git("remote", "add", "origin", url, cwd=clone)
    await git("remote", "set-url", "origin", url, cwd=clone)
    # Fetch what remote_tip resolves, by its full name: a branch named like a tag is the branch here too, and a
    # branch or a tag is fetched by name, as 0.14.0 did; only a full sha is fetched by sha. --end-of-options
    # (git 2.24; the Yard image ships Debian trixie's 2.47) keeps a stored ref such as --upload-pack=... from
    # reading as an option.
    name, _sha = await resolve(clone, url, ref, token)
    if not name:
        raise YardError(502, "git", f"{ref} is not a branch or a tag on the remote")
    await git("fetch", "--depth", "1", "--end-of-options", "origin", name, cwd=clone, token=token)
    await git("reset", "--hard", "FETCH_HEAD", cwd=clone)
    await git("clean", "-ffdx", cwd=clone)
    return await git("rev-parse", "HEAD", cwd=clone)


async def remote_tip(clone: Path | None, url: str, ref: str, token: str = "") -> str:
    """The remote commit for a ref, empty when the ref is on the remote as neither a branch nor a tag."""
    return (await resolve(clone, url, ref, token))[1]


async def resolve(clone: Path | None, url: str, ref: str, token: str = "") -> tuple[str, str]:
    """(full name to fetch, commit) for a ref. A full sha is itself both. ("", "") when the remote has none.

    The lookup follows `git fetch origin <ref>` of 0.14.0, except that a branch wins over a tag: the branch,
    the tag (peeled to its commit), the ref as given when it is a full name (refs/heads/main), then
    refs/<ref> (pull/1/head).
    """
    if FULL_SHA.fullmatch(ref):
        return ref, ref
    cwd = clone if clone is not None and (clone / ".git").exists() else None
    names = [f"refs/heads/{ref}", f"refs/tags/{ref}"]
    if ref.startswith("refs/"):
        names.append(ref)
    names.append(f"refs/{ref}")
    patterns = [pattern for name in names for pattern in (name, f"{name}^{{}}")]
    text = await git("ls-remote", "--end-of-options", url, *patterns, cwd=cwd, token=token)
    found: dict[str, str] = {}
    for line in text.splitlines():
        sha, _, name = line.partition("\t")
        found[name.strip()] = sha.strip()
    for name in names:
        if found.get(name):
            return name, found.get(f"{name}^{{}}") or found[name]
    return "", ""


FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def head(clone: Path) -> str:
    """HEAD of a clone, or empty when there is none."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(clone), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    if proc.returncode:
        return ""
    return proc.stdout.strip()
