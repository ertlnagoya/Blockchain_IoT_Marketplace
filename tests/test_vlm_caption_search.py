"""vlm_caption_search hands-on: records are built from ingested rows, the
sample record and answer key agree, and the mechanical checks catch
wrong IDs, times and order."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "examples" / "hands_on" / "vlm_caption_search"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


answer = _load("answer_program")
RECORDS = answer.load_records(ROOT / "fixtures" / "records_sample.json")
KEY = json.loads((ROOT / "fixtures" / "ground_truth_sample.json").read_text())


def test_sample_records_are_consistent_with_the_answer_key():
    ids = {r["image_id"] for r in RECORDS}
    for q in KEY["single_image"].values():
        assert set(q["expected_ids"]) <= ids
    for event in KEY["events"]:
        for k in ("put_down", "left_behind_from", "picked_up"):
            assert event[k] is None or event[k] in ids
    times = [r["time_offset_sec"] for r in RECORDS]
    assert times == sorted(times)


def test_records_from_ingest_pairs_uploads_with_latest_row():
    uploads = [
        {"url": "http://publisher/media/aaa.jpg?sig=1", "file": "frame_001.jpg"},
        {"url": "http://publisher/media/bbb.jpg?sig=2", "file": "frame_002.jpg"},
    ]
    rows = [
        {"image_url": "http://publisher/media/aaa.jpg?sig=x", "description_full": "old"},
        {"image_url": "http://publisher/media/bbb.jpg", "description_full": " a bag "},
        {"image_url": "http://publisher/media/aaa.jpg", "description_full": "new"},
        {"dataset_id": "no image"},
    ]
    records = answer.records_from_ingest(rows, uploads, 0.5)
    assert records == [
        {"image_id": "obs_0001", "time_offset_sec": 0.0, "description": "new"},
        {"image_id": "obs_0002", "time_offset_sec": 0.5, "description": "a bag"},
    ]


def test_records_from_ingest_stops_when_caption_is_missing():
    uploads = [{"url": "http://publisher/media/aaa.jpg", "file": "frame_001.jpg"}]
    with pytest.raises(SystemExit):
        answer.records_from_ingest([{"image_url": "http://publisher/media/aaa.jpg"}], uploads, 1.0)


def test_records_from_ingest_skips_missing_captions_without_shifting_ids():
    uploads = [
        {"url": "http://publisher/media/aaa.jpg", "file": "frame_001.jpg"},
        {"url": "http://publisher/media/bbb.jpg", "file": "frame_002.jpg"},
        {"url": "http://publisher/media/ccc.jpg", "file": "frame_003.jpg"},
    ]
    rows = [
        {"image_url": "http://publisher/media/aaa.jpg", "description_full": "a"},
        {"image_url": "http://publisher/media/bbb.jpg", "description_full": ""},
        {"image_url": "http://publisher/media/ccc.jpg", "description_full": "c"},
    ]
    missing: list = []
    records = answer.records_from_ingest(rows, uploads, 2.0, missing=missing)
    assert [(r["image_id"], r["time_offset_sec"]) for r in records] == [("obs_0001", 0.0), ("obs_0003", 4.0)]
    assert missing == [uploads[1]]


def test_chat_request_carries_schema_and_records():
    user = answer.build_user_message("Q", RECORDS[:2])
    req = answer.build_chat_request("m", "sys", user, answer.SEARCH_SCHEMA, 8192, 256)
    assert req["format"] == answer.SEARCH_SCHEMA
    assert req["stream"] is False and req["options"]["temperature"] == 0
    assert '"image_id":"obs_0001"' in req["messages"][1]["content"]
    assert "S1" in answer.EVENTS_RULES and "S2" in answer.EVENTS_RULES
    assert answer.EVENTS_RULES["S1"] in answer.events_system("S1")


def test_check_search():
    assert answer.check_search(RECORDS, {"matched_ids": ["obs_0001"], "reason": "scissors"}) == []
    problems = answer.check_search(RECORDS, {"matched_ids": ["obs_9999", "obs_0001", "obs_0001"], "reason": ""})
    assert len(problems) == 3


def _event(*evidence):
    return {
        "summary": "s", "reason": "r", "unconfirmed": [],
        "evidence": [{"image_id": i, "time_offset_sec": t, "observation": "o"} for i, t in evidence],
    }


def test_check_events_catches_wrong_id_time_and_order():
    good = {"included_events": [_event(("obs_0004", 6.0), ("obs_0005", 8.0))],
            "excluded_events": [], "limitations": []}
    assert answer.check_events(RECORDS, good) == []
    bad = {"included_events": [_event(("obs_0005", 8.0), ("obs_0004", 6.0)),
                               _event(("obs_0042", 1.0), ("obs_0006", 9.5))],
           "excluded_events": [], "limitations": []}
    problems = answer.check_events(RECORDS, bad)
    assert any("time order" in p for p in problems)
    assert any("not in the record" in p for p in problems)
    assert any("does not match" in p for p in problems)


def test_score_events():
    result = answer.score_events(
        {"included_events": [_event(("obs_0004", 6.0))],
         "excluded_events": [_event(("obs_0009", 16.0), ("obs_0011", 20.0))]},
        KEY,
    )
    assert result == {"E1": "included", "E2": "excluded", "E3": "missing"}


def test_problem_program_todos_raise():
    problem = _load("problem_program")
    with pytest.raises(NotImplementedError):
        problem.build_search_schema()
    with pytest.raises(NotImplementedError):
        problem.check_events(RECORDS, {})



def test_score_counts_picked_up_and_reports_merged_events():
    result = {"included_events": [_event(("obs_0004", 6.0), ("obs_0016", 30.0))],
              "excluded_events": [_event(("obs_0011", 20.0))]}
    assert answer.score_events(result, KEY) == {"E1": "included", "E2": "excluded", "E3": "included"}
    assert answer.merged_events(result, KEY) == [("included_events[1]", ["E1", "E3"])]


def test_media_names_for_includes_derived_copies():
    a, b, r, other = "a" * 64, "b" * 64, "c" * 64, "d" * 64
    uploads = [{"url": f"http://publisher/media/{a}.jpg?sig=1"}, {"url": f"http://publisher/media/{b}.jpg"}]
    rows = [
        {"image_url": f"http://publisher/media/{a}.jpg", "image_url_redacted": f"http://publisher/media/{r}.jpg",
         "description_full": "x"},
        {"image_url": f"http://publisher/media/{other}.jpg", "image_url_redacted": f"http://publisher/media/{'e' * 64}.jpg"},
    ]
    assert answer.media_names_for(rows, uploads) == sorted([a, b, r])


def test_webcam_like_fixtures_agree_with_their_answer_key():
    plain = answer.load_records(ROOT / "fixtures" / "records_webcam_like.json")
    attr = answer.load_records(ROOT / "fixtures" / "records_webcam_like_attr.json")
    key = json.loads((ROOT / "fixtures" / "ground_truth_webcam_like.json").read_text())
    assert [{k: r[k] for k in answer.RECORD_KEYS} for r in attr] == plain
    ids = {r["image_id"] for r in plain}
    for event in key["events"]:
        assert answer._anchors(event) <= ids
    for row in attr:
        for obj in row["objects"]:
            assert obj["category"] in answer.ATTR_CATEGORIES
            assert obj["size"] in ("小", "中", "大")


def test_load_records_accepts_objects_but_not_other_keys(tmp_path):
    good = tmp_path / "good.json"
    good.write_text(json.dumps([{"image_id": "a", "time_offset_sec": 0, "description": "d", "objects": []}]))
    assert answer.load_records(good)[0]["objects"] == []
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([{"image_id": "a", "time_offset_sec": 0, "description": "d", "extra": 1}]))
    with pytest.raises(SystemExit):
        answer.load_records(bad)


def test_s3_extends_s2_and_attr_request_carries_the_image():
    assert answer.EVENTS_RULES["S3"].startswith(answer.EVENTS_RULES["S2"])
    req = answer.build_attr_request("m", "QUJD", 8192, 512)
    assert req["messages"][1]["images"] == ["QUJD"]
    assert req["format"] is answer.ATTR_SCHEMA
    assert req["messages"][0]["content"] == answer.ATTR_SYSTEM


def _raise_on_urlopen(monkeypatch, exc):
    def fake_urlopen(*args, **kwargs):
        raise exc

    monkeypatch.setattr(answer.request, "urlopen", fake_urlopen)


def test_ask_ollama_shows_missing_model_and_how_to_pull(monkeypatch):
    import io
    from urllib import error

    body = io.BytesIO(b'{"error": "model \'qwen3.5:4b\' not found"}')
    _raise_on_urlopen(
        monkeypatch,
        error.HTTPError("http://localhost:11434/api/chat", 404, "Not Found", {}, body),
    )
    req = {"model": "qwen3.5:4b", "messages": []}
    with pytest.raises(SystemExit) as info:
        answer.ask_ollama("http://localhost:11434", req, 10)
    msg = str(info.value)
    assert "model 'qwen3.5:4b' not found" in msg
    assert "ollama pull qwen3.5:4b" in msg


def test_ask_ollama_explains_timeout_and_refused_connection(monkeypatch):
    from urllib import error

    _raise_on_urlopen(monkeypatch, TimeoutError("timed out"))
    with pytest.raises(SystemExit, match="--timeout"):
        answer.ask_ollama("http://localhost:11434", {"model": "m"}, 900)

    _raise_on_urlopen(monkeypatch, error.URLError(ConnectionRefusedError(61, "Connection refused")))
    with pytest.raises(SystemExit, match="iw3ip-ollama"):
        answer.ask_ollama("http://localhost:11434", {"model": "m"}, 900)


def test_problem_program_stops_before_asking_ollama_while_todos_are_empty(monkeypatch, capsys):
    problem = _load("problem_program")

    def no_ollama(*_a, **_k):
        raise AssertionError("must not ask Ollama while a TODO is empty")

    monkeypatch.setattr(problem.answer, "ask_ollama", no_ollama)
    for argv in (["search", "--question", "q"], ["events"], ["check", "--result", "x.json"]):
        monkeypatch.setattr("sys.argv", ["problem_program.py", *argv])
        with pytest.raises(SystemExit) as exc:
            problem.main()
        assert str(exc.value).startswith("[todo] TODO")


def _picked_event(ids, picked=""):
    return {"summary": "s", "reason": "r", "unconfirmed": [], "picked_up_image_id": picked,
            "evidence": [{"image_id": i, "time_offset_sec": next(
                r["time_offset_sec"] for r in RECORDS if r["image_id"] == i), "observation": "o"}
                for i in ids]}


def test_check_consistency_applies_the_u2_exclusion_rule():
    ids = [r["image_id"] for r in RECORDS]
    first, later = ids[1], ids[-1]
    picked_but_kept = {"included_events": [_picked_event([first], later)], "excluded_events": []}
    assert any("U2 should exclude" in p
               for p in answer.check_consistency(RECORDS, picked_but_kept, "U2"))
    # U1 keeps picked-up events, so the same answer is fine there.
    assert answer.check_consistency(RECORDS, picked_but_kept, "U1") == []
    excluded_without_reason = {"included_events": [], "excluded_events": [_picked_event([first])]}
    assert answer.check_consistency(RECORDS, excluded_without_reason, "U2")
    good = {"included_events": [_picked_event([first])], "excluded_events": [_picked_event([first], later)]}
    assert answer.check_consistency(RECORDS, good, "U2") == []
    unknown = {"included_events": [_picked_event([first], "obs_9999")], "excluded_events": []}
    assert "not in the record" in answer.check_consistency(RECORDS, unknown, "U1")[0]
    before = {"included_events": [_picked_event([later], first)], "excluded_events": []}
    assert "before" in answer.check_consistency(RECORDS, before, "U1")[0]


def test_events_schema_asks_for_picked_up_image_id():
    item = answer.EVENTS_SCHEMA["properties"]["included_events"]["items"]
    assert "picked_up_image_id" in item["required"]


def test_shrink_scales_wide_frames_only():
    np = pytest.importorskip("numpy")
    cv2 = pytest.importorskip("cv2")
    wide = np.zeros((1080, 1920, 3), dtype=np.uint8)
    assert answer.shrink(wide, 640, cv2).shape == (360, 640, 3)
    assert answer.shrink(wide, 0, cv2).shape == wide.shape
    small = np.zeros((240, 320, 3), dtype=np.uint8)
    assert answer.shrink(small, 640, cv2) is small
