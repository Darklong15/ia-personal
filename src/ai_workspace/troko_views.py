"""Local state and workspace summaries for the chat canvas views."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
import json
import math
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from threading import Lock
from time import time
from unicodedata import category
from uuid import uuid4

from .context_summaries import ContextSummaryError, REDACTED, sanitize_text

VIEWS = ("face", "pomodoro", "today", "habits", "reminders")
MAX_TITLE = 120
MAX_HABITS = 20
MAX_REMINDERS = 30
HISTORY_DAYS = 366
_MAX_STATE_BYTES = 256 * 1024
_TASK = re.compile(r"^[ \t]*- \[([ xX])\][ \t]+(.+)$")
_FENCE = re.compile(r"^[ \t]*(\x60{3,}|~{3,})(.*)$")
_PATH = re.compile(
    r"""(?i)(?:file://|[a-z]:[/\\]|\\\\|(?<![\w/<])(?:~/|/+)(?=\S))"""
)
_PRIVATE_KEY_MARKER = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_ID = re.compile(r"[0-9a-f]{32}")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _title(value: object) -> str:
    if (
        type(value) is not str or not 1 <= len(value) <= MAX_TITLE
        or any(category(char).startswith("C") for char in value)
    ):
        raise ValueError("invalid title")
    title = sanitize_text(value.strip())
    if not title:
        raise ValueError("empty title")
    if _PRIVATE_KEY_MARKER.search(title) or _PATH.search(title):
        return REDACTED
    return title if len(title) <= MAX_TITLE else REDACTED


def summarize_today(tasks: str | None, *, selected: bool) -> dict:
    """Count Markdown checkboxes and prioritize open tasks in the four-item preview."""
    counts = {"open": 0, "completed": 0}
    previews = {"open": [], "completed": []}
    fence = ""
    for line in (tasks or "").splitlines():
        marker = _FENCE.fullmatch(line)
        if fence:
            if (
                marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                and not marker[2].strip()
            ):
                fence = ""
            continue
        if marker:
            fence = marker[1]
            continue
        match = _TASK.fullmatch(line)
        if not match or not match[2].strip():
            continue
        completed = match[1] != " "
        key = "completed" if completed else "open"
        counts[key] += 1
        if len(previews[key]) < 4:
            try:
                title = _title(match[2].strip())
            except ValueError:
                title = REDACTED
            previews[key].append({"title": title, "completed": completed})
    return {
        "workspace_selected": selected,
        **counts,
        "items": (previews["open"] + previews["completed"])[:4],
    }


def _integer(value: object, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("invalid number")
    return value


def _id(value: object) -> str:
    if type(value) is not str or not _ID.fullmatch(value):
        raise ValueError("invalid item ID")
    return value


def _reminder_time(value: object) -> str | None:
    if value is not None and (type(value) is not str or not _TIME.fullmatch(value)):
        raise ValueError("invalid reminder time")
    return value


def _timer(work: int = 25, rest: int = 5, completed: int = 0) -> dict:
    return {
        "work_minutes": work, "break_minutes": rest, "state": "idle", "phase": "work",
        "remaining_seconds": work * 60, "completed_sessions": completed, "deadline": None,
    }


def _validate_timer(timer: dict) -> None:
    if type(timer) is not dict or timer.keys() != _timer().keys():
        raise ValueError("invalid timer")
    _integer(timer["work_minutes"], 1, 90)
    _integer(timer["break_minutes"], 1, 30)
    _integer(timer["completed_sessions"], 0, 2**53 - 1)
    if timer["state"] not in ("idle", "running", "paused", "break"):
        raise ValueError("invalid timer state")
    if timer["phase"] not in ("work", "break"):
        raise ValueError("invalid timer phase")
    duration = timer[timer["phase"] + "_minutes"] * 60
    _integer(timer["remaining_seconds"], 1, duration)
    deadline = timer["deadline"]
    if timer["state"] in ("running", "break"):
        if type(deadline) not in (int, float) or not 0 < deadline <= 253402300799:
            raise ValueError("invalid timer deadline")
    elif deadline is not None:
        raise ValueError("invalid timer deadline")
    if (timer["state"] == "break" and timer["phase"] != "break") or (
        timer["state"] in ("running", "idle") and timer["phase"] != "work"
    ):
        raise ValueError("invalid timer phase")


def _advance(timer: dict, now: float) -> bool:
    """Commit phase transitions, deriving the live countdown from the deadline."""
    deadline = timer["deadline"]
    if deadline is None or now < deadline:
        return False
    if timer["state"] == "running":
        length = timer["break_minutes"] * 60
        timer.update(
            state="break", phase="break", deadline=deadline + length,
            remaining_seconds=length,
            completed_sessions=min(timer["completed_sessions"] + 1, 2**53 - 1),
        )
        if now < timer["deadline"]:
            return True
    timer.update(_timer(timer["work_minutes"], timer["break_minutes"], timer["completed_sessions"]))
    return True


def _remaining(timer: dict, now: float) -> int:
    if timer["deadline"] is None:
        return timer["remaining_seconds"]
    return min(timer["remaining_seconds"], math.ceil(timer["deadline"] - now))


def _pomodoro(timer: dict, data: dict, now: float) -> None:
    action = data.get("action")
    if action == "configure" and data.keys() == {"action", "work_minutes", "break_minutes"}:
        work = _integer(data["work_minutes"], 1, 90)
        rest = _integer(data["break_minutes"], 1, 30)
        timer.update(_timer(work, rest, timer["completed_sessions"]))
        return
    if data.keys() != {"action"} or action not in ("start", "pause", "reset"):
        raise ValueError("invalid timer action")
    if action == "reset":
        timer.update(_timer(timer["work_minutes"], timer["break_minutes"], timer["completed_sessions"]))
    elif action == "pause" and timer["deadline"] is not None:
        timer.update(state="paused", remaining_seconds=_remaining(timer, now), deadline=None)
    elif action == "start" and timer["deadline"] is None:
        state = "break" if timer["phase"] == "break" else "running"
        timer.update(state=state, deadline=now + timer["remaining_seconds"])


def _change_items(items: list, data: dict, today: date, *, habits: bool) -> None:
    action = data.get("action")
    if action == "add" and (
        data.keys() == {"action", "title"}
        or (not habits and data.keys() == {"action", "title", "time"})
    ):
        if len(items) >= (MAX_HABITS if habits else MAX_REMINDERS):
            raise ValueError("item limit reached")
        item = {"id": uuid4().hex, "title": _title(data["title"])}
        if habits:
            item["dates"] = []
        else:
            item.update(time=_reminder_time(data.get("time")), completed=False)
        items.append(item)
        return
    if action not in ("toggle", "delete") or data.keys() != {"action", "id"}:
        raise ValueError("invalid item action")
    key = _id(data["id"])
    item = next((entry for entry in items if entry["id"] == key), None)
    if item is None:
        raise ValueError("item not found")
    if action == "delete":
        items.remove(item)
    elif habits:
        dates = set(item["dates"])
        stamp = today.isoformat()
        dates.symmetric_difference_update({stamp})
        item["dates"] = sorted(dates)[-HISTORY_DAYS:]
    else:
        item["completed"] = not item["completed"]


def _habit_snapshot(item: dict, today: date) -> dict:
    dates = set(item["dates"])
    completed = today.isoformat() in dates
    streak = 0
    day = today.toordinal() - (not completed)
    while day > 0 and date.fromordinal(day).isoformat() in dates:
        streak += 1
        day -= 1
    return {"id": item["id"], "title": item["title"], "completed": completed, "streak": streak}


def _validate_items(items: list, *, habits: bool) -> None:
    fields = {"id", "title"} | ({"dates"} if habits else {"time", "completed"})
    if type(items) is not list or len(items) > (MAX_HABITS if habits else MAX_REMINDERS):
        raise ValueError("invalid items")
    ids = set()
    for item in items:
        if type(item) is not dict or item.keys() != fields:
            raise ValueError("invalid item")
        key = _id(item["id"])
        if key in ids:
            raise ValueError("duplicate item")
        ids.add(key)
        try:
            item["title"] = _title(item["title"])
        except ContextSummaryError:
            item["title"] = REDACTED
        if habits:
            dates = item["dates"]
            if type(dates) is not list or len(dates) > HISTORY_DAYS:
                raise ValueError("invalid habit dates")
            for day in dates:
                if type(day) is not str or len(day) != 10 or date.fromisoformat(day).isoformat() != day:
                    raise ValueError("invalid habit date")
        elif type(item["completed"]) is not bool:
            raise ValueError("invalid reminder status")
        else:
            _reminder_time(item["time"])


class TrokoStore:
    """Serialize snapshots and mutations for a single local chat server."""

    def __init__(
        self, memory_root: str | Path = ".ai-workspace", *, clock: Callable[[], float] = time,
    ) -> None:
        self.path = Path(memory_root) / "troko_state.json"
        self.clock = clock
        self._lock = Lock()

    def _load(self) -> dict:
        try:
            status = self.path.lstat()
        except FileNotFoundError:
            return {"version": 1, "view": "face", "pomodoro": _timer(), "habits": [], "reminders": []}
        if (
            not stat.S_ISREG(status.st_mode)
            or getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise OSError("invalid Troko state file")
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(_MAX_STATE_BYTES + 1)
            if len(raw) > _MAX_STATE_BYTES:
                raise ValueError("Troko state too large")
            state = json.loads(raw.decode("utf-8"))
            if (
                type(state) is not dict
                or state.keys() != {"version", "view", "pomodoro", "habits", "reminders"}
                or type(state["version"]) is not int or state["version"] != 1
                or state["view"] not in VIEWS
            ):
                raise ValueError("invalid Troko state")
            _validate_timer(state["pomodoro"])
            _validate_items(state["habits"], habits=True)
            _validate_items(state["reminders"], habits=False)
        except (ValueError, RecursionError):
            raise OSError("invalid Troko state file") from None
        return state

    def _save(self, state: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", dir=self.path.parent,
                prefix=".troko-", suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(state, stream, ensure_ascii=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def update(self, section: str | None = None, data: dict | None = None, *, chat_action: bool = False) -> dict:
        """Get a snapshot or apply a validated mutation and return the new snapshot."""
        if section is not None and type(data) is not dict:
            raise ValueError("invalid Troko request")
        with self._lock:
            state = self._load()
            now = self.clock()
            today = date.fromtimestamp(now)
            timer = state["pomodoro"]
            advanced = _advance(timer, now)
            if section == "view" and data.keys() == {"view"} and data["view"] in VIEWS:
                state["view"] = data["view"]
            elif section == "pomodoro":
                if chat_action and data.keys() == {"action", "minutes"} and data["action"] == "start":
                    work = _integer(data["minutes"], 1, 90)
                    if timer["work_minutes"] != work or timer["phase"] != "work":
                        _pomodoro(timer, {"action": "configure", "work_minutes": work,
                                         "break_minutes": timer["break_minutes"]}, now)
                    data = {"action": "start"}
                _pomodoro(timer, data, now)
            elif section in ("habits", "reminders"):
                if chat_action and section == "habits" and data.keys() == {"action", "title"} and data["action"] == "toggle_name":
                    query = _title(data["title"]).casefold()
                    exact = [item for item in state[section] if item["title"].casefold() == query]
                    matches = exact or [item for item in state[section] if query in item["title"].casefold()]
                    if len(matches) != 1:
                        raise ValueError("habit not found or ambiguous")
                    data = {"action": "toggle", "id": matches[0]["id"]}
                _change_items(state[section], data, today, habits=section == "habits")
            elif section is not None:
                raise ValueError("invalid Troko view or section")
            if chat_action and section in ("pomodoro", "habits", "reminders"):
                state["view"] = section
            if advanced or section is not None:
                self._save(state)
            return {
                "view": state["view"],
                "date": today.isoformat(),
                "pomodoro": {
                    key: value for key, value in timer.items() if key != "deadline"
                } | {"remaining_seconds": _remaining(timer, now)},
                "habits": [_habit_snapshot(item, today) for item in state["habits"]],
                "reminders": state["reminders"],
            }
