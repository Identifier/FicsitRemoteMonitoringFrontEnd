// Vehicles tab: table, filters and vehicle / transport map data shared with the other maps.
"use strict";

const Vehicles = (() => {
  const root = $("tab-vehicles");
  const POLL_MS = 1000;
  const TYPES = {   // order = filter order; size/shape for map markers; slots = inventory slots (wiki)
    "Factory Cart": { shape: "arrow", size: 7, slots: 1 },
    "Tractor":      { shape: "arrow", size: 8, slots: 25 },
    "Truck":        { shape: "arrow", size: 10, slots: 48 },
    "Fluid Truck":  { shape: "arrow", size: 10, tankM3: 3200 },
    "Explorer":     { shape: "arrow", size: 8, slots: 12 },
    "Cyber Wagon":  { shape: "arrow", size: 8, slots: 1 },
    "Train":        { shape: "train", size: 9 },
    "Drone":        { shape: "drone", size: 8, slots: 9 },
  };
  const typeOf = cls =>
    /Golfcart/i.test(cls) ? "Factory Cart" : /Tractor/i.test(cls) ? "Tractor" :
    /FluidTruck/i.test(cls) ? "Fluid Truck" : /Truck/i.test(cls) ? "Truck" :
    /Explorer/i.test(cls) ? "Explorer" : /Cyber|Testa/i.test(cls) ? "Cyber Wagon" : "Factory Cart";   // Cyber Wagon's class is Testa_BP_WB_C

  const STATUS = ["moving", "docking", "stopped", "driven", "error"];
  const STATUS_LABEL = { error: "Error", driven: "Driven", moving: "Moving", docking: "Docking", stopped: "Stopped" };
  const STATUS_ORDER = { error: 0, driven: 1, moving: 2, docking: 3, stopped: 4 };
  const STATUS_COLOR = { moving: "#5fcf80", docking: "#5fa8ef", stopped: "#c5cad3", driven: "#c39cf7", error: "#ef5f5f" };
  // station squares use colors no vehicle status uses
  // map palette: green/yellow/orange/blue/red are status (machines, vehicles); each other system has one hue —
  // roads white (truck stations white squares on them), cart paths tan, rail + train stations lavender, drones light pink (pale enough not to read as the red error status)
  const STATION_COLOR = { truck: "#f4f4f4", train: "#c39cf7", drone: "#f9a8d4" };
  const PATH_COLOR = { vehicle: "rgba(240,244,250,.85)", cart: "#d8b48a" };

  // ---- state ----------------------------------------------------------------
  let vehicles = [];
  let truckStations = [], trainStations = [], dronePorts = [], paths = [], rails = [];
  const stationStatus = { truck: "loading", train: "loading", drone: "loading" };
  const stationListeners = new Set();
  const motion = new Map();   // id -> {fx,fy,tx,ty,frot,trot,t0}  (image px, canvas angle deg)
  const history = new Map();  // id -> recent world positions [{t,x,y,z}]
  let hoverId = null, followId = null, pendingSelection = null;
  let sort = { key: "type", dir: 1 };   // type never changes, and ties fall back to vehicle ID, so rows stay put
  let hasSpeed = false;       // patched FRM reports autopilot speed (LocationSource field present)
  const layers = new Proxy({}, { get: (_, k) => vmap.isOn(k) });   // map layer toggles (state lives in the shared map)

  const MULTI_KEYS = ["type", "status", "fuel", "next", "route", "near", "cargo"];
  const DEFAULT_FILTERS = { id: "", type: [], status: [], speed: "", fuel: [], next: [], route: [], routeMode: "any", cargo: [], cargoMode: "any", fill: "", near: [], auto: "" };
  const freshFilters = () => ({ ...DEFAULT_FILTERS, ...Object.fromEntries(MULTI_KEYS.map(k => [k, []])) });


  const idNum = v => +String(v.id).replace(/^.*_/, "") || 0;

  // ---- normalization ----------------------------------------------------------
  // FRM rotation: 0..360, 0 = north (= Unreal yaw + 90). Canvas angle: 0 = +X (east), clockwise.
  const headingToCanvas = r => (r || 0) - 90;

  // "moving" when speed is known; else travelled > 2 m within the last 10 s
  const MOVE_WINDOW_MS = 10000, MOVE_MIN_CM = 200;
  function travelled(id, l) {
    const now = Date.now(), h = history.get(id) || [];
    h.push({ t: now, x: l.x, y: l.y, z: l.z });
    while (h.length && now - h[0].t > MOVE_WINDOW_MS) h.shift();
    history.set(id, h);
    return Math.max(...h.map(p => Math.hypot(l.x - p.x, l.y - p.y, l.z - p.z)));
  }

  function fromWheeled(c) {
    const dist = travelled(c.ID, c.location);
    const speed = "LocationSource" in c ? Math.abs(c.ForwardSpeed) : null;
    const isMoving = speed !== null ? speed > 1 : dist > MOVE_MIN_CM;
    const status = c.Driver ? "driven" : (c.AutoPilotStatus && c.AutoPilotStatus !== "None") ? "error"
                 : c.IsCurrentlyDocking ? "docking" : isMoving ? "moving" : "stopped";
    const inv = (c.Inventory || []).filter(i => i.Amount > 0);
    const type = typeOf(c.ClassName), tank = TYPES[type].tankM3;
    // Fluids are usually stored in liters internally; treat amounts that can't fit the tank in m³ as liters
    const m3 = i => i.Amount > tank || (i.MaxAmount || 0) > 50000 ? i.Amount / 1000 : i.Amount;
    // Solid cargo: FRM groups items and reports MaxAmount = one stack, so fill = stacks used / slots
    const stacks = tank ? 0 : inv.reduce((a, i) => a + i.Amount / (i.MaxAmount || i.Amount), 0);
    return {
      id: c.ID, type, golden: /Gold/i.test(c.ClassName), name: c.Name, status, error: c.AutoPilotStatus, speed,
      route: Array.isArray(c.Route) ? c.Route.map(w => ({ name: w.Name, next: w.IsNextStop })) : null,
      nextStop: c.NextStop || "", autopilot: !!c.Autopilot, driver: c.Driver || "", pathName: c.PathName || "",
      fuel: (c.FuelInventory || []).filter(i => i.Amount > 0), fuelUse: c.FuelConsumption, hasFuel: c.HasFuel,
      items: inv.map(i => tank ? { name: i.Name, amount: m3(i), unit: "m³" } : itemOf(i.Name, i.Amount)),
      fill: Math.min(1, tank ? inv.reduce((a, i) => a + m3(i), 0) / tank : stacks / TYPES[type].slots),
      loc: c.location, rot: headingToCanvas(c.location.rotation), rail: false,
    };
  }

  // FRM's self-driving / path error codes -> words ("SDLE_StationUnreachable" -> "Station unreachable")
  const trainErr = code => !code || /_NoError$/.test(code) ? "" :
    code.replace(/^[A-Z]+_/, "").replace(/([a-z])([A-Z])/g, "$1 $2").toLowerCase().replace(/^./, c => c.toUpperCase());
  function fromTrain(t) {
    const id = t.ID || "Train_" + t.Name;
    // a self-driving train can be stuck with an autopilot / pathing error (no route, station unreachable, no power…)
    const autoErr = t.Status === "Self-Driving" ? trainErr(t.SelfDriving) || trainErr(t.Path) : "";
    const dist = travelled(id, t.location);
    const speed = typeof t.ForwardSpeed === "number" ? Math.abs(t.ForwardSpeed) : null;
    const isMoving = (speed !== null && speed > 1) || dist > MOVE_MIN_CM;
    const status = t.Derailed || t.Status === "Derailed" || autoErr ? "error"
                 : t.Status === "Manual Driving" ? "driven"
                 : t.Docking && t.Docking !== "TDS_None" ? "docking"
                 : isMoving ? "moving" : "stopped";
    const stops = (t.TimeTable || []).map((s, i) => ({ name: s.StationName, next: i === t.TimeTableIndex }));
    const grouped = {};
    for (const car of t.Vehicles || []) for (const i of car.Inventory || []) if (i.Amount > 0) grouped[i.Name] = (grouped[i.Name] || 0) + i.Amount;
    const cars = t.Vehicles || [];
    const locos = cars.filter(c => /Locomotive/i.test(c.ClassName)).length;
    return {
      id, type: "Train", name: t.Name, status, error: t.Derailed ? "Derailed" : autoErr || t.Status, speed, derailed: !!t.Derailed,
      errCode: `${t.SelfDriving || ""} ${t.Path || ""}`,
      consist: cars.length ? `${locos} loco${locos === 1 ? "" : "s"}+${cars.length - locos} car${cars.length - locos === 1 ? "" : "s"}` : "",
      route: stops, nextStop: stops.find(s => s.next)?.name || t.TrainStation || "",
      autopilot: t.Status === "Self-Driving", driver: t.Status === "Manual Driving" ? "(manual)" : "",
      mass: t.TotalMass, payload: t.PayloadMass, maxPayload: t.MaxPayloadMass, power: t.PowerInfo, cars: cars.length, trainStatus: t.Status,
      items: Object.entries(grouped).map(([name, amount]) => itemOf(name, amount)),
      fill: t.MaxPayloadMass ? t.PayloadMass / t.MaxPayloadMass : 0,
      loc: t.location, rot: headingToCanvas(t.location.rotation), rail: true,
    };
  }

  // Drones: status comes from the home port; cargo needs the patched FRM (Inventory on getDrone)
  // port states while the drone itself isn't flying (speed ~0); a flying drone is always "moving"
  const DRONE_STATUS = { "En Route": "docking", "Taking Off": "docking", "Docking": "docking", "Docked": "stopped",
                         "Loading": "docking", "Unloading": "docking", "Not Enough Fuel": "error", "Cannot Unload": "error" };
  function fromDrone(d) {
    const id = d.ID || "Drone_" + d.HomeStation;
    travelled(id, d.location);
    const port = dronePorts.find(p => p.Name === d.HomeStation);
    const portStatus = port?.DroneStatus || "";
    const speed = typeof d.FlyingSpeed === "number" ? d.FlyingSpeed : null;
    const flying = speed > 1;
    // A drone idle at its nearest home port has a full buffer, not an unloading error.
    const homeD = port?.location && d.location ? Math.hypot(d.location.x - port.location.x, d.location.y - port.location.y) : Infinity;
    const atHome = !flying && homeD < 2500 && nearestStation({ air: true, loc: d.location }).name === port.Name;
    let status = portStatus === "Cannot Unload" && atHome ? "stopped" : DRONE_STATUS[portStatus] === "error" ? "error" : flying ? "moving" : DRONE_STATUS[portStatus] || "stopped";
    const dest = d.CurrentDestination && d.CurrentDestination !== "No Destination" ? d.CurrentDestination : "";
    const stops = [d.HomeStation, d.HasPairedStation ? d.PairedStation : null].filter(Boolean);
    const inv = (d.Inventory || []).filter(i => i.Amount > 0);
    return {
      id, type: "Drone", name: d.Name, status, error: portStatus, speed, home: d.HomeStation, dest,
      route: stops.map(s => ({ name: s, next: s === dest })), nextStop: dest,
      autopilot: true, driver: "",
      items: inv.map(i => itemOf(i.Name, i.Amount)),
      fill: Math.min(1, inv.reduce((a, i) => a + i.Amount / (i.MaxAmount || i.Amount), 0) / TYPES.Drone.slots),
      loc: d.location, rot: headingToCanvas(d.location.rotation), rail: false, air: true,
    };
  }

  // fluids (by the game's item list) are shown in m³
  const itemOf = (name, amount) => fluidSet.has(name) ? { name, amount, unit: "m³" } : { name, amount };

  function nearestStation(v) {
    let best = null, bd = Infinity;
    for (const s of v.rail ? trainStations : v.air ? dronePorts : truckStations) {
      const d = Math.hypot(s.location.x - v.loc.x, s.location.y - v.loc.y);
      if (d < bd) { bd = d; best = s; }
    }
    return best ? { name: best.Name, dist: bd / 100 } : { name: "", dist: Infinity };
  }
  const atStation = (v, s) => v.loc && s.location && Math.hypot(v.loc.x - s.location.x, v.loc.y - s.location.y) < 2500;
  const cargoItemText = i => i.unit ? `${i.name} ${Math.round(i.amount).toLocaleString()} ${i.unit}` : `${i.name} ×${i.amount}`;
  const cargoText = v => v.items.map(cargoItemText).join(", ");
  const fillBucket = v => v.fill <= 0 ? "empty" : v.fill >= 0.999 ? "full" : "partial";

  // ---- columns: sort value, cell, and the filter that lives under the header ----------
  // vehicle images from satisfactory.wiki.gg (downloaded to ./img)
  const TYPE_IMG = { "Factory Cart": "factory-cart", "Tractor": "tractor", "Truck": "truck", "Fluid Truck": "fluid-truck", "Explorer": "explorer",
                     "Cyber Wagon": "cyber-wagon", "Train": "train", "Drone": "drone" };
  const typeImg = (type, golden) => `<img class="vimg" src="/img/${golden ? "golden-factory-cart" : TYPE_IMG[type] || "factory-cart"}.png" alt="">`;
  const uniq = arr => [...new Set(arr.filter(Boolean))].sort((a, b) => a.localeCompare(b));
  // every item in the game (items.json, extracted from the game's CommunityResources/Docs/en-US.json);
  // items not on any vehicle right now are dimmed but still selectable
  function cargoOptions() {
    const onboard = new Set(vehicles.flatMap(v => v.items.map(i => i.name)));
    const known = new Map(gameItems.map(i => [i.name, i.kind]));
    for (const n of onboard) if (!known.has(n)) known.set(n, "solid");   // modded items etc.
    const opt = (name, kind) => ({ value: name, label: esc(name), group: kind === "fluid" ? "Fluids" : "Items", dim: !onboard.has(name) });
    const all = [...known].map(([n, k]) => opt(n, k)).sort((a, b) => a.value.localeCompare(b.value));
    return [{ value: "__loaded", label: "Loaded (any cargo)", group: "" }, { value: "__empty", label: "Empty", group: "" },
            ...all.filter(o => o.group === "Items"), ...all.filter(o => o.group === "Fluids")];
  }

  // one station list shared by the Next stop, Route and Nearest station filters
  function stationOptions() {
    return uniq([...vehicles.flatMap(v => [v.nextStop, ...(v.route || []).map(w => w.name)]),
                 ...truckStations.map(s => s.Name), ...trainStations.map(s => s.Name), ...dronePorts.map(s => s.Name)])
      .map(s => ({ value: s, label: esc(s) }));
  }
  const textMatch = (hay, q) => q.toLowerCase().split(/\s+/).filter(Boolean).every(t => hay.toLowerCase().includes(t));
  function vehicleName(v) {
    const name = (v.name || "").trim();
    if (name && !/^(Factory Cart™?|Golden Factory Cart™?|Tractor|Truck|Fluid Truck|Explorer|Cyber Wagon|Train|Drone)$/.test(name)) return name;
    if (v.type === "Drone" && v.home && v.home !== "None") return `Drone from ${v.home}`;
    const stop = (v.nextStop || "").trim();
    if (stop && !["None", "No Destination", "No Station", "PathName"].includes(stop))
      return `${v.type} going to ${stop}`;
    return `${v.type} ${shortId(v.id)}`;
  }
  const fuelNumber = n => n.toLocaleString(undefined, { maximumSignificantDigits: 4 });
  function fuelDetails(v) {
    if (v.type === "Train") return { note: "Trains use electricity, not vehicle fuel." };
    if (v.type === "Factory Cart") return { note: "Factory carts do not need fuel." };
    if (v.type === "Drone") {
      const f = dronePorts.find(p => p.Name === v.home)?.ActiveFuel;
      const name = f && f.FuelName && f.FuelName !== "N/A" ? f.FuelName : "";
      const rate = name && Number.isFinite(f.EstimatedFuelCostRate) && f.EstimatedFuelCostRate > 0 ? f.EstimatedFuelCostRate : null;
      return { name, rate, note: rate === null ? "No active fuel estimate is available from the home port."
        : "The home port's estimated fuel supply rate for continuous trips." };
    }
    const names = [...new Set((v.fuel || []).map(f => f.Name).filter(Boolean))];
    const name = names.length === 1 ? names[0] : "";
    const energy = gameItems.find(i => i.name === name)?.energy;
    const mw = Number.isFinite(v.fuelUse) && v.fuelUse >= 0 ? v.fuelUse : null;
    const converted = name && Number.isFinite(energy) && energy > 0 && mw !== null ? mw * 60 / energy : null;
    const rate = Number.isFinite(converted) ? converted : null;
    const note = `${mw === null ? "FRM's fuel consumption value is unavailable." : `FRM reports ${fuelNumber(mw)} MW.`} ` +
      (rate === null ? "An items/min estimate requires one known fuel in the fuel slot and its energy value. "
        : "Converted using the fuel slot item's energy value. ") +
      "This is not a measured average and may not reflect vehicle activity. The fuel slot may not be the item currently burning.";
    return { name, rate, note };
  }
  const fuelFilterValue = v => fuelDetails(v).name || "";
  function fuelOptions() {
    const names = uniq([...vehicles.map(fuelFilterValue), ...vgroups.flatMap(g => g.filters.fuel)]);
    return names.map(n => ({ value: n, label: icon(n, "icon sm") + esc(n) }));
  }

  const COLS = [
    { key: "id", label: "Vehicle", val: vehicleName,
      // name (two lines at most, hover for the rest), then the ID the maps show and a train's makeup
      cell: v => { const name = vehicleName(v), id = shortId(v.id), sub = [name.endsWith(id) ? "" : id, v.consist].filter(Boolean).join(" · ");
        return `<span class="vname">${esc(name)}</span>${sub ? `<span class="sub muted">${esc(sub)}</span>` : ""}`; },
      cls: "vid",
      filter: { kind: "text", placeholder: "#id or name", test: (v, q) => textMatch(vehicleName(v) + " " + shortId(v.id), q) } },
    { key: "type", label: "Type", val: v => v.type,
      cell: v => `<span class="type" title="${v.golden ? "Golden Factory Cart" : esc(v.type)}">${typeImg(v.type, v.golden)}${esc(v.type)}</span>`,
      filter: { kind: "multi", all: "All types", options: () => Object.keys(TYPES).map(t => ({ value: t, label: `${typeImg(t)}${t}` })), get: v => v.type } },
    { key: "status", label: "Status", val: v => STATUS_ORDER[v.status],
      cell: v => {
        const at = v.status === "docking" ? nearestStation(v) : null;   // the game already points "next stop" past a station while docking there
        const where = at && at.name && at.dist < 60 ? ` <span class="muted">at ${esc(at.name)}</span>` : "";
        return `<span class="pill s-${v.status}" title="${esc(v.error)}">${v.status === "error" ? esc(v.error) : STATUS_LABEL[v.status]}</span>${where}`;
      },
      filter: { kind: "multi", all: "All statuses", options: () => STATUS.map(s => ({ value: s, label: `<span style="color:${STATUS_COLOR[s]}">●</span> ${STATUS_LABEL[s]}` })), get: v => v.status } },
    { key: "speed", label: "km/h", title: "Speed (km/h)", num: true, optional: () => hasSpeed, val: v => v.speed ?? -1,
      cell: v => v.speed === null ? `<span class="muted">—</span>` : v.speed.toFixed(0),
      filter: { kind: "select", all: "Any speed", options: () => [{ value: "stopped", label: "Stopped (≤1)" }, { value: "moving", label: "Moving (>1)" }],
        test: (v, q) => Number.isFinite(v.speed) && (q === "moving" ? v.speed > 1 : v.speed <= 1) } },
    { key: "fuel", label: "Fuel", cls: "fuel", title: "Estimated fuel per minute; hover for details", val: v => fuelDetails(v).rate ?? -1,
      cell: v => {
        const { name, rate } = fuelDetails(v);
        const text = rate == null ? "—/min" : `~${fuelNumber(rate)}/min`;
        return name ? `<span class="with-icon" aria-label="${esc(`${name} ${text}`)}">${icon(name, "icon sm")}${text}</span>`
          : `<span class="muted">—</span>`;
      },
      filter: { kind: "multi", all: "Any fuel", search: true, searchLabel: "Find fuel…", options: fuelOptions, get: fuelFilterValue } },
    { key: "next", label: "Next stop", val: v => v.nextStop,
      cell: v => v.route === null ? `<span class="muted">n/a</span>` : v.nextStop ? esc(v.nextStop) : `<span class="muted">—</span>`,
      filter: { kind: "multi", all: "Any stop", unit: "stations", search: true, options: stationOptions, get: v => v.nextStop } },
    { key: "route", label: "Route", val: v => (v.route || []).map(w => w.name).join(" "),
      cell: v => {
        if (v.route === null) return `<span class="muted" title="Stock FRM reports every route as the placeholder &quot;PathName&quot;">needs patched FRM</span>`;
        if (!v.route.length) return `<span class="muted">no route</span>`;
        return `<span class="route">${v.route.map(w => w.next ? `<span class="next">${esc(w.name)}</span>` : esc(w.name)).join(" → ")}</span>`;
      },
      filter: { kind: "multi", all: "Any station", unit: "stations", search: true, modes: true, options: stationOptions,
        getMany: v => (v.route || []).map(w => w.name) } },
    { key: "cargo", label: "Cargo", cls: "cargo", val: v => cargoText(v),
      cell: v => v.items.length ? v.items.map(i => `<span class="with-icon">${icon(i.name, "icon sm")}${esc(cargoItemText(i))}</span>`).join(", ") : `<span class="muted">empty</span>`,
      filter: { kind: "multi", all: "Any cargo", unit: "selected", search: true, modes: true, modeLabel: "Carrying", searchLabel: "Find item…",
        options: cargoOptions, getMany: v => [v.items.length ? "__loaded" : "__empty", ...v.items.map(i => i.name)] } },
    { key: "fill", label: "Fill", num: true, fitContent: true, val: v => v.fill,
      cell: v => `<span class="cell-split"><span class="fill"><i style="width:${(v.fill * 100).toFixed(0)}%"></i></span><span>${(v.fill * 100).toFixed(0)}%</span></span>`,
      filter: { kind: "select", all: "Any", options: () => [{ value: "empty", label: "Empty" }, { value: "partial", label: "Partial" }, { value: "full", label: "Full" }],
        test: (v, q) => fillBucket(v) === q } },
    { key: "near", label: "Nearest", title: "Nearest station", val: v => nearestStation(v).name,
      cell: v => { const n = nearestStation(v); return n.name ? `${esc(n.name)} <span class="muted">${n.dist < 1000 ? n.dist.toFixed(0) + " m" : (n.dist / 1000).toFixed(1) + " km"}</span>` : `<span class="muted">—</span>`; },
      filter: { kind: "multi", all: "Any station", unit: "stations", search: true, options: stationOptions, get: v => nearestStation(v).name } },
    { key: "auto", label: "Auto", title: "Autopilot", val: v => v.autopilot ? 1 : 0, cell: v => v.autopilot ? "on" : `<span class="muted">off</span>`,
      filter: { kind: "select", all: "Any", options: () => [{ value: "on", label: "On" }, { value: "off", label: "Off" }], test: (v, q) => v.autopilot === (q === "on") } },
  ];
  const cols = () => COLS.filter(c => !c.optional || c.optional());

  // ---- one table per vehicle category ---------------------------------------------------
  // Drones, Land vehicles (trucks, tractors, explorers, carts, cyber wagons…) and Trains each get their own table,
  // with their own sort, filters and column widths. Columns that say nothing for a category are left out:
  // Type only where types are mixed (Land), Nearest only for Land (see LAND note below).
  const VGROUPS = [
    { key: "drone", title: "Drones", icon: typeImg("Drone"), has: v => v.type === "Drone",
      cols: ["id", "status", "speed", "fuel", "next", "route", "cargo", "fill", "auto"], sort: "id" },
    // LAND / Nearest: manually driven vehicles (Explorers, carts, parked trucks) have no route or next stop, so the
    // nearest station and its distance is the only "where is it" hint they get; autopilot trucks keep it as a
    // "which station am I closest to" check. Drones and trains always have Home / Paired / timetable stops.
    { key: "land", title: "Land vehicles", icon: typeImg("Truck"), has: v => v.type !== "Drone" && v.type !== "Train",
      cols: ["id", "type", "status", "speed", "fuel", "next", "route", "cargo", "fill", "near", "auto"], sort: "type" },
    { key: "train", title: "Trains", icon: typeImg("Train"), has: v => v.type === "Train",
      cols: ["id", "status", "speed", "fuel", "next", "route", "cargo", "fill", "auto"], sort: "id" },
  ];
  const vgroups = [];   // filled in init(): { …VGROUPS entry, root, wrap, table, sortRow, filterRow, colgroup, tbody, filters, sort, … }
  const loadJSON = (k, d) => { try { const v = JSON.parse(localStorage.getItem(k)); return v ?? d; } catch { return d; } };
  const saveJSON = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} };
  function loadGroupFilters(key) {
    const saved = loadJSON("vt.filters." + key, null) ?? (key === "land" ? loadJSON("vt.filters2", null) : null);
    try {
      const f = { ...freshFilters(), ...(saved || {}) };
      const legacyCargo = { loaded: "__loaded", empty: "__empty" };
      if (typeof f.cargo === "string") f.cargo = f.cargo ? [legacyCargo[f.cargo] || f.cargo.replace(/^item:/, "")] : [];
      if (f.speed === "unknown") f.speed = "";
      for (const k of MULTI_KEYS) if (!Array.isArray(f[k])) f[k] = f[k] && typeof f[k] === "string" && k !== "route" ? [f[k]] : [];
      f.fuel = f.fuel.filter(x => !["__electric", "__no_fuel", "__unknown"].includes(x));
      return f;
    } catch { return freshFilters(); }
  }
  const saveFilters = g => saveJSON("vt.filters." + g.key, g.filters);
  const groupOf = el => { const box = el && el.closest(".vt-group[data-vg]"); return box ? vgroups.find(g => g.key === box.dataset.vg) : null; };
  const rowEl = id => root.querySelector(`.vt-body tr[data-id="${CSS.escape(String(id))}"]`);

  // ---- filtering ------------------------------------------------------------------
  const isActive = (g, c) => { const f = g.filters[c.key]; return Array.isArray(f) ? f.length > 0 : !!f; };
  function matchesFilter(g, v, c) {
    const q = g.filters[c.key];
    if (c.filter.kind !== "multi") return c.filter.test(v, q);
    const vals = c.filter.getMany ? c.filter.getMany(v) : [c.filter.get(v)];
    const all = c.filter.modes && g.filters[c.key + "Mode"] === "all";
    return all ? q.every(x => vals.includes(x)) : q.some(x => vals.includes(x));
  }
  function passes(g, v, ignoreKey) {
    for (const c of g.cols()) {
      if (!c.filter || c.key === ignoreKey || !isActive(g, c)) continue;
      if (!matchesFilter(g, v, c)) return false;
    }
    return true;
  }
  const groupRows = g => vehicles.filter(g.has);
  const groupVisible = g => groupRows(g).filter(v => passes(g, v));
  const visible = () => vgroups.length ? vgroups.flatMap(groupVisible) : vehicles;
  const groupActive = g => g.cols().some(c => c.filter && isActive(g, c));

  // ---- header: sort row + filter row ---------------------------------------------------
  function renderHead(g) {
    const cs = g.cols(), sig = cs.map(c => c.key).join();
    if (sig !== g.headSig) {   // (re)build both rows only when the column set changes, so inputs keep focus
      g.headSig = sig;
      g.sortRow.innerHTML = cs.map(c => `<th data-key="${c.key}" class="${c.num ? "num" : ""}"></th>`).join("");
      g.filterRow.innerHTML = cs.map(c => {
        if (!c.filter) return `<th></th>`;
        if (c.filter.kind === "text") return `<th data-f="${c.key}"><input class="f-input" type="search" data-f="${c.key}" placeholder="${esc(c.filter.placeholder)}"></th>`;
        if (c.filter.kind === "select") return `<th data-f="${c.key}"><select class="f-select" data-f="${c.key}"></select></th>`;
        return `<th data-f="${c.key}"><button class="f-multi" data-f="${c.key}"></button></th>`;
      }).join("");
      g.layoutPending = true;
    }
    for (const th of g.sortRow.children) {
      const c = COLS.find(x => x.key === th.dataset.key);
      th.classList.toggle("sorted", g.sort.key === c.key);
      th.title = c.title || "";
      th.innerHTML = `${c.label}${g.sort.key === c.key ? `<span class="arrow">${g.sort.dir > 0 ? "▲" : "▼"}</span>` : ""}<span class="rz" data-rz="${c.key}" title="Drag to resize · double-click to fit"></span>`;
    }
    renderFilterControls(g);
  }

  // ---- column widths (resizable, remembered per table) ------------------------------------
  const MAX_AUTO_W = 320, MIN_W = 48;
  function applyWidths(g) {
    const cs = g.cols();
    const ws = cs.map(c => g.userWidths[c.key] || g.autoWidths[c.key] || 100);
    const flexible = cs.map((c, i) => c.fitContent ? -1 : i).filter(i => i >= 0);
    const available = g.wrap.clientWidth - 2 - ws.reduce((sum, w, i) => sum + (flexible.includes(i) ? 0 : w), 0);
    const settled = settleWidths(flexible.map(i => ws[i]), available, flexible.findIndex(i => cs[i].key === g.resizingKey));
    flexible.forEach((i, j) => { ws[i] = settled[j]; });
    g.colgroup.innerHTML = cs.map((c, i) => `<col data-col="${c.key}" style="width:${ws[i]}px">`).join("");
    g.table.style.width = ws.reduce((a, b) => a + b, 0) + "px";
    g.table.classList.add("fixed");
  }

  const MIN_COL_W = { route: 74, next: 74, near: 74, cargo: 70, id: 110, type: 104, status: 88,
                      speed: 62, fuel: 108, fill: 88, auto: 50 };
  function layoutColumns(g) {
    if (!g.layoutPending || !groupRows(g).length || !g.wrap.clientWidth) return;
    g.layoutPending = false;
    const t = g.table;
    t.classList.remove("fixed"); t.classList.add("measuring"); t.style.width = "auto"; g.colgroup.innerHTML = "";
    for (const th of g.sortRow.children)
      g.autoWidths[th.dataset.key] = Math.min(MAX_AUTO_W, Math.max(MIN_W, MIN_COL_W[th.dataset.key] || 0, th.offsetWidth));
    t.style.width = "max-content";
    for (const th of g.sortRow.children) if (COLS.find(c => c.key === th.dataset.key)?.fitContent)
      g.autoWidths[th.dataset.key] = Math.ceil(th.getBoundingClientRect().width);
    t.classList.remove("measuring");
    const keys = g.cols().map(c => c.key), avail = g.wrap.clientWidth - 2;
    const total = () => keys.reduce((a, k) => a + (g.userWidths[k] || g.autoWidths[k]), 0);
    let over = total() - avail;
    const shrink = keys.filter(k => k in MIN_COL_W && !g.userWidths[k] && !COLS.find(c => c.key === k)?.fitContent);
    for (let pass = 0; over > 0 && pass < 4; pass++) {
      const room = shrink.map(k => Math.max(0, g.autoWidths[k] - MIN_COL_W[k])), sum = room.reduce((a, b) => a + b, 0);
      if (!sum) break;
      shrink.forEach((k, i) => { g.autoWidths[k] -= Math.round(Math.min(room[i], over * room[i] / sum)); });
      over = total() - avail;
    }
    applyWidths(g);
  }

  function fitColumn(g, key) {   // double-click: size to the longest cell content
    const i = g.cols().findIndex(c => c.key === key); if (i < 0) return;
    const probe = document.createElement("span");
    probe.style.cssText = "position:absolute;visibility:hidden;white-space:nowrap;font:14px 'Segoe UI',system-ui,sans-serif";
    document.body.appendChild(probe);
    let w = g.sortRow.children[i].scrollWidth;
    for (const tr of g.tbody.querySelectorAll("tr[data-id]")) { probe.innerHTML = tr.children[i].innerHTML; w = Math.max(w, probe.offsetWidth + 22); }
    probe.remove();
    g.userWidths[key] = Math.max(MIN_W, Math.ceil(w));
    saveJSON("vt.widths." + g.key, g.userWidths);
    applyWidths(g);
  }

  function bindResizeEvents(g) {
    g.sortRow.addEventListener("mousedown", e => {
      const h = e.target.closest(".rz"); if (!h) return;
      e.preventDefault(); e.stopPropagation(); closePopover();
      const key = h.dataset.rz, col = g.colgroup.querySelector(`col[data-col="${key}"]`);
      const startX = e.clientX, startW = col.getBoundingClientRect().width || parseFloat(col.style.width);
      g.resizingKey = key; h.classList.add("dragging"); document.body.classList.add("resizing");
      const move = ev => { g.userWidths[key] = Math.max(MIN_W, Math.round(startW + ev.clientX - startX)); applyWidths(g); };
      const up = () => {
        removeEventListener("mousemove", move); removeEventListener("mouseup", up);
        h.classList.remove("dragging"); document.body.classList.remove("resizing"); g.resizingKey = null; applyWidths(g);
        saveJSON("vt.widths." + g.key, g.userWidths);
        g.justResized = true; setTimeout(() => g.justResized = false, 0);   // swallow the click that follows
      };
      addEventListener("mousemove", move); addEventListener("mouseup", up);
    });
    g.sortRow.addEventListener("dblclick", e => { const h = e.target.closest(".rz"); if (h) { e.stopPropagation(); fitColumn(g, h.dataset.rz); } });
    let lastWrapW = 0;
    new ResizeObserver(() => {
      const w = g.wrap.clientWidth;
      if (!w) return;   // hidden tab or empty group
      if (Math.abs(w - lastWrapW) > 40) { lastWrapW = w; g.layoutPending = true; layoutColumns(g); }
      else if (g.table.classList.contains("fixed")) applyWidths(g);
    }).observe(g.wrap);
  }

  function renderFilterControls(g) {
    for (const c of g.cols()) {
      if (!c.filter) continue;
      const th = g.filterRow.querySelector(`th[data-f="${c.key}"]`); if (!th) continue;
      th.classList.toggle("active", isActive(g, c));
      const el = th.querySelector("[data-f]");
      if (c.filter.kind === "text") {
        if (document.activeElement !== el && el.value !== g.filters[c.key]) el.value = g.filters[c.key];
        el.classList.toggle("f-active", isActive(g, c));
      } else if (c.filter.kind === "select") {
        const opts = c.filter.options(), cur = g.filters[c.key];
        if (cur && !opts.some(o => o.value === cur)) opts.push({ value: cur, label: cur.replace(/^item:/, "") + " (none now)" });
        let html = `<option value="">${c.filter.all}</option>`, group = null;
        for (const o of opts) {
          if (o.group !== group) { if (group) html += `</optgroup>`; if (o.group) html += `<optgroup label="${esc(o.group)}">`; group = o.group; }
          html += `<option value="${esc(o.value)}">${esc(o.label)}</option>`;
        }
        if (group) html += `</optgroup>`;
        if (el.dataset.html !== html) { el.innerHTML = html; el.dataset.html = html; }
        el.value = cur;
        el.classList.toggle("f-active", isActive(g, c));
      } else {
        const sel = g.filters[c.key];
        const one = sel.length === 1 && (c.filter.options().find(o => o.value === sel[0])?.label.replace(/<[^>]+>/g, "").replace(/&amp;/g, "&").trim() || sel[0]);
        const mode = c.filter.modes && sel.length > 1 ? (g.filters[c.key + "Mode"] === "all" ? " (all)" : " (any)") : "";
        el.innerHTML = `<span>${sel.length === 0 ? c.filter.all : sel.length === 1 ? esc(one) : `${sel.length} ${c.filter.unit || "selected"}${mode}`}</span>`;
        el.title = sel.join(", ");
        el.classList.toggle("f-active", isActive(g, c));
      }
    }
    const all = groupRows(g).length, n = groupVisible(g).length;
    g.count.textContent = groupActive(g) ? `${n} of ${all}` : `${all}`;
  }

  function bindFilterEvents(g) {
    g.sortRow.addEventListener("click", e => {
      const th = e.target.closest("th"); if (!th || g.justResized || e.target.closest(".rz")) return;
      const k = th.dataset.key;
      g.sort = g.sort.key === k ? { key: k, dir: -g.sort.dir } : { key: k, dir: 1 };
      renderHead(g); renderTable(g);
    });
    g.filterRow.addEventListener("input", e => {
      const k = e.target.dataset.f; if (!k || e.target.tagName !== "INPUT") return;
      g.filters[k] = e.target.value.trim(); applyFilters();
    });
    g.filterRow.addEventListener("change", e => {
      const k = e.target.dataset.f; if (!k || e.target.tagName !== "SELECT") return;
      g.filters[k] = e.target.value; applyFilters();
    });
    g.filterRow.addEventListener("click", e => {
      const b = e.target.closest(".f-multi"); if (!b) return;
      popKey === b.dataset.f && popGroup === g ? closePopover() : openPopover(g, b.dataset.f, b);
    });
  }

  // multi-select popover (fixed-position so the scrolling table doesn't clip it), shared by all vehicle tables
  let popover, popKey = null, popGroup = null;
  function openPopover(g, key, anchor) {
    popGroup = g; popKey = key;
    popover.dataset.key = "";
    const r = anchor.getBoundingClientRect(), p = popover;
    p.style.left = Math.min(r.left, innerWidth - 330) + "px"; p.style.top = r.bottom + 4 + "px";
    p.classList.add("open"); renderPopover();
    p.querySelector(".pop-search")?.focus();
  }
  function closePopover() { popKey = null; popGroup = null; popSearch = ""; popover.dataset.key = ""; popover.classList.remove("open"); }
  let popSearch = "";
  function renderPopover() {
    const g = popGroup; if (!g) return;
    const c = COLS.find(x => x.key === popKey), counts = {};
    for (const v of groupRows(g)) if (passes(g, v, popKey)) {
      for (const k of new Set(c.filter.getMany ? c.filter.getMany(v) : [c.filter.get(v)])) counts[k] = (counts[k] || 0) + 1;
    }
    const p = popover, q = popSearch.toLowerCase();
    const items = c.filter.options().filter(o => !q || o.label.replace(/<[^>]+>/g, "").toLowerCase().includes(q));
    let group;
    const listHtml = items.map(o => {
      const head = o.group && o.group !== group ? `<div class="pop-group">${esc(o.group)}</div>` : "";
      group = o.group;
      const dim = "dim" in o ? o.dim : !counts[o.value];
      return head + `<label class="${dim ? "empty" : ""}"><input type="checkbox" value="${esc(o.value)}" ${g.filters[popKey].includes(o.value) ? "checked" : ""}>${o.label}<span class="n">${counts[o.value] || 0}</span></label>`;
    }).join("") || `<div class="muted" style="padding:6px 8px;font-size:12px">No matches</div>`;
    if (p.dataset.key !== g.key + ":" + popKey) {
      p.dataset.key = g.key + ":" + popKey;
      const mode = c.filter.modes ? `<div class="pop-mode">${c.filter.modeLabel || "Route includes"}
        <label><input type="radio" name="pm" value="any">any</label><label><input type="radio" name="pm" value="all">all</label> selected</div>` : "";
      p.innerHTML = (c.filter.search ? `<input class="f-input pop-search" type="search" placeholder="${c.filter.searchLabel || "Find station…"}">` : "") + mode +
        `<div class="pop-list"></div><div class="pop-foot"><button data-act="all">Show all</button><button data-act="close">Done</button></div>`;
    }
    p.querySelector(".pop-list").innerHTML = listHtml;
    const rm = p.querySelector(`input[name="pm"][value="${g.filters[popKey + "Mode"] || "any"}"]`); if (rm) rm.checked = true;
  }
  function bindPopoverEvents() {
    popover.addEventListener("input", e => {
      if (!e.target.classList.contains("pop-search")) return;
      popSearch = e.target.value; renderPopover();
    });
    popover.addEventListener("change", e => {
      const g = popGroup; if (!g) return;
      if (e.target.name === "pm") { g.filters[popKey + "Mode"] = e.target.value; applyFilters(); return; }
      if (e.target.type !== "checkbox") return;
      const list = g.filters[popKey], i = list.indexOf(e.target.value);
      e.target.checked ? i < 0 && list.push(e.target.value) : i >= 0 && list.splice(i, 1);
      applyFilters();
    });
    popover.addEventListener("click", e => {
      const a = e.target.dataset.act, g = popGroup;
      if (a === "all" && g) { g.filters[popKey] = []; applyFilters(); }
      if (a === "close") closePopover();
    });
    document.addEventListener("mousedown", e => { if (popKey && !popover.contains(e.target) && !e.target.closest(".f-multi")) closePopover(); });
    $("tableWrap").addEventListener("scroll", closePopover);
    addEventListener("resize", closePopover);
  }

  function applyFilters() {
    for (const g of vgroups) saveFilters(g);
    if (followId && !visible().some(v => v.id === followId)) followId = null;
    renderVehicleTables();
  }

  // ---- body -------------------------------------------------------------------------
  function renderTable(g) {
    const cs = g.cols(), col = cs.find(c => c.key === g.sort.key) || cs[0];
    const rows = groupVisible(g).sort((a, b) => {
      const va = col.val(a), vb = col.val(b);
      const r = typeof va === "number" && typeof vb === "number" ? va - vb : String(va).localeCompare(String(vb), undefined, { numeric: true });
      return r * g.sort.dir || idNum(a) - idNum(b);   // tie-break on the shown vehicle ID (always ascending)
    });
    g.tbody.innerHTML = rows.map(v =>
      `<tr data-id="${esc(v.id)}" class="${v.id === hoverId || v.id === followId ? "hl" : ""}${cargoOpen.has(v.id) ? " cargo-open" : ""}">${cs.map((c, i) =>
        `<td class="${c.num ? "num" : ""} ${c.cls || ""}"><div class="cell">${c.cell(v)}</div>${i === 0 ? `<span class="rh" title="Drag to resize rows · double-click to reset"></span>` : ""}</td>`).join("")}</tr>`).join("")
      || `<tr><td colspan="${cs.length}" class="muted">${groupRows(g).length ? "No vehicles match the filters." : "No vehicles found."}</td></tr>`;
  }
  // show a group's table only when it has vehicles; header counts and the panel's "Clear filters" state
  function renderVehicleTables() {
    let shown = 0;
    for (const g of vgroups) {
      const n = groupRows(g).length;
      g.root.hidden = !n;
      if (!n) continue;
      shown++;
      renderHead(g); renderTable(g); layoutColumns(g);
    }
    $("vtEmpty").hidden = shown > 0 || !vehicles.length ? true : false;
    if (!vehicles.length) $("vtEmpty").hidden = false;
    const vis = visible().length;
    $("fCount").textContent = vgroups.some(groupActive) ? `${vis} of ${vehicles.length}` : `${vehicles.length}`;
    $("fClear").disabled = !vgroups.some(groupActive);
    applyRowHeight();
  }
  // ---- row height (fixed, resizable, remembered; shared by all vehicle tables) ----------------
  const ROW_H_DEFAULT = 60, ROW_H_MIN = 30, ROW_H_MAX = 220, LINE_H = 19.6;
  let rowH = (() => { try { return +localStorage.getItem("vt.rowh") || ROW_H_DEFAULT; } catch { return ROW_H_DEFAULT; } })();
  function applyRowHeight() {
    for (const g of vgroups) {
      g.table.style.setProperty("--row-h", rowH + "px");
      g.table.style.setProperty("--row-lines", Math.max(1, Math.floor((rowH - 10) / LINE_H)));
    }
  }
  let rowResized = false;
  const cargoOpen = new Set();
  function bindRowEvents(g) {
    const body = g.tbody;
    body.addEventListener("mouseover", e => { const tr = e.target.closest("tr[data-id]"); setHover(tr ? tr.dataset.id : null); });
    body.addEventListener("mouseleave", () => setHover(null));
    body.addEventListener("mousedown", e => {
      const h = e.target.closest(".rh"); if (!h) return;
      e.preventDefault(); e.stopPropagation();
      const startY = e.clientY, startH = rowH;
      document.body.classList.add("row-resizing");
      const move = ev => { rowH = Math.round(Math.min(ROW_H_MAX, Math.max(ROW_H_MIN, startH + ev.clientY - startY))); applyRowHeight(); };
      const up = () => {
        removeEventListener("mousemove", move); removeEventListener("mouseup", up);
        document.body.classList.remove("row-resizing");
        try { localStorage.setItem("vt.rowh", rowH); } catch {}
        rowResized = true; setTimeout(() => rowResized = false, 0);
      };
      addEventListener("mousemove", move); addEventListener("mouseup", up);
    });
    body.addEventListener("dblclick", e => {
      if (!e.target.closest(".rh")) return;
      rowH = ROW_H_DEFAULT; applyRowHeight(); try { localStorage.removeItem("vt.rowh"); } catch {}
    });

    body.addEventListener("mousemove", e => {
      if (document.body.classList.contains("row-resizing")) return hideCargoPop();
      const td = e.target.closest("td"), tr = td && td.closest("tr[data-id]");
      if (!tr) return hideCargoPop();
      if (td.classList.contains("fuel")) {
        const v = vehicles.find(x => x.id === tr.dataset.id);
        if (!v) return hideCargoPop();
        const { name, note } = fuelDetails(v);
        setCargoPopHtml(`<div class="head">${esc(name || "Fuel")}</div><div class="row"><span>${esc(note)}</span></div>`);
      } else if (td.classList.contains("cargo")) {
        const v = !tr.classList.contains("cargo-open") && vehicles.find(x => x.id === tr.dataset.id);
        if (!v || !v.items.length) return hideCargoPop();
        setCargoPopHtml(`<div class="head">${esc(v.type)} ${esc(shortId(v.id))}${v.consist ? ` (${esc(v.consist)})` : ""} · ${(v.fill * 100).toFixed(0)}% full</div>` +
          v.items.map(i => `<div class="row"><span>${esc(i.name)}</span><b>${i.unit ? Math.round(i.amount).toLocaleString() + " " + i.unit : "×" + i.amount.toLocaleString()}</b></div>`).join(""));
      } else {
        const cell = td.querySelector(".vname") || td.querySelector(".cell");
        if (!cell || (cell.scrollHeight <= cell.clientHeight + 1 && cell.scrollWidth <= cell.clientWidth + 1)) return hideCargoPop();
        setCargoPopHtml(`<div class="row"><span>${esc(cell.innerText.trim())}</span></div>`);
      }
      cargoPop.style.display = "block";
      const r = cargoPop.getBoundingClientRect();
      cargoPop.style.left = Math.min(e.clientX + 14, innerWidth - r.width - 8) + "px";
      cargoPop.style.top = (e.clientY + 18 + r.height > innerHeight ? e.clientY - r.height - 10 : e.clientY + 18) + "px";
    });
    body.addEventListener("mouseleave", hideCargoPop);
    g.wrap.addEventListener("scroll", hideCargoPop);

    // clicking a row follows it on the map (vehicle tracking mode) and toggles that row's cargo open/closed
    body.addEventListener("click", e => {
      const tr = e.target.closest("tr[data-id]"); if (!tr || rowResized || e.target.closest(".rh")) return;
      const id = tr.dataset.id;
      cargoOpen.has(id) ? cargoOpen.delete(id) : cargoOpen.add(id);
      followId = followId === id ? null : id;
      if (followId) startFollow(followId, true); else vmap.stopFollow();
      if (pickedStation) { pickedStation = null; renderStationTables(); }
      renderAllVehicleRows(); hideCargoPop();
    });
  }
  const renderAllVehicleRows = () => { for (const g of vgroups) renderTable(g); };
  function setHover(id) {
    if (id === hoverId) return;
    hoverId = id;
    for (const tr of root.querySelectorAll(".vt-body tr[data-id]")) tr.classList.toggle("hl", tr.dataset.id === hoverId || tr.dataset.id === followId);
  }

  // build the per-category tables inside the Vehicles panel
  function buildVehicleGroups() {
    const host = $("vtGroups");
    for (const def of VGROUPS) {
      const el = document.createElement("div");
      el.className = "vt-group"; el.dataset.vg = def.key; el.hidden = true;
      el.innerHTML = `<div class="vt-subhead"><h3>${def.icon}${esc(def.title)}</h3><span class="hint vg-count"></span></div>
        <div class="table-wrap"><table class="vt-tbl"><colgroup></colgroup><thead><tr class="sort-row"></tr><tr class="filter-row"></tr></thead><tbody class="vt-body"></tbody></table></div>`;
      host.appendChild(el);
      const g = { ...def, root: el, wrap: el.querySelector(".table-wrap"), table: el.querySelector("table"), colgroup: el.querySelector("colgroup"),
        sortRow: el.querySelector(".sort-row"), filterRow: el.querySelector(".filter-row"), tbody: el.querySelector("tbody"), count: el.querySelector(".vg-count"),
        filters: loadGroupFilters(def.key), sort: { key: def.sort, dir: 1 }, userWidths: loadJSON("vt.widths." + def.key, null) ?? (def.key === "land" ? loadJSON("vt.widths", {}) : {}),
        autoWidths: {}, headSig: "", layoutPending: true, resizingKey: null, justResized: false };
      g.cols = () => def.cols.map(k => COLS.find(c => c.key === k)).filter(c => !c.optional || c.optional());
      vgroups.push(g);
      bindResizeEvents(g); bindFilterEvents(g); bindRowEvents(g);
    }
  }

  function renderStats() {
    const counts = Object.fromEntries(STATUS.map(s => [s, 0]));
    vehicles.forEach(v => counts[v.status]++);
    $("statsVeh").innerHTML =
      `<span class="stat"><b>${vehicles.length}</b>vehicles</span>` +
      `<span class="stat" style="color:var(--ok)"><b>${counts.moving}</b>moving</span>` +
      `<span class="stat" style="color:var(--info)"><b>${counts.docking}</b>docking</span>` +
      `<span class="stat muted"><b>${counts.stopped}</b>stopped</span>` +
      (counts.error ? `<span class="stat" style="color:var(--bad)"><b>${counts.error}</b>${counts.error === 1 ? "error" : "errors"}</span>` : "") +
      `<span class="stat"><b>${vehicles.filter(v => v.items.length).length}</b>loaded</span>`;
  }

  let fitted = false;
  async function poll() {
    if (activeTab !== "vehicles") return;
    try {
      const [wheeled, trains, drones, ports] = await Promise.all([getJSON("getVehicles"), getJSON("getTrains").catch(() => []),
        getJSON("getDrone").catch(() => []), getJSON("getDroneStation").catch(() => null)]);
      if (ports) setDronePorts(ports);
      const next = wheeled.map(fromWheeled).concat(trains.map(fromTrain), drones.map(fromDrone));
      const now = performance.now();
      for (const v of next) {
        const p = worldToImg(v.loc.x, v.loc.y), m = motion.get(v.id);
        if (!m) motion.set(v.id, { fx: p.x, fy: p.y, tx: p.x, ty: p.y, frot: v.rot, trot: v.rot, t0: now });
        else { const c = interp(m, now); Object.assign(m, { fx: c.x, fy: c.y, frot: c.rot, tx: p.x, ty: p.y, trot: v.rot, t0: now }); }
      }
      const ids = new Set(next.map(v => v.id));
      for (const id of [...motion.keys()]) if (!ids.has(id)) { motion.delete(id); history.delete(id); }
      vehicles = next;

      hasSpeed = wheeled.some(c => "LocationSource" in c) || trains.length > 0 || drones.length > 0;
      const routesSupported = !wheeled.length || wheeled.some(c => Array.isArray(c.Route));
      const selected = pendingSelection !== null && vehicles.find(v => String(v.id) === pendingSelection);
      if (selected) {
        const defaults = freshFilters(), sg = vgroups.find(g => g.has(selected));
        if (sg) {
          for (const c of sg.cols()) if (c.filter && isActive(sg, c) && !matchesFilter(sg, selected, c)) sg.filters[c.key] = defaults[c.key];
          saveFilters(sg);
        }
        hoverId = null; followId = selected.id; pendingSelection = null; vmap.stopFollow();
        if (!vmap.isOn("v:" + selected.type)) vmap.setLayers({ ["v:" + selected.type]: true });
      }
      banner.style.display = routesSupported && pendingSelection === null ? "none" : "block";
      banner.textContent = pendingSelection !== null ? "The selected vehicle is not available yet." :
        "Route / Next stop for wheeled vehicles need the patched FRM build — this server runs stock FRM, which reports every route as the placeholder \"PathName\". Trains show their timetable either way.";
      setConn(true);
      renderStats(); renderVehicleTables(); renderLayerButtons();
      if (!fitted && vehicles.length) { vmap.autoFit(); fitted = true; }
      if (selected) {
        startFollow(followId, true);
        scrollRowIntoView(rowEl(followId));
      }
    } catch (e) {
      setConn(false, e.message);
    }
  }
  // FRM sends station names with accents double-encoded ("CafÃ©" for "Café"); timetables have them right
  const fixName = s => { try { return typeof s === "string" && /[ÃÂ]/.test(s) ? decodeURIComponent(escape(s)) : s; } catch { return s; } };
  const fixNames = list => (list || []).map(x => x && x.Name ? { ...x, Name: fixName(x.Name) } : x);
  const setDronePorts = ports => {
    dronePorts = fixNames(ports); stationStatus.drone = "ready";
    for (const listener of stationListeners) listener();
  };

  // rail networks: track pieces whose ends meet (within 50 cm) are one network. at(loc) = the network of the track
  // nearest a place (a train, a station), so "can't reach" can tell "on another track" from "same track".
  let railNet = null;
  function buildRailNet(raw) {
    const par = raw.map((_, i) => i), find = i => { while (par[i] !== i) i = par[i] = par[par[i]]; return i; };
    const cells = new Map(), C = 100, key = (x, y, z) => x + "," + y + "," + z;
    raw.forEach((r, i) => [r.location0, r.location1].forEach(p => {
      if (!p) return;
      const cx = Math.round(p.x / C), cy = Math.round(p.y / C), cz = Math.round(p.z / C);
      for (let dx = -1; dx <= 1; dx++) for (let dy = -1; dy <= 1; dy++) for (let dz = -1; dz <= 1; dz++)
        for (const e of cells.get(key(cx + dx, cy + dy, cz + dz)) || [])
          if (Math.hypot(e.p.x - p.x, e.p.y - p.y, e.p.z - p.z) < 50) par[find(i)] = find(e.i);
      const k = key(cx, cy, cz); (cells.get(k) || cells.set(k, []).get(k)).push({ p, i });
    }));
    const pts = raw.flatMap((r, i) => (r.SplineData?.length ? r.SplineData : [r.location0, r.location1]).filter(Boolean).map(p => ({ p, i })));
    return { at(l) {
      let best = null, bd = 3000;   // 30 m
      for (const q of pts) { const d = Math.hypot(q.p.x - l.x, q.p.y - l.y, q.p.z - l.z); if (d < bd) { bd = d; best = q; } }
      return best ? find(best.i) : null;
    } };
  }

  // one line under a vehicle's title when something's wrong
  function vehicleWhy(v) {
    if (v.type === "Train") {
      if (v.derailed) return Pop.why("bad", "Derailed");
      if (v.status !== "error") return "";
      if (!v.route?.length) return Pop.why("bad", "No stops in its timetable");
      if (v.power) { const pw = Pop.powerWhy(v.power); if (pw) return pw; }
      if (/Unreachable|NoPath|NoRoute|InvalidNextStop/i.test(v.errCode)) {
        const name = v.nextStop, st = trainStations.find(s => s.Name === name);
        if (!st) return Pop.why("bad", `Can't reach ${esc(name)}: station not found`);
        const a = railNet?.at(v.loc), b = railNet?.at(st.location);
        const far = v.loc ? ` <small>· ${fmtNum(Math.hypot(st.location.x - v.loc.x, st.location.y - v.loc.y) / 100)} m away</small>` : "";
        if (a != null && b != null && a !== b) return Pop.why("bad", `Can't reach ${esc(name)}: on a different track${far}`);
        return Pop.why("bad", `Can't reach ${esc(name)}: check signals / direction${far}`);
      }
      return Pop.why("bad", esc(trainErr(v.error) || v.error));
    }
    if (v.type === "Drone") {
      const port = dronePorts.find(p => p.Name === v.home);
      if (v.error === "Not Enough Fuel") {
        const fuel = (port?.FuelInventory || []).filter(i => i.Amount > 0);
        return Pop.why("bad", `Not enough fuel: home port has ${fuel.length ? fuel.map(i => `${fmtNum(i.Amount)} ${esc(i.Name)}`).join(", ") : "none"}`);
      }
      if (v.status === "error" && v.error === "Cannot Unload") {
        const names = new Set([v.home, port?.PairedStation, ...(v.route || []).map(s => s.name)]);
        const nearby = dronePorts.filter(p => names.has(p.Name) && atStation(v, p));
        return Pop.why("bad", `Can't unload: ${nearby.length === 1 ? esc(nearby[0].Name) : "port"} is full`);
      }
      return "";
    }
    if (v.status === "error") return Pop.why("bad", esc(trainErr(v.error) || v.error));
    if (v.hasFuel === false && v.autopilot && !v.driver) return Pop.why("bad", "Out of fuel");
    return "";
  }
  // the same, as plain text (Overview's attention list and stuck vehicles)
  const vehicleProblem = v => { const d = document.createElement("div"); d.innerHTML = vehicleWhy(v); return d.textContent || v.error || ""; };
  // one line under a station's title when something's wrong
  function stationWhy(kind, s) {
    const pw = Pop.powerWhy(s.PowerInfo);
    if (pw) return pw;
    if (kind === "drone" && !(s.PairedStation && s.PairedStation !== "None")) return Pop.why("serious", "Not paired with another port");
    return "";
  }
  async function pollStatic() {
    const [ts, rs, ds, ps, rl] = await Promise.allSettled([getJSON("getTruckStation"), getJSON("getTrainStation"), getJSON("getDroneStation"), getJSON("getVehiclePaths"), getJSON("getTrainRails")]);
    for (const [kind, result] of [["truck", ts], ["train", rs], ["drone", ds]])
      stationStatus[kind] = result.status === "fulfilled" ? "ready" : "unavailable";
    if (ts.status === "fulfilled") truckStations = fixNames(ts.value);
    if (rs.status === "fulfilled") trainStations = fixNames(rs.value);
    if (ds.status === "fulfilled") dronePorts = fixNames(ds.value);
    if (ps.status === "fulfilled") paths = ps.value.map(p => ({ cart: /FactoryCart/i.test(p.ClassName), pts: p.PathPoints || [] }));
    if (rl.status === "fulfilled") { rails = rl.value.map(r => ({ pts: r.SplineData?.length ? r.SplineData : [r.location0, r.location1].filter(Boolean) })); railNet = buildRailNet(rl.value); }
    if (vmap) renderLayerButtons();
    for (const listener of stationListeners) listener();
  }

  // drones fly straight between paired ports: one line per pair
  function droneLinks() {
    const byName = new Map(dronePorts.map(p => [p.Name, p])), seen = new Set(), links = [];
    for (const p of dronePorts) {
      const q = byName.get(p.PairedStation); if (!q) continue;
      const key = [p.Name, q.Name].sort().join("|"); if (seen.has(key)) continue;
      seen.add(key); links.push(Object.assign([p.location, q.location], { names: [p.Name, q.Name] }));
    }
    return links;
  }

  function renderLayerButtons() { vmap.renderButtons(); }

  // ---- map ------------------------------------------------------------------------
  // the shared map component (js/map.js) does pan/zoom/layers/coordinates; this tab adds its drawing via draw()
  // vehicles drawn on the map: the table's filters, minus vehicle types switched off in the map's Layers dropdown
  const onMap = () => visible().filter(v => layers["v:" + v.type]);
  // transport network layers, drawn by drawNetwork() on the Vehicles and Overview maps
  const networkLayers = () => [
    { key: "vehPaths", group: "Transport", label: "Vehicle paths", swatch: "background:#f0f4fa", count: () => paths.filter(p => !p.cart).length },
    { key: "cartPaths", group: "Transport", label: "Cart paths", swatch: "background:#d8b48a", count: () => paths.filter(p => p.cart).length },
    { key: "rails", group: "Transport", label: "Train tracks", swatch: "background:#c39cf7", count: () => rails.length },
    { key: "droneRoutes", group: "Transport", label: "Drone routes", swatch: "background:repeating-linear-gradient(90deg,#f9a8d4 0 3px,transparent 3px 5px)", count: () => droneLinks().length },
    { key: "truckStations", group: "Stations", label: "Truck stations", swatch: "background:#f4f4f4;width:9px;height:9px;border-radius:2px", count: () => truckStations.length },
    { key: "trainStations", group: "Stations", label: "Train stations", swatch: "background:#c39cf7;width:9px;height:9px;border-radius:2px", count: () => trainStations.length },
    { key: "dronePorts", group: "Stations", label: "Drone ports", swatch: "background:#f9a8d4;width:9px;height:9px;border-radius:2px", count: () => dronePorts.length },
  ];
  let vmap, canvas, ctx, view;
  function initMap() {
    vmap = new MapView($("vehMap"), {
      storeKey: "vt.layers", animate: () => mapMoving(), fitLabel: "Fit vehicles",
      layerMenu: true, drawsNetwork: true, world: { replaces: ["veh"] },   // its own vehicles (per type) instead of the shared arrows
      // a layer per vehicle type (picture + count), then the transport network; every other kind of thing is in the Layers menu, off
      layers: [...Object.keys(TYPES).map(t => ({ key: "v:" + t, group: "Vehicles", label: t, swatchHtml: typeImg(t),
                legend: "vehicles", count: () => vehicles.filter(v => v.type === t).length })), ...networkLayers()],
      draw: (c, now) => draw(now),
      fitTo: () => { const vs = onMap(); return (vs.length ? vs : vehicles).map(v => worldToImg(v.loc.x, v.loc.y)); },
      onPan: () => { if (followId) { followId = null; vmap.stopFollow(); renderAllVehicleRows(); } },
      onWheel: () => { if (vmap.following?.glide) vmap.following.glide.s1 = null; },   // zooming by hand during the glide onto a vehicle
      onFollow: id => { if (followId && followId !== id) { followId = null; renderAllVehicleRows(); } },   // a player (or another vehicle) took over
      onSpot: (mx, my) => {   // clicking a vehicle on the map follows it (again: stops), like clicking its row
        const hit = vehicleAt(mx, my); if (!hit) return false;
        followId = followId === hit.v.id ? null : hit.v.id;
        if (followId) startFollow(followId, false); else vmap.stopFollow();
        renderAllVehicleRows(); hideCargoPop();
        if (followId) scrollRowIntoView(rowEl(followId));
        return true;
      },
    });
    canvas = vmap.canvas; ctx = vmap.ctx; view = vmap.view;   // screen = img * s + o  (CSS px)

    canvas.addEventListener("mousemove", e => {   // hovering a marker highlights its row
      if (vmap.dragging) return;
      const r = canvas.getBoundingClientRect(), hit = vehicleAt(e.clientX - r.left, e.clientY - r.top);
      setHover(hit ? hit.v.id : null);
      if (hit) scrollRowIntoView(rowEl(hit.v.id));
      else {
        const st = stationAt(e.clientX - r.left, e.clientY - r.top);
        if (st && sgroups.length) {
          const host = $("stGroups"), tr = host.querySelector(`tr[data-st="${CSS.escape(st.s.ID)}"]`);
          for (const row of host.querySelectorAll("tr.hl")) if (row !== tr) row.classList.remove("hl");
          if (tr) { tr.classList.add("hl"); scrollRowIntoView(tr); }
        }
      }
    });
    // what's under the cursor, for the legend (vehicles and stations are drawn by this tab, not as map points)
    vmap.opts.legendAt = (mx, my) => {
      const v = vehicleAt(mx, my), st = stationAt(mx, my);
      return v && (!st || v.d < 7 || v.d <= st.d) ? { set: "vehicles", st: v.v.status } : st ? { key: { truck: "truckStations", train: "trainStations", drone: "dronePorts" }[st.kind] } : null;
    };
    // popup: the vehicle or station under the cursor, whichever is nearer
    vmap.opts.extraTip = (mx, my) => {
      const v = vehicleAt(mx, my), st = stationAt(mx, my);
      return v && (!st || v.d < 7 || v.d <= st.d) ? vehiclePop(v.v) : st ? stationPopHtml(st) : null;   // right on a vehicle: the vehicle
    };
    vmap.opts.goalAt = (mx, my) => {   // what extraTip is about, for the players' directions
      const v = vehicleAt(mx, my), st = stationAt(mx, my);
      return v && (!st || v.d < 7 || v.d <= st.d) ? v.v.loc : st?.s.location;
    };
    canvas.addEventListener("mouseleave", () => { setHover(null); hideCargoPop(); });
  }
  const toScreen = p => vmap.toScreen(p);

  // the map only repaints continuously while something on it moves: a vehicle gliding to its latest position, or the
  // pulsing rings round a focused vehicle and its stops
  function mapMoving() {
    if (hoverId || followId || stHoverStation || pickedStation) return true;
    const now = performance.now();
    for (const m of motion.values())
      if (now - m.t0 < POLL_MS && (Math.abs(m.tx - m.fx) + Math.abs(m.ty - m.fy) > 0.01 || Math.abs(m.trot - m.frot) > 0.1)) return true;
    return false;
  }
  function interp(m, now) {
    const t = Math.min(1, (now - m.t0) / POLL_MS);
    const d = ((m.trot - m.frot + 540) % 360) - 180;   // shortest turn
    return { x: m.fx + (m.tx - m.fx) * t, y: m.fy + (m.ty - m.fy) * t, rot: m.frot + d * t };
  }

  const fitBox = (pts, pad = 60) => vmap.fitBox(pts, pad);
  function fitVehicles() { vmap.fit(); }
  // follow a vehicle: the map glides onto it (same duration and easing as Fit), then stays centred on it as it moves
  function startFollow(id, zoom) {
    vmap.stopFollow();
    vmap.followAt(id, () => { const m = motion.get(id); return m && interp(m, performance.now()); }, zoom);
  }
  function centerOn(id, zoom) {
    const m = motion.get(id); if (!m) return;
    const r = canvas.getBoundingClientRect(), p = interp(m, performance.now());
    if (zoom && view.s < 0.6) view.s = 0.6;
    view.ox = r.width / 2 - p.x * view.s; view.oy = r.height / 2 - p.y * view.s;
  }
  function centerOnLoc(loc, zoom) {
    if (!loc || !canvas) return;
    const r = canvas.getBoundingClientRect(), p = worldToImg(loc.x, loc.y);
    if (zoom && view.s < 0.6) view.s = 0.6;
    view.ox = r.width / 2 - p.x * view.s; view.oy = r.height / 2 - p.y * view.s;
  }

  // ---- station contents popup on the map ---------------------------------------------
  function stationAt(mx, my, mv = vmap) {
    // only station types that are shown on the map
    const groups = [["drone", dronePorts, "dronePorts"], ["truck", truckStations, "truckStations"], ["train", trainStations, "trainStations"]].filter(g => mv.isOn(g[2]));
    let best = null, bd = 11;
    for (const [kind, list] of groups) for (const s of list) {
      const p = mv.toScreen(worldToImg(s.location.x, s.location.y)), d = Math.hypot(p.x - mx, p.y - my);
      if (d < bd) { bd = d; best = { kind, s, d }; }
    }
    return best;
  }
  // the vehicle drawn under the cursor on the Vehicles map (they glide, so where it is on screen right now)
  function vehicleAt(mx, my) {
    const now = performance.now();
    let best = null, bd = 14;
    for (const v of onMap()) {
      const m = motion.get(v.id); if (!m) continue;
      const p = toScreen(interp(m, now)), d = Math.hypot(p.x - mx, p.y - my);
      if (d < bd) { bd = d; best = v; }
    }
    return best && { v: best, d: bd };
  }
  const invRows = (inv, empty = "empty") => {
    const items = (inv || []).filter(i => i.Amount > 0);
    if (!items.length) return `<div class="row muted"><span>${empty}</span></div>`;
    return items.map(i => { const it = itemOf(i.Name, i.Amount);
      return `<div class="row"><span>${esc(i.Name)}</span><b>${it.unit ? Math.round(it.amount).toLocaleString() + " " + it.unit : "×" + it.amount.toLocaleString()}</b></div>`; }).join("");
  };
  const VEH_STATUS_COLOR = { moving: "var(--ok)", docking: "var(--info)", stopped: "#c5cad3", driven: "var(--driven)", error: "var(--bad)" };
  const stationPower = s => s.PowerInfo ? Pop.row("Power", Pop.mw(s.PowerInfo.PowerConsumed || 0, s.PowerInfo.MaxPowerConsumed)) + Pop.grid(s.PowerInfo.CircuitID) : "";
  // vehicles parked at a station right now
  const dockedAt = (s, list = vehicles) => list.filter(v => atStation(v, s) && (v.status === "docking" || v.status === "stopped"));
  function stationPopHtml({ kind, s }, list) {
    const docked = dockedAt(s, list), dockRow = docked.length ? Pop.row("Vehicles here", docked.map(v => `${esc(v.type)} ${esc(shortId(v.id))}`).join(", ")) : "";
    if (kind === "truck") {
      const mode = s.LoadMode || "Idle";
      return Pop.head(s.Name, { id: shortId(s.ID), sub: "truck station", status: mode, color: STATION_COLOR.truck }) + stationWhy(kind, s) +
        Pop.sec("Station") + (s.StationStatus ? Pop.row("Status", esc(s.StationStatus)) : "") + dockRow + stationPower(s) +
        Pop.sec("Inventory") + Pop.items(s.Inventory, { max: 10 }) +
        ((s.FuelInventory || []).some(i => i.Amount > 0) ? Pop.sec("Fuel for trucks") + Pop.items(s.FuelInventory) : "") + Pop.where(s.location);
    }
    if (kind === "train") {
      const plats = s.CargoInventory || [];
      return Pop.head(s.Name, { id: shortId(s.ID), sub: "train station", status: `${plats.length} platform${plats.length === 1 ? "" : "s"}`, color: STATION_COLOR.train }) + stationWhy(kind, s) +
        Pop.sec("Station") + dockRow + stationPower(s) +
        (plats.map((pl, i) => Pop.sec(`Platform ${i + 1} · ${pl.LoadingMode || pl.Name || "freight"}${pl.DockingStatus && !/None/.test(pl.DockingStatus) ? " · " + pl.DockingStatus : ""}`) +
          Pop.items(pl.Inventory, { max: 6 })).join("") || Pop.note("no freight platforms")) + Pop.where(s.location);
    }
    const paired = s.PairedStation && s.PairedStation !== "None" ? esc(s.PairedStation) : `<span class="warn-text">not paired</span>`;
    return Pop.head(s.Name, { id: shortId(s.ID || ""), sub: "drone port", status: s.DroneStatus || "No drone", color: STATION_COLOR.drone }) + stationWhy(kind, s) +
      Pop.sec("Port") + Pop.row("Paired with", paired) + stationPower(s) +
      ((s.FuelInventory || []).some(i => i.Amount > 0) ? Pop.sec("Batteries / fuel") + Pop.items(s.FuelInventory) : "") +
      Pop.sec("To send") + Pop.items(s.InputInventory) + Pop.sec("Received") + Pop.items(s.OutputInventory) + Pop.where(s.location);
  }
  function vehiclePop(v) {
    const near = v.loc ? nearestStation(v) : null, stops = v.route || [];
    const title = v.name && v.name !== v.type ? `${v.type} · ${v.name}` : v.type;
    return Pop.head(title, { id: shortId(v.id), sub: v.consist ? esc(v.consist) : v.pathName ? esc(v.pathName) : v.autopilot ? "self-driving" : "manual",
                             status: STATUS_LABEL[v.status], color: VEH_STATUS_COLOR[v.status] }) + vehicleWhy(v) +
      Pop.sec("Driving") + Pop.row("Speed", v.speed != null ? `${fmtNum(v.speed)}${Pop.unit("km/h")}` : "–") +
      (v.nextStop ? Pop.row("Next stop", esc(v.nextStop)) : "") +
      Pop.row("Autopilot", v.autopilot ? "on" : "off") + (v.driver ? Pop.row("Driver", esc(v.driver)) : "") +
      (near && near.name ? Pop.row("Nearest station", `${esc(near.name)}${Pop.unit(`${fmtNum(near.dist)} m`)}`) : "") +
      (stops.length ? Pop.sec(`Route · ${stops.length} stop${stops.length === 1 ? "" : "s"}`) +
        stops.slice(0, 6).map((r, i) => Pop.row(`${i + 1}. ${esc(r.name)}`, r.next ? `<span style="color:var(--accent)">next</span>` : "")).join("") +
        (stops.length > 6 ? Pop.note(`+${stops.length - 6} more`) : "") : "") +
      Pop.sec(`Cargo · ${fmtNum(v.fill * 100)}% full`) + Pop.items(v.items, { max: 8 }) +
      (v.mass ? Pop.row("Weight", `${fmtNum(v.mass / 1000)}${Pop.unit(`t · payload ${fmtNum(v.payload / 1000)} of ${fmtNum(v.maxPayload / 1000)} t`)}`) : "") +
      (v.fuel ? Pop.sec("Fuel") + Pop.items(v.fuel, { empty: v.hasFuel === false ? "out of fuel" : "none" }) : "") +
      (v.power ? Pop.sec("Power") + Pop.row("Drawing", Pop.mw(v.power.PowerConsumed || 0, v.power.MaxPowerConsumed)) : "") +
      Pop.where(v.loc);
  }
  // icons/lines shrink as you zoom out (full size from ~0.8 zoom up, never below 40%)
  const iconScale = (mv = vmap) => Math.max(0.4, Math.min(1, Math.sqrt(mv.view.s / 0.8)));

  function drawMarker(v, p, rot, isF) {
    const t = TYPES[v.type] || TYPES["Factory Cart"], size = isF ? t.size + 4 : t.size * iconScale();
    ctx.save(); ctx.translate(p.x, p.y); ctx.rotate(rot * Math.PI / 180);
    ctx.fillStyle = STATUS_COLOR[v.status]; ctx.strokeStyle = "#0d1013"; ctx.lineWidth = 2;
    ctx.beginPath();
    if (t.shape === "train") ctx.roundRect(-size * 1.6, -size * 0.6, size * 3.2, size * 1.2, 3);
    else if (t.shape === "drone") {   // diamond with a nose so heading still reads
      ctx.moveTo(size * 1.5, 0); ctx.lineTo(0, size * 0.9); ctx.lineTo(-size * 0.9, 0); ctx.lineTo(0, -size * 0.9); ctx.closePath();
    }
    else { ctx.moveTo(size * 1.4, 0); ctx.lineTo(-size, size * 0.85); ctx.lineTo(-size * 0.5, 0); ctx.lineTo(-size, -size * 0.85); ctx.closePath(); }
    ctx.fill(); ctx.stroke(); ctx.restore();
  }

  function drawStation(mv, s, color, label, dim) {
    const ctx = mv.ctx, p = mv.toScreen(worldToImg(s.location.x, s.location.y)), r = mv.canvas.getBoundingClientRect();
    if (p.x < -50 || p.y < -50 || p.x > r.width + 50 || p.y > r.height + 50) return;
    ctx.globalAlpha = dim ? 0.3 : 1;
    const h = 5 * iconScale(mv);
    ctx.fillStyle = color; ctx.strokeStyle = "#0d1013"; ctx.lineWidth = h > 3 ? 2 : 1;
    ctx.beginPath(); ctx.rect(p.x - h, p.y - h, h * 2, h * 2); ctx.fill(); ctx.stroke();
    if (mv.view.s > 0.2 && !dim) {
      const w = ctx.measureText(s.Name).width, box = { x: p.x + h + 4, y: p.y - 8, w: w + 8, h: 16 };
      if (claimLabel(box)) {   // skip names that would overlap ones already drawn this frame
        ctx.fillStyle = "rgba(13,16,19,.75)"; ctx.fillRect(box.x, box.y, box.w, box.h);
        ctx.fillStyle = label; ctx.fillText(s.Name, box.x + 4, p.y);
      }
    }
    ctx.globalAlpha = 1;
  }

  // per-frame label collision list (reset at the start of each draw)
  let placedLabels = [];
  function claimLabel(b) {
    for (const o of placedLabels) if (b.x < o.x + o.w + 2 && o.x < b.x + b.w + 2 && b.y < o.y + o.h + 1 && o.y < b.y + b.h + 1) return false;
    placedLabels.push(b); return true;
  }

  // a focused vehicle's stops: pulsing rings + always-on labels (stop number or Home/Paired, "→ next")
  const hexA = (hex, a) => `rgba(${parseInt(hex.slice(1, 3), 16)},${parseInt(hex.slice(3, 5), 16)},${parseInt(hex.slice(5, 7), 16)},${a})`;
  // ring: a pulsing circle, only for the stops of a vehicle being tracked (clicked row / vehicle tracking mode).
  // Hovering never draws a circle: the stop just gets the orange outline + label the other maps use for a highlight.
  function drawStopHighlight(st, color, tag, isNext, now, ring = false) {
    const p = toScreen(worldToImg(st.location.x, st.location.y));
    if (ring) {
      const pulse = (now % 1400) / 1400;
      ctx.strokeStyle = hexA(color, 0.9 * (1 - pulse)); ctx.lineWidth = 3;
      ctx.beginPath(); ctx.arc(p.x, p.y, 12 + pulse * 20, 0, Math.PI * 2); ctx.stroke();
    }
    ctx.strokeStyle = ring ? color : HOVER_COLOR; ctx.lineWidth = isNext || !ring ? 2.5 : 2;
    ctx.beginPath(); ctx.rect(p.x - 10, p.y - 10, 20, 20); ctx.stroke();
    ctx.fillStyle = color; ctx.strokeStyle = "#0d1013";
    ctx.beginPath(); ctx.rect(p.x - 6, p.y - 6, 12, 12); ctx.fill(); ctx.stroke();
    const text = `${st.Name} · ${tag}${isNext ? " → next" : ""}`;
    // below-right of the station, so it never collides with the focused vehicle's label (drawn above-right)
    drawHoverLabel(text, p.x + 14, p.y + 6, ring ? color : HOVER_COLOR);
  }
  const HOVER_COLOR = "#fa9549";   // the orange every map uses for the hovered / located point (js/map.js)
  // label box like the shared map's highlight label: dark box, coloured border, white text. (x, y) = top-left
  function drawHoverLabel(text, x, y, color = HOVER_COLOR) {
    ctx.font = "600 12px Segoe UI, sans-serif"; ctx.textBaseline = "middle";
    const w = ctx.measureText(text).width;
    ctx.fillStyle = "rgba(13,16,19,.92)"; ctx.fillRect(x, y, w + 12, 20);
    ctx.strokeStyle = color; ctx.lineWidth = 1; ctx.strokeRect(x + .5, y + .5, w + 11, 19);
    ctx.fillStyle = "#fff"; ctx.fillText(text, x + 6, y + 10);
  }

  // station list + color for a vehicle's kind of stops
  const stopsFor = v => v.rail ? { list: trainStations, color: STATION_COLOR.train }
                      : v.air ? { list: dronePorts, color: STATION_COLOR.drone }
                      : { list: truckStations, color: STATION_COLOR.truck };

  // Roads, cart paths, train tracks, drone routes and stations, on any map (Vehicles and Overview).
  // on(key) says which layers are shown. focus (Vehicles only): stops = station names to leave out because they're
  // drawn highlighted, drone = a drone is focused (other routes fade), link(l) = that drone's own route.
  function drawNetwork(mv, on, focus = {}) {
    const ctx = mv.ctx, view = mv.view;
    placedLabels = [];
    ctx.lineCap = "round"; ctx.lineJoin = "round";
    const stroke = (pts, color, width) => {
      if (pts.length < 2) return;
      ctx.strokeStyle = color; ctx.lineWidth = width; ctx.beginPath();
      pts.forEach((q, i) => { const s = mv.toScreen(worldToImg(q.x, q.y)); i ? ctx.lineTo(s.x, s.y) : ctx.moveTo(s.x, s.y); });
      ctx.stroke();
    };
    const w = Math.max(1, Math.min(4, 3 * view.s));
    // paths drawn like roads: dark casing underneath, bright opaque line on top
    const k = iconScale(mv), pw = Math.max(1.2, Math.min(5, 3.5 * view.s)), casing = pw + 3 * k;
    // all casings first, then all lines, so segment joins don't show dark seams
    const shown = paths.filter(p => p.cart ? on("cartPaths") : on("vehPaths"));
    for (const p of shown) stroke(p.pts, "rgba(10,12,16,.85)", casing);
    for (const p of shown) stroke(p.pts, p.cart ? PATH_COLOR.cart : PATH_COLOR.vehicle, pw);
    if (on("rails")) {   // two-tone so track reads differently from roads; casings first to avoid seams
      for (const r of rails) stroke(r.pts, "rgba(13,16,19,.8)", w + 3 * k);
      for (const r of rails) stroke(r.pts, "rgba(195,156,247,.85)", Math.max(1, w - 0.5));
    }
    const isLink = focus.link || (() => false);
    if (on("droneRoutes") || focus.drone) {
      ctx.setLineDash([8 * k, 6 * k]);
      for (const l of droneLinks()) {
        if (isLink(l)) continue;
        if (on("droneRoutes")) stroke(l, focus.drone ? "rgba(249,168,212,.2)" : "rgba(249,168,212,.75)", Math.max(1, w * k));
      }
      ctx.setLineDash([]);
      for (const l of droneLinks()) if (isLink(l)) {
        stroke(l, "rgba(13,16,19,.85)", Math.max(4, w + 4));
        stroke(l, "#f9a8d4", Math.max(2.5, w + 1));
      }
    }
    ctx.font = "11px Segoe UI, sans-serif"; ctx.textBaseline = "middle";
    const fade = !!focus.stops, skip = s => focus.stops && focus.stops.has(s.Name);
    // each station type is its own layer; label priority when names collide: train, then truck, then drone
    if (on("trainStations")) for (const s of trainStations) if (!skip(s)) drawStation(mv, s, STATION_COLOR.train, "#e2d4fb", fade);
    if (on("truckStations")) for (const s of truckStations) if (!skip(s)) drawStation(mv, s, STATION_COLOR.truck, "#ffffff", fade);
    if (on("dronePorts")) for (const s of dronePorts) if (!skip(s)) drawStation(mv, s, STATION_COLOR.drone, "#fde2f0", fade);
  }

  // called by the shared map each frame, after it has drawn the map image
  function draw(now) {
    if (followId && vmap.following?.id !== followId) followId = null;   // following stopped (Esc, Fit, Whole map, a player picked…): the row isn't followed any more
    if (followId && !vmap.dragging && !vmap.anim && vmap.following?.id !== followId) centerOn(followId, false);   // let a glide finish first
    // focused vehicle (hovered row/marker or followed): its stops stand out, other stations fade;
    // for drones the link between their two ports is drawn solid too
    const focusV = (hoverId || followId) && vehicles.find(v => v.id === (hoverId || followId));
    const focusStops = focusV && focusV.route && focusV.route.length ? new Set(focusV.route.map(w => w.name)) : null;
    const focusDrone = focusV && focusV.type === "Drone" ? focusV : null;
    const focusPorts = focusDrone ? focusStops : null;
    // hovered (or clicked) row in the Stations table: that station stands out, other stations fade; a paired drone
    // port and the route between the two ports stand out too
    const stId = !focusV && (stHoverStation || pickedStation);
    const focusSt = stId ? stations.find(s => s.id === stId) : null;
    const stPeer = focusSt && focusSt.kind === "drone" && focusSt.paired ? dronePorts.find(p => p.Name === focusSt.paired) : null;
    const stNames = focusSt ? new Set([focusSt.name, ...(stPeer ? [stPeer.Name] : [])]) : null;
    drawNetwork(vmap, k => layers[k], focusSt
      ? { stops: stNames, drone: !!stPeer, link: l => !!stPeer && l.names.every(n => stNames.has(n)) }
      : { stops: focusStops, drone: !!focusDrone, link: l => focusPorts && focusPorts.size === 2 && l.names.every(n => focusPorts.has(n)) });
    if (focusSt) {
      const color = STATION_COLOR[focusSt.kind] || STATION_COLOR.truck;
      if (focusSt.location) drawStopHighlight({ location: focusSt.location, Name: focusSt.name }, color, focusSt.type, false, now);
      if (stPeer?.location) drawStopHighlight(stPeer, STATION_COLOR.drone, "paired", false, now);
    }

    if (focusStops) {   // stops drawn even if the Stations layer is off; dotted guide from vehicle to its next stop
      const { list, color } = stopsFor(focusV);
      const m = motion.get(focusV.id), vp = m && toScreen(interp(m, now));
      const next = list.find(s => s.Name === focusV.nextStop);
      if (vp && next) {
        const q = toScreen(worldToImg(next.location.x, next.location.y));
        ctx.setLineDash([2, 5]); ctx.strokeStyle = "rgba(255,255,255,.8)"; ctx.lineWidth = 1.5;
        ctx.beginPath(); ctx.moveTo(vp.x, vp.y); ctx.lineTo(q.x, q.y); ctx.stroke(); ctx.setLineDash([]);
      }
      const n = focusV.route.length;
      focusV.route.forEach((w, i) => {
        const st = list.find(s => s.Name === w.name); if (!st) return;
        const tag = focusDrone ? (i === 0 ? "Home" : "Paired") : `Stop ${i + 1}/${n}`;
        drawStopHighlight(st, color, tag, w.name === focusV.nextStop, now, !!followId && focusV.id === followId);
      });
    }

    const vs = onMap(), focus = hoverId || followId;
    vs.sort((a, b) => (a.id === focus) - (b.id === focus));   // focused one on top
    for (const v of vs) {
      if (!vmap.lgWants("vehicles", v.status)) continue;
      const m = motion.get(v.id); if (!m) continue;
      const c = interp(m, now), p = toScreen(c), isF = v.id === focus;
      ctx.globalAlpha = focus && !isF ? 0.35 : 1;
      // circles only in vehicle tracking mode (the vehicle whose row / marker was clicked to follow it)
      if (v.id === followId) {
        const pulse = (now % 1200) / 1200;
        ctx.strokeStyle = `rgba(250,149,73,${1 - pulse})`; ctx.lineWidth = 3;
        ctx.beginPath(); ctx.arc(p.x, p.y, 14 + pulse * 22, 0, Math.PI * 2); ctx.stroke();
        ctx.strokeStyle = "#fa9549";
        ctx.beginPath(); ctx.arc(p.x, p.y, 15, 0, Math.PI * 2); ctx.stroke();
      }
      drawMarker(v, p, c.rot, isF);
      if (isF) {   // hovered: the same orange-bordered label the other maps put beside a highlighted point
        const cg = cargoText(v);
        const label = `${v.type} ${shortId(v.id)} · ${STATUS_LABEL[v.status]}${v.speed ? ` ${v.speed.toFixed(0)} km/h` : ""}${v.nextStop ? " → " + v.nextStop : ""}${cg ? " · " + cg : ""}`;
        drawHoverLabel(label, p.x + 20, p.y - 28);
      }
      ctx.globalAlpha = 1;
    }
  }

  // ---- station tables: one per station category ------------------------------------------
  // Drone Ports, Truck Stations (truck + fluid truck stations together) and Train Stations, each with its own
  // sort, filters and column widths. Type only where types are mixed (Truck Stations); Paired only for Drone Ports.
  let stations = [], pickedStation = null, stHoverStation = null, stTimer;
  const dash = `<span class="muted">—</span>`;
  const itemBits = (list, empty) => {
    const items = (list || []).filter(i => i.amount > 0);
    if (!items.length) return empty;
    return items.map(i => {
      const fluid = fluidSet.has(i.name);
      const amt = fluid && (i.amount > 500 || (i.max || 0) > 50000) ? i.amount / 1000 : i.amount;
      return `<span class="with-icon">${icon(i.name, "icon sm")}${esc(i.name)} ${fluid ? fmtNum(amt, 1) + " m³" : "×" + fmtNum(amt)}</span>`;
    }).join("<br>");
  };
  const fuelCell = r => {
    if (r.kind === "train") return `<span class="muted">electric</span>`;
    if (r.fuel && r.fuel.length) return itemBits(r.fuel, dash);
    if (r.fuelNote && r.fuelNote !== "empty") return `<span class="muted">${esc(r.fuelNote)}</span>`;
    return `<span class="muted">empty</span>`;
  };
  const fuelFilter = r => r.kind === "train" ? "Electric" : (r.fuel && r.fuel[0] ? r.fuel[0].name : (r.fuelNote && r.fuelNote !== "empty" ? r.fuelNote.replace(/ \(none stored\)$/, "") : "Empty"));

  // station status -> the same colourful pills the Vehicles tables use
  function stationPillClass(r) {
    const s = r.status || "";
    if (!r.kind) {   // filter options: status text alone
      if (/Cannot Unload|Not Enough Fuel/i.test(s)) return "s-error";
      if (/Idle|No Drone|Docked|No platforms|Unknown/i.test(s)) return "s-stopped";
      if (/Producing/i.test(s)) return "s-moving";
      return "s-docking";
    }
    if (r.kind === "drone") {
      if (/Cannot Unload|Not Enough Fuel/i.test(s)) return "s-error";
      if (/En Route|Taking Off|Docking|Loading|Unloading/i.test(s)) return "s-docking";
      return "s-stopped";   // Docked, No Drone
    }
    if (r.kind === "truck") {
      if (/Idle/i.test(s)) return "s-stopped";
      if (/Transfer/i.test(s)) return "s-docking";
      if (/Producing|Loading|Unloading/i.test(s)) return "s-moving";
      return "s-stopped";
    }
    if (/No platforms/i.test(s)) return "s-stopped";
    if (/Idle/i.test(s)) return "s-stopped";
    return "s-docking";   // a platform loading / unloading / docking
  }
  const stationStatusCell = r => r.status ? `<span class="pill ${stationPillClass(r)}">${esc(r.status)}</span>` : dash;
  const stTypeIcon = type => icon(type, "icon sm");

  // Load / unload setting. Truck stations: FRM doesn't send it yet (LoadMode is docking activity: Idle / Transferring),
  // so "—" until it does. Train stations: each freight platform reports LoadingMode.
  const MODE_MISSING = "FRM doesn't report this station's Load / Unload setting yet";
  const truckModeCell = r => r.mode ? `<span class="pill ${r.mode === "Loading" ? "s-moving" : "s-docking"}">${esc(r.mode)}</span>`
    : `<span class="muted" title="${MODE_MISSING}">—</span>`;
  const REPLACE_MISSING = "Not yet reported by FRM (issue #343)";
  const replaceFuelCell = r => r.replaceFuel == null ? `<span class="muted" title="${REPLACE_MISSING}">—</span>`
    : `<span class="pill ${r.replaceFuel ? "s-moving" : "s-stopped"}" title="Replace differing fuel in the docked vehicle">${r.replaceFuel ? "Yes" : "No"}</span>`;
  const trainModeCell = r => {
    const plats = (r.platforms || []).filter(p => p.mode && p.mode !== "Empty Platform");
    if (!plats.length) return dash;
    const load = plats.filter(p => p.mode === "Loading").length, unload = plats.filter(p => p.mode === "Unloading").length;
    const tip = plats.map((p, i) => `${p.name || "Platform " + (i + 1)}: ${p.mode}`).join("\n");
    const bits = [];
    if (load) bits.push(`<span class="pill s-moving">${load} loading</span>`);
    if (unload) bits.push(`<span class="pill s-docking">${unload} unloading</span>`);
    const other = plats.length - load - unload;
    if (other) bits.push(`<span class="pill s-stopped">${other} other</span>`);
    return `<span class="st-modes" title="${esc(tip)}">${bits.join(" ")}</span>`;
  };
  // Drone Ports: the paired port's name only (no "paired with"), clickable to select that port
  const pairedCell = r => {
    if (!r.paired) return `<span class="warn-text">not paired</span>`;
    const peer = stations.find(s => s.kind === "drone" && s.name === r.paired);
    return peer ? `<button type="button" class="st-pair" data-pair="${esc(peer.id)}" title="Select ${esc(r.paired)} and show it on the map">${esc(r.paired)}</button>`
      : `<span title="Paired port not found in FRM's drone port list">${esc(r.paired)}</span>`;
  };

  const ST_COLS = {
    name: label => ({ key: "name", label, minW: 140, val: r => r.name || r.id,
      filter: { text: r => `${r.name} ${r.id} ${shortId(r.id)}`, placeholder: "#id or name" },
      cell: r => `<span class="vname">${esc(r.name || r.type)}</span><span class="sub muted">${esc(shortId(r.id))}</span>` }),
    type: { key: "type", label: "Type", minW: 130, val: r => r.type,
      filter: { value: r => r.type, noun: "types", label: v => stTypeIcon(v) + esc(v) },
      cell: r => `<span class="type">${stTypeIcon(r.type)}${esc(r.type)}</span>` },
    status: { key: "status", label: "Status", minW: 100, val: r => r.status || "",
      filter: { value: r => r.status || "Unknown", noun: "statuses", label: v => `<span class="pill ${stationPillClass({ kind: "", status: v })}">${esc(v)}</span>` },
      cell: stationStatusCell },
    paired: { key: "paired", label: "Paired", minW: 120, title: "Paired drone port · click a name to select it", val: r => r.paired || "",
      filter: { value: r => r.paired || "Not paired", noun: "ports" }, cell: pairedCell },
    mode: { key: "mode", label: "Mode", minW: 90, title: "Load / Unload setting", val: r => r.mode || "",
      filter: { value: r => r.mode || "—", noun: "modes" }, cell: truckModeCell },
    replace: { key: "replace", label: "Replace fuel", minW: 90, title: "Replace differing fuel in the docked vehicle (FRM issue #343)",
      val: r => r.replaceFuel == null ? "" : r.replaceFuel ? "Yes" : "No",
      filter: { value: r => r.replaceFuel == null ? "—" : r.replaceFuel ? "Yes" : "No", noun: "" }, cell: replaceFuelCell },
    platforms: { key: "platforms", label: "Platforms", minW: 120, title: "Freight platforms set to Loading / Unloading", val: r => r.mode || "",
      filter: { value: r => [...new Set((r.platforms || []).map(p => p.mode).filter(m => m && m !== "Empty Platform"))], noun: "modes" }, cell: trainModeCell },
    fuel: { key: "fuel", label: "Fuel", minW: 120, val: r => fuelFilter(r),
      filter: { value: fuelFilter, noun: "fuels", label: v => v === "Empty" || v === "Electric" ? v : icon(v, "icon sm") + esc(v) },
      cell: fuelCell },
    inv: { key: "inv", label: "Inventory", minW: 140, val: r => (r.inventory || []).map(i => i.name).join(" "),
      filter: { value: r => (r.inventory || []).map(i => i.name), noun: "items", label: v => icon(v, "icon sm") + esc(v) },
      cell: r => itemBits(r.inventory, `<span class="muted">empty</span>`) },
    power: { key: "power", label: "Power", minW: 90, num: true, val: r => r.power ? r.power.powerConsumed : -1,
      filter: { value: r => !r.power || r.power.circuitId < 0 ? "No power" : r.power.fuseTriggered ? "Fuse tripped" : "Powered", noun: "",
        all: () => ["Powered", "No power", "Fuse tripped"].map(v => ({ value: v })) },
      cell: r => !r.power ? dash : r.power.fuseTriggered ? `<span class="bad-text">fuse</span>`
        : r.power.circuitId < 0 ? `<span class="muted">none</span>`
        : `${fmtNum(r.power.powerConsumed, 1)} MW` },
  };
  const SGROUPS = [
    { key: "drone", kind: "drone", title: "Drone Ports", icon: "Drone Port", name: "Port", cols: ["name", "status", "paired", "fuel", "inv", "power"] },
    { key: "truck", kind: "truck", title: "Truck Stations", icon: "Truck Station", name: "Station", cols: ["name", "type", "status", "mode", "replace", "fuel", "inv", "power"] },
    { key: "train", kind: "train", title: "Train Stations", icon: "Train Station", name: "Station", cols: ["name", "status", "platforms", "fuel", "inv", "power"] },
  ];
  const sgroups = [];
  const stRows = g => stations.filter(r => r.kind === g.kind);

  function updateStationCount() {
    const n = sgroups.reduce((a, g) => a + (g.table ? g.table.filtered.length : 0), 0), all = stations.length;
    const filtered = sgroups.some(g => g.table && g.table.hasFilters());
    $("stCount").textContent = filtered ? `${n} of ${all}` : `${all}`;
    $("stClear").disabled = !filtered;
    for (const g of sgroups) {
      const rows = stRows(g), vis = g.table ? g.table.filtered.length : rows.length;
      g.count.textContent = g.table && g.table.hasFilters() ? `${vis} of ${rows.length}` : `${rows.length}`;
    }
  }
  function renderStationTables() {
    let shown = 0;
    for (const g of sgroups) {
      const rows = stRows(g);
      g.root.hidden = !rows.length;
      if (rows.length) shown++;
      g.table.render(rows);
    }
    $("stEmpty").hidden = shown > 0;
    updateStationCount();
  }
  function renderStations(rows) {
    stations = rows || [];
    if (!sgroups.length) return;
    renderStationTables();
  }
  async function pollStations() {
    if (activeTab !== "vehicles" || !sgroups.length) return;
    try {
      const r = await fetch("/stations", { cache: "no-store" });
      const j = await r.json();
      if (!r.ok) throw new Error(j.error || r.status);
      renderStations(j);
    } catch (e) {
      if (!stations.length) {
        $("stCount").textContent = "";
        $("stEmpty").hidden = false; $("stEmpty").textContent = e.message || "Stations unavailable.";
      }
    }
  }
  // select a station (row click, or a paired-port link): centre the map on it and keep it highlighted
  function pickStation(id, toggle = true) {
    pickedStation = toggle && pickedStation === id ? null : id;
    const row = stations.find(s => s.id === pickedStation);
    if (row) {
      followId = null; hoverId = null; renderAllVehicleRows();
      const layer = { truck: "truckStations", train: "trainStations", drone: "dronePorts" }[row.kind];
      if (layer && !vmap.isOn(layer)) vmap.setLayers({ [layer]: true });
      centerOnLoc(row.location, true);
    }
    renderStationTables();
    if (row) {
      const tr = $("stGroups").querySelector(`tr[data-st="${CSS.escape(row.id)}"]`);
      if (tr) scrollRowIntoView(tr);
    }
  }
  function bindStationTables() {
    const host = $("stGroups");
    for (const def of SGROUPS) {
      const el = document.createElement("div");
      el.className = "vt-group st-group"; el.dataset.sg = def.key; el.hidden = true;
      el.innerHTML = `<div class="vt-subhead"><h3>${icon(def.icon, "icon sm")}${esc(def.title)}</h3><span class="hint sg-count"></span></div>
        <div class="table-wrap dtw"></div>`;
      host.appendChild(el);
      const cols = def.cols.map(k => k === "name" ? ST_COLS.name(def.name) : ST_COLS[k]);
      const g = { ...def, root: el, count: el.querySelector(".sg-count") };
      g.table = new DataTable(el.querySelector(".table-wrap"), cols, { sortKey: "name", dir: 1, storeKey: "st." + def.key, empty: "No stations match the filters.",
        onFilter: updateStationCount,
        rowAttrs: r => `data-st="${esc(r.id)}" class="${r.id === pickedStation ? "sel" : ""}"` });
      sgroups.push(g);
      el.addEventListener("click", e => {
        const pair = e.target.closest("[data-pair]");
        if (pair) { e.stopPropagation(); pickStation(pair.dataset.pair, false); return; }
        const tr = e.target.closest("tr[data-st]"); if (!tr) return;
        pickStation(tr.dataset.st);
      });
      el.addEventListener("mouseover", e => {
        const tr = e.target.closest("tr[data-st]");
        for (const row of host.querySelectorAll("tr.hl")) if (row !== tr) row.classList.remove("hl");
        if (tr) tr.classList.add("hl");
        stHoverStation = tr ? tr.dataset.st : null;   // highlights the station on the map (see draw)
      });
      el.addEventListener("mouseleave", () => {
        for (const row of host.querySelectorAll("tr.hl")) row.classList.remove("hl");
        stHoverStation = null;
      });
    }
    $("stClear").addEventListener("click", () => { for (const g of sgroups) g.table.clearFilters(); });
  }

  let banner, timer;
  function init() {
    root.innerHTML = `
      <div class="mt-left">
        <div class="vt-stack">
          <section class="card vt-table">
            <div class="map-head vt-head"><h2>Vehicles</h2><span class="hint" id="fCount"></span><button class="b" id="fClear">Clear filters</button></div>
            <div class="vt-groups" id="tableWrap">
              <div class="vt-groups-list" id="vtGroups"></div>
              <p class="muted vt-empty" id="vtEmpty" hidden>No vehicles found.</p>
            </div>
          </section>
          <section class="card st-card">
            <div class="card-head"><h2>Stations</h2><span class="hint" id="stCount"></span><button class="b" id="stClear">Clear filters</button></div>
            <div class="vt-groups" id="stGroupsWrap">
              <div class="vt-groups-list" id="stGroups"></div>
              <p class="muted vt-empty" id="stEmpty" hidden>No stations found.</p>
            </div>
          </section>
        </div>
      </div>
      <section class="card map-panel veh-map"><div id="vehMap"></div></section>`;
    banner = document.createElement("div"); banner.className = "banner"; root.before(banner);
    popover = document.createElement("div"); popover.className = "popover"; document.body.appendChild(popover);
    buildVehicleGroups(); bindPopoverEvents();
    initMap();
    bindStationTables();
    $("fClear").addEventListener("click", () => { for (const g of vgroups) g.filters = freshFilters(); closePopover(); applyFilters(); });
    vmap.resize(); renderVehicleTables(); renderLayerButtons(); applyRowHeight();
  }
  // Transport data is also used by the Overview, Power, and other maps before this tab is opened.
  const showsNetwork = () => activeTab === "vehicles" || activeTab === "overview" ||
    MapView.all.some(mv => mv.tab === activeTab && NET_KEYS().some(k => mv.isOn(k)));
  pollStatic();
  every(pollStatic, 60000, () => activeTab === "power" || showsNetwork());
  every(async () => {
    const [ts, rs] = await Promise.allSettled([getJSON("getTruckStation"), getJSON("getTrainStation")]);
    for (const [kind, result] of [["truck", ts], ["train", rs]])
      stationStatus[kind] = result.status === "fulfilled" ? "ready" : "unavailable";
    if (ts.status === "fulfilled") truckStations = fixNames(ts.value);
    if (rs.status === "fulfilled") trainStations = fixNames(rs.value);
    for (const listener of stationListeners) listener();
  }, 3000, () => activeTab === "power" || showsNetwork());
  itemsReady.then(() => { if (popKey === "cargo") renderPopover(); });
  return {
    show() {
      if (!vmap) init();
      banner.hidden = false; poll(); pollStations();
      if (!timer) timer = every(poll, POLL_MS);
      if (!stTimer) stTimer = every(pollStations, 3000);
    },
    hide() {
      pendingSelection = null;
      if (banner) { banner.hidden = true; closePopover(); }
      stopPoll(timer); timer = null;
      stopPoll(stTimer); stTimer = null;
    },
    select(id) { pendingSelection = String(id); },
    get truckStations() { return truckStations; },
    get trainStations() { return trainStations; },
    get dronePorts() { return dronePorts; },
    stationStatus, stationListeners,
    TYPES, STATUS_LABEL, typeImg, fromWheeled, fromTrain, fromDrone, setDronePorts, vehicleName, vehiclePop, vehicleProblem,
    networkLayers, drawNetwork, stationAt, stationPopHtml, hasNetworkData: () => !!(paths.length || rails.length || truckStations.length) };
})();
