"""
Official MCP Server ('codex-team') for Antigravity Coordinator.
Bridges Antigravity MCP tool calls directly to the shared TeamOrchestrator runtime
so both Antigravity Coordinator and the Sidebar Web Panel operate on a single scheduler.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Optional

PROTO_DIR = os.path.dirname(os.path.abspath(__file__))
if PROTO_DIR not in sys.path:
    sys.path.insert(0, PROTO_DIR)

from mcp.server import FastMCP
from team_cli import TeamRuntimeClient

mcp = FastMCP("codex-team")
_client = TeamRuntimeClient(auto_start=True)

try:
    _client.ensure_server_running()
except Exception:
    pass


def _clip_str(val: Any, limit: int = 4000) -> str:
    s = str(val or "")
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n…[已截断，原文共 {len(s)} 字符]"


def _compact_task_for_mcp(task: Any, *, include_chat: bool = True, max_chat: int = 12) -> Any:
    """Project a task object into a clean, bounded MCP response that preserves full conclusions
    while stripping megabytes of redundant raw attempt logs so JSON-RPC frames never overflow."""
    if not isinstance(task, dict):
        return task
    steps_brief = []
    for s in task.get("steps") or []:
        if not isinstance(s, dict):
            continue
        atts = s.get("attempts") or []
        last_att = atts[-1] if atts and isinstance(atts[-1], dict) else {}
        steps_brief.append(
            {
                "step_index": s.get("step_index"),
                "stage_index": s.get("stage_index"),
                "step_type": s.get("step_type"),
                "round_label": s.get("round_label"),
                "title": s.get("title"),
                "member_id": s.get("member_id"),
                "sandbox": s.get("sandbox"),
                "status": s.get("status"),
                "worker_session_id": s.get("worker_session_id"),
                "blocking_reason": s.get("blocking_reason"),
                "attempt_count": len(atts),
                "result_len": len(str(s.get("latest_result_text") or "")),
                "result_preview": _clip_str(s.get("latest_result_text") or "", 600),
                "usage": last_att.get("usage"),
            }
        )
    out: Dict[str, Any] = {
        "id": task.get("id"),
        "title": task.get("title"),
        "status": task.get("status"),
        "execution_mode": task.get("execution_mode") or task.get("dispatch_mode"),
        "project_path": task.get("project_path"),
        "sandbox": task.get("sandbox"),
        "add_dirs": task.get("add_dirs"),
        "blocking_reason": task.get("blocking_reason"),
        "pending_questions": task.get("pending_questions"),
        "context_stats": task.get("context_stats"),
        "steps": steps_brief,
        "summary": _clip_str(task.get("summary") or "", 12000),
        "chat_count": len(task.get("chat_room") or []) if task.get("chat_room") is not None else task.get("chat_count", 0),
        "updated_at": task.get("updated_at"),
    }
    if include_chat and isinstance(task.get("chat_room"), list):
        recent_chat = []
        for cm in task["chat_room"][-max_chat:]:
            if not isinstance(cm, dict):
                continue
            per_lim = 8000 if cm.get("kind") == "deliverable" else 2200
            recent_chat.append(
                {
                    "id": cm.get("id"),
                    "step_index": cm.get("step_index"),
                    "kind": cm.get("kind"),
                    "round_label": cm.get("round_label"),
                    "sender_id": cm.get("sender_id"),
                    "sender_name": cm.get("sender_name"),
                    "to_member_id": cm.get("to_member_id"),
                    "content": _clip_str(cm.get("content") or "", per_lim),
                }
            )
        out["recent_chat"] = recent_chat
    return out


def _compact_state_for_mcp(st: Any) -> Any:
    """Keep `team_status()` compact (< 30 KB) even when team_state.json exceeds 10 MB across 30+ tasks."""
    if not isinstance(st, dict):
        return st
    members_brief: Dict[str, Any] = {}
    for mid, m in (st.get("members") or {}).items():
        if not isinstance(m, dict):
            continue
        members_brief[mid] = {
            "id": m.get("id") or mid,
            "name": m.get("name"),
            "role": m.get("role"),
            "client": m.get("client"),
            "model": m.get("model"),
            "reasoning_effort": m.get("reasoning_effort"),
            "sandbox": m.get("sandbox"),
            "status": m.get("status"),
            "live_activity": m.get("live_activity"),
            "backup_of": m.get("backup_of"),
            "session_id": m.get("session_id"),
        }
    active_id = st.get("active_task_id")
    tasks_raw = list(st.get("tasks") or [])
    tasks_brief = []
    for t in tasks_raw[-15:]:
        if not isinstance(t, dict):
            continue
        if t.get("id") == active_id or t.get("status") in ("running", "queued", "awaiting_user", "needs_ruling"):
            tasks_brief.append(_compact_task_for_mcp(t, include_chat=False))
        else:
            tasks_brief.append(
                {
                    "id": t.get("id"),
                    "title": t.get("title"),
                    "status": t.get("status"),
                    "execution_mode": t.get("execution_mode") or t.get("dispatch_mode"),
                    "project_path": t.get("project_path"),
                    "step_count": len(t.get("steps") or []),
                    "chat_count": t.get("chat_count") if t.get("chat_count") is not None else len(t.get("chat_room") or []),
                    "blocking_reason": t.get("blocking_reason"),
                    "updated_at": t.get("updated_at"),
                }
            )
    return {
        "schema_version": st.get("schema_version"),
        "state_rev": st.get("state_rev"),
        "paused": st.get("paused"),
        "active_task_id": active_id,
        "binding": st.get("binding"),
        "settings": st.get("settings"),
        "members": members_brief,
        "total_tasks": len(tasks_raw),
        "recent_tasks": tasks_brief,
    }


def _fmt(data: Any, *, max_chars: int = 160_000) -> str:
    txt = json.dumps(data, ensure_ascii=False, indent=2)
    if len(txt) > max_chars:
        txt = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(txt) > max_chars:
        txt = txt[: max_chars - 80] + f'\n... [truncated {len(txt)} chars for MCP JSON-RPC frame safety]'
    return txt


@mcp.tool()
def team_status() -> str:
    """获取当前绑定的项目路径、总管会话、全体角色与成员状态、排队及运行中任务列表。"""
    return _fmt(_compact_state_for_mcp(_client.get_state(slim=True)))


@mcp.tool()
def team_list_models(refresh_cli: bool = False) -> str:
    """查询本机官方 Codex CLI 登录状态及实际报告的模型与思考强度可用组合。"""
    return _fmt(_client.get_models(refresh=refresh_cli))


@mcp.tool()
def team_switch_project(project_path: str) -> str:
    """自由切换当前活动项目根目录（校验目录存在并同步切换工作区）。"""
    return _fmt(_client._request("POST", "/api/projects/switch", {"project_path": project_path}))


@mcp.tool()
def team_list_projects() -> str:
    """列出本机自动发现的全部课题/软件项目及最近使用项目。"""
    return _fmt(_client._request("GET", "/api/projects"))


@mcp.tool()
def team_dispatch_task(
    title: str,
    goal: str,
    dispatch_mode: str = "single_member",
    execution_mode: Optional[str] = None,
    target_member_id: str = "codex_author",
    reviewer_member_id: str = "agy_claude_reviewer",
    chief_member_id: Optional[str] = None,
    host_member_id: Optional[str] = None,
    participants_json: str = "[]",
    discussion_rounds: int = 2,
    stages_json: str = "[]",
    project_path: Optional[str] = None,
    sandbox: Optional[str] = None,
    allow_member_writes: Optional[bool] = None,
    add_dirs_json: str = "[]",
    seat_sandboxes_json: str = "{}",
    wait: bool = True,
) -> str:
    """发起协作任务（roundtable/chief_dispatch/custom_dag/single_member/coordinator_auto）。sandbox 留空时自动继承用户在面板中配置的默认沙箱权限 (default_task_sandbox)；可传 read-only / workspace-write / danger-full-access（需用户已在权限中心解锁），并支持 add_dirs_json 跨目录授权与 seat_sandboxes_json 圆桌单席权限覆盖。"""
    participants = json.loads(participants_json) if participants_json.strip() else None
    stages = json.loads(stages_json) if stages_json.strip() else None
    add_dirs = json.loads(add_dirs_json) if add_dirs_json.strip() else None
    seat_sandboxes = json.loads(seat_sandboxes_json) if seat_sandboxes_json.strip() else None
    payload: Dict[str, Any] = {
        "title": title,
        "goal": goal,
        "dispatch_mode": dispatch_mode,
        "execution_mode": execution_mode or dispatch_mode,
        "target_member_id": target_member_id,
        "reviewer_member_id": reviewer_member_id,
        "chief_member_id": chief_member_id,
        "host_member_id": host_member_id,
        "participants": participants or None,
        "discussion_rounds": discussion_rounds,
        "stages": stages or None,
        "project_path": project_path,
    }
    if sandbox is not None:
        payload["sandbox"] = sandbox
    if allow_member_writes is not None:
        payload["allow_member_writes"] = allow_member_writes
    if add_dirs:
        payload["add_dirs"] = add_dirs
    if seat_sandboxes:
        payload["seat_sandboxes"] = seat_sandboxes
    res = _client.create_task(**payload)["task"]
    if wait:
        res = _client.wait_for_task(res["id"])
    return _fmt(_compact_task_for_mcp(res))


@mcp.tool()
def team_interject_chat(
    task_id: str,
    content: str,
    target_member_id: Optional[str] = None,
    trigger_reply: bool = True,
    wait: bool = False,
) -> str:
    """向任务的共享实时群聊 (chat_room) 发送插话或 @指定成员 立即唤醒答复。"""
    res = _client._request(
        "POST",
        "/api/tasks/interject",
        {
            "task_id": task_id,
            "content": content,
            "target_member_id": target_member_id,
            "trigger_reply": trigger_reply,
        },
    )["task"]
    if wait:
        res = _client.wait_for_task(res["id"])
    return _fmt(_compact_task_for_mcp(res))


@mcp.tool()
def team_followup(task_id: str, prompt: str, wait: bool = True) -> str:
    """沿用原工作者官方 Session ID 追加续聊追问（自动拦截跨轮次冲突）。"""
    res = _client._request("POST", "/api/tasks/followup", {"task_id": task_id, "prompt": prompt})["task"]
    if wait:
        res = _client.wait_for_task(res["id"])
    return _fmt(_compact_task_for_mcp(res))


@mcp.tool()
def team_answer_questions(
    task_id: str,
    answers_json: str = "[]",
    custom_note: str = "",
    use_recommended: bool = False,
    wait: bool = True,
) -> str:
    """当任务处于 awaiting_user 状态（AI 提出选项问题）时，提交用户选择并恢复原步骤继续执行。"""
    parsed_ans = json.loads(answers_json) if answers_json.strip() else []
    res = _client._request(
        "POST",
        "/api/tasks/answer",
        {
            "task_id": task_id,
            "answers": parsed_ans,
            "custom_note": custom_note,
            "use_recommended": use_recommended,
        },
    )["task"]
    if wait:
        res = _client.wait_for_task(res["id"])
    return _fmt(_compact_task_for_mcp(res))


@mcp.tool()
def team_submit_ruling(
    task_id: str,
    step_index: int,
    decision: str,
    reason: str,
    repair_instructions: Optional[str] = None,
    wait: bool = True,
) -> str:
    """提交总管裁决：accept(采纳审查退回原作者修复) / reject(驳回审查放行) / defer(暂缓)。"""
    res = _client._request(
        "POST",
        "/api/tasks/ruling",
        {
            "task_id": task_id,
            "step_index": step_index,
            "decision": decision,
            "reason": reason,
            "repair_instructions": repair_instructions,
        },
    )["task"]
    if wait:
        res = _client.wait_for_task(res["id"])
    return _fmt(_compact_task_for_mcp(res))


@mcp.tool()
def team_reassign_step(task_id: str, step_index: int, new_member_id: str, reason: str, wait: bool = True) -> str:
    """将步骤改派给另一名成员，继承任务ID与上下文交接包并创建新尝试。"""
    res = _client._request(
        "POST",
        "/api/tasks/reassign",
        {
            "task_id": task_id,
            "step_index": step_index,
            "new_member_id": new_member_id,
            "reason": reason,
        },
    )["task"]
    if wait:
        res = _client.wait_for_task(res["id"])
    return _fmt(_compact_task_for_mcp(res))


@mcp.tool()
def team_switch_member_config(
    member_id: str,
    name: Optional[str] = None,
    client: Optional[str] = None,
    role: Optional[str] = None,
    model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    sandbox: Optional[str] = None,
    mode: str = "next_round",
    reason: str = "总管调整配置",
) -> str:
    """修改成员显示名称、切换客户端(codex/antigravity)、角色、模型、思考强度与文件沙箱权限(read-only/workspace-write/danger-full-access)；闲置立即生效，运行中支持 next_round 或 abort_now。"""
    return _fmt(
        _client._request(
            "POST",
            "/api/members/switch",
            {
                "id": member_id,
                "name": name,
                "client": client,
                "role": role,
                "model": model,
                "reasoning_effort": reasoning_effort,
                "sandbox": sandbox,
                "mode": mode,
                "reason": reason,
            },
        )
    )


@mcp.tool()
def team_control(action: str, task_id: Optional[str] = None, step_index: Optional[int] = None) -> str:
    """生命周期控制：pause / resume_dispatch / abort / continue。"""
    if action == "pause":
        return _fmt(_client._request("POST", "/api/pause", {"paused": True}))
    if action == "resume_dispatch":
        return _fmt(_client._request("POST", "/api/pause", {"paused": False}))
    if action == "abort":
        return _fmt(_client._request("POST", "/api/tasks/abort", {"task_id": task_id, "step_index": step_index}))
    if action == "continue":
        if not task_id:
            raise ValueError("continue 需要提供 task_id")
        return _fmt(_client._request("POST", "/api/tasks/continue", {"task_id": task_id}))
    raise ValueError(f"不支持的动作: {action}")


if __name__ == "__main__":
    mcp.run()
