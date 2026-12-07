"""``--scenarios``, ``--rollback`` and ``--failure`` of scripts/run_benchmarks.py."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_benchmarks as rb  # noqa: E402


def _run_main(monkeypatch, tmp_path, argv, expect=0):
    captured = {}

    def fake_matrix(**kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(rb, "run_matrix", fake_matrix)
    code = rb.main([*argv, "--sizes", "1000", "--only", "postgres", "--out", str(tmp_path / "out")])
    assert code == expect
    return captured


def _saved_metadata(tmp_path):
    (path,) = (tmp_path / "out").glob("benchmark_run_*.json")
    return json.loads(path.read_text(encoding="utf-8"))["metadata"]


def test_defaults_are_one_initial_load_with_the_journal(monkeypatch, tmp_path):
    captured = _run_main(monkeypatch, tmp_path, [])
    assert (captured["scenarios"], captured["rollback_modes"], captured["failure"]) == (
        ["initial"], [True], None)
    meta = _saved_metadata(tmp_path)
    assert (meta["scenarios"], meta["rollback"], meta["failure"]) == (["initial"], [True], None)


def test_the_flags_reach_the_matrix_and_the_metadata(monkeypatch, tmp_path):
    captured = _run_main(monkeypatch, tmp_path, [
        "--scenarios", "initial,repeated", "--rollback", "on,off"])
    assert captured["scenarios"] == ["initial", "repeated"]
    assert captured["rollback_modes"] == [True, False]
    meta = _saved_metadata(tmp_path)
    assert meta["scenarios"] == ["initial", "repeated"] and meta["rollback"] == [True, False]


@pytest.mark.parametrize("flag", ["middle", "end"])
def test_failure_flag_reaches_the_matrix(monkeypatch, tmp_path, flag):
    captured = _run_main(monkeypatch, tmp_path, ["--failure", flag])
    assert captured["failure"] == flag
    assert _saved_metadata(tmp_path)["failure"] == flag


def test_a_bad_rollback_value_and_failure_without_journal_are_refused(monkeypatch, tmp_path):
    _run_main(monkeypatch, tmp_path, ["--rollback", "maybe"], expect=2)
    _run_main(monkeypatch, tmp_path, ["--failure", "end", "--rollback", "off"], expect=2)
    _run_main(monkeypatch, tmp_path, ["--failure", "end", "--rollback", "on,off"], expect=2)


@pytest.mark.parametrize("changed", [
    {"scenarios": ["initial", "repeated"]}, {"rollback": [True, False]}, {"failure": "middle"},
])
def test_resume_only_continues_a_matrix_with_the_same_values(tmp_path, changed):
    meta = {"seed": 42, "sizes": [1000], "modes": ["multi"], "chunk_sizes": [16],
            "repetitions": 3, "scenarios": ["initial"], "rollback": [True], "failure": None}
    path = tmp_path / rb.CHECKPOINT_NAME
    runs = [{"size": 1000, "mode": "multi", "chunk_mb": 16, "repetition": 0, "records": []}]
    path.write_text(json.dumps({"metadata": meta, "runs": runs}), encoding="utf-8")

    assert rb.resume_runs(path, dict(meta)) == runs
    with pytest.raises(ValueError, match=next(iter(changed))):
        rb.resume_runs(path, {**meta, **changed})


def test_resume_refuses_a_checkpoint_from_before_the_journal_flags(tmp_path):
    old = {"seed": 42, "sizes": [1000], "modes": ["multi"], "chunk_sizes": [16], "repetitions": 3}
    path = tmp_path / rb.CHECKPOINT_NAME
    path.write_text(json.dumps({"metadata": old, "runs": []}), encoding="utf-8")
    new = {**old, "scenarios": ["initial"], "rollback": [True], "failure": None}
    with pytest.raises(ValueError, match="scenarios"):
        rb.resume_runs(path, new)
