"""Tests for ``flow.sh`` — the /flow manifest CLI.

Every test drives the real script through ``subprocess`` (no mocking), with
``FLOW_ROOT`` pointed at ``tmp_path`` so nothing touches the live
``.flow/plans/``. That override is the only thing hermeticity needs; the
environment is otherwise inherited, because the script shells out to ``jq`` and
``git`` and a scrubbed ``PATH`` would fail every test at the dependency guard on
any machine whose ``jq`` lives outside ``/usr/bin`` (i.e. every Homebrew Mac).

Several assertions look over-specific on purpose. Mutation testing showed that
loose ones pass against broken implementations:

* asserting ``"--base" in stderr`` also matched the *downstream* "cannot resolve
  --base ''" error, so deleting the guard was invisible;
* naming the expected winner ``"newer"`` let a first-glob-wins implementation pass
  ``test_resolve_picks_the_newest_manifest`` — the winner now sorts *last*, and
  mtimes are pinned, because bash compares ``-nt`` at whole-second granularity.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "flow.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None, reason="flow.sh requires jq on PATH"
)


def _run(
    *args: str, root: Path | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("FLOW_ROOT", None)
    if root is not None:
        env["FLOW_ROOT"] = str(root)
    return subprocess.run(
        [str(SCRIPT), *args],
        cwd=str(cwd or REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    plans = tmp_path / "plans-local"
    plans.mkdir()
    return plans


def _init(root: Path, slug: str, *extra: str) -> subprocess.CompletedProcess[str]:
    return _run("init", slug, "--base", "HEAD", *extra, root=root)


def _manifest(root: Path, slug: str) -> dict:
    return json.loads((root / slug / "flow.json").read_text())


def _plan_with_phases(root: Path, slug: str) -> Path:
    """All four accepted heading shapes — ``##``/``###`` and each separator.

    ``adopt`` exists for plans written by hand over months, so the extraction has
    to survive their heterogeneity; a fixture that only writes one shape lets the
    regex be narrowed to that shape without any test noticing.
    """
    d = root / slug
    d.mkdir(exist_ok=True)
    (d / "plan.md").write_text(
        "# Legacy plan\n\n"
        "## Phase 1 — manifest layer\nbody\n\n"
        "### Phase 2: base ref\nbody\n\n"
        "## Phase 3 - gates\nbody\n\n"
        "## Phase 4\nbody\n"
    )
    return d


def _adopt(
    root: Path, slug: str, *extra: str, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return _run("adopt", slug, "--base", "HEAD", *extra, root=root, cwd=cwd)


# --------------------------------------------------------------------------- init


def test_init_creates_manifest_with_resolved_sha(root: Path) -> None:
    assert _init(root, "demo").returncode == 0
    data = _manifest(root, "demo")

    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    # Pin the value, not the shape: `len == 40 and isalnum()` accepts a hardcoded
    # constant, which is exactly what a mutation substituted.
    assert data["base_ref"] == head
    assert data["base_symbolic"] == "HEAD"
    assert data["slug"] == "demo"
    assert data["branch"] == "demo"
    assert data["scale"] == "standard"
    assert data["stage"] == "plan"
    assert data["max_rounds"] == 3
    assert data["gate_baseline"] == []


def test_init_refuses_to_overwrite(root: Path) -> None:
    assert _init(root, "demo").returncode == 0
    second = _init(root, "demo")
    assert second.returncode != 0
    assert "already exists" in second.stderr


def test_init_rejects_bad_scale_and_bad_slug(root: Path) -> None:
    bad_scale = _init(root, "demo", "--scale", "enormous")
    assert bad_scale.returncode != 0
    assert "light|standard|full" in bad_scale.stderr

    bad_slug = _init(root, "Not_A_Slug")
    assert bad_slug.returncode != 0
    assert "invalid slug" in bad_slug.stderr


def test_init_requires_base(root: Path) -> None:
    result = _run("init", "demo", root=root)
    assert result.returncode != 0
    # The exact guard, not just "--base": the downstream "cannot resolve --base ''"
    # error contains that substring too, so the loose form passed with the guard
    # deleted.
    assert "--base <ref> is required" in result.stderr


def test_init_rejects_unresolvable_base(root: Path) -> None:
    result = _run("init", "demo", "--base", "no-such-ref-xyz", root=root)
    assert result.returncode != 0
    assert "cannot resolve" in result.stderr


@pytest.mark.parametrize(
    "args", [("init", "x", "--base"), ("init", "x", "--scale"), ("adopt", "x", "--base")]
)
def test_a_flag_missing_its_value_says_so(root: Path, args: tuple[str, ...]) -> None:
    """`shift 2` on a trailing flag trips `set -e` before any message is printed."""
    result = _run(*args, root=root)
    assert result.returncode != 0
    assert "needs a value" in result.stderr


# ------------------------------------------------------------------------ resolve


def test_resolve_skips_slug_without_manifest(root: Path) -> None:
    """The f1-port-thread case: a review-only directory must not win the race."""
    assert _init(root, "real-slug").returncode == 0

    # Named to sort BEFORE the real slug so a glob-order implementation cannot
    # accidentally pass, and pinned strictly newer so the mtime path is what is
    # actually under test.
    stray = root / "aaa-review-only"
    stray.mkdir()
    (stray / "review-code.md").write_text("findings\n")
    newer = (root / "real-slug" / "flow.json").stat().st_mtime + 10
    os.utime(stray / "review-code.md", (newer, newer))
    os.utime(stray, (newer, newer))

    result = _run("resolve", root=root)
    assert result.returncode == 0
    assert result.stdout.strip() == "real-slug"


def test_resolve_picks_the_newest_manifest(root: Path) -> None:
    assert _init(root, "aaa-older").returncode == 0
    # Sorts LAST, so "return the first glob entry" cannot fake this.
    assert _init(root, "zzz-newer").returncode == 0

    newer = (root / "aaa-older" / "flow.json").stat().st_mtime + 10
    os.utime(root / "zzz-newer" / "flow.json", (newer, newer))

    assert _run("resolve", root=root).stdout.strip() == "zzz-newer"


def test_resolve_names_adopt_when_nothing_has_a_manifest(root: Path) -> None:
    (root / "legacy").mkdir()
    result = _run("resolve", root=root)
    assert result.returncode != 0
    assert "no slug has a flow.json" in result.stderr


def test_resolve_returns_and_validates_an_explicit_slug(root: Path) -> None:
    _init(root, "demo")
    ok = _run("resolve", "demo", root=root)
    assert ok.returncode == 0
    assert ok.stdout.strip() == "demo"

    missing = _run("resolve", "never-created", root=root)
    assert missing.returncode != 0
    assert "no manifest for 'never-created'" in missing.stderr


@pytest.mark.parametrize("subcmd", ["resolve", "get", "set", "phase", "artifact"])
def test_slugs_cannot_escape_the_plans_root(root: Path, subcmd: str) -> None:
    """`slug_dir` concatenates onto the root, so validation must gate every path."""
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "flow.json").write_text('{"slug":"outside","stage":"plan"}')

    result = _run(subcmd, "../outside", "stage=build", root=root)
    assert result.returncode != 0
    assert "invalid slug" in result.stderr
    assert json.loads((outside / "flow.json").read_text())["stage"] == "plan"


# -------------------------------------------------------------------- get and set


def test_get_and_set_roundtrip(root: Path) -> None:
    _init(root, "demo")
    assert _run("get", "demo", "scale", root=root).stdout.strip() == "standard"

    assert _run("set", "demo", "scale=full", root=root).returncode == 0
    assert _run("get", "demo", "scale", root=root).stdout.strip() == "full"


def test_get_distinguishes_an_empty_field_from_a_missing_one(root: Path) -> None:
    """`jq -e` exits 1 on null/false, so a present-but-empty field looked absent."""
    _init(root, "demo")

    present = _run("get", "demo", "gate_baseline", root=root)
    assert present.returncode == 0
    assert present.stdout.strip() == "[]"

    absent = _run("get", "demo", "nonesuch", root=root)
    assert absent.returncode != 0
    assert "no such key" in absent.stderr


def test_set_rejects_invalid_scale_and_stage(root: Path) -> None:
    _init(root, "demo")
    assert _run("set", "demo", "scale=huge", root=root).returncode != 0
    assert _run("set", "demo", "stage=marinating", root=root).returncode != 0
    assert _run("get", "demo", "scale", root=root).stdout.strip() == "standard"


def test_set_refuses_structural_keys(root: Path) -> None:
    """`set phases=oops` used to replace the array with a string and exit 0."""
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")

    result = _run("set", "legacy", "phases=oops", root=root)
    assert result.returncode != 0
    assert "not settable" in result.stderr
    assert isinstance(_manifest(root, "legacy")["phases"], list)


def test_set_keeps_max_rounds_numeric(root: Path) -> None:
    _init(root, "demo")
    assert _run("set", "demo", "max_rounds=3", root=root).returncode == 0
    assert _manifest(root, "demo")["max_rounds"] == 3


# ---------------------------------------------------------------------- adopt


def test_adopt_infers_every_heading_shape(root: Path) -> None:
    _plan_with_phases(root, "legacy")
    assert _adopt(root, "legacy").returncode == 0

    phases = _manifest(root, "legacy")["phases"]
    assert [p["n"] for p in phases] == [1, 2, 3, 4]
    assert phases[0]["title"] == "manifest layer"
    assert phases[1]["title"] == "base ref"
    assert phases[2]["title"] == "gates"
    assert phases[3]["title"] == ""
    assert all(p["status"] == "todo" and p["round"] == 0 for p in phases)


def test_adopt_requires_a_plan(root: Path) -> None:
    """A review-only directory is the shape `resolve` skips; adopting one would
    hand it a manifest and let it win."""
    d = root / "review-only"
    d.mkdir()
    (d / "review-code.md").write_text("findings\n")

    result = _adopt(root, "review-only")
    assert result.returncode != 0
    assert "no plan.md" in result.stderr
    assert not (d / "flow.json").exists()


def test_a_plan_with_no_phase_headings_becomes_one_phase(root: Path) -> None:
    """The /flow:plan template emitted `## Steps` before phases existed, so 25 of
    the 30 plans on disk infer nothing. `phases: []` would leave every later
    phase/artifact call dead; refusing would dead-end those plans behind a
    hand-edit. One synthetic phase is the faithful reading — they are one lump."""
    for slug in ("steps-adopt", "steps-init"):
        d = root / slug
        d.mkdir()
        (d / "plan.md").write_text("# Old plan\n\n## Steps\n1. a thing\n2. another\n")

    assert _adopt(root, "steps-adopt").returncode == 0
    assert _init(root, "steps-init").returncode == 0

    for slug in ("steps-adopt", "steps-init"):
        phases = _manifest(root, slug)["phases"]
        assert [p["n"] for p in phases] == [1]
        assert phases[0]["title"] == slug
        # The point of the fallback: downstream calls must actually work.
        assert _run("phase", slug, "1", "status=building", root=root).returncode == 0
        assert _run("artifact", slug, "review-code", "1", root=root).returncode == 0


def test_adopt_ignores_phase_headings_inside_code_fences(root: Path) -> None:
    d = root / "fenced"
    d.mkdir()
    (d / "plan.md").write_text(
        "## Phase 1 — real\n\n```markdown\n## Phase 99 — just an example\n```\n"
    )
    assert _adopt(root, "fenced").returncode == 0
    assert [p["n"] for p in _manifest(root, "fenced")["phases"]] == [1]


def test_adopt_rejects_duplicate_phase_numbers(root: Path) -> None:
    """Two phases sharing an n make every per-phase lookup multi-valued, which
    produced an artifact filename containing a newline."""
    d = root / "dup"
    d.mkdir()
    (d / "plan.md").write_text("## Phase 1 — first take\n## Phase 1 — revised\n")

    result = _adopt(root, "dup")
    assert result.returncode != 0
    assert not (d / "flow.json").exists()


def test_adopt_validates_scale(root: Path) -> None:
    _plan_with_phases(root, "legacy")
    result = _adopt(root, "legacy", "--scale", "colossal")
    assert result.returncode != 0
    assert "light|standard|full" in result.stderr


def test_adopt_requires_an_existing_directory(root: Path) -> None:
    result = _adopt(root, "ghost")
    assert result.returncode != 0
    assert "no such slug directory" in result.stderr


def test_adopt_refuses_when_already_adopted(root: Path) -> None:
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")
    again = _adopt(root, "legacy")
    assert again.returncode != 0
    assert "already exists" in again.stderr


# ---------------------------------------------------------------------- phase


def test_next_round_is_scoped_to_one_phase(root: Path) -> None:
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")

    _run("phase", "legacy", "2", "--next-round", root=root)
    _run("phase", "legacy", "2", "--next-round", root=root)

    phases = {p["n"]: p for p in _manifest(root, "legacy")["phases"]}
    assert phases[2]["round"] == 2
    assert phases[1]["round"] == 0
    assert phases[3]["round"] == 0


def test_phase_status_kind_commit_and_blocked_on(root: Path) -> None:
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")

    assert (
        _run("phase", "legacy", "1", "status=done", "--commit", "abc1234", root=root)
    ).returncode == 0
    one = json.loads(_run("phase", "legacy", "1", root=root).stdout)
    assert one["status"] == "done"
    assert one["commits"] == ["abc1234"]

    assert _run("phase", "legacy", "2", "kind=verify", root=root).returncode == 0
    assert json.loads(_run("phase", "legacy", "2", root=root).stdout)["kind"] == "verify"

    _run("phase", "legacy", "3", "--blocked-on", "needs a product decision", root=root)
    three = json.loads(_run("phase", "legacy", "3", root=root).stdout)
    # --blocked-on implies the blocked status; a blocked phase that still reads
    # "todo" is invisible to the orchestrator.
    assert three["status"] == "blocked"
    assert three["blocked_on"] == "needs a product decision"


def test_phase_rejects_bad_input(root: Path) -> None:
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")

    for args, expected in [
        (("status=marinating",), "invalid status"),
        (("kind=nonsense",), "invalid kind"),
        (("--next_round",), "unknown argument"),
    ]:
        result = _run("phase", "legacy", "1", *args, root=root)
        assert result.returncode != 0, args
        assert expected in result.stderr, args

    non_numeric = _run("phase", "legacy", "one", "status=done", root=root)
    assert non_numeric.returncode != 0
    assert "positive integer" in non_numeric.stderr

    missing = _run("phase", "legacy", "9", "status=done", root=root)
    assert missing.returncode != 0
    assert "no phase 9" in missing.stderr


def test_commits_are_append_if_absent_and_keep_insertion_order(root: Path) -> None:
    """`unique` sorts, and later stages take the review baseline from the LAST
    commit — sorting hashes lexically would hand them an arbitrary one."""
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")

    for sha in ("fff0000", "aaa0000", "ccc0000", "aaa0000"):
        _run("phase", "legacy", "1", "--commit", sha, root=root)

    one = json.loads(_run("phase", "legacy", "1", root=root).stdout)
    assert one["commits"] == ["fff0000", "aaa0000", "ccc0000"]


def test_leading_zero_phase_numbers_are_normalised(root: Path) -> None:
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")

    _run("phase", "legacy", "01", "--next-round", root=root)
    assert json.loads(_run("phase", "legacy", "1", root=root).stdout)["round"] == 1

    padded = _run("artifact", "legacy", "review-code", "01", root=root).stdout.strip()
    plain = _run("artifact", "legacy", "review-code", "1", root=root).stdout.strip()
    assert padded == plain


def test_concurrent_mutations_are_serialised(root: Path) -> None:
    """Without a lock, 20 concurrent bumps landed 1 and lost 19, all exiting 0."""
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")

    procs = [
        subprocess.Popen(
            [str(SCRIPT), "phase", "legacy", "1", "--next-round"],
            cwd=str(REPO_ROOT),
            env={**os.environ, "FLOW_ROOT": str(root)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(20)
    ]
    assert all(p.wait() == 0 for p in procs)

    assert json.loads(_run("phase", "legacy", "1", root=root).stdout)["round"] == 20


# -------------------------------------------------------------------- artifact


def test_artifact_paths_carry_phase_and_round(root: Path) -> None:
    """Without both axes, phase 1 round 1 and phase 4 round 1 are the same file."""
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")
    _run("phase", "legacy", "2", "--next-round", root=root)

    for kind, stem in [("review-code", "review-code"), ("review-code-response", "review-code-response")]:
        p1 = _run("artifact", "legacy", kind, "1", root=root).stdout.strip()
        p2 = _run("artifact", "legacy", kind, "2", root=root).stdout.strip()
        assert Path(p1).name == f"{stem}-p1-r0.md"
        assert Path(p2).name == f"{stem}-p2-r1.md"


def test_artifact_panel_includes_the_lens(root: Path) -> None:
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")

    truth = _run(
        "artifact", "legacy", "review-code-panel", "1", "codebase-truth", root=root
    ).stdout.strip()
    conv = _run(
        "artifact", "legacy", "review-code-panel", "1", "conventions", root=root
    ).stdout.strip()

    assert Path(truth).name == "review-code-panel-codebase-truth-p1-r0.md"
    assert truth != conv

    assert _run("artifact", "legacy", "review-code-panel", "1", root=root).returncode != 0


@pytest.mark.parametrize(
    "args,expected",
    [
        (("plan",), "plan.md"),
        (("review-plan",), "review-plan.md"),
        (("review-plan-response",), "review-plan-response.md"),
        (("review-plan-panel", "", "conventions"), "review-plan-panel-conventions.md"),
        (("verify", "2"), "verify-p2.md"),
        # The panel's diff. Dropping `diff` from the phase/round resolver arm alone
        # leaves this printing diff-p-r.patch at exit 0, so every round of every
        # phase writes one filename and round 2 silently clobbers round 1 — the
        # lens then reviews the wrong diff.
        (("diff", "2"), "diff-p2-r0.patch"),
    ],
)
def test_artifact_kind_paths(root: Path, args: tuple[str, ...], expected: str) -> None:
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")
    result = _run("artifact", "legacy", *args, root=root)
    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()).name == expected


def test_artifact_rejects_bad_kinds_and_missing_phases(root: Path) -> None:
    """A failed lookup must exit non-zero, not print review-code-p9-r.md."""
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")

    # Paired with the message, not just `returncode != 0`: a bare non-zero passes
    # for any failure, including one from a different cause. Deleting the whole
    # `diff)` printf arm makes it an unknown kind — still non-zero, still green
    # under the weaker assertion.
    for args, expected in [
        (("review-code", "9"), "has no phase 9"),
        (("verify", "9"), "has no phase 9"),
        (("nonesuch",), "unknown kind"),
        (("diff", "9"), "has no phase 9"),
        (("diff",), "needs a phase number"),
        (("review-plan-panel", ""), "needs a lens"),
    ]:
        result = _run("artifact", "legacy", *args, root=root)
        assert result.returncode != 0, args
        assert expected in result.stderr, f"{args}: {result.stderr!r}"
        assert "-r.md" not in result.stdout
        assert "-r.patch" not in result.stdout


# ------------------------------------------------------------- durability


def test_a_failing_command_never_truncates_the_manifest(root: Path) -> None:
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")
    manifest = root / "legacy" / "flow.json"
    before = manifest.read_bytes()

    assert _run("phase", "legacy", "1", "status=bogus", root=root).returncode != 0
    assert _run("phase", "legacy", "42", "--next-round", root=root).returncode != 0
    assert _run("set", "legacy", "scale=colossal", root=root).returncode != 0

    assert manifest.read_bytes() == before
    assert json.loads(manifest.read_text())["phases"]


def test_unparseable_manifest_is_not_replaced_with_an_empty_file(root: Path) -> None:
    """The write_json empty-output guard, via the one path that reaches it.

    ``set`` has no pre-flight parse, so a corrupt manifest makes ``jq`` fail
    *inside* the ``jq … | write_json`` pipeline. A failing producer closes stdin
    cleanly, so without the guard write_json would mv a zero-byte file over the
    manifest — turning a recoverable hand-edit into a destroyed slug.
    """
    _init(root, "demo")
    manifest = root / "demo" / "flow.json"
    corrupt = '{ "slug": "demo", oops\n'
    manifest.write_text(corrupt)

    result = _run("set", "demo", "stage=build", root=root)

    assert result.returncode != 0
    assert manifest.read_text() == corrupt, "the corrupt manifest was overwritten"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to a read-only directory")
def test_phase_fails_loudly_when_the_manifest_cannot_be_written(root: Path) -> None:
    """Reporting success while the manifest is untouched is the worst outcome for
    an orchestration CLI, and no other test covers write-failure propagation."""
    _plan_with_phases(root, "legacy")
    _adopt(root, "legacy")
    manifest = root / "legacy" / "flow.json"
    before = manifest.read_bytes()

    (root / "legacy").chmod(0o555)
    try:
        result = _run("phase", "legacy", "1", "status=done", root=root)
    finally:
        (root / "legacy").chmod(0o755)

    assert result.returncode != 0
    assert manifest.read_bytes() == before


# ------------------------------------------------------------------- base ref


def _fixture_repo(tmp_path: Path) -> Path:
    """A throwaway repo, so the ancestry cases can be built rather than found."""
    origin = tmp_path / "repo"
    origin.mkdir()
    _git("init", "-q", "-b", "main", cwd=origin)
    _git("config", "user.email", "t@example.com", cwd=origin)
    _git("config", "user.name", "t", cwd=origin)
    (origin / "f.txt").write_text("one\n")
    _git("add", "-A", cwd=origin)
    _git("commit", "-qm", "one", cwd=origin)
    return origin


def test_base_prints_the_pinned_sha(root: Path) -> None:
    _init(root, "demo")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert _run("base", "demo", root=root).stdout.strip() == head


def test_check_passes_when_the_base_is_an_ancestor(tmp_path: Path, root: Path) -> None:
    origin = _fixture_repo(tmp_path)
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(origin), capture_output=True, text=True, check=True,
    ).stdout.strip()
    (origin / "f.txt").write_text("two\n")
    _git("commit", "-qam", "two", cwd=origin)

    assert _run("init", "demo", "--base", base, root=root, cwd=origin).returncode == 0
    _run("set", "demo", "branch=main", root=root, cwd=origin)
    result = _run("check", "demo", root=root, cwd=origin)
    assert result.returncode == 0
    assert result.stdout.strip() == base


def test_check_refuses_when_head_is_on_the_wrong_branch(
    tmp_path: Path, root: Path
) -> None:
    """The manifest is shared by every worktree, so ancestry alone is not enough —
    any branch descended from the base would satisfy it."""
    origin = _fixture_repo(tmp_path)
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(origin), capture_output=True, text=True, check=True,
    ).stdout.strip()

    _git("switch", "-q", "-c", "somewhere-else", cwd=origin)
    (origin / "f.txt").write_text("elsewhere\n")
    _git("commit", "-qam", "elsewhere", cwd=origin)

    _run("init", "demo", "--base", base, root=root, cwd=origin)
    _run("set", "demo", "branch=the-real-branch", root=root, cwd=origin)

    result = _run("check", "demo", root=root, cwd=origin)
    assert result.returncode != 0
    assert "expects branch 'the-real-branch'" in result.stderr
    assert "somewhere-else" in result.stderr


def test_check_refuses_a_base_orphaned_by_a_squash_merge(
    tmp_path: Path, root: Path
) -> None:
    """This repo squash-merges. Once a parent branch lands, the pinned commit stops
    being an ancestor of HEAD and every three-dot base...HEAD diff would silently
    swallow all the unrelated main traffic since."""
    origin = _fixture_repo(tmp_path)

    # A side branch whose commit never lands verbatim — the squash-merge shape.
    _git("switch", "-q", "-c", "side", cwd=origin)
    (origin / "side.txt").write_text("side\n")
    _git("add", "-A", cwd=origin)
    _git("commit", "-qm", "side work", cwd=origin)
    orphan = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(origin), capture_output=True, text=True, check=True,
    ).stdout.strip()

    _git("switch", "-q", "main", cwd=origin)
    (origin / "side.txt").write_text("side\n")
    _git("add", "-A", cwd=origin)
    _git("commit", "-qm", "squashed side work", cwd=origin)

    (origin / "mine.txt").write_text("mine\n")
    _git("add", "-A", cwd=origin)
    _git("commit", "-qm", "my own work", cwd=origin)

    # Pinned by branch name, as a real plan would be — so base_symbolic is "side".
    assert _run("init", "demo", "--base", "side", root=root, cwd=origin).returncode == 0
    assert _manifest(root, "demo")["base_ref"] == orphan
    _run("set", "demo", "branch=main", root=root, cwd=origin)
    result = _run("check", "demo", root=root, cwd=origin)

    assert result.returncode != 0
    assert "no longer an ancestor" in result.stderr

    # The obvious remedy is a trap, and the message must say so. `git merge-base
    # HEAD <sym>` is the PRE-parent fork point: re-pinning there satisfies the
    # ancestry check while the squashed parent's file stays in base...HEAD.
    forkpoint = subprocess.run(
        ["git", "merge-base", "HEAD", "side"],
        cwd=str(origin), capture_output=True, text=True, check=True,
    ).stdout.strip()
    leaked = subprocess.run(
        ["git", "diff", "--name-only", f"{forkpoint}...HEAD"],
        cwd=str(origin), capture_output=True, text=True, check=True,
    ).stdout.split()
    assert "side.txt" in leaked, "fixture no longer reproduces the leak"

    assert "Do NOT reach for 'git merge-base HEAD side'" in result.stderr
    # And it must not hand over a copy-pasteable command that does exactly that.
    assert "base_ref=$(git merge-base" not in result.stderr


def test_check_reports_a_base_that_is_not_a_commit(tmp_path: Path, root: Path) -> None:
    origin = _fixture_repo(tmp_path)
    _run("init", "demo", "--base", "HEAD", root=root, cwd=origin)
    _run("set", "demo", "branch=main", root=root, cwd=origin)

    # Written directly: `set` now validates base_ref, so this state can only arise
    # from a hand-edit or a commit that has since been garbage-collected.
    manifest = root / "demo" / "flow.json"
    data = json.loads(manifest.read_text())
    data["base_ref"] = "0" * 40
    manifest.write_text(json.dumps(data))

    result = _run("check", "demo", root=root, cwd=origin)
    assert result.returncode != 0
    assert "not a commit" in result.stderr


def test_parent_inherits_the_base_from_the_parent_branch(root: Path) -> None:
    """Stacked work is the normal case once /flow:ship stops merging."""
    _init(root, "parent-slug")
    _run("set", "parent-slug", "branch=main", root=root)

    assert _run("init", "child-slug", "--parent", "parent-slug", root=root).returncode == 0
    child = _manifest(root, "child-slug")
    assert child["parent_slug"] == "parent-slug"
    assert child["base_symbolic"] == "main"


def test_explicit_base_wins_over_the_parent(root: Path) -> None:
    _init(root, "parent-slug")
    _run("set", "parent-slug", "branch=main", root=root)

    _run("init", "child-slug", "--parent", "parent-slug", "--base", "HEAD", root=root)
    assert _manifest(root, "child-slug")["base_symbolic"] == "HEAD"


def test_parent_must_exist_and_must_have_a_branch(root: Path) -> None:
    missing = _run("init", "child-slug", "--parent", "nope", root=root)
    assert missing.returncode != 0
    assert "no manifest for 'nope'" in missing.stderr

    # Parent exists but has not been built, so its branch does not either.
    _init(root, "parent-slug")
    unbuilt = _run("init", "child-slug", "--parent", "parent-slug", root=root)
    assert unbuilt.returncode != 0
    assert "does not exist yet" in unbuilt.stderr


def test_set_validates_base_ref_instead_of_storing_junk(root: Path) -> None:
    """`set base_ref=$(cmd-that-failed)` used to store "" and exit 0; the damage
    then surfaced as `git switch -c <branch> ""` two stages later."""
    _init(root, "demo")
    good = _manifest(root, "demo")["base_ref"]

    for bad in ("", "no-such-ref-xyz"):
        result = _run("set", "demo", f"base_ref={bad}", root=root)
        assert result.returncode != 0, bad
        assert "cannot resolve" in result.stderr
    assert _manifest(root, "demo")["base_ref"] == good


def test_base_refuses_a_base_orphaned_by_a_squash_merge(
    tmp_path: Path, root: Path
) -> None:
    """`check` guards the branch that exists; it cannot guard the one about to be
    created, because after `git switch -c <branch> <base>` the base is an ancestor
    by construction and every later check passes. Branching at an orphaned commit
    produces a PR that re-applies work already upstream, silently."""
    origin = _fixture_repo(tmp_path)

    _git("switch", "-q", "-c", "parent", cwd=origin)
    (origin / "p.txt").write_text("p\n")
    _git("add", "-A", cwd=origin)
    _git("commit", "-qm", "parent work", cwd=origin)
    parent_tip = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(origin), capture_output=True, text=True, check=True,
    ).stdout.strip()

    _run("init", "child", "--base", parent_tip, root=root, cwd=origin)
    # Squash-merge the parent and delete its branch — the normal end of a PR here.
    _git("switch", "-q", "main", cwd=origin)
    (origin / "p.txt").write_text("p\n")
    _git("add", "-A", cwd=origin)
    _git("commit", "-qm", "squash: parent work", cwd=origin)
    _git("branch", "-D", "parent", "-q", cwd=origin)

    result = _run("base", "child", root=root, cwd=origin)
    assert result.returncode != 0
    assert result.stdout.strip() == ""
    assert "contained in no branch" in result.stderr


def test_base_accepts_a_live_parent_branch(tmp_path: Path, root: Path) -> None:
    """The stacked case must keep working: an unmerged parent branch is a fine base."""
    origin = _fixture_repo(tmp_path)
    _git("switch", "-q", "-c", "parent", cwd=origin)
    (origin / "p.txt").write_text("p\n")
    _git("add", "-A", cwd=origin)
    _git("commit", "-qm", "parent work", cwd=origin)

    _run("init", "child", "--base", "parent", root=root, cwd=origin)
    result = _run("base", "child", root=root, cwd=origin)
    assert result.returncode == 0, result.stderr
    assert len(result.stdout.strip()) == 40


def test_base_refuses_an_unusable_ref_rather_than_printing_nothing(root: Path) -> None:
    _init(root, "demo")
    manifest = root / "demo" / "flow.json"
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "base_ref": ""}))

    result = _run("base", "demo", root=root)
    assert result.returncode != 0
    assert result.stdout.strip() == ""
    assert "no base_ref" in result.stderr


def test_init_without_base_or_parent_is_refused(root: Path) -> None:
    result = _run("init", "demo", root=root)
    assert result.returncode != 0
    assert "--base <ref> is required" in result.stderr


# ------------------------------------------------------- per-phase scope


def _phased(root: Path, slug: str, count: int = 3, cwd: Path | None = None) -> None:
    d = root / slug
    d.mkdir(exist_ok=True)
    (d / "plan.md").write_text(
        "".join(f"## Phase {i} — step {i}\nbody\n\n" for i in range(1, count + 1))
    )
    assert _adopt(root, slug, cwd=cwd).returncode == 0


def _repo_with_history(tmp_path: Path, n: int = 4) -> Path:
    """A throwaway repo with `n` commits.

    The phase-baseline cases need real ancestry. Reading it off this checkout's own
    history (HEAD~3) tied the suite to how many commits the clone happens to carry —
    green here, and a git error in a shallow clone or a fresh extraction.
    """
    origin = _fixture_repo(tmp_path)
    for i in range(2, n + 1):
        (origin / "f.txt").write_text(f"{i}\n")
        _git("add", "-A", cwd=origin)
        _git("commit", "-qm", f"c{i}", cwd=origin)
    return origin


def _sha_in(repo: Path, ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _sha(ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_next_walks_phases_in_order(root: Path) -> None:
    _phased(root, "demo")
    assert _run("next", "demo", root=root).stdout.strip() == "1"

    _run("phase", "demo", "1", "status=done", root=root)
    assert _run("next", "demo", root=root).stdout.strip() == "2"

    _run("phase", "demo", "2", "status=done", root=root)
    assert _run("next", "demo", root=root).stdout.strip() == "3"


def test_next_distinguishes_all_done_from_stuck(root: Path) -> None:
    """Opposite responses: one means ship, the other means the human is needed."""
    _phased(root, "done-slug", count=1)
    _run("phase", "done-slug", "1", "status=done", root=root)
    finished = _run("next", "done-slug", root=root)
    assert finished.returncode != 0
    assert "every phase" in finished.stderr

    _phased(root, "stuck-slug", count=1)
    _run("phase", "stuck-slug", "1", "--blocked-on", "waiting on pricing", root=root)
    stuck = _run("next", "stuck-slug", root=root)
    assert stuck.returncode != 0
    assert "waiting on pricing" in stuck.stderr, "the blocker must be reported verbatim"


def test_phases_are_sequential_by_default(root: Path) -> None:
    """Skipping a blocked phase is only sound if the plan said which phases are
    independent — so the default must be that none are. Adoption has to populate
    this; an empty depends_on made `next`'s guard dead code."""
    _phased(root, "demo")
    deps = {p["n"]: p["depends_on"] for p in _manifest(root, "demo")["phases"]}
    assert deps == {1: [], 2: [1], 3: [2]}


def test_next_will_not_step_over_a_blocked_prerequisite(root: Path) -> None:
    _phased(root, "demo")
    _run("phase", "demo", "1", "status=done", root=root)
    _run("phase", "demo", "2", "--blocked-on", "undecided", root=root)

    result = _run("next", "demo", root=root)
    assert result.returncode != 0
    assert "undecided" in result.stderr


def test_declared_independence_re_enables_the_skip(root: Path) -> None:
    _phased(root, "demo")
    _run("phase", "demo", "1", "status=done", root=root)
    _run("phase", "demo", "2", "--blocked-on", "undecided", root=root)
    assert _run("phase", "demo", "3", "--depends-on", "none", root=root).returncode == 0

    assert _run("next", "demo", root=root).stdout.strip() == "3"


def test_depends_on_accepts_a_list(root: Path) -> None:
    _phased(root, "demo")
    _run("phase", "demo", "3", "--depends-on", "1,2", root=root)
    deps = {p["n"]: p["depends_on"] for p in _manifest(root, "demo")["phases"]}
    assert deps[3] == [1, 2]
    assert _run("phase", "demo", "3", "--depends-on", "one,two", root=root).returncode != 0


def test_starting_a_blocked_or_unready_phase_is_refused(root: Path) -> None:
    """Passing an explicit phase number bypasses `next`, so the guard has to live
    on the transition — otherwise `/flow:build 2` starts a blocked phase and
    switches branches before anything notices."""
    _phased(root, "demo")
    _run("phase", "demo", "2", "--blocked-on", "undecided", root=root)

    blocked = _run("phase", "demo", "2", "status=building", root=root)
    assert blocked.returncode != 0
    assert "blocked on: undecided" in blocked.stderr

    unmet = _run("phase", "demo", "3", "status=building", root=root)
    assert unmet.returncode != 0
    assert "depends on phase(s) 2" in unmet.stderr


def test_moving_off_blocked_clears_the_question(root: Path) -> None:
    _phased(root, "demo")
    _run("phase", "demo", "1", "--blocked-on", "undecided", root=root)
    _run("phase", "demo", "1", "status=todo", root=root)
    one = json.loads(_run("phase", "demo", "1", root=root).stdout)
    assert one["blocked_on"] is None
    assert one["status"] == "todo"


def test_out_of_order_work_does_not_widen_a_phase_review(
    tmp_path: Path, root: Path
) -> None:
    """Build 1, build 3, resume 2. Deriving phase 2's base from "the previous
    phase's last commit" would hand it phase 1's commit — so the diff would
    swallow phase 3, which was already reviewed."""
    repo = _repo_with_history(tmp_path)
    _phased(root, "demo", cwd=repo)
    _run("phase", "demo", "3", "--depends-on", "none", root=root, cwd=repo)
    _run("set", "demo", f"base_ref={_sha_in(repo, 'HEAD~3')}", root=root, cwd=repo)

    _run("phase", "demo", "1", "status=building", root=root, cwd=repo)
    _run("phase", "demo", "1", "status=done", "--commit",
         _sha_in(repo, "HEAD~2"), root=root, cwd=repo)
    _run("phase", "demo", "3", "status=building", root=root, cwd=repo)
    _run("phase", "demo", "3", "status=done", "--commit",
         _sha_in(repo, "HEAD~1"), root=root, cwd=repo)
    _run("phase", "demo", "2", "status=building", root=root, cwd=repo)

    two = json.loads(_run("phase", "demo", "2", root=root, cwd=repo).stdout)
    assert two["base_at"] == _sha_in(repo, "HEAD"), "stamped when work starts"
    assert (
        _run("base", "demo", "--phase", "2", root=root, cwd=repo).stdout.strip()
        == _sha_in(repo, "HEAD")
    )


def test_the_frozen_baseline_survives_further_rounds(root: Path) -> None:
    _phased(root, "demo")
    _run("phase", "demo", "1", "status=building", root=root)
    first = _run("base", "demo", "--phase", "1", root=root).stdout.strip()

    _run("phase", "demo", "1", "--commit", _sha("HEAD"), root=root)
    _run("phase", "demo", "1", "--next-round", root=root)
    _run("phase", "demo", "1", "status=building", root=root)

    assert _run("base", "demo", "--phase", "1", root=root).stdout.strip() == first


def test_phase_review_base_is_the_previous_phase_not_the_slug_base(
    tmp_path: Path, root: Path
) -> None:
    """Phase 4 reviewed from the slug base would re-read phases 1-3 and pay Sol's
    ~6 minutes to re-derive findings already triaged."""
    repo = _repo_with_history(tmp_path)
    _phased(root, "demo", cwd=repo)
    _run("set", "demo", f"base_ref={_sha_in(repo, 'HEAD~3')}", root=root, cwd=repo)
    _run("phase", "demo", "1", "status=done", "--commit",
         _sha_in(repo, "HEAD~2"), root=root, cwd=repo)
    _run("phase", "demo", "2", "status=done", "--commit",
         _sha_in(repo, "HEAD~1"), root=root, cwd=repo)

    def base(*a: str) -> str:
        return _run("base", "demo", *a, root=root, cwd=repo).stdout.strip()

    assert base("--phase", "1") == _sha_in(repo, "HEAD~3")
    assert base("--phase", "2") == _sha_in(repo, "HEAD~2")
    assert base("--phase", "3") == _sha_in(repo, "HEAD~1")
    # Without --phase it is still the slug base, for whole-branch use.
    assert base() == _sha_in(repo, "HEAD~3")


def test_phase_review_base_skips_a_phase_that_produced_no_commits(
    tmp_path: Path, root: Path
) -> None:
    """A verify- or decision-kind phase contributes nothing. `.commits[-1]` on an
    empty array is null, and a trailing null used to win `last`, dragging the
    baseline all the way back to the slug base."""
    repo = _repo_with_history(tmp_path)
    _phased(root, "demo", cwd=repo)
    _run("set", "demo", f"base_ref={_sha_in(repo, 'HEAD~3')}", root=root, cwd=repo)
    _run("phase", "demo", "1", "status=done", "--commit",
         _sha_in(repo, "HEAD~2"), root=root, cwd=repo)
    _run("phase", "demo", "2", "kind=verify", "status=done", root=root, cwd=repo)

    assert (
        _run("base", "demo", "--phase", "3", root=root, cwd=repo).stdout.strip()
        == _sha_in(repo, "HEAD~2")
    )


def test_rounds_and_phases_never_collide_in_artifact_names(root: Path) -> None:
    _phased(root, "demo")
    _run("phase", "demo", "1", "--next-round", root=root)
    _run("phase", "demo", "3", "--next-round", root=root)
    _run("phase", "demo", "3", "--next-round", root=root)

    names = {
        (n, kind): Path(
            _run("artifact", "demo", kind, n, root=root).stdout.strip()
        ).name
        for n in ("1", "2", "3")
        for kind in ("review-code", "review-code-response")
    }
    assert names[("1", "review-code")] == "review-code-p1-r1.md"
    assert names[("2", "review-code")] == "review-code-p2-r0.md"
    assert names[("3", "review-code")] == "review-code-p3-r2.md"
    assert names[("3", "review-code-response")] == "review-code-response-p3-r2.md"
    assert len(set(names.values())) == len(names)


# --------------------------------------------------------------------- resync


def test_resync_folds_in_phases_added_after_init(root: Path) -> None:
    """init parses plan.md at plan time, but /flow:plan-address rewrites plan.md —
    that is its whole job. Without a repair path the manifest is permanently wrong
    the first time a review says "phase 2 is really two phases"."""
    _phased(root, "demo", count=2)
    _run("phase", "demo", "1", "status=building", root=root)
    _run("phase", "demo", "1", "status=done", "--commit", _sha("HEAD"), root=root)
    _run("phase", "demo", "1", "--next-round", root=root)

    (root / "demo" / "plan.md").write_text(
        "## Phase 1 — step 1\n\n## Phase 2 — split a\n\n## Phase 3 — split b\n"
    )
    result = _run("resync", "demo", root=root)
    assert result.returncode == 0, result.stderr

    phases = {p["n"]: p for p in _manifest(root, "demo")["phases"]}
    assert set(phases) == {1, 2, 3}
    # Progress survives; only the shape is re-read.
    assert phases[1]["status"] == "done"
    assert phases[1]["round"] == 1
    assert len(phases[1]["commits"]) == 1
    assert phases[3]["status"] == "todo"
    assert phases[3]["title"] == "split b"


def test_resync_refuses_to_orphan_reviewed_work(root: Path) -> None:
    _phased(root, "demo", count=2)
    _run("phase", "demo", "2", "status=building", root=root)
    _run("phase", "demo", "2", "--commit", _sha("HEAD"), root=root)

    (root / "demo" / "plan.md").write_text("## Phase 1 — step 1\n")
    result = _run("resync", "demo", root=root)

    assert result.returncode != 0
    assert "have commits but are gone" in result.stderr
    assert len(_manifest(root, "demo")["phases"]) == 2, "manifest left untouched"


def test_round_is_readable_for_the_max_rounds_guard(root: Path) -> None:
    """code-address escalates when round reaches max_rounds; `get` cannot reach
    into .phases[], so the guard had only one operand."""
    _phased(root, "demo", count=1)
    assert _run("round", "demo", "1", root=root).stdout.strip() == "0"
    _run("phase", "demo", "1", "--next-round", root=root)
    assert _run("round", "demo", "1", root=root).stdout.strip() == "1"
    assert _run("get", "demo", "max_rounds", root=root).stdout.strip() == "3"


def test_unblock_is_a_documented_return_path(root: Path) -> None:
    _phased(root, "demo", count=1)
    _run("phase", "demo", "1", "--blocked-on", "which table?", root=root)
    assert _run("phase", "demo", "1", "--unblock", root=root).returncode == 0

    one = json.loads(_run("phase", "demo", "1", root=root).stdout)
    assert one["status"] == "todo"
    assert one["blocked_on"] is None


# ----------------------------------------------------------------------- gates


def _gate_repo(
    tmp_path: Path, root: Path, *touched: str, slug: str = "demo"
) -> subprocess.CompletedProcess[str]:
    """A repo whose working tree carries `touched`, then `gates` run against it."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    origin = _fixture_repo(tmp_path)
    _run("init", slug, "--base", "HEAD", root=root, cwd=origin)
    # gates asserts the manifest's branch, like every other stage that reads a diff.
    _run("set", slug, "branch=main", root=root, cwd=origin)

    for rel in touched:
        p = origin / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x\n")
    return _run("gates", slug, root=root, cwd=origin)


def _commands(result: subprocess.CompletedProcess[str]) -> list[str]:
    """Gate commands only. stdout carries nothing else — preflight notes and the
    known-red baseline go to stderr, so the agent's contract ("run every line of
    stdout") needs no filter of its own."""
    return [
        ln for ln in result.stdout.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]


def _repo_with(tmp_path: Path, root: Path, files: dict[str, str], *touched: str,
               slug: str = "demo") -> subprocess.CompletedProcess[str]:
    """A repo whose committed tree carries `files`, then `touched` are changed."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    origin = _fixture_repo(tmp_path)
    for rel, body in files.items():
        p = origin / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    subprocess.run(["git", "add", "-A"], cwd=origin, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "setup", "--no-gpg-sign", "--allow-empty"],
        cwd=origin, check=True, capture_output=True,
    )
    _run("init", slug, "--base", "HEAD", root=root, cwd=origin)
    _run("set", slug, "branch=main", root=root, cwd=origin)
    for rel in touched:
        p = origin / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x\n")
    return _run("gates", slug, root=root, cwd=origin)


PYPROJECT = '[project]\nname = "x"\n[tool.ruff]\n[tool.mypy]\nstrict = true\n'


def test_help_works_outside_a_git_repo(tmp_path: Path) -> None:
    """The first thing anyone runs after installing, and often from wherever they
    happened to be. Resolving the plans root before dispatch answered a request for
    the usage text with "not inside a git repository"."""
    plain = tmp_path / "nowhere"
    plain.mkdir()
    env = dict(os.environ)
    env.pop("FLOW_ROOT", None)
    result = subprocess.run(
        [str(SCRIPT), "help"], cwd=plain, env=env,
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "flow init <slug>" in result.stdout
    assert "not inside a git repository" not in result.stderr


def test_setup_warns_when_the_plans_tree_is_not_ignored(
    tmp_path: Path, root: Path
) -> None:
    """The plans root lives inside the repo, so an un-ignored .flow/ makes flow's
    own plan.md a changed file — it then matches the repo's own gate rules and the
    loop starts gating itself. Verified: a `*.md` rule fired on plan.md."""
    origin = _fixture_repo(tmp_path)
    (origin / ".flow" / "plans" / "demo").mkdir(parents=True)
    (origin / ".flow" / "plans" / "demo" / "plan.md").write_text("## Phase 1 — x\nb\n")

    noisy = _run("adopt", "demo", "--base", "HEAD",
                 root=origin / ".flow" / "plans", cwd=origin)
    assert noisy.returncode == 0
    assert "not gitignored" in noisy.stderr, noisy.stderr

    (origin / ".gitignore").write_text(".flow/\n")
    (origin / ".flow" / "plans" / "demo" / "flow.json").unlink()
    quiet = _run("adopt", "demo", "--base", "HEAD",
                 root=origin / ".flow" / "plans", cwd=origin)
    assert quiet.returncode == 0
    assert "not gitignored" not in quiet.stderr, quiet.stderr


def test_python_gates_need_both_a_python_change_and_a_python_repo(
    tmp_path: Path, root: Path
) -> None:
    """Detection fires on the intersection. Either half alone yields a gate that
    cannot observe the change, or one that cannot run at all."""
    both = _commands(
        _repo_with(tmp_path / "a", root, {"pyproject.toml": PYPROJECT, "tests/t.py": ""},
                   "src/thing.py")
    )
    assert any("pytest tests/ -q" in c for c in both), both
    assert any("ruff check ." in c for c in both), both
    assert any("mypy ." in c for c in both), both

    # A Python change in a repo with no Python packaging gets no Python gates.
    no_repo = _commands(_repo_with(tmp_path / "b", root, {}, "src/thing.py", slug="d2"))
    assert all("pytest" not in c for c in no_repo), no_repo

    # A Python repo, but the diff never touched Python.
    no_change = _commands(
        _repo_with(tmp_path / "c", root, {"pyproject.toml": PYPROJECT, "tests/t.py": ""},
                   "README.md", slug="d3")
    )
    assert all("pytest" not in c for c in no_change), no_change


def test_a_tool_the_repo_never_configured_gets_no_gate(
    tmp_path: Path, root: Path
) -> None:
    """A gate for an unconfigured tool fails for the wrong reason, which is worse
    than not running it: the stage cannot tell a real defect from a missing dep."""
    cmds = _commands(
        _repo_with(tmp_path, root, {"pyproject.toml": '[project]\nname = "x"\n'},
                   "src/thing.py")
    )
    assert all("ruff" not in c for c in cmds), cmds
    assert all("mypy" not in c for c in cmds), cmds
    # …and with no tests/ directory, no pytest either.
    assert all("pytest" not in c for c in cmds), cmds


def test_the_package_manager_comes_from_the_lockfile(
    tmp_path: Path, root: Path
) -> None:
    """Guessing npm where the repo pins pnpm fails with EUSAGE, which reads as a
    broken gate rather than a wrong one."""
    pkg = '{"scripts": {"lint": "x", "test": "y"}}'
    pnpm = _commands(
        _repo_with(tmp_path / "a", root,
                   {"package.json": pkg, "pnpm-lock.yaml": ""}, "src/a.ts")
    )
    assert "pnpm run lint" in pnpm, pnpm
    assert all(c.split()[0] != "npm" for c in pnpm), pnpm

    npm = _commands(
        _repo_with(tmp_path / "b", root,
                   {"package.json": pkg, "package-lock.json": ""}, "src/a.ts",
                   slug="d2")
    )
    assert "npm run lint" in npm, npm

    yarn = _commands(
        _repo_with(tmp_path / "c", root,
                   {"package.json": pkg, "yarn.lock": ""}, "src/a.ts", slug="d3")
    )
    assert "yarn run lint" in yarn, yarn


def test_only_scripts_the_package_declares_are_run(tmp_path: Path, root: Path) -> None:
    """`npm run typecheck` on a package that has no typecheck script exits non-zero
    — a red gate about nothing."""
    cmds = _commands(
        _repo_with(tmp_path, root,
                   {"package.json": '{"scripts": {"lint": "x"}}'}, "src/a.ts")
    )
    assert "npm run lint" in cmds, cmds
    assert all("typecheck" not in c for c in cmds), cmds
    assert all("build" not in c for c in cmds), cmds


def test_the_js_test_gate_escapes_watch_mode(tmp_path: Path, root: Path) -> None:
    """vitest and jest both default to watching. A gate that never exits hangs the
    stage instead of failing it, which reads as a stall, not a result."""
    cmds = _commands(
        _repo_with(tmp_path, root,
                   {"package.json": '{"scripts": {"test": "vitest"}}'}, "src/a.ts")
    )
    assert "npm run test -- --run" in cmds, cmds


def test_the_changed_shell_script_is_the_one_checked(
    tmp_path: Path, root: Path
) -> None:
    """Reducing every match to a flag emitted `bash -n` for a fixed file whatever
    changed — a green result about a file nobody touched."""
    cmds = _commands(_repo_with(tmp_path, root, {}, "scripts/a.sh", "scripts/b.sh"))
    assert "bash -n 'scripts/a.sh'" in cmds
    assert "bash -n 'scripts/b.sh'" in cmds


def test_a_gates_conf_replaces_detection_entirely(tmp_path: Path, root: Path) -> None:
    """Merging the two would leave a repo unable to turn a detected gate off, and a
    gate you cannot remove is one you will learn to ignore."""
    cmds = _commands(
        _repo_with(
            tmp_path, root,
            {
                "pyproject.toml": PYPROJECT,
                "tests/t.py": "",
                ".flow/gates.conf": "*.py\tmake check\n",
            },
            "src/thing.py",
        )
    )
    assert cmds == ["make check"], cmds


def test_a_conf_rule_fires_only_when_its_glob_matches(
    tmp_path: Path, root: Path
) -> None:
    conf = "src/*\tmake src\ndocs/*\tmake docs\n"
    cmds = _commands(
        _repo_with(tmp_path, root, {".flow/gates.conf": conf}, "src/thing.py")
    )
    assert cmds == ["make src"], cmds


def test_a_conf_command_is_emitted_once_however_many_paths_match(
    tmp_path: Path, root: Path
) -> None:
    """A gate listed twice costs a full run and reads as though it meant something."""
    cmds = _commands(
        _repo_with(tmp_path, root, {".flow/gates.conf": "*.py\tmake check\n"},
                   "a.py", "b.py", "c.py")
    )
    assert cmds == ["make check"], cmds


def test_a_malformed_conf_rule_is_reported_not_silently_dropped(
    tmp_path: Path, root: Path
) -> None:
    """A rule with no tab is the likely typo. Skipping it silently means the gate
    the author thought they wrote never runs and never says so."""
    result = _repo_with(
        tmp_path, root,
        {".flow/gates.conf": "*.py make check\n*.md\tmake docs\n"}, "a.py", "b.md",
    )
    assert "SKIPPED" in result.stderr, result.stderr
    assert _commands(result) == ["make docs"]


def test_an_empty_gate_set_is_stated_rather_than_silent(
    tmp_path: Path, root: Path
) -> None:
    """Silence reads as 'gates passed'."""
    result = _repo_with(tmp_path, root, {}, "README.md")
    assert "no gates apply for this diff" in result.stdout
    assert _commands(result) == []


def test_gates_sees_uncommitted_and_untracked_work(tmp_path: Path, root: Path) -> None:
    """build and address run gates BEFORE committing, so a three-dot diff between
    committed trees cannot see the very changes being gated."""
    cmds = _commands(_repo_with(tmp_path, root, {}, "scripts/brand-new.sh"))
    assert "bash -n 'scripts/brand-new.sh'" in cmds


def test_gates_warn_when_the_toolchain_is_missing(tmp_path: Path, root: Path) -> None:
    """A gate that runs against the wrong interpreter is worse than one that does
    not run: it produces a result nobody can act on."""
    result = _repo_with(
        tmp_path, root, {"pyproject.toml": PYPROJECT, "tests/t.py": ""}, "src/a.py"
    )
    assert "PREFLIGHT" in result.stderr, result.stderr
    assert ".venv" in result.stderr
    # The warning goes to stderr; stdout stays runnable commands only.
    assert "PREFLIGHT" not in result.stdout


COMMANDS = REPO_ROOT / "commands" / "flow"


@pytest.mark.parametrize("name", ["build.md", "code-address.md"])
def test_the_build_stages_delegate_their_gates(name: str) -> None:
    """The CLI tests would stay green if a prompt omitted or malformed the call —
    they only exercise flow.sh directly. This is the seam between them."""
    text = (COMMANDS / name).read_text()
    assert 'flow gates "$SLUG" --phase "$N"' in text

    # The old hardcoded list is the one-fact-three-copies defect this replaced.
    for stale in (
        ".venv/bin/python -m pytest tests/ -q`",
        ".venv/bin/python -m mypy --strict solo/`",
    ):
        assert stale not in text, f"{name} still carries its own gate list"


@pytest.mark.parametrize(
    "name", ["build.md", "code-review.md", "code-address.md", "plan-review.md", "plan-address.md"]
)
def test_every_stage_resolves_the_slug_the_same_way(name: str) -> None:
    """A half-migrated resolver is strictly worse than either whole: stages
    disagreeing about "which slug" let one address a review while another switches
    branches for a different project."""
    text = (COMMANDS / name).read_text()
    # One operand, not a disjunct whose second half is a substring of its first —
    # that reduced to the weaker check and left the argument pass-through, which is
    # what makes `/flow:build my-slug` work, unenforced.
    assert re.search(r'flow resolve "\$(ARGUMENTS|\{?[12]:-)', text), (
        f"{name} does not pass its argument through to resolve"
    )
    assert "ls -td .flow/plans" not in text


@pytest.mark.parametrize("name", ["build.md", "code-review.md", "code-address.md"])
def test_phase_stages_disambiguate_a_slug_from_a_phase_number(name: str) -> None:
    """`/flow:build my-slug` bound N=my-slug and resolved some other slug, then
    switched that project's branch before anything validated N."""
    text = (COMMANDS / name).read_text()
    assert "''|*[!0-9]*)" in text, f"{name} does not check the argument's shape"


AGENTS = REPO_ROOT / "agents"
LENSES = ["flow-codebase-truth", "flow-conventions", "flow-test-quality"]


def _frontmatter(path: Path) -> dict[str, str]:
    lines = path.read_text().splitlines()
    assert lines[0] == "---", f"{path.name} has no frontmatter"
    end = lines.index("---", 1)
    out: dict[str, str] = {}
    for line in lines[1:end]:
        if ":" in line and not line.startswith((" ", "\t", "#")):
            key, _, value = line.partition(":")
            out[key.strip()] = value.strip()
    return out


def test_lens_names_match_their_filenames_and_the_stages_that_spawn_them() -> None:
    """The invariant that fails *silently*. `subagent_type` is matched by the
    frontmatter `name`, so a name that drifts from its filename, or a lens dropped
    from a stage's table, leaves the panel a lens short with no error anywhere —
    and every substring assertion in this file stays green."""
    on_disk = {}
    for path in AGENTS.glob("flow-*.md"):
        name = _frontmatter(path)["name"]
        assert name == path.stem, f"{path.name} declares name: {name}"
        on_disk[name] = path

    assert set(on_disk) == set(LENSES), "agent files and the expected lens set differ"

    # Per stage, not unioned: the code panel selects from all three, so a lens
    # dropped from its table is unreachable there even while plan-review still
    # mentions it — and a unioned check passes straight over that.
    # Both stages, not just the code panel: plan-review.md was checked only in the
    # subset direction below, and a subset test never fails on a deletion — its
    # whole roster could be removed with the suite green.
    for stage in ("code-review.md", "plan-review.md"):
        text = (COMMANDS / stage).read_text()
        for lens in on_disk:
            assert lens in text, f"{stage} never names {lens}"

    referenced = set()
    for stage in ("code-review.md", "plan-review.md"):
        for token in (COMMANDS / stage).read_text().split():
            token = token.strip("`|,.*()")
            # fullmatch, not startswith: prose naming the prefix itself ("without
            # its `flow-` prefix") tokenises to a bare `flow-`, which then reads as
            # a lens with no agent file and fails this with a nonsense message.
            if re.fullmatch(r"flow-[a-z][a-z-]*", token):
                referenced.add(token)
    assert referenced <= set(on_disk), (
        f"a review stage names a lens with no agent file: {referenced - set(on_disk)}"
    )


@pytest.mark.parametrize("lens", LENSES)
def test_every_review_lens_is_read_only_by_tool_restriction(lens: str) -> None:
    """Sol's read-only guarantee is a sandbox (sol.sh pins sandbox_mode). A Claude
    subagent has no equivalent, so the restriction has to be the tool list — and an
    unrestricted Bash would let a reviewer edit the tree it is reviewing, which has
    actually happened during this project."""
    text = (AGENTS / f"{lens}.md").read_text()
    tools = next(
        ln.split(":", 1)[1] for ln in text.splitlines() if ln.startswith("tools:")
    )
    # Names its own cause. The frontmatter also accepts a YAML block list, which
    # would leave `tools` empty and fail the exact-set assertion below with
    # "grants {''}" — a red test pointing nowhere, on a file that is still
    # read-only, whose cheapest fix is to revert the formatting.
    assert tools.strip(), f"{lens} uses a tools: form this test cannot read"
    # Split the scope off each token first: tool grants in this repo carry them
    # (`Bash(flow:*)`), so a bare-name membership test let
    # `Bash(git:*)` through — and that grants `git checkout`/`git apply`, i.e.
    # exactly the ability to edit the tree under review. Verified: the unsplit
    # form passed this test with that grant in place.
    granted = {t.strip().split("(", 1)[0] for t in tools.split(",")}

    # Exact, not a denylist. Granting Write to let a lens save its own artifact
    # made "read-only" false — it could overwrite any file in the tree it was
    # reviewing. The orchestrator persists what the lens returns instead. A
    # denylist cannot name a mutating tool that does not exist yet; this can.
    assert granted == {"Read", "Grep", "Glob"}, f"{lens} grants {granted}"


def _finding_fields(text: str) -> set[str]:
    """The `- <field>:` names in a finding template.

    Scoped to single lowercase words so prose bullets ("- Flag over-engineering as
    loudly as you flag bugs...") are not mistaken for contract fields.
    """
    return set(re.findall(r"^- ([a-z][a-z-]*): ", text, re.MULTILINE))


@pytest.mark.parametrize("lens", LENSES)
def test_every_lens_emits_sols_finding_contract(lens: str) -> None:
    """"One contract, two producers" compared against the *other* producer.

    Asserting a hardcoded token list tests the lenses against this test's memory,
    not against Sol — renaming a field in sol.sh alone would diverge them with the
    whole suite green. `location` matters most: the address stages' merge rule is
    written on it.
    """
    sol = (REPO_ROOT / "sol.sh").read_text()
    sol_fields = _finding_fields(sol)
    assert {"severity", "location", "claim", "evidence", "fix"} <= sol_fields

    text = (AGENTS / f"{lens}.md").read_text()
    # Derived from sol.sh like the fields are. Hardcoding it meant adding a fourth
    # verdict to sol.sh diverged the two producers with the suite green, and the
    # report stage would then compare unlike verdict vocabularies across channels.
    verdict = next(ln for ln in sol.splitlines() if ln.startswith("## Verdict:"))
    assert verdict in text, f"{lens} does not carry sol.sh's verdict line"
    assert sol_fields <= _finding_fields(text), (
        f"{lens} omits {sol_fields - _finding_fields(text)} from the finding contract"
    )


@pytest.mark.parametrize("name", ["code-review.md", "plan-review.md"])
def test_review_stages_can_actually_spawn_the_panel(name: str) -> None:
    """The command's allowed-tools must list an agent-spawning tool, or the second
    channel is dead on arrival — the failure mode is silence, not an error."""
    text = (COMMANDS / name).read_text()
    allowed = next(
        ln for ln in text.splitlines() if ln.startswith("allowed-tools:")
    )
    # Tokenised, not a substring: a substring test for "Agent" is satisfied by any
    # longer tool name containing it, which grants no spawning ability whatsoever.
    #
    # That `Agent` is the harness's real spawn tool cannot be established from
    # disk — no other file in this repo names it. It was confirmed by running
    # /flow:code-review on phase 5 (round 1): all three lenses spawned and
    # returned reviews. If that ever stops being the tool's name, this literal and
    # both command files change together.
    granted = {t.strip().split("(", 1)[0] for t in allowed.split(":", 1)[1].split(",")}
    assert "Agent" in granted, f"{name} cannot spawn a subagent"

    # Spawning is half the channel. The lenses cannot write, so the stage persists
    # what they return — without Write the panel produces no artifact and the
    # address stage's glob matches nothing, silently.
    assert "Write" in granted, f"{name} cannot persist what the lenses return"

    # The seam that makes the panel's output findable, mirroring the gates seam.
    kind = "review-code-panel" if name == "code-review.md" else "review-plan-panel"
    assert f'flow artifact "$SLUG" {kind}' in text, (
        f"{name} gives the lenses no output path"
    )

    if name == "code-review.md":
        # The lenses have no Bash, so this block is their entire input. Deleting it
        # left the panel diffless with the whole suite green, and replacing it with
        # a hand-built path is the second producer the `diff` kind exists to stop.
        assert 'flow artifact "$SLUG" diff "$N"' in text, (
            "code-review.md gives the lenses no diff"
        )
        # Scoped form: `granted` strips scopes, so the unscoped "Bash" is satisfied
        # by Bash(flow:*) and cannot see this grant going missing.
        assert "Bash(git diff:" in allowed, (
            "the stage cannot produce the diff it hands the lenses"
        )


@pytest.mark.parametrize("name", ["code-address.md", "plan-address.md"])
def test_address_stages_triage_every_channel(name: str) -> None:
    """Both files gained merge instructions at the top while still saying "go
    through Sol's findings" below — a contradiction that let panel-only findings
    lapse, and that an earlier version of this test passed straight over."""
    # Whitespace-normalised: these phrases wrap, so a pure paragraph reflow would
    # otherwise turn a no-op edit red and train the next author to edit around the
    # test rather than the prose.
    text = " ".join((COMMANDS / name).read_text().split())
    assert "which channels raised" in text
    assert "every distinct merged finding" in text
    # A denylist of one exact sentence let the contradiction return under any
    # synonym. This is a wording tripwire, not a behavioural test — it cannot
    # prove the stage triages both channels, only that it no longer says
    # otherwise.
    assert not re.search(r"(Go|Work|Step) through Sol's findings", text), (
        "Sol-only triage wording remains"
    )


def test_no_stage_claims_a_lens_writes_its_own_artifact() -> None:
    """go.md inlined its own description of the panel and was in no parametrize
    list, so it kept the pre-2a1eaff8 contract — telling the orchestrator each lens
    writes its own file, which the lenses' tool restriction makes impossible. The
    failure is silent: three refusals and a stage that reports a panel ran."""
    for name in ("code-review.md", "plan-review.md", "go.md"):
        text = " ".join((COMMANDS / name).read_text().split())
        assert not re.search(r"each writing its own|writes its own artifact", text), (
            f"{name} says a lens writes its own artifact"
        )

    # Positive, not only a denylist: the two banned phrasings are the two that
    # happened to exist, and a third ("each lens persisting its own review") slips
    # past both while `assert "plan-review.md" in go` still holds off line 70's
    # unrelated mention. Pin the correct claim instead.
    go = " ".join((COMMANDS / "go.md").read_text().split())
    assert "returning its review as text that you persist yourself" in go, (
        "go.md no longer states who persists the panel's reviews"
    )
    assert "plan-review.md" in go, "go.md no longer defers to the plan-review stage"


def test_the_panel_writes_where_the_address_stage_looks(root: Path) -> None:
    """Producer and consumer, closed through the real script. The review stage's
    artifact call and the address stage's glob are written in different files and
    nothing tied them together — the panel could write where nobody reads."""
    import fnmatch

    _phased(root, "demo", count=2)
    _run("phase", "demo", "1", "--next-round", root=root)
    produced = Path(
        _run(
            "artifact", "demo", "review-code-panel", "1", "codebase-truth", root=root
        ).stdout.strip()
    ).name

    # Read the consumer's glob out of the consumer. Writing it down here as a
    # literal tested the producer against this test's memory: changing the glob in
    # code-address.md left every panel finding unread with the suite green.
    consumer = (COMMANDS / "code-address.md").read_text()
    found = re.search(r"review-code-panel-\S*?p\$N-r\$ROUND\.md", consumer)
    assert found, "code-address.md no longer globs for the panel's artifacts"
    glob = found.group().replace("$N", "1").replace("$ROUND", "1")

    assert fnmatch.fnmatch(produced, glob), f"{produced} does not match {glob}"

    # And the round is real: a different round must not match.
    assert not fnmatch.fnmatch(produced, glob.replace("r1", "r0"))

    # The plan side is the same pair with no round axis, and it was pinned on the
    # producer only: widening plan-address.md's glob to review-plan-* makes it
    # slurp Sol's own review-plan.md as though it were a lens review, with nothing
    # failing.
    plan_produced = Path(
        _run(
            "artifact", "demo", "review-plan-panel", "", "conventions", root=root
        ).stdout.strip()
    ).name
    plan_consumer = (COMMANDS / "plan-address.md").read_text()
    plan_found = re.search(r"review-plan-panel-\S*?\.md", plan_consumer)
    assert plan_found, "plan-address.md no longer globs for the panel's artifacts"
    assert fnmatch.fnmatch(plan_produced, plan_found.group())
    assert not fnmatch.fnmatch("review-plan.md", plan_found.group()), (
        "the glob also matches Sol's own review"
    )


@pytest.mark.parametrize(
    "name",
    [
        "plan-review.md",
        "plan-address.md",
        "build.md",
        "code-review.md",
        "code-address.md",
        "go.md",
    ],
)
def test_no_stage_hand_builds_a_plans_local_path(name: str) -> None:
    """`flow.sh artifact` resolves through --git-common-dir so every worktree shares
    one plans tree; a cwd-relative path resolves against the worktree instead. Five
    files warned against it in prose and plan-address.md did it anyway, writing its
    response where build.md would never look — two trees, no error.

    plan.md is exempt and absent from this list: it writes plan.md before a manifest
    exists for `artifact` to read.
    """
    text = (COMMANDS / name).read_text()
    # A real filename, not the prose form, which ends in an ellipsis.
    assert not re.search(r".flow/plans/\S*\.(md|patch|json)", text), (
        f"{name} hand-builds a path instead of taking it from flow.sh artifact"
    )


@pytest.mark.parametrize("name", ["code-review.md", "plan-review.md"])
def test_the_panel_is_still_gated_on_scale(name: str) -> None:
    """Those sentences are the only cost control on a channel that spawns three
    concurrent subagents; delete them and `light` silently costs three. Asserted
    against whitespace-normalised text, so a reflow cannot turn a no-op edit red —
    which is what makes this worth having where pinning the table's geometry was
    not. It proves the gating is stated, not that it is obeyed: selection is an
    instruction to a model and is runtime-only by construction.
    """
    text = " ".join((COMMANDS / name).read_text().split())
    assert "light" in text and "standard" in text and "full" in text, (
        f"{name} no longer gates the panel on scale"
    )


def test_the_paired_model_invariant_still_holds() -> None:
    """/flow:go preflights this and stops when the two have drifted apart."""
    plan = (COMMANDS / "plan.md").read_text()
    address = (COMMANDS / "plan-address.md").read_text()

    def model(text: str) -> str:
        return next(
            ln.split(":", 1)[1].strip()
            for ln in text.splitlines()
            if ln.startswith("model:")
        )

    assert model(plan) == model(address)


# ------------------------------------------------------------------ plans root


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        # Isolate from the developer's ~/.gitconfig: commit.gpgsign or a
        # core.hooksPath would otherwise fail this test for reasons of its own.
        ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
    )


def test_root_is_shared_by_every_worktree_and_symlink(tmp_path: Path) -> None:
    """.flow/plans/ is gitignored, so it does not propagate into worktrees.

    All trees of one repo must resolve the same plans root, or the manifest simply
    does not exist where the build runs. Symlinked entry paths count: /tmp is a
    symlink to /private/tmp on macOS, and this repo already has a worktree
    registered under such a path.
    """
    origin = tmp_path / "repo"
    origin.mkdir()
    _git("init", "-q", "-b", "main", cwd=origin)
    _git("config", "user.email", "t@example.com", cwd=origin)
    _git("config", "user.name", "t", cwd=origin)
    (origin / "f.txt").write_text("x\n")
    _git("add", "-A", cwd=origin)
    _git("commit", "-qm", "init", cwd=origin)

    wt = tmp_path / "wt"
    _git("worktree", "add", "-q", str(wt), "-b", "side", cwd=origin)

    link = tmp_path / "link"
    link.symlink_to(origin)

    expected = str(origin.resolve() / ".flow" / "plans")
    assert _run("root", cwd=origin).stdout.strip() == expected
    assert _run("root", cwd=wt).stdout.strip() == expected
    assert _run("root", cwd=link).stdout.strip() == expected
