using System.Collections.Concurrent;
using System.Text;
using LegendaryExplorerCore.GameFilesystem;
using LegendaryExplorerCore.Kismet;
using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.Unreal;
using LegendaryExplorerCore.Unreal.ObjectInfo;

namespace MeleMcp.Core;

/// <summary>
/// A Kismet sequence as readable text: its ops in flow order (events first, then along their output links), each with its
/// settings, linked outputs and variables. With the Kismet Logger ASI's trace of the current or last game session, every op is
/// marked fired (✓, with the input pins that got an impulse) or not (✗), so a broken chain shows where it stops.
/// </summary>
public static class KismetReader
{
    /// <summary>Properties every sequence object has for the editor or the links, left out of the settings line.</summary>
    private static readonly HashSet<string> Plumbing = new(StringComparer.OrdinalIgnoreCase)
    {
        "InputLinks", "OutputLinks", "VariableLinks", "EventLinks", "ObjPosX", "ObjPosY", "DrawWidth", "DrawHeight", "MaxWidth",
        "ObjComment", "m_aObjComment", "ParentSequence", "SequenceObjects", "ObjInstanceVersion", "ObjName", "ObjColor",
        "bDrawFirst", "bDrawLast", "bOutputObjCommentToScreen", "bSuppressAutoComment", "DefaultViewX", "DefaultViewY", "DefaultViewZoom",
    };

    // Signature-keyed cache of default InputLinks LinkDesc arrays per (game, folderSignature, className).
    // Calling SequenceObjectCreator.GetSequenceObjectDefaults with cache=null per link edge reopened Engine.pcc/SFXGame.pcc
    // hundreds of times per sequence (~14.5 s for 176 ops). Keyed by FolderSignature so game/mod changes invalidate it automatically.
    private static readonly ConcurrentDictionary<(MEGame Game, long FolderSig, string ClassName), IReadOnlyList<string>?> DefaultInputLinksCache = new();
    private static readonly object DefaultsGate = new();
    private static readonly Dictionary<MEGame, (long Sig, PackageCache Cache, IMEPackage Scratch)> DefaultsHost = [];

    /// <param name="show">all, fired or unfired (the last two need the trace).</param>
    /// <param name="recurse">Also prints every nested sequence after this one.</param>
    public static string Read(MEGame game, string fileOrPath, string sequence, bool trace, string show, bool recurse)
    {
        using var pcc = PackageInspector.OpenLazy(game, fileOrPath);
        var root = ExportInspector.Resolve(pcc, sequence);
        if (!root.IsA("Sequence")) throw new ArgumentException($"#{root.UIndex} is a {root.ClassName}, not a Sequence.");
        var filter = show.Trim().ToLowerInvariant();
        if (filter is not ("all" or "fired" or "unfired")) throw new ArgumentException("show is all, fired or unfired.");

        var log = trace ? KismetLog.TryReadAll(game) : null;
        if (filter != "all" && log is null) throw new InvalidOperationException("show fired/unfired needs the Kismet Logger ASI's log (none found).");
        var fired = log is { } l
            ? l.Steps.GroupBy(s => $"{s.Level}.{s.Object}", StringComparer.OrdinalIgnoreCase)
                     .ToDictionary(g => g.Key, g => g.ToList(), StringComparer.OrdinalIgnoreCase)
            : null;

        var sb = new StringBuilder();
        if (log is { } session)
        {
            var stem = Path.GetFileNameWithoutExtension(pcc.FilePath);
            var here = session.Steps.Count(s => s.Level.Equals(stem, StringComparison.OrdinalIgnoreCase));
            sb.AppendLine($"trace: {session.Path}, {session.Steps.Count} activations this session, {here} in {stem}"
                          + (here == 0 ? " (not played since the game started?)" : ""));
        }
        else if (trace)
        {
            sb.AppendLine("trace: none (install the Kismet Logger ASI to see what fired)");
        }

        var loaded = new HashSet<int>();
        PackageInspector.LoadTypeSchema(pcc, loaded);
        var folderSig = GamePaths.FolderSignature(MEDirectories.GetBioGamePath(game), MEDirectories.GetDLCPath(game), game.CookedDirName());
        var inputLinkNamesByOp = new Dictionary<int, IReadOnlyList<string>?>();

        void EnsureLoaded(ExportEntry e)
        {
            if (loaded.Add(e.UIndex)) pcc.LoadExport(e);
        }

        var sequences = new List<ExportEntry> { root };
        for (var i = 0; i < sequences.Count; i++)
        {
            var nested = Write(sb, pcc, sequences[i], fired, filter, folderSig, EnsureLoaded, inputLinkNamesByOp);
            if (recurse) sequences.AddRange(nested);
        }
        return sb.ToString();
    }

    private sealed record ParsedOp(
        ExportEntry Op,
        PropertyCollection Props,
        List<string> OutputNames,
        List<List<OutputLink>> OutputLinks,
        List<VarLinkInfo> VariableLinks,
        List<EventLinkInfo> EventLinks);

    /// <summary>Writes one sequence; returns the sequences nested in it.</summary>
    private static List<ExportEntry> Write(
        StringBuilder sb,
        IMEPackage pcc,
        ExportEntry sequence,
        Dictionary<string, List<KismetStep>>? fired,
        string filter,
        long folderSig,
        Action<ExportEntry> ensureLoaded,
        Dictionary<int, IReadOnlyList<string>?> inputLinkNamesByOp)
    {
        ensureLoaded(sequence);
        var objects = KismetHelper.GetSequenceObjects(sequence).OfType<ExportEntry>().ToList();
        foreach (var obj in objects) ensureLoaded(obj);

        var ops = objects.Where(o => o.IsA("SequenceOp")).ToList();
        var countFired = fired is null ? "" : $", {ops.Count(o => fired.ContainsKey(EnginePath(o)))} fired";
        sb.AppendLine();
        sb.AppendLine($"#{sequence.UIndex} {sequence.ClassName} {sequence.InstancedFullPath}  ({ops.Count} ops{countFired}, {objects.Count - ops.Count} other)");

        // Parse each op's properties ONCE instead of 6+ separate GetProperties() calls and O(V*O) variable link scans.
        var parsedByOp = new Dictionary<ExportEntry, ParsedOp>(ops.Count);
        var linkedVars = new HashSet<ExportEntry>();
        foreach (var op in ops)
        {
            var props = op.GetProperties();
            var (outNames, outLinks) = ReadOutputLinks(pcc, props);
            var varLinks = ReadVariableLinks(pcc, props);
            var evtLinks = ReadEventLinks(pcc, props);
            foreach (var v in varLinks)
            {
                foreach (var node in v.LinkedNodes.OfType<ExportEntry>()) linkedVars.Add(node);
            }
            parsedByOp[op] = new ParsedOp(op, props, outNames, outLinks, varLinks, evtLinks);
        }

        foreach (var op in FlowOrder(ops, parsedByOp))
        {
            var steps = fired?.GetValueOrDefault(EnginePath(op));
            if (filter == "fired" && steps is null || filter == "unfired" && steps is not null) continue;

            var parsed = parsedByOp[op];
            var mark = fired is null ? "" : (steps is null ? " ✗" : $" ✓ {Pins(steps)}") + Inside(op, fired);
            var comment = Comment(parsed.Props) is { Length: > 0 } c ? $"  // {c}" : "";
            sb.AppendLine($"{op.ObjectName.Instanced} (#{op.UIndex}){mark}{comment}");
            if (Settings(pcc, parsed.Props) is { Length: > 0 } settings) sb.AppendLine($"   {settings}");

            var names = parsed.OutputNames;
            var links = parsed.OutputLinks;
            for (var i = 0; i < links.Count; i++)
            {
                if (links[i].Count == 0) continue;
                var targets = links[i].Select(t => t.LinkedOp is ExportEntry e
                    ? $"{e.ObjectName.Instanced}.{InputName(e, t.InputLinkIdx, folderSig, ensureLoaded, inputLinkNamesByOp)}"
                    : "<none>");
                sb.AppendLine($"   {names.ElementAtOrDefault(i) ?? $"out{i}"} → {string.Join(", ", targets)}");
            }
            foreach (var v in parsed.VariableLinks.Where(v => v.LinkedNodes.Count > 0))
            {
                sb.AppendLine($"   [{v.LinkDesc}] {string.Join(", ", v.LinkedNodes.OfType<ExportEntry>().Select(n => Variable(pcc, n, ensureLoaded)))}");
            }
            foreach (var e in parsed.EventLinks.Where(e => e.LinkedNodes.Count > 0))
            {
                sb.AppendLine($"   event [{e.LinkDesc}] {string.Join(", ", e.LinkedNodes.Select(n => n.ObjectName.Instanced))}");
            }
        }

        var unlinked = objects.Where(o => !o.IsA("SequenceOp") && o.IsA("SequenceVariable") && !linkedVars.Contains(o)).ToList();
        if (unlinked.Count > 0) sb.AppendLine($"unlinked variables: {string.Join(", ", unlinked.Select(v => Variable(pcc, v, ensureLoaded)))}");

        return ops.Select(o => o.ClassName == "SequenceReference" ? parsedByOp[o].Props.GetProp<ObjectProperty>("oSequenceReference")?.ResolveToEntry(pcc) as ExportEntry
                                : o.IsA("Sequence") ? o : null)
                  .OfType<ExportEntry>().ToList();
    }

    /// <summary>Events and other ops nothing links to first, then breadth-first along output links; the rest by UIndex.</summary>
    private static List<ExportEntry> FlowOrder(List<ExportEntry> ops, Dictionary<ExportEntry, ParsedOp> parsedByOp)
    {
        var opSet = ops.ToHashSet();
        var targets = new HashSet<ExportEntry>();
        foreach (var op in ops)
        {
            foreach (var list in parsedByOp[op].OutputLinks)
            {
                foreach (var link in list)
                {
                    if (link.LinkedOp is ExportEntry target) targets.Add(target);
                }
            }
        }
        var queue = new Queue<ExportEntry>(ops.Where(o => !targets.Contains(o)).OrderBy(o => o.IsA("SequenceEvent") ? 0 : 1).ThenBy(o => o.UIndex));
        var order = new List<ExportEntry>(ops.Count);
        var seen = new HashSet<ExportEntry>();
        void Visit()
        {
            while (queue.Count > 0)
            {
                var op = queue.Dequeue();
                if (!seen.Add(op)) continue;
                order.Add(op);
                foreach (var list in parsedByOp[op].OutputLinks)
                {
                    foreach (var link in list)
                    {
                        if (link.LinkedOp is ExportEntry next && opSet.Contains(next) && !seen.Contains(next)) queue.Enqueue(next);
                    }
                }
            }
        }
        Visit();
        foreach (var op in ops.OrderBy(o => o.UIndex).Where(o => !seen.Contains(o)))
        {
            queue.Enqueue(op);
            Visit();
        }
        return order;
    }

    private static (List<string> Names, List<List<OutputLink>> Links) ReadOutputLinks(IMEPackage pcc, PropertyCollection props)
    {
        var names = new List<string>();
        var links = new List<List<OutputLink>>();
        var outLinksProp = props.GetProp<ArrayProperty<StructProperty>>("OutputLinks");
        if (outLinksProp is null) return (names, links);
        foreach (var ol in outLinksProp)
        {
            names.Add(ol.GetProp<StrProperty>("LinkDesc")?.Value ?? "");
            var linkList = new List<OutputLink>();
            var subLinks = ol.GetProp<ArrayProperty<StructProperty>>("Links");
            if (subLinks is not null)
            {
                foreach (var l in subLinks)
                {
                    var linkedOp = l.GetProp<ObjectProperty>("LinkedOp")?.ResolveToEntry(pcc);
                    var inputIdx = l.GetProp<IntProperty>("InputLinkIdx")?.Value ?? 0;
                    linkList.Add(new OutputLink { LinkedOp = linkedOp, InputLinkIdx = inputIdx });
                }
            }
            links.Add(linkList);
        }
        return (names, links);
    }

    private static List<VarLinkInfo> ReadVariableLinks(IMEPackage pcc, PropertyCollection props)
    {
        var result = new List<VarLinkInfo>();
        var varLinksProp = props.GetProp<ArrayProperty<StructProperty>>("VariableLinks");
        if (varLinksProp is null) return result;
        foreach (var vl in varLinksProp)
        {
            var nodes = vl.GetProp<ArrayProperty<ObjectProperty>>("LinkedVariables")?
                .Select(o => o.ResolveToEntry(pcc))
                .OfType<IEntry>()
                .ToList() ?? [];
            result.Add(new VarLinkInfo
            {
                LinkDesc = vl.GetProp<StrProperty>("LinkDesc")?.Value ?? "",
                LinkedNodes = nodes,
            });
        }
        return result;
    }

    private static List<EventLinkInfo> ReadEventLinks(IMEPackage pcc, PropertyCollection props)
    {
        var result = new List<EventLinkInfo>();
        var evtLinksProp = props.GetProp<ArrayProperty<StructProperty>>("EventLinks");
        if (evtLinksProp is null) return result;
        foreach (var el in evtLinksProp)
        {
            var nodes = el.GetProp<ArrayProperty<ObjectProperty>>("LinkedEvents")?
                .Select(o => o.ResolveToEntry(pcc))
                .OfType<IEntry>()
                .ToList() ?? [];
            result.Add(new EventLinkInfo
            {
                LinkDesc = el.GetProp<StrProperty>("LinkDesc")?.Value ?? "",
                LinkedNodes = nodes,
            });
        }
        return result;
    }

    private static string? Comment(PropertyCollection props)
    {
        var comments = props.GetProp<ArrayProperty<StrProperty>>("m_aObjComment");
        return comments is { Count: > 0 } ? comments[0].Value : props.GetProp<StrProperty>("ObjComment")?.Value;
    }

    /// <summary>The path the engine (and so the Kismet Logger) gives the object: the file's name first, unless it sits in a package of its own (a conversation's _N).</summary>
    private static string EnginePath(ExportEntry exp)
    {
        IEntry top = exp;
        while (top.Parent is { } parent) top = parent;
        return top.ClassName == "Package" ? exp.InstancedFullPath : $"{Path.GetFileNameWithoutExtension(exp.FileRef.FilePath)}.{exp.InstancedFullPath}";
    }

    private static string Pins(List<KismetStep> steps) =>
        string.Join(", ", steps.GroupBy(s => s.Pin ?? "").Select(g => $"{g.Key}×{g.Count()}"));

    /// <summary>For a nested sequence: how many of its ops (at any depth) fired. A prefab started by its own events shows ✗ itself.</summary>
    private static string Inside(ExportEntry op, Dictionary<string, List<KismetStep>> fired)
    {
        if (!op.IsA("Sequence") && op.ClassName != "SequenceReference") return "";
        var prefix = EnginePath(op) + ".";
        var count = fired.Keys.Count(k => k.StartsWith(prefix, StringComparison.OrdinalIgnoreCase));
        return $" (inside: {count} ops fired)";
    }

    /// <summary>The input link's name; an op that keeps its class's links has none serialized, so they come from the class defaults.</summary>
    private static string InputName(
        ExportEntry op,
        int index,
        long folderSig,
        Action<ExportEntry> ensureLoaded,
        Dictionary<int, IReadOnlyList<string>?> inputLinkNamesByOp)
    {
        if (!inputLinkNamesByOp.TryGetValue(op.UIndex, out var names))
        {
            ensureLoaded(op);
            var own = op.GetProperty<ArrayProperty<StructProperty>>("InputLinks");
            names = own is not null
                ? own.Select(l => l.GetProp<StrProperty>("LinkDesc")?.Value ?? "").ToList()
                : DefaultInputLinkNames(op, folderSig);
            inputLinkNamesByOp[op.UIndex] = names;
        }
        return names is not null && index >= 0 && index < names.Count && !string.IsNullOrEmpty(names[index])
            ? names[index]
            : $"in{index}";
    }

    private static IReadOnlyList<string>? DefaultInputLinkNames(ExportEntry op, long folderSig)
    {
        var game = op.Game;
        var className = op.ClassName;
        // Fast path: check ObjectInfo SequenceObjectInfo.inputLinks first (zero package I/O!).
        var seqInfo = GlobalUnrealObjectInfo.GetSequenceObjectInfo(game, className);
        if (seqInfo?.inputLinks is { Count: > 0 } known) return known;

        var key = (game, folderSig, className);
        if (DefaultInputLinksCache.TryGetValue(key, out var cached)) return cached;

        IReadOnlyList<string>? computed = null;
        lock (DefaultsGate)
        {
            if (DefaultInputLinksCache.TryGetValue(key, out cached)) return cached;
            try
            {
                if (!DefaultsHost.TryGetValue(game, out var host) || host.Sig != folderSig)
                {
                    if (DefaultsHost.TryGetValue(game, out var old))
                    {
                        old.Cache.Dispose();
                        old.Scratch.Dispose();
                    }
                    host = (folderSig, new PackageCache(), MEPackageHandler.CreateMemoryEmptyPackage("kismet_defaults.pcc", game));
                    DefaultsHost[game] = host;
                }
                var defaults = SequenceObjectCreator.GetSequenceObjectDefaults(host.Scratch, className, game, host.Cache);
                var links = defaults?.GetProp<ArrayProperty<StructProperty>>("InputLinks");
                if (links is not null)
                {
                    computed = links.Select(l => l.GetProp<StrProperty>("LinkDesc")?.Value ?? "").ToList();
                }
            }
            catch (Exception e) when (e is NullReferenceException or KeyNotFoundException or ArgumentException)
            {
                computed = null; // a class LEC has no info for
            }
            DefaultInputLinksCache[key] = computed;
        }
        return computed;
    }

    /// <summary>A variable as name (#UIndex) 'VarName' = its value(s).</summary>
    private static string Variable(IMEPackage pcc, ExportEntry v, Action<ExportEntry> ensureLoaded)
    {
        ensureLoaded(v);
        var props = v.GetProperties();
        var name = props.GetProp<NameProperty>("VarName")?.Value.Instanced is { Length: > 0 } n && n != "None" ? $" '{n}'" : "";
        var value = Settings(pcc, props, "VarName");
        return $"{v.ObjectName.Instanced} (#{v.UIndex}){name}" + (value.Length > 0 ? $" = {value}" : "");
    }

    /// <summary>The object's own scalar properties (no layout or link plumbing), e.g. EventName=Hench_SetupSquad.</summary>
    private static string Settings(IMEPackage pcc, PropertyCollection props, params string[] skip) =>
        string.Join(", ", props
            .Where(p => p is not (NoneProperty or StructProperty or ArrayPropertyBase) && !Plumbing.Contains(p.Name.Instanced) && !skip.Contains(p.Name.Instanced))
            .Select(p => $"{ExportInspector.Label(p)}={ExportInspector.FormatScalar(pcc, p)}"));
}
