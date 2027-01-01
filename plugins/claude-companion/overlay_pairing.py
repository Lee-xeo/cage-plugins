"""Identify the Claude Desktop window that can display the companion."""
from Xlib import X, Xatom, error

CLAUDE_CLASSES = {"com.anthropic.claude", "claude-desktop", "claude"}


def foreground_client(connection, root, active_atom):
    prop = root.get_full_property(active_atom, Xatom.WINDOW)
    if prop is None or not len(prop.value) or not prop.value[0]:
        return None
    window = connection.create_resource_object("window", int(prop.value[0]))
    try:
        if window.get_attributes().map_state == X.IsViewable:
            classes = {name.lower() for name in window.get_wm_class() or ()}
            if classes & CLAUDE_CLASSES:
                return window
    except error.BadWindow:
        pass
    return None
