# Space station screen for the 64x32 flight display. It takes the panel over
# for a few minutes when the International Space Station is about to pass where
# it can be seen from home.
#
#   row 1     "SPACE STATION"
#   row 2     which way to look, and in how long; while it is up, how high
#   middle    its path across the sky, with a dot where it is now
#   bottom    where it comes up, how high it gets, where it goes
#
# The path is drawn as seen when facing it, so the dot moves the way the real
# one does. code.py makes one Station, adds station.group to the display, and
# calls set_pass() once for each pass and update() every second.

import math

import displayio
from adafruit_display_text import label

WIDTH = 64
TOP, HORIZON = 13, 23  # the rows the path is drawn between
LEFT, RIGHT = 8, 55  # and the columns
PATH, DOT = 1, 2


class Station:
    def __init__(self, ui):
        """`ui` supplies font, colours (a dict by name), text_px(), degree,
        colon and compass() (degrees to "SW", in the panel's wide letters)."""
        self.ui = ui
        c = ui.colours
        self.group = displayio.Group()
        self.title = label.Label(ui.font, text="SPACE STATION", color=c["AMBER"], x=6, y=4)
        self.look = label.Label(ui.font, text="", color=c["WHITE"], x=0, y=10)
        self.start = label.Label(ui.font, text="", color=c["CYAN"], x=0, y=28)
        self.height = label.Label(ui.font, text="", color=c["WHITE"], x=0, y=28)
        self.end = label.Label(ui.font, text="", color=c["CYAN"], x=0, y=28)
        self.bitmap = displayio.Bitmap(WIDTH, HORIZON - TOP + 2, 3)
        self.palette = displayio.Palette(3)
        self.palette.make_transparent(0)
        self.group.append(displayio.TileGrid(self.bitmap, pixel_shader=self.palette, x=0, y=TOP))
        for item in (self.title, self.look, self.start, self.height, self.end):
            self.group.append(item)
        self.coming = None
        self.leftwards = False
        self.drawn = None
        self.recolour()

    def recolour(self):
        """Take the three colours chosen for the text from ui.colours again."""
        c = self.ui.colours
        self.palette[PATH] = c["GREY"]
        self.palette[DOT] = c["AMBER"]
        self.title.color = c["AMBER"]
        self.look.color = self.height.color = c["WHITE"]
        self.start.color = self.end.color = c["CYAN"]

    def _middle(self, lbl, text):
        lbl.x = max(0, (WIDTH + 1 - self.ui.text_px(text)) // 2)
        lbl.text = text

    def set_pass(self, coming):
        """Take a pass, as station.py's Search finds it."""
        self.coming, self.drawn = coming, None
        ui = self.ui
        # Facing the highest point, does it start on the right hand?
        turn = (coming["from"] - coming["at"] + 540) % 360 - 180
        self.leftwards = turn > 0
        first, last = ui.compass(coming["from"]), ui.compass(coming["to"])
        if self.leftwards:
            first, last = last, first
        self.start.text = first
        self.end.text = last
        self.end.x = WIDTH + 1 - ui.text_px(last)
        self._middle(self.height, "{}{} HIGH".format(coming["height"], ui.degree))

    def _spot(self, part):
        """Where a point of the path is in the bitmap, `part` from 0 to 1."""
        x = LEFT + part * (RIGHT - LEFT)
        rise = (HORIZON - TOP) * max(0.45, math.sin(math.radians(self.coming["height"])))
        y = (HORIZON - TOP + 1) - rise * math.sin(math.pi * part)
        return int((LEFT + RIGHT - x if self.leftwards else x) + 0.5), int(y + 0.5)

    def update(self, utc, high=None, bearing=None):
        """Show how things stand at `utc` (seconds since 1970). While it is in
        sight `high` and `bearing` say where it is now, in degrees."""
        ui, coming = self.ui, self.coming
        if utc < coming["start"]:
            left = coming["start"] - utc
            self._middle(self.look, "LOOK {} IN {}{}{:02d}".format(
                ui.compass(coming["from"]), left // 60, ui.colon, left % 60))  # fmt: skip
            part = 0.0
        else:
            if high is not None:
                self._middle(self.look, "LOOK {} {}{} UP".format(
                    ui.compass(bearing), int(high + 0.5), ui.degree))  # fmt: skip
            # Half the path up to the highest point, half after it.
            if utc < coming["top"]:
                part = 0.5 * (utc - coming["start"]) / max(1, coming["top"] - coming["start"])
            else:
                part = 0.5 + 0.5 * (utc - coming["top"]) / max(1, coming["end"] - coming["top"])
            part = min(part, 1.0)
        x, y = self._spot(part)
        if (x, y) == self.drawn:
            return
        self.drawn = (x, y)
        self.bitmap.fill(0)
        for i in range(25):  # a dotted line
            self.bitmap[self._spot(i / 24)] = PATH
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                if 0 <= y + dy < HORIZON - TOP + 2:
                    self.bitmap[x + dx, y + dy] = DOT
