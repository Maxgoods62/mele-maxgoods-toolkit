using LegendaryExplorerCore.Kismet;
using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.Unreal.ObjectInfo;

namespace MeleMcp.Core;

public sealed record KismetSlots(IReadOnlyList<string> Outputs, IReadOnlyList<string> Variables, IReadOnlyList<string> Events);

public sealed record KismetAddResult(string Path, ExportRow Sequence, ExportRow Created, KismetSlots Slots, string? BackupPath);

public sealed record KismetLinkResult(string Path, ExportRow Source, string Kind, string Link, ExportRow Target, string? BackupPath);

public sealed record KismetBatchObject(string Name, string ClassName);

public sealed record KismetBatchLink(string Source, string Kind, string Link, string Target, int InputIndex = 0);

public sealed record KismetBatchOpResult(
    ExportRow Sequence,
    IReadOnlyDictionary<string, ExportRow> Created,
    int LinksAdded,
    int PropertiesSet);

public sealed record KismetBatchResult(
    string Path,
    ExportRow Sequence,
    IReadOnlyDictionary<string, ExportRow> Created,
    int LinksAdded,
    int PropertiesSet,
    string? BackupPath);

/// <summary>Adds Kismet objects to a sequence and links them, through LEC's SequenceObjectCreator and KismetHelper.</summary>
public static class KismetEditor
{
    public static KismetAddResult Add(MEGame game, string fileOrPath, string sequence, string className, bool backup = true)
    {
        var ((seqRow, created, slots, path), backupPath) = PackageWriter.Edit(game, fileOrPath, backup, pcc =>
        {
            using var cache = new PackageCache();
            var (seq, obj) = AddIn(pcc, sequence, className, cache);
            return (ExportInspector.Row(seq), ExportInspector.Row(obj), Slots(obj), pcc.FilePath);
        });

        return new KismetAddResult(path, seqRow, created, slots, backupPath);
    }

    /// <summary>
    /// kind: output (source's output link named <paramref name="link"/> → target's input <paramref name="inputIndex"/>),
    /// variable (source's variable slot → target variable), event (source's event slot → target event).
    /// </summary>
    public static KismetLinkResult Link(MEGame game, string fileOrPath, string source, string kind, string link, string target, int inputIndex, bool backup = true)
    {
        var ((src, dst, path), backupPath) = PackageWriter.Edit(game, fileOrPath, backup, pcc =>
        {
            var from = ExportInspector.Resolve(pcc, source);
            var to = ExportInspector.Resolve(pcc, target);
            LinkIn(from, kind, link, to, inputIndex);
            return (ExportInspector.Row(from), ExportInspector.Row(to), pcc.FilePath);
        });

        return new KismetLinkResult(path, src, kind, link, dst, backupPath);
    }

    /// <summary>
    /// Creates Kismet objects, links them, and sets properties inside one sequence in a single package save.
    /// All aliases, link slots, and property paths are validated in memory before saving: any failure leaves the file untouched.
    /// </summary>
    public static KismetBatchResult Batch(
        MEGame game,
        string fileOrPath,
        string sequence,
        IReadOnlyList<KismetBatchObject> objects,
        IReadOnlyList<KismetBatchLink> links,
        IReadOnlyList<PropertyChange> sets,
        bool backup = true)
    {
        var ((opResult, path), backupPath) = PackageWriter.Edit(game, fileOrPath, backup, pcc =>
        {
            using var cache = new PackageCache();
            var aliases = new Dictionary<string, int>(StringComparer.Ordinal);
            var result = BatchIn(pcc, sequence, objects, links, sets, cache, aliases);
            return (result, pcc.FilePath);
        });

        return new KismetBatchResult(path, opResult.Sequence, opResult.Created, opResult.LinksAdded, opResult.PropertiesSet, backupPath);
    }

    internal static (ExportEntry Sequence, ExportEntry Created) AddIn(IMEPackage pcc, string sequence, string className, PackageCache cache, IReadOnlyDictionary<string, int>? aliases = null)
    {
        var seq = PropertyEditor.ResolveExport(pcc, sequence, aliases);
        if (!seq.IsA("Sequence")) throw new ArgumentException($"#{seq.UIndex} is a {seq.ClassName}, not a Sequence.");
        var obj = SequenceObjectCreator.CreateSequenceObject(seq, className, cache);
        return (seq, obj);
    }

    internal static void LinkIn(ExportEntry from, string kind, string link, ExportEntry to, int inputIndex)
    {
        var (names, create) = kind.ToLowerInvariant() switch
        {
            "output" => (KismetHelper.GetOutputLinkNames(from), (Action)(() => KismetHelper.CreateOutputLink(from, link, to, inputIndex))),
            "variable" => (KismetHelper.GetVariableLinksOfNode(from).Select(v => v.LinkDesc).ToList(), () => KismetHelper.CreateVariableLink(from, link, to)),
            "event" => (KismetHelper.GetEventLinksOfNode(from).Select(e => e.LinkDesc).ToList(), () => KismetHelper.CreateEventLink(from, link, to)),
            _ => throw new ArgumentException("kind must be output, variable or event."),
        };
        // KismetHelper silently does nothing for an unknown link name.
        if (!names.Contains(link))
        {
            throw new ArgumentException($"#{from.UIndex} has no {kind} link '{link}'. It has: {string.Join(", ", names.Select(n => $"'{n}'"))}.");
        }
        create();
    }

    internal static KismetBatchOpResult BatchIn(
        IMEPackage pcc,
        string sequence,
        IReadOnlyList<KismetBatchObject> objects,
        IReadOnlyList<KismetBatchLink> links,
        IReadOnlyList<PropertyChange> sets,
        PackageCache cache,
        IDictionary<string, int> aliases)
    {
        var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (var obj in objects)
        {
            if (string.IsNullOrWhiteSpace(obj.Name)) throw new ArgumentException("Kismet batch object name must be non-empty.");
            if (obj.Name.StartsWith('#')) throw new ArgumentException($"Kismet batch object name '{obj.Name}' cannot start with '#'.");
            if (string.IsNullOrWhiteSpace(obj.ClassName)) throw new ArgumentException($"Kismet batch object '{obj.Name}' needs a className.");
            if (!seen.Add(obj.Name) || aliases.ContainsKey(obj.Name)) throw new ArgumentException($"Duplicate alias '{obj.Name}'.");
        }

        var readAliases = (IReadOnlyDictionary<string, int>)aliases;
        var seq = PropertyEditor.ResolveExport(pcc, sequence, readAliases);
        if (!seq.IsA("Sequence")) throw new ArgumentException($"#{seq.UIndex} is a {seq.ClassName}, not a Sequence.");

        var created = new Dictionary<string, ExportRow>(objects.Count, StringComparer.Ordinal);
        foreach (var obj in objects)
        {
            var entry = SequenceObjectCreator.CreateSequenceObject(seq, obj.ClassName, cache);
            created[obj.Name] = ExportInspector.Row(entry);
            aliases[obj.Name] = entry.UIndex;
        }

        foreach (var l in links)
        {
            var from = PropertyEditor.ResolveExport(pcc, l.Source, readAliases);
            var to = PropertyEditor.ResolveExport(pcc, l.Target, readAliases);
            LinkIn(from, l.Kind, l.Link, to, l.InputIndex);
        }

        var propertiesSet = sets.Count > 0 ? PropertyEditor.ApplyIn(pcc, sets, readAliases).Count : 0;
        return new KismetBatchOpResult(ExportInspector.Row(seq), created, links.Count, propertiesSet);
    }

    internal static KismetSlots Slots(ExportEntry obj) => new(
        KismetHelper.GetOutputLinkNames(obj),
        KismetHelper.GetVariableLinksOfNode(obj).Select(v => v.LinkDesc).ToList(),
        KismetHelper.GetEventLinksOfNode(obj).Select(e => e.LinkDesc).ToList());
}
