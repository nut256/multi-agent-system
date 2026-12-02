"""黑板上用到的枚举与输入模型。"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


class Role(StrEnum):
    ORCHESTRATOR = "orchestrator"
    WORKER = "worker"
    REVIEWER = "reviewer"


class GoalStatus(StrEnum):
    OPEN = "open"  # 等待主 agent 拆分
    PLAN_REVIEW = "plan_review"  # 拆分完成，等待人审批
    ACTIVE = "active"  # 任务执行中
    AWAITING_ACCEPTANCE = "awaiting_acceptance"  # 全部任务完成，等待人确认交付
    ACCEPTED = "accepted"
    CANCELLED = "cancelled"


class TaskStatus(StrEnum):
    DRAFT = "draft"
    BLOCKED = "blocked"
    ASSIGNED = "assigned"
    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"
    REVIEWING = "reviewing"
    REJECTED = "rejected"
    ESCALATED = "escalated"
    DONE = "done"
    CANCELLED = "cancelled"


TERMINAL_TASK_STATUSES = {TaskStatus.DONE, TaskStatus.CANCELLED}


class SubmissionStatus(StrEnum):
    """一次提交（一个固定版本）的调度状态。"""

    PREPARING = "preparing"  # 正在生成提交和快照，不能被领取
    QUEUED = "queued"  # 已发布，等待领取
    REVIEWING = "reviewing"  # 已被某次验收运行领取
    PASSED = "passed"
    REJECTED = "rejected"
    CRITERIA_UNCLEAR = "criteria_unclear"
    SUPERSEDED = "superseded"  # 排队期间被同一任务的更新版本替代
    CANCELLED = "cancelled"
    FAILED = "failed"  # 发布前失败
    LEGACY = "legacy"  # 升级前的旧提交，没有固定快照


ACTIVE_SUBMISSION_STATUSES = {SubmissionStatus.PREPARING, SubmissionStatus.QUEUED, SubmissionStatus.REVIEWING}


class Verdict(StrEnum):
    PASS = "pass"
    REJECT = "reject"
    CRITERIA_UNCLEAR = "criteria_unclear"


class ArtifactIn(BaseModel):
    """执行 agent 提交的一项产出。"""

    kind: str = Field(description="产出类型，如 branch / commit / worktree / file / url / text")
    value: str = Field(description="具体内容：分支名、提交号、路径、链接或文本")
    description: str = Field(default="", description="补充说明")


class CriterionResult(BaseModel):
    """验收 agent 对一条验收标准的检查结果。"""

    criterion: str = Field(description="验收标准原文")
    passed: bool = Field(description="是否通过")
    evidence: str = Field(description="检查方式与证据，如运行了什么命令、看到了什么结果")
