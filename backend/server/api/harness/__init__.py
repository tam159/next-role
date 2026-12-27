"""Serves an agent program that isn't a LangGraph graph: a harness.

The program (Claude Agent SDK, Codex, a LangGraph graph of its own...) runs
as a child process of whatever executes the thread's runs, and speaks the
runner protocol (see ``program.py``) through the ``agent_runtime`` package.
That package isn't in this repo: the program's image installs it with the
extra for its SDK. A deployment opts in with
``LANGSERVE_GRAPHS='{"agent": "server.api.harness.graph:graph"}'`` and
``LANGGRAPH_HARNESS_COMMAND``, the program's command line.
"""
