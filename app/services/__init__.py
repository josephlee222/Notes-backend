"""Plain functions shared by the Flask routes and the MCP server.

They take a user and arguments, never read `request`, raise APIError on bad input, and commit their own
changes, so both callers get the same permissions, label rules, version snapshots and sync stamps.
"""
