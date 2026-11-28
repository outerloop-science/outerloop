import pytest
from pydantic import ValidationError

from outerloop.contract import (
    Contract,
    ScopeError,
    SelfTargetError,
    forbidden_paths,
    load_contract,
)

# An abridged benchmark contract.
PILOT_CONTRACT = """
benchmarks:
  - name: tsp
    command: uv run python -m pilot.eval --env tsp --json
    metric: mean_tour_length
    direction: min
  - name: sokoban
    command: uv run python -m pilot.eval --env sokoban --json
    metric: solve_rate
    direction: max
budgets:
  gpu_hours_per_run: 0
  runs_per_week: 20
scope:
  allowed: [src/pilot/solvers/]
roadmap: README.md
"""

SUITE_CONTRACT = """
benchmarks:
  - name: pusht
    command: uv run python -m jepa_agent.eval --env pusht --json
    metric: success_rate
    direction: max
  - name: maze
    command: uv run python -m jepa_agent.eval --env maze --json
    metric: success_rate
    direction: max
suite:
  metric: mean_success_rate
  direction: max
budgets:
  gpu_hours_per_run: 8
  runs_per_week: 10
scope:
  allowed: [src/, tests/]
roadmap: docs/roadmap.md
"""


def test_pilot_contract_parses() -> None:
    contract = load_contract(PILOT_CONTRACT, "agentic-learning-ai-lab/autoresearch-pilot")
    assert [b.name for b in contract.benchmarks] == ["tsp", "sokoban"]
    assert contract.suite is None
    assert contract.budgets.gpu_hours_per_run == 0


def test_suite_contract_parses() -> None:
    contract = load_contract(SUITE_CONTRACT, "agentic-learning-ai-lab/jepa-agent")
    assert contract.suite is not None
    assert contract.suite.metric == "mean_success_rate"


def test_self_target_refused_case_insensitive() -> None:
    with pytest.raises(SelfTargetError):
        load_contract(PILOT_CONTRACT, "OuterLoop-Science/OuterLoop")


def test_forbidden_paths_include_roadmap() -> None:
    contract = load_contract(PILOT_CONTRACT, "x/y")
    assert set(forbidden_paths(contract)) == {
        ".github",
        ".outerloop.yaml",
        "README.md",
    }


@pytest.mark.parametrize(
    "allowed",
    [".github/workflows/", ".outerloop.yaml", "README.md", ".", "./"],
)
def test_scope_overlap_refused(allowed: str) -> None:
    text = PILOT_CONTRACT.replace("allowed: [src/pilot/solvers/]", f"allowed: ['{allowed}']")
    with pytest.raises(ScopeError):
        load_contract(text, "x/y")


def test_allowed_dir_containing_roadmap_refused() -> None:
    text = SUITE_CONTRACT.replace("allowed: [src/, tests/]", "allowed: [docs/]")
    with pytest.raises(ScopeError):
        load_contract(text, "x/y")


def test_unknown_keys_fail_loudly() -> None:
    with pytest.raises(ValidationError):
        load_contract(PILOT_CONTRACT + "\nextra_key: 1\n", "x/y")


def test_bad_direction_refused() -> None:
    with pytest.raises(ValidationError):
        load_contract(PILOT_CONTRACT.replace("direction: min", "direction: lower"), "x/y")


def test_negative_budget_refused() -> None:
    with pytest.raises(ValidationError):
        load_contract(
            PILOT_CONTRACT.replace("gpu_hours_per_run: 0", "gpu_hours_per_run: -1"), "x/y"
        )


def test_empty_benchmarks_refused() -> None:
    with pytest.raises(ValidationError):
        Contract.model_validate(
            {
                "benchmarks": [],
                "budgets": {"gpu_hours_per_run": 0, "runs_per_week": 1},
                "scope": {"allowed": ["src/"]},
                "roadmap": "README.md",
            }
        )


def test_duplicate_benchmark_names_refused() -> None:
    # two benchmarks sharing a name would collide their result dirs and
    # dispatched job names — reject at load, not silently at measure time.
    b = {"command": "run", "metric": "r2", "direction": "max"}
    with pytest.raises(ValidationError, match="duplicate benchmark name"):
        Contract.model_validate(
            {
                "benchmarks": [{"name": "tsp", **b}, {"name": "tsp", **b}],
                "budgets": {"gpu_hours_per_run": 0, "runs_per_week": 1},
                "scope": {"allowed": ["src/"]},
                "roadmap": "README.md",
            }
        )


def test_seed_env_accepts_env_var_names_only() -> None:
    """seed_env reaches a subprocess environment: strict shape."""
    from outerloop.contract import load_contract

    base = """
benchmarks:
  - {name: reach, command: c, metric: m, direction: max, seed_env: %s}
budgets: {gpu_hours_per_run: 1, runs_per_week: 3}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
"""
    ok = load_contract(base % "PILOT_REACH_SEED", "org/pilot")
    assert ok.benchmarks[0].seed_env == "PILOT_REACH_SEED"
    import pytest

    for bad in ("pilot_seed", "1SEED", '"SEED; rm -rf /"', '"A B"'):
        with pytest.raises(ValueError):
            load_contract(base % bad, "org/pilot")


def test_min_delta_must_be_non_negative() -> None:
    from outerloop.contract import load_contract

    base = """
benchmarks:
  - {name: reach, command: c, metric: m, direction: max, min_delta: %s}
budgets: {gpu_hours_per_run: 1, runs_per_week: 3}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
"""
    assert load_contract(base % "0.10", "org/pilot").benchmarks[0].min_delta == 0.10
    import pytest

    with pytest.raises(ValueError):
        load_contract(base % "-0.1", "org/pilot")


def test_depth_k_defaults_generous_and_validates_range() -> None:
    # the per-benchmark depth dial: default 1 (single pass), bounded [1, 8].
    from outerloop.contract import load_contract

    base = """
benchmarks:
  - {name: reach, command: c, metric: m, direction: max%s}
budgets: {gpu_hours_per_run: 1, runs_per_week: 3}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
"""
    assert load_contract(base % "", "org/pilot").benchmarks[0].depth_k == 10
    assert load_contract(base % ", depth_k: 4", "org/pilot").benchmarks[0].depth_k == 4
    # 0 is the per-benchmark opt-out (syscalls off); negatives/over-cap refuse
    assert load_contract(base % ", depth_k: 0", "org/pilot").benchmarks[0].depth_k == 0
    for bad in (", depth_k: -1", ", depth_k: 17"):
        with pytest.raises(ValidationError):
            load_contract(base % bad, "org/pilot")


def test_seed_env_rejects_the_evaluators_managed_names() -> None:
    """seed_env: UV_PROJECT_ENVIRONMENT (or HOME) would defeat per-eval
    isolation; contracts are untrusted input, so the loader refuses."""
    from outerloop.contract import load_contract

    base = """
benchmarks:
  - {name: reach, command: c, metric: m, direction: max, seed_env: %s}
budgets: {gpu_hours_per_run: 1, runs_per_week: 3}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
"""
    import pytest

    for managed in (
        "HOME",
        "UV_PROJECT_ENVIRONMENT",
        "PATH",
        "UV_CACHE_DIR",
        "VIRTUAL_ENV",
        "APPTAINERENV_HOME",  # apptainer translates it INSIDE the container
        "UV_ANYTHING_FUTURE",  # whole families, not enumerable names
        "APPTAINER_BINDPATH",  # host-side apptainer CLI configuration
        "ENROOTENV_HOME",  # the enroot launcher translates it INSIDE the jail
        "ENROOT_CONFIG_PATH",  # enroot's own settings: which hooks and mounts apply
        "NVIDIA_VISIBLE_DEVICES",  # enroot's GPU hook
        "MELLANOX_VISIBLE_DEVICES",  # enroot's network-device hook
        "BASH_ENV",  # the enroot launcher is bash, which sources this file
        "PYTHONPATH",
        "LD_PRELOAD",
        "GIT_DIR",
    ):
        with pytest.raises(ValueError):
            load_contract(base % managed, "org/pilot")


def test_min_delta_rel_is_optional_and_non_negative() -> None:
    from outerloop.contract import load_contract

    base = """
benchmarks:
  - {name: speedup, command: c, metric: m, direction: max, min_delta_rel: %s}
budgets: {gpu_hours_per_run: 1, runs_per_week: 3}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
"""
    assert load_contract(base % "0.13", "org/pilot").benchmarks[0].min_delta_rel == 0.13
    import pytest

    with pytest.raises(ValueError):
        load_contract(base % "-0.1", "org/pilot")
    with pytest.raises(ValueError):
        load_contract(base % "13", "org/pilot")  # 13 meaning 13% is a typo, not 13x


def test_scope_shared_parses_and_defaults_empty() -> None:
    contract = load_contract(PILOT_CONTRACT, "org/pilot")
    assert contract.scope.shared == []
    with_shared = PILOT_CONTRACT.replace(
        "  allowed: [src/pilot/solvers/]",
        "  allowed: [src/pilot/]\n  shared: [src/pilot/model/]",
    )
    contract = load_contract(with_shared, "org/pilot")
    assert contract.scope.shared == ["src/pilot/model/"]


def test_scope_shared_overlapping_forbidden_is_refused() -> None:
    bad = PILOT_CONTRACT.replace(
        "  allowed: [src/pilot/solvers/]",
        "  allowed: [src/pilot/solvers/]\n  shared: [.github/]",
    )
    with pytest.raises(ScopeError, match="shared path"):
        load_contract(bad, "org/pilot")


def test_shared_path_outside_allowed_is_dead_config_and_refused() -> None:
    bad = PILOT_CONTRACT.replace(
        "  allowed: [src/pilot/solvers/]",
        "  allowed: [src/pilot/solvers/]\n  shared: [src/other/]",
    )
    with pytest.raises(ScopeError, match="overlaps no allowed path"):
        load_contract(bad, "org/pilot")


def test_benchmark_name_must_be_a_slug() -> None:
    # names reach branch names and ledger keys; contract text must not shape refs
    bad = PILOT_CONTRACT.replace("name: tsp", "name: ../tsp evil")
    with pytest.raises(ValidationError):
        load_contract(bad, "org/pilot")


def test_climb_job_minutes_is_rejected_as_an_unknown_field() -> None:
    from outerloop.contract import load_contract

    contract = """
benchmarks:
  - {name: reach, command: c, metric: m, direction: max}
budgets: {gpu_hours_per_run: 1, runs_per_week: 3, climb_job_minutes: 180}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
"""
    with pytest.raises(ValueError, match="climb_job_minutes"):
        load_contract(contract, "o/r")


def test_merge_mode_defaults_manual_and_validates() -> None:
    from outerloop.contract import load_contract

    base = """
benchmarks:
  - {name: reach, command: c, metric: m, direction: max}
budgets: {gpu_hours_per_run: 1, runs_per_week: 3}
scope: {allowed: [src/]}
roadmap: docs/roadmap.md
%s
"""
    assert load_contract(base % "", "o/r").merge == "manual"
    assert load_contract(base % "merge: auto", "o/r").merge == "auto"
    import pytest

    with pytest.raises(Exception, match="merge"):
        load_contract(base % "merge: yolo", "o/r")


def test_benchmark_gpus_field() -> None:
    """`gpus` sizes the benchmark's dispatched jobs: default 0 (CPU),
    bounded at one node's worth."""
    from outerloop.contract import load_contract

    base = """
benchmarks:
  - {name: speedrun, command: c, metric: m, direction: min%s}
budgets: {gpu_hours_per_run: 60, runs_per_week: 40}
scope: {allowed: [train.py]}
roadmap: docs/roadmap.md
"""
    assert load_contract(base % "", "org/x").benchmarks[0].gpus == 0
    assert load_contract(base % ", gpus: 1, eval_minutes: 240", "org/x").benchmarks[0].gpus == 1
    import pytest

    with pytest.raises(ValueError):
        load_contract(base % ", gpus: 16, eval_minutes: 240", "org/x")
    # GPUs exist only on dispatched jobs: a GPU benchmark whose evals would
    # run in-job (no eval_minutes, or under the threshold) is a contract error
    with pytest.raises(ValueError, match="dispatch"):
        load_contract(base % ", gpus: 1", "org/x")
    with pytest.raises(ValueError, match="dispatch"):
        load_contract(base % ", gpus: 1, eval_minutes: 3", "org/x")


def test_benchmark_nodes_field() -> None:
    """`nodes` spreads every dispatched job over that many nodes (gpus is per
    node); one node leaves the measurement signature exactly as it was."""
    base = """
benchmarks:
  - {name: speedrun, command: c, metric: m, direction: min%s}
budgets: {gpu_hours_per_run: 60, runs_per_week: 40}
scope: {allowed: [train.py]}
roadmap: docs/roadmap.md
"""

    def bench(extra: str):
        return load_contract(base % extra, "org/x").benchmarks[0]

    plain = bench(", gpus: 8, eval_minutes: 240")
    assert plain.nodes == 1 and plain.total_gpus == 8
    assert bench(", gpus: 8, nodes: 1, eval_minutes: 240").measurement_signature() == (
        plain.measurement_signature()
    )
    wide = bench(", gpus: 8, nodes: 4, eval_minutes: 240")
    assert wide.total_gpus == 32
    assert wide.measurement_signature() != plain.measurement_signature()
    assert bench(", nodes: 2, eval_minutes: 240").total_gpus == 0  # CPU, not metered
    for bad in (", nodes: 0, eval_minutes: 240", ", nodes: 65, eval_minutes: 240"):
        with pytest.raises(ValueError):
            bench(bad)
    # a multi-node job only exists dispatched, like a GPU one
    with pytest.raises(ValueError, match=r"2 nodes .*dispatch"):
        bench(", nodes: 2")
    # the rendezvous variables a multi-node eval sets are never a contract's seed
    for name in ("NODE_RANK", "NNODES", "MASTER_ADDR", "MASTER_PORT", "PET_NNODES"):
        with pytest.raises(ValueError, match="managed environment"):
            bench(f", seed_env: {name}")


def test_review_topup_defaults_and_custom_ceilings():
    from outerloop.contract import ReviewTopup

    contract = load_contract(PILOT_CONTRACT, "org/pilot")
    assert contract.budgets.review_topup == ReviewTopup(launches=2, sleeps=4, gpu_hours=0.5)
    bench = contract.benchmarks[0]
    contract.budgets.review_topup = ReviewTopup(launches=3, sleeps=5, gpu_hours=0.75)
    assert contract.budgets.ceilings(bench, False) == (bench.depth_k, bench.sleep_k, 0)
    assert contract.budgets.ceilings(bench, True) == (bench.depth_k + 3, bench.sleep_k + 5, 0.75)


@pytest.mark.parametrize(
    "knobs",
    [
        {"launches": -1},
        {"launches": 17},
        {"sleeps": 0},
        {"sleeps": 33},
        {"gpu_hours": -0.1},
        {"unknown": 1},
    ],
)
def test_review_topup_rejects_out_of_bounds(knobs):
    from outerloop.contract import ReviewTopup

    with pytest.raises(ValidationError):
        ReviewTopup.model_validate(knobs)


def test_benchmark_found_and_missing() -> None:
    from outerloop.contract import BenchmarkNotFoundError

    contract = load_contract(PILOT_CONTRACT, "owner/repo")
    assert contract.benchmark("tsp") is contract.benchmarks[0]
    with pytest.raises(BenchmarkNotFoundError) as error:
        contract.benchmark("renamed")
    assert isinstance(error.value, ValueError)
    assert str(error.value) == "benchmark 'renamed' not in contract (['tsp', 'sokoban'])"


@pytest.mark.parametrize(
    "policy",
    [
        {},
        {"free_rel": 0.005, "max_rel": 0.5, "requires_gain_rel": 0.05},
        {"free": 1, "max": 10, "requires_gain": 2},
        {"max_rel": 0.5},
        {"free_rel": 0.5, "max_rel": 0.5},
        {"free_rel": 0, "max_rel": 2},
    ],
)
def test_regression_schema_accepts(policy):
    from outerloop.contract import Benchmark

    b = Benchmark(
        name="mem",
        command="eval",
        metric="bytes",
        direction="min",
        min_delta_rel=0.05,
        regression=policy,
    )
    assert b.regression is not None
    if not policy or policy == {"max_rel": 0.5}:
        assert b.regression.free_rel == 0.05


@pytest.mark.parametrize(
    "policy",
    [
        {"typo": 0.1},
        {"free_rel": -0.1},
        {"max": -1},
        {"requires_gain_rel": -1, "max_rel": 1},
        {"free_rel": 0.6, "max_rel": 0.5},
        {"free": 2, "max": 1},
        {"requires_gain": 1},
        {"requires_gain_rel": 0.05},
        {"free": 1, "max_rel": 0.5},
        {"free_rel": float("nan")},
        {"max_rel": float("inf")},
        {"max_rel": 0.01},  # inherited free_rel is 0.05
    ],
)
def test_regression_schema_rejects(policy):
    from outerloop.contract import Benchmark

    with pytest.raises(ValidationError):
        Benchmark(
            name="mem",
            command="eval",
            metric="bytes",
            direction="min",
            min_delta_rel=0.05,
            regression=policy,
        )


def test_regression_preserves_legacy_measurement_signature():
    from outerloop.contract import Benchmark

    b = Benchmark(name="mem", command="eval", metric="bytes", direction="min")
    # Signature before this field existed, including omission of default verification
    # and of the default single node.
    legacy = b.model_dump(exclude={"regression", "verification", "nodes"})
    expected = tuple(sorted((k, repr(v)) for k, v in legacy.items() if k not in b._WORKFLOW_DIALS))
    assert b.measurement_signature() == expected
    changed = Benchmark.model_validate(b.model_dump() | {"regression": {"free_rel": 0.005}})
    assert changed.measurement_signature() != expected


def test_guidance_reader_guards_the_channel_dir_and_caps_size():
    """One reader, three modes: `none` is empty, `default` is the in-kernel
    pack, a directory reads author.md/panel.md with a missing file meaning
    empty guidance. A path into `.outerloop/` (the workspace syscall channel)
    is refused — by the reader and at load — and each file is capped."""
    from outerloop.contract import MAX_GUIDANCE_CHARS, read_guidance

    assert read_guidance(lambda name: None, "none") == ("", "")
    author, panel = read_guidance(lambda name: None, "default")
    assert author and panel  # the in-kernel pack
    files = {"guidance/author.md": "sweep first", "guidance/panel.md": "advisory only"}
    read = lambda name: files.get(name)
    assert read_guidance(read, "guidance") == ("sweep first", "advisory only")
    # a missing file is empty guidance, never a contract error
    assert read_guidance(read, "docs/guidance") == ("", "")
    # the workspace syscall channel is never a guidance source
    for mode in (".outerloop/guidance", ".outerloop", ".OUTERLOOP", "agent_memory/guidance"):
        with pytest.raises(ScopeError):
            read_guidance(read, mode)
        with pytest.raises(ValidationError):
            load_contract(PILOT_CONTRACT + f"\nguidance: {mode}\n", "org/repo")
    # a guidance directory is trusted text: agents can never write it, and a
    # scope that would let them is refused at load
    from outerloop.contract import path_is_forbidden

    guided = load_contract(PILOT_CONTRACT + "\nguidance: lab/guidance\n", "org/repo")
    assert path_is_forbidden("lab/guidance/panel.md", guided)
    assert not path_is_forbidden("lab/other.md", guided)
    # oversized guidance is capped, visibly
    big = {"guidance/author.md": "x" * (MAX_GUIDANCE_CHARS + 500)}
    capped = read_guidance(lambda name: big.get(name), "guidance")[0]
    assert len(capped) <= MAX_GUIDANCE_CHARS
    assert "[truncated" in capped


def test_target_environment_validates() -> None:
    assert load_contract(PILOT_CONTRACT, "owner/repo").environment is None
    env = "\nenvironment:\n  container: /shared/images/my-target.sif\n  sha256: '{}'\n"
    contract = load_contract(PILOT_CONTRACT + env.format("a" * 64), "owner/repo")
    assert contract.environment is not None
    assert contract.environment.container == "/shared/images/my-target.sif"
    assert contract.environment.sha256 == "a" * 64
    for digest in ("bad", "A" * 64, "a" * 63, "g" * 64):
        with pytest.raises(ValidationError):
            load_contract(PILOT_CONTRACT + env.format(digest), "owner/repo")
    for path in ("relative.sif", "hf://owner/image@revision"):
        with pytest.raises(ValidationError, match="absolute path"):
            load_contract(
                PILOT_CONTRACT + env.format("a" * 64).replace("/shared/images/my-target.sif", path),
                "owner/repo",
            )
    with pytest.raises(ValidationError):
        load_contract(PILOT_CONTRACT + "\nenvironment:\n  container: /image.sif\n", "owner/repo")


def test_an_image_pin_is_part_of_the_measurement_signature() -> None:
    """A different target image is a different ruler; no image keeps the old signature."""
    env = "\nenvironment:\n  container: /shared/images/my-target.sif\n  sha256: '{}'\n"
    plain = load_contract(PILOT_CONTRACT, "owner/repo").benchmarks[0]
    first = load_contract(PILOT_CONTRACT + env.format("a" * 64), "owner/repo").benchmarks[0]
    second = load_contract(PILOT_CONTRACT + env.format("b" * 64), "owner/repo").benchmarks[0]
    assert "environment" not in dict(plain.measurement_signature())
    assert first.measurement_signature() != second.measurement_signature()
    assert first.model_copy().measurement_signature() == first.measurement_signature()
