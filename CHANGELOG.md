# Changelog

All notable changes are documented here, following
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions follow [SemVer](https://semver.org).

## [Unreleased]

### Upgrading

- Delete `<state root>/eval-cache/.<owner>__<repo>.failed-lockfile-sha256` to force an eval-cache retry.

- Existing contracts and cached measurements stay compatible, but older kernels reject a contract that declares `environment` or `study`: upgrade the kernel before adding either. Before rolling back past a release with `study` enabled, drain active or parked study runs first so an older kernel does not route a study wake to the climb benchmark path.

- The reusable review, summary and maintenance workflows now default to the codex backend. A caller that relied on the old `claude` default must now set `backend: claude`; otherwise its reviews post a could-not-run stub until an `openai_reviewer_key` secret is passed.
- The sweep no longer moves pre-0.2.0 record fields into the inbox. Before upgrading, check that no active (not ended) run record carries `last_comment_id`, `last_review_id`, `last_review_comment_id` or `panel_wake_text`; if one does, run non-dry sweeps on 0.6.0 until those keys are gone, or its pending panel text and GitHub comment positions are lost. Ended records need nothing. Records keep these keys no longer: the next save drops them.
- `OUTERLOOP_CONTAINER_RUNTIME=enroot` is understood only from this release. An older kernel ignores it and uses Apptainer, so before rolling back past it switch the setting back to Apptainer (or clear it) and point `OUTERLOOP_IMAGE` back at the `.sif` (or rerun `outerloop init`); otherwise the rolled-back kernel runs on a runtime that may be absent and hands the `.sqsh` to Apptainer.

### Added

- Generic `study` role for multi-task and full-budget scientific validation, ablations, gated model revisions, and report PRs without a `min_delta` improvement threshold. Contracts opt in via an optional `study:` block (`scope`, `budgets`, `report`, `context_feeds`, `trigger`). Study pull requests are always manual-merge, even when `merge: auto` is configured. Base-ref `context_feeds` (e.g. `reports/README.md`) are read via git objects (symlinks refused, size-capped) and injected into both `author` and `study` briefs. Adds `outerloop study` CLI, `study_spec` role manifest, and tick intake (`service_study`) respecting `max_active_studies`.

- `environment.container` selects a digest-pinned target image for evals and launches while sessions retain the deployment image.

- enroot as a second container runtime behind the `ContainerRuntime` seam, for the GPU-cloud Slurm clusters (CoreWeave, AWS, Azure, DGX Cloud) that pair enroot with pyxis and often have no Apptainer. Set `OUTERLOOP_CONTAINER_RUNTIME=enroot` and point `OUTERLOOP_IMAGE` at the `.sqsh` image, or let `outerloop init` propose it when enroot is installed and Apptainer is not. A jail gets the same walls as Apptainer's `--containall --cleanenv`: a cleared environment, no host home, a read-only image, a minimal `/dev`, private `/tmp`, and its own process and IPC namespaces on enroot 4.2+; a mount, hook or variable a site adds to its enroot configuration never reaches a jail. Where those namespaces cannot start, the jail is refused unless the operator opts in with `OUTERLOOP_ENROOT_SHARED_IPC=1` (a shared IPC namespace) or `OUTERLOOP_ENROOT_SHARED_PROCESSES=1` (a shared process view too); the loop names the accepted gap once at start. The build workflow now publishes `.sqsh` images for x86-64 and ARM64 next to the `.sif`, and an ARM64 `.sif`, all from the one recipe. See [running on enroot](docs/install.md#running-on-enroot).

### Changed

- Codex review sessions move to `gpt-6.1-terra`, the pinned review model (was `gpt-5.6-terra`).
- The reviewer, summarizer and maintenance digest default to Codex, on a model the kernel pins next to the Codex CLI version (`model` in the `[codex]` table of `harnesses.toml`). A caller that leaves `model` unset follows the pin, so moving it in a release moves every such caller. A `model` input still wins.
- `merge: auto` merges a blessed head even while its author is still at work. Before, the merge waited until the run had no jobs in flight and no unread messages, so an author that kept revising on each panel round's advisory findings held its own cleared pull request open for days. A human's comment still holds the merge until the author has read it. Merging ends the run and cancels its jobs, as before; further work comes back as a new pull request.
- Add an internal `ContainerRuntime` seam behind every container the kernel runs (each harness's sessions, the evaluator, dispatched jobs, and `init`'s probe), with no behavior change for Apptainer. Job scripts without an image no longer export the unused `APPTAINERENV_*` copies, which their `env -i` never passed on.
- Remove the unused `codex_author_config_error` alias; `author_config_error` is the validator.
- Remove the one-time legacy inbox migration (`runstate.migrate_inbox`), its call sites, the tick's `legacy follow-up records` count, and the record save that carried the old keys forward; a record that still carries pre-0.2.0 keys loads, with those fields ignored.
- The docs site builds on mkdocs-material 9.8.1 (was 9.6.14) and pins pymdown-extensions 13.0, which it pulled up from 10.21.3.
- Update the locked versions to pydantic 2.14.3, pytest 9.2.0, pytest-testmon 2.3.0, mypy 2.4.1 and Ruff 0.17.4, and the Ruff pre-commit hook to match.
- The Apptainer install hint points at 1.5.5 (was 1.5.3). Releases before 1.5.4 have a local privilege escalation in suid mode; an existing suid install needs upgrading separately.

### Fixed

- A lockfile the eval-cache warm could not install, such as one naming a package with no wheel, previously ran a full `uv sync` and logged the same failure every tick. The failure is now logged once and retried after a day or when the lockfile changes; the existing seed stays.
- The session brief's weekly line now reads "Attempts left this week after this one: N" and says that this count does not limit the attempt's own launches. It read "Runs remaining this week: 0" for an attempt started at the weekly cap, and agents took that as a ban on their own launches: they planned without running anything, and each such attempt still used a weekly slot, so later attempts saw 0 as well. The count and the weekly cap are unchanged.
- The eval-cache warm leaves out extras named in the target's `[tool.uv] conflicts`. With `--all-extras` alone, `uv sync` refused such a project on every tick, so its seed never warmed.
- A new climb without `--base-branch` now uses the repository's default branch instead of `main`. Previously it failed when `main` had no contract. Resumed climbs still use their recorded branch.
- A Codex login that timed out was killed without the processes it started, so they could keep running (inside its container, too). The login now runs in its own process group, as sessions do. A timeout or an interruption kills the whole group, and a timeout also deletes an `auth.json` the stalled login wrote.
- A session could use the workspace's Git config to run commands on the host. `diff.external` ran when the kernel built a pull request's diff, and diff and merge drivers, signing programs, config-defined hooks, remote transport commands and a submodule's fetch settings could also run commands. Git calls that can run them now disable them, with flags for diff and for remote transport, fetches no longer recurse into submodules, and kernel git never fetches a missing object lazily: a workspace whose config names a promisor remote is refused, and `GIT_NO_LAZY_FETCH` is set where git supports it.
- A Git filter driver whose name is not valid UTF-8 was never neutralized: `git config --get-regexp` skips such keys, so a session-written filter could run on the host during the code snapshot or a hand-off checkout. Filters are now listed with `--list` and matched in one place, byte-safe, which also stops a non-UTF-8 filter value from crashing the snapshot.
- `finding` refuses a finding that would make the verdict larger than the kernel reads (1 MB), so a judge can shorten it in the same session. Before, `conclude` wrote the verdict and the kernel rejected it.
- The PR body's Number check no longer lists the last seed of "seeds 3, 4, and 5", and it matches a reported gap or percentage only against the baseline and candidate of one `measure` event. Before, a gap between values from two different events could match.

## [0.6.0] - 2026-10-26

### Upgrading

No operator action is needed before upgrading; details in each entry.

What changes for runs in flight: runs started before the upgrade have no
trajectory until their next recorded event, and their earlier session events
count as author sessions. The first run to end creates the attestation key
`trajectory_attest.key`, owner-only, beside the operator settings file. On
macOS without an image, sessions, evaluations and panel lenses now run under
the Seatbelt profile, which allows outbound connections only to TCP port 443,
DNS and local ports.

Before rolling back: if you switched the author to a Claude subscription
token, switch back to an API key, since older kernels send the token as
`ANTHROPIC_API_KEY`. Older kernels ignore `trajectory.jsonl`, the attestation
key and `OUTERLOOP_AUTHOR_EFFORT`, and pending ledger records are unchanged.

### Changes

- `OUTERLOOP_AUTHOR_EFFORT` sets the author's effort level (`low`, `medium`, `high`, `xhigh` or `max`) on every backend: Claude Code's `--effort` (the pinned 2.1.285 has the flag), Codex's `model_reasoning_effort` as a kernel-owned `-c` setting, and Hermes's `agent.reasoning_effort`. For Hermes the setting is written to the seeded `config.yaml`, and the capture wrapper also hands it to the agent, because `run_agent.main` builds its agent without a reasoning config and would otherwise ignore it. Unset keeps each harness's default. Panel judges and the steward ignore it, so a cheaper author does not change how its work is reviewed. Start, the tick and each wake refuse an unknown level. The setting is read when each session starts and is not stored in run records.
- Run endings append one `attest` trajectory event: an HMAC-SHA256 over the run id and chain head with a deployment key created owner-only beside the operator settings file, and `outerloop trajectory --verify` reports `attested` or `attestation mismatch`. Older kernels ignore the event; no ledger or PR-body change.
- The PR body gains a report-only Number check that lists values in the author's report matching no `measure` event or Experiments result when rounded to the report's decimals; nothing is blocked and no trajectory event is added.
- Session end records each tool call from the retained Claude or Codex log as a `tool.call` trajectory event, once per call even when a session resumes. `outerloop trajectory` and a new Process section in the PR body show counts by tool. Older kernels ignore these events.
- `outerloop status` shows a run's priced session cost as a lower bound when some legs are unpriced (a wake killed mid-turn leaves no usage event), for example `session-cost>=$4.2000 (1 unpriced)`, instead of hiding the priced part behind `unknown`; the status row and JSON gain the priced-leg count (#516).
- The pre-PR panel accepts a composite change — a PR that carries several changes — when the report gives each component's isolated measurement and the combination's under the same protocol and the combination is what the kernel measured. A bundle without those isolated measurements stays blocked (#489).
- Claude sessions can use a subscription token from `claude setup-token` (`sk-ant-oat...`). The harness sends it as `CLAUDE_CODE_OAUTH_TOKEN`, not `ANTHROPIC_API_KEY`, and `init` accepts it. A panel judge on a token runs `claude --safe-mode`, because `--bare` cannot read OAuth tokens. Both modes ignore the checkout's CLAUDE.md, hooks, plugins and MCP servers. The pinned Claude Code release (2.1.285) has `--safe-mode`.
- A session now hears once when a live sibling states a new or changed hypothesis (#360). The note names the sibling, quotes its hypothesis, and points to `siblings` for its launches and score. It is sent only when `channels.siblings` is on. Upgrading: the note uses the existing `note` kind, so an older kernel shows it as ordinary inbox text.
- A skills-only plugin for Claude Code and Codex sets up Outerloop, writes and validates the contract, and operates runs from the agent (#562). Install it with `/plugin marketplace add outerloop-science/outerloop` or `codex plugin marketplace add outerloop-science/outerloop`. Its setup skill offers a Claude subscription token from `claude setup-token` as the author credential.
- `outerloop trajectory <run-id>` now ends with the run's refusal count and its author models, for release canary comparisons; the agent-text inventory includes operator notes (#487, part 3). Session events record `role` (`author` or `judge`). Upgrading: session events written before this kernel have no `role` and count as author sessions.
- On macOS without an image, sessions, evaluations and panel lenses run under a packaged Seatbelt profile (`sandbox-exec`, #292): they write only the workspace and a scratch directory, read only system and toolchain paths, and connect out only to TCP port 443, DNS and local ports. Linux and Apptainer runs are unchanged.
- Kernel events now append to a per-run `trajectory.jsonl` with sequence numbers and a SHA-256 chain. `outerloop trajectory <run-id> [--verify] [--json]` reads it without changing run state. Operational files and their formats are unchanged; older kernels ignore the new file. Upgrading: runs started before this kernel have no trajectory and read as "no trajectory" until their next recorded event. No backfill is attempted.
- `measure` trajectory events carry provenance: the ledger's ruler digest (the same value a pending submission computes), the container image digest when an image is configured, and refs to the evaluation result files the kernel read. Self-reported measures record the ruler alone. Pending ledger records now ignore fields this kernel does not know, so a later release can add one without breaking this release's ledger read. Upgrading: no action needed; older kernels ignore the trajectory, and pending records are unchanged.
- Add a printable agent-text inventory and protocol wording lint, with clearer refusal recovery guidance (#487, parts 1–2).
- `BENCHMARKS.md` shows `—` instead of "provenance unknown" in the main-commit column of a baseline row that nothing has improved on yet, as on a freshly seeded repository.
- The README and the getting-started guide link to the quickstart repository. It runs two CPU benchmarks with the local forge and local compute, and needs no GitHub account or cluster (#563). The docs and the startup warning no longer say an uncontained session runs in a sandbox: on Linux without an image, it gets a scrubbed environment and its own home, but can read any file the account can.
- The advisory review covers exactly the head its triggering event named (`REVIEW_HEAD_SHA`, #462). If the PR has moved off that head, nothing is reviewed or posted. Otherwise the diff is read between fixed commits, every envelope records the reviewed `head_sha`, and the review is attached to that commit. When GitHub refuses its inline comments, the fallback is a body-only review on the same commit, never an unpinned comment (#569). The summarizer skips clean when its lenses read different heads. For a fork PR (`REVIEW_CHECKOUT_BASE=1`) the brief says the tree is the base branch and the change is only in the diff. Upgrading: envelopes without `head_sha` (from an older reviewer ref) still post; callers that do not pass REVIEW_HEAD_SHA behave as before.
- When check runs cannot be read on a token deployment, the warning now says the token cannot read them (fine-grained tokens have no checks permission) instead of asking for an App permission.

## [0.5.0] - 2026-10-23

### Upgrading

No operator action is needed before upgrading; details in each entry.

What changes for runs in flight: kernel comments, issues and pull requests
start carrying `<!-- outerloop:kernel -->`; the first tick republishes
`climb/status.json` in the new shape; a resumed Claude session captured
before the upgrade still overstates its cost.

Before rolling back: remove `slots` keys from `limits.toml`, and let local
jobs on GPU UUID ids (`GPU-...`) finish.

### Changes

- Docs for personal-token mode: the install guide's personal-mode section (setup, how kernel posts are told apart, what GitHub no longer enforces, token reach, switching modes), the safety defaults in `operate.md`, `OUTERLOOP_IDENTITY` in the environment reference, `init --personal` in the CLI reference, and `personal: true` in the reviewer setup.
- Personal-token mode is selectable: `outerloop init --personal` takes the token `gh auth token` prints and writes it 0600 to the default PAT file (or uses a token file given with `--pat-file`), records its login as `OUTERLOOP_BOT_LOGIN`, and writes `OUTERLOOP_IDENTITY=personal`; `start` and the deploy step carry the setting into every tick. The kernel then posts as the person, so its own posts are told apart by the `outerloop:` marker rather than by login. The setup prints the trade-offs: no notifications for the kernel's activity, the `gh` token's repository-wide reach, and the reviewer workflow's `personal: true`. Upgrading: switching a personal deployment back to the App means releasing or closing claimed issues first — their claim comments were posted as the person, and the App's login check no longer counts them.
- One rule, `forge.is_kernel_post`, now decides whether a comment, issue or pull request is the kernel's, wherever the kernel asks. In personal mode (`OUTERLOOP_IDENTITY=personal`) the login is the person's, so a post is the kernel's only when its body also carries an `outerloop:` marker. Alias logins keep the login check alone. Kernel comments, issues and pull requests now carry `<!-- outerloop:kernel -->` unless they already carry a marker. When the kernel arms auto-merge it records the PR in the run's stage (`auto_merge_armed`) and clears the record once it disarms or sees auto-merge off; under the auto dial it withdraws only an arm that record claims, so a human's later arm is left alone. Upgrading: kernel posts now carry a marker, which an older kernel ignores. A stage without an `auto_merge_armed` record (every run armed before the upgrade) keeps the old `enabled_by.login` rule outside personal mode, so a PR the kernel armed before the upgrade is still withdrawn under the auto dial; rolling back ignores the field.
- The `siblings` view now shows each sibling's research instead of its last chat line: the run's stated hypothesis, its three most recent launches with `--why`, state and result line, the candidate score from the kernel's own gate measurement (never the agent's claim), and its PR, plus the target's five most recent endings with outcome and report title. `climb/status.json` gains `best_result` and `launches` per live run and a top-level `ended` list. Upgrading: no action needed; a snapshot written before this change reads as before (no launches, score or endings) and the first tick republishes it once in the new shape; rolling back is safe because an older reader ignores the added fields.
- Session records and the session index now carry the Claude Code version that ran, read from the binary's resolved path (the native installer's `versions/<x.y.z>` and the kernel's managed `harnesses/claude/<x.y.z>/` installs; the pin is not used, since an operator can point the kernel at any binary), so a resumed Claude session prices its cumulative resume totals once at the newest leg when it ran on Claude Code 2.1.277 or later. Codex is unchanged, and a Claude entry without a usable version keeps summing its legs (#515). Upgrading: no action needed; index entries written before this change carry no version, so a resumed Claude session captured before the upgrade still overstates its cost until those entries age out.
- `outerloop init` warns when the Claude or Codex CLI it finds is older than the pinned version and names `outerloop harness upgrade`, and says when the pre-PR panel stays off for lack of an image. The install guide covers seeding a private repository into the local forge.
- `outerloop pr merge` on the local forge authors the merge commit with the operator's git identity from system and global config (a repo-local identity in the directory it runs from is ignored); automatic merges keep the kernel's. Candidate snapshot commits are named `candidate snapshot: <run id>` instead of `dispatch snapshot`.
- Add an internal `Forge` seam behind the kernel's code-host operations, with `github` (the default) and `local` backends selected by `OUTERLOOP_FORGE`. The local forge keeps the target in a bare repository under `<OUTERLOOP_ROOT>/forge`, with clone, branch and file reads and compare-and-swap writes; pull requests, comment threads and the kernel's issues live on `refs/outerloop/records`, with merge-commit transactions and recovery of merges made outside the kernel. `outerloop init --forge local` bootstraps the repository, entry points need no GitHub credential or bot login, user-visible inbox and self-merge text takes the forge's name, and `outerloop pr` lists, shows, comments on, merges and closes its pull requests.
- Local compute's GPU pool follows the loop's own `CUDA_VISIBLE_DEVICES`: when it is set at startup, those ids are the pool (jobs still get a subset), so two deployments on one host can be given disjoint GPUs. `OUTERLOOP_LOCAL_GPUS` caps the list, keeping the first ids; empty or `-1` means no GPUs. Jobs never see GPUs outside the loop's view: a job without an allocation inherits the loop's `CUDA_VISIBLE_DEVICES`. Fix: on local compute, the evaluated command now sees its job's GPU mask; the eval script's scrubbed environment (`env -i`, or apptainer `--cleanenv`) used to drop it, so evaluated code saw every GPU on the host. Slurm jobs are unchanged.
- Upgrading: an existing pool file (`gpus.json`) reads correctly, since holder keys stay the GPU index strings. Before rolling back to an older kernel, let jobs on non-integer ids (`GPU-...` UUIDs) finish: the older kernel cannot sort those holder keys.
- `limits.toml` accepts a per-target `slots` list (`[targets."owner/repo"]`, `slots = ["agent-04"]`): self-initiated runs take the first free listed agent identity, in order, instead of the lowest free `agent-01..agent-<width>`, so an operator can keep a slot's research line and author binding. Slots never add capacity (the attempt width still caps concurrency), running runs in unlisted slots are untouched, and `outerloop limits` shows the list. Without `slots`, behaviour is unchanged.
- Upgrading: existing `limits.toml` files need no change. Remove any `slots` key before rolling back to an older kernel, which treats it as unknown and fails the file closed.
- Refresh the toolchain within the existing bounds: pydantic 2.14.1, pydantic-core 2.50.1, ruff 0.17.1 and pre-commit 4.7.0; the ruff-pre-commit hook matches the locked Ruff. No source formatting or lint changes were needed.

## [0.4.0] - 2026-10-20

### Upgrading

Operator actions before upgrading (everything else needs no action; details
in each entry):

- Rename `autoresearch:*` labels on target repos to `outerloop:*` and update
  workflow `if:` conditions that match them; old labels and comment markers
  are no longer recognized.
- Change an open research-log issue's `<!-- autoresearch:research-log -->`
  marker to `<!-- outerloop:research-log -->`, and finish, close, or re-mark
  issues and PRs that carry other `autoresearch:` markers; otherwise the
  kernel may re-post a review, re-pick a claimed issue, or open a duplicate.
- Rename the contract key `climb_job_minutes` to `attempt_job_minutes`, and
  finish or rebind runs parked on a commit whose contract still uses it.
- Finish or rebind parked runs whose benchmark was renamed or removed.
- Run `outerloop harness upgrade codex` (deploys that run harness upgrades do
  this automatically).
- The one-idea rule is no longer enforced; a repository that wants it writes
  it into its guidance files.

What changes for runs in flight: a parked run may get one tool-update note at
its first wake; a measurement between infrastructure retries may get one extra
retry; codex costs captured before the upgrade still overstate resumed
sessions.

Before rolling back: remove `regression` blocks from contracts, drain parked
runs, and do not roll back while self-reported claims exist.

### Documentation

- The docs site is now a manual: getting started, task guides, concept pages
  with figures, and reference pages for contract fields, the operator CLI,
  agent syscalls, inbox messages and environment variables.
- Tests, comments and design notes use generic cluster, partition and
  hardware names (`gpu-large`, `cpu-short`, "cluster A") instead of site-specific ones.
  The docs site drops its footer line.

### Changed

- Harness upgrades kill an install only after `OUTERLOOP_HARNESS_TIMEOUT_SECONDS`
  without installer output, with a one-hour overall backstop, so a slow venv
  build completes instead of dying every tick. The installers now print while
  they download and unpack (uv runs verbosely, curl shows progress bars, git
  clone reports progress), so a healthy install never looks stalled. A busy
  upgrade lock now says another upgrade is running rather than `[Errno 11]`.
  Upgrading: the variable keeps its name and default but now means time since
  the last output, so an install that keeps printing may run for up to an hour.

- The author verb `end` is renamed `stop` (`stop --report FILE`,
  `stop --withdraw REASON`), with no alias: agents read `end` as "end this
  turn" and called it when they meant to wait for results, so the refusals
  it hit now each name the next step (`sleep`, `cancel`, `stop`). Upgrading:
  a staged request an older kernel's CLI wrote with `"type": "end"` is
  still honoured; the verb is now `stop`.

- The git safety checks now run once at each hand-off between a session and
  kernel code (session start and return, wake start, panel read) instead
  of on every kernel git call. Kernel git calls after a hand-off reuse its
  filter-driver listing; launching untrusted code on the workspace drops
  it. A workspace no hand-off covers keeps the per-call check (#512).

- The advisory-review examples and install guide track the `v0` release tag
  (`@v0` with `reviewer_ref: v0`) instead of `main` or an exact release. `v0`
  moves only when a final release is cut (a new `RELEASING.md` step), so
  callers follow releases without hand bumps and never run the moving branch
  with their reviewer key (#494).

- Research taste moved out of the kernel and into a configurable GUIDANCE
  layer. Kernel agent-facing text (the author brief, the panel claim, the
  verifier rubric) now carries only mechanics; a new top-level contract key
  `guidance` selects the pack: `default` (the moved texts minus the
  one-idea rule), `none`, or a repo-relative directory holding `author.md`
  and `panel.md` (recommended location `.github/outerloop/guidance/`).
  Guidance is read via git objects from the same ref as the contract
  (never the working tree; a symlink blob is refused), capped at 8,000
  characters per file, carried last in the author brief and in the panel
  judges' prompt — outside the fence that holds the claim as untrusted
  data — and labelled advisory; it may never point into `.outerloop/`.
  The panel now blocks only on validity — harness
  exploitation, ruler/seed fishing, data leakage, a confirmed claim-vs-evidence
  contradiction, and scope and measurement facts; aggregation and landscape
  live only in the pack (so `none` leaves validity criteria only), and the
  taste halves of the overfitting/unsupported-claim/measurement-gap rubric
  are advisory-only. Upgrading: the one-idea rule is no longer enforced
  anywhere — a repository that wants it writes it into its guidance files
  (the panel will not block on it); the default hypothesis, done criteria,
  PR body and brief wording changed accordingly, and stored briefs from
  earlier versions still load unchanged.
- A second pass moved the remaining research advice out of the kernel brief
  into the default guidance pack (when to check the sibling view, budgeting
  experiments against the final eval, running the repo's checks before a
  submit) and deleted the divergence-debt aside from the research-line
  section; under `guidance: none` the brief now states mechanics only.
### Added

- Operator `outerloop message <run-id> (<text> | --file <path>)` to append one
  note to a run's inbox, delivered at the run's next wake — no PR needed.
  Reuses the existing `note`/`kernel` message shape, so older kernels read it
  without a compatibility change. Upgrading: no action needed; it appends an
  ordinary note from the kernel; a parked run that is not waiting on jobs wakes
  at the next tick to read it, and one waiting on jobs reads it when they end.
- `OUTERLOOP_UNCONTAINED=1` runs a cluster deployment without a container
  runtime: sessions and evaluations run as Slurm jobs the way local mode runs
  them without an image, the image is ignored, and the panel stays opt-in
  (`OUTERLOOP_PANEL_UNCONTAINED=1`, now also carried by the chain's deploy
  step). Without it, a cluster deployment with no image still services nothing,
  and its log now names the setting. `outerloop start` now checks the fleet
  default author with the tick's own author check, as it already did for
  overrides, reading settings with the precedence the launched tick applies,
  so a default the tick would refuse (a Codex or Hermes author without an
  image, a Codex author without a Codex model) fails at start instead of
  idling every tick.
- Multi-node benchmarks: a benchmark's `nodes` (default 1, up to 64) spreads
  every dispatched job over that many nodes, with `gpus` per node. The eval
  job `srun`s one task per node; each runs the command in its own checkout
  with `NNODES`, `NODE_RANK`, `MASTER_ADDR`, `MASTER_PORT` and torchrun's
  `PET_*` defaults set, node 0's output is the measurement, and a failing node
  stops the rest. A requeued job clears the earlier attempt's per-node results
  before it starts, and those rendezvous names (and any `PET_*`) are refused as
  a `seed_env`. GPU-hour charges, budget checks, sweep pacing and the
  operator's GPU ceiling count `nodes x gpus`. Uncontained Slurm deployments
  only: a contained or local deployment refuses to launch attempts on such a
  contract. Upgrading: one-node benchmarks keep their measurement signatures,
  eval slots and cached baselines unchanged; cached baselines now record
  their node count, and entries without one read as one node. A contract
  that sets `nodes` fails to load on older kernels (unknown keys are
  refused), so upgrade every fleet that services a target before adding it.
- `OUTERLOOP_OPERATOR_HARNESSES` lists harness CLIs the operator supplies, such
  as a site-managed `claude` that authenticates by itself: `outerloop harness
  upgrade` (and the deployment's automatic `--used` run) never replaces them or
  rewrites their recorded paths, and `outerloop harness status` reports
  `OPERATOR` instead of drift. Unknown names are refused. The chain's deploy
  step re-reads it from `.env` every tick.

### Documentation

- Document `OUTERLOOP_CODEX_WEB_SEARCH` and the steward and panel judge key
  files (`OUTERLOOP_STEWARD_KEY_FILE`, `OUTERLOOP_PANEL_KEY_FILE`,
  `OUTERLOOP_PANEL_CODEX_KEY_FILE`, `OUTERLOOP_PANEL_HERMES_KEY_FILE`) in the
  install guide, and mark the verification-loop and dispatcher design notes
  as built (#337).
- `docs/design/compute-cloud.md` (#348): Slurm on a cloud as the 0.4
  deployment, with operator guidance and the kernel gaps it exposed; clouds
  without Slurm (git in, artifact out; a meta-provider; the run-artifact
  store) as the long-term direction.
- The pages in `docs/` build into a MkDocs Material site (`mkdocs.yml`,
  `scripts/docs/build.sh`), with the README and project pages as site pages
  and `noindex` staging until the public launch (#523).

### Changed

- Refreshed locked dependencies to current releases admitted by the existing
  bounds: cryptography 50.0.1→50.0.2, pydantic 2.13.5→2.14.0 (pydantic-core
  2.46.5→2.50.0), mypy 2.3.1→2.4.0, ruff 0.16.6→0.17.0, and transitives;
  workflows pin `astral-sh/setup-uv@v10.2.0` (#337).
- The review and verify posting CLIs now share one gate for the untrusted
  emitted envelope, so a security fix to the decode/identity/kind checks lands
  in both (#337). Upgrading: no action needed; envelopes already emitted keep
  their shape and are read the same way, so a round started before the upgrade
  posts normally.
- The `.git` guard's object read no longer derives filter-driver overrides
  (`cat-file -e` never converts working-tree files), dropping one
  `git config --get-regexp` subprocess from every guarded kernel git call
  with no change to what is refused or neutralized (#512).
- A review round refused because the pinned harness is too old for the model,
  or because the runner's harness install is missing or stale, now says which
  and how to fix it instead of calling it an API outage (#475). Upgrading: no
  action needed; the next skipped round names the cause, and skip comments
  already posted keep their text.

### Fixed

- A wake that upgrades the author's syscall tool now queues the "tool was
  updated" note once per tool version, keyed by the installed tool's content
  digest. The kernel records that digest in the run record when it installs or
  refreshes the tool (a fresh climb records it without a note), so a wake under
  the same kernel has nothing to announce. A wake whose recorded digest differs
  appends the note before saving the new digest: an interruption between the
  two re-sends at most once, and the inbox's key dedup prevents a duplicate.
  Upgrading: an old `tool:` inbox key written by an earlier kernel no longer
  suppresses the new note, so a parked run may see one update note at its first
  wake after upgrading.
- Reserve infrastructure retries before submission so a crash before recording
  the job id cannot exceed the two-retry cap; undo the reservation only on a
  capacity rejection before submission. Upgrading: a measure that was between
  infrastructure retries when the kernel was upgraded may get one extra retry,
  once, because older journals counted failures rather than reserved retries.
- A dispatched baseline or cleanly completed eval that ends with no result is
  now an infrastructure failure: two uncharged retries, then a park naming the
  `infra-retries.json` an operator deletes to resume (#474). Upgrading: a
  missing journal or `stage.wait_note` reads as zero retries / no note.
- A codex run that slept and resumed was priced once per leg: `exec resume`
  reports the thread's cumulative token usage as each leg's usage, so
  `outerloop status` overstated a resumed session's cost by roughly the
  number of legs (#479). Session totals now price a codex thread once, at
  its newest leg. Claude Code sessions keep summing each leg's reported
  cost: cumulative resume totals arrived only in Claude Code 2.1.277, and
  the CLI version that ran a session is not recorded — an author override
  can pin an older CLI whose legs are per invocation — so summing, which
  can overstate a resumed session on a current CLI, never undercounts one
  on an older CLI.
  Upgrading: index entries written before this change carry no session id
  and keep contributing their recorded cost, so resumed codex sessions
  captured before the upgrade still overstate; totals are accurate for
  sessions captured after upgrading.
- A label-triggered review round no longer restarts the round counter at 1
  after a summarizer (panel) round: both paths post as the same underlying
  reviewer, so the count continues (#373). Upgrading: no action needed; round
  stamps already posted are still counted, and the next round continues the
  reviewer's count instead of restarting at 1.
- A manual climb now refuses a relative codex/hermes panel key path, like the
  service preflight always did (#498).
- A session that ends in error while an out-of-memory kill happens in the job
  ended its run with only the session's symptom; the ending now notes when an
  out-of-memory kill was observed in the job during the session (#483).
  Upgrading: no action needed; endings already recorded keep their text, and
  only a session that ends after the upgrade carries the note.
- A model-API rate limit (HTTP 429) is now recognized as an outage in every
  backend's wording, and always takes the latch's short 5-minute cooldown,
  so throttled runs park briefly instead of ending aborted (#481). Upgrading:
  no action needed; a latch stamped before the upgrade keeps the cooldown it
  recorded (up to 45 minutes), and a throttle stamped after it takes 5 minutes.
- An author session that stops without staging anything (an empty reply after
  long reasoning, or a line of narration with no command) no longer ends its
  run as "ended without a submit". The kernel resumes the session with a note
  that nothing ran and the run is still open, up to three times per leg. A stop
  after a kernel note, a gate verdict, or with a PR open is still taken as the
  agent's answer, and `stop` (formerly `end`) still ends the run. Upgrading: no action needed; a
  run already ended as "ended without a submit" stays ended, and the resume
  applies to a leg that stops after the upgrade.
- A Codex session that recovers from a transient error no longer ends its run
  as aborted. Codex reports a dropped or timed-out model stream as an `error`
  event ("Reconnecting... 1/5") and carries on; the kernel now counts an error
  as fatal only when no completed turn follows it, the turn fails, or Codex
  exits non-zero (#491).
- Codex installed from npm (the review workflow's install) runs through a
  script launcher whose vendored binary carries its own code-mode host; the
  session no longer refuses it for lacking a host beside the launcher. A
  contained session refuses a launcher up front (the image has no Node.js).
- `examples/review.yml` referenced a nonexistent `@v1` tag; it now pins the
  current release (`v0.3.0`, with a matching `reviewer_ref`) (#475).
- Native Codex sessions failed on the first turn because Codex 0.160's code-mode
  host was not installed. The installer now installs and verifies it, and a
  session refuses to start without it.
  Upgrading: run `outerloop harness upgrade codex`; deploys that run harness
  upgrades do this automatically. Existing single-binary installs are detected
  as drift and replaced with a verified pair.
- Uncontained sweep tasks now receive `SWEEP_INDEX`: the bare evaluation
  branch runs the command under `env -i` and dropped it, so every task of a
  sweep without an image ran the default configuration.

### Changed

- A run whose benchmark is no longer in its contract (renamed or removed)
  stops with one clear message naming the benchmarks the contract has,
  instead of continuing on default settings (no GPU budget, default eval
  walltime, research lines off). A contract that fails to load still leaves
  parked runs parked until it is fixed. Upgrading: finish or rebind a parked
  run before upgrading if its benchmark was renamed or removed; on its next
  wake it ends aborted with a message naming the benchmarks the contract has.

### Removed

- Upgrading: labels and comment markers are recognized only under the
  `outerloop:` prefix; the retired markers are `followup`, `body-edit`,
  `claimed`, `claim-released`, `withdraw`, `unmeasured-merge`,
  `advisory-review`, `verification-review`, `maintenance-digest`,
  `round-skipped`, `contract-alarm`, `outage-release` and `research-log`, and
  the retired labels are `review`, `steward`,
  `no-review` and `task`. Rename any `autoresearch:*` labels on target repos
  (`gh label edit autoresearch:review --name outerloop:review`), update
  workflow `if:` conditions that match the old label, and change an open
  research-log issue's `<!-- autoresearch:research-log -->` marker to
  `<!-- outerloop:research-log -->`, or the kernel opens a new one; on old
  comments and issue or PR bodies it no longer sees the retired markers, so it
  may re-post a review or addendum, re-pick an already claimed issue, or open
  a duplicate digest issue — finish or close them before upgrading, or edit
  the marker to `outerloop:` where the kernel must still recognize it.
- Upgrading: the contract budget key `climb_job_minutes` is no longer read,
  and a contract that still uses it fails validation, so rename it to
  `attempt_job_minutes` before upgrading. A wake reads both the current base
  branch's contract and the contract at the commit the run was parked on, so
  finish or rebind a run whose parked commit still uses the old key: it fails
  on wake and stays stuck even after the branch is renamed.

### Added

- Add optional per-benchmark `regression` allowances with a free tolerance,
  exclusive hard cap, and optional measured climbed-gain requirement, in
  relative or absolute units. Suite rows and reports identify the applied rule.
  Upgrading: no action for existing contracts; their gate behavior and measurement
  signatures are unchanged. Legacy suite rows without `rule` default to
  `legacy-floor`; the new row field is additive. Contracts using the new block
  require this kernel version and must remove it before rolling back.

### Changed

- Codex sessions never get Codex's built-in sub-agent tools; multi-agent work
  goes through the kernel's channels. `OUTERLOOP_CODEX_WEB_SEARCH` controls
  Codex's built-in web search: `auto` (default) leaves it to Codex on native
  provider sessions and turns it off on endpoint sessions, where it cannot run;
  `off` turns it off everywhere. This fixes Codex sessions on chat-only
  endpoints, which failed with "unsupported bridge request" after the 0.160 pin.
  Upgrading: no action.
- `OUTERLOOP_TOKEN_PRICES` in the deployment `.env` now reaches ticks and the
  jobs they submit, so session cost is priced from the operator table instead of
  staying unknown. Upgrading: no action.
- GPU job sizing is an operator setting: `OUTERLOOP_EVAL_CPUS_PER_GPU` and
  `OUTERLOOP_EVAL_MEM_GB_PER_GPU` (defaults 8 and 64) set the per-GPU core and
  memory floor for GPU evals and author launches, for nodes with fewer cores or
  less memory per GPU. Upgrading: no action; unset keeps the defaults.
- Apply the current contract's channel settings before wake message delivery or
  workspace fetches; a run keeps the verification mode it started with, so a
  contract change applies to runs that start after it. Allow measured results to
  replace an earlier self-reported leader without inheriting its claimed baseline.

- Bump the pinned Codex CLI from 0.130.0 to 0.160.0 and update its Linux
  archive digest. All contained Codex roles bind a kernel-owned, read-only
  managed-hooks-only policy; uncontained sessions disable lifecycle hooks and
  plugins (including built-in cleanup hooks) because this CLI has no per-session
  requirements-file override. Rebuild user config before every launch/resume to
  discard persisted hook trust, while
  retaining session history. Reject the hook-trust bypass flag.
  Upgrading: no manual action or run-record migration is needed; existing
  session homes are sanitized automatically on their next launch. The policy
  ships with the kernel and needs no image rebuild or system configuration.
- Record the Codex 0.160.0 project-config finding in `SECURITY.md`: writable
  sessions auto-trust project config, so repository model settings can apply;
  project provider settings are filtered. The external containment boundary
  remains necessary and is unchanged.
- Retain private per-invocation session evidence: delivered prompt, bounded native
  log, timestamps, identifiers, usage, and SHA-256 hashes beside existing captures.
  Record missing logs and truncation without failing the author. Capture Codex and
  Hermes tokens and price them with `OUTERLOOP_TOKEN_PRICES`; unpriced cost is
  unknown, while explicit zero prices remain zero. Status exposes known spend
  and unpriced session counts. Bound native discovery by depth, entries, and
  elapsed time; withhold unresolved secret prefixes at truncation boundaries.
  Incomplete Codex turn usage remains unpriced, and final-message reads refuse
  symlinks at every path component and apply a byte cap. Redact provisioned
  credential file contents before retention, leave failed Codex invocations
  unpriced, and hash Hermes's delivered resume prompt. Cost totals persist in a
  kernel-written, atomically replaced index outside the workspace and session
  HOME. Separate readers and restarted kernels retain totals; any uncontained
  invocation marks them unverified, also shown in status.
  Upgrading: legacy sidecars are not imported into cost totals; pre-index history
  has unknown coverage.
  Upgrading: new session sidecars and stage usage fields are additive; older
  records without them remain readable, with unknown evidence coverage and no
  fabricated token backfill. Numeric legacy costs retain their meaning. New
  unknown costs use JSON null; older kernels that coerce parked costs with
  `float()` cannot resume those records without an update. Drain parked runs
  before rolling back to such a kernel.
- Add benchmark `verification: self_report` for explicitly labelled author claims,
  with required candidate and baseline values at submit, scope enforcement and
  improvement floors, without evaluation or panel work. Self-reported PRs never
  arm automatic merging. Add contract channel switches for sibling views,
  inter-agent messages, shared reports and other agents' line branches. Defaults
  retain gated verification and all sharing. Document the existing explicit
  backend/model panel setting for fixed judges.
- Upgrading: run records, briefs, board rows and submission/leader ledger rows
  gain optional policy or provenance fields. Missing fields retain gate mode,
  enabled channels and measured provenance. Default records and rendered text
  retain their previous bytes; measured ledger rows omit provenance and remain
  readable by older strict readers. Default startup adds no fetch. No backfill
  is needed; legacy and HEAD-output fixtures cover compatibility.
  Start fresh runs for channel isolation because earlier context and Git objects
  cannot be removed reliably. Keep the updated kernel while self-reported claims
  exist: older strict ledger readers cannot read explicit self-reported
  provenance, and older kernels cannot enforce the new contract settings.


## [0.3.0] - 2026-10-05

### Upgrading

Operator actions (everything else needs no action; details in each entry):

- Claude Code is pinned at 2.1.285: run `outerloop harness upgrade claude`
  (deploys that run harness upgrades do this on their own).
- Before selecting a chat-only Codex endpoint profile, install the bridge:
  `outerloop harness upgrade --used`.
- Existing Hermes source-only installs: run `bash scripts/install_hermes.sh
  "$REVIEW_HERMES_REPO"` (or full `outerloop init`) before Hermes sessions launch.
- Harness version overrides now need matching SHA-256 settings.
- Evals and baselines recorded by the previous kernel are measured again once
  under the new cache key, with no extra charge.
- Parked authors keep the instructions they started with; judges use the new
  rubric at once.
- Runs parked by the previous kernel resume after the upgrade.
- Before rolling back: consume pending rebind requests, finish capacity-parked
  runs, runs with extended session limits, overridden and endpoint-routed runs,
  and chat-only Codex sessions, and stop additional instances.

- A PR tests one idea. It may include the few changes that idea needs, and the
  report states the effect of each change. Authors test several values in one
  array launch and report the results around the chosen value; the panel may
  block a single-value tuning change without them (new `landscape` finding
  category). Upgrading: no action. Judges use the new rubric at once. An author
  parked across the upgrade keeps the instructions it started with. Older readers
  treat `landscape` as `other`. (This was listed under 0.2.1 by mistake; it
  shipped after that tag.)

- Include GPU count and resolved GPU type in dispatched eval and baseline cache identity, including budget discounts. Legacy eval slots and baseline entries are cache misses. Upgrading: no action. An eval or baseline recorded by the previous kernel, in flight or finished, is measured again once under the new cache key, with no extra budget charge; pausing or draining before the upgrade does not avoid it.

- Park launch capacity refusals in capacity wait when an immediate resume is
  unavailable or already refused, instead of ending the run. The next wake
  delivers the refusal and a retry note, resuming the same session when supported
  or starting a fresh session with the run context otherwise. Meters are
  preserved and capacity waits do not exhaust stuck retries.
  Upgrading: no action; existing records need no migration. A run parked by the
  previous kernel in author-sleep with no session and no pending job starts a
  fresh author leg on its next wake instead of ending as a session error.
  Finish capacity-parked runs before rolling back; older kernels cannot resume
  them.

- Add operator `outerloop rebind <run-id> [--root <root>] [--note <text>]` to
  explicitly move an existing run to its slot's current author at the next leg,
  including runs waiting on retired endpoints. Reports and board details show
  ordered authors; evaluation and launch provenance retain the producing author.
  Pending requests can be cancelled; three failed applications stop retries,
  with the count and last error visible in status. A new request replaces a failed one.
- Upgrading: optional run fields `author_history`, `author_rebind_id` and
  `stage.candidate_author` / `stage.candidate_authors`, plus `rebind.json` requests
  and evaluation provenance, require no migration. Legacy author history is populated lazily. Consume
  pending requests before rolling back to a kernel without rebind support.

- Add `outerloop end <run-id> [--root <root>] [--note <text>]` to request an
  operator ending at the next tick, including runs waiting for an unavailable
  endpoint. The tick uses the existing ending cleanup and refuses later publish.
- Upgrading: existing run records need no backfill; an absent `end-request.json`
  means no request. Older kernels ignore requests and do not recognize the new
  `operator` ending when writing records; keep the updated kernel for these runs.

- Author overrides accept operator-only `session_minutes` (10–240) and
  `session_max_turns` (10–300). Limits bind with the author selection and survive
  settings changes across wakes and review replies. Contracts can still lower
  budgets; job walltime follows session duration and the operator job cap.
  Judge budgets are unchanged.
- Upgrading: the new override fields are optional; existing settings and legacy
  run records need no migration. Finish runs using extended limits before
  rolling back to a version without bound author limits.

- Bad author overrides hold only affected fresh claims during ticks, with one log
  per entry per tick; malformed settings hold named targets, or all fresh claims
  when unreadable. Other tick services and bound runs continue; `outerloop start`
  and `outerloop init` remain strict. No persisted state changes.

- Add read-only `outerloop status` (text/`--json`) for local runs and endpoint
  outages. Endpoint waits stay out of the published board/status strip and never
  trigger research-log commits; log one shared outage start and recovery with
  duration and run IDs.
  Validate optional served model and expiry in bounded endpoint address records.
- Upgrading: no action needed; the first endpoint deferral adds
  `stage.endpoint_wait` and an `endpoint-waits/<profile>.json` log latch. Missing
  keys/journals are tolerated; ended runs and in-flight PRs are unchanged.
  Rollback to the preceding kernel safely ignores the additive state.

- Startup validation of `OUTERLOOP_AUTHOR_OVERRIDES` (`outerloop start`) uses the
  image sessions actually run with, the default image when `OUTERLOOP_IMAGE` is unset. Before, a
  codex override on a deployment without `OUTERLOOP_IMAGE` failed validation and stopped the tick.

- `OUTERLOOP_AUTHOR_OVERRIDES` accepts a list of entries per target, so different
  slots of one target can use different authors (each listed entry names its slots;
  a slot may appear only once). The single-object form is unchanged.

- Reject Codex authors and judges on chat-only endpoints during preflight when
  the bridge runtime is missing or stale, with `outerloop harness upgrade --used`
  as the fix, before spending the author budget.

- Codex authors and judges can use chat-only endpoint profiles through a
  per-session LiteLLM bridge and streaming shim, including tool calls and
  reasoning replay on resume. The bridge runtime is isolated, transitively
  locked, installed by `outerloop harness upgrade`, and mounted read-only.
  Direct Responses profiles keep their existing route and interruption behavior;
  the Codex pin is unchanged. Bridge runtime defaults use `OUTERLOOP_CACHE_ROOT`,
  else `$OUTERLOOP_ROOT/cache` (local fallback: `~/.outerloop/cache`). Harness
  upgrades skip bridge detection for misconfigured roles with a diagnostic and
  continue upgrading the other configured harnesses.
- Upgrading: install the bridge with `outerloop harness upgrade --used` before
  selecting chat-only Codex profiles. Existing run records, session homes, and
  harness retry records retain their formats; no backfill is needed. In-flight
  direct-endpoint runs are unchanged. Before rollback, finish chat-only Codex
  sessions or select a Responses-capable profile; older kernels reject that route.

- Research-line salvage and terminal snapshots now recheck scope admission
  against the trusted contract before sealing. Out-of-scope changes are
  dropped from the seal (tracked paths retain their parent content), while
  admitted work and line memory survive normal endings and crashes after
  scope refusals. Filtering leaves working files and the real index untouched
  and logs a bounded list of dropped paths. Upgrading: no action; existing line
  branches are left as they are, and the next snapshot drops out-of-scope paths.
  Rollback is safe.

- Support separate instances on one cluster account: process-only absolute
  `OUTERLOOP_ENV_FILE`, with the existing ownership/write-permission checks,
  and stable settings-path suffixes for resident and per-cadence scheduler jobs.
  Init, launch, deploy, harness status, and successor recovery use the selected
  settings and instance identity.
- Upgrading: no action needed for the default fleet; its settings path and job
  names remain unchanged. Existing run records, leases, and heartbeats need no
  migration. Stop additional instances before rolling back to a version without
  instance isolation.

- Launch, submit, and stale-submit checkpoint scope violations now refuse every
  request and resume the author with the offending paths and bounded allowed
  scope in the kernel inbox. Later refusals say “Refused again:”. Refusals
  repeat and never end the run; session walltime and contract sleep, launch,
  and GPU-hour budgets bound the loop. Refusal seals nothing, runs no jobs or
  measurements, and spends no request budget. The authoritative measurement
  scope check remains terminal. Abandoning a refused tree ends normally
  without measurement, a line snapshot, or a push; outage and budget endings
  also preserve the rejection. Scope admission precedes malformed request
  and budget refusals.
- Upgrading: no action or backfill needed. Scope refusals use the existing
  kernel note payload and refusal keys; old inboxes, ended runs, and in-flight
  runs remain readable without rewriting delivered messages. The next request
  uses the new admission behavior. The rejection flag is in-memory only;
  no run-record fields change; rollback is
  safe and restores terminal scope admission checks.

- Deployment author overrides select a backend/model per target or agent slot,
  bind it to each run, and leave panel and CI reviewer inheritance on the fleet
  author. Per-run board details identify the effective author and overrides.
- Endpoint profiles accept an absolute `URL_FILE` instead of `URL`, reading bare
  URLs or JSON addresses on every session. Missing files, failed bounded health
  checks, and interrupted checks defer sessions without spending wake retries.
  Init provisions fleet and override backends before validating prerequisites.
- Upgrading: no action or backfill needed; records without `author_overridden`
  retain their existing author and panel behavior, including ended runs. New
  overridden records reuse the saved author route and add this optional flag.
  Rollback reads the records but loses fleet-only panel inheritance for overrides;
  finish overridden runs and fresh endpoint capacity parks before rolling back.
  Fresh endpoint deferrals reuse author-sleep capacity parks without a session ID;
  older kernels cannot resume those parks.

- Launch ledger submissions require dispatched launch job IDs, preventing stale
  checkpoints from attributing discarded launches to a commit. Gate capacity
  waits still record any dispatched sibling launches. Existing ledger rows and
  run records remain readable and unchanged; no schema change or backfill.

- PR measurement tables identify the base and candidate commits and the shared
  eval command from the base tree; experiment tables identify launch commits.
  Verify and review briefs caution against comparing numbers across commits
  without checking history.
- Upgrading: no action or backfill needed; the first tick tolerates launch ledger
  rows without `commit` (shown as unknown), including ended runs and in-flight
  PRs. New launch records include the sealed commit; existing records and PR
  bodies are not rewritten. Rollback is safe: older readers ignore the added
  field.

- Hermes author resumes that exceed the replay budget stay parked with a
  configuration-blocked status, retaining their session and snapshot without
  consuming wake retries. Author/judge separation checks effective key paths
  and credential values before constructing sessions; init rejects incomplete
  Hermes configuration only for Hermes authors. Endpoint author credentials are
  shared by attempt and tick preflight, including native panel key comparisons.
- Upgrading: no action or backfill needed; legacy records without
  `stage.hermes_resume_required_chars` are unblocked. The first oversized wake
  records the required budget; raising `OUTERLOOP_HERMES_RESUME_MAX_CHARS` lets
  the next tick or wake resume. Successful resumes and endings clear the marker,
  so later normal sleeps are not configuration wakes. Before rollback, resolve
  blocked runs: older kernels ignore this optional field and may consume retries
  or abort them.

- Hermes is an author peer: init, native provider/endpoint validation, contained
  fresh and resumed sessions, absolute syscall commands, and separate author keys.
  Resume replay preserves the original brief and latest results within
  `OUTERLOOP_HERMES_RESUME_MAX_CHARS` (default 120000), with explicit omission counts.
- Upgrading: no backfill; existing records and full saved transcripts remain
  readable. The first Hermes wake applies the replay bound. Finish Hermes author
  runs before rollback: older kernels reject unsupported Hermes author wakes
  (the endpoint-profile predecessor accepts endpoint routes only). Ended records
  remain readable. See [Hermes setup and compatibility](docs/install.md).

- Endpoint profiles declare compatible APIs and use `model[endpoint=profile]`
  selectors, preserving native vendor model IDs. Judge credentials enforce file
  separation; verdicts redact the session key before posting or aggregation.
- Upgrading: legacy records missing model/route fields retain native routing;
  missing native model configuration fails closed instead of adopting fleet endpoints.


- Named, file-authenticated endpoint profiles work for authors, panel lenses,
  and standalone reviewers on Claude Code, Codex, and Hermes. Sessions use each
  backend's native API configuration; keys reach contained sessions through env,
  never argv. See [endpoint settings and validation](docs/endpoints.md).
- Hermes is pinned to v2026.9.24 (`f97608f178d1ffeca59860195ab7da295f7c8e5f`).
  Remove Fire quoting for its new argparse entrypoint, enable
  `model.reasoning_echo` for endpoint profiles, and sanitize its instruction-file
  aliases in judge checkouts.
- Upgrading: existing runs need no backfill; the first tick validates endpoint
  selections without changing legacy routes. New endpoint authors save
  `model[endpoint=profile]` selectors; keep those profiles until runs finish, and finish
  endpoint runs before rolling back. Hermes source/runtime must be upgraded
  with the harness. See [compatibility and rollback](docs/endpoints.md#changing-a-profile).

### Fixed

- Manual harness upgrades honor `--root`, environment, and `.env` state roots. Retry records are replaced atomically; unreadable or invalid records are logged and ignored. Deploy loads the configured cache root before selecting the uv cache.
- Harness installers reinstall changed binaries rather than refusing repair; Codex checks its installed binary digest separately from the archive pin, and Hermes runtime reuse checks the interpreter digest.

- Harness upgrades enforce a per-harness deadline, kill timed-out installer process groups, restrict installer environments, and back off failed pins while deleting failed candidates. Overrides require explicit integrity hashes; installed binaries are hash-checked before reuse. Workflow pin resolution fails explicitly on older reviewer refs without a pins reader.

- Tick entrypoints export a state-root uv cache before running Python. Fleet job environments preserve explicit cache paths and default per-user caches below `OUTERLOOP_CACHE_ROOT` (or the state root).

- Run-owned launch, evaluation, and wake job names stay within 128 characters, retaining a stable run key when shortened. Normal names stay unchanged; GPU usage, queue attribution, evaluation deduplication, and flight retention recognize the bounded names.
- Intake admission counts queued attempts using the existing pending markers, including jobs queued beyond the marker TTL.

- GPU accounting accepts Slurm 25.05 wrapped numeric fields and legacy integers, recognizes typed GPU requests and per-node counts, and limits pending array remainders to available throttle slots.
- CI Hermes provisioning uses the shared runtime installer with anonymous clone retries and matching workflow pins. A source-specific lock protects checkout and runtime mutations; Python discovery excludes active virtualenvs.
- Panel preflight checks Hermes runtime readiness and explains installation; full init preserves review model and provider settings with environment precedence.

- Contained Hermes sessions can start with read-only source; sessions no longer reinstall dependencies or attempt an editable project build.

### Added

- Optional per-target GPU lanes route evals and author launches to deployment-specific partitions, accounts, GPU types, and sbatch flags.

- Packaged `harnesses.toml` owns Claude, Codex, and Hermes pins. `outerloop harness status` reports installed versions, paths, drift, and operator overrides; `harness upgrade [name...]` verifies versioned installations before atomically recording their paths. Successful kernel deploys upgrade only configured backends; failures retain the previous installation.

- Live, tighten-only `<root>/limits.toml` GPU and active-attempt ceilings, with global defaults and per-target sections. Scheduler-reported GPU usage covers pending and running experiments, sweeps, evaluations, and GPU-bearing sessions. Authors receive uncharged launch refusals; evaluations wait for capacity. Lowering a ceiling does not cancel jobs.
- Read-only `outerloop limits` reports operator ceilings and fleet-owned running/pending GPU usage.

### Changed

- Claude Code pin 2.1.272 -> 2.1.285, the current stable release;
  `claude-opus-5-5` refuses Claude Code older than 2.1.280.
- Upgrading: legacy Codex archive-only markers and Hermes runtimes without interpreter digests are reinstalled on upgrade; legacy Hermes runtimes remain launchable. Existing retry records remain readable, and corrupt records are treated as empty. Run state and in-flight PRs are unchanged; rollback leaves the additional digest files unused.

- Upgrading: version overrides now require matching SHA-256 settings; legacy Codex installs without hash markers are reprovisioned. New retry state and hash markers are ignored by older kernels; the first successfully synced tick verifies configured harnesses and records new paths only when needed. Legacy `.env` paths and Hermes runtimes remain readable; old artifacts are retained. See `docs/install.md` for rollback across kernel pins.

- Hermes installs a standalone Python and venv once per pinned commit in a sibling runtime, then launches Python directly. Full `init` provisions configured Hermes judges and records their source path; `--no-install-harness` opts out.

### Upgrading notes for the entries above

- No action needed; OUTERLOOP_GPU_LANES is optional.

- Upgrading: full run-ID names and legacy 60-character queue names remain readable; shortened names use a derived run key without changing run records. Intake adds `@intake-<issue>` files in the existing pending directory; legacy unsuffixed and agent-slot markers remain readable. Drain queued intake jobs from older submitters (which wrote no marker) before relying on attempt ceilings. Upgrade all kernels together; older kernels do not recognize shortened names or intake markers, so drain those jobs before rollback.

- Upgrading: the optional `stage.capacity_wait` flag tolerates missing fields; existing state records need only their target for scheduler attribution. No contract schema change or admission journal. Drain older jobs whose names omit the full run ID (and older local jobs without scheduler metadata), and upgrade all submitters before relying on ceilings. Concurrent admissions may overshoot by one batch for two simultaneous checks; no cross-node admission lock.
- Upgrading: existing Hermes source-only installs require `bash scripts/install_hermes.sh "$REVIEW_HERMES_REPO"` (or full `outerloop init --force` with Hermes configured) to create the persisted runtime. Run records and resume transcripts are unchanged; rollback leaves the sibling runtime unused.

## [0.2.1] - 2026-09-25

### Upgrading

- No action needed; an author's report-only answer to the panel now updates the PR, and a PR whose panel clears is marked ready for review.
- No action needed; a PR held only by a base-moved blessing heals on the next tick.
- No contract change; existing contract files need no edits.
- The `research-log` ledger branch is created from the default branch on first publish if it is missing.
- An existing `research-log` branch may carry a stale copy of main's ledger, so check `BENCHMARKS.md` there. If it is missing, run `outerloop migrate-ledger --target OWNER/REPO --main-sha <current main sha> --dry-run`, then repeat without `--dry-run`. If it is stale, add `--force` to both runs; it replaces the whole table and erases confirmed rows, so look at the existing table first.
- Let open agent PRs finish before upgrading: PRs published by 0.2.0 carry a ledger commit and have no pending record, so their merge is not recorded on `research-log`.
- No action is needed for authors parked under the old base-moved wording; they receive the corrected fold message once when the kernel next detects that their branch lacks the current base tip.
- No action is needed for saved gate results without a base commit; they are ignored and the candidate must be measured again.
- Parked runs keep their recorded author backend and model; resumed panels now inherit from that author. Set an explicit model for any panel lens using another backend.
- Set `OUTERLOOP_CLAUDE_MODEL=<model>` in `.env` if any Claude role lacks an explicit or inherited model, including the steward when its key is configured.
- Restart local loops after installing; they do not auto-update or reload `.env`.
- No action is needed for inbox messages already delivered: kernel messages written before this version stay readable, and any output they quote stays fenced as data.
- No action is needed for `end` requests already staged: old requests stay valid, and a saved withdrawal is finished by the next tick.

### Fixed

- Report-only submissions update the PR report and panel verdict without pushing a commit.
- Draft PRs are marked ready for review when the latest panel read clears. Blocking draft banners tell the author to address the findings.
- Research line improvements can be blessed when their measured base contains the current base tip.
- Messages the kernel writes itself now render as its instructions; output the kernel quotes from elsewhere stays fenced as data.
- Authors are now told they may fold a moved base with one merge commit, including resolving conflicts within that merge.
- A submit made after the base moves is saved before any gate measurement or staged experiments run. The author is told to fold the base and submit again, or to submit again after the measurement base is refreshed.
- After folding the base, an author is told to submit directly and repeat its experiment only if the new base changes its hypothesis. PR updates and saved snapshots retain the measured base in their history, and a saved gate result is reused only for the same base and code.
- Updates brought in from the base no longer count as the author's changes when checking a resumed PR's allowed files. Authors receive a reason when an attempt ends but its open PR leaves the run parked for further work.
- Authors are woken and automatic merging is held when their PR branch does not contain the current base tip, including when conflicts block merging.
- Resident tick jobs replace vanished or finished successors and check the successor before handing over. If recovery fails, the current job keeps ticking through the reserved handover time until its time limit.

### Added

- Authors can withdraw a superseded open PR with `end --withdraw "<reason>"`; the kernel closes it with the reason and ends the run.
- `outerloop migrate-ledger --target OWNER/REPO --main-sha SHA [--dry-run] [--force]` imports the ledger from the specified current main commit into `research-log`.
- Full `outerloop init` requires and writes a Claude model even for a deployment without Claude roles, using `--claude-model`, then the shell's `OUTERLOOP_CLAUDE_MODEL`, then a required interactive prompt. A focused `init --github-app` run preserves existing `.env` settings it does not manage.

### Changed

- An idea with a clear mechanism that does not yet beat the best is reported as a success and kept on the author's research line.
- The sweep rechecks ancestry for PRs held only by a base-moved blessing.
- Merges performed by the sweep are observed and confirmed in the same tick.
- Scope checks compare the full candidate tree with its merge-base against the fetched base tip; changes that landed on the base branch never count as the author's, and author edits to the ledger files are refused like any other out-of-scope path.
- Publish is refused when the candidate shares no history with the base; fetch the base and fold it before submitting again.
- The leaderboard moves from PR branches and main to the `research-log` branch.
- Results are pending when published and confirmed when the kernel observes their PR merge, provided the final PR head and merged files match the measurement.
- The leaderboard shows the main commit at which each result was confirmed; imported rows say their provenance is unknown.
- PRs carry only the measured files; publication no longer adds a ledger commit.
- **Breaking:** The built-in Claude model default is gone; set `OUTERLOOP_CLAUDE_MODEL=<model>` in `.env` when a Claude role lacks an explicit or inherited model, including the steward when its key is configured. `outerloop start` refuses a missing Claude setting only in that case, so a deployment with no Claude roles can leave it unset.
- **Breaking:** Panel lenses without a backend now use the author's backend, and lenses without a model inherit the author's model on that backend. Lenses using another backend require an explicit model, even if `OUTERLOOP_CLAUDE_MODEL` is set.
- **Breaking:** The review and verify Actions use their model input or fall back to the `OUTERLOOP_CLAUDE_MODEL` Actions variable for Claude. With neither configured, the verifier logs a warning and skips verification with a successful exit.
- Start, tick checks and running panels now resolve panel models using the same rules. Resumed panels use the parked run's recorded author backend and model.

## [0.2.0] - 2026-09-18

**Upgrade note.** After upgrading run `outerloop permissions --open`: the App needs `checks: read` and `actions: read` for check results to reach authors as messages. This release redesigns the run lifecycle. It adds three run states, one inbox, `end`, review top-ups, and wakes that run by default. It also removes the old `AUTORESEARCH_*` names.

Authors now use `message` for public posts, reminders to self and messages to
live agents on the same target. Sibling messages keep a sent copy, and inbox
headers name both parties with local message numbers. `--reply-to` links a
response; `message --show` reads its chain. The kernel bounds delivery and
reports refused messages. The old reply and note verbs are removed.

Messages carry a global id, a context, a recipient and an optional reply reference;
old inbox files read as before; the wake's headers name the sender.

Local mode now shares workstation GPUs across jobs first come first served and runs
launch arrays in parallel. The board shows running GPU jobs. `OUTERLOOP_LOCAL_GPUS`
overrides GPU detection; `0` disables allocation. Submissions still wait for all
tasks to finish.

### Added

- `OUTERLOOP_CLAUDE_MODEL` configures the shared default for all Claude roles, including deployments whose Vertex project has access to a different model. `OUTERLOOP_AUTHOR_MODEL` still overrides the author default. Vertex auxiliary fast calls default to the session model, avoiding dependencies on models the project has not enabled; `OUTERLOOP_VERTEX_SMALL_MODEL` overrides that default.

- `outerloop init` installs a missing author CLI and records its path; `--no-install-harness` opts out. Claude has a pinned, SHA256-verified installer.

- `OUTERLOOP_TICK_HOST=login` (or `--tick-host login`) runs a niced foreground tick loop against Slurm, with one tick lease per state root.
- `OUTERLOOP_QOS` sets the QOS for every submitted Slurm job.
- `OUTERLOOP_APPTAINER_BIN` selects the container executable on compute nodes.
- `<root>/HOLD_LAUNCHES` holds fresh kernel launches while existing runs, wake delivery, and the tick chain continue; remove the file to resume.

### Removed

- The pre-rename names are gone. The `AUTORESEARCH_*` environment names are no longer read by the package, the `.env` reader, the chain or the deploy step. `~/.config/autoresearch/`, `.autoresearch.yaml`, the `.autoresearch` channel directory, the `~/.autoresearch` local root default and `~/autoresearch-images` are no longer looked for. The `autoresearch-resident` and `autoresearch-tick` job names are no longer recognized. The `harness_key` file, the `*_HARNESS_KEY_FILE` setting and the `climb_job_id` record field are gone. Before upgrading, rename the `.env` keys, the config directory and the image directory. Cancel a resident or chain still queued under an old job name (`scancel --name autoresearch-resident`, or `scancel --name autoresearch-tick`) before running `outerloop start`: the guard against two loops on one root knows only the current name. Old `autoresearch:` comment markers are still recognized.

### Fixed

- The measurer waits up to 90 seconds for the files of a finished evaluation job. A filesystem delay no longer ends a measured improvement as a negative result.
- `outerloop start` refuses to run when the configured author's CLI is missing: it checks the recorded path, else PATH, else `~/.local/bin`, and names the install command and `outerloop init --force`.

- Ending line snapshots push once, with the kernel's GitHub auth. Without auth nothing is pushed and the log says so. A refused push is retried only when the remote line moved.
- PRs under `merge: auto` say why self-merge is waiting, and the publish records and logs the bless decision.

- A timed-out local job could leave its GPUs reserved until the next submit; they are now released once its process group is gone.

- The tick log says why a blessed PR is not merged yet (a message waits for the author, the run sleeps on jobs, the base moved, and so on), one line per sweep.
- Runs retain their hypothesis through review. The status strip and sibling view carry it with the PR link, and the brief asks authors to check the view, refreshed at every wake, before choosing a direction and before submitting.

- The board's squeue card scrolls sideways inside its box on a narrow screen instead of overflowing the page; the job name column is narrowed first.
- Board rows now keep each run's whole hypothesis paragraph; the site's ledger showed sentences cut at 160 characters. Text over 1,000 characters ends at a word with an ellipsis. The next publish repairs rows cut by the earlier limit.

- `outerloop permissions` checks App access and opens the next page to edit or accept missing permissions with `--open`; upgrades, starts and sweep warnings provide guidance for existing installations.

- In auto mode the sweep merges only a clean PR at the head the kernel measured and approved. Publish never arms GitHub auto-merge; the sweep withdraws old arms and reports head moves to the author.

- A reply returning after PR merge or close preserves the run’s ending. GitHub outages no longer skip job and deadline handling, failed reply posts suppress duplicate final text, and terminal snapshot cleanup survives notebook failures. Inbox delivery retries refused messages and refuses symlinked destinations.

- A review panel skipped at preflight or in the follow-up now sends the author a kernel note and records the reason in the submit’s PR addendum. These publishes never arm auto-merge.

- A submitted review measurement could go unreported when its push failed. The number is now posted once, as soon as it is known. Review submits push a bot commit with the report’s first line and measured number as its message.
- On local compute an author-sleep wake could lose an improvement: the gate answers inline there, and the wake only knew how to end a run, so the result became an aborted ending with no PR (local mode, three runs). Fresh and resumed climbs now share one terminal: the report, the line notebook, a PR or an ending record, and the issue note. A wake that opened its PR but died before recording it reconciles to that PR instead of opening a second, and a park's snapshot is released only once the run has left waiting.
- A research line lost its snapshot when the author's session reset its branch to main: the seal parented on main, the push was refused, and the run left no notebook entry (#368). The kernel now records the line head itself and the line only moves forward from that record. Memory files a reset dropped from the tree come back at the seal; files the session deleted on the line stay deleted.
- Intake dropped an issue from a private org member without a word: the App's token sees such an author as CONTRIBUTOR, and only OWNER/MEMBER/COLLABORATOR qualified. Every skipped issue is now logged with its reason, a maintainer's `outerloop:task` label vouches for an issue regardless of association, and new Apps request members read so private members read as MEMBER.

### Changed

- Completed CI checks reach the author as messages with bounded log tails. Failed checks wake idle runs; successful, neutral and skipped checks wait as context.

- Messages carry an origin and a qualified repository thread. Staged replies keep their destination through retries and later PR changes.

- Memory guidance now covers every session boundary and asks authors to record durable findings as they learn them. Sleep, submit and end help say the session ends there.

- The board's live strip says what a parked run waits on beside its state: jobs, gate, review or wake. Read off the record; the three states are unchanged.
- Runs have three states: running, parked and ended; the board and the logs show those names, and an open PR is a link on the run. The sweep delivers comments, base moves and job results through one wake path; the separate follow-up job is gone. Old state names are mapped on read; inbox cursors migrate once under the run lease, and every tick logs the number of legacy follow-up records until it is zero. An older kernel cannot read the new state names; that is the only incompatible field, and fleets are updated by commit. The contract's `followup_job_minutes` now sizes the wake job of a run with an open PR.


- Authors can stage `end [--report <file>]` and end their turn: without a PR it ends as a negative result with the last failed verdict's note, or “ended without a submit”; with an open PR it posts the supplied report and parks until a message arrives. End costs nothing and cannot accompany launch, sleep or submit.
- Opening a run's first PR grants a review top-up once: 2 launches, 4 sleeps and 0.5 GPU-hours by default, configurable through `budgets.review_topup`. The increased ceilings and prior spend appear in the tool, brief and every wake.

- Submit works in review and fast-forwards the PR after a confirmed auto-merge disarm; the measured number is posted first, even if publication is refused. Each review leg measures against its freshly fetched base. Verdicts, findings and publish refusals reach the author as messages. A reply staged during a review leg suppresses its final-text comment. A failed submitted park ends as negative-result only when no author session can resume to receive its verdict; its report and notebook are saved and its issue claim released. Sessions without the tool (no launcher or no resume support) are still measured at finish and may end on the verdict by design. Submit needs no prior launch or report. A session offered submit that stops without it ends unmeasured, or returns to review if it has a PR. Legacy follow-up re-measures retire on their next wake and release their snapshots.

- Authors can post replies through `message` and launch experiments or sleep while a PR is in review, using the run’s remaining budget. Comments and base moves received while parked reach the author at its next wake. Replies are kept in an outbox for retries, review launches check committed edits, and closing a run holds its wake lease. Review edits are measured and published only on submit, using the same remaining GPU budget as other author work.

- Wake messages now use one inbox and one renderer. Launch results, gate verdicts, panel findings, review comments and base moves reach the session in the same fenced format, from files kept beside the run's record. Advisory panel findings now reach the author alongside blocking ones. The sibling view is refreshed at every wake of a parked author session. The kernel's wake text states facts; the research advice it used to carry is gone.

- Dispatched wakes are on by default. The old on-switch (`OUTERLOOP_DISPATCH_WAKE=1` or a `DISPATCH_WAKE` sentinel) is gone; the operator turns wakes off with `OUTERLOOP_DISPATCH_WAKE=0` or a `<root>/DISARM_WAKE` sentinel, and a dry sweep says so in the log. An unarmed loop stranded every parked run silently, which local compute, able to park since 0.1.2, hit at once.
- The brief's launch section says that a launch runs a sealed snapshot of the working tree and is scope-checked like the final tree, so experiment scripts must live under the contract's allowed paths.

- Whether jobs need a lane is now the compute backend's word (`has_lanes`): the measurer, the launcher, and the tick's GPU preflight ask it instead of testing for local mode. The dispatch settings always exist (a backend always does), so local compute arms the author's `launch`/`sleep` syscalls for benchmarks with `depth_k`, and a local wake no longer needs a container image. A `--image` path that is not a file is refused at the command line instead of silently degrading the run to inline evaluation.
- Author sessions start with no GPU visible on any backend (`CUDA_VISIBLE_DEVICES` is empty), so experiments that need one go through `launch`, where they are recorded in the ledger and metered against the GPU budget. This is the bare session's default; a contained session has no GPU device at all, which is the enforcement.

## [0.1.2] - 2026-09-11

### Fixed

- A GPU benchmark on local compute aborted at its first gate measure with "no GPU lane is configured". The measure placement now follows the launch placement's rule: local compute has no lanes, the job runs on the machine's own GPUs.

## [0.1.1] - 2026-09-11

### Fixed

- Wakes never recorded a launch as ended. A nested `import time` in the wake function shadowed the module import, so the ledger step failed on every wake, and the failure was only logged to a stderr the scheduler discards. The PR's experiments table stayed empty and `history` showed every launch as not back. The nested imports are gone, the best-effort wrapper now logs the redacted traceback, and a wake writes its kernel log to `runs/<run>/kernel.log`.

### Changed

- The PyPI project page and the Python-version badge now read correctly: the package metadata lists the supported Python version (3.12) and the project's audience and topic. The README's Python badge is a static `3.12+` so it renders regardless of the release's metadata.

### Deprecated

- The `AUTORESEARCH_*` environment names and `.autoresearch` paths are still accepted. The 0.1.0 notes said they would go in 0.1.1; a bug-fix release should not also break a deployment's environment, so their removal moves to 0.2.0.

## [0.1.0] - 2026-09-10

The first release of Outerloop — autoresearch agents that improve your benchmark
on your own code, your keys, and your compute. Built and used daily by the
Agentic Learning AI Lab at NYU.

### Highlights

- **The loop.** An agent proposes a change, runs the experiment on your cluster,
  measures it against the base tree at the same seed, and opens a pull request
  only when the benchmark actually improves. Every attempt gets a short report,
  negative results included.
- **Verification first.** Outerloop re-measures every claim against the
  repository's contract — it never trusts a number the agent reports — and a
  reviewer panel reads the change and the claim before a pull request stands.
- **Your guardrails apply.** Agents cannot touch the benchmark, the budgets, or
  your CI; your branch protection and required checks apply to them as to any
  contributor. A pull request waits for a human by default; a repo can also let
  clean ones merge themselves.
- **Runs where you do.** Slurm or a single GPU machine, behind one compute seam.
  Sessions run in a scrubbed sandbox, and your model key and bot credentials
  never leave the job.
- **Onboarding in a few commands.** `outerloop init` writes the config and sets
  up auth (a per-adopter GitHub App, or a token), `outerloop start` runs the
  loop, and `outerloop upgrade` moves a local install to the newest release. The
  container image is pulled, not built.
- **Contracts and the board.** A repo declares its benchmark, scope, and budgets
  in `.outerloop.yaml`; the climb board publishes every attempt and its outcome,
  and the ledger keeps the honest record — refusals and negatives included.
- **Research lines and depth.** Each agent works its own line and reintegrates
  the moving base; a run hibernates through long experiments and wakes to read
  its results.
- **Advisory review and a weekly digest.** The reviewer posts structured,
  advisory findings on every pull request, and a weekly maintainer scan files a
  codebase-health digest.

The `AUTORESEARCH_*` environment names and `.autoresearch` paths from before the
rename are still accepted in 0.1; 0.1.1 kept them (see its notes) and 0.2.0
removes them. The full history since the first pre-release follows.

### Changed

- Install guide: a lab member who is not an org owner now has documented steps
  for GitHub App auth — make the personal App public, request the install, an
  org owner approves, then optionally transfer the App to the org — matching
  what `init --github-app` prints on the personal-App fallback.
- Docs: corrected stale `autoresearch` command and module paths left by the
  rename (onboarding, author-syscalls, architecture, role-cli), refreshed the
  architecture component map (`budget` → `limits`, `report` →
  `progress`/`climbboard`), and documented the tick scheduling knobs
  `OUTERLOOP_CADENCE_MIN`, `OUTERLOOP_MAX_JOB_MINUTES`, and
  `OUTERLOOP_MIN_TICK_MINUTES` in the install guide.

- The maintainer digest issue now carries the scan date in its title
  (`Maintainer digest — YYYY-MM-DD`), so its freshness shows in the issue list.
  The scan's long verdict and rejected-findings text now folds into a
  collapsible block, keeping the top of the issue a short summary (title,
  advisory line, counts).

### Fixed

- `outerloop init --github-app` no longer dead-ends a non-owner of an
  organization. Creating an org-owned App needs org-owner rights, so GitHub
  makes a personal App that will not install on the org repo by default. init
  now detects that the App landed under a different account and prints the path
  that works — make it public, request the install, have an org owner approve
  it, then rerun `init --force --github-app` (and optionally transfer the App to
  the org). The install-failure help names the same steps.

### Fixed

- The follow-up finalizer no longer gets stuck withholding a measured re-sync
  when auto-merge is already off. Before pushing a re-measured head it confirms
  the PR will not auto-merge by the PR's actual auto-merge state, rather than by
  matching one error string — whose text varies with the repo's "Allow
  auto-merge" setting and the token type — so a merge:manual repo under a GitHub
  App token no longer re-withholds its successful re-measurements.

### Added

- `outerloop upgrade`: one verb for a local install to move to the newest
  release (`--pre` to track pre-releases), the local counterpart of the Slurm
  resident tick's `OUTERLOOP_AUTO_UPDATE` policy. It runs `pip install --upgrade`,
  reports the version change, and reminds you to restart the loop.
- Base reintegration (docs/design/base-reintegration.md): when a research
  line's base moves while it sleeps, its wake fetches the fresh base and tells
  the agent to merge it and decide what to re-run — the same fetch-and-merge
  the in-review conflict wake already uses, so a long depth run no longer
  drifts behind sibling merges and opens a stale PR.
- `docs/design/base-reintegration.md`: a proposal to keep a running line's
  base current by re-pinning at each wake and to reconcile a PR whose base
  moved after the run ended, with the owner's five decisions and the build order.
- A weekly maintenance digest (`maintenance-agent.yml`, reusable; the kernel's
  own caller is `maintenance.yml`): read-only lens sessions scan a repository's
  default branch for dead pathways, duplicated logic, oversized modules, stale
  pins, slow tests, repeated work on the hot path and documentation drift, the
  summarizer merges them, and one rolling issue holds the result. Nothing is
  changed or opened automatically; items marked as decisions wait for the
  maintainer. Any repository adds a five-line caller (docs/install.md).
- `OUTERLOOP_AUTO_UPDATE` (`off` by default, `release`, `main`) sets what the
  deploy step does to a checkout-based deployment: nothing, move to the newest
  release tag, or follow every merge. Adopters run what they installed until
  they choose to upgrade; following `main` is for the kernel's own developers.
  `init` writes the default for Slurm deployments. A successful sync records
  the installed commit, so a checkout moved by hand rolls back the same way a
  policy move does when its sync fails.
- A seed cache per target (docs/design/eval-cache.md): the tick warms one uv
  cache from the target's lockfile on the tick host — wheels only, `--no-build`,
  never the target's code — and every eval and launch job copies it into its
  own scratch cache before `uv` runs, so a torch-sized dependency set is
  downloaded once per lockfile instead of once per job. Jobs still build a
  private environment and write nothing shared.
- `docs/design/eval-cache.md`: why every eval downloads its dependencies today,
  and the two changes that stop it — a kernel-warmed seed cache each job
  copies, and a per-target image named in the contract (`environment.container`).
- A wake that replaced an older session's tool tells the author what is new
  (`--report`, `--why`, `--concurrency`, `queue`, `history`). The install guide
  says the local loop runs in the foreground and how to keep it up headless.
- A submit without a report is refused with a wake the author can act on, not
  a dead run, and a wake rewrites the session's tool from the running kernel,
  so a session that started before a deploy has today's verbs and flags.
- The pull request carries the research. `submit --report <file>` is required:
  the author's write-up (hypothesis, what ran and what was measured, why it
  should merge, what did not work) becomes the PR's research report, and the
  panel reads it against the diff in place of the session's last message. An
  experiments table follows, from the kernel's launch ledger: every job the
  author launched this run, its reason, how it ended and how long it ran, and
  the last line it printed. The measured table and the panel transcript follow.
- Sweeps are Slurm job arrays. `launch --array N` submits one job,
  `--array=0-N%K`, and each task derives its job dir and `SWEEP_INDEX` from
  its array index. The queue holds one entry per sweep. `--concurrency K`
  sets how many tasks run at once. The contract's new
  `budgets.max_concurrent_gpus` caps K in GPUs (K = ceiling / `gpus`); a
  higher ask is clamped and the wake text says so, never refused. Local
  compute runs the tasks in turn. The queue view shows a sweep's pace.
- `docs/community.md`: the Discord channels and the GitHub webhooks that feed
  them, the X and Bluesky accounts and what gets posted where; the release
  checklist gains the announcement step.
- Experiment launches are submitted with `--nice=5000`, so among the kernel's
  own pending jobs a gate eval or a follow-up re-measure starts before a new
  experiment when the GPU cap frees a slot. Other users' jobs and the cap are
  untouched.
- The session watcher (docs/design/session-watcher.md): a thread beside the
  live author session answers two new tool verbs within seconds. `queue`
  shows the kernel's jobs in the cluster queue, every agent's, each launch
  with its author's `--why` (a new optional one-line field on `launch`), the
  pending reason, elapsed and limit, and the GPU lane's node states from
  sinfo; `history` lists this run's launches sleep by sleep and how each job
  ended. Both ride the `sync` marker protocol; a deployment without the
  watcher times out with a plain message. The kernel keeps a per-run
  append-only launch ledger (`launches.jsonl`) that both views read, and the
  wake text echoes each launch's why.
- `climb/status.json` carries the fleet's queue: the kernel's own Slurm jobs
  (tick chain, sessions, wakes, evals, launches), each attributed to an agent,
  with state, elapsed time, partition and submit time. Jobs on the account
  that are not the kernel's never appear. The strip republishes when a job
  appears, leaves, or changes state, not on elapsed drift.
- `outerloop init` asks for the author's model API key (hidden) and writes it to
  `~/.config/outerloop/<backend>_key` (0600), or takes `--author-key-file` for an
  existing file (checked to exist, stored absolute); the `.env` records it as
  `OUTERLOOP_<BACKEND>_KEY_FILE`. The key lands in the config dir in use:
  `~/.config/outerloop/`, or `~/.config/autoresearch/` on a machine set up
  before the rename. The focused `--github-app` run still asks nothing about
  the author. Every secret `init` writes (keys, PAT, App PEM and JSON, `.env`)
  is now created 0600 in one step rather than written and then tightened.
- The agent image is published: `containers/agent-py312.def` is its recipe
  (Ubuntu 24.04, Python 3.12, uv, git, build tools), the `build-image` workflow
  builds and uploads it with a checksum to huggingface.co/outerloop-science/
  agent-image on every recipe change, and `outerloop init` downloads it on
  Linux when Apptainer is installed, so local mode runs contained by default
  (`--image` names your own, `--no-image` opts out).
- `outerloop init` checks that Apptainer can actually run a container before
  downloading the image (on Ubuntu 24.04 a hand-installed Apptainer is on PATH
  but cannot create user namespaces), and when it cannot, prints the install
  steps for the machine's distribution and continues uncontained. The image
  download shows a progress bar with size, speed and ETA on a terminal, one
  line per 10% otherwise, and confirms the checksum. `docs/install.md` gains
  an "Installing Apptainer" section.
- `docs/install.md` explains the multi-GPU workstation: local mode stays one job at
  a time; a box with several GPUs runs Slurm as a single node and the kernel runs
  in Slurm mode unchanged, with the minimal configuration to do it.
- `outerloop init --github-app` — the **recommended** auth path: one-click
  creation of the adopter's own GitHub App via the App Manifest flow, instead of a
  hand-made PAT. init prints one URL to a hosted helper page
  (`setup.outerloop.science`, in `web/index.html`) that carries the manifest
  in its URL fragment; the adopter opens it in any browser (works headless — no
  localhost, no tunnel), clicks Create, and pastes back the code the page shows.
  init exchanges it, writes `github_app.<slug>.json` + the PEM (both `0600`), helps
  install the App, records the installation id, self-checks the token reaches the
  target, and points `.env` at `AUTORESEARCH_GITHUB_APP_FILE`. The PAT stays the
  fallback.
- `outerloop init` — a guided setup that collects placement (Slurm or local),
  the target repo, and a bot token, then writes `~/.config/autoresearch/.env`
  and the token file (both `0600`) and checks the token can reach the target.
  Flags fill answers non-interactively (`--yes`); a pasted token is read via
  getpass, never echoed. Replaces hand-editing `.env` for a new adopter.
- PyPI release via Trusted Publishing: a tag-triggered `release.yml` builds and
  publishes on `v*` tags with no stored token (OIDC, `id-token: write`). The
  distribution is named `outerloop-science` (PyPI's `outerloop` is taken); the
  import package and console command stay `outerloop` — `pip install
  outerloop-science`, then `import outerloop`.
- Disk housekeeping: an ended run sheds its `ws/` and `ws-home/` directories
  once its tree is on GitHub, keeping the record, report, transcripts, and
  ledger. The tick sheds after a 24 h grace, oldest first; when the state
  filesystem's write probe fails the grace is waived and it frees oldest-first
  until the probe passes, so a full quota heals itself. A symlinked workspace
  is left for a human. (2026-09-03: 139 ended runs held ~1.6M files under the
  state root and the scratch inode quota hit its ceiling.)
- `autoresearch start`, the one launch command: with `sbatch` on PATH it
  submits the resident tick (walltime, job name, and exports filled in from
  flags, the environment, or `~/.config/autoresearch/.env`); otherwise, or
  with `AUTORESEARCH_COMPUTE=local`, it runs the local loop in the
  foreground. `autoresearch tick` forwards to the tick entry.
- Board v2: training curves behind every attempt (parsed from the gate eval's output, overlaid for the newest attempts, log-scale toggle), hypotheses summarized to a sentence with a link to each full report, and the live strip shows each agent's own working direction.
- The climb board: `CLIMB.md` (numbers + attempts table), `climb/<benchmark>.json` (the data), and `climb.html` (a chart of the JSON) on the target's `research-log` branch, kernel-published as runs end. Idempotent: rows merge by run id, files are written only on change.
- SWEEPS: `launch --array K` fans one command out to K jobs, each with
  `SWEEP_INDEX=0..K-1` in its environment, delivered back as K results
  (artifacts under `results/<name>/<i>/`) in one wake. It counts as one
  launch against `depth_k` and K times the
  walltime against GPU-hours. No Slurm array involved, so every backend and
  the hedged lanes work unchanged.
- `baseline: cached` (per benchmark; default `paired`): the base tree is
  measured once per (benchmark, base sha) into a target-wide cache and reused
  by every attempt on that base, so a gate runs only the candidate — half the
  eval spend for a benchmark whose baseline is effectively deterministic. The
  comparison is unpaired, so the contract must declare a calibrated floor
  (the loader insists), and a credited result says which cached measurement
  (and seed) its delta was taken against.
- THE AUTHOR DECLARES ITS EVAL WALLTIME, AND PAYS FOR IT: `submit --minutes
  <N>` sizes the submit's paired gate evals (default: the contract's
  `eval_minutes`), and `gpu_hours_per_run` is now METERED at the syscall for
  GPU benchmarks — every launch (minutes x GPUs) and every submit (2 evals x
  walltime x GPUs) draws on it, an over-budget request is refused with the
  numbers, and `status`/wake text show GPU-hours remaining. The metric stays
  steps; compute is priced by the researcher who chose to spend it, so a
  slower-per-step candidate is no longer killed by a limit sized to the
  baseline. The dispatcher's ceiling becomes a 24h backstop.
- GPU BENCHMARKS: a per-benchmark contract field `gpus` (default 0) sizes
  every dispatched job of that benchmark — gate measures and author
  launches — with `--gpus-per-node=N` on the job (the per-job `--gpus` form
  is rejected by the cluster's submit plugin as a "CPU job" on a GPU partition —
  the first fleet speedrun attempt aborted on it) and `--nv` on the jail. GPU jobs go
  to a dedicated lane (`AUTORESEARCH_GPU_PARTITION`, optional
  `AUTORESEARCH_GPU_ACCOUNT`); a `gpus > 0` benchmark on a deployment with no
  lane is refused at launch rather than queued into evals that can never
  run; GPU benchmarks must dispatch (the contract rejects an in-job
  `eval_minutes`), and stewardships on them are refused for now (their
  validation runs in-job). The dispatched-eval ceiling rises from 240 to
  300 minutes for the ~3.5h single-GPU evals of the speedrun target.
- GPU evals are sized per GPU (8 cores, 64 GB each) — a training eval's
  data loading and torch.compile workers do not fit the CPU eval's 4 cores /
  8 GB; explicit larger requests are never shrunk.

- THE WIDTH DIAL: `budgets.max_active_attempts` runs N self-initiated
  attempts abreast on one target (default 1 — today's serial behavior).
  Each slot gets its own agent identity (`agent-01..agent-0N`) threaded
  via `--agent-id`, keeping branches, ledger rows, and reports distinct;
  pending markers become per-slot (the legacy un-suffixed marker from a
  pre-width deploy is still read and attributed); live markers and
  non-stranded active records both occupy slots; resumed runs inherit
  identity from their record. With `attempt_cooldown_minutes: 0` this is
  the RSI-era "cluster hot" configuration — `runs_per_week` and
  `gpu_hours_per_run` remain the spend guards.
- `attempt_cooldown_minutes` joins the contract budgets: the per-benchmark
  self-initiated cooldown becomes a target-owner dial. Unset keeps the 6h
  default (right for a standard research repo); an RSI/speedrun target sets
  0 for back-to-back re-dispatch, with `runs_per_week` as the spend guard.
  Still serial per target until the width dial lands.
- The merge-policy dial: a contract-level `merge: manual | auto` knob
  (default `manual`, unchanged behavior). In `auto`, a gate+panel-clean PR
  merges itself — the publish arms GitHub auto-merge, or merges directly
  when nothing is pending to arm against; the manual-mode review-required
  guard deliberately does not apply (the target owner opted in, and the
  gate — contract floor, suite phase, panel taste — binds before publish).
  The base-moved decline holds in BOTH modes: a stale claim never
  self-merges. Repo prerequisites for `auto` are documented on the field.
- Every terminal report now lands in a browsable ledger on the target repo,
  via a STATE-driven tick service (terra #170: wiring publisher calls at
  terminal sites missed four terminal paths — the service instead publishes
  any ended run whose report lacks a published marker, catching every
  terminal past and future by construction, steward and sweep-aborted runs
  included, and retrying after crashes). The full redacted report becomes
  `reports/<date>-<run_id>.md` on a `research-log` branch; a two-line
  pointer routes to the run's claimed issue never (it already got the full
  finish post), else an open order issue naming the benchmark, else a
  rolling "Research log" issue whose number is cached in the state dir (no
  pagination scans, no duplicate creation; single-tick execution removes
  the concurrency races). The pointer posts only after a successful archive
  — no dead links. Pre-feature history is adopted silently, browsable
  without backfill spam.
- The verify lens's rubric gains the code owner's aggregation standard
  (set closing yolo-jepa#16): a delta that clears the significance floor
  only as a MIXTURE of individually sub-floor tweaks is a finding — a
  publishable improvement needs an identifiable mechanism that clears the
  floor on its own. New `aggregation` category in the verify taxonomy.
- Hermes container mode: `HermesHarness` runs under apptainer like the other
  backends when an image is set — workspace and per-run home bound, the
  pinned hermes-agent clone read-only, the project venv and uv cache in the
  per-run home, key and uv vars via `APPTAINERENV_*` (never argv). With
  containment uniform, the panel gate admits `hermes` lenses: the shelled-
  judge rules (image required; the judge's OWN key, neither the author's nor
  the claude panel key) move into one shared helper covering codex and
  hermes, mirrored in the tick preflight; `AUTORESEARCH_PANEL_HERMES_KEY_FILE`
  + `REVIEW_HERMES_*` ride the .env allowlist, and the chain provisions the
  pinned clone (`scripts/install_hermes.sh`) when the panel names hermes.
- Wide first round, narrow convergence (docs/design/reviewer-infra.md): on
  PR open, the advisory review fans out three distinct-lens terra opinions
  (credentials & containment; the deployment chain end-to-end; test honesty)
  as emit-only sessions, and a SUMMARIZER role merges them into the one
  posted round — dedup, blocking first, lens attribution, and every rejected
  finding listed with its reason (never dropped silently). Label-triggered
  convergence rounds stay a single full-rubric session. Mechanically:
  `REVIEW_LENSES` + a `lens` brief seam, `summarizer_spec`,
  `review_summarize_cli` (passthrough when only one real opinion — a model
  session only when there is merging to do), a reusable
  `advisory-review-summarize.yml`, and `lens`/`post` inputs on the reusable
  reviewer workflow (defaults keep existing callers unchanged).
- Claude-on-Vertex (ADC) billing, config-driven: set
  `AUTORESEARCH_VERTEX_PROJECT` (+ optional `_REGION`, `_ADC` file) and every
  claude-backend session — author, panel judge, reviewer — authenticates to
  Vertex AI via Application Default Credentials instead of an Anthropic API
  key (the session env then carries no key at all; contained sessions get the
  ADC file bind-mounted read-only). One env owner (`harness.vertex_from_env`);
  unset the project to fall back to API-key billing instantly. Codex/hermes
  are unaffected — OpenAI models are not on GCP.
- The `submit` verb (research-loop-buildout.md Phase B; role-cli.md Phase 1):
  the author declares its candidate ready with `syscall submit` + `sleep` —
  the tree is SEALED, the gate's paired evals (and any sibling launches) run
  as jobs, and the review panel reads the credited claim. A clean pass
  publishes the sealed candidate as a PR directly; a failed gate or blocking
  findings wake the SAME session with the feedback and the author decides —
  revise and resubmit, run more experiments, or finish with an honest
  negative. A submit costs only the sleep it rides on (`sleep_k` bounds the
  rounds; no new dial).
- `resume_climb` (`orchestrator` module) — dispatcher phase 1, stage B part 2c,
  slice 1: the WAKE side of a dispatched candidate park, as a re-enterable
  function. It re-runs the post-session decision (`measure_and_decide`) over the
  committed shas the record persisted, WITHOUT re-running the session — the
  session's edits are already in `candidate_sha` and its write-up is now saved
  on the park (a new `report` field in the WAITING `stage`) so the wake can
  build the PR body and panel claim from it. The measurer reads the cached eval
  results and it returns the decision, or a measure is not done yet (the suite
  pairs after an improving candidate — "another round of experiments") and it
  re-parks by raising `ClimbParked`, same shape as the first pass. This is the
  seam the depth axis (docs/design/research-loop.md) grows from: slice 1 wakes
  the grader with the panel off; waking the AGENT with the result lands next.
  The wake-entry CLI + `WakeDispatcher` (delivery) are the following slices.
- `resume_run` (`climb` module) — dispatcher phase 1, stage B part 2c, slice
  1b: the wake-entry that rebuilds a parked climb's context from its record and
  drives `resume_climb`. It re-derives `measured_paths` from the COMMITTED
  `base..candidate` diff (the sealed candidate, never a live tree that may have
  drifted since the park), and handles the two exits that reuse existing
  machinery — a RE-PARK (a measure the wake just dispatched isn't done — the
  suite pairs an improving candidate fans out) re-persists the WAITING stage on
  the new afterany keeping the same snapshot; a NEGATIVE terminal drops the
  snapshot and ends the record; an IMPROVED terminal branches the sealed
  `candidate_sha` (never the live tree — the scope-checked diff carries only
  in-scope changes), folds the leaderboard update on top, pushes, opens the PR,
  and ends the run in-review. The mechanical moved-base merge the first pass
  does is deliberately NOT here (docs/design/research-loop.md, "the finish is
  agent-driven too"): a stale PR is a re-wake, not an orchestrator auto-merge.
  `WakeDispatcher` (the delivery that fires this on the eval jobs finishing) is
  the slice after.
- The wake delivery — dispatcher phase 1, stage B part 2c, slices 2a+2b: a
  `--resume RUN_ID` mode on the climb CLI (no session/api-key/panel — it rebuilds
  the dispatched measurer and calls `resume_run`), and `JobWakeDispatcher`, the
  production `WakeDispatcher` that submits a short CPU wake job running that CLI,
  depending on the run's eval jobs (`afterany`) so it fires when they finish (or
  immediately if already done). `tick.main` now selects the wake delivery behind
  an EXPLICIT on-switch (`_wake_dispatcher_from_env`, slice 2c): with
  `AUTORESEARCH_DISPATCH_WAKE` set AND the chain env complete, the waiting-run
  sweep runs LIVE with `JobWakeDispatcher`; otherwise it stays dry with the
  `LoggingDispatcher` — dispatched climbing lands DARK, and a half-configured
  environment fails safe to dry. With the switch on, the sweep delivers wakes: a
  single-job park wakes on its eval's terminal, a multi-job park on the deadline
  floor. The faster afterany wake submitted AT PARK (a wake the instant the eval
  jobs finish, not on the next sweep) is the remaining responsiveness follow-up.

- Dispatched measurement is now SELECTED per benchmark — dispatcher phase 1,
  stage B part 2c(ii), the switch that first makes a park fire. `live_climb`
  reads the benchmark's `eval_minutes` once and, when it exceeds the in-job
  runway (`should_dispatch`) and cluster coordinates are present, measures
  through a `DispatchedMeasurer` (each eval its own Slurm job) instead of the
  inline `LocalMeasurer`; otherwise nothing changes. The coordinates are a new
  `DispatchSettings` group (compute + image + account + partition) the climb
  CLI reads once from `--account`/`--partition`/`--image` (defaulting to the
  `AUTORESEARCH_*` chain env the tick already sets on the climb job); absent
  any of them, measurement stays inline regardless of the hint. On the
  dispatched path the climb skips the local baseline worktree (the eval jobs
  check out each sha themselves) and `snapshot` registers no live map. An
  expensive benchmark now parks its baseline before the session (PARK 1) and
  its candidate after (PARK 2). If the WAITING record fails to persist, the
  already-submitted eval jobs are cancelled rather than orphaned in the queue
  (nothing would ever wake them). The wake path that resumes from these parks
  is the next part.
- The climb PARK mechanics — dispatcher phase 1, stage B part 2c(i). When a
  measurer parks (`MeasurementPending`), `climb_once` raises `ClimbParked` at
  whichever point hibernated: `baseline` (before the session even runs — the
  wake will rerun it) or `candidate` (after it — the wake decides). `live_climb`
  catches it and writes a `WAITING` record carrying the re-entry `stage` (a new
  `RunRecord` field: committed shas, drawn seeds, the candidate snapshot ref,
  and the afterany set), keeps the candidate snapshot alive so the wake can read
  it (dropping every other), and ends — never an error. Selecting the dispatched
  backend for expensive evals (so parks actually fire) and the wake path that
  resumes from the record are the next parts.
- `LocalMeasurer` (`measure` module) — dispatcher phase 1, stage B part 2b(i):
  the inline `Measurer` backend, for cheap benchmarks and local runs where a
  dispatched job would cost more than the eval. It measures the worktrees the
  caller already has (`base_sha` -> pre-session tree, `candidate_sha` -> the
  session workspace), so it adds no checkout and no new trust surface — the
  same evaluator on the same worktrees the synchronous climb always used — and
  never parks. Caching turns on the worktree kind: `clean` checkouts (content
  == sha, e.g. the pristine baseline tree) are cached by identity, so the
  baseline measured for the brief is not re-measured in the gate; the `live`
  workspace (the candidate) is measured FRESH every call, because its content
  is not pinned by the sha (untracked files) and a revision changing only
  untracked content must not read a stale cached result. The second backend
  behind the `Measurer` seam `measure_and_decide` already targets; the inline
  wiring into `climb_once` landed in part 2b(ii), and `should_dispatch` picking
  the dispatched backend for expensive evals is next.

- `measure_and_decide` (`orchestrator` module) — dispatcher phase 1, stage B
  part 2a: the post-session decision extracted as a PURE function of committed
  shas and a `Measurer` seam (scope, then baseline/candidate paired measure,
  the improvement threshold, and the suite gate). No session and no git, so a
  wake reconstructs the same plan and reads cached results — the re-enterable
  core the resume path needs. Two `Measurer` backends will sit behind the one
  seam (inline for cheap benchmarks, the dispatched measurer for expensive
  ones), chosen per `eval_minutes`; the suite seed is now an input (drawn once,
  persisted) rather than drawn inline, which a resume could not reproduce.
  `climb_once`/`live_climb` are now wired onto it (inline backend); the
  dispatched backend + park/wake are the next part.
- The dispatched measurer (`measure` module) — dispatcher phase 1, stage B
  part 1: turns a climb's set of committed-tree measures into submit-all,
  PARK (`MeasurementPending` carrying the afterany wake dependency for the
  whole set), and on wake read-all-from-disk. Built on the eval primitive;
  the resumable unit is the measure-and-decide phase (a pure function of
  committed trees), so it re-runs idempotently after a process death — a
  completed measure returns instantly, a pending one re-parks. Selecting it for
  expensive evals (`should_dispatch`) and the park/wake path are the next part.
- The dispatched-eval primitive (`dispatch` module) — dispatcher phase 1,
  stage A per docs/design/dispatcher.md: temp-index tree snapshots (working
  index untouched, tree hash = the drift fingerprint), the orchestrator-
  authored eval job script (same jail as the in-job evaluator; the contract
  command never crosses shell quoting; stdout captured outside the
  containment into the run dir), result reading with the in-job error
  semantics, and the contract's `eval_minutes` hint (own ceiling, in-job
  below the threshold). Wiring into the climb transaction and the wake
  path is the next stage.
- The pre-PR verification panel (docs/design/orchestrator-verify.md) runs
  inside the climb job: after a candidate measures improved (and suite-gates
  clean), a panel of read-only lenses — integrity `verify` and code `review`,
  each on any backend — reads the claim over local pr-head/base worktrees.
  Blocking findings wake the same author session (data-fenced); the revision
  is fully re-measured and re-gated; one revision round after the initial
  read, then blocking-still-open opens a DRAFT PR with the findings on top
  and never arms auto-merge. Every PR carries the verification transcript;
  a lens with no verdict is recorded — silence is never endorsement. Enable
  with `--panel verify,review` (+ `--panel-key-file`, the verifier's own
  key). Round numbers now count per reviewer, so standing opinions no longer
  inflate each other's counters.
- autoresearch's own PRs now get a terra second opinion (openai/gpt-5.6-terra
  via hermes/OpenRouter) next to the Claude round — the first live user of the
  least-token split. Takes effect for PRs opened after this merges
  (`pull_request_target` runs the base branch's workflow).
- The advisory reusable (`advisory-review-agent.yml`) is now one workflow for
  every backend, always through the least-token split: a read-only session
  job runs the backend (claude default; hermes/OpenRouter; codex) and emits
  raw findings as an artifact; a separate posting job — no session —
  re-validates the envelope (right PR, bot-skip re-checked, sanitizing
  render) and posts with an opinion label. A second opinion is one more caller
  job with a different backend/model. Session cost and turns are logged at
  emit/post time. On private repos the session job carries a read-scoped
  token only; it becomes tokenless at the public flip.
- The hermes backend can run directly against the OpenAI API: the new
  `hermes_provider` workflow input (`openrouter` default | `openai`) seeds
  hermes's canonical `openai-api` provider and switches the key source to
  `openai_reviewer_key` — same token rate, no OpenRouter platform fee, and
  provider-native model ids (`gpt-5.6-terra`, no `openai/` prefix). Key
  injection stays one-key-per-session-tree across the provider split, and a
  typo'd provider posts a PR-visible skip stub like a typo'd backend.
- Every judge round now names its reviewer in the round stamp —
  ``reviewer `backend/model`​`` (e.g. `claude/claude-opus-5`, `hermes/<terra
  id>`) — on advisory rounds, second opinions (via the envelope), and
  verifier rounds alike, so multi-reviewer threads read unambiguously.
- Suite no-regression gate: contracts may declare `scope.shared` (shared code
  paths — encoder, world model, training loop). A solver diff touching one is
  only credited after every sibling benchmark is re-measured on both sides
  (paired seed); a sibling regressing beyond its own floor ends the run as
  `suite-regression`, an honest negative — including when the regression is
  found on the merged tree after the base moved (never an abort). Env-specific
  diffs still measure only their benchmark; the PR body carries the suite
  table. A shared path outside the allowed scope is dead config and fails at
  load. Benchmark names are now slug-shaped (they reach branch names and
  ledger keys). Follow-up pushes are not yet suite-gated (named gap).
- The reviewer can now run on three backends, selected by `REVIEW_BACKEND`
  (`claude` | `codex` | `hermes`) with per-backend keys
  (`ANTHROPIC_REVIEWER_KEY` | `OPENAI_REVIEWER_KEY` | `OPENROUTER_API_KEY`) and
  a backend-aware `model`. How read-only is enforced differs by backend, and
  that is a trust difference: claude uses a native read-only tool set
  (trusted); codex an OS sandbox (on GitHub-hosted, the Landlock sandbox via
  `REVIEW_CODEX_LEGACY_LANDLOCK`, since the default bwrap cannot init there);
  hermes an environmental boundary only (no shell, inert writes on an ephemeral
  runner) — experimental. On the auto path every backend now runs through the
  least-token split (see the consolidated reusable above), so no session sits
  next to a write token; the manual bench (`review-agent.yml`) remains the
  single-job informed-caveat path for experiments.
- Benchmarks can declare a relative cross-seed noise floor
  (`min_delta_rel`), a fraction of the recorded level, alongside or
  instead of the absolute `min_delta`. This is the right floor for an
  unbounded metric such as wall-clock timing, whose level drifts with
  hardware so a fixed absolute number goes stale. Both set means the
  more conservative applies.

- Persistent contract failure alarms on GitHub: after three consecutive
  ticks unable to load the target's `.autoresearch.yaml`, the tick opens
  one issue on the target repo with the loader's error (marker-deduped,
  survives state loss); the next successful load comments and closes it.
  A rejected contract silently idled every launch lane for 36 hours once
  — the only signal was a log line on the cluster.
- Steward follow-ups: comments on a steward PR resume the steward session
  with ITS key and ITS scope check, and pushed changes run the steward
  ruler (suite + sibling smoke-checks + re-measure) with an
  orchestrator-re-based ledger row — never the solver's improvement math.
  And in every follow-up wake, comments WITHOUT standing (verifier and
  advisory rounds) now ride along data-fenced as context — they still
  never trigger or steer, but the woken agent finally sees what "address
  the findings" refers to without a human relaying the text.

- Run endings talk back to the work order: when a run that started from an
  issue ends by PR merge, the issue gets a closing nudge (the claim stays
  held, so an open order queues nothing — closing is the human's call);
  a steward PR closed unmerged releases its claim right there with honest
  wording instead of the reconciliation pass calling a deliberate "no" a
  crash.

- The benchmark steward (`steward` module + tick lane): maintainer-filed
  work orders (issues labeled `autoresearch:steward`, standing-gated) run
  a session whose territory is the solver's INVERSE — the contract's new
  `steward.allowed` paths (env generators, eval harness, tests), with the
  solver's scope and the always-forbidden set blocked in code. Its ruler
  is validation, not improvement: the orchestrator runs the target's test
  suite contained, re-measures the named benchmark with the CURRENT
  solver, and writes the reset record rows from its own measurement.
  Steward PRs are bot-authored, so the verifier reads them adversarially;
  identity is `steward-01` with its own key
  (`AUTORESEARCH_STEWARD_KEY_FILE`; the lane stays off until
  provisioned).

- Display precision follows convention, not float repr (maintainer
  decision): human surfaces — PR tables, BENCHMARKS.md, the rewritten
  candidate row — render at the benchmark's `display_digits` (contract
  knob, 2–12 significant digits, default 6); full precision lives only in
  `results/leader.json`, and every comparison runs on full floats, so
  display can never hide or fake an improvement.
- Follow-up pushes rewrite the PR body's measured candidate row in place
  (the one mechanical, orchestrator-owned number that must never go
  stale), scoped to the preamble so report text with a lookalike row is
  untouched; the narrative is never rewritten — the Edit block points at
  the replies.

- The roles now read each other (both gaps found live on the first
  verifier exchange): the verifier's context includes the PR discussion —
  bounded, with its own prior rounds marked as its own findings to
  re-check — and a follow-up that pushes code appends an **Edit** addendum
  to the PR body, so the report frozen at publish is never mistaken for
  the current state.

- The verifier (`verifier`, `verifier_cli`, reusable workflow
  `verify.yml`): adversarial integrity reads of BOT-authored PRs — the
  advisory reviewer's mirror. Gaming lens (harness exploitation,
  ruler-fishing, leakage, overfitting, unsupported claims, measurement
  gaps) with the contract and the frozen ruler's source fetched from the
  BASE branch into context; findings tagged by category; a header stating
  a clean read does not certify the result; its own spend-capped key
  (`ANTHROPIC_VERIFIER_KEY`). The advisory workflow's interim
  bot-PR-on-label override is now opt-in (`review_bot_prs_on_label`,
  default false) for verifier-less self-hosters — with a verifier
  deployed, the label routes bot PRs to it.

- `docs/design/roles.md`: the one-page cast — every role (live, next, and
  designed) with its authority and its "may never" column, mermaid flow
  diagrams for the improvement pipeline and review routing, the
  collusion-separation table, and where state lives. architecture.md's
  stale three-line Roles section now points there.

- Design docs for the meta track: `docs/design/meta.md` (pilot-vs-meta
  taxonomy, two-tier GitHub simulator, battery + scorecard with paired
  repetitions, sim-only self-improvement, benchmark-steward role) and
  `docs/design/public-surface.md` (threat model for public target repos;
  the `pull_request_target` audit checklist that gates any public flip).

- Per-repo budget shaping: a contract's `budgets:` may now set
  `session_max_turns`, `session_minutes`, `climb_job_minutes`, and
  `followup_job_minutes`. Contracts are untrusted, so every value is
  clamped into orchestrator-side [floor, ceiling] bounds (`limits` module)
  with CEILING == DEFAULT — contracts are merged by target-repo
  maintainers, so the knobs shape strictly downward; raising a budget is
  orchestrator-side config — and the session is shrunk to fit inside its
  job. The tick fetches the contract
  once per cycle and threads the limits through all three launch lanes.
- Self-deadline: climbs arm a SIGALRM at walltime-minus-margin (default
  120s, floor 60s, `--deadline-margin-s`) raising into the ordinary
  containment — the only pre-kill warning on clusters that deliver no
  signals to job processes (measured on the cluster, 2026-08-08). The tick passes
  each climb its own walltime via `--job-minutes`.

- The advisory reviewer posts one comment PER ROUND (numbered, stamped
  with the reviewed head SHA) instead of editing a single thread: under
  review-until-quiet, humans must see each round — comment edits fire no
  notifications and bury prior rounds in edit history. The upsert guarded
  against synchronize-era spam; runs are now open- or label-triggered
  only.

- Killed climbs now reach a recorded ending: the record stores the climb's
  own Slurm job id and a new sweep pass ends `implementing` records whose
  job is terminal — Slurm truth plus grace, outage never reads as dead.
  Previously only crashes (Python exceptions) were contained; kills
  stranded the record forever. A SIGTERM handler also raises into the
  ordinary containment, but measurement (on the cluster, 2026-08-08) showed Slurm
  delivers no signal to job processes there — on such clusters the sweep
  and the self-deadline (below) are the real teardown paths; the handler
  covers direct kills and other sites.

- Adding the `autoresearch:review` label runs a review on bot-authored
  PRs: the labeling EVENT (re-request by removing and re-adding, same as
  on human PRs) is an explicit ask. Superseded within this release by the
  verifier (below): the label now routes bot PRs to the verifier, and the
  advisory-reviewer override became opt-in (`review_bot_prs_on_label`,
  default false) for verifier-less self-hosters. The opt-out label still
  wins over contradictory signals.

- Review-until-quiet merge gate documented (CONTRIBUTING, CLAUDE.md):
  development PRs iterate advisory-review rounds with a judged termination
  criterion — code PRs stop at no new medium+/behavior-affecting findings,
  docs/process PRs get one round with nits batched, and a 4-round hard cap
  escalates to the PI. Contributor docs also updated for the single
  consolidated `ci` check (stale five-check wording).

- Publish-time freshness: when the base branch moves during a climb, the
  run branch merges the fresh base (merge commit, never rebase), the claim
  is re-measured on the merged tree, and the leader check runs against the
  fresh ledger — before anything is pushed; both sides are measured in
  throwaway worktrees of commits (equivalent pristine environments; the
  shas pin content). A conflicting merge or an absorbed improvement ends
  the run honestly instead of opening an unmergeable or unverified PR, and
  a final base re-check before push narrows (not eliminates) the window.

- Improvement PRs arm GitHub auto-merge at publish (best-effort): the bot
  still never merges — arming hands the merge to the human approval that
  branch protection requires, so approving is the last human action needed.

- Disk preflight (`disk` module): quota exhaustion is invisible on some
  clusters until a write fails, so the tick and the climb now write-probe
  their storage (plus a statvfs early-warning threshold, `--min-free-gb`)
  before launching new work. A failed preflight turns the launch lanes off
  for the tick, surfaces in the heartbeat and the tick summary, and never
  kills the chain; the climb refuses to start and tells the issue. The
  chain script defaults `UV_CACHE_DIR` and `APPTAINER_CACHEDIR` under the
  state root so host-side caches never land in a constrained $HOME.

- Crash containment in live climbs: the run record is saved before any
  network or clone work, the claim block runs inside the contained region,
  and every ending step (record, report, issue post) degrades independently
  — a full disk cannot block the GitHub failure report, and a network
  failure cannot block the record. The tick summary line now reports the
  intake and self-initiated lanes.

- Self-initiated lane: when the requested lane claims nothing and no run is
  active, the tick launches a climb on the least-recently-attempted contract
  benchmark, within the weekly budget and a per-benchmark cooldown. The
  planning agent later replaces this picker with motivated, vetoable plans.

- The requested lane: maintainer issues on the target repo become runs. The
  tick claims at most one qualifying issue per cycle (standing-gated,
  single-benchmark-named, claim-marker deduped); the issue text enters the
  brief data-fenced, the PR says "Addresses #N", and the run report lands
  back on the issue thread.

- The tick now services in-review runs automatically: PR merge/close ends the
  run; new qualifying review comments submit a follow-up job that wakes the
  authoring session (lease-guarded; `followup_job_id` prevents duplicate
  queueing). The chain passes the PAT path to the tick for GitHub reads;
  agent sessions remain scrubbed by the harness allowlist.

- `autoresearch.followup`: the in-review path — PR merge/close ends the run;
  qualifying maintainer comments (author-association gate) resume the
  authoring session in its retained workspace, and the reply lands on the
  thread as the bot, with any code change scope-checked, drift-checked,
  re-measured, and pushed to the PR branch.

- `autoresearch.climb`: one live climb end to end — bot-auth clone, contract
  from the target tree, contained session + eval, full-scope commit veto,
  push, PR with orchestrator-measured numbers, durable run record and report.
  `create_pull` on the GitHub client.

- Phase 5 core: `orchestrator.climb_once` (single-benchmark climb with
  orchestrator-measured baseline/candidate — the agent's claim is never
  trusted) and Apptainer session containment in the harness
  (`container_image`: --containall with workspace + per-run-HOME binds only;
  the API key travels via APPTAINERENV_, never argv).

- Phase 4 loop plumbing: `compute` (Slurm submit/status/cancel behind an
  injectable runner; afterany wake jobs; query-failure ≠ job-gone),
  `runstate` (atomic run records, six endings, expiring wake leases with
  handoff), `tick` (pause sentinel, heartbeat, the five-layer fail-safe
  sweep), and the self-resubmitting chain script.

- `autoresearch.brief` (typed, bounded, replayable session briefs — the
  context-engineering artifact) and `autoresearch.harness` (backend seam;
  Claude Code adapter with scrubbed session env, timeouts, and key-redacted
  transcripts; fake adapter for tests) — phase 3.

- Deployment hardening for the reviewer: operational LLM errors map to
  `CompleterError` (an expected failure — never reds a target repo's CI),
  missing API key skips cleanly, and the reusable workflow accepts a read-only
  deploy key so private self-hosted copies work. README rewritten for external
  adopters.
- `autoresearch.contract_cli`: validate a `.autoresearch.yaml` locally and print
  what the agent would be allowed to do.
- `autoresearch.review` + reusable advisory-review workflow: constrained PR
  reviewer (never on bot PRs, opt-out label, one thread per PR, advisory header),
  Anthropic completer behind an injectable interface, `docs/install.md` for
  self-hosting (phase 2).
- `autoresearch.github`: REST client + git workspace behind a token-provider
  seam (GitHub App-ready), env-injected git auth, dry-run mode (phase 1).
- `autoresearch.contract`: schema + loader for `.autoresearch.yaml` with suite
  aggregates and hard-coded safety invariants (phase 1).
- Repository scaffold: package skeleton, CI gates (lint/types/test/lock/gitleaks),
  pre-commit hooks, governance docs, architecture design, roadmap.

### Changed

- CI and reusable-workflow Actions bumped to current majors: actions/checkout
  v7, astral-sh/setup-uv v10, upload-artifact v7, download-artifact v8. The
  single-name artifact downloads stay flat and the pattern download reads
  recursively, so the review split is unaffected; the node24 runtime is on the
  hosted runners.
- The tick reads its run records once per phase instead of once per service: a
  single snapshot after the mutation phase feeds the read services, and one
  feeds the board pass. About twelve full run-directory scans per tick become
  five, which matters under a large fleet (the 2026-09-03 disk pressure); the
  freshness guards that re-read a single record are unchanged.
- The maintenance scan gains an `architecture` lens: it proposes abstraction
  simplifications and missing extension points (a new backend, benchmark, or
  role should need zero kernel change), as decision-kind digest items.
- Helpers shared across kernel modules are public in their owning module:
  `brief.code_fence`, `brief.cap`, `attempt.target_clone_url`,
  `attempt.stage_launch_job_ids`, `orchestrator.metric_from_output`,
  `review_agent.emit_envelope` and `review_agent.pull_request` (formerly
  underscore-prefixed).
- Toolchain: ruff 0.16.6 (pre-commit rev to match), mypy 2.3.1, pydantic 2.13.5;
  gitleaks 8.30.1 in CI and pre-commit, the CI download verified against its
  release checksum; the CI and release jobs run on `ubuntu-24.04`.
- The deploy step no longer pulls `main` on its own: a deployment that relied
  on the PAT-gated pull sets `OUTERLOOP_AUTO_UPDATE=main` in its `.env`.
- Launches always queue. The two admission schemes tried this cycle — held
  launches released under `OUTERLOOP_MAX_LAUNCH_GPUS`, then refusing a sleep's
  launches while the account waited on a cap — are gone: the kernel keeps no
  line and never refuses a launch for queue reasons; Slurm does the waiting and
  the sweep treats a cap reason as a wait. A run that ends with launches still
  queued or running has them cancelled by the sweep. `squeue` rows on the board carry the
  pending reason and GRES.
- The board's queue is a card in the live strip, not a preformatted dump: a
  full-width table with running jobs first, state pills, elapsed time,
  partition (first of several, the rest counted, all on hover), and the
  owning agent in its color; long job names are cut with an ellipsis and
  shown whole on hover.
- The Claude author's key follows the same rule as Codex's: the file is
  `~/.config/outerloop/claude_key` and the setting `OUTERLOOP_CLAUDE_KEY_FILE`.
  The pre-rename `harness_key` file and `*_HARNESS_KEY_FILE` setting are still
  read (the new name wins when both exist), so an existing setup keeps working.
- `AUTORESEARCH_TARGET` is required for in-review servicing (follow-ups, wakes,
  the board). The kernel no longer falls back to the retired
  `agentic-learning-ai-lab/autoresearch-pilot` repo when it is unset; the tick
  logs the missing setting like any other.
- The test suite runs on all cores by default (pytest-xdist), about four times
  faster locally; `pytest --testmon` runs only the tests affected by your edits
  (pytest-testmon). Tier selection moved from `addopts` into `tests/conftest.py`
  (a `-m` in `addopts` disables testmon), and a `serial` tier holds the tests
  that inspect the process table: skipped while workers run, and `pytest -m
  serial` turns workers off, so the tier always runs alone (CI's second step).
- The kernel reads `OUTERLOOP_*` everywhere: every internal read, log line,
  chain script and test now uses the public names. The pre-rename
  `AUTORESEARCH_*` names are still accepted for one release, bridged at the
  process boundary, the `.env` file and the chain scripts, and will be
  dropped in the release after 0.1. The review footer names `outerloop`, and
  `outerloop --version` exists; `start`, `tick` and `init` describe themselves
  and every flag in `--help`.
- The on-disk and queue names follow the rename: the resident tick job is
  `outerloop-resident` (the per-cadence chain `outerloop-tick`), the local
  state root defaults to `~/.outerloop`, the default image path is
  `~/outerloop-images/agent-py312.sif`. `outerloop start` refuses while a
  pre-rename `autoresearch-resident` is queued or running, since Slurm's
  singleton serializes by name; cancel it first. An existing `~/.autoresearch`
  or `~/autoresearch-images/` is used while the new path does not exist. A
  chain-mode deployment (manual `tick_chain.sbatch`) must be stopped with
  `scancel --name autoresearch-tick` before deploying this version. Every
  honored pre-rename name (`~/.config/autoresearch/`, `.autoresearch.yaml`, the
  `.autoresearch` channel dir, the old root, image and job names) is dropped in
  the release after 0.1; the comment marker keeps recognizing old comments.
- No default bot login (#298). `OUTERLOOP_BOT_LOGIN` has no built-in value: the
  tick lists it as missing and does not service a target without it, and the
  follow-up CLI requires it. `init` records it on both auth paths, so a fresh
  setup always has one; a deployment set up before this must add the line.
- The install guide's identity step describes the GitHub App as the default
  (what `init` sets up) and the machine user with a fine-grained PAT as the
  fallback; the roadmap and architecture table record the same.
- The syscall channel dir in a workspace is now `.outerloop/` (the tool, the
  request/verdict ABI, `results/`, `reports/`). `.autoresearch/` is still honored:
  `syscall.channel_dir(workspace)` resolves the existing dir (new name first), so a
  run parked before the rename keeps its `.autoresearch/` channel and its resumed
  session — which only receives a short wake note, not a fresh brief — still finds
  the path it was told. Fresh runs install `.outerloop/`; the author-syscall
  pre-check refuses a target that ships either name.
- Configuration is now `OUTERLOOP_*` (`OUTERLOOP_TARGET`, `OUTERLOOP_ACCOUNT`, …):
  `outerloop init` writes these names and the docs use them. The pre-rename
  `AUTORESEARCH_*` names are still accepted everywhere: the `.env` reader and the
  chain's deploy take either spelling, and both the Python package (on import)
  and the chain scripts (at entry) bridge `OUTERLOOP_*` into the internal names.
- The operator config dir is now **`~/.config/outerloop/`** (`.env`, token or App
  file, role keys). `~/.config/autoresearch/` is still honored: the code and the
  chain's deploy resolve the new dir if present, else the pre-rename one, so a
  machine set up before the rename keeps working untouched; `outerloop init` on a
  fresh machine creates the new dir.
- Labels and body markers are now `outerloop:*` (`outerloop:review`,
  `outerloop:no-review`, `outerloop:steward`; `<!-- outerloop:advisory-review -->`
  and the other markers the kernel writes). The `autoresearch:*` forms are still
  **recognized** everywhere they are read (`markers.has_marker` / `has_label`), so
  existing labelled issues, PRs, and the kernel's own earlier comments keep working —
  a reviewer never duplicates a review it posted before the rename.
- The contract file is now **`.outerloop.yaml`** (docs, `contract_cli`, the
  author's brief). `.autoresearch.yaml` is still read: every read site — GitHub
  API, `git show <sha>:…`, working tree — goes through `find_contract`, which
  resolves whichever name the target has, new name first. No target has to
  rename anything to keep working, and neither name is ever a writable path.
- `AUTORESEARCH_PARTITION` is now **optional** — leave it unset and Slurm places
  jobs on its default partition. It also accepts a **comma-separated list**
  (`a,b` = "whichever frees up first"): the resident's knobs now ride the
  inherited environment (`sbatch --export=ALL`) instead of a comma-joined
  `--export=K=V,…` list, so a comma in a value no longer corrupts the delimiter.
- Renamed the Python package `autoresearch` → `outerloop` (and the console
  command `autoresearch` → `outerloop`) ahead of the public Outerloop release —
  `import outerloop`, `outerloop start`. Scoped to what is imported or executed
  (src, tests, scripts, workflows, pyproject); the `AUTORESEARCH_*` env vars, the
  `.autoresearch/` syscall channel, the `autoresearch:` labels/markers, and
  `docs/design` prose are intentionally unchanged here — those are
  deployment/ABI/branding conventions renamed in a separate coordinated pass.
- Relicensed from MIT to Apache-2.0 (added `LICENSE` and `NOTICE`) ahead of the
  public Outerloop release; copyright stays with the Agentic Learning AI Lab at NYU.
- The session's wake now pushes the author to keep going while budget remains
  instead of treating a single negative as a finished session. A negative or
  inconclusive result is framed as a step, not the finish line: while launches,
  sleeps, and GPU-hours remain, form the next hypothesis and launch again rather
  than concluding. (Persistent research lines removed the old use-it-or-lose-it
  pressure to go deep in one session; this restores it through the brief.)
- A candidate is now credited when its improvement equals the contract's
  `min_delta`, in both the paired gate and the follow-up re-measure; before,
  it had to beat the floor outright. Floor comparisons are made in exact
  decimal arithmetic on the values as written, so a 0.1 improvement clears
  a 0.1 floor and nothing short of the floor is credited.
- A follow-up's code change on a GPU benchmark is measured on the GPU lane as
  a dispatched job: the follow-up seals the change and parks, the tick polls
  the eval, and a later follow-up finishes on the sealed tree (ledger, push,
  comment, panel re-read). CPU benchmarks keep measuring inline. Placement
  comes from the contract's `gpus:`, never from the author
  (`docs/design/orchestrator-verify.md`, "Measuring a follow-up's change").
- The tick can run RESIDENT (`AUTORESEARCH_RESIDENT=1`, its own job name):
  one six-hour job that loops deploy → tick → sleep with a single
  `afterany:self` successor, so the chain needs four scheduling events a day
  instead of one per cadence (`docs/design/resident-tick.md`). The per-cadence
  chain drains itself once a resident job exists. The deploy step is shared
  (`scripts/tick_deploy.sh`).
- A blocking follow-up re-read wakes the author: the panel's findings are
  recorded on the run and the tick submits a follow-up for them like any
  other wake; the revision is re-measured and re-read, bounded by two rounds
  before the findings are left to a human.
- `AUTORESEARCH_BOT_LOGIN` names the login the kernel posts as; every role
  defaults to it (the bot account's name when unset), so a GitHub App cutover
  flips identity and credential together.
- A follow-up that pushes a re-measured code change now has the SAME
  verification panel re-read the new head, posted on the thread: a clean
  read under `merge: auto` re-blesses the pushed sha so the tick may arm the
  merge once GitHub reports the PR clean; blocking findings, a degraded read,
  a manual dial, or a panel that could not run leave the merge to a human,
  each named. Author follow-up jobs carry the climb's `--panel` and one
  read's walltime (`docs/design/orchestrator-verify.md`).
- A signature-clean base sync re-arms auto-merge when the merge dial is
  `auto` in BOTH the measured and merged worlds (auto at publish means the
  panel ran; auto now means the owner still wants it) — the clean sync
  restores exactly the freshness that withheld arming at publish. Any other
  combination still leaves the merge to a human.
- `AUTORESEARCH_COMPUTE=local` runs the whole loop without a cluster: jobs
  become synchronous subprocesses (`LocalCompute` at every seam), Slurm
  placement env is not required, park-time wake arming yields to the sweep,
  and `tick --loop` is the foreground chain. The zero-Slurm on-ramp and the
  serialized-monolith ablation are the same switch (`docs/design/onboarding.md`).
- The base-sync skip compares benchmark MEASUREMENT SIGNATURES — all
  benchmark fields except the pure workflow dials (lines, depth_k, sleep_k,
  display_digits) — instead of whole-model equality: the dials steer the
  loop, never what a measured number means. Live motivation: the
  `lines: true` flip sits inside the benchmark stanza, so the equality
  check refused the exact sync it was built for.
- A base sync whose merge changes only base-owned content pushes without a
  re-measure — the solver and eval surface are bit-for-bit what was measured,
  so the numbers stand (the topology rule, extended one rung). And the sync
  cursor now spends only on REMOTE progress: a merge that exists solely in
  the workspace (a withheld re-measure) leaves the head re-wakeable.
- A PR left BEHIND by a base move now wakes its author the way a conflicted
  one does: merge the base in (cleanly — no resolving), reconsider the
  conclusion, and the result is re-measured before pushing. Publish already
  declined to arm auto-merge on a stale claim; this closes the loop so the
  claim can become fresh again instead of sitting until a human notices.
- The kernel can authenticate as a GitHub App: set `AUTORESEARCH_GITHUB_APP_FILE`
  to a JSON config (`app_id`, `installation_id`, `private_key` path) and every
  role mints short-lived installation tokens instead of reading the bot PAT
  (`docs/design/github-app-auth.md`). Unset, the PAT path is unchanged.
  Redaction now also covers every installation token minted this process,
  including refreshes after a secrets tuple was captured. The signer needs the
  new `app-auth` extra (`cryptography`).
- Attempts start with the target's research memory: the newest reports from the `research-log` branch are inlined in the brief, the full archive is materialized in the channel, and `syscall reports` lists it (one line each) or prints full reports, several per call. Works across clusters: any kernel climbing the target reads the same branch.
- Every role can search and read the web (Claude: WebSearch/WebFetch; Codex: `--search`; hermes: the `web` and `search` toolsets) — literature and documentation are part of research.
- A park now submits its own wake job, which waits on the park's jobs and
  starts the moment they finish (previously: the next sweep, a grace
  window, and another sweep — about 30 minutes). The sweep remains the
  fallback, and it replaces a wake job Slurm can never start. A lease held
  by a live Slurm job is no longer reaped by age.
- The author brief is de-prescriptified (Mengye, "don't dictate the
  contract"; research-loop.md, author-directed): the Task's `expected_effect`
  and `done_criteria` shift from directives to ORIENTATION. The metric line is
  now a fact ("mean_tour_length (lower is better), currently 10.84" — or "no
  score recorded yet"), not a target; the finish is stated as the AUTHOR's
  call ("You decide when your result is worth publishing — a negative result
  reported clearly is a success"), with the gate/suite framed as how a claim
  is verified rather than a bar to clear. The gate itself is unchanged — it,
  never the brief, is the real bar; naming a target in the brief only invited
  optimizing that number. Rendered labels: "Metric:" / "Finishing:".

- Completed the climb->attempt vocabulary in the limits/contract surface:
  `climb_job_minutes`->`attempt_job_minutes` (contract budget field),
  `CLIMB_JOB_MINUTES_FLOOR`/`CLIMB_OVERHEAD_MINUTES`/`MAX_CLIMB_JOB_MINUTES`
  ->`ATTEMPT_*`, and the `EffectiveLimits` field + `_BOUNDS` key. The old
  contract field name is accepted as a TRANSITIONAL pydantic alias so the two
  live contracts (pilot, yolo-jepa) migrate at leisure; the alias drops once
  they have.
- Vocabulary: the author-role activity is an **attempt** (a type of run), the
  substrate stays **run**. `climb.py`→`attempt.py`, `climb_once`→
  `attempt_once`, `live_climb`→`live_attempt`, `resume_climb`→`resume_attempt`,
  `ClimbResult`→`AttemptResult`, `LiveClimbOutcome`→`AttemptOutcome`; the
  general-substrate names become `RunParked`/`RunConfig`, while `RunRecord`,
  `run_id`, `resume_run`, and park/wake are unchanged. The `-m
  autoresearch.attempt` CLI verb replaces `-m autoresearch.climb`. Deploy-safe:
  the renamed module and the tick's argv land together (the tick pulls at
  tick-start), a `load_record` shim maps a pre-rename record's `climb_job_id`
  to `run_job_id`, and the kill-stamp reader honors a legacy
  `climb-terminal-seen` — so an in-flight run started before the rename still
  wakes and ends correctly.
- One publish — the sealed candidate sha, everywhere. `live_climb`'s inline
  publish (workspace commit + drift fingerprints + the moved-base
  merge/re-measure machinery) is retired: every improved run now branches the
  SEALED `candidate_sha` and layers only the ledger commit on top, exactly as
  the wake publish always has. With every gate eval running on a fresh
  checkout of its sealed sha (the compute unification), eval-time workspace
  drift is structurally impossible, so the fingerprint forensics guarded
  nothing. A base branch that moves during a climb is no longer merged and
  re-measured by the orchestrator — the PR opens against the moved base as-is
  and review handles staleness, the wake path's long-standing stance
  (docs/design/research-loop.md: a stale PR is a re-wake, not an auto-merge).

- One compute interface, one measurer (`SlurmCompute` vs `LocalCompute` —
  Mengye's framing): `LocalCompute` runs the identical eval-job scripts as
  synchronous subprocesses in the current allocation, so `DispatchedMeasurer`
  is now the ONLY measurer — on the cluster its jobs park the climb, locally
  every job is done when checked and nothing parks. `LocalMeasurer` (the
  inline special case that measured candidates in the LIVE workspace and
  needed a separate baseline worktree) is deleted; every gate eval now runs
  on a fresh checkout of its sealed sha, so eval-time workspace drift is
  structurally impossible. The job script gains a bare mode (no image):
  the command runs in the throwaway tree under an env-scrubbed `env -i`,
  mirroring the uncontained evaluator it replaces. A future cloud/GPU-rental
  backend is one more implementation of the same six verbs.

- Author syscalls are CONTRACT-DRIVEN and on by default: the launch/sleep/
  submit tool arms whenever the deployment can deliver it (dispatch coords +
  a resumable backend) and the benchmark has not opted out. `depth_k: 0` is
  the per-benchmark opt-out; defaults are now generous (`depth_k` 10, bounds
  [0, 16]; `sleep_k` 20, bounds [1, 32]) — aggregate spend stays bounded by
  the contract's `runs_per_week` plus the per-session walltime/turn caps.
- We credit **beating your own baseline**, not only beating the recorded best
  (docs/design/research-loop.md, "two kinds of win"). The first-pass climb no
  longer hard-fails a candidate that improves over `base_sha` by the gate's
  threshold but does not beat the ledger's recorded best — that clean composable
  win now opens a PR (a human, later a planner, judges). The `NoiseFloored`
  ending and the recorded-best/stale-clone abort are removed; the gate
  (`measure_and_decide`) still requires candidate to beat `base_sha` on paired
  seeds, and the ledger's `best` still only advances on a genuine improvement
  (SOTA stays tracked, just not required). The dispatched wake matches: when the
  ledger does not move, it pushes the sealed candidate with no leaderboard commit
  on top (this also fixes an empty-commit abort the reviewer caught).
- A dispatched climb now has ONE park, not two. The pre-session baseline
  measurement is dropped: `climb_once` no longer measures `base_sha` before the
  session (and never raises a `phase="baseline"` park). The baseline is measured
  by the GATE (`measure_and_decide`, `base_sha` vs `candidate_sha`) after the
  session, and the brief's reference number comes from the ledger's last-known
  best (`brief_baseline`, `None` on a benchmark's first run) — so the agent
  still sees "improve from ~X" without a dispatched pre-pass. This removes the
  baseline-wake path entirely (a dispatched climb only ever candidate-parks),
  and matches what `dispatcher.md`'s resume seam already specified (the seam is
  after the session). Tradeoff: a broken eval command now costs a session before
  it surfaces in the gate, instead of failing fast pre-session. `resume_run`
  guards that every park it wakes is a candidate park.
- `climb_once` now measures through the `Measurer` seam — dispatcher phase 1,
  stage B part 2b(ii). Its synchronous baseline/candidate/suite evals are
  replaced by one `measure_and_decide` call over committed shas; it takes a
  `measurer` + `base_sha` + a `snapshot()` callback (all git stays in the
  caller, `climb.py`, which builds a `LocalMeasurer`, snapshots each candidate,
  and drops the snapshot refs when the climb ends) instead of an `evaluator` +
  `baseline_workspace`. Same decisions and same panel loop; the eval sequence
  is nearly identical, with two deliberate improvements from the clean/live
  split: the baseline (a clean tree) is cached after the brief so the gate does
  not re-measure it, and on a panel revision the sibling BASELINES are no longer
  re-measured either (they too are the stable clean tree) — only the candidate
  and sibling-candidate sides re-run. The `suite_seed` is also drawn once up
  front (persisted-shape, for a wake to reproduce) instead of inside the loop.
  This is the seam that lets a later PR swap in the dispatched backend for
  expensive evals. Also: `LocalMeasurer` now names the failing measure in its
  `EvalError` (matching the dispatched backend), and the removed "no pristine
  baseline workspace" branch is gone (baseline is always a committed sha now,
  so the suite gate can always measure siblings).
- The verify lens's severity rubric now states that a claim contradicted by
  the PR's own evidence is an integrity defect and grades blocking, even
  when the measured delta is real — from the first live panel run, where
  convergent findings of exactly that shape were graded advisory and the PR
  shipped ready instead of draft.
- The tick now flips the pre-PR panel ON for every climb job it submits
  (`--panel verify,review` at both submission sites). `AUTORESEARCH_PANEL=""`
  is the operator off-switch; `AUTORESEARCH_PANEL_KEY_FILE` overrides the
  verifier-key path. The tick preflights the whole panel config BEFORE
  claiming an intake issue or submitting a climb — lens grammar and backend
  (via the shared `parse_lenses`), the key file with the climb's own
  acceptance rules (absolute path, exists, mode 600, non-empty), and role
  separation (the panel key must not be the author key) — so a misconfigured
  panel stays loud (tick error every pass) but never strands a claimed issue
  behind a climb that dies at startup. The panel's walltime is orchestrator
  overhead: the tick ADDS an allowance for it to the contract-clamped job
  budget (a contract can never raise orchestrator spend, so it cannot be
  asked to fund our own gate), clamped at the job partition's MaxTime —
  sbatch rejects longer requests outright. Work jobs can ride a longer
  partition than the tick chain: `AUTORESEARCH_JOB_PARTITION` (e.g. cpu48)
  with `AUTORESEARCH_MAX_JOB_MINUTES` raising the cap in lockstep (code
  ceiling 10h until the stranded window is spec-aware — named gap). A
  residual overrun still fails safe via the self-deadline.
- All five roles now run on the role-runner: `author_spec`/`followup_spec`/
  `steward_spec` (roles.py) join the judges' specs as the manifests,
  `climb_once`/`respond_once`/`live_steward` dispatch through `run_role`, and
  the CLIs build their harness from the spec (`build_editor_harness`, one
  builder for all editing roles), so the session budget and tool set have
  one source. The follow-up runs under the resuming role's key and scope
  (author or steward, from the record and contract); the steward's spec
  carries its own territory (`contract.steward.allowed`). Behavior
  unchanged. The session-dispatch half of the driver collapse is complete;
  briefs/skills as app config is the remaining consolidation.
- The verifier can now run as an agent session over TWO read-only checkouts:
  the PR head (the change under review) and the base branch (the trusted
  contract and ruler — all ruler reads are directed there, never at the PR).
  Same constitution as the one-call verifier it will replace: bot PRs only,
  advisory, silence is never endorsement. The completer verifier stays the
  live default until the caller workflows swap.
- Agent judge sessions are hardened against instruction smuggling: the Claude
  CLI runs with `--bare` (no hooks, no CLAUDE.md auto-discovery, key-only
  auth), and the CLIs rename instruction-bearing files (`CLAUDE.md`,
  `AGENTS.md`, `.claude/`, `.mcp.json`) inside the untrusted checkout before
  any session starts, so PR content can be read as data but never loaded as
  instructions.
- The advisory reviewer now runs as an agent session that reads the PR head
  (read-only — no execute), instead of a single model call over the diff. It
  investigates the surrounding code, callers, and tests, so it finds defects a
  diff-only pass cannot. It runs on the same triggers (PR open/reopen and the
  `autoresearch:review` label), keeps the same fork gate (same-repo PRs only),
  and never executes PR code. The reusable workflow is
  `advisory-review-agent.yml`; the completer reusable remains until the other
  lab repos migrate, then it is removed. Backends are pluggable (claude on
  GitHub-hosted runners; codex on a namespace-capable host).
- Review findings carry a `kind` — change, suggestion, question, or note —
  saying what the reader is asked to do, separate from whether the finding
  gates the merge. Placement follows it: actionable findings (a blocking
  defect, a change, or a suggestion) anchor inline on their line; questions
  and notes stay in the compact body list so local FYIs do not flood the
  diff. Suggestions are marked as optional.
- Reviews are shorter and lead with a verdict. Every advisory and
  verification round now opens with one line — blocking vs advisory
  counts — then shows blocking findings in full and the rest as a
  compact list. Findings carry a `blocking` flag; only blocking ones
  should gate a merge or trigger another round. The review bar is
  "materially sound", not "no finding survives".
- Every model role (reviewer, verifier, author, steward) writes in plain
  simple technical English, from one shared style instruction.
- Every flight has a snapshot: submitted jobs (climbs, stewardships,
  intake, follow-ups) run from a detached worktree of the checkout as
  it was at submit time instead of the shared checkout the deploy step
  resets every tick — no more code swaps under queued jobs, and crashed
  flights leave their exact tree for forensics. Expired flights are
  reaped after 24 h; snapshot failure falls back to the shared checkout.

- The advisory reviewer posts human PRs as a GitHub review: findings
  anchored to diff lines become resolvable inline threads (auto-marked
  outdated on push), the marker/header/notes and any un-anchorable
  findings stay in the review body, and the event is hard-coded COMMENT
  — the client cannot approve or request changes. Explicit rounds on
  bot PRs remain issue comments so they can ride into follow-up wakes;
  round numbering spans both styles. REVIEW_INLINE=false restores the
  single-comment style.
- Ledger numbers on resampled pools are re-derivable and noise-honest
  (verifier finding on the first reach re-base): a benchmark declaring
  `seed_env` gets one orchestrator-drawn seed per measurement pass,
  injected into BOTH sides of every comparison (paired) and recorded as
  `run_seed` in results/leader.json — by the climb, the steward re-base,
  and both follow-up re-measure paths. A new `min_delta` contract knob
  (absolute units) sets the cross-seed noise floor: candidates that beat
  the recorded best by less end as honest negative results ("within the
  noise floor"), not PRs and not aborts.

- API outages are contained instead of billed to runs: a session the
  model API refuses (credit balance, usage/spend limit, auth,
  throttling) ends the run `stuck` with the refusal named, releases a
  steward claim without counting it toward the attempt cap, refunds the
  follow-up wake attempt, and stamps a latch that pauses all
  that role's session-spawning lanes (per-role latches: a dead steward
  key never idles the solver lanes) for a 45-minute cooldown — 5 minutes
  for transient throttling — so one canary per hour re-probes instead of
  every lane burning retries each tick. Persistent refusals escalate:
  after 5 outage releases a work order waits for a human. The
  advisory reviewer and verifier post a skip stub on the PR thread
  (own marker; never counts as a round, never rides as wake context)
  when the model API refuses their round, so a missing review is
  visible on the thread rather than only in the Actions tab.

- Session budgets raised (60/60/90/60 → 120-turn sessions, 90-minute
  session walltime, 120-minute climb jobs, 90-minute follow-up jobs):
  the first steward work order to BUILD an environment burned its full
  60-turn budget mid-work — budgets sized for solver tweaks starve
  construction work. Ceilings still equal defaults, so contracts shape
  spend strictly downward.

- A session that runs out of turns or walltime now ends as
  budget-exhausted — one of the six honest deaths — instead of an
  error, and every surface a human reads carries the real cause: the
  record's ending note, the run report, the work-order comment ("ran
  out of its session budget (error_max_turns: Reached maximum number
  of turns (120))"), where before all three said `ValueError: steward
  session error: tool_use`.

- Review and verification comments read like a colleague, not a legal
  notice (maintainer feedback): one calm italic header line per role, and
  findings rendered as prose paragraphs with the reference at the end
  instead of bullet fragments. The mechanical guard against forged
  endorsements (approval-language redaction) is unchanged.

- CI consolidated to one job (`ci`) — GitHub bills per job rounded up to a
  minute, so five short jobs cost 5x. The advisory review now runs on PR open
  and on the `autoresearch:review` label, not on every push.

- **Breaking**: the review CLI reads `ANTHROPIC_REVIEWER_KEY`, no longer
  `ANTHROPIC_API_KEY` (role-named credentials; the harness gets its own key).
  Reusable-workflow callers are unaffected. Direct invokers must export the
  new name — with the old one the reviewer skips cleanly but silently.
- The reviewer now sees today's date, repo/PR metadata, and bounded
  head-revision contents of changed files, and its prompt demands
  evidence-based findings (fixes a live false positive that flagged a correct
  date as a typo).

### Removed

- The review-path hermes CACHE machinery, wholesale (provision job, shared
  hermes-provision workflow, restore/save steps, callers' actions:write
  ceilings). The evidence was all one way: no cache entry ever committed
  (pull_request_target runs appear cache-write-blocked regardless of
  token permissions — the "unable to reserve" message masks it), and the
  machinery caused two review outages in one night (cross-repo `./`
  resolution; a hard-coded @main nested reference running mutable
  privileged code under pinned callers — terra #164). What it optimized
  is a 5-7s runner-side anonymous clone that backoff-retry already made
  reliable across the 5-lens fan-out (two live wide rounds). Sessions
  keep the sha-verified clone with retries — the proven path. If clone
  cost ever matters again, provision the cache from a scheduled (non-PR)
  workflow per repo, which is the only event class that can write it.
- Audit kill-list: `Compute.submit_after` (no production caller — wake jobs
  build their `afterany` dependency directly), the never-populated
  `RunRecord.wake_job_id` field (old records still load; unknown keys are
  ignored), and orphaned test scaffolding (`QueueEvaluator` in test_climb).

- The `autoresearch.climb` compat shim (added in #156 for jobs queued before
  the climb->attempt rename): its window — jobs submitted pre-rename still
  pending in Slurm — closed within a day of the deploy (climbs cap at 6h and
  the tick drains every 15 min). `-m autoresearch.attempt` is the only entry.
  Same class: the tick's legacy `climb-terminal-seen` kill-stamp fallback
  (its window was one in-flight KillWait grace across the deploy).
- The transitional dark-launch scaffolding around author syscalls, now that
  the substrate is live-validated: the `AUTORESEARCH_AUTHOR_SYSCALLS` env
  flag, the `climb --author-syscalls` one-off switch, and the dead
  `AUTHOR_SLEEP_WAKE_READY` constant. Enablement lives in the contract, where
  a per-benchmark knob belongs.
- The orchestrator-driven panel-revision loop, retired in favor of
  author-driven revision via `submit` (buildout Phase B invariant: the swap
  lands in one PR). `panel_revisions` / `--panel-revisions`, the
  `_panel_revise_policy` composition seam, and the candidate wake's
  `_do_revise` re-entry are deleted. A plain finish (no submit) still runs
  the same gate and panel, but blocking findings now always open a DRAFT PR
  for a human — they no longer re-enter the author by kernel policy.

- `climb --author-syscalls` — a one-off switch to arm the author launch/sleep
  syscalls for a SINGLE climb (equivalent to `AUTORESEARCH_AUTHOR_SYSCALLS=1`,
  ORed with it, but scoped to the run so a live validation need not arm the
  whole tick). The benchmark must also declare `depth_k>1`. This is the
  enablement seam for validating the (still-dark) author sleep/wake substrate
  end-to-end on a real cluster before it goes live.

- Interchangeable backends — one harness construction for every role
  (docs/design/role-cli.md, "the harness unification"). `build_harness`
  (role_runner.py) replaces `build_editor_harness` and
  `build_reviewer_harness`: claude maps `spec.tools` to native flags (judges
  run `--bare` — an untrusted checkout must never load as instructions); codex
  runs `--sandbox danger-full-access` uniformly (its own sandbox needs
  bubblewrap — the boundary is the deployment's container or ephemeral runner,
  plus the tokenless split); hermes derives its toolsets from the spec and is
  a first-class backend (the manual-bench-only caveat is gone). Judges are
  executing roles now: they hold `Bash` and record their verdict by RUNNING
  the syscall tool (`finding` / `conclude`) — the reviewer/verifier briefs
  instruct exactly that, and roles differ by prompt, verbs, and output
  handling, never by a bespoke tool posture. A judge IS a role with an
  `output_schema`, so the redundant `RoleSpec.verdict_tool` flag is removed
  (`run_role` gates the verdict path on the schema), and the
  parse-a-final-message-and-repair path is deleted — `read_verdict` on the
  committed syscall channel is the one way a verdict reaches the kernel.

  Because judges now hold a shell, the verifier adopts the reviewer's existing
  tokenless split: its session job runs read-only and emits the verdict to an
  artifact (`VERIFY_EMIT_FILE`), and a separate write-token job
  (`verify_post_cli`) posts it — so a prompt-injected judge has no write
  credential to lift via /proc. The reviewer already worked this way.

- Hermes headless resume (`supports_resume = True`) — a headless CLI "resumes"
  by restarting with its prior context restored (all `claude --resume` /
  `codex exec resume` do), and hermes reads its brief from a file, so resume
  rehydrates the prior conversation INTO the next brief. `HermesHarness` keeps
  its own linear transcript (the message it sent + the assistant reply it
  parsed) in the per-run home, mints a session id on a fresh run, and prepends
  the rendered transcript on resume — so a resumed hermes session physically
  cannot start context-blind (the reason the old refusal existed). A resume whose
  transcript is missing is a hard error (`resume-unavailable`), never a blind
  fresh start; the transcript is read/written with the existing symlink-refusing
  helpers (the per-run home is session-writable). Hermes now revises/wakes like
  the other backends — a step toward fully interchangeable harnesses.

- One syscall surface — a verdict is a syscall TYPE, not a second tool
  (docs/design/role-cli.md). Every role talks to the kernel through ONE tool
  (`.autoresearch/syscall`); the kernel dispatches by type. The author's `sleep`
  (`type: "sleep"`) parks and wakes; the judge's `conclude` (`type: "verdict"`)
  is its `exit()`, carrying findings. `syscall_cli.py` gains the judge verbs
  (`finding` / `conclude`) alongside the author's (`launch` / `note` / `sleep`);
  `syscall.py` gains `read_verdict` (authoritative: size-capped, every field
  checked, typed) beside `read_request`, and `install_tool` now force-owns the
  `.autoresearch/` channel (a judge's checkout is untrusted — a pre-planted
  symlink or a forged `syscall.json` must not survive). `RoleSpec.verdict_tool`
  declares a judge emits via the tool instead of a final JSON message (requires
  an `output_schema`); `run_role` gates on that flag alone — like every other
  capability, the deployment builds the harness to match the role (a judge that
  emits via the tool runs a shell in the jail, same as an author) — installs the
  tool before the session and reads the committed verdict AFTER, no
  parse-and-repair loop. A spec without the flag uses the parse path, unchanged.
  No spec sets `verdict_tool` yet, so this changes no live behavior. Replaces the
  standalone `verdict.py` / `verdict_cli.py` (`.verdict/verdict`), which are
  removed. Follow-up unifies the judge and author harness setup so judges run a
  shell in the jail (differing only by system prompt), flips `verdict_tool` on,
  and deletes the judge parse-and-repair path.

- Author syscalls, part 2 — the WAKE (research-loop-buildout.md Phase A is
  complete; `AUTHOR_SLEEP_WAKE_READY` is flipped, so setting
  `AUTORESEARCH_AUTHOR_SYSCALLS` now enables the whole loop end to end):
  `resume_run` services `author-sleep` parks — each launch's job output (exit
  code, stdout/stderr tails) and its declared artifacts are delivered into the
  sandbox (`.autoresearch/results/<name>/`), and the SAME session is resumed
  through the climb's resume-entry with the results data-fenced, the author's
  own note echoed back, and the remaining budgets. The woken session may launch
  again (a fresh author-sleep park, counts advanced) or finish — its gate
  measures through the dispatched backend and parks the run as a CANDIDATE,
  which the existing wake path (panel, sealed-sha publish) decides. A wake that
  cannot resume (no author harness / no session id / a no-resume backend) ends
  the run with a named `session-error`, never a stuck WAITING loop. The brief
  now advertises the launch/sleep tool (with this run's budgets) exactly when
  it is wired, and the wake CLI builds the author harness for author-sleep
  parks even when no panel is configured.

- Author syscalls, part 1 — the SLEEP side (docs/design/research-loop-buildout.md,
  Phase A; fully dark: enabling needs BOTH `AUTORESEARCH_AUTHOR_SYSCALLS` and the
  part-2 wake, which flips `AUTHOR_SLEEP_WAKE_READY` — arming the flag alone
  logs a warning and changes nothing): an enabled author
  can end its session having written `.autoresearch/syscall.json` — launches to
  run outside the sandbox (each a jailed Slurm job on a sealed snapshot of its
  tree, stdout/stderr + declared artifact files captured for the wake) plus a
  note to itself — and the climb parks as `author-sleep` instead of measuring.
  Budgets are three independent generous counts: launches (`depth_k`), sleeps
  (new per-benchmark `sleep_k`, default 4, bounded `[1, 16]`), submits later
  (Phase B). An over-budget ask wakes the same session once with a refusal;
  a malformed request errs loudly; the `.autoresearch/` channel is excluded
  from diffs/scope/drift via `.git/info/exclude`. The author's INTERFACE is a
  tool (`python .autoresearch/syscall launch ... -- <cmd>`; `... sleep`),
  installed into the sandbox — the JSON is an internal ABI it commits, with
  in-session validation so bad args fail immediately, not as a burned sleep.
  The wake side (deliver results, resume the session through the climb's
  resume-entry) is part 2.

- Per-benchmark depth budget `depth_k` on the contract's benchmark
  (docs/design/research-loop.md, "one syscall, author-directed"): how many
  external experiment jobs the author may launch within one attempt — a
  generous meter on the author's own experimentation, not a loop the kernel
  drives. Defaults to `1` (today's one-shot), bounded `[1, 8]`. This is the
  declared knob; the launch/sleep syscalls that consume it land next
  (research-loop-buildout.md, Phase A).

- Alternative AUTHOR backend: `climb --author-backend codex` runs the editing
  role on the OpenAI Codex CLI instead of Claude, to try a cheaper author (e.g.
  `--model gpt-5.6-terra`). It runs **contained** — `codex login` and `codex
  exec` both inside `apptainer exec --containall --cleanenv` (shared bound
  `--home` for auth.json). codex runs `--sandbox danger-full-access` and relies
  on apptainer as the boundary (codex's own sandbox needs bubblewrap, absent in
  the image) — the same single-boundary posture as the Claude author. The
  host codex binary is bind-mounted read-only into the container (`--codex-bin`,
  like `--claude-bin`) so the image stays codex-free and codex updates by
  swapping one host binary. `--image` and a non-claude `--model` are required
  (guarded early); `--codex-config KEY=VALUE` passes host-specific codex config.
  Headless session resume is validated on codex-cli 0.130.0 (`supports_resume=True`):
  a contained `codex exec resume <thread_id>` recalled prior-turn context, so a
  blocking panel finding WAKES codex to revise like Claude. `codex exec resume`
  takes neither `--sandbox` nor `--cd`: it inherits the recorded session's sandbox
  (a resumed read-only reviewer stays read-only — verified) and cwd; the author
  adds `--dangerously-bypass-approvals-and-sandbox` to also skip approvals. The
  read-only codex/hermes reviewer path is unchanged. (Needs codex on the host.)

- Deploy plumbing for the config-driven author: `scripts/install_codex.sh`
  idempotently installs the harness-verified codex binary (0.130.0) on the host
  (fast path is a local `codex --version`; only downloads on a version
  mismatch/missing binary), and `tick_chain.sbatch` now sources
  `~/.config/autoresearch/.env` each tick and runs the install best-effort when
  `AUTORESEARCH_AUTHOR_BACKEND=codex`. So enabling codex on the live loop is a
  `.env` edit (no chain restart) plus provisioning the codex key file — nothing
  in the chain breaks if either is absent.

- Config-driven author selection: the author backend is now a CONFIG choice the
  role runners resolve themselves, not something the tick threads per lane. The
  `climb` and `followup` CLIs default `--author-backend`/`--model`/`--codex-bin`
  from `AUTORESEARCH_AUTHOR_BACKEND`/`_MODEL` and `AUTORESEARCH_CODEX_BIN` (same
  env-default pattern already used for `--image`/`--account`/`--partition`), and
  the author key resolves PER BACKEND — `AUTORESEARCH_HARNESS_KEY_FILE` for
  claude, `AUTORESEARCH_CODEX_KEY_FILE` for codex — with the two keys COEXISTING
  on disk (`resolve_author_key_file`). So flipping the fleet is a one-line env
  change, not a key swap, and no in-flight run breaks. The tick no longer threads
  the author backend or key into the climb/intake/wake/follow-up jobs — a new
  author backend needs ZERO tick change (only the steward keeps its own explicit
  key, a distinct role). A run's full author identity — `(backend, model,
  key-file path)` — is persisted on its record, so a wake or follow-up reproduces
  that run's OWN author, model, and key, never the current fleet default (a legacy
  record with no backend is treated as claude, not the fleet's; an explicit
  `--key-file` survives resume). A mid-flight fleet flip therefore never resumes a
  run on the wrong backend, pairs a codex backend with a claude model, or reaches
  for the wrong key. The tick preflights the fleet author config (a codex backend
  needs a non-claude model + image) before self-initiated submits or intake
  claims, so a misconfig never strands a claimed issue. The codex author is validated on the EFFECTIVE
  author per path (fresh args vs the parked run's persisted pair), so the check
  never judges a fleet backend against a run's model.

- Tick coalescing: under partition congestion, queued ticks bunch up and become
  eligible together (the singleton dependency serializes them), so they would
  run back-to-back and redundantly re-sweep. A tick now no-ops if another tick
  *completed its work* within `AUTORESEARCH_MIN_TICK_MINUTES`. The window is
  cadence-aware: both the default and any explicit value are capped at half of
  `AUTORESEARCH_CADENCE_MIN` (the default additionally capped at 10 min, the
  ceiling at 60 min), so it can never reach the cadence and swallow normal ticks
  — a short cadence scales it down; 0 disables; non-finite/corrupt inputs fall
  back safely. The guard keys on a work-completion marker written at a tick's END
  (at real completion time), not the start-of-tick heartbeat, so a tick that
  crashes mid-work never suppresses the next (recovery) tick; the heartbeat is
  still written so the watchdog stays fed; a corrupt marker file degrades to "no
  marker" rather than crashing the tick. Only late-bunched pile-ups fall inside
  the window; on-cadence ticks are untouched. (Partition routing for the heavy
  climb/eval jobs already exists — `AUTORESEARCH_JOB_PARTITION`.)

- The dispatched-wake on-switch can now be armed with a `<root>/DISPATCH_WAKE`
  sentinel file, mirroring the `PAUSE` sentinel — an operator arms/disarms with
  a `touch`/`rm`, no tick-chain restart or env-var surgery on a live chain. The
  `AUTORESEARCH_DISPATCH_WAKE` env var still works too (either arms it); a
  half-configured chain env still fails safe to the dry `LoggingDispatcher`.

- The improved-wake publish is now idempotent across a crash mid-open. A wake
  that opened the PR but died before recording it left the run WAITING; the
  re-wake would re-push non-fast-forward and open a duplicate (or record ABORTED
  over a live PR). Now `resume_run` first asks `find_open_pull_for_head` (new
  `GitHubClient` method, `GET /pulls?head=…&state=open`) and, if a PR is already
  open for the run's head, reconciles the record to `in-review` on that PR —
  no re-push, no duplicate. This is the last dispatcher activation-blocker; the
  path can now be turned on (`AUTORESEARCH_DISPATCH_WAKE`).

- Panel-on-wake, slice 2 — the first depth-axis build (docs/design/research-loop.md,
  "wake the agent with evidence"): a BLOCKING panel finding on a dispatched
  improvement now WAKES THE AGENT to revise instead of drafting. `resume_run`
  re-runs the author session with the findings (`run_role` over the checked-out
  candidate), re-snapshots the revised tree, and re-measures through the
  dispatched measurer — which re-parks, so the NEXT wake runs the panel again.
  Each revision is one park/wake cycle; `panel_reads` persists in the stage and
  bounds the loop at `panel_revisions`, after which a still-blocking finding
  DRAFTs for a human. The revision keeps the new candidate snapshot and drops
  the superseded one; a revision that goes out of scope (or otherwise fails the
  gate) ends the run. The `--resume` CLI builds the editor harness (author key)
  and `JobWakeDispatcher` forwards `--key-file`/`--max-turns` + sizes the wake
  walltime for the revision session (`_wake_panel_minutes`). A revision session
  that cannot run falls back to a DRAFT — the improvement is real, just
  unrevised.

- Panel-on-wake, slice 1 — a dispatched improvement now runs the SAME pre-PR
  verification panel as an inline climb (docs/design/orchestrator-verify.md), so
  it is not published unverified. `resume_run` runs the read-only lenses over
  `base_sha` vs the sealed `candidate_sha` (checked out first, so the panel
  judges exactly what was measured — the dispatched evals ran on node-local
  scratch, so the tree is unchanged); a blocking or degraded verdict opens a
  DRAFT PR carrying the findings and never arms auto-merge, a clean verdict (or
  no panel) arms only where branch protection requires a review — same policy as
  the inline path. The `--resume` CLI and `JobWakeDispatcher` forward
  `--panel`/`--panel-key-file` (via the shared `_panel_lenses_from_args` and
  `_climb_panel_argv`), and `build_panel_runner`/lens-building are now shared by
  both paths. Slice 2 — WAKING the agent to REVISE on a blocking finding (the
  first depth-axis build, docs/design/research-loop.md) — is next; for now a
  human triages the draft.
- The one-shot **completer** reviewer and verifier are sunset, now that all lab
  repos run the agent-session path. Deleted: `advisory-review.yml`,
  `verify.yml`, `review_cli.py`, `verifier_cli.py`, `llm.AnthropicCompleter`,
  the `Completer` protocol, the completer `review()`/`verify()`, and the
  `anthropic` dependency (with the `review` extra). The shared review vocabulary
  and rendering the agent path builds on (`build_prompt`, `result_from_data`,
  `format_review`, `gather_thread`, …) stay in `review`/`verifier`.
- Swept in the same PR, dead once the completer went: the unused
  `PullRequest.context_files` field and its prompt rendering (nothing populated
  it), and the explicit re-request override for bot PRs (only the completer
  workflow set `REVIEW_EXPLICIT_REQUEST`). The advisory reviewer now never
  reviews bot-authored PRs.
- `ADVISORY_MARKER` dropped from follow-up wake context
  (`MACHINE_ROUND_MARKERS`): with the reviewer reviewing only human PRs and
  wakes scanning bot PRs, advisory rounds never fed a wake. Verifier rounds
  still do.

### Fixed

- `outerloop start` stops with a clear message when `uv` is not on PATH, instead
  of starting a loop whose every run ends unmeasured; when the binary is only in
  the uv installer's default directory, that directory is added to the loop's
  PATH.
- The follow-up's note on a re-measured change says the change is not pushed
  yet and that GitHub still shows the previous head (conflict included) until
  the number lands; the old wording read as if the merge were already on the
  branch.
- Every kernel-made commit that reaches GitHub — line snapshots and line
  merges, the sealed `dispatch snapshot` and `panel snapshot` commits — is
  now authored as the bot login with its GitHub noreply address, like the
  improvement commits; PRs no longer show a bare `autoresearch`, `dispatch`
  or `panel` author.
- `outerloop init --github-app` says what to do at each step: which page
  opens, which button to click, where the code appears, how to install the
  App on the repository, and that the last step checks write access. It also
  asks whether to create the App under your account or an organization,
  which before needed the undocumented `--org` flag.
- The App flow's final write check asked GitHub a question installation
  tokens cannot answer, so it warned about a missing push permission on Apps
  that could push. It now checks the installation's repository list and its
  granted permissions.
- `init --github-app` records the App's login (`<slug>[bot]`) as
  `OUTERLOOP_BOT_LOGIN`. Without it the kernel fell back to a built-in
  default that is not the adopter's identity and did not recognize its own
  pull requests.
- The local loop launches attempts without a container image. On a machine
  with no Apptainer image, `AUTORESEARCH_COMPUTE=local` now brings up
  servicing with an empty image, logs once that sessions run under the
  harness's own sandbox and evaluations run bare on that machine, and passes
  `--uncontained` to its jobs. The panel is off in that mode unless
  `OUTERLOOP_PANEL_UNCONTAINED=1` opts in, and says so when it runs. Slurm
  still requires the image, and so does a Codex author in every mode (#289).
- The PyPI description no longer refers to the lab.
- A base-synced re-measurement is finished instead of abandoned. The parked
  stage recorded the session's local merge of the moved base as its parent,
  a commit GitHub never saw, so the resume judged the PR head as "moved" on
  every base-synced park and threw the landed result away. The stage now
  records the PR head at park and the resume compares against that. An
  abandon also releases the wake-attempt cap, so the "ask again" it invites
  can be served.
- A follow-up re-measurement that has landed is now finished even when the
  run has spent its wake-attempt cap. The sessions that sync a stale PR onto
  the moved base and dispatch the measurement each bill an attempt, so a
  measurement could complete with nobody left to push its number; the run then
  idled with "follow-up attempts without progress" every tick. The finishing
  follow-up has its own allowance of `MAX_WAKE_ATTEMPTS`, counted on the
  stage, so a session that fails to finish is retried a bounded number of
  times; the cap still holds for follow-ups that have nothing landed to finish.
- `outerloop init` no longer overwrites an existing `~/.config/autoresearch/.env`
  silently: interactively it asks; with `--yes` it refuses unless `--force` is
  passed. The check runs before any GitHub App is created.
- Slurm account and partition are both optional (#300). `outerloop start`
  no longer requires an account, `outerloop init` no longer insists on one,
  the tick's in-review servicing and the attempt's resume and dispatch gates
  need only the image, and every sbatch the kernel builds passes `--account`
  and `--partition` only when set, so Slurm bills the caller's default
  association and picks its default partition.
- A launch still queued past its deadline is no longer cancelled and woken as
  "unschedulable" when Slurm's pending reason is a wait: a busy queue
  (Priority, Resources), a reservation or dependency, or the account's own
  per-user/per-account/group cap (`QOSMaxGRESPerUser` and kin). The sweep
  extends the deadline by one slack window and logs the reasons; a queued job
  keeps its priority age, where a re-launch would start over at the back.
  Reasons that never clear (a dependency that cannot be satisfied, per-job
  limits, an invalid account or QOS, a held job) still cancel and wake.
- `outerloop init` stops with exit 1 when the credential cannot open pull
  requests on the target (401, 403, 404, or no write access) instead of
  printing a warning and `next: outerloop start` (#285); a network failure stays
  a warning. The PAT path records the token's login as `OUTERLOOP_BOT_LOGIN`,
  and the tick warns when the login is unset and the lab default applies (#298).
- `init` locates the author's CLI (`claude`/`codex`) on PATH or in
  `~/.local/bin`, records it as `OUTERLOOP_CLAUDE_BIN`/`OUTERLOOP_CODEX_BIN`, and
  says how to install it when absent; `attempt --claude-bin` honors that
  setting; `start` refuses to launch when a recorded binary is missing; a
  `spawn-error` names the binary and the OS error (#294).
- Local jobs keep their combined stdout/stderr in `local_jobs/<id>.out` beside
  the state file, and the log line names it when the job did not complete (#295).
- `cryptography` is a base dependency, so the GitHub App identity works from a
  plain `pip install`; the `app-auth` extra is now a no-op (#293). The `tick`
  subcommand's help no longer uses lab-internal vocabulary (#286).
- The tick no longer logs `unreadable run record` for non-run directories under
  `runs/` (e.g. the `baselines` eval cache): `list_runs` skips entries with no
  record file, and still warns on a record that exists but fails to parse.
- A run whose PR was deleted (GitHub 404) now ends cleanly instead of the
  in-review service re-fetching the missing PR and logging a failure every tick.
- A launched experiment that the scheduler SIGKILLs (out-of-memory, a hard
  walltime kill, a node failure) left no exit code, so the woken author saw
  only "exit code: none (job failure)" with empty output and could not tell
  why. The wake now surfaces the job's terminal scheduler state
  (`OUT_OF_MEMORY` / `TIMEOUT` / `NODE_FAIL`) with a one-line reading, using
  the state the backend already knows, so the author can see why the launch
  died and adjust, instead of retrying a config that will fail the same way.
- A wake no longer crashes into an `attempt-error` when a session emptied the
  workspace's object store behind a symbolic ref. The `.git` integrity guard
  now follows a symbolic loose ref (`HEAD -> refs/heads/link -> refs/heads/main`)
  to verify HEAD's object, closing a blind spot where the object could be gone
  yet the guard passed and a later `git reset` failed raw ("Could not parse
  object 'HEAD'"). Any tamper-class `GitError` that still escapes the wake body
  (a TOCTOU object removal) now ends the run cleanly as a refused wake instead
  of crashing it into a re-park.
- Codex sessions no longer leak temp directories into the per-run home. Codex
  writes scratch to `.codex/.tmp` and fails to remove it (the "stale arg0 temp
  dirs: Directory not empty" aborts), so across a run's wakes it grew to tens
  of thousands of files — most of the per-run home. The session now clears
  that scratch before each run, keeping codex's durable state.
- Disk housekeeping is bounded per tick by a count and a wall-clock budget
  (a few workspaces or ~2 minutes on a healthy disk; more but still
  time-boxed when the disk is failing), covering both finding candidates and
  deleting them. Removing a workspace is `rm -rf` of tens of thousands of
  files over a networked filesystem, and an unbounded batch, plus reading
  every record to find candidates, ran long enough to trip the tick's own
  15-minute timeout, so the tick was killed before it published (2026-09-03).
  The backlog drains over several ticks instead.
- A session that reshapes the workspace's `.git` (a symlink or gitdir file
  in place of `.git`, a symlinked or missing object store, pack directory, or
  refs, a FIFO or missing control file, object alternates) now ends the run
  with a note naming the tampering. Every kernel git call checks, so no
  path, wake, or follow-up can reach a later bare git error instead. (2026-09-03: an author moved the pack files
  into the container's private /tmp and symlinked them; the kernel's git saw
  refs with no objects.)
- The tick runs the installed environment as it stands (`uv run --no-sync`),
  so a failed `uv sync` at deploy time no longer stops it. When a fetched
  commit's `uv.lock` is unchanged, the tick runs the new code on the existing
  environment; when the lockfile changed and the sync failed, the deploy
  rolls back to the previous commit and reinstalls its environment, skipping
  the tick only if that cannot be made consistent. Before, `uv run` repeated
  the failed sync and no tick started at all (2026-09-03: the scratch quota
  filled and every tick died this way for two hours).
  (2026-09-03: every tick from 13:30Z died this way for two hours after the
  scratch quota filled.)
- A line snapshot now builds on a newer remote version of the line instead
  of being skipped when another run on the same line pushed while this run
  was parked. Files the other run added, changed, or deleted that this run
  never touched follow the other run, and a push refused
  because the line moved again is retried on the new head. (This is how
  agent-01's line fell behind its own merged win on gpt-speedrun,
  2026-09-03.)
- A research line's first run after main moved no longer ends in a scope
  violation on the project's ledger files (BENCHMARKS.md, results/leader.json). The run merges main into the
  line at start; when that merge conflicts it stays uncommitted, and the
  files git auto-merged were counted as agent edits. Changed paths are now
  measured against the base branch head in both the first pass and the
  wake, so a path identical to base never counts (gpt-speedrun, 2026-09-03,
  agent-01 right after its own win).
- A job the site relocated off its submitted partition counts as lost only
  when it is also starving: eligible (dependencies done, slot passed) and not
  started past the grace window. Relocation alone is routine on the cluster and
  cancelling a relocated job only reset its queue age.
- `AUTORESEARCH_BOT_ALIASES` names the kernel's former logins, and every
  "is this ours" check (own issues, claims, alarms, own PRs, own comments)
  recognizes them, so an identity flip does not turn the kernel's own
  research-log issue into a research order or hide its earlier claims.
- Tick successors no longer carry a Slurm `--deadline`: under congestion the
  scheduler cancels a deadline job on its own start estimate, which killed
  every successor within minutes of deploying it. A successor moved off its
  requested partition is handled by the running tick's requeue.
- Jobs the site moves off their submitted partition no longer stall the kernel:
  the tick chain cancels and requeues a moved successor (it starved on a
  lower-tier partition and blocked its twin through `singleton`), and the
  sweep treats an armed wake sitting on a foreign partition as lost and
  redelivers it.
- Before each deploy, the tick job removes git lock files older than ten
  minutes when no git process is working in the checkout.
- Dispatched wakes on research lines no longer read the line's memory files
  as out-of-scope deletions (the run's base is the line tip that carries them;
  the sealed candidate excludes them); the panel's claim diff omits them too.
- GPU-hours for an author's launches are charged at the declared walltime when dispatched and reconciled when the wake gathers them: unused walltime is refunded (a sweep that dies in its first minutes no longer costs its full declared hours).
- An author that concludes after an errored gate eval ends the attempt on that error; only a resubmit runs the eval again.
- A tree the gate already turned down in this attempt is never measured again: when the woken author concludes (or resubmits untouched), that verdict stands and the attempt ends on it — no second eval pair, no GPU-hours. An errored eval is still retried.
- The gate now enforces the contract's declared significance floor
  (`min_delta`/`min_delta_rel`): the decide previously applied only the
  global relative default (0.5%), so a benchmark's calibrated noise floor
  was consulted by the followup comparison path but never by the publish
  gate — yolo#16 shipped at +0.0379 against a declared 0.04 floor. A delta
  inside the floor now ends `no-improvement` with the reason on the record;
  benchmarks that declare no floor keep today's behavior. Same-seed pairing
  removes pool noise, not training stochasticity — which is exactly what a
  declared floor is calibrated to. Specific no-improvement reasons now
  survive to the record instead of being overwritten by generic framing.
  Auto-mode prerequisite #1 (docs/design/headline.md) done.
- A jobless checkpoint sleep no longer inherits the 12h QUEUE slack: the
  park deadline added `PARK_QUEUE_SLACK_MIN` (12h, sized to keep the sweep
  from cancelling healthy-but-queued Slurm jobs) to every park — including
  an author checkpoint sleep with nothing in any queue, turning "wake at
  the first deadline pass" into a 12h coma (observed live on the yolo
  heldout_probe run, 2026-08-27). A launch-less author-sleep park now gets
  a near-term deadline (`CHECKPOINT_SLEEP_SLACK_MIN`, 45 min) and the
  existing blind-park deadline branch delivers the wake; parks with queued
  jobs keep the full queue slack, and the sweep gains no new predicate
  (terra #166: a wake-on-sight predicate over-matched blind re-parks and
  long sleeps).
- Cross-repo review callers (jepa-agent, egolearn) died at
  `startup_failure` the moment the nested provision job landed: a
  `uses: ./...` local reference inside a workflow that was itself called
  cross-repo does not resolve for the caller. The nested
  `hermes-provision.yml` reference is now fully qualified (`@main`).
  autoresearch's own rounds resolved the local path fine, which hid the
  breakage from this repo's reviews.

- `AUTORESEARCH_TARGET` joins the tick chain's `.env` allowlist, making the
  launch target a LIVE knob like its siblings. It was only ever inherited
  from the chain-start environment, so a `.env` edit could not retarget the
  fleet — the tick kept servicing the default (pilot) while review-sweeping
  other targets' records, which is why closing yolo's PR never produced a
  dispatch there.
- Session-planted git filter drivers are neutralized on every orchestrator
  `Workspace.git` invocation: host global/system config never loads, and any
  `filter.*` driver in the workspace's session-writable `.git/config` is
  overridden to a passthrough — a checkout can no longer execute an
  agent-configured smudge/clean command with the orchestrator's permissions
  (the containment the dispatched job script already had, now on the shared
  git surface too; mutation-tested).

- The hermes Actions cache now actually commits: cache SAVES require
  `actions: write`, which the model-running session jobs deliberately never
  hold — the service refused their reservations (masked as "unable to
  reserve... another job"), so no session save ever committed, in any repo.
  Provisioning is ONE shared reusable workflow (`hermes-provision.yml`),
  modelless and the sole holder of `actions: write`: restore, clone the pin
  (sha-verified), commit the cache. autoresearch's review.yml calls it ONCE
  before the lens fan-out (a cold cache costs one clone total — terra #162,
  all five lenses agreed); the agent workflow nests it so single-call repos
  provision with zero wiring (no-op on a warm cache). Sessions are
  restore-only with the anonymous clone+retry as fallback — being UNABLE to
  write the shared cache replaces save-ordering as the poisoning defense.
  Callers and the reusable's own top-level block grant the `actions: write`
  ceiling (terra's advisory: the reusable's block would have capped its own
  provision job); session jobs still downscope to read-only.

- Wide-round lens sessions no longer die on GitHub's clone rate limit. The
  wide first round fans out several hermes (terra) lens sessions at once, and
  GitHub 429s the concurrent ANONYMOUS clones of the same public repo
  (observed live: 3/5 lens sessions died at exit 128 before the model ran).
  Fix: (1) the pinned clone is CACHED — and because the review workflows run
  on `pull_request_target`, every run on every PR shares the base-branch
  cache scope, so one round populates it for all future PRs (cold = first
  run on a fresh tag only); (2) a backoff+jitter retry rides out the
  anonymous rate limit on a cold fan-out. The clone is deliberately
  ANONYMOUS: the job's `GITHUB_TOKEN` is a repo-scoped installation token,
  and git-over-HTTP rejects a foreign-repo credential outright (observed
  live on the first post-merge run: six identical "could not read Username"
  failures), so for a foreign public repo anonymous succeeds where the
  token cannot. The cache is
  written by an explicit `actions/cache/save` placed BEFORE the session step
  and verified against the pinned commit sha on restore (wipe + re-clone on
  mismatch) — a post-job save would have let a prompt-injected session
  poison the shared tree every later run executes with the reviewer key. A
  genuine clone failure still degrades to the advisory missing-repo stub.
  Also fixes the sha pin itself (here and in `scripts/install_hermes.sh`):
  hermes v-tags are ANNOTATED, so `ls-remote` had yielded the tag OBJECT's
  sha — every verify comparing `rev-parse HEAD` (a commit) against it would
  have always failed, stubbing out all hermes lenses and making the cluster
  installer refuse. Pins are now the dereferenced `^{}` commit sha, and the
  installer's three paths (fresh / idempotent / tamper re-pin) were executed
  live against the real repo (a 222 MB clone — the cache earns its keep).
- Multi-job parks are no longer blind: the tick's backup sweep now polls every
  job id in the stage's `afterany` string when a park records no single
  `experiment_job_id` (a candidate with sibling evals, or several author
  launches) and wakes when ALL are done. Previously such a park's only wake
  was the deadline floor — observed live as ~12 h of dead time after evals
  that finished in minutes. The park-time afterany wake job (zero-latency
  primary) remains planned; the sweep stays the backup.
- A genuine API refusal the Claude CLI reports as a `subtype: "success"` error
  is no longer misclassified as a `session-error`. Surfaced on the cluster: a session
  hit the author key's workspace usage cap and came back `is_error` with a
  content-free `subtype: "success"` and the real cause only in
  `result="API Error: 400 ... usage limits"`. The parse stamped `"success"` into
  `error_detail`, so `outage()` scanned `"success"`, matched nothing, and billed
  a genuine outage as a `session-error` — the lanes would NOT pause and the
  failure would count against the run's retry caps. The Claude harness parse now
  lifts that machine-shaped (`"API Error ..."`) `result` into `error_detail`, so
  the real cause reaches the operator log AND the outage latch — both its
  classifier and its throttle-duration check (which reads `rate_limit`/
  `overloaded` off the detail). Fixed at the parse, not in `outage()`, so the
  classifier keeps consulting `final_text` only when `error_detail` is empty —
  agent prose (Codex/Hermes `final_text`) still cannot trip the latch.

- Wake-path hardening from the self-review + advisory review of the dispatched
  wake (all pre-activation, the path is still dark):
  - the improved wake now FORCE-checks-out the sealed candidate sha (at wake the
    workspace is the session's dirty tree) and commits ONLY the ledger files on
    top of it — never `git add -A`, which would sweep in untracked cruft the
    session/eval left, unmeasured and unscoped;
  - a no-progress re-park (a blind re-park with an empty afterany, or the same
    jobs still pending) KEEPS `wake_attempts` instead of resetting it, so the
    stuck cap still bites a run that wakes without advancing; a productive
    re-park (a new job set) still resets;
  - the wake never arms auto-merge — it runs no verification panel yet
    (panel-on-wake is a later slice), so every dispatched improvement waits for
    a human;
  - the IN_REVIEW record is saved BEFORE the snapshot is dropped, so a failed
    save leaves the run recoverable rather than an ABORTED record over a live
    PR; a publish failure drops the snapshot (ENDED runs are never swept, so
    keeping it only leaked the ref);
  - terminal records clear the WAITING-only fields (`stage`, `deadline`,
    `wake_attempts`, …) so a woken run does not carry a shrunk follow-up retry
    budget into `in-review`;
  - `measured_paths` is re-derived NUL-delimited (`-z`), so a path with a space
    cannot slip past the scope check.
- Follow-up sessions now receive the raised turn budget: the tick passes
  `--max-turns` (clamped by the contract's `session_max_turns`) to
  follow-up jobs, and the CLI's fallback follows the harness ceiling
  instead of a stale 40. A live steward follow-up burned its whole
  session against the old default and produced nothing.
- Evals and validation runs build a PRIVATE environment per eval
  (`UV_PROJECT_ENVIRONMENT` on node-local scratch, beside the uv
  cache, dying with the eval) instead of
  consuming the workspace venv the session built: no shared mutable state
  across processes (the first live steward validation lost a race to NFS
  close-to-open consistency on a venv another process had just written),
  and the orchestrator never executes session-authored entrypoints.

- Post-merge advisory findings on the climb glue: content-fingerprint drift
  check (rewrites during eval, not just new files), leader best never
  regresses, climb exceptions record aborted (never a stale implementing),
  zero-change improvements rejected, redacted publish logs; pushed
  branches are never deleted on publish failure — kept and recorded in the
  run note for a future sweeper (deletion could close a real PR).

- Hardening from the first adversarial review pass: local git runs without
  credentials and with hooks disabled (planted hooks can no longer read the
  PAT), scope paths are normalized component-wise, self-target matching accepts
  any repo spelling, contract YAML rejects aliases/duplicate keys/oversized
  input, commits are vetoed against the contract's forbidden paths, and API
  errors/response shapes are typed instead of crashing.
