# Translating my mods

Every word my public mods show in game has a string id, so you can translate a mod without changing it. A translation
is your own mod for ME3Tweaks Mod Manager (M3): you ship it, and my mods never include your text. Each mod's
`docs/translating.md` lists its string ids and says which of the two ways below it takes.

## Two ways

| | A mod with talk files | An ASI mod |
|---|---|---|
| Example | [Galaxy Map Normandy](https://github.com/Maxgoods62/mele-galaxy-map-normandy/blob/main/docs/translating.md) | [Pause Anytime](https://github.com/Maxgoods62/mele-pause-anytime/blob/main/docs/translating.md) |
| Its words | in its own talk files, one file per language code | built into the ASI, which asks the game for its ids |
| Your mod holds | copies of the mod's files for your language, under the same names | talk files of your own that define the mod's ids |
| Your mount | above the mod's (its page gives it), and used by no other mod | any mount no other mod uses |

For a mod with talk files, your file replaces the mod's file whole: start from it, and change only the strings you
translate.

For an ASI mod, an id you leave out shows what the mod shows without a translation (its page says). Put the mod's ids
only in the files of the languages you translate: an id in any other file replaces the mod's own words in that
language.

## LE1

### The DLC folder

Make a folder `DLC_MOD_<Name>`, where `<Name>` is your mod's name without spaces. M3's Starter Kit can make it. Its
`AutoLoad.ini` gives the mount:

```ini
[ME1DLCMOUNT]
ModName=<Name>
ModMount=<mount>
```

LE1 loads DLC mods through two ASIs that M3 installs with your mod, AutoTOC and the Autoload Enabler. Of two DLC
folders that hold a file of the same name, only the higher mount's copy loads (tested with a translation above the
mod). From AutoTOC's code, the game finds the files of only one of two folders at the same mount, and a `ModMount`
that is missing or not above 0 stops the game with a "Broken Mod Warning" (not tested). At each start AutoTOC lists the
DLC folders it uses, by mount, in `Game\ME1\BioGame\DLC\LoadOrder.Txt`.

A translation of a mod with talk files needs nothing more. For an ASI mod, your `AutoLoad.ini` also names your talk
files:

```ini
[Packages]
GlobalTalkTable1=DLC_MOD_<Name>_GlobalTlk.GlobalTlk_tlk
```

### The talk files

Talk files go in `CookedPCConsole`, one GlobalTlk package per language code: `DLC_MOD_<Name>_GlobalTlk.pcc` for
English, which has no code, and `DLC_MOD_<Name>_GlobalTlk_<code>.pcc` for the others. For a mod with talk files, use
its package names (its page lists them), and ship only the files of your language.

| Language | Code | With English voices |
|---|---|---|
| English | none (the game runs `INT`) | |
| French | `FR` | `FE` |
| German | `DE` | `GE` |
| Italian | `IT` | `IE` |
| Spanish | `ES` | |
| Polish | `PLPC` | `PL` |
| Russian | `RA` | `RU` |
| Japanese | `JA` | |

A game runs one code. The launcher's Language option picks the language, and its English VO option picks the code
with English voices (tested in Russian; the other pairs come from the game's code tables). The launcher saves both in
`Documents\BioWare\Mass Effect Legendary Edition\LauncherConfig.cfg`, as `Language=` and `EnglishVOEnabled=`.

For each talk file package an `AutoLoad.ini` names, LE1 loads the first file that exists of `<package>_<code>.pcc`,
`<package>_INT.pcc` and `<package>.pcc` (from the game's code). In a test, `RA`, `RU` and English games each read
their own file. From the code, a game never reads its other code's file, so with no `_RA` file an `RA` game reads
the English package, even with a `_RU` file there (not tested). Ship both files of a language, with the same text.

Each package holds two talk tables, `GlobalTlk_tlk` and `GlobalTlk_tlk_M`, as LE1's own packages do. A male
Shepard's game showed `GlobalTlk_tlk_M` (tested); from the game's code, a male Shepard reads only that table and a
female Shepard only `GlobalTlk_tlk` (not tested). Put every id in both.

LE1 reads the English package for a language your mod has no package for (tested with French). So for an ASI mod:

- Ship the English package, which `AutoLoad.ini` names, and the packages of the languages you translate.
- Unless you translate English, the English package holds none of the mod's ids, only a string of your own, such as
  your mod's name under your mount times 10000 (mount 7481 gives 74810000), as my mods do.
- If you translate English, your English words also show in every language you ship no package for.

Legendary Explorer edits the talk tables of a package, and the toolkit's `lectool tlkpackage`
([lectool](../tools/lectool/README.md#strings)) writes a package with both tables from a text file, one line per id
(the id, a tab, the text). It refuses a file with no string.

## LE2 and LE3

Only the ASI way applies here so far: none of my public mods for LE2 or LE3 has talk files.

Start from a DLC folder made by M3's Starter Kit, or by `dlc_new`, a tool of the toolkit's MCP server
([mele-mcp](../tools/mele-mcp/README.md#builds-and-mods)). Either makes every file the game needs to mount the DLC,
and a talk file per language. Keep them all, and add the mod's ids to the talk files of the languages you translate,
in `DLC_MOD_<Name>\CookedPCConsole`:

- LE2: `DLC_<module>_<code>.tlk`, where `<module>` is the number that `BIOEngine.ini` gives the DLC under
  `[Engine.DLCModules]`;
- LE3: `DLC_MOD_<Name>_<code>.tlk`.

The codes are `INT` (English), `DEU`, `ESN`, `FRA`, `ITA`, `JPN`, `POL` and `RUS`. You need no `FRE`, `DEE`, `ITE` or
`POE` file: no LE2 or LE3 folder ships one, so a game over English voices should read the `FRA`, `DEU`, `ITA` or `POL`
file (not tried with a translation mod).

A `.tlk` file has a main table, and a second table for lines that change with a female Shepard. The mod's words go in
the main table. Legendary Explorer's TLK editor edits `.tlk` files, and so does `tlk_set`, a tool of the toolkit's MCP
server ([mele-mcp](../tools/mele-mcp/README.md#text)).

## Check it in the game

1. Close the game, and install your mod with M3, again after each change. The mod you translate stays installed.
2. Start the game in your language: the launcher's Language option, and in LE1 its English VO option too
   ([the codes](#the-talk-files)).
3. Look where the mod's page says each string shows. Its page also names the log lines to look for, if any.

In LE1, a logger ASI such as LE1DebugLogger writes `Logs\DebugLogger.log` in `Game\ME1\Binaries\Win64`. Its first
`Loading package synchronously: Startup_<code>` line, near the top, names the code: `Startup_RU` in a Russian game
with English VO on, `Startup_INT` in an English game (tested). The later `Startup_MOD_` lines are mods' files. Ignore
the line `Default language is INT`: it said INT in a Russian game too.

To see the file and the table the game reads, put a different short marker in place of one string you can see in
each file and table, such as `RA tlk_M` in the `GlobalTlk_tlk_M` table of your `_RA` file. The marker that shows names
them (tested). Put the real text back before you release.

## When your text does not show

In LE1, these can hide your words or show others. Unless a line says tested, it comes from the code of the game or of
its two ASIs and has not been tried.

- The game runs your language's other code, and you shipped only one of the two files. Ship both, and check the code
  in the log ([above](#check-it-in-the-game)).
- You changed only one of the two tables ([the talk files](#the-talk-files)).
- Your mount is not above the mod's, so the mod's own file wins, or another mod has the same mount
  ([the DLC folder](#the-dlc-folder)).
- Another mod, such as another translation or an old copy of yours, has a file of the same name at a higher mount.
  The higher copy wins (tested over the mod's own copy), and `LoadOrder.Txt` shows the mounts.
- Your file's name is not exactly the mod's, so no `AutoLoad.ini` names it.
- Your files come from an older version of the mod, so the ids the new version added have no text. Build them again
  from the new version's files.
- Another mod defines the same ids in a package of another name. The higher mount's text wins, except that the
  Autoload Enabler reads talk tables with the `NotForServer` export flag first, whatever their mount.
- Someone ships a `<package>_INT.pcc`. English games, and games whose code has no file, read it before
  `<package>.pcc`, whatever the mounts. Never ship one.

## What has been tested

On 2026-11-09, in LE1, with translation mods built by the steps on this page (then on each mod's own page):

- A copy of Galaxy Map Normandy's English package at mount 7480 replaced its words in an English game. A French game
  kept the mod's French package, since the copy had none.
- A translation mod's own GlobalTlk package at mount 7481, named in its `AutoLoad.ini`, defined Pause Anytime's ids.
  With the ids only in its English package, the translation's words showed in an English and in a French game. With
  only its name (id 74810000) there and the ids in its `FR` and `FE` packages, a French game showed the translation's
  words and an English game Pause Anytime's own.
- `lectool tlkpackage` on a file with no string stopped with `no strings`.

The same day, in LE2 and LE3, copies of another of my mods' `.tlk` files defined Pause Anytime's ids in an English
game, and the pause screen showed their words. That was not a mod built from this page.

On 2026-11-28, in LE1, with a male Shepard and M3 starting the game, marker copies of Galaxy Map Normandy's `_RA` and
`_RU` packages at mount 7481 showed that a Russian game runs `RA` with English VO off and `RU` with it on, that each
reads its own file and shows `GlobalTlk_tlk_M`, and that an English game keeps the mod's words. Galaxy Map Normandy's
page has the details.

Still untested: the causes under [When your text does not show](#when-your-text-does-not-show) not marked tested, a
`ModMount` that is not above 0, a translation mod built from this page in LE2 or LE3, LE1's English fallback in
languages other than French, and a game over English voices with a translation mod in LE2 or LE3. In LE1, also: a
female Shepard, which codes French, German, Italian and Polish run, and a game started from the launcher itself.
