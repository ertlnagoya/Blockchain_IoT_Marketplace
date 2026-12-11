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
- `fixtures/records_webcam_like.json` — 8 made-up captions modelled on a
  webcam trial with `moondream`: one small white case is called an
  "iPod", a "mouse" and a "box" in turn (used in section 4)
- `fixtures/records_webcam_like_attr.json` — the same record with
  hand-written `objects`, in the form `attributes` writes them
- `fixtures/ground_truth_webcam_like.json` — answer key for both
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
 answer JSON ── check (IDs exist? times match? in order? contradictions?) ── score (sample only)
```

| Sub-command | What it does |
|---|---|
| `capture` | take `--count` webcam frames every `--interval-sec` seconds into `--out-dir`, scaled down to `--max-width` pixels (default 640; `0` keeps the camera's size; needs OpenCV: `pip install "opencv-python<5"` in the venv) |
| `build` | publish each image, read `/platform/ingest`, write `records.json`, `records_files.json` (image_id → file) and `records_media.json` (every media file the publisher stored for the images) |
| `search` | single-image search; the answer is `{"matched_ids": [...], "reason": "..."}` |
| `events` | event search; `--system S1`, `S2` or `S3`, `--question U1`, `U2` or your own text |
| `attributes` | (section 4) ask a vision LLM for the category, colour, size and place of the objects in each image and write `records_attr.json` |
| `check` | mechanical check of a saved answer (also run by `search` and `events`) |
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
2 to 4.5 minutes on an idle Apple M3 and 4.5 to 8 minutes on a busy one
(a `search` question, 20 to 75 s; three searches and three event questions kept the LLM
busy for about 12 minutes in total on the idle PC). A record of 150 observations took 4 to 8 minutes per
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

`moondream` used to return an empty caption for some images (the row
then carries `processing_warnings: ["vlm_unavailable"]`), and did so
again for the same image. Since the publisher's summary prompt for
`moondream` was changed (PR #77), five test frames that had two empty
captions before all got one. In case it still happens, `build` leaves such images out with a
warning and keeps the numbering, so `obs_0002` stays missing rather than
shifting the later IDs. `--retries N` publishes them again N times.

Only photograph yourself or people who agreed to it. When you are done,
delete the images from the publisher too, **before** stopping it
(`docker compose down` keeps the `publisher_data` volume, and the
publisher stores a face-blurred copy of each image under another name):

```bash
python3 answer_program.py cleanup --images frames --media records_media.json
rm -rf frames records.json records_files.json records_media.json results
```

`capture` scales the frames down to 640 pixels wide, because a webcam
often gives 1920×1080 and the publisher blurs, stores and sends the
whole frame. In a trial, one photo at 1920×1080 (450 KB) and the same
photo at 640×360 (68 KB) got the same `moondream` caption, word for
word. The time per image did not clearly change (370–580 s against
430–470 s on a PC under heavy load), so do not expect a shorter
`build`; the smaller files are what you gain.

`build` publishes each image once; to rebuild `records.json` from rows already in the
publisher (for example with `--field description_summary`), add
`--skip-publish`.

## 3. Exercise: fill in the two TODOs

- **TODO 1 `build_search_schema()`** — the JSON Schema for
  `{matched_ids, reason}` that Ollama uses to constrain the output.
- **TODO 2 `check_events()`** — return the problems in an event answer:
  unknown `image_id`, `time_offset_sec` that differs from the record,
  evidence out of time order.

While a TODO is empty, the sub-command that needs it (`search` for
TODO 1; `events` and `check` for TODO 2) prints `[todo] ...` and stops
before asking Ollama.

```bash
python3 problem_program.py search --question "傘が写っていると説明されている画像の ID をすべて返してください。"
python3 problem_program.py check --result results/u1_s2.json
```

`check` in `answer_program.py` also looks for one kind of contradiction.
Each event carries `picked_up_image_id`: the record in which the object
was picked up later, or `""`. For `U2`, an event with a pick-up must be in
`excluded_events`, and an excluded event must name its pick-up. In a
webcam trial the LLM kept an event in `included_events` although its own
evidence said the object was picked up afterwards; this is the kind of
mistake a program can catch without knowing what really happened.
With these changes, the same webcam record and the same question (full
captions, `U2`, `S3`) gave a different answer: the iPhone left on the
desk in `included_events`, and the screwdriver in `excluded_events` as
"may have been picked up". `check` flagged the latter, because no record
shows the pick-up. The answer also wrote in `unconfirmed` that the
actions were guesses, instead of repeating "opening the iPhone" from the
captions. The same question asked again gives the same answer (the
program sends `temperature` 0 and `seed` 0), so what varies is the answer
across records and rules.

Over the eight combinations (full / summary × U1 / U2 × S2 / S3), U2 × S3
became right for both kinds of caption, but U2 × S2 put the screwdriver in
both `included_events` and `excluded_events`. The LLM also left
`picked_up_image_id` empty in all eight answers, so every excluded event
was flagged. After the U2 question itself asked for
`picked_up_image_id`, the LLM filled it in more often (in 5 of 8
answers with an excluded event, over two webcam records), but not
always, and once with the wrong record. The answers still contradicted themselves in ways `check` cannot see:
the same object kept and excluded, or the wrong object named as picked
up. Read the answers; a passing `check` is not a correct answer.

Compare with `answer_program.py`. The tests in
`tests/test_vlm_caption_search.py` cover the reference functions.

## 4. Improvement exercise: one object, a different name in each caption

With a real webcam, `moondream` described one small white case as an
"iPod", then a "mouse", then a "box". The LLM then cannot tell that the
case was put down and left behind: it reasons correctly from captions
that do not say so. Two changes are tried here, without hiding that the
captions lost the information:

- **`S3`** (at search time) — S2 plus: an object with another name but
  the same colour, size and place may be the same object; say so in
  `reason` and `unconfirmed`. An object that stays in the same place all
  the time is not something that was let go.
- **`attributes`** (at build time) — ask a vision LLM (`qwen3.5:4b`
  takes images) to fill in fixed fields per object: `category` from a
  fixed list, `color`, `size` (小 / 中 / 大), `place` and `held`. The name,
  which is what varied, is left out on purpose.

```bash
# with the made-up webcam-like record (no camera needed)
python3 answer_program.py events --records fixtures/records_webcam_like.json --system S2 --question U1 --out results/wl_s2.json
python3 answer_program.py events --records fixtures/records_webcam_like.json --system S3 --question U1 --out results/wl_s3.json
python3 answer_program.py events --records fixtures/records_webcam_like_attr.json --system S3 --question U1 --out results/wla_s3.json
python3 answer_program.py score --result results/wl_s3.json --key fixtures/ground_truth_webcam_like.json

# with your own record from section 2
python3 answer_program.py attributes --records records.json --images frames --out records_attr.json
python3 answer_program.py events --records records_attr.json --system S3 --question U1
```

`attributes` sends each image straight to Ollama on the PC, not through
the publisher, so the image is not face-blurred: use it only with
images of your own hands or desk. It reads every image (about 90 s
per image on an idle Apple M3, CPU only), and it needs the memory of
the vision model: run it while the `vlm` container is idle. Also run
`S3` on the sample record (`records_sample.json`) to see whether the
looser rule makes up events.

In one trial (CPU only, `qwen3.5:4b`), S2 on the captions cited the
right frames but called the mouse "another object"; S3 on the captions
linked iPod, mouse and box as one object and said the names differ.
`objects` with names made S3 follow the name and find nothing; without
names it found the event but misread `held`. On 5 synthetic frames,
`attributes` itself wrote one red box as "medium / container" and then
"small / tableware". Neither change brings back what the captions lost.

The publisher's full prompt for `moondream` asks for "visible names,
brands, and locations". In a second webcam trial (12 frames: a
screwdriver and a phone put down, then the screwdriver taken), captions
from this prompt said twice that someone was doing something that the
frames do not show ("using a screwdriver to open the phone"). A prompt
that asked only for what is visible, and not for actions, made one such
claim and kept the names (Raspberry Pi, iPhone). But the search answers
were no better: over U1 / U2 × S2 / S3, neither prompt gave a fully
right answer, because no caption from either prompt mentions the
screwdriver in the frame where it is taken. The publisher's prompt is
left as it is, since other hands-on pages read `description_full` too.

## 5. Going further

- Add a question of your own (for example, "someone was there for more
  than 10 seconds") and an answer key for it.
- Run the same questions with `--field description_summary` and compare
  what the search can and cannot find. On five synthetic frames (a red box
  is put on a table and left there), the summaries after PR #84 found the
  event with S2 and S3, while the full captions did not find it with any
  rule. Both kinds of caption still added objects that are not in the
  frames (a tablecloth, a window, a bench). Before PR #84 every summary
  began "urn of …" and no rule found the event.
- Pass 4 images directly to a VLM with the same question and compare the
  time and the answer with the caption-based search.
