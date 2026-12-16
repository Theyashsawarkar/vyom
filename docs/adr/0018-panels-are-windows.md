# 18. Panels are windows

**Status:** Accepted (supersedes ADR 3 for panels, and ADR 17's parking, slots and keyboard)  
**Date:** 2026-12-10

## Context

Every panel was a wlr-layer-shell surface (ADR 3). A layer surface belongs to a screen, not a workspace, so a panel was on every workspace at once. ADR 17 worked around that: Vyom followed sway's workspace events and hid a panel when you left its workspace, then showed it again when you came back. That fell short in two ways. First, it was still a surface over the whole screen. Sway drew the switch a frame before Vyom hid the panel, and a panel was never part of the workspace. Second, you couldn't move it, because a layer surface sits where its anchors and margins put it. The user asked for panels that stay on the workspace where they are and move like any other window, followed religiously. A window that follows you can cover the one you went to: dvarapala's approval window (a sticky window, with its own `sticky enable` rule in sway's config) hid the browser the user had to get a secret from.

Measured in a headless SwayFX 0.6 (sway 1.12) with GTK 4.24:

- An undecorated GTK window with a fixed size (`set_resizable(False)`: GTK gives the same minimum and maximum size) floats by itself, and sway centres it on the focused workspace. It stays on that workspace when you switch away, `move position` and `move container to workspace` work on it, and changing its size request resizes it in place.
- `for_window` works at runtime over IPC, but only with its commands quoted, as in `for_window [app_id="..."] "floating enable, border none"`. Without the quotes the comma ends the rule, and `border none` runs at once on whatever has focus. Rules added at runtime are dropped when sway reloads its config.
- Sway reports a window's `new` event before it knows the title. The `title` event comes in the same commit, before the first frame is drawn.
- Opening is slower. From the key reaching Vyom to the first frame (headless, warm), these went from layer surfaces to windows: the launcher 16-23 ms to 29-58, the emoji picker 20 to 66, the clipboard 7 to 29, the calculator 12 to 97 (its first opening). A window waits for the compositor's first configure before it can draw, and a layer surface didn't.

## Decision

**A panel is an ordinary window.** It's a toplevel with app_id `dev.vayu.Vyom`, the title `Vyom <Tool>`, no decorations (the panel is its own glass) and a fixed size. Sway keeps it on its workspace, focuses it, stacks it and lets you move it. Vyom never hides, shows or moves an open panel because of a workspace change. Nothing about a panel may follow you to another workspace: it is never sticky and never a layer surface. That's a rule in Vyom's and Vayu's CLAUDE.md.

**Vyom places a panel only as it opens.** On sway it follows the window events of its own process (`pid`) on the IPC socket it already reads (ADR 17). When a panel's window appears (on `new`, or on `title` once its name is known), Vyom puts it in place:

- F11: a gap from the workspace's corner.
- A tool that anchors itself: its corner or edge on the workspace (kendra at the top right, under the bar).
- A centre panel: where sway centres it, unless an anchored panel is open on the same workspace. Then it opens in the room beside that panel (`places.clear_of`), narrower before it maps if the room is too small, never below 640 px.

After that the window belongs to the user. Vyom also adds one runtime rule per sway, `floating enable, border none`, and adds it again after each config reload. A marker in `$XDG_RUNTIME_DIR` stops a restarted Vyom from adding it twice. Glass (blur, corners, shadow) is the compositor's job: a `for_window` line in Vayu's sway config.

**Keys.** `vyom <tool>`:

- Panel closed: it opens on this workspace.
- Open and focused (going by sway's focus, not GTK's): it closes.
- Open behind a window here: it gets the focus.
- Open on another workspace: it moves here as it is. A panel is one window, so it can't be in two places, and the key was pressed here.

`Esc` closes the focused panel. The lit glass follows GTK's `is-active`. A transient panel (`vyom dmenu`'s picker) closes, answering nothing, when it loses the keyboard. Covering, slots that hold one panel, the exclusive/none keyboard dance, raising through the top layer and the settle timers are all gone, because a window has none of those problems.

**Parked** now means only that the panel's workspace is off screen. The window stays where it is, and the tool's `parked()` and `unparked()` still run, so scans and fast readings pause.

**Warm-up.** A window can't be drawn off screen. So a panel's warm-up lends its contents for one frame to a single hidden layer surface (the warm host: off screen, on the bottom layer, taking no keys), then takes them back. GTK 4.24's renderer caches (pipelines, glyphs, icon textures) belong to the display's GPU device and are shared by every surface.

## Consequences

- A panel never follows you to another workspace, and moves, resizes and changes workspace like any window, with the compositor's own keys. A workspace moved to another monitor takes its panels with it, as it does any window.
- Opening a panel costs one configure round trip more than before (numbers above). Fast enough to feel instant, but slower. If it ever matters, a closed panel could stay mapped in the scratchpad and be shown with one IPC command, without a new surface.
- Placement costs one `GET_TREE` (1-2 ms) when a panel maps; a key for a panel that's already open costs one more.
- `[vyom] follow_workspaces` is gone. There's nothing to follow.
- On other compositors a panel is a floating window the compositor places itself (usually centred). Only sway gets the corner and beside-placement.
- Tools are unchanged. `Panel.set_keys`, `raise_up`, `set_output`, `set_clear` and `places.Places` / `Settle` are removed. No tool used them.
