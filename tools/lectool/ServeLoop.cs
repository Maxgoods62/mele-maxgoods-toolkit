using System.Text;
using System.Text.Json;
using LegendaryExplorerCore.Packages;

namespace Lectool;

internal enum ServeState
{
    Starting,
    Running,
    Stopping,
    Stopped,
}

internal sealed class ServeLoop
{
    private static readonly UTF8Encoding Utf8NoBom = new(encoderShouldEmitUTF8Identifier: false);

    private ServeState _state = ServeState.Starting;

    private void Transition(ServeState next) => _state = next;

    internal sealed class CommandSpec
    {
        public JsonElement? Id { get; init; }
        public string Game { get; init; }
        public string[] Args { get; init; }
        public string OutFile { get; init; }
        public Dictionary<string, string> Env { get; init; }
    }

    internal sealed class CommandResult
    {
        public JsonElement? Id { get; init; }
        public int ExitCode { get; init; }
        public string Stdout { get; init; } = "";
        public string Stderr { get; init; } = "";
    }

    public int RunServe(MEGame defaultGame, SessionCaches caches)
    {
        Transition(ServeState.Running);
        using var reader = new StreamReader(Console.OpenStandardInput(), Utf8NoBom, detectEncodingFromByteOrderMarks: true, leaveOpen: true);
        using var writer = new StreamWriter(Console.OpenStandardOutput(), Utf8NoBom, leaveOpen: true) { AutoFlush = true, NewLine = "\n" };

        try
        {
            string line;
            while (_state == ServeState.Running && (line = reader.ReadLine()) != null)
            {
                if (string.IsNullOrWhiteSpace(line)) continue;
                HandleLine(line, defaultGame, caches, writer);
            }
            return 0;
        }
        finally
        {
            Transition(ServeState.Stopped);
        }
    }

    public int RunBatch(MEGame defaultGame, SessionCaches caches, bool parallel, int jobs)
    {
        Transition(ServeState.Running);
        using var reader = new StreamReader(Console.OpenStandardInput(), Utf8NoBom, detectEncodingFromByteOrderMarks: true, leaveOpen: true);
        using var writer = new StreamWriter(Console.OpenStandardOutput(), Utf8NoBom, leaveOpen: true) { AutoFlush = true, NewLine = "\n" };

        try
        {
            var specs = new List<CommandSpec>();
            var parseErrors = new Dictionary<int, string>();
            string line;
            int idx = 0;
            while ((line = reader.ReadLine()) != null)
            {
                if (string.IsNullOrWhiteSpace(line)) continue;
                try
                {
                    using var doc = JsonDocument.Parse(line);
                    specs.Add(ParseSpec(doc.RootElement));
                }
                catch (Exception ex)
                {
                    specs.Add(new CommandSpec { Id = null, Args = null });
                    parseErrors[idx] = $"ERROR invalid JSON request: {ex.Message}";
                }
                idx++;
            }

            var results = ExecuteSpecs(specs, parseErrors, defaultGame, caches, parallel, jobs);
            int overallExit = 0;
            foreach (var r in results)
            {
                if (r.ExitCode != 0) overallExit = 1;
                WriteCommandResult(writer, r);
            }
            return overallExit;
        }
        finally
        {
            Transition(ServeState.Stopped);
        }
    }

    private void HandleLine(string line, MEGame defaultGame, SessionCaches caches, StreamWriter writer)
    {
        JsonDocument doc;
        try
        {
            doc = JsonDocument.Parse(line);
        }
        catch (Exception ex)
        {
            WriteErrorJson(writer, null, $"ERROR invalid JSON: {ex.Message}");
            return;
        }

        using (doc)
        {
            var root = doc.RootElement;
            if (root.ValueKind != JsonValueKind.Object)
            {
                WriteErrorJson(writer, null, "ERROR request must be a JSON object");
                return;
            }

            JsonElement? id = root.TryGetProperty("id", out var idEl) ? idEl.Clone() : null;
            var op = root.TryGetProperty("op", out var opEl) && opEl.ValueKind == JsonValueKind.String ? opEl.GetString() : null;

            if (op == "quit")
            {
                Transition(ServeState.Stopping);
                WriteOkJson(writer, id);
                return;
            }
            if (op == "ping")
            {
                WriteOkJson(writer, id);
                return;
            }
            if (op == "batch")
            {
                HandleBatchRequest(root, id, defaultGame, caches, writer);
                return;
            }

            var spec = ParseSpec(root);
            var res = ExecuteOne(spec, defaultGame, caches);
            WriteCommandResult(writer, res);
        }
    }

    private static void HandleBatchRequest(JsonElement root, JsonElement? id, MEGame defaultGame, SessionCaches caches, StreamWriter writer)
    {
        bool parallel = !root.TryGetProperty("parallel", out var parEl) || parEl.ValueKind != JsonValueKind.False;
        int jobs = root.TryGetProperty("jobs", out var jobsEl) && jobsEl.ValueKind == JsonValueKind.Number && jobsEl.TryGetInt32(out var j) ? j : 0;

        if (!root.TryGetProperty("commands", out var cmdsEl) || cmdsEl.ValueKind != JsonValueKind.Array)
        {
            WriteErrorJson(writer, id, "ERROR batch request requires a 'commands' array");
            return;
        }

        var specs = new List<CommandSpec>();
        var parseErrors = new Dictionary<int, string>();
        int idx = 0;
        foreach (var item in cmdsEl.EnumerateArray())
        {
            if (item.ValueKind != JsonValueKind.Object)
            {
                specs.Add(new CommandSpec());
                parseErrors[idx] = "ERROR batch item must be a JSON object";
            }
            else
            {
                specs.Add(ParseSpec(item));
            }
            idx++;
        }

        var results = ExecuteSpecs(specs, parseErrors, defaultGame, caches, parallel, jobs);
        int overallExit = results.All(r => r.ExitCode == 0) ? 0 : 1;

        using var ms = new MemoryStream();
        using (var jw = new Utf8JsonWriter(ms))
        {
            jw.WriteStartObject();
            WriteId(jw, id);
            jw.WriteNumber("exitCode", overallExit);
            jw.WritePropertyName("results");
            jw.WriteStartArray();
            foreach (var r in results)
            {
                jw.WriteStartObject();
                WriteId(jw, r.Id);
                jw.WriteNumber("exitCode", r.ExitCode);
                jw.WriteString("stdout", r.Stdout);
                jw.WriteString("stderr", r.Stderr);
                jw.WriteEndObject();
            }
            jw.WriteEndArray();
            jw.WriteEndObject();
        }
        writer.WriteLine(Encoding.UTF8.GetString(ms.GetBuffer(), 0, (int)ms.Length));
    }

    private static CommandResult[] ExecuteSpecs(
        List<CommandSpec> specs,
        Dictionary<int, string> parseErrors,
        MEGame defaultGame,
        SessionCaches caches,
        bool parallel,
        int jobs)
    {
        var results = new CommandResult[specs.Count];
        if (specs.Count == 0) return results;

        if (parallel && specs.Count > 1)
        {
            int maxDop = jobs > 0 ? jobs : Environment.ProcessorCount;
            Parallel.For(0, specs.Count, new ParallelOptions { MaxDegreeOfParallelism = maxDop }, i =>
            {
                results[i] = parseErrors.TryGetValue(i, out var err)
                    ? new CommandResult { Id = specs[i].Id, ExitCode = 1, Stdout = err + "\n" }
                    : ExecuteOne(specs[i], defaultGame, caches);
            });
        }
        else
        {
            for (int i = 0; i < specs.Count; i++)
            {
                results[i] = parseErrors.TryGetValue(i, out var err)
                    ? new CommandResult { Id = specs[i].Id, ExitCode = 1, Stdout = err + "\n" }
                    : ExecuteOne(specs[i], defaultGame, caches);
            }
        }
        return results;
    }

    private static CommandResult ExecuteOne(CommandSpec spec, MEGame defaultGame, SessionCaches caches)
    {
        if (spec.Args == null || spec.Args.Length == 0)
        {
            return new CommandResult
            {
                Id = spec.Id,
                ExitCode = 1,
                Stdout = "ERROR usage: lectool <command> <args>; the commands are listed in tools/lectool/README.md\n",
            };
        }

        var gameStr = spec.Game;
        if (string.IsNullOrEmpty(gameStr) && spec.Env != null && spec.Env.TryGetValue("LECGAME", out var envGame) && !string.IsNullOrEmpty(envGame))
            gameStr = envGame;

        MEGame game = defaultGame;
        if (!string.IsNullOrEmpty(gameStr))
        {
            if (gameStr is not ("LE1" or "LE2" or "LE3"))
            {
                return new CommandResult
                {
                    Id = spec.Id,
                    ExitCode = 1,
                    Stdout = $"ERROR LECGAME={gameStr}: use LE1, LE2 or LE3\n",
                };
            }
            game = Enum.Parse<MEGame>(gameStr);
        }

        using var outWriter = new StringWriter { NewLine = "\n" };
        using var errWriter = new StringWriter { NewLine = "\n" };
        int exitCode;
        try
        {
            exitCode = LectoolRunner.Run(game, spec.Args, outWriter, errWriter, caches, spec.Env);
        }
        catch (Exception ex)
        {
            errWriter.WriteLine(ex.ToString());
            exitCode = 1;
        }

        var stdoutText = outWriter.ToString();
        var stderrText = errWriter.ToString();

        if (!string.IsNullOrEmpty(spec.OutFile))
        {
            try
            {
                MeleMcp.Core.PackageWriter.EnsureWritable(game, spec.OutFile);
                var parent = Path.GetDirectoryName(Path.GetFullPath(spec.OutFile));
                if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);
                MeleMcp.Core.AtomicFile.WriteAllText(spec.OutFile, stdoutText);
                stdoutText = "";
            }
            catch (Exception ex)
            {
                stderrText += (stderrText.Length > 0 && !stderrText.EndsWith('\n') ? "\n" : "") + "ERROR " + ex.Message + "\n";
                exitCode = 1;
            }
        }

        return new CommandResult
        {
            Id = spec.Id,
            ExitCode = exitCode,
            Stdout = stdoutText,
            Stderr = stderrText,
        };
    }

    private static CommandSpec ParseSpec(JsonElement obj)
    {
        JsonElement? id = obj.TryGetProperty("id", out var idEl) ? idEl.Clone() : null;
        string game = obj.TryGetProperty("game", out var gEl) && gEl.ValueKind == JsonValueKind.String ? gEl.GetString() : null;
        string outFile = obj.TryGetProperty("outFile", out var ofEl) && ofEl.ValueKind == JsonValueKind.String ? ofEl.GetString() : null;

        string[] cmdArgs = null;
        if (obj.TryGetProperty("args", out var argsEl) && argsEl.ValueKind == JsonValueKind.Array)
        {
            var list = new List<string>();
            foreach (var a in argsEl.EnumerateArray())
                list.Add(a.ValueKind == JsonValueKind.String ? a.GetString() ?? "" : a.ToString());
            cmdArgs = list.ToArray();
        }

        Dictionary<string, string> env = null;
        if (obj.TryGetProperty("env", out var envEl) && envEl.ValueKind == JsonValueKind.Object)
        {
            env = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (var prop in envEl.EnumerateObject())
                if (prop.Value.ValueKind == JsonValueKind.String) env[prop.Name] = prop.Value.GetString();
        }

        return new CommandSpec { Id = id, Game = game, Args = cmdArgs, OutFile = outFile, Env = env };
    }

    private static void WriteId(Utf8JsonWriter jw, JsonElement? id)
    {
        jw.WritePropertyName("id");
        if (id is { } el) el.WriteTo(jw);
        else jw.WriteNullValue();
    }

    private static void WriteCommandResult(StreamWriter writer, CommandResult r)
    {
        using var ms = new MemoryStream();
        using (var jw = new Utf8JsonWriter(ms))
        {
            jw.WriteStartObject();
            WriteId(jw, r.Id);
            jw.WriteNumber("exitCode", r.ExitCode);
            jw.WriteString("stdout", r.Stdout);
            jw.WriteString("stderr", r.Stderr);
            jw.WriteEndObject();
        }
        writer.WriteLine(Encoding.UTF8.GetString(ms.GetBuffer(), 0, (int)ms.Length));
    }

    private static void WriteOkJson(StreamWriter writer, JsonElement? id)
    {
        using var ms = new MemoryStream();
        using (var jw = new Utf8JsonWriter(ms))
        {
            jw.WriteStartObject();
            WriteId(jw, id);
            jw.WriteBoolean("ok", true);
            jw.WriteEndObject();
        }
        writer.WriteLine(Encoding.UTF8.GetString(ms.GetBuffer(), 0, (int)ms.Length));
    }

    private static void WriteErrorJson(StreamWriter writer, JsonElement? id, string message)
    {
        using var ms = new MemoryStream();
        using (var jw = new Utf8JsonWriter(ms))
        {
            jw.WriteStartObject();
            WriteId(jw, id);
            jw.WriteNumber("exitCode", 1);
            jw.WriteString("stdout", message + "\n");
            jw.WriteString("stderr", "");
            jw.WriteEndObject();
        }
        writer.WriteLine(Encoding.UTF8.GetString(ms.GetBuffer(), 0, (int)ms.Length));
    }
}
