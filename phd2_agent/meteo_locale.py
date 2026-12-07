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
  * §135 — calcola punto di rugiada e di brina, il MARGINE (aria meno soglia di
    condensa) col suo livello e la sua tendenza, la tendenza della pressione su 3 ore
    e la curva della pressione per la dashboard. Tutto dai soli dati della stazione:
    la temperatura del focheggiatore NON entra (decisione dell'operatore, 07/12/2026).
    Nessun consumatore nel motore, nella guida o nella sicurezza: `/status` lo espone
    e il CSV di sessione lo registra. Solo informazione.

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
from collections import deque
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
    "maxdailygust":   ("raffica_max_giorno_ms", mph_a_ms,   2),   # §135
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


def batteria_esterna_bassa(campi: dict[str, str]) -> Optional[bool]:
    """§135 — `wh65batt` del gruppo sensori esterno: 0 = carica, 1 = scarica.
    None se il campo manca (altre stazioni) o non e' 0/1: non si indovina."""
    v = _numero(campi.get("wh65batt"))
    if v not in (0.0, 1.0):
        return None
    return v == 1.0


# --------------------------------------------------------------------------- #
#  §135 — Condensa: punto di rugiada, punto di brina, margine (funzioni pure) #
# --------------------------------------------------------------------------- #
#
# Formula di Magnus con i coefficienti di Sonntag (1990), quelli raccomandati dal
# WMO: sull'acqua a = 17,62 e b = 243,12 °C, sul ghiaccio a = 22,46 e b = 272,62 °C.
# L'umidita' delle stazioni e' riferita all'ACQUA anche sotto zero (convenzione WMO):
# la pressione di vapore si ricava sull'acqua, il punto di brina la confronta col
# ghiaccio.
#
# La soglia di condensa e' il punto di BRINA quando il punto di rugiada e' sotto
# zero (l'acqua si deposita come ghiaccio), altrimenti il punto di RUGIADA.
# Il margine e' l'aria meno quella soglia: di quanti gradi l'aria deve ancora
# scendere prima che si depositi qualcosa. Le superfici esposte al cielo (tubo,
# ottiche) si raffreddano sotto l'aria: il margine vero su di loro e' minore, ed e'
# per questo che le soglie del verde e del giallo non sono zero.

_A_ACQUA, _B_ACQUA = 17.62, 243.12
_A_GHIACCIO, _B_GHIACCIO = 22.46, 272.62
_E0_HPA = 6.112


def _umidita_valida(umidita: Optional[float]) -> bool:
    return umidita is not None and 0.0 < umidita <= 100.0


def pressione_vapore_hpa(temp_c: float, umidita: float) -> float:
    """Pressione parziale del vapore (hPa), dall'umidita' relativa all'acqua."""
    return _E0_HPA * math.exp(_A_ACQUA * temp_c / (_B_ACQUA + temp_c)) * umidita / 100.0


def punto_di_rugiada(temp_c: Optional[float], umidita: Optional[float]) -> Optional[float]:
    """Temperatura alla quale il vapore condensa in acqua (°C). None senza dati validi."""
    if temp_c is None or not _umidita_valida(umidita):
        return None
    g = math.log(umidita / 100.0) + _A_ACQUA * temp_c / (_B_ACQUA + temp_c)
    return _B_ACQUA * g / (_A_ACQUA - g)


def punto_di_brina(temp_c: Optional[float], umidita: Optional[float]) -> Optional[float]:
    """Temperatura alla quale il vapore si deposita come ghiaccio (°C)."""
    if temp_c is None or not _umidita_valida(umidita):
        return None
    x = math.log(pressione_vapore_hpa(temp_c, umidita) / _E0_HPA)
    return _B_GHIACCIO * x / (_A_GHIACCIO - x)


def soglia_condensa(temp_c: Optional[float],
                    umidita: Optional[float]) -> Optional[tuple[float, str]]:
    """(soglia °C, "brina" | "rugiada"): brina se il punto di rugiada e' sotto zero."""
    td = punto_di_rugiada(temp_c, umidita)
    if td is None:
        return None
    if td < 0.0:
        return punto_di_brina(temp_c, umidita), "brina"
    return td, "rugiada"


def livello_condensa(margine: float, soglia_verde: float, soglia_gialla: float) -> str:
    """"verde" da soglia_verde in su, "giallo" da soglia_gialla, sotto "rosso"."""
    if margine >= soglia_verde:
        return "verde"
    if margine >= soglia_gialla:
        return "giallo"
    return "rosso"


# Tendenza del margine: retta dei minimi quadrati sull'ultima mezz'ora, non la
# differenza fra due invii. L'umidita' arriva in punti interi (74 %, 75 %) e ogni
# scatto sposta il margine di circa 0,2 °C: fra due soli invii la freccia
# cambierebbe verso a ogni minuto (visto sui dati della notte 06-07/12/2026).
TENDENZA_MARGINE_S = 1800.0
TENDENZA_MARGINE_MIN_PUNTI = 5
TENDENZA_MARGINE_MIN_SPAN_S = 900.0
# Sotto questa pendenza la dashboard scrive "stabile": scelta di presentazione,
# pari a circa uno scatto di umidita' in mezz'ora.
MARGINE_STABILE_C_H = 0.2


def pendenza_per_ora(punti: list[tuple[float, float]]) -> Optional[float]:
    """Pendenza (unita'/ora) della retta dei minimi quadrati su (secondi, valore).
    None con meno di 2 punti o tempi tutti uguali."""
    if len(punti) < 2:
        return None
    n = len(punti)
    mx = sum(t for t, _ in punti) / n
    my = sum(v for _, v in punti) / n
    den = sum((t - mx) ** 2 for t, _ in punti)
    if den <= 0.0:
        return None
    num = sum((t - mx) * (v - my) for t, v in punti)
    return num / den * 3600.0


def verso_margine(pendenza_c_h: Optional[float]) -> Optional[str]:
    if pendenza_c_h is None:
        return None
    if abs(pendenza_c_h) < MARGINE_STABILE_C_H:
        return "stabile"
    return "cala" if pendenza_c_h < 0 else "sale"


# --------------------------------------------------------------------------- #
#  §135 — Pressione: tendenza su 3 ore (scala del Met Office)                 #
# --------------------------------------------------------------------------- #
#
# La tendenza barometrica dei bollettini e' la variazione in 3 ore. Il Met Office la
# descrive cosi': stabile sotto 0,1 hPa; lenta da 0,1 a 1,5; senza aggettivo da 1,6 a
# 3,5; rapida da 3,6 a 6,0; molto rapida oltre 6,0. Si confronta la media dei primi
# 10 minuti della finestra con quella degli ultimi 10: i singoli invii saltano di
# 0,1-0,2 hPa (risoluzione della stazione) e un confronto punto a punto sarebbe rumore.
#
# L'Agente vive con NINA: le 3 ore ci sono solo dopo 3 ore di ricezione. Da 1 ora in
# su si mostra la variazione sul tempo disponibile, dichiarato; la parola della scala
# solo a finestra completa, perche' la scala e' definita sulle 3 ore.

TENDENZA_PRESSIONE_S = 10800.0
TENDENZA_PRESSIONE_MIN_S = 3600.0
TENDENZA_PRESSIONE_TOLLERANZA_S = 60.0   # un invio di ritardo non toglie le "3 ore"
MEDIA_PRESSIONE_S = 600.0
SERIE_PASSO_S = 600.0
# limite superiore (hPa in 3 ore, al decimo) -> velocita'; oltre 6,0 "molto rapido"
_SCALA_MET_OFFICE = ((1.5, "lento"), (3.5, "normale"), (6.0, "rapido"))


def tendenza_pressione(punti: list[tuple[float, float]], adesso: float) -> Optional[dict]:
    """Variazione della pressione sulla finestra disponibile (max 3 ore, min 1 ora).

    `punti` = (secondi, hPa) in ordine di tempo. Ritorna None se la storia e' piu'
    corta di un'ora o se mancano dati a un estremo."""
    if not punti:
        return None
    inizio = max(punti[0][0], adesso - TENDENZA_PRESSIONE_S)
    finestra = adesso - inizio
    if finestra < TENDENZA_PRESSIONE_MIN_S:
        return None
    primi = [p for t, p in punti if inizio <= t <= inizio + MEDIA_PRESSIONE_S]
    ultimi = [p for t, p in punti if adesso - MEDIA_PRESSIONE_S <= t <= adesso]
    if not primi or not ultimi:
        return None
    delta = round(sum(ultimi) / len(ultimi) - sum(primi) / len(primi), 1)
    completa = finestra >= TENDENZA_PRESSIONE_S - TENDENZA_PRESSIONE_TOLLERANZA_S
    verso = "stabile" if delta == 0.0 else ("aumento" if delta > 0 else "calo")
    velocita = None
    if completa and verso != "stabile":
        velocita = "molto rapido"
        for limite, nome in _SCALA_MET_OFFICE:
            if abs(delta) <= limite:
                velocita = nome
                break
    return {
        "delta_hpa": delta,
        "finestra_s": int(round(finestra)),
        "completa": completa,
        "verso": verso,
        "velocita": velocita,
        "descrizione": _descrivi_pressione(verso, velocita) if completa else None,
    }


def _descrivi_pressione(verso: str, velocita: Optional[str]) -> str:
    if verso == "stabile":
        return "stabile"
    return {
        "lento": f"in lento {verso}",
        "normale": f"in {verso}",
        "rapido": f"in rapido {verso}",
        "molto rapido": f"in {verso} molto rapido",
    }[velocita or "normale"]


def serie_pressione(punti: list[tuple[float, float]], adesso: float) -> list[dict]:
    """Ultime 3 ore a passi di 10 minuti (media di ogni passo), dalla piu' vecchia.
    I passi senza invii mancano: la curva non inventa i buchi."""
    passi = int(TENDENZA_PRESSIONE_S // SERIE_PASSO_S)
    serie = []
    for i in range(passi - 1, -1, -1):
        fine = adesso - i * SERIE_PASSO_S
        dentro = [p for t, p in punti if fine - SERIE_PASSO_S < t <= fine]
        if dentro:
            serie.append({"min_fa": int(i * SERIE_PASSO_S // 60),
                          "hpa": round(sum(dentro) / len(dentro), 2)})
    return serie


_CARDINALI = ("N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
              "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO")


def cardinale(gradi: Optional[float]) -> Optional[str]:
    """Direzione da cui soffia il vento, sulla rosa a 16 punte (O = ovest)."""
    if gradi is None:
        return None
    return _CARDINALI[int(math.floor((gradi % 360.0) / 22.5 + 0.5)) % 16]


# La storia copre le 3 ore della pressione piu' un margine per la media dei primi
# 10 minuti; la mezz'ora del margine ci sta dentro.
_STORIA_S = TENDENZA_PRESSIONE_S + 2 * MEDIA_PRESSIONE_S


def _calcola_condensa(valori: dict[str, float]) -> Optional[dict[str, Any]]:
    """Rugiada, brina, soglia e margine di UNA lettura (senza livello: dipende
    dalla freschezza, che si conosce solo quando si legge)."""
    t = valori.get("temp_c")
    rh = valori.get("umidita")
    soglia = soglia_condensa(t, rh)
    if soglia is None or t is None:
        return None
    s, tipo = soglia
    return {
        "tipo": tipo,
        "rugiada_c": round(punto_di_rugiada(t, rh), 2),
        "brina_c": round(punto_di_brina(t, rh), 2),
        "soglia_c": round(s, 2),
        "margine_c": round(t - s, 2),
    }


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
      soglia_verde_c     §135 — margine (°C) dal quale la condensa e' "verde".
      soglia_gialla_c    §135 — margine dal quale e' "giallo"; sotto, "rosso".

    §135 — la storia degli ultimi invii (margine e pressione, ~3 ore) vive solo in
    memoria: l'Agente si accende con NINA e ricomincia ogni sera.
    """

    def __init__(
        self,
        enabled: bool = True,
        staleness_seconds: float = 180.0,
        passkey: str = "",
        salva_grezzi: bool = True,
        cartella_grezzi: str | Path = "logs",
        now_fn: Callable[[], float] = time.monotonic,
        soglia_verde_c: float = 3.0,
        soglia_gialla_c: float = 2.0,
    ) -> None:
        self.enabled = bool(enabled)
        self.staleness_seconds = float(staleness_seconds)
        self.passkey = str(passkey or "").strip()
        self.salva_grezzi = bool(salva_grezzi)
        self.cartella_grezzi = Path(cartella_grezzi)
        self._now = now_fn
        self.soglia_verde_c = float(soglia_verde_c)
        self.soglia_gialla_c = float(soglia_gialla_c)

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
        # §135 — (istante, margine °C | None, pressione relativa hPa | None)
        self._storia: deque[tuple[float, Optional[float], Optional[float]]] = deque()
        self._condensa: Optional[dict[str, Any]] = None
        self._batteria_bassa: Optional[bool] = None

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
        condensa = _calcola_condensa(valori)
        batteria = batteria_esterna_bassa(campi)
        ora_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            primo = self._accettati == 0
            adesso = self._now()
            self._valori = valori
            self._condensa = condensa
            self._batteria_bassa = batteria
            self._storia.append((adesso,
                                 condensa["margine_c"] if condensa else None,
                                 valori.get("pressione_rel_hpa")))
            while self._storia and adesso - self._storia[0][0] > _STORIA_S:
                self._storia.popleft()
            self._campi_ricevuti = sorted(campi)
            self._ultimo_arrivo = adesso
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
            adesso = self._now()
            eta = (round(adesso - self._ultimo_arrivo, 1)
                   if self._ultimo_arrivo is not None else None)
            fresco = self._fresco_locked()
            storia = list(self._storia)
            condensa = dict(self._condensa) if self._condensa else None
            batteria = self._batteria_bassa
            blocco = {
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
        # §135 — i calcoli lavorano sulle copie, fuori dal lock.
        blocco.update(self._derivati(adesso, fresco, blocco["valori"], condensa, storia,
                                     batteria))
        return blocco

    def _derivati(self, adesso: float, fresco: bool, valori: dict[str, float],
                  condensa: Optional[dict[str, Any]],
                  storia: list[tuple[float, Optional[float], Optional[float]]],
                  batteria: Optional[bool]) -> dict[str, Any]:
        """§135 — condensa (con livello e tendenza), pressione (con tendenza e curva),
        vento, pioggia, batteria. Un blocco e' None se la stazione non manda i dati
        che servono: niente si inventa."""
        if condensa is not None:
            margini = [(t, m) for t, m, _ in storia
                       if m is not None and adesso - t <= TENDENZA_MARGINE_S]
            pendenza = None
            if (len(margini) >= TENDENZA_MARGINE_MIN_PUNTI
                    and margini[-1][0] - margini[0][0] >= TENDENZA_MARGINE_MIN_SPAN_S):
                pendenza = pendenza_per_ora(margini)
            # Mai un livello su un dato fermo: la lettura vecchia e' "vecchio".
            condensa["livello"] = (livello_condensa(condensa["margine_c"], self.soglia_verde_c,
                                                    self.soglia_gialla_c)
                                   if fresco else "vecchio")
            condensa["tendenza_c_h"] = round(pendenza, 2) if pendenza is not None else None
            condensa["verso"] = verso_margine(pendenza)
            condensa["soglia_verde_c"] = self.soglia_verde_c
            condensa["soglia_gialla_c"] = self.soglia_gialla_c

        pressione = None
        if valori.get("pressione_rel_hpa") is not None:
            pressioni = [(t, p) for t, _, p in storia if p is not None]
            pressione = {
                "hpa": valori["pressione_rel_hpa"],
                "tendenza": tendenza_pressione(pressioni, adesso),
                "serie": serie_pressione(pressioni, adesso),
            }

        vento = None
        if valori.get("vento_ms") is not None or valori.get("raffica_ms") is not None:
            vento = {
                "media_ms": valori.get("vento_ms"),
                "raffica_ms": valori.get("raffica_ms"),
                "raffica_max_giorno_ms": valori.get("raffica_max_giorno_ms"),
                "dir_gradi": valori.get("vento_dir_gradi"),
                "dir_cardinale": cardinale(valori.get("vento_dir_gradi")),
            }

        pioggia = None
        if valori.get("pioggia_mm_h") is not None or valori.get("pioggia_giorno_mm") is not None:
            pioggia = {
                "mm_h": valori.get("pioggia_mm_h"),
                "giorno_mm": valori.get("pioggia_giorno_mm"),
                "piove": (valori.get("pioggia_mm_h") or 0.0) > 0.0,
            }

        return {"condensa": condensa, "pressione": pressione, "vento": vento,
                "pioggia": pioggia, "batteria_esterna_bassa": batteria}

    def colonne_csv(self) -> dict[str, Any]:
        """§135 — i valori della stazione per la riga del CSV di sessione. Vuoti se la
        lettura e' vecchia: la riga porta solo cio' che valeva in quel momento."""
        with self._lock:
            fresco = self._fresco_locked()
            v = dict(self._valori)
            c = dict(self._condensa) if self._condensa else {}
        if not fresco:
            return {k: None for k in COLONNE_CSV}
        return {
            "meteo_temp_c": v.get("temp_c"),
            "meteo_umidita": v.get("umidita"),
            "meteo_rugiada_c": c.get("rugiada_c"),
            "meteo_brina_c": c.get("brina_c"),
            "meteo_margine_c": c.get("margine_c"),
            "meteo_vento_ms": v.get("vento_ms"),
            "meteo_raffica_ms": v.get("raffica_ms"),
            "meteo_pressione_hpa": v.get("pressione_rel_hpa"),
        }


# §135 — le colonne della stazione nel CSV di sessione (logger.py le elenca uguali).
COLONNE_CSV = (
    "meteo_temp_c", "meteo_umidita", "meteo_rugiada_c", "meteo_brina_c",
    "meteo_margine_c", "meteo_vento_ms", "meteo_raffica_ms", "meteo_pressione_hpa",
)
