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
    COLONNE_CSV, MeteoLocaleStore, batteria_esterna_bassa, cardinale, converti, f_a_c,
    inhg_a_hpa, leggi_corpo, livello_condensa, mph_a_ms, pendenza_per_ora, pollici_a_mm,
    punto_di_brina, punto_di_rugiada, serie_pressione, soglia_condensa, tendenza_pressione,
    verso_margine,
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


# =========================================================================== #
#  §135 — punto di rugiada/brina, margine, tendenze, CSV                      #
# =========================================================================== #

class TestCondensa(unittest.TestCase):
    """Magnus con i coefficienti di Sonntag (WMO). Valori di controllo calcolati a mano."""

    def test_punto_di_rugiada(self):
        self.assertAlmostEqual(punto_di_rugiada(20.0, 50.0), 9.26, places=2)
        self.assertAlmostEqual(punto_di_rugiada(12.0, 100.0), 12.0, places=6,
                               msg="a umidita' 100% la rugiada e' l'aria")

    def test_la_notte_del_7_dicembre_alle_4(self):
        """Il dato vero della stazione: -0,28 °C e 74%."""
        self.assertAlmostEqual(punto_di_rugiada(-0.28, 74), -4.36, places=2)
        self.assertAlmostEqual(punto_di_brina(-0.28, 74), -3.85, places=2)

    def test_sotto_zero_la_brina_viene_prima_della_rugiada(self):
        for t, rh in ((-0.3, 74), (-6.0, 80), (2.0, 50)):
            self.assertGreater(punto_di_brina(t, rh), punto_di_rugiada(t, rh))

    def test_la_soglia_e_la_brina_solo_se_la_rugiada_e_sotto_zero(self):
        s, tipo = soglia_condensa(-0.28, 74)
        self.assertEqual(tipo, "brina")
        self.assertAlmostEqual(s, punto_di_brina(-0.28, 74))
        s, tipo = soglia_condensa(12.0, 60)
        self.assertEqual(tipo, "rugiada")
        self.assertAlmostEqual(s, punto_di_rugiada(12.0, 60))
        # aria sopra zero ma rugiada sotto zero: e' gia' brina
        self.assertEqual(soglia_condensa(2.0, 50)[1], "brina")

    def test_umidita_non_valida_nessun_calcolo(self):
        for rh in (None, 0, -5, 101):
            self.assertIsNone(punto_di_rugiada(5.0, rh))
            self.assertIsNone(punto_di_brina(5.0, rh))
            self.assertIsNone(soglia_condensa(5.0, rh))
        self.assertIsNone(soglia_condensa(None, 60))

    def test_livelli_ai_confini(self):
        self.assertEqual(livello_condensa(5.0, 5.0, 3.0), "verde")
        self.assertEqual(livello_condensa(4.99, 5.0, 3.0), "giallo")
        self.assertEqual(livello_condensa(3.0, 5.0, 3.0), "giallo")
        self.assertEqual(livello_condensa(2.99, 5.0, 3.0), "rosso")
        self.assertEqual(livello_condensa(-1.0, 5.0, 3.0), "rosso")


class TestTendenze(unittest.TestCase):

    def test_pendenza_della_retta(self):
        punti = [(i * 60.0, 4.0 - i / 60.0) for i in range(31)]   # -1 °C/h
        self.assertAlmostEqual(pendenza_per_ora(punti), -1.0, places=6)
        self.assertIsNone(pendenza_per_ora([(0.0, 1.0)]))
        self.assertIsNone(pendenza_per_ora([(5.0, 1.0), (5.0, 2.0)]))

    def test_lo_scatto_dell_umidita_non_gira_la_freccia(self):
        """Margine fermo con uno scatto di 0,2 °C a ogni invio alterno: stabile."""
        punti = [(i * 60.0, 3.6 + (0.2 if i % 2 else 0.0)) for i in range(31)]
        self.assertEqual(verso_margine(pendenza_per_ora(punti)), "stabile")

    def test_verso(self):
        self.assertIsNone(verso_margine(None))
        self.assertEqual(verso_margine(0.19), "stabile")
        self.assertEqual(verso_margine(-0.19), "stabile")
        self.assertEqual(verso_margine(-0.2), "cala")
        self.assertEqual(verso_margine(0.25), "sale")

    @staticmethod
    def _pressioni(delta_3h, durata_s=10800.0, passo=60.0, base=1027.0):
        n = int(durata_s // passo)
        return [(i * passo, base + delta_3h * (i * passo) / 10800.0) for i in range(n + 1)]

    def _scala(self, delta):
        punti = self._pressioni(delta)
        return tendenza_pressione(punti, punti[-1][0])

    def test_scala_del_met_office(self):
        casi = {0.0: ("stabile", None, "stabile"),
                -0.6: ("calo", "lento", "in lento calo"),
                1.2: ("aumento", "lento", "in lento aumento"),
                -2.5: ("calo", "normale", "in calo"),
                -4.5: ("calo", "rapido", "in rapido calo"),
                7.0: ("aumento", "molto rapido", "in aumento molto rapido")}
        for delta, (verso, velocita, parole) in casi.items():
            t = self._scala(delta)
            self.assertTrue(t["completa"])
            self.assertEqual(t["finestra_s"], 10800)
            self.assertEqual((t["verso"], t["velocita"], t["descrizione"]),
                             (verso, velocita, parole), f"delta {delta}")

    def test_meno_di_un_ora_niente_tendenza(self):
        punti = self._pressioni(-2.0, durata_s=3500.0)
        self.assertIsNone(tendenza_pressione(punti, punti[-1][0]))
        self.assertIsNone(tendenza_pressione([], 0.0))

    def test_finestra_parziale_dichiarata_e_senza_parola(self):
        punti = self._pressioni(-2.0, durata_s=5400.0)
        t = tendenza_pressione(punti, punti[-1][0])
        self.assertFalse(t["completa"])
        self.assertEqual(t["finestra_s"], 5400)
        self.assertEqual(t["verso"], "calo")
        self.assertIsNone(t["velocita"])
        self.assertIsNone(t["descrizione"], "la scala vale sulle 3 ore")

    def test_il_rumore_della_stazione_non_e_una_tendenza(self):
        """Pressione ferma che salta di 0,2 hPa fra un invio e l'altro."""
        punti = [(i * 60.0, 1027.5 + (0.2 if i % 2 else -0.2)) for i in range(181)]
        self.assertEqual(tendenza_pressione(punti, punti[-1][0])["verso"], "stabile")

    def test_la_storia_piu_lunga_di_3_ore_usa_le_ultime_3(self):
        punti = [(i * 60.0, 1020.0 if i < 60 else 1027.0) for i in range(241)]  # 4 ore
        t = tendenza_pressione(punti, punti[-1][0])
        self.assertEqual(t["finestra_s"], 10800)
        self.assertEqual(t["verso"], "stabile", "il salto e' prima delle 3 ore")

    def test_serie_a_passi_di_10_minuti_senza_inventare_i_buchi(self):
        punti = [(i * 60.0, 1027.0) for i in range(181) if not 61 <= i <= 80]
        serie = serie_pressione(punti, 180 * 60.0)
        self.assertEqual(len(serie), 16, "18 passi meno i 2 senza invii")
        self.assertEqual(serie[0]["min_fa"], 170)
        self.assertEqual(serie[-1]["min_fa"], 0)
        self.assertEqual([s["min_fa"] for s in serie], sorted((s["min_fa"] for s in serie),
                                                              reverse=True))

    def test_cardinali(self):
        for gradi, nome in ((0, "N"), (352, "N"), (337.5, "NNO"), (90, "E"),
                            (225, "SO"), (270, "O"), (359.9, "N"), (720, "N")):
            self.assertEqual(cardinale(gradi), nome, gradi)
        self.assertIsNone(cardinale(None))

    def test_batteria(self):
        self.assertFalse(batteria_esterna_bassa({"wh65batt": "0"}))
        self.assertTrue(batteria_esterna_bassa({"wh65batt": "1"}))
        self.assertIsNone(batteria_esterna_bassa({}))
        self.assertIsNone(batteria_esterna_bassa({"wh65batt": "1.42"}), "una tensione non e' 0/1")


def _f(c):
    """°C -> °F con tre decimali, come li manda la stazione."""
    return f"{c * 9 / 5 + 32:.3f}"


class TestStoreCondensa(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.clock = _Orologio()

    def tearDown(self):
        self.dir.cleanup()

    def _store(self, **kw):
        return MeteoLocaleStore(now_fn=self.clock, salva_grezzi=False, **kw)

    def _invii(self, s, minuti, temp=lambda i: -0.3, rh=lambda i: 74, pres=lambda i: 1027.5,
               **altri):
        for i in range(minuti):
            s.ingest(_corpo(tempf=_f(temp(i)), humidity=str(rh(i)),
                            baromrelin=f"{pres(i) / 33.8638866667:.4f}", **altri))
            self.clock.t += 60.0
        self.clock.t -= 60.0   # "adesso" = l'ultimo invio

    def test_lettura_della_notte(self):
        s = self._store()
        self._invii(s, 1)
        c = s.status_block()["condensa"]
        self.assertEqual(c["tipo"], "brina")
        self.assertEqual(c["livello"], "verde")   # 3,55 sopra la soglia verde (3 °C)
        self.assertAlmostEqual(c["margine_c"], 3.55, delta=0.05)
        self.assertEqual((c["soglia_verde_c"], c["soglia_gialla_c"]), (3.0, 2.0))
        self.assertIsNone(c["tendenza_c_h"], "un invio non fa una tendenza")

    def test_mai_un_livello_su_un_dato_fermo(self):
        s = self._store(staleness_seconds=180.0)
        self._invii(s, 1, temp=lambda i: 15.0, rh=lambda i: 40)
        self.assertEqual(s.status_block()["condensa"]["livello"], "verde")
        self.clock.t += 181.0
        c = s.status_block()["condensa"]
        self.assertEqual(c["livello"], "vecchio")
        self.assertIsNotNone(c["margine_c"], "il valore resta, il colore no")

    def test_tendenza_del_margine(self):
        """Di notte il margine scende soprattutto perche' sale l'umidita': con
        l'umidita' ferma aria e brina scendono quasi insieme."""
        s = self._store()
        rh = lambda i: 65 + i // 2          # un punto di umidita' ogni 2 minuti
        self._invii(s, 10, rh=rh)
        self.assertIsNone(s.status_block()["condensa"]["tendenza_c_h"],
                          "meno di un quarto d'ora: nessuna freccia")
        self.clock.t += 60.0
        self._invii(s, 25, rh=lambda i: rh(i + 10))
        c = s.status_block()["condensa"]
        self.assertEqual(c["verso"], "cala")
        self.assertLess(c["tendenza_c_h"], -0.5)

    def test_soglie_dal_config(self):
        s = self._store(soglia_verde_c=8.0, soglia_gialla_c=4.0)
        self._invii(s, 1, temp=lambda i: 15.0, rh=lambda i: 40)   # margine ~13 °C
        self.assertEqual(s.status_block()["condensa"]["livello"], "verde")
        s = self._store(soglia_verde_c=8.0, soglia_gialla_c=4.0)
        self._invii(s, 1)                                            # margine ~3,6 °C
        self.assertEqual(s.status_block()["condensa"]["livello"], "rosso")

    def test_senza_umidita_niente_condensa_ma_il_resto_si(self):
        s = self._store()
        s.ingest(_corpo(humidity=None))
        b = s.status_block()
        self.assertIsNone(b["condensa"])
        self.assertIsNotNone(b["pressione"])
        self.assertIsNotNone(b["vento"])

    def test_vento_pioggia_batteria(self):
        s = self._store()
        s.ingest(_corpo(rainratein="0.020", wh65batt="1"))
        b = s.status_block()
        self.assertEqual(b["vento"]["dir_cardinale"], "NNO")
        self.assertEqual(b["vento"]["raffica_max_giorno_ms"], 2.59)
        self.assertTrue(b["pioggia"]["piove"])
        self.assertEqual(b["pioggia"]["mm_h"], 0.51)
        self.assertTrue(b["batteria_esterna_bassa"])

    def test_una_stazione_senza_vento_ne_pioggia(self):
        s = self._store()
        s.ingest(_corpo(windspeedmph=None, windgustmph=None, rainratein=None,
                        dailyrainin=None, wh65batt=None))
        b = s.status_block()
        self.assertIsNone(b["vento"])
        self.assertIsNone(b["pioggia"])
        self.assertIsNone(b["batteria_esterna_bassa"])

    def test_tendenza_della_pressione_dopo_3_ore(self):
        s = self._store()
        self._invii(s, 181, pres=lambda i: 1030.0 - i * (2.5 / 180))
        p = s.status_block()["pressione"]
        self.assertEqual(p["tendenza"]["descrizione"], "in calo")
        self.assertEqual(len(p["serie"]), 18)

    def test_la_storia_non_cresce_senza_limite(self):
        s = self._store()
        self._invii(s, 300)    # 5 ore di invii
        self.assertLessEqual(len(s._storia), 202)

    def test_prima_di_ricevere_nessun_blocco_inventato(self):
        b = self._store().status_block()
        for k in ("condensa", "pressione", "vento", "pioggia", "batteria_esterna_bassa"):
            self.assertIsNone(b[k], k)

    def test_colonne_csv(self):
        s = self._store(staleness_seconds=180.0)
        self.assertEqual(s.colonne_csv(), {k: None for k in COLONNE_CSV})
        self._invii(s, 1)
        r = s.colonne_csv()
        self.assertEqual(tuple(r), COLONNE_CSV)
        self.assertEqual(r["meteo_umidita"], 74)
        self.assertAlmostEqual(r["meteo_margine_c"], 3.55, delta=0.05)
        self.assertEqual(r["meteo_pressione_hpa"], 1027.5)
        self.clock.t += 181.0
        self.assertEqual(s.colonne_csv(), {k: None for k in COLONNE_CSV},
                         "una riga porta solo cio' che valeva in quel momento")


class TestCsvDiSessione(unittest.TestCase):

    def _riga(self, meteo):
        from types import SimpleNamespace
        from phd2_agent.analyzer import AnalysisSnapshot, SeeingCondition
        from phd2_agent.logger import SessionLogger
        snap = AnalysisSnapshot()
        snap.condition = SeeingCondition.NOMINAL
        with tempfile.TemporaryDirectory() as d:
            lg = SessionLogger(csv_dir=d)
            lg.bind_controller(SimpleNamespace(
                transparency_tracker=None, diagnostic_engine=None,
                cfg=SimpleNamespace(thresholds=SimpleNamespace(rms_high=0.8, rms_low=0.35))))
            if meteo is not None:
                lg.bind_meteo(meteo)
            lg.log_snapshot(snap, [])
            lg.close()
            import csv as _csv
            with open(lg._csv_path, encoding="utf-8") as fh:
                return list(_csv.DictReader(fh))[-1]

    def test_colonne_nello_schema(self):
        from phd2_agent.logger import _CSV_FIELDS
        i = _CSV_FIELDS.index(COLONNE_CSV[0])
        self.assertEqual(tuple(_CSV_FIELDS[i:i + len(COLONNE_CSV)]), COLONNE_CSV)
        self.assertLess(_CSV_FIELDS.index("focuser_temperature"), i)
        self.assertLess(i, _CSV_FIELDS.index("diag_state"))

    def test_con_la_stazione(self):
        s = MeteoLocaleStore(salva_grezzi=False)
        s.ingest(_corpo())
        r = self._riga(s)
        self.assertEqual(float(r["meteo_temp_c"]), -1.0)
        self.assertEqual(r["meteo_umidita"], "52")
        self.assertEqual(float(r["meteo_pressione_hpa"]), 1013.2)
        self.assertNotEqual(r["meteo_margine_c"], "")

    def test_senza_stazione_colonne_vuote(self):
        r = self._riga(None)
        for c in COLONNE_CSV:
            self.assertEqual(r[c], "", c)

    def test_una_fonte_rotta_non_ferma_il_csv(self):
        class Rotta:
            def colonne_csv(self):
                raise RuntimeError("x")
        r = self._riga(Rotta())
        self.assertEqual(r["meteo_margine_c"], "")


class TestConfigSoglie(unittest.TestCase):

    def _carica(self, testo):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / "config.toml"
            p.write_text(testo, encoding="utf-8")
            return load_config(p).meteo_locale

    def test_soglie_lette(self):
        c = self._carica("[meteo_locale]\nsoglia_verde_c = 6.5\nsoglia_gialla_c = 2.5\n")
        self.assertEqual((c.soglia_verde_c, c.soglia_gialla_c), (6.5, 2.5))

    def test_soglie_incoerenti_tornano_di_fabbrica(self):
        for verde, gialla in ((2.0, 3.0), (4.0, 4.0), (5.0, -1.0)):
            with self.assertLogs("phd2_agent.config", level="WARNING"):
                c = self._carica(f"[meteo_locale]\nsoglia_verde_c = {verde}\n"
                                 f"soglia_gialla_c = {gialla}\n")
            self.assertEqual((c.soglia_verde_c, c.soglia_gialla_c), (3.0, 2.0))

    def test_soglie_uguali_ovunque(self):
        # §135-bis — 3 e 2 °C: config spedito, valori di fabbrica del config e dello store
        spedito = load_config(pathlib.Path(__file__).resolve().parents[1] / "config.toml").meteo_locale
        fabbrica = MeteoLocaleConfig()
        store = MeteoLocaleStore()
        for fonte in (spedito, fabbrica, store):
            self.assertEqual((fonte.soglia_verde_c, fonte.soglia_gialla_c), (3.0, 2.0))


@unittest.skipUnless(_HAS_TESTCLIENT, "fastapi TestClient non disponibile (manca httpx)")
class TestStatusCondensa(unittest.TestCase):

    def test_status_porta_i_blocchi_nuovi(self):
        import server
        s = MeteoLocaleStore(salva_grezzi=False)
        server.set_meteo_store(s)
        server.set_global_state(None, None, None)
        try:
            c = TestClient(server.app)
            c.post("/meteo/ecowitt", content=_corpo(),
                   headers={"Content-Type": "application/x-www-form-urlencoded"})
            m = c.get("/status").json()["meteo_locale"]
            self.assertEqual(m["condensa"]["tipo"], "brina")
            self.assertIn(m["condensa"]["livello"], ("verde", "giallo", "rosso"))
            self.assertEqual(m["pressione"]["hpa"], 1013.2)
            self.assertIsNone(m["pressione"]["tendenza"])
            self.assertEqual(m["vento"]["dir_cardinale"], "NNO")
            self.assertFalse(m["pioggia"]["piove"])
        finally:
            server.set_meteo_store(None)


if __name__ == "__main__":
    unittest.main()
