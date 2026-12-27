// The live part of the display's web page: the map, the list under it, and
// changing the view without leaving the page.
//
// The display only sends a short list of the aircraft it already knows about
// (/sky.json, a few hundred bytes, read from its memory: no extra request to
// OpenSky). All the drawing is done here, on the phone. The map background
// comes from OpenStreetMap and is fetched by the phone; if that fails, the
// aircraft are drawn on a plain dark square.
//
// Copy to CIRCUITPY/www/. code.py puts this file at the end of its page.
(function () {
  var map = document.getElementById("map");
  if (!map || !window.fetch) return;

  var NS = "http://www.w3.org/2000/svg";
  var TILES = "https://tile.openstreetmap.org/";
  var VIEWS = { flag: "Flag view", radar: "Radar view", plane: "Plane view", airport: "Airport view", cities: "Cities view", trip: "Trip view" };
  var POINTS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"];
  // an aircraft seen from above, nose up, about 18 px long
  var SHAPE = "M0-9L1.6-6V-2L9 3V5L1.6 2.5V6.5L4 8.5V9.5L0 8.5L-4 9.5V8.5L-1.6 6.5V2.5L-9 5V3L-1.6-2V-6Z";
  // What each aircraft in sky.planes holds, by position:
  var NAME = 0, LAT = 1, LON = 2, ALT = 3, MPH = 4, TRACK = 5, CLIMB = 6, MARK = 7, KIND = 8, OTHER = 9, MINS = 10, AT = 11, AIR = 12, ICAO = 13;
  var STALE = 150; // seconds after which positions are too old to trust

  var sky = window.DEMO || null; // the display's last answer
  var got = Date.now(); // when it arrived
  var misses = 0; // requests in a row that got no answer
  var picked = null; // name of the aircraft tapped on the map or in the list
  var pickedAt = 0; // when: for a moment the display does not know of it yet
  var frame = ""; // which map background is in place
  var spots = []; // where each aircraft was last drawn: [x, y, name]
  var waiting = null; // a change was sent: the display's change counter before it
  var tries = 0;
  var withAirport = false; // the change sent included the airport box

  function $(id) { return document.getElementById(id); }
  function rad(deg) { return deg * Math.PI / 180; }

  map.hidden = false;
  map.innerHTML = '<div class="tiles"></div><svg></svg>' +
    '<a class="osm" href="https://www.openstreetmap.org/copyright">&copy; OpenStreetMap</a>';
  var tiles = map.firstChild, svg = tiles.nextSibling;

  // ---- where things go -------------------------------------------------
  // Web maps use the Mercator projection: at zoom z the whole world is a
  // square of 256 * 2^z pixels, cut into 256-pixel tiles.
  function world(lat, lon, z) {
    var n = 256 * Math.pow(2, z), s = Math.sin(rad(lat));
    return [(lon + 180) / 360 * n, (0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI)) * n];
  }

  // The map is centred on sky.centre and a little wider than the search
  // circle. Tiles only exist at whole zoom levels, so the nearest level is
  // used and stretched or shrunk by k to fit.
  function layout() {
    var size = map.clientWidth, c = sky.centre;
    var mpp = 2 * sky.km * 1.12 * 1000 / size; // metres per screen pixel
    var zf = Math.log(40075017 * Math.cos(rad(c[0])) / (256 * mpp)) / Math.LN2;
    var z = Math.max(1, Math.min(18, Math.round(zf)));
    return { size: size, mpp: mpp, z: z, k: Math.pow(2, zf - z), mid: world(c[0], c[1], z) };
  }

  function at(v, lat, lon) {
    var p = world(lat, lon, v.z);
    return [(p[0] - v.mid[0]) * v.k + v.size / 2, (p[1] - v.mid[1]) * v.k + v.size / 2];
  }

  // Where an aircraft has got to since the display last heard of it, assuming
  // it kept its speed and direction. This is what makes the map move between
  // the display's updates.
  function moved(p, seconds) {
    if (p[MPH] == null || p[TRACK] == null) return [p[LAT], p[LON]];
    var deg = p[MPH] * 0.44704 * seconds / 111000, t = rad(p[TRACK]);
    return [p[LAT] + deg * Math.cos(t), p[LON] + deg * Math.sin(t) / Math.cos(rad(p[LAT]))];
  }

  function age() {
    return sky.age == null ? null : sky.age + (Date.now() - got) / 1000;
  }

  // ---- drawing ---------------------------------------------------------
  function el(name, attrs, text) {
    var e = document.createElementNS(NS, name);
    for (var a in attrs) e.setAttribute(a, attrs[a]);
    if (text != null) e.textContent = text;
    return e;
  }

  function background(v) {
    var key = [v.size, v.z, sky.centre, sky.km].join();
    if (key === frame) return;
    frame = key;
    tiles.textContent = "";
    var n = Math.pow(2, v.z), half = v.size / 2 / v.k;
    function edge(tile, axis) { return Math.round((tile * 256 - v.mid[axis]) * v.k + v.size / 2); }
    for (var tx = Math.floor((v.mid[0] - half) / 256); tx * 256 < v.mid[0] + half; tx++) {
      for (var ty = Math.floor((v.mid[1] - half) / 256); ty * 256 < v.mid[1] + half; ty++) {
        if (ty < 0 || ty >= n) continue;
        var img = new Image();
        img.alt = "";
        img.style.left = edge(tx, 0) + "px";
        img.style.top = edge(ty, 1) + "px";
        img.style.width = edge(tx + 1, 0) - edge(tx, 0) + "px";
        img.style.height = edge(ty + 1, 1) - edge(ty, 1) + "px";
        img.onerror = function () { this.remove(); };
        img.src = TILES + v.z + "/" + ((tx % n) + n) % n + "/" + ty + ".png";
        tiles.appendChild(img);
      }
    }
  }

  function place(v, lat, lon, label, square) {
    var p = at(v, lat, lon);
    if (p[0] < 0 || p[1] < 0 || p[0] > v.size || p[1] > v.size) return;
    var g = el("g", { "class": "place", transform: "translate(" + p[0] + " " + p[1] + ")" });
    g.appendChild(square ? el("rect", { x: -4, y: -4, width: 8, height: 8, transform: "rotate(45)" })
                         : el("circle", { r: 4 }));
    g.appendChild(el("text", { x: 0, y: 17, "text-anchor": "middle" }, label));
    svg.appendChild(g);
  }

  function draw() {
    if (!sky) return;
    var v = layout();
    if (!v.size) return;
    background(v);
    svg.setAttribute("viewBox", "0 0 " + v.size + " " + v.size);
    svg.textContent = "";
    var mid = v.size / 2, ring = sky.km * 1000 / v.mpp;
    svg.appendChild(el("circle", { cx: mid, cy: mid, r: ring, "class": "ring" }));
    svg.appendChild(el("circle", { cx: mid, cy: mid, r: ring / 2, "class": "ring half" }));
    svg.appendChild(el("text", { x: mid, y: mid - ring + 14, "text-anchor": "middle", "class": "edge" }, "N"));
    svg.appendChild(el("text", { x: mid, y: mid + ring - 6, "text-anchor": "middle" },
      +sky.km.toFixed(1) + " km"));
    if (sky.airport) place(v, sky.airport.lat, sky.airport.lon, sky.airport.code, true);
    place(v, sky.home[0], sky.home[1], "Home", false);

    var old = age(), ahead = old == null ? 0 : Math.min(old, 60);
    spots = [];
    // the marked ones last, so that they are drawn on top
    sky.planes.slice().sort(function (a, b) { return a[MARK] - b[MARK]; }).forEach(function (p) {
      var pos = moved(p, ahead), xy = at(v, pos[0], pos[1]);
      var on = picked === p[NAME];
      var g = el("g", {
        "class": "pl m" + p[MARK] + " " + p[KIND] + (on ? " on" : ""),
        transform: "translate(" + xy[0].toFixed(1) + " " + xy[1].toFixed(1) + ")"
      });
      if (p[MARK] || on) g.appendChild(el("circle", { r: p[MARK] === 2 || on ? 14 : 11, "class": "halo" }));
      g.appendChild(el("path", { d: SHAPE, transform: "rotate(" + (p[TRACK] || 0) + ")" }));
      var left = xy[0] > v.size - 78; // near the right edge: label on the left
      var text = { x: left ? -15 : 15, y: 4, "text-anchor": left ? "end" : "start" };
      if (p[MARK] === 2 || on) {
        text.y = -2;
        g.appendChild(el("text", text, p[NAME]));
        text.y = 11;
        if (p[ALT] != null) g.appendChild(el("text", text, height(p)));
      } else {
        g.appendChild(el("text", text, p[NAME]));
      }
      svg.appendChild(g);
      spots.push([xy[0], xy[1], p[NAME]]);
    });
  }

  function height(p) {
    return p[ALT].toLocaleString("en-US") + " ft" + (p[CLIMB] > 5 ? " ↑" : p[CLIMB] < -5 ? " ↓" : "");
  }

  function describe(p) {
    var out = [], c = sky.centre;
    if (p[KIND]) {
      // about when it lands or took off: the time of day if the display
      // knows the time, and the minutes from now
      var a = p[KIND] === "a", m = p[MINS], past = !a && m >= 1;
      var when = m == null ? "" : m < 1 ? "now" : a ? "in " + m + " min" : m + " min ago";
      if (p[AT] && m >= 1) when = "at about " + p[AT] + ", " + when;
      out.push((a ? "landing" : past ? "took off" : "taking off") +
        (p[OTHER] ? (a ? " from " : " for ") + p[OTHER] : "") + (when ? " " + when : ""));
    }
    if (p[ALT] != null) out.push(height(p));
    if (p[MPH] != null) out.push(p[MPH] + " mph" + (p[AIR] ? " airspeed" : ""));
    var east = (p[LON] - c[1]) * 111 * Math.cos(rad(c[0])), north = (p[LAT] - c[0]) * 111;
    var miles = Math.sqrt(east * east + north * north) * 0.621371;
    var point = POINTS[Math.round(((Math.atan2(east, north) * 180 / Math.PI + 360) % 360) / 45) % 8];
    out.push((miles < 10 ? miles.toFixed(1) : Math.round(miles)) + " mi " + point);
    return out.join(" · ");
  }

  function list() {
    var box = $("list");
    if (!sky || !box) return;
    box.textContent = "";
    // those on the display first; within each group the nearest stay first
    var rows = sky.planes.slice().sort(function (a, b) { return b[MARK] - a[MARK]; });
    rows.slice(0, 12).forEach(function (p) {
      var b = document.createElement("button"), name = document.createElement("b");
      var tail = document.createElement("span");
      b.type = "button";
      b.className = "m" + p[MARK] + " " + p[KIND] + (picked === p[NAME] ? " on" : "");
      name.textContent = p[NAME];
      if (p[MARK] === 2) {
        var tag = document.createElement("i");
        tag.textContent = (sky.view === "radar" ? "details shown" : "on the display") +
          (sky.pin && sky.pin === p[ICAO] ? ", your pick" : "");
        name.appendChild(tag);
      }
      tail.textContent = describe(p);
      b.appendChild(name);
      b.appendChild(tail);
      b.onclick = function () { pick(p[NAME]); };
      box.appendChild(b);
    });
    if ($("lh")) $("lh").textContent = "Aircraft (" + rows.length + ")";
    if (rows.length > 12) {
      var more = document.createElement("p");
      more.className = "hint";
      more.textContent = "and " + (rows.length - 12) + " more on the map";
      box.appendChild(more);
    }
  }

  function there() { // one of the two views of the airport
    return sky.view === "airport" || sky.view === "cities";
  }

  function status() {
    if (!sky) return;
    var old = age(), text;
    if (sky.view === "trip") {
      text = sky.trips.length ? "following " + sky.trips.length + (sky.trips.length > 1 ? " travelers" : " traveler") : "no flights to follow yet";
    } else if (there() && !sky.airport) text = "no airport chosen yet";
    else if (old == null) text = "waiting for the first positions";
    else {
      text = sky.planes.length + " aircraft within " + +sky.km.toFixed(1) + " km of " +
        (there() ? sky.airport.code : "home");
    }
    $("now").textContent = VIEWS[sky.view] + " · " + text;
    var quiet = misses > 2 || old == null || old > STALE;
    $("sub").textContent = misses > 2 ? "The display is not answering. It may be restarting."
      : old != null && old > STALE ? "No new positions for " + Math.round(old / 60) + " min."
      : sky.about || "";
    map.className = "map" + (quiet ? " old" : "");
  }

  function show() { status(); draw(); list(); }

  function skyViews() { // the views of the sky around home: there a tap chooses for the display
    return sky && (sky.view === "flag" || sky.view === "plane" || sky.view === "radar");
  }

  // A tap marks an aircraft here and, in the views of the sky around home,
  // makes it the one the display describes. A second tap lets it go.
  function pick(name) {
    picked = picked === name ? null : name;
    draw();
    list();
    if (window.DEMO || !skyViews()) return;
    var row = sky.planes.filter(function (p) { return p[NAME] === name; })[0];
    if (!row || !row[ICAO]) return;
    pickedAt = Date.now();
    toDisplay("show=" + (picked ? row[ICAO] : "none")).then(function () { setTimeout(load, 700); }, function () {});
  }

  // The display's own word on which aircraft is chosen: it lets go of one
  // that has flown away, and another phone may have chosen too.
  function pinned() {
    if (!skyViews() || Date.now() - pickedAt < 4000) return;
    var row = sky.pin ? sky.planes.filter(function (p) { return p[ICAO] === sky.pin; })[0] : null;
    picked = row ? row[NAME] : null;
  }

  // A tap on the map picks the nearest aircraft within a finger's width.
  map.addEventListener("click", function (e) {
    if (e.target.tagName === "A") return;
    var box = map.getBoundingClientRect(), x = e.clientX - box.left, y = e.clientY - box.top;
    var best = null, reach = 26 * 26;
    spots.forEach(function (s) {
      var d = (s[0] - x) * (s[0] - x) + (s[1] - y) * (s[1] - y);
      if (d < reach) { reach = d; best = s[2]; }
    });
    if (best) pick(best);
    else if (picked) pick(picked);
  });

  // ---- talking to the display -----------------------------------------
  function load() {
    if (document.hidden) return;
    fetch("/sky.json", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (d) { sky = d; got = Date.now(); misses = 0; pinned(); sync(); show(); watch(); software(); tripList(); more(); home(); })
      .catch(function () { misses++; status(); });
  }

  var form = $("df");

  var NO_ANSWER = "The display did not answer. Please try again.";
  var SLOW = "The display is taking a long time. Look at it, then reload this page.";

  function say(text, kind, id) {
    var p = $(id || "said");
    if (p) { p.textContent = text; p.className = kind; }
  }

  // Keep the form in step with the display: the view can also be changed
  // with the button on it, or by itself. And report how a change sent from
  // here went.
  // The clock's time zone: the list from the display, and this phone's own.
  var tz = $("tz");

  function zone(name, text) { // make sure the list has it
    for (var i = 0; i < tz.options.length; i++) if (tz.options[i].value === name) return;
    tz.add(new Option(text, name));
  }

  if (tz) {
    try {
      var mine = Intl.DateTimeFormat().resolvedOptions().timeZone;
      if (mine) zone(mine, "This phone's: " + mine);
    } catch (e) { /* an old browser: the list is enough */ }
  }

  function sync() {
    if (!form) return;
    if ($("ck")) $("ck").textContent = sky.clock ? "The display's clock says " + sky.clock + "." : "";
    if (waiting === null) {
      var radios = form.elements.view;
      for (var i = 0; i < radios.length; i++) radios[i].checked = radios[i].value === sky.view;
      if ($("cy") && sky.cycle != null) $("cy").checked = !!sky.cycle;
      if ($("au") && sky.auto != null) $("au").value = String(sky.auto);
      if ($("sf") && sky.sf) $("sf").value = sky.sf;
      if ($("sp") && sky.sp) $("sp").value = sky.sp;
      if ($("sd") && sky.as != null) $("sd").value = sky.as ? "1" : "0";
      if ($("ah") && sky.ag != null) $("ah").value = sky.ag ? "1" : "0";
      if ($("rs") && sky.rt != null) $("rs").value = String(sky.rt);
      if ($("pg")) ticks().forEach(function (b) { b.checked = sky.pg & b.value; });
      if (tz && sky.tz != null) { zone(sky.tz, sky.tz); tz.value = sky.tz; }
      return;
    }
    if (sky.seq === waiting) return; // not acted on yet
    waiting = null;
    if (sky.note) say(sky.note, "err");
    else if (withAirport && sky.airport && !there()) {
      say("Done. The airport view will watch " + (sky.airport.name || sky.airport.code) + ".", "ok");
    } else say("Done.", "ok");
    if (sky.airport && !sky.note) {
      $("a").value = sky.airport.code;
      $("an").textContent = sky.airport.name ? "Now watching " + sky.airport.name + "." : "";
    }
  }

  function again() {
    if (waiting === null) return;
    if (++tries > 12) {
      waiting = null;
      say(SLOW, "err");
      return;
    }
    setTimeout(function () { load(); again(); }, 1500);
  }

  function send(body, text) {
    var old = $("note");
    if (old) old.remove();
    say(text, "hint");
    waiting = sky ? sky.seq : -1;
    withAirport = body.indexOf("airport=") >= 0;
    tries = 0;
    toDisplay(body).then(again, function () {
      waiting = null;
      say(NO_ANSWER, "err");
    });
  }

  function toDisplay(body) {
    return fetch("/display", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: body
    });
  }

  function ticks() { return [].slice.call($("pg").elements); } // value: its bit

  // The choices under the views, always sent as an explicit value (cycle=0
  // or 1, auto=minutes, sf and sp=seconds, as=0 or 1 for airspeed, pg=ticked bits), so the display never has to
  // guess what a missing field means.
  function choices() {
    var out = "&cycle=" + ($("cy") && $("cy").checked ? 1 : 0);
    ["au", "sf", "sp", "sd", "ah", "rs"].forEach(function (id) { if ($(id)) out += "&" + $(id).name + "=" + $(id).value; });
    if ($("pg")) out += "&pg=" + ticks().reduce(function (n, b) { return b.checked ? n + +b.value : n; }, 0);
    return out;
  }

  if (form && !window.DEMO) {
    form.addEventListener("change", function (e) {
      if (e.target.name === "view") send("view=" + e.target.value, "Changing the view…");
      else if (/^(cy|au|sf|sp|sd|ah|rs)$/.test(e.target.id) || e.target.closest("#pg")) send(choices().slice(1), "One moment…");
      else if (e.target === tz) send("tz=" + encodeURIComponent(tz.value), "Setting the clock…");
    });
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      send("view=" + form.elements.view.value + "&airport=" + encodeURIComponent($("a").value.trim()) +
        choices(), "One moment…");
    });
  }

  // ---- colors: the display puts new ones on the panel at once. This asks
  // every 3 s until it reports the colors sent, for a minute at most.
  var cf = $("cf"), want = null, until = 0;

  function cols(c) { // read the swatches, or set them to c
    return [1, 2, 3].map(function (i) {
      var g = cf.elements["c" + i];
      if (c) g.value = c[i - 1];
      return g.value;
    });
  }

  function watch() {
    if (!want || !sky.colours) return;
    if (sky.colours.join() === want.join()) {
      want = null;
      cols(sky.colours);
      say("Done.", "ok", "cs");
    }
  }

  function post(body, c) {
    say("One moment…", "hint", "cs");
    toDisplay(body).then(function () { want = c; until = Date.now() + 6e4; load(); },
      function () { say(NO_ANSWER, "err", "cs"); });
  }

  if (cf && !window.DEMO) {
    cf.onsubmit = function (e) {
      e.preventDefault();
      var c = cols();
      post("c1=" + c[0] + "&c2=" + c[1] + "&c3=" + c[2], c);
    };
    $("rf").onsubmit = function (e) {
      e.preventDefault();
      if (confirm("Put the colors, the choices under the views, the planes to show, the night and the space station back as they came?")) {
        post("reset=1", this.getAttribute("data-d").split(" "));
      }
    };
    setInterval(function () {
      if (!want) return;
      if (Date.now() < until) return load();
      want = null;
      say(SLOW, "err", "cs");
    }, 3000);
  }

  // ---- software: the card's words and button follow the display. An
  // install restarts the display (twice over if the new version fails and
  // the old one is put back), so this keeps asking until it is settled.
  var uf = $("uf"), uwait = null, ucheck = null;

  function software() {
    var s = sky && sky.sw;
    if (!s || !uf) return;
    $("sv").textContent = s.text;
    $("sn").textContent = s.notes;
    $("ub").hidden = !s.act || !!uwait;
    $("ub").value = s.act;
    $("ub").textContent = s.label;
    if (ucheck !== null && sky.seq !== ucheck) { ucheck = null; say("", "hint", "us"); }
    if (!uwait) return;
    if (s.v !== uwait.v) {
      uwait = null;
      say("Done. The display now has version " + s.v + ".", "ok", "us");
    } else if (!s.busy && Date.now() - uwait.t > 45000) {
      uwait = null; // not installed: the words above say why
      say("", "hint", "us");
    }
    $("ub").hidden = !s.act || !!uwait;
    if ($("uc")) $("uc").hidden = (s.act !== "install" && s.act !== "again") || !!uwait;
  }

  if (uf && !window.DEMO) {
    if ($("uc")) $("uc").onclick = function () { // look again, though a new version is already known
      if (!sky) return;
      ucheck = sky.seq;
      say("Checking…", "hint", "us");
      toDisplay("update=check").catch(function () {
        ucheck = null;
        say(NO_ANSWER, "err", "us");
      });
    };
    uf.onsubmit = function (e) {
      e.preventDefault();
      var act = $("ub").value;
      if (!act || !sky) return;
      if (act === "check") {
        ucheck = sky.seq;
        say("Checking…", "hint", "us");
      } else {
        uwait = { v: sky.sw.v, t: Date.now() };
        $("ub").hidden = true;
        say("Installing. Do not unplug the display. It restarts by itself; this takes a minute or two.", "ok", "us");
      }
      toDisplay("update=" + act).catch(function () {
        uwait = ucheck = null;
        say(NO_ANSWER, "err", "us");
      });
    };
    setInterval(function () {
      if (ucheck !== null) return load();
      if (!uwait) return;
      if (Date.now() - uwait.t < 6e5) return load();
      uwait = null;
      say(SLOW, "err", "us");
    }, 3000);
  }

  // ---- trips: how each traveler is getting on, and the box to enter them.
  // A link can bring the flights with it (?trips=AARON:AA1387+AA302;MOM:DL7,
  // as trip-link.html makes): they are put in the box, for one press to follow.
  var tf = $("tf"), tcheck = null;

  function tripList() {
    var box = $("tl");
    if (!box || !sky.trips) return;
    box.textContent = "";
    sky.trips.forEach(function (t) {
      var p = document.createElement("p");
      p.textContent = t.text;
      box.appendChild(p);
    });
    if (tcheck === null) $("ta").checked = !!sky.ta;
    else if (sky.seq !== tcheck) {
      tcheck = null;
      if (sky.note) say(sky.note, "err", "ts");
      else say(sky.trips.length ? "Following. The display is on the trip view now." : "Not following any flights now.", "ok", "ts");
    }
  }

  if (tf && !window.DEMO) {
    var came = /[?&]trips=([^&]*)/.exec(location.search);
    if (came) {
      try {
        $("tt").value = decodeURIComponent(came[1]).split(";").map(function (part) {
          return part.replace(":", ": ").replace(/\+/g, " ");
        }).join("\n");
        tf.parentNode.setAttribute("data-stay", "");
        tf.parentNode.open = true;
        say("These flights came with the link. Press the button to follow them.", "ok", "ts");
        setTimeout(function () { tf.parentNode.scrollIntoView(); }, 300);
      } catch (e) { /* not a link this page made */ }
    }
    tf.onsubmit = function (e) {
      e.preventDefault();
      tcheck = sky ? sky.seq : -1;
      say("One moment…", "hint", "ts");
      toDisplay("trips=" + encodeURIComponent($("tt").value)).catch(function () {
        tcheck = null;
        say(NO_ANSWER, "err", "ts");
      });
    };
    $("ta").onchange = function () {
      toDisplay("ta=" + (this.checked ? 1 : 0)).catch(function () {});
    };
    setInterval(function () { if (tcheck !== null) load(); }, 3000);
  }

  // ---- planes to show, night and space station: each change is sent as it
  // is made, and the words under the card say when the display has done it.
  var pf = $("pf"), nf = $("nf"), mwait = null, msay = "ps", mtries = 0;

  function kindTicks() { return [].slice.call($("kd").elements); }

  function more() {
    if (!pf || sky.kd == null) return;
    $("it").textContent = !sky.is ? "" : sky.iss || "No pass worth watching in the next two days, or still working it out.";
    if (mwait !== null) {
      if (sky.seq === mwait) return;
      mwait = null;
      if (sky.note) say(sky.note, "err", msay);
      else say("Done.", "ok", msay);
    }
    kindTicks().forEach(function (b) { b.checked = sky.kd & b.value; });
    ["lo", "hi", "n1", "n2", "nt"].forEach(function (id) { $(id).value = String(+sky[id]); });
    $("is").checked = !!sky.is;
  }

  function moreSend(body, where) {
    mwait = sky ? sky.seq : -1;
    msay = where;
    mtries = 0;
    say("One moment…", "hint", where);
    toDisplay(body).then(function () { setTimeout(load, 1200); }, function () {
      mwait = null;
      say(NO_ANSWER, "err", where);
    });
  }

  if (pf && !window.DEMO) {
    pf.onsubmit = nf.onsubmit = function (e) { e.preventDefault(); };
    pf.addEventListener("change", function () {
      moreSend("kd=" + kindTicks().reduce(function (n, b) { return b.checked ? n + +b.value : n; }, 0) +
        "&lo=" + $("lo").value + "&hi=" + $("hi").value, "ps");
    });
    nf.addEventListener("change", function () {
      moreSend("nt=" + $("nt").value + "&n1=" + $("n1").value + "&n2=" + $("n2").value +
        "&is=" + ($("is").checked ? 1 : 0), "ns");
    });
    setInterval(function () {
      if (mwait === null) return;
      if (++mtries < 8) return load();
      mwait = null;
      say(SLOW, "err", msay);
    }, 3000);
  }

  // ---- the "Home" card: sent without leaving the page; the display looks
  // an address up and answers through sky.json, like the cards above.
  var hf = $("hf"), hwait = null, htries = 0;

  function home() {
    if (!hf || hwait === null || sky.seq === hwait) return;
    hwait = null;
    if (sky.note) return say(sky.note, "err", "hs");
    $("l").value = sky.hm;
    $("r").value = sky.hr;
    say("Done. The display now looks " + sky.hr + " km around " + sky.hm + ".", "ok", "hs");
    if ($("nh")) setTimeout(function () { location.reload(); }, 2500); // the first home: show the whole page
  }

  if (hf && !window.DEMO) {
    hf.onsubmit = function (e) {
      e.preventDefault();
      hwait = sky ? sky.seq : -1;
      htries = 0;
      say("One moment: the display is looking it up…", "hint", "hs");
      fetch("/home", {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: "location=" + encodeURIComponent($("l").value) + "&radius=" + encodeURIComponent($("r").value)
      }).then(function () { setTimeout(load, 1500); }, function () {
        hwait = null;
        say(NO_ANSWER, "err", "hs");
      });
    };
    setInterval(function () {
      if (hwait === null) return;
      if (++htries < 10) return load();
      hwait = null;
      say(SLOW, "err", "hs");
    }, 3000);
  }

  // ---- this phone's location for the "Home" card. A page fetched over plain
  // http, as this one is, is not told where the phone is. So the link goes
  // to a small https page that asks the phone and comes back here with the
  // position after the "#" of the address, which stays in the browser.
  var ph = $("ph");
  if (ph && !window.DEMO) ph.href = ph.href.split("#")[0] + "#back=" + encodeURIComponent(location.origin + "/");
  var here = /^#home=(-?\d{1,2}\.\d+),(-?\d{1,3}\.\d+)$/.exec(location.hash);
  if (here && hf) {
    $("l").value = here[1] + ", " + here[2];
    hf.parentNode.setAttribute("data-stay", "");
    hf.parentNode.open = true;
    say("Your phone's location is filled in. Press Save home to use it.", "ok", "hs");
    try { history.replaceState(null, "", location.pathname); } catch (e) { /* it stays in the address */ }
    setTimeout(function () { hf.scrollIntoView(); }, 300);
  }

  // ---- cards that fold away: each phone remembers which it left open.
  // One with a message in it (data-stay) is left open whatever was remembered.
  var kept = {};
  try { kept = JSON.parse(localStorage.getItem("ft-open")) || {}; } catch (e) { /* none kept */ }
  Array.prototype.forEach.call(document.querySelectorAll("details[data-k]"), function (d) {
    var k = d.getAttribute("data-k");
    if (k in kept && !d.hasAttribute("data-stay")) d.open = !!kept[k];
    d.addEventListener("toggle", function () {
      kept[k] = d.open;
      try { localStorage.setItem("ft-open", JSON.stringify(kept)); } catch (e) { /* private mode */ }
    });
  });

  window.addEventListener("resize", draw);
  setInterval(function () { status(); draw(); }, 1000);
  if (window.DEMO) show();
  else {
    load();
    setInterval(load, 10000);
    document.addEventListener("visibilitychange", load);
  }
})();
