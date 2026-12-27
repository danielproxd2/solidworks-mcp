using System;

namespace SolidWorksHarness.Addin.Operations
{
    /// <summary>
    /// Thrown by SolidWorksOps when an operation fails in a way that maps to a
    /// specific Python exception. Carries the Python exception class name plus an
    /// English message, matching the repo's error contract.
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

        public SwOpError(string kind, string message) : base(message)
        {
            Kind = kind;
        }

        public static SwOpError BadInput(string message) => new SwOpError("ValueError", message);

        public static SwOpError Failed(string message) => new SwOpError("SolidWorksError", message);
    }
}
