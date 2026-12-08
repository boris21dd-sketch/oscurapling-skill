#!/usr/bin/env python3
"""quorum_router.py — ARCHI quorum-4-LLM (consignes 2026-12-08, section ARCHI)

Câblage du routing v38 avec les recommandations du quorum (consensus 3/4 — glm54,
mistralL4, hy4 ; dissent inkling enregistré : jamais forcer un refus explicite 403/429
repete, backoff/abandon a la place) :

  1. METAFORT (hy4+chef, leurs VOTE #1/#2) — mémoire-domaine EN T0 :
     connu-anti-bot → départ direct au dernier tier gagnant (fait par
     route_for_domain d'antibot_tiers.py — ce module APPELLE, ne duplique pas).

  2. SIGNAUX DES PREMIERS Ko (mistralL4 VOTE #2 : "latence moyenne divisée par 3 ;
     chef : scan des 4 premiers Ko pour abort précoce") :
     - sniff_body_signal(text) → un indice de CHALLENGE dans les 4 premiers Ko du
       corps httpx/curl_cffi court-circuite le ladder et saute DIRECTEMENT au tier
       lourd adapté (DataDome-codes → t9, CF "just a moment" → t6 d'abord → t9).
     - fast_tier_status(ok, status, size) → verdict court-circuit SANS réessayage :
       403/429/503 ≠ ok (le tier lourd part immédiatement), 200-court-non-challenge
       = site léger ACCEPTÉ (pas d'escalade à 90 000 o pour un sitemap — c'est la
       vitesse httpx-first préservée, la mission).

  3. DÉSESCALADE (chef : "clearance/cookies redescendent T2→T1→T0") : un domaine
     résolu par t9/t6 SANS clearance-challenge (site juste JS-lourd, pas anti-bot)
     redescend au fast-tier au run suivant (promote/downgrade).

Env:
  OSCURAPLING_QR_STATS=1 (default 1) — stats de routing p50/p95 (hy4 PERF #3)

Usage :
    from quorum_router import sniff_body_signal, fast_tier_ok, record_outcome, order_v2
    order = order_v2("https://booking.com/x")     # ordre anti-bot d'AHEAD (mémoire incluse)
    sig = sniff_body_signal(text)                  # None, "datadome", "cf-challenge"...
    if sig: order = escalate_order(order, sig)     # saut direct au tier correct
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
QR_STATS_PATH = Path(os.environ.get(
    "OSCURAPLING_QR_STATS", str(Path.home() / ".obcuraplingall" / "qr_stats.json")))

# ------------------------------------------------------------------ signaux corps
# MistralL4 : "challenge-platform ou 403 dans les 2 premiers Ko → T3 direct" ; chef :
# "marqueurs corps (challenge-platform, __jsl, datadome, px-captcha, Just a moment)".
# On scanne les 4 premiers Ko (le chiffre du chef).
BODY_SIGNALS = (
    (re.compile(r"challenge-platform\s*/", re.I), "cf-challenge", 9),
    (re.compile(r"px-captcha|perimeterx", re.I), "perimeterx", 9),
    (re.compile(r"datadome|captcha-delivery", re.I), "datadome", 9),
    (re.compile(r"__jsl|jsluid", re.I), "jsl", 9),
    (re.compile(r"just\s+a\s+moment", re.I), "cf-challenge", 6),
    (re.compile(r"cf-chl-widget|cf-mitigated|attention required", re.I), "cf-challenge", 6),
    (re.compile(r"kasada|x-kasada", re.I), "kasada", 9),
    (re.compile(r"incapsula|x-incap", re.I), "incapsula", 9),
    (re.compile(r"checking your browser", re.I), "generic-challenge", 6),
)

# Le signal HTTP (le mistralL4 : "403/429 dans les 2 premiers → direct t3")
HEAVY_STATUS = {403: 9, 429: 9, 503: 9, 401: 9}

# Seuils d'un SUCCESS fast-tier — calibrés sur les MESURES du repo, pas au jugement :
# les pièges T37 mesurés = 26-58 o ("Powered and protected by Privacy", NowSecure),
# example.com (page complète légitime) = 577 o. 300 o = 5x au-dessus du plus gros
# piège mesuré, 2x sous la plus petite page réelle du banc.
FAST_TIER_MIN_BYTES = 300
FAST_TIER_MAX_CHALLENGE_HEAD = 4096

# ------------------------------------------------------------------- états mémoire
_DOWN = {9: 6, 6: 2}          # t9 ok sans clearance → essayer 6 ; t6 sans → 2 (fast)
_UP = {2: 6, 6: 9}            # ré-escalade si le downgrade meurt (hy4 ARCHI)


def sniff_body_signal(text: str) -> Optional[str]:
    """Nom du signal challenge détecté dans les 4 premiers Ko (ou None)."""
    if not text:
        return None
    head = text[:FAST_TIER_MAX_CHALLENGE_HEAD]
    for rx, name, _tier in BODY_SIGNALS:
        if rx.search(head):
            return name
    return None


def sniff_heavy_tier(text: str) -> Optional[int]:
    """Le tier lourd auquel SAUTER pour le signal détecté (ou None)."""
    if not text:
        return None
    head = text[:FAST_TIER_MAX_CHALLENGE_HEAD]
    for rx, _name, tier in BODY_SIGNALS:
        if rx.search(head):
            return tier
    return None


def fast_tier_verdict(status: int, size: int, body: str = "") -> tuple:
    """Le tri du quorum sur un résultat de tier RAPIDE (httpx/curl_cffi) — juge les
    DONNÉES BRUTES (status/size/corps), jamais le seuil 90 000 o de v38 (qui a
    produit les faux-échecs sur les sites légitimes légers, ex example.com 577 o) :

      ("accept", None)  → publiable tel quel — la vitesse httpx-first est préservée
      ("escalate", tier) → court-circuit immédiat vers le tier lourd adapté :
        - 403/429/503 (mistralL4 : "pas de réessayage") → t9 (ou datadome-détecté)
        - signal challenge dans les 4 premiers Ko → le tier du BODY_SIGNALS (t6 CF,
          t9 DataDome-class)
        - < 800 o sans signal connu (page trap inconnue, leçon T37) → t6 tranche

    (chef : "scan des 4 premiers Ko pour abort précoce" + mistralL4 VOTE-2 :
     "router T3 direct sans passer par T1/T2 — latence moyenne divisée par 3".)
    """
    if status and status >= 400:
        return ("escalate", heavy_tier_from_status(status) or 9)
    sig = sniff_body_signal(body or "")
    if sig:
        return ("escalate", sniff_heavy_tier(body) or 6)
    if size < FAST_TIER_MIN_BYTES:
        return ("escalate", 6)  # page trap inconnue (T37 : les 200-OK-vides ne passent pas)
    return ("accept", None)


def heavy_tier_from_status(status: int) -> Optional[int]:
    return HEAVY_STATUS.get(status)


def record_fast_outcome(url: str, ok: bool, size: int = 0) -> None:
    """Mémoire fast-tier (le fast-path du répertoire) : les domaines SANS challenge
    sont marqués 'fast' pour jamais re-monter le ladder inutilement."""
    try:
        from antibot_tiers import load_memory, save_memory
        from antibot_tiers import _domain_key as dk
        mem = load_memory()
        k = dk(url)
        raw = mem.get(k)
        e: Dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
        if ok and size >= FAST_TIER_MIN_BYTES and not e.get("heavy"):
            e.setdefault("wins", 0)
            e["fast_ok"] = int(e.get("fast_ok", 0)) + 1
            e["tier"] = min(int(e.get("tier", 1)) or 1, 2)
            e["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            mem[k] = e
            save_memory(mem, force=True)
        elif not ok:
            e["tries"] = int(e.get("tries", 0)) + 1
            e["misses"] = int(e.get("misses", 0)) + 1
            mem[k] = e
            save_memory(mem)
    except Exception:
        pass


def record_heavy_outcome(url: str, tier: int, ok: bool, had_clearance_challenge: bool,
                         size: int = 0) -> None:
    """Enregistrement d'un tier lourd : le champion du domaine OU UN downgrade
    (chef : 'les cookies redescendent t9→t6→fast' ; hy4 : le T0-memoire fait
    gagner en ne re-remontant jamais lourd quand ce n'est plus nécessaire)."""
    try:
        from antibot_tiers import load_memory, save_memory
        from antibot_tiers import _domain_key as dk
        mem = load_memory()
        k = dk(url)
        raw = mem.get(k)
        e: Dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
        e["tries"] = int(e.get("tries", 0)) + 1
        if ok:
            e["tier"] = int(tier)
            e["wins"] = int(e.get("wins", 0)) + 1
            e["last_size"] = int(size)
            if had_clearance_challenge:
                e["heavy"] = True          # les challenges restent lourds
            elif int(tier) in _DOWN and int(e.get("wins", 0)) >= 2:
                # pas de challenge = un site JS-lourd : DÉSESCALADE (chef)
                e["tier"] = _DOWN[int(tier)]
            e["fast_ok"] = 0
        else:
            e["misses"] = int(e.get("misses", 0)) + 1
        e["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        mem[k] = e
        save_memory(mem, force=True)
    except Exception:
        pass


def order_v2(url: str, headers: Optional[Dict[str, str]] = None) -> List[int]:
    """L'ordre du routing v2 : mémoire-domaine (metagfort) + sniff header runtime,
    exécution à la route_for_domain d'antibot_tiers (source unique de vérité)."""
    from antibot_tiers import route_for_domain, sniff_headers_antibot
    order = list(route_for_domain(url))
    t = sniff_headers_antibot(headers) if headers else None
    if t is not None and t not in order:
        order = [t] + [x for x in order if x != t]
    return order


def escalate_order(order: List[int], signal: Optional[str]) -> List[int]:
    """Un signal de challenge dans les 1ers Ko fait SAUTER au tier adapté —
    (mistralL4 : 'router T3 direct sans passer par T1/T2')."""
    if not signal:
        return list(order)
    for rx, name, tier in BODY_SIGNALS:
        if name == signal:
            return [tier] + [x for x in order if x != tier]
    return list(order)


def downgrade_order(order: List[int], cleared_tier: int) -> List[int]:
    """Après une sortie SANS challenge sur un tier lourd → le run suivant
    redescend (le désescalade de chef : T2→T1→T0)."""
    d = _DOWN.get(cleared_tier)
    if d is None:
        return list(order)
    return [d] + [x for x in order if x != d]


# ----------------------------------------------------------------------- stats p50
def record_stat(kind: str, url: str, dt: float, ok: bool) -> None:
    """Métriques p50/p95 de routing (hy4 PERF #3) — fichier JSON-L home, 500 lignes max.
    OSCURAPLING_QR_STATS=0 pour couper (bancs intensifs)."""
    try:
        if os.environ.get("OSCURAPLING_QR_STATS", "1") != "1":
            return
        QR_STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            rows = json.loads(QR_STATS_PATH.read_text())
        except Exception:
            rows = []
        rows.append({"t": time.time(), "k": kind, "ok": bool(ok), "dt": round(dt, 3),
                     "u": re.sub(r"https?://([^/]+).*", r"\1", url)[:40]})
        json.dump(rows[-500:], open(QR_STATS_PATH, "w"))
    except Exception:
        pass


def stats_summary() -> Dict[str, Any]:
    """p50/p95 des timings de routing (la métrique hy4 pour vérifier < 1,5 s/site)."""
    try:
        rows = json.loads(QR_STATS_PATH.read_text())
    except Exception:
        return {"n": 0}
    by = {}
    for r in rows:
        by.setdefault(r["k"], []).append(r["dt"])
    out = {"n": len(rows)}
    for k, v in by.items():
        s = sorted(v)
        out[k] = {"n": len(s), "p50": round(s[len(s) // 2], 3),
                  "p95": round(s[min(len(s) - 1, int(len(s) * 0.95))], 3)}
    return out


if __name__ == "__main__":
    # self-test sans réseau
    s1 = sniff_body_signal("<html><body>Just a moment...</body></html>")
    s2 = sniff_body_signal('<script src="/_Incapsula_Resource?x"></script>'[:100])
    s3 = sniff_body_signal("<html><body>Real content " + "x" * 5000)
    assert s1 == "cf-challenge" and s2 == "incapsula" and s3 is None, (s1, s2, s3)
    v_ok = fast_tier_verdict(200, 577, "<html>example.com real page</html>")
    assert v_ok == ("accept", None), v_ok      # page légitime légère ACCEPTÉE (fix faux-échec v38)
    v_403 = fast_tier_verdict(403, 1200)
    assert v_403 == ("escalate", 9), v_403     # 403 → le lourd SAUTE sans réessayage
    v_cf = fast_tier_verdict(200, 300, "<html>Just a moment...</html>")
    assert v_cf[0] == "escalate" and v_cf[1] in (6, 9), v_cf
    v_short = fast_tier_verdict(200, 120, "<html>ok</html>")
    assert v_short == ("escalate", 6), v_short  # trop court → trap inconnue → t6
    assert heavy_tier_from_status(429) == 9
    o = escalate_order([1, 2, 6, 9], "cf-challenge")
    assert o[0] in (6, 9), o
    d = downgrade_order([6, 9, 2, 1], 6)
    assert d[0] == 2, d  # désescalade → le tier cible d'abord, le reste conservé
    assert escalate_order([1, 2, 6, 9], "datadome")[0] == 9
    print(json.dumps({"selftest": "ok", "s1": s1, "s2": s2, "esc": o, "desc": d,
                      "stats": stats_summary()}, ensure_ascii=False))
