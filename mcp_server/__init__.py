"""MCP server for Notes: lets AI apps (Claude and others) search, read and edit a user's notes.

Runs as its own process (uvicorn mcp_server.app:app) next to gunicorn, sharing the Flask app's models,
service functions and SQLite database.
"""
