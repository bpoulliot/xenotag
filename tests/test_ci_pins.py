"""Roadmap I22 (~/docker I320): nothing CI or the image build resolves at run time.

Each test reads the real workflow files, Dockerfile, pyproject and lock, so a new
job, a new `uses:` or a new install line that floats fails here, in the PR that
adds it. The values themselves are moved by `scripts/bump_pins.py`
(tests/test_bump_pins.py); this file only holds that they are pinned and that every
copy of a pin agrees with the others.
"""

from __future__ import annotations

import importlib.util
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows"

_spec = importlib.util.spec_from_file_location("bump_pins", ROOT / "scripts" / "bump_pins.py")
bump_pins = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bump_pins)


def workflows() -> dict[str, str]:
    files = {p.name: p.read_text() for p in sorted(WF.glob("*.yml"))}
    assert {"ci.yml", "bump-pins.yml", "docker-publish.yml", "release.yml"} <= set(files), sorted(files)
    return files


def test_every_pin_is_present_and_agrees_with_its_copies():
    pins = bump_pins.read_pins(ROOT)  # raises on a missing or disagreeing site
    assert set(bump_pins.PINS) <= set(pins)
    assert any(k.startswith(bump_pins.ACTION_PREFIX) for k in pins)


def test_every_action_is_a_commit_with_its_tag_beside_it():
    for name, text in workflows().items():
        uses = re.findall(r"uses: (\S+)(.*)$", text, flags=re.MULTILINE)
        assert uses, name
        for ref, rest in uses:
            assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), f"{name}: {ref}"
            assert re.fullmatch(r" # v\d+(\.\d+)*", rest), f"{name}: {ref} needs `# vX.Y.Z`"


def test_no_job_runs_on_a_floating_runner_label():
    for name, text in workflows().items():
        labels = re.findall(r"runs-on: (\S+)", text)
        assert labels, name
        for label in labels:
            assert re.fullmatch(r"ubuntu-\d\d\.\d\d", label), f"{name}: runs-on: {label}"


def test_trivy_is_a_release_not_the_actions_default():
    ci = workflows()["ci.yml"]
    assert re.search(r"^          version: v\d+\.\d+\.\d+  # the Trivy release", ci, re.MULTILINE)


def test_no_tool_is_installed_floating():
    for name, text in workflows().items():
        assert "astral.sh/uv/install.sh" not in text, name  # the unversioned installer
        assert "raw.githubusercontent.com" not in text, name  # a script off a branch
        piped = re.search(r"\|\s*(sh|bash)(\s|$)", text, flags=re.MULTILINE)
        assert not piped, f"{name}: a piped installer skips the sha256 check"
        assert "pip install" not in text, f"{name}: installs outside the lock"
        assert "uv pip" not in text and "uv venv" not in text, name
        for line in re.findall(r"^.*\buv sync\b.*$", text, flags=re.MULTILINE):
            assert "--frozen" in line, f"{name}: {line.strip()}"


def test_uv_installs_through_the_checked_script_everywhere():
    for name, text in workflows().items():
        if re.search(r"\buv (sync|run|lock|export)\b", text):
            assert "run: sh scripts/install_uv.sh" in text, name
    script = (ROOT / "scripts" / "install_uv.sh").read_text()
    assert "https://astral.sh/uv/${UV_VERSION}/install.sh" in script
    assert "sha256sum -c" in script


def test_the_image_is_pinned_and_installs_from_the_lock():
    text = (ROOT / "Dockerfile").read_text()
    froms = re.findall(r"^FROM (\S+)", text, flags=re.MULTILINE)
    assert froms and all(re.fullmatch(r"[\w./-]+@sha256:[0-9a-f]{64}", f) for f in froms), froms
    assert "# FROM python:3.12-slim\n" in text  # the tag the digest follows
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    assert not [ln for ln in code if "pip install" in ln], "installs outside the lock"
    assert re.search(r"uv sync --frozen\b.*--no-dev", text)
    assert "COPY pyproject.toml uv.lock" in text


def test_the_requirements_files_are_gone_and_the_lock_carries_the_tools():
    # one source of truth: pyproject's dependencies, resolved by uv.lock
    assert not (ROOT / "requirements.txt").exists()
    assert not (ROOT / "requirements-dev.txt").exists()
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    names = {p["name"] for p in lock["package"]}
    for tool in ("ruff", "black", "bandit", "pytest", "pip-audit"):
        assert tool in names, tool
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert set(project["dependency-groups"]) == {"dev", "lint"}
    assert project["tool"]["uv"]["package"] is False
    for dep in project["project"]["dependencies"]:
        assert re.search(r"==\d", dep), f"runtime dependency {dep} is not pinned exactly"


def test_the_workflows_lock_group_names_exist():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    groups = set(project["dependency-groups"])
    for name, text in workflows().items():
        for group in re.findall(r"--group (\S+)", text):
            assert group in groups, f"{name}: --group {group}"


def test_ci_and_the_bump_job_ignore_the_same_advisories():
    in_ci = re.findall(r"--ignore-vuln[ =](\S+)", "\n".join(workflows().values()))
    assert sorted(in_ci) == sorted(bump_pins.IGNORED_VULNS)


def test_an_ignored_advisory_ends_when_its_package_moves():
    """Roadmap I23: a newer release may carry the fix, so drop the ignore (or re-accept it) then."""
    locked = {p["name"]: p["version"] for p in tomllib.loads((ROOT / "uv.lock").read_text())["package"]}
    for vuln, (package, version) in bump_pins.IGNORED_VULNS.items():
        assert locked[package] == version, f"{package} moved to {locked[package]}: remove {vuln} if it is fixed"


def test_nothing_here_uses_the_code_the_pillow_advisory_is_in():
    me = Path(__file__).resolve()
    for d in ("app", "scripts", "tests"):
        for f in (ROOT / d).rglob("*.py"):
            if f.resolve() != me and f.name != "bump_pins.py":
                assert "ImageMath" not in f.read_text(), f
