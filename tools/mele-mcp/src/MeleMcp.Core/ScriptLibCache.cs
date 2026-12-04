using LegendaryExplorerCore.GameFilesystem;
using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.UnrealScript;

namespace MeleMcp.Core;

/// <summary>
/// Process-wide, signature-keyed read-only caches for UnrealScript <see cref="FileLib"/> and base <see cref="PackageCache"/>
/// instances. Keyed by file length, last-write time, and <see cref="GamePaths.FolderSignature"/> (never cleared by hand),
/// and backed by in-memory streams so zero OS file handles are held open on Windows (saves/moves on the same file are never blocked).
/// </summary>
internal static class ScriptLibCache
{
    private const int MaxEntries = 4;

    internal readonly record struct FileSig(string CanonicalPath, long Length, long WriteTicks, MEGame Game, long FolderSig);

    internal sealed class Entry : IDisposable
    {
        public required FileSig Key { get; init; }
        public required ILazyLoadPackage Package { get; init; }
        public required MemoryStream Stream { get; init; }
        public required PackageCache Cache { get; init; }
        public required UnrealScriptOptionsPackage Usop { get; init; }
        public required FileLib Lib { get; init; }
        public object Lock { get; } = new();
        internal int ActiveUsers;
        internal bool Evicted;
        private readonly HashSet<int> loaded = [];

        public void EnsureExportLoaded(ExportEntry export)
        {
            if (loaded.Add(export.UIndex)) Package.LoadExport(export);
        }

        public void EnsureExportWithArchetypesLoaded(ExportEntry export)
        {
            for (IEntry? cur = export; cur is ExportEntry exp; cur = exp.Archetype)
            {
                EnsureExportLoaded(exp);
            }
        }

        public void EnsureScriptExportsLoaded()
        {
            foreach (var e in Package.Exports)
            {
                if (e.IsScriptExport() || e.IsDefaultObject || e.IsInDefaultsTree()) EnsureExportLoaded(e);
            }
        }

        public void Dispose()
        {
            Lib.Dispose();
            Cache.Dispose();
            Package.Dispose();
            Stream.Dispose();
        }
    }

    private static readonly object Gate = new();
    private static readonly LinkedList<Entry> Lru = new();
    private static readonly Dictionary<string, LinkedListNode<Entry>> ByPath = new(StringComparer.OrdinalIgnoreCase);

    /// <summary>
    /// Runs <paramref name="work"/> against a signature-validated, read-only lazy package and initialized <see cref="FileLib"/>.
    /// Repeated calls on the same unchanged package reuse both the in-memory package and initialized symbol table.
    /// </summary>
    public static T WithReadOnlyLib<T>(MEGame game, string fileOrPath, Func<Entry, T> work)
    {
        LecHost.EnsureInitialized();
        var path = GamePaths.ResolvePackage(game, fileOrPath);
        var sig = SignatureOf(game, path);

        Entry? entry;
        List<Entry>? toDispose = null;
        void MarkEvicted(Entry e)
        {
            e.Evicted = true;
            if (e.ActiveUsers == 0) (toDispose ??= []).Add(e);
        }

        lock (Gate)
        {
            if (ByPath.TryGetValue(sig.CanonicalPath, out var node))
            {
                if (node.Value.Key == sig)
                {
                    Lru.Remove(node);
                    Lru.AddFirst(node);
                    entry = node.Value;
                    entry.ActiveUsers++;
                }
                else
                {
                    Lru.Remove(node);
                    ByPath.Remove(sig.CanonicalPath);
                    MarkEvicted(node.Value);
                    entry = null;
                }
            }
            else
            {
                entry = null;
            }
        }
        DisposeAll(toDispose);
        toDispose = null;

        if (entry is null)
        {
            var created = BuildEntry(sig, path);
            lock (Gate)
            {
                if (ByPath.TryGetValue(sig.CanonicalPath, out var existing) && existing.Value.Key == sig)
                {
                    (toDispose ??= []).Add(created);
                    Lru.Remove(existing);
                    Lru.AddFirst(existing);
                    entry = existing.Value;
                }
                else
                {
                    if (existing is not null)
                    {
                        Lru.Remove(existing);
                        ByPath.Remove(sig.CanonicalPath);
                        MarkEvicted(existing.Value);
                    }
                    var node = Lru.AddFirst(created);
                    ByPath[sig.CanonicalPath] = node;
                    while (Lru.Count > MaxEntries)
                    {
                        var last = Lru.Last!;
                        Lru.RemoveLast();
                        ByPath.Remove(last.Value.Key.CanonicalPath);
                        MarkEvicted(last.Value);
                    }
                    entry = created;
                }
                entry.ActiveUsers++;
            }
            DisposeAll(toDispose);
        }

        try
        {
            lock (entry.Lock)
            {
                return work(entry);
            }
        }
        finally
        {
            var disposeNow = false;
            lock (Gate)
            {
                entry.ActiveUsers--;
                if (entry.Evicted && entry.ActiveUsers == 0) disposeNow = true;
            }
            if (disposeNow) entry.Dispose();
        }
    }

    private static void DisposeAll(List<Entry>? list)
    {
        if (list is null) return;
        foreach (var e in list) e.Dispose();
    }

    private static Entry BuildEntry(FileSig sig, string path)
    {
        var ms = MEPackageHandler.ReadAllFileBytesIntoMemoryStream(path);
        ILazyLoadPackage? pcc = null;
        PackageCache? cache = null;
        FileLib? lib = null;
        try
        {
            pcc = MEPackageHandler.UnsafeLazyLoadFromStream(ms, path);
            cache = new PackageCache();
            var usop = new UnrealScriptOptionsPackage { Cache = cache };
            lib = new FileLib(pcc);
            var entry = new Entry { Key = sig, Package = pcc, Stream = ms, Cache = cache, Usop = usop, Lib = lib };
            entry.EnsureScriptExportsLoaded();
            if (!lib.Initialize(usop))
            {
                throw new InvalidOperationException("Script symbols failed to load: " + string.Join("; ", lib.InitializationLog.Content.Take(5)));
            }
            return entry;
        }
        catch
        {
            lib?.Dispose();
            cache?.Dispose();
            pcc?.Dispose();
            ms.Dispose();
            throw;
        }
    }

    private static FileSig SignatureOf(MEGame game, string path)
    {
        var info = new FileInfo(path);
        if (!info.Exists) throw new FileNotFoundException($"No package file {path}.");
        var folderSig = GamePaths.FolderSignature(MEDirectories.GetBioGamePath(game), MEDirectories.GetDLCPath(game), game.CookedDirName());
        return new FileSig(GamePaths.Canonical(path), info.Length, info.LastWriteTimeUtc.Ticks, game, folderSig);
    }
}
