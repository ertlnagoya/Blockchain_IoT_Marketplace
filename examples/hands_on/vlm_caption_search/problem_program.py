#!/usr/bin/env python3
"""Exercise version of the VLM caption search hands-on (two TODOs).

Everything except the two functions below comes from answer_program.py,
so the sub-commands are the same (capture / build / search / events /
check / score). Fill in the TODOs, then run, for example:

  python3 problem_program.py search --question "はさみが写っていると説明されている画像の ID をすべて返してください。"
  python3 problem_program.py events --system S2 --question U1 --out results/u1_s2.json
  python3 problem_program.py check --result results/u1_s2.json

Until a TODO is filled in, the sub-command that needs it (search for
TODO 1; events and check for TODO 2) stops at once with a [todo] message.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "answer_program", Path(__file__).resolve().parent / "answer_program.py"
)
answer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(answer)


def build_search_schema() -> dict:
    """TODO 1: JSON Schema for the single-image search answer.

    The answer must be an object with exactly two keys:
      - matched_ids: an array of strings (the image_id values)
      - reason:      a string
    Both are required, and no other key is allowed.

    Ollama's /api/chat takes this dict as ``format`` and constrains the
    model's output to it. Compare with EVENTS_SCHEMA in answer_program.py.
    """
    raise NotImplementedError("TODO 1: return the JSON Schema for {matched_ids, reason}")


def check_events(records: list[dict], answer_json: dict) -> list[str]:
    """TODO 2: mechanical check of an event-search answer.

    For every event in answer_json["included_events"] and
    answer_json["excluded_events"], look at each item of "evidence" and
    return a list of problems (an empty list means it passes):
      - the image_id is not in ``records``
      - the time_offset_sec differs from the record's time for that image_id
      - the evidence is not in time order
    Hint: build {image_id: time_offset_sec} from records first.
    """
    raise NotImplementedError("TODO 2: check IDs, times and order of the evidence")


def _stop_until_done(message: str):
    """A stand-in sub-command that stops before asking Ollama anything."""
    def run(_args) -> None:
        raise SystemExit(f"[todo] {message}")
    return run


def main() -> None:
    # Swap the two pieces into the reference program, then run it. A
    # sub-command whose TODO is still empty stops at once, so it neither
    # falls back to the reference code nor waits minutes for the LLM first.
    try:
        answer.SEARCH_SCHEMA = build_search_schema()
    except NotImplementedError as exc:
        answer.cmd_search = _stop_until_done(f"{exc}; search needs it")
    try:
        check_events([], {"included_events": [], "excluded_events": []})
    except NotImplementedError as exc:
        answer.cmd_events = _stop_until_done(f"{exc}; events and check need it")
        answer.cmd_check = answer.cmd_events
    else:
        answer.check_events = check_events
    answer.main()


if __name__ == "__main__":
    main()
