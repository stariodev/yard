"""The app clone: sync() resets it to the remote tip; remote_tip() reads ahead."""

import os
import subprocess
from pathlib import Path

import pytest

from app.server import git
from app.shared import YardError


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "Yard")
    env.setdefault("GIT_AUTHOR_EMAIL", "yard@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Yard")
    env.setdefault("GIT_COMMITTER_EMAIL", "yard@example.com")
    return env


def _git(directory: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True, env=_env())


def _out(directory: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(directory), *args], text=True, env=_env()).strip()


def _commit(directory: Path, name: str, text: str) -> None:
    (directory / name).write_text(text)
    _git(directory, "add", ".")
    _git(directory, "commit", "-m", text)


def _remote(tmp_path: Path, name: str = "remote") -> Path:
    """A bare remote with one commit on main. Returns its path."""
    remote = tmp_path / f"{name}.git"
    work = tmp_path / f"work-{name}"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _commit(work, "readme.txt", "one\n")
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True, env=_env())
    _git(work, "push", str(remote), "main")
    return remote


async def test_sync_clones_the_tip(tmp_path):
    remote = _remote(tmp_path)
    tip = _out(remote, "rev-parse", "main")
    clone = tmp_path / "apps" / "heldso" / "repo"
    sha = await git.sync(clone, str(remote), "main")
    assert sha == tip
    assert (clone / "readme.txt").read_text() == "one\n"
    assert git.head(clone) == tip


async def test_sync_follows_new_commits(tmp_path):
    remote = _remote(tmp_path)
    clone = tmp_path / "repo"
    await git.sync(clone, str(remote), "main")
    work = tmp_path / "work-remote"
    _commit(work, "more.txt", "two\n")
    _git(work, "push", str(remote), "main")
    tip = _out(remote, "rev-parse", "main")
    assert await git.sync(clone, str(remote), "main") == tip
    assert (clone / "more.txt").read_text() == "two\n"


async def test_sync_switches_refs(tmp_path):
    remote = _remote(tmp_path)
    work = tmp_path / "work-remote"
    _git(work, "checkout", "-b", "side")
    _commit(work, "side.txt", "side\n")
    _git(work, "push", str(remote), "side")
    clone = tmp_path / "repo"
    await git.sync(clone, str(remote), "main")
    sha = await git.sync(clone, str(remote), "side")
    assert sha == _out(remote, "rev-parse", "side")
    assert (clone / "side.txt").read_text() == "side\n"


async def test_sync_switches_urls(tmp_path):
    first = _remote(tmp_path, "one")
    second = _remote(tmp_path, "two")
    clone = tmp_path / "repo"
    await git.sync(clone, str(first), "main")
    sha = await git.sync(clone, str(second), "main")
    assert sha == _out(second, "rev-parse", "main")


async def test_sync_drops_untracked_files(tmp_path):
    remote = _remote(tmp_path)
    clone = tmp_path / "repo"
    await git.sync(clone, str(remote), "main")
    (clone / "junk.log").write_text("junk\n")
    (clone / "readme.txt").write_text("edited\n")
    await git.sync(clone, str(remote), "main")
    assert not (clone / "junk.log").exists()
    assert (clone / "readme.txt").read_text() == "one\n"


async def test_the_token_stays_out_of_the_config(tmp_path):
    remote = _remote(tmp_path)
    clone = tmp_path / "repo"
    await git.sync(clone, str(remote), "main", token="oit_secret123")
    config = (clone / ".git" / "config").read_text()
    assert "oit_secret123" not in config
    assert "credential" not in config


async def test_remote_tip(tmp_path):
    remote = _remote(tmp_path)
    tip = _out(remote, "rev-parse", "main")
    assert await git.remote_tip(None, str(remote), "main") == tip
    assert await git.remote_tip(None, str(remote), "missing") == ""


async def test_a_missing_branch_fails_the_sync(tmp_path):
    remote = _remote(tmp_path)
    with pytest.raises(YardError):
        await git.sync(tmp_path / "repo", str(remote), "missing")


def test_head_is_empty_without_a_clone(tmp_path):
    assert git.head(tmp_path / "repo") == ""


async def test_an_option_like_ref_is_never_an_option(tmp_path):
    """`git fetch --depth 1 origin <ref>` read a ref that starts with - as an option: --upload-pack ran a
    program on a local remote, and --depth=1 fetched the default branch. --end-of-options stops that, even for a
    stored ref that check_ref would refuse now."""
    remote = _remote(tmp_path)
    marker = tmp_path / "ran"
    script = tmp_path / "pack.sh"
    script.write_text(f'#!/bin/sh\ntouch "{marker}"\nexec git-upload-pack "$@"\n')
    script.chmod(0o755)
    with pytest.raises(YardError):
        await git.sync(tmp_path / "repo", str(remote), f"--upload-pack={script}")
    assert not marker.exists()
    with pytest.raises(YardError):
        await git.sync(tmp_path / "other", str(remote), "--depth=1")


def _tagged(tmp_path: Path) -> tuple[Path, str, str]:
    """A remote with a lightweight tag v1 and an annotated tag v2 on the first commit, then a second commit."""
    remote = _remote(tmp_path)
    work = tmp_path / "work-remote"
    first = _out(work, "rev-parse", "HEAD")
    _git(work, "tag", "v1")
    _git(work, "tag", "-a", "v2", "-m", "v2")
    _commit(work, "readme.txt", "two\n")
    _git(work, "push", str(remote), "main", "v1", "v2")
    return remote, first, _out(work, "rev-parse", "HEAD")


async def test_sync_takes_a_branch_a_tag_and_a_full_sha(tmp_path):
    """0.14.0 synced a tag or a full sha too; an app pinned to one must keep deploying."""
    remote, first, second = _tagged(tmp_path)
    assert await git.sync(tmp_path / "a", str(remote), "main") == second
    assert await git.sync(tmp_path / "b", str(remote), "v1") == first
    assert await git.sync(tmp_path / "c", str(remote), "v2") == first
    assert await git.sync(tmp_path / "d", str(remote), first) == first


async def test_remote_tip_resolves_a_branch_a_tag_and_a_full_sha(tmp_path):
    """remote_tip read refs/heads only: a tag or a sha had no tip, so each check saw a change, or an error."""
    remote, first, second = _tagged(tmp_path)
    assert await git.remote_tip(None, str(remote), "main") == second
    assert await git.remote_tip(None, str(remote), "v1") == first
    # An annotated tag peels to its commit, the revision a sync deploys.
    assert await git.remote_tip(None, str(remote), "v2") == first
    assert await git.remote_tip(None, str(remote), first) == first
    assert await git.remote_tip(None, str(remote), "gone") == ""
    assert await git.remote_tip(None, str(remote), "--upload-pack=x") == ""
    # A moved tag moves the tip.
    work = tmp_path / "work-remote"
    _git(work, "tag", "-f", "v1", second)
    _git(work, "push", "-f", str(remote), "v1")
    assert await git.remote_tip(None, str(remote), "v1") == second


async def test_a_branch_and_a_tag_of_one_name_sync_the_branch(tmp_path):
    """remote_tip picked the branch, but `git fetch origin same` took the tag: each check saw a move and deployed
    the tag's commit again. sync now fetches the full name that remote_tip resolved."""
    remote, first, second = _tagged(tmp_path)
    work = tmp_path / "work-remote"
    _git(work, "branch", "same", second)
    _git(work, "tag", "same", first)
    _git(work, "push", str(remote), "refs/heads/same:refs/heads/same", "refs/tags/same:refs/tags/same")
    assert await git.remote_tip(None, str(remote), "same") == second
    assert await git.sync(tmp_path / "a", str(remote), "same") == second
    # A tag alone still syncs, lightweight or annotated, and so does a full sha.
    assert await git.sync(tmp_path / "b", str(remote), "v1") == first
    assert await git.sync(tmp_path / "c", str(remote), "v2") == first
    assert await git.sync(tmp_path / "d", str(remote), first) == first


async def test_a_full_ref_name_and_a_pull_ref_resolve_as_on_0_14_0(tmp_path):
    """0.14.0 synced refs/heads/main and pull/1/head (git read refs/pull/1/head); the branch-or-tag lookup lost
    them. The tip and the synced commit must agree for each."""
    remote, first, second = _tagged(tmp_path)
    _git(remote, "update-ref", "refs/pull/1/head", first)
    for ref, want in (("refs/heads/main", second), ("pull/1/head", first), ("refs/tags/v2", first)):
        assert await git.remote_tip(None, str(remote), ref) == want, ref
        assert await git.sync(tmp_path / ref.replace("/", "-"), str(remote), ref) == want, ref
