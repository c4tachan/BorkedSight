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
        self.assertIn("act('abort')", self.page.by_id["barstop"]["attrs"]["onclick"])

    def test_closing_the_joystick_stops_a_move(self):
        body = re.search(r"function toggleJoy\(open\) \{(.*?)\n\}", self.script, re.S).group(1)
        self.assertIn("jogEnd()", body)

    def test_focus_loop_has_one_toggle_button(self):
        self.assertNotIn("act('stop')", self.html.split("<script>", 1)[0])   # no separate stop button
        self.assertIn("toggleFocus()", self.page.by_id["focusbtn"]["attrs"]["onclick"])
        body = re.search(r"function toggleFocus\(\) \{(.*?)\n\}", self.script, re.S).group(1)
        self.assertIn("act('stop')", body)
        self.assertIn("act('focus'", body)
        self.assertIn("showFocus()", re.search(r"async function refresh\(\) \{(.*?)\n\}", self.script, re.S).group(1))

    def test_moved_sections_are_in_their_tabs(self):
        where = {"state": "tab-control", "unpark": "tab-control", "align": "tab-control",
                 "ra": "tab-goto", "preview": "tab-camera", "fexp": "tab-camera", "log": "tab-log"}
        for el, tab in where.items():
            self.assertIn(tab, self.page.by_id[el]["parents"], el)


if __name__ == "__main__":
    unittest.main()
