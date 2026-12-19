"""Where panels open (places.py, ADR 17/18): slots, clear_of; sway IPC.
Pure: no GTK, no sway."""
import json
import sys
import unittest
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vyom import sway  # noqa: E402
from vyom.places import CENTER, clear_of, edge_rect, slot_of  # noqa: E402

TR = "top-right"


class Slots(unittest.TestCase):
    def test_from_anchor(self):
        self.assertEqual(slot_of(()), CENTER)
        self.assertEqual(slot_of(("top", "right")), TR)
        self.assertEqual(slot_of(("right", "top")), TR)
        self.assertEqual(slot_of(("top",)), "top")
        self.assertEqual(slot_of(("bottom", "left")), "bottom-left")
        self.assertEqual(slot_of(("top", "bottom")), CENTER)        # stretched: no edge
        self.assertEqual(slot_of(("top", "left", "right")), "top")

    def test_override(self):
        self.assertEqual(slot_of(("top", "right"), "center"), CENTER)
        self.assertEqual(slot_of((), "Centre"), CENTER)
        self.assertEqual(slot_of((), "top-right"), TR)
        self.assertEqual(slot_of((), "right top"), TR)
        self.assertEqual(slot_of((), "top_left"), "top-left")
        self.assertEqual(slot_of(("top", "right"), ""), TR)        # empty: the anchor's
        self.assertEqual(slot_of(("top", "right"), None), TR)


class ClearOf(unittest.TestCase):
    """A centre panel beside an edge panel (the user's 1920x1080: dvara
    1125x650 centred, kendra ~440x580 at the top right)."""
    S = (1920, 1080)
    KENDRA = edge_rect("top-right", (438, 580), (1920, 1080), {"top": 6, "right": 8})

    def test_edge_rect(self):
        self.assertEqual(self.KENDRA, (1474, 6, 438, 580))
        self.assertEqual(edge_rect("bottom-left", (100, 50), (1000, 800)), (0, 750, 100, 50))
        self.assertEqual(edge_rect("top", (100, 50), (1000, 800), {"top": 4}), (450, 4, 100, 50))

    def test_no_overlap_stays_centred(self):
        small = edge_rect("top-right", (200, 100), self.S)
        self.assertIsNone(clear_of(self.S, (1125, 650), [("top-right", small)]))
        self.assertIsNone(clear_of(self.S, (1125, 650), []))

    def test_moves_left_of_kendra(self):
        x, y, w = clear_of(self.S, (1125, 650), [("top-right", self.KENDRA)])
        self.assertEqual(w, 1125)                       # it fits: same width
        self.assertIsNone(y)                            # still centred vertically
        self.assertLessEqual(x + w, self.KENDRA[0] - 12)  # a gap from kendra
        self.assertGreaterEqual(x, 0)
        self.assertEqual(x, round(12 + (1474 - 12 - 12 - 1125) / 2))   # centred in the free area

    def test_shrinks_when_narrow(self):
        s = (1280, 800)
        k = edge_rect("top-right", (438, 580), s, {"top": 6, "right": 8})
        x, y, w = clear_of(s, (1125, 650), [("top-right", k)])
        self.assertLess(w, 1125)
        self.assertLessEqual(x + w, k[0] - 12)
        self.assertGreaterEqual(x, 12)                  # its usual gap from the screen's edge
        self.assertGreaterEqual(w, 640)

    def test_never_below_minimum(self):
        s = (1000, 800)
        k = edge_rect("top-right", (438, 580), s)
        x, y, w = clear_of(s, (900, 600), [("top-right", k)])
        self.assertEqual(w, 640)                         # overlaps rather than unusable

    def test_left_edge_and_both(self):
        left = edge_rect("left", (500, 900), self.S)
        x, y, w = clear_of(self.S, (1125, 650), [("left", left)])
        self.assertGreaterEqual(x, 500 + 12)
        both = [("left", left), ("top-right", self.KENDRA)]
        x, y, w = clear_of(self.S, (1125, 650), both)
        self.assertGreaterEqual(x, 512)
        self.assertLessEqual(x + w, self.KENDRA[0] - 12)
        self.assertEqual(w, 1474 - 12 - 512)            # narrower: the room between them

    def test_top_edge_moves_down(self):
        top = edge_rect("top", (1600, 300), self.S, {"top": 6})
        x, y, w = clear_of(self.S, (1125, 650), [("top", top)])
        self.assertGreaterEqual(y, 306 + 12)
        self.assertEqual(w, 1125)


class SwayIpc(unittest.TestCase):
    def test_roundtrip_and_partial(self):
        a = sway.pack(sway.GET_WORKSPACES, b"[]")
        b = sway.pack(sway.EV_WORKSPACE, json.dumps({"change": "focus"}))
        msgs, rest = sway.unpack(a + b[:5])
        self.assertEqual(msgs, [(sway.GET_WORKSPACES, b"[]")])
        msgs, rest = sway.unpack(rest + b[5:])
        self.assertEqual(rest, b"")
        self.assertEqual(msgs[0][0], sway.EV_WORKSPACE)

    def test_garbage(self):
        with self.assertRaises(ValueError):
            sway.unpack(b"HTTP/1.1 200 OK\r\n\r\n")

    def test_summarize(self):
        ws = [{"id": 4, "name": "1", "visible": True, "focused": False, "output": "A"},
              {"id": 7, "name": "2", "visible": False, "focused": False, "output": "A"},
              {"id": 9, "name": "3", "visible": True, "focused": True, "output": "B"}]
        self.assertEqual(sway.summarize(ws), ("3", {"A": "1", "B": "3"}, {4: "1", 7: "2", 9: "3"}))

    def test_watch_asks_once_per_burst(self):
        got = []
        w = sway.Watch(lambda *a: got.append(a), path="/nonexistent")
        sent = []
        w.sock = type("S", (), {"sendall": lambda self, b: sent.append(b)})()
        w.asked = False
        w.handle(sway.EV_WORKSPACE, json.dumps({"change": "focus"}).encode())
        w.handle(sway.EV_WORKSPACE, json.dumps({"change": "focus"}).encode())
        w.handle(sway.EV_WORKSPACE, json.dumps({"change": "urgent"}).encode())
        self.assertEqual(len(sent), 1)
        w.handle(sway.GET_WORKSPACES, json.dumps([{"id": 1, "name": "2", "visible": True,
                                                    "focused": True, "output": "A"}]).encode())
        self.assertEqual(got, [("2", {"A": "2"}, {1: "2"})])
        w.handle(sway.EV_OUTPUT, b'{"change": "unspecified"}')
        self.assertEqual(len(sent), 2)
        w.sock = None
        w.handle(sway.EV_SHUTDOWN, b'{"change": "exit"}')

    def test_focus_event_tells_at_once(self):
        got = []
        w = sway.Watch(lambda *a: got.append(a), path="/nonexistent")
        w.sock = type("S", (), {"sendall": lambda self, b: None})()
        w.handle(sway.GET_WORKSPACES, json.dumps([
            {"id": 1, "name": "1", "visible": True, "focused": True, "output": "A"},
            {"id": 3, "name": "3", "visible": True, "focused": False, "output": "B"}]).encode())
        ev = {"change": "focus", "current": {"id": 2, "name": "2", "output": "A"}, "old": {"id": 1, "name": "1"}}
        w.handle(sway.EV_WORKSPACE, json.dumps(ev).encode())
        self.assertEqual(got[-1], ("2", {"A": "2", "B": "3"}, {1: "1", 3: "3", 2: "2"}))
        n = len(got)
        w.handle(sway.GET_WORKSPACES, json.dumps([   # the same again: not told twice
            {"id": 1, "name": "1", "visible": False, "focused": False, "output": "A"},
            {"id": 2, "name": "2", "visible": True, "focused": True, "output": "A"},
            {"id": 3, "name": "3", "visible": True, "focused": False, "output": "B"}]).encode())
        self.assertEqual(len(got), n)

    def test_socket_path(self):
        self.assertIsNone(sway.socket_path({}))
        self.assertEqual(sway.socket_path({"SWAYSOCK": __file__}), __file__)



class SwayWindows(unittest.TestCase):
    """Panels are windows (ADR 18): finding Vyom's own in sway's tree."""
    TREE: ClassVar[dict] = {"type": "root", "nodes": [{"type": "output", "name": "OUT-1", "nodes": [
        {"type": "workspace", "name": "1", "id": 10, "nodes": [
            {"type": "con", "id": 11, "pid": 99, "name": "kitty", "nodes": [], "focused": False}],
         "floating_nodes": [
            {"type": "floating_con", "id": 12, "pid": 7, "name": "Vyom Apps", "nodes": [], "focused": True}]},
        {"type": "workspace", "name": "2", "id": 20, "nodes": [], "floating_nodes": [
            {"type": "floating_con", "id": 21, "pid": 7, "name": "Vyom Quick settings", "nodes": []}]}]},
        {"type": "output", "name": "__i3", "nodes": [
            {"type": "workspace", "name": "__i3_scratch", "nodes": [], "floating_nodes": [
                {"type": "floating_con", "id": 31, "pid": 7, "name": "Vyom Clipboard", "nodes": []}]}]}]}

    def test_windows_of_pid(self):
        got = {c["name"]: (ws or {}).get("name") for c, ws in sway.windows(self.TREE, 7)}
        self.assertEqual(got, {"Vyom Apps": "1", "Vyom Quick settings": "2", "Vyom Clipboard": None})
        self.assertEqual(sway.windows(self.TREE, 1234), [])
        self.assertEqual(sway.windows(None, 7), [])

    def test_focused_workspace(self):
        self.assertEqual(sway.focused_workspace(self.TREE), "1")
        self.assertIsNone(sway.focused_workspace(None))

    def test_quote(self):
        self.assertEqual(sway.quote('a "b" \\c'), '"a \\"b\\" \\\\c"')

    def test_window_events_only_ours(self):
        seen, reloads = [], []
        w = sway.Watch(lambda *a: None, path="/nonexistent", on_window=lambda ch, con: seen.append((ch, con["id"])),
                       on_reload=lambda: reloads.append(1))
        w.pid = 7
        w.handle(sway.EV_WINDOW, json.dumps({"change": "new", "container": {"id": 5, "pid": 7}}).encode())
        w.handle(sway.EV_WINDOW, json.dumps({"change": "new", "container": {"id": 6, "pid": 8}}).encode())
        w.handle(sway.EV_WORKSPACE, json.dumps({"change": "reload"}).encode())
        self.assertEqual(seen, [("new", 5)])
        self.assertEqual(reloads, [1])

if __name__ == "__main__":
    unittest.main()
