#!/usr/bin/env python3
"""Delete the images a hands-on sent to the publisher, and their copies.

``/media/upload`` stores every image as ``<sha256>.<ext>`` in the
publisher's media store (``/data/media`` in the ``infra_publisher_data``
volume). The publisher may also store derived copies under other names,
for example the face-blurred image (``image_url_redacted``) when it runs
with ``IMAGE_REDACTION_BACKEND=opencv``, and C2PA side files
(``.c2pa/<sha256>.json``). ``docker compose down`` keeps the volume, so
these files stay behind after a hands-on.

The volume also holds the issuer key, the consents and the audit log
used by other hands-on pages, so it must not be deleted as a whole.
This helper deletes only the files that belong to the given images:

    python3 examples/hands_on/media_cleanup.py snapshot.jpg

When the files are gone (for example a snapshot was taken again under
the same name), ``--all-ingested`` deletes every image in the rows the
publisher has received since it started, with their copies.

Run it while the publisher is still running: the derived copies are
found through ``GET /platform/ingest`` (the publisher must run with
``PLATFORM_INGEST_READ_ENABLED=true``), and the ingested rows are kept
only in memory, so they are gone once the publisher stops.

When the images are not on this PC (uploaded from a phone, or made
inside a program) or ``/platform/ingest`` cannot be read, use a mark
instead. Set it before sending anything, and later delete every media
file the publisher stored after the mark, derived copies included:

    python3 examples/hands_on/media_cleanup.py --mark
    ... send images ...
    python3 examples/hands_on/media_cleanup.py --since-mark

The mark is a file next to the media store, in the same volume, so it
survives a restart of the publisher. A file that was already stored
before the mark (the same image sent again) is left alone.

Only the standard library is needed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from examples.hands_on.common import get_json  # noqa: E402

DEFAULT_CONTAINER = "iw3ip-publisher"
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")

# Runs inside the publisher container with the media names as "$@".
# Deletes <sha>.<ext> (any extension) and the C2PA side file, and prints
# how many files it deleted.
CLEANUP_SCRIPT = (
    'cd "$MEDIA_STORE_PATH" || exit 1; n=0; '
    'for s in "$@"; do for f in "$s".* ".c2pa/$s.json"; do '
    'if [ -e "$f" ]; then rm -f "$f"; n=$((n+1)); fi; done; done; echo "$n"'
)

# Runs inside the publisher container (python is in the image).
# "since": print the names of the media files stored at or after the
# mark, one per line; exit 3 without a mark.
# "mark": touch the mark file. When files stored after the previous mark
# are still there, print how many and exit 4 instead (unless "force"),
# so that moving the mark does not hide them from --since-mark.
MARK_SCRIPT = """
import os, sys
from pathlib import Path
store = Path(os.environ["MEDIA_STORE_PATH"])
mark = store.parent / ".hands_on_media_mark"
def since():
    t = mark.stat().st_mtime_ns
    return sorted({p.name.split(".", 1)[0] for p in store.iterdir()
                   if p.is_file() and p.stat().st_mtime_ns >= t})
if sys.argv[1] == "mark":
    if mark.exists() and "force" not in sys.argv[2:] and since():
        print(len(since()))
        sys.exit(4)
    mark.write_text("")
    os.utime(mark)
    sys.exit(0)
if not mark.exists():
    sys.exit(3)
print("\\n".join(since()))
"""


def _exec(container: str, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", "exec", container, *args], capture_output=True, text=True)


def _publisher_down(container: str, stderr: str, what: str = "reach") -> SystemExit:
    return SystemExit(
        f"could not {what} {container} ({stderr.strip()}): start the publisher "
        "again (docker compose -f infra/docker-compose.yml up -d publisher) and retry"
    )


def set_mark(container: str = DEFAULT_CONTAINER, force: bool = False) -> None:
    """Remember now: --since-mark deletes the media stored after this."""
    result = _exec(container, ["python", "-c", MARK_SCRIPT, "mark", *(["force"] if force else [])])
    if result.returncode == 4:
        raise SystemExit(
            f"{result.stdout.strip()} media names stored after the previous mark are not deleted "
            "yet: delete them first with --since-mark (or keep them and move the mark "
            "with --mark --force)"
        )
    if result.returncode != 0:
        raise _publisher_down(container, result.stderr)


def names_since_mark(container: str = DEFAULT_CONTAINER) -> set[str]:
    """Names of the media files the publisher stored after the mark."""
    result = _exec(container, ["python", "-c", MARK_SCRIPT, "since"])
    if result.returncode == 3:
        raise SystemExit("no mark: run media_cleanup.py --mark before sending images "
                         "(images sent before that have to be given as files)")
    if result.returncode != 0:
        raise _publisher_down(container, result.stderr)
    return {n for n in result.stdout.split() if SHA256_HEX.match(n)}


def media_sha(image_url: str) -> str:
    """/media/<sha256>.jpg?... -> <sha256>."""
    return image_url.split("?", 1)[0].rsplit("/", 1)[-1].split(".", 1)[0]


def file_sha(path: Path) -> str:
    """The name /media/upload gives a file: the sha256 of its bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _media_urls(value) -> list[str]:
    """Every /media/ URL in a row, nested values included."""
    if isinstance(value, str):
        return [value] if "/media/" in value else []
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return [url for item in value for url in _media_urls(item)]
    return []


def derived_names(rows: list[dict], shas: set[str]) -> set[str]:
    """Media names in the ingested rows of the given images.

    A row belongs to an image when its ``image_url`` names one of
    ``shas``. Every ``/media/`` URL in such a row (the image itself, the
    face-blurred copy in ``image_url_redacted``, the C2PA summary card in
    ``provenance.summary_card_url``, ...) is returned.
    """
    names: set[str] = set()
    for row in rows:
        url = row.get("image_url")
        if not isinstance(url, str) or media_sha(url) not in shas:
            continue
        names.update(media_sha(u) for u in _media_urls(row))
    return names


def fetch_ingest(base_url: str) -> list[dict] | None:
    """The ingested rows, or None when they cannot be read."""
    try:
        rows = get_json(base_url.rstrip("/") + "/platform/ingest")
    except Exception:  # noqa: BLE001 - stopped, or the read endpoint is disabled
        return None
    return rows if isinstance(rows, list) else None


def ingested_names(rows: list[dict]) -> set[str]:
    """Every media name in the ingested rows."""
    return {media_sha(u) for row in rows for u in _media_urls(row)}


def expand_names(shas: set[str], rows: list[dict] | None) -> set[str]:
    """The given names plus their derived copies, valid sha256 names only."""
    names = set(shas)
    if rows:
        names |= derived_names(rows, shas)
    return {n for n in names if SHA256_HEX.match(n)}


def delete_media(names: set[str], container: str = DEFAULT_CONTAINER) -> int:
    """Delete the media files of ``names`` in the publisher container.

    Returns the number of files deleted. Raises SystemExit when the
    container cannot be reached.
    """
    if not names:
        return 0
    result = _exec(container, ["sh", "-c", CLEANUP_SCRIPT, "sh", *sorted(names)])
    if result.returncode != 0:
        raise _publisher_down(container, result.stderr, "delete from")
    try:
        return int(result.stdout.strip() or 0)
    except ValueError:
        return 0


def cleanup(
    files: list[Path],
    names: set[str] | None = None,
    *,
    base_url: str = "http://localhost:8080",
    container: str = DEFAULT_CONTAINER,
    all_ingested: bool = False,
    since_mark: bool = False,
) -> dict:
    """Delete ``files`` (as uploaded) and ``names`` with their copies.

    With ``all_ingested``, every image in the ingested rows is deleted too.
    With ``since_mark``, every media file stored after the mark is deleted too.
    Returns ``{"names": [...], "deleted": n, "ingest_read": bool}``.
    """
    shas = set(names or ())
    for path in files:
        shas.add(file_sha(path))
    rows = fetch_ingest(base_url)
    if all_ingested:
        if rows is None:
            raise SystemExit("--all-ingested needs GET /platform/ingest: the publisher must be "
                             "running with PLATFORM_INGEST_READ_ENABLED=true")
        shas |= ingested_names(rows)
    if since_mark:
        shas |= names_since_mark(container)
    all_names = expand_names(shas, rows)
    deleted = delete_media(all_names, container)
    return {"names": sorted(all_names), "deleted": deleted, "ingest_read": rows is not None}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("files", nargs="*", type=Path,
                        help="the image files that were sent to /media/upload")
    parser.add_argument("--names", type=Path,
                        help="JSON list of media names (sha256) to delete as well")
    parser.add_argument("--all-ingested", action="store_true",
                        help="also delete every image in GET /platform/ingest (all the rows "
                             "the publisher received since it started)")
    parser.add_argument("--mark", action="store_true",
                        help="set the mark now (run it before sending images) and exit")
    parser.add_argument("--force", action="store_true",
                        help="with --mark: move the mark even if media stored after the "
                             "previous mark are not deleted yet")
    parser.add_argument("--since-mark", action="store_true",
                        help="also delete every media file the publisher stored after the mark")
    parser.add_argument("--base-url", default="http://localhost:8080")
    parser.add_argument("--container", default=DEFAULT_CONTAINER)
    args = parser.parse_args(argv)

    if args.mark:
        set_mark(args.container, args.force)
        print(f"[cleanup] mark set in {args.container}: media stored from now on can be "
              "deleted with --since-mark")
        return
    missing = [str(p) for p in args.files if not p.is_file()]
    if missing:
        raise SystemExit(f"no such file: {', '.join(missing)}")
    names: set[str] = set()
    if args.names:
        names.update(json.loads(args.names.read_text(encoding="utf-8")))
    if not args.files and not names and not args.all_ingested and not args.since_mark:
        raise SystemExit("nothing to delete: give the image files "
                         "(or --names, --all-ingested, --since-mark)")

    out = cleanup(args.files, names, base_url=args.base_url, container=args.container,
                  all_ingested=args.all_ingested, since_mark=args.since_mark)
    if not out["ingest_read"] and not args.since_mark:
        print("[cleanup] warning: could not read /platform/ingest, so copies made by the "
              "publisher (such as the face-blurred image) were not found. Start the publisher "
              "with PLATFORM_INGEST_READ_ENABLED=true before sending images.", file=sys.stderr)
    print(f"[cleanup] deleted {out['deleted']} files from {args.container} "
          f"({len(out['names'])} media names checked)")


if __name__ == "__main__":
    main()
