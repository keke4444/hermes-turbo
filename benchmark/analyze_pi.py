#!/usr/bin/env python3
"""Summarize a Pi (pi-coding-agent) JSONL session log.

Reports assistant API calls, sum of model durations, output tokens, tool
executions and their wall time, optionally restricted to a time window.

Example:
  python benchmark/analyze_pi.py --jsonl path/to/session.jsonl
  python benchmark/analyze_pi.py --jsonl path.jsonl --from 11:02:22 --to 11:06:22
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import sys
from collections import Counter


def parse_ts(ts: str) -> dt.datetime:
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jsonl", required=True)
    ap.add_argument("--from", dest="t_from", help="HH:MM:SS UTC lower bound")
    ap.add_argument("--to", dest="t_to", help="HH:MM:SS UTC upper bound")
    args = ap.parse_args()

    rows = [json.loads(line) for line in open(args.jsonl, encoding="utf-8", errors="replace") if line.strip()]
    msgs = [r for r in rows if r.get("type") == "message"]
    model = None
    for r in rows:
        if r.get("type") == "model_change":
            model = f"{r.get('provider')}/{r.get('modelId')} (thinking={r.get('thinkingLevel')})"
            break
    print(f"rows={len(rows)} messages={len(msgs)} model={model}")

    def in_window(ts: str) -> bool:
        if not ts:
            return False
        t = ts[11:19]
        if args.t_from and t < args.t_from:
            return False
        if args.t_to and t > args.t_to:
            return False
        return True

    calls = []
    tool_calls = 0
    tool_time = 0.0
    tool_names = Counter()
    for i, r in enumerate(msgs):
        m = r["message"]
        ts = r.get("timestamp", "")
        if m.get("role") == "assistant" and in_window(ts):
            u = m.get("usage") or {}
            calls.append({
                "ts": ts, "dur": (m.get("durationMs") or 0) / 1000.0,
                "in": u.get("input", 0), "out": u.get("output", 0),
                "cache": u.get("cacheRead", 0), "stop": m.get("stopReason"),
            })
            for c in m.get("content", []):
                if isinstance(c, dict) and c.get("type") == "toolCall":
                    tool_calls += 1
                    tool_names[c.get("name", "?")] += 1
                    if i + 1 < len(msgs) and msgs[i + 1]["message"].get("role") == "toolResult":
                        try:
                            tool_time += (parse_ts(msgs[i + 1]["timestamp"]) - parse_ts(ts)).total_seconds()
                        except Exception:
                            pass
    if not calls:
        print("no assistant calls in window")
        return 0
    durs = [c["dur"] for c in calls]
    print(f"assistant calls={len(calls)} sum_duration={sum(durs):.1f}s avg={statistics.mean(durs):.2f}s "
          f"median={statistics.median(durs):.2f}s max={max(durs):.1f}s")
    print(f"output_tokens={sum(c['out'] for c in calls)} input_tokens={sum(c['in'] for c in calls)} "
          f"cache_read={sum(c['cache'] for c in calls)}")
    print(f"tool_calls={tool_calls} names={dict(tool_names)} tool_time={tool_time:.2f}s")
    print(f"first={calls[0]['ts']} last={calls[-1]['ts']} "
          f"wall={(parse_ts(calls[-1]['ts']) - parse_ts(calls[0]['ts'])).total_seconds():.1f}s "
          f"(+last model call {calls[-1]['dur']:.1f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
