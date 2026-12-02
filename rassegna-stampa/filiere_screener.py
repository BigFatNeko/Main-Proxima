"""
Filiere strategiche — screener dedicato.

Per ciascuna filiera lancia una query TradingView mirata con criteri propri:
  - filtri per industry/sector specifici della filiera
  - cap market cap differenziato
  - ranking per metriche rilevanti (yield + value + momentum)

Filiere coperte (15):
  Classiche: semiconduttori, difesa, uranio_nucleare, energia_oilgas,
             rare_earth_metalli, batterie_litio_storage, gestione_rifiuti,
             consumer_staples, helium_gas_industriali
  Nuove (poco analizzate): agroalimentare_upstream, siderurgia_metalli_speciali,
             shipping_marittimo, infrastrutture_idriche,
             riassicurazione_specialty, packaging_foreste

Output: candidati per filiera, ognuno con tag filiera + bottleneck score.
"""

from __future__ import annotations
import logging
from typing import Optional

log = logging.getLogger("filiere")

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


# Definizione filiere con industry TradingView e criteri specifici
FILIERE_DEFINITIONS = {
    "semiconduttori": {
        "industries": ["Semiconductors", "Electronic Production Equipment",
                       "Electronic Components"],
        "min_mcap_m": 500,
        "max_per_filiera": 40,
        "bottleneck_keywords": ["lithography", "EUV", "foundry", "fabless"],
    },
    "difesa": {
        "industries": ["Aerospace & Defense"],
        "min_mcap_m": 300,
        "max_per_filiera": 30,
        "bottleneck_keywords": ["missile", "radar", "satellite", "drone"],
    },
    "uranio_nucleare": {
        # TradingView non ha un'industria "uranio": i produttori stanno in
        # "Other Metals/Minerals" con tutti gli altri minatori, quindi si
        # filtra anche sul nome della societa'.
        "industries": ["Other Metals/Minerals", "Coal"],
        "parole_nel_nome": ["uranium", "nuclear", "cameco", "nexgen", "denison",
                            "kazatomprom", "paladin", "boss energy", "centrus",
                            "energy fuels", "fission", "deep yellow", "ur-energy",
                            "bannerman", "lotus resources", "yellow cake"],
        "min_mcap_m": 50,
        "max_per_filiera": 25,
        "bottleneck_keywords": ["uranium", "nuclear", "fuel cycle"],
    },
    "energia_oilgas": {
        "industries": ["Oil & Gas Production", "Integrated Oil",
                       "Oil Refining/Marketing", "Oil & Gas Pipelines",
                       "Contract Drilling", "Oilfield Services/Equipment"],
        "min_mcap_m": 300,
        "max_per_filiera": 35,
        "bottleneck_keywords": ["LNG", "midstream", "pipeline", "oil", "gas", "refin"],
    },
    "rare_earth_metalli": {
        # Rame, litio, nichel, terre rare: "Other Metals/Minerals" in TradingView
        "industries": ["Other Metals/Minerals"],
        "min_mcap_m": 100,
        "max_per_filiera": 30,
        "bottleneck_keywords": ["rare earth", "neodymium", "lithium",
                                "cobalt", "tungsten", "nickel", "copper", "zinc"],
    },
    "batterie_litio_storage": {
        # Celle e accumulo: "Electrical Products"; litio: "Chemicals: Specialty";
        # veicoli elettrici: "Motor Vehicles" e "Auto Parts: OEM"
        "industries": ["Electrical Products", "Electronic Components",
                       "Chemicals: Specialty", "Motor Vehicles", "Auto Parts: OEM"],
        "min_mcap_m": 100,
        "max_per_filiera": 25,
        "bottleneck_keywords": ["battery", "lithium", "storage", "EV", "electric"],
    },
    "gestione_rifiuti": {
        # Prima c'era anche "Engineering & Construction": riempiva la filiera
        # di costruttori che coi rifiuti non c'entrano.
        "industries": ["Environmental Services"],
        "min_mcap_m": 200,
        "max_per_filiera": 20,
        "bottleneck_keywords": ["landfill", "recycling", "hazardous"],
    },
    "consumer_staples": {
        "industries": ["Food Distributors", "Food: Major Diversified",
                       "Food: Specialty/Candy", "Food: Meat/Fish/Dairy",
                       "Household/Personal Care", "Beverages: Non-Alcoholic",
                       "Tobacco"],
        "min_mcap_m": 500,
        "max_per_filiera": 30,
        "bottleneck_keywords": ["brand", "distribution"],
    },
    "helium_gas_industriali": {
        # Linde, Air Liquide, Air Products, Nippon Sanso stanno fra i chimici:
        # si filtra sul nome per non prendere tutta la chimica.
        "industries": ["Chemicals: Major Diversified", "Chemicals: Specialty",
                       "Industrial Specialties", "Wholesale Distributors"],
        "parole_nel_nome": ["linde", "air liquide", "air products", "nippon sanso",
                            "messer", "helium", "industrial gas", "sol s.p.a",
                            "sol spa", "air water"],
        "min_mcap_m": 300,
        "max_per_filiera": 15,
        "bottleneck_keywords": ["helium", "industrial gas", "air", "gas", "linde",
                                "praxair", "liquid"],
    },

    # ── NUOVE FILIERE POCO ANALIZZATE ─────────────────────────────────────────

    "agroalimentare_upstream": {
        # Fertilizzanti e agrofarmaci: "Chemicals: Agricultural"; macchine
        # agricole: "Trucks/Construction/Farm Machinery"; sementi e
        # commercio di materie prime agricole: "Agricultural Commodities/Milling"
        "industries": ["Chemicals: Agricultural",
                       "Trucks/Construction/Farm Machinery",
                       "Agricultural Commodities/Milling"],
        "min_mcap_m": 200,
        "max_per_filiera": 25,
        "bottleneck_keywords": ["fertilizer", "potash", "nitrogen", "seed",
                                "crop protection", "pesticide", "agro", "farm",
                                "harvest", "agricultural"],
    },

    "siderurgia_metalli_speciali": {
        # Acciaio, alluminio, metalli speciali (titanio, nichel, tungsteno).
        # Cicliche con forte pricing power in fasi di capex industriale.
        # Spesso scambiate a multipli bassi anche in peak cycle (value trap? no).
        # Nucor, Steel Dynamics, ArcelorMittal, Alcoa, Norsk Hydro.
        "industries": ["Steel", "Aluminum"],
        "min_mcap_m": 300,
        "max_per_filiera": 25,
        "bottleneck_keywords": ["steel", "aluminum", "stainless", "titanium",
                                "specialty steel", "flat rolled", "long products"],
    },

    "shipping_marittimo": {
        # Container, dry bulk, tankers. Settore massicciamente ciclico,
        # spesso scambiato a discount enorme sul NAV durante i bust.
        # Catalysts: rerouting Suez/Panama, domanda LNG, reshoring supply chain.
        # ZIM, Star Bulk, Nordic American Tankers, Hafnia, TORM.
        "industries": ["Marine Shipping"],
        "min_mcap_m": 100,
        "max_per_filiera": 20,
        "bottleneck_keywords": ["container", "bulk", "tanker", "LNG carrier",
                                "VLCC", "Panamax", "shipping", "fleet"],
    },

    "infrastrutture_idriche": {
        "industries": ["Water Utilities"],
        "min_mcap_m": 200,
        "max_per_filiera": 20,
        "bottleneck_keywords": ["water", "wastewater", "desalination",
                                "purification", "treatment", "utility", "utilities"],
    },

    "riassicurazione_specialty": {
        # TradingView non separa i riassicuratori: Munich Re, Swiss Re, Hannover
        # Re stanno fra "Multi-Line" e "Property/Casualty".
        "industries": ["Property/Casualty Insurance", "Specialty Insurance",
                       "Multi-Line Insurance"],
        "min_mcap_m": 500,
        "max_per_filiera": 20,
        "bottleneck_keywords": ["reinsurance", "insurance", "casualty",
                                "underwriting", "assurance", "life insurance"],
    },

    "packaging_foreste": {
        "industries": ["Containers/Packaging", "Pulp & Paper", "Forest Products"],
        "min_mcap_m": 200,
        "max_per_filiera": 20,
        "bottleneck_keywords": ["packaging", "cardboard", "corrugated",
                                "paper", "lumber", "forest", "timber", "pulp"],
    },
}


# Markets globali per le query filiere.
# "hongkong" senza underscore: lo slug con underscore risponde 404 e ogni
# query filiera su Hong Kong falliva in silenzio. Lo stesso errore era in
# screener.py ed era stato corretto il 31 agosto, ma questa lista non era
# stata controllata — con 15 filiere fa decine di query buttate per run.
FILIERE_MARKETS = [
    "america", "italy", "germany", "france", "spain", "netherlands",
    "switzerland", "uk", "sweden", "norway", "denmark", "japan", "china",
    "hongkong", "korea", "australia", "canada"
]


def screen_filiera_tv(filiera_name: str, definition: dict,
                       markets: list[str]) -> list[dict]:
    """Lancia query TradingView per una filiera.

    Supporta sia filtro per industry (preciso) sia per sector (fallback robusto).
    Il dizionario definizione può avere:
      "industries": [...] → query per Column("industry") == val
      "sectors":    [...] → query per Column("sector")   == val
    Entrambe possono coesistere; i risultati vengono uniti e deduplicati.
    """
    if not TV_OK:
        return []

    from concurrent.futures import ThreadPoolExecutor, as_completed

    all_rows: list[dict] = []
    industries = definition.get("industries", [])
    sectors    = definition.get("sectors", [])
    min_mcap   = definition["min_mcap_m"] * 1_000_000
    parole     = [p.lower() for p in definition.get("parole_nel_nome", [])]

    def query_one(mkt: str, col: str, val: str) -> tuple[list[dict], int]:
        """col = 'industry' oppure 'sector'. Ritorna (righe, righe grezze
        restituite da TradingView prima del filtro sul nome)."""
        rows: list[dict] = []
        grezze = 0
        try:
            q = (Query()
                 .set_markets(mkt)
                 .select("name", "description", "close", "market_cap_basic",
                         "price_earnings_ttm", "sector", "industry",
                         "dividends_yield", "relative_volume_10d_calc",
                         "price_target_average")
                 .where(
                     Column("market_cap_basic") > min_mcap,
                     Column("close") > 1.0,
                     Column(col) == val,
                 )
                 .order_by("market_cap_basic", ascending=False)
                 .limit(50))
            _count, df = q.get_scanner_data()
            if df is None or df.empty:
                return rows, 0
            grezze = len(df)
            for _, row in df.iterrows():
                if parole:
                    nome = f"{row.get('description') or ''} {row.get('name') or ''}".lower()
                    if not any(p in nome for p in parole):
                        continue
                rows.append({
                    "tv_ticker": row["ticker"],
                    "name": row.get("name", ""),
                    "industry": row.get("industry", ""),
                    "sector": row.get("sector", ""),
                    "market_cap": row.get("market_cap_basic") or 0,
                    "price": row.get("close") or 0,
                    "pe": row.get("price_earnings_ttm"),
                    # TradingView: percentuale. Qui frazione, come il resto.
                    "div_yield": (row.get("dividends_yield") or 0) / 100.0,
                    "rel_vol": row.get("relative_volume_10d_calc") or 1.0,
                    "price_target": row.get("price_target_average"),
                    "filiera": filiera_name,
                })
        except Exception as e:
            log.warning("filiera=%s mkt=%s %s=%s err=%s",
                        filiera_name, mkt, col, val, e)
        return rows, grezze

    righe_per_valore: dict = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {}
        for mkt in markets:
            for ind in industries:
                futs[ex.submit(query_one, mkt, "industry", ind)] = ind
            for sec in sectors:
                futs[ex.submit(query_one, mkt, "sector", sec)] = sec
        for fut in as_completed(futs):
            righe, grezze = fut.result()
            all_rows.extend(righe)
            righe_per_valore[futs[fut]] = righe_per_valore.get(futs[fut], 0) + grezze

    # Un nome di settore che TradingView non conosce non da' errore: da'
    # zero righe in silenzio. Cosi' sei filiere su quindici sono rimaste
    # vuote per mesi (nomi Yahoo invece che TradingView, corretti a dicembre
    # 2026). Ora lo si vede nel log.
    for valore, n in sorted(righe_per_valore.items()):
        if n == 0:
            log.warning("Filiera %s: '%s' non da' nessun titolo in nessun mercato "
                        "(nome di settore TradingView sbagliato?)", filiera_name, valore)

    log.info("Filiera %s: %d righe prima di dedup", filiera_name, len(all_rows))

    # dedupe per ticker
    seen = set()
    unique = []
    for r in all_rows:
        if r["tv_ticker"] not in seen:
            seen.add(r["tv_ticker"])
            unique.append(r)

    # bottleneck score = blend market cap (proxy importanza filiera) + rel vol
    # + analyst upside
    def filiera_score(r):
        s = 0.0
        # Market cap log → 0-5
        mc = r["market_cap"]
        if mc > 0:
            import math
            s += min(math.log10(mc / 1e6), 5)
        # Relative volume > 1.5 → segnale attivo
        rv = r["rel_vol"]
        if rv > 2.0:
            s += 2.0
        elif rv > 1.5:
            s += 1.0
        # Analyst upside
        if r["price_target"] and r["price"] > 0:
            upside = (r["price_target"] - r["price"]) / r["price"]
            if upside > 0.20:
                s += 2.0
            elif upside > 0.10:
                s += 1.0
        # Dividend yield
        dy = r["div_yield"]
        if dy > 0.04:
            s += 1.0
        # PE moderato (5-25)
        pe = r["pe"]
        if pe and 5 < pe < 25:
            s += 1.0
        return s

    unique.sort(key=filiera_score, reverse=True)
    max_n = definition.get("max_per_filiera", 25)
    return unique[:max_n]


def run_all_filiere() -> dict:
    """Lancia screening per tutte le filiere. Ritorna dict filiera→[candidati]."""
    log.info("Filiere screener: avvio %d filiere su %d mercati",
             len(FILIERE_DEFINITIONS), len(FILIERE_MARKETS))
    result = {}
    for fname, fdef in FILIERE_DEFINITIONS.items():
        try:
            candidates = screen_filiera_tv(fname, fdef, FILIERE_MARKETS)
            result[fname] = candidates
            log.info("Filiera %s: %d candidati", fname, len(candidates))
        except Exception as e:
            log.warning("Filiera %s fallita: %s", fname, e)
            result[fname] = []

    # Riepilogo finale — visibile in Actions
    ok = [f for f, v in result.items() if v]
    empty = [f for f, v in result.items() if not v]
    log.info("Filiere OK (%d): %s", len(ok), ", ".join(ok))
    if empty:
        log.warning("Filiere vuote (%d): %s", len(empty), ", ".join(empty))
    return result


if __name__ == "__main__":
    import argparse, json as _json
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    ap = argparse.ArgumentParser(description="Debug filiere screener standalone")
    ap.add_argument("--filiera", default=None, help="Testa solo questa filiera")
    ap.add_argument("--markets", default=None, nargs="+", help="Override mercati (default: tutti)")
    args = ap.parse_args()
    mkts = args.markets or FILIERE_MARKETS
    if args.filiera:
        if args.filiera not in FILIERE_DEFINITIONS:
            print(f"Filiera sconosciuta: {args.filiera}. Disponibili: {list(FILIERE_DEFINITIONS)}")
            raise SystemExit(1)
        defs = {args.filiera: FILIERE_DEFINITIONS[args.filiera]}
    else:
        defs = FILIERE_DEFINITIONS
    print(f"\n{'='*60}")
    print(f"TEST FILIERE  —  {len(defs)} filiere × {len(mkts)} mercati")
    print(f"{'='*60}\n")
    for fname, fdef in defs.items():
        cands = screen_filiera_tv(fname, fdef, mkts)
        status = "✓" if cands else "✗ VUOTA"
        print(f"  {status}  {fname}: {len(cands)} candidati")
        for c in cands[:3]:
            print(f"         {c['tv_ticker']:20s} {c['name'][:35]:35s} mcap=${c['market_cap']/1e9:.1f}B")
        print()
