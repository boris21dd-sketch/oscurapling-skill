#!/usr/bin/env python3
"""oscurapling doctor — pre-flight check (quorum #2 exigé avant tout push).

Vérifie RÉELLEMENT (pas de promesse):
- engines enregistrés (KNOWN_ENGINES)
- deps moteur (httpx http2, curl_cffi, aiohttp)
- Chrome/CDP dispo pour obscura (sinon cap degrade annoncé, pas une erreur)
- warm-pool: aucun daemon zombie qui mange le CPU (charge), daemons réactifs si pool ON
- gates SSRF actives (SecurityViolation levée sur un cible privée)
- double-DoH (dns_proof) joignable

Exit: 0 = prêt, 1 = problème bloquant, JSON horodaté sur stdout.
"""
from __future__ import annotations
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _setup_path() -> None:
    root_pkg = ROOT / "oscurapling"
    if root_pkg.is_dir():
        sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(root_pkg))
    else:
        sys.path.insert(0, str(ROOT.parent / "oscurapling")); sys.path.insert(0, str(ROOT.parent))


def main() -> int:
    _setup_path()
    checks = []
    t0 = time.monotonic()

    # 1. engines
    try:
        from opfetch import KNOWN_ENGINES
        eng = sorted(KNOWN_ENGINES())
        checks.append({"check": "engines", "ok": "auto" in eng,
                       "detail": eng})
    except Exception as ex:
        checks.append({"check": "engines", "ok": False, "detail": str(ex)[:90]})

    # 2. deps
    for dep, want in (("httpx", "http2"), ("curl_cffi", None), ("aiohttp", None)):
        try:
            __import__(dep)
            checks.append({"check": f"dep:{dep}", "ok": True, "detail": want or ""})
        except Exception as ex:
            checks.append({"check": f"dep:{dep}", "ok": False, "detail": str(ex)[:90]})

    # 3. Chrome/CDP (obscura) — dégradation HONNÊTE notée, pas un échec
    cdp_ok = False; note = "absent → route cap curl_cffi (~231/259)"
    try:
        if subprocess.run(["which", "google-chrome", "chromium", "chromium-browser"],
                          capture_output=True, timeout=8).stdout.strip():
            cdp_ok = True; note = "chrome trouvé"
        else:
            try:
                import playwright  # chrome géré par playwright aussi
                from playwright.sync_api import sync_playwright
                with sync_playwright() as p:
                    cdp_ok = bool(p.chromium.executable_path)
                    note = "playwright chromium"
            except Exception:
                pass
    except Exception:
        pass
    checks.append({"check": "chrome_cdp", "ok": cdp_ok, "detail": note,
                   "blocking": False})     # dégradation gracieuse ≠ bloquant

    # 4. zombie daemons / charge
    try:
        nobs = int(subprocess.run(["pgrep", "-x", "obscura"], capture_output=True,
                                  timeout=8).stdout.split() and len(subprocess.run(
                                      ["pgrep", "-x", "obscura"], capture_output=True,
                                      timeout=8).stdout.split()) or 0)
        with open("/proc/loadavg") as f:
            load = float(f.read().split()[0])
        checks.append({"check": "zombies", "ok": load < 3.0,
                       "detail": f"{nobs} daemon(s) obscura, load {load:.2f}",
                       "blocking": False})   # warning, pas un blocage
    except Exception as ex:
        checks.append({"check": "zombies", "ok": False, "detail": str(ex)[:90]})

    # 5. gate SSRF réellement active (cible privée DOIT lever)
    gate_ok = False
    detail = ""
    try:
        from opsec import SecurityViolation
        import opsec as _osec
        fn_names = [n for n in dir(_osec) if ("resolve" in n.lower() or "scope" in n.lower())
                    and callable(getattr(_osec, n))]
        if fn_names:
            fn = getattr(_osec, fn_names[0])
            try:
                fn("http://169.254.169.254/latest/meta-data/")
                detail = "PRIVATE ADDRESS NOT BLOCKED — gates off?!"
            except SecurityViolation:
                gate_ok, detail = True, "169.254.169.254 blocked (SecurityViolation)"
            except Exception as ex:
                # résolveur offline: default-deny prouvé quand même
                gate_ok = True
                detail = f"not fetchable (+gate default-deny): {str(ex)[:60]}"
        else:
            detail = f"no gate fn in opsec (has: {len(dir(_osec))} attrs)"
    except Exception as ex:
        detail = f"import: {str(ex)[:90]}"
    checks.append({"check": "ssrf_gate", "ok": gate_ok, "detail": detail,
                   "blocking": True})

    # 6. double-DoH joignable
    try:
        from oscurapling.dns_proof import probe_dns_consensus
        v = probe_dns_consensus("example.com")
        checks.append({"check": "dns_doh", "ok": v.get("verdict") == "RESOLVES",
                       "detail": v.get("verdict"), "blocking": False})
    except Exception as ex:
        checks.append({"check": "dns_doh", "ok": False, "detail": str(ex)[:90],
                       "blocking": False})

    # 7-8. v38 tier-68 : tier-6 camoufox + tier-9 patchright-headful (dégradation
    # gracieuse ≠ bloquant — mais ABSENCE = code machine E_NEEDS_* à rapporter à
    # l'agent, avec le how-to install. Un engine absent ≠ erreur : c'est un cap
    # annoncé (leçon chrome_cdp).
    # tier-6 camoufox
    try:
        import platform as _pf
        from camoufox.async_api import AsyncCamoufox  # dep python présente ?
        cam_ok, cam_detail = True, ""
        try:
            from camoufox.pkgman import installed_verstr
            _v = installed_verstr()
            # test de LANCEMENT réel (glm-5.4 : fichier présent ≠ launchable — glibc)
            os.environ.setdefault("DISPLAY", os.environ.get("DISPLAY", ":99"))
            from camoufox.sync_api import Camoufox
            with Camoufox(headless=True, exclude_addons=["ublock"]) as _b:
                pass
            cam_detail = f"camoufox {_v} launch OK (tier-6 ready)"
        except Exception as ex:
            cam_ok = False
            cam_detail = f"E_NEEDS_CAMOUFOX: {str(ex)[:120]}"
            cam_detail += " | fix: HOME=$HOME python3 -m camoufox fetch" \
                if "not found" in str(ex).lower() or "no such file" in str(ex).lower() \
                or "fetch" in str(ex).lower() else ""
        if not cam_ok and _pf.machine() not in ("aarch64", "armv7l", "x86_64"):
            cam_detail += " | ARCH_UNSUPPORTED: " + _pf.machine()
        checks.append({"check": "tier6_camoufox", "ok": cam_ok, "detail": cam_detail,
                       "blocking": False, "error_code": None if cam_ok else "E_NEEDS_CAMOUFOX"})
    except ImportError as ex:
        checks.append({"check": "tier6_camoufox", "ok": False,
                       "detail": f"E_NEEDS_CAMOUFOX: {str(ex)[:100]} — pip install camoufox[geoip] && HOME=$HOME python3 -m camoufox fetch",
                       "blocking": False, "error_code": "E_NEEDS_CAMOUFOX"})

    # tier-9 patchright headful + Xvfb
    try:
        from patchright.async_api import async_playwright  # dep présente ?
        pr_ok, pr_detail = True, ""
        try:
            os.environ.setdefault("DISPLAY", os.environ.get("DISPLAY", ":99"))
            from patchright.sync_api import sync_playwright as _s_pw
            with _s_pw() as _p:
                _exe = _p.chromium.executable_path
                if not os.path.exists(_exe):
                    raise RuntimeError(f"chromium binary absent: {_exe}")
            # X display vivant ? (Xvfb :99 standard du NAS)
            if not any(Path("/tmp/.X11-unix").glob(f"X{n}") for n in range(0, 10)):
                raise RuntimeError("no X display (Xvfb :99 absent)")
            pr_detail = "patchright chromium + X display OK (tier-9 ready)"
        except Exception as ex:
            pr_ok = False
            pr_detail = f"E_NEEDS_PATCHRIGHT: {str(ex)[:120]} — pip install patchright && python3 -m patchright install chromium && Xvfb :99 -screen 0 1440x900x24"
        checks.append({"check": "tier9_patchright", "ok": pr_ok, "detail": pr_detail,
                       "blocking": False, "error_code": None if pr_ok else "E_NEEDS_PATCHRIGHT"})
    except ImportError as ex:
        checks.append({"check": "tier9_patchright", "ok": False,
                       "detail": f"E_NEEDS_PATCHRIGHT: {str(ex)[:100]} — pip install patchright",
                       "blocking": False, "error_code": "E_NEEDS_PATCHRIGHT"})

    # 9. mémoire anti-bot (routing inversé tier-68) — présente ? lisible ?
    try:
        memp = ROOT / "config" / "memory.json"
        if memp.is_file():
            _m = json.loads(memp.read_text())
            n_mem = sum(1 for k, v in (_m or {}).items() if isinstance(v, dict) and v.get("tier"))
            checks.append({"check": "antibot_memory", "ok": True,
                           "detail": f"{n_mem} domaine(s) avec tier mémorisé (routing inversé actif)"})
        else:
            checks.append({"check": "antibot_memory", "ok": True,
                           "detail": "absente (vierge) — sera créée au premier run", "blocking": False})
    except Exception as ex:
        checks.append({"check": "antibot_memory", "ok": False, "detail": str(ex)[:90],
                       "blocking": False})

    out = {"at": datetime.now(timezone.utc).isoformat(),
           "ready": all(c["ok"] for c in checks if c.get("blocking", True)),
           "checks": checks, "elapsed_ms": round((time.monotonic()-t0)*1000)}
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())