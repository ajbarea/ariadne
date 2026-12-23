# tools/

Reserved for custom, in-process agent tools (connectors and modality-specific processors); none
live here yet. [ADR-0002](../docs/architecture/decisions/0002-official-mcp-connectors-over-hand-rolled.md)
chose official MCP-server connectors for the graph and relational stores, and the one in-process
tool, `hybrid_search`, ships in the package. All three are in [`src/ariadne/`](../src/ariadne/)
(`graph/`, `relational/`, `unstructured/`).

Per the [SDK reference](../docs/research/claude-agent-sdk-reference.md), prefer
in-process SDK tools for app-specific logic and fast iteration; promote a tool to
an [MCP server](../mcp_servers/) when it should be reusable across projects or
run as a separate process. Each new tool gets a `# research(YYYY-MM):` note in
[`../ROADMAP.md`](../ROADMAP.md).
