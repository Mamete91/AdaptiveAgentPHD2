"""
server.py — Mini server FastAPI con WebSocket per la dashboard real-time

Espone:
  GET  /status          → stato attuale del controller in JSON
  GET  /history         → ultime N azioni del controller
  POST /config/dry_run  → attiva/disattiva modalità DRY_RUN
  POST /meteo/ecowitt   → §134 invii della stazione meteo locale (protocollo Ecowitt)
  WS   /ws              → stream eventi (GuideStep processati + azioni)
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from pydantic import BaseModel, Field

from phd2_agent.__about__ import about_payload

logger = logging.getLogger(__name__)

app = FastAPI(title="PHD2 Adaptive Agent Dashboard", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Stato globale condiviso (impostato da main.py)
_controller = None
_analyzer = None
_session_logger = None
# §41 — store telemetria NINA (opzionale). Registrato via set_nina_store() per
# NON toccare la firma di set_global_state (retrocompat totale). None => nessun
# canale NINA: /status riporta nina disabilitato/assente (graceful).
_nina_store = None
# §45 — tracker Layer-2 (Transparency Index). None => blocco transparency assente.
_transparency_tracker = None
# §57 S2 — hint di recupero dalla SNR guida. None => blocco recovery_hint assente.
_recovery_hint_tracker = None
_guide_health = None
_safety_state = None
# §134 — stazione meteo locale (Ecowitt). None => blocco meteo_locale "assente".
_meteo_store = None
# §58 — callback di spegnimento graceful (registrata da main.py: setta _stop_event).
# None => POST /shutdown risponde 503 (es. server usato in contesti senza main loop).
_shutdown_callback = None
_shutdown_requested = False

# Broadcast buffer per WebSocket
_ws_queue: asyncio.Queue = None
_connected_ws: list[WebSocket] = []


def set_global_state(controller, analyzer, session_logger):
    global _controller, _analyzer, _session_logger
    _controller = controller
    _analyzer = analyzer
    _session_logger = session_logger


def set_nina_store(store) -> None:
    """§41 — registra lo store telemetria NINA (duck-typed: NinaTelemetryStore).
    Setter dedicato per non modificare la firma di set_global_state."""
    global _nina_store
    _nina_store = store


def set_transparency_tracker(tracker) -> None:
    """§45 — registra il TransparencyTracker (Layer-2). Alimentato sul POST telemetria
    ed esposto in /status.nina.transparency."""
    global _transparency_tracker
    _transparency_tracker = tracker


def set_recovery_hint_tracker(tracker) -> None:
    """§57 S2 — registra il RecoveryHintTracker (fratello di N1, SOLO osservazione:
    nessuna autorità safety). Esposto in /status.recovery_hint; osserva le sonde
    (paletto 8) accanto all'ingest N1."""
    global _recovery_hint_tracker
    _recovery_hint_tracker = tracker


def set_guide_health(tracker) -> None:
    """§68 — registra il GuideHealthTracker (osservabilità del canale di guida:
    SOLO misura, nessuna decisione — il latch vive nel plugin). /status.guide_health."""
    global _guide_health
    _guide_health = tracker


def set_meteo_store(store) -> None:
    """§134 — registra lo store della stazione meteo locale (POST /meteo/ecowitt)."""
    global _meteo_store
    _meteo_store = store


def set_safety_state_store(store) -> None:
    """§73 — registra lo store dello stato del Safety Monitor (riflesso del plugin:
    la decisione resta sua). Alimentato da POST /nina/safety, letto da /status."""
    global _safety_state
    _safety_state = store


def set_shutdown_callback(callback) -> None:
    """§58 — registra il callback di spegnimento graceful (main.py: _stop_event.set).
    POST /shutdown lo invoca: il main loop esce e percorre lo shutdown già esistente
    (riconnessione a PHD2 se serve → controller.shutdown() → restore baseline)."""
    global _shutdown_callback
    _shutdown_callback = callback


# Forma di default del blocco `nina` in /status quando lo store non è registrato
# (es. --no-dashboard non lo registra, o nessuno l'ha mai impostato). Graceful.
_NINA_ABSENT_BLOCK = {
    "enabled": False,
    "connected": False,
    "schema_version": None,
    "last_age_s": None,
    "metrics": {},
}


async def get_ws_queue() -> asyncio.Queue:
    global _ws_queue
    if _ws_queue is None:
        _ws_queue = asyncio.Queue(maxsize=1000)
    return _ws_queue


async def broadcast(message: dict) -> None:
    """Invia un messaggio a tutti i client WebSocket connessi."""
    q = await get_ws_queue()
    try:
        q.put_nowait(message)
    except asyncio.QueueFull:
        pass
    disconnected = []
    for ws in list(_connected_ws):
        try:
            await ws.send_json(message)
        except Exception:
            disconnected.append(ws)
    for ws in disconnected:
        _connected_ws.remove(ws)


_uvicorn_loop = None

@app.on_event("startup")
async def startup_event():
    global _uvicorn_loop
    _uvicorn_loop = asyncio.get_running_loop()

def sync_broadcast(message: dict) -> None:
    """Versione thread-safe di broadcast (chiamabile da thread non-async)."""
    try:
        if _uvicorn_loop and _uvicorn_loop.is_running():
            asyncio.run_coroutine_threadsafe(broadcast(message), _uvicorn_loop)
    except Exception:
        pass


# ------------------------------------------------------------------ #
#  Mount static files                                                 #
# ------------------------------------------------------------------ #

import sys

def get_base_path() -> Path:
    """Returns the correct base path whether running via Python or PyInstaller exe."""
    if getattr(sys, 'frozen', False):
        # We are running as a PyInstaller executable
        return Path(sys.executable).parent
    # We are running from normal Python
    return Path(__file__).parent

_dashboard_path = get_base_path() / "dashboard"

if _dashboard_path.exists():
    app.mount("/static", StaticFiles(directory=str(_dashboard_path)), name="static")


@app.get("/", include_in_schema=False)
async def root():
    index = _dashboard_path / "index.html"
    if index.exists():
        return FileResponse(str(index))
    return JSONResponse({
        "message": "Dashboard UI non trovata",
        "error": f"Cartella attesa in: {_dashboard_path}"
    })


# ------------------------------------------------------------------ #
#  REST API                                                           #
# ------------------------------------------------------------------ #

@app.get("/about")
async def about() -> dict:
    """Identità del progetto: nome, autore, versione, copyright, contatto Telegram.
    Chiamato una volta sola al caricamento della dashboard (NON a ogni tick)."""
    return about_payload()


@app.get("/status")
async def get_status():
    """Stato completo del controller e ultima analisi."""
    ctrl_status = _controller.get_status() if _controller else {}
    snap = _analyzer.last_snapshot if _analyzer else None

    analyzer_status = {}
    if snap:
        analyzer_status = {
            "rms_ra": round(snap.rms_ra, 4),
            "rms_dec": round(snap.rms_dec, 4),
            "rms_total": round(snap.rms_total, 4),
            "peak_ra": round(snap.peak_ra, 4),
            "peak_dec": round(snap.peak_dec, 4),
            "snr_avg": round(snap.snr_avg, 2),
            "hfd_avg": round(snap.hfd_avg, 2),
            "spike_score": round(snap.spike_score, 4),
            "trend_ra": round(snap.trend_ra, 6),
            "trend_dec": round(snap.trend_dec, 6),
            "condition": snap.condition.name,
            "condition_description": snap.condition_description,
            "frame_count": snap.frame_count,
            "consecutive_high": snap.consecutive_high,
            "consecutive_low": snap.consecutive_low,
        }

    # §41 — blocco top-level `nina` (telemetria esterna, NON stato del controller).
    # Difensivo: qualunque errore dello store degrada a "assente", non rompe /status.
    try:
        nina_status = (_nina_store.status_block()
                       if _nina_store is not None else dict(_NINA_ABSENT_BLOCK))
    except Exception:
        logger.exception("Errore leggendo NinaTelemetryStore in /status")
        nina_status = dict(_NINA_ABSENT_BLOCK)

    # §45/§48 — sotto-blocco transparency (Layer-2, unico riconoscitore N1). Graceful:
    # assente -> available:false. `fresh` (§48) è la freschezza single-source dello store
    # §43. §55 (fix N6): accanto a `fresh` esponiamo anche `age_s` (età telemetria) e
    # `window_s` (finestra adattiva §43) — il plugin li logga a ogni tick, così "stantio"
    # diventa PROVATO nei log, non dedotto (lezione della notte 2026-07-10).
    try:
        transp = (_transparency_tracker.status_block() if _transparency_tracker is not None
                  else {"enabled": False, "available": False, "index": None, "state": None})
        try:
            transp["fresh"] = bool(_nina_store.is_fresh) if _nina_store is not None else False
        except Exception:
            transp["fresh"] = False
        transp["age_s"] = nina_status.get("last_age_s")
        transp["window_s"] = nina_status.get("effective_staleness_s")
        nina_status["transparency"] = transp
    except Exception:
        logger.exception("Errore leggendo TransparencyTracker in /status")
        nina_status["transparency"] = {"enabled": False, "available": False,
                                       "index": None, "state": None, "fresh": False,
                                       "age_s": None, "window_s": None}

    # §57 S2 — blocco recovery_hint (solo osservazione; graceful se assente/spento).
    try:
        recovery_hint = (_recovery_hint_tracker.status_block()
                         if _recovery_hint_tracker is not None
                         else {"enabled": False, "active": False})
    except Exception:
        logger.exception("Errore leggendo RecoveryHintTracker in /status")
        recovery_hint = {"enabled": False, "active": False}

    # §68 — osservabilità del canale di guida (misura pura; il plugin decide).
    try:
        guide_health = (_guide_health.status_block() if _guide_health is not None
                        else {"enabled": False})
    except Exception:
        logger.exception("Errore leggendo GuideHealthTracker in /status")
        guide_health = {"enabled": False}

    # §73 — riflesso dello stato del Safety Monitor (pubblicato dal plugin).
    try:
        safety = (_safety_state.status_block() if _safety_state is not None
                  else {"state": "UNKNOWN", "fresh": False})
    except Exception:
        logger.exception("Errore leggendo SafetyStateStore in /status")
        safety = {"state": "UNKNOWN", "fresh": False}

    # §134 — stazione meteo locale (solo ricezione; nessuna decisione la legge).
    try:
        meteo = (_meteo_store.status_block() if _meteo_store is not None
                 else {"enabled": False, "connected": False, "fresh": False})
    except Exception:
        logger.exception("Errore leggendo MeteoLocaleStore in /status")
        meteo = {"enabled": False, "connected": False, "fresh": False}

    return JSONResponse({
        "timestamp": time.time(),
        "controller": ctrl_status,
        "analyzer": analyzer_status,
        "nina": nina_status,
        "recovery_hint": _con_giudice_pronto(recovery_hint, guide_health),
        "guide_health": guide_health,
        "safety": safety,
        "meteo_locale": meteo,
    })


@app.get("/history")
async def get_history(limit: int = 100):
    """Ultime N azioni del controller."""
    if _controller is None:
        return JSONResponse({"actions": []})
    history = [a.to_dict() for a in _controller.action_history[-limit:]]
    return JSONResponse({"actions": history})


def _con_giudice_pronto(recovery_hint: dict, guide_health: dict) -> dict:
    """§126-bis — l'Agente dichiara ESPLICITAMENTE se puo' fare da giudice del cielo.

    Il plugin non deve dedurlo dalla presenza dei campi: `sky_ok` c'e' anche con il
    sensore spento. Pronto = sensore del cielo acceso con il degrado attivo e canale
    di guida osservato. Senza, il plugin non giudica le nubi e lo avvisa (1.15, §128).
    """
    try:
        rh = dict(recovery_hint or {})
        tracker = _recovery_hint_tracker
        rh["giudice_pronto"] = bool(
            tracker is not None and rh.get("enabled")
            and getattr(tracker.cfg, "degrade_enabled", False)
            and (guide_health or {}).get("enabled"))
        return rh
    except Exception:
        return dict(recovery_hint or {}, giudice_pronto=False)


class DryRunPayload(BaseModel):
    enabled: bool

class DiagModePayload(BaseModel):
    mode: str   # "off" | "jitter" | "guardian"

@app.post("/config/dry_run")
async def set_dry_run(payload: DryRunPayload):
    """Cambia modalità DRY_RUN a runtime."""
    if _controller:
        _controller.set_dry_run(payload.enabled)
    return JSONResponse({"dry_run": payload.enabled})

@app.post("/config/diagnostic_mode")
async def set_diagnostic_mode(payload: DiagModePayload):
    """§31 — Switcher Seeing Diagnostic Engine: "off" (kill switch, sempre permesso),
    "jitter"/"guardian" (gated da allow_dashboard_mode_switch + conferma lato UI)."""
    if _controller:
        return JSONResponse(_controller.set_diagnostic_mode(payload.mode))
    return JSONResponse({"mode": payload.mode})


# ------------------------------------------------------------------ #
#  §41 — Ingresso telemetria NINA (POST /nina/telemetry)             #
# ------------------------------------------------------------------ #
#
# Contratto JSON versionato (schema_version=1), inoltrato dal plugin a ogni
# sotto-posa salvata (IImageSaveMediator.ImageSaved — lato plugin RIMANDATO al
# ripristino del PC, vedi NOTE §41). Difensivo: tutti i campi opzionali tranne
# schema_version; validazione di range (>=0) -> 422 senza toccare lo store;
# nessuna eccezione raggiunge mai il loop di guida (endpoint isolato sul thread
# uvicorn, non chiama controller/motore/leve). Step 0: nessun consumatore agisce.

class NinaImageMetrics(BaseModel):
    """Metriche per-posa dalla star detection NINA (camera di ripresa).
    Tutte opzionali; i campi mancanti restano None (tolleranza di contratto)."""
    hfr: Optional[float] = Field(default=None, ge=0)            # HFR medio (px)
    fwhm: Optional[float] = Field(default=None, ge=0)           # FWHM medio (arcsec) — cross-setup comparabile
    hfr_std: Optional[float] = Field(default=None, ge=0)
    star_count: Optional[int] = Field(default=None, ge=0)       # stelle rilevate
    eccentricity: Optional[float] = Field(default=None, ge=0)   # medio (se disponibile)
    mean_adu: Optional[float] = Field(default=None, ge=0)       # proxy SNR/fondo
    median_adu: Optional[float] = Field(default=None, ge=0)
    stdev_adu: Optional[float] = Field(default=None, ge=0)
    exposure_s: Optional[float] = Field(default=None, ge=0)
    filter: Optional[str] = None
    # §67 — geometria nota a NINA (Telescope.Airmass). SOLO telemetria in questa fase:
    # nessuna decisione la consuma. Serve a misurare, su notti reali, quanta parte del
    # calo del conteggio stelle è estinzione legittima invece che meteo.
    airmass: Optional[float] = Field(default=None, ge=0)
    # §133 — stato del FUOCO alla posa (§102). Il plugin li invia dal 1.13.0.0, ma il
    # §102 li aveva aggiunti solo a tracker e logger, non qui: pydantic scarta in
    # silenzio i campi non dichiarati, quindi da agosto le due colonne del CSV sono
    # rimaste vuote. Solo telemetria: nessuna decisione li legge.
    focuser_position: Optional[float] = Field(default=None, ge=0)
    # Nessun limite inferiore: sotto zero e' normale d'inverno (a Borno, -6 °C).
    focuser_temperature: Optional[float] = None


class NinaContext(BaseModel):
    """Contesto operativo per il futuro N2 context-gating (può mancare in §41)."""
    activity: Optional[str] = None   # EXPOSING | AUTOFOCUS | MERIDIAN_FLIP | ...
    target: Optional[str] = None


class NinaTelemetryPayload(BaseModel):
    """Payload del contratto NINA→Agente. `schema_version` obbligatorio; il resto
    opzionale e tollerante (campi mancanti ignorati, mai un 500)."""
    schema_version: int = Field(ge=1)
    source: Optional[str] = None
    ts_unix: Optional[float] = Field(default=None, ge=0)
    image: Optional[NinaImageMetrics] = None
    context: Optional[NinaContext] = None


class SafetyStatePayload(BaseModel):
    """§73 — stato del Safety Monitor pubblicato dal plugin a ogni tick N6.

    Contratto tollerante come §41: campi ignoti si ignorano, stato non
    riconosciuto => accepted=false (mai indovinare uno stato di sicurezza).
    """
    state: str
    cause: Optional[str] = None
    detail: Optional[str] = None
    connected: bool = True
    internal_safe: Optional[bool] = None
    # §73-ter — cadenza del battito dichiarata dal plugin: l'Agente ne deriva la
    # finestra di freschezza invece di indovinarla (vedi SafetyStateStore).
    poll_interval_s: Optional[float] = Field(default=None, ge=0)
    # §126/§128 — chi giudica il cielo nel plugin: "GUIDE", oppure "NONE" se questo
    # Agente non puo' farlo (giudice_pronto falso). "CAMERA" solo da un plugin fino al 1.14.
    judge: Optional[str] = None


@app.post("/nina/safety")
async def ingest_safety_state(payload: SafetyStatePayload):
    """Riceve lo stato del Safety Monitor dal plugin (SOLO presentazione).

    Nessun consumatore nel motore: questo dato non entra in alcuna decisione
    dell'agente — e' il riflesso di una decisione gia' presa dal plugin.
    """
    store = _safety_state
    if store is None:
        return JSONResponse({"accepted": False, "reason": "no store"})
    ok = store.update(payload.state, payload.cause, payload.detail,
                      payload.connected, payload.internal_safe,
                      payload.poll_interval_s, payload.judge)
    return JSONResponse({"accepted": ok})


@app.post("/nina/telemetry")
async def ingest_nina_telemetry(payload: NinaTelemetryPayload):
    """Riceve le metriche per-posa di NINA e le conserva nello store opzionale.

    - store assente o disabilitato -> 200 {"accepted": false, "reason": ...},
      nessuna memorizzazione (kill-switch [nina_telemetry] enabled=false).
    - payload valido -> 200 {"accepted": true, "schema_version": N}, store aggiornato.
    - payload malformato/fuori-range -> 422 gestito da FastAPI prima di qui (lo
      store NON viene toccato). L'endpoint non chiama mai controller/motore/leve.
    """
    store = _nina_store
    if store is None or not getattr(store, "enabled", False):
        return JSONResponse({"accepted": False, "reason": "disabled"})
    try:
        dumped = payload.model_dump()
        store.update(dumped, payload.schema_version)
        # §45 — alimenta il tracker Layer-2 (derivato da Layer-1, non sporca lo store).
        if _transparency_tracker is not None:
            _transparency_tracker.ingest(dumped)
    except Exception:
        # Difesa in profondità: un bug nello store non deve mai propagarsi.
        logger.exception("Errore aggiornando NinaTelemetryStore (telemetria scartata)")
        return JSONResponse({"accepted": False, "reason": "store_error"})
    return JSONResponse({"accepted": True, "schema_version": payload.schema_version})


@app.post("/meteo/ecowitt")
@app.post("/meteo/ecowitt/")
async def ingest_meteo_ecowitt(request: Request):
    """§134 — un invio del «server di caricamento fai-da-te» della stazione Ecowitt
    (protocollo Ecowitt: POST application/x-www-form-urlencoded, ogni 60 s).

    Il corpo si legge grezzo e lo interpreta MeteoLocaleStore (niente python-multipart).
    Risponde sempre 200: la stazione non guarda la risposta, e un errore nostro non
    deve farle ritentare a raffica. Non chiama mai controller/motore/leve.
    """
    store = _meteo_store
    if store is None:
        return JSONResponse({"accepted": False, "reason": "no store"})
    try:
        corpo = await request.body()
        mittente = request.client.host if request.client else None
        return JSONResponse(store.ingest(corpo, mittente))
    except Exception:
        logger.exception("Errore ricevendo i dati della stazione meteo (invio scartato)")
        return JSONResponse({"accepted": False, "reason": "store_error"})


# §59 — watchdog di auto-terminazione: dopo aver accettato /shutdown, l'agente
# GARANTISCE di terminare. Se lo shutdown graceful non completa entro questa grazia
# (main loop piantato: l'evento non verrebbe mai consumato), il processo esce
# forzatamente — il §56 (orphan recovery) ripulisce al riavvio. Rende il 200 OK un
# contratto vero: il plugin può delegare e lasciar chiudere NINA all'istante.
SHUTDOWN_SELFKILL_GRACE_S = 25.0


def _force_exit() -> None:   # pragma: no cover (termina il processo)
    logger.error("Shutdown graceful NON completato entro %.0fs — uscita FORZATA "
                 "(il restore baseline avverrà via orphan recovery §56 al prossimo avvio)",
                 SHUTDOWN_SELFKILL_GRACE_S)
    for h in logging.getLogger().handlers:
        try:
            h.flush()
        except Exception:
            pass
    import os
    os._exit(1)


@app.post("/shutdown")
async def shutdown_agent():
    """§58 — spegnimento GRACEFUL richiesto dal plugin NINA (o da un client locale).

    Percorre la STESSA strada dei signal handler: il callback registrato da main.py
    setta _stop_event → il main loop esce → shutdown già esistente (riconnessione a
    PHD2 se serve → controller.shutdown() → restore baseline → uscita). Su Windows i
    segnali POSIX verso un python wrappato da .bat sono inaffidabili: HTTP è il canale
    che il plugin già usa, robusto e testabile.

    Risponde PRIMA di innescare lo spegnimento (il callback parte con ~0.3 s di
    ritardo su un thread separato, così la risposta viene consegnata). Idempotente:
    chiamate successive rispondono 200 senza effetti aggiuntivi.

    §59 — CONTRATTO del 200: l'agente TERMINERÀ comunque. Insieme al callback viene
    armato un watchdog daemon (SHUTDOWN_SELFKILL_GRACE_S) che forza l'uscita se il
    graceful non completa (es. main loop piantato). Essendo daemon, muore con il
    processo nel percorso felice senza mai scattare.
    """
    global _shutdown_requested
    if _shutdown_callback is None:
        return JSONResponse({"shutting_down": False, "reason": "unsupported"},
                            status_code=503)
    if _shutdown_requested:
        return JSONResponse({"shutting_down": True, "already_requested": True})
    _shutdown_requested = True
    logger.info("POST /shutdown ricevuto — avvio spegnimento graceful (restore baseline); "
                "watchdog di auto-terminazione: %.0fs", SHUTDOWN_SELFKILL_GRACE_S)

    import threading
    threading.Timer(0.3, _safe_shutdown_callback).start()
    watchdog = threading.Timer(SHUTDOWN_SELFKILL_GRACE_S, _force_exit)
    watchdog.daemon = True   # nel percorso felice muore col processo, mai scattato
    watchdog.start()
    return JSONResponse({"shutting_down": True,
                         "selfkill_grace_s": SHUTDOWN_SELFKILL_GRACE_S})


def _safe_shutdown_callback() -> None:
    try:
        _shutdown_callback()
    except Exception:
        logger.exception("Errore nel callback di shutdown (ignorato)")


# ------------------------------------------------------------------ #
#  WebSocket                                                          #
# ------------------------------------------------------------------ #

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    _connected_ws.append(websocket)
    logger.info("Client WebSocket connesso (%d totali)", len(_connected_ws))
    try:
        # Invia stato iniziale
        if _controller:
            await websocket.send_json({"type": "status", **await get_status_dict()})
        # Mantieni la connessione
        while True:
            await asyncio.sleep(0.5)
            # Ping per rilevare disconnessioni
            try:
                await websocket.send_json({"type": "ping", "ts": time.time()})
            except Exception:
                break
    except WebSocketDisconnect:
        pass
    finally:
        if websocket in _connected_ws:
            _connected_ws.remove(websocket)
        logger.info("Client WebSocket disconnesso (%d rimasti)", len(_connected_ws))


async def get_status_dict() -> dict:
    resp = await get_status()
    return json.loads(resp.body)


# ------------------------------------------------------------------ #
#  Avvio                                                              #
# ------------------------------------------------------------------ #

def start_server(host: str = "0.0.0.0", port: int = 8080):
    """Avvia il server uvicorn (bloccante — eseguire in un thread separato)."""
    # §58 — log_config=None: uvicorn NON installa i suoi StreamHandler su stderr
    # (inutilizzabile nella build windowed) e i suoi record propagano ai handler di
    # root (file logs/agent.log §56 + console quando disponibile).
    uvicorn.run(app, host=host, port=port, log_level="warning", log_config=None)
