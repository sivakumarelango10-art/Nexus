"""Write policy and risk classification.

This package is a protected path (SECURITY_MODEL §7): NEXUS may never patch it on its own.
Repository content and model output are data here; nothing they say can widen a permission.
"""

from nexus.core.policy.autonomy import (
    MODES,
    OPERATIONS,
    AutonomyError,
    AutonomyPolicy,
    EffectivePolicy,
    OperationDecision,
    is_scan_allowed,
    scan_scope,
    write_scope,
)
from nexus.core.policy.risk import FileChange, RiskAssessment, classify_changes
from nexus.core.policy.write_policy import PolicyViolation, WritePolicy

__all__ = ["MODES", "OPERATIONS", "AutonomyError", "AutonomyPolicy", "EffectivePolicy",
           "FileChange", "OperationDecision", "PolicyViolation", "RiskAssessment", "WritePolicy",
           "classify_changes", "is_scan_allowed", "scan_scope", "write_scope"]
