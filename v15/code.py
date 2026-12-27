# Flight display for Adafruit Matrix Portal S3 + one 64x32 HUB75 panel.
# CircuitPython 9.x or newer. Copy this file and settings.toml to CIRCUITPY.
#
# Data: OpenSky Network (live positions), adsbdb.com (airline / aircraft type)
# and the route list of adsb.lol (where a flight is from and going).
# Shows the closest airborne aircraft inside RADIUS_KM of HOME_LAT / HOME_LON.
#
# Setup from a phone: with no Wi-Fi saved, after 5 failed joins, or when the UP
# button is held for 3 seconds, the board starts its own Wi-Fi hotspot and
# serves a setup page. See "setup mode" below.
#
# On the home Wi-Fi the display also serves a page of its own, at
# http://flighttracker.local or at its number address. Pressing DOWN shows
# that address on the panel, as a QR code and as text.
#
# Recovery when unattended: a hardware watchdog resets the board if the
# program ever hangs, and an unexpected error restarts it after 30 seconds.
#
# Libraries needed in CIRCUITPY/lib:
#   adafruit_matrixportal, adafruit_display_text, adafruit_bitmap_font,
#   adafruit_requests, adafruit_connection_manager, adafruit_httpserver,
#   adafruit_miniqr
# Fonts needed in CIRCUITPY/fonts: tiny3x5.bdf and big5x7.bdf
#   (both built by tools/make_font.py).
# Page files needed in CIRCUITPY/www: page.css and page.js (the looks of the
#   display's web page and its live map; without them the page is plain).

import gc
import json
import math
import mdns
import os
import ssl
import time
import traceback

from errno import EAGAIN, ECONNRESET

import board
import displayio
import keypad
import microcontroller
import socketpool
import storage
import supervisor
import wifi

import adafruit_connection_manager
import adafruit_miniqr
import adafruit_requests
from adafruit_bitmap_font import bitmap_font
from adafruit_display_text import label
from adafruit_httpserver import GET, POST, Response, Server
from adafruit_matrixportal.matrix import Matrix
from layout_airport import Board
from layout_bar import Bar
from layout_motion import Motion
from layout_quiet import Quiet
from layout_radar import Radar
from layout_station import Station
from layout_trip import Trip
import around
import station
import trips
import updater
from watchdog import WatchDogMode

# ----------------------------------------------------------------- settings
# Settings come from two places:
#   1. settings.toml on the CIRCUITPY drive: the defaults and the OpenSky keys.
#   2. Whatever was saved from the phone setup page (Wi-Fi, location, radius).
#      These win over settings.toml.
# The phone-saved values are kept in microcontroller.nvm, 8 kB of the chip's
# flash that sits outside the CIRCUITPY drive. CircuitPython only lets one side
# write the drive at a time, and by default that side is the computer on USB,
# so code cannot save to settings.toml without a boot.py that takes the drive
# away from the computer. NVM has no such rule: code can always write it, and
# settings.toml is never rewritten.
# To forget the phone-saved values, hold UP and DOWN together while plugging in.

NVM_MAGIC = b"FT1"  # marks a valid block; a blank chip reads as zeros


def load_saved():
    """The dict saved by store_saved(), or {} if there is none.
    Layout: magic, 2-byte length, JSON text, 2-byte checksum of the JSON."""
    nvm = microcontroller.nvm
    head = bytes(nvm[0:5])
    size = (head[3] << 8) | head[4]
    if head[0:3] != NVM_MAGIC or size > 1000:
        return {}
    block = bytes(nvm[5 : 5 + size + 2])
    if sum(block[:size]) & 0xFFFF != (block[size] << 8) | block[size + 1]:
        return {}
    try:
        values = json.loads(block[:size])
    except ValueError:
        return {}
    return values if isinstance(values, dict) else {}


def store_saved(values):
    text = json.dumps(values).encode("utf-8")
    check = sum(text) & 0xFFFF
    block = (
        NVM_MAGIC
        + bytes((len(text) >> 8, len(text) & 0xFF))
        + text
        + bytes((check >> 8, check & 0xFF))
    )
    # One slice assignment is one flash write: a power cut leaves either the
    # old block or the new one, never half of each.
    microcontroller.nvm[0 : len(block)] = block


def erase_saved():
    microcontroller.nvm[0:5] = bytes(5)


saved = load_saved()


# settings.toml only holds strings and integers, so decimals arrive as strings.
def env_float(key, default):
    try:
        return float(os.getenv(key))
    except (TypeError, ValueError):
        return default


def setting_float(name, key, default):
    """Phone-saved value `name` if there is one, else settings.toml `key`."""
    try:
        return float(saved[name])
    except (KeyError, TypeError, ValueError):
        return env_float(key, default)


if saved.get("ssid"):
    WIFI_SSID = saved["ssid"]
    WIFI_PASSWORD = saved.get("password") or ""
else:
    WIFI_SSID = os.getenv("CIRCUITPY_WIFI_SSID") or ""
    WIFI_PASSWORD = os.getenv("CIRCUITPY_WIFI_PASSWORD") or ""

print("Wi-Fi settings from:", "phone setup" if saved.get("ssid") else "settings.toml")

HOME_LAT = setting_float("lat", "HOME_LAT", 38.8977)
HOME_LON = setting_float("lon", "HOME_LON", -77.0365)
RADIUS_KM = setting_float("radius", "RADIUS_KM", 15)
# The street address typed on the setup page, if the location came from one.
HOME_ADDRESS = saved.get("address") or ""
# False until the display has been told where it is: on its page (see
# home_wait()), or in settings.toml. First-time setup only asks for the Wi-Fi.
HOME_SET = saved.get("lat") is not None or os.getenv("HOME_LAT") is not None
# Floor of 25 s keeps a standard OpenSky account under 4,000 credits a day.
POLL_SECONDS = max(int(env_float("POLL_SECONDS", 30)), 25)
PAGE_SECONDS = 3  # how long each page of the bottom line stays up
# Which view to start on: "flag", "radar", "plane", "airport" or "cities" (see the end of
# the display section). A tap of the UP button moves to the next view and the choice is
# remembered, so VIEW in settings.toml only decides the very first start.
START_VIEW = str(saved.get("view") or os.getenv("VIEW") or "flag").lower()


def setting_choice(name, key, choices, default):
    """A whole-number choice: the phone-saved value `name` if there is one,
    else settings.toml `key`, else `default`. A value that is not one of
    `choices` (a typing mistake, say) is passed over, so it cannot stop the
    program. A saved "off" (False or 0) counts as a choice and wins."""
    for value in (saved.get(name), os.getenv(key)):
        try:
            value = int(value)  # True and False become 1 and 0
        except (TypeError, ValueError):  # missing (None), or not a number
            continue
        if value in choices:
            return value
    return default


# More choices made on the display's page, remembered like the view:
# CYCLE: the flag and plane views step through the aircraft in range, nearest
#   first, instead of only ever showing the nearest one.
# AUTO_MINUTES: move to the next view by itself every this many minutes
#   (0 means never). Only the values in AUTO_CHOICES are offered.
# STEP_FLAG, STEP_PLANE: with CYCLE on, how many seconds each aircraft stays
#   on the panel in the flag view and in the plane view (see step_seconds()).
AUTO_CHOICES = (0, 1, 2, 5, 10)
STEP_CHOICES = (5, 9, 15, 30)


def view_choices():
    """CYCLE, AUTO_MINUTES, STEP_FLAG and STEP_PLANE, from what is saved or
    settings.toml. Also used by "Reset to defaults" on the page, once the
    saved ones are forgotten."""
    return (
        setting_choice("cycle", "CYCLE_AIRCRAFT", (0, 1), 0) == 1,
        setting_choice("auto", "AUTO_VIEW_MINUTES", AUTO_CHOICES, 0),
        setting_choice("sf", "FLAG_SECONDS_EACH", STEP_CHOICES, 9),
        setting_choice("sp", "PLANE_SECONDS_EACH", STEP_CHOICES, 9),
    )


CYCLE, AUTO_MINUTES, STEP_FLAG, STEP_PLANE = view_choices()

# The time zone of the clock in the airport view, by its name in the world's
# list of time zones ("America/New_York"), chosen on the display's page. ""
# means the zone the home address is in. Kept as a name, not as a number of
# hours, so that the clock follows summer time by itself (see clock_check()).
# TIME_ZONES are the ones the page offers; any other name from the list works.
TIME_ZONES = (
    ("America/New_York", "Eastern"), ("America/Chicago", "Central"),
    ("America/Denver", "Mountain"), ("America/Phoenix", "Arizona (no daylight saving)"),
    ("America/Los_Angeles", "Pacific"), ("America/Anchorage", "Alaska"),
    ("Pacific/Honolulu", "Hawaii"),
)  # fmt: skip


def zone_name(text):
    """`text` if it could be the name of a time zone, else "". Whether there
    is such a zone is only known once it has been looked up."""
    text = text.strip() if isinstance(text, str) else ""
    ok = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_+-/"
    if not 0 < len(text) <= 40 or any(ch not in ok for ch in text):
        return ""
    return text


TIME_ZONE = zone_name(saved.get("tz") if "tz" in saved else os.getenv("TIME_ZONE"))


def airspeed_choice():
    """AIRSPEED, from what is saved or settings.toml: True to show each
    aircraft's speed through the air in place of its speed over the ground.
    Nothing reports airspeed, so it is worked out from the ground speed and
    the wind at the aircraft's height (see "winds aloft" in the network
    section). Chosen on the display's page."""
    return setting_choice("as", "AIRSPEED", (0, 1), 0) == 1


AIRSPEED = airspeed_choice()


def agl_choice():
    """AGL, from what is saved or settings.toml: True to show each aircraft's
    height above the ground under it in place of its height above sea level.
    Aircraft report the second; the first is that less the height of the
    ground (see "the ground" in the network section). Chosen on the
    display's page."""
    return setting_choice("ag", "ALTITUDE_AGL", (0, 1), 0) == 1


AGL = agl_choice()


def route_choice():
    """ROUTE_SHOWN, from what is saved or settings.toml: how the flag, radar
    and plane views write the route of the aircraft they describe. 0 by its
    two airports' codes ("MCO→JFK"), 1 by the two places, 2 both ways in
    turn. There is only room for one place at a time ("ORLANDO→", then
    "→NEW YORK"): see route_now() in the display section."""
    return setting_choice("rt", "ROUTE_SHOWN", (0, 1, 2), 0)


ROUTE_SHOWN = route_choice()

# Which details of the aircraft described the flag and plane views show in
# turn on their rotating line: a whole number made of these, added together.
# Trip progress (where the flight is from and going, and how far along it is)
# and the aircraft's age are off unless chosen: the age costs one more web
# request for each new aircraft. Chosen on the display's page.
SHOW_AIRLINE, SHOW_AIRCRAFT, SHOW_ALTITUDE, SHOW_SPEED, SHOW_TRIP, SHOW_AGE = 1, 2, 4, 8, 16, 32
DETAIL_NAMES = ("Airline", "Aircraft type", "Altitude", "Speed",
                "Trip progress (where it is from and going, and how far along)",
                "Age of the aircraft")  # fmt: skip


def details_choice():
    """DETAILS_SHOWN, from what is saved or settings.toml. The default is the
    first four, as before there was a choice."""
    return setting_choice("pg", "DETAILS_SHOWN", range(64), 15)


DETAILS_SHOWN = details_choice()

# The flights being followed in the trip view (see trips.py, and "trips" in
# the network section), as entered on the display's page and kept in one
# line: "AARON:AA1387+AA302;MOM:DL7". TRIP_AUTO: go to the trip view by
# itself when one of them takes off, and back when the trips are over.
TRIPS_TEXT = saved.get("trips") if isinstance(saved.get("trips"), str) else ""
TRIP_AUTO = setting_choice("ta", "TRIP_AUTO", (0, 1), 1) == 1

# Which aircraft around home to show, chosen on the display's page. LOWEST
# and HIGHEST are heights in feet (0 means no limit); KINDS is a whole number
# made of the bits in around.py (airline flights, private planes, helicopters,
# the rest). The airport and trip views are not filtered.
# NIGHT says what the panel does from the hour NIGHT_FROM until the hour
# NIGHT_TO: 0 nothing, NIGHT_OFF it goes off, NIGHT_DIM it is dimmed (see
# "dim at night" in the network section).
# STATION shows when the International Space Station is about to pass where
# it can be seen (see "the space station" in the network section).
HEIGHT_CHOICES = (0, 1000, 2000, 5000, 10000, 20000, 30000)
NIGHT_OFF, NIGHT_DIM = 1, 2


def extra_choices():
    """LOWEST, HIGHEST, KINDS, NIGHT, NIGHT_FROM, NIGHT_TO and STATION, from
    what is saved or settings.toml."""
    return (
        setting_choice("lo", "LOWEST_FEET", HEIGHT_CHOICES, 0),
        setting_choice("hi", "HIGHEST_FEET", HEIGHT_CHOICES, 0),
        setting_choice("kd", "KINDS_SHOWN", range(1, 16), around.ALL_KINDS),
        setting_choice("nt", "NIGHT_OFF", (0, NIGHT_OFF, NIGHT_DIM), 0),
        setting_choice("n1", "NIGHT_FROM_HOUR", range(24), 22),
        setting_choice("n2", "NIGHT_TO_HOUR", range(24), 7),
        setting_choice("is", "SPACE_STATION", (0, 1), 1) == 1,
    )


LOWEST, HIGHEST, KINDS, NIGHT, NIGHT_FROM, NIGHT_TO, STATION = extra_choices()

# Updates over the internet (see updater.py and the "updates" part of the
# network section). UPDATE_URL is where releases are published. UPDATE_KEY is
# this display's key: a release is only accepted if it was signed with the
# same key, which is in settings.toml here and on the computer that makes the
# releases, and nowhere else. Without a key the display never updates itself.
# Nothing is ever installed by itself: the display looks for a new version
# every six hours so that its page can say there is one, and installs it only
# when "Install" is pressed there.
UPDATE_URL = os.getenv("UPDATE_URL") or (
    "https://raw.githubusercontent.com/aazahn/flighttracker-updates/main"
)
UPDATE_KEY = os.getenv("UPDATE_KEY") or ""
# A small page, published beside the releases, that the "Home" card of the
# display's page sends a phone to, to learn where the phone is. A browser
# only says so to a page fetched over https, which the display's own page is
# not. That page sends the phone back here with the position after the "#"
# of the address, where www/page.js reads it (see pages/here.html).
PHONE_PAGE = os.getenv("PHONE_PAGE") or "https://aazahn.github.io/flighttracker-updates/here.html"
SOFTWARE = updater.installed()["version"]  # the version running; 0 if never released

CLIENT_ID = os.getenv("OPENSKY_CLIENT_ID")
CLIENT_SECRET = os.getenv("OPENSKY_CLIENT_SECRET")
AUTHENTICATED = bool(CLIENT_ID and CLIENT_SECRET)
if not AUTHENTICATED:
    # Anonymous OpenSky access only gets 400 requests a day.
    POLL_SECONDS = max(POLL_SECONDS, 220)
# Changing view can ask for fresh data early, but never sooner than this after
# the last request to OpenSky.
MIN_POLL_GAP = 25 if AUTHENTICATED else POLL_SECONDS

# The airport the airport view watches, chosen on the display's own page: a
# dict with code, name, lat, lon and elev (feet). None until one is chosen.
AIRPORT = saved.get("airport") if isinstance(saved.get("airport"), dict) else None
AIRPORT_KM = 30  # how far around the airport to look

TOKEN_URL = (
    "https://auth.opensky-network.org/auth/realms/opensky-network"
    "/protocol/openid-connect/token"
)
STATES_URL = "https://opensky-network.org/api/states/all"
ADSBDB_URL = "https://api.adsbdb.com/v0"
AIRPORT_URL = "https://aviationweather.gov/api/data/airport"  # where an airport is
ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"  # how high the ground is
TIMEZONE_URL = "https://api.open-meteo.com/v1/forecast"  # which time zone a place is in
WINDS_URL = TIMEZONE_URL  # the same service knows the wind at each height
# Which airports each flight number calls at: one small file per callsign.
ROUTES_URL = "https://vrs-standing-data.adsb.lol/routes"

# Colours are kept dim on purpose: fewer amps through the USB-C supply.
# Raise the values (max 0xFF per channel) if you want it brighter.
# No channel is above 0x40 and no colour draws more than WHITE does.
AMBER = 0x402800
WHITE = 0x303030
CYAN = 0x003038
RED = 0x400000
PINK = 0x400030
BLUE = 0x102040
GREEN = 0x004010
ORANGE = 0x401000
VIOLET = 0x300040
NAVY = 0x000030
ROYAL = 0x001040
YELLOW = 0x403000
BROWN = 0x201000
TEAL = 0x003020
GREY = 0x202020
MAROON = 0x200000
PLUM = 0x100020
SKY = 0x002840
BURGUNDY = 0x300010
BLACK = 0x000000

# The text on the panel has three colours, each chosen on the display's page
# from the colours in TEXT_COLOURS and remembered by name:
#   headings and callsigns (HEAD_COLOUR), ordinary text (TEXT_COLOUR), and
#   figures such as distances, times and addresses (FIGURE_COLOUR).
# Each role is (saved name, settings.toml key, default). A new choice is put on
# the panel at once by use_colours() (display section), which colours every
# label again. So read these three when drawing; never keep a copy of one.
TEXT_COLOURS = (
    ("WHITE", WHITE), ("AMBER", AMBER), ("YELLOW", YELLOW), ("ORANGE", ORANGE),
    ("RED", RED), ("PINK", PINK), ("VIOLET", VIOLET), ("BLUE", BLUE),
    ("SKY", SKY), ("CYAN", CYAN), ("TEAL", TEAL), ("GREEN", GREEN),
)  # fmt: skip
COLOUR_ROLES = (
    ("c1", "COLOUR_HEADINGS", "AMBER"),
    ("c2", "COLOUR_TEXT", "WHITE"),
    ("c3", "COLOUR_FIGURES", "CYAN"),
)


def setting_colour(name, key, default):
    """A colour by name: the phone-saved value `name` if there is one, else
    settings.toml `key`, else `default`. A name that is not in TEXT_COLOURS
    is passed over, like a typing mistake in setting_choice(). With `name`
    None, what is saved is left out: the colour "Reset to defaults" gives."""
    for value in (saved.get(name) if name else None, os.getenv(key)):
        if isinstance(value, str):
            value = value.strip().upper()
            for known, _ in TEXT_COLOURS:
                if value == known:
                    return value
    return default


def chosen_colours(defaults=False):
    """The three colour names as chosen (and as the next start uses them), or with
    `defaults` as they would be with nothing saved."""
    return [setting_colour(None if defaults else n, k, d) for n, k, d in COLOUR_ROLES]


COLOURS_RUNNING = chosen_colours()  # the names on the panel now (see use_colours())
HEAD_COLOUR, TEXT_COLOUR, FIGURE_COLOUR = [dict(TEXT_COLOURS)[n] for n in COLOURS_RUNNING]

# ----------------------------------------------------------------- watchdog
# A hardware timer in the chip. Once started it has to be "fed" regularly. If
# the program ever hangs and stops feeding it, the chip resets itself after
# WATCHDOG_SECONDS, just as if it had been unplugged and plugged back in.
# It is started in the main section at the bottom of this file (or, for a
# version that has just been installed, already by the starter, code.txt). Stopping the
# program with Ctrl-C on the serial console switches it off again, so the
# board can sit at the REPL (for copying files) without being reset.
WATCHDOG_SECONDS = 120


def feed():
    """Tell the watchdog the program is still alive. Called on every tick of
    pause() and of setup mode, and before each step that can take a while."""
    if microcontroller.watchdog.mode is not None:
        microcontroller.watchdog.feed()


# ------------------------------------------------------------------ display
# Flight screen on the 64x32 panel (the "flag" view; the other two views are
# set up at the end of this section):
#   rows  1-21  airline flag (16x16) with callsign, route and distance beside it
#   rows 25-29  one line that rotates through the details chosen: airline,
#               aircraft, altitude, speed and trip progress
matrix = Matrix(width=64, height=32, bit_depth=4)
display = matrix.display

ARROW = "→"  # route arrow: 2 px wider than the other small glyphs
# 5 px wide letters for compass points; the 3 px N looks too much like an M
WIDE = {"N": "\ue000", "E": "\ue001", "S": "\ue002", "W": "\ue003"}
UP = "↑"
DOWN = "↓"
DEGREE = "°"
COLON = "\ue004"  # the colon in a time of day: 1 px wide, so 2 px narrower than the rest
# Load every glyph once now; loading them on demand rescans the file each time.
FONT = bitmap_font.load_font("/fonts/tiny3x5.bdf")  # 3x5 px, 16 per row
FONT.load_glyphs(
    list(range(32, 127))
    + [ord(c) for c in (ARROW, UP, DOWN, DEGREE, COLON)]
    + [ord(c) for c in WIDE.values()]
)
BIG = bitmap_font.load_font("/fonts/big5x7.bdf")  # 5x7 px capitals and digits
BIG.load_glyphs(" -0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ")
print("fonts loaded")

WIDTH = 64
TEXT_X = 18  # first column to the right of the flag

# A label's y is 3 px (small font) or 4 px (big font) below the top of its text.
flag_bitmap = displayio.Bitmap(16, 16, 4)
flag_palette = displayio.Palette(4)
call_big = label.Label(BIG, text="", color=HEAD_COLOUR, x=TEXT_X, y=5)
call_small = label.Label(FONT, text="", color=HEAD_COLOUR, x=TEXT_X, y=5)
route_lbl = label.Label(FONT, text="", color=TEXT_COLOUR, x=TEXT_X, y=13)
dist_lbl = label.Label(FONT, text="", color=FIGURE_COLOUR, x=TEXT_X, y=20)
page_left = label.Label(FONT, text="", color=TEXT_COLOUR, x=0, y=28)
page_right = label.Label(FONT, text="", color=TEXT_COLOUR, x=0, y=28)

# How far along its journey the aircraft is, on the trip progress page of the
# bottom line (see trip_pages()). Hidden on every other page.
flag_bar = Bar(GREY, FIGURE_COLOUR, HEAD_COLOUR)

flight = displayio.Group()
flight.append(displayio.TileGrid(flag_bitmap, pixel_shader=flag_palette, x=0, y=3))
for item in (call_big, call_small, route_lbl, dist_lbl, page_left, page_right, flag_bar.group):
    flight.append(item)
flight.hidden = True

# Status screen (starting up, errors, empty sky, setup): up to five lines of
# small text. Most messages use the top three.
status = displayio.Group()
status_lines = []
for row_y in (4, 10, 16, 22, 28):
    lbl = label.Label(FONT, text="", color=TEXT_COLOUR, x=0, y=row_y)
    status_lines.append(lbl)
    status.append(lbl)

# Room for a QR code at the left edge, used in setup mode and hidden otherwise.
# A QR code is dark squares on a light background, so here the background is
# the part that is lit. One LED per square: the 29x29 code just fits 32 rows.
QR_WIDTH = 33
qr_bitmap = displayio.Bitmap(QR_WIDTH, 32, 2)
qr_palette = displayio.Palette(2)
qr_palette[0] = BLACK
qr_palette[1] = WHITE
qr_grid = displayio.TileGrid(qr_bitmap, pixel_shader=qr_palette, x=0, y=0)
qr_grid.hidden = True
status.append(qr_grid)

root = displayio.Group()
root.append(flight)
root.append(status)
# The panel holds two things, one at a time: `root`, with everything this
# program normally draws, and the space station's screen (added below). At
# night neither is shown. See curtain() in the network section.
panel = displayio.Group()
panel.append(root)
display.root_group = panel
print("display ready")

# Every full-panel screen. Only one is visible at a time.
screens = [flight, status]
# True while one of the views is what the panel shows; False while a status
# screen (starting, errors, setup) has replaced it.
view_up = False


def show_group(group):
    """Make `group` the only screen on the panel."""
    for item in screens:
        item.hidden = item is not group


# Letters with accents, as the panel can show them: its fonts only have the
# plain ones. Place names come with them ("São Paulo", "Zürich").
PLAIN_LETTERS = (
    ("A", "ÀÁÂÃÄÅàáâãäå"), ("E", "ÈÉÊËèéêë"), ("I", "ÌÍÎÏìíîï"), ("O", "ÒÓÔÕÖØòóôõöø"),
    ("U", "ÙÚÛÜùúûü"), ("N", "Ññ"), ("C", "Çç"),
)  # fmt: skip


def plain_caps(text):
    """`text` in capitals without accents, for the panel. A character the
    small font does not have is left out."""
    out = ""
    for ch in text:
        if ord(ch) > 126:
            for plain, others in PLAIN_LETTERS:
                if ch in others:
                    out += plain
                    break
        elif ord(ch) >= 32:
            out += ch
    return out.upper()


def text_px(text):
    """Width of small-font `text` in pixels, counting the gap after each glyph."""
    wide = text.count(ARROW)
    for ch in WIDE.values():
        wide += text.count(ch)
    return 4 * len(text) + 2 * wide - 2 * text.count(COLON)


def show_lines(lines, qr=False):
    """Status screen from up to five (text, colour) pairs. With qr=True the QR
    code area is shown too and the text moves to its right, where 7 characters
    fit on a line."""
    for i, lbl in enumerate(status_lines):
        text, col = lines[i] if i < len(lines) else ("", TEXT_COLOUR)
        lbl.x = QR_WIDTH + 2 if qr else 0
        lbl.color = col
        lbl.text = text[:16]
    global view_up
    view_up = False
    qr_grid.hidden = not qr
    show_group(status)


def show(a="", b="", c="", colour=None):
    """Three-line status screen. The first line is in `colour`, or without it
    in the colour chosen for headings: looked up now, not when this function
    was made, as the choice can change while the program runs."""
    show_lines(((a, HEAD_COLOUR if colour is None else colour), (b, TEXT_COLOUR), (c, FIGURE_COLOUR)))


# Airline "flags": 16x16 drawings that suggest each airline's logo. Each entry
# is ((colour 1, colour 2, colour 3), rows). In the rows "." is an unlit LED
# and the digits 1 to 3 pick one of that entry's colours.
FLAGS = {
    # American: the slanted tail symbol, blue over red, white beak
    "AAL": ((ROYAL, WHITE, RED), (
        "........1111111.",
        "........1111111.",
        ".......1111111..",
        ".......1111111..",
        "......1111111...",
        "......1111122...",
        ".....11122222...",
        "..22222222233...",
        "...222222333....",
        "....2233333.....",
        "...3333333......",
        "...3333333......",
        "..3333333.......",
        "..3333333.......",
        ".3333333........",
        ".3333333........",
    )),
    # United: the globe
    "UAL": ((ROYAL, WHITE), (
        ".11111111111111.",
        "1111122222211111",
        "1112211221122111",
        "1121112112111211",
        "1122222222222211",
        "1211121111211121",
        "1211121111211121",
        "1211121111211121",
        "1211121111211121",
        "1211121111211121",
        "1211121111211121",
        "1122222222222211",
        "1121112112111211",
        "1112211221122111",
        "1111122222211111",
        ".11111111111111.",
    )),
    # Delta: the red triangle
    "DAL": ((RED, MAROON), (
        ".......21.......",
        ".......21.......",
        "......2211......",
        "......2211......",
        ".....222111.....",
        ".....222111.....",
        "....22221111....",
        "....22221111....",
        "...2222211111...",
        "................",
        "..111111222222..",
        "..111111222222..",
        ".111111..222222.",
        ".1111......2222.",
        "111..........222",
        "1..............2",
    )),
    # Southwest: the striped heart
    "SWA": ((ROYAL, RED, YELLOW), (
        "................",
        "..1111....2233..",
        ".111112..222333.",
        "1111112222233333",
        "1111122222233333",
        "1111122222333333",
        "1111222222333333",
        ".11122222333333.",
        "..122222233333..",
        "...2222233333...",
        "....22223333....",
        ".....223333.....",
        "......2333......",
        ".......33.......",
        "................",
        "................",
    )),
    # JetBlue: the name
    "JBU": ((NAVY, WHITE), (
        ".11111111111111.",
        "1111111111111111",
        "1111212221222111",
        "1111212111121111",
        "1111212211121111",
        "1121212111121111",
        "1112112221121111",
        "1111111111111111",
        "1111111111111111",
        "1221121121212221",
        "1212121121212111",
        "1221121121212211",
        "1212121121212111",
        "1221122122212221",
        "1111111111111111",
        ".11111111111111.",
    )),
    # Alaska: the smiling face in a fur hood
    "ASA": ((ROYAL, WHITE, TEAL), (
        "....3.3.3.3.3...",
        "..3.11111111.3..",
        "...1111111111.3.",
        ".3111.2222.111..",
        "..11.222222.113.",
        "311.22222222.11.",
        ".11.2.2222.2.113",
        "311.22222222.11.",
        ".11.2222.222.113",
        "311.2.2222.2.11.",
        ".11.22....22.113",
        "3111.222222.111.",
        "..111.2222.111.3",
        ".3.1111..1111...",
        "...3.111111.3.3.",
        "..3...3.3.3.....",
    )),
    # Spirit: black S on yellow
    "NKS": ((YELLOW,), (
        ".11111111111111.",
        "1111111111111111",
        "11111......11111",
        "1111........1111",
        "1111..1111..1111",
        "1111..1111111111",
        "1111...111111111",
        "11111......11111",
        "111111......1111",
        "111111111...1111",
        "1111111111..1111",
        "1111..1111..1111",
        "1111........1111",
        "11111......11111",
        "1111111111111111",
        ".11111111111111.",
    )),
    # Frontier: white F on green
    "FFT": ((GREEN, WHITE), (
        ".11111111111111.",
        "1111111111111111",
        "1111122222222111",
        "1111122222222111",
        "1111122111111111",
        "1111221111111111",
        "1111221111111111",
        "1111222222111111",
        "1111222222111111",
        "1112211111111111",
        "1112211111111111",
        "1112211111111111",
        "1112211111111111",
        "1112211111111111",
        "1111111111111111",
        ".11111111111111.",
    )),
    # Hawaiian: a hibiscus flower
    "HAL": ((PINK, PLUM, YELLOW), (
        ".22222222222222.",
        "2222221111222222",
        "2222221111222222",
        "2222211111122222",
        "2211121111211122",
        "2111112112111112",
        "2111112112111112",
        "2111111331111112",
        "2211121331211122",
        "2222111111112222",
        "2221111111111222",
        "2221111111111222",
        "2221111111111222",
        "2221111221111222",
        "2222222222222222",
        ".22222222222222.",
    )),
    # FedEx: Fed over Ex
    "FDX": ((VIOLET, ORANGE), (
        "................",
        ".1111.........1.",
        ".1.....11.....1.",
        ".111..1..1..111.",
        ".1....1111.1..1.",
        ".1....1....1..1.",
        ".1.....111..111.",
        "................",
        "................",
        ".2222...........",
        ".2..............",
        ".222..2..2......",
        ".2.....22.......",
        ".2.....22.......",
        ".2222.2..2......",
        "................",
    )),
    # UPS: the shield
    "UPS": ((BROWN, AMBER), (
        ".22222222222222.",
        "2111111111111112",
        "2111111111111112",
        "2111111111111112",
        "2112121221112212",
        "2112121212121112",
        "2112121221112112",
        "2112121211111212",
        "2112221211122112",
        "2111111111111112",
        "2111111111111112",
        ".21111111111112.",
        "..211111111112..",
        "...2211111122...",
        ".....221122.....",
        ".......22.......",
    )),
    # Air Canada: maple leaf in a ring
    "ACA": ((RED,), (
        ".....111111.....",
        "...11......11...",
        "..1..........1..",
        ".1.....11.....1.",
        ".1....1111....1.",
        "1..1..1111..1..1",
        "1..11.1111.11..1",
        "1..1111111111..1",
        "1.111111111111.1",
        "1..1111111111..1",
        "1...11111111...1",
        ".1.1111..1111.1.",
        ".1.....11.....1.",
        "..1....11....1..",
        "...11..11..11...",
        ".....111111.....",
    )),
    # British Airways: the two-colour ribbon
    "BAW": ((ROYAL, RED), (
        "................",
        "................",
        "................",
        "..........11111.",
        "......1111111111",
        "...111111111111.",
        ".11111111111....",
        "11111111........",
        ".22222222222....",
        "...222222222222.",
        ".......222222222",
        "...........2222.",
        "................",
        "................",
        "................",
        "................",
    )),
    # Lufthansa: the crane in a ring
    "DLH": ((NAVY, YELLOW), (
        ".11111111111111.",
        "1111122222211111",
        "1112211111122111",
        "1121111111121211",
        "1121111111211211",
        "1211221112111121",
        "1211122221111121",
        "1211112221111121",
        "1211112222111121",
        "1211121122111121",
        "1211211112211121",
        "1122111111211211",
        "1121111111111211",
        "1112211111122111",
        "1111122222211111",
        ".11111111111111.",
    )),
    # Air France: the slanted tail stripes
    "AFR": ((ROYAL, WHITE, RED), (
        ".22211111122112.",
        "2221111112211122",
        "2221111112211223",
        "2211111122111223",
        "2211111122112233",
        "2111111221112233",
        "2111111221122333",
        "1111112211122333",
        "1111112211223333",
        "1111122111223332",
        "1111122112233332",
        "1111221112233322",
        "1111221122333322",
        "1112211122333222",
        "1112211223333222",
        ".12211122333222.",
    )),
    # KLM: crown and letters
    "KLM": ((SKY,), (
        ".......1........",
        "......111.......",
        ".......1........",
        "................",
        "...11.111.11....",
        "................",
        "..11111111111...",
        "..11111111111...",
        "................",
        "................",
        "..1.1.1...1.1...",
        "..1.1.1...111...",
        "..11..1...111...",
        "..1.1.1...1.1...",
        "..1.1.111.1.1...",
        "................",
    )),
    # Allegiant: the sunburst on blue
    "AAY": ((ROYAL, YELLOW, ORANGE), (
        ".11111111111111.",
        "1111111331111111",
        "1131111331111311",
        "1133111111113311",
        "1111112222111111",
        "1111222222221111",
        "1111222222221111",
        "1331222222221331",
        "1331222222221331",
        "1111222222221111",
        "1111222222221111",
        "1111112222111111",
        "1133111111113311",
        "1131111331111311",
        "1111111331111111",
        ".11111111111111.",
    )),
    # Sun Country: the orange sun setting over stripes
    "SCX": ((NAVY, ORANGE), (
        ".11111111111111.",
        "1111111111111111",
        "1111112222111111",
        "1111222222221111",
        "1112222222222111",
        "1122222222222211",
        "1122222222222211",
        "1222222222222221",
        "1222222222222221",
        "1111111111111111",
        "1122222222222211",
        "1111111111111111",
        "1112222222222111",
        "1111111111111111",
        "1111122222211111",
        ".11111111111111.",
    )),
    # Breeze: a white b over a blue breeze
    "MXY": ((NAVY, WHITE, SKY), (
        ".11111111111111.",
        "1111111111111111",
        "1112211111111111",
        "1112211111111111",
        "1112211111111111",
        "1112212222111111",
        "1112222222221111",
        "1112221111222111",
        "1112211111122111",
        "1112211111122111",
        "1112221111222111",
        "1112222222221111",
        "1112212222111111",
        "1111111111111111",
        "1333333333333331",
        ".11111111111111.",
    )),
    # Avelo: yellow chevrons on purple
    "VXP": ((VIOLET, YELLOW), (
        ".11111111111111.",
        "1111111111111111",
        "1111111221111111",
        "1111112222111111",
        "1111122222211111",
        "1111222112221111",
        "1112221111222111",
        "1122211221122211",
        "1222112222112221",
        "1221122222211221",
        "1111222112221111",
        "1112221111222111",
        "1122211111122211",
        "1222111111112221",
        "1111111111111111",
        ".11111111111111.",
    )),
    # WestJet: white maple leaf on teal
    "WJA": ((TEAL, WHITE), (
        ".11111111111111.",
        "1111111221111111",
        "1111112222111111",
        "1211112222111121",
        "1221112222111221",
        "1222112222112221",
        "1222222222222221",
        "1122222222222211",
        "1112222222222111",
        "1111222222221111",
        "1122222222222211",
        "1112222222222111",
        "1111122112211111",
        "1111111221111111",
        "1111111221111111",
        ".11111111111111.",
    )),
    # Aeromexico: the eagle knight's head
    "AMX": ((NAVY, WHITE, GREY), (
        ".11111111111111.",
        "1111111111111111",
        "1111111222223111",
        "1111122222222331",
        "1111222222222233",
        "1112211222222223",
        "1122211222222223",
        "2222222222222223",
        "2222222222222233",
        "2211111222222231",
        "1111122222222331",
        "1111111222222311",
        "1111111222223111",
        "1111111222223111",
        "1111112222231111",
        ".11111111111111.",
    )),
    # Volaris: the lowercase v
    "VOI": ((PINK,), (
        "................",
        "................",
        "................",
        "111..........111",
        "111..........111",
        ".111........111.",
        ".111........111.",
        "..111......111..",
        "..111......111..",
        "...111....111...",
        "...111....111...",
        "....111..111....",
        "....11111111....",
        ".....111111.....",
        "......1111......",
        "................",
    )),
    # Copa: the gold globe on blue
    "CMP": ((NAVY, AMBER), (
        ".....222222.....",
        "...2221111222...",
        "..221121121122..",
        ".22111211211122.",
        ".21112111121112.",
        "2111211111121112",
        "2222222222222222",
        "2111211111121112",
        "2111211111121112",
        "2222222222222222",
        "2111211111121112",
        ".21112111121112.",
        ".22111211211122.",
        "..221121121122..",
        "...2221111222...",
        ".....222222.....",
    )),
    # Avianca: white a on a red disc
    "AVA": ((RED, WHITE), (
        ".....111111.....",
        "...1111111111...",
        "..111111111111..",
        ".11111111111111.",
        ".11112222222111.",
        "1111222222222111",
        "1111111111222111",
        "1111122222222111",
        "1111222222222111",
        "1112221111222111",
        "1112221111222111",
        ".11222222222221.",
        ".11122222212221.",
        "..111111111111..",
        "...1111111111...",
        ".....111111.....",
    )),
    # Virgin Atlantic: the white V on red
    "VIR": ((RED, WHITE), (
        ".11111111111111.",
        "1111111111111111",
        "1111111111111221",
        "1221111111112221",
        "1222111111122211",
        "1122211111222111",
        "1122211111222111",
        "1112221112221111",
        "1112221112221111",
        "1111222122211111",
        "1111222222211111",
        "1111122222111111",
        "1111122222111111",
        "1111112221111111",
        "1111111111111111",
        ".11111111111111.",
    )),
    # Aer Lingus: the shamrock
    "EIN": ((GREEN,), (
        "....111..111....",
        "...1111111111...",
        "...1111111111...",
        "....11111111....",
        ".....111111.....",
        ".111...11...111.",
        "11111..11..11111",
        ".11111111111111.",
        ".11111111111111.",
        "11111..11..11111",
        ".111...11...111.",
        ".......11.......",
        ".......11.......",
        "........11......",
        ".........11.....",
        "................",
    )),
    # Scandinavian: the SAS letters
    "SAS": ((ROYAL, WHITE), (
        ".11111111111111.",
        "1111111111111111",
        "1111111111111111",
        "1111111111111111",
        "1122211221112221",
        "1211112112121111",
        "1211112112121111",
        "1122112222112211",
        "1111212112111121",
        "1111212112111121",
        "1222112112122211",
        "1111111111111111",
        "1111111111111111",
        "1111111111111111",
        "1111111111111111",
        ".11111111111111.",
    )),
    # Swiss: the white cross on red
    "SWR": ((RED, WHITE), (
        ".11111111111111.",
        "1111111111111111",
        "1111111111111111",
        "1111112222111111",
        "1111112222111111",
        "1111112222111111",
        "1112222222222111",
        "1112222222222111",
        "1112222222222111",
        "1112222222222111",
        "1111112222111111",
        "1111112222111111",
        "1111112222111111",
        "1111111111111111",
        "1111111111111111",
        ".11111111111111.",
    )),
    # Iberia: the yellow crown over the red curve
    "IBE": ((RED, YELLOW), (
        "................",
        "................",
        ".2.....22.....2.",
        ".22...2222...22.",
        ".222.222222.222.",
        ".22222222222222.",
        ".22222222222222.",
        "..222222222222..",
        "................",
        "1..............1",
        "11............11",
        ".111........111.",
        "..111111111111..",
        "...1111111111...",
        ".....111111.....",
        "................",
    )),
    # TAP Air Portugal: green TAP under the red arc
    "TAP": ((GREEN, RED), (
        "................",
        ".....222222.....",
        "...2222222222...",
        "..222......222..",
        ".22..........22.",
        ".2............2.",
        "................",
        ".1111..11..111..",
        "..11..1..1.1..1.",
        "..11..1..1.1..1.",
        "..11..1111.111..",
        "..11..1..1.1....",
        "..11..1..1.1....",
        "..11..1..1.1....",
        "................",
        "................",
    )),
    # Austrian: red, white, red
    "AUA": ((RED, WHITE), (
        ".11111111111111.",
        "1111111111111111",
        "1111111111111111",
        "1111111111111111",
        "1111111111111111",
        "2222222222222222",
        "2222222222222222",
        "2222222222222222",
        "2222222222222222",
        "2222222222222222",
        "2222222222222222",
        "1111111111111111",
        "1111111111111111",
        "1111111111111111",
        "1111111111111111",
        ".11111111111111.",
    )),
    # Turkish: the white goose on a red disc
    "THY": ((RED, WHITE), (
        ".....111111.....",
        "...1111111111...",
        "..111111111122..",
        ".11111111112221.",
        ".11111111122211.",
        "1111111112222111",
        "1111111122221111",
        "1222111222211111",
        "1122222222222111",
        "1111222222222221",
        "1111111222221111",
        ".11111111111111.",
        ".11111111111111.",
        "..111111111111..",
        "...1111111111...",
        ".....111111.....",
    )),
    # Emirates: the UAE flag from the tail
    "UAE": ((RED, GREEN, WHITE), (
        "................",
        "................",
        "1111222222222222",
        "1111222222222222",
        "1111222222222222",
        "1111222222222222",
        "1111333333333333",
        "1111333333333333",
        "1111333333333333",
        "1111333333333333",
        "1111............",
        "1111............",
        "1111............",
        "1111............",
        "................",
        "................",
    )),
    # Qatar: the white oryx on burgundy
    "QTR": ((BURGUNDY, WHITE), (
        ".11111111111111.",
        "1111111111112211",
        "1111111112221111",
        "1111111222112211",
        "1111122211221111",
        "1112222222111111",
        "1122222211111111",
        "1111122222222211",
        "1111222222222221",
        "1111222222222221",
        "1111222222222221",
        "1111221111112211",
        "1111221111112211",
        "1111211111111211",
        "1111211111111211",
        ".11111111111111.",
    )),
    # Air India: the gold window arch on red
    "AIC": ((RED, AMBER, VIOLET), (
        ".11111111111111.",
        "1111111221111111",
        "1111112222111111",
        "1111122332211111",
        "1111223333221111",
        "1112233333322111",
        "1112233333322111",
        "1122333333332211",
        "1122333333332211",
        "1122333333332211",
        "1122333333332211",
        "1122333333332211",
        "1122333333332211",
        "1122333333332211",
        "1122333333332211",
        ".12233333333221.",
    )),
    # All Nippon: the ANA letters over the blue bar
    "ANA": ((SKY, ROYAL), (
        "................",
        "................",
        "................",
        "..11..1..1..11..",
        ".1..1.11.1.1..1.",
        ".1..1.11.1.1..1.",
        ".1111.1.11.1111.",
        ".1..1.1.11.1..1.",
        ".1..1.1..1.1..1.",
        ".1..1.1..1.1..1.",
        "................",
        "2222222222222222",
        "2222222222222222",
        "................",
        "................",
        "................",
    )),
    # Japan Airlines: the red crane circle
    "JAL": ((RED,), (
        ".....111111.....",
        "...1111111111...",
        "..111111111111..",
        ".111...1111111..",
        ".11...1111..111.",
        "111..111.....111",
        "11..111.......11",
        "11...1........11",
        "11............11",
        "111..........111",
        ".1............1.",
        ".11.1......1.11.",
        "..11.11..11.11..",
        "...1111111111...",
        "....11111111....",
        ".....111111.....",
    )),
    # Korean Air: the red and blue taegeuk
    "KAL": ((RED, ROYAL, WHITE), (
        ".....111111.....",
        "...1111111111...",
        "..111111111111..",
        ".11111111111111.",
        ".11111111111111.",
        "1111111111333311",
        "1111111113322333",
        "1111111132222223",
        "3111111322222222",
        "3331133222222222",
        "2233332222222222",
        ".22222222222222.",
        ".22222222222222.",
        "..222222222222..",
        "...2222222222...",
        ".....222222.....",
    )),
    # Ethiopian: green, yellow and red stripes
    "ETH": ((GREEN, YELLOW, RED), (
        "......1111.2222.",
        ".....1111.2222.3",
        "....1111.2222.33",
        "...1111.2222.333",
        "..1111.2222.3333",
        ".1111.2222.3333.",
        "1111.2222.3333..",
        "111.2222.3333...",
        "11.2222.3333....",
        "1.2222.3333.....",
        ".2222.3333......",
        "2222.3333.......",
        "222.3333........",
        "22.3333.........",
        "2.3333..........",
        ".3333...........",
    )),
    # Kalitta: the red K
    "CKS": ((RED,), (
        "................",
        "..111.....1111..",
        "..111....1111...",
        "..111...1111....",
        "..111..1111.....",
        "..111.1111......",
        "..11111111......",
        "..1111111.......",
        "..11111111......",
        "..111.11111.....",
        "..111..11111....",
        "..111...11111...",
        "..111....11111..",
        "..111.....11111.",
        "................",
        "................",
    )),
}
# Regional carriers that fly for a single mainline brand.
REGIONAL = {
    "ENY": "AAL", "JIA": "AAL", "PDT": "AAL",
    "ASH": "UAL", "GJS": "UAL", "UCA": "UAL",
    "EDV": "DAL", "QXE": "ASA",
    "JZA": "ACA", "ROU": "ACA",
    "KLC": "KLM",
    "CLH": "DLH", "DLA": "DLH",
    "CFE": "BAW", "EFW": "BAW",
    "HOP": "AFR",
    "IBS": "IBE", "ANE": "IBE",
    "SLI": "AMX",
    "WEN": "WJA",
    "PGA": "TAP",
    "AKX": "ANA",
    "JLJ": "JAL",
}  # fmt: skip
# Regionals that fly for several brands are matched on the aircraft's owner.
OWNER_WORDS = (
    ("AMERICAN AIR", "AAL"), ("AMERICAN EAGLE", "AAL"),
    ("UNITED AIR", "UAL"), ("UNITED EXPRESS", "UAL"),
    ("DELTA AIR", "DAL"), ("DELTA CONN", "DAL"),
    ("ALASKA AIR", "ASA"),
    ("ALLEGIANT AIR", "AAY"),
    ("SUN COUNTRY", "SCX"),
    ("BREEZE AVIATION", "MXY"),
    ("KALITTA AIR", "CKS"),
)  # fmt: skip
# Shown when the airline is unknown or the flight is private.
PLANE = (
    ".......##.......",
    ".......##.......",
    ".......##.......",
    "......####......",
    ".....######.....",
    "...##########...",
    ".##############.",
    "################",
    "##....####....##",
    "......####......",
    "......####......",
    ".....######.....",
    "....########....",
    "...##..##..##...",
    "................",
    "................",
)


# Shown in place of a flag for a helicopter, in the layout of a FLAGS entry.
HELICOPTER = ((GREY,), (
    "................",
    "................",
    "..1111111111111.",
    ".........1......",
    ".......11111....",
    "1.....11111111..",
    "1....1111111111.",
    "111111111111111.",
    "1....1111111111.",
    "......11111111..",
    ".......1....1...",
    ".....1111111111.",
    "................",
    "................",
    "................",
    "................",
))


def choose_flag(callsign, info):
    """The FLAGS entry for this flight, or None for the plain aircraft icon."""
    code = info["icao"]
    if not code and len(callsign) > 3 and callsign[:3].isalpha() and callsign[3].isdigit():
        code = callsign[:3]
    code = REGIONAL.get(code, code)
    if code in FLAGS:
        return FLAGS[code]
    for words, brand in OWNER_WORDS:
        if words in info["owner"]:
            return FLAGS[brand]
    return None


painted_flag = False  # what flag_bitmap currently holds


def paint_flag(flag):
    global painted_flag
    if flag is painted_flag:
        return
    painted_flag = flag
    if flag is None:
        flag_palette[1] = GREY
        for y in range(16):
            for x in range(16):
                flag_bitmap[x, y] = 1 if PLANE[y][x] == "#" else 0
        return
    colours, rows = flag
    for i in range(3):
        flag_palette[i + 1] = colours[i] if i < len(colours) else BLACK
    for y in range(16):
        row = rows[y]
        for x in range(16):
            flag_bitmap[x, y] = 0 if row[x] == "." else ord(row[x]) - 48  # "1" is 49


def short_airline(name):
    """'SOUTHWEST AIRLINES' -> 'SOUTHWEST', for names too long for one line."""
    for suffix in (" AIRLINES", " AIR LINES", " AIRWAYS", " AIRLINE"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def show_page(page):
    """One page of the bottom line: (left text, colour, right text, colour).
    The right side has priority; the left is trimmed to keep a 2 px gap.
    A page with a fifth item is the trip progress page: the item is the part
    of the journey flown, from 0 to 1, drawn as a bar between the two texts
    (see trip_pages()). On every other page the bar is hidden."""
    ltext, lcolour, rtext, rcolour = page[:4]
    if len(page) > 4:
        # 2 dark columns on each side; text_px() counts the gap after a glyph
        start = text_px(ltext) + 1
        flag_bar.show(start, 25, WIDTH - text_px(rtext) - 2 - start, page[4])
    else:
        flag_bar.hide()
    while text_px(rtext) > WIDTH:
        rtext = rtext[:-1]
    room = WIDTH - 1 - text_px(rtext) if rtext else WIDTH
    while ltext and text_px(ltext) > room:
        ltext = ltext[:-1]
    page_left.color = lcolour
    page_left.text = ltext
    page_right.color = rcolour
    page_right.x = WIDTH - text_px(rtext)
    page_right.text = rtext


COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


def compass(deg):
    """Nearest of the eight compass points to a bearing in degrees, in the
    wide compass letters."""
    point = COMPASS[((int(deg + 0.5) * 2 + 45) // 90) % 8]
    return "".join(WIDE[c] for c in point)


def speed_shown(plane):
    """The speed to show for an aircraft, as text and the colour for it: its
    speed over the ground, or with AIRSPEED on and the wind known, its
    estimated speed through the air. That one is in another colour, so the
    two cannot be mistaken for each other."""
    if AIRSPEED and plane.get("air_mph") is not None:
        return "{}mph".format(plane["air_mph"]), SKY
    if plane["speed_mph"] is None:
        return "", VIOLET
    return "{}mph".format(plane["speed_mph"]), VIOLET


def height_shown(plane):
    """An aircraft's height as text and the colour to show it in: above sea
    level, or with AGL on and the ground under it known, above the ground.
    The second is yellow and the first green, like the two speeds."""
    if plane["alt_ft"] is None:
        return "", GREEN
    if AGL and plane.get("agl_ft") is not None:
        return "{}ft".format(plane["agl_ft"]), YELLOW
    return "{}ft".format(plane["alt_ft"]), GREEN


def journey(plane, info=None):
    """Where the aircraft is on its way: (the airport it is from, the one it
    is going to, the part of the way flown from 0 to 1), each airport as
    route_stops() gives it. None when that is not known.

    Routes are listed by flight number, and a number is used for more than
    one flight: often for the way there and the way back. So a listed route
    only counts if the aircraft is really between its two airports, and it
    is turned round if the aircraft is flying toward the one listed as its
    start (see trips.heads_for()). The legs come from the route list, and
    after them, if `info` is given, from what adsbdb says (see lookup()),
    which is right less often. Of the legs that fit, the one that takes the
    aircraft least out of its way wins, counting a leg that had to be turned
    round as 40 miles worse and one from adsbdb as 60 miles worse. Flights
    are often sent a long way round (Florida to New York by way of
    Tennessee, to keep clear of weather or of the busy coast), so a leg
    from the route list may be as far off the straight way as
    trips.along() allows. One from adsbdb is only believed within an eighth
    of the distance and 40 miles: better no route than a wrong one.
    This asks the route list the first time a flight number is seen, so it
    is only for the aircraft the panel describes."""
    here = (plane.get("lat"), plane.get("lon"))
    if not plane["callsign"] or here[0] is None or here[1] is None:
        return None
    try:
        stops = route_stops(plane["callsign"])
    except Exception as err:  # pylint: disable=broad-except
        print("route lookup failed:", repr(err))
        stops = []
    legs = [(a, b, 0) for a, b in zip(stops, stops[1:])]  # first to second, second to third...
    listed = len(legs)  # those after these are adsbdb's
    if info and info.get("ends"):
        legs.append((info["ends"][0], info["ends"][1], 60))
    best, best_score = None, None
    for i, (a, b, score) in enumerate(legs):
        if a[3] is None or b[3] is None:
            continue
        start, end = (a[3], a[4]), (b[3], b[4])
        fits = trips.along(start, end, here)
        if fits is None:
            continue
        part = fits[0]
        if trips.heads_for(start, end, here, plane.get("track")) is False:
            a, b, part = b, a, 1 - part  # it is on the way back
            score += 40
        detour = trips.miles(start, here) + fits[1] - fits[2]  # how far out of its way
        if i >= listed and detour > fits[2] * 0.12 + 40:
            continue  # too far off the straight way for this source to be believed
        score += detour
        if best is None or score < best_score:
            best, best_score = (a, b, part), score
    return best


def route_text(plane, info):
    """The aircraft's route for the panel, "CVG→TPA", or "" if not known."""
    found = journey(plane, info)
    if found is None:
        return ""
    return (found[0][0] or found[0][1]) + ARROW + (found[1][0] or found[1][1])


ROUTE_SECONDS = 3  # how long each way of writing the route stays up
# The route on the panel now: the details it is taken from (None if there is
# none), the pixels it has, the function that writes it, and what it says.
route_up = {"info": None, "px": 0, "put": None, "text": None, "key": None}


def route_now(info, px):
    """The route of the aircraft described as the panel writes it at this
    moment, in at most `px` pixels: its two airports' codes, or with
    ROUTE_SHOWN the place it is from ("ORLANDO→") and the place it is going
    to ("→NEW YORK") one after the other, as there is no room for both, or
    all three in turn. A name too long for its room loses its end."""
    codes, cities = info.get("route") or "", info.get("cities")
    if not ROUTE_SHOWN or not codes or not cities:
        return codes
    a, b = cities
    while a and text_px(a + ARROW) > px:
        a = a[:-1].rstrip()
    while b and text_px(ARROW + b) > px:
        b = b[:-1].rstrip()
    texts = ([codes] if ROUTE_SHOWN == 2 else []) + [a + ARROW, ARROW + b]
    return texts[uptime() // ROUTE_SECONDS % len(texts)]


def put_route(info, px, put):
    """Write the route of the aircraft described: `put` is the function that
    takes the text, `px` the room it has. It is remembered, so that
    route_turn() can write it another way when the time comes. With `info`
    None there is no route on the panel."""
    route_up.update(info=info, px=px, put=put, text=None, key=None)
    route_turn()


def route_turn():
    """Write the route the next way, if it is shown more than one way and
    this one has had its time. Called many times a second."""
    info = route_up["info"]
    key = (uptime() // ROUTE_SECONDS, ROUTE_SHOWN)  # what the wording depends on
    if info is None or key == route_up["key"]:
        return
    route_up["key"] = key
    text = route_now(info, route_up["px"])
    if text != route_up["text"]:
        route_up["text"] = text
        route_up["put"](text)


def flag_route(text):
    route_lbl.text = text


def city_name(stop):
    """The place an airport serves, for the panel; its code if not known."""
    return plain_caps(stop[2]).strip() or stop[0] or stop[1]


def trip_pages(plane, info=None):
    """The two trip progress pages for the aircraft described, if its
    journey is known: where it is from and going, by place ("CHICAGO→DENVER",
    both names shortened alike until the line fits), and its two airports'
    codes with a bar between them that shows how far along it is. The bar
    page has a fifth item, the part flown (see show_page()). [] when the
    journey is not known or trip progress is not chosen."""
    if not DETAILS_SHOWN & SHOW_TRIP:
        return []
    found = journey(plane, info)
    if found is None:
        return []
    start, end, part = found
    a, b = city_name(start), city_name(end)
    while text_px(a + ARROW + b) > WIDTH:
        if len(a) > len(b):
            a = a[:-1].rstrip()
        else:
            b = b[:-1].rstrip()
    return [
        (a + ARROW + b, TEXT_COLOUR, "", TEXT_COLOUR),
        (start[0] or start[1], TEXT_COLOUR, end[0] or end[1], TEXT_COLOUR, part),
    ]


def page_words(page):
    """One page of the bottom line as plain text, for the console log."""
    if len(page) > 4:
        return "{} {}% {}".format(page[0], int(page[4] * 100 + 0.5), page[2])
    return "{} {}".format(page[0], page[2]).strip()


def flight_pages(plane, info, trip=True):
    """The pages of the rotating bottom line for one aircraft: the details
    chosen in DETAILS_SHOWN. `trip` False leaves out the trip progress pages
    (and so the route lookup they need)."""
    airline = info["airline"] or info["owner"]
    if len(airline) > 16:
        airline = short_airline(airline)
    alt, alt_colour = height_shown(plane)
    speed, speed_colour = speed_shown(plane)
    fps = plane["vrate_fps"]
    if abs(fps) < 2:
        climb, climb_colour = "level", TEXT_COLOUR
    elif fps > 0:
        climb, climb_colour = "{}{}ft/s".format(UP, fps), GREEN
    else:
        climb, climb_colour = "{}{}ft/s".format(DOWN, -fps), ORANGE
    track = ""
    if plane["track"] is not None:
        deg = int(plane["track"] + 0.5) % 360
        track = "{}{} {}".format(deg, DEGREE, compass(deg))

    pages = []
    if airline and DETAILS_SHOWN & SHOW_AIRLINE:
        pages.append((airline, PINK, "", TEXT_COLOUR))
    if info["aircraft"] and DETAILS_SHOWN & SHOW_AIRCRAFT:
        pages.append((info["aircraft"], BLUE, "", TEXT_COLOUR))
    if info.get("age") and DETAILS_SHOWN & SHOW_AGE:
        pages.append((info["age"], BLUE, "", TEXT_COLOUR))
    if alt and DETAILS_SHOWN & SHOW_ALTITUDE:
        pages.append((alt, alt_colour, climb, climb_colour))
    if (speed or track) and DETAILS_SHOWN & SHOW_SPEED:
        pages.append((speed, speed_colour, track, FIGURE_COLOUR))
    if trip:
        pages += trip_pages(plane, info)
    return pages


def show_flight(plane, info):
    """Draw the flight screen. Returns the pages for the rotating bottom line."""
    name = plane["callsign"] or plane["icao24"].upper()
    fits_big = len(name) <= 7  # 7 big characters fit beside the flag
    call_big.text = name if fits_big else ""
    call_small.text = "" if fits_big else name
    put_route(info, WIDTH - TEXT_X, flag_route)
    # distance over the ground from home, and which way to look
    dist_lbl.text = "{:.1f}mi {}".format(plane["dist_mi"], compass(plane["bearing"]))
    paint_flag(HELICOPTER if info.get("heli") else choose_flag(plane["callsign"], info))
    pages = flight_pages(plane, info)
    show_page(pages[0] if pages else ("", TEXT_COLOUR, "", TEXT_COLOUR))
    show_group(flight)
    return pages


# Four views. A tap of the UP button moves to the next one, and the display's
# own page can choose one too.
#   flag     the nearest aircraft in words beside its airline flag (above)
#   radar    every aircraft in range as a dot on a round scope, north up
#            (layout_radar.py)
#   plane    the nearest aircraft drawn side-on: taking off, landing or
#            cruising (layout_motion.py)
#   airport  what is landing at and taking off from one airport
#            (layout_airport.py). This one looks around the airport, not home.
# With CYCLE on, the flag and plane views show each aircraft in range in turn
# instead of only the nearest (see "taking turns" below).
VIEW_NAMES = ("flag", "radar", "plane", "airport", "cities", "trip")
FLAG_VIEW, RADAR_VIEW, PLANE_VIEW, AIRPORT_VIEW, CITIES_VIEW, TRIP_VIEW = 0, 1, 2, 3, 4, 5
# Two views of the same thing, the traffic at the chosen airport: "airport"
# lists flight numbers and times of day, "cities" the places the flights are
# coming from or going to and minutes. They share a poll and a layout.
AIRPORT_VIEWS = (AIRPORT_VIEW, CITIES_VIEW)
view = VIEW_NAMES.index(START_VIEW) if START_VIEW in VIEW_NAMES else FLAG_VIEW
# When the view was last changed, for "change view by itself" (AUTO_MINUTES).
# A change by hand sets it again, which starts the count from the beginning.
view_since = time.monotonic()


class Borrowed:
    """What the two layout files use from this one."""


ui = Borrowed()
ui.font = FONT
ui.colours = {
    "GREY": GREY, "ORANGE": ORANGE, "GREEN": GREEN,
    "BLUE": BLUE, "PINK": PINK, "VIOLET": VIOLET,
    # The layouts ask for these three by their old names; they are the colours
    # chosen for the text (see COLOUR_ROLES), so the layouts follow the choice.
    # The radar's home dot ("WHITE") and nearest aircraft ("AMBER") follow too.
    # use_colours() changes them here when the choice changes.
    "AMBER": HEAD_COLOUR, "WHITE": TEXT_COLOUR, "CYAN": FIGURE_COLOUR,
}  # fmt: skip
ui.text_px = text_px
ui.caps = plain_caps
ui.speed = speed_shown
ui.height = height_shown
ui.compass = compass
radar = Radar(ui)
motion = Motion(ui)
board_view = Board(ui)
trip_view = Trip(ui)
ui.big = BIG
ui.degree, ui.colon = DEGREE, COLON
ui.fixed = {"YELLOW": YELLOW, "GREY": GREY, "BLUE": BLUE, "WHITE": WHITE, "AMBER": AMBER}
quiet_view = Quiet(ui)
for layout in (radar, motion, board_view, trip_view, quiet_view):
    layout.group.hidden = True
    root.append(layout.group)
    screens.append(layout.group)
station_view = Station(ui)
station_view.group.hidden = True
panel.append(station_view.group)
print("views ready")


def use_colours(names, draw=True):
    """Put the three colours named (headings, text, figures: see
    COLOUR_ROLES) on the panel at once. Each label and bar is given its
    role's colour again, in code.py's own flag view and in every layout, and
    the view on the panel is drawn again (unless `draw` is False: the caller
    redraws it anyway). Everything else reads the three when it draws."""
    global COLOURS_RUNNING, HEAD_COLOUR, TEXT_COLOUR, FIGURE_COLOUR
    COLOURS_RUNNING = list(names)
    HEAD_COLOUR, TEXT_COLOUR, FIGURE_COLOUR = [dict(TEXT_COLOURS)[n] for n in COLOURS_RUNNING]
    c = ui.colours  # what the layouts read when they colour their parts
    c["AMBER"], c["WHITE"], c["CYAN"] = HEAD_COLOUR, TEXT_COLOUR, FIGURE_COLOUR
    call_big.color = call_small.color = HEAD_COLOUR
    route_lbl.color = TEXT_COLOUR
    dist_lbl.color = FIGURE_COLOUR
    # The bottom line and the status lines are coloured each time they are
    # written; this is only until then. A status screen on the panel keeps
    # its lines as they are (a heading, a red error) until the next message.
    page_left.color = page_right.color = TEXT_COLOUR
    if view_up:
        for lbl in status_lines:
            lbl.color = TEXT_COLOUR
    flag_bar.colours(GREY, FIGURE_COLOUR, HEAD_COLOUR)
    for layout in (radar, motion, board_view, trip_view, quiet_view, station_view):
        layout.recolour()
    if draw and view_up:
        redraw()  # the bottom line and the pages kept for it, in the new colours

view_pages = []  # the flag view's rotating bottom line, for wait_showing()
# The last poll of each kind, so a view can be drawn again after a tap or
# after another screen has been up: (when, aircraft, info) for the sky around
# home and (when, code, flights) for the airport.
home_poll = None
airport_poll = None
airport_passing = []  # other aircraft near the airport at its last poll, for the page's map
FRESH_SECONDS = 90  # a poll older than this is not worth drawing
poll_wanted = False  # the view on the panel is waiting for a poll of its kind

# ---- taking turns
# The aircraft the flag or plane view is describing, so that the page can
# mark it and redraw() can put the same one back. With CYCLE off it is always
# the nearest. With CYCLE on, each of the STEP_MAX nearest gets step_seconds()
# (STEP_FLAG or STEP_PLANE, chosen on the page), then the next one has its turn.
# It is remembered by its icao24 (the aircraft's own radio address, which
# does not change), because every poll brings a new list in a new order: the
# turns carry on from the one after it instead of starting again from the
# nearest, which would mean the fourth and fifth never had a turn.
#   index  where it is in home_poll's list
#   icao   its icao24, or None when there is no aircraft to describe
#   info   what lookup() found about it, or None if not looked up yet
#   since  when its turn began, as a time.monotonic() value
#   pin    the icao24 of an aircraft tapped on the display's page, or None.
#          While it is in range it is the one described, in every view of the
#          sky around home, whatever CYCLE says. It is let go when it is
#          tapped again, or when it has been out of range for PIN_GONE
#          seconds (one poll can miss an aircraft that is still there).
#   seen   when the pinned aircraft was last in a poll
#   due    True from a tap on the page until the panel shows what it asked for
STEP_MAX = 5
PIN_GONE = 120
turn = {"index": 0, "icao": None, "info": None, "since": 0.0, "pin": None, "seen": 0.0, "due": False}


def pinned(planes):
    """Where the aircraft chosen on the page is in `planes`, or None if none
    is chosen or it is not there. Lets go of one that stays away."""
    if turn["pin"] is None:
        return None
    now = time.monotonic()
    for i, plane in enumerate(planes):
        if plane["icao24"] == turn["pin"]:
            turn["seen"] = now
            return i
    if now - turn["seen"] > PIN_GONE:
        print("the chosen aircraft has gone")
        turn["pin"] = None
    return None


def pick_aircraft(icao):
    """The page's choice of the aircraft to describe: its icao24, or "none"
    to go back to the nearest (or to taking turns). Anything that is not an
    aircraft of the last poll chooses none."""
    icao = icao.strip().lower()
    known = home_poll is not None and any(p["icao24"] == icao for p in home_poll[1])
    turn["pin"], turn["seen"] = (icao if known else None), time.monotonic()
    turn["due"] = True  # wait_showing() draws it: see show_chosen()
    print("chosen on the page:", "one aircraft" if known else "none")


def step_seconds():
    """How long each aircraft stays on the panel in the view now chosen."""
    return STEP_PLANE if view == PLANE_VIEW else STEP_FLAG


def cycling():
    """True when the view on the panel takes turns (CYCLE on, flag or plane
    view). The radar and airport views always look after themselves."""
    return CYCLE and view in (FLAG_VIEW, PLANE_VIEW)


def details(plane):
    """Airline, aircraft and route for one aircraft: from lookup() (network
    section), which asks adsbdb the first time and remembers the answer, and
    from describe(). A failure only means less to show."""
    try:
        info = lookup(plane["icao24"], plane["callsign"])
    except Exception as err:  # pylint: disable=broad-except
        print("lookup failed:", repr(err))
        info = dict(NO_INFO)
    describe(plane, info)
    return info


def describe(plane, info):
    """Put into `info` what depends on more than the aircraft's name: its
    route as it is flying it now, whether it is a helicopter (which gets a
    picture of its own), and its age if that is to be shown. Done
    again each time the aircraft is drawn, as the route can only be told
    once it is clear which way the aircraft is going."""
    found = journey(plane, info)
    if found is None:
        info["route"], info["cities"] = "", None
    else:
        info["route"] = (found[0][0] or found[0][1]) + ARROW + (found[1][0] or found[1][1])
        info["cities"] = (city_name(found[0]), city_name(found[1]))
    if DETAILS_SHOWN & SHOW_AGE:
        if "year" not in info:
            year = built_year(plane["icao24"])
            if year is not None:
                info["year"] = year
        info["age"] = age_text(info.get("year"))
    else:
        info["age"] = ""
    # after the age: its lookup also says what kind of aircraft this is
    info["heli"] = around.is_helicopter(info.get("type"), kinds.get(plane["icao24"]))


def next_turn(planes, icao):
    """Index of the aircraft after the one with this icao24 among the
    STEP_MAX nearest of `planes` (nearest first), going back to the nearest
    after the last. If that one is no longer among them, the nearest."""
    count = min(len(planes), STEP_MAX)
    for i in range(count):
        if planes[i]["icao24"] == icao:
            return (i + 1) % count
    return 0


def take_turn(planes, index, info=None):
    """Make planes[index] the aircraft described. Its details come from
    `info` if given, from the turn so far if it is the same aircraft, and
    otherwise from lookup(): only ever for the one about to be shown."""
    plane = planes[index]
    if plane["icao24"] != turn["icao"]:
        turn["icao"], turn["info"] = plane["icao24"], None
    if info is not None:
        turn["info"] = info
    elif turn["info"] is None:
        turn["info"] = details(plane)
    turn["index"] = index
    turn["since"] = time.monotonic()


def draw_described():
    """Draw the flag or plane view of the aircraft in `turn`."""
    global view_pages
    plane, info = home_poll[1][turn["index"]], turn["info"]
    describe(plane, info)
    if view == PLANE_VIEW:
        now = view_seconds()
        motion.set_flight(
            plane, info, plane_tint(plane, info), now, DETAILS_SHOWN, trip_pages(plane, info)
        )
        put_route(info, motion.route_room(), motion.set_route)
        motion.tick(now)
        show_group(motion.group)
    else:
        view_pages = show_flight(plane, info)


def turn_over(now):
    """True when the aircraft on the panel has had its turn and there is
    another one to show (wait_showing() asks this between pages)."""
    if not (cycling() and view_up and home_poll and turn["icao"] is not None):
        return False
    if turn["icao"] == turn["pin"]:
        return False  # chosen on the page: it stays
    if min(len(home_poll[1]), STEP_MAX) < 2:
        return False  # only one aircraft: it just stays on the panel
    # Half a second early, as pages are counted in steps of PAGE_SECONDS that
    # can each end a little after their time.
    return now - turn["since"] >= step_seconds() - 0.5


def next_aircraft():
    """Give the next aircraft of the last poll its turn and draw it."""
    planes = home_poll[1]
    take_turn(planes, next_turn(planes, turn["icao"]))
    draw_described()


def show_chosen():
    """After a tap on the page: describe the aircraft chosen there, or the
    nearest again, from the last poll. wait_showing() calls this, as it does
    next_aircraft(), and the web page's own code does not: an aircraft looked
    up from that deep inside the program ran out of room for the calls within
    calls ("pystack exhausted")."""
    global home_poll
    turn["due"] = False
    if not (view_up and home_poll and home_poll[1] and view in (FLAG_VIEW, RADAR_VIEW, PLANE_VIEW)):
        return
    planes = home_poll[1]
    chosen = pinned(planes) or 0
    take_turn(planes, chosen)  # looked up here, so that redraw() need not
    if chosen == 0:
        home_poll = (home_poll[0], planes, turn["info"])  # what is known of the nearest
    redraw()


def auto_view_next(index, minutes, since, now, have_airport, have_trips=False):
    """For "change view by itself": the view to move to, or None if it is
    not time yet (or the setting is off, `minutes` 0). `since` is when the
    view last changed; both times are time.monotonic() values. The airport
    and cities views are passed over while no airport has been chosen, and
    the trip view while no flights are being followed."""
    if not minutes or now - since < minutes * 60:
        return None
    index = (index + 1) % len(VIEW_NAMES)
    while (index in AIRPORT_VIEWS and not have_airport) or (index == TRIP_VIEW and not have_trips):
        index = (index + 1) % len(VIEW_NAMES)
    return index


def view_seconds():
    """The clock for the animation. time.monotonic() will not do: numbers with
    a decimal point only carry about 7 digits in CircuitPython, so after a few
    days without a restart it would move in steps of 1/10 s or more. This
    clock starts again from zero every 18 hours instead, which the animation
    shows as one skipped beat."""
    return (supervisor.ticks_ms() & 0x3FFFFFF) / 1000


# ---- the clock
# The airport view has a clock in its top row. The display has no clock chip
# and no battery, so it takes the time from the internet: every answer from
# OpenSky says what time it is (seconds since 1970, in UTC: see
# fetch_states()), and clock_check() in the network section finds how far the
# time at home is from UTC. Whole numbers throughout: view_seconds() says why.
clock = {"utc": None, "at": 0, "offset": None}


def uptime():
    """Whole seconds since the display started."""
    return time.monotonic_ns() // 1000000000


def local_time(now=None):
    """The time at home in whole seconds since 1970, moved to the clock's
    time zone, or None while the time or the time zone is not known."""
    if clock["utc"] is None or clock["offset"] is None:
        return None
    if now is None:
        now = uptime()
    return clock["utc"] + (now - clock["at"]) + clock["offset"]


def clock_text(now=None, later=0):
    """The time at home as the panel shows it, like "9:41" (12-hour, without
    AM or PM, and with the narrow colon), or "" while the time or the time
    zone is not known. `later` is a number of seconds to add: the time it
    will be then, or with a minus was. `now` is uptime(); only the tests
    pass it."""
    local = local_time(now)
    if local is None:
        return ""
    local += int(later)
    return "{}{}{:02d}".format((local // 3600 + 11) % 12 + 1, COLON, local // 60 % 60)


def plane_tint(plane, info):
    """Colour for the side-on aircraft: the first of its airline's colours
    that is not too dark for such a small drawing."""
    flag = choose_flag(plane["callsign"], info)
    if flag is not None:
        for colour in flag[0]:
            if colour not in (NAVY, BROWN, MAROON, PLUM):
                return colour
    return WHITE


def quiet_clock():
    """Put the time on the quiet-sky screen. False if it is not known."""
    local = local_time()
    if local is None:
        return False
    hour = local // 3600 % 24
    quiet_view.set_clock((hour + 11) % 12 + 1, local // 60 % 60, "PM" if hour >= 12 else "AM")
    return True


def draw_quiet():
    """The screen for a sky without aircraft: the time, the date and the
    weather at home. While the time is not known yet, just words."""
    if not quiet_clock():
        show("CLEAR SKIES", "NOTHING WITHIN", "{}km".format(int(RADIUS_KM)))
        return
    now = weather_now()
    lines = []
    if now:
        lines.append(now["words"])
    lines.append(around.date_text(local_time()))
    if now and now["wind"] is not None:
        if now["wind"] < 1 or now["from"] is None:
            lines.append("NO WIND")
        else:
            lines.append("WIND {} {}".format(now["wind"], compass(now["from"])))
    lines.append("NO PLANES")
    coming = station_soon()
    if coming:
        lines.append(coming)
    quiet_view.update(now, lines)
    show_group(quiet_view.group)


def draw_view(planes, info, when=None, again=False):
    """Draw the current view of the sky around home. `planes` is every
    aircraft in range, nearest first; `info` describes the nearest one, or
    is None if it has not been looked up (it then is, if the view needs it).
    `again` is True when redraw() draws the same poll once more: the
    aircraft that was being described is then put back."""
    global home_poll, view_pages, view_up
    chosen = pinned(planes)  # the one tapped on the page, if it is here
    turn["due"] = False  # whatever was asked for there is drawn now
    if planes and info is None and not cycling() and chosen is None:
        info = details(planes[0])  # the nearest is the one described
    home_poll = (when or time.monotonic(), planes, info)
    view_pages = []
    if not planes:
        turn["icao"] = None
    elif chosen is not None:
        take_turn(planes, chosen, info if chosen == 0 else None)
    elif not cycling():
        take_turn(planes, 0, info)
    else:
        keep = None  # where the aircraft having its turn is in the new list
        for i in range(min(len(planes), STEP_MAX)):
            if planes[i]["icao24"] == turn["icao"]:
                keep = i
                break
        if keep is None:  # the first poll, or it has gone: start from the nearest
            take_turn(planes, 0, info)
        elif again:  # the same one again, with a whole turn
            take_turn(planes, keep)
        elif time.monotonic() - turn["since"] < step_seconds() - 0.5:
            turn["index"] = keep  # a new poll: it finishes its turn where it is now
        else:
            take_turn(planes, next_turn(planes, turn["icao"]))
    if view == RADAR_VIEW:
        # the one described: the nearest, or the one chosen on the page
        radar.update(planes, "", RADIUS_KM, turn["index"] if planes else 0)
        put_route(turn["info"] if planes else None, WIDTH - radar.text_x, radar.set_route)
        show_group(radar.group)
    elif not planes:
        draw_quiet()
    else:
        draw_described()
    view_up = True  # after show(), which clears it


def draw_airport(code, flights, when=None):
    """Draw the airport view: `flights` as airport_traffic() returns them."""
    global airport_poll, view_pages, view_up
    airport_poll = (when or time.monotonic(), code, flights)
    view_pages = []
    board_view.update(code, flights, clock_text(), view == CITIES_VIEW)
    show_group(board_view.group)
    view_up = True


def redraw():
    """Draw the current view from the last poll of its kind. If there is none
    recent enough, say so on the panel and ask for one."""
    global poll_wanted, view_pages, view_up
    if view == TRIP_VIEW:
        draw_trip()  # it has no poll of its own kind to wait for
        return
    last = airport_poll if view in AIRPORT_VIEWS else home_poll
    if view in AIRPORT_VIEWS and AIRPORT is None:
        view_pages = []
        show_lines(
            (
                (VIEW_NAMES[view].upper() + " VIEW", HEAD_COLOUR),
                ("CHOOSE AN", TEXT_COLOUR),
                ("AIRPORT AT", TEXT_COLOUR),
                (LOCAL_NAME.upper(), FIGURE_COLOUR),
                (".LOCAL", FIGURE_COLOUR),
            )
        )
    elif last is not None and time.monotonic() - last[0] < FRESH_SECONDS:
        if view in AIRPORT_VIEWS:
            draw_airport(last[1], last[2], last[0])
        else:
            draw_view(last[1], last[2], last[0], again=True)
    else:
        view_pages = []
        show(VIEW_NAMES[view].upper() + " VIEW", "ONE MOMENT", "")
        poll_wanted = True
    view_up = True


def set_view(index):
    """Switch to another view and draw it. While a status screen is up (an
    error, say) the change only takes effect at the next poll."""
    global view
    view = index % len(VIEW_NAMES)
    if view_up:
        redraw()


def animate():
    """Move the side-on aircraft on. Returns True while it is on the panel."""
    if motion.group.hidden:
        return False
    motion.tick(view_seconds())
    return True


# ------------------------------------------------------------------ network
pool = socketpool.SocketPool(wifi.radio)
requests = adafruit_requests.Session(pool, ssl.create_default_context())

# A secure (https) connection is only trusted if the site's certificate was
# signed by an authority the board knows. The route list (ROUTES_URL) uses one
# that is not in CircuitPython's built-in set, so that authority's public root
# certificate is given here: "GTS Root R4" of Google Trust Services, copied
# from the Mac's own list of trusted roots. It is public, not a secret, and
# is only used for the route list. It runs out in June 2036. If the site ever
# moves to another authority, route lookups fail, and the airport view just
# leaves its "from / to" column empty.
ROUTES_ROOT = """-----BEGIN CERTIFICATE-----
MIICCTCCAY6gAwIBAgINAgPlwGjvYxqccpBQUjAKBggqhkjOPQQDAzBHMQswCQYD
VQQGEwJVUzEiMCAGA1UEChMZR29vZ2xlIFRydXN0IFNlcnZpY2VzIExMQzEUMBIG
A1UEAxMLR1RTIFJvb3QgUjQwHhcNMTYwNjIyMDAwMDAwWhcNMzYwNjIyMDAwMDAw
WjBHMQswCQYDVQQGEwJVUzEiMCAGA1UEChMZR29vZ2xlIFRydXN0IFNlcnZpY2Vz
IExMQzEUMBIGA1UEAxMLR1RTIFJvb3QgUjQwdjAQBgcqhkjOPQIBBgUrgQQAIgNi
AATzdHOnaItgrkO4NcWBMHtLSZ37wWHO5t5GvWvVYRg1rkDdc/eJkTBa6zzuhXyi
QHY7qca4R9gq55KRanPpsXI5nymfopjTX15YhmUPoYRlBtHci8nHc8iMai/lxKvR
HYqjQjBAMA4GA1UdDwEB/wQEAwIBhjAPBgNVHRMBAf8EBTADAQH/MB0GA1UdDgQW
BBSATNbrdP9JNqPV2Py1PsVq8JQdjDAKBggqhkjOPQQDAwNpADBmAjEA6ED/g94D
9J+uHXqnLrmvT/aDHQ4thQEd0dlq7A/Cr8deVl5c1RxYIigL9zC2L7F8AjEA8GE8
p/SgguMh1YQdc4acLa/KNJvxn7kjNuK8YAOdgLOaVsjh4rsUecrNIdSUtUlD
-----END CERTIFICATE-----
"""
try:
    routes_ssl = ssl.create_default_context()
    routes_ssl.load_verify_locations(cadata=ROUTES_ROOT)
    route_requests = adafruit_requests.Session(pool, routes_ssl)
except Exception as err:  # pylint: disable=broad-except
    print("route list not available:", repr(err))
    route_requests = None

token = None
token_time = 0
# Longest wait, in seconds, for each step of a download. Without a limit a
# stalled server could hold the program up for longer than the watchdog allows.
NET_TIMEOUT = 30


class RateLimited(Exception):
    pass


def connect():
    if wifi.radio.connected:
        info = wifi.radio.ap_info
        if info is not None and info.ssid == WIFI_SSID:
            return
        # CircuitPython itself joins the settings.toml network at power-on.
        # If the phone-saved network is a different one, leave that one first.
        wifi.radio.stop_station()
    feed()
    wifi.radio.connect(WIFI_SSID, WIFI_PASSWORD)


def get_token(force=False):
    """OpenSky OAuth2 client-credentials token. Tokens last 30 minutes."""
    global token, token_time
    if not AUTHENTICATED:
        return None
    if token and not force and time.monotonic() - token_time < 25 * 60:
        return token
    body = "grant_type=client_credentials&client_id={}&client_secret={}".format(
        CLIENT_ID, CLIENT_SECRET
    )
    feed()
    resp = requests.post(
        TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=NET_TIMEOUT,
    )
    try:
        if resp.status_code != 200:
            raise RuntimeError("token HTTP {}".format(resp.status_code))
        token = resp.json()["access_token"]
        token_time = time.monotonic()
    finally:
        resp.close()
    return token


def clock_set(utc):
    """Take the time of day from an answer of OpenSky's: `utc` is seconds
    since 1970."""
    if isinstance(utc, int) and utc > 1700000000:  # anything else is not a time
        clock["utc"], clock["at"] = utc, uptime()


CLOCK_CHECK = 3600  # seconds between looks at the time zone: summer time comes and goes
CLOCK_RETRY = 600  # seconds before another try when the lookup failed
clock_due = 0  # when clock_check() next has something to do


def zone_offset(zone):
    """How many seconds the time in the time zone called `zone` is ahead of
    UTC right now, from a weather service that knows the world's time zones
    and their summer time. With "" it is the zone home is in: the service is
    then given home's position to two decimal places, about 1 km. With a
    name it is given no position at all. Raises an error if there is no
    answer; RuntimeError("lookup HTTP 400") means no zone has that name."""
    if zone:
        where = "latitude=0&longitude=0&timezone=" + url_encode(zone)
    else:
        where = "latitude={:.2f}&longitude={:.2f}&timezone=auto".format(HOME_LAT, HOME_LON)
    found = _fetch("{}?{}&forecast_days=1".format(TIMEZONE_URL, where))
    return int(found["utc_offset_seconds"])


def clock_check():
    """Find how far the clock's time zone (TIME_ZONE, or home's) is from UTC,
    unless that was done within the last hour. If there is no answer, the
    last figure is kept, and with no figure at all the clock stays off the
    panel: no time is better than a wrong one."""
    global clock_due
    now = time.monotonic()
    if now < clock_due:
        return
    clock_due = now + CLOCK_RETRY
    try:
        clock["offset"] = zone_offset(TIME_ZONE)
        clock_due = now + CLOCK_CHECK
    except Exception as err:  # pylint: disable=broad-except
        print("time zone lookup failed:", repr(err))


# ---- the weather at home, for the quiet-sky screen
WEATHER_CHECK = 1800  # seconds between looks at the weather
WEATHER_RETRY = 600  # seconds before another try when the lookup failed
WEATHER_STALE = 2 * 3600  # weather older than this is not shown
# due: when to look again; got: when last fetched; now: as around.weather() gives it
weather = {"due": 0, "got": 0, "now": None}


def weather_check():
    """Fetch the weather at home, unless that was done in the last half hour.
    Only called while it is about to be used: when there is no aircraft to
    show, and before the space station comes over. It is the service that
    also gives the time zone, and it is told no more than for that: home's
    position to two decimal places, about 1 km."""
    now = uptime()
    if now < weather["due"]:
        return
    weather["due"] = now + WEATHER_RETRY
    try:
        found = _fetch(
            "{}?latitude={:.2f}&longitude={:.2f}&timezone=auto&forecast_days=1"
            "&current=temperature_2m,weather_code,is_day,wind_speed_10m,wind_direction_10m"
            "&daily=temperature_2m_max,temperature_2m_min"
            "&temperature_unit=fahrenheit&wind_speed_unit=mph".format(
                TIMEZONE_URL, HOME_LAT, HOME_LON
            )
        )
        weather["now"] = around.weather(found)
        weather["got"], weather["due"] = now, now + WEATHER_CHECK
    except Exception as err:  # pylint: disable=broad-except
        print("weather lookup failed:", repr(err))


def weather_now():
    """The weather at home, or None if it is not known or too old."""
    if weather["now"] is None or uptime() - weather["got"] > WEATHER_STALE:
        return None
    return weather["now"]


# ---- winds aloft, for the airspeed estimate
# An aircraft's speed through the air is its speed over the ground with the
# wind taken out: flying east at 500 mph over the ground with a 50 mph wind
# from behind, it is doing 450 through the air. The wind is very different at
# different heights, so the weather service is asked for it at nine pressure
# levels and at the ground. Each level is listed with its height in feet on
# the standard scale, which is the same scale an aircraft's own reported
# altitude uses, so the two can be compared directly.
WIND_LEVELS = (
    (925, 2500), (850, 4780), (700, 9880), (600, 13800), (500, 18290),
    (400, 23570), (300, 30070), (250, 34000), (200, 38660),
)  # fmt: skip
WIND_CHECK = 1800  # seconds between looks at the wind: it changes slowly
WIND_RETRY = 600  # seconds before another try when the lookup failed
WIND_STALE = 3 * 3600  # winds older than this are not used
# place ("38.9,-77.0") -> [when to look again, when last fetched, table]
winds = {}


def wind_table(found):
    """The weather service's answer as a list of (height in feet, mph towards
    the east, mph towards the north), lowest first. The service gives each
    wind as a speed and the direction it comes FROM."""
    now = found["current"]
    ground = (found.get("elevation") or 0) * 3.28084
    levels = [(ground, "10m")]
    for hpa, feet in WIND_LEVELS:
        if feet > ground + 500:  # a level below the ground has no wind
            levels.append((feet, "{}hPa".format(hpa)))
    table = []
    for feet, name in levels:
        speed, bearing = now.get("wind_speed_" + name), now.get("wind_direction_" + name)
        if speed is not None and bearing is not None:
            a = math.radians(bearing)
            table.append((feet, -speed * math.sin(a), -speed * math.cos(a)))
    return table


def wind_at(table, alt_ft):
    """The wind at a height, as (mph east, mph north): between two levels of
    `table` it is taken in proportion; below the lowest or above the highest
    it is that level's."""
    if alt_ft <= table[0][0]:
        return table[0][1], table[0][2]
    for i in range(1, len(table)):
        if alt_ft <= table[i][0]:
            below, above = table[i - 1], table[i]
            part = (alt_ft - below[0]) / (above[0] - below[0])
            return (
                below[1] + (above[1] - below[1]) * part,
                below[2] + (above[2] - below[2]) * part,
            )
    return table[-1][1], table[-1][2]


def air_speed(speed_mph, track, alt_ft, table):
    """About how fast an aircraft is moving through the air, in mph, from its
    speed over the ground, the way it is going (degrees) and its altitude.
    None if any of these or the wind is not known. An estimate: the wind is a
    forecast for one spot, so 10 to 20 mph out is normal."""
    if not table or speed_mph is None or track is None or alt_ft is None:
        return None
    wind_e, wind_n = wind_at(table, alt_ft)
    a = math.radians(track)
    east = speed_mph * math.sin(a) - wind_e
    north = speed_mph * math.cos(a) - wind_n
    return int(math.sqrt(east * east + north * north) + 0.5)


def wind_place(lat, lon):
    """The name the winds near a place are kept under: to one decimal place,
    about 10 km, which is as fine as the wind varies."""
    return "{:.1f},{:.1f}".format(lat, lon)


def winds_check(lat, lon):
    """Fetch the winds near a place, unless that was done in the last half
    hour. Only called while AIRSPEED is on."""
    key = wind_place(lat, lon)
    now = time.monotonic()
    have = winds.get(key)
    if have and now < have[0]:
        return
    if len(winds) > 3:  # home and an airport or two: no need for a long list
        winds.clear()
        have = None
    if have:
        have[0] = now + WIND_RETRY
    else:
        have = winds[key] = [now + WIND_RETRY, None, None]
    try:
        names = "wind_speed_10m,wind_direction_10m"
        for hpa, _ in WIND_LEVELS:
            names += ",wind_speed_{0}hPa,wind_direction_{0}hPa".format(hpa)
        found = _fetch(
            "{}?latitude={:.1f}&longitude={:.1f}&current={}&wind_speed_unit=mph".format(
                WINDS_URL, lat, lon, names
            )
        )
        have[2] = wind_table(found)
        have[0], have[1] = now + WIND_CHECK, now
    except Exception as err:  # pylint: disable=broad-except
        print("winds lookup failed:", repr(err))


def add_airspeed(planes, lat, lon):
    """Give each aircraft in `planes` its estimated airspeed ("air_mph"), if
    AIRSPEED is on and there are recent winds for the place."""
    have = winds.get(wind_place(lat, lon))
    if not AIRSPEED or not have or have[1] is None:
        return
    if time.monotonic() - have[1] > WIND_STALE:
        return
    for p in planes:
        air = air_speed(p["speed_mph"], p["track"], p["alt_ft"], have[2])
        if air is not None:
            p["air_mph"] = air


# ---- trips: following flights by number (the sums and states are in trips.py)
# Finding a flight wherever it is takes two services. One (adsb.lol) can be
# asked for an aircraft by its callsign anywhere in the world, but only 500
# times a day, so it is used to find each aircraft and to find it again when
# it is lost. Once the aircraft's own radio address is known, OpenSky is asked
# for it in a small box around where it should be by now, which costs one
# credit like the usual poll, and that is how it is followed.
LIVE_URL = "https://api.adsb.lol/v2/callsign/"
OVER_URL = "https://nominatim.openstreetmap.org/reverse"
LOOK_GAP = 180  # seconds between questions to the 500-a-day service, unless it says otherwise
TRIPS_KEPT = 36 * 3600  # trips are forgotten this long after they were entered
TRIPS_DONE = 2 * 3600  # or this long after the last flight has landed
TRIP_TURN = 12  # seconds each traveller is on the panel when there are several
# The travellers being followed: [{"name": ..., "legs": [leg, ...]}], each leg
# as trips.new_leg() makes it.
trip_list = []
# look: when the 500-a-day service may next be asked; gap: the wait between
#   questions, from its own count of what is left
# turn: which leg's turn it is to be looked for; took_off: a flight has just
#   been seen in the air for the first time (the view may switch to it)
# back: the view to go back to when the trips are over, if the trip view was
#   switched to by itself; shown, since: the traveller on the panel
trip = {"look": 0, "gap": LOOK_GAP, "turn": 0, "took_off": False, "back": None,
        "shown": 0, "since": 0, "set": None}  # fmt: skip


def trips_load(text):
    """Start following what was typed (already checked by trips.parse)."""
    global trip_list
    found, _ = trips.parse(text)
    trip_list = [
        {"name": t["name"], "legs": [trips.new_leg(f) for f in t["flights"]]} for t in found
    ]
    trip.update(look=0, turn=0, took_off=False, shown=0, since=uptime(), set=uptime())


def stop_of(stop):
    """An airport from route_stops() as a trip leg keeps it: (code, place,
    latitude, longitude), or None if where it is was not given."""
    if len(stop) < 5 or stop[3] is None or stop[4] is None:
        return None
    return (stop[0] or stop[1], stop[2], stop[3], stop[4])


def leg_route(leg):
    """Find out where a leg goes, once. Each callsign the flight might fly
    under is looked up in the route list; those in it are kept as the ones to
    look for, the first of them giving the two ends. An airline that
    trips.OPERATORS does not know is asked of adsbdb. May raise an error if
    a service cannot be reached; it is then tried again later."""
    if not leg["calls"]:
        found = _get_json("{}/callsign/{}".format(ADSBDB_URL, leg["flight"]))
        route = found.get("flightroute") if isinstance(found, dict) else None
        if route and route.get("callsign_icao"):
            leg["calls"] = [route["callsign_icao"]]
    known = []
    for call in leg["calls"]:
        stops = route_stops(call)
        if len(stops) >= 2:
            known.append(call)
            if leg["start"] is None:
                leg["start"], leg["end"] = stop_of(stops[0]), stop_of(stops[-1])
    if known:
        leg["calls"] = known
    leg["routed"] = True


def leg_ends(leg):
    """With the aircraft in sight: for a flight number that calls at more
    than two airports, pick the pair it is between now."""
    stops = route_stops(leg["call"]) if leg["call"] else []
    if len(stops) < 3 or leg["pos"] is None:
        return
    best = None
    for i in range(len(stops) - 1):
        a, b = stop_of(stops[i]), stop_of(stops[i + 1])
        if a and b:
            fit = trips.along(a[2:4], b[2:4], leg["pos"])
            if fit and (best is None or fit[2] < best[0]):
                best = (fit[2], a, b)
    if best:
        leg["start"], leg["end"] = best[1], best[2]


def live_look(call):
    """Ask the 500-a-day service for the aircraft flying as `call`. Returns
    its record (a dict) or None if nothing is flying under that callsign.
    Also sets how long to wait before the next question, from the service's
    own count of how many it will still answer today."""
    feed()
    resp = requests.get(LIVE_URL + call, headers={"User-Agent": GEOCODE_AGENT}, timeout=15)
    try:
        left, until = resp.headers.get("x-ratelimit-remaining"), resp.headers.get("x-ratelimit-reset")
        try:  # spread what is left over the time until the count starts again
            trip["gap"] = max(60, min(1800, int(until) // max(int(left) - 20, 1)))
        except (TypeError, ValueError):
            trip["gap"] = LOOK_GAP
        if resp.status_code != 200:
            raise RuntimeError("live lookup HTTP {}".format(resp.status_code))
        answer = resp.json()
    finally:
        resp.close()
    if isinstance(answer.get("now"), (int, float)):
        clock_set(int(answer["now"] // 1000))
    for found in answer.get("ac") or ():
        if found.get("lat") is not None and found.get("lon") is not None:
            return found
    return None


def leg_seen_live(leg, found, now):
    """Take in a record from the 500-a-day service."""
    ground = found.get("alt_baro") == "ground"
    alt = None if ground else found.get("alt_baro")
    speed = found.get("gs")
    trips.sighting(
        leg, now, (found["lat"], found["lon"]),
        alt if isinstance(alt, (int, float)) else None,
        None if speed is None else int(speed * 1.15078),  # it gives knots
        found.get("track"), ground,
    )  # fmt: skip
    leg["hex"] = found.get("hex") or leg["hex"]


def leg_seen_opensky(leg, now):
    """Look for a flying leg's aircraft with OpenSky, in a box of 3 by 4
    degrees around where it should be by now: a box that small costs one
    credit (without a box it would be four). Returns True if it was there."""
    at = trips.where(leg, now)
    url = "{}?icao24={}&lamin={:.2f}&lomin={:.2f}&lamax={:.2f}&lomax={:.2f}".format(
        STATES_URL, leg["hex"], at[0] - 1.5, at[1] - 2, at[0] + 1.5, at[1] + 2
    )
    for s in states_from(url):
        if s[5] is None or s[6] is None:
            continue
        alt_m = s[7] if s[7] is not None else s[13]
        trips.sighting(
            leg, now, (s[6], s[5]),
            None if alt_m is None else int(alt_m * 3.28084),
            None if s[9] is None else int(s[9] * 2.23694),
            s[10], bool(s[8]),
        )  # fmt: skip
        return True
    trips.missed(leg, now)
    return False


def leg_over(leg):
    """Find the name of what a flying leg is over, when it has moved on at
    least 40 miles since that was last looked up: a state or region if there
    is land below, else a sea from trips.SEAS."""
    pos = leg["pos"]
    if pos is None or (leg["over_at"] and trips.miles(leg["over_at"], pos) < 40):
        return
    leg["over_at"] = pos
    found = _fetch(
        "{}?lat={:.2f}&lon={:.2f}&zoom=5&format=jsonv2&accept-language=en".format(
            OVER_URL, pos[0], pos[1]
        )
    )
    name = found.get("name") if isinstance(found, dict) else None
    leg["over"] = name or trips.sea(pos)


def trips_watched():
    """The legs worth looking for: each traveller's current leg, and the one
    after it (if a display that was switched off missed a landing, the next
    flight turning up shows that the one before is over)."""
    out = []
    for t in trip_list:
        legs = t["legs"]
        i = legs.index(trips.current(legs))
        out.append((t, legs[i]))
        if i + 1 < len(legs) and legs[i]["state"] == trips.WAITING:
            out.append((t, legs[i + 1]))
    return out


def trips_look(now, with_opensky):
    """One round of looking for the followed flights. At most one question to
    each service: OpenSky (only `with_opensky`, in the trip view, where this
    takes the place of the usual poll) for a leg that is flying, and the
    500-a-day service, when its wait is over, for one that has to be found.
    A service that does not answer is tried again next time; only OpenSky
    saying "too many requests" is passed on, to be handled as for any poll."""
    watched = trips_watched()
    if not watched:
        return
    for _, leg in watched:  # routes first: cheap, and needed to make sense of the rest
        if not leg.get("routed"):
            try:
                leg_route(leg)
            except Exception as err:  # pylint: disable=broad-except
                print("trip route lookup failed:", repr(err))
            break  # one leg a round: each can take a few seconds
    flying = [leg for _, leg in watched if leg["state"] == trips.FLYING and leg["hex"]]
    if with_opensky and flying:
        leg = flying[trip["turn"] % len(flying)]
        try:
            if leg_seen_opensky(leg, now):
                leg_ends(leg)
                leg_over(leg)
        except RateLimited:
            raise
        except Exception as err:  # pylint: disable=broad-except
            print("trip position lookup failed:", repr(err))
    # A leg to find: waiting, lost, or flying but not answering to OpenSky.
    wanted = [
        (t, leg) for t, leg in watched
        if leg["calls"] and leg["state"] != trips.LANDED
        and (leg["state"] != trips.FLYING or not leg["hex"] or leg["misses"] >= 2 or not with_opensky)
    ]  # fmt: skip
    if wanted and time.monotonic() >= trip["look"]:
        trip["look"] = time.monotonic() + trip["gap"]
        t, leg = wanted[trip["turn"] % len(wanted)]
        call = leg["call"] or leg["calls"][leg.get("try", 0) % len(leg["calls"])]
        try:
            found = live_look(call)
            trip["look"] = time.monotonic() + trip["gap"]
            was = leg["state"]
            if found:
                leg["call"] = call
                leg_seen_live(leg, found, now)
                if leg["state"] == trips.FLYING:
                    if was != trips.FLYING:
                        print("trip:", leg["flight"], "is in the air as", call)
                        trip["took_off"] = was == trips.WAITING
                        # a later leg in the air means the ones before are over
                        for earlier in t["legs"][: t["legs"].index(leg)]:
                            if earlier["state"] != trips.LANDED:
                                earlier["state"], earlier["sure"] = trips.LANDED, False
                    leg_ends(leg)
                    leg_over(leg)
            else:
                leg["try"] = leg.get("try", 0) + 1  # another callsign next time
                if leg["state"] == trips.FLYING and not with_opensky:
                    trips.missed(leg, now)
        except Exception as err:  # pylint: disable=broad-except
            print("trip live lookup failed:", repr(err))
    trip["turn"] += 1
    for _, leg in watched:
        if trips.settle(leg, now):
            print("trip:", leg["flight"], "is taken to have landed")


def trips_over(now):
    """True when there is nothing left to follow: every traveller's last
    flight landed a while ago, or the trips were entered long ago."""
    if not trip_list:
        return False
    if trip["set"] is not None and now - trip["set"] > TRIPS_KEPT:
        return True
    for t in trip_list:
        last = t["legs"][-1]
        if last["state"] != trips.LANDED:
            return False
        if last["landed"] is None or now - last["landed"] < TRIPS_DONE:
            return False
    return True


def trip_text(t, now):
    """One traveller's state in a sentence, for the page and the console."""
    leg = trips.current(t["legs"])
    going = trips.progress(leg, now)
    ends = "{} to {}".format(leg["start"][1] or leg["start"][0], leg["end"][1] or leg["end"][0]) if leg["start"] and leg["end"] else ""
    who = (t["name"] + ": " if t["name"] else "") + leg["flight"] + (", " + ends if ends else "")
    if leg["state"] == trips.FLYING:
        text = "in the air" + (" over " + leg["over"] if leg["over"] else "")
        if going:
            left = trips.minutes_left(going[1], leg["mph"])
            at = clock_text(later=int(left * 60)).replace(COLON, ":")
            text += ", {} miles to go, landing {}".format(
                int(going[1] + 0.5),
                ("about " + at) if at else ("in about " + trips.hours(left).lower()),
            )
    elif leg["state"] == trips.LOST:
        text = "out of range of the receivers; last seen {}".format(ago(now - leg["seen"]))
    elif leg["state"] == trips.LANDED:
        at = clock_text(later=leg["landed"] - now).replace(COLON, ":") if leg["landed"] else ""
        text = "landed" + ("" if leg["sure"] else " (worked out, not seen)") + (" at " + at if at else "")
    elif not leg["calls"] and leg.get("routed"):
        text = "not found in any list of flights; check the number"
    else:
        text = "not in the air yet"
        if leg["call"] or leg["calls"]:
            text += " (looking for {})".format(leg["call"] or ", ".join(leg["calls"][:3]))
    return who + ": " + text


def trips_state():
    """The followed flights for the page: a sentence for each traveller, and
    for the map each aircraft that is in the air."""
    now = uptime()
    return [
        {"text": trip_text(t, now), "state": trips.current(t["legs"])["state"]} for t in trip_list
    ]


def draw_trip():
    """Draw the trip view: one traveller, the others in turn."""
    global view_pages, view_up
    view_pages = []
    if not trip_list:
        show_lines(
            (
                ("TRIP VIEW", HEAD_COLOUR),
                ("NO FLIGHTS YET", TEXT_COLOUR),
                ("ADD THEM AT", TEXT_COLOUR),
                (LOCAL_NAME.upper(), FIGURE_COLOUR),
                (".LOCAL", FIGURE_COLOUR),
            )
        )
        view_up = True
        return
    now = uptime()
    t = trip_list[trip["shown"] % len(trip_list)]
    trip_view.update(
        trips.card(t["name"], t["legs"], now, lambda later: clock_text(later=later), plain_caps, ARROW)
    )
    show_group(trip_view.group)
    view_up = True


def trip_step():
    """Called every few seconds while the trip view is up: the fourth row
    takes its turn, the aircraft is moved along, and with several travellers
    the next one comes up after TRIP_TURN seconds."""
    if trip_view.group.hidden or not trip_list:
        return
    now = uptime()
    if len(trip_list) > 1 and now - trip["since"] >= TRIP_TURN:
        trip["shown"] = (trip["shown"] + 1) % len(trip_list)
        trip["since"] = now
    draw_trip()
    trip_view.tick()


def trips_end():
    """Stop following: the trips are over, or were taken off the page."""
    global trip_list, TRIPS_TEXT, view, view_since
    trip_list, TRIPS_TEXT = [], ""
    if view == TRIP_VIEW:
        view = trip["back"] if trip["back"] is not None else FLAG_VIEW
        view_since = time.monotonic()
    trip["back"] = None
    print("trips: nothing left to follow")
    save_choices()


if TRIPS_TEXT:
    trips_load(TRIPS_TEXT)


# ---- updates
UPDATE_EVERY = 6 * 3600  # seconds between looks for a new version
UPDATE_RETRY = 3600  # seconds before another look when one failed
# latest: the newest release list fetched (and checked), or None
# checked: when that was, as a time.monotonic() value
# due: when to look next (the first look is two minutes after starting)
# note: what went wrong last, in words for the page
# wanted: True when "Install" on the page has asked for the install
update = {"latest": None, "checked": None, "due": 120, "note": "", "wanted": False}
on_trial = updater.on_trial()  # this run is a new version's trial (see updater.py)


def update_blocked():
    """Why this display cannot install an update, in words for the page, or
    "" if it can."""
    if not UPDATE_KEY:
        return "This display has no update key, so it cannot update itself."
    if storage.getmount("/").readonly:
        return "The display is in computer mode (see boot.py), so it cannot update itself."
    if not updater.starter():
        return "The display was started without its starter (code.txt), so it cannot update itself."
    return ""


def update_check(force=False):
    """Look for a new version, every six hours (or now, with `force`). Only a
    release list that is complete and signed with this display's key is
    kept; anything else is as good as no answer."""
    now = time.monotonic()
    if not UPDATE_KEY or (not force and now < update["due"]):
        return
    update["due"] = now + UPDATE_RETRY
    try:
        found = _fetch(UPDATE_URL + "/version.json")
        if not updater.sound(found):
            raise ValueError("release list not understood")
        if not updater.signed(found, UPDATE_KEY):
            raise ValueError("release list not signed with this display's key")
        update["latest"], update["checked"] = found, now
        update["due"], update["note"] = now + UPDATE_EVERY, ""
        print("update check: version", found["version"], "is the newest; this is", SOFTWARE)
    except Exception as err:  # pylint: disable=broad-except
        print("update check failed:", repr(err))
        update["note"] = "The display could not check for updates just now."


def update_new():
    """The release to install, or None: newer than what is running, and one
    this display's starter can take."""
    found = update["latest"]
    if found and found["version"] > SOFTWARE and found.get("needs", 1) <= updater.starter():
        return found
    return None


def update_install():
    """Fetch the new version and put it in place, then restart the chip.
    Returns only if that could not be done, in which case nothing has
    changed. Called from track_flights(), never straight from the page."""
    found = update_new()
    if not found or update_blocked():
        return
    print("update: fetching version", found["version"])
    show("UPDATING", "DO NOT UNPLUG", "")
    try:
        paths = updater.download(
            requests,
            UPDATE_URL,
            found,
            feed,
            lambda i, n: show("UPDATING", "DO NOT UNPLUG", "FILE {} OF {}".format(i, n)),
        )
        show("UPDATING", "DO NOT UNPLUG", "ALMOST DONE")
        feed()
        updater.swap(found, paths)
    except Exception as err:  # pylint: disable=broad-except
        print("update failed:", repr(err))
        update["note"] = "The update could not be fetched. Nothing was changed; try again later."
        return
    print("update: version", found["version"], "is in place; restarting")
    time.sleep(1)
    microcontroller.reset()


def ago(seconds):
    """A length of time in words: "just now", "5 minutes ago", "3 hours ago"."""
    if seconds < 90:
        return "just now"
    if seconds < 5400:
        return "{} minutes ago".format(int(seconds / 60 + 0.5))
    return "{} hours ago".format(int(seconds / 3600 + 0.5))


def software_state():
    """What the page's "Software" card says: the version, a sentence, the
    release's notes, and what its button does ("check", "install", "again"
    to try a version that failed once more, or "" for no button)."""
    found, failed = update_new(), updater.gave_up()
    out = {"v": SOFTWARE, "notes": "", "act": "check", "label": "Check for updates",
           "busy": update["wanted"]}  # fmt: skip
    blocked = update_blocked()
    if update["wanted"] and found:
        text = "Installing version {}.".format(found["version"])
        out["act"] = ""
    elif found and failed == found["version"]:
        text = "Version {} did not start properly, so the display went back to version {}.".format(
            failed, SOFTWARE
        )
        out["act"], out["label"] = "again", "Try version {} again".format(failed)
    elif found:
        text = "This is version {}. Version {} is available.".format(SOFTWARE, found["version"])
        out["notes"] = found.get("notes", "")
        out["act"], out["label"] = "install", "Install version {}".format(found["version"])
    elif update["checked"] is None:
        text = "This is version {}.".format(SOFTWARE)
    else:
        text = "This is version {}, the newest. Checked {}.".format(
            SOFTWARE, ago(time.monotonic() - update["checked"])
        )
    if blocked:
        text += " " + blocked
        out["act"] = "" if not UPDATE_KEY else "check"
        out["label"] = "Check for updates"
    elif update["note"]:
        text += " " + update["note"]
    out["text"] = text
    return out


def fetch_states(lat, lon, radius_km):
    """Return the OpenSky state vectors in the square `radius_km` each way
    from a point. A box this small costs one credit however it is placed."""
    dlat = radius_km / 111.0
    dlon = radius_km / (111.0 * math.cos(math.radians(lat)))
    return states_from(
        "{}?lamin={:.4f}&lomin={:.4f}&lamax={:.4f}&lomax={:.4f}".format(
            STATES_URL,
            lat - dlat,
            lon - dlon,
            lat + dlat,
            lon + dlon,
        )
    )


def states_from(url):
    """The state vectors OpenSky gives for `url`, a question about a box."""
    for attempt in range(2):
        headers = {}
        tok = get_token(force=(attempt == 1))
        if tok:
            headers["Authorization"] = "Bearer " + tok
        feed()
        resp = requests.get(url, headers=headers, timeout=NET_TIMEOUT)
        try:
            if resp.status_code == 401 and attempt == 0:
                continue  # token expired early: fetch a new one and retry
            if resp.status_code == 429:
                wait = resp.headers.get("x-rate-limit-retry-after-seconds", "300")
                raise RateLimited(wait)
            if resp.status_code != 200:
                raise RuntimeError("states HTTP {}".format(resp.status_code))
            answer = resp.json()
            clock_set(answer.get("time"))  # when these positions are from
            return answer.get("states") or []
        finally:
            resp.close()
    return []


def offset_km(lat, lon, lat0=None, lon0=None):
    """How far east and north of a point a position is, in km. The point is
    home unless another is given."""
    if lat0 is None:
        lat0, lon0 = HOME_LAT, HOME_LON
    dx = (lon - lon0) * 111.0 * math.cos(math.radians(lat0))
    dy = (lat - lat0) * 111.0
    return dx, dy


# ---- the filters
# OpenSky has a field for the kind of aircraft, but leaves it empty for nearly
# all of them. So the kinds are asked of the service that finds followed
# flights (LIVE_URL), which answers for a whole area at once. It allows 500
# questions a day, and is only asked while some kinds are left out, when there
# is an aircraft whose kind is not known yet, and not more often than
# KIND_GAP. Until then the callsign decides (see around.kind()), which is
# right for nearly everything but helicopters.
AREA_URL = "https://api.adsb.lol/v2/point"
KIND_GAP = 300
KIND_RETRY = 1800  # seconds to leave the service alone after it did not answer
kinds = {}  # icao24 -> what the aircraft says it is ("A3"), or "" if it does not
kinds_due = 0  # when the service may next be asked


def kinds_check(planes):
    """Find out what the aircraft in `planes` are, if any is not known yet."""
    global kinds_due
    now = uptime()
    if now < kinds_due or all(p["icao24"] in kinds for p in planes):
        return
    kinds_due = now + KIND_RETRY
    try:
        # In nautical miles, and a little wider than the circle, so that the
        # next aircraft to arrive are known too.
        found = _fetch("{}/{:.2f}/{:.2f}/{}".format(
            AREA_URL, HOME_LAT, HOME_LON, min(60, int(RADIUS_KM / 1.852) + 8)))  # fmt: skip
        if len(kinds) > 400:
            kinds.clear()
        for p in (found or {}).get("ac") or ():
            if isinstance(p.get("hex"), str):
                kinds[p["hex"]] = p.get("category") or ""
        for p in planes:  # the rest: do not ask again for these
            kinds.setdefault(p["icao24"], "")
        kinds_due = now + KIND_GAP
    except Exception as err:  # pylint: disable=broad-except
        print("aircraft kinds lookup failed:", repr(err))


def filtered(planes):
    """The aircraft the filters let through, in the same order."""
    if KINDS != around.ALL_KINDS:
        kinds_check(planes)
    return [
        p for p in planes
        if around.wanted(p, kinds.get(p["icao24"]), LOWEST, HIGHEST, KINDS)
    ]  # fmt: skip


def aircraft_in_range():
    """Every airborne aircraft within RADIUS_KM that the filters let through,
    as a dict each, nearest first."""
    planes = []
    for s in fetch_states(HOME_LAT, HOME_LON, RADIUS_KM):
        # 5 longitude, 6 latitude, 8 on_ground
        if s[5] is None or s[6] is None or s[8]:
            continue
        east, north = offset_km(s[6], s[5])
        d = math.sqrt(east * east + north * north)
        if d > RADIUS_KM:
            continue
        alt_m = s[7] if s[7] is not None else s[13]
        planes.append(
            {
                "icao24": s[0],
                "callsign": (s[1] or "").strip(),
                "alt_ft": None if alt_m is None else int(alt_m * 3.28084),
                "speed_mph": None if s[9] is None else int(s[9] * 2.23694),
                "track": s[10],  # degrees clockwise from north
                "vrate_fps": int((s[11] or 0) * 3.28084),
                "east_km": east,  # where it is from home, for the radar view
                "north_km": north,
                "lat": s[6],  # where it is on the map, for the page
                "lon": s[5],
                "dist_mi": d * 0.621371,
                # compass bearing from home to the aircraft: which way to look
                "bearing": math.degrees(math.atan2(east, north)) % 360,
            }
        )
    planes.sort(key=lambda p: p["dist_mi"])
    planes = filtered(planes)
    add_airspeed(planes, HOME_LAT, HOME_LON)
    if AGL:
        add_agl(planes)
    return planes


# ---- the ground
# Aircraft report their height above sea level. With AGL on, the height of
# the ground under each is taken off, so that the panel says how far above
# the ground it is. The ground's height comes from the service that gives
# an airport's (ELEVATION_URL), for squares of about 2 km (GROUND_CELL of a
# degree) and is kept, so that after a while there is little left to ask.
# One request covers every aircraft of a poll. It is an estimate: within a
# square the ground can be a few hundred feet higher or lower in hills, and
# the height an aircraft reports is itself only good to a couple of hundred.
GROUND_CELL = 50  # squares to a degree
ground = {}  # (latitude, longitude) in squares -> the ground's height in feet
ground_off_until = 0  # a time.monotonic() value while the service is left alone


def ground_square(lat, lon):
    return (math.floor(lat * GROUND_CELL + 0.5), math.floor(lon * GROUND_CELL + 0.5))


def add_agl(planes):
    """Give each aircraft its height above the ground as "agl_ft", where its
    height and the ground under it are known."""
    global ground_off_until
    need = []
    for p in planes:
        if p["alt_ft"] is not None and p.get("lat") is not None and p.get("lon") is not None:
            square = ground_square(p["lat"], p["lon"])
            if square not in ground and square not in need and len(need) < 40:
                need.append(square)
    if need and time.monotonic() >= ground_off_until:
        if len(ground) + len(need) > 300:
            ground.clear()
        try:
            found = _fetch(
                "{}?latitude={}&longitude={}".format(
                    ELEVATION_URL,
                    ",".join("{:.2f}".format(s[0] / GROUND_CELL) for s in need),
                    ",".join("{:.2f}".format(s[1] / GROUND_CELL) for s in need),
                )
            )
            for square, metres in zip(need, found["elevation"]):
                ground[square] = int(metres * 3.28084 + 0.5)
        except Exception as err:  # pylint: disable=broad-except
            ground_off_until = time.monotonic() + 600
            print("ground height not found:", repr(err))
    for p in planes:
        if p["alt_ft"] is not None and p.get("lat") is not None and p.get("lon") is not None:
            under = ground.get(ground_square(p["lat"], p["lon"]))
            if under is not None:
                p["agl_ft"] = max(0, p["alt_ft"] - under)


info_cache = {}


def _get_json(url):
    feed()
    resp = requests.get(url, timeout=NET_TIMEOUT)
    try:
        if resp.status_code != 200:
            return None
        return resp.json().get("response")
    finally:
        resp.close()


# ends: adsbdb's two airports for the flight number, for journey(); age: see describe()
NO_INFO = {"route": "", "airline": "", "icao": "", "owner": "", "aircraft": "", "ends": None, "age": ""}


def end_of(place):
    """One of adsbdb's airports as route_stops() gives them, or None if it
    does not say where the airport is."""
    if not isinstance(place, dict):
        return None
    try:
        lat, lon = float(place["latitude"]), float(place["longitude"])
    except (KeyError, TypeError, ValueError):  # missing, or not a number
        return None
    code, long_code = place.get("iata_code") or "", place.get("icao_code") or ""
    if not code and not long_code:
        return None
    return (code, long_code, (place.get("municipality") or "")[:24], lat, lon)


def lookup(icao24, callsign):
    """Airline and aircraft from adsbdb, with the two airports it lists for
    the flight number. Cached per aircraft + callsign."""
    key = icao24 + callsign
    if key in info_cache:
        return info_cache[key]
    if len(info_cache) > 30:
        info_cache.clear()

    info = dict(NO_INFO)
    data = None
    if callsign:
        data = _get_json(
            "{}/aircraft/{}?callsign={}".format(ADSBDB_URL, icao24, callsign)
        )
        if not isinstance(data, dict):
            data = _get_json("{}/callsign/{}".format(ADSBDB_URL, callsign))
    else:
        data = _get_json("{}/aircraft/{}".format(ADSBDB_URL, icao24))

    if isinstance(data, dict):
        aircraft = data.get("aircraft")
        if isinstance(aircraft, dict):
            code = aircraft.get("icao_type") or ""
            info["type"] = code  # the type's short code: tells a helicopter
            full = "{} {}".format(aircraft.get("manufacturer") or "", code)
            full = full.strip().upper()
            info["aircraft"] = full if len(full) <= 16 else code
            info["owner"] = (aircraft.get("registered_owner") or "").upper()
        route = data.get("flightroute")
        if isinstance(route, dict):
            # Not shown as they are: adsbdb goes by the flight number alone,
            # and is often about another flight with that number, or about
            # the way back. journey() decides.
            ends = (end_of(route.get("origin")), end_of(route.get("destination")))
            if None not in ends:
                info["ends"] = ends
            airline = route.get("airline")
            if isinstance(airline, dict):
                info["airline"] = (airline.get("name") or "").upper()
                info["icao"] = (airline.get("icao") or "").upper()
    info_cache[key] = info
    return info


# ---- how old the aircraft is
# The year it was built, from adsb.fi, a network of volunteers' receivers
# whose answer for an aircraft in the air includes what the registers say
# about it. That is mostly known for aircraft registered in the United
# States. It is asked once for each aircraft described, and only while the
# age is chosen on the page. The site's certificate comes from the same
# authority as the route list's, so it uses that connection.
AGE_URL = "https://opendata.adsb.fi/api/v2/hex/"
age_off_until = 0  # a time.monotonic() value while the lookups are paused


def built_year(icao24):
    """The year an aircraft was built, 0 if adsb.fi does not know, or None
    if it could not be asked just now."""
    global age_off_until
    if route_requests is None or time.monotonic() < age_off_until:
        return None
    feed()
    try:
        resp = route_requests.get(
            AGE_URL + icao24, headers={"User-Agent": GEOCODE_AGENT}, timeout=15
        )
        try:
            if resp.status_code != 200:
                raise RuntimeError("age HTTP {}".format(resp.status_code))
            found = resp.json()
        finally:
            resp.close()
        for craft in found.get("ac") or ():
            # It also says what kind of aircraft it is: kept, for the filters
            # and for the helicopter's picture.
            if craft.get("category") and not kinds.get(icao24):
                kinds[icao24] = craft["category"]
            try:
                year = int(craft.get("year") or 0)
            except (TypeError, ValueError):
                year = 0
            return year if 1903 <= year <= 2100 else 0
        return 0
    except Exception as err:  # pylint: disable=broad-except
        # A lookup that fails takes several seconds: leave it for a while.
        age_off_until = time.monotonic() + 600
        print("age lookup failed:", repr(err))
        return None


def age_text(year):
    """An aircraft's age for the panel, from the year it was built."""
    if not year:
        return ""
    local = local_time()
    age = -1 if local is None else around.date(local)[0] - year
    if age < 0:  # the date is not known yet
        return "BUILT {}".format(year)
    if age == 0:
        return "NEW THIS YEAR"
    return "1 YEAR OLD" if age == 1 else "{} YEARS OLD".format(age)


def minutes_to_land(d_km, speed_mph, above_ft):
    """About how many minutes until an arriving aircraft lands: `d_km` from
    the airport, `above_ft` above it. An estimate, good to a minute or two."""
    # The way in is rarely straight. And an airliner comes down about 300 ft
    # for each nautical mile (1.85 km) it flies, so one that is still high has
    # more flying left than its distance in a straight line suggests.
    path_km = max(d_km * 1.15, above_ft / 300 * 1.85)
    # It slows down on the way in: take halfway between its speed now and a
    # typical landing speed of 250 km/h (135 knots).
    kmh = (speed_mph or 190) * 1.609
    kmh = (kmh + min(kmh, 250)) / 2
    return path_km / max(kmh, 60) * 60


def minutes_since_takeoff(d_km, speed_mph, above_ft):
    """About how many minutes ago a departing aircraft left the ground:
    `d_km` from the airport, `above_ft` above it. An estimate too."""
    # It has been gaining speed since it lifted off at about 280 km/h (150
    # knots): take halfway between that and its speed now.
    kmh = (speed_mph or 220) * 1.609
    kmh = (kmh + min(kmh, 280)) / 2
    # One that has turned back over the airport is near it but high, so its
    # height counts as well: an airliner climbs about 2,500 ft a minute.
    return max(d_km * 1.1 / max(kmh, 60) * 60, above_ft / 2500)


route_cache = {}  # callsign -> its stops, so that each is only fetched once
ROUTES_PAUSE = 600  # after a lookup fails, seconds before the route list is tried again
routes_off_until = None  # a time.monotonic() value while lookups are paused


def route_stops(callsign):
    """The airports a flight number calls at, in order, each as its two
    codes, the place it serves and where it is (latitude and longitude, None
    if the list does not say): [("RDU", "KRDU", "Raleigh/Durham", 35.88,
    -78.79), ("LAX", "KLAX", "Los Angeles", 33.94, -118.41)]. [] if the
    flight is not listed. This comes from the "VRS standing data", a list kept up to date
    by volunteers. It is used for the airport view because it is right far
    more often than adsbdb's routes: of 16 flights watched landing at one
    airport, it named that airport for 10 and adsbdb for 1 of the 6 tried."""
    global routes_off_until
    if callsign in route_cache:
        return route_cache[callsign]
    if route_requests is None:
        return []
    if routes_off_until is not None:
        # A lookup that fails takes several seconds, so after one the list is
        # left alone for a while instead of being tried again at every poll.
        if time.monotonic() < routes_off_until:
            return []
        routes_off_until = None
    if len(route_cache) > 40:
        route_cache.clear()
    stops = []
    plain = all(ch.isalpha() or ch.isdigit() for ch in callsign)  # safe in a web address
    if len(callsign) >= 3 and plain:
        feed()
        try:
            resp = route_requests.get(
                "{}/{}/{}.json".format(ROUTES_URL, callsign[:2], callsign),
                headers={"User-Agent": GEOCODE_AGENT},
                timeout=15,
            )
            try:
                if resp.status_code == 200:
                    for place in resp.json().get("_airports") or ():
                        try:
                            lat, lon = float(place["lat"]), float(place["lon"])
                        except (KeyError, TypeError, ValueError):  # missing, or not a number
                            lat = lon = None
                        stops.append(
                            (
                                place.get("iata") or "",
                                place.get("icao") or "",
                                (place.get("location") or "")[:24],
                                lat,
                                lon,
                            )
                        )
                elif resp.status_code != 404:  # 404: the flight is not in the list
                    raise RuntimeError("routes HTTP {}".format(resp.status_code))
            finally:
                resp.close()
        except Exception:
            routes_off_until = time.monotonic() + ROUTES_PAUSE
            raise
    route_cache[callsign] = stops
    return stops


def other_stop(stops, code, arriving):
    """For a flight using the airport `code`: the stop it is coming from (if
    arriving) or going to next (if not), as route_stops() gives it. None when
    its list of stops does not include this airport: the list is then about
    another day's flight with the same number, and a guess would be worse
    than a blank."""
    if arriving:
        for i in range(len(stops) - 1, 0, -1):  # its last call here, if it comes twice
            if code in stops[i][:2]:
                return stops[i - 1]
    else:
        for i in range(len(stops) - 1):
            if code in stops[i][:2]:
                return stops[i + 1]
    return None


def other_end(stops, code, arriving):
    """The same as a code, three letters where there is one, or ""."""
    found = other_stop(stops, code, arriving)
    return (found[0] or found[1]) if found else ""


def airport_traffic():
    """Aircraft landing at or taking off from AIRPORT, in order of time: the
    one nearest in time to its landing or its take-off first.
    Which is which comes from each aircraft's own position and motion, not
    from the route database, which is often wrong: low and flying towards the
    airport without climbing is an arrival, climbing away from it a departure.
    Anything else (passing by, or too high) is left out."""
    global airport_passing
    lat0, lon0 = AIRPORT["lat"], AIRPORT["lon"]
    timed = []  # (minutes from its landing or take-off, the aircraft)
    passing = []  # in the air near the airport but not using it: only on the page's map
    for s in fetch_states(lat0, lon0, AIRPORT_KM):
        # 5 longitude, 6 latitude, 8 on_ground, 10 track
        if s[5] is None or s[6] is None or s[8]:
            continue
        east, north = offset_km(s[6], s[5], lat0, lon0)
        d = math.sqrt(east * east + north * north)
        if d > AIRPORT_KM:
            continue
        alt_m = s[7] if s[7] is not None else s[13]
        f = {
            "icao24": s[0],
            "callsign": (s[1] or "").strip(),
            "lat": s[6],
            "lon": s[5],
            "alt_ft": None if alt_m is None else int(alt_m * 3.28084),
            "speed_mph": None if s[9] is None else int(s[9] * 2.23694),
            "track": s[10],
            "vrate_fps": int((s[11] or 0) * 3.28084),
            "dist_mi": d * 0.621371,  # from the airport
            "other": "",  # the airport at the other end, filled in below
            "place": "",  # and the town it serves, for the cities view
            "mins": None,  # about how long until it lands, or since it took off
            "at": "",  # the same as a time of day, when the clock is known
        }
        arriving = None  # stays None for one that is passing by, or too high
        if alt_m is not None and s[10] is not None:
            above = alt_m * 3.28084 - (AIRPORT.get("elev") or 0)  # feet above the airport
            climb = (s[11] or 0) * 3.28084  # feet per second
            heading = math.radians(s[10])
            # +1 when flying straight at the airport, -1 straight away from it
            toward = -(east * math.sin(heading) + north * math.cos(heading)) / max(d, 0.5)
            if above < 7000 and toward > 0.3 and climb < 3:
                arriving = True
            elif above < 15000 and toward < -0.3 and climb > 3:
                arriving = False
        if arriving is None:
            passing.append(f)
        else:
            f["arriving"] = arriving
            estimate = minutes_to_land if arriving else minutes_since_takeoff
            t = estimate(d, f["speed_mph"], max(above, 0))
            f["mins"] = int(t + 0.5)
            f["at"] = clock_text(later=t * 60 if arriving else -t * 60)
            timed.append((t, f))
    airport_passing = passing
    timed.sort(key=lambda pair: pair[0])
    flights = [pair[1] for pair in timed]
    # For the ones that will be listed: where from, or where to.
    for f in flights[:4]:
        try:
            stops = route_stops(f["callsign"])
        except Exception as err:  # pylint: disable=broad-except
            print("route lookup failed:", repr(err))
            break  # the service is having trouble: do not wait for it 4 times
        stop = other_stop(stops, AIRPORT["code"], f["arriving"])
        if stop:
            f["other"] = stop[0] or stop[1]
            f["place"] = stop[2] if len(stop) > 2 else ""
    add_airspeed(flights, lat0, lon0)
    add_airspeed(passing, lat0, lon0)
    return flights


def _fetch(url):
    """The JSON at `url`, or None if the service has nothing for it."""
    feed()
    resp = requests.get(url, headers={"User-Agent": GEOCODE_AGENT}, timeout=15)
    try:
        if resp.status_code in (204, 404):
            return None
        if resp.status_code != 200:
            raise RuntimeError("lookup HTTP {}".format(resp.status_code))
        return resp.json()
    finally:
        resp.close()


def find_airport(code):
    """Look an airport up by its three-letter code (or four-letter ICAO code).
    Returns the dict kept as AIRPORT, or None if there is no such airport.
    Raises an error if the lookup services cannot be reached."""
    # First the US aviation weather service, which also knows how high the
    # airport is. It goes by four-letter codes: in the US mainland that is K
    # in front of the three-letter one.
    icao = code if len(code) == 4 else "K" + code
    found = _fetch("{}?ids={}&format=json".format(AIRPORT_URL, icao))
    if found and isinstance(found, list):
        best = found[0]
        if len(code) == 4 or best.get("iataId") == code:
            return {
                "code": (best.get("iataId") or code).upper(),
                "name": (best.get("name") or "").strip()[:40],
                "lat": float(best["lat"]),
                "lon": float(best["lon"]),
                "elev": int((best.get("elev") or 0) * 3.28084),  # it gives metres
            }
    if len(code) == 4:
        return None
    # Elsewhere: the map service the address lookup uses, then a second
    # service for the height of the ground there.
    found = _fetch("{}?format=jsonv2&limit=1&accept-language=en&q={}+airport".format(GEOCODE_URL, code))
    if not found or found[0].get("category") != "aeroway":
        return None
    lat, lon = float(found[0]["lat"]), float(found[0]["lon"])
    elev = 0  # sea level if the height cannot be found: close enough for most
    try:
        heights = _fetch("{}?latitude={:.4f}&longitude={:.4f}".format(ELEVATION_URL, lat, lon))
        elev = int(heights["elevation"][0] * 3.28084)
    except Exception as err:  # pylint: disable=broad-except
        print("airport height not found:", repr(err))
    return {
        "code": code,
        "name": (found[0].get("name") or "")[:40],
        "lat": lat,
        "lon": lon,
        "elev": elev,
    }


# ---- the space station
# The International Space Station is as bright as the brightest stars, but only
# when it is in sunlight while home is in the dark: a few minutes after dusk
# or before dawn, on some days. Nobody has to be asked when that is. Its orbit
# is published as two lines of numbers, and station.py works out from them
# when it passes. The display fetches the two lines twice a day, and works
# through the next two days a little at a time, in the pauses of pause().
#
# From STATION_EARLY seconds before a pass until its end, the panel shows
# where to look, unless the sky is overcast. A tap of UP puts the view back.
ORBIT_URLS = (
    "https://celestrak.org/NORAD/elements/gp.php?CATNR=25544&FORMAT=TLE",
    "https://api.wheretheiss.at/v1/satellites/25544/tles?format=text",
)
ORBIT_CHECK = 12 * 3600  # seconds between fetches: the orbit changes slowly
ORBIT_RETRY = 2 * 3600  # seconds before another try when both services failed
ORBIT_STALE = 5 * 86400  # an orbit older than this is too far out to use
STATION_EARLY = 300
# orbit: as station.parse() gives it; due: when to fetch it again
# search: the search going on; again: when (UTC) to search again if none was found
# next: the next pass, or None; skip: start of a pass that was tapped away
# tick: the second last drawn
iss = {"orbit": None, "due": 0, "search": None, "again": 0, "next": None, "skip": 0, "tick": 0}


def utc_now():
    """Whole seconds since 1970, or None while the time is not known."""
    return None if clock["utc"] is None else clock["utc"] + uptime() - clock["at"]


def station_check():
    """Fetch the station's orbit when that is due, and the weather when it is
    about to pass. Called once for each poll."""
    utc = utc_now()
    if not STATION or utc is None:
        return
    coming = iss["next"]
    if coming and coming["start"] - 900 < utc < coming["end"]:
        weather_check()
        return  # leave everything else until it has passed
    if uptime() < iss["due"]:
        return
    iss["due"] = uptime() + ORBIT_RETRY
    for url in ORBIT_URLS:
        try:
            feed()
            resp = requests.get(url, headers={"User-Agent": GEOCODE_AGENT}, timeout=15)
            try:
                lines = resp.text.split("\n") if resp.status_code == 200 else []
            finally:
                resp.close()
            lines = [line.strip() for line in lines]
            for i in range(len(lines) - 1):
                orbit = station.parse(lines[i], lines[i + 1])
                if orbit:
                    iss["orbit"], iss["search"], iss["again"] = orbit, None, 0
                    iss["next"] = None  # found again, with the newer figures
                    iss["due"] = uptime() + ORBIT_CHECK
                    print("space station: orbit is", station.age(orbit, utc) // 3600, "hours old")
                    return
            print("space station: no orbit from", url.split("/")[2])
        except Exception as err:  # pylint: disable=broad-except
            print("space station: no orbit from", url.split("/")[2], repr(err))


def station_fault(err):
    """The sums for the space station went wrong. It is an extra, so it must
    never stop the display: forget the orbit, and try again when the next
    one is due."""
    print("space station: sums failed:", repr(err))
    iss["orbit"] = iss["search"] = iss["next"] = None
    iss["due"] = uptime() + ORBIT_CHECK


def station_think():
    """Work on the search for the next pass, for a few milliseconds."""
    try:
        station_search()
    except Exception as err:  # pylint: disable=broad-except
        station_fault(err)


def station_search():
    """The work of station_think()."""
    utc = utc_now()
    if not STATION or iss["orbit"] is None or utc is None:
        return
    if iss["next"] and utc > iss["next"]["end"]:
        iss["next"], iss["again"] = None, 0
    if iss["search"] is None:
        if iss["next"] or utc < iss["again"] or station.age(iss["orbit"], utc) > ORBIT_STALE:
            return
        iss["search"] = station.Search(iss["orbit"], utc, HOME_LAT, HOME_LON, 48)
    began = supervisor.ticks_ms()
    while ticks_since(began, supervisor.ticks_ms()) < 15:
        if iss["search"].step(2):
            iss["next"], iss["search"] = iss["search"].found, None
            iss["again"] = utc + 6 * 3600  # if there was none
            print("space station:", station_text() or "no pass to see in the next two days")
            return


def station_up():
    """True while the panel belongs to the space station."""
    coming, utc = iss["next"], utc_now()
    if not STATION or not coming or utc is None or coming["start"] == iss["skip"]:
        return False
    if not coming["start"] - STATION_EARLY <= utc <= coming["end"]:
        return False
    now = weather_now()
    return not (now and now["cloudy"])


def station_soon():
    """The next pass in a few words for the quiet-sky screen, or "" if there
    is none in the next 18 hours."""
    coming, utc = iss["next"], utc_now()
    if not STATION or not coming or clock["offset"] is None or coming["start"] - utc > 18 * 3600:
        return ""
    text = around.time_text(coming["start"] + clock["offset"])
    return "ISS " + text.replace(" ", "").replace(":", COLON)


POINT_NAMES = {"N": "north", "S": "south", "E": "east", "W": "west"}


def point_name(deg):
    """A direction in full, for the page: "southwest"."""
    letters = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")[int((deg % 360) / 45 + 0.5) % 8]
    return "".join(POINT_NAMES[ch] for ch in letters)


def station_text():
    """The next pass in a sentence or two, for the page, or ""."""
    coming = iss["next"]
    if not STATION or not coming or clock["offset"] is None:
        return ""
    start, today = coming["start"] + clock["offset"], local_time() // 86400
    days = start // 86400 - today
    day = ("today", "tomorrow")[days] if days in (0, 1) else around.DAY_NAMES[around.date(start)[3]]
    minutes = max(1, (coming["end"] - coming["start"] + 30) // 60)
    return "Next pass you can see: {} at {}, for {}. It appears in the {} and climbs {}.".format(
        day, around.time_text(start), "a minute" if minutes == 1 else "{} minutes".format(minutes),
        point_name(coming["from"]),
        "almost straight overhead" if coming["height"] >= 75
        else "{}\u00b0 up in the {}".format(coming["height"], point_name(coming["at"])),
    )  # fmt: skip


# ---- what the panel shows: the program, the space station, or nothing
WAKE_SECONDS = 600  # how long a button press lights the panel at night
awake_until = 0


def wake(seconds=WAKE_SECONDS):
    """Keep the panel lit for a while, if it is night for it."""
    global awake_until
    awake_until = max(awake_until, uptime() + seconds)


def is_dark():
    """True while it is night for the panel: it is then off, or dimmed.
    Needs the time: until that is known the panel stays as by day."""
    local = local_time() if NIGHT else None
    if local is None or uptime() < awake_until:
        return False
    return around.is_night(local, NIGHT_FROM, NIGHT_TO)


def draw_station():
    """Bring the space station's screen up to this second."""
    if station_view.coming is not iss["next"]:
        station_view.set_pass(iss["next"])
    utc = utc_now()
    if utc >= iss["next"]["start"]:
        high, bearing, _ = station.look(iss["orbit"], utc, HOME_LAT, HOME_LON)
        station_view.update(utc, high, bearing)
    else:
        station_view.update(utc)


# ---- dim at night
# The panel cannot be turned down as a whole: it is on or off. So for a dim
# night every colour on it is swapped for the dimmest of its kind, and put
# back in the morning. The panel has 16 levels for each of red, green and
# blue (bit_depth=4 above); by day the colours use the lowest four, and the
# dimmed ones only the very lowest, DIM_LEVEL. Much of a colour's shade goes
# with that: amber and yellow are one, and so are sky blue and cyan.
DIM_LEVEL = 0x10
# (id of a palette, place in it) -> (the palette, its colour by day)
shade = {}
dim_works = True  # False once dimming has failed: the panel then stays as by day


def dimmed(colour):
    """`colour` as dim as the panel can show it: those of red, green and
    blue that are more than half as strong as its strongest at the lowest
    level, the others off. A dimmed colour dimmed again is itself."""
    r, g, b = (colour >> 16) & 0xFF, (colour >> 8) & 0xFF, colour & 0xFF
    top = max(r, g, b)
    out = 0
    for part in (r, g, b):
        out = (out << 8) | (DIM_LEVEL if part and part * 2 > top else 0)
    return out


def dim_tree(group, seen):
    """Dim every colour of what `group` shows. Whatever the program draws,
    it draws in the colours of the day; this goes over the panel after it,
    many times a second, and dims what is not dim yet. `seen` is a set for
    the palettes done on this round: the letters of a text share one."""
    for i in range(len(group)):
        item = group[i]
        if getattr(item, "hidden", False):
            continue
        if isinstance(item, displayio.Group):
            dim_tree(item, seen)
            continue
        colours = getattr(item, "pixel_shader", None)
        if not isinstance(colours, displayio.Palette) or id(colours) in seen:
            continue
        seen.add(id(colours))
        for k in range(len(colours)):
            colour = colours[k]
            if colour & 0xEFEFEF:  # not dim yet (a dim one only has DIM_LEVEL in it)
                shade[(id(colours), k)] = (colours, colour)
                colours[k] = dimmed(colour)


def undim():
    """Give every colour that was dimmed its colour of the day back."""
    for key, (colours, colour) in shade.items():
        if colours[key[1]] == dimmed(colour):  # not drawn afresh since
            colours[key[1]] = colour
    shade.clear()


def curtain(lift=False):
    """Choose what the panel shows. Everything the program draws goes on
    underneath, so nothing else has to know about this. With `lift` it is the
    program's own screen in any case, as bright as by day: setup mode and
    the address need it."""
    global dim_works
    night = not lift and is_dark()
    dark = night and NIGHT != NIGHT_DIM
    up = not lift and not dark and station_up()
    if up and iss["tick"] != uptime():
        iss["tick"] = uptime()
        try:
            draw_station()
        except Exception as err:  # pylint: disable=broad-except
            station_fault(err)
            up = False
    if root.hidden != (dark or up):
        root.hidden = dark or up
    if station_view.group.hidden == up:
        station_view.group.hidden = not up
    try:
        if night and not dark and dim_works:
            dim_tree(panel, set())
        elif shade:
            undim()
    except Exception as err:  # pylint: disable=broad-except
        # Never worth stopping the display for: it stays as bright as by day.
        print("dimming failed:", repr(err))
        dim_works = False
        shade.clear()


# ------------------------------------------------------------------ buttons
# keypad watches the two buttons in the background and queues every press and
# release with a timestamp, so a press made while the code is busy downloading
# is not missed. Timestamps are supervisor.ticks_ms() values, which wrap round
# to zero every 2**29 ms (about 6 days): hence the mask in ticks_since().
buttons = keypad.Keys(
    (board.BUTTON_UP, board.BUTTON_DOWN), value_when_pressed=False, pull=True
)
HOLD_MS = 2500  # how long UP must be held to start setup mode
button_event = keypad.Event()
up_since = None  # timestamp of the UP press that is still held, if any
is_down = [False, False]  # UP, DOWN as of the last read_buttons()


def ticks_since(then, now):
    return (now - then) & 0x1FFFFFFF


def read_buttons():
    """Work through the queued button events. Returns three true/false
    values: UP has been held long enough, DOWN was pressed, and UP was tapped
    (pressed and let go before the hold time)."""
    global up_since
    up_held = down_pressed = up_tapped = False
    while buttons.events.get_into(button_event):
        key = button_event.key_number
        is_down[key] = button_event.pressed
        if key == 1:
            down_pressed = down_pressed or button_event.pressed
        elif button_event.pressed:
            up_since = button_event.timestamp
        else:
            if up_since is not None:
                if ticks_since(up_since, button_event.timestamp) >= HOLD_MS:
                    up_held = True
                else:
                    up_tapped = True
            up_since = None
    if up_since is not None:
        if ticks_since(up_since, supervisor.ticks_ms()) >= HOLD_MS:
            up_held = True
            up_since = None
    return up_held, down_pressed, up_tapped


def erase_if_both_held():
    """Holding UP and DOWN together for 3 s at power-on forgets everything
    saved from the phone, so settings.toml applies again."""
    time.sleep(0.1)  # buttons already down show up as presses after one scan
    read_buttons()
    if not (is_down[0] and is_down[1]):
        return
    show("KEEP HOLDING", "BOTH BUTTONS", "TO ERASE SETUP", RED)
    end = time.monotonic() + 3
    while time.monotonic() < end:
        read_buttons()
        if not (is_down[0] and is_down[1]):
            return
        time.sleep(0.05)
    erase_saved()
    print("phone-saved settings erased")
    show("SETUP ERASED", "LET GO OF", "THE BUTTONS", RED)
    while is_down[0] or is_down[1]:
        read_buttons()
        time.sleep(0.05)
    supervisor.reload()


# --------------------------------------------------------------- setup mode
# The board becomes a Wi-Fi hotspot and serves one web page. A phone joins the
# hotspot, opens the page and sends the Wi-Fi name, password and location. The
# board then tries to join that network BEFORE saving anything, so a wrong
# password is never stored. Setup mode always ends by restarting the program.
#
# If the display is already on the home Wi-Fi when setup mode starts (UP was
# held), it stays on it and the same page can be opened from any phone on that
# Wi-Fi, at the address the panel shows. The hotspot runs as well, as the way
# in for a phone that cannot reach the display over the home network.
AP_SSID = "FLIGHT-SETUP"
AP_PASSWORD = "24682468"  # shown on the panel; WPA2 needs 8 or more characters
JOIN_TRIES = 5  # failed joins in a row before setup mode starts by itself
# Seconds between those tries. Five tries then take 2 to 3 minutes, long
# enough for a router to come back after a power cut without the display
# dropping into setup mode.
JOIN_RETRY_SECONDS = 20
# With a Wi-Fi network already saved, setup mode restarts the program after
# this many seconds without the page being used. That retries the saved
# network, in case the router was only switched off or rebooting.
SETUP_IDLE = 5 * 60
SETUP_IDLE_IN_USE = 15 * 60
# The panel alternates between a QR code to scan with the phone's camera and
# the same step written out, for anyone whose phone will not read the code.
QR_SECONDS = 10
TEXT_SECONDS = 5
# A street address typed on the setup page is turned into latitude and
# longitude by OpenStreetMap's free lookup service, Nominatim. Its rules: say
# which application is asking (the User-Agent) and ask at most once a second.
# The display asks once per setup, right after it has joined the Wi-Fi.
GEOCODE_URL = "https://nominatim.openstreetmap.org/search"
GEOCODE_AGENT = "FlightTrackerDisplay/1.0 (CircuitPython)"
# The name the display answers to on the home Wi-Fi: http://flighttracker.local
# It is announced with mDNS, which iPhones, Macs, Windows and recent Android
# phones understand. The number address works on anything.
LOCAL_NAME = "flighttracker"
ADDRESS_SECONDS = 30  # how long a press of DOWN keeps the address on the panel
NETWORK_LIST_SECONDS = 300  # refresh the page's list of networks when older

web = {
    "server": None,  # the one web server, used in normal operation and in setup mode
    "names": None,  # the mDNS announcer; False if it could not be started
    "scanned": None,  # when the list of Wi-Fi networks was last refreshed
    "now": "Starting up",  # what the panel is showing, for the first page
    "display": None,  # the view / airport form sent from the page, waiting to be applied
    "note": "",  # why the last airport choice did not work, shown on the page
    "home": None,  # the home form sent from the page, waiting to be applied
    "seq": 0,  # counts the changes made from the page, so the page can tell when one is done
}

setup = {
    "networks": [],  # names for the list on the page, strongest first
    "channel": 1,  # radio channel for the hotspot
    "pending": None,  # settings submitted from the page, waiting to be tried
    "error": "",  # why the last attempt failed, shown on the page
    "error_at": 0,  # when that was, as a time.monotonic() value
    "last": None,  # what was last submitted, minus the password, to refill the form
    "wifi_ok": None,  # (name, password) of a network that joined during this setup
    "deadline": 0,  # when to give up and restart, as a time.monotonic() value
    "notice_until": 0,  # when the failure notice on the panel is replaced
    "started": 0,  # when setup mode began
    "checked": 0,  # when the hotspot was last asked whether a phone has joined
    "joined": False,  # a phone is on the hotspot, so show step 2
    "screen": None,  # what the panel shows now: ("qr" or "text", joined, view)
    "active": False,  # setup mode is running (the page then opens on the form)
    "lan": None,  # the display's address on the home Wi-Fi, if it stayed on it
    "view": "hotspot",  # which way in the panel explains: "lan" or "hotspot"
}

WWW = "/www/"  # the folder on CIRCUITPY that holds the page's style and script
ERROR_SECONDS = 600  # outside setup mode, how long the page keeps showing a failure
# Used when www/page.css is missing: plain, but every form still works.
PLAIN_STYLE = (
    "body{font:17px/1.4 sans-serif;max-width:26em;margin:0 auto;padding:1em}"
    "label{display:block;margin-top:1em}input,select,button{font:inherit;"
    "width:100%;box-sizing:border-box;padding:.5em;margin-top:.3em}"
    "input[type=checkbox],input[type=radio]{width:auto}header svg{display:none}"
)
PLANE_ICON = (
    '<svg viewBox="-10 -10 20 20" aria-hidden="true"><path transform="rotate(45)"'
    ' d="M0-9L1.6-6V-2L9 3V5L1.6 2.5V6.5L4 8.5V9.5L0 8.5L-4 9.5V8.5L-1.6 6.5V2.5'
    'L-9 5V3L-1.6-2V-6Z"/></svg>'
)


def page_file(name):
    """The text of a file in CIRCUITPY/www, or "" if it is not there. The
    page's looks (page.css) and its live map (page.js) are kept as files so
    that this program does not have to carry them as strings."""
    try:
        with open(WWW + name) as f:
            return f.read()
    except OSError:
        return ""


def page_top(title="Flight Tracker"):
    """The start of every page. The style is put inside the page, so the
    phone needs nothing else: in setup mode it has no internet."""
    return "".join(
        (
            '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            "<title>", title, "</title><style>", page_file("page.css") or PLAIN_STYLE,
            "</style></head><body><header>", PLANE_ICON, "<h1>", title, "</h1></header>",
        )
    )  # fmt: skip


def esc(text):
    """Make text safe to put inside HTML. Network names come from the air, so
    a neighbour could name a network '<script>...'."""
    for char, entity in (
        ("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ('"', "&quot;"), ("'", "&#39;")
    ):  # fmt: skip
        text = text.replace(char, entity)
    return text


def url_decode(raw):
    """Undo form encoding: '+' is a space and '%41' is the byte 0x41."""
    raw = raw.replace(b"+", b" ")
    out = bytearray()
    i = 0
    while i < len(raw):
        if raw[i] == 0x25 and i + 2 < len(raw):  # 0x25 is '%'
            try:
                out.append(int(str(raw[i + 1 : i + 3], "ascii"), 16))
                i += 3
                continue
            except ValueError:
                pass
        out.append(raw[i])
        i += 1
    try:
        return str(out, "utf-8")
    except (UnicodeError, ValueError):
        return ""


def url_encode(text):
    """The opposite of url_decode(): make text safe to put in a web address."""
    plain = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"
    out = ""
    for byte in text.encode("utf-8"):
        out += chr(byte) if byte in plain else "%{:02X}".format(byte)
    return out


def parse_form(body):
    """The fields of a submitted form as a dict. adafruit_httpserver's own
    request.form_data leaves the encoding in place ('%26' for '&', '+' for a
    space), which would corrupt passwords, so the body is decoded here."""
    fields = {}
    for pair in body.split(b"&"):
        parts = pair.split(b"=", 1)
        if len(parts) == 2:
            fields[url_decode(parts[0])] = url_decode(parts[1])
    return fields


def parse_location(text):
    """A position typed or pasted as text -> (lat, lon), or None if it is
    not one. Understood: "38.8977, -77.0365", "38.8977° N, 77.0365° W" and
    degrees, minutes and seconds as a phone's compass shows them,
    "38°53'52" N 77°2'11" W". Any letter other than N, S, E and W means it
    is something else: a street address."""
    groups = []  # one for each coordinate: (its numbers, its letter or "")
    numbers = []
    number = ""
    lead = ""  # a letter that came before its numbers: "N 38.8977"
    for ch in text.upper().replace("\u2212", "-") + ",":  # U+2212: minus sign
        if ch in "0123456789.-":
            number += ch
            continue
        if number:
            try:
                numbers.append(float(number))
            except ValueError:
                return None
            number = ""
        if ch.isalpha():
            if ch not in "NSEW":
                return None
            if not numbers:
                lead = ch
                continue
            if lead:  # the letters come first here: this one is for the next numbers
                groups.append((numbers, lead))
                numbers, lead = [], ch
                continue
        elif ch != ",":
            continue  # a space, or a sign for degrees, minutes or seconds
        if numbers:
            groups.append((numbers, ch if ch != "," else lead))
            numbers, lead = [], ""
    if len(groups) == 1 and len(groups[0][0]) == 2 and not groups[0][1]:
        groups = [([n], "") for n in groups[0][0]]  # two numbers with only a space between
    if len(groups) != 2:
        return None
    found = []
    for parts, letter in groups:
        if len(parts) > 3 or any(not 0 <= p < 60 for p in parts[1:]):
            return None
        value = abs(parts[0])
        for i, p in enumerate(parts[1:]):
            value += p / (60, 3600)[i]
        if parts[0] < 0 or letter in ("S", "W"):
            value = -value
        found.append(value)
    if groups[0][1] in ("E", "W") and groups[1][1] in ("N", "S"):
        found.reverse()  # given as longitude, latitude
    lat, lon = found
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def read_form(fields):
    """Check a submitted Wi-Fi form. Returns (the network's name and
    password, "") or (None, why not)."""
    ssid = fields.get("other", "").strip() or fields.get("ssid", "")
    password = fields.get("password", "")
    if not ssid or len(ssid.encode("utf-8")) > 32:
        return None, "Choose your Wi-Fi network from the list."
    if not password:  # blank box: keep the password already known for this network
        if setup["wifi_ok"] and ssid == setup["wifi_ok"][0]:
            password = setup["wifi_ok"][1]  # it joined a moment ago
        elif ssid == WIFI_SSID:
            password = WIFI_PASSWORD
    if password and not 8 <= len(password) <= 63:
        return None, "Wi-Fi passwords are 8 to 63 characters long. Please retype it."
    return {"ssid": ssid, "password": password}, ""


def read_place(fields):
    """Check a submitted home form. Returns ((lat, lon, address, radius), "")
    or (None, why not). lat and lon are None for a street address that
    still has to be looked up."""
    place = fields.get("location", "").strip()
    spot = parse_location(place)
    address = ""
    if spot is None:
        # Not a position, so take it as a street address.
        letters = sum(1 for ch in place if ch.isalpha())
        if letters < 3 or len(place) > 100:
            return None, "Enter your home address, or its latitude and longitude."
        address = place
        if address == HOME_ADDRESS and HOME_SET:
            spot = (HOME_LAT, HOME_LON)  # unchanged: no need to look it up again
    lat, lon = spot if spot else (None, None)
    radius = RADIUS_KM
    text = fields.get("radius", "").strip()
    if text:
        try:
            radius = float(text)
        except ValueError:
            radius = 0
        if not 0 < radius < 100000:
            return None, "The search distance must be a number of kilometres."
    # 100 km keeps the OpenSky request in its cheapest size class.
    radius = min(max(radius, 2), 100)
    return (lat, lon, address, radius), ""


def place_text():
    """Where home is, in words for the page."""
    if not HOME_SET:
        return ""
    return HOME_ADDRESS or "{:.4f}, {:.4f}".format(HOME_LAT, HOME_LON)


def radius_text():
    """The search distance without a pointless '.0'."""
    text = "{:.1f}".format(RADIUS_KM)
    return text[:-2] if text.endswith(".0") else text


def fold(key, title, is_open, stay=False):
    """The start of a card that folds away when its heading is tapped; it
    ends with </details>. `key` names it for the page's script, which
    remembers on each phone which cards were left open. With `stay` the
    script leaves it open whatever it remembers: there is a message inside."""
    return '<details class="card" data-k="{}"{}{}><summary><h2>{}</h2></summary>'.format(
        key, " open" if is_open or stay else "", " data-stay" if stay else "", title
    )


def home_page(wifi_open=False, note=""):
    """The one page of normal operation: what the display is showing (with a
    live map, drawn by www/page.js), the view and airport, and the settings."""
    return "".join(
        (
            page_top(),
            "" if HOME_SET else home_form(),
            '<section class="card"><p class="now" id="now">{}</p>'
            '<p class="sub" id="sub"></p>'
            '<div id="map" class="map" hidden></div>'
            '<details data-k="l" open><summary id="lh">Aircraft</summary>'
            '<div id="list" class="plist"></div>'
            '<p class="hint" id="ph2">Tap an aircraft to show it on the display. It stays'
            " until it flies out of range, or until you tap it again.</p>"
            "</details></section>".format(esc(web["now"])),
            display_form(),
            trips_form(),
            more_form(),
            colours_form(),
            home_form() if HOME_SET else "",
            settings_form(wifi_open, note),
            software_form(),
            "<script>", page_file("page.js"), "</script></body></html>",
        )
    )  # fmt: skip


VIEW_LABELS = (
    ("Flag", "Nearest aircraft, with its airline flag"),
    ("Radar", "Every aircraft in range, seen from above"),
    ("Plane", "Nearest aircraft, drawn taking off, landing or cruising"),
    ("Airport", "What is landing and taking off at one airport"),
    ("Cities", "The same airport: where each flight is from or going"),
    ("Trip", "Flights you follow by number, wherever they are"),
)


def display_form():
    """The part of the page that chooses the view and the airport. With the
    script running, a tap on a view changes the display straight away."""
    out = [fold("d", "On the display", True, bool(web["note"]))]
    if web["note"]:
        out.append('<p class="err" id="note">{}</p>'.format(esc(web["note"])))
    out.append('<form method="post" action="/display" id="df"><div class="views">')
    for i, name in enumerate(VIEW_NAMES):
        out.append(
            '<label class="view"><input type="radio" name="view" value="{}"{}>'
            "<span><b>{}</b><small>{}</small></span></label>".format(
                name, " checked" if i == view else "", VIEW_LABELS[i][0], VIEW_LABELS[i][1]
            )
        )
    out.append(
        '</div><p class="hint">A tap of the UP button on the display also'
        " moves to the next view.</p>"
    )
    # An unticked checkbox is left out of the form altogether, which would
    # look the same as "not mentioned". So a hidden "0" comes first, and a
    # ticked box adds "1" after it; parse_form() keeps the last one.
    out.append(
        '<input type="hidden" name="cycle" value="0">'
        '<label class="plain opt"><input type="checkbox" id="cy" name="cycle"'
        ' value="1"{}>Show each aircraft in turn</label>'
        '<p class="hint">Flag and plane views: the five nearest, each for the time chosen'
        " below.</p>".format(" checked" if CYCLE else "")
    )
    for key, text, now in (("sf", "Flag", STEP_FLAG), ("sp", "Plane", STEP_PLANE)):
        out.append(
            '<label for="{0}">{1} view: seconds for each aircraft</label>'
            '<select id="{0}" name="{0}">'.format(key, text)
        )
        for seconds in STEP_CHOICES:
            out.append("<option{}>{}</option>".format(" selected" if seconds == now else "", seconds))
        out.append("</select>")
    out.append('<label for="au">Change view by itself</label><select id="au" name="auto">')
    for minutes in AUTO_CHOICES:
        out.append(
            '<option value="{}"{}>{}</option>'.format(
                minutes,
                " selected" if minutes == AUTO_MINUTES else "",
                "Off" if minutes == 0
                else "Every minute" if minutes == 1
                else "Every {} minutes".format(minutes),
            )
        )  # fmt: skip
    out.append(
        '</select><p class="hint">Moves on to the next view. A tap of UP or a'
        " choice here starts the count again.</p>"
        '<label for="sd">Speed shown</label><select id="sd" name="as">'
        '<option value="0">Ground speed</option>'
        '<option value="1"{}>Airspeed (estimated)</option></select>'
        '<p class="hint">Airspeed is worked out from the wind at the aircraft\'s height.'
        " On the display it is blue, ground speed violet.</p>"
        '<label for="ah">Height shown</label><select id="ah" name="ag">'
        '<option value="0">Above sea level</option>'
        '<option value="1"{}>Above the ground (estimated)</option></select>'
        '<p class="hint">Aircraft report their height above sea level. Above the ground is that'
        " less the height of the land under the aircraft. On the display it is yellow,"
        " above sea level green.</p>"
        '<label for="rs">Route shown as</label><select id="rs" name="rt">{}</select>'
        '<p class="hint">Beside the callsign there is only room for one city at a time:'
        " ORLANDO\u2192, then \u2192NEW YORK.</p>".format(
            " selected" if AIRSPEED else "", " selected" if AGL else "",
            options(((0, "Airport codes (MCO\u2192JFK)"), (1, "Cities, one after the other"),
                     (2, "Codes, then cities")), ROUTE_SHOWN),
        )
    )
    # The details in turn: tick boxes without a name, so the page's script
    # adds the ticked ones up and sends them as one number, "pg".
    out.append('<fieldset id="pg"><legend>Details shown in turn</legend>')
    for i, text in enumerate(DETAIL_NAMES):
        out.append(
            '<label><input type=checkbox value={}{}>{}</label>'.format(
                1 << i, " checked" if DETAILS_SHOWN & (1 << i) else "", text
            )
        )
    out.append(
        '</fieldset><p class="hint">For the flag and plane views. Trip progress needs the'
        " flight's route, which is not known for every flight. The age is known for most"
        " aircraft registered in the United States.</p>"
        '<label for="a">Airport for the airport and cities views</label>'
        '<div class="row"><input id="a" name="airport" maxlength="4"'
        ' autocapitalize="characters" autocorrect="off" value="{}">'
        '<button type="submit">Apply</button></div>'
        '<p class="hint">Its three-letter code, for example BWI. <span id="an">{}</span></p>'
        '<label for="tz">Time zone of the clock</label><select id="tz" name="tz">'
        '<option value="">Same as the home address</option>'.format(
            esc(AIRPORT["code"]) if AIRPORT else "",
            "Now watching {}.".format(esc(AIRPORT["name"])) if AIRPORT and AIRPORT.get("name") else "",
        )
    )
    zones = TIME_ZONES
    if TIME_ZONE and TIME_ZONE not in dict(TIME_ZONES):
        zones += ((TIME_ZONE, TIME_ZONE),)  # one chosen by its name, or the phone's
    for name, text in zones:
        out.append(
            '<option value="{}"{}>{}</option>'.format(
                esc(name), " selected" if name == TIME_ZONE else "", esc(text)
            )
        )
    out.append(
        '</select><p class="hint">For the clock and the times in the airport view.'
        ' <span id="ck"></span></p>'
        '<p class="hint" id="said" aria-live="polite"></p>'
        "</form></details>"
    )
    return "".join(out)


def options(choices, now):
    """The <option>s of a list, from (value, words) pairs."""
    return "".join(
        '<option value="{}"{}>{}</option>'.format(v, " selected" if v == now else "", words)
        for v, words in choices
    )


def more_form():
    """The "Planes to show" card (the filters) and the "Night and space
    station" card. The page's script sends each change as it is made."""
    feet = [(n, "{},000 feet".format(n // 1000)) for n in HEIGHT_CHOICES if n]
    hours = [(h, around.hour_text(h)) for h in range(24)]
    out = [
        fold("p", "Planes to show", False),
        '<form method="post" action="/display" id="pf"><fieldset id="kd" class="ticks">'
        "<legend>Kinds</legend>",
    ]
    for i, text in enumerate(around.KIND_NAMES):
        out.append(
            "<label><input type=checkbox value={}{}>{}</label>".format(
                1 << i, " checked" if KINDS & (1 << i) else "", text
            )
        )
    out.append(
        '</fieldset><label for="lo">Only above</label><select id="lo" name="lo">{}</select>'
        '<label for="hi">Only below</label><select id="hi" name="hi">{}</select>'
        '<p class="hint">For the flag, radar and plane views, and the map. When nothing is left'
        " to show, the flag and plane views show a clock and the weather.</p>"
        '<p class="hint" id="ps" aria-live="polite"></p></form></details>'.format(
            options([(0, "Any height")] + feet, LOWEST), options([(0, "Any height")] + feet, HIGHEST)
        )
    )
    out.append(fold("n", "Night and space station", False))
    out.append(
        '<form method="post" action="/display" id="nf">'
        '<label for="nt">At night</label><select id="nt" name="nt">{}</select>'
        '<label for="n1">Night starts at</label><select id="n1" name="n1">{}</select>'
        '<label for="n2">Night ends at</label><select id="n2" name="n2">{}</select>'
        '<p class="hint">A press of UP or DOWN gives full brightness for ten minutes.'
        " Dimmed, the colors are as low as the screen can show them, so some look alike.</p>"
        '<label class="plain opt"><input type="checkbox" id="is"{}>'
        "Show when the space station passes over</label>"
        '<p class="hint">It looks like a bright star moving steadily across the sky. The display shows'
        " where to look from five minutes before, unless it is overcast or the screen is off.</p>"
        '<p class="hint" id="it">{}</p>'
        '<p class="hint" id="ns" aria-live="polite"></p></form></details>'.format(
            options(((0, "Leave the screen as it is"), (NIGHT_DIM, "Dim the screen"),
                     (NIGHT_OFF, "Turn the screen off")), int(NIGHT)),
            options(hours, NIGHT_FROM), options(hours, NIGHT_TO),
            " checked" if STATION else "", esc(station_text()),
        )
    )  # fmt: skip
    return "".join(out)


COLOUR_GROUPS = ("Headings and callsigns", "Text", "Numbers and times")


def bright(colour):
    """A panel colour as a phone shows it well: each channel times 4, as
    #rrggbb. The panel's colours are dim on purpose, and on a phone screen
    they would look almost black."""
    return "#" + "".join(
        "{:02x}".format(min(((colour >> shift) & 0xFF) * 4, 255)) for shift in (16, 8, 0)
    )


def colour_names(fields, now):
    """The three colour names sent from the page (c1, c2 and c3), each one
    that is missing or not in TEXT_COLOURS left as it is in `now`."""
    out = list(now)
    for i, (key, _, _) in enumerate(COLOUR_ROLES):
        value = (fields.get(key) or "").upper()
        if value in dict(TEXT_COLOURS):
            out[i] = value
    return out


def colours_form():
    """The "Colors" card: a row of swatches for each of the three colours of
    the panel's text, and "Reset to defaults". Each swatch is a radio button
    styled by its value, so each colour's style is written once, not three
    times. The words are American, as the display's owner is."""
    out = ["<style>"]
    for name, colour in TEXT_COLOURS:
        out.append("[value={}]{{background:{}}}".format(name, bright(colour)))
    out.append(
        "</style>" + fold("c", "Colors", False) + '<form method="post" action="/display" id="cf">'
    )
    chosen = chosen_colours()  # the colours on the panel: a choice is applied at once
    for i, (key, _, _) in enumerate(COLOUR_ROLES):
        out.append('<fieldset class="sw"><legend>{}</legend>'.format(COLOUR_GROUPS[i]))
        for name, _ in TEXT_COLOURS:
            out.append(
                "<input type=radio name={} value={} aria-label={}{}>".format(
                    key, name, name[0] + name[1:].lower(), " checked" if name == chosen[i] else ""
                )
            )
        out.append("</fieldset>")
    out.append(
        '<p class="hint">The display keeps every color dim, so they look brighter'
        ' here than on the panel.</p><button type="submit">Save colors</button>'
        '<p class="hint" id="cs" aria-live="polite"></p></form>'
        '<form method="post" action="/display" id="rf" class="apart" data-d="{}">'
        '<input type="hidden" name="reset" value="1">'
        '<button type="submit" class="second">Reset to defaults</button>'
        '<p class="hint">Puts the colors, the seconds for each aircraft, the speed'
        " shown, the details shown, the two choices under the views, the planes to show, the night and the space"
        " station back as they came. Wi-Fi, home address, time zone,"
        " view and airport are not touched.</p></form></details>".format(" ".join(chosen_colours(True)))
    )
    return "".join(out)


def trips_form():
    """The "Trips" card: the flights to follow, as typed, and how each
    traveller is getting on (the page's script keeps that part up to date
    from sky_json()). A link can bring the flights with it: see the script."""
    typed = "\n".join(
        part.replace(":", ": ").replace("+", " ") for part in TRIPS_TEXT.split(";") if part
    )
    out = [fold("t", "Trips", bool(TRIPS_TEXT)), '<div id="tl">']
    for now in trips_state():
        out.append("<p>{}</p>".format(esc(now["text"])))
    out.append(
        '</div><form method="post" action="/display" id="tf">'
        '<label for="tt">Flights to follow</label>'
        '<textarea id="tt" name="trips" rows="3" autocapitalize="characters"'
        ' autocorrect="off" spellcheck="false">{}</textarea>'
        '<p class="hint">One traveler a line: a name, a colon, then the flight numbers in'
        " the order they are flown, as on the ticket. For example Aaron: AA1387 AA302."
        " Empty the box to stop following.</p>"
        '<button type="submit">Follow these flights</button>'
        '<label class="plain opt"><input type="checkbox" id="ta"{}>'
        "Switch to the trip view when a flight takes off</label>"
        '<p class="hint" id="ts" aria-live="polite"></p></form></details>'.format(
            esc(typed), " checked" if TRIP_AUTO else ""
        )
    )
    return "".join(out)


def software_form():
    """The "Software" card: which version this is, and updates. The page's
    script keeps its words and its button up to date from sky_json()."""
    now = software_state()
    out = [
        fold("u", "Software", False),
        '<p id="sv">{}</p><p class="hint" id="sn">{}</p>'
        '<form method="post" action="/display" id="uf">'.format(esc(now["text"]), esc(now["notes"])),
        '<button type="submit" name="update" id="ub" value="{}"{}>{}</button>'.format(
            now["act"], "" if now["act"] else " hidden", esc(now["label"])
        ),
        # Once a newer version is known the button above installs it. This
        # one looks again: there may be a newer one still.
        '<button type="button" class="second" id="uc"{}>Check again</button>'.format(
            "" if now["act"] in ("install", "again") else " hidden"
        ),
        '<p class="hint">The display looks for a new version every six hours, and'
        " whenever you press Check. Nothing is installed until you press Install,"
        " which always installs the newest version.</p>"
        '<p class="hint" id="us" aria-live="polite"></p></form></details>',
    ]
    return "".join(out)


def sky_row(p, mark, kind=""):
    """One aircraft for the map on the page: name, latitude, longitude,
    altitude (ft), speed (mph), track (degrees), climb (ft/s), mark, kind,
    the place at the other end of its flight (or its airport's code), the
    minutes until it lands (an arrival) or since it took off (a departure),
    that as a time of day ("" when the display does not know the time), and
    1 if the speed is an estimated airspeed, 0 if it is the ground speed.
    Mark is 2 for an aircraft the panel describes, 1 for one it draws or
    counts, 0 for the rest. Kind is "a" for arriving, "d" for departing, ""
    otherwise."""
    air = AIRSPEED and p.get("air_mph") is not None
    return [
        p["callsign"] or p["icao24"].upper(),
        round(p["lat"], 4),
        round(p["lon"], 4),
        p["agl_ft"] if AGL and p.get("agl_ft") is not None else p["alt_ft"],
        p["air_mph"] if air else p["speed_mph"],
        None if p["track"] is None else int(p["track"]),
        p["vrate_fps"],
        mark,
        kind,
        p.get("place") or p.get("other") or "",
        p.get("mins"),
        (p.get("at") or "").replace(COLON, ":"),
        1 if air else 0,
        p.get("icao24") or "",  # what the page sends back to choose this one
    ]


def sky_json():
    """What the page's map draws, as JSON text: where the map is centred, the
    aircraft of the last poll, and which of them the panel is showing. It is
    built from what is already in memory, so the page can ask as often as it
    likes without one more request to OpenSky."""
    at_airport = view in AIRPORT_VIEWS and AIRPORT is not None
    data = {
        "view": VIEW_NAMES[view],
        "seq": web["seq"],
        "pin": turn["pin"] or "",  # the aircraft chosen on the page, if any
        "note": web["note"],
        "home": [HOME_LAT, HOME_LON],
        "hs": HOME_SET,  # False until the display has been told where it is
        "hm": place_text(),  # home in words, and how far it looks, for the "Home" card
        "hr": radius_text(),
        "airport": None,
        "centre": [HOME_LAT, HOME_LON],
        "km": RADIUS_KM,
        "age": None,  # seconds since the poll; None when there is nothing to draw
        "about": "",
        "planes": [],
        "cycle": CYCLE,  # the choices under the views, for the page's form
        "auto": AUTO_MINUTES,
        "sf": STEP_FLAG,
        "sp": STEP_PLANE,
        "sw": software_state(),  # for the "Software" card
        "as": AIRSPEED,  # the speeds are airspeeds where a row's last field says so
        "ag": AGL,  # the heights are above the ground where that is known
        "pg": DETAILS_SHOWN,  # the details the flag and plane views show in turn
        "trips": trips_state(),  # the travellers being followed, a sentence each
        "ta": TRIP_AUTO,
        "lo": LOWEST, "hi": HIGHEST, "kd": KINDS,  # which planes to show
        "nt": int(NIGHT), "n1": NIGHT_FROM, "n2": NIGHT_TO,  # the screen off or dim at night
        "rt": ROUTE_SHOWN,  # the route by codes, by places, or both in turn
        "is": STATION, "iss": station_text(),  # the space station
        "tz": TIME_ZONE,  # the clock's time zone ("" for home's) and what it says
        "clock": clock_text().replace(COLON, ":"),
        "colours": COLOURS_RUNNING,  # the colours on the panel now, by name
    }
    if AIRPORT:
        data["airport"] = {
            "code": AIRPORT["code"], "name": AIRPORT.get("name") or "",
            "lat": AIRPORT["lat"], "lon": AIRPORT["lon"],
        }  # fmt: skip
    rows = data["planes"]
    if view == TRIP_VIEW:
        # The map goes to the first of the followed aircraft that is in the air.
        now = uptime()
        for t in trip_list:
            leg = trips.current(t["legs"])
            here = trips.where(leg, now)
            if leg["state"] not in (trips.FLYING, trips.LOST) or here is None:
                continue
            if not rows:
                data["centre"] = [round(here[0], 3), round(here[1], 3)]
                data["km"], data["age"] = 150, now - leg["seen"]
                data["about"] = trip_text(t, now)
            rows.append([
                t["name"] or leg["flight"], round(here[0], 4), round(here[1], 4), leg["alt"],
                leg["mph"], None if leg["track"] is None else int(leg["track"]), 0, 2, "", "",
                None, "", 0,
            ])  # fmt: skip
    elif at_airport:
        data["centre"] = [AIRPORT["lat"], AIRPORT["lon"]]
        data["km"] = AIRPORT_KM
        if airport_poll is not None and airport_poll[1] == AIRPORT["code"]:
            data["age"] = int(time.monotonic() - airport_poll[0])
            flights = airport_poll[2]
            for i, f in enumerate(flights):  # the panel lists four and counts the rest
                rows.append(sky_row(f, 2 if i < 4 else 1, "a" if f["arriving"] else "d"))
            for p in airport_passing:
                rows.append(sky_row(p, 0))
            coming = sum(1 for f in flights if f["arriving"])
            data["about"] = "{} arriving, {} departing".format(coming, len(flights) - coming)
    elif view not in AIRPORT_VIEWS and home_poll is not None:
        data["age"] = int(time.monotonic() - home_poll[0])
        planes, info = home_poll[1], home_poll[2]
        # The one described: the nearest, unless the aircraft take turns
        # (see "taking turns" in the display section).
        k = 0
        if turn["icao"] is not None and turn["index"] < len(planes):
            k, info = turn["index"], turn["info"]
        for i, p in enumerate(planes):
            # the radar also draws the others
            rows.append(sky_row(p, 2 if i == k else 1 if view == RADAR_VIEW else 0))
        if planes and info:
            parts = (rows[k][0], info["airline"] or info["owner"], info["route"], info["aircraft"])
            data["about"] = " \u00b7 ".join(part for part in parts if part)
    del rows[60:]  # keeps the answer small in a very busy sky
    return json.dumps(data)


def home_form():
    """The "Home" card: where the display is and how far it looks. A change
    is acted on at once, without a restart (see apply_home()). Until a home
    has been given it is the first thing on the page, open."""
    out = [fold("h", "Home", not HOME_SET, not HOME_SET)]
    if not HOME_SET:
        out.append(
            '<p class="ok" id="nh">The display is on your Wi-Fi. Now tell it where it is,'
            " so it knows which aircraft are near you.</p>"
        )
    out.append(
        '<form method="post" action="/home" id="hf">'
        '<label for="l">Home address</label>'
        '<input id="l" name="location" value="{}">'
        '<p class="hint">Street, town and state, for example 1600 Pennsylvania'
        " Ave NW, Washington DC. Latitude and longitude also work, typed or"
        " pasted from a maps or compass app, for example 38.8977, -77.0365.</p>"
        '<p><a id="ph" href="{}">Use this phone\'s location</a></p>'
        '<label for="r">How far to look for aircraft, in km</label>'
        '<input id="r" name="radius" inputmode="decimal" value="{}">'
        '<button type="submit">Save home</button>'
        '<p class="hint" id="hs" aria-live="polite"></p></form></details>'.format(
            esc(place_text()), esc(PHONE_PAGE), esc(radius_text())
        )
    )
    return "".join(out)


def settings_form(wifi_open=False, note=""):
    """The Wi-Fi form. In setup mode it is the whole page. No saved password
    or OpenSky key is ever put in the page: the password box always starts
    empty."""
    alone = setup["active"]
    last = setup["last"] or {}  # what was last sent, to refill the form after a failure
    error = setup["error"]
    ssid = last.get("ssid") or WIFI_SSID
    names = list(setup["networks"])
    if ssid and ssid not in names:
        names.insert(0, ssid)

    net = ['<label for="n">Wi-Fi network</label><select id="n" name="ssid">']
    if not ssid:
        net.append('<option value="">Choose your network</option>')
    for name in names:
        net.append(
            '<option value="{0}"{1}>{0}</option>'.format(
                esc(name), " selected" if name == ssid else ""
            )
        )
    net.append(
        "</select>"
        '<label for="o">Not in the list? Type its name here</label>'
        '<input id="o" name="other" autocapitalize="none" autocorrect="off">'
        '<label for="p">Wi-Fi password</label>'
        '<input id="p" name="password" type="password" autocapitalize="none"'
        ' autocorrect="off" autocomplete="off">'
        '<label class="plain"><input type="checkbox" onclick="'
        "document.getElementById('p').type=this.checked?'text':'password'\">"
        "Show password</label>"
    )
    if WIFI_SSID or setup["wifi_ok"]:
        net.append(
            '<p class="hint">Leave the password empty to keep the one already'
            " saved for the same network.</p>"
        )
    net.append(
        '<p class="hint">Only 2.4 GHz Wi-Fi networks can be used, and only'
        " those appear in the list.{}</p>".format(
            "" if alone else ' <a href="/settings">Look for networks again</a>'
        )
    )

    if alone:  # the whole page in setup mode: nothing to fold away
        out = ['<section class="card"><h2>Wi-Fi</h2>']
    else:  # folded unless there is something to read or finish in it
        out = [fold("s", "Wi-Fi", False, bool(error or note or wifi_open))]
    if error:
        out.append('<p class="err">{}</p>'.format(esc(error)))
    elif note:
        out.append('<p class="ok">{}</p>'.format(esc(note)))
    out.append('<form method="post" action="/save">')
    out.extend(net)
    if alone:
        out.append('<button type="submit">Save and connect</button>')
    else:
        out.append(
            '<button type="submit">Save and restart</button>'
            '<p class="hint">The display tries the new network before it saves'
            " it, then restarts. That takes about half a minute.</p>"
        )
    out.append("</form></section>" if alone else "</form></details>")
    return "".join(out)


def setup_page():
    """The page of setup mode: only the Wi-Fi form."""
    return "".join((page_top("Flight Tracker setup"), settings_form(), "</body></html>"))


def same_settings(values):
    """True if a submitted form asks for the Wi-Fi already in use."""
    return values["ssid"] == WIFI_SSID and values["password"] == WIFI_PASSWORD


def trying_page(ssid):
    return "".join(
        (
            page_top("Flight Tracker setup" if setup["active"] else "Flight Tracker"),
            # after 30 s go back to the first page, which then shows any error
            "<script>setTimeout(function(){location.href='/'},30000)</script>",
            '<section class="card">'
            "<p>Trying the new settings on <b>{}</b>.</p>".format(esc(ssid)),
            "<p><b>Now look at the display.</b> Within a minute it shows either:</p>"
            "<p><b>CONNECTED</b>. The first time, it then shows a square code:"
            " point your phone's camera at it to tell the display where it is."
            " After that it shows flights.</p>"
            "<p><b>COULD NOT JOIN</b>. Reopen this"
            " page: it says what to correct. If this phone was on the {} Wi-Fi,"
            " join that again first.</p>"
            "</section></body></html>".format(esc(AP_SSID)),
        )
    )


def scan_networks():
    """Fill in setup["networks"] and setup["channel"] from a scan."""
    found = {}  # name -> (signal strength, channel) of its strongest sighting
    try:
        for net in wifi.radio.start_scanning_networks():
            if net.ssid and net.rssi > found.get(net.ssid, (-999, 0))[0]:
                found[net.ssid] = (net.rssi, net.channel)
    finally:
        wifi.radio.stop_scanning_networks()
    names = sorted(found, key=lambda name: -found[name][0])[:20]
    setup["networks"] = names
    # The radio has one tuner. When it joins the home network to test it, the
    # hotspot has to hop to that network's channel, which can drop the phone
    # for a moment. Starting on the likely channel avoids the hop: the saved
    # network's if it is in range, else the strongest network's.
    if WIFI_SSID in found:
        setup["channel"] = found[WIFI_SSID][1]
    elif names:
        setup["channel"] = found[names[0]][1]


qr_cache = {}  # text -> its QR code, so each one is worked out only once


def qr_rows(text):
    """The QR code for `text` as rows of True (dark) and False, or None if it
    is too long. Always the 29x29 size that just fits the panel's 32 rows, so
    every code looks the same; shorter text gets more error correction
    instead of a smaller code."""
    if text not in qr_cache:
        rows = None
        for level in (adafruit_miniqr.H, adafruit_miniqr.Q, adafruit_miniqr.M, adafruit_miniqr.L):
            try:
                code = adafruit_miniqr.QRCode(qr_type=3, error_correct=level)
                code.add_data(text.encode("utf-8"))
                code.make()
            except Exception:  # pylint: disable=broad-except
                continue  # too much text for this level: try a weaker one
            size = code.matrix.width
            rows = [[bool(code.matrix[x, y]) for x in range(size)] for y in range(size)]
            break
        qr_cache[text] = rows
    return qr_cache[text]


def show_qr(text, lines):
    """Draw the QR code for `text` with `lines` beside it. False if it cannot."""
    rows = qr_rows(text)
    if rows is None:
        return False
    left = (QR_WIDTH - len(rows)) // 2
    top = (32 - len(rows)) // 2
    qr_bitmap.fill(1)
    for y, row in enumerate(rows):
        for x, dark in enumerate(row):
            if dark:
                qr_bitmap[left + x, top + y] = 0
    show_lines(lines, qr=True)
    return True


def wifi_qr_text():
    """What a phone camera needs to join the hotspot. A backslash goes before
    the characters that have a special meaning in this format."""
    parts = []
    for value in (AP_SSID, AP_PASSWORD):
        for ch in '\\;,:"':
            value = value.replace(ch, "\\" + ch)
        parts.append(value)
    return "WIFI:T:WPA;S:{};P:{};;".format(*parts)


def show_setup_steps():
    show_lines(
        (
            ("1 JOIN WIFI:", HEAD_COLOUR),
            (AP_SSID, TEXT_COLOUR),
            ("PASS " + AP_PASSWORD, TEXT_COLOUR),
            ("2 OPEN WEB PAGE:", HEAD_COLOUR),
            (str(wifi.radio.ipv4_address_ap), FIGURE_COLOUR),
        )
    )


def show_lan_steps():
    show_lines(
        (
            ("ON YOUR PHONE", HEAD_COLOUR),
            ("OPEN THE PAGE:", TEXT_COLOUR),
            (setup["lan"], FIGURE_COLOUR),
            ("NO LUCK? PRESS", TEXT_COLOUR),
            ("UP FOR HOTSPOT", TEXT_COLOUR),
        )
    )


def setup_screen(now):
    """Keep the right setup screen on the panel: a QR code for 10 s, then the
    steps as text for 5 s. In the "lan" view both are for opening the page
    over the home Wi-Fi. In the "hotspot" view the code is for joining the
    hotspot until a phone has joined, and for opening the page after that."""
    if now - setup["checked"] >= 1:
        setup["checked"] = now
        setup["joined"] = bool(wifi.radio.stations_ap)
    in_cycle = (now - setup["started"]) % (QR_SECONDS + TEXT_SECONDS)
    want = ("qr" if in_cycle < QR_SECONDS else "text", setup["joined"], setup["view"])
    if want == setup["screen"]:
        return
    setup["screen"] = want
    drawn = False
    if setup["view"] == "lan":
        if want[0] == "qr":
            drawn = show_qr(
                "http://{}/".format(setup["lan"]),
                (
                    ("SCAN TO", HEAD_COLOUR), ("OPEN", TEXT_COLOUR),
                    ("SETUP", TEXT_COLOUR), ("PAGE", TEXT_COLOUR),
                ),  # fmt: skip
            )
        if not drawn:
            show_lan_steps()
        return
    if want[0] == "qr" and not setup["joined"]:
        drawn = show_qr(
            wifi_qr_text(),
            (
                ("STEP 1", HEAD_COLOUR), ("SCAN TO", TEXT_COLOUR),
                ("JOIN", TEXT_COLOUR), ("WIFI", TEXT_COLOUR),
            ),  # fmt: skip
        )
    elif want[0] == "qr":
        drawn = show_qr(
            "http://{}/".format(wifi.radio.ipv4_address_ap),
            (
                ("STEP 2", HEAD_COLOUR), ("SCAN TO", TEXT_COLOUR), ("OPEN", TEXT_COLOUR),
                ("SETUP", TEXT_COLOUR), ("PAGE", TEXT_COLOUR),
            ),  # fmt: skip
        )
    if not drawn:
        show_setup_steps()


def restart():
    """Switch the hotspot off and run the program again from the top."""
    try:
        wifi.radio.stop_ap()
    except Exception as err:  # pylint: disable=broad-except
        print("could not stop the hotspot:", repr(err))
    supervisor.reload()
    while True:  # reload takes effect within a moment; do not carry on
        time.sleep(1)


SEND_STALL = 5  # seconds a phone may take no data before the display gives up on it


class PageResponse(Response):
    """A Response that gives up on a phone that has stopped listening. The
    library's own sender tries again for ever when the other side stops
    taking data (a phone that walked out of Wi-Fi range halfway through the
    page, say), and that would freeze the display until the watchdog reset
    it. Pages small enough to fit the radio's send buffer never met this; the
    page with the map is bigger. This sender stops after SEND_STALL seconds
    without progress, and the server then drops that phone."""

    def _send_bytes(self, conn, buffer):  # replaces the library's method of this name
        view = memoryview(buffer)
        sent = 0
        last = time.monotonic()  # when the phone last took some data
        while sent < len(buffer):
            try:
                sent += conn.send(view[sent : sent + 2048])
                last = time.monotonic()
            except OSError as err:
                if err.errno == ECONNRESET:  # the phone closed the connection
                    return
                # EAGAIN means "not now, try again": fine until it goes on too long.
                if err.errno != EAGAIN or time.monotonic() - last > SEND_STALL:
                    raise
        self._size += sent


def start_web():
    """Start the web server if it is not running yet, and return it. The same
    server answers in normal operation and in setup mode."""
    if web["server"] is not None:
        return web["server"]
    server = Server(pool)
    no_cache = {"Cache-Control": "no-store"}
    html = "text/html; charset=utf-8"

    def first_page(wifi_open=False, note=""):
        if setup["active"]:
            return setup_page()
        if setup["error"] and time.monotonic() - setup["error_at"] > ERROR_SECONDS:
            setup["error"] = ""  # old news: show the settings in use again
            setup["last"] = None
        return home_page(wifi_open or bool(setup["error"]), note)

    @server.route("/", GET)
    def first(request):  # pylint: disable=unused-variable
        setup["deadline"] = time.monotonic() + SETUP_IDLE_IN_USE
        return PageResponse(request, first_page(), content_type=html, headers=no_cache)

    @server.route("/settings", GET)
    def settings(request):  # pylint: disable=unused-variable
        # The first page again, with the Wi-Fi part open and a fresh list of
        # networks.
        setup["deadline"] = time.monotonic() + SETUP_IDLE_IN_USE
        now = time.monotonic()
        stale = web["scanned"] is None or now - web["scanned"] > NETWORK_LIST_SECONDS
        if stale and not setup["active"]:  # setup mode scans when it starts
            web["scanned"] = now
            feed()
            try:
                scan_networks()
            except Exception as err:  # pylint: disable=broad-except
                print("scan failed:", repr(err))
        return PageResponse(request, first_page(True), content_type=html, headers=no_cache)

    @server.route("/sky.json", GET)
    def sky(request):  # pylint: disable=unused-variable
        # Asked for by the page every few seconds, to draw its map.
        return PageResponse(request, sky_json(), content_type="application/json", headers=no_cache)

    @server.route("/display", POST)
    def display_choice(request):  # pylint: disable=unused-variable
        # Answer first: applying it can take a few seconds (an airport has to
        # be looked up online), and is done by web_tick() once this is sent.
        # The page's script only waits for the answer; without the script the
        # phone shows this short page and then goes back.
        web["display"] = parse_form(request.body)
        page = "".join(
            (
                page_top(),
                "<script>setTimeout(function(){location.href='/'},4000)</script>",
                '<section class="card"><p>Changing the display. This page goes'
                " back by itself in a few seconds.</p></section></body></html>",
            )
        )
        return PageResponse(request, page, content_type=html, headers=no_cache)

    @server.route("/home", POST)
    def home_choice(request):  # pylint: disable=unused-variable
        # Answered first, like /display: an address has to be looked up
        # online, which web_tick() does once this is sent.
        web["home"] = parse_form(request.body)
        page = "".join(
            (
                page_top(),
                "<script>setTimeout(function(){location.href='/'},8000)</script>",
                '<section class="card"><p>Setting home. Look at the display: it says'
                " where it found the address. This page goes back by itself in a"
                " few seconds.</p></section></body></html>",
            )
        )
        return PageResponse(request, page, content_type=html, headers=no_cache)

    @server.route("/save", POST)
    def save(request):  # pylint: disable=unused-variable
        setup["deadline"] = time.monotonic() + SETUP_IDLE_IN_USE
        fields = parse_form(request.body)
        values, error = read_form(fields)
        # an empty box becomes None, which the form fills in
        setup["last"] = {"ssid": fields.get("other", "").strip() or fields.get("ssid") or None}
        setup["error"] = error
        setup["error_at"] = time.monotonic()
        if values is None:
            page = first_page(True)
        elif not setup["active"] and same_settings(values):
            setup["last"] = None
            page = first_page(note="Those settings are already in use, so nothing was changed.")
        else:
            # Answer first; the settings are tried once this has been sent.
            setup["pending"] = values
            page = trying_page(values["ssid"])
        return PageResponse(request, page, content_type=html, headers=no_cache)

    server.start("0.0.0.0", 80)
    web["server"] = server
    return server


def announce_name():
    """Answer to the name flighttracker.local on the home Wi-Fi."""
    if web["names"] is None:
        try:
            names = mdns.Server(wifi.radio)
            names.hostname = LOCAL_NAME
            names.advertise_service(service_type="_http", protocol="_tcp", port=80)
            web["names"] = names
            print("web page at http://{}.local".format(LOCAL_NAME))
        except Exception as err:  # pylint: disable=broad-except
            print("could not announce the name:", repr(err))
            web["names"] = False  # do not try again on every pass


# The radio has room for eight connections at a time, and the page needs two of
# them: one to listen on and one to answer a phone on. Every service the
# program asks keeps its connection open for the next question, and the library
# only closes idle ones when it cannot open another for itself. With a dozen
# services they took every place over a day or two, and from then on the
# display dropped each phone that called, while it went on showing flights.
SOCKETS_KEPT = 4  # connections to services left open; the idle ones go past this
sockets = {"works": True}


def spare_sockets(kept=SOCKETS_KEPT):
    """Close the idle connections to services once more than `kept` are open,
    so that there is always room to answer a phone. One that is in use (a
    download under way) is left alone; a closed one is simply opened again
    the next time its service is asked, which costs a second or two."""
    if not sockets["works"]:
        return
    try:
        manager = adafruit_connection_manager.get_connection_manager(pool)
        if manager.managed_socket_count > kept:
            manager._free_sockets()  # pylint: disable=protected-access
    except Exception as err:  # pylint: disable=broad-except
        print("connections not closed:", repr(err))
        sockets["works"] = False  # not on every turn of the loop


def web_tick():
    """Normal operation's share of the web page: answer one request if there
    is one, and act on settings sent from the page."""
    if web["server"] is None:
        return
    spare_sockets()
    try:
        web["server"].poll()
    except Exception as err:  # pylint: disable=broad-except
        # Only the kind of error: its text can hold what the phone sent.
        print("web page error:", type(err).__name__)
        if isinstance(err, OSError):
            spare_sockets(0)  # no place left to answer on, most likely: make some
    if web["display"] and not setup["active"]:
        fields, web["display"] = web["display"], None
        apply_display(fields)
    if web["home"] and not setup["active"]:
        fields, web["home"] = web["home"], None
        apply_home(fields)
    if setup["pending"]:
        values, setup["pending"] = setup["pending"], None
        time.sleep(1)  # let the "trying" page reach the phone first
        if wifi.radio.connected and wifi.radio.ipv4_address is not None:
            setup["lan"] = str(wifi.radio.ipv4_address)
        # If this works the program restarts with the new settings. If not,
        # the reason stays on the panel until the next aircraft is drawn, and
        # shows on the page.
        try_join(values)


def panel_tap():
    """A button was pressed. True if that press was only for the panel: it
    was off for the night and is lit again, or it showed the space station
    and goes back to the view. A panel dimmed for the night is as bright as
    by day for a while after any press."""
    if is_dark():
        wake()
        return NIGHT != NIGHT_DIM  # dimmed, it could be read: the press also does its work
    wake()  # it was lit already: not dark again while someone is there
    if station_up():
        iss["skip"] = iss["next"]["start"]
        return True
    return False


def show_address():
    """Put the display's address on the panel for a while, as a QR code and
    as text, so a phone on the same Wi-Fi can open its page. A second press of
    DOWN ends it early."""
    if not wifi.radio.connected or wifi.radio.ipv4_address is None:
        return
    address = str(wifi.radio.ipv4_address)
    curtain(lift=True)
    was_view = view_up  # one of the views is on the panel
    before = [(lbl.text, lbl.color) for lbl in status_lines]
    start = time.monotonic()
    shown = None
    while True:
        feed()
        web_tick()
        up_held, down_pressed = read_buttons()[:2]
        elapsed = time.monotonic() - start
        if down_pressed or elapsed > ADDRESS_SECONDS:
            break
        if up_held:
            setup_mode("UP button held")
        want = "qr" if elapsed % (QR_SECONDS + TEXT_SECONDS) < QR_SECONDS else "text"
        if want != shown:
            shown = want
            if want == "text" or not show_qr(
                "http://{}/".format(address),
                (("SCAN TO", HEAD_COLOUR), ("OPEN", TEXT_COLOUR), ("PAGE", TEXT_COLOUR)),
            ):
                show_lines(
                    (
                        ("OPEN ON PHONE:", HEAD_COLOUR),
                        (LOCAL_NAME.upper(), FIGURE_COLOUR),
                        (".LOCAL", FIGURE_COLOUR),
                        ("OR:", TEXT_COLOUR),
                        (address, FIGURE_COLOUR),
                    )
                )
        time.sleep(0.05)
    if was_view:  # put the view back
        redraw()
    else:
        show_lines(before)


def setup_start(reason):
    """Scan for networks, start the hotspot and the web page. Returns the server."""
    print("setup mode:", reason)
    show("SETUP MODE", "LOOKING FOR", "WIFI NETWORKS")
    try:
        # free the connections kept open to OpenSky and adsbdb
        adafruit_connection_manager.connection_manager_close_all(pool)
        scan_networks()
    except Exception as err:  # pylint: disable=broad-except
        print("scan failed:", repr(err))
    if wifi.radio.connected and wifi.radio.ipv4_address is not None:
        # On the home Wi-Fi: stay there, so a phone on it can open the page.
        # One radio serves both, so the hotspot must use the same channel.
        setup["lan"] = str(wifi.radio.ipv4_address)
        setup["view"] = "lan"
        setup["channel"] = wifi.radio.ap_info.channel
    else:
        setup["lan"] = None
        wifi.radio.stop_station()
    # WPA2 only: phones label the older WPA/WPA2 mix as "weak security".
    wifi.radio.start_ap(
        AP_SSID,
        AP_PASSWORD,
        channel=setup["channel"],
        authmode=[wifi.AuthMode.WPA2, wifi.AuthMode.PSK],
    )
    for _ in range(50):  # the hotspot takes a moment to come up
        if wifi.radio.ipv4_address_ap is not None:
            break
        time.sleep(0.1)
    server = start_web()
    setup["active"] = True
    setup["started"] = time.monotonic()
    setup["deadline"] = setup["started"] + SETUP_IDLE
    setup_screen(setup["started"])
    print("setup page ready at", wifi.radio.ipv4_address_ap, "and", setup["lan"])
    return server


def find_address(text):
    """Look a street address up online. Returns (lat, lon, town, region), or
    None if the lookup service does not know the address. Raises an error if
    the service cannot be reached. Needs the internet, so Wi-Fi first."""
    url = "{}?format=jsonv2&limit=1&addressdetails=1&accept-language=en&q={}".format(
        GEOCODE_URL, url_encode(text)
    )
    feed()
    resp = requests.get(url, headers={"User-Agent": GEOCODE_AGENT}, timeout=15)
    try:
        if resp.status_code != 200:
            raise RuntimeError("lookup HTTP {}".format(resp.status_code))
        found = resp.json()
    finally:
        resp.close()
    if not found:
        return None
    best = found[0]
    parts = best.get("address") or {}
    town = ""
    for key in ("city", "town", "village", "hamlet", "municipality", "county"):
        if parts.get(key):
            town = parts[key]
            break
    region = parts.get("state") or parts.get("country") or ""
    return float(best["lat"]), float(best["lon"]), town.upper(), region.upper()


def setup_failed(error, lines):
    """Put the radio back as setup mode had it, and the reason on the page and
    the panel."""
    if setup["lan"]:
        # Back onto the home Wi-Fi, so the page stays reachable there.
        feed()
        try:
            wifi.radio.connect(WIFI_SSID, WIFI_PASSWORD, timeout=15)
            setup["lan"] = str(wifi.radio.ipv4_address)
        except Exception as err:  # pylint: disable=broad-except
            print("setup: could not rejoin the saved Wi-Fi:", repr(err))
            setup["lan"] = None
            setup["view"] = "hotspot"
    if not setup["lan"]:
        wifi.radio.stop_station()  # also stops it retrying in the background
    setup["error"] = error
    setup["error_at"] = time.monotonic()
    show_lines(lines)
    setup["notice_until"] = time.monotonic() + 20


def try_join(values):
    """Join the network just entered. If that works, save it and restart; if
    not, save nothing and say why on the panel and on the page."""
    problem = ""
    if (
        setup["lan"]
        and wifi.radio.connected
        and values["ssid"] == WIFI_SSID
        and values["password"] == WIFI_PASSWORD
    ):
        print("setup: Wi-Fi unchanged and already joined")
    else:
        print("setup: trying the new Wi-Fi network")
        show("TRYING WIFI", values["ssid"], "PLEASE WAIT")
        feed()
        try:
            wifi.radio.connect(values["ssid"], values["password"], timeout=20)
            if wifi.radio.ipv4_address is None:
                problem = "no address"
        except Exception as err:  # pylint: disable=broad-except
            problem = str(err) or "failed"
    if problem:
        print("setup: could not join:", problem)
        not_found = "ssid" in problem.lower()
        setup_failed(
            (
                "Could not find the network “{}”. Check its name."
                if not_found
                else "Could not join “{}”. Check the password and try again."
            ).format(values["ssid"]),
            (
                ("COULD NOT JOIN", RED),
                (values["ssid"], TEXT_COLOUR),
                ("CHECK THE NAME" if not_found else "CHECK PASSWORD", TEXT_COLOUR),
                ("AND TRY AGAIN", TEXT_COLOUR),
            ),
        )
        return
    setup["wifi_ok"] = (values["ssid"], values["password"])
    # Everything else that was saved stays as it is: home, the view and the
    # choices made on the page.
    keep = dict(saved)
    keep["ssid"], keep["password"] = values["ssid"], values["password"]
    for key in ("trips", "address"):  # load_saved() refuses more than 1000 bytes
        if len(json.dumps(keep)) > 980:
            keep.pop(key, None)
    store_saved(keep)
    print("setup: joined, Wi-Fi saved, restarting")
    show("CONNECTED", "WIFI SAVED", "RESTARTING", GREEN)
    time.sleep(4)
    restart()


def setup_poll(server):
    """One pass of setup mode: serve the page, watch the buttons and timers."""
    feed()
    try:
        server.poll()
    except Exception as err:  # pylint: disable=broad-except
        # Only the kind of error: its text can hold what the phone sent.
        print("setup page error:", type(err).__name__)
    if setup["pending"]:
        values, setup["pending"] = setup["pending"], None
        time.sleep(1)  # let the "trying" page reach the phone first
        try_join(values)
    now = time.monotonic()
    if setup["notice_until"] and now > setup["notice_until"]:
        setup["notice_until"] = 0
        setup["screen"] = None  # the notice is over: draw the steps again
    down_pressed, up_tapped = read_buttons()[1:]
    if up_tapped and setup["lan"]:
        setup["view"] = "hotspot" if setup["view"] == "lan" else "lan"
        print("setup: panel now explains the", setup["view"], "way in")
    if not setup["notice_until"]:
        setup_screen(now)
    if WIFI_SSID:  # there is a saved network to go back to
        if down_pressed:
            print("setup: cancelled with the DOWN button")
            restart()
        if now > setup["deadline"]:
            print("setup: nobody used the page, restarting")
            restart()


def setup_mode(reason):
    """Run setup mode. Never returns: it ends by restarting the program."""
    curtain(lift=True)
    try:
        server = setup_start(reason)
    except Exception as err:  # pylint: disable=broad-except
        # Without this an error here would stop the program for good.
        print("setup mode failed to start:", repr(err))
        show("SETUP PROBLEM", "RESTARTING", "", RED)
        time.sleep(10)
        restart()
    while True:
        setup_poll(server)
        time.sleep(0.02)


def save_choices():
    """Remember the view, the airport and the choices under the views for
    the next start, with any colours apply_display() has put in `saved`.
    They are kept with the phone-saved settings, so erasing those forgets
    them too. Only for changes made by hand: each call writes the chip's
    flash, which wears out after many thousands of writes. True if saved."""
    saved["view"] = VIEW_NAMES[view]
    if AIRPORT:
        saved["airport"] = AIRPORT
    saved["cycle"] = CYCLE
    saved["auto"] = AUTO_MINUTES
    saved["sf"] = STEP_FLAG
    saved["sp"] = STEP_PLANE
    saved["tz"] = TIME_ZONE
    saved["as"] = AIRSPEED
    saved["ag"] = AGL
    saved["rt"] = ROUTE_SHOWN
    saved["pg"] = DETAILS_SHOWN
    saved["ta"] = TRIP_AUTO
    for key, value in (("lo", LOWEST), ("hi", HIGHEST), ("kd", KINDS), ("nt", NIGHT),
                       ("n1", NIGHT_FROM), ("n2", NIGHT_TO), ("is", STATION)):  # fmt: skip
        saved[key] = value
    if TRIPS_TEXT:
        saved["trips"] = TRIPS_TEXT
    else:
        saved.pop("trips", None)
    if len(json.dumps(saved)) > 900:  # load_saved() refuses more than 1000
        print("choices not saved: no room")
        return False
    try:
        store_saved(saved)
    except Exception as err:  # pylint: disable=broad-except
        print("choices not saved:", repr(err))
        return False
    return True


def next_view():
    """Move to the next view (a tap of UP)."""
    global view_since
    set_view(view + 1)
    view_since = time.monotonic()  # a change by hand: the count starts again
    print("view:", VIEW_NAMES[view])
    save_choices()


def whole_choice(text, choices, now):
    """A whole number sent from the page if it is one of `choices`, else `now`."""
    try:
        value = int(text)
    except (TypeError, ValueError):  # not sent, or not a number
        return now
    return value if value in choices else now


def apply_display(fields):
    """Act on the forms from the display's page: which view to show, which
    airport the airport view watches, the choices under the views, the
    colours, and "Reset to defaults". A field that is not in `fields` is left
    as it is: the page's script sometimes sends only the one that changed.
    New colours, and those "Reset to defaults" gives, are put on the panel
    at once (see use_colours())."""
    global AIRPORT, airport_poll, CYCLE, AUTO_MINUTES, STEP_FLAG, STEP_PLANE
    global view_since, poll_wanted, home_poll, TIME_ZONE, clock_due, AIRSPEED, DETAILS_SHOWN, AGL
    global ROUTE_SHOWN
    global TRIPS_TEXT, TRIP_AUTO, view
    global LOWEST, HIGHEST, KINDS, NIGHT, NIGHT_FROM, NIGHT_TO, STATION
    wake(60)  # someone is at the page: let them see what they change
    if "show" in fields:  # a tap on an aircraft: nothing to save, no other choice sent
        pick_aircraft(fields["show"])
        return
    web["note"] = ""
    go = None  # a view to change to, whatever the form says
    if fields.get("ta") in ("0", "1"):
        TRIP_AUTO = fields["ta"] == "1"
    if fields.get("trips") is not None:
        found, wrong = trips.parse(fields["trips"])
        text = trips.as_text(found)
        if wrong:
            web["note"] = wrong
        elif len(text) > 160:
            web["note"] = "That is more than the display can keep. Use shorter names."
        elif text != TRIPS_TEXT:
            if text:
                TRIPS_TEXT = text
                trips_load(text)
                trip["back"] = None
                go = "trip"  # just entered: show them
                print("trips:", len(trip_list), "to follow")
            else:
                trips_end()
    step = fields.get("update")
    if step == "check":
        update_check(force=True)
    elif step in ("install", "again"):
        if step == "again":
            updater.forget()  # the version that failed gets another go
        # Look once more first: the version the page offered may have been
        # found hours ago, and a newer one published since. The newest is
        # what gets installed. If the look fails, the one already known is.
        update_check(force=True)
        if update_new() and not update_blocked():
            # The install itself is left to track_flights(), which restarts
            # the program only once OpenSky may be asked again.
            update["wanted"] = True
            update["note"] = ""
    asked = fields.get("tz")
    if asked is not None and (zone_name(asked) != TIME_ZONE or (asked.strip() and not zone_name(asked))):
        # Look it up now: that shows whether there is such a zone, and the
        # clock is right from this moment on.
        zone = zone_name(asked)
        try:
            if asked.strip() and not zone:
                raise RuntimeError("lookup HTTP 400")  # this cannot be a name
            clock["offset"] = zone_offset(zone)
            clock_due = time.monotonic() + CLOCK_CHECK
            TIME_ZONE = zone
            print("time zone:", zone or "home's")
        except Exception as err:  # pylint: disable=broad-except
            print("time zone lookup failed:", repr(err))
            if "HTTP 400" in str(err):
                web["note"] = "No time zone with that name was found."
            else:
                web["note"] = "The time zone could not be looked up just now. Please try again."
    if fields.get("reset") == "1":
        # Forget the saved ones: what is left is settings.toml or the default.
        for key in ("cycle", "auto", "sf", "sp", "c1", "c2", "c3", "as", "pg", "ag", "rt",
                    "lo", "hi", "kd", "nt", "n1", "n2", "is"):  # fmt: skip
            saved.pop(key, None)
        LOWEST, HIGHEST, KINDS, NIGHT, NIGHT_FROM, NIGHT_TO, STATION = extra_choices()
        CYCLE, AUTO_MINUTES, STEP_FLAG, STEP_PLANE = view_choices()
        AIRSPEED = airspeed_choice()
        AGL = agl_choice()
        ROUTE_SHOWN = route_choice()
        DETAILS_SHOWN = details_choice()
        print("choices and colours back to their defaults")
    cycle = fields.get("cycle")
    if cycle in ("0", "1"):
        CYCLE = cycle == "1"
    if fields.get("as") in ("0", "1"):
        # On: the winds are fetched before the next poll, so airspeeds appear
        # within half a minute. Off: the next drawing is back to ground speed.
        AIRSPEED = fields["as"] == "1"
    if fields.get("ag") in ("0", "1") and AGL != (fields["ag"] == "1"):
        AGL = fields["ag"] == "1"
        poll_wanted = True  # the heights above the ground come with a poll
    AUTO_MINUTES = whole_choice(fields.get("auto"), AUTO_CHOICES, AUTO_MINUTES)
    STEP_FLAG = whole_choice(fields.get("sf"), STEP_CHOICES, STEP_FLAG)
    STEP_PLANE = whole_choice(fields.get("sp"), STEP_CHOICES, STEP_PLANE)
    # Shown from the next drawing on, which redraw() below does at once.
    DETAILS_SHOWN = whole_choice(fields.get("pg"), range(64), DETAILS_SHOWN)
    was = (LOWEST, HIGHEST, KINDS)
    low = whole_choice(fields.get("lo"), HEIGHT_CHOICES, LOWEST)
    high = whole_choice(fields.get("hi"), HEIGHT_CHOICES, HIGHEST)
    if low and high and low >= high:
        web["note"] = "Nothing can be above {:d} and below {:d} feet. The heights were not changed.".format(low, high)
    else:
        LOWEST, HIGHEST = low, high
    if fields.get("kd") == "0":
        web["note"] = "Choose at least one kind of aircraft."
    KINDS = whole_choice(fields.get("kd"), range(1, 16), KINDS)
    if was != (LOWEST, HIGHEST, KINDS) and home_poll is not None:
        # The last poll was made with the old filters, so ask again as soon as
        # OpenSky may be asked. What the old ones let through is sorted again
        # at once, so that a plane just filtered out does not stay up.
        left = [p for p in home_poll[1]
                if around.wanted(p, kinds.get(p["icao24"]), LOWEST, HIGHEST, KINDS)]  # fmt: skip
        same = left and left[0] is home_poll[1][0]
        home_poll = (home_poll[0], left, home_poll[2] if same else None)
        poll_wanted = True
    if fields.get("nt") in ("0", "1", "2"):
        NIGHT = int(fields["nt"])
    if fields.get("rt") in ("0", "1", "2"):
        ROUTE_SHOWN = int(fields["rt"])  # route_turn() writes it the new way at once
    NIGHT_FROM = whole_choice(fields.get("n1"), range(24), NIGHT_FROM)
    NIGHT_TO = whole_choice(fields.get("n2"), range(24), NIGHT_TO)
    if fields.get("is") in ("0", "1"):
        STATION = fields["is"] == "1"
    colours = colour_names(fields, chosen_colours())
    if colours != chosen_colours():
        for (key, _, _), name in zip(COLOUR_ROLES, colours):
            saved[key] = name
        print("colours chosen:", colours)
    if chosen_colours() != COLOURS_RUNNING:  # chosen, or put back by "Reset to defaults"
        # Not drawn here: the view is drawn again below in any case.
        use_colours(chosen_colours(), draw=False)
    view_since = time.monotonic()  # a choice by hand: the count starts again
    code = (fields.get("airport") or "").strip().upper()
    if code and (AIRPORT is None or code != AIRPORT["code"]):
        found = None
        if not code.isalpha() or len(code) not in (3, 4):
            web["note"] = "Airport codes are three letters, for example BWI."
        else:
            try:
                found = find_airport(code)
                if found is None:
                    web["note"] = "No airport with the code {} was found.".format(code)
            except Exception as err:  # pylint: disable=broad-except
                print("airport lookup failed:", repr(err))
                web["note"] = "The airport could not be looked up just now. Please try again."
        if found:
            AIRPORT = found
            airport_poll = None  # the last poll was of the old airport
            print("airport:", found["code"])
    name = go or fields.get("view")
    if name in VIEW_NAMES:
        set_view(VIEW_NAMES.index(name))
    elif view_up:
        redraw()
    print("view:", VIEW_NAMES[view])
    save_choices()
    if update["wanted"]:
        show("UPDATE", "STARTING", "SOON")
        poll_wanted = True  # so that wait_showing() returns as soon as it may
    web["seq"] += 1  # the page watches this to learn that its change is done


def apply_home(fields):
    """Act on the "Home" card of the display's page: a new home, or a new
    search distance. An address is looked up online first. Nothing restarts:
    what was fetched for the old place is thrown away, and the next poll,
    which is asked for at once, is of the new one."""
    global HOME_LAT, HOME_LON, RADIUS_KM, HOME_ADDRESS, HOME_SET
    global home_poll, poll_wanted, clock_due, kinds_due
    web["note"] = ""
    wake(60)  # someone is at the page: let them see what they change
    place, why = read_place(fields)
    lines = None
    if place is None:
        web["note"] = why
    else:
        lat, lon, address, radius = place
        if lat is None:  # an address: find where it is
            show("FINDING ADDRESS", "PLEASE WAIT", "")
            try:
                found = find_address(address)
                if found is None:
                    web["note"] = (
                        "That address was not found. Check it, or enter latitude"
                        " and longitude instead."
                    )
                else:
                    lat, lon = found[0], found[1]
                    lines = (found[2], found[3])  # the town it found, as a check
            except Exception as err:  # pylint: disable=broad-except
                print("address lookup failed:", repr(err))
                web["note"] = (
                    "The address lookup service did not answer. Try again, or"
                    " enter latitude and longitude instead."
                )
        if lat is not None:
            HOME_LAT, HOME_LON, RADIUS_KM, HOME_ADDRESS, HOME_SET = lat, lon, radius, address, True
            saved["lat"], saved["lon"], saved["radius"], saved["address"] = lat, lon, radius, address
            if not save_choices():
                saved["address"] = ""  # the long part; the position is what counts
                if not save_choices():
                    web["note"] = (
                        "Home is set, but the display could not save it and will"
                        " forget it when it restarts."
                    )
            # What was fetched for the old place no longer holds.
            home_poll, kinds_due = None, 0
            turn["icao"] = turn["pin"] = None
            weather["due"], weather["now"] = 0, None
            iss["search"], iss["next"], iss["again"] = None, None, 0
            if not TIME_ZONE:  # the clock goes by home's time zone
                clock_due = 0
            poll_wanted = True
            print("home set, looking", radius, "km around it")
            if lines is None:
                lines = ("{:.4f}".format(lat), "{:.4f}".format(lon))
            show_lines(
                (
                    ("HOME SET TO", GREEN),
                    (lines[0], FIGURE_COLOUR),
                    (lines[1], FIGURE_COLOUR),
                )
            )
    web["seq"] += 1  # the page watches this to learn that its change is done
    if lines is not None:
        for _ in range(40):  # leave it up long enough to read
            feed()
            time.sleep(0.1)
    elif view_up:
        redraw()
    else:
        poll_wanted = True  # the lookup's message is on the panel: draw over it


def home_wait():
    """The display is on the Wi-Fi but has not been told where it is: show
    how to open its page, where the "Home" card asks for it. Returns once
    that is done, and also after a minute or when the Wi-Fi is lost, so that
    the main loop can look after the connection."""
    address = str(wifi.radio.ipv4_address)
    curtain(lift=True)
    web["now"] = "Waiting to be told where home is"
    start = time.monotonic()
    shown = None
    while not HOME_SET and time.monotonic() - start < 60 and wifi.radio.connected:
        feed()
        web_tick()
        if read_buttons()[0]:
            setup_mode("UP button held")
        elapsed = time.monotonic() - start
        want = "qr" if elapsed % (QR_SECONDS + TEXT_SECONDS) < QR_SECONDS else "text"
        if want != shown:
            shown = want
            if want == "text" or not show_qr(
                "http://{}/".format(address),
                (("SCAN TO", HEAD_COLOUR), ("SET", TEXT_COLOUR), ("HOME", TEXT_COLOUR)),
            ):
                show_lines(
                    (
                        ("SET HOME: OPEN", HEAD_COLOUR),
                        (LOCAL_NAME.upper(), FIGURE_COLOUR),
                        (".LOCAL", FIGURE_COLOUR),
                        ("OR:", TEXT_COLOUR),
                        (address, FIGURE_COLOUR),
                    )
                )
        time.sleep(0.05)


def trial_passed():
    """A new version got as far as it can: it works. From here on the
    starter no longer watches over it (see updater.py)."""
    global on_trial
    if on_trial:
        on_trial = False
        if updater.confirm():
            print("update: version", SOFTWARE, "works; the old one is thrown away")


def pause(seconds, early=False):
    """Like time.sleep(), but the web page keeps answering, the animated view
    keeps moving and the buttons are watched: a tap of UP changes the view,
    holding UP starts setup mode, a press of DOWN shows the address. With
    `early` it ends as soon as an aircraft is tapped on the page, for
    wait_showing() to show it."""
    end = time.monotonic() + seconds
    while True:
        feed()
        web_tick()
        if early and turn["due"]:
            return
        up_held, down_pressed, up_tapped = read_buttons()
        if up_held:
            setup_mode("UP button held")
        if (down_pressed or up_tapped) and panel_tap():
            down_pressed = up_tapped = False
        if down_pressed:
            show_address()
        if up_tapped:
            next_view()
        station_think()
        moving = animate()
        route_turn()
        curtain()  # after everything that draws: at night it dims what was drawn
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.05 if moving else 0.1, remaining))


def wait_showing(seconds, asked):
    """Wait `seconds`, or less if the view on the panel is waiting for a poll
    and OpenSky was last asked (at time `asked`) long enough ago. Meanwhile
    the flag view's bottom line rotates through its pages (view_pages is
    empty in the other views, which look after themselves), and with CYCLE
    on the next aircraft gets its turn when the last one has had its time."""
    end = time.monotonic() + seconds
    i = 0
    while True:
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        if poll_wanted and (asked is None or time.monotonic() - asked >= MIN_POLL_GAP):
            return
        if not board_view.group.hidden:
            board_view.set_clock(clock_text())  # the minute may have changed
        trip_step()  # the trip view, if it is up, moves on
        if not quiet_view.group.hidden and quiet_clock():
            quiet_view.tick()
        if turn["due"]:
            show_chosen()  # an aircraft was tapped on the page
            i = 1
        elif turn_over(time.monotonic()):
            next_aircraft()  # this also puts up the first page of its bottom line
            i = 1
        elif view_pages:
            show_page(view_pages[i % len(view_pages)])
            i += 1
        wait = min(PAGE_SECONDS, remaining)
        left = turn["since"] + step_seconds() - time.monotonic()
        if cycling() and view_up and home_poll and len(home_poll[1]) > 1 and left > 0:
            # wake up when this aircraft's turn ends, which is not always on
            # a page boundary (5 seconds each, say)
            wait = min(wait, left)
        pause(wait, True)


def track_flights():
    """Normal operation: find the aircraft in range, show them, wait, repeat."""
    global poll_wanted, view, view_since
    # The first screen names the version: after an update it shows at a
    # glance that the new one is running.
    show("FLIGHT TRACKER", "VERSION {}".format(SOFTWARE) if SOFTWARE else "STARTING", "WIFI...")
    asked = None  # when OpenSky was last asked for aircraft
    failures = 0  # downloads that failed in a row
    join_failures = 0  # attempts to join the Wi-Fi that failed in a row

    while True:
        if update["wanted"]:
            # A new version to install (see apply_display()). The program
            # asks OpenSky as soon as it starts again, so first wait until
            # that is allowed.
            if asked is not None:
                pause(MIN_POLL_GAP - (time.monotonic() - asked))
            if update["wanted"]:
                update_install()  # restarts the chip, unless it could not be done
                update["wanted"] = False
                if view_up:
                    redraw()

        try:
            connect()
            join_failures = 0
        except Exception as err:  # pylint: disable=broad-except
            join_failures += 1
            print("wifi join failed:", repr(err))
            if join_failures >= JOIN_TRIES:
                setup_mode("could not join the saved Wi-Fi")
            show("WIFI PROBLEM", "RETRYING", "TRY {} OF {}".format(join_failures, JOIN_TRIES), RED)
            pause(JOIN_RETRY_SECONDS)
            continue

        try:  # online: make sure the display's own page is up
            start_web()
            announce_name()
        except Exception as err:  # pylint: disable=broad-except
            print("web page not started:", repr(err))

        if not HOME_SET:
            # Nothing to look for until the display knows where it is. Being
            # online with its page up is as far as a new version gets here.
            trial_passed()
            home_wait()
            continue

        # "Change view by itself": done here, just before the poll, so that
        # the poll fetches what the new view needs (the airport view asks
        # OpenSky about a different place) and the panel never has to show
        # "ONE MOMENT". The panel keeps the old view until the poll is drawn.
        # No save_choices() here, on purpose: it writes the chip's flash, and
        # a write every minute for years would wear it out. So the view that
        # comes back after a restart is the one last chosen by hand.
        now = time.monotonic()
        auto = auto_view_next(
            view, AUTO_MINUTES, view_since, now, AIRPORT is not None, bool(trip_list)
        )
        if auto is not None and not (view == TRIP_VIEW and trip["back"] is not None):
            view, view_since = auto, now
            print("view (by itself):", VIEW_NAMES[view])

        update_check()  # every six hours: is there a newer version? (Only looks.)

        # The flights being followed: forgotten when they are over, looked
        # for now and then while another view is up, and with TRIP_AUTO the
        # view goes to them when one takes off (and back when they are over).
        if trip_list:
            if trips_over(uptime()):
                trips_end()
            elif view != TRIP_VIEW:
                trips_look(uptime(), False)
                if trip["took_off"] and TRIP_AUTO:
                    trip["back"], view, view_since = view, TRIP_VIEW, now
                    print("view (by itself): trip")
            trip["took_off"] = False

        poll_wanted = False
        if view == TRIP_VIEW and not trip_list:
            redraw()  # says how to add flights
            web["now"] = "Trip view: no flights to follow yet"
            wait_showing(POLL_SECONDS, asked)
            continue
        if view in AIRPORT_VIEWS and AIRPORT is None:
            redraw()  # says how to choose an airport
            web["now"] = "Airport view: no airport chosen yet"
            wait_showing(POLL_SECONDS, asked)
            continue

        clock_check()  # for every time of day shown, and for the night
        station_check()
        if AIRSPEED:
            if view in AIRPORT_VIEWS:
                winds_check(AIRPORT["lat"], AIRPORT["lon"])
            else:
                winds_check(HOME_LAT, HOME_LON)
        flights = None  # stays None unless this poll is for the airport view
        try:
            asked = time.monotonic()
            if view == TRIP_VIEW:
                trips_look(uptime(), True)  # in place of the usual poll
            elif view in AIRPORT_VIEWS:
                flights = airport_traffic()
            else:
                planes = aircraft_in_range()
                if not planes and view != RADAR_VIEW:
                    weather_check()  # for the quiet-sky screen
            failures = 0
        except RateLimited as err:
            try:
                wait = min(int(str(err)), 900)
            except ValueError:
                wait = 300
            print("OpenSky rate limit, waiting", wait, "s")
            show("RATE LIMITED", "OPENSKY", "WAIT {}s".format(wait), RED)
            pause(wait)
            continue
        except Exception as err:  # pylint: disable=broad-except
            failures += 1
            print("fetch failed:", repr(err))
            show("NET ERROR", "RETRYING", "TRY {} OF 5".format(failures), RED)
            if failures >= 5:
                supervisor.reload()
            pause(10)
            continue

        trial_passed()  # it got as far as fetching aircraft

        if view == TRIP_VIEW:
            draw_trip()
            log = "trip: " + " | ".join(t["text"] for t in trips_state())
            print(log)
            web["now"] = log[:200]
            wait_showing(POLL_SECONDS, asked)
            gc.collect()
            continue

        if flights is not None:
            coming = sum(1 for f in flights if f["arriving"])
            log = "{}: {} arriving, {} departing".format(
                AIRPORT["code"], coming, len(flights) - coming
            )
            print(log, "|", " ".join(f["callsign"] or f["icao24"] for f in flights[:4]))
            web["now"] = log
            draw_airport(AIRPORT["code"], flights)
            wait_showing(POLL_SECONDS, asked)
            gc.collect()
            continue

        # What is known about the nearest one. When the aircraft take turns,
        # draw_view() looks up only the one whose turn it is.
        info = details(planes[0]) if planes and not cycling() else None
        draw_view(planes, info)
        if not planes:
            print("no aircraft in range")
            web["now"] = "No aircraft {}within {} km".format(
                "of the chosen kind " if LOWEST or HIGHEST or KINDS != around.ALL_KINDS else "",
                radius_text(),
            )
        else:
            plane, info = planes[turn["index"]], turn["info"]  # the one on the panel
            log = "{} {} {:.1f}mi {} | {}".format(
                plane["callsign"] or plane["icao24"],
                info["route"],
                plane["dist_mi"],
                compass(plane["bearing"]),
                # the trip pages only where they are shown: the route lookup they need
                # is only for the aircraft the flag or plane view describes
                " / ".join(
                    page_words(p)
                    for p in flight_pages(plane, info, view in (FLAG_VIEW, PLANE_VIEW))
                ),
            )
            for letter, glyph in WIDE.items():
                log = log.replace(glyph, letter)  # plain letters for the console
            print(log, "|", len(planes), "in range")
            web["now"] = log

        wait_showing(POLL_SECONDS, asked)
        gc.collect()


# --------------------------------------------------------------------- main
print("last restart was caused by:", str(microcontroller.cpu.reset_reason).split(".")[-1])
if microcontroller.watchdog.mode is None:
    # Not when it is already running: the starter (code.txt) starts it for a
    # newly installed version, and setting a running one up again is an
    # error on this chip ("Invalid argument"), which stopped version 2.
    microcontroller.watchdog.timeout = WATCHDOG_SECONDS
    microcontroller.watchdog.mode = WatchDogMode.RESET
feed()
try:
    # The radio keeps its state when the program restarts (supervisor.reload),
    # so a hotspot left over from setup mode would stay on the air. Outside
    # setup mode it must be off: otherwise phones that remember it keep
    # joining it.
    if wifi.radio.ap_active:
        wifi.radio.stop_ap()
    erase_if_both_held()
    if not WIFI_SSID:
        setup_mode("no Wi-Fi saved")
    track_flights()
except Exception as err:  # pylint: disable=broad-except
    # Something went wrong that nothing above expected. Left alone, the
    # program would stop here with the error text on the panel until the
    # watchdog reset the chip. Instead: say so, wait (so a fault that keeps
    # repeating cannot make the display ask OpenSky too often), then restart
    # from scratch. Ctrl-C is not an Exception, so it still stops the program.
    traceback.print_exception(err)
    show("PROBLEM", "RESTARTING IN", "30 SECONDS", RED)
    for _ in range(30):
        feed()
        time.sleep(1)
    microcontroller.reset()
