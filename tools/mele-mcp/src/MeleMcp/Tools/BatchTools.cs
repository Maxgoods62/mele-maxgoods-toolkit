using System.ComponentModel;
using System.Text.Json;
using MeleMcp.Core;
using ModelContextProtocol.Server;

namespace MeleMcp.Tools;

[McpServerToolType]
public static class BatchTools
{
    private const string PackageDescription =
        "Package file name (resolved to the highest mounted copy) or a full Windows or /mnt/<drive> path.";

    [McpServerTool(Name = "pkg_batch", Destructive = true),
     Description("Runs heterogeneous mutations on one package in a single open, one shared PackageCache, and one atomic save "
                 + "(all-or-nothing: any failure throws before saving). Supported op values: conv_add_node, conv_link, "
                 + "export_set_batch, tlk_set, kismet_batch, kismet_add, kismet_link, export_clone, export_rename, export_import. "
                 + "Aliases registered by kismet_batch, kismet_add, export_clone, or export_import can be used in later ops "
                 + "(and as @<alias> for object-reference property values). Refuses files inside the game install.")]
    public static PkgBatchResult PkgBatch(
        [Description("Game: LE1, LE2 or LE3.")] string game,
        [Description(PackageDescription)] string package,
        [Description("Ordered array of operation objects, each with an 'op' field naming the mutation and its parameters.")] JsonElement[] ops,
        [Description("Back up the package before saving (default true; false still refuses files in the game install).")] bool backup = true)
        => ToolErrors.Run(() => PackageBatch.Run(PackageTools.ParseGame(game), package, ops, backup));
}
