#!/usr/bin/env python3
"""
Progress log for long enrichment runs.

An 8-hour run needs to be watchable from another terminal, so every line is
timestamped, carries running totals, and is flushed immediately - `tail -f`
shows progress live rather than in 4KB bursts.

    from run_log import RunLog
    rl = RunLog("out/run_employees.log", total=150)
    rl.start("150 companies x 10 engineers")
    rl.company(1, "Stripe", found=10, scraped=10, rows=10, emails={"verified": 2})
    rl.finish(rows=1500)
"""

from __future__ import annotations

import os
import time
from collections import Counter


class RunLog:
    def __init__(self, path: str, total: int = 0, echo: bool = True):
        self.path = path
        self.total = total
        self.echo = echo
        self.started = time.time()
        self.done = 0
        self.rows = 0
        self.people = 0
        self.tallies: Counter = Counter()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        # Truncate on start so a rerun's log isn't confused with the last one.
        open(self.path, "w").close()

    # ------------------------------------------------------------------ #

    def _write(self, line: str) -> None:
        stamped = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {line}"
        # Reopen per line and flush: a crashed or killed run still leaves a
        # complete log, and `tail -f` sees each line as it happens.
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(stamped + "\n")
            f.flush()
        if self.echo:
            print(stamped, flush=True)

    def _elapsed(self) -> str:
        s = int(time.time() - self.started)
        return f"{s // 3600}h{(s % 3600) // 60:02d}m" if s >= 3600 else f"{s // 60}m{s % 60:02d}s"

    def _eta(self) -> str:
        if not self.done or not self.total:
            return "?"
        per = (time.time() - self.started) / self.done
        left = int(per * (self.total - self.done))
        return f"{left // 3600}h{(left % 3600) // 60:02d}m" if left >= 3600 else f"{left // 60}m"

    # ------------------------------------------------------------------ #

    def start(self, what: str) -> None:
        self._write("=" * 78)
        self._write(f"START  {what}")
        self._write("=" * 78)

    def note(self, msg: str) -> None:
        self._write(f"       {msg}")

    def company(self, index: int, name: str, *, found: int = 0, scraped: int = 0,
                rows: int = 0, emails: dict | None = None, skipped: int = 0,
                note: str = "") -> None:
        """One line per company, with running totals so progress is obvious."""
        self.done = index
        self.rows += rows
        self.people += scraped
        if emails:
            self.tallies.update(emails)

        tiers = " ".join(f"{k}={v}" for k, v in sorted((emails or {}).items()) if v)
        bits = [
            f"[{index:>3}/{self.total}]",
            f"{name[:26]:28}",
            f"found={found:<3}",
            f"scraped={scraped:<3}",
        ]
        if skipped:
            bits.append(f"skipped={skipped:<3}")
        if tiers:
            bits.append(tiers)
        bits.append(f"| rows={self.rows:<5}")
        bits.append(f"elapsed={self._elapsed()} eta={self._eta()}")
        if note:
            bits.append(f"| {note}")
        self._write(" ".join(bits))

    def row(self, company: str, rank: int, name: str, email: str = "",
            confidence: str = "", role: str = "", cached: bool = False) -> None:
        """
        One line per person, written the moment the row is built.

        Deliberately file-only in practice: at 10 people x 150 companies this
        is 1,500 lines, which is exactly what `tail -f` is good at and exactly
        what a chat stream is not.
        """
        mark = "cache" if cached else "  new"
        self._write(f"   {mark}  {company[:18]:20} #{rank:<2} {name[:24]:26} "
                    f"{(email or '-')[:36]:38} {confidence or '-':10} {role or '-'}")

    def checkpoint(self, path: str) -> None:
        self._write(f"       [checkpoint] {self.rows} rows written -> {path}")

    def error(self, name: str, msg: str) -> None:
        self._write(f"  !!   {name}: {msg[:150]}")

    def finish(self, rows: int, stopped: str | None = None) -> None:
        self._write("=" * 78)
        self._write(f"DONE   {self.done}/{self.total} companies | {rows} rows | "
                    f"{self.people} profiles | {self._elapsed()}")
        if self.tallies:
            self._write(f"       emails: " +
                        " ".join(f"{k}={v}" for k, v in sorted(self.tallies.items())))
        if stopped:
            self._write(f"STOPPED EARLY: {stopped}")
            self._write("       progress is cached -- rerun to resume")
        self._write("=" * 78)
