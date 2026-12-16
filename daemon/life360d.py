#!/usr/bin/env python3
"""life360d: consulta a API não oficial do Life360 e grava um snapshot JSON.

O snapshot (~/.local/state/life360/state.json) é lido pelo widget da barra.
Endpoints, headers e limites seguem o projeto MIT inventwo/ioBroker.life360ng.
Todos os horários do snapshot são epoch em segundos.
"""

import argparse
import hmac
import http.client
import json
import logging
import math
import os
import re
import signal
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CONFIG_PATH = Path.home() / ".config/life360/config.json"
STATE_PATH = Path.home() / ".local/state/life360/state.json"
POWER_SUPPLY_DIR = Path("/sys/class/power_supply")

API_BASE = "https://api-cloudfront.life360.com"
USER_AGENT = "com.life360.android.safetymapd/KOKO/23.50.0 android/13"
REQUEST_TIMEOUT = 20

MIN_INTERVAL = 30
RATE_LIMIT_PAUSE = 10 * 60
RETRY_AFTER_MIN = 60
RETRY_AFTER_MAX = 30 * 60
COOLDOWN_SECONDS = 60 * 60
COOLDOWN_FACTOR = 4
AUTH_RETRY = 30 * 60
STRUCTURE_ERROR_RETRY = 10 * 60
MAX_EVENTS = 50
MIN_SERVE_TOKEN = 16

# Campos de uso interno, que ficam no arquivo mas não em --once nem em /state.
PRIVATE_FIELDS = ("known", "internal")

log = logging.getLogger("life360d")


class ConfigError(Exception):
    """Configuração inválida. A mensagem nunca contém segredos."""


class ApiError(Exception):
    """Falha ao consultar a API. A mensagem nunca contém o token nem o corpo."""

    def __init__(self, message, http_status=None):
        super().__init__(message)
        self.http_status = http_status


class AuthError(ApiError):
    pass


class RateLimited(ApiError):
    def __init__(self, message, pause, http_status=None):
        super().__init__(message, http_status)
        self.pause = pause


# --- Conversões ------------------------------------------------------------


def to_float(value):
    """Número finito, ou None. A API manda números como string."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def to_int(value):
    number = to_float(value)
    return None if number is None else round(number)


def to_bool(value):
    """A API manda "0"/"1"; bool("0") seria True."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true")
    return bool(value)


def to_text(value):
    return value.strip() if isinstance(value, str) else ""


def dicts(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


# --- Configuração ----------------------------------------------------------


def clean_token(raw):
    """Remove espaços, aspas e "Bearer " que vierem colados no token."""
    token = raw if isinstance(raw, str) else ""
    while True:
        cleaned = token.strip().strip("\"'").strip()
        cleaned = re.sub(r"^bearer(\s+|$)", "", cleaned, flags=re.IGNORECASE)
        if cleaned == token:
            break
        token = cleaned
    # Um caractere inválido faria http.client citar o token na exceção.
    if token and not re.fullmatch(r"[\x21-\x7e]+", token):
        raise ConfigError("token contém espaços ou caracteres inválidos")
    return token


def parse_serve(value):
    """"host:porta" -> (host, porta); vazio -> None."""
    if not value:
        return None
    host, sep, port = value.rpartition(":") if isinstance(value, str) else ("", "", "")
    host = host.strip().removeprefix("[").removesuffix("]")
    if not sep or not host or not re.fullmatch(r"[0-9]{1,5}", port) or not 0 < int(port) < 65536:
        raise ConfigError('serve deve ter o formato "host:porta"')
    return host, int(port)


class Config:
    def __init__(self, data=None, env=None):
        data = {} if data is None else data
        env = os.environ if env is None else env
        if not isinstance(data, dict):
            raise ConfigError("o config.json deve conter um objeto JSON")

        def number(key, default, minimum):
            if key not in data:
                return default
            value = None if isinstance(data[key], bool) else to_float(data[key])
            if value is None or value <= 0:
                raise ConfigError(f"{key} deve ser um número positivo")
            return max(minimum, value)

        self.token = clean_token(env.get("LIFE360_TOKEN")) or clean_token(data.get("token"))
        self.interval = number("interval", 60, MIN_INTERVAL)
        self.battery_factor = number("batteryFactor", 2, 1)
        self.structure_refresh = number("structureRefreshHours", 6, 0) * 3600

        circles = data.get("circles") or []
        if isinstance(circles, str):
            circles = [circles]
        if not isinstance(circles, list) or not all(isinstance(c, str) for c in circles):
            raise ConfigError("circles deve ser uma lista de nomes ou ids")
        self.circles = sorted({c.strip().casefold() for c in circles if c.strip()})

        self.serve = parse_serve(data.get("serve"))
        self.serve_token = to_text(data.get("serveToken"))
        if self.serve and len(self.serve_token) < MIN_SERVE_TOKEN:
            raise ConfigError(f"serve exige um serveToken com pelo menos {MIN_SERVE_TOKEN} caracteres")

    @classmethod
    def load(cls, path=None, env=None):
        path = path or CONFIG_PATH
        try:
            mode = path.stat().st_mode
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls({}, env)
        except OSError as e:
            raise ConfigError(f"não foi possível ler {path}: {e.strerror}") from None
        except ValueError:
            raise ConfigError(f"{path} não é um JSON válido") from None
        if mode & 0o077:
            log.warning("%s pode ser lido por outros usuários; rode chmod 600 nele", path)
        return cls(data, env)

    def wants_circle(self, circle):
        return (
            not self.circles
            or circle["id"].casefold() in self.circles
            or circle["name"].strip().casefold() in self.circles
        )


def on_battery(root=None):
    """True só se houver fonte "Mains" e nenhuma delas estiver ligada."""
    found = False
    for supply in Path(root or POWER_SUPPLY_DIR).glob("*"):
        try:
            if (supply / "type").read_text().strip() != "Mains":
                continue
            online = (supply / "online").read_text().strip()
        except OSError:
            continue
        if online != "0":
            return False
        found = True
    return found


# --- API -------------------------------------------------------------------


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """O urllib reenviaria o Authorization para o host de destino."""

    def redirect_request(self, *args, **kwargs):
        return None


def rate_limit_pause(retry_after, now):
    """Segundos de pausa. Retry-After ausente, inválido ou < 60 s vale 10 min.

    O Cloudflare às vezes manda "Retry-After: 0" junto do 429; obedecer
    prolongaria o bloqueio.
    """
    value = (retry_after or "").strip()
    if re.fullmatch(r"[0-9]{1,9}", value):
        seconds = int(value)
    else:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - now
        except (TypeError, ValueError, OverflowError):
            return RATE_LIMIT_PAUSE
    if seconds < RETRY_AFTER_MIN:
        return RATE_LIMIT_PAUSE
    return min(seconds, RETRY_AFTER_MAX)


def parse_response(status, headers, body, now):
    """Devolve o objeto JSON de uma resposta 200, ou lança o ApiError adequado."""
    if status == 401:
        raise AuthError("token recusado pelo Life360 (HTTP 401)", status)
    if status == 200:
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        # Um JSON válido nunca é bloqueio, mesmo que um endereço cite "Cloudflare".
        if isinstance(data, dict):
            return data
    text = body.decode("utf-8", "replace").lower()
    if status in (429, 403, 503) or "error code: 1015" in text or "cloudflare" in text:
        pause = rate_limit_pause(headers.get("Retry-After") if headers else None, now)
        raise RateLimited(f"bloqueado pelo rate limit do Life360 (HTTP {status})", pause, status)
    if status == 200:
        raise ApiError("resposta inesperada do Life360 (não é um objeto JSON)", status)
    raise ApiError(f"o Life360 respondeu HTTP {status}", status)


class Client:
    def __init__(self, token, opener=None, clock=time.time):
        self.token = token
        self.opener = opener or urllib.request.build_opener(NoRedirect)
        self.clock = clock

    def get(self, path):
        if not self.token:
            raise AuthError("token ausente: defina token no config.json ou LIFE360_TOKEN")
        request = urllib.request.Request(
            API_BASE + path,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
                "Cache-Control": "no-cache",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            try:
                response = self.opener.open(request, timeout=REQUEST_TIMEOUT)
            except urllib.error.HTTPError as e:
                response = e
            with response:
                status, headers, body = response.status, response.headers, response.read()
        except (OSError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", None) or e
            detail = reason.strerror if isinstance(reason, OSError) else None
            raise ApiError(f"falha de rede: {detail or type(reason).__name__}") from None
        return parse_response(status, headers, body, self.clock())

    def _list(self, path, key):
        items = self.get(path).get(key)
        if not isinstance(items, list):
            raise ApiError(f'resposta do Life360 sem a lista "{key}"')
        return [item for item in dicts(items) if item.get("id")]

    def circles(self):
        return [
            {"id": str(c["id"]), "name": to_text(c.get("name"))}
            for c in self._list("/v4/circles", "circles")
        ]

    def members(self, circle_id):
        return self._list(f"/v3/circles/{urllib.parse.quote(circle_id, safe='')}/members", "members")

    def places(self, circle_id):
        places = []
        for p in self._list(f"/v3/circles/{urllib.parse.quote(circle_id, safe='')}/places", "places"):
            places.append({
                "id": str(p["id"]),
                "name": to_text(p.get("name")),
                "lat": to_float(p.get("latitude")),
                "lng": to_float(p.get("longitude")),
                "radius": to_float(p.get("radius")),
            })
        return places


# --- Lugares ---------------------------------------------------------------


def haversine(lat1, lng1, lat2, lng2):
    """Distância em metros."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    )
    return 2 * 6371000 * math.asin(min(1, math.sqrt(a)))


def geofence(lat, lng, places):
    """Nome do place mais próximo cujo raio contém a coordenada, ou ""."""
    best_name, best_distance = "", math.inf
    if lat is None or lng is None:
        return ""
    for place in places:
        if None in (place["lat"], place["lng"], place["radius"]) or not place["name"]:
            continue
        distance = haversine(lat, lng, place["lat"], place["lng"])
        if distance <= place["radius"] and distance < best_distance:
            best_name, best_distance = place["name"], distance
    return best_name


def build_member(raw, places):
    """Converte um membro da API para o formato do snapshot."""
    loc = raw.get("location") if isinstance(raw.get("location"), dict) else {}
    issues = raw.get("issues") if isinstance(raw.get("issues"), dict) else {}
    lat, lng = to_float(loc.get("latitude")), to_float(loc.get("longitude"))
    first, last = to_text(raw.get("firstName")), to_text(raw.get("lastName"))
    address = ", ".join(filter(None, (to_text(loc.get("address1")), to_text(loc.get("address2")))))
    return {
        "id": str(raw["id"]),
        "name": f"{first} {last}".strip(),
        "firstName": first,
        "avatar": to_text(raw.get("avatar")),
        "lat": lat,
        "lng": lng,
        "accuracy": to_float(loc.get("accuracy")),
        "place": to_text(loc.get("name")) or geofence(lat, lng, places),
        "address": address or to_text(loc.get("shortAddress")),
        "since": to_int(loc.get("since")),
        "updatedAt": to_int(loc.get("timestamp")),
        "battery": to_int(loc.get("battery")),
        "charging": to_bool(loc.get("charge")),
        "driving": to_bool(loc.get("isDriving")),
        "inTransit": to_bool(loc.get("inTransit")),
        # A API usa m/s, com -1 para "desconhecida".
        "speedKmh": round(max(0, to_float(loc.get("speed")) or 0) * 3.6, 1),
        "disconnected": to_bool(issues.get("disconnected")),
    }


# --- Estado ----------------------------------------------------------------


def new_state():
    return {
        "version": 1,
        "status": "starting",
        "message": "",
        "updatedAt": None,
        "lastSuccessAt": None,
        "nextPollAt": None,
        "circles": [],
        "events": [],
        "seq": 0,
        "known": {},
        "internal": {"structureDueAt": 0, "structureFilter": [], "cooldownUntil": 0},
    }


def load_state(path):
    """Carrega o estado anterior; arquivo ausente ou inválido vira estado novo."""
    state = new_state()
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return state
    except (OSError, ValueError) as e:
        log.warning("estado anterior ignorado (%s)", type(e).__name__)
        return state
    valid = (
        isinstance(saved, dict)
        and saved.get("version") == 1
        and all(isinstance(saved.get(k), type(state[k])) for k in ("circles", "events", "seq", "known"))
        and all(
            isinstance(c, dict)
            and isinstance(c.get("id"), str)
            and isinstance(c.get("name"), str)
            and isinstance(c.get("places"), list)
            and isinstance(c.get("members"), list)
            for c in saved["circles"]
        )
    )
    if not valid:
        log.warning("estado anterior ignorado (formato desconhecido)")
        return state
    internal = saved.get("internal")
    state.update({k: saved[k] for k in state if k in saved and k != "internal"})
    if isinstance(internal, dict):
        state["internal"].update({k: internal[k] for k in state["internal"] if k in internal})
    return state


def save_state(path, state):
    """Gravação atômica: diretório 0700, arquivo 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)  # já nasce 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def public_state(state):
    return {k: v for k, v in state.items() if k not in PRIVATE_FIELDS}


# --- Serviço ---------------------------------------------------------------


class Service:
    def __init__(self, config, client, state_path=None, clock=time.time, battery=on_battery,
                 reload_config=None):
        self.config = config
        self.client = client
        self.state_path = state_path or STATE_PATH
        self.clock = clock
        self.battery = battery
        self.reload_config = reload_config
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.paused_until = 0
        self.state = load_state(self.state_path)
        self._resume()
        self._publish()

    def _resume(self):
        """Ajusta o estado carregado ao relógio e à configuração atuais."""
        now, state, internal = self.clock(), self.state, self.state["internal"]
        internal["cooldownUntil"] = min(
            to_float(internal["cooldownUntil"]) or 0, now + RETRY_AFTER_MAX + COOLDOWN_SECONDS)
        internal["structureDueAt"] = min(
            to_float(internal["structureDueAt"]) or 0, now + self.config.structure_refresh)
        if internal["structureFilter"] != self.config.circles:
            internal["structureDueAt"] = 0
            state["circles"] = [c for c in state["circles"] if self.config.wants_circle(c)]
        # Reiniciar o serviço não pode furar uma pausa por rate limit.
        next_poll = to_float(state["nextPollAt"]) or 0
        if state["status"] == "rate_limited" and next_poll > now:
            self.paused_until = state["nextPollAt"] = min(next_poll, now + RETRY_AFTER_MAX)
        else:
            state.update(status="starting", message="", nextPollAt=int(now))

    def _publish(self):
        # Bytes prontos e trocados de uma vez: as threads HTTP nunca veem um estado parcial.
        self.public_json = json.dumps(public_state(self.state), ensure_ascii=False).encode()

    def save(self):
        self._publish()
        try:
            save_state(self.state_path, self.state)
        except OSError as e:
            log.error("não foi possível gravar o estado: %s", e.strerror)
            return False
        return True

    # Ciclo

    def cycle(self):
        """Faz uma consulta completa e grava o estado. Devolve True se deu certo."""
        now = self.clock()
        if now < self.paused_until:
            log.warning("consulta ignorada: pausa por rate limit por mais %d s", self.paused_until - now)
            return False
        state = self.state
        try:
            self._refresh_token()
            notes = self._refresh_structure(now) + self._poll_members(now)
            state.update(status="ok", message="; ".join(notes), lastSuccessAt=int(now))
            delay = self._interval(now)
        except RateLimited as e:
            delay = e.pause
            self.paused_until = now + delay
            state["internal"]["cooldownUntil"] = self.paused_until + COOLDOWN_SECONDS
            state.update(status="rate_limited", message=str(e))
        except AuthError as e:
            delay = AUTH_RETRY
            state.update(status="auth_error", message=str(e))
        except ApiError as e:
            delay = self._interval(now)
            state.update(status="error", message=str(e))
        except Exception as e:
            # Sem str(e): não há garantia do que a mensagem contém.
            log.error("erro interno %s\n%s", type(e).__name__, "".join(traceback.format_tb(e.__traceback__)))
            delay = self._interval(now)
            state.update(status="error", message=f"erro interno ({type(e).__name__})")
        state["updatedAt"] = int(now)
        state["nextPollAt"] = int(self.clock() + delay)
        saved = self.save()
        ok = state["status"] == "ok"
        log.log(logging.INFO if ok else logging.WARNING, "%s%s; próxima consulta em %d s",
                state["status"], f" ({state['message']})" if state["message"] else "", delay)
        return ok and saved

    def _interval(self, now):
        interval = self.config.interval
        if self.battery():
            interval *= self.config.battery_factor
        if now < self.state["internal"]["cooldownUntil"]:
            interval *= COOLDOWN_FACTOR
        return interval

    def _refresh_token(self):
        """Relê o token após auth_error, para aceitar um token novo sem reiniciar."""
        if self.reload_config and (self.state["status"] == "auth_error" or not self.client.token):
            try:
                self.client.token = self.reload_config().token
            except ConfigError as e:
                raise AuthError(f"configuração inválida: {e}") from None

    def _refresh_structure(self, now):
        """Atualiza círculos e places quando vencidos. Devolve avisos.

        Com cache, uma falha aqui não impede a consulta dos membros.
        """
        state, internal = self.state, self.state["internal"]
        if state["circles"] and now < internal["structureDueAt"]:
            return []
        old = {c["id"]: c for c in state["circles"]}
        failure = None
        try:
            found = self.client.circles()
            circles = [c for c in found if self.config.wants_circle(c)]
            if not circles:
                raise ApiError("nenhum círculo corresponde ao filtro circles" if found
                               else "a conta não tem círculos")
        except AuthError:
            raise
        except ApiError as e:
            if not old:
                raise
            failure, circles = e, list(old.values())
        else:
            for circle in circles:
                cached = old.get(circle["id"], {})
                circle["places"] = cached.get("places", [])
                circle["members"] = cached.get("members", [])
                if failure or self.stop.is_set():
                    continue
                try:
                    circle["places"] = self.client.places(circle["id"])
                except AuthError:
                    raise
                except ApiError as e:
                    failure = e
        state["circles"] = circles
        internal["structureFilter"] = self.config.circles
        if failure is None:
            internal["structureDueAt"] = now + self.config.structure_refresh
            return []
        if isinstance(failure, RateLimited):
            # Só a estrutura foi limitada: os membros seguem, mas em ritmo reduzido.
            internal["cooldownUntil"] = max(internal["cooldownUntil"], now + COOLDOWN_SECONDS)
            internal["structureDueAt"] = now + COOLDOWN_SECONDS
        else:
            internal["structureDueAt"] = now + STRUCTURE_ERROR_RETRY
        return [f"círculos e places em cache: {failure}"]

    def _poll_members(self, now):
        """Consulta os membros de cada círculo e gera os eventos. Devolve avisos."""
        fatal, errors, fetched, skipped_ids = None, [], [], set()
        for circle in self.state["circles"]:
            if fatal is None and not self.stop.is_set():
                try:
                    raw_members = self.client.members(circle["id"])
                    circle["members"] = [build_member(m, circle["places"]) for m in raw_members]
                    fetched.append(circle)
                    continue
                except (RateLimited, AuthError) as e:
                    fatal = e
                except ApiError as e:
                    errors.append(e)
                    if e.http_status == 404:
                        # O círculo pode ter sumido: antecipa a estrutura, sem insistir.
                        internal = self.state["internal"]
                        internal["structureDueAt"] = min(
                            internal["structureDueAt"], now + STRUCTURE_ERROR_RETRY)
            skipped_ids.update(m["id"] for m in circle["members"] if isinstance(m, dict) and "id" in m)
        self._track(fetched, skipped_ids, now)
        if fatal:
            raise fatal
        if errors and not fetched:
            raise errors[0]
        return [f"membros desatualizados em {len(errors)} círculo(s): {errors[0]}"] if errors else []

    def _track(self, circles, skipped_ids, now):
        """Compara o lugar de cada pessoa com o anterior e registra os eventos.

        Quem está em vários círculos conta uma vez, com o primeiro lugar não
        vazio. Quem também está num círculo que falhou espera o próximo ciclo:
        o lugar pode só existir naquele círculo, e a falta dele não é uma saída.
        """
        current = {}
        for circle in circles:
            for member in circle["members"]:
                # Sem localização (compartilhamento pausado) não se sabe se a pessoa saiu.
                if not member["place"] and (member["lat"] is None or member["lng"] is None):
                    continue
                if member["id"] not in current or (member["place"] and not current[member["id"]][1]["place"]):
                    current[member["id"]] = (circle, member)
        known = self.state["known"]
        for member_id, (circle, member) in current.items():
            if member_id in skipped_ids:
                continue
            before, after = known.get(member_id), member["place"]
            known[member_id] = after
            if before is None or before == after:
                continue
            for kind, place in (("leave", before), ("arrive", after)):
                if place:
                    self.state["seq"] += 1
                    self.state["events"].append({
                        "id": self.state["seq"],
                        "ts": int(now),
                        "circle": circle["name"],
                        "memberId": member_id,
                        "member": member["firstName"],
                        "kind": kind,
                        "place": place,
                    })
        del self.state["events"][:-MAX_EVENTS]

    # Loop

    def wait(self):
        """Espera a próxima consulta, um SIGUSR1 ou o encerramento."""
        while not self.stop.is_set():
            remaining = self.state["nextPollAt"] - self.clock()
            if remaining <= 0:
                return
            # Em fatias: o relógio do Event para durante a suspensão do notebook.
            if self.wake.wait(min(remaining, 30)):
                self.wake.clear()
                if self.clock() >= self.paused_until:
                    return
                log.warning("SIGUSR1 ignorado: pausa por rate limit em andamento")

    def run(self):
        self.save()
        while True:
            self.wait()
            if self.stop.is_set():
                return
            self.cycle()

    def request_stop(self):
        self.stop.set()
        self.wake.set()


# --- Servidor HTTP ---------------------------------------------------------


def make_server(address, token, get_body):
    """Servidor com GET /state protegido por Bearer. get_body devolve bytes JSON."""
    expected = token.encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "life360d"
        sys_version = ""
        timeout = 10

        def do_GET(self):
            scheme, _, given = self.headers.get("Authorization", "").partition(" ")
            # http.server decodifica os headers como latin-1.
            given = given.strip().encode("latin-1", "replace")
            if not hmac.compare_digest(given, expected) or scheme.lower() != "bearer":
                self.reply(401, b'{"error":"unauthorized"}')
            elif self.path.partition("?")[0] != "/state":
                self.reply(404, b'{"error":"not found"}')
            else:
                self.reply(200, get_body())

        def reply(self, status, body):
            self.send_response(status)
            if status == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        address_family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET

        def handle_error(self, request, client_address):
            log.debug("conexão HTTP interrompida")

    return Server(address, Handler)


# --- CLI -------------------------------------------------------------------


def check(client):
    try:
        circles = client.circles()
    except ApiError as e:
        print(f"FALHA: {e}")
        return 1
    print("OK")
    for circle in circles:
        print(f"- {circle['name']} ({circle['id']})")
    return 0


def run_daemon(service, config):
    # Os sinais vão para uma thread com sigwait: um handler comum roda na thread
    # principal e travaria ao chamar Event.set() no meio de um Event.wait().
    signals = {signal.SIGUSR1, signal.SIGTERM, signal.SIGINT}
    signal.pthread_sigmask(signal.SIG_BLOCK, signals)

    server = None
    if config.serve:
        try:
            server = make_server(config.serve, config.serve_token, lambda: service.public_json)
        except OSError as e:
            raise ConfigError(f"não foi possível abrir serve: {e.strerror}") from None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log.info("servindo /state em %s porta %d", *config.serve)

    def watch_signals():
        while signal.sigwait(signals) == signal.SIGUSR1:
            service.wake.set()
        service.request_stop()

    threading.Thread(target=watch_signals, daemon=True).start()
    try:
        service.run()
    finally:
        if server:
            server.shutdown()
            server.server_close()
    log.info("encerrado")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="life360d", description="Grava um snapshot do Life360 em JSON.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="testa o token e lista os círculos")
    group.add_argument("--once", action="store_true", help="faz um ciclo, grava e imprime o estado")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)

    try:
        config = Config.load()
        client = Client(config.token)
        if args.check:
            return check(client)
        service = Service(config, client, reload_config=Config.load)
        if args.once:
            ok = service.cycle()
            print(json.dumps(public_state(service.state), ensure_ascii=False, indent=2))
            return 0 if ok else 1
        return run_daemon(service, config)
    except ConfigError as e:
        print(f"FALHA: {e}", file=sys.stdout if args.check else sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
