"""Intake: a short conversation that proposes a course setup (placement, words, topics,
lesson and schedule settings) for Alex to review before anything is written.

- engine.py: the turn loop, probes and the proposal call; no I/O, reusable by a
  Lambda or a page chat.
- placement.py: the binary search over the syllabus; grading.py: deterministic grading.
- proposal.py: the proposal schema; setup.py: course.toml diff and applying it.
- terminal.py and audio.py: the local command-line front end.
"""

from .engine import AgentTurn, IntakeSession, Limits, Probe
from .proposal import Proposal

__all__ = ["AgentTurn", "IntakeSession", "Limits", "Probe", "Proposal"]
