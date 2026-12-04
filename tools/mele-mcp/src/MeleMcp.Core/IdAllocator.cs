using System.Text;
using System.Text.Json;
using LegendaryExplorerCore.GameFilesystem;
using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.PlotDatabase;
using LegendaryExplorerCore.PlotDatabase.Databases;
using LegendaryExplorerCore.TLK.ME1;
using LegendaryExplorerCore.Unreal.BinaryConverters;
using static LegendaryExplorerCore.Unreal.BinaryConverters.BioStateEventMap;

namespace MeleMcp.Core;

public sealed record IdUse(int Id, IReadOnlyList<string> Sources);

public sealed record IdSourceSummary(string Source, int Count, int MinId, int MaxId);

/// <param name="Free">Checked ids no source uses, or the first free ids at or above From.</param>
/// <param name="Used">Checked ids that a source uses, or the used ids skipped while searching from From.</param>
public sealed record IdReport(string Kind, IReadOnlyList<int> Free, IReadOnlyList<IdUse> Used, IReadOnlyList<IdSourceSummary> Sources, IReadOnlyList<string> Notes);

/// <summary>
/// Game 1 plot, quest and string ids already in use: LEX's base-game plot database, LEX mod plot databases, and what the base
/// game and every installed DLC wire in their Autoload.ini (plot and quest maps, conditionals, GlobalTlk), so new ids do not collide.
/// The ids it hands out are reserved (<see cref="IdReservations"/>) until a scan finds them installed.
/// </summary>
public static class IdAllocator
{
    public static readonly string[] Kinds = ["bool", "int", "float", "conditional", "transition", "consequence", "quest", "strref"];

    private const int SearchSpan = 1_000_000;

    /// <param name="Installed">
    /// Seen by every id_alloc call: LEX's plot databases, the base game, an installed DLC. A folder or package passed in is not:
    /// another call may not pass it, so its ids do not end a reservation (<see cref="IdReservations.Release"/>).
    /// </param>
    internal sealed record Source(string Name, HashSet<int> Ids, bool Installed = true);

    internal sealed record AutoloadEntry(string Key, string Package, string Export);

    /// <param name="owner">Who the ids are for (a mod's name): its reservations are free to it, and the ids returned are reserved for it.</param>
    public static IdReport Find(MEGame game, string kind, IReadOnlyList<int>? ids, int? from, int count,
                                IReadOnlyList<string>? extraDlcFolders, IReadOnlyList<string>? packages, string? owner = null)
    {
        if (!game.IsGame1()) throw new ArgumentException("id_alloc handles Game 1 (LE1).");
        kind = kind.Trim().ToLowerInvariant();
        if (!Kinds.Contains(kind)) throw new ArgumentException($"Unknown kind '{kind}'. Use one of: {string.Join(", ", Kinds)}.");
        if (ids is not { Count: > 0 } && from is null) throw new ArgumentException("Give ids to check, or from (and count) to find free ids.");
        if (from < 0) throw new ArgumentException("from must be 0 or more: plot, quest and string ids are not negative.");
        if (count < 1) throw new ArgumentException("count must be at least 1.");
        LecHost.EnsureInitialized();

        var notes = new List<string>();
        var scanned = Collect(game, kind, extraDlcFolders ?? [], packages ?? [], notes);
        var (free, used, sources) = Choose(kind, ids, from, count, scanned, owner, IdReservations.FilePath(), DateTime.UtcNow, notes);

        notes.Add("Not scanned: a mod built into M3's library but not installed, unless its DLC folder is in extraDlcFolders (mod_check's ids "
                  + "check, after the build, is the only other check). The ids id_alloc hands out are reserved, so other calls skip them before they are built.");
        if (kind is "bool" or "int" or "float")
        {
            notes.Add("Mod plot variables are found where a plot map writes them; one a mod only reads (conditionals, conversation conditions) "
                      + "shows up only if the mod ships a plot database in LEX's ModPlotsLE1 folder.");
        }
        if (kind == "strref")
        {
            notes.Add("Conversation TLKs inside level and _LOC_ files are not scanned; pass them in packages to include them.");
        }

        var summaries = sources.Select(s => new IdSourceSummary(s.Name, s.Ids.Count, s.Ids.Min(), s.Ids.Max())).ToList();
        return new IdReport(kind, free, used, summaries, notes);
    }

    /// <summary>
    /// Find after the scan: the ids neither <paramref name="sources"/> nor another owner's reservation in <paramref name="ledger"/>
    /// uses, checked or searched from <paramref name="from"/>, then reserved for <paramref name="owner"/>. Returns the sources
    /// with those reservations added. Reservations of ids an installed source now has end first.
    /// </summary>
    internal static (List<int> Free, List<IdUse> Used, List<Source> Sources) Choose(string kind, IReadOnlyList<int>? ids, int? from, int count,
        IReadOnlyList<Source> sources, string? owner, string ledger, DateTime now, List<string> notes)
    {
        owner = string.IsNullOrWhiteSpace(owner) ? null : owner.Trim();
        using var reservations = IdReservations.Open(ledger, now);
        var released = reservations.Release(kind, sources.Where(s => s.Installed).SelectMany(s => s.Ids).ToHashSet());
        if (released.Count > 0) notes.Add($"Reservations ended for {kind} {IdReservations.Text(released)}: a scan finds them installed now.");
        var all = sources.Concat(reservations.HeldByOthers(kind, owner)).ToList();
        bool IsUsed(int id) => all.Any(s => s.Ids.Contains(id));
        IdUse Use(int id) => new(id, all.Where(s => s.Ids.Contains(id)).Select(s => s.Name).ToList());

        List<int> free;
        List<IdUse> used;
        if (ids is { Count: > 0 })
        {
            var distinct = ids.Distinct().ToList();
            free = distinct.Where(id => !IsUsed(id)).ToList();
            used = distinct.Where(IsUsed).Select(Use).ToList();
        }
        else
        {
            free = [];
            used = [];
            // In long: from + SearchSpan passes int.MaxValue for a block near the top, and int.MaxValue itself is an id.
            var end = Math.Min((long)from!.Value + SearchSpan, (long)int.MaxValue + 1);
            for (long id = from.Value; free.Count < count && id < end; id++)
            {
                if (IsUsed((int)id)) used.Add(Use((int)id));
                else free.Add((int)id);
            }
            if (free.Count < count) notes.Add($"Only {free.Count} free ids between {from} and {end - 1}.");
        }

        // Ids given to check are reserved too when free: a check is how a block picked by hand is claimed.
        var reserved = free.Where(id => id >= 0).ToList();
        if (reserved.Count > 0)
        {
            var until = reservations.Reserve(kind, owner, reserved);
            notes.Add(owner is null
                ? $"Reserved {kind} {IdReservations.Text(reserved)} until {until:yyyy-MM-dd} in {ledger}, for no owner: every later id_alloc call skips them, "
                  + "this mod's too. Give owner (the mod's name) to get your own ids back. A reservation ends once a scan finds the ids installed, or after 30 days."
                : $"Reserved {kind} {IdReservations.Text(reserved)} for '{owner}' until {until:yyyy-MM-dd} in {ledger}: other id_alloc calls skip them, "
                  + $"and a call with owner '{owner}' gets them again. A reservation ends once a scan finds the ids installed, or after 30 days.");
        }
        reservations.Save();
        return (free, used, all);
    }

    internal static List<Source> Collect(MEGame game, string kind, IReadOnlyList<string> extraDlcFolders, IReadOnlyList<string> packages, List<string> notes)
        => CollectMany(game, [kind], extraDlcFolders, packages, notes)[kind];

    private readonly record struct FileSig(string Path, long Length, long WriteTicks);

    [Flags]
    private enum ScanMask
    {
        None = 0,
        Plots = 1,
        Quests = 2,
        Conditionals = 4,
        StrRefs = 8,
    }

    private sealed record StateMapData(
        string FullPath,
        string ObjectName,
        HashSet<int> Events,
        HashSet<int> Bools,
        HashSet<int> Ints,
        HashSet<int> Floats);

    private sealed class PackageScanData
    {
        public ScanMask Mask;
        public List<StateMapData> StateMaps = [];
        public List<(string FullPath, HashSet<int> Quests)> QuestMaps = [];
        public List<(string ClassPath, HashSet<int> Conditionals)> ConditionalClasses = [];
        public int TlkCount;
        public HashSet<int> StrRefs = [];
    }

    private sealed record CachedModPlotDb(
        string SourceName,
        HashSet<int> Bools,
        HashSet<int> Ints,
        HashSet<int> Floats,
        HashSet<int> Conditionals,
        HashSet<int> Transitions);

    private const int MaxPackageCacheEntries = 512;
    private const int MaxModDbCacheEntries = 128;

    private static readonly object PkgCacheGate = new();
    private static readonly Dictionary<FileSig, PackageScanData> PkgCache = [];

    private static readonly object ModDbCacheGate = new();
    private static readonly Dictionary<FileSig, CachedModPlotDb> ModDbCache = [];

    private sealed record PackageTask(string Owner, string Path, string? Export, string Kind, bool Installed);

    /// <summary>
    /// Collects ID sources for multiple kinds in one pass: each ModPlotsLE1 JSON, AutoLoad.ini, base package
    /// (BIOC_Materials, PlotManager, Startup_INT), and DLC package is read at most once and cached by file signature.
    /// </summary>
    internal static Dictionary<string, List<Source>> CollectMany(
        MEGame game,
        IReadOnlyList<string> kinds,
        IReadOnlyList<string> extraDlcFolders,
        IReadOnlyList<string> packages,
        List<string> notes)
    {
        var distinctKinds = kinds.Distinct(StringComparer.OrdinalIgnoreCase).Select(k => k.ToLowerInvariant()).ToList();
        var byKind = distinctKinds.ToDictionary(k => k, _ => new List<Source>(), StringComparer.OrdinalIgnoreCase);

        if (distinctKinds.Any(k => k != "strref"))
        {
            foreach (var kind in distinctKinds.Where(k => k != "strref"))
            {
                Add(byKind[kind], "LEX plot database (base game)", DatabaseIds(PlotDatabases.Le1PlotDatabase, kind));
            }
            var modDbFolder = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData), "LegendaryExplorer", "ModPlotsLE1");
            foreach (var json in Directory.Exists(modDbFolder) ? Directory.EnumerateFiles(modDbFolder, "*.json") : [])
            {
                try
                {
                    var db = LoadModPlotDbCached(json);
                    foreach (var kind in distinctKinds.Where(k => k != "strref"))
                    {
                        Add(byKind[kind], db.SourceName, CachedDbIds(db, kind));
                    }
                }
                catch (Exception e)
                {
                    notes.Add($"Skipped {json}: {e.Message}");
                }
            }
        }

        var tasks = new List<PackageTask>();
        var cooked = MEDirectories.GetCookedPath(game);
        foreach (var kind in distinctKinds)
        {
            // The base game's own maps and conditionals are loaded by the engine, not by Autoload.ini.
            switch (kind)
            {
                case "bool" or "int" or "float" or "transition" or "consequence":
                    foreach (var map in new[] { "PlotManagerAuto.StateTransitionMap", "PlotManagerAuto.ConsequenceMap" }.Where(m => MapMatches(m, kind)))
                    {
                        tasks.Add(new PackageTask("base game", Path.Combine(cooked, "BIOC_Materials.pcc"), map, kind, true));
                    }
                    break;
                case "conditional":
                    tasks.Add(new PackageTask("base game", GamePaths.ResolvePackage(game, "PlotManager.pcc"), "BioAutoConditionals", kind, true));
                    break;
                case "quest":
                    tasks.Add(new PackageTask("base game", Path.Combine(cooked, "BIOC_Materials.pcc"), "PlotManagerAuto.QuestMap", kind, true));
                    break;
                case "strref":
                    tasks.Add(new PackageTask("base game", Path.Combine(cooked, "Startup_INT.pcc"), null, kind, true));
                    break;
            }
        }

        var folders = new List<(string Name, string Folder, string Ini, bool Installed)> { ("base game", cooked, Path.Combine(cooked, "Autoload.ini"), true) };
        folders.AddRange(MELoadedDLC.GetEnabledDLCFolders(game).Select(d => (Path.GetFileName(d), d, Path.Combine(d, "AutoLoad.ini"), true)));
        folders.AddRange(extraDlcFolders.Select(GamePaths.ToWindowsPath).Select(d => ($"{Path.GetFileName(d.TrimEnd('\\', '/'))} ({d})", d, Path.Combine(d, "AutoLoad.ini"), false)));

        foreach (var (name, folder, ini, installed) in folders)
        {
            if (!File.Exists(ini))
            {
                if (!Directory.Exists(folder)) notes.Add($"No folder {folder}.");
                continue;
            }
            var entries = ReadPackages(ini);
            var pkgPaths = new Dictionary<string, string?>(StringComparer.OrdinalIgnoreCase);
            foreach (var entry in entries)
            {
                var matchedKinds = distinctKinds.Where(k => EntryMatches(entry.Key, k)).ToList();
                if (matchedKinds.Count == 0) continue;
                if (!pkgPaths.TryGetValue(entry.Package, out var file))
                {
                    pkgPaths[entry.Package] = file = FindPackage(folder, entry.Package);
                }
                if (file is null)
                {
                    // Startup packages (the base game's GlobalTlk) are inside Startup_<LANG>.pcc, scanned above.
                    if (name != "base game") notes.Add($"{name}: {entry.Key} names {entry.Package}, but no {entry.Package}.pcc is in {folder}.");
                    continue;
                }
                foreach (var kind in matchedKinds)
                {
                    tasks.Add(new PackageTask(name, file, kind == "strref" ? null : entry.Export, kind, installed));
                }
            }
        }

        foreach (var package in packages)
        {
            var path = GamePaths.ResolvePackage(game, package);
            foreach (var kind in distinctKinds)
            {
                tasks.Add(new PackageTask("extra package", path, null, kind, false));
            }
        }

        // Compute the combined ScanMask per unique existing package path and load any uncached data in parallel.
        var maskByPath = new Dictionary<string, (string RawPath, ScanMask Mask)>(StringComparer.OrdinalIgnoreCase);
        foreach (var task in tasks)
        {
            if (!File.Exists(task.Path)) continue;
            var canonical = GamePaths.Canonical(task.Path);
            var mask = MaskFor(task.Kind);
            maskByPath[canonical] = maskByPath.TryGetValue(canonical, out var existing)
                ? (existing.RawPath, existing.Mask | mask)
                : (task.Path, mask);
        }

        var loaded = new Dictionary<string, PackageScanData>(StringComparer.OrdinalIgnoreCase);
        if (maskByPath.Count == 1)
        {
            var kv = maskByPath.First();
            loaded[kv.Key] = LoadPackageScanCached(kv.Value.RawPath, kv.Value.Mask);
        }
        else if (maskByPath.Count > 1)
        {
            var items = maskByPath.ToList();
            var results = new PackageScanData[items.Count];
            Parallel.For(0, items.Count, i => results[i] = LoadPackageScanCached(items[i].Value.RawPath, items[i].Value.Mask));
            for (var i = 0; i < items.Count; i++) loaded[items[i].Key] = results[i];
        }

        foreach (var task in tasks)
        {
            if (!File.Exists(task.Path))
            {
                notes.Add($"{task.Owner}: no file {task.Path}.");
                continue;
            }
            var data = loaded[GamePaths.Canonical(task.Path)];
            ApplyPackageTask(byKind[task.Kind], notes, task, data);
        }

        return byKind;
    }

    private static ScanMask MaskFor(string kind) => kind switch
    {
        "strref" => ScanMask.StrRefs,
        "conditional" => ScanMask.Conditionals,
        "quest" => ScanMask.Quests,
        _ => ScanMask.Plots,
    };

    private static CachedModPlotDb LoadModPlotDbCached(string json)
    {
        var info = new FileInfo(json);
        var sig = new FileSig(GamePaths.Canonical(json).ToUpperInvariant(), info.Length, info.LastWriteTimeUtc.Ticks);
        lock (ModDbCacheGate)
        {
            if (ModDbCache.TryGetValue(sig, out var cached)) return cached;
        }

        var db = new ModPlotDatabase { Game = MEGame.LE1 };
        db.LoadPlotsFromFile(json);
        var built = new CachedModPlotDb(
            $"LEX mod plot database {db.ModRoot?.Label ?? Path.GetFileNameWithoutExtension(json)}",
            db.Bools.Keys.Where(i => i >= 0).ToHashSet(),
            db.Ints.Keys.Where(i => i >= 0).ToHashSet(),
            db.Floats.Keys.Where(i => i >= 0).ToHashSet(),
            db.Conditionals.Keys.Where(i => i >= 0).ToHashSet(),
            db.Transitions.Keys.Where(i => i >= 0).ToHashSet());

        lock (ModDbCacheGate)
        {
            if (ModDbCache.Count >= MaxModDbCacheEntries) ModDbCache.Clear();
            ModDbCache[sig] = built;
        }
        return built;
    }

    private static IEnumerable<int> CachedDbIds(CachedModPlotDb db, string kind) => kind switch
    {
        "bool" => db.Bools,
        "int" => db.Ints,
        "float" => db.Floats,
        "conditional" => db.Conditionals,
        "transition" => db.Transitions,
        _ => [],
    };

    private static PackageScanData LoadPackageScanCached(string path, ScanMask needed)
    {
        var info = new FileInfo(path);
        var sig = new FileSig(GamePaths.Canonical(path).ToUpperInvariant(), info.Length, info.LastWriteTimeUtc.Ticks);
        PackageScanData? existing;
        ScanMask missing;
        lock (PkgCacheGate)
        {
            if (PkgCache.TryGetValue(sig, out existing) && (existing.Mask & needed) == needed)
            {
                return existing;
            }
            missing = existing is null ? needed : needed & ~existing.Mask;
        }

        var partial = ReadPackageScan(path, missing);
        lock (PkgCacheGate)
        {
            if (!PkgCache.TryGetValue(sig, out var current))
            {
                if (PkgCache.Count >= MaxPackageCacheEntries) PkgCache.Clear();
                PkgCache[sig] = partial;
                return partial;
            }
            MergeScanData(current, partial);
            return current;
        }
    }

    private static PackageScanData ReadPackageScan(string path, ScanMask mask)
    {
        var wantPlots = (mask & ScanMask.Plots) != 0;
        var wantQuests = (mask & ScanMask.Quests) != 0;
        var wantConds = (mask & ScanMask.Conditionals) != 0;
        var wantStrRefs = (mask & ScanMask.StrRefs) != 0;

        bool Predicate(ExportEntry e) =>
            (wantPlots && e.ClassName == "BioStateEventMap")
            || (wantQuests && e.ClassName == "BioQuestMap")
            || (wantStrRefs && e.ClassName == "BioTlkFile");

        var data = new PackageScanData { Mask = mask };
        using var pcc = MEPackageHandler.UnsafePartialLoad(path, Predicate);

        if (wantConds)
        {
            var classesByUIndex = new Dictionary<int, (string FullPath, HashSet<int> Ids)>();
            foreach (var e in pcc.Exports)
            {
                if (e.ClassName == "Class") classesByUIndex[e.UIndex] = (e.InstancedFullPath, []);
            }
            foreach (var e in pcc.Exports)
            {
                if (e.ClassName != "Function") continue;
                if (!classesByUIndex.TryGetValue(e.idxLink, out var cls)) continue;
                var n = e.ObjectName.Name;
                if (n.Length > 1 && n[0] == 'F' && n[1..].All(char.IsAsciiDigit))
                {
                    cls.Ids.Add(int.Parse(n[1..]));
                }
            }
            foreach (var (_, entry) in classesByUIndex)
            {
                if (entry.Ids.Count > 0) data.ConditionalClasses.Add((entry.FullPath, entry.Ids));
            }
        }

        if (wantPlots)
        {
            foreach (var e in pcc.Exports.Where(x => x.ClassName == "BioStateEventMap"))
            {
                var bin = ObjectBinary.From<BioStateEventMap>(e);
                var events = new HashSet<int>();
                var bools = new HashSet<int>();
                var ints = new HashSet<int>();
                var floats = new HashSet<int>();
                foreach (var ev in bin.StateEvents)
                {
                    if (ev.ID >= 0) events.Add(ev.ID);
                    foreach (var el in ev.Elements)
                    {
                        switch (el)
                        {
                            case BioStateEventElementBool b:
                                if (b.GlobalBool >= 0) bools.Add(b.GlobalBool);
                                break;
                            case BioStateEventElementSubstate s:
                                if (s.GlobalBool >= 0) bools.Add(s.GlobalBool);
                                if (s.ParentIndex >= 0) bools.Add(s.ParentIndex);
                                foreach (var sib in s.SiblingIndices) if (sib >= 0) bools.Add(sib);
                                break;
                            case BioStateEventElementInt i:
                                if (i.GlobalInt >= 0) ints.Add(i.GlobalInt);
                                break;
                            case BioStateEventElementFloat f:
                                if (f.GlobalFloat >= 0) floats.Add(f.GlobalFloat);
                                break;
                        }
                    }
                }
                data.StateMaps.Add(new StateMapData(e.InstancedFullPath, e.ObjectName.Instanced, events, bools, ints, floats));
            }
        }

        if (wantQuests)
        {
            foreach (var e in pcc.Exports.Where(x => x.ClassName == "BioQuestMap"))
            {
                var qids = ObjectBinary.From<BioQuestMap>(e).Quests.Select(q => q.ID).Where(i => i >= 0).ToHashSet();
                data.QuestMaps.Add((e.InstancedFullPath, qids));
            }
        }

        if (wantStrRefs)
        {
            foreach (var e in pcc.Exports.Where(x => x.ClassName == "BioTlkFile"))
            {
                data.TlkCount++;
                foreach (var r in new ME1TalkFile(e).StringRefs)
                {
                    if (r.StringID >= 0) data.StrRefs.Add(r.StringID);
                }
            }
        }

        return data;
    }

    private static void MergeScanData(PackageScanData target, PackageScanData added)
    {
        if ((added.Mask & ScanMask.Plots) != 0 && (target.Mask & ScanMask.Plots) == 0) target.StateMaps = added.StateMaps;
        if ((added.Mask & ScanMask.Quests) != 0 && (target.Mask & ScanMask.Quests) == 0) target.QuestMaps = added.QuestMaps;
        if ((added.Mask & ScanMask.Conditionals) != 0 && (target.Mask & ScanMask.Conditionals) == 0) target.ConditionalClasses = added.ConditionalClasses;
        if ((added.Mask & ScanMask.StrRefs) != 0 && (target.Mask & ScanMask.StrRefs) == 0)
        {
            target.TlkCount = added.TlkCount;
            target.StrRefs = added.StrRefs;
        }
        target.Mask |= added.Mask;
    }

    private static void ApplyPackageTask(List<Source> sources, List<string> notes, PackageTask task, PackageScanData data)
    {
        var file = Path.GetFileName(task.Path);
        if (task.Kind == "conditional")
        {
            var matched = data.ConditionalClasses
                .Where(c => task.Export is null || c.ClassPath.Equals(task.Export, StringComparison.OrdinalIgnoreCase))
                .SelectMany(c => c.Conditionals);
            Add(sources, $"{task.Owner}: {file} {task.Export ?? "classes"}", matched, task.Installed);
            return;
        }
        if (task.Kind == "strref")
        {
            if (data.TlkCount == 0)
            {
                notes.Add($"{task.Owner}: {file} has no BioTlkFile export.");
                return;
            }
            Add(sources, $"{task.Owner}: {file} ({data.TlkCount} BioTlkFile)", data.StrRefs, task.Installed);
            return;
        }
        if (task.Kind == "quest")
        {
            var targets = data.QuestMaps
                .Where(q => task.Export is null || q.FullPath.Equals(task.Export, StringComparison.OrdinalIgnoreCase))
                .ToList();
            if (targets.Count == 0)
            {
                notes.Add($"{task.Owner}: {file} has no BioQuestMap export.");
                return;
            }
            foreach (var (fullPath, qids) in targets) Add(sources, $"{task.Owner}: {file} {fullPath}", qids, task.Installed);
            return;
        }

        var maps = data.StateMaps
            .Where(m => task.Export is null
                ? MapMatches(m.ObjectName, task.Kind)
                : m.FullPath.Equals(task.Export, StringComparison.OrdinalIgnoreCase))
            .ToList();
        if (maps.Count == 0)
        {
            notes.Add($"{task.Owner}: {file} has no {task.Export ?? "plot map"} export.");
            return;
        }
        foreach (var map in maps)
        {
            var ids = task.Kind switch
            {
                "transition" or "consequence" => map.Events,
                "bool" => map.Bools,
                "int" => map.Ints,
                "float" => map.Floats,
                _ => [],
            };
            Add(sources, $"{task.Owner}: {file} {map.FullPath}", ids, task.Installed);
        }
    }

    private static IEnumerable<int> DatabaseIds(PlotDatabaseBase db, string kind) => kind switch
    {
        "bool" => db.Bools.Keys,
        "int" => db.Ints.Keys,
        "float" => db.Floats.Keys,
        "conditional" => db.Conditionals.Keys,
        "transition" => db.Transitions.Keys,
        _ => [],
    };

    private static void Add(List<Source> sources, string name, IEnumerable<int> ids, bool installed = true)
    {
        var set = ids.Where(i => i >= 0).ToHashSet();
        if (set.Count > 0) sources.Add(new Source(name, set, installed));
    }

    /// <summary>Transitions live in StateTransitionMaps, consequences in ConsequenceMaps; variables are written by both.</summary>
    private static bool MapMatches(string mapName, string kind) => kind switch
    {
        "transition" => mapName.EndsWith("StateTransitionMap", StringComparison.OrdinalIgnoreCase),
        "consequence" => mapName.EndsWith("ConsequenceMap", StringComparison.OrdinalIgnoreCase),
        _ => true,
    };

    private static bool EntryMatches(string key, string kind) => kind switch
    {
        "transition" => key.StartsWith("PlotManagerStateTransitionMap", StringComparison.OrdinalIgnoreCase),
        "consequence" => key.StartsWith("PlotManagerConsequenceMap", StringComparison.OrdinalIgnoreCase),
        "bool" or "int" or "float" => key.StartsWith("PlotManagerStateTransitionMap", StringComparison.OrdinalIgnoreCase)
                                      || key.StartsWith("PlotManagerConsequenceMap", StringComparison.OrdinalIgnoreCase),
        "conditional" => key.StartsWith("PlotManagerConditionals", StringComparison.OrdinalIgnoreCase),
        "quest" => key.StartsWith("PlotManagerQuestMap", StringComparison.OrdinalIgnoreCase),
        "strref" => key.StartsWith("GlobalTalkTable", StringComparison.OrdinalIgnoreCase),
        _ => false,
    };

    /// <summary>The [Packages] entries of an Autoload.ini whose value is Package.Export.</summary>
    internal static List<AutoloadEntry> ReadPackages(string ini)
    {
        var entries = new List<AutoloadEntry>();
        var inPackages = false;
        foreach (var raw in File.ReadLines(ini))
        {
            var line = raw.Trim();
            if (line.StartsWith('['))
            {
                inPackages = line.Equals("[Packages]", StringComparison.OrdinalIgnoreCase);
                continue;
            }
            var eq = line.IndexOf('=');
            if (!inPackages || eq <= 0) continue;
            var value = line[(eq + 1)..].Trim();
            var dot = value.IndexOf('.');
            if (dot <= 0) continue;
            entries.Add(new AutoloadEntry(line[..eq].Trim(), value[..dot], value[(dot + 1)..]));
        }
        return entries;
    }

    internal static string? FindPackage(string folder, string package) =>
        Directory.EnumerateFiles(folder, package + ".pcc", SearchOption.AllDirectories).FirstOrDefault();
}

/// <summary>
/// The ids id_alloc handed out that no scan sees yet. An id goes free, chosen (in a YAML or a tool argument), built, installed,
/// and <see cref="IdAllocator.Collect"/> sees only installed ids and the folders passed in: without this ledger, two calls
/// before an install hand out the same ids. One file per Windows user, shared by every session's server:
/// %LOCALAPPDATA%\mele-mcp\id-reservations.json, or the file <see cref="FileEnvVar"/> names (tests). It is read and written under
/// a lock file and written beside, then moved over, so two servers never lose each other's reservations.
/// </summary>
internal sealed class IdReservations : IDisposable
{
    internal const string FileEnvVar = "MELE_ID_RESERVATIONS";

    /// <summary>A reservation no scan has found installed by then ends: a mod given up on does not hold its ids for ever.</summary>
    internal static readonly TimeSpan Lifetime = TimeSpan.FromDays(30);

    /// <param name="Owner">id_alloc's owner (a mod's name), compared ignoring case; null: none, held against every later call.</param>
    /// <param name="Reserved">UTC.</param>
    internal sealed record Entry(string Kind, string? Owner, int First, int Last, DateTime Reserved);

    private static readonly JsonSerializerOptions Json = new()
    {
        WriteIndented = true,
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        PropertyNameCaseInsensitive = true,
    };

    private readonly string path;
    private readonly FileStream gate;
    private readonly DateTime now;
    private List<Entry> entries;
    private bool changed;

    private IdReservations(string path, FileStream gate, DateTime now, List<Entry> entries, bool changed)
    {
        this.path = path;
        this.gate = gate;
        this.now = now;
        this.entries = entries;
        this.changed = changed;
    }

    internal IReadOnlyList<Entry> Entries => entries;

    internal static string FilePath()
    {
        var custom = Environment.GetEnvironmentVariable(FileEnvVar);
        return string.IsNullOrWhiteSpace(custom)
            ? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "mele-mcp", "id-reservations.json")
            : GamePaths.ToWindowsPath(custom);
    }

    /// <summary>Takes the lock (until Dispose) and reads the file; reservations older than <see cref="Lifetime"/> are dropped.</summary>
    internal static IdReservations Open(string path, DateTime now)
    {
        var full = Path.GetFullPath(path);
        Directory.CreateDirectory(Path.GetDirectoryName(full)!);
        var gate = Lock(full + ".lock");
        try
        {
            List<Entry> read = [];
            if (File.Exists(full))
            {
                try
                {
                    read = JsonSerializer.Deserialize<List<Entry>>(File.ReadAllText(full), Json) ?? [];
                }
                catch (JsonException e)
                {
                    throw new InvalidDataException($"{full} is not an id reservation file ({e.Message}). Fix it, or delete it to drop every reservation.", e);
                }
            }
            var live = read.Where(e => e.Kind is not null && e.First <= e.Last && e.Reserved + Lifetime > now).ToList();
            return new IdReservations(full, gate, now, live, live.Count != read.Count);
        }
        catch (Exception)
        {
            gate.Dispose();
            throw;
        }
    }

    /// <summary>Ends the reservations of <paramref name="kind"/> ids an installed source now has; returns those ids.</summary>
    internal List<int> Release(string kind, HashSet<int> installed)
    {
        var released = new List<int>();
        var kept = new List<Entry>();
        foreach (var entry in entries)
        {
            if (entry.Kind != kind || !Ids(entry).Any(installed.Contains))
            {
                kept.Add(entry);
                continue;
            }
            released.AddRange(Ids(entry).Where(installed.Contains));
            kept.AddRange(Ranges(Ids(entry).Where(id => !installed.Contains(id))).Select(r => entry with { First = r.First, Last = r.Last }));
        }
        if (released.Count > 0)
        {
            entries = kept;
            changed = true;
        }
        return released;
    }

    /// <summary>The <paramref name="kind"/> ids reserved for anyone but <paramref name="owner"/>, a source per owner.</summary>
    internal List<IdAllocator.Source> HeldByOthers(string kind, string? owner) =>
        entries.Where(e => e.Kind == kind && !SameOwner(e.Owner, owner))
            .GroupBy(e => e.Owner ?? "", StringComparer.OrdinalIgnoreCase)
            .Select(g => new IdAllocator.Source(
                $"reserved by id_alloc {(g.Key.Length == 0 ? "for no owner" : $"for '{g.First().Owner}'")} until {g.Max(e => e.Reserved) + Lifetime:yyyy-MM-dd}",
                g.SelectMany(Ids).ToHashSet(), Installed: false))
            .ToList();

    /// <summary>Reserves <paramref name="ids"/> for <paramref name="owner"/> from now (an owner's own ids again start anew); returns when they end.</summary>
    internal DateTime Reserve(string kind, string? owner, IReadOnlyCollection<int> ids)
    {
        var set = ids.ToHashSet();
        var kept = new List<Entry>();
        foreach (var entry in entries)
        {
            if (entry.Kind != kind || !SameOwner(entry.Owner, owner) || !Ids(entry).Any(set.Contains))
            {
                kept.Add(entry);
                continue;
            }
            kept.AddRange(Ranges(Ids(entry).Where(id => !set.Contains(id))).Select(r => entry with { First = r.First, Last = r.Last }));
        }
        kept.AddRange(Ranges(set).Select(r => new Entry(kind, owner, r.First, r.Last, now)));
        entries = kept;
        changed = true;
        return now + Lifetime;
    }

    /// <summary>Writes the file when anything changed: beside it, then moved over it, so a reader never sees half a file.</summary>
    internal void Save()
    {
        if (!changed) return;
        AtomicFile.WriteAllText(path, JsonSerializer.Serialize(entries.OrderBy(e => e.Kind, StringComparer.Ordinal).ThenBy(e => e.First).ToList(), Json), new UTF8Encoding(false));
        changed = false;
    }

    public void Dispose() => gate.Dispose();

    /// <summary>8421-8425, 8430.</summary>
    internal static string Text(IEnumerable<int> ids)
    {
        var ranges = Ranges(ids).Select(r => r.First == r.Last ? $"{r.First}" : $"{r.First}-{r.Last}").ToList();
        return ranges.Count <= 10 ? string.Join(", ", ranges) : $"{string.Join(", ", ranges.Take(10))}, ... ({ranges.Count} ranges)";
    }

    private static List<(int First, int Last)> Ranges(IEnumerable<int> ids)
    {
        var ranges = new List<(int First, int Last)>();
        foreach (var id in ids.Distinct().Order())
        {
            if (ranges.Count > 0 && (long)ranges[^1].Last + 1 == id) ranges[^1] = (ranges[^1].First, id);
            else ranges.Add((id, id));
        }
        return ranges;
    }

    private static IEnumerable<int> Ids(Entry entry)
    {
        for (long id = entry.First; id <= entry.Last; id++) yield return (int)id;
    }

    private static bool SameOwner(string? a, string? b) => a is not null && b is not null && a.Equals(b, StringComparison.OrdinalIgnoreCase);

    /// <summary>One id_alloc call at a time in every server: the ledger is read, changed and written under it.</summary>
    private static FileStream Lock(string file)
    {
        var deadline = DateTime.UtcNow.AddSeconds(10);
        while (true)
        {
            try
            {
                return new FileStream(file, FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
            }
            catch (IOException) when (DateTime.UtcNow < deadline)
            {
                Thread.Sleep(50);
            }
            catch (IOException e)
            {
                throw new IOException($"Another id_alloc call has held {file} for 10 s: try again.", e);
            }
        }
    }
}
