"""
test_focus_telemetry.py — §102 (Stadio B): lo stato del fuoco viaggia con la posa.

La notte 21-22/8 ha mostrato che un autofocus puo' spostare `star_count` del
21,8% su un filtro. Il conteggio stelle, da solo, non distingue "il cielo e'
cambiato" da "il fuoco e' cambiato". Con `focuser_position` e
`focuser_temperature` accanto a `star_count`/`bkg`/`hfr` la riga porta le due
dimensioni causali insieme.

**Nessuna causa e' codificata a priori, ed e' deliberato.** Una variazione di
posizione NON significa "autofocus": puo' essere l'offset del filtro (e non
tutti gli utenti usano gli offset), la compensazione termica, un autofocus per
HFR, per temperatura, per tempo, o un intervento manuale. Si registra il FATTO;
sara' il replay a stabilire la probabilita' della causa.

Due cose che il compilatore ha stabilito contro l'SDK pinnato 3.2.0.9001, e che
questi test fissano perche' non vadano perse:

  1. `FocuserParameter.Position` e' `int?` e `Temperature` e' `double`;
  2. `MechanicalPosition` **non esiste** su `FocuserParameter` — la domanda "se
     aggiunge informazione" si e' risolta alla radice.

Terza, e la piu' insidiosa: la temperatura puo' essere **negativa**. A 967 m di
quota il focheggiatore sta sotto zero per buona parte dell'inverno, e l'helper
storico del plugin (`AddIfNumber`, che pretende `value >= 0`) l'avrebbe scartata
in silenzio proprio nelle notti in cui la deriva termica conta di piu'.
"""
from __future__ import annotations

import csv as _csv
import tempfile
import unittest
from types import SimpleNamespace

from phd2_agent.logger import SessionLogger, _CSV_FIELDS
from phd2_agent.nina_indices import TransparencyTracker

NUOVE = ("focuser_position", "focuser_temperature")


class _Orologio:
    def __init__(self):
        self.t = 1_700_000_000.0

    def __call__(self):
        return self.t

    def avanza(self, minuti):
        self.t += minuti * 60.0


def _posa(stelle=1400, filtro="L", pos=None, temp=None, fondo=120.0):
    img = {"star_count": stelle, "median_adu": fondo, "filter": filtro,
           "hfr": 3.0, "image_type": "LIGHT"}
    if pos is not None:
        img["focuser_position"] = pos
    if temp is not None:
        img["focuser_temperature"] = temp
    return {"image": img, "context": {"target": "NGC 6888"}}


def _snapshot(tracker=None):
    from phd2_agent.analyzer import AnalysisSnapshot, SeeingCondition
    s = AnalysisSnapshot()
    s.condition = SeeingCondition.NOMINAL
    s.rms_total = 0.7
    s.frame_count = 30
    if tracker is not None:
        b = tracker.status_block()
        s.star_count = b.get("star_count")
        s.hfr_nina = b.get("hfr")
    return s


def _riga(pose):
    c = _Orologio()
    t = TransparencyTracker(enabled=True, now_fn=c)
    for p in pose:
        t.ingest(p)
        c.avanza(3.0)
    with tempfile.TemporaryDirectory() as d:
        lg = SessionLogger(csv_dir=d)
        lg.bind_controller(SimpleNamespace(
            transparency_tracker=t, diagnostic_engine=None,
            cfg=SimpleNamespace(thresholds=SimpleNamespace(rms_high=0.8, rms_low=0.35))))
        lg.log_snapshot(_snapshot(t), [])
        lg.close()
        with open(lg._csv_path, encoding="utf-8") as fh:
            return t.status_block(), list(_csv.DictReader(fh))[-1]


class TestColonne(unittest.TestCase):

    def test_esistono_e_stanno_col_gruppo_in_ombra(self):
        for c in NUOVE:
            self.assertIn(c, _CSV_FIELDS)
        self.assertLess(_CSV_FIELDS.index("focuser_temperature"),
                        _CSV_FIELDS.index("diag_state"))

    def test_mechanical_position_non_esiste(self):
        """Il compilatore ha stabilito che `FocuserParameter` non la espone.
        Se un giorno ricomparisse in questa lista sarebbe per un'assunzione,
        non per una verifica."""
        self.assertNotIn("mechanical_position", _CSV_FIELDS)

    def test_i_valori_arrivano_dal_tracker(self):
        b, r = _riga([_posa(pos=35435, temp=11.4)])
        self.assertEqual(float(r["focuser_position"]), 35435.0)
        self.assertEqual(float(r["focuser_temperature"]), 11.4)
        self.assertEqual(b["focuser_position"], 35435.0)


class TestTemperaturaNegativa(unittest.TestCase):
    """Il difetto piu' insidioso: a 967 m si va sotto zero, e l'helper storico
    del plugin scarta i valori negativi."""

    def test_sotto_zero_viene_registrata(self):
        _, r = _riga([_posa(pos=35400, temp=-4.2)])
        self.assertEqual(float(r["focuser_temperature"]), -4.2,
                         "una notte fredda non deve perdere la temperatura")

    def test_zero_e_un_valore_valido_non_un_assente(self):
        _, r = _riga([_posa(pos=35400, temp=0.0)])
        self.assertEqual(r["focuser_temperature"], "0.0")


class TestCausaNonCodificata(unittest.TestCase):
    """L'invariante di progetto: si registra il fatto, mai la causa."""

    def test_lo_stesso_movimento_puo_avere_cause_diverse(self):
        """Cambio filtro con offset e autofocus producono entrambi uno
        spostamento. Il CSV li rappresenta allo stesso modo — distinguerli e'
        compito del replay, non del logger."""
        _, offset = _riga([_posa(filtro="L", pos=35400, temp=11.0),
                           _posa(filtro="R", pos=35580, temp=11.0)])
        _, autofocus = _riga([_posa(filtro="L", pos=35400, temp=11.0),
                              _posa(filtro="L", pos=35580, temp=11.0)])
        self.assertEqual(offset["focuser_position"], autofocus["focuser_position"])

    def test_nessuna_decisione_legge_il_fuoco(self):
        import inspect
        from phd2_agent import controller
        src = inspect.getsource(controller)
        for c in NUOVE:
            self.assertNotIn(c, src,
                             f"{c} e' comparso nel controller: e' telemetria, non algoritmo")


class TestGraceful(unittest.TestCase):

    def test_senza_focheggiatore_le_colonne_restano_vuote(self):
        """Chi non ha un focheggiatore collegato non deve vedere errori: il
        plugin omette i campi, l'Agente lascia le colonne vuote."""
        _, r = _riga([_posa()])
        for c in NUOVE:
            self.assertEqual(r[c], "", f"{c} doveva restare vuota")

    def test_senza_tracker_non_si_rompe_nulla(self):
        with tempfile.TemporaryDirectory() as d:
            lg = SessionLogger(csv_dir=d)
            lg.bind_controller(SimpleNamespace(
                transparency_tracker=None, diagnostic_engine=None,
                cfg=SimpleNamespace(thresholds=SimpleNamespace(rms_high=0.8, rms_low=0.35))))
            lg.log_snapshot(_snapshot(), [])
            lg.close()
            with open(lg._csv_path, encoding="utf-8") as fh:
                r = list(_csv.DictReader(fh))[-1]
        for c in NUOVE:
            self.assertEqual(r[c], "")


# ---------------------------------------------------------------------------
# §133 — la strada VERA: dal POST del plugin fino alla riga del CSV.
#
# I test qui sopra alimentano il tracker a mano e per questo non si sono accorti
# che il modello pydantic dell'endpoint `/nina/telemetry` non dichiarava i due
# campi: pydantic li scartava in silenzio e da agosto 2026 le colonne sono
# rimaste vuote (13.908 righe di due notti, nemmeno un valore). Questi test
# passano dal server, come fa il plugin.
# ---------------------------------------------------------------------------
try:
    from fastapi.testclient import TestClient
    _HAS_TESTCLIENT = True
except Exception:  # pragma: no cover - dipende dall'ambiente
    TestClient = None  # type: ignore
    _HAS_TESTCLIENT = False


def _payload(**fuoco):
    img = {"hfr": 3.8, "star_count": 217, "median_adu": 507.0, "filter": "O",
           "exposure_s": 300.0, "airmass": 1.04}
    img.update(fuoco)
    return {"schema_version": 1, "source": "nina-plugin", "image": img,
            "context": {"target": "NGC 1514"}}


@unittest.skipUnless(_HAS_TESTCLIENT, "fastapi TestClient non disponibile (manca httpx)")
class TestPassaDalServer(unittest.TestCase):

    def setUp(self):
        import server
        from phd2_agent.nina_telemetry import NinaTelemetryStore
        self.server = server
        self.tracker = TransparencyTracker(enabled=True, now_fn=_Orologio())
        server.set_nina_store(NinaTelemetryStore(enabled=True))
        server.set_transparency_tracker(self.tracker)
        server.set_global_state(None, None, None)
        self.client = TestClient(server.app)

    def tearDown(self):
        self.server.set_nina_store(None)
        self.server.set_transparency_tracker(None)

    def _riga_csv(self):
        with tempfile.TemporaryDirectory() as d:
            lg = SessionLogger(csv_dir=d)
            lg.bind_controller(SimpleNamespace(
                transparency_tracker=self.tracker, diagnostic_engine=None,
                cfg=SimpleNamespace(thresholds=SimpleNamespace(rms_high=0.8, rms_low=0.35))))
            lg.log_snapshot(_snapshot(self.tracker), [])
            lg.close()
            with open(lg._csv_path, encoding="utf-8") as fh:
                return list(_csv.DictReader(fh))[-1]

    def test_il_fuoco_arriva_fino_al_csv(self):
        r = self.client.post("/nina/telemetry",
                             json=_payload(focuser_position=38550.0, focuser_temperature=-6.06))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["accepted"])
        img = self.client.get("/status").json()["nina"]["metrics"]["image"]
        self.assertEqual(img["focuser_position"], 38550.0)
        self.assertEqual(img["focuser_temperature"], -6.06)
        riga = self._riga_csv()
        self.assertEqual(float(riga["focuser_position"]), 38550.0)
        self.assertEqual(float(riga["focuser_temperature"]), -6.06,
                         "la temperatura sotto zero deve arrivare fino al CSV")

    def test_lo_zero_passa_come_valore(self):
        self.client.post("/nina/telemetry",
                         json=_payload(focuser_position=0.0, focuser_temperature=0.0))
        b = self.tracker.status_block()
        self.assertEqual(b["focuser_position"], 0.0)
        self.assertEqual(b["focuser_temperature"], 0.0)

    def test_senza_focheggiatore_resta_vuoto_e_accettato(self):
        r = self.client.post("/nina/telemetry", json=_payload())
        self.assertTrue(r.json()["accepted"])
        riga = self._riga_csv()
        for c in NUOVE:
            self.assertEqual(riga[c], "")

    def test_ogni_campo_letto_dal_tracker_e_dichiarato_nel_modello(self):
        """La causa del difetto, resa impossibile da ripetere: se il codice legge
        `img.get("x")`, il modello dell'endpoint deve dichiarare `x`, altrimenti
        pydantic lo scarta prima che arrivi."""
        import pathlib
        import re
        letti = set()
        for py in pathlib.Path(__file__).resolve().parent.parent.joinpath("phd2_agent").glob("*.py"):
            letti |= set(re.findall(r'\bimg\.get\("([a-z_]+)"', py.read_text(encoding="utf-8")))
        self.assertIn("focuser_temperature", letti)   # la ricerca trova davvero qualcosa
        mancanti = letti - set(self.server.NinaImageMetrics.model_fields)
        self.assertEqual(mancanti, set(),
                         f"campi letti dal codice ma scartati dall'endpoint: {sorted(mancanti)}")


if __name__ == "__main__":
    unittest.main()
