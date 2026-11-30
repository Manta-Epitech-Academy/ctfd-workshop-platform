# Workshop platform

CTFd as the backend for a **workshop** — guided, ordered exercises for beginners, rather than a
capture-the-flag. It is a CTFd **plugin** plus a content pipeline: nothing in CTFd's own source is
modified, so upgrading CTFd is a new tag of `ghcr.io/manta-epitech-academy/ctfd-custom` (built from
[Manta-Epitech-Academy/ctfd-custom](https://github.com/Manta-Epitech-Academy/ctfd-custom), master),
not a local checkout here.

Built for and running a real programme: six workshops built from nine subjects, 145 exercises,
ten live instances, audience French *lycéens* aged 15 to 18.

## What it gives you

- **Progressive unlocking**, free. `Challenges.requirements` is already a JSON column of
  prerequisites, and CTFd already refuses submissions to a step whose prerequisites are not
  solved. The workshop page lets every step be read ahead; only validation waits (PLAN.md §72).
- **One page per subject** instead of a card grid with a modal per challenge — steps as
  accordions, a stepper, the current step open on load.
- **Existing web apps embedded as runtimes.** An editor or emulator that already runs in a browser
  is built once, served same-origin from the instance, and driven by a small adapter. It needs no
  modification to work here.
- **A `quiz` challenge type** — single, multiple, match, freeform regex, plus read-and-acknowledge
  and a rating step that is how end-of-workshop feedback gets collected.
- **A content pipeline.** A folder of Markdown becomes a live workshop; re-running the import
  updates in place and participants keep their solves.
- **Work in progress kept server-side**, per participant, restored before the runtime boots.
- **Two usage modes, one platform.** The same content runs *instructor-led* — a room, at a time,
  where a checkpoint step is validated by the code the instructor reads out — or *self-serve*,
  where that step is a button because there is nobody to ask. The mode is an instance-wide
  setting, read at render and submit time, so flipping it after a session is a toggle and not a
  re-import.
- **Sync from the subject repo, from the admin panel.** Clone, edit, push, press Sync: the
  instance fetches a tarball from GitHub and runs the same importer the CLI runs. Encrypted
  answers are decrypted in the browser, so the passphrase never reaches the server.
- **Three admin pages** the stock panel has no equivalent of: an answer sheet (every step's answer
  as *this* instance will accept it, plus who is where), a feedback report, and the sync page.

## What is not in this repo

- **The workshop content.** Each subject is its own public repo — see below. `deploy/instances.yaml`
  expects them under `content/`.
- **`deploy/secrets.yaml`.** Generated on the first `provision.py` run; it holds the admin
  passwords, session keys and registration codes, and is gitignored.
- **Built runtime dists** (`plugins/workshop/runtimes/`). `tools/build_runtime.sh` rebuilds them
  from a pinned commit.

This is a snapshot of the state that was deployed, published one commit per snapshot, not a
fork with history.

## Layout

```
plugins/workshop/   the plugin — bind-mounted over CTFd/CTFd/plugins/workshop, never a core edit
tools/              ws_parser (parser + linter), sync_subject, sync_workshop, provision,
                    build_runtime, build_vendor, answers.sh, backup.sh
scripts/            phase*_validate — the regression suite, run against a fresh instance
                    content_visibility_check — every authored block on the page, in order
docs/               CONTENT_CONVENTION.md (the authoring convention), CONTRIBUER.md (French,
                    for content authors), DEPLOY.md (the production runbook),
                    RUNTIME_PROTOCOL.md (how a web app becomes a runtime)
compose/            one env file per instance: port and data directory
deploy/             instances.yaml + the nginx vhost templates
PLAN.md             the design of record: 27 numbered decisions and why they went that way
```

No local CTFd checkout: `docker-compose.yml` pulls `ghcr.io/manta-epitech-academy/ctfd-custom`,
built from [Manta-Epitech-Academy/ctfd-custom](https://github.com/Manta-Epitech-Academy/ctfd-custom)
(a fork of CTFd/CTFd, master) with this plugin, its vendored deps, and `tools/` already baked in —
that repo's own `workshop_platform` submodule is what feeds the image build. It is also how a change
here reaches the instances: a merged bump of that submodule publishes the image and restarts every
instance on the cluster.

## Getting started

```bash
git clone https://github.com/Manta-Epitech-Academy/ctfd-workshop-platform workshop_platform
cd workshop_platform

# A subject to import. They are separate repos; instances.yaml expects them here.
git clone https://github.com/kevin-cazal/pypong_subject content/pypong

# The image is private to the organisation: log in once, with a GitHub token
# that has `read:packages`.
docker login ghcr.io -u <github-user>
docker compose up -d                       # ctfd-custom image on :8080, plugin bind-mounted
# run the setup wizard in the browser, then:
python3 tools/sync_subject.py content/pypong \
    --url http://localhost:8080 --admin-user admin --admin-pass '<the one you just set>'
```

`docs/DEPLOY.md` is the runbook for a real deployment: nginx, certbot, one instance per subject,
backups, and how to ship a change to instances that already exist.

## The subjects and runtimes

Content and runtimes live in their own public repos, each a single-commit snapshot of the version
that was deployed. Authored answers are committed only GPG-encrypted.

| Subject | Runtime |
|---|---|
| [pypong_subject](https://github.com/kevin-cazal/pypong_subject) | [tic80-web-editor_runtime](https://github.com/kevin-cazal/tic80-web-editor_runtime) |
| [santa_shooter_subject](https://github.com/kevin-cazal/santa_shooter_subject) | [tic80-web-editor_runtime](https://github.com/kevin-cazal/tic80-web-editor_runtime) |
| [pacman-ghost-ai_subject](https://github.com/kevin-cazal/pacman-ghost-ai_subject) | [pacman-ghost-ai_runtime](https://github.com/kevin-cazal/pacman-ghost-ai_runtime) |
| [shell-rpg_subject](https://github.com/kevin-cazal/shell-rpg_subject) | [shell-rpg_runtime](https://github.com/kevin-cazal/shell-rpg_runtime) (v86) |
| [shell-1_subject](https://github.com/kevin-cazal/shell-1_subject) | [shell-rpg_runtime](https://github.com/kevin-cazal/shell-rpg_runtime) (v86) |
| [miniasm_subject](https://github.com/kevin-cazal/miniasm_subject) | [miniasm_runtime](https://github.com/kevin-cazal/miniasm_runtime) |
| [back2epitech-icebreaking_subject](https://github.com/kevin-cazal/back2epitech-icebreaking_subject) | none |
| [back2epitech-dataset_subject](https://github.com/kevin-cazal/back2epitech-dataset_subject) | none |
| [back2epitech-akinator_subject](https://github.com/kevin-cazal/back2epitech-akinator_subject) | none |

Subjects that run together as one workshop are chained by a `workshop.yaml` in their own repo:
[discover-linux_subjects](https://github.com/kevin-cazal/discover-linux_subjects) (Shell RPG gates
Shell 1) and [back2epitech_subjects](https://github.com/kevin-cazal/back2epitech_subjects) (three
subjects in a strict chain).

## Two rules the code keeps

- **Never edit CTFd core.** There is no local checkout of it here to edit — the instance runs
  `ghcr.io/manta-epitech-academy/ctfd-custom`, built from the
  [Manta-Epitech-Academy/ctfd-custom](https://github.com/Manta-Epitech-Academy/ctfd-custom) fork.
  Everything custom is in `plugins/workshop/`, bind-mounted over the image's plugin dir.
- **Platform strings are English, content is the audience's language.** Every string the platform
  emits into the CTFd UI is English until real internationalisation lands; the workshops themselves
  are written in French. `plugins/workshop/README.md` lists exactly which CTFd APIs the plugin
  touches, so a future CTFd version can be ported against it.
