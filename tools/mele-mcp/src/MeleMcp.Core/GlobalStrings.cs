using LegendaryExplorerCore.GameFilesystem;
using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.TLK.ME1;

namespace MeleMcp.Core;

/// <summary>Game 1 global strings for one language: the base game's GlobalTlk and every installed DLC's GlobalTalkTable.</summary>
public static class GlobalStrings
{
    private readonly record struct FileKey(string Path, long Length, long WriteTicks);
    private readonly record struct BaseInstalledKey(MEGame Game, string Language, long Signature);

    private const int MaxFileCacheEntries = 256;
    private const int MaxBaseCacheEntries = 32;

    private static readonly object FileGate = new();
    private static readonly Dictionary<FileKey, KeyValuePair<int, string>[]> FileCache = [];

    private static readonly object BaseGate = new();
    private static readonly Dictionary<BaseInstalledKey, Dictionary<int, string>> BaseCache = [];

    /// <summary>
    /// Strings of <c>Startup_&lt;LANG&gt;.pcc</c> GlobalTlk, then of each enabled DLC's GlobalTalkTable package
    /// (<c>&lt;pkg&gt;_&lt;LANG&gt;.pcc</c>, or <c>&lt;pkg&gt;.pcc</c> for INT). A DLC string overrides a base one with the same id.
    /// Only the female/default copy (<c>GlobalTlk_tlk</c>) is read.
    /// Cached by file/folder signatures so repeated reads in a persistent server avoid re-decoding 45 MB Startup files.
    /// </summary>
    /// <param name="extraDlcFolders">DLC folders read last, e.g. a mod's library copy before it is installed.</param>
    public static Dictionary<int, string> Load(MEGame game, string language, IReadOnlyList<string>? extraDlcFolders = null)
    {
        LecHost.EnsureInitialized();
        var lang = language.Trim().ToUpperInvariant();
        var baseStrings = LoadBaseAndInstalled(game, lang);
        var strings = new Dictionary<int, string>(baseStrings);
        if (extraDlcFolders is not null)
        {
            foreach (var dlc in extraDlcFolders) ReadDlc(dlc, lang, strings);
        }
        return strings;
    }

    private static Dictionary<int, string> LoadBaseAndInstalled(MEGame game, string lang)
    {
        var cooked = MEDirectories.GetCookedPath(game);
        var paths = new List<string>();
        var startup = Path.Combine(cooked, $"Startup_{lang}.pcc");
        if (File.Exists(startup)) paths.Add(startup);

        foreach (var dlc in MELoadedDLC.GetEnabledDLCFolders(game).OrderBy(d => MELoadedDLC.GetMountPriority(d, game)))
        {
            CollectDlcFiles(dlc, lang, paths);
        }

        var key = new BaseInstalledKey(game, lang, SignatureOf(paths));
        lock (BaseGate)
        {
            if (BaseCache.TryGetValue(key, out var cached)) return cached;
        }

        var strings = new Dictionary<int, string>();
        foreach (var path in paths) ApplyEntries(ReadFileCached(path), strings);

        lock (BaseGate)
        {
            if (BaseCache.Count >= MaxBaseCacheEntries) BaseCache.Clear();
            BaseCache[key] = strings;
        }
        return strings;
    }

    /// <summary>The strings of one DLC folder's GlobalTalkTable packages (AutoLoad.ini) for a language.</summary>
    internal static void ReadDlc(string dlc, string language, Dictionary<int, string> strings)
    {
        var lang = language.Trim().ToUpperInvariant();
        var paths = new List<string>();
        CollectDlcFiles(dlc, lang, paths);
        foreach (var path in paths) ApplyEntries(ReadFileCached(path), strings);
    }

    private static void CollectDlcFiles(string dlc, string lang, List<string> paths)
    {
        var ini = Path.Combine(dlc, "AutoLoad.ini");
        if (!File.Exists(ini)) return;
        foreach (var entry in IdAllocator.ReadPackages(ini).Where(e => e.Key.StartsWith("GlobalTalkTable", StringComparison.OrdinalIgnoreCase)))
        {
            var file = IdAllocator.FindPackage(dlc, lang == "INT" ? entry.Package : $"{entry.Package}_{lang}")
                       ?? IdAllocator.FindPackage(dlc, entry.Package);
            if (file is not null) paths.Add(file);
        }
    }

    private static KeyValuePair<int, string>[] ReadFileCached(string path)
    {
        var info = new FileInfo(path);
        if (!info.Exists) return [];
        var key = new FileKey(GamePaths.Canonical(path).ToUpperInvariant(), info.Length, info.LastWriteTimeUtc.Ticks);
        lock (FileGate)
        {
            if (FileCache.TryGetValue(key, out var cached)) return cached;
        }

        var list = new List<KeyValuePair<int, string>>();
        using (var pcc = MEPackageHandler.UnsafePartialLoad(path, IsDefaultTlk))
        {
            foreach (var tlk in pcc.Exports.Where(IsDefaultTlk))
            {
                foreach (var s in new ME1TalkFile(tlk).StringRefs) list.Add(new KeyValuePair<int, string>(s.StringID, s.Data ?? ""));
            }
        }
        var array = list.ToArray();

        lock (FileGate)
        {
            if (FileCache.Count >= MaxFileCacheEntries) FileCache.Clear();
            FileCache[key] = array;
        }
        return array;
    }

    private static void ApplyEntries(KeyValuePair<int, string>[] entries, Dictionary<int, string> strings)
    {
        foreach (var kv in entries) strings[kv.Key] = kv.Value;
    }

    private static long SignatureOf(List<string> paths)
    {
        var hash = new HashCode();
        hash.Add(paths.Count);
        foreach (var path in paths)
        {
            var info = new FileInfo(path);
            hash.Add(path, StringComparer.OrdinalIgnoreCase);
            hash.Add(info.Exists);
            if (info.Exists)
            {
                hash.Add(info.Length);
                hash.Add(info.LastWriteTimeUtc.Ticks);
            }
        }
        return hash.ToHashCode();
    }

    private static bool IsDefaultTlk(ExportEntry e) => e.ClassName == "BioTlkFile" && e.ObjectName.Name == "GlobalTlk_tlk";
}
