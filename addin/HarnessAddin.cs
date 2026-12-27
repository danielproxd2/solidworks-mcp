using System;
using System.Runtime.InteropServices;
using SolidWorksHarness.Addin.Ipc;
using SolidWorksHarness.Addin.Operations;
using Microsoft.Win32;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swpublished;

namespace SolidWorksHarness.Addin
{
    /// <summary>
    /// solidworks-harness in-process SolidWorks add-in. Loads inside SLDWORKS.exe, holds the
    /// live ISldWorks pointer, and serves the constrained solidworks-harness operation surface
    /// over a local named pipe so the Python MCP server can drive SolidWorks
    /// in-process (no cross-process COM marshalling, no late-binding DISPID
    /// workarounds).
    ///
    /// <para>This is the third execution backend behind the Python SolidWorksClient
    /// Protocol seam, alongside MockSolidWorksClient and the out-of-process
    /// WinComSolidWorksClient. It is additive and opt-in (Python selects it via
    /// SOLIDWORKS_HARNESS_USE_ADDIN=1); the out-of-process path remains the default.</para>
    /// </summary>
    [ComVisible(true)]
    [Guid(AddinGuid)]
    public class HarnessAddin : ISwAddin
    {
        /// <summary>
        /// Stable CLSID for this add-in. The same GUID is used for COM registration
        /// (RegAsm) and for the SolidWorks Addins / AddInsStartup registry keys, so
        /// it MUST match the [Guid] attribute above. Do not change it once shipped.
        /// </summary>
        public const string AddinGuid = "B6B3B9F0-1E2D-4C7A-9A3E-7C1F2D4E8A60";

        private const string Title = "solidworks-harness bridge";
        private const string Description =
            "Local IPC bridge between SolidWorks and the solidworks-harness server.";

        /// <summary>Named pipe the Python server connects to: \\.\pipe\solidworks_harness_bridge.</summary>
        public const string PipeName = "solidworks_harness_bridge";

        private ISldWorks _sw;
        private SldWorks _swEvents;
        private int _cookie;
        private Dispatcher _dispatcher;
        private NamedPipeServer _pipe;
        private System.Windows.Forms.Timer _pump;

        // ---- ISwAddin ---------------------------------------------------------

        public bool ConnectToSW(object ThisSW, int Cookie)
        {
            try
            {
                _sw = (ISldWorks)ThisSW;
                _cookie = Cookie;

                var ops = new SolidWorksOps(_sw);
                _dispatcher = new Dispatcher(ops);

                // The queue must be drained on SW's main (STA) thread — the only
                // safe place to touch the SW API. Two drivers, both main-thread:
                //
                //  * OnIdleNotify: fast path, but fires only on idle TRANSITIONS.
                //    If SW is already idle and nothing else happens, a queued
                //    request is never drained (observed: 1st call ok, 2nd timed
                //    out). So it cannot be the sole trigger.
                //  * A WinForms timer: posts WM_TIMER to this thread repeatedly
                //    regardless of idle state (and even when SW is backgrounded),
                //    guaranteeing the queue drains. This is the reliable driver.
                //
                // Both call Dispatcher.OnIdle(), which is idempotent; they never
                // run concurrently (single main thread), so no locking is needed.
                _swEvents = (SldWorks)_sw;
                _swEvents.OnIdleNotify += OnIdle;

                _pump = new System.Windows.Forms.Timer { Interval = 25 };
                _pump.Tick += (s, e) => { _dispatcher?.OnIdle(); };
                _pump.Start();

                _pipe = new NamedPipeServer(PipeName, _dispatcher);
                _pipe.Start();

                Log.Write("ConnectToSW ok (cookie=" + _cookie + "); log at " + Log.Path_);
                return true;
            }
            catch (Exception ex)
            {
                Log.Write("ConnectToSW FAILED: " + ex);
                return false;
            }
        }

        public bool DisconnectFromSW()
        {
            try { _pump?.Stop(); _pump?.Dispose(); } catch (Exception ex) { Log.Write("pump stop: " + ex.Message); }
            try { _pipe?.Stop(); } catch (Exception ex) { Log.Write("pipe stop: " + ex.Message); }
            try { if (_swEvents != null) _swEvents.OnIdleNotify -= OnIdle; }
            catch (Exception ex) { Log.Write("event unsub: " + ex.Message); }

            _pump = null;
            _pipe = null;
            _dispatcher = null;
            _swEvents = null;
            _sw = null;

            // Release the SW COM references promptly so SolidWorks can shut down
            // cleanly (standard add-in teardown).
            GC.Collect();
            GC.WaitForPendingFinalizers();
            GC.Collect();
            GC.WaitForPendingFinalizers();

            Log.Write("DisconnectFromSW ok");
            return true;
        }

        /// <summary>OnIdleNotify handler — runs on the SW main thread; drains the IPC queue.</summary>
        private int OnIdle()
        {
            return _dispatcher != null ? _dispatcher.OnIdle() : 0;
        }

        // ---- COM registration (invoked by RegAsm) -----------------------------
        //
        // RegAsm writes the CLSID/InprocServer32 entries; these two functions add
        // the SolidWorks-specific keys that make SW discover and auto-load the
        // add-in:
        //   HKLM\SOFTWARE\SolidWorks\Addins\{GUID}      -> registration (machine)
        //   HKCU\Software\SolidWorks\AddInsStartup\{GUID} -> load on startup (user)
        // Register with the 64-bit RegAsm so the HKLM write lands in the 64-bit
        // view that the 64-bit SOLIDWORKS reads:
        //   %WINDIR%\Microsoft.NET\Framework64\v4.0.30319\RegAsm.exe /codebase SolidWorksHarness.Addin.dll

        private static string AddinKeyName => "{" + AddinGuid + "}";

        [ComRegisterFunction]
        public static void RegisterFunction(Type t)
        {
            try
            {
                using (RegistryKey hklm = Registry.LocalMachine.CreateSubKey(
                    @"SOFTWARE\SolidWorks\Addins\" + AddinKeyName))
                {
                    hklm.SetValue(null, 0, RegistryValueKind.DWord); // (default) = 0 (loaded state)
                    hklm.SetValue("Title", Title, RegistryValueKind.String);
                    hklm.SetValue("Description", Description, RegistryValueKind.String);
                }

                using (RegistryKey hkcu = Registry.CurrentUser.CreateSubKey(
                    @"Software\SolidWorks\AddInsStartup\" + AddinKeyName))
                {
                    hkcu.SetValue(null, 1, RegistryValueKind.DWord); // load on SW startup
                }
            }
            catch (Exception ex)
            {
                // Surface to RegAsm's console; do not throw (would abort registration).
                Console.Error.WriteLine("solidworks-harness add-in COM register failed: " + ex.Message);
            }
        }

        [ComUnregisterFunction]
        public static void UnregisterFunction(Type t)
        {
            try { Registry.LocalMachine.DeleteSubKeyTree(@"SOFTWARE\SolidWorks\Addins\" + AddinKeyName, false); }
            catch (Exception ex) { Console.Error.WriteLine("solidworks-harness HKLM unregister: " + ex.Message); }

            try { Registry.CurrentUser.DeleteSubKeyTree(@"Software\SolidWorks\AddInsStartup\" + AddinKeyName, false); }
            catch (Exception ex) { Console.Error.WriteLine("solidworks-harness HKCU unregister: " + ex.Message); }
        }
    }
}
