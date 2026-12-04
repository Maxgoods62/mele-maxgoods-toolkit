using LegendaryExplorerCore.Packages;
using LegendaryExplorerCore.UnrealScript;

namespace MeleMcp.Core;

public static class ScriptDecompiler
{
    /// <summary>UnrealScript source of a class, state, function or struct export, as LEX's script editor shows it.</summary>
    public static string Decompile(MEGame game, string fileOrPath, string export) =>
        ScriptLibCache.WithReadOnlyLib(game, fileOrPath, entry =>
        {
            var target = ExportInspector.Resolve(entry.Package, export);
            entry.EnsureExportLoaded(target);
            var (_, text) = UnrealScriptCompiler.DecompileExport(target, entry.Lib, entry.Usop);
            return $"#{target.UIndex} {target.ClassName} {target.InstancedFullPath}\n{text}";
        });
}
