#!/usr/bin/env python3
"""Summarize a Hermes Agent session from state.db + agent.log.

Read-only. Reports wall time, main API calls / latency / output tokens, tool
calls and durations by tool, and auxiliary/background LLM usage per task.

Example:
  python benchmark/analyze_hermes.py --session local-d67be41104dc
  python benchmark/analyze_hermes.py --latest
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path


def default_hermes_home() -> Path:
    if os.environ.get("HERMES_HOME"):
        return Path(os.environ["HERMES_HOME"])
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "hermes"
    return Path.home() / ".hermes"


def connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", default=str(default_hermes_home()))
    ap.add_argument("--session", help="session id or prefix")
    ap.add_argument("--latest", action="store_true", help="use the most recently active session")
    args = ap.parse_args()

    home = Path(args.home)
    db = home / "state.db"
    log = home / "logs" / "agent.log"
    con = connect_ro(db)
    if args.latest or not args.session:
        row = con.execute(
            "select id from sessions order by last_activity_at desc limit 1"
        ).fetchone()
        if not row:
            print("no sessions found", file=sys.stderr)
            return 1
        sid = row[0]
    else:
        row = con.execute(
            "select id from sessions where id like ? order by last_activity_at desc limit 1",
            (args.session + "%",),
        ).fetchone()
        if not row:
            print(f"session not found: {args.session}", file=sys.stderr)
            return 1
        sid = row[0]

    print(f"session: {sid}")
    srow = con.execute(
        "select title, model, message_count, tool_call_count, api_call_count, input_tokens, output_tokens, "
        "datetime(started_at,'unixepoch','localtime'), datetime(last_activity_at,'unixepoch','localtime') "
        "from sessions where id=?",
        (sid,),
    ).fetchone()
    if srow:
        print(f"title: {srow[0]!r}  model: {srow[1]}  messages: {srow[2]}  tool_calls: {srow[3]}  "
              f"api_calls: {srow[4]}  tokens: in={srow[5]} out={srow[6]}  window: {srow[7]} -> {srow[8]}")

    print("\n-- usage by task (session_model_usage) --")
    for r in con.execute(
        "select coalesce(nullif(task,''),'main'), api_call_count, input_tokens, output_tokens, "
        "cache_read_tokens, datetime(first_seen,'unixepoch','localtime'), datetime(last_seen,'unixepoch','localtime') "
        "from session_model_usage where session_id=? order by first_seen",
        (sid,),
    ):
        print(f"  {r[0]:<20} calls={r[1]:<4} in={r[2]:<8} out={r[3]:<7} cache_read={r[4]:<9} {r[5]} -> {r[6]}")

    if log.is_file():
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        api = []
        tools = defaultdict(list)
        retries = 0
        for line in lines:
            if sid not in line and sid[:20] not in line:
                continue
            m = re.search(
                r"API call #(\d+): model=\S+ provider=\S+ in=(\d+) out=(\d+) total=(\d+) latency=([\d.]+)s"
                r"(?: cache=(\d+)/(\d+)[^ ]*)?.*?hdr=([\d.]+)s ttfb=([\d.]+)s ttft=([\d.]+)s first=(\w+)",
                line,
            )
            if m:
                api.append({
                    "n": int(m.group(1)), "in": int(m.group(2)), "out": int(m.group(3)),
                    "lat": float(m.group(5)), "hdr": float(m.group(8)), "first": m.group(11),
                })
            mt = re.search(r"tool (\S+) completed \(([\d.]+)s", line)
            if mt:
                tools[mt.group(1)].append(float(mt.group(2)))
            if "Retrying API call" in line:
                retries += 1
        if api:
            print("\n-- main API calls from agent.log --")
            print(f"  calls={len(api)} sum_latency={sum(a['lat'] for a in api):.1f}s "
                  f"avg={statistics.mean(a['lat'] for a in api):.2f}s "
                  f"median={statistics.median(a['lat'] for a in api):.2f}s "
                  f"max={max(a['lat'] for a in api):.2f}s retries={retries}")
            print(f"  hdr avg={statistics.mean(a['hdr'] for a in api):.2f}s  "
                  f"in first={api[0]['in']} last={api[-1]['in']} max={max(a['in'] for a in api)}")
            print(f"  out total={sum(a['out'] for a in api)}  "
                  f"first-token kinds={dict((k, sum(1 for a in api if a['first']==k)) for k in {a['first'] for a in api})}")
        if tools:
            print("\n-- tool execution (agent.log) --")
            total = 0.0
            for name, vals in sorted(tools.items(), key=lambda kv: -sum(kv[1])):
                total += sum(vals)
                print(f"  {name:<14} n={len(vals):<3} sum={sum(vals):.1f}s avg={statistics.mean(vals):.2f}s max={max(vals):.2f}s")
            print(f"  total tool time: {total:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
