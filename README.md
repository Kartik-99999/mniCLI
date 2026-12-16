# OmniCLI

Run Claude Code, Codex, and other AI coding CLIs as one team. Split work into tasks, isolate workers in Git worktrees, review each diff, and see which checks passed before calling the work done.

## Try it without an AI account

```bash
git clone https://github.com/Kartik-99999/mniCLI.git
cd mniCLI
python3 -m omnicli eval --simulate-routing --no-save
```

This runs five simulated routing scenarios without calling a model or saving results. It does not start coding workers. For a live run, see **Quick Start** below and bring a configured coding CLI.

![OmniCLI chat mode](docs/chat.png)

OmniCLI is host-verified on macOS (`arm64`, Python 3.9.6) with GitHub Actions CI configured across macOS (Python `3.9–3.13`) and Ubuntu Linux (`ubuntu-24.04` for Python `3.9`, `ubuntu-latest` for Python `3.10–3.13` with `bubblewrap`), and uses only the Python standard library at runtime. Native Windows is not supported because process management uses Unix process groups and POSIX file locks (see [docs/COMPATIBILITY.md](docs/COMPATIBILITY.md)).

Baseline CLI compatibility checked during development against Claude 2.1.332, Codex CLI 0.172.0, agy 1.5.18, and Muse 1.4.24 (automated test suites run offline using `tests/fake_agent.py`).

---

## ⚡ Quick Start

Install OmniCLI (`v2.0.0`, also runnable directly as `python3 -m omnicli` or via the backward-compatible legacy `cliconnect` alias) from a checkout:

```bash
python3 -m pip install .
# Or without build isolation on older Python 3.9 setuptools:
python3 -m pip install --no-deps --no-build-isolation .
```

```bash
# Chat with your lead AI
omnicli
#   you › build a todo app with FastAPI, SQLite and tests
#   you › why did t2 fail?
#   you › /              (live command menu; use arrow keys, then Enter to select)

# Start a team run directly
omnicli team "build a todo web app with a FastAPI backend, SQLite and tests" -d ./todo-app

# See which AI CLIs are ready
omnicli agents

# Preview the plan without starting workers
omnicli team "build a todo app" -d ./todo-app --plan-only

# Isolate parallel workers, review each task diff, and get a completion notification
omnicli team "build a todo app" -d ./todo-app --worktrees --approve-tasks --notify

# Other project tools
omnicli scan
omnicli project "setup python fastapi backend with pytest and git repo" --name api-service
omnicli chain "git rev-parse --short HEAD -> echo 'Latest commit: {prev}' -> echo 'Done!'"
omnicli recipe list
omnicli recipe run static-landing-page -d ./my-landing-page
```

### Team workflow tools

```bash
# Watch agents, task progress, blockers, output, and completed work
omnicli status --watch

# Open the animated office view in your browser
omnicli office -d ./todo-app

# Adjust a running (or resumable) run's budget before its next agent call
omnicli budget --dir ./todo-app --max-calls 12 --max-minutes 30

# Save and reuse common lead, worker, model, and budget settings
omnicli profiles save frontend-team
omnicli profiles list
omnicli profile use frontend-team

# Compare task outcomes, then replay a saved plan into a new empty directory
omnicli compare 1 2
omnicli replay 1 --dir ./todo-app-replay

# See task decisions and try a different agent from a task checkpoint
omnicli timeline 1 --diff
omnicli fork 1 t3 --agent muse

# Personal skill history, saved team lessons, and a blind bake-off for one task
omnicli skills
omnicli memory
omnicli arena 1 t3 --agents claude,codex,muse

# Review a UI screenshot with an image-capable reviewer
omnicli review --image ./homepage.png visual layout responsive behavior

# Start a local app, open it, capture the screen, and review the screenshot
omnicli visual -d ./todo-app --start-command "python3 -m http.server 8000" --url http://localhost:8000

# Open a draft pull request for a project with a pushed GitHub branch
omnicli pr --dir ./todo-app --base main --draft
```

`--worktrees` requires Git checkpoints. If the project has uncommitted or untracked files, OmniCLI protects those paths, asks the lead to plan around them, and automatically isolates its own tasks in worktrees. If a plan still overlaps protected work, it stops before editing. `--approve-tasks` shows each lead-reviewed diff before its checkpoint. `omnicli pr` uses the GitHub CLI (`gh`) and expects the branch to be pushed. `omnicli review --image` accepts screenshots captured with your desktop's screenshot tool.
`omnicli office` serves a live animated team view on loopback (only your own machine can open it). Pick a scene:
**Office** (at their desk = working, walking around = waiting, asleep = free, at someone else's desk = checking
their work) or **Cricket** (batting = working, bowling = checking work, non-striker = waiting, dugout = free).
Add `#demo` to the address to preview every state. Press Ctrl-C in the terminal to stop the server.

**Chat starts the office for you.** When you open `omnicli` (chat mode), the banner shows a private local link such as
`Live office http://127.0.0.1:8765/#key=…`. The key (kept in `~/.omnicli/office_key`, readable only by you) stops
other programs and users on your computer from reading your run; it stays the same, so you can bookmark the link.
Agent output shown on the page has anything that looks like an API key or token hidden.
Open it once and keep it open: it follows whatever project the chat is
working on. Before a run it shows your team at rest; when you ask for something, the team gets to work live.
Type `/office` to open it in your browser, or `/office 1` to view a saved run. It stops when you leave the chat.
Change this with `omnicli config set office open` (also opens the browser), `omnicli config set office off`
(don't start it), or `omnicli chat --no-office` for a single session.
In chat mode, typing `/` opens a live command menu. Use the arrow keys to highlight a command and Enter to
insert it; add any arguments, then press Enter again to run it.

---

## 🛠 Features

### 0. 🤝 AI Team Mode (`omnicli team`) — one command, many AI CLIs
Give one goal. A **lead** AI CLI plans the project and directs the **other AI CLIs** on your device
(`claude`, `codex`, `agy`, `muse`, …) until it is done:

```
you ──1 command──▶ LEAD (e.g. claude) ── plan: tasks + who does what + how to verify
                     │
                     ├─▶ worker agy   : t1 frontend        ─┐  run in parallel when
                     ├─▶ worker muse  : t2 backend + tests ─┘  their files don't overlap
                     │        └─ verify command ─▶ LEAD reviews ─▶ approve │ "revise: …" (retry)
                     │                                └─ git checkpoint per task
                     ├─▶ worker claude: t3 README (after t1, t2)
                     └─▶ LEAD final check ─▶ complete │ follow-up round
```

```bash
omnicli agents                        # which AI CLIs are installed AND logged in
omnicli team "<goal>" -d ./my-app     # plan, confirm, build, review, report
omnicli team "<goal>" -d ./my-app --plan-only   # just see the plan
omnicli team --resume -d ./my-app     # continue after Ctrl-C / a crash / --plan-only
omnicli team "<goal>" --lead agy --workers claude,muse -j 3 -y
```

How it behaves:
- **Health check first** – every AI CLI is pinged headlessly; logged-out ones (e.g. `codex` with an expired token)
  are left off the team with the reason shown. Successful pings are cached for 6 h; failures are re-checked every run.
- **Self-healing** – if a worker crashes, times out or turns out to be logged out, its task is handed to another worker.
  If the lead fails, another ready agent takes over as lead.
- **Plan by workflow.** The lead names the actions a user should be able to perform, the observable outcomes,
  and the task whose test exercises each one. Workers receive the original goal, shared implementation
  decisions, and these workflows. Chat builds also carry the user's original request alongside the proposed brief.
- **Repair failed behavior.** A failing task check goes back to the worker with its command and output.
  The lead reviews the work after the check stops failing. A rejected isolated worktree is retained for inspection.
  The `--retries` setting controls the number of repair attempts (default 1).
- **Honest final check** – before the lead's final review, OmniCLI re-runs every task's `verify` command on the
  finished project and gives the lead the real results (the lead itself is read-only and can't run commands).
  A worker that exits 0 but produces nothing (e.g. a tool was auto-denied headlessly) counts as failed and the task
  moves to another worker. The report lists the evidence for each agreed workflow. Unmet or unverified
  workflows keep the run incomplete and can trigger focused repairs within the configured rounds and budget.
  For an interactive workflow, the final review requires a linked executable check and a specific observation.

  For a Word, PowerPoint, and Excel-style suite, examples include reopening a formatted document, presenting
  slides in their new order, and recalculating a spreadsheet formula after a cell edit.
- **Checkpoints** – each finished task is a git commit (`t2: Backend API [muse]`), so you can inspect or revert any
  agent's work. Logs and state live in `<project>/.omnicli/team/` (git-excluded); the final `REPORT.md` is there too.
- **Safe by default** – workers use each CLI's own safe auto-edit mode (Claude `acceptEdits` + an allow-list of
  build/test commands without `pip`/`rm`/`curl`, Codex `workspace-write` sandbox, Antigravity `--mode auto --sandbox`
  with the same command allow-list passed via its session-only `--settings`,
  Muse's default sandbox). Nothing disables an agent's permission system. Workers are told never to install anything
  outside the project. Note that Muse's default sandbox *does* allow network access to package indexes, so for Muse that
  rule is an instruction, not an enforced limit (in testing it once ran `pip install pytest` into the user's Python).
- **Check commands are validated and sandboxed** – `verify` commands come from the lead AI, so they may only use
  allowed forms: `python3 -m <test module or project module>` / `python3 <project file>.py`, `node --test`,
  `npm|pnpm|yarn|bun test` or `run <script>`, `go test|vet|build`, `cargo test|check|…`, `npx <test tool already
  installed>`, read-only checks (`test`, `grep`, `diff`, …), joined with `&&`/`||` or piped into read-only tools.
  No inline code, `$`, `;`, sub-shells, URLs, `..` or paths outside the project. Anything else is dropped (the task
  is then reviewed by reading the code), and every command that will run is shown in full with the plan. Checks
  run **without a shell** (nothing is expanded after checking), and each process runs fail-closed under an OS sandbox: **no network; on macOS (`sandbox-exec`) nothing in your home folder can be read except the project and toolchain folders (with `.omnicli` and `.cargo/config.toml` hidden), no programs from your home folder or `security`/`curl`/`ssh` can run, and writes stay inside the project and temp/caches; on Linux (`bubblewrap` `bwrap`) `--unshare-all` disables networking, `$HOME` and `/tmp` are ephemeral `tmpfs` mounts with secret dotfile literals masked, and `.git`/`.omnicli` stay read-only**. Opt out knowingly with `omnicli config set verify_policy trust` /
  `verify_sandbox false`. OS sandboxes are strong defense-in-depth, not hypervisor/VM isolation — the tests themselves are still AI-written code, so use a container/VM for untrusted projects.
- **No secrets leak to the AIs** – AI CLIs and the commands they run get an allow-listed environment: basics,
  proxies/certificates, toolchain paths, and only *that* AI's own variables (`ANTHROPIC_*` for Claude, `OPENAI_*`
  for Codex, …). Cloud keys, deploy tokens and your SSH agent are not passed. Add what a project needs with
  `omnicli config set env_passthrough AWS_PROFILE,DATABASE_URL`.
- **Git only after you approve** – the repository and checkpoints are set up after you accept the plan; existing
  files are listed and you're asked before the baseline commit. `.env`, keys, certificates, `.npmrc`, cloud
  credentials and Terraform state are always kept out of checkpoints.
- **Team memory stays in its project** – lessons from reviews are stripped of paths, emails and key-like strings and
  reused only in the project they came from (`omnicli config set memory_scope global` to share them).
- **Customisable** – change strengths, flags or add any other AI CLI in `~/.omnicli/agents.json`:

```json
{
  "agents": {
    "claude": {"strengths": "my backend expert"},
    "mybot": {"name": "My Bot", "bin": "mybot", "readonly": ["ask", "{prompt}"], "edit": ["do", "--dir", "{dir}", "{prompt}"]}
  },
  "disabled": ["agy"]
}
```

### Learning and advanced team modes

- **Local skill history:** task categories, first-pass approvals, revisions, and duration feed `omnicli skills`.
  Once an agent has at least three recorded tasks in a category, the lead gets the aggregate as a routing hint; worker selection also applies a Bayesian category/recency confidence prior (`score_candidates`) over logged outcomes.
- **Usage-cap-aware routing:** when OmniCLI detects a provider reset time, `omnicli usage` shows it and the scheduler
  sends work to another available agent or queues work until the earliest known reset.
- **Independent review and tests:** `--cross-vendor-review` requires a reviewer from another provider;
  `--red-team` asks a different provider to add adversarial tests before verification and review.
- **Human teammate:** add `--human` or include `me` in `--workers claude,codex,me`. OmniCLI pauses with the task
  and workspace path, then runs the normal verify and review steps when you return `done`.
- **Workflow checks during team runs.** Before a worker edits, OmniCLI runs the planned interaction checks from
  finished tasks. Each revision must keep the passing checks working. A failed interaction goes to another
  available worker within the existing retry budget, or back to the same worker when running solo.
  With `--worktrees`, a rejected implementation stays in its isolated directory.
- **Blind arena.** `omnicli arena REF TASK --agents claude,codex[,muse]` compares implementations in separate
  Git worktrees. Each candidate must pass the configured task check and preserve every tested interaction that
  passed on the starting commit. If one candidate also restores everything another restores and more, OmniCLI
  favors it. The lead judges ties and trade-offs using anonymized diffs, check results, and the original goal.
  The winner's patch is staged for inspection.
- **Flight recorder and branching:** `omnicli timeline REF --diff` shows attempts, review feedback, checkpoints,
  and saved diffs. `omnicli fork REF TASK --agent muse` makes a worktree at the task's parent checkpoint and resumes
  from that task with the selected agent.
- **Team memory:** revision feedback is saved as short local lessons and relevant lessons are included in later task
  prompts. `omnicli memory` shows the saved entries. They live in `~/.omnicli/team_memory.jsonl`.

---

### 0a. 💬 Chat mode (`omnicli` / `omnicli chat`)
Run `omnicli` with no arguments in a terminal and talk to it in plain English, like Claude Code:
- **Plain text** goes to the lead AI (read-only). It answers questions about the current project (it can read the
  files and the team's history) and, when you ask for code to be built or changed, proposes a team run —
  you confirm the goal and folder, then the plan, before anything starts.
- **Inspect/utility `/commands`** run immediately with no AI call (`/status`, `/logs t2`, `/undo t3`,
  `/usage`, `/export`, `/project <dir>`, `/new <dir>`, `/lead <agent>`, `/clear`, `/help`, `/exit`), while `/build <goal>`, `/review`, `/continue`, and `/resume` invoke the AI team or reviewer after confirmation.
- **`!command`** runs a shell command in the project folder (`!ls`, `!git log --oneline`).
- **Drop an image** (screenshot, mockup, error) into the terminal: after Enter it shows as `[Image #1]`, a safe copy is
  kept in `~/.omnicli/chat/attachments/`, and it is sent to the AI — attached natively for Codex and Muse, opened by
  path for Claude. If the AI you're talking to can't view images (Antigravity), an AI that can answers that message.
  Mention `[Image #N]` in a build request and the whole team gets the image as a reference.
- The project is the folder you launched from (new projects started from your home folder go to
  `~/omnicli-projects/`). The AI can only run allow-listed `omnicli` commands for you, never shell commands,
  and never with `-y` — anything that changes things still asks you. Ctrl-C stops a running team and returns to chat.

### 0a+. 🎛 Choose your team: lead, workers, models, effort
| What | Command line | In chat |
|---|---|---|
| Build a custom team and choose each member's model | `omnicli setup` | `/team custom` · `/setup` |
| Save, restore, or list named team lineups and model choices | `omnicli profiles save NAME` · `omnicli profile use NAME` | `/team save NAME` · `/team use NAME` · `/team list` |
| Which AI leads (plans + reviews) | `omnicli config set lead agy` · `team --lead agy` | `/lead` (menu) |
| Which AIs do the work | `omnicli config set workers claude,muse` · `team --workers ...` | `/workers` |
| Worker model for each CLI | `omnicli models` · `config set models.codex gpt-6-sol` · `team --model codex=gpt-6-sol` | `/model [agent]` |
| Lead model, independently from the same CLI's worker model | `config set lead_models.claude opus` · `team --lead-model claude=opus` | `/lead-model [agent]` or `/team custom` |
| Worker reasoning effort | `config set effort.agy high` · `team --effort agy=high` | `/effort [agent]` |
| Lead reasoning effort | `config set lead_effort.codex xhigh` · `team --lead-effort codex=xhigh` | `/lead-effort [agent]` |
| Who does which task | at the plan prompt press **e**, then `t2=codex t3=muse` | same |

Model lists come from the CLIs themselves: `agy models`, `codex debug models`, the aliases documented in
`claude --help` (fable / opus / sonnet, or a full model name), and Muse's live `model/list` catalog. Run
`omnicli models muse --refresh` to refresh Muse's catalog; `/model` and setup show every returned model. Typed
names are validated where the CLI can tell us. When a model exposes its own effort tiers, OmniCLI checks those
before passing a saved effort; an unconfirmed Codex tier falls back to the CLI default.
Each CLI has a worker model and an optional separate lead model. For example, Claude can use Sonnet for
worker tasks and Opus for planning and review in the same run. Model choices are read from that CLI's own
catalog. Save a lineup after configuring it with `/team save NAME`, then switch back with `/team use NAME`.

#### Compare reasoning effort on scored examples

`omnicli tune` compares the current effort with `medium` and `high` for each installed adapter's
configured worker and lead models. Shared model and effort settings need only one comparison. Each
tier gets one read-only AI call in a fresh temporary folder with the same four code-reasoning questions.
The score counts exact JSON answers, and the output includes elapsed time. These calls use provider quota.

```sh
omnicli tune                                # show scores and recommendations
omnicli tune codex --efforts high,xhigh     # compare specific tiers for one adapter
omnicli tune muse --all-models              # also evaluate models outside the configured team
omnicli tune --cases examples.json --apply  # save strictly better scores on your own examples
```

Use examples from the work you care about. Each entry in the JSON file has a prompt and an expected
JSON value. OmniCLI sends the questions to the selected provider and scores the answers locally.

```json
{"boundary": {"prompt": "For Python range(2, 5), return the included integers as an array.", "expected": [2, 3, 4]}}
```

With `--all-models`, each additional catalog model incurs its own calls. Only configured roles can
receive saved settings. Ties keep the current setting. Failed CLI calls are reported separately. A higher score measures
performance on the supplied examples. For a full implementation task, use `omnicli arena` to compare
the agents using their saved model and effort settings.

### 0b. 🧭 Claude-style session commands

Everything you'd reach for in Claude Code, for a team run:

| Claude Code | OmniCLI | What it does |
|---|---|---|
| `claude -c` | `omnicli continue` · `omnicli team -c` | Continue your most recent unfinished run |
| `claude --resume` | `omnicli resume [#\|path\|name]` · `omnicli runs` | Pick any run (interactive picker with no argument) |
| `/status` | `omnicli status [--watch] [--json]` | Live progress: phase, tasks, who's working, last output |
| transcripts | `omnicli logs [TASK] [--lead] [--prompt] [--follow]` | Every prompt and every agent's output, live with `--follow` |
| `/usage`, `/cost` | `omnicli usage [--by agent\|kind\|run\|day] [--native]` | AI calls, time and **estimated** tokens per agent / run / day |
| `/doctor` | `omnicli doctor [--fix] [--check]` | Install, git, config, agent logins, stale/interrupted runs |
| `/config` | `omnicli config [list\|get\|set\|unset\|edit\|reset]` | Saved defaults for every `team` flag |
| `/init` | `omnicli init` | Create `~/.omnicli/config.json` + `agents.json` templates |
| `/rewind` | `omnicli undo TASK` (alias `rewind`) | `git revert` one task's checkpoint, mark it to redo |
| `/export` | `omnicli export [--format md\|json\|html]` | Full run report; HTML is one self-contained file |
| `/review` | `omnicli review [focus] [--fix]` | Lead reviews any project; `--fix` sends the team to fix it |
| `--model`, `--lead-model`, `--effort`, `--lead-effort` | `omnicli team --model claude=sonnet --lead-model claude=opus` | Separate worker and lead models and compatible reasoning effort tiers |
| budget | `--max-calls N` · `--max-minutes M` | Stop cleanly when reached (exit 3); resume later |
| `-p --output-format json` | `--json` · `-q` | One JSON summary line; quiet output |
| `--add-dir` | `--add-dir DIR` | Extra folders workers may use (claude/codex/agy) |

```bash
omnicli config set lead claude        # defaults for every run
omnicli config set models.claude opus
omnicli team "build X" -d ./x -q      # start
omnicli status --watch                # in another terminal
omnicli logs t2 --follow              # watch one worker live
omnicli undo t2 --note "use SQLite"   # rewind a task, then:
omnicli continue
omnicli usage --by run                # what it cost
omnicli export --format html          # shareable report
```

Usage is recorded from every AI call into `~/.omnicli/ledger.jsonl`; token counts are estimates
(characters ÷ 4) because AI CLIs don't report tokens in a common format. `omnicli usage --native`
also shows a CLI's own quota report where one exists (currently `muse usage`).

---

### 1. 🎯 Single Command → Full Project (`omnicli project`)
Give 1 high-level command or goal. OmniCLI:
- Analyzes your project intent (Fullstack, React, Python/FastAPI, Docker, Static Site, etc.).
- Inspects which CLIs are available on your device (e.g., uses `pnpm` if installed, falls back to `npm` or `yarn`; checks `docker`, `git`, `python3`).
- Constructs an ordered dependency graph (Scaffolding → Virtualenv/Dependencies → Code Generation → Testing → Version Control → Containerization).
- Visualizes the execution plan in an interactive table and runs every step with real-time output.

```bash
# Fullstack Web + API
omnicli project "create fullstack react fastapi app with git and docker" --name fullstack-demo

# Python API with Unit Tests
omnicli project "setup python fastapi backend with pytest and git repo" -y

# Modern React / Vite App
omnicli project "setup vite react web app with git repo"
```

---

### 2. 🔍 Device CLI Discovery (`omnicli scan`)
OmniCLI scans system `$PATH` and local binary directories (`/opt/homebrew/bin`, `~/.local/bin`, `/usr/local/bin`, etc.) to discover and categorize all available command-line tools:
- **SCM:** `git`, `gh`, `svn`, `hg`
- **Package Managers:** `npm`, `pnpm`, `yarn`, `bun`, `pip`, `pip3`, `poetry`, `uv`, `cargo`, `brew`, `composer`, `gem`
- **Runtimes & Compilers:** `python3`, `python`, `node`, `deno`, `go`, `rustc`, `gcc`, `clang`, `java`, `javac`, `swift`, `php`, `ruby`
- **Containers & Cloud:** `docker`, `docker-compose`, `colima`, `podman`, `kubectl`, `helm`, `terraform`, `aws`
- **Build & Tasks:** `make`, `cmake`, `gradle`, `mvn`, `npx`
- **Testers & Linters:** `pytest`, `eslint`, `prettier`, `ruff`, `black`, `mypy`, `tsc`
- **AI Agents:** `claude`, `codex`, `agy`, `AGY`, `muse`, `higgsfield`, `kiro-cli`
- **Network Utilities:** `curl`, `wget`, `jq`, `openssl`, `ssh`, `rsync`
- **System Utilities:** `tar`, `zip`, `unzip`

```bash
# View all installed tools
omnicli scan

# Filter by category
omnicli scan -c package_manager
omnicli scan -c container
```

---

### 3. ⛓️ Smart CLI Chaining (`omnicli chain`)
Chain multiple disparate CLI commands using `->` notation. Outputs from earlier CLIs are automatically passed downstream using `{prev}`:

```bash
# Grab git commit and feed it into docker tag:
omnicli chain "git rev-parse --short HEAD -> echo 'Building release {prev}' -> echo 'Success!'"
```

---

### 4. 📄 Declarative Pipeline Runner (`omnicli run`)
Run multi-step JSON/TOML pipeline workflows with variables, conditions, and automatic fallbacks:

```json
{
  "name": "fullstack-app",
  "steps": [
    {
      "id": "scaffold",
      "cli": "mkdir",
      "command": "mkdir -p backend frontend"
    },
    {
      "id": "backend",
      "cli": "python3",
      "command": "python3 -c \"open('backend/app.py', 'w').write('print(\\\"OK\\\")')\"",
      "depends_on": ["scaffold"]
    },
    {
      "id": "git",
      "cli": "git",
      "command": "git init && git add . && git commit -m 'Scaffold'",
      "depends_on": ["backend"]
    }
  ]
}
```

Execute with:
```bash
omnicli run pipeline.json -d ./my-project
```

#### Dynamic Interpolation Reference:
- `{prev}` or `{{prev}}` : Standard output of the immediately preceding step.
- `{{steps.<id>.stdout}}` : Standard output of a specific previous step.
- `{{steps.<id>.stdout_trimmed}}` : Trimmed stdout.
- `{{steps.<id>.first_line}}` : First line of stdout.
- `{{steps.<id>.json.<field>}}` : Parsed JSON output property from CLI.
- `{{project.dir}}` : Target project working directory.
- `{{env.VAR_NAME}}` : Allowlisted non-secret environment variable (`security.filtered_env(allow_fake_env=False)`).

---

### 5. 📦 Built-in Project Recipes (`omnicli recipe`)
OmniCLI includes these built-in recipes:
- `ai-trio-work`: **AI CLI diagnostics** — runs `muse`, `codex` and `agy` health/version checks in parallel and writes `AI_TRIO_REPORT.md` + `agent_ensemble_config.json`. It does not make the agents build anything together — use `omnicli team` for that.
- `python-service`: Isolated virtualenv, requirements, automated pytest verification, git repository.
- `static-landing-page`: Responsive HTML/CSS scaffolding, git commit, socket/HTTP port check.
- `docker-container`: Dockerfile generation, docker build, test container verification.

```bash
omnicli recipe list

# Health/version diagnostics for muse, codex and agy
omnicli recipe run ai-trio-work -d ./ai-trio-project --parallel

# Run standard project recipes
omnicli recipe run python-service -d ./my-service
```

---

## 🧪 Testing & Verification

Run the included offline unit/integration test suite, static hygiene/workflow audit, stdlib coverage measurement, and reproducible benchmarks (no AI provider API keys required):

```bash
python3 -m compileall -q -f omnicli tests scripts bin setup.py
python3 scripts/ci_checks.py
PYTHONPATH=. python3 -m unittest discover -s tests -p "test_*.py"
python3 scripts/measure_coverage.py --critical-only
python3 scripts/benchmark.py --runs 3 --json
```

Run the offline 5-scenario Bayesian routing simulation (`"source": "simulated"`, no AI calls) cleanly with:

```bash
omnicli eval --simulate-routing --no-save
```

*(Note: running `omnicli eval` without `--simulate-routing` or `--fake-script` defaults to `"source": "provider"` and invokes configured installed AI CLIs read-only.)*

---

## 📚 Documentation

- **[Security Policy & Trust Boundaries](SECURITY.md)** (`verify_sandbox=true` fail-closed defaults, env filtering, redaction)
- **[Architecture Guide](docs/ARCHITECTURE.md)** (module boundaries & dependency flow)
- **[Platform Compatibility Matrix](docs/COMPATIBILITY.md)** (macOS/Linux `bubblewrap`, Python `3.9–3.13`, packaging)
- **[Troubleshooting Guide](docs/TROUBLESHOOTING.md)** (sandbox setup, legacy `setuptools 58.0.4`, quota caps, `office` lock keys)
- **[Contributing Guide](CONTRIBUTING.md)** & **[Changelog](CHANGELOG.md)**
- **Engineering Audit & Benchmarks:** [docs/engineering/PROGRESS.md](docs/engineering/PROGRESS.md) (`PROGRESS.md`, `AUDIT_FINDINGS.md`, `TEST_RESULTS.md`, `BENCHMARK_RESULTS.md`, `SECURITY_ASSESSMENT.md`, `ARCHITECTURE_DECISIONS.md`, `SKILLS_REGISTRY.md`, `HANDOVER.md`, `NEXT_AGENT_PROMPT.md`)

---

## 📂 Architecture

```text
omnicli/
├── .github/workflows/       # SHA-pinned CI & security workflows (macOS/Linux Py 3.9–3.13)
├── bin/omnicli              # Standalone CLI runner script
├── omnicli/
│   ├── __main__.py          # `python3 -m omnicli` entrypoint
│   ├── cli.py               # Lazy CLI entrypoint, help, JSON/stderr routing & Py3.9 TOML parser
│   ├── conductor*.py        # Modular team orchestrator (tasks, execution, prompts, git)
│   ├── engine.py · dag.py   # Validated DAG & parallel pipeline execution orchestrator
│   ├── runtime_proc.py      # Non-blocking selectors I/O, monotonic timeouts & PGID tree reaper
│   ├── safecmd.py           # AST verify parser + fail-closed sandbox-exec / bubblewrap runner
│   ├── security.py          # Env allowlist, secret redaction, 0o600/0o700 & path containment
│   ├── storage.py           # Locked atomic JSON persistence & corruption quarantine
│   ├── evals.py             # Reproducible offline evaluation harness (`omnicli eval`)
│   ├── agents.py · ledger.py · budgets.py · profiles.py · runs.py · settings.py
│   ├── commands/            # Pluggable subcommands (`doctor`, `office`, `status`, `chat`, etc.)
│   │   └── office_assets/   # Zero-dependency accessible HTML/CSS/SVG/JS live scenes
│   └── ui.py · models.py · context.py · planner.py · recipes.py · scanner.py
├── scripts/
│   ├── ci_checks.py         # AST Py3.9 compat, zero-deps, secret/flag, workflow & dist gate
│   ├── measure_coverage.py  # Stdlib `trace` + `dis.findlinestarts` coverage tool
│   └── benchmark.py         # Offline performance & memory benchmark suite
├── pyproject.toml · setup.py · MANIFEST.in
└── tests/                   # Automated unit, security, concurrency, CI & UX regression suites
```
