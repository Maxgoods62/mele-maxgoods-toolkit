using System.Collections.Concurrent;
using LegendaryExplorerCore.GameFilesystem;
using LegendaryExplorerCore.Helpers;
using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.Shaders;
using LegendaryExplorerCore.Unreal;
using LegendaryExplorerCore.Unreal.BinaryConverters;

namespace Lectool;

/// <summary>File identity for signature-keyed caches: never stale when a file changes on disk.</summary>
internal readonly record struct FileSig(string CanonicalPath, long Length, long LastWriteTicks)
{
    public static FileSig? Of(string path)
    {
        if (string.IsNullOrWhiteSpace(path)) return null;
        var canonical = MeleMcp.Core.GamePaths.Canonical(path);
        var info = new FileInfo(canonical);
        if (!info.Exists) return null;
        return new FileSig(canonical, info.Length, info.LastWriteTimeUtc.Ticks);
    }
}

/// <summary>
/// Thread-safe, signature-keyed read-only PackageCache for import resolution (pkgcheck unsafeLoad: true).
/// Reloads an entry automatically if the underlying file's size or write time changes.
/// </summary>
internal sealed class SignatureUnsafePackageCache : PackageCache
{
    private readonly Dictionary<string, FileSig> _sigs = new(StringComparer.OrdinalIgnoreCase);
    private readonly List<IMEPackage> _retired = new();

    public SignatureUnsafePackageCache()
    {
        AlwaysOpenFromDisk = true;
    }

    public override IMEPackage GetCachedPackage(string packagePath, bool openIfNotInCache = true, Func<string, IMEPackage> openPackageMethod = null)
    {
        if (packagePath == null) return null;
        var sig = FileSig.Of(packagePath);
        if (sig is null)
        {
            lock (syncObj)
            {
                if (Cache.TryRemove(packagePath, out var gone)) _retired.Add(gone);
                _sigs.Remove(packagePath);
            }
            return null;
        }

        lock (syncObj)
        {
            if (Cache.TryGetValue(packagePath, out var cached) && _sigs.TryGetValue(packagePath, out var oldSig) && oldSig == sig.Value)
            {
                LastAccessMap[packagePath] = DateTime.UtcNow;
                return cached;
            }
            if (Cache.TryRemove(packagePath, out var stale))
            {
                _retired.Add(stale);
                _sigs.Remove(packagePath);
            }
            if (!openIfNotInCache) return null;

            // Always use table-only partial load from a single sequential read (zero FileStream seeking).
            var pkg = openPackageMethod != null
                ? openPackageMethod(packagePath)
                : SessionCaches.OpenPartialFromMemory(packagePath, static _ => false);
            Cache[packagePath] = pkg;
            _sigs[packagePath] = sig.Value;
            LastAccessMap[packagePath] = DateTime.UtcNow;
            return pkg;
        }
    }

    public override void InsertIntoCache(IMEPackage package)
    {
        if (package?.FilePath == null) return;
        var sig = FileSig.Of(package.FilePath);
        lock (syncObj)
        {
            Cache[package.FilePath] = package;
            if (sig is not null) _sigs[package.FilePath] = sig.Value;
            LastAccessMap[package.FilePath] = DateTime.UtcNow;
        }
    }

    public new void Dispose()
    {
        lock (syncObj)
        {
            foreach (var p in _retired) p.Dispose();
            _retired.Clear();
        }
        base.Dispose();
    }
}

/// <summary>
/// Process-scoped, thread-safe, signature-keyed read-only caches shared across serve/batch commands.
/// Every entry is keyed by a signature of its on-disk inputs (AGENTS.md: never cleared by hand).
/// </summary>
internal sealed class SessionCaches : IDisposable
{
    private readonly object _shaderGate = new();
    private readonly Dictionary<MEGame, (FileSig Sig, HashSet<StaticParameterSet> Sets)> _globalShaders = new();

    private readonly ConcurrentDictionary<FileSig, HashSet<string>> _likeKeys = new();

    private readonly object _importGate = new();
    private readonly Dictionary<MEGame, SignatureUnsafePackageCache> _unsafeImportCaches = new();
    private readonly ConcurrentDictionary<(string CanonicalDir, long WriteTicks), HashSet<string>> _dirFiles = new();
    private readonly ConcurrentDictionary<(MEGame Game, string Ifp, long LoadedSig, string LocalDir, long LocalDirTicks), ResolvedImportSummary> _resolvedImports = new();

    internal readonly record struct ResolvedImportSummary(bool Found, string ClassName, string ClassPackage, string FileName);

    /// <summary>
    /// Reads the file in one sequential syscall into a MemoryStream, then runs table-only/filtered UnsafePartialLoadFromStream
    /// (avoiding thousands of unbuffered FileStream seeks over NTFS or WSL 9P).
    /// </summary>
    public static IMEPackage OpenPartialFromMemory(string path, Func<ExportEntry, bool> predicate)
    {
        using var ms = MEPackageHandler.ReadAllFileBytesIntoMemoryStream(path);
        return MEPackageHandler.UnsafePartialLoadFromStream(ms, path, predicate);
    }

    public (string CanonicalDir, long WriteTicks, HashSet<string> Files) GetDirectoryFiles(string dir)
    {
        if (string.IsNullOrEmpty(dir)) return ("", 0, null);
        var canon = MeleMcp.Core.GamePaths.Canonical(dir);
        var info = new DirectoryInfo(canon);
        if (!info.Exists) return (canon, 0, null);
        var ticks = info.LastWriteTimeUtc.Ticks;
        var files = _dirFiles.GetOrAdd((canon, ticks), static k =>
            new HashSet<string>(Directory.GetFiles(k.CanonicalDir), StringComparer.OrdinalIgnoreCase));
        return (canon, ticks, files);
    }

    internal readonly record struct PkgCheckScope(MEGame Game, long LoadedSig, string LocalDir, long LocalDirTicks, HashSet<string> LocalFiles, PackageCache Cache);

    public PkgCheckScope BeginPkgCheckScope(MEGame game, string pkgDir)
    {
        long loadedSig = 0;
        try
        {
            MeleMcp.Core.GamePaths.LoadedFiles(game);
            var bioGame = MEDirectories.GetBioGamePath(game);
            var dlcDir = MEDirectories.GetDLCPath(game);
            loadedSig = ComputeSimpleFolderSig(bioGame, dlcDir, game.CookedDirName());
        }
        catch { /* fake/incomplete install in tests */ }

        var (localDir, localTicks, localFiles) = GetDirectoryFiles(pkgDir);
        var cache = GetUnsafeImportCache(game);
        return new PkgCheckScope(game, loadedSig, localDir.ToLowerInvariant(), localTicks, localFiles, cache);
    }

    public ResolvedImportSummary ResolveImportCached(in PkgCheckScope scope, ImportEntry import, Func<ExportEntry, string> classPackageOf)
    {
        var key = (scope.Game, import.InstancedFullPath.ToLowerInvariant(), scope.LoadedSig, scope.LocalDir, scope.LocalDirTicks);
        var localCache = scope.Cache;
        var localFiles = scope.LocalFiles;
        return _resolvedImports.GetOrAdd(key, _ =>
        {
            var resolved = LegendaryExplorerCore.Packages.CloningImportingAndRelinking.EntryImporter.ResolveImport(
                import, localCache, unsafeLoad: true, localDirFiles: localFiles);
            if (resolved == null) return new ResolvedImportSummary(false, null, null, null);
            return new ResolvedImportSummary(true, resolved.ClassName, classPackageOf(resolved), Path.GetFileName(resolved.FileRef.FilePath));
        });
    }

    private static long ComputeSimpleFolderSig(string bioGame, string dlcDir, string cookedDirName)
    {
        var hash = new HashCode();
        if (bioGame != null)
        {
            var c = new DirectoryInfo(Path.Combine(bioGame, cookedDirName));
            if (c.Exists) hash.Add(c.LastWriteTimeUtc.Ticks);
        }
        if (dlcDir != null)
        {
            var d = new DirectoryInfo(dlcDir);
            if (d.Exists) hash.Add(d.LastWriteTimeUtc.Ticks);
        }
        return hash.ToHashCode();
    }

    // Bounded LRU of full read-only source packages (e.g., BIOA_NOR10_03_GM_LAY.pcc across 40x texpng).
    // Each entry carries its own lock so callers operating on one source package serialize safely while
    // different source packages run concurrently.
    private const int MaxReadOnlyPackages = 4;
    private readonly object _lruGate = new();
    private readonly LinkedList<CachedSourcePackage> _lru = new();

    internal sealed class CachedSourcePackage : IDisposable
    {
        public required FileSig Sig { get; init; }
        public required IMEPackage Package { get; init; }
        public object Gate { get; } = new();
        public int ActiveUsers;
        public bool Evicted;
        public void Dispose() => Package.Dispose();
    }

    private static int MaterialShaderMapsOffset(MEGame game) => game switch
    {
        MEGame.ME3 => 206341927,
        MEGame.ME2 => 132795914,
        MEGame.ME1 => 69550225,
        MEGame.LE3 => 1263553925,
        MEGame.LE2 => 1014140890,
        MEGame.LE1 => 720539980,
        _ => 0,
    };

    /// <summary>
    /// Removes StaticParameterSets present in the game's global RefShaderCache.
    /// Reads the 731 MB RefShaderCache-PC-D3D-SM5.upk at most ONCE per (game, FileSig).
    /// </summary>
    public void RemoveGlobalShaderParamSets(HashSet<StaticParameterSet> noShaders, MEGame game)
    {
        if (noShaders.Count == 0) return;
        var filePath = RefShaderCacheReader.ShaderFilePath(game);
        if (string.IsNullOrEmpty(filePath)) return;
        var sig = FileSig.Of(filePath);
        if (sig is null) return;

        HashSet<StaticParameterSet> globalSet;
        lock (_shaderGate)
        {
            if (_globalShaders.TryGetValue(game, out var cached) && cached.Sig == sig.Value)
            {
                globalSet = cached.Sets;
            }
            else
            {
                globalSet = LoadAllGlobalShaderParamSets(game, filePath);
                if (globalSet != null) _globalShaders[game] = (sig.Value, globalSet);
            }
        }

        if (globalSet != null)
        {
            noShaders.ExceptWith(globalSet);
        }
        else
        {
            // Fallback to LEC's direct scanner if the hardcoded offset didn't match.
            RefShaderCacheReader.RemoveStaticParameterSetsThatAreInTheGlobalCache(noShaders, game);
        }
    }

    private static HashSet<StaticParameterSet> LoadAllGlobalShaderParamSets(MEGame game, string filePath)
    {
        int offset = MaterialShaderMapsOffset(game);
        if (offset <= 0) return null;
        try
        {
            using var fs = new FileStream(filePath, FileMode.Open, FileAccess.Read, FileShare.Read, 1024 * 100, FileOptions.SequentialScan);
            if (fs.Length <= offset + 4) return null;
            using var shaderCachePackage = MEPackageHandler.OpenMEPackageFromStream(fs, quickLoad: true);

            // Mirror RefShaderCacheReader.ReadNames exactly.
            fs.JumpTo(shaderCachePackage.NameOffset);
            var names = new List<string>(shaderCachePackage.NameCount);
            for (int i = 0; i < shaderCachePackage.NameCount; i++)
            {
                var name = fs.ReadUnrealString();
                names.Add(name);
                if (shaderCachePackage.Game == MEGame.ME1 && shaderCachePackage.Platform != MEPackage.GamePlatform.PS3)
                    fs.Skip(8);
                else if (shaderCachePackage.Game == MEGame.ME2 && shaderCachePackage.Platform != MEPackage.GamePlatform.PS3)
                    fs.Skip(4);
            }
            shaderCachePackage.restoreNames(names);

            var sc = new SerializingContainer(fs, shaderCachePackage, true);
            sc.ms.JumpTo(offset);
            int count = fs.ReadInt32();
            var set = new HashSet<StaticParameterSet>(Math.Max(0, count));
            for (int i = 0; i < count; i++)
            {
                StaticParameterSet sps = null;
                sc.Serialize(ref sps);
                if (sps != null) set.Add(sps);
                if (game >= MEGame.ME3) sc.ms.Skip(8);
                int nextMSMOffset = sc.ms.ReadInt32();
                sc.ms.Skip(nextMSMOffset - sc.ms.Position);
            }
            return set;
        }
        catch
        {
            return null;
        }
    }

    /// <summary>
    /// Cached export+import "IFP|ClassName" keys for pkgcheck --like reference packages,
    /// opened via table-only UnsafePartialLoad (zero export decompression).
    /// </summary>
    public HashSet<string> GetLikeKeys(string path)
    {
        var sig = FileSig.Of(path);
        if (sig is null)
        {
            // Let LEC throw its normal FileNotFoundException on missing --like path.
            using var missing = MEPackageHandler.OpenMEPackage(path, forceLoadFromDisk: true);
            return new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        }
        return _likeKeys.GetOrAdd(sig.Value, static s =>
        {
            var keys = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            using var r = OpenPartialFromMemory(s.CanonicalPath, static _ => false);
            foreach (var x in r.Exports) keys.Add(x.InstancedFullPath + "|" + x.ClassName);
            foreach (var x in r.Imports) keys.Add(x.InstancedFullPath + "|" + x.ClassName);
            return keys;
        });
    }

    /// <summary>Shared signature-keyed table-only PackageCache for ResolveImport(unsafeLoad: true).</summary>
    public PackageCache GetUnsafeImportCache(MEGame game)
    {
        // Refresh LEC's loaded files list if the game's folders changed (keyed by FolderSignature).
        try { MeleMcp.Core.GamePaths.LoadedFiles(game); } catch { /* fake/incomplete install in unit tests */ }
        lock (_importGate)
        {
            if (!_unsafeImportCaches.TryGetValue(game, out var cache))
            {
                cache = new SignatureUnsafePackageCache();
                _unsafeImportCaches[game] = cache;
            }
            return cache;
        }
    }

    /// <summary>
    /// Executes an action with a read-only full package held in a bounded signature-keyed LRU cache.
    /// Used in serve/batch mode for repeated reads from the same large source package (e.g. 40x texpng).
    /// </summary>
    public T WithReadOnlyPackage<T>(string path, Func<IMEPackage, T> action)
    {
        var sig = FileSig.Of(path);
        if (sig is null)
        {
            using var pcc = MEPackageHandler.OpenMEPackage(path);
            return action(pcc);
        }

        CachedSourcePackage entry = null;
        CachedSourcePackage disposeNow = null;
        lock (_lruGate)
        {
            for (var node = _lru.First; node != null; node = node.Next)
            {
                if (node.Value.Sig == sig.Value)
                {
                    _lru.Remove(node);
                    _lru.AddFirst(node);
                    entry = node.Value;
                    entry.ActiveUsers++;
                    break;
                }
            }
        }

        if (entry == null)
        {
            var opened = MEPackageHandler.OpenMEPackage(sig.Value.CanonicalPath, forceLoadFromDisk: true);
            var created = new CachedSourcePackage { Sig = sig.Value, Package = opened };
            lock (_lruGate)
            {
                for (var node = _lru.First; node != null; node = node.Next)
                {
                    if (node.Value.Sig == sig.Value)
                    {
                        _lru.Remove(node);
                        _lru.AddFirst(node);
                        entry = node.Value;
                        entry.ActiveUsers++;
                        break;
                    }
                }
                if (entry == null)
                {
                    created.ActiveUsers = 1;
                    _lru.AddFirst(created);
                    entry = created;
                    if (_lru.Count > MaxReadOnlyPackages)
                    {
                        var victim = _lru.Last!.Value;
                        _lru.RemoveLast();
                        victim.Evicted = true;
                        if (victim.ActiveUsers == 0) disposeNow = victim;
                    }
                }
                else
                {
                    disposeNow = created;
                }
            }
            disposeNow?.Dispose();
        }

        try
        {
            lock (entry.Gate)
            {
                return action(entry.Package);
            }
        }
        finally
        {
            bool shouldDispose = false;
            lock (_lruGate)
            {
                entry.ActiveUsers--;
                if (entry.Evicted && entry.ActiveUsers == 0) shouldDispose = true;
            }
            if (shouldDispose) entry.Dispose();
        }
    }

    public void Dispose()
    {
        lock (_importGate)
        {
            foreach (var c in _unsafeImportCaches.Values) c.Dispose();
            _unsafeImportCaches.Clear();
        }
        lock (_lruGate)
        {
            foreach (var e in _lru) lock (e.Gate) { e.Dispose(); }
            _lru.Clear();
        }
    }
}
