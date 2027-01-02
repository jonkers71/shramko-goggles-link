"""What reached this PC during each Record interval, counted where it arrives (gui/recv/source.py, screencast.py).

Part of Shramko Goggles Link (AGPL-3.0-or-later).

A total such as `dropped` cannot say which recording a loss belongs to: a video unit that lost a part is given up only
some 32 units later, perhaps after that recording ended. So every arrival here gets a POSITION, one more than the
last, and a unit remembers the positions of its first and last part and the one at which a newer unit was complete
("passed": from there on it was overdue). A Record interval is the positions after its `begin` up to its `end`, both
taken under one lock with everything still on its way. Positions, never clock times or how late a loss was noticed,
decide what belongs to an interval.

This module only counts. It changes no recording and no result; what a count means is decided by its reader. It can
see a unit of which at least one part arrived. A unit that never sent a part, and data still in the system's own
socket buffer, leave no trace here.

Lock order: a session's lock first, then `Ingress.lock`. Nothing here waits or calls back into a session.
"""
import threading
import time
from collections import namedtuple

from gui.recv.h264 import FrameNumbers

#: A unit that never reached the session whole. `kind`: 'parts' (given up with parts missing), 'restart' (still
#: incomplete when the stream was asked for again), 'queued' (whole, thrown away by that restart), 'late' (still
#: incomplete when the interval ended, although a newer unit was complete), 'tail' (incomplete at the end, nothing
#: newer complete: it may only have been on its way). `passed` is None for a tail.
Lost = namedtuple('Lost', 'kind first last passed have total')

#: How many losses and STAT windows an interval remembers one by one; the counts go on.
DETAILS_MAX = 64


class Interval:
    """The account of one Record interval; frozen once `end` is set.

    Every unit the session saw while it was open is in exactly one of `admitted` (given to the recording),
    `before_start` (no unit with the stream's settings had come yet) and `refused` (the file's create or the writer
    did not take it)."""

    def __init__(self, number, begin, counted):
        self.number, self.begin, self.end = number, begin, None
        self.counted = counted          # False: the source counts nothing, so only what the session saw is known
        self.seen = self.admitted = self.before_start = self.refused = 0
        self.before_start_pictures = 0  # picture starts demonstrably in this interval
        self._started_here = False
        self.straddling = 0             # the parts of a unit span Record
        self.empty_units = 0
        self.out_of_order = 0           # units seen that a newer one had passed
        self.earlier = 0                # units seen that had arrived before Record was armed and were still queued
        self.inside = self.at_start = 0  # losses that began in the interval / had begun before it
        self.lost = []
        self.breaks = []                # (why, units seen before it): 'link' (it ended and was opened again), 'stall'
        self.discarded_bytes = 0        # relay bytes thrown away unread by a restart
        self.conflicts = 0              # contradictory part count or payload
        self.order_events = []
        self._numbers = FrameNumbers()
        self.frame_breaks = []
        self.frame_break_count = 0
        self.sequence_breaks = []       # Screen Cast: (position, sequence before, sequence)
        self.sequence_break_count = 0
        self.stats = []                 # Screen Cast: (position, STAT): the first, each with drops, and the last
        self.stat_dropped = 0
        self.first_pts = self.last_pts = self.unit_pts = None
        # fixed at the end:
        self.in_hand = None             # (first, last, bytes): given out by the source, not seen by the session yet
        self.queued = []                # whole units the source had not given out yet, as (first, last)
        self.unread_bytes = 0           # arrived, not yet taken apart
        self.tail = []
        self.unknown = []               # what could not be asked at the end, and why: the fields above miss it

    def note_order(self, kind):
        if len(self.order_events) < DETAILS_MAX:
            self.order_events.append((time.monotonic(), kind))

    def observe(self, unit, now):
        for before, number, modulus in self._numbers.jumps(unit):
            self.frame_break_count += 1
            if len(self.frame_breaks) < DETAILS_MAX:
                self.frame_breaks.append((now, before, number, modulus))

    def place(self, where, *, pictures=0):
        """What became of the unit just seen: 'admitted' or 'before_start'. Said before anything ends the interval."""
        if where == 'before_start' and self._started_here:
            self.before_start_pictures += pictures
        self.refused -= 1
        setattr(self, where, getattr(self, where) + 1)

    def _add(self, lost):
        if lost.first > self.begin:
            self.inside += 1
        elif lost.passed is None or lost.passed > self.begin:
            self.at_start += 1
        else:
            return                      # overdue before the interval began: an earlier one's
        if len(self.lost) < DETAILS_MAX:
            self.lost.append(lost)


class Ingress:
    """One source's arrivals and the Record interval open over them. What the source still holds is asked under
    `lock` in two separate steps: `waiting` -> (whole units as (first, last), bytes not taken apart), `unfinished` ->
    incomplete units as Lost. A step that fails is named in the account and spoils neither the other nor the end."""

    def __init__(self, waiting=None, unfinished=None):
        self.lock = threading.RLock()
        self.counted = waiting is not None
        self._waiting = waiting
        self._unfinished = unfinished
        self.position = 0
        self.outside = 0                # units seen while no Record interval was open
        self._hand = None               # (first, last, passed, size, pts) of the unit given out and not seen yet
        self._interval = None

    # -- the source's side (the receiving thread) ---------------------------------------------------------
    def step(self):
        """One more arrival. -> its position."""
        with self.lock:
            self.position += 1
            return self.position

    def give(self, first, last, passed=None, size=0, pts=None):
        """A whole unit leaves the source: call it under the lock that took the unit out of the source's hands."""
        with self.lock:
            self._hand = (first, last, passed, size, pts)
            if self._interval is not None and pts is not None:
                if self._interval.first_pts is None:
                    self._interval.first_pts = pts
                self._interval.last_pts = pts

    def lose(self, lost):
        with self.lock:
            if self._interval is not None:
                self._interval._add(lost)

    def conflict(self):
        with self.lock:
            if self._interval is not None:
                self._interval.conflicts += 1
                self._interval.note_order('conflict')

    def discard(self, size):
        with self.lock:
            if self._interval is not None:
                self._interval.discarded_bytes += size

    def sequence_break(self, before, sequence):
        with self.lock:
            if self._interval is not None:
                self._interval.sequence_break_count += 1
                self._interval.note_order('sequence')
                if len(self._interval.sequence_breaks) < DETAILS_MAX:
                    self._interval.sequence_breaks.append((self.position, before, sequence))

    def stat(self, stat):
        """Screen Cast's once-a-second counts, with the goggles' own time in them. The window before the first one of
        an interval may reach back before the interval: both ends are kept, nothing is concluded."""
        with self.lock:
            interval = self._interval
            if interval is None:
                return
            interval.stat_dropped += stat['dropped']
            kept = interval.stats
            if (len(kept) > 1 and not kept[-1][1]['dropped']) or len(kept) >= DETAILS_MAX:
                kept.pop()              # the last one so far had nothing to tell, or the list is full
            kept.append((self.position, dict(stat)))

    # -- the session's side (under its lock) --------------------------------------------------------------
    def open(self, number):
        """Record was armed: interval `number`, after everything that arrived so far. One is open at a time."""
        with self.lock:
            if self._interval is None:
                self._interval = Interval(number, self.position, self.counted)
            return self._interval

    def take(self):
        """The session sees the unit last given out. -> the interval it counts in, or None: no interval is open, or
        the unit was on its way when an earlier one ended (that one names it), however soon Record came on again. A
        unit that counts in no interval is not recorded in one either (session._on_unit)."""
        with self.lock:
            hand, self._hand = self._hand, None
            interval = self._interval
            if interval is None or (self.counted and hand is None):
                self.outside += 1
                return None
            interval.unit_pts = hand[4] if hand is not None else None
            interval.seen += 1
            interval.refused += 1       # until place() says what became of it
            interval._started_here = hand is not None and hand[0] > interval.begin
            if hand is not None:
                interval.straddling += hand[0] <= interval.begin < hand[1]
                interval.empty_units += hand[3] == 0
                if hand[2] is not None:
                    interval.out_of_order += 1
                    interval.note_order('late')
                interval.earlier += hand[1] <= interval.begin
            return interval

    def broke(self, why):
        with self.lock:
            if self._interval is not None:
                self._interval.breaks.append((why, self._interval.seen))

    def seal(self):
        """The interval ended: freeze its account with all that was still on its way. -> it, or None."""
        with self.lock:
            interval, self._interval = self._interval, None
            if interval is None:
                return None
            interval.end = self.position
            hand, self._hand = self._hand, None
            if hand is not None:
                interval.in_hand = (hand[0], hand[1], hand[3])
            try:
                if self._waiting is not None:
                    interval.queued, interval.unread_bytes = self._waiting()
            except Exception as error:      # the interval must end whatever the source answers
                interval.unknown.append('queue: %s: %s' % (type(error).__name__, error))
            try:
                for lost in self._unfinished() if self._unfinished is not None else ():
                    if lost.passed is None:
                        interval.tail.append(lost)
                    else:
                        interval._add(lost)
            except Exception as error:
                interval.unknown.append('tail: %s: %s' % (type(error).__name__, error))
            return interval
