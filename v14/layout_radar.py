# Top-down "radar" layout for the 64x32 flight display.
#
#   left   a round scope seen from above: home is the white dot in the centre,
#          north is up (marked N), and every aircraft in range is one dot at
#          its real direction and distance from home. The outer ring is the
#          search distance, the inner ring half of it.
#   right  the nearest aircraft (the amber dot) in words: callsign, route,
#          altitude and distance, then how many aircraft are on the scope
#
# This is the "radar" view. code.py creates one Radar, adds radar.group to the
# display, and calls radar.update() after each poll, and recolour() when the
# colours of the text are chosen again.

import math

import displayio
from adafruit_display_text import label

R = 14  # scope radius in pixels: the scope is 29x29 with home at the centre
TEXT_X = 32  # first column of the text beside the scope (8 small characters)

# palette slots in the scope bitmap
RING, HOME, TRAIL, LOW, MID, HIGH, NEAREST = 1, 2, 3, 4, 5, 6, 7
LOW_BELOW_FT = 3000
HIGH_ABOVE_FT = 15000
# The N at the top of the scope, 5 px wide like the compass letters elsewhere
# (a 3 px N reads as an M).
NORTH = ("#...#", "##..#", "#.#.#", "#..##", "#...#")


class Radar:
    text_x = TEXT_X  # for code.py: where the text beside the scope begins

    def set_route(self, text):
        """The route of the nearest aircraft, on the second line of the text."""
        self.lines[1].text = text

    def __init__(self, ui):
        """`ui` supplies font (the 3x5 font) and colours (a dict by name)."""
        self.ui = ui
        c = ui.colours
        self.group = displayio.Group()

        self.bitmap = displayio.Bitmap(2 * R + 1, 2 * R + 1, 8)
        self.palette = palette = displayio.Palette(8)
        palette[RING] = 0x001000  # the dimmest green the panel can show
        palette[HOME] = c["WHITE"]
        palette[TRAIL] = c["GREY"]
        palette[LOW] = c["ORANGE"]  # below 3,000 ft
        palette[MID] = c["GREEN"]  # 3,000 to 15,000 ft
        palette[HIGH] = c["BLUE"]  # above 15,000 ft
        palette[NEAREST] = c["AMBER"]  # the aircraft described in the text
        self.group.append(displayio.TileGrid(self.bitmap, pixel_shader=palette, x=0, y=1))

        # Outer ring at the search radius and an inner ring at half of it.
        self.ring = []
        for y in range(2 * R + 1):
            for x in range(2 * R + 1):
                d = int(math.sqrt((x - R) ** 2 + (y - R) ** 2) + 0.5)
                # leave a gap in the outer ring where the N goes
                if (d == R and not (y < 6 and abs(x - R) <= 4)) or d == R // 2:
                    self.ring.append((x, y))
        self.north = []
        for y, row in enumerate(NORTH):
            for x, ch in enumerate(row):
                if ch == "#":
                    self.north.append((R - 2 + x, y))

        self.lines = []
        for row_y, colour in zip(
            (4, 10, 16, 22, 28), (c["AMBER"], c["WHITE"], c["GREEN"], c["CYAN"], c["PINK"])
        ):
            lbl = label.Label(ui.font, text="", color=colour, x=TEXT_X, y=row_y)
            self.lines.append(lbl)
            self.group.append(lbl)

    def recolour(self):
        """Take the three colours chosen for the text from ui.colours again
        ("AMBER", "WHITE" and "CYAN": see code.py). Each part goes by the name
        it was made with, so two of them sharing a colour for a while does not
        tie them together. The other colours never change."""
        c = self.ui.colours
        self.palette[HOME] = c["WHITE"]
        self.palette[NEAREST] = c["AMBER"]
        self.lines[0].color = c["AMBER"]
        self.lines[1].color = c["WHITE"]
        self.lines[3].color = c["CYAN"]

    def update(self, planes, route, radius_km, chosen=0):
        """Redraw. `planes` is every airborne aircraft in range, nearest first,
        each a dict with east_km, north_km, alt_ft, track, callsign, icao24 and
        dist_mi. `chosen` is which of them the words are about and which dot
        is lit as such: the nearest unless said otherwise. `route` is that
        one's route text, or ""."""
        if chosen >= len(planes):
            chosen = 0
        bitmap = self.bitmap
        bitmap.fill(0)
        for x, y in self.ring:
            bitmap[x, y] = RING
        for x, y in self.north:
            bitmap[x, y] = HOME  # same white as the home dot

        scale = R / radius_km
        # Farthest first, so nearer aircraft are drawn on top, and the one the
        # words are about last of all.
        order = [i for i in range(len(planes) - 1, -1, -1) if i != chosen]
        if planes:
            order.append(chosen)
        for i in order:
            p = planes[i]
            x = R + int(math.floor(p["east_km"] * scale + 0.5))
            y = R - int(math.floor(p["north_km"] * scale + 0.5))
            if (x - R) ** 2 + (y - R) ** 2 > R * R:
                continue
            if p["track"] is not None:
                # one grey pixel behind the aircraft shows which way it is going
                heading = math.radians(p["track"])
                tx = x - int(math.floor(math.sin(heading) + 0.5))
                ty = y + int(math.floor(math.cos(heading) + 0.5))
                if 0 <= tx <= 2 * R and 0 <= ty <= 2 * R and bitmap[tx, ty] in (0, RING):
                    bitmap[tx, ty] = TRAIL
            alt = p["alt_ft"] or 0
            if i == chosen:
                bitmap[x, y] = NEAREST
            elif alt < LOW_BELOW_FT:
                bitmap[x, y] = LOW
            elif alt > HIGH_ABOVE_FT:
                bitmap[x, y] = HIGH
            else:
                bitmap[x, y] = MID
        if bitmap[R, R] == 0:
            bitmap[R, R] = HOME

        if not planes:
            texts = ("CLEAR", "SKIES", "", "", "0 PLANES")
        else:
            p = planes[chosen]
            texts = (
                (p["callsign"] or p["icao24"].upper())[:8],
                route,
                self.ui.height(p)[0],  # above sea level, or above the ground
                "{:.1f}mi".format(p["dist_mi"]),
                # how many dots are on the scope (8 characters fit)
                "{} PLANE{}".format(len(planes), "" if len(planes) == 1 else "S")[:8],
            )
        for lbl, text in zip(self.lines, texts):
            lbl.text = text
