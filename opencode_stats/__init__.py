"""Statistics of OpenCode sessions in a directory.

Reads the OpenCode SQLite database read-only and reports, for the sessions
whose directory is PATH (default: current directory):

  * tokens by kind: input, output, reasoning, cache read, cache write
    (input does not include cache reads; compaction requests are counted
    separately)
  * the number of compactions (manual and automatic)
  * time: how long the models were busy, and how long the sessions were
    active without idle gaps

Tokens of messages copied into forks are counted once.

Usage:
  opencode-stats [PATH] [--recursive] [--gap MINUTES] [--json] [--top N]
                 [--db FILE] [--since YYYY-MM-DD]

The functions are importable too: `main(argv)` runs the command line,
`collect(sessions, since_ms, gap_ms)` returns the statistics of sessions
loaded by `load_sessions(db, path, recursive)`.
"""

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
from collections import defaultdict

__version__ = "0.1.0"

DEFAULT_DB = os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
    "opencode",
    "opencode.db",
)

TOKEN_KINDS = ("input", "output", "reasoning", "cache_read", "cache_write")


def default_db():
    return DEFAULT_DB


def open_db(path):
    if not os.path.exists(path):
        sys.exit(f"opencode database not found: {path}")
    return sqlite3.connect("file:" + os.path.abspath(path) + "?mode=ro", uri=True)


def message_tokens(data):
    """Token counts of an assistant or compaction message, by TOKEN_KINDS."""
    tokens = data.get("tokens") or {}
    cache = tokens.get("cache") or {}
    return {
        "input": tokens.get("input") or 0,
        "output": tokens.get("output") or 0,
        "reasoning": tokens.get("reasoning") or 0,
        "cache_read": cache.get("read") or 0,
        "cache_write": cache.get("write") or 0,
    }


def session_start(message):
    return (message[2].get("time") or {}).get("created") or message[1]


def session_end(message):
    time = message[2].get("time") or {}
    for key in ("completed", "streamed"):
        if time.get(key):
            return time[key]
    return session_start(message)


def load_sessions(db, path, recursive):
    """Sessions with their messages, from both storage schemas.

    A session is a dict; a message is a tuple (id, time_created, data, type).
    """
    sessions = {}

    def keep(directory):
        if recursive:
            return directory == path or directory.startswith(path + os.sep)
        return directory == path

    rows = db.execute(
        "select id, parent_id, fork_session_id, directory, title from session_v2"
    ).fetchall()
    for sid, parent_id, fork_of, directory, title in rows:
        if not keep(os.path.realpath(directory)):
            continue
        sessions[sid] = {"id": sid, "parent_id": parent_id, "fork": fork_of, "title": title, "messages": []}
    legacy_rows = db.execute("select id, parent_id, directory, title from session").fetchall()
    for sid, parent_id, directory, title in legacy_rows:
        if not keep(os.path.realpath(directory)):
            continue
        sessions[sid] = {"id": sid, "parent_id": parent_id, "fork": None, "title": title, "messages": []}
    for message in load_messages(db, "session_message", "session_id") + load_messages(db, "message", "session_id"):
        session = sessions.get(message[3])
        if session is not None:
            session["messages"].append(message[:3] + (message[4],))
    return sessions


def load_messages(db, table, column):
    """Messages as (id, time_created, data, session_id, kind)."""
    out = []
    has_type_column = any(r[1] == "type" for r in db.execute(f"pragma table_info({table})"))
    for row in db.execute(
        f"select id, time_created, data, {column}{', type' if has_type_column else ''} from {table}"
    ):
        data = json.loads(row[2])
        kind = row[4] if has_type_column else data.get("role")
        out.append((row[0], row[1], data, row[3], kind))
    return out


def unique_billed(messages, seen):
    """Assistant and compaction messages without the copies made by forks.

    `seen` is shared by every session of the selection, because a copy and
    its original lie in different sessions (the fork and its parent).
    """
    out = []
    for message in messages:
        data = message[2]
        kind = message[3]
        if kind not in ("assistant", "compaction"):
            out.append(message)
            continue
        model = data.get("model") or {}
        key = (
            kind,
            session_start(message),
            json.dumps(data.get("tokens"), sort_keys=True),
            model.get("providerID"),
            model.get("id"),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(message)
    return out


def union_length(intervals):
    """Length of the union of [start, end] intervals, in milliseconds."""
    total = 0
    current = None
    for start, end in sorted(intervals):
        if current is None or start > current[1]:
            if current is not None:
                total += current[1] - current[0]
            current = [start, end]
        else:
            current[1] = max(current[1], end)
    if current is not None:
        total += current[1] - current[0]
    return total


def merge_close(intervals, gap):
    """Intervals whose distance is at most gap are joined into one."""
    out = []
    for start, end in sorted(intervals):
        if out and start - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return out


def model_name(data):
    model = data.get("model") or {}
    if not model and data.get("providerID"):
        model = {"providerID": data["providerID"], "id": data["modelID"]}
    return "/".join(str(v) for v in (model.get("providerID"), model.get("id")) if v)


def collect(sessions, since_ms, gap_ms):
    stats = {
        "sessions": 0,
        "forks": 0,
        "compactions": 0,
        "compactions_by_reason": defaultdict(int),
        "models": defaultdict(lambda: {"tokens": defaultdict(int), "messages": 0, "cost": 0.0}),
        "tokens": defaultdict(int),
        "by_kind": {
            "assistant": defaultdict(int),
            "compaction": defaultdict(int),
        },
        "cost": 0.0,
        "model_intervals": [],
        "activity_intervals": [],
        "per_session": [],
        "days": defaultdict(lambda: defaultdict(int)),
    }
    # The original is kept and its copy dropped, so a parent is looked
    # through before the forks made from it.
    order = sorted(
        sessions.values(),
        key=lambda s: min((session_start(m) for m in s["messages"]), default=0),
    )
    seen = set()
    for session in order:
        messages = [m for m in session["messages"] if session_start(m) >= since_ms]
        if not messages:
            continue
        if session["fork"]:
            stats["forks"] += 1
        messages = unique_billed(messages, seen)
        stats["sessions"] += 1
        entry = {
            "id": session["id"],
            "title": session["title"],
            "tokens": defaultdict(int),
            "compactions": 0,
            "model_time_ms": 0,
            "active_ms": 0,
        }
        model_intervals = []
        activity_intervals = []
        for message in messages:
            data, kind = message[2], message[3]
            start, end = session_start(message), session_end(message)
            if kind in ("assistant", "compaction"):
                activity_intervals.append([start, end])
            else:
                activity_intervals.append([start, start])
            if kind not in ("assistant", "compaction"):
                continue
            tokens = message_tokens(data)
            name = model_name(data)
            model = stats["models"][name]
            model["messages"] += 1
            if kind == "assistant":
                model_intervals.append([start, end])
                model["cost"] += data.get("cost") or 0
                stats["cost"] += data.get("cost") or 0
            else:
                stats["compactions"] += 1
                stats["compactions_by_reason"][data.get("reason") or "unknown"] += 1
                entry["compactions"] += 1
            for token_kind, value in tokens.items():
                model["tokens"][token_kind] += value
                stats["tokens"][token_kind] += value
                stats["by_kind"][kind][token_kind] += value
                entry["tokens"][token_kind] += value
                if token_kind != "cache_read":
                    stats["days"][day_of(start)]["billed"] += value
        if model_intervals:
            stats["model_intervals"] += model_intervals
            entry["model_time_ms"] = union_length(model_intervals)
        activity_intervals = merge_close(activity_intervals, gap_ms)
        stats["activity_intervals"] += activity_intervals
        entry["active_ms"] = sum(end - start for start, end in activity_intervals)
        stats["per_session"].append(entry)
    return stats


def day_of(ms):
    return dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")


def format_duration(ms):
    seconds = ms // 1000
    hours, rem = divmod(seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours}h {minutes:02d}m {seconds:02d}s"


def format_count(n):
    return f"{n:,}".replace(",", " ")


def render(stats, args, path):
    by_reason = ", ".join(
        f"{reason}: {format_count(count)}"
        for reason, count in sorted(stats["compactions_by_reason"].items())
    )
    lines = []
    add = lines.append
    add(f"OpenCode sessions in {path}")
    add(f"sessions: {format_count(stats['sessions'])}")
    if stats["forks"]:
        add(f"  of them forks: {format_count(stats['forks'])}")
    add("")
    add("Tokens")
    for kind in TOKEN_KINDS:
        add(f"  {kind:<13} {format_count(stats['tokens'][kind]):>16}")
    add(
        "  "
        + "assistant: "
        + ", ".join(f"{k} {format_count(v)}" for k, v in stats["by_kind"]["assistant"].items())
    )
    add(
        "  "
        + "compaction: "
        + ", ".join(f"{k} {format_count(v)}" for k, v in stats["by_kind"]["compaction"].items())
    )
    add("")
    add(f"Compactions: {format_count(stats['compactions'])}" + (f" ({by_reason})" if by_reason else ""))
    add("")
    add(f"Model busy time (no overlap): {format_duration(union_length(stats['model_intervals']))}")
    add(
        "Active time (gaps under "
        + f"{args.gap:g} min joined): {format_duration(union_length(stats['activity_intervals']))}"
    )
    if stats["cost"]:
        add(f"Cost: {stats['cost']:.2f}")
    add("")
    add("Models")
    for name, model in sorted(stats["models"].items(), key=lambda kv: -kv[1]["messages"]):
        tokens = ", ".join(f"{k} {format_count(v)}" for k, v in sorted(model["tokens"].items()))
        add(f"  {name or 'unknown'}: {format_count(model['messages'])} requests, {tokens}")
    if stats["days"]:
        add("")
        add("Tokens per day (input + output + reasoning + cache write)")
        for day in sorted(stats["days"]):
            add(f"  {day} {format_count(stats['days'][day]['billed']):>16}")
    if args.top and stats["per_session"]:
        add("")
        add(f"Top {args.top} sessions by tokens without cache reads")
        for entry in sorted(
            stats["per_session"], key=lambda e: -(e["tokens"]["input"] + e["tokens"]["output"])
        )[: args.top]:
            billed = entry["tokens"]["input"] + entry["tokens"]["output"]
            add(
                f"  {format_count(billed):>14}  {entry['compactions']:>3} compactions,"
                f" model {format_duration(entry['model_time_ms'])}, active {format_duration(entry['active_ms'])}"
                f"  {(entry['title'] or entry['id'])[:60]!r}"
            )
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="opencode-stats", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--version", action="version", version=f"opencode-stats {__version__}")
    parser.add_argument("path", nargs="?", default=os.getcwd(), help="directory of the sessions (default: cwd)")
    parser.add_argument("--recursive", action="store_true", help="include sessions in subdirectories")
    parser.add_argument("--gap", type=float, default=5.0, metavar="MINUTES", help="idle gap that does not break active time (default: 5)")
    parser.add_argument("--since", metavar="YYYY-MM-DD", help="only messages from this date")
    parser.add_argument("--top", type=int, default=10, metavar="N", help="sessions to list (0 to hide)")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    parser.add_argument("--db", default=None, help=f"path to opencode.db (default: {default_db()})")
    args = parser.parse_args(argv)
    args.db = args.db or default_db()

    since_ms = 0
    if args.since:
        try:
            since_ms = int(dt.datetime.strptime(args.since, "%Y-%m-%d").timestamp() * 1000)
        except ValueError:
            sys.exit(f"bad --since, expected YYYY-MM-DD: {args.since}")

    path = os.path.realpath(args.path)
    if not os.path.isdir(path):
        sys.exit(f"not a directory: {args.path}")
    db = open_db(args.db)
    sessions = load_sessions(db, path, args.recursive)
    stats = collect(sessions, since_ms, int(args.gap * 60_000))

    if args.json:
        report = {
            "path": path,
            "sessions": stats["sessions"],
            "tokens": dict(stats["tokens"]),
            "compactions": stats["compactions"],
            "compactions_by_reason": dict(stats["compactions_by_reason"]),
            "model_time_ms": union_length(stats["model_intervals"]),
            "active_time_ms": union_length(stats["activity_intervals"]),
            "cost": stats["cost"],
            "models": {name: dict(m["tokens"]) for name, m in stats["models"].items()},
        }
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(render(stats, args, path))


if __name__ == "__main__":
    main()
