#!/usr/bin/env python
"""Tag flap debounce for the pad loop (app/lego.py).

A tag that sits badly on the pad's antenna (an NFC sticker more than a LEGO
figure) is reported as removed and added again, over and over. Taken at face
value each pair is a lift and a placement: pause, then resume or relaunch,
for as long as the tag flaps (game room, 2026-12-16: one Apple TV launch
every ~9 s for minutes).

So a `removed` is held for a window (`tag_debounce_seconds` in tags.yml). If
the same tag is `added` again before the removal took effect - on any pad -
the pair is a flap and neither event happened. Otherwise the removal is
handed back to the loop once the window has passed.

Where the clock is read matters, because the pad queues events in its USB
buffer while the loop is busy (a TV launch blocks ~9 s) and the loop then
reads them one per pass, long after they happened:

* The window starts when the loop READS the `removed`, not when the tag left
  the pad. A removed+added pair that queued up during a launch is read back
  to back and collapses, however far apart the two really were.
* An `added` cancels its tag's held removal even when the deadline is
  already behind us. The loop asks for due removals on every pass, so a
  removal that is past its deadline and still held means the loop was busy
  meanwhile - and the `added` was waiting in the queue all along.
* After the loop was handed removals to apply, the removals still held get a
  fresh window on the next call: that work may have blocked for seconds and
  their `added` may be queued behind it. (A real placement leaves nothing
  held: every held removal is handed back with it.)

No USB, no globals, no logging: the loop passes events in and acts on what
comes back, and the tests drive it with a fake clock.
"""
import collections
import time

DEFAULT_SECONDS = 1.5
MAX_SECONDS = 10.0
# At most one "flap suppressed" log line per tag in this many seconds.
LOG_INTERVAL = 60.0

# What TagDebouncer.added() answers.
#   flap      True: the tag never left - ignore this `added` completely.
#   from_pad  the pad the held removal was for (flap only; the tag may have
#             come back on another pad).
#   log_count flap only: how many flaps of this tag this log line stands for,
#             0 when the line is rate-limited away.
#   removals  not a flap: the held removals [(identifier, pad), ...] to apply
#             before the new tag is handled.
Added = collections.namedtuple('Added', 'flap from_pad log_count removals')


def window_seconds(value, default=DEFAULT_SECONDS):
    """`tag_debounce_seconds` from tags.yml as a number of seconds: the
    default when missing or not a number, clamped to 0..MAX_SECONDS.
    0 switches the debounce off."""
    if value is None:
        return default
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return default
    if seconds != seconds:  # nan
        return default
    return min(max(seconds, 0.0), MAX_SECONDS)


class TagDebouncer():

    def __init__(self, clock=time.monotonic, log_interval=LOG_INTERVAL):
        self.clock = clock
        self.log_interval = log_interval
        self._held = {}      # identifier -> [pad, window, deadline], oldest first
        self._flaps = {}     # identifier -> [time of the last log line, flaps not logged since]
        self._rewind = False  # the loop was handed work since the last call

    def _settle(self):
        """Give the held removals a fresh window if the loop has been busy
        since the last call (see the module docstring)."""
        if self._rewind:
            self._rewind = False
            now = self.clock()
            for held in self._held.values():
                held[2] = now + held[1]

    def _hand_over(self, removals):
        if removals:
            self._rewind = True
        return removals

    def removed(self, identifier, pad, window):
        """A `removed` was read. Returns the removals to apply right now:
        this one when the debounce is off (window 0), else none - it is held
        until due() or added() gives it back or cancels it."""
        self._settle()
        if window <= 0:
            self._held.pop(identifier, None)
            return self._hand_over([(identifier, pad)])
        held = self._held.get(identifier)
        if held:
            # Reported gone twice with no `added` between: the tag has been
            # gone since the first report, only the pad is news.
            held[0] = pad
        else:
            self._held[identifier] = [pad, window, self.clock() + window]
        return []

    def added(self, identifier, pad):
        """An `added` was read. Either it ends a flap (the same tag's removal
        was still held: both events are dropped) or it is a real placement,
        and every removal still held is handed back to be applied first."""
        self._settle()
        held = self._held.pop(identifier, None)
        if held:
            return Added(True, held[0], self._count_flap(identifier), [])
        removals = [(gone, h[0]) for gone, h in self._held.items()]
        self._held.clear()
        return Added(False, None, 0, removals)

    def due(self):
        """The held removals whose window has passed, oldest first. Call it
        on every pass of the loop, events or not: a lift is usually followed
        by no further packets at all."""
        self._settle()
        now = self.clock()
        removals = [(gone, h[0]) for gone, h in self._held.items() if now >= h[2]]
        for gone, _pad in removals:
            del self._held[gone]
        return self._hand_over(removals)

    def pending(self):
        """Identifiers whose removal is being held."""
        return list(self._held)

    def _count_flap(self, identifier):
        now = self.clock()
        seen = self._flaps.get(identifier)
        if seen is None or now - seen[0] >= self.log_interval:
            count = 1 + (seen[1] if seen else 0)
            self._flaps[identifier] = [now, 0]
            return count
        seen[1] += 1
        return 0
