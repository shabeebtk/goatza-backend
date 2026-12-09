"""
The connector's engine: SQL guards, read-only queries, scripts with
preview -> commit, the side-effect recorder, and the audit log. Nothing here
knows about MCP; the tools (apps/admin_mcp/tools/) call into it.
"""
