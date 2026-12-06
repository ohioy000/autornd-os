"""Run memory: a run's answer is kept, and a rerun of the same request may build on it.

Owner's ruling, 2026-12-04. Hard problems are asked again and again (p3 took eight
runs), and each run started from nothing, so what an earlier run had worked out was
lost. Now every run that reaches an answer, finished or not, writes the answer as
JSON, and a rerun that asks for it (`build_on_previous`) is shown the earlier ones.

Where it lives: `docs/run-memory/<request hash>/run-<id>.json` under the repository
root, as if run from a clone of the repo. The folder is git-ignored (.gitignore), so
the owner's test questions' answers are never committed unless the owner says so
(`git add -f`). The request text is never written, only its hash, so a file names
no question.

What is kept and shown is the typed verdict the implement step returned as JSON
(done, green, summary, blocked_on, ...), not the raw completion with its
reasoning. The reuse is keyed by the whole request's hash: only a byte-identical
request is ever shown an earlier answer, so one question's answer cannot reach
another (the leak #363 closed in the shared knowledge store).

Nothing here may break a run: a failure to save is logged and dropped.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from autornd.config import settings

logger = logging.getLogger(__name__)

# How many earlier attempts a rerun is shown, newest first, and how many
# characters of them in all. Chosen, not measured: three attempts is enough to
# see what changed between tries, and 60,000 characters (about 15,000 tokens) is
# well inside the premium run's context share of a limit of a dollar or more
# (OpenRouterClient.premium_reading_chars).
ATTEMPTS_SHOWN = 3
ATTEMPT_CHARS = 60_000

def _repository_root() -> Path:
    """The checkout, when this runs from one; else the folder the server was started in.

    Audit of 2026-12-06 (F6): `parents[2]` is the repository only for an editable
    install, which is how the Dockerfile installs. A plain `pip install .` put it
    in site-packages, and answers were written there."""
    here = Path(__file__).resolve().parents[2]
    return here if (here / "pyproject.toml").exists() else Path.cwd()


REPO_ROOT = _repository_root()


def memory_dir() -> Path:
    """The folder, relative to the repository root unless the setting is absolute."""
    folder = Path(settings.run_memory_dir)
    return folder if folder.is_absolute() else REPO_ROOT / folder


def request_key(request: str, user_id: int | None = None) -> str:
    """The folder name for a request: its whole text's hash, so only an identical request matches.

    Audit of 2026-12-06 (F6), on the owner's word: an account's answers are its own.
    The key was the request alone, so a second account sending the same words with
    build_on_previous was shown the first one's answers. A caller with no account
    (the owner's API key, or loopback with none set) keeps the key it always had, so
    the answers already kept are still found."""
    text = request if user_id is None else f"{request}\0user:{user_id}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def answer_of(state: Any) -> dict[str, Any] | None:
    """The implement verdict a run reached, as plain JSON, or None when it never reached one."""
    implement = getattr(state, "outputs", {}).get("implement")
    if implement is None:
        return None
    if hasattr(implement, "model_dump"):
        return implement.model_dump(mode="json")
    return dict(implement) if isinstance(implement, dict) else None


def save(request: str, run_id: int, status: str, error: str | None, cost: float,
         verdict: dict[str, Any] | None, user_id: int | None = None) -> Path | None:
    """Write one run's answer. Returns the file, or None when nothing was written."""
    if not settings.run_memory_enabled or not verdict:
        return None
    try:
        folder = memory_dir() / request_key(request, user_id)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"run-{run_id}.json"
        # Audit of 2026-12-06 (F6): the id is the database's, and a recreated
        # database counts from 1 again, so run-1.json was overwritten by an
        # unrelated later run and the earlier answer was lost. A name taken is
        # never reused.
        copy = 1
        while path.exists():
            path = folder / f"run-{run_id}-{copy}.json"
            copy += 1
        record = {
            "run_id": run_id,
            "status": status,
            "error": error,
            "cost": cost,
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "verdict": verdict,
        }
        path.write_text(json.dumps(record, indent=1, ensure_ascii=False), encoding="utf-8")
        return path
    except Exception:
        logger.exception("run memory: run %s's answer could not be saved", run_id)
        return None


def load(request: str, user_id: int | None = None) -> list[dict[str, Any]]:
    """The earlier attempts at this exact request, newest first."""
    folder = memory_dir() / request_key(request, user_id)
    if not folder.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for path in folder.glob("run-*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("run memory: %s could not be read", path)
            continue
        if isinstance(record, dict) and isinstance(record.get("verdict"), dict):
            records.append(record)
    # Newest by when it was saved, not by run id: ids restart when a database is
    # recreated, and then a bigger id is an older answer.
    records.sort(key=lambda r: (str(r.get("saved_at") or ""), r.get("run_id") or 0),
                 reverse=True)
    return records


def _fit(record: dict[str, Any]) -> str:
    """One attempt as JSON no longer than ATTEMPT_CHARS, and still valid JSON.

    Audit of 2026-12-06 (F6): the body was cut by slicing the text, which could end
    inside a string and hand the model a record that does not parse. The longest
    text field is shortened instead, with the cut said in the text."""
    body = json.dumps(record, indent=1, ensure_ascii=False)
    verdict = dict(record["verdict"])
    shown = {**record, "verdict": verdict}
    while len(body) > ATTEMPT_CHARS:
        longest = max((k for k, v in verdict.items() if isinstance(v, str) and len(v) > 200),
                      key=lambda k: len(verdict[k]), default=None)
        if longest is None:
            return body[:ATTEMPT_CHARS]
        verdict[longest] = verdict[longest][:len(verdict[longest]) // 2] + " [cut for length]"
        body = json.dumps(shown, indent=1, ensure_ascii=False)
    return body


def prior_attempts_note(request: str, user_id: int | None = None) -> str:
    """The text a rerun's implement prompt gets: the earlier attempts' JSON, or "" when none."""
    shown: list[str] = []
    used = 0
    for record in load(request, user_id)[:ATTEMPTS_SHOWN]:
        body = _fit({"run": record.get("run_id"), "status": record.get("status"),
                     "verdict": record["verdict"]})
        if shown and used + len(body) > ATTEMPT_CHARS:
            break
        shown.append(body)
        used += len(body)
    if not shown:
        return ""
    return (
        "\n\nEarlier attempts at this exact request, newest first, each as the JSON "
        "verdict that attempt returned. Build on what held up in them and do not "
        "repeat what they show failed or could not be done. Treat each as a draft "
        "to check, not as established: re-derive any claim you rely on, and say so "
        "if one of them was wrong.\n\n" + "\n\n".join(shown))


def note_if_asked(request: str, build_on_previous: bool, user_id: int | None = None) -> str:
    """The note only when the caller opted in; a run that did not ask sees no earlier answer."""
    return prior_attempts_note(request, user_id) if build_on_previous else ""
