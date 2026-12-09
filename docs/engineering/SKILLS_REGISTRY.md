# Skills & Specialized Subagents Registry

**Supervisor / Primary Coding Model:** Gemini 4 Hydrogen  
**Repository:** `Kartik-99999/mniCLI` (`/Users/kartikbhardwaj/omnicli`)  
**Policy:** External skills and agent templates are treated as passive reference text only after source and license inspection. Bundled executable scripts in external repos are NOT executed automatically and no external secrets or permissions are exposed.

---

## 1. Local Built-In & Pre-Installed Skills

| Skill / Pack | Specialized Role | Source / Origin | Pinned Version / Commit | License | Installation Location | Compatibility Status | Security Review Status | Tasks Performed | Measured Effectiveness |
|---|---|---|---|---|---|---|---|---|---|
| `gstack` (`review` skill inspected) | Pre-landing adversarial diff review & engineering rigor | Pre-installed local skill (`Garry Tan`) | `be64b102975afe46f35dd27d3fe7c6908d7c9d5e` | MIT | `/Users/kartikbhardwaj/.claude/skills/gstack` | Reference methodology compatible; native Claude hooks ignored | Reviewed `review/SKILL.md` (L1-100) & `LICENSE`; scripts not executed | Guides `independent_reviewer` subagent adversarial diff reviews | High: caught `review --image` `NameError`/symlink gap & `atomic_write_text(root=)` bug before M1 sign-off |
| `claude-security` (`threat-model` skill inspected) | STRIDE threat modeling, trust boundary & precondition verification | `anthropics/claude-plugins-official` (cached local plugin) | `v0.13.1` (`0fbfda5a91f4adc311daca25acc99132f40f0b6e`) | See plugin `LICENSE` (`Anthropic`) | `/Users/kartikbhardwaj/.claude/plugins/cache/claude-plugins-official/claude-security/0.13.1` | Prompt methodology compatible; native hooks ignored | Reviewed `.claude-plugin/plugin.json` & `skills/threat-model/SKILL.md`; hooks not executed | Guides `security_engineer` threat modeling & precondition verification | High: produced 6-boundary STRIDE model & M1 `security.py` spec |
| `security-guidance` | Vulnerability pattern checks (injection, XSS, SSRF, secrets) | `https://github.com/anthropics/claude-plugins-official/tree/main/plugins/security-guidance` | `v2.0.21` (`73c8cf3ea7e296057b467990f2f5d61b4c922260`) | Not stated in `plugin.json` | `/Users/kartikbhardwaj/.claude/plugins/cache/claude-plugins-official/security-guidance/2.0.21` | Prompt methodology available locally | Checked `.claude-plugin/plugin.json`; passive inspection only | Reference baseline for `security_engineer` & `red_team_specialist` | Baseline loaded |
| `frontend-design` | UI/UX craftsmanship for dashboard & CLI-adjacent HTML | `claude-plugins-official` (`Anthropic`) | `v1.1.1` (`a7ba5b93db0c7c8d17f3f1d25853adca79598a1a`) | Not stated in `plugin.json` | `/Users/kartikbhardwaj/.claude/plugins/cache/claude-plugins-official/frontend-design/1.1.1` | Applicable as design rubric for zero-dependency HTML/CSS/JS | Checked `.claude-plugin/plugin.json` | Assigned to inform M8 UI/dashboard review | Scheduled for M8 |
| `agy-customizations` | Built-in Antigravity skills/rules/plugins reference | Built-in Antigravity CLI skill | Session built-in | Built-in | `/Users/kartikbhardwaj/.gemini/antigravity-cli/builtin/skills/agy-customizations/SKILL.md` | Native to runtime | Inspected `SKILL.md` (L1-109) | Reference for Antigravity workspace conventions | Applied in M0 setup |

---

## 2. Acquired Open-Source Skill Repositories (Isolated Directory)

All external repositories were cloned `--depth 1` into `/Users/kartikbhardwaj/.agents/acquired-skills/` (outside workspace repo), inspected statically before use, and pinned to exact commit SHAs. Zero bundled JS/Shell scripts have been executed.

| Skill / Pack | Specialized Role | Source Repository URL | Pinned Commit | License | Installation Location | Compatibility Status | Security Review Status | Tasks Performed | Measured Effectiveness |
|---|---|---|---|---|---|---|---|---|---|
| `trailofbits/skills` (`sharp-edges`, `insecure-defaults`) | Footgun & misuse-resistant API audit, fail-open default analysis | `https://github.com/trailofbits/skills.git` | `149d7b21f4067765b82e67029730b42d228ef4b4` | CC-BY-SA-4.0 | `/Users/kartikbhardwaj/.agents/acquired-skills/trailofbits-skills` | Prompt rubrics compatible; Node audit scripts excluded from execution | Inspected `LICENSE`, `sharp-edges/SKILL.md`, `insecure-defaults/references/fail-open-security.md`; JS scripts not executed | Guides `security_engineer` & `red_team_specialist` SEC-01..05 analysis | High: exposed `office.py` CSP script newline mismatch & `safecmd` bundled/colon flags |
| `wshobson/agents` (`security-auditor`, `threat-modeling-expert`, `architect-review`, `code-reviewer`, `legacy-modernizer`, `python-pro`, `test-automator`, `performance-engineer`, `frontend-developer`, `github-actions-templates`) | Architecture, Python engineering, refactoring, QA automation, performance, CI/CD, security review | `https://github.com/wshobson/agents.git` | `e66c24f24d475dff3d34cc3042038b4003ced44e` | MIT | `/Users/kartikbhardwaj/.agents/acquired-skills/wshobson-agents` | Prompt specs adapted strictly for OmniCLI Python 3.9 stdlib-only constraints | Inspected `LICENSE` & agent markdown prompts (`security-auditor.md`, `threat-modeling-expert.md`, `architect-review.md`, `code-reviewer.md`, `legacy-modernizer.md`, `python-pro.md`, `test-automator.md`, `performance-engineer.md`, `frontend-developer.md`, `github-actions-templates/SKILL.md`); passive markdown only | Reference definitions for 8 OmniCLI specialized subagents | High: backed M1 independent & red-team reviews |
| `arjunprabhulal/devops-skills` (`ci-cd/pipeline-security`) | Hardened CI/CD pipelines, SHA-pinning, least-privilege runner permissions | `https://github.com/arjunprabhulal/devops-skills.git` | `0c89b7ed911082d77b0674759fc3a7ac3814c354` | MIT | `/Users/kartikbhardwaj/.agents/acquired-skills/devops-skills` | Guidance directly compatible with GitHub Actions YAML hardening | Inspected `LICENSE` & `skills/ci-cd/pipeline-security/SKILL.md` (L1-134); repo scripts not executed | Enforced M7 GitHub Actions security controls across `ci.yml`, `security.yml` & `ci_checks.py` | High: drove zero-secret `permissions: {}`, SHA-pinning & comment/spacing bypass audit |

---

## 3. Session Specialized Subagents Defined (`define_subagent`)

All subagents run on Gemini 4 Hydrogen (`Model: inherit`) with least-privilege permissions (`EnableWriteTools: false` for audit/review roles) and Python 3.9 stdlib constraints.

| Subagent TypeName | Specialized Role | Grounded Skills / References | Invocation Status | Verification Notes |
|---|---|---|---|---|
| `security_engineer` | Security architecture & STRIDE threat modeling | `claude-security` (`threat-model`), `trailofbits` (`sharp-edges`, `fail-open-security`), `wshobson` (`security-auditor`, `threat-modeling-expert`) | Completed M0/M1 Threat Model & `security.py` architecture | Verified exact file/line evidence across TB1–TB6, STRIDE matrix, & `omnicli/security.py` spec |
| `red_team_specialist` | Adversarial exploit & bypass testing | `trailofbits` (`sharp-edges`), `security-guidance`, `gstack` (`review`) | Completed M0 audit + M1 final verification (**PASS**) | Identified & re-verified closure of bundled/colon `safecmd` bypasses, pre-mkdir symlink escape, Markdown breakout, & `office` script CSP byte alignment |
| `systems_concurrency_engineer` | Subprocess lifecycle, pipe deadlocks, DAG, locking | Stdlib POSIX/subprocess safety + concurrency rigor | Completed M0 audit + M2 final verification (**PASS**) | Caught & re-verified closure of fan-in `ValueError` hang, PID-reuse `killpg`/reap race, `agents` cache locks & TOML UTF-8 escaping |
| `python_architect` | Python 3.9 stdlib module boundaries & M3 decomposition | `wshobson` (`architect-review`, `legacy-modernizer`, `python-pro`) | Completed M3 architecture blueprint & post-refactor verification (**PASS**) | Designed 6-group DAG split, facade re-exports & `mock.patch` delegation; verified all 21 M3 files |
| `qa_engineer` | Deterministic regression, coverage & E2E suites | `wshobson` (`test-automator`) | Completed M6 P0/P1/P2 coverage matrix (`12538f8d`) | Identified exact gaps raising critical coverage `84.9% -> 90.5%` across 4 new suites (+20 tests) |
| `devops_release_engineer` | SHA-pinned GitHub Actions & PEP 621 packaging | `devops-skills` (`pipeline-security`), `wshobson` (`github-actions-templates`) | Completed M7 CI/CD & `ci_checks.py` spec (`0373284f`); queued for M8 packaging | Caught Ubuntu 24.04 AppArmor+`bwrap` prerequisite, `hostedtoolcache` sandbox limit, & `setuptools>=77` `Metadata-Version: 2.4` wheel risk |
| `ux_frontend_specialist` | Terminal UX, ANSI/`NO_COLOR`, clean JSON & HTML/CSS/JS | `frontend-design`, `wshobson` (`frontend-developer`) | Defined; queued for M8 | — |
| `independent_reviewer` | Final adversarial pre-landing & release verification | `gstack` (`review`), `wshobson` (`code-reviewer`) | Completed M1–M7 (**PASS**) | Caught M7 `_load_toml` key escaping/empty-key/`=`/inline-table edge cases, YAML `#` comment/`permissions` spacing/block-scalar bypasses, & `venv-wheel` pip upgrade need (`3471e796` **PASS**) |
