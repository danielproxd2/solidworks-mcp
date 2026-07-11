using System;
using System.IO;
using System.IO.Pipes;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Threading;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

namespace McpCad.Addin.Ipc
{
    /// <summary>
    /// Local named-pipe server (\\.\pipe\mcp_cad_bridge). Runs a single background
    /// thread that accepts one client (the Python MCP server) at a time, reads
    /// newline-delimited JSON request lines, hands each to the
    /// <see cref="Dispatcher"/> (which marshals to SW's main thread), and writes
    /// the JSON response line back.
    ///
    /// <para>Why named pipes (not TCP): fully on-machine, no socket / no open
    /// port / no firewall prompt — aligns with the on-prem, no-telemetry,
    /// geometry-stays-local product constraints. Byte transmission mode + newline
    /// framing keeps the Python client trivial (it can use plain
    /// open(r'\\.\pipe\mcp_cad_bridge')).</para>
    ///
    /// <para>On client disconnect the pipe is torn down and a fresh instance is
    /// created, so the Python server can reconnect freely (e.g. Claude Code
    /// restart) without restarting SolidWorks.</para>
    /// </summary>
    internal sealed class NamedPipeServer
    {
        private readonly string _pipeName;
        private readonly Dispatcher _dispatcher;
        private Thread _thread;
        private volatile bool _running;
        private volatile NamedPipeServerStream _current;  // live stream, for teardown

        public NamedPipeServer(string pipeName, Dispatcher dispatcher)
        {
            _pipeName = pipeName;
            _dispatcher = dispatcher;
        }

        /// <summary>Create the pipe stream with a current-user-only ACL.
        /// Security configuration is fail-closed: if the ACL cannot be applied,
        /// the bridge is not created with broader default permissions.</summary>
        private NamedPipeServerStream CreateServerStream()
        {
            return new NamedPipeServerStream(
                _pipeName, PipeDirection.InOut, 1, PipeTransmissionMode.Byte,
                PipeOptions.None, 0, 0, CurrentUserOnlySecurity());
        }

        /// <summary>Pipe ACL granting full control to the current user's SID only
        /// (no Everyone/other-user access). The Python client runs as the same user,
        /// so it still connects.</summary>
        private static PipeSecurity CurrentUserOnlySecurity()
        {
            var security = new PipeSecurity();
            SecurityIdentifier sid = WindowsIdentity.GetCurrent().User;
            security.AddAccessRule(new PipeAccessRule(sid, PipeAccessRights.FullControl, AccessControlType.Allow));
            return security;
        }

        public void Start()
        {
            if (_running) return;
            _running = true;
            _thread = new Thread(Loop)
            {
                IsBackground = true,
                Name = "McpCadPipeServer",
            };
            _thread.Start();
            Log.Write("pipe server started: \\\\.\\pipe\\" + _pipeName);
        }

        public void Stop()
        {
            _running = false;
            // Unblock a pending WaitForConnection (no client yet) by briefly
            // connecting to ourselves.
            try
            {
                using (var nudge = new NamedPipeClientStream(".", _pipeName, PipeDirection.InOut))
                {
                    nudge.Connect(200);
                }
            }
            catch
            {
                // Nothing waiting, or already torn down — fine.
            }
            // Unblock a ReadLine blocked on an already-connected-but-idle client
            // (the Python client keeps the handle open between calls): the nudge
            // can't attach to a busy single-instance pipe, so dispose the live
            // stream from here (Stop runs on the main thread; Loop is on the bg
            // thread) to make ReadLine throw and the loop exit.
            try { var s = _current; if (s != null) s.Dispose(); } catch { }
            // Let the background thread observe _running=false and exit so a later
            // ConnectToSW doesn't hit "all pipe instances are busy".
            try { _thread?.Join(2000); } catch { }
            Log.Write("pipe server stopping");
        }

        private void Loop()
        {
            while (_running)
            {
                NamedPipeServerStream pipe = null;
                try
                {
                    pipe = CreateServerStream();
                    _current = pipe;  // publish for Stop() to dispose if needed

                    pipe.WaitForConnection();
                    if (!_running) break;

                    var utf8 = new UTF8Encoding(false);
                    using (var reader = new StreamReader(pipe, utf8))
                    using (var writer = new StreamWriter(pipe, utf8) { AutoFlush = true })
                    {
                        string line;
                        while (_running && (line = reader.ReadLine()) != null)
                        {
                            string response = HandleLine(line);
                            writer.WriteLine(response);
                        }
                    }
                }
                catch (IOException ex)
                {
                    // A client tearing down its end (e.g. the Python server exits
                    // between sessions) surfaces here as a broken-pipe IOException.
                    // A fresh instance is created on the next iteration, so this is
                    // expected churn, not an error — log quietly and reconnect
                    // immediately.
                    if (_running) Log.Write("client disconnected: " + ex.Message);
                }
                catch (Exception ex)
                {
                    if (_running)
                    {
                        Log.Write("pipe loop error: " + ex.Message);
                        Thread.Sleep(200); // avoid a hot reconnect loop on persistent failure
                    }
                }
                finally
                {
                    _current = null;
                    try { if (pipe != null) pipe.Dispose(); } catch { }
                }
            }
            Log.Write("pipe server stopped");
        }

        /// <summary>
        /// Parse one request line and dispatch it. Parse/framing failures return a
        /// structured ValueError rather than killing the connection.
        /// </summary>
        private string HandleLine(string line)
        {
            if (string.IsNullOrWhiteSpace(line)) return string.Empty;

            string tool = null;
            try
            {
                var req = JObject.Parse(line);
                tool = (string)req["tool"];
                if (string.IsNullOrEmpty(tool))
                {
                    return JsonConvert.SerializeObject(Response.Failure(
                        "ValueError",
                        "Solicitud sin 'tool'.",
                        "Request missing 'tool'."));
                }
                var args = req["args"] as JObject ?? new JObject();
                return _dispatcher.Invoke(tool, args);
            }
            catch (JsonException ex)
            {
                return JsonConvert.SerializeObject(Response.Failure(
                    "ValueError",
                    "JSON inválido en la solicitud: " + ex.Message,
                    "Invalid request JSON: " + ex.Message));
            }
            catch (Exception ex)
            {
                Log.Write("HandleLine error (" + (tool ?? "?") + "): " + ex.Message);
                return JsonConvert.SerializeObject(Response.Failure(
                    "SolidWorksError",
                    "Error procesando la solicitud: " + ex.Message,
                    "Error handling request: " + ex.Message));
            }
        }
    }
}
