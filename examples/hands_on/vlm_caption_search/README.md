# vlm_caption_search — Search stored VLM captions in natural language

Exercise programs for the Part 3 hands-on
[Search stored VLM captions in natural language](https://www.ertl.jp/iw3ip.github.io/hands-on/vlm-caption-search/).

The local VLM hands-on (`local_vlm_distribution`) attaches a caption
(`description_full`) to every image that flows through the publisher.
This exercise treats those captions as a record and asks a **local LLM**
(Ollama) questions about it: first "which images show X", then "did
someone put something down and leave it behind", an event that spans
several observations.

## Files

- `answer_program.py` — reference solution (sub-commands below)
- `problem_program.py` — exercise version with two `TODO`s
- `fixtures/records_sample.json` — 18 made-up captions (a hallway with a
  bench, 2 s apart). No real images are behind them; use them when you
  have no camera or little time.
- `fixtures/ground_truth_sample.json` — answer key for the sample
  record (not sent to the LLM)
- `fixtures/consent_caption_search.json` — consent used by `build`

## 0. Big picture

```
 frames/ (JPEG, in time order)
     │  build ── POST /consents, /media/upload, /simulate/publish  (publisher runs the VLM)
     │       └─ GET /platform/ingest ── description_full per image_url
     ▼
 records.json  [{"image_id": "obs_0001", "time_offset_sec": 0.0, "description": "..."}]
     │
     │  search / events ── POST http://localhost:11434/api/chat
     │                      (system + question + records, format = JSON Schema)
     ▼
 answer JSON ── check (IDs exist? times match? in order?) ── score (sample only)
```

| Sub-command | What it does |
|---|---|
| `capture` | take `--count` webcam frames every `--interval-sec` seconds into `--out-dir` (needs OpenCV: `pip install "opencv-python<5"` in the venv) |
| `build` | publish each image, read `/platform/ingest`, write `records.json`, `records_files.json` (image_id → file) and `records_media.json` (every media file the publisher stored for the images) |
| `search` | single-image search; the answer is `{"matched_ids": [...], "reason": "..."}` |
| `events` | event search; `--system S1` or `S2`, `--question U1`, `U2` or your own text |
| `check` | mechanical check of a saved answer |
| `score` | compare a saved event answer with `ground_truth_sample.json` |
| `cleanup` | delete the images and the publisher's copies of them (such as the face-blurred image) from the publisher's media store |

## 1. Run with the sample record (no publisher needed)

```bash
docker run -d --name iw3ip-ollama -p 11434:11434 -v iw3ip_ollama:/root/.ollama ollama/ollama
docker exec iw3ip-ollama ollama pull qwen3.5:4b

cd examples/hands_on/vlm_caption_search
python3 answer_program.py search --question "はさみが写っていると説明されている画像の ID をすべて返してください。"
python3 answer_program.py events --system S1 --question U1 --out results/u1_s1.json
python3 answer_program.py events --system S2 --question U1 --out results/u1_s2.json
python3 answer_program.py check --result results/u1_s2.json
python3 answer_program.py score --result results/u1_s2.json
```

On a CPU-only PC, one event question over the 18 sample captions took
4.5 to 8 minutes in a trial (a `search` question, 20 to 75 s). A record of 150 observations took 4 to 8 minutes per
question in a trial, so keep your own record to about 20 images.

## 2. Build a record from your own images

Start the publisher with the VLM as in the local VLM hands-on
(`--profile vlm`, `VLM_BACKEND=ollama`, `PLATFORM_INGEST_READ_ENABLED=true`),
then:

```bash
python3 answer_program.py capture --out-dir frames --count 12 --interval-sec 2
python3 answer_program.py build --images frames --interval-sec 2 --out records.json
python3 answer_program.py events --records records.json --system S2 --question U1
```

`moondream` sometimes returns an empty caption for an image (the row
then carries `processing_warnings: ["vlm_unavailable"]`), and it tends to
do so again for the same image. `build` leaves such images out with a
warning and keeps the numbering, so `obs_0002` stays missing rather than
shifting the later IDs. `--retries N` publishes them again N times.

Only photograph yourself or people who agreed to it. When you are done,
delete the images from the publisher too, **before** stopping it
(`docker compose down` keeps the `publisher_data` volume, and the
publisher stores a face-blurred copy of each image under another name):

```bash
python3 answer_program.py cleanup --images frames --media records_media.json
rm -rf frames records.json records_files.json records_media.json results
``` `build` publishes
each image once; to rebuild `records.json` from rows already in the
publisher (for example with `--field description_summary`), add
`--skip-publish`.

## 3. Exercise: fill in the two TODOs

- **TODO 1 `build_search_schema()`** — the JSON Schema for
  `{matched_ids, reason}` that Ollama uses to constrain the output.
- **TODO 2 `check_events()`** — return the problems in an event answer:
  unknown `image_id`, `time_offset_sec` that differs from the record,
  evidence out of time order.

```bash
python3 problem_program.py search --question "傘が写っていると説明されている画像の ID をすべて返してください。"
python3 problem_program.py check --result results/u1_s2.json
```

Compare with `answer_program.py`. The tests in
`tests/test_vlm_caption_search.py` cover the reference functions.

## 4. Going further

- Add a question of your own (for example, "someone was there for more
  than 10 seconds") and an answer key for it.
- Run the same questions with `--field description_summary` and compare
  what the search can and cannot find.
- Pass 4 images directly to a VLM with the same question and compare the
  time and the answer with the caption-based search.
