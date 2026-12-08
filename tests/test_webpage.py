"""The control page's layout: tabs, the bottom status line and the pop-up joystick.

There's no browser in the tests, so this checks the page's structure: every element the
script looks up exists, every tab has its panel, and the controls meant to be always
reachable (joystick, stop) aren't inside a tab.
"""

import re
import unittest
from html.parser import HTMLParser

from borkedsight.web import PAGE


class _Elements(HTMLParser):
    """Each element with an id: its attributes and the ids of the elements around it."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
            "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.stack: list[tuple[str, str | None]] = []
        self.by_id: dict[str, dict] = {}
        self.tab_buttons: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            self.by_id[a["id"]] = {"attrs": a, "parents": [i for _, i in self.stack if i]}
        if "data-tab" in a:
            self.tab_buttons.append(a["data-tab"])
        if tag not in self.VOID:
            self.stack.append((tag, a.get("id")))

    def handle_endtag(self, tag):
        while self.stack:
            if self.stack.pop()[0] == tag:
                break


class ControlPageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PAGE.read_text(encoding="utf-8")
        cls.page = _Elements()
        cls.page.feed(cls.html)
        cls.script = cls.html.split("<script>", 1)[1]

    def test_every_id_the_script_uses_exists(self):
        used = set(re.findall(r"\$\('([\w-]+)'\)", self.html))
        for ids in re.findall(r"for \(const id of \[([^\]]*)\]", self.script):
            used.update(re.findall(r"'([\w-]+)'", ids))
        missing = sorted(used - set(self.page.by_id))
        self.assertEqual(missing, [])

    def test_each_tab_has_a_panel_and_only_the_first_shows(self):
        tabs = self.page.tab_buttons
        self.assertEqual(tabs, ["control", "goto", "calibrate", "camera", "log"])
        for i, name in enumerate(tabs):
            panel = self.page.by_id.get("tab-" + name)
            self.assertIsNotNone(panel, name)
            self.assertEqual("hidden" in panel["attrs"], i > 0, name)

    def test_joystick_stop_and_status_line_are_outside_the_tabs(self):
        for el in ("joy", "pad", "joybtn", "bar", "barstate", "barmsg", "barstop"):
            parents = self.page.by_id[el]["parents"]
            self.assertFalse([p for p in parents if p.startswith("tab-")], f"{el} is inside {parents}")
        self.assertEqual(self.page.by_id["barstop"]["attrs"]["onclick"], "stopMount()")

    def _function(self, name):
        return re.search(r"function %s\([^)]*\) \{(.*?)\n\}" % name, self.script, re.S).group(1)

    def test_closing_the_joystick_stops_a_move(self):
        self.assertIn("jogEnd()", self._function("toggleJoy"))

    def test_joystick_panel_moves_keyboard_focus(self):
        body = self._function("toggleJoy")
        self.assertIn("$('joyclose').focus(", body)
        self.assertIn("$('joybtn').focus(", body)

    def test_stop_buttons_end_a_joystick_drag_before_aborting(self):
        # With a finger still on the pad, the drag's heartbeat would start the mount again.
        markup = self.html.split("<script>", 1)[0]
        self.assertEqual(markup.count('onclick="stopMount()"'), 2)    # Control tab + bottom bar
        self.assertNotIn("abort", markup.replace('class="danger" onclick="stopMount()">Abort', ""))
        body = self._function("stopMount")
        self.assertLess(body.index("jogEnd()"), body.index("act('abort')"))
        self.assertNotIn("act('abort')", self.script.replace(body, ""))

    def test_an_older_status_answer_never_replaces_a_newer_one(self):
        body = self._function("refresh")
        guard = body.index("if (seq < refreshMin) return;")
        self.assertLess(guard, body.index("'offline'"))     # errors too
        self.assertLess(guard, body.index("focusState(seq, s)"))

    def test_status_asked_for_before_an_action_is_answered_is_not_shown(self):
        # e.g. a poll from before Stop must not show the focus loop running again
        act = self._function("act")
        self.assertLess(act.index("await r.json()"), act.index("refreshMin = refreshSent + 1"))
        self.assertLess(act.index("refreshMin = refreshSent + 1"), act.index("return ok"))

    def test_focus_loop_has_one_toggle_button(self):
        self.assertNotIn("act('stop'", self.html.split("<script>", 1)[0])   # no separate stop button
        self.assertIn("toggleFocus()", self.page.by_id["focusbtn"]["attrs"]["onclick"])
        body = self._function("toggleFocus")
        self.assertIn("act('stop'", body)
        self.assertIn("act('focus'", body)

    def test_an_accepted_focus_start_counts_as_running_until_the_status_says_otherwise(self):
        # The server first lets the task it replaced clean up, so "focusing" can show late.
        toggle = self._function("toggleFocus")
        self.assertIn("act('focus', { exposure_s: $('fexp').value }, false)", toggle)  # no refresh yet...
        self.assertLess(toggle.index("focusPending = true"), toggle.index("await refresh()"))  # ...until this
        self.assertIn("focusPending = false", toggle.split("act('stop'")[0])
        # The tap lock covers the start/stop request only, not the status refresh after it.
        self.assertIn("act('stop', null, false)", toggle)
        self.assertLess(toggle.index("focusSending = false"), toggle.index("await refresh()"))
        self.assertEqual(toggle.count("await refresh()"), 1)
        state = self._function("focusState")
        self.assertIn("seq > focusPendingAfter", state)    # only a status asked for afterwards ends it
        self.assertIn("|| focusPending", state)
        # ... and only while it still shows the task the loop is waiting on: another task that
        # replaced the waiting loop must not be stopped by a tap on the focus button.
        self.assertIn("s.state === focusPendingOver", state)
        self.assertIn("focusPendingOver = busyState", toggle)
        self.assertIn("performance.now() - focusPendingT > 12000", state)   # cleanup waits <= 10 s

    def test_tabs_are_one_tab_stop_with_arrow_keys(self):
        self.assertIn("b.tabIndex = on ? 0 : -1", self._function("showTab"))
        for key in ("ArrowLeft", "ArrowRight", "Home", "End"):
            self.assertIn(key + ":", self.script)
        self.assertIn("aria-controls", self.script)

    def test_moved_sections_are_in_their_tabs(self):
        where = {"state": "tab-control", "unpark": "tab-control", "align": "tab-control",
                 "ra": "tab-goto", "preview": "tab-camera", "fexp": "tab-camera", "log": "tab-log"}
        for el, tab in where.items():
            self.assertIn(tab, self.page.by_id[el]["parents"], el)


if __name__ == "__main__":
    unittest.main()
