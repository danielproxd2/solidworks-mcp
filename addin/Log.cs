using System;
using System.IO;

namespace SolidWorksHarness.Addin
{
    /// <summary>
    /// Minimal, local-only diagnostic log for the add-in lifecycle and IPC.
    ///
    /// PRODUCT CONSTRAINT (CLAUDE.md #1/#5): customer geometry and design content
    /// must never be telemetered or persisted. This logger writes ONLY to a local
    /// file under %LOCALAPPDATA%\SolidWorksHarness and records lifecycle events, our own
    /// operation NAMES (e.g. "extrude_sketch"), and error text. It must NEVER be
    /// passed request `args` (which can carry dimensions / file paths = customer
    /// data). Callers log tool names, not argument values.
    /// </summary>
    internal static class Log
    {
        private static readonly object _lock = new object();

        // Size cap per generation; one rotated generation (addin.log.1) is kept,
        // so on-disk usage stays under ~2x this value.
        private const long MaxBytes = 5 * 1024 * 1024;

        private static readonly string _path = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "SolidWorksHarness", "addin.log");

        public static string Path_ => _path;

        public static void Write(string message)
        {
            try
            {
                lock (_lock)
                {
                    Directory.CreateDirectory(System.IO.Path.GetDirectoryName(_path));
                    RotateIfOversized();
                    File.AppendAllText(
                        _path,
                        DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + "  " + message + Environment.NewLine);
                }
            }
            catch
            {
                // Logging must never throw into the SolidWorks process.
            }
        }

        private static void RotateIfOversized()
        {
            var info = new FileInfo(_path);
            if (!info.Exists || info.Length < MaxBytes) return;
            string rotated = _path + ".1";
            if (File.Exists(rotated)) File.Delete(rotated);
            File.Move(_path, rotated);
        }
    }
}
