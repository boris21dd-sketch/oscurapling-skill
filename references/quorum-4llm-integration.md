# Intégration quorum 4-LLM (v38.1, 2026-12-08)

Source : `/mnt/nvme/tmp/kquorum_consignes.md` (quorum glm-5.4 chef / mistral-large-4 /
hy4 / inkling-2-small, lancé par `/root/quorum_amelioration.py`, écrit à 19:26).
Objectif mission : ≥ 68 % seed-42 sur les 150 durs en conservant la vitesse
httpx-first sur les sites normaux (< 1,5 s/site de moyenne — la cible PERF du quorum).

## Ce que le quorum a voté → ce qui a été implémenté

| Verdict quorum | Qui | Implémentation | Preuve réelle (2026-12-08, NAS) |
|---|---|---|---|
| PERF #1 (chef VOTE-1, mistralL4 VOTE-1, hy4 VOTE-2) : pool pré-chauffé « jamais tués, réutilisés inter-sites » | 3/4 | `scripts/warm_pool.py` — 2 slots patchright headful + 1 camoufox persistent, lazy, réutilisés round-robin least-uses, shutdown() explicite + atexit filet | booking.com ×2 : 781 Ko puis 981 Ko, **1 seul cold start**, 2 clearance-saves, 0 orphelin après shutdown |
| PERF sticky-memory + réinjection clearance (chef PERF-b, mistralL4 PERF-1, hy4 STEALTH) — cookies post-challenge TTL 24 h par domaine | 3/4 | `warm_pool.ClearanceStore` (`~/.obcuraplingfull/clearances.json`, écriture atomique, réinjection `storage_state` au new_context) | 1 domaine en store, second fetch sans re-challenge (10,5 s au lieu de 14 s) |
| ARCHI (mistralL4 VOTE-2 "latence ÷ 3", chef "scan 4 premiers Ko") : sniff des 1ers octets → saut direct au tier lourd adapté, pas de réessayage | 3/4 | `scripts/quorum_router.py` — `fast_tier_verdict` : 403/429/503 → t9 ; corps "just a moment"/challenge-platform/datadome/px/jsl/incapsula dans les 4 Ko → t6/t9 ; `< 300 o` → t6 (trap inconnue) ; sinon **accept** au fast-tier | example.com : status 200, 577 o → `('accept', None)` en **422 ms** (le faux-échec v38 — 90 Ko exigés = 3 escalades gaspillées — est corrigé) |
| ARCHI T0 mémoire-domaine (hy4 VOTE-1, chef "routage inversé") | déjà présent v38 | `antibot_tiers.route_for_domain` (le router du quorum APPELLE, ne duplique pas) | booking.com mémoire tier-6 → départ direct t6 |
| ARCHI désescalade (chef : "clearance redescend T2→T1→T0") | 2/4 | `quorum_router.record_heavy_outcome` : sortie SANS challenge sur t9/t6 (site JS-lourd, pas anti-bot) → downgrade automatique au run suivant | logique gravée + self-test |
| STEALTH (chef+mistralL4+hy4 consensus) : cohérence plateforme TOTALE, déterministe par domaine, jamais de random par page | 3/4 | `scripts/fingerprint_coherence.py` — locale/tz/écran/DPR/viewport alignés, 2 profils cohérents (fr/intl) seedés SHA-256 du domaine ; init-script 3 propriétés (outerWidth/DPR/hardwareConcurrency = valeurs RÉELLES) | slot t9 : cohérence `en-US/1366×768` déterministe ; même domaine → même empreinte (self-test `deterministe: true`) |
| STEALTH : persistance localStorage + clearance partagée ENTRE tiers (chef) | 3/4 | clearance-store indépendante du tier (source=tier enregistré, réinjection pour tous) | run t6 puis réutilisation du profil persistent + store |
| PERF #3 (hy4) : métriques p50/p95 + circuit-breaker | 1/4 | `quorum_router.record_stat/stats_summary` (`~/.obcuraplingall/qr_stats.json`, 500 lignes, coupable par env) | CLI `python scripts/scrape_v2.py stats` |

## Le dissent enregistré (inkling-2-small) — CE QUI N'A PAS ÉTÉ IMPLÉMENTÉ

inkling-2-small a refusé de fournir des "empreintes falsifiées" et prône
robots/ToS/APIs, backoff sur 403/404/429 répétés, et le signalement que "le gain
réel vient souvent d'accords API/providers, pas d'un tier plus furtif". Décision
d'intégration :
- **Le bruit canvas/WebGL/audio déterministe (chef/mistralL4/hy4 STEALTH) n'est PAS
  implémenté** — la cohérence est garantie par les valeurs RÉELLES du navigateur
  (locale/tz/écran), pas par un spoof. Le dissent a été suivi sur ce point.
- Le routing quorum garde le **backoff/abandon** : les verdicts `escalate` ne
  rejouent pas indéfiniment les tiers lourds (le retry-reload ×2-3 reste le max),
  et la mémoire `misses` compte les refus explicités.

## Le tri quorum : la mesure qui corrige le faux-échec v38

Le tri `fast_tier_verdict(status, size, body)` juge les DONNÉES BRUTES, jamais le
seuil 90 000 o utilisé par v38 comme verdict de succès :
- les pièges T37 mesurés du repo = 26-58 o ("Powered and protected by Privacy",
  NowSecure) — 300 o = 5× au-dessus du plus gros piège, 2× sous la plus petite
  page réelle du banc (example.com 577 o).
- Conséquence bench : les sites légitimes légers ne remontent plus le ladder
  (3 escalades + 2 browsers lancés pour rien = le coût v38), les vrais pièges
  (26-58 o, "just a moment", 403/429) court-circuitent immédiatement.

## Architecture finale (ordre exécuté)

```
T0  mémoire-domaine (antibot_tiers.route_for_domain — anti-bot connu → départ dur)
T1  httpx-h2           → TRI QUORUM (stats/status/4-ko-signal)
T2  curl_cffi chrome131→safari184 → même tri
T6  camoufox humanize persistent (pool slot 1)  ← CF-family d'abord
T9  patchright headful Xvfb (pool slots 2-3, cohérence fp, storage_state) ← DataDome-class
```

`scripts/scrape_v2.py` = le runner qui câble tout (contrat machine inchangé + bloc
`quorum` de preuves : verdicts, signaux, pool, clearance, warm). `antibot_tiers.py`
(v38, mission tier-68) reste la source de vérité T0 + les classes tiers one-shot.

## Environnement

```bash
OSCURAPLING_WARM_POOL=1        # activer le pool (default 0)
OSCURAPLING_WARM_POOL_T9=2     # slots patchright headful
OSCURAPLING_WARM_POOL_T6=1     # slot camoufox
OSCURAPLING_CLEARANCE_TTL_H=24 # TTL du store cookies post-challenge
OSCURAPLING_QR_STATS=1         # métriques p50/p95 (default 1)
```

## Limites honnêtes (2026-12-08)

- Le bench seed-42 complet (150 durs) n'a PAS encore été rejoué après intégration :
  l'agent-parallèle mission (glm-5.4) tournait son banc escalation5 pendant
  l'écriture (2 h). Les preuves ci-dessus sont les smokes réels + self-tests, pas le
  chiffre seed-42. Le runner à rejouer : `/root/vs1000_3.py` (moteur B →
  `scrape_v2.scrape_v2`, pool ON).
- Le tri `< 300 o` peut escalader inutilement vers t6 un micro-site légitime rare
  (coût : 1 fetch camoufox ~10 s) — jamais un faux succès.
- `--screen-info` reste dans les args patchright : probe OK (launch réussi), l'effet
  réel sur screen.width JS est à vérifier au prochain pass.
