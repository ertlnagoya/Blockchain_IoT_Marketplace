# Phase 2 Webcam Event Sharing Hands-on Program

## Goal

Send a `possible_littering` event to `/simulate/publish` and compare `allowed` and `denied` by purpose.

## Files

- `problem_program.py` — exercise version with a `TODO` in `build_publish_request()`
- `answer_program.py` — reference solution
- `../../payload_possible_littering.json` — the event sent by both programs (`--event-file` to change)
- `../../consent_possible_littering.json` — the consent registered below

## Prerequisites

Run these from the repository root. The hands-on page is
[Share only detection events](https://www.ertl.jp/iw3ip.github.io/hands-on/webcam-event-sharing/)
(Japanese, with an English version on the same site).

1. Stop the IPFS stack from the quick start if it is running
   (`cd ipfs && docker compose down`); it also uses port 8080.

2. Start the publisher (no compose profile is needed):

```bash
PLATFORM_INGEST_READ_ENABLED=true docker compose -f infra/docker-compose.yml up --build -d
curl http://localhost:8080/health
```

`PLATFORM_INGEST_READ_ENABLED=true` turns on `GET /platform/ingest`
(demo-only, unauthenticated) so you can see the shared events. The
programs only call `POST /simulate/publish` and work without it.

3. Register the consent, which allows `home/event/possible_littering`
   for `community_cleaning` and `research` only:

```bash
curl -X POST http://localhost:8080/consents \
  -H 'Content-Type: application/json' \
  -d @examples/consent_possible_littering.json
```

Without this consent every purpose is `denied` (`no_matching_consent`).

## Run

Complete the `TODO` in `problem_program.py`, then:

```bash
python3 examples/hands_on/phase2_webcam_event_sharing/problem_program.py --purpose community_cleaning
```

Expected:

```json
{"status":"allowed","dataset_id":"home/event/possible_littering"}
```

A purpose the consent does not list is denied:

```bash
python3 examples/hands_on/phase2_webcam_event_sharing/problem_program.py --purpose advertising
```

```json
{"status":"denied","dataset_id":"home/event/possible_littering","reason":"no_matching_consent"}
```

Check the results with `curl http://localhost:8080/platform/ingest` and
`curl http://localhost:8080/audit/logs`. Compare with
`answer_program.py` if needed.
