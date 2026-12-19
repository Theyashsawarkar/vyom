"""The Vyom runtime: one resident process (GTK single instance) that loads
every installed plugin and owns their panels, so a key press only has to
show one.

bin/vyom talks to it over D-Bus (org.gtk.Actions on dev.vayu.Vyom):
  open   ["<plugin>", args...]   show a plugin (again: hide it)
  dmenu  "<request.json>"        pick one of stdin's lines (vyom dmenu)
  hide   "<plugin>"              close that one panel
  close                          close every panel, on every workspace
  reload / quit

Panels are ordinary windows (ADR 18): each stays on the workspace it
opened on, moves and goes to another workspace like any window, and has
the keyboard when it's focused. Vyom only places one as it opens (centred,
or its corner: places.py) and follows sway (sway.py) to tell tools when
their panel's workspace is off screen.
"""
import importlib
import json
import logging
import os
import sys
import threading
import time
import tomllib

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

from . import VERSION, config, live, osd, sway, util  # noqa: E402
from . import log as vlog  # noqa: E402
from .panel import FULL_GAP, Panel, set_keycap_colours  # noqa: E402
from .places import CENTER, clear_of, edge_rect, slot_of  # noqa: E402
from .plugin import Hint, Plugin, Row  # noqa: E402

log = logging.getLogger("vyom")

APP_ID = "dev.vayu.Vyom"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "vyom")


def plugin_dirs():
    """Every directory holding a plugin (one with a plugin.toml)."""
    roots = [os.path.join(DATA, "plugins")]
    roots += [p for p in os.environ.get("VYOM_PLUGIN_PATH", "").split(":") if p]
    found, seen = [], set()
    for root in roots:
        root = os.path.expanduser(root)
        # A tool's directory is named after its package, which has no dot:
        # skip kosha's `<name>.kosha-release` (kept while you `kosha link`
        # your checkout) and backups, which would load twice.
        cands = [root] if os.path.exists(os.path.join(root, "plugin.toml")) else \
            sorted(os.path.join(root, d) for d in (os.listdir(root) if os.path.isdir(root) else [])
                   if "." not in d)
        for d in cands:
            meta = os.path.join(d, "plugin.toml")
            if os.path.exists(meta) and os.path.realpath(d) not in seen:
                seen.add(os.path.realpath(d))
                found.append(d)
    return found


def read_meta(d):
    with open(os.path.join(d, "plugin.toml"), "rb") as f:
        return tomllib.load(f)


class DmenuPlugin(Plugin):
    """`vyom dmenu`: a list of the caller's lines; Enter prints the pick."""
    name, title, icon, color = "dmenu", "Choose", "\U000f0279", "mauve"
    transient = True   # a script waits for it: it never stays behind (ADR 17)
    hints = [Hint("Enter", "choose"), Hint("Shift+Enter", "use what you typed")]

    def __init__(self, vyom, conf):
        super().__init__(vyom, conf)
        self.req = None
        self.answered = True

    def opened(self, args):
        with open(args[0]) as f:
            self.req = json.load(f)
        os.unlink(args[0])
        self.answered = False
        self.placeholder = self.req.get("prompt") or "Choose…"
        if self.panel is not None and hasattr(self.panel, "entry"):
            self.panel.entry.set_placeholder_text(self.placeholder)

    def search(self, query):
        opts = self.req.get("options", []) if self.req else []
        markup = self.req.get("markup", False) if self.req else False
        scored = []
        for i, o in enumerate(opts):
            s = util.fuzzy(query, util.strip_markup(o) if markup else o)
            if s is not None:
                scored.append((-s if query else i, i, o))
        scored.sort()
        return [Row(o, data=o, markup=markup, icon="\U000f0142", color="mauve") for _, _, o in scored]

    def reply(self, text):
        if self.answered or not self.req:
            return
        self.answered = True
        path = self.req["reply"]

        def write():  # opening a FIFO blocks until the caller reads it
            try:
                with open(path, "w") as f:
                    f.write(text)
            except OSError:
                pass
        threading.Thread(target=write, daemon=True).start()

    def activate(self, row, mods):
        typed = self.panel.query() if self.panel else ""
        # Shift+Enter returns what you typed (dmenu's "custom entry").
        self.reply((typed if "shift" in mods and typed else util.strip_markup(row.data)
                    if self.req.get("markup") else row.data) + "\n")
        return True

    def key(self, name, row, mods):
        # Nothing matches what you typed: Enter returns the typed text.
        if name in ("Return", "KP_Enter") and row is None and self.panel and self.panel.query():
            self.reply(self.panel.query() + "\n")
            self.close()
            return True
        return False

    def closed(self):
        self.reply("")  # Esc: the caller gets nothing (exit 1)


class Vyom(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.plugins, self.panels, self.skipped = {}, {}, {}
        self.order = []
        self.last_args = {}
        self.warm_name = None   # the warm-up's panel (the launcher): always kept
        self.warm_queue = []    # kept panels still to warm up after it
        self.uses = None        # {tool: [unix times it opened]}, the last week (keeps)
        self.uses_dirty = False
        self.sway = None
        self.had_keys = set()     # transient panels that have had the keyboard (panel_active)
        for name, ptype, cb in (("open", "s", self.on_open), ("dmenu", "s", self.on_dmenu),
                                ("hide", "s", lambda _a, v: self.close_panel(v.get_string())),
                                ("quick", None, lambda *_: self.open("kendra", [])),
                                ("close", None, lambda *_: self.close_all()),
                                ("reload", None, self.on_reload), ("quit", None, lambda *_: self.quit())):
            a = Gio.SimpleAction.new(name, GLib.VariantType.new(ptype) if ptype else None)
            a.connect("activate", cb)
            self.add_action(a)

    # ------------------------------------------------------------- startup
    def do_startup(self):
        Gtk.Application.do_startup(self)
        self.hold()  # stay resident: the next key press is instant
        self.css = Gtk.CssProvider()
        self.conf = config.load()
        self.load_css()
        self.load_plugins()
        # Panels are windows (ADR 18); Vyom follows sway's events (no
        # polling) to place a panel as it maps and to tell tools when their
        # panel's workspace leaves the screen.
        self.sway = sway.Watch(self.on_workspaces, on_window=self.on_window, on_reload=self.window_rules)
        if self.sway.start():
            self.window_rules(first=True)
        else:
            self.sway = None

    def load_css(self):
        paths = [os.path.join(HERE, "style.css")]
        paths += [os.path.join(d, "style.css") for d in plugin_dirs() if os.path.exists(os.path.join(d, "style.css"))]
        css = [open(p).read() for p in paths]
        # [vyom] opacity: how much of the (blurred) desktop shows through.
        try:
            opacity = min(1.0, max(0.3, float(self.conf.get("vyom", {}).get("opacity", 0.72))))
        except (TypeError, ValueError):
            opacity = 0.72
        css.append(f".vyom-panel {{ background-color: alpha(@base, {opacity:.2f}); }}")
        user = os.path.join(os.path.dirname(config.PATH), "style.css")
        if os.path.exists(user):
            css.append(open(user).read())
        # [vyom] css: more stylesheets, last (a theme engine's colours, e.g.
        # varna's ~/.local/state/varna/vyom.css redefining @base, @mauve...).
        extra = self.conf.get("vyom", {}).get("css", [])
        for p in [extra] if isinstance(extra, str) else extra:
            p = os.path.expanduser(str(p))
            if os.path.exists(p):
                css.append(open(p).read())
        self.css.load_from_string("\n".join(css))
        set_keycap_colours("\n".join(css))   # key caps in the theme's colours too
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), self.css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def load_plugins(self):
        self.plugins = {"dmenu": DmenuPlugin(self, {})}
        self.order, self.skipped = [], {}
        disabled = set(self.conf.get("vyom", {}).get("disabled", []))
        for d in plugin_dirs():
            try:
                meta = read_meta(d)
                name = meta["name"]
            except (OSError, KeyError, tomllib.TOMLDecodeError) as e:
                log.error("%s: bad plugin.toml (%s)", d, e)
                continue
            if name in disabled or name in self.plugins:
                continue
            missing = [t for t in meta.get("requires", []) if not util.have(t)]
            if missing:
                self.skipped[name] = f"needs {', '.join(missing)}"
                continue
            try:
                if d not in sys.path:
                    sys.path.insert(0, d)
                mod = importlib.import_module(name)
                cls = mod.Plugin
                for k in ("title", "icon", "color"):
                    if not cls.__dict__.get(k) and meta.get(k):
                        setattr(cls, k, meta[k])
                cls.name = name
                p = cls(self, self.conf.get("plugin", {}).get(name, {}))
                ok, why = p.available()
            except Exception as e:  # one broken plugin must not stop the rest
                self.skipped[name] = f"failed to load: {e}"
                log.exception("plugin %s failed to load", name)
                continue
            if not ok:
                self.skipped[name] = why
                continue
            self.plugins[name] = p
            self.order.append(name)
        for name, why in self.skipped.items():
            log.info("plugin %s skipped: %s", name, why)

    def do_shutdown(self):
        if self.sway is not None:
            self.sway.stop()
        live.stop()     # its helpers (pactl subscribe) go with Vyom
        Gtk.Application.do_shutdown(self)

    def do_command_line(self, cmdline):
        args = cmdline.get_arguments()[1:]
        if (args[0] if args else "daemon") == "daemon":
            GLib.idle_add(self.prewarm)
        return 0

    def prewarm(self):
        """Build every panel now, so the first key press only shows one."""
        t0 = time.monotonic()
        # The live state (ADR 12): every source starts now and stays, panels
        # read it, other programs get it on D-Bus and in $XDG_RUNTIME_DIR.
        if self.conf.get("vyom", {}).get("live", True) is not False:
            live.export(self.get_dbus_connection())
            osd.export(self.get_dbus_connection())   # volume / brightness keys (ADR 15)
        for name in list(self.plugins):
            self.panel(name)
        log.info("built %d panels in %d ms", len(self.panels), (time.monotonic() - t0) * 1000)
        # Then, one idle step at a time (a key press in between is served
        # first): GTK's own first-window work, and each tool's caches. The
        # first opening otherwise paid for both: 0.6 s for the launcher on
        # a fast machine, seconds right after a boot.
        steps = [(n, self.plugins[n].prewarm) for n in self.order if n in self.plugins] + [("gtk", self.warm_gtk)]
        def step():
            if not steps:
                log.info("warmed up in %d ms", (time.monotonic() - t0) * 1000)
                # Starting leaves the C heap full of freed pages (GTK's
                # start-up, Mesa's shader compiler after a driver update:
                # 140 MB, 20 MB trimmed): give them back.
                GLib.timeout_add(1000, lambda: (util.trim_memory(), False)[1])
                return False
            name, fn = steps.pop(0)
            t = time.monotonic()
            try:
                fn()
                log.debug("prewarm %s: %d ms", name, (time.monotonic() - t) * 1000)
            except Exception:  # a tool's cache is never worth a crash
                log.exception("prewarm %s failed", name)
            return True
        GLib.idle_add(step, priority=GLib.PRIORITY_LOW)
        return False

    def warm_gtk(self):
        """One invisible first frame (Panel.warm_up) for the launcher, or
        the first tool without it: the one-time GTK work it does is shared
        by every panel. [vyom] warm_up = false turns it off."""
        if not self.order or self.conf.get("vyom", {}).get("warm_up", True) is False:
            return
        self.warm_name = "dvara" if "dvara" in self.plugins else self.order[0]
        # Then every other panel that keeps its surface (keep, keep_often),
        # one after another: it would make its surface on its first opening
        # anyway and keep it; made now, the first opening is as quick as the
        # next (bhava's emoji, kendra: 55-150 ms -> 10-20 ms).
        self.warm_queue = [n for n in self.order if n != self.warm_name and n in self.plugins and self.keeps(n)]
        self.panel(self.warm_name).warm_up()

    def warm_next(self):
        """The next kept panel's warm-up (Panel.end_warm_up calls this), while
        no panel has the keyboard: a panel you're using goes first."""
        if any(p.is_open() and p.is_active() for p in self.panels.values()):
            GLib.timeout_add(500, lambda: (self.warm_next(), False)[1])
            return False
        while getattr(self, "warm_queue", None):
            p = self.panel(self.warm_queue.pop(0))
            if not p.get_visible() and not p.get_realized():
                p.warm_up()
                return False
        return False

    # ------------------------------------------------- which panels stay warm
    WEEK = 7 * 86400

    def keeps(self, name):
        """True when a hidden panel keeps its surface for good (ADR 11):
        `keep` in its [plugin.<name>] (true or false wins), the warm-up's
        panel (the launcher), one named in [vyom] keep, or one opened at
        least [vyom] keep_often times (default 5, 0: off) in the last week."""
        own = self.conf.get("plugin", {}).get(name, {}).get("keep")
        if isinstance(own, bool):
            return own
        conf = self.conf.get("vyom", {})
        if name == self.warm_name or name in (conf.get("keep") or []):
            return True
        often = conf.get("keep_often", 5)
        if not isinstance(often, int) or isinstance(often, bool) or often <= 0:
            return False
        cut = time.time() - self.WEEK
        return sum(1 for t in self.load_uses().get(name, ()) if t > cut) >= often

    def load_uses(self):
        if self.uses is None:
            raw = util.load_state("vyom-uses", {})
            self.uses = {k: [t for t in v if isinstance(t, (int, float))][-64:]
                         for k, v in (raw.items() if isinstance(raw, dict) else ()) if isinstance(v, list)}
        return self.uses

    def note_use(self, name):
        """Counts an opening (in memory; written when the panel hides)."""
        uses = self.load_uses()
        cut = time.time() - self.WEEK
        uses[name] = [t for t in uses.get(name, []) if t > cut][-63:] + [int(time.time())]
        self.uses_dirty = True

    def save_uses(self):
        """Called after a panel hides, at idle: never on the way to a frame."""
        if self.uses_dirty and self.uses is not None:
            self.uses_dirty = False
            try:
                util.save_state("vyom-uses", self.uses)
            except OSError:
                pass
        return False

    def panel(self, name):
        if name not in self.panels:
            self.panels[name] = Panel(self, self.plugins[name])
        return self.panels[name]

    # ------------------------------------------------------------- actions
    def on_open(self, _a, param):
        argv = json.loads(param.get_string())
        self.open(argv[0], argv[1:])

    def slot(self, name):
        """The panel's slot (ADR 17): [plugin.<name>] slot, the tool's own
        `slot`, else from its anchor (kendra: top-right; none: center)."""
        plugin = self.plugins[name]
        conf = self.conf.get("plugin", {}).get(name, {})
        return slot_of(getattr(plugin, "anchor", ()) or (), conf.get("slot") or getattr(plugin, "slot", ""))

    def transient(self, name):
        own = self.conf.get("plugin", {}).get(name, {}).get("transient")
        return own if isinstance(own, bool) else bool(getattr(self.plugins[name], "transient", False))

    def open(self, name, args):
        """A tool's key (`vyom <tool>`, a bar click): opens its panel on the
        focused workspace. Open and focused here, the same key closes it;
        open here behind a window, it comes to the front; open on another
        workspace, it comes here as it is (it's one window: it can't be in
        two places)."""
        if name not in self.plugins:
            why = self.skipped.get(name, "not installed")
            util.notify("Vyom", f"{name}: {why}", icon="dialog-warning")
            return
        for q in self.panels.values():
            q.end_warm_up()
        same = self.last_args.get(name) == args
        p = self.panels.get(name)
        if p is not None and p.is_open():
            ws, focused, has_keys = self.where(p)
            log.debug("%s: open on %s (focused: %s), has the keyboard: %s", name, ws, focused, has_keys)
            if ws is not None and focused is not None and ws != focused:
                self.bring_here(p, focused)
                if same or not args:
                    return
            elif has_keys and same:
                self.close_panel(name)    # the same key again closes it
                return
            elif same or not args:
                self.focus(p)
                return
        self.last_args[name] = args
        self.note_use(name)
        t0 = time.monotonic()
        p = self.panel(name)
        self.fit_beside(p)
        p.show_panel(args)
        self.log_first_paint(p, name, t0)
        self.restyle()

    def log_first_paint(self, panel, name, t0):
        """How long from the key press reaching Vyom to the panel's first
        frame: debug normally, info when it's slow enough to notice."""
        clock = panel.get_frame_clock()
        if clock is None:
            return
        def painted(c, *_):
            c.disconnect(hid)
            ms = (time.monotonic() - t0) * 1000
            log.log(logging.INFO if ms > 150 else logging.DEBUG, "%s: first frame in %d ms", name, ms)
        hid = clock.connect("after-paint", painted)

    def on_dmenu(self, _a, param):
        self.last_args["dmenu"] = [param.get_string()]
        for q in self.panels.values():
            q.end_warm_up()
        p = self.panel("dmenu")
        self.fit_beside(p)
        p.show_panel([param.get_string()])
        self.restyle()

    def close_panel(self, name):
        """Closes one panel (Esc, its key, the tool's close())."""
        p = self.panels.get(name)
        if p is not None:
            p.hide_panel()
        self.had_keys.discard(name)
        self.restyle()

    def close_all(self):
        """Every panel, on every workspace (`close` on D-Bus, a reload)."""
        for p in self.panels.values():
            p.hide_panel()
        self.had_keys.clear()

    # --------------------------------------------- panels as windows (ADR 18)
    def window_rules(self, first=False):
        """Tells sway how Vyom's windows look: floating (a fixed size floats
        them anyway) with no border or title bar, as the panel is its own
        glass. Sent once per sway (a marker in $XDG_RUNTIME_DIR, so a Vyom
        restart doesn't add the rule again) and after each config reload,
        which drops rules made at runtime."""
        if self.sway is None or not self.sway.path:
            return
        mark = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp",
                            "vyom-rules-" + os.path.basename(self.sway.path))
        if first and os.path.exists(mark):
            return
        app_id = APP_ID.replace(".", "\\.")
        rule = f'for_window [app_id="^{app_id}$"] "floating enable, border none"'
        if sway.command(rule, self.sway.path):
            try:
                with open(mark, "w"):
                    pass
            except OSError:
                pass

    def tree(self):
        return sway.request(sway.GET_TREE, path=self.sway.path) if self.sway is not None else None

    def panel_of(self, con):
        """The panel a sway container is (by its title, "Vyom <Tool>")."""
        title = con.get("name")
        for p in self.panels.values():
            if p.con_id == con.get("id") or (title and p.get_title() == title):
                return p
        return None

    def window_of(self, p, tree):
        """(container, workspace node) of a panel's window in a tree."""
        for con, ws in sway.windows(tree, os.getpid()):
            if con.get("id") == p.con_id or con.get("name") == p.get_title():
                return con, ws
        return None, None

    def where(self, p):
        """(the panel's workspace name, the focused workspace's, whether
        the panel has sway's focus): (None, None, is_active) without sway,
        where every panel counts as here."""
        tree = self.tree()
        if tree is None:
            return None, None, p.is_active()
        con, ws = self.window_of(p, tree)
        if con is None:
            return None, None, p.is_active()
        return (ws or {}).get("name"), sway.focused_workspace(tree), bool(con.get("focused"))

    def focus(self, p):
        """Gives an open panel the keyboard and brings it to the front. GTK's
        present() asks through xdg-activation, which sway may refuse without
        a token: on sway, Vyom asks for it directly."""
        if self.sway is not None and p.con_id is not None \
                and sway.command(f"[con_id={p.con_id}] focus", self.sway.path):
            return
        p.present()

    def bring_here(self, p, focused):
        """A panel open on another workspace comes to this one, as it is."""
        cid = p.con_id
        if cid is None:
            con, _ws = self.window_of(p, self.tree())
            cid = (con or {}).get("id")
        if cid is None:
            self.focus(p)
            return
        log.debug("%s: brought from its workspace to %s", p.plugin.name, focused)
        sway.command(f"[con_id={cid}] move container to workspace {sway.quote(focused)}; [con_id={cid}] focus",
                     self.sway.path)

    def workspace_size(self):
        """The focused workspace's usable size (the screen less the bar)."""
        tree = self.tree()
        if tree is None:
            return None
        name = sway.focused_workspace(tree)
        found = []

        def walk(n):
            if n.get("type") == "workspace" and n.get("name") == name:
                found.append(n.get("rect") or {})
                return
            for c in n.get("nodes") or []:
                walk(c)
        walk(tree)
        r = found[0] if found else {}
        return (r.get("width", 0), r.get("height", 0)) if r else None

    def on_window(self, change, con):
        """Sway's window events for Vyom's own windows (sway.Watch)."""
        p = self.panel_of(con)
        if p is None:
            return
        if change in ("new", "title") and p.con_id != con.get("id"):
            # Sway says "new" before it knows the title; the title comes in
            # the same commit, before the first frame is drawn.
            p.con_id = con.get("id")
            self.place_new(p, con)
        elif change == "close":
            p.con_id = None
        elif change == "move":
            self.sync_parked()

    def place_new(self, p, con=None, fresh=True):
        """Where a panel goes as it maps: fullscreen (F11) a gap from the
        workspace's corner; a tool that anchors itself (kendra: top right,
        under the bar) at its corner; a centre panel centred (sway's own
        place for a new floating window), or beside an anchored panel open
        on this workspace so neither covers the other (places.clear_of).
        Only here: after that the window is yours to move."""
        tree = self.tree()
        if tree is None:
            return
        con, ws = self.window_of(p, tree)
        if con is None or ws is None:
            return
        cid = con.get("id")
        r, wr = con.get("rect") or {}, ws.get("rect") or {}
        size, screen = (r.get("width", 0), r.get("height", 0)), (wr.get("width", 0), wr.get("height", 0))
        if p.full:
            pos = (FULL_GAP, FULL_GAP)
        elif self.slot(p.plugin.name) != CENTER or p.anchored:
            x, y, _w, _h = edge_rect(self.slot(p.plugin.name), size, screen, p.home_margins)
            pos = (x, y)
        else:
            clear = clear_of(screen, size, self.edges_beside(p, tree, ws)) if fresh else None
            if clear is None:
                pos = "center"
            else:
                x, y, _w = clear
                pos = (x, y if y is not None else (screen[1] - size[1]) / 2)
        if pos == "center":
            sway.command(f"[con_id={cid}] move position center", self.sway.path)
        elif pos is not None:
            sway.command(f"[con_id={cid}] move position {int(pos[0])} {int(pos[1])}", self.sway.path)

    def edges_beside(self, p, tree, ws):
        """[(slot, (x, y, w, h))] of the anchored panels open on workspace
        node `ws` (other than p), relative to the workspace."""
        wr = ws.get("rect") or {}
        edges = []
        for other, ows in sway.windows(tree, os.getpid()):
            q = self.panel_of(other)
            if q is None or q is p or ows is None or ows.get("id") != ws.get("id"):
                continue
            slot = self.slot(q.plugin.name)
            if slot == CENTER or q.full:
                continue
            o = other.get("rect") or {}
            edges.append((slot, (o.get("x", 0) - wr.get("x", 0), o.get("y", 0) - wr.get("y", 0),
                                 o.get("width", 0), o.get("height", 0))))
        return edges

    def fit_beside(self, p):
        """Before a centre panel opens: its width, narrower only when an
        anchored panel open on this workspace leaves too little room beside
        it (places.clear_of, never below 640 px); place_new then puts it in
        that room."""
        if self.slot(p.plugin.name) != CENTER or p.anchored or p.full:
            return
        tree = self.tree()
        width = p.base_width
        if tree is not None:
            name = sway.focused_workspace(tree)
            ws = []

            def walk(n):
                if n.get("type") == "workspace" and n.get("name") == name:
                    ws.append(n)
                    return
                for c in n.get("nodes") or []:
                    walk(c)
            walk(tree)
            if ws:
                wr = ws[0].get("rect") or {}
                screen = (wr.get("width", 0), wr.get("height", 0))
                clear = clear_of(screen, (p.base_width, p.natural_size()[1]), self.edges_beside(p, tree, ws[0]))
                if clear is not None:
                    width = clear[2]
        p.set_width(width)

    def fullscreen_moved(self, p):
        """F11 changed the panel's size: once its new size reached sway,
        it goes to its place (place_new)."""
        clock = p.get_frame_clock()
        if clock is None or self.sway is None:
            return

        def painted(c, *_):
            c.disconnect(hid)
            GLib.timeout_add(40, lambda: (self.place_new(p, fresh=False), False)[1])
        hid = clock.connect("after-paint", painted)
        p.queue_draw()

    def sync_parked(self):
        """Tells tools whose panel's workspace left the screen (parked())
        or came back (unparked()); the windows themselves stay put."""
        open_ = [p for p in self.panels.values() if p.is_open()]
        if not open_ or self.sway is None:
            return
        tree = self.tree()
        if tree is None:
            return
        on_screen = set((self.sway.last or (None, {}, {}))[1].values())
        for p in open_:
            con, ws = self.window_of(p, tree)
            if con is None:
                continue
            if ws is None or ws.get("name") not in on_screen:
                p.park()
            else:
                p.unpark()

    def restyle(self):
        """The panel with the keyboard is the lit glass (a step brighter
        while other panels are open), the others quieter glass."""
        open_ = [p for p in self.panels.values() if p.is_open()]
        for p in open_:
            p.set_lit(p.is_active(), others=len(open_) > 1)

    def panel_active(self, panel):
        """A panel got or lost the keyboard. A transient one (`vyom dmenu`'s
        picker: a script waits for it) closes, answering nothing, when it
        loses it: it never lingers behind a window or on a workspace left."""
        name = panel.plugin.name
        log.debug("%s: %s the keyboard", name, "has" if panel.is_active() else "lost")
        self.restyle()
        if not self.transient(name) or not panel.is_open():
            return
        if panel.is_active():
            self.had_keys.add(name)
        elif name in self.had_keys:
            def check():
                if panel.is_open() and not panel.is_active():
                    log.debug("%s: lost the keyboard: closed", name)
                    self.close_panel(name)
                return False
            GLib.timeout_add(80, check)

    def on_workspaces(self, focused, visible, ids):
        """Sway's workspaces changed (sway.Watch)."""
        log.debug("sway: workspace %s, on screen %s", focused, visible)
        self.sync_parked()

    def on_reload(self, *_):
        """Re-reads config.toml and the CSS; panels rebuild."""
        self.close_all()
        for p in self.panels.values():
            p.release_card()   # a plugin's cached card must outlive its panel
            p.destroy()
        self.panels = {}
        self.conf = config.load()
        self.load_css()
        for name, p in list(self.plugins.items()):
            p.conf = self.conf.get("plugin", {}).get(name, {})
        GLib.idle_add(self.prewarm)


def main(argv=None):
    argv = list(argv if argv is not None else sys.argv)
    debug = "--debug" in argv
    if debug:
        argv.remove("--debug")
    vlog.setup("vyom", debug=debug or None)
    log.info("vyom %s starting", VERSION)
    # Started before the session has a display (D-Bus activated by an early
    # notification, for akashvani, before sway's environment reached systemd):
    # GTK would come up with no screen and serve nothing. Exit instead, so the
    # unit's Restart= (or the session starting it) brings it back with one.
    if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")) or Gdk.Display.get_default() is None:
        log.error("no display yet (WAYLAND_DISPLAY isn't set): exiting; the session starts Vyom again")
        return 1
    return Vyom().run(argv)


if __name__ == "__main__":
    sys.exit(main())
