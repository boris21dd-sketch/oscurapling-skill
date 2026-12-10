#!/usr/bin/env python3
"""antibot_tiers.py — tiers d'escalade dur (tier-6 camoufox / tier-9 patchright-headful-Xvfb)
+ routing inversé sur domaines anti-bot via la mémoire (config/memory.json).

Introduit en v38 (mission tier-68) :
  - tier-6 : Camoufox Firefox-headless-stealth (humanize=True, persistent_context=True,
    user_data_dir=~/.obcuraplingfull/sessions) — le pattern qui a passé Booking/Leboncoin/G2
    en benchs du 24-25/11.
  - tier-9 : patchright 1.62 headful dans Xvfb :99 (chromium, DISPLAY=:99) — le pattern
    qui a passé g2.com-DataDome (1 002 994 o) le 25/11.
  - INVERSION : si le domaine a un tier gagnant mémorisé (ou signature anti-bot dure
    détectée au vol), l'ordre part du DUR — httpx/curl_cffi ne sont PAS gaspillés sur
    DataDome/kasada. Les sites normaux restent httpx-first (vitesse préservée).
  - Codes d'erreurs machine : E_NEEDS_CAMOUFOX / E_NEEDS_PATCHRIGHT (+ how-to install).

Ce module est AUTONOME (n'importe pas l'engine privé) et n'API-broke pas scrape.py :
scrape.py peut l'importer optionnellement, sinon il vit seul + pour le banc.

Usage CLI:
  python scripts/antibot_tiers.py URL                       # fetch auto mémoire-inversé
  python scripts/antibot_tiers.py URL --json                # contract machine
  python scripts/antibot_tiers.py route <domain-or-url>     # montre l'ordre choisi + mémoire
  python scripts/antibot_tiers.py memory [--clear]          # dump / wipe mémoire
"""
from __future__ import annotations

import os
import json
import time
import re
import threading
import asyncio
from pathlib import Path
from typing import Optional
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parent.parent
MEMORY_PATH = ROOT / "config" / "memory.json"
SESSIONS_DIR = Path(os.environ.get("OSCURAPLING_SESSIONS", str(Path.home() / ".obcuraplingfull" / "sessions")))
MEMORY_LOCK = threading.Lock()
_MEMORY_SAVE_DEBOUNCE = 2.0  # s — pas plus d'une écriture disque / 2 s (banc safe)

# ---------------------------------------------------------------- verdict contenu
# Leçon tier-8 gravée (25/11) : la vérification du VRAI contenu = longueur + titre,
# JAMAIS le mot "robot"/"verify" dans le body (les footers des vraies pages le contiennent).
TRAP_TITLE_TOKENS = ("error", "404", "403", "not found", "denied")
MIN_CONTENT = 90_000  # o — même seuil que les bancs du 25/11 (comparabilité directe)

VERDICT_THRESHOLD = MIN_CONTENT

TRAP_BODY_SIGNALS = (  # pages anti-bot courtes/vierges, checkées dans les < 20 ko seulement
    "just a moment",  # Cloudflare
    "attention required",
    "cf-chl-widget",
    "enable javascript and cookies",
    "px-captcha",
    "captcha-delivery",
)

SIGNATURES_ANTIBOT_HEADERS = (  # sniff de tête http → routing dur direct si détecté
    ("x-datadome", 9),          # DataDome → tier-9 direct (headful passe mieux — mesuré)
    ("x-iinfo", 9),             # Akamai
    ("x-px", 9),                # PerimeterX
    ("cf-mitigated", 9),        # Cloudflare challenge dur
    ("cf-ray", 6),              # Cloudflare présent → camoufox d'abord (Firefox moins flaggé)
    ("x-kasada", 9),            # kasada
    ("x-incap", 9),             # Incapsula/Imperva
)

ANTIBOT_DOMAIN_TOKENS = (  # sniff de domaine (froid, sans mémoire) — routing dur d'abord
    "booking.com", "booking.", "leboncoin.fr", "etsy.com", "zalando",
    "immo", "datadome", "kasada", "perimeterx", "incapsula", "akamai",
    "linkedin.com", "amazon.ae", "shein.com", "wix.com", "shopify.com",
    "stripe.com", "zoom.us", "whatsapp.com", "emirates.com", "klm.com",
    "jetblue.com", "airfrance", "lufthansa", "ryanair", "expedia",
    "trivago", "hotels.com", "airbnb.com", "priceline", "agoda",
    "tripadvisor", "indeed.com", "glassdoor", "g2.com", "capterra",
    "yelp.com", "foursquare", "trustpilot", "aliexpress", "alibaba.com",
    "walmart.com", "target.com", "bestbuy.com", "decathlon.fr",
    "fnac.com", "darty.com", "cdiscount.com", "rueducommerce",
    "e-commerce", "immoweb.be", "avito", "olx", "rightmove", "seloger",
    "spofity", "soundcloud.com", "deezer.com",
)


def _norm_url(url: str) -> str:
    return url if url.startswith(("http://", "https://")) else "https://" + url


def _domain(url: str) -> str:
    m = re.match(r"https?://([^/?#]+)", _norm_url(url), re.IGNORECASE)
    d = (m.group(1) if m else url).lower()
    d = d[4:] if d.startswith("www.") and len(d) > 8 else d
    return d.rstrip(":")


def _domain_key(url: str) -> str:
    """clé de mémoire : domaine nu (www booking).fr — pas la page."""
    d = _domain(url)
    return d[4:] if d.startswith("www.") else d


def verdict_content(content: str, title: str = "", status: int = 0) -> bool:
    """Vérification de contenu tier-8 : longueur réelle, pièges courts, titre.
    JAMAIS 'robot/verify dans body' (leçon tier-8 : footers des vraies pages)."""
    if status and status >= 400:
        return False
    if len(content or "") < MIN_CONTENT:
        return False
    head = (content[:20000]).lower() if content else ""
    if any(t in head for t in TRAP_BODY_SIGNALS):
        return False
    t = (title or "").lower()
    if t and any(tok in t[:24] for tok in TRAP_TITLE_TOKENS):
        return False
    return True


# ---------------------------------------------------------------- mémoire
def load_memory() -> dict:
    try:
        return json.loads(MEMORY_PATH.read_text())
    except FileNotFoundError:
        return {"_meta": {"version": 2, "created": _now(), "note": "domaine -> tier gagnant (routing inversé tier-68)"}}
    except Exception:
        return {"_meta": {"version": 2, "created": _now()}}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_last_save = [0.0]


def save_memory(mem: dict, force: bool = False) -> None:
    """Écriture débeautée + lock (banc multi-tiers safe)."""
    with MEMORY_LOCK:
        now = time.monotonic()
        if not force and (now - _last_save[0]) < _MEMORY_SAVE_DEBOUNCE:
            return  # debounce
        try:
            MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = MEMORY_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(mem, indent=1, ensure_ascii=False))
            os.replace(tmp, MEMORY_PATH)
            _last_save[0] = now
        except Exception:
            pass  # mémoire best-effort — jamais un crash pour un write


def record_memory(url: str, tier: int, size: int, source: str = "auto") -> None:
    """Le tier gagnant du domaine est enregistré (routing inversé au prochain run)."""
    mem = load_memory()
    k = _domain_key(url)
    e = mem.get(k, {})
    e.update({"tier": int(tier), "last_size": int(size), "wins": int(e.get("wins", 0)) + 1,
              "tries": int(e.get("tries", 0)) + 1, "source": source, "updated": _now()})
    mem[k] = e
    save_memory(mem, force=True)


def record_miss(url: str) -> None:
    mem = load_memory()
    k = _domain_key(url)
    e = mem.get(k, {})
    e["tries"] = int(e.get("tries", 0)) + 1
    e["misses"] = int(e.get("misses", 0)) + 1
    e["updated"] = _now()
    mem[k] = e
    save_memory(mem, force=True)


# ---------------------------------------------------------------- routing (INVERSÉ)
def route_for_domain(domain_ref: str) -> list[int]:
    """L'ordre d'escalade pour un domaine. v38 = inversion mémoire-first.

    - mémoire hit (site connu) : le tier gagnant D'ABORD, puis le bas de l'échelle.
      ex booking memorisé 9 → [9, 6] : httpx/curl_cffi ne sont PAS gaspillés sur DataDome.
    - domaine anti-bot connu (sniff statique) → dur d'abord : [9, 6, 2, 1] (DataDome-class)
      ; [6, 9, 2, 1] pour la famille cloudflare.
    - site normal → httpx-first : [1, 2, 6, 9] (vitesse préservée, la mission).
    """
    mem = load_memory()
    k = _domain_key(domain_ref)
    e = mem.get(k)
    if isinstance(e, dict) and e.get("tier"):
        t = int(e["tier"])
        rest = [x for x in (1, 2, 6, 9) if x != t]
        return [t] + rest  # gagnant en premier (le site ne résiste plus)
    blob = k.lower()
    if any(tok in blob for tok in ANTIBOT_DOMAIN_TOKENS):
        # DataDome/kasada-class : patchright-headful direct (mesuré 68 % seul).
        # Camoufox d'abord pour la famille cloudflare/soft.
        hard = ("datadome", "kasada", "perimeterx", "incapsula")
        return [9, 6, 2, 1] if any(h in blob for h in hard) else [6, 9, 2, 1]
    return [1, 2, 6, 9]  # httpx-first sur les sites normaux (vitesse, mission v38)


def sniff_headers_antibot(headers: dict) -> Optional[int]:
    """Sniff anti-bot des HEADS de réponse http (tier à court-circuiter)."""
    if not headers:
        return None
    low = {k.lower(): str(v).lower() for k, v in dict(headers).items()}
    for hname, tier in SIGNATURES_ANTIBOT_HEADERS:
        if hname in low:
            return tier
    return None


# ---------------------------------------------------------------- errors machine
def err_needs_camoufox(detail: str = "") -> dict:
    return {"ok": False, "error": "E_NEEDS_CAMOUFOX", "detail": detail[:160],
            "fix": "pip install 'camoufox[geoip]' && HOME=$HOME python3 -m camoufox fetch",
            "tier": 6}


def err_needs_patchright(detail: str = "") -> dict:
    return {"ok": False, "error": "E_NEEDS_PATCHRIGHT", "detail": detail[:160],
            "fix": "pip install patchright && python3 -m patchright install chromium && start Xvfb :99 (DISPLAY=:99)",
            "tier": 9}


_DEPS: dict = {}


def _check_patchright() -> Optional[str]:
    """None si prêt, sinon la raison (E_NEEDS_...)."""
    try:
        from patchright.async_api import async_playwright  # noqa
    except Exception as ex:
        return f"import patchright failed: {str(ex)[:90]}"
    if not os.environ.get("DISPLAY"):
        # Le tier-9 exige un X. Xvfb :99 est le serveur standard du NAS.
        # On probe un display local : si aucun Xvfb ne tourne, E_NEEDS.
        from pathlib import Path as _P
        if not any((_P("/tmp/.X11-unix").glob(f"X{n}") for n in range(0, 10))):
            return "no X display and no Xvfb socket (Xvfb :99 absent)"
    return None


_CX = {}  # patchright browser singleton per event-loop-id


# ---------------------------------------------------------------- tiers impl
async def tier1_httpx(url: str, timeout: float = 10.0):
    """httpx h2 first — le fast-path des sites normaux (inchangé depuis v3.3.3)."""
    t0 = time.time()
    sig = None
    try:
        import httpx
        with httpx.Client(http2=True, timeout=timeout, follow_redirects=True,
                          headers={"User-Agent": "Mozilla/5.0 Chrome/131",
                                   "Accept-Language": "fr-FR,fr;q=0.9"}) as cl:
            r = await asyncio.wait_for(asyncio.to_thread(lambda: cl.get(_norm_url(url))), timeout + 5)
            sig = sniff_headers_antibot(r.headers)
            title = ""
            try:
                m = re.search(r"<title[^>]*>(.*?)</title>", r.text[:6000], re.S | re.I)
                title = m.group(1).strip()[:120] if m else ""
            except Exception:
                pass
            ok = r.status_code == 200 and verdict_content(r.text, title, r.status_code)
            return ok, len(r.content), title, r.status_code, sig, time.time() - t0, r
    except Exception:
        pass
    return False, 0, "", 0, sig, time.time() - t0


async def tier2_curl_cffi(url: str, timeout: float = 11.0):
    """curl_cffi chrome-TLS (les sites 403-bot SANS JS) + safari fallback."""
    t0 = time.time()
    sig = None
    try:
        from curl_cffi import requests as creq
        for imp in ("chrome131", "safari184"):
            try:
                r = await asyncio.wait_for(asyncio.to_thread(
                    lambda i=imp: creq.get(_norm_url(url), impersonate=i,
                                           headers={"Accept-Language": "fr-FR,fr;q=0.9"},
                                           timeout=timeout)), timeout + 6)
                sig = sig or sniff_headers_antibot(r.headers)
                if r.status_code == 200 and len(r.content) > MIN_CONTENT:
                    txt = None
                    try:
                        txt = r.text
                    except Exception:
                        txt = r.content.decode("utf-8", "ignore")
                    title = ""
                    m = re.search(r"<title[^>]*>(.*?)</title>", (txt or "")[:6000], re.S | re.I)
                    title = m.group(1).strip()[:120] if m else ""
                    if verdict_content(txt, title, r.status_code):
                        return True, len(r.content), title, r.status_code, sig, time.time() - t0, txt
            except Exception:
                pass
    except Exception:
        pass
    return False, 0, "", 0, sig, time.time() - t0, ""


class CamoufoxTier6:
    """tier-6 Camoufox Firefox persistent-humanize. Un seul browser à la fois
    (profil persistant = lock exclusif, piège ARM64)."""

    def __init__(self, headless: bool = True):
        self.headless = headless
        self._cm = None

    _swept_once = False  # v3.11b : le sweep UNE fois par process (pas chaque appel → cold-starts)

    async def __aenter__(self):
        # v3.11 : pre-sweep — tuer les zombies qui tiennent le lock-profil (UNE FOIS par process)
        if not CamoufoxTier6._swept_once:
            try:
                import subprocess as _sp
                _sp.run(["pkill", "-9", "-f", "camoufox-bin"], capture_output=True, timeout=5)
                import time as _t; _t.sleep(1.5)
                CamoufoxTier6._swept_once = True
            except Exception:
                pass
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        from camoufox.async_api import AsyncCamoufox
        self._cm = AsyncCamoufox(
            headless=self.headless,
            humanize=True,
            persistent_context=True,
            user_data_dir=str(SESSIONS_DIR),
        )
        self.ctx = await self._cm.__aenter__()
        return self

    async def __aexit__(self, *exc):
        self._cm and await self._cm.__aexit__(*exc)
        # v3.11 : sweep des camoufox-bin orphelins (le graceful-close ne kill pas les content-proc → lock-profil au fetch suivant)
        try:
            import subprocess as _sp
            # (le sweep __aexit__ retiré : les content-proc meurent avec le parent proprement)
        except Exception:
            pass

    async def fetch(self, url: str, timeout: float = 25.0, wait: float = 1.5,
                    max_reload: int = 2):
        t0 = time.time()
        pg = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
        ok = False
        size = 0
        title = ""
        err = ""
        try:
            await pg.goto(_norm_url(url), wait_until="domcontentloaded", timeout=timeout * 1000)
            await pg.wait_for_timeout(int(wait * 1000))
            for attempt in range(max_reload):
                content = await pg.content()
                title = (await pg.title()) or ""
                ok = verdict_content(content, title)
                size = len(content)
                if ok:
                    break
                if attempt + 1 <= max_reload:
                    # leçon du 24-25/11 : le challenge JS tombe au 2e passage (6-8 s)
                    try:
                        await pg.reload(wait_until="domcontentloaded", timeout=(timeout * 1000))
                        await pg.wait_for_timeout(int((wait + 2.5 + 2.5 * attempt) * 1000))
                    except Exception:
                        break
        except Exception as ex:
            err = str(ex)[:110]
        return ok, size, title, err, time.time() - t0


class PatchrightTier9:
    """tier-9 patchright headful dans Xvfb :99 (la recette tier-8 du 25/11 :
    DataDome réserve ses challenges au headless — un chromium headful sur X
    virtuel passe). Navigateur partagé entre pages (latence), restart-on-crash."""

    def __init__(self, viewport=(1366, 768), locale="fr-FR", ctx_size_reset: int = 40):
        self.viewport = viewport
        self.locale = locale
        self.ctx_reset_after = ctx_size_reset
        self._p = self._b = self._ctx = None
        self._n = 0

    async def _ensure(self):
        from patchright.async_api import async_playwright
        if self._b and self._b.is_connected():
            if self._ctx and self._n < self.ctx_reset_after:
                return
            await self.close()  # reset contextuel périodique (fuites DOM des gros sites)
        self._p = await async_playwright().start()
        self._b = await self._p.chromium.launch(headless=False, args=["--lang=fr-FR"])
        self._ctx = await self._b.new_context(locale=self.locale, viewport={
            "width": self.viewport[0], "height": self.viewport[1]})
        self._n = 0

    async def close(self):
        try:
            if self._b:
                await self._b.close()
            if self._p:
                await self._p.stop()
        except Exception:
            pass
        self._p = self._b = self._ctx = None

    async def fetch(self, url: str, timeout: float = 17.0, ctx=None):
        """ctx = context patchright partagé dehors (le banc baseline le fait avec
        un context commun) ; sinon celui interne (_ensure)."""
        t0 = time.time()
        ctx = ctx or self._ctx
        if ctx is None:
            await self._ensure()
            ctx = self._ctx
        pg = await ctx.new_page()
        ok, size, title, err = False, 0, "", ""
        for attempt in range(3):  # les reload ×2 du tier-8 (Booking 935 Ko pass 2e)
            try:
                # v3.13 (quorum glm+hy4) : les sites JS-lourds (boulanger) — commit + race 8s, jamais attendre networkidle
                import asyncio as _aio
                try:
                    await _aio.wait_for(pg.goto(_norm_url(url), wait_until="commit", timeout=timeout * 1000), timeout + 8.0)
                except _aio.TimeoutError:
                    pass
                await pg.wait_for_timeout(8000)
                # v3.13b (quorum hy4+glm) : warm-up souris CDP (~20 moves trustés) — Akamai score la session entière
                try:
                    for _i in range(20):
                        await pg.mouse.move(100 + _i * 50, 300 + (_i % 5) * 60)
                        await pg.wait_for_timeout(120)
                    await pg.wait_for_timeout(2000)
                except Exception:
                    pass
            except Exception as ex:
                err = str(ex)[:110]
            await pg.wait_for_timeout(int(6000 + attempt * 2500))  # 6 → 8.5 → 11 s d'attente adaptative
            try:
                content = await pg.content()
                title = (await pg.title()) or ""
                ok = verdict_content(content, title)
                size = len(content)
            except Exception as ex:
                err = err or str(ex)[:110]
                break
            if ok or attempt == 2:
                break
            try:
                await pg.reload(wait_until="domcontentloaded", timeout=timeout * 1000)
            except Exception:
                break
        self._n += 1
        try:
            await pg.close()
        except Exception:
            pass
        return ok, size, title, err, time.time() - t0


VERBOSE_T6_OPEN = False  # debug flag


# ---------------------------------------------------------------- router (le cœœur v38)
async def scrape_auto(url: str, *, use_memory: bool = True,
                      tier6: Optional["CamoufoxTier6"] = None,
                      tier9: Optional["PatchrightTier9"] = None,
                      close_browsers: bool = True,
                      tier6_max_timeout: float = 25.0) -> dict:
    """Fetch auto avec l'ordre INVERSÉ par la mémoire anti-bot.

    tier6/tier9 = instances PRÉ-CONSTRUITES (mode banc : navigateurs persistants
    entre les URLs — le coût ARM64 de coldstart n'est payé qu'une fois).
    close_browsers=False + instances passées = le caller gère leur cycle de vie.

    Retourne le contract compatible scrape.py + (tier_used, order, memory_hit)."""
    res = {"ok": False, "status": 0, "engine_used": "", "engine_rung": -1, "tier_used": None,
           "timing_ms": 0, "html_len": 0, "text_len": 0, "title": "", "cached": False,
           "retries": 0, "url_final": _norm_url(url), "error": "", "url": _norm_url(url),
           "order": [], "memory_hit": False}
    t0 = time.time()
    order = route_for_domain(url)
    res["order"] = order
    if use_memory and int(order[0]) in (6, 9):  # routing inversé = site anti-bot connu
        res["memory_hit"] = True

    own_t6 = own_t9 = None  # les instances créées LOCALEMENT (fermées en finally si close_browsers)

    try:
        for t in order:
            if t == 1:
                ok, size, title, status, sig, dt = await tier1_httpx(url)
                if ok:
                    res.update({"ok": True, "status": status, "engine_used": "httpx-h2",
                                "tier_used": 1, "html_len": size, "title": title,
                                "timing_ms": round(dt * 1000, 1)})
                    if use_memory:
                        record_memory(url, 1, size)
                    return res
                if sig and (status >= 400 or size < 40_000):
                    # sniff anti-bot au vol + preuve de blocage (pas seulement la
                    # présence d'un header d'infra — exemple.com est derrière
                    # Akamai sans être bloqué, leçon du 08/12). Re-ordre à chaud :
                    if sig >= 9 and 9 in order:
                        order = [9, 6, 2, 1]
                        res["order_dynamic_hint"] = f"headers anti-bot + blocage ({status}/{size}o) → dur direct"
                    elif sig == 6:
                        order = [6, 9, 2, 1]
                        res["order_dynamic_hint"] = "headers cloudflare + blocage → camoufox d'abord"
                    res["order"] = order
            elif t == 2:
                ok, size, title, status, sig, dt = await tier2_curl_cffi(url)
                if ok:
                    res.update({"ok": True, "status": status, "engine_used": "curl_cffi",
                                "tier_used": 2, "html_len": size, "title": title,
                                "timing_ms": round(dt * 1000, 1)})
                    if use_memory:
                        record_memory(url, 2, size)
                    return res
                res["status"] = status
            elif t == 6:
                try:
                    from camoufox.async_api import AsyncCamoufox  # noqa — dep check E_NEEDS_CAMOUFOX
                except Exception as ex:
                    e = err_needs_camoufox(str(ex))
                    e.update({"ok": False, "url": res["url"]})
                    return e
                if tier6 is None and own_t6 is None:
                    own_t6 = CamoufoxTier6()
                    await own_t6.__aenter__()
                active6 = tier6 or own_t6
                assert active6 is not None, "tier6 instance unreachable"
                ok, size, title, err, dt = await active6.fetch(url, timeout=tier6_max_timeout)
                if ok:
                    res.update({"ok": True, "status": 200, "engine_used": "camoufox-t6",
                                "tier_used": 6, "html_len": size, "title": title,
                                "timing_ms": round(dt * 1000, 1), "retries": 1})
                    if use_memory:
                        record_memory(url, 6, size)
                    return res
                res["error_t6"] = err
            elif t == 9:
                problem = _check_patchright()
                if problem:
                    e = err_needs_patchright(problem)
                    e.update({"ok": False, "url": res["url"]})
                    return e
                if tier9 is None and own_t9 is None:
                    own_t9 = PatchrightTier9()
                    await own_t9._ensure()
                active9 = tier9 or own_t9
                assert active9 is not None, "tier9 instance unreachable"
                ok, size, title, err, dt = await active9.fetch(url)
                if ok:
                    res.update({"ok": True, "status": 200, "engine_used": "patchright-t9",
                                "tier_used": 9, "html_len": size, "title": title,
                                "timing_ms": round(dt * 1000, 1), "retries": 2})
                    if use_memory:
                        record_memory(url, 9, size)
                    return res
                res["error_t9"] = err
    finally:
        # en mode CLI one-shot les browsers sont lourds : fermés à CHAQUE appel.
        # En mode banc (instances passées), le caller tient la session.
        if close_browsers:
            if own_t6 is not None:
                try:
                    await own_t6.__aexit__(None, None, None)
                except Exception:
                    pass
            if own_t9 is not None:
                try:
                    await own_t9.close()
                except Exception:
                    pass
        res["timing_ms"] = round((time.time() - t0) * 1000, 1)
        if not res.get("engine_used"):
            if use_memory:
                record_miss(url)
            res["error"] = res.get("error_t9") or res.get("error_t6") or res.get("error") \
                or f"blocked_or_unreachable (order {order})"
    return res


class tier68_session:
    """Async CM : les DEUX navigateurs tier-6 + tier-9 ouverts UNE fois pour un
    run entier (banc/batch) — `async with tier68_session() as (t6, t9): ...`"""

    async def __aenter__(self):
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        self.t6 = CamoufoxTier6()
        await self.t6.__aenter__()
        self.t9 = PatchrightTier9()
        problem = _check_patchright()
        if problem:
            await self.t6.__aexit__(None, None, None)
            raise RuntimeError(f"E_NEEDS_PATCHRIGHT: {problem}")
        await self.t9._ensure()
        return self.t6, self.t9

    async def __aexit__(self, *exc):
        for inst in (self.t9, self.t6):
            try:
                if isinstance(inst, PatchrightTier9):
                    await inst.close()
                else:
                    await inst.__aexit__(*exc)
            except Exception:
                pass


# ---------------------------------------------------------------- CLI
def _cli(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == "route" and len(argv) >= 3:
        target = argv[2]
        mem = load_memory()
        k = _domain_key(target)
        print(json.dumps({"domain": k, "order": route_for_domain(target),
                          "memory": mem.get(k)}, indent=1))
        return 0
    if cmd in ("memory", "memoire") and (len(argv) == 2 or argv[2] != "--clear"):
        print(json.dumps(load_memory(), indent=1, ensure_ascii=False))
        return 0
    if cmd == "memory" and argv[2:3] == ["--clear"]:
        save_memory({"_meta": {"version": 2, "created": _now(), "cleared": _now()}}, force=True)
        print(json.dumps({"cleared": True}))
        return 0

    # fetch (default)
    url = cmd if not cmd.startswith("--") else None
    j = "--json" in argv
    use_mem = "--no-memory" not in argv
    if not url:
        print(json.dumps({"ok": False, "error": "E_USAGE: no url"}))
        return 2
    r = asyncio.run(scrape_auto(url, use_memory=use_mem))
    if j:
        print(json.dumps(r, ensure_ascii=False, default=str))
    else:
        print(f"{r['url']}  ok={r['ok']} tier={r.get('tier_used')} mem={'Y' if r['memory_hit'] else 'N'} "
              f"len={r['html_len']} {r['timing_ms']} ms  title={r['title'][:40]!r} err={r.get('error','')[:60]}")
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    import sys
    sys.exit(_cli(sys.argv))
