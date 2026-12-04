using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.RegularExpressions;
using LegendaryExplorerCore.GameFilesystem;
using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.TLK.ME1;
using LegendaryExplorerCore.Unreal;
using LegendaryExplorerCore.Unreal.BinaryConverters;

namespace MeleMcp.Core;

/// <param name="Severity">error (the player sees empty or wrong text, or the game does not start), warning (likely wrong) or info.</param>
/// <param name="Codes">The text language codes it holds for; empty for a finding about a folder or a file.</param>
/// <param name="Gender">female, male or both: the table of a female or a male Shepard.</param>
/// <param name="Where">The file or source it is about.</param>
public sealed record ShownFinding(string Severity, string Check, int? Id, IReadOnlyList<string> Codes, string Gender, string Message, string? Where);

/// <param name="Folder">The DLC folder that holds the file, or "base game".</param>
/// <param name="File">The file the game reads; _&lt;code&gt; stands for each code's own suffix.</param>
/// <param name="Table">The BioTlkFile export a female Shepard reads; a male Shepard reads the one of that name with _M.</param>
/// <param name="LoadedBy">The AutoLoad.ini line that loads it: its DLC folder and key.</param>
public sealed record ShownSource(string Folder, int Mount, string File, string Table, string LoadedBy);

/// <param name="Gender">female, male or both.</param>
/// <param name="AnsweredBy">Null: no table has the id.</param>
public sealed record ShownAnswer(IReadOnlyList<string> Codes, string Gender, string Text, ShownSource? AnsweredBy);

/// <param name="From">Why the id is checked: where the mod defines or uses it.</param>
public sealed record ShownString(int Id, IReadOnlyList<string> From, IReadOnlyList<ShownAnswer> Shown);

/// <param name="Folder">Its name in BioGame\DLC.</param>
/// <param name="Role">mod, also (alsoInstalled) or installed.</param>
/// <param name="InToc">Its files are in the TOC: the game can open them.</param>
/// <param name="RunsLines">Its AutoLoad.ini lines run.</param>
/// <param name="Why">Why the game does not use all of it; null when it does.</param>
public sealed record ShownFolder(string Folder, int? Mount, string Path, string Role, bool InToc, bool RunsLines, string? Why);

public sealed record StringsShownResult(string? ModDesc, string AutoToc, IReadOnlyList<ShownFolder> Folders, IReadOnlyList<string> Languages, int Ids,
                                        int Errors, int Warnings, int Infos, double Seconds,
                                        IReadOnlyList<ShownFinding> Findings, IReadOnlyList<ShownString> Strings, IReadOnlyList<string> Notes);

/// <summary>
/// What each LE1 text language and gender shows for string ids, through <see cref="GlobalTalkTables"/>, and what looks
/// wrong in it: an id that shows empty, text other than the mod's src/tlk files, a male table that differs from the
/// female one, a language whose two codes differ, Russian or Japanese in a Latin-script game, another mod's table that
/// answers the mod's ids, folders and AutoLoad.ini lines the game does not use. Reads only.
/// </summary>
public static partial class StringsShown
{
    /// <summary>LE1's text language codes. Of each pair, the first plays that language's voices, the second English ones.</summary>
    public static readonly string[] AllCodes = ["INT", "FR", "FE", "DE", "GE", "IT", "IE", "PLPC", "PL", "RA", "RU", "ES", "JA"];

    /// <summary>Codes taken when asked for, not by default: the base game has no Startup file for them, so its table is the English one.</summary>
    private static readonly string[] MoreCodes = ["CS", "HU"];

    private static readonly HashSet<string> KnownCodes = new([.. AllCodes, .. MoreCodes], StringComparer.OrdinalIgnoreCase);

    private static readonly (string A, string B)[] Pairs = [("FR", "FE"), ("DE", "GE"), ("IT", "IE"), ("PLPC", "PL"), ("RA", "RU")];

    /// <summary>The src/tlk file each code shows: the second code of a pair shows its language's text.</summary>
    private static readonly Dictionary<string, string> TextFile = new(StringComparer.OrdinalIgnoreCase)
    {
        ["INT"] = "INT", ["FR"] = "FR", ["FE"] = "FR", ["DE"] = "DE", ["GE"] = "DE", ["IT"] = "IT", ["IE"] = "IT",
        ["ES"] = "ES", ["PL"] = "PL", ["PLPC"] = "PL", ["RU"] = "RU", ["RA"] = "RU", ["JA"] = "JA", ["CS"] = "CS", ["HU"] = "HU",
    };

    private static readonly HashSet<string> LatinCodes = new(["INT", "FR", "FE", "DE", "GE", "IT", "IE", "ES", "PL", "PLPC", "CS", "HU"], StringComparer.OrdinalIgnoreCase);

    /// <summary>Classes whose data holds no StringRef property or script: their exports are not loaded for the reference scan.</summary>
    private static readonly HashSet<string> NoStrings = new(
        ["Texture2D", "TextureCube", "LightMapTexture2D", "ShadowMapTexture2D", "TextureMovie", "StaticMesh", "SkeletalMesh",
         "SoundNodeWave", "WwiseStream", "WwiseBank", "ShaderCache", "FaceFXAnimSet", "FaceFXAsset", "Model", "Polys",
         "BioTlkFile", "Package"], StringComparer.OrdinalIgnoreCase);

    private const int MaxSpan = 1_000_000;

    /// <param name="mod">moddesc.ini, a mod folder, an M3 library name, or one DLC folder (with its AutoLoad.ini).</param>
    /// <param name="alsoInstalled">Comma-separated, each as <paramref name="mod"/>.</param>
    /// <param name="ids">'74220000-74220033,184267'; null: the mod's own ids.</param>
    /// <param name="installed">False: the base game and the given mods only.</param>
    /// <param name="expect">A folder of &lt;language&gt;.tsv files in src/tlk's format.</param>
    public static StringsShownResult Check(MEGame game, string? mod, string? alsoInstalled, string? ids, string? languages, bool installed,
                                           string? expect, int limit)
    {
        if (game != MEGame.LE1) throw new ArgumentException("strings_shown handles LE1.");
        var clock = Stopwatch.StartNew();
        var codes = Codes(languages);
        var asked = ids is null ? null : ParseIds(ids);
        LecHost.EnsureInitialized();
        var notes = new List<string>();

        string? moddesc = null;
        var modFolders = string.IsNullOrWhiteSpace(mod) ? [] : Folders(game, mod, out moddesc);
        var alsoFolders = SplitItems(alsoInstalled).SelectMany(a => Folders(game, a, out _)).ToList();
        if (!installed && modFolders.Count == 0 && alsoFolders.Count == 0 && asked is null)
        {
            throw new ArgumentException("installed=false leaves only the base game: give a mod, alsoInstalled or ids.");
        }

        // A given folder replaces the installed one of the same name: that is what an install of it does.
        var dlcs = new Dictionary<string, (GlobalTalkTables.Folder Folder, string Role)>(StringComparer.OrdinalIgnoreCase);
        if (installed) foreach (var d in GlobalTalkTables.Installed(game)) dlcs[d.Name] = (d, "installed");
        foreach (var (given, role) in new[] { (modFolders, "mod"), (alsoFolders, "also") })
        {
            foreach (var f in given)
            {
                if (dlcs.TryGetValue(f.Name, out var was) && was.Role != "installed") notes.Add($"{f.Name} of alsoInstalled ({f.Path}) replaces the mod's folder of that name.");
                dlcs[f.Name] = (f, role);
            }
        }
        var (version, asi) = FileFinder.InstalledAutoToc(game);
        var autoToc = asi is null ? "no AutoTOC ASI in the game's ASI folder: judged by AutoTOC v2's rules" : $"{asi} (AutoTOC v{version})";
        if (asi is null) version = 2;
        var model = new GlobalTalkTables(MEDirectories.GetCookedPath(game), dlcs.Values.Select(v => v.Folder), version);
        var subject = modFolders.Count > 0 ? modFolders : alsoFolders;
        var givenNames = modFolders.Concat(alsoFolders).Select(f => f.Name).ToHashSet(StringComparer.OrdinalIgnoreCase);

        var expected = expect is null ? null : ReadExpected(GamePaths.ToWindowsPath(expect), notes);
        var result = Run(model, subject, asked, codes, expected, limit, notes, givenNames);
        var folders = model.Uses.Where(u => u.InToc || u.RunsLines || u.StopsGame || givenNames.Contains(u.Folder.Name))
            .Select(u => new ShownFolder(u.Folder.Name, u.Mount, u.Folder.Path, dlcs[u.Folder.Name].Role, u.InToc, u.RunsLines && !u.StopsGame,
                                         u.TocWhy is { } tocWhy ? tocWhy : u.LinesWhy is { } linesWhy && HasLines(u.Folder) ? linesWhy : null))
            .ToList();
        return result with { ModDesc = moddesc, AutoToc = autoToc, Folders = folders, Seconds = Math.Round(clock.Elapsed.TotalSeconds, 1) };
    }

    /// <summary>
    /// The check on a model already built. <paramref name="subject"/> is the mod: its ids are checked when
    /// <paramref name="ids"/> is null, and an answer from another folder's table or file is a collision or an override.
    /// </summary>
    /// <param name="expected">Per code, the text each id must show (the file of that code's language).</param>
    /// <param name="given">The folders given as the mod or alsoInstalled (a folder the game skips is reported); null: the subject's.</param>
    internal static StringsShownResult Run(GlobalTalkTables model, IReadOnlyList<GlobalTalkTables.Folder> subject, IReadOnlyList<int>? ids,
                                           IReadOnlyList<string> codes, Dictionary<string, Expected>? expected, int limit, List<string> notes,
                                           IReadOnlyCollection<string>? given = null)
    {
        notes.InsertRange(0, model.Notes);
        var own = subject.Select(d => d.Name).ToHashSet(StringComparer.OrdinalIgnoreCase);
        var givenNames = given is null ? own : given.ToHashSet(StringComparer.OrdinalIgnoreCase);
        var from = new Dictionary<int, List<string>>();
        void From(int id, string source)
        {
            if (id <= 0) return;
            if (!from.TryGetValue(id, out var list)) from[id] = list = [];
            if (!list.Contains(source)) list.Add(source);
        }

        // The table packages: what any running line names, so that a translation mod's same-named files count too. The mod's own
        // are read from its AutoLoad.ini, so they count even when the game skips its folder.
        var tablePackages = model.Lines.Select(l => l.Package).ToHashSet(StringComparer.OrdinalIgnoreCase);
        var ownPackages = subject.SelectMany(TableLines).Select(e => e.Package).ToHashSet(StringComparer.OrdinalIgnoreCase);
        if (ids is not null)
        {
            foreach (var id in ids) From(id, "asked");
        }
        else if (subject.Count > 0)
        {
            tablePackages.UnionWith(ownPackages);
            foreach (var dlc in subject) Collect(dlc, tablePackages, ownPackages, From, notes);
            notes.Add("UnrealScript '$<id>' literals are read token by token from each function's bytecode (LEC's Bytecode reader, "
                      + "EX_StringRefConst 0x4F), not from decompiled text. Not read: .m3da 2DA merges, and the TLKs a package carries "
                      + "for itself (a reference one of them has is left out, as mod_check does).");
        }
        else
        {
            foreach (var code in codes)
            {
                foreach (var gender in Genders)
                {
                    foreach (var t in model.DlcTables(code, gender)) foreach (var id in t.Strings.Keys) From(id, $"defined: {t.Line!.Package}");
                }
            }
            notes.Add("No mod: every id the loaded DLC tables define is checked, references are not scanned, and the override, collision, "
                      + "fallback and int-file checks need a mod to compare with.");
        }
        if (expected is not null && ids is null)
        {
            foreach (var (code, file) in expected) foreach (var id in file.Strings.Keys) From(id, $"expected: {Path.GetFileName(file.Path)}");
        }

        model.Warm(codes);

        var raw = new List<ShownFinding>();
        FolderFindings(model, own, givenNames, raw);
        LineFindings(model, subject.Count > 0 ? model.Lines.Where(l => own.Contains(l.Owner.Name)).ToList() : model.Lines, codes, raw);
        FileListFindings(model, subject.Count > 0 ? ownPackages : tablePackages, raw);

        var strings = new List<ShownString>();
        var ownLines = model.Lines.Where(l => ownPackages.Contains(l.Package)).ToList();
        var defined = Defined(model, ownPackages, codes);
        foreach (var id in from.Keys.Order())
        {
            var answers = new Dictionary<(string Code, TlkGender Gender), GlobalTalkTables.Answer>();
            foreach (var code in codes) foreach (var g in Genders) answers[(code, g)] = model.Find(id, code, g);
            Findings(id, answers, codes, own, ownPackages, defined.Contains(id), ownLines, model, expected, raw);
            strings.Add(new ShownString(id, Shorten(from[id], 5), Group(answers, codes)));
        }
        if (subject.Count > 0) FileFindings(model, ownLines, codes, raw);

        var findings = Merge(raw, codes);
        int Count(string s) => findings.Count(f => f.Severity == s);
        return new StringsShownResult(null, "", [], codes, from.Count, Count("error"), Count("warning"), Count("info"), 0,
                                      findings.Take(Math.Max(1, limit)).ToList(), strings.Take(Math.Max(1, limit)).ToList(), notes);
    }

    private static readonly TlkGender[] Genders = [TlkGender.Female, TlkGender.Male];

    /// <summary>The ids the mod's own table packages hold in some code and gender (a same-named copy of its file counts).</summary>
    private static HashSet<int> Defined(GlobalTalkTables model, HashSet<string> packages, IReadOnlyList<string> codes)
    {
        var ids = new HashSet<int>();
        foreach (var code in codes)
        {
            foreach (var g in Genders)
            {
                foreach (var t in model.DlcTables(code, g).Where(t => packages.Contains(t.Line!.Package))) ids.UnionWith(t.Strings.Keys);
            }
        }
        return ids;
    }

    /// <summary>The findings about one id, one per code and gender; <see cref="Merge"/> joins them.</summary>
    /// <param name="defined">The mod's own table packages hold the id: another mod's table answering it is a collision.</param>
    private static void Findings(int id, Dictionary<(string Code, TlkGender Gender), GlobalTalkTables.Answer> answers, IReadOnlyList<string> codes,
                                 HashSet<string> own, HashSet<string> ownPackages, bool defined, IReadOnlyList<GlobalTalkTables.Line> ownLines,
                                 GlobalTalkTables model, Dictionary<string, Expected>? expected, List<ShownFinding> raw)
    {
        void Add(string severity, string check, IReadOnlyList<string> on, TlkGender? gender, string message, string? where) =>
            raw.Add(new ShownFinding(severity, check, id, on, gender is null ? "both" : Name(gender.Value), message, where));
        // Where an id no table has was looked for: the lines that have it in another code or gender, else the mod's.
        var having = answers.Values.Select(a => a.Table?.Line).OfType<GlobalTalkTables.Line>().Distinct().ToList();
        var lookedIn = having.Count > 0 ? having : ownLines;
        // Another folder's own table, not a copy of the mod's file, answering an id the mod defines itself.
        bool Collides(GlobalTalkTables.Answer x) => defined && own.Count > 0 && x.Table?.Line is { } l && !ownPackages.Contains(l.Package) && !own.Contains(l.Owner.Name);

        foreach (var ((code, g), a) in answers)
        {
            if (a.Text.Length == 0)
            {
                Add("error", "missing", [code], g, a.Table is null ? "No table has this id: the player sees empty text." : $"{Short(a.Table, code)} has it empty: the player sees empty text.",
                    a.Table is null ? LookedIn(model, lookedIn, id, code, g) : Where(a.Table, code));
                continue;
            }
            if (expected is not null && expected.TryGetValue(code, out var file) && file.Strings.TryGetValue(id, out var want) && a.Text != want)
            {
                Add("error", "expect", [code], g, $"Shows \"{Clip(a.Text)}\" ({Short(a.Table!, code)}), {Path.GetFileName(file.Path)} says \"{Clip(want)}\".", file.Path);
            }
            if (LatinCodes.Contains(code) && Script(a.Text) is { } script)
            {
                Add("warning", "script", [code], g, $"A Latin-script language shows {script} letters: \"{Clip(a.Text)}\" ({Short(a.Table!, code)}).", Pattern(a.Table!, code));
            }
            if (own.Count > 0 && a.Table is { Line: { } line } table)
            {
                if (!ownPackages.Contains(line.Package) && !own.Contains(line.Owner.Name))
                {
                    // Not defined by the mod (an asked or used id another mod answers): an override, not a collision.
                    if (Collides(a))
                    {
                        Add("warning", "collision", [code], g, $"Another mod's table answers first: {Short(table, code)}, loaded by {line.Owner.Name} {line.Key}. "
                                                               + "The mod's own text for this id is not shown.", Pattern(table, code));
                    }
                    else
                    {
                        Add("info", "override", [code], g, $"Answered by {line.Owner.Name}'s own table ({Short(table, code)}), not by the mod's.", Pattern(table, code));
                    }
                }
                else if (table.File.Holder is { } holder && !own.Contains(holder.Name))
                {
                    Add("info", "override", [code], g, $"Answered by {holder.Name}'s copy of {Path.GetFileName(Pattern(table, code))} (mount {holder.Mount}), "
                                                       + "which replaces the mod's file of that name.", Pattern(table, code));
                }
            }
            // After a collision in this code or in English the text is the other mod's: it says nothing about the mod's translation.
            if (!code.Equals("INT", StringComparison.OrdinalIgnoreCase) && answers.TryGetValue(("INT", g), out var english) && !Collides(a) && !Collides(english)
                && english.Text == a.Text && a.Text.Any(char.IsLetter))
            {
                Add("info", "untranslated", [code], g, $"Shows the English text \"{Clip(a.Text)}\".", null);
            }
        }

        foreach (var code in codes)
        {
            var (female, male) = (answers[(code, TlkGender.Female)], answers[(code, TlkGender.Male)]);
            if (female.Text.Length > 0 && male.Text.Length > 0 && female.Text != male.Text)
            {
                Add("warning", "gender", [code], null, $"Female shows \"{Clip(female.Text)}\" ({Short(female.Table!, code)}), male \"{Clip(male.Text)}\" ({Short(male.Table!, code)}).", null);
            }
        }
        foreach (var (a, b) in Pairs.Where(p => codes.Contains(p.A, StringComparer.OrdinalIgnoreCase) && codes.Contains(p.B, StringComparer.OrdinalIgnoreCase)))
        {
            foreach (var g in Genders)
            {
                var (x, y) = (answers[(a, g)], answers[(b, g)]);
                if (x.Text.Length > 0 && y.Text.Length > 0 && x.Text != y.Text)
                {
                    Add("warning", "pair", [a, b], g, $"{a} shows \"{Clip(x.Text)}\" ({Short(x.Table!, a)}), {b} \"{Clip(y.Text)}\" ({Short(y.Table!, b)}): one language, two texts.", null);
                }
            }
        }
    }

    /// <summary>
    /// Folders the game does not use as given: one that closes the game at boot (any folder: the game does not start), one
    /// AutoTOC leaves out because another has its mount (an error when it is the mod's), and a given folder whose files or
    /// lines the game skips.
    /// </summary>
    private static void FolderFindings(GlobalTalkTables model, HashSet<string> own, HashSet<string> given, List<ShownFinding> raw)
    {
        void Add(string severity, string check, string message, string where) => raw.Add(new ShownFinding(severity, check, null, [], "both", message, where));
        foreach (var u in model.Uses)
        {
            var name = u.Folder.Name;
            var ini = Path.Combine(u.Folder.Path, "AutoLoad.ini");
            if (u.StopsGame)
            {
                Add("error", "mount", $"The game does not start: {name}: {u.TocWhy}.", ini);
            }
            else if (u.KeptInstead is { } kept)
            {
                Add(own.Contains(name) ? "error" : "warning", "mount",
                    $"None of {name}'s files is in the TOC: {u.TocWhy}."
                    + (u.RunsLines ? $" Its AutoLoad.ini lines still run, and find {kept}'s files of the same names, or none." : "")
                    + " Give each mod its own mount.", ini);
            }
            else if (given.Contains(name) && !u.InToc)
            {
                Add("warning", "folder", $"The game does not read {name}'s files: {u.TocWhy}.", u.Folder.Path);
            }
            else if (given.Contains(name) && !u.RunsLines && HasLines(u.Folder))
            {
                Add("warning", "folder", $"{name}'s files are in the TOC, but its AutoLoad.ini lines do not run: {u.LinesWhy}.", ini);
            }
        }
    }

    /// <summary>
    /// Each line that loads nothing for a code or a gender (no file, or a file without the export: an error), and numbers of
    /// GlobalTalkTable lines that are not 1, 2, 3... in a row (an info: what the game does at a gap is not tested).
    /// </summary>
    private static void LineFindings(GlobalTalkTables model, IReadOnlyList<GlobalTalkTables.Line> lines, IReadOnlyList<string> codes, List<ShownFinding> raw)
    {
        foreach (var line in lines)
        {
            var at = $"{line.Owner.Name}\\AutoLoad.ini {line.Key}={line.Package}.{line.Export}";
            foreach (var code in codes)
            {
                foreach (var g in Genders)
                {
                    var load = model.LoadOf(line, code, g);
                    if (load.File is null)
                    {
                        raw.Add(new ShownFinding("error", "line", null, [code], "both",
                            $"{at} loads nothing: no {line.Package}_<code>.pcc, {line.Package}_INT.pcc or {line.Package}.pcc is in the TOC or the base game.",
                            Path.Combine(line.Owner.Path, "AutoLoad.ini")));
                        break;
                    }
                    if (load.Table is null)
                    {
                        raw.Add(new ShownFinding("error", "line", null, [code], Name(g),
                            $"{at}: {Path.GetFileName(FilePattern(load.File, code))} ({HolderName(load.File)}) loads, but has no export {load.Export}: "
                            + $"a {Name(g)} Shepard gets nothing from this line.", FilePattern(load.File, code)));
                    }
                }
            }
        }
        foreach (var owner in lines.GroupBy(l => l.Owner))
        {
            var numbers = owner.Select(l => l.Number).ToList();
            if (numbers.SequenceEqual(Enumerable.Range(1, numbers.Count).Select(n => (int?)n))) continue;
            raw.Add(new ShownFinding("info", "line", null, [], "both",
                $"{owner.Key.Name}\\AutoLoad.ini has {string.Join(", ", owner.Select(l => l.Key))}, not GlobalTalkTable1 to {numbers.Count} in a row. "
                + "Whether the game reads the lines after a gap is not tested: this model reads them all.", Path.Combine(owner.Key.Path, "AutoLoad.ini")));
        }
    }

    /// <summary>A table file a folder holds twice (AutoTOC keeps the copy it walks last), or holds where AutoTOC never lists it.</summary>
    private static void FileListFindings(GlobalTalkTables model, HashSet<string> packages, List<ShownFinding> raw)
    {
        foreach (var dlc in model.Dlcs)
        {
            var files = model.FilesOf(dlc);
            string Rel(string path) => Path.GetRelativePath(dlc.Path, path);
            foreach (var (name, paths) in files.Copies)
            {
                if (TablePackage(Path.GetFileNameWithoutExtension(name), packages) is null) continue;
                raw.Add(new ShownFinding("warning", "copies", null, [], "both",
                    $"{dlc.Name} holds {name} {paths.Count} times ({string.Join(", ", paths.Select(Rel))}): AutoTOC keeps the one it walks last, "
                    + $"{Rel(paths[^1])}. Keep one.", paths[^1]));
            }
            foreach (var (path, why) in files.Unlisted)
            {
                if (TablePackage(Path.GetFileNameWithoutExtension(path), packages) is null) continue;
                raw.Add(new ShownFinding("warning", "unlisted", null, [], "both", $"{dlc.Name}\\{Rel(path)} is not in the TOC: {why}.", path));
            }
        }
    }

    /// <summary>Findings about the mod's table files rather than one id: an _INT file, codes that read the English file.</summary>
    private static void FileFindings(GlobalTalkTables model, IReadOnlyList<GlobalTalkTables.Line> ownLines, IReadOnlyList<string> codes, List<ShownFinding> raw)
    {
        foreach (var line in ownLines.DistinctBy(l => l.Package.ToUpperInvariant()))
        {
            if (model.FileFor(line.Package, "INT") is { } english
                && Path.GetFileNameWithoutExtension(english.File).Equals(line.Package + "_INT", StringComparison.OrdinalIgnoreCase))
            {
                raw.Add(new ShownFinding("warning", "int-file", null, [], "both",
                    $"{Path.GetFileName(english.File)} exists ({HolderName(english)}): an English game reads it, not {line.Package}.pcc, and so does every code without a file of its own.",
                    english.File));
            }
            foreach (var code in codes.Where(c => !c.Equals("INT", StringComparison.OrdinalIgnoreCase)))
            {
                if (model.FileFor(line.Package, code) is { Exact: false } fallback)
                {
                    raw.Add(new ShownFinding("info", "fallback", null, [code], "both",
                        $"No {line.Package}_<code>.pcc: the game reads the English file {Path.GetFileName(fallback.File)} ({HolderName(fallback)}).", fallback.File));
                }
            }
        }
    }

    /// <summary>
    /// Joins the findings that say the same about the same id: first the codes of one gender, then the genders of the
    /// same codes, so a string empty everywhere is one finding.
    /// </summary>
    internal static List<ShownFinding> Merge(List<ShownFinding> raw, IReadOnlyList<string> codes)
    {
        int Rank(string code) => IndexIn(codes, code) is var i and >= 0 ? i : int.MaxValue;
        List<string> Ordered(IEnumerable<string> list) => list.Distinct(StringComparer.OrdinalIgnoreCase).OrderBy(Rank).ToList();
        var byCodes = raw.GroupBy(f => (f.Severity, f.Check, f.Id, f.Gender, f.Message, f.Where))
            .Select(g => g.First() with { Codes = Ordered(g.SelectMany(f => f.Codes)) });
        var byGender = byCodes.GroupBy(f => (f.Severity, f.Check, f.Id, Codes: string.Join(" ", f.Codes), f.Message, f.Where))
            .Select(g => g.First() with { Gender = g.Select(f => f.Gender).Distinct().Count() > 1 || g.Any(f => f.Gender == "both") ? "both" : g.First().Gender });
        return byGender.OrderBy(f => f.Severity switch { "error" => 0, "warning" => 1, _ => 2 })
            .ThenBy(f => f.Id ?? -1).ThenBy(f => f.Check, StringComparer.Ordinal).ThenBy(f => f.Codes.Count > 0 ? Rank(f.Codes[0]) : -1).ToList();
    }

    /// <summary>The answers for one id, grouped by text and source, then by the genders each code shows it for.</summary>
    private static List<ShownAnswer> Group(Dictionary<(string Code, TlkGender Gender), GlobalTalkTables.Answer> answers, IReadOnlyList<string> codes)
    {
        var groups = new List<ShownAnswer>();
        foreach (var same in answers.GroupBy(kv => (kv.Value.Text, Source: kv.Value.Table is null ? null : Source(kv.Value.Table, kv.Key.Code))))
        {
            foreach (var byGender in same.GroupBy(kv => kv.Key.Code).GroupBy(c => c.Count() == 2 ? "both" : Name(c.First().Key.Gender)))
            {
                var list = byGender.Select(c => c.Key).OrderBy(c => IndexIn(codes, c)).ToList();
                groups.Add(new ShownAnswer(list, byGender.Key, same.Key.Text, same.Key.Source));
            }
        }
        return groups.OrderBy(g => IndexIn(codes, g.Codes[0])).ThenBy(g => g.Gender, StringComparer.Ordinal).ToList();
    }

    private static int IndexIn(IReadOnlyList<string> list, string item)
    {
        for (var i = 0; i < list.Count; i++) if (list[i].Equals(item, StringComparison.OrdinalIgnoreCase)) return i;
        return -1;
    }

    private static ShownSource Source(GlobalTalkTables.Table t, string code) =>
        new(t.File.Holder?.Name ?? "base game", t.File.Holder?.Mount ?? 0, Pattern(t, code), t.Line?.Export ?? GlobalTalkTables.BaseExport,
            t.Line is null ? "base game (Startup_<code>.pcc)" : $"{t.Line.Owner.Name} {t.Line.Key}");

    /// <summary>The table's file, with _&lt;code&gt; for the code's own suffix, so that the codes reading their own files group together.</summary>
    private static string Pattern(GlobalTalkTables.Table t, string code) => FilePattern(t.File, code);

    private static string FilePattern(GlobalTalkTables.FileChoice f, string code)
    {
        var name = Path.GetFileNameWithoutExtension(f.File);
        var suffix = "_" + code;
        return f.Exact && name.EndsWith(suffix, StringComparison.OrdinalIgnoreCase)
            ? Path.Combine(Path.GetDirectoryName(f.File)!, name[..^suffix.Length] + "_<code>" + Path.GetExtension(f.File))
            : f.File;
    }

    /// <summary>File, table and folder, the table named as its line names it: a male Shepard reads its _M twin, and the same text from
    /// the same file then makes one finding for both genders.</summary>
    private static string Short(GlobalTalkTables.Table t, string code) =>
        $"{Path.GetFileName(Pattern(t, code))} {t.Line?.Export ?? GlobalTalkTables.BaseExport} in {HolderName(t.File)}";

    /// <summary>A finding's where: the file (as a pattern when codes share it) and the folder it comes from.</summary>
    private static string Where(GlobalTalkTables.Table t, string code) => $"{Pattern(t, code)} ({HolderName(t.File)})";

    private static string HolderName(GlobalTalkTables.FileChoice f) => f.Holder is { } h ? $"{h.Name}, mount {h.Mount}" : "the base game";

    /// <summary>Where a string no table has was looked for, line by line: what each loads for the code and gender.</summary>
    private static string LookedIn(GlobalTalkTables model, IReadOnlyList<GlobalTalkTables.Line> lines, int id, string code, TlkGender g)
    {
        if (lines.Count == 0) return "no running GlobalTalkTable line has it in any code, and the mod has no running line";
        return string.Join("; ", lines.Select(l => model.LoadOf(l, code, g) switch
        {
            { File: null } => $"{l.Owner.Name} {l.Key}: no {l.Package}_<code>.pcc, {l.Package}_INT.pcc or {l.Package}.pcc is in the TOC",
            { Table: null } load => $"{FilePattern(load.File, code)} ({HolderName(load.File)}) loads, but has no export {load.Export}",
            var load => $"{FilePattern(load.File!, code)} {l.Export} ({HolderName(load.File!)}) has no id {id}",
        }).Distinct());
    }

    private static string Name(TlkGender g) => g == TlkGender.Male ? "male" : "female";

    /// <summary>Cyrillic or CJK when the text has a letter of that script, else null.</summary>
    internal static string? Script(string text)
    {
        foreach (var c in text)
        {
            if (c is >= 'Ѐ' and <= 'ԯ' or >= 'ⷠ' and <= 'ⷿ' or >= 'Ꙁ' and <= 'ꚟ') return "Cyrillic";
            if (c is >= '぀' and <= 'ヿ' or >= '㐀' and <= '䶿' or >= '一' and <= '鿿' or >= '豈' and <= '﫿'
                    or >= 'ｦ' and <= 'ﾟ' or >= '가' and <= '힯') return "CJK";
        }
        return null;
    }

    private static string Clip(string text) => text.Length <= 80 ? text : text[..77] + "...";

    private static List<string> Shorten(List<string> list, int max) =>
        list.Count <= max ? list : [.. list.Take(max), $"... {list.Count - max} more"];

    /// <summary>A folder's GlobalTalkTable entries, read from its AutoLoad.ini whether or not the game runs it.</summary>
    private static IEnumerable<IdAllocator.AutoloadEntry> TableLines(GlobalTalkTables.Folder folder)
    {
        var ini = Path.Combine(folder.Path, "AutoLoad.ini");
        return File.Exists(ini) ? IdAllocator.ReadPackages(ini).Where(e => e.Key.StartsWith("GlobalTalkTable", StringComparison.OrdinalIgnoreCase)) : [];
    }

    /// <summary>The folder's AutoLoad.ini has [Packages] entries (tables, startup packages): lines that matter when they do not run.</summary>
    private static bool HasLines(GlobalTalkTables.Folder folder)
    {
        var ini = Path.Combine(folder.Path, "AutoLoad.ini");
        return File.Exists(ini) && IdAllocator.ReadPackages(ini).Count > 0;
    }

    /// <summary>
    /// The ids one of the mod's DLC folders defines (its table packages, or files named like another DLC's) and uses:
    /// StringRef properties, '$&lt;id&gt;' literals in script bytecode, sr&lt;Name&gt;=&lt;id&gt; in .m3cd files, and
    /// AutoLoad.ini's NameStrRef.
    /// </summary>
    private static void Collect(GlobalTalkTables.Folder dlc, HashSet<string> tablePackages, HashSet<string> ownPackages, Action<int, string> from, List<string> notes)
    {
        if (!Directory.Exists(dlc.Path))
        {
            notes.Add($"No folder {dlc.Path}.");
            return;
        }
        var skippedLocal = 0;
        var copies = new SortedDictionary<string, SortedSet<int>>(StringComparer.OrdinalIgnoreCase);
        var ini = ModInstaller.ReadIni(Path.Combine(dlc.Path, "AutoLoad.ini"));
        var packages = Directory.EnumerateFiles(dlc.Path, "*.pcc", SearchOption.AllDirectories).Order(StringComparer.OrdinalIgnoreCase).ToList();
        var ownForced = OwnForcedPackages(packages, ini);
        var perPackage = new PackageScan[packages.Count];
        if (packages.Count <= 1)
        {
            for (var i = 0; i < packages.Count; i++) perPackage[i] = ScanPackage(packages[i], tablePackages, ownForced);
        }
        else
        {
            Parallel.For(0, packages.Count, i => perPackage[i] = ScanPackage(packages[i], tablePackages, ownForced));
        }
        foreach (var scan in perPackage)
        {
            if (scan.TablePackage is not null) ownPackages.Add(scan.TablePackage);
            skippedLocal += scan.SkippedLocal;
            foreach (var (id, source) in scan.Entries) from(id, source);
            foreach (var (where, idSet) in scan.Copies)
            {
                if (!copies.TryGetValue(where, out var set)) copies[where] = set = [];
                set.UnionWith(idSet);
            }
            notes.AddRange(scan.Notes);
        }
        foreach (var path in Directory.EnumerateFiles(dlc.Path, "*.m3cd", SearchOption.AllDirectories).Order(StringComparer.OrdinalIgnoreCase))
        {
            foreach (var line in File.ReadLines(path))
            {
                // A ';' line is a comment to a reader: M3 (LEC's ConfigFileProxy.ParseIni) still merges it, under a key that starts
                // with ';', which no class reads.
                if (line.TrimStart().StartsWith(';')) continue;
                foreach (Match m in SrField().Matches(line))
                {
                    if (int.TryParse(m.Groups[2].Value, NumberStyles.None, CultureInfo.InvariantCulture, out var id)) from(id, $"{Path.GetFileName(path)} {m.Groups[1].Value}");
                }
            }
        }
        if (ini.GetValueOrDefault("GUI")?.GetValueOrDefault("NameStrRef") is { } name && int.TryParse(name, NumberStyles.None, CultureInfo.InvariantCulture, out var nameId))
        {
            from(nameId, $"{dlc.Name}\\AutoLoad.ini NameStrRef");
        }
        if (skippedLocal > 0) notes.Add($"{dlc.Name}: {skippedLocal} references to a package's own TLK left out.");
        foreach (var (where, ids) in copies)
        {
            notes.Add($"{where}: ids {string.Join(", ", ids.Take(10))}{(ids.Count > 10 ? ", ..." : "")} left out. They are in a copy of another package's "
                      + "objects (ForcedExport, a package the mod neither ships as a file nor loads at startup): the game uses the loaded original.");
        }
    }

    private sealed record PackageScan(
        string? TablePackage,
        int SkippedLocal,
        List<(int Id, string Source)> Entries,
        Dictionary<string, HashSet<int>> Copies,
        List<string> Notes);

    private static PackageScan ScanPackage(string path, HashSet<string> tablePackages, HashSet<string> ownForced)
    {
        var file = Path.GetFileName(path);
        var entries = new List<(int, string)>();
        var copies = new Dictionary<string, HashSet<int>>(StringComparer.OrdinalIgnoreCase);
        var pkgNotes = new List<string>();
        var skippedLocal = 0;

        if (TablePackage(Path.GetFileNameWithoutExtension(path), tablePackages) is { } package)
        {
            using var tlk = MEPackageHandler.UnsafePartialLoad(path, e => e.ClassName == "BioTlkFile");
            foreach (var e in tlk.Exports.Where(e => e.ClassName == "BioTlkFile"))
            {
                foreach (var s in new ME1TalkFile(e).StringRefs) entries.Add((s.StringID, $"defined: {package}"));
            }
            return new PackageScan(package, 0, entries, copies, pkgNotes);
        }

        using var pcc = MEPackageHandler.UnsafePartialLoad(path, e => e.ClassName == "BioTlkFile" || !NoStrings.Contains(e.ClassName));
        var local = pcc.Exports.Where(e => e.ClassName == "BioTlkFile").SelectMany(e => new ME1TalkFile(e).StringRefs.Select(s => s.StringID)).ToHashSet();
        foreach (var exp in pcc.Exports.Where(e => !NoStrings.Contains(e.ClassName)))
        {
            // A ForcedExport under another package's name is a copy of that package's object (LE1CP's ModSettingsSubmenu, which
            // a menu page needs to compile): the game uses the original once that package is loaded, so its ids are not the mod's.
            var top = Top(exp);
            var copy = exp.IsForcedExport && !ownForced.Contains(top);
            void Use(int id, string source)
            {
                if (id <= 0) return;
                if (local.Contains(id)) skippedLocal++;
                else if (copy) (copies.TryGetValue($"{file} {top}", out var set) ? set : copies[$"{file} {top}"] = []).Add(id);
                else entries.Add((id, source));
            }
            var refs = new List<(string Path, int Id)>();
            foreach (var prop in exp.GetProperties()) ModChecker.CollectStringRefs(prop, ExportInspector.Label(prop), refs);
            foreach (var (prop, id) in refs) Use(id, $"{file} {exp.InstancedFullPath}.{prop}");
            if (exp.ClassName is "Function" or "State" or "Class") ScriptIds(exp, file, id => Use(id, $"{file} {exp.InstancedFullPath} (script)"), pkgNotes);
        }
        return new PackageScan(null, skippedLocal, entries, copies, pkgNotes);
    }

    /// <summary>Classes whose data holds no StringRef property: shared by <see cref="ModChecker"/>'s strings check.</summary>
    internal static bool CanHoldStringRefs(string className) => !NoStrings.Contains(className);

    /// <summary>
    /// The packages whose ForcedExports are the mod's own: those it ships as files (&lt;Pkg&gt;.pcc), and the top-level packages
    /// of its startup files (AutoLoad.ini GlobalPackageN), which hold its classes under their own package names.
    /// </summary>
    private static HashSet<string> OwnForcedPackages(IReadOnlyList<string> packages, Dictionary<string, Dictionary<string, string>> ini)
    {
        var own = packages.Select(Path.GetFileNameWithoutExtension).ToHashSet(StringComparer.OrdinalIgnoreCase)!;
        var startup = (ini.GetValueOrDefault("Packages") ?? []).Where(kv => kv.Key.StartsWith("GlobalPackage", StringComparison.OrdinalIgnoreCase))
            .Select(kv => kv.Value.Trim()).ToHashSet(StringComparer.OrdinalIgnoreCase);
        foreach (var path in packages.Where(p => startup.Contains(Path.GetFileNameWithoutExtension(p))))
        {
            using var header = MEPackageHandler.UnsafePartialLoad(path, _ => false);
            foreach (var e in header.Exports.Where(e => e.Parent is null && e.IsForcedExport)) own.Add(e.ObjectName.Instanced);
        }
        return own!;
    }

    private static string Top(IEntry entry)
    {
        while (entry.Parent is { } parent) entry = parent;
        return entry.ObjectName.Instanced;
    }

    /// <summary>The '$&lt;id&gt;' literals of a function's, state's or class's bytecode: the EX_StringRefConst tokens LEC's reader finds.</summary>
    private static void ScriptIds(ExportEntry exp, string file, Action<int> use, List<string> notes)
    {
        if (ObjectBinary.From(exp) is not UStruct { ScriptBytes.Length: > 0 } script) return;
        var (_, tokens) = Bytecode.ParseBytecode(script.ScriptBytes, exp);
        if (tokens.Any(t => (t.OpCodeString ?? "").Contains("UNKNOWN", StringComparison.Ordinal) || (t.CurrentStack ?? "").StartsWith("Exception", StringComparison.Ordinal)
                            || (t.CurrentStack ?? "").Contains("Unknown Token", StringComparison.Ordinal)))
        {
            notes.Add($"{file} {exp.InstancedFullPath}: LEC's reader did not read all its bytecode, so '$<id>' literals after that point are not seen.");
        }
        foreach (var token in tokens.Where(t => t.OpCode == 0x4F))
        {
            var m = StringRefToken().Match(token.CurrentStack ?? "");
            if (m.Success && int.TryParse(m.Groups[1].Value, NumberStyles.None, CultureInfo.InvariantCulture, out var id)) use(id);
        }
    }

    /// <summary>The package a file is a table of: &lt;Pkg&gt;.pcc or &lt;Pkg&gt;_&lt;code&gt;.pcc for a GlobalTalkTable package.</summary>
    internal static string? TablePackage(string fileName, HashSet<string> tablePackages)
    {
        if (tablePackages.Contains(fileName)) return tablePackages.First(p => p.Equals(fileName, StringComparison.OrdinalIgnoreCase));
        var underscore = fileName.LastIndexOf('_');
        if (underscore <= 0) return null;
        var (package, code) = (fileName[..underscore], fileName[(underscore + 1)..]);
        return code.Length is >= 2 and <= 4 && code.All(char.IsAsciiLetter) && tablePackages.TryGetValue(package, out var found) ? found : null;
    }

    /// <param name="Path">The .tsv file.</param>
    internal sealed record Expected(string Path, IReadOnlyDictionary<int, string> Strings);

    /// <summary>
    /// The text each code must show: &lt;code&gt;.tsv, else the file of its language (FE shows FR.tsv, RA shows RU.tsv).
    /// Read as lectool tlkpackage reads them: UTF-8, '#' comments, id, one tab and the text.
    /// </summary>
    internal static Dictionary<string, Expected> ReadExpected(string folder, List<string> notes)
    {
        if (!Directory.Exists(folder)) throw new DirectoryNotFoundException($"expect: no folder {folder}.");
        var files = new Dictionary<string, Expected>(StringComparer.OrdinalIgnoreCase);
        foreach (var path in Directory.EnumerateFiles(folder, "*.tsv"))
        {
            files[Path.GetFileNameWithoutExtension(path).ToUpperInvariant()] = new Expected(path, ReadTsv(path));
        }
        if (files.Count == 0) throw new ArgumentException($"expect: {folder} has no .tsv file.");
        var byCode = new Dictionary<string, Expected>(StringComparer.OrdinalIgnoreCase);
        foreach (var code in KnownCodes)
        {
            if (files.TryGetValue(code, out var own) || (TextFile.TryGetValue(code, out var language) && files.TryGetValue(language, out own))) byCode[code] = own;
        }
        var unused = files.Keys.Where(k => !KnownCodes.Contains(k)).ToList();
        if (unused.Count > 0) notes.Add($"expect: {string.Join(", ", unused.Select(u => u + ".tsv"))} named no LE1 code, left out.");
        return byCode;
    }

    internal static Dictionary<int, string> ReadTsv(string path)
    {
        var strings = new Dictionary<int, string>();
        var lines = File.ReadAllLines(path, new UTF8Encoding(false, true));
        for (var i = 0; i < lines.Length; i++)
        {
            if (lines[i].Length == 0 || lines[i][0] == '#') continue;
            var parts = lines[i].Split('\t');
            if (parts.Length != 2 || !int.TryParse(parts[0], NumberStyles.None, CultureInfo.InvariantCulture, out var id) || id == 0)
            {
                throw new InvalidDataException($"{path} line {i + 1}: not an id, one tab and the text.");
            }
            if (!strings.TryAdd(id, parts[1])) throw new InvalidDataException($"{path} line {i + 1}: id {id} twice.");
        }
        return strings;
    }

    /// <summary>The codes asked for, upper-cased; none: the 13 of the base game. A code LE1 does not have is refused.</summary>
    internal static List<string> Codes(string? languages)
    {
        var codes = Split(languages).Select(c => c.ToUpperInvariant()).Distinct().ToList();
        var unknown = codes.Where(c => !KnownCodes.Contains(c)).ToList();
        if (unknown.Count > 0)
        {
            throw new ArgumentException($"languages: {string.Join(", ", unknown.Select(c => $"'{c}'"))} is not a text code. Codes, comma-separated: "
                                        + $"{string.Join(" ", AllCodes)} (the default), and {string.Join(" ", MoreCodes)}.");
        }
        return codes.Count > 0 ? codes : [.. AllCodes];
    }

    /// <summary>'74220000-74220033,184267'. A value that names no id, or id 0, is refused.</summary>
    internal static List<int> ParseIds(string text)
    {
        var ids = new List<int>();
        foreach (var part in Split(text))
        {
            var dash = part.IndexOf('-');
            bool Num(string s, out int v) => int.TryParse(s.Trim(), NumberStyles.None, CultureInfo.InvariantCulture, out v);
            if (dash < 0 && Num(part, out var one)) ids.Add(one);
            else if (dash > 0 && Num(part[..dash], out var a) && Num(part[(dash + 1)..], out var b) && a <= b && b - a < MaxSpan) ids.AddRange(Enumerable.Range(a, b - a + 1));
            else throw new ArgumentException($"ids: '{part}' is not an id or a range first-last (at most {MaxSpan} ids).");
        }
        if (ids.Count == 0) throw new ArgumentException($"ids: '{text}' names no id. Leave ids out to check the mod's own ids.");
        if (ids.Contains(0)) throw new ArgumentException("ids: 0 is not a string id (they start at 1).");
        return ids.Distinct().ToList();
    }

    /// <summary>A mod's DLC folders (moddesc.ini, mod folder or M3 library name, as mod_check takes) under their destdirs names, or one DLC folder.</summary>
    private static List<GlobalTalkTables.Folder> Folders(MEGame game, string mod, out string? moddesc)
    {
        var path = GamePaths.ToWindowsPath(mod.Trim());
        if (Directory.Exists(path) && File.Exists(Path.Combine(path, "AutoLoad.ini")))
        {
            moddesc = null;
            return [GlobalTalkTables.FromFolder(Path.GetFullPath(path))];
        }
        var (desc, folders) = ModInstaller.LocateTargets(game, mod.Trim());
        moddesc = desc;
        return [.. folders.Select(f => new GlobalTalkTables.Folder(f.Name, f.Source))];
    }

    private static string[] Split(string? list) => (list ?? "").Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);

    /// <summary>
    /// Comma-separated items, where a Windows path may hold a comma: from each piece on, the longest run of pieces that names an
    /// existing file or folder is one item; a piece that starts none is an item on its own (an M3 library name).
    /// </summary>
    internal static List<string> SplitItems(string? list)
    {
        var pieces = (list ?? "").Split(',');
        var items = new List<string>();
        for (var i = 0; i < pieces.Length;)
        {
            var take = 1;
            for (var j = pieces.Length; j > i + 1; j--)
            {
                var joined = GamePaths.ToWindowsPath(string.Join(",", pieces[i..j]).Trim());
                if (Directory.Exists(joined) || File.Exists(joined))
                {
                    take = j - i;
                    break;
                }
            }
            var item = string.Join(",", pieces[i..(i + take)]).Trim();
            if (item.Length > 0) items.Add(item);
            i += take;
        }
        return items;
    }

    [GeneratedRegex(@"\b(sr\w+)\s*=\s*(\d+)")]
    private static partial Regex SrField();

    [GeneratedRegex(@"^\$(\d+)")]
    private static partial Regex StringRefToken();
}
