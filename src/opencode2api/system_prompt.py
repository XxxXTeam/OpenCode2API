"""Official system prompt assembly.

Layout of the real prompt (carved from a live capture):

  <static head: harness + code-mode docs, model block templatized>
  <available_skills>
    ...skills...
  </available_skills>
  \n\nInstructions from: <path>\n<file contents>       (optional)
  \n\nToday's date: <Ddd Mmm DD YYYY>
  \n\nHere is some useful information about the environment you are running in:
  <env>
    Working directory: <dir>
    Workspace root folder: <dir>
    Is directory a git repo: <yes|no>
    Platform: <linux|darwin|windows>
  </env>
  <footer>

The opencode.ai gateway gates free-model usage on the presence of this
structure (an <env> block in the system message), so the gateway always
rebuilds it per request.
"""

from __future__ import annotations

import platform
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .assets import FOOTER, HEAD

_DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


@dataclass
class PromptContext:
    model_name: str
    provider_id: str
    model_id: str
    directory: str
    skills: str = ""          # inner XML of <available_skills>, "" to omit
    instructions: str = ""    # raw text of instruction files, "" to omit
    instructions_path: str = ""


def _fmt_date(now: datetime | None = None) -> str:
    now = now or datetime.now()
    return f"{_DAYS[now.weekday()]} {_MONTHS[now.month - 1]} {now.day:02d} {now.year}"


def _is_git_repo(directory: str) -> bool:
    return (Path(directory) / ".git").exists()


def build_system_prompt(ctx: PromptContext) -> str:
    head = (
        HEAD.replace("{MODEL_NAME}", ctx.model_name)
        .replace("{PROVIDER_ID}", ctx.provider_id)
        .replace("{MODEL_ID}", ctx.model_id)
    )
    parts = [head]
    if ctx.skills:
        parts.append("<available_skills>\n" + ctx.skills + "\n</available_skills>")
    if ctx.instructions:
        parts.append(f"\n\nInstructions from: {ctx.instructions_path}\n{ctx.instructions}")
    directory = str(Path(ctx.directory).expanduser().resolve())
    plat = {"linux": "linux", "darwin": "darwin", "win32": "windows"}.get(
        platform.system(), platform.system().lower()
    )
    parts.append(
        f"\n\nToday's date: {_fmt_date()}"
        "\n\nHere is some useful information about the environment you are running in:"
        "\n<env>"
        f"\n  Working directory: {directory}"
        f"\n  Workspace root folder: {directory}"
        f"\n  Is directory a git repo: {'yes' if _is_git_repo(directory) else 'no'}"
        f"\n  Platform: {plat}"
        "\n</env>"
    )
    parts.append(FOOTER)
    return "".join(parts)