"""Offline Record interval evidence, including losses reported during a later recording."""
import pytest

from gui.recv.ingress import DETAILS_MAX, Ingress, Lost
from gui.recv.loss import assess


def admit(ledger, *, first=None, size=19, passed=None, pts=None):
    at = ledger.step()
    ledger.give(at if first is None else first, at, passed, size=size, pts=pts)
    ledger.take().place('admitted')


def recording():
    ledger = Ingress(lambda: ([], 0))
    ledger.open(1)
    admit(ledger)
    return ledger


def proven(account):
    """This simulated producer knows every unit in the interval and the exact final picture boundary."""
    return assess(account, coverage=True, end_proven=True)


@pytest.mark.parametrize('report', [9, 11, 13])
def test_the_loss_at_9_belongs_to_5_through_10_even_when_reported_during_12_through_18(report):
    # As in LiveProtocol, a missing part is visible at the seal when a newer unit has completed.
    # Its eviction notice can reach us before, between or during the recordings.
    pending = []
    ledger = Ingress(lambda: ([], 0), lambda: pending)
    for at in range(1, 19):
        if at in (5, 12):
            ledger.open(1 if at == 5 else 2)
        if at in (5, 6, 7, 8, 10) or at >= 12:
            admit(ledger)
        else:
            ledger.step()
        if at == 10 and report > 10:
            pending.append(Lost('late', 9, 9, 10, 1, 2))
        if at == report:
            pending.clear()
            ledger.lose(Lost('parts', 9, 9, min(10, report), 1, 2))
        if at == 10:
            first = ledger.seal()
            answer = proven(first)
    second = ledger.seal()
    assert (first.begin, first.end, second.begin, second.end) == (4, 10, 11, 18)
    assert answer.verdict == 'incomplete' and answer == proven(first)
    assert first.inside == 1 and len(answer.causes) == 1
    assert proven(second) == ('saved', ())
    assert assess(second, end_proven=True).verdict == 'unknown'


def test_a_partial_unit_across_record_is_doubt_on_each_side():
    tail = [Lost('tail', 2, 2, None, 1, 2)]
    ledger = Ingress(lambda: ([], 0), lambda: tail)
    ledger.open(1)
    admit(ledger)
    ledger.step()
    a = ledger.seal()
    ledger.open(2)
    admit(ledger)
    tail[:] = [Lost('late', 2, 2, 3, 1, 2)]
    b = ledger.seal()
    assert assess(a, coverage=True).verdict == 'unknown'
    assert proven(b).verdict == 'unknown'
    assert b.at_start == 1 and not b.inside


def test_counting_units_alone_never_proves_a_clean_recording():
    ledger = recording()
    assert assess(None).verdict == 'unknown'
    assert proven(ledger._interval).verdict == 'unknown'
    account = ledger.seal()
    assert assess(account, end_proven=True).verdict == 'unknown'
    assert assess(account, coverage=True).verdict == 'unknown'
    assert proven(account) == ('saved', ())
    uncounted = Ingress()
    uncounted.open(1)
    uncounted.take().place('admitted')
    assert proven(uncounted.seal()).verdict == 'unknown'


@pytest.mark.parametrize('kind', ['parts', 'queued', 'restart', 'late'])
def test_transport_loss_survives_detail_truncation_and_preserves_secondary_doubt(kind):
    ledger = recording()
    ledger.broke('link')
    ledger.broke('stall')
    for _ in range(DETAILS_MAX + 1):
        position = ledger.step()
        ledger.lose(Lost(kind, position, position, position, 1, 2))
    account = ledger.seal()
    result = assess(account)
    assert result.verdict == 'incomplete'
    reasons = ' '.join(result.causes)
    assert str(DETAILS_MAX + 1) in reasons and 'picture' not in result.causes[0]
    assert 'link' in reasons and 'stall' in reasons and 'end' in reasons


@pytest.mark.parametrize('fault', [
    lambda ledger: ledger.conflict(),
    lambda ledger: ledger.broke('link'),
    lambda ledger: ledger.broke('stall'),
    lambda ledger: ledger.discard(19),
    lambda ledger: ledger.sequence_break(5, 9),
    lambda ledger: admit(ledger, size=0),
    lambda ledger: admit(ledger, passed=1),
    lambda ledger: admit(ledger, first=0),
    lambda ledger: ledger.give(2, 2, size=77),
    lambda ledger: ledger.stat(dict(dropped=2, device_us=11)),
])
def test_an_unresolved_event_cannot_be_cleared_by_a_clean_stop(fault):
    ledger = recording()
    fault(ledger)
    result = proven(ledger.seal())
    assert result.verdict == 'unknown' and result.causes


def test_stat_totals_and_frame_times_do_not_establish_a_loss_or_clean_coverage():
    ledger = recording()
    admit(ledger, pts=10)
    ledger.stat(dict(dropped=3, device_us=11))
    ledger.stat(dict(dropped=0, device_us=12))
    result = assess(ledger.seal(), end_proven=True)
    assert result.verdict == 'unknown' and '3' in ' '.join(result.causes)


@pytest.mark.parametrize('first,pictures,word', [(1, 2, 'incomplete'), (0, 2, 'unknown'), (1, 0, 'unknown')])
def test_only_proven_in_interval_picture_starts_count_as_omitted(first, pictures, word):
    ledger = Ingress(lambda: ([], 0))
    ledger.open(1)
    ledger.give(first, ledger.step(), size=35)
    ledger.take().place('before_start', pictures=pictures)
    admit(ledger)
    result = proven(ledger.seal())
    assert result.verdict == word
    if word == 'incomplete':
        assert '2 picture' in result.causes[0]


def test_a_sealed_tail_cleared_by_contiguous_lookahead_is_distinct_from_a_failed_observation():
    def broken():
        raise OSError('queue unavailable')

    for waiting in (lambda: ([(2, 2)], 7), broken):
        ledger = Ingress(waiting, lambda: (Lost('tail', 3, 3, None, 1, 2),))
        ledger.open(1)
        admit(ledger)
        ledger.step()
        ledger.step()
        account = ledger.seal()
        assert assess(account, coverage=True).verdict == 'unknown'
        assert proven(account).verdict == ('unknown' if waiting is broken else 'saved')


def test_the_real_reassembler_reports_a_loss_only_once_even_when_evicted_during_the_next_recording():
    from test_recv_ingress import Relay, datagram

    relay = Relay()  # reads simulated bytes, never starts a child
    ledger = relay.ingress
    ledger.open(1)
    relay.feed(datagram(0), datagram(1, 0, 2), datagram(2))
    for _ in range(2):
        assert relay.read()
        ledger.take().place('admitted')
    first = ledger.seal()
    assert not relay.dropped and proven(first).verdict == 'incomplete'
    ledger.open(2)
    for n in range(3, 40):
        relay.feed(datagram(n))
        assert relay.read()
        ledger.take().place('admitted')
    assert relay.dropped == 1
    assert proven(ledger.seal()) == ('saved', ())
    assert first.inside == 1 and proven(first).verdict == 'incomplete'
