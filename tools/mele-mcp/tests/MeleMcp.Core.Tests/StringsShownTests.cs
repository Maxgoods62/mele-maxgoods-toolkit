using System.Diagnostics;
using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.TLK;
using LegendaryExplorerCore.TLK.ME1;
using LegendaryExplorerCore.Unreal;

namespace MeleMcp.Core.Tests;

/// <summary>
/// strings_shown's model of how LE1 picks a string (<see cref="GlobalTalkTables"/>) and the findings built on it, on small
/// fake games under <see cref="TestSetup.Temp"/>: a base CookedPCConsole and DLC folders with GlobalTlk packages made here.
/// The cases are the ones the Galaxy Map Normandy Russian report turned on (2026-11-28): which file a code reads, which
/// copy of a file name wins, which folders the TOC holds, which table a male Shepard reads. LEC saves an LE package with the
/// game's Oodle DLL: no game, no test. The id scan compiles a class with lectool (LECTOOL, which scripts/test.sh sets).
/// </summary>
[TestClass]
public class StringsShownTests
{
    private const string Female = "GlobalTlk_tlk";
    private const string Male = "GlobalTlk_tlk_M";

    private sealed record T(string Export, Dictionary<int, string> Strings, bool NotForServer = false);

    private static T Both(int id, string text) => new(Female, new() { [id] = text });

    /// <summary>A package in <paramref name="folder"/> with one BioTlkFile per table; a dotted export goes under a package export.</summary>
    private static void Tlk(string folder, string file, params T[] tables)
    {
        TestSetup.RequireGame();
        Directory.CreateDirectory(folder);
        var path = Path.Combine(folder, file);
        PackageWriter.Create(path, MEGame.LE1);
        using (var pcc = MEPackageHandler.OpenMEPackage(path, forceLoadFromDisk: true))
        {
            foreach (var t in tables)
            {
                var dot = t.Export.LastIndexOf('.');
                var parent = dot < 0 ? null : pcc.FindExport(t.Export[..dot]) ?? pcc.CreatePackageExport(new NameReference(t.Export[..dot]));
                var exp = pcc.CreateExport(new NameReference(t.Export[(dot + 1)..]), "BioTlkFile", parent, indexed: false);
                if (t.NotForServer) exp.ObjectFlags |= UnrealFlags.EObjectFlags.NotForServer;
                var huffman = new HuffmanCompression();
                huffman.LoadInputData(t.Strings.Select(s => new TLKStringRef(s.Key, s.Value)).ToList());
                huffman.SerializeTalkfileToExport(exp);
            }
            PackageWriter.Save(pcc, backup: false);
        }
    }

    /// <summary>The same strings in both tables, as lectool tlkpackage writes them.</summary>
    private static void TlkBoth(string folder, string file, Dictionary<int, string> strings) =>
        Tlk(folder, file, new T(Female, strings), new T(Male, strings));

    /// <summary>
    /// A DLC folder with an AutoLoad.ini: its GlobalTalkTable lines (package names, export GlobalTlk_tlk) and an
    /// [ME1DLCMOUNT] ModMount (none when <paramref name="mount"/> is null).
    /// </summary>
    private static GlobalTalkTables.Folder Dlc(string game, string name, int? mount, params string[] tablePackages)
    {
        var dir = Path.Combine(game, "DLC", name);
        Directory.CreateDirectory(Path.Combine(dir, "CookedPCConsole"));
        var lines = tablePackages.Select((p, i) => $"GlobalTalkTable{i + 1}={p}.{Female}");
        string[] mountLines = mount is null ? [] : ["[ME1DLCMOUNT]", $"ModMount={mount}"];
        File.WriteAllLines(Path.Combine(dir, "AutoLoad.ini"), ["[Packages]", .. lines, .. mountLines]);
        return GlobalTalkTables.FromFolder(dir);
    }

    private static string Cooked(GlobalTalkTables.Folder dlc) => Path.Combine(dlc.Path, "CookedPCConsole");

    private static string NewGame(string name)
    {
        var game = TestSetup.NewFolder(name);
        Directory.CreateDirectory(Path.Combine(game, "CookedPCConsole"));
        return game;
    }

    private static GlobalTalkTables Model(string game, params GlobalTalkTables.Folder[] dlcs) => new(Path.Combine(game, "CookedPCConsole"), dlcs);

    private static string Shown(GlobalTalkTables model, int id, string code, TlkGender gender = TlkGender.Female) => model.Find(id, code, gender).Text;

    private static StringsShownResult Check(GlobalTalkTables model, GlobalTalkTables.Folder mod, string[] codes, string? expect = null, string[]? given = null)
    {
        var notes = new List<string>();
        var expected = expect is null ? null : StringsShown.ReadExpected(expect, notes);
        return StringsShown.Run(model, [mod], null, codes, expected, 1000, notes, given);
    }

    private static string Describe(StringsShownResult result) =>
        string.Join("\n", result.Findings.Select(f => $"{f.Severity} {f.Check} {f.Id} [{string.Join(" ", f.Codes)}] {f.Gender}: {f.Message} WHERE {f.Where}")
                          .Concat(result.Notes.Select(n => "note: " + n)));

    private static List<ShownFinding> Of(StringsShownResult result, string check) => result.Findings.Where(f => f.Check == check).ToList();

    /// <summary>
    /// A code reads &lt;Pkg&gt;_&lt;code&gt;, else &lt;Pkg&gt;_INT, else &lt;Pkg&gt;: RA with no _RA file reads English, not the _RU
    /// file (from the exe's code), and an _INT file comes before the plain one for INT and for every code without its own file.
    /// </summary>
    [TestMethod]
    public void FileChoice_OwnCodeThenIntThenPlain_AndRaNeverReadsRu()
    {
        var game = NewGame("shown-files");
        var mod = Dlc(game, "DLC_MOD_A", 7422, "A_GlobalTlk");
        TlkBoth(Cooked(mod), "A_GlobalTlk.pcc", new() { [1] = "plain" });
        TlkBoth(Cooked(mod), "A_GlobalTlk_RU.pcc", new() { [1] = "ru" });
        TlkBoth(Cooked(mod), "A_GlobalTlk_FR.pcc", new() { [1] = "fr" });

        var model = Model(game, mod);
        Assert.AreEqual("ru", Shown(model, 1, "RU"));
        Assert.AreEqual("plain", Shown(model, 1, "RA"), "RA has no file of its own: it reads the English file, not _RU");
        Assert.IsFalse(model.FileFor("A_GlobalTlk", "RA")!.Exact);
        Assert.AreEqual("plain", Shown(model, 1, "INT"));

        TlkBoth(Cooked(mod), "A_GlobalTlk_INT.pcc", new() { [1] = "int" });
        model = Model(game, mod);
        Assert.AreEqual("int", Shown(model, 1, "INT"), "_INT comes before the plain file");
        Assert.AreEqual("int", Shown(model, 1, "RA"), "a code without its own file reads _INT first");
        Assert.AreEqual("fr", Shown(model, 1, "FR"));
    }

    /// <summary>
    /// A file name is one path, the copy in the highest-mount folder, even a folder with no AutoLoad.ini line (a translation
    /// mod's same-named copy, proven in game at 7481 over 7422). Two tables with an id: the one loaded last, the higher mount, answers.
    /// </summary>
    [TestMethod]
    public void HighestMount_WinsTheFileName_AndAnswersFirst()
    {
        var game = NewGame("shown-mounts");
        var mod = Dlc(game, "DLC_MOD_A", 7422, "A_GlobalTlk");
        var low = Dlc(game, "DLC_MOD_Low", 50, "Low_GlobalTlk");
        var translation = Dlc(game, "DLC_MOD_Translation", 7481);
        TlkBoth(Cooked(mod), "A_GlobalTlk.pcc", new() { [1] = "mod", [5] = "mod 5" });
        TlkBoth(Cooked(mod), "A_GlobalTlk_RA.pcc", new() { [1] = "mod ra", [5] = "mod ra 5" });
        TlkBoth(Cooked(translation), "A_GlobalTlk_RA.pcc", new() { [1] = "translation ra" });
        TlkBoth(Cooked(low), "Low_GlobalTlk.pcc", new() { [5] = "low 5" });

        // The order passed in must not matter: the game sorts by mount.
        var model = Model(game, translation, mod, low);
        var answer = model.Find(1, "RA", TlkGender.Female);
        Assert.AreEqual("translation ra", answer.Text);
        Assert.AreEqual("DLC_MOD_Translation", answer.Table!.File.Holder!.Name, "the file comes from the higher mount");
        Assert.AreEqual("DLC_MOD_A", answer.Table.Owner!.Name, "the table is still loaded by the mod's line");
        Assert.AreEqual("low 5", Shown(model, 5, "RA"), "the translation's file replaces the mod's whole _RA file, which had 5: the next table down answers");
        Assert.AreEqual("mod 5", Shown(model, 5, "INT"), "7422 answers before 50");
    }

    /// <summary>
    /// The Autoload ASI asks NotForServer-flagged tables first, from the last loaded down: of two flagged tables the higher
    /// mount answers, and both beat an unflagged table of a higher mount. Its loop ends with the base game's table, so a
    /// flagged base table also answers before an unflagged DLC table (the base game's are not flagged; this pins the loop).
    /// </summary>
    [TestMethod]
    public void NotForServerTables_AnswerFirst_LastLoadedFirst_TheBaseGameLast()
    {
        var game = NewGame("shown-flag");
        var high = Dlc(game, "DLC_MOD_High", 9000, "High_GlobalTlk");
        var low = Dlc(game, "DLC_MOD_FlaggedLow", 10, "FlaggedLow_GlobalTlk");
        var mid = Dlc(game, "DLC_MOD_FlaggedMid", 500, "FlaggedMid_GlobalTlk");
        Tlk(Cooked(high), "High_GlobalTlk.pcc", new T(Female, new() { [7] = "high", [8] = "high 8" }));
        Tlk(Cooked(low), "FlaggedLow_GlobalTlk.pcc", new T(Female, new() { [7] = "flagged 10" }, NotForServer: true));
        Tlk(Cooked(mid), "FlaggedMid_GlobalTlk.pcc", new T(Female, new() { [7] = "flagged 500" }, NotForServer: true));
        Tlk(Path.Combine(game, "CookedPCConsole"), "Startup_INT.pcc", new T("GlobalTlk." + Female, new() { [8] = "vanilla flagged" }, NotForServer: true));

        var model = Model(game, high, low, mid);
        Assert.AreEqual("flagged 500", Shown(model, 7, "INT"), "of the flagged tables, the last loaded answers");
        Assert.AreEqual("vanilla flagged", Shown(model, 8, "INT"), "a flagged base table answers before an unflagged DLC one");
    }

    /// <summary>
    /// Male Shepard reads only the _M table, female only the plain one. A table that has no _M export loads nothing for a
    /// male Shepard: a lower table answers him. The base game's table (Startup_&lt;code&gt;.pcc) answers what no DLC has.
    /// </summary>
    [TestMethod]
    public void Gender_MaleReadsOnlyTheMTable_AndTheBaseGameAnswersLast()
    {
        var game = NewGame("shown-gender");
        var low = Dlc(game, "DLC_MOD_Low", 100, "Low_GlobalTlk");
        var high = Dlc(game, "DLC_MOD_High", 200, "High_GlobalTlk");
        Tlk(Cooked(low), "Low_GlobalTlk.pcc", new T(Female, new() { [1] = "low f" }), new T(Male, new() { [1] = "low m" }));
        Tlk(Cooked(high), "High_GlobalTlk.pcc", new T(Female, new() { [1] = "high f only" }));
        Tlk(Path.Combine(game, "CookedPCConsole"), "Startup_INT.pcc",
            new T("GlobalTlk." + Female, new() { [1] = "vanilla f", [2] = "vanilla 2 f" }), new T("GlobalTlk." + Male, new() { [2] = "vanilla 2 m" }));

        var model = Model(game, low, high);
        Assert.AreEqual("high f only", Shown(model, 1, "INT", TlkGender.Female));
        Assert.AreEqual("low m", Shown(model, 1, "INT", TlkGender.Male), "the high table has no _M: it is not loaded for a male Shepard");
        Assert.AreEqual("vanilla 2 f", Shown(model, 2, "INT", TlkGender.Female));
        Assert.AreEqual("vanilla 2 m", Shown(model, 2, "INT", TlkGender.Male));
        var none = model.Find(3, "INT", TlkGender.Male);
        Assert.AreEqual("", none.Text);
        Assert.IsNull(none.Table);
    }

    /// <summary>
    /// The table that has the id answers even when its text is empty: the model's choice (both searches stop at the first
    /// table that has the id; whether an empty text counts was not tested in game). The finding names that table.
    /// </summary>
    [TestMethod]
    public void EmptyText_InTheTableThatAnswers_ShowsEmpty()
    {
        var game = NewGame("shown-empty");
        var low = Dlc(game, "DLC_MOD_Low", 100, "Low_GlobalTlk");
        var high = Dlc(game, "DLC_MOD_High", 200, "High_GlobalTlk");
        TlkBoth(Cooked(low), "Low_GlobalTlk.pcc", new() { [1] = "low" });
        TlkBoth(Cooked(high), "High_GlobalTlk.pcc", new() { [1] = "" });

        var model = Model(game, low, high);
        var answer = model.Find(1, "INT", TlkGender.Female);
        Assert.AreEqual("", answer.Text);
        Assert.AreEqual("DLC_MOD_High", answer.Table!.Owner!.Name);
        var missing = Of(Check(model, high, ["INT"]), "missing").Single();
        StringAssert.Contains(missing.Message, "has it empty");
    }

    /// <summary>
    /// Which folders the game uses (AutoTOC v2 and the Autoload ASI): an AutoLoad.ini with ModMount 0, or with none, closes the
    /// game at boot (an error); a DLC_ folder that is not DLC_MOD_ has its files in the TOC (its same-named copy wins) but its
    /// lines do not run; a folder not named DLC_ is not read at all. AutoTOC v3 reads only DLC_MOD_ folders.
    /// </summary>
    [TestMethod]
    public void Folders_AMountOfZeroOrNoneStopsTheGame_AndOnlyDlcModFoldersRunLines()
    {
        var game = NewGame("shown-folders");
        var mod = Dlc(game, "DLC_MOD_A", 100, "A_GlobalTlk");
        var zero = Dlc(game, "DLC_MOD_Zero", 0, "Zero_GlobalTlk");
        var none = Dlc(game, "DLC_MOD_None", null, "None_GlobalTlk");
        var plain = Dlc(game, "DLC_Plain", 500, "Plain_GlobalTlk");
        var other = Dlc(game, "Mods_Other", 600, "Other_GlobalTlk");
        TlkBoth(Cooked(mod), "A_GlobalTlk.pcc", new() { [1] = "a" });
        TlkBoth(Cooked(zero), "Zero_GlobalTlk.pcc", new() { [2] = "zero" });
        TlkBoth(Cooked(none), "None_GlobalTlk.pcc", new() { [3] = "none" });
        TlkBoth(Cooked(plain), "Plain_GlobalTlk.pcc", new() { [4] = "plain" });
        TlkBoth(Cooked(plain), "A_GlobalTlk.pcc", new() { [1] = "a from DLC_Plain" });
        TlkBoth(Cooked(other), "Other_GlobalTlk.pcc", new() { [5] = "other" });
        TlkBoth(Cooked(other), "A_GlobalTlk_RA.pcc", new() { [1] = "a from Mods_Other" });

        var model = Model(game, mod, zero, none, plain, other);
        var use = model.Uses.ToDictionary(u => u.Folder.Name);
        Assert.IsTrue(use["DLC_MOD_Zero"].StopsGame, "ModMount=0");
        Assert.IsTrue(use["DLC_MOD_None"].StopsGame, "no ModMount");
        Assert.IsTrue(use["DLC_Plain"].InToc);
        Assert.IsFalse(use["DLC_Plain"].RunsLines);
        Assert.IsFalse(use["Mods_Other"].InToc);
        Assert.IsFalse(use["Mods_Other"].RunsLines);
        CollectionAssert.AreEqual(new[] { "DLC_MOD_A" }, model.Lines.Select(l => l.Owner.Name).ToArray());
        Assert.AreEqual("a from DLC_Plain", Shown(model, 1, "INT"), "DLC_Plain's files are in the TOC at mount 500");
        Assert.AreEqual("a from DLC_Plain", Shown(model, 1, "RA"), "Mods_Other's _RA file is not in the TOC");
        foreach (var id in new[] { 2, 3, 4, 5 }) Assert.AreEqual("", Shown(model, id, "INT"), $"id {id}: its line does not run");

        var result = Check(model, mod, ["INT"], given: ["DLC_MOD_A", "DLC_Plain", "Mods_Other"]);
        var all = Describe(result);
        var mounts = Of(result, "mount");
        Assert.HasCount(2, mounts, all);
        Assert.IsTrue(mounts.All(f => f.Severity == "error" && f.Message.StartsWith("The game does not start", StringComparison.Ordinal)), all);
        Assert.IsTrue(mounts.Any(f => f.Message.Contains("ModMount = 0")) && mounts.Any(f => f.Message.Contains("has no ModMount")), all);
        var folders = Of(result, "folder").Select(f => f.Message).ToList();
        Assert.HasCount(2, folders, all);
        Assert.IsTrue(folders.Any(m => m.StartsWith("DLC_Plain's files are in the TOC, but its AutoLoad.ini lines do not run")), all);
        Assert.IsTrue(folders.Any(m => m.StartsWith("The game does not read Mods_Other's files")), all);

        var v3 = new GlobalTalkTables(Path.Combine(game, "CookedPCConsole"), [mod, plain], autoTocVersion: 3);
        Assert.IsFalse(v3.Uses.Single(u => u.Folder.Name == "DLC_Plain").InToc, "AutoTOC v3 reads only DLC_MOD_ folders");
        Assert.AreEqual("a", Shown(v3, 1, "INT"));
    }

    /// <summary>
    /// The DLC_ and DLC_MOD_ prefixes count only as written, in both ASIs. AutoTOC skips the folders DLC, Patches, Splash and
    /// Config only as written: a folder named patches is walked. The lines run in the order of the Autoload ASI's mount (the
    /// first ModMount line, any section), not AutoTOC v2's ([ME1DLCMOUNT] only).
    /// </summary>
    [TestMethod]
    public void Names_AreCaseSensitive_AndLinesRunByTheAutoloadAsisMount()
    {
        var game = NewGame("shown-case");
        var mod = Dlc(game, "DLC_MOD_C", 100, "C_GlobalTlk");
        TlkBoth(Cooked(mod), "C_GlobalTlk.pcc", new() { [1] = "c", [2] = "c 2" });
        TlkBoth(Path.Combine(mod.Path, "patches"), "C_GlobalTlk_IT.pcc", new() { [1] = "it in patches" });
        var lower = Dlc(game, "dlc_MOD_Lower", 700, "Lower_GlobalTlk");
        TlkBoth(Cooked(lower), "C_GlobalTlk.pcc", new() { [1] = "c from dlc_MOD_Lower" });
        TlkBoth(Cooked(lower), "Lower_GlobalTlk.pcc", new() { [3] = "lower" });
        var mixed = Dlc(game, "DLC_Mod_Mixed", 800, "Mixed_GlobalTlk");
        TlkBoth(Cooked(mixed), "Mixed_GlobalTlk.pcc", new() { [4] = "mixed" });

        // AutoTOC v2 reads 50 in [ME1DLCMOUNT]; the Autoload ASI reads the first ModMount line, 900.
        var splitDir = Path.Combine(game, "DLC", "DLC_MOD_Split");
        Directory.CreateDirectory(Path.Combine(splitDir, "CookedPCConsole"));
        File.WriteAllLines(Path.Combine(splitDir, "AutoLoad.ini"),
            ["[Packages]", $"GlobalTalkTable1=Split_GlobalTlk.{Female}", "[Old]", "ModMount=900", "[ME1DLCMOUNT]", "ModMount=50"]);
        var split = GlobalTalkTables.FromFolder(splitDir);
        TlkBoth(Cooked(split), "Split_GlobalTlk.pcc", new() { [2] = "split 2" });

        var model = Model(game, mod, lower, mixed, split);
        var use = model.Uses.ToDictionary(u => u.Folder.Name);
        Assert.IsFalse(use["dlc_MOD_Lower"].InToc, "AutoTOC v2 needs DLC_ as written");
        Assert.IsFalse(use["dlc_MOD_Lower"].RunsLines, "the Autoload ASI needs DLC_MOD_ as written");
        Assert.IsTrue(use["DLC_Mod_Mixed"].InToc);
        Assert.IsFalse(use["DLC_Mod_Mixed"].RunsLines, "DLC_Mod_ is not DLC_MOD_");
        Assert.AreEqual("c", Shown(model, 1, "INT"), "dlc_MOD_Lower's copy is not in the TOC");
        Assert.AreEqual("", Shown(model, 3, "INT"));
        Assert.AreEqual("", Shown(model, 4, "INT"));
        Assert.AreEqual("it in patches", Shown(model, 1, "IT"), "AutoTOC skips Patches only as written");

        Assert.AreEqual(50, use["DLC_MOD_Split"].TocMount);
        Assert.AreEqual(900, use["DLC_MOD_Split"].LoadMount);
        CollectionAssert.AreEqual(new[] { "DLC_MOD_C", "DLC_MOD_Split" }, model.Lines.Select(l => l.Owner.Name).ToArray());
        Assert.AreEqual("split 2", Shown(model, 2, "INT"), "loaded last (900), its table answers before DLC_MOD_C's (100)");
    }

    /// <summary>
    /// Two folders at one mount: AutoTOC keeps the one listed last (name order, whatever order they are given in) and none
    /// of the other's files, while the Autoload ASI still runs the other's lines. Hiding the mod's own folder is an error,
    /// another folder a warning.
    /// </summary>
    [TestMethod]
    public void SharedMount_OnlyTheFolderListedLastIsInTheToc_AndTheOthersLinesStillRun()
    {
        var game = NewGame("shown-shared");
        var mod = Dlc(game, "DLC_MOD_K1", 400, "K1_GlobalTlk", "K1u_GlobalTlk");
        var other = Dlc(game, "DLC_MOD_K2", 400);
        TlkBoth(Cooked(mod), "K1_GlobalTlk.pcc", new() { [1] = "k1" });
        TlkBoth(Cooked(mod), "K1u_GlobalTlk.pcc", new() { [2] = "k1 unique" });
        TlkBoth(Cooked(other), "K1_GlobalTlk.pcc", new() { [1] = "k2" });

        foreach (var model in new[] { Model(game, mod, other), Model(game, other, mod) })
        {
            Assert.AreEqual("k2", Shown(model, 1, "INT"), "DLC_MOD_K2 is listed after DLC_MOD_K1: AutoTOC keeps it at mount 400");
            Assert.AreEqual("", Shown(model, 2, "INT"), "K1u_GlobalTlk.pcc is only in DLC_MOD_K1, whose files are not in the TOC");
            CollectionAssert.AreEqual(new[] { "DLC_MOD_K2" }, model.Dlcs.Select(d => d.Name).ToArray());
            CollectionAssert.AreEqual(new[] { "DLC_MOD_K1", "DLC_MOD_K1" }, model.Lines.Select(l => l.Owner.Name).ToArray(), "its lines still run");
        }

        var result = Check(Model(game, mod, other), mod, ["INT"]);
        var all = Describe(result);
        var mount = Of(result, "mount").Single();
        Assert.AreEqual("error", mount.Severity, all);
        StringAssert.StartsWith(mount.Message, "None of DLC_MOD_K1's files is in the TOC", all);
        var line = Of(result, "line").Single(f => f.Severity == "error");
        StringAssert.Contains(line.Message, "GlobalTalkTable2=K1u_GlobalTlk.GlobalTlk_tlk loads nothing", all);
        Assert.AreEqual("warning", Of(Check(Model(game, mod, other), other, ["INT"]), "mount").Single().Severity, "not the mod's folder");
    }

    /// <summary>
    /// Inside one folder AutoTOC keeps the copy it walks last, in name order with subfolders walked in place: Backup before
    /// CookedPCConsole, CookedPCConsole before CookedPCConsole_old. It never lists a folder named Config, nor a .PCC file.
    /// Each is a warning on a table file.
    /// </summary>
    [TestMethod]
    public void OneFolder_TheCopyWalkedLastWins_AndSkippedFoldersAreNotListed()
    {
        var game = NewGame("shown-copies");
        var mod = Dlc(game, "DLC_MOD_O", 100, "O_GlobalTlk");
        TlkBoth(Cooked(mod), "O_GlobalTlk.pcc", new() { [1] = "en" });
        TlkBoth(Cooked(mod), "O_GlobalTlk_RA.pcc", new() { [1] = "ra new" });
        TlkBoth(Path.Combine(mod.Path, "Backup"), "O_GlobalTlk_RA.pcc", new() { [1] = "ra old" });
        TlkBoth(Cooked(mod), "O_GlobalTlk_RU.pcc", new() { [1] = "ru new" });
        TlkBoth(Path.Combine(mod.Path, "CookedPCConsole_old"), "O_GlobalTlk_RU.pcc", new() { [1] = "ru old" });
        TlkBoth(Path.Combine(mod.Path, "Config"), "O_GlobalTlk_FR.pcc", new() { [1] = "fr in Config" });
        var scratch = TestSetup.NewFolder("shown-copies-scratch");
        TlkBoth(scratch, "O_GlobalTlk_DE.pcc", new() { [1] = "de" });
        File.Copy(Path.Combine(scratch, "O_GlobalTlk_DE.pcc"), Path.Combine(Cooked(mod), "O_GlobalTlk_DE.PCC"));

        var model = Model(game, mod);
        Assert.AreEqual("ra new", Shown(model, 1, "RA"), "Backup is walked before CookedPCConsole");
        Assert.AreEqual("ru old", Shown(model, 1, "RU"), "CookedPCConsole_old is walked after CookedPCConsole");
        Assert.AreEqual("en", Shown(model, 1, "FR"), "AutoTOC skips a folder named Config");
        Assert.AreEqual("en", Shown(model, 1, "DE"), "AutoTOC lists .pcc only in lower case");

        var result = Check(model, mod, ["INT", "FR", "DE", "RA", "RU"]);
        var all = Describe(result);
        CollectionAssert.AreEquivalent(new[] { @"CookedPCConsole\O_GlobalTlk_RA.pcc", @"CookedPCConsole_old\O_GlobalTlk_RU.pcc" },
            Of(result, "copies").Select(f => Path.GetRelativePath(mod.Path, f.Where!)).ToList(), all);
        CollectionAssert.AreEquivalent(new[] { @"Config\O_GlobalTlk_FR.pcc", @"CookedPCConsole\O_GlobalTlk_DE.PCC" },
            Of(result, "unlisted").Select(f => Path.GetRelativePath(mod.Path, f.Where!)).ToList(), all);
    }

    /// <summary>
    /// Another mod's own table (another package) answering an id the mod defines is a collision warning; a translation's
    /// same-named copy of the mod's file is an override info, and its English word an untranslated info. An id the mod only
    /// uses, answered by another mod's table, is an override info.
    /// </summary>
    [TestMethod]
    public void AnotherModsTable_IsACollision_ASameNamedCopy_AnOverride()
    {
        var game = NewGame("shown-collision");
        var mod = Dlc(game, "DLC_MOD_A", 100, "A_GlobalTlk");
        var other = Dlc(game, "DLC_MOD_X", 800, "X_GlobalTlk");
        var translation = Dlc(game, "DLC_MOD_T", 900);
        TlkBoth(Cooked(mod), "A_GlobalTlk.pcc", new() { [1] = "mine", [2] = "Enter" });
        TlkBoth(Cooked(other), "X_GlobalTlk.pcc", new() { [1] = "another mod's string", [3] = "x 3" });
        TlkBoth(Cooked(translation), "A_GlobalTlk_RA.pcc", new() { [1] = "мой", [2] = "Enter" });

        var result = Check(Model(game, mod, other, translation), mod, ["INT", "RA"]);
        var all = Describe(result);
        var collision = Of(result, "collision").Single();
        Assert.AreEqual(("warning", 1, "INT RA", "both"), (collision.Severity, collision.Id!.Value, string.Join(" ", collision.Codes), collision.Gender), all);
        StringAssert.Contains(collision.Message, "DLC_MOD_X GlobalTalkTable1", all);
        var overrides = Of(result, "override");
        Assert.AreEqual((2, "RA", "both"), (overrides.Single().Id!.Value, string.Join(" ", overrides.Single().Codes), overrides.Single().Gender), all);
        StringAssert.Contains(overrides.Single().Message, "DLC_MOD_T's copy of A_GlobalTlk_<code>.pcc (mount 900)", all);
        // Id 1's RA text is the other mod's English one: not reported as the mod's untranslated text.
        var untranslated = Of(result, "untranslated").Single();
        Assert.AreEqual((2, "RA", "both"), (untranslated.Id!.Value, string.Join(" ", untranslated.Codes), untranslated.Gender), all);
        Assert.AreEqual(0, result.Errors, all);

        var notes = new List<string>();
        var asked = StringsShown.Run(Model(game, mod, other, translation), [mod], [3], ["INT"], null, 1000, notes);
        var used = asked.Findings.Single();
        Assert.AreEqual(("info", "override", 3), (used.Severity, used.Check, used.Id!.Value), Describe(asked));
    }

    /// <summary>
    /// A line whose file is not there loads nothing (an error for each code), one whose file lacks the _M export loads
    /// nothing for a male Shepard (an error), and a gap in GlobalTalkTable numbers is an info (the game's behaviour is not
    /// tested). The missing id's where says what each line loaded.
    /// </summary>
    [TestMethod]
    public void Lines_AMissingFileOrExport_IsAnError_AndAGapInTheNumbersAnInfo()
    {
        var game = NewGame("shown-lines");
        var dir = Path.Combine(game, "DLC", "DLC_MOD_J");
        Directory.CreateDirectory(Path.Combine(dir, "CookedPCConsole"));
        File.WriteAllLines(Path.Combine(dir, "AutoLoad.ini"),
            ["[Packages]", "GlobalTalkTable1=J_GlobalTlk.GlobalTlk_tlk", "GlobalTalkTable3=J_Missing.GlobalTlk_tlk", "GlobalTalkTable4=J_Female.GlobalTlk_tlk",
             "[ME1DLCMOUNT]", "ModMount=100"]);
        var mod = GlobalTalkTables.FromFolder(dir);
        TlkBoth(Cooked(mod), "J_GlobalTlk.pcc", new() { [1] = "j" });
        Tlk(Cooked(mod), "J_Female.pcc", new T(Female, new() { [2] = "female only" }));

        var result = Check(Model(game, mod), mod, ["INT", "FR"]);
        var all = Describe(result);
        var lines = Of(result, "line");
        var nothing = lines.Single(f => f.Message.Contains("J_Missing"));
        Assert.AreEqual(("error", "INT FR", "both"), (nothing.Severity, string.Join(" ", nothing.Codes), nothing.Gender), all);
        var noMale = lines.Single(f => f.Message.Contains("J_Female"));
        Assert.AreEqual(("error", "INT FR", "male"), (noMale.Severity, string.Join(" ", noMale.Codes), noMale.Gender), all);
        StringAssert.Contains(noMale.Message, "loads, but has no export GlobalTlk_tlk_M", all);
        var gap = lines.Single(f => f.Severity == "info");
        StringAssert.Contains(gap.Message, "GlobalTalkTable1, GlobalTalkTable3, GlobalTalkTable4", all);
        var missing = Of(result, "missing").Single(f => f.Id == 2);
        Assert.AreEqual("male", missing.Gender, all);
        StringAssert.Contains(missing.Where, "loads, but has no export GlobalTlk_tlk_M", all);
    }

    /// <summary>
    /// The three warnings of a translation gone half wrong: a male table that differs from the female one (one of two edited),
    /// the two Russian codes showing two texts, and Russian in the French game; Japanese in the Spanish one is a script
    /// warning too. Nothing else is flagged on the same files.
    /// </summary>
    [TestMethod]
    public void Findings_GenderPairAndScript_EachOnTheIdAndCodesThatHaveIt()
    {
        var game = NewGame("shown-warnings");
        var mod = Dlc(game, "DLC_MOD_M", 7422, "M_GlobalTlk");
        TlkBoth(Cooked(mod), "M_GlobalTlk.pcc", new() { [10] = "Enter", [11] = "Scan" });
        TlkBoth(Cooked(mod), "M_GlobalTlk_FR.pcc", new() { [10] = "Entrer", [11] = "Сканировать" });
        TlkBoth(Cooked(mod), "M_GlobalTlk_ES.pcc", new() { [10] = "入る", [11] = "Escanear" });
        Tlk(Cooked(mod), "M_GlobalTlk_RA.pcc", new T(Female, new() { [10] = "Вход", [11] = "Скан" }), new T(Male, new() { [10] = "Вход старый", [11] = "Скан" }));
        TlkBoth(Cooked(mod), "M_GlobalTlk_RU.pcc", new() { [10] = "Вход", [11] = "Сканер" });

        var result = Check(Model(game, mod), mod, ["INT", "FR", "ES", "RA", "RU"]);
        var all = Describe(result);

        Assert.AreEqual(0, result.Errors, all);
        var warnings = result.Findings.Where(f => f.Severity == "warning").Select(f => (f.Check, f.Id, Codes: string.Join(" ", f.Codes), f.Gender)).ToList();
        CollectionAssert.AreEquivalent(new[]
        {
            ("gender", (int?)10, "RA", "both"),
            ("pair", (int?)10, "RA RU", "male"),
            ("pair", (int?)11, "RA RU", "both"),
            ("script", (int?)11, "FR", "both"),
            ("script", (int?)10, "ES", "both"),
        }, warnings, all);
        StringAssert.Contains(result.Findings.Single(f => f.Check == "script" && f.Id == 10).Message, "CJK", all);
    }

    /// <summary>
    /// An id a code's file lacks shows empty there (error), an _INT file beside the English one is a warning, and a code
    /// with no file of its own reads the English one (info).
    /// </summary>
    [TestMethod]
    public void Findings_MissingInOneCode_IntFile_AndFallback()
    {
        var game = NewGame("shown-missing");
        var mod = Dlc(game, "DLC_MOD_M", 7422, "M_GlobalTlk");
        TlkBoth(Cooked(mod), "M_GlobalTlk.pcc", new() { [10] = "Enter", [11] = "Scan" });
        TlkBoth(Cooked(mod), "M_GlobalTlk_INT.pcc", new() { [10] = "Enter", [11] = "Scan" });
        TlkBoth(Cooked(mod), "M_GlobalTlk_FR.pcc", new() { [10] = "Entrer" });

        var result = Check(Model(game, mod), mod, ["INT", "FR", "ES"]);
        var all = Describe(result);

        var missing = result.Findings.Single(f => f.Check == "missing");
        Assert.AreEqual((11, "FR", "both"), (missing.Id!.Value, string.Join(" ", missing.Codes), missing.Gender), all);
        StringAssert.Contains(missing.Where, "M_GlobalTlk_<code>.pcc GlobalTlk_tlk (DLC_MOD_M, mount 7422) has no id 11", all);
        StringAssert.EndsWith(result.Findings.Single(f => f.Check == "int-file").Where, "M_GlobalTlk_INT.pcc", all);
        var fallback = result.Findings.Single(f => f.Check == "fallback");
        CollectionAssert.AreEqual(new[] { "ES" }, fallback.Codes.ToList(), all);
        StringAssert.EndsWith(fallback.Where, "M_GlobalTlk_INT.pcc", all);
    }

    /// <summary>The second code of a pair shows its language's text: FE is checked against FR.tsv, RA against RU.tsv.</summary>
    [TestMethod]
    public void Expect_TheSecondCodeOfAPair_IsCheckedAgainstItsLanguageFile()
    {
        var game = NewGame("shown-expect");
        var mod = Dlc(game, "DLC_MOD_M", 7422, "M_GlobalTlk");
        TlkBoth(Cooked(mod), "M_GlobalTlk.pcc", new() { [10] = "Enter" });
        TlkBoth(Cooked(mod), "M_GlobalTlk_FR.pcc", new() { [10] = "Entrer" });
        TlkBoth(Cooked(mod), "M_GlobalTlk_FE.pcc", new() { [10] = "Entrer (vieux)" });
        var tsv = TestSetup.NewFolder("shown-expect-tsv");
        File.WriteAllLines(Path.Combine(tsv, "INT.tsv"), ["# test", "10\tEnter"]);
        File.WriteAllLines(Path.Combine(tsv, "FR.tsv"), ["10\tEntrer"]);

        var result = Check(Model(game, mod), mod, ["INT", "FR", "FE"], tsv);
        var all = Describe(result);

        var expect = result.Findings.Where(f => f.Check == "expect").ToList();
        Assert.HasCount(1, expect, all);
        Assert.AreEqual((10, "FE", "both"), (expect[0].Id!.Value, string.Join(" ", expect[0].Codes), expect[0].Gender), all);
        StringAssert.EndsWith(expect[0].Where, "FR.tsv", all);
    }

    /// <summary>CS and HU, taken when asked: Latin script (Cyrillic in HU is a warning) and their own CS.tsv and HU.tsv.</summary>
    [TestMethod]
    public void CsAndHu_AreLatinCodes_WithTheirOwnExpectFiles()
    {
        var game = NewGame("shown-cshu");
        var mod = Dlc(game, "DLC_MOD_M", 7422, "M_GlobalTlk");
        TlkBoth(Cooked(mod), "M_GlobalTlk.pcc", new() { [10] = "Enter" });
        TlkBoth(Cooked(mod), "M_GlobalTlk_CS.pcc", new() { [10] = "Čeština" });
        TlkBoth(Cooked(mod), "M_GlobalTlk_HU.pcc", new() { [10] = "Вход HU" });
        var tsv = TestSetup.NewFolder("shown-cshu-tsv");
        File.WriteAllLines(Path.Combine(tsv, "INT.tsv"), ["10\tEnter"]);
        File.WriteAllLines(Path.Combine(tsv, "CS.tsv"), ["10\tČeština!"]);

        var result = Check(Model(game, mod), mod, [.. StringsShown.Codes("INT,cs,HU")], tsv);
        var all = Describe(result);
        Assert.AreEqual(("CS", "both"), (string.Join(" ", Of(result, "expect").Single().Codes), Of(result, "expect").Single().Gender), all);
        Assert.AreEqual("HU", string.Join(" ", Of(result, "script").Single().Codes), all);
    }

    /// <summary>languages takes only LE1's text codes, and ids must name at least one id, none of them 0.</summary>
    [TestMethod]
    public void Input_UnknownCodesAndIdsThatNameNothing_AreRefused()
    {
        foreach (var bad in new[] { "INT,XX", "INT;FR", "EN" }) Assert.Throws<ArgumentException>(() => StringsShown.Codes(bad), bad);
        CollectionAssert.AreEqual(new[] { "CS", "HU", "RA" }, StringsShown.Codes("cs, HU,ra"));
        CollectionAssert.AreEqual(StringsShown.AllCodes, StringsShown.Codes(null));
        foreach (var bad in new[] { "", " , ", "0", "0-3" }) Assert.Throws<ArgumentException>(() => StringsShown.ParseIds(bad), $"'{bad}'");
        CollectionAssert.AreEqual(new[] { 5, 6, 7, 9 }, StringsShown.ParseIds("5-7, 9"));
    }

    /// <summary>
    /// A mod given by its moddesc.ini counts under its [CUSTOMDLC] destdirs name, the name M3 installs it under; and an
    /// alsoInstalled path that holds a comma stays one item.
    /// </summary>
    [TestMethod]
    public void Check_AModdescFolderIsNamedByItsDestdirs_AndAPathWithACommaIsOneItem()
    {
        TestSetup.RequireGame();
        var root = TestSetup.NewFolder("shown-moddesc, v1.5");
        var source = Path.Combine(root, "SrcI");
        Directory.CreateDirectory(Path.Combine(source, "CookedPCConsole"));
        File.WriteAllLines(Path.Combine(source, "AutoLoad.ini"), ["[Packages]", "GlobalTalkTable1=I_GlobalTlk.GlobalTlk_tlk", "[ME1DLCMOUNT]", "ModMount=302"]);
        TlkBoth(Path.Combine(source, "CookedPCConsole"), "I_GlobalTlk.pcc", new() { [1] = "i" });
        File.WriteAllLines(Path.Combine(root, "moddesc.ini"),
            ["[ModManager]", "cmmver=9.0", "[ModInfo]", "game=LE1", "modname=I", "[CUSTOMDLC]", "sourcedirs=SrcI", "destdirs=DLC_MOD_I"]);
        var otherGame = NewGame("shown-moddesc-other");
        var other = Dlc(otherGame, "DLC_MOD_J", 303, "J_GlobalTlk");
        TlkBoth(Cooked(other), "J_GlobalTlk.pcc", new() { [2] = "j" });

        CollectionAssert.AreEqual(new[] { root, other.Path }, StringsShown.SplitItems($"{root},{other.Path}"));
        var result = StringsShown.Check(MEGame.LE1, root, $"{other.Path}", null, "INT", installed: false, null, 100);
        var all = string.Join("\n", result.Findings.Select(f => $"{f.Severity} {f.Check}: {f.Message}"));
        var folder = result.Folders.Single(f => f.Role == "mod");
        Assert.AreEqual(("DLC_MOD_I", true, true), (folder.Folder, folder.InToc, folder.RunsLines), all);
        Assert.AreEqual(0, result.Errors + result.Warnings, all);
    }

    /// <summary>
    /// The ids a mod uses, from a class lectool compiles: string($id) in a function and in a state's function (bytecode), a
    /// stringref default, sr fields of an .m3cd (not on a ';' line), AutoLoad.ini NameStrRef, and its table. An id in a copy
    /// of another package's class (ForcedExport under that package, in a file that is not a startup file) is left out.
    /// </summary>
    [TestMethod]
    public void Collect_ReadsScriptDefaultsM3cdAndNameStrRef_ButNotACommentOrACopy()
    {
        var le = TestSetup.RequireGame();
        var game = NewGame("shown-collect");
        var dir = Path.Combine(game, "DLC", "DLC_MOD_G");
        var cooked = Path.Combine(dir, "CookedPCConsole");
        Directory.CreateDirectory(cooked);
        File.WriteAllLines(Path.Combine(dir, "AutoLoad.ini"),
            ["[Packages]", "GlobalTalkTable1=G_GlobalTlk.GlobalTlk_tlk", "GlobalPackage1=Startup_G", "[GUI]", "NameStrRef=74299007", "[ME1DLCMOUNT]", "ModMount=7499"]);
        var mod = GlobalTalkTables.FromFolder(dir);
        TlkBoth(cooked, "G_GlobalTlk.pcc", new() { [74299002] = "defined" });
        File.WriteAllLines(Path.Combine(cooked, "ConfigDelta-G.m3cd"),
            ["[BioUI.ini ModSettings_Submenus_LE1CP.ModSettingsSubmenu_Root]",
             "+menuItems=(srCenterText=74299004, srDescriptionTitleText = 74299008, sDescriptionText=\"x\")",
             "  ; +menuItems=(srCenterText=74299005)"]);
        var src = TestSetup.NewFolder("shown-collect-src");
        File.WriteAllText(Path.Combine(src, "GTest.uc"), """
            class GTest extends Object;

            var stringref srProp;

            function string GetText()
            {
                return string($74299001);
            }

            state Waiting
            {
                function string Other()
                {
                    return string($74299006);
                }
            };

            defaultproperties
            {
                srProp = $74299003
            }
            """);
        File.WriteAllText(Path.Combine(src, "GPage.uc"), "class GPage extends Object;\n\nfunction string Title()\n{\n    return string($74299009);\n}\n");
        File.WriteAllText(Path.Combine(src, "GCopy.uc"), "class GCopy extends Object;\n\nfunction string Label()\n{\n    return string($74299010);\n}\n");
        Lectool(le, "compileclass", Path.Combine(cooked, "Startup_G.pcc"), "G", Path.Combine(src, "GTest.uc"));
        Lectool(le, "compileclass", Path.Combine(cooked, "Menu_G.pcc"), "Menu_G", Path.Combine(src, "GPage.uc"),
                "--pkg=OtherMod", Path.Combine(src, "GCopy.uc"), "--no-referencer");

        var result = Check(Model(game, mod), mod, ["INT"]);
        var all = Describe(result);
        CollectionAssert.AreEquivalent(new[] { 74299001, 74299002, 74299003, 74299004, 74299006, 74299007, 74299008, 74299009 },
            result.Strings.Select(s => s.Id).ToList(), all);
        var from = result.Strings.ToDictionary(s => s.Id, s => string.Join(" | ", s.From));
        StringAssert.Contains(from[74299006], "Waiting.Other (script)", all);
        StringAssert.Contains(from[74299003], "srProp", all);
        StringAssert.Contains(from[74299007], "NameStrRef", all);
        Assert.IsTrue(result.Notes.Any(n => n.Contains("Menu_G.pcc OtherMod: ids 74299010 left out")), all);
    }

    private static void Lectool(string le, params string[] args)
    {
        var exe = Environment.GetEnvironmentVariable("LECTOOL") ?? "";
        if (!File.Exists(exe)) Assert.Inconclusive("Set LECTOOL to a built lectool.exe (scripts/test.sh does).");
        var info = new ProcessStartInfo(exe) { UseShellExecute = false, RedirectStandardOutput = true, RedirectStandardError = true, CreateNoWindow = true };
        foreach (var a in args) info.ArgumentList.Add(a);
        info.Environment["MELE_LE_DIR"] = le;
        using var p = Process.Start(info)!;
        var output = p.StandardOutput.ReadToEndAsync();
        var error = p.StandardError.ReadToEndAsync();
        if (!p.WaitForExit(180_000))
        {
            p.Kill(entireProcessTree: true);
            Assert.Fail($"lectool {string.Join(' ', args)} did not exit in 3 minutes.");
        }
        Assert.AreEqual(0, p.ExitCode, $"lectool {string.Join(' ', args)}:\n{output.Result}{error.Result}");
    }
}
