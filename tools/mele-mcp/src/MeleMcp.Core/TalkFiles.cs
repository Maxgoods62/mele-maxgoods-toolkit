using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.TLK;
using LegendaryExplorerCore.TLK.ME1;

namespace MeleMcp.Core;

/// <param name="Female">LE2/LE3: the .tlk file's female table text for this id. LE1 keeps male and female in separate exports.</param>
public sealed record TlkString(int Id, string Text, string? Female = null);

public sealed record TlkFileStrings(ExportRow TalkFile, int StringCount, IReadOnlyList<TlkString> Strings);

public sealed record TlkStringChange(int Id, string? OldText, string NewText);

public sealed record TlkFileEdit(ExportRow TalkFile, IReadOnlyList<TlkStringChange> Changes);

public sealed record TlkEdits(string Path, IReadOnlyList<TlkFileEdit> Files, string? BackupPath);

/// <summary>Game 1 strings: <c>BioTlkFile</c> exports inside packages (mod GlobalTlk files, conversation TLK sets).</summary>
public static class TalkFiles
{
    public static IReadOnlyList<TlkFileStrings> Get(
        MEGame game,
        string fileOrPath,
        string? export,
        int? id,
        string? textContains,
        int limit,
        IReadOnlyList<string>? exports = null,
        IReadOnlyList<int>? ids = null)
    {
        RequireGame1(game);
        ValidateExportArgs(export, exports);
        using var pcc = PackageInspector.OpenPartial(game, fileOrPath, e => e.ClassName == "BioTlkFile");
        var idSet = BuildIdSet(id, ids);
        return Targets(pcc, export, exports).Select(e =>
        {
            var tlk = new ME1TalkFile(e);
            var matches = tlk.StringRefs
                .Where(s => (idSet is null || idSet.Contains(s.StringID))
                            && (textContains is null || (s.Data?.Contains(textContains, StringComparison.OrdinalIgnoreCase) ?? false)))
                .Take(limit)
                .Select(s => new TlkString(s.StringID, s.Data ?? ""))
                .ToList();
            return new TlkFileStrings(ExportInspector.Row(e), tlk.StringRefs.Count, matches);
        }).ToList();
    }

    /// <summary>Adds or replaces strings in every BioTlkFile of the package (male and female copies), or in selected exports. Skips saving when nothing changed.</summary>
    public static TlkEdits Set(
        MEGame game,
        string fileOrPath,
        IReadOnlyList<TlkString> strings,
        string? export,
        IReadOnlyList<string>? exports = null,
        bool backup = true)
    {
        RequireGame1(game);
        ValidateExportArgs(export, exports);
        ValidateStrings(strings);

        LecHost.EnsureInitialized();
        var path = GamePaths.ResolvePackage(game, fileOrPath);
        PackageWriter.EnsureWritable(game, path);
        using var pcc = MEPackageHandler.OpenMEPackage(path, forceLoadFromDisk: true);
        var (edits, changed) = WriteTargetsIn(pcc, strings, export, exports);
        if (!changed) return new TlkEdits(pcc.FilePath, edits, null);
        var backupPath = PackageWriter.Save(pcc, backup);
        return new TlkEdits(pcc.FilePath, edits, backupPath);
    }

    /// <summary>Writes strings to targeted BioTlkFile exports inside an open package. Returns the edits and whether any export changed.</summary>
    internal static (List<TlkFileEdit> Edits, bool Changed) WriteTargetsIn(
        IMEPackage pcc,
        IReadOnlyList<TlkString> strings,
        string? export,
        IReadOnlyList<string>? exports = null)
    {
        RequireGame1(pcc.Game);
        ValidateExportArgs(export, exports);
        ValidateStrings(strings);

        var edits = new List<TlkFileEdit>();
        var changed = false;
        foreach (var target in Targets(pcc, export, exports))
        {
            var changes = WriteIn(target, strings, out var targetChanged);
            changed |= targetChanged;
            edits.Add(new TlkFileEdit(ExportInspector.Row(target), changes));
        }
        return (edits, changed);
    }

    /// <summary>Adds or replaces strings in one BioTlkFile export of an open package. Leaves the export as it is when every string already has its text.</summary>
    internal static List<TlkStringChange> WriteIn(ExportEntry target, IReadOnlyList<TlkString> strings) => WriteIn(target, strings, out _);

    internal static List<TlkStringChange> WriteIn(ExportEntry target, IReadOnlyList<TlkString> strings, out bool changed)
    {
        var tlk = new ME1TalkFile(target);
        var byId = new Dictionary<int, int>(tlk.StringRefs.Count);
        for (var i = 0; i < tlk.StringRefs.Count; i++) byId.TryAdd(tlk.StringRefs[i].StringID, i);

        var changes = new List<TlkStringChange>(strings.Count);
        changed = false;
        foreach (var s in strings)
        {
            string? old = null;
            if (byId.TryGetValue(s.Id, out var idx))
            {
                var existing = tlk.StringRefs[idx];
                old = existing.Data;
                if (old != s.Text || existing.Flags != 1)
                {
                    if (existing.Flags == 1) existing.Data = s.Text;
                    else tlk.StringRefs[idx] = new TLKStringRef(s.Id, s.Text);
                    changed = true;
                }
            }
            else
            {
                var added = new TLKStringRef(s.Id, s.Text);
                byId[s.Id] = tlk.StringRefs.Count;
                tlk.AddString(added);
                changed = true;
            }
            changes.Add(new TlkStringChange(s.Id, old, s.Text));
        }
        // Re-encoding builds a new Huffman tree, which can differ in bytes from the one the file has (vanilla TLKs do).
        if (!changed) return changes;

        var huffman = new HuffmanCompression();
        huffman.LoadInputData(tlk.StringRefs);
        huffman.SerializeTalkfileToExport(target);
        return changes;
    }

    internal static HashSet<int>? BuildIdSet(int? id, IReadOnlyList<int>? ids)
    {
        if (id is null && ids is null) return null;
        var set = new HashSet<int>();
        if (id is { } single) set.Add(single);
        if (ids is not null) set.UnionWith(ids);
        return set;
    }

    private static void ValidateExportArgs(string? export, IReadOnlyList<string>? exports)
    {
        if (export is not null && exports is { Count: > 0 })
        {
            throw new ArgumentException("Pass export or exports, not both.");
        }
    }

    private static void ValidateStrings(IReadOnlyList<TlkString> strings)
    {
        if (strings.Count == 0) throw new ArgumentException("No strings given.");
        if (strings.Any(s => s.Female is not null)) throw new ArgumentException("LE1 has no female table: male and female are separate BioTlkFile exports (export).");
    }

    private static List<ExportEntry> Targets(IMEPackage pcc, string? export, IReadOnlyList<string>? exports)
    {
        List<ExportEntry> targets;
        if (exports is { Count: > 0 })
        {
            targets = exports.Select(spec => ExportInspector.Resolve(pcc, spec)).ToList();
        }
        else if (export is not null)
        {
            targets = [ExportInspector.Resolve(pcc, export)];
        }
        else
        {
            targets = pcc.Exports.Where(e => e.ClassName == "BioTlkFile").ToList();
        }
        if (targets.Count == 0) throw new ArgumentException($"{pcc.FilePath} has no BioTlkFile export.");
        if (targets.FirstOrDefault(e => e.ClassName != "BioTlkFile") is { } wrong)
        {
            throw new ArgumentException($"#{wrong.UIndex} is a {wrong.ClassName}, not a BioTlkFile.");
        }
        return targets;
    }

    private static void RequireGame1(MEGame game)
    {
        if (!game.IsGame1()) throw new ArgumentException("Package TLKs are Game 1 only; LE2/LE3 strings live in .tlk files.");
    }
}
