"""The node's state file and its commands: a restart loosens nothing, and no command raises risk."""

import copy
import json
import random
from datetime import UTC, date, datetime, timedelta

import pytest

from paper2prod.node import commands
from paper2prod.node.commands import ACTIONS, CommandError, Outcome, apply_to_state, new_command
from paper2prod.node.state import (
    HEARTBEAT_FRESH_SECONDS,
    NodeDirs,
    NodeState,
    clean_shadow_sessions,
    heartbeat_age,
    load_state,
    node_running,
    read_json,
    save_state,
    write_heartbeat,
    write_json,
)

SESSION = date(2024, 5, 21)
NEXT_SESSION = date(2024, 5, 22)
NOW = datetime(2024, 5, 21, 14, 0, tzinfo=UTC)
HASH = "sha256:" + "a" * 64
OTHER_HASH = "sha256:" + "b" * 64


@pytest.fixture
def dirs(tmp_path) -> NodeDirs:
    return NodeDirs.under(tmp_path / "data")


def cmd(action, **fields):
    """A raw command record, as a file dropped in commands/ would hold it."""
    return {"id": "c-1", "ts": NOW.isoformat(), "user": "tester", "action": action} | fields


def apply(state, command, session=SESSION, now=NOW) -> Outcome:
    return apply_to_state(state, command, session=session, now=now)


# --- state --------------------------------------------------------------------------------------


def test_dirs_live_under_data_node_paper(tmp_path):
    d = NodeDirs.under(tmp_path)
    assert d.root == tmp_path / "node" / "paper"
    assert d.events(SESSION) == d.root / "events" / "2024-05-21.jsonl"
    assert d.ledger("orders") != d.ledger("shadow")
    assert d.drawdown("orders") != d.drawdown("shadow")


def test_a_missing_state_file_is_a_fresh_state(dirs):
    state = load_state(dirs.state)
    assert state == NodeState()
    assert state.halt is None and state.paused == {} and state.autopaused == {}
    assert state.closed is True and state.blocked_entries() == set()


def test_save_and_load_round_trip(dirs):
    state = NodeState(
        session="2024-05-21",
        mode="shadow",
        closed=False,
        halt={"session": "2024-05-21", "reason": "manual halt", "by": "tester"},
        paused={"s1": {"at": NOW.isoformat(), "by": "tester", "note": "looking"}},
        autopaused={"s2": {"at": NOW.isoformat(), "depth": "-0.09", "band": "-0.086"}},
        positions={"QQQ": 5},
        sessions={"2024-05-20": {"mode": "shadow", "data": "real-time", "clean": True}},
    )
    save_state(dirs.state, state)
    assert load_state(dirs.state) == state
    assert not dirs.state.with_name("state.json.tmp").exists()
    assert load_state(dirs.state).blocked_entries() == {"s1", "s2"}


def test_unknown_keys_in_the_file_are_ignored(dirs):
    write_json(
        dirs.state,
        {"session": "2024-05-21", "paused": {"s1": {}}, "from_a_newer_version": [1, 2, 3]},
    )
    state = load_state(dirs.state)
    assert state.session == "2024-05-21" and state.paused == {"s1": {}}
    assert not hasattr(state, "from_a_newer_version")
    assert state.autopaused == {} and state.halt is None


def test_halted_for_only_the_matching_session():
    state = NodeState(halt={"session": "2024-05-21", "reason": "daily loss limit"})
    assert state.halted_for(SESSION) == "daily loss limit"
    assert state.halted_for(NEXT_SESSION) is None
    assert state.halted_for(date(2024, 5, 20)) is None
    assert NodeState().halted_for(SESSION) is None
    # a halt without a reason still halts
    assert NodeState(halt={"session": "2024-05-21"}).halted_for(SESSION) == "halted"
    assert NodeState(halt={"session": "2024-05-21", "reason": ""}).halted_for(SESSION) == "halted"


def summary(**changes):
    """One clean, reconciled shadow session on real-time data that ran s1 at HASH."""
    base = {
        "mode": "shadow",
        "data": "real-time",
        "clean": True,
        "reconciled": True,
        "strategies": {"s1": {"mode": "shadow", "code_hash": HASH}},
    }
    return base | changes


def test_clean_shadow_sessions_counts_the_sessions_that_qualify():
    state = NodeState(
        sessions={"2024-05-20": summary(), "2024-05-21": summary(), "2024-05-22": summary()}
    )
    assert clean_shadow_sessions(state, "s1", HASH) == 3
    assert clean_shadow_sessions(NodeState(), "s1", HASH) == 0


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(summary(data="delayed"), id="delayed data"),
        pytest.param(summary(data="none"), id="no data"),
        pytest.param(summary(data="unknown"), id="unknown data"),
        pytest.param(summary(clean=False), id="not clean"),
        pytest.param(summary(clean=None), id="clean not recorded"),
        pytest.param(summary(clean="yes"), id="clean is a truthy non-bool"),
        pytest.param(summary(clean=1), id="clean is 1, not True"),
        pytest.param(summary(reconciled=False), id="closed but never reconciled"),
        pytest.param(summary(reconciled=None), id="reconciliation not recorded"),
        pytest.param(summary(mode="orders"), id="orders mode session"),
        pytest.param(
            summary(strategies={"s1": {"mode": "orders", "code_hash": HASH}}),
            id="the strategy ran in orders mode",
        ),
        pytest.param(
            summary(strategies={"s1": {"mode": "shadow", "code_hash": OTHER_HASH}}),
            id="different code hash",
        ),
        pytest.param(
            summary(strategies={"s1": {"mode": "shadow"}}),
            id="no code hash recorded",
        ),
        pytest.param(
            summary(strategies={"other": {"mode": "shadow", "code_hash": HASH}}),
            id="strategy absent",
        ),
        pytest.param(summary(strategies={}), id="no strategies"),
        pytest.param(
            {k: v for k, v in summary().items() if k != "strategies"}, id="strategies key missing"
        ),
        pytest.param({}, id="empty summary"),
    ],
)
def test_clean_shadow_sessions_does_not_count(bad):
    state = NodeState(sessions={"2024-05-20": summary(), "2024-05-21": bad})
    assert clean_shadow_sessions(state, "s1", HASH) == 1
    assert clean_shadow_sessions(NodeState(sessions={"2024-05-21": bad}), "s1", HASH) == 0


def test_clean_shadow_sessions_is_per_strategy_and_per_hash():
    state = NodeState(sessions={"2024-05-20": summary(), "2024-05-21": summary()})
    assert clean_shadow_sessions(state, "s1", OTHER_HASH) == 0
    assert clean_shadow_sessions(state, "s2", HASH) == 0


# --- heartbeat ----------------------------------------------------------------------------------


def test_heartbeat_age_and_node_running(dirs):
    assert heartbeat_age(dirs.heartbeat, NOW) is None
    assert node_running(dirs, NOW) is False
    write_heartbeat(dirs.heartbeat, session=SESSION, mode="shadow", seq=7, now=NOW)
    assert read_json(dirs.heartbeat) == {
        "ts": NOW.isoformat(),
        "session": "2024-05-21",
        "mode": "shadow",
        "seq": 7,
        "phase": "running",
    }
    assert heartbeat_age(dirs.heartbeat, NOW) == 0
    assert heartbeat_age(dirs.heartbeat, NOW + timedelta(seconds=3, milliseconds=500)) == 3.5
    assert node_running(dirs, NOW + timedelta(seconds=HEARTBEAT_FRESH_SECONDS)) is True
    assert node_running(dirs, NOW + timedelta(seconds=HEARTBEAT_FRESH_SECONDS + 1)) is False
    assert node_running(dirs, NOW + timedelta(hours=1)) is False


def test_heartbeat_age_defaults_to_the_current_time(dirs):
    write_heartbeat(dirs.heartbeat, session=SESSION, mode="shadow", seq=1, now=datetime.now(UTC))
    age = heartbeat_age(dirs.heartbeat)
    assert age is not None and 0 <= age < 5
    assert node_running(dirs) is True


def test_an_unreadable_heartbeat_means_not_running(dirs):
    dirs.root.mkdir(parents=True)
    dirs.heartbeat.write_text("{half a fi")
    assert heartbeat_age(dirs.heartbeat, NOW) is None
    assert node_running(dirs, NOW) is False
    dirs.heartbeat.write_text("{}")
    assert heartbeat_age(dirs.heartbeat, NOW) is None


# --- commands: validation -----------------------------------------------------------------------


def test_the_action_list_is_exactly_the_risk_reducing_five():
    assert set(ACTIONS) == {
        "halt_entries",
        "pause",
        "cancel_all",
        "flatten_all",
        "resume_autopaused",
    }


@pytest.mark.parametrize("action", ACTIONS)
def test_validate_accepts_each_listed_action(action):
    assert commands.validate(cmd(action, strategy="s1", note="n", confirm="s1")) is None


RISK_RAISING = [
    "resume",
    "unpause",
    "set_limit",
    "raise_limit",
    "resize",
    "set_mode",
    "enable_orders",
    "start",
    "promote",
    "buy",
    "submit_order",
    "clear_halt",
    "unhalt",
    "resume_paused",
    "resume_all",
    "unpause_all",
    "set_cash_share",
    "set_capital",
    "orders",
    "sell_short",
    "restart",
    "Pause",
    "PAUSE",
    "pause ",
    " halt_entries",
    "resume_autopaused\n",
    "halt_entries,resume",
    "",
]


@pytest.mark.parametrize("action", RISK_RAISING)
def test_validate_rejects_every_action_outside_the_list(action):
    assert action not in ACTIONS
    record = cmd(action, strategy="s1", note="please", confirm="s1")
    problem = commands.validate(record)
    assert problem is not None and "unknown action" in problem
    assert "the node accepts only" in problem


@pytest.mark.parametrize("action", RISK_RAISING)
def test_new_command_raises_for_every_action_outside_the_list(action):
    with pytest.raises(CommandError, match="unknown action"):
        new_command(action, user="tester", strategy="s1", note="please", confirm="s1", now=NOW)


@pytest.mark.parametrize("action", RISK_RAISING)
def test_apply_to_state_changes_nothing_for_an_action_outside_the_list(action):
    state = NodeState(
        halt={"session": "2024-05-21", "reason": "manual halt"},
        paused={"s1": {"note": "by hand"}},
        autopaused={"s1": {"depth": "-0.1"}},
    )
    before = copy.deepcopy(state)
    outcome = apply(state, cmd(action, strategy="s1", note="please", confirm="s1"))
    assert outcome.ok is False and "unknown action" in outcome.reason
    assert state == before


@pytest.mark.parametrize("action", [None, 5, ["pause"], {"pause": 1}, True])
def test_validate_rejects_an_action_that_is_not_a_listed_string(action):
    record = cmd("pause", strategy="s1")
    record["action"] = action
    assert "unknown action" in commands.validate(record)
    del record["action"]
    assert "unknown action" in commands.validate(record)


@pytest.mark.parametrize(
    "extra",
    [
        {"limit": "5000"},
        {"mode": "orders"},
        {"shares": 100},
        {"cash_share": "1"},
        {"params": {"shares": 1000}},
        {"force": True},
        {"a": 1, "b": 2},
    ],
)
def test_validate_rejects_unexpected_fields(extra):
    for action in ACTIONS:
        problem = commands.validate(cmd(action, strategy="s1", note="n", confirm="s1") | extra)
        assert problem is not None and problem.startswith("unexpected fields: ")
        assert all(name in problem for name in extra)
    state = NodeState(autopaused={"s1": {}})
    outcome = apply(state, cmd("resume_autopaused", strategy="s1", note="n", confirm="s1") | extra)
    assert outcome.ok is False and state.autopaused == {"s1": {}}


@pytest.mark.parametrize("value", [None, "a string", ["pause"], 3, True])
def test_validate_rejects_what_is_not_an_object(value):
    assert commands.validate(value) == "a command is a JSON object"
    assert apply(NodeState(), value).ok is False


@pytest.mark.parametrize("bad_id", [None, "", 7, "a b", "../up", "x/y", "a.json", "é", "a" * 65])
def test_validate_rejects_a_bad_id(bad_id):
    record = cmd("halt_entries")
    record["id"] = bad_id
    assert "needs an id" in commands.validate(record)
    del record["id"]
    assert "needs an id" in commands.validate(record)


@pytest.mark.parametrize("action", ["pause", "resume_autopaused"])
@pytest.mark.parametrize("strategy", [None, ""])
def test_pause_and_resume_need_a_strategy(action, strategy):
    assert commands.validate(cmd(action, strategy=strategy)) == f"{action} needs a strategy"
    assert commands.validate(cmd(action)) == f"{action} needs a strategy"
    with pytest.raises(CommandError, match="needs a strategy"):
        new_command(action, user="tester", strategy=strategy, now=NOW)


@pytest.mark.parametrize("action", ["halt_entries", "cancel_all", "flatten_all"])
def test_account_wide_actions_need_no_strategy(action):
    assert commands.validate(cmd(action)) is None


def test_new_command_builds_a_valid_record():
    c = new_command("pause", user="tester", strategy="s1", note="looking", now=NOW)
    assert commands.validate(c) is None
    assert c["id"].startswith("20240521-140000-") and len(c["id"]) == len("20240521-140000-") + 6
    assert c == {
        "id": c["id"],
        "ts": NOW.isoformat(),
        "user": "tester",
        "action": "pause",
        "strategy": "s1",
        "note": "looking",
        "confirm": None,
    }
    other = new_command("pause", user="tester", strategy="s1", now=NOW)
    assert other["id"] != c["id"]  # same second, still a different file


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(cmd("pause", strategy=["s1"]), id="pause, strategy is a list"),
        pytest.param(cmd("pause", strategy={"s1": 1}), id="pause, strategy is an object"),
        pytest.param(
            cmd("resume_autopaused", strategy=["s1"], confirm=["s1"], note="n"),
            id="resume, strategy is a list",
        ),
        pytest.param(
            cmd("resume_autopaused", strategy="s1", confirm="s1", note=5),
            id="resume, note is a number",
        ),
    ],
)
def test_a_command_with_wrongly_typed_fields_is_rejected_not_raised(record):
    state = NodeState(autopaused={"s1": {}})
    assert commands.validate(record) is not None
    outcome = apply(state, record)  # "Returns why not, if it can't": never an exception
    assert outcome.ok is False


# --- commands: files ----------------------------------------------------------------------------


def test_send_pending_ack_round_trip(dirs):
    assert commands.pending(dirs) == []
    first = new_command("halt_entries", user="tester", note="news", now=NOW)
    second = new_command("pause", user="tester", strategy="s1", now=NOW + timedelta(seconds=1))
    commands.send(dirs, second)
    commands.send(dirs, first)
    assert commands.pending(dirs) == [(first["id"], first), (second["id"], second)]  # oldest first
    assert commands.read_ack(dirs, first["id"]) is None

    ack = commands.write_ack(dirs, first["id"], Outcome(True, "new entries are off"), NOW)
    assert ack == {
        "id": first["id"],
        "result": "ack",
        "reason": "new entries are off",
        "ts": NOW.isoformat(),
    }
    assert commands.read_ack(dirs, first["id"]) == ack
    assert commands.pending(dirs) == [(second["id"], second)]

    rejected = commands.write_ack(dirs, second["id"], Outcome(False, "s1 isn't running here"), NOW)
    assert rejected["result"] == "reject" and rejected["reason"] == "s1 isn't running here"
    assert commands.read_ack(dirs, second["id"]) == rejected
    assert commands.pending(dirs) == []
    # the command files stay on disk as the record of what was asked
    assert len(list(dirs.commands.glob("*.json"))) == 2


def test_a_malformed_command_file_is_pending_as_none(dirs):
    good = new_command("halt_entries", user="tester", now=NOW)
    commands.send(dirs, good)
    (dirs.commands / "00-broken.json").write_text("{not json")
    (dirs.commands / "notes.txt").write_text("not a command")
    assert commands.pending(dirs) == [("00-broken", None), (good["id"], good)]
    commands.write_ack(dirs, "00-broken", Outcome(False, "a command is a JSON object"), NOW)
    assert commands.pending(dirs) == [(good["id"], good)]
    assert commands.read_ack(dirs, "00-broken")["result"] == "reject"


def test_a_file_holding_json_that_is_not_a_command_is_pending_and_fails_validation(dirs):
    dirs.commands.mkdir(parents=True)
    (dirs.commands / "x.json").write_text(json.dumps({"action": "resume", "id": "x"}))
    ((stem, content),) = commands.pending(dirs)
    assert stem == "x" and "unknown action" in commands.validate(content)


# --- commands: what they do to the state --------------------------------------------------------


def test_halt_entries_halts_that_session_only():
    state = NodeState()
    outcome = apply(state, cmd("halt_entries", note="news at 10"))
    assert outcome == Outcome(True, "new entries are off for 2024-05-21")
    assert state.halt == {
        "session": "2024-05-21",
        "reason": "news at 10",
        "at": NOW.isoformat(),
        "by": "tester",
        "note": "news at 10",
    }
    assert state.halted_for(SESSION) == "news at 10"
    assert state.halted_for(NEXT_SESSION) is None


def test_a_halt_without_a_note_has_a_default_reason():
    state = NodeState()
    apply(state, cmd("halt_entries"))
    assert state.halted_for(SESSION) == "manual halt"
    state = NodeState()
    apply(state, cmd("flatten_all"))
    assert state.halted_for(SESSION) == "flatten all"


def test_a_second_halt_does_not_overwrite_the_first():
    state = NodeState()
    apply(state, cmd("halt_entries", note="first", user="alice"))
    first = copy.deepcopy(state.halt)
    later = NOW + timedelta(minutes=5)
    assert apply(state, cmd("halt_entries", note="second", user="bob"), now=later).ok
    assert apply(state, cmd("flatten_all", note="third", user="bob"), now=later).ok
    assert state.halt == first and state.halted_for(SESSION) == "first"


def test_a_halt_from_an_earlier_session_is_replaced_by_one_for_today():
    state = NodeState(halt={"session": "2024-05-20", "reason": "yesterday"})
    apply(state, cmd("halt_entries", note="today"))
    assert state.halted_for(SESSION) == "today"


def test_flatten_all_also_halts_entries():
    state = NodeState()
    assert apply(state, cmd("flatten_all", note="out")).ok
    assert state.halted_for(SESSION) == "out"


def test_cancel_all_records_nothing():
    state = NodeState(paused={"s1": {}}, autopaused={"s2": {}})
    before = copy.deepcopy(state)
    assert apply(state, cmd("cancel_all")) == Outcome(True, "")
    assert state == before


def test_pause_adds_and_a_second_pause_keeps_the_first():
    state = NodeState()
    assert apply(state, cmd("pause", strategy="s1", note="looking")) == Outcome(
        True, "s1 is paused"
    )
    assert state.paused == {"s1": {"at": NOW.isoformat(), "by": "tester", "note": "looking"}}
    apply(state, cmd("pause", strategy="s2"))
    apply(state, cmd("pause", strategy="s1", note="again", user="bob"))
    assert set(state.paused) == {"s1", "s2"}
    assert state.paused["s1"]["note"] == "looking" and state.paused["s1"]["by"] == "tester"
    assert state.paused["s2"] == {"at": NOW.isoformat(), "by": "tester", "note": ""}
    assert state.blocked_entries() == {"s1", "s2"}


def test_a_command_without_a_user_is_recorded_as_unknown():
    state = NodeState()
    record = cmd("pause", strategy="s1")
    del record["user"]
    assert apply(state, record).ok
    assert state.paused["s1"]["by"] == "unknown"


def resume(**fields):
    return cmd("resume_autopaused", **({"strategy": "s1", "confirm": "s1", "note": "ok"} | fields))


def test_resume_is_rejected_for_a_manually_paused_strategy():
    state = NodeState(paused={"s1": {"note": "by hand"}})
    outcome = apply(state, resume())
    assert outcome == Outcome(False, "s1 isn't auto-paused, so there is nothing to resume")
    assert state.paused == {"s1": {"note": "by hand"}} and state.autopaused == {}


def test_resume_is_rejected_for_a_strategy_that_is_not_paused():
    state = NodeState(autopaused={"other": {}})
    outcome = apply(state, resume())
    assert outcome.ok is False and "isn't auto-paused" in outcome.reason
    assert state.autopaused == {"other": {}} and state.paused == {}


@pytest.mark.parametrize("confirm", [None, "", "S1", "s1 ", " s1", "s", "other", "yes", True])
def test_resume_is_rejected_unless_confirm_is_the_strategy_id(confirm):
    state = NodeState(autopaused={"s1": {"depth": "-0.1"}})
    outcome = apply(state, resume(confirm=confirm))
    expected = (
        "confirm must be text"
        if confirm is True
        else "type the strategy's ID to confirm the resume"
    )
    assert outcome == Outcome(False, expected)
    assert state.autopaused == {"s1": {"depth": "-0.1"}}


def test_resume_is_rejected_when_confirm_is_absent():
    state = NodeState(autopaused={"s1": {}})
    record = resume()
    del record["confirm"]
    assert apply(state, record).ok is False and "s1" in state.autopaused


@pytest.mark.parametrize("note", [None, "", " ", "\t\n  "])
def test_resume_is_rejected_with_a_blank_note(note):
    state = NodeState(autopaused={"s1": {"depth": "-0.1"}})
    outcome = apply(state, resume(note=note))
    assert outcome == Outcome(False, "a resume needs a note")
    assert state.autopaused == {"s1": {"depth": "-0.1"}}
    record = resume()
    del record["note"]
    assert apply(state, record) == Outcome(False, "a resume needs a note")
    assert "s1" in state.autopaused


def test_resume_lifts_only_the_auto_pause_of_that_strategy():
    state = NodeState(autopaused={"s1": {"depth": "-0.1"}, "s2": {"depth": "-0.2"}})
    outcome = apply(state, resume(note="reviewed the drawdown"))
    assert outcome == Outcome(True, "s1's auto-pause is lifted")
    assert state.autopaused == {"s2": {"depth": "-0.2"}}
    assert state.blocked_entries() == {"s2"}
    # and a second resume has nothing to lift
    assert apply(state, resume()).ok is False


def test_resume_leaves_a_manual_pause_and_a_halt_in_place():
    halt = {"session": "2024-05-21", "reason": "manual halt"}
    state = NodeState(
        halt=dict(halt),
        paused={"s1": {"note": "by hand"}},
        autopaused={"s1": {"depth": "-0.1"}},
    )
    outcome = apply(state, resume())
    assert outcome == Outcome(True, "s1's auto-pause is lifted (it stays paused by hand)")
    assert state.autopaused == {}
    assert state.paused == {"s1": {"note": "by hand"}}
    assert state.blocked_entries() == {"s1"}
    assert state.halt == halt and state.halted_for(SESSION) == "manual halt"


def test_no_command_removes_a_manual_pause_or_a_halt():
    for action in ACTIONS:
        state = NodeState(
            halt={"session": "2024-05-21", "reason": "manual halt"},
            paused={"s1": {"note": "by hand"}},
        )
        apply(state, cmd(action, strategy="s1", confirm="s1", note="please"))
        assert "s1" in state.paused and state.paused["s1"] == {"note": "by hand"}
        assert state.halted_for(SESSION) == "manual halt"


# --- property: no sequence of commands loosens anything -----------------------------------------

STRATEGIES = ["s1", "s2", "s3", "s4"]


def random_state(rng: random.Random) -> NodeState:
    halt = None
    roll = rng.random()
    if roll < 0.3:
        halt = {"session": SESSION.isoformat(), "reason": "start halt"}
    elif roll < 0.45:
        halt = {"session": "2024-05-20", "reason": "yesterday's halt"}
    return NodeState(
        halt=halt,
        paused={s: {"note": "start"} for s in STRATEGIES if rng.random() < 0.4},
        autopaused={s: {"depth": "-0.1"} for s in STRATEGIES if rng.random() < 0.5},
    )


def random_command(rng: random.Random, n: int) -> dict:
    action = rng.choice(ACTIONS)
    record = {"id": f"c-{n}", "ts": NOW.isoformat(), "user": "tester", "action": action}
    if action in ("pause", "resume_autopaused") or rng.random() < 0.3:
        record["strategy"] = rng.choice(STRATEGIES)
    if rng.random() < 0.7:
        record["note"] = rng.choice(["", " ", "\t", "a note", "resume", "s1"])
    if rng.random() < 0.8:
        record["confirm"] = rng.choice([*STRATEGIES, "", "yes", None, record.get("strategy")])
    if action == "resume_autopaused" and rng.random() < 0.4:
        # A properly confirmed resume, often enough that every seed sees some succeed.
        record["confirm"], record["note"] = record["strategy"], "reviewed"
    return record


@pytest.mark.parametrize("seed", range(20))
def test_random_command_sequences_never_loosen_anything(seed):
    rng = random.Random(1000 + seed)  # fixed seeds: the same sequences every run
    resumes = 0
    for _ in range(40):
        state = random_state(rng)
        for n in range(rng.randrange(1, 30)):
            command = random_command(rng, n)
            assert commands.validate(command) is None
            paused_before = copy.deepcopy(state.paused)
            auto_before = set(state.autopaused)
            halt_before = copy.deepcopy(state.halt)
            was_halted = state.halted_for(SESSION)

            outcome = apply(state, command)

            # A manual pause is never lost, and never rewritten.
            assert all(state.paused.get(s) == rec for s, rec in paused_before.items())
            # A halt for this session, once set, stays exactly as it was.
            if was_halted:
                assert state.halt == halt_before and state.halted_for(SESSION) == was_halted
            if command["action"] in ("halt_entries", "flatten_all"):
                assert outcome.ok and state.halted_for(SESSION)
            # An auto-pause is lost only through a confirmed, noted resume of that strategy.
            lost = auto_before - set(state.autopaused)
            assert set(state.autopaused) <= auto_before  # and no command adds one
            if lost:
                sid = command.get("strategy")
                assert lost == {sid}
                assert command["action"] == "resume_autopaused" and outcome.ok
                assert command.get("confirm") == sid
                assert (command.get("note") or "").strip()
                resumes += 1
            elif command["action"] == "resume_autopaused":
                assert outcome.ok is False
            # Only a pause adds a pause.
            added = set(state.paused) - set(paused_before)
            assert not added or (command["action"] == "pause" and added == {command["strategy"]})
    assert resumes > 0  # the sequences did exercise a successful resume
