using System.Text.RegularExpressions;
using LegendaryExplorerCore.Dialogue;
using LegendaryExplorerCore.Kismet;
using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.Packages.CloningImportingAndRelinking;
using LegendaryExplorerCore.Unreal;
using LegendaryExplorerCore.Unreal.ObjectInfo;

namespace MeleMcp.Core;

public sealed record NodeIdChange(int Old, int New);

public sealed record ConvIdsResult(string Path, ExportRow Conversation, int? OldResRefId, int NewResRefId,
    IReadOnlyList<NodeIdChange> NodeIds, string BackupPath);

/// <param name="Node">New node label, E&lt;n&gt; or R&lt;n&gt;, as conv_read shows it.</param>
/// <param name="NodeData">Created Kismet objects: ConvNode event, Interp, InterpData, EndCurrentConvNode.</param>
public sealed record ConvNodeAdded(string Path, ExportRow Conversation, string Node, int ExportId, int StrRef, float? Length,
    IReadOnlyList<ExportRow> NodeData, IReadOnlyList<string> FaceFxLines, IReadOnlyList<string> Notes, string? BackupPath);

/// <param name="Template">The copied conversation, as a path in <paramref name="TemplatePackage"/>.</param>
/// <param name="Renamed">old path → new name, for the packages, the conversation and its TLK set.</param>
/// <param name="PlotCleared">Nodes whose vanilla plot condition or transition was removed.</param>
public sealed record ConvCreated(string Template, string TemplatePackage, int NewExports, int NewImports, IReadOnlyList<string> Renamed,
    int? OldResRefId, int ResRefId, int NodeIds, int PlotCleared);

public sealed record ConvLinkResult(string Path, ExportRow Conversation, string Change, string? BackupPath);

/// <summary>Edits Game 1 conversations.</summary>
public static partial class ConversationEditor
{
    [GeneratedRegex(@"^(?<kind>[ER])(?<index>\d+)$", RegexOptions.IgnoreCase)]
    private static partial Regex NodeLabel();

    /// <summary>
    /// Port of LEX's ChangeConvoIDandConvNodeIDs. A BioSeqEvt_ConvNode fires for the conversation whose m_nResRefID equals
    /// its m_nConvResRefID, on the node whose nExportID equals its m_nNodeID, so a copied conversation needs its own resref
    /// and node ids. Node ids are renumbered from <paramref name="nodeIdBase"/>, ConvNode events first, then entries and
    /// replies that have no event.
    /// </summary>
    public static ConvIdsResult SetIds(MEGame game, string fileOrPath, string export, int resRefId, int nodeIdBase)
    {
        if (!game.IsGame1()) throw new ArgumentException("conv_set_ids handles Game 1 (LE1) conversations.");
        if (resRefId <= 0 || nodeIdBase <= 0) throw new ArgumentException("resRefId and nodeIdBase must be positive.");

        var ((row, oldResRefId, nodeIds, path), backup) = PackageWriter.Edit(game, fileOrPath, pcc =>
        {
            var conv = Conversation(pcc, export);
            var (oldResRef, nodeIds) = SetIdsIn(pcc, conv, resRefId, nodeIdBase);
            return (ExportInspector.Row(conv), oldResRef, nodeIds, pcc.FilePath);
        });

        return new ConvIdsResult(path, row, oldResRefId, resRefId, nodeIds, backup);
    }

    /// <summary>SetIds inside an open package. Returns the old resref and the node id changes.</summary>
    internal static (int? OldResRef, List<NodeIdChange> NodeIds) SetIdsIn(IMEPackage pcc, ExportEntry conv, int resRefId, int nodeIdBase)
    {
        var props = conv.GetProperties();
        var sequence = props.GetProp<ObjectProperty>("m_pEvtSystemSeq")?.ResolveToEntry(pcc) as ExportEntry
                       ?? throw new ArgumentException($"#{conv.UIndex} has no node data sequence (m_pEvtSystemSeq).");
        var oldResRef = props.GetProp<IntProperty>("m_nResRefID")?.Value;
        props.AddOrReplaceProp(new IntProperty(resRefId, "m_nResRefID"));

        var remap = new Dictionary<int, int>();
        int Map(int old)
        {
            if (!remap.TryGetValue(old, out var id))
            {
                id = nodeIdBase + remap.Count;
                remap[old] = id;
            }
            return id;
        }

        var convNodes = KismetHelper.GetAllSequenceElements(sequence).OfType<ExportEntry>().Where(e => e.ClassName == "BioSeqEvt_ConvNode");
        foreach (var node in convNodes)
        {
            var nodeProps = node.GetProperties();
            if (nodeProps.GetProp<IntProperty>("m_nNodeID") is not { } nodeId) continue;
            nodeProps.AddOrReplaceProp(new IntProperty(Map(nodeId.Value), "m_nNodeID"));
            nodeProps.AddOrReplaceProp(new IntProperty(resRefId, "m_nConvResRefID"));
            node.WriteProperties(nodeProps);
        }

        foreach (var list in NodeLists(props))
        {
            foreach (var node in list)
            {
                if (node.GetProp<IntProperty>("nExportID") is { } exportId) exportId.Value = Map(exportId.Value);
            }
        }

        conv.WriteProperties(props);
        return (oldResRef, remap.Select(p => new NodeIdChange(p.Key, p.Value)).ToList());
    }

    /// <summary>
    /// Copies a template conversation into an open package, under its own names and ids (A.10 by hand): its package
    /// (`&lt;base&gt;_D`: the BioConversation and its TLK set) is imported with everything it references (the node data package
    /// `&lt;base&gt;_N`, FaceFX sets, sounds), then renamed after <paramref name="name"/> (base = the name without `_dlg`). The
    /// packages, the conversation and the TLK set are forced exports: two loaded files with the same path share one object.
    /// Then SetIds, and every node's plot condition and transition are removed, so the copy neither reads nor writes
    /// vanilla plot.
    /// </summary>
    internal static (ExportEntry Conversation, ConvCreated Created) CreateIn(MEGame game, IMEPackage pcc, string templatePackage, string template,
        string name, int resRefId, int nodeIdBase)
    {
        if (name.Contains('.')) throw new ArgumentException($"A new conversation needs a plain name, not the path '{name}'.");
        using var source = PackageInspector.Open(game, templatePackage);
        var conv = Conversation(source, template);
        var props = conv.GetProperties();
        var top = Top(conv);
        if (top == conv) throw new ArgumentException($"{conv.InstancedFullPath} is not inside a package; copy a conversation that is (e.g. <name>_D.<name>_dlg).");
        var nodeData = props.GetProp<ObjectProperty>("m_pEvtSystemSeq")?.ResolveToEntry(source) is { } seq ? Top(seq) : null;
        var tlkSet = props.GetProp<ObjectProperty>("m_oTlkFileSet")?.ResolveToEntry(source);

        var baseName = name.EndsWith("_dlg", StringComparison.OrdinalIgnoreCase) ? name[..^4] : name;
        var renames = new List<(string Path, string Name)> { (conv.InstancedFullPath, name) };
        if (tlkSet is not null) renames.Add((tlkSet.InstancedFullPath, $"TlkSet_{baseName}"));
        renames.Add((top.InstancedFullPath, $"{baseName}_D"));
        if (nodeData is not null && nodeData != top) renames.Add((nodeData.InstancedFullPath, $"{baseName}_N"));

        // An entry already at a template path would be linked to instead of copied; a new top name must be free.
        foreach (var path in renames.Select(r => r.Path).Where(p => !p.Contains('.')))
        {
            if (pcc.FindEntry(path) is { } existing) throw new ArgumentException($"{Path.GetFileName(pcc.FilePath)} already has {existing.InstancedFullPath} (#{existing.UIndex}): the copy would link to it. Rename it first.");
        }
        foreach (var free in new[] { $"{baseName}_D", $"{baseName}_N" })
        {
            if (pcc.FindEntry(free) is { } existing) throw new ArgumentException($"{Path.GetFileName(pcc.FilePath)} already has {existing.InstancedFullPath} (#{existing.UIndex}); pick another conversation name.");
        }

        var (exportsBefore, importsBefore) = (pcc.ExportCount, pcc.ImportCount);
        var rop = new RelinkerOptionsPackage { Cache = new PackageCache() };
        EntryImporter.ImportAndRelinkEntries(EntryImporter.PortingOption.CloneAllDependencies, top, pcc, null, true, rop, out _);

        // Look every entry up before renaming: a renamed package changes its children's paths.
        var found = renames.Select(r => (Entry: pcc.FindEntry(r.Path) ?? throw new InvalidOperationException($"The import did not bring {r.Path}."), r.Path, r.Name)).ToList();
        var copy = (ExportEntry)found[0].Entry;
        foreach (var (entry, _, newName) in found) entry.ObjectName = NameReference.FromInstancedString(newName);

        var (oldResRef, nodeIds) = SetIdsIn(pcc, copy, resRefId, nodeIdBase);
        var copyProps = copy.GetProperties();
        var cleared = 0;
        foreach (var node in NodeLists(copyProps).SelectMany(l => l))
        {
            var p = node.Properties;
            if (p.GetProp<IntProperty>("nConditionalFunc")?.Value is null or -1 && p.GetProp<IntProperty>("nStateTransition")?.Value is null or -1) continue;
            p.AddOrReplaceProp(new IntProperty(-1, "nConditionalFunc"));
            p.AddOrReplaceProp(new IntProperty(-1, "nStateTransition"));
            cleared++;
        }
        copy.WriteProperties(copyProps);

        return (copy, new ConvCreated(conv.InstancedFullPath, source.FilePath, pcc.ExportCount - exportsBefore, pcc.ImportCount - importsBefore,
            found.Select(f => $"{f.Path} → {f.Name}").ToList(), oldResRef, resRefId, nodeIds.Count, cleared));
    }

    private static IEntry Top(IEntry entry)
    {
        while (entry.Parent is { } parent) entry = parent;
        return entry;
    }

    /// <summary>
    /// Cached in-memory edit state for one BioConversation inside an open package: avoids re-parsing
    /// conversation properties and re-scanning the node-data sequence on every added/linked node (O(N²) → O(N)).
    /// Call <see cref="Flush"/> before saving or before other tools read the conversation export.
    /// </summary>
    internal sealed class EditSession(IMEPackage pcc, ExportEntry conv)
    {
        public IMEPackage Pcc { get; } = pcc;
        public ExportEntry Conv { get; } = conv;
        public PropertyCollection Props { get; } = conv.GetProperties();
        public bool Dirty { get; set; }

        private bool sequenceLoaded;
        private ExportEntry? sequence;
        private Dictionary<int, ExportEntry>? convStarts;
        private Dictionary<int, ExportEntry>? directConvNodeByInterp;
        private int? maxExportId;

        public void Flush()
        {
            if (!Dirty) return;
            Conv.WriteProperties(Props);
            Dirty = false;
        }

        public ExportEntry RequireSequence()
        {
            EnsureSequenceLoaded();
            return sequence ?? throw new ArgumentException($"#{Conv.UIndex} has no node data sequence (m_pEvtSystemSeq).");
        }

        public int AllocateExportId()
        {
            EnsureSequenceLoaded();
            if (maxExportId is null)
            {
                var max = 0;
                foreach (var list in NodeLists(Props))
                {
                    foreach (var n in list)
                    {
                        var id = n.GetProp<IntProperty>("nExportID")?.Value ?? 0;
                        if (id > max) max = id;
                    }
                }
                if (convStarts is not null)
                {
                    foreach (var id in convStarts.Keys)
                    {
                        if (id > max) max = id;
                    }
                }
                maxExportId = max;
            }
            maxExportId = maxExportId.Value + 1;
            return maxExportId.Value;
        }

        public void RegisterConvNode(int nodeId, ExportEntry convNode, ExportEntry interp)
        {
            EnsureSequenceLoaded();
            convStarts?.TryAdd(nodeId, convNode);
            directConvNodeByInterp?.TryAdd(interp.UIndex, convNode);
        }

        public (ExportEntry? DirectConvNode, ExportEntry? Interp, ExportEntry? InterpData) FindNodeData(int exportId)
        {
            EnsureSequenceLoaded();
            if (exportId == 0 || sequence is null || convStarts is null || !convStarts.TryGetValue(exportId, out var convStart))
            {
                return (null, null, null);
            }
            var interp = FindSeqActInterp(convStart, 10);
            if (interp is null) return (null, null, null);
            var interpData = FindDataLink(Pcc, interp);
            if (interpData is null) return (null, null, null);
            ExportEntry? direct = null;
            directConvNodeByInterp?.TryGetValue(interp.UIndex, out direct);
            return (direct, interp, interpData);
        }

        private void EnsureSequenceLoaded()
        {
            if (sequenceLoaded) return;
            sequenceLoaded = true;
            sequence = Props.GetProp<ObjectProperty>("m_pEvtSystemSeq")?.ResolveToEntry(Pcc) as ExportEntry;
            if (sequence is null) return;

            convStarts = [];
            directConvNodeByInterp = [];
            var seqObjs = sequence.GetProperty<ArrayProperty<ObjectProperty>>("SequenceObjects");
            if (seqObjs is null) return;
            foreach (var objProp in seqObjs)
            {
                if (!Pcc.IsUExport(objProp.Value)) continue;
                var seqObj = Pcc.GetUExport(objProp.Value);
                if (seqObj.ClassName != "BioSeqEvt_ConvNode") continue;
                var nodeId = seqObj.GetProperty<IntProperty>("m_nNodeID")?.Value ?? 0;
                convStarts.TryAdd(nodeId, seqObj);
                foreach (var outbound in KismetHelper.GetOutputLinksOfNode(seqObj))
                {
                    foreach (var link in outbound)
                    {
                        if (link.LinkedOp is ExportEntry { ClassName: "SeqAct_Interp" } targetInterp)
                        {
                            directConvNodeByInterp.TryAdd(targetInterp.UIndex, seqObj);
                        }
                    }
                }
            }
        }

        private static ExportEntry? FindSeqActInterp(ExportEntry start, int maxDepth)
        {
            var frontier = new List<ExportEntry> { start };
            var visited = new HashSet<int>();
            for (var depth = maxDepth; depth > 0 && frontier.Count > 0; depth--)
            {
                var next = new List<ExportEntry>();
                foreach (var item in frontier)
                {
                    if (!visited.Add(item.UIndex)) continue;
                    if (item.ClassName == "SeqAct_Interp") return item;
                    foreach (var outbound in KismetHelper.GetOutputLinksOfNode(item))
                    {
                        foreach (var link in outbound)
                        {
                            if (link.LinkedOp is ExportEntry exp) next.Add(exp);
                        }
                    }
                }
                frontier = next;
            }
            return null;
        }

        private static ExportEntry? FindDataLink(IMEPackage pcc, ExportEntry interp)
        {
            var varLinks = interp.GetProperty<ArrayProperty<StructProperty>>("VariableLinks");
            if (varLinks is null) return null;
            foreach (var link in varLinks)
            {
                if (link.GetProp<StrProperty>("LinkDesc")?.Value != "Data") continue;
                var linked = link.GetProp<ArrayProperty<ObjectProperty>>("LinkedVariables");
                if (linked is { Count: > 0 } && pcc.IsUExport(linked[0].Value)) return pcc.GetUExport(linked[0].Value);
                break;
            }
            return null;
        }
    }

    internal sealed record NodeRetext(int OldStrRef, List<string> FaceFxLines, List<string> Notes);

    /// <summary>
    /// Gives an existing node (E&lt;n&gt;/R&lt;n&gt;) a new text strref: srText, the VO tracks of its node data (subtitle timing),
    /// and its FaceFX lines copied from the old strref to the new one without sound (lip sync). Null when it already has it.
    /// </summary>
    internal static NodeRetext? SetTextIn(IMEPackage pcc, ExportEntry conv, string label, int strRef, EditSession? session = null)
    {
        var ownSession = session is null;
        session ??= new EditSession(pcc, conv);
        var props = session.Props;
        var (isReply, index) = ParseNode(label);
        var list = NodeList(props, isReply);
        if (index >= list.Count) throw new ArgumentException($"{label} does not exist: the conversation has {list.Count} {(isReply ? "replies" : "entries")}.");
        var node = list[index].Properties;
        var old = node.GetProp<StringRefProperty>("srText")?.Value ?? 0;
        if (old == strRef) return null;

        var notes = new List<string>();
        var faceFx = new List<string>();
        var exportId = node.GetProp<IntProperty>("nExportID")?.Value ?? 0;
        var (_, _, interpData) = session.FindNodeData(exportId);
        if (interpData is null)
        {
            notes.Add($"{label} has no node data: no subtitle timing or lip sync.");
        }
        else
        {
            var voStrRef = SetVoStrRef(pcc, interpData, strRef, notes);
            var speaker = isReply ? -2 : node.GetProp<IntProperty>("nSpeakerIndex")?.Value ?? -1;
            if ((voStrRef ?? old) is > 0 and var from) faceFx.AddRange(CopyFaceFx(pcc, props, speaker, from, strRef, notes));
        }
        node.AddOrReplaceProp(new StringRefProperty(strRef, "srText"));
        session.Dirty = true;
        if (ownSession) session.Flush();
        return new NodeRetext(old, faceFx, notes);
    }

    /// <summary>
    /// Appends a copy of <paramref name="template"/> (E&lt;n&gt; or R&lt;n&gt;) with its own text strref and export id, and no links.
    /// Like LEX's CloneNodeAndSequence it also copies the node data (ConvNode → Interp → InterpData → EndCurrentConvNode),
    /// so the new line gets the template's cameras, gestures and timing; its VO track gets <paramref name="strRef"/>.
    /// It then copies the template's FaceFX lines (FXA_&lt;old strref&gt;[_M]) to FXA_&lt;strRef&gt;[_M] without sound, so lips move.
    /// Plot conditions and transitions are cleared unless <paramref name="keepPlot"/>.
    /// </summary>
    public static ConvNodeAdded AddNode(MEGame game, string fileOrPath, string export, string template, int strRef, float? length, bool keepPlot, bool backup = true)
    {
        if (!game.IsGame1()) throw new ArgumentException("conv_add_node handles Game 1 (LE1) conversations.");
        if (strRef <= 0) throw new ArgumentException("strRef must be positive.");
        if (length is <= 0) throw new ArgumentException("length must be positive.");

        var ((row, added, path), backupPath) = PackageWriter.Edit(game, fileOrPath, backup, pcc =>
        {
            var conv = Conversation(pcc, export);
            return (ExportInspector.Row(conv), AddNodeIn(pcc, conv, template, strRef, length, keepPlot), pcc.FilePath);
        });

        return new ConvNodeAdded(path, row, added.Label, added.ExportId, strRef, length, added.NodeData, added.FaceFxLines, added.Notes, backupPath);
    }

    internal sealed record NodeAddition(string Label, int ExportId, List<ExportRow> NodeData, List<string> FaceFxLines, List<string> Notes);

    /// <summary>AddNode inside an open package. When <paramref name="session"/> is null, reads and writes properties itself.</summary>
    internal static NodeAddition AddNodeIn(IMEPackage pcc, ExportEntry conv, string template, int strRef, float? length, bool keepPlot, EditSession? session = null)
    {
        if (strRef <= 0) throw new ArgumentException("strRef must be positive.");
        if (length is <= 0) throw new ArgumentException("length must be positive.");

        var ownSession = session is null;
        session ??= new EditSession(pcc, conv);
        var props = session.Props;
        var (isReply, index) = ParseNode(template);
        var list = NodeList(props, isReply);
        if (index >= list.Count) throw new ArgumentException($"{template} does not exist: the conversation has {list.Count} {(isReply ? "replies" : "entries")}.");
        var source = list[index];
        var sequence = session.RequireSequence();
        var newId = session.AllocateExportId();

        var notes = new List<string>();
        var nodeData = new List<ExportRow>();
        var faceFx = new List<string>();

        var sourceExportId = source.GetProp<IntProperty>("nExportID")?.Value ?? 0;
        var (oldConvNode, oldInterp, oldInterpData) = session.FindNodeData(sourceExportId);
        if (oldInterpData is null || oldInterp is null)
        {
            notes.Add($"{template} has no node data: the new line has no camera, timing or lip sync.");
        }
        else
        {
            var (created, newConvNode, newInterp, oldStrRef) = CloneNodeData(pcc, sequence, oldConvNode, oldInterp, oldInterpData, newId, strRef, length, notes);
            if (newConvNode is not null) session.RegisterConvNode(newId, newConvNode, newInterp);
            nodeData.AddRange(created.Select(ExportInspector.Row));

            var speaker = isReply ? -2 : source.GetProp<IntProperty>("nSpeakerIndex")?.Value ?? -1;
            if (oldStrRef is { } old) faceFx.AddRange(CopyFaceFx(pcc, props, speaker, old, strRef, notes));
        }

        var node = source.DeepClone();
        var np = node.Properties;
        np.AddOrReplaceProp(new StringRefProperty(strRef, "srText"));
        np.AddOrReplaceProp(new IntProperty(newId, "nExportID"));
        if (isReply) np.AddOrReplaceProp(new ArrayProperty<IntProperty>("EntryList"));
        else np.AddOrReplaceProp(new ArrayProperty<StructProperty>("ReplyListNew"));
        if (!keepPlot)
        {
            np.AddOrReplaceProp(new IntProperty(-1, "nConditionalFunc"));
            np.AddOrReplaceProp(new IntProperty(-1, "nStateTransition"));
        }
        list.Add(node);
        session.Dirty = true;
        if (ownSession) session.Flush();

        return new NodeAddition($"{(isReply ? 'R' : 'E')}{list.Count - 1}", newId, nodeData, faceFx, notes);
    }

    /// <summary>
    /// Adds or removes one link: start → E (m_StartingList), E → R (wheel choice in ReplyListNew, with paraphrase and category),
    /// R → E (the reply's EntryList). Adding an existing E → R link updates its paraphrase and category.
    /// </summary>
    public static ConvLinkResult Link(MEGame game, string fileOrPath, string export, string from, string to, int? paraphrase, string? category, bool remove, bool backup = true)
    {
        if (!game.IsGame1()) throw new ArgumentException("conv_link handles Game 1 (LE1) conversations.");

        var ((row, change, path), backupPath) = PackageWriter.Edit(game, fileOrPath, backup, pcc =>
        {
            var conv = Conversation(pcc, export);
            var change = LinkIn(game, pcc, conv, from, to, paraphrase, category, remove);
            return (ExportInspector.Row(conv), change, pcc.FilePath);
        });

        return new ConvLinkResult(path, row, change, backupPath);
    }

    internal static string LinkIn(MEGame game, IMEPackage pcc, ExportEntry conv, string from, string to, int? paraphrase, string? category, bool remove, EditSession? session = null)
    {
        if (!game.IsGame1()) throw new ArgumentException("conv_link handles Game 1 (LE1) conversations.");
        var ownSession = session is null;
        session ??= new EditSession(pcc, conv);
        var props = session.Props;

        var (toReply, toIndex) = ParseNode(to);
        if (toIndex >= NodeList(props, toReply).Count) throw new ArgumentException($"{to} does not exist.");

        string change;
        if (from.Equals("start", StringComparison.OrdinalIgnoreCase))
        {
            if (toReply) throw new ArgumentException("A conversation starts on an entry (E<n>), not a reply.");
            var starts = props.GetProp<ArrayProperty<IntProperty>>("m_StartingList") ?? new ArrayProperty<IntProperty>("m_StartingList");
            change = EditIntList(starts, toIndex, remove, $"start → {to}");
            props.AddOrReplaceProp(starts);
        }
        else
        {
            var (fromReply, fromIndex) = ParseNode(from);
            var fromList = NodeList(props, fromReply);
            if (fromIndex >= fromList.Count) throw new ArgumentException($"{from} does not exist.");
            if (fromReply == toReply) throw new ArgumentException("Links go entry → reply or reply → entry.");
            var node = fromList[fromIndex].Properties;

            if (fromReply)
            {
                var next = node.GetProp<ArrayProperty<IntProperty>>("EntryList") ?? new ArrayProperty<IntProperty>("EntryList");
                change = EditIntList(next, toIndex, remove, $"{from} → {to}");
                node.AddOrReplaceProp(next);
            }
            else
            {
                var choices = node.GetProp<ArrayProperty<StructProperty>>("ReplyListNew") ?? new ArrayProperty<StructProperty>("ReplyListNew");
                var existing = choices.FirstOrDefault(c => c.GetProp<IntProperty>("nIndex")?.Value == toIndex);
                if (remove)
                {
                    if (existing is null) throw new ArgumentException($"{from} has no wheel choice to {to}.");
                    choices.Remove(existing);
                    change = $"removed {from} → {to}";
                }
                else
                {
                    var cat = Category(game, category ?? "DEFAULT");
                    var choice = existing ?? new StructProperty("BioDialogReplyListDetails", new PropertyCollection
                    {
                        new IntProperty(toIndex, "nIndex"),
                        new StringRefProperty(0, "srParaphrase"),
                        new StrProperty("", "sParaphrase"),
                        new EnumProperty(cat, "EReplyCategory", game, "Category"),
                        new NoneProperty(),
                    });
                    if (paraphrase is { } para) choice.Properties.AddOrReplaceProp(new StringRefProperty(para, "srParaphrase"));
                    if (category is not null || existing is null) choice.Properties.AddOrReplaceProp(new EnumProperty(cat, "EReplyCategory", game, "Category"));
                    if (existing is null) choices.Add(choice);
                    change = $"{(existing is null ? "added" : "updated")} {from} → {to} {cat.Instanced.Replace("REPLY_CATEGORY_", "")} wheel ${choice.GetProp<StringRefProperty>("srParaphrase")?.Value}";
                }
                node.AddOrReplaceProp(choices);
            }
        }

        session.Dirty = true;
        if (ownSession) session.Flush();
        return change;
    }

    /// <summary>Sets the InterpData length of a node's node data. False when the node has none.</summary>
    internal static bool SetLengthIn(EditSession session, bool isReply, int index, float length)
    {
        var exportId = NodeList(session.Props, isReply)[index].GetProp<IntProperty>("nExportID")?.Value ?? 0;
        var (_, _, interpData) = session.FindNodeData(exportId);
        if (interpData is null) return false;
        interpData.WriteProperty(new FloatProperty(length, "InterpLength"));
        return true;
    }

    internal static ExportEntry Conversation(IMEPackage pcc, string export)
    {
        var conv = ExportInspector.Resolve(pcc, export);
        if (conv.ClassName != "BioConversation") throw new ArgumentException($"#{conv.UIndex} is a {conv.ClassName}, not a BioConversation.");
        return conv;
    }

    internal static (bool IsReply, int Index) ParseNode(string label)
    {
        var m = NodeLabel().Match(label.Trim());
        if (!m.Success) throw new ArgumentException($"'{label}' is not a node label. Use E<n> for entries and R<n> for replies, as conv_read prints them.");
        return (char.ToUpperInvariant(m.Groups["kind"].Value[0]) == 'R', int.Parse(m.Groups["index"].Value));
    }

    internal static ArrayProperty<StructProperty> NodeList(PropertyCollection props, bool replies)
        => props.GetProp<ArrayProperty<StructProperty>>(replies ? "m_ReplyList" : "m_EntryList")
           ?? throw new ArgumentException($"The conversation has no {(replies ? "m_ReplyList" : "m_EntryList")}.");

    private static IEnumerable<ArrayProperty<StructProperty>> NodeLists(PropertyCollection props)
        => new[] { "m_EntryList", "m_ReplyList" }.Select(n => props.GetProp<ArrayProperty<StructProperty>>(n)).OfType<ArrayProperty<StructProperty>>();

    private static string EditIntList(ArrayProperty<IntProperty> list, int value, bool remove, string label)
    {
        if (remove)
        {
            var found = list.Where(i => i.Value == value).ToList();
            if (found.Count == 0) throw new ArgumentException($"No link {label}.");
            foreach (var i in found) list.Remove(i);
            return $"removed {label}";
        }
        if (list.Any(i => i.Value == value)) return $"{label} already there";
        list.Add(new IntProperty(value));
        return $"added {label}";
    }

    internal static NameReference Category(MEGame game, string category)
    {
        var name = category.StartsWith("REPLY_CATEGORY_", StringComparison.OrdinalIgnoreCase) ? category : "REPLY_CATEGORY_" + category;
        var values = GlobalUnrealObjectInfo.GetEnumValues(game, "EReplyCategory");
        return values?.FirstOrDefault(v => v.Instanced.Equals(name, StringComparison.OrdinalIgnoreCase)) is { } value && value != NameReference.None
            ? value
            : throw new ArgumentException($"Unknown reply category '{category}'. Use one of: {string.Join(", ", values?.Select(v => v.Instanced.Replace("REPLY_CATEGORY_", "")) ?? [])}.");
    }

    /// <summary>Port of the Kismet part of LEX's CloneNodeAndSequence. Returns the new objects and the template VO strref.</summary>
    private static (List<ExportEntry> Created, ExportEntry? NewConvNode, ExportEntry NewInterp, int? OldStrRef) CloneNodeData(
        IMEPackage pcc,
        ExportEntry sequence,
        ExportEntry? oldConvNode,
        ExportEntry oldInterp,
        ExportEntry oldInterpData,
        int newId,
        int strRef,
        float? length,
        List<string> notes)
    {
        var created = new List<ExportEntry>();
        var newInterp = KismetHelper.CloneObject(oldInterp, sequence); // also strips the copy's links
        var exportsBeforeClone = pcc.ExportCount;
        var newInterpData = EntryCloner.CloneTree(oldInterpData);
        KismetHelper.AddObjectToSequence(newInterpData, sequence, true);

        ExportEntry? newConvNode = null;
        if (oldConvNode is null)
        {
            notes.Add("The template's Interp has no ConvNode event: the new line's node data will not start.");
        }
        else
        {
            newConvNode = KismetHelper.CloneObject(oldConvNode, sequence);
            RequireOutput(newConvNode, "Started");
            KismetHelper.CreateOutputLink(newConvNode, "Started", newInterp, 0);
            newConvNode.WriteProperty(new IntProperty(newId, "m_nNodeID"));
            created.Add(newConvNode);
        }
        created.Add(newInterp);
        created.Add(newInterpData);

        if (KismetHelper.GetOutputLinksOfNode(oldInterp).SelectMany(l => l)
                .FirstOrDefault(l => l.LinkedOp?.ClassName == "BioSeqAct_EndCurrentConvNode")?.LinkedOp is ExportEntry oldEnd)
        {
            var newEnd = KismetHelper.CloneObject(oldEnd, sequence);
            RequireOutput(newInterp, "Completed");
            KismetHelper.CreateOutputLink(newInterp, "Completed", newEnd, 0);
            KismetHelper.CreateOutputLink(newInterp, "Reversed", newEnd, 0);
            created.Add(newEnd);
        }
        else
        {
            notes.Add("The template's Interp has no EndCurrentConvNode: the line may not end on its own.");
        }

        var varLinks = KismetHelper.GetVariableLinksOfNode(oldInterp);
        foreach (var link in varLinks.Where(l => l.LinkDesc == "Data")) link.LinkedNodes = [];
        KismetHelper.WriteVariableLinksToNode(newInterp, varLinks);
        KismetHelper.CreateVariableLink(newInterp, "Data", newInterpData);

        if (length is { } seconds) newInterpData.WriteProperty(new FloatProperty(seconds, "InterpLength"));

        return (created, newConvNode, newInterp, SetVoStrRef(pcc, newInterpData, strRef, notes, exportsBeforeClone));
    }

    /// <summary>Points the VO tracks under an InterpData at <paramref name="strRef"/>. Returns the strref the first one had.</summary>
    private static int? SetVoStrRef(IMEPackage pcc, ExportEntry interpData, int strRef, List<string> notes, int startIndex = 0)
    {
        int? oldStrRef = null;
        var prefix = interpData.InstancedFullPath + ".";
        var vo = new List<ExportEntry>();
        var exports = pcc.Exports;
        for (var i = startIndex; i < exports.Count; i++)
        {
            var x = exports[i];
            if (x.ClassName == "BioEvtSysTrackVOElements" && x.InstancedFullPath.StartsWith(prefix, StringComparison.Ordinal))
            {
                vo.Add(x);
            }
        }
        if (vo.Count == 0) notes.Add("The node data has no VO track: no subtitle timing or lip sync from strref.");
        foreach (var track in vo)
        {
            oldStrRef ??= track.GetProperty<IntProperty>("m_nStrRefID")?.Value;
            track.WriteProperty(new IntProperty(strRef, "m_nStrRefID"));
        }
        return oldStrRef;
    }

    private static void RequireOutput(ExportEntry obj, string link)
    {
        if (!KismetHelper.GetOutputLinkNames(obj).Contains(link))
        {
            throw new InvalidOperationException($"#{obj.UIndex} {obj.ClassName} has no output '{link}'.");
        }
    }

    /// <summary>Speaker id + 2 indexes m_aMaleFaceSets / m_aFemaleFaceSets (player -2 → 0, owner -1 → 1).</summary>
    internal static IEnumerable<string> CopyFaceFx(IMEPackage pcc, PropertyCollection props, int speaker, int oldStrRef, int strRef, List<string> notes)
    {
        var copied = new List<string>();
        foreach (var (setList, suffix) in new[] { ("m_aMaleFaceSets", "_M"), ("m_aFemaleFaceSets", "") })
        {
            var sets = props.GetProp<ArrayProperty<ObjectProperty>>(setList);
            if (sets is null || speaker + 2 < 0 || speaker + 2 >= sets.Count || sets[speaker + 2].ResolveToEntry(pcc) is not ExportEntry set)
            {
                notes.Add($"No {setList} entry for speaker {speaker}: no lip sync for that Shepard gender.");
                continue;
            }
            var (created, _, missing, kept) = FaceFxSets.CopyIn(set, [new FaceFxLineCopy($"FXA_{oldStrRef}{suffix}", $"FXA_{strRef}{suffix}")], withSound: false, skipMissing: true, keepExisting: true);
            copied.AddRange(created.Select(l => $"{set.ObjectName.Instanced}.{l.Name}"));
            notes.AddRange(missing.Select(m => $"{set.ObjectName.Instanced} has no line {m}: no lip sync for that Shepard gender."));
            notes.AddRange(kept.Select(k => $"{set.ObjectName.Instanced} already has line {k}: kept as it is, with its own lip sync and sound."));
        }
        return copied;
    }
}
