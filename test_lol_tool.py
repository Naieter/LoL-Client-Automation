"""
Tests for lol_tool.py  –  runs without a League client or display.
Covers: config I/O, DDragon lookup, AutoEngine._best() pick logic,
        role resolution, ban-list filtering, ARAM bench-swap/reroll decisions,
        op.gg game modes + ARAM payload parsing, build-overlay helpers.
"""

import sys, os, json, tempfile, threading, time, unittest, types
from pathlib import Path
from unittest.mock import MagicMock, patch

# ── Stub tkinter and all submodules (no display available in sandbox) ────────
def _make_tk_module(name):
    m = types.ModuleType(name)
    # Any attribute lookup returns a MagicMock (module-level __getattr__, 1 arg)
    m.__getattr__ = lambda attr: MagicMock()
    return m

_tk_stub  = _make_tk_module("tkinter")
_ttk_stub = _make_tk_module("tkinter.ttk")
_st_stub  = _make_tk_module("tkinter.scrolledtext")

# Explicit widget classes so `from tkinter import X` and `tk.X(...)` both work
for _name in ("Tk","Frame","Label","Button","Checkbutton","Listbox",
              "Entry","Spinbox","BooleanVar","IntVar","StringVar","Widget"):
    setattr(_tk_stub, _name, MagicMock)

# ttk widgets
for _name in ("Style","Notebook","Frame","Label"):
    setattr(_ttk_stub, _name, MagicMock)

# scrolledtext.ScrolledText
_st_stub.ScrolledText = MagicMock

# tkinter.font (Font used for text measuring in the Scouting tab)
_font_stub = _make_tk_module("tkinter.font")
_font_stub.Font = MagicMock

# Make `from tkinter import ttk, scrolledtext` work
_tk_stub.ttk         = _ttk_stub
_tk_stub.scrolledtext = _st_stub
_tk_stub.font        = _font_stub

sys.modules["tkinter"]             = _tk_stub
sys.modules["tkinter.ttk"]         = _ttk_stub
sys.modules["tkinter.scrolledtext"] = _st_stub
sys.modules["tkinter.font"]        = _font_stub

# ── Stub psutil (no League client in CI) ─────────────────────────────────────
_psutil = types.ModuleType("psutil")
_psutil.process_iter  = lambda *a, **kw: iter([])
_psutil.NoSuchProcess = type("NoSuchProcess", (Exception,), {})
_psutil.AccessDenied  = type("AccessDenied",  (Exception,), {})
sys.modules["psutil"] = _psutil

# Redirect config to a temp dir so tests never touch AppData
_tmp = tempfile.mkdtemp()
import importlib

sys.path.insert(0, str(Path(__file__).parent))

# Patch CONFIG paths before import
import lol_tool
lol_tool.CONFIG_DIR  = Path(_tmp)
lol_tool.CONFIG_FILE = Path(_tmp) / "config.json"


# ═══════════════════════════════════════════════════════════════════════════════
class TestConfig(unittest.TestCase):

    def setUp(self):
        # Clean slate each test
        cf = lol_tool.CONFIG_FILE
        if cf.exists():
            cf.unlink()

    def test_load_returns_defaults_when_no_file(self):
        cfg = lol_tool.load_config()
        # default-on since v1.5.2
        self.assertTrue(cfg["autoAccept"])
        self.assertTrue(cfg["autoPick"])
        self.assertIn("top",     cfg["roleChampions"])
        self.assertIn("utility", cfg["roleChampions"])
        for role in lol_tool.ROLES:
            self.assertIn("picks", cfg["roleChampions"][role])
            self.assertIn("bans",  cfg["roleChampions"][role])

    def test_save_and_reload(self):
        cfg = lol_tool.load_config()
        cfg["autoAccept"] = True
        cfg["roleChampions"]["top"]["picks"] = [266, 114]
        lol_tool.save_config(cfg)

        reloaded = lol_tool.load_config()
        self.assertTrue(reloaded["autoAccept"])
        self.assertEqual(reloaded["roleChampions"]["top"]["picks"], [266, 114])

    def test_missing_keys_backfilled_on_load(self):
        # Write a config that's missing some keys
        lol_tool.CONFIG_FILE.write_text(json.dumps({"autoAccept": True}))
        cfg = lol_tool.load_config()
        self.assertTrue(cfg["autoAccept"])
        self.assertIn("pickDelay", cfg)
        self.assertIn("roleChampions", cfg)

    def test_missing_role_backfilled(self):
        partial = lol_tool.DEFAULT_CONFIG.copy()
        partial["roleChampions"] = {"top": {"picks": [1], "bans": []}}
        lol_tool.CONFIG_FILE.write_text(json.dumps(partial))
        cfg = lol_tool.load_config()
        for role in lol_tool.ROLES:
            self.assertIn(role, cfg["roleChampions"])


# ═══════════════════════════════════════════════════════════════════════════════
class TestDDragon(unittest.TestCase):

    def setUp(self):
        self.dd = lol_tool.DDragon()
        # Inject a fake champion map without hitting the network
        self.dd._id_to_name = {
            1:   "Annie",
            266: "Aatrox",
            22:  "Ashe",
            64:  "Lee Sin",
            267: "Nami",
        }
        self.dd._name_to_id = {v.lower(): k for k, v in self.dd._id_to_name.items()}

    def test_name_by_id(self):
        self.assertEqual(self.dd.name(1),   "Annie")
        self.assertEqual(self.dd.name(266), "Aatrox")

    def test_unknown_id_returns_string(self):
        self.assertEqual(self.dd.name(99999), "99999")

    def test_find_id_case_insensitive(self):
        self.assertEqual(self.dd.find_id("annie"),  1)
        self.assertEqual(self.dd.find_id("ANNIE"),  1)
        self.assertEqual(self.dd.find_id("Annie"),  1)
        self.assertEqual(self.dd.find_id("lee sin"), 64)

    def test_find_id_unknown(self):
        self.assertIsNone(self.dd.find_id("Shrek"))

    def test_all_display_names_sorted(self):
        names = self.dd.all_display_names()
        self.assertEqual(names, sorted(names))

    def test_find_id_strips_whitespace(self):
        self.assertEqual(self.dd.find_id("  ashe  "), 22)


# ═══════════════════════════════════════════════════════════════════════════════
class TestAutoEngineBest(unittest.TestCase):
    """Unit tests for AutoEngine._best() — the core pick/ban selector."""

    _best = staticmethod(lol_tool.AutoEngine._best)

    def test_picks_first_available(self):
        result = self._best([1, 2, 3], unavailable=set(), playable={1, 2, 3})
        self.assertEqual(result, 1)

    def test_skips_banned_champion(self):
        result = self._best([1, 2, 3], unavailable={1}, playable={1, 2, 3})
        self.assertEqual(result, 2)

    def test_skips_taken_and_banned(self):
        result = self._best([1, 2, 3], unavailable={1, 2}, playable={1, 2, 3})
        self.assertEqual(result, 3)

    def test_returns_none_when_all_unavailable(self):
        result = self._best([1, 2, 3], unavailable={1, 2, 3}, playable={1, 2, 3})
        self.assertIsNone(result)

    def test_skips_unowned_champion(self):
        # Champion 1 is available but not owned; 2 is owned
        result = self._best([1, 2, 3], unavailable=set(), playable={2, 3})
        self.assertEqual(result, 2)

    def test_empty_priority_list(self):
        result = self._best([], unavailable=set(), playable={1, 2, 3})
        self.assertIsNone(result)

    def test_all_unowned(self):
        result = self._best([1, 2, 3], unavailable=set(), playable=set())
        self.assertIsNone(result)

    def test_priority_order_respected(self):
        # 3 > 2 > 1 in the list but 1 is highest priority and available
        result = self._best([10, 20, 30], unavailable={10, 20}, playable={10, 20, 30})
        self.assertEqual(result, 30)

    def test_ban_allows_all_champion_ids(self):
        # For bans, playable is set(range(1_000_000))
        big = set(range(1_000_000))
        result = self._best([500, 600], unavailable={500}, playable=big)
        self.assertEqual(result, 600)


# ═══════════════════════════════════════════════════════════════════════════════
class TestRoleResolution(unittest.TestCase):
    """Test that the engine resolves the correct role champion list."""

    def _make_engine(self, cfg):
        lcu = MagicMock()
        engine = lol_tool.AutoEngine(lcu, lambda: cfg, lambda msg: None)
        return engine

    def test_known_role_resolves_correctly(self):
        cfg = lol_tool.load_config()
        cfg["roleChampions"]["jungle"]["picks"] = [64, 107]
        engine = self._make_engine(cfg)

        # Simulate the role lookup logic from _handle_champ_select
        assigned_role = "jungle"
        role_key  = assigned_role if assigned_role in lol_tool.ROLES else "top"
        role_cfg  = cfg["roleChampions"].get(role_key, {})
        pick_prio = [int(c) for c in role_cfg.get("picks", [])]

        self.assertEqual(pick_prio, [64, 107])

    def test_unknown_role_falls_back_to_top(self):
        cfg = lol_tool.load_config()
        cfg["roleChampions"]["top"]["picks"] = [266]

        assigned_role = "unknown_garbage"
        role_key = assigned_role if assigned_role in lol_tool.ROLES else "top"
        self.assertEqual(role_key, "top")

    def test_empty_assigned_position_falls_back_to_top(self):
        assigned_role = ""
        role_key = assigned_role if assigned_role in lol_tool.ROLES else "top"
        self.assertEqual(role_key, "top")

    def test_all_five_roles_are_valid(self):
        for role in ["top", "jungle", "middle", "bottom", "utility"]:
            role_key = role if role in lol_tool.ROLES else "top"
            self.assertEqual(role_key, role)

    def test_ban_skips_ally_intents(self):
        """Ban list should not ban a champion a teammate intends to pick."""
        ban_list       = [266, 114, 64]
        ally_intents   = {266}          # teammate wants Aatrox
        bans_so_far    = set()
        unavail_ban    = bans_so_far | ally_intents
        big_playable   = set(range(1_000_000))

        result = lol_tool.AutoEngine._best(ban_list, unavail_ban, big_playable)
        self.assertEqual(result, 114)   # skips 266 (ally intent), picks 114

    def test_pick_skips_ally_locked_champion(self):
        pick_list    = [22, 51, 202]
        ally_picked  = {22}            # teammate already locked Ashe
        bans         = set()
        enemy_picked = set()
        unavail_pick = bans | ally_picked | enemy_picked
        owned        = {22, 51, 202}

        result = lol_tool.AutoEngine._best(pick_list, unavail_pick, owned)
        self.assertEqual(result, 51)

    def test_pick_skips_enemy_locked_champion(self):
        pick_list    = [22, 51, 202]
        enemy_picked = {22, 51}
        unavail      = enemy_picked
        owned        = {22, 51, 202}

        result = lol_tool.AutoEngine._best(pick_list, unavail, owned)
        self.assertEqual(result, 202)


# ═══════════════════════════════════════════════════════════════════════════════
class TestRoleLabels(unittest.TestCase):

    def test_all_roles_have_labels(self):
        for role in lol_tool.ROLES:
            self.assertIn(role, lol_tool.ROLE_LABEL)

    def test_label_values(self):
        self.assertEqual(lol_tool.ROLE_LABEL["top"],     "Top")
        self.assertEqual(lol_tool.ROLE_LABEL["jungle"],  "Jungle")
        self.assertEqual(lol_tool.ROLE_LABEL["middle"],  "Mid")
        self.assertEqual(lol_tool.ROLE_LABEL["bottom"],  "ADC")
        self.assertEqual(lol_tool.ROLE_LABEL["utility"], "Support")


# ═══════════════════════════════════════════════════════════════════════════════
class TestLCULockfileParsing(unittest.TestCase):
    """Test lockfile parsing without needing an actual League process."""

    def test_lockfile_parse_format(self):
        # lockfile: name:pid:port:password:protocol
        lockfile_content = "LeagueClient:12345:50123:abc-token-xyz:https"
        parts    = lockfile_content.strip().split(":")
        port     = parts[2]
        password = parts[3]
        self.assertEqual(port,     "50123")
        self.assertEqual(password, "abc-token-xyz")
        base_url = f"https://127.0.0.1:{port}"
        self.assertEqual(base_url, "https://127.0.0.1:50123")



# ═══════════════════════════════════════════════════════════════════════════════
class TestAram(unittest.TestCase):
    """ARAM bench-swap / reroll decisions and config — pure, no client."""

    swap   = staticmethod(lol_tool.AutoEngine._aram_swap_target)
    reroll = staticmethod(lol_tool.AutoEngine._aram_should_reroll)
    bench  = staticmethod(lol_tool.AutoEngine._aram_bench_ids)

    def setUp(self):
        cf = lol_tool.CONFIG_FILE
        if cf.exists():
            cf.unlink()

    # ── config ──
    def test_defaults_have_aram_list_and_toggles(self):
        cfg = lol_tool.load_config()
        self.assertIn(lol_tool.ARAM_ROLE, cfg["roleChampions"])
        self.assertEqual(cfg["roleChampions"][lol_tool.ARAM_ROLE]["picks"], [])
        self.assertTrue(cfg["autoAramSwap"])
        self.assertTrue(cfg["autoAramReroll"])

    def test_old_config_gets_aram_list_backfilled(self):
        old = {"autoAccept": True,
               "roleChampions": {r: {"picks": [], "bans": []} for r in lol_tool.ROLES}}
        lol_tool.CONFIG_FILE.write_text(json.dumps(old))
        cfg = lol_tool.load_config()
        self.assertEqual(cfg["roleChampions"][lol_tool.ARAM_ROLE], {"picks": [], "bans": []})
        self.assertTrue(cfg["autoAramSwap"])          # new toggles default on

    def test_aram_is_not_a_draft_role(self):
        # The draft pick/ban code iterates ROLES; ARAM must stay out of it.
        self.assertNotIn(lol_tool.ARAM_ROLE, lol_tool.ROLES)
        self.assertEqual(lol_tool.ROLE_LABEL[lol_tool.ARAM_ROLE], "ARAM")
        self.assertEqual(lol_tool.ROLE_SPELLS[lol_tool.ARAM_ROLE][0], 4)   # Flash

    # ── bench swap ──
    def test_swaps_to_higher_priority_bench_champion(self):
        self.assertEqual(self.swap([1, 2, 3], current=3, bench=[9, 2]), 2)

    def test_no_swap_when_current_outranks_bench(self):
        self.assertIsNone(self.swap([1, 2, 3], current=1, bench=[2, 3]))

    def test_no_swap_when_bench_has_nothing_listed(self):
        self.assertIsNone(self.swap([1, 2], current=5, bench=[7, 8]))

    def test_unlisted_current_swaps_to_any_listed_bench_champion(self):
        self.assertEqual(self.swap([4, 5], current=99, bench=[5]), 5)

    def test_picks_the_best_of_several_bench_options(self):
        self.assertEqual(self.swap([1, 2, 3, 4], current=4, bench=[3, 2]), 2)

    def test_empty_priority_never_swaps(self):
        self.assertIsNone(self.swap([], current=1, bench=[2, 3]))

    def test_swap_tolerates_string_ids(self):
        self.assertEqual(self.swap(["10", "20"], current="20", bench=["10"]), 10)

    # ── reroll ──
    def test_reroll_only_when_nothing_listed_in_hand_or_on_bench(self):
        self.assertTrue(self.reroll([1, 2], current=5, bench=[7], rerolls_remaining=1))
        self.assertFalse(self.reroll([1, 2], current=1, bench=[7], rerolls_remaining=1))
        self.assertFalse(self.reroll([1, 2], current=5, bench=[2], rerolls_remaining=1))

    def test_no_reroll_without_rerolls_list_or_permission(self):
        self.assertFalse(self.reroll([1], current=5, bench=[], rerolls_remaining=0))
        self.assertFalse(self.reroll([],  current=5, bench=[], rerolls_remaining=2))
        self.assertFalse(self.reroll([1], current=5, bench=[], rerolls_remaining=2,
                                     allow=False))
        self.assertFalse(self.reroll([1], current=5, bench=[], rerolls_remaining=None))

    # ── bench parsing ──
    def test_bench_ids_from_both_lcu_shapes(self):
        self.assertEqual(self.bench({"benchChampions": [{"championId": 12},
                                                        {"championId": 0}]}), [12])
        self.assertEqual(self.bench({"benchChampionIds": [3, "4", None]}), [3, 4])
        self.assertEqual(self.bench({"benchEnabled": True}), [])
        self.assertEqual(self.bench({}), [])


# ═══════════════════════════════════════════════════════════════════════════════
# A real op.gg MCP ARAM payload (Jinx, captured 2026-10-18) — the parser must
# pull item ids, names, spells and skills out of it unchanged.
_OPGG_ARAM_SAMPLE = """class LolGetChampionAnalysis: data
class Data: summary,core_items,boots,starter_items,fourth_items,fifth_items,summoner_spells,runes,skills,skill_masteries,counters_meta
class Summary: average_stats
class AverageStats: win_rate,pick_rate
class CoreItems: ids,ids_names
class FifthItem: ids_names
class SummonerSpells: ids
class Runes: primary_page_name,primary_rune_names,secondary_page_name,secondary_rune_names
class Skills: order
class CountersMeta: message

LolGetChampionAnalysis(Data(Summary(AverageStats(0.53,0.13)),CoreItems([3032,3085,3031],["Yun Tal Wildarrows","Runaan's Hurricane","Infinity Edge"]),CoreItems([3006],["Berserker's Greaves"]),CoreItems([1038,2003,2003],["B. F. Sword","Health Potion","Health Potion"]),[CoreItems([3036],["Lord Dominik's Regards"]),CoreItems([3031],["Infinity Edge"]),CoreItems([3072],["Bloodthirster"])],[FifthItem(["Bloodthirster"]),FifthItem(["Blade of The Ruined King"]),FifthItem(["Infinity Edge"])],SummonerSpells([4,6]),Runes("Precision",["Lethal Tempo","Presence of Mind","Legend: Bloodline","Coup de Grace"],"Domination",["Treasure Hunter","Taste of Blood"]),Skills(["Q","W","E","Q","Q","R","Q","W","Q","W","R","W","W","E","E"]),SummonerSpells(["Q","W","E"]),CountersMeta("Insufficient matchup sample. See data.summary.positions[].counters[] for raw matchup data (smaller sample).")))
"""


class TestOpggModes(unittest.TestCase):

    def test_lcu_game_mode_maps_to_opgg_mode(self):
        self.assertEqual(lol_tool._opgg_mode("ARAM"), "aram")
        self.assertEqual(lol_tool._opgg_mode("aram"), "aram")
        self.assertEqual(lol_tool._opgg_mode("CLASSIC"), "ranked")
        self.assertEqual(lol_tool._opgg_mode("PRACTICETOOL"), "ranked")
        self.assertEqual(lol_tool._opgg_mode("URF"), "urf")
        self.assertEqual(lol_tool._opgg_mode("NEXUSBLITZ"), "nexus_blitz")
        self.assertEqual(lol_tool._opgg_mode(""), "ranked")
        self.assertEqual(lol_tool._opgg_mode(None), "ranked")

    def test_aram_payload_parses_items_spells_and_skills(self):
        rec = lol_tool._parse_opgg_record(_OPGG_ARAM_SAMPLE)
        self.assertIsNotNone(rec)
        d = rec["data"]
        self.assertEqual(d["core_items"]["ids"], [3032, 3085, 3031])
        self.assertEqual(d["core_items"]["ids_names"][0], "Yun Tal Wildarrows")
        self.assertEqual(d["boots"]["ids_names"], ["Berserker's Greaves"])
        self.assertEqual(d["starter_items"]["ids"], [1038, 2003, 2003])
        self.assertEqual(d["summoner_spells"]["ids"], [4, 6])          # Flash + Ghost
        self.assertEqual(d["fourth_items"][0]["ids"], [3036])
        self.assertEqual(d["skills"]["order"][:3], ["Q", "W", "E"])
        self.assertEqual(d["runes"]["primary_rune_names"][0], "Lethal Tempo")
        self.assertAlmostEqual(d["summary"]["average_stats"]["win_rate"], 0.53)


# ═══════════════════════════════════════════════════════════════════════════════
class TestBuildOverlayHelpers(unittest.TestCase):

    def setUp(self):
        cf = lol_tool.CONFIG_FILE
        if cf.exists():
            cf.unlink()

    def test_default_build_overlay_hotkey_is_ctrl_z(self):
        cfg = lol_tool.load_config()
        self.assertEqual(cfg["buildOverlayKey"], "Ctrl+Z")
        self.assertEqual(lol_tool._overlay_parse_combo("Ctrl+Z"), ([0x11], 0x5A))
        self.assertEqual(lol_tool._overlay_combo_label("Ctrl+Z"), "Ctrl+Z")
        self.assertIsNone(cfg["buildOverlayX"])
        self.assertFalse(cfg["buildOverlayAutoShow"])

    def test_old_config_gets_ctrl_z_default(self):
        lol_tool.CONFIG_FILE.write_text(json.dumps({"autoAccept": True}))
        cfg = lol_tool.load_config()
        self.assertEqual(cfg["buildOverlayKey"], "Ctrl+Z")

    def test_summary_lines_cover_every_section_in_order(self):
        data = {
            "champion": "Jinx", "position": "aram",
            "starter": ["B. F. Sword", "Health Potion"],
            "core": ["Yun Tal Wildarrows", "Runaan's Hurricane"],
            "boots": ["Berserker's Greaves"],
            "situational": ["Lord Dominik's Regards"],
            "skill_order": ["Q", "W", "E", "Q"], "max_order": ["Q", "W", "E"],
            "spells": ["Flash", "Ghost"],
            "rune_primary_page": "Precision", "rune_primary": ["Lethal Tempo", "Presence of Mind"],
            "rune_secondary_page": "Domination", "rune_secondary": ["Treasure Hunter"],
        }
        rows = lol_tool._build_summary_lines(data)
        self.assertEqual([r[0] for r in rows],
                         ["Start", "Core", "Boots", "Later", "Skills", "Spells", "Runes"])
        text = dict(rows)
        self.assertEqual(text["Core"], "Yun Tal Wildarrows › Runaan's Hurricane")
        self.assertIn("Q › W › E", text["Skills"])
        self.assertIn("start Q W E", text["Skills"])
        self.assertEqual(text["Spells"], "Flash + Ghost")
        self.assertEqual(text["Runes"], "Lethal Tempo  ·  Precision + Domination")

    def test_summary_lines_empty_for_missing_or_error(self):
        self.assertEqual(lol_tool._build_summary_lines(None), [])
        self.assertEqual(lol_tool._build_summary_lines({"error": "nope"}), [])
        self.assertEqual(lol_tool._build_summary_lines({"champion": "Lux"}), [])

    def test_overlay_pairs_items_with_ids(self):
        data = {"core": ["A", "B", "C"], "core_ids": [1, 0]}
        self.assertEqual(lol_tool.BuildOverlay._pairs(data, "core"),
                         [(1, "A"), (0, "B"), (0, "C")])
        self.assertEqual(lol_tool.BuildOverlay._pairs({}, "boots"), [])



# ═══════════════════════════════════════════════════════════════════════════════
class _FakeResp:
    def __init__(self, code, body=None):
        self.status_code, self._body = code, body
    def json(self):
        return self._body


class _ScoutHost:
    """Just enough of App for the roster builders: an LCU stub keyed by path,
    the real resolver methods, and a champion namer."""
    _scout_member_identity    = staticmethod(lol_tool.App._scout_member_identity)
    _scout_resolve_summoner   = lol_tool.App._scout_resolve_summoner
    _scout_resolve_puuid      = lol_tool.App._scout_resolve_puuid
    _scout_my_summoner_id     = lol_tool.App._scout_my_summoner_id
    _scout_lobby_roster       = lol_tool.App._scout_lobby_roster
    _scout_champselect_roster = lol_tool.App._scout_champselect_roster
    _scout_roster_from_session = lol_tool.App._scout_roster_from_session

    def __init__(self, routes):
        self._routes = routes
        self._lcu = MagicMock()
        self._lcu.get.side_effect = lambda ep: _FakeResp(
            200, routes[ep]) if ep in routes else _FakeResp(404)

    def _scout_champ_name(self, cid):
        return f"Champ{cid}" if cid else None


class TestScoutingBothTeams(unittest.TestCase):

    def test_champ_select_scouts_their_team_when_names_are_exposed(self):
        host = _ScoutHost({
            "/lol-champ-select/v1/session": {
                "myTeam": [{"summonerId": 1, "championId": 22}],
                "theirTeam": [{"summonerId": 2, "championId": 51},
                              {"summonerId": 0, "puuid": "abc-123", "championId": 0},
                              {"summonerId": 0, "puuid": "", "championId": 0}],
            },
            "/lol-summoner/v1/summoners/1": {"gameName": "Me", "tagLine": "NA1"},
            "/lol-summoner/v1/summoners/2": {"gameName": "Foe", "tagLine": "EUW"},
            "/lol-summoner/v2/summoners/puuid/abc-123": {"gameName": "Foe2", "tagLine": "NA1"},
        })
        roster = host._scout_champselect_roster()
        self.assertEqual([(p["name"], p["ally"], p.get("champ")) for p in roster],
                         [("Me", True, "Champ22"), ("Foe", False, "Champ51"),
                          ("Foe2", False, None)])

    def test_champ_select_hidden_enemies_yield_allies_only(self):
        host = _ScoutHost({
            "/lol-champ-select/v1/session": {
                "myTeam": [{"summonerId": 1, "championPickIntent": 7}],
                "theirTeam": [{"summonerId": 0, "puuid": "", "championId": 0}] * 5,
            },
            "/lol-summoner/v1/summoners/1": {"gameName": "Me", "tagLine": "NA1"},
        })
        roster = host._scout_champselect_roster()
        self.assertEqual([(p["name"], p["ally"]) for p in roster], [("Me", True)])

    def test_custom_lobby_scouts_both_sides_relative_to_me(self):
        host = _ScoutHost({
            "/lol-lobby/v2/lobby": {
                "members": [{"summonerId": 1, "gameName": "Me", "tagLine": "NA1"}],
                "gameConfig": {
                    "customTeam100": [{"summonerId": 9, "gameName": "Foe", "tagLine": "NA1"}],
                    "customTeam200": [{"summonerId": 1, "gameName": "Me", "tagLine": "NA1"},
                                      {"summonerId": 3, "gameName": "Pal", "tagLine": "NA1"}],
                },
            },
            "/lol-summoner/v1/current-summoner": {"summonerId": 1},
        })
        roster = host._scout_lobby_roster()
        self.assertEqual(sorted((p["name"], p["ally"]) for p in roster),
                         [("Foe", False), ("Me", True), ("Pal", True)])

    def test_normal_lobby_is_allies_only_without_duplicates(self):
        host = _ScoutHost({
            "/lol-lobby/v2/lobby": {
                "members": [{"summonerId": 1, "gameName": "Me", "tagLine": "NA1"},
                            {"summonerId": 2, "gameName": "Pal", "tagLine": "NA1"}],
                "gameConfig": {"customTeam100": [], "customTeam200": []},
            },
        })
        roster = host._scout_lobby_roster()
        self.assertEqual([(p["name"], p["ally"]) for p in roster],
                         [("Me", True), ("Pal", True)])


# ═══════════════════════════════════════════════════════════════════════════════
class _HttpResp:
    def __init__(self, body=None, status=200):
        self._body, self.status = body, status
    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")
    def json(self):
        return self._body


def _ok(text="payload"):
    return _HttpResp({"result": {"content": [{"text": text}]}})


class TestOpggRetry(unittest.TestCase):
    """Every op.gg lookup retries once, 15 s after a failure."""

    def _run(self, replies, **kw):
        """Run _opgg_post against a scripted list of replies/exceptions.
        Returns (result_or_exception, post_calls, sleeps)."""
        calls, sleeps = [], []
        it = iter(replies)

        def fake_post(url, **k):
            calls.append(url)
            r = next(it)
            if isinstance(r, Exception):
                raise r
            return r

        real_post, real_sleep = lol_tool.requests.post, lol_tool.time.sleep
        lol_tool.requests.post = fake_post
        lol_tool.time.sleep = sleeps.append
        try:
            try:
                out = lol_tool._opgg_post({"x": 1}, 5, **kw)
            except Exception as e:
                out = e
        finally:
            lol_tool.requests.post, lol_tool.time.sleep = real_post, real_sleep
        return out, calls, sleeps

    def test_delay_is_fifteen_seconds(self):
        self.assertEqual(lol_tool.OPGG_RETRY_DELAY, 15)

    def test_success_first_try_does_not_wait_or_retry(self):
        out, calls, sleeps = self._run([_ok("hi")])
        self.assertEqual((out, len(calls), sleeps), ("hi", 1, []))

    def test_connection_error_retries_once_after_15s(self):
        out, calls, sleeps = self._run([ConnectionError("down"), _ok("later")])
        self.assertEqual(out, "later")
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [15])

    def test_http_error_then_success(self):
        out, calls, sleeps = self._run([_HttpResp(status=503), _ok("fine")])
        self.assertEqual((out, len(calls), sleeps), ("fine", 2, [15]))

    def test_malformed_reply_is_retried(self):
        out, calls, sleeps = self._run([_HttpResp({"result": {}}), _ok("fine")])
        self.assertEqual((out, len(calls), sleeps), ("fine", 2, [15]))

    def test_second_failure_propagates_after_exactly_one_retry(self):
        out, calls, sleeps = self._run([TimeoutError("a"), TimeoutError("b"), _ok()])
        self.assertIsInstance(out, TimeoutError)
        self.assertEqual(str(out), "b")
        self.assertEqual((len(calls), sleeps), (2, [15]))     # never a third try

    def test_validation_error_is_not_retried(self):
        bad = _HttpResp({"error": {"code": -32600, "message": "position required"}})
        out, calls, sleeps = self._run([bad, _ok()])
        self.assertIsInstance(out, lol_tool._OpggError)
        self.assertEqual((len(calls), sleeps), (1, []))

    def test_other_rpc_error_is_retried(self):
        flaky = _HttpResp({"error": {"code": -32000, "message": "busy"}})
        out, calls, sleeps = self._run([flaky, _ok("ok")])
        self.assertEqual((out, len(calls), sleeps), ("ok", 2, [15]))

    def test_on_retry_callback_runs_before_the_wait(self):
        seen = []
        out, calls, sleeps = self._run([OSError("net"), _ok("ok")],
                                       on_retry=lambda e: seen.append(str(e)))
        self.assertEqual((out, seen, sleeps), ("ok", ["net"], [15]))

    def test_broken_callback_does_not_break_the_retry(self):
        def boom(_e):
            raise ValueError("ui gone")
        out, _calls, sleeps = self._run([OSError("net"), _ok("ok")], on_retry=boom)
        self.assertEqual((out, sleeps), ("ok", [15]))

    def test_no_op_gg_call_bypasses_the_helper(self):
        import re
        src = Path(lol_tool.__file__).read_text(encoding="utf-8")
        direct = [m.start() for m in re.finditer(r"requests\.post\(", src)]
        # the only op.gg POST left is the one inside _opgg_post (the other is
        # the ready-up relay)
        lines = [src[:i].count("\n") + 1 for i in direct]
        urls = [src.splitlines()[ln - 1] + src.splitlines()[ln] for ln in lines]
        self.assertEqual(sum("op.gg" in u or "OPGG_URL" in u for u in urls), 1, urls)


# ═══════════════════════════════════════════════════════════════════════════════
def _enemy(name, pool=None, games=None, pool_games=None):
    """(roster entry, cache entry) for one enemy. pool = [(champ, play, win)],
    games = [(champ, result, qtype)]."""
    pool = pool or []
    games = games or []
    prof = {}
    if pool:
        prof["pool"] = [{"id": 0, "name": c, "play": g, "win": w, "lose": g - w}
                        for c, g, w in pool]
        prof["pool_games"] = pool_games or sum(g for _, g, _ in pool)
    return ({"name": name, "tag": "NA1", "ally": False, "bot": False},
            {"prof": prof,
             "games": [{"champ": c, "result": r, "qtype": q, "gid": f"{name}{i}"}
                       for i, (c, r, q) in enumerate(games)],
             "ok": True})


def _scene(*enemies, allies=()):
    roster, cache = [], {}
    for r, c in enemies:
        roster.append(r)
        cache[(r["name"], r["tag"])] = c
    for r, c in allies:
        r = dict(r, ally=True)
        roster.append(r)
        cache[(r["name"], r["tag"])] = c
    return roster, cache


class TestBanSuggestions(unittest.TestCase):
    bans = staticmethod(lol_tool.App._scout_ban_suggestions)

    def test_one_trick_outranks_a_wide_pool_with_same_games(self):
        # Both played Zed 10 times at 60 % — but Foe has nothing else.
        roster, cache = _scene(
            _enemy("Foe", pool=[("Zed", 10, 6)]),
            _enemy("Wide", pool=[("Zed", 10, 6), ("Ahri", 10, 6), ("Lux", 10, 6),
                                 ("Jinx", 10, 6), ("Vi", 10, 6)]),
        )
        out = self.bans(roster, cache, n=5)
        zed = next(e for e in out if e["champ"] == "Zed")
        foe  = next(p for p in zed["players"] if p["name"] == "Foe")
        wide = next(p for p in zed["players"] if p["name"] == "Wide")
        self.assertGreater(foe["share"], wide["share"])
        self.assertTrue(foe["narrow"])
        self.assertFalse(wide["narrow"])
        self.assertIn("one-trick", zed["why"])
        # Foe's contribution alone must beat Wide's whole pool entries
        wide_only = self.bans(roster[1:], cache, n=1)[0]["score"]
        foe_only  = self.bans(roster[:1], cache, n=1)[0]["score"]
        self.assertGreater(foe_only, wide_only * 2)

    def test_winning_champion_scores_above_losing_one(self):
        roster, cache = _scene(_enemy("Foe", pool=[("Zed", 20, 14), ("Yasuo", 20, 6)]))
        out = self.bans(roster, cache)
        self.assertEqual([e["champ"] for e in out], ["Zed", "Yasuo"])

    def test_scores_add_across_enemies_sharing_a_champion(self):
        roster, cache = _scene(
            _enemy("A", pool=[("Zed", 10, 5), ("Ahri", 10, 5)]),
            _enemy("B", pool=[("Zed", 10, 5), ("Lux", 10, 5)]),
        )
        out = self.bans(roster, cache)
        self.assertEqual(out[0]["champ"], "Zed")
        self.assertEqual(sorted(p["name"] for p in out[0]["players"]), ["A", "B"])
        self.assertIn("A:", out[0]["why"]); self.assertIn("B:", out[0]["why"])

    def test_allies_and_bots_are_ignored(self):
        enemy = _enemy("Foe", pool=[("Zed", 10, 6)])
        ally  = _enemy("Pal", pool=[("Ahri", 30, 20)])
        roster, cache = _scene(enemy, allies=[ally])
        bot = {"name": "Bot", "tag": "", "ally": False, "bot": True}
        roster.append(bot)
        out = self.bans(roster, cache)
        self.assertEqual([e["champ"] for e in out], ["Zed"])

    def test_banned_and_locked_champions_are_skipped(self):
        roster, cache = _scene(_enemy("Foe", pool=[("Zed", 10, 6), ("Kai'Sa", 8, 4)]))
        out = self.bans(roster, cache, exclude=["Zed", "kaisa"])
        self.assertEqual(out, [])

    def test_top_n_and_ordering(self):
        roster, cache = _scene(_enemy("Foe", pool=[(f"C{i}", 10 + i, 5 + i)
                                                   for i in range(8)]))
        out = self.bans(roster, cache, n=5)
        self.assertEqual(len(out), 5)
        self.assertEqual([e["champ"] for e in out], ["C7", "C6", "C5", "C4", "C3"])
        self.assertTrue(all(out[i]["score"] >= out[i + 1]["score"]
                            for i in range(4)))

    def test_recent_sr_games_count_but_aram_does_not(self):
        roster, cache = _scene(_enemy(
            "Foe", games=[("Zed", "WIN", "SOLORANKED")] * 5
                          + [("Jinx", "WIN", "ARAM")] * 10))
        out = self.bans(roster, cache)
        self.assertEqual([e["champ"] for e in out], ["Zed"])
        self.assertEqual(out[0]["players"][0]["games"], 5)

    def test_no_enemy_data_gives_nothing(self):
        roster = [{"name": "Foe", "tag": "NA1", "ally": False, "bot": False}]
        self.assertEqual(self.bans(roster, {}), [])
        self.assertEqual(self.bans([], {}), [])
        self.assertEqual(self.bans(roster, {("Foe", "NA1"): {"prof": {}, "games": []}}), [])

    def test_why_text_reads_as_a_sentence(self):
        roster, cache = _scene(_enemy("Foe", pool=[("Zed", 30, 20)], pool_games=40))
        out = self.bans(roster, cache)
        self.assertEqual(out[0]["why"], "Foe: 30 of 40 games, 67% WR · one-trick")


# ═══════════════════════════════════════════════════════════════════════════════
_DD_DATA = {"Ryze": {"key": "13", "name": "Ryze", "id": "Ryze"},
            "MissFortune": {"key": "21", "name": "Miss Fortune", "id": "MissFortune"}}


class _DDResp:
    def __init__(self, body):
        self._body = body
    def json(self):
        return self._body


class TestDDragonLoad(unittest.TestCase):
    """Champion data must survive a startup with no network (the exe starts
    with Windows): a failed load left every champion a bare id — op.gg was
    asked for "champion 13"."""

    def setUp(self):
        cf = lol_tool.DDragon._cache_file()
        if cf.exists():
            cf.unlink()
        self._real_get = lol_tool.requests.get

    def tearDown(self):
        lol_tool.requests.get = self._real_get

    def _online(self):
        def get(url, **k):
            if url.endswith("versions.json"):
                return _DDResp(["26.20.1"])
            return _DDResp({"data": _DD_DATA})
        lol_tool.requests.get = get

    def _offline(self):
        def get(url, **k):
            raise ConnectionError("network is unreachable")
        lol_tool.requests.get = get

    def test_online_load_resolves_names_and_saves_a_copy(self):
        self._online()
        dd = lol_tool.DDragon()
        self.assertEqual(dd.load(), 2)
        self.assertEqual((dd.name(13), dd.source), ("Ryze", "network"))
        self.assertEqual(dd.opgg_name(21), "MISS_FORTUNE")
        self.assertTrue(lol_tool.DDragon._cache_file().exists())

    def test_offline_start_uses_the_saved_copy(self):
        self._online(); lol_tool.DDragon().load()       # an earlier good session
        self._offline()
        dd = lol_tool.DDragon()
        self.assertEqual(dd.load(), 2)
        self.assertEqual((dd.name(13), dd.source), ("Ryze", "cache"))
        self.assertIn("ConnectionError", dd.last_error)
        self.assertEqual(dd.find_id_fuzzy("missfortune"), 21)

    def test_offline_with_no_copy_reports_zero_and_the_reason(self):
        self._offline()
        dd = lol_tool.DDragon()
        self.assertEqual(dd.load(), 0)
        self.assertEqual(dd.all_ids(), set())
        self.assertEqual(dd.name(13), "13")             # the original symptom
        self.assertIn("unreachable", dd.last_error)

    def test_retry_after_network_returns_succeeds(self):
        self._offline()
        dd = lol_tool.DDragon()
        self.assertEqual(dd.load(), 0)
        self._online()
        self.assertEqual(dd.load(), 2)
        self.assertEqual(dd.name(13), "Ryze")

    def test_failed_refresh_never_wipes_loaded_data(self):
        self._online()
        dd = lol_tool.DDragon(); dd.load()
        self._offline()
        self.assertEqual(dd.load(), 2)
        self.assertEqual((dd.name(13), dd.source), ("Ryze", "network"))

    def test_corrupt_copy_is_ignored(self):
        lol_tool.DDragon._cache_file().write_text("{not json", encoding="utf-8")
        self._offline()
        self.assertEqual(lol_tool.DDragon().load(), 0)

    def test_imports_wait_for_champion_names(self):
        eng = lol_tool.AutoEngine(MagicMock(), lambda: {}, lambda m: None,
                                  ddragon=lol_tool.DDragon())
        self.assertFalse(eng._dd_ready())               # nothing loaded yet
        self._online(); eng._dd.load()
        self.assertTrue(eng._dd_ready())
        self.assertTrue(lol_tool.AutoEngine(MagicMock(), lambda: {},
                                            lambda m: None)._dd_ready())


# ═══════════════════════════════════════════════════════════════════════════════
class TestAramVariants(unittest.TestCase):
    """ARAM: Mayhem reports gameMode "KIWI" (queue 2400, map 12)."""

    def test_mayhem_and_map_12_count_as_aram(self):
        self.assertTrue(lol_tool._is_aram("ARAM"))
        self.assertTrue(lol_tool._is_aram("KIWI"))
        self.assertTrue(lol_tool._is_aram("kiwi"))
        self.assertTrue(lol_tool._is_aram("SOMENEWMODE", 12))    # Howling Abyss
        self.assertFalse(lol_tool._is_aram("CLASSIC", 11))
        self.assertFalse(lol_tool._is_aram("", None))
        self.assertFalse(lol_tool._is_aram("TFT", "x"))

    def test_mayhem_gets_aram_build_data(self):
        self.assertEqual(lol_tool._opgg_mode("KIWI"), "aram")

    def test_engine_is_aram_follows_mode_and_map(self):
        eng = lol_tool.AutoEngine(MagicMock(), lambda: {}, lambda m: None)
        self.assertFalse(eng.is_aram)
        eng.game_mode, eng.map_id = "KIWI", 12
        self.assertTrue(eng.is_aram)
        eng.game_mode, eng.map_id = "CLASSIC", 11
        self.assertFalse(eng.is_aram)


class _GameHost:
    """Enough of App for _ingame_pick: an LCU stub, DDragon, an engine."""
    _ingame_pick = lol_tool.App._ingame_pick
    _OPGG_POS_FROM_GAME = lol_tool.App._OPGG_POS_FROM_GAME

    def __init__(self, routes, game_mode="CLASSIC", map_id=11, names=True):
        self._lcu = MagicMock()
        self._lcu.get.side_effect = lambda ep: _FakeResp(
            200, routes[ep]) if ep in routes else _FakeResp(404)
        self.ddragon = lol_tool.DDragon()
        if names:
            self.ddragon._apply("26.20.1", {
                "Ryze": {"key": "13", "name": "Ryze", "id": "Ryze"},
                "Ahri": {"key": "103", "name": "Ahri", "id": "Ahri"}})
        self._engine = lol_tool.AutoEngine(MagicMock(), lambda: {}, lambda m: None)
        self._engine.game_mode, self._engine.map_id = game_mode, map_id


def _game(team_one, team_two=(), selections=()):
    return {"/lol-gameflow/v1/session": {"gameData": {
                "teamOne": list(team_one), "teamTwo": list(team_two),
                "playerChampionSelections": list(selections)}},
            "/lol-summoner/v1/current-summoner": {"puuid": "me-puuid", "summonerId": 7}}


class TestInGameBuildPick(unittest.TestCase):

    def test_mayhem_game_loads_my_champion_as_aram(self):
        host = _GameHost(_game([{"puuid": "other", "championId": 103},
                                {"puuid": "me-puuid", "championId": 13,
                                 "selectedPosition": "NONE"}]),
                         game_mode="KIWI", map_id=12)
        self.assertEqual(host._ingame_pick(), ("Ryze", "", "aram"))

    def test_rift_game_maps_the_position(self):
        host = _GameHost(_game([], [{"summonerId": 7, "championId": 103,
                                     "selectedPosition": "UTILITY"}]))
        self.assertEqual(host._ingame_pick(), ("Ahri", "support", "ranked"))

    def test_falls_back_to_champion_selections(self):
        host = _GameHost(_game([{"puuid": "me-puuid", "championId": 0}],
                               selections=[{"puuid": "me-puuid", "championId": 13}]))
        self.assertEqual(host._ingame_pick()[0], "Ryze")

    def test_never_looks_up_a_bare_id(self):
        host = _GameHost(_game([{"puuid": "me-puuid", "championId": 13}]), names=False)
        self.assertIsNone(host._ingame_pick())           # not ("13", …)

    def test_not_in_a_game(self):
        self.assertIsNone(_GameHost({})._ingame_pick())
        self.assertIsNone(_GameHost(_game([{"puuid": "someone", "championId": 13}]))
                          ._ingame_pick())


# ═══════════════════════════════════════════════════════════════════════════════
FLASH, GHOST, HEAL, IGNITE, MARK, MARK_ALT = 4, 6, 7, 14, 32, 39


class TestSpellKeys(unittest.TestCase):
    """Pin summoner spells to D or F; imports keep the pair, reorder only."""

    order = staticmethod(lol_tool._order_spells)

    def setUp(self):
        cf = lol_tool.CONFIG_FILE
        if cf.exists():
            cf.unlink()

    def test_defaults_are_off_and_change_nothing(self):
        cfg = lol_tool.load_config()
        self.assertEqual((cfg["spellKeyD"], cfg["spellKeyF"]), (0, 0))
        self.assertEqual(self.order([FLASH, IGNITE], cfg), [FLASH, IGNITE])
        self.assertEqual(self.order([IGNITE, FLASH], cfg), [IGNITE, FLASH])

    def test_flash_on_f(self):
        cfg = {"spellKeyF": FLASH}
        self.assertEqual(self.order([FLASH, IGNITE], cfg), [IGNITE, FLASH])
        self.assertEqual(self.order([HEAL, FLASH], cfg), [HEAL, FLASH])

    def test_flash_on_d(self):
        cfg = {"spellKeyD": FLASH}
        self.assertEqual(self.order([IGNITE, FLASH], cfg), [FLASH, IGNITE])
        self.assertEqual(self.order([FLASH, HEAL], cfg), [FLASH, HEAL])

    def test_two_pins_both_honoured(self):
        cfg = {"spellKeyD": GHOST, "spellKeyF": FLASH}
        self.assertEqual(self.order([FLASH, GHOST], cfg), [GHOST, FLASH])
        self.assertEqual(self.order([GHOST, FLASH], cfg), [GHOST, FLASH])
        # only one of the pinned spells in the pair: that one still lands right
        self.assertEqual(self.order([FLASH, HEAL], cfg), [HEAL, FLASH])
        self.assertEqual(self.order([HEAL, GHOST], cfg), [GHOST, HEAL])

    def test_never_changes_which_spells_are_imported(self):
        cfg = {"spellKeyD": IGNITE, "spellKeyF": FLASH}
        self.assertEqual(self.order([GHOST, HEAL], cfg), [GHOST, HEAL])
        for pair in ([FLASH, IGNITE], [IGNITE, FLASH], [GHOST, FLASH], [HEAL, IGNITE]):
            self.assertEqual(sorted(self.order(pair, cfg)), sorted(pair))

    def test_mark_matches_both_ids(self):
        self.assertEqual(self.order([MARK_ALT, FLASH], {"spellKeyF": MARK}), [FLASH, MARK_ALT])
        self.assertEqual(self.order([MARK, FLASH], {"spellKeyF": MARK_ALT}), [FLASH, MARK])

    def test_tolerates_odd_input(self):
        self.assertEqual(self.order([], {"spellKeyF": FLASH}), [])
        self.assertEqual(self.order([FLASH], {"spellKeyF": FLASH}), [FLASH])
        self.assertEqual(self.order(["4", "14"], {"spellKeyF": "4"}), [14, 4])
        self.assertEqual(self.order([FLASH, IGNITE], None), [FLASH, IGNITE])
        self.assertEqual(self.order([FLASH, IGNITE], {"spellKeyF": "junk"}), [FLASH, IGNITE])

    def test_lock_in_import_pushes_the_users_order(self):
        """End to end through _import_runes_spells: op.gg says Flash + Ignite,
        the user wants Flash on F → the client gets D Ignite, F Flash."""
        cfg = lol_tool.load_config()
        cfg["spellKeyF"] = FLASH
        lcu = MagicMock()
        lcu.patch.return_value = MagicMock(status_code=204)
        logs = []
        dd = MagicMock()
        dd.opgg_name.return_value = "AHRI"
        dd.name.return_value = "Ahri"
        eng = lol_tool.AutoEngine(lcu, lambda: cfg, logs.append, ddragon=dd)
        eng._opgg_runes = lambda *a, **k: (8100, [1, 2, 3, 4, 5, 6], 8200, [FLASH, IGNITE])
        eng._import_runes_spells(103, "middle", do_runes=False, do_spells=True)
        ep, body = lcu.patch.call_args[0]
        self.assertEqual(ep, "/lol-champ-select/v1/session/my-selection")
        self.assertEqual(body, {"spell1Id": IGNITE, "spell2Id": FLASH})
        self.assertIn("D Ignite · F Flash", " ".join(logs))

    def test_role_default_fallback_is_ordered_too(self):
        cfg = {"spellKeyD": FLASH, "autoSpells": True}
        lcu = MagicMock()
        lcu.patch.return_value = MagicMock(status_code=204)
        dd = MagicMock()
        dd.opgg_name.return_value = "LEE_SIN"
        dd.name.return_value = "Lee Sin"
        eng = lol_tool.AutoEngine(lcu, lambda: cfg, lambda m: None, ddragon=dd)
        eng._opgg_runes = lambda *a, **k: (8100, [1, 2, 3, 4, 5, 6], 8200, [])  # no meta spells
        eng._import_runes_spells(64, "jungle", do_runes=False, do_spells=True)
        self.assertEqual(lcu.patch.call_args[0][1], {"spell1Id": FLASH, "spell2Id": 11})


# ═══════════════════════════════════════════════════════════════════════════════
ZED, AHRI, YASUO, JINX = 238, 103, 157, 222


def _r5s_session(my_ban_champ=0, time_left=25000, enemy_locked_cells=(), bans_done=()):
    """A Ranked 5s champ select shaped like the live one (2026-11-20): enemy
    names visible, bans one at a time. Local player = cell 3, whose ban is up."""
    my_team = [{"cellId": c, "summonerId": 100 + c, "puuid": f"p{c}",
                "gameName": f"Ally{c}", "tagLine": "NA1", "championId": 0,
                "assignedPosition": pos}
               for c, pos in zip(range(5), ("top", "bottom", "utility", "middle", "jungle"))]
    their = [{"cellId": c, "summonerId": 100 + c, "puuid": f"p{c}",
              "gameName": f"Foe{c}", "tagLine": "NA1",
              "championId": JINX if c in enemy_locked_cells else 0,
              "assignedPosition": ""} for c in range(5, 10)]
    actions = [[{"id": 90 + c, "actorCellId": c, "type": "pick", "completed": True,
                 "isInProgress": False, "championId": JINX}] for c in enemy_locked_cells]
    actions.append([{"id": 50, "actorCellId": 3, "type": "ban", "isInProgress": True,
                     "completed": False, "championId": my_ban_champ, "isAllyAction": True}])
    return {"localPlayerCellId": 3, "myTeam": my_team, "theirTeam": their,
            "actions": actions,
            "bans": {"myTeamBans": list(bans_done), "theirTeamBans": []},
            "timer": {"adjustedTimeLeftInPhase": time_left, "isInfinite": False,
                      "phase": "BAN_PICK"}}


def _r5s_engine(session, plan, cfg_extra=None, queue=710):
    cfg = lol_tool.load_config()
    cfg.update({"autoBan": True, "autoPick": False, "autoPrePick": False,
                "autoRunes": False, "autoSpells": False, "autoItems": False,
                "banDelay": 0})
    cfg["roleChampions"]["middle"]["bans"] = [YASUO]       # the user's own ban list
    cfg.update(cfg_extra or {})
    lcu = MagicMock()
    routes = {"/lol-champ-select/v1/session": session,
              "/lol-champ-select/v1/pickable-champion-ids": []}
    lcu.get.side_effect = lambda ep: _FakeResp(200, routes[ep]) if ep in routes \
        else _FakeResp(404)
    lcu.patch.return_value = MagicMock(status_code=204, text="")
    logs = []
    eng = lol_tool.AutoEngine(lcu, lambda: cfg, logs.append, scout_bans_fn=plan)
    eng.queue_id = queue
    return eng, lcu, logs


def _patched(lcu):
    return [(c[0][1]["championId"], c[0][1]["completed"]) for c in lcu.patch.call_args_list
            if "/actions/" in c[0][0]]


class TestRanked5sScoutingBans(unittest.TestCase):

    def setUp(self):
        cf = lol_tool.CONFIG_FILE
        if cf.exists():
            cf.unlink()

    def test_defaults_on(self):
        self.assertTrue(lol_tool.load_config()["autoBanScouting"])
        self.assertIn(710, lol_tool.SCOUT_BAN_QUEUES)

    def test_hovers_then_bans_the_scouting_pick_over_the_ban_list(self):
        plan = lambda sess: ([ZED, AHRI], {ZED: "Foe5: 40 of 40 games"}, 0)
        eng, lcu, logs = _r5s_engine(_r5s_session(), plan)
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu), [(ZED, False)])            # hover Zed, not Yasuo
        # client echoes the hover → next poll locks it (banDelay 0)
        eng, lcu2, logs = eng, MagicMock(), logs
        eng._lcu = lcu2
        sess = _r5s_session(my_ban_champ=ZED)
        routes = {"/lol-champ-select/v1/session": sess,
                  "/lol-champ-select/v1/pickable-champion-ids": []}
        lcu2.get.side_effect = lambda ep: _FakeResp(200, routes[ep]) if ep in routes \
            else _FakeResp(404)
        lcu2.patch.return_value = MagicMock(status_code=204, text="")
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu2), [(ZED, True)])
        self.assertTrue(any("Banned" in l and "scouting" in l and "Foe5" in l for l in logs))

    def test_scouting_goes_ahead_of_permabans(self):
        plan = lambda sess: ([ZED], {ZED: "x"}, 0)
        eng, lcu, _ = _r5s_engine(_r5s_session(), plan, {"permaBans": [AHRI]})
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu)[0][0], ZED)

    def test_already_banned_scouting_pick_moves_to_the_next(self):
        plan = lambda sess: ([ZED, AHRI], {ZED: "a", AHRI: "b"}, 0)
        eng, lcu, _ = _r5s_engine(_r5s_session(bans_done=[ZED]), plan)
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu)[0][0], AHRI)

    def test_holds_the_lock_while_enemy_stats_are_loading(self):
        plan = lambda sess: ([], {}, 3)                        # fetches still running
        eng, lcu, _ = _r5s_engine(_r5s_session(my_ban_champ=YASUO), plan)
        eng._ban_hovered[50] = YASUO                           # fallback already hovered
        eng._handle_champ_select(eng._cfg())
        self.assertNotIn((YASUO, True), _patched(lcu))         # no lock yet

    def test_still_bans_when_the_turn_is_ending(self):
        plan = lambda sess: ([], {}, 3)
        eng, lcu, logs = _r5s_engine(_r5s_session(my_ban_champ=YASUO, time_left=3000), plan)
        eng._ban_hovered[50] = YASUO
        eng._handle_champ_select(eng._cfg())
        self.assertIn((YASUO, True), _patched(lcu))            # never miss a ban
        self.assertTrue(any("no scouting data" in l for l in logs))

    def test_other_queues_ignore_scouting(self):
        plan = MagicMock(return_value=([ZED], {ZED: "x"}, 0))
        eng, lcu, _ = _r5s_engine(_r5s_session(), plan, queue=420)   # solo/duo
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu)[0][0], YASUO)
        plan.assert_not_called()

    def test_setting_off_ignores_scouting(self):
        plan = MagicMock(return_value=([ZED], {ZED: "x"}, 0))
        eng, lcu, _ = _r5s_engine(_r5s_session(), plan, {"autoBanScouting": False})
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu)[0][0], YASUO)
        plan.assert_not_called()

    def test_broken_plan_falls_back_to_the_ban_list(self):
        def plan(sess):
            raise RuntimeError("boom")
        eng, lcu, _ = _r5s_engine(_r5s_session(), plan)
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu)[0][0], YASUO)


RENGAR, JARVAN, SION = 107, 59, 14


def _replay_2026_12_04(enemy_pick_hover=None, ally_pick_hover=None):
    """Ranked 5s champ select exactly as debug.log recorded it at 21:28:04 on
    2026-12-04: seats were reshuffled (the user started in cell 5, ended in
    cell 9), eight bans were already done — cell 5 banned Rengar — and
    session.bans was EMPTY, as it was all game. Cell 9's ban (id 14) is up."""
    done = [("0", 266), ("5", RENGAR), ("1", 41), ("6", 412),
            ("2", 35), ("7", 76), ("8", 142), ("3", 267)]
    bans = [{"id": i, "actorCellId": int(c), "type": "ban", "championId": ch,
             "completed": True, "isInProgress": False,
             "isAllyAction": int(c) >= 5} for i, (c, ch) in enumerate(done)]
    bans += [{"id": 14, "actorCellId": 9, "type": "ban", "championId": 0,
              "completed": False, "isInProgress": True, "isAllyAction": True},
             {"id": 15, "actorCellId": 4, "type": "ban", "championId": 0,
              "completed": False, "isInProgress": False, "isAllyAction": False}]
    picks = [{"id": 20 + c, "actorCellId": c, "type": "pick", "championId": ch,
              "completed": True, "isInProgress": False, "isAllyAction": c >= 5}
             for c, ch in ((5, 21), (6, 517), (7, 19), (0, 61), (1, 64), (2, 201))]
    if enemy_pick_hover:
        picks.append({"id": 40, "actorCellId": 3, "type": "pick", "championId": enemy_pick_hover,
                      "completed": False, "isInProgress": False, "isAllyAction": False})
    if ally_pick_hover:
        picks.append({"id": 41, "actorCellId": 8, "type": "pick", "championId": ally_pick_hover,
                      "completed": False, "isInProgress": False, "isAllyAction": True})
    my_team = [{"cellId": c, "summonerId": 100 + c, "championId": ch,
                "championPickIntent": intent, "assignedPosition": pos}
               for c, ch, intent, pos in ((5, 21, 0, "bottom"), (6, 517, 0, "middle"),
                                          (7, 19, 0, "jungle"), (8, 0, 0, "utility"),
                                          (9, 0, SION, "top"))]
    their = [{"cellId": c, "summonerId": 100 + c, "championId": 0, "assignedPosition": ""}
             for c in range(5)]
    return {"localPlayerCellId": 9, "myTeam": my_team, "theirTeam": their,
            "actions": [bans, picks], "bans": {"myTeamBans": [], "theirTeamBans": []},
            "timer": {"adjustedTimeLeftInPhase": 30000, "isInfinite": False,
                      "phase": "BAN_PICK"}}


class TestSequentialBansReplay(unittest.TestCase):
    """Regression for 2026-12-04: when not first ban in Ranked 5s, the ban
    'doesn't hover or fire' — the tool kept hovering an already-banned champ."""

    def setUp(self):
        cf = lol_tool.CONFIG_FILE
        if cf.exists():
            cf.unlink()

    def test_skips_a_champion_a_teammate_already_banned(self):
        plan = lambda s: ([RENGAR, JARVAN], {RENGAR: "a", JARVAN: "b"}, 0)
        eng, lcu, _ = _r5s_engine(_replay_2026_12_04(), plan)
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu), [(JARVAN, False)])     # not Rengar again

    def test_ban_lists_skip_it_too_without_scouting(self):
        eng, lcu, _ = _r5s_engine(_replay_2026_12_04(), None,
                                  {"permaBans": [RENGAR, JARVAN]}, queue=420)
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu)[0][0], JARVAN)

    def test_every_earlier_ban_counts(self):
        plan = lambda s: ([266, 41, 412, 35, 76, 142, 267, RENGAR, JARVAN], {}, 0)
        eng, lcu, _ = _r5s_engine(_replay_2026_12_04(), plan)
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu)[0][0], JARVAN)

    def test_enemy_pick_hover_can_be_banned(self):
        plan = lambda s: ([ZED, JARVAN], {}, 0)
        eng, lcu, _ = _r5s_engine(_replay_2026_12_04(enemy_pick_hover=ZED), plan)
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu)[0][0], ZED)

    def test_ally_pick_hover_is_still_protected(self):
        plan = lambda s: ([AHRI, JARVAN], {}, 0)
        eng, lcu, _ = _r5s_engine(_replay_2026_12_04(ally_pick_hover=AHRI), plan)
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu)[0][0], JARVAN)

    def test_locked_picks_from_either_team_are_never_banned(self):
        plan = lambda s: ([61, 21, JARVAN], {}, 0)            # 61 enemy-locked, 21 ally-locked
        eng, lcu, _ = _r5s_engine(_replay_2026_12_04(), plan)
        eng._handle_champ_select(eng._cfg())
        self.assertEqual(_patched(lcu)[0][0], JARVAN)


class _PlanHost:
    """Enough of App for _scout_ban_plan."""
    _scout_ban_plan            = lol_tool.App._scout_ban_plan
    _scout_roster_from_session = lol_tool.App._scout_roster_from_session
    _scout_member_identity     = staticmethod(lol_tool.App._scout_member_identity)
    _scout_ban_suggestions     = staticmethod(lol_tool.App._scout_ban_suggestions)
    _SCOUT_OFF_MAP             = lol_tool.App._SCOUT_OFF_MAP

    def __init__(self, cache):
        self._scout_cache = cache
        self.kicked = []
        self.ddragon = lol_tool.DDragon()
        self.ddragon._apply("26.23.1", {
            "Zed": {"key": str(ZED), "name": "Zed", "id": "Zed"},
            "Ahri": {"key": str(AHRI), "name": "Ahri", "id": "Ahri"},
            "Jinx": {"key": str(JINX), "name": "Jinx", "id": "Jinx"}})

    def _scout_kick_fetch(self, name, tag):
        self.kicked.append(name)

    def _scout_champ_name(self, cid):
        return self.ddragon.name(cid) if cid else None


def _pool(*champs):
    return {"prof": {"pool": [{"id": 0, "name": c, "play": g, "win": w, "lose": g - w}
                              for c, g, w in champs],
                     "pool_games": sum(g for _, g, _ in champs)},
            "games": [], "ok": True}


class TestScoutBanPlan(unittest.TestCase):

    def test_plan_ranks_enemies_and_reports_missing_ones(self):
        host = _PlanHost({("Foe5", "NA1"): _pool(("Zed", 40, 26)),
                          ("Foe6", "NA1"): _pool(("Ahri", 10, 5), ("Jinx", 10, 5))})
        ids, why, pending = host._scout_ban_plan(_r5s_session())
        self.assertEqual(ids[0], ZED)
        self.assertIn("Foe5", why[ZED])
        self.assertEqual(pending, 3)                      # Foe7..Foe9 not fetched
        self.assertEqual(sorted(host.kicked), ["Foe7", "Foe8", "Foe9"])

    def test_locked_enemies_stop_counting(self):
        # Foe5 (the Zed one-trick) already locked Jinx in the first pick phase
        host = _PlanHost({("Foe5", "NA1"): _pool(("Zed", 40, 26)),
                          ("Foe6", "NA1"): _pool(("Ahri", 10, 5))})
        ids, why, _ = host._scout_ban_plan(_r5s_session(enemy_locked_cells=(5,)))
        self.assertNotIn(ZED, ids)
        self.assertEqual(ids[0], AHRI)

    def test_roster_marks_locked_players(self):
        host = _PlanHost({})
        roster = host._scout_roster_from_session(_r5s_session(enemy_locked_cells=(6,)))
        locked = {p["name"]: p["locked"] for p in roster}
        self.assertTrue(locked["Foe6"])
        self.assertFalse(locked["Foe5"])
        self.assertEqual(len(roster), 10)

    def test_suggestions_skip_locked_enemies(self):
        roster = [{"name": "Foe5", "tag": "NA1", "ally": False, "bot": False, "locked": True}]
        self.assertEqual(lol_tool.App._scout_ban_suggestions(
            roster, {("Foe5", "NA1"): _pool(("Zed", 40, 26))}), [])


# ═══════════════════════════════════════════════════════════════════════════════
# Scouting from the League client's own match history (timelines) — synthetic
# games shaped like the LCU's /games/{id} + /game-timelines/{id} payloads.
_LANE_XY = {"TOP": (1500, 12500), "JUNGLE": (5000, 9000), "MIDDLE": (7400, 7300),
            "BOTTOM": (12500, 1500), "UTILITY": (12400, 1700)}
_ROLES5 = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]


def _mh_game(gid=1, me=1, win=True, kills=(), gold=None, cs=None, dur=1800,
             queue=420, me_stats=None):
    """Ten players, pid 1-5 blue (TOP, JG, MID, ADC, SUP), 6-10 red likewise.
    The target (`me`) has puuid 'P-me'. Riot's own lane labels are
    deliberately wrong, as seen live. `gold`/`cs` = {pid: per-minute bonus}."""
    gold, cs = gold or {}, cs or {}
    parts, idents = [], []
    for pid in range(1, 11):
        role = _ROLES5[(pid - 1) % 5]
        team = 100 if pid <= 5 else 200
        st = {"win": (team == (100 if me <= 5 else 200)) == win,
              "kills": 0, "deaths": 0, "assists": 0,
              "totalDamageDealtToChampions": 10000, "totalDamageTaken": 15000,
              "totalMinionsKilled": 20 if role == "UTILITY" else 150,
              "visionScore": 20,
              "wardsKilled": 2}
        if pid == me and me_stats:
            st.update(me_stats)
        parts.append({"participantId": pid, "teamId": team, "championId": 100 + pid,
                      "spell1Id": 11 if role == "JUNGLE" else 4, "spell2Id": 14,
                      "stats": st, "timeline": {"lane": "JUNGLE", "role": "NONE"}})
        idents.append({"participantId": pid,
                       "player": {"puuid": "P-me" if pid == me else f"P{pid}"}})
    frames = []
    for m in range(dur // 60 + 1):
        pf = {}
        for pid in range(1, 11):
            role = _ROLES5[(pid - 1) % 5]
            x, y = _LANE_XY[role]
            if pid > 5:                       # red side stands a bit closer to its base
                x, y = (x + 300, y + 300) if role != "TOP" else (x + 300, y + 900)
            pf[str(pid)] = {
                "position": {"x": x, "y": y} if m else {"x": 500, "y": 500},
                "minionsKilled": m * (1 if role == "UTILITY" else 0 if role == "JUNGLE" else 7)
                                 + m * cs.get(pid, 0),
                "jungleMinionsKilled": m * 5 if role == "JUNGLE" else 0,
                "totalGold": 500 + m * (400 + gold.get(pid, 0)),
            }
        frames.append({"timestamp": m * 60000, "participantFrames": pf, "events": []})
    for ts, killer, victim, assists in kills:
        frames[min(len(frames) - 1, ts // 60000 + 1)]["events"].append(
            {"type": "CHAMPION_KILL", "timestamp": ts, "killerId": killer,
             "victimId": victim, "assistingParticipantIds": list(assists)})
    game = {"gameId": gid, "gameCreation": 1_000_000 + gid, "queueId": queue,
            "mapId": 11, "gameDuration": dur, "participants": parts,
            "participantIdentities": idents}
    return game, {"frames": frames}


class TestClientHistoryScouting(unittest.TestCase):

    def test_roles_come_from_positions_not_riot_labels(self):
        game, tl = _mh_game()
        roles = lol_tool._mh_role_map(game, tl)
        self.assertEqual([roles[p] for p in range(1, 11)], _ROLES5 * 2)

    def test_digest_reads_early_deaths_and_lane_diffs(self):
        game, tl = _mh_game(me=3, kills=[
            (150_000, 8, 3, []),          # first blood: solo-killed by enemy mid
            (420_000, 7, 3, [8]),         # ganked by jungle + mid before 10
            (700_000, 0, 3, []),          # executed by a tower before 15
            (800_000, 3, 8, []),          # a solo kill back
            (1_200_000, 9, 3, [])],       # late death: not early
            gold={8: 100}, cs={8: 2})
        d = lol_tool._mh_digest(game, tl, "P-me")
        self.assertEqual(d["role"], "MIDDLE")
        self.assertTrue(d["fb_victim"])
        self.assertEqual((d["deaths10"], d["deaths15"]), (2, 3))
        self.assertEqual(d["solo_deaths15"], 1)
        self.assertEqual(d["ganked15"], 1)
        self.assertEqual(d["executed"], 1)
        self.assertEqual(d["solo_kills15"], 1)
        self.assertEqual(d["first_death"], 150)
        self.assertEqual(d["csd10"], -20)          # 2 CS/min behind for 10 min
        self.assertEqual(d["gd15"], -1500)         # 100 gold/min behind for 15
        self.assertEqual(d["team_gd15"], -1500)

    def test_bot_lane_two_v_two_is_not_a_gank(self):
        game, tl = _mh_game(me=4, kills=[(300_000, 9, 4, [10])])
        d = lol_tool._mh_digest(game, tl, "P-me")
        self.assertEqual(d["role"], "BOTTOM")
        self.assertEqual(d["ganked15"], 0)
        game, tl = _mh_game(me=4, kills=[(300_000, 9, 4, [10, 7])])
        self.assertEqual(lol_tool._mh_digest(game, tl, "P-me")["ganked15"], 1)

    def test_digest_none_when_player_not_in_game(self):
        game, tl = _mh_game()
        self.assertIsNone(lol_tool._mh_digest(game, tl, "someone-else"))

    def _digests(self, n, **kw):
        out = []
        for i in range(n):
            game, tl = _mh_game(gid=i + 1, **kw)
            out.append(lol_tool._mh_digest(game, tl, "P-me"))
        return out

    def test_first_blood_donor_leads_the_tags(self):
        early = [(120_000, 6, 1, []), (300_000, 6, 1, []), (500_000, 6, 1, [])]
        ds = self._digests(5, me=1, kills=early)
        tags = lol_tool._scout_deep_tags(ds)
        self.assertEqual(tags[0][0], "🎁 Gives first blood (5 of 5)")
        texts = " | ".join(t for t, _ in tags)
        self.assertIn("🪦 Dies early (3.0 deaths <10m, usual 1.3)", texts)
        self.assertIn("🥩 Gets solo-killed (3.0/game <15m)", texts)

    def test_one_early_death_a_game_is_normal(self):
        # 70% of real games have a death before 10; one a game is no story,
        # except the first-blood count (once every game is still unusual)
        ds = self._digests(6, me=3, kills=[(400_000, 8, 3, [])])
        texts = " | ".join(t for t, _ in lol_tool._scout_deep_tags(ds))
        self.assertNotIn("Dies early", texts)
        self.assertNotIn("solo-killed", texts)

    def test_role_sets_the_bar(self):
        # 50 s of CC a game: a lot for a mid laner, normal for a support
        mid = self._digests(5, me=3, me_stats={"timeCCingOthers": 60})
        sup = self._digests(5, me=5, me_stats={"timeCCingOthers": 60})
        self.assertIn("⛓ CC machine (60s/game)",
                      " | ".join(t for t, _ in lol_tool._scout_deep_tags(mid)))
        self.assertNotIn("CC machine",
                         " | ".join(t for t, _ in lol_tool._scout_deep_tags(sup)))

    def test_throws_and_surrenders(self):
        ds = self._digests(4, me=1, win=False, gold={1: 200, 2: 200}, dur=1200)
        texts = " | ".join(t for t, _ in lol_tool._scout_deep_tags(ds))
        self.assertIn("🤡 Throws leads (lost 4 up 2.5k+ at 15)", texts)
        self.assertIn("🏳 Surrenders fast (4 of 4 losses <21m)", texts)
        self.assertIn("💰 Ahead at 15 (+3.0k gold vs lane)", texts)

    def test_jungler_first_gank_side(self):
        ds = self._digests(5, me=2, kills=[(240_000, 2, 9, [])])
        texts = " | ".join(t for t, _ in lol_tool._scout_deep_tags(ds))
        self.assertIn("🗺 Ganks bot first (5 of 5)", texts)

    def test_mid_roamer(self):
        ds = self._digests(5, me=3, kills=[(300_000, 3, 6, []), (500_000, 3, 9, [1]),
                                            (700_000, 3, 10, [4])])
        texts = " | ".join(t for t, _ in lol_tool._scout_deep_tags(ds))
        self.assertIn("🛼 Roams (3.0 kills in other lanes <14m)", texts)

    def test_quiet_player_gets_no_drama(self):
        ds = self._digests(6, me=1)
        texts = " | ".join(t for t, _ in lol_tool._scout_deep_tags(ds))
        self.assertNotIn("first blood", texts)
        self.assertNotIn("Throws", texts)
        self.assertIn("🧘 Safe early game", texts)

    def test_needs_four_games(self):
        self.assertEqual(lol_tool._scout_deep_tags(self._digests(3, me=1,
                         kills=[(120_000, 6, 1, [])])), [])

    def test_champion_record_only_for_current_pick(self):
        ds = self._digests(4, me=2, win=False)
        texts = " | ".join(t for t, _ in lol_tool._scout_deep_tags(ds, champ_id=102))
        self.assertIn("📊 0W 4L on this champ", texts)
        texts = " | ".join(t for t, _ in lol_tool._scout_deep_tags(ds, champ_id=999))
        self.assertNotIn("on this champ", texts)

    def test_tag_glyphs_do_not_clash_with_opgg_tags(self):
        import re
        src = Path(lol_tool.__file__).read_text(encoding="utf-8")
        deep = src[src.index("def _scout_deep_tags"):src.index("# ── Automation engine")]
        opgg = src[src.index("def _scout_tags("):src.index("def _scout_current_bans")]
        glyph = lambda text: {m for m in re.findall(r'f?"(\S+) ', text)
                              if any(ord(c) > 0x2000 for c in m)}
        # 💥/🕊 replace op.gg's damage tags when client history exists — never both
        clash = (glyph(deep) & glyph(opgg)) - {"💥", "🕊"}
        self.assertEqual(clash, set())

    def test_stat_tiles(self):
        ds = self._digests(4, me=1, kills=[(120_000, 6, 1, [])], cs={1: 2})
        tiles = {lab: (val, mood) for lab, val, mood in lol_tool._scout_form_stats(ds)}
        self.assertEqual(tiles["LAST 4"], ("4W 0L", "good"))
        self.assertEqual(tiles["DEATHS <10M"], ("1.0", None))     # normal for top
        self.assertEqual(tiles["FB GIVEN"], ("4/4", "bad"))
        self.assertEqual(tiles["CS @10"], ("+20", "good"))
        self.assertEqual(tiles["GOLD @15"], ("+0", None))
        short = [lab for lab, _v, _m in lol_tool._scout_form_stats(ds, compact=True)]
        self.assertEqual(short, ["LAST 4", "KDA", "DEATHS <10M", "GOLD @15", "KILL PART."])
        self.assertEqual(lol_tool._scout_form_stats([]), [])

    def test_tags_group_into_weak_strong_notes(self):
        g = lol_tool._scout_group_tags([("🎁 Gives first blood (4 of 10)", "x"),
                                        ("🥊 Lane bully (1.2 solo kills/game <15m)", "x"),
                                        ("🤝 Duo with Bob (4 games)", "x"),
                                        ("📊 5W 0L on this champ (last 5)", lol_tool.GREEN),
                                        ("🔥 Ranked hot streak", "x")])
        self.assertEqual([t.split(" ")[0] for t, _ in g["weak"]], ["🎁"])
        self.assertEqual([t.split(" ")[0] for t, _ in g["strong"]], ["🥊", "📊", "🔥"])
        self.assertEqual([t.split(" ")[0] for t, _ in g["info"]], ["🤝"])

    def test_card_model_puts_gameplay_first_and_duo_last(self):
        dd = MagicMock()
        dd.find_id_fuzzy.return_value = 101
        ds = self._digests(5, me=1, kills=[(120_000, 6, 1, []), (300_000, 6, 1, []),
                                           (500_000, 6, 1, [])])
        data = {"prof": {"hot_streak": True, "tier": "GOLD", "division": 2, "lp": 41,
                         "wins": 30, "losses": 20},
                "games": [], "ok": True, "deep": ds}
        p = {"name": "Foe", "tag": "NA1", "ally": False, "bot": False, "champ": "Champ101",
             "spells": [4, 11]}
        c = lol_tool._scout_card_model(p, data, [("🤝 Duo with Bob (4 games)", "m")], dd,
                                       lane="TOP")
        text = {k: [t for t, _tile, _why in v] for k, v in c["groups"].items()}
        self.assertEqual(text["weak"][0].split(" (")[0], "🎁 Gives first blood")
        self.assertIn("🔥 Ranked hot streak", text["strong"])
        # the champion record moved to the "ON <CHAMPION>" strip
        self.assertFalse(any(t.startswith("📊") for v in text.values() for t in v))
        line = c["champ_line"]
        self.assertEqual(line["title"], "ON CHAMP101")
        self.assertEqual(line["verdict"][:2], ["Main", "good"])
        items = {lab: val for lab, val, _m, _w in line["items"]}
        self.assertEqual((items["Games"], items["WR"]), ("5 of 5", "100%"))
        # every tag carries why the player got it (shown on hover)
        for k, v in c["groups"].items():
            for t, _tile, why in v:
                if not t.startswith("🤝"):          # this test's own duo tag has none
                    self.assertTrue(why, t)

        self.assertEqual(text["info"][-1], "🤝 Duo with Bob (4 games)")
        self.assertEqual(c["form"], [True] * 5)               # the squares, not a tile
        self.assertNotIn("LAST 5", [lab for lab, _v, _m in c["stats"]])
        self.assertEqual((c["cid"], c["lane"], c["spells"]), (101, "TOP", [4, 11]))
        self.assertEqual((c["rank"]["label"], c["rank"]["lp"]), ("Gold II", "41 LP"))
        # the painter keeps the trait and drops the detail on smaller levels
        from scout_paint import ScoutPainter
        self.assertIn("🎁 Gives first blood",
                      ScoutPainter(None)._tag_items(c, "weak", (), False))
        # still reading the client's history → the card says so
        c = lol_tool._scout_card_model(p, dict(data, deep=None), [], dd)
        self.assertTrue(c["loading_deep"])
        self.assertEqual(c["stats"], [])
        # not fetched yet / a bot
        self.assertEqual(lol_tool._scout_card_model(p, None)["state"], "fetching")
        self.assertEqual(lol_tool._scout_card_model(dict(p, bot=True), None)["state"], "bot")

    def test_tags_follow_the_role_or_champion_they_play(self):
        """2026-12-11: strengths / weaknesses from the games on the role or
        champion they're playing this game."""
        base = self._digests(1)[0]

        def g(role, cid, d10, win=True):
            d = dict(base, role=role, champ_id=cid, win=win)
            d["deaths10"] = d10
            return d
        # a mid main who dies early in mid, safe as support (6 mid, 4 support)
        ds = [g("MIDDLE", 1, 3) for _ in range(6)] + [g("UTILITY", 2 + i % 2, 0) for i in range(4)]
        games, tile, basis, why = lol_tool._scout_basis(ds, 0, "", "UTILITY")
        self.assertEqual((len(games), tile, basis), (4, "4 as Support", "as support"))
        self.assertIn("4 games as support out of the last 10", why)
        # enough games on the champion → the champion wins over the lane
        games, tile, basis, _w = lol_tool._scout_basis(ds, 1, "Ahri", "MIDDLE")
        self.assertEqual((len(games), tile, basis), (6, "6 on Ahri", "on Ahri"))
        # too few in the lane / all games already → all games, no label
        self.assertEqual(lol_tool._scout_basis(ds, 0, "", "TOP")[1:3], ("", ""))
        all_mid = lol_tool._scout_basis(ds[:6], 0, "", "MIDDLE")
        self.assertEqual(all_mid[1], "6 as Mid")
        self.assertIn("their last 6 games, all as mid", all_mid[3])
        # the card: as support they aren't "Dies early"; in mid they are
        p = {"name": "A", "tag": "1", "ally": False, "cid": 3, "champ": "Lulu", "spells": []}
        data = {"prof": {}, "games": [], "ok": True, "deep": ds}
        sup = lol_tool._scout_card_model(p, data, source="in game", lane="UTILITY")
        mid = lol_tool._scout_card_model(dict(p, cid=4, champ="Zed"), data,
                                         source="in game", lane="MIDDLE")
        weak = lambda c: [t for t, _tile, _w in c["groups"]["weak"]]
        self.assertFalse(any(t.startswith("🪦") for t in weak(sup)))
        self.assertTrue(any(t.startswith("🪦") for t in weak(mid)))
        self.assertEqual(sup["basis"][0], "4 as Support")
        why = next(w for t, _tile, w in mid["groups"]["weak"] if t.startswith("🪦"))
        self.assertIn("6 games as mid", why)
        # a lobby has no picks: all games, no basis
        lob = lol_tool._scout_card_model(p, data, source="lobby", lane="UTILITY")
        self.assertNotIn("basis", lob)
        # in a lane they almost never play → an Off-role weak spot
        ds2 = [g("MIDDLE", 1, 0) for _ in range(9)] + [g("TOP", 5, 0)]
        top = lol_tool._scout_card_model(p, dict(data, deep=ds2), source="in game", lane="TOP")
        off = [(t, w) for t, _tile, w in top["groups"]["weak"] if t.startswith("🔀")]
        self.assertEqual(off[0][0], "🔀 Off-role (1 of 10 games as top)")
        self.assertIn("they mostly play mid", off[0][1])
        # and the painter shows which games, with a hover reason
        from scout_paint import ScoutPainter
        sp = ScoutPainter(None)
        sp.page({"width": 1400, "mode": "list", "cards": [sup], "bans": None, "hint": None})
        self.assertTrue(any(h[4] == "Based on 4 as Support" for h in sp.hits))

    def test_how_good_they_are_on_their_champion(self):
        """2026-12-12: 'I'm still not seeing how good they are at that
        particular champion' — the card leads with an ON <CHAMPION> strip."""
        DAY = 86_400_000
        now = 1_800_000_000_000
        def h(cid, win, k=5, d=5, a=5, ago=1):
            return {"cid": cid, "win": win, "k": k, "d": d, "a": a, "when": now - ago * DAY}
        # a main: 30 of 100 games on it, winning more and dying less than usual
        hist = ([h(99, i % 3 != 0, 8, 2, 6) for i in range(30)]
                + [h(1, i % 2 == 0) for i in range(70)])
        mast = {99: {"level": 44, "points": 499_872, "last": now - 3 * DAY}}
        line = lol_tool._scout_on_champ(99, "Lux", mast, hist, {"play": 34, "win": 20}, now)
        self.assertEqual(line["title"], "ON LUX")
        self.assertEqual(line["verdict"][:2], ["Main", "good"])
        self.assertIn("30 of their last 100 games", line["verdict"][2])
        items = {lab: (val, mood, why) for lab, val, mood, why in line["items"]}
        self.assertEqual(items["Mastery"][0], "44 · 500k")
        self.assertIn("last played 3 days ago", items["Mastery"][2])
        self.assertEqual(items["Games"][0], "30 of 100")
        self.assertEqual(items["WR"][:2], ("67%", "good"))
        self.assertIn("50% on their other champions", items["WR"][2])
        self.assertEqual(items["KDA"][:2], ("7.0", "good"))
        self.assertEqual(items["Ranked"][:2], ("34g 59%", "good"))
        self.assertNotIn("Last", items)
        # a one-trick
        line = lol_tool._scout_on_champ(99, "Lux", {}, [h(99, True)] * 12, None, now)
        self.assertEqual(line["verdict"][0], "One-trick")
        # first time: no mastery, never in their history
        line = lol_tool._scout_on_champ(99, "Lux", {}, [h(1, True)] * 20, None, now)
        self.assertEqual(line["verdict"][:2], ["First time", "bad"])
        self.assertIn("first time", line["verdict"][2])
        # a little mastery, not played lately → New to it + rusty
        old = {99: {"level": 2, "points": 3_000, "last": now - 200 * DAY}}
        line = lol_tool._scout_on_champ(99, "Lux", old, [h(1, True)] * 20, None, now)
        self.assertEqual(line["verdict"][:2], ["New to it", "bad"])
        items = {lab: (val, mood) for lab, val, mood, _w in line["items"]}
        self.assertEqual(items["Last"], ("6 months ago", "bad"))
        # nothing read yet → nothing to show
        self.assertIsNone(lol_tool._scout_on_champ(99, "Lux", None, None, None, now))
        self.assertIsNone(lol_tool._scout_on_champ(0, "", {}, [], None, now))

    def test_champion_record_sources(self):
        g = {"mapId": 11, "queueId": 420, "gameDuration": 1829, "gameId": 7,
             "gameCreation": 123,
             "participants": [{"championId": 99, "stats": {
                 "win": True, "kills": 3, "deaths": 1, "assists": 9,
                 "totalMinionsKilled": 150, "neutralMinionsKilled": 12}}]}
        self.assertEqual(lol_tool._mh_light(g),
                         {"gid": "7", "cid": 99, "win": True, "k": 3, "d": 1, "a": 9,
                          "cs": 162, "dur": 1829, "when": 123})
        self.assertIsNone(lol_tool._mh_light(dict(g, mapId=12)))           # ARAM
        self.assertIsNone(lol_tool._mh_light(dict(g, queueId=850)))        # bots
        self.assertIsNone(lol_tool._mh_light(dict(g, gameDuration=200)))   # remake
        self.assertIsNone(lol_tool._mh_light({}))
        m = lol_tool._scout_mastery_map([
            {"championId": 99, "championLevel": 44, "championPoints": 499872,
             "lastPlayTime": 5}, {"bad": 1}])
        self.assertEqual(m, {99: {"level": 44, "points": 499872, "last": 5}})
        # the card uses the client's mastery + history and op.gg's season record
        dd = MagicMock()
        dd.find_id_fuzzy.return_value = 99
        data = {"prof": {"pool_all": [{"id": 99, "name": "Lux", "play": 10, "win": 7}]},
                "games": [], "ok": True, "deep": [],
                "mastery": {99: {"level": 10, "points": 120_000, "last": 0}},
                "hist": [{"cid": 99, "win": True, "k": 1, "d": 1, "a": 1, "when": 0}] * 4}
        c = lol_tool._scout_card_model({"name": "Foe", "tag": "NA1", "champ": "Lux"},
                                       data, (), dd, source="champ select", lane="MIDDLE")
        items = {lab: val for lab, val, _m, _w in c["champ_line"]["items"]}
        self.assertEqual(c["champ_line"]["verdict"][0], "Experienced")
        self.assertEqual((items["Mastery"], items["Games"], items["Ranked"]),
                         ("10 · 120k", "4 of 4", "10g 70%"))
        # painted as a strip whose parts explain themselves on hover
        from scout_paint import ScoutPainter
        sp = ScoutPainter(None)
        for W in (700, 1400):
            sp.page({"width": W, "mode": "list", "cards": [c], "bans": None, "hint": None})
            titles = [hh[4] for hh in sp.hits]
            self.assertIn("Experienced on Lux", titles)
            self.assertTrue(any(t.startswith("Mastery on Lux") for t in titles))

    def test_duo_tags_say_why(self):
        roster = [{"name": "A", "tag": "1"}, {"name": "B", "tag": "2"}]
        g = [{"gid": i} for i in range(1, 5)]
        out = lol_tool.App._scout_duo_tags(roster, {("A", "1"): {"games": g},
                                                    ("B", "2"): {"games": g}})
        tag = out[("A", "1")][0][0]
        self.assertEqual(tag, "🤝 Duo with B (4 games)")
        self.assertIn("4 of the same recent games", tag.why)

    def test_scoutable_filters(self):
        ok = {"mapId": 11, "queueId": 420, "gameDuration": 1500}
        self.assertTrue(lol_tool._mh_scoutable(ok))
        self.assertFalse(lol_tool._mh_scoutable(dict(ok, mapId=12)))          # ARAM
        self.assertFalse(lol_tool._mh_scoutable(dict(ok, queueId=850)))       # bots
        self.assertFalse(lol_tool._mh_scoutable(dict(ok, gameDuration=200)))  # remake

    def test_fetch_reads_client_history_and_reuses_games(self):
        import threading
        games = {gid: _mh_game(gid=gid, me=1) for gid in (11, 12)}
        lst = {"games": {"games": [
            {"gameId": 11, "mapId": 11, "queueId": 420, "gameDuration": 1800},
            {"gameId": 99, "mapId": 12, "queueId": 450, "gameDuration": 1100},
            {"gameId": 12, "mapId": 11, "queueId": 710, "gameDuration": 1800}]}}
        calls = []

        def get(ep, timeout=5, params=None):
            calls.append(ep)
            if ep.startswith("/lol-summoner/v1/alias/lookup"):
                return _FakeResp(200, {"puuid": "P-me"} if params == {
                    "gameName": "Foe", "tagLine": "NA1"} else {})
            if "/products/lol/P-me/matches" in ep:
                return _FakeResp(200, lst)
            gid = int(ep.rsplit("/", 1)[1])
            if "/game-timelines/" in ep:
                return _FakeResp(200, games[gid][1])
            return _FakeResp(200, games[gid][0])

        class Host:
            _scout_mh_get = lol_tool.App._scout_mh_get
            _scout_deep_fetch = lol_tool.App._scout_deep_fetch
        h = Host()
        h._lcu = MagicMock()
        h._lcu.get.side_effect = get
        h._scout_mh_sem = threading.BoundedSemaphore(4)
        h._scout_mh_games = {}
        ds = h._scout_deep_fetch("Foe", "NA1")
        self.assertEqual([d["gid"] for d in ds], ["11", "12"])   # ARAM skipped
        self.assertFalse(any("/99" in c for c in calls))
        n = len(calls)
        h._scout_deep_fetch("Foe", "NA1")
        self.assertEqual(len(calls) - n, 2)       # lookup + list; games cached
        h._lcu = None
        self.assertEqual(h._scout_deep_fetch("Foe", "NA1"), [])


# ═══════════════════════════════════════════════════════════════════════════════
# The painted Scouting page (scout_paint) — lanes, the page picture, and the
# in-game hold: new player data only during the loading screen.
class _FreezeHost:
    """Enough of App for the render queue and the loading-screen hold."""
    _render_scouting     = lol_tool.App._render_scouting
    _scout_check_loading = lol_tool.App._scout_check_loading
    _scout_unfreeze      = lol_tool.App._scout_unfreeze
    _scout_view_cache    = lol_tool.App._scout_view_cache
    _scout_copy_cache    = lol_tool.App._scout_copy_cache
    _scout_pending       = lol_tool.App._scout_pending
    _scout_force_refresh = lol_tool.App._scout_force_refresh
    _scout_fill_snapshot = lol_tool.App._scout_fill_snapshot
    _scout_entry_done    = staticmethod(lol_tool.App._scout_entry_done)

    def __init__(self, loaded=False):
        self.loaded = loaded
        self.scheduled = []
        self.kicked = []
        self._scout_canvas = object()
        self._scout_render_job = None
        self._scout_frozen = False
        self._scout_snapshot = None
        self._scout_saw_loading = False
        self._scout_source = "in game"
        self._scout_assets = None
        self._scout_roster = [{"name": "A", "tag": "1", "ally": True},
                              {"name": "B", "tag": "2", "ally": False}]
        self._scout_cache = {("A", "1"): {"prof": {}, "deep": [], "hist": [], "mastery": {}},
                             ("B", "2"): {"prof": {}, "deep": [], "hist": [], "mastery": {}}}

    def _scout_game_loaded(self):
        return self.loaded

    def _scout_kick_fetch(self, name, tag):
        self.kicked.append(name)

    def _scout_paint_kick(self):
        pass

    def after(self, ms, fn=None):
        self.scheduled.append(fn)
        return "job"


class TestPaintedScouting(unittest.TestCase):

    # ── lanes ──
    def test_lanes_follow_riot_positions(self):
        hints = [{"pos": p} for p in ("UTILITY", "TOP", "BOTTOM", "JUNGLE", "MIDDLE")]
        self.assertEqual(lol_tool._scout_assign_lanes(hints),
                         ["UTILITY", "TOP", "BOTTOM", "JUNGLE", "MIDDLE"])

    def test_lanes_worked_out_without_positions(self):
        hints = [{"spells": [4, 14], "roles": {"MIDDLE": 1.0}},
                 {"spells": [4, 7], "classes": ["Marksman"]},
                 {"spells": [4, 11], "classes": ["Fighter"]},     # smite wins
                 {"spells": [4, 3], "classes": ["Support"]},
                 {"spells": [4, 12], "classes": ["Fighter"]}]
        self.assertEqual(lol_tool._scout_assign_lanes(hints),
                         ["MIDDLE", "BOTTOM", "JUNGLE", "UTILITY", "TOP"])
        self.assertEqual(lol_tool._scout_assign_lanes([{}, {}]), [None, None])
        self.assertEqual(lol_tool._scout_assign_lanes([]), [])

    def test_role_shares_from_history(self):
        data = {"deep": [{"role": "MIDDLE", "champ_id": 7}] * 3 + [{"role": "TOP", "champ_id": 1}],
                "games": [{"pos": "MID", "champ": "LeBlanc"}, {"pos": "ADC", "champ": "Jinx"}]}
        roles, croles = lol_tool._scout_role_shares(data, cid=7, champ_name="LeBlanc")
        self.assertAlmostEqual(roles["MIDDLE"], 3.5 / 5)
        self.assertAlmostEqual(roles["BOTTOM"], 0.5 / 5)
        self.assertAlmostEqual(croles["MIDDLE"], 1.0)

    def test_avg_rank_and_rank_corner(self):
        self.assertEqual(lol_tool._scout_avg_rank(
            [{"tier": "GOLD", "division": 2}, {"tier": "PLATINUM", "division": "IV"}, {}]),
            "avg Gold I")
        self.assertEqual(lol_tool._scout_avg_rank([{"tier": "MASTER"}]), "avg Master")
        self.assertEqual(lol_tool._scout_avg_rank([{}]), "")
        r = lol_tool._scout_rank_model({"tier": "MASTER", "division": 1, "lp": 120,
                                        "wins": 60, "losses": 40})
        self.assertEqual((r["label"], r["lp"], r["sub_short"]), ("Master", "120 LP", "60% WR · 100g"))
        self.assertEqual(lol_tool._scout_rank_model({"level": 40})["label"], "Unranked")

    # ── the picture ──
    def _card(self, name, ally, lane, **kw):
        c = {"name": name, "tag": "NA1", "ally": ally, "me": False, "bot": False,
             "lane": lane, "spells": [4, 11], "state": "ready", "cid": 0,
             "champ_note": "", "rank": {"tier": "GOLD", "label": "Gold II", "lp": "41 LP",
                                        "sub": "52% WR · 80 games", "sub_short": "52% WR · 80g"},
             "pool": [{"cid": 0, "name": "Ahri", "wr": 0.6, "games": 20}],
             "form": [True, False, True], "loading_deep": False,
             "stats": [("KDA", "3.1", "good"), ("DEATHS <10M", "2.0", "bad")],
             "groups": {"weak": ["🎁 Gives first blood"], "strong": ["🛡 Hard to kill"],
                        "info": ["🤝 Duo with Bob"]}}
        c.update(kw)
        return c

    def test_page_paints_every_mode(self):
        from scout_paint import ScoutPainter
        sp = ScoutPainter(None)
        rows = [(self._card(f"A{i}", True, l), self._card(f"E{i}", False, l), l)
                for i, l in enumerate(lol_tool.SCOUT_LANES)]
        teams = sp.page({"width": 900, "mode": "teams", "rows": rows,
                         "teams": {"ally": "avg Gold II", "enemy": ""}})
        self.assertEqual((teams.mode, teams.width), ("RGB", 900))
        one = sp.page({"width": 900, "mode": "teams", "rows": rows[:1]})
        self.assertGreater(teams.height, one.height * 3)
        lst = sp.page({"width": 700, "mode": "list",
                       "cards": [self._card("Me", True, "MIDDLE", me=True),
                                 self._card("Bot", True, None, bot=True, state="bot"),
                                 self._card("New", True, None, state="fetching")],
                       "bans": {"items": [{"cid": 0, "name": "Zed", "frac": 1.0,
                                           "why": "Foe plays him 40% of games"}],
                                "note": "weighted", "empty": ""},
                       "hint": None})
        self.assertEqual(lst.width, 700)
        empty = sp.page({"width": 640, "mode": "empty", "empty": "Nobody to scout yet."})
        self.assertEqual(empty.width, 640)
        # the same card is painted once and reused
        c = self._card("A", True, "TOP")
        self.assertIs(sp.card(c, 400), sp.card(dict(c), 400))
        for lane in lol_tool.SCOUT_LANES:
            self.assertIsNotNone(sp.lane_icon(lane, 24).getbbox())

    def test_page_fits_the_window_without_scrolling(self):
        from scout_paint import ScoutPainter, MAX_LEVEL
        sp = ScoutPainter(None)
        many = {"weak": ["🎁 Gives first blood", "💀 Dies early", "🎯 Gets solo-killed"],
                "strong": ["🛡 Hard to kill", "🌾 Farms well"],
                "info": ["🤝 Duo with Bob", "🌙 Night owl"]}
        rows = [(self._card(f"A{i}", True, l, groups=many),
                 self._card(f"E{i}", False, l, groups=many), l)
                for i, l in enumerate(lol_tool.SCOUT_LANES)]
        levels = []
        for W, H in ((660, 480), (1680, 830), (2320, 1190)):
            m = {"width": W, "height": H, "mode": "teams", "rows": rows}
            lv = sp.fit_level(m, W, H)
            levels.append(lv)
            img = sp.page(m)
            self.assertEqual(img.size, (W, H))          # fills the canvas, never taller
        self.assertEqual(levels, sorted(levels))        # more room → more detail
        self.assertLess(levels[0], levels[-1])
        self.assertLessEqual(levels[-1], MAX_LEVEL)
        # a window too small for even the leanest level still paints (level 0)
        tiny = {"width": 500, "height": 150, "mode": "teams", "rows": rows}
        self.assertEqual(sp.fit_level(tiny, 500, 150), 0)
        self.assertGreater(sp.page(tiny).height, 150)
        # no height known yet → full detail
        self.assertEqual(sp.fit_level({"width": 900, "mode": "teams", "rows": rows}, 900, 0),
                         MAX_LEVEL)

    def _rows(self, groups=None):
        many = groups or {
            "weak": [["🎁 Gives first blood (4 of 10)", None, "In their last 10 games: gave up first blood 4 times."],
                     ["🪦 Dies early", None, "1.9 deaths before 10 minutes."]],
            "strong": [["🛡 Hard to kill", None, "3.1 deaths per game."]],
            "info": [["🤝 Duo with Bob (4 games)", None, "Bob was in 4 of the same games."],
                     ["🌙 Night owl", None, "6 of their last 10 games started late."]]}
        return [(self._card(f"A{i}", True, l, groups=many),
                 self._card(f"E{i}", False, l, groups=many), l)
                for i, l in enumerate(lol_tool.SCOUT_LANES)]

    def test_full_screen_zooms_the_text(self):
        """2026-12-11: full screen spread ~10 px text over empty cards. A big
        window now zooms the page; a small one keeps the display's scale."""
        from scout_paint import ScoutPainter, ZOOM_FLOOR_LEVEL, ZOOM_MAX
        sp = ScoutPainter(None)
        rows = self._rows()
        small = {"width": 708, "height": 543, "mode": "teams", "rows": rows}
        self.assertEqual(sp.page(small).size, (708, 543))
        self.assertEqual(sp.s, 1.0)
        big = {"width": 2300, "height": 1250, "mode": "teams", "rows": rows}
        img = sp.page(big)
        self.assertEqual(img.size, (2300, 1250))        # still fits, no scrolling
        self.assertGreaterEqual(sp.s, 1.4)
        self.assertLessEqual(sp.s, ZOOM_MAX)
        self.assertGreaterEqual(sp._level, ZOOM_FLOOR_LEVEL)
        # the zoom stops where cards would turn compact (too narrow)
        wide_short = {"width": 1400, "height": 1400, "mode": "teams", "rows": rows}
        sp.page(wide_short)
        self.assertLessEqual(sp.s, 1400 / (2 * 600 + 52) + 1e-6)
        # on a high-DPI display the zoom is on top of the display scale
        sp.page(dict(small, scale=1.5, width=1062, height=815))
        self.assertGreaterEqual(sp.s, 1.5)

    def test_tag_pills_carry_their_reason(self):
        from scout_paint import ScoutPainter
        sp = ScoutPainter(None)
        img = sp.page({"width": 2300, "height": 1250, "mode": "teams", "rows": self._rows()})
        titles = {h[4]: h[5] for h in sp.hits}
        self.assertEqual(titles.get("Gives first blood (4 of 10)"),
                         "In their last 10 games: gave up first blood 4 times.")
        for x0, y0, x1, y1, _t, _w in sp.hits:
            self.assertTrue(0 <= x0 < x1 <= img.width and 0 <= y0 < y1 <= img.height)
        # enemy cards' pills are on the right half
        self.assertTrue(any(h[0] > img.width / 2 for h in sp.hits))
        self.assertTrue(any(h[2] < img.width / 2 for h in sp.hits))
        # a '+N' pill lists the tags it hides, with their reasons
        lots = {"weak": [], "strong": [],
                "info": [[f"🌙 A long note number {i}", None, f"reason {i}"] for i in range(12)]}
        tight = sp.page({"width": 900, "height": 700, "mode": "teams", "rows": self._rows(lots)})
        more = [h for h in sp.hits if h[4].endswith(" more")]
        self.assertTrue(more)
        self.assertIn(":", more[0][5])
        self.assertTrue(tight.size)
        # old two-item and plain-string tags still paint
        sp.page({"width": 900, "mode": "teams", "rows": self._rows(
            {"weak": ["🎁 Gives first blood"], "strong": [["🛡 Hard to kill", None]], "info": []})})

    def test_hovering_a_tag_shows_why(self):
        class Canvas:                                  # just enough of tk.Canvas
            def __init__(self):
                self.items, self.n = {}, 0
            def _add(self, kind, box, tags, **kw):
                self.n += 1
                self.items[self.n] = dict(kind=kind, box=list(box), tags=tags, **kw)
                return self.n
            def create_text(self, x, y, anchor, text, width, tags, **kw):
                w = min(width, 7 * len(text))
                lines = -(-7 * len(text) // width)
                return self._add("text", (x, y, x + w, y + 16 * lines), tags, text=text)
            def create_rectangle(self, x0, y0, x1, y1, tags, **kw):
                return self._add("rect", (x0, y0, x1, y1), tags)
            def bbox(self, i):
                return tuple(self.items[i]["box"])
            def move(self, tag, dx, dy):
                for it in self.items.values():
                    if it["tags"] == tag:
                        it["box"] = [it["box"][0] + dx, it["box"][1] + dy,
                                     it["box"][2] + dx, it["box"][3] + dy]
            def tag_lower(self, *_a):
                pass
            def delete(self, tag):
                self.items = {k: v for k, v in self.items.items() if v["tags"] != tag}
            def find(self):
                return sorted(self.items)
            canvasx = canvasy = staticmethod(lambda v: v)
            winfo_width = staticmethod(lambda: 800)
            winfo_height = staticmethod(lambda: 400)
        cv = Canvas()
        h = types.SimpleNamespace(_scout_canvas=cv, _scout_hits=[], _scout_zoom=1.5,
                                  _scout_tip_for=None, _scout_mouse=None)
        for n in ("_scout_hover", "_scout_tip_hide", "_scout_leave"):
            setattr(h, n, types.MethodType(getattr(lol_tool.App, n), h))
        why = "In their last 10 games: 2.0 deaths before 10 minutes per game."
        h._scout_hits = [(100, 350, 220, 372, "Dies early (2.0 deaths <10m, usual 1.2)", why)]
        h._scout_hover(50, 50)                        # not on a tag
        self.assertEqual(cv.find(), [])
        h._scout_hover(150, 360)
        items = cv.find()
        self.assertEqual(len(items), 3)               # box, title, reason
        self.assertIn(why, [cv.items[i].get("text") for i in items])
        box = next(cv.items[i]["box"] for i in items if cv.items[i]["kind"] == "rect")
        self.assertLessEqual(box[3], 350)             # no room below → above the pill
        self.assertTrue(0 <= box[0] and box[2] <= 800 and box[1] >= 0)
        for i in items:                               # the text sits inside the box
            x0, y0, x1, y1 = cv.items[i]["box"]
            self.assertTrue(box[0] <= x0 and x1 <= box[2] and box[1] <= y0 and y1 <= box[3])
        h._scout_hover(151, 361)                      # same tag: kept, not redrawn
        self.assertEqual(cv.find(), items)
        h._scout_hits[0] = (100, 50, 220, 72) + h._scout_hits[0][4:]
        h._scout_hover(150, 60)                       # room below → under the pill
        box = next(v["box"] for v in cv.items.values() if v["kind"] == "rect")
        self.assertGreaterEqual(box[1], 72)
        h._scout_leave()
        self.assertEqual(cv.find(), [])

    # ── the loading-screen hold ──
    def test_page_freezes_when_the_loading_screen_ends(self):
        h = _FreezeHost(loaded=False)
        h._scout_check_loading()                       # loading screen showing
        self.assertTrue(h._scout_saw_loading)
        self.assertFalse(h._scout_frozen)
        h.loaded = True
        h._scout_check_loading()
        self.assertTrue(h._scout_frozen)
        # data that lands after the loading screen stays off the page
        h._scout_cache[("B", "2")]["deep"] = ["late"]
        self.assertEqual(h._scout_view_cache()[("B", "2")]["deep"], [])
        h.scheduled.clear()
        h._render_scouting()                           # a fetch finishing
        self.assertEqual(h.scheduled, [])
        h._render_scouting(force=True)                 # resize / Refresh
        self.assertEqual(len(h.scheduled), 1)
        # Refresh in game shows what arrived since, without refetching
        h._scout_render_job = None
        h._scout_force_refresh()
        self.assertEqual(h._scout_view_cache()[("B", "2")]["deep"], ["late"])
        self.assertEqual(h.kicked, [])
        # game over → live again
        h._scout_unfreeze()
        self.assertFalse(h._scout_frozen)
        self.assertIs(h._scout_view_cache(), h._scout_cache)

    def test_a_lookup_finishing_mid_game_updates_its_card(self):
        """2026-12-12: Briar's card stayed 'looking them up' 32 minutes into
        the game until Refresh. A lookup still running when the loading
        screen ended now fills in its card; complete cards stay held."""
        h = _FreezeHost(loaded=False)
        h._scout_check_loading()
        del h._scout_cache[("B", "2")]                  # B's lookup still running
        h.loaded = True
        h._scout_check_loading()
        self.assertTrue(h._scout_frozen)
        self.assertNotIn(("B", "2"), h._scout_view_cache())
        h.scheduled.clear()
        h._scout_cache[("B", "2")] = {"prof": {"tier": "GOLD"}, "deep": None}   # op.gg in
        h._render_scouting()
        self.assertEqual(len(h.scheduled), 1)
        self.assertEqual(h._scout_view_cache()[("B", "2")]["prof"], {"tier": "GOLD"})
        h._scout_render_job = None
        h.scheduled.clear()
        h._render_scouting()                            # nothing new: no repaint
        self.assertEqual(h.scheduled, [])
        h._scout_cache[("B", "2")] = {"prof": {"tier": "GOLD"}, "deep": ["d"],
                                      "hist": [], "mastery": {}}               # all in
        h._render_scouting()
        self.assertEqual(len(h.scheduled), 1)
        self.assertEqual(h._scout_view_cache()[("B", "2")]["deep"], ["d"])
        # once complete, the card is held like the rest
        h._scout_render_job = None
        h.scheduled.clear()
        h._scout_cache[("B", "2")] = dict(h._scout_cache[("B", "2")], deep=["again"])
        h._scout_cache[("A", "1")] = dict(h._scout_cache[("A", "1")], deep=["x"])
        h._render_scouting()
        self.assertEqual(h.scheduled, [])
        self.assertEqual(h._scout_view_cache()[("B", "2")]["deep"], ["d"])
        self.assertEqual(h._scout_view_cache()[("A", "1")]["deep"], [])

    def test_started_mid_game_fills_once_then_holds(self):
        h = _FreezeHost(loaded=True)                   # loading screen missed
        h._scout_cache[("B", "2")]["deep"] = None       # still arriving
        h._scout_check_loading()
        self.assertFalse(h._scout_frozen)
        h._scout_cache[("B", "2")]["deep"] = []
        h._scout_check_loading()
        self.assertTrue(h._scout_frozen)

    # ── rosters carry lanes and spells ──
    def test_rosters_carry_position_and_spells(self):
        host = _ScoutHost({
            "/lol-champ-select/v1/session": {
                "myTeam": [{"summonerId": 1, "championId": 22, "assignedPosition": "middle",
                            "spell1Id": 4, "spell2Id": 14}],
                "theirTeam": []},
            "/lol-summoner/v1/summoners/1": {"gameName": "Me", "tagLine": "NA1"}})
        p = host._scout_champselect_roster()[0]
        self.assertEqual((p["pos"], p["spells"], p["cid"]), ("middle", [4, 14], 22))

        class InGame(_ScoutHost):
            _scout_ingame_roster = lol_tool.App._scout_ingame_roster
        host = InGame({
            "/lol-gameflow/v1/session": {"gameData": {
                "teamOne": [{"summonerId": 1, "puuid": "p1", "selectedPosition": "JUNGLE",
                             "championId": 64}],
                "teamTwo": [{"summonerId": 2, "puuid": "p2", "selectedPosition": "TOP",
                             "championId": 58}],
                "playerChampionSelections": [
                    {"puuid": "p1", "championId": 64, "spell1Id": 4, "spell2Id": 11},
                    {"puuid": "p2", "championId": 58, "spell1Id": 12, "spell2Id": 4}]}},
            "/lol-summoner/v1/current-summoner": {"summonerId": 1},
            "/lol-summoner/v1/summoners/1": {"gameName": "Me", "tagLine": "NA1"},
            "/lol-summoner/v1/summoners/2": {"gameName": "Foe", "tagLine": "NA1"}})
        got = {p["name"]: (p["ally"], p["pos"], p["spells"], p["cid"])
               for p in host._scout_ingame_roster()}
        self.assertEqual(got, {"Me": (True, "JUNGLE", [4, 11], 64),
                               "Foe": (False, "TOP", [12, 4], 58)})


class _GoldHost:
    """Enough of App for the gold panel's model."""
    _gold_model      = lol_tool.App._gold_model
    _gold_lane_hint  = lol_tool.App._gold_lane_hint
    _scout_copy_cache = lol_tool.App._scout_copy_cache

    def __init__(self, costs):
        self._gold_lanes_key, self._gold_lanes = None, {}
        self._scout_cache = {}
        dd = MagicMock()
        dd.find_id_fuzzy.return_value = None
        dd.tags.return_value = []
        dd.item_costs.return_value = costs
        self.ddragon = dd


def _live(name, champ, team, pos="", items=(), spells=("Flash", "Ignite")):
    return {"riotId": f"{name}#NA1", "riotIdGameName": name, "riotIdTagLine": "NA1",
            "championName": champ, "team": team, "position": pos, "level": 9,
            "items": [{"itemID": i, "count": n, "price": p} for i, n, p in items],
            "summonerSpells": {"summonerSpellOne": {"displayName": spells[0]},
                               "summonerSpellTwo": {"displayName": spells[1]}}}


class TestGoldDiff(unittest.TestCase):
    COSTS = {3078: 3333, 1055: 450, 2055: 75, 3340: 0, 6692: 3100}

    def test_item_gold_full_cost_times_stack(self):
        import gold_overlay as go
        p = {"items": [{"itemID": 3078, "count": 1, "price": 400},     # combine price ignored
                       {"itemID": 1055, "count": 2, "price": 450},     # a stack counts twice
                       {"itemID": 2055, "count": 2, "price": 75,       # control wards and
                        "consumable": True},                           # potions don't count
                       {"itemID": 2003, "count": 3, "price": 50, "consumable": True},
                       {"itemID": 3340, "count": 1, "price": 0},       # trinket
                       {"itemID": 9999, "count": 1, "price": 1200}]}   # unknown → game's price
        self.assertEqual(go.item_gold(p, self.COSTS), 3333 + 900 + 0 + 1200)
        self.assertEqual(go.item_gold({}, self.COSTS), 0)
        self.assertEqual(go.item_gold(p, {}), 400 + 900 + 0 + 1200)

    def test_gold_labels(self):
        import gold_overlay as go
        self.assertEqual(go.fmt_gold(12345), "12.3k")
        self.assertEqual(go.fmt_gold(850), "850")
        self.assertEqual(go.fmt_gold(1200, sign=True), "+1.2k")
        self.assertEqual(go.fmt_gold(-300, sign=True), "-300")
        self.assertEqual(go.fmt_gold(0, sign=True), "0")

    def test_rows_pair_lane_opponents_from_my_side(self):
        import gold_overlay as go
        players = [_live("Me", "Ahri", "CHAOS", "MIDDLE", [(6692, 1, 0)]),
                   _live("Top", "Darius", "CHAOS", "TOP", [(1055, 1, 0)]),
                   _live("Foe", "Zed", "ORDER", "MIDDLE", [(3078, 1, 0)]),
                   _live("FoeTop", "Garen", "ORDER", "TOP", [(1055, 1, 0), (2055, 2, 0)])]
        lanes = {go.riot_id(p): p["position"] for p in players}
        m = go.build_model(players, "Me#NA1", self.COSTS, lanes)
        self.assertEqual([r["lane"] for r in m["rows"]], ["TOP", "MIDDLE"])
        top, mid = m["rows"]
        self.assertEqual((mid["ally"]["champ"], mid["enemy"]["champ"]), ("Ahri", "Zed"))
        self.assertTrue(mid["ally"]["me"])
        self.assertEqual(mid["diff"], 3100 - 3333)          # I'm behind my laner
        self.assertEqual(top["diff"], 450 - 600)
        self.assertEqual((m["ally_total"], m["enemy_total"]), (3550, 3933))
        self.assertEqual(m["diff"], 3550 - 3933)
        # spectating / unknown me → ORDER is the left side
        self.assertEqual(go.my_team(players, ""), "ORDER")

    def test_without_lanes_pairs_by_gold_rank(self):
        import gold_overlay as go
        players = [_live("A", "Ahri", "ORDER", items=[(1055, 1, 0)]),
                   _live("B", "Jinx", "ORDER", items=[(6692, 1, 0)]),
                   _live("C", "Zed", "CHAOS", items=[(3078, 1, 0)])]
        m = go.build_model(players, "A#NA1", self.COSTS, {}, pair_by_lane=False)
        self.assertEqual([(r["ally"] or {}).get("champ") for r in m["rows"]], ["Jinx", "Ahri"])
        self.assertEqual(m["rows"][0]["enemy"]["champ"], "Zed")
        self.assertIsNone(m["rows"][1]["enemy"])
        self.assertEqual(m["rows"][1]["diff"], 450)

    def test_spell_ids_from_live_names(self):
        import gold_overlay as go
        p = {"summonerSpells": {
            "summonerSpellOne": {"displayName": "Flash",
                                 "rawDisplayName": "GeneratedTip_SummonerSpell_SummonerFlash_DisplayName"},
            "summonerSpellTwo": {"displayName": "Unleashed Smite",
                                 "rawDisplayName": "GeneratedTip_SummonerSpell_S5_SummonerSmiteDuel_DisplayName"}}}
        self.assertEqual(go.spell_ids(p, lol_tool.SPELL_IMG), [4, 11])
        p = {"summonerSpells": {"summonerSpellOne": {"displayName": "Teleport"},
                                "summonerSpellTwo": {"displayName": "Ignite"}}}
        self.assertEqual(go.spell_ids(p, lol_tool.SPELL_IMG), [12])   # Ignite is 'Dot'

    def test_lanes_without_positions_follow_smite(self):
        host = _GoldHost(self.COSTS)
        players = [_live("Me", "Ahri", "ORDER", items=[(1055, 1, 0)]),
                   _live("Jg", "Vi", "ORDER", items=[(6692, 1, 0)], spells=("Smite", "Flash")),
                   _live("Foe", "Zed", "CHAOS", items=[(3078, 1, 0)]),
                   _live("FoeJg", "Lee Sin", "CHAOS", spells=("Flash", "Smite"))]
        m = host._gold_model({"allPlayers": players, "activePlayer": {"riotId": "Me#NA1"},
                              "gameData": {"mapNumber": 11}})
        jg = next(r for r in m["rows"] if r["lane"] == "JUNGLE")
        self.assertEqual((jg["ally"]["champ"], jg["enemy"]["champ"]), ("Vi", "Lee Sin"))
        # positions win over everything else
        players[0]["position"], players[2]["position"] = "TOP", "TOP"
        m = host._gold_model({"allPlayers": players, "activePlayer": {"riotId": "Me#NA1"},
                              "gameData": {"mapNumber": 11}})
        top = next(r for r in m["rows"] if r["lane"] == "TOP")
        self.assertEqual((top["ally"]["champ"], top["enemy"]["champ"]), ("Ahri", "Zed"))
        # ARAM: no lanes, pairs by gold; Arena: nothing to compare
        m = host._gold_model({"allPlayers": players, "gameData": {"mapNumber": 12}})
        self.assertIsNone(m["rows"][0]["lane"])
        self.assertIsNone(host._gold_model({"allPlayers": players,
                                            "gameData": {"mapNumber": 30}}))

    def test_arrow_points_at_the_bigger_spender_on_the_board(self):
        import gold_overlay as go
        # the board has blue side (ORDER) on the left, whichever side we are
        self.assertTrue(go.points_left(500, "ORDER"))     # we're ahead, we're left
        self.assertFalse(go.points_left(-500, "ORDER"))
        self.assertFalse(go.points_left(500, "CHAOS"))    # we're ahead, we're right
        self.assertTrue(go.points_left(-500, "CHAOS"))

    def test_colour_runs_red_through_grey_to_green(self):
        import gold_overlay as go
        red, grey, green = go.tone(-9999), go.tone(0), go.tone(9999)
        self.assertGreater(red[0], red[1])                 # red
        self.assertGreater(green[1], green[0])             # green
        self.assertEqual(grey, (160, 155, 140))       # League's grey-gold
        # deeper the bigger the gap
        g = [go.tone(v)[1] - go.tone(v)[0] for v in (0, 500, 1200, 2500)]
        self.assertEqual(g, sorted(g))
        r = [go.tone(-v)[0] - go.tone(-v)[1] for v in (0, 500, 1200, 2500)]
        self.assertEqual(r, sorted(r))

    def test_badges_sit_in_their_lane_rows(self):
        import gold_overlay as go
        players = [_live(f"A{i}", "Ahri", "CHAOS", lane, [(1055, 1, 0)])
                   for i, lane in enumerate(go.LANES)] + \
                  [_live(f"E{i}", "Zed", "ORDER", lane, [(6692, 1, 0)])
                   for i, lane in enumerate(go.LANES)]
        lanes = {go.riot_id(p): p["position"] for p in players}
        m = go.build_model(players, "A2#NA1", self.COSTS, lanes)
        self.assertEqual(m["side"], "CHAOS")
        bp = go.BoardPainter(None, 1.0)
        pic, ox, oy = bp.column(m, 100)
        self.assertEqual(pic.mode, "RGBA")
        body, bh = bp.sizes(100)
        tip = bp.tip(bh)
        self.assertEqual(ox, pic.width // 2)
        self.assertLess(bh, 30)
        for i in range(5):     # in the band along the top of each row, clear of the icons
            y = oy + int(i * 100 + 100 * go.BAND)
            self.assertGreater(pic.getpixel((ox, y))[3], 150)
            self.assertEqual(pic.getpixel((ox, oy + i * 100 + 60))[3], 0)
        # the team badge sits above the divider's top (under the kill counter)
        self.assertGreater(pic.getpixel((ox, oy - int(100 * go.TEAM_UP)))[3], 150)
        self.assertEqual(pic.getpixel((ox, pic.height - 1))[3], 0)
        # we're behind and the enemy (ORDER) is on the left: the box is centred
        # on the divider and only the tip sticks out, to the left
        y = oy + int(100 * go.BAND)
        self.assertGreater(pic.getpixel((ox - body // 2 - tip // 2, y))[3], 100)   # tip
        self.assertEqual(pic.getpixel((ox + body // 2 + tip // 2, y))[3], 0)       # nothing right
        self.assertGreater(pic.getpixel((ox + body // 2 - 2, y))[3], 150)          # box edge

    def test_finds_the_scoreboard_divider(self):
        import gold_overlay as go
        from PIL import Image, ImageDraw
        strip = Image.new("RGB", (41, 900), (14, 16, 20))
        d = ImageDraw.Draw(strip)
        d.line((20, 250, 20, 650), fill=(58, 38, 28), width=3)     # the divider
        for y in (330, 410, 490, 570):                              # row lines cross it
            d.line((0, y, 40, y), fill=(40, 44, 52), width=2)
        d.line((5, 100, 5, 130), fill=(90, 90, 90), width=2)        # a short stray line
        x, top, bottom = go.find_divider(strip, 200)
        self.assertLessEqual(abs(x - 20), 1)          # on the 3-px line
        self.assertLessEqual(abs(top - 250), 2)
        self.assertLessEqual(abs(bottom - 650), 2)
        self.assertIsNone(go.find_divider(strip, 500))              # too short → not it
        self.assertIsNone(go.find_divider(Image.new("RGB", (41, 900), (20, 20, 20)), 100))
        # placement from a found divider, else the fallback fractions
        self.assertEqual(go.board_in((0, 0, 2560, 1440), (1280, 410, 920)), (1280, 410, 102.0))
        cx, top, row = go.board_in((0, 0, 1920, 1080))
        self.assertEqual((cx, top, round(row)), (960, 347, 113))

    def test_tab_is_a_bindable_key(self):
        self.assertEqual(lol_tool._overlay_parse_combo("Tab"), ([], 0x09))
        self.assertEqual(lol_tool.DEFAULT_CONFIG["goldDiffKey"], "Tab")

    def test_overlay_toggle_is_on_by_default_and_syncs(self):
        self.assertIs(lol_tool.DEFAULT_CONFIG["goldDiffEnabled"], True)
        host = MagicMock()
        host.cfg = {"goldDiffEnabled": True}
        host._gold_diff_var.get.return_value = True
        with patch.object(lol_tool, "save_config") as saved:
            lol_tool.App._set_gold_overlay(host, False)     # e.g. from the tray
        self.assertIs(host.cfg["goldDiffEnabled"], False)
        saved.assert_called_once_with(host.cfg)
        host._gold_diff_var.set.assert_called_once_with(False)   # checkbox follows
        host._tray.update_menu.assert_called_once()              # tray tick follows


class TestQuietWhenIdle(unittest.TestCase):
    """With no client the tool used to log an error every 3 s and the overlay
    trace every 0.6 s (6 MB in 12 h, 2026-12-09)."""

    def test_overlay_trace_only_logs_changes(self):
        ov = lol_tool.LCUOverlay.__new__(lol_tool.LCUOverlay)
        ov._phase = ""
        ov._app = MagicMock()
        ov._app.cfg = {"overlayEnabled": True}
        ov._win = MagicMock()
        with patch.object(lol_tool, "_dbg") as dbg:
            for _ in range(5):
                ov._traced_refresh()
            self.assertEqual(dbg.call_count, 2)          # phase + withdraw, once
            ov._phase = "Lobby"
            ov._find_lcu = lambda: None
            ov._traced_refresh()
            self.assertGreater(dbg.call_count, 2)        # a change is logged

    def test_scouting_waits_for_a_client(self):
        host = MagicMock()
        host._connected = False
        calls = []

        def fake_sleep(sec):
            calls.append(sec)
            if len(calls) >= 3:
                raise SystemExit
        with patch.object(lol_tool.time, "sleep", fake_sleep), \
                patch.object(lol_tool, "_dbg") as dbg:
            with self.assertRaises(SystemExit):
                lol_tool.App._watch_scouting(host)
        host._lcu.get.assert_not_called()
        dbg.assert_not_called()


class TestDodge(unittest.TestCase):
    """2026-12-09, on two PCs: after someone dodged, automation stopped — no
    auto-accept, no ban, no pick in the next champ select."""

    def _engine(self):
        state = {"phase": "ChampSelect", "cs": None}

        def get(ep, *a, **k):
            if ep == "/lol-gameflow/v1/gameflow-phase":
                return _FakeResp(200, state["phase"])
            if ep == "/lol-gameflow/v1/session":
                return _FakeResp(200, {"phase": state["phase"], "gameData": {"queue": {}}})
            if ep == "/lol-champ-select/v1/session":
                return _FakeResp(200, state["cs"]) if state["cs"] else _FakeResp(404)
            return _FakeResp(404)
        lcu = MagicMock()
        lcu.get.side_effect = get
        cfg = {"autoAccept": True, "acceptDelay": 0, "autoBan": False, "autoPick": False,
               "autoPrePick": False, "autoRunes": False, "autoSpells": False,
               "autoItems": False}
        logs = []
        eng = lol_tool.AutoEngine(lcu, lambda: cfg, logs.append)
        eng._handle_invites = lambda c: None
        eng._handle_party_ready = lambda: None
        eng._log_champ_select_debug = lambda: None
        return eng, lcu, state, logs

    @staticmethod
    def _cs(gid):
        return {"gameId": gid, "localPlayerCellId": 0, "myTeam": [], "theirTeam": [],
                "actions": [], "bans": {}, "timer": {"phase": "BAN_PICK"}}

    def _accepted(self, lcu):
        return any(c[0][0] == "/lol-matchmaking/v1/ready-check/accept"
                   for c in lcu.post.call_args_list)

    def test_a_leftover_session_after_a_dodge_does_not_pin_champ_select(self):
        eng, lcu, state, _ = self._engine()
        state["cs"] = self._cs(111)
        eng._tick()
        self.assertEqual(eng._last_phase, "ChampSelect")
        eng._done_actions.add(1)                    # our ban in the dodged select
        # someone dodges: back in queue, but the dead session still answers
        for ph in ("Matchmaking", "Lobby", "ReadyCheck"):
            state["phase"] = ph
            eng._tick()
            self.assertEqual(eng._last_phase, ph)
        self.assertTrue(self._accepted(lcu))        # the queue pop is accepted
        state["phase"], state["cs"] = "ChampSelect", self._cs(222)
        eng._tick()
        self.assertEqual(eng._last_phase, "ChampSelect")
        self.assertNotIn(1, eng._done_actions)      # the new select starts fresh

    def test_a_missed_phase_change_still_starts_the_new_select_fresh(self):
        eng, lcu, state, logs = self._engine()
        state["cs"] = self._cs(111)
        eng._tick()
        eng._done_actions.update({1, 2})
        state["cs"] = self._cs(222)                 # never saw it leave ChampSelect
        eng._tick()
        self.assertEqual(eng._done_actions, set())
        self.assertTrue(any("starting fresh" in m for m in logs))

    def test_a_lying_lobby_phase_during_a_real_champ_select_is_still_overridden(self):
        eng, lcu, state, _ = self._engine()
        state["phase"], state["cs"] = "Lobby", self._cs(333)   # never confirmed
        eng._tick()
        self.assertEqual(eng._last_phase, "ChampSelect")

    def test_matchmaking_and_ready_check_are_never_overridden(self):
        eng, lcu, state, _ = self._engine()
        state["cs"] = self._cs(444)
        for ph in ("Matchmaking", "ReadyCheck"):
            state["phase"] = ph
            eng._tick()
            self.assertEqual(eng._last_phase, ph)


# ═══════════════════════════════════════════════════════════════════════════════
class TestPickSuggestions(unittest.TestCase):
    """Champ select: what to pick, from your role's patch numbers, the lane
    matchup, your own record, your allies' picks and what the team lacks."""

    NAMES = {103: "Ahri", 157: "Yasuo", 238: "Zed", 134: "Syndra", 254: "Vi",
             86: "Garen", 222: "Jinx", 54: "Malphite"}

    class _DD:
        def __init__(self, names):
            self.n = names
        def find_id_fuzzy(self, name):
            return next((c for c, v in self.n.items() if v == name), None)
        def name(self, c):
            return self.n.get(int(c), f"Champion {c}")
        def tags(self, c):
            return ["Tank"] if int(c) == 54 else []

    def _meta(self):
        rec = {"data": {"positions": {
            "mid": [{"champion": "Ahri", "role_rate": 0.96, "win_rate": 0.50, "tier": 2, "play": 2500},
                    {"champion": "Yasuo", "role_rate": 0.5, "win_rate": 0.49, "tier": 3, "play": 2000},
                    {"champion": "Zed", "role_rate": 0.8, "win_rate": 0.50, "tier": 2, "play": 1800},
                    {"champion": "Syndra", "role_rate": 0.9, "win_rate": 0.51, "tier": 1, "play": 900}],
            "jungle": [{"champion": "Vi", "role_rate": 0.95, "win_rate": 0.51, "tier": 2, "play": 900}],
            "top": [{"champion": "Garen", "role_rate": 0.9, "win_rate": 0.52, "tier": 1, "play": 1600},
                    {"champion": "Malphite", "role_rate": 0.8, "win_rate": 0.53, "tier": 1, "play": 1900}],
            "adc": [{"champion": "Jinx", "role_rate": 0.95, "win_rate": 0.51, "tier": 2, "play": 3000}],
            "support": []}}}
        return lol_tool._draft_parse_meta(rec, self._DD(self.NAMES))

    def _mine(self):
        hist = ([{"cid": 103, "win": True}] * 7 + [{"cid": 103, "win": False}] * 3)
        return {"hist": hist, "mastery": {103: {"points": 300_000}}}

    def _data(self):
        return {"meta": self._meta(),
                "champ": {(103, "mid"): {"wr": 0.50, "vs": {238: (430, 188)}},
                          (157, "mid"): {"wr": 0.49, "vs": {238: (300, 165)}}},
                "dmg": {103: "AP", 157: "AD", 254: "AD", 86: "AD", 222: "AD"},
                "syn": {(254, "jungle", "mid"): {103: (1499, 0.52)}}}

    def _state(self, **kw):
        st = {"pos": "mid", "hover": 0, "picks": [157],
              "allies": [{"cid": 254, "pos": "jungle"}, {"cid": 86, "pos": ""},
                         {"cid": 222, "pos": "adc"}],
              "enemies": [{"cid": 238, "pos": ""}, {"cid": 0, "pos": ""}],
              "taken": [], "pickable": None, "cands": [157, 103]}
        st.update(kw)
        return st

    def test_parsers(self):
        meta = self._meta()
        self.assertAlmostEqual(meta["mid"][103]["rr"], 0.96)
        self.assertEqual(meta["top"][54]["tier"], 1)
        g = lol_tool._draft_parse_guide({"data": {
            "summary": {"positions": [{"name": "TOP", "stats": {"win_rate": 0.53}},
                                      {"name": "MID", "stats": {"win_rate": 0.4969}}]},
            "counters": [{"champion_id": 517, "play": 157, "win": 70},
                         {"champion_id": "bad"}],
            "summoner_spells": [{"play": 3000, "win": 1550}, {"play": 269, "win": 135}],
            "lane_advantage_champion": "EVEN", "opponent_champion_tip": "Charm after his E."}},
            "mid")
        self.assertAlmostEqual(g["wr"], 0.4969)          # the asked role, not the first
        self.assertEqual(g["vs"], {517: (157, 70)})
        self.assertEqual((g["games"], g["wins"]), (3269, 1685))
        self.assertEqual((g["adv"], g["tip"]), ("EVEN", "Charm after his E."))
        self.assertEqual(lol_tool._draft_pos("middle"), "mid")
        self.assertEqual(lol_tool._draft_pos("UTILITY"), "support")
        self.assertEqual(lol_tool._draft_pos("adc"), "adc")
        self.assertEqual(lol_tool._draft_pos(""), "")

    def test_enemy_lanes_are_guessed_from_role_rates(self):
        meta = self._meta()
        self.assertEqual(lol_tool._draft_guess_lanes([238, 86], meta), {238: "mid", 86: "top"})
        # a known lane is respected and taken
        got = lol_tool._draft_guess_lanes([238, 86], meta, {86: "mid"})
        self.assertEqual(got[86], "mid")
        self.assertNotEqual(got[238], "mid")

    def test_candidates_are_your_champions_for_the_role(self):
        meta = self._meta()
        got = lol_tool._draft_candidates("mid", [157], self._mine(), meta,
                                         pickable={103, 157, 134}, taken={134})
        self.assertEqual(got, [157, 103])          # Syndra taken, Zed not owned
        got = lol_tool._draft_candidates("mid", [157], self._mine(), meta, hover=103)
        self.assertEqual(got[:2], [103, 157])      # your hover first
        self.assertIn(134, got)                    # short list: the role's best fill in

    def test_suggestions_weigh_lane_you_allies_and_team(self):
        res = lol_tool._draft_suggest(self._state(), self._data(), self._mine(),
                                      self.NAMES.get, self._DD(self.NAMES).tags)
        self.assertEqual(res["opp"]["name"], "Zed")
        self.assertTrue(res["opp"]["sure"])
        self.assertEqual([e["name"] for e in res["items"]], ["Ahri", "Yasuo"])
        ahri = {p[0]: p for p in res["items"][0]["parts"]}
        self.assertLess(ahri["Lane"][1], -5)                    # 44% into Zed
        self.assertIn("against Zed over 430 games", ahri["Lane"][2])
        self.assertAlmostEqual(ahri["You"][1], 5.5, places=1)   # 7-3, 300k mastery
        self.assertIn("7 wins, 3 losses", ahri["You"][2])
        self.assertAlmostEqual(ahri["Allies"][1], 1.0, places=1)
        self.assertIn("with Vi 52%", ahri["Allies"][2])
        self.assertEqual(ahri["Team"][1], 2.5)
        self.assertIn("adds magic", ahri["Team"][2])
        self.assertTrue(ahri["Team"][2][0].isupper())
        yas = {p[0]: p for p in res["items"][1]["parts"]}
        self.assertGreater(yas["Lane"][1], 5)
        self.assertEqual(yas["You"][1], -5.0)
        self.assertEqual(yas["Team"][1], -2.5)
        self.assertIn("armor", yas["Team"][2])
        self.assertAlmostEqual(res["items"][0]["score"], 3.26, places=1)
        # the matchup's own (bigger) sample wins over the table, with op.gg's call + tip
        d = self._data()
        d["match"] = {(103, 238, "mid"): {"games": 2460, "wins": 1262, "adv": "Zed",
                                          "tip": "Hold E until he Ws in."}}
        res = lol_tool._draft_suggest(self._state(), d, self._mine(), self.NAMES.get)
        ahri = next(e for e in res["items"] if e["cid"] == 103)
        lane = next(p for p in ahri["parts"] if p[0] == "Lane")
        self.assertIn("51% against Zed over 2,460 games", lane[2])
        self.assertIn("Zed has the upper hand", lane[2])
        self.assertGreater(lane[1], 0)
        self.assertEqual(ahri["tip"], "Hold E until he Ws in.")
        # no table row and the matchup not fetched yet → loading, not "no data"
        d = self._data()
        d["champ"][(103, "mid")]["vs"] = {}
        res = lol_tool._draft_suggest(self._state(), d, self._mine(), self.NAMES.get)
        self.assertEqual(res["loading"], 1)
        self.assertTrue(any(p[2].startswith("Loading Ahri against Zed")
                            for e in res["items"] for p in e["parts"]))
        # not loaded yet → counted as pending, not scored
        res = lol_tool._draft_suggest(self._state(cands=[157, 103, 134]), self._data(),
                                      self._mine(), self.NAMES.get)
        self.assertEqual(res["pending"], 1)
        # no enemy picked: no lane part; a tank helps a team without one
        d = self._data()
        d["champ"][(54, "mid")] = {"wr": 0.5, "vs": {}}
        res = lol_tool._draft_suggest(self._state(enemies=[], cands=[54]), d, self._mine(),
                                      self.NAMES.get, self._DD(self.NAMES).tags)
        self.assertIsNone(res["opp"])
        parts = {p[0]: p for p in res["items"][0]["parts"]}
        self.assertNotIn("Lane", parts)
        self.assertIn("No tank on your team", parts["Team"][2])

    def test_your_hover_is_always_shown(self):
        d = self._data()
        for c in (134, 54, 86):
            d["champ"][(c, "mid")] = {"wr": 0.56, "vs": {}}
        res = lol_tool._draft_suggest(self._state(hover=157, cands=[157, 103, 134, 54, 86]),
                                      d, self._mine(), self.NAMES.get, n=2)
        self.assertEqual(len(res["items"]), 2)
        self.assertTrue(any(e["hover"] and e["cid"] == 157 for e in res["items"]))

    def _session(self, my_done=False):
        return {"localPlayerCellId": 2,
                "myTeam": [{"cellId": 0, "championId": 254, "assignedPosition": "jungle"},
                           {"cellId": 2, "championId": 0, "championPickIntent": 103,
                            "assignedPosition": "middle"},
                           {"cellId": 1, "championId": 0, "championPickIntent": 222,
                            "assignedPosition": "bottom"}],
                "theirTeam": [{"cellId": 5, "championId": 238}, {"cellId": 6, "championId": 0}],
                "bans": {"myTeamBans": [55], "theirTeamBans": [64]},
                "actions": [[{"type": "pick", "actorCellId": 0, "completed": True, "championId": 254},
                             {"type": "pick", "actorCellId": 2, "completed": my_done,
                              "championId": 103}]]}

    def test_state_from_the_champ_select_session(self):
        st = lol_tool.App._draft_state_from_session(
            self._session(), {"middle": {"picks": [157, 103]}}, [103, 157])
        self.assertEqual(st["pos"], "mid")
        self.assertEqual(st["hover"], 103)
        self.assertFalse(st["locked"])
        self.assertEqual(st["taken"], [55, 64, 238, 254])
        self.assertEqual([(a["cid"], a["pos"]) for a in st["allies"]], [(254, "jungle"), (222, "adc")])
        self.assertEqual([e["cid"] for e in st["enemies"]], [238, 0])
        self.assertEqual(st["picks"], [157, 103])
        self.assertEqual(st["pickable"], [103, 157])
        self.assertTrue(lol_tool.App._draft_state_from_session(self._session(True))["locked"])
        self.assertIsNone(lol_tool.App._draft_state_from_session({"localPlayerCellId": 9,
                                                                  "myTeam": []}))

    def _host(self, state):
        import types as _t
        h = _t.SimpleNamespace(_draft_state=state, _draft_data=self._data(),
                               _draft_busy=True, ddragon=self._DD(self.NAMES),
                               _draft_kick=lambda: None)
        h._draft_mine = lambda: self._mine()
        h._draft_cands_now = lambda st=None: lol_tool.App._draft_cands_now(h, st)
        return h

    def test_page_block_and_hover_reasons(self):
        st = self._state(cands=None, picks=[157], hover=0)
        h = self._host(st)
        b = lol_tool.App._draft_model(h)
        self.assertIn("Mid", b["sub"])
        self.assertIn("vs Zed", b["sub"])
        names = [e["name"] for e in b["items"]]
        self.assertEqual(names[:2], ["Ahri", "Yasuo"])
        ahri = b["items"][0]
        self.assertEqual(ahri["score"], "+3")
        self.assertEqual(ahri["mood"], "good")
        self.assertEqual(ahri["chips"][0][0], "Lane")      # biggest part first
        self.assertIn("Team +2.5:", ahri["tip"])
        self.assertIsNone(lol_tool.App._draft_model(self._host(dict(st, locked=True))))
        from scout_paint import ScoutPainter
        sp = ScoutPainter(None)
        for W in (700, 1400):
            sp.page({"width": W, "mode": "list", "cards": [], "picks": b})
            hits = [hh for hh in sp.hits if hh[4].startswith("Ahri:")]
            self.assertEqual(len(hits), 1, W)
            self.assertIn("Lane", hits[0][5])
            self.assertIn("Click to select Ahri in the client.", hits[0][5])
            self.assertEqual(hits[0][6], ("pick", b["items"][0]["cid"]))   # a click hovers it
        # empty block still paints
        sp.page({"width": 700, "mode": "list", "cards": [],
                 "picks": {"items": [], "sub": "Mid", "note": "", "empty": "Loading op.gg data…"}})

    def test_your_open_pick_action(self):
        S = self._session()
        S["actions"][0][1]["id"] = 7
        act = lol_tool.App._draft_pick_action(S)
        self.assertEqual(act["id"], 7)
        self.assertIsNone(lol_tool.App._draft_pick_action(self._session(True)))   # locked
        self.assertIsNone(lol_tool.App._draft_pick_action({"localPlayerCellId": None}))
        self.assertIsNone(lol_tool.App._draft_pick_action(None))
        # the one in progress wins over a later one
        S["actions"].append([{"type": "pick", "actorCellId": 2, "completed": False,
                              "isInProgress": True, "id": 9}])
        self.assertEqual(lol_tool.App._draft_pick_action(S)["id"], 9)

    def _select_host(self, session, patch_ok=True, pickable=None):
        import types as _t
        S = self

        class R:
            def __init__(self, code, body=None):
                self.status_code, self._b, self.text = code, body, ""
            def json(self):
                return self._b

        class LCU:
            def __init__(self):
                self.patches = []
            def get(self, path):
                return R(200, session) if path.endswith("/session") else R(404)
            def patch(self, path, body):
                self.patches.append((path, body))
                return R(204 if patch_ok else 500)

        lcu = LCU()
        eng = lol_tool.AutoEngine(lcu, lambda: {}, lambda m: None)
        eng._get_pickable_ids = lambda: set(pickable if pickable is not None else range(1000))
        logs = []
        h = _t.SimpleNamespace(_lcu=lcu, _engine=eng, ddragon=S._DD(S.NAMES),
                               cfg={"autoPick": True}, log=logs.append,
                               _draft_state=None, after=lambda ms, f: None,
                               _render_scouting=lambda: None,
                               _draft_read=lambda: {"hover": 157})
        h._draft_pick_action = lol_tool.App._draft_pick_action
        h._draft_state_from_session = lol_tool.App._draft_state_from_session
        return h, lcu, eng, logs

    def test_clicking_a_suggestion_hovers_it_in_the_client(self):
        S = self._session()
        S["actions"][0][1].update(id=7, isInProgress=True)
        h, lcu, eng, logs = self._select_host(S)
        lol_tool.App._draft_select(h, 157, "Yasuo")
        self.assertEqual(len(lcu.patches), 1)
        path, body = lcu.patches[0]
        self.assertTrue(path.endswith("/actions/7"))
        self.assertEqual(body["championId"], 157)
        self.assertFalse(body["completed"])                 # hover only, never a lock
        self.assertEqual(eng._user_pick[7], 157)            # auto-pick locks this one
        self.assertIn("Selected Yasuo", logs[-1])
        self.assertEqual(h._draft_state, {"hover": 157})    # shown right away

    def test_a_taken_or_refused_champion_is_not_selected(self):
        S = self._session()
        S["actions"][0][1]["id"] = 7
        h, lcu, eng, logs = self._select_host(S)
        lol_tool.App._draft_select(h, 238, "Zed")            # the enemy has it
        self.assertEqual(lcu.patches, [])
        self.assertIn("banned, taken or not owned", logs[-1])
        h, lcu, eng, logs = self._select_host(S, pickable={103})
        lol_tool.App._draft_select(h, 157, "Yasuo")           # not owned
        self.assertEqual(lcu.patches, [])
        h, lcu, eng, logs = self._select_host(self._session(True))
        lol_tool.App._draft_select(h, 157, "Yasuo")           # already locked in
        self.assertEqual(lcu.patches, [])
        self.assertIn("no pick of yours is open", logs[-1])
        h, lcu, eng, logs = self._select_host(S, patch_ok=False)
        eng._user_pick[7] = 103
        lol_tool.App._draft_select(h, 157, "Yasuo")           # the client said no
        self.assertEqual(eng._user_pick[7], 103)             # your earlier choice stands
        self.assertIn("didn't accept", logs[-1])

    def test_champ_select_opens_the_scouting_tab_until_you_lock(self):
        import types as _t
        shown = []
        locked = [None]
        h = _t.SimpleNamespace(after=lambda ms, f: f(), _show_page=shown.append,
                               _my_locked_champion=lambda: locked[0])
        go = lambda ph: lol_tool.App._on_phase_change(h, ph)
        go("Lobby"); go("Matchmaking"); go("ReadyCheck")
        self.assertEqual(shown, [])
        go("ChampSelect")
        self.assertEqual(shown, ["Scouting"])
        go("ChampSelect")                       # no re-switch if you moved away
        self.assertEqual(shown, ["Scouting"])
        go("GameStart"); go("EndOfGame"); go("Lobby")
        locked[0] = "Ahri"                       # (re)started with your pick already locked
        go("ChampSelect")
        self.assertEqual(shown, ["Scouting"])

    def test_click_on_the_page_goes_to_the_tile_under_it(self):
        import types as _t, threading as _th
        got, done = [], _th.Event()
        cv = _t.SimpleNamespace(canvasx=lambda v: v, canvasy=lambda v: v)
        h = _t.SimpleNamespace(_scout_canvas=cv, _scout_hits=[
            (0, 0, 100, 50, "Dies early", "why"),                       # a tag: no click
            (0, 60, 200, 160, "Ahri: +3 overall", "tip", ("pick", 103))])
        h._draft_select = lambda cid, name: (got.append((cid, name)), done.set())
        lol_tool.App._scout_click(h, 10, 10)
        self.assertFalse(done.wait(0.2))
        lol_tool.App._scout_click(h, 50, 100)
        self.assertTrue(done.wait(2))
        self.assertEqual(got, [(103, "Ahri")])


class TestAutofillMastery(unittest.TestCase):
    """op.gg Auto-fill: champion mastery fills a role when ranked data is short."""
    IDS = {"Garen": 86, "Darius": 122, "Ahri": 103, "Lux": 99, "Lee Sin": 64,
           "Jinx": 222, "Thresh": 412, "Yasuo": 157, "Sett": 875}

    class _DD:
        def __init__(self, ids):
            self.ids, self.names = ids, {v: k for k, v in ids.items()}
        def find_id(self, n):
            return self.ids.get(n)
        def name(self, c):
            return self.names.get(c, "")

    META = ('LaneMeta(Positions([Top("Garen",0.95),Top("Darius",0.9),Top("Sett",0.6),'
            'Top("Yasuo",0.25)],[Top("Ahri",0.95),Top("Yasuo",0.7),Top("Lux",0.3)],'
            '[Top("Lee Sin",0.9)],[Top("Jinx",0.95)],[Top("Thresh",0.9),Top("Lux",0.6),'
            'Top("Sett",0.3)]))')

    def test_ranked_first_then_mastery_up_to_three(self):
        rates = {86: {"top": .95}, 122: {"top": .9}, 875: {"top": .6, "utility": .3},
                 157: {"middle": .7, "top": .25}, 103: {"middle": .95},
                 99: {"utility": .6, "middle": .3}, 64: {"jungle": .9},
                 222: {"bottom": .95}, 412: {"utility": .9}}
        mastery = {157: 400_000, 99: 300_000, 875: 200_000, 412: 90_000, 86: 50_000, 64: 0}
        plan = lol_tool._autofill_role_picks(
            {"top": [122], "middle": [103, 157, 99, 1, 2, 3]}, rates, mastery)
        self.assertEqual(plan["top"], ([122, 157, 875], [157, 875]))   # mastery order, fits top
        self.assertEqual(plan["middle"][1], [])                        # enough ranked: untouched
        self.assertEqual(plan["middle"][0], [103, 157, 99, 1, 2])      # still at most 5
        self.assertEqual(plan["utility"], ([99, 875, 412], [99, 875, 412]))
        self.assertEqual(plan["jungle"], ([], []))                     # no points on Lee Sin
        self.assertEqual(plan["bottom"], ([], []))
        # a champion's own main role always fits, even under the 20% bar
        plan = lol_tool._autofill_role_picks({}, {7: {"top": .15, "middle": .1}}, {7: 10})
        self.assertEqual(plan["top"][0], [7])
        self.assertEqual(plan["middle"][0], [])

    def _run(self, profile, hist="", mastery=()):
        import types as _t
        bodies = []

        def post(body, timeout=15, on_retry=None):
            bodies.append(body["params"]["name"])
            return {"lol_get_summoner_profile": profile,
                    "lol_list_lane_meta_champions": self.META,
                    "lol_list_summoner_matches": hist}[body["params"]["name"]]

        class R:
            status_code = 200
            def json(self):
                return [{"championId": c, "championPoints": p, "championLevel": 1}
                        for c, p in mastery]

        logs, status = [], []
        h = _t.SimpleNamespace(
            _lcu=_t.SimpleNamespace(get=lambda path: R()),
            ddragon=self._DD(self.IDS), cfg={"roleChampions": {}}, log=logs.append,
            _refresh_all=lambda: None, request_icon_prefetch=lambda: None)
        h._opgg_role = lol_tool.App._opgg_role
        with patch.object(lol_tool, "_opgg_post", post), \
                patch.object(lol_tool, "save_config"):
            res = lol_tool.App._opgg_fetch(h, "Me", "NA1", "na",
                                           lambda m, c=None: status.append(m))
            if res is not None:
                lol_tool.App._opgg_apply(h, *res, True, False,
                                         _t.SimpleNamespace(destroy=lambda: None))
        picks = {r: v["picks"] for r, v in h.cfg["roleChampions"].items()}
        return res, picks, logs, status

    def test_no_ranked_games_fills_every_role_from_mastery(self):
        res, picks, logs, status = self._run(
            "Summoner(most_champions=null)",
            mastery=[(157, 500_000), (86, 300_000), (99, 200_000), (412, 100_000),
                     (64, 80_000), (222, 70_000), (103, 60_000), (875, 50_000)])
        self.assertIsNotNone(res)
        self.assertIn("filling picks from champion mastery", status[-1])
        self.assertEqual(picks["top"], [157, 86, 875])        # Yasuo plays top 25%
        self.assertEqual(picks["middle"], [157, 99, 103])
        self.assertEqual(picks["utility"], [99, 412, 875])
        self.assertEqual(picks["jungle"], [64])
        self.assertEqual(picks["bottom"], [222])
        self.assertTrue(any("not enough ranked games for Top" in l for l in logs))

    def test_some_ranked_games_are_kept_first(self):
        profile = ('ChampionStat(86,12,8,4,null,"Garen"),'
                   'ChampionStat(103,9,5,4,null,"Ahri"),ChampionStat(99,7,4,3,null,"Lux")')
        res, picks, logs, status = self._run(profile, mastery=[(122, 900_000), (875, 1)])
        self.assertEqual(picks["top"], [86, 122, 875])        # ranked Garen, then mastery
        self.assertEqual(picks["middle"], [103])               # no mastery champ fits mid
        self.assertEqual(picks["utility"], [99, 875])          # ranked Lux, then Sett

    def test_nothing_at_all_says_so(self):
        res, picks, logs, status = self._run("Summoner(most_champions=null)")
        self.assertIsNone(res)
        self.assertIn("no champion mastery", status[-1])
        self.assertEqual(picks, {})


class TestShopFix(unittest.TestCase):
    """League's saved shop size cuts off the Item Sets tab: the tool clears it."""

    def _persisted(self):
        return {"description": "x", "files": [
            {"name": "Game.cfg", "sections": [
                {"name": "HUD", "settings": [
                    {"name": "GlobalScale", "value": "1.0000"},
                    {"name": "ItemShopPrevX", "value": "531"},
                    {"name": "ItemShopResizeWidth", "value": "264"},
                    {"name": "ShopScale", "value": "0.4444"},
                    {"name": "MinimapScale", "value": "2.0700"}]},
                {"name": "ItemShop", "settings": [
                    {"name": "NativeOffsetX", "value": "0.0437"}]}]},
            {"name": "Input.ini", "sections": [
                {"name": "HUD", "settings": [{"name": "ShopScale", "value": "keep"}]}]}]}

    def test_persisted_settings_lose_only_the_shop_size(self):
        d = self._persisted()
        gone = lol_tool._shop_fix_persisted(d)
        self.assertEqual(gone, {"ItemShopPrevX": "531", "ItemShopResizeWidth": "264",
                                "ShopScale": "0.4444"})
        hud = [x["name"] for x in d["files"][0]["sections"][0]["settings"]]
        self.assertEqual(hud, ["GlobalScale", "MinimapScale"])
        self.assertEqual(d["files"][0]["sections"][1]["settings"][0]["value"], "0.0437")
        self.assertEqual(d["files"][1]["sections"][0]["settings"][0]["value"], "keep")
        self.assertEqual(lol_tool._shop_fix_persisted(d), {})       # nothing left to do

    def test_game_cfg_loses_only_the_shop_size(self):
        cfg = ("[General]\r\nShopScale=9\r\n[HUD]\r\nGlobalScale=1.0000\r\n"
               "ShopScale=0.4444\r\nItemShopPrevY=5\r\nChatScale=100\r\n"
               "[ItemShop]\r\nNativeOffsetX=0.0437\r\n")
        text, gone = lol_tool._shop_fix_gamecfg(cfg)
        self.assertEqual(gone, {"ShopScale": "0.4444", "ItemShopPrevY": "5"})
        self.assertEqual(text, "[General]\r\nShopScale=9\r\n[HUD]\r\nGlobalScale=1.0000\r\n"
                               "ChatScale=100\r\n[ItemShop]\r\nNativeOffsetX=0.0437\r\n")

    def _host(self, root, phase="Lobby", connected=True):
        import types as _t
        logs = []
        h = _t.SimpleNamespace(_connected=connected, log=logs.append,
                               _engine=_t.SimpleNamespace(_last_phase=phase),
                               _lcu=_t.SimpleNamespace(install_dir=root))
        return h, logs

    def _install(self, td, age=120):
        cfg = Path(td) / "Config"
        cfg.mkdir()
        (cfg / "PersistedSettings.json").write_bytes(
            json.dumps(self._persisted(), indent=4).replace("\n", "\r\n").encode())
        (cfg / "game.cfg").write_bytes(b"[HUD]\r\nShopScale=0.4444\r\nChatScale=100\r\n")
        old = __import__("time").time() - age
        for f in cfg.iterdir():
            os.utime(f, (old, old))
        return cfg

    def test_cleared_only_when_safe(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._install(td)
            for phase, connected in (("GameStart", True), ("InProgress", True),
                                     ("EndOfGame", True), ("Lobby", False)):
                h, logs = self._host(td, phase, connected)
                self.assertEqual(lol_tool.App._shop_fix_once(h), {}, phase)
            self.assertIn(b"ShopScale", (cfg / "game.cfg").read_bytes())
        with tempfile.TemporaryDirectory() as td:
            cfg = self._install(td, age=2)                     # client just wrote it
            h, logs = self._host(td)
            self.assertEqual(lol_tool.App._shop_fix_once(h), {})

    def test_shop_opens_on_item_sets(self):
        d = self._persisted()
        self.assertEqual(lol_tool._shop_tab_persisted(d), "")      # added
        shop = d["files"][0]["sections"][1]["settings"]
        self.assertEqual(shop[-1], {"name": "CurrentTab", "value": "2"})
        self.assertIsNone(lol_tool._shop_tab_persisted(d))         # already there
        shop[-1]["value"] = "0"
        self.assertEqual(lol_tool._shop_tab_persisted(d), "0")     # Recommended -> Item Sets
        d = {"files": [{"name": "Game.cfg", "sections": [{"name": "HUD", "settings": []}]}]}
        lol_tool._shop_tab_persisted(d)
        self.assertEqual(d["files"][0]["sections"][1],
                         {"name": "ItemShop", "settings": [{"name": "CurrentTab", "value": "2"}]})
        f = lol_tool._shop_tab_gamecfg
        self.assertEqual(f("[ItemShop]\nX=1\nCurrentTab=0\n[Voice]\nCurrentTab=0\n"),
                         ("[ItemShop]\nX=1\nCurrentTab=2\n[Voice]\nCurrentTab=0\n", "0"))
        self.assertEqual(f("[ItemShop]\r\nCurrentTab=2\r\n"), ("[ItemShop]\r\nCurrentTab=2\r\n", None))
        self.assertEqual(f("[ItemShop]\r\nX=1\r\n"), ("[ItemShop]\r\nCurrentTab=2\r\nX=1\r\n", ""))
        self.assertEqual(f("[HUD]\nA=1"), ("[HUD]\nA=1\n[ItemShop]\nCurrentTab=2\n", ""))

    def test_each_part_can_be_turned_off(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._install(td)
            h, logs = self._host(td)
            h.cfg = {"fixShopItemSets": False, "shopOpenItemSets": True}
            gone = lol_tool.App._shop_fix_once(h)
            self.assertEqual(gone, {"CurrentTab": ""})
            self.assertIn(b"ShopScale=0.4444", (cfg / "game.cfg").read_bytes())
            self.assertEqual(logs, [])                          # no shop-size message
        with tempfile.TemporaryDirectory() as td:
            cfg = self._install(td)
            h, logs = self._host(td)
            h.cfg = {"fixShopItemSets": True, "shopOpenItemSets": False}
            gone = lol_tool.App._shop_fix_once(h)
            self.assertNotIn("CurrentTab", gone)
            self.assertNotIn(b"CurrentTab", (cfg / "game.cfg").read_bytes())
            h.cfg = {"fixShopItemSets": False, "shopOpenItemSets": False}
            self.assertEqual(lol_tool.App._shop_fix_once(h), {})

    def test_clears_both_files_and_says_so(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = self._install(td)
            h, logs = self._host(td, "ChampSelect")            # last chance before the game
            gone = lol_tool.App._shop_fix_once(h)
            self.assertEqual(gone["ShopScale"], "0.4444")
            raw = (cfg / "PersistedSettings.json").read_bytes()
            self.assertIn(b"\r\n", raw)                      # the client's line endings kept
            d = json.loads(raw)
            self.assertNotIn("ShopScale", [x["name"] for x in d["files"][0]["sections"][0]["settings"]])
            self.assertEqual((cfg / "game.cfg").read_bytes(),
                             b"[HUD]\r\nChatScale=100\r\n[ItemShop]\r\nCurrentTab=2\r\n")
            self.assertEqual(gone["CurrentTab"], "")                # wasn't set: now Item Sets
            self.assertIn("scale 0.4444", logs[-1])
            for f in cfg.iterdir():                            # nothing changes a second time
                os.utime(f, (1, 1))
            self.assertEqual(lol_tool.App._shop_fix_once(h, now=10_000), {})
            self.assertEqual(sorted(x.name for x in cfg.iterdir()),
                             ["PersistedSettings.json", "game.cfg"])   # no temp file left


class TestBlindPickRole(unittest.TestCase):
    """Blind pick / custom games assign no position: runes and items still
    need a role for op.gg."""

    def test_role_from_your_lists_then_op_gg(self):
        cfg = {"top": {"picks": [86, 133]}, "middle": {"picks": [133, 103]},
               "jungle": {"picks": [64]}}
        self.assertEqual(lol_tool._role_from_lists(133, cfg), "middle")   # highest on mid
        self.assertEqual(lol_tool._role_from_lists(86, cfg), "top")
        self.assertEqual(lol_tool._role_from_lists(999, cfg), "")
        meta = {"top": {133: {"rr": 0.7}}, "mid": {133: {"rr": 0.2}}, "adc": {222: {"rr": 0.9}}}
        self.assertEqual(lol_tool._role_from_meta(133, meta), "top")
        self.assertEqual(lol_tool._role_from_meta(222, meta), "bottom")
        self.assertEqual(lol_tool._role_from_meta(5, meta), "")
        self.assertEqual(lol_tool._role_from_meta(5, None), "")

    def _engine(self, cfg):
        logs = []
        eng = lol_tool.AutoEngine(MagicMock(), lambda: cfg, logs.append)
        eng._dd = MagicMock()
        eng._dd.name.side_effect = lambda c: {133: "Quinn", 7: "Leblanc"}.get(c, "?")
        return eng, logs

    def test_unassigned_role_is_chosen_once_per_champion(self):
        eng, logs = self._engine({"roleChampions": {"top": {"picks": [133]}}})
        with patch.object(lol_tool, "_opgg_post") as post:
            self.assertEqual(eng._role_for_unassigned(133), "top")
            self.assertEqual(eng._role_for_unassigned(133), "top")
            post.assert_not_called()                       # your lists were enough
        self.assertEqual(len(logs), 1)
        self.assertIn("Quinn is on your Top list", logs[0])

    def test_unlisted_champion_uses_op_gg_then_mid(self):
        eng, logs = self._engine({"roleChampions": {}})
        rec = {"data": {"positions": {"mid": [{"champion": "Leblanc", "role_rate": 0.9}]}}}
        eng._dd.find_id_fuzzy.side_effect = lambda n: 7 if n == "Leblanc" else 0
        with patch.object(lol_tool, "_opgg_post", return_value="x"), \
                patch.object(lol_tool, "_parse_opgg_record", return_value=rec):
            self.assertEqual(eng._role_for_unassigned(7), "middle")
            self.assertIn("op.gg's most-played role for Leblanc", logs[-1])
            self.assertEqual(eng._role_for_unassigned(8), "middle")   # nothing known: mid
            self.assertIn("no role data", logs[-1])

    def test_runes_import_asks_op_gg_with_the_chosen_role(self):
        eng, logs = self._engine({"roleChampions": {"top": {"picks": [133]}}})
        eng._dd.opgg_name.return_value = "quinn"
        seen = []
        eng._opgg_runes = lambda name, pos, mode: seen.append((name, pos, mode)) or None
        eng._lcu.get.return_value = MagicMock(status_code=404)
        with patch.object(lol_tool.time, "sleep"):
            eng._import_runes_spells(133, "", True, False)
        self.assertEqual(seen, [("quinn", "top", "ranked")])


class TestRunePageRoom(unittest.TestCase):
    """The client refuses a new rune page with "max pages reached" (laptop,
    2026-12-22): the tool overwrites its own page and frees a slot when full."""

    class FakeClient:
        def __init__(self, pages, limit, owned=None, max_custom=None):
            self.pages = [dict(x) for x in pages]
            self.owned = limit if owned is None else owned
            self.max_custom = limit if max_custom is None else max_custom
            self.calls, self.next_id, self.current = [], 900, None

        def _r(self, code, body=None, text=""):
            r = MagicMock(status_code=code, text=text)
            r.json.return_value = body
            return r

        def custom(self):
            return [x for x in self.pages if x.get("isDeletable")]

        def get(self, ep, **kw):
            if ep.endswith("/inventory"):
                return self._r(200, {"ownedPageCount": self.owned})
            return self._r(200, [dict(x) for x in self.pages])

        def post(self, ep, body=None):
            self.calls.append(("post", body["name"]))
            if len(self.custom()) >= self.max_custom:
                return self._r(400, None, '{"errorCode":"RPC_ERROR","message":"max pages reached"}')
            self.next_id += 1
            self.pages.append(dict(body, id=self.next_id, isDeletable=True, isEditable=True))
            return self._r(200, {})

        def put(self, ep, body=None):
            self.calls.append(("put", ep))
            if ep.endswith("/currentpage"):
                self.current = body
                return self._r(204)
            pid = int(ep.rsplit("/", 1)[1])
            for x in self.pages:
                if x["id"] == pid:
                    x.update(body)
            return self._r(200, {})

        def delete(self, ep):
            pid = int(ep.rsplit("/", 1)[1])
            self.calls.append(("delete", pid))
            self.pages = [x for x in self.pages if x["id"] != pid]
            return self._r(204)

    BUILTIN = [{"id": i, "name": f"Preset {i}", "isEditable": False, "isDeletable": False}
               for i in range(1, 6)]

    def _engine(self, client):
        logs = []
        eng = lol_tool.AutoEngine(client, lambda: {}, logs.append)
        return eng, logs

    def test_overwrites_its_own_page_without_needing_a_slot(self):
        c = self.FakeClient(self.BUILTIN + [
            {"id": 50, "name": "Auto: Quinn", "isEditable": True, "isDeletable": True},
            {"id": 51, "name": "My page", "isEditable": True, "isDeletable": True,
             "lastModifiedTime": 1}], limit=2)
        eng, logs = self._engine(c)
        r = eng._write_rune_page("Auto: Zed", 8100, 8000, [1, 2, 3, 4, 5, 6, 7, 8, 9])
        self.assertEqual(r.status_code, 200)
        self.assertEqual([x["name"] for x in c.custom()], ["Auto: Zed", "My page"])
        self.assertEqual(c.current, 50)
        self.assertNotIn("post", [k for k, _ in c.calls])

    def test_wrong_slot_count_still_gets_a_page(self):
        # The client reports more slots than it allows (the laptop case).
        c = self.FakeClient(self.BUILTIN + [
            {"id": 60, "name": "Old page", "isEditable": True, "isDeletable": True,
             "lastModifiedTime": 5},
            {"id": 61, "name": "Older page", "isEditable": True, "isDeletable": True,
             "lastModifiedTime": 2}], limit=2, owned=20)
        eng, logs = self._engine(c)
        r = eng._write_rune_page("Auto: Zed", 8100, 8000, [1, 2, 3, 4, 5, 6, 7, 8, 9])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(sorted(x["name"] for x in c.custom()), ["Auto: Zed", "Old page"])
        self.assertIn(("delete", 61), c.calls)               # the least recently changed
        self.assertIn('replaced your page "Older page"', logs[-1])

    def test_built_in_pages_do_not_count_against_the_limit(self):
        c = self.FakeClient(self.BUILTIN + [
            {"id": 70, "name": "Mine", "isEditable": True, "isDeletable": True}], limit=3)
        eng, logs = self._engine(c)
        self.assertFalse(eng._make_rune_room())               # 1 of 3 used: nothing deleted
        eng._write_rune_page("Auto: Zed", 8100, 8000, [1, 2, 3, 4, 5, 6, 7, 8, 9])
        self.assertEqual(sorted(x["name"] for x in c.custom()), ["Auto: Zed", "Mine"])
        self.assertNotIn("delete", [k for k, _ in c.calls])

    def test_no_deletable_page_gives_the_error_back(self):
        c = self.FakeClient(self.BUILTIN, limit=0)
        eng, logs = self._engine(c)
        r = eng._write_rune_page("Auto: Zed", 8100, 8000, [1, 2, 3, 4, 5, 6, 7, 8, 9])
        self.assertEqual(r.status_code, 400)
        self.assertEqual(len(c.pages), 5)


class TestSingleInstance(unittest.TestCase):
    """Never two copies: the second launch shows the first one's window."""

    def _names(self):
        u = f"{os.getpid()}_{time.monotonic_ns()}"
        return "Local\\LOL_Client_Tool_test_" + u, "Local\\LOL_Client_Tool_show_test_" + u

    def test_second_copy_is_refused_until_the_first_exits(self):
        mutex, _ = self._names()
        k, _ct = lol_tool._kernel32()
        first = lol_tool._claim_single_instance(mutex)
        self.assertTrue(first)
        self.assertIsNone(lol_tool._claim_single_instance(mutex))
        self.assertIsNone(lol_tool._claim_single_instance(mutex))
        k.CloseHandle(first)                    # the first copy quits
        again = lol_tool._claim_single_instance(mutex)
        self.assertTrue(again)
        k.CloseHandle(again)

    def test_second_launch_brings_up_the_running_window(self):
        _, show = self._names()
        self.assertFalse(lol_tool._signal_running_copy(show))   # nobody listening
        shown, stop = [], threading.Event()
        th = threading.Thread(target=lol_tool._listen_for_show,
                              args=(lambda: shown.append(1), show, stop), daemon=True)
        th.start()
        deadline = time.time() + 3
        while not lol_tool._signal_running_copy(show) and time.time() < deadline:
            time.sleep(0.05)                    # listener still creating its event
        while not shown and time.time() < deadline:
            time.sleep(0.05)
        stop.set()
        th.join(2)
        self.assertEqual(shown, [1])

    def test_entry_point_never_starts_a_second_copy(self):
        src = open(lol_tool.__file__, encoding="utf-8").read()
        entry = src[src.index('if __name__ == "__main__":'):]
        self.assertIn("_claim_single_instance()", entry)
        self.assertLess(entry.index("_claim_single_instance()"), entry.index("App()"))
        self.assertIn('"--startup" in sys.argv or _signal_running_copy()', entry)


class TestUpdateHighlights(unittest.TestCase):
    """The update prompt lists what's new in every version you'd skip."""

    def rel(self, tag, name, body, exe=True, **kw):
        assets = [{"name": "LOL_Client_Tool.exe", "browser_download_url": f"u/{tag}"}] if exe else []
        return dict({"tag_name": tag, "name": name, "body": body, "assets": assets}, **kw)

    B133 = ("**Rune pages import when your pages are full**\r\n\r\n"
            "**\"max pages reached\" fixed**\r\n- The tool rewrites its own page.\r\n\r\n"
            "**Blind pick and custom games**\r\n- A role is picked.\r\n\r\n"
            "Existing config carries over.")
    B131 = ("**Fix: Item Sets are no longer cut off**\n\n**The problem**\n"
            "- Rows were cut off on the left.\n\n**The fix**\n- The tool clears the "
            "saved shop size before every game, so League draws the shop at its default size again.\n"
            "- Your shop position is kept.\n")

    def test_headline_and_section_headings(self):
        title, pts = lol_tool._release_highlights(
            self.rel("v1.33.0", "v1.33.0 — Rune pages import when full", self.B133))
        self.assertEqual(title, "Rune pages import when full")
        self.assertEqual(pts, ['"max pages reached" fixed', "Blind pick and custom games"])

    def test_generic_headings_fall_back_to_two_bullets(self):
        title, pts = lol_tool._release_highlights(self.rel("v1.31.0", "", self.B131))
        self.assertEqual(title, "Fix: Item Sets are no longer cut off")   # from the body
        self.assertEqual(len(pts), 2)
        self.assertEqual(pts[0], "Rows were cut off on the left.")
        self.assertTrue(pts[1].endswith("…") and len(pts[1]) <= 90)

    def test_dialog_is_not_hidden_with_a_tray_window(self):
        # A transient of a withdrawn window is hidden too: with the tool in the
        # tray (main window withdrawn) the prompt must stand on its own.
        for viewable, tied in ((0, False), (1, True)):
            root = MagicMock()
            root.winfo_viewable.return_value = viewable
            win = MagicMock()
            win.winfo_reqwidth.return_value = 400
            win.winfo_reqheight.return_value = 300
            win.winfo_screenwidth.return_value = 1920
            win.winfo_screenheight.return_value = 1080
            widget = lambda *a, **k: MagicMock()
            with patch.object(lol_tool.tk, "Toplevel", return_value=win), \
                    patch.object(lol_tool.tk, "Frame", widget), \
                    patch.object(lol_tool.tk, "Label", widget), \
                    patch.object(lol_tool.tk, "Canvas", widget), \
                    patch.object(lol_tool.tk, "Button", widget):
                self.assertFalse(lol_tool._ask_update(root, "h", "n", "l"))
            self.assertEqual(win.transient.called, tied)
            self.assertEqual(win.grab_set.called, tied)
            win.geometry.assert_called_with("+760+260")       # centred
            win.wait_window.assert_called_once()

    def test_whats_new_rows(self):
        rows = lol_tool._notes_rows("v1.34.1 — A\n    • one\n    • two\nv1.34.0 — B\n…and 2 older updates.")
        self.assertEqual(rows, [("version", "v1.34.1 — A"), ("point", "one"), ("point", "two"),
                                ("version", "v1.34.0 — B"), ("more", "…and 2 older updates.")])
        self.assertEqual(lol_tool._notes_rows("Plus fixes — see the release notes."),
                         [("more", "Plus fixes — see the release notes.")])
        self.assertEqual(lol_tool._notes_rows(""), [])

    def test_release_notes_link(self):
        one = [self.rel("v1.34.1", "v1.34.1 — x", "", html_url="https://h/v1.34.1")]
        self.assertEqual(lol_tool._notes_url(one), "https://h/v1.34.1")
        self.assertTrue(lol_tool._notes_url(one + one).endswith("/releases"))

    def test_every_skipped_version_newest_first(self):
        rels = [self.rel("v1.31.0", "v1.31.0 — Shop fix", self.B131),
                self.rel("v1.33.0", "v1.33.0 — Rune pages", self.B133),
                self.rel("v1.34.0", "v1.34.0 — Draft", "", draft=True),
                self.rel("v1.32.0", "v1.32.0 — Item Sets tab", "- Opens on Item Sets."),
                self.rel("v1.30.0", "v1.30.0 — Old", "- old")]
        newer, notes = lol_tool._update_summary(rels, "1.30.0")
        self.assertEqual([r["tag_name"] for r in newer], ["v1.33.0", "v1.32.0", "v1.31.0"])
        lines = notes.split("\n")
        self.assertEqual(lines, ["v1.33.0 — Rune pages",
                                 "    • Blind pick and custom games",   # the fix item is left out
                                 "v1.32.0 — Item Sets tab",
                                 "    • Opens on Item Sets.",
                                 "Plus fixes — see the release notes."])  # v1.31.0 (fix only)
        self.assertNotIn("Old", notes)
        self.assertNotIn("Draft", notes)
        _, notes = lol_tool._update_summary(rels, "1.30.0", max_releases=1)
        self.assertIn("…and 1 older update.", notes)
        self.assertEqual(lol_tool._update_summary(rels, "1.33.0"), ([], ""))

    def test_fixes_are_listed_when_there_is_nothing_new(self):
        rels = [self.rel("v1.31.0", "v1.31.0 — Shop fix", self.B131)]
        _, notes = lol_tool._update_summary(rels, "1.30.0")
        self.assertTrue(notes.startswith("v1.31.0 — Shop fix"))
        self.assertIn("Rows were cut off on the left.", notes)
        self.assertNotIn("Plus fixes", notes)
        self.assertTrue(lol_tool._is_fix('"max pages reached" fixed'))
        self.assertTrue(lol_tool._is_fix("Fix cut-off Item Sets in the in-game shop"))
        self.assertFalse(lol_tool._is_fix("Opens on Item Sets"))
        self.assertFalse(lol_tool._is_fix("One copy at a time"))

    def test_fetch_finds_the_newest_exe_and_the_prompt_shows_it(self):
        rels = [self.rel("v1.34.0", "v1.34.0 — No exe yet", "- x", exe=False),
                self.rel("v1.33.0", "v1.33.0 — Rune pages", self.B133)]
        resp = MagicMock(status_code=200)
        resp.json.return_value = rels
        with patch.object(lol_tool, "APP_VERSION", "1.32.0"), \
                patch.object(lol_tool.requests, "get", return_value=resp):
            status, tag, url, notes, link = lol_tool._fetch_update()
        self.assertEqual((status, tag, url), (200, "v1.33.0", "u/v1.33.0"))
        self.assertIn("v1.34.0 — No exe yet", notes)
        self.assertEqual(link, "https://github.com/" + lol_tool.GITHUB_REPO + "/releases")
        shown = {}
        with patch.object(lol_tool, "_ask_update",
                          lambda root, heading, n, l, failed="": shown.update(h=heading, n=n, l=l, f=failed) or False), \
                patch.object(lol_tool, "_do_update") as upd:
            lol_tool._update_prompt(None, tag, url, print, notes, link)
        upd.assert_not_called()                              # answered No
        self.assertIn("v1.33.0 is available", shown["h"])
        self.assertIn('• Blind pick and custom games', shown["n"])   # features, not fixes
        self.assertNotIn("max pages", shown["n"])
        self.assertEqual(shown["l"], link)
        self.assertEqual(shown["f"], "")                       # no failed update before
        resp.status_code = 403
        with patch.object(lol_tool.requests, "get", return_value=resp):
            self.assertEqual(lol_tool._fetch_update()[0], 403)


@unittest.skipUnless(sys.platform == "win32", "runs the real Windows batch file")
class TestUpdaterSwap(unittest.TestCase):
    """The update script, run for real by cmd on dummy files: any file name,
    any characters in the path, a locked file reported instead of hidden."""

    def _setup(self, td, name="LOL_Client_Tool (1).exe"):
        home = Path(td) / "Tést – Desktop"           # non-ASCII path
        data = Path(td) / "data"
        home.mkdir()
        data.mkdir()
        exe, new = home / name, data / "LOL_Client_Tool_new.exe"
        exe.write_bytes(b"MZ old version")
        new.write_bytes(b"MZ new version, longer")
        return exe, new, data / "lol_update_log.txt", data / "update_failed.txt"

    def _run(self, exe, new, log, fail, tries=60):
        import subprocess
        done = subprocess.run([sys.executable, "-c", "pass"])   # a pid that has exited
        dead = 4000000 + (os.getpid() % 1000)
        bat = log.with_name("lol_update.bat")
        bat.write_bytes(lol_tool._update_script(
            exe, new, log, fail, [dead], new.stat().st_size,
            settle=0, tries=tries, retry_wait=1, launch=False).encode("utf-8"))
        subprocess.run(["cmd", "/c", str(bat)], timeout=60,
                       creationflags=0x08000000)
        return done

    def test_swaps_in_the_new_exe_under_its_own_name(self):
        with tempfile.TemporaryDirectory() as td:
            exe, new, log, fail = self._setup(td)
            self._run(exe, new, log, fail)
            self.assertEqual(exe.read_bytes(), b"MZ new version, longer")
            self.assertFalse(exe.with_name(exe.name + ".bak").exists())
            self.assertFalse(new.exists())
            self.assertFalse(fail.exists())
            self.assertFalse(log.with_name("lol_update.bat").exists())   # deleted itself
            text = log.read_text("utf-8", "replace")
            self.assertIn("swap ok", text)
            self.assertIn("Tést – Desktop", text)                    # path survived

    def test_a_locked_exe_is_reported_and_the_old_one_kept(self):
        with tempfile.TemporaryDirectory() as td:
            exe, new, log, fail = self._setup(td)
            with open(exe, "rb"):                 # held open: rename is refused
                self._run(exe, new, log, fail, tries=2)
            self.assertEqual(exe.read_bytes(), b"MZ old version")
            self.assertTrue(new.exists())
            self.assertTrue(fail.exists())
            self.assertIn("swap FAILED", fail.read_text("utf-8", "replace"))

    def test_the_failure_reason_reaches_the_prompt(self):
        with tempfile.TemporaryDirectory() as td:
            fail = Path(td) / "update_failed.txt"
            fail.write_text("=== update started ===\nexe: C:\\x.exe\ntool closed\n"
                            "The process cannot access the file because it is being used "
                            "by another process.\nswap retry 1\nswap FAILED - reopening "
                            "the old version\n", "utf-8")
            with patch.object(lol_tool, "_update_paths", return_value={"fail": fail}):
                self.assertTrue(lol_tool._last_update_failure().startswith(
                    "The process cannot access the file"))
            with patch.object(lol_tool, "_update_paths",
                              return_value={"fail": Path(td) / "none.txt"}):
                self.assertEqual(lol_tool._last_update_failure(), "")

    def test_script_uses_the_real_name_and_waits_for_both_processes(self):
        exe = Path("C:/Games/My Tool (2).exe")
        txt = lol_tool._update_script(exe, Path("C:/d/new.exe"), Path("C:/d/l.txt"),
                                      Path("C:/d/f.txt"), [111, 222], 1234)
        self.assertIn('ren "%EXE%" "My Tool (2).exe.bak"', txt)
        self.assertIn('ren "%BAK%" "My Tool (2).exe"', txt)
        self.assertNotIn("LOL_Client_Tool.exe", txt)
        self.assertIn(":wait_111", txt)
        self.assertIn(":wait_222", txt)
        self.assertIn('"!SZ!"=="1234"', txt)
        self.assertTrue(txt.startswith("@echo off\r\nchcp 65001"))


# ═══════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    loader = unittest.TestLoader()
    suite  = unittest.TestSuite()
    for cls in [
        TestConfig,
        TestDDragon,
        TestAutoEngineBest,
        TestRoleResolution,
        TestRoleLabels,
        TestLCULockfileParsing,
        TestAram,
        TestOpggModes,
        TestBuildOverlayHelpers,
        TestScoutingBothTeams,
        TestOpggRetry,
        TestBanSuggestions,
        TestDDragonLoad,
        TestAramVariants,
        TestInGameBuildPick,
        TestSpellKeys,
        TestRanked5sScoutingBans,
        TestScoutBanPlan,
        TestSequentialBansReplay,
        TestClientHistoryScouting,
        TestPaintedScouting,
        TestGoldDiff,
        TestQuietWhenIdle,
        TestDodge,
        TestPickSuggestions,
        TestAutofillMastery,
        TestShopFix,
        TestBlindPickRole,
        TestRunePageRoom,
        TestSingleInstance,
        TestUpdateHighlights,
        TestUpdaterSwap,
    ]:
        suite.addTests(loader.loadTestsFromTestCase(cls))

    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
