#!/usr/bin/env python3
"""warm_pool.py — PERF quorum-4-LLM (consignes 2026-12-08, section PERF)

Le consensus des 3 LLM (chef-glm54, critique-mistralL4, neutre-hy4) :
  - VOTE #1 du chef : "pool pré-chauffé : 4-5 patchright + 2 camoufox persistants,
    JAMAIS tués, réutilisés inter-sites" (amortit le cold-start 2-4 s).
  - mistralL4 : "pool pré-warmé de 8-12 patchright avec contextes persistants et
    storageState (cf_clearance) réutilisables par domaine".
  - hy4 : "pool T3 Xvfb pré-chauffé (contextes vivants, 0 cold-start)".
  - Les 3 : persistance des cookies post-challenge (cf_clearance) PAR DOMAINE,
    réinjectée dans les runs suivants ⇒ les sites qui ont cédé ne re-challenge
    plus (sticky, TTL 24 h).

Implémentation (budget ARM64 CM3588 — PAS les 8-12 de mistralL4, la 68 %-machine
avait 2 patchright + 1 camoufox; le pool par défaut = 2 patchright + 1 camoufox,
règlable par env) :
  - WarmBrowserPool : navigateurs LANCÉS UNE FOIS, réutilisés sur des pages.
    Jamais fermé entre deux sites ; shutdown() explicite (ou atexit).
  - clearance_store : cf_clearance + cookies de sortie de challenge par domaine
    (TTL 24 h, écriture atomique), réinjectés en storage_state au new_context.
  - Cohérence fingerprint : chaque slot patchright est créé avec les kwargs de
    fingerprint_coherence (locale/tz/écran alignés, déterministe par domaine).

Env:
  OSCURAPLING_WARM_POOL=1          (default 0 — les sites normaux ne paient JAMAIS)
  OSCURAPLING_WARM_POOL_T9=2       slots patchright headful
  OSCURAPLING_WARM_POOL_T6=1       slot camoufox persistent
  OSCURAPLING_WARM_EXIT=1          shutdown atexit (default 1)

Bench long-lived : appeler await pool.shutdown() entre les phases OU laisser
l'atexit faire (OSCURAPLING_WARM_EXIT=1).

Usage :
    from warm_pool import WarmBrowserPool, ClearanceStore
    cs = ClearanceStore()
    pool = WarmBrowserPool(clearance_store=cs)
    ok, size, title, err, dt = await pool.t9_fetch("https://g2.com/x", timeout=17)
    ok, size, title, err, dt = await pool.t6_fetch("https://booking.com/y")
    # ... réutiliser le même pool sur des centaines d'URLs ...
    await pool.shutdown()
"""
from __future__ import annotations

import asyncio
import atexit
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fingerprint_coherence import (
    coherence_for_domain,
    init_script as _fp_init_script,
    patchright_args as _fp_args,
    patchright_kwargs as _fp_kwargs,
)

WARM_POOL_VERSION = "1.0.0 — quorum-4-LLM 2026-12-08 (PERF: pré-chauffé + clearance store)"

ROOT = Path(__file__).resolve().parent.parent
CLEARANCES_PATH = Path(os.environ.get(
    "OSCURAPLING_CLEARANCES", str(Path.home() / ".obcuraplingfull" / "clearances.json")))
CLEARANCE_TTL_H = float(os.environ.get("OSCURAPLING_CLEARANCE_TTL_H", "24"))

SESSIONS_DIR = Path(os.environ.get(
    "OSCURAPLING_SESSIONS", str(Path.home() / ".obcuraplingfull" / "sessions")))

# Pitfall-doc du repo (references/pitfalls.md) : les tiers headful exigent un display.
# Xvfb :99 est le serveur standard du NAS — setdefault AVANT tout launch patchright.
os.environ.setdefault("DISPLAY", ":99")

_POOLEN = lambda name, dflt, _c=int: _c(os.environ.get(name, str(dflt)))  # noqa: E731


def _domain_key(url: str) -> str:
    m = re.match(r"https?://([^/?#]+)", url if "://" in url else "https://" + url, re.I)
    d = (m.group(1) if m else url).lower()
    return (d[3:] if d.startswith("ww2.") and len(d) > 8 else d[4:] if d.startswith("www.")
            and len(d) > 8 else d).rstrip(":")


def verdict_content(content: str, title: str = "", status: int = 0) -> bool:
    """Vérification contenu (leçon tier-8) : longueur + pièges courts + titre.
    JAMAIS le mot 'robot/verify' dans le body (les footers des vraies pages)."""
    if status and status >= 400:
        return False
    _len = len(content or "")
    if _len < 15000:
        return False
    if _len < 50000:
        # v3.21 : les vraies pages 20-50 Ko passent si le titre est valide (pas de mur)
        tt0 = (title or "").lower()
        if not tt0 or any(k in tt0[:30] for k in ("just a moment", "access denied", "error", "attention", "blocked", "verification", "oops")):
            return False
    head = (content[:20000]).lower()
    for t in ("just a moment", "attention required", "cf-chl-widget",
              "enable javascript and cookies", "px-captcha"):
        if t in head:
            return False
    tt = (title or "").lower()
    if tt and any(tok in tt[:24] for tok in ("error", "404", "403", "not found", "denied")):
        return False
    return True


# ================================================================ clearance store
class ClearanceStore:
    """Cookies post-challenge par domaine (le sticky-memory des 3 LLM).
    Réinjection storage_state : un domaine qui a cédé une fois ne re-challenge plus.
    TTL 24 h (le chiffre de mistralL4 + chef), écriture atomique, jamais un crash
    pour un write (mémoire best-effort — même doctrine que config/memory.json)."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path or CLEARANCES_PATH)

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return {"_meta": {"version": 1, "ttl_h": CLEARANCE_TTL_H}}

    def _save(self, mem: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(mem, ensure_ascii=False))
            os.replace(tmp, self.path)
        except Exception:
            pass

    @staticmethod
    def _fresh(ts: float) -> bool:
        try:
            return (time.time() - float(ts)) < CLEARANCE_TTL_H * 3600
        except Exception:
            return False

    def all(self) -> dict:
        mem = self._load()
        out = {}
        for k, v in mem.items():
            if k.startswith("_") or not isinstance(v, dict):
                continue
            if self._fresh(v.get("ts", 0)):
                out[k] = v
        return out

    def save(self, url: str, cookies: List[dict], source_tier: int,
             origins: Optional[list] = None) -> None:
        if not cookies:
            return
        mem = self._load()
        k = _domain_key(url)
        mem[k] = {"cookies": cookies[:60], "origins": list(origins or [])[:10],
                  "ts": time.time(), "tier": int(source_tier), "n": len(cookies[:60]),
                  "updated": datetime.now(timezone.utc).isoformat()}
        mem["_meta"] = {"version": 1, "ttl_h": CLEARANCE_TTL_H}
        self._save(mem)

    def cookies_for(self, url: str) -> Optional[List[dict]]:
        k = _domain_key(url)
        v = self.all().get(k)
        return (v or {}).get("cookies") or None

    def storage_state_file_for(self, url: str) -> Optional[str]:
        """storage_state JSON du domaine → new_context(storage_state=path)."""
        k = _domain_key(url)
        v = self.all().get(k)
        if not v or not v.get("cookies"):
            return None
        try:
            tmp = self.path.parent / "state_current.json"
            tmp.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps({"cookies": v["cookies"], "origins": v.get("origins", [])},
                                      ensure_ascii=False))
            return str(tmp)
        except Exception:
            return None

    def clear(self) -> None:
        self._save({"_meta": {"version": 1, "cleared": datetime.now(timezone.utc).isoformat()}})


# ==================================================================== warm pool
class WarmBrowserPool:
    """Navigateurs chauds, jamais tués entre deux fetchs (PERF quorum #1).

    - t9_fetch : patchright headful (Xvfb) — slots réutilisés, storage_state de
      clearance au context, cohérence fingerprint par domaine.
    - t6_fetch : camoufox persistent (humanize) — 1 contexte, jamais fermé.
    - Le pool est LAZY : rien ne démarre tant qu'aucun fetch browser n'est demandé.
      OSCURAPLING_WARM_POOL=1 requis pour activer (sinon comportement one-shot
      legacy — les sites normaux ne paient jamais le pool).

    Contrat : méthodes async appelées SUR LE LOOP DE L'APPELANT (comme le
    fetch_sync-bridge du repo : jamais de lock créé avant un loop existant).
    shutdown() ferme tout ; atexit best-effort sinon.
    """

    def __init__(self, clearance_store: Optional[ClearanceStore] = None,
                 t9_slots: Optional[int] = None, t6_slots: Optional[int] = None):
        self.cs = clearance_store if clearance_store is not None else ClearanceStore()
        self.t9_n = t9_slots if t9_slots is not None else _POOLEN("OSCURAPLING_WARM_POOL_T9", 2)
        self.t6_n = t6_slots if t6_slots is not None else _POOLEN("OSCURAPLING_WARM_POOL_T6", 1)
        self._loop_id = None
        self._t9: List[dict] = []
        self._rr = 0                      # round-robin least-uses
        self._t6 = None                   # camoufox cm+ctx (persistent)
        self._stats = {"t9_calls": 0, "t9_ok": 0, "t9_rebuilds": 0,
                       "t6_calls": 0, "t6_ok": 0, "cold_starts": 0,
                       "clearance_hits": 0, "clearance_saves": 0,
                       "coherence_saves": 0}
        if _POOLEN("OSCURAPLING_WARM_EXIT", 1):
            atexit.register(self._atexit)

    # ------------------------------------------------------------- patchright T9
    async def _ensure_t9_slot(self, slot: dict, url: str) -> dict:
        """Crée le browser+context du slot si absent/mort — UNE fois pour toute la vie du pool."""
        from patchright.async_api import async_playwright
        coh = coherence_for_domain(url)
        if slot.get("p") is None or not slot["b"].is_connected():
            self._stats["cold_starts"] += 1
            slot["p"] = await async_playwright().start()
            try:
                slot["b"] = await slot["p"].chromium.launch(
                    headless=False, args=_fp_args(coh, base_args=["--lang=fr-fr"]))
            except Exception:
                # headful exige un X ; sans Xvfb le slot est inutilisable (E_NEEDS côté appelant)
                slot["err"] = "launch failed (headless=False sans X display ?)"
                try:
                    await slot["p"].stop()
                except Exception:
                    pass
                slot["p"] = None
                return slot
            slot["coh"] = coh
            # cohérence stockée 1× par slot (le même slot = le même "appareil")
            self._stats["coherence_saves"] += 1
        if slot.get("ctx") is None:
            self._stats["cold_starts"] += 1
            state = self.cs.storage_state_file_for(url)
            if state:
                self._stats["clearance_hits"] += 1
            kw = _fp_kwargs(slot["coh"], extra=({"storage_state": state} if state else {}))
            slot["ctx"] = await slot["b"].new_context(**kw)
            await slot["ctx"].add_init_script(_fp_init_script(slot["coh"]))
            slot["uses"] = 0
        return slot

    def _pick_t9(self) -> dict:
        if len(self._t9) < self.t9_n:
            slot = {"b": None, "ctx": None, "p": None, "uses": 0, "coh": None}
            self._t9.append(slot)
            return slot
        # least-uses (équitable)
        return min(self._t9, key=lambda s: s.get("uses", 0))

    async def t9_fetch(self, url: str, timeout: float = 17.0, max_reload: int = 3,
                       pool_on: Optional[bool] = None) -> dict:
        """fetch headful chaud. Retour du contract : ok/size/title/err/dt/coherence/
        clearance_hit/cold/retries + storage_state (pour CS save)."""
        t0 = time.time()
        self._stats["t9_calls"] += 1
        url = url if "://" in url else "https://" + url
        coh = coherence_for_domain(url)
        rebuild = 0
        attempt = 0
        ok = size = 0
        title, err, cookies = "", "", None
        while True:
            slot = self._pick_t9()
            try:
                await self._ensure_t9_slot(slot, url)
            except Exception as ex:
                return {"ok": False, "size": 0, "title": "", "err": f"pool {str(ex)[:90]}",
                        "dt": time.time() - t0, "coherence": None, "cold": True}
            if not slot.get("b"):
                return {"ok": False, "size": 0, "title": "", "err": slot.get("err") or "no browser",
                        "dt": time.time() - t0, "coherence": None, "cold": True}
            try:
                pg = await slot["ctx"].new_page()
            except Exception as ex:   # context mort (crash chromium) → rebuild
                if rebuild >= 1:
                    return {"ok": False, "size": 0, "title": "", "err": str(ex)[:90],
                            "dt": time.time() - t0, "coherence": None, "cold": False}
                rebuild += 1
                self._stats["t9_rebuilds"] += 1
                try:
                    await slot["b"].close()
                except Exception:
                    pass
                slot["b"] = slot["ctx"] = None
                await self._ensure_t9_slot(slot, url)
                continue
            ok_b = False
            for attempt in range(max_reload):     # le reload ×2 du tier-8 (Bookings)
                try:
                    # v3.13c : commit (jamais domcontentloaded — le challenge Akamai bloque le DOM)
                    try:
                        await pg.goto(url, wait_until="commit", timeout=timeout * 1000)
                    except Exception:
                        pass
                except Exception as ex:
                    err = str(ex)[:110]
                await pg.wait_for_timeout(int(6000 + attempt * 2500))  # 6→8.5→11 s adaptatif
                # v3.14 (quorum-par-site hy4/glm) : poll _abck au lieu du mouse-warmup (plus propre — pas de simulation)
                try:
                    for _iw in range(8):
                        _ck = await slot["ctx"].cookies(url)
                        _ab = [c for c in _ck if c.get("name") == "_abck"]
                        if _ab and not str(_ab[0].get("value", "")).startswith("~-1~"):
                            break
                        await pg.wait_for_timeout(1000)
                except Exception:
                    pass
                try:
                    content = await pg.content()
                    title = (await pg.title()) or ""
                    size = len(content)
                    ok_b = verdict_content(content, title)
                    if ok_b:
                        try:
                            cookies = await slot["ctx"].cookies(url)
                        except Exception:
                            cookies = None
                        break
                except Exception as ex:
                    err = err or str(ex)[:110]
                    break
                if attempt + 1 < max_reload:
                    try:
                        await pg.reload(wait_until="domcontentloaded", timeout=timeout * 1000)
                    except Exception:
                        break
            try:
                await pg.close()
            except Exception:
                pass
            slot["uses"] += 1
            if cookies:
                self.cs.save(url, cookies, 9)
                self._stats["clearance_saves"] += 1
            break
        if ok_b:
            self._stats["t9_ok"] += 1
        return {"ok": ok_b, "size": size, "title": title, "err": err,
                "dt": time.time() - t0, "coherence": coh,
                "clearance_hit": bool(self.cs.cookies_for(url)), "cold": self._stats["cold_starts"] <= self.t9_n + 1,
                "retries": attempt if 'attempt' in dir() else 0, "storage_state": None}

    # --------------------------------------------------------------- camoufox T6
    async def _ensure_t6(self, url: str):
        if self._t6 is not None:
            return self._t6
        from camoufox.async_api import AsyncCamoufox
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        self._stats["cold_starts"] += 1
        cm = AsyncCamoufox(headless=True, humanize=True, persistent_context=True,
                           user_data_dir=str(SESSIONS_DIR))  # os_randomize : ON par défaut
        # (lib camoufox 0.5.x randomise l'OS — le kwarg est rejeté, fix agent-parallèle 19:30)
        ctx = await cm.__aenter__()
        self._t6 = {"cm": cm, "ctx": ctx}
        return self._t6

    async def t6_fetch(self, url: str, timeout: float = 25.0, wait: float = 1.5,
                       max_reload: int = 2) -> dict:
        """fetch camoufox persistent chaud (le contexte vit avec le pool)."""
        t0 = time.time()
        self._stats["t6_calls"] += 1
        url = url if "://" in url else "https://" + url
        ok, size, title, err = False, 0, "", ""
        try:
            t6 = await self._ensure_t6(url)
            ctx = t6["ctx"]
            pg = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await pg.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            await pg.wait_for_timeout(int(wait * 1000))
            for attempt in range(max_reload):
                content = await pg.content()
                title = (await pg.title()) or ""
                ok = verdict_content(content, title)
                size = len(content)
                if ok:
                    break
                if attempt + 1 <= max_reload:
                    try:   # challenge JS tombe au 2e passage (leçon 24-25/11 : 6-8 s)
                        await pg.reload(wait_until="domcontentloaded", timeout=timeout * 1000)
                        await pg.wait_for_timeout(int((wait + 2.5 + 2.5 * attempt) * 1000))
                    except Exception:
                        break
        except Exception as ex:
            err = str(ex)[:110]
        if ok:
            self._stats["t6_ok"] += 1
            state = None
            try:
                cookies = await self._t6["ctx"].pages[0].context.cookies(url)
                if cookies:
                    self.cs.save(url, cookies, 6)
                    self._stats["clearance_saves"] += 1
            except Exception:
                pass
        return {"ok": ok, "size": size, "title": title, "err": err, "dt": time.time() - t0,
                "cold": self._stats["cold_starts"] <= 2}

    # ------------------------------------------------------------------ shutdown
    async def shutdown(self) -> dict:
        """Ferme tout (appel par l'appelant du banc entre les phases)."""
        for slot in self._t9:
            try:
                if slot.get("ctx"):
                    await slot["ctx"].close()
                if slot.get("b"):
                    await slot["b"].close()
                if slot.get("p"):
                    await slot["p"].stop()
            except Exception:
                pass
            slot["b"] = slot["ctx"] = slot["p"] = None
        self._t9 = []
        if self._t6:
            try:
                await self._t6["cm"].__aexit__(None, None, None)
            except Exception:
                pass
            self._t6 = None
        self._stats["cold_starts"] = 0
        return dict(self._stats)

    def _atexit(self):
        """Best-effort : ne touche QUE les loops fermés/sans owner. Un banc honnête
        appelle shutdown() ; l'atexit est le filet (orphelins 200-500 Mo = le
        pitfall doc du repo)."""
        if not (self._t9 or self._t6):
            return
        try:
            loop = asyncio.get_event_loop_policy().get_event_loop()
            if loop is not None and not loop.is_closed() and not loop.is_running():
                loop.run_until_complete(self.shutdown())
        except Exception:
            pass

    def stats(self) -> dict:
        return {"version": WARM_POOL_VERSION, **self._stats,
                "t9_slots_target": self.t9_n, "t6_slots_target": self.t6_n,
                "t9_slots_actual": len(self._t9),
                "clearances_domains": len(self.cs.all())}


if __name__ == "__main__":
    # auto-test hors réseau : cohérence + clearance store
    cs = ClearanceStore()
    cs.save("https://testx.com/a", [{"name": "cf_clearance", "value": "v1", "domain": ".testx.com",
             "path": "/", "expires": 9999999999, "httpOnly": True, "secure": True}], 9)
    print(json.dumps({"store": 1, "cookie": bool(cs.cookies_for("https://testx.com/b")),
                      "pool_version": WARM_POOL_VERSION, "fp": __import__(
                          "fingerprint_coherence").selftest()}, ensure_ascii=False))
