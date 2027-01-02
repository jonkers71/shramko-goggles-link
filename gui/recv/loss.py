"""Loss evidence at the recording boundary. Part of Shramko Goggles Link (AGPL-3.0-or-later).

Only the sealed interval is consulted. A missing unit overtaken by a whole one is already absent from
that recording, even if its remaining parts or the eviction notice arrive during another recording.
An unfinished tail with nothing newer seen might still be in flight.
"""
from collections import namedtuple

Decision = namedtuple('Decision', 'verdict causes')


def assess(account, *, end_proven=False, coverage=False):
    """Judge reception before naming the movie. Any storage, verification or publication failure still wins.

    end_proven is the separate cut decision, including resolution of queued and pending bytes. coverage
    requires independent evidence for the entire interval, including any final statistics. No live source
    currently establishes that: a whole unit can leave no trace, and Screen Cast counters do not identify
    the pictures lost. Neither a clean cut nor a zero count can supply that evidence.
    """
    if account is None or account.end is None:
        return Decision('unknown', ('No sealed recording interval',))

    lost, doubt = [], []
    if account.inside:
        lost.append('%d video unit(s) lost within the recording' % account.inside)
    if account.before_start_pictures:
        lost.append('%d picture start(s) omitted before the first settings' % account.before_start_pictures)
    elif account.before_start:
        doubt.append('%d unit(s) skipped before the first settings' % account.before_start)
    if account.at_start:
        doubt.append('%d lost unit(s) of uncertain origin at Record' % account.at_start)
    if account.earlier or account.straddling:
        doubt.append('%d unit(s) arrived before Record and %d spanned it' % (account.earlier, account.straddling))
    if account.refused:
        doubt.append('%d unit(s) refused by the recorder' % account.refused)
    if not account.admitted:
        doubt.append('No confirmed video admission')
    if account.empty_units:
        doubt.append('%d empty video unit(s)' % account.empty_units)
    if account.out_of_order:
        doubt.append('%d video unit(s) received out of order' % account.out_of_order)
    if account.frame_break_count:
        doubt.append('%d frame_num discontinuity(s)' % account.frame_break_count)
    if account.conflicts:
        doubt.append('%d conflicting video part(s)' % account.conflicts)
    if account.breaks:
        links = sum(why == 'link' for why, _ in account.breaks)
        doubt.append('%d link interruption(s) and %d stall(s)' % (links, len(account.breaks) - links))
    if account.discarded_bytes:
        doubt.append('%d unread bytes discarded on restart' % account.discarded_bytes)
    if account.sequence_break_count:
        doubt.append('%d Screen Cast sequence discontinuity(s)' % account.sequence_break_count)
    if account.stat_dropped:
        doubt.append('Screen Cast reported %d drop(s) with uncertain timing' % account.stat_dropped)
    if account.in_hand is not None:
        doubt.append('%d bytes between the source and receiver at the cut' % account.in_hand[2])
    doubt.extend(account.unknown)
    if end_proven is not True:
        doubt.append('Recording end unproved (%d partial units, %d queued units, %d unread bytes)'
                     % (len(account.tail), len(account.queued), account.unread_bytes))
    if not account.counted:
        doubt.append('Source did not account for arrivals')
    elif coverage is not True:
        doubt.append('Source could not confirm the whole recording interval')
    verdict = 'incomplete' if lost else 'unknown' if doubt else 'saved'
    return Decision(verdict, tuple(lost + doubt))
