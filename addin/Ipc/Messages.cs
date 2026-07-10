using Newtonsoft.Json;

namespace McpCad.Addin.Ipc
{
    /// <summary>
    /// Wire contract between the Python MCP server and the add-in. One JSON object
    /// per line (newline-delimited framing) over the named pipe.
    ///
    /// Request:  {"id": "...", "tool": "extrude_sketch", "args": { ... }}
    /// Response: {"ok": true,  "result": &lt;dict | DTO-shaped object&gt;}
    ///        |  {"ok": false, "error": {"type": "...", "es": "...", "en": "..."}}
    ///
    /// Requests are parsed as a <see cref="JObject"/> in
    /// <c>NamedPipeServer.HandleLine</c> (the `args` object is forwarded to the
    /// dispatcher as-is), so there is no Request POCO. The `tool` names mirror the
    /// Python SolidWorksClient Protocol 1:1 — the surface stays constrained
    /// (CLAUDE.md #2): the bridge exposes named operations, never arbitrary
    /// SolidWorks API methods.
    /// </summary>
    internal sealed class Response
    {
        [JsonProperty("ok")] public bool Ok;
        [JsonProperty("result", NullValueHandling = NullValueHandling.Ignore)] public object Result;
        [JsonProperty("error", NullValueHandling = NullValueHandling.Ignore)] public ErrorInfo Error;

        public static Response Success(object result) => new Response { Ok = true, Result = result };

        public static Response Failure(string type, string es, string en) =>
            new Response { Ok = false, Error = new ErrorInfo { Type = type, Es = es, En = en } };
    }

    /// <summary>
    /// Structured, bilingual error. The Python side rehydrates this into the
    /// matching exception class (SolidWorksError / SolidWorksConnectionError /
    /// ValueError) and formats the message with `_bilingual(es, en)` so the
    /// Spanish-first error contract (CLAUDE.md) is preserved end-to-end.
    /// </summary>
    internal sealed class ErrorInfo
    {
        [JsonProperty("type")] public string Type;
        [JsonProperty("es")] public string Es;
        [JsonProperty("en")] public string En;
    }
}
