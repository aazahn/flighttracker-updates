# What the flight display knows about the world around home, besides where the
# aircraft are: the date, the weather in words, whether it is night for the
# panel, what kind of aircraft a flight is, and which aircraft the filters on
# the display's page let through.
#
# Only sums and words: nothing here talks to the internet or the panel, so all
# of it can be checked on a computer (tools/sim/around_test.py).

# ---- the date
DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def date(local):
    """(year, month, day, weekday) for a time in whole seconds since 1970,
    already moved to the local time zone. Monday is 0. Days are counted in
    years that begin in March, which puts the leap day at the very end."""
    days = local // 86400
    weekday = (days + 3) % 7  # 1 January 1970 was a Thursday
    days += 719468  # from 1 March of the year 0
    era = days // 146097  # 400 years, after which the calendar repeats
    left = days - era * 146097
    year = (left - left // 1460 + left // 36524 - left // 146096) // 365
    left -= 365 * year + year // 4 - year // 100
    month = (5 * left + 2) // 153
    day = left - (153 * month + 2) // 5 + 1
    month = month + 3 if month < 10 else month - 9
    return year + era * 400 + (1 if month < 3 else 0), month, day, weekday


def date_text(local):
    """Like "THU DEC 17"."""
    _, month, day, weekday = date(local)
    return "{} {} {}".format(DAYS[weekday], MONTHS[month - 1], day)


def hour_text(hour):
    """An hour of the day as the page offers it: "10 PM"."""
    return "{} {}".format((hour + 11) % 12 + 1, "PM" if hour >= 12 else "AM")


def time_text(local):
    """A time of day in full, for the page: "6:42 PM"."""
    hour = local // 3600 % 24
    return "{}:{:02d} {}".format((hour + 11) % 12 + 1, local // 60 % 60, "PM" if hour >= 12 else "AM")


def is_night(local, first, last):
    """True from the hour `first` until the hour `last`, which may be on the
    next day (22 until 7). The same hour twice means never."""
    hour = local // 3600 % 24
    if first <= last:
        return first <= hour < last
    return hour >= first or hour < last


# ---- the weather
# The weather service gives the sky as one of the numbers of the World
# Meteorological Organization. Each is put as words of at most 12 letters (what
# fits beside the picture) and one of the pictures in layout_quiet.py.
SKIES = (
    ((0,), "CLEAR", "sun"), ((1,), "MOSTLY CLEAR", "sun"), ((2,), "SOME CLOUDS", "part"),
    ((3,), "OVERCAST", "cloud"), ((45, 48), "FOG", "fog"), ((51, 53, 55), "DRIZZLE", "rain"),
    ((56, 57, 66, 67), "ICY RAIN", "rain"), ((61,), "LIGHT RAIN", "rain"), ((63,), "RAIN", "rain"),
    ((65, 82), "HEAVY RAIN", "rain"), ((71,), "LIGHT SNOW", "snow"), ((73, 77), "SNOW", "snow"),
    ((75,), "HEAVY SNOW", "snow"), ((80, 81), "SHOWERS", "rain"), ((85, 86), "SNOW SHOWERS", "snow"),
    ((95,), "THUNDER", "storm"), ((96, 99), "HAIL STORM", "storm"),
)  # fmt: skip


def weather(found):
    """The weather service's answer as a dict of what the panel shows, or
    None if the temperature or the sky is missing. Temperatures are whole
    degrees Fahrenheit; high and low are today's."""

    def whole(value):
        # Half a degree up or down: int() alone would cut towards zero.
        return None if value is None else int(value + 0.5) if value >= 0 else -int(0.5 - value)

    now, day = found.get("current") or {}, found.get("daily") or {}
    temp, code = now.get("temperature_2m"), now.get("weather_code")
    if temp is None or code is None:
        return None
    words, picture = "", "cloud"
    for codes, text, name in SKIES:
        if code in codes:
            words, picture = text, name
    if picture == "sun" and not now.get("is_day", 1):
        picture = "moon"
    return {
        "temp": whole(temp),
        "words": words,
        "picture": picture,
        "cloudy": code >= 3,  # overcast, fog or anything falling: no stars to be seen
        "wind": whole(now.get("wind_speed_10m")),
        "from": now.get("wind_direction_10m"),
        "high": whole((day.get("temperature_2m_max") or (None,))[0]),
        "low": whole((day.get("temperature_2m_min") or (None,))[0]),
    }


# ---- which aircraft to show
# Four kinds, each a bit, so that a choice of them is one number.
AIRLINE, PRIVATE, HELICOPTER, OTHER = 1, 2, 4, 8
KIND_NAMES = (
    "Airline and cargo flights", "Private and business planes", "Helicopters",
    "Everything else (military, police, unknown)",
)  # fmt: skip
ALL_KINDS = 15
# Companies that fly business jets under callsigns that look like an airline's:
# NetJets, Flexjet, Wheels Up, VistaJet, Jet Linx, XO, PlaneSense and others.
BUSINESS = ("EJA", "LXJ", "WUP", "VJT", "JTL", "XOJ", "CNS", "TWY", "EJM", "GAJ")

# And of the American forces: Reach, Convoy, Priority Air Transport, Special Air Mission.
MILITARY = ("RCH", "CNV", "PAT", "SAM")


def kind(callsign, category=None):
    """Which kind an aircraft is. `category` is what it says about itself, if
    that is known: "A7" is a helicopter, "A1" a light aircraft and "A2" a
    small one, "A3" and up the larger ones. An airline flight is told by its
    callsign, three letters and then a number, as regional jets report the
    same category as business jets."""
    if category == "A7":
        return HELICOPTER
    letters, rest = callsign[:3], callsign[3:4]
    if len(letters) == 3 and letters.isalpha() and rest.isdigit():
        if letters in MILITARY:
            return OTHER
        return PRIVATE if letters in BUSINESS or category == "A1" else AIRLINE
    # An American registration: N and a number. Other countries put a letter
    # or two and a dash first, and leave the dash out of the callsign.
    if category in ("A1", "A2") or (callsign[:1] == "N" and callsign[1:2].isdigit()):
        return PRIVATE
    return OTHER


def wanted(plane, category, low, high, kinds):
    """True if the filters let an aircraft through: at least `low` feet up,
    at most `high` (0 means no limit), and of a kind in `kinds`. One that
    does not say how high it is, is not held back for that."""
    alt = plane["alt_ft"]
    if alt is not None and ((low and alt < low) or (high and alt > high)):
        return False
    return kinds == ALL_KINDS or bool(kind(plane["callsign"], category) & kinds)
