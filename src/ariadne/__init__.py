"""Ariadne — a sensemaking harness for nonatomic entities.

An agentic analytic interface (built on the Claude Agent SDK) that orchestrates
specialized tools across heterogeneous, multimodal data sources to reason about
entities embedded in organizational hierarchies.

Entry points: ``ariadne.cli`` (the ``ariadne`` command) and ``ariadne.mcp_server``
(the ``ariadne-sensemaking`` MCP server). The research behind the design is in
``docs/research/``; the decisions are in ``docs/architecture/decisions/``.
"""

from importlib.metadata import version

__version__ = version("ariadne-sensemaking")
