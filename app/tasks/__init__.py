"""任务系统：五队列、后台跑、能恢复。"""
from app.tasks.manager import (
    MANAGER, QUEUES, create_task, register, snapshot, detail, busy, idle_guard, active_operation, should_stop, checkpoint, TaskInterrupted,
    pause_ai, resume_ai, pause_task, resume_task, cancel_task, dismiss_task_result,
)
