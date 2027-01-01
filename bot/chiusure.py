"""Attesa delle quote di chiusura.

Un solo avvio resta acceso fino a DURATA_MIN minuti: legge il calendario
(/events, gratuito), dorme fino a ANTICIPO_MIN minuti prima del prossimo via
non ancora coperto, esegue il ciclo "chiusura" di quote_bot e pubblica i dati.
Sostituisce l'avvio esterno: gli schedule di GitHub sono troppo irregolari per
cadere nei 40 minuti prima del via.

Uscita: scrive "continua=true" in GITHUB_OUTPUT se restano partite da
aspettare; il workflow chiusure.yml avvia allora il giro successivo.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bot import quote_bot as qb

ANTICIPO_MIN = 15        # minuti prima del via in cui si prende la chiusura
ORIZZONTE_ORE = 16       # senza partite entro questo limite il giro termina subito
DURATA_MIN = 330         # durata massima di un giro (limite GitHub: 6 ore per job)
RILETTURA_MIN = 30       # rilettura del calendario (rinvii, cambi orario)
TENTATIVI_EVENTO = 2     # poi si rinuncia (es. Pinnacle non quota la partita)
ERRORI_CONSECUTIVI = 5   # errori di rete o git tollerati prima di fallire


def adesso_utc() -> datetime:
    return datetime.now(timezone.utc)


def partite_scoperte(client, cartella: Path, adesso: datetime, tentativi: dict[str, int],
                     competizioni: dict | None = None) -> list[tuple[datetime, str, str]]:
    """Partite future entro l'orizzonte senza chiusura: (inizio, id, nome)."""
    competizioni = competizioni if competizioni is not None else qb.COMPETIZIONI
    archivio = qb.Archivio(cartella)
    scoperte = []
    for chiave, conf in competizioni.items():
        if not (conf.get("attivo") and conf.get("chiusura")):
            continue
        log: list[str] = []
        stato_http, eventi = client.eventi(chiave, adesso, adesso + timedelta(hours=ORIZZONTE_ORE))
        if not qb._controlla_errore(stato_http, eventi, f"calendario {chiave}", log):
            if log:
                raise RuntimeError(log[0])
            continue
        for ev in eventi:
            inizio = qb.da_iso(ev["commence_time"])
            voce = archivio.cerca(ev["id"], inizio)
            if inizio <= adesso or (voce and "chiusura" in voce):
                continue
            if tentativi.get(ev["id"], 0) >= TENTATIVI_EVENTO:
                continue
            scoperte.append((inizio, ev["id"], f"{ev.get('home_team')}-{ev.get('away_team')}"))
    return sorted(scoperte)


def prossima_azione(scoperte: list, adesso: datetime, fine: datetime) -> tuple[str, float]:
    """("esci" | "continua" | "prendi" | "dormi", secondi da dormire)."""
    if not scoperte:
        return "esci", 0.0
    attesa = (scoperte[0][0] - timedelta(minutes=ANTICIPO_MIN) - adesso).total_seconds()
    if attesa <= 0:
        return "prendi", 0.0
    resto = (fine - adesso).total_seconds()
    if resto <= 0:
        return "continua", 0.0
    return "dormi", min(attesa, resto, RILETTURA_MIN * 60)


def git(*argomenti: str, controlla: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *argomenti], check=controlla, capture_output=True, text=True)


def allinea(ramo: str) -> None:
    git("fetch", "-q", "origin", ramo)
    git("reset", "-q", "--hard", "FETCH_HEAD")


def prendi_e_pubblica(client, cartella: Path, ramo: str) -> None:
    """Ciclo di chiusura e push. Se un altro avvio ha pubblicato prima, rifa' tutto."""
    for _ in range(3):
        allinea(ramo)
        esito = qb.esegui(client, cartella, adesso_utc(), "chiusura")
        for riga in esito["log"]:
            print(riga, flush=True)
        git("add", str(cartella))
        if git("diff", "--cached", "--quiet", controlla=False).returncode == 0:
            return
        git("commit", "-q", "-m", f"Chiusure {adesso_utc().strftime('%Y-%m-%dT%H:%MZ')}")
        if git("push", "-q", "origin", f"HEAD:{ramo}", controlla=False).returncode == 0:
            return
        time.sleep(5)
    raise RuntimeError("push non riuscito dopo 3 tentativi")


def giro(client, cartella: Path, ramo: str, durata_min: int) -> bool:
    """Ritorna True se restano partite da aspettare nel giro successivo."""
    fine = adesso_utc() + timedelta(minutes=durata_min)
    tentativi: dict[str, int] = {}
    errori = 0
    while True:
        try:
            allinea(ramo)
            adesso = adesso_utc()
            scoperte = partite_scoperte(client, cartella, adesso, tentativi)
            azione, secondi = prossima_azione(scoperte, adesso, fine)
            if scoperte:
                print(f"{qb.ora_roma(adesso)} {azione}: {len(scoperte)} partite senza chiusura, "
                      f"prossima {scoperte[0][2]} {qb.ora_roma(scoperte[0][0])}", flush=True)
            if azione == "esci":
                print(f"nessuna partita da coprire entro {ORIZZONTE_ORE} ore", flush=True)
                return False
            if azione == "continua":
                return True
            if azione == "prendi":
                limite = adesso + timedelta(minutes=ANTICIPO_MIN)
                for inizio, evento_id, _ in scoperte:
                    if inizio <= limite:
                        tentativi[evento_id] = tentativi.get(evento_id, 0) + 1
                prendi_e_pubblica(client, cartella, ramo)
            errori = 0
        except qb.ErroreChiave:
            raise
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as errore:
            errori += 1
            # mai stampare l'URL della richiesta: contiene la chiave API
            print(f"errore {errori}/{ERRORI_CONSECUTIVI}: {type(errore).__name__}", flush=True)
            if errori >= ERRORI_CONSECUTIVI:
                raise RuntimeError("troppi errori consecutivi") from None
            secondi = 60.0
        # dopo un tentativo senza esito si aspetta un minuto prima del secondo
        time.sleep(max(secondi, 60.0 if secondi == 0 else 1.0))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Attesa e raccolta delle quote di chiusura")
    parser.add_argument("--durata-min", type=int, default=DURATA_MIN)
    parser.add_argument("--ramo", default="main")
    parser.add_argument("--cartella", default="data")
    args = parser.parse_args(argv)
    chiave = os.environ.get("ODDS_API_KEY", "").strip()
    if not chiave:
        print("ERRORE: variabile ODDS_API_KEY mancante (secret del repository)", file=sys.stderr)
        return 1
    try:
        continua = giro(qb.ClientOddsApi(chiave), Path(args.cartella), args.ramo,
                        max(1, min(args.durata_min, DURATA_MIN)))
    except (qb.ErroreChiave, RuntimeError) as errore:
        print(f"ERRORE BLOCCANTE: {errore}", file=sys.stderr)
        return 1
    uscita = os.environ.get("GITHUB_OUTPUT")
    if uscita:
        with open(uscita, "a", encoding="utf-8") as f:
            f.write(f"continua={'true' if continua else 'false'}\n")
    print(f"fine giro, continua={continua}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
