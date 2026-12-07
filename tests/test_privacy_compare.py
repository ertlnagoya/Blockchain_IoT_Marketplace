"""privacy_compare hands-on: the mock cloud records what it receives, and the
text-only configuration (D) sends no pixels."""
from __future__ import annotations

import importlib.util
import json
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "examples" / "hands_on" / "privacy_compare"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _start_mock(tmp_path):
    mock = _load("mock_cloud_server")
    server = mock.serve(0, tmp_path / "received", None, "moondream")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_mock_cloud_records_image_and_text(tmp_path):
    answer = _load("answer_program")
    server, url = _start_mock(tmp_path)
    try:
        reply = answer.ask_cloud(url, "A", "describe", b"\xff\xd8fake-jpeg\xff\xd9")
    finally:
        server.shutdown()
    record = json.loads((tmp_path / "received" / "001.json").read_text())
    assert record["tag"] == "A"
    assert record["image_bytes"] == len(b"\xff\xd8fake-jpeg\xff\xd9")
    assert (tmp_path / "received" / record["image_files"][0]).read_bytes().startswith(b"\xff\xd8")
    assert "image" in reply


def test_text_only_config_sends_no_image(tmp_path):
    answer = _load("answer_program")
    server, url = _start_mock(tmp_path)
    sir = {
        "frame_id": "f-1",
        "people": {"count": 1, "identities": ["alice"]},
        "objects": [{"label": "person", "bbox": [1, 2, 3, 4]}],
        "sensitive_regions": [{"type": "face", "bbox": [1, 2, 3, 4], "confidence": 0.9}],
        "privacy_risk_score": 0.9,
    }
    text = answer.sir_to_text(sir)
    try:
        answer.ask_cloud(url, "D", text, None)
    finally:
        server.shutdown()
    record = json.loads((tmp_path / "received" / "001.json").read_text())
    assert record["image_bytes"] == 0 and record["image_files"] == []
    assert json.loads(text) == {
        "people_count": 1,
        "objects": ["person"],
        "sensitive_region_types": ["face"],
        "privacy_risk_score": 0.9,
    }
    for leaked in ("alice", "bbox", "f-1"):
        assert leaked not in record["text"]


def test_redact_faces_blurs_the_face_found_by_yunet():
    """Config C: the reference redact_faces() finds the drawn face with YuNet
    and blurs it so the detector no longer finds it."""
    import pytest

    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    from test_face_detector import _drawn_face

    answer = _load("answer_program")
    ok, buf = cv2.imencode(".jpg", _drawn_face())
    blurred, faces = answer.redact_faces(buf.tobytes())
    assert faces == 1
    again, faces_after = answer.redact_faces(blurred)
    assert faces_after == 0


def test_blur_region_kernel_follows_the_region_width():
    """The reference blur keeps the region size and blurs a wide (close-up)
    region about as strongly, relative to its size, as a narrow one."""
    import pytest

    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    answer = _load("answer_program")
    rng = np.random.default_rng(0)
    for size in (60, 400):
        # a pattern whose detail scales with the region (a face seen closer)
        base = rng.integers(0, 256, (16, 16, 3), dtype=np.uint8)
        region = cv2.resize(base, (size, size), interpolation=cv2.INTER_NEAREST)
        out = answer.blur_region(region)
        assert out.shape == region.shape
        small = cv2.resize(out, (16, 16), interpolation=cv2.INTER_AREA).astype(float)
        assert small.std() < 0.25 * base.std()


def _start_slow(release: threading.Event):
    """A server that holds every POST until `release` is set (a slow VLM)."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Slow(BaseHTTPRequestHandler):
        def do_POST(self):
            release.wait(10)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"response": "late"}')
            except OSError:
                pass  # the client already gave up

        def log_message(self, fmt, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


@pytest.mark.parametrize("program", ["answer_program", "problem_program"])
def test_timeouts_are_recorded_and_the_report_is_written(tmp_path, monkeypatch, program):
    """A slow cloud (A, C, D) and a slow local VLM (B) time out after
    --timeout seconds; each becomes a row and report.md is still written."""
    module = _load(program)
    release = threading.Event()
    slow, url = _start_slow(release)
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"\xff\xd8fake-jpeg\xff\xd9")
    monkeypatch.setattr(module, "redact_faces", lambda jpeg: (jpeg, 0))
    monkeypatch.setattr(module, "analyze_locally", lambda *a, **k: {"people": {"count": 0}})
    args = module.argparse.Namespace(
        image=str(image), camera_index=0, cloud_url=url, publisher_url="http://unused",
        ollama_url=url, ollama_model="m", out_dir=str(tmp_path / "results"), timeout=0.3,
    )
    try:
        log = module.run(args)
    finally:
        release.set()
        slow.shutdown()
    assert [row["config"][0] for row in log] == ["A", "B", "C", "D"]
    for row in log:
        assert "timed out after 0.3 s" in row["answer"], row
        assert "not reachable" not in row["answer"]
    assert (tmp_path / "results" / "report.md").read_text().count("timed out after 0.3 s") == 4
    assert len((tmp_path / "results" / "outbound.jsonl").read_text().splitlines()) == 4


def test_local_vlm_socket_timeout_is_reported_as_timeout(tmp_path, monkeypatch):
    """socket.timeout raised by urlopen (an OSError) is not reported as
    'not reachable'."""
    import socket

    answer = _load("answer_program")

    def fake_urlopen(req, timeout):
        raise socket.timeout("timed out")

    monkeypatch.setattr(answer.urllib.request, "urlopen", fake_urlopen)
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"\xff\xd8fake-jpeg\xff\xd9")
    monkeypatch.setattr(answer, "redact_faces", lambda jpeg: (jpeg, 0))
    monkeypatch.setattr(answer, "analyze_locally", lambda *a, **k: {})
    args = answer.argparse.Namespace(
        image=str(image), camera_index=0, cloud_url="http://cloud", publisher_url="http://pub",
        ollama_url="http://ollama", ollama_model="m", out_dir=str(tmp_path / "results"), timeout=7,
    )
    log = answer.run(args)
    assert log[1]["answer"] == "(failed: local VLM at http://ollama timed out after 7 s)"
    assert log[0]["answer"] == "(failed: the cloud at http://cloud timed out after 7 s)"


def test_mock_cloud_answers_504_when_ollama_times_out(tmp_path):
    """The mock's own --timeout bounds its Ollama call; the client records
    the 504 and carries on."""
    mock = _load("mock_cloud_server")
    answer = _load("answer_program")
    release = threading.Event()
    slow, slow_url = _start_slow(release)
    server = mock.serve(0, tmp_path / "received", slow_url, "moondream", timeout=0.3)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    args = answer.argparse.Namespace(cloud_url=url, timeout=30)
    try:
        reply = answer.try_cloud(args, "A", "describe", b"\xff\xd8fake-jpeg\xff\xd9")
    finally:
        release.set()
        server.shutdown()
        slow.shutdown()
    assert "HTTP 504" in reply and "timed out after 0.3 s" in reply
