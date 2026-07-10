using System;

namespace McpCad.Addin.Operations
{
    /// <summary>
    /// Thrown by SolidWorksOps when an operation fails in a way that maps to a
    /// specific Python exception. Carries the Python exception class name plus a
    /// bilingual (Spanish-first) message, matching the repo's error contract.
    ///
    /// <para>Kind values mirror the Python classes in solidworks.py:</para>
    /// <list type="bullet">
    ///   <item>"SolidWorksError" — operation failed (bad SW state, API returned failure)</item>
    ///   <item>"SolidWorksConnectionError" — no active doc / lost SW context</item>
    ///   <item>"ValueError" — bad input (unknown tool, missing/invalid arg)</item>
    /// </list>
    /// </summary>
    internal sealed class SwOpError : Exception
    {
        public string Kind { get; }
        public string Es { get; }
        public string En { get; }

        public SwOpError(string kind, string es, string en) : base(en)
        {
            Kind = kind;
            Es = es;
            En = en;
        }

        public static SwOpError BadInput(string es, string en) => new SwOpError("ValueError", es, en);

        public static SwOpError Failed(string es, string en) => new SwOpError("SolidWorksError", es, en);
    }
}
