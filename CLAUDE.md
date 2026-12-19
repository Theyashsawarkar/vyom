# Vyom -- notes for agents

The runtime for Vayu's panels (the wofi replacement). Python + GTK 4
(gtk4-layer-shell only for the warm-up host, the OSD and notifications). Its own repo, pulled into Vayu (github.com/Theyashsawarkar/vayu,
whose CLAUDE.md "Plugins" rules apply). Each tool (dvara, ganit, smriti,
bhava, tarang, setu, doot, patra, akashvani, raga, mudra, urja, vishram,
kendra) is a separate repo: never put a tool's code here. Vyom must work
on any layer-shell compositor without Vayu.

- **A panel is a window and stays on its workspace** (a rule, no
  exceptions; ADR 18): every panel is an ordinary floating window
  (undecorated, fixed size, app_id `dev.vayu.Vyom`, title `Vyom <Tool>`)
  that stays on the workspace it opened on and moves, resizes for F11 and
  goes to another workspace like any window. Never make a panel a layer
  surface, sticky, or anything that follows the user to another workspace
  or hides and re-shows it on a workspace switch: sway keeps it where it
  is. Vyom only places a panel as it maps (centred, its corner, beside an
  anchored one) and never moves an open one again; the only thing that
  moves a panel across workspaces is the user, or its own key pressed on
  another workspace (it comes there, as it is). Layer surfaces are only
  for what isn't used: the OSD, notification toasts, the warm-up host.
  Test it headless: open, switch workspace, check `get_tree`.
- `bin/vyom` is the launcher: with Vyom running it only sends a D-Bus
  action (org.gtk.Actions on dev.vayu.Vyom: open, dmenu, close, reload,
  quit), no GTK; `vyom daemon` re-execs itself with gtk4-layer-shell in
  LD_PRELOAD (required before GTK loads, for the OSD and toasts) and starts
  `vyom.app`.
- `vyom/app.py`: the single-instance Gtk.Application (stays resident),
  plugin loading, the built-in `dmenu` tool. `vyom/panel.py`: the one
  window class every tool shows in. `vyom/plugin.py`: the API (Row,
  Section, Hint, Plugin). `vyom/ui.py` / `vyom/util.py`: helpers.
  `vyom/style.css`: the shared look (tools add their own style.css).
- The API is a contract with 14 repos: change it compatibly (new optional
  hooks/attributes), and bump `vyom` in tools' plugin.toml when they need
  something new.
- Never block the GTK main loop on a command: search() runs in a thread;
  everything else uses panel.background(work, then) and touches widgets
  only in `then`.
- Every key has a `# keybind: Vyom/<scope> | <keys> | <Verb> ...` line
  (Vayu's keybinding search reads them) and is in the README.
- Every change: CHANGELOG.md entry; releases are tags with `VERSION` in
  `vyom/__init__.py`. `python -m py_compile vyom/*.py bin/vyom` must pass.
- Test live without touching the user's screen: a headless sway
  (WLR_BACKENDS=headless) with its own D-Bus session (`dbus-run-session`)
  running `bin/vyom daemon` and `bin/vyom <tool>`, `grim` for screenshots,
  `wtype -s 250` for keys (without the delay wtype can drop the first key).
  Never restart the user's own Vyom to test. Errors: the headless daemon's
  stderr, or `journalctl --user -u vyom -u vyom-daemon -b | grep -A20 Traceback`.
- The website (docs/, GitHub Pages) is generated: after changing README.md, CHANGELOG.md or docs/adr/, run `python3 scripts/build-site.py` and commit docs/ (CI checks it). A significant design decision gets a new ADR in docs/adr/ (next number; supersede, never rewrite).
