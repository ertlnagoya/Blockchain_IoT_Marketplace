"""media_cleanup: the images a hands-on sent to the publisher are deleted
together with the copies the publisher made of them, and nothing else."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[1] / "examples" / "hands_on" / "media_cleanup.py"
spec = importlib.util.spec_from_file_location("media_cleanup", PATH)
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

A, R, CARD, OTHER, OTHER_R = ("a" * 64, "c" * 64, "f" * 64, "d" * 64, "e" * 64)


def _url(sha: str, ext: str = "jpg") -> str:
    return f"http://localhost:8080/media/{sha}.{ext}"


ROWS = [
    {"image_url": _url(A), "image_url_redacted": _url(R), "description_full": "a desk",
     "provenance": {"summary_card_url": _url(CARD, "svg")}, "camera_id": "webcam-401"},
    {"image_url": _url(OTHER), "image_url_redacted": _url(OTHER_R)},
    {"event_type": "possible_littering"},
]


def test_media_sha_strips_path_extension_and_query():
    assert mc.media_sha(_url(A) + "?redacted=stub") == A


def test_file_sha_is_the_name_media_upload_gives(tmp_path):
    image = tmp_path / "snapshot.jpg"
    image.write_bytes(b"\xff\xd8 not really a jpeg")
    assert mc.file_sha(image) == hashlib.sha256(image.read_bytes()).hexdigest()


def test_derived_names_take_only_rows_of_the_given_images():
    # every URL of the matching row, nested ones too; other images' copies stay
    assert mc.derived_names(ROWS, {A}) == {A, R, CARD}
    assert mc.derived_names(ROWS, {"0" * 64}) == set()


def test_expand_names_drops_anything_that_is_not_a_sha256():
    names = mc.expand_names({A, "../issuer_key.jwk", "*"}, ROWS)
    assert names == {A, R, CARD}


def test_expand_names_without_rows_keeps_the_given_names():
    assert mc.expand_names({A}, None) == {A}


def test_cleanup_script_deletes_only_the_named_files(tmp_path):
    store = tmp_path / "media"
    (store / ".c2pa").mkdir(parents=True)
    keep = ["issuer_key.jwk.json", f"{OTHER}.jpg", f".c2pa/{OTHER}.json"]
    gone = [f"{A}.jpg", f"{R}.jpg", f".c2pa/{A}.json"]
    for name in keep + gone:
        (store / name).write_text("x")
    out = subprocess.run(
        ["sh", "-c", mc.CLEANUP_SCRIPT, "sh", A, R],
        env={"MEDIA_STORE_PATH": str(store), "PATH": "/bin:/usr/bin"},
        capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == "3"
    assert sorted(p.relative_to(store).as_posix() for p in store.rglob("*") if p.is_file()) == sorted(keep)


class _Run:
    def __init__(self, returncode=0, stdout="2\n", stderr=""):
        self.calls = []
        self.result = subprocess.CompletedProcess([], returncode, stdout, stderr)

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        return self.result


def test_cleanup_deletes_the_file_and_its_blurred_copy(tmp_path, monkeypatch):
    image = tmp_path / "snapshot.jpg"
    image.write_bytes(b"frame")
    sha = mc.file_sha(image)
    rows = [{"image_url": _url(sha), "image_url_redacted": _url(R)}]
    monkeypatch.setattr(mc, "get_json", lambda url: rows)
    run = _Run()
    monkeypatch.setattr(mc.subprocess, "run", run)
    out = mc.cleanup([image], container="pub")
    assert out == {"names": sorted([sha, R]), "deleted": 2, "ingest_read": True}
    cmd = run.calls[0]
    assert cmd[:3] == ["docker", "exec", "pub"]
    assert sorted(cmd[-2:]) == sorted([sha, R])


def test_cleanup_still_deletes_the_originals_when_ingest_cannot_be_read(tmp_path, monkeypatch):
    image = tmp_path / "snapshot.jpg"
    image.write_bytes(b"frame")

    def refuse(url):
        raise OSError("404 platform_ingest_read_disabled")

    monkeypatch.setattr(mc, "get_json", refuse)
    run = _Run(stdout="1\n")
    monkeypatch.setattr(mc.subprocess, "run", run)
    out = mc.cleanup([image])
    assert out["ingest_read"] is False and out["deleted"] == 1
    assert run.calls[0][-1] == mc.file_sha(image)


def test_delete_media_reports_a_stopped_publisher(monkeypatch):
    monkeypatch.setattr(mc.subprocess, "run", _Run(returncode=1, stdout="", stderr="No such container"))
    with pytest.raises(SystemExit, match="start the publisher"):
        mc.delete_media({A})


def test_main_reads_names_file_and_rejects_missing_files(tmp_path, monkeypatch, capsys):
    names = tmp_path / "names.json"
    names.write_text(json.dumps([A]))
    monkeypatch.setattr(mc, "get_json", lambda url: ROWS)
    run = _Run()
    monkeypatch.setattr(mc.subprocess, "run", run)
    mc.main(["--names", str(names)])
    assert sorted(run.calls[0][-3:]) == sorted([A, R, CARD])
    assert "deleted 2 files" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="no such file"):
        mc.main([str(tmp_path / "missing.jpg")])
    with pytest.raises(SystemExit, match="nothing to delete"):
        mc.main([])


def test_all_ingested_deletes_every_image_in_the_rows(monkeypatch):
    monkeypatch.setattr(mc, "get_json", lambda url: ROWS)
    run = _Run(stdout="5\n")
    monkeypatch.setattr(mc.subprocess, "run", run)
    out = mc.cleanup([], all_ingested=True)
    assert out["names"] == sorted([A, R, CARD, OTHER, OTHER_R])


def test_all_ingested_refuses_when_ingest_cannot_be_read(monkeypatch):
    def refuse(url):
        raise OSError("404")

    monkeypatch.setattr(mc, "get_json", refuse)
    monkeypatch.setattr(mc.subprocess, "run", _Run())
    with pytest.raises(SystemExit, match="PLATFORM_INGEST_READ_ENABLED"):
        mc.main(["--all-ingested"])


def _run_mark_script(store: Path, *args: str) -> subprocess.CompletedProcess:
    import os
    import sys

    env = dict(os.environ, MEDIA_STORE_PATH=str(store))
    return subprocess.run([sys.executable, "-c", mc.MARK_SCRIPT, *args],
                          env=env, capture_output=True, text=True)


def test_mark_script_lists_only_files_stored_after_the_mark(tmp_path):
    import os

    store = tmp_path / "data" / "media"
    (store / ".c2pa").mkdir(parents=True)
    old = store / f"{OTHER}.jpg"
    old.write_text("before")
    assert _run_mark_script(store, "since").returncode == 3  # no mark yet
    assert _run_mark_script(store, "mark").returncode == 0
    mark = tmp_path / "data" / ".hands_on_media_mark"
    assert mark.exists()  # next to the media store, not served under /media/
    t = mark.stat().st_mtime_ns
    os.utime(old, ns=(t - 10**9, t - 10**9))
    for name in (f"{A}.jpg", f"{R}.jpg", f"{CARD}.svg"):
        (store / name).write_text("after")
        os.utime(store / name, ns=(t + 10**9, t + 10**9))
    (store / ".c2pa" / f"{A}.json").write_text("{}")
    out = _run_mark_script(store, "since")
    assert out.returncode == 0
    assert out.stdout.split() == sorted([A, R, CARD])


def test_since_mark_deletes_what_the_container_lists(monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if "-c" in cmd and cmd[cmd.index("-c") + 1] == mc.MARK_SCRIPT:
            return subprocess.CompletedProcess(cmd, 0, f"{A}\n{R}\nnot-a-sha\n", "")
        return subprocess.CompletedProcess(cmd, 0, "2\n", "")

    monkeypatch.setattr(mc.subprocess, "run", run)
    monkeypatch.setattr(mc, "get_json", lambda url: [])
    out = mc.cleanup([], since_mark=True, container="pub")
    assert out["names"] == sorted([A, R]) and out["deleted"] == 2
    assert calls[0][:4] == ["docker", "exec", "pub", "python"] and calls[0][-1] == "since"
    assert sorted(calls[1][-2:]) == sorted([A, R])


def test_since_mark_without_a_mark_says_to_set_one(monkeypatch):
    monkeypatch.setattr(mc.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 3, "", ""))
    monkeypatch.setattr(mc, "get_json", lambda url: [])
    with pytest.raises(SystemExit, match="--mark"):
        mc.main(["--since-mark"])


def test_mark_runs_in_the_publisher(monkeypatch, capsys):
    run = _Run(stdout="")
    monkeypatch.setattr(mc.subprocess, "run", run)
    mc.main(["--mark"])
    assert run.calls[0][:4] == ["docker", "exec", "iw3ip-publisher", "python"]
    assert run.calls[0][-1] == "mark"
    assert "mark set" in capsys.readouterr().out


def test_mark_refuses_to_hide_files_not_yet_deleted(tmp_path):
    import os

    store = tmp_path / "data" / "media"
    store.mkdir(parents=True)
    assert _run_mark_script(store, "mark").returncode == 0
    mark = tmp_path / "data" / ".hands_on_media_mark"
    t = mark.stat().st_mtime_ns
    (store / f"{A}.jpg").write_text("after")
    os.utime(store / f"{A}.jpg", ns=(t + 10**9, t + 10**9))
    out = _run_mark_script(store, "mark")
    assert (out.returncode, out.stdout.strip()) == (4, "1")
    assert mark.stat().st_mtime_ns == t  # not moved
    assert _run_mark_script(store, "mark", "force").returncode == 0
    assert mark.stat().st_mtime_ns > t  # moved


def test_mark_refusal_tells_how_to_go_on(monkeypatch):
    monkeypatch.setattr(mc.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 4, "3\n", ""))
    with pytest.raises(SystemExit, match="--since-mark.*--mark --force"):
        mc.main(["--mark"])
