"""Segnali d'occasione: triage leggero con le regole dell'MVF v5.1.5.

Il briefing non puo' fare un'analisi MVF completa su centinaia di titoli
ogni mattina (dati primari, normalizzazione 7-10 anni, IGV sulla mediana a
5 anni, vista del credito...). Puo' pero' usare le CONDIZIONI dell'MVF per
dire quali titoli meritano quell'analisi completa. Questo modulo fa solo
questo: nessun verdetto d'acquisto, solo "vale la pena approfondire, ecco
perche' e cosa va verificato".

Fonte delle regole: skill "mvf-analisi-titoli" v5.1.5 (nucleo.txt), in
particolare:
  - Sez. 8-bis   gate di qualita' (NO-BUY strutturale) -> esclusione;
  - Sez. 8       red flag critici -> esclusione dal triage;
  - Sez. 7       IQI < 30 -> astensione; MoS e prezzo ideale; verdetto
                 ACQUISTA/WATCHLIST/EVITARE dal confronto prezzo-FV;
  - Sez. 7 (v5.1.5) modificatore BILANCIO FORTEZZA (-5 p.p. sul MoS);
  - Sez. 3-ter   moat: rating Morningstar modulato dal test numerico;
  - Sez. 3-ter   segnale di inflessione (accelerazione/decelerazione);
  - Sez. 9D      ciclici: la fase di contrazione e' il momento in cui il
                 prezzo e' basso, ma i dati vanno NORMALIZZATI su un ciclo
                 che contenga una contrazione (v5.1.4);
  - Sez. 7       "multiplo in contrazione con EPS in crescita -> possibile
                 bargain (confermare con Reverse DCF)";
  - Sez. 11-bis  soglie del semaforo.

Cinque tesi, una per ogni modo in cui nasce un'occasione:

  moat_a_sconto        vantaggio competitivo durevole a un prezzo sotto il
                       valore intrinseco;
  qualita_accessibile  qualita' alta che una correzione di mercato o di
                       settore ha portato vicino al valore intrinseco: il
                       titolo "che costa sempre troppo" oggi no;
  ciclico_in_contrazione  ciclico in fase di contrazione con un bilancio che
                       la regge (bilancio fortezza v5.1.5);
  filiera_nuova        filiera in crescita strutturale, titolo in salute
                       (cassa, ROIC, nessuna leva fuori scala), prezzo non
                       estremo;
  anticrisi            filiera durevole e difensiva, titolo in salute, a
                       prezzo interessante.

Ogni titolo compare in una sola tesi (la prima che soddisfa, nell'ordine
sopra) e porta con se' le altre che soddisfa.

Regime S: i dati sono di aggregatori (Yahoo, TradingView), quindi tutto e'
[V] o [U]. Le condizioni che il regime S non puo' verificare (rating del
credito, vista del credito, normalizzazione 7-10 anni, IGV) sono dichiarate
in `da_verificare`, mai assunte vere.
"""
from __future__ import annotations

import statistics
from typing import Callable, Optional

import costi_italia as costi
import universo

VERSIONE_MVF = "5.1.5"

# Classi con metriche di solidita' proprie: il bilancio fortezza non si
# applica (nucleo Sez. 7, passo 1).
CLASSI_SENZA_FORTEZZA = frozenset({
    "banca", "assicurazione", "reit", "mreit", "bdc", "mlp", "preferred",
    "utility"})

# Famiglie di settore dell'universo (universo.py / radar.py).
FAMIGLIE_CICLICHE = frozenset({"energia", "materiali", "industriali",
                               "consumi_ciclici"})
FAMIGLIE_DIFENSIVE = frozenset({"staples", "utility", "sanita", "telecom"})

# Filiere del Tier 1 (screener.compute_filiera_tag).
FILIERE_NUOVE = frozenset({"chip", "difesa", "uranio", "batterie_litio",
                           "rare_earth_metalli", "helium_gas_industriali"})
FILIERE_DUREVOLI = frozenset({"consumer_staples", "gestione_rifiuti"})
FILIERE_CICLICHE = frozenset({"energia"})

ETICHETTE_FILIERA = {
    "chip": "semiconduttori", "difesa": "difesa", "uranio": "uranio e nucleare",
    "batterie_litio": "batterie e accumulo", "rare_earth_metalli":
    "terre rare e metalli critici", "helium_gas_industriali":
    "elio e gas industriali", "consumer_staples": "beni di prima necessita'",
    "gestione_rifiuti": "gestione dei rifiuti", "energia": "energia",
}

# Soglie (nucleo Sez. 11-bis, 7, 8-bis). Le prime due sono del semaforo.
VOTO_VERDE, VOTO_ROSSO = 700, 400
IQI_VERDE, IQI_ROSSO = 70, 40
IQI_ASTENSIONE = 30
FV_VERDE_PCT = 10.0             # fair value vs prezzo >= +10% = verde
ALTMAN_PERICOLO = 1.81
FORTEZZA_LEVA_MAX = 1.0         # debito netto / EBITDA
FORTEZZA_COPERTURA_MIN = 8.0    # EBIT / interessi
INFLESSIONE_SOGLIA = 0.02       # ricavi: +-2 p.p. (Sez. 3-ter)
# Oltre questo upside il fair value del regime S e' quasi sempre un
# artefatto (stesso tetto del radar settoriale).
UPSIDE_MAX_CREDIBILE = 100.0

# Regime di mercato (euristica del briefing, NON dell'MVF: l'MVF valuta un
# titolo alla volta). Serve a dire "il mercato ha messo a sconto la
# qualita'": e' la condizione in cui la tesi qualita_accessibile vale di piu'.
VIX_CORREZIONE, VIX_STRESS = 20.0, 25.0
SCONTO_CORREZIONE, SCONTO_STRESS = 12.0, 20.0   # mediana sconto dai max 52w
SCONTO_FAMIGLIA_CONTRAZIONE = 20.0

ORDINE_TESI = ("moat_a_sconto", "qualita_accessibile", "ciclico_in_contrazione",
               "filiera_nuova", "anticrisi")

ETICHETTE_TESI = {
    "moat_a_sconto": "Moat a sconto",
    "qualita_accessibile": "Qualità che il mercato ha reso accessibile",
    "ciclico_in_contrazione": "Ciclici in contrazione con bilancio fortezza",
    "filiera_nuova": "Filiere nuove, titoli in salute",
    "anticrisi": "Filiere durevoli e anticrisi a prezzo interessante",
}

DESCRIZIONI_TESI = {
    "moat_a_sconto": (
        "Vantaggio competitivo durevole (Morningstar Wide o test numerico "
        "MVF superato) e prezzo sotto il valore intrinseco."),
    "qualita_accessibile": (
        "Aziende di qualità alta che di solito costano troppo: una "
        "correzione del mercato o del settore le ha portate vicino o sotto "
        "il valore intrinseco."),
    "ciclico_in_contrazione": (
        "Ciclici scesi molto dai massimi, nella fase in cui il ciclo è "
        "basso, con un bilancio che regge la contrazione (debito netto "
        "≤ 1x EBITDA, interessi coperti ≥ 8x, Altman fuori pericolo)."),
    "filiera_nuova": (
        "Filiere in crescita strutturale (chip, difesa, nucleare, "
        "accumulo, metalli critici): solo titoli con cassa positiva, ROIC "
        "sopra il costo del capitale e leva sotto controllo."),
    "anticrisi": (
        "Filiere che reggono le crisi (beni di prima necessità, rifiuti, "
        "utility, sanità, telecom): titoli in salute, dividendo "
        "sostenibile, a prezzo sotto il valore intrinseco."),
}

# Cosa deve controllare l'analisi completa, per tesi (dal nucleo v5.1.5).
DA_VERIFICARE_TESI = {
    "moat_a_sconto": [
        "test numerico del moat sui 4 criteri, quota di mercato compresa (3-ter)",
        "IGV: multiplo di oggi contro la propria mediana a 5 anni (Sez. 7)",
        "trend del moat: un declassamento Morningstar cambia la tesi",
    ],
    "qualita_accessibile": [
        "value-trap guard: lo sconto vale solo se EPS e FCF per azione non "
        "sono in calo (Sez. 7, IGV)",
        "guardia di regime: crescita attesa non inferiore di oltre 1/3 a "
        "quella realizzata (IGV)",
        "causa della discesa: notizia societaria o solo mercato?",
    ],
    "ciclico_in_contrazione": [
        "utili e margini NORMALIZZATI su 7-10 anni con almeno una "
        "contrazione del settore (Sez. 9D): il P/E di oggi non dice nulla",
        "fase del ciclo (inizio, espansione, picco, contrazione)",
        "bilancio fortezza: rating investment grade e scadenze a 24 mesi "
        "coperte (vista del credito 7-K), non verificabili qui",
    ],
    "filiera_nuova": [
        "segnale di inflessione su ricavi, margine operativo e FCF "
        "(qui solo ricavi)",
        "Reverse DCF: la crescita implicita nel prezzo è credibile? (F4)",
        "semiconduttori: spareggio 9D/9E (ricavi scesi >15% in un anno "
        "negli ultimi 10 = ciclico)",
    ],
    "anticrisi": [
        "copertura del dividendo con la cassa (CFO / dividendi + capex di "
        "mantenimento)",
        "utility e telecom: metriche di classe (9C, 9P), non quelle "
        "industriali",
        "rendimento netto Italia, non lordo",
    ],
}


# ---------------------------------------------------------------------------
# Lettura dei campi del candidato
# ---------------------------------------------------------------------------

def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _upside_pct(c: dict) -> Optional[float]:
    up = (c.get("mvf_valuation") or {}).get("upside_at_current_pct")
    if up is not None:
        return _num(up)
    fv, px = _num(c.get("intrinsic_value")), _num(c.get("price"))
    if fv and px and px > 0:
        return (fv / px - 1) * 100
    return None


def _famiglia(c: dict) -> Optional[str]:
    return (c.get("tv") or {}).get("famiglia")


def _sconto_massimi(c: dict) -> Optional[float]:
    return _num((c.get("tv") or {}).get("sconto_massimi_pct"))


def _moat(c: dict) -> dict:
    return (c.get("mvf_scoring") or {}).get("moat") or {}


def _iqi(c: dict) -> Optional[float]:
    return _num((c.get("iqi_score") or {}).get("total"))


def _leva(c: dict) -> Optional[float]:
    """Debito netto / EBITDA: dai bilanci Yahoo, altrimenti da TradingView."""
    v = _num((c.get("solidita") or {}).get("net_debt_ebitda"))
    if v is None:
        v = _num((c.get("tv") or {}).get("nd_ebitda"))
    return v


def _copertura(c: dict) -> Optional[float]:
    return _num((c.get("solidita") or {}).get("interest_coverage"))


def _cassa_netta(c: dict) -> Optional[bool]:
    nd = _num((c.get("solidita") or {}).get("net_debt"))
    if nd is not None:
        return nd <= 0
    lev = _leva(c)
    return None if lev is None else lev <= 0


def inflessione(c: dict) -> str:
    """Etichetta della Sez. 3-ter sulla sola serie dei ricavi (regime S)."""
    acc = _num(c.get("earnings_acceleration"))
    if acc is None:
        return "n/d"
    if acc > INFLESSIONE_SOGLIA:
        return "in accelerazione"
    if acc < -INFLESSIONE_SOGLIA:
        return "in decelerazione"
    return "stabile"


def moat_forte(c: dict) -> bool:
    m = _moat(c)
    return (m.get("rating") or "").lower() == "wide" or bool(m.get("test_confermato"))


def multiplo_in_contrazione_con_utili_in_crescita(c: dict) -> bool:
    """Sez. 7: multiplo in contrazione con EPS in crescita -> possibile
    bargain. Approssimato con la variazione dei margini a 5 anni (utili non
    in calo) e lo sconto dai massimi (prezzo sceso)."""
    var = c.get("variation_5y") or {}
    nm = _num(var.get("net_margin_var"))
    om = _num(var.get("operating_margin_var"))
    sconto = _sconto_massimi(c)
    margini_ok = any(v is not None and v >= 0 for v in (nm, om)) and not any(
        v is not None and v < -0.10 for v in (nm, om))
    return bool(margini_ok and sconto is not None and sconto >= 15)


# ---------------------------------------------------------------------------
# Esclusioni e bilancio fortezza
# ---------------------------------------------------------------------------

def motivi_esclusione(c: dict) -> list[str]:
    """Perche' un titolo NON entra nel triage. Lista vuota = ammesso.

    Ordine di precedenza del verdetto MVF (Sez. 7, AZIONE A): gate di
    qualita', gate dati, astensione. Piu' i red flag critici (Sez. 8), che
    rimettono in discussione la tesi, e i fair value non credibili.
    """
    m: list[str] = []
    val = c.get("mvf_valuation") or {}
    if (c.get("quality_gates") or {}).get("active"):
        m.append("gate di qualità")
    if (c.get("confidence_score") or {}).get("gate_active"):
        m.append("gate dati")
    if val.get("abstain") or val.get("engine_available") is False:
        m.append("astensione o motore non disponibile")
    iqi = _iqi(c)
    if iqi is not None and iqi < IQI_ASTENSIONE:
        m.append("IQI sotto 30")
    if (c.get("mvf_red_flags") or {}).get("critical"):
        m.append("red flag critico")
    if not c.get("mvf_vote_1000"):
        m.append("nessun voto")
    up = _upside_pct(c)
    if up is None:
        m.append("fair value non calcolabile")
    elif up > UPSIDE_MAX_CREDIBILE:
        m.append("fair value non credibile")
    if val.get("dispersion_flag") == "dispersione_alta":
        m.append("modelli troppo dispersi")
    return m


def bilancio_fortezza(c: dict) -> dict:
    """Modificatore BILANCIO FORTEZZA della v5.1.5 (Sez. 7, passo 1).

    Condizioni: (a) debito netto/EBITDA <= 1,0x o cassa netta; (b) rating
    investment grade o nessun rating; (c) copertura EBIT/interessi >= 8x e
    Altman fuori pericolo; (d) vista del credito verde; (e) nessun gate.
    Il regime S verifica (a), (c) ed (e); (b) e (d) restano da verificare.
    `esito` True solo se le tre verificabili passano.
    """
    classe = (c.get("instrument_class") or "common").lower()
    if classe in CLASSI_SENZA_FORTEZZA:
        return {"esito": None, "motivo": f"non si applica alla classe {classe}"}
    leva = _leva(c)
    cassa_netta = _cassa_netta(c)
    copertura = _copertura(c)
    altman = _num((c.get("metrics") or {}).get("altman_z"))
    a = True if cassa_netta else (None if leva is None else leva <= FORTEZZA_LEVA_MAX)
    if copertura is None and cassa_netta:
        c_cop = True            # senza debito netto gli interessi non pesano
    else:
        c_cop = None if copertura is None else copertura >= FORTEZZA_COPERTURA_MIN
    c_alt = None if altman is None else altman >= ALTMAN_PERICOLO
    e = not (c.get("quality_gates") or {}).get("active")
    verificate = {"a_leva": a, "c_copertura_interessi": c_cop,
                  "c_altman_fuori_pericolo": c_alt, "e_nessun_gate": e}
    if any(v is False for v in verificate.values()):
        esito = False
    elif any(v is None for v in verificate.values()):
        esito = None
    else:
        esito = True
    out = {
        "esito": esito,
        "condizioni": verificate,
        "valori": {"debito_netto_ebitda": None if leva is None else round(leva, 2),
                   "copertura_interessi": None if copertura is None else round(copertura, 1),
                   "altman_z": None if altman is None else round(altman, 2)},
        "da_verificare": ["rating investment grade con outlook non negativo",
                          "vista del credito: scadenze a 24 mesi coperte"],
    }
    if esito:
        out["prezzo_ideale_con_fortezza"] = prezzo_ideale_fortezza(c)
    return out


def prezzo_ideale_fortezza(c: dict) -> Optional[float]:
    """Prezzo ideale con MoS ridotto di 5 p.p. (floor 10%): INDICATIVO, vale
    solo se anche rating e vista del credito risultano a posto."""
    fv = _num(c.get("intrinsic_value"))
    mos = _num(c.get("margin_of_safety_pct"))
    if not fv or fv <= 0 or mos is None:
        return None
    if mos > 1:                 # difesa: MoS espresso in punti
        mos /= 100.0
    return round(fv * (1 - max(0.10, mos - 0.05)), 2)


# ---------------------------------------------------------------------------
# Semaforo (Sez. 11-bis) sui soli indicatori disponibili in regime S
# ---------------------------------------------------------------------------

def semaforo(c: dict) -> dict:
    det: dict = {}
    voto = _num(c.get("mvf_vote_1000"))
    if voto is not None and (c.get("instrument_class") or "common") == "common":
        # le bande del voto valgono per la base 290; per le altre classi il
        # voto (spesso parziale) non si confronta
        det["voto"] = "verde" if voto >= VOTO_VERDE else ("rosso" if voto < VOTO_ROSSO else "giallo")
    iqi = _iqi(c)
    if iqi is not None:
        det["iqi"] = "verde" if iqi >= IQI_VERDE else ("rosso" if iqi < IQI_ROSSO else "giallo")
    up = _upside_pct(c)
    if up is not None:
        det["fair_value_vs_prezzo"] = ("verde" if up >= FV_VERDE_PCT
                                       else "rosso" if up <= -FV_VERDE_PCT else "giallo")
    px, ideale = _num(c.get("price")), _num(c.get("ideal_purchase_price_mos"))
    if px and ideale:
        det["prezzo_vs_ideale"] = ("verde" if px <= ideale
                                   else "giallo" if up is not None and up >= 0 else "rosso")
    disp = {"robusta": "verde", "dispersione_media": "giallo",
            "dispersione_alta": "rosso"}.get(
        (c.get("mvf_valuation") or {}).get("dispersion_flag") or "")
    if disp:
        det["dispersione_modelli"] = disp
    infl = inflessione(c)
    if infl != "n/d":
        det["inflessione"] = {"in accelerazione": "verde", "stabile": "giallo",
                              "in decelerazione": "rosso"}[infl]
    rf = c.get("mvf_red_flags") or {}
    det["red_flag"] = ("rosso" if rf.get("critical") else
                       "giallo" if rf.get("warning") else "verde")
    conta = {k: sum(1 for v in det.values() if v == k) for k in ("verde", "giallo", "rosso")}
    return {"verdi": conta["verde"], "gialli": conta["giallo"],
            "rossi": conta["rosso"], "dettaglio": det}


def verdetto_preliminare(c: dict) -> str:
    """Vocabolario della Sez. 7 adattato al triage: mai ACQUISTA senza
    analisi completa (doppio controllo a tasso neutrale non eseguito)."""
    px, ideale = _num(c.get("price")), _num(c.get("ideal_purchase_price_mos"))
    up = _upside_pct(c)
    if px and ideale and px <= ideale:
        return "DA APPROFONDIRE — sotto il prezzo ideale (screening)"
    if up is not None and up >= 0:
        return "DA APPROFONDIRE — fra prezzo ideale e fair value (area WATCHLIST)"
    return "DA APPROFONDIRE — sopra il fair value di screening"


# ---------------------------------------------------------------------------
# Regime di mercato
# ---------------------------------------------------------------------------

def regime_mercato(market_context: Optional[dict], tier1: list[dict]) -> dict:
    ctx = market_context or {}
    vix = _num(ctx.get("vix"))
    # Su tutto l'universo se lo screener l'ha calcolato, altrimenti sul Tier 1
    famiglie = ctx.get("famiglie_sconto_mediano") or universo.sconto_mediano_famiglie(
        [c.get("tv") or {} for c in tier1])
    sconti = [s for s in (_sconto_massimi(c) for c in tier1) if s is not None]
    mediana = round(statistics.median(sconti), 1) if sconti else None
    if (vix is not None and vix >= VIX_STRESS) or (mediana is not None and mediana >= SCONTO_STRESS):
        stato = "stress"
    elif (vix is not None and vix >= VIX_CORREZIONE) or (mediana is not None and mediana >= SCONTO_CORREZIONE):
        stato = "correzione"
    elif vix is None and mediana is None:
        stato = "n/d"
    else:
        stato = "normale"
    in_contrazione = sorted(
        (f for f, d in famiglie.items()
         if (d.get("mediana_sconto_pct") or 0) >= SCONTO_FAMIGLIA_CONTRAZIONE),
        key=lambda f: -famiglie[f]["mediana_sconto_pct"])
    return {"stato": stato, "vix": vix, "mediana_sconto_massimi_pct": mediana,
            "famiglie_in_contrazione": in_contrazione,
            "sconto_per_famiglia": famiglie,
            "nota": ("euristica del briefing: VIX e sconto mediano dai massimi a "
                     "52 settimane, non un indicatore MVF")}


# ---------------------------------------------------------------------------
# Le cinque tesi. Ognuna ritorna la lista dei motivi (vuota = non soddisfa).
# ---------------------------------------------------------------------------

def _sotto_fv(c: dict, minimo: float = 0.0) -> bool:
    up = _upside_pct(c)
    return up is not None and up >= minimo


def _in_salute(c: dict) -> list[str]:
    """Salute minima per le tesi di filiera: cassa, ROIC, leva, Altman."""
    m = c.get("metrics") or {}
    motivi = []
    fcf = _num(m.get("fcf_margin"))
    if fcf is None or fcf <= 0:
        return []
    motivi.append(f"margine FCF {fcf * 100:.0f}%")
    if not ((_moat(c).get("test") or {}).get("roic_sopra_wacc_4_su_5")
            or moat_forte(c)):
        roic = _num(m.get("roic"))
        if roic is None or roic < 0.08:
            return []
        motivi.append(f"ROIC {roic * 100:.0f}%")
    else:
        motivi.append("ROIC sopra il costo del capitale")
    leva = _leva(c)
    if leva is not None and leva > 3.0:
        return []
    altman = _num(m.get("altman_z"))
    if altman is not None and altman < ALTMAN_PERICOLO:
        return []
    if leva is not None:
        motivi.append("cassa netta" if leva <= 0 else f"debito netto {leva:.1f}x EBITDA")
    return motivi


def tesi_moat_a_sconto(c: dict, regime: dict) -> list[str]:
    if not moat_forte(c) or not _sotto_fv(c, 0):
        return []
    m = _moat(c)
    motivi = ["moat Wide (Morningstar)" if (m.get("rating") or "").lower() == "wide"
              else "moat da test numerico MVF (da verificare su Morningstar)"]
    motivi.append(f"sotto il valore intrinseco del {_upside_pct(c):.0f}%")
    if multiplo_in_contrazione_con_utili_in_crescita(c):
        motivi.append("prezzo sceso con margini tenuti: possibile bargain (Sez. 7)")
    return motivi


def tesi_qualita_accessibile(c: dict, regime: dict) -> list[str]:
    voto, iqi = _num(c.get("mvf_vote_1000")), _iqi(c)
    alta = ((voto is not None and voto >= VOTO_VERDE
             and (c.get("instrument_class") or "common") == "common")
            or (iqi is not None and iqi >= IQI_VERDE) or moat_forte(c))
    sconto = _sconto_massimi(c)
    fam = _famiglia(c)
    settore_giu = fam in regime.get("famiglie_in_contrazione", [])
    mercato_giu = regime.get("stato") in ("correzione", "stress")
    if not alta or sconto is None or sconto < 15 or not _sotto_fv(c, -5):
        return []
    if not (settore_giu or mercato_giu or sconto >= 25):
        return []
    # Un ciclico sceso molto puo' essere a fine ciclo: senza un bilancio che
    # regga la contrazione non e' "qualita' scontata" (Sez. 9D + v5.1.5).
    if _ciclico(c) and bilancio_fortezza(c)["esito"] is False:
        return []
    motivi = []
    if voto is not None and voto >= VOTO_VERDE:
        motivi.append(f"voto {voto:.0f}/1000")
    if iqi is not None and iqi >= IQI_VERDE:
        motivi.append(f"IQI {iqi:.0f}")
    motivi.append(f"{sconto:.0f}% sotto i massimi a 52 settimane")
    if settore_giu:
        motivi.append("tutto il settore è in contrazione")
    elif mercato_giu:
        motivi.append(f"mercato in {regime['stato']}")
    if multiplo_in_contrazione_con_utili_in_crescita(c):
        motivi.append("margini tenuti mentre il prezzo scendeva")
    return motivi


def _ciclico(c: dict) -> bool:
    return (_famiglia(c) in FAMIGLIE_CICLICHE
            or c.get("filiera_tag") in FILIERE_CICLICHE | {"chip"})


def tesi_ciclico_in_contrazione(c: dict, regime: dict) -> list[str]:
    if not _ciclico(c):
        return []
    sconto = _sconto_massimi(c)
    fam = _famiglia(c)
    settore_giu = fam in regime.get("famiglie_in_contrazione", [])
    if sconto is None or (sconto < 25 and not (settore_giu and sconto >= 15)):
        return []
    bf = bilancio_fortezza(c)
    if bf["esito"] is not True or not _sotto_fv(c, -10):
        return []
    v = bf["valori"]
    motivi = [f"{sconto:.0f}% sotto i massimi a 52 settimane"]
    if settore_giu:
        motivi.append("settore in contrazione")
    motivi.append("bilancio fortezza: " + (
        "cassa netta" if (v["debito_netto_ebitda"] or 0) <= 0
        else f"debito netto {v['debito_netto_ebitda']}x EBITDA")
        + (f", interessi coperti {v['copertura_interessi']}x"
           if v["copertura_interessi"] is not None else ""))
    return motivi


def tesi_filiera_nuova(c: dict, regime: dict) -> list[str]:
    fil = c.get("filiera_tag")
    if fil not in FILIERE_NUOVE:
        return []
    salute = _in_salute(c)
    if not salute or not _sotto_fv(c, -10) or inflessione(c) == "in decelerazione":
        return []
    motivi = [f"filiera {ETICHETTE_FILIERA.get(fil, fil)}"] + salute
    if inflessione(c) == "in accelerazione":
        motivi.append("ricavi in accelerazione")
    return motivi


def tesi_anticrisi(c: dict, regime: dict) -> list[str]:
    fil, fam = c.get("filiera_tag"), _famiglia(c)
    if fil not in FILIERE_DUREVOLI and fam not in FAMIGLIE_DIFENSIVE:
        return []
    if not _sotto_fv(c, 10):
        return []
    m = c.get("metrics") or {}
    payout = _num(m.get("payout_ratio"))
    classe = (c.get("instrument_class") or "common").lower()
    if payout is not None and payout > (1.0 if classe in ("utility", "reit") else 0.8):
        return []
    if classe == "common":
        salute = _in_salute(c)
        if not salute:
            return []
    else:
        salute = []
    etichetta = (ETICHETTE_FILIERA.get(fil) if fil in FILIERE_DUREVOLI
                 else {"staples": "beni di prima necessità", "utility": "utility",
                       "sanita": "sanità", "telecom": "telecom"}.get(fam, fam))
    motivi = [f"settore difensivo: {etichetta}",
              f"sotto il valore intrinseco del {_upside_pct(c):.0f}%"] + salute
    if payout is not None:
        motivi.append(f"payout {payout * 100:.0f}%")
    return motivi


TESI: dict[str, Callable[[dict, dict], list[str]]] = {
    "moat_a_sconto": tesi_moat_a_sconto,
    "qualita_accessibile": tesi_qualita_accessibile,
    "ciclico_in_contrazione": tesi_ciclico_in_contrazione,
    "filiera_nuova": tesi_filiera_nuova,
    "anticrisi": tesi_anticrisi,
}


# ---------------------------------------------------------------------------
# Assemblaggio
# ---------------------------------------------------------------------------

def priorita(c: dict, sem: dict) -> float:
    """Ordine dentro una tesi: semaforo, poi sconto sul valore intrinseco,
    poi IQI. Non e' un voto: decide solo chi si legge per primo."""
    up = max(-10.0, min(60.0, _upside_pct(c) or 0.0))
    iqi = _iqi(c) or 40.0
    return 3.0 * (sem["verdi"] - sem["rossi"]) + 0.5 * up + 0.2 * iqi


def riga(c: dict, tesi: str, motivi: list[str], altre: list[str],
         gia_visti: dict) -> dict:
    tkr = c.get("ticker", "")
    sem = semaforo(c)
    ny = c.get("net_yield") or {}
    m = _moat(c)
    bf = bilancio_fortezza(c)
    out = {
        "ticker": tkr,
        "nome": (c.get("name") or "")[:45],
        "classe": c.get("instrument_class"),
        "famiglia": _famiglia(c),
        "filiera": c.get("filiera_tag"),
        "prezzo": c.get("price"),
        "valuta": c.get("currency"),
        "voto_mvf_1000": c.get("mvf_vote_1000"),
        "voto_parziale": bool((c.get("mvf_scoring") or {}).get("voto_parziale")),
        "iqi_100": _iqi(c),
        "valore_intrinseco": c.get("intrinsic_value"),
        "upside_vs_valore_intrinseco_pct": None if _upside_pct(c) is None
        else round(_upside_pct(c), 1),
        "prezzo_ideale": c.get("ideal_purchase_price_mos"),
        "margine_sicurezza_pct": None if c.get("margin_of_safety_pct") is None
        else round(float(c["margin_of_safety_pct"]) * (100 if float(c["margin_of_safety_pct"]) <= 1 else 1), 1),
        "sconto_dai_massimi_52w_pct": _sconto_massimi(c),
        "moat": m.get("rating"),
        "moat_test_numerico": m.get("test_confermato"),
        "inflessione_ricavi": inflessione(c),
        "bilancio_fortezza": bf.get("esito"),
        "prezzo_ideale_con_fortezza": bf.get("prezzo_ideale_con_fortezza"),
        "rendimento_netto_italia_pct": None if ny.get("net_italy") is None
        else round(float(ny["net_italy"]) * 100, 2),
        "semaforo": f"{sem['verdi']} verdi · {sem['gialli']} gialli · {sem['rossi']} rossi",
        "semaforo_non_verdi": {k: v for k, v in sem["dettaglio"].items() if v != "verde"},
        "verdetto_preliminare": verdetto_preliminare(c),
        "perche": motivi,
        "soddisfa_anche": altre,
        "gia_proposto_giorni": gia_visti.get(tkr.split(".")[0], 0),
    }
    # campi vuoti fuori: il contesto del modello e' a caratteri contati
    return {k: v for k, v in out.items() if v not in (None, [], {}, "")}


def costruisci(tier1: list[dict], market_context: Optional[dict],
               gia_visti: dict, in_portafoglio: set, nordico_ammesso: set,
               per_tesi: int = 3,
               mercato_ammesso: Optional[Callable[[str], bool]] = None) -> dict:
    """Segnali d'occasione per il briefing, raggruppati per tesi."""
    regime = regime_mercato(market_context, tier1)
    gruppi: dict = {t: [] for t in ORDINE_TESI}
    esclusi: dict = {}
    for c in tier1:
        tkr = c.get("ticker", "")
        if not tkr or tkr.split(".")[0] in in_portafoglio:
            continue
        if mercato_ammesso and not mercato_ammesso(tkr):
            continue
        att = costi.attrito(tkr, paese=((c.get("net_yield") or {}).get("country") or ""),
                            valuta=c.get("currency") or "")
        if att["nordico"] and tkr not in nordico_ammesso:
            continue
        motivi_ex = motivi_esclusione(c)
        if motivi_ex:
            for mo in motivi_ex:
                esclusi[mo] = esclusi.get(mo, 0) + 1
            continue
        soddisfatte = [(t, TESI[t](c, regime)) for t in ORDINE_TESI]
        soddisfatte = [(t, mot) for t, mot in soddisfatte if mot]
        if not soddisfatte:
            continue
        prima, motivi = soddisfatte[0]
        altre = [ETICHETTE_TESI[t] for t, _ in soddisfatte[1:]]
        sem = semaforo(c)
        p = priorita(c, sem) - 4.0 * min(gia_visti.get(tkr.split(".")[0], 0), 5)
        gruppi[prima].append((p, tkr, c, motivi, altre))
    out = {}
    for t in ORDINE_TESI:
        ordinati = sorted(gruppi[t], key=lambda x: (-x[0], x[1]))
        out[t] = {
            "etichetta": ETICHETTE_TESI[t],
            "descrizione": DESCRIZIONI_TESI[t],
            "da_verificare": DA_VERIFICARE_TESI[t],
            "candidati_totali": len(ordinati),
            "titoli": [riga(c, t, mot, alt, gia_visti)
                       for _, _, c, mot, alt in ordinati[:per_tesi]],
        }
    return {"versione_mvf": VERSIONE_MVF, "regime_esecuzione": "S (screening)",
            "regime_mercato": regime, "tesi": out,
            "esclusi_dal_triage": dict(sorted(esclusi.items(), key=lambda kv: -kv[1]))}
