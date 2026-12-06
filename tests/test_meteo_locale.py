"""
test_meteo_locale.py — §134 (fase 2): la stazione meteo locale arriva all'Agente.

Il corpo di esempio segue il protocollo «Ecowitt» del server personalizzato come lo
descrive la documentazione Ecowitt: NON e' una cattura della stazione dell'operatore
(firmware EasyWeather V1.7.6). I campi veri di quel firmware si vedranno nel file
degli invii grezzi della prima notte: per questo i test verificano soprattutto la
TOLLERANZA (campi assenti, vuoti, sconosciuti, non numerici).
"""
from __future__ import annotations

import json
import pathlib
import re
import tempfile
import threading
import unittest
from urllib.parse import urlencode

from phd2_agent.config import MeteoLocaleConfig, load_config
from phd2_agent.meteo_locale import (
    MeteoLocaleStore, converti, f_a_c, inhg_a_hpa, leggi_corpo, mph_a_ms, pollici_a_mm,
)

try:
    from fastapi.testclient import TestClient
    _HAS_TESTCLIENT = True
except Exception:  # pragma: no cover - dipende dall'ambiente
    TestClient = None  # type: ignore
    _HAS_TESTCLIENT = False

PASSKEY = "A1B2C3D4E5F60718293A4B5C6D7E8F90"
ESEMPIO = {
    "PASSKEY": PASSKEY, "stationtype": "EasyWeatherV1.7.6", "dateutc": "2026-12-06 23:10:00",
    "tempinf": "68.0", "humidityin": "40", "baromrelin": "29.921", "baromabsin": "27.190",
    "tempf": "30.2", "humidity": "52", "winddir": "341", "windspeedmph": "0.8",
    "windgustmph": "2.2", "maxdailygust": "5.8", "rainratein": "0.000",
    "dailyrainin": "0.039", "solarradiation": "0.00", "uv": "0",
    "wh65batt": "0", "freq": "868M", "model": "WS2900",
}


def _corpo(**cambi):
    campi = dict(ESEMPIO)
    for k, v in cambi.items():
        if v is None:
            campi.pop(k, None)
        else:
            campi[k] = v
    return urlencode(campi)


class _Orologio:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class TestConversioni(unittest.TestCase):

    def test_unita(self):
        self.assertAlmostEqual(f_a_c(32.0), 0.0)
        self.assertAlmostEqual(f_a_c(21.2), -6.0)
        self.assertAlmostEqual(inhg_a_hpa(29.9213), 1013.25, places=1)
        self.assertAlmostEqual(mph_a_ms(10.0), 4.4704)
        self.assertAlmostEqual(pollici_a_mm(1.0), 25.4)

    def test_lettura_tipica(self):
        v = converti(leggi_corpo(_corpo()))
        self.assertEqual(v["temp_c"], -1.0)
        self.assertEqual(v["umidita"], 52)
        self.assertEqual(v["temp_interna_c"], 20.0)
        self.assertEqual(v["umidita_interna"], 40)
        self.assertEqual(v["pressione_rel_hpa"], 1013.2)
        self.assertEqual(v["vento_dir_gradi"], 341)
        self.assertEqual(v["vento_ms"], 0.36)
        self.assertEqual(v["raffica_ms"], 0.98)
        self.assertEqual(v["pioggia_giorno_mm"], 0.99)

    def test_campi_assenti_vuoti_o_strani_vengono_omessi(self):
        v = converti(leggi_corpo(_corpo(tempf="", humidity="--", baromrelin="nan", uv=None)))
        for nome in ("temp_c", "umidita", "pressione_rel_hpa", "uv"):
            self.assertNotIn(nome, v, f"{nome} non doveva essere inventato")
        self.assertIn("temp_interna_c", v)

    def test_sotto_zero(self):
        v = converti({"tempf": "-4.0"})
        self.assertEqual(v["temp_c"], -20.0)


class TestStore(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.clock = _Orologio()

    def tearDown(self):
        self.dir.cleanup()

    def _store(self, **kw):
        kw.setdefault("cartella_grezzi", self.dir.name)
        return MeteoLocaleStore(now_fn=self.clock, **kw)

    def test_prima_di_ricevere(self):
        b = self._store().status_block()
        self.assertTrue(b["enabled"])
        self.assertFalse(b["connected"])
        self.assertIsNone(b["age_s"])
        self.assertEqual(b["valori"], {})
        self.assertEqual(b["accettati"], 0)

    def test_invio_accettato(self):
        s = self._store()
        self.assertEqual(s.ingest(_corpo(), "192.168.1.102"), {"accepted": True})
        b = s.status_block()
        self.assertTrue(b["fresh"])
        self.assertEqual(b["valori"]["temp_c"], -1.0)
        self.assertEqual(b["passkey_visto"], PASSKEY)
        self.assertEqual(b["stationtype"], "EasyWeatherV1.7.6")
        self.assertEqual(b["mittente"], "192.168.1.102")
        self.assertEqual(b["ora_stazione_utc"], "2026-12-06 23:10:00")
        self.assertIn("maxdailygust", b["campi_ricevuti"], "i campi non convertiti si vedono lo stesso")

    def test_corpo_vuoto_respinto(self):
        s = self._store()
        self.assertEqual(s.ingest(b""), {"accepted": False, "reason": "vuoto"})
        self.assertEqual(s.status_block()["respinti"], 1)

    def test_freschezza(self):
        s = self._store(staleness_seconds=180.0)
        s.ingest(_corpo())
        self.clock.t += 179.0
        self.assertTrue(s.is_fresh)
        self.clock.t += 2.0
        b = s.status_block()
        self.assertFalse(b["fresh"])
        self.assertFalse(b["connected"])
        self.assertEqual(b["valori"]["temp_c"], -1.0, "i valori vecchi restano visibili")

    def test_filtro_passkey(self):
        s = self._store(passkey=PASSKEY.lower())
        self.assertEqual(s.ingest(_corpo(PASSKEY="ALTRASTAZIONE")),
                         {"accepted": False, "reason": "passkey"})
        self.assertEqual(s.status_block()["valori"], {}, "un invio respinto non si memorizza")
        self.assertEqual(s.ingest(_corpo()), {"accepted": True}, "maiuscole/minuscole indifferenti")
        b = s.status_block()
        self.assertTrue(b["filtro_passkey"])
        self.assertEqual((b["accettati"], b["respinti"]), (1, 1))

    def test_kill_switch(self):
        s = self._store(enabled=False)
        self.assertEqual(s.ingest(_corpo()), {"accepted": False, "reason": "disabled"})
        self.assertEqual(s.status_block()["valori"], {})
        self.assertEqual(list(pathlib.Path(self.dir.name).iterdir()), [], "nessun file")

    def test_invii_grezzi_salvati_cosi_come_arrivano(self):
        s = self._store()
        s.ingest(_corpo(), "192.168.1.102")
        s.ingest(_corpo(tempf="29.0"), "192.168.1.102")
        file = list(pathlib.Path(self.dir.name).glob("meteo_ecowitt_*.jsonl"))
        self.assertEqual(len(file), 1, "un solo file per avvio dell'Agente")
        righe = [json.loads(r) for r in file[0].read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(righe), 2)
        self.assertEqual(righe[0]["campi"], ESEMPIO)
        self.assertEqual(righe[1]["campi"]["tempf"], "29.0")
        self.assertEqual(righe[0]["da"], "192.168.1.102")
        self.assertEqual(s.status_block()["file_grezzi"], str(file[0]))

    def test_senza_salvataggio_nessun_file(self):
        s = self._store(salva_grezzi=False)
        s.ingest(_corpo())
        self.assertEqual(list(pathlib.Path(self.dir.name).iterdir()), [])

    def test_cartella_non_scrivibile_non_ferma_la_ricezione(self):
        bloccante = pathlib.Path(self.dir.name) / "un_file"
        bloccante.write_text("x")
        s = self._store(cartella_grezzi=bloccante / "sotto")
        self.assertEqual(s.ingest(_corpo()), {"accepted": True})
        self.assertEqual(s.status_block()["valori"]["temp_c"], -1.0)

    def test_invii_concorrenti(self):
        s = self._store(salva_grezzi=False)
        errori = []

        def lavora():
            try:
                for _ in range(200):
                    s.ingest(_corpo())
                    s.status_block()
            except Exception as ex:  # pragma: no cover
                errori.append(ex)
        fili = [threading.Thread(target=lavora) for _ in range(4)]
        for f in fili:
            f.start()
        for f in fili:
            f.join()
        self.assertEqual(errori, [])
        self.assertEqual(s.status_block()["accettati"], 800)


class TestConfig(unittest.TestCase):

    def _carica(self, testo):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "config.toml"
            p.write_text(testo, encoding="utf-8")
            return load_config(p)

    def test_sezione_assente_valori_di_fabbrica(self):
        self.assertEqual(self._carica("").meteo_locale, MeteoLocaleConfig())

    def test_sezione_presente(self):
        c = self._carica('[meteo_locale]\nenabled = false\nstaleness_seconds = 300\n'
                         'passkey = "ABC"\nsalva_grezzi = false\n').meteo_locale
        self.assertEqual(c, MeteoLocaleConfig(enabled=False, staleness_seconds=300.0,
                                              passkey="ABC", salva_grezzi=False))

    def test_il_config_distribuito_la_contiene(self):
        radice = pathlib.Path(__file__).resolve().parent.parent
        self.assertEqual(load_config(radice / "config.toml").meteo_locale, MeteoLocaleConfig())


class TestIsolamento(unittest.TestCase):
    """Solo ricezione: niente nel motore, nella guida o nella sicurezza la legge."""

    def test_nessun_modulo_decisionale_la_usa(self):
        radice = pathlib.Path(__file__).resolve().parent.parent / "phd2_agent"
        for py in radice.glob("*.py"):
            if py.name == "meteo_locale.py" or py.name == "config.py":
                continue
            testo = py.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"meteo_locale|MeteoLocale", testo),
                              f"{py.name} legge la stazione meteo: e' solo telemetria")


@unittest.skipUnless(_HAS_TESTCLIENT, "fastapi TestClient non disponibile (manca httpx)")
class TestEndpoint(unittest.TestCase):

    def setUp(self):
        import server
        self.server = server
        self.dir = tempfile.TemporaryDirectory()
        self.store = MeteoLocaleStore(cartella_grezzi=self.dir.name)
        server.set_meteo_store(self.store)
        server.set_global_state(None, None, None)
        self.client = TestClient(server.app)

    def tearDown(self):
        self.server.set_meteo_store(None)
        self.dir.cleanup()

    def _post(self, percorso="/meteo/ecowitt", corpo=None):
        return self.client.post(percorso, content=corpo if corpo is not None else _corpo(),
                                headers={"Content-Type": "application/x-www-form-urlencoded"})

    def test_post_come_la_stazione(self):
        r = self._post()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"accepted": True})
        m = self.client.get("/status").json()["meteo_locale"]
        self.assertTrue(m["connected"])
        self.assertEqual(m["valori"]["temp_c"], -1.0)
        self.assertEqual(m["valori"]["umidita"], 52)

    def test_anche_con_la_barra_finale(self):
        self.assertTrue(self._post("/meteo/ecowitt/").json()["accepted"])

    def test_corpo_vuoto_risponde_200(self):
        r = self._post(corpo="")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["accepted"])

    def test_senza_store(self):
        self.server.set_meteo_store(None)
        self.assertEqual(self._post().json(), {"accepted": False, "reason": "no store"})
        m = self.client.get("/status").json()["meteo_locale"]
        self.assertFalse(m["enabled"])
        self.assertFalse(m["connected"])

    def test_gli_altri_blocchi_di_status_restano(self):
        chiavi = set(self.client.get("/status").json())
        self.assertTrue({"controller", "analyzer", "nina", "recovery_hint",
                         "guide_health", "safety", "meteo_locale"} <= chiavi)


if __name__ == "__main__":
    unittest.main()
