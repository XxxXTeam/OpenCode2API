"""Stability test: multi-turn conversation through the gateway.

Usage: uv run python scripts/stability.py [turns] [stream]
"""

from __future__ import annotations

import sys

from openai import OpenAI
from openai.types.chat import ChatCompletionMessageParam

MODEL = "deepseek-v4.1-flash-free"
QUESTIONS = [
    "My name is Maple. Reply with just: ok",
    "What is my name? One word.",
    "2 + 2? One digit.",
    "Name a color. One word.",
    "What was the previous color you named? One word.",
    "Count from 1 to 5, comma separated.",
    "What was the third number I asked about counting? One digit.",
    "Reply with the word: stable",
    "Spell backwards: stable",
    "Say done. One word.",
]


def main() -> None:
    turns = int(sys.argv[1]) if len(sys.argv) > 1 else len(QUESTIONS)
    stream = len(sys.argv) > 2 and sys.argv[2] == "stream"
    client = OpenAI(base_url="http://localhost:8310/v1", api_key="x")
    hist: list[ChatCompletionMessageParam] = []
    ok = 0
    for i, q in enumerate(QUESTIONS[:turns]):
        hist.append({"role": "user", "content": q})
        ans = ""
        if stream:
            r = client.chat.completions.create(model=MODEL, messages=hist, stream=True)
            for chunk in r:
                if chunk.choices and chunk.choices[0].delta.content:
                    ans += chunk.choices[0].delta.content
        else:
            msg = client.chat.completions.create(model=MODEL, messages=hist).choices[0].message
            ans = msg.content or ""
        hist.append({"role": "assistant", "content": ans})
        status = "ok" if ans.strip() else "EMPTY"
        ok += bool(ans.strip())
        print(f"[{i + 1}/{turns}] {status} Q={q[:48]!r} A={ans[:60]!r}", flush=True)
    print(f"\n{ok}/{turns} non-empty responses")
    sys.exit(0 if ok == min(turns, len(QUESTIONS)) else 1)


if __name__ == "__main__":
    main()
