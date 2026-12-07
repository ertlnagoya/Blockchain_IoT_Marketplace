# Phase 3 LLM Planner Hands-on Program

## Goal

Send a request to `/assistant/plan` while the assistant is running in `llm` mode, then verify that a structured plan is returned.

This exercise runs on the `main` branch. The hands-on page is
[LLM planner](https://www.ertl.jp/iw3ip.github.io/hands-on/llm-planner/)
(Japanese, with an English version on the same site).

## Files

- `problem_program.py`
- `answer_program.py`

## Related example files

- `../../phase3_request_park_safety.json`
- `../../phase3_request_station_warning.json`
- `../../../.env.local.example`

## Recommended hands-on flow

1. Start the assistant with the stub provider on the host (from the
   repository root, in the Python venv):

```bash
ASSISTANT_PLANNER_MODE=llm \
ASSISTANT_PLANNER_NAME=llm-planner-stub-v1 \
ASSISTANT_LLM_PROVIDER=stub \
uvicorn assistant.app.main:app --host 0.0.0.0 --port 8090
```

Do not use the Docker Compose `assistant` profile for this step: that
service runs the rule-based planner, so `planner_name` is
`rule-based-planner-v1`, not `llm-planner-stub-v1`.

2. Run the problem program:

```bash
python3 examples/hands_on/phase3_llm_planner/problem_program.py
```

Expected:

```json
{
  "planner_name": "llm-planner-stub-v1",
  "target_area": "park-north",
  "watch_events": ["possible_littering", "suspicious_activity"],
  "planner_diagnostics": {
    "label": "OK",
    "color_hint": "green",
    "code": "llm_plan_generated",
    "category": "success",
    "user_message": "LLM planner generated a plan successfully."
  }
}
```

3. Try the English request:

```bash
python3 examples/hands_on/phase3_llm_planner/problem_program.py \
  --request-file examples/phase3_request_station_warning.json
```

Expected:

```json
{
  "planner_name": "llm-planner-stub-v1",
  "target_area": "station-front",
  "watch_events": ["suspicious_activity"],
  "planner_diagnostics": {
    "label": "OK",
    "color_hint": "green",
    "code": "llm_plan_generated",
    "category": "success",
    "user_message": "LLM planner generated a plan successfully."
  }
}
```

4. If needed, compare with the answer program:

```bash
python3 examples/hands_on/phase3_llm_planner/answer_program.py
```

## Real API path

To test with an actual OpenAI-compatible API:

```bash
cp .env.local.example .env.local
docker compose -f infra/docker-compose.yml --profile assistant-llm up --build -d assistant-llm
```

Then run the same program again.

To use an OpenAI-compatible LLM running on your PC instead, set
`ASSISTANT_LLM_API_BASE_URL` in `.env.local` to
`http://host.docker.internal:<port>/v1` (the container cannot reach the
host's `localhost`; on Linux use the PC's LAN IP). A local model can take
longer than the default `ASSISTANT_LLM_TIMEOUT_SECONDS=20`; when it does,
the assistant falls back (see Troubleshooting), so raise the value in
`.env.local` (for example `export ASSISTANT_LLM_TIMEOUT_SECONDS=120`) and
start `assistant-llm` again.

## Local HTTP mock path

If you want to exercise the `openai_compatible` HTTP path without a real external API:

```bash
uvicorn examples.phase3_llm_mock_server:app --host 127.0.0.1 --port 18000
```

In another terminal:

```bash
source examples/phase3_llm_mock.env.example
uvicorn assistant.app.main:app --host 0.0.0.0 --port 8090
```

Docker Compose alternative:

```bash
docker compose -f infra/docker-compose.yml --profile llm-mock up --build -d llm-mock
source examples/phase3_llm_mock.env.example
uvicorn assistant.app.main:app --host 0.0.0.0 --port 8090
```

Then run:

```bash
python3 examples/hands_on/phase3_llm_planner/answer_program.py
```

Expected:

```json
{
  "planner_name": "llm-planner-mock-http-v1",
  "target_area": "park-north",
  "planner_diagnostics": {
    "label": "OK",
    "color_hint": "green",
    "code": "llm_plan_generated",
    "category": "success",
    "user_message": "LLM planner generated a plan successfully."
  }
}
```

## Pytest for the exercise

The repository includes a reusable pytest file for this exercise:

```bash
pytest -q tests/test_phase3_llm_hands_on_program.py
```

By default, it validates `answer_program.py`.

After completing the TODOs in `problem_program.py`, learners can run:

```bash
PHASE3_LLM_HANDS_ON_MODULE=examples.hands_on.phase3_llm_planner.problem_program \
pytest -q tests/test_phase3_llm_hands_on_program.py
```

## Troubleshooting

When the LLM API cannot be used, `/assistant/plan` does not return an error.
It returns a plan from the rule-based fallback planner
(`planner_name` is `rule-based-fallback-v1`) and `planner_diagnostics`
shows `label` `Fallback`, `color_hint` `amber` and the reason. Read the
response with `curl` to see `planner_diagnostics.error_message` (the
programs print only `code`, `category`, `label`, `color_hint` and
`user_message`).

- `code` is `llm_provider_error` (category `provider`): the API could not be used.
  - `missing api_key` / `missing api_base_url` / `missing model`: set
    `ASSISTANT_LLM_API_KEY` / `ASSISTANT_LLM_API_BASE_URL` / `ASSISTANT_LLM_MODEL`
  - `LLM API returned HTTP 401`: check `ASSISTANT_LLM_API_KEY`
  - `LLM API returned HTTP 404` or `405`: check `ASSISTANT_LLM_API_BASE_URL`
    (it must serve `/chat/completions`) and `ASSISTANT_LLM_MODEL`
  - `could not reach LLM API (ConnectError)`: check the host and port of
    `ASSISTANT_LLM_API_BASE_URL`; `(ReadTimeout)`: the model did not answer
    within `ASSISTANT_LLM_TIMEOUT_SECONDS` (default 20)
  - `model response is not valid JSON`: use a model that supports JSON mode
- `code` is `llm_output_invalid` (category `validation`): the model returned
  JSON, but the plan failed validation; `error_message` names the field or
  the area / event / action that is not allowed.
- `Internal Server Error` (HTTP 500) for an LLM error: the checkout is old
  and does not fall back yet. `git pull`, then restart `uvicorn` or rebuild
  with `--build`.
- `station-front` is not returned: update `main` (`git pull`).
