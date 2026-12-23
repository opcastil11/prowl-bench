"""Learn on a budget, hand over a guide, grade a fresh agent on held-out tasks."""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field

from prowl_bench.arena.worlds import WORLDS, Task, World

# A backend takes (model, system, user) and returns (text, usd, tokens).
# tokens = prompt characters / 4 plus the output (and reasoning) tokens the provider reports. The prompt part is
# estimated on our own text so that agent CLIs, which wrap it in their own long system prompt, compare fairly.
Backend = Callable[[str, str, str], Awaitable[tuple[str, float, int]]]

LEARN_TURNS, LEARN_REQUESTS, GUIDE_CHARS = 12, 30, 2000
SOLVE_TURNS, SOLVE_REQUESTS = 8, 14
LEARN_USD = 0.60

PROTOCOL = """Reply with one JSON object and nothing else:
{"think": "<one short sentence>", "requests": [{"method": "GET", "path": "/x", "headers": {}, "body": {}}]%s}
Up to 4 requests per reply. They run in order and you see every response next turn."""

LEARN_SYSTEM = (
    """You are exploring an unfamiliar HTTP API. The docs are incomplete and rules are missing.
Your job: learn how it really behaves, then write a guide for another, weaker agent that will use this API on tasks
you have not seen. Only the guide reaches it, along with the same docs. The guide is at most %d characters.
You may make at most %d requests over %d turns. Anything you create is thrown away later, so experiment freely.
The practice tasks show the style of work; the real tasks differ.
Every reply also carries "score": your rating, 0-100, of how easy this API is for an AI agent to use correctly,
based only on what you have seen so far. Update it as you learn.
"""
    % (GUIDE_CHARS, LEARN_REQUESTS, LEARN_TURNS)
    + PROTOCOL % ', "score": <0-100>, "guide": null'
    + """
To finish, reply with "requests": [] and "guide": "<your guide>". If you run out of turns without a guide you score as if it were empty."""
)

SOLVE_SYSTEM = (
    """You complete one task against an HTTP API by making requests.
You may make at most %d requests over %d turns. Do exactly what is asked and leave nothing extra behind.
"""
    % (SOLVE_REQUESTS, SOLVE_TURNS)
    + PROTOCOL % ', "done": false'
    + """
When the task is complete, reply with "requests": [] and "done": true."""
)


@dataclass
class Step:
    think: str
    calls: list[dict] = field(default_factory=list)
    usd: float = 0.0
    tokens: int = 0
    score: int | None = None


@dataclass
class Solve:
    task: str
    passed: bool
    usd: float
    requests: int
    errors: int
    steps: list[Step]


@dataclass
class Session:
    world: str
    model: str
    rep: int
    guide: str
    usd: float
    tokens: int
    requests: int
    stop: str
    steps: list[Step]
    solves: list[Solve] = field(default_factory=list)


# What a CLI printing something other than the JSON we expect can raise while we read it.
BAD_OUTPUT = (ValueError, KeyError, TypeError, AttributeError, OverflowError)


async def _reap(proc: asyncio.subprocess.Process) -> None:
    """Kill the process if it still runs, and wait for it so it leaves no zombie and frees its folder."""
    if proc.returncode is not None:
        return
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    try:
        # wait() also waits for the pipes, which a surviving grandchild can hold open.
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        pass


async def claude_cli(model: str, system: str, user: str) -> tuple[str, float, int]:
    """One tool-less completion through the Claude CLI. Cost is the list price it reports."""
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("Claude CLI not found")
    cwd = os.path.join(tempfile.gettempdir(), "prowl-arena")
    os.makedirs(cwd, exist_ok=True)
    last = ""
    for attempt in range(4):
        proc = await asyncio.create_subprocess_exec(
            exe,
            "-p",
            "--model",
            model,
            "--output-format",
            "json",
            "--system-prompt",
            system,
            "--tools",
            "",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--no-session-persistence",
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(user.encode()), timeout=240)
            data = json.loads(out)
            if proc.returncode == 0 and not data.get("is_error"):
                out_tok = int((data.get("usage") or {}).get("output_tokens") or 0)
                if not isinstance(data["result"], str):
                    raise TypeError("result is not text")
                return data["result"], float(data["total_cost_usd"]), _prompt_tokens(system, user) + out_tok
            last = str(data.get("result"))[:300]
        except (asyncio.TimeoutError, *BAD_OUTPUT) as e:
            last = repr(e)
        finally:
            await _reap(proc)
        await asyncio.sleep(5 * 2**attempt)
    # An infrastructure failure must never be graded as a model failure.
    raise RuntimeError(f"backend failed for {model}: {last}")


def _prompt_tokens(system: str, user: str) -> int:
    return (len(system) + len(user)) // 4


AGENT_CLI_NOTE = (
    "You are being called as a plain text model. Do not run commands, read files or use tools. "
    "Answer only with the JSON object asked for below.\n\n"
)


async def _agent_cli(
    argv: list[str],
    parse_out: Callable[[str], tuple[str, float, int]],
    model: str,
    system: str,
    user: str,
    env: dict | None = None,
) -> tuple[str, float, int]:
    """Run an agent CLI (codex, opencode) in an empty folder with read-only rights, as a plain completion."""
    last = ""
    for attempt in range(4):
        cwd = tempfile.mkdtemp(prefix="prowl-arena-")
        prompt = AGENT_CLI_NOTE + "SYSTEM\n" + system + "\n\nCONVERSATION\n" + user
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env={**os.environ, **(env or {})},
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), timeout=300)
            text, usd, out_tok = parse_out(out.decode(errors="replace"))
            if text.strip():
                return text, usd, _prompt_tokens(system, user) + out_tok
            last = (err.decode(errors="replace") or out.decode(errors="replace"))[-300:]
        except (FileNotFoundError, PermissionError) as e:
            raise RuntimeError(f"cannot run {argv[0]} for {model}: {e.strerror}") from e  # retrying will not help
        except (asyncio.TimeoutError, *BAD_OUTPUT) as e:
            last = repr(e)
        finally:
            if proc is not None:
                await _reap(proc)
            shutil.rmtree(cwd, ignore_errors=True)
        await asyncio.sleep(5 * 2**attempt)
    raise RuntimeError(f"backend failed for {model}: {last}")


def _events(raw: str) -> list[dict]:
    """The JSON objects in a JSON-lines stream. Anything else on a line is not an event."""
    out = []
    for line in raw.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            out.append(ev)
    return out


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _codex_out(raw: str) -> tuple[str, float, int]:
    text, tok = "", 0
    for ev in _events(raw):
        item = _dict(ev.get("item"))
        if ev.get("type") == "item.completed" and item.get("type") == "agent_message":
            text = item.get("text") or ""
        if ev.get("type") == "turn.completed":
            u = _dict(ev.get("usage"))
            tok += int(u.get("output_tokens") or 0) + int(u.get("reasoning_output_tokens") or 0)
    return text, 0.0, tok  # a ChatGPT-account login reports no price


def _opencode_out(raw: str) -> tuple[str, float, int]:
    text, usd, tok = [], 0.0, 0
    for ev in _events(raw):
        part = _dict(ev.get("part"))
        if ev.get("type") == "text":
            text.append(part.get("text") or "")
        if ev.get("type") == "step_finish":
            t = _dict(part.get("tokens"))
            tok += int(t.get("output") or 0) + int(t.get("reasoning") or 0)
            usd += float(part.get("cost") or 0)
    return "".join(text), usd, tok


async def any_cli(model: str, system: str, user: str) -> tuple[str, float, int]:
    """Route by prefix: codex:<model>, opencode:<provider/model>, anything else goes to the Claude CLI."""
    if model.startswith("codex:"):
        exe = shutil.which("codex") or "codex"
        return await _agent_cli(
            [
                exe,
                "exec",
                "--skip-git-repo-check",
                "--ephemeral",
                "--sandbox",
                "read-only",
                "--json",
                "-m",
                model[6:],
                "-",
            ],
            _codex_out,
            model,
            system,
            user,
        )
    if model.startswith("opencode:"):
        exe = shutil.which("opencode") or "opencode"
        return await _agent_cli(
            [exe, "run", "--pure", "--agent", "plan", "--format", "json", "-m", model[9:]],
            _opencode_out,
            model,
            system,
            user,
            {"GOOGLE_VERTEX_LOCATION": "global"},
        )
    return await claude_cli(model, system, user)


def parse(text: str) -> dict | None:
    """The reply object. Prose before it may contain braces, so later ones are tried too.

    A later object only counts if it has "requests", which every reply carries: without that check, a reply cut
    off midway would come back as one of its own inner fragments.
    """
    first = i = text.find("{")
    while i >= 0:
        try:
            obj, _ = json.JSONDecoder().raw_decode(text, i)
        except (ValueError, RecursionError):
            obj = None
        if isinstance(obj, dict) and (i == first or "requests" in obj):
            return obj
        i = text.find("{", i + 1)
    return None


def _rating(v) -> int | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not math.isfinite(v)):
        return None
    return int(max(0, min(100, v)))


def _given(v) -> bool:
    """Whether a closing field is really set. Models also write "false" and "null" as strings."""
    return v.strip().lower() not in ("", "false", "null", "none") if isinstance(v, str) else bool(v)


def is_error(call: dict) -> bool:
    b = call["response"]
    return call["status"] >= 400 or b.get("status") == "rejected" or b.get("ok") is False


async def _loop(
    backend: Backend,
    model: str,
    system: str,
    opening: str,
    world: World,
    turns: int,
    max_requests: int,
    max_usd: float | None,
    final_key: str,
):
    log, steps, used, usd, tokens, final, stop = opening, [], 0, 0.0, 0, None, "turns"
    for turn in range(turns):
        left = f"\n\n[turn {turn + 1}/{turns}, requests left {max_requests - used}]"
        if turn == turns - 1:
            left += " This is your last turn."
        text, cost, tok = await backend(model, system, log + left)
        usd += cost
        tokens += tok
        obj = parse(text)
        if obj is None:
            steps.append(Step("(unreadable reply)", [], cost, tok))
            log += "\n\nYour last reply was not valid JSON."
            continue
        step = Step(str(obj.get("think") or "")[:300], [], cost, tok, _rating(obj.get("score")))
        steps.append(step)
        asked = obj.get("requests")
        reqs = [r for r in asked if isinstance(r, dict)][:4] if isinstance(asked, list) else []
        for r in reqs[: max(0, max_requests - used)]:
            hdrs = r.get("headers") if isinstance(r.get("headers"), dict) else {}
            status, resp = world.call(r.get("method", "GET"), r.get("path", "/"), hdrs, r.get("body"))
            used += 1
            step.calls.append(
                {
                    "method": str(r.get("method", "GET")).upper(),
                    "path": str(r.get("path", "/")),
                    "headers": hdrs,
                    "body": r.get("body"),
                    "status": status,
                    "response": resp,
                }
            )
        log += f"\n\nYou: {json.dumps(obj)}"
        if step.calls:
            log += "\nResponses:\n" + "\n".join(
                f"{c['method']} {c['path']} -> {c['status']} {json.dumps(c['response'])}" for c in step.calls
            )
        if len(reqs) > len(step.calls):
            log += "\nSome requests were not sent: you have no requests left."
        if _given(obj.get(final_key)):
            final, stop = obj[final_key], "finished"
            break
        if max_usd is not None and usd >= max_usd:
            stop = "budget"
            break
    return final, steps, used, usd, tokens, stop


async def learn(backend: Backend, model: str, world_slug: str, rep: int) -> Session:
    cls = WORLDS[world_slug]
    opening = f"DOCS\n{cls.docs}\n\nPRACTICE TASKS\n" + "\n".join(f"- {t.prompt}" for t in cls.practice)
    final, steps, used, usd, tokens, stop = await _loop(
        backend, model, LEARN_SYSTEM, opening, cls(), LEARN_TURNS, LEARN_REQUESTS, LEARN_USD, "guide"
    )
    guide = final if isinstance(final, str) else json.dumps(final) if final else ""
    return Session(world_slug, model, rep, guide[:GUIDE_CHARS], usd, tokens, used, stop, steps)


async def solve(backend: Backend, model: str, world_slug: str, task: Task, guide: str, clear: bool = False) -> Solve:
    world = WORLDS[world_slug](clear_errors=clear)
    opening = f"DOCS\n{world.docs}\n\n" + (f"GUIDE\n{guide}\n\n" if guide else "") + f"TASK\n{task.prompt}"
    _, steps, used, usd, _, _ = await _loop(
        backend, model, SOLVE_SYSTEM, opening, world, SOLVE_TURNS, SOLVE_REQUESTS, None, "done"
    )
    errors = sum(is_error(c) for s in steps for c in s.calls)
    return Solve(task.id, bool(task.check(world)), usd, used, errors, steps)


async def run_arena(
    backend: Backend,
    models: list[str],
    solver: str,
    worlds: list[str],
    reps: int,
    parallel: int = 4,
    note: Callable[[str], None] = lambda s: None,
    out: str | None = None,
) -> dict:
    """Run every (model, world, rep). With `out`, finished runs are saved as they land and reused on the next call."""
    config = {
        "solver": solver,
        "limits": {
            "learn_turns": LEARN_TURNS,
            "learn_requests": LEARN_REQUESTS,
            "learn_usd": LEARN_USD,
            "solve_turns": SOLVE_TURNS,
            "solve_requests": SOLVE_REQUESTS,
            "guide_chars": GUIDE_CHARS,
        },
    }
    sessions: list[dict] = []
    controls: list[dict] = []
    if out and os.path.exists(out):
        with open(out) as f:
            old = json.load(f)
        if any(old.get(k) != v for k, v in config.items()):
            raise RuntimeError(f"{out} was made with different settings; pick another --out")
        sessions, controls = old["sessions"], old["controls"]
    have = {(s["model"], s["world"], s["rep"]) for s in sessions} | {
        (c["clear"], c["world"], c["rep"]) for c in controls
    }
    calls, runs, down = asyncio.Semaphore(parallel), asyncio.Semaphore(max(1, parallel // 3)), asyncio.Event()
    dropped = 0

    def result() -> dict:
        return {
            **config,
            "models": models,
            "worlds": worlds,
            "reps": reps,
            "dropped": dropped,
            "catalog": {
                w: {
                    "name": c.name,
                    "kind": c.kind,
                    "docs": c.docs,
                    "practice": [t.prompt for t in c.practice],
                    "tasks": {t.id: t.prompt for t in c.heldout},
                }
                for w, c in WORLDS.items()
                if w in worlds
            },
            "sessions": sessions,
            "controls": controls,
        }

    async def gated(model, system, user):
        async with calls:
            if down.is_set():
                raise RuntimeError("backend is down, stopping")
            return await backend(model, system, user)

    async def grade(w, guide, clear=False):
        return list(await asyncio.gather(*(solve(gated, solver, w, t, guide, clear) for t in WORLDS[w].heldout)))

    async def one(who, w, rep):
        nonlocal dropped
        async with runs:
            try:
                if isinstance(who, bool):
                    solves = await grade(w, "", who)
                    controls.append({"world": w, "clear": who, "rep": rep, "solves": [asdict(x) for x in solves]})
                    label = f"no guide, {'clear' if who else 'vague'} errors"
                else:
                    s = await learn(gated, who, w, rep)
                    solves = s.solves = await grade(w, s.guide)
                    sessions.append(asdict(s))
                    label = f"{who} (learned for ${s.usd:.3f}, {s.stop})"
            except RuntimeError as e:
                # An outage drops the whole run. It is counted, and never graded as a model failure.
                down.set()
                dropped += 1
                note(f"dropped: {str(e)[:120]}")
                return
        note(f"{label} {w} #{rep}: {sum(x.passed for x in solves)}/{len(solves)}")
        if out:
            with open(out + ".tmp", "w") as f:
                json.dump(result(), f)
            os.replace(out + ".tmp", out)

    todo = [(who, w, r) for r in range(reps) for w in worlds for who in (False, True, *models)]
    await asyncio.gather(*(one(*t) for t in todo if t not in have))
    return result()
