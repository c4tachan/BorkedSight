"""The pages' layout: the control page's tabs and bottom status line, the sky page, and the
pop-up joystick both of them have.

There's no browser in the tests, so this checks the page's structure: every element the
script looks up exists, every tab has its panel, and the controls meant to be always
reachable (joystick, stop) aren't inside a tab.
"""

import re
import unittest
from html.parser import HTMLParser

from borkedsight.web import CONFIG_PAGE, PAGE, SHARED_FILES, SKY_PAGE

JOYSTICK = PAGE.with_name("joystick.js")


class _Elements(HTMLParser):
    """Each element with an id: its attributes and the ids of the elements around it."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
            "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.stack: list[tuple[str, str | None]] = []
        self.by_id: dict[str, dict] = {}
        self.duplicate_ids: list[str] = []
        self.tab_buttons: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            if a["id"] in self.by_id:
                self.duplicate_ids.append(a["id"])
            self.by_id[a["id"]] = {"attrs": a, "parents": [i for _, i in self.stack if i]}
        if "data-tab" in a:
            self.tab_buttons.append(a["data-tab"])
        if tag not in self.VOID:
            self.stack.append((tag, a.get("id")))

    def handle_endtag(self, tag):
        while self.stack:
            if self.stack.pop()[0] == tag:
                break


def _parse(path):
    html = path.read_text(encoding="utf-8")
    page = _Elements()
    page.feed(html)
    return html, page


def _function(script, name):
    return re.search(r"function %s\([^)]*\) \{(.*?)\n\}" % name, script, re.S).group(1)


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
        return _function(self.script, name)

    def test_loads_the_joystick_before_its_own_script(self):
        self.assertLess(self.html.index('<script src="/joystick.js"></script>'), self.html.index("<script>"))
        self.assertIn('<link rel="stylesheet" href="/joystick.css">', self.html)
        self.assertIn("fillRates(s.slew_rates || [])", self.script)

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
        self.assertLess(guard, body.index("focusState(s)"))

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

    def test_focus_button_follows_the_task_number_of_the_loop(self):
        # The status names the focus loop's task while the current task is one; the button
        # shows exactly that (not the state, which can say "focusing" while a task that
        # replaced the loop waits for its cleanup), and Stop names the task it shows.
        toggle = self._function("toggleFocus")
        self.assertIn("act('focus', { exposure_s: $('fexp').value }, false)", toggle)
        self.assertIn("runningTask = j.task", toggle)       # shown running at once after a start
        self.assertIn("const task = runningTask", toggle)
        self.assertIn("act('stop', { task }, false)", toggle)
        # The tap lock covers the start/stop request only, not the status refresh after it.
        self.assertLess(toggle.index("focusSending = false"), toggle.index("await refresh()"))
        self.assertEqual(toggle.count("await refresh()"), 1)
        state = self._function("focusState")
        self.assertIn("runningTask = s.focus_task || 0", state)
        self.assertNotIn("s.state", state)
        self.assertNotIn("performance.now()", toggle + state)   # no timers: the task number decides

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


class JoystickTest(unittest.TestCase):
    """joystick.js, which the control page and the sky page share."""

    @classmethod
    def setUpClass(cls):
        cls.script = JOYSTICK.read_text(encoding="utf-8")

    def test_both_pages_have_every_element_it_uses(self):
        used = set(re.findall(r"J\('([\w-]+)'\)", self.script))
        self.assertIn("pad", used)
        for path in (PAGE, SKY_PAGE):
            _, page = _parse(path)
            self.assertEqual(sorted(used - set(page.by_id)), [], path.name)

    def test_ids_are_unique_on_every_page(self):
        # getElementById finds only the first: the sky page's top bar was once id "top", the
        # joystick's speed list too, so the joystick filled the top bar with slew rate names.
        for path in (PAGE, SKY_PAGE, PAGE.with_name("config.html")):
            _, page = _parse(path)
            self.assertEqual(page.duplicate_ids, [], path.name)

    def test_it_is_served(self):
        self.assertEqual(sorted(SHARED_FILES), ["/joystick.css", "/joystick.js"])
        for name in SHARED_FILES:
            self.assertTrue(PAGE.with_name(name[1:]).is_file(), name)

    def test_closing_the_joystick_stops_a_move(self):
        self.assertIn("jogEnd()", _function(self.script, "toggleJoy"))

    def test_joystick_panel_moves_keyboard_focus(self):
        body = _function(self.script, "toggleJoy")
        self.assertIn("J('joyclose').focus(", body)
        self.assertIn("J('joybtn').focus(", body)

    def test_marks_the_page_while_open(self):
        # The sky page shrinks its bottom panels meanwhile, so the pad fits on a small phone.
        self.assertIn("document.body.classList.toggle('joy-open', open)", _function(self.script, "toggleJoy"))

    def test_fits_the_visible_screen(self):
        # iPhone Safari's vh is the height with its toolbars hidden: the panel's top, with the
        # pad, went off the screen (issue #12). dvh, after a vh line for older browsers.
        css = PAGE.with_name("joystick.css").read_text(encoding="utf-8")
        css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        for rule, prop in (("#joy > div", "max-height"), ("#pad", "width")):
            body = css.split(rule + " {", 1)[1].split("}", 1)[0]
            values = re.findall(r"(?<![\w-])%s:([^;]*)" % prop, body)
            self.assertEqual(len(values), 2, rule)
            self.assertIn("vh", values[0], rule)
            self.assertNotIn("dvh", values[0], rule)
            self.assertIn("100dvh - var(--barh)", values[1], rule)

    def test_it_never_aborts_on_its_own(self):
        # Each page's Stop does that, after jogEnd(); the joystick only ever sends joystick moves.
        self.assertEqual(re.findall(r"fetch\('([^']+)'", self.script), ["/api/joystick"])


class SkyPageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html, cls.page = _parse(SKY_PAGE)
        cls.script = cls.html.split("<script>\n'use strict';", 1)[1]

    def test_every_id_the_script_uses_exists(self):
        used = set(re.findall(r"\$\('([\w-]+)'\)", self.script))
        self.assertEqual(sorted(used - set(self.page.by_id)), [])

    def test_loads_the_joystick_before_its_own_script(self):
        self.assertLess(self.html.index('<script src="/joystick.js"></script>'),
                        self.html.index("<script>\n'use strict';"))
        self.assertIn('<link rel="stylesheet" href="/joystick.css">', self.html)
        self.assertIn("fillRates(s.slew_rates || [])", _function(self.script, "showStatus"))

    def test_joystick_is_not_inside_the_bottom_panels(self):
        for el in ("joy", "joybtn"):
            self.assertNotIn("bottom", self.page.by_id[el]["parents"], el)

    def test_bottom_panels_shrink_while_the_joystick_is_open(self):
        # On an iPhone mini the full panels left no room for the pad (issue #12). The info
        # lines go; the buttons stay: Sync and Calibrate follow centering, and Stop.
        style = self.html.split("<style>", 1)[1].split("</style>", 1)[0]
        hidden = re.search(r"((?:body\.joy-open #[\w-]+,\s*)*body\.joy-open #[\w-]+) \{ display:none; \}", style)
        ids = set(re.findall(r"#([\w-]+)", hidden.group(1)))
        self.assertEqual(ids, {"selinfo", "scope", "site", "fovs", "credits"})
        for el in ("goto", "sync", "calib", "abort", "selname", "state"):
            self.assertFalse(ids & ({el} | set(self.page.by_id[el]["parents"])), el)

    def test_stop_ends_a_joystick_drag_before_aborting(self):
        self.assertEqual(self.page.by_id["abort"]["attrs"].get("onclick"), "stopMount()")
        body = _function(self.script, "stopMount")
        self.assertLess(body.index("jogEnd()"), body.index("api('abort')"))
        self.assertNotIn("api('abort')", self.script.replace(body, ""))

    def test_motion_sets_the_view_once_per_frame_without_an_animation(self):
        # An animated lookAt restarted at every sensor reading (~60 a second) never caught up.
        self.assertNotIn("lookAt", _function(self.script, "onOrient"))
        step = _function(self.script, "motionStep")
        self.assertIn("stel.lookAt(motionView, 0)", step)
        self.assertIn("requestAnimationFrame(motionStep)", step)
        # All three angles: alpha alone jumps when the phone is held up at the sky.
        self.assertIn("e.gamma", _function(self.script, "backAzAlt"))
        # The iPhone's compass correction stays within +-180 however often it crosses south.
        self.assertIn("compassOffset = compassOffset == null ? want : wrap180(", _function(self.script, "onOrient"))

    def test_goto_needs_a_site_before_its_sun_check(self):
        # Without one the engine is at its default place on Earth: the checks would be for there.
        goto = self.script.split("$('goto').onclick = () => {", 1)[1].split("\n};", 1)[0]
        self.assertLess(goto.index("if (!siteKey)"), goto.index("sunCheck(t)"))

    def test_center_has_gotos_checks_and_asks(self):
        # It makes correction slews, maybe for a target left from another night.
        center = self.script.split("$('center').onclick = () => {", 1)[1].split("\n};", 1)[0]
        self.assertLess(center.index("if (!siteKey)"), center.index("sunCheck()"))
        self.assertLess(center.index("sunCheck()"), center.index("confirm("))
        self.assertLess(center.index("confirm("), center.index("api('center')"))
        self.assertIn("status.target", center)
        # The horizon limit, with the chart's site: the mount's driver may not have one.
        self.assertIn("altitudeOf(t.ra, t.dec)", center)
        self.assertLess(center.index("info.min_altitude_deg"), center.index("confirm("))
        self.assertIn("stel.observer.latitude", _function(self.script, "altitudeOf"))

    def test_a_remembered_location_expires(self):
        # One from another place would move the chart and the GoTo checks there.
        self.assertIn("Date.now() - kept.t < SITE_KEEP_MS", self.script)
        self.assertIn("{ site: deviceSite, t: Date.now() }", self.script)

    def test_an_invalid_iphone_compass_heading_is_ignored(self):
        body = _function(self.script, "onOrient")
        guard = body.index("if (e.webkitCompassHeading >= 0)")
        self.assertLess(guard, body.index("compassOffset = compassOffset == null"))
        self.assertIn("if (compassOffset == null) return;", body)

    def test_https_link_uses_the_port_the_status_gives(self):
        # /api/status says {"web": {"http": 80, "https": 443}}: what's listening.
        self.assertIn("status.web.https;", _function(self.script, "httpsUrl"))
        self.assertNotIn("status.web.https_port", self.script)     # the setting's name, not a status key

    def test_scope_overlay_is_freed_when_replaced(self):
        body = _function(self.script, "drawOverlay")
        self.assertLess(body.index("overlay.remove(overlay.bs)"), body.index("overlay.bs.destroy()"))

    def test_scope_view_unlocks_a_searched_object(self):
        # The engine ignores an animated lookAt while a search's pointAndLock holds the view.
        body = _function(self.script, "lookAtRaDec")
        self.assertLess(body.index("stel.core.lock = 0"), body.index("stel.lookAt("))

    def test_sends_the_phones_time_and_fresh_location(self):
        self.assertIn("fetch('/api/site-time'", _function(self.script, "sendSiteTime"))
        self.assertIn("\nsendSiteTime(null);", self.script)              # the time, as the page opens
        got = self.script.split("const got = p => {", 1)[1].split("};", 1)[0]
        self.assertIn("sendSiteTime(deviceSite)", got)                # a fix just made, not the stored one

    def test_scope_and_search_turn_motion_off(self):
        # Both point the view themselves; Motion, setting it every frame, would take it back.
        follow = self.script.split("$('follow').onclick = () => {", 1)[1].split("\n};", 1)[0]
        self.assertIn("if (follow) motionOff();", follow)
        search = self.script.split("$('q').addEventListener('keydown'", 1)[1].split("\n});", 1)[0]
        self.assertLess(search.index("motionOff();"), search.index("stel.pointAndLock("))

    def test_links_go_to_the_control_page_tabs(self):
        # The control page is at /control; the box's address opens this page (issue #14)
        self.assertEqual(self.page.by_id["back"]["attrs"]["href"], "/control#control")
        self.assertIn("location.href = '/control#log'", self.script)
        self.assertIn("CONTROL_PATHS.includes(from.pathname)", self.script)
        # Old /#tab links (bookmarks) now reach this page, which sends them on
        self.assertIn("if (location.pathname === '/' && location.hash.length > 1) "
                      "location.replace('/control' + location.hash);", SKY_PAGE.read_text(encoding="utf-8"))
        config = CONFIG_PAGE.read_text(encoding="utf-8")
        self.assertNotIn('href="/"', config)
        self.assertIn('<a href="/control">Control</a><a href="/sky"', config)
