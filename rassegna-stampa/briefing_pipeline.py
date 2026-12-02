#!/usr/bin/env python3
"""
===============================================================================
PROXIMA BRIEFING — ORCHESTRATORE PIPELINE COMPLETA (Claude Code)
===============================================================================

Pipeline end-to-end del briefing mattutino, esecuzione daily via cron.
ZERO touch human. L'utente apre il browser e trova il briefing già pronto.

FLOW:
    1. screener.py       → JSON candidati pre-filtrati MVF v3.0
    2. legge portafogli locali, 70-azioni-immediate.md, briefing storici
    3. yfinance fetch market snapshot real-time
    4. chiama API Claude Opus 4.8 con adaptive thinking + prompt caching
    5. renderizza HTML newspaper-style via Jinja2
    6. apre nel browser + notifica Telegram (opzionale)

USO:
    python briefing_pipeline.py --user vale
    python briefing_pipeline.py --user alex --mode weekend
    python briefing_pipeline.py --user vale --dry-run        # no API call
    python briefing_pipeline.py --user alex --skip-screener  # solo Claude

CONFIG (env variables):
    ANTHROPIC_API_KEY          obbligatoria (eccetto --dry-run)
    BRIEFING_PORTFOLIO_DIR     default: ~/proxima/portafogli
    BRIEFING_OUTPUT_DIR        default: ~/proxima/briefings
    BRIEFING_TODO_FILE         default: ~/proxima/launch-strategy-180k/70-azioni-immediate.md
    TELEGRAM_BOT_TOKEN         opzionale
    TELEGRAM_CHAT_ID           opzionale
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import re
import sys
import webbrowser
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime as _parse_rfc2822
from html import unescape
from pathlib import Path
from typing import Optional

try:
    import requests as _requests
except ImportError:
    _requests = None  # type: ignore

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("briefing_pipeline")

try:
    from . import costi_italia as costi
    from . import radar as radar_mod
    from . import moat as moat_store
    from . import moat_watch as moat_watch_mod
    from . import occasioni as occasioni_mod
except ImportError:
    import costi_italia as costi
    import radar as radar_mod
    import moat as moat_store
    import moat_watch as moat_watch_mod
    import occasioni as occasioni_mod


# =============================================================================
# CONFIG
# =============================================================================

SCRIPT_DIR = Path(__file__).parent.absolute()
# Stato del Moat Watch (chi era nell'elenco numerico ieri): vive in docs/,
# che il workflow committa insieme ai briefing.
DOCS_DIR = Path(os.environ.get("BRIEFING_DOCS_DIR", SCRIPT_DIR.parent / "docs"))

DEFAULT_PORTFOLIO_DIR = Path(os.environ.get(
    "BRIEFING_PORTFOLIO_DIR", "~/proxima/portafogli")).expanduser()
DEFAULT_OUTPUT_DIR = Path(os.environ.get(
    "BRIEFING_OUTPUT_DIR", "~/proxima/briefings")).expanduser()
DEFAULT_TODO_FILE = Path(os.environ.get(
    "BRIEFING_TODO_FILE",
    "~/proxima/launch-strategy-180k/70-azioni-immediate.md")).expanduser()

SCREENER_OUTPUT_DIR = SCRIPT_DIR / "data" / "screener_results"
SYSTEM_PROMPT_PATH = SCRIPT_DIR / "system_prompt.md"
TEMPLATE_PATH = SCRIPT_DIR / "newspaper_template.html"

CLAUDE_MODEL = "claude-opus-4-6"
CLAUDE_MAX_TOKENS = 32000


# =============================================================================
# STEP 1 — SCREENER
# =============================================================================

def run_screener(region="DM", strategy="all") -> Optional[Path]:
    """Esegue screener.py come subprocess e ritorna il path del JSON output."""
    date_tag = data_briefing()
    json_path = SCREENER_OUTPUT_DIR / f"screener_{date_tag}.json"

    # Cache giornaliera: se il JSON di oggi esiste già, riusalo
    if json_path.exists():
        log.info("Step 1/6: screener cache hit (%s), skip.", json_path.name)
        return json_path

    log.info("Step 1/6: lancio screener MVF v3.0 (region=%s, strategy=%s)...", region, strategy)
    cmd = [
        sys.executable, str(SCRIPT_DIR / "screener.py"),
        "--region", region, "--strategy", strategy,
        "--top", "500",            # MVF v3.0 completa su top 500
        "--top-speculative", "30",
        "--top-special", "20",
        # universe DM: preselezione stratificata per settore e paese (universo.py) → cap 600
        # Mantiene yfinance sotto la soglia di rate-limit (~600 req Phase 1)
        "--limit-per-market", "50",
        "--universe-cap", "600",
        "--output", str(SCREENER_OUTPUT_DIR),
    ]
    try:
        # NON cattura output: i log dello screener vanno direttamente
        # su stdout/stderr del processo padre → visibili in GitHub Actions.
        subprocess.run(cmd, check=True, timeout=7200)
    except subprocess.TimeoutExpired:
        log.error("Screener timeout (>2h).")
        return None
    except subprocess.CalledProcessError as e:
        log.error("Screener fallito (exit=%s)", e.returncode)
        return None
    if not json_path.exists():
        log.warning("Output screener non trovato.")
        return None
    log.info("Screener OK: %s", json_path)
    return json_path


# =============================================================================
# STEP 2 — LOAD LOCAL CONTEXT
# =============================================================================

# Users whose briefing narrative uses feminine Italian; all others default to maschile.
# Diana e' l'unica al femminile: Alex e Vale sono entrambi uomini (vedi la nota
# esplicita nel profilo di Vale in system_prompt.md).
_FEMININE_USERS: frozenset[str] = frozenset({"diana"})



def data_briefing() -> str:
    """La giornata a cui il briefing si riferisce, non quella in cui gira.

    Le fasce partono la sera prima: GitHub consegna i cron di questo repo con
    5-7 ore di ritardo (60 fasce misurate: mediana 5.5h, massimo 6.8h), quindi
    per avere il briefing alle 07:00 italiane la catena va avviata di sera.
    Senza questa distinzione le fasce serali scriverebbero le proprie parti
    sotto la data di ieri e l'assemblaggio del mattino non le troverebbe.

    Il workflow calcola la data una volta sola e la passa a tutte le fasce in
    PROXIMA_DATA, cosi' l'intera catena concorda su che giorno sta producendo.
    """
    scelta = os.environ.get("PROXIMA_DATA", "").strip()
    if scelta:
        try:
            datetime.strptime(scelta, "%Y-%m-%d")
            return scelta
        except ValueError:
            log.warning("PROXIMA_DATA='%s' non e' una data valida: uso oggi.",
                        scelta)
    return datetime.now().strftime("%Y-%m-%d")


def giorno_briefing() -> datetime:
    """Il giorno del briefing come datetime (mezzanotte).

    Tutto cio' che dipende dal calendario (data in testata, modalita'
    lunedi'/weekend/catch-up, briefing precedenti, giorni agli eventi) va
    contato da qui e non da datetime.now(): con i cron in ritardo di 14-20
    ore (dicembre 2026) il briefing del martedi' gira martedi' pomeriggio, e
    "adesso" e' un altro giorno rispetto a quello che il lettore apre.
    """
    return datetime.strptime(data_briefing(), "%Y-%m-%d")


def load_portfolio(user: str) -> dict:
    """Carica portafoglio utente da CSV locale."""
    gender = "femminile" if user.lower() in _FEMININE_USERS else "maschile"
    csv_path = DEFAULT_PORTFOLIO_DIR / f"{user.lower()}.csv"
    if not csv_path.exists():
        log.warning("Portfolio %s non trovato in %s", user, csv_path)
        return {"user": user, "positions": [], "cash": 0, "pac_monthly": 0, "gender": gender}
    import pandas as pd
    df = pd.read_csv(csv_path, comment="#")
    df = df.dropna(subset=["ticker"])
    positions, cash, pac = [], 0, 0
    for _, row in df.iterrows():
        ticker = str(row.get("ticker", "")).strip()
        if not ticker:
            continue
        shares = float(row.get("shares", 0) or 0)
        if ticker == "CASH":
            cash += shares
        elif ticker == "PAC":
            pac += shares
        else:
            # Il costo medio e' opzionale: i CSV che non ce l'hanno restano
            # validi e la posizione semplicemente non avra' P&L calcolato.
            #
            # Attenzione al NaN: pandas legge un campo vuoto come NaN, e in
            # Python NaN e' VERO. La guardia `float(x or 0) or None` quindi
            # non lo intercettava e il NaN finiva nel P&L, nel totale e nel
            # prompt — "P&L +nan" nel riepilogo di Alex e Diana.
            avg = None
            grezzo = row.get("avg_cost")
            try:
                v = float(grezzo)
                if v == v and v > 0:      # v == v e' falso solo per NaN
                    avg = v
            except (TypeError, ValueError):
                pass
            pos = {
                "ticker": ticker, "shares": shares,
                "currency": str(row.get("currency", "EUR")).strip(),
                "notes": str(row.get("notes", "")).strip() if "notes" in row else "",
            }
            if avg:
                pos["avg_cost"] = round(avg, 4)
                pos["cost_basis"] = round(avg * shares, 2)
            positions.append(pos)
    return {"user": user, "positions": positions, "cash": cash, "pac_monthly": pac, "gender": gender}


def _scegli_prezzo(prezzo_fast, prev_close_fast, chiusura_hist):
    """Sceglie fra la quotazione di fast_info e l'ultima chiusura di history().

    fast_info e' la fonte preferita ma a volte restituisce una quotazione
    DEGENERE: un last_price con tutti gli altri campi vuoti (nessuna chiusura
    precedente, nessun massimo o minimo del giorno), cioe' un valore fermo e
    non un prezzo vivo. Capita sui titoli poco scambiati. Caso reale: il GDR
    Samsung SMSD.L risultava a 1072 su fast_info, mentre history() ne dava
    3280 (serie coerente, con volumi) e il broker 3255. Con il costo medio
    nel CSV quel valore avrebbe prodotto un P&L del -39.7% al posto del reale
    +82%: un numero falso e verosimile, il peggior tipo.

    La regola e' volutamente stretta, per non cambiare il comportamento sui
    titoli sani (quelli con una chiusura precedente non vengono mai toccati):
      - quotazione degenere e history() diverge di oltre il 25% -> history
      - quotazione degenere e history() non disponibile -> NESSUN prezzo.
        Una quotazione che non si e' potuta verificare non va usata: senza
        prezzo la posizione entra nel ciclo di nuovi tentativi gia' presente,
        mentre un 1072 al posto di 3280 produrrebbe un -40% falso.
    Restituisce (prezzo, fonte).
    """
    if not prezzo_fast:
        return chiusura_hist, ("history" if chiusura_hist else None)
    if prev_close_fast:
        return prezzo_fast, "fast_info"
    # da qui la quotazione e' degenere
    if not chiusura_hist:
        return None, None
    if abs(prezzo_fast - chiusura_hist) / chiusura_hist > 0.25:
        return chiusura_hist, "history (fast_info degenere e discordante)"
    return prezzo_fast, "fast_info"


def _eventi_in_arrivo(ticker_yf, pos: dict) -> None:
    """Stacco dividendo, earnings e pagamento cedola di una posizione.

    Senza questi dati il briefing consigliava operazioni senza sapere cosa
    avesse davanti il titolo. Il 7 ottobre ha chiesto di vendere Accenture
    "oggi, non rimandare" con lo stacco del dividendo sei giorni dopo, e lo
    stesso giorno ha consigliato di comprare Comcast nel giorno stesso del
    suo stacco (chi compra allo stacco la cedola non la prende). Nessuna
    delle due date e' mai arrivata al modello, perche' la parola "earnings"
    non compariva da nessuna parte in questo file: non era un errore di
    giudizio, era un dato mancante.

    Yahoo li ha gia': e' una chiamata in piu' per posizione, su quindici o
    venti posizioni, fatta quando la sessione e' ancora fresca.
    """
    try:
        cal = ticker_yf.calendar
    except Exception as e:
        log.debug("calendario %s non disponibile: %s", pos.get("ticker"), e)
        return
    if not isinstance(cal, dict):
        return

    oggi = giorno_briefing().date()

    def _giorni(v):
        """Data -> giorni da oggi. Yahoo restituisce date o liste di date."""
        if isinstance(v, (list, tuple)):
            v = v[0] if v else None
        if v is None:
            return None, None
        d = getattr(v, "date", lambda: v)() if hasattr(v, "date") else v
        try:
            return d.isoformat(), (d - oggi).days
        except Exception:
            return None, None

    eventi = {}
    for chiave, etichetta in (("Ex-Dividend Date", "stacco_dividendo"),
                              ("Dividend Date", "pagamento_dividendo"),
                              ("Earnings Date", "earnings")):
        iso, gg = _giorni(cal.get(chiave))
        # Solo il futuro, e non oltre il trimestre: una data a sei mesi non
        # cambia nessuna decisione di oggi e allungherebbe solo il prompt.
        if iso and gg is not None and 0 <= gg <= 95:
            eventi[etichetta] = {"data": iso, "fra_giorni": gg}

    if eventi:
        pos["eventi"] = eventi


def enrich_portfolio_prices(user_data: dict) -> dict:
    """Aggiunge prezzi live yfinance alle posizioni del portafoglio.

    Essenziale affinché Claude usi prezzi corretti invece della propria
    knowledge base (che può essere stantia di settimane o mesi).
    Parallelo con ThreadPoolExecutor — ~1-2s totali invece di 10-15s sequenziali.
    """
    try:
        import yfinance as yf
    except ImportError:
        log.warning("yfinance non disponibile: prezzi portafoglio non arricchiti")
        return user_data
    positions = user_data.get("positions", [])
    if not positions:
        return user_data

    import time as _time

    def _fetch_price(pos: dict) -> None:
        tkr = pos["ticker"]
        for attempt in range(3):
            try:
                t = yf.Ticker(tkr)
                fi = getattr(t, "fast_info", None)
                price = prev = None
                if fi is not None:
                    price = getattr(fi, "last_price", None) or getattr(fi, "regularMarketPrice", None)
                    try:
                        prev = getattr(fi, "previous_close", None)
                    except Exception:
                        prev = None
                # history() serve se manca il prezzo, o se la quotazione e'
                # sospetta (nessuna chiusura precedente): in quel caso fa da
                # controprova. Sui titoli sani non costa nessuna chiamata in piu'.
                hp = None
                if not price or not prev:
                    hist = t.history(period="5d")
                    if not hist.empty:
                        hp = float(hist["Close"].dropna().iloc[-1])
                price, fonte = _scegli_prezzo(price, prev, hp)
                if fonte and fonte.startswith("history (") :
                    log.warning("Prezzo %s: fast_info %s scartato, uso history %.2f "
                                "(quotazione senza chiusura precedente e discordante)",
                                tkr, getattr(fi, "last_price", None), price)
                    pos["fonte_prezzo"] = fonte
                if price and price > 0:
                    pos["current_price"] = round(float(price), 2)
                    pos["market_value"] = round(float(price) * pos["shares"], 2)
                    # La valuta della quotazione deve combaciare con quella
                    # dichiarata nel CSV, altrimenti il costo medio e il
                    # prezzo vivono in due valute diverse e il P&L che ne
                    # esce e' sbagliato della differenza di cambio — un
                    # errore a doppia cifra, non un arrotondamento.
                    try:
                        quot = (fi.get("currency") if isinstance(fi, dict)
                                else getattr(fi, "currency", None))
                    except Exception:
                        quot = None
                    if quot:
                        pos["quote_currency"] = str(quot).upper()
                    _eventi_in_arrivo(t, pos)
                return
            except Exception as e:
                if attempt < 2:
                    _time.sleep(5 * (2 ** attempt))  # 5s poi 10s
                else:
                    log.debug("Prezzo %s non disponibile: %s", tkr, e)

    # Girando ora PRIMA dello screener la sessione è fresca: 8 thread su
    # poche decine di posizioni non la mettono in crisi.
    with ThreadPoolExecutor(max_workers=min(len(positions), 8)) as ex:
        list(ex.map(_fetch_price, positions))

    enriched = sum(1 for p in positions if "current_price" in p)

    # Rete di sicurezza a passaggi ripetuti, non uno solo.
    #
    # Il primo utente della giornata trova la sessione pulita; il secondo
    # gira dopo ~15.000 richieste fatte dal primo, sullo stesso indirizzo IP,
    # e Yahoo lo rifiuta. Nel run #143 Vale e' passato da 14/14 a 5/14 per
    # questo. Cinque secondi di attesa non bastavano: il rate limit di Yahoo
    # si allenta in decine di secondi, non in unita'.
    #
    # La griglia delle posizioni e' la prima cosa che l'utente vede aprendo
    # il briefing: qui vale la pena aspettare. Tre passaggi con attese
    # crescenti costano al massimo due minuti su un run da venti, e solo
    # quando servono davvero — se il primo giro riesce, non si aspetta nulla.
    for pausa in (15, 45):
        if enriched >= len(positions):
            break
        mancanti_ora = [p for p in positions if "current_price" not in p]
        log.warning("Prezzi mancanti su %d/%d posizioni: rinnovo la sessione "
                    "e riprovo fra %ds.", len(mancanti_ora), len(positions), pausa)
        try:
            from yfinance.data import SingletonMeta
            SingletonMeta._instances.clear()
        except Exception as e:
            log.debug("reset sessione non riuscito: %s", e)
        _time.sleep(pausa)
        # Solo i mancanti, e con meno parallelismo: si sta gia' rientrando
        # da un rifiuto, ripartire a tutta velocita' lo rinnoverebbe.
        with ThreadPoolExecutor(max_workers=min(len(mancanti_ora), 3)) as ex:
            list(ex.map(_fetch_price, mancanti_ora))
        enriched = sum(1 for p in positions if "current_price" in p)

    if enriched == 0 and positions:
        log.error("Portfolio prices: 0/%d posizioni — la griglia del briefing "
                  "uscirà senza prezzi né P&L.", len(positions))
    elif enriched < len(positions):
        mancanti = [p["ticker"] for p in positions if "current_price" not in p]
        log.warning("Portfolio prices: %d/%d — senza prezzo: %s",
                    enriched, len(positions), ", ".join(mancanti))
    else:
        log.info("Portfolio prices enriched: %d/%d posizioni", enriched, len(positions))

    # Il calendario e' best-effort: Yahoo lo nega agli ETF (nessun dato
    # fondamentale) e ogni tanto lo rifiuta anche alle azioni. Vale la pena
    # dirlo a voce: se un giorno scende a zero, il briefing torna a
    # consigliare alla cieca senza che nessuno se ne accorga.
    con_eventi = [p["ticker"] for p in positions if p.get("eventi")]
    imminenti = [f"{p['ticker']} {k} fra {v['fra_giorni']}gg"
                 for p in positions
                 for k, v in (p.get("eventi") or {}).items()
                 if v["fra_giorni"] <= 10]
    if con_eventi:
        log.info("Calendario: %d/%d posizioni con eventi entro 95 giorni",
                 len(con_eventi), len(positions))
    else:
        log.warning("Calendario: nessuna posizione con eventi. Se si ripete, "
                    "il briefing sta consigliando senza vedere le scadenze.")
    if imminenti:
        log.info("Eventi entro 10 giorni: %s", " | ".join(imminenti))

    _calcola_stato_posizioni(user_data)
    return user_data


def _cambi_eur(valute) -> dict:
    """Quante unita' di ciascuna valuta valgono 1 EUR (Yahoo, EUR<VAL>=X).

    EUR vale 1.0. Le quotazioni in pence (GBp, GBX), tipiche delle linee di
    Londra, usano il cambio della sterlina per 100. Una valuta di cui non si
    riesce a ottenere il cambio MANCA dal risultato: chi lo usa deve trattarla
    come "non convertibile" e non inventare un valore.
    """
    cambi = {}
    try:
        import yfinance as yf
    except ImportError:
        return {"EUR": 1.0} if "EUR" in valute else {}
    import time as _time
    for v in valute:
        if v.upper() == "EUR":
            cambi[v] = 1.0
            continue
        pence = v in ("GBp", "GBX")
        base = "GBP" if pence else v.upper()
        for tentativo in range(2):
            try:
                h = yf.Ticker(f"EUR{base}=X").history(period="5d")
                r = float(h["Close"].dropna().iloc[-1])
                if r > 0:
                    cambi[v] = r * (100.0 if pence else 1.0)
                    break
            except Exception as e:
                log.debug("cambio EUR%s non disponibile (tentativo %d): %s", base, tentativo + 1, e)
            _time.sleep(2)
    return cambi


def _calcola_stato_posizioni(user_data: dict, cambi: dict | None = None) -> None:
    """P&L e peso di ogni posizione, calcolati invece che raccontati.

    Senza questi numeri il modello vede ticker, quantita' e prezzo, e non ha
    alcuna base quantitativa per dire altro che "Hold": e infatti nei dodici
    briefing precedenti Hold era il 65% dei verdetti, mentre "alleggerisci"
    non compariva mai. Il peso serve a rendere visibile la concentrazione,
    il P&L a distinguere una posizione che va male da una che va bene.

    VALUTE. Pesi e totali sono in EUR: ogni controvalore viene convertito col
    cambio di Yahoo prima di sommare. La prima versione sommava invece
    controvalori in valute diverse come se fossero euro: su Alex Maersk
    (corone danesi) risultava al 32.6% quando pesa il 6.9%, e per Vale China
    Telecom (yuan) all'8.8% contro l'1.3% reale. Se manca il cambio di anche
    una sola valuta, pesi e totali NON vengono calcolati: un totale parziale
    sarebbe sbagliato allo stesso modo. Il P&L percentuale di ogni posizione
    non dipende dalla valuta e si calcola comunque.

    `cambi` serve ai test: se omesso, si scaricano da Yahoo.
    """
    positions = user_data.get("positions", [])
    con_valore = [p for p in positions if p.get("market_value")]
    valute = {p.get("currency") or "EUR" for p in con_valore}
    if cambi is None:
        cambi = _cambi_eur(valute)
    mancanti = sorted(v for v in valute if v not in cambi)
    cambi_ok = not mancanti

    if mancanti:
        log.error("CAMBIO NON DISPONIBILE per %s: pesi e totali in EUR non "
                  "calcolati (un totale parziale sarebbe sbagliato). Il P&L "
                  "percentuale resta valido.", ", ".join(mancanti))
    else:
        for p in con_valore:
            p["market_value_eur"] = round(float(p["market_value"]) / cambi[p.get("currency") or "EUR"], 2)

    cash = float(user_data.get("cash") or 0)         # il cash dei CSV e' sempre in EUR
    totale = sum(p["market_value_eur"] for p in con_valore) if cambi_ok else None
    # La liquidita' fa parte del patrimonio: ignorarla gonfia i pesi di chi
    # tiene molto cash.
    totale_con_cash = (totale + cash) if cambi_ok else None

    discordanti = []
    for p in positions:
        avg = p.get("avg_cost")
        prezzo = p.get("current_price")
        if cambi_ok and p.get("market_value_eur") and totale_con_cash > 0:
            p["peso_pct"] = round(100.0 * p["market_value_eur"] / totale_con_cash, 1)

        # Se la quotazione e' in una valuta diversa da quella del costo
        # medio, meglio nessun P&L che un P&L falso: un numero sbagliato in
        # una griglia ha l'aria di un numero giusto, e qui guiderebbe una
        # decisione di acquisto.
        quot, dichiarata = p.get("quote_currency"), (p.get("currency") or "").upper()
        if quot and dichiarata and quot != dichiarata:
            p["pnl_non_calcolabile"] = (
                f"costo medio in {dichiarata} ma {p['ticker']} quota in {quot}: "
                f"il ticker nel CSV non e' la linea che possiedi")
            discordanti.append(f"{p['ticker']} ({dichiarata} vs {quot})")
            continue

        if avg and prezzo:
            p["pnl_pct"] = round(100.0 * (float(prezzo) - float(avg)) / float(avg), 1)
            p["pnl_assoluto"] = round((float(prezzo) - float(avg)) * p["shares"], 2)
            if cambi_ok:
                p["pnl_assoluto_eur"] = round(p["pnl_assoluto"] / cambi[p.get("currency") or "EUR"], 2)

    if discordanti:
        log.error("VALUTA DISCORDANTE su %d posizioni — P&L non calcolato per "
                  "non mostrare numeri falsi: %s. Va corretto il ticker nel "
                  "CSV con la linea effettivamente posseduta.",
                  len(discordanti), ", ".join(discordanti))

    if cambi_ok:
        user_data["valuta_riferimento"] = "EUR"
        user_data["cambi_usati"] = {v: round(c, 4) for v, c in cambi.items() if v.upper() != "EUR"}
        user_data["valore_posizioni"] = round(totale, 2)
        user_data["patrimonio_totale"] = round(totale_con_cash, 2)
        if totale_con_cash > 0:
            user_data["peso_liquidita_pct"] = round(100.0 * cash / totale_con_cash, 1)

    con_pnl = [p for p in positions if "pnl_pct" in p]
    if con_pnl:
        peggiore = min(con_pnl, key=lambda p: p["pnl_pct"])
        migliore = max(con_pnl, key=lambda p: p["pnl_pct"])
        if cambi_ok:
            pnl_tot = sum(p["pnl_assoluto_eur"] for p in con_pnl)
            user_data["pnl_totale_posizioni_note"] = round(pnl_tot, 2)   # in EUR
            testo_pnl = f"P&L {pnl_tot:+.0f} EUR"
        else:
            testo_pnl = "P&L totale non calcolabile (cambio mancante)"
        log.info("Stato portafoglio: %d/%d posizioni con costo medio | "
                 "%s | peggiore %s %+.1f%% | migliore %s %+.1f%% | "
                 "liquidita %s",
                 len(con_pnl), len(positions), testo_pnl,
                 peggiore["ticker"], peggiore["pnl_pct"],
                 migliore["ticker"], migliore["pnl_pct"],
                 f"{user_data['peso_liquidita_pct']:.1f}%" if "peso_liquidita_pct" in user_data else "n/d")
    else:
        log.warning("Nessuna posizione ha avg_cost nel CSV: il briefing non "
                    "potra' calcolare P&L e i verdetti resteranno generici.")


def load_todo() -> str:
    if not DEFAULT_TODO_FILE.exists():
        return "(file 70-azioni-immediate.md non disponibile)"
    return DEFAULT_TODO_FILE.read_text()


def load_previous_briefings(user: str, days: int = 30) -> list[dict]:
    # docs/archivio/ persiste tra run (committato in git); briefings/ è effimero
    archive_dir = SCRIPT_DIR.parent / "docs" / "archivio"
    out = []
    for d in range(1, days + 1):
        date = (giorno_briefing() - timedelta(days=d)).strftime("%Y-%m-%d")
        # Controlla archivio HTML (persistente) poi output dir locale
        candidates = [
            archive_dir / f"{date}-{user.lower()}.html",
            DEFAULT_OUTPUT_DIR / f"{date}-{user.lower()}.html",
            DEFAULT_OUTPUT_DIR / f"{date}-{user.lower()}.md",
        ]
        for p in candidates:
            if p.exists():
                out.append({"date": date, "path": str(p)})
                break
    return out


# Sigle che somigliano a ticker ma non lo sono. Senza questo filtro
# l'estrazione restituisce IQI, MVF, REIT, BTP e meta' del glossario.
_NON_TICKER = frozenset("""
A B C D E I O S P T Q H N X Y Z AI IT UK US USA UE EU EUR USD GBP CHF JPY CNY
IQI MVF PAC ETF ETC REIT BDC CEF MLP HY IG BTP BOT CCT OAT BUND TIPS
CAGR PE PEG EV EBITDA ROE ROIC FCF DY MOS KB TV DM EM ESG SCF SIM OCF TUF
CEO CFO CTO YTD QOQ YOY TTM FY NAV AUM IPO MA SPA SRL PLC INC LTD NYSE NASDAQ
LSE SIX ASX TSX OMX MIB FTSE SP DAX CAC AEX IBEX TOPIX MSCI BCE FED ECB BOE BOJ
PIL IVA IRPEF ISEE SPID PMI PIR TFR NO SI OK KO HOLD BUY SELL
DKK SEK NOK PLN CZK HUF TRY BRL MXN ZAR INR KRW SGD HKD AUD CAD NZD RUB ILS
DCF DDM WACC CAPM NPV IRR EPS BPS DPS PB PS PFCF SOTP LBO
""".split())
# Volutamente NON filtrati: sigle di borsa come VIE o TSE, che sono anche
# ticker veri (VIE.PA e' Veolia). Questa lista non e' un divieto ma un
# conteggio di ricorrenza: un falso positivo costa nulla, escludere per
# sbaglio un titolo legittimo costerebbe un'idea.

_CHIUSURA_SEZIONE = re.compile(r"<h[12][^>]*>", re.I)

# Mercati sviluppati, per suffisso Yahoo. Lista di ammessi e non di esclusi:
# un mercato emergente nuovo non deve poter entrare per dimenticanza.
# Il ticker senza suffisso e' USA.
_SUFFISSI_SVILUPPATI = frozenset("""
L AS PA BR LS IR MI MC DE F BE HM MU SG DU VI SW EB ST CO OL HE IC
TO V NE CN AX NZ T HK SI TA
""".split())


def _mercato_sviluppato(ticker: str) -> bool:
    """Vero se il ticker e' di un mercato sviluppato (MSCI World / FTSE Dev).

    Serve perche' la regola "solo mercati sviluppati" non puo' restare solo
    nel system prompt: spingendo l'Income Lab verso nomi mai proposti, il
    modello e' andato a cercare la novita' proprio dove i rendimenti sono
    piu' alti — Indonesia, Turchia, Vietnam — e ha violato la regola che il
    prompt dichiara inviolabile. Sette ticker EM nell'Income Lab di Alex il
    1 ottobre. Se una regola conta, va applicata nei dati, non raccomandata.
    """
    if "." not in ticker:
        return True                      # nessun suffisso = USA
    return ticker.rsplit(".", 1)[1].upper() in _SUFFISSI_SVILUPPATI


def _html_in_testo(html: str) -> str:
    """HTML -> testo piano, senza dipendenze esterne."""
    testo = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    testo = re.sub(r"<[^>]+>", "\n", testo)
    return unescape(testo)


def _sezione_dopo_titolo(html: str, frammento: str) -> str:
    """Il corpo che segue il PRIMO titolo contenente `frammento`.

    Ancorato al titolo e non al testo: "Income Lab" compare anche come
    rimando dentro altre sezioni, e prendere quella occorrenza restituiva
    la sezione sbagliata.
    """
    for m in re.finditer(r"<h([1-4])[^>]*>(.*?)</h\1>", html, re.S | re.I):
        if frammento.lower() in re.sub(r"<[^>]+>", "", m.group(2)).lower():
            resto = html[m.end():]
            fine = _CHIUSURA_SEZIONE.search(resto)
            return resto[:fine.start()] if fine else resto
    return ""


def _ticker_nel_testo(testo: str) -> set[str]:
    grezzi = re.findall(r"\b([A-Z]{1,6}(?:\.[A-Z]{1,2})?)\b", testo)
    return {t for t in grezzi
            if len(t) > 1 and t.split(".")[0] not in _NON_TICKER}


def estrai_storico_proposte(previous: list[dict], giorni: int = 14) -> dict:
    """Cosa e' gia' stato proposto e deciso nei briefing recenti.

    Esisteva un vuoto preciso: al modello veniva passato solo l'elenco delle
    DATE dei briefing precedenti, mentre il system prompt gli chiedeva di
    non ripetere analisi gia' fatte e di scrivere solo il delta. Gli si
    chiedeva un confronto senza dargli il termine di paragone, e il
    risultato misurato era quello prevedibile: nell'Income Lab gli stessi
    nomi quasi ogni giorno (MO nel 92% dei briefing, BTI nell'83%) e Hold
    nel 65% dei verdetti sulle posizioni.
    """
    recenti = previous[:giorni]
    conteggio: Counter = Counter()
    per_data: dict[str, list[str]] = {}
    verdetti: list[str] = []

    for p in recenti:
        try:
            html = Path(p["path"]).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        proposti: set[str] = set()
        for titolo in ("Income Lab", "Occasioni", "Special Situations",
                       "Radar settoriale"):
            sezione = _sezione_dopo_titolo(html, titolo)
            if sezione:
                proposti |= _ticker_nel_testo(_html_in_testo(sezione))
        if proposti:
            conteggio.update(proposti)
            per_data[p["date"]] = sorted(proposti)

        # I verdetti sulle posizioni servono al delta: senza, il modello non
        # sa cosa ha gia' detto e ripiega su "nessuna novita'".
        pos = _sezione_dopo_titolo(html, "posizioni")
        if pos:
            for riga in _html_in_testo(pos).split("\n"):
                riga = riga.strip()
                if 15 < len(riga) < 400 and re.search(
                        r"\b(hold|accumula|vendi|compra|alleggeris|increment|riduci|"
                        r"osservazione|mediare|mediazione)\w*\b", riga, re.I):
                    verdetti.append(f"{p['date']} · {riga}")

    return {
        "giorni_coperti": len(recenti),
        "gia_proposti": conteggio.most_common(40),
        "per_data": per_data,
        "verdetti_posizioni": verdetti[:60],
    }


def detect_mode_auto(previous: list[dict]) -> str:
    """Detect modalità da data + briefing precedenti."""
    today = giorno_briefing()
    weekday = today.weekday()  # 0=lun, 5=sab, 6=dom
    holidays = {(1, 1), (4, 25), (5, 1), (8, 15), (12, 25), (12, 26)}
    if (today.month, today.day) in holidays:
        return "festivo"
    if weekday in (5, 6):
        return "weekend"
    if not previous:
        return "onboarding"
    # Lunedì: preview settimana + rassegna weekend (gap weekend è fisiologico)
    if weekday == 0:
        return "lunedì"
    last_date = datetime.strptime(previous[0]["date"], "%Y-%m-%d")
    gap_days = (today - last_date).days
    if gap_days <= 1:
        return "daily"
    if gap_days <= 3:
        return "catchup"
    return "catchup_esteso"


# =============================================================================
# STEP 3 — MARKET SNAPSHOT
# =============================================================================

def fetch_market_snapshot() -> dict:
    try:
        import yfinance as yf
    except ImportError:
        log.warning("yfinance non installato, skip market snapshot")
        return {}
    indices = {
        "S&P 500": "^GSPC", "FTSE MIB": "FTSEMIB.MI", "Nikkei": "^N225",
        "Brent": "BZ=F", "EUR/USD": "EURUSD=X", "10Y UST": "^TNX",
    }
    snap = {}
    for label, tkr in indices.items():
        try:
            t = yf.Ticker(tkr)
            close = None
            # Try fast_info first (no crumb needed, works for most instruments)
            fi = getattr(t, "fast_info", None)
            if fi is not None:
                close = getattr(fi, "last_price", None) or getattr(fi, "regularMarketPrice", None)
            # Fallback: history with longer period for sparse instruments
            if not close:
                hist = t.history(period="5d")
                if not hist.empty:
                    close = hist["Close"].dropna().iloc[-1]
            if close:
                # For change_pct: use previousClose from fast_info or history
                prev = None
                if fi is not None:
                    prev = getattr(fi, "previous_close", None)
                if not prev:
                    hist = t.history(period="5d")
                    closes = hist["Close"].dropna()
                    if len(closes) >= 2:
                        prev = closes.iloc[-2]
                        close = closes.iloc[-1]
                change = (float(close) - float(prev)) / float(prev) * 100 if prev else 0
                snap[label] = {"value": round(float(close), 2),
                               "change_pct": round(float(change), 2)}
            else:
                snap[label] = {"value": None, "change_pct": None}
        except Exception as e:
            log.warning("market snapshot %s (%s) err: %s", label, tkr, e)
            snap[label] = {"value": None, "change_pct": None}
    return snap


def _market_from_context(ctx: dict) -> dict:
    """Costruisce market snapshot dai dati macro già fetchati dallo screener.

    Usa i dati pre-fetchati all'inizio della run dello screener (sessione fresca,
    prima del carico pesante su Yahoo Finance) per evitare rate-limit al momento
    del briefing.
    """
    macro = ctx.get("macro", {})
    mapping = [
        ("S&P 500",  "SP500"),
        ("FTSE MIB", "FTSE_MIB"),
        ("Nikkei",   "Nikkei"),
        ("Brent",    "Oil_Brent"),
        ("EUR/USD",  "EURUSD"),
        ("10Y UST",  "10Y_UST"),
    ]
    result = {}
    for label, key in mapping:
        rec = macro.get(key, {})
        last = rec.get("last")
        prev = rec.get("prev")
        if last:
            change = round((float(last) - float(prev)) / float(prev) * 100, 2) if prev and prev > 0 else 0.0
            result[label] = {"value": round(float(last), 2), "change_pct": change}
        else:
            result[label] = {"value": None, "change_pct": None}
    return result


# =============================================================================
# STEP 4 — CLAUDE API
# =============================================================================

def build_system_prompt() -> str:
    if not SYSTEM_PROMPT_PATH.exists():
        log.error("system_prompt.md non trovato in %s", SYSTEM_PROMPT_PATH)
        sys.exit(1)
    return SYSTEM_PROMPT_PATH.read_text()


def _watch_compatto(watch: dict) -> dict:
    """Moat Watch per il prompt: Narrow in testa e righe senza il dettaglio dei
    test, perche' il taglio a N caratteri non mangi proprio l'elenco Narrow
    (nel primo run reale era successo: il modello scrisse "il contesto non
    fornisce un elenco Narrow")."""
    if not watch:
        return {}
    def snello(r: dict) -> dict:
        return {k: v for k, v in r.items() if k not in ("test_numerico", "analizzato_mvf")}
    out = {"narrow_numerico": dict(watch["narrow_numerico"])}
    out["narrow_numerico"]["elenco"] = [snello(r) for r in out["narrow_numerico"]["elenco"]]
    w = dict(watch["wide"])
    for k in ("ingressi_recenti", "uscite_per_moat", "uscite_per_prezzo",
              "scontati_confermati_da_mvf", "scontati_ma_mvf_non_conferma"):
        w[k] = [snello(r) for r in w.get(k, [])]
    w["uscite_per_prezzo"] = w["uscite_per_prezzo"][:6]
    w["ingressi_recenti"] = w["ingressi_recenti"][:14]
    out["wide"] = w
    return out


def _paese_candidato(c: dict) -> str:
    """Paese di domicilio usato per la ritenuta (lo scrive il motore nel net_yield)."""
    return (((c.get("net_yield") or {}).get("country")) or "").upper()


def _e_nordico(c: dict) -> bool:
    """Nordico per domicilio O per piazza di quotazione: l'attrito e' di entrambi."""
    return costi.attrito(c.get("ticker", ""), paese=_paese_candidato(c),
                         valuta=c.get("currency") or "")["nordico"]


def _pct(frazione) -> Optional[float]:
    """Frazione -> percentuale per il modello, che altrimenti legge 0.031 come 0,03%."""
    return None if frazione is None else round(float(frazione) * 100, 2)


def _mvf_synthesis(c: dict) -> dict:
    """Estrai i campi richiesti per il briefing — MVF v4.1.

    I 5 valori storici (voto, valore intrinseco, valore relativo, dividendi,
    prezzo ideale + MoS) piu' i campi nuovi della v4.1: IQI, gate di qualita',
    riconciliazione Voto<->IQI e rendimento netto Italia.
    """
    val = c.get("mvf_valuation") or {}
    metrics = c.get("metrics") or {}
    iqi = c.get("iqi_score") or {}
    gates = c.get("quality_gates") or {}
    cs = c.get("confidence_score") or {}
    ny = c.get("net_yield") or {}

    # Classe rilevata ma motore dedicato non disponibile: nessun voto emesso
    if val.get("engine_available") is False:
        return {
            "ticker": c.get("ticker"), "name": c.get("name"),
            "sector": c.get("sector"), "industry": c.get("industry"),
            "price": c.get("price"), "currency": c.get("currency"),
            "instrument_class": val.get("instrument_class"),
            "base": val.get("base"),
            "voto_mvf_1000": None,
            "analisi_non_disponibile": (
                f"Classe '{val.get('instrument_class')}' rilevata: motore dedicato "
                f"non disponibile in regime screening. Nessun voto emesso."),
        }

    return {
        "ticker": c.get("ticker"),
        "name": c.get("name"),
        "sector": c.get("sector"),
        "industry": c.get("industry"),
        "price": c.get("price"),
        "currency": c.get("currency"),
        "filiera": c.get("filiera_tag"),
        # Identita' e versionamento (Sez. 11F)
        "mvf_version": val.get("mvf_version"),
        "instrument_class": val.get("instrument_class"),
        "base": val.get("base"),
        "voto_parziale": bool((c.get("mvf_scoring") or {}).get("voto_parziale")),
        "copertura_metriche_pct": round(((c.get("mvf_scoring") or {}).get("copertura") or 0) * 100),
        "moat": (c.get("mvf_scoring") or {}).get("moat"),
        # 1. VOTO FINALE — ora su 1000
        "voto_mvf_1000": c.get("mvf_vote_1000"),
        "voto_mvf_100": c.get("mvf_vote_100"),   # compat display
        "confidence_score_100": cs.get("total"),
        "confidence_reading": cs.get("reading"),
        "source_tag": cs.get("source_tag"),
        # 1-bis. IQI e catena del margine di sicurezza (v4.1)
        "iqi_100": iqi.get("total"),
        "iqi_blocco_a": iqi.get("blocco_a"),
        "iqi_blocco_b": iqi.get("blocco_b"),
        "dividend_tier": iqi.get("dividend_tier"),
        "riconciliazione_mvf_iqi": c.get("mvf_iqi_reconciliation"),
        # 1-ter. Gate di qualita' — NO-BUY strutturale
        "gate_attivi": gates.get("active", []),
        "gate_non_valutabili": gates.get("not_evaluable", []),
        "astensione": val.get("abstain", False),
        "motivo_astensione": val.get("abstain_reason", ""),
        # 4-bis. Rendimento netto post-imposte (Sez. 7)
        "rendimento_netto": {
            "ritenuta_estera_pct": _pct(ny.get("withholding_rate")),
            "lordo_pct": _pct(ny.get("gross_yield")),
            "netto_italia_pct": _pct(ny.get("net_italy")),
            "netto_italia_con_rimborso_pct": _pct(ny.get("net_italy_refund")),
            "ritenuta_convenzione_pct": _pct(ny.get("withholding_treaty")),
            "drag_fiscale_totale_pct": _pct(ny.get("effective_combined_rate")),
            "paese": ny.get("country"),
            "caso_speciale": ny.get("special_case"),
        },
        # 2. VALORE INTRINSECO (media ponderata 5 modelli)
        "valore_intrinseco": c.get("intrinsic_value"),
        "modelli_fair_value": {
            "graham": val.get("graham_fv"),
            "ddm": val.get("ddm_2stage_fv") or val.get("ddm_1stage_fv"),
            "dcf": val.get("dcf_2stage_fv"),
            "epv": val.get("epv_fv"),
        },
        # 3. VALORE RELATIVO (multipli vs settore)
        "valore_relativo": {
            "pe": metrics.get("ev_ebitda") and round(c.get("metrics", {}).get("ev_ebitda", 0), 2),
            "pe_ratio": c.get("metrics", {}).get("pe_ratio"),
            "ev_ebitda": metrics.get("ev_ebitda"),
            "fcf_yield": metrics.get("fcf_yield"),
            "pb": metrics.get("pb_ratio"),
            "ps": metrics.get("ps_ratio"),
        },
        # 4. DIVIDENDI
        "dividendi": {
            "yield_pct": (round(metrics["dividend_yield"] * 100, 2)
                          if metrics.get("dividend_yield") else None),
            "payout": metrics.get("payout_ratio"),
            "growth_5y": metrics.get("dividend_growth_5y"),
            "buyback_yield": metrics.get("buyback_yield"),
        },
        # 5. PREZZO IDEALE DI ACQUISTO CON MoS
        "prezzo_ideale_acquisto": c.get("ideal_purchase_price_mos"),
        "margin_of_safety_pct": c.get("margin_of_safety_pct"),
        # in punti percentuali (+25.0 = +25%): il campo dello screener e' una frazione
        "upside_vs_valore_intrinseco_pct": (
            None if radar_mod.upside_pct(c) is None else round(radar_mod.upside_pct(c), 1)),
        # Red flags critici (solo flag se presenti)
        "red_flags_critici": (c.get("mvf_red_flags") or {}).get("critical", []),
    }


# Feed verificati uno per uno. I precedenti erano in gran parte morti: i due
# feeds.reuters.com sono dismessi da anni, il vecchio endpoint CNBC risponde
# 403, quelli di Il Sole 24 Ore e MilanoFinanza 404. Restavano tre fonti vive
# su otto, e nessuna italiana.
NEWS_FEEDS: list[dict] = [
    {"label": "MarketWatch",         "url": "https://feeds.marketwatch.com/marketwatch/topstories/",   "lang": "en"},
    {"label": "FT Markets",          "url": "https://www.ft.com/markets?format=rss",                   "lang": "en"},
    {"label": "Bloomberg Markets",   "url": "https://feeds.bloomberg.com/markets/news.rss",            "lang": "en"},
    {"label": "Yahoo Finance",       "url": "https://finance.yahoo.com/news/rssindex",                 "lang": "en"},
    {"label": "CNBC Top News",       "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114", "lang": "en"},
    {"label": "ECB Press Releases",  "url": "https://www.ecb.europa.eu/rss/press.html",                "lang": "en"},
    {"label": "Fed Press Releases",  "url": "https://www.federalreserve.gov/feeds/press_all.xml",      "lang": "en"},
    {"label": "Il Sole 24 Ore",      "url": "https://www.ilsole24ore.com/rss/finanza.xml",             "lang": "it"},
    {"label": "Il Sole — Economia",  "url": "https://www.ilsole24ore.com/rss/economia.xml",            "lang": "it"},
    {"label": "ANSA Economia",       "url": "https://www.ansa.it/sito/notizie/economia/economia_rss.xml", "lang": "it"},
    {"label": "Repubblica Economia", "url": "https://www.repubblica.it/rss/economia/rss2.0.xml",       "lang": "it"},
]

_RSS_NS = {"atom": "http://www.w3.org/2005/Atom"}
_RSS_UA = {"User-Agent": "Mozilla/5.0 (compatible; ProximaBot/1.0)"}


def _txt(item, tag: str, default: str = "") -> str:
    # Attenzione all'`or`: un Element di ElementTree senza figli è FALSY, quindi
    # `item.find(tag) or item.find(f"atom:{tag}")` scartava il tag RSS trovato e
    # ripiegava sul namespace atom, che sui feed RSS non esiste. Risultato: _txt
    # tornava sempre "", ogni articolo veniva saltato da `if not title` e il
    # briefing girava con zero notizie senza un solo errore.
    el = item.find(tag)
    if el is None:
        el = item.find(f"atom:{tag}", _RSS_NS)
    return (el.text or "").strip() if el is not None else default


def _parse_pub_date(raw: str) -> Optional[datetime]:
    try:
        return _parse_rfc2822(raw).replace(tzinfo=None)
    except Exception:
        try:
            return datetime.fromisoformat(raw[:19])
        except Exception:
            return None


def _fetch_one_feed(feed: dict, max_per_feed: int, cutoff: datetime) -> list[dict]:
    if _requests is None:
        return []
    try:
        resp = _requests.get(feed["url"], timeout=10, headers=_RSS_UA)
        if resp.status_code != 200:
            log.warning("RSS %s: HTTP %s", feed["label"], resp.status_code)
            return []
        root = ET.fromstring(resp.content)
        items = root.findall(".//item") or root.findall(".//atom:entry", _RSS_NS)
        result = []
        for item in items[:max_per_feed]:
            title   = _txt(item, "title")
            summary = _txt(item, "description") or _txt(item, "summary") or _txt(item, "content")
            pub_raw = _txt(item, "pubDate") or _txt(item, "published") or _txt(item, "updated")
            if not title:
                continue
            pub_dt = _parse_pub_date(pub_raw) if pub_raw else None
            if pub_dt and pub_dt < cutoff:
                continue
            result.append({
                "source":    feed["label"],
                "lang":      feed["lang"],
                "title":     title,
                "summary":   " ".join(summary.split())[:200] if summary else "",
                "published": pub_dt.isoformat() if pub_dt else "",
            })
        return result
    except Exception as e:
        log.warning("RSS %s err: %s: %s", feed["label"], type(e).__name__, str(e)[:80])
        return []


def fetch_news_rss(max_per_feed: int = 8, max_age_hours: int = 36) -> list[dict]:
    if _requests is None:
        log.warning("requests non disponibile, skip news RSS")
        return []
    cutoff = datetime.now() - timedelta(hours=max_age_hours)
    all_items: list[dict] = []
    with ThreadPoolExecutor(max_workers=len(NEWS_FEEDS)) as ex:
        futs = [ex.submit(_fetch_one_feed, feed, max_per_feed, cutoff) for feed in NEWS_FEEDS]
        for fut in as_completed(futs):
            all_items.extend(fut.result())
    all_items.sort(key=lambda x: x["published"], reverse=True)
    vive = {i["source"] for i in all_items}
    log.info("News RSS: %d articoli da %d/%d feed", len(all_items),
             len(vive), len(NEWS_FEEDS))
    mute = [f["label"] for f in NEWS_FEEDS if f["label"] not in vive]
    if mute:
        log.warning("RSS senza articoli (%d/%d): %s",
                    len(mute), len(NEWS_FEEDS), ", ".join(mute))
    if not all_items:
        log.error("RSS: nessun articolo da nessun feed — il briefing girerà senza rassegna stampa.")
    return all_items


def build_user_prompt(user_data, screener_data, market, todo, previous, mode,
                      news: list[dict] | None = None, storico: dict | None = None):
    storico = storico or estrai_storico_proposte(previous)
    tier1 = screener_data.get("candidates", [])
    tier2 = screener_data.get("speculative_candidates", [])
    tier3 = screener_data.get("special_situations", [])
    filiere = screener_data.get("filiere_strategiche", {})
    ctx   = screener_data.get("market_context", {})

    # Top 40 per la rassegna stampa (di 500 analizzati), in formato MVF v3.0 sintetico
    # Al massimo UN titolo nordico (SE NO DK FI) in tutto il briefing: ritenuta
    # alla fonte 25-35% contro un 15% di convenzione che si recupera solo con
    # una domanda di rimborso, piu' la valuta. Il primo nordico per voto resta
    # fra i top 40; l'Income Lab puo' usare solo quello.
    # I voti di classi diverse hanno basi diverse (290, 365, 370) e copertura
    # diversa: nella classifica globale per voto stanno solo le azioni
    # ordinarie. Banche, assicurazioni, utility e REIT passano dal radar
    # settoriale, dove si confrontano fra pari.
    tier1_ordinati = sorted(
        (c for c in tier1 if (c.get("instrument_class") or "common") == "common"),
        key=lambda c: c.get("mvf_vote_100") or 0, reverse=True)
    tier1_top = costi.limita_nordici(
        tier1_ordinati, lambda c: c.get("ticker", ""), massimo=1,
        e_nordico=_e_nordico)[:40]
    nordico_ammesso = {c.get("ticker") for c in tier1_top if _e_nordico(c)}
    tier1_mvf = [_mvf_synthesis(c) for c in tier1_top]

    # Lista dedicata all'Income Lab.
    #
    # Prima la sezione pescava dagli stessi top 40 ordinati per voto MVF: un
    # ordinamento che cambia pochissimo da un giorno all'altro, quindi i nomi
    # erano gli stessi e nessuna regola anti-ripetizione avrebbe potuto farci
    # molto — non c'era altro fra cui scegliere. Questa lista ordina l'INTERO
    # Tier 1 per rendimento netto Italia e porta con se' il conteggio di
    # quante volte ogni nome e' gia' stato proposto, cosi' la novita' e'
    # leggibile a colpo d'occhio invece che da indovinare.
    gia_visti = dict(storico["gia_proposti"])
    in_portafoglio = {p.get("ticker", "").split(".")[0]
                      for p in user_data.get("positions", [])}
    income_pool = []
    scartati_em = []
    for c in tier1:
        ny = (c.get("net_yield") or {}).get("net_italy")
        if not ny or ny <= 0:
            continue
        tkr = c.get("ticker", "")
        if not _mercato_sviluppato(tkr):
            scartati_em.append(tkr)
            continue
        base = tkr.split(".")[0]
        att = costi.attrito(tkr, paese=_paese_candidato(c),
                            valuta=c.get("currency") or "")
        income_pool.append({
            "ticker": tkr,
            "nome": (c.get("name") or "")[:45],
            "settore": c.get("sector"),
            "rendimento_netto_italia_pct": round(float(ny) * 100, 2),
            "rendimento_netto_con_rimborso_pct": _pct(
                (c.get("net_yield") or {}).get("net_italy_refund")),
            "rendimento_lordo_pct": _pct((c.get("net_yield") or {}).get("gross_yield")),
            "ritenuta_trattenuta_pct": round(att["ritenuta_trattenuta"] * 100, 1),
            "ritenuta_convenzione_pct": round(att["ritenuta_convenzione"] * 100, 1),
            "valuta": att["valuta"],
            "penalita_attrito_pp": att["penalita_ordinamento_pp"],
            "nordico": att["nordico"],
            # Chiave di ordinamento: netto Italia meno la penalita' di valuta
            # e tasse d'acquisto. Non e' mostrata come rendimento.
            "_ordine": float(ny) - att["penalita_ordinamento_pp"] / 100.0,
            "voto_mvf_1000": c.get("mvf_vote_1000"),
            "iqi_100": (c.get("iqi_score") or {}).get("score"),
            "gate_attivi": (c.get("quality_gates") or {}).get("active", []),
            "caso_speciale": (c.get("net_yield") or {}).get("special_case"),
            "gia_proposto_giorni": gia_visti.get(base, 0),
            "gia_in_portafoglio": base in in_portafoglio,
        })
    # Ordine: prima i mai proposti, poi per rendimento netto. Cosi' la novita'
    # sta in cima e il modello non deve scorrere per trovarla.
    income_pool.sort(key=lambda r: (r["gia_proposto_giorni"] > 0, -r["_ordine"]))
    if not nordico_ammesso:
        primo = next((r["ticker"] for r in income_pool if r["nordico"]), None)
        nordico_ammesso = {primo} if primo else set()
    income_pool = costi.limita_nordici(
        income_pool, lambda r: r["ticker"], massimo=1, ammessi=nordico_ammesso,
        e_nordico=lambda r: r["nordico"])[:35]
    for r in income_pool:
        r.pop("_ordine", None)
    nuovi = sum(1 for r in income_pool if r["gia_proposto_giorni"] == 0)
    log.info("Income Lab: %d candidati con rendimento netto, di cui %d mai "
             "proposti negli ultimi %d briefing", len(income_pool), nuovi,
             storico["giorni_coperti"])
    if scartati_em:
        log.info("Income Lab: %d candidati esclusi perche' di mercati non "
                 "sviluppati (%s%s)", len(scartati_em),
                 ", ".join(scartati_em[:8]),
                 "..." if len(scartati_em) > 8 else "")

    # Radar settoriale: famiglie del giorno, ordinate per sconto e non per voto
    try:
        radar = radar_mod.costruisci(
            tier1, data_briefing(), gia_visti, in_portafoglio, nordico_ammesso)
        log.info("Radar settoriale: %s",
                 ", ".join(f"{f}={len(v)}" for f, v in radar["titoli"].items()))
    except Exception as e:
        # Una sezione in piu' non deve costare il briefing intero
        log.warning("Radar settoriale non costruito (%s: %s)", type(e).__name__, e)
        radar = {"famiglie": [], "etichette": {}, "titoli": {}}

    # Moat Watch: Wide da Morningstar (VanEck), Narrow dal test numerico
    try:
        watch = moat_watch_mod.costruisci(
            tier1, moat_store.carica(), data_briefing(), set(),
            percorso_stato=DOCS_DIR / "moat-state.json",
            nordico_ammesso=nordico_ammesso)
        # titoli in portafoglio: segnalati dentro le righe, non esclusi
        for blocco in ("ingressi_recenti", "uscite_per_moat", "uscite_per_prezzo",
                       "scontati_confermati_da_mvf", "scontati_ma_mvf_non_conferma"):
            for r in watch["wide"][blocco]:
                r["in_portafoglio"] = r["ticker"] in in_portafoglio
        for r in watch["narrow_numerico"]["elenco"]:
            r["in_portafoglio"] = r["ticker"] in in_portafoglio
        log.info("Moat Watch: %d Wide noti, %d ingressi, %d uscite per moat, "
                 "%d Narrow numerici", watch["wide"]["titoli_wide_noti"],
                 len(watch["wide"]["ingressi_recenti"]),
                 len(watch["wide"]["uscite_per_moat"]),
                 len(watch["narrow_numerico"]["elenco"]))
    except Exception as e:
        log.warning("Moat Watch non costruito (%s: %s)", type(e).__name__, e)
        watch = {}

    # Segnali d'occasione: triage con le regole MVF v5.1.5 (occasioni.py)
    try:
        segnali = occasioni_mod.costruisci(
            tier1, ctx, gia_visti, in_portafoglio, nordico_ammesso,
            mercato_ammesso=_mercato_sviluppato)
        log.info("Segnali d'occasione (MVF %s): regime %s, %s",
                 segnali["versione_mvf"], segnali["regime_mercato"]["stato"],
                 ", ".join(f"{t}={v['candidati_totali']}"
                           for t, v in segnali["tesi"].items()))
    except Exception as e:
        log.warning("Segnali d'occasione non costruiti (%s: %s)", type(e).__name__, e)
        segnali = {}

    # Lookup Tier 1 per ticker symbol (per cross-reference filiere ↔ MVF)
    tier1_lookup: dict = {}
    for c in tier1:
        tkr = c.get("ticker", "")
        tier1_lookup[tkr] = c
        base = tkr.split(".")[0] if "." in tkr else tkr
        tier1_lookup[base] = c

    # Filiere: top 8 per filiera — MVF data dove disponibile, TV data altrimenti
    filiere_section = ""
    if filiere:
        fil_blocks = []
        for fname, candidates in filiere.items():
            if not candidates:
                continue
            top_per_fil = candidates[:8]
            fil_blocks.append(f"  {fname.upper()} ({len(candidates)} totali, top 8 mostrati):")
            for cand in top_per_fil:
                tv_tkr = cand.get("tv_ticker", "")
                if costi.paese_da_tv(tv_tkr):
                    continue   # nordici: vedi tetto di un solo titolo sopra
                # Extract base symbol: "NASDAQ:NVDA" → "NVDA", "LSE:SHEL" → "SHEL"
                base_sym = tv_tkr.split(":")[1] if ":" in tv_tkr else tv_tkr
                base_sym2 = base_sym.split(".")[0]
                t1 = tier1_lookup.get(base_sym) or tier1_lookup.get(base_sym2)
                if t1 and t1.get("mvf_vote_100"):
                    mvf = _mvf_synthesis(t1)
                    fil_blocks.append(
                        f"    - {tv_tkr} | {cand.get('name','')[:40]} | "
                        f"[MVF] voto={mvf['voto_mvf_100']}/100 | "
                        f"V.intrinseco={mvf['valore_intrinseco']} | "
                        f"prezzo_ideale={mvf['prezzo_ideale_acquisto']} | "
                        f"PE={cand.get('pe', 'n/a')} | DY={(cand.get('div_yield') or 0)*100:.1f}%"
                    )
                else:
                    price = cand.get("price") or 0
                    pt = cand.get("price_target") or 0
                    upside_str = (
                        f" | upside_analisti={((pt - price) / price * 100):.0f}%"
                        if pt > 0 and price > 0 else ""
                    )
                    fil_blocks.append(
                        f"    - {tv_tkr} | {cand.get('name','')[:40]} | "
                        f"[TV] mcap=${cand.get('market_cap', 0)/1e9:.1f}B | "
                        f"PE={cand.get('pe', 'n/a')} | DY={(cand.get('div_yield') or 0)*100:.1f}% | "
                        f"relvol={cand.get('rel_vol', 1):.1f}{upside_str}"
                    )
        filiere_section = "FILIERE STRATEGICHE (screener dedicato per settori cruciali):\n" + "\n".join(fil_blocks)

    # Market context: leaders/laggards + macro summary
    ctx_section = ""
    if ctx:
        leaders  = ctx.get("sector_leaders_1m", [])
        laggards = ctx.get("sector_laggards_1m", [])
        vix      = ctx.get("vix")
        spread   = ctx.get("yield_curve_spread_10y2y")
        macro    = ctx.get("macro", {})
        regions  = ctx.get("regions", {})
        ctx_section = f"""
MARKET CONTEXT (ETF settoriali + regionali + macro):
Settori US leaders 1m: {leaders}
Settori US laggards 1m: {laggards}
VIX: {vix} | Yield curve 10y-2y: {spread}
Macro: {json.dumps({k: v.get("1m") for k, v in macro.items()}, default=str)}
Regioni 1m%: {json.dumps({k: v.get("1m") for k, v in regions.items()}, default=str)}
"""

    spec_section = ""
    if tier2:
        spec_section = f"""
TIER 2 — CATALYST / SPECULATIVE (small-cap, segnali attivi):
Menziona solo titoli con ≥3 segnali nella sezione "Radar Speculativo".
{json.dumps(tier2[:20], indent=2, default=str)[:5000]}
"""

    special_section = ""
    if tier3:
        special_section = f"""
TIER 3 — SPECIAL SITUATIONS (deep value PE/PB + fallen angels):
Deep value = PE 2-8 oppure P/B<0.8. Fallen angel = yield >6%.
Inserisci 2-3 nella sezione "Filiere strategiche" se il Piotroski ≥5.
{json.dumps(tier3[:15], indent=2, default=str)[:4000]}
"""

    news_section = ""
    if news:
        lines = []
        for item in news[:60]:  # cap a 60 articoli nel prompt
            pub = f" [{item['published'][:16]}]" if item.get("published") else ""
            summ = f" — {item['summary']}" if item.get("summary") else ""
            lines.append(f"  [{item['source']}]{pub} {item['title']}{summ}")
        news_section = "NEWS FRESCHE (RSS ultimi 36h, usa queste come base per le sezioni notizie):\n" + "\n".join(lines)

    gender = user_data.get("gender", "maschile")
    gender_note = f"GENERE NARRATIVA: {user_data['user'].upper()} è {'un uomo' if gender == 'maschile' else 'una donna'} — usa il genere {gender} in tutta la narrativa italiana.\n"

    return f"""Genera il briefing per {user_data['user'].upper()} in data {data_briefing()}.

{gender_note}MODE: {mode}
{ctx_section}
{news_section}

PORTAFOGLIO:
{json.dumps(user_data, indent=2, default=str)}

MARKET SNAPSHOT (real-time):
{json.dumps(market, indent=2)}

TIER 1 — TOP 40 CANDIDATI MVF v3.0 (di 500 analizzati a fondo).
Per ogni titolo hai SOLO i 5 indicatori sintetici (per scelta dell'utente):
1) Voto finale MVF /100  2) Valore intrinseco (media ponderata 5 modelli)
3) Valore relativo (multipli)  4) Dividendi  5) Prezzo ideale di acquisto + MoS

REGOLA OUTPUT: nella rassegna stampa cita SOLO questi 5 valori per titolo
(non l'intera analisi MVF). Tutti gli altri dati MVF non vengono mostrati al
lettore — il calcolo è stato fatto, ma l'output è volutamente compatto.

{json.dumps(tier1_mvf, indent=2, default=str)[:15000]}
RADAR SETTORIALE DI OGGI (sezione 3a) — famiglie: {", ".join(radar["etichette"].values())}.
Ordinati per SCONTO (upside sul valore intrinseco, distanza dai massimi a
52 settimane, IQI), non per voto: e' il posto dove cercare i mispricing dei
settori sotto pressione. `voto_parziale` = true significa che mancano metriche
(`metriche_omesse`) e il voto non e' confrontabile con quello di altre classi:
dillo, e di' cosa va verificato sui documenti prima di agire.
{json.dumps(radar["titoli"], indent=1, ensure_ascii=False, default=str)[:12000]}
MOAT WATCH (sezione 3c) — vantaggi competitivi, ingressi e uscite.
WIDE = rating Morningstar vero (da VanEck), con P/FV = prezzo / fair value di
Morningstar alla data indicata. NARROW = SOLO test numerico, non Morningstar.
{json.dumps(_watch_compatto(watch), indent=1, ensure_ascii=False, default=str)[:14000]}
SEGNALI D'OCCASIONE (sezione 3, apertura) — triage con le regole MVF v5.1.5.
NON e' un'analisi completa: dice quali titoli meritano l'analisi MVF
completa, perche' (`perche`) e cosa va verificato (`da_verificare`). Il
verdetto e' sempre "DA APPROFONDIRE": mai scrivere "compra" su questa base.
`regime_mercato` e' un'euristica del briefing (VIX e sconto mediano dai
massimi), non un indicatore MVF. Gia' esclusi: gate, astensioni, red flag
critici, IQI < 30, fair value non credibili, titoli in portafoglio.
{json.dumps(segnali, indent=1, ensure_ascii=False, default=str)[:14000]}
{spec_section}{special_section}
{filiere_section}

TODO DEL GIORNO:
{todo[:3000]}

BRIEFING PRECEDENTI ({len(previous)} disponibili): {", ".join(p['date'] for p in previous[:14])}

GIA' PROPOSTO DI RECENTE — su {storico['giorni_coperti']} briefing.
Numero di giorni in cui ogni titolo e' comparso nelle sezioni Occasioni,
Special Situations e Income Lab. Questo e' il metro della ripetitivita':
un titolo a 12/14 e' un titolo che il lettore ha gia' letto dodici volte.
{json.dumps(dict(storico['gia_proposti']), indent=1, ensure_ascii=False)}

CANDIDATI PER L'INCOME LAB (sezione 3b) — tutto il Tier 1 che paga una
cedola, ordinato mettendo in cima i MAI PROPOSTI e poi per rendimento netto
Italia. `gia_proposto_giorni` = 0 significa nome nuovo: parti da questi.
`gia_in_portafoglio` = true significa che l'utente lo possiede gia' e NON e'
un'idea nuova. Se un titolo ha `gate_attivi` non vuoto e' NO-BUY: non
proporlo come occasione di rendita per quanto alto sia il rendimento.
{json.dumps(income_pool, indent=1, ensure_ascii=False, default=str)[:9000]}

VERDETTI CHE HAI GIA' DATO sulle posizioni (i piu' recenti):
Servono per il delta: non ripetere lo stesso verdetto con le stesse parole.
Se un verdetto qui sotto era "Hold" e da allora non e' cambiato nulla,
NON riscriverlo — approfondisci un aspetto diverso o alza/abbassa il
livello di convinzione dicendo perche'.
{json.dumps(storico['verdetti_posizioni'][:40], indent=1, ensure_ascii=False)}

Produci markdown strutturato secondo le specifiche del system prompt.
Per la sezione "Occasioni in filiere strategiche e colli di bottiglia":
- Usa i candidati delle filiere strategiche sopra
- Identifica per ciascuna filiera 2-3 titoli più interessanti
- Spiega il "perché" della filiera (bottleneck, scarsità, posizionamento)
- Riporta multipli e momentum dei candidati

Usa il market context per contestualizzare (es. "in un mercato dove XLE +12% YTD...").
"""


def call_claude(system: str, user: str, dry_run: bool = False) -> str:
    if dry_run:
        log.info("DRY RUN: skip Claude API call")
        return (
            "# DRY RUN OUTPUT\n\n"
            f"System prompt: {len(system)} chars (~{len(system)//4} tokens)\n"
            f"User prompt: {len(user)} chars (~{len(user)//4} tokens)\n\n"
            "## Cosa avrebbe fatto Claude\n\n"
            "Generato briefing markdown completo seguendo system_prompt.md "
            "con dati passati nel user prompt.\n\n"
            "Per esecuzione reale: rimuovi --dry-run e imposta ANTHROPIC_API_KEY.\n"
        )
    try:
        from anthropic import Anthropic
    except ImportError:
        log.error("anthropic non installata. pip install anthropic")
        sys.exit(1)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log.error("ANTHROPIC_API_KEY non impostata.")
        sys.exit(1)
    client = Anthropic()
    log.info("Step 4/6: chiamata API Claude %s (cache, streaming)...", CLAUDE_MODEL)
    with client.messages.stream(
        model=CLAUDE_MODEL,
        max_tokens=CLAUDE_MAX_TOKENS,
        system=[{
            "type": "text", "text": system,
            "cache_control": {"type": "ephemeral"},
        }],
        messages=[{"role": "user", "content": user}],
    ) as stream:
        response = stream.get_final_message()
    usage = response.usage
    cache_read = getattr(usage, "cache_read_input_tokens", 0)
    cache_create = getattr(usage, "cache_creation_input_tokens", 0)
    log.info("Token usage: input=%d (cache_read=%d, cache_create=%d), output=%d",
             usage.input_tokens, cache_read, cache_create, usage.output_tokens)
    # Stima costi Opus 4.6 (input $15, cache_create $18.75, cache_read $1.50, output $75 /MTok)
    cost = (usage.input_tokens * 15 + cache_create * 18.75 + cache_read * 1.50
            + usage.output_tokens * 75) / 1_000_000
    log.info("Costo stimato: $%.4f", cost)
    return response.content[0].text


_GIORNI_IT = ["Lunedì","Martedì","Mercoledì","Giovedì","Venerdì","Sabato","Domenica"]
_MESI_IT   = ["","Gennaio","Febbraio","Marzo","Aprile","Maggio","Giugno",
               "Luglio","Agosto","Settembre","Ottobre","Novembre","Dicembre"]

def _format_date_it(dt: datetime) -> str:
    return f"{_GIORNI_IT[dt.weekday()]} {dt.day} {_MESI_IT[dt.month]} {dt.year}"


# =============================================================================
# STEP 5 — RENDER HTML
# =============================================================================

_H2 = re.compile(r"<h2[^>]*>(.*?)</h2>", re.S | re.I)
_NUMERO_SEZIONE = re.compile(r"^\s*(\d+)([a-z]?)\s*[.)]\s*")


def _testo(html: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html))).strip()


def _anteprima(html: str, massimo: int = 120) -> str:
    """Una riga che dice cosa c'e' dentro una sezione chiusa: i suoi
    sottotitoli, o in mancanza l'inizio del primo paragrafo."""
    titoli = [_testo(t) for t in re.findall(r"<h3[^>]*>(.*?)</h3>", html, re.S | re.I)]
    titoli = [t for t in titoli if t]
    testo = " · ".join(titoli[:3]) if titoli else ""
    for tag in ("p", "li"):
        if testo:
            break
        m = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", html, re.S | re.I)
        testo = _testo(m.group(1)) if m else ""
    return testo if len(testo) <= massimo else testo[:massimo - 1].rstrip() + "…"


def struttura_sezioni(body_html: str) -> dict:
    """Divide il corpo del briefing nelle sue sezioni `## N. titolo`.

    Regole di lettura (scelte da Vale il 30 novembre 2026):
      - "In breve" e la sezione 3 con le sue sottosezioni (3a, 3b, 3c...,
        le occasioni) restano aperte e NON si possono chiudere;
      - tutte le altre (1-2, 4-9, long read, titoli senza numero) sono
        comprimibili e partono chiuse.
    La sezione 1 riceve anche la striscia dei mercati e la griglia del
    portafoglio, che prima stavano sopra tutto il resto.

    Il titolo resta un <h2> anche dentro il <summary>: lo storico delle
    proposte (`_sezione_dopo_titolo`) legge i briefing passati dai titoli.
    """
    body_html = (body_html.replace("<table>", '<div class="tbl"><table>')
                 .replace("</table>", "</table></div>"))
    trovati = list(_H2.finditer(body_html))
    preambolo = body_html[:trovati[0].start()] if trovati else body_html
    # Il titolo "# Proxima Daily — Buongiorno X" e la riga data · utente ·
    # modalita' ripetono la testata.
    preambolo = re.sub(r"<h1[^>]*>.*?</h1>", "", preambolo, count=1, flags=re.S | re.I)
    preambolo = re.sub(r"^\s*<p>\s*<strong>[^<]*·[^<]*</strong>\s*</p>", "",
                       preambolo, count=1, flags=re.S)
    sezioni = []
    for i, m in enumerate(trovati):
        fine = trovati[i + 1].start() if i + 1 < len(trovati) else len(body_html)
        # il `---` che chiude una sezione nel markdown: la card fa gia' da confine
        contenuto = re.sub(r"(\s*<hr\s*/?>\s*)+$", "", body_html[m.end():fine])
        titolo = _testo(m.group(1))
        num = _NUMERO_SEZIONE.match(titolo)
        numero = (num.group(1) + num.group(2)) if num else ""
        titolo_pulito = titolo[num.end():] if num else titolo
        if titolo.lower().startswith("in breve"):
            tipo = "breve"
        elif num and num.group(1) == "3":
            tipo = "fissa"
        else:
            tipo = "comprimibile"
        sezioni.append({
            "id": f"sez-{numero or i}",
            "numero": numero,
            "titolo": titolo_pulito or titolo,
            "tipo": tipo,
            "mercati": bool(num and numero == "1"),
            "anteprima": _anteprima(contenuto) if tipo == "comprimibile" else "",
            "html": contenuto,
        })
    return {"preambolo": preambolo.strip(), "sezioni": sezioni,
            "mercati_in_sezione": any(s["mercati"] for s in sezioni)}


def render_html(markdown_briefing: str, user: str, mode: str,
                market_data: dict | None = None,
                user_data: dict | None = None) -> Path:
    log.info("Step 5/6: render HTML...")
    DEFAULT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    date_tag = data_briefing()
    md_path = DEFAULT_OUTPUT_DIR / f"{date_tag}-{user}.md"
    md_path.write_text(markdown_briefing, encoding="utf-8")

    try:
        from jinja2 import Template
        import markdown as md_lib
    except ImportError:
        log.warning("jinja2/markdown non installati, salvo solo markdown")
        return md_path
    if not TEMPLATE_PATH.exists():
        log.warning("Template HTML non trovato, salvo solo markdown")
        return md_path

    body_html = md_lib.markdown(
        markdown_briefing,
        extensions=["tables", "fenced_code", "nl2br", "sane_lists"],
    )
    template = Template(TEMPLATE_PATH.read_text())
    struttura = struttura_sezioni(body_html)
    html = template.render(
        title=f"Proxima Daily — {user.title()}",
        date=_format_date_it(giorno_briefing()),
        user=user, mode=mode, body=body_html,
        preambolo=struttura["preambolo"], sezioni=struttura["sezioni"],
        mercati_in_sezione=struttura["mercati_in_sezione"],
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
        market=market_data or {},
        portfolio=user_data or {},
    )
    out = DEFAULT_OUTPUT_DIR / f"{date_tag}-{user}.html"
    out.write_text(html, encoding="utf-8")
    log.info("HTML salvato: %s", out)
    return out


# =============================================================================
# STEP 6 — DELIVERY
# =============================================================================

def deliver(output_path: Path, user: str):
    log.info("Step 6/6: delivery → %s", output_path)
    # Skip browser open su CI (GitHub Actions): runner headless, può hangare
    if not (os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS")):
        try:
            webbrowser.open(f"file://{output_path.absolute()}")
        except Exception:
            pass
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    tg_chat = os.environ.get("TELEGRAM_CHAT_ID")
    if tg_token and tg_chat:
        try:
            date_label = giorno_briefing().strftime("%d/%m/%Y")
            # Invia il file HTML vero (non solo testo) — apribile su iPad/mobile
            with open(output_path, "rb") as f:
                _requests.post(
                    f"https://api.telegram.org/bot{tg_token}/sendDocument",
                    data={"chat_id": tg_chat,
                          "caption": f"Proxima Daily — {user.title()} {date_label}"},
                    files={"document": (output_path.name, f, "text/html")},
                    timeout=30,
                )
            log.info("File HTML inviato via Telegram")
        except Exception as e:
            log.warning("Telegram fallito: %s", e)



# =============================================================================
# MAIN
# =============================================================================

def main():
    p = argparse.ArgumentParser(description="Proxima Briefing Pipeline")
    p.add_argument("--user", default=None, choices=["alex", "vale", "diana"])
    p.add_argument("--mode",
                   choices=["auto", "daily", "weekend", "lunedì", "catchup", "festivo", "onboarding"],
                   default="auto")
    p.add_argument("--region", default="DM", choices=["DM", "US", "EU", "ASIA", "GLOBAL"])
    p.add_argument("--skip-screener", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--test-snapshot", action="store_true",
                   help="Debug: stampa market snapshot e termina")
    args = p.parse_args()

    if args.test_snapshot:
        snap = fetch_market_snapshot()
        print(json.dumps(snap, indent=2))
        return

    if not args.user:
        p.error("--user è obbligatorio (eccetto --test-snapshot)")

    log.info("=== Proxima Briefing Pipeline ===")
    log.info("User: %s | Mode: %s | Region: %s", args.user, args.mode, args.region)

    # I prezzi del portafoglio si prendono PRIMA dello screener, non dopo.
    # Lo screener macina ~600 titoli e satura la sessione yfinance: quando
    # toccava al portafoglio il crumb era già invalidato e Alex usciva con
    # "0/23 posizioni" arricchite — cioè la griglia che apre il briefing,
    # la prima cosa che vede, senza prezzi né P&L. Vale invece i prezzi li
    # otteneva, perché gira dopo con la cache screener e sessione fresca:
    # è stato quel contrasto a identificare la causa.
    user_data = load_portfolio(args.user)
    log.info("Portfolio %s: %d posizioni, cash=%.0f, pac=%.0f",
             args.user, len(user_data["positions"]),
             user_data["cash"], user_data["pac_monthly"])
    if not args.dry_run:
        user_data = enrich_portfolio_prices(user_data)

    screener_data = {"candidates": []}
    if not args.skip_screener and not args.dry_run:
        sp = run_screener(region=args.region, strategy="all")
        if sp:
            screener_data = json.loads(sp.read_text())
    elif args.skip_screener:
        date_tag = data_briefing()
        existing = SCREENER_OUTPUT_DIR / f"screener_{date_tag}.json"
        if existing.exists():
            screener_data = json.loads(existing.read_text())
            log.info("Riuso screener output esistente: %s", existing)
            assemblato = screener_data.get("assemblato_da")
            if assemblato is not None:
                log.info("Screener assemblato dalle fasi: %s",
                         ", ".join(assemblato) or "nessuna")
        else:
            # Con --skip-screener il file lo produce la fase di assemblaggio.
            # Se non c'e', proseguire in silenzio significa pubblicare un
            # briefing con zero proposte senza che nessuno se ne accorga:
            # il run risulterebbe riuscito. Meglio dirlo forte.
            log.error("--skip-screener ma %s non esiste: il briefing uscira' "
                      "SENZA proposte. Controllare la fase di assemblaggio.",
                      existing)
    elif args.dry_run:
        log.info("DRY RUN: skip screener")

    todo = load_todo()
    previous = load_previous_briefings(args.user)
    mode = args.mode if args.mode != "auto" else detect_mode_auto(previous)
    log.info("Modalità: %s", mode)

    # Market snapshot: primary = dati già fetchati dallo screener (evita rate-limit)
    market = {}
    if not args.dry_run:
        ctx = screener_data.get("market_context", {})
        if ctx.get("macro"):
            market = _market_from_context(ctx)
            valid_ctx = sum(1 for v in market.values() if v.get("value"))
            log.info("Market snapshot da context screener: %d/6 indici", valid_ctx)
        # Fallback live fetch per indici mancanti
        missing = [k for k, v in market.items() if not v.get("value")]
        if not market or len(missing) > 2:
            log.info("Fallback: fetch live market snapshot (context ha %d/6 indici)", len(market) - len(missing))
            live = fetch_market_snapshot()
            for k, v in live.items():
                if k not in market or not market[k].get("value"):
                    market[k] = v
        valid = sum(1 for v in market.values() if v.get("value"))
        log.info("Market snapshot finale: %d/6 indici validi", valid)

    news = fetch_news_rss() if not args.dry_run else []

    system = build_system_prompt()
    user_prompt = build_user_prompt(user_data, screener_data, market, todo, previous, mode, news=news)
    log.info("Prompt — system: %d chars, user: %d chars",
             len(system), len(user_prompt))

    briefing_md = call_claude(system, user_prompt, dry_run=args.dry_run)
    if not briefing_md:
        log.error("Briefing vuoto. Esco.")
        sys.exit(1)

    html_path = render_html(briefing_md, args.user, mode,
                            market_data=market, user_data=user_data)
    if html_path and not args.dry_run:
        deliver(html_path, args.user)

    log.info("=== FATTO ===")
    log.info("Output: %s", html_path)


if __name__ == "__main__":
    main()
