---
name: litigation-reply-pipeline
description: Orchestration pattern for a multi-document legal reply — translate each exhibit/notice one at a time, consolidate a legal analysis across all of them, then draft the reply letter from the user's dictation. Decomposes the job into parallel subagents instead of one marathon turn, so no single step can run away and nothing is lost if one fails. Triggers — "reply to this legal notice", "draft a litigation reply", "translate these documents and then analyse", "prepare a reply based on my dictation", "respond to the plaint/summons/notice", "these are in Kannada, translate and analyse", any legal job that arrives as several documents plus an instruction to answer them.
---

# Multi-document legal reply — run it as a pipeline, not a marathon

A job of the shape *"translate each of these documents, work out the legal position,
then write the reply I just dictated"* is three different kinds of work with three
different failure modes. Done inline in one turn it is slow, it floods the context
with raw translations, and a failure anywhere loses everything. Done as a pipeline it
is faster (translations run in parallel), each piece is independently bounded, and a
single bad document cannot sink the reply.

**This is NOT a research skill.** For "where does matter X stand" use
`research/litigation-case-research`. For deep per-document title/deed interrogation
use `research/property-legal-analysis`. This skill owns only the *orchestration*: how
to split the work, what each subagent is told, and how the final letter gets written.

## Budget facts — verified on this install, not guesses

| Limit | Value | Where |
|---|---|---|
| Subagents running at once | **3** | `delegation.max_concurrent_children` |
| Per-subagent wall clock | **30 min**, then that child is killed alone | `delegation.child_timeout_seconds` |
| Subagent nesting | **off** — children cannot delegate further | `delegation.max_spawn_depth: 1` |
| Parent turn, inactivity | stopped after **30 min of no activity** | `agent.api_turn_idle_timeout` |
| Parent turn while subagents run | the idle timer **does not apply** — a parent waiting on children is never cut | api turn watchdog |
| Parent turn, absolute ceiling | **2 h**, or **6 h** once delegation has been used (sticky) | `agent.api_turn_hard_timeout*` |
| Tool call inside a child | terminal commands are capped at **180 s** each | `terminal.timeout` |

Consequences you must plan around:

- A single subagent must be able to finish **inside 30 minutes**. One document per
  subagent is almost always right. Never hand one child "translate all nine exhibits".
- Children run **in parallel but in batches of 3**. Nine documents is three batches,
  so about three times the slowest document — not nine times.
- The parent is safe while it waits, but the whole turn still has to land inside the
  6 h ceiling. If the honest estimate is near that, do not run it in the chat turn at
  all — see *When not to do this in one turn*.

## The pipeline

### Phase A — one subagent per document, in batches of 3

One `delegate_task` call, `tasks` array, one entry per document, `toolsets` limited to
what that document needs (`['file']` for a local path, `['browser']` or `['web']` only
if it must be fetched). Each goal is self-contained: **a subagent sees none of this
conversation**, so the goal and `context` must carry the absolute path, the matter
name, the output language and the format you want back.

A good per-document goal:

> "Translate the document at `/data/hermes/tmp/matter-udaya/exhibit-3.pdf` from Kannada
> to English. Produce a faithful, complete translation — not a summary. Preserve
> paragraph numbering, dates, names, survey numbers and monetary amounts exactly as
> printed; transliterate names rather than translating them. Flag anything illegible
> as `[illegible]`. Return the full English text, then a short list of the dates,
> parties and survey numbers it mentions. Reply in English."

Rules that matter here:

- **State the output language explicitly.** Subagent summaries default to English and
  a wrong-language summary contaminates the final letter.
- **Ask for the content, not a report about the content.** A child that replies "I
  have translated the document successfully" has returned nothing usable.
- **Never let a child write the reply letter.** Translation and extraction only.
- If a document is big, tell the child to write its translation to a file under
  `/data/hermes/tmp/<matter>/` and return the path *plus* the first 500 words — then
  verify the file exists before trusting it.

### Phase B — one subagent for the consolidated analysis

Only after Phase A has returned. A single `delegate_task` whose `context` carries the
Phase A outputs (or their file paths) and whose goal is the legal question: what is
alleged, under which instrument, what limitation applies, which allegations are
admitted / denied / to be met with a counter-fact, and what each one needs as proof.
Give it the matter history it needs — it cannot see the chat.

Do not split the analysis across parallel children by document: the whole value is
reading them against each other. One child, one analysis.

### Phase C — the parent drafts the letter itself

Never delegate the reply letter. It needs the user's dictation verbatim, their voice
and standing instructions, and the full conversation — none of which a subagent has.
The parent writes it from the Phase B analysis plus the dictation.

Before sending or filing anything, re-read the dictation and confirm every point the
user asked for appears in the draft. Cite the exhibit and paragraph for each factual
assertion so it can be checked against the Phase A translations.

## Subagent results are claims, not facts

A child's summary is a self-report. For anything with an external side effect — a file
written, a document uploaded, a Drive link, an HTTP call — require a verifiable handle
(absolute path, URL, ID, status code) and **check it yourself**: stat the file, fetch
the URL, read the first lines back. Only then tell the user it happened.

Leaf subagents cannot call `delegate_task`, `clarify`, `memory`, `send_message` or
`execute_code`. So: a child can never ask the user a question. If a document is
ambiguous, the child must report the ambiguity and let the parent raise it.

## When not to do this in one turn

Use `cronjob` (`action='create'`) or `terminal(background=True,
notify_on_complete=True)` instead of in-turn delegation when any of these is true:

- the honest estimate for the whole job is beyond about 2 hours;
- the work must survive a gateway restart or a closed browser tab;
- the user wants to be told when it is done rather than waiting for it.

In-turn delegation is synchronous: if the turn is interrupted (`/stop`, `/new`) the
children die with it and their work is discarded. A background job does not.

## Field notes from the Sevaganapalli Section 7 matter (Dec 2026)

Hard-won specifics from a Tamil-language matter (8 documents, 52 sheets, notice under the Madras
Land Encroachment Act 1905). These cost real time; read them before repeating the job.

**1. Tamil scans defeat the automatic OCR path.** `vision_analyze` runs free tesseract (eng only)
first, decides the page "has text", and returns gibberish like `Hlgopoworelfl torent` for Tamil.
It only reaches the vision model if you pass **`also_describe_visually=true`**. Put that in every
per-document subagent goal, in capitals, with an explicit prompt ("Read the Tamil (தமிழ்) on this
page directly, do not rely on Latin OCR").

**2. Budget ~75 seconds per page.** 23 pages took 1,700 s and blew the 30-minute child cap. Cap a
translation subagent at **6 pages**; 23 pages needs four children, and one child per document is
wrong for anything over ~8 sheets.

**3. Have each child write JSON per page, not prose.** Shape
`{"doc","page"|"sheet","english","layout","notes"}` into `<matter>/trans/`, plus one
`d<NN>-summary.md` of key facts per document. The parent then builds the deliverable without ever
reading the translations into context — and `layout` becomes the caption under the facsimile.

**4. A page-true bilingual deliverable is the one to build.** WeasyPrint
(`/opt/data/.venv-render/bin/python3`, weasyprint 69 + pymupdf) with A4 landscape, left column =
the original page image, right column = the English set out in the original's order (letterhead,
paragraphs, schedules as real `<table>`, signature/stamp block last). Downscale facsimiles to
**1250 px wide greyscale JPEG q72** first — 52 pages at full PNG was 78 MB, at thumbnail size 9 MB.
Render pages back to PNG and *look* at them before delivering.

**5. Numbered legal paragraphs: do not trust `<ol start="N">`.** Consecutive markdown paragraphs
separated by blank lines become separate lists and each restarts at 1; and even with `start` the
rendered markers came out wrong. Emit explicit
`<p class="pn"><span class="pn-n">4.</span>text</p>` with `padding-left:9.5mm; text-indent:-9.5mm`.
Do the same for `(a)–(f)` sub-paragraphs. Verify by extracting text and regexing the markers.

**6. PDFs cannot be published to DRA Content.** `content_publish` rejects a `.pdf` file in `files`
("Standalone documents are not published as artifacts"). Correct split: upload the PDFs to the
matter's **Drive folder** with `files().create` / `update` on `build_service("drive","v3")`, publish
on DRA Content only the HTML landing page + CSS, and make the three document cards link to the Drive
`/file/d/<id>/view` URLs. Verify each upload by comparing Drive `size` against the local byte count.

**7. Never state a survey figure without doing the arithmetic on the adversary's own numbers.**
Here the Village Administrative Officer measured the client's own field 137 sq.m *short* of its
registered extent while alleging a 60.7 sq.m excess on the adjoining land. That single comparison
outweighed every authority in the brief — always convert the revenue notation (`Hec. 0.69.39` =
0.6939 ha), convert cents (1 cent = 40.4686 sq.m), and compute the implied depth of the alleged strip
at the stated frontage.

**8. Verify the statutory text before building a ground on it.** A research child reported that the
Revenue Inspector "has no power to issue" a Section 7 notice. The section says the opposite — he is
one of the officers who "shall cause to be served". The real defect was that his notice omitted the
show-cause formula and never named the officer before whom cause is to be shown (second proviso +
*S. Xavier*). Reading the section for yourself took one `web_extract` and prevented a jurisdictional
ground that would have been demolished in the room.

## Failure modes seen in production

| Symptom | Cause | What to do |
|---|---|---|
| Chat shows an empty assistant message after a long job | the turn was stopped before any answer text existed | the watchdog now always returns a diagnostic; read it — it names the limit that fired and the tool it was on |
| One document's translation missing, others fine | that child hit its own 30 min cap | re-delegate only that document, with a tighter goal or the file pre-split |
| A child reports success but the output is not there | self-report without a verified handle | re-run with "return the absolute path" and stat it |
| Everything serialised and slow | documents handed to one child, or `tasks` not used | one entry per document in a single `delegate_task` call |
