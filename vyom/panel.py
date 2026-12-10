"""The window every plugin shows in: a centered layer-shell panel with a
search bar (mode pill, query, an optional widget), a list or grid of
results, an optional preview pane, and a footer of key hints.

Keys (all panels): type to search, Up/Down (or Ctrl+J/K) move, Page
Up/Down jump, Enter activates, Shift/Ctrl+Enter are a row's other actions
(the plugin says which in its hints), Esc closes. A tool's tabs (its main
kinds: Calculate and Convert, Networks and Hotspot) switch with Tab /
Shift+Tab, Ctrl+1..9 and Ctrl+H / Ctrl+L, the same in every tool.

A tool with `modal = True` has vim keys instead (modal.py, ADR 0008):
NORMAL and INSERT modes, Space as the leader, ? help. Space never presses
a focused button on a card, modal or not.
"""
import copy
import logging
import os
import re
import threading

from gi.repository import Gdk, Gio, GLib, Graphene, Gsk, Gtk, Gtk4LayerShell as LayerShell, Pango

from . import util
from .modal import Modal
from .plugin import Row, Section

log = logging.getLogger("vyom")

# keybind: Vyom/every panel | Up / Down | Move to the previous / next result
# keybind: Vyom/every panel | Ctrl+K / Ctrl+J | Move to the previous / next result
# keybind: Vyom/every panel | Page Up / Page Down | Jump a page of results
# keybind: Vyom/every panel | Enter | Open or run the selected result
# keybind: Vyom/every panel | Tab / Shift+Tab | Switch to the next / previous tab (tools with tabs; wraps around)
# keybind: Vyom/every panel | Ctrl+H / Ctrl+L | Switch to the previous / next tab (tools with tabs; in a grid like the emoji picker they move left / right)
# keybind: Vyom/every panel | Ctrl+1..9 | Switch to the first..ninth tab (Ctrl+0: the tenth; its tooltip says which)
# keybind: Vyom/every panel | F11 | Toggle fullscreen (each tool remembers it)
# keybind: Vyom/every panel | Esc | Close the panel (only the one with the keyboard; others stay open)

RELEASE_AFTER = 600   # seconds a rarely used hidden panel keeps its surface (ADR 11)
FULL_GAP = 14   # fullscreen: the gap left at each edge of the screen, in pixels
KEY_MODES = {"exclusive": LayerShell.KeyboardMode.EXCLUSIVE, "none": LayerShell.KeyboardMode.NONE}

MODS = {"shift": Gdk.ModifierType.SHIFT_MASK, "ctrl": Gdk.ModifierType.CONTROL_MASK,
        "alt": Gdk.ModifierType.ALT_MASK}


def mods_of(state):
    return {name for name, mask in MODS.items() if state & mask}


def label(text, *classes, markup=False, **kw):
    w = Gtk.Label(**kw)
    if markup:
        w.set_markup(text)
    else:
        w.set_label(text)
    for c in classes:
        w.add_css_class(c)
    return w


def icon_widget(icon, size=18):
    """A Nerd Font glyph, a Gio.Icon, or an image file, as a widget."""
    if isinstance(icon, Gio.Icon):
        img = Gtk.Image.new_from_gicon(icon)
        img.set_pixel_size(size + 10)
        return img
    if isinstance(icon, str) and icon.startswith("/") and os.path.exists(icon):
        pic = Gtk.Picture.new_for_filename(icon)
        pic.set_content_fit(Gtk.ContentFit.COVER)
        pic.set_size_request(size + 14, size + 14)
        return pic
    return label(icon or "", "glyph")


def pill_icon(icon):
    """The mode pill's icon: a Nerd Font glyph, or a tool's own picture (a
    Gio.Icon or an image path, drawn as a vector at the glyph's size) when no
    glyph says it, such as Kīrti's conch."""
    if isinstance(icon, Gio.Icon) or (isinstance(icon, str) and icon.startswith("/") and os.path.exists(icon)):
        img = Gtk.Image.new_from_gicon(icon if isinstance(icon, Gio.Icon) else Gio.FileIcon.new(Gio.File.new_for_path(icon)))
        img.set_pixel_size(17)
        img.add_css_class("glyph-img")
        return img
    return label(icon or "", "glyph")


def warm_icons(icons, sizes=(28,)):
    """Loads Gio.Icons into GTK's icon cache at the pixel sizes a panel
    shows them (icon_widget(icon, 18) is 28 px), drawing each once off
    screen, so the first opening doesn't wait for SVGs to render. For a
    tool's prewarm()."""
    display = Gdk.Display.get_default()
    if display is None:
        return
    theme = Gtk.IconTheme.get_for_display(display)
    monitors = display.get_monitors()
    scale = max([monitors.get_item(i).get_scale_factor() for i in range(monitors.get_n_items())] or [1])
    snap = Gtk.Snapshot()
    for icon in icons:
        if not isinstance(icon, Gio.Icon):
            continue
        for size in sizes:
            paintable = theme.lookup_by_gicon(icon, size, scale, Gtk.TextDirection.NONE, 0)
            paintable.snapshot(snap, size, size)


# Key cap colours (Pango can't read CSS colours): the theme's surface0 and
# subtext1, set by the app from the loaded stylesheets (a theme's
# @define-color), Catppuccin Mocha's until then.
KEYCAP = {"bg": "#313244", "fg": "#bac2de", "dim": "#7f849c"}


def set_keycap_colours(css_text):
    """Takes the last @define-color of surface0 / subtext1 / overlay1 in the
    loaded CSS (a theme loads after the defaults, so it wins)."""
    for name, key in (("surface0", "bg"), ("subtext1", "fg"), ("overlay1", "dim")):
        found = re.findall(rf"@define-color\s+{name}\s+(#[0-9a-fA-F]{{6}})\s*;", css_text)
        if found:
            KEYCAP[key] = found[-1]


def keycap_markup(keys):
    """'Ctrl+Enter' as a key cap (Pango), for footers and hints."""
    return (f"<span background='{KEYCAP['bg']}' foreground='{KEYCAP['fg']}' font_family='JetBrainsMono Nerd Font'> "
            + GLib.markup_escape_text(keys) + " </span>")


def hint_label(keys, what):
    """A footer hint: the keys as a key cap, then what they do. The cap is
    its own label so it has round corners (.keycap); a Pango background, as
    keycap_markup draws, can only be a square box."""
    box = Gtk.Box(spacing=5, valign=Gtk.Align.CENTER)
    box.add_css_class("hint")
    box.append(label(keys, "keycap", "hint-cap"))
    box.append(label(what, "hint-what"))
    return box


class HintRow(Gtk.Widget):
    """The footer's keys in a row that never widens the panel and never cuts
    a hint in half: hints that don't fit are left out whole, from the end."""
    __gtype_name__ = "VyomHintRow"

    def __init__(self, spacing=16):
        super().__init__()
        self.spacing = spacing

    def append(self, child):
        child.set_parent(self)

    def remove(self, child):
        child.unparent()

    def kids(self):
        c = self.get_first_child()
        while c is not None:
            yield c
            c = c.get_next_sibling()

    def do_measure(self, orientation, for_size):
        kids = [c for c in self.kids() if c.get_visible()]
        if orientation == Gtk.Orientation.HORIZONTAL:
            # 0 and 0: the hints never ask for width (a natural width would
            # grow a card's window to fit every hint); the panel's own width
            # decides, and the hints that don't fit are left out whole.
            return 0, 0, -1, -1
        sizes = [c.measure(orientation, -1) for c in kids] or [(0, 0, -1, -1)]
        return max(m[0] for m in sizes), max(m[1] for m in sizes), -1, -1

    def do_size_allocate(self, width, height, baseline):
        x, fits = 0, True
        for c in self.kids():
            if not c.get_visible():
                continue
            w = c.measure(Gtk.Orientation.HORIZONTAL, -1)[1]
            fits = fits and x + w <= width
            c.set_child_visible(fits)
            if fits:
                c.allocate(w, height, -1, Gsk.Transform().translate(Graphene.Point().init(x, 0)))
                x += w + self.spacing

    def do_dispose(self):
        while (c := self.get_first_child()) is not None:
            c.unparent()


def tile(icon, color, size=18, cls="tile"):
    box = Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
    box.add_css_class(cls)
    box.add_css_class(f"c-{color}")
    w = icon_widget(icon, size)
    w.set_halign(Gtk.Align.CENTER)
    w.set_valign(Gtk.Align.CENTER)
    w.set_hexpand(True)
    box.append(w)
    # The icon's hexpand would otherwise spread to the tile itself, which
    # then takes a share of the row's spare width and drifts right.
    box.set_hexpand(False)
    return box


def row_widget(row):
    box = Gtk.Box(spacing=12)
    box.add_css_class("row")
    if row.dim:
        box.add_css_class("dim")
    box.append(tile(row.icon, row.color))
    text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, hexpand=True)
    title = Gtk.Box(spacing=8)
    t = label(row.title, "row-title", markup=row.markup, xalign=0, ellipsize=Pango.EllipsizeMode.END)
    t.set_hexpand(False)
    title.append(t)
    if row.badge:
        b = label(row.badge, "badge", f"c-{row.badge_color or row.color}")
        b.set_valign(Gtk.Align.CENTER)
        title.append(b)
    text.append(title)
    if row.subtitle:
        text.append(label(row.subtitle, "row-sub", markup=row.markup, xalign=0,
                          ellipsize=Pango.EllipsizeMode.END))
    box.append(text)
    for c in row.chips or ():
        text_, color = (c, "gray") if isinstance(c, str) else (c[0], c[1])
        ch = label(text_, "chip", f"c-{color}", valign=Gtk.Align.CENTER)
        box.append(ch)
    if row.level >= 0:
        from .ui import bars
        lv = Gtk.Box(spacing=7, valign=Gtk.Align.CENTER)
        lv.add_css_class("level")
        lv.add_css_class(f"c-{row.level_color or 'gray'}")
        lv.append(bars(row.level, row.level_color or "gray"))
        if row.level_text:
            lv.append(label(row.level_text, "level-text"))
        box.append(lv)
    if row.meta:
        m = label(row.meta, "row-meta", markup=row.markup, valign=Gtk.Align.CENTER)
        if row.meta_color:
            m.add_css_class(f"t-{row.meta_color}")
        box.append(m)
    return box


class Panel(Gtk.ApplicationWindow):
    def __init__(self, app, plugin):
        super().__init__(application=app, title=f"Vyom {plugin.title}")
        self.app, self.plugin = app, plugin
        plugin.panel = self
        self.add_css_class("vyom")
        LayerShell.init_for_window(self)
        LayerShell.set_namespace(self, "vyom")
        LayerShell.set_layer(self, LayerShell.Layer.OVERLAY)
        # Keys (ADR 17): exclusive for the panel with the keyboard (sway
        # gives it the keyboard), none for other panels shown (a click on
        # one gives it the keyboard: app.panel_pressed).
        LayerShell.set_keyboard_mode(self, LayerShell.KeyboardMode.NONE)
        self.keys = "none"
        self.parked = False      # hidden but open: its workspace is away or a panel covers it
        self.output = None       # the Gdk.Monitor it shows on (None: the compositor picks)
        # Centered, unless the tool anchors itself (kendra: top right, under
        # the bar) or the config gives a distance from the top.
        edges = {"top": LayerShell.Edge.TOP, "right": LayerShell.Edge.RIGHT,
                 "bottom": LayerShell.Edge.BOTTOM, "left": LayerShell.Edge.LEFT}
        anchor = list(getattr(plugin, "anchor", ()) or ())
        margins = dict(getattr(plugin, "margins", {}) or {})
        if plugin.conf.get("top") is not None:
            anchor.append("top")
            margins["top"] = plugin.conf["top"]
        self.anchored = bool(anchor)
        self.edges, self.home_anchor, self.home_margins = edges, anchor, margins
        self.full = False
        self.clear = None        # (x, y|None, width): moved and maybe narrowed to clear an edge panel (ADR 17)
        self.place()

        self.items = []        # selectable (Row, widget) in order
        self.sel = -1
        self.gen = 0           # search generation: stale results are dropped
        self.pending = None
        self.live_id = None
        self.release_id = 0    # release_soon's timer
        self.preview_box = None
        self.preview_scroll = None   # the preview column (Space u p hides it)
        self.strip_holder = None
        self.searching = False   # a search is on its way (keys that move wait for it)
        self.in_flight = False   # search() is running in its thread
        self.queued = False      # keystrokes came while it ran: one more search after it
        self.shown = None        # copies of the rows on screen (show_results keeps them if unchanged)
        self.built = 0           # how many of them have widgets yet
        self.pending_rows = []   # the results, the first `built` of them with widgets
        self.tab_buttons = {}    # tab key -> its button (build_tabs)
        # Vim keys: every panel can ask (confirm) and show overlays; a modal
        # tool's keys all go through it.
        self.vim = Modal(self)
        self.modal = self.vim if plugin.modal else None

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, vexpand=True)
        root.add_css_class("vyom-panel")
        root.add_css_class(f"plugin-{plugin.name}")
        w, h, pw = self.sizes()
        root.set_size_request(w, -1)
        self.root = root
        self.base_width = w

        if plugin.layout == "card":
            root.add_css_class("layout-card")
            if plugin.tabs:   # a card with tabs gets the same tab bar as every tool
                root.append(self.build_card_top())
            self.card_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, vexpand=True)
            root.append(self.card_holder)
            if plugin.height < 400:   # a small card: the strip grows the panel instead of floating over it
                self.vim.which.set_margin_bottom(8)
                self.vim.which.set_margin_top(4)
                root.append(self.vim.which)
            if self.modal is not None:   # a modal card gets the panel's footer (mode, keys, status)
                root.append(self.build_foot())
        else:
            root.append(self.build_top())
            body = Gtk.Box(vexpand=True)
            body.set_size_request(-1, max(200, h - 110))  # minus the bar and footer
            # The list column: the tool's status strip (build_strip) over the results.
            column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            self.strip_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            self.strip_holder.add_css_class("strip-holder")
            column.append(self.strip_holder)
            column.append(self.build_results())
            # A tool's side rail (bhava's categories): Plugin.build_rail().
            rail = plugin.build_rail()
            if rail is not None:
                rail.set_hexpand(False)
                body.append(rail)
            body.append(column)
            if plugin.preview:
                # A fixed-width column: wrapped text in it must not grow it.
                pscroll = Gtk.ScrolledWindow(hexpand=False)
                pscroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
                pscroll.set_propagate_natural_width(False)
                pscroll.set_size_request(pw, -1)
                pscroll.add_css_class("preview")
                self.preview_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
                self.preview_box.add_css_class("preview-inner")
                pscroll.set_child(self.preview_box)
                self.preview_scroll = pscroll
                body.append(pscroll)
            root.append(body)
            root.append(self.build_foot())
        over = Gtk.Overlay()   # the which-key strip, help, palette and confirm float over the panel
        over.set_child(root)
        if self.vim.which.get_parent() is None:
            over.add_overlay(self.vim.which)
        if self.vim.dialog.get_parent() is None:
            over.add_overlay(self.vim.dialog)
        self.set_child(over)

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.on_key)
        self.add_controller(keys)
        self.connect("close-request", lambda *_: (self.close_me(), True)[1])
        # Who has the keyboard (ADR 17): a click on this panel takes it,
        # losing it may mean a window was clicked.
        press = Gtk.GestureClick(button=0)
        press.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        press.connect("pressed", lambda *_: hasattr(app, "panel_pressed") and app.panel_pressed(self))
        self.add_controller(press)
        self.connect("notify::is-active", lambda *_: hasattr(app, "panel_active") and app.panel_active(self))

        # The pointer says what's clickable: a hand over buttons, switches,
        # tabs and rows that open; a text beam over text boxes. GTK leaves it
        # an arrow everywhere, and CSS can't set it.
        self.pointer = None
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self.on_motion)
        motion.connect("leave", lambda *_: self.point(None))
        self.add_controller(motion)

    CLICKABLE = (Gtk.Button, Gtk.Switch, Gtk.CheckButton, Gtk.DropDown, Gtk.MenuButton, Gtk.Scale,
                 Gtk.LinkButton)
    TYPING = (Gtk.Text, Gtk.Entry, Gtk.TextView, Gtk.PasswordEntry, Gtk.SearchEntry, Gtk.SpinButton)

    def on_motion(self, _c, x, y):
        w = self.pick(x, y, Gtk.PickFlags.DEFAULT)
        name = None
        while w is not None and w is not self:
            if isinstance(w, self.TYPING):
                name = "text"
                break
            if isinstance(w, self.CLICKABLE) or (
                    isinstance(w, (Gtk.ListBoxRow, Gtk.FlowBoxChild)) and w.get_activatable()):
                name = "pointer" if w.get_sensitive() else "not-allowed"
                break
            w = w.get_parent()
        self.point(name)

    def point(self, name):
        if name != self.pointer:
            self.pointer = name
            self.set_cursor_from_name(name)

    # ---------------------------------------------------------- fullscreen
    def place(self):
        """Anchors and margins: the tool's own place, or, fullscreen, every
        edge a small gap from the screen's (the corners stay round)."""
        for e in self.edges.values():
            LayerShell.set_anchor(self, e, False)
            LayerShell.set_margin(self, e, 0)
        if self.full:
            for e in self.edges.values():
                LayerShell.set_anchor(self, e, True)
                LayerShell.set_margin(self, e, FULL_GAP)
            return
        if self.clear is not None:
            x, y, _w = self.clear
            LayerShell.set_anchor(self, self.edges["left"], True)
            LayerShell.set_margin(self, self.edges["left"], int(x))
            if y is not None:
                LayerShell.set_anchor(self, self.edges["top"], True)
                LayerShell.set_margin(self, self.edges["top"], int(y))
            return
        for e in self.home_anchor:
            LayerShell.set_anchor(self, self.edges[e], True)
        for e, px in self.home_margins.items():
            LayerShell.set_margin(self, self.edges[e], int(px))

    def set_clear(self, clear):
        """Moves it (and narrows it, if it must) so an edge panel beside it
        never covers it: (x, y|None, width) from places.clear_of, None back
        to its own place and size. Instant: one commit, no animation."""
        if clear == self.clear:
            return
        old_w = self.clear[2] if self.clear else self.base_width
        self.clear = clear
        new_w = clear[2] if clear else self.base_width
        if new_w != old_w:
            self.root.set_size_request(new_w, -1)
            self.set_default_size(1, 1)      # let the window shrink to it
        self.place()

    def natural_size(self):
        """(w, h) on screen, or what it will be before it first shows."""
        w, h = self.get_width(), self.get_height()
        if w > 1 and h > 1 and self.get_realized():
            return w, h
        child = self.get_child()
        w = child.measure(Gtk.Orientation.HORIZONTAL, -1)[1]
        return w, child.measure(Gtk.Orientation.VERTICAL, w)[1]

    def set_full(self, on, save=True):
        if on == self.full:
            return
        self.full = on
        self.place()
        if on:
            self.root.add_css_class("full")
        else:
            self.root.remove_css_class("full")
            self.set_default_size(1, 1)   # back to its own size
        if save:
            state = util.load_state("vyom-fullscreen", {})
            state[self.plugin.name] = on
            util.save_state("vyom-fullscreen", state)

    def set_preview(self, on, save=True):
        """Shows or hides the preview column (Space u p); each tool remembers it."""
        if self.preview_scroll is None:
            return
        self.preview_scroll.set_visible(on)
        if save:
            state = util.load_state("vyom-preview", {})
            state[self.plugin.name] = on
            util.save_state("vyom-preview", state)

    # ------------------------------------------------------------ building
    def sizes(self):
        """(width, height, preview width) times [vyom] scale (default 1.25),
        never more than 90% of the screen. Every centered panel is the same
        size ([vyom] width x height, default 900 x 520), so switching between
        search tools never jumps. A card (power menu, battery, quick
        settings) is a different kind of panel: the tool's own width, as
        tall as its content."""
        conf = self.app.conf.get("vyom", {})
        scale = float(conf.get("scale", 1.25))
        if self.anchored or self.plugin.layout == "card":
            w, h = self.plugin.width, self.plugin.height
        else:
            w, h = float(conf.get("width", 900)), float(conf.get("height", 520))
        w, h = w * scale, h * scale
        try:
            mon = Gdk.Display.get_default().get_monitors().get_item(0).get_geometry()
            w, h = min(w, mon.width * 0.9), min(h, mon.height * 0.9)
        except (AttributeError, TypeError):
            pass
        pw = min(self.plugin.preview_width * scale, w * 0.45)
        return int(w), int(h), int(pw)

    def build_top(self):
        bar = Gtk.Box(spacing=10)
        bar.add_css_class("topbar")
        pill = Gtk.Box(spacing=7)
        pill.add_css_class("mode")
        pill.add_css_class(f"c-{self.plugin.color}")
        pill.append(pill_icon(self.plugin.icon))
        pill.append(label(self.plugin.title, "mode-title"))
        self.mode_pill = pill
        bar.append(pill)
        self.entry = Gtk.Text(hexpand=True)
        self.entry.add_css_class("query")
        self.entry.set_placeholder_text(self.plugin.placeholder)
        self.entry.connect("changed", lambda *_: self.refresh_soon())
        bar.append(self.entry)
        self.tab_box = Gtk.Box(spacing=2, valign=Gtk.Align.CENTER)
        self.tab_box.add_css_class("tabs")
        self.tab_buttons = {}
        bar.append(self.tab_box)
        self.build_tabs()
        extra = self.plugin.header_extra()
        if extra is not None:
            bar.append(extra)
        return bar

    def set_mode(self, icon=None, title=None):
        """Changes the mode pill's glyph and word while the panel lives (Vyom
        0.12): tarang reads "Network" with a cable on Ethernet, "Wi-Fi" on
        Wi-Fi. None keeps what's there."""
        pill = getattr(self, "mode_pill", None)
        if pill is None:
            return
        g, t = pill.get_first_child(), pill.get_last_child()
        if icon is not None and isinstance(g, Gtk.Label) and g.get_label() != icon:
            g.set_label(icon)
        if title is not None and t is not None and t.get_label() != title:
            t.set_label(title)

    def build_card_top(self):
        """A card's top bar: its mode pill and its tabs (no search box)."""
        bar = Gtk.Box(spacing=10)
        bar.add_css_class("topbar")
        pill = Gtk.Box(spacing=7)
        pill.add_css_class("mode")
        pill.add_css_class(f"c-{self.plugin.color}")
        pill.append(pill_icon(self.plugin.icon))
        pill.append(label(self.plugin.title, "mode-title"))
        self.mode_pill = pill
        bar.append(pill)
        bar.append(Gtk.Box(hexpand=True))
        self.tab_box = Gtk.Box(spacing=2, valign=Gtk.Align.CENTER)
        self.tab_box.add_css_class("tabs")
        bar.append(self.tab_box)
        self.build_tabs()
        return bar

    def rebuild_card(self):
        """The card again from the plugin (a card's tab switched)."""
        if self.plugin.layout != "card":
            return
        old = self.card_holder.get_first_child()
        if old is not None:
            self.card_holder.remove(old)
        card = self.plugin.build_card()
        if card is not None:
            parent = card.get_parent()
            if parent is not None and parent is not self.card_holder:
                parent.remove(card)
            if card.get_parent() is None:
                self.card_holder.append(card)

    def build_tabs(self):
        """The tool's tabs as toggle buttons (again when set_tabs() changes them)."""
        child = self.tab_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.tab_box.remove(child)
            child = nxt
        self.tab_buttons = {}
        tabs = self.plugin.tabs
        if tabs and self.plugin.tab not in [t[0] for t in tabs]:
            self.plugin.tab = tabs[0][0]
        first = None
        for i, t in enumerate(tabs):
            key, text = t[0], t[1]
            # Just its name: Ctrl+<its place> (1..9, 0 for the tenth) goes
            # there, and the tooltip says which.
            b = Gtk.ToggleButton()
            b.set_child(label(text))
            b.add_css_class(self.plugin.tab_class)
            b.set_can_focus(False)
            n = f"Ctrl+{(i + 1) % 10}" if i < 10 else "Ctrl+H/L"
            b.set_tooltip_text(f"{t[2]} ({n})" if len(t) > 2 and t[2] else n)
            if first is None:
                first = b
            else:
                b.set_group(first)
            b.set_active(key == self.plugin.tab)
            b.connect("toggled", lambda btn, k=key: btn.get_active() and self.on_tab(k))
            self.tab_buttons[key] = b
            self.tab_box.append(b)
        self.tab_box.set_visible(bool(tabs) and not getattr(self.plugin, "tabs_in_rail", False))
        if hasattr(self, "tab_hint"):
            self.tab_hint.set_visible(bool(tabs))

    def on_tab(self, key):
        if key != self.plugin.tab:
            self.plugin.tab = key
            self.plugin.tab_changed(key)
            self.refresh_hints()

    def select_tab(self, key):
        b = self.tab_buttons.get(key)
        if b is not None and not b.get_active():
            b.set_active(True)   # toggled -> on_tab

    def step_tab(self, delta=None, index=None):
        keys = list(self.tab_buttons)
        if not keys:
            return False
        if index is None:
            cur = keys.index(self.plugin.tab) if self.plugin.tab in keys else 0
            index = (cur + delta) % len(keys)
        if 0 <= index < len(keys):
            self.select_tab(keys[index])
        return True

    def build_results(self):
        self.scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroll.add_css_class("results")
        if self.plugin.layout == "grid":
            self.grid = Gtk.FlowBox(homogeneous=True, valign=Gtk.Align.START)
            self.grid.set_max_children_per_line(self.plugin.grid_columns)
            self.grid.set_min_children_per_line(self.plugin.grid_columns)
            self.grid.set_selection_mode(Gtk.SelectionMode.SINGLE)
            self.grid.add_css_class("grid")
            self.grid.connect("child-activated", lambda _g, c: self.activate(self.index_of(c), set()))
            self.scroll.set_child(self.grid)
        else:
            self.list = Gtk.ListBox()
            self.list.set_selection_mode(Gtk.SelectionMode.SINGLE)
            self.list.add_css_class("list")
            self.list.connect("row-activated", lambda _l, r: self.activate(self.index_of(r), set()))
            self.scroll.set_child(self.list)
        self.scroll.get_vadjustment().connect("value-changed", self._scrolled)
        self.empty = label("", "empty", vexpand=True, valign=Gtk.Align.CENTER, wrap=True,
                           justify=Gtk.Justification.CENTER)
        overlay = Gtk.Overlay()
        overlay.set_child(self.scroll)
        overlay.add_overlay(self.empty)
        self.empty.set_can_target(False)
        return overlay

    def build_foot(self):
        foot = Gtk.Box(spacing=12)
        foot.add_css_class("foot")
        if self.modal is not None:   # the mode and the keys typed so far (5, Space y…)
            foot.append(self.modal.pill)
            foot.append(self.modal.typed)
        # The tool's keys (Plugin.tab_hints). They never widen the panel and
        # a hint is never cut in half: what doesn't fit is left out whole.
        self.hint_box = HintRow(spacing=12)
        self.hint_box.set_hexpand(True)
        self.hint_box.add_css_class("hint-clip")
        self.hint_clip = self.hint_box
        foot.append(self.hint_box)
        self.refresh_hints()
        # Plugin.tab_keys names the tab keys where a tool gives H / L to its own sections (Kīrti: "Tab").
        self.tab_hint = hint_label(getattr(self.plugin, "tab_keys", "") or ("H/L" if self.modal is not None else "Tab"),
                                   "tabs")
        self.tab_hint.set_visible(bool(self.tab_buttons))
        foot.append(self.tab_hint)
        # max_width_chars keeps its natural width small: a long message is
        # cut with … instead of growing the panel past the screen.
        self.status = label("", "status", hexpand=True, xalign=1,
                            ellipsize=Pango.EllipsizeMode.END, max_width_chars=1)
        self.status.set_visible(False)
        foot.append(self.status)
        if self.modal is not None:
            self.modal_hints = Gtk.Box(spacing=12)
            self.modal_hints.append(hint_label("Space", "leader"))
            self.modal_hints.append(hint_label("?", "keys"))
            self.modal_hints.append(hint_label("Esc", "back"))
            foot.append(self.modal_hints)
        else:
            foot.append(hint_label("F11", "fullscreen"))
            foot.append(hint_label("Esc", "close"))
        return foot

    def refresh_hints(self):
        """Redraws the tool's keys in the footer, for the tab it's on."""
        if not hasattr(self, "hint_box"):
            return
        while (c := self.hint_box.get_first_child()) is not None:
            self.hint_box.remove(c)
        hints = self.modal.hints() if self.modal is not None else self.plugin.tab_hints()
        for h in hints:
            self.hint_box.append(hint_label(h.keys, h.what))
        if self.modal is not None and hasattr(self, "modal_hints"):
            normal = self.modal.mode == "normal"
            self.modal_hints.set_visible(normal)
            self.tab_hint.set_visible(normal and bool(self.tab_buttons))

    # ------------------------------------------------------------- showing
    def release_card(self):
        """Lets go of the plugin's card (before this panel is destroyed), so
        the plugin can show the same card in the next panel."""
        holder = getattr(self, "card_holder", None)
        child = holder.get_first_child() if holder is not None else None
        if child is not None:
            holder.remove(child)

    # ------------------------------------------------------- keys, places
    def close_me(self):
        """Closes this panel only (Esc, a tool's close()): app.close_panel."""
        if hasattr(self.app, "close_panel"):
            self.app.close_panel(self.plugin.name)
        else:
            self.hide_panel()

    def set_keys(self, mode):
        """exclusive (it has the keyboard: sway hands it over and keeps it
        there) or none (shown without it: a click on it asks Vyom for it,
        app.panel_pressed). Not on demand: sway (1.12) hands an on-demand
        surface the keyboard as it maps and takes it back at its next
        layout, and on an empty workspace leaves it there."""
        if mode != self.keys:
            log.debug("%s: keys %s", self.plugin.name, mode)
            self.keys = mode
            LayerShell.set_keyboard_mode(self, KEY_MODES[mode])
            self._settle_after()

    def _settle_after(self):
        """A change sway sees with the next frame (keyboard mode, layer):
        its focus notices until shortly after are Vyom's own (app.settle_after)."""
        if hasattr(self.app, "settle_after"):
            self.app.settle_after(self)
        elif hasattr(self.app, "settle"):
            self.app.settle()

    def raise_up(self):
        """Draws it above the other panels. Sway stacks layer surfaces in
        the order it got them (or moved them to a layer), not the order
        they show or take the keyboard; a surface moved to another layer
        goes on top of it. So: the top layer for one frame, then back to
        the overlay, on top. Only when another panel shows (app.apply)."""
        if getattr(self, "warming", False):
            return
        log.debug("%s: raise (top layer)", self.plugin.name)
        LayerShell.set_layer(self, LayerShell.Layer.TOP)
        self._settle_after()
        self.raising = True

        def back(*_):
            if getattr(self, "raising", False):
                self.raising = False
                log.debug("%s: raise (back to overlay)", self.plugin.name)
                LayerShell.set_layer(self, LayerShell.Layer.OVERLAY)
                self._settle_after()
            return False
        def hook():
            clock = self.get_frame_clock() if self.get_visible() else None
            if clock is None:
                return back()
            def painted(c, *_):
                c.disconnect(hid)
                GLib.idle_add(back)
            hid = clock.connect("after-paint", painted)
            self.queue_draw()
            return False
        if self.get_visible():
            GLib.idle_add(hook, priority=GLib.PRIORITY_HIGH)
        else:
            self.connect_after_map_once(hook)

    def connect_after_map_once(self, fn):
        hid = [0]
        def mapped(*_):
            self.disconnect(hid[0])
            GLib.idle_add(fn, priority=GLib.PRIORITY_HIGH)
        hid[0] = self.connect("map", mapped)

    def set_output(self, monitor):
        """Shows on that monitor (its workspace's output; ADR 17). A panel
        already showing moves there (gtk4-layer-shell maps it anew)."""
        if monitor is not self.output:
            self.output = monitor
            LayerShell.set_monitor(self, monitor)

    def set_lit(self, on, others=False):
        """The panel with the keyboard is the lit glass (a step brighter
        while other panels show: "lit"); another one shown is quieter glass
        ("away"), its text as readable."""
        for cls, want in (("away", not on), ("lit", on and others)):
            if want:
                self.root.add_css_class(cls)
            else:
                self.root.remove_css_class(cls)

    def park(self):
        """Hides it but keeps it open, exactly as it is (its workspace was
        left, or a panel took its slot): no closed(), the tool's parked()."""
        self.end_warm_up()
        if not self.get_visible():
            return
        self.parked = True
        self.hide()
        try:
            self.plugin.parked()
        except Exception:
            log.exception("%s: parked() failed", self.plugin.name)
        self.release_soon()

    def unpark(self, keys="exclusive"):
        """Shows a parked panel again as it was: no opened(), the tool's
        unparked()."""
        if self.release_id:
            GLib.source_remove(self.release_id)
            self.release_id = 0
        if not self.parked:
            if not self.get_visible():
                self.show_panel(self.app.last_args.get(self.plugin.name, []) if hasattr(self.app, "last_args") else [],
                                keys=keys)
            return
        self.parked = False
        self.set_keys(keys)
        self.present()
        try:
            self.plugin.unparked()
        except Exception:
            log.exception("%s: unparked() failed", self.plugin.name)
        live_every = self.plugin.live
        if self.plugin.layout != "card" and isinstance(live_every, (int, float)) and live_every > 0 \
                and self.live_id is None:
            self.live_id = GLib.timeout_add_seconds(live_every, self._live_tick)

    def show_panel(self, args, keys="exclusive"):
        if self.release_id:   # opened again before it let go of its surface
            GLib.source_remove(self.release_id)
            self.release_id = 0
        self.parked = False
        if not getattr(self, "warming", False):
            self.set_keys(keys)
        self.set_full(bool(util.load_state("vyom-fullscreen", {}).get(self.plugin.name)), save=False)
        self.set_preview(bool(util.load_state("vyom-preview", {}).get(self.plugin.name, True)), save=False)
        self.plugin.opened(args)
        self.refresh_hints()
        if self.plugin.layout == "card":
            old = self.card_holder.get_first_child()
            if old is not None:
                self.card_holder.remove(old)
            card = self.plugin.build_card()
            if card is not None:
                # A plugin may keep its card between openings; after a reload
                # it's still in the old (destroyed) panel: take it from there.
                parent = card.get_parent()
                if parent is not None and parent is not self.card_holder:
                    parent.remove(card)
                if card.get_parent() is None:
                    self.card_holder.append(card)
            self.vim.machine.reset()
            self.vim.over = None
            self.vim.draw()
            if self.modal is not None:
                self.set_status("")
                self.modal.opened()
            self.present()
            return
        if not self.plugin.keep_query:
            self.entry.set_text("")
        self.set_status("")
        self.vim.machine.reset()
        self.vim.over = None
        self.vim.draw()
        if self.modal is not None:
            self.modal.opened()
        self.present()
        self.entry.grab_focus()
        self.refresh_now()
        if self.plugin.live and self.live_id is None:
            self.live_id = GLib.timeout_add_seconds(self.plugin.live, self._live_tick)

    def _live_tick(self):
        if not self.get_visible():
            self.live_id = None
            return False
        self.refresh_now(keep_selection=True)
        return True

    def hide_panel(self):
        """Closes it: hidden (or parked) -> closed, the tool's closed()."""
        self.end_warm_up()
        was_open = self.get_visible() or self.parked
        self.parked = False
        if self.get_visible():
            self.hide()
        if was_open:
            self.plugin.closed()
            self.release_soon()
            if getattr(self.app, "uses_dirty", False):
                GLib.idle_add(self.app.save_uses, priority=GLib.PRIORITY_LOW)

    def release_soon(self):
        """A hidden panel keeps its surface: the window the compositor
        holds and, with GTK's GPU renderers, its swapchain, 3-4 full-size
        buffers in graphics memory (about 10 MB a panel, measured).
        Reopening a kept one is quickest; one that let go makes a new
        surface, 10-25 ms more (ADR 11). So only a panel you rarely open
        lets go, and only after [vyom] release_after seconds hidden
        (default 600; false: never): never the launcher (the warm-up's
        panel), one in [vyom] keep or with `keep = true` in its
        [plugin.<name>], or one opened [vyom] keep_often times (default 5)
        in the last week. A kept panel sets no timer at all."""
        if self.release_id:
            GLib.source_remove(self.release_id)
            self.release_id = 0
        after = self.app.conf.get("vyom", {}).get("release_after", RELEASE_AFTER)
        if after is True:
            after = RELEASE_AFTER
        if after is False or not isinstance(after, (int, float)) or after < 0:
            return
        if self.app.keeps(self.plugin.name):
            return
        self.release_id = GLib.timeout_add_seconds(max(1, int(after)), self._release)

    def _release(self):
        self.release_id = 0
        if self.get_visible() or getattr(self, "warming", False) or self.app.panels.get(self.plugin.name) is not self:
            return False
        if self.app.keeps(self.plugin.name):   # opened often since it hid
            return False
        if self.get_realized():
            self.unrealize()
            log.debug("%s: hidden panel released its surface", self.plugin.name)
        util.trim_memory()
        return False

    def warm_up(self):
        """Shows this panel once where it can't be seen or used, then hides
        it after its first frame: off the screen (anchored top-left with
        large negative margins, so neither it nor the compositor's blur and
        shadow are drawn), on the bottom layer, taking no keys. GTK does
        most of its one-time work (renderer pipelines, glyph and icon
        textures, styles) on a window's first frame, not when it's built:
        0.6 s the first Super+d used to wait for. The namespace stays
        "vyom": changing it rebuilds the surface, losing the warm-up."""
        self.warming = True
        self.set_full(bool(util.load_state("vyom-fullscreen", {}).get(self.plugin.name)), save=False)
        for e in self.edges.values():
            LayerShell.set_anchor(self, e, False)
            LayerShell.set_margin(self, e, 0)
        for e in ("top", "left"):
            LayerShell.set_anchor(self, self.edges[e], True)
            LayerShell.set_margin(self, self.edges[e], -20000)
        LayerShell.set_layer(self, LayerShell.Layer.BACKGROUND)
        LayerShell.set_keyboard_mode(self, LayerShell.KeyboardMode.NONE)
        self.keys = "none"
        self.show_panel([])
        clock = self.get_frame_clock()
        if clock is None:
            self.end_warm_up()
            return
        def painted(c, *_):
            c.disconnect(hid)
            GLib.idle_add(lambda: (self.end_warm_up(), False)[1])
        hid = clock.connect("after-paint", painted)
        GLib.timeout_add(3000, lambda: (self.end_warm_up(), False)[1])  # no frame came

    def end_warm_up(self):
        if not getattr(self, "warming", False):
            return
        self.warming = False
        if self.get_visible():
            self.hide()
            self.plugin.closed()
        LayerShell.set_layer(self, LayerShell.Layer.OVERLAY)
        self.place()   # keys stay none: each opening sets them (ADR 17)
        # The warm-up's panel is the launcher: it keeps its surface
        # (app.keeps), so every opening, the first too, reuses it.
        self.release_soon()
        if hasattr(self.app, "warm_next"):
            GLib.idle_add(self.app.warm_next, priority=GLib.PRIORITY_LOW)

    # ------------------------------------------------------------ searching
    def query(self):
        return self.entry.get_text() if self.plugin.layout != "card" else ""

    def refresh_soon(self):
        """A keystroke (or Plugin.refresh): search again. With the default
        debounce (40 ms or less) the first keystroke searches at once, and
        keystrokes typed while that search runs are one search after it
        lands (a search never waits on a timer: 40 ms on every key). A tool
        with a longer debounce (raga's yt-dlp) waits until typing pauses."""
        if self.plugin.layout == "card":
            return
        self.searching = True
        if self.plugin.debounce <= 40:
            if self.pending:
                GLib.source_remove(self.pending)
                self.pending = None
            if self.in_flight:
                self.queued = True
            else:
                self.refresh_now()
            return
        if self.pending:
            GLib.source_remove(self.pending)
        self.pending = GLib.timeout_add(self.plugin.debounce, self._fire)

    def _fire(self):
        self.pending = None
        self.refresh_now()
        return False

    def refresh_now(self, keep_selection=False):
        if self.plugin.layout == "card":
            return
        self.gen += 1
        self.searching = True
        self.in_flight = True
        gen, q = self.gen, self.query()
        keep = self.selected_row() if keep_selection else None

        def work():
            try:
                res = self.plugin.search(q)
            except Exception as e:  # a plugin bug shouldn't kill the panel
                logging.getLogger(f"vyom.{self.plugin.name}").exception("search(%r) failed", q)
                res = [Row(f"{self.plugin.name}: {e}", icon="", color="red")]
            # DEFAULT, not idle priority: the results go in before the next
            # frame is drawn, not after it
            GLib.idle_add(self._landed, gen, res, keep, priority=GLib.PRIORITY_DEFAULT)
        threading.Thread(target=work, daemon=True).start()

    def _landed(self, gen, results, keep):
        if gen == self.gen:
            self.in_flight = False
        self.show_results(gen, results, keep)
        if self.queued and not self.in_flight:
            self.queued = False
            self.refresh_now()
        return False

    FIRST_ROWS = 60      # rows with widgets at first; more as you scroll or move down to them
    MORE_ROWS = 60

    def show_results(self, gen, results, keep=None):
        if gen != self.gen:
            return False  # a newer search is on its way
        results = results[:400]
        # The same rows as on screen (a reopen with an empty query, a live
        # refresh that found nothing new): keep the widgets, unless many
        # more than the first ones were built (scrolled far down before).
        try:
            same = self.shown is not None and len(self.shown) == len(results) \
                and self.built <= self.FIRST_ROWS + self.MORE_ROWS \
                and all(a == b for a, b in zip(self.shown, results))
        except Exception:   # a row's data that can't be compared: build it anew
            same = False
        if not same:
            container = self.grid if self.plugin.layout == "grid" else self.list
            child = container.get_first_child()
            while child is not None:
                nxt = child.get_next_sibling()
                container.remove(child)
                child = nxt
            self.items = []
            self.shown = [copy.copy(r) for r in results]
            self.built = 0
            self.pending_rows = results
            want = self.FIRST_ROWS
            if keep is not None:   # the kept row is built now, wherever it is
                want = max(want, 1 + next((i for i, r in enumerate(results) if isinstance(r, Row)
                                           and r.title == keep.title and r.subtitle == keep.subtitle), 0))
            self._build_rows(want)
        self.empty.set_label("" if self.items or self.built < len(results)
                             else getattr(self.plugin, "empty_text", "Nothing found"))
        self.refresh_strip()
        idx = 0
        if keep is not None:
            idx = next((i for i, (r, _) in enumerate(self.items)
                        if r.title == keep.title and r.subtitle == keep.subtitle), 0)
        elif same and 0 <= self.sel < len(self.items) and self.plugin.keep_query:
            idx = self.sel
        self.select(idx if self.items else -1)
        self._settled()
        return False

    def _settled(self):
        if self.pending is None and not self.queued:   # nothing newer waiting: moves typed meanwhile run now
            self.searching = False
            if self.modal is not None:
                self.modal.flush()

    def more_rows(self, need=None):
        """Widgets for the next results (GTK's list draws and lays out every
        row it holds, so a 400-row list cost 130 ms a frame): when the
        selection or the scrollbar nears the end of what's built, or up to
        index `need` of the items. True if it built any."""
        if self.built >= len(self.pending_rows):
            return False
        while self.built < len(self.pending_rows) and (need is None or len(self.items) <= need):
            self._build_rows(self.built + self.MORE_ROWS)
            if need is None:
                break
        return True

    def _scrolled(self, adj):
        if adj.get_value() + 2 * adj.get_page_size() >= adj.get_upper():
            self.more_rows()

    def _build_rows(self, upto):
        """Widgets for results[built:upto] (Sections are headers, not items)."""
        rows = self.pending_rows
        for r in rows[self.built:upto]:
            if isinstance(r, Section):
                if self.plugin.layout == "grid":
                    continue
                w = Gtk.Box(spacing=8)
                w.add_css_class("section")
                w.append(label(r.title, "section-title", xalign=0))
                if r.count != "":
                    w.append(label(str(r.count), "section-count"))
                if r.note:
                    w.append(label(r.note, "section-note", hexpand=True, xalign=1))
                lr = Gtk.ListBoxRow(selectable=False, activatable=False)
                lr.set_child(w)
                lr.add_css_class("section-row")
                self.list.append(lr)
                continue
            if self.plugin.layout == "grid":
                cell = label(r.title, "cell")
                cell.set_tooltip_text(r.subtitle or None)
                self.grid.append(cell)
                w = cell.get_parent()
            else:
                w = Gtk.ListBoxRow()
                w.set_child(row_widget(r))
                self.list.append(w)
            self.items.append((r, w))
        self.built = min(upto, len(rows))

    # ------------------------------------------------------------ selection
    def index_of(self, widget):
        return next((i for i, (_, w) in enumerate(self.items) if w is widget), -1)

    def selected_row(self):
        return self.items[self.sel][0] if 0 <= self.sel < len(self.items) else None

    def select(self, i):
        if not self.items:
            self.sel = -1
            self.update_preview()
            return
        if i >= len(self.items) - 8:   # near (or past) the last row built: build more first
            self.more_rows(need=i + 8)
        i = max(0, min(i, len(self.items) - 1))
        self.sel = i
        w = self.items[i][1]
        if self.plugin.layout == "grid":
            self.grid.select_child(w)
        else:
            self.list.select_row(w)
        GLib.idle_add(self.scroll_to, w)
        self.update_preview()

    def scroll_to(self, w):
        adj = self.scroll.get_vadjustment()
        # Relative to the list itself (its full height), not the scroll's
        # direct child: GTK wraps the list in a Viewport, which is only the
        # visible part, so rows past it measured as "visible" and selection
        # walked off the bottom without scrolling.
        content = self.grid if self.plugin.layout == "grid" else self.list
        res = w.translate_coordinates(content, 0, 0)
        if not res or (len(res) == 3 and not res[0]):
            return False
        y = res[-1]  # (x, y), or (ok, x, y) in older PyGObject
        h = w.get_height()
        top, page = adj.get_value(), adj.get_page_size()
        if y < top:
            adj.set_value(y)
        elif y + h > top + page:
            adj.set_value(y + h - page)
        return False

    def move(self, delta):
        if self.items:
            self.select(self.sel + delta)

    def update_preview(self):
        if self.preview_box is None:
            return
        old = self.preview_box.get_first_child()
        while old is not None:
            nxt = old.get_next_sibling()
            self.preview_box.remove(old)
            old = nxt
        row = self.selected_row()
        w = self.plugin.build_preview(row) if row is not None else None
        if w is not None:
            self.preview_box.append(w)

    def refresh_strip(self):
        """The tool's status strip again (Plugin.build_strip), above the list."""
        if self.strip_holder is None:
            return
        old = self.strip_holder.get_first_child()
        while old is not None:
            nxt = old.get_next_sibling()
            self.strip_holder.remove(old)
            old = nxt
        w = self.plugin.build_strip()
        self.strip_holder.set_visible(w is not None)
        if w is not None:
            self.strip_holder.append(w)

    def update_preview_soon(self):
        GLib.idle_add(lambda: (self.update_preview(), False)[1])

    # ------------------------------------------------------------- actions
    def activate(self, i, mods):
        if not (0 <= i < len(self.items)):
            return
        self.sel = i
        if self.plugin.activate(self.items[i][0], mods):
            self.close_me()

    def on_key(self, _ctl, keyval, _code, state):
        name = Gdk.keyval_name(keyval) or ""
        mods = mods_of(state)
        if self.modal is not None:
            return self.modal.key(name, mods)
        if self.vim.over == "confirm" and not name.startswith(("Shift", "Control", "Alt", "Super")):
            return self.vim.key(name, mods)   # a question (Plugin.confirm): y or not
        # The tool first (e.g. Esc cancels tarang's password prompt).
        row = self.selected_row() if self.plugin.layout != "card" else None
        if self.plugin.key(name, row, mods):
            return True
        # Space never presses a focused button on a card (GTK's default would:
        # the power menu's focused Lock locked the screen). Enter does.
        if self.plugin.layout == "card" and keyval == Gdk.KEY_space and not isinstance(self.get_focus(), Gtk.Editable):
            return True
        if keyval == Gdk.KEY_Escape:
            self.close_me()
            return True
        if keyval == Gdk.KEY_F11 and not mods:
            self.set_full(not self.full)
            return True
        # A tool's tabs, in every layout: Tab / Shift+Tab (Shift+Tab can arrive
        # as ISO_Left_Tab, with or without the shift flag), Ctrl+H / Ctrl+L and
        # Ctrl+1..9. A card without tabs keeps Tab for moving between its controls.
        if self.tab_buttons:
            if name in ("Tab", "ISO_Left_Tab") and mods <= {"shift", "ctrl"}:
                back = name == "ISO_Left_Tab" or "shift" in mods
                return self.step_tab(delta=-1 if back else 1)
            if mods == {"ctrl"}:
                if name in ("h", "l"):
                    return self.step_tab(delta=-1 if name == "h" else 1)
                if len(name) == 1 and name.isdigit():
                    return self.step_tab(index=(int(name) - 1) % 10)
        if self.plugin.layout == "card":
            return False
        cols = self.plugin.grid_columns if self.plugin.layout == "grid" else 1
        if keyval in (Gdk.KEY_Down,) or (name == "j" and "ctrl" in mods):
            self.move(cols)
        elif keyval in (Gdk.KEY_Up,) or (name == "k" and "ctrl" in mods):
            self.move(-cols)
        elif self.plugin.layout == "grid" and keyval in (Gdk.KEY_Right, Gdk.KEY_Left) and not self.query_has_caret_use():
            self.move(1 if keyval == Gdk.KEY_Right else -1)
        elif keyval == Gdk.KEY_Page_Down:
            self.move(8 * cols)
        elif keyval == Gdk.KEY_Page_Up:
            self.move(-8 * cols)
        elif keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.activate(self.sel, mods)
        elif keyval in (Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab):
            pass   # no tabs here: Tab does nothing (it doesn't leave the search box)
        else:
            return False
        return True

    def query_has_caret_use(self):
        """In the grid, Left/Right move between cells unless you're
        editing text in the middle of the query."""
        pos = self.entry.get_position()
        return 0 < pos < len(self.entry.get_text())

    # -------------------------------------------------------------- helpers
    def background(self, work, then=None):
        def go():
            try:
                r = work()
            except Exception as e:
                logging.getLogger(f"vyom.{self.plugin.name}").exception("background work failed")
                r = e
            if then is not None:
                GLib.idle_add(lambda: (then(r), False)[1])
        threading.Thread(target=go, daemon=True).start()

    def set_status(self, text, kind=None, clear_after=None):
        # A message takes the tool's key hints' place while it shows, so it
        # isn't cut to a few letters; Tab, F11 and Esc stay. (A modal tool
        # keeps its hints: its messages are short, and the status ellipsizes.)
        # kind: "ok" (green) or "bad" (yellow) colours it.
        if hasattr(self, "status"):
            self.status.set_label(text)
            self.status.set_tooltip_text(text or None)
            for c in ("ok", "bad"):
                self.status.remove_css_class(c)
            if kind in ("ok", "bad"):
                self.status.add_css_class(kind)
            # The message takes the keys' place while it shows (both
            # would only fit cut short); the keys come back when it clears.
            self.status.set_visible(bool(text))
            self.hint_clip.set_visible(not text)
            # A passing note (core's "that key moved", "not a key here")
            # clears itself, so the keys come back.
            if getattr(self, "status_clear", None):
                GLib.source_remove(self.status_clear)
                self.status_clear = None
            if text and clear_after:
                def clear():
                    self.status_clear = None
                    if self.status.get_label() == text:
                        self.set_status("")
                    return False
                self.status_clear = GLib.timeout_add(int(clear_after * 1000), clear)
