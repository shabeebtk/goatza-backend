"""
The connector's tools. Importing this package registers every tool, in the
order `guide` and tools/list show them: the stage 1 core (guide, models,
queries, scripts, the audit log), then the inbox, the place lookup, trials,
the training library, and reports.
"""

from apps.admin_mcp.engine import media  # noqa: F401  (registers the `media` script global)
from apps.admin_mcp.tools import core  # noqa: F401  (guide … get_run)
from apps.admin_mcp.tools import inbox  # noqa: F401  (list_inbox, view_inbox)
from apps.admin_mcp.tools import places  # noqa: F401  (find_place, place_location)
from apps.admin_mcp.tools import trials  # noqa: F401  (post_trials)
from apps.admin_mcp.tools import library  # noqa: F401  (import_training_library)
from apps.admin_mcp.tools import reports  # noqa: F401  (list_reports … export_csv)
from apps.admin_mcp.tools.base import REGISTRY, Caller, ordered_specs, run_tool  # noqa: F401
