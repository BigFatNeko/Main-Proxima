#!/usr/bin/env python3
"""
===============================================================================
MVF v3.0 — STOCK SCREENER (v2 — fully automated, zero file inputs)
===============================================================================

Costruisce l'universo AUTOMATICAMENTE via TradingView (60+ mercati globali).
Applica i criteri polarizzanti del prompt MVF v3.0.
Output JSON pronto per essere consumato da briefing.py.

NESSUN FILE DI INPUT RICHIESTO.

USO:
    python screener.py --region GLOBAL --strategy all --top 30
    python screener.py --region EU --strategy income
    python screener.py --region ASIA --strategy quality

DIPENDENZE:
    pip install -r requirements.txt   (TradingView: client interno tv_query.py)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import threading
import traceback
import time
import warnings
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Any

import pandas as pd
import numpy as np
import yfinance as yf

warnings.filterwarnings("ignore")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("mvf_screener")

# Client interno (tv_query.py): il pacchetto tradingview-screener e' sparito
# da PyPI a dicembre 2026.
try:
    try:
        from .tv_query import Query, Column
    except ImportError:
        from tv_query import Query, Column
    TV_OK = True
except ImportError:
    TV_OK = False
    log.warning("tv_query non importabile: universo TradingView non disponibile")

# MVF v4.1 — modulo valutazione finanziaria
try:
    from . import mvf_valuation as mvf
    from . import filiere_screener as filiere_mod
    from . import costi_italia as costi
    from . import universo as universo_mod
    from . import mvf_bande as mb
    from . import mvf_metriche as mvm
    from . import moat as moat_mod
except ImportError:
    import mvf_valuation as mvf
    import filiere_screener as filiere_mod
    import costi_italia as costi
    import universo as universo_mod
    import mvf_bande as mb
    import mvf_metriche as mvm
    import moat as moat_mod

# SEC EDGAR — controllo incrociato dei fondamentali (MVF Sez. 6-bis).
# Opzionale: senza il modulo il pipeline resta sui dati yfinance con tag [V].
try:
    try:
        from . import edgar_client as edgar
    except ImportError:
        import edgar_client as edgar
    EDGAR_OK = True
except ImportError:
    edgar = None
    EDGAR_OK = False
    log.debug("edgar_client non disponibile: cross-check disattivato")

try:
    from finvizfinance.screener.overview import Overview as FinvizOverview
    FINVIZ_OK = True
except ImportError:
    FINVIZ_OK = False


# =============================================================================
# SEZIONE 1 — CONFIGURAZIONE
# =============================================================================

CONFIG: dict[str, Any] = {
    "min_market_cap_million": 300,   # abbassato da 500 → include small-cap 300M+
    "min_price_usd": 0.50,           # abbassato da 1.0 → cattura azioni < 1$ in EM
    "data_years": 5,
    "wacc_proxies": {
        "US": 0.085, "EU_core": 0.075, "IT": 0.090, "ES": 0.082,
        "UK": 0.085, "JP": 0.060, "EM": 0.105,
    },
    "rf_floor": 0.025,
    "g_terminal_max": 0.02,
    "g_perpetua_max": 0.04,
}

TV_MARKETS = {
    "US": ["america"],
    "EU": ["italy", "germany", "france", "spain", "netherlands",
           "switzerland", "uk", "sweden", "denmark", "norway",
           "finland", "belgium", "ireland", "austria", "portugal",
           "poland", "turkey", "greece", "hungary", "czech"],
    "ASIA": ["japan", "china", "hongkong", "korea", "india",
             "singapore", "taiwan", "australia", "indonesia",
             "malaysia", "thailand", "vietnam", "philippines", "newzealand"],
    "LATAM": ["brazil", "mexico", "chile", "colombia", "argentina"],
    "AFRICA_ME": ["rsa", "ksa", "israel", "uae"],
}
# Mercati sviluppati: l'universo di default. Lista e motivazioni in universo.py.
TV_MARKETS["DM"] = list(universo_mod.TV_MERCATI_DM)
TV_MARKETS["GLOBAL"] = (TV_MARKETS["US"] + TV_MARKETS["EU"] + TV_MARKETS["ASIA"]
                        + TV_MARKETS["LATAM"] + TV_MARKETS["AFRICA_ME"])

# TradingView exchange prefix → yfinance suffix
#
# I prefissi qui sotto sono quelli che TradingView emette davvero, verificati
# interrogando ogni mercato. Diversi valori storici non sono mai comparsi in
# una risposta TV (BIT per Milano, TYO per Tokyo, WSE per Varsavia, BVMF per
# San Paolo...): tv_to_yf_ticker() li scartava con return None e l'intero
# mercato spariva senza un solo messaggio di log.
TV_TO_YF_SUFFIX = {
    # --- Nord America ---
    "NYSE": "", "NASDAQ": "", "AMEX": "", "CBOE": "",
    # --- Euronext: un solo prefisso per cinque paesi. Il suffisso corretto
    #     dipende dal mercato interrogato → TV_MARKET_SUFFIX_OVERRIDE. ---
    "EURONEXT": ".PA",
    # --- Europa ---
    "MIL": ".MI",       # Borsa Italiana (TV emette MIL, non BIT)
    "XETR": ".DE", "FWB": ".F",
    "LSE": ".L",
    "BME": ".MC",
    "SIX": ".SW", "BX": ".SW", "EBS": ".SW", "SWX": ".SW",
    # Canada: TV emette TSX/NEO/TSXV/CSE (verificato interrogando 'canada')
    "TSX": ".TO", "TSXV": ".V", "NEO": ".NE", "CSE": ".CN",
    "OMXSTO": ".ST", "OMXCOP": ".CO", "OMXHEX": ".HE", "OSL": ".OL",
    "VIE": ".VI",       # Vienna (TV emette VIE, non WBO)
    "GPW": ".WA",       # Varsavia (TV emette GPW, non WSE)
    "BET": ".BD",       # Budapest (TV emette BET, non BUX)
    "PSECZ": ".PR",     # Praga (TV emette PSECZ, non PSE_CZ)
    "ATHEX": ".AT",     # Atene
    "BIST": ".IS",      # Istanbul
    # --- Asia-Pacifico ---
    "TSE": ".T",        # Tokyo (TV emette TSE, non TYO)
    "HKEX": ".HK",
    "KRX": ".KS",
    "NSE": ".NS", "BSE": ".BO",
    "SSE": ".SS", "SZSE": ".SZ",
    "SGX": ".SI",
    "TWSE": ".TW", "TPEX": ".TWO",   # Taiwan: assenti in precedenza
    "ASX": ".AX", "NZX": ".NZ",
    "IDX": ".JK",
    "SET": ".BK",       # Bangkok
    "HOSE": ".VN", "HNX": ".HN",
    # MYX (Kuala Lumpur) è in TV_SKIP_PREFIXES: vedi la nota lì sotto.
    "PSE": ".PS",       # Filippine (era ".PSE", suffisso inesistente)
    # --- America Latina ---
    "BMFBOVESPA": ".SA",  # San Paolo (TV emette BMFBOVESPA, non BVMF)
    "BMV": ".MX", "BIVA": ".MX",
    "BCS": ".SN",       # Santiago del Cile (era ".BA" = Buenos Aires)
    "BCBA": ".BA",      # Buenos Aires (TV emette BCBA)
    "BVC": ".CL",       # Bogotà (TV emette BVC, non COLCAP)
    "BVL": ".LM",       # Lima
    # --- Africa / Medio Oriente ---
    "JSE": ".JO",       # Johannesburg
    "TADAWUL": ".SR",   # Riyadh
    "TASE": ".TA",      # Tel Aviv
}

# Azioni privilegiate su Yahoo: BAC-PK, JPM-PD, ORCL-PD. MVF v4.1 le
# riconosce ma non le vota in fase di screening, quindi nei bucket del
# Tier 3 occuperebbero budget senza poter diventare candidati.
_PREFERRED_RE = re.compile(r"-P[A-Z]?$")


# Venue senza copertura yfinance utilizzabile: scartati di proposito, non per
# mappa mancante. Ogni voce è stata verificata interrogando Yahoo.
#
#   OTC, EUROTLX          obbligazioni, certificati, ADR minori
#   LSIN                  linee internazionali su LSE, strumenti diversi
#   UPCOM                 mercato OTC vietnamita
#   DFM, ADX              Emirati: Yahoo non li copre sotto alcun suffisso.
#                         Verificato: IHC.AD, IHC.AE, IHC.AB, ALDAR.AD → 404.
#                         Il ".DU" un tempo usato per Dubai è Düsseldorf.
#   MYX                   Kuala Lumpur: TradingView emette le sigle (KPJ,
#                         AMBANK, MAYBANK), Yahoo conosce solo i codici
#                         numerici (5878.KL, 1015.KL, 1155.KL). Non c'è
#                         conversione possibile senza una tabella di
#                         corrispondenza da mantenere a mano.
#   piazze regionali DE   GETTEX, TRADEGATE, SWB, MUN, DUS, HAM, HAN, LS, LSX
#                         emettono codici WKN, non ticker: A0M4W0, 871784.
#                         Riportarli su ".DE" produceva simboli inesistenti
#                         (A0M4W0.DE → 404, mentre SAP.DE risponde).
#                         Restano XETR e FWB, che emettono ticker veri.
TV_SKIP_PREFIXES = {
    "OTC", "EUROTLX", "LSIN", "UPCOM",
    "DFM", "ADX", "MYX",
    "GETTEX", "TRADEGATE", "SWB", "MUN", "DUS", "HAM", "HAN", "LS", "LSX",
}

# EURONEXT usa lo stesso prefisso per cinque paesi. Senza questa tabella un
# titolo belga diventava NOS.PA e yfinance rispondeva 404: nei log di
# produzione si vedono decine di .PA inesistenti (UMI.PA, WDP.PA, VPK.PA).
TV_MARKET_SUFFIX_OVERRIDE = {
    ("EURONEXT", "france"):      ".PA",
    ("EURONEXT", "netherlands"): ".AS",
    ("EURONEXT", "belgium"):     ".BR",
    ("EURONEXT", "portugal"):    ".LS",
    ("EURONEXT", "ireland"):     ".IR",
}

SPECIAL_SECTORS = {
    "Financial Services": "bank_or_insurance",
    "Real Estate": "reit",
    "Utilities": "utility",
    "Energy": "cyclical",
    "Basic Materials": "cyclical",
    "Healthcare": "pharma_or_biotech",
}

# Tier 2 — Speculative / Catalyst universe
SPEC_MIN_MCAP_M = 5        # $5M minimum (includes micro/nano-cap)
SPEC_MAX_MCAP_M = 500      # $500M maximum (small-cap ceiling)
SPEC_MIN_PRICE  = 0.10     # penny stock floor
SPEC_MAX_TV_PER_CHUNK = 300   # TV rows per chunk for speculative query

FILIERE_STRATEGIC: dict[str, str] = {
    "Semiconductors": "chip",
    "Semiconductor Equipment & Materials": "chip",
    "Electronic Components": "chip",
    "Oil & Gas Integrated": "energia",
    "Oil & Gas E&P": "energia",
    "Oil & Gas Midstream": "energia",
    "Oil & Gas Refining & Marketing": "energia",
    "Oil & Gas Equipment & Services": "energia",
    "Uranium": "uranio",
    "Aerospace & Defense": "difesa",
    "Waste Management": "gestione_rifiuti",
    "Environmental & Waste Services": "gestione_rifiuti",
    "Pollution & Treatment Controls": "gestione_rifiuti",
    "Food Distribution": "consumer_staples",
    "Packaged Foods": "consumer_staples",
    "Household & Personal Products": "consumer_staples",
    "Beverages—Non-Alcoholic": "consumer_staples",
    "Tobacco": "consumer_staples",
    "Industrial Metals & Mining": "rare_earth_metalli",
    "Other Precious Metals & Mining": "rare_earth_metalli",
    "Specialty Chemicals": "rare_earth_metalli",
    "Copper": "rare_earth_metalli",
    "Lithium & Battery Tech": "batterie_litio",
    "Auto Parts": "batterie_litio",
    "Electrical Equipment & Parts": "batterie_litio",
    "Industrial Distribution": "helium_gas_industriali",
}

# ETF per Market Context Layer (settori US + regioni globali + macro)
SECTOR_ETFS: dict[str, str] = {
    "US_Tech": "XLK", "US_Energy": "XLE", "US_Finance": "XLF",
    "US_Healthcare": "XLV", "US_Industrial": "XLI", "US_ConsStaples": "XLP",
    "US_ConsDisc": "XLY", "US_CommSvc": "XLC", "US_RealEstate": "XLRE",
    "US_Utilities": "XLU", "US_Materials": "XLB",
}
REGIONAL_ETFS: dict[str, str] = {
    "EuroStoxx": "FEZ", "UK": "EWU", "Germany": "EWG", "Italy": "EWI",
    "Japan": "EWJ", "China": "FXI", "India": "INDA", "Korea": "EWY",
    "EM_Broad": "VWO", "Brazil": "EWZ", "Australia": "EWA",
    "LatAm": "ILF", "EMEA": "EEMEA",
}
MACRO_INDICATORS: dict[str, str] = {
    "10Y_UST": "^TNX", "2Y_UST": "^IRX", "VIX": "^VIX",
    "Gold": "GC=F", "Oil_Brent": "BZ=F", "Dollar_Index": "DX-Y.NYB",
    "Copper": "HG=F", "IG_Credit": "LQD",
    # Indici principali per strip mercato nel briefing
    "SP500": "^GSPC", "FTSE_MIB": "FTSEMIB.MI", "Nikkei": "^N225", "EURUSD": "EURUSD=X",
}

# Tier 2 — Speculative / Catalyst universe
SPEC_MIN_MCAP_M = 5
SPEC_MAX_MCAP_M = 500
SPEC_MIN_PRICE  = 0.10
SPEC_MAX_TV_PER_CHUNK = 600   # alzato da 300 → più copertura small-cap


# =============================================================================
# SEZIONE 2 — DATA CLASSES
# =============================================================================

@dataclass
class HardFilters:
    altman_z_below_1_23: bool = False
    fcf_negative_3y: bool = False
    debt_equity_above_3: bool = False
    net_margin_neg_2_of_3: bool = False
    goodwill_over_50_pct_equity: bool = False
    sbc_over_8_pct_revenue: bool = False


@dataclass
class SoftFilters:
    altman_z_grey_zone: bool = False
    fcf_negative_1_of_3: bool = False
    payout_above_100: bool = False
    revenue_decline_2y: bool = False
    roe_below_capm_r: bool = False
    accruals_above_0_10: bool = False
    ccr_below_0_5: bool = False
    share_dilution_above_3_pct: bool = False
    tax_rate_volatile_below_10: bool = False


@dataclass
class IntrinsicMetrics:
    gross_margin: Optional[float] = None
    ebitda_margin: Optional[float] = None
    operating_margin: Optional[float] = None
    net_margin: Optional[float] = None
    fcf_margin: Optional[float] = None
    roic: Optional[float] = None
    roe: Optional[float] = None
    roa: Optional[float] = None
    debt_to_equity: Optional[float] = None
    debt_to_assets: Optional[float] = None
    altman_z: Optional[float] = None
    sbc_revenue: Optional[float] = None
    capex_revenue: Optional[float] = None
    capex_da: Optional[float] = None
    rd_revenue: Optional[float] = None
    dividend_yield: Optional[float] = None
    payout_ratio: Optional[float] = None
    dividend_growth_5y: Optional[float] = None
    buyback_yield: Optional[float] = None
    price_cagr_5y: Optional[float] = None
    tax_rate: Optional[float] = None
    accruals_ratio: Optional[float] = None
    cash_conversion_ratio: Optional[float] = None
    # Valuation multiples (nuovi — per confronto inter-mercato)
    ev_ebitda: Optional[float] = None      # EV/EBITDA: <8 eccellente, >20 caro
    fcf_yield: Optional[float] = None      # FCF/Market cap: >8% forte
    pb_ratio: Optional[float] = None       # Price/Book: <1 sotto book
    ps_ratio: Optional[float] = None       # Price/Sales: <1 value, >5 caro


@dataclass
class Candidate:
    ticker: str
    name: str
    sector: str
    industry: str
    market: str
    currency: str
    price: Optional[float]
    market_cap_million: Optional[float]
    pe_ratio: Optional[float]
    metrics: IntrinsicMetrics = field(default_factory=IntrinsicMetrics)
    hard_filters: HardFilters = field(default_factory=HardFilters)
    soft_filters: SoftFilters = field(default_factory=SoftFilters)
    strategy_tags: list[str] = field(default_factory=list)
    composite_score: Optional[float] = None
    notes: list[str] = field(default_factory=list)
    piotroski_f: Optional[int] = None
    piotroski_factors: list[str] = field(default_factory=list)
    moat_score: Optional[float] = None
    moat_signals: list[str] = field(default_factory=list)
    dcf_upside_pct: Optional[float] = None
    filiera_tag: Optional[str] = None
    earnings_acceleration: Optional[float] = None
    # MVF v4.1 — valutazione completa
    instrument_class: str = "common"        # STEP 0 routing (Sez. 2)
    mvf_scoring: Optional[dict] = None      # motore a bande v4.5.1: copertura, omesse, dettaglio
    instrument_base: int = 280
    mvf_vote_1000: Optional[float] = None   # voto su base per classe, /1000
    mvf_vote_100: Optional[float] = None    # compat v3.0: voto/10
    mvf_engine_note: str = ""               # motivo se il motore non e' disponibile
    mvf_valuation: Optional[dict] = None
    mvf_red_flags: Optional[dict] = None
    quality_gates: Optional[dict] = None    # G1-G6 (Sez. 8-bis)
    iqi_score: Optional[dict] = None        # IQI -> guida il MoS (Sez. 7)
    mvf_iqi_reconciliation: Optional[dict] = None
    net_yield: Optional[dict] = None        # netto HOME vs ITALIA (Sez. 7)
    edgar_cross_check: Optional[dict] = None  # riscontro XBRL (Sez. 6-bis)
    confidence_score: Optional[dict] = None
    variation_5y: Optional[dict] = None
    sector_median_pe: Optional[float] = None
    # Display fields per briefing (sintesi)
    intrinsic_value: Optional[float] = None
    relative_value_summary: Optional[dict] = None
    ideal_purchase_price_mos: Optional[float] = None
    margin_of_safety_pct: Optional[float] = None
    # Solidita' per il bilancio fortezza della MVF v5.1.5 (occasioni.py):
    # debito netto, debito netto/EBITDA, copertura EBIT/interessi.
    solidita: Optional[dict] = None

    @property
    def passes_hard_filters(self) -> bool:
        return not any(asdict(self.hard_filters).values())

    @property
    def warning_count(self) -> int:
        return sum(asdict(self.soft_filters).values())


@dataclass
class CatalystSignals:
    volume_spike_3d: bool = False       # 3-day avg vol > 3× 30-day avg vol
    volume_spike_30d: bool = False      # 30-day avg vol > 2× 90-day avg vol
    momentum_30d_strong: bool = False   # price +20% in 30 days
    momentum_90d_strong: bool = False   # price +40% in 90 days
    near_52w_low: bool = False          # within 15% of 52-week low (coiled)
    revenue_acceleration: bool = False  # latest YoY revenue growth > prior year
    earnings_beat: bool = False         # last earnings surprise > 10%
    high_short_float: bool = False      # short float > 20% (squeeze potential)
    cash_rich: bool = False             # cash/market_cap > 0.50
    low_float: bool = False             # float shares < 10M (thin float)


@dataclass
class SpeculativeCandidate:
    ticker: str
    name: str
    sector: str
    industry: str
    market: str
    price: Optional[float]
    market_cap_million: Optional[float]
    signals: CatalystSignals = field(default_factory=CatalystSignals)
    signal_count: int = 0
    signal_labels: list[str] = field(default_factory=list)
    price_change_30d: Optional[float] = None
    price_change_90d: Optional[float] = None
    volume_ratio_3d: Optional[float] = None   # 3d avg vs 30d avg
    revenue_growth_yoy: Optional[float] = None
    short_float: Optional[float] = None
    speculative_score: float = 0.0
    notes: list[str] = field(default_factory=list)


@dataclass
class SpecialCandidate:
    """Tier 3: situazioni speciali — deep value, fallen angel, turnaround."""
    ticker: str
    name: str
    sector: str
    industry: str
    market: str
    price: Optional[float]
    market_cap_million: Optional[float]
    situation_type: str          # "deep_value_pe", "deep_value_pb", "fallen_angel", "turnaround"
    pe_ratio: Optional[float] = None
    pb_ratio: Optional[float] = None
    div_yield: Optional[float] = None
    price_change_1y: Optional[float] = None
    piotroski_f: Optional[int] = None
    fcf_positive: bool = False
    situation_score: float = 0.0
    notes: list[str] = field(default_factory=list)


# =============================================================================
# SEZIONE 3 — UNIVERSE AUTO-BUILDER (zero file)
# =============================================================================

def tv_to_yf_ticker(tv_ticker: str, market: Optional[str] = None,
                     dropped: Optional[dict] = None,
                     skipped: Optional[dict] = None) -> Optional[str]:
    """Converti 'MIL:ENI' -> 'ENI.MI', 'NASDAQ:NKLR' -> 'NKLR'.

    `market` disambigua i prefissi condivisi da più paesi (EURONEXT), dove il
    suffisso yfinance dipende dalla piazza e non dal ticker.

    `dropped` è un contatore opzionale {prefisso: n}: chi chiama può passarlo
    per sapere QUALI prefissi sta perdendo. Senza, un prefisso non mappato è
    indistinguibile da un mercato che non ha risposto.
    """
    if ":" not in tv_ticker:
        return tv_ticker
    exchange, symbol = tv_ticker.split(":", 1)
    exchange = exchange.upper()
    if exchange in TV_SKIP_PREFIXES:
        if skipped is not None:
            skipped[exchange] = skipped.get(exchange, 0) + 1
        return None
    suffix = None
    if market:
        suffix = TV_MARKET_SUFFIX_OVERRIDE.get((exchange, market))
    if suffix is None:
        suffix = TV_TO_YF_SUFFIX.get(exchange)
    if suffix is None:
        if dropped is not None:
            dropped[exchange] = dropped.get(exchange, 0) + 1
        return None

    # TradingView separa le classi di azioni con l'underscore, Yahoo con il
    # trattino. Verificato su quattro mercati: ERIC_B.ST, NOVO_B.CO,
    # NDA_FI.HE e SQM_B.SN rispondono 404, le stesse col trattino rispondono.
    # Erano large cap europee — Ericsson, Novo Nordisk, Nordea, SEB,
    # Swedbank, Handelsbanken — scartate in silenzio a ogni run.
    symbol = symbol.replace("_", "-")

    # La barra marca classi di azioni e privilegiate. Yahoo la rende col
    # trattino quasi ovunque (BAC/PE → BAC-PE, BRK/B → BRK-B) ma la elimina
    # sul Messico (GFNORTE/O → GFNORTEO, FEMSA/UBD → FEMSAUBD). Verificato
    # su entrambe le forme per ciascun mercato.
    if "/" in symbol:
        symbol = symbol.replace("/", "") if suffix == ".MX" else symbol.replace("/", "-")

    # Classi di azioni USA scritte col punto (BF.A, BRK.B): Yahoo vuole il
    # trattino. Col punto il suffisso sembra una borsa e il paese si perde.
    if suffix == "" and "." in symbol:
        symbol = symbol.replace(".", "-")

    # Hong Kong: Yahoo vuole il codice numerico su 4 cifre con gli zeri
    # iniziali. TradingView emette HKEX:5, Yahoo conosce 0005.HK.
    # Verificato su 267, 5, 939, 941, 386: tutte 404 senza padding, tutte
    # valide con.
    if suffix == ".HK" and symbol.isdigit():
        symbol = symbol.zfill(4)

    return f"{symbol}{suffix}" if suffix else symbol


def _query_one_market(market: str, min_mcap_m: int, min_price: float,
                       limit: int, sector_filter: Optional[str]
                       ) -> tuple[list[dict], dict, dict, Optional[str]]:
    """Query TV per un singolo mercato con pre-filtri qualità.

    Ritorna (righe, prefissi_scartati, errore). I due valori in coda servono a
    distinguere i tre modi in cui un mercato può rendere zero righe: query in
    errore, risposta vuota, oppure risposta piena di ticker con un prefisso
    borsa che non sappiamo convertire. Prima erano indistinguibili.

    Pre-filtri TV (riducono significativamente l'universo prima di toccare yfinance):
    - PE > 0 AND PE < 80  → esclude loss-making e mega-growth costosi
    - volume > 10000      → esclude illiquidi che yfinance non sa gestire
    Questo porta l'universo da ~2500 a ~200-300 ticker dove yfinance non viene saturato.
    """
    rows: list[dict] = []
    dropped: dict = {}
    skipped: dict = {}
    try:
        q = (Query()
             .set_markets(market)
             .select("name", "close", "market_cap_basic",
                     "price_earnings_ttm", "sector", "dividends_yield",
                     "volume")
             .where(
                 Column("market_cap_basic") > min_mcap_m * 1_000_000,
                 Column("close") > min_price,
                 Column("price_earnings_ttm") > 0,
                 Column("price_earnings_ttm") < 80,
                 Column("volume") > 10000,
             )
             .order_by("market_cap_basic", ascending=False)
             .limit(limit))
        if sector_filter:
            q = q.where(Column("sector") == sector_filter)
        _count, df = q.get_scanner_data()
        if df is None or df.empty:
            return rows, dropped, skipped, None
        for _, row in df.iterrows():
            yf_tkr = tv_to_yf_ticker(row["ticker"], market=market,
                                     dropped=dropped, skipped=skipped)
            if yf_tkr is None:
                continue
            rows.append({
                "yf_ticker": yf_tkr,
                "market_cap": row.get("market_cap_basic") or 0,
                "pe": row.get("price_earnings_ttm"),
                # TradingView da il rendimento in percentuale: qui in frazione
                "div_yield": (row.get("dividends_yield") or 0) / 100.0,
            })
    except Exception as e:
        return rows, dropped, skipped, f"{type(e).__name__}: {str(e)[:80]}"
    return rows, dropped, skipped, None


def build_universe_tradingview(region: str = "GLOBAL", min_mcap_m: int = 500,
                                min_price: float = 1.0, limit_per_market: int = 100,
                                sector_filter: Optional[str] = None,
                                total_limit: Optional[int] = None) -> list[str]:
    """Auto-build universe da TradingView in formato yfinance.

    Query per singolo mercato in parallelo (ThreadPoolExecutor) — questo è
    critico: la query multi-mercato con set_markets(*many) ritorna solo i top
    globali per market cap (~200-300 totali). Le query per-mercato danno
    `limit_per_market` titoli locali per ciascun mercato, coprendo mid/small-cap
    che altrimenti verrebbero escluse.
    """
    if not TV_OK:
        log.error("client TradingView (tv_query) non disponibile.")
        return []
    markets = TV_MARKETS.get(region, ["america"])
    log.info("Universe TV: region=%s, %d mercati × %d righe = max %d ticker",
             region, len(markets), limit_per_market, len(markets) * limit_per_market)

    from concurrent.futures import ThreadPoolExecutor, as_completed
    all_rows: list[dict] = []

    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_query_one_market, mkt, min_mcap_m, min_price,
                          limit_per_market, sector_filter): mkt
                for mkt in markets}
        ok, fail = 0, 0
        errori: list[str] = []
        mercati_a_zero: list[str] = []
        mercati_esclusi: list[str] = []
        prefissi_persi: dict = {}
        for fut in as_completed(futs):
            mkt = futs[fut]
            rows, dropped, skipped, err = fut.result()
            for pref, n in dropped.items():
                prefissi_persi[pref] = prefissi_persi.get(pref, 0) + n
            if rows:
                all_rows.extend(rows)
                ok += 1
            else:
                fail += 1
                if err:
                    errori.append(f"{mkt} ({err})")
                elif skipped and not dropped:
                    # Zero righe perche' l'intero mercato usa venue che
                    # scartiamo di proposito (Malesia, Emirati): e' una
                    # scelta documentata, non un guasto da investigare.
                    mercati_esclusi.append(
                        f"{mkt} ({'/'.join(sorted(skipped))})")
                else:
                    mercati_a_zero.append(mkt)

    log.info("TV: %d mercati OK, %d falliti, %d righe totali pre-dedup",
             ok, fail, len(all_rows))
    # Un mercato che rende zero righe è un buco nell'universo: va detto a
    # voce alta, e va detto PERCHÉ. Con i soli conteggi, 16 mercati morti per
    # prefisso non mappato hanno convissuto per mesi con un log dall'aria sana.
    if errori:
        log.warning("TV mercati in errore (%d): %s", len(errori), ", ".join(sorted(errori)))
    if mercati_esclusi:
        log.info("TV mercati esclusi per scelta (%d): %s — venue senza "
                 "copertura yfinance, vedi TV_SKIP_PREFIXES.",
                 len(mercati_esclusi), ", ".join(sorted(mercati_esclusi)))
    if mercati_a_zero:
        log.warning("TV mercati a zero righe senza causa nota (%d): %s",
                    len(mercati_a_zero), ", ".join(sorted(mercati_a_zero)))
    if prefissi_persi:
        persi = sorted(prefissi_persi.items(), key=lambda kv: kv[1], reverse=True)
        log.warning("TV prefissi borsa non convertiti (%d ticker persi): %s",
                    sum(prefissi_persi.values()),
                    ", ".join(f"{p}={n}" for p, n in persi))

    # Deduplica
    seen: set[str] = set()
    unique: list[dict] = []
    for r in all_rows:
        if r["yf_ticker"] not in seen:
            seen.add(r["yf_ticker"])
            unique.append(r)

    # Composite score: income + value, mid-cap preferita ma non esclusiva
    def tv_score(r: dict) -> float:
        s = 0.0
        dy = r["div_yield"]
        if dy > 0:
            s += min(dy * 10, 4.0)
        pe = r["pe"]
        if pe and 5 < pe < 40:
            s += (40 - pe) / 40 * 3.0
        mc = r["market_cap"]
        if 1e9 < mc <= 1e10:
            s += 1.0
        elif mc > 1e10:
            s += 0.5
        return s

    unique.sort(key=tv_score, reverse=True)

    if total_limit and len(unique) > total_limit:
        unique = unique[:total_limit]
        log.info("Universe cappato a %d ticker (composite score TV)", total_limit)

    tickers = [r["yf_ticker"] for r in unique]
    log.info("Universe finale: %d ticker unici", len(tickers))
    return tickers


_CAMPI_UNIVERSO = (
    "name", "description", "close", "market_cap_basic", "sector", "industry",
    "price_earnings_ttm", "price_book_fq", "dividends_yield",
    "dividends_yield_current", "dividend_payout_ratio_ttm",
    "continuous_dividend_payout", "return_on_equity_fq",
    "return_on_invested_capital_fq", "operating_margin_ttm",
    "enterprise_value_ebitda_ttm", "free_cash_flow_ttm",
    "price_52_week_high", "net_debt_fq", "ebitda_ttm",
    "average_volume_30d_calc", "type", "typespecs",
)


def _query_mercato_dm(market: str, min_mcap_m: int, min_price: float,
                      fetch: int, nomi: Optional[list] = None
                      ) -> tuple[list[dict], dict, dict, Optional[str]]:
    """Righe complete di un mercato, SENZA il filtro P/E del vecchio universo.

    Il filtro 0 < P/E < 80 toglieva 83 dei 222 REIT americani (37%): per un
    REIT l'utile contabile e' schiacciato dagli ammortamenti e il P/E non
    significa nulla. Liquidita' sul volume medio a 30 giorni, non su quello
    del giorno: a meta' pomeriggio un mercato chiuso mostra volume zero.
    """
    rows: list[dict] = []
    dropped: dict = {}
    skipped: dict = {}
    try:
        cond = [Column("market_cap_basic") > min_mcap_m * 1_000_000,
                Column("close") > min_price,
                Column("average_volume_30d_calc") > 10000]
        if nomi:
            # richiesta per simbolo: i titoli Wide moat di media capitalizzazione
            # stanno oltre il limite di righe del mercato USA
            cond.append(Column("name").isin(nomi))
        q = (Query().set_markets(market).select(*_CAMPI_UNIVERSO)
             .where(*cond).order_by("market_cap_basic", ascending=False)
             .limit(fetch))
        _count, df = q.get_scanner_data()
        if df is None or df.empty:
            return rows, dropped, skipped, None
        for rec in df.to_dict("records"):
            if rec.get("type") != "stock":
                continue
            specs = rec.get("typespecs") or []
            if any(sp in ("preferred", "etn", "fund", "unit", "right", "warrant")
                   for sp in specs):
                continue
            fam = universo_mod.famiglia(rec.get("sector"), rec.get("industry"))
            if fam is None:
                continue
            yf_tkr = tv_to_yf_ticker(rec["ticker"], market=market,
                                     dropped=dropped, skipped=skipped)
            if yf_tkr is None:
                continue
            rec["yf_ticker"] = yf_tkr
            rec["famiglia"] = fam
            rec["punteggio"] = universo_mod.punteggio(rec, fam)
            rec["mercato_tv"] = market
            rows.append(rec)
    except Exception as e:
        return rows, dropped, skipped, f"{type(e).__name__}: {str(e)[:80]}"
    return rows, dropped, skipped, None


def build_universe_dm(min_mcap_m: int = 300, min_price: float = 0.5,
                      cap: int = 600) -> tuple[list[str], dict]:
    """Universo Tier 1 sui mercati sviluppati, stratificato (vedi universo.py).

    Ritorna (ticker ordinati per punteggio, meta). `meta` porta per ogni
    ticker famiglia, punteggio e paese: serve alle fasi che vogliono sapere
    PERCHE' un titolo e' nell'universo senza rifare la query.
    """
    if not TV_OK:
        log.error("client TradingView (tv_query) non disponibile.")
        return [], {}
    from concurrent.futures import ThreadPoolExecutor, as_completed

    mercati = universo_mod.TV_MERCATI_DM
    log.info("Universe DM: %d mercati sviluppati, cap %d", len(mercati), cap)
    tutte: list[dict] = []
    errori: list[str] = []
    a_zero: list[str] = []
    persi: dict = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_query_mercato_dm, m, min_mcap_m, min_price,
                          universo_mod.FETCH_PER_MERCATO.get(
                              m, universo_mod.FETCH_DEFAULT)): m
                for m in mercati}
        for fut in as_completed(futs):
            m = futs[fut]
            rows, dropped, _skipped, err = fut.result()
            for pref, n in dropped.items():
                persi[pref] = persi.get(pref, 0) + n
            if err:
                errori.append(f"{m} ({err})")
            elif not rows:
                a_zero.append(m)
            tutte.extend(rows)
    if errori:
        log.warning("TV mercati in errore (%d): %s", len(errori), ", ".join(sorted(errori)))
    if a_zero:
        log.warning("TV mercati a zero righe (%d): %s", len(a_zero), ", ".join(sorted(a_zero)))
    if persi:
        log.warning("TV prefissi borsa non convertiti (%d ticker persi): %s",
                    sum(persi.values()),
                    ", ".join(f"{p}={n}" for p, n in sorted(persi.items(), key=lambda kv: -kv[1])))

    # Titoli Wide moat Morningstar (solo USA, senza suffisso): sempre in universo,
    # anche quelli che il limite di righe per mercato lascerebbe fuori.
    wide = {t for t, v in moat_mod.carica().get("titoli", {}).items()
            if v.get("rating") == "wide"}
    presenti = {r["yf_ticker"] for r in tutte}
    mancanti = sorted(wide - presenti)
    if mancanti:
        simboli = [t.replace("-", ".") for t in mancanti]
        rows, _d, _s, err = _query_mercato_dm("america", min_mcap_m, min_price, 200, nomi=simboli)
        if err:
            log.warning("Titoli Wide moat non recuperati (%s)", err)
        for r in rows:
            r["yf_ticker"] = r["yf_ticker"].replace(".", "-")
        tutte.extend(r for r in rows if r["yf_ticker"] not in presenti)

    # Doppie quotazioni e classi di azioni: vince il titolo Wide moat, poi la
    # prima nell'ordine dei mercati, in modo deterministico. Chiave:
    # descrizione + capitalizzazione ~uguale.
    ordine = {m: i for i, m in enumerate(mercati)}
    tutte.sort(key=lambda r: (r["yf_ticker"] not in wide,
                              ordine.get(r["mercato_tv"], 99), r["yf_ticker"]))
    viste: dict = {}
    uniche: list[dict] = []
    for r in tutte:
        desc = re.sub(r"[^a-z0-9]", "", str(r.get("description") or "").lower())
        mc = float(r.get("market_cap_basic") or 0)
        chiave = (desc, round(mc / 1e8)) if desc else (r["yf_ticker"], 0)
        if chiave in viste:
            continue
        viste[chiave] = True
        uniche.append(r)
    log.info("Universe DM: %d righe, %d dopo deduplica doppie quotazioni",
             len(tutte), len(uniche))

    scelte, diag = universo_mod.seleziona(uniche, cap, obbligati=wide)
    log.info("Universe DM: %d titoli Wide moat Morningstar forzati in universo "
             "(archivio moat %s)", diag.get("forzati", 0),
             moat_mod.carica().get("aggiornato", "assente"))
    log.info("Universe DM: selezionati %d su %d. Per paese: %s",
             len(scelte), diag["candidati_totali"],
             ", ".join(f"{k}={v}" for k, v in list(diag["per_paese"].items())[:12]))
    log.info("Universe DM: quote per famiglia (riempite/richieste): %s",
             ", ".join(f"{f}={diag['riempimento_prima_passata'].get(f, 0)}/{q}"
                       for f, q in diag["quote_richieste"].items()))
    meta = {r["yf_ticker"]: universo_mod.meta_riga(r) for r in scelte}
    # Mediane di settore sull'INTERO insieme idoneo, non sui soli selezionati
    meta["_mediane_opm"] = universo_mod.mediane_margine_operativo(uniche)
    # Settori in contrazione (segnali d'occasione): stesso insieme intero
    meta["_sconto_famiglie"] = universo_mod.sconto_mediano_famiglie(uniche)
    return [r["yf_ticker"] for r in scelte], meta


def build_universe_finviz_fallback(min_mcap_m: int = 500,
                                    sector: Optional[str] = None,
                                    limit: int = 500) -> list[str]:
    """Fallback US-only se il client TradingView non e' disponibile."""
    if not FINVIZ_OK:
        return []
    try:
        f = FinvizOverview()
        filters = {"Market Cap.": "+Small (over $300mln)", "Price": "Over $1"}
        if sector:
            filters["Sector"] = sector
        f.set_filter(filters_dict=filters)
        df = f.screener_view(order="Market Cap.", ascend=False, limit=limit)
        return df["Ticker"].tolist() if df is not None and not df.empty else []
    except Exception as e:
        log.error("finvizfinance error: %s", e)
        return []


def build_speculative_universe_tv(region: str = "GLOBAL") -> list[str]:
    """Tier 2: small-cap/penny universe da TradingView ordinato per relative volume.

    Cerca titoli 5M-500M market cap con attività di volume sopra la media —
    segnale che qualcosa sta succedendo (notizie, contratti, rumors, squeeze).
    Nessun filtro su PE, profittabilità o dividend yield.
    """
    if not TV_OK:
        log.error("client TradingView (tv_query) non disponibile.")
        return []

    markets = TV_MARKETS.get(region, ["america"])
    log.info("Speculative universe TV: region=%s, mercati=%d", region, len(markets))

    from concurrent.futures import ThreadPoolExecutor, as_completed

    def query_market(mkt: str) -> list[dict]:
        rows: list[dict] = []
        try:
            q = (Query()
                 .set_markets(mkt)
                 .select("name", "close", "market_cap_basic",
                         "relative_volume_10d_calc", "volume", "sector")
                 .where(
                     Column("market_cap_basic") > SPEC_MIN_MCAP_M * 1_000_000,
                     Column("market_cap_basic") < SPEC_MAX_MCAP_M * 1_000_000,
                     Column("close") > SPEC_MIN_PRICE,
                     Column("relative_volume_10d_calc") > 1.5,
                 )
                 .order_by("relative_volume_10d_calc", ascending=False)
                 .limit(150))
            _count, df = q.get_scanner_data()
            if df is None or df.empty:
                return rows
            for _, row in df.iterrows():
                yf_tkr = tv_to_yf_ticker(row["ticker"], market=mkt)
                if yf_tkr is None:
                    continue
                rows.append({
                    "yf_ticker": yf_tkr,
                    "market_cap": row.get("market_cap_basic") or 0,
                    "rel_vol": row.get("relative_volume_10d_calc") or 0,
                })
        except Exception as e:
            log.debug("Speculative TV market=%s fallito: %s", mkt, e)
        return rows

    all_rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(query_market, m): m for m in markets}
        for fut in as_completed(futs):
            all_rows.extend(fut.result())

    seen: set[str] = set()
    unique: list[dict] = []
    for r in all_rows:
        if r["yf_ticker"] not in seen:
            seen.add(r["yf_ticker"])
            unique.append(r)

    # Sort by relative volume (most active first = highest catalyst probability)
    unique.sort(key=lambda r: r["rel_vol"], reverse=True)
    tickers = [r["yf_ticker"] for r in unique]

    # Cap sull'universo speculativo. Nel run #141 il Tier 2 ha interrogato
    # 1.196 ticker subito dopo che il Tier 1 ne aveva gia' consumati 600 con
    # otto chiamate ciascuno: Yahoo ha risposto con 1.178 rifiuti, il budget
    # di raffreddamento si e' esaurito in 300 secondi, 19 ticker su 1.196
    # sono passati e i candidati sono stati zero. Il tier si autodistruggeva
    # e portava con se' anche il Tier 3, che restava senza sessione.
    #
    # Di quei ticker ne servono `--top-speculative` (25): prenderne 1.196
    # per tenerne 25 e' spreco che si paga in rifiuti. La lista e' gia'
    # ordinata per volume relativo, cioe' per probabilita' di catalyst:
    # i primi 300 sono quelli che contano.
    cap = int(os.environ.get("SPEC_UNIVERSE_CAP", "300"))
    if cap > 0 and len(tickers) > cap:
        log.info("Speculative universe: %d ticker unici, cappati ai %d piu' "
                 "attivi per volume relativo.", len(tickers), cap)
        tickers = tickers[:cap]
    else:
        log.info("Speculative universe: %d ticker unici", len(tickers))
    return tickers


# =============================================================================
# SEZIONE 4 — HELPERS yfinance
# =============================================================================

def safe_row(df: pd.DataFrame, row_name: str, col_index: int = 0) -> Optional[float]:
    if df is None or df.empty:
        return None
    aliases = {
        "Total Revenue": ["Total Revenue", "Revenue", "TotalRevenue"],
        "Gross Profit": ["Gross Profit", "GrossProfit"],
        "Operating Income": ["Operating Income", "OperatingIncome", "EBIT"],
        "Net Income": ["Net Income", "NetIncome", "Net Income Common Stockholders"],
        "EBITDA": ["EBITDA", "Normalized EBITDA"],
        "EBIT": ["EBIT", "Operating Income"],
        "Free Cash Flow": ["Free Cash Flow", "FreeCashFlow"],
        "Total Debt": ["Total Debt", "TotalDebt"],
        "Stockholders Equity": ["Stockholders Equity", "Common Stock Equity",
                                "Total Equity Gross Minority Interest"],
        "Total Assets": ["Total Assets", "TotalAssets"],
        "Current Assets": ["Current Assets", "Total Current Assets"],
        "Current Liabilities": ["Current Liabilities", "Total Current Liabilities"],
        "Retained Earnings": ["Retained Earnings", "RetainedEarnings"],
        "Total Liabilities": ["Total Liabilities Net Minority Interest", "Total Liab"],
        "Goodwill": ["Goodwill", "Goodwill And Other Intangible Assets"],
        "Stock Based Compensation": ["Stock Based Compensation"],
        "Capital Expenditure": ["Capital Expenditure", "CapitalExpenditure"],
        "Depreciation": ["Reconciled Depreciation", "Depreciation And Amortization", "Depreciation"],
        "Research Development": ["Research Development", "Research And Development"],
        "Tax Provision": ["Tax Provision", "Income Tax Expense"],
        "Pretax Income": ["Pretax Income", "Income Before Tax"],
        "Cash From Operations": ["Operating Cash Flow",
                                 "Cash Flow From Continuing Operating Activities"],
    }
    for key in aliases.get(row_name, [row_name]):
        try:
            if key in df.index:
                col = df.columns[col_index] if col_index < len(df.columns) else df.columns[-1]
                val = df.loc[key, col]
                if pd.notna(val):
                    return float(val)
        except Exception:
            continue
    return None


def history_series(df, row_name, n=3):
    if df is None or df.empty:
        return []
    aliases = {"Total Revenue": ["Total Revenue", "Revenue"],
               "Net Income": ["Net Income"], "Free Cash Flow": ["Free Cash Flow"]}
    for key in aliases.get(row_name, [row_name]):
        if key in df.index:
            return [float(v) for v in df.loc[key].head(n).tolist() if pd.notna(v)]
    return []


def detect_market(info):
    exchange = (info.get("exchange") or "").upper()
    country = (info.get("country") or "").upper()
    ccy = info.get("currency", "USD")
    if exchange in {"NYQ", "NMS", "NGM", "PCX", "ASE", "BTS"}:
        return "US", ccy
    if exchange == "LSE":
        return "UK", ccy
    if exchange in {"MIL", "BIT"}:
        return "IT", ccy
    if exchange in {"PAR", "AMS", "EBS", "EBR"}:
        return "EU_core", ccy
    if exchange == "MCE":
        return "ES", ccy
    if exchange in {"TYO", "JPX"}:
        return "JP", ccy
    if "ITALY" in country:
        return "IT", ccy
    return "EU_core", ccy


def compute_altman_z(bs, fin, mc):
    try:
        wc = (safe_row(bs, "Current Assets") or 0) - (safe_row(bs, "Current Liabilities") or 0)
        ta = safe_row(bs, "Total Assets")
        re_ = safe_row(bs, "Retained Earnings") or 0
        ebit = safe_row(fin, "EBIT") or safe_row(fin, "Operating Income")
        tl = safe_row(bs, "Total Liabilities")
        if tl is None and ta:
            tl = ta - (safe_row(bs, "Stockholders Equity") or 0)
        rev = safe_row(fin, "Total Revenue")
        if not all([ta, ebit, mc, tl, rev]) or ta == 0 or tl == 0:
            return None
        return (1.2 * wc / ta + 1.4 * re_ / ta + 3.3 * ebit / ta
                + 0.6 * mc / tl + 1.0 * rev / ta)
    except Exception:
        return None


def compute_dividend_growth(dividends, years=5):
    if dividends is None or dividends.empty:
        return None
    annual = dividends.groupby(dividends.index.year).sum()
    if len(annual) < 3:
        return None
    n = min(years, len(annual) - 1)
    first, last = annual.iloc[-n - 1], annual.iloc[-1]
    if first <= 0 or last <= 0:
        return None
    return (last / first) ** (1 / n) - 1


def compute_price_cagr(history, years=5):
    if history is None or history.empty:
        return None
    end = history["Close"].iloc[-1]
    cutoff = history.index[-1] - timedelta(days=years * 365)
    earlier = history[history.index >= cutoff]
    if earlier.empty:
        return None
    start = earlier["Close"].iloc[0]
    if start <= 0:
        return None
    actual = (history.index[-1] - earlier.index[0]).days / 365
    if actual < 1:
        return None
    return (end / start) ** (1 / actual) - 1


def compute_accruals(fin, bs, cf):
    ni = safe_row(fin, "Net Income")
    cfo = safe_row(cf, "Cash From Operations")
    ta1 = safe_row(bs, "Total Assets", 0)
    ta2 = safe_row(bs, "Total Assets", 1)
    if not all([ni is not None, cfo is not None, ta1, ta2]):
        return None
    avg = (ta1 + ta2) / 2
    return (ni - cfo) / avg if avg else None


# =============================================================================
# SEZIONE 5 — CALCOLO METRICHE
# =============================================================================

class _YFHealth:
    """Distingue il rate limiting dalle altre cause di fallimento.

    fetch_info_only e fetch_remaining catturavano ogni eccezione e
    ritornavano None: un 429 era indistinguibile da un titolo delistato o da
    un campo mancante. Con 600 ticker questo significa che un run poteva
    perdere due terzi dell'universo senza una sola riga di log — ed e'
    esattamente quanto successo nei run #138 (186 candidati) e #139 (88),
    contro i 383 di due giorni prima.

    Oltre a contare, applica un raffreddamento globale: quando Yahoo inizia a
    rifiutare, tutti i thread si fermano insieme invece di continuare a
    bussare e peggiorare il blocco.
    """

    # "429" da solo darebbe falsi positivi: i ticker di Hong Kong sono
    # numerici a quattro cifre e "quote not found for symbol: 0429.HK"
    # verrebbe contato come rate limit. Servono le forme complete.
    _RATE = ("too many requests", "rate limit",
             "http error 429", "status 429", "error 429")
    _ASSENTE = ("delisted", "not found", "no data found", "no price data")

    # Tetto complessivo al tempo passato in raffreddamento. Senza, ogni
    # messaggio di rate limit rinvia la ripresa: con centinaia di ticker
    # bloccati i thread resterebbero fermi finche' il job non sbatte contro
    # il timeout di 130 minuti, che e' peggio di un run degradato ma
    # concluso e correttamente segnalato.
    _BUDGET_PAUSA_S = 300.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.ok = 0
        self.vuoti = 0
        self.rate_limited = 0
        self.non_trovati = 0
        self.altri = 0
        self._cooldown_fino = 0.0
        self._passo = 0
        self._speso_in_pausa = 0.0        # budget della fase corrente
        self._speso_totale = 0.0          # intero run, non si azzera mai
        self._budget_esaurito_detto = False

    def record_ok(self) -> None:
        with self._lock:
            self.ok += 1

    def record_vuoto(self) -> None:
        with self._lock:
            self.vuoti += 1

    def record_error(self, exc: BaseException) -> str:
        msg = str(exc).lower()
        with self._lock:
            if any(m in msg for m in self._RATE):
                return self._segna_rate_limit_locked()
            if any(m in msg for m in self._ASSENTE):
                self.non_trovati += 1
                return "non_trovato"
            self.altri += 1
            return "altro"

    def segna_rate_limit(self) -> None:
        """Segnalazione esterna: la usa il watcher sui log di yfinance, che
        intercetta i casi in cui la libreria logga il 429 senza sollevarlo."""
        with self._lock:
            self._segna_rate_limit_locked()

    def _segna_rate_limit_locked(self) -> str:
        self.rate_limited += 1
        self._passo = min(self._passo + 1, 5)
        pausa = min(5 * (2 ** (self._passo - 1)), 60)
        self._cooldown_fino = max(self._cooldown_fino, time.monotonic() + pausa)
        return "rate_limited"

    def attendi_se_in_pausa(self) -> None:
        with self._lock:
            if self._speso_in_pausa >= self._BUDGET_PAUSA_S:
                if not self._budget_esaurito_detto:
                    self._budget_esaurito_detto = True
                    log.warning(
                        "Budget di raffreddamento esaurito (%.0fs): si prosegue "
                        "senza pause. I titoli che Yahoo continua a rifiutare "
                        "verranno persi, ma il run arriva in fondo e lo dichiara.",
                        self._BUDGET_PAUSA_S)
                return
            restante = min(self._cooldown_fino - time.monotonic(), 60.0,
                           self._BUDGET_PAUSA_S - self._speso_in_pausa)
            if restante > 0:
                self._speso_in_pausa += restante
                self._speso_totale += restante
        if restante > 0:
            time.sleep(restante)

    def azzera_pausa(self, anche_budget: bool = False) -> None:
        """Azzera il raffreddamento in corso.

        Con anche_budget=True rimette in pari anche il tetto complessivo:
        si usa ai confini fra un tier e l'altro. Nel run #141 il Tier 2 ha
        consumato tutti i 300 secondi disponibili e il Tier 3 e' partito
        senza alcuna protezione. Il budget serve a limitare lo stallo
        dentro una fase, non a punire le fasi successive; i tier sono
        pochi, quindi il totale resta comunque limitato.
        """
        with self._lock:
            self._cooldown_fino = 0.0
            self._passo = 0
            if anche_budget:
                # Solo il budget della fase: _speso_totale resta, altrimenti
                # il riepilogo di fine run dichiara "0s in pausa" dopo
                # centinaia di rifiuti — ed e' successo nel run #162.
                self._speso_in_pausa = 0.0
                self._budget_esaurito_detto = False

    def riepilogo(self) -> str:
        with self._lock:
            # "segnalazioni" e non "richieste rifiutate": lo stesso 429 puo'
            # essere contato due volte, dall'eccezione e dal log di yfinance.
            # E' un indicatore di stato, non un contatore esatto.
            return (f"yfinance — {self.ok} risposte piene, {self.vuoti} vuote, "
                    f"{self.non_trovati} titoli assenti, {self.altri} altri errori "
                    f"| segnalazioni di rate limiting: {self.rate_limited}"
                    f" | tempo in pausa: {self._speso_totale:.0f}s")

    @property
    def degradato(self) -> bool:
        with self._lock:
            return self.rate_limited > 0


YF_HEALTH = _YFHealth()


class _YFLogWatcher(logging.Handler):
    """Conta i rate limit che yfinance logga senza sollevare eccezioni.

    Sotto blocco, `t.info` non alza nulla: torna un dizionario vuoto e
    scrive l'errore sul proprio logger. Senza questo handler quel caso
    resterebbe invisibile al chiamante, che vedrebbe solo un titolo in meno.
    """

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage().lower()
        except Exception:
            return
        if any(m in msg for m in _YFHealth._RATE):
            YF_HEALTH.segna_rate_limit()


def _installa_watcher_yfinance() -> None:
    """Aggancia il watcher al logger di yfinance.

    Il livello va forzato: senza, "yfinance" eredita dalla root e se la root
    e' configurata alta il record non viene nemmeno creato, quindi l'handler
    non lo vede. WARNING non aggiunge rumore — i messaggi di quel livello
    finivano gia' nei log di Actions — ma rende il conteggio indipendente da
    come il chiamante ha configurato il logging.
    """
    lg = logging.getLogger("yfinance")
    if not any(isinstance(h, _YFLogWatcher) for h in lg.handlers):
        w = _YFLogWatcher()
        w.setLevel(logging.WARNING)
        lg.addHandler(w)
    if lg.level == logging.NOTSET or lg.level > logging.WARNING:
        lg.setLevel(logging.WARNING)


_installa_watcher_yfinance()


def fetch_info_only(ticker: str) -> Optional[dict]:
    """Fase 1: una sola chiamata HTTP — solo t.info."""
    YF_HEALTH.attendi_se_in_pausa()
    try:
        t = yf.Ticker(ticker)
        info = t.info or {}
        if not info or info.get("marketCap") is None:
            YF_HEALTH.record_vuoto()
            return None
        YF_HEALTH.record_ok()
        return {"ticker": ticker, "info": info}
    except Exception as e:
        YF_HEALTH.record_error(e)
        return None


def passes_quick_filter(info: dict) -> bool:
    """Filtro rapido MVF v3.0-aware: elimina solo i chiari rejects.

    Più permissivo della v2: lascia passare situazioni ambigue per analisi MVF.
    Hard rejects: prezzo < $0.50, market cap < $300M, perdite catastrofiche,
    debito/equity > 5 (zona Altman pericolosa), pension/healthcare obs.
    """
    price = info.get("currentPrice") or info.get("regularMarketPrice", 0) or 0
    if price < CONFIG["min_price_usd"]:
        return False
    mc = info.get("marketCap", 0) or 0
    if mc < CONFIG["min_market_cap_million"] * 1e6:
        return False
    # Elimina solo perdite estreme (> -75% net margin) — preserva turnaround
    margin = info.get("profitMargins")
    if margin is not None and margin < -0.75:
        return False
    # D/E catastrofico — elimina zombi finanziari evidenti
    # Banche, assicurazioni e REIT hanno leva strutturale: il loro "debito" e'
    # raccolta o ipoteche, non un segnale Altman. Con questo filtro molte
    # banche venivano scartate alla prima fase.
    de = info.get("debtToEquity")
    struttura_a_leva = info.get("sector") in ("Financial Services", "Real Estate")
    if de is not None and de > 800 and not struttura_a_leva:  # yfinance: in %
        return False
    # Volume troppo basso → illiquido
    avg_vol = info.get("averageVolume10days") or 0
    if avg_vol > 0 and avg_vol < 5000:
        return False
    return True


def fetch_remaining(ticker: str, prefetched_info: dict) -> Optional[dict]:
    """Fase 2: fetch fondamentali — riusa info già scaricato in fase 1."""
    YF_HEALTH.attendi_se_in_pausa()
    try:
        t = yf.Ticker(ticker)
        dati = {
            "ticker": ticker,
            "info": prefetched_info,
            "financials": t.financials,
            "balance_sheet": t.balance_sheet,
            "cashflow": t.cashflow,
            "dividends": t.dividends,
            "history": t.history(period="5y", auto_adjust=True),
            "earnings_dates": getattr(t, "earnings_dates", None),
            "quarterly_financials": t.quarterly_financials,
        }
        YF_HEALTH.record_ok()
        return dati
    except Exception as e:
        YF_HEALTH.record_error(e)
        return None


def fetch_data(ticker):
    """Compat: fetch completo in un'unica chiamata (usato standalone)."""
    try:
        t = yf.Ticker(ticker)
        info = t.info or {}
        if not info or info.get("marketCap") is None:
            return None
        return {"ticker": ticker, "info": info,
                "financials": t.financials, "balance_sheet": t.balance_sheet,
                "cashflow": t.cashflow, "dividends": t.dividends,
                "history": t.history(period="5y", auto_adjust=True),
                "earnings_dates": getattr(t, "earnings_dates", None)}
    except Exception:
        return None


try:
    _YF_RENDIMENTO_IN_PERCENTUALE = tuple(
        int(x) for x in yf.__version__.split(".")[:3]) >= (0, 2, 54)
except Exception:
    _YF_RENDIMENTO_IN_PERCENTUALE = True


def yield_frazione(info: dict) -> Optional[float]:
    """Rendimento da dividendo come FRAZIONE (0.0231 = 2,31%).

    yfinance >= 0.2.54 restituisce `dividendYield` in PERCENTUALE (Coca-Cola:
    2.31, non 0.0231), mentre l'intero motore — soglie del 4%, bande MVF,
    punteggio composito, fallen angel al 6% — ragiona in frazione. Con la
    percentuale ogni titolo che stacca anche solo lo 0,5% superava la soglia
    del 4%: il tag "income" era sempre acceso e il punteggio dividendi
    saturava per tutti. Per non dipendere dalla versione si confronta con il
    rendimento implicito dividendRate/prezzo e si tiene la lettura piu'
    vicina; senza quel riscontro, oltre 0.5 e' per forza una percentuale.
    """
    v = info.get("dividendYield")
    if v is None:
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if v <= 0 or v != v:
        return None
    rate = info.get("dividendRate")
    prezzo = info.get("currentPrice") or info.get("regularMarketPrice")
    if rate and prezzo and rate > 0 and prezzo > 0:
        implicito = rate / prezzo
        return v if abs(v - implicito) <= abs(v / 100 - implicito) else v / 100
    return v / 100 if (_YF_RENDIMENTO_IN_PERCENTUALE or v > 0.5) else v


def compute_metrics(data):
    info, fin, bs, cf = data["info"], data["financials"], data["balance_sheet"], data["cashflow"]
    m = IntrinsicMetrics()
    inter = {}
    rev = safe_row(fin, "Total Revenue")
    if rev and rev > 0:
        gp = safe_row(fin, "Gross Profit");          m.gross_margin = gp / rev if gp is not None else None
        eb = safe_row(fin, "EBITDA");                m.ebitda_margin = eb / rev if eb is not None else None
        oi = safe_row(fin, "Operating Income");      m.operating_margin = oi / rev if oi is not None else None
        ni = safe_row(fin, "Net Income");            m.net_margin = ni / rev if ni is not None else None
        fcf = safe_row(cf, "Free Cash Flow");        m.fcf_margin = fcf / rev if fcf is not None else None
        sbc = safe_row(cf, "Stock Based Compensation"); m.sbc_revenue = abs(sbc) / rev if sbc is not None else None
        cx = safe_row(cf, "Capital Expenditure");    m.capex_revenue = abs(cx) / rev if cx is not None else None
        rd = safe_row(fin, "Research Development"); m.rd_revenue = rd / rev if rd is not None else None
        tax = safe_row(fin, "Tax Provision");        ebt = safe_row(fin, "Pretax Income")
        if tax is not None and ebt and ebt > 0:
            m.tax_rate = tax / ebt
        if oi is not None and tax is not None and ebt and ebt > 0:
            nopat = oi * (1 - tax / ebt)
            eq_v = safe_row(bs, "Stockholders Equity") or 0
            d_v = safe_row(bs, "Total Debt") or 0
            inv = eq_v + d_v
            if inv > 0:
                m.roic = nopat / inv
    ni = safe_row(fin, "Net Income")
    eq = safe_row(bs, "Stockholders Equity")
    ta = safe_row(bs, "Total Assets")
    if ni is not None and eq and eq > 0:
        m.roe = ni / eq
    if ni is not None and ta and ta > 0:
        m.roa = ni / ta
    debt = safe_row(bs, "Total Debt")
    if debt is not None and eq and eq > 0:
        m.debt_to_equity = debt / eq
    if debt is not None and ta and ta > 0:
        m.debt_to_assets = debt / ta
    mc = info.get("marketCap")
    if mc:
        m.altman_z = compute_altman_z(bs, fin, mc)
    capex = safe_row(cf, "Capital Expenditure")
    da = safe_row(cf, "Depreciation")
    if capex is not None and da and da > 0:
        m.capex_da = abs(capex) / da
    m.dividend_yield = yield_frazione(info)
    m.payout_ratio = info.get("payoutRatio")
    m.dividend_growth_5y = compute_dividend_growth(data["dividends"])
    sh_now = info.get("sharesOutstanding")
    sh_old = info.get("floatShares")
    if sh_now and sh_old and sh_old > sh_now:
        m.buyback_yield = (sh_old - sh_now) / sh_old
    m.price_cagr_5y = compute_price_cagr(data["history"])
    m.accruals_ratio = compute_accruals(fin, bs, cf)
    cfo = safe_row(cf, "Cash From Operations")
    if cfo is not None and ni and ni > 0:
        m.cash_conversion_ratio = cfo / ni
    inter["goodwill"] = safe_row(bs, "Goodwill") or 0
    inter["equity"] = eq
    inter["net_income_series"] = history_series(fin, "Net Income", 3)
    inter["revenue_series"] = history_series(fin, "Total Revenue", 3)
    inter["fcf_series"] = history_series(cf, "Free Cash Flow", 3)
    inter["sector"] = info.get("sector", "")
    inter["shares_change_pct"] = ((sh_now - sh_old) / sh_old) if (sh_now and sh_old) else None

    # Valuation multiples
    mc_v = info.get("marketCap")
    ebitda_abs = info.get("ebitda") or safe_row(fin, "EBITDA")
    debt_v = safe_row(bs, "Total Debt") or 0
    cash_v = info.get("totalCash") or 0
    if mc_v and ebitda_abs and ebitda_abs > 0:
        ev = mc_v + debt_v - cash_v
        if ev > 0:
            m.ev_ebitda = ev / ebitda_abs
    fcf_abs = safe_row(cf, "Free Cash Flow")
    if fcf_abs is not None and mc_v and mc_v > 0:
        m.fcf_yield = fcf_abs / mc_v
    m.pb_ratio = info.get("priceToBook")
    m.ps_ratio = info.get("priceToSalesTrailing12Months")

    return m, inter


# =============================================================================
# SEZIONE 6 — RED FLAG MVF Sez. 8
# =============================================================================

def apply_hard_filters(m, inter, special):
    hf = HardFilters()
    # Settori esenti da Altman (nucleo Sez. 3-D): banche, assicurazioni, REIT,
    # utility. ENEL cadeva qui con Z < 1,23 per la leva tipica del settore.
    if special not in {"bank_or_insurance", "reit", "utility"}:
        if m.altman_z is not None and m.altman_z < 1.23:
            hf.altman_z_below_1_23 = True
    fcf_s = inter.get("fcf_series", [])
    # Per banche e assicurazioni il flusso di cassa operativo oscilla con
    # depositi e portafoglio titoli: tre anni negativi non dicono nulla.
    if special != "bank_or_insurance" and len(fcf_s) >= 3 and all(v < 0 for v in fcf_s[:3]):
        hf.fcf_negative_3y = True
    if special not in ("bank_or_insurance", "reit", "utility"):
        if m.debt_to_equity is not None and m.debt_to_equity > 3.0:
            hf.debt_equity_above_3 = True
    ni_s = inter.get("net_income_series", [])
    rev_s = inter.get("revenue_series", [])
    if len(ni_s) >= 3 and len(rev_s) >= 3:
        nm = [ni / r if r > 0 else 0 for ni, r in zip(ni_s, rev_s)]
        if sum(1 for v in nm[:3] if v < 0) >= 2:
            hf.net_margin_neg_2_of_3 = True
    gw = inter.get("goodwill", 0)
    eq = inter.get("equity")
    if gw and eq and eq > 0 and gw / eq > 0.5:
        hf.goodwill_over_50_pct_equity = True
    s = inter.get("sector", "")
    if ("Tech" in s or "Software" in s) and m.sbc_revenue and m.sbc_revenue > 0.08:
        hf.sbc_over_8_pct_revenue = True
    return hf


def apply_soft_filters(m, inter, wacc):
    sf = SoftFilters()
    if m.altman_z is not None and 1.23 <= m.altman_z <= 1.81:
        sf.altman_z_grey_zone = True
    fcf_s = inter.get("fcf_series", [])
    if len(fcf_s) >= 3 and sum(1 for v in fcf_s[:3] if v < 0) == 1:
        sf.fcf_negative_1_of_3 = True
    if m.payout_ratio is not None and m.payout_ratio > 1.0:
        sf.payout_above_100 = True
    rev_s = inter.get("revenue_series", [])
    if len(rev_s) >= 3 and rev_s[0] < rev_s[1] < rev_s[2]:
        sf.revenue_decline_2y = True
    if m.roe is not None and m.roe < wacc:
        sf.roe_below_capm_r = True
    if m.accruals_ratio is not None and m.accruals_ratio > 0.10:
        sf.accruals_above_0_10 = True
    if m.cash_conversion_ratio is not None and m.cash_conversion_ratio < 0.5:
        sf.ccr_below_0_5 = True
    ch = inter.get("shares_change_pct")
    if ch is not None and ch > 0.03:
        sf.share_dilution_above_3_pct = True
    if m.tax_rate is not None and m.tax_rate < 0.10:
        sf.tax_rate_volatile_below_10 = True
    return sf


# =============================================================================
# SEZIONE 6.5 — PIOTROSKI · MOAT · DCF · FILIERA · EARNINGS ACCEL
# =============================================================================

def compute_piotroski(info: dict, fin, bs, cf) -> tuple[int, list[str]]:
    """Piotroski F-Score (0-9). High score = improving fundamentals."""
    score = 0
    factors: list[str] = []

    ni = safe_row(fin, "Net Income")
    ta = safe_row(bs, "Total Assets")
    roa = (ni / ta) if (ni is not None and ta and ta > 0) else None
    if roa is not None and roa > 0:
        score += 1; factors.append("F1:ROA+")

    cfo = safe_row(cf, "Cash From Operations")
    if cfo is not None and cfo > 0:
        score += 1; factors.append("F2:CFO+")

    ni_p = safe_row(fin, "Net Income", 1)
    ta_p = safe_row(bs, "Total Assets", 1)
    roa_p = (ni_p / ta_p) if (ni_p is not None and ta_p and ta_p > 0) else None
    if roa is not None and roa_p is not None and roa > roa_p:
        score += 1; factors.append("F3:ROA↑")

    if cfo is not None and ta and ta > 0 and roa is not None:
        if cfo / ta > roa:
            score += 1; factors.append("F4:accruals_ok")

    d = safe_row(bs, "Total Debt"); d_p = safe_row(bs, "Total Debt", 1)
    ta_p2 = safe_row(bs, "Total Assets", 1)
    lev = d / ta if (d is not None and ta and ta > 0) else None
    lev_p = d_p / ta_p2 if (d_p is not None and ta_p2 and ta_p2 > 0) else None
    if lev is not None and lev_p is not None and lev < lev_p:
        score += 1; factors.append("F5:leverage↓")

    ca = safe_row(bs, "Current Assets"); cl = safe_row(bs, "Current Liabilities")
    ca_p = safe_row(bs, "Current Assets", 1); cl_p = safe_row(bs, "Current Liabilities", 1)
    cr = ca / cl if (ca is not None and cl and cl > 0) else None
    cr_p = ca_p / cl_p if (ca_p is not None and cl_p and cl_p > 0) else None
    if cr is not None and cr_p is not None and cr > cr_p:
        score += 1; factors.append("F6:curr_ratio↑")

    sh = info.get("sharesOutstanding"); sh_f = info.get("floatShares")
    if sh is not None and sh_f is not None and sh <= sh_f * 1.02:
        score += 1; factors.append("F7:no_dilution")

    rev = safe_row(fin, "Total Revenue"); gp = safe_row(fin, "Gross Profit")
    rev_p = safe_row(fin, "Total Revenue", 1); gp_p = safe_row(fin, "Gross Profit", 1)
    gm = gp / rev if (gp is not None and rev and rev > 0) else None
    gm_p = gp_p / rev_p if (gp_p is not None and rev_p and rev_p > 0) else None
    if gm is not None and gm_p is not None and gm > gm_p:
        score += 1; factors.append("F8:GM↑")

    at_ = rev / ta if (rev is not None and ta and ta > 0) else None
    at_p = rev_p / ta_p2 if (rev_p is not None and ta_p2 and ta_p2 > 0) else None
    if at_ is not None and at_p is not None and at_ > at_p:
        score += 1; factors.append("F9:asset_turn↑")

    return score, factors


def compute_moat_score(m: IntrinsicMetrics) -> tuple[float, list[str]]:
    """Moat proxy (0-10): pricing power + capital efficiency + asset-light + R&D."""
    score = 0.0
    signals: list[str] = []
    if m.gross_margin is not None:
        if m.gross_margin > 0.60:
            score += 3.0; signals.append("GM>60%")
        elif m.gross_margin > 0.40:
            score += 2.0; signals.append("GM>40%")
        elif m.gross_margin > 0.25:
            score += 1.0
    if m.roic is not None:
        if m.roic > 0.25:
            score += 3.0; signals.append("ROIC>25%")
        elif m.roic > 0.15:
            score += 2.0; signals.append("ROIC>15%")
        elif m.roic > 0.08:
            score += 1.0
    if m.capex_revenue is not None:
        if m.capex_revenue < 0.03:
            score += 1.5; signals.append("asset-light")
        elif m.capex_revenue < 0.07:
            score += 0.5
    if m.rd_revenue is not None and 0.05 <= m.rd_revenue <= 0.20:
        score += 0.5; signals.append("R&D")
    total_ret = (m.dividend_yield or 0) + (m.buyback_yield or 0)
    if total_ret > 0.05:
        score += 1.0; signals.append("shareholder_ret")
    return round(min(score, 10.0), 1), signals


def compute_dcf_upside(m: IntrinsicMetrics, info: dict, wacc: float) -> Optional[float]:
    """Simple 5y DCF + terminal: returns % upside vs market cap. Crude but directional."""
    try:
        mc = info.get("marketCap")
        rev = info.get("totalRevenue") or info.get("revenue")
        if not mc or not rev or mc <= 0 or rev <= 0:
            return None
        if m.fcf_margin is None or m.fcf_margin <= 0:
            return None
        fcf = m.fcf_margin * rev
        g_est = min(abs(m.price_cagr_5y or 0.05), 0.15)
        g_term = min(CONFIG["g_terminal_max"], g_est * 0.30)
        if wacc <= g_term:
            return None
        pv = sum(fcf * (1 + g_est) ** yr / (1 + wacc) ** yr for yr in range(1, 6))
        terminal_pv = (fcf * (1 + g_est) ** 5 * (1 + g_term) / (wacc - g_term)) / (1 + wacc) ** 5
        return round((pv + terminal_pv - mc) / mc, 3)
    except Exception:
        return None


def compute_filiera_tag(sector: str, industry: str) -> Optional[str]:
    """Map sector/industry → strategic supply chain theme (filiera)."""
    combined = f"{industry} {sector}".lower()
    for key, tag in FILIERE_STRATEGIC.items():
        if key.lower() in combined:
            return tag
    return None


def compute_earnings_acceleration(quarterly_fin) -> Optional[float]:
    """YoY revenue growth: latest quarter vs prior quarter. Positive = accelerating."""
    if quarterly_fin is None or quarterly_fin.empty:
        return None
    try:
        for alias in ["Total Revenue", "Revenue"]:
            if alias in quarterly_fin.index:
                rev = quarterly_fin.loc[alias]
                if len(rev) >= 8:
                    vals = [float(v) if pd.notna(v) else None for v in rev.iloc[:8]]
                    r0, r4, r1, r5 = vals[0], vals[4], vals[1], vals[5]
                    if all(v and v > 0 for v in [r0, r4, r1, r5]):
                        yoy_now = (r0 - r4) / r4
                        yoy_prev = (r1 - r5) / r5
                        return round(yoy_now - yoy_prev, 4)
    except Exception:
        pass
    return None


# =============================================================================
# SEZIONE 7 — TILT STRATEGICI
# =============================================================================

def tag_strategy(cand, hist, earnings_dates):
    tags = []
    m = cand.metrics
    if (m.dividend_yield and m.dividend_yield > 0.04
            and m.payout_ratio is not None and m.payout_ratio < 0.80
            and cand.pe_ratio is not None and cand.pe_ratio < 18
            and m.net_margin is not None and m.net_margin > 0.05
            and (m.debt_to_equity is None or m.debt_to_equity < 1.5)):
        tags.append("income")
    if earnings_dates is not None and not earnings_dates.empty and hist is not None:
        try:
            ed = (earnings_dates.dropna(subset=["Surprise(%)"])
                  if "Surprise(%)" in earnings_dates.columns else None)
            if ed is not None and not ed.empty:
                last = ed.iloc[0]
                surp = last.get("Surprise(%)")
                date = last.name
                if surp is not None and abs(surp) > 5:
                    cutoff = pd.Timestamp(date).tz_localize(None) if hasattr(date, "tz_localize") else pd.Timestamp(date)
                    h2 = hist.copy()
                    h2.index = h2.index.tz_localize(None) if h2.index.tz else h2.index
                    post = h2[h2.index >= cutoff]
                    if len(post) >= 5:
                        move = (post["Close"].iloc[min(4, len(post)-1)] - post["Close"].iloc[0]) / post["Close"].iloc[0]
                        if surp > 5 and abs(move) < 0.03:
                            tags.append("post_news_bull")
                        elif surp < -5 and abs(move) < 0.03:
                            tags.append("post_news_bear")
        except Exception:
            pass
    if (m.operating_margin and m.operating_margin > 0.15 and m.roic and m.roic > 0.12
            and (m.debt_to_equity is None or m.debt_to_equity < 1.0)
            and cand.warning_count <= 1):
        tags.append("quality")
    return tags


def compute_composite_score(c):
    weights = {
        "gross_margin": (15, 0.5), "operating_margin": (25, 0.20),
        "net_margin": (18, 0.10), "fcf_margin": (22, 0.10),
        "roic": (15, 0.15), "roe": (3, 0.15), "roa": (5, 0.10),
        "dividend_yield": (16, 0.04), "buyback_yield": (5, 0.03),
        "price_cagr_5y": (5, 0.10),
    }
    tw = ts = 0
    for name, (w, target) in weights.items():
        v = getattr(c.metrics, name)
        if v is None:
            continue
        s = min(max(v / target, 0), 2) / 2
        ts += w * s
        tw += w
    if tw == 0:
        return 0.0
    raw = ts / tw * 100 - c.warning_count * 3
    # Piotroski bonus/malus
    if c.piotroski_f is not None:
        if c.piotroski_f >= 8:
            raw += 10
        elif c.piotroski_f >= 6:
            raw += 5
        elif c.piotroski_f < 4:
            raw -= 5
    # Moat bonus (0-10 scale → max +15 pts)
    if c.moat_score is not None:
        raw += c.moat_score * 1.5
    # DCF upside bonus
    if c.dcf_upside_pct is not None and c.dcf_upside_pct > 0.10:
        raw += min(c.dcf_upside_pct * 20, 10)
    # Filiera strategica bonus
    if c.filiera_tag:
        raw += 5
    # Earnings acceleration bonus
    if c.earnings_acceleration is not None and c.earnings_acceleration > 0.05:
        raw += 5

    # EV/EBITDA: <8 = molto conveniente, >20 = caro
    ev_eb = c.metrics.ev_ebitda
    if ev_eb is not None and ev_eb > 0:
        if ev_eb < 8:
            raw += 8
        elif ev_eb < 12:
            raw += 4
        elif ev_eb > 20:
            raw -= 4

    # FCF yield: rendimento reale per l'azionista
    fcf_y = c.metrics.fcf_yield
    if fcf_y is not None:
        if fcf_y > 0.08:
            raw += 8
        elif fcf_y > 0.05:
            raw += 4
        elif fcf_y > 0.03:
            raw += 2
        elif fcf_y < 0:
            raw -= 3

    # P/B: sotto book = margine di sicurezza
    pb = c.metrics.pb_ratio
    if pb is not None and pb > 0:
        if pb < 1.0:
            raw += 6
        elif pb < 1.5:
            raw += 3
        elif pb > 4.0:
            raw -= 2

    # P/S: utile per growth e loss-making
    ps = c.metrics.ps_ratio
    if ps is not None and ps > 0:
        if ps < 1.0:
            raw += 4
        elif ps < 2.0:
            raw += 2
        elif ps > 8.0:
            raw -= 3

    return round(max(0, min(100, raw)), 1)


# =============================================================================
# SEZIONE 7.5 — MVF v3.0 VALUATION (5 modelli + scoring + confidence)
# =============================================================================

def _series_to_list(df, row_name, n: int = 5) -> list:
    """Estrae una serie storica da financials/cashflow come lista (ultimo→primo)."""
    if df is None or df.empty:
        return []
    aliases = {
        "Total Revenue": ["Total Revenue", "Revenue"],
        "Net Income": ["Net Income"],
        "Free Cash Flow": ["Free Cash Flow"],
        "Operating Income": ["Operating Income", "EBIT"],
        "Working Capital": ["Working Capital"],
    }
    for key in aliases.get(row_name, [row_name]):
        if key in df.index:
            vals = df.loc[key].head(n).tolist()
            return [float(v) if pd.notna(v) else None for v in vals]
    return []


COVERAGE_ALERT_THRESHOLD = 0.40   # scostamento oltre il quale allertare

# Lo storico di copertura DEVE sopravvivere tra i run, altrimenti la media
# mobile riparte da zero ogni mattina e l'allerta non puo' scattare mai: e'
# successo davvero, il crollo da 383 a 88 candidati e' passato inosservato.
# Vive in una cartella dedicata perche' data/screener_results/ contiene gli
# output giornalieri, che non ha senso mettere in cache.
# Ancorata al file, non alla directory di lavoro: lo screener viene lanciato
# sia da rassegna-stampa/ sia come subprocess da briefing_pipeline.py.
_SCREENER_DIR = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("SCREENER_STATE_DIR",
                                _SCREENER_DIR / "data" / "state"))


def _log_coverage(n_candidates: int, out_dir=None) -> None:
    """Registra la copertura del run e allerta se si discosta dalla storia.

    yfinance degrada in silenzio: sotto rate limiting restituisce risposte
    vuote, non eccezioni. Un run che analizza un terzo dei titoli abituali
    produce un output dall'aria normale. Questo confronto e' l'unico modo
    per accorgersene senza leggere i log riga per riga.
    """
    try:
        hist_path = STATE_DIR / "coverage_history.json"
        # Migrazione dalla vecchia posizione, se lo storico esiste già lì.
        if not hist_path.exists() and out_dir:
            legacy = Path(out_dir) / "coverage_history.json"
            if legacy.exists():
                hist_path.parent.mkdir(parents=True, exist_ok=True)
                hist_path.write_text(legacy.read_text())
        history = []
        if hist_path.exists():
            history = json.loads(hist_path.read_text())
        prev = [h["candidates"] for h in history[-10:] if h.get("candidates")]

        if prev:
            avg = sum(prev) / len(prev)
            if avg > 0:
                delta = (n_candidates - avg) / avg
                if delta < -COVERAGE_ALERT_THRESHOLD:
                    log.warning(
                        "COPERTURA ANOMALA: %d candidati contro una media di "
                        "%.0f sugli ultimi %d run (%.0f%%). Probabile "
                        "degrado silenzioso della fonte dati: il briefing di "
                        "oggi NON e' confrontabile con i precedenti.",
                        n_candidates, avg, len(prev), delta * 100)
                elif delta > COVERAGE_ALERT_THRESHOLD:
                    log.info(
                        "Copertura in forte aumento: %d candidati contro una "
                        "media di %.0f (+%.0f%%).",
                        n_candidates, avg, delta * 100)
                else:
                    log.info("Copertura nella norma: %d candidati (media %.0f).",
                             n_candidates, avg)

        history.append({
            "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "candidates": n_candidates,
            "mvf_version": mvf.MVF_VERSION,
            # Il conteggio dei rate limit va accanto alla copertura: senza,
            # un calo resta ambiguo fra mercato povero e fonte che rifiuta.
            "rate_limited": YF_HEALTH.rate_limited,
            "yf_ok": YF_HEALTH.ok,
        })
        hist_path.parent.mkdir(parents=True, exist_ok=True)
        hist_path.write_text(json.dumps(history[-60:], indent=2))
        log.info("Storico copertura: %d run registrati in %s",
                 len(history), hist_path)
    except Exception as e:
        log.warning("Log di copertura non riuscito: %s", e)


def _country_for_tax(ticker: str, market: str, info: Optional[dict] = None) -> str:
    """Paese che fissa la ritenuta alla fonte (MVF Sez. 7).

    Conta il DOMICILIO della societa', non la borsa: Repsol quotata a
    Francoforte (REP.DE) paga la ritenuta spagnola, non quella tedesca. Il
    campo `country` di Yahoo e' il domicilio; senza, si ricade sul suffisso.
    """
    dom = costi.paese_da_nome((info or {}).get("country", ""))
    return dom or costi.paese_da_ticker(ticker, market) or market


def apply_mvf_valuation(c, data: dict, market: str) -> None:
    """Applica MVF v4.1 a un candidato. Modifica c in-place.

    Catena v4.1:
      STEP 0  routing di classe -> se non common, nessun voto (motore dedicato
              non disponibile in regime S)
      1-7     WACC, 5 modelli, scenari, sensitivity, variation, CS
      8       Voto MVF /1000 su base 280 (metriche a bande incluse)
      9       Red flag + GATE di qualita' G1-G6
      10      IQI -> MoS_base, CS -> overlay, prezzo ideale
      11      Riconciliazione Voto <-> IQI, rendimento netto Italia
    """
    info = data["info"]
    fin = data["financials"]
    bs = data["balance_sheet"]
    cf = data["cashflow"]
    dividends = data["dividends"]
    hist = data["history"]

    notes = []

    # === STEP 0: routing di classe (MVF Sez. 2) ===
    routing = mvf.classify_instrument(
        c.sector, c.industry, c.name, c.ticker, info.get("quoteType"))
    c.instrument_class = routing.instrument_class
    c.instrument_base = routing.base
    if not routing.engine_available:
        # Classe rilevata ma motore dedicato non implementato in regime S.
        # Nessun voto: il motore common userebbe metriche non pertinenti.
        c.mvf_vote_1000 = None
        c.mvf_engine_note = routing.notes[0] if routing.notes else ""
        c.mvf_valuation = {
            "mvf_version": mvf.MVF_VERSION,
            "execution_regime": mvf.EXECUTION_REGIME,
            "instrument_class": routing.instrument_class,
            "base": routing.base,
            "engine_available": False,
            "notes": routing.notes,
        }
        return

    # === STEP 1: WACC via CAPM esteso ===
    beta = info.get("beta")
    re_, beta_used = mvf.compute_cost_of_equity(market, beta)
    mc = info.get("marketCap") or 0
    total_debt = safe_row(bs, "Total Debt") or 0
    interest_exp = safe_row(fin, "Interest Expense")
    if interest_exp is None:
        interest_exp = abs(safe_row(fin, "Interest Expense Non Operating") or 0)
    tax_rate = c.metrics.tax_rate
    wacc, rd_at = mvf.compute_wacc(mc, total_debt, interest_exp, tax_rate, re_)
    if wacc is None:
        wacc = re_  # fallback

    # === STEP 2: ROIC − WACC (Economic Spread) ===
    economic_spread = None
    es_neg_2y = False
    if c.metrics.roic is not None and wacc is not None:
        economic_spread = c.metrics.roic - wacc
        # Proxy 2y: se ROIC corrente < WACC E earnings_acceleration negativo
        # → assumiamo 2y negativi (proxy semplice senza riproiezione storica WACC)
        if economic_spread < 0 and (c.earnings_acceleration or 0) < 0:
            es_neg_2y = True

    # === STEP 3: Dati per modelli di valutazione ===
    shares = info.get("sharesOutstanding") or 1
    cash = safe_row(bs, "Cash And Cash Equivalents") or 0
    net_debt = total_debt - cash
    fcf_0 = safe_row(cf, "Free Cash Flow")
    fcf_series = _series_to_list(cf, "Free Cash Flow", 5)
    rev_series = _series_to_list(fin, "Total Revenue", 5)
    nm_series = []
    if rev_series:
        ni_series = _series_to_list(fin, "Net Income", 5)
        for i, ni in enumerate(ni_series):
            if i < len(rev_series) and rev_series[i] and rev_series[i] > 0 and ni is not None:
                nm_series.append(ni / rev_series[i])
            else:
                nm_series.append(None)
    eps = info.get("trailingEps")
    eps_5y_growth = None
    earnings_growth_info = info.get("earningsGrowth") or info.get("earningsQuarterlyGrowth")
    if earnings_growth_info is not None:
        eps_5y_growth = earnings_growth_info

    # Operating income normalizzato per EPV (media ultimi 5 anni)
    oi_series = _series_to_list(fin, "Operating Income", 5)
    clean_oi = [v for v in oi_series if v is not None and v > 0]
    oi_norm = sum(clean_oi) / len(clean_oi) if clean_oi else None

    # Dividendi
    d0 = info.get("trailingAnnualDividendRate") or 0
    has_div = d0 > 0
    g_div_5y = c.metrics.dividend_growth_5y
    # g sostenibile = ROE × (1 - payout)
    payout = c.metrics.payout_ratio
    g_sost = None
    if c.metrics.roe is not None and payout is not None:
        g_sost = c.metrics.roe * (1 - payout)
    g_div = None
    if g_div_5y is not None and g_sost is not None:
        g_div = min(g_div_5y, g_sost, 0.04)
    elif g_div_5y is not None:
        g_div = min(g_div_5y, 0.04)
    elif g_sost is not None:
        g_div = min(g_sost, 0.04)

    # === STEP 4: 5 modelli ===
    is_us = market == "US"
    val = mvf.MVFValuation()
    val.wacc = round(wacc, 4) if wacc else None
    val.cost_of_equity = round(re_, 4)
    val.cost_of_debt_at = round(rd_at, 4) if rd_at else None
    val.beta_used = round(beta_used, 2)
    val.economic_spread = round(economic_spread, 4) if economic_spread is not None else None
    val.economic_spread_negative_2y = es_neg_2y

    # Graham
    val.graham_fv = round(mvf.graham_fair_value(eps, eps_5y_growth, market, is_us) or 0, 2) or None
    if val.graham_fv == 0:
        val.graham_fv = None

    # DDM (solo se paga dividendi)
    if has_div and g_div is not None:
        val.ddm_1stage_fv = mvf.ddm_1stage(d0, g_div, re_)
        if val.ddm_1stage_fv:
            val.ddm_1stage_fv = round(val.ddm_1stage_fv, 2)
        if g_div_5y is not None:
            g1 = min(g_div_5y, 0.15)
            g2 = min(g_sost or 0.03, 0.04) if g_sost else 0.03
            val.ddm_2stage_fv = mvf.ddm_2stage(d0, g1, g2, re_)
            if val.ddm_2stage_fv:
                val.ddm_2stage_fv = round(val.ddm_2stage_fv, 2)

    # DCF 2-stage 10y
    g1_dcf = None
    if eps_5y_growth is not None:
        g1_dcf = min(max(eps_5y_growth, -0.05), 0.20)
    elif c.metrics.price_cagr_5y is not None:
        g1_dcf = min(max(c.metrics.price_cagr_5y * 0.7, -0.05), 0.15)
    else:
        g1_dcf = 0.05
    g_term = min(0.02, mvf.RISK_FREE_RATE.get(market, 0.04))

    if fcf_0 and fcf_0 > 0 and wacc and wacc > g_term:
        val.dcf_2stage_fv = mvf.dcf_2stage(fcf_0, g1_dcf, g_term, wacc, shares, net_debt)
        if val.dcf_2stage_fv:
            val.dcf_2stage_fv = round(val.dcf_2stage_fv, 2)
        # Sensitivity 5x5
        val.dcf_sensitivity = mvf.dcf_sensitivity_table(
            fcf_0, g1_dcf, wacc, g_term, shares, net_debt)
        # Scenari
        bull, base, bear, exp = mvf.scenario_analysis(
            fcf_0, g1_dcf, wacc, shares, net_debt, g_term)
        val.bull_fv = round(bull, 2) if bull else None
        val.base_fv = round(base, 2) if base else None
        val.bear_fv = round(bear, 2) if bear else None
        val.expected_fv = round(exp, 2) if exp else None
        # Reverse DCF
        val.reverse_dcf_implied_g = mvf.reverse_dcf_implied_growth(
            mc, net_debt, fcf_0, wacc, g_term)

    # EPV
    if oi_norm and wacc:
        val.epv_fv = mvf.epv_fair_value(oi_norm, tax_rate, wacc, shares, net_debt)
        if val.epv_fv:
            val.epv_fv = round(val.epv_fv, 2)

    # === STEP 5: Media ponderata + MoS + prezzo ideale ===
    sector_class = mvf.classify_sector_for_weights(
        c.sector, c.industry, has_div, fcf_0 is not None and fcf_0 < 0)
    val.weights_regime = sector_class
    model_fvs = {
        "graham": val.graham_fv,
        "ddm_1stage": val.ddm_1stage_fv,
        "ddm_2stage": val.ddm_2stage_fv,
        "dcf": val.dcf_2stage_fv,
        "epv": val.epv_fv,
    }
    wfv, model_weights, disp_info = mvf.weighted_fair_value(model_fvs, sector_class)
    val.weighted_fair_value = wfv
    val.model_weights = {k: round(v, 2) for k, v in model_weights.items()}
    val.model_dispersion_pct = disp_info.get("dispersion_pct")
    val.dispersion_flag = disp_info.get("flag", "")

    # check dispersione fair value
    clean_fvs = [v for v in [val.graham_fv, val.ddm_2stage_fv or val.ddm_1stage_fv,
                              val.dcf_2stage_fv, val.epv_fv] if v is not None and v > 0]
    if len(clean_fvs) >= 2:
        import statistics as st
        med = st.median(clean_fvs)
        if med > 0:
            max_dev = max(abs(v - med) / med for v in clean_fvs)
            if max_dev > 0.30:
                notes.append(f"divergenza fair value {max_dev:.0%}")

    # Upside vs current price
    if wfv and c.price and c.price > 0:
        val.upside_at_current_pct = round((wfv - c.price) / c.price, 4)

    val.notes = notes

    # === STEP 6: Variation % 5y per metriche chiave ===
    var = mvf.VariationMetrics()
    gp_series = _series_to_list(fin, "Gross Profit", 5)
    gm_series = []
    for i, gp in enumerate(gp_series):
        if i < len(rev_series) and rev_series[i] and rev_series[i] > 0 and gp is not None:
            gm_series.append(gp / rev_series[i])
        else:
            gm_series.append(None)
    var.gross_margin_var, _ = mvf.compute_variation_pct(gm_series)
    var.net_margin_var, var.years_used = mvf.compute_variation_pct(nm_series)
    # FCF margin series
    fcfm_series = []
    for i, fcfv in enumerate(fcf_series):
        if i < len(rev_series) and rev_series[i] and rev_series[i] > 0 and fcfv is not None:
            fcfm_series.append(fcfv / rev_series[i])
        else:
            fcfm_series.append(None)
    var.fcf_margin_var, _ = mvf.compute_variation_pct(fcfm_series)

    c.variation_5y = asdict(var)

    # === STEP 8: Voto MVF /1000 con il motore a bande v4.5.1 ===
    metrics_dict = asdict(c.metrics)
    metrics_dict["altman_z"] = c.metrics.altman_z
    metrics_dict["earnings_quality"] = c.metrics.cash_conversion_ratio
    metrics_dict["moat_score"] = c.moat_score
    metrics_dict["insider_trading"] = info.get("heldPercentInsiders", 0) or 0
    ddm_used = val.ddm_2stage_fv is not None or val.ddm_1stage_fv is not None

    # Metriche a bande (MVF Sez. 3 B-bis) con i rispettivi guard
    eps_series = _series_to_list(fin, "Diluted EPS", 5)
    if not [v for v in eps_series if v is not None]:
        eps_series = _series_to_list(fin, "Basic EPS", 5)
    eps_cagr, _ = mvf.compute_cagr(eps_series)
    ni_series = _series_to_list(fin, "Net Income", 5)
    ni_cagr, _ = mvf.compute_cagr(ni_series)
    ni_flat_or_down = (ni_cagr is not None and eps_cagr is not None
                       and ni_cagr < 0.02 and eps_cagr > ni_cagr + 0.03)

    shares_series = _series_to_list(bs, "Ordinary Shares Number", 5)
    fcf_ps_series = []
    for i, f in enumerate(fcf_series):
        if (i < len(shares_series) and shares_series[i]
                and shares_series[i] > 0 and f is not None):
            fcf_ps_series.append(f / shares_series[i])
        else:
            fcf_ps_series.append(None)
    fcf_ps_cagr, _ = mvf.compute_cagr(fcf_ps_series)
    fcf_agg_cagr, _ = mvf.compute_cagr(fcf_series)
    fcf_agg_flat = (fcf_agg_cagr is not None and fcf_ps_cagr is not None
                    and fcf_agg_cagr < 0.02 and fcf_ps_cagr > fcf_agg_cagr + 0.03)

    pe_hist_median = None
    fwd_pe = info.get("forwardPE")
    # Yahoo a volte restituisce la stringa "Infinity" (2020.OL)
    fwd_pe = fwd_pe if isinstance(fwd_pe, (int, float)) and not isinstance(fwd_pe, bool) \
        and fwd_pe == fwd_pe and fwd_pe != float("inf") else None
    trail_pe = c.pe_ratio
    if trail_pe and fwd_pe and fwd_pe > 0:
        pe_hist_median = (trail_pe + fwd_pe) / 2  # proxy grezzo, regime S
    pe_peer = getattr(c, "sector_median_pe", None)
    deteriorating = bool(
        (c.metrics.net_margin is not None and c.metrics.net_margin < 0)
        or (ni_cagr is not None and ni_cagr < -0.05))

    banded = {
        "eps_growth": mvf.eps_growth_band(eps_cagr, ni_flat_or_down),
        "eps_growth_raw": eps_cagr,
        "fcf_per_share_growth": mvf.fcf_per_share_growth_band(
            fcf_ps_cagr, fcf_agg_flat),
        "fcf_per_share_growth_raw": fcf_ps_cagr,
        "multiple_expansion": mvf.multiple_expansion_band(
            trail_pe, pe_hist_median, pe_peer,
            eps_stable_or_growing=(eps_cagr is not None and eps_cagr >= 0),
            fundamentals_deteriorating=deteriorating),
        "multiple_expansion_raw": trail_pe,
    }

    # Motore a bande MVF v4.5.1 (mvf_bande/mvf_metriche): classe di voto dal
    # sector_class dei modelli di valore, livelli dai bilanci, voto sul peso
    # delle sole metriche disponibili.
    altman_exempt = sector_class in {"bank", "insurance", "reit", "utility"}
    classe_voto = mvm.classe_di_voto(sector_class, c.industry or "")
    dy_v = c.metrics.dividend_yield or 0
    ddm_sign = bool(ddm_used and dy_v >= 0.015 and (payout or 0) >= 0.25)
    costr = mvm.costruisci(
        classe_voto, info, fin, bs, cf, dividends, metrics_dict,
        wacc, re_, c.sector or "", c.industry or "", market,
        moat_rating=moat_mod.rating(c.ticker),
        mediana_op_margin=MEDIANE_OPM.get((META_UNIVERSO.get(c.ticker) or {}).get("famiglia")),
        ddm_significativo=ddm_sign,
        multiple_expansion_frac=banded.get("multiple_expansion"))
    ctxm = costr["ctx"]
    esito = mb.calcola_voto(
        classe_voto, costr["livelli"],
        ha_dividendo=bool(ctxm.get("ha_dividendo")),
        ddm_significativo=ddm_sign,
        rd_materiale=bool(ctxm.get("rd_materiale")),
        altman_z=ctxm.get("altman_z"), altman_modello=ctxm.get("altman_modello", "Z"),
        altman_esente=classe_voto != "common",
        valori=costr["valori"], frazioni_dirette=costr["frazioni"])
    mvf_vote = esito.voto_1000
    c.mvf_vote_1000 = mvf_vote
    c.mvf_vote_100 = round(mvf_vote / 10, 1) if mvf_vote else None  # compat
    c.mvf_scoring = {
        "versione": mb.VERSIONE, "regime": mb.REGIME, "classe_voto": classe_voto,
        "base_nominale": esito.base_nominale, "copertura": esito.copertura,
        "voto_parziale": esito.parziale, "metriche_omesse": esito.omesse,
        "dettaglio": esito.dettaglio, "note": esito.note,
        "moat": ctxm.get("moat"),
    }

    # === STEP 7: controllo incrociato EDGAR + Confidence Score ===
    # Il DIP (Sez. 6-bis) impone primary-first: per gli emittenti SEC il
    # riscontro XBRL porta il dato da [V] a [P]; un conflitto material lo
    # degrada a [U], perche' due fonti discordi valgono meno di una sola non
    # verificata. Fuori dal perimetro SEC il tag resta [V].
    cross_checked = False
    cross_agrees = None
    if EDGAR_OK:
        yf_for_check = {
            "revenue": rev_series[0] if rev_series else None,
            "net_income": safe_row(fin, "Net Income"),
            "operating_income": safe_row(fin, "Operating Income"),
            "assets": safe_row(bs, "Total Assets"),
            "equity": safe_row(bs, "Stockholders Equity"),
            "operating_cash_flow": safe_row(cf, "Operating Cash Flow"),
            "net_margin": c.metrics.net_margin,
            "operating_margin": c.metrics.operating_margin,
            "roe": c.metrics.roe,
        }
        yf_for_check = {k: v for k, v in yf_for_check.items() if v is not None}
        xc = edgar.verify_ticker(c.ticker, yf_for_check)
        c.edgar_cross_check = {
            "verdict": xc.verdict, "checked": xc.checked,
            "matched": xc.matched, "mismatched": xc.mismatched,
            "notes": xc.notes,
        }
        if xc.verdict in ("agree", "conflict"):
            cross_checked = True
            cross_agrees = xc.agrees
            if xc.verdict == "conflict":
                notes.append(
                    f"EDGAR in conflitto: {xc.mismatched}/{xc.checked} campi "
                    f"fuori tolleranza")

    completeness = sum(1 for v in [c.metrics.gross_margin, c.metrics.operating_margin,
                                    c.metrics.net_margin, c.metrics.roic,
                                    c.metrics.fcf_margin, c.metrics.roe, eps,
                                    fcf_0, total_debt] if v is not None) / 9
    cs = mvf.compute_confidence_score(
        completeness, fcf_series, c.sector,
        [val.graham_fv, val.ddm_2stage_fv or val.ddm_1stage_fv,
         val.dcf_2stage_fv, val.epv_fv],
        has_quality_audit=True,
        source_tag="V",
        cross_checked=cross_checked,
        cross_check_agrees=cross_agrees,
        omitted_core_metrics=esito.omesse_core)
    c.confidence_score = asdict(cs)

    # === STEP 9: Red Flags ===
    goodwill = safe_row(bs, "Goodwill")
    equity = safe_row(bs, "Stockholders Equity")
    is_tech = "Technology" in (c.sector or "")
    wc_series = []
    ca_series = _series_to_list(bs, "Current Assets", 5)
    cl_series = _series_to_list(bs, "Current Liabilities", 5)
    for i in range(min(len(ca_series), len(cl_series))):
        if ca_series[i] is not None and cl_series[i] is not None:
            wc_series.append(ca_series[i] - cl_series[i])
        else:
            wc_series.append(None)
    sh_now = info.get("sharesOutstanding")
    sh_old = info.get("floatShares")
    share_dilution = ((sh_now - sh_old) / sh_old) if (sh_now and sh_old and sh_old > 0) else None
    rf = mvf.detect_red_flags(
        metrics=metrics_dict, altman_z=c.metrics.altman_z,
        fcf_series=fcf_series, net_margin_series=nm_series,
        economic_spread_neg_2y=es_neg_2y, goodwill=goodwill, equity=equity,
        is_tech=is_tech, revenue_series=rev_series,
        accruals=c.metrics.accruals_ratio, ccr=c.metrics.cash_conversion_ratio,
        share_dilution=share_dilution, payout=payout, roe=c.metrics.roe,
        cost_of_equity=re_, working_capital_series=wc_series)
    c.mvf_red_flags = {
        "critical": [k for k, v in asdict(rf).items() if v is True
                     and k in ["altman_z_danger", "fcf_negative_3y", "de_above_3",
                               "net_margin_negative_2y", "economic_spread_negative_2y",
                               "goodwill_over_50pct_equity", "sbc_over_8pct_tech"]],
        "warning": [k for k, v in asdict(rf).items() if v is True
                    and k in ["altman_z_grey", "fcf_negative_1y", "payout_above_100",
                              "revenue_decline_2y", "insider_selling",
                              "roe_below_capm", "accruals_above_10pct",
                              "ccr_below_05", "tax_rate_volatile_low",
                              "wc_growth_above_revenue", "share_dilution_above_3pct"]],
    }

    # === STEP 9-bis: GATE DI QUALITA' G1-G6 (MVF Sez. 8-bis) ===
    ebitda = safe_row(fin, "EBITDA") or safe_row(fin, "Normalized EBITDA")
    nde = (net_debt / ebitda) if (ebitda and ebitda > 0 and net_debt) else None
    ebit = safe_row(fin, "EBIT") or safe_row(fin, "Operating Income")
    int_cov = (abs(ebit) / abs(interest_exp)
               if (ebit and interest_exp and interest_exp != 0) else None)
    # secondo segnale per G5: conferma multi-segnale, mai un segnale isolato
    second_signal = bool(rf.fcf_negative_3y or rf.net_margin_negative_2y
                         or rf.de_above_3 or rf.economic_spread_negative_2y)
    is_saas = "software" in (c.industry or "").lower()
    gates = mvf.evaluate_quality_gates(
        fcf_series=fcf_series,
        economic_spread_history=None,
        economic_spread=economic_spread,
        net_debt_ebitda=nde,
        net_debt_ebitda_rising=False,
        interest_coverage=int_cov,
        share_dilution_3y=share_dilution,
        sbc_revenue=c.metrics.sbc_revenue,
        altman_z=c.metrics.altman_z,
        sector_class=sector_class,
        second_signal=second_signal,
        is_saas_growth=is_saas)
    c.quality_gates = asdict(gates)
    # Senza la riga "Total Debt" il debito vale 0 e il debito netto diventa
    # -cassa: un'azienda indebitata sembrerebbe a cassa netta. Per il
    # bilancio fortezza un dato mancante resta mancante (riserva: TradingView).
    debito_noto = safe_row(bs, "Total Debt") is not None
    c.solidita = {
        "net_debt": net_debt if debito_noto else None,
        "net_debt_ebitda": (round(net_debt / ebitda, 3)
                            if (debito_noto and ebitda and ebitda > 0) else None),
        "interest_coverage": round(int_cov, 2) if int_cov is not None else None,
    }

    # === STEP 10: IQI -> MoS_base, CS -> overlay, prezzo ideale ===
    div_years = None
    if has_div:
        clean_div = [v for v in _series_to_list(fin, "Net Income", 5) if v]
        div_years = 5 if (c.metrics.dividend_growth_5y is not None) else 2
    # Moat per l'IQI: il livello del motore a bande (rating Morningstar se c'e',
    # altrimenti test numerico) ha la precedenza sul vecchio proxy.
    liv_moat = costr["livelli"].get("moat")
    if liv_moat is not None:
        moat_proxy = (10.0, 7.5, 5.0, 2.5, 0.0)[liv_moat]
        moat_fonte = "morningstar" if (ctxm.get("moat") or {}).get("rating") else "numerico"
    else:
        moat_proxy = mvf.moat_proxy_score(
            c.metrics.operating_margin, c.metrics.roic, c.metrics.gross_margin,
            economic_spread)
        moat_fonte = "proxy"
    iqi = mvf.compute_iqi(
        metrics_dict, c.metrics.altman_z, economic_spread, wacc, moat_proxy,
        dividend_years=div_years,
        has_buyback=bool(c.metrics.buyback_yield and c.metrics.buyback_yield > 0),
        fcf_series=fcf_series, margin_series=nm_series,
        pe_current=trail_pe, pe_historical_median=pe_hist_median,
        pe_peer_median=pe_peer,
        tsr_forward=(val.upside_at_current_pct / 5
                     if val.upside_at_current_pct else None),
        growth_expected=eps_cagr, growth_from_buyback=ni_flat_or_down,
        interest_coverage=int_cov, net_debt_ebitda=nde,
        altman_exempt=altman_exempt, forward_is_estimate=True,
        moat_source=moat_fonte)
    c.iqi_score = asdict(iqi)

    mos, mos_detail = mvf.compute_final_mos(iqi, cs, gates)
    val.margin_of_safety_pct = mos
    val.mos_base_pct = mos_detail.get("mos_base")
    val.mos_overlay_pct = mos_detail.get("overlay")
    val.abstain = mos_detail.get("abstain", False)
    val.abstain_reason = mos_detail.get("reason", "")
    val.notes.extend(mos_detail.get("notes", []))
    if wfv and wfv > 0 and mos is not None:
        val.ideal_purchase_price = mvf.ideal_purchase_price(wfv, mos)

    # === STEP 11: riconciliazione Voto <-> IQI + rendimento netto Italia ===
    c.mvf_iqi_reconciliation = mvf.reconcile_mvf_iqi(mvf_vote, iqi.total)
    country = _country_for_tax(c.ticker, c.market, info)
    c.net_yield = asdict(mvf.compute_net_yield(
        c.metrics.dividend_yield, country, routing.instrument_class))

    # La classe che vale per il voto e' quella del motore a bande (banca,
    # assicurazione, utility, REIT), non il routing grezzo: la base cambia.
    c.instrument_class = classe_voto
    c.instrument_base = (c.mvf_scoring or {}).get("base_nominale", routing.base)
    val.instrument_class = classe_voto
    val.base = c.instrument_base
    c.mvf_valuation = asdict(val)
    c.intrinsic_value = wfv
    c.ideal_purchase_price_mos = val.ideal_purchase_price
    c.margin_of_safety_pct = mos


# =============================================================================
# SEZIONE 8 — PIPELINE
# =============================================================================

def _refresh_yfinance_session(attempts: int = 3, force: bool = False) -> bool:
    """Forza un nuovo crumb Yahoo Finance per evitare errori 401.

    Il crumb (token di sessione) si invalida dopo molte richieste parallele e
    da quel momento OGNI chiamata risponde 401 Unauthorized. yfinance non lo
    rigenera da solo: lo tiene in un singleton YfData, quindi finché quel
    singleton vive la sessione resta morta per tutto il processo.

    La versione precedente azzerava attributi su yfinance.utils e
    yfinance.base che in 0.2.x non esistono più: non resettava nulla, non
    verificava nulla e loggava l'esito a debug. Il risultato è che Tier 2 e
    Tier 3 giravano su una sessione morta e rendevano zero candidati su
    centinaia di ticker, senza che nel log comparisse una causa.

    Qui si distrugge il singleton, si verifica che la sessione nuova risponda
    davvero, e si ritorna l'esito al chiamante.

    ATTENZIONE all'ordine, che nel run #140 e' costato Tier 2 e Tier 3.
    Distruggere il singleton obbliga yfinance a rifare l'handshake
    cookie+crumb, e proprio quell'handshake e' cio' che Yahoo limita dopo
    qualche migliaio di richieste: le chiamate dati passavano ancora
    (1.102 risposte piene, zero rifiuti), ma il nuovo handshake veniva
    respinto tre volte su tre. Risultato: una sessione perfettamente viva
    veniva buttata e non si riusciva piu' a ricostruirla, e i due tier
    successivi venivano saltati per nulla.

    Quindi: prima si prova la sessione che c'e'. Si ricostruisce solo se
    e' davvero morta, o se il chiamante lo impone con force=True.
    """
    import time

    def _sessione_viva() -> bool:
        """Sonda la stessa chiamata che fanno i tier, non una piu' facile.

        Qui c'era `.history()`, che interroga l'endpoint chart: non richiede
        cookie ne' crumb e Yahoo non lo limita. I tier invece usano `.info`
        (quoteSummary), che il crumb lo richiede ed e' proprio cio' che viene
        rifiutato sotto rate limiting. La sonda passava quindi sempre, e la
        sessione non veniva mai ricostruita proprio quando serviva.

        Nel run #160 si vede nero su bianco: alle 18:30:58 "sessione attuale
        ancora valida", alle 18:31:00 il Tier 3 parte e tutte e 199 le
        chiamate .info falliscono.
        """
        try:
            info = yf.Ticker("AAPL").info or {}
            return info.get("marketCap") is not None
        except Exception as e:
            YF_HEALTH.record_error(e)
            return False

    if not force and _sessione_viva():
        log.info("yfinance: sessione attuale ancora valida, nessun rinnovo.")
        return True

    for tentativo in range(1, attempts + 1):
        try:
            from yfinance.data import YfData, SingletonMeta
            # Azzera lo stato della sessione corrente...
            try:
                d = YfData()
                for attr in ("_crumb", "_cookie", "_logged_in"):
                    if hasattr(d, attr):
                        setattr(d, attr, None)
            except Exception:
                pass
            # ...e rimuovi il singleton, così la prossima chiamata ne
            # costruisce uno pulito con cookie e crumb nuovi.
            try:
                SingletonMeta._instances.clear()
            except Exception:
                pass
        except Exception as e:
            log.debug("reset singleton yfinance non riuscito: %s", e)

        # Backoff crescente: Yahoo rifiuta l'handshake se lo si richiede
        # subito dopo una raffica di 401.
        time.sleep(3 * tentativo)

        # Verifica reale, e sulla chiamata giusta: come per _sessione_viva,
        # `.history()` non prova nulla perche' non passa dal crumb. Se la
        # sessione ricostruita non risponde a `.info`, per i tier e' morta.
        try:
            info = yf.Ticker("AAPL").info or {}
            if info.get("marketCap") is not None:
                log.info("yfinance: sessione rinnovata e verificata (tentativo %d/%d)",
                         tentativo, attempts)
                return True
            log.warning("yfinance: handshake riuscito ma .info senza dati "
                        "(tentativo %d/%d)", tentativo, attempts)
        except Exception as e:
            YF_HEALTH.record_error(e)
            log.warning("yfinance: rinnovo sessione fallito (tentativo %d/%d): %s",
                        tentativo, attempts, str(e)[:100])

    log.error("yfinance: sessione NON recuperata dopo %d tentativi — "
              "i tier successivi gireranno su una sessione morta.", attempts)
    return False


def screen_ticker(ticker):
    data = fetch_data(ticker)
    if data is None:
        return None
    info = data["info"]
    mc = info.get("marketCap")
    if not mc or mc < CONFIG["min_market_cap_million"] * 1e6:
        return None
    price = info.get("currentPrice") or info.get("regularMarketPrice")
    if price is None or price < CONFIG["min_price_usd"]:
        return None
    market, ccy = detect_market(info)
    sector = info.get("sector", "")
    special = SPECIAL_SECTORS.get(sector)
    m, inter = compute_metrics(data)
    hard = apply_hard_filters(m, inter, special)
    wacc = CONFIG["wacc_proxies"].get(market, 0.08)
    soft = apply_soft_filters(m, inter, wacc)
    c = Candidate(
        ticker=ticker, name=info.get("longName") or info.get("shortName") or ticker,
        sector=sector, industry=info.get("industry", ""),
        market=market, currency=ccy, price=price,
        market_cap_million=mc / 1e6, pe_ratio=info.get("trailingPE"),
        metrics=m, hard_filters=hard, soft_filters=soft,
    )
    c.strategy_tags = tag_strategy(c, data["history"], data["earnings_dates"])
    c.composite_score = compute_composite_score(c)
    if special:
        c.notes.append(f"settore speciale: {special} (vedi MVF v3.0 Sez. 9)")
    return c


def _workers_yfinance(default: int = 5) -> int:
    """Concorrenza verso Yahoo, unica per tutto il run.

    Prima ogni tier aveva il suo numero (8, 5, 15, 15, 40 nel market
    context) e nessuno teneva conto che le richieste finiscono tutte sullo
    stesso rate limit. Una sola manopola, sovrascrivibile con
    SCREENER_WORKERS, rende misurabile l'effetto di cambiarla.
    """
    try:
        n = int(os.environ.get("SCREENER_WORKERS", str(default)))
    except ValueError:
        n = default
    return max(1, n)


def screen_universe(tickers, strategy="all", max_workers=None):
    """Screening a due fasi per minimizzare le chiamate HTTP totali.

    Fase 1: t.info per tutti (1 call/ticker) → quick filter → ~40% eliminati
    Fase 2: fondamentali completi solo sui superstiti (8 call/ticker)

    La concorrenza e' scesa da 8 a 5 thread. Con 600 ticker le due fasi
    fanno circa 5.000 richieste e Yahoo ha iniziato a rifiutarle: i
    candidati Tier 1 sono passati da 383 a 186 a 88 in tre run, senza che
    nulla lo segnalasse, perche' un 429 tornava come None esattamente come
    un titolo inesistente. Meglio un run piu' lento che un briefing
    costruito su un quarto dell'universo.

    Override con SCREENER_WORKERS per sperimentare senza toccare il codice.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    if max_workers is None:
        max_workers = _workers_yfinance()
    max_workers = max(1, max_workers)

    n = len(tickers)
    log.info("Fase 1/2: info fetch su %d ticker (%d workers)...", n, max_workers)

    phase1: list[tuple[str, dict]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(fetch_info_only, t): t for t in tickers}
        for fut in as_completed(futs):
            try:
                result = fut.result()
            except Exception:
                continue
            if result and passes_quick_filter(result["info"]):
                phase1.append((result["ticker"], result["info"]))

    log.info("Fase 1/2: %d/%d passano il filtro rapido | %s",
             len(phase1), n, YF_HEALTH.riepilogo())
    if YF_HEALTH.degradato:
        log.error("Fase 1 ha incontrato rate limiting: i %d ticker esclusi non "
                  "sono necessariamente scartati per merito.", n - len(phase1))

    # Refresh sessione yfinance per evitare 401 Unauthorized in Phase 2
    # (dopo migliaia di .info calls il crumb può essere invalidato).
    _refresh_yfinance_session()
    YF_HEALTH.azzera_pausa(anche_budget=True)

    log.info("Fase 2/2: fondamentali su %d ticker...", len(phase1))
    out: list[Candidate] = []
    mvf_falliti: list[tuple[str, str]] = []
    # Fase 2 fa 8 chiamate HTTP per ticker contro l'unica della fase 1:
    # tenerla piu' stretta e' cio' che regge il carico complessivo.
    with ThreadPoolExecutor(max_workers=max(2, max_workers - 2)) as ex:
        futs = {ex.submit(fetch_remaining, tkr, inf): tkr for tkr, inf in phase1}
        for fut in as_completed(futs):
            try:
                data = fut.result()
            except Exception:
                continue
            if data is None:
                continue
            info = data["info"]
            mc = info.get("marketCap")
            if not mc or mc < CONFIG["min_market_cap_million"] * 1e6:
                continue
            price = info.get("currentPrice") or info.get("regularMarketPrice")
            if price is None or price < CONFIG["min_price_usd"]:
                continue
            market, ccy = detect_market(info)
            sector = info.get("sector", "")
            special = SPECIAL_SECTORS.get(sector)
            m, inter = compute_metrics(data)
            hard = apply_hard_filters(m, inter, special)
            wacc = CONFIG["wacc_proxies"].get(market, 0.08)
            soft = apply_soft_filters(m, inter, wacc)
            c = Candidate(
                ticker=data["ticker"],
                name=info.get("longName") or info.get("shortName") or data["ticker"],
                sector=sector, industry=info.get("industry", ""),
                market=market, currency=ccy, price=price,
                market_cap_million=mc / 1e6, pe_ratio=info.get("trailingPE"),
                metrics=m, hard_filters=hard, soft_filters=soft,
            )
            c.strategy_tags = tag_strategy(c, data["history"], data["earnings_dates"])
            c.piotroski_f, c.piotroski_factors = compute_piotroski(
                info, data["financials"], data["balance_sheet"], data["cashflow"])
            c.moat_score, c.moat_signals = compute_moat_score(c.metrics)
            c.dcf_upside_pct = compute_dcf_upside(c.metrics, info, wacc)
            c.filiera_tag = compute_filiera_tag(sector, info.get("industry", ""))
            c.earnings_acceleration = compute_earnings_acceleration(
                data.get("quarterly_financials"))
            c.composite_score = compute_composite_score(c)
            if special:
                c.notes.append(f"settore speciale: {special} (vedi MVF v3.0 Sez. 9)")
            if not c.passes_hard_filters:
                continue
            if strategy != "all" and not any(tag.startswith(strategy) for tag in c.strategy_tags):
                continue
            # === MVF v3.0: valutazione completa (5 modelli + scoring + CS + red flags) ===
            try:
                apply_mvf_valuation(c, data, market)
            except Exception as e:
                # Il punto del codice conta piu' del messaggio: "'>' not
                # supported" senza una riga non si puo' correggere.
                fr = traceback.extract_tb(e.__traceback__)[-1]
                mvf_falliti.append((c.ticker, f"{type(e).__name__}: {e} "
                                              f"[{Path(fr.filename).name}:{fr.lineno}]"))
                log.debug("MVF valuation fallita per %s: %s", c.ticker, e)
            out.append(c)

    # Il prompt del briefing ordina i candidati per `mvf_vote_100 or 0`:
    # un titolo senza voto finisce in fondo e non arriva mai al modello.
    # Se MVF fallisse su tutti, l'output sarebbe pieno di candidati
    # ordinati a zero e nessuno se ne accorgerebbe — la valutazione e' il
    # cuore del sistema e il suo silenzio non deve essere ambiguo.
    senza_voto = [c.ticker for c in out if not c.mvf_vote_1000]
    if mvf_falliti:
        quota = len(mvf_falliti) / max(len(out), 1)
        primi = ", ".join(f"{t} ({e[:160]})" for t, e in mvf_falliti[:3])
        livello = log.error if quota > 0.10 else log.warning
        livello("MVF fallita su %d/%d candidati (%.0f%%). Primi casi: %s",
                len(mvf_falliti), len(out), quota * 100, primi)
    if senza_voto:
        log.info("Candidati senza voto MVF: %d/%d (classi non-common rilevate "
                 "e marcate, piu' eventuali fallimenti). Non raggiungono il "
                 "briefing: l'ordinamento li mette in fondo.",
                 len(senza_voto), len(out))

    return out


def passes_speculative_quick_filter(info: dict) -> bool:
    """Filtro rapido per Tier 2: molto più permissivo del Tier 1.
    Elimina solo ghost ticker e dati palesemente corrotti.
    """
    price = info.get("currentPrice") or info.get("regularMarketPrice", 0) or 0
    if price < SPEC_MIN_PRICE:
        return False
    mc = info.get("marketCap", 0) or 0
    if mc < SPEC_MIN_MCAP_M * 1e6:
        return False
    if mc > SPEC_MAX_MCAP_M * 1e6:
        return False
    # Elimina solo perdite catastrofiche (> -90% net margin) — growth pre-profit è OK
    margin = info.get("profitMargins")
    if margin is not None and margin < -0.90:
        return False
    return True


def fetch_speculative_data(ticker: str, prefetched_info: dict) -> Optional[dict]:
    """Fetch dati per analisi catalyst: history 1y + financials base.

    Era l'ultima fetch rimasta fuori da YF_HEALTH, e si e' visto nel run
    #142: 55 ticker processati in un secondo netto e zero candidati. Un
    secondo per 55 titoli significa che nessuna chiamata e' andata a buon
    fine, ma il log non poteva dirlo — l'eccezione veniva inghiottita qui
    e il riepilogo del run attribuiva tutto al Tier 1. Cosi' il Tier 2
    sembrava avere filtri troppo severi quando invece non stava
    ricevendo dati.
    """
    YF_HEALTH.attendi_se_in_pausa()
    try:
        t = yf.Ticker(ticker)
        dati = {
            "ticker": ticker,
            "info": prefetched_info,
            "financials": t.quarterly_financials,   # quarterly per revenue acceleration
            "cashflow": t.quarterly_cashflow,
            "history": t.history(period="1y", auto_adjust=True),
            "earnings_dates": getattr(t, "earnings_dates", None),
        }
        YF_HEALTH.record_ok()
        return dati
    except Exception as e:
        YF_HEALTH.record_error(e)
        return None


def detect_catalyst_signals(data: dict) -> tuple[CatalystSignals, dict]:
    """Analizza segnali catalyst su un titolo small-cap.

    Ritorna (CatalystSignals, extra_metrics) dove extra_metrics contiene
    valori numerici utili per il briefing (price change, volume ratio, ecc.).
    """
    info = data["info"]
    hist = data.get("history")
    fin = data.get("financials")
    sig = CatalystSignals()
    extra: dict = {}

    # ---- Volume analysis ----
    if hist is not None and not hist.empty and len(hist) >= 30:
        vols = hist["Volume"].values
        avg_3d  = float(np.mean(vols[-3:]))   if len(vols) >= 3  else None
        avg_30d = float(np.mean(vols[-30:]))  if len(vols) >= 30 else None
        avg_90d = float(np.mean(vols[-90:]))  if len(vols) >= 90 else None

        if avg_3d and avg_30d and avg_30d > 0:
            ratio_3d = avg_3d / avg_30d
            extra["volume_ratio_3d"] = round(ratio_3d, 2)
            if ratio_3d >= 3.0:
                sig.volume_spike_3d = True
        if avg_30d and avg_90d and avg_90d > 0:
            if avg_30d / avg_90d >= 2.0:
                sig.volume_spike_30d = True

    # ---- Price momentum ----
    if hist is not None and not hist.empty:
        closes = hist["Close"]
        last_price = float(closes.iloc[-1])
        if len(closes) >= 30:
            p30 = float(closes.iloc[-30])
            if p30 > 0:
                chg30 = (last_price - p30) / p30
                extra["price_change_30d"] = round(chg30, 4)
                if chg30 >= 0.20:
                    sig.momentum_30d_strong = True
        if len(closes) >= 63:
            p90 = float(closes.iloc[-63])
            if p90 > 0:
                chg90 = (last_price - p90) / p90
                extra["price_change_90d"] = round(chg90, 4)
                if chg90 >= 0.40:
                    sig.momentum_90d_strong = True

        # 52-week low proximity
        high52 = info.get("fiftyTwoWeekHigh")
        low52  = info.get("fiftyTwoWeekLow")
        if low52 and low52 > 0 and last_price > 0:
            if last_price <= low52 * 1.15:
                sig.near_52w_low = True

    # ---- Revenue acceleration (quarterly) ----
    if fin is not None and not fin.empty:
        try:
            rev_row = None
            for alias in ["Total Revenue", "Revenue"]:
                if alias in fin.index:
                    rev_row = fin.loc[alias]
                    break
            if rev_row is not None and len(rev_row) >= 8:
                # YoY: Q0 vs Q4, Q1 vs Q5 (4 quarters back)
                rev_q0 = float(rev_row.iloc[0]) if pd.notna(rev_row.iloc[0]) else None
                rev_q4 = float(rev_row.iloc[4]) if pd.notna(rev_row.iloc[4]) else None
                rev_q1 = float(rev_row.iloc[1]) if pd.notna(rev_row.iloc[1]) else None
                rev_q5 = float(rev_row.iloc[5]) if pd.notna(rev_row.iloc[5]) else None
                if all(v and v > 0 for v in [rev_q0, rev_q4, rev_q1, rev_q5]):
                    yoy_latest = (rev_q0 - rev_q4) / rev_q4
                    yoy_prior  = (rev_q1 - rev_q5) / rev_q5
                    extra["revenue_growth_yoy"] = round(yoy_latest, 4)
                    if yoy_latest > yoy_prior and yoy_latest > 0:
                        sig.revenue_acceleration = True
        except Exception:
            pass

    # ---- Earnings beat ----
    ed = data.get("earnings_dates")
    if ed is not None and not ed.empty:
        try:
            col = "Surprise(%)" if "Surprise(%)" in ed.columns else None
            if col:
                valid = ed.dropna(subset=[col])
                if not valid.empty:
                    surprise = float(valid.iloc[0][col])
                    extra["earnings_surprise_pct"] = round(surprise, 2)
                    if surprise > 10:
                        sig.earnings_beat = True
        except Exception:
            pass

    # ---- Short squeeze potential ----
    sf = info.get("shortPercentOfFloat") or info.get("shortRatio")
    if sf is not None:
        extra["short_float"] = round(float(sf), 4)
        if float(sf) > 0.20:
            sig.high_short_float = True

    # ---- Cash rich relative to market cap ----
    mc = info.get("marketCap") or 0
    cash = info.get("totalCash") or 0
    if mc > 0 and cash / mc >= 0.50:
        sig.cash_rich = True

    # ---- Low float (thin float = big moves possible) ----
    float_shares = info.get("floatShares")
    if float_shares is not None and float_shares < 10_000_000:
        sig.low_float = True

    return sig, extra


def _spec_score(sig: CatalystSignals, extra: dict) -> float:
    """Punteggio speculativo: segnali pesati per intensità catalyst."""
    score = 0.0
    # Volume spike è il segnale più affidabile che qualcosa sta succedendo
    if sig.volume_spike_3d:
        vol_ratio = extra.get("volume_ratio_3d", 3.0)
        score += min(vol_ratio * 5, 25)   # max 25pt, +5 per ogni X di volume
    if sig.volume_spike_30d:
        score += 10
    # Momentum conferma la direzione
    if sig.momentum_30d_strong:
        chg = extra.get("price_change_30d", 0.20)
        score += min(chg * 50, 20)        # max 20pt
    if sig.momentum_90d_strong:
        score += 15
    # Near 52w low: setup per reversal con catalyst
    if sig.near_52w_low:
        score += 8
    # Fondamentali catalyst
    if sig.revenue_acceleration:
        score += 12
    if sig.earnings_beat:
        score += 10
    # Squeeze / thin float
    if sig.high_short_float:
        score += 15
    if sig.low_float:
        score += 8
    if sig.cash_rich:
        score += 5
    return round(score, 1)


def screen_speculative_universe(tickers: list[str], max_workers: int = 8,
                                 top_n: int = 30) -> list[SpeculativeCandidate]:
    """Screening a due fasi per Tier 2 (small-cap / catalyst).

    Fase 1: t.info quick filter (lenient — solo elimina ghost ticker)
    Fase 2: history + quarterly financials per detect_catalyst_signals()
    Non applica hard filter MVF — questi titoli non devono essere "sani",
    devono avere un catalyst che giustifichi attenzione speculativa.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    n = len(tickers)
    log.info("Spec Fase 1/2: info fetch su %d ticker...", n)

    phase1: list[tuple[str, dict]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(fetch_info_only, t): t for t in tickers}
        for fut in as_completed(futs):
            try:
                result = fut.result()
            except Exception:
                continue
            if result and passes_speculative_quick_filter(result["info"]):
                phase1.append((result["ticker"], result["info"]))

    log.info("Spec Fase 1/2: %d/%d passano il filtro rapido", len(phase1), n)

    # Fotografia della salute PRIMA della fase 2, per poter attribuire a
    # questa fase i rifiuti che arrivano dopo: il riepilogo di YF_HEALTH e'
    # cumulativo sul run e da solo non distingue i tier.
    _rl_prima = YF_HEALTH.rate_limited
    log.info("Spec Fase 2/2: catalyst analysis su %d ticker...", len(phase1))
    out: list[SpeculativeCandidate] = []
    senza_segnale = 0
    senza_dati = 0

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(fetch_speculative_data, tkr, inf): tkr for tkr, inf in phase1}
        for fut in as_completed(futs):
            try:
                data = fut.result()
            except Exception:
                continue
            if data is None:
                senza_dati += 1
                continue
            info = data["info"]
            sig, extra = detect_catalyst_signals(data)
            sig_dict = asdict(sig)
            active_signals = [k for k, v in sig_dict.items() if v]
            count = len(active_signals)
            if count == 0:
                senza_segnale += 1
                continue   # nessun segnale, non interessa

            mc = info.get("marketCap", 0) or 0
            price = info.get("currentPrice") or info.get("regularMarketPrice")
            market, _ = detect_market(info)
            score = _spec_score(sig, extra)

            sc = SpeculativeCandidate(
                ticker=data["ticker"],
                name=info.get("longName") or info.get("shortName") or data["ticker"],
                sector=info.get("sector", ""),
                industry=info.get("industry", ""),
                market=market,
                price=price,
                market_cap_million=round(mc / 1e6, 2) if mc else None,
                signals=sig,
                signal_count=count,
                signal_labels=active_signals,
                price_change_30d=extra.get("price_change_30d"),
                price_change_90d=extra.get("price_change_90d"),
                volume_ratio_3d=extra.get("volume_ratio_3d"),
                revenue_growth_yoy=extra.get("revenue_growth_yoy"),
                short_float=extra.get("short_float"),
                speculative_score=score,
            )
            out.append(sc)

    out.sort(key=lambda c: c.speculative_score, reverse=True)
    # Distinguere le due ragioni per cui il tier puo' rendere zero:
    # "nessun dato" e' un guasto della fonte, "nessun segnale" e' un
    # giudizio dei filtri. Confonderle e' costato settimane di diagnosi
    # sbagliata: il Tier 2 sembrava selettivo mentre non riceveva nulla.
    rl_fase2 = YF_HEALTH.rate_limited - _rl_prima
    log.info("Spec Fase 2/2: %d con almeno un segnale, %d senza segnali, "
             "%d senza dati | rifiuti in questa fase: %d",
             len(out), senza_segnale, senza_dati, rl_fase2)
    if senza_dati and senza_dati >= len(phase1) / 2:
        log.error("Tier 2: %d ticker su %d non hanno restituito dati. "
                  "Non e' selettivita' dei filtri, e' la fonte che non "
                  "risponde.", senza_dati, len(phase1))
    log.info("Speculative candidati con signal>=1: %d", len(out))
    return out[:top_n]


# =============================================================================
# SEZIONE 8b — MARKET CONTEXT LAYER
# =============================================================================

def build_market_context() -> dict:
    """Fetch ETF settoriali e regionali per contestualizzare lo screening.

    Ritorna: performance per settore US (11 SPDR), per regione (13 ETF),
    e macro indicators (VIX, yield curve, commodities).
    Claude usa questo contesto per capire quale mercato/settore è in momentum
    vs quale è in value territory.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    all_instruments = {**SECTOR_ETFS, **REGIONAL_ETFS, **MACRO_INDICATORS}
    results: dict[str, dict] = {}

    def fetch_etf(label: str, tkr: str) -> tuple[str, Optional[dict]]:
        try:
            t = yf.Ticker(tkr)
            h = t.history(period="1y", auto_adjust=True)
            if h.empty or len(h) < 20:
                return label, None
            closes = h["Close"]
            last = float(closes.iloc[-1])
            def pct(n):
                if len(closes) >= n:
                    p = float(closes.iloc[-n])
                    return round((last - p) / p * 100, 2) if p > 0 else None
                return None
            vols = h["Volume"]
            avg_vol_10 = float(vols.iloc[-10:].mean()) if len(vols) >= 10 else None
            avg_vol_30 = float(vols.iloc[-30:].mean()) if len(vols) >= 30 else None
            rel_vol = round(avg_vol_10 / avg_vol_30, 2) if (avg_vol_10 and avg_vol_30 and avg_vol_30 > 0) else None
            prev_close = round(float(closes.iloc[-2]), 3) if len(closes) >= 2 else None
            return label, {
                "ticker": tkr, "last": round(last, 3), "prev": prev_close,
                "1m": pct(22), "3m": pct(63), "6m": pct(126), "1y": pct(252),
                "rel_vol_10d": rel_vol,
            }
        except Exception as e:
            YF_HEALTH.record_error(e)
            return label, None

    # Erano 40 thread per 36 strumenti: tutte le richieste in una raffica
    # sola, e per giunta come primissima cosa del run, subito prima del
    # Tier 1. Un ottimo modo per farsi limitare proprio quando serve la
    # capacita'. Con 8 thread i 36 strumenti si prendono in cinque ondate,
    # e restano pochi secondi in piu' su un run da un quarto d'ora.
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_etf, lbl, tkr): lbl for lbl, tkr in all_instruments.items()}
        for fut in as_completed(futs):
            lbl, rec = fut.result()
            if rec:
                results[lbl] = rec

    # Classificazione settori US: leaders vs laggards su 1 mese
    sector_perf = {k: v.get("1m") or 0 for k, v in results.items() if k in SECTOR_ETFS}
    sorted_sectors = sorted(sector_perf.items(), key=lambda x: x[1], reverse=True)
    sector_leaders = [k for k, _ in sorted_sectors[:3]]
    sector_laggards = [k for k, _ in sorted_sectors[-3:]]

    # Yield curve: spread 10y-2y (>0 normale, <0 invertita)
    y10 = results.get("10Y_UST", {}).get("last")
    y2  = results.get("2Y_UST",  {}).get("last")
    yield_spread = round(y10 - y2, 3) if (y10 and y2) else None

    return {
        "sectors": {k: results[k] for k in SECTOR_ETFS if k in results},
        "regions": {k: results[k] for k in REGIONAL_ETFS if k in results},
        "macro": {k: results[k] for k in MACRO_INDICATORS if k in results},
        "sector_leaders_1m": sector_leaders,
        "sector_laggards_1m": sector_laggards,
        "yield_curve_spread_10y2y": yield_spread,
        "vix": results.get("VIX", {}).get("last"),
    }


# =============================================================================
# SEZIONE 8c — SECTOR-RELATIVE SCORING
# =============================================================================

def compute_sector_relative_scores(candidates: list) -> None:
    """Post-processing: aggiusta composite_score in base a valutazione relativa al settore.

    Un'azienda con PE molto sotto la mediana del suo settore ottiene un bonus,
    anche se in assoluto il PE non è bassissimo. Muta i candidati in-place.
    """
    from collections import defaultdict

    by_sector: dict[str, list] = defaultdict(list)
    for c in candidates:
        if c.sector:
            by_sector[c.sector].append(c)

    for sector, group in by_sector.items():
        if len(group) < 3:
            continue
        pes   = [c.pe_ratio for c in group if c.pe_ratio and 0 < c.pe_ratio < 100]
        fcf_y = [c.metrics.fcf_yield for c in group if c.metrics.fcf_yield]
        ev_eb = [c.metrics.ev_ebitda for c in group if c.metrics.ev_ebitda and c.metrics.ev_ebitda > 0]
        scores = [c.composite_score for c in group if c.composite_score]

        med_pe    = float(np.median(pes))    if pes    else None
        med_fcfy  = float(np.median(fcf_y))  if fcf_y  else None
        med_eveb  = float(np.median(ev_eb))  if ev_eb  else None
        med_score = float(np.median(scores)) if scores else None

        for c in group:
            bonus = 0.0
            reasons = []
            # PE 25% sotto la mediana del settore
            if med_pe and c.pe_ratio and 0 < c.pe_ratio < med_pe * 0.75:
                bonus += 5.0
                reasons.append(f"PE {c.pe_ratio:.1f}x vs settore {med_pe:.1f}x (-25%)")
            # FCF yield 30% sopra la mediana del settore
            if med_fcfy and c.metrics.fcf_yield and c.metrics.fcf_yield > med_fcfy * 1.30:
                bonus += 4.0
                reasons.append(f"FCF yield {c.metrics.fcf_yield:.1%} vs settore {med_fcfy:.1%}")
            # EV/EBITDA 20% sotto la mediana del settore
            if med_eveb and c.metrics.ev_ebitda and 0 < c.metrics.ev_ebitda < med_eveb * 0.80:
                bonus += 4.0
                reasons.append(f"EV/EBITDA {c.metrics.ev_ebitda:.1f}x vs settore {med_eveb:.1f}x (-20%)")
            # Score nel top 20% del settore
            if med_score and c.composite_score and c.composite_score > med_score * 1.20:
                bonus += 3.0
                reasons.append(f"Top performer {sector}")
            if bonus > 0:
                c.composite_score = round(min(100, (c.composite_score or 0) + bonus), 1)
                for r in reasons:
                    c.notes.append(r)


# =============================================================================
# SEZIONE 8d — TIER 3: SPECIAL SITUATIONS
# =============================================================================

def build_special_situations_tv(region: str = "GLOBAL") -> dict[str, list[str]]:
    """Tier 3: tre query TV separate per deep value e fallen angels.

    Ritorna dict con 3 bucket: deep_value_pe, deep_value_pb, fallen_angel.
    Ogni bucket è una lista di ticker yfinance-format.
    """
    if not TV_OK:
        return {}
    markets = TV_MARKETS.get(region, ["america"])

    buckets: dict[str, list[str]] = {
        "deep_value_pe": [], "deep_value_pb": [], "fallen_angel": []
    }
    failed: list[str] = []
    scartate_preferred: list[str] = []

    def query_market(mkt, filters, label):
        try:
            q = (Query()
                 .set_markets(mkt)
                 .select("name", "close", "market_cap_basic",
                         "price_earnings_ttm", "price_book_fq",
                         "dividends_yield")
                 .where(
                     Column("market_cap_basic") > CONFIG["min_market_cap_million"] * 1_000_000,
                     Column("close") > CONFIG["min_price_usd"],
                     # Il Tier 1 filtra per volume, il Tier 3 no: era l'unica
                     # query senza. Senza questa soglia l'universo si riempie
                     # di certificati di Milano su nomi esteri (1CMCSA.MI,
                     # 1HON.MI, 1BMW.MI, 1PFE.MI...) che hanno P/E e P/B
                     # distorti e finiscono dritti nei bucket deep value.
                     # Misurato: elimina 148 ticker su 270, e sono tutti quelli.
                     Column("volume") > 10000,
                     *filters,
                 )
                 .order_by("market_cap_basic", ascending=False)
                 .limit(15))
            _count, df = q.get_scanner_data()
            if df is None or df.empty:
                return []
            tickers = []
            for _, row in df.iterrows():
                yf_tkr = tv_to_yf_ticker(row["ticker"], market=mkt)
                if yf_tkr is None:
                    failed.append(row["ticker"])
                    continue
                # Le privilegiate affollano i bucket: il 15% di ognuno, e
                # quasi tutte degli stessi tre emittenti (BAC, BML, JPM).
                # MVF v4.1 le rileva ma non le vota — e' una scelta
                # deliberata, il motore preferred non esiste in fase di
                # screening. Qui consumerebbero budget senza poter
                # produrre un solo candidato valutabile.
                if _PREFERRED_RE.search(yf_tkr):
                    scartate_preferred.append(yf_tkr)
                    continue
                tickers.append(yf_tkr)
            return tickers
        except Exception as e:
            log.debug("Tier 3 query %s market=%s fallita: %s", label, mkt, e)
            return []

    from concurrent.futures import ThreadPoolExecutor, as_completed

    bucket_filters = {
        "deep_value_pe": [Column("price_earnings_ttm") > 2,
                          Column("price_earnings_ttm") < 8],
        "deep_value_pb": [Column("price_book_fq") > 0,
                          Column("price_book_fq") < 0.8],
        "fallen_angel": [Column("dividends_yield") > 6],
    }

    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {}
        for label, filters in bucket_filters.items():
            for mkt in markets:
                futs[ex.submit(query_market, mkt, filters, label)] = label
        for fut in as_completed(futs):
            label = futs[fut]
            buckets[label].extend(fut.result())

    if failed:
        log.info("Tier 3: %d ticker non mappati skipped", len(failed))
    if scartate_preferred:
        log.info("Tier 3: %d privilegiate escluse (MVF non le vota in fase di "
                 "screening)", len(scartate_preferred))

    # Cap per bucket, stessa logica del Tier 2 e per lo stesso motivo. Nel
    # run #143 il Tier 3 ha interrogato 990 ticker per tenerne 15: un
    # rapporto peggiore di quello che avevamo appena corretto nel Tier 2.
    # Sommato al resto portava il run a circa 15.000 richieste, e a pagarne
    # il conto era Vale — che gira per ultimo e si e' ritrovato con 5
    # posizioni su 14 senza prezzo, dopo esserne arrivato a 14/14.
    #
    # I ticker arrivano gia' ordinati per capitalizzazione decrescente dalla
    # query TradingView, quindi il taglio tiene i piu' liquidi di ciascun
    # bucket, che sono anche quelli con dati piu' affidabili.
    try:
        cap = int(os.environ.get("SPECIAL_BUCKET_CAP", "100"))
    except ValueError:
        cap = 100

    for k in buckets:
        seen: set[str] = set()
        unique = [t for t in buckets[k] if t not in seen and not seen.add(t)]  # type: ignore[func-returns-value]
        if cap > 0 and len(unique) > cap:
            log.info("Tier 3 bucket '%s': %d ticker, cappati a %d",
                     k, len(unique), cap)
            unique = unique[:cap]
        else:
            log.info("Tier 3 bucket '%s': %d ticker", k, len(unique))
        buckets[k] = unique

    return buckets


def screen_special_situations(buckets: dict[str, list[str]],
                               tier1_set: set[str],
                               tier2_set: set[str],
                               top_n: int = 15,
                               max_workers: int = 8) -> list[SpecialCandidate]:
    """Fase 2 Tier 3: fetch fondamentali e classifica special situations.

    Esclude ticker già presenti in Tier 1 o Tier 2 per evitare duplicati.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    # Unifica i bucket tenendo traccia del tipo
    all_tickers: list[tuple[str, str]] = []
    seen: set[str] = set()
    for bucket_name, tickers in buckets.items():
        for t in tickers:
            if t not in tier1_set and t not in tier2_set and t not in seen:
                all_tickers.append((t, bucket_name))
                seen.add(t)

    log.info("Tier 3 Fase 1/2: info fetch su %d ticker unici...", len(all_tickers))
    phase1: list[tuple[str, dict, str]] = []
    ticker_to_bucket = {t: b for t, b in all_tickers}

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(fetch_info_only, t): t for t, _ in all_tickers}
        for fut in as_completed(futs):
            try:
                result = fut.result()
            except Exception:
                continue
            if result is None:
                continue
            info = result["info"]
            # Filtro quick: deve avere dati base
            mc = info.get("marketCap", 0) or 0
            if mc < CONFIG["min_market_cap_million"] * 1e6:
                continue
            bucket = ticker_to_bucket.get(result["ticker"], "deep_value_pe")
            phase1.append((result["ticker"], info, bucket))

    # Stessa distinzione del Tier 2: zero per selettivita' dei filtri e zero
    # perche' la fonte non risponde sono due diagnosi opposte. Il Tier 3 gira
    # per ultimo, dopo circa diecimila richieste, ed e' il primo a pagarne il
    # prezzo — nel run #160 sono entrati 199 ticker e ne sono usciti zero.
    if all_tickers and not phase1:
        log.error("Tier 3: %d ticker interrogati, nessuno ha restituito dati. "
                  "Non e' selettivita' dei filtri, e' la fonte che non risponde: "
                  "il tier gira in coda e trova la sessione gia' esaurita.",
                  len(all_tickers))
    elif all_tickers:
        log.info("Tier 3 Fase 1/2: %d/%d hanno restituito dati utilizzabili",
                 len(phase1), len(all_tickers))
    log.info("Tier 3 Fase 2/2: fondamentali su %d ticker...", len(phase1))
    candidates: list[SpecialCandidate] = []

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(fetch_remaining, tkr, inf): (tkr, bkt)
                for tkr, inf, bkt in phase1}
        for fut in as_completed(futs):
            tkr, bkt = futs[fut]
            try:
                data = fut.result()
            except Exception:
                continue
            if data is None:
                continue
            info = data["info"]
            mc = info.get("marketCap", 0) or 0
            price = info.get("currentPrice") or info.get("regularMarketPrice")
            if not price:
                continue
            market, _ = detect_market(info)
            sector = info.get("sector", "")
            m, inter = compute_metrics(data)

            # Piotroski rapido
            pf, _ = compute_piotroski(info, data["financials"],
                                       data["balance_sheet"], data["cashflow"])

            # Price change 1y
            hist = data.get("history")
            pc_1y = None
            if hist is not None and not hist.empty and len(hist) >= 252:
                p_old = float(hist["Close"].iloc[-252])
                if p_old > 0:
                    pc_1y = round((price - p_old) / p_old, 4)

            # FCF positivo?
            fcf_pos = (m.fcf_margin is not None and m.fcf_margin > 0)

            # Scoring Tier 3
            score = 0.0
            if bkt == "deep_value_pe":
                pe = info.get("trailingPE")
                score += max(0, (8 - (pe or 8))) * 2  # max +16 con PE=0
                if pf and pf >= 6:
                    score += 10
                if fcf_pos:
                    score += 8
            elif bkt == "deep_value_pb":
                pb = m.pb_ratio
                if pb and pb < 0.8:
                    score += (0.8 - pb) * 50   # max 40 con P/B=0
                if pf and pf >= 6:
                    score += 10
                if m.roe and m.roe > 0.10:
                    score += 8
            elif bkt == "fallen_angel":
                dy = m.dividend_yield
                if dy and dy > 0.06:
                    score += dy * 100            # max ~15 con yield 15%
                if pf and pf >= 5:
                    score += 8                   # dividendo ancora coperto
                if fcf_pos:
                    score += 10                  # cash flow support

            sc = SpecialCandidate(
                ticker=data["ticker"],
                name=info.get("longName") or info.get("shortName") or data["ticker"],
                sector=sector, industry=info.get("industry", ""),
                market=market, price=price,
                market_cap_million=round(mc / 1e6, 1) if mc else None,
                situation_type=bkt,
                pe_ratio=info.get("trailingPE"),
                pb_ratio=m.pb_ratio,
                div_yield=m.dividend_yield,
                price_change_1y=pc_1y,
                piotroski_f=pf,
                fcf_positive=fcf_pos,
                situation_score=round(score, 1),
            )
            candidates.append(sc)

    candidates.sort(key=lambda c: c.situation_score, reverse=True)
    log.info("Tier 3 special situations: %d candidati", len(candidates))
    return candidates[:top_n]


def _porzioni_serializzate(cands, speculative_cands, special_cands):
    """Serializza Tier 2 e Tier 3 nelle stesse identiche strutture del payload.

    Estratto da output_results perche' lo usano anche le fasi separate: se la
    serializzazione vivesse in due posti, prima o poi divergerebbero e
    l'assemblaggio produrrebbe un JSON con chiavi diverse a seconda di come
    e' stato lanciato il run.
    """
    spec_list = []
    if speculative_cands:
        for sc in speculative_cands:
            spec_list.append({
                "ticker": sc.ticker, "name": sc.name, "sector": sc.sector,
                "industry": sc.industry, "market": sc.market,
                "price": sc.price,
                "market_cap_M": sc.market_cap_million,
                "speculative_score": sc.speculative_score,
                "signal_count": sc.signal_count,
                "signals": sc.signal_labels,
                "price_change_30d": sc.price_change_30d,
                "price_change_90d": sc.price_change_90d,
                "volume_ratio_3d": sc.volume_ratio_3d,
                "revenue_growth_yoy": sc.revenue_growth_yoy,
                "short_float": sc.short_float,
                "notes": sc.notes,
            })

    special_list = []
    if special_cands:
        for sc in special_cands:
            special_list.append({
                "ticker": sc.ticker, "name": sc.name, "sector": sc.sector,
                "industry": sc.industry, "market": sc.market,
                "price": sc.price, "market_cap_M": sc.market_cap_million,
                "situation_type": sc.situation_type,
                "situation_score": sc.situation_score,
                "pe": sc.pe_ratio, "pb": sc.pb_ratio,
                "div_yield_pct": round(sc.div_yield * 100, 2) if sc.div_yield else None,
                "price_change_1y": sc.price_change_1y,
                "piotroski_f": sc.piotroski_f,
                "fcf_positive": sc.fcf_positive,
                "notes": sc.notes,
            })

    return None, None, spec_list, special_list


def output_results(cands, out_dir, top_n=30,
                    speculative_cands: Optional[list] = None,
                    special_cands: Optional[list] = None,
                    market_context: Optional[dict] = None,
                    filiere_data: Optional[dict] = None):
    cands.sort(key=lambda c: c.composite_score or 0, reverse=True)
    top = cands[:top_n]
    rows = []
    for c in top:
        rows.append({
            "ticker": c.ticker, "name": c.name, "sector": c.sector,
            "industry": c.industry, "market": c.market, "price": c.price,
            "market_cap_M": round(c.market_cap_million, 0) if c.market_cap_million else None,
            "pe": round(c.pe_ratio, 2) if c.pe_ratio else None,
            "composite_score": c.composite_score,
            "mvf_vote_1000": c.mvf_vote_1000,
            "instrument_class": c.instrument_class,
            "iqi_100": (c.iqi_score or {}).get("total"),
            "gate_attivi": ",".join((c.quality_gates or {}).get("active", [])),
            "netto_italia": (c.net_yield or {}).get("net_italy"),
            "tags": ",".join(c.strategy_tags),
            "warnings": c.warning_count,
            "div_yield": round(c.metrics.dividend_yield, 4) if c.metrics.dividend_yield else None,
            "payout": round(c.metrics.payout_ratio, 3) if c.metrics.payout_ratio else None,
            "fcf_margin": round(c.metrics.fcf_margin, 3) if c.metrics.fcf_margin else None,
            "roic": round(c.metrics.roic, 3) if c.metrics.roic else None,
            "altman_z": round(c.metrics.altman_z, 2) if c.metrics.altman_z else None,
            "ccr": round(c.metrics.cash_conversion_ratio, 2) if c.metrics.cash_conversion_ratio else None,
            "debt_equity": round(c.metrics.debt_to_equity, 2) if c.metrics.debt_to_equity else None,
        })
    df = pd.DataFrame(rows)
    out_dir.mkdir(parents=True, exist_ok=True)
    date_tag = data_briefing()
    csv_path = out_dir / f"screener_{date_tag}.csv"
    json_path = out_dir / f"screener_{date_tag}.json"
    df.to_csv(csv_path, index=False)

    _, _, spec_list, special_list = _porzioni_serializzate(
        cands, speculative_cands, special_cands)

    payload = _costruisci_payload(date_tag, cands, top, spec_list, special_list,
                                  market_context, filiere_data)
    with open(json_path, "w") as f:
        json.dump(payload, f, indent=2, default=str)
    return csv_path, json_path


def _costruisci_payload(date_tag, cands, top, spec_list, special_list,
                        market_context, filiere_data) -> dict:
    """Payload dello screener. Estratto da output_results perche' lo usano
    anche le fasi separate: ognuna serializza la propria porzione con le
    stesse identiche chiavi, cosi' l'assemblaggio non deve tradurre nulla."""
    return {
        "date": date_tag, "n_screened": len(cands), "n_passing": len(top),
        "market_context": market_context or {},
        "candidates": [{
            "ticker": c.ticker, "name": c.name, "sector": c.sector,
            "industry": c.industry, "market": c.market, "currency": c.currency,
            "price": c.price, "market_cap_M": c.market_cap_million,
            "tags": c.strategy_tags, "score": c.composite_score,
            "metrics": {k: v for k, v in asdict(c.metrics).items() if v is not None},
            "warnings": [k for k, v in asdict(c.soft_filters).items() if v],
            "notes": c.notes,
            "piotroski_f": c.piotroski_f,
            "piotroski_factors": c.piotroski_factors,
            "moat_score": c.moat_score,
            "moat_signals": c.moat_signals,
            "dcf_upside_pct": c.dcf_upside_pct,
            "filiera_tag": c.filiera_tag,
            "earnings_acceleration": c.earnings_acceleration,
            # MVF v4.1
            "instrument_class": c.instrument_class,
            "instrument_base": c.instrument_base,
            "mvf_vote_1000": c.mvf_vote_1000,
            "mvf_vote_100": c.mvf_vote_100,
            "mvf_engine_note": c.mvf_engine_note,
            "mvf_valuation": c.mvf_valuation,
            "mvf_scoring": c.mvf_scoring,
            "mvf_red_flags": c.mvf_red_flags,
            "quality_gates": c.quality_gates,
            "iqi_score": c.iqi_score,
            "mvf_iqi_reconciliation": c.mvf_iqi_reconciliation,
            "net_yield": c.net_yield,
            "edgar_cross_check": c.edgar_cross_check,
            "confidence_score": c.confidence_score,
            "variation_5y": c.variation_5y,
            "intrinsic_value": c.intrinsic_value,
            "ideal_purchase_price_mos": c.ideal_purchase_price_mos,
            "margin_of_safety_pct": c.margin_of_safety_pct,
            "solidita": c.solidita,
        } for c in top],
        "speculative_candidates": spec_list,
        "special_situations": special_list,
        "filiere_strategiche": filiere_data or {},
    }



# =============================================================================
# SEZIONE 8-bis — ESECUZIONE A FASI SEPARATE
# =============================================================================
#
# Perche' esiste. Un run completo fa circa 7.000 richieste a Yahoo:
#   market context      36        Tier 2 fase 1     300
#   Tier 1 fase 1      600        Tier 2 fase 2     920
#   Tier 1 fase 2    3.738        Tier 3          1.290
#   portafogli          90
# Dai log, Yahoo comincia a rifiutare l'handshake del crumb fra le 4.300 e le
# 5.000 richieste cumulate: il Tier 1 arriva in fondo, tutto il resto trova la
# porta chiusa. Il Tier 1 fase 2 da solo e' il 54% del totale.
#
# Spezzando il run in fasi lanciate a mezz'ora di distanza, ogni fascia resta
# sotto le 2.000 richieste. E c'e' un secondo vantaggio, piu' importante:
# run distinti girano su runner distinti, quindi con indirizzi IP distinti.
# Ogni fascia riparte pulita sia come sessione sia come provenienza.
#
# Ogni fase scrive la propria porzione in parts/<data>/<fase>.json con le
# stesse chiavi del payload finale; `assembla` le rimette insieme. Se una
# fase manca, l'assemblaggio procede senza quella porzione e lo dichiara:
# meglio un briefing con un tier in meno che nessun briefing.

FASI = ("tutto", "contesto", "tier1", "tier2", "tier3", "filiere", "assembla")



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

def _parts_dir(out_dir) -> Path:
    return Path(out_dir) / "parts" / data_briefing()


def _scrivi_parte(out_dir, nome: str, dati: dict) -> Path:
    d = _parts_dir(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{nome}.json"
    f.write_text(json.dumps(dati, indent=2, default=str))
    log.info("Fase '%s' salvata in %s", nome, f)
    return f


def _leggi_parti(out_dir) -> dict:
    d = _parts_dir(out_dir)
    if not d.exists():
        return {}
    parti = {}
    for f in sorted(d.glob("*.json")):
        try:
            parti[f.stem] = json.loads(f.read_text())
        except Exception as e:
            log.error("Parte %s illeggibile: %s", f.name, e)
    return parti


def _affetta(tickers: list, spec: Optional[str]) -> list:
    """`--slice 1/3` tiene un terzo dei ticker, a passo alternato.

    Il passo alternato e non un taglio contiguo: la lista arriva ordinata per
    punteggio TV, quindi una fetta contigua prenderebbe solo i migliori o solo
    i peggiori. Cosi' ogni fetta e' rappresentativa dell'intero universo.
    """
    if not spec:
        return tickers
    try:
        i, n = (int(x) for x in spec.split("/"))
    except Exception:
        log.error("--slice malformato (%r): atteso i/n, es. 1/3. Ignorato.", spec)
        return tickers
    if not (1 <= i <= n):
        log.error("--slice %s fuori intervallo: atteso 1<=i<=n. Ignorato.", spec)
        return tickers
    fetta = tickers[i - 1::n]
    log.info("Slice %d/%d: %d ticker su %d", i, n, len(fetta), len(tickers))
    return fetta


# =============================================================================
# SEZIONE 9 — CLI
# =============================================================================


def _insiemi_da_parti(out_dir) -> tuple[set, set]:
    """Ticker gia' coperti dalle fasi precedenti, letti dalle parti.

    Il Tier 2 esclude quanto visto dal Tier 1 e il Tier 3 esclude entrambi,
    per non rianalizzare gli stessi titoli. In modalita' a fasi quei due
    insiemi non esistono in memoria — vivono nelle parti gia' scritte.
    """
    parti = _leggi_parti(out_dir)
    t1: set = set()
    for k, v in parti.items():
        if k.startswith("tier1"):
            t1.update(v.get("universo") or [])
            t1.update(c.get("ticker") for c in v.get("candidates", []) if c.get("ticker"))
    t2 = {c.get("ticker") for c in parti.get("tier2", {}).get("speculative_candidates", [])
          if c.get("ticker")}
    return t1, t2


def _assembla(args) -> None:
    """Ricompone le parti prodotte dalle fasi in un unico JSON.

    Regole, tutte nella stessa direzione: una fase mancante non deve far
    fallire il briefing. Se manca il Tier 2, il briefing esce senza tier
    catalyst e lo dice; se manca il Tier 1 non c'e' briefing da fare e
    l'assemblaggio fallisce, perche' pubblicare una rassegna senza candidati
    di qualita' sarebbe peggio che non pubblicarla.
    """
    parti = _leggi_parti(args.output)
    if not parti:
        log.error("Nessuna parte trovata in %s: le fasi non hanno girato.",
                  _parts_dir(args.output))
        sys.exit(1)

    candidati: list = []
    n_screened = 0
    universo = 0
    fette = sorted(k for k in parti if k.startswith("tier1"))
    for k in fette:
        candidati.extend(parti[k].get("candidates", []))
        n_screened += parti[k].get("n_screened", 0)
        universo += parti[k].get("universo_interrogato", 0)

    if not candidati:
        log.error("Nessun candidato Tier 1 fra le parti (%s). Senza Tier 1 il "
                  "briefing non ha basi: meglio fallire che pubblicare vuoto.",
                  ", ".join(sorted(parti)) or "nessuna")
        sys.exit(1)

    # Famiglia di settore e sconto dai massimi vengono dall'universo (dati
    # TradingView): servono al radar settoriale del briefing.
    meta = parti.get("universo_tv", {}).get("meta", {})
    for cand in candidati:
        mt = meta.get(cand.get("ticker"))
        if mt and isinstance(mt, dict) and "famiglia" in mt:
            cand["tv"] = mt

    # Le fette arrivano gia' valutate: qui si riordina e si taglia, come
    # farebbe output_results su un run unico.
    candidati.sort(key=lambda c: c.get("score") or 0, reverse=True)
    candidati = candidati[:args.top]

    date_tag = data_briefing()
    payload = {
        "date": date_tag,
        "n_screened": n_screened,
        "n_passing": len(candidati),
        "market_context": {
            **parti.get("contesto", {}).get("market_context", {}),
            # sconto mediano dai massimi per famiglia, su tutto l'universo
            "famiglie_sconto_mediano": meta.get("_sconto_famiglie") or {},
        },
        "candidates": candidati,
        "speculative_candidates": parti.get("tier2", {}).get("speculative_candidates", []),
        "special_situations": parti.get("tier3", {}).get("special_situations", []),
        "filiere_strategiche": parti.get("filiere", {}).get("filiere_strategiche", {}),
        # Tracciabilita': chi legge il JSON deve poter sapere che e' stato
        # costruito a pezzi, e quali pezzi mancano.
        "assemblato_da": sorted(parti),
    }

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"screener_{date_tag}.json"
    json_path.write_text(json.dumps(payload, indent=2, default=str))

    if candidati:
        colonne = ["ticker", "name", "sector", "market", "price", "score",
                   "mvf_vote_1000", "instrument_class"]
        righe = [{c: r.get(c) for c in colonne} for r in candidati]
        pd.DataFrame(righe).to_csv(out_dir / f"screener_{date_tag}.csv", index=False)

    attese = {"contesto", "tier2", "tier3", "filiere"}
    mancanti = sorted(attese - set(parti))
    log.info("ASSEMBLATO — T1:%d quality (da %d fette, universo %d) | T2:%d | "
             "T3:%d | filiere:%d",
             len(candidati), len(fette), universo,
             len(payload["speculative_candidates"]),
             len(payload["special_situations"]),
             sum(len(v) for v in payload["filiere_strategiche"].values()))
    if mancanti:
        log.warning("Fasi assenti: %s. Il briefing uscira' senza quelle "
                    "sezioni.", ", ".join(mancanti))
    log.info("Output: %s", json_path)
    _log_coverage(len(candidati), args.output)


META_UNIVERSO: dict = {}      # ticker -> famiglia, paese, sconto...
MEDIANE_OPM: dict = {}        # famiglia -> mediana margine operativo (frazione)


def _carica_meta_universo(meta: dict) -> None:
    """Rende disponibili al voto la famiglia di ogni titolo e le mediane di settore."""
    global META_UNIVERSO, MEDIANE_OPM
    META_UNIVERSO = {k: v for k, v in meta.items() if not k.startswith("_")}
    MEDIANE_OPM = meta.get("_mediane_opm") or {}


def _universo_dm_condiviso(args) -> list:
    """Universo DM, costruito una volta sola per giornata e condiviso.

    Le tre fette del Tier 1 girano a 30 minuti l'una dall'altra e ognuna
    rifaceva la query a TradingView. I punteggi dipendono dal prezzo (sconto
    dai massimi, P/E): con prezzi diversi fra una fetta e l'altra l'ordine
    cambia e il passo alternato (1/3, 2/3, 3/3) salta o duplica dei titoli.
    La prima fetta salva l'universo nelle parti; le altre lo rileggono.
    """
    snap = _parts_dir(args.output) / "universo_tv.json"
    if snap.exists():
        try:
            d = json.loads(snap.read_text())
            if d.get("tickers"):
                log.info("Universo DM riletto da %s: %d ticker", snap, len(d["tickers"]))
                _carica_meta_universo(d.get("meta") or {})
                return d["tickers"]
        except Exception as e:
            log.warning("Snapshot universo illeggibile (%s): lo ricostruisco.", e)
    tickers, meta = build_universe_dm(
        min_mcap_m=args.min_mcap, min_price=CONFIG["min_price_usd"],
        cap=args.universe_cap)
    if tickers:
        _scrivi_parte(args.output, "universo_tv", {"tickers": tickers, "meta": meta})
    _carica_meta_universo(meta)
    return tickers


def main():
    p = argparse.ArgumentParser(description="MVF v3.0 Stock Screener (tre tier + market context)")
    p.add_argument("--region",
                   choices=["DM", "US", "EU", "ASIA", "GLOBAL", "LATAM", "AFRICA_ME"],
                   default="DM",
                   help="DM = solo mercati sviluppati, universo stratificato "
                        "per settore (default). Le altre regioni usano il "
                        "vecchio universo per capitalizzazione.")
    p.add_argument("--strategy", choices=["income", "post_news", "quality", "all"], default="all")
    p.add_argument("--min-mcap", type=int, default=CONFIG["min_market_cap_million"])
    p.add_argument("--top", type=int, default=500,
                   help="Top N candidati con valutazione MVF v3.0 completa (default 500)")
    p.add_argument("--top-speculative", type=int, default=25)
    p.add_argument("--top-special", type=int, default=15)
    p.add_argument("--limit-per-market", type=int, default=50,
                   help="Solo regioni diverse da DM: righe TV per mercato (default 50)")
    p.add_argument("--universe-cap", type=int, default=600,
                   help="Cap finale universe Tier 1 prima di yfinance (default 600)")
    p.add_argument("--no-speculative", action="store_true")
    p.add_argument("--no-special", action="store_true")
    p.add_argument("--no-market-context", action="store_true")
    p.add_argument("--no-filiere", action="store_true",
                   help="Disattiva screener filiere strategiche dedicato")
    p.add_argument("--sector", default=None)
    p.add_argument("--output", type=Path, default=Path("./data/screener_results"))
    p.add_argument("--stage", choices=list(FASI), default="tutto",
                   help="Esegue una sola fase e ne salva la porzione. "
                        "'tutto' (default) e' il comportamento storico in un "
                        "unico passaggio; 'assembla' ricompone le parti.")
    p.add_argument("--slice", dest="fetta", default=None, metavar="i/n",
                   help="Solo con --stage tier1: lavora la fetta i di n "
                        "dell'universo, a passo alternato (es. 2/3).")
    args = p.parse_args()

    fase = args.stage

    if fase == "assembla":
        _assembla(args)
        return

    CONFIG["min_market_cap_million"] = args.min_mcap

    # Inizializza sessione yfinance prima di qualsiasi chiamata. La fase
    # 'filiere' non ne ha bisogno: interroga solo TradingView, e aprire un
    # handshake con Yahoo per poi non usarlo e' una richiesta regalata al
    # contatore che stiamo cercando di non saturare.
    if fase != "filiere":
        log.info("Inizializzazione sessione yfinance...")
        _refresh_yfinance_session()

    # ---- Market Context Layer (in parallelo con Tier 1 TV fetch) ----
    market_ctx: dict = {}
    if not args.no_market_context and fase in ("tutto", "contesto"):
        log.info("=== MARKET CONTEXT: fetch ETF settoriali e regionali ===")
        market_ctx = build_market_context()
        log.info("Market context: %d settori, %d regioni, %d macro",
                 len(market_ctx.get("sectors", {})),
                 len(market_ctx.get("regions", {})),
                 len(market_ctx.get("macro", {})))
        if fase == "contesto":
            _scrivi_parte(args.output, "contesto", {"market_context": market_ctx})
            log.info(YF_HEALTH.riepilogo())
            return

    # ---- Tier 1: Quality/Income Universe ----
    # Gestito solo dalle fasi che lo riguardano. Senza questa guardia ogni
    # fase rieseguiva l'intero Tier 1 prima della propria — cioe' 4.300
    # richieste a Yahoo — annullando esattamente cio' che lo staging serve
    # a ottenere. Preso eseguendo `--stage filiere` e vedendolo chiamare
    # Yahoo, cosa che quella fase non deve fare affatto.
    cands: list = []
    tickers: list = []
    if fase not in ("tutto", "tier1"):
        tier1_set, tier2_set = _insiemi_da_parti(args.output)
        log.info("Fase '%s': Tier 1 non rieseguito. Esclusioni dalle parti: "
                 "%d ticker Tier 1, %d Tier 2.", fase, len(tier1_set), len(tier2_set))
    else:
        tier2_set = set()
        log.info("=== TIER 1: Quality/Income Universe (mcap>%dM, limit/mkt=%d) ===",
                 args.min_mcap, args.limit_per_market)
        if args.region == "DM":
            tickers = _universo_dm_condiviso(args)
        else:
            tickers = build_universe_tradingview(
                region=args.region, min_mcap_m=args.min_mcap,
                min_price=CONFIG["min_price_usd"],
                limit_per_market=args.limit_per_market,
                sector_filter=args.sector,
                total_limit=args.universe_cap,
            )
        if not tickers and args.region in ("US", "GLOBAL") and FINVIZ_OK:
            log.warning("Tentativo fallback finvizfinance...")
            tickers = build_universe_finviz_fallback(args.min_mcap, args.sector, args.limit_per_market)
        if not tickers:
            log.error("Universe Tier 1 vuoto.")
            sys.exit(1)

        tickers = _affetta(tickers, args.fetta)
        cands = screen_universe(tickers, strategy=args.strategy)
        log.info("Tier 1 candidati post-filtri: %d", len(cands))

        compute_sector_relative_scores(cands)
        log.info("Sector-relative scoring applicato")
        tier1_set = set(tickers)

        if fase == "tier1":
            top = sorted(cands, key=lambda c: c.composite_score or 0, reverse=True)[:args.top]
            payload = _costruisci_payload(data_briefing(),
                                          cands, top, [], [], {}, {})
            nome = f"tier1_{args.fetta.replace('/', '-')}" if args.fetta else "tier1"
            _scrivi_parte(args.output, nome, {
                "candidates": payload["candidates"],
                "n_screened": len(cands),
                "universo_interrogato": len(tickers),
                # Serve alle fasi successive per non rianalizzare gli stessi
                # titoli: e' l'universo interrogato, non i soli superstiti.
                "universo": tickers,
            })
            log.info(YF_HEALTH.riepilogo())
            if YF_HEALTH.degradato:
                log.error("RATE LIMITING durante il Tier 1: la fetta e' incompleta.")
            return

    # Refresh sessione yfinance tra i tier per evitare 401 Unauthorized
    # (il crumb Yahoo Finance si invalida dopo molte richieste parallele).
    # Solo per le fasi che poi Yahoo lo interrogano davvero: il refresh e'
    # esso stesso una richiesta a Yahoo, e farla da 'filiere' — che parla
    # solo con TradingView — significa bussare a una porta senza motivo.
    sessione_ok = True
    if fase in ("tutto", "tier2", "tier3"):
        YF_HEALTH.azzera_pausa(anche_budget=True)
        sessione_ok = _refresh_yfinance_session()

    # ---- Tier 2: Speculative / Catalyst Universe ----
    # NB: tier2_set NON va reinizializzato qui. Nelle fasi successive alla
    # tier2 arriva gia' popolato da _insiemi_da_parti(): azzerarlo faceva
    # sparire l'esclusione che il log aveva appena dichiarato di aver letto.
    spec_cands: list[SpeculativeCandidate] = []
    if not args.no_speculative and fase in ("tutto", "tier2"):
        log.info("=== TIER 2: Speculative/Catalyst Universe ===")
        if not sessione_ok:
            # Senza sessione, macinare 800 ticker produce 800 errori 401 e
            # zero candidati: meglio dirlo e non sprecare due minuti.
            log.error("Tier 2 SALTATO: sessione yfinance non disponibile.")
            spec_tickers = []
        else:
            spec_tickers = build_speculative_universe_tv(region=args.region)
        if spec_tickers:
            spec_tickers_new = [t for t in spec_tickers if t not in tier1_set]
            log.info("Tier 2: %d ticker nuovi (esclusi %d già in Tier 1)",
                     len(spec_tickers_new), len(spec_tickers) - len(spec_tickers_new))
            # 15 thread erano la causa, non la cura: la raffica parallela
            # reinvalidava il crumb appena rinnovato. 6 è sostenibile.
            # Stessa concorrenza del Tier 1, non di piu': i tier girano in
            # coda, quando la sessione ha gia' incassato migliaia di richieste.
            spec_cands = screen_speculative_universe(
                spec_tickers_new, top_n=args.top_speculative,
                max_workers=_workers_yfinance())
            tier2_set = {sc.ticker for sc in spec_cands}
            log.info("Tier 2 candidati: %d", len(spec_cands))
            if not spec_cands:
                log.warning("Tier 2: %d ticker analizzati, 0 candidati — "
                            "verificare se è selettività dei filtri o sessione degradata.",
                            len(spec_tickers_new))
        elif sessione_ok:
            log.warning("Tier 2 universe vuoto.")

    if fase == "tier2":
        _, _, spec_list, _ = _porzioni_serializzate([], spec_cands, [])
        _scrivi_parte(args.output, "tier2", {"speculative_candidates": spec_list})
        log.info(YF_HEALTH.riepilogo())
        return

    if fase in ("tutto", "tier3"):
        YF_HEALTH.azzera_pausa(anche_budget=True)
        sessione_ok = _refresh_yfinance_session()

    # ---- Tier 3: Special Situations ----
    special_cands: list[SpecialCandidate] = []
    if not args.no_special and fase in ("tutto", "tier3"):
        log.info("=== TIER 3: Special Situations (deep value + fallen angels) ===")
        if not sessione_ok:
            log.error("Tier 3 SALTATO: sessione yfinance non disponibile.")
            sp_buckets = {}
        else:
            sp_buckets = build_special_situations_tv(region=args.region)
        if any(sp_buckets.values()):
            special_cands = screen_special_situations(
                sp_buckets, tier1_set, tier2_set, top_n=args.top_special,
                max_workers=_workers_yfinance(),
            )
            log.info("Tier 3 special situations: %d", len(special_cands))
            if not special_cands:
                log.warning("Tier 3: bucket popolati ma 0 candidati — "
                            "verificare se è selettività dei filtri o sessione degradata.")
        elif sessione_ok:
            log.warning("Tier 3 universe vuoto.")

    if fase == "tier3":
        _, _, _, special_list = _porzioni_serializzate([], [], special_cands)
        _scrivi_parte(args.output, "tier3", {"special_situations": special_list})
        log.info(YF_HEALTH.riepilogo())
        return

    # ---- Filiere strategiche (screener dedicato) ----
    filiere_data: dict = {}
    if not args.no_filiere and fase in ("tutto", "filiere"):
        log.info("=== FILIERE STRATEGICHE: screener dedicato ===")
        try:
            filiere_data = filiere_mod.run_all_filiere()
            total_fil = sum(len(v) for v in filiere_data.values())
            log.info("Filiere screener: %d filiere, %d candidati totali",
                     len(filiere_data), total_fil)
        except Exception as e:
            log.warning("Filiere screener fallito: %s", e)

    if fase == "filiere":
        _scrivi_parte(args.output, "filiere", {"filiere_strategiche": filiere_data})
        return

    # ---- Output ----
    csv_path, json_path = output_results(
        cands, args.output, top_n=args.top,
        speculative_cands=spec_cands,
        special_cands=special_cands,
        market_context=market_ctx,
        filiere_data=filiere_data,
    )
    log.info("Output: %s | %s", csv_path, json_path)
    log.info("TOTALE — T1:%d quality (MVF v%s) | T2:%d catalyst | T3:%d special | filiere:%d | ctx:%s",
             min(len(cands), args.top), mvf.MVF_VERSION, len(spec_cands),
             len(special_cands),
             sum(len(v) for v in filiere_data.values()) if filiere_data else 0,
             "ok" if market_ctx else "skip")

    if EDGAR_OK:
        log.info(edgar.EdgarClient.run_summary())

    # Salute della fonte dati. Va emesso sempre e a fine run: un modulo
    # silenzioso e' indistinguibile da un modulo che non ha mai girato.
    log.info(YF_HEALTH.riepilogo())
    if YF_HEALTH.degradato:
        log.error("RATE LIMITING: Yahoo ha rifiutato %d richieste. I conteggi "
                  "di questo run sono per difetto e il briefing NON e' "
                  "confrontabile con i precedenti. Ridurre SCREENER_WORKERS "
                  "o --universe-cap se il fenomeno persiste.",
                  YF_HEALTH.rate_limited)

    # Log di copertura + allerta su scostamento (RISK-ASSESSMENT-yfinance §4.4).
    # Il rischio dominante di yfinance non e' il dato sbagliato: e' il dato
    # assente che passa inosservato. Tre run dello stesso giorno hanno
    # prodotto 240, 174 e 65 candidati senza sollevare un solo errore fatale.
    _log_coverage(len(cands), args.output)


if __name__ == "__main__":
    main()
