"""Serves an agent program that isn't a LangGraph graph: a harness.

The program (Claude Agent SDK, Codex, a LangGraph graph of its own...) runs
as a child process of whatever executes the thread's runs, and speaks the
runner protocol (``deployment-runtime/PROTOCOL.md``) through the runtime in
``deployment-runtime`` (``agent_runtime``), which the program's image
installs with the extra for its SDK. A deployment opts in with
``LANGSERVE_GRAPHS='{"agent": "server.api.harness.graph:graph"}'`` and
``LANGGRAPH_HARNESS_COMMAND``, the program's command line.
"""
