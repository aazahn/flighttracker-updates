# Animated single-aircraft layout for the 64x32 flight display.
#
#   rows  0-17  a side-on aircraft: rolling and lifting off a runway, coming
#               down onto one, or flying past drifting clouds
#   rows 20-24  callsign and route
#   rows 26-30  one line that rotates through the other details chosen
#
# This is the "plane" view. code.py creates one Motion, adds motion.group to
# the display, calls motion.set_flight() after each poll and motion.tick()
# ten to twenty times a second in between, and motion.recolour() when the
# colours of the text are chosen again.

import displayio
from adafruit_display_text import label
from layout_bar import Bar

WIDTH = 64
GROUND_ROW = 17  # the runway is drawn on this row
PAGE_SECONDS = 3
CYCLE_SECONDS = 5  # one take-off or landing pass
LOW_BELOW_FT = 5000  # climbing or descending below this counts as take-off / landing

# Side view, nose to the right.
PLANE = (
    "#............",
    "##...........",
    "############.",
    "#############",
    "....####.....",
    ".....###.....",
)
# A helicopter, for aircraft that are one. Its top row is the rotor, which is
# drawn long and short in turn so that it seems to spin.
HELICOPTER = (
    ".###########.",
    "......#......",
    "#...#####....",
    "###########..",
    "#...######...",
    "...########..",
)
CLOUD = (
    "..###..",
    ".#####.",
    "#######",
)
TILE_W, TILE_H = 13, 9
LEVEL, NOSE_UP, NOSE_DOWN = 0, 1, 2

# (speed in px/s, starting offset in px, row) for each cloud; the last is nearer
CLOUDS = ((5, 0, 2), (5, 37, 9), (10, 20, 5))

# Which pages of the rotating line are shown: the same bits as code.py's
# DETAILS_SHOWN (trip progress, 16, comes ready-made from code.py).
SHOW_AIRLINE, SHOW_AIRCRAFT, SHOW_ALTITUDE, SHOW_SPEED, SHOW_AGE = 1, 2, 4, 8, 32


class Motion:
    def __init__(self, ui):
        """`ui` supplies font, colours (a dict by name), text_px() and compass()."""
        self.ui = ui
        c = ui.colours
        self.group = displayio.Group()

        cloud_bitmap = displayio.Bitmap(7, 3, 2)
        for y, row in enumerate(CLOUD):
            for x, ch in enumerate(row):
                cloud_bitmap[x, y] = 1 if ch == "#" else 0
        self.clouds = []
        for speed, _, _ in CLOUDS:
            palette = displayio.Palette(2)
            palette[1] = c["GREY"] if speed > 5 else 0x101010
            grid = displayio.TileGrid(cloud_bitmap, pixel_shader=palette, x=WIDTH, y=0)
            self.clouds.append(grid)
            self.group.append(grid)

        # Runway: dashes on a dim ground line, 8 px longer than the panel so it
        # can slide left by one dash period and jump back unnoticed.
        runway_bitmap = displayio.Bitmap(WIDTH + 8, 1, 3)
        for x in range(WIDTH + 8):
            runway_bitmap[x, 0] = 2 if x % 8 < 4 else 1
        runway_palette = displayio.Palette(3)
        runway_palette[1] = 0x101010
        runway_palette[2] = c["GREY"]
        self.runway = displayio.TileGrid(
            runway_bitmap, pixel_shader=runway_palette, x=0, y=GROUND_ROW
        )
        self.group.append(self.runway)

        # Aircraft: three poses side by side in one bitmap. Nose-up and
        # nose-down are the level drawing sheared by one row every 4 columns.
        # After them the helicopter, in the same three poses, twice: with
        # its rotor long (tiles 3 to 5) and short (6 to 8).
        sheet = displayio.Bitmap(TILE_W * 9, TILE_H, 2)
        for first, drawing, rotor in ((0, PLANE, 0), (3, HELICOPTER, 0), (6, HELICOPTER, 3)):
            for y, row in enumerate(drawing):
                for x, ch in enumerate(row):
                    if ch == "#" and (y or rotor <= x < TILE_W - rotor):
                        sheet[(first + LEVEL) * TILE_W + x, y + 3] = 1
                        sheet[(first + NOSE_UP) * TILE_W + x, y + 3 - x // 4] = 1
                        sheet[(first + NOSE_DOWN) * TILE_W + x, y + x // 4] = 1
        self.plane_palette = displayio.Palette(2)
        self.plane_palette[1] = c["WHITE"]
        self.plane = displayio.TileGrid(
            sheet,
            pixel_shader=self.plane_palette,
            tile_width=TILE_W,
            tile_height=TILE_H,
            x=-TILE_W,
            y=0,
        )
        self.group.append(self.plane)

        self.call = label.Label(ui.font, text="", color=c["AMBER"], x=0, y=23)
        self.route = label.Label(ui.font, text="", color=c["WHITE"], x=0, y=23)
        self.page_left = label.Label(ui.font, text="", color=c["WHITE"], x=0, y=29)
        self.page_right = label.Label(ui.font, text="", color=c["WHITE"], x=0, y=29)
        for item in (self.call, self.route, self.page_left, self.page_right):
            self.group.append(item)
        # How far along its journey the aircraft is, on the trip progress page
        # of the rotating line. Hidden on every other page.
        self.bar = Bar(c["GREY"], c["CYAN"], c["AMBER"])
        self.group.append(self.bar.group)

        self.phase = "CRUISE"
        self.helicopter = False
        self.name = ""
        self.pages = []
        self.page = -1
        self.page_time = 0
        self.start = 0

    def recolour(self):
        """Take the three colours chosen for the text from ui.colours again
        ("AMBER", "WHITE" and "CYAN": see code.py), each part by the name it
        was made with. The rotating line takes its colours from each page, so
        it is only set here until the next page or set_flight(). The aircraft
        keeps its airline's tint, given at every set_flight()."""
        c = self.ui.colours
        self.call.color = c["AMBER"]
        self.route.color = c["WHITE"]
        self.page_left.color = c["WHITE"]
        self.page_right.color = c["WHITE"]
        self.bar.colours(c["GREY"], c["CYAN"], c["AMBER"])

    def route_room(self):
        """The pixels the route has on the top row beside the callsign."""
        return WIDTH - 1 - self.ui.text_px(self.name)

    def set_route(self, text):
        """Write the route another way (code.py does, in turn, when it is
        shown by place). The row at the bottom and its bar are left alone."""
        c = self.ui.colours
        self._row(self.call, self.route, self.name, c["AMBER"], text, c["WHITE"], bar=False)

    def _row(self, left, right, ltext, lcolour, rtext, rcolour, part=None, bar=True):
        """Left- and right-aligned text on one row; the right side has priority.
        `part` (a page's fifth item, the part of the journey flown from 0 to 1)
        draws the progress bar between the two; without it the bar is hidden."""
        text_px = self.ui.text_px
        if not bar:
            pass
        elif part is None:
            self.bar.hide()
        else:
            # 2 dark columns on each side; text_px() counts the gap after a glyph
            start = text_px(ltext) + 1
            self.bar.show(start, left.y - 3, WIDTH - text_px(rtext) - 2 - start, part)
        while text_px(rtext) > WIDTH:
            rtext = rtext[:-1]
        room = WIDTH - 1 - text_px(rtext) if rtext else WIDTH
        while ltext and text_px(ltext) > room:
            ltext = ltext[:-1]
        left.color = lcolour
        left.text = ltext
        right.color = rcolour
        right.x = WIDTH - text_px(rtext)
        right.text = rtext

    def set_flight(self, plane, info, tint, now, shown=15, trip=()):
        """Show a new aircraft (or fresh numbers for the same one). `tint` is
        the colour to draw the aircraft in, normally one of the airline's.
        `shown` says which details the rotating line shows (the SHOW_ bits
        added together), and `trip` is code.py's trip progress pages, put
        after the others; the one with a fifth item has the progress bar."""
        c = self.ui.colours
        fps = plane["vrate_fps"]
        low = (plane["alt_ft"] or 0) < LOW_BELOW_FT
        if fps >= 3:
            phase, phase_colour = ("TAKEOFF" if low else "CLIMB"), c["GREEN"]
        elif fps <= -3:
            phase, phase_colour = ("LANDING" if low else "DESCENT"), c["ORANGE"]
        else:
            phase, phase_colour = "CRUISE", c["WHITE"]
        if phase != self.phase:
            self.phase = phase
            self.start = now  # begin the new animation from its first frame
        self.plane_palette[1] = tint
        self.helicopter = bool(info.get("heli"))

        name = self.name = plane["callsign"] or plane["icao24"].upper()
        self._row(self.call, self.route, name, c["AMBER"], info["route"], c["WHITE"], bar=False)

        alt, alt_colour = self.ui.height(plane)  # above sea level, or above the ground
        speed, speed_colour = self.ui.speed(plane)  # over the ground, or through the air
        where = "{:.1f}mi {}".format(plane["dist_mi"], self.ui.compass(plane["bearing"]))
        airline = info["airline"] or info["owner"]
        self.pages = []
        if shown & SHOW_ALTITUDE:
            self.pages.append((phase, phase_colour, alt, alt_colour))
        if shown & SHOW_SPEED:
            self.pages.append((speed, speed_colour, where, c["CYAN"]))
        if airline and shown & SHOW_AIRLINE:
            self.pages.append((airline[:16], c["PINK"], "", c["WHITE"]))
        if info["aircraft"] and shown & SHOW_AIRCRAFT:
            self.pages.append((info["aircraft"], c["BLUE"], "", c["WHITE"]))
        if info.get("age") and shown & SHOW_AGE:
            self.pages.append((info["age"], c["BLUE"], "", c["WHITE"]))
        self.pages.extend(trip)
        if self.page < 0 or self.page >= len(self.pages):
            self.page = 0
            self.page_time = now
        if self.pages:
            self._row(self.page_left, self.page_right, *self.pages[self.page])
        else:  # nothing chosen: the line is empty
            self._row(self.page_left, self.page_right, "", c["WHITE"], "", c["WHITE"])

    def tick(self, now):
        """Advance the animation and the rotating line. Call ~10 times a second."""
        # "not 0 <= ..." rather than ">=": the clock code.py supplies starts
        # again from zero now and then, and the line must not stall when it does.
        if self.pages and not 0 <= now - self.page_time < PAGE_SECONDS:
            self.page = (self.page + 1) % len(self.pages)
            self.page_time = now
            self._row(self.page_left, self.page_right, *self.pages[self.page])

        phase = self.phase
        on_runway = phase in ("TAKEOFF", "LANDING")
        t = ((now - self.start) % CYCLE_SECONDS) / CYCLE_SECONDS  # 0..1 through a pass
        if self.helicopter and on_runway:
            # It needs no run: straight up from the ground, or down onto it.
            x, pose = 25, LEVEL
            y = 8 - t * 8 if phase == "TAKEOFF" else t * 8
        elif phase == "TAKEOFF":
            x = -TILE_W + t * (WIDTH + TILE_W)
            if t < 0.35:  # rolling
                y, pose = 8, LEVEL
            else:
                y, pose = 8 - (t - 0.35) / 0.65 * 8, NOSE_UP
        elif phase == "LANDING":
            x = -TILE_W + t * (WIDTH + TILE_W)
            if t < 0.65:
                y, pose = t / 0.65 * 8, NOSE_DOWN
            else:  # rolling out
                y, pose = 8, LEVEL
        else:
            x = 25
            y = 4 + (1 if int(now) % 4 == 0 else 0)  # a gentle bob
            pose = NOSE_UP if phase == "CLIMB" else NOSE_DOWN if phase == "DESCENT" else LEVEL
        self._move(self.plane, int(x), int(y + 0.5))
        if self.helicopter:
            pose += 3 if int(now * 8) % 2 else 6  # the rotor, long and short in turn
        if self.plane[0] != pose:
            self.plane[0] = pose

        # Clouds drift right to left, and down or up past a climbing or
        # descending aircraft. On the runway scenes they stay high.
        drift = 3 if phase == "CLIMB" else -3 if phase == "DESCENT" else 0
        for grid, (speed, offset, row) in zip(self.clouds, CLOUDS):
            cx = WIDTH - int(now * speed + offset) % (WIDTH + 7)
            cy = int(row + now * drift) % 15
            if on_runway:
                cy = row % 6
            self._move(grid, cx, cy)

        if self.runway.hidden == on_runway:
            self.runway.hidden = not on_runway
        if on_runway:  # under a helicopter the ground stays put
            self._move(self.runway, 0 if self.helicopter else -(int(now * 20) % 8), GROUND_ROW)

    @staticmethod
    def _move(grid, x, y):
        if grid.x != x:
            grid.x = x
        if grid.y != y:
            grid.y = y
