"""Where a panel goes as it opens (ADR 17, ADR 18): its slot (the centre,
or the corner or edge a tool anchors to: kendra under the bar at the top
right), the rectangle an anchored panel takes, and where a centre panel
goes so an anchored one open beside it never covers it. Pure (no GTK, no
sway): app.place_new feeds it sizes from sway. After a panel opens it's an
ordinary window and yours to move; nothing here moves it again.
"""

CENTER = "center"
_ALIASES = {"centre": CENTER, "middle": CENTER, "": CENTER}


def slot_of(anchor=(), override=None):
    """The slot a panel takes: `override` ([plugin.<name>] slot) when set,
    else from its anchor: none is the centre, ("top", "right") is
    "top-right", ("top",) is "top". Opposite edges cancel out."""
    if isinstance(override, str) and override.strip():
        words = override.strip().lower().replace("_", "-").replace(" ", "-").split("-")
        if words in (["center"], ["centre"], ["middle"]):
            return CENTER
        return slot_of(tuple(w for w in words if w))
    edges = {str(e).lower() for e in (anchor or ())}
    v = ("top" if "top" in edges else "bottom" if "bottom" in edges else "") \
        if ("top" in edges) != ("bottom" in edges) else ""
    h = ("left" if "left" in edges else "right" if "right" in edges else "") \
        if ("left" in edges) != ("right" in edges) else ""
    name = "-".join(x for x in (v, h) if x)
    return _ALIASES.get(name, name)


GAP = 12        # px between a centre panel and an edge panel beside it
MIN_WIDTH = 640  # px: a centre panel never gets narrower than this to make room


def edge_rect(slot, size, screen, margins=None):
    """Where an edge/corner panel of `size` (w, h) sits on a `screen`
    (w, h), anchored to its slot's edges with its margins: (x, y, w, h)."""
    (w, h), (sw, sh), m = size, screen, margins or {}
    words = slot.split("-")
    x = m.get("left", 0) if "left" in words else sw - w - m.get("right", 0) if "right" in words else (sw - w) / 2
    y = m.get("top", 0) if "top" in words else sh - h - m.get("bottom", 0) if "bottom" in words else (sh - h) / 2
    return (x, y, w, h)


def _overlaps(a, b):
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def clear_of(screen, size, edges, gap=GAP, min_width=MIN_WIDTH):
    """Where a centre panel of `size` (w, h) goes on a `screen` (w, h) so
    the edge panels shown beside it ([(slot, (x, y, w, h))]) never cover it:
    None while centred clears them all, else (x, y, w): its top-left corner
    and width, centred in the free area left between them (a gap from each),
    narrower only when that area is (never below min_width). y is None when
    it can stay vertically centred."""
    sw, sh = screen
    w, h = size
    home = ((sw - w) / 2, (sh - h) / 2, w, h)
    hits = [(slot, r) for slot, r in edges if _overlaps(home, r)]
    if not hits:
        return None
    left, right, top, bottom = 0, sw, 0, sh
    for slot, (x, y, ew, eh) in hits:
        words = slot.split("-")
        if "right" in words:
            right = min(right, x - gap)
        elif "left" in words:
            left = max(left, x + ew + gap)
        elif "top" in words:
            top = max(top, y + eh + gap)
        elif "bottom" in words:
            bottom = min(bottom, y - gap)
    # The screen's own sides keep the panel's usual gap too.
    left, right = max(left, gap), min(right, sw - gap)
    room = right - left
    nw = int(max(min(w, room), min(min_width, w)))
    x = left + max(0, (room - nw) / 2)
    y = None
    if top > 0 or bottom < sh:
        y = top + max(0, (bottom - top - h) / 2)
    return (int(round(x)), None if y is None else int(round(y)), nw)
