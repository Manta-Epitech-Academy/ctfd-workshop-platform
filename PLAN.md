# CTFd as a Code Workshop Platform — Research & Plan

Target: use CTFd 3.8.5 (vendored at `CTFd/`) as the **backend of record** (accounts, progression,
scoring, persistence) while replacing the frontend with a purpose-built code-workshop UI.

---

## 1. What CTFd already gives you (do not rebuild these)

| Need | CTFd mechanism | Verdict |
|---|---|---|
| Accounts, sessions, teams | `/api/v1/users`, `/api/v1/teams`, auth views | Free |
| **Progressive unlocking** | `Challenges.requirements` | **Free — this is the big one** |
| Scoring / scoreboard | `Solves`, `Awards`, `/api/v1/scoreboard` | Free |
| Hints (cost points to reveal) | `/api/v1/hints`, `/api/v1/unlocks` | Free |
| Attempt rate limiting & max attempts | built into `/api/v1/challenges/attempt` | Free |
| Grouping exercises into tracks | `Topics`, `Tags` | Free |
| Reference solutions post-solve | `Solutions` (3.8 feature) | Free |
| Admin CRUD + import/export | admin theme, `export.py` / `import.py` | Free |

### Progressive unlocking, concretely

`Challenges.requirements` is a JSON column:

```json
{ "prerequisites": [1, 2], "anonymize": "preview" }
```

`CTFd/api/v1/challenges.py:196-210` filters locked challenges out of the list response, and
`:711-724` blocks solve attempts on locked challenges. `anonymize` controls whether a locked
challenge is hidden entirely or shown as a greyed-out teaser.

**This means "small challenges unlocking progressively" needs zero backend code.** It is a data
modelling exercise: create challenges, set prerequisites, done.

---

## 2. What CTFd does NOT give you (this is the actual project)

1. **CTFd executes no code.** Nothing anywhere in the codebase runs untrusted user input. The
   sandboxed runner is 100% yours to build, and it is the hard part.
2. **No CORS, anywhere.** Grepping the whole codebase for `cors`/`Access-Control` returns *zero*
   hits. A browser SPA on a different origin **cannot** call this API. This dictates the deployment
   topology (see §3).
3. **`attempt()` is synchronous** inside a Flask request worker. Running a test suite there blocks
   a worker for the duration. Needs an async job + polling design.
4. **Structured results have no home.** `ChallengeResponse` is `dataclass(status: str, message: str)`
   — `message` is a flat string. Per-test pass/fail, stderr, and diffs do not fit. They need a
   separate endpoint.
5. **No "pending review" state.** Statuses are only `correct` / `incorrect` / `partial` /
   `ratelimited`. Human-graded exercises need a workaround (see §5, Family B).

---

## 3. Architecture

### 3.1 The CORS constraint drives everything

Three ways to put a custom frontend on CTFd:

| Option | CORS? | Verdict |
|---|---|---|
| A. Custom CTFd theme (Jinja + Vite inside CTFd) | N/A same-origin | Works, but you inherit CTFd's routing and template model — the thing you're trying to escape |
| B. **Standalone SPA, reverse-proxied to one origin** | None needed | **Recommended** |
| C. Standalone SPA on its own origin + `flask-cors` plugin | Must add it | Most friction: `credentials: include`, cookie `SameSite`, CSRF — avoid |

**Recommendation: Option B.** One nginx, one origin:

```
https://workshop.local/          → SPA static build (Vite: React/Svelte + Monaco editor)
https://workshop.local/api/      → CTFd (gunicorn)
https://workshop.local/themes/   → CTFd (admin theme still works for you as instructor)
https://workshop.local/runner/   → code execution service
```

Same origin ⇒ session cookie flows automatically, no CORS, no token distribution.

### 3.2 Auth: use the session cookie, not API tokens

Two paths exist:

- **`Authorization: Token ctfd_<hex>`** — bypasses CSRF entirely
  (`CTFd/utils/initialization/__init__.py:388`) and requires `Content-Type: application/json`.
  Note the parser does `token.split(" ", 1)` and *ignores the scheme word*. But tokens are
  per-user and self-generated in the settings UI — unusable for workshop attendees.
- **Session cookie** — what you want, given same-origin. Caveat: non-GET requests need the CSRF
  nonce, which CTFd only injects server-side into Jinja (`themes/core/templates/base.html:22`,
  `'csrfNonce': "{{ Session.nonce }}"`). A standalone SPA can't read it.

**Fix:** a ~10-line plugin endpoint `GET /api/v1/workshop/session` returning
`{user, team, csrf_nonce}` for the current session. The SPA calls it on boot and sends the nonce
as `CSRF-Token` on writes.

### 3.3 Custom challenge type

Subclass `BaseChallenge` and register in `CHALLENGE_CLASSES`. Follow
`CTFd/plugins/dynamic_challenges/__init__.py` as the structural template — model subclass via
polymorphic identity:

```python
class CodeChallenge(Challenges):
    __mapper_args__ = {"polymorphic_identity": "code"}
    id = db.Column(db.Integer, db.ForeignKey("challenges.id", ondelete="CASCADE"),
                   primary_key=True)
    language      = db.Column(db.String(32))
    starter_code  = db.Column(db.Text)
    test_suite    = db.Column(db.Text)   # never sent to the client
    time_limit_ms = db.Column(db.Integer, default=5000)
```

### 3.4 The submission flow (secure by construction)

Do **not** let the client assert that its code passed. Keep results server-side and submit a
job handle:

```
1. SPA   POST /api/v1/workshop/run   {challenge_id, code}   → {job_id}   (202)
2. Runner executes in sandbox, writes structured result to DB, keyed (job_id, user_id, challenge_id)
3. SPA   GET  /api/v1/workshop/jobs/<job_id>  → {state, tests:[{name,passed,stderr,diff}], ...}
   (poll; render per-test results in the UI)
4. SPA   POST /api/v1/challenges/attempt  {challenge_id, submission: job_id}
5. CodeChallenge.attempt() looks the job up server-side, verifies it belongs to this user AND
   this challenge AND passed → ChallengeResponse("correct"|"partial"|"incorrect", summary)
```

Step 5 is why this is safe: a forged `job_id` belongs to someone else or doesn't exist. And by
routing the final step through CTFd's **standard** attempt endpoint, you inherit solves,
scoreboard, rate limiting, and **prerequisite unlocking** for free — untouched.

Use `status="partial"` for "4/6 tests passing" — it's already supported end to end
(`api/v1/challenges.py:897-916`).

### 3.5 Sandboxing

Do not hand-roll this. Self-host an execution API:

- **Piston** (`engineer-man/piston`) — 60+ languages, resource limits, purpose-built. Best fit.
- **Judge0** — heavier, more features, also solid.
- Roll-your-own Docker-per-submission only if you need a language neither supports.

Non-negotiables: no network in the sandbox, hard wall-clock + memory + PID caps, read-only FS,
non-root, output truncation.

---

## 4. Recommended repo layout

```
CTFd_coding_platform/
├── CTFd/                     # vendored upstream — keep clean, never edit in place
├── plugins/
│   └── code_challenges/      # bind-mounted into CTFd/plugins/ at runtime
│       ├── __init__.py       # CodeChallenge model + BaseChallenge subclass
│       ├── api.py            # /workshop/session, /workshop/run, /workshop/jobs
│       └── migrations/
├── frontend/                 # Vite SPA + Monaco
├── runner/                   # Piston wrapper / job queue
├── content/                  # exercises as version-controlled YAML + tests
│   └── track-01-basics/
└── docker-compose.yml        # nginx, ctfd, mysql, redis, runner
```

Keeping `CTFd/` pristine and bind-mounting the plugin means upstream updates stay a `git pull`.

**Author exercises as files, not through the admin UI.** A `content/` tree of YAML + test files,
plus a sync script that pushes to the CTFd API, gives you review, diffs, and reproducible resets
between workshop runs.

---

## 5. The two exercise families need different mechanics

### Family A — auto-gradable ("write a function that…")

Fully covered by §3.4. Prerequisites chain them into a track. This is the bulk of the workshop
and it works well.

### Family B — creative / open-ended ("code a shooter in TIC-80")

**There is no pass/fail here, and pretending otherwise will produce a bad workshop.** A shooter
game has no unit tests. Options, best first:

1. **Instructor review + Awards API.** Attendee submits their cart; you review and grant points via
   `/api/v1/awards`. CTFd has no pending-review state, so track submission status in your own
   plugin table and surface a review queue in the SPA. Most honest mechanic.
2. **Embed TIC-80's WASM build in the SPA** so attendees run their cart in-page, plus a
   self-attested checklist that reveals the flag. Great experience, weak rigor — fine for a
   workshop.
3. **Static analysis for partial credit** — does the cart define `TIC()`, call `btn()`, call
   `spr()`? Awards `partial` automatically, with a human for the rest.

Suggested: **2 + 1** — embedded player for the feedback loop, instructor Awards for the score.

---

## 6. Phased plan

**Phase 0 — Stand it up (½ day).** `docker-compose up` upstream CTFd unmodified, run setup, create
3 challenges by hand, wire `requirements` between them, and confirm via `curl` that locked
challenges disappear from `/api/v1/challenges`. *Validates the whole progression premise before you
write any code.*

> **DONE 2026-08-03.** Root `docker-compose.yml` runs the submodule read-only (`:8080`, no
> nginx yet); `scripts/phase0_validate.py` automates the whole check against a fresh instance —
> 18 assertions pass. Content: first PyPong exercises, not invented. Verified along the way:
> a locked challenge is hidden (or `'???'` with `anonymize`), attempting it is a hard 403
> (`api/v1/challenges.py:728`), solving unlocks and de-anonymizes the next one immediately.
> Reset: `docker compose down && docker run --rm -v "$PWD/.data:/d" alpine sh -c 'rm -rf /d/*'
> && docker compose up -d`.

**Phase 1 — Plugin skeleton (1 day).** `code_challenges` plugin: `CodeChallenge` model, migration,
`attempt()` stubbed to accept a hardcoded value, admin create/update templates. Confirm it appears
in the admin challenge-type dropdown.

> **DONE 2026-08-03 — rescoped to the `quiz` type** (the CodeChallenge/runner path is deferred,
> §9; quiz was explicitly required, §12). `plugins/workshop/` bind-mounted over the image's
> plugins dir — the `./CTFd` checkout mount was dropped since the image already contains the
> pristine submodule and a read-only parent blocks the overlay mountpoint.
> `scripts/phase1_validate.py`: 19 checks — type registered, all four kinds graded server-side
> (case/order/separator tolerance), answers never in any client payload, score credited.
> Admin create form verified rendering. Details: `plugins/workshop/README.md`.

**Phase 2 — Runner (2–3 days).** Piston in compose. `/workshop/run` + `/workshop/jobs/<id>`.
Structured per-test results. Wire `attempt()` to job lookup. **The riskiest phase — schedule it
early, not last.**

> **Rescoped & DONE 2026-08-03 — content pipeline instead of runner** (runner deferred
> indefinitely, §9). `tools/ws_parser.py` — shared parser/linter for convention 2.0
> (`subject.yaml`, `ws:` markers, resume regions, hint `<details>`, quiz bodies; exercises carry
> their preceding prose as context). `tools/sync_subject.py` — idempotent import into CTFd keyed
> by admin-only Topics (`ws:<subject>:<slug>`): entrypoint → index page, exercises → chained
> standard challenges (validation codes generated into a gitignored instructor sheet), quizzes →
> `quiz` challenges gated by their host exercise. `content/pypong/` — pypong_new converted to
> convention 2.0 (verbatim text, real quiz answers, images via raw.githubusercontent).
> `scripts/phase2_validate.py`: 28 checks including idempotent re-sync (0 re-created, solves
> preserved), in-place content edits, and **board ordering** — the parser assigns a subject-wide
> source-reading `order` (exercise then its hosted quizzes), synced to CTFd's native
> `Challenges.position` so the challenge board follows reading order instead of alphabetical.

**Phase 3 — SPA (3–5 days).** ~~Vite + Monaco. Session bootstrap, track/challenge navigation,
editor, run button, test-result panel, submit-on-pass.~~

> **ON HOLD 2026-08-04 (user).** The CTFd frontend may well be enough: §13's single-page
> workshop view already solves the "not ideal frontend" problem, and the editors/runtimes the
> SPA would have rebuilt **already exist as standalone web apps** (tic80-web-editor,
> pacman-ghost-ai, v86-runner + shell-1/shell-rpg, a p5.js editor to come). The remaining
> question is not "build an SPA" but "embed a runtime into the workshop page" — see §14.

**Phase 4 — Content pipeline (1–2 days).** `content/` YAML + sync script. Author the real
exercises. Expect this to take longer than you think — writing good progressive exercises with
solid test suites is the real intellectual work.

**Phase 5 — TIC-80 track (2–3 days).** ~~Embedded player + review queue + Awards.~~

> **ON HOLD 2026-08-04 (user).** Superseded in part by §14: the TIC-80 surface is the existing
> tic80-web-editor embedded through the runtime protocol, not a player written here. The review
> queue (§11) stays a separate, still-wanted piece of work.

**Phase 6 — Workshop hardening (1 day).** Reset script between cohorts, backups, load-test the
runner at your expected concurrency, rehearse a full run.

---

## 7. Open decisions

1. **Languages?** Drives runner config and test-harness format. One language is dramatically
   simpler than four.
2. **Teams or individuals?** CTFd is configured one way or the other at setup and it is painful to
   change later.
3. **Expected concurrency?** 15 attendees and 150 are different runner architectures.
4. **Is the scoreboard desirable?** Competition motivates some workshops and poisons others. CTFd
   can hide it — decide deliberately.
5. **Live workshop or self-paced?** Affects whether unlocking is prerequisite-driven or
   time-gated.
6. **Does an attendee's code persist between sessions?** Not a CTFd concept — needs a plugin table
   if you want it. (Strongly recommended; losing work mid-workshop is demoralizing.)

---

## 8. Biggest risks

| Risk | Mitigation |
|---|---|
| **Sandbox escape / resource exhaustion** — you are running untrusted code | Use Piston/Judge0, no network, hard limits. Never `exec()` in the Flask process. |
| **Runner blocks Flask workers** | Async job + poll (§3.4). Never execute inside `attempt()`. |
| **CORS discovered late** | Settled now: same-origin reverse proxy. |
| **Upstream CTFd drift** | Plugin bind-mount, zero edits to `CTFd/`. |
| **Open-ended exercises don't fit the model** | Accept it — Awards + human review, not fake tests. |
| **Content authoring underestimated** | Start writing exercises during Phase 2, not Phase 4. |

---

## 9. Révision 2026-08-03 — generalization beyond code workshops

Source: the real workshop catalog (Notion database `sujets-coding-club`,
`notion.so/epitech-academy/28521bfd6dd7806e9736c8dbd7255384`). 21 workshops across TIC-80/Lua,
Python (CLI + datascience/jupyter), p5js/JS, HTML/web, shell/Linux, Arduino/IOT, and CTF/cybersec.
Durations 1h ("Immersion") to a full day. Some already run on CTFd (`lab.epitech.academy/ctfd/spring`).

The Notion pages are fetchable without auth via the public API
(`POST <site>/api/v3/loadCachedPageChunkV2` / `queryCollection`) — a content sync script can pull
directly from Notion, so authors keep writing there.

### What the catalog changes

1. **Content structure is consistent and maps onto CTFd.** Self-serve workshops (e.g. "Devine le
   Nombre") follow: Lore → Prérequis → ordered Étapes, each Tutoriel + Mise en pratique (objective
   + expected output). This is exactly chapters → challenges.
2. **Validation must be pluggable per challenge**, not tests-only:
   - `flag` — CTF workshops, native CTFd, zero code
   - `checkpoint` — guided builds: student compares output with expected, self-validates (or enters
     an instructor code). Today's de-facto mechanic for everything non-CTF.
   - `tests` — auto-graded, needs a runner; only where suites actually exist (currently: nowhere)
   - `review` — creative work, Awards + plugin review queue
3. **The workspace panel is per-workshop config**: TIC-80 WASM, Python console, p5js iframe,
   or `external`/`none` (online-python.com, physical Arduino — platform only tracks progression).
4. **The server-side runner drops to lowest priority.** TIC-80 WASM, p5js, and Pyodide cover most
   domains in-browser; `checkpoint` covers the rest. Piston/Judge0 only matters if/when real
   auto-grading is wanted.
5. **Mode is per-workshop admin config**: `self_serve` (full prose consignes) vs `instructor_led`
   (bullet reminders). Every challenge carries both consigne variants; the frontend switches on a
   plugin config value read at session bootstrap.

### Revised priorities

1. Content model + Notion sync (chapters/challenges, two consigne variants, validation kind,
   workspace kind) — the platform's core value
2. Frontend workshop shell (the early mockup in `frontend/` demonstrates this: workshop-generic layout,
   mode toggle, checkpoint + tests validation, TIC-80 + Python workspaces)
3. CTFd plugin: session endpoint, workshop config (mode), checkpoint validation mapped to attempts
4. Embedded runtimes (TIC-80 WASM exists in `../tic80-web-editor`; Pyodide for Python)
5. Runner (deferred indefinitely — only for real auto-grading)

---

## 10. Deployment model — one CTFd instance per session (CLAUDE.md, 2026-08-03)

Terminology: **subject** (one content repo) < **workshop** (starter subject + advanced subjects)
< **session** (a workshop, at a place and time, with identified people). See
`docs/CONTENT_CONVENTION.md` §3.0/§4.1.

- **One CTFd instance per workshop session.** Total audience can reach ~2000 users; a single
  shared instance for all workshops does not scale and mixes unrelated cohorts. Instances are
  cheap: compose stack (nginx + ctfd + db + redis) + content sync at provisioning.
- **Session-free instances** are the self-serve variant: permanently up, anyone anytime, may
  follow a branch head via webhook instead of a pinned ref.
- **A workshop repo is almost self-sufficient to deploy an instance.**
  `provision(repo_url, ref)` is the whole interface: the repo's `workshop.yaml` carries the
  subject composition (pinned refs) and optional CTFd setup values (`instance:` block —
  user_mode, scoreboard). A single subject repo is directly deployable as an implicit
  one-subject workshop. Only mode (manual for now), secrets (`flag_env`), and attendees stay
  outside the repo.
- **Provisioning flow:** `provision(repo_url, ref)` → compose up fresh instance → CTFd setup
  from `instance:` values → sync subjects at pinned tags/commit ids → import attendee
  accounts → set mode (instructor-led / self-serve, manual). Teardown or archive after the
  session; scoreboard/awards export before teardown if wanted.
- **Starter gating across subjects:** the starter subject's final exercise(s) become CTFd
  prerequisites of every advanced subject's entry challenges — native `requirements`, no
  custom unlock code. Ordered advanced subjects chain; unordered ones fan out from the starter.

---

## 11. Instructor-led review queue (2026-08-03)

In instructor-led mode, "mark as done" is a **submission for review**, not a self-validation.
Flow: participant submits → pending entry in the instructor's queue → instructor approves or
rejects. **An unreviewed submission never blocks progression unless the exercise says
`review: blocking`** (convention §3.5).

CTFd mapping (it has no pending-review state, §2.5):

- Plugin table `submissions(id, user_id, challenge_id, status: pending|approved|rejected,
  payload, auto_result, submitted_at, reviewed_by, comment)` — the queue is plugin-owned.
- **Non-blocking (default):** the CTFd solve is recorded *at submission time* — native
  prerequisites unlock immediately, points are provisional. On approval the solve stands and
  observables are checked off. On rejection the solve is deleted: points retracted, exercise
  back to "à refaire". Accepted trade-off: deleting the solve can re-lock descendants, but
  in-room review latency is minutes, and the participant should redo the exercise anyway.
- **`review: blocking`:** no solve until approval; the participant waits. Reserved for gates
  (e.g. the last exercise of a starter chapter) where building on a wrong foundation wastes
  the participant's time.
- Auto-checkable validations (tests, flag, quiz) still auto-check in instructor-led mode; the
  result is attached to the submission (`auto_result`) so the instructor reviews outcomes.
- The review UI shows the exercise's `obs` entries as checkboxes — grading and competency
  tracking in one gesture. This supersedes the Awards-based workaround from §5 Family B for
  standard exercises; Awards remain for ad-hoc bonuses.

## 12. QUIZ submission type on the CTFd backend (2026-08-03)

Quizzes (convention §3.7, parsed by `quiz_lib.py`) become a first-class CTFd challenge type:

- `QuizChallenge(Challenges)` — polymorphic identity `quiz`, following the
  `dynamic_challenges` template. Columns: `quiz_type` (single|multiple|match|freeform),
  `spec` (JSON: question, items — what the client may see), `answers` (JSON, **never
  serialized to the client**; excluded from the read schema).
- One quiz = one CTFd challenge, linked to its parent exercise by `requires` at import, so a
  quiz can gate or simply reward. Points from the `ws:` marker (or default).
- Submission goes through the **standard** `/api/v1/challenges/attempt` endpoint with a JSON
  `submission` (selected letters, match pairs, or free text) — solves, scoreboard, rate
  limiting inherited untouched.
- `attempt()` grades single/multiple/match by comparison; **`freeform` is graded by regular
  expression** — the answer entry in `quiz_answers.yaml` is a regex (or list of regexes, any
  match wins) applied to the trimmed free text. CTFd already ships regex flag matching
  (`CTFd/plugins/flags`, type `regex`) — reuse its compare logic, including the
  case-insensitive option. The linter compiles every regex at CI time so a broken pattern
  fails the build, not the workshop.
- **Answers at rest:** correct answers never appear in the markdown (upstream rule). They live
  in `quiz_answers.yaml` at the subject repo root, imported into the `answers` column at sync.
  Public repo caveat: plaintext answers are lookup-able; where that matters, the file is
  encrypted (age/sops) with a deploy-time key — same trust model as `flag_env`. Author's
  choice per subject.

## 13. Participant UI: one page per workshop, not one modal per challenge (2026-08-04)

Decided with the user. CTFd's board (a card grid opening a modal per challenge) is a CTF
interface: it optimizes for *picking* an unrelated challenge out of many. A workshop is the
opposite — an ordered document you work through — and the modal actively hurts there: it hides
the surrounding context, has no place to show progress, loses the reading position, and is
awkward on a small screen. It is the classic "modal for primary content" antipattern.

**Replacement:** `GET /workshop` (plugin blueprint, `plugins/workshop/page.py`), linked in the
navbar via `register_user_page_menu_bar`. The whole subject is one scrollable document:

```
<workshop title>            progress bar, "n / total steps completed"
[ sticky stepper: Intro › part › part › part … ]     each chip: icon + state + n/total
## Intro                    the entrypoint document (index page), folded once work has begun
## <part>                   = challenge category = chapter heading of the subject
   [ stepper: step › step › step ]                   only when the part has more than one
   > <step>  accordion: statement + hints + answer form + inline feedback
```

Design rules that came out of it:

- **It is a stepper, not a breadcrumb.** Breadcrumbs mean containment (`Home > Cat > Item`);
  these are *siblings in sequence*. Same chevrons, different promise — so it is styled and
  labelled as progress, and the nested one sits inside its part instead of being a second
  sticky bar.
- **Never state by colour alone** (~8% of men are colour-blind, and projectors wash colour
  out): every chip and step carries an icon (✓ ▶ ○ 🔒) plus a screen-reader state word.
- **Do not make people click to read.** The current step is open on load, done steps are
  folded, locked ones show what unlocks them. Accordion-by-default would add a click per step.
- ~~**Locked steps show their title, never their statement** (`REVEAL_LOCKED_TITLES`).~~
  *Superseded by §72 (2026-11-29): every step's statement, hints and toolbox are readable;
  only its answer control waits for the prerequisites.*
- **Nothing reloads.** Answering re-reads `/api/v1/workshop/graph`, updates the steppers, and
  fills whatever just unlocked via `/api/v1/workshop/step/<id>`, which renders the *same*
  Jinja partial the page uses — one implementation of the quiz controls, no JS copy to drift.

**Landing (2026-08-04):** a signed-in participant lands on `/workshop` — both `/` and the
default post-authentication redirect are retargeted in `plugins/workshop/landing.py`
(`before_request` / `after_request`, no core edit). CTFd honours an explicit `?next=` *before*
its own fallback, so deep links are untouched; anonymous visitors still get the public index
page, which is also the Intro section of the workshop page for everyone else. *Since §53, only
where the instance offers its own registration: where Jump is the only way in, they are sent to
Jump.*

Consequences: the challenge board and its modal still exist (untouched, still reachable at
`/challenges`, just no longer the first thing a participant sees — and since §30, no longer in a
participant's navbar at all, nor at the end of a Parcours node); the Parcours graph becomes secondary — the inline steppers cover progress for a linear subject, and
the graph earns its place only once subjects really branch.

## 14. Embedding existing runtimes into the workshop page (2026-08-04)

> **Approved by the user 2026-08-04.** This is the design of record for runtimes, not a
> proposal: same-origin iframe + the WRP protocol below. The open questions in §14.6 are
> parameters still to pick, not a re-litigation of the approach.

**Question.** The runtimes already exist as standalone web apps — `tic80-web-editor` (React +
Vite + Monaco + TIC-80 PRO WASM), `pacman-ghost-ai` (static, Monaco + Fengari Lua),
`v86-runner` and its two products `shell-1` / `shell-rpg` (Alpine guest in v86 + xterm), with a
p5.js editor to come. How do they get into the workshop page as a hideable pane, and how does a
*future* runtime get wired in without hassle?

### 14.1 What the existing runtimes already tell us

Read before deciding — this is not a green field:

- **They are already built to be embedded under a path prefix.** `v86-runner` builds static with
  `VITE_BASE` (documented example: `/lab/`), `tic80-web-editor` publishes a GHCR image and a
  Pages build. Serving them from our own origin under `/runtime/<id>/<version>/` costs a compose
  service and an nginx location.
- **They already compose by wrapping, not by forking.** `shell-1` and `shell-rpg` are
  *products*: a submodule of `v86-runner` plus an `integrations/main.js` entry that imports
  `@runner/app.js` and registers plugins. A runtime adapter belongs in exactly that slot.
- **`shell-1` already carries the subject inside the runtime** (`#subject-panel` next to the
  terminal), and `pacman-ghost-ai` ships its `atelier*.md` in the repo. Moving that text to CTFd
  is the whole point: the runtime becomes a dumb execution surface, the platform owns content,
  progress and scoring.
- **Focus is already a known problem — and an iframe *fixes* it.**
  `shell-1/integrations/plugins/scrollFocus.js` exists solely because xterm and v86 capture
  wheel and keyboard globally, so the subject pane and the terminal fight over input inside one
  document. An iframe is a native focus and event boundary: that entire class of hack goes away.
- **`shell-1` already ships a CTFd plugin** (`integrations/ctfd_shell1_flags`: dynamic HMAC
  flags + custom Python validators, spec carried in `connection_info`). It works, but it is
  *per-workshop* plugin code — the thing to generalize into the workshop plugin later, not the
  pattern to repeat per runtime.
- **Assets are big.** The shell disk images are 256–512 MB. For a room of 30 (or a session of
  2000) this is the dominant operational constraint and argues for serving runtime assets from
  the session's own deployment, not GitHub Pages.

### 14.2 Decision: same-origin iframe

| Option | Verdict |
|---|---|
| **Same-origin iframe**, served next to CTFd | **Recommended** |
| Cross-origin iframe (GitHub Pages, separate host) | Rejected as default |
| Mount the runtime into the workshop page (no iframe) | Rejected |
| Separate tab/window | Keep as an optional "pop out", not the default |

*Why not same-document:* every runtime is a whole app — React vs vanilla, its own global CSS,
its own global key/wheel handlers. Mounting them into CTFd's Alpine/Bootstrap page means CSS
collisions, the `scrollFocus.js` war on every runtime, one runtime crash taking the page with
it, and rebuilding each app as a mountable library. It also breaks their standalone use.

*Why not cross-origin:* storage for a cross-site iframe is partitioned (Chrome) or blocked
(Safari ITP). `tic80-web-editor` autosaves the cart to `localStorage` — embedded, a student's
work would silently diverge from the standalone app, or vanish. Clipboard also needs explicit
`allow=` grants, and copy-paste into a shell is not optional in a Linux workshop. CTFd has zero
CORS support (§3.1), so anything beyond `postMessage` would need new endpoints anyway.

*Why same-origin works:* `localStorage` behaves exactly as standalone, clipboard and focus are
free, `postMessage` still gives a clean contract, and one nginx already serves `/` and `/api/`
(§3.1) so adding `/runtime/…` is a location block.

**Trust caveat, stated honestly.** A same-origin iframe can reach CTFd's cookies and API as the
user. For *our own* runtimes this is acceptable, and it grants a student nothing they don't
already have with devtools on any CTFd page — they still cannot read a flag they haven't earned.
It would be unacceptable for a third-party runtime: the rule is **embed only runtimes we
control**. If that ever changes, the escape route is designed in below (host-owned persistence
makes a cross-origin, storage-partitioned iframe viable).

### 14.3 The contract: a small runtime protocol (WRP)

One versioned `postMessage` protocol, implemented once on the CTFd side (generic, never changes
per runtime) and once per runtime as a ~50-line adapter. A runtime that speaks it is wired in by
metadata alone.

Guest → host: `ready` (handshake: protocol version, runtime id, capabilities) · `result`
(a task is done, with detail) · `submit` (propose an answer) · `state` (dirty/snapshot).
Host → guest: `init` (protocol, session, options) · `load` (the active step and its workspace:
cart, starter files, disk image) · `focus` · `snapshot?`.

Three rules carry most of the value:

0. **`result` is advisory — a runtime never solves a step** (§14.6). Student code shares the
   page context in at least one runtime, so anything auto-submitted on the runtime's word is
   forgeable by the student.
1. **The runtime never calls the CTFd API.** It asks the host to submit; the host owns the CSRF
   nonce, the endpoint and the error handling. So credential handling exists in one place, a
   runtime bug cannot become a scoring bug, and every runtime stays fully usable standalone
   (GitHub Pages, offline, tests) because without a host the protocol is simply silent.
2. **One iframe per workshop, not per step.** Booting a 256 MB VM per accordion step is
   unacceptable; the pane is mounted lazily on first open, kept alive, and told which step is
   active via `load`. §13's single-page view is what makes this possible — a modal or a page
   reload per challenge would kill the VM every time.

### 14.4 Wiring a runtime in (the "without hassle" part)

Declared in the subject/workshop metadata, consistent with §10's "the repo is enough to
deploy":

```yaml
runtime:
  id: tic80
  source: ghcr.io/kevin-cazal/tic80-web-editor:<tag>   # or a release dist tarball
  mount: /runtime/tic80/<version>/
  pane: { title: "TIC-80", default: open, size: "55%" }
```

with per-step overrides in the markdown marker (`<!-- ws: runtime: {cart: carts/step3.tic} -->`).
Distribution: GHCR image behind nginx where one already exists (tic80), otherwise a static dist
unpacked into a shared volume. Both are pinned by version and cached immutably — which also
answers the 256 MB disk image: pull once per room, serve from the LAN.

Adoption cost per runtime, in order of payoff:

| Runtime | Work |
|---|---|
| **tic80-web-editor** (pypong) | Adapter + an `?embed=1` chrome-less mode. Already has autosave and a URL-param convention. |
| **pacman-ghost-ai** | Move `atelier*.md` into a subject repo (content convention); the game already knows when the ghost behaves, so it can emit `result`. Highest payoff: it proves "content in CTFd, runtime dumb". |
| **shell-1 / shell-rpg** | Adapter as one more `integrations/plugins/*.js`; **delete** the in-runtime subject pane and most of `scrollFocus.js`. Then generalize `ctfd_shell1_flags` (dynamic HMAC + validators) into the workshop plugin. |
| **p5.js editor (future)** | Built against WRP from day one — it is the template. |

### 14.5 Suggested phases (replacing the on-hold Phase 3)

- **A. Spec, no code** — `docs/RUNTIME_PROTOCOL.md` + the metadata schema above. **DONE 2026-08-04.**
- **B. Host side** — the hideable, resizable, lazily-mounted pane in the workshop page plus the
  protocol client, validated against a trivial mock runtime (so tests never boot a VM).
  **DONE 2026-08-04** — `plugins/workshop/runtime.py`, `assets/runtime.js`,
  `assets/runtime/mock/`. The mock proves the advisory rules: emitting `result`/`propose`
  changes no progress.
- **C. First real runtime** — tic80 for pypong, end to end. **DONE 2026-08-04.**
  `tools/build_runtime.sh tic80` builds the dist for its mount path (fetching the *compiled*
  TIC-80 PRO WASM from the project's GitHub Pages build rather than recompiling it with
  Emscripten — 20-40 min and several GB otherwise), and `adapters/tic80.js` is 60 lines. The
  tic80-web-editor repository was not modified at all. Verified in-browser: the frame mounts on
  demand, TIC-80 boots, Monaco loads, and the cart autosaves to `tic80-web-editor-cart` **on
  CTFd's origin** — the §14.6 persistence claim, confirmed.
- **D. Content migration** — pacman-ghost-ai text into a subject repo. **DONE 2026-08-05.**
  Split in two: `kevin-cazal/pacman-ghost-ai_new` is the subject (convention 2.0 `subject.yaml`,
  `intro.md` + `atelier1.md` + `atelier2.md` + `img/`), `kevin-cazal/pacman-ghost-ai_runtime` is
  the app with history preserved and the instructions pane, markdown loading and images stripped
  — the original repo untouched. Both private for now. This is the first **multi-document**
  subject, and it is what forced the rest: `sync_subject.py` gained asset upload (images were
  imported as broken links otherwise), one closing step per document rather than one per
  subject, and one CTFd Page per document so each part gets a navbar entry and a route
  (`/workshop/<part>`). `/workshop` became the index of those parts — cards for a multi-part
  subject, a redirect for a single-part one. Convention 2.0 itself was published at
  `kevin-cazal/workshop-content-tools`, with `tools/check_parser_sync.py` failing the validation
  suite if the vendored parser drifts from it. Running on :8081 (`compose/pacman.env`).
- **E. v86 family** — shell-1/shell-rpg, and generalize the dynamic-flag plugin.

### 14.6 Resolved with the user (2026-08-04)

**1. Progression — "runtime does not gate progression."**

Clarifying the question that was asked back, there were three possible meanings, and they are
very different:

| Meaning | Who decides a step is solved | Verdict |
|---|---|---|
| *Gate* — the runtime's verdict unlocks the next step | the runtime | **No** (user) |
| *Auto-submit* — the runtime notices the task is done and submits for you | CTFd, but triggered by the runtime | **No** — see below |
| *Advisory* — the runtime says "this looks done", the participant still submits | CTFd, triggered by the participant | **Yes** |

So `result` is **advisory only**: it may light up the submit control, prefill an answer field
with something the runtime legitimately produced (e.g. a flag the guest VM printed), or show a
"looks done" marker. It never solves anything by itself. Validation codes and quizzes stay the
only mechanics that actually solve a step.

This is not just conservatism. In `pacman-ghost-ai` the **student's own Lua runs in the page's
JS context** (Fengari) — so student code can emit a `postMessage`. If the host auto-submitted on
`result`, "write a ghost AI" would collapse into "postMessage a fake result". Advisory-only
closes that path for every runtime at once, without needing to reason about each one's sandbox.

**2. Server-side persistence — "does my runtime need special code? I want to keep the runtime
runtime-only."**

**No runtime code at all.** This falls out of the same-origin decision (§14.2): the iframe and
CTFd share one origin, therefore *one* `localStorage` bucket. The keys `tic80-web-editor` already
autosaves to are directly readable and writable from the workshop page. The host can snapshot
them to a plugin table on a timer and restore them on open, keyed by CTFd user — generic, blind
to the runtime's schema, and invisible to the runtime, which keeps behaving exactly as it does
standalone.

Consequences worth knowing:

- **It fixes shared classroom machines.** Today two students on one PC share the browser's
  storage and see each other's cart. Host-driven restore keyed by CTFd user id makes the pane
  show *your* work regardless of the machine.
- **Editor-scale only.** The origin's `localStorage` quota (~5–10 MB, now shared between CTFd and
  every mounted runtime) fits carts and source files, not a v86 VM state. Shell workshops persist
  through the guest's 9p `/mnt/host` share instead — a different mechanism, out of scope here.
- The optional `snapshot`/`state` protocol messages stay in the contract for runtimes that
  *want* to be explicit, but nothing requires them.

**3. Pane placement — side-by-side is fine for most cases.**

Side-by-side is the default. `pane.placement: side|bottom` stays in the runtime metadata so a
terminal-shaped runtime can ask for a bottom drawer, but nothing has to set it.

## 15. Scoping santa_shooter — `topology: free`, `requires`, and what they miss (2026-08-05)

The real workshop of CLAUDE.md (French lycéens, TIC-80 + Lua, four chapters) is the next
subject to convert. Two convention fields it needs are documented at
`docs/CONTENT_CONVENTION.md:146-147` and implemented **nowhere** — not in `ws_parser.py`, not
in `sync_subject.py`. This section scopes them against the actual repo content, read at
`kevin-cazal/santa_shooter@6350590`.

### 15.1 What the content actually is

31 exercises over four documents. Confirmed by reading the files, not the CLAUDE.md summary:

| Document | Exercises | Heading level | Shape |
|---|---|---|---|
| `starter1.md` | 9 | `##`, scoped by `#` | linear |
| `visual_effects2.md` | 7 | `##` | 3 linear + **4 optional bonus** |
| `code_refactor3.md` | 5 (of 7 `##`) | `##` | linear, gates gameplay |
| `gameplay4.md` | 10 | `###`, grouped by `##` | **free choice, independent** |

`gameplay4.md` states the rule in its own prose: *"Choisir un ou plusieurs défis dans la liste,
dans l'ordre de son choix. Chaque défi est indépendant des autres."* That is the requirement,
in the author's words.

Three corrections to the CLAUDE.md table, which is stale:

- **The reference solutions mostly do not exist.** Only `starter.lua` and `visual_effect/step1..7.lua`
  are in the repo. There is no `code_refactor/` and no `gameplay/` directory. Instructor
  material either way, so it does not block conversion, but do not plan around it.
- **Slug collisions are already solved.** "Sprite" x3 and "Input" x2 in `starter1.md` scope by
  their parent `#` (`slugify(f"{category}-{title}")`), giving `mouvement-joueur-sprite`,
  `bullet-sprite`, `enemy-sprite`. Gotcha #2 needs no new mechanism.
- **Four exercises have no body at all.** `## Bonus SFX` and `## Bonus Music` are bare headings;
  most others are two or three bullets. Converting is *authoring*, not transcription — and
  CLAUDE.md forbids inventing workshop content, so this needs the author.

### 15.2 The two fields are not sufficient — `optional` is the missing third

`topology: free` and `requires` between them express **unlocking**. They cannot express
**counting**, and `visual_effects2.md` needs it.

A bonus exercise must (a) unlock after `Particules`, (b) gate nothing downstream, (c) **not
count towards completion**. `requires` gives (a) and (b): point the bonus at `particules`, and
point the next chapter at `particules` too rather than at the bonuses. Nothing expresses (c).
Without it, a participant who skips all four bonuses tops out at 3/7 in that part and can never
reach 100% — which breaks the §13 invariant that 100% is reachable and is what gets the
end-of-workshop feedback in (`phase2_validate.py`: *"100% is unreachable without feedback"*).

The mechanism already exists on the plugin side: `page.py` `NON_TASK_KINDS` and the `counts`
flag do exactly this for the closing note. It needs a convention field to drive it —
`optional: true` on an exercise — and one line in the sync to carry it through.
**Resolved with the user 2026-08-05: `optional: true` it is.**

### 15.3 Semantics to fix before coding

**`topology: free` — what gates the members.** Every exercise of a free chapter takes the same
single prerequisite: the node preceding the chapter in board order (the chapter's *entry*). No
intra-chapter chain. CTFd's `requirements.prerequisites` is a plain AND-list, so this is native.

**What a free chapter gates in turn.** **Resolved with the user 2026-08-05: the chapter's
closing step — "I'm done here".** Reasoning below.
"Choose one or more" means there is no last node to hang the next chapter off. Three options:

| | Behaviour | Verdict |
|---|---|---|
| next requires **all** members | defeats "choose one or more" | no |
| next requires the chapter's **closing step** | the participant declares the chapter finished; the closing step already exists, generated from trailing prose | **recommended** |
| next requires **N of M** | no OR and no threshold in CTFd — plugin-side gating logic | not for this |

The cost of the recommendation is that the closing step becomes clickable at any time, so a
participant *can* skip a free chapter wholesale. For optional creative content that is
acceptable; for a gating chapter it would not be. It does not arise in santa_shooter, where
`gameplay4.md` is last — decide it before a free chapter ever sits mid-course.

**`requires` needs stable ids.** Ids are derived from headings unless an explicit `id:` is set,
so a cross-chapter `requires` silently breaks when someone rewords a heading. Any `requires`
target should carry an explicit `id:`, and the linter must reject a target that does not
resolve — already promised at `CONTENT_CONVENTION.md:303`, implemented nowhere.

### 15.4 The work, by file — **DONE 2026-08-06**

Items 1, 2, 4, 5, 6, 7 and 8 landed in `25432d0`; item 3 and the content landed on 2026-08-06.
Status per item is noted inline below. The converted subject is `content/santa_shooter`
(31 exercises, 4 parts, 4 closing steps), synced and walked end to end on a disposable
instance: part 1 linear, part 2 with both bonuses skipped reaching 4/4, part 4 opening all ten
challenges at once with only its closing step current, and 3/11 after "I'm done here".

**`tools/ws_parser.py`**
1. **Retain chapters as nodes.** Today a `type: chapter` heading is treated exactly like prose:
   it sets `category` and is discarded. `topology` lives on a chapter, so there is nothing to
   hang it on. Needs a `Chapter` record (slug, title, topology, its exercises).
2. Parse `topology`, `requires`, `optional` into typed fields instead of leaving them in the
   raw `meta` dict, where the sync currently ignores them.
3. **Fix the category hijack while in there.** `if node_type in ("chapter", "prose") and level < 3:
   category = title` means *any* level-2 prose heading silently renames the part. It bit pacman
   (`## Glossaire`) and it will bite `code_refactor3.md` (`## Notion d'objet en Lua`, prose,
   sits before four exercises and would take their category).
   **Resolved 2026-08-06: an explicit `type: prose` marker no longer opens a part.** The first
   idea — "only chapters name parts" — is wrong: pypong carries `type: chapter` on its H1 and
   takes its parts from unmarked `##` headings, so that rule would flatten it into one part.
   An explanatory heading and a part heading are textually identical, so the author has to be
   the one to say which is which; writing the marker is how they say it. Unmarked headings keep
   the old behaviour, which is where every existing subject's parts come from — pypong and
   pacman parse to byte-identical categories after the change.
4. Linter: `requires` targets resolve; `topology` only on chapters; no `requires` cycles;
   `optional` only on exercises.

**`tools/sync_subject.py`**
5. Replace the linear spine (`zip(chain, chain[1:])`) with a resolver: explicit `requires` wins;
   otherwise the enclosing chapter's topology decides (linear → previous sibling, free → chapter
   entry); optional nodes are never anyone's implicit predecessor.
6. Carry `optional` onto the challenge so the page can read it.

**`plugins/workshop/page.py`**
7. `counts = False` for optional steps — same path as `NON_TASK_KINDS`.
8. **CURRENT in a free chapter.** `_steps` marks the first unlocked-and-unsolved step CURRENT
   and auto-opens it. With ten simultaneously available challenges that is arbitrary: it points
   at whichever happens to be first in source order. A free chapter should mark none of them
   CURRENT and present them as a menu — CLAUDE.md is explicit that `gameplay4.md` "is a menu,
   not a chain, and should not be rendered as a linear list". The `/workshop` index cards
   already render this shape correctly (several parts "Available now"); the *step* list inside
   a part does not.

**Content** — `subject.yaml`, an `intro.md`, and `ws:` markers for 31 exercises. The bulk of
the wall-clock, and the part that needs the author. **Converted 2026-08-06**, with the
author's markdown carried over verbatim. Three deliberate deviations, all reversible:

- **`## Bonus SFX` and `## Bonus Music` were bare headings** in the source, so the first pass
  carried them as `type: prose` rather than importing two steps with no instructions. **Closed
  2026-08-06 with the author's approval, and it was transcription after all**: the reference
  code for both exists. `visual_effect/step1..7.lua` maps 1:1 onto the seven headings of that
  document, `step4` being SFX (`sfx(0)` at the shot, `sfx(1)` at both collisions, plus a
  waveform in the cart) and `step5` being music (`music(0, -1, -1, true)` at top level, track 0
  left to compose). So §15.1's "the reference solutions mostly do not exist" is true of the
  subject as a whole but **not** of `visual_effects2.md`, which is complete — the gap was
  documentation, not design. The bodies were written from that code, in the file's own style,
  and the subject is now **31 exercises**.
- **A closing note per part** ("Fin de la partie N"). The convention builds the closing/rating
  step out of trailing prose, and three of the four documents had none. Part 4's is also the
  free chapter's "I'm done here" gate.
- **`gameplay.md` renamed to "la partie Gameplay"** in the part 3 closing text: the file was
  renamed to `gameplay4.md` in `6350590` and the reference was left behind, and a participant
  has no filenames to look at anyway.

Also worth knowing: `starter1.md` gives three steps named "Sprite" and two named "Input". The
slugs scope by parent (`bullet-sprite`) so nothing collides, but the *display* names repeat,
disambiguated only by the part heading above them. Fine as it stands; a fix would be either
authoring (rename the headings) or a page change (show the part next to the step name).

**Not needed:** the tic80 runtime is already built and validated (phase C), so this does not
wait on phase E.

### 15.5 What is already free

- `plugins/workshop/graph.py` reads whatever prerequisites exist and reverses them into edges.
  A DAG with fan-out needs no change; the Parcours page draws it as-is.
- CTFd's `requirements.prerequisites` is an AND-list, natively evaluated, filtered from list
  responses and refused at solve time. Nothing here needs a custom unlock engine.
- Board `position` and the closing-step insertion are order-based and topology-blind.

## 16. Server-side persistence of work in progress (2026-08-06)

§14.6 resolved the *how* with the user and nothing was built: "work in progress lives in the
browser, so two students sharing a machine share a cart". This section is the design, then the
implementation.

### 16.1 What the same-origin decision already gives

The runtime frame is served from CTFd's own origin (§14.2), so the frame and the workshop page
share **one** `localStorage` bucket. The host can therefore read and write the runtime's keys
directly, with no message, no runtime code, and no cooperation from the runtime at all. The
adapter already announces which keys are its own — `ready.storageKeys`, honoured by nobody until
now (`adapters/tic80.js` reports `tic80-web-editor-cart` and `tic80-web-editor-layout`).

So the whole feature is: **read those keys, POST them, and put them back before the frame boots.**

### 16.2 The rule that matters: whose work is this?

Restoring "the server copy" unconditionally would lose work whenever the server copy is older
than what is on the machine. Keeping "the local copy" unconditionally is exactly today's bug: the
next student on that PC inherits the previous one's cart.

So the host stamps the bucket with an **owner**: `ws-workspace-owner = "<user id>:<runtime>"`,
plus `ws-workspace-local` = the epoch ms of the last local change it saw. At mount time:

| Local bucket | Server row | Action |
|---|---|---|
| owner is someone else, or absent | anything | **Server wins.** Restore it, or *clear the runtime's keys* if the server has nothing. This is the shared-machine fix, and clearing on an empty server row is the half that makes it work. |
| owner is me | none | Keep local. First session, or an instance that has never saved. |
| owner is me | older than `ws-workspace-local` | Keep local — unsaved work on this machine outranks a stale snapshot. |
| owner is me | newer | Restore it. They worked somewhere else since. |

Restoring happens **before the iframe is created**, because a runtime reads its storage once at
boot. That falls out of the pane being lazily mounted: the snapshot is fetched at page load, and
`mount()` waits for it.

### 16.3 Saving

A poll, not a message: `localStorage` fires no event in the document that wrote it, and the point
is to need nothing from the runtime.

- Fingerprint the watched keys every 5 s; when it changes, mark dirty and stamp `ws-workspace-local`.
- Flush at most every 15 s, and immediately on `pagehide` / `visibilitychange: hidden` with
  `fetch(..., {keepalive: true})` — `sendBeacon` cannot carry the CSRF header.
- **Never save before the first restore has completed**, or an empty bucket overwrites a good
  snapshot on a slow connection.

### 16.4 Storage

One row per (user, runtime): `workshop_workspace(id, user_id, runtime_id, data JSON, updated)`,
unique on (user_id, runtime_id), created by the plugin's existing `app.db.create_all()`.

- `GET /api/v1/workshop/workspace` → `{keys, updated}` for the current user, `{}` when there is none.
- `POST` the same shape → upsert, returns `updated`.
- Authed only, and **the user id comes from the session, never from the body** — otherwise this
  is a "read another student's work" endpoint.
- Caps: 16 keys, 512 KB serialized. A cart with sprite and map data is tens of KB, so this is
  generous; the limit exists so a stuck loop cannot fill the disk. Over it: 413, and the client
  stops trying rather than retrying forever.

**Editor-scale only** (§14.6): the origin's `localStorage` quota is a few MB, shared with CTFd.
Carts and source files fit. A v86 disk image does not, and shell workshops persist through the
guest's 9p share instead — a different mechanism, out of scope here.

### 16.5 Deliberately not in scope

- **Conflict resolution beyond last-write-wins.** Two tabs of the same user share one bucket, so
  they cannot diverge; two machines at once is not a workshop scenario worth merging carts for.
- **History or snapshots per step.** One current state per runtime. Versioning is a different
  feature and would need a retention policy.
- **Instructor access to a participant's work.** The row is a natural hook for §11's review queue
  (read the cart the student is asking about), but reading someone else's work needs the review
  queue's authorization, not an ad-hoc admin route.

## 17. The feedback report (2026-08-06)

Ratings have been landing in CTFd's own `ratings` table since 2026-08-04 and nothing reads them.
With santa_shooter each participant leaves **five** verdicts (one per part, plus the workshop)
on top of per-step content ratings, so there is now enough there to act on.

### 17.1 Two populations, not one

They answer different questions and must not be averaged together:

| Population | Where it comes from | The question it answers |
|---|---|---|
| **Verdicts** | ratings on `quiz_type = 'rating'` steps — the closing step of each part, plus the subject's final one (`workshop_final_step`, §16 of the fixes) | did this *part* land? did the workshop? |
| **Step quality** | ratings on every other challenge, given inline once a step is done | which exercise is badly written? |

Until 2026-08-06 every part's closing step asked "how was this workshop?", so the first column
was unusable — four answers to the same question, three of them about something else. That is
fixed, which is what makes this report worth building now.

### 17.2 The denominator is the finding

Two 👎 out of three raters is a crisis; two out of forty is noise. Every row therefore carries
**how many people could have rated it** — solvers of that step — beside how many did. A step
nobody rated is not a good step, it is an unmeasured one, and the report says so rather than
leaving a blank.

### 17.3 Anonymous by default

The aggregate and the comments are shown **without names**. Teenagers rate honestly when the
answer is not attributable, and the value here is "which step is weak", not "who complained".
`ratings.user_id` still exists for anyone who needs it later — this is a choice about the
report, not about the data.

### 17.4 Shape

`GET /admin/workshop/feedback`, admins only, registered in the admin menu bar (CTFd's own
`register_admin_plugin_menu_bar`) so it sits where an instructor already looks. Sections:

1. **The workshop verdict** — the final closing step: split, response rate, every comment.
2. **Part by part** — one row per part in reading order, so a part that loses people is visible
   as a shape rather than as a number.
3. **Step quality, worst first** — the working list. Sorted by 👎 count, then by how many rated:
   the point of the page is to find what to rewrite before the next session.
4. **`feedback.csv`** — the same rows, for anyone who would rather work in a spreadsheet.

Not built: per-session comparison (one instance is one session, so the instance *is* the
grouping), and any notion of a trend over time.

### 17.5 Drift between vendored content and its subject repo (built alongside)

`tools/check_content_sync.py` compares `content/<subject>` with the repo it came from, the way
`check_parser_sync.py` does for the parser. The mapping lives in `content/upstreams.yaml`
(platform bookkeeping, deliberately not a `subject.yaml` field: which copy the platform vendors
is not something a subject repo should have to know). The repos are private, so it goes through
`gh api` and reports **skip** without an authenticated CLI — never a pass.

`subject.yaml` is compared as parsed YAML rather than bytes, because the vendored copy carries a
header comment saying it is the vendored copy.

**`content/pypong` is deliberately unmapped.** It is a *conversion* of `pypong_new` — that repo
is still schema 1.5, with `metadata.yaml` and visible `> QUIZ.A1.1` markers, in another org — so
comparing them would report the conversion itself as drift on every run, forever. The check says
so out loud instead of pretending pypong is covered.

## 18. Phase E — the v86 family, scoped (2026-08-06)

`shell-1` (Shell 101/102) and `shell-rpg` are Alpine guests running in the browser under
[v86](https://github.com/copy/v86). Phase E was written as "embed them and generalize the
dynamic-flag plugin". Reading the repos, it is three jobs, and one of them was a real unknown.

### 18.1 What already exists

| Piece | What it is | Reusable as-is? |
|---|---|---|
| `kevin-cazal/v86-runner` | the generic UI: xterm serial console, 9p host-file browser, plugin menu API. Builds with a **relative base** (`./`) so `dist/` can be served under any path prefix | **yes** — that is exactly what `/runtime/<id>/<version>/` needs |
| `shell-1`, `shell-rpg` | product repos: runner + their own VM image + subject content | as runtimes, yes |
| `.v86b` bundle | BIOS + raw disk + a v86 `save_state`, packed by `pack-v86-bundle.mjs`. The save state is why a workshop VM appears instantly instead of cold-booting Alpine | yes |
| `ctfd_shell1_flags` | CTFd plugin: HMAC-per-team dynamic flags + custom Python validators, spec carried in `connection_info` | the *mechanism*, yes; the packaging, no (§18.4) |
| `deploy_challenges` | pushes `challenges/*/challenge.yml` + `private/flag.yml` into CTFd | it is the other content pipeline (§18.4) |

### 18.2 Finding: v86 does **not** need cross-origin isolation

This was the gate. `shell-1` serves `COOP: same-origin` + `COEP: require-corp` and ships
`coi-serviceworker.js`, and if v86 genuinely required cross-origin isolation then **CTFd's whole
origin** would have to become isolated — which would break every cross-origin subresource in
existing content (pypong's images are hotlinked from raw.githubusercontent) unless the workshop
moved to `COEP: credentialless`. That would have shaped the entire deployment.

It is not required. Measured, not assumed:

- Neither `v86.wasm` nor `v86-fallback.wasm` declares a **shared** memory in its wasm memory
  section, and `libv86.js` never references `SharedArrayBuffer`.
- A harness serving v86 + the shell-rpg disk **without** COOP/COEP, with the emulator in an
  iframe inside an ordinary page, boots to an Alpine autologin shell:
  `crossOriginIsolated=false`, `SharedArrayBuffer=undefined`, serial output ending in
  *"Welcome to Alpine!"*.

So embedding v86 is the same shape as tic80: build a dist for its mount path, serve it
same-origin, inject an adapter. The COI headers upstream are inherited caution.

### 18.3 The real constraint is bandwidth, not disk

`v86-runner` boots from `hda: { buffer: diskBuffer }` — the **whole** disk is downloaded into
memory before the VM starts. shell-rpg's image is 256 MB raw (~90 MB on disk, less again
compressed). One student on GitHub Pages: fine. Thirty students on school wifi at 09:05: not
fine, and that is the actual deployment.

**Resolved with the user 2026-08-06, twice.** First: sessions are internet-hosted most of the
time (a standalone session stays possible because the repos are public and clonable). Then, on
seeing the measurements: **keep the whole `.v86b` bundle.** A 45-second cold boot is the
frustration the save state was built to remove, and the 330 MB is a distribution problem, which
is solved by a CDN, mirrors and downloading ahead of time — all of which already exist (§18.7).

That decision is the one that keeps §14's rule intact: **`v86-runner` is not modified at all.**
The measurements below stay on the record because they price the alternative, not because the
alternative was taken.

Original framing:

**Sessions are internet-hosted most of the time** (a
standalone session stays possible because the repos are public and clonable). That removes the
LAN assumption, so option 1 below is not enough on its own and range loading becomes the
requirement rather than the refinement.

Measured on the shell-rpg image, with the harness of §18.2 counting bytes served:

| Path | Transferred to reach a shell | Time to prompt |
|---|---|---|
| **Range-loaded raw disk** (`hda: {url, async: true}`) | **32 MB** — 30 MB of the 256 MB disk, plus wasm and BIOS | 45 s (a real cold boot) |
| Whole-bundle `.v86b` (what `v86-runner` does today) | the entire disk **and** the save state, before the VM starts | ~instant once downloaded |

So the two options trade the same currency in opposite directions: range loading moves 8× less
data but pays a cold boot; a save state skips the boot but makes the download mandatory and
larger. Not measured here: the size of a `.v86b` save state, because no state artifact exists on
this machine to weigh — building one is part of E1.

Three ways out, considered:

1. **Serve the bundle from the session's own CTFd instance** (same-origin, like every other
   runtime). One instance per session already runs on the room's network, so the transfer is
   LAN-speed and the "one reverse proxy" question answers itself. Costs disk on the instance and
   makes `tools/build_runtime.sh` responsible for staging a large artifact.
2. **Range-loaded disk** (`hda: {url, async: true}`), which v86 supports natively and the
   harness above used — only the blocks the guest touches ever transfer. This needs a change in
   `v86-runner`, i.e. touching a runtime repo, which §14 deliberately avoids. Given the answer
   above it looked mandatory — until the bundle decision above, which drops it. Recorded as the
   fallback if bandwidth ever bites: it needs an additive change in `v86-runner` (a disk *URL*
   source beside the existing buffer source) so the product repos keep working standalone.
3. Keep it on GitHub Pages and embed cross-origin — rejected: partitioned storage, no adapter
   injection, and §16 persistence stops working.

### 18.4 Two content pipelines, one platform

shell-1's challenges are `challenge.yml` (name, category, description markdown, value, tags) plus
`private/flag.yml`, deployed by `deploy_challenges` into a **CTFd fork** with the flags plugin
mounted. The platform's are convention-2.0 subject repos read by `sync_subject.py` into stock
CTFd. Both work; they do not compose, and CLAUDE.md is explicit that custom behaviour belongs in
one plugin rather than a fork.

Reconciling means, in order: convert the challenge set to a subject repo (the descriptions are
already markdown, so this is transcription plus `ws:` markers), then bring the two flag
mechanisms into `plugins/workshop/` — CTFd core already handles static and regex flags, so what
has to move is **dynamic HMAC flags** (per participant rather than per team, since these
instances run in `users` mode) and **custom validators**. Validation codes stay the interim
mechanic for everything else.

### 18.5 Suggested order

- **E1. Embed. DONE 2026-08-06.** `tools/build_runtime.sh shell-rpg` builds a 4.5 MB dist for
  `/runtime/shell-rpg/<sha>/` (the repo's own Pages sequence, submodules and all — its
  application code *is* the v86-runner submodule, and `fzstd` lives there, so installing only the
  product repo's dependencies fails to resolve the bundle loader). `adapters/shell-rpg.js`
  announces `ready` and handles `focus`; it reports **no** storage keys, because the runner keeps
  only debug flags in `localStorage` and the participant's work lives in the 9p share. Verified
  in a browser: the pane mounts inside the workshop page, the adapter is injected, the handshake
  fires, and the welcome screen offers its download links and file picker — the manual flow of
  §18.8, unchanged from how the workshop already runs.
- **E2. Distribution. DONE 2026-08-06** — §18.3 (keep the bundle) and §18.8 (a mirroring cache
  in the stack, with the manual flow kept). No 330 MB artifact touches the instance.
- **E3. Convert the content.** **shell-rpg first — it is the starter** (resolved with the user
  2026-08-06); shell-1 is the advanced subject that follows it. Which makes this pair the first
  real test of something specified and never built: see §18.6.
- **E4. Generalize the flags.** Dynamic HMAC + custom validators into `plugins/workshop/`, so the
  CTFd fork can be retired.

**Persistence note (§16):** the 9p host share is where a shell workshop's work lives, and
`v86-runner`'s own README says host VFS state is *not* captured in a v86 memory snapshot. So the
workspace snapshot for this family is the 9p tree, not `localStorage` — the runner already
exposes a tar.gz export of a folder, which is the hook. Same table, different collector.

### 18.6 shell-rpg then shell-1 is the first true *workshop*, and that is unbuilt

Every subject so far has been deployed as an implicit one-subject workshop. `shell-rpg` (starter)
followed by `shell-1` (advanced) is the composition CLAUDE.md calls non-negotiable — "the starter
must ALWAYS be done before doing more advanced subjects" — and `docs/CONTENT_CONVENTION.md` §4.1
specifies it: a workshop repo with `workshop.yaml`, `role: starter | advanced`, and the gating
rule that every advanced subject's entry challenges take the starter's final exercises as
prerequisites.

**Neither `sync_subject.py` nor `ws_parser.py` mentions `workshop.yaml`.** The sync handles one
subject, full stop. pacman looked like a counter-example but is not: its two ateliers are two
*documents* of one subject, chained by the ordinary linear spine.

So phase E carries an extra job that phases A–D never surfaced, and it is not a small one:
multi-subject import, cross-subject prerequisites, and a decision about what a second subject
does to `/workshop` (a second index? a workshop-level index above the part cards?). Worth
scoping on its own before E3, rather than discovering it while converting content.

### 18.7 How the bundle is built and shipped — it is already solved

Read from the repos rather than assumed (`shell-rpg-vm-image/.github/workflows/release.yml`):

1. `alpine-make-vm-image` + the repo's `build.sh`, under `sudo` with `nbd`, produce
   `alpine-bios-256M.img` — 256 MB raw.
2. `v86-runner`'s `build-state` boots that disk headless to a console of a fixed size
   (`V86_STATE_CONSOLE_COLS/ROWS`) and saves `alpine-bios-256M.v86state` — 342 MB.
3. `build-bundle --disk … --state … -o …` packs BIOS + disk + state into
   `shell-rpg-256M.v86b` — **330 MB**, the format defined in `v86-runner/src/bundle/format.js`.
4. CI uploads it to **Cloudflare R2** (`s3://epitech/…`, `cache-control: public, max-age=3600`),
   verifies a ranged GET against the public URL, and attaches all three artifacts to a GitHub
   Release.

And the app already knows where to get it — `shell-rpg/.env.example`:

```
VITE_OFFICIAL_BUNDLE_URL=https://cdn.cazal.eu/shell-rpg-256M.v86b
VITE_MIRROR_BUNDLE_URLS=<github release>,<gitlab generic package>,<lab.epitech.academy>
```

A CDN primary plus three mirrors, picked in the welcome overlay. **So the platform never serves
the bundle**: `tools/build_runtime.sh` stages only the dist (a few MB), and the runtime fetches
its own VM exactly as it does standalone. The GitHub release asset has been downloaded 7,429
times, so this path is not theoretical.

**The one gap.** Neither `cdn.cazal.eu` nor the GitHub release asset returns
`Access-Control-Allow-Origin` (checked with an `Origin` header and a ranged GET: 206, range
honoured, no ACAO). A cross-origin `fetch()` therefore fails, which is why the app offers a
*download link plus a file picker* rather than loading the bundle itself. Two ways forward, and
they are the operator's call, not the platform's:

- **Enable CORS on the CDN** for the workshop origins — one setting in R2/Cloudflare — and the
  pane can load the VM by itself. Worth pairing with a versioned filename and a long
  `max-age`: at `max-age=3600` a participant who comes back tomorrow re-downloads 330 MB.
- **Keep the manual flow**, and have the subject's first step carry the download link and the
  "pick the file" instruction. Costs nothing, works today, and matches how the workshop is
  already run.

Either way E1 is small: a `v86` case in `tools/build_runtime.sh` that builds the product dist
with `VITE_BASE=/runtime/v86/<sha>/`, and an adapter. No 330 MB artifact ever touches the CTFd
instance.

### 18.8 A generic mirroring cache in the compose stack (2026-08-06, the user's design)

**Resolved: the manual flow stays** — the subject's first step carries the download link and the
"pick the file" instruction, which is how the workshop is already run and costs nothing.

Alongside it, the stack gains a service that serves a resource from the **first upstream that
answers**, then a local copy, caching whatever it fetches. It is deliberately generic: nothing in
it knows what it is serving. The first user is a 330 MB `.v86b`, and a runtime dist, a dataset or
an ISO would work the same way.

    GET /<any/path>  ->  upstream 1  ->  upstream 2  ->  3  ->  4  ->  local copy  ->  404

| Link | When it earns its place |
|---|---|
| CDN (Cloudflare R2) | normal case: someone else's bandwidth, already cached at the edge |
| GitHub release asset | the CDN is down, or a school network blocks it |
| GitLab / lab mirror | the ones shell-rpg already lists in its own `.env` |
| local copy in a volume | the venue's uplink is down — the case that actually ruins a session |

It is **nginx configuration and nothing else** (`compose/mirror/default.conf.template`), turned
on with `--profile mirror` so existing instances come up unchanged. Upstreams are four
environment variables; unused slots point at the discard port, which refuses instantly and falls
through. A release's 302 towards a signed URL is followed server-side, so the response stays
cacheable instead of becoming a redirect the browser cannot fetch cross-origin.

Three properties fall out of it, and they are why it is worth a service:

1. **The CORS gap closes by itself.** Neither the CDN nor GitHub sends
   `Access-Control-Allow-Origin` (§18.7); the mirror does. So the pane *can* fetch a bundle
   directly if that is ever wanted, without asking anyone to change a CDN setting.
2. **The venue pays once.** The first participant fills the cache; everyone else is served from
   disk at LAN speed. That is the classroom benefit of hosting locally, without staging 330 MB
   by hand on every instance.
3. **It is the first piece of the single-origin topology** §3.1 always assumed and never needed
   until now, because CTFd was alone on its port.

Deliberately not part of it: choosing a mirror by geography, health checks, or anything that
deserves the name load balancing. Sequential fallback plus a cache is the whole design — the CDN
carries the load, the mirror carries the failures.

Verified by `scripts/mirror_check.sh` against nginx stub upstreams, with `docker stop` for an
outage: first upstream serves and caches, a stopped first upstream falls through to the second
*including its redirect*, a stopped second falls through to the local copy, a missing resource is
a plain 404, and a range request is still served from cache once every upstream is gone.

## 19. Composing subjects into a workshop — the gap E3 walks into (2026-08-06)

`docs/CONTENT_CONVENTION.md` §4.1 specifies `workshop.yaml`: a workshop repo naming several
subject repos with `role: starter | advanced`, an optional `order:` for advanced ones, and the
gating rule from CLAUDE.md — *the starter must always be completed before any advanced subject*.
**Nothing implements it.** `tools/sync_subject.py` imports exactly one subject and writes
instance-wide configuration computed from it. shell-rpg (starter) then shell-1 (advanced) is the
first pair that needs this, so it has to be built before E3, not during it.

### 19.1 Everything that assumes a single subject

Inventoried rather than guessed, because the surprises are in the small parts:

| Place | Today | With two subjects |
|---|---|---|
| Topics `ws:<subject>:<slug>` | already namespaced per subject | **fine as is** — this is why re-sync stays idempotent |
| Assets `ws-<subject>/…` | namespaced | **fine as is** |
| `instructor_codes.<subject>.yaml` | one sheet per subject | **fine as is** |
| Board `position` | numbered 1..N per sync, `offset = 1` for the intro | both subjects start at 1 and interleave — needs a per-subject base |
| `__intro__` step | gates the first exercise so nobody skips the introduction | the *advanced* subject's intro is where the cross-subject gate belongs |
| `workshop_documents` | the parts of this subject, overwritten each sync | must accumulate, and carry which subject each part belongs to |
| `workshop_optional`, `workshop_free` | id lists, overwritten | must be unions across subjects |
| `workshop_final_step` | this subject's closing step | only the **last** subject's may claim to end the workshop |
| CTFd Page `index` | the subject's entrypoint document | two subjects fight over one route |
| `/workshop` index cards | a flat list of parts | needs grouping by subject once there is more than one |
| progress counters | every step on the instance | see D5 |
| **`workshop_runtime`** | **one runtime for the whole instance** | **the blocker — see D3** |

### 19.2 Not a finding after all: it is one runtime, parameterized

The first reading of this was wrong and the author corrected it. shell-rpg and shell-1 are **the
same runtime**: both are thin products over `v86-runner`, and the images are interchangeable —
shell-rpg's bundle boots on shell-1's app and the other way round. Comparing the two repos, a
product adds only:

- `integrations/main.js`: `import "@runner/app.js"` plus two small plugins (the bundle download
  link, wheel routing) and a label;
- `integrations/subject.css` and its own welcome HTML;
- a default bundle URL and filename.

Of which, embedded in CTFd, one is redundant already: shell-1's `#subject-panel` renders the
workshop text inside the app, and the platform's whole point is that CTFd renders it.

So the per-subject variation is **data, not a dist**: which bundle to download, what to call it,
and some welcome copy. That has a home already — the adapter runs *inside* the frame with DOM
access, and `init` is where the host tells it about the world. Extending that message with the
subject's runtime `params` lets one dist serve both subjects, with no change to either product
repo.

Two consequences, both good:

- **§14 rule 2 does not bend.** The frame stays mounted across steps *and* across subjects; only
  the parameters change. The teardown-on-crossing worry disappears.
- **A whole slice disappears.** What was going to be "per-subject runtimes" is now a `params`
  field on the declaration and three lines in the adapter, which belong to E3a.

A participant crossing into a subject whose image differs still has to pick a different bundle.
That is inherent to a 330 MB VM, not a platform decision, and it is what the welcome screen is
for.

### 19.3 Decisions to take before writing code

- **D1 — where the manifest lives.** The convention says a workshop repo naming subject repos by
  `repo` + `ref`. Content is currently *vendored* (`content/<subject>`), so the first
  implementation should accept a manifest that names **vendored directories**, with the
  repo+ref form arriving with §10's `provision(repo_url, ref)`. Otherwise E3 is blocked on a
  deployment story it does not need.
- **D2 — what "the starter's final exercises" means. Resolved with the user 2026-08-06: the
  starter's closing step.** Reasoning:
  it already exists, it is one edge rather than N, and acknowledging it is the participant
  saying they are done — the same reasoning as the free-chapter gate in §15.3. The alternative,
  "every leaf exercise of the starter", makes the graph dense for no gain.
- **D3 — per-subject runtime *parameters*, not per-subject dists** (§19.2, corrected by the
  author). The declaration gains `params` (bundle url, filename, whatever a later runtime
  needs); the host sends them in `init`; the adapter applies them to the DOM it already
  controls. One dist, one frame.
- **D4 — one index or two.** Recommend `/workshop` staying the single entry, grouping its cards
  by subject when there is more than one, and each subject keeping its own intro step. A
  workshop-level landing page above the subjects is more UI for a two-subject workshop.
- **D5 — what the progress bar measures. Resolved with the user 2026-08-06: per subject**, plus
  a workshop total on the index. The
  §13 invariant that 100% is reachable and gates the feedback then applies **per subject**: each
  subject keeps its own closing rating, and only the last one asks about the workshop (already
  true since the §17 fix). A single instance-wide bar would tell a participant who finished the
  starter that they are at 40%, which is discouraging and wrong.
- **D6 — advanced ordering.** `order:` present chains them; absent means they all hang off the
  starter and may be done in any order. That is `topology: free` one level up, and the resolver
  already knows the shape.

### 19.4 What this is not

Not multi-tenancy: **one instance per session** stays (§10), and a workshop is still one
instance. Not several *workshops* per instance. Not per-subject accounts, scoreboards or
configuration — those are instance-level and stay that way.

### 19.5 Slices

- **E3a — DONE 2026-08-06.** `tools/sync_workshop.py` reads `workshop.yaml`, lints every subject
  before touching the instance, and syncs them in board order through the same `sync()` — which
  gained `position_base`, `gate_on` and `standalone`, and now returns what the caller needs to
  accumulate. Instance-wide settings are written once by `write_instance_config`. Verified on a
  composed workshop (`content/workshops/tic80-double`: PyPong then Santa Shooter) by
  `scripts/workshop_check.py`: the starter's steps all precede the advanced subject's, no two
  steps share a board position, the advanced subject's intro requires the starter's closing step
  and nothing else, a fresh participant cannot open it, the four configs describe the whole
  workshop, part routes are namespaced per subject, and the index links to all five parts.
  Two bugs it caught on the way: both subjects' intros were pinned to position 1, and a document
  named after its own subject produced `workshop/pypong-pypong`.
- **E3b — DONE 2026-08-06.** `/workshop` groups its cards by subject as soon as there is more
  than one, each group carrying its own progress and a starter/next badge; a single-subject
  workshop keeps the flat grid it had. Parts number within their subject. One thing the grouping
  surfaced: five parts meant five navbar entries, which wrapped CTFd's fixed navbar onto three
  lines and covered the page heading — so in a workshop the part Pages are created `hidden`,
  which drops the menu link and keeps the route. The index is the hub (D4).
- **E3c** — convert the content: shell-rpg first, then shell-1, which is when the whole thing
  gets exercised for real. One `v86` dist serves both.

(The former per-subject-runtime slice folded into E3a as a `params` field once §19.2 was
corrected.)

### 19.6 shell-rpg's content lives in the guest, not in markdown (2026-08-06)

E3c assumed shell-rpg had text to convert. It does not, and that is worth writing down before
somebody goes looking for it again.

Reading `shell-rpg-vm-image`: the guest carries a quest engine
(`/usr/local/share/shell_rpg_engine_mpy/`) with **~25 quests** — `Mkdir`, `HiddenCreate`,
`Treasure`, `ReadFile`, `Move`, `Copy`, `SortBooks`, `Shortcut`, `KillProcess`, a `King`
questline, `Story1`–`Story5` — each teaching a shell command through an NPC. The whole workshop
*is* the game. The repo's only markdown is its README, and the guest→host bridge (`hvc1`) carries
zone-background filenames, **not** quest completion.

Two consequences:

- **The subject is deliberately thin** (`content/shell_rpg`): an entrypoint that gets the VM
  loaded, one step for taking the terminal in hand, and a closing step. Copying the quests into
  CTFd would be maintaining a second, worse copy of a game that already explains itself, and
  CLAUDE.md forbids inventing workshop content anyway.
- **If CTFd should ever track quest progress**, the guest has to say so: emit an event per quest
  over `vm-bridge`, and the adapter forwards it as an advisory `result` (rule 0 — the runtime
  never solves a step). That is a guest change plus ten lines of adapter, and it is a *design*,
  not a conversion. Worth doing only if the room needs it.

It also made the §19.2 `params` field real: `content/shell_rpg/subject.yaml` declares
`runtime.params.bundle_url` / `bundle_name`, the sync carries them into `workshop_runtime`, the
page hands them to the frame in `init`, and `adapters/shell-rpg.js` points the welcome screen's
download link at them. One dist, per-subject data, verified in a browser — the link read
`https://cdn.cazal.eu/shell-rpg-256M.v86b` with the right filename.

**Still open: shell-1.** That one *does* have convertible content — ~100 `challenge.yml` files
with markdown descriptions and `private/flag.yml`, in two chapters (Shell 101, Shell 102) — and
it is the advanced subject of this pair. It is a conversion job of the same shape as
santa_shooter, plus E4's flag work, and it has not started.

## 20. shell-1 and the flags it needs — scoping E3c's second half with E4 (2026-08-06)

shell-1 is the advanced subject of the shell pair, and unlike shell-rpg it *does* have content to
convert. Scoped together with E4 because the two turn out to be one question: **what validates a
step**.

### 20.1 What shell-1 is, counted (corrected 2026-08-06)

**Counted from `git ls-files`, not from the disk** — the first pass counted 47 challenges with
five missing flags, and both numbers were wrong. See §20.6.

`kevin-cazal/shell-1-challenges` @ `5fc0f7f` (the local clone is at the same commit):

| | |
|---|---|
| Challenges | **42** — 19 in `shell_101`, 23 in `shell_102` |
| Shape | one directory each: `challenge.yml` + `private/{flag.txt.gpg,writeup.md}` |
| `challenge.yml` | name, author, category, description (French markdown), value, type, state, tags, requirements, sometimes hints and files |
| Flags | **42 — one per challenge, none missing**, `shell1{…}`, GPG-encrypted in the repo |
| Writeups | **42**, one per challenge, `private/writeup.md` — instructor material, never imported |
| Hints | 45 |
| Images | 27, declared as `files:` and referenced from the description |
| Prerequisites | a **pure chain**: every challenge but the first takes exactly the previous one |
| Points | 1 to 445, hand-tuned, summing to exactly 9,999 |

The prerequisite chain matters: it is precisely what the parser's implicit linear spine already
produces, so the conversion needs no `requires:` at all.

### 20.2 The finding: the fork's dynamic flags are unused

`ctfd_shell1_flags` implements HMAC-per-team dynamic flags and custom Python validators, and E4
was written as "generalize it into the workshop plugin". But the flag spec it reads lives in
`private/flag.yml`, and **there is no `flag.yml` in the challenge set — not one.** Every live
challenge is a static `shell1{…}` flag, which **CTFd core already handles**.

So E4 is not a port. It is: convert the content, point the instance at stock CTFd, and the fork
plus the plugin become unnecessary. Dynamic flags stay available as a *future* need — per-
participant flags are the answer to copying in a room — but nothing today asks for them, and
building them now would be building for a use that does not exist yet.

### 20.3 The real gap: the platform overwrites authored flags

This is what actually blocks the conversion. `sync_subject.py` sets every exercise's flag to a
generated **validation code** — the interim checkpoint mechanic, where the instructor reads a
code out and the participant types it. shell-1 does not work that way: its flags are the
*answers* (`shell1{exemple}`, `shell1{exemple2}`), discovered by doing the task. The convention has
always allowed for this — `platform.validation_default: checkpoint | tests | flag | review` —
and the sync only implements `checkpoint`.

So the work is:

1. **Authored answers need a home.** Not the markdown: a flag printed next to its exercise is
   not a flag. The natural shape is the one quizzes already use — a sidecar
   `flags.yaml` beside `quiz_answers.yaml`, keyed by exercise id, gitignored or encrypted the
   way shell-1 already encrypts `flag.txt`.
2. **The parser** carries `validation:` per exercise (already a documented field, unimplemented)
   and the linter checks that every `validation: flag` exercise has an entry in the sidecar.
3. **The sync** stops generating a code for those exercises and sets the authored flag instead,
   while `checkpoint` exercises keep today's behaviour. Codes must still never rotate.
4. **Only then** is the content conversion mechanical.

### 20.4 The conversion, mechanically

- Two documents, `shell101.md` and `shell102.md`, one `## ` heading per challenge in directory
  order, each with `<!-- ws: {type: exercise, id: <dir name>, points: N, validation: flag} -->`.
  The chain is implicit, which is what the parser already does — and the four joins that are not
  "the previous one" become explicit `requires:`.
- `hints:` become `<!-- ws: {type: hint} --><details>` blocks; the parser reads them today.
- The 38 images move to `img/` and are referenced relatively — the sync uploads them, and the
  convention forbids hotlinking (§3.8).
- `value:` per exercise, since the points are hand-tuned and a flat default would throw that
  away.
- `writeup.md` stays in the source repo: instructor material, never imported.

### 20.5 Order

- **E4a — DONE 2026-08-06.** `validation: flag` end to end. The parser reads `validation` per
  exercise (falling back to `platform.validation_default`), `load_flags()` reads a `flags.yaml`
  sidecar shaped like `quiz_answers.yaml`, and the linter refuses a flag exercise with no answer,
  an answer matching no exercise, and a mode that is specified but unimplemented. The sync mints
  no code for those exercises, sets the authored answer as the flag, and drops the "ask the
  instructor for a code" note that would otherwise be a lie. Comparison is case-insensitive
  unless the entry says `case_insensitive: false`, which a command or a path needs. Verified
  against a live instance on a fixture carrying both modes: exact answer correct, wrong case
  refused where case matters, right case correct, and the checkpoint exercise still solved by
  its generated code — which is the only one the instructor sheet lists.
- **E4b — DONE 2026-08-06.** `tools/import_shell1.py` converts the challenge directories into
  `content/shell_1`: 42 exercises across two documents, descriptions verbatim, 45 hints as
  `<details>` blocks, 27 images copied into `img/` and re-referenced relatively, points carried
  across, and the answers into `flags.yaml`. No `requires:` anywhere — the chain falls out of
  source order, which is what the upstream graph already was. The importer reads **`git
  ls-files`, not the disk**, so the five stale directories of §20.6 cannot come back; the first
  run imported 47 challenges and five broken ones before that was fixed. Verified on a live
  instance: a wrong answer is refused, the authored answer solves the step, an uppercase
  submission is accepted (case-insensitive by default), a later step stays 403 until its
  predecessor is solved, and **no instructor sheet is written at all** — nothing in this subject
  needs a code.
- **E4c — DONE 2026-08-06.** `content/workshops/discover-linux` composes Shell RPG (starter)
  with Shell 1 (advanced): play the terminal, then use it for real. Both declare
  `runtime.id: v86` — one dist, built from the shell-rpg product because that repo is v86-runner
  plus a welcome screen — and `runtime.params` says which machine to boot. The page hands a
  document *its own subject's* parameters, which is the last piece of D3: Shell RPG's pages
  offer the RPG bundle, Shell 1's offer `shell-1-256M.v86b`, from the same frame and the same
  dist.

  `scripts/workshop_check.py` was generalized while proving it: it names no subject any more,
  reading the expected order from the instance instead, and the same run passes on both
  `discover-linux` and `tic80-double`.
- **Deferred** — dynamic HMAC flags and custom validators, until a session actually needs
  per-participant answers. The fork retires when E4b lands, not when this does.

### 20.6 The five "missing flags" do not exist (2026-08-06)

Worth recording, because the mistake is easy to repeat. The first reading of the challenge repo
found 47 challenge directories and five without a flag — `c05_mkdir`, `d01_cp`, `e02_micro`,
`e04_archivage`, `livrable_1` — and filed it as a content question for the author.

It was not. Those five are **untracked leftovers in the local clone**: `git ls-files` does not
list them, and each is superseded by a numbered directory from the restructure in `f410165`
(`c05_mkdir` → `011_mkdir`, `e02_micro` → `016_nano` — the editor changed from micro to nano —
`e04_archivage` → `018_archivage`, and so on). They were deleted in the repo and left behind on
disk. Counting `ls` instead of `git ls-files` invented a content problem out of a dirty
checkout.

The tracked repo is exactly consistent: **42 challenges, 42 flags, 42 writeups.** Nothing is
missing and nothing is blocked.

Two more things the same look turned up:

- **The Notion solutions page duplicates the repo's writeups, partially.**
  [Solutions Shell-1 CTF](https://epitech-academy.notion.site/Solutions-Shell-1-CTF-38021bfd6dd7804ba0cbdc7d65d2f45f)
  carries 28 writeups (all of Shell 101, the first 9 of Shell 102) against the repo's 42. The
  repo is the complete set; the page is a second, partial copy of solutions — worth knowing
  before anyone treats it as the source of truth.
- **The Shell RPG solutions page is a walkthrough, not flags.**
  [Solutions Shell-RPG](https://epitech-academy.notion.site/Solutions-Shell-RPG-38021bfd6dd78058b3a1fd995f7efce3)
  walks the zones (`cd village`, `talk Kevin.npc`, `mkdir a b c`, the rewards) and contains **no
  flag at all**, which independently confirms §19.6: shell-rpg has no flag-based progression, and
  the thin subject is the right shape. It is good instructor material to point at, though.

## 21. Porting MiniASM / WDR+E (2026-08-06)

`kevin-cazal/miniasm` — a browser VM and IDE for the WDR paper computer's instruction set,
deployed at `lab.epitech.academy/asm/`. Read before proposing anything.

### 21.1 What it is

| | |
|---|---|
| Shape | vanilla ES modules, **no bundler**: `index.html` + `js/*.js`, like `pacman-ghost-ai_runtime` |
| Externals | Monaco 0.45 (jsdelivr) and Blockly 9.3.3 (unpkg), both hotlinked from `index.html` |
| Exercises | **25** — 7 tutorials, 18 challenges, over three categories (arithmetic, comparisons, swaps) |
| Structure | `js/exercises.js`: per exercise `id`, `category`, `type`, `requires[]`, `available[]` opcodes, `unlocks`, and **`tests: [{inputs, expected}]`** |
| Text | `js/lang.js` / `js/lang-fr.js` under `exercises[id]`: `name`, `title`, `goal`, `description`, `hints[]`, `starterCode` — **already French, already per exercise** |
| Progress | `localStorage['miniasm-progress']` = `{completed: [ids]}`, written by `markCompleted()` when the tests pass; editor source per exercise under its own key |

Two things make this different from every runtime ported so far.

**It grades itself.** Each exercise carries input/expected pairs, and the app runs them. This is
the first runtime that genuinely knows whether a step is done — which is exactly what the
advisory `result` message was specified for (§14.6 rule 0: it may light up the submit control,
it may never solve the step).

**It already has a progression, and it is a DAG.** `requires[]` per exercise, plus opcodes
*earned* by finishing exercises (`unlocks: 'ADD'`). The platform's own gating would sit on top of
a gating the app already performs.

### 21.2 What the port needs

- **Runtime.** A `static` case in `tools/build_runtime.sh`, the pacman shape. The two CDN
  dependencies are the only wrinkle: they work fine same-origin under CTFd (no COEP, §18.2), but
  a classroom with no internet loses the editor. Vendoring them is the same trick
  `setup-monaco.sh` already does for pacman.
- **Adapter.** `storageKeys` for §16 persistence (`miniasm-progress` and the per-exercise source
  keys), `focus`, and — new — a **watcher on `miniasm-progress`** that emits `result` when an id
  appears in `completed`. The host and the frame share one origin, so this needs *no change to
  miniasm*, the same way §16 reads tic80's cart.
- **Content.** `lang-fr.js` holds a title, a goal, a description and hints per exercise: an
  importer of the `import_shell1.py` shape can produce a subject mechanically, categories
  becoming documents and `requires[]` becoming `requires:` (the convention already has it, and
  here it is a real DAG rather than a chain).

### 21.3 The one open decision: what does a participant submit?

The app knows the answer; CTFd needs something submittable, and a runtime may never solve a step
itself. Three options, and this is the author's call:

| | How it works | Cost |
|---|---|---|
| **Advisory + checkpoint code** | the pane says "tests pass", the instructor gives the code | works today, unchanged; useless for a self-serve session |
| **Advisory + acknowledgement** | the pane says "tests pass", the participant confirms | honest for self-serve, and the app *already* gates the next exercise, so lying only cheats the liar |
| **App reveals a token** | on success the app shows a per-exercise string, submitted as a flag | real proof, but needs a change in miniasm and a `flags.yaml` |

**Resolved with the user 2026-08-06: the app reveals a token**, and the app may be modified for
it — in a **new repo**, leaving `kevin-cazal/miniasm` untouched.

`kevin-cazal/miniasm_runtime` (private, upstream history preserved) adds one thing: on a passing
run it shows `asm{first 12 hex of HMAC-SHA256(secret, "miniasm:<id>")}`, where the secret comes
from `window.MiniASMTokenSecret`. With no secret it reveals nothing and behaves exactly as
upstream, so the app still runs standalone. 220 upstream tests pass; four new ones pin the
derivation, which is a contract with the platform's importer.

**What it is worth, stated plainly.** The secret is per session, so tokens rotate between cohorts
and last year's answers are worthless. But everything runs in the browser: a participant who
reads the source can compute a token without solving anything. It is a deterrent and a record,
not an exam — the same limit that makes `result` advisory in the first place (§14.6). If scoring
ever has to survive an adversary, that needs a server-side check, which is the deferred runner.

### 21.4 Slices

- **F1 — DONE 2026-08-06.** `tools/build_runtime.sh miniasm` stages a 220 KB dist from the port
  (static, the pacman shape), and `adapters/miniasm.js` hands the app the session secret, reports
  its storage keys for §16, and **watches `localStorage['miniasm-progress']`** — which the app
  writes when tests pass — to emit `result`. Same origin, so the watching needs no change in the
  app either. This is the first runtime to use the advisory path at all, and it uses it as
  specified: the host highlights, the participant submits.
- **F2 — DONE 2026-08-06.** `tools/import_miniasm.py` reads the app's own modules **through
  node** rather than parsing JavaScript, selects French, and writes `content/miniasm`: 25
  exercises over three documents, the app's `requires[]` kept as `requires:` so the two gatings
  agree, points following tutorial/challenge, and each marker carrying `token_id`. The port now
  shows only the exercise title (the user's call), so the statement lives in one place.

  `validation: token` is implemented end to end: the sync mints a per-instance secret once
  (`workshop_token_secret`, never rotated — a participant may already hold a token), derives every
  flag from it, and hands the secret to the frame as a runtime param. `TOKEN_SCHEMES` in
  `sync_subject.py` mirrors `js/token.js`; both sides have tests, and the two agree on
  `asm{a87725cdd409}` for the same input. Verified in a browser against a live instance: the
  secret reaches the app, Monaco loads from `vendor/` with no CDN and no failed requests, and the
  token the app derives for exercise 0 is refused when wrong and **accepted when right**.

  Two bugs found on the way, both in the port: hint markup was removed while the code still
  drove it, and `availableLanguages: {'*': 'en'}` made Monaco fetch an NLS bundle it does not
  ship — a 404 per load, which is exactly what vendoring was meant to prevent.

- **F2b (was part of F2)** — the session secret. The secret belongs to the *instance*, not the repo: the sync should mint one on
  first import, keep it (a rotation would invalidate a token a participant already copied), store
  it as a CTFd config, compute every exercise's flag from it, and pass it to the frame as a
  runtime param — the same shape as instructor codes, which are also generated once and never
  rotated.
- **F3** — a workshop manifest if it composes with anything; on its own it deploys as a
  one-subject workshop.

### 21.5 Making it fit the pane (2026-08-06)

A screenshot from the instance showed what the piece-by-piece checks could not: embedded, MiniASM
did not fit. The fixed 50/50 split squeezed the register and memory tables until **the page itself
scrolled sideways**, the app's language picker sat there in English beside French instructions,
and a `(DEBUG) Jump to exercise` button was on show.

Fixed in the port. The first pass used plain CSS; on the author's call the layout then moved to
**dockview** — the same library `tic80-web-editor` uses, so a participant meets one set of manners
across the platform's editors: drag a divider, drag a tab, double click to maximise. The panels
are the app's existing DOM moved into panes, not rebuilt, so `ui.js` needed nothing beyond being
told when its box changed size (Monaco and Blockly both measure once). The layout is saved per
browser under `miniasm-layout`, which §16 already persists because the adapter reports every
`miniasm*` key.

Default: the vertical split the author asked for — code on the left, the machine beside it, the
exercise beneath the machine, measured at 412/412 in a pane of 825. `initialWidth` on `addPanel`
does not survive the split that creates the group, so the sizes are set afterwards through
`panel.api.setSize` — found by measuring the rendered panes rather than trusting the option.

The rest, in its own stack — no new library for these, because the point of porting a working app
is not to rewrite its UI:

- **Below 1100px the two panels stack** rather than splitting, and each table scrolls inside its
  own block. No horizontal overflow at pane width.
- **`window.MiniASMEmbed`**: `enable()` hides what the platform owns (language picker, exercise
  list, dev jump) and sets the language; `selectExercise()` opens an exercise. Standalone, none
  of it runs.
- **The pane follows the step.** The sync writes a challenge id → runtime exercise id map into the
  runtime params — only it knows both — and the adapter calls `selectExercise` on `init` and on
  every `step`. Opening "Copieur" in CTFd loads *Tutoriel : Copieur* in the pane.

One thing that needed the app's own idiom rather than a clever fix: exercise text resolves **once,
at load**, against the language current then, so setting French afterwards left every statement in
English. The app's own selector reloads after switching, so `enable()` does the same — and only
when the language differs, which is what stops it looping, since the adapter re-runs on the
reloaded frame.

---

## 22. First production deploy — five instances over HTTPS (2026-08-18)

The first deployment is a **demonstration that the platform is generic**, not a workshop session:
five instances, one per subject, on the user's own server. That framing sets the priorities —
breadth over depth, so §11's instructor review queue and the full `provision(repo_url, ref)` of
§10 stay out of scope, and what gets built is the layer Phase 0 deliberately skipped
(`docker-compose.yml:4`, "No nginx yet").

| Instance | Subject | What it demonstrates |
|---|---|---|
| pypong | `content/pypong` | the baseline: one subject, TIC-80 beside the instructions |
| pacman | `content/pacman` | a subject bringing its own runtime |
| santa | `content/santa_shooter` | the real workshop: four parts, bonuses, a free-choice chapter |
| discover-linux | `content/workshops/discover-linux` | multi-subject composition, starter gating, v86 |
| miniasm | `content/miniasm` | a self-grading runtime: `validation: token`, prerequisite DAG |

### 22.1 Decisions

- **One subdomain per instance, CTFd at `/`.** No `APPLICATION_ROOT`, no path rewriting, nothing
  in the plugin to make relative. The names come from `ealab.duckdns.org`, which the user already
  points at `<server-ip>`, not from `lab.epitech.academy`, where they have no subdomain rights.
- **That domain resolves as a wildcard**, verified 2026-08-18: every sub-subdomain answers,
  including names nobody configured. So there are no DNS records to add — but a request for any
  unclaimed name still arrives, and nginx would hand it to whichever vhost loaded first, making
  one instance the accidental answer for the whole namespace. `deploy/nginx/default-server.conf`
  is the catch-all that refuses those: `return 444` on port 80, `ssl_reject_handshake` on 443,
  rather than presenting some other instance's certificate.
- **Production publishes on 908x, development on 808x.** The two ranges are deliberately disjoint.
  Both bind to loopback, so a production stack started on a machine that already runs the dev
  instances would otherwise be proxied to whichever got the port first — which is exactly what
  happened while testing the vhosts, and it looks like a working deploy until you read the page.
- **nginx on the host, one vhost per instance, generated.** Templates in `deploy/nginx/`, rendered
  by `tools/provision.py` from `deploy/instances.yaml`. Certificates come from
  `certbot certonly --webroot`, never `--nginx`: certbot editing a generated file and the
  generator overwriting certbot's edits is a loop with no stable end.
- **Instances publish to `127.0.0.1` only** (`WS_BIND`, defaulting to loopback). A published port
  on a public host is a plain-HTTP way past the TLS vhost, and plain HTTP is not a weaker version
  of this application, it is a broken one — see §22.2.
- **User mode, scoreboard kept, one shared registration code.** The registration code is the only
  thing standing between an instance on the open internet and strangers filling the database, so
  `provision.py setup` applies it as a step of its own rather than trusting the wizard.
- **Per-instance database and Redis, not shared.** Five stacks cost about 1.2 GB of RAM, which the
  server has; sharing would save containers and buy a single point of failure across all five, in
  a deploy whose entire purpose is to look like five independent deployments.
- **No `docker-compose.prod.yml`.** Production and development differ only in values, so the
  existing file is parameterized instead. A Compose overlay could not have done the main job
  anyway: overlaid `ports` entries are appended, not replaced, so the `0.0.0.0` publish would have
  survived alongside the loopback one.

### 22.2 HTTPS is a functional requirement, and this is now measured

MiniASM derives its completion tokens with `window.crypto.subtle`, and v86 registers a service
worker; neither exists outside a secure browsing context. Development never noticed because
`localhost` *is* a secure context. On a public plain-HTTP hostname, every `validation: token` step
becomes unsolvable — which would read as a content bug, not a transport one.

`scripts/secure_context_check.js` pins this down in a real browser: same dist, same hostname, once
over https and once over http. Over https the token derives to exactly the flag the sync computed
server-side; over http `crypto.subtle` is `undefined` and `tokenFor` returns `null`. The check is
part of the deploy, not an afterthought.

### 22.3 What was fixed to get here

Found by auditing the code against a public deployment rather than a laptop:

- **`SECRET_KEY` was never persisted.** CTFd generates one into `/opt/CTFd/.ctfd_secret_key`
  (`CTFd/CTFd/config.py:67`) — the image layer, not a volume. It survives `docker restart` and not
  a recreate, so any compose edit would have logged out a room mid-session. Now injected per
  instance from `deploy/secrets.yaml`.
- **`REVERSE_PROXY` was unset**, so `ProxyFix` never installed and every participant shared the
  proxy's IP for rate-limiting purposes.
- **The workspace endpoint parsed before it measured.** `workspace.py` checked the 512 KB cap
  after `request.get_json()` had already materialized the body, and Flask sets no
  `MAX_CONTENT_LENGTH`, so one authenticated POST could exhaust a `WORKERS=1` container. It now
  reads the body bounded off the stream, which also covers a client that understates its
  `Content-Length`, and carries a per-user rate limit.
- **Two endpoints were missing the guards their pages have.** `graph.py` and `page.py`'s
  `step_body` had only `@authed_only`, while `/workshop` has `@during_ctf_time_only` and
  `@check_challenge_visibility`. The DAG — every challenge name and edge — was readable before a
  CTF opened and with challenge visibility set to admins only.
- **`build_runtime.sh` could not resolve its own pins on a fresh machine.** Every subject pins its
  runtime by short commit sha, and git accepts a sha in neither `clone --branch` nor
  `fetch <ref>`. It worked only where a checkout was already cached — i.e. never on the server.
  Pinned builds now clone with history; unpinned ones keep the shallow path.
- **The mirror published an open 8 GB cache on `0.0.0.0`.** Loopback by default now. For this
  deploy it stays off entirely: the v86 bundle's default source is already an HTTPS CDN, and an
  HTTPS page cannot fetch the mirror's `http://host:8090` URL anyway — mixed content.

### 22.4 The tool

`tools/provision.py` is the narrow, manual half of §10: no repo URL, no ref, just the content
already vendored under `content/`. `render` → `up` → `setup` → `runtimes` → `sync`, each safe to
re-run and each able to take instance names. What it buys is that five instances stop being five
hand-run wizards and five hand-edited vhosts — the shapes that drift apart and cannot be redone
identically. Secrets are minted once into `deploy/secrets.yaml` and read back forever after,
because rotating a session key or a database password mid-deploy is how an instance breaks.

Titles come from the content (`project.name`, `workshop.name`) rather than being restated in the
manifest, so there is no second copy of a name to drift.

The runbook is `docs/DEPLOY.md`.

### 22.5 It shipped — 2026-08-19

The five instances are live over HTTPS on `*.ealab.duckdns.org`, running from `/srv/workshop` on
`<server-ip>`. 147 challenges in total: pypong 15, pacman 19, santa 36, discover-linux 48,
miniasm 29. The runbook survived contact with the server; three things it did not anticipate are
now folded back into it.

**The box was not empty.** Its nginx already served the bare `ealab.duckdns.org` — legacy static
apps and redirects to `*.epiboost.fr` — and that vhost held the `default_server` claim. Nothing
collided, because everything we add lives on sub-subdomains, so the fix was to take the claim
away from the stock welcome block rather than to disable the file. The legacy routes still work.
An earlier read of the server had suggested no named vhost was configured at all; it was wrong,
and the cost of believing it would have been reloading nginx over someone's working site.

**Nothing was renewing the certificates.** The server's own `ealab.duckdns.org` certificate had
been expired for seven months. certbot was installed under `/opt`, which ships no timer, and no
cron entry existed either — so `certbot renew --dry-run` passing meant only that renewal *would*
work if anything ever invoked it. A `certbot-renew.timer` now does, twice daily, with the nginx
reload hook attached. The old certificate was renewed in passing and its renewal switched from
the nginx authenticator to the same webroot the five use.

**The premise held in production.** Over HTTPS on the real hostname, MiniASM's exercise 7 derives
`asm{66a9c3749b30}` in a real browser, and that string is one of the 25 flags the sync wrote into
the instance. This is the check worth keeping: it is the one that fails silently — no error, no
broken pane, just a token field that never fills — if the certificate is ever out of the path.

Two operational facts worth carrying: the CTFd image builds once and the remaining four stacks
come up in seconds off the layer cache, and `certbot renew` run by hand sleeps up to eight
minutes first unless given `--no-random-sleep-on-renew`, which is indistinguishable from a hang.

### 22.6 The backup rehearsal — 2026-08-19

Done before anyone real touched the instances, which is the only time it is worth anything. Two
things it caught.

**The documented dump command could not fail visibly.** `mysqldump ... | gzip > file` exits 0 when
mysqldump dies, because gzip succeeded on the empty stream it was handed, and the result is a
20-byte archive that `gzip -t` calls valid. A nightly loop would have written five of those and
reported success. `set -o pipefail` turns it into exit 2; the runbook now leads with that line
rather than mentioning it.

**A restored database is invisible until Redis is flushed.** CTFd reads config through the cache,
so restoring into a fresh instance leaves it redirecting everything to `/setup` while the `config`
table says `setup = 1` — a symptom that points at the restore having failed when it did not.
Proven directly rather than inferred: changing `ctf_name` with `mysql -e` changed nothing the
browser saw until `FLUSHALL`, after which it took effect with no restart. The flush alone is
sufficient, and the restart people try first is what makes this look intermittent.

What passed: a re-dump of the restored database was byte-identical to the original, all 27 uploads
compared equal both from the live tree and out of the tar, and a throwaway sixth stack built from
the backup alone accepted the admin password from `deploy/secrets.yaml` and served all 48
challenges plus an uploaded image. `--single-transaction` produces a byte-identical dump on an idle
instance, so it is now unconditional.

Backups write to `/srv/backups`, outside the repo: a dump carries the whole config table, which
means the registration code, the token secret and every password hash.

The procedure is now `tools/backup.sh` rather than a loop in the runbook, driven nightly by
`ctfd-backup.timer`. Writing it as a script is what made the failure handling possible at all: a
dump goes to a `.part` file and is renamed only once it has both exited cleanly and ended with
mysqldump's completion trailer, so a file that exists is whole, and a run with any failure in it
exits non-zero and shows up as a failed unit. Rotation keeps the *N most recent* copies rather
than deleting by age — an age rule throws away the last good backup on exactly the day a fortnight
of quiet failures makes it the only one left. Verified on the server: normal run, rotation from 21
copies down to 14, a stopped container, and a running container whose dump is rejected — the last
one being the case that used to produce a valid empty archive and a success message.

Still missing: nothing tells anyone when a run fails. systemd marks the unit failed and the
journal has the reason, but that is a pull, not a push.


## 23. The answer sheet, and the role tier CTFd does not have (2026-08-24)

The instructor standing in the room cannot see the answers. That is the whole problem, and it is
logistical rather than technical: the answers exist, in three places, none of them reachable from
where they are needed.

| Mode | Where the answer lives | Same on every deployment? |
|---|---|---|
| `flag` | `Flags.content`, authored in `flags.yaml` | **yes** |
| `checkpoint` | `Flags.content`, `secrets.token_hex(3)` minted at sync | no, per instance |
| `token` | `Flags.content`, HMAC of the instance's `workshop_token_secret` | no, per instance |
| quiz | `QuizChallengeModel.quiz_answers` (JSON column) | yes |
| `ack` / `info` / `rating` | nothing — no answer exists | n/a |

So "are the flags fixed or per-deployment" has no single answer, and **the two that vary do so on
purpose**: `tools/sync_subject.py:250` mints the token secret once per instance so a token copied
at last year's session is worthless at this one, and checkpoint codes are read back on re-sync for
the same reason — rotating them would invalidate work that was genuinely done. Making them fixed
across deployments was considered and rejected: it would mean one leaked sheet unlocks every future
session, which matters more now that the subject repos are public (§ public repo split). The
authored `flag` answers already are fixed, because they are the exercise.

The view sidesteps the question entirely by reading the **live instance's database**. It shows what
*this* instance will accept, whichever mode produced it.

### 23.1 Why CTFd cannot help here

CTFd's admin panel has no all-challenges answer listing. Flags appear one challenge at a time on
the edit form (`CTFd/admin/challenges.py:49`) and quiz answers appear nowhere at all, because they
are a plugin column rather than a `Flags` row. Until now the checkpoint sheet existed only as
`instructor_codes.<subject>.yaml` on the maintainer's laptop.

### 23.2 Roles: admin > instructor > attendee does not exist, and cannot without a core edit

`Users.type` is a two-value polymorphic column — `user` and `admin`, nothing else
(`models/__init__.py:434`, `Admins` at `:616`). `is_admin()` is a literal `user.type == "admin"`
(`utils/user/__init__.py:203`), the admin user form hardcodes exactly two choices
(`forms/users.py:186`), and every `/admin` route is `@admins_only`. Brackets are scoreboard
divisions and carry no permission meaning. There is no group system to extend.

A third tier therefore has to live **entirely in the plugin**: `Users.type` stays `user`, a
plugin-side role marks the account, and the plugin ships its own `instructors_only` decorator
guarding its own routes. `/admin` stays admin-only and CTFd core stays pristine. Two consequences
to design around when that lands, neither of them a bug:

- an instructor account is a normal user, so it appears on the scoreboard unless `hidden=True`;
- locked challenges are filtered for non-admins (`api/v1/challenges.py:196`), so an instructor's
  view of the whole subject has to come from the plugin's own pages, not the challenge list.

**Decision at the time: not yet.** The role was to ship with instructor-led mode (§11), because a
login tier is only worth its cost once there is a console behind it. It shipped on its own instead,
as the supervisor tier of §32, exactly in the shape this section describes: `Users.type` stays
`user`, `hidden=True`, a plugin table names the account, and the plugin's own decorator guards the
plugin's own pages. The decorator swap on the answer sheet was the one-line change predicted here.

### 23.3 What was built

`plugins/workshop/answers.py` + `templates/workshop_answers.html`, modelled on the feedback report
(§17) down to the admin menu bar entry. Two routes, `/admin/workshop/answers` and `.csv`.

Two tables on one page, because they are used together — you look up where somebody is stuck, then
you look up the answer to that step:

- **The answers**, grouped by part in board order: step, kind, answer, points, solve count. Answers
  can be blurred with one button, for when the screen is projected.
- **Who is where**, *least progress first* — the table exists to find whoever needs a hand. Per
  participant: a progress bar over the counted steps, the first unlocked step they have not solved
  ("stuck on"), and their last solve. Built from one pass over `Solves` rather than a query per
  user. Admins and hidden accounts are excluded, since an instructor account is otherwise
  indistinguishable from a participant.

### 23.4 The mode had to become data

Labelling a row honestly turned out to need a sync change. `checkpoint` and `flag` are both a single
static `Flags` row, and telling them apart by the shape of the stored string is a guess. So the sync
now records `{challenge_id: mode}` into a `workshop_validation` config key — merged, not
overwritten, so a multi-subject workshop accumulates one map across its syncs (verified on
discover-linux: 1 checkpoint from shell_rpg + 42 flags from shell-1 = 43 entries).

An instance synced before that key existed still renders, by inference: token steps are named
exactly in the runtime config, a quiz carries its kind on the row, and only checkpoint-vs-flag falls
back to the six-hex-characters heuristic. Those rows are **marked as inferred** on the page rather
than presented as fact, with a note saying a re-sync replaces the guess. The five production
instances need a re-sync to get authoritative labels; they are correct either way.

### 23.5 Covered by the suite

Ten checks in `scripts/phase2_validate.py` (145 total, up from 135): neither route is readable by a
participant, a live checkpoint code appears under the label that says whose it is, a freshly synced
instance infers nothing, the sync wrote the map the page reads, the quiz answer the API still
refuses to hand out is on the page, the participant is in the progress table and the admin is not,
and the CSV carries the same rows.

**A quizset shows its questions one by one (2026-09-21).** `_quiz_answer` had a branch for every
quiz kind except `quizset` — the one the subjects actually use — so every such row read "nothing to
answer", which is the opposite of this page's whole purpose. A quizset is several questions in one
step, each graded by passing its own dict to the same per-kind grader (`quiz.py:_grade_quizset`),
so the renderer takes the kind as an argument and the rows reuse it. Each question is numbered the
way the "look again at question 2" message numbers them, and carries what its letters *say*, read
from `quiz_spec.items`: "B" alone would still send an instructor to the subject to find out what B
was, which is the lookup this page exists to spare them. Those labels blur with the answers under
"Hide answers" — only the correct options are listed, so leaving them readable on a projected
screen would give the answer away just as plainly. The CSV keeps one cell per step
(`1. A, B, D · 2. B`). A step holding a single question is not numbered.

Not covered by `phase2_validate.py`: `content/pypong` has no quizset to assert against. Verified
instead against a live instance carrying four of them, page and CSV.

One thing the page deliberately does not repeat: `case_insensitive`, which
`tools/sync_subject.py:354` writes on every flag it creates. Stating the default on all forty-three
rows says nothing, so the note marks the exception instead — a flag added by hand that is
case-sensitive, or a freeform quiz whose content asked for it.


## 24. The part introduction was withheld with the step (2026-08-25)

> Since §72 (2026-11-29) nothing of a step is withheld, so the line this section drew between a
> statement and a part introduction no longer decides access. The split it introduced stays: it
> is where the introduction is *placed*.

Reported from the room: on the pypong workshop page the section `## Faire bouger le pad` — the
bullet list, the `padx` code block and the sentence after it — did not appear at all. The exercise
that follows it says *"s'inspirer du code précédent (`btn`, `padx`)"*, so the participant was being
pointed at something the page never showed them.

### 24.1 Where it went

Nowhere: the content was in the database the whole time. `tools/sync_subject.py:134` fences a
step's inherited prose in `<!-- ws:context -->` so the board keeps a self-sufficient statement while
the page lifts the prose out and prints it above the steps (§13). The page did the lifting inside
`_body()`, and `_steps()` builds a body only for a step the participant has unlocked:

```python
"body": _body(c, user) if (unlocked or is_solved) else None,
```

The lead is only ever attached to the **first** step of a part, and that step is locked for exactly
as long as the participant has not reached the part. So the whole introduction disappeared, and came
back the moment the step unlocked — which is why it survived every walkthrough that started by
solving things.

### 24.2 The rule it broke

The module already states the policy (`page.py:23`): a locked step hides its **statement**, its
hints and its quiz, and still shows its **title**, because "the workshop syllabus is not a secret".
A part introduction is syllabus, not statement. Tying it to `body` put it on the wrong side of a
line the file had already drawn.

The fix is to compute it separately — `_lead(challenge)`, called for every step regardless of state
— and have `_part_lead()` read it from the step rather than from a body that may not exist. Locked
statements are unaffected.

### 24.3 Audited across every subject, not just the one reported

`scripts/content_visibility_check.py` registers a participant who has solved nothing (the worst
case: nearly everything locked) and checks, per subject, that every authored prose block is on a
page, that every step statement reached CTFd, and that both appear in the order they were written.
All six subject directories pass — pypong, pacman, santa_shooter, shell_rpg, shell_1, miniasm.

Two traps it had to grow, both of which first showed up as false alarms:

- **Bulleted prose.** Most workshop prose is written as `- ` bullets, which render as `<li>`. A
  probe that keeps the marker matches the markdown and never the page, so every bulleted block
  reads as missing.
- **Repeated names.** `starter1.md` has three steps called "Sprite" and two called "Input"
  (CLAUDE.md), and "Collision" is both a part heading and a step title. Keying challenges by name
  drops all but the last of each; checking order by searching for titles finds the first "Sprite"
  three times. The catalogue is keyed by id and the order check reads the `step-<id>` anchors.

Four checks in `scripts/phase2_validate.py` pin the behaviour: a participant with no solves gets the
introduction and the prose the next exercise refers to, while the step it introduces still hands out
no statement.

### 24.4 And then made foldable (2026-08-25)

Asked next: why is the prose not collapsible, when every step is? Because it is not a step — the
accordion earns its keep on steps because there are many siblings in sequence and most are done or
locked, and folding is what keeps the current task findable. A part introduction is one per part
and always relevant.

The sizes argued back. There are only nine prose leads across all six subjects, median 205
characters, but three carry a code block and run 24 to 28 lines — `pacman/a2-etat-patrol` (1851
chars), `pypong/pad-direction` (750, the one reported) and `santa_shooter/refactor-joueur` (719).
Those push the first step below the fold.

So: `<details open>`. Foldable, never folded on arrival — §13's "do not make people click to read"
is intact, and a click to reach the code an exercise says to reuse is the bug in §24 reintroduced
by hand. Shutting one sticks, in `localStorage` keyed by page and part name, so it does not spring
open again on the next visit; storage is wrapped in try/catch, since a private window refuses it
and the fold must still work for that session.

Uniform rather than thresholded: every lead folds, including the six-character one. A rule of
"there is a fold control when the text is long enough" is one more thing for a 15-year-old to
work out, and the constant would have no principled value.

---

## 25. Two usages, one platform: instructor-led and self-serve (2026-08-25)

The platform has always claimed two usages — a room with an instructor, and somebody working alone
at home. The word *mode* appears in three places already: `platform.mode_default` in every
`subject.yaml`, §10 and §11 of this plan, and the `ws:resume` region the parser has extracted since
the first commit. **Nothing downstream reads any of them.** There is no mode; there is a set of
places where one was expected.

### 25.1 The finding: self-serve does not work today

| Subject | Exercises | Validation |
|---|---|---|
| pypong | 9 | `checkpoint` |
| pacman | 16 | `checkpoint` |
| santa_shooter | 31 | `checkpoint` |
| shell_rpg | 1 | `checkpoint` |
| shell_1 | 42 | `flag` |
| miniasm | 25 | `token` |

57 of 124 exercises are validated by a code the instructor reads out (§3.3b). Nobody outside a room
can complete a single step of pypong, pacman or santa_shooter, and on discover-linux the one
`checkpoint` step of shell_rpg is the gate standing in front of all 42 of shell_1 — one code
withholds an entire subject. shell_1 (`flag`) and miniasm (`token`) already work unattended,
because their answers are self-graded by construction.

So four of the five production instances are instructor-only, whatever their URL suggests. That is
the problem; the rest of this section is what falls out of fixing it.

### 25.2 What the mode governs — and what it must not

| Surface | instructor_led | self_serve |
|---|---|---|
| a `checkpoint` step | the code, read out in the room | one button, self-validated |
| the validation note under a step | "ask the instructor for the code" | must not say that |
| registration | a shared code off a slide | open, no code |
| instructor console (§11 queue, §23.2 role) | eventually, yes | nothing to review |

Unchanged by the mode, deliberately: the prerequisite DAG, points, `optional`/`free` semantics,
`flag` and `token` answers, the runtimes, workspace persistence, hints and their costs, the rating
step, the answer sheet. Naming that list is what keeps this one switch instead of two products.

### 25.3 The mode is instance-wide data, flippable at runtime

A CTFd config key **`workshop_mode`** ∈ `{instructor_led, self_serve}`, read at render and at
submit time, never baked into content. Written at provisioning from `deploy/instances.yaml` and
flippable afterwards from `/admin/workshop/settings`, beside Feedback and Answers.

- **Default `instructor_led`. Resolved with the user 2026-08-25.** The workshop is an instructor-led
  thing by nature; an instance that self-validates is a deliberate act, so it is the one that has to
  be asked for. Precedence: `instances.yaml` `mode:` > the subject's `platform.mode_default` >
  `instructor_led`.
- **One instance, one mode. Resolved with the user 2026-08-25.** Not per subject and not per part:
  §10 already puts one instance behind one session, and the mode describes the room, not the
  content. A second mode costs a second instance, which is what §25.9 buys.
- **Flippable rather than sync-baked**, because the operation that actually matters is the one
  *after* a session: the instance stays up and becomes self-serve for whoever finishes at home. As a
  config key that is a toggle and nothing is invalidated — the DAG, the solves and the codes all
  stay where they are. As a sync-time bake it would be a re-import.

### 25.4 What a `checkpoint` step does in each mode

The step keeps its code either way; the mode decides whether the code is *required*.

- **instructor_led** — a text field, compared to the instance's code. Today's behaviour, untouched.
- **self_serve** — a single button, the `ack` control that already exists for the intro step.

§21.3 settled the honesty question for miniasm's advisory case and it applies unchanged: the DAG
still gates what comes next, so lying only cheats the liar. The code stays in the database while
self-serve — never rendered, never sent to the client — which is what makes a flip back to
instructor-led possible. Revealing it instead would make the switch one-way.

### 25.5 Mechanically: a new quiz kind, and a migration

**Resolved with the user 2026-08-25: option A, change the challenge type.**

A checkpoint step is a `standard` challenge whose answer is a `Flags` row (`4b279a` and friends,
minted per instance by the sync). `Challenges.type` decides which class handles a submission, and
CTFd's standard class knows nothing about workshop modes. So the step has to be handled by plugin
code — and the plugin already has exactly the right class. `quiz` (§12) is plugin-owned, keeps its
answers in `quiz_answers`, a JSON column excluded from `read()`, and rides the standard
`/challenges/attempt` endpoint, which is what keeps rate limiting, CTF-time, prerequisite checks,
`Submissions`/`Solves` rows and the plugin hooks CTFd's rather than ours.

So: **`quiz_type: "checkpoint"`**, one branch in `attempt()` — accept in self-serve, compare to the
stored code in instructor-led, case-insensitive as the flag was.

The cost is a migration on the four already-deployed subjects, and it is the reason the decision
needed taking rather than assuming:

1. `UPDATE challenges SET type='quiz'` on the step's row,
2. `INSERT INTO quiz_challenge_model (id, quiz_type, quiz_answers)` carrying the flag's content over,
3. drop the now-unused `Flags` row.

The challenge id does not move, and solves, points, progress and prerequisites all reference the
id — **so nobody loses work**. The sync does it, idempotently, as an explicit step. The lazy version
of "change a step's type" is delete-and-re-import, which would take every solve on the instance
with it; that is exactly what this must not be.

Rejected — **option B**, leave the rows `standard` and add a plugin route that writes the solve
directly when the button is pressed (the `_store_rating` precedent). No migration, but it reimplements
rate limiting, CTF-time, the prerequisite check and the attempt record, and every one it forgets is a
hole: solving a locked step, solving twice, solving after the end date. One migration written once
beats a second submit path maintained forever.

Two consequences worth writing down: `answers.py` reads a checkpoint answer from `quiz_answers`
rather than `Flags` after this, and §23.4's checkpoint-vs-flag *inference* fallback disappears — a
migrated row is self-describing.

### 25.6 The note stops being baked into the content

`sync_subject.py:50` appends *"validate the exercise with the code given by the instructor"* into the
stored description at import. A sentence in `Challenges.html` cannot follow a toggle, so today it
becomes a lie the moment the mode changes, and correcting it means a re-sync. It moves to the step
template, chosen per kind and per mode at render time. Same class of mistake as §23.4 ("the mode had
to become data") and §24 (content on the wrong side of a line). `TOKEN_NOTE` moves with it and
becomes English on the way — it is platform copy, and CLAUDE.md puts platform copy in English.

### 25.7 `ws:resume` becomes a summary, not a swap

**Resolved with the user 2026-08-25: option (a).** Convention §3.4 says instructor-led renders *only*
the resume region and self-serve renders the full prose. It was written before §13's single page and
before §24, and it is precisely the shape §24 just fixed: the participant in the room is the one most
likely to be pointed at a sentence the page is not showing them. pypong's own resume says *"s'inspirer
du code précédent (`btn`, `padx`)"*, and the code it means is in the prose the swap would hide.

What the content actually holds: pacman authored one for all 16 steps and they are a real
condensation (2.2 KB against 18.4 KB of statement); pypong wrote 2 for 9 steps, and those are
*longer* than the text they would replace; the other four subjects have none. A mode switch that
visibly changes one subject and a fifth of another is not worth a rule about hiding statements.

So the region is rendered in **both** modes, as a foldable box at the top of the step, `<details
open>` with the fold remembered — the treatment §24.4 settled for part introductions. The author's
bullets become a summary instead of a substitute, and 18 well-written resumes stop being parsed into
nothing. The box label is platform copy, so it is English ("In short") over French content.

### 25.8 Registration follows the mode

*Reversed by §62 (2026-11-10): a self-serve instance takes a registration code too, a private one,
and registration no longer follows the mode.*

**Resolved with the user 2026-08-25: self-serve needs no registration code.** A code exists to keep an
instance on the open internet from filling with strangers, which is the correct goal for a session and
the wrong one for a workshop meant to be found. So: `instructor_led` keeps `registration_code`;
`self_serve` sets registration public with no code, e-mail verification still off (there is no mail
server, §22.1). A self-serve instance holds a display name and a password hash, and nothing else worth
protecting.

### 25.9 A self-serve instance for every workshop — `self.<name>.ealab.duckdns.org`

**Resolved with the user 2026-08-25.** Ten instances, not five: one instance one mode, so this is what
a second mode costs. The five existing names keep their content, their codes and instructor-led mode;
`self.pypong`, `self.pacman`, `self.santa`, `self.discover-linux` and `self.miniasm` are the same
content in self-serve.

Checked before promising any of it (2026-08-25):

- **DNS** — the DuckDNS wildcard answers at any depth, not just one label: `self.pypong` and even
  `nope.deep.ealab.duckdns.org` resolve to the server. No records to add, and `default-server.conf`
  still refuses the names nobody configured.
- **Certificates** — one per name, HTTP-01 webroot, as in §22/DEPLOY.md §4. A wildcard certificate
  would not have covered a two-label-deep name anyway. Five more against Let's Encrypt's 50-per-week
  limit on `ealab.duckdns.org`.
- **Capacity** — 11 GB of RAM with 7.8 free and 22 GB of disk free; five stacks are ~1.2 GB. The
  runtime dists, including the v86 bundles, are served off disk by the host nginx from one shared
  path, so a second instance of discover-linux does not copy them.
- Ports 9085–9089, continuing the 908x range that keeps this deploy clear of the box's other tenants.

The answer sheet stays admin-only on both: in self-serve nobody needs the codes, but the mode can be
flipped back, so the sheet keeps listing them and the page says which mode the instance is in.

### 25.10 Slices

- **M1** — `workshop_mode` config, the admin toggle, `mode:` in the manifest, registration derived
  from it. No participant-visible change yet.
- **M2** — `quiz_type: checkpoint`, the sync migration, the note moved to render time. This is what
  makes self-serve real.
- **M3** — the resume box (§25.7).
- **M4** — the five self-serve instances (§25.9).
- Later, unchanged by this: the instructor role tier (§23.2) and the review queue (§11), both behind
  `mode == instructor_led`, and both still the next real work after this.

---

## 26. Syncing from the subject repo, from the admin panel (2026-08-26)

The workflow this is for, stated by the user: **clone a subject repo, edit the content, push to
GitHub, open the admin panel, press Sync.** No ssh, no `provision.py`, no second copy to keep in
step by hand.

That makes the **subject repo the single source of truth** for an instance's content, which is a
change of direction worth naming: until now the platform imported `content/<subject>` vendored in
this repo, and the subject repos were where the author worked. §26 inverts it — the vendored copy
stays for the CLI, the validation suite and offline provisioning, and the *instance* follows the
repo.

### 26.1 What makes it possible now

The public split of 2026-08-24 did it. All six subjects are public repos with a convention-2.0 root
(`subject.yaml` beside the markdown), so an instance can fetch one with no credentials at all.
Verified 2026-08-26: `api.github.com/repos/kevin-cazal/pypong_subject/tarball/main` → 6.8 KB,
unpacking to `pypong_subject-main/`. `content/upstreams.yaml` still points at the retired private
`*_new` repos and describes the world before that split; it is re-pointed as part of this.

Three facts about the container, all checked rather than assumed:

| | |
|---|---|
| worker class is **gevent** | a long job runs as a greenlet and does not starve the instance, and it may call the instance's own API |
| **no PyYAML, no gpg**, but `requests`, `tar` and `cryptography` are there | the missing pieces are vendored, not installed into the image |
| `PRESET_ADMIN_TOKEN` is in the environment of every production container | the job authenticates to itself with a token, no password handling |

### 26.2 The page

`/admin/workshop/sync`, admin-only, beside Answers and Workshop mode:

- **the source** — `workshop_source` config, `{repo, ref}`, written at provisioning from
  `deploy/instances.yaml` and editable here;
- **where it stands** — the commit last imported against the tip of the ref right now, so the page
  says whether pressing Sync will do anything;
- **Sync** — fetch, lint, import, record the commit. The log is **polled**, not streamed: nginx
  buffers SSE unless told otherwise, and polling has nothing to configure.
- **the summary** — `N created / M updated`, with `created` called out on an already-synced
  instance, because that is the signature of a renamed slug leaving a duplicate behind.

Order matters: **lint the fetched content before touching the instance.** A broken push must fail
on the page with the linter's message, not half-way through an import. (`sync()` calls `sys.exit`
on lint problems, which in-process would take the greenlet down with a `SystemExit` nobody
reports — so the page lints first and only then calls it.)

### 26.3 Answers stay in the repo, and the passphrase never leaves the browser

**Resolved with the user 2026-08-26.** Two subjects ship encrypted answers — `pypong_subject`
(`quiz_answers.yaml.gpg`) and `shell-1_subject` (`flags.yaml.gpg`).

The first idea was to let the instance supply answers it already holds, since every answer it ever
imported is in its own database. The user killed it, correctly: **edit an encrypted flag and push,
and that sync would keep the old answer and say nothing.** Two sources of truth, silently drifting.
So the repo wins, always, and the encrypted file has to be opened somewhere.

Not in the container. It has no `gpg`, and the obvious substitute does not work: PGPy 0.5.4 — the
only pure-Python OpenPGP implementation on PyPI — calls `cryptography.utils.register_interface`,
removed in cryptography 37, and the image ships 45. Vendoring an old cryptography beside it would
shadow a security library for the whole CTFd process, which is not a trade worth making for an
answers file.

**So the admin's browser decrypts it.** The job fetches the tree, notices an unopened `.gpg`, and
parks; the page hands the blob to `openpgp.js` (vendored as a dist, like a runtime), asks for the
passphrase, decrypts locally, and posts back the plaintext the importer needs. Verified 2026-08-26
against a file written by `tools/answers.sh`'s exact command
(`gpg --symmetric --cipher-algo AES256`): OpenPGP.js 6.2.2 decrypts it and rejects a wrong
passphrase with *"Modification detected"*. It needs WebCrypto, which needs a secure context —
already a hard requirement here for other reasons ([[https-is-required-by-two-runtimes]]).

This is stronger than what the user asked for. "Ask rather than store" was about not keeping the
passphrase on the instance; this way **the passphrase never reaches the server at all**, and the
`.gpg` files, `decrypt.sh`, `encrypt.sh` and `tools/answers.sh` are all untouched. What does reach
the server is the plaintext answers — which it is about to store in its own database anyway.

Without them the sync **refuses**: it never imports new content against old answers. The page
remembers *that* a source needs a passphrase (`needs_passphrase` on the last-sync record), not the
value, so the field is there the next time.

### 26.4 A workshop is a repo too, and a subject is a workshop of one

**Resolved with the user 2026-08-26: `kevin-cazal/discover-linux_subjects`**, a public wrapper
holding `shell-rpg_subject` and `shell-1_subject` as **submodules** with `workshop.yaml` at its
root. `git clone --recursive` then gives one working copy with both subjects in it, which is the
workflow this section exists to serve.

Two facts, verified 2026-08-26 on this repo's own tarball:

- a GitHub tarball **does not** carry submodule contents — `CTFd/` arrives as a single empty
  directory;
- the API **does** report the pin: `contents/CTFd` returns `type: submodule`, its `sha`, and its
  git URL.

So the platform follows the pins itself, without git: fetch the wrapper's tarball for
`workshop.yaml`, read each submodule's sha with one API call, fetch each subject's tarball at that
sha. Reproducible, and no git binary in the container.

`workshop.yaml` gains a per-subject `ref:` that overrides the pin — `ref: main` while a subject is
being actively edited (one push, always the tip), the submodule pin when the workshop is frozen
for a session. The footgun is worth stating in the wrapper's README: after editing a subject and
pushing it, the wrapper still points at the old commit until the submodule bump is pushed too.

The shape this buys: **`workshop_source` is one thing.** The plugin tells a subject from a
workshop by what it finds at the root of the fetched tree — `subject.yaml` or `workshop.yaml` —
so a single-subject instance is a workshop of one and there is no second code path and no second
slice. The existing `path:` entries keep working for the CLI; the fetcher materializes a workshop
into the tree layout `sync_workshop.py` already expects, so that tool does not change.

### 26.5 What the container gets, and what it deliberately does not

Two read-only additions: `./tools` mounted at `/opt/workshop/tools`, and the vendored
dependencies the image lacks — PyYAML for the parser, `openpgp.js` for the page — built at deploy
time by `tools/build_vendor.sh` and gitignored, exactly like `plugins/workshop/runtimes/`.

Not given, on purpose: **git, and any write access to a checkout.** The instance is a read-only
consumer of GitHub and of this repo. That is what keeps the design boring, and it is why the
button cannot "pull and import" anything but what a tarball hands it.

Also unchanged: the instance mints its checkpoint codes as before and the sync reads them back
from the instance itself (§25.5), so a page-sync rotates nothing. `--codes` points at a temp file
that is thrown away; the sheet that matters is `/admin/workshop/answers`.

### 26.6 Consequences to accept

- **The vendored `content/` stops being what an instance imports.** After a page-sync the live
  instance is ahead of this repo. The page records the commit it imported, which is how that is
  visible; `content/upstreams.yaml` is re-pointed at the `*_subject` repos so
  `check_content_sync.py` keeps saying so too.
- **Two instances per subject** since §25.9, so a content fix is two clicks — Sync on `santa`, Sync
  on `self.santa`. The page syncs the instance it is served from and nothing else.
- **Unauthenticated GitHub is 60 requests an hour per IP.** A sync costs 2 (subject) to 5
  (workshop with two submodules), so this only matters if something loops; a `github_token` config
  key is the fix if it ever does, not now.
- **A hand-edited answer on the instance is overwritten** by the next sync, which is the point of
  a single source of truth.

### 26.7 Slices

- **N1** — vendor + mounts + `workshop_source` at provisioning.
- **N2** — the fetcher (ref → sha → tarball, submodule pins, sidecar decryption) and the page.
- **N3** — the wrapper repo, and `workshop.yaml` accepting `repo:`/`ref:`.
- **N4** — suite coverage, then the deploy (a compose change, so every instance is recreated once).

## 28. Porting back2epitech — the workshop whose subject is a dataset (2026-08-31)

`kevin-cazal/back2epitech` is the fifth workshop to port and the first that is **not** a
runtime wrapped in instructions. Its pitch is *"développe un outil qui t'aidera à choisir ton
métier en 2033"*: half a day, five phases, of which only one is code. The code phase builds a
mini-Akinator in ~30 lines of Python over ten steps, and it reads **two CSV files the
participant generated themselves, earlier the same day, by arguing with an LLM**.

That last sentence is the whole port. Every other subject on this platform hands the participant
a fixed artefact — a cart, a VM, a paper computer. Here the artefact is the participant's own
data, it does not exist until phase 3, and phase 4 is worthless if it is malformed.

### 28.1 What the source repo holds

| File | Audience | Ports as |
|---|---|---|
| `guide.md` (770 lines) | **encadrants only**, says so on line 5 | not imported; the passages it addresses to participants are transposed into two subjects (§28.2, §28.6) |
| `sujet.md` | participants | the code chapters, near-verbatim |
| `main.py`, `etapes/etape01..10.py` | encadrants | nothing — they are the answer |
| `verification.py` | encadrants ("pas pour les participants") | **nothing** — the `verification` step shows the expected shape instead (§28.3) |
| `Results/*.csv`, `prompt*.txt` | example dataset, one group's output | a fallback dataset inside the runtime, not content |

The five phases, and what each is made of:

| Phase | Duration | What happens | Participant-facing today |
|---|---|---|---|
| Accueil | — | welcome | no |
| Ice-breaking | 20-30 min | groups of 4-6, everyone introduces themselves | no |
| Génération d'un dataset | 60-90 min | pairs prompt an LLM, get métiers → tags → questions → two CSV | **no, deliberately** |
| Comment marchera notre algo | — | whiteboard: tags, écart, valeur absolue | no |
| Mini-akinator | ~60 min | ten coding steps | **yes — `sujet.md`** |
| Debrief | — | run it, talk about it | no |

### 28.2 The rule this port has to respect

`guide.md` states that phase 3 has no participant subject *on purpose*: "cet atelier est avant
tout interactif, il est préférable d'engager la discussion". CLAUDE.md's rule — never invent
workshop content — and that sentence point the same way: **the port does not write the missing
subject.** What it does is give phase 3 the two things the platform needs and the paper does not
have: a place for the participant to see *what they must end up with*, and a step the instructor
can validate.

So the dataset subject is a **transposition, not new pedagogy**. Everything in it is already in
`guide.md` addressed to the participant — the artefacts, the three CSV constraints ("trois
contraintes à faire demander à l'IA par les élèves"), the "1 / -1", the "8 à 12 tags", the
prompt-improvement leads. What stays out is what is written *to the instructor*: the three
prompts to compare as an exercise, and what to do with a group that goes fast.

**Amended 2026-08-31, with the user.** The whiteboard sequence *is* transposed, as one step
(`algo`), and the ice-breaking gets a subject of its own. The first draft of this section kept
both out on the grounds that they are discussion; the correction is that a participant who was
in the room still needs somewhere to read back why the smallest total wins, and the profile
built during the ice-breaking is the raw material the tags are made of. The step does not
replace the discussion — it says so in its own first line — it survives it.

### 28.3 Three subjects, not one — restructured 2026-08-31 with the user

The first draft imported this as **one** subject whose first part was the dataset. That was
wrong in the way §19 already knows about: the three phases have different audiences, different
durations, and different failure modes, and CTFd's own composition model (a starter, then
ordered advanced subjects) says exactly what this workshop's own guide says — *the starter is
always finished first*.

So it is a **workshop of three subjects**, chained strictly:

| # | Subject | Repo | Steps | What it is |
|---|---|---|---|---|
| starter | Faire connaissance | `back2epitech-icebreaking_subject` | 2 | phase 2, 20-30 min, no code |
| advanced, order 1 | Le dataset | `back2epitech-dataset_subject` | 5 | phase 3 + the whiteboard |
| advanced, order 2 | Mini-Akinator | `back2epitech-akinator_subject` | 14 | phase 4, `sujet.md` |

The chain is linear rather than starter-plus-free-choice because each subject consumes what the
previous one produced: the tags are made of the profile, and the code is worthless without the
CSV. `sync_workshop.py` gates each subject on the previous one's **closing step** — the step
where the participant says they are done — which is one edge that means something to the person
clicking it (§19, D2).

**A workshop chain fails open, and it did here.** `sync_workshop` gates each advanced subject on
the previous one's closing step, and `previous_final = result["final_step"] or previous_final`
kept the older value when a subject had none. Neither of the first two subjects had one on the
first sync, so both `Le dataset` and `Mini-Akinator` imported with **no prerequisite at all** and
the whole workshop was open from the first minute. Caught in the database, not in the sync output,
which said nothing. Fixed twice over: the two subjects now end on a closing step, and
`closing_of()` falls back to the subject's last required step and prints why. Nothing else in the
platform assumed a closing step exists — `discover-linux` has always had one, which is why this
never showed.

**Faire connaissance is the starter for a reason that is not chronological.** Its `intro.md` is
also the workshop's landing page (`sync_workshop.py:154` builds the index from the workshop name,
its summary and the starter's entrypoint body), so the day's programme lives there.

| Subject | Part | Steps |
|---|---|---|
| Faire connaissance | Faire connaissance | `presentation`, `indices` |
| Le dataset | Demander à une IA | `premier-prompt`, `meilleur-prompt` |
| | Comment marchera l'algo | `algo` |
| | Les fichiers | `tags-questions`, `verification` |
| Mini-Akinator | Le calcul | étapes 1-4 — **ends on the guide's first sync point** |
| | Le classement | étapes 5-6 — **ends on the second** |
| | Le questionnaire | étapes 7-10, closing on "Ça y est" |
| | Si tu as le temps | 4 optional, `topology: free`, closing on the mémo |

**The dataset's five steps**, fixed with the user 2026-08-31:

| id | What the participant ends with |
|---|---|
| `premier-prompt` | a first list of métiers, and **the prompt that produced it, written down** |
| `meilleur-prompt` | the same list, reworked: real métiers, sourced, spread across domains |
| `algo` | why the tag is the bridge, why 1/0/-1, why the smallest total wins |
| `tags-questions` | 8-12 tags, the métiers table, one question per tag, and the two CSV |
| `verification` | files whose **shape** matches what the code will read |

Two notes on those five. `premier-prompt` is only worth points because of what it keeps: the
comparison between it and `meilleur-prompt` is the exercise, not either list on its own. And
`verification` **does not port `verification.py`** — decided with the user. The upstream script
is instructor material ("les élèves n'ont pas à comprendre comment on valide un CSV pour
commencer à coder"), so the step shows the two files' expected shape, spells out the three
constraints, and has the participant read the two files side by side. The gate stays the
instructor's eyes.

The three reference tables at the end of `sujet.md` — outils, structures, "si ça plante" — are
**not** a document of their own. A document with no exercises gets no route
(`sync_subject.py:826`), so `memo.md` would have imported as nothing at all; they are the trailing
prose of `bonus.md`, which is exactly the closing step a `free` chapter needs anyway (§3.11).

### 28.4 Instructor-led only, and no self-serve twin

Every other subject got a `self.*` twin in §25.9. This one does not get one, and it is not an
oversight: phases 2, 3 and the whiteboard are a room with a whiteboard and someone asking *"et si
on avait pris 1 et 0 au lieu de 1 et -1 ?"*. A participant alone at home with these seven
documents has the code chapter and nothing else — that is a different, smaller workshop, and if
it is ever wanted it should be authored as one rather than fall out of a mode flag.

`platform.mode_default: instructor_led`, one instance, no twin.

### 28.5 The runtime: JupyterLite, self-hosted (decided 2026-08-31)

The code phase needs, in a browser: CPython with `csv`, two files the participant supplies,
`print` to a console, and **a working `input()`** — étapes 8 and 9 are *about* `input()`, and
étape 9's acceptance test is literally "type `x`, the question must be asked again".

Nothing this project already embeds does that:

| Runtime | Verdict |
|---|---|
| `tic80` (PyPong is "Python") | TIC-80's Python is PocketPy inside a fantasy console: no `csv`, no file the participant supplies, no stdin |
| `v86` (shell-1, shell-rpg) | a real Alpine would work, but its package list is `micropython`, not CPython — so it is a new VM image either way — and it means ~330 MB of bundle and a Linux terminal in front of a 15-year-old in their first hour of Python, to run 30 lines |
| `pacman`, `miniasm` | not Python |

So this port needs a new runtime. The decision is **not to write one**: it is to self-host
**JupyterLite** with the Pyodide kernel, at `/runtime/pylab/<sha>/` like every other dist.

#### 28.5a Why: the `input()` problem is already solved, in the open

Blocking stdin in wasm normally means a worker plus `Atomics.wait` on a `SharedArrayBuffer`, and
a `SharedArrayBuffer` needs `crossOriginIsolated`, which needs COOP + COEP on the **top-level**
document — i.e. on CTFd's whole origin. §18.2 measured that v86 does not need that and left the
origin alone on purpose; this must not be the feature that reverses it. That one constraint is
what eliminates most of the field.

`jupyterlite-pyodide-kernel` handles it both ways: `Atomics.wait` when cross-origin isolation is
available, and a **service worker** when it is not — for the filesystem since 0.4.0, and for
**stdin** since 0.6.0a6 (PR #183, May 2025). The mechanism, read in
`packages/pyodide-kernel/src/comlink.worker.ts`, is a *synchronous* `XMLHttpRequest` from the
kernel worker to `<baseUrl>/api/stdin/kernel`, intercepted by the service worker and routed to
the browsing context, which shows the prompt and posts the reply back. That is exactly the trick
this section's first draft listed as "option 3, known to work, fragile, only if 2 fails" —
except written, shipped and maintained by someone else.

Both halves are alive: JupyterLite 0.8.3 and `jupyterlite-pyodide-kernel` 0.8.5, released
20 and 21 August 2026.

Four more things settled it:

- **6 MB, not 330.** `pyodide-core-314.0.6.tar.bz2` is 6 MB: the interpreter and the standard
  library, which is all this workshop needs. The 333 MB full distribution is the scientific
  packages, which are never loaded. `jupyter lite build --pyodide <local tarball>` bakes it in,
  so nothing is fetched from a CDN and the whole runtime is served same-origin like the others.
- **The audience's teachers already deploy it.** Basthon — French, Pyodide, working `input()`,
  CSV loading, no account — was the obvious answer and is **archived**; its author moved to
  Capytale, and Capytale now runs JupyterLite.
- **`trinket.io`, which upstream's `guide.md` recommends, cannot run étape 1.** Its free Python
  is Skulpt, a JS reimplementation whose standard library is math, random, turtle, time, re and
  a few others: there is **no `csv` module**. This is true today, independently of this decision,
  and it is worth telling the workshop's author. It is also the general argument against Skulpt
  and Brython: the mémo's "si ça plante" table quotes real CPython messages
  (`TypeError: unsupported operand type(s) for -: 'str' and 'int'`), and a reimplementation does
  not produce them.
- **PyScript was the near miss.** Same Pyodide underneath, but its interactive terminal — the
  part that makes `input()` work — requires worker mode, which requires COI. Same wall.

#### 28.5b What is actually built

Almost nothing, which is the point:

```
tools/build_runtime.sh pylab      # new case: jupyter lite build --pyodide <pinned tarball>
                                  #           --contents content/ (a starter notebook)
plugins/workshop/assets/runtime/adapters/pylab.js
                                  # announce ready, handle focus. No result, no propose.
back2epitech_akinator/subject.yaml
                                  # a runtime: block, pane side, open: false
```

Rule 0 costs nothing here: nothing in a notebook knows whether étape 5 is done, so the adapter
sends no `result` and the participant validates steps exactly as they do today.

**UI trimming stays on the supported path.** The brief in CLAUDE.md is to hide everything
unnecessary, and JupyterLite answers most of it from the build: pick the Notebook (single
document) app rather than Lab, disable extensions at build time, and ship an `overrides.json`
that turns off the chrome the workshop does not use. That is configuration, not a fork.

#### 28.5c Two caveats to verify before shipping, not after

- **Firefox private browsing registers no service worker**, so no filesystem and no `input()`.
  There is also a known Firefox bug where JupyterLite in an iframe cannot touch the filesystem
  (jupyterlite#1341, open since March 2024) — but it is **cross-origin iframes only**, caused by
  storage partitioning, and §14's rule of serving every runtime same-origin dodges it by
  construction. Verify on the box; do not take the issue thread's word for it.
- **§16 persistence does not work as-is.** JupyterLite keeps the file browser in IndexedDB, via
  `@jupyterlite/localforage`, not in `localStorage` — so the `storageKeys` snapshot mechanism
  has nothing to grab, and a participant who changes machine loses their notebook and their two
  CSV files. Either a collector learns to read a named IndexedDB store, or this subject accepts
  browser-local work in progress and says so. Measure it during the build; it is the one place
  where this runtime is less integrated than tic80.

#### 28.5d The content consequence, and it is small

A notebook has no `main.py`. "Crée un fichier `main.py`" becomes "écris dans la première
cellule", plus one line about dropping the two CSV files in the file panel. That is roughly three
sentences, in `intro.md` and étape 1 of `back2epitech_akinator`. Everything else survives intact,
including `FileNotFoundError` when a CSV is in the wrong place, because the notebook's working
directory is its own folder on the drive.

#### 28.5e The escape hatch, if the notebook framing is wrong: `pylab` as our own shell

Not built, and not costed as a first choice — recorded because it is the only other shape that
clears the `input()` wall, and because the day the notebook framing turns out to be wrong is not
the day to start researching.

The idea: keep the kernel, drop the JupyterLab UI. Our own three-pane app — an editor holding a
literal `main.py`, a Run button, a console, a drop zone for the two CSV files — driving
`@jupyterlite/pyodide-kernel` as an npm dependency. It keeps `main.py` literal, it satisfies the
"hide everything unnecessary" brief completely rather than mostly, and it is the shape the rest
of this platform's runtimes have.

**What it actually costs, read out of the packages rather than guessed.** The kernel is not a
kernel in a box. `comlink.worker.ts` blocks on a synchronous XHR to `<baseUrl>/api/stdin/kernel`,
and the thing that answers is the service worker in **`@jupyterlite/apputils`**
(`service-worker.ts`, `service-worker-manager.ts`), routing by a `browsingContextId` the host has
to mint and thread through. The filesystem is `DriveFS` from **`@jupyterlite/services`**, mounted
at `/drive` and talking to a contents manager over the same intercepted `/api` surface, backed by
**`@jupyterlite/contents`** and **`@jupyterlite/localforage`**. So the dependency is not one
package, it is *JupyterLite minus the JupyterLab UI*: the kernel, the server emulation, the
drive, the service worker, and the wiring between them.

Which reframes the trade honestly. This is not "a small app plus a library" against "a big UI" —
it is **a fork of the shell** against **configuring the shell**, with the same five packages
underneath either way. And none of that surface is documented as a public embedding API: it is
internal to JupyterLite and free to move between minor versions, which is a maintenance bill on
a component nobody here owns.

The order that follows from that: ship the configured JupyterLite, watch a real room use it, and
only then decide whether the notebook framing is a genuine problem or an unfamiliar one. If it
is genuine, the intermediate step is more `overrides.json` and fewer extensions, not a shell.
The shell is the last resort, and this section is here so it starts from what the packages
actually require.

### 28.6 What the instructor gets, and where the answers live

`guide.md` is the trame, and it also contains **the finished code of all ten steps**. It is not
workshop content and it is not imported. Two consequences:

- The subject repo carries the participant documents only. The guide stays in
  `kevin-cazal/back2epitech`, which is where instructors already look for it.
- **That repo is public, so the answers are public.** Every other subject here keeps its answers
  under GPG with the passphrase in `deploy/secrets.yaml` (the split of 2026-08-24). This one is
  the exception, inherited rather than chosen. Flagged, not fixed by this port: fixing it means
  `guide.md.gpg` + `etapes/` encrypted in the upstream repo, which is that repo's call.

Validation is §23's codes, as on the other five instructor-led instances: `checkpoint` steps get
generated codes in `instructor_codes.back2epitech.yaml`. §27's queue (still on the `instructor-review-queue` branch, P1+P2
of it built) has no button and no console yet, so this instance inherits them the day P3/P4 land — and it is the
subject that will want it most, because of `fichiers`.

### 28.7 Repos

| Repo | Visibility | Contents |
|---|---|---|
| `kevin-cazal/back2epitech_subjects` | public | the wrapper: `workshop.yaml` + the three subjects as submodules |
| `kevin-cazal/back2epitech-icebreaking_subject` | public, fresh history | starter, 2 steps |
| `kevin-cazal/back2epitech-dataset_subject` | public, fresh history | 5 steps |
| `kevin-cazal/back2epitech-akinator_subject` | public, fresh history | 14 steps — `sujet.md` ported |
| `kevin-cazal/back2epitech` | unchanged | the guide, the solutions, the example dataset |

Fresh history is the requirement and also the right call: these are a *rewrite* of `sujet.md` and
of parts of `guide.md` into a marked-up convention-2.0 tree, and carrying an unrelated document's
commits into them buys nothing.

The wrapper follows `discover-linux_subjects` exactly: submodules for the command line's `path`,
`repo` + `ref: submodule` for the admin sync page, which is what an instance actually reads
(§26). `content/back2epitech_*` and `content/workshops/back2epitech/` in this repo are the
vendored copies, listed in `content/upstreams.yaml` so `tools/check_content_sync.py` sees drift.

### 28.8 Deployment

One instance, the eleventh, following §22 exactly:

```yaml
- name: back2epitech
  port: 9090                       # first free above the 9080-9089 block
  content: content/workshops/back2epitech
  source: kevin-cazal/back2epitech_subjects
  workshop: true                   # three subjects, chained (§28.3)
```

The mode is not set: `instructor_led` is the manifest default and every subject's
`platform.mode_default` agrees, so there is nothing to override (§3.5b). No `self.*` twin (§28.4).

`back2epitech.ealab.duckdns.org`, DuckDNS wildcard so no DNS record to add, host nginx vhost +
its own certificate, `provision.py render / up / setup / sync`. Nothing new in the deploy path.

### 28.9 Decided (say so if any is wrong)

- **The dataset phase gets four checkpoint steps, not zero.** Zero would mean the platform has
  nothing to show for the first three hours of the day and the instructor has nothing to
  validate. Four is the minimum that matches the four artefacts the guide already names.
- **The three prompts stay instructor-side.** Showing a participant the "good" prompt deletes the
  exercise, which is comparing three of them. What `meilleur-prompt` gives instead is the guide's
  *directions* for improving a prompt, which is what the instructor hands out anyway.
- **The whiteboard is transcribed, as one step.** Reversed 2026-08-31 (§28.2). It is written as a
  recap of a discussion that has already happened, not as a substitute for it, and its acceptance
  criterion is being able to say it back without looking.
- **`verification.py` is not ported.** The step shows the expected shape instead (§28.3).
- **`sujet.md`'s hints become `ws:hint` at no cost.** They are scaffolding, not a paid clue.
- **No quiz challenges.** The guide's good questions are discussion prompts; auto-grading them
  turns a conversation into a form.
- **Points 25 flat**, bonus steps `optional: true` (they count towards nothing, §3.3).

### 28.10 Slices

- **P1 — content and the instance.** Three subject repos plus the wrapper, vendored copies,
  instance on 9090, no runtime declared. Complete and usable: participants run Python where the guide already
  tells them to (their own install, trinket.io, jupyter). This is what ships first.
- **P2 — `pylab`, a self-hosted JupyterLite (§28.5).** A `build_runtime.sh` case pinning
  JupyterLite, the kernel and a local Pyodide tarball; the trimming config; a starter notebook in
  `--contents`; the WRP adapter; the `runtime:` block in the akinator's `subject.yaml`; the three
  sentences of §28.5d. Then measure the two caveats of §28.5c before calling it done.
- **P3 — suite coverage** for the workshop composition and, if P2 lands, the runtime.

---

## 29. Making it feel like somewhere, not something (2026-09-11)

The visual reskin (§ none — it had none, which is half of why this section exists) landed the
palette, the fonts and the app shell from `jump`. The PO's response to it was:

> "Il faudrait ajouter quelques images et illustrations pour rendre l'interface plus vivante"

and, asked whether he meant inside the subjects or around them:

> "L'interface est tres sobre, par exemple la banner dans notion est vraiment bien, tout de suite
> c'est plus sympa, effectivement si deja le sujet est plus vivant ca va changer l'experience
> globale"

`grep` over this file for `hero|cover|banner|celebrat|anim|motion|i18n|french` returned nothing
before today: there was no decision of record on any of it, which is why it drifted. This section
is that record. The *visual* contract stays in `DESIGN.md` — this is the reasoning and the scope.

### 29.1 The diagnosis was not "add pictures"

The audit found the reskin using a subset of its own contract. `.epi-blueprint-grid` was defined
and never called. There was no full-bleed brand surface, no `cardBrand`, no `buttonNeon`, no pixel
squares. There were 8 `transition:` declarations in the whole plugin, **zero `@keyframes`**, and no
`prefers-reduced-motion` anywhere. And half of what `jump` already has had never been ported —
`PageHero`, `LoginBrandPanel`, `EmptyState`, `XpFloat`, `rewardToast`, the confetti action, and the
`.prose` block its own comment calls "Notion-like with Epitech branding".

So the work was mostly **using the contract we already wrote**, not inventing a new one. Four
deliberate deviations exist and are registered in `DESIGN.md`; everything else is a port.

### 29.2 Decision: the band is header + hero, and it is blue

Argued in full in `DESIGN.md` ("The brand band"). In short: `jump` forbids full-bleed brand blue as
*chrome*, on a fatigue argument about a permanent surface; this is ~200px at the top of a scrolling
page on a header that was never sticky, and it carries page identity, so it is a hero that contains
the nav. It is also, concretely, the Notion banner the PO named — and he had already approved a
blue navbar in an earlier mockup, so this is the version to show him and adjust if he disagrees.

Reversible: it is one `background` declaration plus three blue-on-blue corrections.

### 29.3 Decision: a subject shows its face, and the platform owns how

**The subject supplies a sentence and a file. It never supplies a layout.** That is the whole of
it, and it is what makes four subjects arrive looking like one platform instead of four products.
Convention in `docs/CONTENT_CONVENTION.md` §3.2b, authoring guide in `docs/CONTRIBUER.md`.

Three levels: derived, declared per subject, declared per document. **The derived level is the
point**, not a fallback — `project.summary` was already mandatory in practice and displayed
nowhere, and almost every subject opens with a screenshot. So no subject can be blank, and
declaring a cover is an improvement rather than a prerequisite. Pac-Man gained a band with its own
accroche and its own screenshot without its repo being touched.

**The linter gained a warning tier for this** (`lint_all`, beside an unchanged `lint`). "Your cover
has no accroche" must never be able to stop a workshop importing ten minutes before a session.

### 29.4 Decision: the participant path is French

Reversing `CLAUDE.md`'s "all platform strings English until a later i18n phase". This is that
phase, scoped to the participant path; the admin panel stays English. The audience is French
lycéens arriving from Jump, which speaks to them in French with emoji. English chrome around French
content was the loudest remaining sign that they had left.

It costs almost nothing because CTFd already ships flask-babel and a full French catalogue, and
`get_translations` **merges** catalogue directories — so the plugin adds its own and inherits
upstream's for every string it already has.

### 29.5 Decision: 33 solved steps deserve 33 moments

Three intensities so the last one still counts (step / part / workshop). Ported from `jump`'s own
celebration primitives rather than invented. The one thing with no precedent is the subject's
mascot in the reward float, and it is cheap: the sprite already ships in every subject repo.

### 29.6 What is deliberately still open

- **The step-level reward has no sound and no haptics.** Not rejected, just not tried.
- **A completion/ceremony screen** is where `.epi-blueprint-grid` is finally meant to be used, and
  it does not exist yet. The workshop-complete moment is currently confetti plus the inline block.
- **The four profile pages** (`users/private`, `teams/public`, …) were the awkward case for the
  band and are handled by restyling their badges. They are not a surface this audience uses; if
  they ever become one, they deserve their own pass rather than more selectors.
- **No enforcement**, unchanged from `DESIGN.md`'s own position. The regression suite checks that
  markup and copy still match, not that a colour is on-palette.

---

## 30. Reaching the runtime, and fitting it on a small laptop (2026-09-14)

Three things came back from a read of the reskin (PR #2), plus one bug reported from the page.

### 30.1 The launcher was not removed, and it had never been designed

First, the fact, because the review started from the opposite premise: **nothing removed it.**
`git log --all -S'ws-runtime-handle'` returns the initial import and nothing else,
`assets/runtime.js` has not been touched since that commit, and the reskin's diff does not enter
the `{% if runtime %}` block. The button, its CSS and its wiring were all still there.

Two other things were true, and together they are almost certainly what was seen:

- **A missing dist removes the runtime silently.** `declared_runtime()` answers `None` when
  `plugins/workshop/runtimes/<id>/<version>/` is absent, which is the right answer for a page —
  it must never point a frame at a 404 — but it drops the launcher, the pane and the script with
  no log line and nothing on the admin sync page. The dist is gitignored and built per instance
  (`tools/build_runtime.sh`), so an instance can look correctly deployed and have no runtime at
  all. It now logs once per (id, version) naming the path and the command, and
  `/admin/workshop/sync` says the same thing. Reproduced on the dev instance: the whole block was
  missing, and `tools/build_runtime.sh pacman c0ee1da` brought it back unchanged.
- **It was the one element the reskin did not reach.** A stock `btn btn-primary` with a literal
  `border-radius: 3px` and an `rgba(0,0,0,.25)` shadow, glued to the right edge. Every other
  surface went through `DESIGN.md`'s token contract; this one read as a leftover from a different
  application, which is what "we lost the link to the runtime" describes even when the link is
  there.

### 30.2 Two controls, one action, never both on screen

The edge tab is right for *from anywhere* and wrong for *on arrival*: a participant has to notice
a 100px strip before they can open the thing they came to build in. So the control exists twice:

- **`.ws-runtime-cta`** — a labelled button in the page's hero, where somebody arriving is
  already looking. It sits on the brand band, where `.btn-primary` is painted in the band's own
  colour and loses its edges, so it takes `jump`'s `buttonNeon` pair. That recipe already existed
  for the signed-out header CTA; it is now `.epi-cta-on-band` and both use it, rather than a
  second copy of nine declarations. It is the same idea both times: the one hopeful action on a
  brand surface.
- **`.ws-runtime-handle`** — the same control fixed to the right edge, revealed by one
  `IntersectionObserver` only once the hero button has left the screen. Exactly one of the two is
  reachable at any moment, which is what that element's own CSS comment claimed from the first
  commit and what nothing implemented, because the in-flow toggle it referred to did not exist.
  It rests tucked a few px into the edge and slides flush on hover or keyboard focus — a drawer
  tab that answers to a pointer says most of what a 100px strip can say about itself — inside the
  `(hover: hover)` guard, so a touch screen just gets it flush.

**The glyph comes from the runtime id, host-side**: a small `ICONS` map beside `declared_runtime()`,
keyed exactly the way the adapter path already is. No new convention field, no asset pipeline, and
nothing to change in a `*_subject` repository to get a mark on the button. Font Awesome, which
`DESIGN.md` already records as a deliberate deviation from `jump`'s Lucide for the header, so this
adds no dependency and no second icon set.

**Rejected: a control in the navbar.** The shell is global and knows nothing about a subject, so
the item would have to appear and disappear per page, and `DESIGN.md` documents that right-hand
cluster as `jump`'s density of three. Page-scoped actions do not belong in the app shell.

### 30.3 The pop-out — §14.2's "optional pop out", built

The pane is a real split, and half of a 13" viewport is not room to work in. `workshop.css` already
conceded this by making the pane take over the page below 900px, which is a worse answer than a
second surface. §14.2 had already resolved the approach ("separate tab/window — keep as an optional
pop out, not the default") and `docs/RUNTIME_PROTOCOL.md` §7 listed it as not built.

**`split` | `window`, stored in `ws-runtime-mode`.** With no stored choice the viewport decides:
below `PANE_MIN_WIDTH` (900, the number the CSS rule already used) the launcher offers the tab and
says so in its label; at or above it offers the pane. **What is automatic is the default, never the
tab.** Opening a window nobody asked for is hostile, and outside a click every browser blocks it
anyway.

**`GET /workshop/<doc_slug>/runtime`** renders the same host in a page of its own, and
`assets/runtime.js` runs there too. Not `window.open(runtime.src)`: the runtime never talks to
CTFd (§14.3 rule 1), a host does, and a runtime in a tab with no host has no `init`, no step, no
snapshot and no restore-before-boot. Per document, because the frame boots with the *subject's*
parameters (§19.2) and a document is what says which subject — which also means a subject synced
before per-document routes existed has no pop-out and keeps the split. The path is
`/workshop/<doc_slug>/runtime` and not a literal under `/workshop/`, because `/workshop/runtime`
would shadow a document whose slug is `runtime`.

**One host, two presentations, two booleans.**

| | owns the frame | owns the page |
|---|---|---|
| subject page, split | yes | yes |
| subject page, window | no | yes |
| the popped-out tab | yes | no |

*Owns the frame* is the protocol, the iframe and the §16 snapshot. Exactly one window has it, and
that is what keeps restore-before-boot true with no cross-window sequencing: whichever window
creates the frame is the one that restored first, and the only one that saves. *Owns the page* is
the step list, the advisory hint and the launcher.

**The transport is a `BroadcastChannel`, not `window.opener`** — it survives a reload on either
side and a subject page re-opened in another tab, with no handle to keep. `step` goes down,
`result`/`propose`/`mode` come up.

**Named `ws-runtime:<document>`, because the host is per document.** The first version of this
reasoned that one instance declares one runtime, so origin scope was enough. It is not: a
`BroadcastChannel` reaches every open page on the origin, and several subject pages at once is the
expected shape here rather than an edge case — Parcours nodes are `<a>` elements specifically so
that ctrl-click opens one in a new tab (§30.4). On one shared channel every such page applies an
advisory `result`, and a page that does not show the step it names falls through to its own current
step and lights up the wrong card; `propose` would fill the wrong answer field. Naming the channel
after the document makes the transport match the route, and the fallback keeps the meaning it has
always had — "the step you are on" — because the only pages left listening are showing the same
part. The tab's *name* stays global on purpose: one runtime tab is the idea, so opening the runtime
from another part moves that tab instead of leaving a row of abandoned editors behind.

**Rule 0 is unaffected, and that was checked rather than assumed.** `result` and `propose` cross
the channel and are still applied by the page exactly as they were in one document. Driven in a
browser: an adapter emitting both from inside the popped-out frame renders the hint and fills the
answer field **on the subject page**, and the solved count does not move.

**The tab is named and reused.** `window.open("", "ws-runtime")` runs synchronously in the click
handler, because an asynchronous one has lost the gesture; the empty URL is what makes an existing
named tab be reused rather than re-navigated, and re-navigating would reboot an editor's unsaved
buffer or a 300 MB VM. Measured: a second press opens no second tab and leaves
`performance.timeOrigin` unchanged. If `open` returns `null` the pane opens instead and the bar
says which of the two happened.

**Each mode carries the way to the other, and only that** — no menu, no split button. The pane bar
gets "Open in a new tab"; the tab's bar gets "Side by side", which broadcasts the mode, lets the
subject page open the pane, and closes itself (with a line instead when the browser refuses, which
it does for a tab a script did not open).

**A handover gives the frame up first, in both directions.** `setMode` says this for the pane, and
the tab now does the same: it drops its frame before it broadcasts `split`, not when `pagehide`
fires. The difference is the refused `close()` above — the subject page mounts its own frame the
instant it hears `split`, so a tab that still held one was the second editor writing one cart, for
as long as the participant left it open. The note asking them to close it is not a substitute for
not being a runtime any more.

**Switching presentation reboots the runtime**, and nothing avoids that: a live iframe cannot be
adopted by another document without reloading. The work is pushed to the server before the frame
goes and restored before the new one boots, which is the whole reason §16 exists. Verified on the
popped-out host: it watches the runtime's key, saves to the server, and puts the work back on the
next visit before the frame is created.

### 30.4 One way to a step, and it is the workshop page

`Challenges` in the navbar is the same steps as the workshop view in CTFd's own presentation — a
grid of point values instead of a subject to read — so for a participant it was a second entry to
one place. It goes behind `is_admin()`: the instructor it was documented as being kept for is an
admin here, and `/challenges` stays served and reachable by URL. The link goes, not the route.

Dropping the link alone would have moved the leak rather than closed it: every Parcours node was an
`<a href="/challenges#<name>-<id>">`, one click from the entry that just left. `graph.py` now
returns a `url` per node and a node opens `/workshop/<document>#step-<id>`, which `openFromHash`
already handles. Only the server knows which document a challenge belongs to, and `page.py` already
built that mapping to point a "finish X first" note at the right page — so it becomes `links.py`
(`documents`, `step_pages`, `step_href`), used by the page and by the graph. `graph.js` keeps
`boardUrl` for the one caller that IS the board: the graph also renders inside the challenge modal,
where a node means "open this one next", in place.

### 30.5 A solve stopped scrolling past the part introduction

Reported from the room: finishing the Pac-Man intro lands on "Étape 0" and the paragraph explaining
what a decision tree is never appears. It is on the page — a part's title and its
`<details class="ws-part-lead">` sit above its first step (§24) — and `refresh()` scrolled to the
step card, so both went by above the viewport. Measured headless at 1280x900 before the fix: the
introduction at `top: -599`, `bottom: -12`. After: `top: 89`.

A solve now targets the part when the next step is the first of that part, and the step anywhere
else, where the only thing above it is the step just finished. That is what the parts stepper and
the `#part-N` anchors already did through the same `scrollTo`, so a solve and the two manual ways
to navigate now agree.

The same miss one case over: completing a document leaves `next` null and used to scroll nothing,
so the forward cue that had just appeared stayed wherever the previous solve left the page —
measured half below the fold, and arbitrarily far down after a long last step. `updateCounters`
already knew the reveal was a transition; it now says so and the caller brings the cue into view.

### 30.6 Two bugs found while checking the above

- **The runtime was told the wrong step.** `activeStep()` preferred the step the participant opened
  last, then document order. `<details>` fires no `toggle` when it was already open, and
  `_open_states` renders a locked step open when its part has nothing else to show — so
  `refresh()`'s `next.open = true` on the freshly unlocked step changed nothing, `lastOpened`
  stayed on the step just *solved*, and document order found that same step first. An advisory
  `result` landed on the solved card, where there is no form to put it in, and `init` carried the
  wrong step id. A solved step is never the answer, and the page's own answer to "where are you" is
  `data-state="current"`, so that is the fallback now. This was live in the split pane too, not
  something the pop-out introduced.
- **`.ws-runtime-ok` had no CSS at all.** Toggled since the first commit, styled nowhere, so half
  of the advisory signal was invisible. It is a small tint dot on the step summary — never the
  solved green, which would say something rule 0 forbids.

### 30.7 Open, and deliberate

- **A part's second introduction is still dropped.** `_part_lead` renders only a part's first lead,
  so prose an author writes further down a part is attached by the parser to the following step and
  then shown nowhere — §24 one layer up. No subject hits it (every `ws:context` in the live database
  is on a first-of-part step), and the fix belongs in the page's shape rather than in that
  function, so meanwhile it logs. Silence is exactly how §24 shipped.
- **`bottom` placement** is still accepted in metadata and still renders as a side pane. The
  pop-out is the answer for the case that actually came up.
- **No dual-screen window**, only a tab. A sized popup is better on a second monitor and worse on
  the laptop this was asked for, and two controls for one idea is a worse default than one.


## 31. The way in from Jump, and the way progress gets back (2026-09-15)

Jump — the Epitech Academy talent platform — becomes the only door into a workshop instance. A
talent clicks the activity on their Jump dashboard, lands on the CTFd already signed in, and the
steps they solve report back so the XP arrive without anybody running a script against the
production database. Closes issue #6; the Jump half is `Manta-Epitech-Academy/jump#352` and its
own plan is `jump/docs/plans/13-ctfd-jump-mvp-plugin.md`, which this section is the CTFd-side
record of.

Nothing under `CTFd/` moves. The whole feature is `plugins/workshop/jump.py` (the ticket, the
account, the route, the settings page), `jumpqueue.py` (the solve hook, the outbox, the drainer),
`progress.py` (the counted population, extracted rather than written a fifth time), a
`migrations/` directory, and `scripts/jump_check.py`.

### 31.1 The ticket is not a JWT, and that is a constraint before it is a choice

    b64url(json(claims)) + "." + b64url(hmac_sha256(ticketKey, part1))

    claims = {kid, sub: talentId, name, aud: "workshop:<slug>", iss: "jump", iat, exp, jti}
    exp = iat + 120

**There is no JWT library in the image and one cannot be added.** The fork's Dockerfile runs its
plugin-requirements loop at build time over the `./CTFd` context, while this plugin arrives at run
time as a bind mount, so a `plugins/workshop/requirements.txt` is never read;
`docker exec <ctfd> python -c "import jwt"` raises `ModuleNotFoundError`. A fixed-algorithm token
verified with stdlib `hmac` is what is left, and it is the better token here: with no `alg` header,
the whole "alg: none" / "RS256 verified as HS256" class does not exist to be defended against.

Two keys are derived from the one shared secret, so that compromising one direction is not a
forging capability in the other:

    ticketKey   = hmac_sha256(secret, "jump/ticket").hexdigest()
    callbackKey = hmac_sha256(secret, "jump/callback").hexdigest()

**The derived key is the lowercase hex digest as an ASCII string** — node's
`createHmac('sha256', secret).update(label).digest('hex')`, and *that string* is the key of the
next HMAC. **b64url is unpadded on the wire**, and the verifier re-pads, so a padded token is
accepted too. Both halves of that are frozen with the Jump side; changing either means changing
both repositories.

The order of verification is the design. The `kid` is resolved against the allowlist **before any
cryptographic decision**, and there is deliberately no "there is only one secret configured"
fallback — that turns a single-origin instance into a verification oracle the day a second origin
is added. Then `compare_digest` and never `==`, then `aud` and `iss`, then the clock. `exp - iat`
is checked against our own 120 s ceiling and not merely against itself: a token claiming a month is
refused while inside its own window, because a bug on the Jump side must not be able to hand out a
bearer this instance has no way to revoke.

### 31.2 The key id is what makes one instance serve two Jumps

`workshop_jump_keys` is a map `{kid: {origin, secret, label}}` from day one rather than a single
entry. It costs the same and it is what lets one instance serve `epiboost.eu` and `epiboost.fr` at
once, which is what a demo needs. **The callback origin comes from the matched key's row, never
from the token**, so nobody can point this instance's reports somewhere else.

`label` namespaces the synthetic email, and that is what keeps a dev talent off a production
scoreboard when one instance serves both.

A key may also carry `server_origin`, the address this server itself reaches Jump at, when that is
not the public one: §52.

**A label belongs to the accounts it namespaces, not to the key row that declared it.** The
configuration is the current intent; it is not a history. A key id can be renamed, or removed and
re-added, and `tools/provision.py` rewrites the whole map on every `setup` — so a rule enforced
against `workshop_jump_keys` stops holding the first time somebody edits a key id in
`deploy/instances.yaml` and keeps its label. What happens then is silent and permanent: the next
returning talent resolves to an account that already belongs to the old key id, the link insert
hits the `user_id` unique constraint, and they get a refusal page for ever while new talents keep
working. So the link row records its label (`jump_label`, revision 2, backfilled out of the address
that created it) and ownership is read from the rows: no other key id may take a label that has
accounts, and the key id that has them may not walk away from it. Enforced at both entrances — the
settings page for the form, `resolve_account` for the provisioning path that never sees one.

### 31.3 The accounts hold no personal data of a minor

The email is synthesised, `f"{talentId}@{label}.jump.invalid"`. `.invalid` is reserved by RFC 2606,
matches CTFd's own `EMAIL_REGEX` and can never resolve, so these instances — third-party hosts,
public scoreboards, an audience under 18 — store no address anybody can reach. `Users.name` is not
unique in CTFd, so the display name needs no disambiguation; the email carries the uniqueness.

**A NULL password is load-bearing rather than incidental.** `CTFd/auth.py:476-482` refuses local
sign-in to such an account, so "everybody comes through Jump" is enforced by the data instead of by
a note in a runbook. It is also a trap, and it cost a real bug on the way: `Users` carries
`@validates("password")`, which hashes `str(plaintext)` **unconditionally**, so `Users(password=None)`
stores a real hash of the string `"None"` and every account this route creates shares one guessable
password. The column has to be left out of the constructor entirely, which is what CTFd's own OAuth
path does at `auth.py:608-614` without saying why. Nothing would have noticed by itself — the
second entry resolves through the link row and never looks at the password — so `jump_check.py`
asserts the NULL.

Resolution is in this order, because **the link row and not the email is the identity**, which is
what will let the email scheme change later without orphaning a single account:

1. the link row on `(kid, talentId)` — found, done;
2. otherwise the synthetic email;
3. found with a password set: refuse. Barely reachable behind `.invalid`, but the absence of the
   branch is an account-takeover primitive and the branch is three lines;
4. found and already linked to another key id: refuse — §31.2;
5. not found: create with no password, link it, commit. An `IntegrityError` on the link means two
   first arrivals raced; the loser re-reads the row and carries on with the same account.

A table of our own rather than CTFd's `Fields` / `FieldEntries`, so no talent id leaks into the
admin user form or a public profile.

### 31.4 The route, and the three things that would have failed silently

`GET /jump/enter?t=…` on its own blueprint under `/jump/`, **not** under `/workshop/`, which would
mask a document whose slug was `enter` the day an author names a file that.

- **Not a bare `@ratelimit`.** `get_ratelimit_subject` only extracts an identity for the three auth
  endpoints and falls back to the IP everywhere else, so a class of thirty lycéens behind one
  school NAT would share a single bucket — exactly the outage a per-identity limiter exists to
  avoid. So: a generous per-IP flood brake ahead of verification, and the real limit on the `sub`
  the ticket names, applied once the signature is known good.
- **Single use is `cache.add`, which is SETNX and therefore atomic.** The get-then-set in
  `CTFd/utils/decorators/__init__.py:209-217` has a window between the read and the write, and two
  requests carrying one `jti` would both succeed. `jump_check.py` fires two concurrent requests with
  one `jti` and asserts `[302, 403]`; a get-then-set gives `[302, 302]`.
- **`user.banned` is checked in the route.** CTFd's own guard only fires on the *next* request, so
  without this a banned talent is logged in and then meets a 403 they cannot interpret.

Then `session.regenerate()` and `login_user()`, copied from the local sign-in path
(`auth.py:485-487`) and not the OAuth one at `:663`, which skips the regeneration and leaves the
pre-login session id valid.

Two instance states make the landing a raw error rather than a page — `challenge_visibility ==
"admins"`, and a CTF window closed or not yet open. The plan said redirect to `/` with an
`info_for`; the implementation renders a notice page instead, because `get_infos()` filters flashes
by `request.endpoint` and `views.static_html` never calls it, so a flash aimed at the front page
renders nowhere at all. A full page is the better answer anyway for somebody just bounced out of an
activity. Every refusal renders **one** page, in French, with the reason only in the log: naming the
failing check to an unauthenticated caller is how a token gets ground down a field at a time, and
the talent could do nothing with the answer but start again from Jump.

This route deliberately bypasses the instance's registration path. That is the design — an
instructor-led instance is registration-gated or shut outright — so everything that gate would have
decided is decided here instead: the user cap, the team mode, the ban flag.

### 31.5 Enqueue in the request, send outside it

    solve()   ->  one guarded INSERT, return          (inside the request)
    drainer   ->  recount, sign, POST, mark sent      (outside it)

**The synchronous POST is an availability risk, not merely a slow path.** Under the gevent worker
`requests` does not block the process, but the greenlet keeps its SQLAlchemy connection for the
whole call. With `WORKERS=1` and a pool of 5 plus 20 overflow (`CTFd/config.py:284`), thirty
students solving while Jump is slow exhaust the pool — and what then starts failing is *unrelated*
requests. The blast radius is "the instance falls over because Jump is slow".

A bare background greenlet fixes the latency and loses events in silence on a restart or a 500. XP
that never arrive, with no trace anywhere, is the worst failure this feature has: the student did
the work, Jump disagrees, and nothing says so. Hence a table (`workshop_jump_event`, unique on
`(user_id, challenge_id)`), a retry ladder, and a page an instructor can look at.

The ladder is 5, 10, 20, 40, 80, 160, 320, 600 seconds and then the row stops moving and shows up
on `/admin/workshop/jump` with a button — roughly twenty minutes, which is chosen to be longer than
a Jump deploy, the outage it most has to survive. The drainer re-reads `workshop_jump_keys` at send
time and **drops** rather than retries an event whose `kid` is no longer configured, so retiring a
dev origin does not leave a queue retrying into nothing for ever.

`WORKERS=1` today, so a module-level drainer is safe — the same assumption `syncpage.py` already
makes for its import job. Raising it would need `SELECT … FOR UPDATE SKIP LOCKED` (MariaDB 10.11 is
what runs) or a Redis lock, and `jumpqueue.py` says so.

The body is serialised once and passed as `data=`, never `json=`, which would let `requests`
re-serialise the dict so that the signature no longer covers the bytes on the wire. Signing happens
at send time from the live configuration, because Jump's `verifyCallbackSignature` refuses a
timestamp more than 300 s old — which also means rotating the shared secret does not fail the queue.

### 31.6 The counters are computed in the drainer, from one population

`get_solve_ids_for_user_id` is memoized for 60 s and its invalidation runs *after* the challenge
plugin's hook (`api/v1/challenges.py:855-859`, then `:884-885`). A count taken inside `solve()` is
therefore the count from *before* the solve, and may be a minute stale on top of that.

It also has to be the same count the participant is reading. The rule — a step counts unless it is a
pure note or the content marked it optional — was written once in `page.py` and summed four times
there, with a fifth copy in `answers.py` against `Challenges` rows instead of step dicts. A sixth,
in a background drainer nobody watches, is how "Jump says 7, the page says 8" happens. `progress.py`
now holds the predicate and both counters, and the page, the answer sheet and the outbox all call
it. `jump_check.py` asserts the reported numbers against what `/workshop` renders.

### 31.7 The hook is not total, and this says so rather than pretending

`QuizChallenge.solve()` misses steps of the `standard` challenge type and misses an admin marking a
submission correct (`api/v1/submissions.py:206-213`). A SQLAlchemy `after_insert` listener on
`Solves` would catch both, at the cost of a coupling the plugin README does not list and an
unverified interaction with CTFd's end-of-request `db.session.close()`.

Sliced, and verified on the local instance: `SELECT type, COUNT(*) FROM challenges GROUP BY type`
returns `quiz 36` and nothing else, so overriding `solve()` covers 100% of the MVP content. The
listener and a pull reconciler close the gap together, **before Halloween**. Re-run that query
before assuming this holds on an instance whose content differs.

### 31.8 Provisioning, because two keys set by hand on eleven instances is a thing we forget

`workshop_jump_instance` (this instance's slug, compared against the ticket's audience) and
`workshop_jump_keys` both have a provisioning path in the same change: `deploy/instances.yaml`
carries `jump:` as `{kid: {origin, label}}`, `provision.py` validates it at load time and merges in
one secret per key id from `deploy/secrets.yaml`. **The shared secret is one value per Jump
environment, not per instance** — a Jump deployment reads a single `WORKSHOP_TICKET_SECRET`, so a
per-instance secret would be eleven values Jump has no field for. Either key empty means every
ticket is refused, which is how a half-configured instance fails safely.

`str()` before comparing the slug is not decoration: `get_config` turns an all-digit value into an
`int`, so a slug like `2026` would compare unequal to its own string and the instance would
silently stop accepting every ticket.

### 31.9 What is not verified

**The end-to-end callback against a real Jump.** The Jump half does not exist yet, so
`jump_check.py` forges its own tickets and runs its own sink: what is proven is that this side
sends exactly what the contract says, not that Jump accepts it. The two pinned details in §31.1 are
the likeliest place for the two halves to disagree.

The `X-Idempotency-Key` is the outbox row's natural key, `f"{user_id}:{challenge_id}"`, which is
instance-local. That is safe because Jump dedupes by upserting `grantXp` on a `sourceId` that names
the instance, and the payload carries `instanceSlug`; it would not be safe if Jump ever deduped on
the header alone.

### 31.10 Rejected

- **A synchronous POST from `solve()`** — §31.5. The failure is unrelated requests, not slow ones.
- **A bare greenlet with no table** — loses the event silently on a restart, which is the one
  failure this feature cannot have.
- **Adding PyJWT** — cannot be installed from a bind-mounted plugin, and a fixed algorithm is
  better here anyway.
- **One secret per instance** — Jump has one field for it.
- **Falling back to the single configured secret when a `kid` is unknown** — a verification oracle
  the day a second origin is added.
- **The `after_insert` listener now** — the right shape eventually, but it is coupling plus an
  unverified interaction with CTFd's session teardown, bought for content that does not exist on
  any instance today.
- **`Fields` / `FieldEntries` for the talent id** — it would surface in the admin user form and in
  public profiles.
- **`@ratelimit` as it stands** — it buckets a whole classroom behind one NAT together.

## 32. The supervisor tier: the people running the room, without the admin panel (2026-09-21)

The beta sessions had one account that could read the answer sheet, and it was the admin's. A
teacher walking the room needed the answers, who is where, what was just typed at a step and the
feedback — and the only way to give them that was the password to an account that can also delete
the instance. The role §23.2 had deferred became necessary before the review queue (§11) did, so it
ships alone.

### 32.1 Shape

Exactly what §23.2 laid out, because the constraints have not moved:

- **No third `Users.type`.** The admin user form hardcodes two choices, and every schema's
  `views[view]` lookup (`schemas/users.py`, `teams.py`, `tokens.py`) raises `KeyError` on an
  unknown value — a supervisor typed `supervisor` would 500 `/api/v1/users`. So a supervisor is a
  `user` row that a plugin table, `workshop_staff (user_id, role, created, granted_by)`, names.
  Revision `7d2f5a9c41be` creates it.
- **`hidden=True`, `verified=True`.** Hidden is load-bearing: it is what keeps a supervisor off the
  scoreboard, out of the answer sheet's "who is where" (`answers.py` already filtered on it), out of
  every count in the new pages, and out of `num_users`. A supervisor who walks the subject to see
  what a step looks like costs the room's numbers nothing.
- **`staff_only`** (`staff.py`) is `admins_only` widened to supervisors, with the same two refusals.
  It guards the plugin's read-only pages and nothing else. `is_admin()` stays false for a
  supervisor, which is the safety property the whole design rests on: **a route nobody thought
  about is closed, never open**, and no write route exists behind the wider guard.
- **The way in is a code, not the instance's registration.** `/supervisor/join` deliberately ignores
  `registration_visibility` — the same call `jump.py` makes for the same reason (§31): a production
  instance keeps `/register` a 404, and the people running the room still have to get in. The code
  is `workshop_supervisor_code`, **empty by default, and empty means closed**, so no instance changes
  until an admin fills it in. Constant-time, case-insensitive comparison; rate-limited at 20 per
  five minutes per subject, wide enough for a staff room behind one NAT.

### 32.2 What a supervisor opens

| Page | Where from |
|---|---|
| `/admin/workshop/stats` | new, `stats.py` — participants, started, finished; a histogram of how many steps each person has done; per step the solve count, the share of the room, the share of wrong attempts, and how many people are parked on it right now |
| `/admin/workshop/answers` (+ `.csv`) | the §23 sheet, decorator swapped |
| `/admin/workshop/submissions` | new, `submissions.py` — core's `/admin/submissions` without the admin nav and without the delete controls, participants only, filterable by result, step and name |
| `/admin/workshop/feedback` (+ `.csv`) | the §17 report, decorator swapped |

The two new pages are **not** copies of core's Statistics and Submissions. Core's count a CTF —
points, keys, distinct IPs — and both extend `admin/base.html`, whose nav is inline rather than in a
Jinja block, so a supervisor extending it would see Config, Users and Challenges as links that bounce
to the login page, and the submissions page's delete buttons would 403. Every number on the new
stats page comes from the same readers the answer sheet and the participant's page use
(`progress.py`, `answers._attendees`), so the three cannot disagree.

Which shell a page extends is decided by the view: `staff_base()` hands an admin `admin/base.html`
and a supervisor `workshop_staff_base.html`, a copy of the admin head with the nav reduced to those
four pages, Workshop and Logout. The templates `{% extends base_template %}`. Links into
`/admin/challenges/<id>` and `/admin/users/<id>` on the shared pages render as plain text for a
supervisor. The Epitech shell's navbar gains a "Supervision" entry for staff, since the account
menu's "Admin Panel" is admins only.

### 32.3 Managed from the settings page

`/admin/workshop/settings` (admin only) is where the accounts are managed, so nothing needs
`/admin/users`: set or clear the code, **create** a supervisor account outright (name, email,
password, no code), **grant** the role to an existing account by name or email (the account becomes
hidden, so any progress they made as a participant leaves the reports), **revoke** it (the role goes,
the account stays hidden) or **delete** the account (the way core's `DELETE /api/v1/users` does it,
every table then the user; refused for an account that is not a supervisor, and for oneself).
Clearing the code closes the door and keeps the supervisors already in.

### 32.4 Covered by the suite

`scripts/supervisor_check.py <url> <admin-pass>`, in the shape of the other check scripts. The list
that matters is the refusals: with a supervisor session it asserts every named admin page bounces to
login and every named admin API returns 403 (or 404 for a hidden account), that the code and the
mode cannot be changed, and that the supervisor is absent from the public user list and from the
answer sheet. Then the door: 404 while the code is empty, refused on a wrong code with no account
created, and a link on the login page's staff door (`/login?staff=1`) only while it is open. Then
management: grant, revoke (and the revoked account still signs in as a participant), create, a
duplicate refused with the reason, delete refused for a non-supervisor and honoured for one. It
restores the code and deletes what it made.

### 32.5 Not in this

The §11 review queue, supervisors arriving through Jump, provisioning the code per instance in
`deploy/secrets.yaml`, and any ability for a supervisor to validate a checkpoint or edit content.

## 33. The runtime nobody opened (2026-09-21)

In a test round with real participants, people reached **Partie 1, étape 0** without the runtime
open, and read past the line that tells them to open it.

### 33.1 The line was not the problem

« En haut de cette page, clique sur le bouton **Ouvrir Pac-Man** » is unambiguous. What it points
at is the problem: §30 gave the page **two launchers for one action**, and `runtime.js`
(`updateLauncher`) shows exactly one at a time — the labelled hero button while it is in view, the
fixed edge tab once it has scrolled away. That sentence sits in the « 🥸 Mise en application »
section, well below the hero. By the time it is read, the thing it names is off screen and a
different control has taken over. The text was describing a page state that no longer existed.

Which also says where the fix belongs: not in the prose, because no wording can name a control
whose identity depends on scroll position. Only `runtime.js` knows which launcher is live.

### 33.2 A cue, not a tour

The author marks the moment with `<!-- ws:cue runtime -->` (convention §3.4d, same grammar as
`ws:toolbox`), `cue.py` turns it into a 1px anchor, and `runtime.js` observes it with an
`IntersectionObserver` trimmed to the middle fifth of the viewport. Whichever launcher is on
screen pulses three times.

Two tour libraries were considered first and both rejected, for reasons specific to this page:

- the target is `hidden` half the time — `.ws-runtime-handle` ships with the attribute and
  `updateLauncher` clears it — and a tour measures its target's rectangle when the tour starts;
- every step is a `<details>`, so anything running on page load is pointing into collapsed
  accordions;
- a tour is modal, arrives once, and is dismissed. This signal is ambient, recurs at every step
  that needs the runtime, and must not cost a click;
- intro.js is AGPL-3.0 without a commercial licence, on a platform deployed over a network to a
  school.

An `IntersectionObserver` was already in the file (`watchCta`) for the launcher handover, so the
cue cost ~40 lines and no dependency.

**A tour is still the right tool one layer down.** The split settled on: the platform owns the cue,
on a control it owns, whose position only it knows; a runtime owns any tour of its own interface,
inside its frame, where every target is present and stays put. That is a separate piece of work and
nothing here forecloses it — `ws:cue <name>` is a grammar, and a tour is a second name rather than
a second syntax.

### 33.3 The rules it keeps, and the one that changed

Nothing when the runtime is already open, and the mark stays armed, so closing it and coming back
still works.

It then **pulses until a launcher is pressed**. The first version stopped after three pulses, on
the reasoning that a control pulsing forever becomes wallpaper. That reasoning describes somebody
who has seen the control; the participant this exists for is the one who never noticed it, and for
them a signal that gives up after four seconds is aimed at the wrong person. Scrolling past does
not end it either — that is the case the cue exists for. Only the press does, cleared in
`activate` rather than only in `updateLauncher`, because a press that opens a tab is answered
before that tab has said anything back over the channel.

Which puts real weight on `prefers-reduced-motion`, and it carries it: a still ring, held exactly
as long and ended by the same press. An indefinite pulse is precisely what somebody asking for
less movement is asking not to get, and they do not get it. Nothing anywhere waits on
`animationend` — the global rule in `epitech-theme.css` collapses every animation to 0.01ms, so
the version with no animation has no event to end on.

A mark inside a collapsed step waits and fires when the step is opened, for free: an
`IntersectionObserver` says nothing about an element with no box.

### 33.4 What else it touches

`tools/ws_parser.py` had to learn the marker, or the metadata parser would have tried to read
`cue runtime` as YAML. The negative lookahead that already skipped the fenced regions now skips
standalone marks too. That file is **vendored from `workshop-content-tools`**, so
`tools/check_parser_sync.py` fails until the same two lines are pushed there — the divergence is
loud by design (convention §3.9) and this is exactly the case it exists for.

`scripts/phase2_validate.py` asserts no authoring marker leaks into a stored description. `ws:cue`
is the third that legitimately stays, beside `ws:context` and `ws:resume`: stored, consumed at
render time, never shown.

### 33.5 Not in this

The subject's own wording. « En haut de cette page » is still wrong for the same reason the cue
exists, and fixing it is a content decision in the subject repo, not this one. A subject with no
mark behaves exactly as before.

## 34. The image you cannot read (2026-09-21)

Content images are capped at `max-height: 26rem` (§29). The cap earned its place: a 750px
screenshot pushed the first step of a part below the fold, and a page whose first screen is one
picture reads as a gallery rather than a workshop.

### 34.1 But the cap fights the image's job

A subject screenshot exists so a participant can hold it against their own screen: *is this what
I should be seeing?* That is criterion V1, and the whole reason the workshop has images at all.
A console showing six lines of a Lua error, or the interface shot with a yellow focus ring on one
of three panes, does not survive being scaled to 26rem. The cap is right for the page and wrong
for the moment.

Both can be true at once, which is what a click is for. `assets/zoom.js` opens the image in a
`<dialog>` at up to 78vh.

### 34.2 And the caption was never on screen

The authoring convention treats an image's `alt` as its caption — `workshop-capture` says so
outright: *« The alt text is the caption. It is the only place text belongs (never in the image),
so write a sentence saying what the reader should be seeing. »* Authors have been writing those
sentences all along. The page rendered them into an attribute, where a screen reader reached them
and no one else did.

So the two are one feature: enlarging is exactly the moment that sentence is worth showing, and it
arrives with the image. An image with no `alt` gets no caption bar rather than an empty one.

### 34.3 Choices worth keeping written down

A `<dialog>`, not a positioned div: the top layer clears the runtime pane (z-index 1025) without
either of them knowing about the other, and Escape, the backdrop and the focus trap stop being
ours to write. Focus is parked on the dialog rather than left to land on the close button, because
Chromium treats that programmatic focus as `:focus-visible` and the thing opened with a keyboard
ring drawn on it under a mouse click.

Registered globally, like `hints.js` and unlike the page's own bundle: `.challenge-desc` is core's
container, the board at `/challenges` renders subject images too, and this plugin's CSS has always
styled them there. Two kilobytes, no dependency, one behaviour instead of one per surface.

**No `tabindex` on the images.** A screen reader already announces the `alt`, which is all the
dialog adds, so the tab stop buys an assistive-technology user nothing while costing every keyboard
user one stop per image on a page that is mostly images, between them and the answer field. The
trade runs the other way for a sighted keyboard-only reader; `workshop.css` carries the comment
marking where to change it.

### 34.4 Found by looking, not by reasoning

Three defects survived a careful write and died on the first screenshot: the close button sat on
top of the enlarged image (positioned against a dialog that shrinks to its content), the backdrop
at 0.82 left the step text behind it readable enough that the eye kept going back to it, and the
focus ring above. A fourth arrived with the fix — parking focus on the dialog made the UA draw a
ring round the whole thing.

## 35. Parcours leaves the navbar until it is finished (2026-09-21)

The path-graph page is not done, and an unfinished page in a participant's navbar is a page a
participant will open during a session.

`tools/sync_subject.py` now writes it `hidden: True`, the same flag every per-document Page has
carried since §30. The two CTFd helpers differ in exactly the way this needs:

- `get_pages()`, which builds the navbar, filters out both `draft` and `hidden`;
- `get_page(route)`, which serves one, filters `draft` only.

So the entry goes and the route stays: whoever picks the graph back up still opens `/parcours` and
sees it. `draft: True` would have been the stronger setting and 404s the route for everyone —
there is no admin bypass in `get_page` — which is more than "not finished yet" asks for.

It is a PATCH on a Page that already exists, so **a re-sync flips the instances that are already
up**; a plugin restart alone does not, because this is content the sync owns rather than markup.
Verified on the local instance: the participant navbar reads Atelier / Boîte à outils / Classement,
and `/parcours` still answers 200 with its graph container.

The comment in the document-page block claimed Parcours was one of the two remaining ways into the
workshop. That stopped being true here, so it was rewritten rather than left to rot: the Workshop
entry is the way in, and it always was the same surface the other two led to.

## 36. The intro page was not responsive when signed out (2026-09-23)

`https://halloween2026.epiboost.fr/` signed out is the first thing a visitor sees, and on a phone
it came out **1246px wide on a 390px viewport**, with the demo GIF running off the side.

### 36.1 Scope, not a missing rule

Every image rule in `assets/workshop.css` is scoped to `.challenge-desc` / `.challenge-hints` —
the cap, `max-width: 100%`, the dark mat, and since §34 the click-to-enlarge. An authored CTFd
Page renders through the plugin's `templates/page.html`, whose content sat in a bare
`.container`, so it matched none of them: `max-width: none`, images at natural width, the layout
broken around them.

Signed in, `/` redirects to `/workshop`, which does render through `.challenge-desc`. That is why
the bug was only ever visible to someone not logged in — which is to say, to everyone arriving.

### 36.2 One word

`page.html`'s container gains `challenge-desc`. That class is already this plugin's name for
*rendered subject markdown* rather than for a challenge's description specifically — the toolbox
page has used it that way since §3.4b — so nothing new was defined and the authored Pages simply
join the surfaces that were already handled.

What comes with it, beyond the fix: the dark mat and rounded corners the same images already wear
inside a step, the 26rem cap, the table borders, and click-to-enlarge. The intro page now looks
like the rest of the site instead of like raw markdown.

**The cap does shrink the demo GIF on a wide screen**, 1230px to 527px. That is the same cap every
other subject image obeys, and 1230px was overflowing its container, but it is a visible change to
the page's own hero and worth a second opinion.

### 36.3 Checked

Measured signed out at 1400px and 390px, before and after: horizontal overflow on both widths
before, none after. `/parcours`, `/toolbox`, `/workshop` and a part page all still render with no
JS error and no overflow — the Parcours graph in particular, since it draws into a container that
now carries the class.

Production was read only throughout; it was measured, not touched.

## 37. The instance is named after the box, the page after the subject (2026-09-23)

Production is deployed on an instance called **CTF 1000**, so `/workshop` opened with
`<title>CTF 1000</title>` and `<h1 class="ws-title">CTF 1000</h1>`. That is the name of the
deployment, not the name of the thing the participant came for.

### 37.1 The rule

The instance name is the **default**, not the answer. Once a subject has been synced onto the
instance, the subject's own title is what every page with no title of its own carries.

Only when there is exactly one subject. A workshop of several (§19) has no single name to borrow
and the instance's name is then the only thing that describes the whole of it, which is also the
case before any sync has run. `page.py:instance_title()` is those three lines, and it reads
`workshop_subjects` — the config the sync already writes from `project.name`, so nothing new is
stored and no re-sync is needed on an instance synced since §3.2b.

### 37.2 Where it applies

- `/workshop` and `/toolbox`: `page_title` was `get_config("ctf_name")` and is now the helper.
- The templates' fallback, `{{ page_title or Configs.ctf_name }}`, becomes
  `{{ page_title or workshop_title() }}` — the same function, exposed as a Jinja global in
  `load_page` so a view that renders without a `page_title` cannot drift from one that does.
- `<title>`: core's `base.html` renders `{{ title or Configs.ctf_name }}` and the workshop views
  never passed `title`, so every tab said the instance name. They pass it now, equal to the
  heading the page shows: a part page's tab reads *Partie 1 : Arbre de décision*, the index's
  reads the subject.

`base.html` itself is untouched — `CTFd/` stays pristine, and a default `title` injected through a
context processor would have given ToS and privacy the hero band `templates/page.html` deliberately
withholds from them.

### 37.3 Checked

On 9091, all three branches, by moving `workshop_subjects` and putting it back byte-exact: one
subject gives the subject title on `/workshop` and `/toolbox`, zero and two both fall back to
`ctf_name`. Both part pages render their own title in the tab and the heading. The staff-facing
uses of `Configs.ctf_name` (the login lead, the supervisor join lead, the staff footer) were left
alone: those answer "which instance am I on", which is the one place the box's own name is the
right answer.

## 38. A supervisor whose user name is their email (2026-09-23)

`/admin/users/new` lets an admin create `toto@domain.com` / `toto@domain.com` and then
`/admin/workshop/settings` promotes it. The settings page's own *Create a supervisor account*
form refused the same pair. Two ways to make the same account, two answers.

### 38.1 Why core bans it, and why that reason stops here

`account_errors()` copies core's register checks, one of which rejects any user name that parses
as an email address. The reason is login, not taste: `CTFd/auth.py:461` looks a name that parses
as an email up **by email**, not by name. So an account called `a@b.c` whose own address is
`x@y.z` can never be signed into by its name, and the string it answers to may belong to somebody
else's account.

Both failures need the two values to *differ*. When the name is the account's own email address
the login lookup lands on that very row, and no second account can hold the string either — the
uniqueness checks on name and on email both cover it. That is why core's own admin page accepts
the pair, and it is the exact case asked for.

### 38.2 The change

One condition: `validators.validate_email(name) and name.lower() != email_address.lower()`.
Compared case-insensitively because both callers lower the email and neither lowers the name, so
`Toto@Domain.com` typed in both fields is the same intent.

It lives in `account_errors()`, which `/supervisor/join` shares with the admin page, so the
self-serve form accepts it too. Leaving the two apart would have recreated, one level down, the
inconsistency this fixes.

The message changes with the rule: *An email address can be a user name only if it is the
account's own*, catalogue regenerated. The same pass retired « Forgot your password? », whose
link `templates/login.html` dropped a commit earlier: the catalogue had not been rebuilt since.

### 38.3 Checked

On 9091: the pair is created from `/admin/workshop/settings`, appears in the supervisor list, and
the account signs in **both** by user name and by email. An email-shaped name that is not the
account's own is still refused, in French. The test supervisor was deleted afterwards.

## 39. Switching the workshop off, without uninstalling it (2026-09-24)

An instance is not always running a workshop. Between two sessions, or when the box is reused
for an ordinary CTF, everything this plugin adds is in the way: `/` lands on a subject instead of
the board, the navbar leads to parts that are not there, and the admin bar carries eight entries
about a room nobody is in. The answer is a switch, not an uninstall: removing the plugin
directory would take the `quiz` challenge type with it and break every quiz already imported.

### 39.1 One key, default on

`workshop_enabled`, a CTFd config key. **Unset reads as on**, which is what every instance in the
field in fact is, so nothing changes until somebody presses the button. Flipped at
`/admin/workshop/plugin` — admins only, never `staff_only`: a supervisor runs the room, and
whether the room exists at all is not theirs to decide.

It rides CTFd's own config cache, so it propagates to every worker and every pod exactly the way
`ctf_name` does. No new failure mode, and nothing to restart.

### 39.2 The guard reads the routes off the app

One `before_request`, and the set it checks is computed rather than typed out: every blueprint
whose `import_name` is inside this package, minus the switch's own. Fourteen blueprints today,
and the fifteenth is covered the day it is written, with nothing to remember. The blueprint test
comes first so a core request never pays a config lookup to learn it is not ours.

404, not a redirect: the point is that the route is not there, which is what a plain CTFd looks
like.

Three surfaces the guard cannot reach, each handled where it lives:

- `landing.py` hangs its redirect on the **app**, not on a blueprint, so `/` and the post-login
  fallback check the switch themselves.
- The navbar drops Workshop, Toolbox and Supervision, and shows **Challenges to everyone** — off,
  the board is not a second way to the steps, it is the only page there is. It also grows the two
  entries the workshop deliberately drops, **Users** and **Teams**: a room of lycéens working
  through a subject has no use for a roster of who else is on the box, and a plain CTFd does.
  Core's own order and core's own visibility conditions, and the labels come from CTFd's
  catalogue, which already translates both.
- `jump_enabled()` returns False, which is what takes the Jump button off the login page. One
  function, because `login.html` already asked nothing else.

`assets/graph.js` ships with the theme and therefore keeps loading. `fetchGraph` now returns
`null` on a non-OK response and both callers treat that as nothing to draw, instead of throwing
inside a `MutationObserver` callback.

### 39.3 The admin bar, and the way back

`app.admin_plugin_menu_bar` becomes a `list` subclass that filters in `__iter__`. The admin theme
does `{% for menu in get_admin_plugin_menu_bar() %}` on whatever that attribute holds, so that is
the entire change and no core template moves. A subclass and not a property because
`register_admin_plugin_menu_bar` **appends** to this object — including for a plugin that loads
after this one, whose entries are matched by route prefix and never filtered.

Off, it keeps exactly one entry: `/admin/workshop/plugin`. That page states what the other state
looks like before anybody presses the button, because it is the only door back.

### 39.4 What stays on, deliberately

- **The Epitech theme**, in full: the three shell overrides and both stylesheets. Turning the
  workshop off is not a request for CTFd's own dark navbar back, and an instance that changed its
  face between sessions would be a different decision from the one asked for.
- **The `quiz` challenge type.** Removing it from `CHALLENGE_CLASSES` would make every quiz
  challenge already in the database raise a `KeyError` on the board — the same failure mode
  CTFd's missing user types have (§32). A disabled plugin must never cost an instance its data.
- **The content.** Challenges, solves, the authored Pages the sync created ("Parcours", the
  subject index) and every supervisor account, which stays an ordinary hidden user. They are the
  admin's to delete.

### 39.5 Checked

`scripts/toggle_check.py <base-url> <admin-pass>` is this feature's test suite, shaped like
`supervisor_check.py` and restoring whichever state it found. It walks ten routes in both
states, `/`, the board, the participant navbar, the admin bar and the login page, and asserts the
theme is still on with the plugin off. ALL GREEN on 9091.

Routes are matched by href and never by label: the participant shell renders in the reader's
language, and the first version of the check failed because « Atelier » is not "Workshop".

## 41. The emoji was the marker (2026-09-25)

The do-it panel — the boxed « Mise en application » that stops a participant answering
the questions before doing the step (§3.4c) — was found like this:

```python
_APPLY = re.compile(r"(<h[1-6][^>]*>\s*(?:<[^>]+>\s*)*🥸.*)\Z", re.S | re.I)
```

**A heading whose text started with 🥸.** The emoji was the marker.

### 41.1 Why that is worth a change on three repos

A marker nobody can see is a marker is a bad marker, in four ways that are not
aesthetic:

- it does not survive a copy-paste that drops the character, and nothing says why the
  panel vanished — there is no error, only an absence;
- an author cannot find a rule they have not been told about. Every other behaviour in
  this format is an explicit `ws:` mark you can grep for; this one was a glyph;
- it puts a rendering decision inside a title the participant reads, so the panel and
  the wording cannot be changed independently;
- and it makes the panel unobtainable without that exact character, which is a hard
  requirement to discover and an easy one to fail.

### 41.2 `<!-- ws:doit -->`, in the `ws:cue` family

```markdown
### 🥸 Mise en application
<!-- ws:doit -->

**Ton objectif :** ...
```

On its own line, right after the heading that opens the section. The panel still runs
from that heading to the end of the statement, with no closing marker. The heading's
wording is free and so is the emoji, which stays as decoration.

**Not a `type:`.** The §3.3 markers are node metadata: the parser consumes them to
build the tree, and they never reach the page. This is a rendering boundary *inside* a
step's body — exactly what `ws:cue` is — so it belongs to `MARKS`, which is what lets
it survive `WS_COMMENT` and arrive in the HTML at all. One line in the parser:
`MARKS = ("cue", "doit")`.

`ws-apply` becomes `ws-doit` throughout, in `highlight.py`, `page.py` and the CSS: the
authored name and the class the CSS paints should be the same word.

### 41.3 The case that produced broken HTML

Wrapping from the heading to the end of the document is fine when the mark is on a line
of its own. Written mid-sentence it is not: `<section>` opens inside a `<p>` and closes
after the `</p>`, and what the browser does to repair that is nobody's intent.

So a mark inside a paragraph that holds other text is **left exactly as written**. An
HTML comment renders nothing either way, so the cost of the misuse is a missing panel
rather than a damaged page. A paragraph holding nothing but the mark is a different
thing and is absorbed whole — that is what cmark produces for a mark inside a list item.

### 41.4 The transition is not free

The emoji rule is gone rather than deprecated, so **a subject that has not been
re-synced shows no panel**. That is the state it was in before the feature existed, and
it is fixed by a re-sync — but it means the image and the content move together:
deploy, then sync. Only the Pac-Man subject was using it, and it is migrated in the same
round (16 marks across the two parts).

### 41.5 Checked

Six shapes of input against `box_doit_section`, each asserted for both the panel and
balanced `<section>` tags: a heading above, a mark wrapped in its own paragraph, a mark
with no heading above, no mark at all, a mark mid-paragraph (no panel, untouched), and a
mark inside a list item (panel).

Then end to end on 9091: parser synced and `check_parser_sync.py` green, subject
re-synced (21 updated, 18 exercises), and the rendered part page carries
`class="ws-doit"` with the mark consumed — no `ws:doit` anywhere in the HTML, no
`ws-apply` left, sections balanced, and the emoji still in the heading where the author
put it.

---

## 42. French by default, on every deploy path (2026-09-29)

ctf-1000.epiboost.fr showed its interface in English. Nobody had changed it: `default_locale`
had never been set there. The one writer was `tools/provision.py setup`, which the Compose
instances of §22 go through and the k8s instances never do. Those are configured by
`PRESET_CONFIGS` in their jump-k3s overlay, and neither the overlays nor our
`deploy/k8s/overlay-example` carried the key. With no default, CTFd's `get_locale()` falls
through to `Accept-Language`: on the live site, `fr` got « S'identifier » and `en` or no header
got "Login". ctf-0001 and ctf-1001 behaved the same.

### 42.1 Decision: French, not the browser's language

Following the browser was considered, since it is what those instances were doing, and it
looks friendlier. It is not, for this platform:

- **The content is French whatever the browser says.** A Russian browser would get CTFd's
  chrome in Russian around instructions it cannot read either.
- **Our catalogue is `fr` only.** The same browser would get CTFd core in Russian, our strings
  falling back to their English msgids, and French content: three languages on one page.
- **Many lycéens run an English browser** (a phone or PC they set up themselves). They would get
  exactly the English-around-French look §29.4 was written to remove.

Nobody is locked in: `get_locale()` checks the account's own language first, so a participant
who wants another one picks it in /settings.

### 42.2 Where the default lives: a plugin migration

`plugins/workshop/migrations/3a6016a2732e_default_the_instance_to_french.py` inserts
`default_locale = fr` when the instance has no such row, then clears the config cache. The
plugin ships the French catalogue, so the plugin carries the default, and no deploy path can
forget it. `provision.py` stopped writing it, which also stops `setup` from resetting an admin's
choice on every run.

Two other places were rejected:

- **`CTFd.constants.setup.DEFAULTS`.** `_get_config` reports an empty value as missing, so the
  blank "auto-detect" choice in Admin → Config → Localization would silently read as French.
- **`set_config` in `load()`.** It runs on every boot of every worker, and it races itself on a
  fresh instance.

A migration runs once per instance and never again, so an admin's later choice, blank
included, stands. The cache clear matters on k8s: Redis survives a pod restart, and without the
clear the row said `fr` while the page stayed English until the memoized value expired.

`PRESET_CONFIGS` must not carry `default_locale`: a preset outranks the database, so it would
lock the admin setting for the instance's lifetime. The overlay template says so.

### 42.3 Rollout

No overlay changes. A k8s instance becomes French when the `kevin-cazal/CTFd` image picks up
this plugin revision and its pod restarts. Until then, Admin → Config → Localization →
Français does the same thing by hand, and the migration leaves that choice alone.

### 42.4 Checked

On a throwaway MariaDB and Redis stack, from the worktree:

- A fresh instance is French for `Accept-Language: en`, for `ru` and with no header. The ledger
  is at `3a6016a2732e`.
- A participant who sets `language=en` gets English, and anonymous visitors stay French.
- An admin who sets Localization to blank gets auto-detection back after a restart, and the
  migration does not run again.
- ctf-1000's state, simulated: no row, ledger one revision back, and the missing value memoized
  in Redis. With the cache clear disabled, the row became `fr` and the page stayed English.
  Restored, the page was French.

## 42. The other way in (2026-09-29)

Jump is the door to a workshop instance, and `/supervisor/join` is the door for the people
running the room. There was no door for a participant who is in the room but not in Jump: a
partner school, a visiting group, an afternoon where the usual way in is not available. The
answer had been an admin making accounts by hand.

CTFd's own `/register` is not it. It is one switch for the whole instance
(`registration_visibility`), it knows nothing about a code that can be rotated or revoked on its
own, and turning it on opens the instance to anybody who finds the URL.

### 42.1 Hidden is a requirement, not a side effect

Nothing participant-facing links to `/external/join` or names it — not the navbar, not the login
page, not an error message anywhere else. The address is half the secret and the code is the
other half, which decides three behaviours:

- switched off, or with no code, the route answers **404** and not a closed page: an instance not
  using this has to look like one that never heard of it;
- ten wrong codes from one address stop it answering that address for fifteen minutes, **also**
  with a 404, so running out of tries tells a prober nothing that "no such route" would not. A
  correct code clears the count, because a classroom is one address and somebody mistyping twice
  is not a prober;
- the only place the route is named is `/admin/workshop/external`, which is `admins_only`.

**The throttle is written out rather than decorated.** `@ratelimit` is a no-op on this fork —
`_ratelimit_check_and_increment` returns `None` (`357509b2`, "yolo: disable ratelimits") — so
decorating this route would have looked like a control and been nothing. A hidden door that
answers unlimited guesses is a door with a code and no lock. `/supervisor/join` still carries
that decorator and therefore still has no throttle; worth fixing, not fixed here.

### 42.2 The admin owns both halves

A stored code is not consent. The switch says whether the instance offers the door; the codes say
who may walk through it. Off by default, so an instance that has never been told about this has
no such route, and turning it off keeps the codes instead of forcing them to be re-issued.

**Several codes are live at once**, because several groups are. `RUN-EVENT-0929` and
`PAR-LYCEE-1234` admit people on the same afternoon. Codes are unique case-insensitively, since
that is how they are compared at the door — two differing only in case would be one code wearing
two labels, and the cohorts would be indistinguishable. `match_code` compares every candidate
even after a hit, so the time taken does not say which matched or how many exist.

### 42.3 The code is on the account, in a CTFd custom field

Not a table of this plugin's own. The field (`External code`, `public=False`, `editable=False`)
travels with the account through an export, shows on the account's own page, and needed no
migration to store one string. It is created the first time somebody actually uses the door: an
instance that never opens this should not grow a field in its user schema for a feature it does
not use.

`accounts_by_code()` reads the field every time rather than keeping a counter — a counter drifts
the first time somebody deletes an account from `/admin/users`, and this cannot. Codes that have
been retired still appear while they have accounts, which is the point: a cohort does not stop
existing because its code did.

**`/admin/users` cannot search it.** That listing filters on real columns of `users` only
(`CTFd/admin/users.py:22`, `Users.__mapper__.has_property(field)`). The first version of the page
linked to `/admin/users?field=…`, which would have been a dead end; the accounts are listed on
the page itself instead.

### 42.4 Revoke bans, it does not delete

Shutting a cohort out is a decision made in a hurry, and deleting takes their solves and their
history with them, irreversibly. Banning stops them signing in, clears their sessions, and is
undone from the same button. Deleting one account stays under `/admin/users`, where the
confirmation names the person. An account that has since become an admin or a supervisor is
skipped: a bulk action aimed at participants must not be able to lock out the room's staff.

### 42.5 Checked

`scripts/external_check.py <base-url> <admin-pass>`, ALL GREEN on 9091, restoring the switch, the
codes and every account it makes. It covers: either half missing is a 404 and the codes survive
being switched off; two codes admitting people at once, each account carrying its own in the
custom field; the account being refused by every staff and admin door while the workshop itself
opens; revoking one cohort without touching the other, and undoing it; retiring a code keeping
its people and admitting nobody new; a wrong code making no account and enough of them closing
the address; and six surfaces asserted **not** to name the route, against the one that should.

Two defects the suite found in its own first draft, both worth keeping in mind: it scraped every
`<code>` in the table and so could not tell a live code from a retired one — a test that cannot
tell them apart passes when retiring stops working; and it fills the throttle on purpose, so a
second run inside fifteen minutes now exits saying why instead of failing obscurely.

## 43. Two audiences on one instance (2026-09-29)

§42 put a second door on the instance. That immediately raised the question the door does not
answer: a visiting group's names and scores have no business on the scoreboard the Jump talents
read, and the reverse is just as true.

### 43.1 The rule is the code, not the door

**The audience of an account is the external code it carries**, or `""` for everybody else —
Jump, an admin creating an account by hand, a supervisor who joined with the staff code.
`RUN-EVENT-0929` sees `RUN-EVENT-0929`; `""` sees `""`. Two external cohorts do not see each
other either, and that is the same rule applied rather than a second rule bolted on.

Three audiences that are not a code:

- **staff** see everything. They are the people who have to answer "where is everyone", and the
  supervision pages are unfiltered by design (§32).
- **anonymous** is given `""`. A visitor on a public scoreboard has not signed in at all, and an
  external cohort is precisely the group we were asked to keep out of sight.
- **teams mode is not filtered**, deliberately. A scoreboard row is then a *team*, an audience is
  a property of a *user*, and a team with members from both cohorts has no correct answer. These
  instances run in users mode; a teams instance keeps the behaviour it had.

`split_applies()` short-circuits the whole thing when no account carries a code, so an instance
that never opened the second door pays one dictionary lookup and behaves exactly as before.

### 43.2 Brackets are a tab, not a wall

CTFd does have a notion of a divided scoreboard. `Brackets` annotate every row with
`bracket_id`/`bracket_name`, and `/api/v1/scoreboard` takes `?bracket_id=` — but the **response
still contains every row**, and the core theme renders them as nav pills the reader can click
"All" on. That separates a display; it does not keep one group's names out of another group's
browser.

There is no hook in `get_standings()`, `app.overridden_functions` covers only `export_ctf` and
`import_ctf`, and `CTFd/` stays pristine. So the wall is built in the plugin, in two hooks:

- **`before_request`** returns **404** — not 403 — for another cohort's account and everything
  hanging off it (`users.public`, `api.users_user_public`, and its `/solves`, `/fails`,
  `/awards`). 404 is the answer a deleted account gives, and says nothing about who else is on
  the instance.
- **`after_request`** filters the three list responses and **renumbers what is left**. A cohort
  that reads 4th, 7th and 9th is a cohort being told exactly how many people it cannot see.

`/scoreboard` and the score graph are Alpine components reading those APIs
(`themes/core/templates/scoreboard.html`), so filtering the API filters the page and no markup
moves.

### 43.3 The one page that is not an API

`/users` is rendered server-side and CTFd's view queries before the template runs, so there is
nothing to intercept. `templates/users/users.html` is therefore overridden — one word, a filter
on the loop — and `shell.py` gains its fourth entry. A page may show fewer than fifty rows as a
result; that is the intended cost of filtering after the query, and staff are unaffected because
`ws_visible` answers true for them on every row. *(Superseded by §50.2: with one audience per
session the cost stopped being small, and the query itself is now narrowed instead.)*

### 43.4 Checked

`scripts/audience_check.py <base-url> <admin-pass>`, ALL GREEN on 9091. It builds three accounts
— one with no code standing in for a Jump arrival, one in each of two external cohorts — gives
each a score worth hiding, and asks every listing and detail surface as each of them in turn.

**Each surface is asserted twice**, and the second assertion is the point: the other cohorts are
absent, *and the reader's own cohort is present*. A feature that hides things passes a careless
test by hiding everything, and a scoreboard that shows nobody would have sailed through a
one-sided check. It also asserts that staff still see all three, and that an instance with the
external accounts removed goes back to filtering nothing.

## 44. Nine entries on the admin bar (2026-09-29)

`register_admin_plugin_menu_bar` makes flat entries, and this plugin had grown nine of them —
Workshop plugin, External access, Feedback, Answers, Workshop stats, Workshop submissions,
Workshop mode, Sync content, Jump. They pushed CTFd's own **Config** off the end of the bar and
buried the two that actually get used during a session.

They fold into one **Workshop** dropdown, in the shape the admin theme already uses for its own
Pages and Submissions: `li.nav-item.dropdown`, a `dropdown-toggle` and a `dropdown-menu` of
`dropdown-item` links, Bootstrap 4's `data-toggle` like its neighbours.

### 44.1 Why in the browser and not in the template

The markup lives in `admin/base.html`, which also carries `{{ Plugins.scripts }}`, the nonce
island and every future upstream change to the admin shell. Owning it to group nine links is the
trade `shell.py` already refuses for the participant `base.html`: a large surface taken over for
a small gain, and an override that keeps serving our copy silently after an upgrade.

So `assets/admin-menu.js`, registered with `register_admin_plugin_script`. Every step is guarded:
if an upgrade moves any of it the entries simply stay flat, which is where they are today. The
file tidies the bar; it is not what makes the pages reachable.

Ours are found by `href` rather than by label — the labels are ours to rename, the routes are
what the blueprint registers. And **a single entry is left alone**: with the workshop switched
off (§39) only one remains, and a dropdown holding one item would be worse than the link it
replaced.

### 44.2 The bug only a browser could find

The first version read `first.parentNode` *after* the loop that removed every old `<li>`,
including `first`. On a detached node that is `null`, so the insert threw: **all nine entries
disappeared and nothing replaced them.**

Fetching the page would have proved nothing — the nine entries are in the markup either way,
since the fold happens client-side. `scripts/admin_menu_check.js` drives a real Chromium, signs
in and reads the bar as rendered, which is what caught it. It asserts the dropdown holds all
nine, that no workshop link is left at top level, that **Config is still on the bar**, that
clicking opens it and the items navigate, and that a bar with one entry is left as a plain link.

Two things the check had to learn about this instance: the Epitech login override renders
WTForms' `submit`, which is an `<input>` and not the `<button>` core uses; and `/admin/statistics`
polls, so `networkidle` never arrives and the wait has to be on the fold itself.

## 45. The name follows the subject to the door as well (2026-09-30)

§24 made `/workshop`, its parts and `/toolbox` carry the subject's name instead of the instance's.
It stopped there, deliberately: the login lead, the supervisor-join lead and the staff footer were
left on `Configs.ctf_name` on the reasoning that those answer *"which instance am I on"*.

That reasoning was wrong for the door. Somebody reading `/login` arrived **for the workshop**, not
for the box it is deployed in, and on production the box is called `CTF 1000`.

### 45.1 Why it looked fixed on the development instance

It did not. The development instance's `ctf_name` is `Pac-Man — IA du fantôme`, which somebody
typed; the subject's name is `IA du fantôme de Pac-Man`. Different words, different order. The
login page was showing `ctf_name` on both instances all along, and one of them happened to have a
value that looked right. Two instances, same code, same template, different config.

### 45.2 The `<title>` half, and why a context processor

The lead is one word in `workshop_login_layout.html`. The browser tab is not: core's `base.html`
renders `{{ title or Configs.ctf_name }}`, and most views pass no `title` — including
`auth.login`, which this plugin does not own and cannot hand an argument to.

So a **context processor**, supplying `title` for every render that does not already have one.
Two properties make it safe, and both are load-bearing:

- **Explicit wins.** `Flask.update_template_context` copies the original context, lets the
  processors update it, and then `context.update(orig_ctx)` puts the explicit values back on top.
  A part page still titles itself *Partie 1 : Arbre de décision*; an authored Page still titles
  itself *Parcours*. The processor is only ever the fallback.
- **Three endpoints are excluded**, because `templates/page.html` gates its brand band on
  `{% if title %}` (§36). An authored Page passes a title and gets a band. `/tos` and `/privacy`
  pass none and are meant to get none.

**`views.tos` and `views.privacy` are not `views.static_html`.** The first version of this excluded
only `static_html`, and would have given the terms and the privacy page a hero band titled after
the subject — the exact regression §24 refused a context processor to avoid. They are three
separate endpoints rendering the same template (`CTFd/views.py:367`, `:379`).

### 45.3 Checked

On 9091, with the subject synced: the talent door, the staff door and the external door all read
*IA du fantôme de Pac-Man* in the tab and in the panel; `/workshop` the same; `/workshop/atelier1`
still *Partie 1 : Arbre de décision* in both tab and heading, which is the proof that an explicit
title still wins; `/parcours` still *Parcours* with its band. `/tos`, enabled for the test and put
back, renders **no band** and falls back to `ctf_name` in the tab.

The navbar's logo `alt` and `aria-label` move too — they name the thing the logo links to. The
staff footer in `workshop_staff_base.html` stays on `ctf_name`: that one really is "which instance
am I on", and it is only ever read by somebody with an admin session.

## 47. An admin does the subject twice (2026-10-04)

An admin tests a subject by doing it, on the instance, with their own account. Once done it
cannot be tested again: every step is solved, every hint is open, the page opens on the closing
step. The ways back were to delete submissions one by one in the admin panel or to keep a second
account around.

**Reset my progress**, in the account menu, for admins only. One POST,
`/api/v1/workshop/progress/reset`, deletes the signed-in admin's solves, attempts, hint unlocks,
awards and ratings (the tables CTFd's own instance reset empties, filtered to one account) and
the code saved for the runtime.

- **Own account only.** The user id comes from the session and the endpoint takes none.
  Resetting a participant is a different act, with a different person confirming it, and core's
  user page already does it.
- **The runtime's saved work goes too** (§16). The first version kept it, on the reasoning that
  code is not progress. That was wrong for the purpose: the point is to see what somebody new
  sees, and somebody new does not open the editor on a finished game. The code lives in two
  places, so the reset has two halves: the endpoint deletes the row and answers with the names of
  its keys, and `reset.js` removes those keys from localStorage, with the owner mark, before the
  page reloads. Deleting only the row would be undone within seconds by the page's own save. A
  second browser left open elsewhere still holds a copy and will restore it.
- **In the account menu, not on the page.** The menu is on every page and is already where an
  admin finds the Admin Panel. A button beside the progress bar would be a destructive control
  in the one place a participant's eye rests, shown or not.
- **It asks first**, in the reader's language, and says what is not touched.

### 47.1 Checked

`scripts/reset_check.py` against pypong on 8080: an admin and a participant each given a solve and
a failed attempt; the participant refused by the endpoint and shown no entry; a POST without the
CSRF nonce changing nothing; after the reset the admin at zero, their saved runtime keys gone and
named in the answer, and the participant untouched, saved work included. In a browser, with TIC-80
open: a marker written into the runtime's cart key and saved to the server, the reset pressed, and
after the reload the key gone from localStorage, the server row empty, and neither brought back by
reopening the runtime.

## 48. What a runtime is when it starts (2026-10-05)

tic80-web-editor grew a third panel, a Lua REPL. PyPong is written in Python, so a Lua prompt
under the editor is a second language on the screen of somebody learning their first. A subject
has to be able to choose the REPL, or to have none.

### 48.1 Why not `init`

`runtime.params` already travels from `subject.yaml` to the runtime (§19.2), in the `init`
message. That message answers `ready`, so it arrives after the runtime has drawn itself: the REPL
panel would appear, start downloading its interpreter, and be taken away. For Python that
interpreter is several megabytes.

So the option goes where a web app can read it from its first line: the address.
`/runtime/tic80/<version>/?repl=off`. It is also how somebody opens the editor on its own with
no platform around it, which keeps the rule that a runtime works standalone.

### 48.2 An allowlist, not "forward the params"

`params` carries the token secret (§21). So `runtime_options.py` names, per runtime, the options
that may go in an address and the values each takes; everything else stays in `init`. A value
nobody recognises is dropped and logged, and the runtime keeps its default: a typo in a subject
must not produce an address the runtime has to guess at.

YAML 1.1 reads a bare `off`, `no` or `false` as a boolean, and that is what an author writes to
turn something off. The option is normalised from what YAML made of it.

### 48.3 Where it is applied

`declared_runtime()` builds `src` with the options in it, and keeps `base_src` beside it.
`_runtime_for` (a workshop of several subjects, §19.2) rebuilds the address from that subject's
params. The pane and the popped-out window (§27) both read `src`, so they open the same thing.

### 48.4 The runtime's half

tic80-web-editor_runtime reads `?repl=` once at start-up: `lua` (default), `py`, `js`, `off`. It
vendors every repl_runtime route instead of the Lua-only archive, since the language is no longer
known at build time. A layout saved in localStorage by a page with another setting is
reconciled: the panel is removed when the REPL is off, retitled when the language changed.

### 48.5 Checked

`scripts/runtime_options_check.py`, no instance needed: every spelling of off, the three
languages and their long names, a runtime that takes no option, the secret never reaching the
address, an unknown value dropped, an address that already has a query. On 8080 with pypong at
`repl: off` and runtime `5291129`: the frame opens with `?repl=off` and shows two panels.

## 49. The admin has the codes, so the admin may skip them (2026-10-05)

An admin tests a subject by doing it (§47). On an instructor-led instance every exercise asks for
the code the instructor reads out, and the instructor is the admin: to get past a step they open
the answer sheet (§23) in a second tab, copy six characters, come back, and do it again for the
next step.

A code step now shows an admin one more button beside « Submit »: **Skip validation code**.

- **Same render.** The field, the button and the note are what a participant sees. The first idea,
  switching the admin to the self-serve « Mark as done » button, would have had them test a page
  the room never sees.
- **The server decides.** The button sends `skip_code: true` with the attempt. `quiz.py` honours
  it when `is_admin()` and ignores it otherwise: a participant who sends the flag by hand has
  their code compared as usual. A field of its own, not a magic submission string, so nothing a
  participant types in the box can mean "skip".
- **It is a real solve.** Points, unlocking and the Jump outbox behave as for any solve, because
  the point is to see what comes next. The submission is recorded as
  `(admin: validation code skipped)`, so the submissions list says how the step was validated.
  « Reset my progress » (§47) removes it with the rest.
- **Only the instructor's code.** A quiz, a flag or a token is an answer to find, not a permission
  to give. Skipping those is a different feature and nobody asked for it.
- **Not for supervisors** (§32). They can read the codes; validating steps on their own account
  is not what the tier is for.

### 49.1 Checked

`scripts/skip_code_check.py` against pypong on 8080, instructor-led: the admin's page carries the
button on a code step and a participant's does not; a participant sending `skip_code` is told
« Incorrect » and has no solve; the admin sending it is solved, with the marker as the recorded
submission; a wrong code from the admin without the flag is still refused.


## 50. Sessions inside a shared instance (2026-10-08)

§10 put one instance behind one session. The instances Jump feeds do not work that way. There are
three uses, and each serves several events over the instance's life:

1. **A campus's one-off events.** A campus asks for a Coding Club on a theme for a date; the
   subject is deployed on a free instance a week before, and a week after the instance is free
   again for that campus's next request.
2. **Epitech Academy's own events**, the camps and the stage. Their periods are known, so one
   instance carries every camp of the season and the stage, announced to every campus.
3. **Flagship subjects** (pypong, the CTF). Always up, one instance each; a campus with a Coding
   Club and no particular theme picks one of them.

So one scoreboard ended up holding every room that ever passed through, and the supervision pages
counted all of them. Two things follow, and this section
is both. A talent should be ranked among the people in the room with them. And a minor erased in
Jump kept their first name and initial on a public scoreboard for as long as the instance lived,
since nothing told the instance.

### 50.1 The cohort is the Jump session, not the city

The first idea was a `city` field, then a CTFd bracket per city. On a flagship instance, or a
campus instance passed from one request to the next, a city bracket holds every Coding Club that
campus ever ran, which is the mixing being fixed. The key is the **Jump session**: the event the
talent entered from, which is the Salesforce campaign. The campus stays, as a second level that
only the staff read.

Scoping by event is a product choice, not a law. Seeing other campuses and earlier rooms has its
own appeal: a target to beat, and a beginner who sees they are not the only one struggling.
Epitech Academy's default is the other one, the room's own moment, and that is what this
implements. The count of people who solved a step stays the instance's (50.2), which keeps the
"not the only one" half. Switching the scoreboard off altogether, leaving the XP on Jump as the only
score a talent sees, needs no code: it is `scoreboard: false` in `deploy/instances.yaml`, for
every instance or for one, which `tools/provision.py` applies as `score_visibility = hidden`.

The ticket carries it, as four optional claims: `session` and `campus` (Jump's event and campus
ids) and a label for each (an event name with its date, a campus name). All four or none: a
session without its campus would file an account no staff filter can reach, so a partial set is
refused, and a ticket carrying none (an older Jump) is still accepted. `verify_ticket` already read
claims with `.get` and let an unknown one through, so the two repositories could ship in either
order.

`file_session` records one `workshop_jump_session` row per `(kid, session)` (keyed on the `kid`
for the same reason links are: a dev and a production Jump share an instance, and their event ids
are unrelated) and points the account's link at it, **once**. Jump sends the event the talent's
participation was pinned to on first entry, which is also the event their XP is attributed to, so
a talent who comes back through a later Coding Club stays in the room they started in on both
sides. Moving them would put somebody with every step already solved at the top of a room they
were never in. A session row is written only by the entries that name it: they refresh its labels,
because an event can be renamed, and its keys (the session and its campus) are set once and never
move, since a session moved to another campus would carry its accounts into another campus's staff
scope. A filed talent's ticket for some other session records nothing, so the staff picker never
lists a room with nobody in it.

*Superseded by §51.4.* Once Jump pinned per content rather than per instance, filing once kept a
regular of the season's instance in the first camp's room for every camp after it. The link now
follows the session the ticket names, and the picker leaves out a room nobody is filed in.

### 50.2 No brackets, for the reason §43 already gave

A bracket per session was the obvious mechanism and is not used. §43.2 measured it: the response
still carries every row and the theme renders the brackets as pills the reader can click "All" on.
A tab, not a wall. On top of that a bracket's name is public (`/api/v1/brackets`, every profile),
and a session label beside a first name and an initial identifies a minor more than either does
alone.

`audience.py` is the wall, and a session is one more kind of audience. An account's audience is
its external code, else its session, else the default; each sees its own and nothing else. The
keys became tagged tuples (`("code", …)`, `("session", id)`, `DEFAULT`), because a code is any text
an admin typed and nothing could guarantee it never spells a session id. An anonymous visitor gets
the default audience, which now holds no Jump talent who has entered since this shipped.

One surface joins the filtered lists: a step's solver list (`/api/v1/challenges/<id>/solves`),
which names accounts. The solve **count** on a step stays the instance's: "47 people have already
done this one" is encouragement and names nobody. That split is what reconciles the two halves of
the original request, being ranked among one's own room while seeing that others have passed
before.

**Filtering after the cut stops being a small cost.** §43 filtered every list on its way out and
accepted that a page could come back short: with two cohorts, a page of fifty lost a few rows.
With one audience per session, on an instance that has served a season of rooms, a room is a small
share of every list, and two lists are cut before they are filtered. The score graph reads
`/scoreboard/top/10`, which core cuts to the instance's top ten, so a room saw whichever of its own
made that ten, often nobody. `/users` and `/api/v1/users` are pages of fifty, so a talent paged
through screens that were mostly other rooms' blanks. Both are now cut after the filter, each the
way its cache allows:

- **The user lists** have their own query narrowed before it runs: a `do_orm_execute` listener adds
  `with_loader_criteria(Users, <the reader's audience>)` on those two endpoints only, so core's
  view, its search and its pagination run unchanged on the reader's own accounts. The
  `users/users.html` override §43.3 added is gone with the problem it worked around.
- **The score graph** is rebuilt from the full standings. Narrowing its query is not an option:
  `get_standings()` is memoized on its arguments, so a narrowed ranking would be stored under the
  instance's key and served to every room. The full list is memoized already, the room's top ten
  is taken from it, and the rows are built the way core's `get_scoreboard_detail` builds them, a
  copy noted in the README's porting notes. The full scoreboard and a step's solver list stay
  filtered on the way out: neither is cut, so filtering them loses nothing.

### 50.3 The supervision pages take a scope

`scope.py` owns the one population the four pages count: participants only (no admin, no hidden
account, the §32 rule), and, when a supervisor has picked a campus and optionally one of its
sessions, only the accounts filed under it. `per_challenge` is the per-step count the three
reports share. Moving `feedback.py` and the answer sheet's solver counts onto it fixed two
inconsistencies on the way: both counted every account, a supervisor's or an admin's test ratings
and solves included, which the other pages had never done.

The choice is made once, with a picker at the top of each page, and kept in the Flask session, so
every page, link and CSV export follows it without carrying a query string. A stored scope that no
longer names a room somebody is filed in falls back to the campus, and a campus with none to the
whole instance, rather than filtering on nothing and reading as an empty room. A room emptied
since it was picked (§51.4) falls back the same way, so the picker can always name the scope.

A campus is a Jump's campus, named `<kid>/<campus>`: sessions are keyed on the `kid` (50.1)
because a development and a production Jump on one instance have unrelated ids, and their campus
ids are just as unrelated. Two Jumps that both call a campus `1` are two campuses in the picker,
which names the key id beside the campus only when the instance has heard from more than one Jump.

### 50.4 Erasure: the instance asks, Jump answers

Jump erases a talent from two places (an inactivity sweep and a fulfilled deletion request) and
holds no outbox. A call from either to every instance would be lost whenever an instance is down,
and an instance is up from a few weeks to for good. So the direction is reversed: once an hour, and at start-up, the
drainer thread asks each configured Jump which of its linked talents it has erased
(`POST /api/workshops/erasures`, `{"talentIds": [...]}` in batches of 500, signed exactly like a
progress callback), and deletes those accounts. Jump answers from `Talent.anonymizedAt`, a column
added for this purpose, so the answer is as true on the hundredth question as on the first, and an
instance that was off for a month catches up on its next pass.

**Only on proof.** Jump returns an id only when the talent carries the erasure; an id it does not
know is absent, never "erased". A development Jump re-seeded under an instance that still holds its
old accounts would otherwise empty it. The plugin also ignores any id in the answer it did not ask
about.

A key id that has left the configuration falls under the same rule. The question is signed with
that Jump's secret, which went with it, so its accounts cannot be asked about and are never
deleted. That is right, and it is also how a minor's first name stays on an instance for good
without anybody having decided it: so every pass counts those accounts under `unverifiable` in its
report and its log line, and `/admin/workshop/jump` names the key ids and how many accounts each
still holds. Refusing to remove such a key was the alternative, and is rejected: retiring a
development origin is a supported operation (its queued events are dropped on purpose,
`jumpqueue.py` `send_one`).

`accounts.py` is the one deletion, shared with the supervisor delete (§32.3): core's six tables,
then the user, with ratings and this plugin's rows cascading. `POST /api/v1/workshop/jump/erasures`
(admins) runs a pass immediately, for an admin who has just fulfilled a request and for the check
script. A pass in which some Jump did not answer is a 502 with `success: false` and the report
still attached: the admin asked for erasures to be applied, and some may not have been.

### 50.5 A new subject is a new slug

*Retired by §51: the slug names the host and the content names the activity, so a rotation keeps
its slug. Kept below as the stopgap it was.*

Uses 1 and 2 put a new subject on an instance that already served another. Jump keys an
activity's participation and its XP grant on the instance's slug, "once per talent, for life"
(Jump's `Workshop_Instance.slug`, and `workshopGrantSourceId`). A talent who did subject X on an
instance and later does subject Y on the same instance under the same slug would see Y's progress
replace X's XP, and stay pinned to X's event. So **a rotation takes a new slug**, and a new
activity declared in Jump (`write_workshop_instance`). Whether the retired subject's accounts are
cleared is the instance's own decision; left in place, the sessions still keep each room to itself
and the erasure pass still covers them.

The slug is written to `workshop_jump_instance` by two paths, and the rule has to sit on both. In
production it is the slug field of `/admin/workshop/jump`, which is where an operator rotating an
instance actually is, so the rule is one line beside that field: name the slug after the content
synced here, which makes a new content a new slug without anyone having to remember a rotation. In
development and validation it is `jump_slug:` in `deploy/instances.yaml`, which
`tools/provision.py` writes; left unset it is the instance's name, which is exactly what does not
change on a rotation, so a rotated instance sets it explicitly.

Stated, not enforced. The instance cannot tell a rotation from a re-sync of the same subject with
new content, and a refusal on the wrong one would block an ordinary sync.

**Provisional.** A manual rule will be forgotten, and the defect it works around is Jump's: the
activity should be keyed on the content an instance serves, not on the instance. That fix is
Manta-Epitech-Academy/jump#395, which takes the content's identity from this plugin (the
`workshop.slug`, else the `project.slug`, both already declared by the content convention) and
retires this section on both sides once it ships.

### 50.6 Rejected

- **A city field, or a bracket per city.** Mixes every promotion of a campus (50.1).
- **CTFd brackets per session.** A tab, not a wall, and a public label (50.2).
- **Moving an account to the session of its latest entry.** Disagrees with where Jump attributes
  the XP, and drops a finished talent into another room's ranking. *Reversed by §51.4*, once
  Jump attributes the XP per content: the session then changes only with the content.
- **Jump pushing erasures.** No outbox on the Jump side, two erasure paths to wire, and every miss
  silent. The pull needs neither.
- **Deleting accounts Jump does not know.** Turns a re-seed or a misconfigured key into a wipe.

### 50.7 Checked

`scripts/jump_check.py` on a fresh local instance, ALL GREEN:

- **Tickets and filing.** A half session is refused and creates nothing. Two sessions give two
  session rows. Coming back under another session does not move the account and records no row for
  that session. A renamed session takes its new label and keeps its campus.
- **What a room sees.** Each session sees its own account in `/api/v1/users` and gets a 404 on the
  other's. Behind fifty older accounts, page 1 of `/users` and of `/api/v1/users` is the room, with
  the room's page count. The score graph's top one is the room's own best while another room
  outscores it. A step's solver list names the room only, and its solve count stays the instance's.
- **The staff scope.** The answer sheet narrows to a session, then the campus, then the whole
  instance, and the choice follows to the stats page. The submissions and feedback pages follow it
  too. A second Jump's campus with the same id is a campus of its own, named with its key id. A
  session of another campus falls back to the campus, and an unknown campus to the whole instance.
- **Erasure.** The question reaches the contract's path, signed over the exact bytes, and deletes
  the one account the sink names and nothing else. An answer naming nobody deletes nobody. A Jump
  that answers 503 deletes nobody, and the manual pass answers 502. A retired key's accounts are
  counted as unverifiable, kept, and named on the settings page.

Each check added after the first review was run against the code before its fix, and fails there.
`scripts/audience_check.py` and `scripts/supervisor_check.py` are still green on the same
instance. Revision `8b3e6f1d9a24` was replayed on an instance rolled back to `3a6016a2732e` and
recreated the column, its index and its named foreign key.

### 50.8 Not verified

- Against a real Jump: the Jump side is covered by its own integration tests
  (`workshopErasures`, `workshopSession`), and the two have not yet run against each other. The
  claim types do agree on paper: Jump's `WorkshopTicketClaims` types all four session claims as
  strings (`frontend/src/lib/server/workshops/ticket.ts`), which is what `verify_ticket` requires.

## 51. The content is the activity (2026-10-08)

§50.5 left a rule nobody would keep. Jump keyed a talent's participation and XP grant on the
instance's slug, "once per talent, for life", but uses 1 and 2 of §50 move an instance from one
content to the next. Keyed on the host, a regular's second camp on the season's instance replaced
the first camp's XP, stayed pinned to the first camp's event and budget, and renaming the card for
the new content renamed every past line of their history. "A rotation takes a new slug" is a
manual step, and production sets the slug by hand in the admin page, so it would be forgotten.

The fix is on Jump's side (Manta-Epitech-Academy/jump#395): `Workshop_Instance` is the host,
`Workshop_Activity` the content it serves, and everything a talent keeps is filed under the
activity. What this plugin owes Jump is the name of that content, and three consequences.

### 51.1 The content's name

The content convention already declares it: a lone subject's `project.slug`, a composed workshop's
`workshop.slug`. Both syncs now write it to `workshop_content`, through `write_instance_config`,
the one call they share. A plain string, read back with `str()` like the slug, since `get_config`
turns an all-digit value into an `int`.

`workshop.slug` was declared and never read. It is now required: a manifest without it is refused
rather than defaulted to the starter's `project.slug`, which would make the composition and that
subject alone one activity on Jump, and pay the one for the other.

The key is the deployed content, not each subject. A camp composing three subjects has one grant
on Jump and is one card, and Jump shows one line per activity in the talent's history.
Keyed per subject, a camp would be three lines, and the grant would have to be split or paid three
times. (This section first said "budget": Jump then paid a per-event duration. Since §57 the grant
is the points of the content's steps.) The accepted cost: a subject shared by two successive workshops pays again under the second.

### 51.2 The callback names it

`build_payload` adds `contentSlug`, read at send time like the counters. After a rotation the
previous content's steps are hidden (`hide_strangers`, #51), so the counters describe the current
content, and the name has to as well. Capturing the content on the `JumpEvent` row at enqueue time
was considered and buys nothing: the old content's steps are hidden, so its progress could not be
recounted anyway.

It is left out, not sent empty, on an instance no sync has recorded a content on. Jump requires
it, and refuses a report without one with a 400: the row backs off, ends `failed` with its Send
again button, and is rebuilt at send time, so a re-sync and a resend deliver it. Jump credits a
report only when the content it names is an activity this very host serves.

### 51.3 The ticket names it

An optional `content` claim names the content the talent meant to enter. `verify_ticket` refuses
one naming another content, or naming any on an instance with none recorded, before any account
exists. The `aud` names the host, which a rotation keeps, so on its own it cannot tell a Jump
activity still pointing at a host that has moved on. Without this check the talent would work
through a content whose progress Jump files nowhere. A ticket without the claim, from an older
Jump, is accepted.

### 51.4 The session follows the ticket

`file_session` used to file a link once (§50.1). With Jump pinning per content, the session it
names changes only when the instance has moved on to another content and the talent came back for
it, which is exactly when the room should change. So the link follows the session the ticket
names. Against a Jump still pinning per instance nothing changes, since that Jump never names a
second session. The room left behind keeps its row, and `scope.picker` lists only rooms somebody
is filed in.

### 51.5 Deploy order

1. This plugin on every instance. It is safe against an older Jump: the extra callback key is
   ignored, and the content check only runs when the ticket carries the claim.
2. Workshop > Sync once on each instance, so it records its content. The admin page warns until
   it does.
3. Jump.

A Jump deployed first fails visibly, never in silence: reports answer 400 and wait in the outbox,
and entries are not refused, since an older plugin ignores the claim.

### 51.6 Rejected

- **A new slug per rotation.** §50.5, retired: a manual step on the side that is configured by hand.
- **A key per subject.** Several lines for one card, and one budget paid several times (51.1).
- **Capturing the content at enqueue.** Nothing to recount for a hidden content (51.2).
- **A fallback in Jump for a report without a content.** It would have to guess, and a guess is
  the bug.

### 51.7 Checked

`scripts/jump_check.py` on a fresh local instance with one `ack` step, ALL GREEN, adding:

- **Tickets.** A content this instance does not serve, or an empty one, is refused, and a ticket
  for another content creates no account. The content synced here is accepted. With none recorded,
  a ticket naming one is refused, and one naming none is accepted.
- **Callback.** The payload carries `contentSlug`, equal to the content synced here.
- **Sessions.** Coming back under another session moves the account there, and a ticket naming
  the first one moves it back to the same row. A new session records its room with the talent in
  it, and the room left behind, now empty, leaves the picker. A scope still saved on that room
  falls back to its campus.

`scripts/audience_check.py` and `scripts/supervisor_check.py` are still green on the same instance.

### 51.8 Not verified

- The two syncs writing `workshop_content`: no subject repository was at hand locally, so the
  three lines in `write_instance_config` and its two call sites are read, not run.
- That every `workshop.yaml` in use carries `workshop.slug`. One that does not is now refused by
  the sync, loudly.
- That the callback's absence of `contentSlug` on a never-synced instance reaches Jump as a 400
  end to end: covered on each side (`jump_check.py` here, Jump's callback integration test), not
  against each other.

### 51.9 Open

- Is one content ever served by two instances at the same time? Jump puts the host on the
  activity, one host at a time. If it happens, the host moves to the event's link on Jump's side.
- CTFd's scoreboard sums every solve, hidden challenges included (`get_standings`), so a regular
  who comes back after a rotation leads the new room on the old content's points. Separate from
  this section.

## 52. The address a talent clicks and the address the server posts to (2026-10-13)

In production no PyPong step reached Jump. The outbox on `/admin/workshop/jump` held every row as
`pending` with `HTTP 403: <title>Just a moment...</title>`: Cloudflare's bot challenge, answered to
the instance's own POST to `https://jump.epiboost.fr/api/workshops/callback`. A talent's browser
crosses that edge without trouble; a server in a datacenter is exactly what it is built to stop. An
exemption for the server's IP was tried at the edge and did not hold.

The instances run in the same cluster as Jump, and the Salesforce worker already reaches Jump at
`http://jump-sk-service.jump-prod.svc.cluster.local:3030`. Pointing the key's `origin` there makes
the callbacks work, and was done by hand on the production instances, but `origin` has three readers
and that address suits only one of them:

| Reader | Where | Needs |
| --- | --- | --- |
| This server: the progress callback, the erasure question | `jumpqueue.py` `_signed_post` | an address the pod resolves |
| A talent's browser: "Continue with Jump" on the login page, and the redirect from the front door (§53) | `templates/login.html`, `landing.py` | the public address |
| An admin's shell: the declaration calls and the API reference link | `jump.py` `jump_declarations` | the public address |

With the cluster address in `origin`, the login page sends a talent to a name no browser resolves.

### 52.1 Two addresses, one of them optional

A key is `{origin, server_origin?, secret, label}`. `origin` stays Jump's public address, and keeps
every reader it had except one: this server's own calls go to `server_origin`, and to `origin` when
it is empty. `server_origin()` in `jump.py` is the one place that says so. The settings page shows
it as "Server address", beside the origin; `provision.py` accepts it in `deploy/instances.yaml`;
none of the instances there sets it, since they sit outside the cluster and the public address is
the only one they have.

Optional rather than required, so a stored configuration means what it meant before, with no
migration, and an instance outside the cluster has nothing to fill in.

**The Service speaks plain http, and one answer leans on that.** A progress report is signed, so
nothing between the pod and the Service can forge or alter one. Jump's answer to the erasure
question is not signed, and it decides which accounts this instance deletes (`erased_among`): on
the public origin TLS vouched for it, on the server address only the cluster's own network does.
The damage is bounded to the ids this instance asked about, and whatever could answer in Jump's
place already holds a pod in the cluster, from where it can do worse. Signing the answer would
close the gap at the price of a contract change on both sides (§31.1), and is not done.

### 52.2 A redirect is an answer

`requests.post` follows redirects, and a 301 or a 302 turns the POST into a GET on wherever it
points. Measured: `https://epiboost.fr`, the `jump-prod` origin `deploy/instances.yaml` carried
until this change, answers 301 to `https://epitech.eu/`, which answers the GET with a 200. The
outbox would have marked every row sent, and the XP would have gone nowhere with nothing on the page
to say so: the one failure §31.5 built the outbox to prevent. Jump answers its own routes directly,
so a redirect only ever means the address is wrong. `_signed_post` no longer follows one, and the
row keeps `HTTP 301 to <Location>` as its error. The origins in `deploy/instances.yaml` are
corrected to the two Jumps that answer (`https://jump.epiboost.fr`, `https://jump-dev.epiboost.eu`).

### 52.3 Verified

`scripts/jump_check.py` configures key A with a public origin that resolves nowhere and the sink as
its server address, and key B with the sink as its origin and no server address:

- the login page links each key to its public origin and never to a server address;
- the declaration calls are built from the public origin, once per key;
- A's progress and erasure questions reach the sink, which they could only do through its server
  address; B's reach it through the fallback;
- the form refuses a server address that is not an origin, stores a valid one beside the origin with
  the secret kept, and stores nothing for a blank one;
- with the sink answering 301, a resent row stays `pending` with `HTTP 301 to /elsewhere`, the
  redirect target is never fetched, and the row goes out once the sink answers again.

### 52.4 Rejected

- **More rules at the edge.** One was tried and did not hold, and a bot filter tuned for browsers
  has no business on a call between two services of one cluster.
- **The cluster address in `origin`.** It fixes the callback and breaks the talent's way back to
  Jump.
- **Deriving one address from the other.** They are independent facts: which name resolves inside
  the cluster says nothing about which one resolves in a browser.

## 53. The front door belongs to Jump (2026-10-14)

*Taken back by §62 (2026-11-10): no page sends a visitor to Jump any more. What §53.2 says about
the doors a password opens still holds.*

Where Jump is the way in, a talent who reached an instance by its address (a URL a campus shared, a
bookmark, a session that expired) used to read two pages before the activity: the instance's index,
which restated what the activity is, and the talent door of `/login`, whose one button sent them to
Jump anyway. Jump's PO asked that neither exist for a talent: the copy that presents an activity is
written once, on Jump (its hero, authored over Jump's API), and signing in happens on Jump. Every
page here that did either was one more page to keep in step and one more step between a talent and
the activity.

### 53.1 The rule

**Jump is the only way in** when a Jump door is configured (`jump_enabled()`) and the instance offers
no registration of its own, neither core's form (`registration_visible()`) nor Major League Cyber's
(`mlc_registration()`, which core's `registration_visible()` reads as closed):
`jump_is_the_way_in()` in `jump.py`.
Then `landing.py` sends an anonymous GET:

- from `/` to Jump, or, when the instance answers to several Jumps, to the talent door, which is the
  choice between them;
- from the talent door of `/login` to Jump, when there is one Jump to go to.

"The Jump" is `talent_door()`: the one key's public `origin`, never its server address (§52), and
`None` when there are several keys. With several, choosing one would send the other Jump's talents to
the wrong door, the reason the talent door has drawn one button per key since it exists, so the
choice stays drawn. Every instance in `deploy/instances.yaml` answers to both Jumps for demos, and
keeps it; a production instance answers to production's alone, and sends its talents straight on.

The predicate is read off configuration every instance already has, not off a setting of its own.
An instance that lets people register (self-serve, instructor-led with a code, §25) serves
participants who never went through Jump: its front door and its talent door are theirs, and stay
exactly as they were. On the cluster, `PRESET_CONFIGS` sets `registration_visibility: private`, so
the rule holds there without anybody provisioning anything.

### 53.2 Every door a password opens stays

Admins, mentors and the emergency local accounts sign in with a password, and all of it stays:

- the staff form, `/login?staff=1`, and every case `login_is_staff()` already opened it on (a POST, a
  failed attempt being re-rendered, an admin page in `next`);
- core's bare `/admin`, which redirects to `auth.login` with no `next`. It used to land on the talent
  door, one click from the form, and was left alone on purpose (`login_is_staff()` said why). Now
  that the talent door can send a visitor on to Jump, `landing.py` sends an anonymous `/admin` to
  the staff form itself. Still with no `next`: a supervisor is staff without being an admin, and
  core's `/admin` sends a signed-in non-admin back to the login page, so `next=/admin` would turn
  their sign-in into a loop. Without it, everybody lands where any sign-in lands;
- the supervisor join and the external join. The external join's link to sign in pointed at the bare
  `/login` and now names the staff form, the door an external account opens;
- `/jump/enter`, which never showed a page.

Switched off (§39), CTFd is CTFd again: every hook reads the switch, since `guard_routes` only covers
the plugin's blueprints.

### 53.3 What it costs

- **Logging out lands on Jump.** Core's logout redirects to `/`, which an anonymous visitor now
  leaves. A talent belongs there; an admin who logs out ends up on Jump's login too. Nothing tells
  who logged out once the session is cleared, and an admin signs in again from `/login?staff=1` or
  `/admin`, so it is accepted rather than worked around.
- **`next` is not carried to Jump.** A talent whose session expired on `/workshop` is sent to Jump
  and comes back through the activity on their home, which `/jump/enter` drops on the workshop
  anyway.
- **The external join's sign-in link opens the staff form**, whose line says it is the staff area.
  An external participant reads one line meant for staff; that was already the door their password
  opened, one click further.
- **A password account that is not staff has no door drawn for it any more.** An external
  participant who logs out, or whose session expires on `/workshop`, is sent to Jump, which has no
  account for them; so is a supervisor whose session expires on a page outside `/admin`. The talent
  door used to be one "Staff sign-in" click from their form. Their way back is the staff form,
  `/login?staff=1`, which the external and supervisor joins link to while they are open and which a
  bare `/admin` opens too. Telling them apart from a talent would need the session that just ended,
  the same reason logging out is accepted above.

### 53.4 Verified

`scripts/jump_check.py`, with registration closed:

- with two keys, `/` answers 302 to `/login`, which is drawn;
- with one key, `/`, `/login` and `/login?next=%2Fworkshop` answer 302 to the key's public origin;
- `/login?staff=1` is the form, a bare `/admin` answers 302 to `/login?staff=1`, and an admin page
  bounced to the login opens on the staff form;
- with registration open, `/` and `/login` answer 200 as before;
- switched off, `/` and `/login` answer 200 and a bare `/admin` goes to core's bare `/login`.

The check scripts read their CSRF nonce from `/login?staff=1` rather than the bare `/login`: the
staff form is the door their password sign-ins use, and it is the one that never sends anybody away.

## 55. A supervisor is told where their door is (2026-10-14)

§53.3 accepted a cost: a password account that is not staff-by-URL has no door drawn for it once
`/` and the bare `/login` send everybody to Jump. A supervisor is such an account. Jump has no
account for them, so a supervisor whose session expires, or who logs out, lands on Jump's login and
cannot get back in from there. Their door is the staff form, `/login?staff=1`, and nothing told
them so.

Two places say it now, both with the address the browser opened the page at (see below):

- **The join page** (`/supervisor/join`), under its lead: this creates a local supervisor account,
  not a Jump one, and the address to sign in again. Translated like the rest of that page, since the
  person reading it has not signed in yet.
- **The statistics page, once**, right after joining (`staff.py` redirects with `joined=1`). The
  join page is read before the address matters; it matters after a logout, days later, so the
  reminder sits on the first page they land on and asks them to bookmark it. English, like every
  staff page. Never shown to an admin, who knows where the staff form is.

Neither mentions `/admin`: a supervisor is not an admin, even though a bare `/admin` opens the same
form (§53.2).

`scripts/supervisor_check.py` checks both: the absolute address on the join page, the reminder
once and not on the next visit, no `/admin` in it, and no reminder for an admin.

**The address comes from the browser, not the server** (fixed after #60 merged). The first version
built it with `url_for(..., _external=True)`. On the cluster the tunnel hands the server
`http://ctf-NNNN…`, so the page told a supervisor to bookmark an address they cannot open
(docs/DEPLOY.md, "Things that will bite"). The link is now relative, which the browser always
resolves right, and a few lines of script write `location.origin` into its text, the pattern the
Jump declaration uses. Without script the text reads `/login?staff=1`, still correct. The check
asks with a made-up `Host` and fails if that host appears anywhere on either page.

## 56. A subject may choose its checkpoint codes (2026-10-15)

A `checkpoint` step's code was the instance's: the importer read back the code already live, or
generated six hex characters, and the admin Sync button runs with a throwaway codes file, so
nothing in the subject could name one. An instance that wanted readable codes had them typed into
it by hand (turtle's are words, 8 to 15 characters), and they existed nowhere else: a second
instance of the same subject, or a rebuilt one, got different codes from the instructor's guide.

### 56.1 The rule

`checkpoint_codes.yaml` in the subject, `codes: {exercise id: code}`, beside `quiz_answers.yaml`
and `flags.yaml` and loaded the same way (`ws_parser.load_checkpoint_codes`). Precedence in
`sync_subject.py`, highest first:

1. the code the author chose in the subject;
2. the `--codes` file (the command line's admin intent);
3. the code already live in the instance;
4. six fresh hex characters.

Partial on purpose: an exercise with no entry keeps the instance's code, generated once and never
rotated, which is what was asked ("keep the default instance-level generated code when the subject
does not define one"). The subject's code wins over a live one, because a code that depends on
which instance a step was first imported into is the problem being solved. The sync prints a
warning for each step whose live code it replaces, since a sheet already handed out stops working
for that step.

### 56.2 Lint

Refused: an entry matching no exercise, an entry for an exercise validated otherwise than by
`checkpoint` (it would be ignored, and the author would print a code that validates nothing), an
empty or non-scalar code. Advised: two steps sharing one code, which validates both with one word.

### 56.3 Public repos

A code readable in the repo validates the step for anyone who reads the repo. A public subject
encrypts the file like its other answers, `checkpoint_codes.yaml.gpg`. The admin sync page already
opens any `*.yaml.gpg` in the admin's browser (`source.sidecars_in`), so nothing changes there.

### 56.4 Verified

`scripts/codes_check.py`, against an instance holding the Pacman subject: the linter's refusals
and advice; a sync with a partial `checkpoint_codes.yaml` gives the chosen steps their codes, warns
for each live code replaced, and leaves every other step's code exactly as it was; a re-sync
changes nothing; a participant solves a step with its chosen code in another case; the instance's
codes are put back afterwards.

## 57. Jump grants the points (2026-10-20)

Jump paid an activity by the clock: `solvedSteps / totalSteps x durationMinutes x 10`, the
duration declared per event on Jump's side. The value an author gives a step here changed nothing
there. The page showed "+25 pts" on a solve, the Jump dashboard then showed an XP figure that had
nothing to do with it, and talents read two scores for one piece of work. The rule since jump#427 (PO, 2026-10-19):
**1 XP in Jump = 1 point here**. No conversion, no per-step split, no duration. The author sets each
step's value in the subject and can change it after a session.

### 57.1 The callback carries the points

`build_payload` adds `points`: `progress.points_for_user`, the sum of `Challenges.value` over the
talent's solves on visible challenges. Jump grants it as it is and does no arithmetic. Jump
requires the key and refuses a report without it with a 400, which waits in the outbox like a
report without `contentSlug` (§51.2).

### 57.2 The population is not the counters'

The counters leave out optional steps so the bar can reach 100% (`progress.py`). The points do
not: CTFd pays an optional step's value, and the rule is what CTFd pays. A note is worth 0 by
construction (`sync_subject.py`, intro, outro and text steps), so it changes nothing either way.
Hidden rows are out, as for the counters: they are a content this instance no longer serves, and
Jump files them under that content's activity (§51).

### 57.3 Hint costs are not taken off

A paid hint is recorded by CTFd as a negative award with no challenge, so it cannot be told
apart by content, and it is spent on the scoreboard. Jump's XP measure progress, not that
spending. No hint shipped so far costs anything: the six subject repos `deploy/instances.yaml`
imports carry 60 hints between them, none with a `cost` (checked 2026-10-20). So today the two
agree anyway.

### 57.4 A changed value is repriced at the next solve

The payload is a recount (§31.6) and Jump upserts one grant per talent and activity, so a talent's
grant follows the values live at their next solve, upwards or downwards. Jump celebrates only
what goes past what it has already shown, so a lowered value takes XP back without a negative
toast. A talent who has finished keeps the old price until something makes the outbox send for
them again, the same reach the counters have.

### 57.5 One word for one number

The step badge and the float a solve sends up read "XP", in both languages: they are the number
Jump grants. Left as points on purpose:

- **the scoreboard**, which sums the whole instance, hidden contents included (§51.9), and takes
  hint costs off. It ranks the room and is not a figure Jump shows. Calling it XP would bring back
  two different numbers under one word;
- **a hint's cost**, spent from that scoreboard;
- **the admin panel and the answer sheet**, read by staff, where "points" is CTFd's own word for
  the column.

### 57.6 Deploy order

1. This plugin on every instance. Safe against an older Jump, which ignores the extra key.
2. Jump.

A Jump deployed first refuses every report with a 400. The rows back off, end `failed` with their
Send again button, and are rebuilt at send time, so a resend after the plugin is out delivers them.

### 57.7 Not changed

- The hook still sees only `quiz` solves (§31.7). A `standard` step validated by a flag is paid
  when the next quiz solve recounts, as its counter already was. This is now visible in XP rather
  than only in a ratio.
- Level tiers are Jump's, and stay as they are until the values in use are known.

### 57.8 Checked

`scripts/jump_check.py` asserts the payload's key set with `points` and that `points` equals the
value of the one step the account solved. That step is the check's own (`own_step`): an `ack`
worth 13, with no prerequisite, created for the run and deleted after it. A first version picked
the content's button steps, highest value first, and a synced subject defeats that both ways: its
only `ack` is the introduction, worth 0, so an instructor-led instance checked the points at 0
only; and every checkpoint is locked behind that introduction, so on a self-serve one the first
step tried was refused and AC6 to AC9 failed. Jump's side is in jump#427's callback and
celebration integration tests.

Run on a fresh local instance with `santa_shooter_subject` synced, in both modes: ALL GREEN, the
callback reporting `points: 13`. With `points_for_user` made to return 0, the check fails on that
line and nowhere else. On an instance holding three `ack` steps worth 25, 10 and 0, `/workshop`
renders the badges "25 XP" and "10 XP" in French and in English, and none on the step worth 0.

## 58. Jump shows the supervisor code (2026-10-28)

Jump's staff catalogue (jump#439) lists the subjects a campus can offer. Its mockup shows each one
with the supervisor code and an « Accéder au sujet » button, so a manta walking into a room has both
the door and the key in hand. The first catalogue shipped without them, in favour of signing Jump
staff in as supervisors directly (#67, jump#449). The PO chose the code first: the catalogue is worth
little to a manta without it, and the shared code has served for months. #67 waits.

**The code is the instance's, so it travels with the instance call.** It is one value per instance
(`workshop_supervisor_code`, §32), and Jump holds the instance as its own row beside the subjects it
serves, so it lands there and every subject of the instance shows the same one. Jump never asks the
instance for it: it calls no instance today, and a value that changes a few times a year is not
worth a client, an authentication and a failure mode at page load. It is carried instead by the
call `jump_declarations` already prints, the one built from the instance's own values so that
nobody retypes them (§52). The body gains `supervisorCode`:

- the current code, as `/admin/workshop/settings` holds it;
- `null` when it is empty. That clears Jump's copy, and Jump's catalogue then leaves the instance's
  subjects out, as it does an incomplete one, which is right: an instance with no code answers 404
  on `/supervisor/join`, so a card would offer a manta a closed door.

A code changed on the settings page reaches Jump when the call is run again, as an address does.
Both pages say so: the Jump page beside the calls, and the settings page under the code itself
when a Jump key is configured, since that is where an admin rotates or clears it.

**The button opens `/supervisor/join`**, and Jump builds that path in one place
(`supervisorJoinUrl`). It suits every visitor: a signed-in supervisor is sent on to the subject, a
newcomer finds the form, and someone whose session is gone reads there where to sign in (§55).
`staff.py` says beside the route that Jump quotes it.

**Deploy order: Jump first.** Jump refuses a field it does not know, so an instance printing
`supervisorCode` before Jump's release (jump#459) prints a call Jump rejects.

### 58.1 Checked

`scripts/jump_check.py` asserts that each key's instance call carries `"supervisorCode": null` with
no code set, and the code itself once one is set, and that the settings page links to the Jump
page beside the code. The instance's own code is saved with the rest of the configuration it
touches, so `restore()` puts it back however the run ends.

## 59. Two registries: who is in which cohort, and the ways in (2026-11-10)

Jump is paused for a time nobody can give, and workshops still have to run. The plan is a way in
that needs no Jump and no personal data (§60 to §62, issues #70 to #86), and later the Jump code
moving to a plugin of its own. Both need the same thing first: the rest of this plugin must stop
knowing what Jump is.

Three modules imported `jump.py` to do their own job:

- `audience.py` read Jump's link table to build the wall between cohorts (§50), and the external
  door's field beside it (§43);
- `scope.py` read Jump's session table to draw the campus and session picker of the supervision
  pages (§50);
- `landing.py` and `login.html` asked Jump what to draw on the participant side of `/login` and
  where to send an anonymous visitor (§53).

A second way in would have been a second special case in each. This section adds two extension
points and plugs Jump and the external door into them. **Behaviour does not change**: this is a
refactor, and the existing check scripts are its test.

### 59.1 The cohort provider (`cohorts.py`)

A way in that files accounts into rooms registers a `CohortProvider`. It answers four questions:

| Method | For | Answer |
|---|---|---|
| `memberships()` | `audience.py` | `{user_id: value}`; the audience key is `(provider.name, value)` |
| `groups()` | `scope.py` | `[(ref, label)]`, the campuses somebody is in |
| `rooms(ref)` | `scope.py` | `[(id, label)]`, the sessions of one campus, newest first |
| `members(ref, room_id)` | `scope.py` | a query of the user ids in that campus or session |

- **Order is precedence.** An account two providers claim belongs to the first one registered.
  `__init__.py` loads them in the order §50 already stated: the external code, then the Jump
  session.
- **A ref is opaque and unique across providers.** It travels alone in a query string. Jump's is
  `<kid>/<campus>`, and a key id starts with a letter or a digit, so any other provider starts its
  refs with another character.
- `Scope` keeps two fields, the ref and the session id. A scope stored in a staff session before
  this (`[kid, campus, session_id]`) is still read, and rebuilt as Jump's ref.
- The external door registers a provider with memberships only. Its cohorts have no campus, so
  they were never in the picker, and still are not.

### 59.2 The entry door (`doors.py`)

A way in that wants a place on the participant side of `/login` registers a `Door`: a name, a
template fragment, the line under the title, the label of the link back from the staff form,
`open()`, and `takeover(front)`.

- `login.html` includes the fragment of every open door. `login_is_staff()` moved here from
  `jump.py`, unchanged.
- `takeover` exists only to carry §53 through this refactor: Jump's door answers with Jump's
  address when Jump is the only way in. §62 removes it. *(Removed, with §53's rule.)*
- The external door is **not** a `Door`. Its address is half its secret (§42), so nothing
  participant-facing may point at it.

### 59.3 Rejected

- **A Flask signal or a generic event bus.** Two readers and two questions each: a class with four
  methods says more, and a typo in a signal name fails silently.
- **Moving Jump out in the same change.** The repository for it does not exist yet, and a move plus
  a refactor cannot be checked against "nothing changed".

### 59.4 Checked

On a fresh local instance holding the Pacman subject, before and after the change, the same
results: `external_check`, `audience_check`, `toggle_check`, `reset_check` and `jump_check` all
green (`jump_check` with its 140 assertions, the §53 redirects included). `supervisor_check` fails
the same two assertions on both sides (`GET /api/v1/users/1 -> 200`), on an instance whose
`account_visibility` is private. `scope.py`, `audience.py` and `landing.py` import nothing from
`jump.py`.

## 60. Registration codes: a cohort without Jump (2026-11-10)

Jump used to say which room an account sat in (§50). Without Jump, a supervisor says it: they
make a **registration code** before the session and put it on a slide. Every account made with it
is in that code's cohort. This section is the server half of the new way in (issue #74). The page
a lycéen sees is §61, and making it the front door is §62.

**A code is the only thing a participant gives.** No name, no e-mail, nothing typed about
themselves. That is the whole reason for this way in, so every choice below is checked against it.

### 60.1 What a code is

One row of `workshop_registration_code` (`codes.py`), made on `/admin/workshop/codes`:

- **The code**, as it goes on the slide, and the key it is compared by. A code is typed by hand, so
  the comparison forgives: case, spaces and dashes do not count, and `O` reads as `0`, `I` and `L`
  as `1`. `LILLE-2026` and `lille 2026` are one code, so two codes that differ only that way cannot
  both exist. Folded, a code is 6 to 24 letters and digits.
- **What the cohort is**: campus, event, event date, content. All optional and all free text. They
  are typed once by the admin instead of by thirty lycéens. The content is pre-filled with the slug
  of the last sync. The event date is a day the code is open: when the code has a window, a date
  before the day it opens or after the day it closes is refused, by the form's date picker and by
  the server, since one of the two is then a typo. Days are the admin's own, like the window.
- **When it admits people**: an optional window (stored in UTC, typed in the admin's own time zone,
  converted by the browser, which is the only party that knows the zone) and an optional cap on
  the number of accounts.
- **The form proposes a random code** (`K7QM-2XHD`, 40 bits, Crockford's alphabet). An admin may
  type a word instead, and the page says what that costs.

**The code is the cohort.** `codes.py` registers a cohort provider (§59): the audience of an
account is its code, so two codes do not see each other on the scoreboard, in the users list or
on a profile, even two codes of one campus. For the supervision pages a campus is what the code
says (compared without case and outer spaces) and a room is one code, named by its event and
date, or by the code itself when it has neither.

**A code is closed, not deleted.** Retired by hand, outside its window, or full. A closed code
admits nobody new and its accounts keep working. A code that has admitted somebody cannot be
deleted, because that would orphan a cohort; the foreign key refuses it too. A code nobody came in
on is a typo, and that one can be deleted. There is no edit: a wrong code is deleted and made
again while it is unused, and after that an edit would rewrite a cohort's history.

### 60.2 The two requests, and the one refusal

- `POST /api/v1/workshop/door/code` with `{code}`: is this a code that admits people now? It
  creates nothing. The door asks this before it shows a participant their token (§61), so nobody
  saves a token for an account that could never exist.
- `POST /api/v1/workshop/door/register` with `{code, signin}`: makes the account and signs the
  browser in. `signin` is 32 bytes as hex, derived by the browser from the token (§61). Only its
  SHA-256 is stored. The value is looked up before the code is, so a double press answers the same
  account, even when the first press took the last place under the cap.

Both are JSON and carry the session's CSRF nonce, like every write in CTFd.

**Every refusal is one answer, bar one**: the same status and the same body, byte for byte, for a
code that is unknown, retired, expired or full, for a banned account, and for a malformed request.
« Ce code n'est pas valable. Vérifie-le ou demande le bon code à ton encadrant. » The door cannot
be used to learn which codes exist. The reason goes to the `registrations` log, for the admin
asked "why does my code not work". The log line carries the code when it is a real one, never
what was typed otherwise (a box on a page with no name field is where a lycéen would type a name)
and never an address.

**The exception is a code that is not open yet** (decided 2026-11-10, after the first test of a
code with a window). The room that arrived early read "ce code n'est pas valable" and went
looking for another code, when the right answer was "wait". The refusal is still a 403, with a
sentence of its own and `opens`, the UTC instant; the door writes it in the reader's own time
zone: « L'événement n'a pas encore commencé. Ton code sera valable à partir du 11 novembre 2026 à
20:44. » What it costs: whoever types such a code learns that it exists and when it opens, before
it can be used. A code that must stay unknown until the day is made on the day. Too late stays
the common answer: a closed session has nobody waiting at its door.

### 60.3 The account

- **A generated name**, « Renard-Bleu-42 » (`names.py`): a French animal, a colour, a number. The
  lists are chosen so no pair needs agreement and none lands badly on a teenager. They are not
  translated: a name is stored once and read by everybody, so it is data.
- **A synthetic address** under `.invalid`, 32 random hex characters. CTFd wants the column filled
  and unique; this can never receive anything and says nothing about anybody.
- **No password.** Core's own login form refuses an account without one, so the token is the only
  way in.
- One row of `workshop_token_account`: the user, the code, the SHA-256 of the sign-in value.
- **A cap holds under load.** The code's row is locked while its accounts are counted, in a
  transaction opened for that, so a cap of 30 admits 30 when 40 press together. CTFd's own
  `num_users` limit is honoured too.

### 60.4 The throttle, and what it does not stop

It counts **wrong codes, not addresses**. A classroom is one address and thirty lycéens are not an
attacker; and an address is the one thing about a participant this door has no reason to read.

- **Per text**: a text that is not a code stops being looked up after 10 tries in 15 minutes. That
  is the slide with a typo, read by a whole room. Creating a code clears its counter, since a room
  may have started typing before the admin pressed Create.
- **The brake**: 300 wrong codes in one minute, whatever they were, and the door refuses every
  code, right ones included, until that minute is over.
- A real code that is closed is not counted. A room typing the right code five minutes early must
  not lock the door on itself.

What this does **not** stop, said here rather than hidden:

- **A slow guesser.** Under 300 tries a minute nothing slows a list of words down. A short word
  will be found. The protection is the code itself (the random one has 40 bits), a validity window
  and a cap. What a guessed code buys is an empty account in that cohort, nothing of anybody else.
- **Somebody holding a real code making accounts in a loop.** Only a cap, the window or
  `num_users` stops that. A code on a slide is known to the room, by design.
- **Somebody closing the door on purpose.** 300 requests a minute keep new registrations out for
  as long as they are sent. People already signed in are not concerned, and it ends a minute after
  the requests do. Throttling by address would cure this and bring back the address; an instance
  that meets it should be put behind its ingress's own rate limit.

Signing in with a token is not throttled at all (§61): the value is 256 bits.

### 60.5 Banning a cohort

The admin page bans every account of a code and lets them back, like the external door's page
does (§42), through one shared helper (`accounts.ban_accounts`, which skips admins and
supervisors). **Banning retires the code too**: these accounts are nothing but a token, so with
the code still open a banned lycéen would be back with a new account before the page reloaded.
Un-banning does not reopen the code; that is a second, deliberate press.

The external door's page keeps its own revoke button. That door is retired later (#77), not here.

### 60.6 Rejected

- **A campus list** to pick from. It would be a second copy of Jump's list to keep in step, for a
  label.
- **Deleting a used code.** The cohort is the code.
- **A different message per reason** ("this code is full"). Kinder, and an oracle.
- **Counting tries per address.** See §60.4.
- **CTFd's own registration code** (`registration_code`). One code per instance, checked by a form
  that asks for a name, an e-mail and a password.

### 60.7 Checked

`scripts/registration_check.py <base-url> <admin-pass>`, 96 assertions, green on a fresh local
instance holding the Pacman subject. It creates codes, admits accounts on each and reads every
surface as each cohort; retires, reopens, bans and un-bans; compares every refusal byte for byte;
sends nine registrations at once to a cap of three; types one typo 350 times (the door stays
open), then 300 different wrong codes (the door closes) and waits for it to open again. It deletes
what it made.

The scripts that were green before are green after, with the same counts: `external_check`,
`audience_check`, `toggle_check`, `reset_check`, `jump_check`. `supervisor_check` fails the same
two assertions as before (§59.4).

Not checked by a script: `num_users`, and the admin page's time-zone conversion, which was checked
by hand in a browser set to Europe/Paris (09:00 typed, 08:00 UTC stored).

## 61. The token door: one box, and a secret only the browser holds (2026-11-10)

§60 is the server's half of the way in without Jump. This is the page (issue #75): what a lycéen
sees on `/login`, what they are handed, and how they come back. The files are `tokendoor.py`,
`templates/workshop_token_door.html` and `assets/door.js`.

A participant types the code on the slide and is given a **personal code**, which this section
calls the token. The token is the account. There is no name, no e-mail and no password, so there
is nothing else to sign in with, and **a lost token is a lost account**: the participant starts
over. The page says so in the sentence under its title, at the moment it hands the token out.

### 61.1 The token

- **128 random bits**, from the browser's `crypto.getRandomValues`. Not words: a token made of
  dictionary words is a token somebody can guess.
- **Shown as 28 characters, seven groups of four**: `DDXS-PNYG-149K-BHM5-XPWH-90MY-2WSY`. The first
  26 are the 128 bits in Crockford's base 32 (no `I`, `L`, `O`, `U`). The last two are a
  **checksum**, the first ten bits of the SHA-256 of the 16 bytes.
- **Read forgivingly**: case, spaces and dashes do not count, `O` is read as `0`, `I` and `L` as
  `1`. The same folding as a registration code (§60.1).
- **The checksum is what makes one box possible** (§61.3). A token copied by hand with one wrong
  character is caught on the page, without asking the server anything.

### 61.2 Two values from one token

**The server never sees the token.** The browser derives two values from it with HKDF-SHA-256
(Web Crypto), salt `ctfd-workshop-token-door-v1`:

- info `sign-in`: 32 bytes, sent as 64 hex characters. **This is all the server ever receives.**
  It stores the SHA-256 of it (`workshop_token_account.signin_hash`), so a copy of the database
  signs nobody in.
- info `encryption`: an AES-GCM 256 key that never leaves the browser. It is imported as
  non-extractable and kept in IndexedDB (`ws-door` / `keys` / `encryption`), where a later page
  can use it and no script can read it out. It was derived before anything used it, because a
  token cannot be asked for again later; since §68 saved code is encrypted with it.

Knowing the sign-in value gives neither the token nor the key: HKDF does not run backwards, and
its two outputs are independent.

**Those three strings are frozen.** Change the salt or an info and every token already handed out
stops opening its account, with no way to tell its owner. Both check scripts hold one test vector
for this (bytes `00` to `0f`, token `000G-40R4-0M30-E209-185G-R38E-1WQS`, sign-in value
`86a70e11…d414`), computed three ways: `door.js` on Web Crypto, Node's `hkdfSync`, and a dozen
lines of Python.

**One salt for every instance.** A token is made on one instance and is 128 random bits: there is
nothing for a per-instance salt to separate.

**The key lives as long as the session.** It is stored when the browser registers or signs in. It
is deleted when the door is shown to a browser nobody is signed in on, which is what a classroom
computer shows the next pupil after a sign-out. Somebody signed in who opens `/login` anyway keeps
theirs.

### 61.3 One box

The participant side of `/login` is one text box, « Ton code », and a button. It takes the code
on the slide and it takes a token, and **the participant does not have to know there are two
kinds**. The door is always open, also when every registration code is closed: somebody who
registered last week must still be able to come back.

**The browser tells them apart, not the server**:

| What is typed, folded | What the page does |
|---|---|
| holds a token with a right checksum | signs in (`/door/signin`) |
| has a token's shape, wrong checksum | refuses on the page, sends nothing |
| 6 to 24 characters | asks whether it is a registration code (`/door/code`) |
| anything else | refuses on the page, sends nothing |

- **One sentence for every refusal**, from the page and from the server alike: « Ce code n'est pas
  valable. Vérifie-le ou demande le bon code à ton encadrant. » (§60.2). The exception is §60.2's:
  a registration code that is not open yet, for which the page writes the opening time in the
  reader's own zone.
- **The box writes the dashes** (decided 2026-11-10, after the first testers typed 28 characters
  and counted them). What is typed is shown in groups of four, the way the token is printed. A
  dash or a space the participant types never lands anywhere else: where a group ends it is the
  dash, and a space becomes one; elsewhere it is dropped. Only a text that can still be a code is
  touched (letters, digits, dashes, spaces, 28 characters at most), so a sentence pasted with the
  token in it stays as it came. **The box cannot know which code is being typed**, so the one on
  the slide is grouped too: `LILLE-2026` appears as `LILL-E202-6`. It is still accepted, because
  dashes never count (§60.1), and the codes page tells the admin to write a code in fours on the
  slide. The random ones it proposes already are.
- **A token is looked for inside what was pasted**, so the whole text of the file pasted into the
  box works.
- **What this leaves**: a token cut down to 24 characters or fewer cannot be told from a
  registration code, and is sent as one. The server finds no such code and refuses. It does not
  store or log what was typed (§60.2); what stays is a hashed counter key in the cache for 15
  minutes (§60.4). 24 characters of a token are 120 of its 128 bits, so this is the one way a
  token can mostly reach the server, and it takes a participant pasting a broken one.
- **The page needs JavaScript and a secure context** (https, or localhost): Web Crypto exists
  nowhere else. Without the first a `<noscript>` line says so. Without the second the page says
  « Cette page a besoin d'une connexion sécurisée (https). » and disables the box, instead of a
  button that does nothing.
- **No sentence lives in the script.** Everything `door.js` says is in the template's `data-*`,
  through the catalogue.

### 61.4 The handout

When a registration code is good, the page makes the token and shows it **once**, with three ways
to keep it on one screen:

- **A file**, `mon-code-atelier.pdf`: one A4 page with **a card** at its top and, under it, three
  lines on how to come back and why to keep it private. **A PDF and not a text file** (decided
  2026-11-10; it was `mon-code-atelier.txt` for a day): a text file opens in an editor, where one
  stray key changes a character of the code and saves it, and the pupil finds out when the code is
  refused. A PDF opens in a reader, prints, and keeps its QR code.
  - **The card looks like the platform** (2026-11-11; the first PDF was black Helvetica on white,
    and nothing on it said where it came from). The blue header of DESIGN.md with the white
    wordmark, the workshop's name in Anton capitals with the green cursor and the three pale
    squares in the corner; under it the token on one line in Space Mono, in the same grey well as
    on the screen, then the address of the door as a link, the one line that says a lost code is
    lost, and the same QR code as the screen.
  - **It is a bank card's size**, 85.6 by 54 mm (ISO 7810 ID-1), drawn at that size on the page:
    printed at 100 % and cut out, it goes where a card goes. `drawCard(pdf, x, y, token)` in
    `door.js` takes its place as arguments, so ten of them on a sheet is that function in a loop.
    **Printing codes in bulk to hand them out is not built**, and is more than the loop: today a
    token is made in the browser of the pupil who will use it, and a printed batch is made by
    somebody else, who has then seen every one of them. That is a decision to take before the
    sheet is drawn.
  - **Made in the browser, by hand** (`assets/pdf.js`, some 330 lines, no library): the token
    exists nowhere else, and one page needs a catalog, a page, a content stream and its fonts.
  - **The typefaces and the wordmark come from `assets/pdf-brand.json`**, 90 KB (47 gzipped),
    which `scripts/build_pdf_brand.py` derives from the woff2 files and the SVG the plugin already
    vendors: a PDF takes neither. Four TrueType subsets (Anton, Plex at 400 and 600, Space Mono
    cut down to what a token is made of) with the widths of their characters, and the logo's
    outline as path operators. The page asks for it when the personal code shows, so it is there
    when the button is pressed. **Without it the file is still handed out**, in the three
    standard fonts every reader has and with no wordmark: a card that looks plainer is worth more
    than a button that does nothing. Run the script again when a font or the logo changes.
  - **Plain ASCII and nothing compressed**, which is why the file weighs 135 KB with its fonts
    in it, written in hexadecimal. The token is in the file as the literal text
    `(XXXX-...-XXXX) Tj`, so the door reads the file back as text with the code it already had,
    and no PDF parser. Nothing else in the file may have a token's shape: coordinates carry two
    decimals, the QR code is drawn in small integer cells, a font's widths are one a line and its
    bytes one unbroken run.
  - A character WinAnsi cannot write (an emoji in a workshop's name) is left out, not shown as a
    question mark.
- **A copy button**, for a notes app or a message to oneself.
- **A QR code** of `https://<instance>/login#<token>`, with the advice to photograph the screen.
  A lycéen's phone is the one thing they leave the room with. The token is in the **fragment**,
  which a browser never sends, and the page takes it out of the address bar before doing anything
  else, so it is not in the history either.
- Under them, « Ne laisse pas ce fichier sur l'ordinateur de la salle. »

**The account is made when « Continuer » is pressed**, and the button is disabled until
« J'ai noté mon code » is ticked. Before that press nothing exists on the server: `/door/code`
creates nothing (§60.2). So nobody owns an account whose token they were never shown, and closing
the tab on the handout leaves no orphan. A code that filled up between the two requests sends the
participant back to the box with the one sentence.

The QR code is drawn by `qrcode-generator` 1.4.4 (MIT), fetched and checksum-pinned by
`tools/build_vendor.sh` like the other vendored libraries, and loaded by this page only. Drawn as
SVG, black on white whatever the theme: a phone camera wants contrast. Without the library the
figure is hidden and the two other ways still work.

### 61.5 Coming back

Type the token, paste it, choose the file, drop the file anywhere on the page, or scan the QR
code. All five end in one request:

- `POST /api/v1/workshop/door/signin` with `{signin}`. It answers `{next, name}` and signs the
  browser in, or answers §60.2's one refusal: unknown value, malformed request, banned account.
- **Not throttled, and it does not feed §60.4's brake.** The value is 256 bits derived from 128
  random ones. There is no list to run against it, so a counter would protect nothing and would be
  one more thing able to shut a room out.
- **A file is only ever read for a token**, never taken for a registration code, and not above
  256 KB. It is read as text, whatever it is: the PDF of §61.4 holds the token as text, and so do
  the text files handed out before it, which still open. **A PDF that was saved again by another
  program** (« Imprimer en PDF ») has its page compressed: the door says it found no code in it,
  and the code printed on the page can still be typed.
- The `logins` log gets the generated name. Never the value, never an address.
- A request the server answers with anything but JSON is core's CSRF page: the tab was open longer
  than the session. The page reloads itself and the participant types again.

### 61.6 An account with no name cannot type one

Core's settings page is a name box, an e-mail box and a password box. The first two are where a
lycéen would type who they are, into an account whose point is to hold nothing of the kind. The
third would give the account a second way in that nobody was told about.

- **The navbar has no Settings entry** for an account made at this door (`navbar.html`).
- **`GET /settings` goes back to the workshop**, and **a write to `/api/v1/users/me` is refused**
  (403), for these accounts only. A `before_request` hook in `tokendoor.py` does both. Reading the
  profile is untouched, and so are staff.
- **Not gated on the plugin switch** (§39). The promise was made to the account, and switching the
  plugin off does not unmake it.
- An admin can still rename an account from the admin panel. That is staff typing, not the
  participant.

### 61.7 What this does not protect

- **A classroom computer that keeps the file.** The warning is a sentence. Whoever opens the
  Downloads folder next is that account. What they find there is workshop progress, nothing about
  a person.
- **A photo of the screen** is the token, in somebody's camera roll and wherever that syncs to.
- **Core still records the address of a signed-in user** (its `tracking` table). Not storing it is
  #79.
- **A token is not revocable by its owner.** There is nothing to prove ownership with except the
  token. An admin can ban the account.

### 61.8 Rejected

- **A token made of words** (`tigre-lune-sable-4821`). Easy to copy, and guessable.
- **Sending the token and hashing it on the server.** It works, and it means trusting the server,
  its logs and every proxy in front of it not to keep the token. It also leaves nothing to derive
  an encryption key from that the server has not seen.
- **Two boxes**, one for the code and one for the token. The participant would have to know which
  one they hold, on a page they see twice in their life.
- **The server telling a code from a token.** It would have to receive the token to do it.
- **A password field holding the token**, so the browser offers to save it. On a classroom
  computer that is the next pupil's way in.
- **Making the account before showing the token.** A closed tab would leave an account nobody can
  open.
- **A "forgot my code" path.** It needs something to recognise a person by, and there is nothing.
- **Throttling sign-in.** See §61.5.

### 61.9 Checked

On a fresh local instance holding the Pacman subject, with a secure context:

- `scripts/token_door_check.py <base-url> <admin-pass>`, 67 assertions, plays the browser with its
  own token and HKDF. It registers with a code, signs out, signs back in with the value, from a
  second session too; compares fourteen malformed or unknown sign-ins and a banned account with
  the wrong-code refusal, byte for byte; sends 320 wrong sign-in values and then the right one;
  tries to save a name, an e-mail, a password and a website; downloads core's export of every
  table and searches it for the token and for the sign-in value (only the SHA-256 is there);
  switches the plugin off and back on.
- `scripts/token_door_browser_check.js <base-url> <admin-pass>`, 91 assertions, in headless
  Chromium. It records every request its visitors make, about 800, and **none carries the token**.
  It walks the handout (the PDF: its cross-reference table, that it is plain ASCII, its four
  typefaces, the workshop's name and the wordmark on the blue, that the token is written once and
  nothing else has its shape, the cells of its QR code, and the file handed out in the standard
  fonts when the brand file is refused; then the clipboard,
  the QR code of the screen compared with one drawn by the same library for the same address, the
  tick box), reads the key back from IndexedDB and checks it is not extractable, and comes back
  eight ways: typed as shown, in lower case with spaces, without dashes and with `O` and `l`,
  pasted with words around it, the PDF chosen, the PDF dropped, a text file of before the PDF, and
  `/login#<token>`, then again from a browser that never saw it. It checks
  the page at 360 px, and what the page says without a secure context.
- Both hold the test vector of §61.2.
- By hand: the instance's three logs hold no token and no sign-in value after both scripts.
- The scripts that were green before are green after, with the same counts: `registration_check`,
  `external_check`, `audience_check`, `toggle_check`, `reset_check`, `jump_check`.
  `supervisor_check` fails the same two assertions as before (§59.4).

Not checked by a script: a real phone scanning the QR code, on the screen and on the printed
page, and the PDF opened by the reader of a classroom computer (Edge, Acrobat). Ghostscript and
MuPDF open it with no warning, embedded fonts included. The card's look is checked by eye, on a
render: nothing in a script says whether it is handsome.

## 62. The token door is the front door (2026-11-10)

§61 drew the token door on the participant side of `/login`. This section makes that page the
front of the instance, and takes back two earlier decisions that stood in its way: §53, which sent
an anonymous visitor to Jump, and §25.8, which opened a self-serve instance to anybody.
(Issue #76.)

### 62.1 The rule

**An anonymous GET on `/` is answered with a redirect to `/login`**, whenever the plugin is switched
on (`landing.py`, `anonymous_to_door`). Nothing else is read: not the mode, not core's registration
setting, not whether a Jump key is configured. `/login` opens on the participant side, and the
first thing on it is the token door, which is always open (§61).

The index page is skipped on purpose. It had nothing to say to somebody who is not in yet that the
door's own panel does not say, and it was one more page between a lycéen and the box they came to
type a code in. Its document is still read: it is the Intro of the workshop page, once signed in.

Signed in, `/` goes to the workshop as before (`root_to_workshop`, unchanged). Switched off (§39),
`/` is core's index again and `/login` is core's form: every hook reads the switch.

### 62.2 Jump is a button, never a redirect

§53 is taken back. `jump_is_the_way_in()`, `talent_door()` and `Door.takeover` are gone, and with
them the only code that answered a request with another site's address before anybody clicked.

- A configured Jump key draws its button on the login page, under the token door, after a ruled
  "ou" (`workshop_jump_door.html`, one button per key as before). That is all it does to an
  anonymous visitor.
- A talent who arrives from Jump through `/jump/enter` is signed in without seeing any of this.
  Nothing changes for them.
- A talent who arrives by the instance's address reads the token door first and finds Jump's
  button under it. §53 existed to spare them that page. With Jump paused, the page they were
  spared is the only one that works.

**Why not keep the redirect for an instance that has a Jump key?** Because the reason to redirect
was "Jump is the only way in", and that is never true again: the token door is open on every
instance. And because a redirect to a site that is down is a dead end that the instance cannot see
and cannot explain.

When the Jump code moves to its own plugin (#86), this is what it brings with it: a door that
registers itself and is drawn. It has no hook to take the front page with.

### 62.3 Self-serve takes a private code

§25.8 said a self-serve instance sets registration public with no code, because it is "meant to be
found". That is reversed.

- **The way in is the same in both modes**: a registration code typed on the token door. The mode
  now only says how a checkpoint step is validated (§25.3).
- **A self-serve code is a private code**: made on `/admin/workshop/codes` like any other, with no
  closing date if the instance is meant to stay up, and given to whoever should get in. It is still
  a cohort (§60): the people who came in with it are together on the scoreboard and on the
  supervision pages.
- **No code, no way in.** An instance on which nobody made a code admits nobody. That is the
  right failure for a site whose admin password is the only thing an attacker has to find.

Why the reversal: an open instance needs a form anybody can fill, and the only form core has asks
for a name, an e-mail address and a password. The point of §60 and §61 is an instance that holds
none of the three. A code costs the organiser one line on a slide or in a message.

**Core's own registration form is closed by configuration, not by this plugin.**
`tools/provision.py setup` writes `registration_visibility: private` and empties core's
`registration_code` in both modes, at the wizard and again on every re-run, so an instance set up
before this section is closed by the next `setup`. The k8s overlay already presets `private`.
`registration:` is gone from `deploy/instances.yaml`, and an entry that still carries it stops
`provision.py` with a sentence saying why. Provisioning makes no registration code: a code names a
campus, a date and an event, and that is a session's business, not a deploy's. `setup` ends by
printing where to make one.

### 62.4 What a password opens is where it was

§53.2 still holds, word for word: the staff form at `/login?staff=1` and every case
`login_is_staff()` opens it on, a bare `/admin` sent to the staff form with no `next`, the
supervisor join, the external join, `/jump/enter`.

Two of §53.3's costs are gone:

- **Logging out lands on the token door**, on the instance, not on Jump.
- **A session that expired on `/workshop` stays on the instance**: it is sent to
  `/login?next=/workshop`, the token door. The door does not read `next`: once in, a participant
  goes to the workshop page (`after_entry()`, §60), the only page a participant's deep link
  leads to. The staff form still honours `next`, as core does.

Two stay, in a milder form. A password account that is not staff (a supervisor, an external
participant) still has no box of its own on the participant side: its way back is the "Staff
sign-in" link at the bottom of that page, one click, where §53 left it no link at all.

### 62.5 Rejected

- **Keeping `/` as a page, with a button to the door.** One more page and one more click, for a
  text the door's panel already carries.
- **Drawing the token door on `/` itself.** Two addresses for one page, and core re-renders
  `login.html` at `/login` after a failed staff sign-in anyway.
- **Keeping the redirect to Jump behind a setting.** A setting nobody would switch on while Jump
  is paused, and a second front door to keep tested.
- **Closing core's `/register` from the plugin** (a hook answering 404 whatever the setting). It
  would make the plugin override a core setting an admin can see and change, and the external door
  (§43, retired later by #77) is a second form that asks for a name anyway. Until #77, "no name on
  this instance" is a matter of configuration: core registration private, no external code set.
- **Provisioning a default registration code.** A code with no campus, no date and no event is
  the shared code of §25.8 again, and it would be the same on every instance.

### 62.6 Checked

On a fresh local instance holding the Pacman subject:

- `scripts/front_door_check.py <base-url> <admin-pass>`, 49 assertions. In both modes, with
  core's registration closed and open: `/` answers 302 to `/login`, that page is the token door
  with no name, no e-mail and no password on it, and the door takes a registration code. In
  self-serve mode an account is refused without a code, made with one, sent from `/` to the
  workshop, lands on the door when it logs out and is opened again by its token from another
  browser. Then with one Jump key and registration closed, the corner §53 redirected in: fourteen
  anonymous addresses are asked, none answers with a redirect off the instance, each followed to
  its end stays on the instance, and the login page draws the Jump button under the token door
  with no refresh in it. Then the staff form, a bare `/admin`, a wrong password, the supervisor
  join. Then the plugin switched off and on.
- `scripts/jump_check.py`: its §53 section is rewritten to the same rule (two keys and one key,
  registration open and closed: no page sends an anonymous visitor to Jump, `/` leads to the login
  page, the token door comes first). 146 assertions, green.
- The scripts that were green before are green after: `registration_check`, `token_door_check`,
  `token_door_browser_check.js`, `external_check`, `audience_check`, `toggle_check`,
  `reset_check`. `supervisor_check` fails the same two assertions as before (§59.4).

Then on a local k3s cluster running the `ctfd-standalone` image CI built from this branch, one
namespace per instance (CTFd, MariaDB, Redis), TLS ended in front and Traefik behind, the runtimes
on their own route, as on the cluster:

- A scratch instance: `registration_check` 83, `token_door_check` 67, `front_door_check` 49,
  `token_door_browser_check.js` 66, `external_check` 29, `audience_check` 24, `toggle_check` 20,
  `reset_check` 16, all green. `supervisor_check` fails its same two assertions.
- Three instances whose settings are preset (registration private, French), holding Pacman,
  LuaPong and the beginner CTF synced from their repositories' `main`:
  `token_door_browser_check.js` green on each, then
  `scripts/standalone_acceptance_check.js <base-url> <admin-pass> [runtime-id|none]`, which
  changes no setting. A stranger gets the door in French and `/register` answers 404. A code leads
  to the workshop (to the one document, on a subject that has only one), a first step is done, the
  steps show their XP, and the runtime boots in its pane from the instance's own `/runtime/<id>/`
  (Pacman, TIC-80; the CTF has none and offers no button). The token opens the same account with
  its progress from another browser, and a token nobody kept gets the code's refusal. Two codes
  each carry their campus, event and date and list their own account. None of the requests
  carries a token, and `/admin/export` holds neither a token nor a sign-in value. 61, 61 and 57
  assertions. On the scratch instance, where registration is not preset, the same script fails
  on `/register` and on nothing else, which is the assertion doing its work.
- Behind the two proxies CTFd records the visitor's own address, and an `X-Forwarded-For` the
  visitor sends is dropped by the front proxy. The throttle of §60.4 counts on both.

Not checked: `tools/provision.py setup` against a compose deploy. The local instances of this work
are k3s ones, set up by `PRESET_CONFIGS` as on the cluster, so the provisioning change is read and
linted, not run. Not checked either: a phone scanning the QR code, and the door from outside this
machine.

## 63. The certificate: progress leaves in the participant's hands (2026-11-11)

Issue #84. An account made at the token door (§61) has no name and no e-mail, so nothing outside
the instance knows what `Renard-Vert-42` did on it. Events are close and the progress made at
them must not be lost. The answer is not an export to anywhere: it is a **certificate**, the one
Epitech already hands out after a workshop, under the name the platform chose.

### 63.1 What it is

A button on the workshop pages, "Télécharger mon certificat", and a one-page PDF: the
"Certificat de participation" of Epitech's Coding Club, redrawn. A4 on its side, the blue frame,
the wordmark, the title over its green line, the name in blue capitals, one sentence, the footer.

> RENARD-VERT-42 se voit, ce jour, attribuer ce certificat. A participé à l'atelier « IA du
> fantôme de Pac-Man » le 14 novembre 2026 au sein d'Epitech Lille, et a obtenu 2000 XP en
> validant 12 étapes sur 15.

The date and the campus are the registration code's (§60) and each is left out when the code
does not say it. The sentence may change; it is four msgids and a plural in `certificate.py`.

Where the original has the campus' signatures, this one has what signs it here: a QR code and
"Signé numériquement par <address>", over a serial number.

The footer says one thing: the day the file was made, « Fait le 14 novembre 2026 ». Not the
city, which the sentence already says when the code does, and not the line about the
association that the original carries.

By default the platform holds nothing personal. The certificate is the same facts under a
pseudonym, in a file the participant chose to download. It becomes personal data only where and
when its holder hands it over with their name, which is not here.

### 63.2 The signed text

The server decides every fact and signs them as a JWS in compact form, Ed25519
(`"alg":"EdDSA"`). The payload:

| Field | What |
|---|---|
| `v` | 1 |
| `iss` | the instance's address |
| `sub` | the account's name on it |
| `iat` | when it was signed, in seconds |
| `jti` | a random serial, 16 hex characters |
| `contents` | `[{slug, title, xp, done, total}]`, one entry today |
| `event` | `{name, campus, date}`, each only when the code says it |

Counts only: not the list of steps. `xp`, `done` and `total` are `progress.py`'s, the numbers the
page shows. `contents` is a list so that the contents an instance served before (#73) can be
added without a new format.

The text is in the PDF twice: in the QR code, and as one line of text that is not drawn. A
program finds it by reading the file as text:
`eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{86}`.

### 63.3 The key

One Ed25519 key signs for every instance, so one public key checks every certificate. It is a
deploy secret, `WORKSHOP_CERTIFICATE_KEY` in the environment: the 32-byte seed in base64, or a
PEM private key. An instance deployed without it makes its own and keeps it in its config, so a
test instance still works; its certificates check against that instance's key only.

The public half is served to anybody as a JWK set at `/api/v1/workshop/certificate/key`. The
`kid` in a certificate's header is the first 16 characters of the key's RFC 7638 thumbprint.

### 63.4 Who draws what

`certificate.py` answers JSON at `/api/v1/workshop/certificate`: the signed text and every
sentence, translated. `assets/certificate.js` draws the page with `assets/pdf.js`, the writer of
§61.4, which gained a page size, a light weight (`assets/pdf-brand-light.json`, built by
`scripts/build_pdf_brand.py`, fetched by this page only), slanted text for the italics the
plugin vendors no file for, and text that is in the file without being drawn. No PDF library in
the image, no headless browser beside it.

The button is in the band of both workshop pages (`templates/workshop_certificate.html`), since a
one-document subject never shows the index. It is offered only to an account made at the token
door: any other account's name was typed by a person, and this must not be the file a real name
lands in. It stays hidden until a first step is done, and shows when the counter moves.

### 63.5 Downloading again, and who may claim it

Nothing is stored: no serial, no count. Downloading again is always possible and gives a newer
certificate of the same account. The rules belong to whoever takes the file in:

- `iss` and `sub` together name one account. `iat` orders its certificates.
- Taking in a newer certificate over an older one of the same account, by the same person, is
  accepted and replaces it.
- A second person claiming an account somebody already claimed is refused.

### 63.6 Rejected

- **Naming where the file may go.** The button, the file and the page name no other platform.
  A certificate is what it says it is; what reads it later is that reader's business.
- **Drawing the PDF on the server.** A PDF library or a headless browser in the image, for one
  page the browser already knows how to write.
- **The campus' signatures.** They are images of people's signatures, put there by a campus for
  an event its staff attended. Nobody signs here; a key does.
- **The list of steps in the payload.** Counts are what a certificate says. The list is longer
  than a QR code holds and tells more about the person than is needed.
- **One key per instance.** Whoever checks certificates would need every instance's key, and
  instances come and go.
- **Storing what was issued.** It would be a table about people's downloads, to enforce a rule
  that can only be enforced where a name is attached.

### 63.7 Checked

`scripts/certificate_check.js <base-url> <admin-pass>` (Playwright), 39 assertions on a local
instance holding the Pacman subject. The key is public and named after its thumbprint. An admin
gets no button and no certificate, a new account gets the button hidden and is refused until a
step is done, and the button shows when the counter moves. The file is ASCII, one page, read by
Ghostscript and MuPDF without a word, set in the platform's faces. The signed text read back from
the file verifies with the published key and says the account, the address, the XP and the steps
as the platform counts them. More XP, another name or another key's signature all fail. A second
download is later, under another serial, and is still made when the brand file is out of reach.

Not checked by the script: the QR code, read by hand from a render of the page (OpenCV, at 200
dpi and above). Not checked at all: a phone reading it from paper, and the look beside a
certificate printed by the original, compared by eye only.

## 64. The external door is retired (2026-11-12)

Issue #77. The external door (§42) was the way in for a group that did not come through Jump:
a hidden address, a code, and an account made from a name, an e-mail and a password. The
registration codes and the token door (§60, §61) admit the same groups, on the login page, and
store none of the three. Two doors for one job is one too many, and the one that asks for an
e-mail is the one to lose.

### 64.1 What is removed

- the route `/external/join` and its form;
- the admin page `/admin/workshop/external` and its entry in the Workshop menu: switching the
  door on, adding and retiring its codes;
- the throttle that went with the route, and its log line, which wrote an e-mail and an address;
- `scripts/external_check.py`.

The two settings, `workshop_external_codes` and `workshop_external_enabled`, are left in the
`config` table. Nothing reads them. Deleting them would need a migration that does nothing else.

### 64.2 What stays

- **The accounts.** They are ordinary participants with a password. They sign in at
  `/login?staff=1`, since the participant side of the login page has no box for a password (§62).
- **The custom field `External code`.** It is core's data, so it would stay whatever this plugin
  did. Nothing writes it any more.
- **The cohort.** `external.py` is now sixty lines: the cohort provider that reads the field
  (§59), and the list of accounts by code. An account that carries a code is still walled from
  every other cohort (§43), and the provider still loads first, so precedence is what it was.
- **Shutting a cohort out.** `/admin/workshop/codes` draws these cohorts under the registration
  codes, with the one action that still means something: ban, and un-ban. The section is drawn
  only when such accounts exist, so an instance that never opened the door sees nothing of it.
  A registration code is named by its id in that page's form and an external cohort by its code,
  a text, so they are two actions (`ban-external`, `unban-external`) and not one with two
  meanings. Banning retires nothing here: there is no code left to register with.

### 64.3 Rejected

- **Moving the accounts to registration codes.** A token account has no password and a secret
  only its browser holds (§61). These have a password and no token. Turning one into the other
  means inventing a token nobody was given.
- **Deleting `external.py` and the field.** The wall between cohorts would fall for every
  account the door made, on the day of the upgrade and without a word.
- **Keeping the admin page for its cohort list.** A menu entry called "External access" on a
  platform with no external access.

### 64.4 Checked

`scripts/audience_check.py <base-url> <admin-pass>`, 43 assertions on a local instance. It makes
the door's accounts the way an old instance holds them (a password, and the field), since the
door cannot make them any more. The wall holds as before on the scoreboard, the users list and
the profiles. `/external/join` and the old admin page are 404, asking makes no account, an
account of the door signs in. Banning one cohort from the codes page bans it alone, ends its
session, and is undone from the same page; a participant cannot post the action.
`scripts/admin_menu_check.js` now counts nine entries and opens "Registration codes".

## 65. No address kept, no wrong answer kept (2026-11-12)

Issues #79 and #80. A participant of the token door gave no name (§61). Two things CTFd keeps
about them by default say more than the workshop needs: the IP address, written on every
submission, on every tracking row and in most log lines, and the text of every answer, wrong
ones included. A lycéen types anything in a text box.

All of it is in the plugin (`privacy.py`, `quiz.py`). CTFd is not edited.

### 65.1 The address

- **Rows.** A `before_insert` listener on `Submissions` and on `Tracking`, propagated to their
  subclasses, sets `ip` to NULL. Issue #79 asked for an override of the quiz type's `solve()` and
  `fail()`; the listener does the same for every challenge type and for the row core writes
  when a challenge is opened, and cannot be forgotten by the next method somebody overrides.
- **The tracker.** Core's `before_request` tracker finds its row by address and inserts one when
  there is none. With the address gone from the row and not from the lookup, that is a new row
  on every request. So `get_ip` is rebound **in that one module** (`CTFd.utils.initialization`)
  to a function that returns nothing. The tracker then keeps one row per account and moves its
  date, which is all the plugin's "last seen" needs.
- **Logs.** `get_ip` is rebound the same way in `CTFd.utils.logging`: the `{ip}` of any format
  prints `-`. The plugin's own formats no longer ask for it either (`jump.py`, `staff.py`).
- **Already stored.** Migration `e2a94b6d1c73` sets `submissions.ip` and `tracking.ip` to NULL.
  Rows stay. It cannot be undone.
- **Left alone.** `CTFd.utils.user.get_ip` itself: core's `ratelimit` decorator and the Jump
  door's throttle key a cache entry on the address, for a minute or an hour, and that is what
  an address is for.

Side effects, accepted: the "IP addresses" list of an account in the admin panel is empty, the
count of addresses in core's statistics is meaningless, and searching users by IP finds nobody.

**Not covered:** gunicorn's access log (`ACCESS_LOG`, on in `docker-compose.yml`) and the log
of whatever proxy is in front. Behind a proxy gunicorn sees the proxy; the proxy's own log
belongs to the deployment and is not in this repository.

### 65.2 The wrong answer

For the quiz type, `fail()` and `ratelimited()` are overridden to store, in `provided`:

| Step | What is kept of a wrong answer |
|---|---|
| free text (`freeform`) | `~N`, the Levenshtein distance to the nearest accepted answer |
| instructor's code (`checkpoint`) | `~N`, the distance to the code |
| choice (`single`, `multiple`, `match`) | the choice, as sent |
| set of questions (`quizset`) | each question by its own rule, joined by `\|` |
| anything else | `~?` |

- **Same normalisation as the match**: surrounding spaces off, case ignored unless the step is
  `case_sensitive`. Several accepted answers: the smallest distance.
- **A freeform answer is a regex.** Almost always an anchored word or a few (`^ritchie$`,
  `^(ken|dennis)$`), and those are read as the texts they are. A pattern that is really a regex
  has no text to be far from: `~?`.
- **A choice is kept only if it looks like one** (option letters, pairs, commas). The page sends
  nothing else, but the API takes any string.
- **The tilde** is what tells a distance from an answer, on the staff's submissions page (which
  now says so) and for `page.py`, which re-ticks a participant's last choices and skips it.
- **The log.** Core logs `submitted <text> on <id>` for every attempt, right or wrong. A filter
  on the `submissions` logger replaces the text by `-`.

A right answer is still stored as given: it is the answer sheet's content, not the
participant's. Old rows are untouched (out of scope in #80).

**The comment of a rating step** was the last free text kept (core's `ratings` table, and the
`provided` of its solve). §67 removes it.

### 65.3 Rejected

- **Dropping the columns.** They are core's.
- **Rebinding `get_ip` everywhere.** The rate limits need it.
- **A hash of the wrong answer.** Short answers are guessable from their hash, and a hash says
  less than a distance about what went wrong.

### 65.4 Checked

`scripts/privacy_check.py <base-url> <admin-pass> [log-folder]`, 31 assertions on a local
instance with its log folder. One participant, four steps made for the run: browsing, wrong and
right answers of each kind, the rate limit. No submission has an address, the account's address
list is empty, typed wrong answers are `~N`, choices are kept, a text sent to a choice step is
`~?`, and what the run added to `submissions.log` and `logins.log` has neither an address nor
any submitted text. It fails if core's tracker or log line changes shape.

## 66. Each step says which content it belongs to (2026-11-12)

Issue #73. XP earned on old content is never erased: a rotation hides the old steps and keeps
their solves (`hide_dropped`, `hide_strangers`). But the content's name was stored once, for the
whole instance (`workshop_content`, §51.1), and a rotation replaces it. After one, a hidden step
with solves no longer said which content those solves were earned on. The XP export (§63) is to
list XP per content, old content included, and had nothing to read.

### 66.1 What is written

Each step carries a second admin-only Topic, `ws-content:<content slug>`, next to the
`ws:<subject>:<step>` one that keys it. `record_content` (`tools/sync_subject.py`) writes it, and
both syncs call it last, once what they drop is hidden:

| The step, after the sync | What it carries |
|---|---|
| visible | the content just synced, in place of whatever it carried |
| hidden, already carrying a content | unchanged |
| hidden, carrying none | the content the instance served **before** this sync |

The third line is how an instance synced before this change catches up: the first sync that
touches it reads `workshop_content` before replacing it, and the steps this very sync hides get
that name. A step that was already hidden before the instance ever recorded a content stays
bare: nothing knows where it came from, and nothing is invented.

A subject two successive workshops share stays visible across the rotation, so its steps move to
the second content. That is §51.1's accepted cost, unchanged: such a subject counts under the
content being served.

### 66.2 Why a Topic

- **The sync works through the admin API**, from the CLI or in-process from the admin page, and
  a Topic is what it already keys a step with. No column, no migration, no plugin endpoint.
- **Admin-only.** Core serves topics to admins and to nobody else.
- **Not `ws:`-prefixed**, because `existing_by_slug` and `hide_strangers` read every `ws:` topic
  as a step's key.

Rejected: a column on a plugin table keyed by challenge id (a second write path the CLI cannot
reach without a new endpoint); stamping at enqueue or solve time (the solve is core's row).

### 66.3 What does not change

Progress on the page, the scoreboard and the certificate count the visible steps, so the current
content, as before. Nothing reads the new topic yet: #81 keys a rating by it, and the export of
XP per content will list the old ones from it.

**Rollout:** one re-sync on each instance. Nothing breaks without it; the steps are just not
named until then.

### 66.4 Checked

`scripts/content_slug_check.py <base-url> <admin-pass> [content ...]` reads an instance after a
sync and changes nothing. Run on a local instance holding Pacman, synced before this change,
through the admin page and from GitHub each time:

1. sync Lua Pong: its 12 steps carry `luapong`, and the 21 Pacman steps, now hidden and bare
   until then, carry `pacman`;
2. sync Pacman again: its 21 steps are visible and carry `pacman`, the 12 hidden ones still
   carry `luapong`;
3. sync Pacman once more: nothing is written.

The composed-workshop path (`sync_workshop.py`) makes the same call and was not run: no
workshop repository was synced for this.

## 67. Feedback is a pick from a fixed list (2026-11-12)

Issue #81. A step was rated with 👍/👎 and a comment box. The comment is free text: it can hold
anything, a name included, and it was stored against the account. It is replaced by a fixed
list, and what is kept is a count that names nobody.

### 67.1 The list

Eight choices in four groups, several allowed. The key is what is stored; the label is an
English msgid, French in the catalogue.

| Group | Key | What the participant reads |
|---|---|---|
| feeling | `great`, `good` | « Super », « Bien » |
| difficulty | `too_hard`, `too_easy` | « Trop dur », « Trop facile » |
| clarity | `unclear_task`, `unclear_explanation` | « J'ai pas compris ce qu'il fallait faire », « L'explication n'est pas claire » |
| problem | `statement_error`, `not_working` | « Il y a une erreur dans l'énoncé », « Ça ne marche pas » |

- **The list is the platform's** (`choices.py`), the same on every step of every subject. A
  subject cannot add to it.
- **A key is forever**: a label can be reworded, a key cannot be renamed without splitting its
  counts.
- **In `feeling` and in `difficulty` one choice replaces the other** on the page (nobody means
  both « Trop dur » and « Trop facile »). That is the page being helpful; the server takes any
  set of keys.

### 67.2 What is kept

`workshop_step_feedback`, one row per **cohort + content + step + subject version + choice**,
holding a count. No user id, no date.

| Column | Where it comes from |
|---|---|
| `cohort` | the audience key of the account (`audience_of`, §43, §59): `cohort:<code id>` for a registration code. Empty for an account in no cohort |
| `content` | the step's `ws-content:` topic (§66); the instance's content if the step has none |
| `step` | the step's `ws:` topic; `#<challenge id>` for a step made by hand |
| `version` | the commit of the last sync (`source.last_sync`); empty for a CLI sync |
| `choice` | a key of the list, or `answered` |

`answered` counts the people who sent the list, since one person can pick three things. It is
what the report divides by.

### 67.3 Once per step

With no account on the counts, an answer cannot be found again to be changed or removed. So:

- **It is sent once.** On a closing step what says so is the solve. On any other step it is a
  row of `workshop_feedback_given` (account + step, and not one choice).
- **Only participants are counted.** An admin's or a hidden account's answer completes the step
  and writes nothing, because a test answer could not be taken out afterwards the way `scope.py`
  leaves staff out of every other report.
- **Resetting or deleting an account leaves the counts as they are.** The admin's reset (§47)
  clears their marker rows; an admin was never counted.

### 67.4 Two ways in

- **The closing step** (`quiz_type = 'rating'`): the list is the submission (`good,too_hard`),
  any valid choice completes the step, and nothing else does. `QuizChallenge.solve` counts the
  choices once the solve is in, then replaces the solve's `provided` by `-`: left as sent, the
  submission row would tie the choices to the account.
- **Any other solved step**: one muted line, « Donner mon avis », opens the same list.
  `POST /api/v1/workshop/feedback/<challenge id>` with `{"choices": [...]}`: 403 before the step
  is solved, 400 for anything not on the list, 409 the second time.

**Core's `PUT /api/v1/challenges/<id>/ratings` is refused** to anyone but an admin
(`before_request` in `choices.py`): it takes a `review`, so leaving it open would leave a way
to write a comment around the list.

**`challenge_ratings = disabled`** removes the list from the ordinary steps. A closing step
still asks: it has to stay completable, and asking is what it is for.

### 67.5 The report

`/admin/workshop/feedback` reads the new table. A step's mood is derived: `great` and `good`
are good signs, the six others name a problem, and the page shows both numbers with the
choices picked, steps with the most problems first. The page adds cohorts and versions up; the
CSV export has one line per step, cohort and version, a column per choice.

**The scope** (§50) is applied as a set of cohort keys: the cohorts of the participants the
scope covers. A count cannot be split finer than its cohort.

### 67.6 What is left behind

- **Core's `ratings` table is untouched.** Rows written before this change stay where they
  are, comments included, and no page shows them any more. Old rows are out of scope, as in
  §65; deleting them is a decision for each instance.
- **The thumbs' value is not converted** into counts: an old row has an account and no cohort
  key that can be trusted to be the one it had then.

### 67.7 Rejected

- **A row per answer with no user id.** With a date or an order, a small cohort can be read
  back to people. A count has neither.
- **Core's `Ratings` with the review left empty.** One value per account, and a user id on
  every row.
- **Letting the answer be changed.** It needs the choices kept against the account.
- **A list per subject.** Counts could not be compared across subjects, and a subject's own
  wording is free text by another road.

### 67.8 Checked

`scripts/feedback_check.py <base-url> <admin-pass>`, 52 assertions on a local instance: two
registration codes, a participant in each through the token door, three steps made for the
run. It reads core's own export to show the counts carry no account and the marker no choice.
It deletes what it made except the count rows, which nothing in the plugin deletes; they are
filed under steps that no longer exist and no page reads them.

`scripts/jump_check.py` holds the report's scope to two Jump sessions, and
`scripts/phase2_validate.py` carries the same assertions for a synced subject (not runnable
from this checkout, see CLAUDE.md).

**Rollout:** migration `f3b7c9d2a815` (two new tables, runs at start-up). No re-sync.

## 68. Saved code is encrypted in the browser (2026-11-12)

Issue #82. Work in progress (§16) is free text, and it was stored in clear. A participant can
type anything in an editor, a name included. So for an account made at the token door (§61)
the work is encrypted before it leaves the browser, with a key the server has never seen.

### 68.1 The envelope

- A **data key**, 32 random bytes, encrypts the work: AES-GCM over `JSON.stringify(keys)`, the
  same object the clear path sends.
- The data key is stored **wrapped** by the token's encryption key (§61.2), AES-GCM again.
- What goes to the server is one string:

      v1.<base64url(iv + wrapped data key)>.<base64url(iv + encrypted work)>

  with a fresh 12-byte iv on each part, and the additional data `ws-workspace-v1:key` and
  `ws-workspace-v1:data`, so one part cannot be passed off as the other.
- The data key is made at the first save and **reused** after: the browser takes it from the
  envelope it opened. Only the second part changes from save to save.

Why two keys when one would do today: sharing code with a supervisor (#85) will wrap the same
data key a second time, for the supervisor's key. Nothing already stored has to be encrypted
again for that.

### 68.2 What the server does

`workspace.py`, same table, same column, **no migration**: `data` holds an object for work in
clear and a string for sealed work.

| Account | `keys` (clear) | `sealed` |
|---|---|---|
| made at the token door | refused, 400 | stored; 413 over the cap |
| any other (staff, Jump) | stored, as before | refused, 400 |

- **The server can only cap the size.** It cannot count keys or check their type any more.
  The cap is the clear cap (512 KB) grown by base64, plus 1 KB for the wrapped key and framing.
- **A token account is refused the clear shape**, so no page, old or buggy, can write readable
  work for it.
- `GET` answers `{runtime, keys, sealed, seal, updated}`. `seal` is null for an account that
  does not seal.
- `reset.py` (§47) deletes the row as before. It used to read the row's key names to tell the
  browser what to clear; a sealed row names none, and the browser's own list of keys
  (`ws-workspace-keys`) covers it.

### 68.3 Whose key: `seal`

The browser has to know whether the key it holds is this account's: a shared PC keeps a key
in IndexedDB, and a code typed in the prompt may be a neighbour's. Asking the server would
mean sending something derived from a typed token to an endpoint, one more thing to throttle.

Instead: `seal` is the **first 16 characters of the account's stored sign-in digest**
(`signin_hash`, the SHA-256 of the sign-in value). The browser can compute the same 16
characters from any token (`derive` in `assets/token.js` returns them as `owner`) and keeps
them in IndexedDB next to the key. A match is checked on the page; nothing is sent.

It tells the signed-in account 64 bits of a digest of a value it already knows. It does not
help anybody else: it is only answered to the account's own session.

### 68.4 The page

`assets/runtime.js`, between the snapshot and the reconcile of §16.2, **before the frame
boots** (a runtime reads its storage once, at boot):

1. `seal` is null: the clear path, unchanged.
2. The key in IndexedDB carries the same `owner`: open the envelope, go on. This is every
   normal visit, and a visit on a new machine too, since the door leaves the key when the
   token is typed.
3. No key, or another account's: the pane shows a prompt instead of the runtime
   (`templates/workshop_runtime_lock.html`): « Entre ton code pour retrouver ton travail. »
   A mistyped code (checksum) and a code that is not this account's are refused on the page.
   The right one puts the key back in IndexedDB and the runtime boots with the work.
4. « Continuer sans sauvegarder »: the runtime boots with what this browser holds, nothing is
   saved, and the pane keeps a note saying so until the page is reloaded. A workshop must not
   stop on a lost sheet of paper in the middle of a session; the account itself is still lost
   at the next sign-in (§61).

- **The browser's `localStorage` copy stays in clear.** It is what the runtime reads, and it
  never left the machine anyway.
- **Closing the page.** Encryption is asynchronous and a closing page cannot wait. So the 5 s
  poll encrypts each change as it sees it, and the closing save sends the envelope already
  made. Edits of the last few seconds can miss the server; they are still in the browser, and
  §16.2 lets the local copy win at the next visit on that machine.
- **An envelope the right key does not open** (damaged, or written by hand) does not stop the
  runtime: the server's copy counts as empty and the next save replaces it.
- **A clear row of a token account** (written before this change) is read once and replaced by
  a sealed one at the next save.
- **`assets/token.js`** is new: the alphabet, the checksum, the derivation and the IndexedDB
  store moved out of `door.js`, which the pane cannot load whole. The constants are the same
  bytes; `scripts/token_door_browser_check.js` still checks the derivation against its vector.

### 68.5 Not in scope

- **Accounts with no token** (Jump, the retired external door, staff). They have no key to
  encrypt with and save in clear as before. What happens to them is decided when production
  comes back; running instances are not touched.
- **Rows already stored.** Not converted, not deleted.
- **Sharing with a supervisor** (#85).
- **Changing the token.** There is no such thing (§61): a lost token is a lost account, and
  its sealed work stays unreadable.

### 68.6 Rejected

- **A check endpoint for the typed code.** See §68.3.
- **Encrypting with the token's key directly.** Sharing would then mean giving that key away,
  or encrypting everything again.
- **Keeping the data key in its own column.** One string keeps the upsert a single write, and
  the two parts cannot drift apart.
- **Encrypting the `localStorage` copy.** The runtime reads it, and the runtimes are not ours
  to change (§14).
- **Blocking the runtime until the code is typed.** See point 4 above.

### 68.7 Checked

`scripts/sealed_workspace_check.js <base-url> <admin-pass> [path-to-playwright] [pane|window]`,
35 assertions, in the pane and in the popped-out window: the stored string holds nothing
readable and no save carries the text or a key name; the server's refusals; the same token on
a second machine; the prompt after a lost key, with a mistyped code and somebody else's code
refused and nothing sent; « continuer sans sauvegarder »; a damaged envelope; an account with
a password, in clear as before.

It ran on a local instance whose runtime dist was a stand-in page (an editor host and the real
adapter), not the real runtime. The save path does not depend on the runtime, which is the
point of §16, but the real one was not exercised here.

**Rollout:** no migration, no re-sync.

## 69. Supervisor notes (2026-11-15)

A subject can carry a note per step for the supervisor: what to check first when a participant
is stuck there. The format is the subject's own markdown (convention §3.5c).

### 69.1 Decisions

- **One file per subject**, `supervisor_notes.md`, committed encrypted as
  `supervisor_notes.md.gpg` with the subject's passphrase. Each note opens with
  `<!-- ws:note <step id> -->`. Keyed by id, not by title, so rewording a step keeps its note.
- **Shown on the answer sheet only**, behind a « Show note » button, closed by default. The
  « Hide answers » switch of a projected screen blurs an open note like the answers. Nothing
  changes on the participant pages.
- **Text and code only.** The linter refuses images, scenes, animations and linked files in a
  note, because anything uploaded is served to whoever has its URL.
- **Optional.** A subject without the file is unchanged.

### 69.2 How it works

- `tools/ws_parser.py` reads and checks the file (`split_supervisor_notes`,
  `load_supervisor_notes`, `_notes_checks`). An unknown id, a question inside a step, a second
  note for one step, an empty note and an upload are lint problems, so they stop a sync. The
  same parser is in workshop-content-tools, so subject CI gives the same answer.
- `plugins/workshop/source.py` offers `supervisor_notes.md.gpg` to the sync page with the
  `*.yaml.gpg` files: decrypted in the admin's browser, the passphrase never sent.
- `tools/sync_subject.py` posts the notes to `POST /api/v1/workshop/notes` (admin-only) with
  every challenge id of the subject. Those steps' notes are replaced, so a removed note goes
  away and another subject's notes are untouched. A sync with only the `.gpg` does not call it.
- `plugins/workshop/notes.py` keeps them in `workshop_supervisor_note`: one row per challenge,
  deleted with it (migration `9d4e2b7c6a10`). Never in a description, a hint or a topic, which
  all have participant routes. Rendered with CTFd's own `build_markdown(..., sanitize=True)`.
- `scripts/supervisor_notes_check.py` is the test: linter cases on a fixture, then the import
  and the sheet on a fresh instance.

### 69.3 Not in scope

- The notes in the answer sheet's CSV.
- A note on the introduction or on a closing step: they have no id.

## 70. PPM images (2026-11-18)

The CTF subject hides its bonus flag in its cover as plain decimal pixel values, so the cover
has to be a text PPM and has to reach the participant unchanged.

- **Decoded in the browser, not converted at sync.** `plugins/workshop/assets/ppm.js` fetches
  any `<img>` whose src ends in `.ppm`, paints it on a canvas and swaps the src for a blob. The
  upload stays the subject's file; `data-ppm-src` on the image keeps its URL.
- `workshop.css` hides an `<img>` whose src still ends in `.ppm`, so no broken-image icon shows.
- Loaded on the index and on a part page, the two places a cover is shown. No link to the file
  is added: finding it is part of that subject's challenge.
- Checked by hand on the dev instance: the cover shows on both pages and the served file has
  the same SHA-256 as the one in the subject repo.

## 71. A plain board that keeps the code door (2026-11-23)

Asked for: use the cohorts on an ordinary CTF, with the workshop pages off. Before this the
cohort wall and the privacy rules already held with the switch off (they never read it), but
the only way to be filed under a code is the token door, and off closed it.

- **A third state on the switch (§39), not a second switch.** `/admin/workshop/plugin` offers
  "Workshop", "CTF with codes" and "Off". Two switches would have allowed "workshop on, door
  off", which means nothing.
- **Stored as a second key.** `workshop_enabled` keeps its meaning and is false in the new
  state; `workshop_board_codes` tells the two kinds of off apart and is not read while the
  workshop is on. An instance that never opens the page behaves as before, and the old form
  (`enabled=on|off`) still posts.
- **What the state keeps:** the token door on the login page, `/` to the door for an anonymous
  visitor, `/admin` to the staff form, the two blueprints behind the door
  (`workshop_codes`, `workshop_tokendoor`), and "Registration codes" in the admin bar.
- **What it does not:** the workshop pages, the runtime, Jump, the sync, the certificate, and
  the whole supervisor tier (decided: no supervisor on a board). The login page no longer links
  to `/supervisor/join` when that route is a 404, which it also did in the off state.
- **Where a participant lands:** `/challenges`. While the board is closed (CTFd's start time,
  or challenge visibility set to admins) they get the waiting page, with a sentence that says
  "event" and not "workshop". Two French strings added.
- **Challenges are made by hand** in the admin panel. Nothing is synced in this state.
- **CTFd's own `/register` is left to CTFd's setting.** An account made there is behind no
  code and falls in the default audience (§43); the switch page says to set registration to
  private if the codes must be the only way in.
- **Privacy (§65) is unchanged**: no address stored, no submitted text in the logs, in every
  state.
- Checks: `scripts/board_codes_check.py` (new, 33 checks), and `toggle_check.py` now restores
  any of the three states.

## 72. Reading is never locked (2026-11-29)

Asked for by Kevin: « Il doit être possible de LIRE les étapes et les parties qui ne sont pas
encore débloquées. Lorsqu'un code de validation est correctement entré, on laisse le participant
valider le(s) prochain(s) code(s). Mais dans aucun cas une étape non validée n'empêche de consulter
les étapes suivantes. »

So a prerequisite gates **validation**, and nothing else. §13 had drawn the line at the title: a
locked step showed its name and withheld its statement, hints and quiz, and §24 had already had
to pull the part introduction across that line by hand.

### 72.1 What was withheld, and where

- `page.py` `_steps`: `"body": … if (unlocked or is_solved) else None` — no statement, short
  version, hints or control for a locked step. `REVEAL_LOCKED_TITLES` decided the title.
- `page.py` `step_body`: a 403 for a locked step, so the page could not fetch it either.
- `templates/workshop_step_body.html`: a step with no body rendered « Termine “X” pour débloquer
  cette étape. » and nothing else.
- `page.py` `_reference` and `templates/workshop_toolbox.html`: a locked step's toolbox and
  glossary sections were named, with « S'ouvre en même temps que cette étape. » instead of the
  content.
- `graph.py`: a locked node was `"???"`, name and category; `assets/graph.js` drew it as a box
  that was not a link.
- The index card of a locked part: « Jeter un oeil » and « … pour ouvrir cette partie. »

`/workshop/<doc>` itself never refused a locked part, and still does not.

### 72.2 What changed

- **Every step has a body.** `_steps` builds it whatever the state, `REVEAL_LOCKED_TITLES` is gone,
  and `step_body` serves any visible step.
- **The control waits.** A step that is neither unlocked nor solved is `waiting` in the partial:
  its form is rendered inside a `<fieldset disabled>` (a quiz's questions can be read ahead), with
  no submit button and no « Skip validation code », and a line in its place — padlock and words,
  « Termine “X” pour pouvoir valider cette étape. », X linked to where it can be done. A locked
  closing step shows that line instead of its rating list. `data-waiting` on the form makes
  `workshop_page.js` send nothing.
- **Unlocking re-renders in place**, as before: after a solve `refresh()` re-fetches every step
  whose state left `locked`, and the fresh partial has the control enabled.
- **Toolbox**: every section is shown; each entry keeps its step's state icon.
- **Parcours**: real names everywhere. On the Parcours page a locked node is a link to its step;
  on CTFd's own board it stays a box, since the board lists unlocked challenges only. Without
  `???` a locked node needed a non-colour signal, so its outline is dashed (and so is the legend
  swatch). Both tooltips are translated.
- **Index**: a locked card says « Verrouillé », its button says « Lire », and its note says
  « Termine “X” pour pouvoir valider les étapes de cette partie. »
- **CSS**: an open locked step gets the card look back (it is a page to read now, not a quiet
  row); the disabled fields are muted, the line beside them is not.

Unchanged on purpose: which step is CURRENT (still the first one that can be validated, so
`_open_states`, the runtime's step and the scroll after a solve point at the same place), the
counters, the part and card states, the answer sheet's "where they are", the Jump outbox. All of
them read solves and prerequisites, not what is shown.

### 72.3 What still protects a submission

Nothing in the page. CTFd's `POST /api/v1/challenges/attempt` checks the challenge's
`requirements.prerequisites` against the account's solves and answers 403 when one is missing
(`CTFd/api/v1/challenges.py`, in `ChallengeAttempt.post`, before the challenge class is called);
it does so for an admin too, so the admin's skip flag (§49) cannot jump a prerequisite either.
The sync writes those requirements exactly as before. Hiding the button is a courtesy.

CTFd's own `/api/v1/challenges` list still filters locked challenges (and anonymizes them, as the
sync asks). That is the board's view, which is admin-only in the navbar since §30; nothing on the
participant path reads it.

### 72.4 Hints of a locked step: shown, and revealable

Decided as part of "reading is free". A hint is text written to help with a step (convention
§3.6), and CTFd's `POST /api/v1/unlocks` has never checked the challenge's prerequisites — the
page withholding the stub was the only thing in the way, so it was never a guard. A hint revealed
early is recorded in `HintUnlocks` like any other, and a paid one costs its points the same way.

### 72.5 Checks

`scripts/phase2_validate.py` now asserts the new contract: a locked step's statement is on the
page and from `/api/v1/workshop/step/<id>`, its control is disabled with no submit button, and
CTFd still answers 403 to an attempt; the graph names locked nodes; Parcours links them. It also
fixes a check that could not fail: the old "no statement in the locked step" split the page on
`class="ws-step`, which also matches `ws-step-summary`, so it looked at an empty string.
## 73. A step's toolbox in a dialog (2026-11-29)

Asked for (Kevin): « une version intégrée à la page workshop : une modale qui s'ouvre et qui
porte uniquement sur les outils de l'étape en cours ». « Ouvrir la boîte à outils » used to open
`/toolbox` in a new tab, which holds every tool of the subject; the participant wanted the three
tools of the step in front of them.

- **The button opens a `<dialog>` over the page** with that step's sections only: its toolbox
  and, if it has one, its glossary entry (the introduction's glossary is its only reference, and
  its button must not open an empty dialog). A link at the bottom opens the whole `/toolbox` in a
  tab.
- **Rendered by the server, once.** `_body` cuts the step's regions the way `_reference` does
  (`strip_leading_heading`, `lift_leading_heading`) and the step body carries them in a
  `<template>` beside the button. Inert until used: no image fetched, no video player built. The
  endpoint that refills a step after a solve renders the same partial, so it carries it too.
  Rejected: a fetch of `/toolbox` and a cut in JS (a second parser), and an endpoint per step (a
  round trip on every click for something already rendered).
- **`showModal()`, like the image zoom.** The top layer is above the runtime pane whatever its
  z-index; the page behind becomes inert; Escape closes; Tab is wrapped inside; focus goes to the
  dialog (labelled by the step title) and comes back to the button.
- **With the runtime pane open, the dialog takes the subject's column** and leaves the code in
  sight under the backdrop, when that column is at least 560px wide; otherwise it is centred. The
  pane's frame is not touched: it keeps running and is the same frame after the dialog closes.
  Full screen on a phone (≤ 600px).
- **Animations:** the template's copy is inserted into a `.challenge-desc`, so `anim.js` builds
  the players through its MutationObserver, as for a body filled after a solve. Closing pauses
  every video and empties the dialog. `anim.js` now cancels the Escape that shrinks an
  animation shown large, so that key does not also close the dialog.
- **Progressive:** the button is still the `/toolbox#step-<id>` link. A modified click, or a page
  without the script, gets the old behaviour.
- Two French strings added (« Fermer la boîte à outils », « Voir toute la boîte à outils »).
- Checked on a local instance with Santa Shooter, in Chromium at 1300×700 and 390×844: one
  button per step that has a toolbox, label, focus in and back, Tab and Shift+Tab kept inside,
  Escape, backdrop and close button, an animation playing inside and paused and unloaded on
  close, code highlighted, the dialog beside an open TIC-80 pane and on top of it, the pane's
  frame the same after closing.
