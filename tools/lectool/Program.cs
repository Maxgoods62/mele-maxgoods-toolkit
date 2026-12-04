using LegendaryExplorerCore;
using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.Packages.CloningImportingAndRelinking;
using LegendaryExplorerCore.Unreal.Classes;
using LegendaryExplorerCore.GameFilesystem;
using LegendaryExplorerCore.Unreal.BinaryConverters;
using LegendaryExplorerCore.Unreal;
using LegendaryExplorerCore.Unreal.ObjectInfo;
using Lectool;
using BmfBinary = LegendaryExplorerCore.Unreal.BinaryConverters.BioMorphFace;
using MeshBinary = LegendaryExplorerCore.Unreal.BinaryConverters.SkeletalMesh;

// First: numbers print the same on every Windows language (a French one writes 2.5 as "2,5"), in this code and in LEC's.
MeleMcp.Core.NumberText.UseInvariantCulture();
if (args.Length == 0) { Console.WriteLine("ERROR usage: lectool <command> <args>; the commands are listed in tools/lectool/README.md"); return 1; }
// The Legendary Edition folder: MELE_LE_DIR as for mele-mcp (from WSL also set WSLENV=MELE_LE_DIR), else LEC's registry lookup.
var leDir = Environment.GetEnvironmentVariable("MELE_LE_DIR");
if (!string.IsNullOrWhiteSpace(leDir)) LegendaryExplorerCoreLibSettings.Instance.LEDirectory = leDir;
LE1Directory.ReloadDefaultGamePath();
var gameArg = Environment.GetEnvironmentVariable("LECGAME") ?? "LE1";
// Only the three LE games: Enum.Parse also takes ME1, UDK or a number, and a package made for one of those is no LE package.
if (gameArg is not ("LE1" or "LE2" or "LE3")) { Console.WriteLine($"ERROR LECGAME={gameArg}: use LE1, LE2 or LE3"); return 1; }
var game = Enum.Parse<MEGame>(gameArg);
var topCmd = args[0];
if (topCmd is "serve" or "batch" or "morphface" or "portfx")
{
    LE2Directory.ReloadDefaultGamePath();
    LE3Directory.ReloadDefaultGamePath();
}
else
{
    if (game == MEGame.LE2) LE2Directory.ReloadDefaultGamePath();
    if (game == MEGame.LE3) LE3Directory.ReloadDefaultGamePath();
}

// Lazy ObjectDB loading: LEC's GameObjectInfo loads each game's JSON on first access under a lock, so commands that
// never query class/struct schemas skip ~330-500 ms of JSON deserialization at startup.
// LEC's Save reports a failure to this callback and returns as if it had saved: the callback throws, so the command ends there.
LegendaryExplorerCoreLib.InitLib(TaskScheduler.Default, MeleMcp.Core.PackageWriter.SaveFailed, usePropertyDBLazyLoad: true);

if (topCmd == "serve")
{
    if (args.Length != 1) { Console.WriteLine("ERROR usage: serve"); return 1; }
    using var caches = new SessionCaches();
    return new ServeLoop().RunServe(game, caches);
}
if (topCmd == "batch")
{
    bool parallel = true;
    int jobs = 0;
    for (int i = 1; i < args.Length; i++)
    {
        if (args[i] == "--sequential") parallel = false;
        else if (args[i] == "--jobs" && i + 1 < args.Length && int.TryParse(args[i + 1], out var j) && j >= 0) { jobs = j; i++; }
        else { Console.WriteLine("ERROR usage: batch [--jobs <n>] [--sequential]"); return 1; }
    }
    using var caches = new SessionCaches();
    return new ServeLoop().RunBatch(game, caches, parallel, jobs);
}

return LectoolRunner.Run(game, args, Console.Out, Console.Error, caches: null, envOverrides: null);

namespace Lectool
{
internal static class LectoolRunner
{
    private static readonly object OggDllGate = new();

    private sealed class StopCommandException(int exitCode) : Exception
    {
        public int ExitCode { get; } = exitCode;
    }

    public static int Run(
        MEGame game,
        string[] args,
        TextWriter outW,
        TextWriter errW,
        SessionCaches caches,
        IReadOnlyDictionary<string, string> envOverrides)
    {
        if (args.Length == 0)
        {
            outW.WriteLine("ERROR usage: lectool <command> <args>; the commands are listed in tools/lectool/README.md");
            return 1;
        }

        string GetEnv(string key) =>
            envOverrides != null && envOverrides.TryGetValue(key, out var v) ? v : Environment.GetEnvironmentVariable(key);

        // Every file lectool writes, deletes or saves in place goes through here: never one inside the game install (mele-mcp's
        // guard, which also sees junctions, shares and \\?\ spellings of that folder).
        string Writable(string path)
        {
            try { MeleMcp.Core.PackageWriter.EnsureWritable(game, path); }
            catch (InvalidOperationException ex)
            {
                outW.WriteLine("ERROR " + ex.Message);
                throw new StopCommandException(1);
            }
            return path;
        }

        // An output that is also an input: deleting or overwriting it first would destroy the input.
        void NotAnInput(string outPath, params string[] inputs)
        {
            foreach (var p in inputs)
            {
                if (MeleMcp.Core.GamePaths.Canonical(p).Equals(MeleMcp.Core.GamePaths.Canonical(outPath), StringComparison.OrdinalIgnoreCase))
                {
                    outW.WriteLine($"ERROR {outPath}: the output is also an input");
                    throw new StopCommandException(1);
                }
            }
        }

        // Every package lectool saves or creates goes through mele-mcp's PackageWriter: written beside the file, then moved over it,
        // so a save that fails or is cut short leaves the file as it was. No backup: lectool makes none.
        static void SavePackage(IMEPackage pkg, string path = null) => MeleMcp.Core.PackageWriter.Save(pkg, backup: false, path: path);

        // What LEC's porter reports: each line is something the ported object lost or could not link (an import no file holds, a
        // class it cannot find, a property it could not relink), except its note that a port from another game dropped
        // properties the target game does not have. An error line stops the command before it saves.
        int relinkErrors = 0;
        void Relink(IEnumerable<LegendaryExplorerCore.Misc.EntryStringPair> report)
        {
            foreach (var r in report)
            {
                if (r.Message.Contains("Some properties were removed from this object because they do not exist in")) outW.WriteLine("relink note: " + r.Message);
                else { outW.WriteLine("ERROR relink: " + r.Message); relinkErrors++; }
            }
        }

        Dictionary<int, string> ReadStrings(string path, bool unescapeNewlines = false)
        {
            var strings = new Dictionary<int, string>();
            var lines = File.ReadAllLines(path, new System.Text.UTF8Encoding(false, true));
            void Fail(int line, string why) { outW.WriteLine($"ERROR {Path.GetFileName(path)} line {line}: {why}"); throw new StopCommandException(1); }
            for (int i = 0; i < lines.Length; i++)
            {
                if (lines[i].Length == 0 || lines[i][0] == '#') continue;
                var parts = lines[i].Split('\t');
                if (parts.Length != 2) Fail(i + 1, "not an id, one tab and the text");
                else if (!int.TryParse(parts[0], System.Globalization.NumberStyles.None, System.Globalization.CultureInfo.InvariantCulture, out var id) || id == 0) Fail(i + 1, $"bad id '{parts[0]}'");
                else if (parts[1].Trim().Length == 0) Fail(i + 1, $"no text for {id}");
                else
                {
                    var text = unescapeNewlines ? parts[1].Replace("\\n", "\n") : parts[1];
                    if (!strings.TryAdd(id, text)) Fail(i + 1, $"id {id} twice");
                }
            }
            if (strings.Count == 0) { outW.WriteLine($"ERROR {Path.GetFileName(path)}: no strings"); throw new StopCommandException(1); }
            return strings;
        }

        void PrintRows(Bio2DA t, IEnumerable<string> rows)
        {
            outW.WriteLine("ROW\t" + string.Join("\t", t.ColumnNames));
            foreach (var n in rows)
            {
                int r = t.GetRowIndexByName(n);
                outW.WriteLine(n + "\t" + string.Join("\t", Enumerable.Range(0, t.ColumnCount).Select(c => t[r, c].DisplayableValue)));
            }
        }

        try
        {
            var cmd = args[0];
            if (cmd == "ogg") {
                // ogg <wav> <out>: the wav as an Ogg, through CreateIPSOgg of LEC's ISACTTools.dll
                if (args.Length != 3) { outW.WriteLine("ERROR usage: ogg <wav> <out>"); return 1; }
                var oggPath = Writable(args[2]);
                NotAnInput(oggPath, args[1]);
                var dllDir = GetEnv("EXTRADLLDIR");
                nint h;
                lock (OggDllGate)
                {
                    if (dllDir != null) NativeOgg.SetDllDirectoryW(dllDir);
                    h = System.Runtime.InteropServices.NativeLibrary.Load(Path.Combine(AppContext.BaseDirectory, "ISACTTools.dll"));
                }
                var fp = System.Runtime.InteropServices.NativeLibrary.GetExport(h, "CreateIPSOgg");
                var fn = System.Runtime.InteropServices.Marshal.GetDelegateForFunctionPointer<CreateIPSOggDel>(fp);
                var wav = File.ReadAllBytes(args[1]); var outb = new byte[wav.Length];
                int r = fn(wav, (uint)wav.Length, outb, (uint)outb.Length, 0.8f);
                outW.WriteLine($"CreateIPSOgg -> {r} bytes from {wav.Length} wav bytes");
                // No Ogg: the build must stop here, not go on with an <out> an earlier run left.
                if (r <= 0) { outW.WriteLine($"ERROR CreateIPSOgg made no Ogg from {Path.GetFileName(args[1])}: nothing written"); return 1; }
                MeleMcp.Core.AtomicFile.WriteAllBytes(oggPath, outb.AsSpan(0, r).ToArray());
                return 0;
            }
            if (cmd == "2da") {
                int targetUi = int.Parse(args[2]);
                using var pcc = SessionCaches.OpenPartialFromMemory(args[1], x => x.UIndex == targetUi);
                var exp = pcc.GetUExport(targetUi);
                var t = new Bio2DA(exp);
                outW.WriteLine("ROW\t" + string.Join("\t", t.ColumnNames));
                for (int r = 0; r < t.RowCount; r++) {
                    var cells = new List<string>();
                    for (int c = 0; c < t.ColumnCount; c++) { var cell = t[r, c]; cells.Add(cell == null ? "" : cell.DisplayableValue); }
                    outW.WriteLine(t.RowNames[r] + "\t" + string.Join("\t", cells));
                }
            } else if (cmd == "2dapart") {
                // 2dapart <src.pcc> <recipe.yaml> <out.pcc>: a package for M3's Bio2DA merge (.m3da). Per table of the recipe, a
                // <Table>_part_1 export of the source table's class under Package exports named like the source's parents, with the
                // source's columns and only the recipe's rows. A row with `from` starts as a copy of that source row; `set` replaces
                // cells by column name, typed like the copied cell, else like most of the column's cells; `~` empties a cell. A table
                // stored without cell indexes has every cell filled, so an empty cell in its rows is an error: written that way, the
                // cells after it would shift left. Prints the tables as read back from out.pcc.
                if (args.Length != 4) { outW.WriteLine("ERROR usage: 2dapart <src.pcc> <recipe.yaml> <out.pcc>"); return 1; }
                var outPath = Writable(args[3]);
                NotAnInput(outPath, args[1], args[2]);
                if (File.Exists(outPath)) File.Delete(outPath);
                TwoDaRecipe recipe;
                try { recipe = new YamlDotNet.Serialization.DeserializerBuilder().WithDuplicateKeyChecking().Build().Deserialize<TwoDaRecipe>(File.ReadAllText(args[2])); }
                catch (YamlDotNet.Core.YamlException ex) { outW.WriteLine($"ERROR {Path.GetFileName(args[2])}: {ex.Message}"); return 1; }
                using var src = MEPackageHandler.OpenMEPackage(args[1]);
                var inv = System.Globalization.CultureInfo.InvariantCulture;
                var errors = new List<string>();
                var parts = new List<string>();
                using (var pkg = MEPackageHandler.CreateMemoryEmptyPackage(outPath, MEGame.LE1))
                {
                    var tablesSeen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    foreach (var (path, recipeTable) in recipe?.tables ?? new()) {
                        var vexp = src.FindExport(path);
                        if (vexp == null || vexp.ClassName is not ("Bio2DA" or "Bio2DANumberedRows")) { errors.Add($"{path}: no Bio2DA or Bio2DANumberedRows export with this path"); continue; }
                        if (!tablesSeen.Add(vexp.InstancedFullPath)) { errors.Add($"{path}: listed twice"); continue; }
                        if (recipeTable?.rows == null || recipeTable.rows.Count == 0) { errors.Add($"{path}: no rows"); continue; }
                        bool numbered = vexp.ClassName == "Bio2DANumberedRows";
                        // A Bio2DANumberedRows row name is a number, spelt as the table spells it (8, not 08).
                        string RowName(string key) => numbered && int.TryParse(key, System.Globalization.NumberStyles.AllowLeadingSign, inv, out var n) ? n.ToString(inv) : key;
                        var source = new Bio2DA(vexp);
                        IEntry parent = null;
                        foreach (var anc in vexp.InstancedFullPath.Split('.').SkipLast(1)) parent = pkg.CreatePackageExport(NameReference.FromInstancedString(anc), parent, forcedExport: false);
                        var exp = pkg.CreateExport(NameReference.FromInstancedString(vexp.ObjectName.Instanced + "_part_1"), vexp.ClassName, parent, indexed: false);
                        var part = new Bio2DA { Export = exp, IsIndexed = source.IsIndexed };
                        foreach (var c in source.ColumnNames) part.AddColumn(c);
                        foreach (var (rowKey, recipeRow) in recipeTable.rows) {
                            var rowName = RowName(rowKey);
                            var where = $"{path} row {rowKey}";
                            if (numbered && !int.TryParse(rowKey, System.Globalization.NumberStyles.AllowLeadingSign, inv, out _)) { errors.Add($"{where}: a Bio2DANumberedRows row name is a number"); continue; }
                            if (recipeRow == null) { errors.Add($"{where}: empty, give it `from` or `set`"); continue; }
                            if (part.TryGetRowIndexByName(rowName, out _)) { errors.Add($"{where}: listed twice"); continue; }
                            if (source.TryGetRowIndexByName(rowName, out _)) outW.WriteLine($"note: {where} is already in {Path.GetFileName(args[1])}: M3 replaces that row with the recipe's");
                            int r = part.AddRow(rowName), fromRow = -1;
                            if (recipeRow.from != null) {
                                if (!source.TryGetRowIndexByName(RowName(recipeRow.from), out fromRow)) { errors.Add($"{where}: no row {recipeRow.from} to copy"); continue; }
                                for (int c = 0; c < source.ColumnCount; c++) part[r, c] = CopyCell(source[fromRow, c], pkg);
                            }
                            foreach (var (col, value) in recipeRow.set ?? new()) {
                                if (!source.TryGetColumnIndexByName(col, out int c)) { errors.Add($"{where}: no column {col}"); continue; }
                                if (value == null) { part[r, c] = new Bio2DACell { package = pkg }; continue; }
                                var type = fromRow >= 0 && source[fromRow, c].Type != Bio2DACell.Bio2DADataType.TYPE_NULL ? source[fromRow, c].Type
                                    : Enumerable.Range(0, source.RowCount).Select(i => source[i, c].Type).Where(t => t != Bio2DACell.Bio2DADataType.TYPE_NULL)
                                        .GroupBy(t => t).OrderByDescending(g => g.Count()).Select(g => (Bio2DACell.Bio2DADataType?)g.Key).FirstOrDefault();
                                if (type == null) { errors.Add($"{where}: column {col} has only empty cells, so its type is unknown"); continue; }
                                Bio2DACell cell = type switch {
                                    Bio2DACell.Bio2DADataType.TYPE_INT => int.TryParse(value, System.Globalization.NumberStyles.Integer, inv, out var i) ? new Bio2DACell(i) : null,
                                    Bio2DACell.Bio2DADataType.TYPE_FLOAT => MeleMcp.Core.NumberText.TryFloat(value, out var f) ? new Bio2DACell(f) : null,
                                    _ => new Bio2DACell(NameReference.FromInstancedString(value), pkg),
                                };
                                if (cell == null) { errors.Add($"{where}: {col} is a {type} column, '{value}' is not one"); continue; }
                                part[r, c] = cell;
                            }
                            if (!source.IsIndexed)
                                foreach (var c in Enumerable.Range(0, part.ColumnCount).Where(c => part[r, c].Type == Bio2DACell.Bio2DADataType.TYPE_NULL))
                                    errors.Add($"{where}: {part.ColumnNames[c]} is empty, but this table is stored without cell indexes (every cell filled): give it a value");
                        }
                        part.Write2DAToExport(exp);
                        parts.Add(exp.InstancedFullPath);
                    }
                    if (parts.Count == 0 && errors.Count == 0) errors.Add("the recipe has no tables");
                    if (errors.Count == 0) SavePackage(pkg, outPath);
                }
                if (errors.Count > 0) {
                    foreach (var e in errors) outW.WriteLine("ERROR " + e);
                    if (File.Exists(outPath)) File.Delete(outPath);
                    return 1;
                }
                using var saved = MEPackageHandler.OpenMEPackage(outPath, forceLoadFromDisk: true);
                foreach (var ifp in parts) {
                    var exp = saved.FindExport(ifp);
                    var t = new Bio2DA(exp);
                    outW.WriteLine($"{exp.UIndex}\t{exp.ClassName}\t{ifp}\tcolumns={t.ColumnCount}\trows={t.RowCount}");
                    PrintRows(t, t.RowNames);
                }
            } else if (cmd == "2damerge") {
                // 2damerge [--add-only] <m3da> <modDir> <base.pcc> <out.pcc>: M3's Bio2DA merge of one .m3da manifest
                string[] mergeable = { "Engine.pcc", "SFXGame.pcc", "EntryMenu.pcc", "BIOG_2DA_UNC_AreaMap_X.pcc", "BIOG_2DA_UNC_GalaxyMap_X.pcc",
                    "BIOG_2DA_UNC_GamerProfile_X.pcc", "BIOG_2DA_UNC_Movement_X.pcc", "BIOG_2DA_UNC_Music_X.pcc", "BIOG_2DA_UNC_Talents_X.pcc",
                    "BIOG_2DA_UNC_TreasureTables_X.pcc", "BIOG_2DA_UNC_UI_X.pcc" };    // Bio2DAMerge.Mergable2DAFiles
                bool addOnly = args.Contains("--add-only");
                var a = args.Where(x => x != "--add-only").ToArray();
                if (a.Length != 5 || a.Skip(1).Any(x => x.StartsWith("--"))) { outW.WriteLine("ERROR usage: 2damerge [--add-only] <m3da> <modDir> <base.pcc> <out.pcc>"); return 1; }
                var manifest = Newtonsoft.Json.JsonConvert.DeserializeObject<List<M3DAEntry>>(File.ReadAllText(a[1])) ?? new();
                var (modDir, basePath, outPath) = (a[2], a[3], Writable(a[4]));
                NotAnInput(outPath, a[1], basePath);
                var errors = new List<string>();
                void Fail(string e) { outW.WriteLine("ERROR " + e); errors.Add(e); }
                using var basePkg = MEPackageHandler.OpenMEPackage(basePath, forceLoadFromDisk: true);
                var merged = new List<(int uIndex, string ifp, Bio2DA before, List<Bio2DA> parts)>();
                foreach (var entry in manifest) {
                    if (entry.packagefile == null || entry.mergepackagefile == null || entry.mergetables == null) { Fail("a manifest entry lacks packagefile, mergepackagefile or mergetables"); continue; }
                    if (!mergeable.Contains(entry.packagefile, StringComparer.OrdinalIgnoreCase)) { Fail($"packagefile {entry.packagefile}: M3 merges only into {string.Join(", ", mergeable)}"); continue; }
                    if (!string.Equals(entry.packagefile, Path.GetFileName(basePath), StringComparison.OrdinalIgnoreCase)) { Fail($"packagefile {entry.packagefile}, but the base is {Path.GetFileName(basePath)}"); continue; }
                    var modPath = Directory.GetFiles(modDir, entry.mergepackagefile, SearchOption.AllDirectories).FirstOrDefault();
                    if (modPath == null) { Fail($"mergepackagefile {entry.mergepackagefile}: not in {modDir}"); continue; }
                    using var modPkg = MEPackageHandler.OpenMEPackage(modPath, forceLoadFromDisk: true);
                    foreach (var table in entry.mergetables) {
                        var objName = NameReference.FromInstancedString(table[(table.LastIndexOf('.') + 1)..]);
                        if (!objName.Name.EndsWith("_part")) { Fail($"{table}: the object name does not end with _part"); continue; }
                        var tableName = objName.Name[..^5];
                        var modTable = modPkg.FindExport(table);
                        if (modTable == null || !modTable.IsA("Bio2DA")) { Fail($"{table}: no Bio2DA export with this path in {Path.GetFileName(modPath)}"); continue; }
                        bool Matches(ExportEntry x) => !x.IsDefaultObject && x.IsA("Bio2DA") && (x.ObjectName.Instanced.Equals(tableName, StringComparison.OrdinalIgnoreCase)
                            || (x.ObjectName.Name.Length > 5 && x.ObjectName.Name.StartsWith(tableName, StringComparison.CurrentCultureIgnoreCase) && x.ObjectName.Name.EndsWith("_part")));
                        var candidates = basePkg.Exports.Where(Matches).ToList();
                        if (candidates.Count == 0) { Fail($"{table}: no table named {tableName} in {Path.GetFileName(basePath)}"); continue; }
                        var baseTable = candidates[0];
                        if (candidates.Count > 1) outW.WriteLine($"note: {table}: {candidates.Count} tables match, M3 takes the first: {string.Join(", ", candidates.Select(x => $"#{x.UIndex} {x.InstancedFullPath}"))}");
                        var expectedIfp = modTable.Parent == null ? tableName : modTable.Parent.InstancedFullPath + "." + tableName;
                        if (!baseTable.InstancedFullPath.Equals(expectedIfp, StringComparison.OrdinalIgnoreCase)) outW.WriteLine($"note: {table} merges into {baseTable.InstancedFullPath}, not {expectedIfp}");
                        int known = merged.FindIndex(m => m.uIndex == baseTable.UIndex);
                        if (known < 0) { merged.Add((baseTable.UIndex, baseTable.InstancedFullPath, new Bio2DA(baseTable), new())); known = merged.Count - 1; }
                        var mod2DA = new Bio2DA(modTable);
                        var base2DA = new Bio2DA(baseTable);
                        List<int> rows; Bio2DAMergeResult result;
                        try { rows = mod2DA.MergeInto(base2DA, out result); }
                        catch (Exception ex) { Fail($"{table}: MergeInto {baseTable.InstancedFullPath}: {ex.Message}"); continue; }
                        if (result != Bio2DAMergeResult.OK) { Fail($"{table}: MergeInto {baseTable.InstancedFullPath}: {result} (columns: mod {mod2DA.ColumnCount}, base {base2DA.ColumnCount})"); continue; }
                        base2DA.Write2DAToExport();
                        merged[known].parts.Add(mod2DA);
                        outW.WriteLine($"merged {rows.Count} rows of {table} into #{baseTable.UIndex} {baseTable.InstancedFullPath}");
                    }
                }
                if (errors.Count == 0 && merged.All(m => m.parts.Count == 0)) Fail("the manifest merged no table");
                if (errors.Count > 0) return 1;
                SavePackage(basePkg, outPath);
                using var outPkg = MEPackageHandler.OpenMEPackage(outPath, forceLoadFromDisk: true);
                foreach (var (_, ifp, before, parts) in merged) {
                    var after = new Bio2DA(outPkg.FindExport(ifp));
                    if (!after.ColumnNames.SequenceEqual(before.ColumnNames)) { Fail($"{ifp}: columns changed"); continue; }
                    var expected = new Dictionary<string, (Bio2DA part, int row)>(StringComparer.OrdinalIgnoreCase);
                    var order = new List<string>();
                    foreach (var p in parts)
                        for (int r = 0; r < p.RowCount; r++) { if (!expected.ContainsKey(p.RowNames[r])) order.Add(p.RowNames[r]); expected[p.RowNames[r]] = (p, r); }
                    int unchanged = 0, kept = 0;
                    var replaced = new List<string>(); var again = new List<string>();
                    for (int r = 0; r < before.RowCount; r++) {
                        var name = before.RowNames[r];
                        if (expected.TryGetValue(name, out var e)) {
                            bool equal = e.part.ColumnNames.All(c => SameCell(before[r, c], e.part[e.row, c]));
                            (equal ? again : replaced).Add(name);
                            if (addOnly && !equal) Fail($"{ifp}: the merge replaces base row {name} (--add-only)");
                            continue;
                        }
                        kept++;
                        if (r < after.RowCount && after.RowNames[r] == before.RowNames[r] && Enumerable.Range(0, before.ColumnCount).All(c => SameCell(before[r, c], after[r, c]))) unchanged++;
                        else Fail($"{ifp}: base row {name} changed");
                    }
                    int added = order.Count(n => !before.TryGetRowIndexByName(n, out _));
                    foreach (var n in order) {
                        var (p, pr) = expected[n];
                        if (!after.TryGetRowIndexByName(n, out int ar)) { Fail($"{ifp}: row {n} missing"); continue; }
                        var bad = p.ColumnNames.FirstOrDefault(c => !SameCell(p[pr, c], after[ar, c]));
                        if (bad != null) Fail($"{ifp}: row {n}: {bad} is '{after[ar, bad].DisplayableValue}', the part has '{p[pr, bad].DisplayableValue}'");
                    }
                    if (after.RowCount != before.RowCount + added) Fail($"{ifp}: {after.RowCount} rows, expected {before.RowCount} + {added}");
                    string Names(List<string> l) => l.Count == 0 ? "" : " (" + string.Join(", ", l) + ")";
                    outW.WriteLine($"{ifp}: columns {after.ColumnCount} unchanged; rows {before.RowCount} -> {after.RowCount}; {added} added, {replaced.Count} replaced{Names(replaced)}, {again.Count} merged before{Names(again)}; base rows unchanged {unchanged}/{kept}");
                    PrintRows(after, order);
                }
                if (errors.Count > 0) return 1;
            } else if (cmd == "actortype") {
                if (args.Length != 5) { outW.WriteLine("ERROR usage: actortype <recipe.yaml> <template.pcc> <look.pcc> <out.pcc>"); return 1; }
                var (templatePath, lookPath, outPath) = (args[2], args[3], Writable(args[4]));
                NotAnInput(outPath, args[1], templatePath, lookPath);
                if (File.Exists(outPath)) File.Delete(outPath);
                ActorTypeRecipe recipe;
                try { recipe = new YamlDotNet.Serialization.DeserializerBuilder().WithDuplicateKeyChecking().Build().Deserialize<ActorTypeRecipe>(File.ReadAllText(args[1])); }
                catch (YamlDotNet.Core.YamlException ex) { outW.WriteLine($"ERROR {Path.GetFileName(args[1])}: {ex.Message}"); return 1; }
                var inv = System.Globalization.CultureInfo.InvariantCulture;
                var errors = new List<string>();
                using var cache = new PackageCache();
                using var template = MEPackageHandler.OpenMEPackage(templatePath, forceLoadFromDisk: true);
                using var look = MEPackageHandler.OpenMEPackage(lookPath, forceLoadFromDisk: true);
                var tType = recipe?.template?.actorType == null ? null : template.FindExport(recipe.template.actorType);
                var lType = recipe?.look?.actorType == null ? null : look.FindExport(recipe.look.actorType);
                if (recipe?.name == null) errors.Add("the recipe has no name");
                if (tType == null) errors.Add($"template.actorType {recipe?.template?.actorType}: not an export of {Path.GetFileName(templatePath)}");
                if (lType == null) errors.Add($"look.actorType {recipe?.look?.actorType}: not an export of {Path.GetFileName(lookPath)}");
                if (tType != null && lType != null && tType.ClassName != lType.ClassName) errors.Add($"the template's actor type is a {tType.ClassName}, the look's a {lType.ClassName}");
                var keyUse = (recipe?.template?.keep ?? new()).Concat(recipe?.look?.take?.Keys ?? Enumerable.Empty<string>()).Concat(recipe?.set?.Keys ?? Enumerable.Empty<string>());
                foreach (var dup in keyUse.GroupBy(k => k, StringComparer.OrdinalIgnoreCase).Where(g => g.Count() > 1)) errors.Add($"{dup.Key} is listed more than once in keep, take and set");
                var under = recipe?.look?.moveUnder;
                if (under != null && (under.Equals(recipe.name, StringComparison.OrdinalIgnoreCase) || (recipe.look.moveRoots ?? new()).Contains(under, StringComparer.OrdinalIgnoreCase)))
                    errors.Add($"look.moveUnder {under}: also the actor type's name or a moveRoots tree");
                var takes = new List<(string name, ObjectProperty prop, IEntry entry)>();
                if (lType != null) {
                    var lProps = lType.GetProperties();
                    foreach (var (name, expected) in recipe.look.take ?? new()) {
                        if (lProps.FirstOrDefault(p => p.Name.Instanced.Equals(name, StringComparison.OrdinalIgnoreCase)) is not ObjectProperty op) { errors.Add($"take {name}: not an object property that {lType.InstancedFullPath} sets"); continue; }
                        var e = look.GetEntry(op.Value);
                        if (e == null) errors.Add($"take {name}: None in {lType.InstancedFullPath}");
                        else if (!e.InstancedFullPath.Equals(expected, StringComparison.OrdinalIgnoreCase)) errors.Add($"take {name}: names {e.InstancedFullPath}, the recipe expects {expected}");
                        else takes.Add((name, op, e));
                    }
                }
                if (errors.Count > 0) { foreach (var e in errors) outW.WriteLine("ERROR " + e); return 1; }
                var lTypeUIndex = lType.UIndex;
                using (var pcc = MEPackageHandler.CreateMemoryEmptyPackage(outPath, MEGame.LE1))
                {
                    var rop = new RelinkerOptionsPackage { Cache = cache };
                    var type = pcc.CreateExport(NameReference.FromInstancedString(recipe.name), tType.ClassName, null, indexed: false, cache: cache);
                    type.ObjectFlags = tType.ObjectFlags;
                    type.ExportFlags = 0;
                    var props = new PropertyCollection();
                    var tProps = tType.GetProperties();
                    var keep = new HashSet<string>(recipe.template.keep ?? new(), StringComparer.OrdinalIgnoreCase);
                    foreach (var name in keep.Where(k => !tProps.Any(p => p.Name.Instanced.Equals(k, StringComparison.OrdinalIgnoreCase)))) errors.Add($"keep {name}: {tType.InstancedFullPath} does not set it");
                    foreach (var p in tProps.Where(p => keep.Contains(p.Name.Instanced))) {
                        if (p is ObjectProperty op) {
                            var e = template.GetEntry(op.Value);
                            if (e is ExportEntry) { errors.Add($"keep {p.Name}: names the export {e.InstancedFullPath}; keep copies only plain values and imports"); continue; }
                            props.Add(e == null ? new ObjectProperty(0, p.Name) : new ObjectProperty(EntryImporter.GetOrAddCrossImportOrPackage(e.InstancedFullPath, template, pcc, rop), p.Name));
                        } else if (p is ArrayPropertyBase or StructProperty or DelegateProperty) errors.Add($"keep {p.Name}: a {p.PropType} is not supported");
                        else props.Add(p);
                    }
                    foreach (var (name, op, e) in takes) {
                        IEntry ported;
                        if (e is ImportEntry) ported = EntryImporter.GetOrAddCrossImportOrPackage(e.InstancedFullPath, look, pcc, rop);
                        else {
                            var parent = e.Parent?.UIndex == lTypeUIndex ? type : EntryExporter.PortParents(e, pcc, cache: cache);
                            var report = EntryImporter.ImportAndRelinkEntries(EntryImporter.PortingOption.CloneAllDependencies, (ExportEntry)e, pcc, parent, true, new RelinkerOptionsPackage { Cache = cache }, out ported);
                            foreach (var r in report) errors.Add($"take {name}: relink: {r.Message}");
                        }
                        props.AddOrReplaceProp(new ObjectProperty(ported, op.Name));
                    }
                    foreach (var (name, value) in recipe.set ?? new()) {
                        var info = GlobalUnrealObjectInfo.GetPropertyInfo(MEGame.LE1, name, tType.ClassName);
                        if (info == null) { errors.Add($"set {name}: {tType.ClassName} has no such property"); continue; }
                        Property p = info.Type switch {
                            PropertyType.IntProperty => int.TryParse(value, System.Globalization.NumberStyles.Integer, inv, out var i) ? new IntProperty(i, name) : null,
                            PropertyType.StringRefProperty => int.TryParse(value, System.Globalization.NumberStyles.Integer, inv, out var s) ? new StringRefProperty(s, name) : null,
                            PropertyType.FloatProperty => MeleMcp.Core.NumberText.TryFloat(value, out var f) ? new FloatProperty(f, name) : null,
                            PropertyType.BoolProperty => bool.TryParse(value, out var b) ? new BoolProperty(b, name) : null,
                            PropertyType.NameProperty => new NameProperty(NameReference.FromInstancedString(value), name),
                            PropertyType.StrProperty => new StrProperty(value, name),
                            PropertyType.ByteProperty when info.IsEnumProp() => GlobalUnrealObjectInfo.GetEnumValues(MEGame.LE1, info.Reference).FirstOrDefault(v => v.Instanced.Equals(value, StringComparison.OrdinalIgnoreCase)) is var ev && ev.Name != null
                                ? new EnumProperty(ev, info.Reference, MEGame.LE1, name) : null,
                            _ => null,
                        };
                        if (p == null) { errors.Add($"set {name}: '{value}' is not a value of its type ({info.Type}{(info.Reference != null ? " " + info.Reference : "")}), or the type is not supported"); continue; }
                        props.AddOrReplaceProp(p);
                    }
                    type.WriteProperties(props);
                    if (pcc.FindExport(lType.InstancedFullPath) != null) errors.Add($"{lType.InstancedFullPath}, the look's actor type, was copied in through a reference");
                    foreach (var d in type.GetAllDescendants().OfType<ExportEntry>()) d.ExportFlags &= ~LegendaryExplorerCore.Unreal.UnrealFlags.EExportFlags.ForcedExport;
                    var moved = new List<string>();
                    if (recipe.look.moveRoots?.Count > 0) {
                        if (recipe.look.moveUnder == null) errors.Add("look.moveRoots needs look.moveUnder");
                        else if (pcc.Exports.Any(e => e.Parent == null && e.ObjectName.Instanced.Equals(recipe.look.moveUnder, StringComparison.OrdinalIgnoreCase)))
                            errors.Add($"look.moveUnder {recipe.look.moveUnder}: the copy already has a top-level export of that name");
                        else {
                            var underPkg = pcc.CreatePackageExport(NameReference.FromInstancedString(recipe.look.moveUnder), null, forcedExport: false);
                            foreach (var root in recipe.look.moveRoots) {
                                var x = pcc.Exports.FirstOrDefault(e => e.Parent == null && e.ObjectName.Instanced.Equals(root, StringComparison.OrdinalIgnoreCase));
                                if (x == null) { errors.Add($"moveRoots {root}: not a top-level export of the copy"); continue; }
                                var subtree = x.GetAllDescendants().Prepend(x).ToList();
                                foreach (var i in subtree.OfType<ImportEntry>()) errors.Add($"moveRoots {root}: the import {i.InstancedFullPath} is under it and could not be found once moved");
                                x.Parent = underPkg;
                                foreach (var d in subtree.OfType<ExportEntry>()) d.ExportFlags &= ~LegendaryExplorerCore.Unreal.UnrealFlags.EExportFlags.ForcedExport;
                                moved.Add($"{root} ({subtree.Count} exports)");
                            }
                        }
                    }
                    var referencer = pcc.CreateExport("ObjectReferencer", "ObjectReferencer", null, indexed: true, cache: cache);
                    referencer.ObjectFlags = LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.LoadForClient | LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.LoadForServer | LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.LoadForEdit;
                    referencer.WriteProperty(new ArrayProperty<ObjectProperty>(new[] { new ObjectProperty(referencer), new ObjectProperty(type) }, "ReferencedObjects"));
                    if (errors.Count == 0) {
                        SavePackage(pcc, outPath);
                        outW.WriteLine($"{Path.GetFileName(outPath)}: exports {pcc.ExportCount}, imports {pcc.ImportCount}{(moved.Count > 0 ? $"; moved under {recipe.look.moveUnder}: {string.Join(", ", moved)}" : "")}");
                        foreach (var x in pcc.Exports.Where(e => e.Parent == null)) outW.WriteLine($"top\t{x.UIndex}\t{x.ClassName}\t{x.InstancedFullPath}\t{(x.IsForcedExport ? "forced" : "not forced")}\t{x.GetAllDescendants().Count} below");
                        foreach (var p in type.GetProperties()) outW.WriteLine($"{type.ObjectName.Instanced}\t{p.Name.Instanced}\t{PropText(p, pcc)}");
                    }
                }
                if (errors.Count > 0) {
                    foreach (var e in errors) outW.WriteLine("ERROR " + e);
                    if (File.Exists(outPath)) File.Delete(outPath);
                    return 1;
                }
            } else if (cmd == "pkgcheck") {
                var likes = new List<string>(); var allowed = new HashSet<string>(StringComparer.OrdinalIgnoreCase); var forbidden = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                for (int i = 2; i < args.Length; i += 2) {
                    if (args[i] is not ("--like" or "--allow-import" or "--forbid-root")) { outW.WriteLine($"ERROR unknown option {args[i]}"); return 1; }
                    if (i + 1 == args.Length) { outW.WriteLine($"ERROR {args[i]} needs a value"); return 1; }
                    if (args[i] == "--like") likes.Add(args[i + 1]);
                    else if (args[i] == "--allow-import") allowed.Add(args[i + 1]);
                    else forbidden.Add(args[i + 1]);
                }
                using var pcc = MEPackageHandler.OpenMEPackage(args[1], forceLoadFromDisk: true);
                using var localCache = caches == null ? new PackageCache() : null;
                if (caches == null)
                {
                    try { MeleMcp.Core.GamePaths.LoadedFiles(pcc.Game); } catch { /* fake install */ }
                }
                int errs = 0;
                void Err(string m) { outW.WriteLine("ERROR " + m); errs++; }
                var report = new ReferenceCheckPackage();
                EntryChecker.CheckReferences(report, pcc, LegendaryExplorerCore.Localization.LECLocalizationShim.NonLocalizedStringConverter, Path.GetFileName(args[1]));
                foreach (var m in report.GetBlockingErrors().Concat(report.GetSignificantIssues())) Err($"refs: {m.Entry?.InstancedFullPath}: {m.Message}");
                foreach (var g in pcc.Exports.GroupBy(x => x.InstancedFullPath, StringComparer.OrdinalIgnoreCase).Where(g => g.Count() > 1))
                    Err($"export path {g.Key}: held by {string.Join(", ", g.Select(x => "#" + x.UIndex))}");
                // LEC's GetBrokenMaterials, for every Material subclass (it reads only the class Material itself)
                var paramSets = new Dictionary<StaticParameterSet, List<ExportEntry>>();
                int materials = 0;
                foreach (var x in pcc.Exports) {
                    StaticParameterSet set = null;
                    if (x.IsA("Material")) { materials++; set = (StaticParameterSet)ObjectBinary.From<Material>(x).SM3MaterialResource.ID; }
                    else if (x.IsA("MaterialInstance")) { materials++; if (x.GetProperty<BoolProperty>("bHasStaticPermutationResource")) set = ObjectBinary.From<MaterialInstance>(x).SM3StaticParameterSet; }
                    if (set == null) continue;
                    if (!paramSets.TryGetValue(set, out var list)) paramSets[set] = list = new();
                    list.Add(x);
                }
                var noShaders = paramSets.Keys.ToHashSet();
                if (pcc.FindExport("SeekFreeShaderCache") is ExportEntry localShaderCache)
                    foreach ((StaticParameterSet key, _) in localShaderCache.GetBinaryData<ShaderCache>().MaterialShaderMaps) noShaders.Remove(key);
                if (noShaders.Count > 0)
                {
                    if (caches != null) caches.RemoveGlobalShaderParamSets(noShaders, pcc.Game);
                    else LegendaryExplorerCore.Shaders.RefShaderCacheReader.RemoveStaticParameterSetsThatAreInTheGlobalCache(noShaders, pcc.Game);
                }
                foreach (var x in noShaders.SelectMany(k => paramSets[k])) Err($"shaders: {x.InstancedFullPath} ({x.ClassName}) has no shaders in the package or in the game's RefShaderCache");
                var likeKeys = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                foreach (var path in likes) {
                    if (caches != null) {
                        likeKeys.UnionWith(caches.GetLikeKeys(path));
                    } else {
                        using var r = SessionCaches.OpenPartialFromMemory(path, static _ => false);
                        foreach (var x in r.Exports) likeKeys.Add(x.InstancedFullPath + "|" + x.ClassName);
                        foreach (var x in r.Imports) likeKeys.Add(x.InstancedFullPath + "|" + x.ClassName);
                    }
                }
                var classes = GlobalUnrealObjectInfo.GetClasses(pcc.Game);
                int checkedImports = 0;
                string Root(IEntry e) { while (e.Parent != null) e = e.Parent; return e.ObjectName.Instanced; }
                string ClassPackage(ExportEntry x) => x.Class switch {
                    null => "Core",
                    ExportEntry c when c.Parent == null => Path.GetFileNameWithoutExtension(x.FileRef.FilePath),
                    IEntry c => Root(c),
                };
                var pkgDir = Path.GetDirectoryName(pcc.FilePath);
                SessionCaches.PkgCheckScope scope = caches != null ? caches.BeginPkgCheckScope(pcc.Game, pkgDir) : default;
                HashSet<string> localFiles = null;
                if (caches == null && !string.IsNullOrEmpty(pkgDir) && Directory.Exists(pkgDir))
                    localFiles = new HashSet<string>(Directory.GetFiles(pkgDir), StringComparer.OrdinalIgnoreCase);
                foreach (var i in pcc.Imports) {
                    if (forbidden.Contains(Root(i))) Err($"import {i.InstancedFullPath}: its root {Root(i)} is forbidden");
                    if (i.ClassName == "Package") continue;
                    checkedImports++;
                    SessionCaches.ResolvedImportSummary res;
                    if (caches != null) {
                        res = caches.ResolveImportCached(in scope, i, ClassPackage);
                    } else {
                        var resolved = EntryImporter.ResolveImport(i, localCache, unsafeLoad: true, localDirFiles: localFiles);
                        res = resolved == null
                            ? new SessionCaches.ResolvedImportSummary(false, null, null, null)
                            : new SessionCaches.ResolvedImportSummary(true, resolved.ClassName, ClassPackage(resolved), Path.GetFileName(resolved.FileRef.FilePath));
                    }
                    if (allowed.Contains(i.InstancedFullPath)) { outW.WriteLine($"note: allowed import {i.InstancedFullPath} ({i.ClassName}): {(!res.Found ? "not found" : "found in " + res.FileName)}"); continue; }
                    if (i.ClassName == "Class") {
                        if (!res.Found && !(classes.TryGetValue(i.ObjectName.Name, out var ci) && Path.GetFileNameWithoutExtension(ci.pccPath.Replace('\\', '/')).Equals(Root(i), StringComparison.OrdinalIgnoreCase)))
                            Err($"class {i.InstancedFullPath}: not found");
                        continue;
                    }
                    if (!res.Found) Err($"import {i.InstancedFullPath} ({i.ClassName}): not found");
                    else if (!res.ClassName.Equals(i.ClassName, StringComparison.OrdinalIgnoreCase) || !res.ClassPackage.Equals(i.PackageFile, StringComparison.OrdinalIgnoreCase))
                        Err($"import {i.InstancedFullPath} ({i.PackageFile}.{i.ClassName}): found in {res.FileName} as a {res.ClassPackage}.{res.ClassName}");
                    if (likes.Count > 0 && !likeKeys.Contains(i.InstancedFullPath + "|" + i.ClassName)) Err($"import {i.InstancedFullPath} ({i.ClassName}): in none of the --like packages with this class");
                }
                foreach (var x in pcc.Exports.Where(x => x.Parent == null && forbidden.Contains(x.ObjectName.Instanced))) Err($"export {x.InstancedFullPath}: a forbidden root");
                outW.WriteLine($"pkgcheck {Path.GetFileName(args[1])}: exports {pcc.ExportCount}, imports {pcc.ImportCount} ({checkedImports} checked), materials {materials}, errors {errs}");
                if (errs > 0) return 1;
            } else if (cmd == "pkglist") {
                // pkglist <pcc> [<pcc>...]: one tab-separated line per export (UIndex, class, instanced full path, F if forced,
                // object flags in hex, data size, a Texture2D's TextureFileCacheName) and per import.
                if (args.Length < 2) { outW.WriteLine("ERROR usage: pkglist <pcc> [<pcc>...]"); return 1; }
                bool multi = args.Length > 2;
                for (int ai = 1; ai < args.Length; ai++) {
                    if (multi) outW.WriteLine($"=== {args[ai]}");
                    // Only Texture2D exports need their data loaded (for TextureFileCacheName); all other columns come from tables.
                    using var pcc = SessionCaches.OpenPartialFromMemory(args[ai], static x => x.ClassName == "Texture2D");
                    foreach (var x in pcc.Exports)
                        outW.WriteLine($"{x.UIndex}\t{x.ClassName}\t{x.InstancedFullPath}\t{(x.IsForcedExport ? "F" : "-")}\t{(ulong)x.ObjectFlags:X}\t{x.DataSize}\t{(x.ClassName == "Texture2D" ? x.GetProperty<NameProperty>("TextureFileCacheName")?.Value.Instanced : "")}");
                    foreach (var i in pcc.Imports) outW.WriteLine($"{i.UIndex}\t{i.ClassName}\t{i.InstancedFullPath}");
                }
            } else if (cmd == "morphface") {
                var a = args.Skip(1).ToList();
                string Opt(string name) { int i = a.IndexOf(name); if (i < 0) return null; var v = i + 1 < a.Count ? a[i + 1] : null; a.RemoveRange(i, Math.Min(2, a.Count - i)); return v ?? ""; }
                var (micPath, wantSha) = (Opt("--mic"), Opt("--sha1"));
                if (a.Count != 4 || micPath == "" || wantSha == "") { outW.WriteLine("usage: morphface <donor.pcc> <donorFace> <pcc> <face> [--mic <path>] [--sha1 <hex>]"); return 1; }
                var (donorPath, donorName, path, faceName) = (a[0], a[1], Writable(a[2]), a[3]);
                using var donorPkg = MEPackageHandler.OpenMEPackage(donorPath, forceLoadFromDisk: true);
                var errors = new List<string>();
                int Stop() { foreach (var e in errors) outW.WriteLine("ERROR " + e); return 1; }
                var donor = donorPkg.FindExport(donorName);
                if (donor?.ClassName != "BioMorphFace") { errors.Add($"{donorName}: no BioMorphFace export with this path in {Path.GetFileName(donorPath)}"); return Stop(); }
                var dLook = FaceLook.Read(donor);
                if (dLook.Lods.Length < 2) { errors.Add($"{donorName}: {dLook.Lods.Length} LODs in its binary, LOD0 and LOD1 needed"); return Stop(); }
                var dSha = dLook.Sha1();
                if (wantSha != null && !dSha.Equals(wantSha, StringComparison.OrdinalIgnoreCase)) errors.Add($"{donorName}: its look is {dSha}, not the {wantSha} asked for (a mod changed {Path.GetFileName(donorPath)}?)");
                using (var pcc = MEPackageHandler.OpenMEPackage(path, forceLoadFromDisk: true)) {
                    var face = pcc.FindExport(faceName);
                    if (face?.ClassName != "BioMorphFace") { errors.Add($"{faceName}: no BioMorphFace export with this path in {Path.GetFileName(path)}"); return Stop(); }
                    var mic = micPath == null ? null : pcc.FindExport(micPath);
                    if (micPath != null && mic?.GetProperty<ArrayProperty<StructProperty>>("VectorParameterValues") == null) errors.Add($"--mic {micPath}: no material instance with parameters at this path");
                    var over = face.GetProperty<ObjectProperty>("m_oMaterialOverrides")?.ResolveToEntry(pcc) as ExportEntry;
                    if (over?.ClassName != "BioMaterialOverride") errors.Add($"{faceName}: m_oMaterialOverrides is no BioMaterialOverride export of this package");
                    var dHead = FaceLook.BaseHead(donor);
                    var head = FaceLook.BaseHead(face);
                    if (dHead == null || head == null) errors.Add("m_oBaseHead: both faces need a SkeletalMesh export in their own package");
                    else foreach (int l in new[] { 0, 1 }) {
                        if (l >= dHead.LODModels.Length || l >= head.LODModels.Length) { errors.Add($"the base heads need a LOD{l}"); continue; }
                        var (dv, v) = (dHead.LODModels[l].VertexBufferGPUSkin.VertexData, head.LODModels[l].VertexBufferGPUSkin.VertexData);
                        if (dv.Length != v.Length || dLook.Lods[l].Length != v.Length) { errors.Add($"LOD{l}: {dv.Length} verts on the donor's base head, {v.Length} on this one, {dLook.Lods[l].Length} in the donor's face"); continue; }
                        int off = Enumerable.Range(0, v.Length).Count(i => (dv[i].Position - v[i].Position).Length() > 0.001f);
                        if (off > 0) errors.Add($"LOD{l}: {off} of {v.Length} verts of the two base heads differ: not the same head, or not the same order");
                    }
                    if (errors.Count > 0) return Stop();
                    var bin = ObjectBinary.From<BmfBinary>(face);
                    if (bin.LODs.Length < 2) errors.Add($"{faceName}: {bin.LODs.Length} LODs in its binary, LOD0 and LOD1 needed");
                    var props = face.GetProperties();
                    var skel = props.GetProp<ArrayProperty<StructProperty>>("m_aFinalSkeleton");
                    if (skel == null) { errors.Add($"{faceName}: no m_aFinalSkeleton"); return Stop(); }
                    var names = skel.Select(s => s.GetProp<NameProperty>("nName").Value.Instanced).ToHashSet(StringComparer.OrdinalIgnoreCase);
                    if (!names.SetEquals(dLook.Bones.Keys)) errors.Add($"m_aFinalSkeleton: the bones differ: {string.Join(", ", names.Except(dLook.Bones.Keys, StringComparer.OrdinalIgnoreCase).Concat(dLook.Bones.Keys.Except(names, StringComparer.OrdinalIgnoreCase)))}");
                    foreach (var n in dLook.Params.OneSided(FaceParams.Read(over, false))) errors.Add($"{over.InstancedFullPath}: parameter {n} is not on both sides");
                    if (mic != null) foreach (var n in dLook.Params.OneSided(FaceParams.Read(mic, true))) errors.Add($"{mic.InstancedFullPath}: parameter {n} is not on both sides");
                    if (errors.Count > 0) return Stop();
                    int moved = Enumerable.Range(0, dLook.Lods[0].Length).Count(i => (dLook.Lods[0][i] - head.LODModels[0].VertexBufferGPUSkin.VertexData[i].Position).Length() > 0.001f);
                    bin.LODs[0] = dLook.Lods[0];
                    bin.LODs[1] = dLook.Lods[1];
                    foreach (var s in skel) {
                        var (p, d) = (s.GetProp<StructProperty>("vPos"), dLook.Bones[s.GetProp<NameProperty>("nName").Value.Instanced]);
                        p.GetProp<FloatProperty>("X").Value = d[0]; p.GetProp<FloatProperty>("Y").Value = d[1]; p.GetProp<FloatProperty>("Z").Value = d[2];
                    }
                    face.WritePropertiesAndBinary(props, bin);
                    int Texture(string objectName) {
                        var t = pcc.Exports.Where(e => e.ClassName == "Texture2D" && e.ObjectName.Instanced.Equals(objectName, StringComparison.OrdinalIgnoreCase)).ToList();
                        if (t.Count != 1) errors.Add($"texture {objectName}: {t.Count} Texture2D exports of this name in {Path.GetFileName(path)}, one needed");
                        return t.Count == 1 ? t[0].UIndex : 0;
                    }
                    dLook.Params.WriteTo(over, false, Texture, errors);
                    if (mic != null) dLook.Params.WriteTo(mic, true, Texture, errors);
                    if (errors.Count > 0) return Stop();
                    SavePackage(pcc);
                    outW.WriteLine($"{Path.GetFileName(path)}: {face.InstancedFullPath} now looks like {donor.ObjectName.Instanced}: {moved} of {dLook.Lods[0].Length} LOD0 verts off the base head, {skel.Count} bones, {dLook.Params.Colors.Count} colors, {dLook.Params.Scalars.Count} scalars, {dLook.Params.Textures.Count} texture(s){(mic != null ? ", the same on " + mic.ObjectName.Instanced : "")}");
                }
                using var saved = MEPackageHandler.OpenMEPackage(path, forceLoadFromDisk: true);
                var back = saved.FindExport(faceName);
                var sha = FaceLook.Read(back).Sha1();
                if (sha != dSha) errors.Add($"read back: {faceName} has the look {sha}, the donor {dSha}");
                if (micPath != null && FaceParams.Read(saved.FindExport(micPath), true).Text() != dLook.Params.Text()) errors.Add($"read back: {micPath} differs from the donor's parameters");
                if (errors.Count > 0) return Stop();
                outW.WriteLine($"look sha1 {sha}");
            } else if (cmd == "gfxpackage") {
                var errors = new List<string>();
                const string usage = "gfxpackage <src.pcc> <movie> <out.pcc> [--raw-data <file>] [--copy-textures] [--add-texture <name> <like>]... [--texture <name> <png|#RRGGBB>]...";
                if (args.Length < 4) { outW.WriteLine("ERROR usage: " + usage); return 1; }
                var (srcPath, moviePath, outPath) = (args[1], args[2], Writable(args[3]));
                var copyAll = false;
                string rawPath = null;
                var replace = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
                var adds = new List<(string Name, string Like)>();
                for (int i = 4; i < args.Length; i++) {
                    if (args[i] == "--copy-textures") copyAll = true;
                    else if (args[i] == "--raw-data" && i + 1 < args.Length) { if (rawPath != null) errors.Add("--raw-data: given twice"); rawPath = args[++i]; }
                    else if (args[i] == "--texture" && i + 2 < args.Length) { if (!replace.TryAdd(args[i + 1], args[i + 2])) errors.Add($"--texture {args[i + 1]}: given twice"); i += 2; }
                    else if (args[i] == "--add-texture" && i + 2 < args.Length) { adds.Add((args[i + 1], args[i + 2])); i += 2; }
                    else errors.Add(args[i] switch {
                        "--texture" => "--texture needs a texture name and a PNG or #RRGGBB",
                        "--add-texture" => "--add-texture needs a new texture name and the referenced texture it copies",
                        "--raw-data" => "--raw-data needs a file",
                        _ => $"unknown option {args[i]}",
                    });
                }
                NotAnInput(outPath, new[] { srcPath, rawPath }.Concat(replace.Values.Where(v => !v.StartsWith('#'))).Where(p => p != null).ToArray());
                if (rawPath != null && !File.Exists(rawPath)) errors.Add($"--raw-data {rawPath}: no such file");
                foreach (var (name, v) in replace)
                    if (v.StartsWith('#') ? v.Length != 7 || !int.TryParse(v[1..], System.Globalization.NumberStyles.HexNumber, null, out _) : !File.Exists(v))
                        errors.Add($"--texture {name}: {v} is neither a PNG file nor a colour #RRGGBB");
                foreach (var dup in adds.GroupBy(a => a.Name, StringComparer.OrdinalIgnoreCase).Where(g => g.Count() > 1))
                    errors.Add($"--add-texture {dup.Key}: given twice");
                if (errors.Count > 0) { foreach (var e in errors) outW.WriteLine("ERROR " + e); return 1; }
                if (File.Exists(outPath)) File.Delete(outPath);
                using var src = MEPackageHandler.OpenMEPackage(srcPath, forceLoadFromDisk: true);
                var movie = src.FindExport(moviePath);
                if (movie == null || movie.ClassName != "GFxMovieInfo") { outW.WriteLine($"ERROR {moviePath}: not a GFxMovieInfo export of {Path.GetFileName(srcPath)}"); return 1; }
                var mProps = movie.GetProperties();
                var srcRaw = mProps.GetProp<ImmutableByteArrayProperty>("RawData")?.Bytes;
                var raw = rawPath != null ? File.ReadAllBytes(rawPath) : srcRaw;
                var refEntries = (mProps.GetProp<ArrayProperty<ObjectProperty>>("References") ?? new ArrayProperty<ObjectProperty>("References")).Select(r => src.GetEntry(r.Value)).ToList();
                if (srcRaw == null) errors.Add($"{moviePath}: no RawData");
                if (movie.GetBinaryData().Length > 0) errors.Add($"{moviePath}: {movie.GetBinaryData().Length} bytes of binary data after the properties, which this command does not copy");
                foreach (var p in mProps.Where(p => p.Name.Instanced is not ("RawData" or "References") && p is ObjectProperty or ArrayPropertyBase or StructProperty))
                    errors.Add($"{moviePath}: property {p.Name.Instanced} is not copied by this command");
                bool IsRef(string n) => refEntries.Any(e => e != null && e.ObjectName.Instanced.Equals(n, StringComparison.OrdinalIgnoreCase));
                foreach (var (name, like) in adds) {
                    if (IsRef(name)) errors.Add($"--add-texture {name}: the movie already references a texture of that name");
                    var l = refEntries.FirstOrDefault(e => e != null && e.ObjectName.Instanced.Equals(like, StringComparison.OrdinalIgnoreCase));
                    if (l is not ExportEntry { ClassName: "Texture2D" }) errors.Add($"--add-texture {name}: {like} is not a Texture2D export the movie references");
                }
                foreach (var name in replace.Keys.Where(n => !IsRef(n) && !adds.Any(a => a.Name.Equals(n, StringComparison.OrdinalIgnoreCase))))
                    errors.Add($"--texture {name}: not a texture the movie references or --add-texture adds");
                foreach (var dup in refEntries.Where(e => e != null).GroupBy(e => e.ObjectName.Instanced, StringComparer.OrdinalIgnoreCase).Where(g => g.Count() > 1))
                    errors.Add($"the movie references two objects named {dup.Key}: their top-level copies would share a path");
                if (errors.Count > 0) { foreach (var e in errors) outW.WriteLine("ERROR " + e); return 1; }
                using (var pcc = MEPackageHandler.CreateMemoryEmptyPackage(outPath, game))
                {
                    using var cache = new PackageCache();
                    var copy = pcc.CreateExport(movie.ObjectName, movie.ClassName, null, indexed: false, cache: cache);
                    copy.ObjectFlags = movie.ObjectFlags;
                    copy.ExportFlags = 0;
                    ExportEntry CopyTexture(ExportEntry e) {
                        var report = EntryImporter.ImportAndRelinkEntries(EntryImporter.PortingOption.CloneAllDependencies, e, pcc, null, true, new RelinkerOptionsPackage { Cache = cache }, out var ported);
                        foreach (var r in report) errors.Add($"{e.InstancedFullPath}: relink: {r.Message}");
                        var tex = (ExportEntry)ported;
                        tex.ExportFlags &= ~LegendaryExplorerCore.Unreal.UnrealFlags.EExportFlags.ForcedExport;
                        return tex;
                    }
                    string ReplaceImage(ExportEntry tex, string name, string v) {
                        if (tex.ClassName != "Texture2D") { errors.Add($"--texture {name}: a {tex.ClassName}, not a Texture2D"); return null; }
                        var neverStream = tex.GetProperty<BoolProperty>("NeverStream")?.Value == true;
                        var t2d = new Texture2D(tex);
                        var (w, h) = (t2d.Mips[0].width, t2d.Mips[0].height);
                        var px = new byte[w * h * 4];
                        if (v.StartsWith('#')) {
                            var c = Convert.ToInt32(v[1..], 16);
                            for (int i = 0; i < px.Length; i += 4) { px[i] = (byte)c; px[i + 1] = (byte)(c >> 8); px[i + 2] = (byte)(c >> 16); px[i + 3] = 255; }
                        } else {
                            using var png = SixLabors.ImageSharp.Image.Load<SixLabors.ImageSharp.PixelFormats.Bgra32>(v);
                            if (png.Width != w || png.Height != h) { errors.Add($"--texture {name}: {v} is {png.Width}x{png.Height}, the texture {w}x{h}"); return null; }
                            png.CopyPixelDataTo(px);
                        }
                        var img = LegendaryExplorerCore.Textures.Image.LoadFromRaw(px, LegendaryExplorerCore.Textures.PixelFormat.ARGB, w, h);
                        foreach (var m in t2d.Replace(img, tex.GetProperties(), isPackageStored: true)) outW.WriteLine($"note: --texture {name}: {m}");
                        if (neverStream) {
                            var tp = tex.GetProperties();
                            tp.AddOrReplaceProp(new BoolProperty(true, "NeverStream"));
                            tex.WriteProperties(tp);
                        }
                        return $"{v} ({w}x{h}, {tex.GetProperty<EnumProperty>("Format")?.Value.Instanced})";
                    }
                    var added = new List<(string Name, ExportEntry Tex)>();
                    foreach (var (name, like) in adds) {
                        var tex = CopyTexture((ExportEntry)refEntries.First(e => e != null && e.ObjectName.Instanced.Equals(like, StringComparison.OrdinalIgnoreCase)));
                        tex.ObjectName = new NameReference(name);
                        added.Add((name, tex));
                    }
                    var refs = new ArrayProperty<ObjectProperty>("References");
                    var how = new List<string>();
                    foreach (var e in refEntries) {
                        if (e == null) { refs.Add(new ObjectProperty(0)); how.Add("None"); continue; }
                        var name = e.ObjectName.Instanced;
                        var wantCopy = copyAll || replace.ContainsKey(name);
                        if (!wantCopy || e is ImportEntry) {
                            if (wantCopy) errors.Add($"{e.InstancedFullPath}: an import in {Path.GetFileName(srcPath)}, so it cannot be copied");
                            var classPkg = e switch {
                                ImportEntry ie => ie.PackageFile,
                                ExportEntry { Class: null } => "Core",
                                ExportEntry { Class.Parent: null } => Path.GetFileNameWithoutExtension(srcPath),
                                ExportEntry x => x.Class.Parent.ObjectName.Instanced,
                                _ => "Core",
                            };
                            refs.Add(new ObjectProperty(pcc.GetEntryOrAddImport(e.InstancedFullPath, e.ClassName, classPkg)));
                            how.Add($"{name}\timport\t{e.InstancedFullPath}");
                            continue;
                        }
                        var tex = CopyTexture((ExportEntry)e);
                        refs.Add(new ObjectProperty(tex));
                        if (!replace.TryGetValue(name, out var v)) { how.Add($"{name}\tcopy\t{e.InstancedFullPath}"); continue; }
                        if (ReplaceImage(tex, name, v) is { } what) how.Add($"{name}\treplaced\t{what}");
                    }
                    foreach (var (name, tex) in added) {
                        refs.Add(new ObjectProperty(tex));
                        var like = adds.First(a => a.Name == name).Like;
                        if (!replace.TryGetValue(name, out var v)) { how.Add($"{name}\tadded\ta copy of {like}"); continue; }
                        if (ReplaceImage(tex, name, v) is { } what) how.Add($"{name}\tadded\t{what}, from {like}");
                    }
                    mProps.AddOrReplaceProp(refs);
                    if (rawPath != null) mProps.AddOrReplaceProp(new ImmutableByteArrayProperty(raw, "RawData"));
                    copy.WriteProperties(mProps);
                    if (errors.Count == 0) {
                        SavePackage(pcc, outPath);
                        string Sha1(byte[] b) => Convert.ToHexString(System.Security.Cryptography.SHA1.HashData(b)).ToLowerInvariant();
                        outW.WriteLine($"{Path.GetFileName(outPath)}: movie {copy.InstancedFullPath}, RawData {raw.Length} bytes, sha1 {Sha1(raw)}"
                                          + (rawPath != null ? $" (from {Path.GetFileName(rawPath)}; the source's sha1 {Sha1(srcRaw)})" : "")
                                          + $"; exports {pcc.ExportCount}, imports {pcc.ImportCount}");
                        foreach (var line in how) outW.WriteLine("reference\t" + line);
                    }
                }
                if (errors.Count > 0) {
                    foreach (var e in errors) outW.WriteLine("ERROR " + e);
                    if (File.Exists(outPath)) File.Delete(outPath);
                    return 1;
                }
            } else if (cmd == "snd") {
                var filters = args.Skip(2).ToArray();
                using var pcc = SessionCaches.OpenPartialFromMemory(args[1], x => x.ClassName == "SoundNodeWave" && filters.Any(f => x.ObjectName.Instanced.Contains(f, StringComparison.OrdinalIgnoreCase)));
                foreach (var e in pcc.Exports.Where(x => x.ClassName == "SoundNodeWave" && filters.Any(f => x.ObjectName.Instanced.Contains(f, StringComparison.OrdinalIgnoreCase)))) {
                    var bin = ObjectBinary.From<SoundNodeWave>(e);
                    outW.WriteLine($"== {e.UIndex} {e.InstancedFullPath} raw={bin.RawData.Length}");
                    try {
                        var bp = LegendaryExplorerCore.Sound.ISACT.ISACTHelper.GetPairedBanks(bin.RawData);
                        foreach (var (tag, bank) in new[]{("ICB", bp.ICBBank), ("ISB", bp.ISBBank)}) {
                            foreach (var c in bank.GetAllBankChunks()) {
                                if (c.ChunkName == "data") { outW.WriteLine($"  {tag} data {c.RawData?.Length} bytes head={System.Text.Encoding.ASCII.GetString(c.RawData.Take(4).ToArray())}"); continue; }
                                var str = string.Join(", ", c.GetType().GetFields(System.Reflection.BindingFlags.Public|System.Reflection.BindingFlags.Instance).Where(f => f.Name is not ("RawData" or "Parent" or "SubChunks" or "BankSubChunkMap" or "ChunkName")).Select(f => f.Name + "=" + f.GetValue(c)).Concat(c.GetType().GetProperties(System.Reflection.BindingFlags.Public|System.Reflection.BindingFlags.Instance|System.Reflection.BindingFlags.DeclaredOnly).Where(pp => pp.GetIndexParameters().Length==0 && pp.Name is not ("SampleData" or "Parent")).Select(pp => { try { return pp.Name + "=" + pp.GetValue(c); } catch { return pp.Name + "=?"; } })));
                                if (c.ChunkName is "LIST" or "loop" or "sinf" or "chnk" or "cmpi" or "titl" or "trks" or "prel" or "stri" or "snde" || str.Contains("loop", StringComparison.OrdinalIgnoreCase))
                                    outW.WriteLine($"  {tag} {c.ChunkName}: {str}");
                            }
                        }
                    } catch (Exception ex) { outW.WriteLine("  parse error " + ex.Message); }
                }
            } else if (cmd == "wwise") {
                int bankUi = int.Parse(args[2]);
                using var pcc = SessionCaches.OpenPartialFromMemory(args[1], x => x.UIndex == bankUi);
                var exp = pcc.GetUExport(bankUi);
                var bank = ObjectBinary.From<WwiseBankParsed>(exp);
                outW.WriteLine($"bank {exp.InstancedFullPath} id={bank.ID} embedded={bank.EmbeddedFiles.Count} hirc={bank.HIRCObjects.Count}");
                var dumpDir = GetEnv("WEMDIR") is { } wemDir && !string.IsNullOrEmpty(wemDir) ? Writable(wemDir) : null;
                var dumpIds = (GetEnv("WEMIDS") ?? "").Split(',', StringSplitOptions.RemoveEmptyEntries).Select(uint.Parse).ToHashSet();
                foreach (var kv in bank.EmbeddedFiles) { if (dumpDir != null && dumpIds.Contains(kv.Key)) MeleMcp.Core.AtomicFile.WriteAllBytes(Path.Combine(dumpDir, kv.Key + ".wem"), kv.Value); }
                foreach (var g in bank.HIRCObjects.Values.GroupBy(h => h.Type)) outW.WriteLine($"  hirc {g.Key} x{g.Count()}");
                var map = new Dictionary<uint, WwiseBankParsed.HIRCObject>(); foreach (var kv in bank.HIRCObjects) map[kv.Key] = kv.Value;
                foreach (var a in args.Skip(3)) {
                    uint evId = unchecked((uint)int.Parse(a));
                    outW.WriteLine($"event {a} -> {evId}");
                    if (!map.TryGetValue(evId, out var ev) || ev is not WwiseBankParsed.Event e2) { outW.WriteLine("  not found"); continue; }
                    foreach (var actId in e2.EventActions) {
                        if (map.TryGetValue(actId, out var act) && act is WwiseBankParsed.EventAction ea) {
                            outW.WriteLine($"  action {actId} type={ea.ActionType} target={ea.ReferencedObjectID}");
                            var stack = new Stack<uint>(); stack.Push(ea.ReferencedObjectID); var seen = new HashSet<uint>();
                            while (stack.Count > 0) {
                                var id = stack.Pop(); if (!seen.Add(id)) continue;
                                if (!map.TryGetValue(id, out var o)) { outW.WriteLine($"    {id} not in bank"); continue; }
                                var u = o.unparsed ?? Array.Empty<byte>();
                                string extra = "";
                                if (o.Type == HIRCType.SoundSXFSoundVoice && u.Length > 13) {
                                    uint src = BitConverter.ToUInt32(u, 5); uint memsize = BitConverter.ToUInt32(u, 9); byte stype = u[4];
                                    extra = $" streamType={stype} sourceID={src} inMemSize={memsize} embedded={bank.EmbeddedFiles.ContainsKey(src)}";
                                }
                                outW.WriteLine($"    obj {id} {o.Type} len={u.Length}{extra} head={Convert.ToHexString(u.Take(24).ToArray())}");
                                if (o.Type is HIRCType.RandomOrSequenceContainer or HIRCType.SwitchContainer or HIRCType.BlendContainer) {
                                    for (int i = 0; i + 4 <= u.Length; i++) { var cand = BitConverter.ToUInt32(u, i); if (cand != id && map.ContainsKey(cand) && map[cand].Type == HIRCType.SoundSXFSoundVoice) stack.Push(cand); }
                                }
                            }
                        }
                    }
                }
            } else if (cmd == "swf") {
                // swf <pcc> <outDir> [movie]: each GFx movie's RawData (or only that movie's, by path) as <name>.gfx
                using var pcc = SessionCaches.OpenPartialFromMemory(args[1], x => x.ClassName == "GFxMovieInfo" && (args.Length < 4 || x.InstancedFullPath.Equals(args[3], StringComparison.OrdinalIgnoreCase)));
                var movies = pcc.Exports.Where(x => x.ClassName == "GFxMovieInfo" && (args.Length < 4 || x.InstancedFullPath.Equals(args[3], StringComparison.OrdinalIgnoreCase))).ToList();
                if (args.Length >= 4 && movies.Count != 1) { outW.WriteLine($"ERROR {args[3]}: {movies.Count} GFxMovieInfo exports of that path"); return 1; }
                foreach (var e in movies) {
                    var rd = e.GetProperty<LegendaryExplorerCore.Unreal.ImmutableByteArrayProperty>("RawData");
                    var bytes = rd?.Bytes;
                    if (bytes == null) { var ap = e.GetProperty<ArrayProperty<ByteProperty>>("RawData"); if (ap != null) bytes = ap.Select(b => b.Value).ToArray(); }
                    if (bytes == null) continue;
                    var outp = Writable(Path.Combine(args[2], e.ObjectName.Instanced + ".gfx"));
                    MeleMcp.Core.AtomicFile.WriteAllBytes(outp, bytes);
                    outW.WriteLine($"{e.UIndex}\t{e.InstancedFullPath}\t{bytes.Length}");
                }
            } else if (cmd == "reflect") {
                // reflect <namespacePrefix>: public types and members of LEC in that namespace
                var asm = typeof(MEPackageHandler).Assembly;
                foreach (var t in asm.GetTypes().Where(t => t.FullName.Contains(args[1])).OrderBy(t => t.FullName)) {
                    outW.WriteLine("T " + t.FullName + (t.BaseType != null ? " : " + t.BaseType.Name : ""));
                    foreach (var m in t.GetMembers(System.Reflection.BindingFlags.Public|System.Reflection.BindingFlags.Instance|System.Reflection.BindingFlags.Static|System.Reflection.BindingFlags.DeclaredOnly))
                        if (m is System.Reflection.MethodInfo mi && !mi.IsSpecialName) outW.WriteLine("   M " + (mi.IsStatic?"static ":"") + mi.ReturnType.Name + " " + mi.Name + "(" + string.Join(", ", mi.GetParameters().Select(pp => pp.ParameterType.Name + " " + pp.Name)) + ")");
                        else if (m is System.Reflection.FieldInfo fi) outW.WriteLine("   F " + fi.FieldType.Name + " " + fi.Name);
                        else if (m is System.Reflection.PropertyInfo pi) outW.WriteLine("   P " + pi.PropertyType.Name + " " + pi.Name);
                }
            } else if (cmd == "buildsound") {
                // buildsound <donorPcc> <donorCueName> <ogg> <samplesPerChannel> <channels> <rate> <outPcc> <newCueName> <wavTitle> [volume] [--loop] [--unique-wave]
                var (donorPath, donorCue, oggPath) = (args[1], args[2], args[3]);
                int samples = int.Parse(args[4]), channels = int.Parse(args[5]), rate = int.Parse(args[6]);
                var (outPath, newName, title) = (Writable(args[7]), args[8], args[9]);
                foreach (var f in args.Skip(10).Where(f => f.StartsWith("--") && f is not ("--loop" or "--unique-wave"))) { outW.WriteLine($"ERROR unknown option {f}"); return 1; }
                float volume = 1;
                if (args.Length > 10 && !MeleMcp.Core.NumberText.TryFloat(args[10], out volume)) { outW.WriteLine($"ERROR volume '{args[10]}' is not a number such as 0.5"); return 1; }
                NotAnInput(outPath, donorPath);
                using var donor = MEPackageHandler.OpenMEPackage(donorPath);
                var cue = donor.Exports.Single(x => x.ClassName == "SoundCue" && x.ObjectName.Instanced == donorCue);
                var madeNew = !File.Exists(outPath);
                using var pkg = madeNew
                    ? MEPackageHandler.CreateMemoryEmptyPackage(outPath, MEGame.LE1)
                    : MEPackageHandler.OpenMEPackage(outPath, forceLoadFromDisk: true);
                var report = LegendaryExplorerCore.Packages.CloningImportingAndRelinking.EntryExporter.ExportExportToPackage(cue, pkg, out var ported, null, null);
                Relink(report);
                if (relinkErrors > 0) return 1;
                var newCue = (ExportEntry)ported;
                newCue.ObjectName = NameReference.FromInstancedString(newName);
                newCue.Parent = null;
                if (args.Length > 10) newCue.WriteProperty(new FloatProperty(volume, "VolumeMultiplier"));
                newCue.RemoveProperty("PitchMultiplier");
                if (args.Contains("--loop")) {
                    var firstNode = newCue.GetProperty<ObjectProperty>("FirstNode");
                    var loopNode = ExportCreator.CreateExport(pkg, "SoundNodeLooping", "SoundNodeLooping", newCue, null, true, false, null, null);
                    loopNode.WriteProperty(new BoolProperty(true, "bLoopIndefinitely"));
                    loopNode.WriteProperty(new ArrayProperty<ObjectProperty>(new[] { new ObjectProperty(firstNode.Value) }, "ChildNodes"));
                    newCue.WriteProperty(new ObjectProperty(loopNode, "FirstNode"));
                }
                foreach (var x in pkg.Exports) x.ExportFlags &= ~LegendaryExplorerCore.Unreal.UnrealFlags.EExportFlags.ForcedExport;
                var ogg = File.ReadAllBytes(oggPath);
                double seconds = samples / (double)rate;
                var cueWaves = new List<ExportEntry>();
                var pending = new Stack<ExportEntry>();
                if (newCue.GetProperty<ObjectProperty>("FirstNode")?.ResolveToEntry(pkg) is ExportEntry first) pending.Push(first);
                while (pending.Count > 0) {
                    var node = pending.Pop();
                    if (node.ClassName == "SoundNodeWave") { cueWaves.Add(node); continue; }
                    foreach (var child in node.GetProperty<ArrayProperty<ObjectProperty>>("ChildNodes") ?? new ArrayProperty<ObjectProperty>("ChildNodes"))
                        if (child.ResolveToEntry(pkg) is ExportEntry c) pending.Push(c);
                }
                if (args.Contains("--unique-wave"))
                    foreach (var w in cueWaves) {
                        var name = w.ObjectName.Instanced;
                        w.ObjectName = NameReference.FromInstancedString($"{newName}:{name[(name.IndexOf(':') + 1)..]}");
                    }
                foreach (var w in cueWaves) {
                    var bin = ObjectBinary.From<SoundNodeWave>(w);
                    var banks = LegendaryExplorerCore.Sound.ISACT.ISACTHelper.GetPairedBanks(bin.RawData);
                    var chunks = banks.ISBBank.GetAllBankChunks();
                    var sinf = chunks.OfType<SampleInfoBankChunk>().Single();
                    sinf.TimeLength = (int)Math.Round(seconds * 1000); sinf.SamplesPerSecond = rate; sinf.ByteLength = samples * channels * 2; sinf.BitsPerSample = 16;
                    chunks.OfType<LegendaryExplorerCore.Sound.ISACT.ChannelBankChunk>().Single().ChannelCount = channels;
                    var cmpi = chunks.OfType<CompressionInfoBankChunk>().Single(); cmpi.TotalSize = ogg.Length;
                    chunks.Single(c => c.ChunkName == "data").RawData = ogg;
                    bin.RawData = LegendaryExplorerCore.Sound.ISACT.ISACTHelper.SerializePairedBanks(banks);
                    w.WriteBinary(bin);
                    w.WriteProperty(new FloatProperty((float)seconds, "Duration"));
                    outW.WriteLine($"wave {w.InstancedFullPath}: raw={bin.RawData.Length} ogg={ogg.Length} ms={sinf.TimeLength} bytes={sinf.ByteLength} ch={channels}");
                }
                SavePackage(pkg, outPath);
                foreach (var prop in newCue.GetProperties()) outW.WriteLine($"cue prop {prop.Name.Instanced} = {(prop is FloatProperty f ? f.Value.ToString() : prop is ObjectProperty o ? o.Value.ToString() : prop is NameProperty n ? n.Value.Instanced : prop.GetType().Name)}");
                foreach (var x in pkg.Exports) outW.WriteLine($"{x.UIndex}\t{x.ClassName}\t{x.InstancedFullPath}");
                foreach (var i in pkg.Imports) outW.WriteLine($"import {i.UIndex}\t{i.ClassName}\t{i.InstancedFullPath}");
            } else if (cmd == "portmesh") {
                if (args.Length != 5) { outW.WriteLine("ERROR usage: portmesh <srcPcc> <srcUIndex> <pcc> <newName>"); return 1; }
                using var src = MEPackageHandler.OpenMEPackage(args[1]);
                var mesh = src.GetUExport(int.Parse(args[2]));
                using var pkg = MEPackageHandler.OpenMEPackage(Writable(args[3]), forceLoadFromDisk: true);
                var report = LegendaryExplorerCore.Packages.CloningImportingAndRelinking.EntryExporter.ExportExportToPackage(mesh, pkg, out var ported, null, null);
                Relink(report);
                if (relinkErrors > 0) return 1;
                var newMesh = (ExportEntry)ported;
                newMesh.ObjectName = NameReference.FromInstancedString(args[4]);
                newMesh.Parent = null;
                foreach (var x in pkg.Exports) x.ExportFlags &= ~LegendaryExplorerCore.Unreal.UnrealFlags.EExportFlags.ForcedExport;
                var portedPaths = pkg.Exports.Where(x => x.ClassName == "Material").Select(x => x.InstancedFullPath).ToHashSet();
                var srcMats = src.Exports.Where(x => x.ClassName == "Material" && portedPaths.Contains(x.InstancedFullPath)).ToList();
                var shaders = LegendaryExplorerCore.Shaders.ShaderCacheManipulator.GetLocalShadersForMaterials(srcMats, null);
                outW.WriteLine($"materials {srcMats.Count}: {string.Join(", ", srcMats.Select(m => m.InstancedFullPath))}; local shader maps {shaders?.MaterialShaderMaps.Count ?? 0}, shaders {shaders?.Shaders.Count ?? 0}");
                if (shaders != null) LegendaryExplorerCore.Shaders.ShaderCacheManipulator.AddShadersToFile(pkg, shaders);
                SavePackage(pkg);
                foreach (var b in LegendaryExplorerCore.Shaders.ShaderCacheManipulator.GetBrokenMaterials(pkg, null)) outW.WriteLine("BROKEN material " + b);
                foreach (var x in pkg.Exports) outW.WriteLine($"{x.UIndex}\t{x.ClassName}\t{x.InstancedFullPath}\t{x.DataSize}");
                foreach (var i in pkg.Imports) outW.WriteLine($"import {i.UIndex}\t{i.ClassName}\t{i.InstancedFullPath}");
            } else if (cmd == "portfx") {
                if (args.Length != 5) { outW.WriteLine("ERROR usage: portfx <srcPcc> <srcUIndex> <pcc> <newName>"); return 1; }
                using var src = MEPackageHandler.OpenMEPackage(args[1]);
                if (src.Game == MEGame.LE2) LE2Directory.ReloadDefaultGamePath(); else if (src.Game == MEGame.LE3) LE3Directory.ReloadDefaultGamePath();
                var root = src.GetUExport(int.Parse(args[2]));
                using var cache = new PackageCache();
                bool Loadable(ImportEntry i) => i.ClassName is "Class" or "Package" || EntryImporter.CanResolveImport(i, cache);
                List<string> missing;
                using (var dry = MEPackageHandler.OpenMEPackage(Writable(args[3]), forceLoadFromDisk: true)) {
                    var before = dry.Imports.Select(i => i.InstancedFullPath).ToHashSet();
                    EntryExporter.ExportExportToPackage(root, dry, out _, cache, null);
                    missing = dry.Imports.Where(i => !before.Contains(i.InstancedFullPath) && !Loadable(i)).Select(i => i.InstancedFullPath).ToList();
                }
                using var pkg = MEPackageHandler.OpenMEPackage(Writable(args[3]), forceLoadFromDisk: true);
                var importsBefore = pkg.Imports.Select(i => i.InstancedFullPath).ToHashSet();
                foreach (var path in missing) {
                    var imp = src.Imports.FirstOrDefault(i => i.InstancedFullPath == path);
                    var dep = imp == null ? null : EntryImporter.ResolveImport(imp, cache);
                    if (dep == null) { outW.WriteLine($"ERROR {path}: {pkg.Game} can't load it, and no {src.Game} file holds it"); return 1; }
                    Relink(EntryExporter.ExportExportToPackage(dep, pkg, out _, cache, null));
                    outW.WriteLine($"copied {path} from {Path.GetFileName(dep.FileRef.FilePath)}");
                }
                var fxReport = EntryExporter.ExportExportToPackage(root, pkg, out var portedFx, cache, null);
                Relink(fxReport);
                if (relinkErrors > 0) return 1;
                var newFx = (ExportEntry)portedFx;
                newFx.ObjectName = NameReference.FromInstancedString(args[4]);
                newFx.Parent = null;
                foreach (var x in pkg.Exports) x.ExportFlags &= ~LegendaryExplorerCore.Unreal.UnrealFlags.EExportFlags.ForcedExport;
                if (src.Game == pkg.Game) {
                    var portedPaths = pkg.Exports.Where(x => x.ClassName == "Material").Select(x => x.InstancedFullPath).ToHashSet();
                    var srcMats = src.Exports.Where(x => x.ClassName == "Material" && portedPaths.Contains(x.InstancedFullPath)).ToList();
                    var shaders = LegendaryExplorerCore.Shaders.ShaderCacheManipulator.GetLocalShadersForMaterials(srcMats, null);
                    if (shaders != null) LegendaryExplorerCore.Shaders.ShaderCacheManipulator.AddShadersToFile(pkg, shaders);
                }
                var unloadable = pkg.Imports.Where(i => !importsBefore.Contains(i.InstancedFullPath) && !Loadable(i)).ToList();
                foreach (var i in unloadable) outW.WriteLine($"ERROR import {i.InstancedFullPath}: {pkg.Game} can't load it");
                if (unloadable.Count > 0) return 1;
                var broken = LegendaryExplorerCore.Shaders.ShaderCacheManipulator.GetBrokenMaterials(pkg, null).ToList();
                foreach (var b in broken) outW.WriteLine("ERROR broken material " + b);
                foreach (var x in pkg.Exports) outW.WriteLine($"{x.UIndex}\t{x.ClassName}\t{x.InstancedFullPath}\t{x.DataSize}");
                foreach (var i in pkg.Imports) outW.WriteLine($"import {i.UIndex}\t{i.ClassName}\t{i.InstancedFullPath}");
                if (broken.Count > 0) return 1;
                SavePackage(pkg);
            } else if (cmd == "addtexture") {
                var argb = args.Length == 5 && args[4] == "--argb";
                if (args.Length != 4 && !argb) { outW.WriteLine("ERROR usage: addtexture <pcc> <name> <png> [--argb]"); return 1; }
                using var png = SixLabors.ImageSharp.Image.Load<SixLabors.ImageSharp.PixelFormats.Bgra32>(args[3]);
                var (w, h) = (png.Width, png.Height);
                var px = new byte[w * h * 4];
                png.CopyPixelDataTo(px);
                using var pkg = MEPackageHandler.OpenMEPackage(Writable(args[1]), forceLoadFromDisk: true);
                if (pkg.FindExport(args[2]) != null) { outW.WriteLine($"ERROR {args[2]}: already in {Path.GetFileName(args[1])}"); return 1; }
                var tex = Texture2D.CreateTexture(pkg, new NameReference(args[2]), w, h, argb ? LegendaryExplorerCore.Textures.PixelFormat.ARGB : LegendaryExplorerCore.Textures.PixelFormat.DXT5, false, null, new NameReference("TEXTUREGROUP_UI"));
                tex.ObjectFlags |= LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.Public | LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.LoadForClient
                    | LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.LoadForServer | LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.LoadForEdit;
                var img = LegendaryExplorerCore.Textures.Image.LoadFromRaw(px, LegendaryExplorerCore.Textures.PixelFormat.ARGB, w, h);
                foreach (var m in new Texture2D(tex).Replace(img, tex.GetProperties(), isPackageStored: true)) outW.WriteLine("note: " + m);
                var tp = tex.GetProperties();
                tp.AddOrReplaceProp(new BoolProperty(true, "NeverStream"));
                tp.AddOrReplaceProp(new BoolProperty(false, "SRGB"));
                tp.AddOrReplaceProp(new IntProperty(w, "OriginalSizeX"));
                tp.AddOrReplaceProp(new IntProperty(h, "OriginalSizeY"));
                if (argb) tp.AddOrReplaceProp(new BoolProperty(true, "CompressionNone"));
                tex.WriteProperties(tp);
                SavePackage(pkg);
                outW.WriteLine($"{tex.UIndex}\t{tex.InstancedFullPath}\t{w}x{h}\t{tex.DataSize} bytes");
            } else if (cmd == "tlkpackage") {
                // tlkpackage <outPcc> <strings.tsv> [--ids-from <other.tsv>] [--unescape-newlines]
                const string tlkUsage = "ERROR usage: tlkpackage <outPcc> <strings.tsv> [--ids-from <other.tsv>] [--unescape-newlines]";
                var pos = new List<string>();
                string idsFromPath = null;
                bool unescapeNewlines = false;
                for (int i = 1; i < args.Length; i++) {
                    if (args[i] == "--unescape-newlines") unescapeNewlines = true;
                    else if (args[i] == "--ids-from") {
                        if (i + 1 >= args.Length || idsFromPath != null) { outW.WriteLine(tlkUsage); return 1; }
                        idsFromPath = args[++i];
                    } else if (args[i].StartsWith("--")) {
                        outW.WriteLine(tlkUsage); return 1;
                    } else {
                        pos.Add(args[i]);
                    }
                }
                if (pos.Count != 2) { outW.WriteLine(tlkUsage); return 1; }
                var outPath = Writable(pos[0]);
                NotAnInput(outPath, idsFromPath != null ? new[] { pos[1], idsFromPath } : new[] { pos[1] });
                var strings = ReadStrings(pos[1], unescapeNewlines);
                if (idsFromPath != null) {
                    var wanted = ReadStrings(idsFromPath);
                    var missing = wanted.Keys.Except(strings.Keys).OrderBy(i => i).ToList();
                    var extra = strings.Keys.Except(wanted.Keys).OrderBy(i => i).ToList();
                    if (missing.Count + extra.Count > 0) {
                        outW.WriteLine($"ERROR {Path.GetFileName(pos[1])}: missing ids [{string.Join(", ", missing)}], ids not in {Path.GetFileName(idsFromPath)} [{string.Join(", ", extra)}]");
                        return 1;
                    }
                }
                if (File.Exists(outPath)) File.Delete(outPath);
                string[] tlkNames = { "GlobalTlk_tlk", "GlobalTlk_tlk_M" };
                var flags = LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.Public | LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.Standalone
                    | LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.LoadForClient | LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.LoadForServer
                    | LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.LoadForEdit | LegendaryExplorerCore.Unreal.UnrealFlags.EObjectFlags.LocalizedResource;
                using (var pkg = MEPackageHandler.CreateMemoryEmptyPackage(outPath, MEGame.LE1)) {
                    // Build Huffman encoding once for GlobalTlk_tlk and copy the identical binary to GlobalTlk_tlk_M.
                    byte[] encodedExportData = null;
                    foreach (var name in tlkNames) {
                        var exp = pkg.CreateExport(new NameReference(name), "BioTlkFile", indexed: false);
                        exp.ObjectFlags = flags;
                        if (encodedExportData == null) {
                            var huffman = new LegendaryExplorerCore.TLK.ME1.HuffmanCompression();
                            huffman.LoadInputData(strings.Select(s => new LegendaryExplorerCore.TLK.TLKStringRef(s.Key, s.Value)).ToList());
                            huffman.SerializeTalkfileToExport(exp);
                            encodedExportData = exp.DataReadOnly.ToArray();
                        } else {
                            exp.Data = encodedExportData.ToArray();
                        }
                    }
                    SavePackage(pkg, outPath);
                }
                using (var back = MEPackageHandler.OpenMEPackage(outPath, forceLoadFromDisk: true)) {
                    foreach (var name in tlkNames) {
                        var read = new LegendaryExplorerCore.TLK.ME1.ME1TalkFile(back.FindExport(name)).StringRefs.ToDictionary(r => r.StringID, r => r.Data);
                        var wrong = strings.Where(s => !read.TryGetValue(s.Key, out var t) || t != s.Value).Select(s => s.Key).ToList();
                        if (read.Count != strings.Count || wrong.Count > 0) {
                            outW.WriteLine($"ERROR {Path.GetFileName(outPath)} {name}: read {read.Count} strings of {strings.Count}, wrong ids [{string.Join(", ", wrong)}]");
                            return 1;
                        }
                    }
                }
                outW.WriteLine($"{Path.GetFileName(outPath)}\t{strings.Count} strings\t{strings.Keys.Min()}-{strings.Keys.Max()}");
            } else if (cmd == "meshinfo") {
                int ui = int.Parse(args[2]);
                using var pcc = SessionCaches.OpenPartialFromMemory(args[1], x => x.UIndex == ui);
                var e = pcc.GetUExport(ui);
                var sm = ObjectBinary.From<StaticMesh>(e);
                var b = sm.Bounds;
                outW.WriteLine($"{e.InstancedFullPath} origin=({b.Origin.X},{b.Origin.Y},{b.Origin.Z}) extent=({b.BoxExtent.X},{b.BoxExtent.Y},{b.BoxExtent.Z}) radius={b.SphereRadius}");
                for (int l = 0; l < sm.LODModels.Length; l++) {
                    var lod = sm.LODModels[l];
                    outW.WriteLine($"LOD{l} verts={lod.NumVertices} elements={lod.Elements.Length}");
                    foreach (var el in lod.Elements) outW.WriteLine($"  mat={(el.Material == 0 ? "None" : pcc.GetEntry(el.Material).InstancedFullPath)} tris={el.NumTriangles}");
                }
            } else if (cmd == "texpng") {
                // texpng <pcc> <uIndex|path> <out.png>: a Texture2D's top mip as PNG
                if (args.Length != 4) { outW.WriteLine("ERROR usage: texpng <pcc> <uIndex|path> <out.png>"); return 1; }
                var pngPath = Writable(args[3]);
                NotAnInput(pngPath, args[1]);
                bool hasUi = int.TryParse(args[2], out var ui);
                (bool Found, byte[] RawBytes, int Width, int Height, LegendaryExplorerCore.Textures.PixelFormat Format) ExtractMip(IMEPackage pcc) {
                    var tex = hasUi ? pcc.GetUExport(ui) : pcc.FindExport(args[2]);
                    if (tex is not { ClassName: "Texture2D" }) return (false, null, 0, 0, default);
                    var t2d = new Texture2D(tex);
                    var info = t2d.Mips.FirstOrDefault(x => x.storageType != StorageTypes.empty);
                    if (info == null) return (true, null, 0, 0, default);
                    byte[] imageBytes = null;
                    try { imageBytes = Texture2D.GetTextureData(info, tex.Game); }
                    catch (FileNotFoundException) {
                        info = t2d.Mips.FirstOrDefault(x => x.storageType == StorageTypes.pccUnc);
                        if (info != null) imageBytes = Texture2D.GetTextureData(info, tex.Game);
                    }
                    if (imageBytes == null) return (true, null, 0, 0, default);
                    return (true, imageBytes, info.width, info.height, LegendaryExplorerCore.Textures.Image.getPixelFormatType(t2d.TextureFormat));
                }
                // Extract raw mip bytes briefly under the cached package lock, then DXT-decode & PNG-encode in full parallel outside the lock!
                (bool Found, byte[] RawBytes, int Width, int Height, LegendaryExplorerCore.Textures.PixelFormat Format) mip;
                if (caches != null) {
                    mip = caches.WithReadOnlyPackage(args[1], ExtractMip);
                } else {
                    using var pcc = SessionCaches.OpenPartialFromMemory(args[1], x => x.ClassName == "Texture2D" && (hasUi ? x.UIndex == ui : x.InstancedFullPath.Equals(args[2], StringComparison.OrdinalIgnoreCase)));
                    mip = ExtractMip(pcc);
                }
                if (!mip.Found) { outW.WriteLine($"ERROR {args[2]}: not a Texture2D export of {Path.GetFileName(args[1])}"); return 1; }
                if (mip.RawBytes != null) {
                    using var pngdata = LegendaryExplorerCore.Textures.Image.convertToPng(mip.RawBytes, mip.Width, mip.Height, mip.Format);
                    MeleMcp.Core.AtomicFile.WriteAllBytes(pngPath, pngdata.ToArray());
                }
                outW.WriteLine(true);
            } else if (cmd == "cubeshrink") {
                if (args.Length != 5 || !int.TryParse(args[3], out var size) || args[4] is not ("DXT1" or "DXT5")) {
                    outW.WriteLine("ERROR usage: cubeshrink <pcc> <cubePath> <size> <DXT1|DXT5>"); return 1;
                }
                var fmt = args[4] == "DXT1" ? LegendaryExplorerCore.Textures.PixelFormat.DXT1 : LegendaryExplorerCore.Textures.PixelFormat.DXT5;
                string[] faceProps = { "FacePosX", "FaceNegX", "FacePosY", "FaceNegY", "FacePosZ", "FaceNegZ" };
                var pkgPath = Writable(args[1]);
                int wantMips = 1;
                using (var pkg = MEPackageHandler.OpenMEPackage(pkgPath, forceLoadFromDisk: true)) {
                    var cube = pkg.FindExport(args[2]);
                    if (cube is not { ClassName: "TextureCube" }) { outW.WriteLine($"ERROR {args[2]}: not a TextureCube export of {Path.GetFileName(args[1])}"); return 1; }
                    var faces = faceProps.Select(n => cube.GetProperty<ObjectProperty>(n)?.ResolveToEntry(pkg) as ExportEntry).ToList();
                    if (faces.Any(f => f is not { ClassName: "Texture2D" }) || faces.Distinct().Count() != 6) {
                        outW.WriteLine($"ERROR {args[2]}: needs six different Texture2D exports of this package as faces"); return 1;
                    }
                    var texs = faces.Select(f => new Texture2D(f)).ToList();
                    var top = texs[0].GetTopMip();
                    if (texs.Any(t => t.GetTopMip().width != top.width || t.GetTopMip().height != top.height || t.TextureFormat != texs[0].TextureFormat)) {
                        outW.WriteLine($"ERROR {args[2]}: the faces differ in size or format"); return 1;
                    }
                    if (top.width != top.height || size < 4 || (size & (size - 1)) != 0 || size > top.width) {
                        outW.WriteLine($"ERROR size {size}: must be a power of two from 4 to the faces' {top.width}x{top.height}, and the faces square"); return 1;
                    }
                    for (int s = size; s > 1; s >>= 1) wantMips++;
                    for (int i = 0; i < 6; i++) {
                        var before = faces[i].DataSize;
                        var px = texs[i].ToImage(LegendaryExplorerCore.Textures.PixelFormat.ARGB).mipMaps.First(m => m.origWidth == size).data;
                        if (fmt == LegendaryExplorerCore.Textures.PixelFormat.DXT1) for (int b = 3; b < px.Length; b += 4) px[b] = 255;
                        var img = LegendaryExplorerCore.Textures.Image.LoadFromRaw(px, LegendaryExplorerCore.Textures.PixelFormat.ARGB, size, size);
                        foreach (var m in texs[i].Replace(img, faces[i].GetProperties(), isPackageStored: true, forcedNewFormat: fmt, forceMipping: true)) outW.WriteLine("note: " + m);
                        var p = faces[i].GetProperties();
                        p.RemoveNamedProperty("CompressionNoMipmaps");
                        p.AddOrReplaceProp(new IntProperty(size, "OriginalSizeX"));
                        p.AddOrReplaceProp(new IntProperty(size, "OriginalSizeY"));
                        p.AddOrReplaceProp(new BoolProperty(true, "NeverStream"));
                        faces[i].WriteProperties(p);
                        outW.WriteLine($"{faces[i].UIndex}\t{faceProps[i]}\t{faces[i].InstancedFullPath}\t{before} -> {faces[i].DataSize} bytes");
                    }
                    SavePackage(pkg);
                }
                using (var back = MEPackageHandler.OpenMEPackage(pkgPath, forceLoadFromDisk: true)) {
                    var cube = back.FindExport(args[2]);
                    long total = 0;
                    foreach (var n in faceProps) {
                        var f = (ExportEntry)cube.GetProperty<ObjectProperty>(n).ResolveToEntry(back);
                        var t = new Texture2D(f);
                        var tm = t.GetTopMip();
                        var stored = t.Mips.All(m => m.storageType is StorageTypes.pccUnc or StorageTypes.pccLZO or StorageTypes.pccZlib or StorageTypes.pccOodle);
                        if (tm.width != size || tm.height != size || t.Mips.Count != wantMips || t.TextureFormat != "PF_" + args[4] || !stored) {
                            outW.WriteLine($"ERROR {f.InstancedFullPath}: read back {tm.width}x{tm.height} {t.TextureFormat}, {t.Mips.Count} mips (want {wantMips}), all in the package: {stored}");
                            return 1;
                        }
                        total += f.DataSize;
                    }
                    outW.WriteLine($"{cube.InstancedFullPath}\t6 faces {size}x{size} PF_{args[4]}, {wantMips} mips\t{total} bytes");
                }
            } else if (cmd == "texshrink") {
                var tsArgs = args.ToList();
                string tfcDir = null;
                int tfcAt = tsArgs.IndexOf("--tfc-dir");
                if (tfcAt >= 0 && tfcAt + 1 < tsArgs.Count) { tfcDir = tsArgs[tfcAt + 1]; tsArgs.RemoveRange(tfcAt, 2); }
                if (tsArgs.Count != 4 || tsArgs.Any(a => a.StartsWith("--")) || !int.TryParse(tsArgs[3], out var size) || size < 1) {
                    outW.WriteLine("ERROR usage: texshrink <pcc> <texPath> <size> [--tfc-dir <folder>]"); return 1;
                }
                if (tfcDir != null && !Directory.Exists(tfcDir)) { outW.WriteLine($"ERROR --tfc-dir {tfcDir}: no such folder"); return 1; }
                var extraTfcs = tfcDir == null ? null : Directory.GetFiles(tfcDir, "*.tfc").ToList();
                var pkgPath = Writable(tsArgs[1]);
                string texPath = tsArgs[2], format, lodText;
                NameReference lodBefore;
                int before, dropped, keptCount, tailAfter;
                bool StoredHere(UTexture2D.Texture2DMipMap m) => m.StorageType is StorageTypes.pccUnc or StorageTypes.pccLZO or StorageTypes.pccZlib or StorageTypes.pccOodle;
                using (var pkg = MEPackageHandler.OpenMEPackage(pkgPath, forceLoadFromDisk: true)) {
                    var tex = pkg.FindExport(texPath);
                    if (tex is not { ClassName: "Texture2D" }) { outW.WriteLine($"ERROR {texPath}: not a Texture2D export of {Path.GetFileName(pkgPath)}"); return 1; }
                    before = tex.DataSize;
                    var props = tex.GetProperties();
                    format = props.GetProp<EnumProperty>("Format")?.Value.Instanced;
                    lodBefore = props.GetProp<EnumProperty>("LODGroup")?.Value ?? default;
                    var cacheName = props.GetProp<NameProperty>("TextureFileCacheName")?.Value.Instanced;
                    var bin = ObjectBinary.From<UTexture2D>(tex);
                    var kept = bin.Mips.SkipWhile(m => m.SizeX > size || m.SizeY > size).ToList();
                    dropped = bin.Mips.Count - kept.Count;
                    if (kept.Count == 0) { outW.WriteLine($"ERROR {texPath}: no mip of at most {size}x{size} (the smallest is {bin.Mips[^1].SizeX}x{bin.Mips[^1].SizeY})"); return 1; }
                    if (kept.Any(m => m.StorageType == StorageTypes.empty)) { outW.WriteLine($"ERROR {texPath}: a mip of at most {size} is an empty stub the cooker left out: there is nothing to keep"); return 1; }
                    for (int i = 0; i < kept.Count; i++) {
                        var m = kept[i];
                        if (StoredHere(m)) continue;
                        if (string.IsNullOrEmpty(cacheName)) { outW.WriteLine($"ERROR {texPath}: mip {m.SizeX}x{m.SizeY} is stored outside the package ({m.StorageType}) but the texture names no cache file"); return 1; }
                        byte[] data;
                        try { data = Texture2D.GetTextureData(pkg.Game, m.Mip, m.StorageType, true, m.UncompressedSize, m.CompressedSize, m.DataOffset, cacheName, null, extraTfcs, pkgPath); }
                        catch (Exception ex) { outW.WriteLine($"ERROR {texPath}: mip {m.SizeX}x{m.SizeY} from {cacheName}.tfc: {ex.Message}"); return 1; }
                        outW.WriteLine($"note: mip {m.SizeX}x{m.SizeY} read from {cacheName}.tfc{(tfcDir != null && extraTfcs.Any(f => Path.GetFileNameWithoutExtension(f).Equals(cacheName, StringComparison.OrdinalIgnoreCase)) ? " in " + tfcDir : " of the game")} ({m.StorageType}, {data.Length} bytes)");
                        kept[i] = new UTexture2D.Texture2DMipMap(data, m.SizeX, m.SizeY);
                    }
                    bin.Mips = kept;
                    keptCount = kept.Count;
                    tex.WriteBinary(bin);
                    props = tex.GetProperties();
                    tailAfter = Math.Max(0, (props.GetProp<IntProperty>("MipTailBaseIdx")?.Value ?? 0) - dropped);
                    props.AddOrReplaceProp(new IntProperty(kept[0].SizeX, "SizeX"));
                    props.AddOrReplaceProp(new IntProperty(kept[0].SizeY, "SizeY"));
                    props.AddOrReplaceProp(new IntProperty(kept[0].SizeX, "OriginalSizeX"));
                    props.AddOrReplaceProp(new IntProperty(kept[0].SizeY, "OriginalSizeY"));
                    props.AddOrReplaceProp(new IntProperty(tailAfter, "MipTailBaseIdx"));
                    props.AddOrReplaceProp(new BoolProperty(true, "NeverStream"));
                    props.RemoveNamedProperty("TextureFileCacheName");
                    props.RemoveNamedProperty("TFCFileGuid");
                    props.RemoveNamedProperty("TFCFileGuidHiRes");
                    tex.WriteProperties(props);
                    SavePackage(pkg);
                }
                using (var back = MEPackageHandler.OpenMEPackage(pkgPath, forceLoadFromDisk: true)) {
                    var tex = back.FindExport(texPath);
                    var bin = ObjectBinary.From<UTexture2D>(tex);
                    var p = tex.GetProperties();
                    int w = bin.Mips[0].SizeX, h = bin.Mips[0].SizeY;
                    var lod = p.GetProp<EnumProperty>("LODGroup")?.Value ?? default;
                    lodText = lod.Name == null ? "none" : $"{lod.Instanced} (name {lod.Name} #{lod.Number})";
                    var errors = new List<string>();
                    if (w > size || h > size) errors.Add($"top mip {w}x{h}, over {size}");
                    if (bin.Mips.Count != keptCount) errors.Add($"{bin.Mips.Count} mips, {keptCount} kept");
                    for (int i = 1; i < bin.Mips.Count; i++) {
                        int pw = bin.Mips[i - 1].SizeX, ph = bin.Mips[i - 1].SizeY, cw = bin.Mips[i].SizeX, ch = bin.Mips[i].SizeY;
                        bool Half(int prev, int cur) => cur == Math.Max(1, prev / 2) || (cur == 4 && prev <= 4);
                        if (!Half(pw, cw) || !Half(ph, ch)) { errors.Add($"mip {i} is {cw}x{ch} after {pw}x{ph}"); break; }
                    }
                    if (!bin.Mips.All(StoredHere)) errors.Add("a mip is not stored in the package");
                    if (p.GetProp<IntProperty>("SizeX")?.Value != w || p.GetProp<IntProperty>("SizeY")?.Value != h) errors.Add("SizeX/SizeY differ from the top mip");
                    if ((p.GetProp<IntProperty>("MipTailBaseIdx")?.Value ?? 0) != tailAfter) errors.Add($"MipTailBaseIdx is not {tailAfter}");
                    if (p.GetProp<BoolProperty>("NeverStream")?.Value != true) errors.Add("not NeverStream");
                    if (p.GetProp<NameProperty>("TextureFileCacheName") != null) errors.Add("still names a cache file");
                    if (p.GetProp<EnumProperty>("Format")?.Value.Instanced != format) errors.Add($"format {p.GetProp<EnumProperty>("Format")?.Value.Instanced}, was {format}");
                    if (lod.Name != lodBefore.Name || lod.Number != lodBefore.Number) errors.Add($"LOD group {lodText}, was {lodBefore.Instanced} (name {lodBefore.Name} #{lodBefore.Number})");
                    foreach (var e in errors) outW.WriteLine($"ERROR {texPath}: read back: {e}");
                    if (errors.Count > 0) return 1;
                    outW.WriteLine($"{tex.UIndex}\t{tex.InstancedFullPath}\t{w}x{h} {format}, {bin.Mips.Count} mips, all in the package\tLODGroup {lodText}\t{dropped} top mips dropped, {before} -> {tex.DataSize} bytes");
                }
            } else if (cmd == "forcepackage") {
                var moveOut = new List<string>();
                bool usageOk = args.Length >= 3;
                for (int i = 3; i < args.Length && usageOk; i++) {
                    if (args[i] == "--move-out" && i + 1 < args.Length) moveOut.Add(args[++i]); else usageOk = false;
                }
                if (!usageOk) { outW.WriteLine("ERROR usage: forcepackage <pcc> <package> [--move-out <path>]..."); return 1; }
                var pkgPath = Writable(args[1]);
                var forced = LegendaryExplorerCore.Unreal.UnrealFlags.EExportFlags.ForcedExport;
                using (var pkg = MEPackageHandler.OpenMEPackage(pkgPath, forceLoadFromDisk: true)) {
                    var top = pkg.FindExport(args[2]);
                    if (top is not { ClassName: "Package", Parent: null }) { outW.WriteLine($"ERROR {args[2]}: not a top-level Package export of {Path.GetFileName(args[1])}"); return 1; }
                    foreach (var path in moveOut) {
                        var e = pkg.FindExport(path);
                        if (e == null || !e.InstancedFullPath.StartsWith(top.InstancedFullPath + ".")) { outW.WriteLine($"ERROR {path}: not an export under {args[2]}"); return 1; }
                        if (pkg.Exports.Any(x => x.Parent == null && x.ObjectName == e.ObjectName)) { outW.WriteLine($"ERROR {path}: the top level already has a {e.ObjectName.Instanced}"); return 1; }
                        e.Parent = null;
                        foreach (var d in e.GetAllDescendants().OfType<ExportEntry>().Append(e)) d.ExportFlags &= ~forced;
                    }
                    foreach (var d in top.GetAllDescendants().OfType<ExportEntry>().Append(top)) d.ExportFlags |= forced;
                    SavePackage(pkg);
                }
                using (var back = MEPackageHandler.OpenMEPackage(pkgPath, forceLoadFromDisk: true)) {
                    var top = back.FindExport(args[2]);
                    var below = top.GetAllDescendants().OfType<ExportEntry>().ToList();
                    if (!top.IsForcedExport || below.Any(d => !d.IsForcedExport)) { outW.WriteLine($"ERROR {args[2]}: read back with exports not forced"); return 1; }
                    foreach (var x in back.Exports.Where(e => e.Parent == null)) outW.WriteLine($"top\t{x.UIndex}\t{x.ClassName}\t{x.InstancedFullPath}\t{(x.IsForcedExport ? "forced" : "not forced")}\t{x.GetAllDescendants().Count} below");
                }
            } else if (cmd == "coalesced") {
                using var fs = File.OpenRead(args[1]);
                var magic = new byte[4];
                fs.ReadExactly(magic);
                fs.Position = 0;
                var files = new List<(string Name, string Text)>();
                if (BitConverter.ToInt32(magic) == LegendaryExplorerCore.Coalesced.CoalescedConverter.CoalescedMagicNumber) {
                    var coal = new LegendaryExplorerCore.Coalesced.CoalescedFileXml();
                    coal.Deserialize(fs);
                    string[] prefixes = { ">", "!", "", "+", "-" };
                    foreach (var file in coal.Files) {
                        var sb = new System.Text.StringBuilder();
                        foreach (var section in file.Sections) {
                            if (sb.Length > 0) sb.Append("\r\n");
                            sb.Append($"[{section.Key}]\r\n");
                            foreach (var key in section.Value)
                                foreach (var value in key.Value)
                                    sb.Append($"{prefixes[value.Type]}{key.Key}={(value.Type == 1 ? "CLEAR" : value.Value)?.Replace("\r", "\\r").Replace("\n", "\\n")}\r\n");
                        }
                        files.Add((file.Name.Replace('\\', '/').Split('/').Last(), sb.ToString()));
                    }
                } else {
                    foreach (var kv in LegendaryExplorerCore.Coalesced.CoalescedConverter.DecompileLE1LE2ToMemory(fs, Path.GetFileName(args[1])))
                        files.Add((kv.Key.Replace('\\', '/').Split('/').Last(), kv.Value.ToString()));
                }
                Directory.CreateDirectory(Writable(args[2]));
                foreach (var (name, text) in files) {
                    MeleMcp.Core.AtomicFile.WriteAllText(Path.Combine(args[2], name), text);
                    if (args.Length < 4) continue;
                    foreach (var line in text.Split('\n').Where(l => l.Contains(args[3], StringComparison.OrdinalIgnoreCase)))
                        outW.WriteLine(name + ": " + line.TrimEnd('\r').Replace("\t", "\\t"));
                }
            } else if (cmd == "compileclass") {
                var outPath = Writable(args[1]);
                NotAnInput(outPath, args.Skip(3).Where(a => !a.StartsWith("--")).ToArray());
                if (File.Exists(outPath)) File.Delete(outPath);
                using var pkg = MEPackageHandler.CreateMemoryEmptyPackage(outPath, MEGame.LE1);
                var looseByPackage = new List<LegendaryExplorerCore.UnrealScript.UnrealScriptCompiler.LooseClassPackage>();
                var unforce = new List<string>();
                var currentClasses = new List<LegendaryExplorerCore.UnrealScript.UnrealScriptCompiler.LooseClass>();
                looseByPackage.Add(new(args[2], currentClasses));
                foreach (var a in args.Skip(3)) {
                    if (a.StartsWith("--pkg=")) { currentClasses = new(); looseByPackage.Add(new(a["--pkg=".Length..], currentClasses)); }
                    else if (a.StartsWith("--unforce=")) unforce.Add(a["--unforce=".Length..]);
                    else if (a == "--no-referencer") continue;
                    else currentClasses.Add(new(Path.GetFileNameWithoutExtension(a), File.ReadAllText(a), a));
                }
                looseByPackage.RemoveAll(p => p.Classes.Count == 0);
                using var cache = new PackageCache();
                var usop = new LegendaryExplorerCore.UnrealScript.UnrealScriptOptionsPackage { Cache = cache };
                var log = LegendaryExplorerCore.UnrealScript.UnrealScriptCompiler.CompileLooseClasses(pkg, looseByPackage, usop);
                foreach (var m in log.Content) outW.WriteLine("log: " + m);
                if (log.HasErrors) { outW.WriteLine("COMPILE FAILED"); return 1; }
                foreach (var name in unforce) {
                    var p = pkg.Exports.SingleOrDefault(x => x.ClassName == "Package" && x.Parent == null && x.ObjectName.Instanced == name)
                        ?? throw new Exception($"--unforce: no top-level Package export {name}");
                    foreach (var d in p.GetAllDescendants().OfType<ExportEntry>().Prepend(p))
                        d.ExportFlags &= ~LegendaryExplorerCore.Unreal.UnrealFlags.EExportFlags.ForcedExport;
                }
                if (!args.Contains("--no-referencer")) {
                    var referencer = ExportCreator.CreateExport(pkg, "CombinedStartupReferencer", "ObjectReferencer", null, null, false, false, null, null);
                    var refs = new ArrayProperty<ObjectProperty>("ReferencedObjects");
                    foreach (var c in pkg.Exports.Where(x => x.ClassName == "Class")) refs.Add(new ObjectProperty(c));
                    referencer.WriteProperty(refs);
                }
                SavePackage(pkg, outPath);
                foreach (var x in pkg.Exports) outW.WriteLine($"{x.UIndex}\t{x.ClassName}\t{x.InstancedFullPath}\t{x.DataSize}");
                foreach (var i in pkg.Imports) outW.WriteLine($"import {i.UIndex}\t{i.ClassName}\t{i.InstancedFullPath}");
            } else if (cmd == "addactor") {
                if (args.Length != 4) { outW.WriteLine("ERROR usage: addactor <levelPcc> <package> <class>"); return 1; }
                using var pcc = MEPackageHandler.OpenMEPackage(Writable(args[1]), forceLoadFromDisk: true);
                var (pkgName, clsName) = (args[2], args[3]);
                ImportEntry Imp(IEntry parent, string name, string className, string packageFile) {
                    var found = pcc.Imports.FirstOrDefault(i => i.ObjectName.Instanced == name && i.Parent == parent);
                    if (found != null) return found;
                    var imp = new ImportEntry(pcc, parent, NameReference.FromInstancedString(name)) { ClassName = className, PackageFile = packageFile };
                    pcc.AddImport(imp);
                    return imp;
                }
                var pkgImp = Imp(null, pkgName, "Package", "Core");
                var clsImp = Imp(pkgImp, clsName, "Class", "Core");
                var defImp = Imp(pkgImp, "Default__" + clsName, clsName, pkgName);
                var levelExp = pcc.Exports.Single(e => e.ClassName == "Level");
                var worldInfo = pcc.Exports.First(e => e.Parent == levelExp && e.HasStack);
                var stack = worldInfo.GetPrePropBinary().ToArray();
                BitConverter.GetBytes(clsImp.UIndex).CopyTo(stack, 0);
                BitConverter.GetBytes(clsImp.UIndex).CopyTo(stack, 4);
                var actor = new ExportEntry(pcc, levelExp, new NameReference(clsName, 1), stack, new PropertyCollection(), null, false);
                actor.Class = clsImp;
                actor.Archetype = defImp;
                actor.ObjectFlags = worldInfo.ObjectFlags;
                pcc.AddExport(actor);
                var level = ObjectBinary.From<Level>(levelExp);
                level.Actors.Add(actor.UIndex);
                levelExp.WriteBinary(level);
                SavePackage(pcc);
                outW.WriteLine($"{actor.UIndex}\t{actor.InstancedFullPath}\tclass={clsImp.InstancedFullPath}\tactors={level.Actors.Count}");
            } else if (cmd == "bankdump") {
                var filter = args[2];
                using var pcc = SessionCaches.OpenPartialFromMemory(args[1], x => x.ClassName == "SoundNodeWave" && x.ObjectName.Instanced.Contains(filter, StringComparison.OrdinalIgnoreCase));
                foreach (var e in pcc.Exports.Where(x => x.ClassName == "SoundNodeWave" && x.ObjectName.Instanced.Contains(filter, StringComparison.OrdinalIgnoreCase))) {
                    var bin = ObjectBinary.From<SoundNodeWave>(e);
                    outW.WriteLine($"== {e.UIndex} {e.InstancedFullPath}");
                    var bp = LegendaryExplorerCore.Sound.ISACT.ISACTHelper.GetPairedBanks(bin.RawData);
                    foreach (var (tag, bank) in new[] { ("ICB", bp.ICBBank), ("ISB", bp.ISBBank) })
                        foreach (var c in bank.GetAllBankChunks()) {
                            if (c.ChunkName == "data") { outW.WriteLine($"  {tag} data {c.RawData?.Length}"); continue; }
                            var fields = c.GetType().GetFields(System.Reflection.BindingFlags.Public | System.Reflection.BindingFlags.Instance)
                                .Where(f => f.Name is not ("Parent" or "SubChunks" or "BankSubChunkMap" or "ChunkName")).Select(f => f.Name + "=" + (f.GetValue(c) is byte[] b ? Convert.ToHexString(b) : f.GetValue(c)));
                            var props = c.GetType().GetProperties(System.Reflection.BindingFlags.Public | System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.DeclaredOnly)
                                .Where(pp => pp.GetIndexParameters().Length == 0 && pp.Name is not ("Parent" or "SampleData")).Select(pp => { try { var v = pp.GetValue(c); return pp.Name + "=" + (v is byte[] b ? Convert.ToHexString(b) : v); } catch { return pp.Name + "=?"; } });
                            outW.WriteLine($"  {tag} {c.ChunkName}: {string.Join(", ", fields.Concat(props))}");
                        }
                }
            } else if (cmd == "eventflags") {
                foreach (var path in args.Skip(1)) {
                    using var pcc = SessionCaches.OpenPartialFromMemory(path, static x => x.ClassName == "SoundNodeWave");
                    foreach (var e in pcc.Exports.Where(x => x.ClassName == "SoundNodeWave")) {
                        try {
                            var bin = ObjectBinary.From<SoundNodeWave>(e);
                            var bp = LegendaryExplorerCore.Sound.ISACT.ISACTHelper.GetPairedBanks(bin.RawData);
                            var chunks = bp.ICBBank.GetAllBankChunks().ToList();
                            var infos = chunks.OfType<SoundEventInfoBankChunk>().Select(i => i.Flags.ToString());
                            var tracks = chunks.Where(c => c.ChunkName == "sdtf").SelectMany(c => (System.Collections.IEnumerable)c.GetType().GetField("SoundTracks").GetValue(c) as IEnumerable<object> ?? Array.Empty<object>())
                                .Select(t => ((ISACTSoundTrack)t).Flags.ToString("X"));
                            var types = chunks.OfType<LegendaryExplorerCore.Sound.ISACT.ISACTListBankChunk>().Select(l => l.ObjectType).Where(t => t is "snde" or "sdqu").Distinct();
                            outW.WriteLine($"{Path.GetFileNameWithoutExtension(path)}\t{e.ObjectName.Instanced}\t{string.Join("/", types)}\tinfo={string.Join(",", infos)}\ttracks={string.Join(",", tracks)}");
                        } catch (Exception ex) { outW.WriteLine($"{e.ObjectName.Instanced}\terror {ex.Message}"); }
                    }
                }
            } else if (cmd == "preprop") {
                int ui = int.Parse(args[2]);
                using var pcc = SessionCaches.OpenPartialFromMemory(args[1], x => x.UIndex == ui);
                var e = pcc.GetUExport(ui);
                outW.WriteLine($"{e.InstancedFullPath} class={e.idxClass} hasStack={e.HasStack} preprop={Convert.ToHexString(e.GetPrePropBinary())}");
            } else if (cmd == "dumpwave") {
                var filters = args.Skip(3).ToArray();
                using var pcc = SessionCaches.OpenPartialFromMemory(args[1], x => x.ClassName == "SoundNodeWave" && filters.Any(f => x.ObjectName.Instanced.Contains(f, StringComparison.OrdinalIgnoreCase)));
                foreach (var e in pcc.Exports.Where(x => x.ClassName == "SoundNodeWave" && filters.Any(f => x.ObjectName.Instanced.Contains(f, StringComparison.OrdinalIgnoreCase)))) {
                    var bin = ObjectBinary.From<SoundNodeWave>(e);
                    var name = e.ObjectName.Instanced.Replace(":", "_");
                    MeleMcp.Core.AtomicFile.WriteAllBytes(Writable(Path.Combine(args[2], name + ".raw")), bin.RawData);
                    var bp = LegendaryExplorerCore.Sound.ISACT.ISACTHelper.GetPairedBanks(bin.RawData);
                    int i = 0;
                    foreach (var c in bp.ISBBank.GetAllBankChunks().Where(c => c.ChunkName == "data")) {
                        MeleMcp.Core.AtomicFile.WriteAllBytes(Writable(Path.Combine(args[2], $"{name}.data{i++}.bin")), c.RawData);
                    }
                    outW.WriteLine($"{e.UIndex}\t{e.InstancedFullPath}\traw={bin.RawData.Length}\tdatachunks={i}");
                }
            } else {
                // A build script that calls a command this lectool does not have (an older toolkit) must fail, not pass.
                outW.WriteLine($"ERROR unknown command {cmd}; the commands are listed in tools/lectool/README.md");
                return 1;
            }
            return 0;
        }
        catch (StopCommandException stop)
        {
            return stop.ExitCode;
        }
    }

    // The cell's value in a cell of the given package (a name cell resolves its name there).
    private static Bio2DACell CopyCell(Bio2DACell c, IMEPackage pkg) => c.Type switch {
        Bio2DACell.Bio2DADataType.TYPE_INT => new Bio2DACell(c.IntValue),
        Bio2DACell.Bio2DADataType.TYPE_FLOAT => new Bio2DACell(c.FloatValue),
        Bio2DACell.Bio2DADataType.TYPE_NAME => new Bio2DACell(c.NameValue, pkg),
        _ => new Bio2DACell { package = pkg },
    };

    private static bool SameCell(Bio2DACell a, Bio2DACell b) => a.Type == b.Type && a.Type switch {
        Bio2DACell.Bio2DADataType.TYPE_INT => a.IntValue == b.IntValue,
        Bio2DACell.Bio2DADataType.TYPE_FLOAT => BitConverter.SingleToInt32Bits(a.FloatValue) == BitConverter.SingleToInt32Bits(b.FloatValue),
        Bio2DACell.Bio2DADataType.TYPE_NAME => a.NameValue == b.NameValue,    // as LEC and the engine compare names: case aside
        _ => true,
    };

    // A property's value as one line of text: an object as its path, a string ref with a $.
    private static string PropText(Property p, IMEPackage pcc) => p switch {
        ObjectProperty o => o.Value == 0 ? "None" : pcc.GetEntry(o.Value)?.InstancedFullPath ?? $"#{o.Value}?",
        StringRefProperty s => "$" + s.Value,
        IntProperty i => i.Value.ToString(),
        FloatProperty f => f.Value.ToString(System.Globalization.CultureInfo.InvariantCulture),
        BoolProperty b => b.Value.ToString(),
        EnumProperty e => e.Value.Instanced,
        NameProperty n => n.Value.Instanced,
        StrProperty s => "\"" + s.Value + "\"",
        _ => p.PropType.ToString(),
    };
}

// The look morphface copies: a BioMorphFace's LOD0 and LOD1 positions, its bones and its BioMaterialOverride's parameters.
internal class FaceLook {
    public System.Numerics.Vector3[][] Lods;
    public SortedDictionary<string, float[]> Bones = new(StringComparer.OrdinalIgnoreCase);
    public FaceParams Params = new();
    public static MeshBinary BaseHead(ExportEntry face) =>
        face.GetProperty<ObjectProperty>("m_oBaseHead")?.ResolveToEntry(face.FileRef) is ExportEntry { ClassName: "SkeletalMesh" } m ? ObjectBinary.From<MeshBinary>(m) : null;
    public static FaceLook Read(ExportEntry face) {
        var look = new FaceLook { Lods = ObjectBinary.From<BmfBinary>(face).LODs.Take(2).ToArray() };
        foreach (var s in face.GetProperty<ArrayProperty<StructProperty>>("m_aFinalSkeleton") ?? Enumerable.Empty<StructProperty>()) {
            var p = s.GetProp<StructProperty>("vPos");
            look.Bones[s.GetProp<NameProperty>("nName").Value.Instanced] = new[] { p.GetProp<FloatProperty>("X").Value, p.GetProp<FloatProperty>("Y").Value, p.GetProp<FloatProperty>("Z").Value };
        }
        if (face.GetProperty<ObjectProperty>("m_oMaterialOverrides")?.ResolveToEntry(face.FileRef) is ExportEntry over) look.Params = FaceParams.Read(over, false);
        return look;
    }
    public string Sha1() {
        using var ms = new MemoryStream();
        using var w = new BinaryWriter(ms);
        foreach (var lod in Lods) foreach (var v in lod) { w.Write(v.X); w.Write(v.Y); w.Write(v.Z); }
        foreach (var (n, p) in Bones) { w.Write(n.ToLowerInvariant()); foreach (var f in p) w.Write(f); }
        w.Write(Params.Text());
        w.Flush();
        return Convert.ToHexString(System.Security.Cryptography.SHA1.HashData(ms.ToArray())).ToLowerInvariant();
    }
}

// Material parameters by name, from a BioMaterialOverride or a material instance; a texture as its object name.
internal class FaceParams {
    public SortedDictionary<string, float[]> Colors = new(StringComparer.OrdinalIgnoreCase);
    public SortedDictionary<string, float> Scalars = new(StringComparer.OrdinalIgnoreCase);
    public SortedDictionary<string, string> Textures = new(StringComparer.OrdinalIgnoreCase);
    static (string colors, string scalars, string textures, string name, string color, string scalar, string texture) Keys(bool mic) => mic
        ? ("VectorParameterValues", "ScalarParameterValues", "TextureParameterValues", "ParameterName", "ParameterValue", "ParameterValue", "ParameterValue")
        : ("m_aColorOverrides", "m_aScalarOverrides", "m_aTextureOverrides", "nName", "cValue", "sValue", "m_pTexture");
    public static FaceParams Read(ExportEntry e, bool mic) {
        var k = Keys(mic);
        var r = new FaceParams();
        IEnumerable<StructProperty> Items(string array) => e.GetProperty<ArrayProperty<StructProperty>>(array) ?? Enumerable.Empty<StructProperty>();
        string Name(StructProperty s) => s.GetProp<NameProperty>(k.name).Value.Instanced;
        foreach (var s in Items(k.colors)) { var c = s.GetProp<StructProperty>(k.color); r.Colors[Name(s)] = "RGBA".Select(ch => c.GetProp<FloatProperty>(ch.ToString()).Value).ToArray(); }
        foreach (var s in Items(k.scalars)) r.Scalars[Name(s)] = s.GetProp<FloatProperty>(k.scalar).Value;
        foreach (var s in Items(k.textures)) r.Textures[Name(s)] = s.GetProp<ObjectProperty>(k.texture).ResolveToEntry(e.FileRef)?.ObjectName.Instanced ?? "";
        return r;
    }
    public IEnumerable<string> OneSided(FaceParams o) {
        IEnumerable<string> Diff(IEnumerable<string> a, IEnumerable<string> b) =>
            a.Except(b, StringComparer.OrdinalIgnoreCase).Concat(b.Except(a, StringComparer.OrdinalIgnoreCase));
        return Diff(Colors.Keys, o.Colors.Keys).Concat(Diff(Scalars.Keys, o.Scalars.Keys)).Concat(Diff(Textures.Keys, o.Textures.Keys));
    }
    public void WriteTo(ExportEntry e, bool mic, Func<string, int> texture, List<string> errors) {
        var k = Keys(mic);
        var props = e.GetProperties();
        StructProperty Find(string array, string name) {
            var s = props.GetProp<ArrayProperty<StructProperty>>(array)?.FirstOrDefault(x => x.GetProp<NameProperty>(k.name).Value.Instanced.Equals(name, StringComparison.OrdinalIgnoreCase));
            if (s == null) errors.Add($"{e.InstancedFullPath}: no {name} in {array}");
            return s;
        }
        foreach (var (n, v) in Colors) if (Find(k.colors, n)?.GetProp<StructProperty>(k.color) is { } c) foreach (var (ch, f) in "RGBA".Zip(v)) c.GetProp<FloatProperty>(ch.ToString()).Value = f;
        foreach (var (n, v) in Scalars) if (Find(k.scalars, n) is { } s) s.GetProp<FloatProperty>(k.scalar).Value = v;
        foreach (var (n, v) in Textures) if (Find(k.textures, n) is { } s) s.GetProp<ObjectProperty>(k.texture).Value = texture(v);
        e.WriteProperties(props);
    }
    public string Text() => string.Join("\n",
        Colors.Select(c => $"c {c.Key.ToLowerInvariant()} {string.Join(" ", c.Value.Select(BitConverter.SingleToInt32Bits))}")
            .Concat(Scalars.Select(s => $"s {s.Key.ToLowerInvariant()} {BitConverter.SingleToInt32Bits(s.Value)}"))
            .Concat(Textures.Select(t => $"t {t.Key.ToLowerInvariant()} {t.Value.ToLowerInvariant()}")));
}

// actortype's recipe.
internal class ActorTypeRecipe { public string name { get; set; } public ActorTypeTemplate template { get; set; } public ActorTypeLook look { get; set; } public Dictionary<string, string> set { get; set; } }
internal class ActorTypeTemplate { public string actorType { get; set; } public List<string> keep { get; set; } }
internal class ActorTypeLook { public string actorType { get; set; } public Dictionary<string, string> take { get; set; } public string moveUnder { get; set; } public List<string> moveRoots { get; set; } }
// 2dapart's recipe: tables: { <Package.Table>: { rows: { <row>: { from: <row>, set: { <column>: <value> } } } } }
internal class TwoDaRecipe { public Dictionary<string, TwoDaTable> tables { get; set; } }
internal class TwoDaTable { public Dictionary<string, TwoDaRow> rows { get; set; } }
internal class TwoDaRow { public string from { get; set; } public Dictionary<string, string> set { get; set; } }
// One entry of an M3 .m3da manifest (ME3TweaksCore's Bio2DAMergeManifest).
internal class M3DAEntry { public string comment { get; set; } public string packagefile { get; set; } public string mergepackagefile { get; set; } public List<string> mergetables { get; set; } }

internal static class NativeOgg
{
    [System.Runtime.InteropServices.DllImport("kernel32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode)]
    internal static extern bool SetDllDirectoryW(string p);
}

[System.Runtime.InteropServices.UnmanagedFunctionPointer(System.Runtime.InteropServices.CallingConvention.Cdecl)]
internal delegate int CreateIPSOggDel(byte[] wavedata, uint waveDataLen, [System.Runtime.InteropServices.Out] byte[] dstBuf, uint dstLen, float quality);
}
