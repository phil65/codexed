"""Codex data types."""

from typing import Literal


# Type aliases for Codex types
ApprovalDecision = Literal["accept", "acceptForSession", "decline", "cancel"]
"""Answer to an approval request.

- ``accept``: run it, this once
- ``acceptForSession``: and don't ask again for the same command / files in this session
- ``decline``: don't run it; the turn goes on
- ``cancel``: don't run it, and interrupt the turn

Command approvals also take an ``AcceptWithExecpolicyAmendment`` or an
``ApplyNetworkPolicyAmendment`` (see ``CommandApprovalDecision``).
"""
SkillApprovalDecision = Literal["allow", "deny"]
PermissionGrantScope = Literal["turn", "session"]
ElicitationAction = Literal["accept", "decline", "cancel"]
