import hashlib
import logging
import os
import re
import shutil
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
from threading import Lock, RLock

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from openai_codex import Codex, Sandbox, SkillInput, TextInput
from pydantic import BaseModel, ConfigDict, Field


logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("wechat_codex")

WORKTOOL_SEND_URL = "https://api.worktool.ymdyes.cn/wework/sendRawMessage"
DEFAULT_ROBOT_ID = os.getenv("WORKTOOL_ROBOT_ID", "")
CODEX_REASONING_EFFORT = os.getenv("CODEX_REASONING_EFFORT", "medium")
CODEX_MODEL = os.getenv("CODEX_MODEL", "gpt-5")
CODEX_MODEL_PROVIDER = os.getenv("CODEX_MODEL_PROVIDER", "openai_compatible")
CODEX_SANDBOX = Sandbox(os.getenv("CODEX_SANDBOX", Sandbox.full_access.value))
CODEX_WORKSPACE_ROOT = os.getenv(
    "CODEX_WORKSPACE_ROOT", os.path.join(os.getcwd(), "workspaces")
)
CODEX_SESSION_DB = os.getenv(
    "CODEX_SESSION_DB", os.path.join(os.getcwd(), "codex_sessions.sqlite3")
)
CODEX_BASE_INSTRUCTIONS = os.getenv("CODEX_BASE_INSTRUCTIONS", "")
CODEX_INSTRUCTIONS_FILE = os.getenv("CODEX_INSTRUCTIONS_FILE", "")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
ACK_MESSAGE = "收到🫡，正在处理。"


class WorkToolCallback(BaseModel):
    model_config = ConfigDict(extra="allow")

    spoken: str = Field(min_length=1)
    rawSpoken: str = ""
    receivedName: str = ""
    groupName: str = ""
    groupRemark: str = ""
    roomType: int
    atMe: bool | str = False
    textType: int
    fileBase64: str | None = None
    messageId: str | None = None

    @property
    def reply_target(self) -> str:
        if self.roomType in (1, 3):
            return self.groupRemark or self.groupName
        return self.receivedName


class PromptUpdate(BaseModel):
    content: str = ""


class SkillImport(BaseModel):
    name: str
    content: str


class SkillUpdate(BaseModel):
    content: str


class SkillState(BaseModel):
    enabled: bool


app = FastAPI(title="WorkTool Codex callback")
_conversation_locks: dict[str, RLock] = {}
_conversation_locks_guard = Lock()


def initialize_session_store() -> None:
    with sqlite3.connect(CODEX_SESSION_DB) as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(codex_sessions)")
        }
        if columns and "robot_id" not in columns:
            connection.execute("ALTER TABLE codex_sessions RENAME TO codex_sessions_legacy")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS codex_sessions (
                robot_id TEXT NOT NULL,
                conversation_key TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (robot_id, conversation_key)
            )
            """
        )
        if columns and "robot_id" not in columns:
            connection.execute(
                """
                INSERT INTO codex_sessions (robot_id, conversation_key, thread_id, updated_at)
                SELECT ?, conversation_key, thread_id, updated_at
                FROM codex_sessions_legacy
                """,
                (DEFAULT_ROBOT_ID,),
            )
            connection.execute("DROP TABLE codex_sessions_legacy")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS robots (
                robot_id TEXT PRIMARY KEY,
                callback_url TEXT NOT NULL,
                workspace_name TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        robot_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(robots)")
        }
        if "workspace_name" not in robot_columns:
            connection.execute("ALTER TABLE robots ADD COLUMN workspace_name TEXT")
        for (robot_id,) in connection.execute(
            "SELECT robot_id FROM robots WHERE workspace_name IS NULL"
        ):
            connection.execute(
                "UPDATE robots SET workspace_name = ? WHERE robot_id = ?",
                (default_workspace_name(robot_id), robot_id),
            )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS robots_workspace_name_idx "
            "ON robots(workspace_name)"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                robot_id TEXT NOT NULL,
                conversation_key TEXT NOT NULL,
                direction TEXT NOT NULL,
                speaker TEXT NOT NULL,
                group_name TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                message_id TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_settings (
                robot_id TEXT NOT NULL,
                conversation_key TEXT NOT NULL,
                instructions TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (robot_id, conversation_key)
            )
            """
        )


def default_workspace_name(robot_id: str) -> str:
    if len(robot_id) <= 12:
        return robot_id
    digest = hashlib.sha256(robot_id.encode()).hexdigest()[:6]
    return f"{robot_id[:8]}-{digest}"


def register_robot(
    robot_id: str, callback_url: str, workspace_name: str | None = None
) -> None:
    if workspace_name and not re.fullmatch(r"[A-Za-z0-9_-]+", workspace_name):
        raise ValueError("workspace name may only contain letters, numbers, _ and -")
    with sqlite3.connect(CODEX_SESSION_DB) as connection:
        existing = connection.execute(
            "SELECT workspace_name FROM robots WHERE robot_id = ?", (robot_id,)
        ).fetchone()
        selected_workspace = workspace_name or (existing[0] if existing else None)
        selected_workspace = selected_workspace or default_workspace_name(robot_id)
        connection.execute(
            """
            INSERT INTO robots (robot_id, callback_url, workspace_name) VALUES (?, ?, ?)
            ON CONFLICT(robot_id) DO UPDATE SET
                callback_url = excluded.callback_url,
                workspace_name = excluded.workspace_name
            """,
            (robot_id, callback_url, selected_workspace),
        )


def is_registered_robot(robot_id: str) -> bool:
    with sqlite3.connect(CODEX_SESSION_DB) as connection:
        row = connection.execute(
            "SELECT 1 FROM robots WHERE robot_id = ?", (robot_id,)
        ).fetchone()
    return row is not None


def get_workspace_name(robot_id: str) -> str:
    with sqlite3.connect(CODEX_SESSION_DB) as connection:
        row = connection.execute(
            "SELECT workspace_name FROM robots WHERE robot_id = ?", (robot_id,)
        ).fetchone()
    return row[0] if row and row[0] else default_workspace_name(robot_id)


def record_message(
    robot_id: str,
    conversation_key: str,
    direction: str,
    speaker: str,
    content: str,
    group_name: str = "",
    message_id: str | None = None,
) -> None:
    with sqlite3.connect(CODEX_SESSION_DB) as connection:
        connection.execute(
            """
            INSERT INTO conversation_messages
                (robot_id, conversation_key, direction, speaker, group_name,
                 content, message_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                robot_id,
                conversation_key,
                direction,
                speaker,
                group_name,
                content,
                message_id,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )


def get_thread_id(robot_id: str, conversation_key: str) -> str | None:
    with sqlite3.connect(CODEX_SESSION_DB) as connection:
        row = connection.execute(
            "SELECT thread_id FROM codex_sessions WHERE robot_id = ? AND conversation_key = ?",
            (robot_id, conversation_key),
        ).fetchone()
    return row[0] if row else None


def save_thread_id(robot_id: str, conversation_key: str, thread_id: str) -> None:
    with sqlite3.connect(CODEX_SESSION_DB) as connection:
        connection.execute(
            """
            INSERT INTO codex_sessions (robot_id, conversation_key, thread_id, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(robot_id, conversation_key) DO UPDATE SET
                thread_id = excluded.thread_id,
                updated_at = CURRENT_TIMESTAMP
            """,
            (robot_id, conversation_key, thread_id),
        )


def conversation_lock(robot_id: str, conversation_key: str) -> RLock:
    lock_key = f"{robot_id}\0{conversation_key}"
    with _conversation_locks_guard:
        return _conversation_locks.setdefault(lock_key, RLock())


initialize_session_store()


def robot_working_directory(robot_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", robot_id):
        raise ValueError("invalid robotId")
    workspace = Path(CODEX_WORKSPACE_ROOT) / get_workspace_name(robot_id)
    workspace.mkdir(parents=True, exist_ok=True)
    return str(workspace)


def codex_base_instructions(robot_id: str, conversation_key: str) -> str | None:
    sections: list[str] = []
    if CODEX_INSTRUCTIONS_FILE:
        with open(CODEX_INSTRUCTIONS_FILE, encoding="utf-8") as instructions_file:
            sections.append(instructions_file.read())
    elif CODEX_BASE_INSTRUCTIONS:
        sections.append(CODEX_BASE_INSTRUCTIONS)
    robot_prompt = Path(robot_working_directory(robot_id)) / "instructions.md"
    if robot_prompt.is_file():
        sections.append(robot_prompt.read_text(encoding="utf-8"))
    with sqlite3.connect(CODEX_SESSION_DB) as connection:
        row = connection.execute(
            """
            SELECT instructions FROM conversation_settings
            WHERE robot_id = ? AND conversation_key = ?
            """,
            (robot_id, conversation_key),
        ).fetchone()
    if row and row[0]:
        sections.append(row[0])
    return "\n\n".join(sections) or None


def conversation_skill_directory(robot_id: str, conversation_key: str) -> Path:
    digest = hashlib.sha256(conversation_key.encode()).hexdigest()[:12]
    return Path(robot_working_directory(robot_id)) / "conversation-skills" / digest


def skill_root_directory(robot_id: str, conversation_key: str | None = None) -> Path:
    if conversation_key is not None:
        return conversation_skill_directory(robot_id, conversation_key)
    return Path(robot_working_directory(robot_id)) / "skills"


def skill_directory(
    robot_id: str, skill_name: str, conversation_key: str | None = None
) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", skill_name):
        raise HTTPException(status_code=400, detail="invalid skill name")
    return skill_root_directory(robot_id, conversation_key) / skill_name


def robot_skill_inputs(
    robot_id: str, conversation_key: str, prompt: str
) -> list[SkillInput | TextInput]:
    workspace = Path(robot_working_directory(robot_id))
    skill_files = [
        *sorted((workspace / "skills").glob("*/SKILL.md")),
        *sorted(conversation_skill_directory(robot_id, conversation_key).glob("*/SKILL.md")),
    ]
    skills = [
        SkillInput(name=skill_file.parent.name, path=str(skill_file))
        for skill_file in skill_files
        if not (skill_file.parent / ".disabled").exists()
    ]
    return [*skills, TextInput(text=prompt)]


def send_worktool_message(robot_id: str, target: str, content: str) -> None:
    if not target:
        raise ValueError("callback does not contain a reply target")

    payload = {
        "socketType": 2,
        "list": [
            {
                "type": 203,
                "titleList": [target],
                "receivedContent": content,
            }
        ],
    }
    response = httpx.post(
        WORKTOOL_SEND_URL,
        params={"robotId": robot_id},
        json=payload,
        timeout=15,
    )
    response.raise_for_status()
    result = response.json()
    if result.get("code") not in (0, 200):
        raise RuntimeError(f"WorkTool send failed: {result.get('message', result)!r}")


def run_codex(robot_id: str, conversation_key: str, prompt: str) -> str:
    with conversation_lock(robot_id, conversation_key):
        with Codex() as client:
            working_directory = robot_working_directory(robot_id)
            base_instructions = codex_base_instructions(robot_id, conversation_key)
            thread_id = get_thread_id(robot_id, conversation_key)
            if thread_id:
                try:
                    thread = client.thread_resume(
                        thread_id,
                        cwd=working_directory,
                        base_instructions=base_instructions,
                        model=CODEX_MODEL,
                        model_provider=CODEX_MODEL_PROVIDER,
                        sandbox=CODEX_SANDBOX,
                    )
                except Exception as error:
                    if "no rollout found for thread id" not in str(error).lower():
                        raise
                    logger.warning(
                        "Thread %s is unavailable in this Codex runtime; starting a new thread",
                        thread_id,
                    )
                    with sqlite3.connect(CODEX_SESSION_DB) as connection:
                        connection.execute(
                            "DELETE FROM codex_sessions WHERE robot_id = ? "
                            "AND conversation_key = ? AND thread_id = ?",
                            (robot_id, conversation_key, thread_id),
                        )
                    thread = client.thread_start(
                        cwd=working_directory,
                        base_instructions=base_instructions,
                        model=CODEX_MODEL,
                        model_provider=CODEX_MODEL_PROVIDER,
                        sandbox=CODEX_SANDBOX,
                        ephemeral=False,
                    )
                    save_thread_id(robot_id, conversation_key, thread.id)
            else:
                thread = client.thread_start(
                    cwd=working_directory,
                    base_instructions=base_instructions,
                    model=CODEX_MODEL,
                    model_provider=CODEX_MODEL_PROVIDER,
                    sandbox=CODEX_SANDBOX,
                    ephemeral=False,
                )
                save_thread_id(robot_id, conversation_key, thread.id)
            result = thread.run(
                robot_skill_inputs(robot_id, conversation_key, prompt),
                effort=CODEX_REASONING_EFFORT,
            )
            return result.final_response or "Codex 没有返回文本结果。"


def process_callback(robot_id: str, callback: WorkToolCallback) -> None:
    target = callback.reply_target
    group_name = callback.groupRemark or callback.groupName
    try:
        record_message(
            robot_id,
            target,
            "outbound",
            "Codex",
            ACK_MESSAGE,
            group_name,
        )
        send_worktool_message(robot_id, target, ACK_MESSAGE)
        answer = run_codex(robot_id, target, callback.spoken)
        record_message(robot_id, target, "outbound", "Codex", answer, group_name)
        send_worktool_message(robot_id, target, answer)
    except Exception:
        logger.exception("Failed to process WorkTool callback messageId=%s", callback.messageId)
        try:
            send_worktool_message(robot_id, target, "处理失败，请稍后重试。")
        except Exception:
            logger.exception("Failed to send error message to WorkTool target=%r", target)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def require_admin(request: Request) -> None:
    if ADMIN_TOKEN and request.headers.get("authorization") != f"Bearer {ADMIN_TOKEN}":
        raise HTTPException(status_code=401, detail="invalid admin token")


@app.get("/admin")
def admin_page() -> FileResponse:
    return FileResponse(Path(__file__).with_name("dashboard.html"))


@app.get("/api/dashboard")
def dashboard_data(request: Request) -> dict[str, list[dict[str, object]]]:
    require_admin(request)
    with sqlite3.connect(CODEX_SESSION_DB) as connection:
        connection.row_factory = sqlite3.Row
        robots = connection.execute(
            "SELECT robot_id, workspace_name FROM robots ORDER BY robot_id"
        ).fetchall()
        robot_items = []
        for robot in robots:
            conversations = connection.execute(
                """
                SELECT s.conversation_key,
                       COALESCE(MAX(m.group_name), s.conversation_key) AS group_name,
                       COALESCE(MAX(m.created_at), s.updated_at) AS last_activity,
                       COUNT(m.id) AS message_count
                FROM codex_sessions s
                LEFT JOIN conversation_messages m
                  ON m.robot_id = s.robot_id
                 AND m.conversation_key = s.conversation_key
                WHERE s.robot_id = ?
                GROUP BY s.conversation_key, s.updated_at
                ORDER BY last_activity DESC
                """,
                (robot["robot_id"],),
            ).fetchall()
            conversation_items = []
            for conversation in conversations:
                summary = connection.execute(
                    """
                    SELECT content FROM conversation_messages
                    WHERE robot_id = ? AND conversation_key = ?
                      AND direction = 'outbound' AND content != ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (robot["robot_id"], conversation["conversation_key"], ACK_MESSAGE),
                ).fetchone()
                conversation_items.append(
                    {
                        "key": conversation["conversation_key"],
                        "group_name": conversation["group_name"] or "单聊",
                        "last_activity": conversation["last_activity"],
                        "message_count": conversation["message_count"],
                        "summary": (summary["content"] if summary else "暂无最终回复")[:180],
                    }
                )
            robot_items.append(
                {
                    "robot_id": robot["robot_id"],
                    "workspace_name": robot["workspace_name"],
                    "workspace_path": str(Path(CODEX_WORKSPACE_ROOT) / robot["workspace_name"]),
                    "conversation_count": len(conversation_items),
                    "conversations": conversation_items,
                }
            )
    return {"robots": robot_items}


@app.get("/api/robots/{robot_id}/prompt")
def get_robot_prompt(
    robot_id: str, request: Request, conversation_key: str | None = None
) -> dict[str, str]:
    require_admin(request)
    if not is_registered_robot(robot_id):
        raise HTTPException(status_code=404, detail="unknown robotId")
    if conversation_key:
        with sqlite3.connect(CODEX_SESSION_DB) as connection:
            row = connection.execute(
                "SELECT instructions FROM conversation_settings "
                "WHERE robot_id = ? AND conversation_key = ?",
                (robot_id, conversation_key),
            ).fetchone()
        return {"content": row[0] if row else ""}
    path = Path(robot_working_directory(robot_id)) / "instructions.md"
    return {"content": path.read_text(encoding="utf-8") if path.exists() else ""}


@app.put("/api/robots/{robot_id}/prompt")
def set_robot_prompt(
    robot_id: str,
    update: PromptUpdate,
    request: Request,
    conversation_key: str | None = None,
) -> dict[str, str]:
    require_admin(request)
    if not is_registered_robot(robot_id):
        raise HTTPException(status_code=404, detail="unknown robotId")
    if conversation_key:
        with sqlite3.connect(CODEX_SESSION_DB) as connection:
            connection.execute(
                """
                INSERT INTO conversation_settings
                    (robot_id, conversation_key, instructions) VALUES (?, ?, ?)
                ON CONFLICT(robot_id, conversation_key) DO UPDATE SET
                    instructions = excluded.instructions
                """,
                (robot_id, conversation_key, update.content),
            )
    else:
        path = Path(robot_working_directory(robot_id)) / "instructions.md"
        path.write_text(update.content, encoding="utf-8")
    return {"status": "saved"}


@app.get("/api/robots/{robot_id}/skills")
def list_robot_skills(
    robot_id: str, request: Request, conversation_key: str | None = None
) -> dict[str, list[dict[str, object]]]:
    require_admin(request)
    if not is_registered_robot(robot_id):
        raise HTTPException(status_code=404, detail="unknown robotId")
    directory = skill_root_directory(robot_id, conversation_key)
    return {
        "skills": [
            {
                "name": path.parent.name,
                "content": path.read_text(encoding="utf-8"),
                "enabled": not (path.parent / ".disabled").exists(),
            }
            for path in sorted(directory.glob("*/SKILL.md"))
        ]
    }


@app.get("/api/conversation")
def conversation_data(
    robot_id: str, conversation_key: str, request: Request
) -> dict[str, object]:
    require_admin(request)
    if not is_registered_robot(robot_id):
        raise HTTPException(status_code=404, detail="unknown robotId")
    with sqlite3.connect(CODEX_SESSION_DB) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT direction, speaker, group_name, content, message_id, created_at
            FROM conversation_messages
            WHERE robot_id = ? AND conversation_key = ?
            ORDER BY id ASC
            """,
            (robot_id, conversation_key),
        ).fetchall()
    return {
        "robot_id": robot_id,
        "conversation_key": conversation_key,
        "messages": [dict(row) for row in rows],
    }


@app.post("/api/robots/{robot_id}/skills")
def import_robot_skill(
    robot_id: str,
    skill: SkillImport,
    request: Request,
    conversation_key: str | None = None,
) -> dict[str, str]:
    require_admin(request)
    if not is_registered_robot(robot_id):
        raise HTTPException(status_code=404, detail="unknown robotId")
    directory = skill_directory(robot_id, skill.name, conversation_key)
    skill_path = directory / "SKILL.md"
    if skill_path.exists():
        raise HTTPException(status_code=409, detail="skill already exists")
    skill_path.parent.mkdir(parents=True, exist_ok=True)
    skill_path.write_text(skill.content, encoding="utf-8")
    return {"status": "created", "name": skill.name}


@app.put("/api/robots/{robot_id}/skills/{skill_name}")
def update_robot_skill(
    robot_id: str,
    skill_name: str,
    update: SkillUpdate,
    request: Request,
    conversation_key: str | None = None,
) -> dict[str, str]:
    require_admin(request)
    if not is_registered_robot(robot_id):
        raise HTTPException(status_code=404, detail="unknown robotId")
    skill_path = skill_directory(robot_id, skill_name, conversation_key) / "SKILL.md"
    if not skill_path.is_file():
        raise HTTPException(status_code=404, detail="skill not found")
    skill_path.write_text(update.content, encoding="utf-8")
    return {"status": "saved", "name": skill_name}


@app.patch("/api/robots/{robot_id}/skills/{skill_name}")
def set_robot_skill_state(
    robot_id: str,
    skill_name: str,
    state: SkillState,
    request: Request,
    conversation_key: str | None = None,
) -> dict[str, str | bool]:
    require_admin(request)
    if not is_registered_robot(robot_id):
        raise HTTPException(status_code=404, detail="unknown robotId")
    directory = skill_directory(robot_id, skill_name, conversation_key)
    if not (directory / "SKILL.md").is_file():
        raise HTTPException(status_code=404, detail="skill not found")
    disabled_marker = directory / ".disabled"
    if state.enabled:
        disabled_marker.unlink(missing_ok=True)
    else:
        disabled_marker.touch()
    return {"status": "saved", "name": skill_name, "enabled": state.enabled}


@app.delete("/api/robots/{robot_id}/skills/{skill_name}")
def delete_robot_skill(
    robot_id: str,
    skill_name: str,
    request: Request,
    conversation_key: str | None = None,
) -> dict[str, str]:
    require_admin(request)
    if not is_registered_robot(robot_id):
        raise HTTPException(status_code=404, detail="unknown robotId")
    directory = skill_directory(robot_id, skill_name, conversation_key)
    if not (directory / "SKILL.md").is_file():
        raise HTTPException(status_code=404, detail="skill not found")
    shutil.rmtree(directory)
    return {"status": "deleted", "name": skill_name}


def accept_callback(
    robot_id: str, callback: WorkToolCallback, background_tasks: BackgroundTasks
) -> dict[str, str | int]:
    if not is_registered_robot(robot_id):
        return {"code": -1, "message": "unknown robotId"}
    record_message(
        robot_id,
        callback.reply_target,
        "inbound",
        callback.receivedName or "用户",
        callback.spoken,
        callback.groupRemark or callback.groupName,
        callback.messageId,
    )
    background_tasks.add_task(process_callback, robot_id, callback)
    return {"code": 0, "message": "success"}


@app.post("/worktool/callback/{robot_id}")
def robot_callback(
    robot_id: str, callback: WorkToolCallback, background_tasks: BackgroundTasks
) -> dict[str, str | int]:
    return accept_callback(robot_id, callback, background_tasks)


@app.post("/worktool/callback")
def legacy_callback(
    callback: WorkToolCallback, background_tasks: BackgroundTasks
) -> dict[str, str | int]:
    return accept_callback(DEFAULT_ROBOT_ID, callback, background_tasks)
