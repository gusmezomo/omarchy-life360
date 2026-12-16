import io
import json
import logging
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from email.message import Message
from email.utils import formatdate
from pathlib import Path

DAEMON = Path(__file__).resolve().parent.parent / "daemon/life360d.py"
sys.path.insert(0, str(DAEMON.parent))
import life360d as d  # noqa: E402

TOKEN = "segredo-do-life360"
CIRCLES = "/v4/circles"
NOW = 1_800_000_000

HOME = {"id": "p1", "name": "Casa", "latitude": "-30.0000", "longitude": "-51.0000", "radius": "150"}
WORK = {"id": "p2", "name": "Trabalho", "latitude": "-30.1000", "longitude": "-51.1000", "radius": "200"}


def members_path(circle="c1"):
    return f"/v3/circles/{circle}/members"


def places_path(circle="c1"):
    return f"/v3/circles/{circle}/places"


def member(place=None, lat="-31.0", lng="-52.0", id="m1", first="Ana", **location):
    return {
        "id": id, "firstName": first, "lastName": "Silva", "avatar": None,
        "issues": {"disconnected": "0"},
        "location": {"latitude": lat, "longitude": lng, "accuracy": "10", "name": place,
                     "address1": "Rua A, 1", "address2": None, "shortAddress": "", "since": NOW - 60,
                     "timestamp": str(NOW), "battery": "87.0", "charge": "0", "isDriving": "0",
                     "inTransit": "0", "speed": 0, **location},
    }


class Response(io.BytesIO):
    def __init__(self, status, body, headers):
        super().__init__(body)
        self.status, self.headers = status, headers


class FakeOpener:
    """Responde por caminho. Caminho não previsto falha o teste; nada sai para a rede."""

    def __init__(self):
        self.routes, self.calls, self.requests = {}, [], []

    def set(self, path, body, status=200, headers=None):
        self.routes[path] = (status, body, headers or {})

    def open(self, request, timeout=None):
        path = request.full_url.removeprefix(d.API_BASE)
        self.calls.append(path)
        self.requests.append(request)
        if path not in self.routes:
            raise AssertionError(f"chamada inesperada: {path}")
        status, body, headers = self.routes[path]
        if isinstance(body, Exception):
            raise body
        raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        message = Message()
        for key, value in headers.items():
            message[key] = value
        if status >= 300:
            raise urllib.error.HTTPError(request.full_url, status, "erro", message, io.BytesIO(raw))
        return Response(status, raw, message)


class Base(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.path = self.tmp / "state/life360/state.json"
        self.now = NOW
        self.battery = False
        self.api = FakeOpener()
        self.api.set(CIRCLES, {"circles": [{"id": "c1", "name": "Família"}]})
        self.api.set(places_path(), {"places": [HOME, WORK]})
        self.api.set(members_path(), {"members": [member()]})

    def service(self, config=None, **kwargs):
        clock = lambda: self.now  # noqa: E731
        client = d.Client(TOKEN, self.api, clock)
        return d.Service(d.Config(config or {}, {}), client, self.path, clock, lambda: self.battery, **kwargs)

    def poll(self, service, *members, after=60):
        self.api.set(members_path(), {"members": list(members)})
        self.api.calls.clear()
        self.now += after
        return service.cycle()

    def events(self, service):
        return [(e["kind"], e["place"]) for e in service.state["events"]]

    def two_circles(self):
        self.api.set(CIRCLES, {"circles": [{"id": "c1", "name": "Família"}, {"id": "c2", "name": "Amigos"}]})
        self.api.set(places_path("c2"), {"places": []})
        self.api.set(members_path("c2"), {"members": [member()]})


class PlaceTest(Base):
    def test_transitions(self):
        s = self.service()
        self.poll(s, member("Casa"))
        self.assertEqual(self.events(s), [], "membro novo não gera evento")
        self.poll(s, member("Casa"))
        self.assertEqual(self.events(s), [])
        self.poll(s, member("Trabalho"))
        self.assertEqual(self.events(s), [("leave", "Casa"), ("arrive", "Trabalho")])
        self.assertEqual(s.state["events"][0], {
            "id": 1, "ts": self.now, "circle": "Família", "memberId": "m1", "member": "Ana",
            "kind": "leave", "place": "Casa"})
        self.poll(s, member())
        self.poll(s, member("Casa"))
        self.assertEqual(self.events(s)[2:], [("leave", "Trabalho"), ("arrive", "Casa")])
        self.assertEqual([e["id"] for e in s.state["events"]], [1, 2, 3, 4])

    def test_keeps_last_50_events(self):
        s = self.service()
        for i in range(31):
            self.poll(s, member("Casa" if i % 2 else "Trabalho"))
        self.assertEqual([e["id"] for e in s.state["events"]], list(range(11, 61)))

    def test_missing_location_is_not_a_departure(self):
        s = self.service()
        self.poll(s, member("Casa"))
        self.poll(s, {"id": "m1", "firstName": "Ana", "location": None, "issues": None})
        self.assertEqual(s.state["status"], "ok")
        self.assertEqual(self.events(s), [])
        self.poll(s, member("Casa"))
        self.assertEqual(self.events(s), [])

    def test_geofence_fallback(self):
        s = self.service()
        place = lambda: s.state["circles"][0]["members"][0]["place"]  # noqa: E731
        self.poll(s, member(lat="-30.0009", lng="-51.0"))  # ~100 m, raio 150
        self.assertEqual(place(), "Casa")
        self.poll(s, member(lat="-30.0018", lng="-51.0"))  # ~200 m
        self.assertEqual(place(), "")
        self.assertEqual(self.events(s), [("leave", "Casa")])
        self.poll(s, member("Escola", lat="-30.0", lng="-51.0"))
        self.assertEqual(place(), "Escola", "location.name tem prioridade")

    def test_geofence_picks_nearest_containing(self):
        places = [
            {"name": "Bairro", "lat": 0.0, "lng": 0.0, "radius": 5000.0},
            {"name": "Casa", "lat": 0.01, "lng": 0.0, "radius": 300.0},
            {"name": "Perto, mas fora", "lat": 0.0101, "lng": 0.0, "radius": 1.0},
            {"name": "Incompleto", "lat": None, "lng": 0.0, "radius": 1.0},
        ]
        self.assertEqual(d.geofence(0.0102, 0.0, places), "Casa")
        self.assertEqual(d.geofence(0.02, 0.0, places), "Bairro")
        self.assertEqual(d.geofence(None, None, places), "")
        self.assertAlmostEqual(d.haversine(0, 0, 0, 1), 111195, delta=1)

    def test_string_fields(self):
        m = d.build_member(member(charge="1", isDriving="1", speed="10", battery="87.0"), [])
        self.assertEqual((m["charging"], m["driving"], m["inTransit"], m["disconnected"]),
                         (True, True, False, False))
        self.assertEqual((m["speedKmh"], m["battery"], m["name"], m["address"], m["avatar"]),
                         (36.0, 87, "Ana Silva", "Rua A, 1", ""))
        self.assertEqual(d.build_member(member(speed=-1), [])["speedKmh"], 0)


class TwoCirclesTest(Base):
    def test_member_is_tracked_once(self):
        self.two_circles()
        s = self.service()
        for place in ("Casa", "Trabalho"):
            self.api.set(members_path("c2"), {"members": [member(place)]})
            self.poll(s, member(place))
        self.assertEqual(self.events(s), [("leave", "Casa"), ("arrive", "Trabalho")])
        self.assertEqual(s.state["known"], {"m1": "Trabalho"})
        self.assertEqual([len(c["members"]) for c in s.state["circles"]], [1, 1])

    def test_failed_circle_does_not_create_false_departure(self):
        self.two_circles()  # só c1 tem o place Casa
        s = self.service()
        at_home = member(lat="-30.0", lng="-51.0")
        self.api.set(members_path("c2"), {"members": [at_home]})
        self.poll(s, at_home)
        self.assertEqual(s.state["known"], {"m1": "Casa"})
        self.api.set(members_path(), "oops", 500)
        self.now += 60
        s.cycle()
        self.assertEqual(s.state["status"], "ok")
        self.assertIn("HTTP 500", s.state["message"])
        self.assertEqual(self.events(s), [])
        self.assertEqual(s.state["known"], {"m1": "Casa"})

    def test_filter_by_name_or_id(self):
        self.two_circles()
        for wanted in ("amigos", "c2"):
            self.api.calls.clear()
            self.path.unlink(missing_ok=True)
            s = self.service({"circles": [wanted]})
            s.cycle()
            self.assertEqual([c["id"] for c in s.state["circles"]], ["c2"])
            self.assertEqual(self.api.calls, [CIRCLES, places_path("c2"), members_path("c2")])

    def test_changed_filter_invalidates_cache(self):
        self.two_circles()
        self.service({"circles": ["c1"]}).cycle()
        self.api.calls.clear()
        s = self.service({"circles": ["c2"]})
        s.cycle()
        self.assertEqual(self.api.calls[0], CIRCLES)
        self.assertEqual([c["id"] for c in s.state["circles"]], ["c2"])


class ResponseTest(Base):
    def classify(self, status, body="", headers=None):
        self.api.set(CIRCLES, body, status, headers)
        try:
            d.Client(TOKEN, self.api, lambda: NOW).circles()
        except d.ApiError as e:
            self.assertNotIn(TOKEN, str(e))
            return type(e), getattr(e, "pause", None)
        return None

    def test_classification(self):
        limited = (d.RateLimited, 600)
        self.assertEqual(self.classify(401, {}), (d.AuthError, None))
        for status in (429, 403, 503):
            self.assertEqual(self.classify(status), limited)
        self.assertEqual(self.classify(520, "error code: 1015"), limited)
        self.assertEqual(self.classify(200, "<title>Cloudflare</title>"), limited)
        self.assertEqual(self.classify(500, "oops"), (d.ApiError, None))
        self.assertEqual(self.classify(302, "", {"Location": "https://example.com"}), (d.ApiError, None))
        self.assertEqual(self.classify(200, "[]"), (d.ApiError, None))
        self.assertEqual(self.classify(200, {"circles": None}), (d.ApiError, None))
        self.assertEqual(self.classify(200, urllib.error.URLError(TimeoutError())), (d.ApiError, None))
        self.assertIsNone(self.classify(200, {"circles": [{"id": "1", "name": "Cloudflare"}]}))

    def test_retry_after(self):
        for value, expected in (("120", 120), ("60", 60), ("0", 600), ("59", 600), ("99999", 1800),
                                ("lixo", 600), ("-5", 600), (None, 600),
                                (formatdate(NOW + 300, usegmt=True), 300),
                                (formatdate(NOW - 300, usegmt=True), 600)):
            self.assertEqual(d.rate_limit_pause(value, NOW), expected, value)

    def test_request_headers(self):
        d.Client(TOKEN, self.api).circles()
        headers = {k.lower(): v for k, v in self.api.requests[0].header_items()}
        self.assertEqual(headers, {
            "authorization": f"Bearer {TOKEN}", "accept": "application/json",
            "cache-control": "no-cache", "user-agent": d.USER_AGENT})

    def test_real_opener_refuses_redirects(self):
        request = urllib.request.Request(d.API_BASE, headers={"Authorization": "x"})
        self.assertIsNone(d.NoRedirect().redirect_request(request, None, 302, "", {}, "https://example.com"))


class ScheduleTest(Base):
    def delay(self, service):
        return service.state["nextPollAt"] - self.now

    def test_structure_is_cached(self):
        s = self.service()
        s.cycle()
        self.assertEqual(self.api.calls, [CIRCLES, places_path(), members_path()])
        self.poll(s, member())
        self.assertEqual(self.api.calls, [members_path()])
        self.poll(self.service(), member())
        self.assertEqual(self.api.calls, [members_path()], "o cache sobrevive a reinícios")
        self.poll(s, member(), after=6 * 3600)
        self.assertEqual(self.api.calls, [CIRCLES, places_path(), members_path()])

    def test_backoff_and_cooldown(self):
        s = self.service()
        s.cycle()
        self.assertEqual(self.delay(s), 60)
        self.api.set(members_path(), "", 429)
        self.now += 60
        self.assertFalse(s.cycle())
        self.assertEqual((s.state["status"], self.delay(s)), ("rate_limited", 600))
        self.assertEqual(s.state["lastSuccessAt"], NOW)
        self.assertEqual(len(s.state["circles"][0]["members"]), 1, "mantém os últimos dados")
        # Durante a pausa nada sai para a rede, nem depois de um reinício.
        self.poll(s, member(), after=10)
        self.assertEqual(self.api.calls, [])
        s = self.service()
        self.poll(s, member(), after=10)
        self.assertEqual((self.api.calls, s.state["status"]), ([], "rate_limited"))
        # Depois da pausa: intervalo x4 por 1 h.
        self.assertTrue(self.poll(s, member(), after=580))
        self.assertEqual((s.state["status"], self.delay(s)), ("ok", 240))
        self.poll(s, member(), after=3599)
        self.assertEqual(self.delay(s), 240)
        self.poll(s, member(), after=1)
        self.assertEqual(self.delay(s), 60)

    def test_circles_limited_uses_cache(self):
        s = self.service()
        s.cycle()
        self.api.set(CIRCLES, "error code: 1015", 429)
        self.assertTrue(self.poll(s, member("Casa"), after=6 * 3600))
        self.assertEqual(self.api.calls, [CIRCLES, members_path()])
        self.assertEqual((s.state["status"], self.delay(s)), ("ok", 240))
        self.assertEqual(s.state["circles"][0]["members"][0]["place"], "Casa")
        self.assertEqual(len(s.state["circles"][0]["places"]), 2)
        self.poll(s, member(), after=240)
        self.assertEqual(self.api.calls, [members_path()], "não insiste em /circles")

    def test_circles_limited_without_cache(self):
        self.api.set(CIRCLES, "", 403)
        s = self.service()
        s.cycle()
        self.assertEqual(self.api.calls, [CIRCLES])
        self.assertEqual((s.state["status"], self.delay(s)), ("rate_limited", 600))

    def test_auth_error_retries_with_new_token(self):
        self.api.set(CIRCLES, {}, 401)
        s = self.service(reload_config=lambda: d.Config({"token": "token-novo"}, {}))
        s.cycle()
        self.assertEqual((s.state["status"], self.delay(s)), ("auth_error", 1800))
        self.api.set(CIRCLES, {"circles": [{"id": "c1", "name": "Família"}]})
        self.assertTrue(self.poll(s, member(), after=1800))
        self.assertEqual(self.api.requests[-1].get_header("Authorization"), "Bearer token-novo")

    def test_battery_factor(self):
        self.battery = True
        s = self.service({"batteryFactor": 3})
        s.cycle()
        self.assertEqual(self.delay(s), 180)

    def test_on_battery(self):
        root = self.tmp / "power"

        def supply(name, kind, online=None):
            (root / name).mkdir(parents=True, exist_ok=True)
            (root / name / "type").write_text(kind + "\n")
            if online is not None:
                (root / name / "online").write_text(online + "\n")

        self.assertFalse(d.on_battery(root))
        supply("BAT0", "Battery")
        self.assertFalse(d.on_battery(root), "sem Mains conta como tomada")
        supply("ADP1", "Mains", "0")
        self.assertTrue(d.on_battery(root))
        supply("ADP1", "Mains", "1")
        self.assertFalse(d.on_battery(root))

    def test_wake_forces_poll_except_during_pause(self):
        s = self.service()
        s.cycle()
        s.wake.set()
        s.wait()  # voltaria só em 60 s
        self.assertFalse(s.wake.is_set())
        s.paused_until = self.now + 600
        s.wake.set()
        waiting = threading.Thread(target=s.wait, daemon=True)
        waiting.start()
        waiting.join(0.2)
        self.assertTrue(waiting.is_alive())
        s.request_stop()
        waiting.join(5)
        self.assertFalse(waiting.is_alive())


class StateTest(Base):
    def test_round_trip_and_permissions(self):
        s = self.service()
        self.poll(s, member("Casa"))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        self.assertEqual(os.listdir(self.path.parent), ["state.json"], "sem .tmp sobrando")
        self.assertNotIn(TOKEN, self.path.read_text())
        self.assertEqual(json.loads(self.path.read_text()), s.state)
        # Uma mudança de lugar com o serviço parado vira evento ao voltar.
        restarted = self.service()
        self.assertEqual(restarted.state["status"], "starting")
        self.poll(restarted, member("Trabalho"))
        self.assertEqual(self.events(restarted), [("leave", "Casa"), ("arrive", "Trabalho")])

    def test_failed_write_keeps_previous_file(self):
        d.save_state(self.path, {"a": 1})
        with self.assertRaises(TypeError):
            d.save_state(self.path, {"a": object()})
        self.assertEqual(json.loads(self.path.read_text()), {"a": 1})
        self.assertEqual(os.listdir(self.path.parent), ["state.json"])

    def test_invalid_file_starts_fresh(self):
        self.path.parent.mkdir(parents=True)
        for content in ("{quebrado", "[]", '{"version": 2}', '{"version": 1, "circles": [1]}'):
            self.path.write_text(content)
            self.assertEqual(d.load_state(self.path), d.new_state(), content)

    def test_public_state_hides_private_fields(self):
        self.assertEqual(set(d.public_state(d.new_state())), {
            "version", "status", "message", "updatedAt", "lastSuccessAt", "nextPollAt",
            "circles", "events", "seq"})


class ConfigTest(Base):
    def test_token_cleanup_and_priority(self):
        for raw in ("abc", " Bearer abc\n", '"abc"', "'Bearer abc'", 'Bearer "abc"', 'bearer Bearer abc'):
            self.assertEqual(d.Config({"token": raw}, {}).token, "abc", raw)
        self.assertEqual(d.Config({"token": "a"}, {"LIFE360_TOKEN": "Bearer b"}).token, "b")
        self.assertEqual(d.Config({"token": "Bearer "}, {}).token, "")
        with self.assertRaises(d.ConfigError) as caught:
            d.Config({"token": "segredo\nX: y"}, {})
        self.assertNotIn("segredo", str(caught.exception))

    def test_numbers(self):
        c = d.Config({}, {})
        self.assertEqual((c.interval, c.battery_factor, c.structure_refresh), (60, 2, 21600))
        self.assertEqual(d.Config({"interval": 5}, {}).interval, 30)
        for bad in ("x", None, True, 0, float("nan")):
            with self.assertRaises(d.ConfigError):
                d.Config({"interval": bad}, {})

    def test_serve(self):
        token = "x" * 16
        self.assertIsNone(d.Config({"serve": ""}, {}).serve)
        self.assertEqual(d.Config({"serve": "[::1]:80", "serveToken": token}, {}).serve, ("::1", 80))
        for bad in ({"serve": "127.0.0.1:80", "serveToken": "x" * 15}, {"serve": "127.0.0.1:80"},
                    {"serve": "8080", "serveToken": token}, {"serve": "h:99999", "serveToken": token}):
            with self.assertRaises(d.ConfigError):
                d.Config(bad, {})


class ServerTest(Base):
    def test_state_requires_token(self):
        s = self.service()
        s.cycle()
        token = "token-do-servidor"
        server = d.make_server(("127.0.0.1", 0), token, lambda: s.public_json)  # só loopback
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def get(path, auth=None):
            request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}")
            if auth:
                request.add_header("Authorization", auth)
            try:
                with opener.open(request, timeout=5) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                with e:
                    return e.code, None

        for auth in (None, "Bearer errado", token, f"Basic {token}", "Bearer \xe9"):
            self.assertEqual(get("/state", auth)[0], 401, auth)
        self.assertEqual(get("/outro", f"Bearer {token}")[0], 404)
        status, body = get("/state", f"Bearer {token}")
        self.assertEqual((status, body["status"]), (200, "ok"))
        self.assertNotIn("known", body)
        self.assertNotIn("internal", body)


class ProcessTest(Base):
    def test_signals(self):
        """Processo real, sem token: não chega a abrir conexão."""
        env = {k: v for k, v in os.environ.items() if k != "LIFE360_TOKEN"} | {"HOME": str(self.tmp)}
        state = self.tmp / ".local/state/life360/state.json"

        def wait_for_new(previous):
            deadline = time.time() + 10
            while time.time() < deadline:
                if state.exists():
                    data = json.loads(state.read_text())
                    if data["status"] == "auth_error" and state.stat().st_ino != previous:
                        return state.stat().st_ino
                time.sleep(0.02)
            self.fail("o estado não foi atualizado")

        with subprocess.Popen([sys.executable, "-B", str(DAEMON)], env=env, stderr=subprocess.PIPE) as p:
            try:
                first = wait_for_new(None)
                p.send_signal(signal.SIGUSR1)
                wait_for_new(first)
                p.send_signal(signal.SIGTERM)
                self.assertEqual(p.wait(10), 0)
            finally:
                p.kill()


if __name__ == "__main__":
    unittest.main()
