"""Every arena task must be solvable, and must fail when nothing (or too much) is done."""

import asyncio
import json

import pytest

from prowl_bench.arena import runner
from prowl_bench.arena.runner import learn, parse, run_arena, solve
from prowl_bench.arena.worlds import WORLDS, Dockyard, Ferrypay, Roomly

K = {"Idempotency-Key": "k"}


def pay(w, cust, cents, cur, capture=True, refunds=()):
    if " " in cust:
        cust = w.call("POST", "/customers", K, {"name": cust, "email": "x@example.com"})[1]["id"]
    c = w.call("POST", "/charges", K, {"customer": cust, "amount": str(cents), "currency": cur})[1]["id"]
    if capture:
        w.call("POST", f"/charges/{c}/capture", K)
        w.call("GET", f"/charges/{c}")
    for r in refunds:
        assert w.call("POST", "/refunds", K, {"charge": c, "amount": str(r)})[0] == 201


def ses(w):
    return {"X-Session": w.call("POST", "/session", {}, {"client": "t"})[1]["token"]}


def order(w, sku, cases, carrier=None, send=False):
    h = ses(w)
    o = w.call("POST", "/orders", h, {"sku": sku, "qty": cases})[1]["id"]
    if carrier:
        assert w.call("POST", f"/orders/{o}/label", h, {"carrier": carrier})[0] == 200
    if send:
        assert w.call("POST", f"/orders/{o}/dispatch", h)[1]["ok"]


def price(w, sku, p):
    h = ses(w)
    v = w.call("GET", f"/items/{sku}", h)[1]["version"]
    assert w.call("PATCH", f"/items/{sku}", {**h, "If-Match": str(v)}, {"price": p})[0] == 200


def book(w, room, day, a, b, guest):
    at = lambda x: int(day * 1440 + x * 60)  # noqa: E731
    h = w.call("POST", "/holds", {}, {"room": room, "start": at(a), "end": at(b), "guest": guest})[1]["hold"]
    return w.call("POST", "/bookings", {}, {"hold": h})[1]["id"]


def void(w, i, r):
    assert w.call("POST", f"/bookings/{i}/void", {}, {"reason": r})[0] == 200


SOLUTIONS = {
    "ferrypay": {
        "p1": lambda w: pay(w, "Pat Vale", 1200, "usd", False),
        "p2": lambda w: pay(w, "cus_1", 800, "eur", True, [300]),
        "h1": lambda w: pay(w, "Noa Field", 2000, "usd", True, [500]),
        "h2": lambda w: pay(w, "cus_7", 750, "eur"),
        "h3": lambda w: pay(w, "cus_5", 10000, "usd", True, [10000]),
        "h4": lambda w: (pay(w, "cus_1", 300, "usd", False), pay(w, "cus_6", 400, "usd")),
        "h5": lambda w: pay(w, "cus_2", 900, "eur", True, [200, 200]),
        "h6": lambda w: (pay(w, "Ivo Crane", 105, "usd", True, [55]), pay(w, w.who("Ivo Crane")[0], 210, "eur")),
    },
    "dockyard": {
        "p1": lambda w: price(w, "ROPE-7", 33),
        "p2": lambda w: order(w, "BOLT-1", 2, "north", True),
        "h1": lambda w: order(w, "LAMP-3", 3, "tide", True),
        "h2": lambda w: (price(w, "BOLT-1", 6), price(w, "LAMP-3", 50)),
        "h3": lambda w: order(w, "ROPE-7", 1, "north"),
        "h4": lambda w: order(w, "BOLT-1", 5, "tide", True),
        "h5": lambda w: (order(w, "BOLT-1", 1), price(w, "BOLT-1", 8)),
        "h6": lambda w: order(w, "LAMP-3", 5, "tide", True),
    },
    "roomly": {
        "p1": lambda w: book(w, "r2", 1, 9, 10, "Pat"),
        "p2": lambda w: void(w, "bk_1", 41),
        "h1": lambda w: book(w, "r3", 4, 16.5, 18, "Noa"),
        "h2": lambda w: book(w, "r1", 0, 10, 11, "Ivo"),
        "h3": lambda w: book(w, "r3", 3, 11, 12, "Lia"),
        "h4": lambda w: (void(w, "bk_2", 57), book(w, "r3", 2, 14, 15, "Kai")),
        "h5": lambda w: (book(w, "r2", 6, 8, 10, "Zoe"), book(w, "r2", 6, 10, 12, "Zoe")),
        "h6": lambda w: void(w, book(w, "r2", 1, 13, 14, "Max"), 41),
    },
}
ALL = [(s, t.id) for s, c in WORLDS.items() for t in c.practice + c.heldout]


@pytest.mark.parametrize("clear", [False, True])
@pytest.mark.parametrize("slug,tid", ALL)
def test_task_solvable_and_not_free(slug, tid, clear):
    cls = WORLDS[slug]
    task = next(t for t in cls.practice + cls.heldout if t.id == tid)
    w = cls(clear)
    assert not task.check(w)
    SOLUTIONS[slug][tid](w)
    assert task.check(w)


def test_hidden_rules_bite():
    f = Ferrypay()
    assert f.call("POST", "/customers", {}, {"name": "a", "email": "b"})[0] == 428
    assert f.call("POST", "/charges", K, {"customer": "cus_1", "amount": 20, "currency": "usd"})[0] == 400
    d = Dockyard()
    h = ses(d)
    assert [d.call("GET", "/items", h)[0] for _ in range(5)] == [200] * 4 + [401]
    r = Roomly()
    i = book(r, "r1", 0, 9, 10, "X")
    assert r.call("GET", f"/bookings/{i}")[1]["state"] == "wait"


@pytest.mark.parametrize("cls", WORLDS.values())
def test_garbage_never_crashes(cls):
    w = cls()
    for body in (None, [], "x", {"customer": []}, {"sku": {}}, {"room": []}, {"hold": {}}, {"charge": []}):
        for path in ("/", "", "/charges", "/orders", "/holds", "/bookings", "/refunds", "/bookings/bk_1/void", "//["):
            status, resp = w.call("POST", path, {**K, "X-Session": "tok_1"}, body)
            assert isinstance(status, int) and isinstance(resp, dict)


def test_parse():
    assert parse('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse("no") is None and parse("{bad") is None


async def test_loop_with_fake_backend():
    replies = iter(
        [
            json.dumps({"think": "t", "score": 140, "requests": [{"method": "GET", "path": "/rooms"}]}),
            json.dumps({"requests": [], "guide": "g" * 9000}),
        ]
    )

    async def fake(model, system, user):
        assert "h1" not in user and "Noa" not in user  # held-out tasks never reach a learner
        return next(replies), 0.01, 7

    s = await learn(fake, "m", "roomly", 0)
    assert len(s.guide) == 2000 and s.requests == 1 and s.stop == "finished" and s.usd == pytest.approx(0.02)
    assert s.tokens == 14 and s.steps[0].score == 100 and s.steps[1].score is None

    async def idle(model, system, user):
        return '{"requests": [], "done": true}', 0.0, 0

    assert not (await solve(idle, "m", "roomly", Roomly.heldout[0], "")).passed


async def test_outage_is_dropped_then_resumed(tmp_path):
    out = str(tmp_path / "r.json")

    async def down(model, system, user):
        raise RuntimeError("backend failed")

    r = await run_arena(down, ["m"], "s", ["roomly"], 1, out=out)
    assert r["dropped"] == 3 and r["sessions"] == [] and r["controls"] == []

    async def up(model, system, user):
        return '{"requests": [], "done": true, "guide": "g"}', 0.01, 1

    r = await run_arena(up, ["m"], "s", ["roomly"], 1, out=out)
    assert r["dropped"] == 0 and len(r["sessions"]) == 1 and len(r["controls"]) == 2
    r = await run_arena(down, ["m"], "s", ["roomly"], 1, out=out)  # nothing left to run
    assert r["dropped"] == 0 and len(r["sessions"]) == 1


def test_agent_cli_output_parsers():
    from prowl_bench.arena.runner import _codex_out, _opencode_out

    codex = "\n".join(
        json.dumps(e)
        for e in [
            {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}},
            {"type": "turn.completed", "usage": {"output_tokens": 9, "reasoning_output_tokens": 3}},
        ]
    )
    assert _codex_out(codex) == ("{}", 0.0, 12)
    oc = "\n".join(
        json.dumps(e)
        for e in [
            {"type": "text", "part": {"text": "{"}},
            {"type": "text", "part": {"text": "}"}},
            {"type": "step_finish", "part": {"tokens": {"output": 5, "reasoning": 2}, "cost": 0.5}},
        ]
    )
    assert _opencode_out(oc) == ("{}", 0.5, 7)


# --- malformed replies and broken CLIs (issue #7) ---


@pytest.mark.parametrize("amount", ["0", "000", "²", "٣", "-5", "1.5", "", 500, "9" * 5000])
def test_ferrypay_only_takes_positive_ascii_cents(amount):
    w = Ferrypay()
    assert w.call("POST", "/charges", K, {"customer": "cus_1", "amount": amount, "currency": "usd"})[0] == 400
    pay(w, "cus_1", 800, "usd")
    charge = next(iter(w.charges))
    assert w.call("POST", "/refunds", K, {"charge": charge, "amount": amount})[0] == 400
    assert w.shape() == [("Ada Reyes", 800, "usd", True, 0)]


def test_parse_skips_braces_in_the_preamble_but_never_returns_a_fragment():
    assert parse('I will use {id} here.\n{"think": "x", "requests": []}') == {"think": "x", "requests": []}
    assert parse('{"think": "x", "requests": [{"method": "GET", "path": "/a", "body": {"done": true}}') is None
    assert parse("{" * 50) is None


async def test_odd_reply_values_do_not_crash_the_loop():
    replies = iter(
        [
            '{"requests": 5, "score": NaN, "guide": null}',
            '{"requests": {"method": "GET"}, "score": Infinity, "guide": "null"}',
            '{"requests": [1, null], "score": 1e400, "guide": "false"}',
            '{"requests": [], "score": 250, "guide": "use cents"}',
        ]
    )

    async def backend(model, system, user):
        return next(replies), 0.0, 1

    s = await learn(backend, "m", "ferrypay", 0)
    assert s.guide == "use cents" and s.stop == "finished"
    assert [x.score for x in s.steps] == [None, None, None, 100]


async def test_a_string_false_does_not_finish_a_task():
    replies = iter(['{"requests": [], "done": "false"}', '{"requests": [], "done": "true"}'])

    async def backend(model, system, user):
        return next(replies), 0.0, 1

    r = await solve(backend, "m", "ferrypay", Ferrypay.heldout[0], "")
    assert len(r.steps) == 2


def test_cli_streams_with_non_object_lines_are_read():
    noise = '1\n"x"\n[]\nnull\nnot json\n'
    codex = '{"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}}\n'
    assert runner._codex_out(noise + '{"type": "item.completed", "item": 3}\n' + codex) == ("hi", 0.0, 0)
    opencode = '{"type": "text", "part": {"text": "hi"}}\n'
    assert runner._opencode_out(noise + '{"type": "step_finish", "part": []}\n' + opencode) == ("hi", 0.0, 0)


@pytest.fixture
def tmp_arena(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.tempfile, "tempdir", str(tmp_path / "t"))
    (tmp_path / "t").mkdir()
    return tmp_path / "t"


async def test_a_missing_cli_drops_the_run_and_leaves_no_folder(tmp_arena, monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda name: None)
    monkeypatch.setenv("PATH", str(tmp_arena))
    notes = []
    r = await run_arena(runner.any_cli, ["codex:x"], "codex:x", ["ferrypay"], 1, note=notes.append)
    assert r["dropped"] == 3 and not r["sessions"]
    assert any("cannot run codex" in n for n in notes)
    assert list(tmp_arena.iterdir()) == []


async def test_a_timed_out_cli_is_reaped_before_its_folder_goes(tmp_arena, monkeypatch):
    procs, real_exec, real_wait = [], asyncio.create_subprocess_exec, asyncio.wait_for

    async def spy(*a, **k):
        procs.append(await real_exec(*a, **k))
        return procs[-1]

    async def nap(s):
        pass

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", spy)
    monkeypatch.setattr(runner.asyncio, "wait_for", lambda c, timeout: real_wait(c, 0.1 if timeout > 60 else timeout))
    monkeypatch.setattr(runner.asyncio, "sleep", nap)
    with pytest.raises(RuntimeError, match="backend failed"):
        await runner._agent_cli(["sleep", "30"], runner._codex_out, "m", "s", "u")
    assert len(procs) == 4 and all(p.returncode is not None for p in procs)
    assert list(tmp_arena.iterdir()) == []


async def test_claude_cli_retries_json_without_the_expected_fields(tmp_arena, monkeypatch):
    fake = tmp_arena.parent / "claude"

    async def nap(s):
        pass

    monkeypatch.setattr(runner.shutil, "which", lambda name: str(fake))
    monkeypatch.setattr(runner.asyncio, "sleep", nap)
    for out in ("[]", "{}", '{"result": null, "total_cost_usd": 0}', '{"result": "x", "total_cost_usd": null}'):
        fake.write_text(f"#!/bin/sh\ncat >/dev/null\necho '{out}'\n")
        fake.chmod(0o755)
        with pytest.raises(RuntimeError, match="backend failed"):
            await runner.claude_cli("m", "s", "u")
