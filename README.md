# Yard

Push a repo to GitHub or Cursor Origin. Yard builds the container and serves the app over HTTPS.

![yard app new, then git push: Yard builds the container with Podman, Caddy serves it over HTTPS, and the app is live](https://raw.githubusercontent.com/stariodev/yard/main/docs/demo.gif)

Yard runs on one Ubuntu VM. It watches the forge, builds each push with Podman, and points Caddy at the new container. A `git push` is the whole deploy. There is no pipeline file and no dashboard.

**Docs: [stario.dev/yard](https://stario.dev/yard)**

## Quick start

On a fresh Ubuntu 26.04 LTS VM, as root, from a clone of this repo:

```sh
./install.sh --domain yard.example.com
```

The script prints an admin token. Then, on your laptop:

```sh
uv tool install staryard
yard login --url https://yard.example.com --token <token>
yard forge setup github          # or: yard forge setup origin

cd my-app
yard app new --caddy app.example.com
git push
```

`--caddy` writes the Caddy site for the app after the first deploy. `yard caddy edit` changes it later: add a host, `basic_auth`, or `forward_auth` to a login service. Caddy checks each change before it serves it.

The command is `yard`. The PyPI name is `staryard`, because `yard` is taken. Python 3.14 or newer is required.

## What an app needs

- Something Yard can build. That is a `compose.yml` with a service `app` on the network `yard`, or a `Containerfile` or `Dockerfile` at the repo root or in `ops/`. Or it is code that Yard knows, and Yard writes the Containerfile itself: Stario, Python (`uv.lock` or `requirements.txt`), Go, Node (npm), or http-nu.
- A web process on port 8000.
- Settings from the environment. `yard env set KEY=VALUE` writes them.
- Persistent files in `/data`. That directory survives every deploy.

Yard runs any app in a container. A [Stario](https://stario.dev) app needs the least setup: no Containerfile. Yard sees `stario` in `pyproject.toml`, installs from `uv.lock`, starts `python -m app.main`, and sets `STARIO_HOST=0.0.0.0`. The deploy log names what Yard chose and why. When Yard is not sure, it stops and says what to add. [How Yard reads a repo](https://stario.dev/yard/what-runs#how-yard-reads-a-repo) lists each file it reads. Any other app in a container works too, and so does software that someone else publishes: [Self-host a service](https://stario.dev/yard/self-host) runs Vaultwarden from an image and Umami from a compose file, with no repo and no forge.

## Deploy time limit

Yard stops a deploy whose build and image pull run longer than `YARD_DEPLOY_SECONDS` (in the Yard env; default 1800, and 0 means no limit). The limit counts from the start of `deploy-<name>`, and it ends when compose starts the new containers: from there, `up --wait` has its own limit of 120 s. The deploy says so with a line that only Yard's apply script can print, so a build cannot end the limit early. A stopped deploy fails with the error `deploy-<name> built past N s (YARD_DEPLOY_SECONDS); Yard stopped it`, and the app keeps the version it ran before. `yard app deploy` and `yard app status` show that error.

The check does not try a stopped revision again, because a build that hangs would hang on each check. Push a new commit, or run `yard app deploy --app <name>` when the cause is gone.

## Docs

The docs at [stario.dev/yard](https://stario.dev/yard) read as a short book in four parts.

Start:

- [The whole idea](https://stario.dev/yard/the-idea) — why Yard exists, what each tool does, and what Yard leaves out.
- [From laptop to live](https://stario.dev/yard/laptop-to-live) — one app from a folder to an HTTPS address, then a change, a setting, and a mistake.
- [One push, start to finish](https://stario.dev/yard/one-push) — one commit followed from your laptop to a live container.

Use:

- [Set up a host](https://stario.dev/yard/install) — a fresh VM to a working Yard in one script and a few commands.
- [Self-host a service](https://stario.dev/yard/self-host) — Vaultwarden from an image and Umami from a compose file, with no repo.
- [Healthchecks](https://stario.dev/yard/healthchecks) — the one line that lets a broken version go back by itself.
- [Your own compose file](https://stario.dev/yard/compose) — workers, databases, and apps in any language.
- [Day to day](https://stario.dev/yard/day-to-day) — logs, settings, domains, branch previews, rollbacks, and cleanup.

How it works, one chapter per part of the host: [the host](https://stario.dev/yard/the-host), [Podman](https://stario.dev/yard/podman), [what an app runs](https://stario.dev/yard/what-runs), [deploys](https://stario.dev/yard/deploys), [Caddy](https://stario.dev/yard/caddy), [settings and data](https://stario.dev/yard/settings), [logs and events](https://stario.dev/yard/logs), [forges](https://stario.dev/yard/forges), and [inside Yard](https://stario.dev/yard/how-it-works).

Reference: [CLI](https://stario.dev/yard/cli-reference), [API](https://stario.dev/yard/api-reference), [Glossary](https://stario.dev/yard/glossary).

## Develop

```sh
uv run pytest
uv run python -m app.server.main
just check                       # ruff, format, pyrefly, pytest
```

The code layout is in [`AGENTS.md`](AGENTS.md). Changes are in [`CHANGELOG.md`](CHANGELOG.md).
