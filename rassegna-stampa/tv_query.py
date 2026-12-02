"""Client minimo per lo scanner di TradingView.

Sostituisce il pacchetto `tradingview-screener`, sparito da PyPI il 1-2
dicembre 2026: `pip install` non trovava piu' nessuna versione e ogni fascia
del workflow falliva gia' all'installazione delle dipendenze, anche quelle
che TradingView non lo usano. Quel pacchetto era un involucro sottile attorno
a una sola chiamata HTTP; qui c'e' solo la parte che la pipeline usa, con la
stessa interfaccia e la stessa semantica della serie 2.x:

    q = (Query().set_markets("italy")
         .select("name", "close", "market_cap_basic")
         .where(Column("market_cap_basic") > 1e9, Column("name").isin([...]))
         .order_by("market_cap_basic", ascending=False)
         .limit(100))
    totale, df = q.get_scanner_data()   # df: colonna "ticker" + le colonne scelte

Come nella 2.x, `where()` SOSTITUISCE i filtri precedenti (non li somma) e
`limit()` fissa la fine dell'intervallo di righe.
"""
from __future__ import annotations

from typing import Any

import pandas as pd
import requests

URL = "https://scanner.tradingview.com/{market}/scan"
TIMEOUT = 20

HEADERS = {
    "accept": "text/plain, */*; q=0.01",
    "content-type": "application/json; charset=UTF-8",
    "origin": "https://www.tradingview.com",
    "referer": "https://www.tradingview.com/",
    "user-agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    "accept-language": "en-US,en;q=0.9,it;q=0.8",
}


class Column:
    """Un campo dello scanner; i confronti producono i filtri dell'API."""

    def __init__(self, name: str) -> None:
        self.name = name

    def _op(self, operazione: str, valore: Any) -> dict:
        return {"left": self.name, "operation": operazione, "right": valore}

    def __gt__(self, other: Any) -> dict:
        return self._op("greater", other)

    def __ge__(self, other: Any) -> dict:
        return self._op("egreater", other)

    def __lt__(self, other: Any) -> dict:
        return self._op("less", other)

    def __le__(self, other: Any) -> dict:
        return self._op("eless", other)

    def __eq__(self, other: Any) -> dict:  # type: ignore[override]
        return self._op("equal", other)

    def __ne__(self, other: Any) -> dict:  # type: ignore[override]
        return self._op("nequal", other)

    def isin(self, valori) -> dict:
        return self._op("in_range", list(valori))

    __hash__ = None  # type: ignore[assignment]  # == restituisce un filtro


class Query:
    def __init__(self) -> None:
        self.query: dict = {
            "markets": ["america"],
            "symbols": {"query": {"types": []}, "tickers": []},
            "options": {"lang": "en"},
            "columns": ["name", "close", "volume", "market_cap_basic"],
            "sort": {"sortBy": "Value.Traded", "sortOrder": "desc"},
            "range": [0, 50],
        }
        self.url = URL.format(market="america")

    def set_markets(self, *mercati: str) -> "Query":
        if len(mercati) == 1:
            self.url = URL.format(market=mercati[0])
        else:
            self.url = URL.format(market="global")
        self.query["markets"] = list(mercati)
        return self

    def select(self, *colonne: str) -> "Query":
        self.query["columns"] = list(colonne)
        return self

    def where(self, *filtri: dict) -> "Query":
        self.query["filter"] = list(filtri)
        return self

    def order_by(self, colonna: str, ascending: bool = True,
                 nulls_first: bool = False) -> "Query":
        self.query["sort"] = {"sortBy": colonna,
                              "sortOrder": "asc" if ascending else "desc",
                              "nullsFirst": nulls_first}
        return self

    def offset(self, n: int) -> "Query":
        self.query["range"][0] = n
        return self

    def limit(self, n: int) -> "Query":
        self.query["range"][1] = n
        return self

    def get_scanner_data(self, **kwargs) -> tuple[int, pd.DataFrame]:
        kwargs.setdefault("headers", HEADERS)
        kwargs.setdefault("timeout", TIMEOUT)
        r = requests.post(self.url, json=self.query, **kwargs)
        if not r.ok:
            r.reason = f"{r.reason}\n Body: {r.text[:500]}\n"
            r.raise_for_status()
        dati = r.json()
        righe = dati.get("data") or []
        colonne = ["ticker", *self.query.get("columns", [])]
        df = pd.DataFrame(([riga["s"], *riga["d"]] for riga in righe), columns=colonne)
        return int(dati.get("totalCount") or 0), df
