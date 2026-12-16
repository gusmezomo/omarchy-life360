// Run: node tests/logic.test.js
const fs = require("fs")
const path = require("path")
const vm = require("vm")
const assert = require("assert")

const dir = path.join(__dirname, "..")
const src = fs.readFileSync(path.join(dir, "Logic.js"), "utf8").replace(/^\.pragma library/m, "")
// A fresh copy has not handled any event yet, like a shell that just started.
function load() {
  const context = {}
  vm.createContext(context)
  vm.runInContext(src, context)
  return context
}
const L = load()

const catalog = code => JSON.parse(fs.readFileSync(path.join(dir, "i18n", code + ".json"), "utf8"))
const pt = catalog("pt-BR")
const t = key => { assert.ok(key in pt, "missing string " + key); return pt[key] }

let failed = 0
function test(name, fn) {
  try { fn(); console.log("ok   " + name) } catch (e) { failed++; console.log("FAIL " + name + "\n     " + e.message) }
}
const eq = (a, b) => assert.deepStrictEqual(JSON.parse(JSON.stringify(a)), b)

// Local time, as the widget shows it.
const NOW = new Date(2026, 11, 16, 15, 0, 0).getTime() / 1000
const at = (h, m, day = 16) => new Date(2026, 11, day, h, m, 0).getTime() / 1000

const rawMember = extra => Object.assign({
  id: "m1", name: "Ana Silva", firstName: "Ana", avatar: "https://example.com/a.png", lat: -30.5, lng: -51.25,
  accuracy: 10, place: "Casa", address: "Rua A, 1", since: at(14, 32), updatedAt: NOW, battery: 87,
  charging: false, driving: false, inTransit: false, speedKmh: 0, disconnected: false
}, extra)
const event = (id, kind = "arrive", extra) =>
  Object.assign({ id, ts: NOW, circle: "Família", memberId: "m1", member: "Ana", kind, place: "Casa" }, extra)
const rawState = extra => Object.assign({
  version: 1, status: "ok", message: "", updatedAt: NOW, lastSuccessAt: NOW, nextPollAt: NOW + 60,
  circles: [{ id: "c1", name: "Família", places: [], members: [rawMember()] }], events: [], seq: 0
}, extra)
const state = extra => L.parseState(JSON.stringify(rawState(extra)))
const member = extra => state({ circles: [{ id: "c1", name: "F", members: [rawMember(extra)] }] }).circles[0].members[0]

test("parseState reads what the daemon writes", () => {
  const s = state({ events: [event(2), event(1, "leave")] })
  eq([s.status, s.lastSuccessAt, s.circles[0].name], ["ok", NOW, "Família"])
  eq(s.circles[0].members[0].battery, 87)
  eq(s.events.map(e => e.id), [1, 2])
})

test("parseState rejects invalid JSON and shapes", () => {
  for (const bad of ["", "{ not json", "null", "[]", "{}", undefined]) eq(L.parseState(bad), null)
  for (const bad of [{ version: 2 }, { status: "x" }, { circles: {} }, { events: null }]) eq(state(bad), null)
})

test("parseState drops or neutralizes bad entries", () => {
  const s = state({
    lastSuccessAt: "x",
    circles: [null, { id: "c0" }, { id: "c1", name: 5, members: ["junk", {}, rawMember({
      avatar: "file:///etc/passwd", battery: "87", since: null, place: null, name: "x".repeat(900) })] }],
    events: ["junk", event("1"), event(3, "explode"), event(4)]
  })
  eq(s.lastSuccessAt, null)
  eq(s.circles.length, 1)
  const m = s.circles[0].members[0]
  eq([s.circles[0].members.length, m.avatar, m.battery, m.place, m.name.length], [1, "", null, "", 200])
  eq(s.events.map(e => e.id), [4])
})

test("isStale after three expected intervals without success", () => {
  eq(L.isStale(state(), NOW + 180), false)
  eq(L.isStale(state(), NOW + 181), true)
  eq(L.isStale(state({ nextPollAt: NOW + 240 }), NOW + 700), false)
  eq(L.isStale(state({ lastSuccessAt: NOW - 300 }), NOW), true)
  eq(L.isStale(state({ lastSuccessAt: null }), NOW), true)
  eq(L.isStale(null, NOW), true)
  // Just restarted: the gap since the previous run is not an interval.
  eq(L.isStale(state({ status: "starting", updatedAt: NOW - 9000, lastSuccessAt: NOW - 9000, nextPollAt: NOW }), NOW), true)
})

test("refreshAt", () => {
  eq(L.refreshAt(state()), NOW + 30)
  eq(L.refreshAt(state({ status: "rate_limited", nextPollAt: NOW + 600 })), NOW + 600)
  eq([L.refreshAt(state({ updatedAt: null })), L.refreshAt(null)], [0, 0])
})

test("memberStatus", () => {
  const status = extra => L.memberStatus(member(extra), NOW, t)
  eq(status(), "Casa · desde 14:32")
  eq(status({ since: at(9, 0, 14) }), "Casa · há 2 d")
  eq(status({ since: null }), "Casa")
  eq(status({ place: "" }), "Rua A, 1 · desde 14:32")
  eq(status({ place: "", since: null }), "Rua A, 1")
  eq(status({ place: "", address: "" }), "localização desconhecida")
  eq(status({ driving: true, speedKmh: 41.8 }), "dirigindo · 42 km/h · Casa")
  eq(status({ driving: true, place: "" }), "dirigindo · Rua A, 1")
  eq(status({ driving: true, place: "", address: "" }), "dirigindo")
  eq(status({ disconnected: true, driving: true }), "sem conexão · Casa")
  eq(status({ disconnected: true, place: "", address: "" }), "sem conexão")
  eq(status({ place: "Bar %2" }), "Bar %2 · desde 14:32")
})

test("relativeTime", () => {
  const ago = s => L.relativeTime(NOW - s, NOW, t)
  eq([ago(-5), ago(59), ago(300), ago(3599), ago(7200), ago(86400)],
    ["agora", "agora", "há 5 min", "há 59 min", "há 2 h", "há 1 d"])
})

test("batteryGlyph", () => {
  eq([L.batteryGlyph(100), L.batteryGlyph(52), L.batteryGlyph(10), L.batteryGlyph(2), L.batteryGlyph(50, true), L.batteryGlyph(null)],
    ["\u{F0079}", "\u{F007E}", "\u{F007A}", "\u{F008E}", "\u{F0084}", ""])
})

test("eventText", () => {
  eq(L.eventText(event(1, "arrive", { place: "Trabalho" }), t), "Ana chegou em Trabalho")
  eq(L.eventText(event(1, "leave"), t), "Ana saiu de Casa")
})

test("statusText", () => {
  const status = extra => L.statusText(state(extra), true, NOW, t)
  eq(status(), "")
  eq(status({ status: "rate_limited", nextPollAt: at(15, 10) }), "Life360 pediu uma pausa, próxima consulta às 15:10")
  eq(status({ slowUntil: at(15, 40) }), "Life360 limitou as consultas, atualizando mais devagar até 15:40")
  eq(status({ slowUntil: NOW - 1 }), "")
  eq(status({ status: "auth_error" }), pt["status.authError"])
  eq(status({ status: "error", message: "HTTP 500" }), "A última consulta falhou: HTTP 500")
  eq(status({ lastSuccessAt: NOW - 900 }), pt["status.stale"])
  eq(L.statusText(null, true, NOW, t), pt["status.missing"])
  eq(L.statusText(null, false, NOW, t), pt["status.off"])
  eq(L.statusText(state({ status: "auth_error" }), false, NOW, t), pt["status.off"])
})

const ids = (lib, events, settings, updatedAt = NOW) =>
  Array.from(lib.eventsToNotify(state({ events, updatedAt }), settings), e => e.id)

test("eventsToNotify: the first read only takes note", () => {
  const lib = load()
  eq(ids(lib, [event(1), event(2)], {}), [])
  eq(ids(lib, [event(1), event(2), event(3, "leave"), event(4)], {}), [3, 4])
})

test("eventsToNotify: works from an empty history", () => {
  const lib = load()
  eq(lib.eventsToNotify(null, {}), [])
  eq(ids(lib, [], {}), [])
  eq(ids(lib, [event(1)], {}), [1])
})

test("eventsToNotify: a repeated read notifies nothing", () => {
  const lib = load()
  ids(lib, [event(1)], {})
  eq(ids(lib, [event(1), event(2)], {}), [2])
  eq(ids(lib, [event(1), event(2)], {}), [], "the second monitor")
})

test("eventsToNotify: filters, and skipped events stay handled", () => {
  const lib = load()
  const events = [event(1), event(2, "leave"), event(3)]
  ids(lib, [event(1)], {})
  eq(ids(lib, events, { notifyArrive: true, notifyLeave: false }), [3])
  eq(ids(lib, events, {}), [])
  eq(ids(lib, events.concat(event(4), event(5, "leave")), { notifyArrive: false, notifyLeave: true }), [5])
})

test("eventsToNotify: a monitor reading late doesn't rewind", () => {
  const lib = load()
  ids(lib, [event(1)], {}, NOW)
  eq(ids(lib, [event(1), event(2)], {}, NOW + 60), [2])
  eq(ids(lib, [event(1)], {}, NOW), [])
  eq(ids(lib, [event(1), event(2)], {}, NOW + 60), [])
})

test("eventsToNotify: a reset history starts over quietly", () => {
  const lib = load()
  ids(lib, [event(40)], {}, NOW)
  eq(ids(lib, [event(1)], {}, NOW + 60), [])
  eq(ids(lib, [event(1), event(2)], {}, NOW + 120), [2])
})

test("the end of a drive names the street, and has its own setting", () => {
  const end = event(2, "driveEnd", { place: "Rua A, 1" })
  eq(L.eventNotification(end, "", t).slice(5), ["Ana terminou o percurso", "Rua A, 1"])
  eq(L.eventNotification(event(2, "driveEnd", { place: "" }), "", t).slice(5), ["Ana terminou o percurso", "Família"])
  const lib = load()
  ids(lib, [event(1)], {})
  eq(ids(lib, [event(1), end], { notifyDriveEnd: false }), [])
  eq(ids(lib, [event(1), end, event(3, "driveEnd")], { notifyArrive: false }), [3])
})

test("notificationCommand keeps Life360 text out of the options", () => {
  const cmd = L.eventNotification(event(1, "arrive", { member: "--image=http://x", circle: "--exec" }), "", t)
  eq(cmd.slice(5), ["image=http://x chegou em Casa", "exec"])
  eq(L.eventNotification(event(1), "", t).slice(3), ["-u", "normal", "Ana chegou em Casa", "Família"])
})

const low = (lib, battery, extra, enabled, updatedAt = NOW) => {
  const members = [rawMember(Object.assign({ battery }, extra))]
  const circles = [{ id: "c1", name: "Família", members }, { id: "c2", name: "Amigos", members }]
  return Array.from(lib.lowBatteriesToNotify(state({ circles, updatedAt }), enabled), l => l.battery)
}

test("lowBatteriesToNotify: once per discharge, for someone in two circles", () => {
  const lib = load()
  eq(low(lib, 40), [])
  eq(low(lib, 16), [])
  eq(low(lib, 15), [15])
  eq(low(lib, 15), [], "the second monitor")
  eq(low(lib, 10), [])
  eq(low(lib, 18), [])
  eq(low(lib, 14), [], "hovering around the limit")
  eq(low(lib, 14, { charging: true }), [])
  eq(low(lib, 12), [12])
})

test("lowBatteriesToNotify: first read, unknown level, setting and late monitor", () => {
  let lib = load()
  eq(low(lib, 5), [], "already low when the shell started")
  eq(low(lib, null), [])
  eq(low(lib, 5), [])
  lib = load()
  low(lib, 40)
  eq(low(lib, 5, {}, false), [])
  eq(low(lib, 5), [])
  lib = load()
  low(lib, 40, {}, true, NOW)
  eq(low(lib, 15, {}, true, NOW + 60), [15])
  eq(low(lib, 40, {}, true, NOW), [])
  eq(low(lib, 15, {}, true, NOW + 60), [])
})

test("batteryNotification", () => {
  eq(L.batteryNotification({ member: "Ana", battery: 12, circle: "Família" }, t).slice(5), ["Ana está com 12% de bateria", "Família"])
})

test("notifications carry the person's photo when there is one", () => {
  const photo = "/home/x/.local/state/life360/photos/abc"
  const s = state({ circles: [
    { id: "c1", name: "F", members: [rawMember()] },
    { id: "c2", name: "G", members: [rawMember({ photo }), rawMember({ id: "m2", photo: "https://x/a.png" })] }
  ], events: [event(1)] })
  eq([L.photoOf(s, s.events[0].memberId), L.photoOf(s, "m2"), L.photoOf(s, "gone")], [photo, "", ""])
  eq(L.eventNotification(event(1), photo, t).slice(5), ["--image", photo, "Ana chegou em Casa", "Família"])
  eq(L.batteryNotification({ member: "Ana", battery: 12, circle: "F", photo }, t).slice(5, 7), ["--image", photo])
})

test("seenText only when the phone has been quiet", () => {
  const seen = s => L.seenText(member({ updatedAt: NOW - s }), NOW, t)
  eq([seen(0), seen(1799), seen(1800), seen(7200)], ["", "", "visto há 30 min", "visto há 2 h"])
  eq(L.seenText(member({ updatedAt: null }), NOW, t), "")
})

test("isServiceOn", () => {
  eq(["active\n", "activating\n", "reloading\n"].map(L.isServiceOn), [true, true, true])
  eq(["inactive\n", "failed\n", "deactivating\n", "unknown\n", "", undefined].map(L.isServiceOn), [false, false, false, false, false, false])
})

test("noteText gives the phone's problem and the age", () => {
  const note = extra => L.noteText(member(extra), NOW, t)
  eq(note(), "")
  eq(note({ issue: "ls" }), "", "nothing is missing")
  eq(note({ issue: "ls", battery: null }), "localização desligada no celular")
  eq(note({ issue: "ls", place: "", address: "" }), "localização desligada no celular")
  eq(note({ battery: null }), "")
  eq(note({ issue: "ls", updatedAt: NOW - 3600 }), "localização desligada no celular · visto há 1 h")
  eq(note({ issue: "new", issueTitle: "Something Off", battery: null }), "Something Off")
  eq(note({ updatedAt: NOW - 3600 }), "visto há 1 h")
})

test("initials", () => {
  eq([L.initials("Ana Maria Silva"), L.initials("josé"), L.initials("")], ["AS", "J", "?"])
})

test("catalogs have the same strings", () => {
  eq(Object.keys(catalog("en")).sort(), Object.keys(pt).sort())
})

if (failed) { console.log(failed + " failed"); process.exit(1) }
console.log("all passed")
