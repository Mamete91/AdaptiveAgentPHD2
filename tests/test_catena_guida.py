"""
test_catena_guida.py — §132: la catena della guida vista dall'Agente.

Il Safety Monitor deve sapere se la guida e' UTILIZZABILE, non solo com'e' il
cielo. Dall'Agente passano due anelli:
  * `phd2_link`         — l'Agente parla con PHD2 (cade quando PHD2 crasha);
  * `phd2_attrezzatura` — PHD2 ha camera e montatura collegate (`get_connected`).

Il caso che ha aperto il paragrafo: staccando la USB della camera di guida PHD2
tenta una riconnessione, fallisce, ferma la guida e lo ANNUNCIA come uno stop
qualunque. Solo `get_connected` distingue il guasto dallo stop voluto.
"""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from phd2_agent.config import AgentConfig, ControlConfig, SetupConfig
from phd2_agent.controller import AdaptiveController


def _ctrl(*, link=True, attrezzatura=True):
    cfg = AgentConfig()
    cfg.control = ControlConfig(dry_run=True)
    cfg.setup = SetupConfig(profile_name="t", guide_pixel_scale_arcsec_native=0.508)
    client = MagicMock()
    client.connected = link
    c = AdaptiveController(client=client, config=cfg)
    c._phd2_connesso = attrezzatura
    c._phd2_calibrato = True
    c.anello_aperto = False
    c.in_calibrazione = False
    return c


class TestCatenaGuida(unittest.TestCase):

    def test_tutto_collegato(self):
        self.assertEqual(_ctrl().catena_guida(),
                         {"phd2_link": True, "phd2_attrezzatura": True})

    def test_camera_staccata_dentro_phd2(self):
        """USB staccata: PHD2 vivo, attrezzatura NON collegata."""
        self.assertEqual(_ctrl(attrezzatura=False).catena_guida(),
                         {"phd2_link": True, "phd2_attrezzatura": False})

    def test_phd2_caduto_attrezzatura_ignota(self):
        """PHD2 crashato: l'ultimo 'si'' di prima del crash NON deve passare al
        monitor — l'attrezzatura e' ignota."""
        self.assertEqual(_ctrl(link=False, attrezzatura=True).catena_guida(),
                         {"phd2_link": False, "phd2_attrezzatura": None})

    def test_mai_interrogato(self):
        self.assertEqual(_ctrl(attrezzatura=None).catena_guida(),
                         {"phd2_link": True, "phd2_attrezzatura": None})

    def test_client_senza_flag_booleano(self):
        """Un client che non dichiara il collegamento (p.es. un finto nei test) non
        deve passare per 'collegato'."""
        c = _ctrl()
        c.client = MagicMock()          # .connected e' un MagicMock, non un bool
        self.assertEqual(c.catena_guida(),
                         {"phd2_link": None, "phd2_attrezzatura": None})

    def test_arriva_nello_status(self):
        c = _ctrl(attrezzatura=False)
        c.client.get_connected.return_value = False
        c.client.get_calibrated.return_value = True
        s = c.get_status()
        self.assertIs(s["phd2_link"], True)
        self.assertIs(s["phd2_attrezzatura"], False)

    def test_status_dopo_il_crash(self):
        """PHD2 giu': il sondaggio fallisce, la fase tiene l'ultimo valore noto, ma
        la catena dice 'ignoto'."""
        c = _ctrl(link=False, attrezzatura=True)
        c.client.get_connected.side_effect = RuntimeError("PHD2 giu'")
        c.client.get_calibrated.side_effect = RuntimeError("PHD2 giu'")
        c._fase_ultimo_poll = 0.0
        s = c.get_status()
        self.assertIs(s["phd2_connesso"], True)       # dashboard: ultimo noto (§122)
        self.assertIs(s["phd2_link"], False)
        self.assertIsNone(s["phd2_attrezzatura"])     # sicurezza: ignoto


if __name__ == "__main__":
    unittest.main()
