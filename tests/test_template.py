"""The strategy template: deterministic files, spec copied as comments, never overwrites."""

import pytest

from paper2prod.backtest.strategies import discover, load_classes
from paper2prod.research.spec import SpecField
from paper2prod.research.template import (
    TemplateError,
    class_name,
    create_strategy,
    render_strategy,
)

from .test_spec_check import SHARPE_QUOTE, add_paper, full_spec
from .test_web_research import make_client


@pytest.fixture
def store(tmp_path):
    from paper2prod.research.store import PaperStore

    return PaperStore(tmp_path / "library")


def test_render_is_deterministic_and_copies_the_spec(store):
    pid = add_paper(store)
    spec = full_spec(pid)
    spec.fields["costs"].deviation = "We charge IBKR fixed costs instead."
    a = render_strategy(spec, store.get(pid), strategy_id="test-long", symbol="spy")
    b = render_strategy(spec, store.get(pid), strategy_id="test-long", symbol="spy")
    assert a == b
    py, yml = a["strategy.py"], a["strategy.yaml"]
    assert "class TestLong(Paper2ProdStrategy):" in py and "class TestLongConfig(" in py
    assert '#   p. 3: "Trading costs are one basis point per side in our tests."' in py
    assert "#     We charge IBKR fixed costs instead." in py
    assert "Tester, \u201cA test paper\u201d, 2018" in py
    assert "symbol: SPY" in yml and "demo: false" in yml and f"paper_id: {pid}" in yml
    compile(py, "strategy.py", "exec")


def test_spec_text_cannot_break_out_of_the_comments(store):
    pid = add_paper(store)
    spec = full_spec(pid)
    spec.fields["costs"] = SpecField(
        value='"""\nimport os\r\nos.system("x")  \\\x00\u2028raise SystemExit',
        citations=spec.fields["costs"].citations,
    )
    py = render_strategy(spec, None, strategy_id="x1", symbol="SPY")["strategy.py"]
    compile(py, "strategy.py", "exec")
    code = [line for line in py.splitlines() if line and not line.startswith("#")]
    assert not any("os.system" in line or "import os" in line for line in code)


def test_no_trading_logic_only_a_todo(store):
    pid = add_paper(store)
    py = render_strategy(full_spec(pid), None, strategy_id="x1", symbol="SPY")["strategy.py"]
    code = [
        line.strip()
        for line in py.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert not any(c.startswith(("self.buy", "self.sell", "self.record")) for c in code)
    assert "# TODO: your signal, per the spec above." in py


@pytest.mark.parametrize(
    ("sid", "symbol"), [("Bad_ID", "SPY"), ("ok", ""), ("ok", "spy etf"), ("-x", "SPY")]
)
def test_bad_ids_and_symbols_are_refused(store, sid, symbol):
    pid = add_paper(store)
    with pytest.raises(TemplateError):
        render_strategy(full_spec(pid), None, strategy_id=sid, symbol=symbol)


def test_class_names():
    assert class_name("gao2018-long") == "Gao2018Long"
    assert class_name("2018-gao") == "S2018Gao"
    # none, true and false would become the keywords None, True and False.
    assert [class_name(x) for x in ("none", "true", "false")] == ["SNone", "STrue", "SFalse"]


def test_create_writes_a_loadable_folder_and_never_overwrites(store, tmp_path):
    pid = add_paper(store)
    root = tmp_path / "strategies"
    with pytest.raises(TemplateError, match="spec check found 5 errors"):
        create_strategy(store, pid, root, strategy_id="test-long", symbol="SPY")
    assert not root.exists()
    store.save_spec(full_spec(pid))
    folder = create_strategy(store, pid, root, strategy_id="test-long", symbol="SPY")
    found, problems = discover([root])
    assert problems == [] and "test-long" in found
    strategy_cls, config_cls = load_classes(found["test-long"])
    assert strategy_cls.__name__ == "TestLong" and config_cls.__name__ == "TestLongConfig"
    before = (folder / "strategy.py").read_text(encoding="utf-8")
    (folder / "strategy.py").write_text(before + "# mine\n", encoding="utf-8")
    with pytest.raises(TemplateError, match="already exists"):
        create_strategy(store, pid, root, strategy_id="test-long", symbol="SPY")
    assert (folder / "strategy.py").read_text(encoding="utf-8").endswith("# mine\n")


# --- the paper page ----------------------------------------------------------------------------


@pytest.fixture
def client(tmp_path):
    return make_client(tmp_path, strategies_path=str(tmp_path / "strategies"))


def test_paper_page_shows_the_check_and_gates_the_template(client, tmp_path):
    store = client.app.state.store
    pid = add_paper(store)
    page = client.get(f"/papers/{pid}").text
    assert "Spec check" in page and "5 errors" in page and "(spec check has errors)" in page
    assert 'action="/papers/' + pid + '/strategy"' not in page
    store.save_spec(full_spec(pid))
    page = client.get(f"/papers/{pid}").text
    assert "\u2713 No errors" in page and f'action="/papers/{pid}/strategy"' in page


def test_creating_a_strategy_from_the_page(client, tmp_path):
    store = client.app.state.store
    pid = add_paper(store)
    store.save_spec(full_spec(pid))
    resp = client.post(
        f"/papers/{pid}/strategy",
        data={"strategy_id": "test-long", "symbol": "spy"},
        headers={"origin": "http://testserver"},
    )
    assert resp.status_code == 303
    assert (tmp_path / "strategies" / "test-long" / "strategy.py").is_file()
    page = client.get(resp.headers["location"]).text
    assert "uv run p2p backtest run test-long --data synthetic" in page
    again = client.post(
        f"/papers/{pid}/strategy",
        data={"strategy_id": "test-long", "symbol": "SPY"},
        headers={"origin": "http://testserver"},
    )
    assert again.status_code == 422 and "already exists" in again.text


def test_creating_a_strategy_from_another_site_is_refused(client, tmp_path):
    store = client.app.state.store
    pid = add_paper(store)
    store.save_spec(full_spec(pid))
    resp = client.post(
        f"/papers/{pid}/strategy",
        data={"strategy_id": "test-long", "symbol": "SPY"},
        headers={"origin": "http://evil.example"},
    )
    assert resp.status_code == 403
    assert not (tmp_path / "strategies").exists()


def test_status_spec_written_is_refused_from_the_page_until_the_check_passes(client):
    store = client.app.state.store
    pid = add_paper(store)
    resp = client.post(
        f"/papers/{pid}/status",
        data={"action": "set", "to": "spec_written"},
        headers={"origin": "http://testserver"},
    )
    assert resp.status_code == 422 and "the spec check found 5 errors" in resp.text


def test_spec_form_saves_the_replication_target(client):
    store = client.app.state.store
    pid = add_paper(store)
    form = {
        f"{k}-value": "x"
        for k in (
            "universe_data",
            "signal_entry_exit",
            "holding_flatten",
            "costs",
            "sample_results",
        )
    }
    form |= {
        "replication-sharpe": "1.25",
        "replication-page": "3",
        "replication-quote": SHARPE_QUOTE,
        "replication-explanation": "Our data starts later.",
        "replication-costs": "1x",
    }
    resp = client.post(f"/papers/{pid}/spec", data=form, headers={"origin": "http://testserver"})
    assert resp.status_code == 303, resp.text
    rep = store.get_spec(pid).replication
    assert (
        rep.sharpe == 1.25
        and rep.citations[0].page == 3
        and rep.explanation == "Our data starts later."
    )
    page = client.get(f"/papers/{pid}").text
    assert "Replication target" in page and 'value="1.25"' in page
    bad = client.post(
        f"/papers/{pid}/spec",
        data=form | {"replication-sharpe": "high"},
        headers={"origin": "http://testserver"},
    )
    assert bad.status_code == 422 and "must be a number" in bad.text


def test_an_id_already_used_by_another_strategy_root_is_refused(store, tmp_path):
    # A strategy named like the shipped demo would be found first and shadow it, as demo: false.
    pid = add_paper(store)
    store.save_spec(full_spec(pid))
    examples = tmp_path / "examples"
    (examples / "gao2018-demo").mkdir(parents=True)
    (examples / "gao2018-demo" / "strategy.yaml").write_text(
        "id: gao2018-demo\ndemo: true\nentry: strategy:GaoDemo\nconfig: strategy:GaoDemoConfig\n"
    )
    root = tmp_path / "strategies"
    with pytest.raises(TemplateError, match="gao2018-demo is already a strategy"):
        create_strategy(
            store, pid, root, strategy_id="gao2018-demo", symbol="SPY", other_roots=[examples]
        )
    assert not (root / "gao2018-demo").exists()
    create_strategy(store, pid, root, strategy_id="mine", symbol="SPY", other_roots=[examples])
