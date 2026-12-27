# A progress bar for the 64x32 flight display: how far along its journey an
# aircraft is. Five pixels tall, as tall as a line of the small text:
#
#     a dim line from end to end, the part already flown brighter, and a
#     bright marker, three pixels tall, where the aircraft is
#
# Bar(...) makes one; add bar.group to the display. show() draws it at a
# place and width of the caller's choosing, hide() takes it off again, and
# colours() gives it new colours.

import displayio

HEIGHT = 5
TRACK, DONE, MARK = 1, 2, 3


class Bar:
    def __init__(self, track_colour, done_colour, mark_colour, width=64):
        """`width` is the widest the bar will ever be drawn."""
        self.width = width
        self.bitmap = displayio.Bitmap(width, HEIGHT, 4)
        self.palette = displayio.Palette(4)
        self.palette[0] = 0x000000
        self.palette.make_transparent(0)
        self.colours(track_colour, done_colour, mark_colour)
        self.group = displayio.Group()
        self.group.append(displayio.TileGrid(self.bitmap, pixel_shader=self.palette))
        self.group.hidden = True
        self.drawn = None  # (width, marker column) as last drawn

    def colours(self, track_colour, done_colour, mark_colour):
        """The dim line, the part flown and the marker in new colours. Shown
        at once, wherever the bar is drawn."""
        palette = self.palette
        palette[TRACK], palette[DONE], palette[MARK] = track_colour, done_colour, mark_colour

    def show(self, x, y, width, part):
        """Draw the bar `width` pixels wide with its top left at (x, y).
        `part` is how much of the journey is done, from 0 to 1."""
        width = max(3, min(width, self.width))
        at = int(max(0.0, min(1.0, part)) * (width - 1) + 0.5)
        self.group.x, self.group.y = x, y
        if self.drawn != (width, at):
            self.drawn = (width, at)
            self.bitmap.fill(0)
            for col in range(width):
                self.bitmap[col, 2] = DONE if col <= at else TRACK
            for row in (1, 2, 3):
                self.bitmap[at, row] = MARK
        self.group.hidden = False

    def hide(self):
        self.group.hidden = True
