using System.Text.Json;
using LegendaryExplorerCore.Packages;

namespace MeleMcp.Core;

public sealed record PkgBatchOpResult(string Op, object Result);

public sealed record PkgBatchResult(
    string Path,
    int OpsRun,
    IReadOnlyList<PkgBatchOpResult> Results,
    IReadOnlyDictionary<string, int> Named,
    string? BackupPath);

public sealed record BatchConvNodeAdded(
    string Node,
    int ExportId,
    IReadOnlyList<ExportRow> NodeData,
    IReadOnlyList<string> FaceFxLines,
    IReadOnlyList<string> Notes);

public sealed record BatchConvLinkResult(string Change);

public sealed record BatchExportSetResult(IReadOnlyList<AppliedChange> Changes);

public sealed record BatchTlkSetResult(IReadOnlyList<TlkFileEdit> Files);

public sealed record BatchKismetAddResult(ExportRow Sequence, ExportRow Created, KismetSlots Slots);

public sealed record BatchKismetLinkResult(ExportRow Source, string Kind, string Link, ExportRow Target);

public sealed record BatchCloneResult(ExportRow Source, ExportRow Copy, int ClonedExportCount, bool AddedToLevelActors);

public sealed record BatchRenameResult(ExportRow Before, ExportRow After);

public sealed record BatchPortResult(
    string SourcePath,
    ExportRow Source,
    ExportRow Ported,
    int NewExportCount,
    int NewImportCount,
    bool AddedToLevelActors,
    IReadOnlyList<string> RelinkReport);

/// <summary>
/// Runs a sequence of heterogeneous mutations on one package in a single open, one shared <see cref="PackageCache"/>,
/// and one atomic <see cref="PackageWriter.Save"/>. Any validation or execution failure throws before saving,
/// leaving the package on disk untouched.
/// </summary>
public static class PackageBatch
{
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        PropertyNameCaseInsensitive = true,
    };

    public static PkgBatchResult Run(MEGame game, string fileOrPath, IReadOnlyList<JsonElement> ops, bool backup = true)
    {
        if (ops.Count == 0) throw new ArgumentException("No ops given.");

        var ((results, named, path), backupPath) = PackageWriter.Edit(game, fileOrPath, backup, pcc =>
        {
            using var cache = new PackageCache();
            var openSources = new Dictionary<string, IMEPackage>(StringComparer.OrdinalIgnoreCase);
            var namedAliases = new Dictionary<string, int>(StringComparer.Ordinal);
            var convSessions = new Dictionary<int, ConversationEditor.EditSession>();
            var opResults = new List<PkgBatchOpResult>(ops.Count);

            void FlushConversations()
            {
                if (convSessions.Count == 0) return;
                foreach (var session in convSessions.Values) session.Flush();
                convSessions.Clear();
            }

            ConversationEditor.EditSession GetConvSession(string exportSpec)
            {
                var conv = PropertyEditor.ResolveExport(pcc, exportSpec, namedAliases);
                if (conv.ClassName != "BioConversation")
                {
                    throw new ArgumentException($"#{conv.UIndex} is a {conv.ClassName}, not a BioConversation.");
                }
                if (!convSessions.TryGetValue(conv.UIndex, out var session))
                {
                    convSessions[conv.UIndex] = session = new ConversationEditor.EditSession(pcc, conv);
                }
                return session;
            }

            void RegisterAlias(string? alias, int uIndex)
            {
                if (string.IsNullOrWhiteSpace(alias)) return;
                if (alias.StartsWith('#')) throw new ArgumentException($"Alias '{alias}' cannot start with '#'.");
                if (!namedAliases.TryAdd(alias, uIndex)) throw new ArgumentException($"Duplicate alias '{alias}'.");
            }

            try
            {
                for (var i = 0; i < ops.Count; i++)
                {
                    var item = ops[i];
                    if (item.ValueKind != JsonValueKind.Object)
                    {
                        throw new ArgumentException($"op[{i}] must be a JSON object.");
                    }
                    var opName = RequiredString(item, "op", i).Trim().ToLowerInvariant();
                    try
                    {
                        object result = opName switch
                        {
                            "conv_add_node" => RunConvAddNode(game, pcc, item, GetConvSession, i),
                            "conv_link" => RunConvLink(game, pcc, item, GetConvSession, i),
                            "export_set_batch" => RunAfterFlush(FlushConversations, () => RunExportSetBatch(pcc, item, namedAliases, i)),
                            "tlk_set" => RunAfterFlush(FlushConversations, () => RunTlkSet(pcc, item, namedAliases, i)),
                            "kismet_batch" => RunAfterFlush(FlushConversations, () => RunKismetBatch(pcc, item, cache, namedAliases, i)),
                            "kismet_add" => RunAfterFlush(FlushConversations, () => RunKismetAdd(pcc, item, cache, namedAliases, RegisterAlias, i)),
                            "kismet_link" => RunAfterFlush(FlushConversations, () => RunKismetLink(pcc, item, namedAliases, i)),
                            "export_clone" => RunAfterFlush(FlushConversations, () => RunExportClone(pcc, item, namedAliases, RegisterAlias, i)),
                            "export_rename" => RunAfterFlush(FlushConversations, () => RunExportRename(pcc, item, namedAliases, i)),
                            "export_import" => RunAfterFlush(FlushConversations, () => RunExportImport(game, pcc, item, cache, openSources, namedAliases, RegisterAlias, i)),
                            _ => throw new ArgumentException($"Unknown op '{opName}'. Supported: conv_add_node, conv_link, export_set_batch, tlk_set, kismet_batch, kismet_add, kismet_link, export_clone, export_rename, export_import."),
                        };
                        opResults.Add(new PkgBatchOpResult(opName, result));
                    }
                    catch (ArgumentException e) when (!e.Message.StartsWith($"op[{i}]", StringComparison.Ordinal))
                    {
                        throw new ArgumentException($"op[{i}] ({opName}): {e.Message}", e);
                    }
                }
                FlushConversations();
                return (opResults, namedAliases, pcc.FilePath);
            }
            finally
            {
                foreach (var src in openSources.Values) src.Dispose();
            }
        });

        return new PkgBatchResult(path, results.Count, results, named, backupPath);
    }

    private static object RunAfterFlush(Action flush, Func<object> action)
    {
        flush();
        return action();
    }

    private static BatchConvNodeAdded RunConvAddNode(MEGame game, IMEPackage pcc, JsonElement item, Func<string, ConversationEditor.EditSession> getSession, int index)
    {
        if (!game.IsGame1()) throw new ArgumentException("conv_add_node handles Game 1 (LE1) conversations.");
        var export = RequiredString(item, "export", index);
        var template = RequiredString(item, "template", index);
        var strRef = RequiredInt(item, "strRef", index);
        var length = OptionalFloat(item, "length", index);
        var keepPlot = OptionalBool(item, "keepPlot", false, index);

        var session = getSession(export);
        var added = ConversationEditor.AddNodeIn(pcc, session.Conv, template, strRef, length, keepPlot, session);
        return new BatchConvNodeAdded(added.Label, added.ExportId, added.NodeData, added.FaceFxLines, added.Notes);
    }

    private static BatchConvLinkResult RunConvLink(MEGame game, IMEPackage pcc, JsonElement item, Func<string, ConversationEditor.EditSession> getSession, int index)
    {
        if (!game.IsGame1()) throw new ArgumentException("conv_link handles Game 1 (LE1) conversations.");
        var export = RequiredString(item, "export", index);
        var from = RequiredString(item, "from", index);
        var to = RequiredString(item, "to", index);
        var paraphrase = OptionalInt(item, "paraphrase", index);
        var category = OptionalString(item, "category");
        var remove = OptionalBool(item, "remove", false, index);

        var session = getSession(export);
        var change = ConversationEditor.LinkIn(game, pcc, session.Conv, from, to, paraphrase, category, remove, session);
        return new BatchConvLinkResult(change);
    }

    private static BatchExportSetResult RunExportSetBatch(IMEPackage pcc, JsonElement item, IReadOnlyDictionary<string, int> named, int index)
    {
        var changes = DeserializeList<PropertyChange>(item, "changes", required: true, index);
        if (changes.Count == 0) throw new ArgumentException("No changes given.");
        var applied = PropertyEditor.ApplyIn(pcc, changes, named);
        return new BatchExportSetResult(applied);
    }

    private static BatchTlkSetResult RunTlkSet(IMEPackage pcc, JsonElement item, IReadOnlyDictionary<string, int> named, int index)
    {
        var strings = DeserializeList<TlkString>(item, "strings", required: true, index);
        var export = ResolveAliasSpec(OptionalString(item, "export"), named);
        var rawExports = DeserializeList<string>(item, "exports", required: false, index);
        List<string>? exports = rawExports.Count > 0 ? rawExports.Select(s => ResolveAliasSpec(s, named)!).ToList() : null;
        var (edits, _) = TalkFiles.WriteTargetsIn(pcc, strings, export, exports);
        return new BatchTlkSetResult(edits);
    }

    private static KismetBatchOpResult RunKismetBatch(IMEPackage pcc, JsonElement item, PackageCache cache, IDictionary<string, int> named, int index)
    {
        var sequence = RequiredString(item, "sequence", index);
        var objects = DeserializeList<KismetBatchObject>(item, "objects", required: false, index);
        var links = DeserializeList<KismetBatchLink>(item, "links", required: false, index);
        var sets = DeserializeList<PropertyChange>(item, "sets", required: false, index);
        return KismetEditor.BatchIn(pcc, sequence, objects, links, sets, cache, named);
    }

    private static BatchKismetAddResult RunKismetAdd(
        IMEPackage pcc,
        JsonElement item,
        PackageCache cache,
        IReadOnlyDictionary<string, int> named,
        Action<string?, int> registerAlias,
        int index)
    {
        var sequence = RequiredString(item, "sequence", index);
        var className = RequiredString(item, "className", index);
        var alias = OptionalString(item, "name");
        if (!string.IsNullOrWhiteSpace(alias))
        {
            if (alias.StartsWith('#')) throw new ArgumentException($"Alias '{alias}' cannot start with '#'.");
            if (named.ContainsKey(alias)) throw new ArgumentException($"Duplicate alias '{alias}'.");
        }
        var (seq, created) = KismetEditor.AddIn(pcc, sequence, className, cache, named);
        registerAlias(alias, created.UIndex);
        return new BatchKismetAddResult(ExportInspector.Row(seq), ExportInspector.Row(created), KismetEditor.Slots(created));
    }

    private static BatchKismetLinkResult RunKismetLink(IMEPackage pcc, JsonElement item, IReadOnlyDictionary<string, int> named, int index)
    {
        var source = RequiredString(item, "source", index);
        var kind = RequiredString(item, "kind", index);
        var link = RequiredString(item, "link", index);
        var target = RequiredString(item, "target", index);
        var inputIndex = OptionalInt(item, "inputIndex", index) ?? 0;

        var from = PropertyEditor.ResolveExport(pcc, source, named);
        var to = PropertyEditor.ResolveExport(pcc, target, named);
        KismetEditor.LinkIn(from, kind, link, to, inputIndex);
        return new BatchKismetLinkResult(ExportInspector.Row(from), kind, link, ExportInspector.Row(to));
    }

    private static BatchCloneResult RunExportClone(
        IMEPackage pcc,
        JsonElement item,
        IReadOnlyDictionary<string, int> named,
        Action<string?, int> registerAlias,
        int index)
    {
        var export = RequiredString(item, "export", index);
        var addToLevelActors = OptionalBool(item, "addToLevelActors", true, index);
        var alias = OptionalString(item, "name");
        if (!string.IsNullOrWhiteSpace(alias))
        {
            if (alias.StartsWith('#')) throw new ArgumentException($"Alias '{alias}' cannot start with '#'.");
            if (named.ContainsKey(alias)) throw new ArgumentException($"Duplicate alias '{alias}'.");
        }
        var original = PropertyEditor.ResolveExport(pcc, export, named);
        var r = ExportCloner.CloneTreeIn(pcc, original, addToLevelActors);
        registerAlias(alias, r.Copy.UIndex);
        return new BatchCloneResult(r.Source, r.Copy, r.ClonedExportCount, r.AddedToLevelActors);
    }

    private static BatchRenameResult RunExportRename(IMEPackage pcc, JsonElement item, IReadOnlyDictionary<string, int> named, int index)
    {
        var export = RequiredString(item, "export", index);
        var newName = RequiredString(item, "newName", index);
        var target = PropertyEditor.ResolveExport(pcc, export, named);
        var (before, after) = ExportCloner.RenameIn(pcc, target, newName);
        return new BatchRenameResult(before, after);
    }

    private static BatchPortResult RunExportImport(
        MEGame game,
        IMEPackage pcc,
        JsonElement item,
        PackageCache cache,
        Dictionary<string, IMEPackage> openSources,
        IReadOnlyDictionary<string, int> named,
        Action<string?, int> registerAlias,
        int index)
    {
        var sourcePackage = RequiredString(item, "sourcePackage", index);
        var export = RequiredString(item, "export", index);
        var targetParent = OptionalString(item, "targetParent");
        var addToLevelActors = OptionalBool(item, "addToLevelActors", false, index);
        var alias = OptionalString(item, "name");
        if (!string.IsNullOrWhiteSpace(alias))
        {
            if (alias.StartsWith('#')) throw new ArgumentException($"Alias '{alias}' cannot start with '#'.");
            if (named.ContainsKey(alias)) throw new ArgumentException($"Duplicate alias '{alias}'.");
        }

        var sourcePath = GamePaths.ResolvePackage(game, sourcePackage);
        if (!openSources.TryGetValue(sourcePath, out var source))
        {
            source = PackageInspector.Open(game, sourcePath);
            openSources[sourcePath] = source;
        }
        var sourceExport = ExportInspector.Resolve(source, export);
        var r = ExportPorter.PortIn(source, sourceExport, pcc, targetParent, addToLevelActors, cache, named);
        registerAlias(alias, r.Ported.UIndex);
        return new BatchPortResult(source.FilePath, ExportInspector.Row(sourceExport), r.Ported, r.NewExportCount, r.NewImportCount, r.AddedToLevelActors, r.RelinkReport);
    }

    private static string? ResolveAliasSpec(string? spec, IReadOnlyDictionary<string, int> named)
    {
        if (spec is not null && !spec.StartsWith('#') && named.TryGetValue(spec, out var uIndex))
        {
            return $"#{uIndex}";
        }
        return spec;
    }

    private static bool TryGet(JsonElement obj, string name, out JsonElement value)
    {
        if (obj.TryGetProperty(name, out value)) return true;
        foreach (var prop in obj.EnumerateObject())
        {
            if (prop.Name.Equals(name, StringComparison.OrdinalIgnoreCase))
            {
                value = prop.Value;
                return true;
            }
        }
        value = default;
        return false;
    }

    private static string RequiredString(JsonElement obj, string name, int index)
    {
        if (!TryGet(obj, name, out var val) || val.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(val.GetString()))
        {
            throw new ArgumentException($"op[{index}] requires non-empty string '{name}'.");
        }
        return val.GetString()!;
    }

    private static string? OptionalString(JsonElement obj, string name) =>
        TryGet(obj, name, out var val) && val.ValueKind == JsonValueKind.String ? val.GetString() : null;

    private static int RequiredInt(JsonElement obj, string name, int index)
    {
        if (!TryGet(obj, name, out var val) || val.ValueKind != JsonValueKind.Number || !val.TryGetInt32(out var n))
        {
            throw new ArgumentException($"op[{index}] requires integer '{name}'.");
        }
        return n;
    }

    private static int? OptionalInt(JsonElement obj, string name, int index)
    {
        if (!TryGet(obj, name, out var val) || val.ValueKind == JsonValueKind.Null) return null;
        if (val.ValueKind != JsonValueKind.Number || !val.TryGetInt32(out var n))
        {
            throw new ArgumentException($"op[{index}] '{name}' must be an integer.");
        }
        return n;
    }

    private static float? OptionalFloat(JsonElement obj, string name, int index)
    {
        if (!TryGet(obj, name, out var val) || val.ValueKind == JsonValueKind.Null) return null;
        if (val.ValueKind != JsonValueKind.Number || !val.TryGetSingle(out var f) || !float.IsFinite(f))
        {
            throw new ArgumentException($"op[{index}] '{name}' must be a finite number.");
        }
        return f;
    }

    private static bool OptionalBool(JsonElement obj, string name, bool defaultValue, int index)
    {
        if (!TryGet(obj, name, out var val) || val.ValueKind == JsonValueKind.Null) return defaultValue;
        return val.ValueKind switch
        {
            JsonValueKind.True => true,
            JsonValueKind.False => false,
            _ => throw new ArgumentException($"op[{index}] '{name}' must be a boolean."),
        };
    }

    private static List<T> DeserializeList<T>(JsonElement obj, string name, bool required, int index)
    {
        if (!TryGet(obj, name, out var val) || val.ValueKind == JsonValueKind.Null)
        {
            if (required) throw new ArgumentException($"op[{index}] requires array '{name}'.");
            return [];
        }
        if (val.ValueKind != JsonValueKind.Array) throw new ArgumentException($"op[{index}] '{name}' must be an array.");
        return val.Deserialize<List<T>>(JsonOptions) ?? [];
    }
}
