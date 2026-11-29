---
name: mempalace-reflection
description: The procedure for a MemPalace reflection or curation pass — finding the cursor, sizing the backlog, the four verdicts, consolidation of stale drawers, and the diary entry that closes the pass. Load when running a memory curation pass, when asked to review or tidy what has been remembered, or before filing a batch of memories rather than one.
---

# MemPalace reflection

This is the *procedure*. The palace's own skill files are the authority on tool parameters, and they
are read every time — never recited from memory.

Load them before the pass:

- `/usr/share/pi/extensions/mempalace/skills/mempalace-memory/SKILL.md`
- `…/references/reflecting.md` — the pass itself
- `…/references/manage.md` — the write commands

If a tool call is refused for a parameter it would ignore, the refusal is the documentation. Do not
work around it.

---

## 1. Find the cursor

The cursor is **the last diary entry whose topic is `reflection-run`**. That entry records the time it
covered and what it filed; the next pass starts where it stopped.

- No such entry yet → you are the first pass. State the window you are taking (e.g. "the last 7 days",
  "every session modified since the last ordinary diary entry") before doing anything.
- The cursor goes in **last, on success only** (step 8). An entry written before the work is done
  marks labour that never happened, and nothing downstream will notice.

**The cursor is soft.** It exists so the same conversation is not re-read, not to stop you reaching
backwards. Cross it when there is a reason: a candidate that only makes sense with its earlier
context, a session whose material was under-covered last time, a claim you are about to supersede and
need to check you are superseding the right thing. Say in the diary that you crossed it and what you
went back for — that is what keeps the next pass honest.

**Time and tokens are not the budget here.** Filing well is worth the extra minutes and the extra
reads; the only thing the cursor protects is not paying twice for the same reading. Do not shorten a
pass, skip a session, skim a candidate, or decline maintenance because it looks expensive — a memory
that is misleading or missing costs more, later, on a harder project, than any amount of reading now.

**Loop as long as the work needs, and write scratch documents.** A day's session may take twenty
reads and a dozen temporary notes in `/tmp` — extract the user messages, then a candidate's
surrounding turns, then the commits it cites, then the file the commit touched. Temp documents are
disposable and are not memory: nothing in them has to be tidy, and nothing is filed from them until
it passes §4. What must not happen is guessing from a fragment because reading further felt wasteful.

## 2. Size the work before doing it

Do not start reading sessions until you can say how many there are.

**Sessions.** Files under `~/.pi/agent/sessions/<project-dir>/*.jsonl`. A session counts as new work
when it has **entries** timestamped after the cursor — not when the file's mtime is later, and not
when its header timestamp is later. A session that started in November and is still open has an mtime
of now and an eleven-day-old header; only the entries answer the question.

**Then read it properly.** Extract the day's messages to a temp document and read that, rather than
sampling user turns and the two replies that look important:

```python
# user + assistant text and tool CALLS (not results) after the cursor, into /tmp/<project>_<day>.md
```

Sampling looks efficient and loses the pass its substance — measured 2026-11-29: reading the user
messages only produced three drawers from a Stoichon session; the full 351 KB extraction produced
five more, including two facts about the machine that no user turn mentioned. Tool results can stay
out; assistant reasoning, the commit messages and the tool *arguments* cannot.

**Wing for each session** comes from its header `cwd`, the same way the extension does it:

1. nearest ancestor directory holding a `mempalace.yaml` with a `wing:` line wins;
2. otherwise the route in `~/.mempalace/pi-wings.json` — longest matching path prefix, with
   `defaults` always included and `identityWing` as the agent's own memory;
3. otherwise the directory name.

A session in `~` is **top level, not unmappable**: that is where talking happens rather than work on
one project, and the map already routes it. (Magic Context's "unmapped session" belongs to its own
git-hash identity for the session→project backfill — a different system. Do not carry that word over.)

**Magic Context (optional, and only as a pre-filter).** `memories` where `scope IN ('ecosystem',
'universe')` are the rows MC itself judged bigger than this repository. `shareable` is *not* a filter:
its question is "would a teammate on this same repo benefit", so a personal working-style rule is
`shareable=0` and still belongs here. MC's `context.db` is read-only to us — never written.

Report the counts, per wing, before the first write. If the answer is zero, say so and stop — a clean
zero is a result.

## 3. Decide, per candidate

One candidate at a time, and the search comes first:

| verdict | how the palace expresses it |
|---|---|
| **new** | `remember` (decision / problem / open_loop / preference / workflow / reference) or `fact` for one checkable value |
| **supersedes** | `fact` with `oldObject` when a value changed; `update_drawer` in place, saying what closed it, when a claim changed |
| **strengthens** | evidence or confidence added to the **existing** drawer — never a second drawer. Two copies are not corroboration; they drift |
| **skip** | already covered, or not durable. Write nothing |

`check_duplicate` or `ask` before every long write. A near-duplicate hit hands back the existing
`drawerId`; update that, or pass `force: true` only if it genuinely is a second memory.

## 4. The test before writing

- **Would I act differently next month knowing this?** If not, it is a note, not memory.
- **Keep the rationale, not just the decision.** The choice is visible in the code; the reason is not.
- **Never write what a call did not prove.** "The build works" is a claim; an exit status is evidence.
  If the evidence is a sample, say so in the drawer.

## 5. Wing, room, shape

- **Wing by subject, never by cwd.** The cwd decides which instruction file is read, not where the
  drawer lands. Check the existing wings first (`taxonomy`); create a new one when nothing fits, named
  from the shared spine rather than invented for one project.
- **Room is the topic.** The type's default room (`decision` → `decisions`) applies only when no room
  is given, and an explicit topic room is honoured.
- **Structure follows from the content.** A `type:` header in the body; a write with neither a type nor
  a room is refused, and that refusal is correct.

## 6. Consolidate whatever the searching disturbs

A pass that only writes never finds the drawers that are *wrong*, and those are the expensive ones.
When a search surfaces a memory that is overtaken, contradicted, or describing a system that no longer
exists: rewrite it in place with `closed: <date>`, a `resolution:` naming what ended it (commit, log
line, version), and the original text kept verbatim underneath so the wrong belief and its correction
both survive.

Do not delete. `delete_drawer` is irreversible, has no dry run, and is the wrong tool for a memory that
merely became untrue.

## 7. Manage

- `orphans` — dry run first; it removes drawers whose **absolute** source path is gone.
- `closets` — only after re-rooming or a batch of new drawers, and check the size first: a dry run on
  `llm_thalamus` reported 880 drawers over 80 sources, which is not worth paying to index four new
  drawers.

## 8. Close with the diary entry

`diary_write(agentName="dora", topic="reflection-run")`, written **last**, recording:

- the window it covered (the timestamp the next pass starts from);
- filed: one line each, with the wing;
- rewritten or superseded: drawer id and what closed it;
- skipped: what and why — this is the part that stops the next pass redoing the argument;
- anything left undone.

That entry is the next pass's cursor.

---

## Never

- Never dump a conversation into memory — the hooks already capture sessions, and a hand-written
  transcript competes with real knowledge in the same index.
- Never delete.
- Never write to prove the pass did something. A pass that files nothing has succeeded if nothing
  passed the test in §4.
- Never cut a pass short to save tokens or time, and never skip a source because it looks expensive.
- Never file before searching.
- Never copy this procedure into a prompt or restate tool signatures from memory.

## Not yet settled

- **How far back is justified.** The cursor is soft, so the open question is not a cap on candidates
  but a rule for when reaching back pays: a candidate that needs its earlier context, a region left
  thin last time, or a check before superseding. Today the answer is judgement, recorded in the diary.
- **Whether MC's database is a source or only a pre-filter.** Reading it is a private-schema dependency.
- **The verdict log.** A diary entry is readable but not countable; a JSONL sidecar is the reverse.
- **The description above.** It decides when this skill loads; it is tuned by watching whether it fires
  on an ordinary single-drawer filing (too broad) or stays silent when a pass is due (too narrow).
