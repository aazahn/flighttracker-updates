# When the International Space Station can be seen from home.
#
# The station is easy to see with the naked eye: a bright, steady star that
# crosses the sky in a few minutes. It can only be seen when three things are
# true at once: it is well above the horizon, the sun is shining on it, and
# the sky at home is dark (the sun at least 6 degrees below the horizon, the
# end of "civil twilight"). That happens a few times a week, for a few
# minutes each time, around dusk and dawn.
#
# Where the station is comes from its "two-line elements": two 69-character
# lines, published several times a day, that describe its orbit at one
# moment (the "epoch"). From them this module works out where it is at any
# time within a few days of that moment. The method is a cut-down copy of
# SGP4, the standard way to use such elements: the orbit is an ellipse whose
# plane slowly turns because the earth is not quite round (it bulges at the
# equator), and whose period slowly shortens because of the thin air the
# station flies through. Over two days the result stays within a few
# kilometers of full SGP4, which is far closer than anyone can see.
#
# A note on numbers. CircuitPython on this chip keeps floating-point numbers
# in 30 bits, which gives only about six and a half significant digits. A
# unix time (1,780,000,000 or so) held as a float would be wrong by minutes,
# and an angle that has grown by 46 turns in three days would be wrong by
# degrees. So times are always whole numbers (integers, which have no size
# limit), and the angles that keep growing are added up as whole numbers of
# millionths of a degree and brought back into one turn before they become
# floats. Only small, bounded quantities are ever floats.
#
# Positions are in kilometers, measured from the earth's center, with the z
# axis through the north pole. "Inertial" axes stay fixed against the stars;
# "earth" axes turn with the earth, with x through longitude 0.

import math

ISS = "25544"  # the station's catalog number, on both lines
DIGITS = "0123456789"

# The earth as the elements are worked out for it (the "WGS72" model).
EARTH_KM = 6378.135  # equator radius
XKE = 0.0743669161  # square root of earth's gravity constant, in earth radii^1.5 a minute
J2 = 0.001082616  # how much the earth bulges at the equator
J3 = -0.00000253881  # how much more it bulges south than north (pear shape)
J4 = -0.00000165597

# The earth as maps use it (WGS84), for where home is.
MAP_KM = 6378.137
MAP_E2 = 0.00669437999  # the square of the ellipse's eccentricity

MICRO = 1000000  # big angles are kept as whole millionths of a degree
TURN = 360 * MICRO
DAY_MS = 86400000
J2000 = 946728000  # noon on 1 January 2000 (UTC), as a unix time: the start for star time

# What counts as seeing it.
LOW = 10.0  # degrees above the horizon, at least
HIGH = 20.0  # and it must climb at least this high while it can be seen
DUSK = -6.0  # the sun at least this far below the horizon at home
SHORTEST = 60  # seconds it must stay in view

# How the search moves along.
STEP = 20  # seconds between looks while it might be in view
BACK = 600  # start this long before now, to catch a pass already under way
SUN_RATE = 0.0043  # the sun's height changes at most this many degrees a second
MARGIN = 1.0  # degrees of slack in the "too far away" test


# ---------------------------------------------------------------- the lines


def _checksum_ok(line):
    """True if the last character of a line is its check digit: the sum of
    all its digits, with each minus sign counting as 1, ignoring the tens."""
    total = 0
    for ch in line[:68]:
        if ch in DIGITS:
            total += ord(ch) - 48
        elif ch == "-":
            total += 1
    return line[68] in DIGITS and total % 10 == ord(line[68]) - 48


def _fixed(text, places):
    """A decimal number such as " 51.6312" or "-.00004312" as a whole number
    of units of 10 to the -`places` (so "51.6312" with 4 places is 516312).
    None if it is not a plain decimal with at most that many decimals."""
    text = text.strip()
    sign = 1
    if text[:1] in ("-", "+"):
        if text[0] == "-":
            sign = -1
        text = text[1:]
    parts = text.split(".")
    if len(parts) > 2:
        return None
    whole, part = parts[0], parts[1] if len(parts) == 2 else ""
    digits = whole + part
    if not digits or len(part) > places or not all(ch in DIGITS for ch in digits):
        return None
    return sign * int((whole or "0") + part + "0" * (places - len(part)))


def _days(year):
    """Days from 1 January 1970 to 1 January of `year` (leap years included)."""
    y = year - 1
    return 365 * (year - 1970) + y // 4 - y // 100 + y // 400 - 477


def parse(line1, line2):
    """The orbit described by the station's two-line elements, or None if
    the lines are not well-formed elements for the station (wrong length,
    wrong line numbers, another satellite, a check digit that does not add
    up, a field that is not a number). Never raises on bad text.

    The orbit is a dict. Its angles that will grow ("mean anomaly", how far
    round the orbit it is; "perigee", where on the orbit it comes lowest;
    "node", where it crosses the equator going north) are whole millionths
    of a degree, and its epoch is in whole milliseconds since 1970; the
    rest are floats worked out once here."""
    try:
        return _parse(line1.rstrip(), line2.rstrip())
    except Exception:  # anything odd in text from the network is just "no orbit"
        return None


def _parse(a, b):
    if len(a) != 69 or len(b) != 69 or a[:2] != "1 " or b[:2] != "2 ":
        return None
    if a[2:7] != ISS or b[2:7] != ISS or not (_checksum_ok(a) and _checksum_ok(b)):
        return None
    year = _fixed(a[18:20], 0)
    day = _fixed(a[20:32], 8)  # day of the year, 1.0 being the first midnight
    drag = _fixed(a[33:43], 8)  # half the rate the orbits a day grow, per day
    tilt = _fixed(b[8:16], 4)  # inclination: the orbit's tilt to the equator
    node = _fixed(b[17:25], 4)
    ecc = _fixed("." + b[26:33], 7) if b[26] in DIGITS else None
    perigee = _fixed(b[34:42], 4)
    anomaly = _fixed(b[43:51], 4)
    motion = _fixed(b[52:63], 8)  # orbits a day
    if None in (year, day, drag, tilt, node, ecc, perigee, anomaly, motion):
        return None
    if year < 0 or day < 100000000 or motion < 100000000 or tilt > 1800000 or ecc >= 9000000:
        return None
    year += 1900 if year >= 57 else 2000
    epoch = (_days(year) + day // 100000000 - 1) * DAY_MS + day % 100000000 * 864 // 1000
    orbit = {
        "epoch": epoch,  # milliseconds since 1970
        "motion": motion,  # hundred-millionths of an orbit a day
        "drag": drag,  # hundred-millionths of an orbit a day, per day
        "anomaly": anomaly * 100,  # millionths of a degree, as are the next two
        "perigee": perigee * 100,
        "node": node * 100,
    }
    _settle(orbit, math.radians(tilt / 10000), ecc / 10000000, motion / 100000000)
    return orbit


def _settle(orbit, tilt, ecc, revs):
    """Work out, once, the floats that stay the same for the whole orbit:
    its true size, and how fast the earth's bulge turns it. `revs` is the
    published number of orbits a day. These are SGP4's formulas, in earth
    radii and minutes."""
    n0 = revs * 2 * math.pi / 1440  # radians a minute
    c, s = math.cos(tilt), math.sin(tilt)
    c2 = c * c
    e2 = 1 - ecc * ecc
    beta = math.sqrt(e2)
    # The published rate is not quite the true average rate (SGP4 calls the
    # two "Kozai" and "Brouwer"); the bulge makes the difference, and the
    # size of the orbit follows from the true rate.
    ak = math.pow(XKE / n0, 2 / 3)
    d1 = 0.75 * J2 * (3 * c2 - 1) / (beta * e2)
    d = d1 / (ak * ak)
    ak *= 1 - d * d - d * (1 / 3 + 134 * d * d / 81)
    d = d1 / (ak * ak)
    n = n0 / (1 + d)
    size = math.pow(XKE / n, 2 / 3)  # half the long axis, in earth radii
    p = 1 / (size * e2) ** 2
    t1 = 1.5 * J2 * p * n
    t2 = 0.5 * t1 * J2 * p
    t3 = -0.46875 * J4 * p * p * n
    # How much faster than published the mean anomaly grows, and how fast
    # perigee and node move, in radians a minute. The first is worked out
    # as a difference to begin with: subtracting two nearly equal floats
    # would lose most of its digits.
    m_rate = -n0 * d / (1 + d) + 0.5 * t1 * beta * (3 * c2 - 1)
    m_rate += 0.0625 * t2 * beta * (13 - 78 * c2 + 137 * c2 * c2)
    p_rate = -0.5 * t1 * (1 - 5 * c2) + 0.0625 * t2 * (7 - 114 * c2 + 395 * c2 * c2)
    p_rate += t3 * (3 - 36 * c2 + 49 * c2 * c2)
    n_rate = -t1 * c + (0.5 * t2 * (4 - 19 * c2) + 2 * t3 * (3 - 7 * c2)) * c
    per_ms = 180 / math.pi * MICRO / 60000  # radians a minute to millionths of a degree a millisecond
    orbit["rates"] = (m_rate * per_ms, p_rate * per_ms, n_rate * per_ms)
    orbit["shape"] = (size, ecc, tilt, c, s, 3 * c2 - 1, 1 - c2, 7 * c2 - 1)
    # Two small effects of the pear shape (SGP4's "long-period" terms).
    orbit["pear"] = (-0.5 * J3 / J2 * s, -0.25 * J3 / J2 * s * (3 + 5 * c) / (1 + c))


def age(orbit, utc):
    """Seconds from the orbit's epoch to the unix time `utc`, to the
    nearest whole second (negative before it)."""
    return (utc * 1000 - orbit["epoch"] + 500) // 1000


# ---------------------------------------------------------- where things are


def _turn(micro):
    """An angle in millionths of a degree, of any size, as radians between
    -pi and pi. The whole turns are taken off while it is still a whole
    number, so the float keeps all its digits for the part that matters."""
    micro = (micro + TURN // 2) % TURN - TURN // 2
    return math.radians(micro / MICRO)


def _station(orbit, utc):
    """Where the station is at unix time `utc`: (x, y, z) in kilometers on
    inertial axes."""
    ms = utc * 1000 - orbit["epoch"]
    m_rate, p_rate, n_rate = orbit["rates"]
    size, ecc, tilt, cos_t, sin_t, k41, k1, k7 = orbit["shape"]
    # Mean anomaly: where it would be on a perfect circle. The published rate
    # and the drag term are whole-number sums; the small correction from
    # _settle is a float that never grows big.
    # Orbits a day times milliseconds, as millionths of a degree: times
    # 360,000,000 and divided by 100,000,000 and by 86,400,000.
    turned = orbit["motion"] * ms // 24000000
    # Drag: the published half-rate of growth times the days squared.
    turned += orbit["drag"] * ms * ms * 36 // (10 * DAY_MS * DAY_MS)
    turned += int(m_rate * ms)
    perigee = orbit["perigee"] + int(p_rate * ms)
    node = _turn(orbit["node"] + int(n_rate * ms))
    along = _turn(orbit["anomaly"] + turned + perigee)  # from the node to where it would be
    perigee = _turn(perigee)
    # The eccentricity as two parts, along and across the line of nodes:
    # this way an almost round orbit (the station's is) gives no trouble.
    semi = size * (1 - ecc * ecc)
    ay_cof, xl_cof = orbit["pear"]
    ax = ecc * math.cos(perigee)
    ay = ecc * math.sin(perigee) + ay_cof / semi
    along += xl_cof * ax / semi
    # Kepler's equation, from the mean position to the true one. With so
    # small an eccentricity three rounds of Newton's method are plenty. `e`
    # is the "eccentric anomaly" measured from the node.
    e = along
    for _ in range(3):
        se, ce = math.sin(e), math.cos(e)
        e += (along - ay * ce + ax * se - e) / (1 - ce * ax - se * ay)
    se, ce = math.sin(e), math.cos(e)
    ecos, esin = ax * ce + ay * se, ax * se - ay * ce
    el2 = ax * ax + ay * ay
    pl = size * (1 - el2)
    r = size * (1 - ecos)
    beta = math.sqrt(1 - el2)
    tmp = esin / (1 + beta)
    u = math.atan2(size / r * (se - ay - ax * tmp), size / r * (ce - ax + ay * tmp))
    # The bulge also makes the orbit wobble twice a turn ("short-period" terms).
    s2, c2 = math.sin(2 * u), math.cos(2 * u)
    t1 = 0.5 * J2 / pl
    t2 = t1 / pl
    r = r * (1 - 1.5 * t2 * beta * k41) + 0.5 * t1 * k1 * c2
    u -= 0.25 * t2 * k7 * s2
    node += 1.5 * t2 * cos_t * s2
    tilt += 1.5 * t2 * cos_t * sin_t * c2
    tilt_c, tilt_s = math.cos(tilt), math.sin(tilt)
    su, cu = math.sin(u), math.cos(u)
    sn, cn = math.sin(node), math.cos(node)
    r *= EARTH_KM
    return (
        r * (cn * cu - sn * tilt_c * su),
        r * (sn * cu + cn * tilt_c * su),
        r * tilt_s * su,
    )


def _star_time(utc):
    """How far the earth has turned at unix time `utc` (Greenwich mean
    sidereal time), in radians: the angle from the inertial x axis to
    longitude 0. The earth turns 360.98564736629 degrees a day against the
    stars; the sum is done in whole millionths of a degree."""
    return _turn(280460618 + (utc - J2000) * 36098564736629 // 8640000000)


def _sun(utc):
    """Which way the sun is at unix time `utc`, as an (x, y, z) of length 1
    on inertial axes. Good to about a hundredth of a degree for some
    decades either side of 2000 (the "low precision" formulas of the
    Astronomical Almanac)."""
    s = utc - J2000
    mean = _turn(280460000 + s * 9856474 // 864000)  # mean longitude, 0.9856474 degrees a day
    g = _turn(357528000 + s * 9856003 // 864000)  # mean anomaly
    lon = mean + math.radians(1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    tilt = math.radians(23.439 - 0.0000004 * (s // 86400))
    return (
        math.cos(lon),
        math.cos(tilt) * math.sin(lon),
        math.sin(tilt) * math.sin(lon),
    )


def home(lat, lon):
    """What the sums need to know about a place on the ground: where it is
    (on earth axes, in kilometers) and which ways are up, east and north
    there. Worked out once and reused."""
    a, b = math.radians(lat), math.radians(lon)
    sa, ca, sb, cb = math.sin(a), math.cos(a), math.sin(b), math.cos(b)
    n = MAP_KM / math.sqrt(1 - MAP_E2 * sa * sa)
    return (
        (n * ca * cb, n * ca * sb, n * (1 - MAP_E2) * sa),
        (ca * cb, ca * sb, sa),  # up
        (-sb, cb, 0.0),  # east
        (-sa * cb, -sa * sb, ca),  # north
    )


def _to_earth(v, c, s):
    """An inertial (x, y, z) on earth axes, the earth having turned by the
    angle whose cosine and sine are `c` and `s`."""
    return (v[0] * c + v[1] * s, v[1] * c - v[0] * s, v[2])


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def view(orbit, utc, place):
    """Everything about one moment, from the `place` made by home():
    (station's elevation, its azimuth, whether it is in sunlight, the sun's
    elevation, the station's distance from overhead as an angle at the
    earth's center). Angles in degrees."""
    turned = _star_time(utc)
    c, s = math.cos(turned), math.sin(turned)
    inertial = _station(orbit, utc)
    sun = _sun(utc)
    sat = _to_earth(inertial, c, s)
    spot, up, east, north = place
    rel = (sat[0] - spot[0], sat[1] - spot[1], sat[2] - spot[2])
    dist = math.sqrt(_dot(rel, rel))
    el = math.degrees(math.asin(_dot(rel, up) / dist))
    az = math.degrees(math.atan2(_dot(rel, east), _dot(rel, north))) % 360
    sun_el = math.degrees(math.asin(max(-1.0, min(1.0, _dot(_to_earth(sun, c, s), up)))))
    # In the earth's shadow if it is on the night side and less than one
    # earth radius from the line through the earth's center to the sun.
    r2 = _dot(inertial, inertial)
    toward = _dot(inertial, sun)
    lit = toward > 0 or r2 - toward * toward > MAP_KM * MAP_KM
    cos_far = _dot(sat, spot) / math.sqrt(r2 * _dot(spot, spot))
    far = math.degrees(math.acos(max(-1.0, min(1.0, cos_far))))
    return el, az, lit, sun_el, far


def look(orbit, utc, lat, lon):
    """The station as seen from (`lat`, `lon`) at unix time `utc`:
    (elevation in degrees, azimuth in degrees from north through east,
    True if the sun is shining on it)."""
    el, az, lit, sun_el, far = view(orbit, utc, home(lat, lon))
    return el, az, lit


def sun_up(utc, lat, lon):
    """How high the sun is at (`lat`, `lon`) at unix time `utc`, in degrees
    (below the horizon if negative)."""
    up = home(lat, lon)[1]
    turned = _star_time(utc)
    sun = _to_earth(_sun(utc), math.cos(turned), math.sin(turned))
    return math.degrees(math.asin(max(-1.0, min(1.0, _dot(sun, up)))))


def _sun_height(utc, up):
    turned = _star_time(utc)
    sun = _to_earth(_sun(utc), math.cos(turned), math.sin(turned))
    return math.degrees(math.asin(max(-1.0, min(1.0, _dot(sun, up)))))


# ------------------------------------------------------------------ search


class Search:
    """Looks for the next time the station can be seen from (`lat`, `lon`),
    starting at unix time `utc` and going `hours` ahead, a little at a time
    so the display keeps running: call step() from the main loop until it
    returns True, then read `found`.

    `found` is None if there is no pass in that time, otherwise a dict:
    "start" and "end" (unix times it comes into and goes out of view),
    "top" (when it is highest while in view), "height" (degrees, then) and
    "from", "at", "to" (azimuths at start, top and end, in whole degrees).
    A pass under way at `utc` counts, with its real start.

    The search hops: in daylight by as long as the sun needs to set, and
    while the station is far away by as long as it needs to come near (it
    moves at most about 4 degrees a minute, measured at the earth's center).
    Only when it could be in view does it look every 20 seconds, and then it
    narrows the edges down to the second."""

    def __init__(self, orbit, utc, lat, lon, hours=48):
        self.orbit, self.utc = orbit, utc
        self.place = home(lat, lon)
        self.last = utc + int(hours * 3600)
        self.found = None
        self.looks = 0  # how many places have been worked out so far
        self.done = False
        size, ecc = orbit["shape"][:2]
        # How far (as an angle at the earth's center) the station can be from
        # overhead and still be LOW degrees up, at its highest point in orbit.
        spot = self.place[0]
        ground = math.sqrt(_dot(spot, spot))
        high = size * (1 + ecc) * EARTH_KM + 10
        low = math.radians(LOW)
        self.reach = math.degrees(math.acos(ground * math.cos(low) / high) - low) + MARGIN
        # How fast that angle can shrink: the station's own speed round the
        # earth's center at its fastest, plus the earth's turning.
        self.rate = orbit["motion"] / 100000000 * 360 / 86400 * (1 + 3 * ecc) + 0.0042
        self._steps = self._run()

    def step(self, n):
        """Do at most `n` more looks. True once the search has finished."""
        while not self.done and n > 0:
            n -= 1
            try:
                next(self._steps)
            except StopIteration:
                self.done = True
        return self.done

    def _see(self, t):
        self.looks += 1
        return view(self.orbit, t, self.place)

    def _visible(self, t):
        el, az, lit, sun_el, far = self._see(t)
        return el >= LOW and lit and sun_el < DUSK

    def _edge(self, out, inside):
        """The first second in view between `out` (out of view) and `inside`
        (in view), in either order, halving the gap each look."""
        while abs(inside - out) > 1:
            mid = (inside + out) // 2
            seen = self._visible(mid)
            yield
            if seen:
                inside = mid
            else:
                out = mid
        return inside

    def _top(self, lo, hi):
        """The time between `lo` and `hi` when the station is highest, by
        golden-section search (each look narrows the range by about 38
        percent). Offsets from `lo` keep the floats small."""
        g = 0.618
        a, b = 0.0, float(hi - lo)
        c, d = b - g * b, g * b
        fc = self._see(lo + int(c + 0.5))[0]
        yield
        fd = self._see(lo + int(d + 0.5))[0]
        yield
        while b - a > 2:
            if fc > fd:
                b, d, fd = d, c, fc
                c = b - g * (b - a)
                fc = self._see(lo + int(c + 0.5))[0]
            else:
                a, c, fc = c, d, fd
                d = a + g * (b - a)
                fd = self._see(lo + int(d + 0.5))[0]
            yield
        return lo + int((c if fc > fd else d) + 0.5)

    def _run(self):
        """The search itself, as a generator that pauses after every look."""
        t = self.utc - BACK
        before = None  # the time of the last look, while out of view
        start = None  # when the pass now in view started
        best = None  # the time of the highest look in this pass
        best_el = -90.0
        up = self.place[1]
        sun_el, sun_at = 90.0, t  # the sun's height at the last look, and when
        while start is not None or t <= self.last:
            # Unless the sun was so low at the last look that it cannot have
            # risen above DUSK since, take a quick look at the sun alone: in
            # daylight that is all that is needed.
            if start is None and sun_el + SUN_RATE * (t - sun_at) >= DUSK:
                sun_el, sun_at = _sun_height(t, up), t
                self.looks += 1
                yield
                if sun_el >= DUSK:
                    before = t
                    t += max(STEP, int((sun_el - DUSK) / SUN_RATE))
                    continue
            el, az, lit, sun_el, far = self._see(t)
            sun_at = t
            yield
            seen = el >= LOW and lit and sun_el < DUSK
            if seen and start is None:
                start = t
                if before is not None:
                    start = yield from self._edge(before, t)
                best, best_el = t, el
            elif seen:
                if el > best_el:
                    best, best_el = t, el
            elif start is not None:
                end = yield from self._edge(t, before)
                found = yield from self._judge(start, end, best)
                if found:
                    self.found = found
                    return
                start = None
            if seen:
                before = t
                t += STEP
                continue
            before = t
            hop = (far - self.reach) / self.rate
            if sun_el > DUSK:
                hop = max(hop, (sun_el - DUSK) / SUN_RATE)
            t += max(STEP, int(hop))

    def _judge(self, start, end, best):
        """The pass from `start` to `end` as the dict `found` holds, if it is
        long and high enough and not over yet; otherwise None."""
        if end - start < SHORTEST or end < self.utc:
            return None
        top = yield from self._top(max(start, best - STEP), min(end, best + STEP))
        height, at = self._see(top)[:2]
        yield
        if height < HIGH:
            return None
        first = self._see(start)[1]
        yield
        last = self._see(end)[1]
        yield
        return {
            "start": start,
            "end": end,
            "top": top,
            "height": int(height + 0.5),
            "from": int(first + 0.5) % 360,
            "at": int(at + 0.5) % 360,
            "to": int(last + 0.5) % 360,
        }
