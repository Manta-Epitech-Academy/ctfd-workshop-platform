"""Single-page workshop view (`/workshop`) — the participant-facing UI.

Replaces the modal-per-challenge board for workshop use. The whole subject is
one scrollable document:

    <workshop title>
    [ sticky stepper: part 1 › part 2 › part 3 … ]     progress at a glance
    ## <part>                      (challenge category = chapter heading)
      [ stepper: step › step › step ]                  only if the part has >1
      > <step>   accordion: statement + hints + submit
      > <step>

Why server-rendered rather than client-rendered like the Parcours page: the
statement HTML, the hint list and the quiz controls all exist server-side
already (`Challenges.html`, `Hints`, `quiz_spec`), and rendering them here
means the quiz controls have exactly one implementation for this page
(templates/workshop_step_body.html) instead of a JS copy that can drift.

The same partial is served by `/api/v1/workshop/step/<id>` so that a step
which unlocks *while the page is open* can be filled in place, without a
reload and without shipping locked statements to the browser up front.

Visibility: a locked step shows its **title** (the workshop syllabus is not a
secret — a participant should see what is coming) but never its statement,
hints or quiz. Flip REVEAL_LOCKED_TITLES to hide titles too, CTF-style.
"""
import json
import re
from itertools import groupby

from flask import (Blueprint, abort, current_app, g, jsonify, redirect,
                   render_template, request, url_for)

from CTFd.models import Hints, HintUnlocks, Submissions
from flask_babel import lazy_gettext as _l

from CTFd.utils import get_config
from CTFd.utils.challenges import get_solve_ids_for_user_id
from CTFd.utils.decorators import authed_only, during_ctf_time_only
from CTFd.utils.decorators.visibility import check_challenge_visibility
from CTFd.utils.helpers import markup
from markupsafe import escape
from CTFd.utils.user import get_current_user

# Aliased to the name this module already used: a local `documents` variable
# shadows it in three functions, and renaming those would be churn for
# nothing.
from . import choices
from .links import documents as _documents
from .links import step_href, step_pages
from .mode import is_self_serve
# The counted population and the two numbers derived from it live in
# progress.py, so the admin report and the Jump outbox count what this page
# renders rather than a second opinion of it. Aliased to the private names
# this module already used, so its call sites are unchanged.
from .progress import NON_TASK_KINDS, count_steps, counts
from .progress import id_set as _id_set
from .progress import optional_ids as _optional_ids
from .progress import ordered_challenges as _ordered_challenges
from .runtime import declared_runtime
from .runtime_options import with_start_options
# The reference material an author writes beside the step that needs it, and
# this page shows on one gathered page instead — see toolbox.py.
from .cue import place_cues
from .highlight import box_doit_section
from .toolbox import (GLOSSARY_OPEN, HERE, TOOLBOX_OPEN, lift_leading_heading,
                      split_glossary, split_toolbox, strip_leading_heading,
                      tool_names)

workshop_page = Blueprint(
    "workshop_page", __name__, template_folder="templates"
)

# A locked step still shows its name (workshop syllabus, not a CTF secret).
REVEAL_LOCKED_TITLES = True

DONE, CURRENT, TODO, LOCKED = "done", "current", "todo", "locked"
# A closing note: readable, never completable, and counted in nothing. It must
# not become CURRENT either — "in progress" is meaningless for something with
# no control.
INFO = "info"

def _prerequisites(challenge, known_ids):
    reqs = (challenge.requirements or {}).get("prerequisites", [])
    return [r for r in reqs if r in known_ids]


def _hints(challenge, account_id):
    """Hint stubs; content only for hints this account already revealed.

    Revealing goes through CTFd's native POST /api/v1/unlocks (see
    assets/workshop_page.js) so usage stays recorded in `HintUnlocks`.
    """
    unlocked = {
        u.target
        for u in HintUnlocks.query.filter_by(account_id=account_id).all()
    }
    return [
        {
            "id": h.id,
            "cost": h.cost or 0,
            "unlocked": h.id in unlocked,
            "html": h.html if h.id in unlocked else None,
        }
        for h in Hints.query.filter_by(challenge_id=challenge.id)
        .order_by(Hints.id)
        .all()
    ]


def _rating(challenge, user):
    """Whether the feedback list is offered on this step, and already sent.

    The list is sent once (choices.py): what was picked is counted without
    the account, so there is nothing to show again or to change.
    """
    return {"enabled": choices.enabled(),
            "given": choices.given(user.id, challenge.id)}


# The prose a document opens with is carried into its first exercise so an
# imported exercise is self-sufficient reading on CTFd's own board. On the
# workshop page that makes it look like the first task starts with a lecture,
# so the sync fences it and the page lifts it out — see split_context() in
# tools/sync_subject.py. HTML comments survive CTFd's renderer intact.
CONTEXT_OPEN = "<!-- ws:context -->"
CONTEXT_CLOSE = "<!-- /ws:context -->"
# The author's own short version of a step (convention §3.4), fenced by the
# sync the same way. It is shown *with* the statement and never instead of it
# — PLAN.md §25.7 — so it rides in the body rather than beside it.
RESUME_OPEN = "<!-- ws:resume -->"
RESUME_CLOSE = "<!-- /ws:resume -->"


def _split_fenced(html, open_tag, close_tag):
    """(fenced, rest) — one marked region lifted out of a challenge body."""
    if not html or open_tag not in html or close_tag not in html:
        return "", html
    before, rest = html.split(open_tag, 1)
    inside, after = rest.split(close_tag, 1)
    return inside.strip(), (before + after).strip()


def _split_context(html):
    """(lead, statement) — the fenced opening prose, and the step's own body."""
    return _split_fenced(html, CONTEXT_OPEN, CONTEXT_CLOSE)


def _lead(challenge):
    """The part's opening prose, carried by whichever step it precedes.

    Deliberately *not* part of `_body`: a body is withheld while a step is
    locked, and the lead must not be. It is the part's introduction — the same
    category as a step title, which locked steps already show, and the exercise
    after it routinely says "reuse the code above". Hiding it leaves a heading
    with nothing under it and an exercise referring to something invisible.
    """
    # place_cues: the lead is where a part says « ouvre le runtime », and the
    # launcher it points at is on this very page (cue.py).
    return markup(_split_context(place_cues(challenge.html))[0])


# What the control under a step is, and what the line beside it says. Both
# depend on the instance's mode for a checkpoint step, so both are decided here
# at request time rather than written into the content at import (PLAN.md
# §25.6).
#
# `lazy_gettext`, not `gettext`: this dict is built at import time, outside any
# request, so a translation resolved now would freeze to whatever locale the
# worker booted in. The lazy proxy resolves per request, which is also what lets
# one instance serve a French participant and an English one.
NOTES = {
    "code": _l("When your work is finished, ask the instructor for the validation code."),
    "done": _l("Nobody checks this for you: mark the step done once your work is finished."),
    "token": _l("When the tests pass, the app shows a token — paste it here to "
                "validate the step."),
}


def _answer_kind(challenge, validation):
    """Which control this step gets, and therefore what the form sends.

    `code` and `done` are the same challenge seen in the two modes: the
    instructor's code is asked for in a room, and in a self-serve instance
    there is nobody to ask, so pressing the button is the completion.
    """
    if challenge.type == "quiz":
        kind = getattr(challenge, "quiz_type", None)
        if kind == "checkpoint":
            return "done" if is_self_serve() else "code"
        return kind or "flag"
    return "token" if validation == "token" else "flag"


def _validation_modes():
    """challenge id -> the validation mode the content asked for.

    Written by the sync (`workshop_validation`), and the only way to tell a
    `token` step from a `flag` one: both are standard challenges with a static
    flag. Empty on an instance synced before that key existed, where every such
    step simply reads as a flag — which is what it looks like anyway.
    """
    raw = get_config("workshop_validation")
    if not raw:
        return {}
    try:
        modes = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return {int(k): v for k, v in modes.items() if str(k).isdigit()}


# A quiz question is one line, so it gets inline code and nothing else: a full
# markdown pass would wrap it in <p>, which cannot live inside a <label>.
_INLINE_CODE = re.compile(r"`([^`]+)`")


def _inline(text):
    # Escaped once, then wrapped: escaping the span a second time inside the
    # replacement turned `distanceX < 0` into `distanceX &lt; 0` on screen.
    # Backticks are not escaped, so the pattern still matches afterwards.
    return markup(_INLINE_CODE.sub(r"<code>\1</code>", str(escape(text))))


def _expected_counts(challenge, total):
    """How many boxes each question expects, from the answer sheet.

    Only the count is ever rendered, never the letters — the same thing an
    author used to type into the question by hand ("(2 réponses)"), derived
    instead, so the two can no longer disagree. Zero means "do not say": a
    single-choice question has radio buttons, which already say it.
    """
    answers = getattr(challenge, "quiz_answers", None) or {}
    sheet = answers.get("questions") if isinstance(answers, dict) else answers
    counts = []
    for i in range(total):
        entry = sheet[i] if sheet and i < len(sheet) else {}
        counts.append(len(entry.get("answers") or [])
                      if entry.get("kind") == "multiple" else 0)
    return counts


def _quiz_spec(challenge):
    """The spec the template renders, with the questions' inline code resolved."""
    spec = getattr(challenge, "quiz_spec", None) or {}
    if getattr(challenge, "quiz_type", None) != "quizset":
        return spec
    questions = spec.get("questions", [])
    counts = _expected_counts(challenge, len(questions))
    return {"questions": [
        dict(q,
             question=_inline(q.get("question", "")),
             expected=counts[i],
             items=[dict(it, text=_inline(it.get("text", "")))
                    for it in q.get("items", [])])
        for i, q in enumerate(questions)]}


def _quiz_given(challenge, user, solved):
    """What this participant last answered, question by question.

    Two uses, one source: a solved step shows its questions back with the
    answers that solved it, and a step reloaded mid-attempt does not lose what
    was already ticked. Read from the participant's own submissions, never from
    the answer sheet — what is shown is what they gave, right or wrong.
    """
    if getattr(challenge, "quiz_type", None) != "quizset":
        return []
    rows = Submissions.query.filter_by(account_id=user.account_id,
                                       challenge_id=challenge.id)
    if solved:
        # The one that solved it, not a later "already solved" attempt.
        rows = rows.filter_by(type="correct")
    row = rows.order_by(Submissions.id.desc()).first()
    if row is None or not row.provided:
        return []
    # A part that starts with a tilde is not an answer: it is the distance
    # kept in place of a typed one (PLAN.md §65), and there is nothing to tick.
    return [[p.strip().upper() for p in part.split(",")
             if p.strip() and not p.strip().startswith("~")]
            for part in str(row.provided).split("|")]


def _body(challenge, user, validation=None, solved=False):
    """Everything a participant needs to actually do the step."""
    # Before anything is split: a cue is a point in the prose and the author may
    # have put it in the short version as well as the statement (cue.py).
    lead, rest = _split_context(place_cues(challenge.html))
    summary, statement = _split_fenced(rest, RESUME_OPEN, RESUME_CLOSE)
    # Reference material leaves the step and is replaced by a line naming what
    # is in it (`/toolbox`). A step that opens with half a screen of reference
    # buries the work, and the same tool is needed again five steps later, where
    # scrolling back for it is how somebody loses their place.
    glossary, statement = split_glossary(statement, placeholder=HERE)
    toolbox, statement = split_toolbox(statement, placeholder=HERE)
    # The statement is handed to the template in two halves so the link can be
    # rendered exactly where the section was: after the step is introduced,
    # before the work starts.
    before, _, after = statement.partition(HERE)
    kind = _answer_kind(challenge, validation)
    return {
        # Both halves, because a toolbox fenced before « Mise en application »
        # puts the do-it section in the second one.
        "description": markup(box_doit_section(before.replace(HERE, "").strip())),
        "description_after": markup(box_doit_section(after.replace(HERE, "").strip())),
        # The names, for the line that stands where the section was. Derived
        # from the author's own titles, so the line and the section cannot
        # drift.
        "tools": [markup(name) for name in tool_names(toolbox)],
        "has_toolbox": bool(toolbox),
        # The step's own reference, rendered once more for the dialog its
        # « open the toolbox » button opens on this page (assets/
        # workshop_page.js): this step's tools only, cut the same way the
        # toolbox page cuts them (`_reference`), so a tool reads the same in
        # both places. The page carries it in an inert <template>, which loads
        # no image and starts no animation until the dialog is opened.
        "toolbox_html": markup(strip_leading_heading(toolbox)) if toolbox else "",
        "glossary_title": markup(lift_leading_heading(glossary)[0]) if glossary else "",
        "glossary_html": markup(lift_leading_heading(glossary)[1]) if glossary else "",
        # A step whose only reference is a glossary (the introduction) still
        # gets the line, or its table would vanish with no trace of where to.
        "has_glossary": bool(glossary),
        # The author's short version, folded open above the statement. A
        # summary, never a substitute: §24 is what happens when a step's own
        # words are withheld from the person reading it.
        "summary": markup(summary),
        "hints": _hints(challenge, user.account_id),
        "quiz_type": getattr(challenge, "quiz_type", None),
        "quiz_spec": _quiz_spec(challenge),
        "quiz_given": _quiz_given(challenge, user, solved),
        "answer_kind": kind,
        "note": NOTES.get(kind, ""),
        "rating": _rating(challenge, user),
    }


def _steps(user):
    solved = set(get_solve_ids_for_user_id(user.id))
    challenges = _ordered_challenges()
    known = {c.id for c in challenges}
    names = {c.id: c.name for c in challenges}
    optional = _optional_ids()
    free = _free_ids()
    final_id = _final_step_id()
    validation = _validation_modes()

    steps, current_taken = [], False
    for c in challenges:
        prereqs = _prerequisites(c, known)
        unlocked = set(prereqs).issubset(solved)
        is_solved = c.id in solved

        informational = getattr(c, "quiz_type", None) in NON_TASK_KINDS
        if not unlocked:
            state = LOCKED
        elif is_solved:
            # A rated outro reads as done; a plain note is never solved at all.
            state = DONE
        elif informational:
            state = INFO
        elif c.id in free or c.id in optional:
            # Available, but not "the" next thing, so it never takes CURRENT and
            # never auto-opens. A free chapter opens several at once and its
            # author said explicitly they may be done in any order — naming one
            # "current" would pick whichever happens to be first in source
            # order, the linear reading they refused. A bonus step is skippable
            # by definition, so pointing the participant at it over the required
            # work that follows gets the priority backwards.
            state = TODO
        elif not current_taken:
            state, current_taken = CURRENT, True
        else:
            state = TODO

        step = {
            "id": c.id,
            "name": c.name if (unlocked or is_solved or REVEAL_LOCKED_TITLES) else "???",
            "category": c.category,
            "points": c.value,
            "type": c.type,
            "state": state,
            "solved": is_solved,
            "counts": counts(c, optional),
            # Distinct from `counts`, which is also false for a plain note: this
            # one means "bonus work", and it is what the step summary shows. A
            # participant who does not read the chapter intro has no other way
            # to tell four skippable steps from three required ones.
            "optional": c.id in optional,
            # The closing step of the last part ends the workshop; the others
            # end a part, and say so.
            "final": final_id is not None and c.id == final_id,
            "unlocked": unlocked,
            # what the participant must finish first, so a locked step explains
            # itself instead of just refusing. `_resolve_links` adds the href.
            "blocked_by": [{"id": p, "name": names[p]}
                           for p in prereqs if p not in solved],
            # Teaching prose, not a statement: always rendered (see _lead).
            "lead": _lead(c),
            "body": (_body(c, user, validation.get(c.id), is_solved)
                     if (unlocked or is_solved) else None),
        }
        steps.append(step)
    return steps


def _aggregate(members):
    """State and progress of a group of steps — a category, or a document.

    Exactly one step in the whole workshop is CURRENT, so exactly one group is
    "in progress"; the groups after it are TODO or LOCKED. That is what makes
    the index readable at a glance: one card says "you are here".
    """
    done, total = count_steps(members)
    if not total:
        # A group of pure reading (the outro): it has no score to show.
        state = LOCKED if all(s["state"] == LOCKED for s in members) else INFO
    elif done == total:
        state = DONE
    elif any(s["state"] == CURRENT for s in members):
        state = CURRENT
    elif all(s["state"] == LOCKED for s in members):
        state = LOCKED
    else:
        state = TODO
    return {"state": state, "done": done, "total": total}


LEAD_TITLE = re.compile(r"\A\s*<p>\s*<strong>(.*?)</strong>\s*</p>", re.S)

# Parts already warned about below. A dropped introduction is a property of the
# content, so it is the same on every render; saying so once per part is the
# whole of what an author or a maintainer needs.
_warned_parts = set()


def _part_lead(members, name, page_title):
    """The opening prose of a part, lifted out of its first step.

    The parser prefixes that prose with its own heading, which is usually
    either the part heading or the document's — printing it again above the
    steps would say the same thing three times, so a leading bold line that
    repeats one of them goes.

    Only the part's FIRST lead is rendered, because the page has one place to
    put an introduction. Prose an author writes further down a part is attached
    by the parser to the step that follows it and then dropped here, which is
    §24 one layer up: content on the wrong side of a line. No subject hits it
    today, and the fix belongs in the page's shape rather than in this function,
    so the honest thing meanwhile is to say so out loud — silence is exactly how
    §24 shipped.
    """
    leads = [s["lead"] for s in members if s.get("lead")]
    if len(leads) > 1 and name not in _warned_parts:
        # Once per part, for the same reason `runtime.py` warns once per
        # (id, version): this runs on every render of every workshop page, and
        # a standing content problem must not cost a log line per page view
        # with two thousand participants on an instance.
        _warned_parts.add(name)
        current_app.logger.warning(
            "workshop: part %r carries %d introductions and the page shows one "
            "— the prose before every step after the first is not rendered "
            "anywhere (PLAN.md §24, §30)", name, len(leads))
    lead = leads[0] if leads else ""
    if not lead:
        return ""
    m = LEAD_TITLE.match(lead)
    repeats = {(name or "").strip(), (page_title or "").strip()} - {""}
    if m and m.group(1).strip() in repeats:
        lead = lead[m.end():].lstrip()
    return markup(lead)


def _parts(steps, page_title=None):
    """Group consecutive steps by category — the chapter headings of the subject."""
    parts = []
    for index, (category, group) in enumerate(
        groupby(steps, key=lambda s: s["category"]), start=1
    ):
        members = list(group)
        parts.append({"index": index, "name": category, "steps": members,
                      "lead": _part_lead(members, category, page_title),
                      **_aggregate(members)})
    return parts


def _free_ids():
    """Steps belonging to a `topology: free` chapter — a menu, not a chain.

    Membership comes from the sync rather than being inferred from the graph:
    sharing a prerequisite does not mean two steps are alternatives (every
    hostless quiz shares the intro gate with the first exercise), and guessing
    it wrong costs the page its "you are here" marker.
    """
    return _id_set("workshop_free")


def _final_step_id():
    """The closing step that ends the subject, not just a part.

    Each document gets its own closing step, so a multi-part subject has
    several; only the last one is the end of the workshop, and only it should
    ask how the workshop went. Written by the sync, which is what knows the
    document order.
    """
    raw = get_config("workshop_final_step")
    # `get_config` hands back an int when the stored string is all digits
    # (CTFd/utils/__init__.py:51), so this one arrives already parsed — unlike
    # the id *lists* (progress.id_set), which stay strings and need json.loads.
    if isinstance(raw, int):
        return raw
    try:
        return json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None


def _intro_step_id():
    """The entrypoint step, when the index shows it instead of part 1.

    `intro.md` has no exercises, so it is on no part page; the sync either
    folds it into the first part (the old shape, and still what an advanced
    subject does with its own) or names it here, and then the index renders it
    above its cards. None means the old shape, so an instance synced before
    this config existed keeps working unchanged.

    Parsed like `workshop_final_step`, and for the same reason: `get_config`
    hands an all-digit string back as an int.
    """
    raw = get_config("workshop_intro_step")
    if isinstance(raw, int):
        return raw
    try:
        return json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None


def _subjects():
    """How each subject presents itself (`workshop_subjects`, §3.2b).

    `{slug: {title, summary, tagline, media, poster, mascot}}`, written by the
    sync from the subject's own `cover:` block or derived from what it already
    had. Empty for an instance synced before covers existed — the band then
    renders with its title alone, which is what it did before.
    """
    raw = get_config("workshop_subjects")
    if not raw:
        return {}
    try:
        subjects = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return subjects if isinstance(subjects, dict) else {}


def subject_styles():
    """The stylesheets the synced subjects ship (`workshop_subjects[*].style`, §3.2c).

    Every subject's, on every workshop page: a workshop of several subjects
    reads them side by side, and an author scopes their rules under their own
    class names, so two sheets do not fight. Empty for a subject that declares
    none, or an instance synced before the key existed.
    """
    return [s["style"] for s in _subjects().values()
            if isinstance(s, dict) and isinstance(s.get("style"), str) and s["style"]]


def instance_title():
    """What this instance calls itself, on every page that has no title of its own.

    The CTFd instance name until a subject is synced onto it, then that
    subject's own title. An instance named "CTF 1000" that serves exactly one
    subject *is* that subject to everyone reading it: the participant arrived
    for « IA du fantôme de Pac-Man », not for the box it is deployed in.

    Only when there is exactly one. A workshop of several subjects has no
    single name to borrow (PLAN.md §19) and the instance's own name is then the
    only thing that describes the whole of it, which is also the case before
    any sync has run.
    """
    if "ws_instance_title" not in g:
        titles = [t for t in ((s or {}).get("title") for s in _subjects().values()) if t]
        g.ws_instance_title = (titles[0] if len(titles) == 1
                               else (get_config("ctf_name") or ""))
    return g.ws_instance_title


# The endpoints that must NOT be handed a default `title`.
#
# All three render this plugin's templates/page.html, which gates its brand band
# on `{% if title %}` (§36). An authored Page passes its own title and gets a
# band; `/tos` and `/privacy` pass none and are meant to get none — they are a
# wall of legal text, not a destination with a name.
#
# `views.tos` and `views.privacy` are separate endpoints from `views.static_html`
# (CTFd/views.py:367, :379), which is easy to miss: the first version of this
# listed only `static_html` and would have given both of them a band titled
# after the subject.
NO_DEFAULT_TITLE = ("views.static_html", "views.tos", "views.privacy")


def _cover_for(subject, documents=None, doc_slug=None):
    """The cover to show, most specific first.

    A document may carry its own (a second part is not the same promise as the
    subject's front page); otherwise the subject's, which is always at least
    derived. The documents already record which subject they belong to, so the
    join needs nothing new.
    """
    if doc_slug and documents:
        doc = next((d for d in documents if d.get("slug") == doc_slug), None)
        if doc and doc.get("cover"):
            return doc["cover"]
    cover = _subjects().get(subject) or {}
    if doc_slug and cover:
        # A part falls back to the subject's picture — the workshop keeps one
        # face on every screen — but not to its tagline. That sentence is the
        # front door's promise about the whole subject; repeated over each part
        # it says the same thing three times and stops being read.
        cover = {k: v for k, v in cover.items() if k != "tagline"}
    return cover


def _resolve_links(steps, docs, visible_ids):
    """Point every "finish X first" at the page where X can actually be done.

    A per-document route shows one slice of the chain, so the step that blocks
    it usually lives on another page. Naming it is not enough: a locked page
    whose only explanation names something not on it reads as broken rather
    than as not-yet.
    """
    pages = step_pages(docs)
    # Whose step it is, for a blocker that belongs to another subject. A subject
    # placed `after` two twins waits on two closing steps with the same title,
    # and « finish "Going further", "Going further" » names nothing.
    owner = {cid: (d.get("subject"), d.get("subject_title") or d.get("subject"))
             for d in docs for cid in d["challenge_ids"]}
    for step in steps:
        mine = owner.get(step["id"], (None, None))[0]
        for blocker in step["blocked_by"]:
            theirs, title = owner.get(blocker["id"], (None, None))
            if theirs and theirs != mine and not blocker.get("subject"):
                blocker["subject"] = title
                blocker["name"] = f"{title} > {blocker['name']}"
            # A blocker already on this page is a local anchor; anything else
            # gets the page it can actually be done on (links.step_href), which
            # is the same URL the Parcours graph sends its nodes to.
            blocker["href"] = (f"#step-{blocker['id']}"
                               if blocker["id"] in visible_ids
                               else step_href(blocker["id"], pages))


def _open_states(steps):
    """Which steps start unfolded.

    The current step, normally. But a part can be entirely locked (part 2 before
    part 1 is finished), and a page of collapsed padlocks with nothing open is
    indistinguishable from a read-only page — so unfold the first one, which is
    the one carrying the explanation and the link out.
    """
    for step in steps:
        step["open"] = step["state"] == CURRENT
    if steps and not any(s["open"] for s in steps):
        blocked = next((s for s in steps if s["state"] == LOCKED), None)
        if blocked is not None:
            blocked["open"] = True


def _runtime_for(subject):
    """The runtime declaration, with this subject's parameters applied.

    One dist serves every subject that shares a runtime; what differs is which
    machine to boot, and that travels per subject (PLAN.md §19.2). A page
    belonging to a subject therefore hands the frame *its* parameters, not the
    first subject's.
    """
    runtime = declared_runtime()
    if not runtime:
        return None
    params = (runtime.get("subjects") or {}).get(subject)
    if params:
        # The address carries the start-up options, so it follows the
        # parameters: this subject's, not the first subject's.
        runtime = {**runtime, "params": params,
                   "src": with_start_options(runtime["base_src"], runtime["id"],
                                             params)}
    return runtime


def _render(user, keep_ids=None, title=None, subject=None, next_doc=None, parts_left=False,
            doc_slug=None):
    steps = _steps(user)
    if keep_ids is not None:
        steps = [s for s in steps if s["id"] in keep_ids]
    documents = _documents()
    _resolve_links(steps, documents, {s["id"] for s in steps})
    _open_states(steps)
    solved_count, total_count = count_steps(steps)
    return render_template(
        "workshop_page.html",
        parts=_parts(steps, title),
        documents=documents,
        page_title=title,
        # `title` is what base.html puts in <title>; the heading below comes
        # from `page_title`. Passing both keeps the tab and the h1 saying the
        # same thing on a page that has a name of its own (a part), and the
        # instance's name on the one that does not.
        title=title or instance_title(),
        cover=_cover_for(subject, documents, doc_slug),
        # Only a document-scoped view can offer the pop-out, since the route it
        # opens is per document (see `workshop_runtime` below).
        doc_slug=doc_slug,
        runtime=_runtime_for(subject),
        # The step's « open the toolbox » link carries it, so the toolbox page
        # shows this subject's boxes and not its twin's.
        subject=subject,
        solved_count=solved_count,
        total_count=total_count,
        # Finishing the last step of a document used to be a dead end — the
        # in-page stepper only ever links within the current document, and
        # hiding the per-document navbar links (sync_subject.py) removed the
        # one accidental way most participants found the next part. Only a
        # document-scoped view (`keep_ids` given by `workshop_document`) has a
        # "next" to name: the single-page fallback (a subject synced before
        # per-document routes existed) has no next document, and the index
        # (`workshop_index.html`) already IS the switcher.
        document_scoped=keep_ids is not None,
        # The *initial* state only. A solve never reloads this page
        # (assets/workshop_page.js patches it in place), and the moment the cue
        # is needed is the moment the last step turns green — so the section is
        # rendered either way and the same counters that drive the progress bar
        # decide whether it is showing.
        document_complete=(keep_ids is not None and total_count > 0
                           and solved_count == total_count),
        next_doc=next_doc,
        parts_left=parts_left,
    )


# Lazily translated for the same reason as NOTES above: built at import time,
# read per request.
CARD_TEXT = {
    DONE: (_l("Completed"), _l("Review")),
    CURRENT: (_l("In progress"), _l("Continue")),
    TODO: (_l("Not started"), _l("Start")),
    INFO: (_l("Just something to read"), _l("Read")),
    LOCKED: (_l("Locked"), _l("Preview")),
}


def _index_cards(user, documents, visible_ids=frozenset()):
    """One card per part: where it stands, and what opens it if it is locked.

    Built from the same `_steps` pass as the part pages, so the two can never
    disagree about what is unlocked.

    `visible_ids` is what this page renders itself — the introduction, when the
    sync left it off every part page. A card blocked by it then links to the
    anchor a few centimetres above rather than sending the reader to a part
    page to find it.
    """
    steps = _steps(user)
    # Anything not on this page gets the part page it lives on rather than a
    # local anchor.
    _resolve_links(steps, documents, visible_ids=set(visible_ids))

    cards = []
    for index, doc in enumerate(documents, start=1):
        ids = set(doc["challenge_ids"])
        members = [s for s in steps if s["id"] in ids]   # board order
        card = {"index": index, "title": doc["title"], "slug": doc["slug"],
                "href": f"/workshop/{doc['slug']}", **_aggregate(members)}
        # A locked part names what its first locked step waits on — all of it.
        # That step is the part's door, and a door can wait on several things:
        # a bonus placed `after` two subjects names both closing steps, and
        # naming the first alone sent the reader to finish PyPong when LuaPong
        # was the other half of the answer. Within a part the chain is linear,
        # so this is a short list, not the six ids of a whole chapter.
        blocked = next((s for s in members if s["state"] == LOCKED), None)
        card["blocked_by"] = list(blocked["blocked_by"]) if blocked else []

        # One step is CURRENT in the whole workshop, the first open one in board
        # order, and `_aggregate` passes that on: one card says "you are here".
        # That holds while parts follow each other. With subjects offered as a
        # choice several parts are open at once, and marking only the first as
        # the one to start tells the reader the others are not for now. Every
        # part with a step that can be done right away is a way forward.
        #
        # "Can be done right away" is about the part's first unfinished step,
        # not any of them: a quiz written at document level is open from the
        # first minute in a part whose exercises are still locked, and that
        # part is not one to start.
        first = next((s for s in members if s["counts"] and not s["solved"]), None)
        if card["state"] == TODO and first is not None and first["state"] != LOCKED:
            card["state"] = CURRENT

        card["label"], card["action"] = CARD_TEXT[card["state"]]
        if card["state"] == CURRENT and not card["done"]:
            # Open, and nothing done in it yet: "In progress / Continue" would
            # be a lie about work that has not started.
            card["label"], card["action"] = _l("Available now"), _l("Start")
        card["subject"] = doc.get("subject") or ""
        card["subject_title"] = doc.get("subject_title") or ""
        cards.append(card)
    return cards, steps


def _subject_groups(cards, subjects=None):
    """Cards grouped by subject, for a workshop that has more than one.

    A workshop is a starter subject and then advanced ones (PLAN.md §19), and a
    flat grid of eight cards hides that shape. Grouping shows it, and each group
    carries its own progress: telling somebody who just finished the whole
    starter that they are at 40% is discouraging and wrong (§19, D5).

    Returns [] for a single-subject workshop, which keeps its flat grid.
    """
    if len({c["subject"] for c in cards}) < 2:
        return []
    groups = []
    for card in cards:
        if not groups or groups[-1]["subject"] != card["subject"]:
            groups.append({"subject": card["subject"],
                           "title": card["subject_title"] or card["subject"],
                           "cards": []})
        groups[-1]["cards"].append(card)
    for index, group in enumerate(groups, start=1):
        group["index"] = index
        # What the manifest said this subject is (`role`, written by the
        # workshop sync): the starter, the next one in a sequence, or one of
        # several to choose from. An instance synced before roles were stored
        # falls back to position, which is what this page used to assume.
        group["role"] = ((subjects or {}).get(group["subject"], {}).get("role")
                         or ("starter" if index == 1 else "next"))
        # Parts are numbered within their subject: "Part 2" for the first part
        # of the second subject would be counting the wrong thing.
        for number, card in enumerate(group["cards"], start=1):
            card["index"] = number
        group["done"] = sum(c["done"] for c in group["cards"])
        group["total"] = sum(c["total"] for c in group["cards"])
        states = {c["state"] for c in group["cards"]}
        group["state"] = (DONE if states == {DONE}
                          else LOCKED if states == {LOCKED}
                          else CURRENT)
    return groups


@workshop_page.route("/workshop")
@during_ctf_time_only
@check_challenge_visibility
@authed_only
def workshop():
    """The workshop entry point, which depends on how the subject is shaped.

    One part: there is nothing to choose, so go straight to it — an index of a
    single card is a click that teaches nothing. Several parts: an index of
    cards, which is the only page that shows the shape of the whole workshop.
    No parts at all (a subject synced before per-document routes existed): the
    old behaviour, every step in one page.
    """
    user = get_current_user()
    documents = _documents()
    if not documents:
        return _render(user)
    if len(documents) == 1:
        return redirect(url_for("workshop_page.workshop_document",
                                doc_slug=documents[0]["slug"]))

    # The introduction, when the sync put it here instead of at the top of
    # part 1 (`workshop_intro_step`). It is a step like any other — the same
    # body, the same « J'ai lu » control, the same gate on everything after it
    # — rendered above the cards instead of inside one of them.
    intro_id = _intro_step_id()
    cards, steps = _index_cards(user, documents,
                                visible_ids={intro_id} if intro_id else set())
    intro = (next((s for s in steps if s["id"] == intro_id), None)
             if intro_id else None)
    if intro is not None:
        # Folded once it has been acknowledged: it is then a page of text
        # between the reader and the cards they came for.
        intro["open"] = not intro["solved"]
    index_solved, index_total = count_steps(steps)
    subjects = _subjects()
    # The index belongs to the workshop, not to one subject, so it shows the
    # starter's cover: it is the first thing anyone does, and it is what the
    # instance is titled after. With several subjects each still gets its own
    # section below (PLAN.md §19, D5).
    #
    # A one-step starter has no part, so it is not among the documents; its
    # role says it is the starter all the same.
    first_subject = (next((slug for slug, cfg in subjects.items()
                           if cfg.get("role") == "starter"), None)
                     or next((d.get("subject") for d in documents
                              if d.get("subject")), None))
    return render_template(
        "workshop_index.html",
        cards=cards,
        groups=_subject_groups(cards, subjects),
        subjects=subjects,
        cover=subjects.get(first_subject) or {},
        page_title=instance_title(),
        title=instance_title(),
        intro=intro,
        solved_count=index_solved,
        total_count=index_total,
    )


def _reference(user, subject=None):
    """(glossary, tools) — the two sections of the toolbox page.

    `subject` narrows the page to one subject of a workshop, which is what a
    step's own « open the toolbox » link asks for: twin subjects (PyPong and
    LuaPong) have the same step titles, and a reader sent from one of them
    does not want to tell « Prise en main de TIC-80 » from « Prise en main de
    TIC-80 ». The navbar entry asks for nothing and gets everything. With
    several subjects every entry is titled by its subject either way.

    States come from the same `_steps` pass every other view uses, so a tool is
    open here exactly when its step is open on the workshop page. The content
    is read from the challenge rows instead, because a locked step has no body
    in `_steps` and this page still names it: knowing that step 7 brings a tool
    is not the same as being handed it, and a page that grows new rows as you
    go gives no sense of what the subject holds.
    """
    steps = {s["id"]: s for s in _steps(user)}
    docs = _documents()
    pages = step_pages(docs)
    owner = {cid: (d.get("subject"), d.get("subject_title") or d.get("subject"))
             for d in docs for cid in d["challenge_ids"]}
    several = len({slug for slug, _ in owner.values() if slug}) > 1
    glossary, tools = [], []
    for challenge in _ordered_challenges():
        step = steps.get(challenge.id)
        if step is None:
            continue
        slug, subject_title = owner.get(challenge.id, (None, None))
        if subject and slug != subject:
            continue
        open_to_them = step["unlocked"] or step["solved"]
        name = step["name"]
        if several and subject_title:
            name = f"{subject_title}: {name}"
        entry = {"id": challenge.id, "name": name, "state": step["state"],
                 "href": step_href(challenge.id, pages), "locked": not open_to_them}
        if open_to_them:
            region, rest = split_glossary(challenge.html)
            toolbox, _ = split_toolbox(rest)
            if region:
                heading, body = lift_leading_heading(region)
                glossary.append({**entry, "html": markup(body),
                                 "title": markup(heading) if heading else ""})
            if toolbox:
                tools.append({**entry, "html": markup(strip_leading_heading(toolbox)),
                              "tools": [markup(n) for n in tool_names(toolbox)]})
        else:
            # The markers are read from the source, not from the rendered body:
            # nothing of a locked step's content is built here, let alone sent.
            source = challenge.description or ""
            if GLOSSARY_OPEN in source:
                glossary.append({**entry, "html": "", "tools": []})
            if TOOLBOX_OPEN in source:
                tools.append({**entry, "html": "", "tools": []})
    return glossary, tools


@workshop_page.route("/toolbox")
@during_ctf_time_only
@check_challenge_visibility
@authed_only
def toolbox():
    """Every tool and every glossary entry of the subject, in reading order.

    Its own route rather than `/workshop/toolbox`: that one is a document slug,
    and a part named "toolbox" would shadow this page — or this page would
    shadow the part, depending on which rule Werkzeug picked.
    """
    user = get_current_user()
    # `?subject=<slug>`: one subject of a workshop, the way a step's own link
    # asks for it. An unknown slug, or one on a single-subject instance, means
    # the whole page, never an empty one.
    subjects = _subjects()
    wanted = (request.args.get("subject") or "").strip()
    subject = wanted if wanted in subjects and len(subjects) > 1 else None
    glossary, tools = _reference(user, subject)
    return render_template(
        "workshop_toolbox.html",
        glossary=glossary,
        tools=tools,
        subject=subject,
        subject_title=(subjects.get(subject) or {}).get("title") or subject,
        page_title=instance_title(),
        title=instance_title(),
    )


def _routes_after(user, docs, doc):
    """(open, left) — where a participant can go once `doc` is finished.

    `open` is every other part with work left that they could start at that
    moment, `left` whether any part has work left at all. Both are computed as
    if `doc` were complete, whatever its state now: the completion block is
    rendered with the page and only revealed when the last step turns green,
    without a reload, so it has to be right about a future it cannot wait for.

    The part that follows in the list is not the answer. In a workshop of
    free-choice subjects it may be locked (a bonus that waits on a subject not
    started yet) while another one is open, and offering it sends the reader
    to a page of padlocks.
    """
    solved = set(get_solve_ids_for_user_id(user.id)) | set(doc["challenge_ids"])
    ordered = _ordered_challenges()            # board order
    known = {c.id for c in ordered}
    skipped = _optional_ids()
    open_parts, left = [], False
    for other in docs:
        if other is doc:
            continue
        ids = set(other["challenge_ids"])
        todo = [c for c in ordered
                if c.id in ids and c.id not in solved and c.id not in skipped
                and getattr(c, "quiz_type", None) not in NON_TASK_KINDS]
        if not todo:
            continue
        left = True
        # Open means its *first* unfinished step can be done, not any of them.
        # A quiz written at document level waits on the introduction alone, so
        # it is unlocked from the first minute in a part whose exercises are
        # still two parts away, and "any step" called that part a way forward.
        if set(_prerequisites(todo[0], known)) <= solved:
            open_parts.append(other)
    return open_parts, left


@workshop_page.route("/workshop/<doc_slug>")
@during_ctf_time_only
@check_challenge_visibility
@authed_only
def workshop_document(doc_slug):
    """One part of the subject. Same page, filtered to that document's steps.

    Progress is counted within the part, so each one reads "3 / 10" on its own
    rather than as a slice of the whole subject.
    """
    docs = _documents()
    doc = next((d for d in docs if d["slug"] == doc_slug), None)
    if doc is None:
        abort(404)
    # One way forward: name it. Several, or none that is open yet: the index is
    # where a choice is made, so send the reader back to it.
    user = get_current_user()
    open_parts, left = _routes_after(user, docs, doc)
    next_doc = None
    # Inside a subject the parts follow each other, and the one after this is
    # the way forward whatever else happens to be open (a quiz skipped in an
    # earlier part does not make this a crossroads). The choice only exists
    # when leaving a subject.
    following = docs[docs.index(doc) + 1] if docs.index(doc) + 1 < len(docs) else None
    if (following is not None and following in open_parts
            and following.get("subject") == doc.get("subject")):
        open_parts = [following]
    if len(open_parts) == 1:
        next_doc = dict(open_parts[0])
        # A part of another subject says whose it is: twin subjects name their
        # parts alike, and « next part: Créer votre mini jeu » at the end of a
        # part called « Créer votre mini jeu » reads as a loop.
        owner = next_doc.get("subject_title") or next_doc.get("subject")
        if owner and next_doc.get("subject") != doc.get("subject"):
            next_doc["title"] = f"{owner} > {next_doc['title']}"
    keep_ids = set(doc["challenge_ids"])
    # The index renders the introduction itself, so it does not belong here as
    # well. A sync from this version already leaves it out of every document;
    # discarding it here is what keeps an instance consistent in between, when
    # the config names a step the old document list still contains.
    #
    # Never for a single-part subject, whose `/workshop` redirects straight
    # here: there is no index to have shown it, and dropping it would leave the
    # step that gates the whole subject on no page at all. The sync does not
    # produce that combination; this is the page refusing to be the one that
    # strands a step if a stale config ever says otherwise.
    intro_id = _intro_step_id()
    if intro_id is not None and len(docs) > 1:
        keep_ids.discard(intro_id)
    return _render(user, keep_ids=keep_ids,
                   title=doc["title"], subject=doc.get("subject"),
                   next_doc=next_doc, parts_left=left, doc_slug=doc_slug)


@workshop_page.route("/workshop/<doc_slug>/runtime")
@during_ctf_time_only
@check_challenge_visibility
@authed_only
def workshop_runtime(doc_slug):
    """The runtime on a page of its own — the pop-out (PLAN.md §14.2, §30).

    The pane is a real split, and half a viewport is not enough room to work in
    on a small laptop. This is the same host, the same protocol and the same
    work-in-progress snapshot, laid out full width; which of the two a
    participant gets is their choice, defaulted by viewport width.

    Per document, not per instance, because the frame boots with the *subject's*
    parameters (§19.2) and a document is what says which subject. A subject
    synced before per-document routes existed therefore has no pop-out and keeps
    the split pane; the page simply renders no control for it.

    The path is `/workshop/<doc_slug>/runtime` rather than a literal under
    `/workshop/`: `/workshop/runtime` would shadow a document whose slug is
    `runtime`, and a route that quietly eats a legal slug is a bug waiting for
    the author who writes `runtime.md`.
    """
    doc = next((d for d in _documents() if d["slug"] == doc_slug), None)
    if doc is None:
        abort(404)
    runtime = _runtime_for(doc.get("subject"))
    if runtime is None:
        # Nothing declared, or the dist is not built here (runtime.py says so in
        # the log and on the sync page). Either way there is no frame to show,
        # and a blank host page would be worse than a 404.
        abort(404)
    return render_template("workshop_runtime.html", runtime=runtime, doc=doc)


@workshop_page.route("/api/v1/workshop/step/<int:challenge_id>", methods=["GET"])
@during_ctf_time_only
@check_challenge_visibility
@authed_only
def step_body(challenge_id):
    """Body of a step that just unlocked — same partial the page renders."""
    user = get_current_user()
    step = next((s for s in _steps(user) if s["id"] == challenge_id), None)
    if step is None:
        abort(404)
    if step["body"] is None:
        abort(403)
    return jsonify({
        "success": True,
        "data": {
            "id": step["id"],
            "name": step["name"],
            "html": render_template("workshop_step_body.html", step=step),
        },
    })


def load_page(app):
    app.register_blueprint(workshop_page)
    # Templates need the same fallback the views use: a page rendered without a
    # `page_title` still has to name something, and `Configs.ctf_name` was that
    # something until a subject was synced onto the instance.
    app.jinja_env.globals["workshop_title"] = instance_title
    # The subject's own stylesheet (§3.2c), linked by the templates' `stylesheets`
    # block. A global, like the title: read at render time, so a sync shows up on
    # the next request without a restart.
    app.jinja_env.globals["workshop_subject_styles"] = subject_styles

    @app.context_processor
    def _title_default():
        """Give every page a `title`, so core's `base.html` stops falling back.

        `base.html` renders `{{ title or Configs.ctf_name }}` and most views
        pass no title, which is why the browser tab said "CTF 1000" on the login
        page of an instance whose whole content is one subject (§45).

        A context processor and not a hundred `render_template` arguments: a
        view this plugin does not own cannot be given one. Flask restores the
        explicit context last (`Flask.update_template_context`), so a view that
        *does* pass `title` — a part page, an authored Page — keeps its own and
        this is only ever the fallback.
        """
        if request.endpoint in NO_DEFAULT_TITLE:
            return {}
        return {"title": instance_title()}
