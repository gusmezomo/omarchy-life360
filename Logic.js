.pragma library

// Pure helpers for the Life360 widget. No QML dependencies, so this file can
// be tested with plain node (see tests/logic.test.js).
//
// Every time is epoch seconds, as life360d writes them. `t` is the catalog
// lookup: a function from key to string.

var STATUSES = ["starting", "ok", "rate_limited", "auth_error", "error"]
// Kinds of event, and the setting that turns each notification off.
var EVENT_SETTINGS = { arrive: "notifyArrive", leave: "notifyLeave", driveEnd: "notifyDriveEnd" }
var MAX_TEXT = 200
var MAX_URL = 2048
var MAX_CIRCLES = 20
var MAX_MEMBERS = 50
var MAX_EVENTS = 50
var MIN_INTERVAL = 30
var DEFAULT_INTERVAL = 120
// life360d ignores a refresh this soon after its last poll.
var REFRESH_GAP = 30
// A phone lying still can go quiet for a while with nothing wrong.
var SEEN_AFTER = 30 * 60
var LOW_BATTERY = 15
// Back above this, a low battery can be notified again, so a level hovering
// around the limit doesn't repeat itself.
var BATTERY_RECOVERED = 20

// Newest event already handled, and the update it came from. A .pragma library
// is shared by every instance of the widget, and there is one per monitor, so
// each event is notified once however many monitors there are.
var lastEventId = null
var lastEventStamp = 0

// Same idea for low batteries: ids of the members already handled.
var lowBatteryIds = null
var lowBatteryStamp = 0

// --- Parsing -----------------------------------------------------------------

function isPlainObject(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v)
}

function text(v) {
  return typeof v === "string" ? v.trim().slice(0, MAX_TEXT) : ""
}

function number(v) {
  return typeof v === "number" && isFinite(v) ? v : null
}

function inRange(v, min, max) {
  var n = number(v)
  return n !== null && n >= min && n <= max ? n : null
}

// Objects of a list, capped, each passed through `read`; unusable ones drop.
function readList(list, max, read) {
  return list.slice(0, max).filter(isPlainObject).map(read).filter(function(v) { return v !== null })
}

// An absolute path, or "".
function localPath(v) {
  return typeof v === "string" && v.length <= 1024 && /^\/[^\x00-\x1f\x7f]+$/.test(v) ? v : ""
}

function readMember(raw) {
  if (!text(raw.id)) return null
  var avatar = typeof raw.avatar === "string" ? raw.avatar : ""
  return {
    id: text(raw.id),
    name: text(raw.name) || text(raw.firstName),
    firstName: text(raw.firstName) || text(raw.name),
    avatar: avatar.length <= MAX_URL && /^https:\/\/\S+$/i.test(avatar) ? avatar : "",
    photo: localPath(raw.photo),
    place: text(raw.place),
    address: text(raw.address),
    since: number(raw.since),
    updatedAt: number(raw.updatedAt),
    battery: inRange(raw.battery, 0, 100),
    charging: raw.charging === true,
    driving: raw.driving === true,
    speedKmh: inRange(raw.speedKmh, 0, 2000) || 0,
    disconnected: raw.disconnected === true,
    issue: text(raw.issue),
    issueTitle: text(raw.issueTitle)
  }
}

function readCircle(raw) {
  if (!text(raw.id) || !Array.isArray(raw.members)) return null
  return { id: text(raw.id), name: text(raw.name), members: readList(raw.members, MAX_MEMBERS, readMember) }
}

function readEvent(raw) {
  var id = number(raw.id)
  if (id === null || !EVENT_SETTINGS.hasOwnProperty(raw.kind)) return null
  return {
    id: id, ts: number(raw.ts) || 0, kind: raw.kind,
    circle: text(raw.circle), memberId: text(raw.memberId), member: text(raw.member), place: text(raw.place)
  }
}

// Validated copy of the daemon's state.json, or null when it is unusable.
function parseState(json) {
  var raw
  try { raw = JSON.parse(json) } catch (e) { return null }
  if (!isPlainObject(raw) || raw.version !== 1 || STATUSES.indexOf(raw.status) === -1
      || !Array.isArray(raw.circles) || !Array.isArray(raw.events)) return null
  return {
    status: raw.status,
    message: text(raw.message),
    updatedAt: number(raw.updatedAt),
    lastSuccessAt: number(raw.lastSuccessAt),
    nextPollAt: number(raw.nextPollAt),
    slowUntil: number(raw.slowUntil),
    circles: readList(raw.circles, MAX_CIRCLES, readCircle),
    // The daemon appends, so the newest are at the end.
    events: readList(raw.events.slice(-MAX_EVENTS), MAX_EVENTS, readEvent)
      .sort(function(a, b) { return a.id - b.id })
  }
}

// --- Freshness ---------------------------------------------------------------

// When the data becomes stale: three expected intervals after the last
// success. The interval is the gap the daemon left between its last poll and
// the next, which already counts battery and cool-down.
function staleAt(state) {
  if (!state || state.lastSuccessAt === null) return 0
  var interval = DEFAULT_INTERVAL
  // While starting, updatedAt is still from the previous run.
  if (state.status !== "starting" && state.nextPollAt !== null && state.updatedAt !== null)
    interval = Math.max(MIN_INTERVAL, state.nextPollAt - state.updatedAt)
  return state.lastSuccessAt + 3 * interval
}

function isStale(state, now) {
  return now > staleAt(state)
}

// When a refresh will be accepted again: the daemon turns down one that comes
// right after a poll or during a pause Life360 asked for.
function refreshAt(state) {
  if (!state) return 0
  if (state.status === "rate_limited") return state.nextPollAt || 0
  return state.updatedAt === null ? 0 : state.updatedAt + REFRESH_GAP
}

// --- Text --------------------------------------------------------------------

// Fills %1, %2... in one pass, so a value holding "%2" stays as it is.
function fill(template, values) {
  return String(template).replace(/%(\d)/g, function(whole, n) {
    var value = values[Number(n) - 1]
    return value === undefined ? whole : String(value)
  })
}

function clock(ts) {
  var d = new Date(ts * 1000)
  return ("0" + d.getHours()).slice(-2) + ":" + ("0" + d.getMinutes()).slice(-2)
}

function sameDay(a, b) {
  return new Date(a * 1000).toDateString() === new Date(b * 1000).toDateString()
}

function relativeTime(ts, now, t) {
  var minutes = Math.floor(Math.max(0, now - ts) / 60)
  if (minutes < 1) return t("time.now")
  if (minutes < 60) return fill(t("time.minutes"), [minutes])
  if (minutes < 1440) return fill(t("time.hours"), [Math.floor(minutes / 60)])
  return fill(t("time.days"), [Math.floor(minutes / 1440)])
}

function updatedText(state, now, t) {
  if (!state || state.lastSuccessAt === null) return t("neverUpdated")
  return fill(t("updated"), [relativeTime(state.lastSuccessAt, now, t)])
}

function memberStatus(member, now, t) {
  var where = member.place || member.address
  function withWhere(status) { return where ? fill(t("member.pair"), [status, where]) : status }

  if (member.disconnected) return withWhere(t("member.disconnected"))
  if (member.driving) {
    var speed = Math.round(member.speedKmh)
    return withWhere(speed > 0 ? fill(t("member.drivingSpeed"), [speed]) : t("member.driving"))
  }
  if (!where) return t("member.unknown")
  if (!member.since) return where
  // A bare hour would mislead once it is from another day.
  return sameDay(member.since, now)
    ? fill(t("member.since"), [where, clock(member.since)])
    : fill(t("member.pair"), [where, relativeTime(member.since, now, t)])
}

// "seen 20 min ago" once the phone has been quiet for a while, else "".
function seenText(member, now, t) {
  if (member.updatedAt === null || now - member.updatedAt < SEEN_AFTER) return ""
  return fill(t("member.seen"), [relativeTime(member.updatedAt, now, t)])
}

// What is wrong on the person's phone, or "". Codes without a translation
// show Life360's own title, which is in English.
function issueText(member, t) {
  if (member.issue === "ls") return t("issue.location")
  if (member.issue === "ap_i") return t("issue.motion")
  return member.issueTitle
}

// The line under the status: how old the data is, and why some is missing.
// Life360 can keep reporting an issue while the phone sends everything, so it
// is only worth showing when something is in fact missing.
function noteText(member, now, t) {
  var seen = seenText(member, now, t)
  var incomplete = seen !== "" || member.battery === null || !(member.place || member.address)
  var issue = incomplete ? issueText(member, t) : ""
  return issue && seen ? fill(t("member.pair"), [issue, seen]) : issue || seen
}

function isLowBattery(member) {
  return member.battery !== null && member.battery <= LOW_BATTERY && !member.charging
}

function eventText(event, t) {
  return fill(t("event." + event.kind), [event.member, event.place])
}

// Whether `systemctl is-active` output means the service is on. It reads
// "activating" between automatic restarts and "reloading" during a refresh.
function isServiceOn(output) {
  return ["active", "activating", "reloading"].indexOf(String(output || "").trim()) !== -1
}

// What needs saying about the state, or "" when all is well.
function statusText(state, serviceOn, now, t) {
  if (!serviceOn) return t("status.off")
  if (!state) return t("status.missing")
  if (state.status === "auth_error") return t("status.authError")
  if (state.status === "rate_limited" && state.nextPollAt !== null)
    return fill(t("status.rateLimited"), [clock(state.nextPollAt)])
  if (state.status === "error") return fill(t("status.error"), [state.message])
  if (state.status === "starting") return t("status.starting")
  if (isStale(state, now)) return t("status.stale")
  return state.slowUntil !== null && state.slowUntil > now ? fill(t("status.slow"), [clock(state.slowUntil)]) : ""
}

function initials(name) {
  var words = String(name || "").split(/\s+/).filter(Boolean)
  if (!words.length) return "?"
  var last = words.length > 1 ? Array.from(words[words.length - 1])[0] : ""
  return (Array.from(words[0])[0] + last).toUpperCase()
}

// Nerd Font md-battery glyphs, in tenths; "" when the level is unknown.
function batteryGlyph(percent, charging) {
  if (typeof percent !== "number" || !isFinite(percent)) return ""
  if (charging) return String.fromCodePoint(0xF0084)
  var tenths = Math.round(Math.max(0, Math.min(100, percent)) / 10)
  if (tenths === 0) return String.fromCodePoint(0xF008E)
  if (tenths === 10) return String.fromCodePoint(0xF0079)
  return String.fromCodePoint(0xF0079 + tenths)
}

// --- Events ------------------------------------------------------------------

function recentEvents(state, count) {
  return state ? state.events.slice(-count).reverse() : []
}

// Events newer than the last one handled, filtered by the notifyArrive and
// notifyLeave settings. The first call only takes note of where things stand,
// so restarting the shell doesn't replay old events.
function eventsToNotify(state, settings) {
  if (!state) return []
  var stamp = state.updatedAt || 0
  // Another monitor's widget has already read something newer.
  if (lastEventId !== null && stamp < lastEventStamp) return []
  var newest = state.events.length ? state.events[state.events.length - 1].id : 0
  var previous = lastEventId
  lastEventId = newest
  lastEventStamp = stamp
  // A lower id means the daemon's state was reset and its count restarted.
  if (previous === null || newest <= previous) return []
  var wanted = settings || {}
  return state.events.filter(function(e) {
    return e.id > previous && wanted[EVENT_SETTINGS[e.kind]] !== false
  })
}

// Local picture of a member, or "" when there is none.
function photoOf(state, memberId) {
  for (var i = 0; i < state.circles.length; i++) {
    var members = state.circles[i].members
    for (var j = 0; j < members.length; j++)
      if (members[j].id === memberId && members[j].photo) return members[j].photo
  }
  return ""
}

// Members whose battery has just become low, as { member, battery, circle, photo }.
// Each is returned once, until the phone charges again. Like events, the first
// read only takes note.
function lowBatteriesToNotify(state, enabled) {
  if (!state) return []
  var stamp = state.updatedAt || 0
  if (lowBatteryIds !== null && stamp < lowBatteryStamp) return []
  var first = lowBatteryIds === null
  if (first) lowBatteryIds = {}
  lowBatteryStamp = stamp
  var out = []
  state.circles.forEach(function(circle) {
    circle.members.forEach(function(m) {
      if (isLowBattery(m)) {
        if (!first && !lowBatteryIds[m.id] && enabled !== false)
          out.push({ member: m.firstName, battery: m.battery, circle: circle.name, photo: m.photo })
        lowBatteryIds[m.id] = true
      } else if (m.charging || m.battery > BATTERY_RECOVERED) {
        delete lowBatteryIds[m.id]
      }
    })
  })
  return out
}

// Arguments for omarchy-notification-send. It reads options before the
// headline and after it, so text from Life360 must not begin with a dash.
// The glyph shows when there is no photo or it doesn't load.
function notificationCommand(glyph, photo, headline, circle) {
  function plain(s) { return s.replace(/^[\s-]+/, "") }
  return ["omarchy-notification-send", "-g", glyph, "-u", "normal"]
    .concat(photo ? ["--image", photo] : [], [plain(headline) || "Life360", plain(circle)])
}

// The end of a drive says where under the headline, as streets are long.
function eventNotification(event, photo, t) {
  var detail = event.kind === "driveEnd" && event.place ? event.place : event.circle
  return notificationCommand(String.fromCodePoint(0xF034E), photo, eventText(event, t), detail)
}

function batteryNotification(low, t) {
  return notificationCommand(String.fromCodePoint(0xF0083), low.photo,
    fill(t("event.lowBattery"), [low.member, Math.round(low.battery)]), low.circle)
}
