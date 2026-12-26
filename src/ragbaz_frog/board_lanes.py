"""Presentation lanes shared by both storage backends and terminal views."""

LANES = (
    ("idea", "IDEAS", 39),
    ("ready", "READY", 45),
    ("blocked", "BLOCKED", 203),
    ("in_progress", "IN PROGRESS", 208),
    ("review", "REVIEW", 141),
    ("done", "DONE", 78),
    ("cancelled", "CANCELLED", 245),
)


def board_lane(status, unmet, source=None):
    if status == "cancelled":
        return "cancelled"
    if source == "done" or status in {"done", "archived", "abandoned"}:
        return "done"
    if source == "blocked" or status == "blocked" or (unmet and (source is None or status == "todo")):
        return "blocked"
    if status == "review":
        return "review"
    if status == "todo":
        return "ready"
    if source == "in_progress" or status in {"in_progress", "in-progress", "doing", "wip", "active", "started", "published"}:
        return "in_progress"
    return "idea"
