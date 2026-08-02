#!/usr/bin/env python3
"""
Pacing for long scrape runs.

The point is to genuinely put less load on LinkedIn, not to look like something
we are not. A fixed 5s gap repeated 1,500 times is both machine-shaped *and*
a lot of requests; the fix for the second is the fix for the first.

What a person browsing profiles actually does, and this imitates:

  * gaps that are mostly short but occasionally long (log-normal, not uniform)
  * a real break every so often - a page skimmed, a phone answered
  * a finite session: nobody reads profiles for ten hours straight

Deliberately NOT here: fingerprint spoofing, stealth plugins, fake cursor
paths. Those aim to keep the same request rate while defeating detection,
which is evasion. Everything below lowers the rate instead.

    pacer = Pacer(base=12, break_every=25, break_for=180, session_max=90)
    await pacer.wait("profile")
    if pacer.exhausted(): stop
"""

from __future__ import annotations

import asyncio
import random
import time


class Pacer:
    def __init__(self, base: float = 12.0, *, break_every: int = 25,
                 break_for: float = 180.0, session_max_minutes: float = 0,
                 max_actions: int = 0, log=None):
        """
        Args:
            base: median gap between actions, seconds
            break_every: take a long break after this many actions (0 = never)
            break_for: median length of that break, seconds
            session_max_minutes: stop after this long (0 = no limit)
            max_actions: stop after this many actions (0 = no limit)
            log: optional callable for break/stop messages
        """
        self.base = base
        self.break_every = break_every
        self.break_for = break_for
        self.session_max = session_max_minutes * 60
        self.max_actions = max_actions
        self.log = log or (lambda m: None)
        self.actions = 0
        self.started = time.time()
        self.slept = 0.0

    def _gap(self, median: float) -> float:
        """
        Log-normal gap: mostly near the median, occasionally much longer.

        Human inter-action times are long-tailed - a uniform jitter band never
        produces the occasional 40-second pause that a real reader does, and
        never produces two quick clicks in a row either.
        """
        g = random.lognormvariate(0, 0.45) * median
        return max(median * 0.35, min(g, median * 4))

    async def wait(self, what: str = "action") -> None:
        """Pause before the next request, taking a longer break periodically."""
        self.actions += 1

        if self.break_every and self.actions % self.break_every == 0:
            pause = self._gap(self.break_for)
            self.log(f"[pace] break after {self.actions} actions: "
                     f"{pause / 60:.1f} min")
            await asyncio.sleep(pause)
            self.slept += pause
            return

        gap = self._gap(self.base)
        self.slept += gap
        await asyncio.sleep(gap)

    def exhausted(self) -> str:
        """Reason to stop this session, or "" to keep going."""
        if self.max_actions and self.actions >= self.max_actions:
            return f"session action budget reached ({self.actions})"
        if self.session_max and (time.time() - self.started) >= self.session_max:
            return f"session time limit reached ({self.session_max / 60:.0f} min)"
        return ""

    def summary(self) -> str:
        mins = (time.time() - self.started) / 60
        rate = self.actions / mins if mins else 0
        return (f"{self.actions} actions in {mins:.0f} min "
                f"({rate:.1f}/min, {self.slept / 60:.0f} min spent waiting)")
