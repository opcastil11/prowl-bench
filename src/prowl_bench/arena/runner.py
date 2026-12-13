"""Learn on a budget, hand over a guide, grade a fresh agent on held-out tasks."""

from __future__ import annotations

import asyncio
import json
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


async def claude_cli(model: str, system: str, user: str) -> tuple[str, float]:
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
                return data["result"], float(data["total_cost_usd"]), _prompt_tokens(system, user) + out_tok
            last = str(data.get("result"))[:300]
        except (asyncio.TimeoutError, json.JSONDecodeError) as e:
            if proc.returncode is None:
                proc.kill()
            last = repr(e)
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
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env={**os.environ, **(env or {})},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), timeout=300)
            text, usd, out_tok = parse_out(out.decode(errors="replace"))
            if text.strip():
                return text, usd, _prompt_tokens(system, user) + out_tok
            last = (err.decode(errors="replace") or out.decode(errors="replace"))[-300:]
        except (asyncio.TimeoutError, ValueError) as e:
            if proc.returncode is None:
                proc.kill()
            last = repr(e)
        finally:
            shutil.rmtree(cwd, ignore_errors=True)
        await asyncio.sleep(5 * 2**attempt)
    raise RuntimeError(f"backend failed for {model}: {last}")


def _codex_out(raw: str) -> tuple[str, float, int]:
    text, tok = "", 0
    for line in raw.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
            text = ev["item"].get("text") or ""
        if ev.get("type") == "turn.completed":
            u = ev.get("usage") or {}
            tok += int(u.get("output_tokens") or 0) + int(u.get("reasoning_output_tokens") or 0)
    return text, 0.0, tok  # a ChatGPT-account login reports no price


def _opencode_out(raw: str) -> tuple[str, float, int]:
    text, usd, tok = [], 0.0, 0
    for line in raw.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        part = ev.get("part") or {}
        if ev.get("type") == "text":
            text.append(part.get("text") or "")
        if ev.get("type") == "step_finish":
            t = part.get("tokens") or {}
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
    i = text.find("{")
    if i < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[i:])
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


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
        sc = obj.get("score")
        sc = max(0, min(100, int(sc))) if isinstance(sc, (int, float)) and not isinstance(sc, bool) else None
        step = Step(str(obj.get("think") or "")[:300], [], cost, tok, sc)
        steps.append(step)
        reqs = [r for r in (obj.get("requests") or []) if isinstance(r, dict)][:4]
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
        if obj.get(final_key):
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
