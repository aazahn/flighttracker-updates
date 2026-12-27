# Quiet-sky screen for the 64x32 flight display: what the flag and plane views
# show while there is no aircraft to describe.
#
#   top      the time, in figures twice the usual size, with AM or PM
#   left     a small picture of the weather
#   right    the temperature, with today's high and low
#   bottom   takes turns: the sky in words, the date, the wind and so on
#
# code.py makes one Quiet, adds quiet.group to the display, and calls
# set_clock() and update() with what there is to show and tick() every few
# seconds, so that the bottom line takes its turns. recolour() follows a new
# choice of the colours of the text.

import displayio
from adafruit_display_text import label

WIDTH = 64
LEFT = 17  # first column to the right of the picture

# 14x13 drawings. "." is an unlit LED, the figures are colours of PICTURE.
PICTURE = ("", "YELLOW", "GREY", "BLUE", "WHITE", "AMBER")
CLOUD = (
    "......222.....",
    "....2222222...",
    "...222222222..",
    ".222222222222.",
    "22222222222222",
    "22222222222222",
    ".222222222222.",
)
PICTURES = {
    "sun": (
        "......1.......",
        ".1....1....1..",
        "..1.......1...",
        "....11111.....",
        "...1111111....",
        "...1111111....",
        "11.1111111.11.",
        "...1111111....",
        "...1111111....",
        "....11111.....",
        "..1.......1...",
        ".1....1....1..",
        "......1.......",
    ),
    "moon": (
        "....1111......",
        "..1111........",
        ".1111.........",
        ".111..........",
        "1111.......4..",
        "1111..........",
        "1111..........",
        "11111.........",
        ".11111....1...",
        ".1111111111...",
        "..11111111....",
        "....1111......",
        "..............",
    ),
    "part": (
        "........1.....",
        ".....1.....1..",
        ".......111....",
        "......11111...",
        "....1.11111.1.",
        "......22211...",
        "....22222221..",
        "...222222222..",
        ".222222222222.",
        "22222222222222",
        "22222222222222",
        ".222222222222.",
        "..............",
    ),
    "cloud": ("..............",) * 3 + CLOUD + ("..............",) * 3,
    "fog": (
        "..............",
        "..2222222222..",
        "..............",
        "22222222222...",
        "..............",
        "...22222222222",
        "..............",
        "222222222222..",
        "..............",
        "..222222222222",
        "..............",
        ".2222222222...",
        "..............",
    ),
    "rain": CLOUD + (
        "..............",
        "...3...3...3..",
        "..3...3...3...",
        "..............",
        ".....3...3....",
        "....3...3.....",
    ),
    "snow": CLOUD + (
        "..............",
        "..4....4....4.",
        "..............",
        "....4....4....",
        "..............",
        "..4....4....4.",
    ),
    "storm": CLOUD + (
        "......55......",
        ".....55.......",
        "....5555......",
        "......55......",
        ".....55.......",
        "....5.........",
    ),
}  # fmt: skip


class Quiet:
    def __init__(self, ui):
        """`ui` supplies font, big (the 5x7 font), colours (a dict by name),
        text_px() and degree."""
        self.ui = ui
        c = ui.colours
        self.group = displayio.Group()
        # The time is drawn by hand, each LED of the 5x7 figures as a square
        # of four: there is no font of that size on the display.
        self.figures = displayio.Bitmap(WIDTH, 14, 2)
        self.ink = displayio.Palette(2)
        self.ink.make_transparent(0)
        self.ink[1] = c["CYAN"]
        self.group.append(displayio.TileGrid(self.figures, pixel_shader=self.ink, x=0, y=1))
        self.half = label.Label(ui.font, text="", color=c["WHITE"], x=0, y=4)  # AM or PM
        self.drawn = None  # the time as last drawn
        self.sky = displayio.Bitmap(14, 13, len(PICTURE))
        palette = displayio.Palette(len(PICTURE))
        palette.make_transparent(0)
        for i, name in enumerate(PICTURE):
            palette[i] = ui.fixed[name] if name else 0
        self.picture = displayio.TileGrid(self.sky, pixel_shader=palette, x=0, y=18)
        self.picture.hidden = True
        self.group.append(self.picture)
        self.shown = None  # the picture as last drawn
        self.temp = label.Label(ui.big, text="", color=c["AMBER"], x=LEFT, y=21)
        self.degree = label.Label(ui.font, text="", color=c["AMBER"], x=0, y=20)
        self.range = label.Label(ui.font, text="", color=c["WHITE"], x=0, y=21)
        self.line = label.Label(ui.font, text="", color=c["WHITE"], x=0, y=28)
        for item in (self.half, self.temp, self.degree, self.range, self.line):
            self.group.append(item)
        self.turns = [""]
        self.turn = 0

    def recolour(self):
        """Take the three colours chosen for the text from ui.colours again."""
        c = self.ui.colours
        self.ink[1] = c["CYAN"]
        self.half.color = self.range.color = self.line.color = c["WHITE"]
        self.temp.color = self.degree.color = c["AMBER"]

    def set_clock(self, hours, minutes, half):
        """Show a time of day: the hour (1 to 12), the minutes, "AM" or "PM"."""
        if (hours, minutes, half) == self.drawn:
            return
        self.drawn = (hours, minutes, half)
        text = "{}:{:02d}".format(hours, minutes)
        wide = 12 * len(text) - 8 + 2 + self.ui.text_px(half)
        x = (WIDTH - wide) // 2
        self.figures.fill(0)
        for ch in text:
            if ch == ":":
                for row in (4, 5, 9, 10):
                    self.figures[x, row] = self.figures[x + 1, row] = 1
                x += 4
                continue
            glyph = self.ui.big.get_glyph(ord(ch))
            for row in range(glyph.height):
                for col in range(glyph.width):
                    if glyph.bitmap[col + glyph.width * glyph.tile_index, row]:
                        # how far down the glyph starts: the figures stand on
                        # the line 7 rows below the top
                        top = 2 * (7 - glyph.height - glyph.dy + row)
                        for i in range(4):
                            self.figures[x + 2 * (col + glyph.dx) + i % 2, top + i // 2] = 1
            x += 12
        self.half.x = x + 1
        self.half.text = half

    def update(self, weather, lines):
        """Show the weather (a dict from around.weather(), or None when it is
        not known) and the texts that take turns in the bottom line."""
        self.picture.hidden = weather is None
        left = 0 if weather is None else LEFT
        self.temp.text = self.degree.text = self.range.text = ""
        if weather is not None:
            if weather["picture"] != self.shown:
                self.shown = weather["picture"]
                for y, row in enumerate(PICTURES[self.shown]):
                    for x, ch in enumerate(row):
                        self.sky[x, y] = 0 if ch == "." else int(ch)
            text = str(weather["temp"])
            self.temp.text = text
            self.degree.x = LEFT + 6 * len(text)
            self.degree.text = self.ui.degree
            if weather["high"] is not None and weather["low"] is not None:
                text = "{}/{}".format(weather["high"], weather["low"])
                x = WIDTH + 1 - self.ui.text_px(text)
                if x >= self.degree.x + 5:  # it fits beside the temperature
                    self.range.x, self.range.text = x, text
        self.turns = []
        for text in lines:
            while self.ui.text_px(text) - 1 > WIDTH - left:
                text = text[:-1]
            self.turns.append(text)
        self.turns = self.turns or [""]
        self.turn %= len(self.turns)
        self.line.x = left
        self.line.text = self.turns[self.turn]

    def tick(self):
        """Move the bottom line on to its next text."""
        self.turn = (self.turn + 1) % len(self.turns)
        self.line.text = self.turns[self.turn]
