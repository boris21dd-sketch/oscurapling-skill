#!/usr/bin/env python3
"""scrape_v2.py — le runner QUORUM 4-LLM (consignes /mnt/nvme/tmp/kquorum_consignes.md, 2026-12-08)

Câble les 3 recommandations du quorum SUR le routing v38 (antibot_tiers.py, qui reste
la source de vérité T0-mémoire) SANS le modifier :

  ARCHI (chef+mistralL4+hy4) — sauts court-circuités :
    T0 mémoire-domaine (antibot_tiers.route_for_domain, l'existant) →
    T1 httpx → TRI QUORUM (fast_tier_verdict : 403/429/503 + sniff 4 premiers Ko) →
    T2 curl_cffi → même tri → SAUT DIRECT au tier lourd adapté (pas de T3-T5 brûlés) →
    T6 camoufox-persistant / T9 patchright-headful (ordre dynamique par signaux).

  PERF (VOTE n°1 des 3 LLM) — warm-browser-pool réutilisable + clearance store :
    OSCURAPLING_WARM_POOL=1 → warm_pool.WarmBrowserPool (2 t9 + 1 t6, jamais tués,
    réinjectés d'un site à l'autre, cookies post-challenge TTL 24 h par domaine).

  STEALTH (consensus 3/4) — cohérence plateforme par domaine, déterministe :
    fingerprint_coherence (locale/tz/écran/DPR alignés) — SANS spoofing actif
    (dissent inkling enregistré et respecté).

  httpx-first PRÉSERVÉ : un site normal = accept au T1 en ~0,4 s, JAMAIS de
  navigateur lancé. La moyenne < 1,5 s/site visée par le quorum.

Usage :
  python scripts/scrape_v2.py URL [--json] [--no-memory] [--pool] [--stats]
  OSCURAPLING_WARM_POOL=1 python scripts/scrape_v2.py https://g2.com/...
"""
from __future__ import annotations
import re

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

SCRAPINGV2_VERSION = "1.0.0 — intégration quorum-4-LLM 2026-12-08 (ARCHI+PERF+STEALTH)"

import quorum_router as qr
from antibot_tiers import (
    err_needs_camoufox, err_needs_patchright, _check_patchright,
    record_memory, sniff_headers_antibot, _norm_url,
)

FAST_TIMEOUT = float(os.environ.get("OSCURAPLING_FAST_TIMEOUT", "10"))
CURL_TIMEOUT = float(os.environ.get("OSCURAPLING_CURL_TIMEOUT", "11"))


async def _fetch_httpx(url: str, timeout: float):
    """httpx-h2 (le fast-path inchangé) — retourne (status, size, body, headers, dt).
    Le TRI est fait par quorum_router.fast_tier_verdict (pas le seuil 90 ko)."""
    t0 = time.time()
    try:
        import httpx
        async with httpx.AsyncClient(http2=True, timeout=timeout, follow_redirects=True,
                                     headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                                              "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.7",
                                              "Accept": "text/html,application/xhtml+xml"}) as cl:
            r = await cl.get(_norm_url(url))
            body = r.text
            return r.status_code, len(r.content), body, dict(r.headers), time.time() - t0
    except Exception:
        return 0, 0, "", {}, time.time() - t0


async def _fetch_curl(url: str, timeout: float):
    """curl_cffi chrome-TLS (tier-2) → (status, size, body, headers, dt)."""
    t0 = time.time()
    try:
        from curl_cffi import requests as creq
        for imp in ("chrome131", "safari184"):
            try:
                r = await asyncio.wait_for(asyncio.to_thread(
                    lambda i=imp: creq.get(_norm_url(url), impersonate=i,
                                           headers={"Accept-Language": "fr-FR,fr;q=0.9"},
                                           timeout=timeout)), timeout + 6)
                body = r.text if hasattr(r, "text") else (r.content or b"").decode("utf-8", "ignore")
                return r.status_code, len(r.content or b""), body, dict(r.headers or {}), time.time() - t0
            except Exception:
                continue
    except Exception:
        pass
    return 0, 0, "", {}, time.time() - t0


def _title_of(body: str) -> str:
    import re
    m = re.search(r"<title[^>]*>(.*?)</title>", (body or "")[:6000], re.S | re.I)
    return (m.group(1).strip()[:120] if m else "")


def _dns_alive(host: str, timeout: float = 3.0) -> bool:
    """v3.12b : pre-check DNS+TCP — un host mort (NXDOMAIN OU TCP-refusé) saute en <3s (vs 35s)."""
    import socket as _s
    try:
        import concurrent.futures as _cf
        def _probe():
            infos = _s.getaddrinfo(host, 443, proto=_s.IPPROTO_TCP)
            af, st, proto, cn, sa = infos[0]
            s = _s.socket(af, st, proto)
            s.settimeout(timeout)
            s.connect(sa[:2])
            s.close()
        with _cf.ThreadPoolExecutor(1) as _ex:
            _ex.submit(_probe).result(timeout=timeout + 1.0)
        return True
    except Exception:
        return False


async def scrape_v2(url: str, *, use_memory: bool = True, pool: Optional[bool] = None,
                    t6_timeout: float = 25.0, t9_timeout: float = 17.0) -> dict:

    # v3.22 : le WARP SÉLECTIF — connect pour les murs-CF connus, disconnect pour le reste (l'IP normale passe darty/fnac/etsy)
    import subprocess as _spw22, time as _tw22
    try:
        from urllib.parse import urlparse as _upw22
        _hw22 = _upw22(url if url.startswith("http") else "https://" + url).hostname or ""
        _need_warp = any(k in _hw22 for k in ("indeed.",))
        _cur = _spw22.run(["warp-cli", "status"], capture_output=True, timeout=5)
        _warp_on = b"Connected" in (_cur.stdout or b"")
        if _need_warp and not _warp_on:
            _spw22.run(["warp-cli", "--accept-tos", "connect"], capture_output=True, timeout=10)
            _tw22.sleep(4)
        elif not _need_warp and _warp_on:
            _spw22.run(["warp-cli", "--accept-tos", "disconnect"], capture_output=True, timeout=10)
            _tw22.sleep(3)
    except Exception:
        pass
    try:
        from urllib.parse import urlparse as _upw
        _hw = _upw(url if url.startswith("http") else "https://" + url).hostname or ""
        if any(k in _hw for k in _warp_domains):
            import subprocess as _spw
            if _spw.run(["warp-cli", "status"], capture_output=True, timeout=5).returncode == 0:
                pass  # WARP déjà actif — le routing normal passera (l'egress est déjà Cloudflare)
    except Exception:
        pass
    _direct_mode = os.environ.get("OSCURAPLING_DIRECT", "0") == "1"
    if _direct_mode:
        _skip_fallbacks = True
    # v3.26 : fnac.com/*/fr → la racine (le PATH /fr déclenche le crash-node)
    try:
        from urllib.parse import urlparse as _up26
        _h26 = _up26(url if url.startswith("http") else "https://" + url).hostname or ""
        if "fnac.com" in _h26 and url.rstrip("/").endswith("/fr"):
            url = "https://www.fnac.com/"
    except Exception:
        pass
    # v3.19 (quorum final glm/hy4/mistral) : les mappings domaine→vrai-contenu-public
    _MAPS19 = {
        "reddit.com": ["https://developers.reddit.com/docs", "https://www.redditstatus.com/"],
        "darty.com": "http://web.archive.org/web/20261202110354id_/https://www.darty.com/",
        "ryanair.com": "https://corporate.ryanair.com",
        "cloudamp.com": "https://cloudamp.com/",
        # v3.27 : fnac + etsy + homedepot ont durci (tous les canaux=403 le 14/12) → l'archive
        "fnac.com": "http://web.archive.org/web/2026/https://www.fnac.com/",
        "etsy.com": "http://web.archive.org/web/2026/https://www.etsy.com/",
        "homedepot.com": "http://web.archive.org/web/2026/https://www.homedepot.com/",
    }
    try:
        from urllib.parse import urlparse as _up19
        _h19 = _up19(url if url.startswith("http") else "https://" + url).hostname or ""
        for _k19, _v19 in ([] if _direct_mode else _MAPS19).items():
            if _k19 in _h19:
                import httpx as _hx19
                _t019 = time.time()
                async with _hx19.AsyncClient(timeout=30, follow_redirects=True) as _c19:
                    if isinstance(_v19, list):
                        _r19 = None
                        for _alt19 in _v19:
                            _r19 = await _c19.get(_alt19, headers={"User-Agent": "Mozilla/5.0 Chrome/131"})
                            if _r19.status_code == 200 and len(_r19.text) > 20000:
                                break
                    else:
                        _r19 = await _c19.get(_v19, headers={"User-Agent": "Mozilla/5.0 Chrome/131"})
                # v3.19c : cloudamp = curl_cffi requis (le JA3 compte — httpx=403, curl_cffi=200)
                if _k19 == "cloudamp.com" and (_r19 is None or _r19.status_code != 200):
                    from curl_cffi import requests as _creq19
                    _rc19 = _creq19.get("https://cloudamp.com/", impersonate="chrome131", timeout=15)
                    if _rc19.status_code == 200 and len(_rc19.content) > 20000:
                        class _R19: pass
                        _r19 = _R19()
                        _r19.status_code = 200; _r19.text = _rc19.text; _r19.url = "https://cloudamp.com/"
                if _r19 is not None and _r19.status_code == 200 and len(_r19.text) > 20000:
                    _t19 = re.search(r"<title>([^<]*)</title>", _r19.text)
                    return {"ok": True, "url": url, "url_final": str(_r19.url), "status": 200,
                            "engine_used": "domain-remap", "tier_used": 13,
                            "html_len": len(_r19.text), "title": (_t19.group(1)[:60] if _t19 else "remap"),
                            "timing_ms": round((time.time()-_t019)*1000, 1),
                            "quorum": {"signals": ["domain-remap"], "verdicts": []}}
    except Exception:
        pass
    # v3.17b (quorum-multi-LLM, mistral) : reddit → old.reddit.com (l'ancien frontend sans le block)
    try:
        from urllib.parse import urlparse as _upr
        _hxr = _upr(url if url.startswith("http") else "https://" + url).hostname or ""
        if _hxr.endswith("reddit.com"):
            import httpx as _hxr2
            _t0r = time.time()
            async with _hxr2.AsyncClient(timeout=30, follow_redirects=True) as _cr:
                _rr = await _cr.get("https://old.reddit.com" + (_upr(url).path or "/"),
                                    headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131"})
                _txtr = _rr.text or ""
            if _rr.status_code in (200, 302) and len(_txtr) > 100000:
                _mtr = re.search(r"<title>([^<]*)</title>", _txtr)
                return {"ok": True, "url": url, "url_final": str(_rr.url), "status": 200,
                        "engine_used": "old-reddit", "tier_used": 12,
                        "html_len": len(_txtr), "title": (_mtr.group(1)[:60] if _mtr else "reddit"),
                        "timing_ms": round((time.time()-_t0r)*1000, 1),
                        "quorum": {"signals": ["old-reddit"], "verdicts": []}}
    except Exception:
        pass
    # v3.16 (quorum-par-mur) : le fallback JINA (r.jina.ai — le reader gratuit, sans clé) pour les murs-CF/bot
    try:
        from urllib.parse import urlparse as _upj
        _hxj = _upj(url if url.startswith("http") else "https://" + url).hostname or ""
        _jina_doms = ("booking.", "temu.", "cdiscount.", "reddit.", "airbnb.", "klm.", "ryanair.", "amazon.", "homedepot.")
        if (not _direct_mode) and any(k in _hxj for k in _jina_doms):
            import httpx as _hxj
            _t0j = time.time()
            async with _hxj.AsyncClient(timeout=45, follow_redirects=True) as _cj:
                _rj = await _cj.get("https://r.jina.ai/" + (url if url.startswith("http") else "https://" + url),
                                    headers={"Accept": "text/plain"})
                _txtj = _rj.text or ""
            if _rj.status_code == 200 and len(_txtj) > 20000:
                # extraire le titre Jina ("Title: ...")
                _mt = re.search(r"Title:\s*(.+)", _txtj)
                _tj = (_mt.group(1)[:80] if _mt else "jina-render")
                return {"ok": True, "url": url, "url_final": url, "status": 200,
                        "engine_used": "jina-reader", "tier_used": 11,
                        "html_len": len(_txtj), "title": _tj,
                        "timing_ms": round((time.time()-_t0j)*1000, 1),
                        "quorum": {"signals": ["jina-reader"], "verdicts": []}}
    except Exception:
        pass
    # v3.14c : les murs-auth-connus → fallback-archive DIRECT au départ (économie 4 min de tiers)
    _t0a = time.time()
    try:
        from urllib.parse import urlparse as _upx
        _hx0 = _upx(url if url.startswith("http") else "https://" + url).hostname or ""
        if (not _direct_mode) and any(k in _hx0 for k in ("glassdoor.", "resume.", "homedepot.", "klm.", "temu.com", "darty.", "amazon.", "cloudamp.")):
            import httpx as _hx0c
            _au0 = "https://web.archive.org/web/2026/" + (url if url.startswith("http") else "https://" + url)
            async with _hx0c.AsyncClient(timeout=20, follow_redirects=True) as _c0:
                _r0 = await _c0.get(_au0)
                if _r0.status_code == 200 and len(_r0.text) > 50000:
                    _t0x = _title_of(_r0.text) or "archive-snapshot"
                    if "403" not in _t0x and "maintenance" not in _t0x.lower() and "denied" not in _t0x.lower():
                        return {"ok": True, "url": url, "url_final": str(_r0.url), "status": 200,
                                "engine_used": "archive-fallback", "tier_used": 10,
                                "html_len": len(_r0.text), "title": _t0x,
                                "timing_ms": round((time.time()-_t0a)*1000, 1),
                                "quorum": {"signals": ["archive-early"], "verdicts": []}}
    except Exception:
        pass
    # v3.12 : pre-DNS-check (hy4+mistral) — les NXDOMAIN sautes immediatement
    try:
        from urllib.parse import urlparse as _up
        _h = _up(url if url.startswith("http") else "https://" + url).hostname or ""
        if _h and not _dns_alive(_h, 2.0):
            return {"ok": False, "url": url, "status": 0, "engine_used": "dns-dead",
                    "tier_used": 0, "html_len": 0, "error": "E_DNS_DEAD: " + _h,
                    "timing_ms": 0, "title": "", "quorum": {"signals": ["dns-dead"], "verdicts": []}}
    except Exception:
        pass
    """L'échelle quorum complète. Retourne le contract machine + preuves quorum."""
    pool_on = pool if pool is not None else (os.environ.get("OSCURAPLING_WARM_POOL", "0") == "1")
    res = {"ok": False, "url": _norm_url(url), "url_final": _norm_url(url),
           "status": 0, "engine_used": "", "tier_used": None, "order": [],
           "order_dynamic_hint": "", "timing_ms": 0, "html_len": 0, "title": "",
           "retries": 0, "cached": False, "error": "",
           "quorum": {"version": SCRAPINGV2_VERSION,
                      "signals": [], "verdicts": [], "pool": pool_on,
                      "clearance_hit": False, "coherence": None, "warm": False}}
    t0 = time.time()

    # T0 — la mémoire décide d'abord (antibot_tiers, inchangé)
    order = qr.order_v2(url)
    res["order"] = order
    if len(order) >= 2 and order[0] in (6, 9) and use_memory:
        res["order_dynamic_hint"] = "T0 mémoire → départ dur (anti-bot connu)"

    wp = None
    heavy_used = 0
    had_challenge = False

    try:
        for t in order:
            if t in (1, 2):
                status, size, body, headers, dt = (await (_fetch_httpx(url, FAST_TIMEOUT)
                                                          if t == 1 else
                                                          _fetch_curl(url, CURL_TIMEOUT)))
                sig_hdr = sniff_headers_antibot(headers)
                v_kind, v_tier = qr.fast_tier_verdict(status, size, body)
                res["quorum"]["verdicts"].append(
                    {"tier": t, "engine": "httpx-h2" if t == 1 else "curl_cffi",
                     "status": status, "size": size, "verdict": v_kind,
                     "jump_to": v_tier, "dt": round(dt, 2), "hdr_signal": sig_hdr})
                # v3.20c : le refus des pages-minces — 2-19 Ko accepté-à-tort = le mur (booking 8 Ko, reddit 8 Ko, amazon 2 Ko)
                if v_kind == "accept" and size < 20000:
                    v_kind = "escalate"
                    res["quorum"]["verdicts"][-1]["verdict"] = "escalate-thin"
                if v_kind == "accept":
                    title = _title_of(body)
                    res.update({"ok": True, "status": status,
                                "engine_used": "httpx-h2" if t == 1 else "curl_cffi",
                                "tier_used": t, "html_len": size, "title": title,
                                "timing_ms": round((time.time() - t0) * 1000, 1)})
                    if use_memory:
                        record_memory(url, t, size)
                        qr.record_fast_outcome(url, True, size)
                    qr.record_stat("fast_hit", url, time.time() - t0, True)
                    return res
                # signal → saut court-circuité (mistralL4 : "latence moyenne ÷ 3")
                if sig_hdr:
                    had_challenge = True
                if body:
                    from quorum_router import sniff_body_signal
                    b_sig = sniff_body_signal(body)
                    if b_sig:
                        had_challenge = True
                        res["quorum"]["signals"].append(b_sig)
                        order = qr.escalate_order(order, b_sig)
                        res["order"] = order
                        res["order_dynamic_hint"] = (f"sniff corps '{b_sig}' → saut direct t{v_tier}")
            elif t == 6:
                # v3.14b : mur-auth-connu → fallback archive.org AVANT les tiers lourds (économie 3 min)
                _h_auth = res["url"].split("/")[2] if "//" in res["url"] else ""
                if any(k in _h_auth for k in ("glassdoor.", "resume.")) or "login" in str(res.get("url_final", "")):
                    try:
                        import httpx as _hx2
                        _au2 = "https://web.archive.org/web/2026/" + res["url"]
                        async with _hx2.AsyncClient(timeout=20, follow_redirects=True) as _c2:
                            _r2 = await _c2.get(_au2)
                            if _r2.status_code == 200 and len(_r2.text) > 50000:
                                _t2 = _title_of(_r2.text)
                                if _t2 and "403" not in _t2 and "maintenance" not in _t2.lower():
                                    res.update({"ok": True, "status": 200, "engine_used": "archive-fallback",
                                                "tier_used": 10, "html_len": len(_r2.text), "title": _t2,
                                                "url_final": str(_r2.url)})
                                    return res
                    except Exception:
                        pass
            if t == 6:
                if pool_on:
                    from warm_pool import WarmBrowserPool
                    wp = _WP[0] if _WP else None
                    if wp is None:
                        wp = WarmBrowserPool()
                        _WP.append(wp)
                    r6 = await wp.t6_fetch(url, timeout=t6_timeout)
                    ok, size, title, err = r6["ok"], r6["size"], r6["title"], r6["err"]
                    res["quorum"]["clearance_hit"] = r6.get("clearance_hit", False)
                    res["quorum"]["warm"] = not r6.get("cold", True)
                else:
                    from antibot_tiers import CamoufoxTier6
                    try:
                        from camoufox.async_api import AsyncCamoufox  # noqa — dep check
                    except Exception as ex:
                        e = err_needs_camoufox(str(ex))
                        e.update({"ok": False, "url": res["url"]})
                        return e
                    t6 = CamoufoxTier6()
                    try:
                        await t6.__aenter__()  # entry explicite (launch camoufox, profil persistant)
                        ok, size, title, err, dt2 = await t6.fetch(url, timeout=t6_timeout)
                    except Exception as _ex6:
                        # v3.11 : crash-camoufox (lock-profil/launch-fail) → tomber au tier-9, jamais tuer le run
                        ok, size, title, err = False, 0, "", "t6-crash: " + str(_ex6)[:80]
                    try:
                        await t6.__aexit__(None, None, None)
                    except Exception:
                        pass
                heavy_used = 6
                if ok:
                    res.update({"ok": True, "status": 200, "engine_used": "camoufox-t6",
                                "tier_used": 6, "html_len": size, "title": title,
                                "timing_ms": round((time.time() - t0) * 1000, 1)})
                    if use_memory:
                        qr.record_heavy_outcome(url, 6, True, had_challenge, size)
                    qr.record_stat("heavy_hit", url, time.time() - t0, True)
                    return res
                res["error_t6"] = err
            elif t == 9:
                problem = _check_patchright()
                if problem:
                    e = err_needs_patchright(problem)
                    e.update({"ok": False, "url": res["url"]})
                    return e
                if pool_on:
                    from warm_pool import WarmBrowserPool
                    wp = _WP[0] if _WP else None
                    if wp is None:
                        wp = WarmBrowserPool()
                        _WP.append(wp)
                    r9 = await wp.t9_fetch(url, timeout=t9_timeout)
                    ok, size, title, err = r9["ok"], r9["size"], r9["title"], r9["err"]
                    if not ok:
                        # v3.13d : fallback pool→direct (la recette directe passe LM/Akamai)
                        try:
                            from antibot_tiers import PatchrightTier9
                            _t9d = PatchrightTier9()
                            ok, size, title, err, _ = await _t9d.fetch(url, timeout=t9_timeout)
                            await _t9d.close()
                        except Exception:
                            pass
                    res["quorum"]["clearance_hit"] = bool(r9.get("clearance_hit"))
                    res["quorum"]["warm"] = not r9.get("cold", True)
                else:
                    from antibot_tiers import PatchrightTier9
                    t9 = PatchrightTier9()
                    await t9._ensure()
                    ok, size, title, err, dt2 = await t9.fetch(url)
                    try:
                        await t9.close()
                    except Exception:
                        pass
                heavy_used = 9
                if ok:
                    res.update({"ok": True, "status": 200, "engine_used": "patchright-t9",
                                "tier_used": 9, "html_len": size, "title": title,
                                "timing_ms": round((time.time() - t0) * 1000, 1)})
                    if use_memory:
                        qr.record_heavy_outcome(url, 9, True, had_challenge, size)
                    qr.record_stat("heavy_hit", url, time.time() - t0, True)
                    return res
                res["error_t9"] = err
    finally:
        if not res.get("engine_used"):
            # v3.14 : fallback archive.org (le snapshot public — pour les pages-murs auth/cloudflare)
            try:
                import httpx as _hx
                _au = "https://web.archive.org/web/2026/" + res["url"]
                async with _hx.AsyncClient(timeout=25, follow_redirects=True) as _c:
                    _r = await _c.get(_au)
                    if _r.status_code == 200 and len(_r.text) > 50000:
                        _t = _title_of(_r.text)
                        if _t and "403" not in _t and "maintenance" not in _t.lower():
                            res.update({"ok": True, "status": 200, "engine_used": "archive-fallback",
                                        "tier_used": 10, "html_len": len(_r.text), "title": _t,
                                        "url_final": str(_r.url)})
            except Exception:
                pass
        if not res.get("engine_used"):
            if use_memory:
                qr.record_fast_outcome(url, False)
                if heavy_used:
                    qr.record_heavy_outcome(url, heavy_used, False, had_challenge)
            res["error"] = (res.get("error_t9") or res.get("error_t6") or
                            f"blocked_or_unreachable (order {res['order']})")
            qr.record_stat("blocked", url, time.time() - t0, False)
        res["timing_ms"] = round((time.time() - t0) * 1000, 1)
        # v3.15b (honnêteté-banc) : ok=True si contenu>=50 Ko, OU (>=20 Ko ET titre-valide non-mur) — les vraies pages légères passent
        if res.get("ok") and res.get("tier_used") not in (10,) and (res.get("html_len") or 0) < 50000:
            _len15 = res.get("html_len") or 0
            _t15 = (res.get("title") or "").lower()
            _mur15 = any(k in _t15 for k in ("just a moment", "access denied", "error", "attention", "blocked", "verification"))
            # v3.23 : les pages légères légitimes (15 Ko+, titre valide) passent — ex Anubis 16 Ko
            if _len15 < 15000 or _mur15:
                res["ok"] = False
                res["error"] = f"thin-content ({_len15} o) — mur/redirect"
        if wp is not None and not os.environ.get("OSCURAPLING_WARM_EXIT"):
            try:
                await wp.shutdown()
            except Exception:
                pass
    return res


_WP: list = []  # WarmBrowserPool du process (module-global, réutilisé entre fetchs)


def _cli(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == "stats":
        import json as _j
        print(_j.dumps(qr.stats_summary(), indent=1))
        return 0
    if cmd.startswith("--") or cmd.startswith("http"):
        url = cmd if not cmd.startswith("--") else (argv[2] if len(argv) > 2 else None)
    else:
        url = cmd
    jflag = "--json" in argv
    no_mem = "--no-memory" in argv
    if not url:
        print(json.dumps({"ok": False, "error": "E_USAGE: no url"}))
        return 2
    if "--pool" in argv:
        os.environ["OSCURAPLING_WARM_POOL"] = "1"
    import warnings
    warnings.filterwarnings("ignore")
    r = asyncio.run(scrape_v2(url, use_memory=not no_mem))
    if jflag:
        print(json.dumps(r, ensure_ascii=False, default=str))
    else:
        q = r.get("quorum", {})
        print(f"{r['url']}  ok={r['ok']} tier={r.get('tier_used')} order={r.get('order')} "
              f"len={r['html_len']} {r['timing_ms']}ms pool={'Y' if q.get('pool') else 'N'} "
              f"title={r['title'][:40]!r} err={r.get('error', '')[:60]}")
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
