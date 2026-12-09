# LOL Client Tool

A Windows desktop tool that connects to the League of Legends client and automates champion select, ready checks, and party coordination.

> **Note:** Third-party tools that automate client actions may violate Riot Games' Terms of Service. Use at your own risk.

---

## Download

Grab the latest release from the [Releases page](https://github.com/Naieter/LoL-Client-Automation/releases/latest):

- **`LOL_Client_Tool.exe`** — the main tool (run on every party member's PC)
- **`LOL_Relay.exe`** — the ready-up relay server (run on one PC or server, reachable by everyone in the party)

---

## Features

### Champion Select Automation
- **Auto Accept** — accepts ready checks automatically (configurable delay)
- **Auto Pick** — locks your champion from a per-role priority list (configurable delay)
- **Auto Pre-Pick** — hovers your champion during the planning phase
- **Auto Ban** — bans from your per-role ban list (configurable delay); perma-ban list always goes first regardless of role
- **Auto Runes** — imports meta rune pages and summoner spells from op.gg for your locked champion — summoner spells land on your preferred keys (Settings → Champ Select, e.g. Flash always on F)

### ARAM
ARAM has no bans and no pick turns — the client deals you a champion and the bench is the only choice. The tool handles that from a single **ARAM priority list** (Champions → ARAM tab, up to 15 champions):

- **Auto bench swap** — whenever the bench holds a champion ranked above the one in your hand, the tool swaps to it
- **Auto reroll** — rerolls only when neither your champion nor anything on the bench is on your list, so a reroll is never spent on a roll that was already fine
- **Your choice wins** — swap to a champion by hand and the tool stops swapping and rerolling for that champ select
- **Runes, spells & item set** import for ARAM (op.gg ARAM data, e.g. Flash + Ghost and the 1,400-gold start) once your champion has stayed put for a few seconds
- The **Builds tab** switches to ARAM data automatically in an ARAM lobby (op.gg has no positions there)

Both toggles live on the Dashboard under **ARAM** (Swap / Reroll).

### Build Overlay
A floating panel with the recommended **build path** for the champion loaded on the Builds tab — ranked or ARAM, whichever the tab is showing (it follows champ select).

- Toggle it with a global hotkey: **Ctrl+Z** by default (change it in Settings → Build Overlay)
- Shows start / core / boots / later items as icons (hover for names), skill max order and opener, summoner spells, keystone and rune pages
- Always on top, draggable, never takes focus from the game; remembers where you left it
- Optionally pops up on its own when the game starts, and hides itself when the game ends
- In-game it needs **Borderless** or **Windowed** mode — exclusive Fullscreen hides every overlay on Windows

### Gold Difference
Hold the scoreboard key (**Tab**) in a game and every lane row of the scoreboard gets a badge showing how much more gold one of the two lane opponents has spent on items.

- The badge sits in the empty band along the top of the row (clear of the items and trinket), its box centred on the scoreboard's middle line and its tip pointing at the bigger spender, with the gap written in it
- Its colour is how good that is for your team: green when your player has spent more, red when theirs has, grey when even, deeper the bigger the gap
- A team badge just under the kill counter does the same for the whole team
- Items are priced at their full cost (components included), times the stack count, from the items each player holds — the same items the scoreboard shows. Consumables (potions, control wards, elixirs) are left out
- It finds the scoreboard on screen the first time you hold the key (from its centre line), so it follows your HUD scale, and remembers it for that window size
- Lanes come from Riot's positions; in modes without them they're worked out like the Scouting tab's (Smite, other spells, the champion, what each player usually plays). Arena has no badges
- Read-only and click-through: it only reads the key (never swallows it), shows only while the game window is in front, and never takes focus
- Needs **Borderless** or **Windowed** mode like the other overlays

### Party Ready-Up
Coordinate queue with your party — everyone marks themselves ready in the tool and the leader's client starts the queue automatically when all tool users are ready.

- Shows a **floating overlay button** over the League client (draggable, always-on-top)
  - **Red** = not ready, **Green** = ready — click to toggle
  - Displays `READY UP [X/Y]` (tool users ready / tool users present)
  - Shows a small **ping button** when solo in a lobby or when no other party members have the tool
  - Hides automatically during a ready check, when not in a lobby, or when you switch to another app
- Ready state **auto-clears** when a match is declined or missed, or when all other tool users leave
- The overlay can be **toggled on/off** from Settings, or via a configurable keybind (any key, with optional Ctrl/Alt/Shift modifier)

### Auto-Accept Invites
Automatically accepts lobby invites from friends.

- Optionally restrict to a whitelist of specific summoners (`SummonerName#TagLine` format, comma-separated)
- Sends `"Invite auto-accepted"` in party chat after joining
- Leave the whitelist blank to accept from any friend

### Stream Deck Integration
A local REST API lets a Stream Deck (or any HTTP client) trigger actions:

| Endpoint | Action |
|---|---|
| `GET /ready-up` | Toggle your ready state |
| `GET /accept` | Accept a ready check |
| `GET /build-overlay` | Toggle the build overlay |
| `GET /status` | JSON: current phase, game mode, ready state, party counts |

Enable it in **Settings → App → Stream Deck API** by entering a port (e.g. `8778`). Set to `0` to disable. Requires restart after changing the port.

**Stream Deck setup:** add a "Website" button pointed at `http://127.0.0.1:8778/ready-up`.

### Other
- **Ping display** — live latency to Riot's regional servers, shown under the overlay button
- **Auto-update** — checks GitHub for new releases on launch and prompts to update
- **System tray** — minimizes to tray; can launch hidden at Windows startup
- **Ultimate Bravery** — rolls a random available champion during champion select
- **Scouting (beta)** — Porofessor-style lobby intel for both teams whenever the client exposes them: custom lobbies list both sides, champ select includes the enemy team unless Riot hides names for that queue, and the live game always shows all ten
- **Lane board** — once both teams are known the Scouting tab is a matchup board: one row per lane (top, jungle, mid, bot, support) with your player on the left and their opponent on the right. Each card shows the champion portrait over its splash art, a lane badge, summoner spells, rank with a tier gem, their last 10 results as green/red squares and their most-played champions with win rates. Lanes come from Riot's positions when the queue has them; otherwise they're worked out from Smite and other spells, the champion and what each player usually plays. The page is painted as one picture and swapped in whole, so it never blinks while data loads
- **Fits the window, no scrolling** — the Scouting page always fits the window it's in and picks how much to show from the room it has. A small window shows who each player is, their rank, recent form and a few key numbers; bigger windows add their top tags, then weak spots and strengths, then notes and the funny tags, and fullscreen adds stat tiles and each champion's games
- **Holds still during the game** — new player data arrives only during the loading screen. When the game clock starts the page is frozen for the rest of the game; anything that comes in later is kept out of sight until the game ends (Refresh shows it sooner)
- **Gameplay scouting** — each scouted player's last 10 Summoner's Rift games are read from the League client itself, including the minute-by-minute timelines, so the card shows how they actually play: a row of stat tiles, green or red against the norm for their role (record, KDA, deaths before 10 min, first bloods given, CS at 10 and gold at 15 against their lane opponent, kill participation, damage share, vision), then short tags grouped as Weak spots, Strengths and Notes for whatever is unusual for the roles they play. Tags include 🎁 gives first blood, 🪦 dies early, 🥩 gets solo-killed, 🧲 gank magnet, 🥊 lane bully, 🗺 which lane a jungler ganks first, 🛼 roams, 🤡 throws leads, 🧗 comes back from behind, 🏳 surrenders fast, 🍿 spectator, 💥 the carry, 🦇 plays blind, 🏗 split pusher and the player's record on the champion they're locked onto. Every tag compares the player with what's normal for their role, so one early death (normal in 70% of games) is never a story. Who they duo with is still shown, last
- **Ban suggestions** — in lobby and champ select the Scouting tab ranks the top 5 champions to ban against the scouted enemies, weighted toward players with narrow champion pools (a one-trick's champion counts far more than the same champion in a wide pool; champions they actually win on count more; already banned or locked champions are skipped). Riot hides enemy identities in ranked solo/flex champ select, so suggestions appear where the enemy roster is visible: Clash, custom and tournament-draft lobbies

---

## Client Tool Setup

1. Download **`LOL_Client_Tool.exe`** from [Releases](https://github.com/Naieter/LoL-Client-Automation/releases/latest)
2. Run it — it connects to the League client automatically when League opens
3. Go to each role tab (Top, Jungle, Mid, ADC, Support) and add your champion priorities; fill the **ARAM** tab with the champions you want off the bench, best first
4. Automations are on by default — toggle them on the **Dashboard**

### Per-Role Champion Priorities

Each role has a **Picks** list and a **Bans** list. Champions are locked/banned in order — the first available champion in your list that isn't already picked or banned wins.

### Perma-Bans

Champions in the perma-ban list are always banned first, before role-specific bans, regardless of your assigned position.

### Configuring Delays

All delays are on the **Dashboard** (the ⏱ next to each automation). Setting a delay of `0` acts immediately. The default is 3 seconds before lock/ban.

---

## Party Ready-Up Setup

The ready-up feature requires a **relay server** running on a PC or server reachable by everyone in the party. One person in the group hosts it — this can be any PC, including one of the players'.

### Step 1 — Host: Run the Relay

1. Download **`LOL_Relay.exe`** from [Releases](https://github.com/Naieter/LoL-Client-Automation/releases/latest)
2. Run it — it listens on port `8777` by default
3. The console shows your **LAN IP** and **public IP** on startup:
   ```
   LAN:    http://192.168.1.50:8777
   Public: http://203.0.113.42:8777
   ```
4. Share the appropriate URL with your party:
   - **Same network (LAN):** use the LAN IP
   - **Different networks:** use the public IP (requires port forwarding `8777` on your router)

To use a different port: `LOL_Relay.exe 9000`

### Step 2 — Everyone: Enter the Relay URL

In the client tool: **Settings → Party Ready-Up → Relay URL**, enter the URL the host gave you (e.g. `http://192.168.1.50:8777`). Make sure **Use party ready-up** is checked.

### Step 3 — Using Ready Up

1. Get into a lobby together
2. Each player clicks **READY UP** in the tool when they want to queue
3. Once all tool users are ready, the **party leader's** client starts the queue automatically
4. If someone unreadies, the queue is canceled automatically

The overlay button over the League client shows the current state and lets you toggle ready without switching windows.

---

## Settings Reference

The Settings tab's cards follow a match: lobby → champ select → in game → the app itself. Most settings save the moment you change them.

### Party Ready-Up
| Setting | Default | Description |
|---|---|---|
| Use party ready-up | On | Enable relay-based party coordination |
| Relay URL | — | URL of the relay server (e.g. `http://192.168.1.50:8777`) |
| Show the ready-up button over the League client | On | The floating ready-up button over the client |
| Toggle keybind | None | Global key (or combo) to show/hide that button |
| Reset button position | — | Move the button back to its default position |
| Neeko's friendly ready-up reminder | On | Plays after 30 s when everyone else in the party who uses the tool is ready |
| Volume | 80% | Reminder volume (🔊 plays it) |

### Auto-Accept Invites
| Setting | Default | Description |
|---|---|---|
| Accept lobby invites | Off | Auto-accept invites from friends |
| Friends only | — | Comma-separated `Name#Tag` list; blank = any friend |

### Champ Select
| Setting | Default | Description |
|---|---|---|
| Ranked 5s: auto-ban from scouting | On | In Ranked 5s, Auto Ban takes the Scouting tab's top ban suggestion first (ahead of permabans and role bans) |
| D key | Any | Spell that always goes on D when an imported pair includes it |
| F key | Any | Spell that always goes on F when an imported pair includes it (e.g. Flash on F) |

Ranked 5s shows the enemy team in champ select, so the tool scouts them and bans what those players actually play, weighted toward narrow champion pools. Enemies who already locked a champion stop counting, which keeps the second ban phase pointed at players still to pick. If enemy stats are still loading, the ban waits for them until the last seconds of the turn; with no data it falls back to your ban lists.

Summoner spell keys: applies to the automatic import on lock-in and to the Builds tab's Apply button. It only reorders the pair: it never changes which two spells are imported.

### Build Overlay
| Setting | Default | Description |
|---|---|---|
| Show the build overlay now | Off | Show/hide the build panel (same as the hotkey) |
| Toggle keybind | Ctrl+Z | Global key (or combo) to toggle the build overlay |
| Pop up automatically when the game starts | Off | Show it on game start; it hides itself when the game ends |
| Reset build overlay position | — | Move the panel back to the top-left default |

### Gold Difference
| Setting | Default | Description |
|---|---|---|
| Gold overlay on the scoreboard (on/off) | On | The in-game scoreboard badges described above; also in the tray icon's menu as **Gold overlay**, so it can be switched without opening the window |
| Scoreboard key | Tab | The key that shows it while held (match League's scoreboard key) |
| Size | Normal | Small / Normal / Large (it also scales with the game window) |
| Find the scoreboard again | — | Forgets the measured scoreboard spot; use it after changing the HUD scale. The tool measures once Tab has been held half a second, and a reading only ever replaces a smaller one, so quick taps never resize the badges |

### App
| Setting | Default | Description |
|---|---|---|
| Launch at Windows startup | Off | Start hidden in the system tray when Windows starts |
| Check for Updates | — | Looks for a newer release now |
| Stream Deck API port | 0 (off) | Local REST API port; `0` = disabled; restart to apply |

### On the Dashboard (not the Settings tab)

#### ARAM
| Setting | Default | Description |
|---|---|---|
| Swap | On | Swap with a higher-priority champion on the bench |
| Reroll | On | Reroll when nothing on your ARAM list is in hand or on the bench |

#### Timings
| Setting | Default | Description |
|---|---|---|
| Accept delay | 0s | Wait before accepting a ready check |
| Pre-pick delay | 0.5s | Wait into champ select before hovering pre-pick |
| Pick delay | 3s | Wait after your pick turn starts before locking in |
| Ban delay | 3s | Wait after your ban turn starts before banning |

---

## Config & Log Locations

| File | Path |
|---|---|
| Config | `%LOCALAPPDATA%\LOL_Client_TOOL\config.json` |
| Log | `%LOCALAPPDATA%\LOL_Client_TOOL\lol_tool.log` |

---

## Building From Source

### Requirements
- Windows 10/11
- Python 3.8+

### Install dependencies
```
pip install -r requirements.txt
```

### Run from source
```
python lol_tool.py
```
Or use `run.bat` / `run.ps1` / `launch.vbs` (installs deps automatically).

### Build the exe
```
python build_exe.py
```
Outputs `LOL_Client_Tool.exe` to your Desktop.

### Build the relay exe
```
python build_relay.py
```

### Run tests
```
python -m pytest test_lol_tool.py -v
```

---

## How It Works

The tool polls for the League client process using `psutil`, reads the LCU port and auth token from `LeagueClientUx.exe`'s command-line arguments, and connects to the local HTTPS API at `127.0.0.1:{port}`. Champion, spell and item icons come from Riot's DDragon CDN on first use and are cached locally.

ARAM is detected from the champ-select session (`benchEnabled`) and the gameflow queue (`gameMode: ARAM`). Bench swaps use `POST /lol-champ-select/v1/session/bench/swap/{championId}`, rerolls `POST /lol-champ-select/v1/session/my-selection/reroll`. Build data (ranked and ARAM) comes from op.gg's public MCP endpoint. Every op.gg lookup that fails (no connection, timeout, HTTP error, malformed reply) is retried once 15 seconds later before giving up.

The ready-up relay is a small in-memory HTTP server. Clients post opaque hashes of summoner IDs — the relay never sees names or IDs. Presence entries expire after 20 seconds if a client stops heartbeating (e.g. tool closed).

All LCU communication is local. Relay traffic stays within your party's network.

---

## License

Licensed for **educational or personal, non-commercial use only**. See [LICENSE](LICENSE) for the full terms.
