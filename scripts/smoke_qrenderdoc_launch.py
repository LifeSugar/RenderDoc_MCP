"""Launch one short-lived executable through the real qrenderdoc bridge."""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import replace
from pathlib import Path

from renderdoc_mcp.backends.factory import create_backend
from renderdoc_mcp.config import Settings
from renderdoc_mcp.service import RenderDocService


async def smoke(executable: Path, arguments: list[str]) -> dict[str, object]:
    executable = await asyncio.to_thread(executable.resolve, strict=True)
    settings = replace(
        Settings.from_env(),
        backend="qrenderdoc",
        allowed_executable_roots=(executable.parent,),
        max_sessions=1,
    )
    service = RenderDocService(settings, create_backend(settings))
    health = await service.health()
    launched = await service.launch_program(
        str(executable),
        arguments=arguments,
        raw_working_directory=str(executable.parent),
    )
    return {"health": health, "launch": launched}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("executable", type=Path)
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    print(
        json.dumps(
            asyncio.run(smoke(args.executable, args.arguments)),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
