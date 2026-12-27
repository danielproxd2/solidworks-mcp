using System;
using System.Collections.Concurrent;
using System.Threading;
using SolidWorksHarness.Addin.Operations;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

namespace SolidWorksHarness.Addin.Ipc
{
    /// <summary>
    /// Marshals IPC requests from the background pipe thread onto SolidWorks'
    /// main (STA) thread.
    ///
    /// <para>The SolidWorks API is single-threaded-apartment: every call must run
    /// on the thread that owns SW's COM apartment (the main UI thread). Calling
    /// from the pipe's background thread would cross-marshal (slow) or crash. So
    /// the pipe thread only ENQUEUES work and blocks on a per-call signal; the
    /// actual SW API calls happen inside <see cref="OnIdle"/>, which is wired to
    /// SldWorks.OnIdleNotify and therefore fires on the main thread. Executing in
    /// the idle handler keeps every SW call in-process — the whole point of the
    /// add-in.</para>
    ///
    /// <para>Threading: a single ConcurrentQueue with one producer (pipe thread)
    /// and one consumer (OnIdle on the main thread). Each call carries its own
    /// ManualResetEventSlim so the producer can wait for its specific result.</para>
    /// </summary>
    internal sealed class Dispatcher
    {
        private sealed class PendingCall
        {
            public string Tool;
            public JObject Args;
            public string ResultJson;
            public volatile bool Cancelled;  // set by Invoke on timeout; honored by Drain
            public readonly ManualResetEventSlim Done = new ManualResetEventSlim(false);
        }

        private static readonly JsonSerializerSettings _jsonSettings = new JsonSerializerSettings
        {
            Formatting = Formatting.None,
            // Keep results single-line so newline framing on the pipe is safe.
        };

        private readonly SolidWorksOps _ops;
        private readonly int _timeoutMs;
        private readonly ConcurrentQueue<PendingCall> _queue = new ConcurrentQueue<PendingCall>();
        private int _draining;  // reentrancy guard (see OnIdle)

        public Dispatcher(SolidWorksOps ops, int timeoutMs = 120000)
        {
            _ops = ops;
            _timeoutMs = timeoutMs;
        }

        /// <summary>
        /// Called on the BACKGROUND pipe thread. Enqueues the call and blocks until
        /// the main thread executes it (or the timeout elapses), then returns the
        /// serialized JSON response line.
        /// </summary>
        public string Invoke(string tool, JObject args)
        {
            var call = new PendingCall { Tool = tool, Args = args ?? new JObject() };
            _queue.Enqueue(call);

            if (!call.Done.Wait(_timeoutMs))
            {
                // OnIdle never drained this call in time — SW busy, modal dialog
                // open, or mid-operation. Mark it cancelled so a later Drain does
                // NOT execute it (an abandoned call still in the queue would
                // otherwise run when SW frees up — a delayed, unattended mutation
                // after the caller already saw a timeout). NOTE: this only covers
                // the still-queued case; a call already inside Execute cannot be
                // aborted and its mutation may land after this timeout reply —
                // the Python side's at-most-once / never-blind-retry discipline
                // is the mitigation. Then report.
                call.Cancelled = true;
                return Serialize(Response.Failure(
                    "SolidWorksError",
                    "Operation timed out (SolidWorks busy or a modal dialog is open): " + tool));
            }

            return call.ResultJson;
        }

        /// <summary>
        /// Wired to SldWorks.OnIdleNotify — runs on the SW MAIN (STA) thread.
        /// Drains every queued call and executes it in-process. Returns 0 (S_OK).
        /// </summary>
        public int OnIdle()
        {
            // Reentrancy guard: a long-running op (e.g. capture_views) may pump
            // the message loop (Application.DoEvents) to let SW repaint, which can
            // re-fire the WinForms timer Tick -> OnIdle on this same thread. Only
            // one drain may be in flight, or a second request could execute nested
            // inside the first.
            if (Interlocked.CompareExchange(ref _draining, 1, 0) != 0)
                return 0;
            try
            {
                return Drain();
            }
            finally
            {
                Interlocked.Exchange(ref _draining, 0);
            }
        }

        private int Drain()
        {
            while (_queue.TryDequeue(out var call))
            {
                if (call.Cancelled)
                {
                    call.Done.Set();  // waiter already gave up; just release the event
                    continue;
                }
                try
                {
                    object result = _ops.Execute(call.Tool, call.Args);
                    call.ResultJson = Serialize(Response.Success(result));
                }
                catch (SwOpError ex)
                {
                    call.ResultJson = Serialize(Response.Failure(ex.Kind, ex.Message));
                }
                catch (Exception ex)
                {
                    // Last-resort: never let an unexpected exception escape onto the
                    // SW main thread. Surface it as a generic error.
                    call.ResultJson = Serialize(Response.Failure(
                        "SolidWorksError",
                        "Add-in internal error: " + ex.Message));
                    Log.Write("OnIdle unhandled (" + call.Tool + "): " + ex);
                }
                finally
                {
                    call.Done.Set();
                }
            }
            return 0;
        }

        private static string Serialize(Response r) => JsonConvert.SerializeObject(r, _jsonSettings);
    }
}
