/* Behaviour of the single-page workshop view (/workshop, see page.py).
 *
 * Everything happens in place: answering a step updates the steppers, fills in
 * whatever it unlocked and moves the participant to the next step, with no
 * page reload and no modal. Server state is re-read from
 * /api/v1/workshop/graph after each solve, so the page never guesses what a
 * solve unlocked — CTFd remains the source of truth.
 * All strings English (CLAUDE.md); i18n later.
 */
(function () {
  var ROOT = null;

  // Read once from the JSON islands the templates render. Both fall back to an
  // empty object, so a page served before they existed still runs and simply
  // shows the English source text.
  function island(id) {
    var el = document.getElementById(id);
    if (!el) return {};
    try {
      return JSON.parse(el.textContent) || {};
    } catch (e) {
      return {};
    }
  }
  var COVER = island("ws-page-data").cover || {};
  var I18N = island("ws-i18n");

  // Strings come from the server, already translated, through the JSON island —
  // there is no second translation mechanism in the browser. The fallback is
  // the English source text, so a page rendered before the island existed still
  // says something sensible rather than a key.
  function t(key, fallback) {
    return I18N[key] || fallback;
  }
  // The same five words the template renders into a chip's title and its
  // screen-reader span, through the same catalogue — a chip rewritten after a
  // solve must not start saying "Completed" on a page that says "Terminé"
  // everywhere else.
  var TITLE = { done: t("stateDone", "Completed"),
                current: t("stateCurrent", "In progress"),
                todo: t("stateTodo", "Not started"),
                locked: t("stateLocked", "Locked"),
                info: t("stateInfo", "Just something to read") };
  var STATES = ["done", "current", "todo", "locked", "info"];

  function api(path, options) {
    return window.CTFd.fetch(path, Object.assign({
      method: "GET",
      credentials: "same-origin",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
    }, options || {}));
  }

  // A page the session has moved on from: signed out, signed in as somebody
  // else, or holding a CSRF nonce the session no longer has. CTFd refuses all
  // of them with a 401/403 before the endpoint runs, so nothing was checked
  // or saved, and trying again from this page cannot work. Reloading is the
  // one thing that does, and that is what the page says.
  //
  // Not the only 403 that lands here: a CTF window that has closed (or not
  // opened) is one too, from `during_ctf_time_only`. Its body cannot be told
  // from a refused nonce (both are `{"message": ...}`), and it needs no
  // telling: the reload lands on `/workshop`, which carries the same guard
  // (page.py) and shows CTFd's own "has ended" page. The advice still leads
  // to the answer, one click later.
  function refused(r) {
    return r.status === 401 || r.status === 403;
  }
  var STALE = t("stale", "This page is out of date. Reload it, then try again.");

  /* ---------- answer collection ---------- */

  // Turn the controls into the grammar the server grades (see quiz.py):
  //   single "B" | multiple "A,D" | match "A-c,B-a" | quizset "A|B,C"
  //   freeform/flag: raw text
  function collectAnswer(form) {
    var kind = form.dataset.answerKind;
    // Reading acknowledgement: the click is the answer. The server accepts it
    // without grading (quiz.py), so this constant carries no secret.
    if (kind === "ack") return "read";
    // A checkpoint step in a self-serve instance: there is no instructor to
    // give out a code, so pressing the button is the completion. The server
    // accepts it only while the instance is self-serve (quiz.py, PLAN.md
    // §25.4), so this constant carries no secret either.
    if (kind === "done") return "done";
    // The closing step: the choices ARE the submission, so the step cannot
    // be solved, and the bar cannot reach 100%, without them.
    if (kind === "rating") return chosen(form).join(",");
    if (kind === "single") {
      var picked = form.querySelector("input[type=radio]:checked");
      return picked ? picked.value : "";
    }
    if (kind === "multiple") {
      return Array.from(form.querySelectorAll("input[type=checkbox]:checked"))
        .map(function (i) { return i.value; }).sort().join(",");
    }
    // A step that carries its own questions: one part per question, in the
    // order the page renders them, joined by "|". An unanswered question
    // returns "" so the form says "answer everything" instead of grading a
    // half-filled set as wrong (quiz.py grades all-or-nothing).
    if (kind === "quizset") {
      var groups = Array.from(form.querySelectorAll(".ws-quizset-q"));
      var parts = groups.map(function (group) {
        return Array.from(group.querySelectorAll("input:checked"))
          .map(function (i) { return i.value; }).sort().join(",");
      });
      return parts.some(function (p) { return !p; }) ? "" : parts.join("|");
    }
    if (kind === "match") {
      return Array.from(form.querySelectorAll(".ws-match-select"))
        .filter(function (s) { return s.value; })
        .map(function (s) { return s.dataset.left + "-" + s.value; }).join(",");
    }
    var input = form.querySelector(".ws-answer");
    return input ? input.value : "";
  }

  function feedback(form, state, message) {
    var el = form.querySelector(".ws-feedback");
    if (!el) return;
    el.className = "ws-feedback ws-feedback-" + state;
    el.textContent = message;
  }

  // `skip` is the admin's « Skip validation code » (PLAN.md §49): the step is
  // submitted with no code and a flag saying so. The flag is honoured for an
  // admin only, server-side; what is recorded as the submission says how the
  // step was validated, so the submissions list does not show an empty answer.
  async function submit(form, skip) {
    // A step read ahead of its prerequisites (PLAN.md §72): its controls are
    // disabled and it has no button, so this is only reached by a stale DOM.
    // CTFd would answer 403 anyway; not asking is just quieter.
    if (form.dataset.waiting) return;
    var id = parseInt(form.dataset.challengeId, 10);
    var answer = skip ? "(admin: validation code skipped)" : collectAnswer(form);
    if (!answer.trim()) {
      feedback(form, "empty", form.dataset.answerKind === "rating"
        ? t("pickFirst", "Pick at least one first")
        : t("answerFirst", "Pick or type an answer first."));
      return;
    }
    var button = form.querySelector(".ws-submit-btn");
    button.disabled = true;
    feedback(form, "pending", t("checking", "Checking…"));
    try {
      var r = await api("/api/v1/challenges/attempt", {
        method: "POST",
        body: JSON.stringify(skip
          ? { challenge_id: id, submission: answer, skip_code: true }
          : { challenge_id: id, submission: answer }),
      });
      var body = await r.json().catch(function () { return null; });
      var data = (body && body.data) || {};
      var status = data.status;
      // Only a verdict is reported as one. A refusal carries no status, or
      // `authentication_required` with no message, and used to fall through to
      // the wrong-answer branch: a right code typed into a stale page read
      // « Pas encore » (issue #64). CTFd's own 403s that DO carry a verdict
      // (`paused`, `ratelimited`, no attempts left) still go below.
      if (!status || status === "authentication_required") {
        feedback(form, "error", refused(r) ? STALE
          : t("netError", "Could not reach the server — try again."));
        button.disabled = false;
        return;
      }
      if (status === "correct" || status === "already_solved") {
        feedback(form, "correct", data.message || t("correct", "Correct"));
        // Everything the celebration needs is read BEFORE the refresh: it
        // replaces .ws-step-body's innerHTML, which contains this very form and
        // the button the float is anchored to. .ws-step-summary survives, which
        // is why the step's value is read from there.
        var stepEl = form.closest(".ws-step");
        var meta = stepEl && stepEl.querySelector(".ws-step-meta");
        var xp = meta ? parseInt(meta.textContent, 10) : 0;
        // `correct` only, and here rather than anywhere else. This is the ONE
        // place in the page where a real solve and "you had already solved
        // this" are distinguishable: refresh() re-reads the graph and sees a
        // solved set with no provenance, updateCounters() sees only data-state.
        // It is also the only place that knows WHICH step — refresh()'s loop
        // flips every step whose state moved, which on one solve can be several.
        //
        // It fires BEFORE the refresh, and it is anchored to the button that
        // was just pressed rather than to the step's summary row: by the time a
        // validation code is being typed that row is most of a screen above the
        // fold, and the float used to land there, off screen.
        //
        // The reward and the move to the next step used to happen at the same
        // instant, and they diluted each other: two things asking for attention
        // at once, with the float — which is fixed — hanging still while the
        // whole page slid underneath it, so it read as a system overlay rather
        // than as a consequence of the click. They are a sequence now: you act,
        // you are paid, then the page moves. The celebration says how long its
        // own moment is (see celebrate.js) so the pause and the animation it is
        // waiting for cannot drift apart.
        var hold = 0;
        if (status === "correct" && window.wsCelebrate) {
          hold = window.wsCelebrate.step(button, xp, I18N.xp, COVER.mascot);
        }
        var counts = await refresh(id, hold ? performance.now() + hold : 0);
        if (status === "correct") celebrateCompletion(counts);
        // A page that carries something other than steps says so, and gets a
        // reload once the celebration has had its moment. The index is the one
        // such page: acknowledging the introduction opens part 1, and the cards
        // below it are not steps this script knows how to patch. Teaching it a
        // second vocabulary for one page would be the drift the shared partial
        // exists to avoid.
        if (ROOT.dataset.reloadOnSolve) {
          setTimeout(function () { window.location.reload(); }, hold || 0);
        }
      } else {
        feedback(form, status, data.message || t("incorrect", "Incorrect"));
        button.disabled = false;
        // The other half of the loop. A red line of text is easy to miss when
        // you are looking at the keyboard; the field itself says it too, and
        // takes the cursor back so a retype is one gesture.
        var field = form.querySelector(".ws-answer");
        if (field) {
          field.classList.remove("ws-wrong");
          // Reading offsetWidth restarts the animation: without it a second
          // wrong code in a row would not replay it.
          void field.offsetWidth;
          field.classList.add("ws-wrong");
          field.addEventListener("animationend", function () {
            field.classList.remove("ws-wrong");
          }, { once: true });
          field.select();
        }
      }
    } catch (e) {
      feedback(form, "error", t("netError", "Could not reach the server — try again."));
      button.disabled = false;
    }
  }

  /* ---------- the moment after a solve ---------- */

  // Three intensities so the last one still counts: a figure floating off the
  // row (fired in submit, above), confetti when the part is done, confetti
  // twice when the whole workshop is. assets/celebrate.js owns the drawing;
  // this owns only which one fires.
  function celebrateCompletion(counts) {
    var api = window.wsCelebrate;
    if (!api || !counts || counts.total === 0) return;
    if (counts.done !== counts.total) return;
    // The server already decided what the completion block says;
    // `.ws-next-doc-done` is the class it puts there when there is no next
    // part, i.e. this was the last one.
    var block = ROOT.querySelector(".ws-next-doc");
    if (block && block.querySelector(".ws-next-doc-done")) api.workshop();
    else api.part();
  }

  /* ---------- what the participant thinks of a step ---------- */

  // The platform's fixed list (choices.py, PLAN.md §67): toggle buttons, and
  // nothing typed. On a closing step they are the submission; on any other
  // solved step they go to the plugin's endpoint. Sent once either way: what
  // is picked is counted without the account, so it cannot be changed after.
  function chosen(box) {
    return Array.prototype.map.call(
      box.querySelectorAll('.ws-choice[aria-pressed="true"]'),
      function (b) { return b.dataset.choice; });
  }

  function toggleChoice(btn) {
    var on = btn.getAttribute("aria-pressed") !== "true";
    var group = btn.closest(".ws-choice-group");
    if (on && group && group.hasAttribute("data-exclusive")) {
      group.querySelectorAll(".ws-choice").forEach(function (b) {
        b.setAttribute("aria-pressed", "false");
      });
    }
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    // "Pick at least one first" has been answered.
    var box = btn.closest(".ws-form, .ws-opinion");
    var said = box && box.querySelector(".ws-feedback, .ws-opinion-status");
    if (said) said.textContent = "";
  }

  async function sendOpinion(box) {
    var status = box.querySelector(".ws-opinion-status");
    var picked = chosen(box);
    if (!picked.length) {
      status.textContent = t("pickFirst", "Pick at least one first");
      return;
    }
    var button = box.querySelector(".ws-opinion-send");
    button.disabled = true;
    try {
      var r = await api("/api/v1/workshop/feedback/" + box.dataset.challengeId, {
        method: "POST",
        body: JSON.stringify({ choices: picked }),
      });
      if (refused(r)) {
        status.textContent = STALE;
        button.disabled = false;
        return;
      }
      // 409: already sent, from another tab. Same thing to say.
      if (!r.ok && r.status !== 409) throw new Error("feedback refused");
      var done = document.createElement("p");
      done.className = "ws-choices-thanks ws-choices-quiet";
      done.setAttribute("role", "status");
      done.textContent = t("thanks", "Thanks for the feedback!");
      box.replaceWith(done);
    } catch (e) {
      status.textContent = t("saveError", "Could not save that — try again.");
      button.disabled = false;
    }
  }

  /* ---------- hints (native unlock, so usage stays tracked) ---------- */

  async function revealHint(details) {
    if (details.dataset.loaded) return;
    var id = parseInt(details.dataset.hintId, 10);
    var cost = parseInt(details.dataset.cost, 10) || 0;
    var body = details.querySelector(".ws-hint-body");
    if (cost > 0 &&
        !window.confirm(t("unlockHint", "Unlock this hint for {n} points?")
                        .replace("{n}", cost))) {
      details.open = false;
      return;
    }
    body.textContent = t("loading", "Loading…");
    try {
      // POST /unlocks records the reveal in CTFd's HintUnlocks table — this is
      // how hint usage is tracked (free hints included, deliberately).
      var unlock = await api("/api/v1/unlocks", {
        method: "POST",
        body: JSON.stringify({ target: id, type: "hints" }),
      });
      // Its own refusals (already unlocked, not enough points) are 400s and
      // the hint below says the rest. A 403 is the page itself: read on, and
      // the hint would come back locked and empty and stay that way, marked
      // loaded.
      if (refused(unlock)) {
        body.textContent = STALE;
        return;
      }
      var r = await api("/api/v1/hints/" + id);
      var payload = await r.json();
      var content = payload && payload.data && payload.data.html;
      body.innerHTML = content || (payload.data && payload.data.content) || "";
      details.dataset.loaded = "1";
    } catch (e) {
      body.textContent = t("hintError", "Could not load this hint.");
    }
  }

  /* ---------- syntax highlighting of injected bodies ---------- */

  /* The core theme highlights `pre code` once, on DOMContentLoaded
     (themes/core/assets/js/theme/highlight.js), and keeps lolight module-local.
     Every body this page fills in after a solve therefore arrived as plain
     text: measured on a real run, 0 `.ll-*` spans in each one — so from the
     second step of a subject onwards there was no highlighting at all, which is
     most of a workshop. The plugin carries its own pinned copy of the same
     library (tools/build_vendor.sh) rather than reaching into the core bundle,
     which would be a core edit. Absent, this is a no-op and the code is still
     readable, just monochrome. */

  /* Two things lolight's single, language-agnostic ruleset gets wrong on our
     subjects, both repaired here rather than by shipping a second highlighter.

     Its keyword list misses `local`, which is on nearly every line of beginner
     Lua, and Python's `None`, `True` and `False` — the list carries `null`,
     `true` and `false` and is case-sensitive. */
  /* Looked up with `=== 1`, not for truthiness: these are plain object literals,
     so a token spelled `constructor`, `toString` or `valueOf` would otherwise
     come back with a function off Object.prototype and be tagged a keyword.
     Same reason the language lookup below tests for a string. */
  var EXTRA_KEYWORDS = { local: 1, nonlocal: 1, pass: 1, None: 1, True: 1, False: 1 };

  /* And it only knows `//` and `#` line comments, so `-- deplace le fantome`
     tokenized as two operators followed by live code. That is not cosmetic
     here: one step of the Pac-Man subject exists to teach that `--` is a note
     to the reader and not code, and the page was colouring it as code.

     Keyed off the `language-*` class the markdown renderer puts on <code>, so
     this never fires on a shell block, where `--force` is a flag. */
  var LINE_COMMENT = { lua: "--", sql: "--", haskell: "--" };

  // lolight splits punctuation one character at a time, so a two-character
  // marker spans two tokens. Only punctuation can start one: a `--` inside a
  // string arrives as a single `str` token and is left alone.
  function startsComment(toks, i, marker) {
    var text = "";
    for (var j = i; j < toks.length && text.length < marker.length; j++) {
      if (toks[j][0] !== "pct") return false;
      text += toks[j][1];
    }
    return text === marker;
  }

  function span(parent, cls, text) {
    var el = document.createElement("span");
    el.className = "ll-" + cls;
    el.textContent = text;
    parent.appendChild(el);
  }

  /* Always re-tokenizes from textContent rather than skipping blocks that
     already carry spans. lolight rebuilds from textContent too, so this is
     idempotent, and it is what makes a block the core highlighted at load and
     a block this page fetched after a solve come out identical. Absent (the
     vendored file is a build artifact), it is a no-op and code stays
     monochrome but readable. */
  function highlight(scope) {
    if (!scope || !window.lolight || typeof window.lolight.tok !== "function") return;
    scope.querySelectorAll("pre code").forEach(function (block) {
      var lang = (block.className.match(/language-([\w+#-]+)/) || [])[1];
      var marker = typeof LINE_COMMENT[lang] === "string" ? LINE_COMMENT[lang] : "";
      var toks = window.lolight.tok(block.textContent);
      var out = document.createDocumentFragment();
      var inComment = false;
      for (var i = 0; i < toks.length; i++) {
        var cls = toks[i][0];
        var text = toks[i][1];
        if (inComment) {
          // The newline that ends the comment arrives inside a whitespace
          // token; everything before it belongs to the comment, the rest does
          // not and keeps its own class.
          var nl = text.indexOf("\n");
          if (nl < 0) { span(out, "com", text); continue; }
          if (nl > 0) span(out, "com", text.slice(0, nl));
          span(out, cls, text.slice(nl));
          inComment = false;
          continue;
        }
        if (marker && startsComment(toks, i, marker)) inComment = true;
        else if (cls === "nam" && EXTRA_KEYWORDS[text] === 1) cls = "key";
        span(out, inComment ? "com" : cls, text);
      }
      block.textContent = "";
      block.appendChild(out);
    });
  }

  /* ---------- state refresh after a solve ---------- */

  /* Say the chip's new state everywhere the template said its old one.
     The visible glyph is a ::before keyed off the state class, so the class
     swap draws it — but colour and shape are not a signal on their own, and the
     two places that carry the state as words are a title attribute and a
     visually-hidden span. Neither is touched by a class change, so a chip that
     went green kept announcing "Not started" to a screen reader for the rest of
     the session. Both are rebuilt from the label the chip already carries,
     which is also what keeps the full chapter name in the tooltip: the visible
     label ellipsises, and rewriting the title with the state alone threw the
     name away on the first solve. */
  function nameChip(chip, state) {
    var label = chip.querySelector(".ws-chip-label");
    var name = label ? label.textContent.trim() : "";
    chip.title = name ? name + " — " + TITLE[state] : TITLE[state];
    var spoken = chip.querySelector(".visually-hidden");
    if (spoken) spoken.textContent = " — " + TITLE[state];
  }

  function setChipState(target, state) {
    ROOT.querySelectorAll('.ws-chip[href="#' + target + '"]').forEach(function (chip) {
      var was = null;
      STATES.forEach(function (s) {
        if (chip.classList.contains("ws-" + s)) was = s;
        chip.classList.remove("ws-" + s);
      });
      chip.classList.add("ws-" + state);
      nameChip(chip, state);
      // The glyph is a ::before keyed off the state class, so swapping the
      // class above is the whole update — nothing here writes an icon.
      if (state === "done" && was !== "done") {
        chip.classList.remove("ws-chip-pop");
        void chip.offsetWidth;
        chip.classList.add("ws-chip-pop");
        chip.addEventListener("animationend", function () {
          chip.classList.remove("ws-chip-pop");
        }, { once: true });
      }
      if (state === "current") revealChip(chip);
    });
  }

  /* The steps strip is one scrolling line, and it is the bar pinned to the top
     of the screen, so the chip it is about is the one chip that has to be on
     it. Scrolls the strip, never the page: `scrollIntoView` would have moved
     the document as well, fighting the scroll refresh() just performed.
     Measured from rects rather than offsetLeft, which is relative to whichever
     ancestor happens to be positioned. */
  function revealChip(chip) {
    var strip = chip.closest(".ws-stepper");
    if (!strip || strip.scrollWidth <= strip.clientWidth + 1) return;
    var cr = chip.getBoundingClientRect();
    var sr = strip.getBoundingClientRect();
    var delta = (cr.left - sr.left) - (sr.width - cr.width) / 2;
    if (Math.abs(delta) < 2) return;
    strip.scrollBy({ left: delta, behavior: "smooth" });
  }

  async function fillBody(step) {
    var r = await api("/api/v1/workshop/step/" + step.dataset.challengeId);
    var payload = await r.json();
    if (payload && payload.success) {
      step.querySelector(".ws-step-body").innerHTML = payload.data.html;
      // A step filled in place carries its own folds; give them the state the
      // participant last chose, like the ones rendered with the page.
      restoreFolds(step);
      highlight(step);
      enhanceToolboxLinks(step);
      var name = step.querySelector(".ws-step-name");
      if (name) name.textContent = payload.data.name;
    }
  }

  /* ---------- a step's toolbox, in a dialog over the page ---------- */

  /* « Open the toolbox » used to leave for /toolbox in a new tab, which holds
     every tool of the subject. What a participant wants at that moment is the
     tools of the step in front of them, without losing the step or the runtime
     pane beside it. So the button opens a dialog here with that step's own
     sections, which the server rendered into a <template> beside the button
     (workshop_step_body.html) — the same HTML the toolbox page shows, not a
     second rendering in the browser. The whole toolbox stays one link away.

     A <dialog> opened with showModal(), like the image zoom (zoom.js): the top
     layer is above the runtime pane whatever its z-index, the page behind
     becomes inert, Escape closes it, and the pane's frame keeps running under
     the backdrop. When the pane is open the dialog sits over the subject
     column, so the code stays in sight beside it (workshop.css). */
  var toolbox = null;

  function buildToolbox() {
    var d = document.createElement("dialog");
    d.className = "ws-toolbox-dialog";
    d.setAttribute("aria-labelledby", "ws-toolbox-dialog-title");
    // Focus goes to the dialog itself, not to its first control: the title is
    // what gets announced, and a mouse user gets no focus ring on the X.
    d.tabIndex = -1;
    d.innerHTML =
      '<div class="ws-toolbox-dialog-frame">' +
      '<header class="ws-toolbox-dialog-head">' +
      '<p class="ws-toolbox-dialog-eyebrow"><span aria-hidden="true">🧰</span> </p>' +
      '<h2 class="ws-toolbox-dialog-title" id="ws-toolbox-dialog-title"></h2>' +
      '<button type="button" class="ws-toolbox-dialog-close epi-icon-btn">' +
      '<i class="fas fa-xmark" aria-hidden="true"></i></button>' +
      '</header>' +
      '<div class="ws-toolbox-dialog-body"></div>' +
      '<footer class="ws-toolbox-dialog-foot">' +
      '<a class="ws-toolbox-dialog-all" target="_blank" rel="noopener"></a>' +
      '</footer>' +
      '</div>';
    d.querySelector(".ws-toolbox-dialog-eyebrow").appendChild(
      document.createTextNode(t("toolbox", "Toolbox")));
    var close = d.querySelector(".ws-toolbox-dialog-close");
    close.setAttribute("aria-label", t("toolboxClose", "Close the toolbox"));
    close.title = t("toolboxClose", "Close the toolbox");
    close.addEventListener("click", function () { d.close(); });
    var all = d.querySelector(".ws-toolbox-dialog-all");
    all.textContent = t("toolboxAll", "See the whole toolbox");
    all.appendChild(document.createTextNode(" "));
    var arrow = document.createElement("i");
    arrow.className = "fas fa-arrow-up-right-from-square";
    arrow.setAttribute("aria-hidden", "true");
    all.appendChild(arrow);

    // A click on the backdrop lands on the dialog element itself: the frame
    // fills it edge to edge, so nothing inside does.
    d.addEventListener("click", function (ev) {
      if (ev.target === d) d.close();
    });
    // An animation shown large (anim.js, where the Fullscreen API is missing)
    // owns Escape first: it shrinks back and cancels the key, and the dialog
    // stays.
    // Tab goes round inside the dialog instead of out to the browser's own
    // toolbar: the page behind is inert, so leaving is a dead end anyway.
    d.addEventListener("keydown", function (ev) {
      if (ev.key !== "Tab") return;
      var items = Array.prototype.filter.call(
        d.querySelectorAll('a[href], button, input, select, textarea, [tabindex]:not([tabindex="-1"])'),
        function (el) { return !el.disabled && el.getClientRects().length; });
      if (!items.length) return;
      var first = items[0], last = items[items.length - 1];
      if (ev.shiftKey && (document.activeElement === first || document.activeElement === d)) {
        ev.preventDefault(); last.focus();
      } else if (!ev.shiftKey && document.activeElement === last) {
        ev.preventDefault(); first.focus();
      }
    });
    d.addEventListener("close", function () {
      // Every animation stops with it. Emptying the body unloads the videos;
      // the pause first, so not one more frame is decoded on the way out.
      d.querySelectorAll("video").forEach(function (v) { try { v.pause(); } catch (e) { /* gone */ } });
      if (document.fullscreenElement && d.contains(document.fullscreenElement)) {
        document.exitFullscreen().catch(function () {});
      }
      d.querySelector(".ws-toolbox-dialog-body").replaceChildren();
      document.documentElement.classList.remove("ws-toolbox-dialog-on");
      var back = d._opener;
      d._opener = null;
      if (back && back.isConnected) back.focus();
    });
    document.body.appendChild(d);
    return d;
  }

  function openToolbox(button) {
    var tpl = document.getElementById(button.dataset.toolbox);
    if (!tpl || !tpl.content) return false;
    if (!toolbox) toolbox = buildToolbox();
    if (toolbox.open) return true;
    toolbox.querySelector(".ws-toolbox-dialog-title").textContent =
      tpl.dataset.title || "";
    var body = toolbox.querySelector(".ws-toolbox-dialog-body");
    // A copy, so the next opening starts from the template again: anim.js
    // replaces each marked image with a player, and that has to happen fresh
    // every time — it does, through its MutationObserver on the document.
    body.replaceChildren(tpl.content.cloneNode(true));
    body.scrollTop = 0;
    highlight(body);
    toolbox.querySelector(".ws-toolbox-dialog-all").href = button.getAttribute("href");
    // Over the subject column when the runtime pane leaves it room enough to
    // read in; over the whole screen when it does not (workshop.css).
    var pane = document.querySelector("#ws-runtime:not([hidden])");
    var room = pane ? window.innerWidth - pane.getBoundingClientRect().width : window.innerWidth;
    toolbox.classList.toggle("ws-toolbox-dialog-beside", !!pane && room >= 560);
    toolbox._opener = button;
    document.documentElement.classList.add("ws-toolbox-dialog-on");
    toolbox.showModal();
    toolbox.focus();
    return true;
  }

  // The link becomes the button it now is: no new tab, no "in a new tab" in
  // its name, and a dialog announced. Done in place on whatever bodies the
  // page holds, and again on a body filled in after a solve (fillBody).
  function enhanceToolboxLinks(scope) {
    if (typeof HTMLDialogElement !== "function") return;
    (scope || ROOT).querySelectorAll(".ws-toolbox-open[data-toolbox]").forEach(function (a) {
      if (!document.getElementById(a.dataset.toolbox)) return;
      a.removeAttribute("target");
      a.removeAttribute("aria-label");
      a.setAttribute("role", "button");
      a.setAttribute("aria-haspopup", "dialog");
    });
  }

  /* `holdScrollUntil` is a performance.now() timestamp, or 0. Everything else
     in here lands immediately — counters, chips, bodies. Those corroborate the
     reward rather than compete with it, and they are not what steals the
     moment: moving the viewport is. */
  function until(timestamp) {
    var wait = timestamp ? timestamp - performance.now() : 0;
    if (wait <= 0) return Promise.resolve();
    return new Promise(function (done) { setTimeout(done, wait); });
  }

  async function refresh(justSolvedId, holdScrollUntil) {
    var r = await api("/api/v1/workshop/graph");
    var graph = (await r.json()).data;
    var solved = new Set(graph.solved);
    var byId = {};
    graph.nodes.forEach(function (n) { byId[n.id] = n; });

    var steps = Array.from(ROOT.querySelectorAll(".ws-step[data-challenge-id]"));
    var currentTaken = false;
    var pending = [];
    var next = null;

    steps.forEach(function (el) {
      var id = parseInt(el.dataset.challengeId, 10);
      var node = byId[id];
      if (!node) return;
      var was = el.dataset.state;
      var state;
      // A closing note stays a closing note — unless it was the outro and the
      // participant has now rated it, which does complete it.
      if (was === "info" && node.unlocked && !solved.has(id)) return;
      if (solved.has(id)) state = "done";
      else if (!node.unlocked) state = "locked";
      else if (!currentTaken) { state = "current"; currentTaken = true; }
      else state = "todo";

      if (state !== was) {
        STATES.forEach(function (s) { el.classList.remove("ws-" + s); });
        el.classList.add("ws-" + state);
        el.dataset.state = state;
        setChipState("step-" + id, state);
        // A step that just became answerable (or just got solved) needs its
        // body re-rendered: a locked body holds the statement with a disabled
        // control (§72) that has to become usable, a solved one swaps the
        // form for the completed note.
        if (was === "locked" || state === "done") pending.push(fillBody(el));
      }
      if (state === "current" && !next) next = el;
    });

    // Counters read the states we just set, so they land immediately — the
    // bodies being fetched only affect the inside of steps.
    var counts = updateCounters(solved);
    await Promise.all(pending);
    if (next && next.dataset.challengeId !== String(justSolvedId)) {
      // Opened together with the scroll rather than before it: the next step is
      // below the fold either way, so revealing it early buys nothing and
      // splits one event into two.
      await until(holdScrollUntil);
      next.open = true;
      scrollTo(scrollTarget(next));
    } else if (!next && counts.revealed) {
      // The document is finished, so there is no next step to go to and nothing
      // used to move — leaving the cue that just appeared at the bottom of a
      // page nobody is looking at. It is the only thing on the page that still
      // has something to say at that moment.
      await until(holdScrollUntil);
      scrollTo(ROOT.querySelector(".ws-next-doc"));
    }
    return counts;
  }

  function updateCounters(solved) {
    var total = 0, done = 0;
    // Whether the forward cue appeared on THIS update, not whether it is
    // showing: the caller scrolls to it, and it must do that on the transition
    // only. Decided here because this is where the transition is already known.
    var revealed = false;
    ROOT.querySelectorAll(".ws-part[data-part]").forEach(function (part) {
      // Whether a step counts is a property of the step, not of its state:
      // the outro still does not count once it has been rated.
      var steps = Array.prototype.filter.call(
        part.querySelectorAll(".ws-step[data-challenge-id]"),
        function (s) { return s.dataset.counts !== "0"; });
      var partDone = 0;
      steps.forEach(function (s) { if (s.dataset.state === "done") partDone += 1; });
      total += steps.length;
      done += partDone;

      var count = part.querySelector(".ws-part-count");
      if (count && steps.length) count.textContent = partDone + "/" + steps.length;

      var state = "todo";
      if (partDone === steps.length) state = "done";
      else if (part.querySelector('.ws-step[data-state="current"]')) state = "current";
      else if (!part.querySelector('.ws-step:not([data-state="locked"])')) state = "locked";
      setChipState("part-" + part.dataset.part, state);
      var badge = ROOT.querySelector(
        '.ws-chip[href="#part-' + part.dataset.part + '"] .ws-chip-badge');
      if (badge) badge.textContent = partDone + "/" + steps.length;
    });

    // The forward cue out of a finished document. Server-rendered on every
    // document-scoped view and hidden until it applies (templates/
    // workshop_page.html), because the solve that completes the document never
    // reloads the page — so the one moment it is needed is the one moment a
    // server-only section would miss. Same counters as the bar above: the
    // server decides what it says, this decides whether it shows.
    var nextDoc = ROOT.querySelector(".ws-next-doc");
    if (nextDoc) {
      var show = total > 0 && done === total;
      // Only on the transition. Setting the class whenever it is visible would
      // replay the entrance on every counter update, and on a page loaded with
      // the part already finished.
      if (show && nextDoc.hidden) {
        revealed = true;
        nextDoc.classList.add("ws-next-doc-in");
        nextDoc.addEventListener("animationend", function () {
          nextDoc.classList.remove("ws-next-doc-in");
        }, { once: true });
      }
      nextDoc.hidden = !show;
    }

    var overall = ROOT.querySelector(".ws-overall");
    if (overall) {
      overall.querySelector(".ws-overall-num").textContent = done + "/" + total;
      overall.querySelector(".ws-overall-fill").style.width =
        (total ? (100 * done) / total : 0) + "%";
    }
    // Handed back rather than only written into the DOM: submit() is the only
    // place that knows a solve just happened (see its comment), and it needs
    // these to decide between the three celebration tiers.
    return { total: total, done: done, revealed: revealed };
  }

  /* ---------- navigation ---------- */

  /* The app shell's header scrolls with the page (it is in normal flow, like
     jump's), so the only thing an anchor has to clear is the steps stepper of
     the part it lands in, which sticks to the top of the viewport on its own.
     Per part, because that is how the bar is scoped: measuring a different
     part's strip would leave the target under the real one. */
  function stickyOffset(el) {
    var part = el && el.closest ? el.closest(".ws-part") : null;
    var bar = (part || ROOT).querySelector(".ws-stepper-steps");
    return (bar ? bar.getBoundingClientRect().height : 0) + 16;
  }

  /* What a solve should bring into view.
   *
   * The step card is not it. A part opens with its title and its introduction
   * (the `<details class="ws-part-lead">` lifted out of the first step's body,
   * PLAN.md §24), both of which sit ABOVE that first step — so landing on the
   * step scrolls straight past text written to be read before the exercise. In
   * the Pac-Man subject that is the paragraph explaining what a decision tree
   * is, skipped between the intro step and "Étape 0".
   *
   * Only when the step is the first of its part: anywhere else in a part there
   * is nothing above the step but the step before it, which has just been done.
   * The parts stepper and the `#part-N` anchors already scroll to the section
   * (see the chip handler and `openFromHash` below), so this makes a solve
   * agree with the two ways a participant can navigate by hand.
   */
  function scrollTarget(step) {
    var part = step.closest && step.closest(".ws-part");
    if (!part) return step;
    return part.querySelector(".ws-step") === step ? part : step;
  }

  function scrollTo(el) {
    if (!el) return;
    var top = el.getBoundingClientRect().top + window.scrollY - stickyOffset(el);
    // An explicit `behavior: "smooth"` WINS over the stylesheet's
    // `scroll-behavior: auto !important`: the CSS property is only consulted
    // when the JS behaviour is "auto". So the reduced-motion opt-out has to be
    // read here, or somebody who asked for no motion gets the one animation on
    // this page that moves their whole viewport.
    var smooth = true;
    try {
      smooth = !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    } catch (e) { /* no matchMedia: keep the default */ }
    window.scrollTo({ top: top, behavior: smooth ? "smooth" : "auto" });
  }

  /* `position: sticky` gives no state to style, and the usual
     IntersectionObserver trick does not apply here: it calls a bar "not fully
     intersecting" when the bar is off-screen entirely, and this page has one
     bar per part, so every bar below the fold would claim to be stuck.
     Measured — at scroll 0 the observer reported stuck on a bar sitting 1204px
     down the page.

     One rect read per bar, coalesced into a single frame, is both correct and
     cheaper than the observer plus the position test it would still need. */
  function watchStuck() {
    var bars = Array.prototype.slice.call(
      ROOT.querySelectorAll(".ws-stepper-steps"));
    if (!bars.length) return;
    var queued = false;
    var update = function () {
      queued = false;
      bars.forEach(function (bar) {
        // `top: 0` on the rule, so a pinned bar reports exactly 0; the epsilon
        // is only there for subpixel layout.
        bar.classList.toggle("ws-stuck", bar.getBoundingClientRect().top <= 0.5);
      });
    };
    window.addEventListener("scroll", function () {
      if (queued) return;
      queued = true;
      requestAnimationFrame(update);
    }, { passive: true });
    update();
  }

  function openFromHash() {
    if (!window.location.hash) return;
    var el = ROOT.querySelector(window.location.hash.replace(/[^#\w-]/g, ""));
    if (!el) return;
    var step = el.closest ? (el.matches(".ws-step") ? el : el.querySelector(".ws-step")) : null;
    if (step) step.open = true;
    setTimeout(function () { scrollTo(el); }, 50);
  }

  /* ---------- part introductions ---------- */

  // Open by default — PLAN.md §13, "do not make people click to read", and the
  // exercise after an introduction routinely says to reuse the code in it. The
  // fold is for the participant who has already read a long one; shutting it
  // sticks, so it does not spring open again on every page.
  // A step's short version (PLAN.md §25.7) folds the same way and for the same
  // reason, so both go through one key.
  var FOLDS = ".ws-part-lead[data-lead], .ws-summary[data-step]";

  function leadKey(lead) {
    var id = lead.dataset.lead || ("step" + lead.dataset.step);
    return "ws-lead:" + window.location.pathname + ":" + id;
  }

  function restoreFolds(scope) {
    (scope || ROOT).querySelectorAll(FOLDS).forEach(function (lead) {
      try {
        if (window.localStorage.getItem(leadKey(lead)) === "shut") lead.open = false;
      } catch (e) { /* storage refused (private window): it stays open */ }
    });
  }

  function rememberLeads() {
    restoreFolds(ROOT);
    // `toggle` does not bubble, hence the capture phase.
    ROOT.addEventListener("toggle", function (ev) {
      var lead = ev.target;
      if (!lead.dataset || !lead.matches || !lead.matches(FOLDS)) return;
      try {
        if (lead.open) window.localStorage.removeItem(leadKey(lead));
        else window.localStorage.setItem(leadKey(lead), "shut");
      } catch (e) { /* folding still works for this visit, it just won't stick */ }
    }, true);
  }

  function start() {
    ROOT = document.querySelector("#ws-workshop");
    if (!ROOT) return;
    rememberLeads();

    ROOT.addEventListener("click", function (ev) {
      var choice = ev.target.closest(".ws-choice");
      if (choice) { toggleChoice(choice); return; }
      var send = ev.target.closest(".ws-opinion-send");
      if (send) sendOpinion(send.closest(".ws-opinion"));
    });

    // A step's toolbox, in a dialog. A modified click (ctrl, middle button)
    // still means "the whole toolbox, in a tab": the link is left alone.
    enhanceToolboxLinks(ROOT);
    ROOT.addEventListener("click", function (ev) {
      var open = ev.target.closest(".ws-toolbox-open[data-toolbox]");
      if (!open || ev.button !== 0 || ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.altKey) return;
      if (openToolbox(open)) ev.preventDefault();
    });
    // role="button" promises Space as well as Enter.
    ROOT.addEventListener("keydown", function (ev) {
      if (ev.key !== " ") return;
      var open = ev.target.closest && ev.target.closest(".ws-toolbox-open[data-toolbox]");
      if (open && openToolbox(open)) ev.preventDefault();
    });

    ROOT.addEventListener("submit", function (ev) {
      var form = ev.target.closest(".ws-form");
      if (!form) return;
      ev.preventDefault();
      submit(form);
    });

    ROOT.addEventListener("click", function (ev) {
      var skip = ev.target.closest(".ws-skip-code");
      var form = skip && skip.closest(".ws-form");
      if (form) submit(form, true);
    });

    // A chip points at a step: open it as well as scroll to it.
    ROOT.addEventListener("click", function (ev) {
      var chip = ev.target.closest(".ws-chip");
      if (!chip) return;
      var target = ROOT.querySelector(chip.getAttribute("href").replace(/[^#\w-]/g, ""));
      if (!target) return;
      ev.preventDefault();
      var step = target.matches(".ws-step") ? target : target.querySelector(".ws-step");
      if (step) step.open = true;
      history.replaceState(null, "", chip.getAttribute("href"));
      scrollTo(target);
    });

    // `toggle` does not bubble, so listen in the capture phase.
    ROOT.addEventListener("toggle", function (ev) {
      var d = ev.target;
      if (!d.classList) return;
      if (d.classList.contains("ws-hint") && d.open) revealHint(d);
      // Reveal the content rather than blink it into place. Keyed off a real
      // toggle and not off `[open]`, so the folds that are already open when
      // the page loads do not all animate at once.
      if (d.open && d.tagName === "DETAILS") {
        d.classList.add("ws-fold-open");
        d.addEventListener("animationend", function () {
          d.classList.remove("ws-fold-open");
        }, { once: true });
      }
    }, true);

    // Twice, on purpose, and both passes are idempotent. The core's own
    // highlighting also runs on DOMContentLoaded and the order between the two
    // handlers is not ours to decide; if it lands second it rebuilds the block
    // from its text and drops the keyword re-tagging, so `load` — which is
    // strictly after every DOMContentLoaded handler — puts it back.
    highlight(ROOT);
    window.addEventListener("load", function () { highlight(ROOT); });
    watchStuck();
    // Where the participant is, brought onto the strip on arrival too, not only
    // when a solve moves it. A strip that opens on step 1 while the person is
    // on step 7 is a strip about somebody else.
    ROOT.querySelectorAll(".ws-stepper-steps .ws-chip.ws-current")
        .forEach(revealChip);

    openFromHash();
    // Back/forward between steps changes the hash without reloading.
    window.addEventListener("hashchange", openFromHash);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
