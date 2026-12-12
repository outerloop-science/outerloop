# Dependency caches for evals, and the target image

Where an eval's dependencies come from, why every job downloads them today,
and the two changes that stop it without sharing writable state between
untrusted jobs.

## Today

Every dispatched eval and every author launch runs the same job script
(`dispatch.write_eval_job`). It builds a private virtual environment on
node-local scratch from the target's lockfile and keeps uv's cache beside it;
both die with the job. Local compute runs the identical script, so the same
holds on a workstation.

The private environment is a correctness rule and stays: two processes once
used one environment at the same time, and a validation run started a binary
before the other process's write was visible on NFS. The orchestrator also
never executes session-authored entrypoints from a workspace environment. The per-job cache was hygiene, not
a rule: caches on the shared filesystem once filled the scratch inode quota
(2026-09-03, per-run session caches under 139 ended runs), and a cache that
dies with the job leaves nothing to reap.

The cost shows on a torch target. A speedrun eval installs torch and its
CUDA libraries, about 2.5 GB, on every job; on the cluster's network that is a
minute; on a workstation, several minutes. The heavier the stack the worse it gets,
and torch is the common case, not the exception.

## The constraint that shapes the fix

An eval runs agent-authored code inside the jail with its cache directory
bound read-write, because `uv` inside the jail writes the cache. A cache
shared read-write between jobs is therefore shared writable state between
untrusted parties: one eval could tamper with a cached wheel and a later
eval — another agent's gate measurement — would install it. That is the
same class of problem the private environment closed, and it rules out the
obvious fix, one `UV_CACHE_DIR` for everyone.

So the rule: **jobs never write shared state.** Anything shared is written by
the kernel, on a trusted host, and jobs only read it.

## Change 1: a kernel-warmed seed cache

*Shipped: `evalcache.warm` on the tick, `write_eval_job(seed_cache=)` in every
job, the seed under `<state root>/eval-cache/<target>`.*

- **The kernel warms one cache per target**, `<state root>/eval-cache/<target>`
  on the cluster and `~/.outerloop/eval-cache/<target>` in local mode, by running
  `uv sync --frozen --no-install-project --no-build --all-extras` into a throwaway
  environment on the tick host, with `UV_CACHE_DIR` pointing at that cache.
  Extras named in the target's `[tool.uv] conflicts` are left out, since uv
  cannot install both sides of a conflict; a job downloads the side it uses.
  `--no-build` is the trust line: the lockfile is target content, and a source
  distribution's build backend is target code, so the warmer downloads and
  unpacks wheels only and executes nothing of the target's. A lockfile that
  needs a build is not warmed and its jobs
  install as today. The warm runs when the target's lockfile hash changes and
  at most once per tick. The hash of a warmed lockfile is kept in the cache,
  and a failed one beside it, outside what jobs copy. A failed warm leaves the
  cache as it was. A failed hash is retried after a day or when the lockfile
  changes, so a deterministic failure logs once a day and a transient one heals
  by itself. Remove
  `<state root>/eval-cache/.<owner>__<repo>.failed-lockfile-sha256` to force a
  retry. The marker uses the seed directory name, with `/` replaced by `__`.
- **Each job seeds its private cache from it by copy**, in the job script,
  outside the jail, before `uv` runs: the seed's *contents* are copied into
  the job's `$SCRATCH/cache` (`cp -a seed/. "$SCRATCH/cache"/`, the layout uv
  expects) when the seed exists. A copy, never a bind and never hardlinks:
  the job's cache is its own from the first byte, so nothing a job does
  reaches the seed or another job. On node-local disk the copy is seconds; on
  a workstation it is one local copy instead of one download.
- **The jail is unchanged.** The job's cache is still `$SCRATCH/cache`, bound
  read-write as today, and dies with the job.
- **Inodes stay bounded.** One seed per target holds one copy of each wheel
  version the lockfile names, tens of thousands of files, not one copy per
  run. The warmer prunes with `uv cache prune` after each sync.
- **Local mode is the same code**, with the seed under the state root; the
  local loop warms it on its own tick.

What this does not do: it does not make a job faster than one local copy of
its dependencies, and it does not help a target whose lockfile changes every
run. Both are what the image is for.

## Change 2: a target image

*Shipped in minimal form: an absolute image path and required SHA-256 pin.*

A benchmark may need system libraries that the shared agent image lacks.
The target can maintain its own runtime image and declare it in the contract:

```yaml
environment:
  container: /shared/images/my-target.sif
  sha256: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
```

Evals and launches use this image. Sessions keep the deployment's image
because their harness places the author's model credential inside the container.
Without `environment`, all jobs keep the deployment's image.

When a run starts or resumes, `DispatchSettings.for_contract` checks the image
declared in the base contract: it must be a regular file whose SHA-256 matches
the pin and whose extension matches the runtime. Any failure refuses the run,
never falling back to the agent image. The eval and launch writers check again
before writing a job, and each job re-hashes the image before its jail starts,
since the file can change while the job is queued.

Eval jobs record the selected image's digest in `image-sha256`. Both the eval
result identity and the target-wide baseline identity include the pin, so
replacing an image at the same path cannot reuse measurements from an older pin.
Contracts without this field keep their existing cache identities. Existing
cache entries remain readable and miss when a target introduces a pin.

The image provides system libraries and the tools needed inside the jail,
including bash and uv or the target's toolchain. Each job still builds its
private environment from the lockfile and copies the kernel-warmed seed cache.

Deferred: `hf://` resolution and an in-image seed cache. There is no reserved
seed-cache path inside the image in this implementation.

## Order

1. The seed cache, kernel side: the `--no-build` warmer with its tests, and a
   job-script test that a present seed's contents are copied into the job's
   cache and an absent seed is skipped.
2. The `environment.container` knob (shipped), followed by remote image
   resolution and the in-image seed path (deferred).
3. Speedrun's image recipe, in that repository.

Open: whether the warmer should also seed the *session's* environment (the
author's `uv run` in the workspace pays the same download once per session),
and what to do about a target whose lockfile names packages that need
building from source on the tick host.
