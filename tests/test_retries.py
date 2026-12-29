"""Retry (asking again with a growing wait) and Breaker (closed, open, half open). Figures worked by hand."""
import pytest

from proxim.errors import ModelError
from proxim.model import Model


def calls(retry, fail="True", arrivals=({"at": 0},)):
    """A call that fails when `fail` holds goes to the Retry and comes back; one that does not is answered."""
    return Model.from_dict({"name": "calls", "components": [
        {"name": "clients", "type": "Source", "params": {"replay": list(arrivals), "kind": "call"}},
        {"name": "ask", "type": "Merge", "params": {"inputs": ["new", "again"]}},
        {"name": "service", "type": "Delay", "params": {"delay": 1}},
        {"name": "how", "type": "FanOut", "params": {"outputs": ["failed", "ok"], "policy": "rules", "default": "ok",
                                                  "rules": [{"when": fail, "to": "failed"}]}},
        {"name": "retry", "type": "Retry", "params": retry},
        {"name": "answered", "type": "Sink", "params": {"keep_items": True}},
        {"name": "lost", "type": "Sink", "params": {"keep_items": True, "counts_as": "lost"}}],
        "connections": [{"from": "clients", "to": "ask.new"}, {"from": "ask", "to": "service"}, {"from": "service", "to": "how"},
                        {"from": "how.ok", "to": "answered"}, {"from": "how.failed", "to": "retry"},
                        {"from": "retry.again", "to": "ask.again"}, {"from": "retry.gave_up", "to": "lost"}]})


def test_retry_waits_longer_each_time_and_gives_up():
    # every call fails after 1 s; waits of 2, 4 and 8 s (capped at 5): tries end at 1, 4, 9 and 15 s, then it gives up
    r = calls({"attempts": 3, "backoff": 2, "jitter": "none", "max_backoff": 5}).run(duration=100)
    assert [i["completed_at"] for i in r.components["lost"]["items"]] == [15]
    assert r.components["lost"]["items"][0]["attrs"]["tries"] == 3
    retry = r.components["retry"]
    assert (retry["retried"], retry["gave_up"]) == (3, 1)
    assert retry["backoff"]["mean"] == pytest.approx((2 + 4 + 5) / 3) and retry["tries_at_giving_up"]["mean"] == 3


def test_retry_stops_when_the_call_is_answered_and_jitter_spreads_the_waits():
    # the first two tries fail, the third is answered: 1 s, wait 3, 1 s, wait 6, 1 s = 12 s
    r = calls({"attempts": 5, "backoff": 3, "jitter": "none"}, fail="item.attrs['tries'] < 2",
              arrivals=[{"at": 0, "attrs": {"tries": 0}}]).run(duration=100)
    assert [i["completed_at"] for i in r.components["answered"]["items"]] == [12]
    assert r.components["retry"]["gave_up"] == 0
    r = calls({"attempts": 1, "backoff": 10}, arrivals=[{"at": 0}] * 200).run(duration=100, seed=3)
    waits = r.components["retry"]["backoff"]
    assert waits["count"] == 200 and 0 <= waits["min"] < 1 and 9 < waits["max"] <= 10 and waits["mean"] == pytest.approx(5, abs=0.6)
    never = calls({"attempts": 0}).run(duration=100)
    assert never.components["retry"]["retried"] == 0 and never.components["lost"]["items"][0]["completed_at"] == 1
    with pytest.raises(ModelError, match="factor must be 1 or more"):
        calls({"factor": 0.5}).run(duration=1)


def guarded(breaker, fail, arrivals):
    return Model.from_dict({"name": "guarded", "components": [
        {"name": "clients", "type": "Source", "params": {"replay": arrivals, "kind": "call"}},
        {"name": "breaker", "type": "Breaker", "params": breaker},
        {"name": "service", "type": "Delay", "params": {"delay": 1}},
        {"name": "how", "type": "FanOut", "params": {"outputs": ["failed", "ok"], "policy": "rules", "default": "ok",
                                                  "rules": [{"when": fail, "to": "failed"}]}},
        {"name": "answered", "type": "Sink", "params": {"keep_items": True}},
        {"name": "errors", "type": "Sink", "params": {"keep_items": True, "counts_as": "lost"}},
        {"name": "refused", "type": "Sink", "params": {"keep_items": True, "counts_as": "lost"}}],
        "connections": [{"from": "clients", "to": "breaker"}, {"from": "breaker", "to": "service"}, {"from": "service", "to": "how"},
                        {"from": "how.failed", "to": "breaker.failed"}, {"from": "how.ok", "to": "breaker.passed"},
                        {"from": "breaker.failed_out", "to": "errors"}, {"from": "breaker.passed_out", "to": "answered"},
                        {"from": "breaker.refused", "to": "refused"}]})


def at(r, sink):
    return [i["completed_at"] for i in r.components[sink]["items"]]


def test_breaker_opens_after_failures_in_a_row_and_closes_when_a_trial_passes():
    # a call every 2 s from 0; the service fails until 15 s. Calls at 0, 2 and 4 fail (told at 1, 3, 5): open at 5.
    # Open for 10 s: calls at 6..14 are refused. Half open at 15: the call at 16 is the trial, answered at 17: closed.
    arrivals = [{"at": t} for t in range(0, 30, 2)]
    r = guarded({"trip_after": 3, "open_for": 10}, "now < 15", arrivals).run(duration=40)
    assert at(r, "errors") == [1, 3, 5]
    assert at(r, "refused") == [6, 8, 10, 12, 14]
    assert at(r, "answered") == [17, 19, 21, 23, 25, 27, 29]
    b = r.components["breaker"]
    assert (b["opened"], b["reopened"], b["closed_again"], b["refused"], b["state"]) == (1, 0, 1, 5, "closed")
    assert b["time"]["open"] == pytest.approx(10) and b["time"]["half_open"] == pytest.approx(2)
    assert b["share_open"] == pytest.approx(12 / 40)


def test_breaker_half_open_lets_only_the_trials_through_and_a_failed_trial_opens_it_again():
    # the service fails until 20 s. Open at 5 (as above), half open at 15: the call at 16 is the one trial and the
    # call at 17 is refused while it is out; the trial fails at 17: open again until 27. The call at 28 passes: closed.
    arrivals = [{"at": t} for t in (0, 2, 4, 16, 17, 20, 28, 30)]
    r = guarded({"trip_after": 3, "open_for": 10}, "now < 20", arrivals).run(duration=40)
    assert at(r, "errors") == [1, 3, 5, 17]
    assert at(r, "refused") == [17, 20]
    assert at(r, "answered") == [29, 31]
    b = r.components["breaker"]
    assert (b["opened"], b["reopened"], b["closed_again"]) == (1, 1, 1)
    # two trials must both pass: with trials 2 the calls at 28 and 30 are both let through and it closes at 31
    r = guarded({"trip_after": 3, "open_for": 10, "trials": 2}, "now < 15", [{"at": t} for t in (0, 2, 4, 16, 16.2, 16.4, 18)]).run(duration=40)
    assert at(r, "refused") == [16.4] and at(r, "answered") == [17, 17.2, 19]
    # a pass between failures starts the count again: fail, fail, pass, fail, fail never makes three in a row
    r = guarded({"trip_after": 3, "open_for": 10}, "item.id % 3 != 2", [{"at": t} for t in range(0, 12, 2)]).run(duration=40)
    assert r.components["breaker"]["opened"] == 0
    with pytest.raises(ModelError, match="1 or more"):
        guarded({"trip_after": 0, "open_for": 10}, "True", arrivals).run(duration=1)
