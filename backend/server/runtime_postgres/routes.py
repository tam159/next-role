"""The Postgres edition adds no internal routes.

`server/api/runtime/routes.py` is deliberately not re-exported: those are the
dev server's deploy endpoints.
"""

get_internal_routes = None
