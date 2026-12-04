using LegendaryExplorerCore.Packages;

namespace MeleMcp.Core;

public sealed record ClassCount(string ClassName, int Count);

public sealed record PackageSummary(
    string Path,
    string Game,
    long FileSize,
    bool IsCompressed,
    int NameCount,
    int ImportCount,
    int ExportCount,
    int LocalTalkFileCount,
    IReadOnlyList<ClassCount> TopExportClasses);

public static class PackageInspector
{
    /// <summary>
    /// Fully loads a package (not quickLoad, so the export table is decompressed and readable). Caller disposes it.
    /// </summary>
    public static IMEPackage Open(MEGame game, string fileOrPath)
    {
        LecHost.EnsureInitialized();
        var path = GamePaths.ResolvePackage(game, fileOrPath);
        return MEPackageHandler.OpenMEPackage(path, forceLoadFromDisk: true);
    }

    /// <summary>
    /// Partially loads a package for read-only inspection: tables are read in full, while export data is decompressed only
    /// for exports matching <paramref name="predicate"/>. Caller disposes it.
    /// </summary>
    public static IMEPackage OpenPartial(MEGame game, string fileOrPath, Func<ExportEntry, bool> predicate)
    {
        LecHost.EnsureInitialized();
        var path = GamePaths.ResolvePackage(game, fileOrPath);
        return MEPackageHandler.UnsafePartialLoad(path, predicate);
    }

    /// <summary>
    /// Lazily loads a package for read-only inspection: tables are read in full, and individual exports are decompressed on
    /// demand via <see cref="ILazyLoadPackage.LoadExport(ExportEntry, bool)"/>. Backed by an in-memory stream so zero OS
    /// file handles remain open (LEC's <see cref="MEPackageHandler.UnsafeLazyLoad(string)"/> leaks its FileStream until
    /// finalization, which blocks subsequent <see cref="PackageWriter.Save"/> / <see cref="AtomicFile"/> overwrites in a
    /// persistent server). Caller disposes it.
    /// </summary>
    public static ILazyLoadPackage OpenLazy(MEGame game, string fileOrPath)
    {
        LecHost.EnsureInitialized();
        var path = GamePaths.ResolvePackage(game, fileOrPath);
        var stream = MEPackageHandler.ReadAllFileBytesIntoMemoryStream(path);
        return MEPackageHandler.UnsafeLazyLoadFromStream(stream, path);
    }

    /// <summary>
    /// Loads all UnrealScript type-definition exports (<see cref="PackageExtensions.IsScriptExport"/>: Class, ScriptStruct,
    /// Enum, State, Function, Const, and all *Property classes) in a lazily opened package. LEC's <c>GetProperties()</c>
    /// dynamically walks <c>UField.Next</c> chains on custom mod classes/structs/enums defined in the package and returns
    /// empty properties if those exports are unloaded.
    /// </summary>
    internal static void LoadTypeSchema(ILazyLoadPackage pcc, HashSet<int>? loaded = null)
    {
        foreach (var e in pcc.Exports)
        {
            if (!e.IsScriptExport()) continue;
            if (loaded is null || loaded.Add(e.UIndex)) pcc.LoadExport(e);
        }
    }

    public static PackageSummary Summarize(MEGame game, string fileOrPath, int topClasses = 15)
    {
        // Only Game 1 packages carry embedded BioTlkFile/BioTlkFileSet exports; skipping all other export data avoids
        // decompressing megabytes of meshes/textures/audio just to summarize tables.
        using var pcc = OpenPartial(game, fileOrPath, e => game.IsGame1() && e.ClassName is "BioTlkFile" or "BioTlkFileSet");

        var classes = pcc.Exports
            .GroupBy(e => e.ClassName)
            .Select(g => new ClassCount(g.Key, g.Count()))
            .OrderByDescending(c => c.Count)
            .ThenBy(c => c.ClassName, StringComparer.Ordinal)
            .Take(topClasses)
            .ToList();

        return new PackageSummary(
            Path: pcc.FilePath,
            Game: pcc.Game.ToString(),
            FileSize: pcc.FileSize,
            IsCompressed: pcc.IsCompressed,
            NameCount: pcc.NameCount,
            ImportCount: pcc.ImportCount,
            ExportCount: pcc.ExportCount,
            LocalTalkFileCount: pcc.LocalTalkFiles?.Count ?? 0,
            TopExportClasses: classes);
    }
}
