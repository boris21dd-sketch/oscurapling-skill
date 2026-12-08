# MISSION AGENT GLM-5.4 #2 — AMÉLIORER OBCURAPLINGFULL (e2e repo GitHub)

Tu es un agent-autonome chargé d'améliorer **obcuraplingfull** (le repo **boris21dd-sketch/oscurapling-skill** de Boris).
Objectif chiffré : **passer de 28,0 % à ≥ 68 % sur le même corpus** (kversus1000_curl.json), en gardant la vitesse d'oscurapling (85 s/150 = 0,56 s/site — le plus rapide des 3).

## L'état actuel du repo (base de travail)
- Repo local : `/mnt/nvme/tmp/oscurapling-skill/` (cloné, git 1f67536)
- Le lien symbolique `oscurapling -> /home/bob/oscuraplingfull` est CASSÉ ici (la lib vit sur le PCfixe).
- SKILL.md (v3.3.3) : le routing actuel documenté = `httpx h2 persistent → curl_cffi Chrome-TLS → obscura CDP → invisible-framework → scrapling-stealth → headless JS`
- Bench 2000 (dans le repo) : oscuraplingfull v3.3.5 = 82 % (1639/2000) sur le corpus Majestic-2000.
- Bench 150 (25/11) : **28 %** sur les 150 durs : le httpx-first échoue sur les anti-bots lourds.

## TA MISSION (3 chantiers, par ordre d'impact)
1. **Ajouter les 2 tiers manquants dans le SKILL routing** (doc + code) :
   - **tier-6 : camoufox Firefox-headless-stealth** (`humanize=True`, `persistent_context=True`, `user_data_dir=~/.obcuraplingfull/sessions`) — le pattern qui a passé Booking/Leboncoin/G2 le 24-25/11.
   - **tier-9 : patchright-headful dans Xvfb** (`patchright 1.62.3` + chromium-1234 installés ici, DISPLAY=:99 via xvfbwrapper installé) — le pattern qui a passé g2.com-DataDome (1 002 994 o réel) le 25/11.
2. **Inverser le routing sur les domaines anti-bot** : httpx-first NE CONVIENT PAS à ces sites. Utiliser la mémoire du repo (config/memory.json) et un lookup de domaine → si site-antibot → routing "dur" D'ABORD (camoufox/patchright), pas httpx.
3. **Corriger le doctor + les codes d'erreur** pour couvrir les 2 nouveaux tiers : `E_NEEDS_CAMOUFOX`, `E_NEEDS_PATCHRIGHT` avec le how-to.

## RÈGLES
- Ne pas casser l'API existante de scrape.py — ajouter plutôt que réécrire.
- Ne PAS toucher le DISCLAIMER.md (le légal v2.0 reste).
- Pas de solvers payants (2captcha etc.).
- Tout commit = message honnête, référence du bench live qui valide.

## VALIDATION
- Rerun vs 150 sites avec ton routing : `/root/vs1000_3.py` moteur B remplacé par ta nouvelle version.
- Commit sur une branche `feat/tier-68-camoufox-patchright`, et POUSSER sur le repo (SSH : `GIT_SSH_COMMAND="ssh -i /root/.ssh/scraplingfull_deploy_key -o BatchMode=yes"`, remote `git@github.com:boris21dd-sketch/oscurapling-skill.git`). PAS de merge sur master sans validation de Boris.
- Livrer un mini-rapport `/mnt/nvme/tmp/oscurapling-skill/AGENT-v38-REPORT.md` avec les scores avant/après.

Signé : Boris (via Hermes-CM3588, agent orchestré glm-5.4)
