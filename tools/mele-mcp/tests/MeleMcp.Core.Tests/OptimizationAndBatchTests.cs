using System.Diagnostics;
using System.Text.Json;
using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.TLK;
using LegendaryExplorerCore.TLK.ME1;
using LegendaryExplorerCore.Unreal;
using LegendaryExplorerCore.Unreal.BinaryConverters;
using LegendaryExplorerCore.UnrealScript;
using static LegendaryExplorerCore.Unreal.BinaryConverters.BioStateEventMap;

namespace MeleMcp.Core.Tests;

/// <summary>
/// Unit tests for Phase 2 batch/transaction tools (kismet_batch, pkg_batch), extended filters and flags
/// (tlk_get/set exports &amp; ids, plot_map_get ids, plot fromParam, quest_map_get questIds &amp; resolveStrings),
/// and signature-keyed caches (ScriptLibCache non-locking invalidation, GlobalStrings, IdAllocator.CollectMany, KismetReader).
/// </summary>
[TestClass]
public class OptimizationAndBatchTests
{
    private static string CreateEmptyTlkPackage(string folder, string name, params string[] exportNames)
    {
        TestSetup.RequireGame();
        var path = Path.Combine(TestSetup.NewFolder(folder), name);
        using var pcc = MEPackageHandler.CreateMemoryEmptyPackage(path, MEGame.LE1);
        var huffman = new HuffmanCompression();
        huffman.LoadInputData([new TLKStringRef(100, "Initial")]);
        foreach (var expName in exportNames)
        {
            var exp = pcc.CreateExport(expName, "BioTlkFile", indexed: false);
            exp.ObjectFlags |= UnrealFlags.EObjectFlags.Public | UnrealFlags.EObjectFlags.Standalone;
            huffman.SerializeTalkfileToExport(exp);
        }
        PackageWriter.Save(pcc, backup: false, path: path);
        return path;
    }

    private static JsonElement JsonObj(string json) => JsonDocument.Parse(json).RootElement.Clone();

    [TestMethod]
    public void KismetBatch_CreatesLinksAndSetsWithAliases_InOneSave()
    {
        TestSetup.RequireGame();
        var levelPath = Path.Combine(TestSetup.NewFolder("kismet-batch-ok"), "BIOA_KB01.pcc");
        LevelCreator.Create(MEGame.LE1, levelPath);

        var result = KismetEditor.Batch(
            MEGame.LE1,
            levelPath,
            "TheWorld.PersistentLevel.Main_Sequence",
            objects:
            [
                new KismetBatchObject("evt", "SeqEvent_RemoteEvent"),
                new KismetBatchObject("log", "SeqAct_Log"),
                new KismetBatchObject("num", "SeqVar_Int"),
                new KismetBatchObject("objVar", "SeqVar_Object"),
            ],
            links:
            [
                new KismetBatchLink("evt", "output", "Out", "log", 0),
                new KismetBatchLink("log", "variable", "Int", "num"),
            ],
            sets:
            [
                new PropertyChange("evt", "EventName", "re_BatchTest"),
                new PropertyChange("num", "IntValue", "42"),
                new PropertyChange("objVar", "ObjValue", "@evt"),
            ],
            backup: false);

        Assert.IsNull(result.BackupPath, "backup: false should not create a backup");
        Assert.HasCount(4, result.Created);
        Assert.AreEqual(2, result.LinksAdded);
        Assert.AreEqual(3, result.PropertiesSet);
        Assert.AreEqual("SeqEvent_RemoteEvent", result.Created["evt"].ClassName);
        Assert.AreEqual("SeqAct_Log", result.Created["log"].ClassName);

        // Verify persisted state on disk.
        var text = KismetReader.Read(MEGame.LE1, levelPath, "TheWorld.PersistentLevel.Main_Sequence", trace: false, show: "all", recurse: false);
        StringAssert.Contains(text, "re_BatchTest");
        StringAssert.Contains(text, "42");
        var objDump = ExportInspector.GetProperties(MEGame.LE1, levelPath, $"#{result.Created["objVar"].UIndex}");
        StringAssert.Contains(objDump, $"#{result.Created["evt"].UIndex}");
    }

    [TestMethod]
    public void KismetBatch_ValidationFailures_LeaveFileUntouched()
    {
        TestSetup.RequireGame();
        var levelPath = Path.Combine(TestSetup.NewFolder("kismet-batch-fail"), "BIOA_KB02.pcc");
        LevelCreator.Create(MEGame.LE1, levelPath);
        var before = File.ReadAllBytes(levelPath);

        // Bad link slot name
        Assert.Throws<ArgumentException>(() => KismetEditor.Batch(
            MEGame.LE1, levelPath, "TheWorld.PersistentLevel.Main_Sequence",
            [new KismetBatchObject("evt", "SeqEvent_RemoteEvent"), new KismetBatchObject("log", "SeqAct_Log")],
            [new KismetBatchLink("evt", "output", "NoSuchOutput", "log")],
            [], backup: false));
        CollectionAssert.AreEqual(before, File.ReadAllBytes(levelPath));

        // Duplicate alias
        Assert.Throws<ArgumentException>(() => KismetEditor.Batch(
            MEGame.LE1, levelPath, "TheWorld.PersistentLevel.Main_Sequence",
            [new KismetBatchObject("dup", "SeqVar_Int"), new KismetBatchObject("dup", "SeqVar_Int")],
            [], [], backup: false));
        CollectionAssert.AreEqual(before, File.ReadAllBytes(levelPath));

        // '#' alias prefix refused
        Assert.Throws<ArgumentException>(() => KismetEditor.Batch(
            MEGame.LE1, levelPath, "TheWorld.PersistentLevel.Main_Sequence",
            [new KismetBatchObject("#bad", "SeqVar_Int")],
            [], [], backup: false));
        CollectionAssert.AreEqual(before, File.ReadAllBytes(levelPath));

        // Unknown @alias in sets refused
        Assert.Throws<ArgumentException>(() => KismetEditor.Batch(
            MEGame.LE1, levelPath, "TheWorld.PersistentLevel.Main_Sequence",
            [new KismetBatchObject("objVar", "SeqVar_Object")],
            [],
            [new PropertyChange("objVar", "ObjValue", "@missing")],
            backup: false));
        CollectionAssert.AreEqual(before, File.ReadAllBytes(levelPath));
    }

    [TestMethod]
    public void BackupFalse_StillRefusesGameInstall()
    {
        var gameDir = TestSetup.RequireGame();
        var vanilla = Path.Combine(gameDir, "Game", "ME1", "BioGame", "CookedPCConsole", "BIOA_CRD00_LOC_INT.pcc");
        if (!File.Exists(vanilla)) Assert.Inconclusive("BIOA_CRD00_LOC_INT.pcc not found.");

        Assert.Throws<InvalidOperationException>(() =>
            KismetEditor.Batch(MEGame.LE1, vanilla, "TheWorld.PersistentLevel.Main_Sequence", [], [], [], backup: false));
        Assert.Throws<InvalidOperationException>(() =>
            PropertyEditor.SetProperties(MEGame.LE1, vanilla, [new PropertyChange("#1", "Tag", "x")], backup: false));
        Assert.Throws<InvalidOperationException>(() =>
            TalkFiles.Set(MEGame.LE1, vanilla, [new TlkString(1, "x")], null, backup: false));
        Assert.Throws<InvalidOperationException>(() =>
            PackageBatch.Run(MEGame.LE1, vanilla, [JsonObj("""{"op":"tlk_set","strings":[{"id":1,"text":"x"}]}""")], backup: false));
    }

    [TestMethod]
    public void PkgBatch_MixedOpsAndAliases_RunInOneAtomicSave()
    {
        TestSetup.RequireGame();
        var dir = TestSetup.NewFolder("pkg-batch-mixed");
        var levelPath = Path.Combine(dir, "BIOA_PB01.pcc");
        LevelCreator.Create(MEGame.LE1, levelPath);

        // Create a second package holding a BioTlkFile to test export_import + export_rename + tlk_set in one batch.
        var srcPath = CreateEmptyTlkPackage("pkg-batch-src", "SrcTlk.pcc", "GlobalTlk_tlk");

        var ops = new[]
        {
            JsonObj("""
                {
                  "op": "kismet_batch",
                  "sequence": "TheWorld.PersistentLevel.Main_Sequence",
                  "objects": [
                    {"name": "evt", "className": "SeqEvent_RemoteEvent"},
                    {"name": "log", "className": "SeqAct_Log"}
                  ],
                  "links": [{"source": "evt", "kind": "output", "link": "Out", "target": "log"}],
                  "sets": [{"export": "evt", "propertyPath": "EventName", "value": "re_PkgBatch"}]
                }
                """),
            JsonObj("""{"op": "kismet_add", "sequence": "TheWorld.PersistentLevel.Main_Sequence", "className": "SeqVar_Int", "name": "num"}"""),
            JsonObj("""{"op": "kismet_link", "source": "log", "kind": "variable", "link": "Int", "target": "num"}"""),
            JsonObj("""{"op": "export_set_batch", "changes": [{"export": "num", "propertyPath": "IntValue", "value": "77"}]}"""),
            JsonObj($$"""{"op": "export_import", "sourcePackage": {{JsonSerializer.Serialize(srcPath)}}, "export": "GlobalTlk_tlk", "name": "tlkA"}"""),
            JsonObj("""{"op": "export_clone", "export": "tlkA", "addToLevelActors": false, "name": "tlkB"}"""),
            JsonObj("""{"op": "export_rename", "export": "tlkB", "newName": "GlobalTlk_tlk_M"}"""),
            JsonObj("""{"op": "tlk_set", "exports": ["tlkA", "tlkB"], "strings": [{"id": 74990001, "text": "Batch Hello"}]}"""),
        };

        var result = PackageBatch.Run(MEGame.LE1, levelPath, ops, backup: false);
        Assert.IsNull(result.BackupPath);
        Assert.AreEqual(ops.Length, result.OpsRun);
        Assert.IsTrue(result.Named.ContainsKey("evt"));
        Assert.IsTrue(result.Named.ContainsKey("log"));
        Assert.IsTrue(result.Named.ContainsKey("num"));
        Assert.IsTrue(result.Named.ContainsKey("tlkA"));
        Assert.IsTrue(result.Named.ContainsKey("tlkB"));

        // Verify kismet_batch sub-result includes full Created ExportRow map (contract #14/#15).
        var kbSub = (KismetBatchOpResult)result.Results[0].Result;
        Assert.AreEqual("SeqEvent_RemoteEvent", kbSub.Created["evt"].ClassName);
        Assert.AreEqual(result.Named["evt"], kbSub.Created["evt"].UIndex);

        // Verify TLKs were written to both exports.
        var tlks = TalkFiles.Get(MEGame.LE1, levelPath, null, null, null, 50, ids: [74990001]);
        Assert.HasCount(2, tlks);
        Assert.IsTrue(tlks.All(t => t.Strings.Single().Text == "Batch Hello"));

        // Failure midway leaves file untouched.
        var snapshot = File.ReadAllBytes(levelPath);
        var failingOps = new[]
        {
            JsonObj("""{"op": "export_set_batch", "changes": [{"export": "TheWorld.PersistentLevel.Main_Sequence", "propertyPath": "ObjName", "value": "Mutated"}]}"""),
            JsonObj("""{"op": "unknown_op"}"""),
        };
        Assert.Throws<ArgumentException>(() => PackageBatch.Run(MEGame.LE1, levelPath, failingOps, backup: false));
        CollectionAssert.AreEqual(snapshot, File.ReadAllBytes(levelPath));
    }

    [TestMethod]
    public void PkgBatch_ConvAddNodeAndLink_RunInOneSave()
    {
        var gameDir = TestSetup.RequireGame();
        var vanilla = Path.Combine(gameDir, "Game", "ME1", "BioGame", "CookedPCConsole", "BIOA_CRD00_LOC_INT.pcc");
        if (!File.Exists(vanilla)) Assert.Inconclusive("BIOA_CRD00_LOC_INT.pcc not found.");

        var copy = Path.Combine(TestSetup.NewFolder("pkg-batch-conv"), "BIOA_CRD00_LOC_INT.pcc");
        File.Copy(vanilla, copy);

        string convPath;
        using (var pcc = PackageInspector.OpenPartial(MEGame.LE1, copy, _ => false))
        {
            var conv = pcc.Exports.FirstOrDefault(e => e.ClassName == "BioConversation");
            if (conv is null) Assert.Inconclusive("No BioConversation in BIOA_CRD00_LOC_INT.pcc.");
            convPath = conv.InstancedFullPath;
        }

        var ops = new[]
        {
            JsonObj($$"""{"op": "conv_add_node", "export": {{JsonSerializer.Serialize(convPath)}}, "template": "E0", "strRef": 74991001}"""),
            JsonObj($$"""{"op": "conv_add_node", "export": {{JsonSerializer.Serialize(convPath)}}, "template": "R0", "strRef": 74991002}"""),
        };
        var r1 = PackageBatch.Run(MEGame.LE1, copy, ops, backup: false);
        var addedE = (BatchConvNodeAdded)r1.Results[0].Result;
        var addedR = (BatchConvNodeAdded)r1.Results[1].Result;
        Assert.StartsWith("E", addedE.Node);
        Assert.StartsWith("R", addedR.Node);

        var linkOps = new[]
        {
            JsonObj($$"""{"op": "conv_link", "export": {{JsonSerializer.Serialize(convPath)}}, "from": {{JsonSerializer.Serialize(addedE.Node)}}, "to": {{JsonSerializer.Serialize(addedR.Node)}}, "paraphrase": 74991002, "category": "DEFAULT"}"""),
        };
        var r2 = PackageBatch.Run(MEGame.LE1, copy, linkOps, backup: false);
        var linked = (BatchConvLinkResult)r2.Results[0].Result;
        StringAssert.Contains(linked.Change, addedE.Node);
        StringAssert.Contains(linked.Change, addedR.Node);
    }

    [TestMethod]
    public void TalkFiles_MultiExport_IdsFilter_AndUnchangedSkip()
    {
        var path = CreateEmptyTlkPackage("tlk-multi", "TestTlk.pcc", "GlobalTlk_tlk", "GlobalTlk_tlk_M");

        // Write 3 strings to both exports in one call.
        var edit = TalkFiles.Set(
            MEGame.LE1,
            path,
            [new TlkString(101, "Alpha"), new TlkString(102, "Beta"), new TlkString(103, "Gamma")],
            export: null,
            exports: ["GlobalTlk_tlk", "GlobalTlk_tlk_M"],
            backup: true);
        Assert.IsNotNull(edit.BackupPath);
        Assert.HasCount(2, edit.Files);

        // Unchanged write skips save and backup.
        var mtimeBefore = File.GetLastWriteTimeUtc(path);
        var bytesBefore = File.ReadAllBytes(path);
        var noOp = TalkFiles.Set(
            MEGame.LE1,
            path,
            [new TlkString(101, "Alpha"), new TlkString(103, "Gamma")],
            export: null,
            exports: ["GlobalTlk_tlk", "GlobalTlk_tlk_M"],
            backup: true);
        Assert.IsNull(noOp.BackupPath, "unchanged tlk_set should skip saving");
        Assert.AreEqual(mtimeBefore, File.GetLastWriteTimeUtc(path));
        CollectionAssert.AreEqual(bytesBefore, File.ReadAllBytes(path));

        // Multi-ID + single-export-via-exports filtering.
        var got = TalkFiles.Get(MEGame.LE1, path, export: null, id: null, textContains: null, limit: 50,
            exports: ["GlobalTlk_tlk_M"], ids: [101, 103]);
        Assert.HasCount(1, got);
        Assert.AreEqual("GlobalTlk_tlk_M", got[0].TalkFile.InstancedFullPath);
        CollectionAssert.AreEquivalent(new[] { 101, 103 }, got[0].Strings.Select(s => s.Id).ToList());

        // Passing both export and exports is refused.
        Assert.Throws<ArgumentException>(() =>
            TalkFiles.Get(MEGame.LE1, path, export: "GlobalTlk_tlk", id: null, textContains: null, limit: 50, exports: ["GlobalTlk_tlk_M"]));
        Assert.Throws<ArgumentException>(() =>
            TalkFiles.Set(MEGame.LE1, path, [new TlkString(101, "X")], export: "GlobalTlk_tlk", exports: ["GlobalTlk_tlk_M"]));
    }

    [TestMethod]
    public void PlotMaps_FromParam_RoundTrips_AndMultiIdGet()
    {
        TestSetup.RequireGame();
        var i1 = (BioStateEventElementInt)PlotMaps.Parse("int 1002 = 0 (from param) [v1]");
        Assert.IsTrue(i1.UseParam);
        Assert.AreEqual(1002, i1.GlobalInt);
        Assert.AreEqual(0, i1.NewValue);
        Assert.IsFalse(i1.Increment);
        Assert.AreEqual(1, i1.InstanceVersion);

        var i2 = (BioStateEventElementInt)PlotMaps.Parse("int 1003 += param");
        Assert.IsTrue(i2.UseParam);
        Assert.AreEqual(1003, i2.GlobalInt);
        Assert.AreEqual(0, i2.NewValue);
        Assert.IsTrue(i2.Increment);
        Assert.AreEqual(1, i2.InstanceVersion);

        var b1 = (BioStateEventElementBool)PlotMaps.Parse("bool 8421 = param");
        Assert.IsTrue(b1.UseParam);
        Assert.AreEqual(8421, b1.GlobalBool);
        Assert.IsFalse(b1.NewState);

        var f1 = (BioStateEventElementFloat)PlotMaps.Parse("float 7 = 0 (from param)");
        Assert.IsTrue(f1.UseParam);
        Assert.AreEqual(7, f1.GlobalFloat);
        Assert.AreEqual(0f, f1.NewValue);
        Assert.AreEqual(1, f1.InstanceVersion);

        var path = Path.Combine(TestSetup.NewFolder("plot-fromparam"), "PlotManagerAutoDLC_MOD_ParamTest.pcc");
        PlotMaps.NewPackage(MEGame.LE1, path);
        PlotMaps.SetEvent(MEGame.LE1, path, "StateTransitionMap", 9301, ["int 1002 = param", "bool 8421 = false (from param)"]);
        PlotMaps.SetEvent(MEGame.LE1, path, "StateTransitionMap", 9302, ["int 1003 += param"]);
        PlotMaps.SetEvent(MEGame.LE1, path, "StateTransitionMap", 9303, ["float 7 = param"]);

        var got = PlotMaps.Get(MEGame.LE1, path, "StateTransitionMap", id: null, fromId: null, toId: null, touches: null, limit: 50, ids: [9301, 9303]);
        Assert.AreEqual(3, got.EventCount);
        Assert.AreEqual(2, got.Matches);
        CollectionAssert.AreEqual(new[] { 9301, 9303 }, got.Events.Select(e => e.Id).ToList());
        StringAssert.Contains(got.Events[0].Elements[0], "(from param)");
        StringAssert.Contains(got.Events[0].Elements[1], "(from param)");
        StringAssert.Contains(got.Events[1].Elements[0], "(from param)");
    }

    [TestMethod]
    public void QuestMaps_MultiId_AndResolveStringsFalse()
    {
        TestSetup.RequireGame();
        var path = Path.Combine(TestSetup.NewFolder("quest-multi"), "PlotManagerAutoDLC_MOD_QuestTest.pcc");
        PlotMaps.NewPackage(MEGame.LE1, path);
        foreach (var qid in new[] { 9401, 9402, 9403 })
        {
            QuestMaps.Set(
                MEGame.LE1, path, "QuestMap", qid, isMission: false,
                goals: [new QuestGoalSpec(74990010, 74990011)],
                tasks: [new QuestTaskSpec(74990012, 74990013)],
                plotItems: [],
                evals: [],
                remove: false);
        }

        var info = (QuestMapInfo)QuestMaps.Get(
            MEGame.LE1, path, "QuestMap", questId: null, touches: null, language: "INT", limit: 20,
            questIds: [9401, 9403], resolveStrings: false);
        Assert.AreEqual(3, info.QuestCount);
        CollectionAssert.AreEqual(new[] { 9401, 9403 }, info.Quests.Select(q => q.Id).ToList());
        Assert.IsNull(info.Quests[0].Goals[0].NameText, "resolveStrings: false should skip string resolution");
    }

    [TestMethod]
    public void ScriptLibCache_NeverLocksPackage_AndInvalidatesOnDiskChange()
    {
        var gameDir = TestSetup.RequireGame();
        var vanilla = Path.Combine(gameDir, "Game", "ME1", "BioGame", "CookedPCConsole", "PlotManager.pcc");
        if (!File.Exists(vanilla)) Assert.Inconclusive("PlotManager.pcc not found.");

        var copy = Path.Combine(TestSetup.NewFolder("scriptlib-cache"), "PlotManager.pcc");
        File.Copy(vanilla, copy);

        // First decompile populates ScriptLibCache; second hits cache.
        var first = ScriptDecompiler.Decompile(MEGame.LE1, copy, "BioAutoConditionals");
        var second = ScriptDecompiler.Decompile(MEGame.LE1, copy, "BioAutoConditionals");
        Assert.AreEqual(first, second);
        StringAssert.Contains(first, "BioAutoConditionals");

        // Saving over the exact same file while cached must succeed (no held Windows file handle).
        using (var pcc = MEPackageHandler.OpenMEPackage(copy, forceLoadFromDisk: true))
        {
            pcc.FindNameOrAdd("ScriptLibCacheUnlockProbe");
            PackageWriter.Save(pcc, backup: false);
        }
        // Touch write time forward to guarantee signature movement even within one filesystem tick.
        File.SetLastWriteTimeUtc(copy, File.GetLastWriteTimeUtc(copy).AddSeconds(2));

        var afterSave = ScriptDecompiler.Decompile(MEGame.LE1, copy, "BioAutoConditionals");
        Assert.AreEqual(first, afterSave);
    }

    [TestMethod]
    public void GlobalStringsAndIdAllocator_CacheInvalidates_AndCollectManyMatchesCollect()
    {
        TestSetup.RequireGame();
        var dlcRoot = Path.Combine(TestSetup.NewFolder("id-cache"), "DLC_MOD_CacheTest");
        var cooked = Path.Combine(dlcRoot, "CookedPCConsole");
        Directory.CreateDirectory(cooked);

        var tlkPath = Path.Combine(cooked, "DLC_MOD_CacheTest_GlobalTlk.pcc");
        using (var pcc = MEPackageHandler.CreateMemoryEmptyPackage(tlkPath, MEGame.LE1))
        {
            var h = new HuffmanCompression();
            h.LoadInputData([new TLKStringRef(74995001, "Before")]);
            var exp = pcc.CreateExport("GlobalTlk_tlk", "BioTlkFile", indexed: false);
            h.SerializeTalkfileToExport(exp);
            PackageWriter.Save(pcc, backup: false, path: tlkPath);
        }

        var plotPath = Path.Combine(cooked, "PlotManagerAutoDLC_MOD_CacheTest.pcc");
        PlotMaps.NewPackage(MEGame.LE1, plotPath);
        PlotMaps.SetEvent(MEGame.LE1, plotPath, "StateTransitionMap", 9450, ["bool 9451 = true", "int 9452 = 5"]);
        QuestMaps.Set(MEGame.LE1, plotPath, "QuestMap", 9453, false, [new QuestGoalSpec(74995001, 74995001)],
            [new QuestTaskSpec(74995001, 74995001)], [], [], false);

        File.WriteAllText(Path.Combine(dlcRoot, "AutoLoad.ini"),
            "[ME1DLCMOUNT]\nModMount=7499\n[Packages]\nGlobalTalkTable1=DLC_MOD_CacheTest_GlobalTlk.GlobalTlk_tlk\n"
            + "PlotManagerStateTransitionMap1=PlotManagerAutoDLC_MOD_CacheTest.StateTransitionMap\n"
            + "PlotManagerQuestMap1=PlotManagerAutoDLC_MOD_CacheTest.QuestMap\n");

        // Verify GlobalStrings sees initial text and invalidates when TLK changes on disk.
        var s1 = GlobalStrings.Load(MEGame.LE1, "INT", [dlcRoot]);
        Assert.AreEqual("Before", s1[74995001]);

        TalkFiles.Set(MEGame.LE1, tlkPath, [new TlkString(74995001, "After"), new TlkString(74995002, "Added")], null, backup: false);
        File.SetLastWriteTimeUtc(tlkPath, File.GetLastWriteTimeUtc(tlkPath).AddSeconds(2));
        var s2 = GlobalStrings.Load(MEGame.LE1, "INT", [dlcRoot]);
        Assert.AreEqual("After", s2[74995001]);
        Assert.AreEqual("Added", s2[74995002]);

        // Verify CollectMany matches individual Collect calls across kinds.
        string[] kinds = ["transition", "bool", "int", "quest", "strref"];
        var manyNotes = new List<string>();
        var many = IdAllocator.CollectMany(MEGame.LE1, kinds, [dlcRoot], [], manyNotes);
        foreach (var kind in kinds)
        {
            var singleNotes = new List<string>();
            var single = IdAllocator.Collect(MEGame.LE1, kind, [dlcRoot], [], singleNotes);
            var manyOwn = many[kind].Where(s => s.Name.StartsWith("DLC_MOD_CacheTest", StringComparison.OrdinalIgnoreCase))
                .SelectMany(s => s.Ids).Order().ToList();
            var singleOwn = single.Where(s => s.Name.StartsWith("DLC_MOD_CacheTest", StringComparison.OrdinalIgnoreCase))
                .SelectMany(s => s.Ids).Order().ToList();
            CollectionAssert.AreEqual(singleOwn, manyOwn, $"CollectMany vs Collect mismatch for {kind}");
        }
        Assert.IsTrue(many["transition"].Any(s => s.Name.StartsWith("DLC_MOD_CacheTest") && s.Ids.Contains(9450)));
        Assert.IsTrue(many["bool"].Any(s => s.Name.StartsWith("DLC_MOD_CacheTest") && s.Ids.Contains(9451)));
        Assert.IsTrue(many["int"].Any(s => s.Name.StartsWith("DLC_MOD_CacheTest") && s.Ids.Contains(9452)));
        Assert.IsTrue(many["quest"].Any(s => s.Name.StartsWith("DLC_MOD_CacheTest") && s.Ids.Contains(9453)));
        Assert.IsTrue(many["strref"].Any(s => s.Name.StartsWith("DLC_MOD_CacheTest") && s.Ids.Contains(74995002)));
    }

    [TestMethod]
    public void KismetReader_LargeVanillaSequence_IsFastAndDeterministic()
    {
        var gameDir = TestSetup.RequireGame();
        var pkg = Path.Combine(gameDir, "Game", "ME1", "BioGame", "CookedPCConsole", "BIOA_END70_02B_DSG_LOC_INT.pcc");
        if (!File.Exists(pkg)) Assert.Inconclusive("BIOA_END70_02B_DSG_LOC_INT.pcc not found.");

        var sw = Stopwatch.StartNew();
        var first = KismetReader.Read(MEGame.LE1, pkg, "end90_saren_N.Node_Data_Sequence", trace: false, show: "all", recurse: false);
        var firstMs = sw.ElapsedMilliseconds;

        sw.Restart();
        var second = KismetReader.Read(MEGame.LE1, pkg, "end90_saren_N.Node_Data_Sequence", trace: false, show: "all", recurse: false);
        var secondMs = sw.ElapsedMilliseconds;

        Assert.AreEqual(first, second);
        StringAssert.Contains(first, "BioSeqEvt_ConvNode");
        StringAssert.Contains(first, "SeqAct_Interp");
        Assert.IsLessThan(2000, secondMs, $"Expected fast KismetReader read, got first={firstMs} ms, second={secondMs} ms");
    }

    [TestMethod]
    public void OpenLazy_ReadTools_NeverLockFileForImmediateOverwrite()
    {
        TestSetup.RequireGame();
        var levelPath = Path.Combine(TestSetup.NewFolder("openlazy-unlock"), "BIOA_UL01.pcc");
        LevelCreator.Create(MEGame.LE1, levelPath);

        // Call every OpenLazy-backed read tool on the same file, then overwrite it immediately without GC.
        _ = KismetReader.Read(MEGame.LE1, levelPath, "TheWorld.PersistentLevel.Main_Sequence", trace: false, show: "all", recurse: false);
        _ = ExportInspector.GetProperties(MEGame.LE1, levelPath, "TheWorld.PersistentLevel.Main_Sequence");
        _ = ExportDiffer.Diff(MEGame.LE1, levelPath, "TheWorld.PersistentLevel.Main_Sequence", levelPath, "TheWorld.PersistentLevel.Main_Sequence", children: false, ignore: [], limit: 50);

        var res = KismetEditor.Batch(
            MEGame.LE1,
            levelPath,
            "TheWorld.PersistentLevel.Main_Sequence",
            [new KismetBatchObject("evt", "SeqEvent_RemoteEvent")],
            [],
            [new PropertyChange("evt", "EventName", "re_Unlocked")],
            backup: false);
        Assert.HasCount(1, res.Created);
    }

    [TestMethod]
    public void ExportGetAndDiff_CustomModClassWithStructAndEnumDefaults_ReadsAllProperties()
    {
        TestSetup.RequireGame();
        var dir = TestSetup.NewFolder("custom-schema-cdo");

        string CompileProbe(string fileName, string pollInterval, string secondWeight)
        {
            var path = Path.Combine(dir, fileName);
            var source = $$"""
                class CustomSchemaProbe extends Object;

                enum EProbeMode
                {
                    PM_Idle,
                    PM_Active
                };

                struct FProbeView
                {
                    var name ViewTag;
                    var float Weight;
                    var bool bEnabled;
                };

                var float PollInterval;
                var EProbeMode Mode;
                var array<FProbeView> Views;

                function int HelperBetweenFields()
                {
                    return 1;
                }

                defaultproperties
                {
                    PollInterval = {{pollInterval}}
                    Mode = EProbeMode.PM_Active
                    Views = ({ViewTag = 'dock', Weight = 1.5, bEnabled = true}, {ViewTag = 'transit', Weight = {{secondWeight}}, bEnabled = false})
                }
                """;
            using var pkg = MEPackageHandler.CreateMemoryEmptyPackage(path, MEGame.LE1);
            using var cache = new PackageCache();
            var usop = new UnrealScriptOptionsPackage { Cache = cache };
            var log = UnrealScriptCompiler.CompileLooseClasses(pkg,
                [new UnrealScriptCompiler.LooseClassPackage("CustomSchemaMod", [new UnrealScriptCompiler.LooseClass("CustomSchemaProbe", source, "CustomSchemaProbe.uc")])],
                usop);
            Assert.IsFalse(log.HasErrors, string.Join("\n", log.Content));
            PackageWriter.Save(pkg, backup: false, path: path);
            return path;
        }

        var pkgA = CompileProbe("ProbeA.pcc", "0.25", "3.5");
        var pkgB = CompileProbe("ProbeB.pcc", "0.5", "7.25");

        var dump = ExportInspector.GetProperties(MEGame.LE1, pkgA, "CustomSchemaMod.Default__CustomSchemaProbe");
        StringAssert.Contains(dump, "PollInterval = 0.25");
        StringAssert.Contains(dump, "Mode = EProbeMode.PM_Active");
        StringAssert.Contains(dump, "Views (array, 2)");
        StringAssert.Contains(dump, "ViewTag = dock");
        StringAssert.Contains(dump, "Weight = 3.5");

        var diff = ExportDiffer.Diff(MEGame.LE1, pkgA, "CustomSchemaMod.Default__CustomSchemaProbe", pkgB, null, children: false, ignore: [], limit: 50);
        Assert.IsGreaterThan(0, diff.Same, "unchanged properties should match");
        Assert.IsTrue(diff.Differences.Any(d => d.Property == "PollInterval" && d.Ours == "0.25" && d.Theirs == "0.5"),
            string.Join("; ", diff.Differences));
        Assert.IsTrue(diff.Differences.Any(d => d.Property == "Views[1].Weight" && d.Ours == "3.5" && d.Theirs == "7.25"),
            string.Join("; ", diff.Differences));
    }
}
