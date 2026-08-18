import argparse
import os
import re
from urllib.parse import quote

import httpx

from app import register_robot


WORKTOOL_BIND_URL = "https://api.worktool.ymdyes.cn/robot/robotInfo/update"


def bind_robot(
    robot_id: str, public_base_url: str, workspace_name: str | None = None
) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", robot_id):
        raise ValueError("robotId may only contain letters, numbers, _ and -")
    callback_url = (
        f"{public_base_url.rstrip('/')}/worktool/callback/{quote(robot_id, safe='')}"
    )

    # WorkTool validates the callback during binding, so register it locally first.
    register_robot(robot_id, callback_url, workspace_name)
    response = httpx.post(
        WORKTOOL_BIND_URL,
        params={"robotId": robot_id},
        json={"openCallback": 1, "replyAll": "1", "callbackUrl": callback_url},
        timeout=20,
    )
    response.raise_for_status()
    result = response.json()
    if result.get("code") not in (0, 200):
        raise RuntimeError(f"WorkTool bind failed: {result!r}")
    return callback_url


def main() -> None:
    parser = argparse.ArgumentParser(description="Register and bind a WorkTool robot")
    parser.add_argument("robot_id")
    parser.add_argument(
        "--workspace",
        help="Short unique workspace name, for example robot-a",
    )
    parser.add_argument(
        "--public-base-url",
        default=os.getenv("PUBLIC_BASE_URL"),
        required=os.getenv("PUBLIC_BASE_URL") is None,
    )
    args = parser.parse_args()
    print(bind_robot(args.robot_id, args.public_base_url, args.workspace))


if __name__ == "__main__":
    main()
