"""The setting that runs `hiring-recon` in the background (pilot, off by default).

A normal subagent runs inside the main agent's `task` call, so the chat waits for
it. With ``CAREER_AGENT_BACKGROUND_RESEARCH=true`` the research subagent is a
graph of its own, `hiring_recon`, which the main agent starts on a separate
thread. The user keeps chatting, and deepagents tells the main agent when the
research ends. The other subagents need its report, and stay in `task` calls.

The graph has to be registered with the agent server too (``LANGSERVE_GRAPHS``).
`docker-compose.yml` does that from the same variable. Where it isn't registered,
the setting is ignored, since every launch would fail.
"""

import json
import logging
import os

from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

#: The subagent that can run in the background, as named in subagents.yaml.
RESEARCH_SUBAGENT = "hiring-recon"

#: Its graph id. The frontend opens the subagent's thread under this name
#: (``frontend/src/app/lib/backgroundTasks.ts``).
RESEARCH_GRAPH_ID = "hiring_recon"

#: Extra procedures for the main agent, loaded after CAREER_AGENT.md.
INSTRUCTIONS_FILE = "BACKGROUND_RESEARCH.md"


class BackgroundSettings(BaseSettings):
    """``CAREER_AGENT_BACKGROUND_RESEARCH``; empty or unset means off."""

    model_config = SettingsConfigDict(
        env_prefix="CAREER_AGENT_",
        env_ignore_empty=True,
        extra="ignore",
    )

    background_research: bool = False


def research_graph_registered() -> bool:
    """Whether the agent server serves the background research graph."""
    try:
        graphs = json.loads(os.environ.get("LANGSERVE_GRAPHS") or "{}")
    except json.JSONDecodeError:
        return False
    return isinstance(graphs, dict) and RESEARCH_GRAPH_ID in graphs


def background_research_enabled() -> bool:
    """Whether the main agent starts its research in the background."""
    if not BackgroundSettings().background_research:
        return False
    if not research_graph_registered():
        logger.warning(
            "CAREER_AGENT_BACKGROUND_RESEARCH is on, but LANGSERVE_GRAPHS has no %r graph: "
            "research runs inside the chat as usual.",
            RESEARCH_GRAPH_ID,
        )
        return False
    return True
