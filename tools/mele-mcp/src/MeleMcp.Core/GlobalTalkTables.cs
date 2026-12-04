using System.Globalization;
using LegendaryExplorerCore.GameFilesystem;
using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.TLK.ME1;
using LegendaryExplorerCore.Unreal;

namespace MeleMcp.Core;

/// <summary>Which of a GlobalTlk package's two tables the game reads: female Shepard the plain one, male Shepard the _M one.</summary>
public enum TlkGender { Female, Male }

/// <summary>
/// LE1's global talk-table manager, as the game builds it for one text language code and one gender, and the text it
/// answers for a string id. Reads only.
/// <para>Proven in game on 2026-11-28 (Galaxy Map Normandy's Russian report: test mods with a marker text in each file):</para>
/// <list type="bullet">
/// <item>ru_RU with English voices off runs code RA, with them on RU. A code loads Startup_&lt;code&gt;.pcc, whose package
/// GlobalTlk holds the base game's table (the game's log names the file).</item>
/// <item>RA, RU and INT games each read their own file of the mod's package (_RA, _RU, and the plain name).</item>
/// <item>A same-named file in a higher-mount folder (7481) replaces the mod's own (7422), even when that folder's AutoLoad.ini
/// has no line.</item>
/// <item>Male Shepard reads &lt;Export&gt;_M.</item>
/// <item>UnrealScript string($id) and LE1CP Mod Settings sr fields show the same text.</item>
/// </list>
/// <para>Proven in game on 2026-11-09 (Pause Anytime's words, in LE1, LE2 and LE3): GetSimpleString answers from the same
/// tables, a DLC's included, and returns "" for an id no table has.</para>
/// <para>From code, not tested in game:</para>
/// <list type="bullet">
/// <item>The file of a line, for every code: the exe's FindPackageFile (at 0x14ad70) opens the first that exists of
/// &lt;Pkg&gt;_&lt;code&gt;, &lt;Pkg&gt;_&lt;default language&gt; (INT), &lt;Pkg&gt;_INT, &lt;Pkg&gt;. So with no _RA file, RA reads the
/// English file, never _RU.</item>
/// <item>Female Shepard reads &lt;Export&gt; (SetGlobalTlk swaps the two sets).</item>
/// <item>Which folders' files the game can open. LE1 finds a package by name only through BioGame\PCConsoleTOC.bin, one path
/// per file name, which the AutoTOC ASI writes at every boot. AutoTOC v2 (LExASIs aaad03a AutoTOC/Entry.cpp, getLE1Files,
/// lines 684-799): a folder of BioGame\DLC counts when its name starts with DLC_ (case-sensitive, lines 706-707) and it has
/// an AutoLoad.ini (711-713) whose [ME1DLCMOUNT] ModMount is above 0 (717-737). A folder with an AutoLoad.ini and no such
/// mount makes it show "Mass Effect LE - Broken Mod Warning" and exit (743-748): the game does not start. It keeps one
/// folder per mount, dlcMount[mount] = name, in the order the folder listing gives (731): of two folders at one mount, only
/// the one listed last has its files in the TOC. The game folder is on NTFS, which lists a folder in name order (upper-cased),
/// and a mod's files land there whatever order their source folder lists them in, so this model sorts names with ordinal
/// ignore-case. AutoTOC walks BioGame and Engine, then each kept folder by rising mount (765-781). addToMap (607-682) walks a
/// folder's entries in listing order, recurses into each subfolder in place except those named DLC, Patches, Splash and
/// Config (case-sensitive, 629-636), and sets fileMap[file name] = path for each file whose extension is .pcc
/// (case-sensitive, 650-676): the copy walked last wins, across folders and inside one. AutoTOC v3 (AEntry.cpp, addToMap
/// 395-433, getLE1Files 436-517) is the same, with a DLC_MOD_ prefix (453) and Common/Mount.cpp's mount (the first line
/// " ModMount = %d" of 0 or more, any section, lines 68-103).</item>
/// <item>Which folders' AutoLoad.ini lines run: the Autoload ASI v13 takes the folders named DLC_MOD_ (case-sensitive,
/// Autoload/DLCPackage.cpp line 35) with a Mount.cpp mount of 0 or more (70-76), and runs their AutoLoad.ini by rising mount
/// (Hooks.cpp line 28: std::sort, so two folders of one mount run in no defined order; this model takes name order). A
/// GlobalTalkTableN=&lt;Pkg&gt;.&lt;Export&gt; line loads one file, found by name as above.</item>
/// <item>The search: the tables load base game first, then the lines in that order. The Autoload ASI (Hooks.cpp
/// FindTLKOverride, lines 252-270) first asks the tables whose BioTlkFile has the NotForServer flag, from the last loaded down
/// to the base game's; then the game asks every table, last loaded first. The first table that has the id answers. A table
/// that has the id with an empty text answers "" here: both searches stop at the first table that has the id, but whether an
/// empty text counts as having it was not tested.</item>
/// </list>
/// Not modelled: the per-language tables a conversation or level carries in its own package, the order of GlobalTalkTable
/// lines after a gap in their numbers (all are read), and file systems other than NTFS (FAT and exFAT list a folder in the
/// order its entries were made).
/// </summary>
public sealed class GlobalTalkTables
{
    /// <summary>A DLC folder as it would sit in BioGame\DLC.</summary>
    /// <param name="Name">Its name there: for a mod, the name its moddesc.ini destdirs gives.</param>
    /// <param name="Path">Where its files are now, a Windows path.</param>
    public sealed record Folder(string Name, string Path);

    /// <summary>A folder the game uses, at a mount: one whose files are in the TOC (a file's holder), or whose lines run (a line's owner).</summary>
    public sealed record Dlc(string Name, string Path, int Mount);

    /// <summary>What the game does with one folder.</summary>
    /// <param name="TocMount">The mount AutoTOC reads; null when it reads none.</param>
    /// <param name="LoadMount">The mount the Autoload ASI reads; null when it reads none.</param>
    /// <param name="InToc">Its files are in the TOC.</param>
    /// <param name="RunsLines">The Autoload ASI runs its AutoLoad.ini.</param>
    /// <param name="StopsGame">AutoTOC closes the game at boot because of this folder.</param>
    /// <param name="KeptInstead">The folder AutoTOC keeps at this folder's mount instead of this one.</param>
    /// <param name="TocWhy">Why its files are not in the TOC; null when they are.</param>
    /// <param name="LinesWhy">Why its AutoLoad.ini does not run; null when it does.</param>
    public sealed record Use(Folder Folder, int? TocMount, int? LoadMount, bool InToc, bool RunsLines, bool StopsGame, string? KeptInstead,
                             string? TocWhy, string? LinesWhy)
    {
        public int? Mount => TocMount ?? LoadMount;
    }

    /// <summary>One GlobalTalkTableN line of a DLC's AutoLoad.ini.</summary>
    /// <param name="Number">N; null when the key has no number after GlobalTalkTable.</param>
    public sealed record Line(Dlc Owner, string Key, int? Number, string Package, string Export);

    /// <param name="File">The file the game opens.</param>
    /// <param name="Holder">The DLC folder the file is in; null: the base game's CookedPCConsole.</param>
    /// <param name="Exact">The file is &lt;Pkg&gt;_&lt;code&gt;.pcc, or for INT one of its English names. False: the
    /// code has no file of its own and reads the English one.</param>
    public sealed record FileChoice(string File, Dlc? Holder, bool Exact);

    /// <summary>One loaded table: what a line (or the base game) loads for a code and a gender.</summary>
    /// <param name="Line">The AutoLoad.ini line; null for the base game's table.</param>
    /// <param name="Export">The BioTlkFile read: &lt;Export&gt; for female, &lt;Export&gt;_M for male.</param>
    public sealed record Table(Line? Line, FileChoice File, string Export, bool NotForServer, IReadOnlyDictionary<int, string> Strings)
    {
        /// <summary>The DLC folder whose line loads the table; null for the base game.</summary>
        public Dlc? Owner => Line?.Owner;
    }

    /// <summary>What one line loads for a code and a gender.</summary>
    /// <param name="File">Null: no file of the line's names is in the TOC or the base game.</param>
    /// <param name="Export">The BioTlkFile it looks for.</param>
    /// <param name="Table">Null: no file, or the file has no BioTlkFile of that path.</param>
    public sealed record Load(Line Line, FileChoice? File, string Export, Table? Table);

    /// <param name="Text">What the game shows: "" when no table has the id, or the answering table has it empty.</param>
    /// <param name="Table">The table that answered; null when none has the id.</param>
    public sealed record Answer(string Text, Table? Table);

    /// <summary>A TOC folder's .pcc files as AutoTOC walks them.</summary>
    /// <param name="Map">File name → the path AutoTOC keeps: the copy walked last.</param>
    /// <param name="Copies">The file names found more than once, with every path in walk order (the last one is kept).</param>
    /// <param name="Unlisted">.pcc files AutoTOC never lists, and why.</param>
    public sealed record TocFiles(IReadOnlyDictionary<string, string> Map, IReadOnlyDictionary<string, IReadOnlyList<string>> Copies,
                                  IReadOnlyList<(string Path, string Why)> Unlisted);

    /// <summary>The base game's table: export GlobalTlk_tlk of package GlobalTlk, inside Startup_&lt;code&gt;.pcc.</summary>
    public const string BaseExport = "GlobalTlk.GlobalTlk_tlk";

    private const ulong NotForServer = (ulong)UnrealFlags.EObjectFlags.NotForServer;

    /// <summary>AutoTOC skips subfolders of these names, case-sensitive, at any depth.</summary>
    private static readonly HashSet<string> SkippedDirs = new(["DLC", "Patches", "Splash", "Config"], StringComparer.Ordinal);

    private readonly string baseCooked;
    private readonly Dictionary<string, TocFiles> filesByDlc = new(StringComparer.OrdinalIgnoreCase);
    private readonly Dictionary<string, TlkFile> files = new(StringComparer.OrdinalIgnoreCase);
    private readonly Dictionary<(Line, string, TlkGender), Load> loads = [];
    private readonly Dictionary<(string, TlkGender), List<Table>> dlcTables = [];
    private readonly Dictionary<(string, TlkGender), Table?> baseTables = [];

    /// <summary>The AutoTOC whose rules decide which folders' files are in the TOC: 2 or 3.</summary>
    public int AutoTocVersion { get; }

    /// <summary>Every folder given, in the order the game lists BioGame\DLC (name order), with what the game does with it.</summary>
    public IReadOnlyList<Use> Uses { get; }

    /// <summary>The folders whose files are in the TOC, by rising mount: one per mount.</summary>
    public IReadOnlyList<Dlc> Dlcs { get; }

    /// <summary>Every GlobalTalkTable line that runs, in load order.</summary>
    public IReadOnlyList<Line> Lines { get; }

    /// <summary>What the model decided where the game's order is not defined.</summary>
    public IReadOnlyList<string> Notes => notes;
    private readonly List<string> notes = [];

    /// <param name="baseCooked">The base game's CookedPCConsole (Startup_&lt;code&gt;.pcc).</param>
    /// <param name="folders">The DLC folders as the game would find them in BioGame\DLC; of two with one name, the last.</param>
    /// <param name="autoTocVersion">The installed AutoTOC: 2 or 3.</param>
    public GlobalTalkTables(string baseCooked, IEnumerable<Folder> folders, int autoTocVersion = 2)
    {
        if (autoTocVersion is not (2 or 3)) throw new ArgumentOutOfRangeException(nameof(autoTocVersion), "AutoTOC 2 or 3.");
        this.baseCooked = baseCooked;
        AutoTocVersion = autoTocVersion;
        var listed = folders.GroupBy(f => f.Name, StringComparer.OrdinalIgnoreCase).Select(g => g.Last())
            .OrderBy(f => f.Name, StringComparer.OrdinalIgnoreCase).ToList();
        var uses = listed.Select(f => Classify(f, autoTocVersion)).ToList();

        // dlcMount[mount] = name in listing order: the last folder listed at a mount is the one kept.
        var kept = new Dictionary<int, int>();
        for (var i = 0; i < uses.Count; i++)
        {
            if (uses[i].InToc) kept[uses[i].TocMount!.Value] = i;
        }
        for (var i = 0; i < uses.Count; i++)
        {
            if (!uses[i].InToc || kept[uses[i].TocMount!.Value] == i) continue;
            var winner = uses[kept[uses[i].TocMount!.Value]].Folder.Name;
            uses[i] = uses[i] with
            {
                InToc = false, KeptInstead = winner,
                TocWhy = $"{winner} has the same mount ({uses[i].TocMount}), and AutoTOC keeps one folder per mount, the one listed last "
                         + $"(on NTFS, name order: {winner})",
            };
        }
        Uses = uses;
        Dlcs = uses.Where(u => u.InToc).OrderBy(u => u.TocMount).Select(u => new Dlc(u.Folder.Name, u.Folder.Path, u.TocMount!.Value)).ToList();

        // A folder that closes the game runs nothing; the others run as if it were not there.
        var owners = uses.Where(u => u.RunsLines && !u.StopsGame).OrderBy(u => u.LoadMount).ToList();
        foreach (var tie in owners.GroupBy(u => u.LoadMount).Where(g => g.Count() > 1))
        {
            notes.Add($"Mount {tie.Key}: the Autoload ASI runs the AutoLoad.ini of {string.Join(", ", tie.Select(u => u.Folder.Name))} in no "
                      + "defined order (std::sort); this model runs them in name order.");
        }
        foreach (var u in uses.Where(u => u.InToc && u.RunsLines && u.TocMount != u.LoadMount))
        {
            notes.Add($"{u.Folder.Name}: AutoTOC reads mount {u.TocMount}, the Autoload ASI {u.LoadMount} (they read AutoLoad.ini differently).");
        }
        Lines = owners.SelectMany(u => ReadLines(new Dlc(u.Folder.Name, u.Folder.Path, u.LoadMount!.Value))).ToList();
    }

    /// <summary>Every folder of the game's BioGame\DLC, whatever its name: the model decides which the game uses.</summary>
    public static IEnumerable<Folder> Installed(MEGame game)
    {
        var root = MEDirectories.GetDLCPath(game);
        return root is not null && Directory.Exists(root) ? Directory.EnumerateDirectories(root).Select(FromFolder).ToList() : [];
    }

    /// <summary>A folder under its own name.</summary>
    public static Folder FromFolder(string folder) => new(Path.GetFileName(folder.TrimEnd('\\', '/')), folder);

    /// <summary>
    /// The file FindPackageFile opens for a package and a code: &lt;Pkg&gt;_&lt;code&gt;, else &lt;Pkg&gt;_INT, else
    /// &lt;Pkg&gt;, each name taken from the highest-mount TOC folder that has it, then from the base game. Null: none exists.
    /// </summary>
    public FileChoice? FileFor(string package, string code)
    {
        var names = new[] { $"{package}_{code}", $"{package}_INT", package }.Distinct(StringComparer.OrdinalIgnoreCase).ToList();
        for (var i = 0; i < names.Count; i++)
        {
            if (Locate(names[i] + ".pcc") is { } found)
            {
                return found with { Exact = i == 0 || code.Equals("INT", StringComparison.OrdinalIgnoreCase) };
            }
        }
        return null;
    }

    /// <summary>What a line loads for a code and a gender: its file, and the table of its export (or _M twin) in it.</summary>
    public Load LoadOf(Line line, string code, TlkGender gender)
    {
        if (loads.TryGetValue((line, code, gender), out var cached)) return cached;
        var export = TableName(line.Export, gender);
        var file = FileFor(line.Package, code);
        return loads[(line, code, gender)] = new Load(line, file, export, file is null ? null : TableIn(file, line, export));
    }

    /// <summary>The DLC tables loaded for a code and a gender, in load order. The base game's comes before them.</summary>
    public IReadOnlyList<Table> DlcTables(string code, TlkGender gender)
    {
        if (dlcTables.TryGetValue((code, gender), out var cached)) return cached;
        return dlcTables[(code, gender)] = Lines.Select(l => LoadOf(l, code, gender).Table).OfType<Table>().ToList();
    }

    /// <summary>The base game's table for a code and a gender (GlobalTlk in Startup_&lt;code&gt;.pcc), or null when there is none.</summary>
    public Table? BaseTable(string code, TlkGender gender)
    {
        if (baseTables.TryGetValue((code, gender), out var cached)) return cached;
        var file = FileFor("Startup", code);
        return baseTables[(code, gender)] = file is null ? null : TableIn(file, null, TableName(BaseExport, gender));
    }

    /// <summary>What the game shows for an id in a code, for a gender: see the class comment for the order.</summary>
    public Answer Find(int id, string code, TlkGender gender)
    {
        var tables = DlcTables(code, gender);
        // 1. The Autoload ASI's override search: flagged tables only, last loaded first, the base game's (loaded first) last.
        for (var i = tables.Count - 1; i >= 0; i--)
        {
            if (tables[i].NotForServer && tables[i].Strings.TryGetValue(id, out var text)) return new Answer(text, tables[i]);
        }
        // Only touch Startup_<code>.pcc once no flagged DLC table answered.
        var baseTable = BaseTable(code, gender);
        if (baseTable is { NotForServer: true } && baseTable.Strings.TryGetValue(id, out var flagged)) return new Answer(flagged, baseTable);
        // 2. The game's own search: every table, last loaded first.
        for (var i = tables.Count - 1; i >= 0; i--)
        {
            if (tables[i].Strings.TryGetValue(id, out var text)) return new Answer(text, tables[i]);
        }
        if (baseTable is not null && baseTable.Strings.TryGetValue(id, out var vanilla)) return new Answer(vanilla, baseTable);
        return new Answer("", null);
    }

    /// <summary>
    /// Pre-loads the per-file TLK cache in parallel for all files referenced by <paramref name="codes"/> (DLC GlobalTlk
    /// files plus Startup headers), avoiding serial I/O across 13 languages while preserving single-threaded model order.
    /// </summary>
    internal void Warm(IReadOnlyList<string> codes)
    {
        var paths = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var code in codes)
        {
            foreach (var line in Lines)
            {
                if (FileFor(line.Package, code) is { } choice) paths.Add(choice.File);
            }
            if (FileFor("Startup", code) is { } baseChoice) paths.Add(baseChoice.File);
        }
        if (paths.Count <= 1) return;
        Parallel.ForEach(paths, path => _ = TlkFile.GetCached(path));
    }

    /// <summary>&lt;Export&gt; for female, &lt;Export&gt;_M for male.</summary>
    public static string TableName(string export, TlkGender gender) => gender == TlkGender.Male ? export + "_M" : export;

    /// <summary>A TOC folder's .pcc files, walked as AutoTOC's addToMap walks them (see the class comment).</summary>
    public TocFiles FilesOf(Dlc dlc)
    {
        if (filesByDlc.TryGetValue(dlc.Path, out var cached)) return cached;
        var found = new Dictionary<string, List<string>>(StringComparer.OrdinalIgnoreCase);
        var unlisted = new List<(string, string)>();
        if (Directory.Exists(dlc.Path)) Walk(dlc.Path, found, unlisted);
        var map = found.ToDictionary(kv => kv.Key, kv => kv.Value[^1], StringComparer.OrdinalIgnoreCase);
        var copies = found.Where(kv => kv.Value.Count > 1)
            .ToDictionary(kv => kv.Key, kv => (IReadOnlyList<string>)kv.Value, StringComparer.OrdinalIgnoreCase);
        return filesByDlc[dlc.Path] = new TocFiles(map, copies, unlisted);
    }

    private static void Walk(string dir, Dictionary<string, List<string>> found, List<(string, string)> unlisted)
    {
        foreach (var entry in new DirectoryInfo(dir).EnumerateFileSystemInfos().OrderBy(e => e.Name, StringComparer.OrdinalIgnoreCase))
        {
            if (entry is DirectoryInfo sub)
            {
                if (!SkippedDirs.Contains(sub.Name))
                {
                    Walk(sub.FullName, found, unlisted);
                    continue;
                }
                foreach (var skipped in Directory.EnumerateFiles(sub.FullName, "*", SearchOption.AllDirectories)
                             .Where(p => Path.GetExtension(p).Equals(".pcc", StringComparison.OrdinalIgnoreCase)))
                {
                    unlisted.Add((skipped, $"it is under a folder named {sub.Name}, which AutoTOC skips"));
                }
                continue;
            }
            var extension = Path.GetExtension(entry.Name);
            if (extension == ".pcc")
            {
                if (!found.TryGetValue(entry.Name, out var paths)) found[entry.Name] = paths = [];
                paths.Add(entry.FullName);
            }
            else if (extension.Equals(".pcc", StringComparison.OrdinalIgnoreCase))
            {
                unlisted.Add((entry.FullName, $"its extension is {extension}: AutoTOC lists .pcc only in lower case"));
            }
        }
    }

    private FileChoice? Locate(string fileName)
    {
        foreach (var dlc in Dlcs.Reverse())
        {
            if (FilesOf(dlc).Map.TryGetValue(fileName, out var path)) return new FileChoice(path, dlc, true);
        }
        var vanilla = Path.Combine(baseCooked, fileName);
        return File.Exists(vanilla) ? new FileChoice(vanilla, null, true) : null;
    }

    /// <summary>What AutoTOC and the Autoload ASI do with a folder (see the class comment).</summary>
    private static Use Classify(Folder folder, int autoTocVersion)
    {
        var name = folder.Name;
        var ini = Path.Combine(folder.Path, "AutoLoad.ini");
        var hasIni = File.Exists(ini);

        var prefix = autoTocVersion == 2 ? "DLC_" : "DLC_MOD_";
        int? tocMount = null;
        string? tocWhy = null;
        var stops = false;
        if (name.Length <= prefix.Length || !name.StartsWith(prefix, StringComparison.Ordinal))
        {
            tocWhy = $"AutoTOC v{autoTocVersion} reads only folders whose names start with {prefix} (case-sensitive)";
        }
        else if (!hasIni)
        {
            tocWhy = "it has no AutoLoad.ini, and AutoTOC skips such a folder";
        }
        else
        {
            var (mount, problem) = autoTocVersion == 2 ? FileFinder.SectionMount(ini) : FileFinder.LineMount(ini);
            tocMount = mount;
            if (mount is not > 0)
            {
                stops = true;
                tocWhy = $"its AutoLoad.ini {problem}: AutoTOC v{autoTocVersion} needs a mount above 0 in a folder with an AutoLoad.ini, and closes "
                         + "the game at boot (\"Mass Effect LE - Broken Mod Warning\")";
            }
        }

        int? loadMount = null;
        string? linesWhy = null;
        if (!name.StartsWith("DLC_MOD_", StringComparison.Ordinal))
        {
            linesWhy = "the Autoload ASI runs only the AutoLoad.ini of folders whose names start with DLC_MOD_ (case-sensitive)";
        }
        else if (!hasIni)
        {
            linesWhy = "it has no AutoLoad.ini";
        }
        else
        {
            var (mount, problem) = FileFinder.LineMount(ini);
            if (mount >= 0) loadMount = mount;
            else linesWhy = $"its AutoLoad.ini {problem}, and the Autoload ASI skips it";
        }
        return new Use(folder, tocMount, loadMount, tocWhy is null, loadMount is not null, stops, null, tocWhy, linesWhy);
    }

    /// <summary>The GlobalTalkTableN lines of a DLC's AutoLoad.ini, by N.</summary>
    private static IEnumerable<Line> ReadLines(Dlc dlc)
    {
        var ini = Path.Combine(dlc.Path, "AutoLoad.ini");
        if (!File.Exists(ini)) return [];
        return IdAllocator.ReadPackages(ini)
            .Where(e => e.Key.StartsWith("GlobalTalkTable", StringComparison.OrdinalIgnoreCase))
            .Select(e => new Line(dlc, e.Key, int.TryParse(e.Key["GlobalTalkTable".Length..], NumberStyles.None, CultureInfo.InvariantCulture, out var n) ? n : null,
                                  e.Package, e.Export))
            .OrderBy(l => l.Number ?? int.MaxValue);
    }

    /// <summary>The table an export of the file holds, or null when the file has no BioTlkFile of that path.</summary>
    private Table? TableIn(FileChoice file, Line? line, string export)
    {
        if (!files.TryGetValue(file.File, out var tlk)) files[file.File] = tlk = TlkFile.GetCached(file.File);
        return tlk.Flags.TryGetValue(export, out var flag)
            ? new Table(line, file, export, flag, new LazyStrings(new Lazy<IReadOnlyDictionary<int, string>>(() => tlk.Strings.Value[export])))
            : null;
    }

    /// <summary>
    /// A package's BioTlkFile exports: their flags from the export table, and their strings.
    /// Small packages (DLC GlobalTlks) read flags and strings in one pass; large packages (45 MB Startup files)
    /// read only flags up front and defer strings until first lookup. Process-wide cache keyed by
    /// (canonical path, length, lastWriteTimeUtc) so modified files reload automatically and repeated calls are instant.
    /// </summary>
    private sealed class TlkFile
    {
        private readonly record struct CacheKey(string Path, long Length, long WriteTicks);

        private const long EagerStringsMaxBytes = 2L * 1024 * 1024;
        private const int MaxCacheEntries = 256;

        private static readonly object CacheGate = new();
        private static readonly Dictionary<CacheKey, TlkFile> Cache = [];

        public readonly Dictionary<string, bool> Flags = new(StringComparer.OrdinalIgnoreCase);
        public readonly Lazy<Dictionary<string, IReadOnlyDictionary<int, string>>> Strings;

        public static TlkFile GetCached(string path)
        {
            var info = new FileInfo(path);
            if (!info.Exists) return new TlkFile(path, eager: false);
            var key = new CacheKey(GamePaths.Canonical(path).ToUpperInvariant(), info.Length, info.LastWriteTimeUtc.Ticks);
            lock (CacheGate)
            {
                if (Cache.TryGetValue(key, out var cached)) return cached;
            }

            var created = new TlkFile(path, eager: info.Length <= EagerStringsMaxBytes);
            lock (CacheGate)
            {
                if (Cache.TryGetValue(key, out var race)) return race;
                if (Cache.Count >= MaxCacheEntries) Cache.Clear();
                Cache[key] = created;
            }
            return created;
        }

        private TlkFile(string path, bool eager)
        {
            if (eager)
            {
                using var pcc = MEPackageHandler.UnsafePartialLoad(path, e => e.ClassName == "BioTlkFile");
                var tables = new Dictionary<string, IReadOnlyDictionary<int, string>>(StringComparer.OrdinalIgnoreCase);
                foreach (var e in pcc.Exports.Where(e => e.ClassName == "BioTlkFile"))
                {
                    Flags.TryAdd(e.InstancedFullPath, ((ulong)e.ObjectFlags & NotForServer) != 0);
                    var strings = new Dictionary<int, string>();
                    // An id twice in one table: the first, as LEC's FindDataById finds it. Which one the game takes is not known.
                    foreach (var s in new ME1TalkFile(e).StringRefs) strings.TryAdd(s.StringID, s.Data ?? "");
                    tables.TryAdd(e.InstancedFullPath, strings);
                }
                Strings = new Lazy<Dictionary<string, IReadOnlyDictionary<int, string>>>(tables);
                return;
            }

            using (var header = MEPackageHandler.UnsafePartialLoad(path, _ => false))
            {
                foreach (var e in header.Exports.Where(e => e.ClassName == "BioTlkFile")) Flags.TryAdd(e.InstancedFullPath, ((ulong)e.ObjectFlags & NotForServer) != 0);
            }
            Strings = new Lazy<Dictionary<string, IReadOnlyDictionary<int, string>>>(() => Read(path), LazyThreadSafetyMode.ExecutionAndPublication);
        }

        private static Dictionary<string, IReadOnlyDictionary<int, string>> Read(string path)
        {
            using var pcc = MEPackageHandler.UnsafePartialLoad(path, e => e.ClassName == "BioTlkFile");
            var tables = new Dictionary<string, IReadOnlyDictionary<int, string>>(StringComparer.OrdinalIgnoreCase);
            foreach (var e in pcc.Exports.Where(e => e.ClassName == "BioTlkFile"))
            {
                var strings = new Dictionary<int, string>();
                // An id twice in one table: the first, as LEC's FindDataById finds it. Which one the game takes is not known.
                foreach (var s in new ME1TalkFile(e).StringRefs) strings.TryAdd(s.StringID, s.Data ?? "");
                tables.TryAdd(e.InstancedFullPath, strings);
            }
            return tables;
        }
    }

    /// <summary>A table's strings, read from the file the first time anything asks for them.</summary>
    private sealed class LazyStrings(Lazy<IReadOnlyDictionary<int, string>> lazy) : IReadOnlyDictionary<int, string>
    {
        private IReadOnlyDictionary<int, string> Value => lazy.Value;
        public string this[int key] => Value[key];
        public IEnumerable<int> Keys => Value.Keys;
        public IEnumerable<string> Values => Value.Values;
        public int Count => Value.Count;
        public bool ContainsKey(int key) => Value.ContainsKey(key);
        public bool TryGetValue(int key, out string value) => Value.TryGetValue(key, out value!);
        public IEnumerator<KeyValuePair<int, string>> GetEnumerator() => Value.GetEnumerator();
        System.Collections.IEnumerator System.Collections.IEnumerable.GetEnumerator() => GetEnumerator();
    }
}
