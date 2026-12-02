# Architecture

Codex Prover is a Python web application around native Codex goals, not a
separate model API client or a fixed-round author/critic loop.

```text
Browser (local or over SSH)
    |
Flask / Waitress dashboard + controller ── SQLite and project files
    |                                      |
    | Unix-socket JSON-RPC                   └── bounded PDF compilation
    |
Separate Codex app-server services per account
    ├── research: persistent lead goal + up to 20 native helpers per project
    └── discussion: separate saved conversation, no goal or helpers
```

## Research and context

The lead owns the canonical manuscript and integrates helper reports. Helpers
get focused assignments and separate output directories; the lead can reuse
their conversations through follow-ups within one timed session. Each new timed
session adds a model-visible boundary requiring new helpers without inherited
lead context; earlier findings remain available in saved files. Pausing and
resuming the same session permits helper reuse. They do not delegate further.

Each project workspace contains:

| File/directory | Purpose |
| --- | --- |
| `problem.md`, `attachments/` | Exact target and user-provided sources |
| `STATUS.md` | Concise current checkpoint |
| `sources.md` | Guide to reference material and its hypotheses |
| `MAP.md` | Lead-maintained index of results, obstructions, and unfinished ideas |
| `manuscript/` | Authoritative LaTeX notes and all compilation dependencies |
| `helpers/`, `experiments/` | Supporting reports, code, and computation artifacts |
| `finalization.md` | Final result and review provenance, when complete |

`MAP.md` is created and maintained by the lead as research develops. Large
artifacts stay in files; prompts encourage concise briefs and selected reading.
The templates in `prompts/` define the research standards and roles. Shared and
helper instructions are installed when a project is created; the lead and
discussion standing instructions are refreshed when their conversations resume.

Snapshot files are read-only hardlinks to hash-addressed objects in each
project's `.snapshot-objects/` directory. They are never linked to the mutable
workspace. New objects are published atomically; existing-snapshot migration
checks recorded hashes before atomically replacing files. Snapshot paths and
manifest hashes remain stable.

A complete claimed proof or counterexample is frozen using `snapshot-candidate`.
A fresh referee reviews that candidate, occupying one helper slot. The lead
addresses blocking findings and makes a final cleanup pass. The controller
records acceptance and requires both a recorded acceptance and `finalization.md`
before displaying a completed goal as finished. Re-review after substantive
edits is an agent instruction, not a machine-checked proof of equivalence.

## Control and discussion

The controller sets a continuation deadline and pauses the native goal with
automatic origin. It does not kill active turns, helpers, or computations at the
deadline. Pauses can therefore run long. Runtime outages are reconciled against
loaded threads; missing research threads are marked interrupted and require
explicit activation. Reboot recovery is not automatic research resumption.

Discussion uses a separate persistent thread and a stable project snapshot.
It reads relevant files on demand, can reason about new mathematics, and can
prepare downloadable files in its own writable directory. It cannot edit the
lead's research through the app's tools. Public assignment/activity records are
available on request, not attached to every question. Guidance is a separate
explicit user action; normal delivery occurs before the next research turn.

Accounts have separate Codex homes and conversations. Switching accounts between
sessions preserves project files, but an account without a saved conversation
starts with the files rather than the other account's conversation history.

## Implementation map

- `app/server.py`: HTTP routes, rendered Markdown, uploads/downloads, dashboard.
- `app/core.py`: sessions, goals, guidance, snapshots, accounts, activity records.
- `app/protocol.py`: JSON-RPC; uncertain mutations are not blindly retried.
- `app/runtime.py`, `app/config.py`: native process launch and installation settings.
- `app/activity.py`, `app/ui.py`: public task index and resource/time metrics.
- `app/pdf_refs.py`, `app/static/manuscript.js`: LaTeX-label links into stock PDF.js.
- `tools/install.py`, `tools/login.py`: Linux services and isolated account sign-in.

The UI is ordinary server templates, CSS, and JavaScript; no Node build is
required. MathJax and PDF.js are bundled for local serving. Research and
discussion runtime processes share a configurable systemd memory ceiling and
ordinary OS CPU scheduling. Multiple research projects can run at once with independent deadlines and
helper limits. There is no application cap on concurrent projects and no
separate computation queue. The shared memory ceiling applies to all projects
and accounts together. Project metrics omit RAM and allowance consumption
because those measurements are shared rather than attributable per project.

## Historical projects

`/old-projects` is a static, read-only index loaded from `archives/old-projects.json`
under the configured data directory. It does not poll or contact model services.
The optional file contains a `projects` list with `id`, `title`, `system`,
`output_label`, `agent_seconds` (or null), `partial`, and `time_note`. An entry
can link to a `chat_url` on `https://chatgpt.com`, or a `pdf` path relative to
the archives directory. Only catalog-listed PDFs inside that directory are served.
Private catalogs and PDFs are data, not source files; they are not committed.
Without a catalog, the page displays an empty state.

Timed sessions can renew the lead conversation every N sessions (default two),
or once on request. Fresh leads orient using saved files and delivered human
guidance; historical conversations and statistics remain available. Pauses within
a session retain the lead and helpers. Interrupted sessions count once research
has begun. Explicit native thread settings apply model changes before activation.

The Session queue page provides one shared queue across signed-in accounts.
Entries dispatch in priority order in rounds, with finite remaining session
counts; counted runs remain in history after removal. Account forecasts use
persisted allowance observations, normalized model-rate estimates and concurrent
work. The scheduler normally plans two projects per account and may add more if
drain is slow and memory permits. Manual pauses hold queue entries. Starts close
to reset pause further turns at the reset boundary; current work finishes.

Reset-clock activation uses a separate tiny inference and a durable read-only
check one hour later. Queue pause and activation enablement are separate controls.
The scheduler configuration stores per-account allowance multipliers; configure
these for the installation rather than assuming all accounts have equal quotas.
