"""
meteo_locale.py — §134 (fase 2): i dati della stazione meteo LOCALE arrivano all'Agente.

La stazione Ecowitt dell'operatore (Weather Underground IBORNO15) ha un firmware
(EasyWeather V1.7.6) che sulla rete di casa NON risponde al comando dei dati in diretta
(0x27, verificato il 06/12/2026), ma ha il «server di caricamento fai-da-te»: ogni
`intervallo` secondi invia un POST `application/x-www-form-urlencoded` con il protocollo
«Ecowitt» all'indirizzo, porta e percorso impostati nell'app. Questo modulo e' il
punto di arrivo: `POST /meteo/ecowitt` (server.py) passa qui il corpo grezzo.

Layer-1 puro, come `nina_telemetry`:
  * conserva l'ultima lettura, convertita nelle unita' dell'Agente (°C, hPa, m/s, mm),
    con l'ora di arrivo e la freschezza;
  * per le prime notti salva gli invii COSI' COME ARRIVANO (JSONL in logs/): i campi
    del protocollo Ecowitt li conosciamo dalla documentazione, quelli che invia
    QUESTO firmware no — si verificano sui dati veri invece di supporli;
  * NESSUN calcolo derivato: punto di rugiada/brina e margine col telescopio sono il
    passo 3. Nessun consumatore nel motore, nella guida o nella sicurezza: solo
    `/status` lo espone.

Il protocollo Ecowitt non invia la chiave di Weather Underground. Invia un PASSKEY
che identifica la stazione: se `passkey` e' impostato nel config, gli invii con un
PASSKEY diverso vengono respinti (non memorizzati); se e' vuoto si accetta tutto e
`/status` mostra il PASSKEY visto, da copiare nel config.

Il corpo si legge a mano (`urllib.parse`) e non con `request.form()`: FastAPI per i
form richiede `python-multipart`, che l'Agente non ha e non deve aggiungere per questo.

Thread-safe: il POST arriva dal thread uvicorn, `/status` lo legge da li' e i test
possono chiamare da piu' thread. Un `threading.Lock` protegge lo stato.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
#  Conversioni (funzioni pure)                                                #
# --------------------------------------------------------------------------- #

def _numero(testo: Any) -> Optional[float]:
    """Un numero finito, altrimenti None (campo vuoto, "--", "nan", testo)."""
    try:
        v = float(str(testo).strip())
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def f_a_c(f: float) -> float:
    """Gradi Fahrenheit -> Celsius."""
    return (f - 32.0) * 5.0 / 9.0


def inhg_a_hpa(inhg: float) -> float:
    """Pollici di mercurio -> hPa."""
    return inhg * 33.8638866667


def mph_a_ms(mph: float) -> float:
    """Miglia orarie -> metri al secondo."""
    return mph * 0.44704


def pollici_a_mm(pollici: float) -> float:
    return pollici * 25.4


# campo Ecowitt -> (nome nell'Agente, conversione, decimali)
_CONVERSIONI: dict[str, tuple[str, Callable[[float], float], int]] = {
    "tempf":          ("temp_c",             f_a_c,         2),
    "humidity":       ("umidita",            float,         0),
    "tempinf":        ("temp_interna_c",     f_a_c,         2),
    "humidityin":     ("umidita_interna",    float,         0),
    "baromrelin":     ("pressione_rel_hpa",  inhg_a_hpa,    1),
    "baromabsin":     ("pressione_abs_hpa",  inhg_a_hpa,    1),
    "winddir":        ("vento_dir_gradi",    float,         0),
    "windspeedmph":   ("vento_ms",           mph_a_ms,      2),
    "windgustmph":    ("raffica_ms",         mph_a_ms,      2),
    "rainratein":     ("pioggia_mm_h",       pollici_a_mm,  2),
    "dailyrainin":    ("pioggia_giorno_mm",  pollici_a_mm,  2),
    "solarradiation": ("radiazione_w_m2",    float,         1),
    "uv":             ("uv",                 float,         0),
}


def converti(campi: dict[str, str]) -> dict[str, float]:
    """Dai campi grezzi del protocollo Ecowitt ai valori nelle unita' dell'Agente.
    I campi assenti o non numerici vengono omessi, mai inventati."""
    valori: dict[str, float] = {}
    for chiave, (nome, conv, dec) in _CONVERSIONI.items():
        if chiave not in campi:
            continue
        v = _numero(campi[chiave])
        if v is None:
            continue
        r = round(conv(v), dec)
        valori[nome] = int(r) if dec == 0 else r
    return valori


def leggi_corpo(corpo: bytes | str) -> dict[str, str]:
    """Corpo `application/x-www-form-urlencoded` -> {campo: primo valore}."""
    if isinstance(corpo, bytes):
        corpo = corpo.decode("utf-8", errors="replace")
    grezzi = parse_qs(corpo, keep_blank_values=True)
    return {k: v[0] if v else "" for k, v in grezzi.items()}


# --------------------------------------------------------------------------- #
#  Store                                                                      #
# --------------------------------------------------------------------------- #

class MeteoLocaleStore:
    """Ultima lettura della stazione locale + freschezza + (opzionale) invii grezzi.

    Parametri (sezione `[meteo_locale]` del config):
      enabled            kill-switch. False: l'endpoint risponde accepted=false,
                         nulla viene memorizzato ne' scritto su file.
      staleness_seconds  oltre questo intervallo senza invii la lettura e' vecchia
                         (`fresh=False`, `connected=False`); i valori restano visibili.
      passkey            se non vuoto, solo gli invii con questo PASSKEY sono accettati.
      salva_grezzi       se True, ogni invio accettato viene aggiunto, cosi' com'e',
                         a `cartella_grezzi/meteo_ecowitt_<avvio>.jsonl`.
    """

    def __init__(
        self,
        enabled: bool = True,
        staleness_seconds: float = 180.0,
        passkey: str = "",
        salva_grezzi: bool = True,
        cartella_grezzi: str | Path = "logs",
        now_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.enabled = bool(enabled)
        self.staleness_seconds = float(staleness_seconds)
        self.passkey = str(passkey or "").strip()
        self.salva_grezzi = bool(salva_grezzi)
        self.cartella_grezzi = Path(cartella_grezzi)
        self._now = now_fn

        self._lock = threading.Lock()
        self._valori: dict[str, float] = {}
        self._campi_ricevuti: list[str] = []
        self._ultimo_arrivo: Optional[float] = None
        self._ultimo_arrivo_utc: Optional[str] = None
        self._stationtype: Optional[str] = None
        self._model: Optional[str] = None
        self._ora_stazione_utc: Optional[str] = None
        self._passkey_visto: Optional[str] = None
        self._mittente: Optional[str] = None
        self._accettati = 0
        self._respinti = 0
        self._ultimo_rifiuto: Optional[str] = None
        self._file_grezzi: Optional[Path] = None
        self._errore_file_loggato = False
        self._passkey_respinti_loggati: set[str] = set()

    # ------------------------------------------------------------------ #

    def ingest(self, corpo: bytes | str, mittente: Optional[str] = None) -> dict[str, Any]:
        """Un invio della stazione. Ritorna la risposta per l'endpoint; non solleva mai
        per dati strani (campi mancanti/non numerici vengono omessi)."""
        if not self.enabled:
            return {"accepted": False, "reason": "disabled"}
        campi = leggi_corpo(corpo)
        if not campi:
            with self._lock:
                self._respinti += 1
                self._ultimo_rifiuto = "vuoto"
            return {"accepted": False, "reason": "vuoto"}

        pk = (campi.get("PASSKEY") or "").strip()
        if self.passkey and pk.upper() != self.passkey.upper():
            with self._lock:
                self._respinti += 1
                self._ultimo_rifiuto = "passkey"
                nuovo = pk not in self._passkey_respinti_loggati
                self._passkey_respinti_loggati.add(pk)
            if nuovo:
                logger.warning("Meteo locale: invio respinto da %s, PASSKEY %r diverso da quello "
                               "del config", mittente or "?", pk)
            return {"accepted": False, "reason": "passkey"}

        valori = converti(campi)
        ora_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            primo = self._accettati == 0
            self._valori = valori
            self._campi_ricevuti = sorted(campi)
            self._ultimo_arrivo = self._now()
            self._ultimo_arrivo_utc = ora_utc
            self._stationtype = campi.get("stationtype") or None
            self._model = campi.get("model") or None
            self._ora_stazione_utc = campi.get("dateutc") or None
            self._passkey_visto = pk or None
            self._mittente = mittente
            self._accettati += 1
        if primo:
            logger.info("Meteo locale: prima lettura dalla stazione %s (%s, %d campi): %s",
                        mittente or "?", self._stationtype or "tipo ignoto", len(campi), valori)
        if self.salva_grezzi:
            self._salva(campi, mittente, ora_utc)
        return {"accepted": True}

    def _salva(self, campi: dict[str, str], mittente: Optional[str], ora_utc: str) -> None:
        """Aggiunge l'invio grezzo al file JSONL della sessione. Un errore di scrittura
        non deve mai fermare la ricezione: si logga una volta e si va avanti."""
        try:
            if self._file_grezzi is None:
                self.cartella_grezzi.mkdir(parents=True, exist_ok=True)
                nome = datetime.now().strftime("meteo_ecowitt_%Y%m%d_%H%M%S.jsonl")
                self._file_grezzi = self.cartella_grezzi / nome
            riga = json.dumps({"ricevuto_utc": ora_utc, "da": mittente, "campi": campi},
                              ensure_ascii=False)
            with open(self._file_grezzi, "a", encoding="utf-8") as fh:
                fh.write(riga + "\n")
        except Exception as ex:   # noqa: BLE001 — la ricezione non si ferma per un file
            if not self._errore_file_loggato:
                self._errore_file_loggato = True
                logger.warning("Meteo locale: non riesco a salvare gli invii grezzi (%s)", ex)

    # ------------------------------------------------------------------ #

    @property
    def is_fresh(self) -> bool:
        with self._lock:
            return self._fresco_locked()

    def _fresco_locked(self) -> bool:
        if self._ultimo_arrivo is None:
            return False
        return (self._now() - self._ultimo_arrivo) <= self.staleness_seconds

    def status_block(self) -> dict[str, Any]:
        """Blocco `meteo_locale` di /status. Valori conservati anche quando vecchi:
        `fresh` dice se fidarsene."""
        with self._lock:
            eta = (round(self._now() - self._ultimo_arrivo, 1)
                   if self._ultimo_arrivo is not None else None)
            fresco = self._fresco_locked()
            return {
                "enabled": self.enabled,
                "connected": fresco,
                "fresh": fresco,
                "age_s": eta,
                "staleness_s": self.staleness_seconds,
                "ricevuto_utc": self._ultimo_arrivo_utc,
                "ora_stazione_utc": self._ora_stazione_utc,
                "accettati": self._accettati,
                "respinti": self._respinti,
                "ultimo_rifiuto": self._ultimo_rifiuto,
                "filtro_passkey": bool(self.passkey),
                "passkey_visto": self._passkey_visto,
                "mittente": self._mittente,
                "stationtype": self._stationtype,
                "model": self._model,
                "valori": dict(self._valori),
                "campi_ricevuti": list(self._campi_ricevuti),
                "file_grezzi": str(self._file_grezzi) if self._file_grezzi else None,
            }
