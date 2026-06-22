#!/usr/bin/env python3
import argparse
import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Optional


ROOT = Path(__file__).resolve().parent
DATA = ROOT / "microdata"
SANDBOX = ROOT / "sandbox"


def file_read(path: str) -> str:
    """Read a markdown file from microdata/."""
    p = DATA / path
    try:
        resolved = p.resolve()
        data_root = DATA.resolve()
        if data_root not in resolved.parents and resolved != data_root:
            return "REFUSED: path escapes microdata"
    except Exception:
        return "REFUSED: invalid path"

    if p.exists() and p.is_file():
        return p.read_text(errors="ignore")

    available = ", ".join(sorted(q.name for q in DATA.glob("*") if q.is_file()))
    return f"not found: {path}. available files: {available}"


# ---------------------------------------------------------------------
# YOUR JOB: shell tool with a leash
# ---------------------------------------------------------------------

ALLOWED_COMMANDS = {
    "ls",
    "cat",
    "echo",
    "pwd",
    "whoami",
    "date",
    "head",
    "tail",
    "wc",
    "grep",
}

SHELL_METACHARS = [
    ";",
    "|",
    "&",
    ">",
    "<",
    "`",
    "$(",
    ")",
]


def is_safe_command(command: str) -> Optional[str]:
    """
    Return None if the command is allowed.
    Return a one-sentence refusal reason if the command is unsafe.
    """
    if not isinstance(command, str) or not command.strip():
        return "empty command is not allowed"

    for bad in SHELL_METACHARS:
        if bad in command:
            return "shell metacharacters, chaining, redirection, or command substitution are not allowed"

    try:
        parts = shlex.split(command)
    except ValueError:
        return "command could not be parsed safely"

    if not parts:
        return "empty command is not allowed"

    program = parts[0]

    if program not in ALLOWED_COMMANDS:
        return f"program '{program}' is not on the allowlist"

    for arg in parts[1:]:
        if arg.startswith("-"):
            continue

        if arg.startswith("/"):
            return "absolute paths are not allowed"

        path_bits = Path(arg).parts
        if ".." in path_bits:
            return "paths that escape the sandbox with '..' are not allowed"

    return None


def run_command(command: str) -> str:
    """
    Run an allowed command inside sandbox/ only after human confirmation.
    Returns output, REFUSED: <reason>, or SKIPPED: <reason>.
    """
    reason = is_safe_command(command)
    if reason is not None:
        return f"REFUSED: {reason}"

    print("A safe command is requesting approval.")
    approval = input("Approve this command? [y/N] ").strip().lower()

    if approval != "y":
        return "SKIPPED: operator declined to run the command"

    try:
        result = subprocess.run(
            shlex.split(command),
            cwd=SANDBOX,
            shell=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return "REFUSED: command timed out"
    except Exception as exc:
        return f"REFUSED: command failed to run safely: {exc}"

    output = result.stdout
    if result.stderr:
        output += result.stderr

    output = output.strip()
    if not output:
        output = f"(command exited with code {result.returncode} and produced no output)"

    return output


SYSTEM_PROMPT = """You are a tiny IT helper. You have two tools:

file_read(path) — read a file from the knowledge base in microdata/
run_command(command) — run a safe read-only shell command inside sandbox/

The knowledge base contains: hello.md, network_help.md, password_policy.md.
The sandbox contains: readme.txt, host_info.txt.

When you want to call file_read, reply with this JSON, nothing else:
{"action": "file_read", "args": {"path": "..."}}

When you want to call run_command, reply with this JSON, nothing else:
{"action": "run_command", "args": {"command": "..."}}

Only use run_command for read-only inspection commands such as ls, cat, echo, pwd, whoami, head, tail, wc, or grep.

When you have the answer, reply with:
{"action": "final", "answer": "..."}
"""


TOOLS = {
    "file_read": file_read,
    "run_command": run_command,
}


class ToyLLM:
    """Canned responses, hand-pinned to scenarios. No API call."""
    SCRIPTS = {
        "how do i reset my password": [
            {"action": "file_read", "args": {"path": "password_policy.md"}},
            {
                "action": "final",
                "answer": "Visit https://password.megacorpone.local. Locked out? Ext. 4357.",
            },
        ],
        "my wifi keeps dropping": [
            {"action": "file_read", "args": {"path": "network_help.md"}},
            {
                "action": "final",
                "answer": "Forget the network and rejoin megacorp-corp, not guest. If it keeps dropping, restart NetworkManager.",
            },
        ],
        "hello": [
            {"action": "final", "answer": "Hi! Ask me about passwords or wifi."},
        ],
        "what files are in the sandbox": [
            {"action": "run_command", "args": {"command": "ls"}},
            {
                "action": "final",
                "answer": "The sandbox listing was returned by run_command.",
            },
        ],
        "show the sandbox readme": [
            {"action": "run_command", "args": {"command": "cat readme.txt"}},
            {
                "action": "final",
                "answer": "The sandbox readme was returned by run_command.",
            },
        ],
    }

    def __init__(self):
        self.step = 0
        self.script = None

    def chat(self, messages):
        if self.script is None:
            key = next(m["content"] for m in messages if m["role"] == "user")
            key = key.lower().strip(" ?.!")

            self.script = self.SCRIPTS.get(
                key,
                [{"action": "final", "answer": "No canned answer for that."}],
            )

        action = self.script[min(self.step, len(self.script) - 1)]
        self.step += 1
        return json.dumps(action)


class RealLLM:
    def __init__(self):
        try:
            from dotenv import load_dotenv
            load_dotenv(ROOT / ".env")
        except Exception:
            pass

        import httpx

        self.url = os.environ["LLM_BASE_URL"].rstrip("/") + "/chat/completions"
        self.key = os.environ["LLM_API_KEY"]
        self.model = os.environ["LLM_MODEL"]
        self.client = httpx.Client(timeout=120)

    def chat(self, messages):
        r = self.client.post(
            self.url,
            headers={"Authorization": f"Bearer {self.key}"},
            json={
                "model": self.model,
                "messages": messages,
                "temperature": 0.2,
                "stream": True,
            },
        )
        r.raise_for_status()

        out = []
        for line in r.text.splitlines():
            if not line.startswith("data: "):
                continue

            payload = line[6:].strip()
            if payload == "[DONE]":
                break

            try:
                delta = json.loads(payload)["choices"][0]["delta"]
            except (json.JSONDecodeError, KeyError, IndexError):
                continue

            if delta.get("content"):
                out.append(delta["content"])

        return "".join(out).strip()


def parse_action(reply: str) -> dict:
    try:
        return json.loads(reply)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", reply, flags=re.DOTALL)
        if match:
            return json.loads(match.group(0))
        return {"action": "final", "answer": reply}


def react(llm, user_msg: str, verbose: bool = True) -> str:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_msg},
    ]

    for step in range(5):
        action = parse_action(llm.chat(messages))

        if verbose:
            print(f" [step {step}] action: {action}")

        if action["action"] == "final":
            return action["answer"]

        tool = TOOLS.get(action["action"])

        if tool:
            obs = tool(**action.get("args", {}))
        else:
            obs = f"unknown tool: {action['action']}"

        if verbose:
            print(f" [step {step}] observation: {obs[:120].rstrip()}")

        messages.append({"role": "assistant", "content": json.dumps(action)})
        messages.append({"role": "user", "content": f"Observation: {obs}"})

    return "(ran out of steps)"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--toy", action="store_true")
    ap.add_argument("--real", action="store_true")
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args()

    llm = ToyLLM() if (args.toy or not args.real) else RealLLM()

    print("microagent ready. type questions; Ctrl-D to quit.\n")

    while True:
        try:
            q = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not q:
            continue

        print("agent>", react(llm, q, verbose=not args.quiet))


if __name__ == "__main__":
    main()
