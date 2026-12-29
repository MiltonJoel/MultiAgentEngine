"""Regression tests: one per fixed bug."""
import os
import subprocess
import sys
import time
from pathlib import Path

from engine import git, llm, ui
from engine.nodes import coder, reviewer
from engine.nodes.reviewer import NO_DIFF
from engine.nodes.tester import _rel, _text_errors, run_gate


def _init(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for key, value in (("user.email", "t@t"), ("user.name", "t")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)


def test_the_model_can_only_call_the_advertised_tools(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    ws = llm.Workspace(str(tmp_path), [], write=False, deadline=time.monotonic() + 60)
    # `_files` is a helper returning a generator; reaching it used to crash the whole run in _clip()
    for name in ("files", "path", "inside", "", "__init__"):
        result = ws.run(name, {})
        assert isinstance(result, str) and result.startswith("error: unknown tool"), name
    assert "a.py" in ws.run("list_files", {"path": "."})
    assert ws.run("write_file", {"path": "b.py", "content": ""}).startswith("error: write_file is not available")


def test_an_attribute_error_inside_a_tool_is_that_tools_error(tmp_path, monkeypatch):
    ws = llm.Workspace(str(tmp_path), [], write=False, deadline=time.monotonic() + 60)

    def broken(path):
        raise AttributeError("'NoneType' object has no attribute 'x'")

    monkeypatch.setattr(ws, "_read_file", broken)
    result = ws.run("read_file", {"path": "a.py"})
    assert result.startswith("error:") and "unknown tool" not in result


def test_search_accepts_a_single_file(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("def handler():\n    return 1\n")
    (tmp_path / "other.py").write_text("def handler():\n    pass\n")
    ws = llm.Workspace(str(tmp_path), [], write=False, deadline=time.monotonic() + 60)
    hits = ws.run("search", {"pattern": "def handler", "path": "pkg/mod.py"})
    assert hits == "mod.py:1: def handler():"
    assert "other.py" in ws.run("search", {"pattern": "def handler", "path": "."})


def test_gate_paths_are_relative_to_the_repo_not_the_engines_cwd(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    monkeypatch.chdir(repo / "sub")  # pytest prints tests/x.py relative to the repo, where the gate ran
    assert _rel("tests/test_x.py", str(repo)) == "tests/test_x.py"
    assert _rel(str(repo / "src" / "a.py"), str(repo)) == "src/a.py"
    assert _rel("/elsewhere/a.py", str(repo)) == "/elsewhere/a.py"
    errors = _text_errors("tests/test_x.py:12: AssertionError: boom\n", str(repo))
    assert errors == [{"file": "tests/test_x.py", "line": 12, "description": "AssertionError: boom"}]


def test_clearing_runs_during_a_run_never_reports_a_negative_count(tmp_path, monkeypatch):
    monkeypatch.setattr(ui.RUN, "running", lambda: True)
    monkeypatch.setattr(ui.RUN, "repo", str(tmp_path))
    runs_dir = tmp_path / ".mae" / "runs"
    runs_dir.mkdir(parents=True)  # a run that has not written its log yet
    handler = ui.Handler.__new__(ui.Handler)
    assert handler._api("POST", "runs/clear", {}, {"repo": str(tmp_path)})["deleted"] == 0
    (runs_dir / "20260101-000000.jsonl").write_text("{}\n")
    (runs_dir / "20260102-000000.jsonl").write_text("{}\n")
    out = handler._api("POST", "runs/clear", {}, {"repo": str(tmp_path)})
    assert out["deleted"] == 1 and len(list(runs_dir.glob("*.jsonl"))) == 1


def test_the_reviewer_sees_the_failing_pass_not_the_one_before(tmp_path, monkeypatch):
    repo = tmp_path
    _init(repo)
    (repo / ".mae").mkdir()
    (repo / ".mae" / "spec.md").write_text("# Spec\n")
    (repo / ".mae" / "plan.md").write_text("<!-- ENGINE-STATUS\nA: TODO\n-->\n")
    (repo / "a.py").write_text("x = 1\n")
    git.checkpoint(str(repo), "base")
    (repo / "a.py").write_text("x = 2\n")
    git.checkpoint(str(repo), "engine: iteration 1")  # the previous pass
    state = {"repo": str(repo), "spec": str(repo / ".mae/spec.md"), "plan": str(repo / ".mae/plan.md"),
             "git_branch": "engine/x", "agents": {"coder": "fake", "reviewer": "fake"}, "iteration": 1,
             "idle_passes": 0, "errors": [{"file": "a.py", "line": 1, "description": "boom"}], "problems": []}

    monkeypatch.setattr(coder, "run_agent", lambda *a, **kw: "")  # a pass that changes nothing
    update = coder.coder_node(state)
    assert update["pass_base"] == git.head(str(repo))

    prompts_seen = []
    monkeypatch.setattr(reviewer, "run_agent", lambda agent, prompt, **kw: prompts_seen.append(prompt)
                        or '{"problems": []}')
    reviewer.reviewer_node({**state, **update})
    assert NO_DIFF in prompts_seen[0] and "+x = 2" not in prompts_seen[0]  # used to show iteration 1's diff


def _same_second_fix(repo: Path, check) -> None:
    """Break calc.py, let `check` see it fail, then fix it with the same size and mtime: `check` must pass."""
    calc = repo / "calc.py"
    calc.write_text("def add(a, b):\n    return a - b\n")
    os.utime(calc, (1_700_000_000, 1_700_000_000))
    assert not check()
    calc.write_text("def add(a, b):\n    return a + b\n")
    os.utime(calc, (1_700_000_000, 1_700_000_000))
    assert check()


CHECK_ADD = "import calc; assert calc.add(2, 3) == 5"


def test_a_gate_never_judges_a_fix_against_stale_bytecode(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    _same_second_fix(tmp_path, lambda: not run_gate([sys.executable, "-c", CHECK_ADD], str(tmp_path)))


def test_the_model_s_commands_leave_no_bytecode_for_a_gate(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    ws = llm.Workspace(str(tmp_path), [], write=True, deadline=time.monotonic() + 60)
    command = f'"{sys.executable}" -c "{CHECK_ADD}"'
    _same_second_fix(tmp_path, lambda: ws.run("run_command", {"command": command}).startswith("exit code 0"))
