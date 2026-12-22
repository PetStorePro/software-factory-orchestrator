# The Software Factory

The Software Factory turns GitHub Issues and Petstore backend errors into pull requests backed by CI and an independent AI review. It runs locally on macOS with Python, GitHub CLI and Codex CLI. Codex uses the existing ChatGPT login. Petstore and optional Bugsink monitoring run separately through Docker Compose.

**Current endpoint:** `READY_FOR_HUMAN_REVIEW`. Automatic merge and verification of the merged app on the local machine are final milestone work.

## How it works

```text
Petstore backend error → Bugsink → GitHub Issue
                                        ↓
                              Oldest eligible Issue
                                        ↓
               Developer → Feature branch and PR → CI
                                                   ↓
                                        Independent Reviewer
                                                   ↓
                                         READY_FOR_HUMAN_REVIEW
```

The loop processes one Issue and one agent at a time. If CI fails or the Reviewer requests changes, the Developer receives the available feedback and updates the same PR. The factory checks CI against the current commit and starts the Reviewer in a fresh session. Review findings are posted as GitHub comments and attached to changed lines where possible.

When Bugsink is enabled, `once` and `watch` poll it before taking work from the queue. The first poll records existing issues as a baseline. Later polls import new issues with a filtered summary and report link. A local mapping and a marker in the GitHub Issue help recover without creating duplicates. The default limits are one new ticket per cycle and three per day.

## What makes this factory different

- **A Petstore error can start work on its own.** Bugsink groups repeated backend exceptions. The factory imports each new group as one ticket and queues fixes for known business routes such as inventory and sales. Errors on auth, audit and demo routes stay visible as bug tickets for triage.
- **A failing check feeds the next repair.** CI diagnostics and structured review findings go back to the Developer. The repair lands in the same PR, then the new commit goes through CI and an independent review.
- **Review evidence follows the commit.** The factory verifies the PR branch and SHA before review and publication. Findings attach to changed lines when GitHub accepts the location, with a general review comment as a fallback.
- **Interrupted work can resume.** Each Issue has a saved stage. Commit markers, PR lookup and review publication receipts help the factory resume after a restart without repeating operations already completed.
- **The tests reproduce failure cases.** The suite exercises duplicate Bugsink reports, changed PR commits, interrupted review publication, quota exhaustion and agent shutdown using local tests and mocks.

## Secure development harness

| Control | How this project covers it |
| --- | --- |
| **Least privilege** | Developer uses `workspace-write` and Reviewer uses `read-only`. Agents receive clean source copies without `.git`. The orchestrator owns Git and GitHub operations and leaves GitHub and API token variables out of the agent environment. The local sandbox still shares the macOS user identity, so files readable by that user may be accessible to Codex. |
| **Protected branch** | The orchestrator pushes only to the Issue's `ai/issue-N` branch, opens a PR against the configured base and checks the current commit. GitHub branch rules provide enforcement for every contributor. On `main`, require a PR and passing CI checks and keep bypass permissions restricted. |
| **Human gate and merge** | The current workflow posts a GitHub `COMMENT` review tied to the reviewed commit and hands off with `READY_FOR_HUMAN_REVIEW`. Under the updated scope, the planned merge agent assesses eligibility and the orchestrator merges only when the verdict and fixed checks pass. The final workflow then verifies the merged application locally. |
| **Pinned dependencies** | Petstore uses exact npm versions, a committed lockfile and `npm ci`. Maven uses a fixed Spring Boot parent and explicit versions for dependencies managed outside it. The orchestrator uses the Python standard library. GitHub Actions and container images still use tags. |
| **Secrets handling** | Local checks scan Issue input, source files, changed content and review reports for known secret patterns. Changes to protected paths such as `.env` and GitHub workflows block publication. The runner sends prompts over stdin and keeps raw prompts and agent output out of the audit log. A dedicated CI scanner that fails the build is in the TODO. |
| **Audit log** | Local `audit.jsonl` records UTC timestamps, actors, actions, outcomes and ticket or run IDs where applicable. Workflow events link the Issue, PR and commit. Agent end events include session, duration and token usage when available. Review reports and GitHub publication receipts are saved separately. |
| **Cost cap** | Each Issue gets 15 percentage points of ChatGPT quota and 30 minutes of agent time by default, shared across roles and retries. The factory checks quota during execution, reduces each agent timeout to the remaining time and blocks the Issue when a budget is exhausted. Usage is saved across restarts. Estimated USD per Issue is planned. |
| **Kill switch** | `python -m orchestrator.main stop` records a stop request and terminates the verified agent process group, escalating to a forced stop if needed. The factory checks for cancellation while waiting on commands, and the saved Issue stage stays available for restart. |

## Setup

Install Python 3.14, Git, GitHub CLI and Codex CLI. Authenticate GitHub CLI for the target repository and Codex through ChatGPT.

From this repository:

```bash
python3.14 -m venv .venv
source .venv/bin/activate
gh auth status
codex login status
```

Copy the example **only if you do not already have `.env`**:

```bash
cp .env.example .env
```

Edit it for your repository, branch and CI check names. The example targets `PetStorePro/pet-store-web-app` on `main`. Its required checks are `backend`, `frontend`, `dependency-review`, `backend-image` and `frontend-image`. CI skipping is disabled.

Create these labels in the target repository:

```text
ai-ready · ai-in-progress · ai-review · ai-blocked · READY_FOR_HUMAN_REVIEW
```

When Bugsink is enabled, also create the `bug` label. Every imported Bugsink issue gets `bug`; only known business API route families (`/api/alerts`, `/api/dashboard`, `/api/inventory`, `/api/products`, `/api/sales`) also get the configured factory label (`GITHUB_ISSUE_LABEL`, default `ai-ready`) and enter the factory queue. Auth, audit, admin, demo, unknown, and unsafe routes remain `bug`-only for human triage.

Start Bugsink with Petstore's `compose.bugsink.yaml` overlay and set `BUGSINK_URL` and `BUGSINK_PROJECT_ID` for the factory. Provide `BUGSINK_TOKEN` through the shell environment using a project token with issue read access. The factory validates the destination before sending the token and rejects redirects.

Load your trusted local configuration in each terminal you use:

```bash
set -a
source .env
set +a
```

This exports the settings so Python can read them. The factory does not load `.env` automatically. Keep credentials out of it.

## Run

Check the setup and see eligible Issues without running agents or changing GitHub:

```bash
python -m orchestrator.main preflight
python -m orchestrator.main once --dry-run
```

Preflight checks repository access, the base branch, labels and local Codex setup. Manage branch protection in GitHub.

Add `ai-ready` to a small, clear Issue, then start real work:

```bash
python -m orchestrator.main once
```

**This can create commits, push a feature branch, open a PR and publish reviews.** It prints short progress messages in English.

| Command after `python -m orchestrator.main` | Purpose |
| --- | --- |
| `watch` | Keep processing Issues, one at a time. |
| `status` | Show saved progress and results. |
| `stop` | Request shutdown and stop the managed agent. |
| `retry --issue 1` | Reactivate eligible blocked work; then run `once`. |
| `run --role developer --task "..." --workspace /path` | Run a separate local agent task; also supports `reviewer`. |

A command finishing normally does not mean the Issue succeeded. Check `status`: the expected final state is `READY_FOR_HUMAN_REVIEW`. A problem leaves it `BLOCKED`, with a reason.

Status returns `stop_requested`, `agent_running` and an `issues` list. Stopping leaves the Issue at its saved stage so it can resume. `agent_running` is `true` for a verified recorded agent, `false` when no agent record exists, and `null` when the record cannot be verified. These fields do not indicate whether the factory itself is running.

If GitHub shows a different PR commit after a push, the factory checks again after 5 seconds and once more after another 5 seconds. A mismatch that remains blocks the Issue. Closed PRs or changed branch names block immediately.

## Settings and saved data

[.env.example](.env.example) lists the settings: target repository, base branch, separate agent providers, required CI checks, timeouts and retry limits. Only the `codex` provider is implemented.

For a temporary demo, `ALLOW_MISSING_CI=true` skips CI only when there are no check runs and no workflow YAML files on the base branch. It does not ignore failed or pending checks. Reviews carry a **CI SKIPPED** warning. Restore `false` when CI is ready.

`FACTORY_RUNTIME` holds saved state, working copies, `audit.jsonl` and reports such as `runs/issue-1/pr-2/review-1.json`. Its default is `~/.software-factory/m1`.

Keep the same runtime to resume interrupted work and avoid duplicate operations. Do not delete state to force a restart. Back it up before upgrades.

## M2 agent budgets

The factory checks ChatGPT usage through Codex App Server using the existing ChatGPT login. `ISSUE_QUOTA_BUDGET_POINTS` defaults to 15 percentage points per Issue. An Issue that starts at 40% reaches its budget at 55% in the same window. The factory checks before each agent run, every 30 seconds during the run, and after a successful run. It keeps observed increases separately for each reported quota window across Developer runs, Reviewer runs, retries and restarts. On a detected window reset, it adds the reported usage in the new window to that window's existing total. `status` shows those totals in `agent_quota_windows`.

The Issue is blocked with `issue_quota_budget_exhausted` when any window reaches the limit, or with `chatgpt_quota_unavailable` when a required reading fails. Partial Developer changes remain in the local workspace at the point of interruption. The budget guard blocks publication of incomplete work. A retry of the implementation recreates the workspace. Usage reports can arrive late, so the recorded change can miss usage between readings and the factory can exceed the threshold before it stops.

The intended setup uses a dedicated ChatGPT subscription for the factory, with one active Issue at a time. On a shared subscription, unrelated activity can count toward the measured increase. We chose subscription usage because API key based model calls would introduce separate usage charges.

The factory already enforces a cumulative agent time budget per Issue. `ISSUE_AGENT_BUDGET_SECONDS` defaults to 1800 (30 minutes) and covers Developer, Reviewer and all attempts. CI wait time does not count. Each agent timeout is capped by the remaining budget. If no time remains for an agent, the Issue is blocked with `issue_agent_budget_exhausted`, and the factory can move to the next Issue.

`status` shows `agent_seconds_used` for each Issue. The factory reserves the allowed time before starting an agent and replaces that reservation with elapsed time when the run returns. If the factory crashes, the reservation remains charged. Restarting or retrying keeps the saved total. Retrying an Issue with an exhausted budget requires increasing its cap.

## Final milestone TODO

- [ ] **Configure the Codex model for each role.** Add separate Developer and Reviewer model settings. Pass the selected model to Codex and record the requested and reported models in the audit log.
- [ ] **Report estimated cost per Issue.** Record input, cached input and output tokens for every agent attempt. Apply the rate for that model and add the estimates across all attempts. Show the total in status and flag missing usage data.
- [ ] **Add required security checks to Petstore CI.** Run Gitleaks for secrets, CodeQL or Semgrep for Java and TypeScript, and Trivy for the built images. Require these checks on `main` and pin workflow actions to full commit SHAs.
- [ ] **Support larger changes within one Issue.** Have the Developer break larger changes into steps with acceptance criteria and tests. Save progress between attempts and keep all attempts under the same Issue budgets.
- [ ] **Run and test the candidate version of Petstore.** Start the PR version in a temporary Compose project with test data. For bug fixes, record that the same regression test fails on the base version and passes on the candidate. Clean up after the run.
- [ ] **Distinguish CI failures from infrastructure errors.** Send test failures to the Developer. Retry temporary failures such as package registry rate limits with a separate retry limit and record why the retry happened.
- [ ] **Add an independent AI merge assessment.** After CI and AI review pass, start a fresh agent with the Issue, PR diff and check results. Record its verdict and reasons for the exact commit. Send unclear or sensitive changes to human review. Keep checks for protected files and required CI in the orchestrator.
- [ ] **Enable automatic merge for eligible PRs.** Test the assessment in report mode first. Keep `main` protected by required checks and allow authorized maintainers to merge manually. When the assessment gives a green light and the fixed rules pass, have the orchestrator merge through GitHub with the reviewed PR SHA.
- [ ] **Run and verify the merged version locally.** After merge, have the orchestrator build and start Petstore with Docker Compose on the local machine. Run health and smoke tests, then record the running commit or image digest and the result on the Issue.
- [ ] **Expand Bugsink coverage and handle regressions.** Capture frontend errors and tag frontend and backend events with their release and environment. Update or reopen the linked GitHub Issue when an error returns in a release where it was fixed.
- [ ] **Make audit events easy to follow.** Link Bugsink reports, Issues, PRs, commits and deployments. Record the actor, outcome and reason for each decision, including CI retries, merge and approvals.
- [ ] **Add a local dashboard.** Show each Issue's current stage, blockers, CI, review, deployment and estimated cost. Read from existing state and audit files and link each result to its evidence.

## Tests and code

```bash
python -m unittest discover -v
```

Tests use fakes and mocks: no real model calls or GitHub writes.

`workflow.py` coordinates the steps; `agents/` runs providers; `git_manager.py` and `github_client.py` handle repositories; review, state, audit and security modules keep results and enforce local checks.
