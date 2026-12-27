# Where a flight is on its way: the sums shared by the passing-aircraft
# "trip progress" pages and by the trip view (following flights by number).
#
# Positions are (latitude, longitude) pairs in degrees. Distances are in
# statute miles along the earth's surface (a "great circle"), which is the
# way airliners fly, near enough.

import math

EARTH_MILES = 3958.8


def miles(a, b):
    """How far it is from `a` to `b` over the earth's surface."""
    lat1, lon1, lat2, lon2 = (math.radians(v) for v in (a[0], a[1], b[0], b[1]))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_MILES * math.asin(min(1.0, math.sqrt(h)))


def along(start, end, here):
    """How far along the way from `start` to `end` an aircraft at `here` is:
    (the part flown from 0 to 1, miles to go, miles in all).

    None if `here` does not fit that journey: the aircraft is then on some
    other one, and the route that was looked up for it is wrong (they often
    are: the lists go by flight number, and numbers are reused). Fitting
    means the way round by `here` is not much longer than the straight way.
    A flight may wander a quarter of the distance and 60 miles on top (for
    weather, and the turns after take-off and before landing)."""
    whole = miles(start, end)
    if whole < 30:  # too short to say anything useful
        return None
    done, to_go = miles(start, here), miles(here, end)
    if done + to_go > whole * 1.25 + 60:
        return None
    return done / max(done + to_go, 1.0), to_go, whole


def bearing(a, b):
    """The compass direction from `a` to `b`, in degrees clockwise from north."""
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    turn = math.radians(b[1] - a[1])
    east = math.sin(turn) * math.cos(lat2)
    north = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(turn)
    return math.degrees(math.atan2(east, north)) % 360


def heads_for(start, end, here, track):
    """Which way an aircraft at `here`, flying toward `track` degrees, is
    going between two airports: True from `start` to `end`, False the other
    way, None if that cannot be told. It cannot be told without a track,
    within 40 miles of either airport (aircraft turn every way there to line
    up with a runway), or when the aircraft is flying across the line
    between the two rather than along it."""
    if track is None or miles(start, here) < 40 or miles(here, end) < 40:
        return None
    to_end = abs((track - bearing(here, end) + 180) % 360 - 180)
    to_start = abs((track - bearing(here, start) + 180) % 360 - 180)
    if abs(to_end - to_start) < 60:
        return None
    return to_end < to_start


def minutes_left(to_go, speed_mph):
    """About how many minutes until an aircraft with `to_go` miles left
    lands, at its speed over the ground now. The last part is flown slower
    (descent and approach), which adds up to eight minutes."""
    speed = speed_mph if speed_mph and speed_mph > 120 else 450
    return to_go / speed * 60 + min(8.0, to_go / 15)


def moved(here, track, speed_mph, seconds):
    """Where an aircraft at `here` is `seconds` later if it keeps going the
    way it was (`track` in degrees) at the same speed. Used to move it along
    between two sightings."""
    step = speed_mph * seconds / 3600 / EARTH_MILES  # as an angle at the earth's centre
    lat1, lon1, way = math.radians(here[0]), math.radians(here[1]), math.radians(track)
    lat2 = math.asin(
        math.sin(lat1) * math.cos(step) + math.cos(lat1) * math.sin(step) * math.cos(way)
    )
    lon2 = lon1 + math.atan2(
        math.sin(way) * math.sin(step) * math.cos(lat1),
        math.cos(step) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), (math.degrees(lon2) + 540) % 360 - 180


# ---------------------------------------------------------------- following
# The trip view follows flights by their numbers. A "trip" is one traveller:
# a name and the flights they take, in order (the "legs"). What is typed on
# the display's page looks like
#
#     Aaron: AA1387 AA302; Mom: DL7
#
# and is kept as "AARON:AA1387+AA302;MOM:DL7".
#
# A ticket says "AA3426", but the aircraft broadcasts a callsign made of the
# code of whoever actually flies it and the same number: "AAL3426" if that is
# American itself, "ENY3426" if it is Envoy flying for American. OPERATORS
# lists, for each airline code on a ticket, the callsign prefixes to try.
OPERATORS = {
    "AA": ("AAL", "ENY", "JIA", "PDT", "RPA", "SKW"),
    "UA": ("UAL", "SKW", "RPA", "ASH", "GJS", "UCA"),
    "DL": ("DAL", "EDV", "SKW", "RPA"),
    "AS": ("ASA", "QXE", "SKW"),
    "AC": ("ACA", "JZA", "ROU"),
    "WN": ("SWA",), "B6": ("JBU",), "NK": ("NKS",), "F9": ("FFT",), "G4": ("AAY",),
    "HA": ("HAL",), "SY": ("SCX",), "MX": ("MXY",), "XP": ("VXP",), "WS": ("WJA",),
    "BA": ("BAW",), "LH": ("DLH",), "AF": ("AFR",), "KL": ("KLM",), "EI": ("EIN",),
    "VS": ("VIR",), "IB": ("IBE",), "AM": ("AMX",), "EK": ("UAE",), "QR": ("QTR",),
    "TK": ("THY",), "NH": ("ANA",), "JL": ("JAL",), "KE": ("KAL",), "LX": ("SWR",),
    "SK": ("SAS",), "TP": ("TAP",), "AV": ("AVA",), "CM": ("CMP",), "Y4": ("VOI",),
    "QF": ("QFA",), "AI": ("AIC",), "ET": ("ETH",), "OS": ("AUA",), "FI": ("ICE",),
}  # fmt: skip
MAX_TRIPS, MAX_LEGS, MAX_NAME = 4, 4, 8
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
DIGITS = "0123456789"


def callsigns(flight):
    """The callsigns a flight might broadcast, likeliest first. `flight` is a
    ticket number ("AA1387") or already a callsign ("AAL1387"). [] if it is
    neither. For an airline not in OPERATORS the list is empty too: code.py
    then asks a lookup service what that airline's callsigns start with."""
    if len(flight) >= 4 and all(ch in LETTERS for ch in flight[:3]) and flight[3] in DIGITS:
        return [flight]
    number = flight[2:]
    if flight_ok(flight) and flight[:2] in OPERATORS:
        return [prefix + number for prefix in OPERATORS[flight[:2]]]
    return []


def flight_ok(flight):
    """True if `flight` looks like a ticket number (two characters, at least
    one a letter, then up to four digits) or a callsign (three letters, up to
    four digits, perhaps a letter)."""
    n = len(flight)
    if 4 <= n <= 8 and all(ch in LETTERS for ch in flight[:3]):
        rest = flight[3:]
        if rest[-1] in LETTERS:
            rest = rest[:-1]
        return 1 <= len(rest) <= 4 and all(ch in DIGITS for ch in rest)
    if 3 <= n <= 6 and all(ch in LETTERS + DIGITS for ch in flight[:2]):
        if any(ch in LETTERS for ch in flight[:2]):
            return all(ch in DIGITS for ch in flight[2:])
    return False


def parse(text):
    """What was typed, as (trips, error). Each trip is {"name", "flights"}.
    Travellers are divided by ";" or a new line; a name ends with ":"; the
    flights may be divided by spaces, commas, "+" or ">". "AA 1387" is one
    flight. On an error the trips are [] and the error says what to fix."""
    found = []
    for part in text.replace("\r", "\n").replace("\n", ";").split(";"):
        part = part.strip()
        if not part:
            continue
        name, colon, rest = part.rpartition(":")
        if not colon:
            name, rest = "", part
        name = "".join(ch for ch in name.upper() if ch in LETTERS + DIGITS + " -")[:MAX_NAME].strip()
        words = "".join(ch if ch in LETTERS + DIGITS else " " for ch in rest.upper()).split()
        flights = []
        for word in words:
            if flights and all(ch in DIGITS for ch in word) and not flight_ok(flights[-1]):
                flights[-1] += word  # "AA 1387"
            else:
                flights.append(word)
        for flight in flights:
            if not flight_ok(flight):
                return [], '"{}" does not look like a flight number. Use the form AA1387.'.format(flight)
        if not flights:
            return [], "No flight number after {}.".format(name or "the colon")
        if len(flights) > MAX_LEGS:
            return [], "At most {} flights for each traveller.".format(MAX_LEGS)
        found.append({"name": name, "flights": flights})
    if len(found) > MAX_TRIPS:
        return [], "At most {} travellers at a time.".format(MAX_TRIPS)
    return found, ""


def as_text(found):
    """The trips as one short line: what is saved, and what a link carries."""
    return ";".join(
        (t["name"] + ":" if t["name"] else "") + "+".join(t["flights"]) for t in found
    )


# Where a leg stands:
WAITING = "waiting"  # not seen in the air yet
FLYING = "flying"  # seen in the air, and still being seen
LOST = "lost"  # was flying, has not been seen for a while (no receivers below it)
LANDED = "landed"
MISSES = 3  # looks in a row without a sighting before a flying leg counts as lost


def new_leg(flight):
    """A leg nothing is known about yet. Times are in whole seconds on any
    clock that does not go backwards (code.py uses seconds since it started)."""
    return {
        "flight": flight,
        "calls": callsigns(flight),  # the callsigns still in the running
        "call": "",  # the one it was found under
        "hex": "",  # the aircraft's own radio address, once found
        "start": None,  # (code, place, lat, lon) of where it leaves from
        "end": None,  # and of where it lands
        "state": WAITING,
        "pos": None, "mph": None, "track": None, "alt": None,  # at the last sighting
        "seen": None,  # when that was
        "misses": 0,
        "landed": None,  # when it landed
        "sure": True,  # False if the landing was not seen, only worked out
        "over": "",  # the place it was last found to be over
        "over_at": None,  # where it was when that was looked up
    }  # fmt: skip


def sighting(leg, now, pos, alt_ft, mph, track, on_ground):
    """Take in one sighting of a leg's aircraft."""
    leg["misses"] = 0
    if on_ground:
        near_end = leg["end"] is not None and miles(pos, leg["end"][2:4]) < 12
        if leg["state"] in (FLYING, LOST) or (near_end and leg["state"] == WAITING and leg["seen"]):
            leg["state"], leg["landed"], leg["sure"] = LANDED, now, True
        leg["pos"], leg["mph"], leg["alt"] = pos, 0, alt_ft
        if leg["state"] == LANDED:
            return
        # on the ground before it leaves: remembered, but it is still waiting
        leg["seen"] = None
        return
    if leg["state"] == LANDED:
        return  # a later flight of the same aircraft is not this leg
    leg["state"] = FLYING
    leg["pos"], leg["alt"], leg["mph"], leg["seen"] = pos, alt_ft, mph, now
    if track is not None:
        leg["track"] = track


def missed(leg, now):
    """A look that did not find a leg's aircraft. A flying leg becomes lost
    after MISSES of them, or landed if it was last seen low and close to
    where it was going."""
    leg["misses"] += 1
    if leg["state"] != FLYING or leg["misses"] < MISSES:
        return
    leg["state"] = LOST
    if leg["end"] is not None and leg["pos"] is not None:
        left = miles(leg["pos"], leg["end"][2:4])
        if left < 15 or (left < 40 and (leg["alt"] or 99999) < 6000):
            leg["state"], leg["sure"] = LANDED, False
            leg["landed"] = leg["seen"] + int(minutes_left(left, leg["mph"]) * 60)


def where(leg, now):
    """Where the leg's aircraft is now, as far as can be told: its last
    sighting carried on at the same speed and heading, but never past where
    it is going. None if it has never been seen."""
    if leg["pos"] is None:
        return None
    if leg["state"] not in (FLYING, LOST) or not leg["mph"] or leg["track"] is None:
        return leg["pos"]
    gone = leg["mph"] * (now - leg["seen"]) / 3600
    if leg["end"] is not None:
        left = miles(leg["pos"], leg["end"][2:4])
        if gone >= left:
            return leg["end"][2:4]
        if now - leg["seen"] > 180:
            # long unseen: along the straight way to where it is going, not
            # along a heading that was only right for a moment
            part = gone / max(left, 1.0)
            return (
                leg["pos"][0] + (leg["end"][2] - leg["pos"][0]) * part,
                leg["pos"][1] + (leg["end"][3] - leg["pos"][1]) * part,
            )
    return moved(leg["pos"], leg["track"], leg["mph"], now - leg["seen"])


def progress(leg, now):
    """(part flown, miles to go, miles in all) for a leg whose two ends are
    known and which has been seen, else None. A waiting leg is at 0, a landed
    one at 1."""
    if leg["start"] is None or leg["end"] is None:
        return None
    a, b = leg["start"][2:4], leg["end"][2:4]
    whole = miles(a, b)
    if leg["state"] == LANDED:
        return 1.0, 0.0, whole
    here = where(leg, now)
    if leg["state"] == WAITING or here is None:
        return 0.0, whole, whole
    to_go = miles(here, b)
    done = miles(a, here)
    return done / max(done + to_go, 1.0), to_go, whole


def settle(leg, now):
    """A lost leg that should have landed twenty minutes ago by its last
    known speed is taken to have landed. Returns True if that happened."""
    if leg["state"] != LOST or leg["end"] is None or leg["pos"] is None:
        return False
    due = leg["seen"] + int(minutes_left(miles(leg["pos"], leg["end"][2:4]), leg["mph"]) * 60)
    if now > due + 20 * 60:
        leg["state"], leg["landed"], leg["sure"] = LANDED, due, False
        return True
    return False


def current(legs):
    """The leg of a trip that matters now: the first one that has not
    landed, or the last one if they all have."""
    for leg in legs:
        if leg["state"] != LANDED:
            return leg
    return legs[-1]


SEAS = (  # (name, south, north, west, east), the first that fits is used
    ("GULF OF MEXICO", 18, 30.5, -98, -81),
    ("CARIBBEAN", 9, 22, -88, -60),
    ("HUDSON BAY", 51, 65, -95, -77),
    ("MEDITERRANEAN", 30, 46, -6, 36),
    ("ATLANTIC", -60, 70, -80, -5),
    ("PACIFIC", -60, 66, -180, -110),
    ("PACIFIC", -60, 66, 120, 180),
    ("INDIAN OCEAN", -60, 25, 40, 120),
)


def sea(pos):
    """A name for the water under `pos`, for when no land is found there."""
    for name, south, north, west, east in SEAS:
        if south <= pos[0] <= north and west <= pos[1] <= east:
            return name
    return "WATER"


def hours(minutes):
    """A length of time as the panel writes it: "45M", "1H12M"."""
    minutes = int(minutes + 0.5)
    if minutes < 60:
        return "{}M".format(max(minutes, 1))
    return "{}H{:02d}M".format(minutes // 60, minutes % 60)


def card(name, legs, now, clock, caps, arrow="-"):
    """What the trip view shows for one traveller, as a dict of ready texts:
    name, flight, route ("LAX→JFK"), legs ("2/2", or "" for a single
    flight), part (how far along, 0 to 1, or None for no bar), mid (the
    texts the fourth row takes turns with) and last (the fifth row).

    `clock(seconds)` gives the time of day that many seconds from now as the
    panel writes it, or "" if the display does not know the time; `caps`
    turns a place name into capitals the panel has."""
    leg = current(legs)
    out = {"name": name or leg["flight"], "flight": leg["flight"] if name else "", "route": "",
           "legs": "", "part": None, "mid": [], "last": "", "state": leg["state"]}  # fmt: skip
    if len(legs) > 1:
        out["legs"] = "{}/{}".format(legs.index(leg) + 1, len(legs))
    if leg["start"] and leg["end"]:
        out["route"] = leg["start"][0] + arrow + leg["end"][0]
    going = progress(leg, now)
    if leg["state"] == WAITING:
        before = legs[legs.index(leg) - 1] if legs.index(leg) else None
        if before is not None and before["end"]:
            out["mid"] = ["NOW AT " + before["end"][0]]
            out["last"] = "NEXT " + leg["flight"]
        elif leg["calls"] or leg["call"]:
            out["mid"], out["last"] = ["WAITING FOR"], "TAKE-OFF"
        else:
            out["mid"], out["last"] = ["NOT IN THE LISTS"], "CHECK " + leg["flight"]
        if going:
            out["part"] = 0.0
    elif leg["state"] == LANDED:
        at = clock(leg["landed"] - now) if leg["landed"] is not None else ""
        out["mid"] = [("LANDED " if leg["sure"] else "LANDED ~") + at if at else "LANDED"]
        out["last"] = caps(leg["end"][1] or leg["end"][0])[:16] if leg["end"] else ""
        out["part"] = 1.0 if going else None
    else:
        if leg["state"] == LOST:
            out["mid"].append("OUT OF RANGE")
        elif leg["over"]:
            over = caps(leg["over"])
            out["mid"].append(("OVER " + over) if len(over) <= 11 else over[:16])
        if going:
            out["part"] = going[0]
            out["mid"].append("{} MI TO GO".format(int(going[1] + 0.5)))
            left = minutes_left(going[1], leg["mph"])
            at = clock(int(left * 60))
            out["last"] = ("LANDS " + at) if at else ("LANDS IN " + hours(left))
        else:
            if leg["alt"]:
                out["mid"].append("AT {} FT".format(int(leg["alt"])))
            out["last"] = "IN THE AIR"
        if not out["mid"]:
            out["mid"] = ["IN THE AIR"]
    return out
