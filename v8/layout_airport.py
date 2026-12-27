# Airport board for the 64x32 flight display: what is landing at, and taking
# off from, one airport.
#
#   row 1     the airport's code, the time of day in the middle, then how
#             many aircraft are on their way in (down arrow) and on their way
#             out (up arrow)
#   rows 2-5  four aircraft in order of time, one per row: an arrow, the
#             callsign, then the airport at the other end of the flight
#             (where it is coming from, or going to) when that is known, and
#             a time of day: about when an arrival will land, or when a
#             departure took off. While the display does not know the time
#             it shows minutes instead: until it lands ("3m"), or since it
#             took off ("+2m")
#
# The "cities" view is the same board told differently: in place of the
# callsign and the airport's code, each row names the place the flight is
# coming from or going to ("LAS VEGAS"), as much of it as fits, and the time
# is always in minutes.
#
# These are the "airport" and "cities" views. code.py creates one Board, adds board.group to
# the display, and calls board.update() after each poll, and board.recolour()
# when the colours of the text are chosen again.

import displayio
from adafruit_display_text import label

WIDTH = 64
ROWS = 4  # aircraft listed under the heading
UP = "↑"
DOWN = "↓"


class Board:
    def __init__(self, ui):
        """`ui` supplies font (the 3x5 font), colours (a dict by name) and
        text_px()."""
        self.ui = ui
        c = ui.colours
        self.group = displayio.Group()
        self.code = label.Label(ui.font, text="", color=c["AMBER"], x=0, y=4)
        self.arriving = label.Label(ui.font, text="", color=c["ORANGE"], x=0, y=4)
        self.departing = label.Label(ui.font, text="", color=c["GREEN"], x=0, y=4)
        self.clock = label.Label(ui.font, text="", color=c["WHITE"], x=0, y=4)
        for item in (self.code, self.clock, self.arriving, self.departing):
            self.group.append(item)
        self.clock_wanted = None  # what set_clock() was last given
        self.rows = []
        for i in range(ROWS):
            # callsign at the left, the other airport, the time at the right
            row = (
                label.Label(ui.font, text="", color=c["WHITE"], x=0, y=10 + 6 * i),
                label.Label(ui.font, text="", color=c["WHITE"], x=0, y=10 + 6 * i),
                label.Label(ui.font, text="", color=c["CYAN"], x=0, y=10 + 6 * i),
            )
            self.rows.append(row)
            for item in row:
                self.group.append(item)

    def recolour(self):
        """Take the three colours chosen for the text from ui.colours again
        ("AMBER", "WHITE" and "CYAN": see code.py), each part by the name it
        was made with. The first label of each row is coloured at every
        update(), by whether the aircraft is arriving or departing."""
        c = self.ui.colours
        self.code.color = c["AMBER"]
        self.clock.color = c["WHITE"]
        for _, other, when in self.rows:
            other.color = c["WHITE"]
            when.color = c["CYAN"]

    def _right(self, lbl, text, edge=WIDTH):
        """Put `text` in `lbl` so that it ends at column `edge`. Returns the
        column it starts at."""
        x = edge - self.ui.text_px(text) + (1 if text else 0)  # no gap after the last glyph
        lbl.x = x
        lbl.text = text
        return x

    def set_clock(self, text):
        """Put the time of day ("9:41", or "" for none) in the top row: in the
        middle of the panel, or as near to it as the code and the counts
        leave room for. code.py calls this between polls too, so that the
        minute changes on time."""
        if text == self.clock_wanted:
            return
        self.clock_wanted = text
        wide = self.ui.text_px(text) - 1  # columns it lights, first to last
        first = self.ui.text_px(self.code.text) + 1  # two dark columns after the code
        x = min((WIDTH - wide) // 2, self.arriving.x - 2 - wide)  # and two before the counts
        if text and x >= first:
            self.clock.x = x
            self.clock.text = text
        else:
            self.clock.text = ""

    def update(self, code, flights, clock="", cities=False):
        """Redraw. `flights` is every aircraft arriving at or departing from
        the airport, in order of time. Each is a dict with arriving (True or
        False), callsign, icao24, other (the code of the airport at the other
        end, or ""), place (the town that airport serves, or ""), at (about
        when it lands or took off, as text like the clock's, or "") and mins
        (the same in minutes from now; None if not known). `clock` is the
        time of day for the top row. With `cities` the rows name places and
        count minutes (the cities view)."""
        c = self.ui.colours
        coming = sum(1 for f in flights if f["arriving"])
        going = len(flights) - coming
        self.code.text = code[:4]
        x = self._right(self.departing, "{}{}".format(UP, going))
        self._right(self.arriving, "{}{}".format(DOWN, coming), x - 3)
        self.clock_wanted = None  # the code or the counts may have moved: place it again
        self.set_clock(clock)

        for i, (left, other, when) in enumerate(self.rows):
            if i >= len(flights):
                quiet = ("NOTHING LANDING", "OR TAKING OFF", "RIGHT NOW")
                left.color = c["WHITE"]
                left.text = quiet[i] if not flights and i < len(quiet) else ""
                other.text = when.text = ""
                continue
            f = flights[i]
            arrow = DOWN if f["arriving"] else UP
            left.color = c["ORANGE"] if f["arriving"] else c["GREEN"]
            mins = f.get("mins")
            if f.get("at") and not cities:
                text = f["at"]
            elif mins is None:
                text = ""
            elif mins < 1:
                text = "NOW"
            else:  # to go for an arrival; a departure's are behind it, hence the plus
                text = ("{}m" if f["arriving"] else "+{}m").format(min(mins, 99))
            x = self._right(when, text)
            name = f["callsign"] or f["icao24"].upper()
            if cities:
                # The place, or the callsign when the place is not known, as
                # far as the time leaves room: two dark columns before it.
                room = ((x - 1) if text else WIDTH) // 4 - 1  # characters after the arrow
                left.text = arrow + self.ui.caps(f.get("place") or name)[:room].rstrip()
                other.text = ""
                continue
            # 7 characters: with the arrow that leaves room for the rest
            left.text = arrow + name[:7]
            # two dark columns before the time: "12:44" leaves no room for three
            x = self._right(other, f["other"][:4], x - 2 if text else WIDTH)
            if x < self.ui.text_px(left.text) + 2:  # no room beside a long callsign
                other.text = ""
