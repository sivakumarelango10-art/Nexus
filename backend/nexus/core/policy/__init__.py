"""Write policy and risk classification.

This package is a protected path (SECURITY_MODEL §7): NEXUS may never patch it on its own.
Repository content and model output are data here; nothing they say can widen a permission.
"""

from nexus.core.policy.risk import FileChange, RiskAssessment, classify_changes
from nexus.core.policy.write_policy import PolicyViolation, WritePolicy

__all__ = ["FileChange", "PolicyViolation", "RiskAssessment", "WritePolicy", "classify_changes"]
