"""Modell-Client der Agent-Schleife (Plan 12.2, 12.9, 12.14.4, 12.14.5; V3, V5).

- `ModelClient`-Protokoll: ein Aufruf liefert die **fertige** Antwort. Der Adapter streamt intern und puffert
  vollständig; vor `check_text` erreicht nichts den Host (SM-05). Die Ereignisse des Streams gehen nur als
  Aktivitätsmeldung (`on_event(kind)`) an den Loop, nie mit Text.
- `check_placement`: der Platzierungsprüfer (12.14.4) läuft vor **jedem** Senden, auch im `ScriptedModelClient`.
- `ScriptedModelClient`: Tests ohne API; prüft zusätzlich die Invarianten (Verlauf nur angehängt, System und Tools
  byte-identisch).
- `AnthropicAdapter`: Adapter zum SDK. Das SDK wird **nicht** importiert, sondern als Objekt übergeben
  (`make_sdk_client` importiert es erst bei Gebrauch); in Schritt 7 wird nichts gegen die echte API gerufen.

**Sicherheit:** SDK-Ausnahmen werden auf `ModelCallError` abgebildet, die nur Klasse, `status_code` und `request_id`
trägt — nie `str(exc)`, nie `__cause__` (SM-09).
"""

from __future__ import annotations

import copy
import json
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol

from scout_research.agent.budgets import Usage

Message = dict[str, Any]


class PlacementError(Exception):
    """Der Verlauf verletzt eine Platzierungsregel der API (12.14.1); ein Programmfehler, nie ein Modellfehler."""


ModelErrorKind = Literal["unavailable", "auth", "bad_request", "not_found", "unprocessable", "stalled", "deadline",
                         "unexpected", "interrupted"]  # eine Quelle für Client, Zuordnung und Trace-Schema (TA-13)


class ModelCallError(Exception):
    """Ein Modellaufruf ist gescheitert. Nur `kind`, Klasse, Status und `request_id` — nie der Text der Ausnahme.

    `usage` ist die bis zum Abbruch bekannte (teilweise bezahlte) Nutzung, `None` wenn nichts bekannt ist;
    `usage_estimated` ist `True`, wenn der Output als obere Schranke (`max_tokens`) geschätzt wurde (M2, 12.16)."""

    def __init__(
        self,
        kind: ModelErrorKind,
        error_class: str | None = None,
        status_code: int | None = None,
        request_id: str | None = None,
        usage: Usage | None = None,
        usage_estimated: bool = False,
    ) -> None:
        super().__init__(kind)
        self.kind = kind
        self.error_class = error_class
        self.status_code = status_code
        self.request_id = request_id
        self.usage = usage
        self.usage_estimated = usage_estimated


@dataclass(frozen=True)
class ModelRequest:
    system: str
    tools: list[dict[str, Any]]
    messages: list[Message]
    tool_choice: dict[str, str]
    max_tokens: int
    effort: str
    model: str


@dataclass
class ModelResponse:
    content: list[dict[str, Any]]
    stop_reason: str
    usage: Usage = field(default_factory=Usage)
    request_id: str | None = None
    model: str | None = None
    """Das Modell, das die API in der Antwort meldet (TA-20.6): kann vom konfigurierten abweichen. `None`, wenn die Antwort
    keines nennt. Der Scripted-Client setzt bei `None` das angefragte Modell."""


OnEvent = Callable[[str], None]


class ModelClient(Protocol):
    def create(self, request: ModelRequest, on_event: OnEvent) -> ModelResponse: ...


# --- Platzierungsprüfer (12.14.4) -----------------------------------------------------------------------------


USABLE_STOP_REASONS = frozenset({"end_turn", "tool_use"})


def has_content(content: list[dict[str, Any]]) -> bool:
    """Mindestens ein `tool_use` oder ein Text, der nicht nur aus Leerraum besteht (H2). Nur Thinking zählt nicht."""
    return any(b.get("type") == "tool_use" or (b.get("type") == "text" and str(b.get("text", "")).strip())
               for b in content)


def history_content(content: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Assistant-Inhalt für den festen Verlauf: Text-Blöcke aus reinem Leerraum entfernt, alles andere unverändert
    (Thinking, `tool_use`). Die API weist leere Text-Blöcke im Verlauf vermutlich ab (12.17; im Live-Lauf bestätigen)."""
    return [copy.deepcopy(b) for b in content if not (b.get("type") == "text" and not str(b.get("text", "")).strip())]


def is_usable(response: ModelResponse) -> bool:
    """Nur brauchbare Antworten kommen in den festen Verlauf (Z16): `end_turn`/`tool_use` **und** Inhalt (H2)."""
    return response.stop_reason in USABLE_STOP_REASONS and has_content(response.content)


def check_placement(messages: list[Message]) -> None:
    """Wirft `PlacementError`, wenn der Verlauf eine Regel verletzt:

    1. Der erste Eintrag ist `user`; der letzte ist `user` oder `system` (kein Prefill).
    2. Jede `system`-Nachricht folgt direkt auf einen `user`-Turn, dessen letzter Block ein `text`-Block ist, und ist
       letzter Eintrag oder wird direkt von einem `assistant`-Turn gefolgt (12.14.1).
    3. Jedes `tool_use` hat genau ein `tool_result` im unmittelbar folgenden `user`-Turn, und dort steht kein
       `tool_result` ohne `tool_use` des vorangehenden `assistant`-Turns.
    4. Keine zwei aufeinanderfolgenden Turns derselben Rolle.
    5. Jeder `assistant`-Turn hat Inhalt (`has_content`) und keinen Text-Block aus reinem Leerraum (H2, 12.17)."""
    if not messages:
        raise PlacementError("leerer Verlauf")
    if messages[0]["role"] != "user":
        raise PlacementError("erster Eintrag ist kein user-Turn")
    if messages[-1]["role"] == "assistant":
        raise PlacementError("letzter Eintrag ist ein assistant-Turn")
    last = len(messages) - 1
    for i, message in enumerate(messages):
        role = message["role"]
        if role not in {"user", "assistant", "system"}:
            raise PlacementError(f"unbekannte Rolle {role!r}")
        if not isinstance(message.get("content"), list) or not message["content"]:
            raise PlacementError(f"Eintrag {i}: Inhalt fehlt")
        if i and role == messages[i - 1]["role"]:
            raise PlacementError(f"Eintrag {i}: zwei {role}-Turns hintereinander")
        if role == "system":
            before = messages[i - 1] if i else None
            if before is None or before["role"] != "user":
                raise PlacementError(f"Eintrag {i}: system muss direkt auf einen user-Turn folgen")
            if before["content"][-1].get("type") != "text":
                raise PlacementError(f"Eintrag {i}: system direkt nach einem tool_result (letzter Block ist kein text)")
            if i != last and messages[i + 1]["role"] != "assistant":
                raise PlacementError(f"Eintrag {i}: system ist weder letzter Eintrag noch von assistant gefolgt")
        if role == "assistant":
            if not has_content(message["content"]):
                raise PlacementError(f"Eintrag {i}: assistant-Turn ohne Inhalt")
            if any(b.get("type") == "text" and not str(b.get("text", "")).strip() for b in message["content"]):
                raise PlacementError(f"Eintrag {i}: Text-Block aus Leerraum im assistant-Turn")
            uses = [b["id"] for b in message["content"] if b.get("type") == "tool_use"]
            if uses:
                nxt = messages[i + 1] if i < last else None
                if nxt is None or nxt["role"] != "user":
                    raise PlacementError(f"Eintrag {i}: tool_use ohne folgenden user-Turn")
                results = [b.get("tool_use_id") for b in nxt["content"] if b.get("type") == "tool_result"]
                if sorted(results) != sorted(uses):
                    raise PlacementError(f"Eintrag {i}: tool_use und tool_result passen nicht zusammen")
        if role == "user":
            results = [b for b in message["content"] if b.get("type") == "tool_result"]
            if results:
                before = messages[i - 1] if i else None
                ids = {b["id"] for b in before["content"] if b.get("type") == "tool_use"} if before and before["role"] == "assistant" else set()
                if any(r.get("tool_use_id") not in ids for r in results):
                    raise PlacementError(f"Eintrag {i}: tool_result ohne tool_use im vorangehenden assistant-Turn")
            kinds = [b.get("type") for b in message["content"]]
            if "tool_result" in kinds and "text" in kinds and kinds.index("text") < len(kinds) - 1 - kinds[::-1].index("tool_result"):
                raise PlacementError(f"Eintrag {i}: tool_result nach einem text-Block")


# --- Frist- und Stillstandswächter -----------------------------------------------------------------------------


class StreamWatch:
    """Stillstand (kein Ereignis seit `stall_seconds`) und Gesamtfrist je Aufruf (V3); geprüft zwischen Ereignissen."""

    def __init__(self, clock: Callable[[], float], stall_seconds: float, call_seconds: float) -> None:
        self._clock = clock
        self._stall = stall_seconds
        self._total = call_seconds
        self._start = self._last = clock()

    def tick(self) -> None:
        now = self._clock()
        if now - self._last > self._stall:
            raise ModelCallError("stalled")
        if now - self._start > self._total:
            raise ModelCallError("deadline")
        self._last = now


class ManualClock:
    """Uhr für Tests: bewegt sich nur durch `advance`."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# --- ScriptedModelClient --------------------------------------------------------------------------------------


@dataclass
class Streamed:
    """Eine Antwort, die als Stream ankommt: `events` sind `(Art, Text, Sekunden seit dem letzten Ereignis)`;
    danach folgt `then` (Antwort oder Ausnahme)."""

    events: list[tuple[str, str, float]]
    then: ModelResponse | BaseException


Step = ModelResponse | BaseException | Streamed | Callable[[ModelRequest], Any]


class ScriptedModelClient:
    """Liefert vorgegebene Schritte der Reihe nach. Hält jede Anfrage als Kopie in `requests`.

    Invarianten, die **jeder** Aufruf prüft (12.11): Platzierung (`check_placement`); `system` und `tools`
    byte-identisch zum ersten Aufruf; der Verlauf beginnt mit dem zuletzt **akzeptierten** Stand (nur anhängen;
    ein gescheiterter Aufruf verändert ihn nicht)."""

    def __init__(self, steps: list[Step], clock: ManualClock | None = None,
                 stall_seconds: float = 60.0, call_seconds: float = 300.0) -> None:
        self._steps = list(steps)
        self.clock = clock or ManualClock()
        self._stall = stall_seconds
        self._total = call_seconds
        self.requests: list[ModelRequest] = []
        self.responses: list[ModelResponse] = []
        self._base: list[Message] = []
        self._fingerprint: str | None = None

    def create(self, request: ModelRequest, on_event: OnEvent) -> ModelResponse:
        check_placement(request.messages)
        fingerprint = json.dumps([request.system, request.tools], sort_keys=True, ensure_ascii=False)
        if self._fingerprint is None:
            self._fingerprint = fingerprint
        elif fingerprint != self._fingerprint:
            raise AssertionError("system oder tools haben sich zwischen zwei Aufrufen geändert (Prompt-Caching)")
        if request.messages[: len(self._base)] != self._base:
            raise AssertionError("der Verlauf wurde nicht nur angehängt")
        self.requests.append(copy.deepcopy(request))

        if not self._steps:
            raise AssertionError("ScriptedModelClient: kein Schritt mehr im Skript")
        step = self._steps.pop(0)
        if callable(step) and not isinstance(step, (ModelResponse, BaseException, Streamed)):
            step = step(request)
        if isinstance(step, Streamed):
            watch = StreamWatch(self.clock, self._stall, self._total)
            for kind, _text, dt in step.events:
                self.clock.advance(dt)
                watch.tick()
                on_event(kind)
            step = step.then
        if isinstance(step, BaseException):
            raise step
        if step.model is None:  # ohne Angabe im Skript meldet der Client das angefragte Modell (TA-20.6)
            step = replace(step, model=request.model)
        self.responses.append(step)
        if is_usable(step):  # nur brauchbare Antworten kommen in den festen Verlauf (Z16, H2)
            self._base = copy.deepcopy(request.messages) + [{"role": "assistant", "content": history_content(step.content)}]
        return step


# --- SDK-Adapter ----------------------------------------------------------------------------------------------


def build_api_kwargs(request: ModelRequest) -> dict[str, Any]:
    """Argumente für `messages.stream`. **Ungeprüft** gegen die echte API (Schritt 9): Namen und Form folgen
    Plan 12.2 (`system` gecacht, `tools`, `tool_choice`, `output_config.effort`, adaptives Thinking)."""
    return {
        "model": request.model,
        "max_tokens": request.max_tokens,
        "system": [{"type": "text", "text": request.system, "cache_control": {"type": "ephemeral"}}],
        "tools": request.tools,
        "tool_choice": request.tool_choice,
        "messages": request.messages,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": request.effort},
    }


_UNAVAILABLE = {"APIConnectionError", "APITimeoutError", "RateLimitError", "InternalServerError"}
_AUTH = {"AuthenticationError", "PermissionDeniedError"}


# Rückfall über den HTTP-Status, nur wenn kein bekannter Klassenname passt (TA-13, N-3)
_STATUS_KINDS: dict[int, ModelErrorKind] = {
    400: "bad_request", 413: "bad_request", 401: "auth", 403: "auth", 404: "not_found", 422: "unprocessable",
    408: "unavailable", 409: "unavailable",
}  # 429 fehlt absichtlich: der bestehende Test LT-44 verlangt für eine unbekannte Klasse mit 429 `unexpected` (offen)


def map_sdk_exception(exc: BaseException) -> ModelCallError:
    """Ordnet eine SDK-Ausnahme zu: zuerst die Klassennamen der MRO, nur ohne bekannte Klasse der `status_code`
    (`_STATUS_KINDS`, >= 500 -> `unavailable`; sonst `unexpected`; TA-13, O-25). Ein Wiederholen gibt es hier nicht."""
    names = {c.__name__ for c in type(exc).__mro__}
    status = getattr(exc, "status_code", None)
    kind: ModelErrorKind
    if names & _AUTH:
        kind = "auth"
    elif names & _UNAVAILABLE:
        kind = "unavailable"
    elif "BadRequestError" in names:
        kind = "bad_request"
    elif "NotFoundError" in names:
        kind = "not_found"
    elif "UnprocessableEntityError" in names:
        kind = "unprocessable"
    elif isinstance(status, int) and not isinstance(status, bool) and status in _STATUS_KINDS:
        kind = _STATUS_KINDS[status]
    elif isinstance(status, int) and not isinstance(status, bool) and status >= 500:
        kind = "unavailable"
    else:
        kind = "unexpected"
    request_id = getattr(exc, "request_id", None)
    return ModelCallError(
        kind,
        error_class=type(exc).__name__,
        status_code=status if isinstance(status, int) else None,
        request_id=request_id if isinstance(request_id, str) else None,
    )


def _block_to_dict(block: Any) -> dict[str, Any]:
    if isinstance(block, dict):
        return copy.deepcopy(block)
    return block.model_dump(exclude_none=True)


def _usage_of(raw: Any) -> Usage:
    def count(name: str) -> int:
        value = raw.get(name) if isinstance(raw, dict) else getattr(raw, name, 0)
        return int(value or 0)

    return Usage(count("input_tokens"), count("output_tokens"),
                 count("cache_read_input_tokens"), count("cache_creation_input_tokens"))


_MODEL_NAME = re.compile(r"[A-Za-z0-9._:-]{1,100}")


def _model_name(message: Any) -> str | None:
    """Das von der API gemeldete Modell einer (Teil-)Nachricht; nur ein Name aus `[A-Za-z0-9._:-]`, 1 bis 100 Zeichen, zählt (N4); alles andere ist `None`."""
    model = _field(message, "model") if message is not None else None
    return model if isinstance(model, str) and _MODEL_NAME.fullmatch(model) else None


def _field(raw: Any, name: str) -> Any:
    return raw.get(name) if isinstance(raw, dict) else getattr(raw, name, None)


class _UsageTally:
    """Zählt die Nutzung während des Streams mit (M2): `message_start` liefert Input und Cache, `message_delta` den
    kumulativen Output. Fehlende Felder lassen die bisherigen Werte stehen."""

    def __init__(self) -> None:
        self._usage: Usage | None = None  # None = `message_start` nie gesehen: nichts bekannt, nichts verbucht
        self._output_seen = False
        self.model: str | None = None  # das in `message_start` gemeldete Modell (Rückfall, falls die Endnachricht keines trägt)

    def feed(self, event: Any) -> None:
        kind = getattr(event, "type", None)
        if kind == "message_start":
            raw = getattr(getattr(event, "message", None), "usage", None)
            self._usage = _usage_of(raw) if raw is not None else Usage()
            self.model = _model_name(getattr(event, "message", None))
            self._output_seen = False
        elif kind == "message_delta" and self._usage is not None:
            output = _field(getattr(event, "usage", None), "output_tokens")
            if output is not None:
                self._usage = replace(self._usage, output_tokens=int(output))
                self._output_seen = True

    def known(self, max_tokens: int) -> tuple[Usage | None, bool]:
        """Bekannte Nutzung und ob sie geschätzt ist. Ohne `message_delta` gilt `max_tokens` als obere Schranke."""
        if self._usage is None:
            return None, False
        if self._output_seen:
            return self._usage, False
        return replace(self._usage, output_tokens=max_tokens), True


class AnthropicAdapter:
    """Streamt intern, puffert vollständig, gibt nur die fertige Nachricht zurück. Das SDK-Objekt wird übergeben."""

    def __init__(self, sdk_client: Any, clock: Callable[[], float] = time.monotonic,
                 stall_seconds: float = 60.0, call_seconds: float = 300.0) -> None:
        self._sdk = sdk_client
        self._clock = clock
        self._stall = stall_seconds
        self._total = call_seconds

    def create(self, request: ModelRequest, on_event: OnEvent) -> ModelResponse:
        check_placement(request.messages)
        watch = StreamWatch(self._clock, self._stall, self._total)
        tally = _UsageTally()
        failure: ModelCallError | None = None
        final: Any = None
        try:
            with self._sdk.messages.stream(**build_api_kwargs(request)) as stream:
                for event in stream:
                    tally.feed(event)  # zuerst zählen, dann die Frist prüfen: kommt `message_start` erst nach 60 s, ist seine Nutzung bekannt (L-27)
                    watch.tick()
                    on_event(str(getattr(event, "type", "event")))
                final = stream.get_final_message()
                watch.tick()
        except ModelCallError as exc:
            failure = exc
        except KeyboardInterrupt:  # Strg+C mitten im Stream: der Aufruf ist teilweise bezahlt (M2)
            failure = ModelCallError("interrupted")
        except Exception as exc:  # noqa: BLE001 — jede SDK-Ausnahme wird auf Klasse/Status/request_id reduziert
            failure = map_sdk_exception(exc)
        if failure is not None:
            failure.usage, failure.usage_estimated = tally.known(request.max_tokens)
            raise failure  # außerhalb des except-Blocks: weder __cause__ noch __context__ (SM-09)

        request_id = getattr(final, "_request_id", None) or getattr(final, "request_id", None)
        return ModelResponse(
            content=[_block_to_dict(b) for b in final.content],
            stop_reason=str(final.stop_reason),
            usage=_usage_of(final.usage),
            request_id=request_id if isinstance(request_id, str) else None,
            model=_model_name(final) or tally.model,
        )


def _socket_options(socket: Any) -> list[tuple[int, int, int | bool]]:
    """Keepalive-Optionen wie im SDK (`_DefaultHttpxClient`), damit der eigene Transport sich gleich verhält."""
    options: list[tuple[int, int, int | bool]] = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, True)]
    interval = getattr(socket, "TCP_KEEPINTVL", None)
    if interval is not None:
        options.append((socket.IPPROTO_TCP, interval, 60))
    elif sys.platform == "darwin":
        options.append((socket.IPPROTO_TCP, getattr(socket, "TCP_KEEPALIVE", 0x10), 60))
    for name, value in (("TCP_KEEPCNT", 5), ("TCP_KEEPIDLE", 60)):
        number = getattr(socket, name, None)
        if number is not None:
            options.append((socket.IPPROTO_TCP, number, value))
    return options


API_BASE_URL = "https://api.anthropic.com"
"""Das feste Ziel des Clients (L-13): kein `ANTHROPIC_BASE_URL` aus der Umgebung."""


def make_sdk_client(api_key: str):
    """Baut den SDK-Client mit festem Ziel. `anthropic` ist optional und wird erst hier importiert. `max_retries=2` und der
    Stillstands-Timeout folgen 12.14.5.

    `base_url` ist fest (`API_BASE_URL`). Der HTTP-Client vertraut der Umgebung nicht (`trust_env=False`): weder Proxy-Variablen
    noch die Proxy-Einstellung von macOS, `.netrc` oder CA-Variablen wirken (L-13, L-14). `open_telemetry=False` schaltet die
    Telemetrie des SDKs aus (1.17.0 kennt den Parameter). Der Timeout steht am Client (je Anfrage) und am HTTP-Client.

    Das SDK hängt Proxy-Transporte aus `get_environment_proxies()` (urllib.getproxies, unter macOS auch die Systemeinstellungen) an,
    solange kein eigener `transport` übergeben ist, auch bei `trust_env=False` (H1). Darum bekommt der HTTP-Client einen eigenen
    Transport ohne Proxy (`trust_env=False`, Keepalive wie im SDK). `follow_redirects=False`: bei einem Hostwechsel ginge sonst der
    Key mit (N3)."""
    import socket

    import anthropic
    import httpx2

    timeout = anthropic.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
    return anthropic.Anthropic(
        api_key=api_key,
        base_url=API_BASE_URL,
        max_retries=2,
        timeout=timeout,
        open_telemetry=False,
        http_client=anthropic.DefaultHttpxClient(
            trust_env=False, timeout=timeout, follow_redirects=False,
            transport=httpx2.HTTPTransport(trust_env=False, socket_options=_socket_options(socket)),
        ),
    )
