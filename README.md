# Codex Prover
---

**AI Notice:** Other than this statement, everything in this repo was written by an LLM. Some prompts are inspired by the [Proof Council](https://github.com/1stproof/batch-3/tree/main/batch-3-submissions/proofcouncil) harness.

---
A small, self-hosted dashboard for mathematical research using Codex. Give it a
conjecture and reference files; a persistent lead prover works with up to three
helpers, maintains a LaTeX manuscript, and asks a fresh referee to check a
claimed solution. A separate discussion conversation lets you explore the
research and send guidance without taking over the prover's conversation.
Helpers start with fresh context in each new timed session; they can be reused
within that session, including after a pause.

This is experimental research software. Model review is not formal proof
verification. No API key is needed for the supported ChatGPT sign-in workflow.

## Requirements

- **Linux with systemd user services**, Python 3.11+, and a TeX distribution.
  Tested on an Ubuntu VPS; macOS/Windows can access its dashboard over SSH.
- A Codex installation with native goals, helpers, and the experimental
  app-server interface. **Tested with Codex 0.167.0.** The installer checks the
  required protocol methods but cannot guarantee compatibility with every
  release. Keep a known-working binary rather than upgrading during research.
- A ChatGPT/Codex account with access to the selected models. For manual sessions, choose Sol 6.2 or Astra 6.2 independently for the lead
  and for subagents (research helpers and referee). Both use Max reasoning and
  default to Sol. The discussion agent uses Astra 6.2 at Extra High. These model IDs and efforts may not
  be available to every account. See `app/ui.py`, `app/core.py`, `app/runtime.py`
  and `prompts/` if adapting the model configuration.
- Around 4 GiB RAM is a reasonable starting point. The default shared research
  runtime ceiling is 2560 MiB, separately from the dashboard's 700 MiB ceiling.
  Local computations can still exhaust that budget; this is not a per-task
  computation scheduler. Models run remotely.

## Install

Clone this repository and enter its directory. On Debian/Ubuntu:

```bash
sudo apt-get update
sudo apt-get install -y git python3-venv texlive-latex-base texlive-latex-recommended texlive-latex-extra util-linux coreutils
python3 -m venv .venv
.venv/bin/python -m pip install -r app/requirements.txt
```

Install Codex using the [official CLI instructions](https://learn.chatgpt.com/docs/codex/cli).
Pass the **native Codex executable** to the installer, particularly if your
`codex` command is a wrapper that changes `CODEX_HOME`:

```bash
.venv/bin/python tools/install.py --codex /absolute/path/to/codex
```

The installer checks the protocol, writes `config.local.json`, and installs
three user units: `codex-prover.service`, `codex-prover-runtime@.service`, and
`codex-prover.slice`. It does not start research or change your usual Codex
account. Options include `--port 8082`, `--memory-mib 2560`, `--data-dir PATH`,
`--check` (checks only), and `--start` (also starts the dashboard). Use a short
data directory path because Unix socket filenames have a length limit.

Sign in using the normal browser flow, then start the dashboard:

```bash
.venv/bin/python tools/login.py --name "My account"
systemctl --user enable --now codex-prover.service
```

On a VPS, forward the browser-login callback from your local machine first:

```bash
ssh -L 1455:127.0.0.1:1455 user@your-vps
```

Run `tools/login.py` in that SSH session and open the printed sign-in URL in
your local browser. Alternatively, use `tools/login.py --name "My account"
--device-code`, or start the dashboard first and use **Accounts → Add account**
(device-code login must be enabled for that account). See the
[official authentication guide](https://learn.chatgpt.com/docs/auth).
Terminal sign-in adds a new isolated account and requires Codex Prover to be
stopped; it never interrupts existing work for you.

For a VPS that should keep working after logout, enable user-service lingering:

```bash
sudo loginctl enable-linger "$USER"
```

## Open the dashboard

On the same Linux machine, open **http://localhost:8082**. From another machine:

```bash
ssh -N -L 8082:127.0.0.1:8082 user@your-vps
```

Then open the same URL locally. A reusable Mac launcher is included in
[`tools/Open Codex Prover.applescript`](tools/Open%20Codex%20Prover.applescript);
edit its SSH host and, if needed, ports.

The dashboard is for one trusted operator. It binds to loopback and has CSRF
protection, **not an internet-facing user-login system**. Keep it behind SSH;
do not publish the port directly. Agents can execute local code inside their
Codex workspace permissions. Use a trusted machine or a dedicated OS account.

## Research workflow

1. Create a draft with the exact target and any reference files. Nothing runs
   until you click **Start session** or place the draft in the enabled queue.
2. Choose the lead model, account, helper count, and duration. Defaults are Sol
   Max, three helpers, and five hours. Multiple projects may run at once, with
   no application limit on the project count. Choose up to 20 concurrent helpers per project, including the referee.
   All runtimes share the configured memory ceiling.
3. Read the developing manuscript/PDF, ask the separate discussion agent
   questions, or queue guidance. **Send now** delivers queued guidance to a
   loaded lead without starting an idle turn.
4. **Pause** or the session deadline prevents further autonomous turns. Current
   work finishes and saves its results, so stopping can overrun the deadline.
   Resume is explicit. The queue starts separate timed sessions before resets.
5. A claimed solution gets an independent review of a frozen candidate, then
   final corrections. Partial progress remains available between sessions.

Drag a project above the divider on the home page to put it in the queue. The
project drag handles also accept the up and down arrow keys.
With **Enable queue** on, the scheduler rotates through eligible projects as
each account's weekly reset approaches. It counts manual projects toward its
three-project limit. Queued sessions use Astra 6.2 Max for the lead, helpers,
and referee and run for up to five hours or until the reset, whichever comes
first. Pausing a project manually moves it below the divider.

**Download LaTeX** downloads a ZIP of `manuscript/`, including its inputs and
assets. PDF compilation is a separate bounded process: errors do not block
research, and the last successful PDF remains available. Manuscript citations
from discussion reuse a named PDF viewer tab.

The project resources panel records goal tokens, helper activity, and
research/agent wall time. Account allowance remains available in the home-page
Accounts panel; it is not attributed to individual projects. Token counters
are not a billing estimate.
There is no local percentage-reserve cutoff or default token budget.

## Data and maintenance

By default, **all private data lives in `data/`**, which Git ignores:
`accounts/` holds credentials and native conversations, `projects/` holds
research and snapshots, and `state/` holds SQLite records and private sockets.
Back up that directory securely, preferably while paused and services stopped.
Snapshots share identical immutable file contents within each project, including
PDF, discussion, and review copies. Live workspace files remain independent.
Never edit frozen snapshot files or `.snapshot-objects/` in place. Existing
installations can deduplicate saved snapshots with
`.venv/bin/python tools/deduplicate_snapshots.py`. This verifies file hashes
and preserves every snapshot path and manifest. Records are not automatically
deleted; monitor disk space as research grows.

Restart only the dashboard to reload application changes:

```bash
systemctl --user restart codex-prover.service
journalctl --user -u codex-prover.service -n 100
```

Native runtimes are separate services, so this leaves model processes running.
For runtime logs use, for example, `journalctl --user -u
codex-prover-runtime@a.service -n 100` (account `a`). A runtime crash requires
explicit research activation. A dashboard outage can delay its deadline pause.

Before replacing the Codex binary or reinstalling services, pause research,
wait for current work to finish, and stop the dashboard and runtime services:

```bash
systemctl --user stop codex-prover.service 'codex-prover-runtime@*.service'
```

Installation configuration is machine-local. `CODEX_PROVER_HOME`,
`CODEX_PROVER_CODEX`, and `CODEX_PROVER_PORT` can override it for direct runs;
systemd services normally read `config.local.json`. One installation per Linux
user is supported. Do not run a second dashboard against the same data directory.

For development checks (no model calls):

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q app/tests
```

See [the brief architecture notes](docs/architecture.md) and [prompt catalog](PROMPTS.md).
No license has yet been granted for this project's own code. Bundled libraries
retain their upstream licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
