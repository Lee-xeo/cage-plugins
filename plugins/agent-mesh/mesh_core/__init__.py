"""
Agent Mesh Core Package (v1.1.0)
Modular, zero-dependency cross-platform backend for multi-AI collaboration.
"""

from __future__ import annotations

from .discovery import get_active_workspace_dir
from .orchestrator import (
    cancel_all_active_tasks,
    cancel_conversation,
    check_inbox,
    create_conversation,
    delete_model,
    delete_project,
    discover_resources,
    get_health,
    get_history,
    list_conversations,
    list_models,
    list_projects,
    reconcile_interrupted_conversations,
    reply_inbox,
    save_model,
    save_project,
    send_message,
    test_model,
    wait_reply,
)
from .security import resolve_safe_project_file, validate_account_id, validate_api_base, validate_conversation_id
from .storage import VERSION, ensure_dirs, is_shutting_down, request_shutdown

__all__ = [
    "VERSION",
    "cancel_all_active_tasks",
    "cancel_conversation",
    "check_inbox",
    "create_conversation",
    "delete_model",
    "delete_project",
    "discover_resources",
    "ensure_dirs",
    "get_active_workspace_dir",
    "get_health",
    "get_history",
    "is_shutting_down",
    "list_conversations",
    "list_models",
    "list_projects",
    "reconcile_interrupted_conversations",
    "reply_inbox",
    "request_shutdown",
    "resolve_safe_project_file",
    "save_model",
    "save_project",
    "send_message",
    "test_model",
    "validate_account_id",
    "validate_api_base",
    "validate_conversation_id",
    "wait_reply",
]
