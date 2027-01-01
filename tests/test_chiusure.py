import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from bot import chiusure as ch
from bot import quote_bot as qb
from tests.test_quote_bot import SOLO, ClientFinto, evento

ORA = datetime(2026, 12, 29, 17, 0, tzinfo=timezone.utc)


class TestPianificazione(unittest.TestCase):
    def test_azioni(self):
        fine = ORA + timedelta(hours=5)
        def azione(minuti, fine=fine):
            return ch.prossima_azione([(ORA + timedelta(minutes=minuti), "x", "A-B")], ORA, fine)
        self.assertEqual(ch.prossima_azione([], ORA, fine)[0], "esci")
        self.assertEqual(azione(15), ("prendi", 0.0))
        self.assertEqual(azione(25), ("dormi", 600.0))
        self.assertEqual(azione(300), ("dormi", 1800.0))
        self.assertEqual(azione(300, ORA), ("continua", 0.0))
        self.assertEqual(azione(10, ORA), ("prendi", 0.0))  # mai uscire con una partita imminente

    def test_scoperte_escludono_coperte_rinunciate_e_tennis(self):
        eventi = [evento(c * 32, ORA + timedelta(hours=h)) for c, h in (("a", 1), ("b", 2), ("c", 3), ("d", 17))]
        tennis = [evento("t" * 32, ORA + timedelta(hours=1), "S", "Z", (1.4, 3.1))]
        client = ClientFinto({"soccer_italy_serie_a": eventi, "tennis_atp_paris_masters": tennis})
        with tempfile.TemporaryDirectory() as d:
            archivio = qb.Archivio(Path(d))
            archivio.evento(eventi[0], "soccer_italy_serie_a")["chiusura"] = {}
            archivio.salva(ORA)
            s = ch.partite_scoperte(client, Path(d), ORA, {"b" * 32: ch.TENTATIVI_EVENTO}, SOLO)
        self.assertEqual([x[1] for x in s], ["c" * 32])
        self.assertEqual({t for t, _ in client.chiamate}, {"events"})  # nessun credito speso


class TestGiroSimulato(unittest.TestCase):
    """Giro completo con orologio finto e un vero repository git locale."""

    def simula(self, eventi, durata_min):
        orologio = [ORA]
        client = ClientFinto({"soccer_italy_serie_a": eventi})
        with tempfile.TemporaryDirectory() as d:
            remoto, lavoro = Path(d) / "remoto.git", Path(d) / "lavoro"
            def g(*a, cwd=d):
                subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True)
            g("init", "-q", "--bare", "-b", "main", str(remoto))
            g("clone", "-q", str(remoto), str(lavoro))
            g("config", "user.name", "t", cwd=lavoro)
            g("config", "user.email", "t@t", cwd=lavoro)
            g("commit", "-q", "--allow-empty", "-m", "inizio", cwd=lavoro)
            g("push", "-q", "origin", "HEAD:main", cwd=lavoro)
            vero_git = ch.git
            with contextlib.chdir(lavoro), contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch.object(ch, "adesso_utc", lambda: orologio[0]), \
                    mock.patch.object(ch.time, "sleep",
                                      lambda s: orologio.__setitem__(0, orologio[0] + timedelta(seconds=s))), \
                    mock.patch.object(client, "_dormi", lambda s: None):
                continua = ch.giro(client, Path("data"), "main", durata_min)
                testo = vero_git("show", "origin/main:data/giorni/2026-12-29.json", controlla=False).stdout
        voci = json.loads(testo)["eventi"] if testo else {}
        return continua, voci, [t for t, _ in client.chiamate].count("odds")

    def test_prende_tutte_le_chiusure_al_momento_giusto(self):
        eventi = [evento("a" * 32, ORA + timedelta(minutes=90)), evento("b" * 32, ORA + timedelta(minutes=105)),
                  evento("c" * 32, ORA + timedelta(minutes=240))]
        continua, voci, odds = self.simula(eventi, 330)
        self.assertFalse(continua)
        self.assertEqual([voci[c * 32]["chiusura"]["minuti_al_via"] for c in "abc"], [15, 30, 15])
        self.assertEqual(odds, 2)

    def test_passa_al_giro_successivo(self):
        continua, voci, odds = self.simula([evento("a" * 32, ORA + timedelta(hours=8))], 60)
        self.assertEqual((continua, voci, odds), (True, {}, 0))

    def test_rinuncia_se_pinnacle_non_quota(self):
        continua, _, odds = self.simula([evento("a" * 32, ORA + timedelta(hours=1), con_pinnacle=False)], 330)
        self.assertEqual((continua, odds), (False, ch.TENTATIVI_EVENTO))


if __name__ == "__main__":
    unittest.main()
