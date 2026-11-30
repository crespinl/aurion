# aurion-ensiie

Lire son emploi du temps AurionWeb ENSIIE plus confortablement : en ligne de
commande, dans son agenda (export `.ics`), ou via un agent IA (serveur MCP).

> Projet personnel non officiel, réalisé avec l'aide de Claude (Anthropic).
> Il rejoue les requêtes de ton navigateur avec **tes** identifiants : n'en
> abuse pas (une synchronisation toutes les quelques heures suffit).

## Installation

```bash
python -m venv .venv && source .venv/bin/activate   # Windows : .venv\Scripts\activate
pip install -e .
cp .env.example .env    # puis remplis AURION_USER et AURION_PASSWORD
```

## Premier lancement (mode debug recommandé)

```bash
aurion sync --debug
```

Le mode `--debug` enregistre chaque page dans `~/.aurion-ensiie/debug/`
(mot de passe masqué). Si quelque chose casse, c'est là qu'on regarde :

| Fichier | Étape |
|---|---|
| `01_cas_login.html` | page de connexion CAS |
| `02_after_cas.html` | retour après identifiants |
| `03_main_menu.html` | accueil Aurion (menu latéral) |
| `04_submenu_*.xml` | sous-menus dépliés à la recherche du planning |
| `05_planning.html` | page « Mon planning » |
| `06_events_*.xml` | réponse brute contenant les cours |

## Utilisation

```bash
aurion today          # cours du jour
aurion tomorrow
aurion week [--next]
aurion next           # prochain cours
aurion ics -o planning.ics   # export pour Google Agenda / Apple / Outlook
```

Ces commandes lisent le cache local ; seuls `aurion sync` et
`aurion watch check` contactent Aurion.

## Cache et dossier de données

Le cache (`planning.json`), les surveillances (`watches.json`) et les pages
de débogage vivent dans `AURION_DATA_DIR`, par défaut `~/.aurion-ensiie`.

**Utilise le même dossier partout.** Si la CLI, le serveur MCP et la tâche
cron n'ont pas la même valeur de `AURION_DATA_DIR`, chacun a son propre cache
et ses propres surveillances : un `aurion sync` ne profite alors pas au
serveur MCP, et une surveillance créée par l'agent n'est jamais vérifiée.
Le plus simple est de fixer `AURION_DATA_DIR` dans `.env`, lu par tous
(chemin absolu de préférence). Une valeur passée dans le bloc `env` de la
config MCP est prioritaire sur `.env`.

## Surveillance des changements

Pour qu'un agent soit prévenu **seulement si** l'emploi du temps change sur
une plage, sans qu'il ait à le consulter régulièrement (et donc sans
consommer de tokens) :

```bash
aurion watch add semaine next-week          # semaine prochaine (glisse chaque lundi)
aurion watch add quinzaine 14d              # les 14 prochains jours
aurion watch add partiels 2026-12-14:2026-12-18
aurion watch update partiels 2026-12-14:2026-12-19   # add refuse un nom existant
aurion watch list
aurion watch rm partiels
aurion watch check [--json] [--notify URL]  # à lancer par cron
```

L'agent peut aussi gérer ses surveillances via les outils MCP `watch_add`,
`watch_update`, `watch_list` et `watch_remove`. Le serveur MCP lui envoie à la
connexion un court mode d'emploi (quand surveiller, éviter les
chevauchements…).

Chaque passage de `aurion watch check` est consigné dans `watch_runs.json`.
L'agent sait ainsi dès la création d'une surveillance si les alertes
fonctionnent : statut `stale` si la tâche n'a jamais tourné, si son dernier
passage a échoué (le message d'erreur est indiqué) ou si elle n'a pas tourné
depuis 12 h ; `pending` si elle fonctionne mais n'a pas encore vérifié cette
surveillance ; `ok` sinon. `aurion watch list` affiche la même information.

`aurion watch check` synchronise le planning une seule fois pour toutes les
surveillances, compare chaque plage à son dernier état connu et :

- n'affiche rien et ne prévient personne si rien n'a changé ;
- sinon affiche les créneaux ajoutés (`+`), supprimés (`-`) et modifiés (`~`,
  avec le détail : salle, horaire, intervenant…) et appelle le webhook ;
- si Aurion ou le webhook est injoignable, sort en erreur **sans** enregistrer
  le nouvel état : le changement sera signalé au passage suivant.

Quelques règles :

- La référence initiale est prise dans le cache s'il couvre la plage (c'est
  ce que l'agent a vu), sinon au premier `check`, sans alerte. Changer la
  plage (`update`) conserve la référence sur la partie commune.
- Pour une plage glissante (`next-week`, `14d`), un jour qui entre dans la
  plage n'est pas un changement : seule la partie commune avec la
  vérification précédente est comparée.
- Une plage fixe entièrement passée est supprimée automatiquement.
- Plage limitée à 90 jours. Chaque `check` se connecte à Aurion : toutes les
  2 h en journée suffisent largement.

Tâche cron (`crontab -e`), muette tant que rien ne change. Le dossier de
données doit être celui du serveur MCP, sinon la tâche ne voit pas les
surveillances créées par l'agent :

```cron
0 7-21/2 * * * AURION_DATA_DIR=/chemin/absolu/vers/données /chemin/absolu/vers/venv/bin/aurion watch check
```

Tant que la tâche n'a jamais tourné, `aurion watch list` (et les outils MCP)
affichent la ligne exacte à installer, avec les bons chemins.

### Prévenir un agent OpenClaw

Active les [webhooks du Gateway OpenClaw](https://docs.openclaw.ai/automation/cron-jobs/webhooks)
(`hooks.enabled: true`, avec un `hooks.token` dédié, différent du token du
Gateway), puis dans `.env` :

```bash
AURION_NOTIFY_URL=http://127.0.0.1:18789/hooks/wake
AURION_NOTIFY_TOKEN=token_dedie_aux_hooks
AURION_NOTIFY_AGENT=main   # optionnel
```

- `/hooks/wake` (recommandé) ajoute le résumé comme événement dans la session
  principale de l'agent : le moins coûteux en tokens.
- `/hooks/agent` lance un tour d'agent isolé avec le résumé comme message.

Tout autre webhook reçoit le même JSON (`{"text": ..., "mode": "now"}`) ; pour
un autre usage, `aurion watch check --json` donne les changements détaillés.

## Serveur MCP

Outils exposés : `get_schedule`, `get_day`, `get_next_class`,
`find_free_slots`, `search_classes`, `watch_add`, `watch_list`,
`watch_remove`. Le cache est rafraîchi automatiquement s'il a plus de 6 h.

Claude Desktop (`claude_desktop_config.json`) :

```json
{
  "mcpServers": {
    "aurion-ensiie": {
      "command": "/chemin/absolu/vers/.venv/bin/aurion-mcp",
      "env": { "AURION_DATA_DIR": "/chemin/absolu/vers/.aurion-ensiie" }
    }
  }
}
```

Claude Code : `claude mcp add aurion-ensiie -- /chemin/vers/.venv/bin/aurion-mcp`

Avec une installation `pip install -e .`, le `.env` du dossier du projet est
lu quel que soit le dossier de lancement ; sinon passe `AURION_USER` /
`AURION_PASSWORD` (et `AURION_DATA_DIR`) dans le bloc `env`.

## Points à ajuster après le premier test

- **Découpage des titres** (`models.py`, `_guess_fields`) : Aurion concatène
  matière, type, salle et intervenant dans un seul titre, dans un ordre propre
  à chaque école. Regarde `06_events_*.xml` et adapte.
- **Libellé du menu** (`client.py`, `PLANNING_LABELS`) si ton menu ne s'appelle
  pas « Mon planning ».
- **Double authentification** sur le CAS : non gérée pour l'instant.
