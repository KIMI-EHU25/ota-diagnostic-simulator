"""Remove one live-client rule at a time; the TypeScript tests must turn red.

Run from frontend/: ../..?  python3 tests/fixtures/live_mutations.py
The file is restored after every mutation.  Prints one line per rule and a summary.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

FRONT = Path(__file__).resolve().parents[2]
CLIENT = FRONT / "src/source/live/client.ts"
MUTATIONS = [
    ("client.ts", "foreign session ends the connection", "if (e.session_id !== this.sessionId) return 'foreign';", "if (e.session_id === '__never__') return 'foreign';"),
    ("client.ts", "a missing number ends the connection", "if (n !== this.p + this.stage.length + 1) return 'hole';", "if (n < 0) return 'hole';"),
    ("client.ts", "doubles are ignored by position", "    if (n <= this.p || (this.stage.length > 0 && n <= this.stage[this.stage.length - 1].event_id))\n      return null;", "    if (false) return null;"),
    ("client.ts", "a view never goes backwards", "    if (\n      parsed.last_event_id < this.S ||\n      (parsed.last_event_id === this.S && parsed.evaluated_sim_ms < this.T)\n    ) {", "    if (false) {"),
    ("client.ts", "a clock never goes backwards", "if (d.last_event_id !== this.S || d.sim_ms <= this.T) return true;", "if (d.last_event_id !== this.S) return true;"),
    ("client.ts", "a non-live link marks the old view not current", "  disconnect(): void {\n    this.stale = true;\n  }", "  disconnect(): void {\n    this.stale = false;\n  }"),
    ("client.ts", "staging holds at most 256", "    this.stage.push(event);\n    if (this.stage.length < LIMITS.stage) return null;", "    this.stage.push(event);\n    if (this.stage.length < 100000) return null;"),
    ("client.ts", "the chart ring holds 1,200 points", "      if (this.chart.length > LIMITS.points)\n        this.chart.splice(0, this.chart.length - LIMITS.points);", "      void 0;"),
    ("client.ts", "the log ring holds 500 lines", "    if (this.log.length > LIMITS.log) this.log.splice(0, this.log.length - LIMITS.log);", "    void 0;"),
    ("client.ts", "an invalid answer is never stored", "    const event = parseEvent(raw);\n    if (event === null) return 'invalid';", "    const event = parseEvent(raw);\n    if (event === null) return null;"),
    ("client.ts", "a hole is loaded behind the rings", "      this.p = this.S - LIMITS.points;", "      this.p = this.S;"),
    ("types.ts", "OPERATOR_PAUSED is a public state", "'OPERATOR_PAUSED', ", ""),
    ("validate.ts", "a null clock speed and age are valid", "(value.achieved_speed !== null && !num(value.achieved_speed)) ||", "!num(value.achieved_speed) ||"),
    ("validate.ts", "only public event kinds are accepted", "    !(EVENT_TYPES as readonly string[]).includes(value.event_type) ||\n", ""),
    ("sse.ts", "a stopped SSE reader closes the connection", "    await reader.cancel();\n", ""),
]
binary = str(FRONT / "node_modules/.bin/vitest")
failed = 0
for filename, name, old, new in MUTATIONS:
    target = FRONT / "src/source/live" / filename
    original = target.read_text(encoding="utf-8")
    if original.count(old) != 1:
        raise SystemExit(f"mutation anchor not unique for {name}: {original.count(old)}")
    try:
        target.write_text(original.replace(old, new, 1), encoding="utf-8")
        done = subprocess.run([binary, "run", "tests/live-client.test.ts", "tests/live-contract.test.ts", "tests/live-sse.test.ts", "--reporter=dot"], cwd=FRONT, capture_output=True, text=True)
        red = done.returncode != 0
        failed += int(red)
        print(("RED  " if red else "GREEN") + "  " + name)
    finally:
        target.write_text(original, encoding="utf-8")
print(f"{failed}/{len(MUTATIONS)} rule removals turned a test red")
sys.exit(0 if failed == len(MUTATIONS) else 1)
