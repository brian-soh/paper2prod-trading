"""The node's event log: hash-chained appends, and every kind of edit ``verify`` must find."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from paper2prod.node.events import ENV, KINDS, EventLog, EventLogError, read_events, sha, verify

SESSION = date(2024, 5, 21)
T0 = datetime(2024, 5, 21, 13, 0, tzinfo=UTC)


def new_log(path, **kw) -> EventLog:
    return EventLog(path, session=SESSION, mode="shadow", data="real-time", now=lambda: T0, **kw)


def filled(tmp_path, n=5):
    """A log of ``n`` events; returns (path, log)."""
    path = tmp_path / "events" / f"{SESSION.isoformat()}.jsonl"
    log = new_log(path)
    for i in range(n):
        log.append("signal", {"i": i}, strategy="s1")
    return path, log


def lines_of(path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def write_lines(path, lines) -> None:
    path.write_text("".join(ln + "\n" for ln in lines), encoding="utf-8")


# --- appending ----------------------------------------------------------------------------------


def test_appends_are_chained_and_numbered_from_one(tmp_path):
    path = tmp_path / "events" / "2024-05-21.jsonl"
    log = new_log(path)
    assert log.seq == 0 and log.head is None and log.failed is None
    first = log.append("node", {"event": "started"})
    second = log.append("risk", {"decision": "allow"}, strategy="s1")
    third = log.append("fill")
    assert [first["seq"], second["seq"], third["seq"]] == [1, 2, 3]
    lines = lines_of(path)
    assert len(lines) == 3
    assert first["prev"] is None
    assert second["prev"] == sha(lines[0])
    assert third["prev"] == sha(lines[1])
    assert log.seq == 3 and log.head == sha(lines[2])
    assert sha(lines[0]).startswith("sha256:") and len(sha(lines[0])) == len("sha256:") + 64


def test_a_record_carries_the_session_env_mode_and_data(tmp_path):
    path, _ = filled(tmp_path, 1)
    (rec,) = read_events(path)
    assert set(rec) == {
        "seq",
        "ts",
        "session",
        "env",
        "mode",
        "data",
        "kind",
        "strategy",
        "payload",
        "prev",
    }
    assert rec["session"] == "2024-05-21" and rec["env"] == ENV == "paper"
    assert rec["mode"] == "shadow" and rec["data"] == "real-time"
    assert rec["kind"] == "signal" and rec["strategy"] == "s1" and rec["payload"] == {"i": 0}
    assert rec["ts"] == T0.isoformat()


def test_a_missing_payload_is_an_empty_object_and_strategy_defaults_to_none(tmp_path):
    log = new_log(tmp_path / "e.jsonl")
    rec = log.append("node")
    assert rec["payload"] == {} and rec["strategy"] is None
    assert read_events(log.path) == [rec]


def test_unknown_kind_raises_and_writes_nothing(tmp_path):
    log = new_log(tmp_path / "e.jsonl")
    with pytest.raises(EventLogError, match="unknown event kind 'trade'"):
        log.append("trade", {"x": 1})
    assert not log.path.exists() and log.seq == 0 and log.head is None
    assert log.failed is None  # a caller's mistake, not a disk failure


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_every_listed_kind_is_accepted(tmp_path, kind):
    log = new_log(tmp_path / "e.jsonl")
    assert log.append(kind)["kind"] == kind


def test_decimal_payload_values_are_written_as_strings(tmp_path):
    log = new_log(tmp_path / "e.jsonl")
    log.append(
        "risk",
        {"settled": Decimal("1234.50"), "nested": {"price": Decimal("0.10")}, "shares": 10},
        strategy="s1",
    )
    raw = json.loads(lines_of(log.path)[0])
    assert raw["payload"]["settled"] == "1234.50"  # the trailing zero survives: not a float
    assert raw["payload"]["nested"]["price"] == "0.10"
    assert raw["payload"]["shares"] == 10
    assert verify(log.path) == 1


def test_read_events_round_trips(tmp_path):
    log = new_log(tmp_path / "e.jsonl")
    written = [
        log.append("node", {"event": "started"}),
        log.append("signal", {"name": "x", "value": 1.5}, strategy="s1"),
        log.append("order", {"shares": 10, "tags": ["a", "b"]}, strategy="s1"),
    ]
    assert read_events(log.path) == written
    assert read_events(tmp_path / "absent.jsonl") == []


def test_read_events_raises_on_a_line_that_is_not_a_json_object(tmp_path):
    path, _ = filled(tmp_path, 3)
    lines = lines_of(path)
    write_lines(path, [lines[0], "not json", lines[2]])
    with pytest.raises(EventLogError, match="line 2 isn't valid JSON"):
        read_events(path)
    write_lines(path, [lines[0], "[1, 2]", lines[2]])
    with pytest.raises(EventLogError, match="line 2"):
        read_events(path)
    with pytest.raises(EventLogError):
        verify(path)


# --- verify -------------------------------------------------------------------------------------


def test_verify_passes_on_an_untouched_file(tmp_path):
    path, log = filled(tmp_path, 5)
    assert verify(path) == 5
    assert verify(path, head=log.head, count=log.seq) == 5
    assert verify(tmp_path / "absent.jsonl") == 0


@pytest.mark.parametrize("index", [0, 1, 3])
def test_an_edited_line_is_detected(tmp_path, index):
    path, _ = filled(tmp_path, 5)
    lines = lines_of(path)
    rec = json.loads(lines[index])
    rec["payload"] = {"i": 999}
    lines[index] = json.dumps(rec, sort_keys=True)
    write_lines(path, lines)
    with pytest.raises(EventLogError, match=f"line {index + 2} doesn't follow"):
        verify(path)


def test_an_edited_last_line_is_detected_against_the_recorded_head(tmp_path):
    # The last line has no successor to vouch for it: the head the node recorded at the close
    # is what catches it.
    path, log = filled(tmp_path, 5)
    lines = lines_of(path)
    rec = json.loads(lines[-1])
    rec["payload"] = {"i": 999}
    lines[-1] = json.dumps(rec, sort_keys=True)
    write_lines(path, lines)
    with pytest.raises(EventLogError, match="doesn't end where the node recorded"):
        verify(path, head=log.head, count=log.seq)


@pytest.mark.parametrize("index", [0, 1, 2, 3])
def test_a_removed_line_before_the_end_is_detected(tmp_path, index):
    path, _ = filled(tmp_path, 5)
    lines = lines_of(path)
    del lines[index]
    write_lines(path, lines)
    with pytest.raises(EventLogError, match="doesn't follow the line before it"):
        verify(path)


@pytest.mark.parametrize(("a", "b"), [(0, 1), (1, 2), (3, 4), (0, 4)])
def test_reordered_lines_are_detected(tmp_path, a, b):
    path, _ = filled(tmp_path, 5)
    lines = lines_of(path)
    lines[a], lines[b] = lines[b], lines[a]
    write_lines(path, lines)
    with pytest.raises(EventLogError, match="doesn't follow the line before it"):
        verify(path)


def test_a_hand_appended_line_is_detected(tmp_path):
    path, _ = filled(tmp_path, 3)
    lines = lines_of(path)
    # A copy of an existing line.
    write_lines(path, [*lines, lines[-1]])
    with pytest.raises(EventLogError, match="line 4 doesn't follow"):
        verify(path)
    # A new record that guesses the next seq but not the hash before it.
    rec = json.loads(lines[-1]) | {"seq": 4, "kind": "fill", "payload": {"shares": 100}}
    write_lines(path, [*lines, json.dumps(rec, sort_keys=True)])
    with pytest.raises(EventLogError, match="line 4 doesn't follow"):
        verify(path)
    # A record with the right hash but a seq that doesn't follow.
    rec = json.loads(lines[-1]) | {"seq": 7, "prev": sha(lines[-1])}
    write_lines(path, [*lines, json.dumps(rec, sort_keys=True)])
    with pytest.raises(EventLogError, match="line 4 doesn't follow"):
        verify(path)


def test_a_forged_appended_line_is_detected_against_the_recorded_head_and_count(tmp_path):
    # Someone who computes the right hash and seq can extend the chain; the head and count the
    # node recorded at the close are what refuse it.
    path, log = filled(tmp_path, 3)
    lines = lines_of(path)
    rec = json.loads(lines[-1]) | {"seq": 4, "prev": sha(lines[-1]), "kind": "fill"}
    write_lines(path, [*lines, json.dumps(rec, sort_keys=True)])
    with pytest.raises(EventLogError, match="has 4 events but 3 were recorded"):
        verify(path, head=log.head, count=log.seq)
    with pytest.raises(EventLogError, match="doesn't end where the node recorded"):
        verify(path, head=log.head)
    with pytest.raises(EventLogError, match="has 4 events but 3 were recorded"):
        verify(path, count=log.seq)


@pytest.mark.parametrize("keep", [0, 1, 4])
def test_a_truncated_tail_is_detected_with_head_and_count(tmp_path, keep):
    path, log = filled(tmp_path, 5)
    write_lines(path, lines_of(path)[:keep])
    assert verify(path) == keep  # the chain alone can't see a missing tail
    with pytest.raises(EventLogError, match=f"has {keep} events but 5 were recorded"):
        verify(path, head=log.head, count=log.seq)
    with pytest.raises(EventLogError, match="doesn't end where the node recorded"):
        verify(path, head=log.head)
    with pytest.raises(EventLogError, match="were recorded at the close"):
        verify(path, count=log.seq)


def test_a_deleted_file_is_detected_with_head_and_count(tmp_path):
    path, log = filled(tmp_path, 2)
    path.unlink()
    with pytest.raises(EventLogError):
        verify(path, head=log.head, count=log.seq)


# --- reopening ----------------------------------------------------------------------------------


def test_reopening_continues_the_chain(tmp_path):
    path, first = filled(tmp_path, 3)
    again = new_log(path)
    assert again.seq == 3 and again.head == first.head == sha(lines_of(path)[-1])
    rec = again.append("node", {"event": "restart"})
    assert rec["seq"] == 4 and rec["prev"] == first.head
    assert verify(path, head=again.head, count=4) == 4
    assert [e["seq"] for e in read_events(path)] == [1, 2, 3, 4]


def test_reopening_refuses_an_edited_log(tmp_path):
    path, _ = filled(tmp_path, 3)
    lines = lines_of(path)
    rec = json.loads(lines[0])
    rec["payload"] = {"i": 999}
    write_lines(path, [json.dumps(rec, sort_keys=True), *lines[1:]])
    with pytest.raises(EventLogError, match="the event log was edited"):
        new_log(path)
    write_lines(path, [lines[0], lines[2]])  # a middle line removed
    with pytest.raises(EventLogError, match="the event log was edited"):
        new_log(path)
    write_lines(path, [lines[0], "garbage", lines[2]])
    with pytest.raises(EventLogError, match="isn't valid JSON"):
        new_log(path)


# --- a log that can't be written ----------------------------------------------------------------


def test_an_unwritable_path_sets_failed_and_raises(tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("a regular file\n")
    log = new_log(blocker / "events" / "2024-05-21.jsonl")
    assert log.failed is None
    with pytest.raises(EventLogError, match="the event log can't be written"):
        log.append("node", {"event": "started"})
    assert log.failed and log.failed.startswith("the event log can't be written")
    assert log.seq == 0 and log.head is None  # nothing was recorded as written
    assert blocker.read_text() == "a regular file\n"


def test_a_log_whose_file_is_a_folder_sets_failed_and_raises(tmp_path):
    path = tmp_path / "events" / "2024-05-21.jsonl"
    log = new_log(path)
    log_dir_in_the_way = path
    log_dir_in_the_way.mkdir(parents=True)
    with pytest.raises(EventLogError):
        log.append("node")
    assert log.failed is not None and log.seq == 0
