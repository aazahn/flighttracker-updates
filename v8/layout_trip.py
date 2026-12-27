# Trip view for the 64x32 flight display: one traveller's journey, followed
# by flight number wherever in the world the aircraft is.
#
#   row 1   the traveller's name, and the flight number at the right
#   row 2   the leg being flown ("LAX→JFK"), and which leg of how many
#   row 3   a bar: how far along that leg the aircraft is
#   row 4   takes turns: what it is over, how many miles are left
#   row 5   about when it lands, or what it is waiting for
#
# code.py makes one Trip, adds trip.group to the display, gives it a "card"
# (the texts, from trips.card()) with update(), and calls tick() every few
# seconds so that row 4 takes its turns. recolour() follows a new choice of
# the colours of the text.

import displayio
from adafruit_display_text import label

from layout_bar import Bar

WIDTH = 64


class Trip:
    def __init__(self, ui):
        """`ui` supplies font, colours (a dict by name) and text_px()."""
        self.ui = ui
        c = ui.colours
        self.group = displayio.Group()
        self.name = label.Label(ui.font, text="", color=c["AMBER"], x=0, y=4)
        self.flight = label.Label(ui.font, text="", color=c["CYAN"], x=0, y=4)
        self.route = label.Label(ui.font, text="", color=c["WHITE"], x=0, y=10)
        self.legs = label.Label(ui.font, text="", color=c["CYAN"], x=0, y=10)
        self.mid = label.Label(ui.font, text="", color=c["WHITE"], x=0, y=22)
        self.last = label.Label(ui.font, text="", color=c["CYAN"], x=0, y=28)
        self.bar = Bar(c["GREY"], c["CYAN"], c["AMBER"], WIDTH)
        for item in (self.name, self.flight, self.route, self.legs, self.mid, self.last):
            self.group.append(item)
        self.group.append(self.bar.group)
        self.turns = [""]
        self.turn = 0

    def recolour(self):
        """Take the three colours chosen for the text from ui.colours again
        ("AMBER", "WHITE" and "CYAN": see code.py), each part by the name it
        was made with."""
        c = self.ui.colours
        self.name.color = c["AMBER"]
        self.flight.color = c["CYAN"]
        self.route.color = c["WHITE"]
        self.legs.color = c["CYAN"]
        self.mid.color = c["WHITE"]
        self.last.color = c["CYAN"]
        self.bar.colours(c["GREY"], c["CYAN"], c["AMBER"])

    def _right(self, lbl, text):
        lbl.x = WIDTH - self.ui.text_px(text) + (1 if text else 0)
        lbl.text = text

    def _fit(self, text, room=WIDTH):
        """`text` cut short until it fits in `room` pixels."""
        while text and self.ui.text_px(text) - 1 > room:
            text = text[:-1]
        return text

    def update(self, card):
        """Show a card from trips.card(). The fourth row carries on with
        whichever of its texts was up, if it still has that many."""
        self._right(self.flight, card["flight"][:7])
        room = (self.flight.x - 2) if card["flight"] else WIDTH
        self.name.text = self._fit(card["name"], room)
        self._right(self.legs, card["legs"])
        self.route.text = self._fit(card["route"], (self.legs.x - 2) if card["legs"] else WIDTH)
        if card["part"] is None:
            self.bar.hide()
        else:
            self.bar.show(0, 14, WIDTH, card["part"])
        self.turns = [self._fit(text) for text in card["mid"]] or [""]
        self.turn %= len(self.turns)
        self.mid.text = self.turns[self.turn]
        self.last.text = self._fit(card["last"])

    def tick(self):
        """Move the fourth row on to its next text."""
        self.turn = (self.turn + 1) % len(self.turns)
        self.mid.text = self.turns[self.turn]
