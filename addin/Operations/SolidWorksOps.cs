using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Threading;
using Newtonsoft.Json.Linq;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;

namespace SolidWorksHarness.Addin.Operations
{
    /// <summary>
    /// The constrained operation surface exposed to the Python MCP server. Each
    /// case in <see cref="Execute"/> maps 1:1 to a method on the Python
    /// SolidWorksClient Protocol — never to an arbitrary SolidWorks API call.
    /// Every method here runs on the SW main (STA) thread (the
    /// Dispatcher guarantees this), so SW API calls are in-process and early-bound.
    ///
    /// <para>UNITS: the Protocol is mm / degrees; the SolidWorks API is meters /
    /// radians. This class is the single conversion boundary for the add-in path —
    /// convert mm-&gt;m / deg-&gt;rad on the way in and m-&gt;mm / rad-&gt;deg on the way
    /// out, mirroring _M_PER_MM in solidworks.py. The Python PipeAddinSolidWorksClient
    /// passes mm straight through and does NOT convert.</para>
    /// </summary>
    internal sealed class SolidWorksOps
    {
        internal const double MetersPerMm = 0.001;

        private readonly ISldWorks _sw;

        // Sketch-origin tracking: set by create_sketch ("plane") /
        // create_sketch_on_face ("face"), read by extrude_sketch/extrude_cut to
        // flip the default direction for face-anchored cuts. Reset when the sketch
        // is consumed. Instance state persists across pipe calls (one SolidWorksOps
        // per ConnectToSW), mirroring WinComSolidWorksClient._sketch_origin.
        private string _sketchOrigin;

        // Batch scope (Phase 1): non-null while a begin_batch/end_batch (or
        // execute_batch) is in flight. Suppresses SW UI/graphics/feature-tree
        // updates so a multi-op composite pays ONE rebuild+redraw instead of one
        // per op. The Dispatcher drains every queued op on this one main thread in
        // order, so a scope opened by begin_batch naturally spans the ops until
        // end_batch — no locking needed.
        private BatchScope _batch;
        // Ref-count so a composite run inside run_feature_plan's batch nests
        // safely: only the OUTERMOST begin/end opens/disposes the scope (one
        // rebuild for the whole plan, not one per nested composite).
        private int _batchDepth;

        // Edge-signature snapshot taken BEFORE the previous batch op, so a selector
        // with scope:"new"/"last_feature" (build123d Select.LAST/NEW) used inside
        // execute_batch can target the edges the immediately-preceding op created.
        // Null outside a batch / before the first op.
        private HashSet<string> _scopeBaselineSigs;

        public SolidWorksOps(ISldWorks sw)
        {
            _sw = sw;
        }

        /// <summary>
        /// Tools this add-in currently implements. The Python side intersects its
        /// own _PORTED set with this list (returned by the `capabilities` handshake)
        /// and only routes a method through the pipe when it appears in BOTH —
        /// everything else falls back to the out-of-process COM driver. Grow this
        /// list one wave at a time as methods are ported.
        /// </summary>
        private static readonly string[] Implemented =
        {
            "ping",
            "capabilities",
            // Wave A — read/introspection:
            "get_bounding_box",
            "get_mass_properties",
            "get_active_part_info",
            "list_edges",
            "list_faces",
            "describe_feature",
            "capture_views",
            // Wave B — document lifecycle:
            "new_part",
            "new_assembly",
            "open_document",
            "save_active_document",
            "save_as",
            "close_active_document",
            "undo",
            "rollback_to_feature",
            "rollback_to_end",
            // Wave C (1) — sketch + base feature:
            "create_sketch",
            "create_rectangle",
            "create_circle",
            "extrude_sketch",
            // Wave C (2) — more sketch primitives + sketch editing:
            "create_line",
            "create_arc",
            "create_slot",
            "edit_sketch",
            "set_sketch_exact_mode",
            // Wave C (3) — reference axis + revolve features:
            "create_reference_axis",
            "revolve_sketch",
            "revolve_cut",
            // Wave C (4) — sketch constraints (dimension / relation / fillet / chamfer):
            "add_sketch_dimension",
            "add_sketch_relation",
            "add_sketch_fillet",
            "add_sketch_chamfer",
            // Wave C (5) — sketch setup (reference plane + sketch-on-face):
            "create_reference_plane",
            "create_sketch_on_face",
            // Wave C (6) — the cut that closes Wave C:
            "extrude_cut",
            // Wave D (1) — edge features (chamfer + fillet):
            "chamfer",
            "fillet",
            // Wave D (2) — sweep features (boss + cut along a path):
            "sweep_sketch",
            "sweep_cut",
            // Wave D (3) — shell (hollow out, remove faces):
            "shell_part",
            // Wave D (4) — hole wizard (ISO tap / counterbore):
            "hole_wizard",
            // Wave E (1) — feature patterns (linear / circular / mirror):
            "linear_pattern",
            "circular_pattern",
            "mirror_feature",
            // Wave E (2) — document metadata (configurations + material):
            "create_configuration",
            "activate_configuration",
            "delete_configuration",
            "set_material",
            // Wave E (3) — global variables (equation table):
            "add_global_variable",
            "set_global_variable",
            // Wave F (1) — assembly foundation (read + insert):
            "get_active_assembly_info",
            "insert_component",
            // Wave F (2) — mates (AddMate3 by entity name):
            "add_concentric_mate",
            "add_coincident_mate",
            "add_distance_mate",
            "add_angle_mate",
            // Wave F (3) — face-position mating + component stacking:
            "add_mate_by_face_position",
            "stack_components",
            // Wave F (4) — component suppression (across configurations):
            "set_component_suppression",
            "set_components_suppression",
            // Wave F (5) — mate suppression + dimension edit (completes the port):
            "set_mate_suppression",
            "modify_dimension",
            // Wave F (6) — component posing (drag-equivalent, branch-safe mating):
            "move_component",
            // Performance / batching (Phase 2) — one main-thread drain, one
            // rebuild. Advertising these flips addin_client's routing gate so
            // batches run in-process instead of falling back to the COM driver.
            "begin_batch",
            "end_batch",
            "execute_batch",
        };

        public object Execute(string tool, JObject a)
        {
            switch (tool)
            {
                case "ping": return Ping();
                case "capabilities": return Capabilities();

                // --- Wave A: read/introspection ---
                case "get_bounding_box": return BoundingBox();
                case "get_mass_properties": return MassProperties();
                case "get_active_part_info": return ActivePartInfo();
                case "list_edges": return ListEdges(a);
                case "list_faces": return ListFaces(a);
                case "describe_feature": return DescribeFeature(a);
                case "capture_views": return CaptureViews(a);

                // --- Wave B: document lifecycle ---
                case "new_part": return NewPartDoc();
                case "new_assembly": return NewAssemblyDoc();
                case "open_document": return OpenDocument(a);
                case "save_active_document": return SaveActiveDocument();
                case "save_as": return SaveAsDoc(a);
                case "close_active_document": return CloseActiveDocument(a);
                case "undo": return Undo();
                case "rollback_to_feature": return RollbackToFeature(a);
                case "rollback_to_end": return RollbackToEnd();

                // --- Wave C: sketch + base feature ---
                case "create_sketch": return CreateSketch(a);
                case "create_rectangle": return CreateRectangle(a);
                case "create_circle": return CreateCircle(a);
                case "extrude_sketch": return ExtrudeSketch(a);
                case "create_line": return CreateLine(a);
                case "create_arc": return CreateArc(a);
                case "create_slot": return CreateSlot(a);
                case "edit_sketch": return EditSketch(a);
                case "set_sketch_exact_mode": return SetSketchExactMode(a);
                case "create_reference_axis": return CreateReferenceAxis(a);
                case "revolve_sketch": return RevolveSketch(a);
                case "revolve_cut": return RevolveCut(a);
                case "add_sketch_dimension": return AddSketchDimension(a);
                case "add_sketch_relation": return AddSketchRelation(a);
                case "add_sketch_fillet": return AddSketchFillet(a);
                case "add_sketch_chamfer": return AddSketchChamfer(a);
                case "create_reference_plane": return CreateReferencePlane(a);
                case "create_sketch_on_face": return CreateSketchOnFace(a);
                case "extrude_cut": return ExtrudeCut(a);

                // --- Wave D: edge features ---
                case "chamfer": return Chamfer(a);
                case "fillet": return Fillet(a);
                case "sweep_sketch": return SweepSketch(a);
                case "sweep_cut": return SweepCut(a);
                case "shell_part": return ShellPart(a);
                case "hole_wizard": return HoleWizard(a);
                case "linear_pattern": return LinearPattern(a);
                case "circular_pattern": return CircularPattern(a);
                case "mirror_feature": return MirrorFeature(a);
                case "create_configuration": return CreateConfiguration(a);
                case "activate_configuration": return ActivateConfiguration(a);
                case "delete_configuration": return DeleteConfiguration(a);
                case "set_material": return SetMaterial(a);
                case "add_global_variable": return AddGlobalVariable(a);
                case "set_global_variable": return SetGlobalVariable(a);
                case "get_active_assembly_info": return ActiveAssemblyInfo();
                case "insert_component": return InsertComponent(a);
                case "add_concentric_mate": return AddConcentricMate(a);
                case "add_coincident_mate": return AddCoincidentMate(a);
                case "add_distance_mate": return AddDistanceMate(a);
                case "add_angle_mate": return AddAngleMate(a);
                case "add_mate_by_face_position": return AddMateByFacePosition(a);
                case "stack_components": return StackComponents(a);
                case "set_component_suppression": return SetComponentSuppression(a);
                case "set_components_suppression": return SetComponentsSuppression(a);
                case "set_mate_suppression": return SetMateSuppression(a);
                case "modify_dimension": return ModifyDimension(a);
                case "move_component": return MoveComponent(a);

                // Performance / batching (Phase 1-2):
                case "begin_batch": return BeginBatch();
                case "end_batch": return EndBatch(a);
                case "execute_batch": return ExecuteBatch(a);

                default:
                    throw SwOpError.BadInput(
                        "Add-in does not implement tool '" + tool + "' (yet).");
            }
        }

        // ---- handshake / health ----------------------------------------------

        private object Ping()
        {
            return new Dictionary<string, object>
            {
                ["pong"] = true,
                ["sw"] = SwYear(),
                ["revision"] = SafeRevision(),
            };
        }

        private object Capabilities()
        {
            return new Dictionary<string, object>
            {
                ["tools"] = Implemented,
                ["sw"] = SwYear(),
                ["revision"] = SafeRevision(),
            };
        }

        // ---- Wave A: read/introspection --------------------------------------

        /// <summary>Overall axis-aligned bounding box of the active part, in mm.
        /// Mirrors WinComSolidWorksClient.get_bounding_box: unions IBody2.GetBodyBox
        /// (meters) over every solid body, then converts to mm.</summary>
        private object BoundingBox()
        {
            IModelDoc2 model = ActivePartOrAssembly();
            double xMin, yMin, zMin, xMax, yMax, zMax;
            xMin = yMin = zMin = double.PositiveInfinity;
            xMax = yMax = zMax = double.NegativeInfinity;
            int bodyCount = 0, boxed = 0;

            // Assembly path: IterSolidBodies is part-only (IPartDoc.GetBodies2), so
            // union each resolved component's assembly-space box instead
            // (IComponent2.GetBox already applies the component transform).
            if (model.GetType() == (int)swDocumentTypes_e.swDocASSEMBLY)
            {
                IAssemblyDoc asm = model as IAssemblyDoc;
                object rawComps = null;
                try { rawComps = asm?.GetComponents(false); } catch { }
                foreach (object o in (rawComps as object[]) ?? new object[0])
                {
                    IComponent2 comp = o as IComponent2;
                    if (comp == null) continue;
                    try { if (comp.GetSuppression() == 0) continue; } catch { }
                    bodyCount++;
                    double[] box;
                    try { box = comp.GetBox(false, false) as double[]; }
                    catch { continue; }
                    if (box == null || box.Length < 6) continue;
                    boxed++;
                    xMin = Math.Min(xMin, box[0]); yMin = Math.Min(yMin, box[1]); zMin = Math.Min(zMin, box[2]);
                    xMax = Math.Max(xMax, box[3]); yMax = Math.Max(yMax, box[4]); zMax = Math.Max(zMax, box[5]);
                }
                if (bodyCount == 0)
                    throw SwOpError.Failed(
                        "Active assembly has no resolved components; nothing to bound.");
                if (boxed == 0)
                    throw SwOpError.Failed(
                        $"Assembly has {bodyCount} component(s) but GetBox returned no valid box for any of them.");
                double[] aMinMm = { MmFromM(xMin), MmFromM(yMin), MmFromM(zMin) };
                double[] aMaxMm = { MmFromM(xMax), MmFromM(yMax), MmFromM(zMax) };
                return new Dictionary<string, object>
                {
                    ["min_mm"] = aMinMm,
                    ["max_mm"] = aMaxMm,
                    ["size_mm"] = new[] { aMaxMm[0] - aMinMm[0], aMaxMm[1] - aMinMm[1], aMaxMm[2] - aMinMm[2] },
                    ["center_mm"] = new[] { (aMinMm[0] + aMaxMm[0]) / 2.0, (aMinMm[1] + aMaxMm[1]) / 2.0, (aMinMm[2] + aMaxMm[2]) / 2.0 },
                };
            }

            foreach (var kv in IterSolidBodies(model))
            {
                bodyCount++;
                object raw;
                try { raw = kv.Value.GetBodyBox(); }
                catch (Exception e)
                {
                    throw SwOpError.Failed(
                        $"GetBodyBox failed for body '{kv.Key}': {e.Message}.");
                }
                double[] box = raw as double[];
                box = ExactBodyBox(kv.Value) ?? box;
                if (box == null || box.Length < 6) continue;
                boxed++;
                xMin = Math.Min(xMin, box[0]); yMin = Math.Min(yMin, box[1]); zMin = Math.Min(zMin, box[2]);
                xMax = Math.Max(xMax, box[3]); yMax = Math.Max(yMax, box[4]); zMax = Math.Max(zMax, box[5]);
            }

            if (bodyCount == 0)
                throw SwOpError.Failed(
                    "Active part has no solid bodies; nothing to bound.");
            if (boxed == 0)
                throw SwOpError.Failed(
                    $"Part has {bodyCount} body(ies) but GetBodyBox returned no valid box for any of them.");

            double[] minMm = { MmFromM(xMin), MmFromM(yMin), MmFromM(zMin) };
            double[] maxMm = { MmFromM(xMax), MmFromM(yMax), MmFromM(zMax) };
            double[] sizeMm = { maxMm[0] - minMm[0], maxMm[1] - minMm[1], maxMm[2] - minMm[2] };
            double[] centerMm = { (minMm[0] + maxMm[0]) / 2.0, (minMm[1] + maxMm[1]) / 2.0, (minMm[2] + maxMm[2]) / 2.0 };
            return new Dictionary<string, object>
            {
                ["min_mm"] = minMm,
                ["max_mm"] = maxMm,
                ["size_mm"] = sizeMm,
                ["center_mm"] = centerMm,
            };
        }

        /// <summary>[x0, y0, z0, x1, y1, z1] in meters from the body's extreme points, or null.
        /// GetBodyBox is only approximate: it can reach past the body. Mirrors
        /// WinCom._exact_body_box.</summary>
        private static double[] ExactBodyBox(IBody2 body)
        {
            var box = new double[6];
            try
            {
                for (int i = 0; i < 3; i++)
                    foreach (int sign in new[] { -1, 1 })
                    {
                        var d = new double[3];
                        d[i] = sign;
                        if (!body.GetExtremePoint(d[0], d[1], d[2], out double x, out double y, out double z))
                            return null;
                        box[sign < 0 ? i : i + 3] = i == 0 ? x : i == 1 ? y : z;
                    }
                return box;
            }
            catch { return null; }  // the approximate box is still there
        }

        /// <summary>Mass / volume / surface area / COG / density / principal moments
        /// of the active part. Mirrors WinComSolidWorksClient.get_mass_properties
        /// (IModelDocExtension.CreateMassProperty2), converting SI to mm-native units.</summary>
        private object MassProperties()
        {
            IModelDoc2 model = ActivePartOrAssembly();
            ModelDocExtension ext = model.Extension;
            object raw = ext.CreateMassProperty2();
            if (raw == null)
                throw SwOpError.Failed(
                    "CreateMassProperty2 returned null — the document may have no solid bodies.");
            IMassProperty2 mp = raw as IMassProperty2;
            if (mp == null)
                throw SwOpError.Failed(
                    "Could not obtain IMassProperty2 for the document.");

            double massKg = mp.Mass;
            double volumeM3 = mp.Volume;
            double areaM2 = mp.SurfaceArea;
            double density = mp.Density;          // SW canonical kg/m^3, echoed as-is
            double[] cogM = AsDoubles(mp.CenterOfMass, 3);
            double[] moiKgM2 = AsDoubles(mp.PrincipalMomentsOfInertia, 3);

            var result = new Dictionary<string, object>
            {
                ["mass_g"] = massKg * 1000.0,
                ["volume_mm3"] = volumeM3 * 1.0e9,
                ["surface_area_mm2"] = areaM2 * 1.0e6,
                ["center_of_mass_mm"] = new[] { MmFromM(cogM[0]), MmFromM(cogM[1]), MmFromM(cogM[2]) },
                ["density_kg_per_m3"] = density,
                ["principal_moments_g_mm2"] = new[] { moiKgM2[0] * 1.0e9, moiKgM2[1] * 1.0e9, moiKgM2[2] * 1.0e9 },
            };
            // Cheap read-only check: a sketch in edit mode makes the read unreliable
            // (same keys/text as solidworks.py::_MASS_SKETCH_OPEN).
            if (TryActiveSketchName(model.SketchManager) != null)
            {
                result["sketch_open"] = true;
                result["warning"] = MassSketchOpenWarning;
            }
            return result;
        }

        private const string MassSketchOpenWarning =
            "A sketch is open for editing: mass may be unreliable; exit it and re-read.";

        /// <summary>Name / modified flag / features (name,type,dimensions) / solid-body
        /// names of the active part. Mirrors WinComSolidWorksClient.get_active_part_info,
        /// including its Parameter("Dn@feature") dimension-probe (so the dimension keys
        /// and values match the COM driver exactly — NOT a richer display-dim
        /// enumeration, which would diverge from the established contract).</summary>
        private object ActivePartInfo()
        {
            IModelDoc2 model = ActivePart();
            string title = PartTitle(model);
            bool isModified = model.GetSaveFlag();

            var features = new List<object>();
            foreach (IFeature feat in IterFeatures(model))
            {
                Dictionary<string, object> f = FeatureFromCom(model, feat);
                if (f == null) continue;
                var dims = (Dictionary<string, double>)f["dimensions"];
                string ftype = (string)f["type"];
                // Include features that EITHER have readable dimensions OR a
                // recognized type (mirrors the WinCom filter).
                if (dims.Count > 0 || KnownTypes.Contains(ftype))
                    features.Add(f);
            }

            return new Dictionary<string, object>
            {
                ["name"] = title,
                ["is_modified"] = isModified,
                ["features"] = features,
                ["bodies"] = ListBodyNames(model),
            };
        }

        private static string PartTitle(IModelDoc2 model)
        {
            string title = (model.GetTitle() ?? "").TrimEnd();
            if (title.EndsWith("*")) title = title.Substring(0, title.Length - 1).TrimEnd();
            return title;
        }

        private static IEnumerable<IFeature> IterFeatures(IModelDoc2 model)
        {
            IFeatureManager fm = model.FeatureManager;
            if (fm == null) yield break;
            object raw = fm.GetFeatures(false);
            object[] feats = raw as object[];
            if (feats == null) yield break;
            foreach (object o in feats)
            {
                IFeature f = o as IFeature;
                if (f != null) yield return f;
            }
        }

        /// <summary>Locale-safe normalized feature type. SW 2026 returns "ICE" from
        /// GetTypeName2 for BOTH boss- and cut-extrudes created via FeatureExtrusion3
        /// (only the base extrude says "Extrusion"); the v1 GetTypeName still
        /// discriminates ("Boss" / "Cut"). Mapping ICE straight to cut_extrude
        /// mislabeled every API-built boss and poisoned the verifier heuristics.</summary>
        private static string NormalizeFeatureType(IFeature feat, string typeStr)
        {
            if (typeStr == "ICE")
            {
                try
                {
                    string v1 = feat.GetTypeName();
                    if (v1 == "Cut") return "cut_extrude";
                    if (v1 == "Boss" || v1 == "Extrusion") return "boss_extrude";
                }
                catch { }
                return "cut_extrude"; // pre-fix behavior as the last resort
            }
            return TypeMap.TryGetValue(typeStr ?? "", out string nt)
                ? nt : (typeStr ?? "").ToLowerInvariant();
        }

        private Dictionary<string, object> FeatureFromCom(IModelDoc2 model, IFeature feat)
        {
            string typeStr, name;
            try { typeStr = feat.GetTypeName2(); name = feat.Name; }
            catch { return null; }
            string normType = NormalizeFeatureType(feat, typeStr);
            return new Dictionary<string, object>
            {
                ["name"] = name,
                ["type"] = normType,
                ["dimensions"] = ReadDimensions(model, name, typeStr),
            };
        }

        /// <summary>Phase C: read a built feature's definition (through-vs-blind +
        /// depth) — the rich path the COM driver can't reach. Early binding gives
        /// IExtrudeFeatureData2 directly (no GetDefinition DISPID gamble). hole_wizard
        /// depth degrades to dims for now; full IWizardHoleFeatureData2 counterbore
        /// decomposition is a follow-up. Mirrors WinCom/mock describe_feature shape.</summary>
        private object DescribeFeature(JObject a)
        {
            string featureName = (string)a["feature_name"];
            if (string.IsNullOrEmpty(featureName))
                throw SwOpError.BadInput("feature_name is required");
            IModelDoc2 model = ActivePart();

            IFeature target = null;
            string typeStr = null;
            foreach (IFeature f in IterFeatures(model))
            {
                try
                {
                    if (f.Name == featureName) { target = f; typeStr = f.GetTypeName2(); break; }
                }
                catch { }
            }
            if (target == null)
                return new Dictionary<string, object>
                {
                    ["name"] = featureName, ["type"] = null, ["found"] = false,
                    ["through"] = null, ["depth_mm"] = null, ["internal"] = null,
                    ["source"] = "addin",
                };

            string normType = NormalizeFeatureType(target, typeStr);

            // Degrade defaults from dims (same logic as the Python _describe_from_feature_dims).
            var dims = ReadDimensions(model, featureName, typeStr);
            object through = null;
            object depthMm = null;
            object internalFlag = null;
            if (normType == "hole_wizard")
            {
                internalFlag = true;
                if (dims.TryGetValue("D2", out double d2))
                {
                    if (d2 == 0.0) through = true;
                    else { through = false; depthMm = d2; }
                }
            }
            else if (normType == "cut_extrude")
            {
                if (dims.TryGetValue("D1", out double d1)) depthMm = d1;
                // Enrich via the feature definition — the COM-unreachable read.
                try
                {
                    var def = target.GetDefinition() as IExtrudeFeatureData2;
                    if (def != null)
                    {
                        // Treat ANY through-all end condition as a through cut. A cut
                        // built with end_condition="through_all_both" reports
                        // swEndCondThroughAllBoth (=9) on the forward direction; the old
                        // exact equality against swEndCondThroughAll (=1) wrongly read
                        // that as blind and failed verify on a genuine through hole.
                        int ecFwd = def.GetEndCondition(true);  // forward direction
                        bool isThrough = ecFwd == SwEndCondThroughAll
                                      || ecFwd == SwEndCondThroughAllBoth;
                        // Defensive: a cut set through-all only on the reverse direction
                        // is still a through cut. Guard the second read so a binding that
                        // rejects it can't regress the forward verdict.
                        try
                        {
                            int ecRev = def.GetEndCondition(false);  // reverse direction
                            isThrough = isThrough
                                     || ecRev == SwEndCondThroughAll
                                     || ecRev == SwEndCondThroughAllBoth;
                        }
                        catch { /* keep the forward verdict */ }
                        through = isThrough;
                        double dM = def.GetDepth(true);
                        if (dM > 0) depthMm = dM / MetersPerMm;
                    }
                }
                catch { /* degrade to the dims-derived depth above */ }
            }

            return new Dictionary<string, object>
            {
                ["name"] = featureName,
                ["type"] = normType,
                ["found"] = true,
                ["through"] = through,
                ["depth_mm"] = depthMm,
                ["internal"] = internalFlag,
                ["source"] = "addin",
            };
        }

        private static Dictionary<string, double> ReadDimensions(IModelDoc2 model, string featureName, string typeStr)
        {
            var dims = new Dictionary<string, double>();
            if (typeStr == null || !DimCandidates.TryGetValue(typeStr, out string[] candidates))
                return dims;
            foreach (string cand in candidates)
            {
                IDimension param;
                try { param = model.Parameter(cand + "@" + featureName) as IDimension; }
                catch { continue; }
                if (param == null) continue;
                try { dims[cand] = DimensionToProtocol(param.GetSystemValue2(""), typeStr, cand); }
                catch { /* skip unreadable candidate */ }
            }
            return dims;
        }

        private static double DimensionToProtocol(double native, string typeStr, string dimName)
        {
            // SW stores lengths in meters, angles in radians; Protocol is mm / degrees.
            if (AngleDimParams.Contains(typeStr + "|" + dimName))
                return native * (180.0 / Math.PI);
            return native / MetersPerMm;
        }

        private static List<string> ListBodyNames(IModelDoc2 model)
        {
            var names = new List<string>();
            foreach (var kv in IterSolidBodies(model)) names.Add(kv.Key);
            return names;
        }

        /// <summary>Midpoint (ON the edge, half way along its curve parameter) and length
        /// along the curve, in mm. The single source for list_edges' midpoints and for
        /// FindEdgeByPoint, so the two round-trip. Mirrors
        /// WinCom._edge_midpoint_and_length_mm. False = not readable.</summary>
        private static bool TryEdgeMidpoint(
            IEdge edge, out double[] midMm, out double lengthMm, out bool closed)
        {
            midMm = null; lengthMm = 0.0; closed = false;
            try
            {
                // [start xyz, end xyz, start parameter, end parameter, ...] in meters
                double[] p = edge.GetCurveParams2() as double[];
                double[] m = edge.Evaluate((p[6] + p[7]) / 2.0) as double[];
                lengthMm = MmFromM(Math.Abs(((ICurve)edge.GetCurve()).GetLength3(p[6], p[7])));
                closed = Math.Sqrt(Math.Pow(p[0] - p[3], 2) + Math.Pow(p[1] - p[4], 2)
                                   + Math.Pow(p[2] - p[5], 2)) < 1e-9;
                midMm = new[] { MmFromM(m[0]), MmFromM(m[1]), MmFromM(m[2]) };
                return true;
            }
            catch { return false; }
        }

        /// <summary>Enumerate edges of one or all solid bodies. Mirrors
        /// WinComSolidWorksClient.list_edges — type (line/circle/other), midpoint+length
        /// (midpoint null for full circles), and circle center/radius/axis (null for non-circles).
        /// Early binding replaces the DISPID/InvokeTypes gymnastics of the COM path.</summary>
        private object ListEdges(JObject a)
        {
            IModelDoc2 model = ActivePart();
            var targets = ResolveBodies(model, (string)a["body_name"]);
            var result = new List<object>();
            foreach (var kv in targets)
            {
                object edgesRaw;
                try { edgesRaw = kv.Value.GetEdges(); } catch { continue; }
                object[] edges = edgesRaw as object[];
                if (edges == null) continue;

                for (int i = 0; i < edges.Length; i++)
                {
                    IEdge edge = edges[i] as IEdge;
                    if (edge == null) continue;

                    string edgeType = "other";
                    object centerMm = null, radiusMm = null, axis = null;
                    try
                    {
                        ICurve curve = edge.GetCurve() as ICurve;
                        if (curve != null)
                        {
                            bool isLine = false;
                            try { isLine = curve.IsLine(); } catch { }
                            if (isLine) edgeType = "line";
                            if (edgeType == "other")
                            {
                                bool isCircle = false;
                                try { isCircle = curve.IsCircle(); } catch { }
                                if (isCircle) edgeType = "circle";
                            }
                            if (edgeType == "circle")
                            {
                                // CircleParams: [Cx,Cy,Cz, Ax,Ay,Az, R] in meters, unit axis.
                                double[] cp = curve.CircleParams as double[];
                                if (cp != null && cp.Length >= 7)
                                {
                                    centerMm = new[] { MmFromM(cp[0]), MmFromM(cp[1]), MmFromM(cp[2]) };
                                    axis = new[] { cp[3], cp[4], cp[5] };
                                    radiusMm = MmFromM(cp[6]);
                                }
                            }
                        }
                    }
                    catch { }

                    object midpointMm = null, lengthMm = null;
                    if (TryEdgeMidpoint(edge, out double[] mid, out double length, out bool closed))
                    {
                        // A full circle is addressed by its center.
                        midpointMm = closed && centerMm != null ? null : mid;
                        lengthMm = length;
                    }

                    result.Add(new Dictionary<string, object>
                    {
                        ["index"] = i,
                        ["body_name"] = kv.Key,
                        ["type"] = edgeType,
                        ["midpoint_mm"] = midpointMm,
                        ["length_mm"] = lengthMm,
                        ["center_mm"] = centerMm,
                        ["radius_mm"] = radiusMm,
                        ["axis"] = axis,
                    });
                }
            }
            return result;
        }

        /// <summary>Enumerate faces of one or all solid bodies. Mirrors
        /// WinComSolidWorksClient.list_faces — type (planar/cylindrical/conical/
        /// spherical/other), centroid (GetBox midpoint), area, and normal (planar only).</summary>
        private object ListFaces(JObject a)
        {
            IModelDoc2 model = ActivePart();
            var targets = ResolveBodies(model, (string)a["body_name"]);
            var result = new List<object>();
            foreach (var kv in targets)
            {
                object facesRaw;
                try { facesRaw = kv.Value.GetFaces(); } catch { continue; }
                object[] faces = facesRaw as object[];
                if (faces == null) continue;

                for (int i = 0; i < faces.Length; i++)
                {
                    IFace2 face = faces[i] as IFace2;
                    if (face == null) continue;

                    object centroidMm = null;
                    object boxMm = null;
                    try
                    {
                        double[] box = face.GetBox() as double[];
                        if (box != null && box.Length >= 6)
                        {
                            centroidMm = new[]
                            {
                                MmFromM((box[0] + box[3]) / 2.0),
                                MmFromM((box[1] + box[4]) / 2.0),
                                MmFromM((box[2] + box[5]) / 2.0),
                            };
                            // Full axis-aligned face box [xmin,ymin,zmin,xmax,ymax,
                            // zmax] in mm. enumerate_bores / through_from_faces need
                            // it to read bore through-vs-blind + split from geometry;
                            // emitting it (not just the centroid) revives that path.
                            boxMm = new[]
                            {
                                MmFromM(box[0]), MmFromM(box[1]), MmFromM(box[2]),
                                MmFromM(box[3]), MmFromM(box[4]), MmFromM(box[5]),
                            };
                        }
                    }
                    catch { }

                    string faceType = "other";
                    ISurface surf = null;
                    try
                    {
                        surf = face.GetSurface() as ISurface;
                        if (surf != null)
                        {
                            if (TrySurf(surf, 0)) faceType = "planar";
                            else if (TrySurf(surf, 1)) faceType = "cylindrical";
                            else if (TrySurf(surf, 2)) faceType = "conical";
                            else if (TrySurf(surf, 3)) faceType = "spherical";
                        }
                    }
                    catch { }

                    object areaMm2 = null;
                    try { areaMm2 = face.GetArea() / (MetersPerMm * MetersPerMm); } catch { }

                    object normal = null;
                    if (faceType == "planar")
                    {
                        try
                        {
                            double[] n = face.Normal as double[];
                            if (n != null && n.Length >= 3)
                                normal = new[] { n[0], n[1], n[2] };
                        }
                        catch { }
                    }

                    // Phase B: cylinder radius + axis — the geometry-side bore Ø used
                    // by internal-feature verification. ISurface.CylinderParams returns
                    // [Ox,Oy,Oz, Ax,Ay,Az, R] in meters (axis unit). Early-bound here,
                    // so no DISPID dance (mirrors WinCom._read_cylinder_params_mm).
                    object radiusMm = null;
                    object axis = null;
                    object axisPointMm = null;
                    object sweepDeg = null;
                    object axialMm = null;
                    object concave = null;
                    if (faceType == "cylindrical" && surf != null)
                    {
                        try
                        {
                            double[] cp = surf.CylinderParams as double[];
                            if (cp != null && cp.Length >= 7)
                            {
                                axis = new[] { cp[3], cp[4], cp[5] };
                                axisPointMm = new[] { MmFromM(cp[0]), MmFromM(cp[1]), MmFromM(cp[2]) };
                                radiusMm = MmFromM(cp[6]);
                            }
                        }
                        catch { }
                        try
                        {
                            // How far round the axis the face goes, and where it starts and ends
                            // along it from axis_point_mm. Exact: GetBox is a loose box.
                            double[] uv = (double[])face.GetUVBounds();
                            sweepDeg = (uv[1] - uv[0]) * 180.0 / Math.PI;
                            axialMm = new[] { MmFromM(uv[2]), MmFromM(uv[3]) };
                        }
                        catch { }
                    }
                    else if (faceType == "conical" && surf != null)
                    {
                        // Cone AXIS only: enumerate_bores unions coaxial chamfer
                        // cones into a bore's span so a chamfered through hole
                        // doesn't misreport blind. ConeParams = [O(3), A(3), R, a].
                        try
                        {
                            double[] kp = surf.ConeParams as double[];
                            if (kp != null && kp.Length >= 6)
                                axis = new[] { kp[3], kp[4], kp[5] };
                        }
                        catch { }
                    }
                    if ((faceType == "cylindrical" || faceType == "conical") && surf != null)
                    {
                        // Convexity: FaceInSurfaceSense=true means the face normal is
                        // reversed vs the (outward-pointing) surface normal — material
                        // lies OUTSIDE the surface, i.e. a BORE wall / internal chamfer.
                        // false = outer boss/step surface. The bore heuristics
                        // (enumerate_bores / diameter pools) skip convex faces, which
                        // kills the stepped-shaft "split bore" false alarm and the
                        // outer-Ø pollution of occluded-feature labels.
                        try { concave = face.FaceInSurfaceSense(); } catch { }
                    }

                    // Owning feature, bore walls only: ties each hole to the cut
                    // that made it (mirrors WinCom.list_faces). null = not readable.
                    object feature = null;
                    if (faceType == "cylindrical" && !false.Equals(concave))
                    {
                        try { feature = (face.GetFeature() as IFeature)?.Name; } catch { }
                    }

                    result.Add(new Dictionary<string, object>
                    {
                        ["index"] = i,
                        ["body_name"] = kv.Key,
                        ["type"] = faceType,
                        ["centroid_mm"] = centroidMm,
                        ["box_mm"] = boxMm,
                        ["area_mm2"] = areaMm2,
                        ["normal"] = normal,
                        ["radius_mm"] = radiusMm,
                        ["axis"] = axis,
                        ["axis_point_mm"] = axisPointMm,
                        ["sweep_deg"] = sweepDeg,
                        ["axial_mm"] = axialMm,
                        ["concave"] = concave,
                        ["feature"] = feature,
                    });
                }
            }
            return result;
        }

        /// <summary>Resolve the (name, IBody2) targets for list_edges/list_faces.
        /// null bodyName => all solid bodies; an unknown name is a ValueError
        /// (mirrors the WinCom contract).</summary>
        private static List<KeyValuePair<string, IBody2>> ResolveBodies(IModelDoc2 model, string bodyName)
        {
            var all = new List<KeyValuePair<string, IBody2>>(IterSolidBodies(model));
            if (bodyName == null) return all;
            var names = all.ConvertAll(kv => kv.Key);
            if (!names.Contains(bodyName))
                throw SwOpError.BadInput(
                    $"Unknown body '{bodyName}'. Available: [{string.Join(", ", names)}]");
            return all.FindAll(kv => kv.Key == bodyName);
        }

        /// <summary>Probe one ISurface type predicate (0=plane,1=cyl,2=cone,3=sphere),
        /// swallowing failures (type is informational; addressing is by centroid).</summary>
        private static bool TrySurf(ISurface surf, int which)
        {
            try
            {
                switch (which)
                {
                    case 0: return surf.IsPlane();
                    case 1: return surf.IsCylinder();
                    case 2: return surf.IsCone();
                    case 3: return surf.IsSphere();
                    default: return false;
                }
            }
            catch { return false; }
        }

        /// <summary>Render the active part to one PNG per requested view; returns the
        /// absolute file paths. Mirrors WinComSolidWorksClient.capture_views
        /// (ShowNamedView2 by id -> ViewZoomtofit2 -> SaveAs(.png)).
        ///
        /// In-process difference: this runs on the SW main thread, so the COM path's
        /// cross-process "PumpWaitingMessages + sleep" settle is replaced by
        /// Application.DoEvents pumping (a main-thread sleep would freeze the very
        /// repaint we are waiting for). SaveAs grabs the screen buffer, so the new
        /// orientation must be painted first.</summary>
        private object CaptureViews(JObject a)
        {
            IModelDoc2 model = ActivePartOrAssembly();
            List<string> views = ResolveViews(a["views"]);
            string outDir = ViewsDir();

            // Optional graphics section view so internal cuts (occluded in every
            // standard projection) become visible. Early binding marshals the typed
            // ISectionViewData arg cleanly (no DISPID gymnastics). UNVERIFIED until a
            // live add-in rebuild + run; on failure EnableSectionView raises pointing
            // to list_faces (the deterministic alternative).
            (string secPlane, double secOffMm, bool hasSection) = ParseSection(a["section"]);
            string secToken = null;
            if (hasSection) secToken = EnableSectionView(model, secPlane, secOffMm);
            try { return RenderViews(model, views, outDir); }
            finally { if (hasSection) DisableSectionView(model, secToken); }
        }

        private object RenderViews(IModelDoc2 model, List<string> views, string outDir)
        {
            var paths = new List<object>();
            foreach (string v in views)
            {
                int viewId = ViewIdMap[v];
                string pngPath = Path.Combine(outDir, v + ".png");

                // Orientation + framing are best-effort; a failure just captures the
                // current orientation (still a valid image).
                try { model.ShowNamedView2("", viewId); } catch { }
                try { model.ViewZoomtofit2(); } catch { }

                SettleRender();  // let SW repaint the new orientation before SaveAs

                bool ok;
                string reason = "";
                try
                {
                    ok = model.SaveAs(pngPath);
                    if (ok && !File.Exists(pngPath)) { ok = false; reason = "SaveAs returned true but no file written"; }
                    else if (!ok) reason = "SaveAs returned False / no file";
                }
                catch (Exception e) { ok = false; reason = e.Message; }

                if (!ok)
                    throw SwOpError.Failed(
                        $"Could not capture view '{v}' (SaveAs PNG failed: {reason}). " +
                        "Likely: SW popped the image-export options dialog, or the part isn't visible.");

                paths.Add(pngPath);
            }
            return paths;
        }

        // --- Section-view helpers (Fix: verify internal cuts) ----------------
        // Documented chain: IModelDoc2.ModelViewManager -> CreateSectionViewData()
        // -> CreateSectionView(svData) -> RemoveSectionView() (help.solidworks.com,
        // IModelViewManager). UNVERIFIED until a live add-in rebuild + run.
        private static (string, double, bool) ParseSection(JToken sec)
        {
            if (!(sec is JObject o)) return (null, 0.0, false);
            string plane = ((string)o["plane"] ?? "").Trim().ToLowerInvariant();
            if (Array.IndexOf(DefaultPlanes, plane) < 0)
                throw SwOpError.BadInput(
                    $"section.plane must be front/top/right; got '{plane}'.");
            double off = o["offset_mm"]?.Value<double>() ?? 0.0;
            return (plane, off, true);
        }

        private static SwOpError SectionUnavailable(string reason) =>
            SwOpError.Failed(
                reason + ". Use list_faces (radius + centroid) to verify internal cuts instead.");

        private string EnableSectionView(IModelDoc2 model, string plane, double offsetMm)
        {
            ModelDocExtension ext = model.Extension;
            try { model.ClearSelection2(true); } catch { }
            string tempPlane = null;
            // A nonzero offset needs its own reference plane (ISectionViewData has no
            // scalar-offset arg); offset 0 sections on the standard plane.
            if (Math.Abs(offsetMm) > 1e-9)
            {
                if (SelectPlaneByAnyName(model, plane) == null)
                    throw SectionUnavailable($"could not select base plane {plane}");
                // InsertRefPlane takes the distance as a MAGNITUDE (SW silently
                // abs()'s a signed value); the side is the OptionFlip constraint
                // bit (0x100) ORed with Distance (8). Same sign-decomposition as
                // the Python twin's create_reference_plane (2026-06 campaign fix).
                IFeature rp = (IFeature)model.FeatureManager.InsertRefPlane(
                    8 | (offsetMm < 0 ? 256 : 0),
                    Math.Abs(offsetMm) * MetersPerMm, 0, 0, 0, 0);
                if (rp == null)
                    throw SectionUnavailable("InsertRefPlane returned null");
                tempPlane = rp.Name;
                try { model.ClearSelection2(true); } catch { }
                if (!ext.SelectByID2(tempPlane, "PLANE", 0, 0, 0, false, 0, null, 0))
                    throw SectionUnavailable("could not select temp plane");
            }
            else if (SelectPlaneByAnyName(model, plane) == null)
                throw SectionUnavailable($"could not select plane {plane}");
            try
            {
                IModelViewManager mvm = model.ModelViewManager;
                ISectionViewData svd = mvm.CreateSectionViewData();
                try { svd.Redraw = false; } catch { }
                // CreateSectionViewData returns the ISectionViewData interface but
                // CreateSectionView's param is the SectionViewData coclass — cast.
                if (!mvm.CreateSectionView((SectionViewData)svd))
                {
                    if (tempPlane != null) DeleteTempPlane(model, tempPlane);
                    throw SectionUnavailable("CreateSectionView did not enable a section");
                }
            }
            catch (SwOpError) { throw; }
            catch (Exception e)
            {
                if (tempPlane != null) DeleteTempPlane(model, tempPlane);
                throw SectionUnavailable("section view unavailable: " + e.Message);
            }
            return tempPlane;
        }

        private void DisableSectionView(IModelDoc2 model, string token)
        {
            try { model.ModelViewManager.RemoveSectionView(); } catch { }
            if (token != null) DeleteTempPlane(model, token);
        }

        private void DeleteTempPlane(IModelDoc2 model, string name)
        {
            try
            {
                model.ClearSelection2(true);
                if (model.Extension.SelectByID2(name, "PLANE", 0, 0, 0, false, 0, null, 0))
                    model.Extension.DeleteSelection2(0);
            }
            catch { }
        }

        // capture_views: friendly view name -> swStandardViews_e id (mirrors _VIEW_ID_MAP).
        private static readonly Dictionary<string, int> ViewIdMap = new Dictionary<string, int>
        {
            ["iso"] = 7,
            ["isometric"] = 7,
            ["front"] = 1,
            ["top"] = 5,
            ["right"] = 4,
            ["trimet"] = 8,
            ["trimetric"] = 8,
        };

        private static readonly string[] DefaultViews = { "iso", "front", "top", "right" };

        private static List<string> ResolveViews(JToken viewsToken)
        {
            var resolved = new List<string>();
            if (viewsToken is JArray arr)
                foreach (JToken item in arr)
                {
                    string s = (string)item;
                    if (!string.IsNullOrEmpty(s)) resolved.Add(s);
                }
            if (resolved.Count == 0) resolved = new List<string>(DefaultViews);

            foreach (string v in resolved)
                if (!ViewIdMap.ContainsKey(v))
                {
                    var valid = new List<string>(ViewIdMap.Keys);
                    valid.Sort();
                    throw SwOpError.BadInput(
                        $"Unknown view '{v}'; valid: [{string.Join(", ", valid)}].");
                }
            return resolved;
        }

        private static string ViewsDir()
        {
            string dir = Path.Combine(
                Path.GetTempPath(),
                "solidworks_harness_views_addin_" + Process.GetCurrentProcess().Id);
            Directory.CreateDirectory(dir);
            return dir;
        }

        private const int ViewSettleMs = 450;

        /// <summary>Pump the message loop (so SW repaints the new orientation) for a
        /// short settle window, yielding briefly so the render thread can finish.
        /// Reentrancy into the IPC drain is blocked by Dispatcher's guard.</summary>
        private static void SettleRender()
        {
            var sw = Stopwatch.StartNew();
            while (sw.ElapsedMilliseconds < ViewSettleMs)
            {
                System.Windows.Forms.Application.DoEvents();
                Thread.Sleep(10);
            }
        }

        // ---- Wave B: document lifecycle --------------------------------------

        private object NewPartDoc()
        {
            IModelDoc2 model = CreateNewDocument((int)swUserPreferenceStringValue_e.swDefaultTemplatePart, isPart: true);
            return new Dictionary<string, object> { ["name"] = PartTitle(model), ["type"] = "part", ["created"] = true };
        }

        private object NewAssemblyDoc()
        {
            IModelDoc2 model = CreateNewDocument((int)swUserPreferenceStringValue_e.swDefaultTemplateAssembly, isPart: false);
            return new Dictionary<string, object> { ["name"] = PartTitle(model), ["type"] = "assembly", ["created"] = true };
        }

        /// <summary>Open+activate a new doc via NewDocument(default template), falling
        /// back to the parameterless legacy NewPart/NewAssembly when no default
        /// template is configured (mirrors WinCom._new_document).</summary>
        private IModelDoc2 CreateNewDocument(int templatePref, bool isPart)
        {
            string tmpl;
            try { tmpl = _sw.GetUserPreferenceStringValue(templatePref); } catch { tmpl = ""; }

            IModelDoc2 model = null;
            if (!string.IsNullOrEmpty(tmpl))
                try { model = _sw.NewDocument(tmpl, 0, 0.0, 0.0) as IModelDoc2; } catch { model = null; }

            if (model == null)
            {
                try { model = (isPart ? _sw.NewPart() : _sw.NewAssembly()) as IModelDoc2; }
                catch (Exception)
                {
                    throw SwOpError.Failed(
                        "Could not create the new document — configure a default template in SW (Tools > Options > File Locations).");
                }
            }
            if (model == null)
                throw SwOpError.Failed("SW returned no document for the new file.");
            return model;
        }

        private object OpenDocument(JObject a)
        {
            string path = a.Value<string>("path");
            if (string.IsNullOrWhiteSpace(path))
                throw SwOpError.BadInput("path must be a non-empty string");

            int swDocType;
            string typeStr;
            string lower = path.ToLowerInvariant();
            if (lower.EndsWith(".sldprt")) { swDocType = (int)swDocumentTypes_e.swDocPART; typeStr = "part"; }
            else if (lower.EndsWith(".sldasm")) { swDocType = (int)swDocumentTypes_e.swDocASSEMBLY; typeStr = "assembly"; }
            else if (lower.EndsWith(".slddrw")) { swDocType = (int)swDocumentTypes_e.swDocDRAWING; typeStr = "drawing"; }
            else
                throw SwOpError.Failed(
                    $"Unsupported extension in '{path}'. Use .SLDPRT, .SLDASM, or .SLDDRW.");

            if (!File.Exists(path))
                throw SwOpError.Failed($"File not found: '{path}'.");

            int errors = 0, warnings = 0;
            IModelDoc2 doc;
            try { doc = _sw.OpenDoc6(path, swDocType, (int)swOpenDocOptions_e.swOpenDocOptions_Silent, "", ref errors, ref warnings); }
            catch (Exception e) { throw SwOpError.Failed($"Could not open '{path}': {e.Message}"); }

            if (doc == null)
                throw SwOpError.Failed(
                    $"SW returned null when opening '{path}' (errors={errors}, warnings={warnings}).");

            // OpenDoc6 on an already-open file returns the existing doc WITHOUT
            // activating its window — later "active doc" tools then hit the wrong
            // document. Activate explicitly so open == active, always.
            string openedTitle = PartTitle(doc);
            try
            {
                IModelDoc2 cur = _sw.ActiveDoc as IModelDoc2;
                if (cur == null || PartTitle(cur) != openedTitle)
                {
                    int actErrs = 0;
                    _sw.ActivateDoc2(openedTitle, false, ref actErrs);
                }
            }
            catch { }

            IModelDoc2 active = _sw.ActiveDoc as IModelDoc2;
            string title = PartTitle(active ?? doc);
            return new Dictionary<string, object>
            {
                ["name"] = title,
                ["path"] = path,
                ["type"] = typeStr,
                ["opened"] = true,
                ["errors"] = errors,
                ["warnings"] = warnings,
            };
        }

        private object SaveActiveDocument()
        {
            IModelDoc2 model = ActiveDocAny();
            string title = PartTitle(model);
            string path = "";
            try { path = model.GetPathName() ?? ""; } catch { }
            if (string.IsNullOrEmpty(path))
                throw SwOpError.Failed(
                    $"Active document '{title}' has never been saved. Use File > Save As in SW to set a filename, then retry.");

            int errors = 0, warnings = 0;
            bool ok;
            try { ok = model.Save3((int)swSaveAsOptions_e.swSaveAsOptions_Silent, ref errors, ref warnings); }
            catch (Exception e) { throw SwOpError.Failed($"Could not save the document '{title}': {e.Message}"); }

            if (!ok && errors != 0)
                throw SwOpError.Failed(
                    $"Could not save the document '{title}' (errors_bitmask={errors}).");

            return new Dictionary<string, object>
            {
                ["name"] = title, ["path"] = path, ["saved"] = ok, ["errors"] = errors, ["warnings"] = warnings,
            };
        }

        private object SaveAsDoc(JObject a)
        {
            string path = a.Value<string>("path");
            if (string.IsNullOrWhiteSpace(path))
                throw SwOpError.BadInput("path must be a non-empty string");

            IModelDoc2 model = ActiveDocAny();
            string title = PartTitle(model);
            // A missing output folder is created (mirrors WinCom/mock _ensure_parent_dir)
            // so a fresh path doesn't cost a failed save + a retry. createdDirs = the
            // folders THIS call made (outermost first): reported, and removed again
            // if the save then fails.
            string parent = null;
            var createdDirs = new List<string>();
            try
            {
                parent = Path.GetDirectoryName(path);
                if (!string.IsNullOrEmpty(parent))
                {
                    for (string d = Path.GetFullPath(parent); !string.IsNullOrEmpty(d) && !Directory.Exists(d); d = Path.GetDirectoryName(d))
                        createdDirs.Insert(0, d);
                    Directory.CreateDirectory(parent);
                }
            }
            catch (Exception e)
            {
                RemoveCreatedDirs(createdDirs);
                throw SwOpError.Failed($"Could not create the destination folder '{parent ?? path}': {e.Message}");
            }
            bool ok;
            try { ok = model.SaveAs(path); }
            catch (Exception e)
            {
                RemoveCreatedDirs(createdDirs);
                throw SwOpError.Failed($"Could not save '{title}' to '{path}': {e.Message}");
            }

            if (!ok)
            {
                RemoveCreatedDirs(createdDirs);
                throw SwOpError.Failed(
                    $"Could not save '{title}' to '{path}'. Check: the extension matches the doc type (.SLDPRT/.SLDASM/.SLDDRW), the folder is writable, the file isn't open elsewhere.");
            }

            return new Dictionary<string, object>
            {
                // Re-read: saving under a new path renames the document.
                ["name"] = PartTitle(model), ["path"] = path, ["saved"] = true, ["errors"] = 0, ["warnings"] = 0,
                ["created_dirs"] = createdDirs,
            };
        }

        /// <summary>Undo SaveAsDoc's folder creation after a failed save: deepest
        /// first, empty folders only (Directory.Delete non-recursive throws otherwise).</summary>
        private static void RemoveCreatedDirs(List<string> createdDirs)
        {
            for (int i = createdDirs.Count - 1; i >= 0; i--)
            {
                try { Directory.Delete(createdDirs[i], false); }
                catch (Exception) { }
            }
        }

        private object CloseActiveDocument(JObject a)
        {
            bool force = a.Value<bool?>("force") ?? false;
            IModelDoc2 model = ActiveDocAny();
            string title = PartTitle(model);
            bool wasModified = model.GetSaveFlag();

            if (wasModified && !force)
                throw SwOpError.Failed(
                    $"Active document '{title}' has unsaved changes. Call save_active_document first or pass force=True to discard.");

            try
            {
                if (wasModified) _sw.QuitDoc(title);  // silent discard
                else _sw.CloseDoc(title);
            }
            catch (Exception e) { throw SwOpError.Failed($"Could not close '{title}': {e.Message}"); }

            return new Dictionary<string, object> { ["closed"] = true, ["name"] = title, ["was_modified"] = wasModified };
        }

        private object Undo()
        {
            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocPART, (int)swDocumentTypes_e.swDocASSEMBLY);
            // EditUndo2 is void, so `undone` compares SW's change counter.
            int before = model.GetUpdateStamp();
            try { model.EditUndo2(1); }
            catch (Exception e) { throw SwOpError.Failed($"Undo failed (EditUndo2): {e.Message}"); }
            return new Dictionary<string, object> { ["undone"] = model.GetUpdateStamp() != before, ["note"] = UndoNote };
        }

        private object RollbackToFeature(JObject a)
        {
            string featureName = a.Value<string>("feature_name");
            IModelDoc2 model = ActivePart();
            var feats = new List<IFeature>(IterFeatures(model));
            var names = feats.ConvertAll(SafeName);
            int index = names.IndexOf(featureName);
            if (index < 0)
                throw SwOpError.Failed(
                    $"Feature '{featureName}' not found. Features: [{string.Join(", ", names)}]");

            // Suspend the feature and everything after it (the rollback semantic).
            for (int i = index; i < feats.Count; i++) SetFeatureSuppression(feats[i], true);

            if (!FeatureIsSuppressed(feats[index]))
                throw SwOpError.Failed(
                    $"Could not suspend feature '{featureName}': SetSuppression2 did not mark it suppressed.");

            int suspended = 0;
            for (int i = index; i < feats.Count; i++) if (FeatureIsSuppressed(feats[i])) suspended++;

            return new Dictionary<string, object>
            {
                ["rolled_back_to"] = featureName,
                ["rollback_index"] = index,
                ["suspended_count"] = suspended,
                ["method"] = "suppression",
                ["ok"] = true,
            };
        }

        private object RollbackToEnd()
        {
            IModelDoc2 model = ActivePart();
            int restored = 0;
            foreach (IFeature f in IterFeatures(model))
                if (FeatureIsSuppressed(f) && SetFeatureSuppression(f, false)) restored++;

            int remaining = 0;
            foreach (IFeature f in IterFeatures(model))
                if (FeatureIsSuppressed(f)) remaining++;

            if (remaining > 0)
                throw SwOpError.Failed(
                    $"Could not restore {remaining} suppressed feature(s) (SetSuppression2 unsuppress failed).");

            return new Dictionary<string, object> { ["rolled_back_to"] = null, ["restored_count"] = restored, ["ok"] = true };
        }

        // ---- Performance / batching (Phase 1) --------------------------------

        /// <summary>Open a batch: suppress SW UI command processing, viewport
        /// redraws, and FeatureManager tree updates so a multi-op composite pays
        /// ONE rebuild+redraw at end_batch instead of one per op. Idempotent — a
        /// second begin_batch while one is open keeps the outer scope. Each lever
        /// is best-effort: one that won't toggle on this SW build is skipped, not
        /// fatal. ISldWorks.Visible is deliberately NOT touched — the resident
        /// copilot must stay visible to the designer (human-in-the-loop).</summary>
        private object BeginBatch()
        {
            OpenBatch();
            return new Dictionary<string, object>
            {
                ["batched"] = _batch != null && _batch.Levers.Count > 0,
                ["levers"] = _batch != null ? _batch.Levers.ToArray() : new string[0],
                ["depth"] = _batchDepth,
            };
        }

        /// <summary>Close the batch opened by begin_batch: on the OUTERMOST close,
        /// restore every suppressed lever and (by default) trigger ONE EditRebuild3
        /// so all buffered geometry computes and the viewport repaints. A nested
        /// close just decrements the ref-count. Safe to call with no batch open.</summary>
        private object EndBatch(JObject a)
        {
            bool rebuild = a.Value<bool?>("rebuild") ?? true;
            if (_batchDepth == 0)
                return new Dictionary<string, object>
                {
                    ["batched"] = false,
                    ["rebuilt"] = false,
                    ["was_open"] = false,
                };
            bool rebuilt = CloseBatch(rebuild);
            return new Dictionary<string, object>
            {
                ["batched"] = true,
                ["rebuilt"] = rebuilt,
                ["depth"] = _batchDepth,
                ["was_open"] = true,
            };
        }

        /// <summary>Ref-counted scope open: only the first (depth 0 -&gt; 1) actually
        /// constructs the BatchScope (turns suppression on). Nested opens just bump
        /// the count.</summary>
        private void OpenBatch()
        {
            _batchDepth++;
            if (_batchDepth == 1)
            {
                IModelDoc2 model = ActiveDocAny();
                _batch = new BatchScope(_sw, model);
            }
        }

        /// <summary>Ref-counted scope close: only the outermost (depth 1 -&gt; 0)
        /// disposes the scope (restore levers + one rebuild). Returns whether a
        /// rebuild ran (true only on the outermost close).</summary>
        private bool CloseBatch(bool rebuild)
        {
            if (_batchDepth == 0) return false;
            _batchDepth--;
            if (_batchDepth == 0 && _batch != null)
            {
                BatchScope scope = _batch;
                _batch = null;  // clear first so a throw in Dispose cannot wedge it
                return scope.Dispose(rebuild);
            }
            return false;
        }

        /// <summary>Holds the batch-suppression levers. Construction = suppression
        /// ON; <see cref="Dispose"/> = restore + optional single rebuild. Stores the
        /// PRIOR value of each lever and restores exactly that, so normal SW state
        /// is preserved. Every toggle is wrapped — a lever that throws on this SW
        /// build degrades to "no speedup", never a broken build.</summary>
        private sealed class BatchScope
        {
            private readonly ISldWorks _sw;
            private readonly IModelDoc2 _model;
            private readonly IModelView _view;
            private readonly bool? _prevCmd;
            private readonly bool? _prevGfx;
            private readonly bool? _prevTree;
            public readonly List<string> Levers = new List<string>();

            public BatchScope(ISldWorks sw, IModelDoc2 model)
            {
                _sw = sw;
                _model = model;
                try { _prevCmd = _sw.CommandInProgress; } catch { _prevCmd = null; }
                try { _sw.CommandInProgress = true; Levers.Add("CommandInProgress"); } catch { }

                try { _view = _model.ActiveView as IModelView; } catch { _view = null; }
                if (_view != null)
                {
                    try { _prevGfx = _view.EnableGraphicsUpdate; } catch { _prevGfx = null; }
                    try { _view.EnableGraphicsUpdate = false; Levers.Add("EnableGraphicsUpdate"); } catch { }
                }

                try
                {
                    IFeatureManager fm = _model.FeatureManager;
                    if (fm != null)
                    {
                        _prevTree = fm.EnableFeatureTree;
                        fm.EnableFeatureTree = false;
                        Levers.Add("EnableFeatureTree");
                    }
                }
                catch { _prevTree = null; }
            }

            /// <summary>Restore tree + graphics, run ONE rebuild (so all buffered
            /// geometry computes and the view repaints), then restore the command
            /// flag last. Returns whether the rebuild reported success.</summary>
            public bool Dispose(bool rebuild)
            {
                try
                {
                    IFeatureManager fm = _model.FeatureManager;
                    if (fm != null) { fm.EnableFeatureTree = _prevTree ?? true; }
                }
                catch { }
                if (_view != null)
                {
                    try { _view.EnableGraphicsUpdate = _prevGfx ?? true; } catch { }
                }
                bool rebuilt = false;
                if (rebuild)
                {
                    try { rebuilt = _model.EditRebuild3(); } catch { rebuilt = false; }
                }
                try { _sw.CommandInProgress = _prevCmd ?? false; } catch { }
                return rebuilt;
            }
        }

        // ---- Performance / batching (Phase 2): the op-list executor ----------

        /// <summary>Run an ordered op-list in ONE main-thread drain, bracketed by a
        /// BatchScope (graphics/tree/command suppression + a single end-of-batch
        /// rebuild). Each op dispatches through the SAME <see cref="Execute"/>
        /// switch, so the surface stays the whitelisted set — an unknown tool hits
        /// the default and aborts the batch. Semantics are ALL-OR-NOTHING: the first
        /// sub-op that throws aborts, the model is rolled back by DELETING exactly
        /// the features the batch created (identity-based, never touches pre-batch
        /// work), and the failed step index + error are reported in-band (the pipe
        /// envelope is still ok=true; inspect the returned dict's "ok"). A half-built
        /// part that LOOKS plausible is the worst outcome for the designer, so we never
        /// partial-commit.</summary>
        private object ExecuteBatch(JObject a)
        {
            JArray ops = a["ops"] as JArray;
            if (ops == null)
                throw SwOpError.BadInput(
                    "execute_batch requires 'ops': a list of {tool, args}.");
            bool rebuild = a.Value<bool?>("rebuild") ?? true;

            // Snapshot ALL pre-batch feature names (incl. nested sketches), so
            // rollback can delete exactly what the batch created and never touch a
            // pre-existing feature. Identity-based, not count-based: counts and undo
            // steps don't map 1:1 to features (a leftover empty sketch skews both).
            List<string> preList = SafeFeatureNameList();
            HashSet<string> preNames = preList == null ? null : new HashSet<string>(preList);

            // Ref-counted open: nests safely inside an outer begin_batch (then the
            // outer end_batch owns the single rebuild) or stands alone (we own it).
            OpenBatch();

            var results = new List<object>();
            int failedIndex = -1;
            string failedTool = null;
            SwOpError failedErr = null;

            // Only pay the per-op edge snapshot when a selector actually uses
            // scope:new/last_feature; otherwise it's pure overhead.
            bool trackScope = BatchNeedsScopeTracking(ops);
            HashSet<string> prevBefore = null;
            _scopeBaselineSigs = null;

            for (int i = 0; i < ops.Count; i++)
            {
                JObject op = ops[i] as JObject;
                string subTool = op?.Value<string>("tool");
                if (string.IsNullOrEmpty(subTool))
                {
                    failedIndex = i;
                    failedErr = SwOpError.BadInput($"ops[{i}] is missing 'tool'.");
                    break;
                }
                // Nesting batch/begin/end inside a batch is not allowed (would fight
                // the outer scope / recurse). Reject explicitly.
                if (subTool == "execute_batch" || subTool == "begin_batch" || subTool == "end_batch")
                {
                    failedIndex = i; failedTool = subTool;
                    failedErr = SwOpError.BadInput(
                        $"ops[{i}] '{subTool}' is not allowed inside a batch.");
                    break;
                }
                JObject subArgs = op.Value<JObject>("args") ?? new JObject();
                if (trackScope)
                {
                    // Snapshot edges BEFORE this op; expose the snapshot taken before
                    // the PREVIOUS op so this op's scope:new selector targets exactly
                    // what op (i-1) created. null for i=0 (no previous op).
                    HashSet<string> beforeThis = SnapshotEdgeSigs();
                    _scopeBaselineSigs = prevBefore;
                    prevBefore = beforeThis;
                }
                try
                {
                    object r = Execute(subTool, subArgs);
                    results.Add(new Dictionary<string, object>
                    {
                        ["index"] = i,
                        ["tool"] = subTool,
                        ["result"] = r,
                    });
                }
                catch (SwOpError ex) { failedIndex = i; failedTool = subTool; failedErr = ex; break; }
                catch (Exception ex)
                {
                    failedIndex = i; failedTool = subTool;
                    failedErr = SwOpError.Failed(
                        $"Error in ops[{i}] '{subTool}': {ex.Message}");
                    break;
                }
            }
            _scopeBaselineSigs = null;  // scope tracking is batch-local

            bool rolledBack = false;
            bool rebuilt;
            int rollbackRemoved = 0;
            List<string> rollbackLeftover = new List<string>();
            List<string> rollbackMissing = new List<string>();
            if (failedErr != null)
            {
                // Close our scope FIRST so the FeatureManager tree is live again and
                // the model is rebuilt — feature enumeration is stale while the tree
                // is suppressed (EnableFeatureTree=false). THEN delete exactly the
                // features the batch created (by name), back to the pre-batch state,
                // and judge the result from a fresh re-read, never the loop's say-so.
                rebuilt = CloseBatch(true);
                rollbackRemoved = RollbackByDeletingNewFeatures(preNames);
                rolledBack = JudgeRollback(preList, SafeFeatureNameList(),
                                           out rollbackLeftover, out rollbackMissing);
            }
            else
            {
                // Close the ref-counted scope. If a parent begin_batch owns it, this
                // just decrements and the parent end_batch rebuilds; standalone this
                // is the single end-of-batch rebuild.
                rebuilt = CloseBatch(rebuild);
            }

            if (failedErr != null)
            {
                // Same rollback shape as the Python backends (_batch_rollback_report):
                // features_remaining uses the receipt measure (get_active_part_info),
                // leftover_features only when the rollback is not verified complete,
                // missing_features only when pre-batch features are gone.
                // A failed extrude/cut's "sketch_state:" tail was read BEFORE the
                // rollback, which then deleted that sketch: re-read the state now and
                // put that in its place (solidworks.py::_stamp_sketch_after_rollback).
                string errMsg = failedErr.Message;
                bool haveSketchState = TrySketchStateAfterRollback(out bool skActive, out string skName);
                if (haveSketchState)
                {
                    string after = $"active={(skActive ? "true" : "false")} name={skName ?? "none"}";
                    int tail = errMsg?.IndexOf("sketch_state:", StringComparison.Ordinal) ?? -1;
                    if (tail >= 0)
                        errMsg = errMsg.Substring(0, tail) +
                            "The batch was rolled back, with any sketch it drew: correct it and send it " +
                            $"again. sketch_state now: {after}.";
                }
                var failure = new Dictionary<string, object>
                {
                    ["ok"] = false,
                    ["failed_index"] = failedIndex,
                    ["failed_tool"] = failedTool,
                    ["error"] = new Dictionary<string, object>
                    {
                        ["type"] = failedErr.Kind,
                        ["message"] = errMsg,
                    },
                    ["rolled_back"] = rolledBack,
                    ["rollback_removed"] = rollbackRemoved,
                    ["rollback_leftover"] = rollbackLeftover.ToArray(),
                    ["features_remaining"] = ReceiptFeatureCount(),
                    ["applied_before_failure"] = results,
                    ["rebuilt"] = rebuilt,
                };
                if (!rolledBack) failure["leftover_features"] = rollbackLeftover.ToArray();
                if (rollbackMissing.Count > 0) failure["missing_features"] = rollbackMissing.ToArray();
                // Omitted (never guessed) when the live read failed.
                if (haveSketchState)
                    failure["sketch_state_after_rollback"] = new Dictionary<string, object>
                    {
                        ["active"] = skActive,
                        ["name"] = skName,
                    };
                return failure;
            }

            return new Dictionary<string, object>
            {
                ["ok"] = true,
                ["count"] = results.Count,
                ["results"] = results,
                ["rebuilt"] = rebuilt,
            };
        }

        /// <summary>ALL feature names of the active doc in tree order (matches
        /// IterFeatures / GetFeatures(false), incl. nested sketches; an unreadable
        /// name is "?" so the count stays honest), or null if unreadable. The
        /// identity snapshot for all-or-nothing rollback — names are unique and
        /// stable, unlike counts; including nested names means rollback never
        /// mistakes a pre-existing feature's sketch for batch-created work. Same
        /// list as WinCom._safe_feature_names.</summary>
        private List<string> SafeFeatureNameList()
        {
            try
            {
                IModelDoc2 m = _sw.ActiveDoc as IModelDoc2;
                if (m == null) return null;
                var names = new List<string>();
                foreach (IFeature f in IterFeatures(m))
                {
                    if (f == null) continue;
                    try { names.Add(f.Name); } catch { names.Add("?"); }
                }
                // A part/assembly always lists Origin and the default planes, so an
                // empty enumeration (GetFeatures returned null) is a failed read.
                return names.Count == 0 ? null : names;
            }
            catch { return null; }
        }

        /// <summary>Truthful rollback verdict from a fresh re-read — the same rule
        /// as solidworks.py::_batch_rollback_report: rolled back only when both
        /// reads succeeded, nothing the batch created lingers (leftover), nothing
        /// that existed before is gone (missing) and the counts match. An
        /// unreadable tree is never counted as clean.</summary>
        private static bool JudgeRollback(List<string> pre, List<string> post,
                                          out List<string> leftover, out List<string> missing)
        {
            leftover = new List<string>();
            missing = new List<string>();
            if (pre == null || post == null) return false;
            var preSet = new HashSet<string>(pre);
            var postSet = new HashSet<string>(post);
            foreach (string n in post) if (!preSet.Contains(n)) leftover.Add(n);
            foreach (string n in pre) if (!postSet.Contains(n)) missing.Add(n);
            return leftover.Count == 0 && missing.Count == 0 && post.Count == pre.Count;
        }

        /// <summary>Feature count by the receipt measure (the get_active_part_info
        /// features list the agent's feature_count receipts use), or -1 if unreadable.</summary>
        private int ReceiptFeatureCount()
        {
            try
            {
                var info = ActivePartInfo() as Dictionary<string, object>;
                return (info?["features"] as List<object>)?.Count ?? -1;
            }
            catch { return -1; }
        }

        /// <summary>Feature names present now that were NOT in the pre-batch snapshot
        /// — i.e. exactly what the batch created (features + their sketches + any
        /// orphaned leftover). Empty also when the tree is unreadable: this only
        /// steers the delete loop; the verdict is JudgeRollback's.</summary>
        private List<string> ExtraFeatureNames(HashSet<string> preNames)
        {
            var extra = new List<string>();
            List<string> cur = SafeFeatureNameList();
            if (cur == null || preNames == null) return extra;
            foreach (string n in cur) if (!preNames.Contains(n)) extra.Add(n);
            return extra;
        }

        /// <summary>Roll back a failed batch by DELETING exactly the features it
        /// created (any name absent from the pre-batch snapshot), in bounded passes
        /// (deleting a parent can re-surface a child sketch, so re-scan). This never
        /// selects a pre-existing feature, so — unlike an open-ended EditUndo2 loop —
        /// it cannot over-revert into prior work, and it removes leftover empty
        /// sketches the undo stack won't clear. Returns how many features it
        /// selected for deletion; the caller re-reads the tree (JudgeRollback) for
        /// the verdict.</summary>
        private int RollbackByDeletingNewFeatures(HashSet<string> preNames)
        {
            int removed = 0;
            if (preNames == null) return 0;
            try
            {
                IModelDoc2 model = ActiveDocAny();
                try { var fm = model.FeatureManager; if (fm != null) fm.EnableFeatureTree = true; } catch { }
                for (int pass = 0; pass < 12; pass++)
                {
                    if (ExtraFeatureNames(preNames).Count == 0) break;
                    try { model.ClearSelection2(true); } catch { }
                    int sel = 0;
                    foreach (IFeature f in IterFeatures(model))
                    {
                        string nm; try { nm = f.Name; } catch { continue; }
                        if (preNames.Contains(nm)) continue;  // never delete pre-batch work
                        try { if (f.Select2(true, -1)) sel++; } catch { }
                    }
                    if (sel == 0) break;
                    bool ok = false;
                    try
                    {
                        // NOT swDelete_Absorbed: it also deletes the sketch a batch
                        // feature consumed, and when that sketch predates the batch
                        // the rollback destroyed pre-batch work. Batch-created
                        // sketches are selected by name above, so they go anyway.
                        ok = model.Extension.DeleteSelection2(
                            (int)swDeleteSelectionOptions_e.swDelete_Children);
                    }
                    catch { ok = false; }
                    if (!ok) { try { model.EditDelete(); } catch { break; } }
                    removed += sel;
                }
                try { model.EditRebuild3(); } catch { }  // settle the reverted tree
            }
            catch { }
            return removed;
        }

        // ---- Wave B helpers --------------------------------------------------

        private IModelDoc2 ActiveDocAny()
        {
            IModelDoc2 model = _sw.ActiveDoc as IModelDoc2;
            if (model == null)
                throw SwOpError.Failed("No active document in SolidWorks.");
            return model;
        }

        private static string SafeName(IFeature f)
        {
            try { return f.Name; } catch { return ""; }
        }

        private static bool FeatureIsSuppressed(IFeature feat)
        {
            try { return feat.IsSuppressed(); } catch { return false; }
        }

        /// <summary>SetSuppression2(action, swThisConfiguration, null): action
        /// 0=suppress, 1=unsuppress. Falls back to the deprecated 1-arg form.</summary>
        private static bool SetFeatureSuppression(IFeature feat, bool suppress)
        {
            int action = suppress ? 0 : 1;
            try { return feat.SetSuppression2(action, (int)swInConfigurationOpts_e.swThisConfiguration, null); }
            catch { try { return feat.SetSuppression(action); } catch { return false; } }
        }

        // Honest caveat returned by undo() (mirrors _UNDO_NOTE in solidworks.py).
        private const string UndoNote =
            "Undo reverses the LAST SolidWorks step, which may not be your last MCP tool call " +
            "(one tool = several SW steps, or none). It cannot recover a closed document.";

        // ---- Wave C: sketch + base feature -----------------------------------

        private object CreateSketch(JObject a)
        {
            string planeName = a.Value<string>("plane_name") ?? "";
            IModelDoc2 model = ActivePart();
            ISketchManager sm = model.SketchManager;

            // Exit any prior active sketch so the InsertSketch toggle ENTERS a new
            // one (back-to-back create_sketch otherwise toggles the same sketch off).
            string closedPrior = ExitActiveSketch(sm);

            ModelDocExtension ext = model.Extension;
            try { model.ClearSelection2(true); } catch { }
            string resolved = SelectPlaneByAnyName(model, planeName);
            if (resolved == null)
                throw SwOpError.Failed(
                    $"Could not select reference plane '{planeName}'. Use front/top/right, the plane's name in your SolidWorks UI language, or a user-created plane's exact name.");

            try { sm.InsertSketch(true); }
            catch (Exception e) { throw SwOpError.Failed($"Could not start the sketch: {e.Message}"); }
            RequireSketchOpened(sm);

            _sketchOrigin = "plane";
            var result = new Dictionary<string, object> { ["name"] = OpenSketchName(model), ["plane"] = resolved, ["sketch_active"] = true };
            if (closedPrior != null) result["closed_prior_sketch"] = closedPrior;
            return result;
        }

        /// <summary>Name of the sketch in edit mode, or null when none is open (a live,
        /// read-only check). "Sketch?" if open but unnamed. Mirrors
        /// WinCom._active_sketch_name (ISketch -&gt; IFeature QI for the name).</summary>
        private static string TryActiveSketchName(ISketchManager sm)
        {
            ISketch sk;
            try { sk = sm.ActiveSketch; } catch { return null; }
            if (sk == null) return null;
            try
            {
                IFeature f = sk as IFeature;
                if (f != null && !string.IsNullOrEmpty(f.Name)) return f.Name;
            }
            catch { }
            return "Sketch?";
        }

        /// <summary>Live sketch edit state of the active doc for a batch failure, read
        /// AFTER the rollback. False when it can't be read (no doc, COM error) — the
        /// caller then omits the field. TryActiveSketchName maps an unreadable
        /// ActiveSketch to "closed", so probe it first: unknown is never reported as
        /// closed. Mirrors WinCom._sketch_state_or_none.</summary>
        private bool TrySketchStateAfterRollback(out bool active, out string name)
        {
            active = false; name = null;
            try
            {
                IModelDoc2 m = _sw.ActiveDoc as IModelDoc2;
                ISketchManager sm = m?.SketchManager;
                if (sm == null) return false;
                _ = sm.ActiveSketch;  // the probe itself
                name = TryActiveSketchName(sm);
                active = name != null;
                return true;
            }
            catch { return false; }
        }

        /// <summary>Commit + exit an already-open sketch so the next InsertSketch toggle
        /// ENTERS a new one instead of toggling the open one CLOSED. Returns the exited
        /// sketch's name (reported as closed_prior_sketch), or null if none was open.</summary>
        private static string ExitActiveSketch(ISketchManager sm)
        {
            string prior = TryActiveSketchName(sm);
            if (prior == null) return null;
            try { sm.InsertSketch(true); }
            catch (Exception e) { throw SwOpError.Failed($"Could not exit the previously active sketch: {e.Message}."); }
            return prior;
        }

        /// <summary>After the entering toggle a sketch MUST be in edit mode — otherwise the
        /// toggle closed one instead and a "success" would be a lie.</summary>
        private static void RequireSketchOpened(ISketchManager sm)
        {
            if (TryActiveSketchName(sm) == null)
                throw SwOpError.Failed(
                    "Asked to start a sketch but none is in edit mode afterwards (the toggle may have closed one instead). Check the feature tree and retry.");
        }

        /// <summary>Truthful tail for a failed sketch-consuming feature, read LIVE
        /// after the failure — same shape as solidworks.py::_sketch_state_note:
        /// "sketch_state: active=&lt;true|false&gt; name=&lt;name|none&gt;".</summary>
        private static void SketchStateNote(ISketchManager sm, string expected, out string note)
        {
            string name = TryActiveSketchName(sm);
            bool active = name != null;
            string state = $"sketch_state: active={(active ? "true" : "false")} name={name ?? "none"}";
            if (active && (expected == null || name == expected || name == "Sketch?"))
                note = $"{state}. Sketch '{name}' is open for editing.";
            else if (active)
                note = $"{state}. A different sketch is open (not '{expected}').";
            else
            {
                string target = expected != null ? $"edit_sketch('{expected}')" : "edit_sketch";
                note = $"{state}. The sketch is NOT open: reopen it with {target} before fixing the profile.";
            }
        }

        private object CreateRectangle(JObject a)
        {
            double x1 = a.Value<double>("x1_mm"), y1 = a.Value<double>("y1_mm");
            double x2 = a.Value<double>("x2_mm"), y2 = a.Value<double>("y2_mm");
            IModelDoc2 model = ActivePart();
            ISketchManager sm = model.SketchManager;
            bool exactRetry = DrawSketchPrimitive(model, "create_rectangle", "rectangle",
                () => sm.CreateCornerRectangle(MFromMm(x1), MFromMm(y1), 0.0, MFromMm(x2), MFromMm(y2), 0.0));
            var result = new Dictionary<string, object>
            {
                ["x1"] = x1, ["y1"] = y1, ["x2"] = x2, ["y2"] = y2,
                ["width_mm"] = Math.Abs(x2 - x1), ["height_mm"] = Math.Abs(y2 - y1),
            };
            if (exactRetry) result["exact_retry"] = true;
            return result;
        }

        private object CreateCircle(JObject a)
        {
            double cx = a.Value<double>("cx_mm"), cy = a.Value<double>("cy_mm"), radius = a.Value<double>("radius_mm");
            if (radius <= 0) throw SwOpError.BadInput($"radius_mm must be positive; got {radius}");
            IModelDoc2 model = ActivePart();
            ISketchManager sm = model.SketchManager;
            bool exactRetry = DrawSketchPrimitive(model, "create_circle", "circle",
                () => sm.CreateCircleByRadius(MFromMm(cx), MFromMm(cy), 0.0, MFromMm(radius)));
            var result = new Dictionary<string, object> { ["cx"] = cx, ["cy"] = cy, ["radius_mm"] = radius, ["diameter_mm"] = radius * 2.0 };
            if (exactRetry) result["exact_retry"] = true;
            return result;
        }

        private object ExtrudeSketch(JObject a)
        {
            double depth = a.Value<double>("depth_mm");
            string endCondition = a.Value<string>("end_condition") ?? "blind";
            bool reverse = a.Value<bool?>("reverse_direction") ?? false;
            bool merge = a.Value<bool?>("merge") ?? true;
            if (depth <= 0) throw SwOpError.BadInput($"depth_mm must be positive; got {depth}");
            if (endCondition != "blind" && endCondition != "through_all")
                throw SwOpError.BadInput($"end_condition must be 'blind' or 'through_all'; got '{endCondition}'");
            int endCondInt = endCondition == "blind" ? SwEndCondBlind : SwEndCondThroughAll;

            // Face-anchored sketches default to Dir=true (into body); reverse XORs it.
            // The client injects the authoritative origin (it tracks it across the
            // add-in AND the COM fallback, since create_sketch_on_face may run on
            // COM); fall back to this instance's field if the arg is absent.
            string origin = a.Value<string>("sketch_origin") ?? _sketchOrigin;
            bool effectiveDir = (origin == "face") != reverse;

            IModelDoc2 model = ActivePart();
            ISketchManager sm = model.SketchManager;
            string sketchNameBefore = TryActiveSketchName(sm) ?? LastSketchName(model);

            bool sketchWasExited = false;
            try { sm.InsertSketch(true); sketchWasExited = true; } catch { }

            // On any non-success path, re-open the sketch so the caller can fix the
            // profile and retry (otherwise subsequent create_* calls silently no-op),
            // then report the LIVE sketch_state — the re-open is verified, never assumed.
            string stateNote = null;
            void ReenterSketch()
            {
                if (sketchWasExited) { try { sm.InsertSketch(true); } catch { } }
                SketchStateNote(sm, sketchNameBefore, out stateNote);
            }

            IFeatureManager fm = model.FeatureManager;
            IFeature newFeat;
            try
            {
                newFeat = fm.FeatureExtrusion3(
                    true,            // Sd: single direction
                    false,           // Flip
                    effectiveDir,    // Dir
                    endCondInt,      // T1
                    SwEndCondBlind,  // T2 (ignored, single direction)
                    MFromMm(depth),  // D1
                    0.0,             // D2
                    false, false,    // Dchk1, Dchk2
                    false, false,    // Ddir1, Ddir2
                    0.0, 0.0,        // Dang1, Dang2
                    false, false,    // OffsetReverse1, OffsetReverse2
                    false, false,    // TranslateSurface1, TranslateSurface2
                    merge,           // Merge
                    true,            // UseFeatScope
                    true,            // UseAutoSelect
                    SwStartSketchPlane, // T0
                    0.0,             // StartOffset
                    false);          // FlipStartOffset
            }
            catch (Exception e)
            {
                ReenterSketch();
                throw SwOpError.Failed(
                    $"Could not extrude the sketch: {e.Message}. {stateNote}");
            }

            if (newFeat == null)
            {
                ReenterSketch();
                throw SwOpError.Failed(
                    $"The extrude produced no geometry: the sketch may be empty, open, or self-intersecting — fix the profile (close gaps, remove duplicates) and retry. {stateNote}");
            }

            _sketchOrigin = null;  // sketch consumed
            string featName;
            try { featName = newFeat.Name; } catch { featName = "Boss-Extrude?"; }
            return new Dictionary<string, object>
            {
                ["name"] = featName,
                ["type"] = "boss_extrude",
                ["dimensions"] = new Dictionary<string, object> { ["D1"] = depth },
            };
        }

        private object CreateLine(JObject a)
        {
            double x1 = a.Value<double>("x1_mm"), y1 = a.Value<double>("y1_mm");
            double x2 = a.Value<double>("x2_mm"), y2 = a.Value<double>("y2_mm");
            IModelDoc2 model = ActivePart();
            ISketchManager sm = model.SketchManager;
            bool exactRetry = DrawSketchPrimitive(model, "create_line", "line",
                () => sm.CreateLine(MFromMm(x1), MFromMm(y1), 0.0, MFromMm(x2), MFromMm(y2), 0.0));
            var result = new Dictionary<string, object>
            {
                ["x1"] = x1, ["y1"] = y1, ["x2"] = x2, ["y2"] = y2,
                ["length_mm"] = Math.Sqrt((x2 - x1) * (x2 - x1) + (y2 - y1) * (y2 - y1)),
            };
            if (exactRetry) result["exact_retry"] = true;
            return result;
        }

        private object CreateArc(JObject a)
        {
            double cx = a.Value<double>("cx_mm"), cy = a.Value<double>("cy_mm"), radius = a.Value<double>("radius_mm");
            double startDeg = a.Value<double>("start_angle_deg"), endDeg = a.Value<double>("end_angle_deg");
            string direction = a.Value<string>("direction") ?? "ccw";
            if (radius <= 0) throw SwOpError.BadInput($"radius_mm must be positive; got {radius}");
            if (direction != "ccw" && direction != "cw") throw SwOpError.BadInput($"direction must be 'ccw' or 'cw'; got '{direction}'");
            if (startDeg == endDeg) throw SwOpError.BadInput("start_angle_deg and end_angle_deg must differ (use create_circle for a full circle)");

            double sa = startDeg * Math.PI / 180.0, ea = endDeg * Math.PI / 180.0;
            double sx = Snap(cx + radius * Math.Cos(sa)), sy = Snap(cy + radius * Math.Sin(sa));
            double ex = Snap(cx + radius * Math.Cos(ea)), ey = Snap(cy + radius * Math.Sin(ea));
            short swDir = (short)(direction == "ccw" ? 1 : -1);  // SW: 1=CCW, -1=CW

            IModelDoc2 model = ActivePart();
            ISketchManager sm = model.SketchManager;
            bool exactRetry = DrawSketchPrimitive(model, "create_arc", "arc",
                () => sm.CreateArc(MFromMm(cx), MFromMm(cy), 0.0, MFromMm(sx), MFromMm(sy), 0.0, MFromMm(ex), MFromMm(ey), 0.0, swDir));

            double sweep = ArcSweepDeg(startDeg, endDeg, direction);
            var result = new Dictionary<string, object>
            {
                ["cx"] = cx, ["cy"] = cy, ["radius_mm"] = radius,
                ["start_angle_deg"] = startDeg, ["end_angle_deg"] = endDeg, ["direction"] = direction,
                ["start_xy_mm"] = new[] { sx, sy }, ["end_xy_mm"] = new[] { ex, ey },
                ["sweep_deg"] = sweep, ["length_mm"] = radius * Math.Abs(sweep) * Math.PI / 180.0,
            };
            if (exactRetry) result["exact_retry"] = true;
            return result;
        }

        private object CreateSlot(JObject a)
        {
            double x1 = a.Value<double>("x1_mm"), y1 = a.Value<double>("y1_mm");
            double x2 = a.Value<double>("x2_mm"), y2 = a.Value<double>("y2_mm");
            double width = a.Value<double>("width_mm");
            if (width <= 0) throw SwOpError.BadInput($"width_mm must be positive; got {width}");
            IModelDoc2 model = ActivePart();
            ISketchManager sm = model.SketchManager;
            bool exactRetry = DrawSketchPrimitive(model, "create_slot", "slot",
                () => sm.CreateSketchSlot(
                    SwSlotTypeStraight, SwSlotLengthTypeLength, MFromMm(width),
                    MFromMm(x1), MFromMm(y1), 0.0,
                    MFromMm(x2), MFromMm(y2), 0.0,
                    0.0, 0.0, 0.0,   // X3,Y3,Z3 — ignored for straight slots
                    0,               // CenterArcDirection — ignored
                    false));         // AddDimension
            var result = new Dictionary<string, object>
            {
                ["x1"] = x1, ["y1"] = y1, ["x2"] = x2, ["y2"] = y2,
                ["width_mm"] = width,
                ["length_mm"] = Math.Sqrt((x2 - x1) * (x2 - x1) + (y2 - y1) * (y2 - y1)),
            };
            if (exactRetry) result["exact_retry"] = true;
            return result;
        }

        private object EditSketch(JObject a)
        {
            string sketchName = a.Value<string>("sketch_name");
            IModelDoc2 model = ActivePart();
            ISketchManager sm = model.SketchManager;

            bool alreadyActive;
            try { alreadyActive = sm.ActiveSketch != null; } catch { alreadyActive = false; }
            if (alreadyActive) { try { sm.InsertSketch(true); } catch { } }

            ModelDocExtension ext = model.Extension;
            try { model.ClearSelection2(true); } catch { }
            bool ok = ext.SelectByID2(sketchName, "SKETCH", 0, 0, 0, false, 0, null, 0);
            if (!ok)
                throw SwOpError.Failed(
                    $"Could not find sketch '{sketchName}' to edit. Use the exact name (e.g. 'Sketch1').");

            try { sm.InsertSketch(true); }
            catch (Exception e) { throw SwOpError.Failed($"Could not reopen sketch '{sketchName}': {e.Message}"); }

            // Parity note: WinCom additionally compares the active sketch's NAME to
            // the requested one. ISketch exposes no Name member in this interop, so
            // we can't cheaply read it; the SelectByID2(SKETCH) success above is the
            // real name-validation guard (it rejects a wrong/nonexistent name), and
            // this confirms a sketch is now active. The only uncovered case is the
            // negligible one where InsertSketch enters a different sketch than the
            // one just selected.
            bool nowActive;
            try { nowActive = sm.ActiveSketch != null; } catch { nowActive = false; }
            if (!nowActive)
                throw SwOpError.Failed(
                    $"Requested edit of '{sketchName}' but no sketch is active after reopen.");

            _sketchOrigin = "plane";
            return new Dictionary<string, object> { ["name"] = sketchName, ["editing"] = true };
        }

        private object SetSketchExactMode(JObject a)
        {
            bool enabled = a.Value<bool?>("enabled") ?? false;
            IModelDoc2 model = ActivePart();
            ISketchManager sm = model.SketchManager;
            object previous = null;
            try { previous = sm.AddToDB; } catch { previous = null; }
            try { sm.AddToDB = enabled; }
            catch (Exception e) { throw SwOpError.Failed($"Could not set exact sketch mode (AddToDB={enabled}): {e.Message}."); }
            return new Dictionary<string, object> { ["exact"] = enabled, ["previous"] = previous };
        }

        /// <summary>Create a reference axis from one or two selected references
        /// (two-plane intersection is the v1 path). Mirrors WinCom.create_reference_axis,
        /// but C# early binding lets SelectByID2 carry the mark directly — no
        /// ISelectData mark-slip helpers needed. InsertAxis2 builds the axis from
        /// the current selection (AutoSize=true).</summary>
        private object CreateReferenceAxis(JObject a)
        {
            string ref1 = a.Value<string>("reference_name");
            string ref2 = a.Value<string>("reference_2");
            if (string.IsNullOrWhiteSpace(ref1)) throw SwOpError.BadInput("reference_name must be a non-empty string");
            if (ref2 != null && ref2.Trim().Length == 0) throw SwOpError.BadInput("reference_2 must be a non-empty string when provided");

            IModelDoc2 model = ActivePart();
            ModelDocExtension ext = model.Extension;
            try { model.ClearSelection2(true); } catch { }

            var before = new HashSet<string>(ListFeatureNames(model));

            if (!SelectRef(model, ref1, false))
                throw SwOpError.Failed(
                    $"Could not select '{ref1}'. Pass a default-plane name (front/top/right) or a refplane/refaxis feature name from the tree.");
            if (ref2 != null && !SelectRef(model, ref2, true))
                throw SwOpError.Failed($"Could not select reference_2='{ref2}'. Same naming rules.");

            bool ok;
            try { ok = model.InsertAxis2(true); }  // AutoSize=true
            catch (Exception e) { throw SwOpError.Failed($"InsertAxis2 failed: {e.Message}"); }
            if (!ok)
                throw SwOpError.Failed(
                    "InsertAxis2 returned False. For the 2-plane method the planes must not be parallel.");

            string axisName = null;
            foreach (string n in ListFeatureNames(model)) if (!before.Contains(n)) axisName = n;  // last new feature
            if (axisName == null)
                throw SwOpError.Failed("InsertAxis2 returned True but no new feature appeared.");

            return new Dictionary<string, object>
            {
                ["name"] = axisName,
                ["type"] = ref2 != null ? "two_plane_intersection" : "from_one_object",
            };
        }

        private object RevolveSketch(JObject a)
        {
            string axisName = a.Value<string>("axis_name");
            double angleDeg = a.Value<double?>("angle_deg") ?? 360.0;
            bool reverse = a.Value<bool?>("reverse_direction") ?? false;
            bool merge = a.Value<bool?>("merge") ?? true;
            if (string.IsNullOrWhiteSpace(axisName)) throw SwOpError.BadInput("axis_name must be a non-empty string");
            if (!(angleDeg > 0 && angleDeg <= 360)) throw SwOpError.BadInput($"angle_deg must be in (0, 360]; got {angleDeg}");

            IModelDoc2 model = ActivePart();
            ISketchManager sm = model.SketchManager;
            try { sm.InsertSketch(true); } catch { }  // exit sketch -> profile at Mark=0

            ModelDocExtension ext = model.Extension;
            if (!ext.SelectByID2(axisName, "AXIS", 0, 0, 0, true, 4, null, 0))  // append, Mark=4
                throw SwOpError.Failed(
                    $"Could not select axis '{axisName}' (SelectByID2 AXIS). Use the name from create_reference_axis (e.g. 'Axis1').");

            double angleRad = angleDeg * Math.PI / 180.0;
            IFeatureManager fm = model.FeatureManager;
            IFeature newFeat;
            try
            {
                newFeat = fm.FeatureRevolve2(
                    true,        // SingleDir
                    true,        // IsSolid
                    false,       // IsThin
                    false,       // IsCut
                    reverse,     // ReverseDir
                    false,       // BothDirectionUpToSameEntity
                    0, 0,        // Dir1Type, Dir2Type (0 = blind)
                    angleRad, 0.0,  // Dir1Angle, Dir2Angle
                    false, false,   // OffsetReverse1/2
                    0.0, 0.0,       // OffsetDistance1/2
                    0,              // ThinType
                    0.0, 0.0,       // ThinThickness1/2
                    merge,          // Merge
                    true,           // UseFeatScope
                    true);          // UseAutoSelect
            }
            catch (Exception e) { throw SwOpError.Failed($"FeatureRevolve2 failed: {e.Message}"); }
            if (newFeat == null)
                throw SwOpError.Failed(
                    "FeatureRevolve2 returned None. Causes: the profile crosses the axis, is open/self-intersecting, or the axis isn't coplanar with the sketch.");

            _sketchOrigin = null;
            string featName; try { featName = newFeat.Name; } catch { featName = "Revolve?"; }
            return new Dictionary<string, object>
            {
                ["name"] = featName, ["type"] = "boss_revolve",
                ["dimensions"] = new Dictionary<string, object> { ["D1"] = angleDeg },
            };
        }

        private object RevolveCut(JObject a)
        {
            string axisName = a.Value<string>("axis_name");
            double angleDeg = a.Value<double?>("angle_deg") ?? 360.0;
            bool reverse = a.Value<bool?>("reverse_direction") ?? false;
            if (string.IsNullOrWhiteSpace(axisName)) throw SwOpError.BadInput("axis_name must be a non-empty string");
            if (!(angleDeg > 0 && angleDeg <= 360)) throw SwOpError.BadInput($"angle_deg must be in (0, 360]; got {angleDeg}");

            IModelDoc2 model = ActivePart();
            ISketchManager sm = model.SketchManager;
            try { sm.InsertSketch(true); } catch { }

            ModelDocExtension ext = model.Extension;
            if (!ext.SelectByID2(axisName, "AXIS", 0, 0, 0, true, 4, null, 0))
                throw SwOpError.Failed(
                    $"Could not select axis '{axisName}'. Use the name from create_reference_axis.");

            double angleRad = angleDeg * Math.PI / 180.0;
            IFeatureManager fm = model.FeatureManager;
            IFeature newFeat;
            try
            {
                // Correct typed signature (the COM path's positional args were mismarshalled):
                // FeatureRevolveCut2(Angle, ReverseDir, Angle2, RevType, Options,
                //                    UseFeatScope, UseAutoSelect, AssemblyFeatureScope,
                //                    AutoSelectComponents, PropagateFeatureToParts)
                newFeat = fm.FeatureRevolveCut2(angleRad, reverse, 0.0, 0, 0, true, true, false, false, false);
            }
            catch (Exception e) { throw SwOpError.Failed($"FeatureRevolveCut2 failed: {e.Message}"); }
            if (newFeat == null)
                throw SwOpError.Failed(
                    "FeatureRevolveCut2 returned None. The profile must lie on one side of the axis and the cut must intersect material.");

            _sketchOrigin = null;
            string featName; try { featName = newFeat.Name; } catch { featName = "Cut-Revolve?"; }
            return new Dictionary<string, object>
            {
                ["name"] = featName, ["type"] = "cut_revolve",
                ["dimensions"] = new Dictionary<string, object> { ["D1"] = angleDeg },
            };
        }

        // ---- Wave C (4): sketch constraints ----------------------------------
        // All four share SelectSketchSegmentsNearest (a point-on-segment pick that
        // mirrors WinCom._select_sketch_segments_nearest). In-process early binding
        // collapses the pywin32 DISPID/ISelectData workarounds to plain typed calls:
        // model.SelectionManager.CreateSelectData() + seg.Select4(append, data).
        // None of these rebuild — rebuild EXITS the open sketch on SW 2026; the next sketch-exit op (extrude_*) locks the
        // constraints/dims in.

        /// <summary>Add a driving dimension to the sketch entity under the given point.
        /// Mirrors WinCom.add_sketch_dimension: suppress the modal Input-Dimension
        /// dialog, select the nearest segment, AddDimension2, then override the value
        /// via Parameter(name).SetSystemValue3 (the auto value is discarded). Returns
        /// the auto-assigned dim name (e.g. "D1@Sketch1"), found by diffing the
        /// sketch's Dn-probe before/after.</summary>
        private object AddSketchDimension(JObject a)
        {
            double ex = a.Value<double>("entity_x_mm");
            double ey = a.Value<double>("entity_y_mm");
            double value = a.Value<double>("value_mm");
            double offX = a.Value<double?>("text_offset_x_mm") ?? 20.0;
            double offY = a.Value<double?>("text_offset_y_mm") ?? 10.0;
            double ez = a.Value<double?>("entity_z_mm") ?? 0.0;
            if (value < 0) throw SwOpError.BadInput($"value_mm must be non-negative, got {value}");

            IModelDoc2 model = ActivePart();
            string sketchName = ActiveSketchName(model);

            double textXm = MFromMm(ex + offX);
            double textYm = MFromMm(ey + offY);

            var before = new HashSet<string>(EnumerateSketchDimNames(model, sketchName));

            // Suppress the modal "Input Dimension Value" dialog (it would block the
            // SW main/STA thread waiting on user input). Restore in finally.
            bool priorToggle = true;
            try { priorToggle = _sw.GetUserPreferenceToggle(SwInputDimValOnCreate); } catch { }
            try
            {
                try { _sw.SetUserPreferenceToggle(SwInputDimValOnCreate, false); } catch { }
                try { model.ClearSelection2(true); } catch { }

                if (!SelectSketchSegmentsNearest(model, new[] { new[] { ex, ey, ez } }, 0))
                    throw SwOpError.Failed(
                        $"Could not select sketch segment at ({ex}, {ey}, {ez}) mm. Verify the point lies on the entity and the sketch is open.");

                object dispDim;
                try { dispDim = model.AddDimension2(textXm, textYm, 0.0); }
                catch (Exception e) { throw SwOpError.Failed($"AddDimension2 failed: {e.Message}"); }
                if (dispDim == null)
                    throw SwOpError.Failed(
                        "AddDimension2 returned None — sketch may not be in edit mode or the point did not land on an entity.");
            }
            finally
            {
                try { _sw.SetUserPreferenceToggle(SwInputDimValOnCreate, priorToggle); } catch { }
            }

            // Identify the new dim by diffing the Dn-probe. EnumerateSketchDimNames
            // returns D1..D50 in ascending order, so the highest-index newcomer is
            // just the LAST element not already in `before` (matches WinCom's
            // new_dims[-1]); with no newcomer, fall back to the last existing one.
            var after = EnumerateSketchDimNames(model, sketchName);
            string dimName = null;
            foreach (string d in after)
                if (!before.Contains(d)) dimName = d;
            if (dimName == null && after.Count > 0)
                dimName = after[after.Count - 1];
            if (dimName == null)
                throw SwOpError.Failed(
                    $"Could not recover new sketch dimension name on '{sketchName}'.");

            // Override the auto-computed value so geometry equals value_mm exactly.
            IDimension dim = model.Parameter(dimName) as IDimension;
            if (dim != null)
            {
                int rc;
                try { rc = dim.SetSystemValue3(MFromMm(value), SwThisConfiguration, null); }
                catch (Exception e) { throw SwOpError.Failed($"SetSystemValue3 failed for '{dimName}': {e.Message}"); }
                if (rc != SwSetValueSuccessful)
                    throw SwOpError.Failed(
                        $"Could not set new sketch dimension '{dimName}' to {value} mm (code={rc}).");
            }
            return dimName;
        }

        /// <summary>Equal-distance (45°) chamfer between two sketch lines. Mirrors
        /// WinCom.add_sketch_chamfer: select both lines (Mark=1) then
        /// SketchManager.CreateChamfer with EQUAL distances both ways.</summary>
        private object AddSketchChamfer(JObject a)
        {
            double l1x = a.Value<double>("line1_x_mm"), l1y = a.Value<double>("line1_y_mm");
            double l2x = a.Value<double>("line2_x_mm"), l2y = a.Value<double>("line2_y_mm");
            double distance = a.Value<double>("distance_mm");
            double z = a.Value<double?>("z_mm") ?? 0.0;
            if (distance <= 0) throw SwOpError.BadInput($"distance_mm must be positive, got {distance}");

            IModelDoc2 model = ActivePart();
            string sketchName = ActiveSketchName(model);
            double dM = MFromMm(distance);

            try { model.ClearSelection2(true); } catch { }
            if (!SelectSketchSegmentsNearest(model, new[] { new[] { l1x, l1y, z }, new[] { l2x, l2y, z } }, 1))
                throw SwOpError.Failed(
                    $"Could not select both sketch lines at ({l1x}, {l1y}) and ({l2x}, {l2y}) mm. Verify both points lie on segments of the active sketch.");

            ISketchSegment result;
            try { result = model.SketchManager.CreateChamfer(SwSketchChamferDistanceDistance, dM, dM); }
            catch (Exception e)
            {
                throw SwOpError.Failed(
                    $"ISketchManager.CreateChamfer failed: {e.Message}. Consider drawing the chamfer manually as two shortened lines plus a connector.");
            }
            if (result == null)
                throw SwOpError.Failed(
                    "CreateChamfer returned None — selected segments may not be adjacent, or chamfer would extend beyond endpoints.");

            return new Dictionary<string, object>
            {
                ["sketch_name"] = sketchName,
                ["line1_x_mm"] = l1x, ["line1_y_mm"] = l1y,
                ["line2_x_mm"] = l2x, ["line2_y_mm"] = l2y,
                ["z_mm"] = z, ["distance_mm"] = distance, ["type"] = "equal_distance",
            };
        }

        /// <summary>Tangent round (fillet) between two adjacent sketch lines. Mirror of
        /// AddSketchChamfer with SketchManager.CreateFillet(radius, corners=0).</summary>
        private object AddSketchFillet(JObject a)
        {
            double l1x = a.Value<double>("line1_x_mm"), l1y = a.Value<double>("line1_y_mm");
            double l2x = a.Value<double>("line2_x_mm"), l2y = a.Value<double>("line2_y_mm");
            double radius = a.Value<double>("radius_mm");
            double z = a.Value<double?>("z_mm") ?? 0.0;
            if (radius <= 0) throw SwOpError.BadInput($"radius_mm must be positive, got {radius}");

            IModelDoc2 model = ActivePart();
            string sketchName = ActiveSketchName(model);
            double rM = MFromMm(radius);

            try { model.ClearSelection2(true); } catch { }
            if (!SelectSketchSegmentsNearest(model, new[] { new[] { l1x, l1y, z }, new[] { l2x, l2y, z } }, 1))
                throw SwOpError.Failed(
                    $"Could not select both sketch lines at ({l1x}, {l1y}) and ({l2x}, {l2y}) mm. Verify both points lie on segments of the active sketch.");

            ISketchSegment result;
            try { result = model.SketchManager.CreateFillet(rM, SwFilletConstrainedCornersDefault); }
            catch (Exception e)
            {
                throw SwOpError.Failed(
                    $"ISketchManager.CreateFillet failed: {e.Message}. Consider drawing the fillet manually with create_arc.");
            }
            if (result == null)
                throw SwOpError.Failed(
                    "CreateFillet returned None — selected segments may not be adjacent, or the radius exceeds the line lengths.");

            return new Dictionary<string, object>
            {
                ["sketch_name"] = sketchName,
                ["line1_x_mm"] = l1x, ["line1_y_mm"] = l1y,
                ["line2_x_mm"] = l2x, ["line2_y_mm"] = l2y,
                ["z_mm"] = z, ["radius_mm"] = radius, ["type"] = "round",
            };
        }

        /// <summary>Add a geometric relation (constraint) to the active sketch. Mirrors
        /// WinCom.add_sketch_relation: validate relation+arity, select each target
        /// segment by a point on it (Mark=0), then SketchAddConstraints(sg*).</summary>
        private object AddSketchRelation(JObject a)
        {
            string relationRaw = a.Value<string>("relation") ?? "";
            string rel = relationRaw.Trim().ToLowerInvariant();
            if (!SketchRelationMap.ContainsKey(rel))
            {
                var keys = new List<string>(SketchRelationMap.Keys); keys.Sort();
                string allowed = string.Join(", ", keys);
                throw SwOpError.BadInput(
                    $"relation must be one of [{allowed}]; got '{relationRaw}'");
            }
            int expected = SketchRelationArity[rel];

            var pts = new List<double[]>();
            if (a["entity_points_mm"] is JArray ptsArr)
            {
                foreach (JToken pt in ptsArr)
                {
                    double[] coords = ReadVec(pt);  // null for a non-array element -> skipped
                    if (coords != null) pts.Add(coords);
                }
            }
            if (pts.Count != expected)
                throw SwOpError.BadInput(
                    $"relation '{rel}' needs {expected} entity point(s); got {pts.Count}");

            IModelDoc2 model = ActivePart();
            string sketchName = ActiveSketchName(model);

            try { model.ClearSelection2(true); } catch { }
            if (!SelectSketchSegmentsNearest(model, pts.ToArray(), 0))
                throw SwOpError.Failed(
                    $"Could not select sketch segments for relation '{rel}'. Verify each point lies on an entity and the sketch is open.");

            string constraint = SketchRelationMap[rel];
            try { model.SketchAddConstraints(constraint); }
            catch (Exception e) { throw SwOpError.Failed($"SketchAddConstraints({constraint}) failed: {e.Message}."); }

            return new Dictionary<string, object>
            {
                ["relation"] = rel,
                ["constraint"] = constraint,
                ["sketch_name"] = sketchName,
                ["points"] = pts,
            };
        }

        // ---- Wave C (4) helpers ----------------------------------------------

        // swSketchChamferType_e.swSketchChamfer_DistanceDistance (=1). A 45° chamfer
        // is this type with EQUAL distances both ways — faithful to WinCom's
        // CreateChamfer(1, d, d). (The member literally named *_DistanceEqual is 2,
        // but the parity baseline uses 1 with d==d, identical geometry.)
        private const int SwSketchChamferDistanceDistance = 1;
        // swConstrainedCornersAction_e has no named member in this swconst build;
        // WinCom passes 0 (sweep 1/2 on a live failure if a corner rejects the round).
        private const int SwFilletConstrainedCornersDefault = 0;
        private const int SwInputDimValOnCreate = 10;   // swUserPreferenceToggle_e
        private const int SwThisConfiguration = 1;      // swInConfigurationOpts_e
        private const int SwSetValueSuccessful = 0;     // IDimension.SetSystemValue3 OK code

        // relation -> SketchAddConstraints ID string + required entity-point count.
        private static readonly Dictionary<string, string> SketchRelationMap = new Dictionary<string, string>
        {
            ["horizontal"] = "sgHORIZONTAL2D",
            ["vertical"] = "sgVERTICAL2D",
            ["coincident"] = "sgCOINCIDENT",
            ["tangent"] = "sgTANGENT",
            ["equal"] = "sgEQUAL",
            ["fix"] = "sgFIX",
        };
        private static readonly Dictionary<string, int> SketchRelationArity = new Dictionary<string, int>
        {
            ["horizontal"] = 1, ["vertical"] = 1, ["fix"] = 1,
            ["coincident"] = 2, ["tangent"] = 2, ["equal"] = 2,
        };

        /// <summary>Name of the currently OPEN (active) sketch, e.g. "Sketch1".
        /// ISketch exposes no Name in this strongly-typed interop (pywin32 reached it
        /// only via IDispatch-&gt;IFeature), so try a QI to IFeature; fall back to the
        /// last ProfileFeature, which IS the active sketch in the create-&gt;constrain
        /// flow these methods run in.</summary>
        private string ActiveSketchName(IModelDoc2 model)
        {
            ISketch sk = null;
            try { sk = model.SketchManager.ActiveSketch; } catch { sk = null; }
            if (sk == null)
                throw SwOpError.Failed(
                    "No sketch is open. Call create_sketch or create_sketch_on_face before adding dimensions/relations.");
            try
            {
                IFeature feat = sk as IFeature;
                if (feat != null)
                {
                    string n = feat.Name;
                    if (!string.IsNullOrEmpty(n)) return n;
                }
            }
            catch { }
            string last = LastSketchName(model);
            if (!string.IsNullOrEmpty(last) && last != "Sketch?") return last;
            throw SwOpError.Failed(
                "Could not read the active sketch's name.");
        }

        /// <summary>Probe Parameter("D{n}@{sketch}") for n=1..50, returning the names
        /// that resolve — SW exposes no clean sketch-dim enumeration via the API, so
        /// this mirrors WinCom._enumerate_sketch_dim_names.</summary>
        private List<string> EnumerateSketchDimNames(IModelDoc2 model, string sketchName)
        {
            var found = new List<string>();
            for (int n = 1; n <= 50; n++)
            {
                string candidate = "D" + n + "@" + sketchName;
                object param = null;
                try { param = model.Parameter(candidate); } catch { param = null; }
                if (param != null) found.Add(candidate);
            }
            return found;
        }

        /// <summary>Create an ISelectData carrying the given Mark. In-process this is a
        /// plain typed call — the pywin32 DISPID/InvokeTypes workaround
        /// (WinCom._make_select_data) is unnecessary.</summary>
        private static SelectData MakeSelectData(IModelDoc2 model, int mark)
        {
            try
            {
                ISelectionMgr selMgr = model.SelectionManager as ISelectionMgr;
                if (selMgr == null) return null;
                // CreateSelectData()/Select4 traffic in the concrete `SelectData`
                // type; the Mark property is declared on `ISelectData`, so set it
                // through that cast, then hand the SelectData back to Select4.
                SelectData sd = selMgr.CreateSelectData();
                if (sd == null) return null;
                ((ISelectData)sd).Mark = mark;
                return sd;
            }
            catch { return null; }
        }

        /// <summary>Select the active sketch's segment NEAREST each (x,y[,z]) mm point,
        /// via ISketchSegment.Select4 + an ISelectData carrying the Mark. Append
        /// accumulates across points so multi-entity picks (chamfer/fillet, 2-point
        /// relations) co-exist. Returns true iff every point resolved AND selected.
        /// Mirrors WinCom._select_sketch_segments_nearest.</summary>
        private bool SelectSketchSegmentsNearest(IModelDoc2 model, double[][] pointsMm, int mark)
        {
            ISketch sketch;
            try { sketch = model.SketchManager.ActiveSketch; } catch { return false; }
            if (sketch == null) return false;

            object rawSegs;
            try { rawSegs = sketch.GetSketchSegments(); } catch { return false; }
            var segs = new List<ISketchSegment>();
            if (rawSegs is object[] arr)
                foreach (object o in arr) { if (o is ISketchSegment s) segs.Add(s); }
            if (segs.Count == 0) return false;

            try { model.ClearSelection2(true); } catch { }

            for (int i = 0; i < pointsMm.Length; i++)
            {
                double[] p = pointsMm[i];
                double px = p[0] * MetersPerMm;
                double py = p[1] * MetersPerMm;
                double pz = (p.Length > 2 ? p[2] : 0.0) * MetersPerMm;
                ISketchSegment best = null;
                double bestD2 = double.PositiveInfinity;
                foreach (ISketchSegment seg in segs)
                {
                    double? d2 = SketchSegmentDistance2(seg, px, py, pz);
                    if (d2 == null) continue;
                    if (d2.Value < bestD2) { bestD2 = d2.Value; best = seg; }
                }
                if (best == null) return false;
                SelectData sd = MakeSelectData(model, mark);
                if (sd == null) return false;
                bool ok;
                try { ok = best.Select4(i > 0, sd); } catch { return false; }
                if (!ok) return false;
            }
            return true;
        }

        /// <summary>Squared distance (m^2) from (px,py,pz) to the BOUNDED sketch
        /// segment, or null if its geometry can't be read. Lines: endpoint-clamped
        /// projection. Arcs/circles: min of circle-projection and endpoint distances.
        /// The ranking only has to be right (selection is segment-object based), not
        /// exact. Mirrors WinCom._sketch_segment_distance2.</summary>
        private static double? SketchSegmentDistance2(ISketchSegment seg, double px, double py, double pz)
        {
            // Arc/circle? Only arcs QI to ISketchArc and expose center/radius.
            ISketchArc arc = seg as ISketchArc;
            if (arc != null)
            {
                try
                {
                    ReadPoint(arc.GetCenterPoint2(), out double cx, out double cy, out double cz);
                    double r = arc.GetRadius();
                    double best = double.PositiveInfinity;
                    double rho = Math.Sqrt((px - cx) * (px - cx) + (py - cy) * (py - cy));
                    if (rho > 1e-12) best = (rho - r) * (rho - r) + (pz - cz) * (pz - cz);
                    best = MinEndpointD2(arc.GetStartPoint2(), px, py, pz, best);
                    best = MinEndpointD2(arc.GetEndPoint2(), px, py, pz, best);
                    if (!double.IsPositiveInfinity(best)) return best;
                }
                catch { /* fall through to line branch */ }
            }

            // Line: clamp the projection of P onto segment [A, B].
            ISketchLine line = seg as ISketchLine;
            if (line != null)
            {
                try
                {
                    ReadPoint(line.GetStartPoint2(), out double ax, out double ay, out double az);
                    ReadPoint(line.GetEndPoint2(), out double bx, out double by, out double bz);
                    double vx = bx - ax, vy = by - ay, vz = bz - az;
                    double vv = vx * vx + vy * vy + vz * vz;
                    if (vv == 0.0) return (px - ax) * (px - ax) + (py - ay) * (py - ay) + (pz - az) * (pz - az);
                    double t = ((px - ax) * vx + (py - ay) * vy + (pz - az) * vz) / vv;
                    if (t < 0.0) t = 0.0; else if (t > 1.0) t = 1.0;
                    double qx = ax + t * vx, qy = ay + t * vy, qz = az + t * vz;
                    return (px - qx) * (px - qx) + (py - qy) * (py - qy) + (pz - qz) * (pz - qz);
                }
                catch { return null; }
            }
            return null;
        }

        private static void ReadPoint(object skPoint, out double x, out double y, out double z)
        {
            ISketchPoint pt = (ISketchPoint)skPoint;
            x = pt.X; y = pt.Y; z = pt.Z;
        }

        private static double MinEndpointD2(object skPoint, double px, double py, double pz, double current)
        {
            try
            {
                ReadPoint(skPoint, out double ex, out double ey, out double ez);
                double d2 = (px - ex) * (px - ex) + (py - ey) * (py - ey) + (pz - ez) * (pz - ez);
                return d2 < current ? d2 : current;
            }
            catch { return current; }
        }

        // ---- Wave C (5): sketch setup (reference plane + sketch-on-face) -----

        private const int SwRefPlaneConstraintDistance = 8;   // swRefPlaneReferenceConstraint_Distance
        // swRefPlaneReferenceConstraint_OptionFlip = 0x100. The previous value
        // here (64) was ..._Project — SW silently ignored it in a plane-offset
        // context, so negative offsets landed on the POSITIVE side (caught live
        // by the 2026-06 assembly campaign; ±40 produced identical planes).
        private const int SwRefPlaneOptionFlip = 256;

        /// <summary>Create a reference plane parallel to a default plane (offset_from)
        /// OR to a face addressed by centroid (face_centroid_mm), offset by a signed
        /// distance. Mirrors WinCom.create_reference_plane: select the parent
        /// reference, then FeatureManager.InsertRefPlane(Distance, offset_m, 0,0,0,0).
        /// Pass exactly ONE addressing mode; offset_mm must be nonzero.</summary>
        private object CreateReferencePlane(JObject a)
        {
            string offsetFrom = a.Value<string>("offset_from");
            double offsetMm = a.Value<double?>("offset_mm") ?? 0.0;
            double[] centroid = ReadVec(a["face_centroid_mm"]);

            bool hasPlane = offsetFrom != null;
            bool hasFace = centroid != null && centroid.Length > 0;
            if (hasPlane && hasFace)
                throw SwOpError.BadInput(
                    "Pass either offset_from OR face_centroid_mm, not both. offset_from anchors to a default plane; face_centroid_mm anchors to a face.");
            if (!hasPlane && !hasFace)
                throw SwOpError.BadInput(
                    "Must pass offset_from (default plane name) or face_centroid_mm ([x,y,z] from list_faces).");
            if (offsetMm == 0.0)
                throw SwOpError.BadInput(
                    "offset_mm must be nonzero (zero offset produces a plane coincident with the parent — redundant).");
            if (hasFace && centroid.Length != 3)
                throw SwOpError.BadInput(
                    $"face_centroid_mm must be a 3-element [x, y, z]; got {centroid.Length}.");

            IModelDoc2 model = ActivePart();
            try { model.ClearSelection2(true); } catch { }

            string parentLabel;
            if (hasPlane)
            {
                // Plane names are stored PER-DOCUMENT, not per-install.
                parentLabel = SelectPlaneByAnyName(model, offsetFrom);
                if (parentLabel == null)
                    throw SwOpError.Failed(
                        $"Could not select reference plane '{offsetFrom}' (tried its place in the tree and the raw name).");
            }
            else
            {
                FaceMatch m = FindFaceByCentroid(model, centroid);
                parentLabel = $"Face<{m.FaceIndex}>@{m.BodyName}";
                if (!SelectFaceMark0(model, m.Face))
                    throw SwOpError.Failed(
                        $"IEntity.Select4 returned False for the face at {Vec3(centroid)}. Reorient the SW view and retry, or pick a different face.");
            }

            // InsertRefPlane takes the distance as a MAGNITUDE; the side is the
            // OptionFlip constraint bit (0x100, see the constant above). A
            // negative distance is undefined (SW silently abs()'d it live:
            // "top, -10" landed at +10/0 and a cylinder built 20 mm off).
            // Decompose sign -> flip flag.
            double offsetM = MFromMm(Math.Abs(offsetMm));
            int constraint = SwRefPlaneConstraintDistance
                           | (offsetMm < 0 ? SwRefPlaneOptionFlip : 0);
            IFeatureManager fm = model.FeatureManager;
            IFeature newPlane;
            try { newPlane = fm.InsertRefPlane(constraint, offsetM, 0, 0.0, 0, 0.0) as IFeature; }
            catch (Exception e) { throw SwOpError.Failed($"InsertRefPlane failed: {e.Message}"); }
            if (newPlane == null)
                throw SwOpError.Failed(
                    "InsertRefPlane returned None. Common causes: the parent reference wasn't selected, the offset was mangled, or the face is non-planar.");

            string planeName; try { planeName = newPlane.Name; } catch { planeName = "Plane?"; }
            return new Dictionary<string, object>
            {
                ["name"] = planeName,
                ["parent_plane"] = parentLabel,
                ["offset_mm"] = offsetMm,
            };
        }

        /// <summary>Start a new sketch on a face addressed by its centroid. Mirrors
        /// WinCom.create_sketch_on_face: locate the IFace2 by centroid, select it
        /// (IEntity.Select4, Mark=0), InsertSketch, set the face origin (H2), and
        /// return the sketch-axis mapping (world dirs + projected origin) so the LLM
        /// doesn't have to guess the on-face coordinate frame.</summary>
        private object CreateSketchOnFace(JObject a)
        {
            IModelDoc2 model = ActivePart();
            ISketchManager sm = model.SketchManager;

            // `selector` (same closed schema as the single-call server tool) is
            // resolved HERE so an execute_batch op can target a face an earlier op
            // just created — the server can't pre-resolve it (it doesn't exist yet).
            Dictionary<string, object> selReport = null;
            double[] centroid;
            JObject selector = a["selector"] as JObject;
            if (selector != null)
            {
                JToken given = a["face_centroid_mm"];
                if (given != null && given.Type != JTokenType.Null)
                    throw SwOpError.BadInput(
                        "Do not combine `selector` with face_centroid_mm; use one.");
                List<Dictionary<string, object>> hits = ResolveFaceSelector(selector);
                if (hits.Count == 0)
                    throw SwOpError.Failed(
                        "The face selector matched no faces. Check geom/normal_axis/axis/area, or use list_faces to inspect.");
                if (hits.Count != 1)
                    throw SwOpError.Failed(
                        $"The selector matched {hits.Count} faces; a sketch needs EXACTLY one. Add pick:'first' or refine the filter (normal_axis/axis/area).");
                centroid = hits[0]["centroid_mm"] as double[];
                selReport = new Dictionary<string, object> { ["n"] = 1, ["sample_points_mm"] = new List<object> { centroid } };
            }
            else centroid = ReadVec(a["face_centroid_mm"]);
            if (centroid == null || centroid.Length != 3)
                throw SwOpError.BadInput(
                    $"face_centroid_mm must be a 3-element [x, y, z]; got {(centroid == null ? "null" : centroid.Length.ToString())}.");

            // Validate the face BEFORE touching sketch state (a bad centroid must not
            // close the user's open sketch as a side effect).
            FaceMatch m = FindFaceByCentroid(model, centroid);
            // An already-open sketch would make the InsertSketch toggle below CLOSE it
            // and report success — exit it first (mirrors CreateSketch), then re-find
            // the face: exiting can rebuild and stale the IFace2 pointer.
            string closedPrior = ExitActiveSketch(sm);
            if (closedPrior != null) m = FindFaceByCentroid(model, centroid);

            try { model.ClearSelection2(true); } catch { }
            if (!SelectFaceMark0(model, m.Face))
                throw SwOpError.Failed(
                    $"IEntity.Select4 returned False for the face at {Vec3(centroid)} (body={m.BodyName}, index={m.FaceIndex}). The face may be hidden or the view needs reorienting.");

            try { sm.InsertSketch(true); }
            catch (Exception e) { throw SwOpError.Failed($"Could not start the sketch on the face: {e.Message}"); }
            RequireSketchOpened(sm);

            _sketchOrigin = "face";

            // Face normal (planar faces only — mirrors list_faces) -> axis mapping.
            double[] normal = null;
            try
            {
                ISurface surf = m.Face.GetSurface() as ISurface;
                if (surf != null && TrySurf(surf, 0))
                {
                    double[] n = m.Face.Normal as double[];
                    if (n != null && n.Length >= 3) normal = new[] { n[0], n[1], n[2] };
                }
            }
            catch { }

            var result = new Dictionary<string, object>
            {
                ["name"] = OpenSketchName(model),
                ["face_centroid_mm"] = new[] { centroid[0], centroid[1], centroid[2] },
                ["body_name"] = m.BodyName,
                ["sketch_axis_mapping"] = MakeSketchAxisMapping(normal, centroid),
                ["sketch_active"] = true,
            };
            if (closedPrior != null) result["closed_prior_sketch"] = closedPrior;
            if (selReport != null) result["selector_matched"] = selReport;
            return result;
        }

        private static readonly string[] _FaceSelTopKeys = { "type", "filter", "sort", "pick", "scope" };
        private static readonly string[] _FaceSelFilterKeys = {
            "geom", "axis", "min_mm", "max_mm", "at_mm", "tol_mm", "normal_axis", "min_area_mm2", "max_area_mm2", "body",
        };

        /// <summary>Resolve a declarative FACE selector over ListFaces output — the
        /// in-add-in twin of solidworks.py::resolve_face_selector (same closed schema:
        /// filter geom/body/normal_axis/axis+at|min|max/area, sort x|y|z|area, pick).
        /// Selects among existing faces, never creates geometry.</summary>
        private List<Dictionary<string, object>> ResolveFaceSelector(JObject sel)
        {
            foreach (JProperty p in sel.Properties())
                if (Array.IndexOf(_FaceSelTopKeys, p.Name) < 0)
                    throw SwOpError.BadInput($"selector: unknown key '{p.Name}'.");
            if ((sel.Value<string>("type") ?? "face") != "face")
                throw SwOpError.BadInput("selector.type must be 'face' for face selection.");

            var faces = new List<Dictionary<string, object>>();
            foreach (object o in (List<object>)ListFaces(new JObject()))
                if (o is Dictionary<string, object> d) faces.Add(d);

            string scope = sel.Value<string>("scope");
            if (scope != null && scope.StartsWith("body:"))
            {
                string bn = scope.Substring(5);
                faces = faces.FindAll(f => (string)f["body_name"] == bn);
            }
            else if (scope != null && scope != "all")
                throw SwOpError.BadInput(
                    $"selector.scope invalid for faces: '{scope}' (use 'all' or 'body:<name>').");

            JObject flt = sel["filter"] as JObject ?? new JObject();
            foreach (JProperty p in flt.Properties())
                if (Array.IndexOf(_FaceSelFilterKeys, p.Name) < 0)
                    throw SwOpError.BadInput($"selector.filter: unknown key '{p.Name}'.");
            string geom = (flt.Value<string>("geom") ?? "any").ToLowerInvariant();
            if (geom != "any" && geom != "planar" && geom != "cylindrical" && geom != "conical" && geom != "spherical" && geom != "other")
                throw SwOpError.BadInput("selector.filter.geom invalid.");
            string fbody = flt.Value<string>("body");
            int axisIdx = AxisIndexOrThrow(flt.Value<string>("axis"), "selector.filter.axis", allowRadius: false);
            double? atMm = flt.Value<double?>("at_mm");
            double tolMm = flt.Value<double?>("tol_mm") ?? 0.5;
            double? minMm = flt.Value<double?>("min_mm");
            double? maxMm = flt.Value<double?>("max_mm");
            bool positional = atMm.HasValue || minMm.HasValue || maxMm.HasValue;
            if (positional && axisIdx < 0)
                throw SwOpError.BadInput(
                    "selector.filter has position key(s) but no 'axis'.");
            int naIdx = -1; double naSign = 0.0;
            string na = flt.Value<string>("normal_axis");
            if (na != null)
            {
                switch (na.ToLowerInvariant())
                {
                    case "+x": naIdx = 0; naSign = 1.0; break;
                    case "-x": naIdx = 0; naSign = -1.0; break;
                    case "+y": naIdx = 1; naSign = 1.0; break;
                    case "-y": naIdx = 1; naSign = -1.0; break;
                    case "+z": naIdx = 2; naSign = 1.0; break;
                    case "-z": naIdx = 2; naSign = -1.0; break;
                    default:
                        throw SwOpError.BadInput("selector.filter.normal_axis must be +x/-x/+y/-y/+z/-z.");
                }
            }
            double? minArea = flt.Value<double?>("min_area_mm2");
            double? maxArea = flt.Value<double?>("max_area_mm2");

            var matched = new List<Dictionary<string, object>>();
            foreach (var f in faces)
            {
                if (geom != "any" && (string)f["type"] != geom) continue;
                if (fbody != null && (string)f["body_name"] != fbody) continue;
                if (positional)
                {
                    double[] c = f["centroid_mm"] as double[];
                    if (c == null || c.Length <= axisIdx) continue;
                    double v = c[axisIdx];
                    if (atMm.HasValue && Math.Abs(v - atMm.Value) > tolMm) continue;
                    if (minMm.HasValue && v < minMm.Value) continue;
                    if (maxMm.HasValue && v > maxMm.Value) continue;
                }
                if (naIdx >= 0)
                {
                    double[] n = f["normal"] as double[];
                    if (n == null || n.Length <= naIdx || n[naIdx] * naSign < 0.9) continue;
                }
                if (minArea.HasValue || maxArea.HasValue)
                {
                    object ao = f["area_mm2"];
                    if (ao == null) continue;
                    double area = Convert.ToDouble(ao);
                    if (minArea.HasValue && area < minArea.Value) continue;
                    if (maxArea.HasValue && area > maxArea.Value) continue;
                }
                matched.Add(f);
            }

            JObject sort = sel["sort"] as JObject;
            if (sort != null)
            {
                string sdir = (sort.Value<string>("dir") ?? "asc").ToLowerInvariant();
                if (sdir != "asc" && sdir != "desc")
                    throw SwOpError.BadInput("selector.sort.dir must be asc/desc.");
                string saxis = (sort.Value<string>("axis") ?? "z").ToLowerInvariant();
                Func<Dictionary<string, object>, double> key;
                if (saxis == "area")
                    key = f => f["area_mm2"] != null ? Convert.ToDouble(f["area_mm2"]) : double.NegativeInfinity;
                else
                {
                    int si = AxisIndexOrThrow(saxis, "selector.sort.axis", allowRadius: false);
                    key = f => { double[] c = f["centroid_mm"] as double[]; return (c != null && c.Length > si) ? c[si] : double.NegativeInfinity; };
                }
                // Stable sort (List.Sort is not) so ties keep list_faces order, like Python's sorted().
                var ordered = sdir == "desc"
                    ? System.Linq.Enumerable.OrderByDescending(matched, key)
                    : System.Linq.Enumerable.OrderBy(matched, key);
                matched = System.Linq.Enumerable.ToList(ordered);
            }
            return PickItems(matched, sel["pick"]);
        }

        // ---- Wave C (5) helpers ----------------------------------------------

        private sealed class FaceMatch
        {
            public string BodyName;
            public int FaceIndex;
            public IFace2 Face;
        }

        /// <summary>Find the IFace2 whose GetBox-midpoint centroid (mm) matches within
        /// tolerance. Raises on no-match / ambiguous-match. Mirrors
        /// WinCom._find_face_by_centroid.</summary>
        private FaceMatch FindFaceByCentroid(IModelDoc2 model, double[] centroidMm, double toleranceMm = 0.01)
        {
            var matches = new List<FaceMatch>();
            var details = new List<string>();
            foreach (var kv in IterSolidBodies(model))
            {
                object facesRaw;
                try { facesRaw = kv.Value.GetFaces(); } catch { continue; }
                object[] faces = facesRaw as object[];
                if (faces == null) continue;
                for (int i = 0; i < faces.Length; i++)
                {
                    IFace2 face = faces[i] as IFace2;
                    if (face == null) continue;
                    double[] box;
                    try { box = face.GetBox() as double[]; } catch { continue; }
                    if (box == null || box.Length < 6) continue;
                    double cx = MmFromM((box[0] + box[3]) / 2.0);
                    double cy = MmFromM((box[1] + box[4]) / 2.0);
                    double cz = MmFromM((box[2] + box[5]) / 2.0);
                    double dx = cx - centroidMm[0], dy = cy - centroidMm[1], dz = cz - centroidMm[2];
                    double dist = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                    if (dist <= toleranceMm)
                    {
                        matches.Add(new FaceMatch { BodyName = kv.Key, FaceIndex = i, Face = face });
                        details.Add($"{kv.Key}.face[{i}] (dist={dist:F4}mm)");
                    }
                }
            }
            if (matches.Count == 0)
                throw SwOpError.Failed(
                    $"No face found within {toleranceMm} mm of centroid {Vec3(centroidMm)}. Re-run list_faces() to discover the current face centroids.");
            if (matches.Count > 1)
                throw SwOpError.Failed(
                    $"Centroid {Vec3(centroidMm)} matched multiple faces within {toleranceMm} mm: {string.Join(", ", details)}. Tighten the coordinate.");
            return matches[0];
        }

        /// <summary>Select a face at Mark=0 (the SW-default "act on this entity" mark),
        /// non-appending. Thin alias over SelectFaceAtMark (Select4 lives on IEntity,
        /// not IFace2, in this interop — see there).</summary>
        private bool SelectFaceMark0(IModelDoc2 model, IFace2 face) =>
            SelectFaceAtMark(model, face, 0, false);

        /// <summary>Parse a JSON array into a double[] (any length), or null.</summary>
        private static double[] ReadVec(JToken tok)
        {
            if (!(tok is JArray arr)) return null;
            var v = new double[arr.Count];
            for (int i = 0; i < arr.Count; i++) v[i] = arr[i].Value<double>();
            return v;
        }

        private static string Vec3(double[] v) =>
            v != null && v.Length >= 3 ? $"[{v[0]}, {v[1]}, {v[2]}]" : "[?]";

        /// <summary>sketch_axis_mapping dict for create_sketch_on_face, or null for a
        /// face with no known normal (non-planar). Pure math — mirrors
        /// _make_sketch_axis_mapping + its two sub-helpers in solidworks.py.</summary>
        private static Dictionary<string, object> MakeSketchAxisMapping(double[] faceNormal, double[] faceCentroid)
        {
            if (faceNormal == null) return null;
            ComputeSketchAxesFromNormal(faceNormal, out double[] sketchX, out double[] sketchY);
            double[] origin = ComputeSketchOriginWorld(faceNormal, faceCentroid);
            return new Dictionary<string, object>
            {
                ["sketch_x_world_direction"] = sketchX,
                ["sketch_y_world_direction"] = sketchY,
                ["sketch_origin_world_mm"] = origin,
            };
        }

        /// <summary>Sketch X/Y world unit vectors from a face normal, SW right-hand
        /// convention: sketch_X = normalize(worldY × n) (fallback worldX if degenerate),
        /// sketch_Y = normalize(n × sketch_X).</summary>
        private static void ComputeSketchAxesFromNormal(double[] n, out double[] sketchX, out double[] sketchY)
        {
            double nx = n[0], ny = n[1], nz = n[2];
            double cx = nz, cy = 0.0, cz = -nx;  // cross(worldY=(0,1,0), n)
            double cmag = Math.Sqrt(cx * cx + cy * cy + cz * cz);
            sketchX = cmag > 0.01 ? new[] { cx / cmag, cy / cmag, cz / cmag } : new[] { 1.0, 0.0, 0.0 };
            double sxx = sketchX[0], sxy = sketchX[1], sxz = sketchX[2];
            double[] sy = { ny * sxz - nz * sxy, nz * sxx - nx * sxz, nx * sxy - ny * sxx };
            double symag = Math.Sqrt(sy[0] * sy[0] + sy[1] * sy[1] + sy[2] * sy[2]);
            sketchY = symag > 0.0 ? new[] { sy[0] / symag, sy[1] / symag, sy[2] / symag } : sy;
        }

        /// <summary>Project the part origin (0,0,0) onto the face plane (normal n,
        /// point = face centroid): Q - (n·(Q-p0)) n, with Q=origin and unit n.</summary>
        private static double[] ComputeSketchOriginWorld(double[] n, double[] c)
        {
            double nx = n[0], ny = n[1], nz = n[2];
            double dot = -(nx * c[0] + ny * c[1] + nz * c[2]);  // n·(origin - centroid)
            return new[] { 0.0 - dot * nx, 0.0 - dot * ny, 0.0 - dot * nz };
        }

        // ---- Wave C (6): extrude_cut -----------------------------------------

        // swEndConditions_e values beyond the blind/through-all already declared.
        private const int SwEndCondUpToSurface = 4;
        private const int SwEndCondOffsetFromSurface = 5;
        private const int SwEndCondMidPlane = 6;     // D1 = TOTAL depth, split equally
        private const int SwEndCondUpToBody = 7;
        private const int SwEndCondThroughAllBoth = 9;
        private const int SwEndCondUpToNext = 11;
        private const int SwMarkRefGeometry = 32;    // FeatureCut4 end-condition reference
        private const int SwMarkFeatureScopeBody = 8;  // target_bodies pre-select (verified Mark=8, not 1)

        private static readonly Dictionary<string, int> CutEndConditionToT1 = new Dictionary<string, int>
        {
            ["blind"] = SwEndCondBlind,
            ["through_all"] = SwEndCondThroughAll,
            ["through_all_both"] = SwEndCondThroughAllBoth,
            ["mid_plane"] = SwEndCondMidPlane,
            ["up_to_next"] = SwEndCondUpToNext,
            ["up_to_surface"] = SwEndCondUpToSurface,
            ["offset_from_surface"] = SwEndCondOffsetFromSurface,
            ["up_to_body"] = SwEndCondUpToBody,
        };
        private static readonly HashSet<string> CutReferenceEndConditions =
            new HashSet<string> { "up_to_surface", "offset_from_surface", "up_to_body" };
        private static readonly HashSet<string> CutEndConditionsRequiringDepth =
            new HashSet<string> { "blind", "mid_plane", "offset_from_surface" };

        /// <summary>Exit the active sketch and cut material with it. Mirrors
        /// WinCom.extrude_cut: end_condition -> T1; reference end conditions
        /// (up_to_surface/offset_from_surface/up_to_body) pre-select the reference
        /// at Mark=32; target_bodies restrict Feature Scope at Mark=8; the cut Dir
        /// flips for face-anchored sketches (origin tracked across backends, injected
        /// by the client). Single FeatureCut4 call (Sd=True; T1 carries mid-plane /
        /// through-both semantics).</summary>
        private object ExtrudeCut(JObject a)
        {
            double depthMm = a.Value<double?>("depth_mm") ?? 0.0;
            string endCondition = a.Value<string>("end_condition") ?? "blind";
            string referenceName = a.Value<string>("reference_name");
            bool offsetReverse = a.Value<bool?>("offset_reverse") ?? false;
            bool reverseDirection = a.Value<bool?>("reverse_direction") ?? false;
            string startCondition = a.Value<string>("start_condition") ?? "sketch_plane";
            double startOffsetMm = a.Value<double?>("start_offset_mm") ?? 0.0;
            bool startFlip = a.Value<bool?>("start_flip") ?? false;
            string injectedOrigin = a.Value<string>("sketch_origin");  // client-owned origin (H2)
            List<string> targetBodies = null;
            if (a["target_bodies"] is JArray tbArr)
            {
                targetBodies = new List<string>();
                foreach (JToken t in tbArr) targetBodies.Add(t.Value<string>());
            }

            IModelDoc2 model = ActivePart();
            List<string> availableBodies = ListBodyNames(model);

            // ---- validation (mirror _validate_extrude_cut_args) ----
            if (!CutEndConditionToT1.ContainsKey(endCondition))
                throw SwOpError.BadInput(
                    $"end_condition must be one of [{ValidCutConditions()}]; got '{endCondition}'.");
            if (CutEndConditionsRequiringDepth.Contains(endCondition) && depthMm <= 0)
                throw SwOpError.BadInput(
                    $"depth_mm must be positive for end_condition='{endCondition}'; got {depthMm}.");
            if (CutReferenceEndConditions.Contains(endCondition))
            {
                if (string.IsNullOrEmpty(referenceName))
                    throw SwOpError.BadInput(
                        $"reference_name is required for end_condition='{endCondition}'.");
            }
            else if (referenceName != null)
                throw SwOpError.BadInput(
                    $"reference_name is not used by end_condition='{endCondition}'; pass null.");
            if (startCondition != "sketch_plane" && startCondition != "offset")
                throw SwOpError.BadInput(
                    $"start_condition must be 'sketch_plane' or 'offset'; got '{startCondition}'.");
            if (startCondition == "offset" && startOffsetMm <= 0)
                throw SwOpError.BadInput(
                    $"start_offset_mm must be positive for start_condition='offset'; got {startOffsetMm}.");
            if (targetBodies != null)
            {
                if (targetBodies.Count == 0)
                    throw SwOpError.BadInput(
                        "target_bodies must be a non-empty list, or None for SolidWorks' default auto-select.");
                var missing = new List<string>();
                foreach (string b in targetBodies) if (!availableBodies.Contains(b)) missing.Add(b);
                if (missing.Count > 0)
                    throw SwOpError.BadInput(
                        $"target_bodies references unknown bodies: {string.Join(", ", missing)}. Available: {string.Join(", ", availableBodies)}.");
            }

            int t1 = CutEndConditionToT1[endCondition];
            double d1M = CutEndConditionsRequiringDepth.Contains(endCondition) ? MFromMm(depthMm) : 0.0;

            ISketchManager sm = model.SketchManager;
            // Capture the active sketch name BEFORE exit (best-effort; reference
            // end conditions re-select it at Mark=0 since IEntity.Select4 wipes it).
            string sketchName = null;
            try
            {
                ISketch active = sm.ActiveSketch;
                if (active != null) { IFeature f = active as IFeature; if (f != null) sketchName = f.Name; }
            }
            catch { }
            if (string.IsNullOrEmpty(sketchName))
            {
                string last = LastSketchName(model);
                if (!string.IsNullOrEmpty(last) && last != "Sketch?") sketchName = last;
            }

            // Exit the sketch (toggle). Do NOT ClearSelection — the just-exited
            // sketch stays at Mark=0 as the cut profile FeatureCut4 reads.
            bool sketchWasExited = false;
            try { sm.InsertSketch(true); sketchWasExited = true; } catch { }
            // Re-enter on failure, then read the LIVE sketch_state (never assume it).
            string stateNote = null;
            void ReEnter()
            {
                if (sketchWasExited) { try { sm.InsertSketch(true); } catch { } }
                SketchStateNote(sm, sketchName, out stateNote);
            }

            // Pre-select reference geometry (Mark=32) for reference end conditions.
            if (CutReferenceEndConditions.Contains(endCondition))
            {
                string refType = InferReferenceType(endCondition, referenceName);
                if ((refType == "PLANE" || refType == "FACE") && sketchName != null)
                {
                    // IEntity.Select4 wipes the implicit Mark=0 sketch; re-seat it first.
                    try { model.ClearSelection2(true); } catch { }
                    ReselectSketchAtMark0(model, sketchName);
                }
                bool okRef;
                if (refType == "SOLIDBODY")
                    okRef = SelectBodyWithMark(model, referenceName, SwMarkRefGeometry);
                else if (refType == "PLANE")
                    okRef = SelectRefPlaneWithMark(model, referenceName, SwMarkRefGeometry);
                else
                {
                    okRef = SelectFaceWithMark(model, referenceName, SwMarkRefGeometry);
                    // SW treats refplanes interchangeably with faces for up-to/offset-surface.
                    if (!okRef && (endCondition == "up_to_surface" || endCondition == "offset_from_surface"))
                        okRef = SelectRefPlaneWithMark(model, referenceName, SwMarkRefGeometry);
                }
                if (!okRef)
                {
                    SketchStateNote(sm, sketchName, out string refNote);
                    throw SwOpError.Failed(
                        $"Could not select reference '{referenceName}' for end_condition='{endCondition}'. Names are locale- and modeling-order-sensitive; copy verbatim from get_active_part_info. {refNote}");
                }
            }

            // Pre-select target bodies (Mark=8) when restricted Feature Scope requested.
            bool useAutoSelect = true;
            if (targetBodies != null && targetBodies.Count > 0)
            {
                foreach (string bodyName in targetBodies)
                {
                    if (!SelectBodyWithMark(model, bodyName, SwMarkFeatureScopeBody))
                    {
                        SketchStateNote(sm, sketchName, out string tbNote);
                        throw SwOpError.Failed(
                            $"Could not select solid body '{bodyName}' for Feature Scope (target_bodies). {tbNote}");
                    }
                }
                useAutoSelect = false;
            }

            // Dir: face-anchored sketches flip the default (both produce "cut INTO
            // body"); reverse_direction XORs it. Origin = client-injected (authoritative
            // across backends) else this add-in's own field.
            string origin = injectedOrigin ?? _sketchOrigin;
            bool faceAnchored = origin == "face";
            bool defaultDir = !faceAnchored;
            bool dirArg = defaultDir != reverseDirection;

            // Start condition: 'offset' begins the cut startOffsetMm off the sketch
            // plane so a sketch on a real outer face can carve a mid-body band.
            int t0 = startCondition == "offset" ? SwStartOffset : SwStartSketchPlane;
            double startOffsetM = startCondition == "offset" ? startOffsetMm * MetersPerMm : 0.0;

            IFeatureManager fm = model.FeatureManager;
            IFeature newFeat;
            string flippedNote = null;
            IFeature Cut(bool dir) => fm.FeatureCut4(
                    true,            // Sd: single call (T1 carries mid-plane/through-both)
                    false,           // Flip: keep DEFAULT side (cut INSIDE the profile)
                    dir,             // Dir
                    t1,              // T1
                    SwEndCondBlind,  // T2 (ignored, Sd=true)
                    d1M,             // D1
                    d1M,             // D2 (ignored)
                    false, false,    // Dchk1, Dchk2
                    false, false,    // Ddir1, Ddir2
                    0.0, 0.0,        // Dang1, Dang2
                    offsetReverse, false,  // OffsetReverse1, OffsetReverse2
                    false, false,    // TranslateSurface1, TranslateSurface2
                    false,           // NormalCut (sheet metal only)
                    true,            // UseFeatScope
                    useAutoSelect,   // UseAutoSelect (false when target_bodies pre-selected)
                    false,           // AssemblyFeatureScope
                    false,           // AutoSelectComponents
                    false,           // PropagateFeatureToParts
                    t0,              // T0: start condition (sketch plane / offset)
                    startOffsetM,    // StartOffset (m)
                    startFlip,       // FlipStartOffset
                    true);           // OptimizeGeometry
            try
            {
                newFeat = Cut(dirArg);
                if (newFeat == null
                    && (endCondition == "blind" || endCondition == "through_all" || endCondition == "up_to_next")
                    && ReselectAfterRefusal(model, sketchName, targetBodies))
                {
                    // No material on that side. A cut that removes nothing is never meant, so
                    // the other side is tried, and the result says so. Mirrors WinCom.
                    newFeat = Cut(!dirArg);
                    if (newFeat != null)
                        flippedNote = "There was no material on the requested side of the sketch, so the cut goes " +
                            $"the other way (as reverse_direction={(reverseDirection ? "False" : "True")}).";
                }
            }
            catch (Exception e)
            {
                ReEnter();
                throw SwOpError.Failed(
                    $"Could not perform the cut-extrude operation: {e.Message}. {stateNote}");
            }
            if (newFeat == null)
            {
                ReEnter();
                throw SwOpError.Failed(
                    $"The cut-extrude produced no geometry. Likely causes: (1) wrong direction — retry with reverse_direction=true; (2) the sketch is empty, open, self-intersecting, or has several contours; (3) the profile does not intersect material in the cut path. {stateNote}");
            }

            _sketchOrigin = null;  // sketch consumed
            string featName; try { featName = newFeat.Name; } catch { featName = "Cut-Extrude?"; }
            var cutOut = new Dictionary<string, object>
            {
                ["name"] = featName,
                ["type"] = "cut_extrude",
                ["dimensions"] = new Dictionary<string, object> { ["D1"] = depthMm },
            };
            if (flippedNote != null) cutOut["note"] = flippedNote;
            return cutOut;
        }

        /// <summary>Select a refused cut's inputs again; false if that is not possible.</summary>
        private bool ReselectAfterRefusal(IModelDoc2 model, string sketchName, List<string> targetBodies)
        {
            if (string.IsNullOrEmpty(sketchName)) return false;
            try
            {
                model.ClearSelection2(true);
                if (!ReselectSketchAtMark0(model, sketchName)) return false;
                return targetBodies == null
                    || targetBodies.TrueForAll(b => SelectBodyWithMark(model, b, SwMarkFeatureScopeBody));
            }
            catch { return false; }  // the original refusal is reported
        }

        // ---- Wave C (6) helpers ----------------------------------------------

        private static string ValidCutConditions()
        {
            var keys = new List<string>(CutEndConditionToT1.Keys);
            keys.Sort();
            return string.Join(", ", keys);
        }

        /// <summary>Pick the reference Type for a cut reference: up_to_body=>SOLIDBODY;
        /// surface conditions => PLANE if the name looks like a refplane, else FACE
        /// (the caller retries PLANE on FACE-selection failure). Mirrors
        /// _infer_reference_type + the PLANE branch of _entity_type_hint.</summary>
        private static string InferReferenceType(string endCondition, string referenceName)
        {
            if (endCondition == "up_to_body") return "SOLIDBODY";
            string head = (referenceName ?? "").Split('@')[0].Trim().ToLowerInvariant();
            bool plane = head.StartsWith("plane")
                || head == "front plane" || head == "top plane" || head == "right plane";
            return plane ? "PLANE" : "FACE";
        }

        /// <summary>Select a solid body by name at a Mark (IBody2.Select2 + SelectData).
        /// Used for up_to_body references (Mark=32) and target_bodies (Mark=8).</summary>
        private bool SelectBodyWithMark(IModelDoc2 model, string bodyName, int mark)
        {
            IBody2 target = null;
            foreach (var kv in IterSolidBodies(model))
                if (kv.Key == bodyName) { target = kv.Value; break; }
            if (target == null) return false;
            SelectData sd = MakeSelectData(model, mark);
            if (sd == null) return false;
            try { return target.Select2(true, sd); } catch { return false; }
        }

        /// <summary>Select a reference plane (default-plane alias resolved, or a
        /// user plane by name) at a Mark: resolve the IFeature, cast its specific
        /// feature to IEntity, Select4. Mirrors _select_refplane_with_mark (the
        /// pywin32 GetSpecificFeature2 InvokeTypes dance is a plain typed call here).</summary>
        private bool SelectRefPlaneWithMark(IModelDoc2 model, string planeName, int mark)
        {
            List<string> names = PlaneCandidates(model, planeName);
            IFeature target = null;
            foreach (IFeature f in IterFeatures(model))
            {
                try { if (names.Contains(f.Name)) { target = f; break; } } catch { }
            }
            if (target == null) return false;
            object specific;
            try { specific = target.GetSpecificFeature2(); } catch { return false; }
            IEntity ent = specific as IEntity;
            if (ent == null) return false;
            SelectData sd = MakeSelectData(model, mark);
            if (sd == null) return false;
            try { return ent.Select4(true, sd); } catch { return false; }
        }

        /// <summary>Select a face by name at a Mark: faces have no IFeature wrapper,
        /// so look the face up via SelectByID2(FACE) (append, Mark=0), pull the most
        /// recently selected IEntity from the SelectionMgr, then Select4 with the real
        /// Mark. Mirrors _select_face_with_mark.</summary>
        private bool SelectFaceWithMark(IModelDoc2 model, string faceName, int mark)
        {
            ModelDocExtension ext = model.Extension;
            if (!ext.SelectByID2(faceName, "FACE", 0, 0, 0, true, 0, null, 0)) return false;
            ISelectionMgr selMgr = model.SelectionManager as ISelectionMgr;
            if (selMgr == null) return false;
            object faceRaw;
            try
            {
                int count = selMgr.GetSelectedObjectCount2(-1);
                faceRaw = selMgr.GetSelectedObject6(count, -1);
            }
            catch { return false; }
            IEntity ent = faceRaw as IEntity;
            if (ent == null) return false;
            SelectData sd = MakeSelectData(model, mark);
            if (sd == null) return false;
            try { return ent.Select4(true, sd); } catch { return false; }
        }

        /// <summary>Append the named sketch to the selection at Mark=0 via
        /// IFeature.Select2 (mark is a literal int here — no Mark-slip). Restores the
        /// cut profile that a reference IEntity.Select4 wiped. Mirrors
        /// _reselect_sketch_at_mark0.</summary>
        private bool ReselectSketchAtMark0(IModelDoc2 model, string sketchName) =>
            SelectFeatureByName(model, sketchName, 0);

        /// <summary>Select a reference (plane alias resolved; fall back to raw name as
        /// PLANE then AXIS) carrying the given append flag at Mark=0.</summary>
        private static bool SelectRef(IModelDoc2 model, string name, bool append)
        {
            ModelDocExtension ext = model.Extension;
            foreach (string nm in PlaneCandidates(model, name))
                if (ext.SelectByID2(nm, "PLANE", 0, 0, 0, append, 0, null, 0)) return true;
            return ext.SelectByID2(name, "AXIS", 0, 0, 0, append, 0, null, 0);
        }

        private static List<string> ListFeatureNames(IModelDoc2 model)
        {
            var names = new List<string>();
            foreach (IFeature f in IterFeatures(model)) names.Add(SafeName(f));
            return names;
        }

        // ---- Wave D (1): edge features (chamfer + fillet) --------------------

        // swFeatureFilletOptions_e bit flags (mirror solidworks.py _SW_FILLET_OPTIONS_*):
        // 195 = propagate-to-tangent + uniform radius + keep features; 194 drops the
        // tangent-propagation bit. Verified live on the COM path to match the SW UI default.
        private const int SwFilletOptionsDefault = 195;
        private const int SwFilletOptionsNoTangentProp = 194;
        private const int SwFilletTypeSimple = 0;   // swFeatureFilletType_e simple constant-radius
        private const double EdgeMatchTolMm = 0.01; // tight enough for machined parts, loose enough for float drift

        private struct CircleAddr { public double[] CenterMm; public double RadiusMm; }
        private struct EdgeIndexAddr { public string BodyName; public int Index; }

        /// <summary>One solid-body edge plus the addressing fields list_edges exposes.</summary>
        private sealed class EdgeRec
        {
            public string Body;
            public int Index;          // per-body, matching list_edges' reported index
            public IEdge Edge;
            public double[] MidMm;     // point on the edge half way along it (mm), or null if unreadable
            public double LengthMm;    // length along the curve (mm)
            public bool IsCircle;
            public double[] CenterMm;  // circle center (mm), or null
            public double RadiusMm;    // circle radius (mm) when IsCircle
            public string Type = "other";  // "line" | "circle" | "other" (for selector geom filter)

            // Point a selector reasons about: a circle's center, else the midpoint.
            public double[] RepPoint { get { return CenterMm != null ? CenterMm : MidMm; } }

            // Geometry signature for "new since the previous op" diffing (scope:new /
            // last_feature). Rounded to microns so the same edge maps to the same key.
            // InvariantCulture + ';' separator: the SW UI thread inherits the OS
            // locale, and a comma DECIMAL separator would collide with a comma
            // FIELD separator and alias distinct edges (e.g. 1.5,2,3 vs 1,5.2,3).
            public string Sig()
            {
                var inv = System.Globalization.CultureInfo.InvariantCulture;
                double[] p = RepPoint;
                string pk = p != null && p.Length >= 3
                    ? Math.Round(p[0], 3).ToString("R", inv) + ";"
                      + Math.Round(p[1], 3).ToString("R", inv) + ";"
                      + Math.Round(p[2], 3).ToString("R", inv)
                    : "?";
                return Type + "|" + pk + "|"
                    + (IsCircle ? Math.Round(RadiusMm, 3) : 0.0).ToString("R", inv);
            }
        }

        /// <summary>Chamfer one or more edges (distance-angle, default 45°). Mirrors
        /// WinComSolidWorksClient.chamfer: edges pre-selected at Mark=1, then
        /// IModelDoc2.FeatureChamfer(Width, Angle, Flip) — void, so success is detected
        /// by feature-tree-diff (same as InsertAxis2). The typed interop exposes
        /// FeatureChamfer directly, so the DISPID-65583 InvokeTypes the COM driver needs
        /// is unnecessary here.</summary>
        private object Chamfer(JObject a)
        {
            double distanceMm = a.Value<double?>("distance_mm") ?? 0.0;
            double angleDeg = a.Value<double?>("angle_deg") ?? 45.0;
            bool flip = a.Value<bool?>("flip") ?? false;
            if (distanceMm <= 0)
                throw SwOpError.BadInput($"distance_mm must be positive; got {distanceMm}.");
            if (!(angleDeg > 0 && angleDeg < 90))
                throw SwOpError.BadInput($"angle_deg must be in (0, 90); got {angleDeg}.");

            IModelDoc2 model = ActivePart();
            List<EdgeRec> selRecs;
            List<IEdge> edges = ResolveEdgesForFeature(model, a, out selRecs);
            List<double[]> wanted = EdgeMidpoints(edges);

            try { model.ClearSelection2(true); } catch { }
            foreach (IEdge edge in edges)
                if (!SelectEdgeWithMark(model, edge, 1))
                    throw SwOpError.Failed(
                        "Failed to select an edge at Mark=1 for chamfer (IEntity.Select4 returned False).");

            var before = new HashSet<string>(ListFeatureNames(model));
            try { model.FeatureChamfer(distanceMm * MetersPerMm, angleDeg * Math.PI / 180.0, flip); }
            catch (Exception e) { throw SwOpError.Failed($"FeatureChamfer failed: {e.Message}"); }

            string featName = null;
            foreach (string n in ListFeatureNames(model)) if (!before.Contains(n)) featName = n;  // last new feature
            if (featName == null)
                throw SwOpError.Failed(
                    "FeatureChamfer produced no new feature. Likely causes: (1) the selected edges weren't recognized at Mark=1; (2) the chamfer dimensions exceed adjacent edge lengths (SW silently rejects).");

            var chamferOut = new Dictionary<string, object>
            {
                ["name"] = featName,
                ["type"] = "chamfer",
                ["dimensions"] = new Dictionary<string, object> { ["D1"] = distanceMm, ["A1"] = angleDeg },
            };
            if (selRecs != null) chamferOut["selector_matched"] = SelectorMatchedReport(selRecs);
            string note = SkippedEdgesNote(model, wanted);
            if (note != null) chamferOut["note"] = note;
            return chamferOut;
        }

        /// <summary>Fillet (round) one or more edges — constant radius. Mirrors
        /// WinComSolidWorksClient.fillet: edges at Mark=1, then
        /// IFeatureManager.FeatureFillet3(Options, R1, R2, Rho, Ftyp, OverflowType,
        /// ConicRhoType, + 7 array args) → IFeature. Constant radius = all 7 trailing
        /// arrays null; the typed interop takes null directly (no VT_VARIANT hack the
        /// COM late-binding path needed).</summary>
        private object Fillet(JObject a)
        {
            double radiusMm = a.Value<double?>("radius_mm") ?? 0.0;
            bool tangentProp = a.Value<bool?>("tangent_propagation") ?? true;
            if (radiusMm <= 0)
                throw SwOpError.BadInput($"radius_mm must be positive; got {radiusMm}.");

            IModelDoc2 model = ActivePart();
            List<EdgeRec> selRecs;
            List<IEdge> edges = ResolveEdgesForFeature(model, a, out selRecs);
            List<double[]> wanted = EdgeMidpoints(edges);

            try { model.ClearSelection2(true); } catch { }
            foreach (IEdge edge in edges)
                if (!SelectEdgeWithMark(model, edge, 1))
                    throw SwOpError.Failed(
                        "Failed to select an edge at Mark=1 for fillet (IEntity.Select4 returned False).");

            double radiusM = radiusMm * MetersPerMm;
            int options = tangentProp ? SwFilletOptionsDefault : SwFilletOptionsNoTangentProp;
            IFeatureManager fm = model.FeatureManager;
            object featRaw;
            try
            {
                featRaw = fm.FeatureFillet3(
                    options, radiusM, radiusM, 0.0,
                    SwFilletTypeSimple, 0, 0,            // Ftyp=Simple, OverflowType, ConicRhoType
                    null, null, null, null, null, null, null);  // 7 array args — null for constant radius
            }
            catch (Exception e) { throw SwOpError.Failed($"FeatureFillet3 failed: {e.Message}"); }

            IFeature feat = featRaw as IFeature;
            if (feat == null)
                throw SwOpError.Failed(
                    "FeatureFillet3 returned None. Likely causes: (1) the selected edges weren't recognized at Mark=1; (2) the fillet radius exceeds adjacent edge lengths (SW silently rejects); (3) two selected edges are tangent-discontinuous and tangent_propagation=True can't bridge them.");

            string name = SafeName(feat);
            if (string.IsNullOrEmpty(name)) name = "Fillet?";
            var filletOut = new Dictionary<string, object>
            {
                ["name"] = name,
                ["type"] = "fillet",
                ["dimensions"] = new Dictionary<string, object> { ["R1"] = radiusMm },
            };
            if (selRecs != null) filletOut["selector_matched"] = SelectorMatchedReport(selRecs);
            string note = SkippedEdgesNote(model, wanted);
            int made = 0;
            try { made = feat.GetFaceCount(); } catch { }
            if (tangentProp && made > edges.Count)
                note = (note == null ? "" : note + " ") +
                    $"{made} faces were rounded for {edges.Count} edge(s): the round ran on along smoothly joined " +
                    "edges, or made corner patches. If an edge must stay sharp, undo and pass tangent_propagation=false.";
            if (note != null) filletOut["note"] = note;
            return filletOut;
        }

        // ---- Wave D (1) helpers ----------------------------------------------

        private static List<double[]> EdgeMidpoints(List<IEdge> edges)
        {
            var points = new List<double[]>();
            foreach (IEdge e in edges)
                if (TryEdgeMidpoint(e, out double[] mid, out _, out _)) points.Add(mid);
            return points;
        }

        /// <summary>SolidWorks can skip some of the edges and still report success (one
        /// feature works on one body). Mirrors solidworks.py::_skipped_note.</summary>
        private static string SkippedEdgesNote(IModelDoc2 model, List<double[]> wanted)
        {
            List<EdgeRec> snap = SnapshotEdges(model);
            List<double[]> left = wanted.FindAll(
                p => snap.Exists(r => r.MidMm != null && DistMm(r.MidMm, p) <= EdgeMatchTolMm));
            if (left.Count == 0) return null;
            var inv = System.Globalization.CultureInfo.InvariantCulture;
            string shown = string.Join(", ", left.GetRange(0, Math.Min(5, left.Count)).ConvertAll(
                p => "[" + string.Join(", ", Array.ConvertAll(p, v => Math.Round(v, 3).ToString(inv))) + "]"));
            return $"SolidWorks skipped {left.Count} of {wanted.Count} requested edges; still sharp, by midpoint: " +
                $"{shown}{(left.Count > 5 ? " ..." : "")}. One feature works on one body: do the others in their own " +
                "call, or try a smaller size.";
        }

        /// <summary>Parse + validate the three edge-addressing modes from the JSON args
        /// (mirrors _validate_edge_addressing). The two CONTENT paths (line midpoints +
        /// circle center/radius) MAY combine; the FRAGILE index path is mutually
        /// exclusive with everything; at least one path is required. Bad input raises
        /// ValueError (BadInput) to match the Python contract.</summary>
        private static void ParseEdgeAddressing(
            JObject a, out double[][] midpoints, out CircleAddr[] circles, out EdgeIndexAddr[] indices)
        {
            JArray mpArr = a["edge_midpoints_mm"] as JArray;
            JArray ecArr = a["edge_circles"] as JArray;
            JArray ixArr = a["edge_indices"] as JArray;
            bool hasMid = mpArr != null && mpArr.Count > 0;
            bool hasCirc = ecArr != null && ecArr.Count > 0;
            bool hasIdx = ixArr != null && ixArr.Count > 0;

            if (hasIdx && (hasMid || hasCirc))
                throw SwOpError.BadInput(
                    "edge_indices (the fragile, non-durable index path) cannot be combined with edge_midpoints_mm or edge_circles. Use the content-based paths together, or edge_indices alone.");
            if (!hasMid && !hasCirc && !hasIdx)
                throw SwOpError.BadInput(
                    "Must pass at least one of edge_midpoints_mm (line edges), edge_circles (circular edges), or edge_indices (any edge, fragile fallback).");

            var mids = new List<double[]>();
            if (hasMid)
                for (int i = 0; i < mpArr.Count; i++)
                {
                    JArray p = mpArr[i] as JArray;
                    if (p == null || p.Count != 3)
                        throw SwOpError.BadInput(
                            $"edge_midpoints_mm[{i}] must be a 3-element [x, y, z] list.");
                    mids.Add(new[] { (double)p[0], (double)p[1], (double)p[2] });
                }
            midpoints = mids.ToArray();

            var circs = new List<CircleAddr>();
            if (hasCirc)
                for (int i = 0; i < ecArr.Count; i++)
                {
                    JObject ec = ecArr[i] as JObject;
                    if (ec == null || ec["center_mm"] == null || ec["radius_mm"] == null)
                        throw SwOpError.BadInput(
                            $"edge_circles[{i}] must be a dict with 'center_mm' and 'radius_mm'.");
                    JArray ctr = ec["center_mm"] as JArray;
                    if (ctr == null || ctr.Count != 3)
                        throw SwOpError.BadInput(
                            $"edge_circles[{i}]['center_mm'] must be a 3-element [x, y, z] list.");
                    double rr = (double)ec["radius_mm"];
                    if (rr <= 0)
                        throw SwOpError.BadInput(
                            $"edge_circles[{i}]['radius_mm'] must be a positive number; got {rr}.");
                    circs.Add(new CircleAddr { CenterMm = new[] { (double)ctr[0], (double)ctr[1], (double)ctr[2] }, RadiusMm = rr });
                }
            circles = circs.ToArray();

            var idxs = new List<EdgeIndexAddr>();
            if (hasIdx)
                for (int i = 0; i < ixArr.Count; i++)
                {
                    JObject ix = ixArr[i] as JObject;
                    if (ix == null || ix["body_name"] == null || ix["index"] == null)
                        throw SwOpError.BadInput(
                            $"edge_indices[{i}] must be a dict with 'body_name' and 'index'.");
                    string bn = (string)ix["body_name"];
                    if (string.IsNullOrEmpty(bn))
                        throw SwOpError.BadInput(
                            $"edge_indices[{i}]['body_name'] must be a non-empty string.");
                    if (ix["index"].Type != JTokenType.Integer || (int)ix["index"] < 0)
                        throw SwOpError.BadInput(
                            $"edge_indices[{i}]['index'] must be a non-negative int.");
                    idxs.Add(new EdgeIndexAddr { BodyName = bn, Index = (int)ix["index"] });
                }
            indices = idxs.ToArray();
        }

        /// <summary>Resolve all three edge-addressing modes to IEdge handles, mirroring
        /// _resolve_feature_edges + _find_edge_by_{midpoint,circle,index}. Additive:
        /// midpoints and circles combine; indices is mutually exclusive (the parser
        /// enforces it). Resolved up-front so a bad address raises (SolidWorksError)
        /// BEFORE any selection state is touched. One snapshot of the body/edge
        /// topology serves every match (numbered per-body, matching list_edges).</summary>
        private List<IEdge> ResolveFeatureEdges(
            IModelDoc2 model, double[][] midpoints, CircleAddr[] circles, EdgeIndexAddr[] indices)
        {
            List<EdgeRec> snap = SnapshotEdges(model);
            var resolved = new List<IEdge>();
            foreach (double[] mp in midpoints) resolved.Add(FindEdgeByPoint(snap, mp));
            foreach (CircleAddr ec in circles) resolved.Add(FindEdgeByCircle(snap, ec));
            foreach (EdgeIndexAddr ix in indices) resolved.Add(FindEdgeByIndex(snap, ix));
            return resolved;
        }

        /// <summary>Snapshot every solid-body edge with the addressing fields list_edges
        /// exposes: per-body index, midpoint and length (mm), and circle center/radius (mm).
        /// Numbered per body so an edge_indices index lines up with what list_edges
        /// reported. Shares the IterSolidBodies/GetEdges walk with ListEdges.</summary>
        private static List<EdgeRec> SnapshotEdges(IModelDoc2 model)
        {
            var recs = new List<EdgeRec>();
            foreach (var kv in IterSolidBodies(model))
            {
                object edgesRaw;
                try { edgesRaw = kv.Value.GetEdges(); } catch { continue; }
                object[] edges = edgesRaw as object[];
                if (edges == null) continue;
                for (int i = 0; i < edges.Length; i++)
                {
                    IEdge edge = edges[i] as IEdge;
                    if (edge == null) continue;
                    var rec = new EdgeRec { Body = kv.Key, Index = i, Edge = edge };

                    if (TryEdgeMidpoint(edge, out double[] mid, out double length, out _))
                    {
                        rec.MidMm = mid;
                        rec.LengthMm = length;
                    }

                    try
                    {
                        ICurve curve = edge.GetCurve() as ICurve;
                        if (curve != null)
                        {
                            bool isLine = false;
                            try { isLine = curve.IsLine(); } catch { }
                            if (isLine) rec.Type = "line";
                            bool isCircle = false;
                            try { isCircle = curve.IsCircle(); } catch { }
                            if (isCircle)
                            {
                                rec.Type = "circle";
                                double[] cp = curve.CircleParams as double[];  // [Cx,Cy,Cz,Ax,Ay,Az,R] in meters
                                if (cp != null && cp.Length >= 7)
                                {
                                    rec.IsCircle = true;
                                    rec.CenterMm = new[] { MmFromM(cp[0]), MmFromM(cp[1]), MmFromM(cp[2]) };
                                    rec.RadiusMm = MmFromM(cp[6]);
                                }
                            }
                        }
                    }
                    catch { }

                    recs.Add(rec);
                }
            }
            return recs;
        }

        // ---- Phase 3b: declarative selectors resolved in-add-in (in-batch) ----

        /// <summary>True if any op in the batch carries a selector with
        /// scope:new/last_feature — the only case that needs the per-op edge
        /// snapshot (Select.LAST/NEW). Avoids the snapshot cost otherwise.</summary>
        private static bool BatchNeedsScopeTracking(JArray ops)
        {
            foreach (JToken t in ops)
            {
                JObject sel = (t as JObject)?["args"] as JObject;
                string scope = (sel?["selector"] as JObject)?.Value<string>("scope");
                if (scope == "new" || scope == "last_feature") return true;
            }
            return false;
        }

        /// <summary>Geometry-signature set of the active part's edges right now —
        /// the baseline for "edges created since" diffing (scope:new).</summary>
        private HashSet<string> SnapshotEdgeSigs()
        {
            var set = new HashSet<string>();
            try
            {
                IModelDoc2 m = _sw.ActiveDoc as IModelDoc2;
                if (m == null) return set;
                foreach (EdgeRec r in SnapshotEdges(m)) set.Add(r.Sig());
            }
            catch { }
            return set;
        }

        private static readonly string[] _SelTopKeys = { "type", "filter", "sort", "pick", "scope" };
        private static readonly string[] _SelFilterKeys = {
            "geom", "axis", "min_mm", "max_mm", "at_mm", "tol_mm", "radius_mm", "radius_tol_mm", "body",
        };

        /// <summary>Resolve a declarative edge selector against the live model —
        /// the in-add-in twin of solidworks.py::resolve_edge_selector, so a fillet/
        /// chamfer op INSIDE execute_batch can target edges a prior op just created
        /// (the server can't pre-resolve those — they don't exist yet). Closed schema
        /// (selects among existing edges, never creates geometry).
        /// scope: "all" (default) | "body:&lt;name&gt;" | "new"/"last_feature"
        /// (Select.LAST/NEW: edges the previous batch op created).</summary>
        private List<IEdge> ResolveSelector(IModelDoc2 model, JObject sel, out List<EdgeRec> matchedRecs)
        {
            matchedRecs = new List<EdgeRec>();
            foreach (JProperty p in sel.Properties())
                if (Array.IndexOf(_SelTopKeys, p.Name) < 0)
                    throw SwOpError.BadInput($"selector: unknown key '{p.Name}'.");
            if ((sel.Value<string>("type") ?? "edge") != "edge")
                throw SwOpError.BadInput("selector.type must be 'edge'.");

            JObject flt = sel["filter"] as JObject ?? new JObject();
            foreach (JProperty p in flt.Properties())
                if (Array.IndexOf(_SelFilterKeys, p.Name) < 0)
                    throw SwOpError.BadInput($"selector.filter: unknown key '{p.Name}'.");

            string geom = (flt.Value<string>("geom") ?? "any").ToLowerInvariant();
            if (geom != "any" && geom != "circle" && geom != "line" && geom != "arc" && geom != "other")
                throw SwOpError.BadInput("selector.filter.geom invalid.");
            string fbody = flt.Value<string>("body");
            double? radius = flt.Value<double?>("radius_mm");
            double radiusTol = flt.Value<double?>("radius_tol_mm") ?? 0.1;
            int axisIdx = AxisIndexOrThrow(flt.Value<string>("axis"), "selector.filter.axis", allowRadius: false);
            double? atMm = flt.Value<double?>("at_mm");
            double tolMm = flt.Value<double?>("tol_mm") ?? 0.5;
            double? minMm = flt.Value<double?>("min_mm");
            double? maxMm = flt.Value<double?>("max_mm");

            List<EdgeRec> snap = SnapshotEdges(model);

            string scope = sel.Value<string>("scope");
            if (scope == "new" || scope == "last_feature")
            {
                if (_scopeBaselineSigs == null)
                    throw SwOpError.BadInput(
                        "scope 'new'/'last_feature' only applies inside execute_batch, after a prior geometry-creating op.");
                HashSet<string> baseline = _scopeBaselineSigs;
                snap = snap.FindAll(r => !baseline.Contains(r.Sig()));
            }
            else if (scope != null && scope.StartsWith("body:"))
            {
                string bn = scope.Substring(5);
                snap = snap.FindAll(r => r.Body == bn);
            }
            else if (scope != null && scope != "all")
            {
                throw SwOpError.BadInput($"selector.scope invalid: '{scope}'.");
            }
            if (fbody != null) snap = snap.FindAll(r => r.Body == fbody);

            var matched = new List<EdgeRec>();
            foreach (EdgeRec r in snap)
            {
                if (geom != "any" && r.Type != geom) continue;
                if (radius.HasValue)
                {
                    if (!r.IsCircle) continue;
                    if (Math.Abs(r.RadiusMm - radius.Value) > radiusTol) continue;
                }
                if (axisIdx >= 0 && (atMm.HasValue || minMm.HasValue || maxMm.HasValue))
                {
                    double[] pt = r.RepPoint;
                    if (pt == null || pt.Length <= axisIdx) continue;
                    double v = pt[axisIdx];
                    if (atMm.HasValue && Math.Abs(v - atMm.Value) > tolMm) continue;
                    if (minMm.HasValue && v < minMm.Value) continue;
                    if (maxMm.HasValue && v > maxMm.Value) continue;
                }
                matched.Add(r);
            }

            JObject sort = sel["sort"] as JObject;
            if (sort != null)
            {
                string sdir = (sort.Value<string>("dir") ?? "asc").ToLowerInvariant();
                if (sdir != "asc" && sdir != "desc")
                    throw SwOpError.BadInput("selector.sort.dir must be asc/desc.");
                string saxis = (sort.Value<string>("axis") ?? "z").ToLowerInvariant();
                Func<EdgeRec, double> key;
                if (saxis == "radius")
                    key = r => r.IsCircle ? r.RadiusMm : double.NegativeInfinity;
                else
                {
                    int si = AxisIndexOrThrow(saxis, "selector.sort.axis", allowRadius: true);
                    key = r => { double[] pt = r.RepPoint; return (pt != null && pt.Length > si) ? pt[si] : double.NegativeInfinity; };
                }
                matched.Sort((x, y) => sdir == "desc" ? key(y).CompareTo(key(x)) : key(x).CompareTo(key(y)));
            }

            matchedRecs = PickEdges(matched, sel["pick"]);
            var edges = new List<IEdge>();
            foreach (EdgeRec r in matchedRecs) edges.Add(r.Edge);
            return edges;
        }

        private static int AxisIndexOrThrow(string axis, string where, bool allowRadius)
        {
            if (axis == null) return -1;
            switch (axis.ToLowerInvariant())
            {
                case "x": return 0;
                case "y": return 1;
                case "z": return 2;
                default:
                    throw SwOpError.BadInput($"{where} must be x/y/z{(allowRadius ? "/radius" : "")}.");
            }
        }

        private static List<EdgeRec> PickEdges(List<EdgeRec> matched, JToken pick) => PickItems(matched, pick);

        /// <summary>selector.pick over any filtered+sorted list (edges or faces):
        /// "all" | "first" | "last" | int | [int] — mirrors the Python resolvers.</summary>
        private static List<T> PickItems<T>(List<T> matched, JToken pick)
        {
            var outp = new List<T>();
            if (pick == null || (pick.Type == JTokenType.String && ((string)pick).ToLowerInvariant() == "all"))
                return matched;
            if (pick.Type == JTokenType.String)
            {
                string pk = ((string)pick).ToLowerInvariant();
                if (pk == "first") { if (matched.Count > 0) outp.Add(matched[0]); return outp; }
                if (pk == "last") { if (matched.Count > 0) outp.Add(matched[matched.Count - 1]); return outp; }
                throw SwOpError.BadInput("selector.pick invalid.");
            }
            if (pick.Type == JTokenType.Integer)
            {
                int idx = (int)pick; if (idx < 0) idx += matched.Count;
                if (idx >= 0 && idx < matched.Count) outp.Add(matched[idx]);
                return outp;
            }
            if (pick.Type == JTokenType.Array)
            {
                foreach (JToken t in (JArray)pick)
                {
                    if (t.Type != JTokenType.Integer)
                        throw SwOpError.BadInput("selector.pick list must be integers.");
                    int idx = (int)t; if (idx < 0) idx += matched.Count;
                    if (idx >= 0 && idx < matched.Count) outp.Add(matched[idx]);
                }
                return outp;
            }
            throw SwOpError.BadInput("selector.pick invalid.");
        }

        /// <summary>Resolve the edges a fillet/chamfer should act on: a `selector`
        /// (declarative, in-batch capable) if present, else the existing
        /// midpoint/circle/index addressing. selRecs is non-null only for the
        /// selector path (drives the selector_matched report).</summary>
        private List<IEdge> ResolveEdgesForFeature(IModelDoc2 model, JObject a, out List<EdgeRec> selRecs)
        {
            selRecs = null;
            JObject selector = a["selector"] as JObject;
            if (selector != null)
            {
                List<IEdge> edges = ResolveSelector(model, selector, out selRecs);
                if (edges.Count == 0)
                    throw SwOpError.Failed(
                        "The selector matched no edges. Check geom/axis/radius/scope, or use list_edges to inspect.");
                return edges;
            }
            ParseEdgeAddressing(a, out double[][] midpoints, out CircleAddr[] circles, out EdgeIndexAddr[] indices);
            return ResolveFeatureEdges(model, midpoints, circles, indices);
        }

        private static Dictionary<string, object> SelectorMatchedReport(List<EdgeRec> recs)
        {
            var sample = new List<object>();
            for (int i = 0; i < recs.Count && i < 5; i++) sample.Add(recs[i].RepPoint);
            return new Dictionary<string, object> { ["n"] = recs.Count, ["sample_points_mm"] = sample };
        }

        /// <summary>The edge whose midpoint (as list_edges gives it) is at `p`, else the ONE
        /// edge that passes through it: callers often compute a point themselves, or have one
        /// from before a neighbouring fillet moved the midpoint. Mirrors
        /// WinCom._find_edges_by_points.</summary>
        private static IEdge FindEdgeByPoint(List<EdgeRec> snap, double[] p)
        {
            string how = "midpoint";
            List<EdgeRec> hits = snap.FindAll(r => r.MidMm != null && DistMm(r.MidMm, p) <= EdgeMatchTolMm);
            if (hits.Count == 0)
            {
                how = "point";
                hits = snap.FindAll(r => PassesThrough(r, p));
            }
            string coord = $"[{p[0]}, {p[1]}, {p[2]}]";
            if (hits.Count == 0)
                throw SwOpError.Failed(
                    $"No edge found within {EdgeMatchTolMm} mm of {coord}: no edge has its midpoint there or passes " +
                    "through it. Re-run list_edges() to see the current edges (geometry may have changed).");
            if (hits.Count > 1)
                throw SwOpError.Failed(
                    $"{hits.Count} edges match {how} {coord}: " +
                    string.Join(", ", hits.ConvertAll(r => $"{r.Body}.edge[{r.Index}]")) +
                    ". Give a point on the edge away from its ends, or use edge_indices.");
            return hits[0].Edge;
        }

        private static double DistMm(double[] a, double[] b) =>
            Math.Sqrt(Math.Pow(a[0] - b[0], 2) + Math.Pow(a[1] - b[1], 2) + Math.Pow(a[2] - b[2], 2));

        private static bool PassesThrough(EdgeRec rec, double[] p)
        {
            // Out of reach: saves a call per edge of the part.
            if (rec.MidMm != null && DistMm(rec.MidMm, p) > rec.LengthMm + EdgeMatchTolMm) return false;
            try
            {
                double[] q = rec.Edge.GetClosestPointOn(
                    p[0] * MetersPerMm, p[1] * MetersPerMm, p[2] * MetersPerMm) as double[];
                return DistMm(new[] { MmFromM(q[0]), MmFromM(q[1]), MmFromM(q[2]) }, p) <= EdgeMatchTolMm;
            }
            catch { return false; }  // not readable: not a match
        }

        private static IEdge FindEdgeByCircle(List<EdgeRec> snap, CircleAddr ec)
        {
            EdgeRec hit = null;
            int n = 0;
            string details = "";
            foreach (EdgeRec rec in snap)
            {
                if (!rec.IsCircle || rec.CenterMm == null) continue;
                double dx = rec.CenterMm[0] - ec.CenterMm[0], dy = rec.CenterMm[1] - ec.CenterMm[1], dz = rec.CenterMm[2] - ec.CenterMm[2];
                double cdist = Math.Sqrt(dx * dx + dy * dy + dz * dz);
                double rerr = Math.Abs(rec.RadiusMm - ec.RadiusMm);
                if (cdist <= EdgeMatchTolMm && rerr <= EdgeMatchTolMm)
                {
                    hit = rec; n++;
                    details += $"{(details.Length > 0 ? ", " : "")}{rec.Body}.edge[{rec.Index}] (dC={cdist:F4}mm, dR={rerr:F4}mm)";
                }
            }
            string coord = $"[{ec.CenterMm[0]}, {ec.CenterMm[1]}, {ec.CenterMm[2]}]";
            if (n == 0)
                throw SwOpError.Failed(
                    $"No circular edge within {EdgeMatchTolMm} mm of center {coord} / radius {ec.RadiusMm}. Re-run list_edges().");
            if (n > 1)
                throw SwOpError.Failed(
                    $"Center {coord} / radius {ec.RadiusMm} matched multiple circular edges within {EdgeMatchTolMm} mm: {details}. Tighten the coordinate/radius.");
            return hit.Edge;
        }

        private static IEdge FindEdgeByIndex(List<EdgeRec> snap, EdgeIndexAddr ix)
        {
            int count = 0;
            EdgeRec hit = null;
            var bodies = new List<string>();
            foreach (EdgeRec rec in snap)
            {
                if (!bodies.Contains(rec.Body)) bodies.Add(rec.Body);
                if (rec.Body != ix.BodyName) continue;
                count++;
                if (rec.Index == ix.Index) hit = rec;
            }
            if (!bodies.Contains(ix.BodyName))
                throw SwOpError.Failed(
                    $"edge_indices references unknown body '{ix.BodyName}'. Available bodies: [{string.Join(", ", bodies)}]. Re-run list_edges().");
            if (hit == null)
                throw SwOpError.Failed(
                    $"edge_indices: body '{ix.BodyName}' has {count} edge(s) (valid indices 0..{count - 1}); got index={ix.Index}. Re-run list_edges().");
            return hit.Edge;
        }

        /// <summary>Select an IEdge at a given Mark via IEntity.Select4 + an ISelectData
        /// carrying the Mark (mirrors _select_edge_with_mark). Select4 is declared on
        /// IEntity in the typed interop, not IEdge — cast first (same as the IFace2
        /// precedent in batch 5).</summary>
        private bool SelectEdgeWithMark(IModelDoc2 model, IEdge edge, int mark)
        {
            IEntity ent = edge as IEntity;
            if (ent == null) return false;
            SelectData sd = MakeSelectData(model, mark);
            if (sd == null) return false;
            try { return ent.Select4(true, sd); }
            catch { return false; }
        }

        // ---- Wave D (2): sweep features (boss + cut along a path) ------------

        /// <summary>Sweep a closed profile sketch along a path sketch (boss). Mirrors
        /// WinComSolidWorksClient.sweep_sketch: profile at Mark=1 + path at Mark=4
        /// (SelectByID2 SKETCH), then IFeatureManager.InsertProtrusionSwept4 with safe
        /// defaults (no twist, follow-path, no thin/guide/circular). The typed interop
        /// exposes the 20-arg call directly — no DISPID/InvokeTypes.</summary>
        private object SweepSketch(JObject a)
        {
            string profile = a.Value<string>("profile_sketch_name");
            string path = a.Value<string>("path_sketch_name");
            bool merge = a.Value<bool?>("merge") ?? true;
            ValidateSweepNames(profile, path);

            IModelDoc2 model = ActivePart();
            SelectSweepProfilePath(model, profile, path);

            IFeatureManager fm = model.FeatureManager;
            IFeature feat;
            try
            {
                feat = fm.InsertProtrusionSwept4(
                    false, false, 0, false, false, 0, 0, false, 0.0, 0.0, 0, 0,
                    merge, true, true, 0.0, false, false, 0.0, 0);
            }
            catch (Exception e) { throw SwOpError.Failed($"InsertProtrusionSwept4 failed: {e.Message}"); }

            if (feat == null)
                throw SwOpError.Failed(
                    $"InsertProtrusionSwept4 returned None for profile='{profile}', path='{path}'. Likely causes: (1) the profile isn't a closed contour; (2) the path self-intersects; (3) the profile plane isn't (near-)tangent to the path start.");

            string name = SafeName(feat);
            if (string.IsNullOrEmpty(name)) name = "Sweep?";
            return new Dictionary<string, object>
            {
                ["name"] = name,
                ["type"] = "boss_sweep",
                ["dimensions"] = new Dictionary<string, object>(),
            };
        }

        /// <summary>Sweep-cut: subtract a swept profile-along-path volume. Mirrors
        /// WinComSolidWorksClient.sweep_cut: identical profile/path pre-selection, then
        /// IFeatureManager.InsertCutSwept5 (same shape as the boss sweep minus Merge,
        /// plus the assembly-scope trio). Typed interop, 22-arg call direct.</summary>
        private object SweepCut(JObject a)
        {
            string profile = a.Value<string>("profile_sketch_name");
            string path = a.Value<string>("path_sketch_name");
            ValidateSweepNames(profile, path);

            IModelDoc2 model = ActivePart();
            SelectSweepProfilePath(model, profile, path);

            IFeatureManager fm = model.FeatureManager;
            IFeature feat;
            try
            {
                feat = fm.InsertCutSwept5(
                    false, false, 0, false, false, 0, 0, false, 0.0, 0.0, 0, 0,
                    true, true, 0.0, false, false, false, false, false, 0.0, 0);
            }
            catch (Exception e) { throw SwOpError.Failed($"InsertCutSwept5 failed: {e.Message}"); }

            if (feat == null)
                throw SwOpError.Failed(
                    "InsertCutSwept5 returned None. Likely causes: (1) the profile isn't closed; (2) the path is invalid; (3) the swept volume doesn't intersect existing solid material.");

            string name = SafeName(feat);
            if (string.IsNullOrEmpty(name)) name = "Cut-Sweep?";
            return new Dictionary<string, object>
            {
                ["name"] = name,
                ["type"] = "cut_sweep",
                ["dimensions"] = new Dictionary<string, object>(),
            };
        }

        // ---- Wave D (2) helpers ----------------------------------------------

        /// <summary>Validate the profile/path sketch names shared by both sweeps
        /// (mirrors the sweep_* ValueError guards): non-empty and distinct.</summary>
        private static void ValidateSweepNames(string profileName, string pathName)
        {
            if (string.IsNullOrWhiteSpace(profileName))
                throw SwOpError.BadInput("profile_sketch_name must be a non-empty string.");
            if (string.IsNullOrWhiteSpace(pathName))
                throw SwOpError.BadInput("path_sketch_name must be a non-empty string.");
            if (profileName == pathName)
                throw SwOpError.BadInput("profile_sketch_name and path_sketch_name must differ.");
        }

        /// <summary>Clear the selection, then select the profile sketch at Mark=1
        /// (append=false) and the path sketch at Mark=4 (append=true) by name via
        /// SelectByID2(SKETCH) — the recorded-macro convention SW expects for a sweep.
        /// Raises SolidWorksError naming whichever sketch couldn't be selected.</summary>
        private void SelectSweepProfilePath(IModelDoc2 model, string profileName, string pathName)
        {
            ModelDocExtension ext = model.Extension;
            try { model.ClearSelection2(true); } catch { }
            if (!ext.SelectByID2(profileName, "SKETCH", 0, 0, 0, false, 1, null, 0))
                throw SwOpError.Failed(
                    $"Could not select profile sketch '{profileName}' via SelectByID2(SKETCH). Verify it exists in the feature tree (case-sensitive name match).");
            if (!ext.SelectByID2(pathName, "SKETCH", 0, 0, 0, true, 4, null, 0))
                throw SwOpError.Failed(
                    $"Could not select path sketch '{pathName}' via SelectByID2(SKETCH). Verify it exists.");
        }

        // ---- Wave D (3): shell (hollow out, remove faces) --------------------

        /// <summary>Hollow out the body to a wall thickness, optionally removing the
        /// faces at the given centroids (open shell). Mirrors WinComSolidWorksClient.
        /// shell_part: faces resolved by centroid then selected at Mark=1 (the SW
        /// "faces to remove" mark), then IModelDoc2.InsertFeatureShell(Thickness,
        /// Outward) — void, so success is detected by feature-tree-diff. Typed interop
        /// exposes InsertFeatureShell directly (no DISPID/InvokeTypes). No faces =
        /// closed shell.</summary>
        private object ShellPart(JObject a)
        {
            double thicknessMm = a.Value<double?>("thickness_mm") ?? 0.0;
            bool outward = a.Value<bool?>("outward") ?? false;
            if (thicknessMm <= 0)
                throw SwOpError.BadInput($"thickness_mm must be positive; got {thicknessMm}.");

            // Parse + validate the (optional) faces-to-remove centroids up-front.
            var centroids = new List<double[]>();
            JArray fcArr = a["face_centroids_mm"] as JArray;
            if (fcArr != null)
                for (int i = 0; i < fcArr.Count; i++)
                {
                    JArray p = fcArr[i] as JArray;
                    if (p == null || p.Count != 3)
                        throw SwOpError.BadInput(
                            $"Each entry in face_centroids_mm must be a 3-element [x, y, z] list; entry {i} is not.");
                    centroids.Add(new[] { (double)p[0], (double)p[1], (double)p[2] });
                }

            IModelDoc2 model = ActivePart();

            // Resolve all faces BEFORE clearing selection so a bad centroid raises
            // without partially modifying state.
            var faces = new List<IFace2>();
            foreach (double[] c in centroids) faces.Add(FindFaceByCentroid(model, c).Face);

            try { model.ClearSelection2(true); } catch { }
            // Mark=1 + append so multiple faces accumulate as "faces to remove".
            foreach (IFace2 face in faces)
                if (!SelectFaceAtMark(model, face, 1, true))
                    throw SwOpError.Failed(
                        "IFace2.Select4 returned False for a face to remove (it may be hidden or invalid).");

            var before = new HashSet<string>(ListFeatureNames(model));
            try { model.InsertFeatureShell(thicknessMm * MetersPerMm, outward); }
            catch (Exception e) { throw SwOpError.Failed($"InsertFeatureShell failed: {e.Message}"); }

            string featName = null;
            foreach (string n in ListFeatureNames(model)) if (!before.Contains(n)) featName = n;
            if (featName == null)
                throw SwOpError.Failed(
                    $"InsertFeatureShell produced no new feature. Likely causes: (1) thickness {thicknessMm} mm exceeds the body's minimum wall capacity (the shell wall would intersect itself); (2) the body has no closed volume to shell; (3) the listed faces aren't valid for face removal.");

            return new Dictionary<string, object>
            {
                ["name"] = featName,
                ["type"] = "shell",
                ["dimensions"] = new Dictionary<string, object> { ["D1"] = thicknessMm },
            };
        }

        /// <summary>Select a face at an arbitrary Mark via IEntity.Select4 (Select4 is
        /// on IEntity, not IFace2, in this interop). append accumulates a multi-face
        /// pick. Generalizes SelectFaceMark0 for shell's Mark=1 faces-to-remove.</summary>
        private bool SelectFaceAtMark(IModelDoc2 model, IFace2 face, int mark, bool append)
        {
            SelectData sd = MakeSelectData(model, mark);
            if (sd == null) return false;
            try
            {
                IEntity ent = face as IEntity;
                if (ent == null) return false;
                return ent.Select4(append, sd);
            }
            catch { return false; }
        }

        // ---- Wave D (4): hole wizard (ISO tap / counterbore) -----------------

        // swWzdGeneralHoleTypes_e / swWzdHoleStandardFastenerTypes_e / swWzdHoleStandards_e
        // hole_type -> { GenericHoleType, FastenerTypeIndex }; mirrors _HOLE_TYPE_TO_SW. ISO=8.
        private const int SwStandardIso = 8;
        private static readonly Dictionary<string, int[]> HoleTypeToSw = new Dictionary<string, int[]>
        {
            ["tap"] = new[] { 4, 147 },
            ["counterbore"] = new[] { 0, 139 },
            ["counterbore_pan"] = new[] { 0, 138 },
            ["countersink"] = new[] { 1, 141 },
        };

        // Mirrors _HOLE_WIZARD_SIZES.
        private static readonly string[] HoleSizesTap = { "M2", "M2.5", "M3", "M4", "M5", "M6", "M8", "M10", "M12" };
        private static readonly string[] HoleSizesHead = { "M2", "M2.5", "M3", "M4", "M5", "M6", "M8", "M10" };

        // ISO bore diameters in mm, the D1 the feature reports: tap drills (ISO 2306),
        // and the clearance hole (ISO 273 medium fit) under every screw head.
        private static readonly Dictionary<string, double> IsoTapDrillMm = new Dictionary<string, double>
        {
            ["M2"] = 1.6, ["M2.5"] = 2.05, ["M3"] = 2.5, ["M4"] = 3.3, ["M5"] = 4.2, ["M6"] = 5.0, ["M8"] = 6.8, ["M10"] = 8.5, ["M12"] = 10.2,
        };
        private static readonly Dictionary<string, double> IsoClearanceMm = new Dictionary<string, double>
        {
            ["M2"] = 2.4, ["M2.5"] = 2.9, ["M3"] = 3.4, ["M4"] = 4.5, ["M5"] = 5.5, ["M6"] = 6.6, ["M8"] = 9.0, ["M10"] = 11.0,
        };

        // Screw-head recess depth in mm, in HoleSizesHead order (mirrors _HEAD_RECESS_DEPTH_MM).
        private static readonly Dictionary<string, double[]> HeadRecessDepthMm = new Dictionary<string, double[]>
        {
            ["counterbore"] = new[] { 2.4, 2.9, 3.4, 4.4, 5.4, 6.4, 8.6, 10.6 },
            ["counterbore_pan"] = new[] { 1.6, 2.1, 2.4, 3.1, 3.7, 4.6, 6.0, 7.5 },
            ["countersink"] = new[] { 1.0, 1.3, 1.45, 2.45, 2.45, 3.0, 4.15, 4.5 },
        };

        /// <summary>Drill one ISO Metric tap, counterbore or countersink at a face centroid. Mirrors
        /// WinComSolidWorksClient.hole_wizard, including BOTH defensive bbox guards:
        /// a pre-call check that the face sits at a body bbox extreme along its
        /// dominant (normal) axis (rejects a stale mid-step-face centroid), and a
        /// post-call shrink check that undoes + raises if the hole is wider than the
        /// step it lands on. The typed
        /// interop exposes HoleWizard5 directly with Int16 EndType — passing a short
        /// avoids the VT_I2 mismarshal the COM late-binding path hit (no DISPID).
        /// NOTE: needs the SOLIDWORKS Toolbox add-in loaded; without it HoleWizard5
        /// returns null and we raise with that hint.</summary>
        private object HoleWizard(JObject a)
        {
            string holeType = a.Value<string>("hole_type");
            string size = a.Value<string>("size");
            double[] faceCentroid = ReadVec(a["face_centroid_mm"]);
            string endCondition = a.Value<string>("end_condition") ?? "blind";
            double depthMm = a.Value<double?>("depth_mm") ?? 0.0;
            string threadClass = a.Value<string>("thread_class") ?? "6H";

            // Not ported: this drops ONE hole at the part origin. The Python client keeps
            // hole_wizard on COM (_COM_ONLY_OPS); refuse positions rather than ignore them.
            if (a["positions_mm"] != null && a["positions_mm"].Type != JTokenType.Null)
                throw SwOpError.BadInput("positions_mm is not supported by the add-in's hole_wizard yet.");

            // --- validation (mirror the WinCom ValueError guards) ---
            if (holeType == null || !HoleTypeToSw.ContainsKey(holeType))
                throw SwOpError.BadInput(
                    $"hole_type must be one of [{string.Join(", ", HoleTypeToSw.Keys)}]; got '{holeType}'. Use add_bolt_circle for clearance through-holes (clearance is not supported in v1).");
            string[] validSizes = holeType == "tap" ? HoleSizesTap : HoleSizesHead;
            if (Array.IndexOf(validSizes, size) < 0)
                throw SwOpError.BadInput(
                    $"size '{size}' not supported for hole_type='{holeType}'; allowed: [{string.Join(", ", validSizes)}].");
            if (endCondition != "blind" && endCondition != "through_all")
                throw SwOpError.BadInput(
                    $"end_condition must be 'blind' or 'through_all'; got '{endCondition}'.");
            if (endCondition == "blind" && depthMm <= 0)
                throw SwOpError.BadInput(
                    "depth_mm must be positive when end_condition='blind'.");
            if (endCondition == "blind" && HeadRecessDepthMm.TryGetValue(holeType, out double[] recesses))
            {
                double recess = recesses[Array.IndexOf(validSizes, size)];
                if (depthMm <= recess)
                    throw SwOpError.BadInput(
                        $"depth_mm={depthMm} is not deeper than the {size} {holeType} recess ({recess} mm). depth_mm is the TOTAL depth, recess included: go deeper, or use end_condition='through_all'.");
            }
            if (faceCentroid == null || faceCentroid.Length != 3)
                throw SwOpError.BadInput(
                    $"face_centroid_mm must be a 3-element [x, y, z] list.");

            IModelDoc2 model = ActivePart();

            // Resolve the face dispatch by centroid.
            FaceMatch fm0 = FindFaceByCentroid(model, faceCentroid);
            IFace2 face = fm0.Face;

            // --- pre-call guard: the face must sit at a body bbox extreme along its
            // dominant (thinnest = normal) axis. Catches a stale list_faces centroid
            // landing on a mid-shaft step/keyway face. ---
            double[] faceBox = face.GetBox() as double[];
            int domAxis = -1;
            if (faceBox != null && faceBox.Length >= 6)
            {
                double[] extents = { faceBox[3] - faceBox[0], faceBox[4] - faceBox[1], faceBox[5] - faceBox[2] };
                domAxis = (extents[0] <= extents[1] && extents[0] <= extents[2]) ? 0 : (extents[1] <= extents[2] ? 1 : 2);
                double faceExtremeM = (faceBox[domAxis] + faceBox[domAxis + 3]) / 2.0;
                IBody2 body = FindBodyByName(model, fm0.BodyName);
                double[] bodyBox = body != null ? body.GetBodyBox() as double[] : null;
                if (bodyBox != null && bodyBox.Length >= 6)
                {
                    double bodyMinM = bodyBox[domAxis], bodyMaxM = bodyBox[domAxis + 3];
                    double tolM = 0.01 * MetersPerMm;
                    bool atMin = Math.Abs(faceExtremeM - bodyMinM) < tolM;
                    bool atMax = Math.Abs(faceExtremeM - bodyMaxM) < tolM;
                    if (!atMin && !atMax)
                    {
                        string axis = new[] { "X", "Y", "Z" }[domAxis];
                        throw SwOpError.Failed(
                            $"face_centroid_mm={Vec3(faceCentroid)} appears to be an intermediate step face (step-transition or keyway), not a primary end face. The face sits at {axis}={MmFromM(faceExtremeM):F3}mm but the body extends from {MmFromM(bodyMinM):F3} to {MmFromM(bodyMaxM):F3}mm. Re-fetch list_faces() after the most recent topology change.");
                    }
                }
            }

            // Snapshot the whole-part bbox for the post-call shrink check.
            double[] sizeBefore = (BoundingBox() as Dictionary<string, object>)?["size_mm"] as double[];
            int bboxDomAxis = domAxis;  // -1 (None) => no axis gets the larger normal budget

            // --- select the face at Mark=0 (NOT SelectByID2 — accent-name trap) ---
            try { model.ClearSelection2(true); } catch { }
            if (!SelectFaceAtMark(model, face, 0, false))
                throw SwOpError.Failed(
                    $"Could not select face at {Vec3(faceCentroid)}. The face may be hidden or outside the current view.");

            int genericHoleType = HoleTypeToSw[holeType][0];
            int fti = HoleTypeToSw[holeType][1];
            double boreMm = (holeType == "tap" ? IsoTapDrillMm : IsoClearanceMm)[size];
            short endTypeInt = (short)(endCondition == "blind" ? SwEndCondBlind : SwEndCondThroughAll);
            string threadClassStr = holeType == "tap" ? threadClass : "";
            // -1 = "use the standard's value". 0.0 is taken literally: a tap is cut at
            // 25.4 mm. Mirrors _hole_wizard5_args in solidworks.py.
            const double unset = -1.0;
            bool blind = endCondition == "blind";
            double depthM = blind ? depthMm * MetersPerMm : unset;
            double diameterM = boreMm * MetersPerMm;
            double nominalMm = double.Parse(size.Substring(1), System.Globalization.CultureInfo.InvariantCulture);
            double threadDepthM = holeType == "tap" && blind ? Math.Min(2.0 * nominalMm, depthMm) * MetersPerMm : unset;
            double threadType = holeType == "tap" ? 1.0 : unset;  // swCosmeticThreadWithCallout

            IFeatureManager fm = model.FeatureManager;
            IFeature feat;
            try
            {
                feat = fm.HoleWizard5(
                    genericHoleType, SwStandardIso, fti, size,
                    endTypeInt, diameterM, depthM, unset,
                    threadDepthM, unset, unset, unset, unset, unset, threadType, unset, unset, unset, unset, unset,  // Value1-12
                    threadClassStr, false, true, true, false, false, false);
            }
            catch (Exception e) { throw SwOpError.Failed($"HoleWizard5 failed: {e.Message}"); }

            if (feat == null)
                throw SwOpError.Failed(
                    $"HoleWizard5 returned None for '{holeType}' size='{size}'. Likely causes: (1) the SOLIDWORKS Toolbox add-in isn't loaded (enable via Tools > Add-Ins); (2) the Toolbox database has no ISO entry for '{size}' of this type; (3) the face selection didn't propagate to HoleWizard5.");

            // --- post-call shrink guard: undo + raise on corruption (the end-step-
            // consumption failure). Normal-axis budget = 2*depth + 2mm; 1mm elsewhere. ---
            double[] sizeAfter = (BoundingBox() as Dictionary<string, object>)?["size_mm"] as double[];
            if (sizeBefore != null && sizeAfter != null && sizeBefore.Length >= 3 && sizeAfter.Length >= 3)
            {
                double depthForCheck = endCondition == "blind" ? depthMm : 0.0;
                double normalAxisBudget = 2.0 * depthForCheck + 2.0;
                var offending = new List<string>();
                for (int i = 0; i < 3; i++)
                {
                    double delta = sizeAfter[i] - sizeBefore[i];
                    double budget = (i == bboxDomAxis) ? normalAxisBudget : 1.0;
                    if (delta < -budget)
                        offending.Add($"{new[] { "X", "Y", "Z" }[i]}: {sizeBefore[i]:F2} -> {sizeAfter[i]:F2} (delta {delta.ToString("+0.00;-0.00")}mm, budget -{budget:F2}mm)");
                }
                if (offending.Count > 0)
                {
                    try { Undo(); } catch { }
                    throw SwOpError.Failed(
                        $"HoleWizard5 left the part corrupted — bbox shrank more than expected on: {string.Join("; ", offending)}. Typical cause: the hole (or its counterbore) is wider than the shaft step it lands on. Ran undo to roll back; the part is restored. Use a smaller size or a larger face.");
                }
            }

            string name = SafeName(feat);
            if (string.IsNullOrEmpty(name)) name = holeType == "tap" ? "Tapped Hole?" : "Counterbore?";
            double d2 = endCondition == "blind" ? depthMm : 0.0;
            return new Dictionary<string, object>
            {
                ["name"] = name,
                ["type"] = "hole_wizard",
                ["dimensions"] = new Dictionary<string, object> { ["D1"] = boreMm, ["D2"] = d2 },
            };
        }

        private static IBody2 FindBodyByName(IModelDoc2 model, string name)
        {
            foreach (var kv in IterSolidBodies(model))
                if (kv.Key == name) return kv.Value;
            return null;
        }

        // ---- Wave E (1): feature patterns (linear / circular / mirror) -------

        private const int SwFmLPattern = 6;    // swFmLPattern (CreateDefinition feature type)
        private const int SwFmCirPattern = 5;  // swFmCirPattern

        /// <summary>Pattern features in a straight line via CreateDefinition(swFmLPattern)
        /// + the typed ILinearPatternFeatureData props + CreateFeature. Mirrors
        /// WinComSolidWorksClient.linear_pattern. The pattern API reads the SELECTION
        /// TYPES, so features go in at Mark=4 as BODYFEATURE and the direction at Mark=1
        /// as AXIS (the macro-verified circular_pattern mechanic — WinCom's linear used
        /// IFeature.Select2 here, which it flagged as never live-verified; the typed
        /// feat-data interface confirms the D1* property names either way).</summary>
        private object LinearPattern(JObject a, bool geometryPattern = true)
        {
            string directionRef = a.Value<string>("direction_reference");
            double spacingMm = a.Value<double?>("spacing_mm") ?? 0.0;
            int count = a.Value<int?>("count") ?? 0;
            bool reverse = a.Value<bool?>("reverse") ?? false;

            IModelDoc2 model = ActivePart();
            List<string> featureNames = ValidatePatternFeatureNames(a, ListFeatureNames(model));
            if (string.IsNullOrWhiteSpace(directionRef))
                throw SwOpError.BadInput("direction_reference must be a non-empty string.");
            if (spacingMm <= 0)
                throw SwOpError.BadInput($"spacing_mm must be positive; got {spacingMm}.");
            if (count < 2)
                throw SwOpError.BadInput($"count must be at least 2; got {count}.");

            ModelDocExtension ext = model.Extension;
            try { model.ClearSelection2(true); } catch { }
            SelectPatternFeatures(ext, featureNames, "linear");
            // Direction: an axis (e.g. 'Axis1') or a default/user plane.
            bool dirOk = ext.SelectByID2(directionRef, "AXIS", 0, 0, 0, true, 1, null, 0)
                         || SelectRefPlaneWithMark(model, directionRef, 1);
            if (!dirOk)
                throw SwOpError.Failed(
                    $"Could not select direction reference '{directionRef}'. Pass a reference-axis name (create_reference_axis, e.g. 'Axis1') or a default/user plane name.");

            IFeatureManager fm = model.FeatureManager;
            var before = new HashSet<string>(ListFeatureNames(model));
            IFeature feat;
            try
            {
                ILinearPatternFeatureData fd = fm.CreateDefinition(SwFmLPattern) as ILinearPatternFeatureData;
                if (fd == null)
                    throw SwOpError.Failed("CreateDefinition(swFmLPattern) returned null.");
                fd.D1Spacing = spacingMm * MetersPerMm;
                fd.D1TotalInstances = count;
                fd.D1ReverseDirection = reverse;
                fd.GeometryPattern = geometryPattern;
                feat = fm.CreateFeature(fd) as IFeature;
            }
            catch (SwOpError) { throw; }
            catch (Exception e) { throw SwOpError.Failed($"LinearPattern create failed: {e.Message}"); }

            // Geometry pattern copies the seed's own faces, which a seed sharing its walls
            // with other features does not fully have. Recompute instead.
            string name = ResolveCreatedFeatureName(model, feat, before);
            if (name == null && geometryPattern) return LinearPattern(a, false);
            if (name == null)
                throw SwOpError.Failed(
                    $"CreateFeature for linear pattern produced no feature. Likely causes: (1) direction '{directionRef}' wasn't selected at Mark=1; (2) the features-to-pattern dropped from the selection. " + PatternRefused);

            return new Dictionary<string, object>
            {
                ["name"] = name,
                ["type"] = "linear_pattern",
                ["dimensions"] = new Dictionary<string, object> { ["D1"] = spacingMm, ["Num"] = (double)count },
            };
        }

        private const string PatternRefused =
            "SolidWorks also refuses some cuts whose walls touch or lie on other features: pattern " +
            "the cut before making those, or draw every copy in one sketch and cut once.";

        /// <summary>Pattern features around an axis via CreateDefinition(swFmCirPattern)
        /// + typed ICircularPatternFeatureData props + CreateFeature. Mirrors
        /// WinComSolidWorksClient.circular_pattern (macro-verified): features at Mark=4
        /// as BODYFEATURE, axis at Mark=1 as AXIS.</summary>
        private object CircularPattern(JObject a, bool geometryPattern = true)
        {
            string axisName = a.Value<string>("axis_name");
            int count = a.Value<int?>("count") ?? 0;
            double totalAngleDeg = a.Value<double?>("total_angle_deg") ?? 360.0;
            bool equalSpacing = a.Value<bool?>("equal_spacing") ?? true;
            bool reverse = a.Value<bool?>("reverse") ?? false;

            IModelDoc2 model = ActivePart();
            List<string> featureNames = ValidatePatternFeatureNames(a, ListFeatureNames(model));
            if (string.IsNullOrWhiteSpace(axisName))
                throw SwOpError.BadInput("axis_name must be a non-empty string.");
            if (count < 2)
                throw SwOpError.BadInput($"count must be at least 2; got {count}.");
            if (totalAngleDeg <= 0 || totalAngleDeg > 360)
                throw SwOpError.BadInput($"total_angle_deg must be > 0 and <= 360; got {totalAngleDeg}.");

            ModelDocExtension ext = model.Extension;
            try { model.ClearSelection2(true); } catch { }
            SelectPatternFeatures(ext, featureNames, "circular");
            if (!ext.SelectByID2(axisName, "AXIS", 0, 0, 0, true, 1, null, 0))
                throw SwOpError.Failed(
                    $"Could not select axis '{axisName}' via SelectByID2(AXIS). Use the name from create_reference_axis (e.g. 'Axis1').");

            IFeatureManager fm = model.FeatureManager;
            var before = new HashSet<string>(ListFeatureNames(model));
            IFeature feat;
            try
            {
                ICircularPatternFeatureData fd = fm.CreateDefinition(SwFmCirPattern) as ICircularPatternFeatureData;
                if (fd == null)
                    throw SwOpError.Failed("CreateDefinition(swFmCirPattern) returned null.");
                fd.Direction2 = false;
                fd.EqualSpacing = equalSpacing;
                fd.GeometryPattern = geometryPattern;
                fd.ReverseDirection = reverse;
                fd.Spacing = totalAngleDeg * Math.PI / 180.0;
                fd.TotalInstances = count;
                fd.VarySketch = false;
                feat = fm.CreateFeature(fd) as IFeature;
            }
            catch (SwOpError) { throw; }
            catch (Exception e) { throw SwOpError.Failed($"CircularPattern create failed: {e.Message}"); }

            // Geometry pattern copies the seed's own faces, which a seed sharing its walls
            // with other features does not fully have. Recompute instead.
            string name = ResolveCreatedFeatureName(model, feat, before);
            if (name == null && geometryPattern) return CircularPattern(a, false);
            if (name == null)
                throw SwOpError.Failed(
                    $"CreateFeature for circular pattern produced no feature. Likely causes: (1) axis '{axisName}' isn't valid or wasn't selected at Mark=1; (2) the features-to-pattern dropped from the selection; (3) the source feature(s) intersect the axis. " + PatternRefused);

            return new Dictionary<string, object>
            {
                ["name"] = name,
                ["type"] = "circular_pattern",
                ["dimensions"] = new Dictionary<string, object> { ["Num"] = (double)count, ["Angle"] = totalAngleDeg },
            };
        }

        /// <summary>Mirror features about a plane via IFeatureManager.InsertMirrorFeature
        /// (4 bools), features at Mark=1 (IFeature.Select2), plane at Mark=2. Mirrors
        /// WinComSolidWorksClient.mirror_feature (macro-verified). The typed sig reveals
        /// arg2 is BGeometryPattern (the COM driver guessed "MergeBodies"); WinCom passes
        /// all-false, so we match it for backend parity — geometry_pattern stays a
        /// no-op here, same as WinCom (a future cross-backend change could thread it).</summary>
        private object MirrorFeature(JObject a)
        {
            string mirrorPlane = a.Value<string>("mirror_plane");

            IModelDoc2 model = ActivePart();
            List<string> featureNames = ValidatePatternFeatureNames(a, ListFeatureNames(model));
            if (string.IsNullOrWhiteSpace(mirrorPlane))
                throw SwOpError.BadInput("mirror_plane must be a non-empty string.");

            try { model.ClearSelection2(true); } catch { }
            foreach (string featName in featureNames)
                if (!SelectFeatureByName(model, featName, 1))
                    throw SwOpError.Failed(
                        $"Could not select feature '{featName}' for mirror (IFeature.Select2 returned False).");

            if (!SelectRefPlaneWithMark(model, mirrorPlane, 2) && !SelectFaceWithMark(model, mirrorPlane, 2))
                throw SwOpError.Failed(
                    $"Could not select mirror plane '{mirrorPlane}'. Pass a default plane (front/top/right, or as your SolidWorks UI shows it), a reference plane (e.g. 'Plane1'), or a planar face.");

            IFeatureManager fm = model.FeatureManager;
            IFeature feat;
            try { feat = fm.InsertMirrorFeature(false, false, false, false); }  // BMirrorBody, BGeometryPattern, BMerge, BKnit — matches WinCom
            catch (Exception e) { throw SwOpError.Failed($"InsertMirrorFeature failed: {e.Message}"); }
            if (feat == null)
                throw SwOpError.Failed(
                    "InsertMirrorFeature returned None. Likely causes: (1) the feature(s) and mirror plane didn't both end up selected with their marks (features Mark=1, plane Mark=2); (2) the mirror plane is coincident with the source feature.");

            string name = SafeName(feat);
            if (string.IsNullOrEmpty(name)) name = "Mirror?";
            return new Dictionary<string, object>
            {
                ["name"] = name,
                ["type"] = "mirror_feature",
                ["dimensions"] = new Dictionary<string, object>(),
            };
        }

        // ---- Wave E (1) helpers ----------------------------------------------

        /// <summary>Parse + validate feature_names (non-empty list of names that exist
        /// in the feature tree) — mirrors _validate_pattern_feature_names (ValueError).</summary>
        private static List<string> ValidatePatternFeatureNames(JObject a, List<string> available)
        {
            JArray arr = a["feature_names"] as JArray;
            if (arr == null)
                throw SwOpError.BadInput("feature_names must be a list.");
            if (arr.Count == 0)
                throw SwOpError.BadInput("feature_names must be a non-empty list.");
            var names = new List<string>();
            foreach (JToken t in arr) names.Add((string)t);
            var missing = new List<string>();
            foreach (string n in names) if (!available.Contains(n)) missing.Add(n);
            if (missing.Count > 0)
                throw SwOpError.BadInput(
                    $"feature_names references unknown features: [{string.Join(", ", missing)}]. Available: [{string.Join(", ", available)}].");
            return names;
        }

        /// <summary>Select each pattern feature at Mark=4 as BODYFEATURE (the selection
        /// TYPE the CreateDefinition pattern API reads — IFeature.Select2 registers
        /// type=FEATURE which the pattern API ignores as a seed).</summary>
        private static void SelectPatternFeatures(ModelDocExtension ext, List<string> featureNames, string kind)
        {
            foreach (string featName in featureNames)
                if (!ext.SelectByID2(featName, "BODYFEATURE", 0, 0, 0, true, 4, null, 0))
                    throw SwOpError.Failed(
                        $"Could not select feature '{featName}' for the {kind} pattern via SelectByID2(BODYFEATURE).");
        }

        /// <summary>Select a feature by name at a Mark via IFeature.Select2(append=true).
        /// Used by mirror (features at Mark=1); the pattern seed type stays FEATURE,
        /// which InsertMirrorFeature accepts (unlike the CreateDefinition patterns).</summary>
        private bool SelectFeatureByName(IModelDoc2 model, string featureName, int mark)
        {
            foreach (IFeature f in IterFeatures(model))
            {
                string n; try { n = f.Name; } catch { continue; }
                if (n == featureName)
                {
                    try { return f.Select2(true, mark); } catch { return false; }
                }
            }
            return false;
        }

        /// <summary>Name of the feature CreateFeature just made: the returned IFeature's
        /// Name if non-null, else the last feature-tree name not present before the call
        /// (CreateFeature sometimes returns null on success). null if none appeared.</summary>
        private string ResolveCreatedFeatureName(IModelDoc2 model, IFeature feat, HashSet<string> before)
        {
            if (feat != null) { string n = SafeName(feat); if (!string.IsNullOrEmpty(n)) return n; }
            string found = null;
            foreach (string n in ListFeatureNames(model)) if (!before.Contains(n)) found = n;
            return found;
        }

        // ---- Wave E (2): document metadata (configurations + material) -------

        /// <summary>Add a configuration to the active part/assembly via
        /// IConfigurationManager.AddConfiguration2. Mirrors WinComSolidWorksClient.
        /// create_configuration; returns the configuration name (a plain string, like
        /// add_sketch_dimension). NOTE: the typed sig's 7th arg is Rebuild (the COM
        /// driver passed 0 with a "colorRef" comment — 0 == false either way).</summary>
        private object CreateConfiguration(JObject a)
        {
            string name = a.Value<string>("name");
            string parent = a.Value<string>("parent") ?? "";
            string description = a.Value<string>("description") ?? "";
            if (string.IsNullOrEmpty(name))
                throw SwOpError.BadInput("Configuration name must not be empty.");

            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocPART, (int)swDocumentTypes_e.swDocASSEMBLY);
            IConfigurationManager cfgMgr = model.ConfigurationManager as IConfigurationManager;
            if (cfgMgr == null)
                throw SwOpError.Failed("Could not access the document's ConfigurationManager.");
            Configuration created = cfgMgr.AddConfiguration2(name, "", "", 0, parent, description, false);
            if (created == null)
            {
                // Could already exist — treat that as success (idempotent), else fail.
                if (ConfigurationNames(model).Contains(name)) return name;
                throw SwOpError.Failed(
                    $"Could not create configuration '{name}'; cause unknown.");
            }
            return name;
        }

        /// <summary>Switch to a named configuration via IModelDoc2.ShowConfiguration2,
        /// verifying by read-back (the return value is unreliable in this interop).
        /// Returns the PREVIOUSLY active configuration name. Mirrors
        /// WinComSolidWorksClient.activate_configuration.</summary>
        private object ActivateConfiguration(JObject a)
        {
            string name = a.Value<string>("name");
            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocPART, (int)swDocumentTypes_e.swDocASSEMBLY);
            string previous = ActiveConfigName(model);
            if (!ConfigurationNames(model).Contains(name))
                throw SwOpError.BadInput($"Configuration '{name}' does not exist.");
            try { model.ShowConfiguration2(name); } catch { /* return value unreliable; verify by read-back */ }
            string actual = ActiveConfigName(model);
            if (actual != name)
                throw SwOpError.Failed(
                    $"Configuration '{name}' did not become active (still '{actual}').");
            return previous;
        }

        /// <summary>Delete a configuration via IModelDoc2.DeleteConfiguration2, after
        /// the WinCom guards: it must exist, not be active, and not be the last one.
        /// Verifies by re-reading the names (the bool return is unreliable). Returns
        /// the deleted name. Mirrors WinComSolidWorksClient.delete_configuration.</summary>
        private object DeleteConfiguration(JObject a)
        {
            string name = a.Value<string>("name");
            if (string.IsNullOrEmpty(name))
                throw SwOpError.BadInput("Configuration name must not be empty.");
            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocPART, (int)swDocumentTypes_e.swDocASSEMBLY);
            List<string> existing = ConfigurationNames(model);
            if (!existing.Contains(name))
                throw SwOpError.BadInput(
                    $"Configuration '{name}' does not exist. Available: [{string.Join(", ", existing)}].");
            if (name == ActiveConfigName(model))
                throw SwOpError.Failed(
                    $"Cannot delete the active configuration '{name}'. Activate a different one first via activate_configuration.");
            if (existing.Count <= 1)
                throw SwOpError.Failed("Cannot delete the only configuration in the document.");
            bool ok;
            try { ok = model.DeleteConfiguration2(name); } catch (Exception e) { throw SwOpError.Failed($"DeleteConfiguration2 failed for '{name}': {e.Message}"); }
            if (ConfigurationNames(model).Contains(name))
                throw SwOpError.Failed(
                    $"Configuration '{name}' was not deleted (DeleteConfiguration2 returned {ok} but it is still present).");
            return name;
        }

        /// <summary>Assign a material to the active part via IPartDoc.SetMaterialPropertyName2,
        /// then read back IPartDoc.MaterialIdName to confirm. Mirrors WinComSolidWorksClient.
        /// set_material. ConfigName="" = this config; Database="" = SW system DB. Locale
        /// note: installs in another language translate names, so a verbatim English name can fail the read-back
        /// check.</summary>
        private object SetMaterial(JObject a)
        {
            string name = a.Value<string>("name");
            string dbPath = a.Value<string>("database_path");  // null when omitted
            if (string.IsNullOrWhiteSpace(name))
                throw SwOpError.BadInput("name must be a non-empty string.");
            if (dbPath != null)
            {
                if (!System.IO.File.Exists(dbPath))
                    throw SwOpError.Failed(
                        $"Material database file not found: '{dbPath}'. Pass an absolute path to a .sldmat file, or omit the argument to use SolidWorks' system materials database.");
                if (!dbPath.ToLowerInvariant().EndsWith(".sldmat"))
                    throw SwOpError.Failed(
                        $"Material database must be a .sldmat file; got '{dbPath}'.");
            }

            IModelDoc2 model = ActivePart();
            IPartDoc part = model as IPartDoc;
            if (part == null)
                throw SwOpError.Failed("The active document is not a part.");
            string resolvedDb = dbPath ?? "";
            string previous = ReadMaterialName(part);
            try { part.SetMaterialPropertyName2("", resolvedDb, name); }
            catch (Exception e) { throw SwOpError.Failed($"SetMaterialPropertyName2 failed: {e.Message}"); }
            string applied = ReadMaterialName(part);
            if (applied != name)
                throw SwOpError.Failed(
                    $"SolidWorks did not apply material '{name}' from database '{resolvedDb}' — currently '{applied}'. Locale-translated installs may use a different name: call list_materials for the exact one.");
            return new Dictionary<string, object>
            {
                ["name"] = name,
                ["applied"] = true,
                ["previous"] = previous,
                ["database"] = resolvedDb,
            };
        }

        // ---- Wave E (2) helpers ----------------------------------------------

        /// <summary>All configuration names on the document. IModelDoc2.GetConfigurationNames()
        /// returns a COM string array (mirrors _configuration_names).</summary>
        private static List<string> ConfigurationNames(IModelDoc2 model)
        {
            var names = new List<string>();
            object raw;
            try { raw = model.GetConfigurationNames(); } catch { return names; }
            object[] arr = raw as object[];
            if (arr != null) foreach (object o in arr) if (o != null) names.Add(o.ToString());
            return names;
        }

        /// <summary>Active configuration name via ConfigurationManager.ActiveConfiguration.Name
        /// (all property access — mirrors _active_config_name), or "" if unavailable.</summary>
        private static string ActiveConfigName(IModelDoc2 model)
        {
            try
            {
                IConfigurationManager cm = model.ConfigurationManager as IConfigurationManager;
                if (cm == null) return "";
                Configuration cfg = cm.ActiveConfiguration;
                return cfg == null ? "" : cfg.Name;
            }
            catch { return ""; }
        }

        /// <summary>The part's material name, or null if unassigned. Reads IPartDoc.MaterialIdName
        /// ("&lt;db&gt;|&lt;name&gt;|&lt;id&gt;") and returns the middle segment (mirrors
        /// _read_material_name; avoids GetMaterialPropertyName2's BYREF arg).</summary>
        private static string ReadMaterialName(IPartDoc part)
        {
            try
            {
                string raw = part.MaterialIdName;
                if (string.IsNullOrEmpty(raw)) return null;
                string[] parts = raw.Split('|');
                if (parts.Length >= 2 && !string.IsNullOrEmpty(parts[1])) return parts[1];
                return string.IsNullOrEmpty(raw) ? null : raw;
            }
            catch { return null; }
        }

        // ---- Wave E (3): global variables (equation table) -------------------

        private static readonly string[] GlobalVarUnits = { "mm", "deg", "raw" };

        /// <summary>Add a global variable to the active doc's equation table via
        /// IEquationMgr.Add2(-1, "name" = value[units], solve), then EditRebuild3 so
        /// dependents update. Mirrors WinComSolidWorksClient.add_global_variable;
        /// returns a GlobalVariable dict.</summary>
        private object AddGlobalVariable(JObject a)
        {
            string name = a.Value<string>("name");
            double value = a.Value<double?>("value") ?? 0.0;
            string units = a.Value<string>("units") ?? "mm";
            ValidateGlobalVariableName(name);
            if (Array.IndexOf(GlobalVarUnits, units) < 0)
                throw SwOpError.BadInput($"units must be one of [{string.Join(", ", GlobalVarUnits)}]; got '{units}'.");
            string equation = FormatEquationString(name, value, units);

            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocPART, (int)swDocumentTypes_e.swDocASSEMBLY);
            IEquationMgr eqMgr = GetEquationManager(model);
            int newIndex;
            try { newIndex = eqMgr.Add2(-1, equation, true); }
            catch (Exception e) { throw SwOpError.Failed($"Could not add global variable '{name}' (equation {equation}): {e.Message}"); }
            if (newIndex < 0)
                throw SwOpError.Failed(
                    $"IEquationMgr.Add2 returned {newIndex} for {equation}. Check that the name is not already used and the equation is well-formed.");
            try { model.EditRebuild3(); } catch { }

            return GlobalVariableDict(name, value, units, equation, newIndex);
        }

        /// <summary>Update an existing global variable: locate it by LHS-name parse,
        /// then Delete + Add2 at the same index (the indexed Equation setter raises in
        /// this interop). Mirrors WinComSolidWorksClient.set_global_variable; returns a
        /// GlobalVariable dict. units default = the variable's prior units.</summary>
        private object SetGlobalVariable(JObject a)
        {
            string name = a.Value<string>("name");
            double newValue = a.Value<double?>("new_value") ?? 0.0;
            string units = a.Value<string>("units");  // null => inherit prior
            ValidateGlobalVariableName(name);

            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocPART, (int)swDocumentTypes_e.swDocASSEMBLY);
            IEquationMgr eqMgr = GetEquationManager(model);
            if (!FindGlobalVariable(eqMgr, name, out int index, out string priorUnits))
                throw SwOpError.BadInput(
                    $"Global variable '{name}' not found. Call add_global_variable first.");
            string effectiveUnits = units ?? (priorUnits ?? "mm");
            if (Array.IndexOf(GlobalVarUnits, effectiveUnits) < 0)
                throw SwOpError.BadInput($"units must be one of [{string.Join(", ", GlobalVarUnits)}]; got '{effectiveUnits}'.");
            string newEquation = FormatEquationString(name, newValue, effectiveUnits);

            try { eqMgr.Delete(index); }
            catch (Exception e) { throw SwOpError.Failed($"Could not delete previous equation for '{name}': {e.Message}"); }
            int newIndex;
            try { newIndex = eqMgr.Add2(index, newEquation, true); }
            catch (Exception e) { throw SwOpError.Failed($"Could not re-insert global variable '{name}' with equation {newEquation}: {e.Message}"); }
            if (newIndex < 0)
                throw SwOpError.Failed(
                    $"IEquationMgr.Add2 returned {newIndex} for {newEquation}.");
            try { model.EditRebuild3(); } catch { }

            return GlobalVariableDict(name, newValue, effectiveUnits, newEquation, newIndex);
        }

        // ---- Wave E (3) helpers ----------------------------------------------

        private static Dictionary<string, object> GlobalVariableDict(string name, double value, string units, string equation, int index) =>
            new Dictionary<string, object>
            {
                ["name"] = name,
                ["value"] = value,
                ["units"] = units,
                ["equation"] = equation,
                ["index"] = index,
            };

        /// <summary>SW disallows quotes, =, comma, and @ in equation variable names
        /// (mirrors _validate_global_variable_name; ValueError).</summary>
        private static void ValidateGlobalVariableName(string name)
        {
            if (string.IsNullOrEmpty(name))
                throw SwOpError.BadInput("Global variable name must be a non-empty string.");
            foreach (char c in name)
                if ("\"'=,@".IndexOf(c) >= 0)
                    throw SwOpError.BadInput(
                        $"Global variable name '{name}' contains forbidden characters; SW equation names cannot include quotes, =, comma, or @.");
        }

        /// <summary>Format the SW equation string for one global variable (mirrors
        /// _format_equation_string): integer values lose the trailing .0, and the value
        /// is always written with an INVARIANT '.' decimal (SW's parser rejects the
        /// comma decimal of an OS locale such as es-MX). "raw" omits the unit suffix.</summary>
        private static string FormatEquationString(string name, double value, string units)
        {
            string vStr;
            if (!double.IsInfinity(value) && !double.IsNaN(value) && value == Math.Truncate(value))
                vStr = ((long)value).ToString(System.Globalization.CultureInfo.InvariantCulture);
            else
                vStr = value.ToString("R", System.Globalization.CultureInfo.InvariantCulture);
            return units == "raw" ? $"\"{name}\" = {vStr}" : $"\"{name}\" = {vStr}{units}";
        }

        /// <summary>IEquationMgr from the active doc (mirrors _get_equation_manager).</summary>
        private static IEquationMgr GetEquationManager(IModelDoc2 model)
        {
            IEquationMgr eqMgr;
            try { eqMgr = model.GetEquationMgr(); }
            catch (Exception e) { throw SwOpError.Failed($"Could not access IEquationMgr on the active document: {e.Message}"); }
            if (eqMgr == null)
                throw SwOpError.Failed("model.GetEquationMgr returned null.");
            return eqMgr;
        }

        /// <summary>Scan the equation table for the entry whose LHS name matches, and
        /// infer its units from the RHS suffix (mm/deg/raw). Mirrors
        /// _find_global_variable. Returns false (index=-1) if not present.</summary>
        private static bool FindGlobalVariable(IEquationMgr eqMgr, string name, out int index, out string units)
        {
            index = -1; units = null;
            int count;
            try { count = eqMgr.GetCount(); } catch { count = 0; }
            for (int i = 0; i < count; i++)
            {
                string eq;
                try { eq = eqMgr.Equation[i]; } catch { continue; }
                if (eq == null) continue;
                int eqPos = eq.IndexOf('=');
                if (eqPos < 0) continue;
                string lhs = eq.Substring(0, eqPos).Trim().Trim('"').Trim();
                if (lhs != name) continue;
                string rhs = eq.Substring(eqPos + 1).Trim();
                units = rhs.EndsWith("mm") ? "mm" : (rhs.EndsWith("deg") ? "deg" : "raw");
                index = i;
                return true;
            }
            return false;
        }

        // ---- Wave F (1): assembly foundation (read + insert) -----------------

        /// <summary>Read the active assembly: title, modified flag, active/all configs,
        /// top-level components, and mates. Mirrors WinComSolidWorksClient.
        /// get_active_assembly_info (returns an AssemblyInfo dict).</summary>
        private object ActiveAssemblyInfo()
        {
            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocASSEMBLY);
            bool isModified;
            try { isModified = model.GetSaveFlag(); } catch { isModified = false; }
            return new Dictionary<string, object>
            {
                ["name"] = PartTitle(model),
                ["is_modified"] = isModified,
                ["active_config"] = ActiveConfigName(model),
                ["configurations"] = ConfigurationNames(model),
                ["components"] = ComponentDicts(model),
                ["mates"] = MateDicts(model),
            };
        }

        /// <summary>Insert a component (.sldprt/.sldasm) into the active assembly via
        /// IAssemblyDoc.AddComponent5. Mirrors WinComSolidWorksClient.insert_component:
        /// AddComponent5 returns null for a file not already loaded, so on null we
        /// pre-open the file (OpenDoc) and retry, then re-activate the assembly (the
        /// OpenDoc can steal active-doc focus). Returns a Component dict.</summary>
        private object InsertComponent(JObject a)
        {
            string filePath = a.Value<string>("file_path");
            double xMm = a.Value<double?>("x_mm") ?? 0.0;
            double yMm = a.Value<double?>("y_mm") ?? 0.0;
            double zMm = a.Value<double?>("z_mm") ?? 0.0;
            string configName = a.Value<string>("config_name") ?? "";
            if (string.IsNullOrEmpty(filePath))
                throw SwOpError.BadInput("file_path must not be empty.");

            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocASSEMBLY);
            IAssemblyDoc asm = model as IAssemblyDoc;
            if (asm == null)
                throw SwOpError.Failed("The active document is not an assembly.");
            try { model.ClearSelection2(true); } catch { }
            double xM = xMm * MetersPerMm, yM = yMm * MetersPerMm, zM = zMm * MetersPerMm;

            IComponent2 comp = asm.AddComponent5(filePath, 0 /*swAddComponentConfigOptions_CurrentSelectedConfig*/, "", false, configName, xM, yM, zM);
            if (comp == null)
            {
                // AddComponent5 returns null for files not loaded in SW — pre-open, then retry.
                try { _sw.OpenDoc(filePath, (int)swDocumentTypes_e.swDocPART); }
                catch { try { _sw.OpenDoc(filePath, (int)swDocumentTypes_e.swDocASSEMBLY); } catch { } }
                comp = asm.AddComponent5(filePath, 0, "", false, configName, xM, yM, zM);
            }
            if (comp == null)
                throw SwOpError.Failed(
                    $"Could not insert component '{filePath}' — the file may be missing or the active document is not an assembly.");

            string name;
            try { name = comp.Name2; } catch { name = filePath; }

            // The OpenDoc fallback can leave the just-opened part as the active doc;
            // re-activate the assembly so later mate/inspection calls hit the right doc.
            try
            {
                string asmTitle = PartTitle(model);
                IModelDoc2 cur = _sw.ActiveDoc as IModelDoc2;
                string curTitle = cur != null ? PartTitle(cur) : "";
                if (!string.IsNullOrEmpty(asmTitle) && curTitle != asmTitle)
                {
                    int errs = 0;
                    _sw.ActivateDoc2(asmTitle, false, ref errs);
                }
            }
            catch { }

            return new Dictionary<string, object>
            {
                ["name"] = name,
                ["path"] = filePath,
                ["suppressed"] = false,
                // SW auto-fixes the first inserted component; the Python side's
                // verify_assembly_report floating gate keys on this.
                ["fixed"] = IsFixedSafe(comp),
            };
        }

        /// <summary>IComponent2.IsFixed with a guarded read — false when the
        /// handle is null/unreadable. Mirrors the Python _component_is_fixed.</summary>
        private static bool IsFixedSafe(IComponent2 comp)
        {
            try { return comp != null && comp.IsFixed(); }
            catch { return false; }
        }

        /// <summary>Set a component's pose (assembly-frame origin in mm + optional 3x3
        /// rotation rows) via IComponent2.Transform2 — the API equivalent of dragging a
        /// component before mating. Returns the pose read back after EditRebuild3 plus
        /// a `moved` flag: a FIXED component (or one whose pose is fully mate-driven)
        /// snaps back on rebuild, and that must be reported, not assumed.</summary>
        private object MoveComponent(JObject a)
        {
            string name = a.Value<string>("component_name");
            if (string.IsNullOrEmpty(name))
                throw SwOpError.BadInput("component_name must not be empty.");
            JArray origin = a["origin_mm"] as JArray;
            if (origin == null || origin.Count != 3)
                throw SwOpError.BadInput("origin_mm must be [x, y, z] in mm.");
            JArray rot = a["rotation_rows"] as JArray;  // optional; 9 row-major entries
            if (rot != null && rot.Count != 9)
                throw SwOpError.BadInput(
                    "rotation_rows must have 9 values (3x3 matrix rows) or be null.");

            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocASSEMBLY);
            IComponent2 comp = FindComponent(model, name);
            if (comp == null)
                throw SwOpError.Failed(
                    $"Component '{name}' not found in the active assembly.");

            MathTransform xf = comp.Transform2;
            if (xf == null)
                throw SwOpError.Failed(
                    $"Could not read Transform2 of '{name}'.");
            double[] data = xf.ArrayData as double[];
            if (data == null || data.Length < 16)
                throw SwOpError.Failed(
                    $"Unreadable Transform2.ArrayData for '{name}'.");

            if (rot != null)
                for (int i = 0; i < 9; i++) data[i] = rot[i].Value<double>();
            data[9] = origin[0].Value<double>() * MetersPerMm;
            data[10] = origin[1].Value<double>() * MetersPerMm;
            data[11] = origin[2].Value<double>() * MetersPerMm;
            data[12] = 1.0;  // scale

            xf.ArrayData = data;
            comp.Transform2 = xf;
            try { model.EditRebuild3(); } catch { }

            // Receipt: read the pose back POST-rebuild (mates may have re-solved).
            double[] after = null;
            try { after = comp.Transform2?.ArrayData as double[]; } catch { }
            double[] afterMm = (after != null && after.Length >= 12)
                ? new[] { MmFromM(after[9]), MmFromM(after[10]), MmFromM(after[11]) }
                : null;
            bool moved = afterMm != null
                && Math.Abs(afterMm[0] - origin[0].Value<double>()) < 0.01
                && Math.Abs(afterMm[1] - origin[1].Value<double>()) < 0.01
                && Math.Abs(afterMm[2] - origin[2].Value<double>()) < 0.01;
            return new Dictionary<string, object>
            {
                ["name"] = name,
                ["requested_origin_mm"] = new[] { origin[0].Value<double>(), origin[1].Value<double>(), origin[2].Value<double>() },
                ["origin_mm"] = afterMm,
                ["rotation_rows"] = (after != null && after.Length >= 9)
                    ? new[] { after[0], after[1], after[2], after[3], after[4], after[5], after[6], after[7], after[8] }
                    : null,
                ["moved"] = moved,
            };
        }

        // ---- Wave F (1) helpers ----------------------------------------------

        /// <summary>Top-level components as dicts (mirrors _iter_components):
        /// GetComponents(false) -> Name2 / GetPathName / GetSuppression
        /// (0=suppressed, 1=lightweight, 2=resolved).</summary>
        private static List<object> ComponentDicts(IModelDoc2 model)
        {
            var result = new List<object>();
            IAssemblyDoc asm = model as IAssemblyDoc;
            if (asm == null) return result;
            object raw;
            try { raw = asm.GetComponents(false); } catch { return result; }
            object[] comps = raw as object[];
            if (comps == null) return result;
            foreach (object o in comps)
            {
                IComponent2 comp = o as IComponent2;
                if (comp == null) continue;
                string name;
                try { name = comp.Name2; } catch { continue; }
                string path;
                try { path = comp.GetPathName() ?? ""; } catch { path = ""; }
                int stateInt;
                try { stateInt = comp.GetSuppression(); } catch { stateInt = 2; }
                string state = stateInt == 0 ? "suppressed" : (stateInt == 1 ? "lightweight" : "resolved");
                // Pose readback (mm origin + 3x3 rotation rows) so callers can verify
                // placement without raw COM — the receipt move_component/place_and_mate
                // check against. null when the transform isn't readable.
                double[] originMm = null;
                double[] rotationRows = null;
                try
                {
                    double[] t = comp.Transform2?.ArrayData as double[];
                    if (t != null && t.Length >= 13)
                    {
                        rotationRows = new[] { t[0], t[1], t[2], t[3], t[4], t[5], t[6], t[7], t[8] };
                        originMm = new[] { MmFromM(t[9]), MmFromM(t[10]), MmFromM(t[11]) };
                    }
                }
                catch { }
                result.Add(new Dictionary<string, object>
                {
                    ["name"] = name,
                    ["path"] = path,
                    ["suppressed"] = stateInt == 0,
                    ["state"] = state,
                    ["fixed"] = IsFixedSafe(comp),
                    ["origin_mm"] = originMm,
                    ["rotation_rows"] = rotationRows,
                });
            }
            return result;
        }

        /// <summary>Mates as dicts (mirrors _iter_mates): top-level features whose
        /// GetTypeName2 starts with "Mate" (excluding the "MateGroup" folder).
        /// Each mate is enriched via IMate2 (GetSpecificFeature2): participating
        /// component instance names (IMateEntity2.ReferenceComponent.Name2 — null
        /// for assembly-level references) and the dimension value for distance /
        /// angle mates (DisplayDimension2(0) → GetDimension2(0) → SystemValue,
        /// SI meters/radians). Every read is guarded per-mate: introspection
        /// failure degrades that field to "?" / null, never breaks enumeration.</summary>
        private static List<object> MateDicts(IModelDoc2 model)
        {
            var result = new List<object>();
            foreach (IFeature f in IterFeatures(model))
            {
                string typeStr;
                try { typeStr = f.GetTypeName2(); } catch { continue; }
                if (typeStr == null || !typeStr.StartsWith("Mate") || typeStr == "MateGroup") continue;
                string name;
                try { name = f.Name; } catch { continue; }
                bool supp;
                try { supp = f.IsSuppressed(); } catch { supp = false; }
                string normType = NormalizeMateType(typeStr);

                string[] components = { "?", "?" };
                object distanceMm = null;
                object angleDeg = null;
                try
                {
                    IMate2 mate2 = f.GetSpecificFeature2() as IMate2;
                    if (mate2 != null)
                    {
                        var names = new List<string>();
                        int entityCount = 0;
                        try { entityCount = mate2.GetMateEntityCount(); } catch { }
                        for (int i = 0; i < entityCount; i++)
                        {
                            try
                            {
                                IMateEntity2 ent = mate2.MateEntity(i) as IMateEntity2;
                                IComponent2 comp = ent == null ? null : ent.ReferenceComponent as IComponent2;
                                // ReferenceComponent is null for assembly-level
                                // references (top-level planes/axes/origin).
                                string cn = comp == null ? "(assembly)" : comp.Name2;
                                if (cn != null && !names.Contains(cn)) names.Add(cn);
                            }
                            catch { }
                        }
                        if (names.Count > 0)
                            components = new[]
                            {
                                names[0],
                                names.Count > 1 ? names[1] : names[0],
                            };

                        if (normType == "distance" || normType == "angle")
                        {
                            try
                            {
                                IDisplayDimension dd = mate2.get_DisplayDimension2(0) as IDisplayDimension;
                                IDimension dim = dd == null ? null : dd.GetDimension2(0) as IDimension;
                                if (dim != null)
                                {
                                    double si = dim.SystemValue;  // meters / radians
                                    if (normType == "distance") distanceMm = MmFromM(si);
                                    else angleDeg = si * 180.0 / Math.PI;
                                }
                            }
                            catch { }
                        }
                    }
                }
                catch { }

                result.Add(new Dictionary<string, object>
                {
                    ["name"] = name,
                    ["type"] = normType,
                    ["components"] = components,
                    ["distance_mm"] = distanceMm,
                    ["angle_deg"] = angleDeg,
                    ["suppressed"] = supp,
                });
            }
            return result;
        }

        /// <summary>SW mate type-name -> normalized type (mirrors _normalize_mate_type
        /// + _MATE_TYPE_MAP).</summary>
        private static string NormalizeMateType(string t)
        {
            switch (t)
            {
                case "MateConcentric": return "concentric";
                case "MateCoincident": return "coincident";
                case "MateDistance":
                case "MateDistanceDim": return "distance";
                case "MatePlanarAngleDim":  // SW's feature name for an angle mate
                case "MateAngular": return "angle";
                default: return t.ToLowerInvariant().Replace("mate", "");
            }
        }

        // ---- Wave F (2): mates (AddMate3 by entity name) ---------------------

        private const int SwMateCoincident = 0;
        private const int SwMateConcentric = 1;
        private const int SwMateDistance = 5;
        private const int SwMateAngle = 6;
        private const int SwMateAlignAligned = 0;
        private const int SwMateAlignAntialigned = 1;

        private object AddConcentricMate(JObject a) =>
            AddMateCore(SwMateConcentric, "concentric", a.Value<string>("entity1_id"), a.Value<string>("entity2_id"),
                        a.Value<string>("align") ?? "ALIGNED", null, null);

        private object AddCoincidentMate(JObject a) =>
            AddMateCore(SwMateCoincident, "coincident", a.Value<string>("entity1_id"), a.Value<string>("entity2_id"),
                        a.Value<string>("align") ?? "ALIGNED", null, null);

        private object AddDistanceMate(JObject a) =>
            AddMateCore(SwMateDistance, "distance", a.Value<string>("entity1_id"), a.Value<string>("entity2_id"),
                        a.Value<string>("align") ?? "ALIGNED", a.Value<double?>("distance_mm"), null);

        private object AddAngleMate(JObject a)
        {
            double? angleDeg = a.Value<double?>("angle_deg");
            double? angleRad = angleDeg.HasValue ? (double?)(angleDeg.Value * Math.PI / 180.0) : null;
            return AddMateCore(SwMateAngle, "angle", a.Value<string>("entity1_id"), a.Value<string>("entity2_id"),
                               a.Value<string>("align") ?? "ALIGNED", null, angleRad);
        }

        /// <summary>Select two entities by name and create a mate via IAssemblyDoc.AddMate3.
        /// Mirrors WinComSolidWorksClient._add_mate: the typed AddMate3 takes the BYREF
        /// errorStatus as an out param (the COM driver needed InvokeTypes for it). Entity
        /// names are locale- and modeling-order-sensitive — copy them from
        /// get_active_assembly_info; the component names are ignored (the entity string
        /// already encodes the component). The new mate's name is read from the last
        /// Mate feature (AddMate3's IMate2.Name is unreliable). Returns a Mate dict.</summary>
        private object AddMateCore(int mateTypeInt, string label, string entity1, string entity2,
                                   string align, double? distanceMm, double? angleRad)
        {
            if (align != "ALIGNED" && align != "ANTIALIGNED")
                throw SwOpError.BadInput($"align must be 'ALIGNED' or 'ANTIALIGNED'; got '{align}'.");
            if (string.IsNullOrEmpty(entity1) || string.IsNullOrEmpty(entity2))
                throw SwOpError.BadInput("entity1_id and entity2_id must be non-empty strings.");
            int alignInt = align == "ALIGNED" ? SwMateAlignAligned : SwMateAlignAntialigned;

            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocASSEMBLY);
            IAssemblyDoc asm = model as IAssemblyDoc;
            if (asm == null)
                throw SwOpError.Failed("The active document is not an assembly.");
            ModelDocExtension ext = model.Extension;
            try { model.ClearSelection2(true); } catch { }
            bool ok1 = SelectEntity(ext, entity1, false);
            bool ok2 = SelectEntity(ext, entity2, true);
            if (!ok1 || !ok2)
                throw SwOpError.Failed(
                    $"SelectByID2 failed for '{entity1}' or '{entity2}'. Names follow the SolidWorks UI language: copy them from get_active_assembly_info, e.g. 'Front Plane@Part-1@Assembly'.");

            double distM = distanceMm.HasValue ? distanceMm.Value * MetersPerMm : 0.0;
            double angleR = angleRad ?? 0.0;
            Mate2 mateObj;
            int errStatus = 0;
            try
            {
                mateObj = asm.AddMate3(mateTypeInt, alignInt, false, distM, distM, distM, 1.0, 1.0,
                                       angleR, angleR, angleR, false, out errStatus);
            }
            catch (Exception e) { throw SwOpError.Failed($"Could not create the {label} mate: {e.Message}"); }
            if (mateObj == null)
                throw SwOpError.Failed(
                    $"Could not create mate (errorStatus={errStatus}). The two selected entities ('{entity1}', '{entity2}') may not be geometrically valid for a {label} mate.");

            // AddMate3's IMate2.Name is unreliable here; the new mate is the last Mate feature.
            string mateName = label;
            List<object> mates = MateDicts(model);
            if (mates.Count > 0 && mates[mates.Count - 1] is Dictionary<string, object> last
                && last.TryGetValue("name", out object nm) && nm != null)
                mateName = nm.ToString();

            return new Dictionary<string, object>
            {
                ["name"] = mateName,
                ["type"] = label,
                ["components"] = new[] { entity1, entity2 },
                ["distance_mm"] = distanceMm.HasValue ? (object)distanceMm.Value : null,
                ["angle_deg"] = angleRad.HasValue ? (object)(angleRad.Value * 180.0 / Math.PI) : null,
                ["suppressed"] = false,
            };
        }

        /// <summary>Select a mate entity by name: the type its name suggests first, then
        /// the others, as the name may be in any language. Mirrors _select_entity.</summary>
        private static bool SelectEntity(ModelDocExtension ext, string name, bool append)
        {
            string hint = EntityTypeHint(name);
            if (ext.SelectByID2(name, hint, 0, 0, 0, append, 1, null, 0)) return true;
            foreach (string type in new[] { "FACE", "EDGE", "PLANE", "AXIS", "VERTEX" })
                if (type != hint && ext.SelectByID2(name, type, 0, 0, 0, append, 1, null, 0)) return true;
            return false;
        }

        /// <summary>Infer the SelectByID2 Type string from an entity name's head token
        /// (mirrors _entity_type_hint): FACE/EDGE/VERTEX/PLANE/AXIS, default FACE.</summary>
        private static string EntityTypeHint(string entityName)
        {
            string head = (entityName ?? "").Split('@')[0].ToLowerInvariant();
            if (head.StartsWith("face")) return "FACE";
            if (head.StartsWith("edge")) return "EDGE";
            if (head.StartsWith("vertex")) return "VERTEX";
            if (head.StartsWith("plane")
                || head == "front plane" || head == "top plane" || head == "right plane") return "PLANE";
            if (head.StartsWith("axis")) return "AXIS";
            return "FACE";
        }

        // ---- Wave F (3): face-position mating + component stacking -----------

        /// <summary>Face position -> (axis, sign) in the component's LOCAL frame
        /// (mirrors _FACE_POSITIONS). Returns false for an unknown position.</summary>
        private static bool FacePosition(string pos, out string axis, out int sign)
        {
            switch (pos)
            {
                case "top": axis = "Y"; sign = 1; return true;
                case "bottom": axis = "Y"; sign = -1; return true;
                case "right": axis = "X"; sign = 1; return true;
                case "left": axis = "X"; sign = -1; return true;
                case "front": axis = "Z"; sign = -1; return true;
                case "back": axis = "Z"; sign = 1; return true;
                default: axis = null; sign = 0; return false;
            }
        }

        private static string OppositeFaceOf(string pos)
        {
            switch (pos)
            {
                case "top": return "bottom"; case "bottom": return "top";
                case "left": return "right"; case "right": return "left";
                case "front": return "back"; case "back": return "front";
                default: return null;
            }
        }

        // The negative-direction face on each axis (mirrors _AXIS_FACES[axis][0]).
        private static string AxisNegFaceOf(string axis)
        {
            switch (axis) { case "X": return "left"; case "Y": return "bottom"; case "Z": return "front"; default: return null; }
        }

        /// <summary>Mate two components by named face positions (mirrors
        /// add_mate_by_face_position): resolve each face by local-frame position,
        /// select both via IEntity.Select4, AddMate3. Callable internally (stack_components)
        /// so it takes the model + typed args. Returns a Mate dict.</summary>
        private object AddMateFaceCore(IModelDoc2 model, string comp1Name, string face1Pos,
                                       string comp2Name, string face2Pos, string mateType,
                                       double distanceMm, string align)
        {
            if (!FacePosition(face1Pos, out _, out _) || !FacePosition(face2Pos, out _, out _))
                throw SwOpError.BadInput("face_position must be one of [top, bottom, left, right, front, back].");
            if (mateType != "coincident" && mateType != "distance")
                throw SwOpError.BadInput($"mate_type must be 'coincident' or 'distance'; got '{mateType}'.");
            if (align != "ALIGNED" && align != "ANTIALIGNED")
                throw SwOpError.BadInput($"align must be 'ALIGNED' or 'ANTIALIGNED'; got '{align}'.");

            IComponent2 c1 = FindComponent(model, comp1Name);
            if (c1 == null) throw SwOpError.BadInput($"Component '{comp1Name}' not found.");
            IComponent2 c2 = FindComponent(model, comp2Name);
            if (c2 == null) throw SwOpError.BadInput($"Component '{comp2Name}' not found.");

            IFace2 f1 = FaceAtPosition(c1, face1Pos);
            IFace2 f2 = FaceAtPosition(c2, face2Pos);
            if (f1 == null)
                throw SwOpError.Failed($"Could not find the '{face1Pos}' face on '{comp1Name}'. Geometry may not be axis-aligned or have 6 box-style faces.");
            if (f2 == null)
                throw SwOpError.Failed($"Could not find the '{face2Pos}' face on '{comp2Name}'.");

            IAssemblyDoc asm = model as IAssemblyDoc;
            try { model.ClearSelection2(true); } catch { }
            IEntity e1 = f1 as IEntity, e2 = f2 as IEntity;
            bool ok1 = e1 != null && e1.Select4(false, null);
            bool ok2 = e2 != null && e2.Select4(true, null);
            if (!ok1 || !ok2)
                throw SwOpError.Failed($"Face selection failed for {comp1Name}/{face1Pos} or {comp2Name}/{face2Pos}.");

            int mateTypeInt = mateType == "coincident" ? SwMateCoincident : SwMateDistance;
            int alignInt = align == "ALIGNED" ? SwMateAlignAligned : SwMateAlignAntialigned;
            double distM = mateType == "distance" ? distanceMm * MetersPerMm : 0.0;
            Mate2 mateObj;
            int errStatus = 0;
            try { mateObj = asm.AddMate3(mateTypeInt, alignInt, false, distM, distM, distM, 1.0, 1.0, 0.0, 0.0, 0.0, false, out errStatus); }
            catch (Exception ex) { throw SwOpError.Failed($"Could not create the mate: {ex.Message}"); }
            if (mateObj == null)
                throw SwOpError.Failed(
                    $"Could not create mate (errorStatus={errStatus}). The {face1Pos}-{face2Pos} face pair may not be geometrically valid for this mate type.");

            string mateName = mateType;
            List<object> mates = MateDicts(model);
            if (mates.Count > 0 && mates[mates.Count - 1] is Dictionary<string, object> last
                && last.TryGetValue("name", out object nm) && nm != null)
                mateName = nm.ToString();

            return new Dictionary<string, object>
            {
                ["name"] = mateName,
                ["type"] = mateType,
                ["components"] = new[] { comp1Name, comp2Name },
                ["distance_mm"] = mateType == "distance" ? (object)distanceMm : null,
                ["angle_deg"] = null,
                ["suppressed"] = false,
            };
        }

        private object AddMateByFacePosition(JObject a)
        {
            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocASSEMBLY);
            return AddMateFaceCore(model,
                a.Value<string>("component1_name"), a.Value<string>("face1_position"),
                a.Value<string>("component2_name"), a.Value<string>("face2_position"),
                a.Value<string>("mate_type") ?? "coincident",
                a.Value<double?>("distance_mm") ?? 0.0,
                a.Value<string>("align") ?? "ANTIALIGNED");
        }

        /// <summary>Fully constrain two components stacked: the touching face pair
        /// (antialigned) + the two perpendicular-axis faces (aligned) = 3 mates.
        /// Mirrors stack_components. The two positions must be opposite ends of the
        /// same axis. Returns the 3 Mate dicts in creation order.</summary>
        private object StackComponents(JObject a)
        {
            string c1 = a.Value<string>("component1_name");
            string f1 = a.Value<string>("face1_position");
            string c2 = a.Value<string>("component2_name");
            string f2 = a.Value<string>("face2_position");
            if (!FacePosition(f1, out string axis1, out _) || !FacePosition(f2, out _, out _))
                throw SwOpError.BadInput("face_position must be one of [top, bottom, left, right, front, back].");
            if (OppositeFaceOf(f1) != f2)
                throw SwOpError.BadInput(
                    $"For stacking, faces must be opposite ends of the same axis (e.g. 'top'+'bottom'). Got {f1}+{f2}.");

            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocASSEMBLY);
            var result = new List<object>();
            // 1: touching faces, antialigned so the parts physically touch.
            result.Add(AddMateFaceCore(model, c1, f1, c2, f2, "coincident", 0.0, "ANTIALIGNED"));
            // 2 & 3: align the negative-direction face on each perpendicular axis.
            foreach (string ax in new[] { "X", "Y", "Z" })
            {
                if (ax == axis1) continue;
                string faceName = AxisNegFaceOf(ax);
                result.Add(AddMateFaceCore(model, c1, faceName, c2, faceName, "coincident", 0.0, "ALIGNED"));
            }
            return result;
        }

        private static IComponent2 FindComponent(IModelDoc2 model, string name)
        {
            IAssemblyDoc asm = model as IAssemblyDoc;
            if (asm == null) return null;
            object raw;
            try { raw = asm.GetComponents(false); } catch { return null; }
            object[] comps = raw as object[];
            if (comps == null) return null;
            foreach (object o in comps)
            {
                IComponent2 c = o as IComponent2;
                if (c == null) continue;
                try { if (c.Name2 == name) return c; } catch { }
            }
            return null;
        }

        /// <summary>The component's planar face whose outward normal points along the
        /// named LOCAL-frame position. Mirrors _face_at_position: body centroid from the
        /// union of face boxes, then the face whose thinnest-extent axis = the position's
        /// axis and whose center is on the matching side (most extreme wins).</summary>
        private static IFace2 FaceAtPosition(IComponent2 comp, string position)
        {
            if (!FacePosition(position, out string targetAxis, out int targetSign)) return null;
            object bodyRaw;
            try { bodyRaw = comp.GetBody(); } catch { return null; }
            IBody2 body = bodyRaw as IBody2;
            if (body == null) return null;
            object facesRaw;
            try { facesRaw = body.GetFaces(); } catch { return null; }
            object[] faces = facesRaw as object[];
            if (faces == null) return null;

            double xMin = double.PositiveInfinity, yMin = double.PositiveInfinity, zMin = double.PositiveInfinity;
            double xMax = double.NegativeInfinity, yMax = double.NegativeInfinity, zMax = double.NegativeInfinity;
            var fList = new List<IFace2>();
            var bList = new List<double[]>();
            foreach (object o in faces)
            {
                IFace2 face = o as IFace2;
                if (face == null) continue;
                double[] box;
                try { box = face.GetBox() as double[]; } catch { continue; }
                if (box == null || box.Length < 6) continue;
                fList.Add(face); bList.Add(box);
                xMin = Math.Min(xMin, box[0]); yMin = Math.Min(yMin, box[1]); zMin = Math.Min(zMin, box[2]);
                xMax = Math.Max(xMax, box[3]); yMax = Math.Max(yMax, box[4]); zMax = Math.Max(zMax, box[5]);
            }
            if (fList.Count == 0) return null;
            double cx = (xMin + xMax) / 2, cy = (yMin + yMax) / 2, cz = (zMin + zMax) / 2;

            IFace2 best = null;
            double bestScore = double.NegativeInfinity;
            for (int i = 0; i < fList.Count; i++)
            {
                double[] box = bList[i];
                double dx = box[3] - box[0], dy = box[4] - box[1], dz = box[5] - box[2];
                string axis; double posAlong;
                if (dx <= dy && dx <= dz) { axis = "X"; posAlong = (box[0] + box[3]) / 2 - cx; }
                else if (dy <= dx && dy <= dz) { axis = "Y"; posAlong = (box[1] + box[4]) / 2 - cy; }
                else { axis = "Z"; posAlong = (box[2] + box[5]) / 2 - cz; }
                int sign = posAlong > 0 ? 1 : -1;
                if (axis == targetAxis && sign == targetSign)
                {
                    double score = Math.Abs(posAlong);
                    if (score > bestScore) { bestScore = score; best = fList[i]; }
                }
            }
            return best;
        }

        // ---- Wave F (4): component suppression (across configurations) -------

        private const int SwCompStateSuppressed = 0;   // swComponentSuppressionState_e
        private const int SwCompStateLightweight = 1;
        private const int SwCompStateResolved = 2;
        private static readonly string[] ValidComponentStates = { "suppressed", "resolved", "lightweight" };

        /// <summary>Resolve the desired component state from `state` (string) and the
        /// legacy `suppressed` bool — exactly one must be given (mirrors
        /// _resolve_component_state). ValueError on conflict / missing / invalid.</summary>
        private static string ResolveComponentState(bool? suppressed, string state)
        {
            if (state != null && suppressed != null)
                throw SwOpError.BadInput($"Pass either `state` or `suppressed`, not both. state={state}, suppressed={suppressed}.");
            if (state != null)
            {
                if (Array.IndexOf(ValidComponentStates, state) < 0)
                    throw SwOpError.BadInput($"state must be one of [{string.Join(", ", ValidComponentStates)}]; got '{state}'.");
                return state;
            }
            if (suppressed == null)
                throw SwOpError.BadInput("Must specify either `state` or `suppressed`.");
            return suppressed.Value ? "suppressed" : "resolved";
        }

        private static int ComponentStateToInt(string state)
        {
            switch (state)
            {
                case "suppressed": return SwCompStateSuppressed;
                case "lightweight": return SwCompStateLightweight;
                default: return SwCompStateResolved;
            }
        }

        /// <summary>Set one component's state across one or more configs (mirrors
        /// set_component_suppression). Returns a Component dict.</summary>
        private object SetComponentSuppression(JObject a)
        {
            string componentName = a.Value<string>("component_name");
            bool? suppressed = a.Value<bool?>("suppressed");
            string state = a.Value<string>("state");
            string configScope = a.Value<string>("config_scope") ?? "this";
            List<string> configNames = StringList(a["config_names"]);

            string targetState = ResolveComponentState(suppressed, state);
            ValidateConfigScope(configScope, configNames);

            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocASSEMBLY);
            ApplyComponentSuppression(model, new List<string> { componentName }, ComponentStateToInt(targetState),
                                      configScope, configNames, raiseIfMissing: true);

            IComponent2 comp = FindComponent(model, componentName);
            return ComponentSuppressionDict(componentName, comp, targetState);
        }

        /// <summary>Set the SAME state on several components in one config-switch pass
        /// (mirrors set_components_suppression). Returns a list[Component].</summary>
        private object SetComponentsSuppression(JObject a)
        {
            List<string> componentNames = StringList(a["component_names"]);
            string state = a.Value<string>("state") ?? "suppressed";
            string configScope = a.Value<string>("config_scope") ?? "this";
            List<string> configNames = StringList(a["config_names"]);

            if (componentNames == null || componentNames.Count == 0)
                throw SwOpError.BadInput("component_names must not be empty.");
            if (Array.IndexOf(ValidComponentStates, state) < 0)
                throw SwOpError.BadInput($"state must be one of [{string.Join(", ", ValidComponentStates)}]; got '{state}'.");
            ValidateConfigScope(configScope, configNames);

            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocASSEMBLY);
            // Validate all names exist (in any one config) up-front.
            var existing = new HashSet<string>();
            foreach (object o in ComponentDicts(model))
                if (o is Dictionary<string, object> d && d.TryGetValue("name", out object n) && n != null) existing.Add(n.ToString());
            var missing = new List<string>();
            foreach (string nm in componentNames) if (!existing.Contains(nm)) missing.Add(nm);
            if (missing.Count > 0)
                throw SwOpError.BadInput($"Components not found in the active assembly: [{string.Join(", ", missing)}].");

            ApplyComponentSuppression(model, componentNames, ComponentStateToInt(state),
                                      configScope, configNames, raiseIfMissing: false);

            var result = new List<object>();
            foreach (string nm in componentNames)
                result.Add(ComponentSuppressionDict(nm, FindComponent(model, nm), state));
            return result;
        }

        // ---- Wave F (4) helpers ----------------------------------------------

        private static void ValidateConfigScope(string configScope, List<string> configNames)
        {
            if (configScope != "this" && configScope != "all" && configScope != "specific")
                throw SwOpError.BadInput($"config_scope must be 'this', 'all', or 'specific'; got '{configScope}'.");
            if (configScope == "specific" && (configNames == null || configNames.Count == 0))
                throw SwOpError.BadInput("config_scope='specific' requires a non-empty config_names list.");
        }

        /// <summary>Apply a component-suppression state across the resolved configs.
        /// Per-config + lightweight only take via ShowConfiguration2 + a re-found
        /// (config-bound) IComponent2 + SetSuppression, restoring the original config
        /// (mirrors the WinCom config-switch loop).</summary>
        private void ApplyComponentSuppression(IModelDoc2 model, List<string> names, int stateInt,
                                               string configScope, List<string> configNames, bool raiseIfMissing)
        {
            List<string> configsToSet;
            if (configScope == "this") configsToSet = new List<string> { ActiveConfigName(model) };
            else if (configScope == "all") configsToSet = ConfigurationNames(model);
            else
            {
                List<string> available = ConfigurationNames(model);
                var unknown = new List<string>();
                foreach (string n in configNames) if (!available.Contains(n)) unknown.Add(n);
                if (unknown.Count > 0)
                    throw SwOpError.BadInput($"Unknown configuration(s): [{string.Join(", ", unknown)}]. Available: [{string.Join(", ", available)}].");
                configsToSet = configNames;
            }

            string originalActive = ActiveConfigName(model);
            try
            {
                foreach (string cfg in configsToSet)
                {
                    if (!string.IsNullOrEmpty(cfg) && cfg != ActiveConfigName(model))
                    {
                        try { model.ShowConfiguration2(cfg); } catch { }
                    }
                    foreach (string name in names)
                    {
                        // Re-find AFTER the switch — IComponent2 handles are config-bound.
                        IComponent2 comp = FindComponent(model, name);
                        if (comp == null)
                        {
                            if (raiseIfMissing)
                                throw SwOpError.BadInput($"Component '{name}' not found in configuration '{cfg}'.");
                            continue;
                        }
                        try { comp.SetSuppression(stateInt); }
                        catch (Exception e) { throw SwOpError.Failed($"Could not change component suppression for '{name}' in configuration '{cfg}': {e.Message}"); }
                    }
                }
            }
            finally
            {
                if (!string.IsNullOrEmpty(originalActive) && originalActive != ActiveConfigName(model))
                {
                    try { model.ShowConfiguration2(originalActive); } catch { }
                }
            }
        }

        private static Dictionary<string, object> ComponentSuppressionDict(string name, IComponent2 comp, string state)
        {
            string path = "";
            if (comp != null) { try { path = comp.GetPathName() ?? ""; } catch { } }
            return new Dictionary<string, object>
            {
                ["name"] = name,
                ["path"] = path,
                ["suppressed"] = state == "suppressed",
                ["state"] = state,
                // Same guarded read insert_component emits; the Python adapter
                // was defaulting fixed=False on suppression responses.
                ["fixed"] = IsFixedSafe(comp),
            };
        }

        /// <summary>Parse a JSON array of strings into a List&lt;string&gt; (null if absent).</summary>
        private static List<string> StringList(JToken tok)
        {
            if (!(tok is JArray arr)) return null;
            var list = new List<string>();
            foreach (JToken t in arr) list.Add((string)t);
            return list;
        }

        // ---- Wave F (5): mate suppression + dimension edit -------------------

        /// <summary>Suppress (action 0) or resume (action 1) a single mate by name via
        /// IFeature.SetSuppression. Mirrors set_mate_suppression: find the Mate-prefixed
        /// feature (not MateGroup) whose name matches, then read IsSuppressed back.
        /// Returns a Mate dict.</summary>
        private object SetMateSuppression(JObject a)
        {
            string mateName = a.Value<string>("mate_name");
            bool suppressed = a.Value<bool?>("suppressed") ?? false;

            IModelDoc2 model = ActiveDoc((int)swDocumentTypes_e.swDocASSEMBLY);
            IFeature target = null;
            string targetType = null;
            foreach (IFeature f in IterFeatures(model))
            {
                string ft, fn;
                try { ft = f.GetTypeName2(); fn = f.Name; } catch { continue; }
                if (ft != null && ft.StartsWith("Mate") && ft != "MateGroup" && fn == mateName)
                {
                    target = f; targetType = ft; break;
                }
            }
            if (target == null)
                throw SwOpError.BadInput($"Mate '{mateName}' not found in the active assembly.");

            int action = suppressed ? 0 : 1;  // swFeatureSuppressionAction_e: 0 suppress, 1 unsuppress
            try { target.SetSuppression(action); }
            catch (Exception e) { throw SwOpError.Failed($"Could not change the suppression of mate '{mateName}': {e.Message}"); }

            bool actual;
            try { actual = target.IsSuppressed(); } catch { actual = suppressed; }
            return new Dictionary<string, object>
            {
                ["name"] = mateName,
                ["type"] = NormalizeMateType(targetType ?? ""),
                ["components"] = new[] { "?", "?" },
                ["distance_mm"] = null,
                ["angle_deg"] = null,
                ["suppressed"] = actual,
            };
        }

        /// <summary>Modify a feature dimension by name (mirrors modify_dimension):
        /// resolve "Dn@feature" (short then fully-qualified), IDimension.SetSystemValue3
        /// (this config), EditRebuild3, and re-read the feature post-rebuild via
        /// FeatureFromCom. Returns the updated Feature dict.</summary>
        private object ModifyDimension(JObject a)
        {
            string featureName = a.Value<string>("feature_name");
            string dimensionName = a.Value<string>("dimension_name");
            double newValueMm = a.Value<double?>("new_value_mm") ?? 0.0;

            // Part OR assembly: in an assembly the editable dims are mate
            // values ("D1@Distance1") — same Parameter()/SetSystemValue3 path.
            IModelDoc2 model = ActivePartOrAssembly();
            string pathShort = $"{dimensionName}@{featureName}";
            IDimension dim = model.Parameter(pathShort) as IDimension;
            if (dim == null)
            {
                string title = PartTitle(model);
                int dot = title.LastIndexOf('.');
                if (dot >= 0) title = title.Substring(0, dot);
                dim = model.Parameter($"{dimensionName}@{featureName}@{title}") as IDimension;
            }
            if (dim == null)
                throw SwOpError.BadInput($"Dimension '{dimensionName}' not found in feature '{featureName}'.");

            // Angle dims (revolve sweep, draft, chamfer angle, angle mates) are
            // stored in radians, not meters — mirror WinComSolidWorksClient's
            // _ANGLE_DIM_PARAMS branch so a degrees value round-trips.
            double valueNative = newValueMm * MetersPerMm;
            string ownerType = null;
            foreach (IFeature f in IterFeatures(model))
            {
                try { if (f.Name == featureName) { ownerType = f.GetTypeName2(); break; } }
                catch { }
            }
            if (ownerType != null && AngleDimParams.Contains(ownerType + "|" + dimensionName))
                valueNative = newValueMm * (Math.PI / 180.0);

            int result = dim.SetSystemValue3(valueNative, 1 /*swInConfigurationOpts_e.swThisConfiguration*/, null);
            if (result != 0)
                throw SwOpError.Failed(
                    $"Could not modify the dimension '{pathShort}' (code={result}). It may be read-only or driven by an equation.");
            if (!model.EditRebuild3())
                throw SwOpError.Failed($"Rebuild failed after modifying '{pathShort}'.");

            foreach (IFeature f in IterFeatures(model))
            {
                string fn; try { fn = f.Name; } catch { continue; }
                if (fn == featureName)
                {
                    Dictionary<string, object> fd = FeatureFromCom(model, f);
                    if (fd != null) return fd;
                }
            }
            throw SwOpError.Failed($"Feature '{featureName}' disappeared after the rebuild.");
        }

        // ---- Wave C helpers --------------------------------------------------

        private static double MFromMm(double mm) => mm * MetersPerMm;

        /// <summary>"Could not create &lt;X&gt;; confirm a sketch is active" error
        /// shared by the sketch primitives.</summary>
        private static SwOpError SketchPrimitiveError(string what, string detail) =>
            SwOpError.Failed(
                $"Could not create {what}: {detail}. Confirm a sketch is active (call create_sketch first).");

        private static double Snap(double v) => Math.Abs(v) < 1e-9 ? 0.0 : v;

        /// <summary>Signed sweep angle in degrees (mirrors _arc_sweep_deg): CCW in
        /// (0,360], CW in [-360,0). C# % can be negative, so normalize like Python's.</summary>
        private static double ArcSweepDeg(double startDeg, double endDeg, string direction)
        {
            double ccwSweep = ((endDeg - startDeg) % 360.0 + 360.0) % 360.0;
            if (ccwSweep == 0.0) ccwSweep = 360.0;
            if (direction == "ccw") return ccwSweep;
            return ccwSweep == 360.0 ? -360.0 : ccwSweep - 360.0;
        }

        private const int SwSlotTypeStraight = 0;       // swSketchSlotCreationType_e (straight)
        private const int SwSlotLengthTypeLength = 0;   // swSketchSlotLengthType_e (total length)

        private static int ActiveSketchSegmentCount(IModelDoc2 model)
        {
            try
            {
                ISketch sk = model.SketchManager.ActiveSketch;
                if (sk == null) return -1;
                object[] segs = sk.GetSketchSegments() as object[];
                return segs == null ? 0 : segs.Length;
            }
            catch { return -1; }
        }

        /// <summary>Draw one sketch primitive and verify it landed. With sketch
        /// inference on, SolidWorks can silently drop a small entity near the sketch
        /// origin (reproduced live: a leftover sketch holding far geometry on the same
        /// face). Exact mode (AddToDB) skips inference, so if the first draw adds no
        /// segment, retry ONCE in exact mode and restore the previous mode. Returns
        /// true when the exact-mode retry was needed.</summary>
        private bool DrawSketchPrimitive(IModelDoc2 model, string opName, string what, Action draw)
        {
            ISketchManager sm = model.SketchManager;
            int before = ActiveSketchSegmentCount(model);
            try { draw(); }
            catch (Exception e) { throw SketchPrimitiveError(what, e.Message); }
            bool retried = false;
            if (before >= 0 && ActiveSketchSegmentCount(model) <= before)
            {
                bool prev = true;
                try { prev = sm.AddToDB; } catch { }
                if (!prev)
                {
                    retried = true;
                    try { sm.AddToDB = true; draw(); }
                    catch { }
                    finally { try { sm.AddToDB = prev; } catch { } }
                }
            }
            VerifySketchGrew(model, before, opName);
            return retried;
        }

        /// <summary>Raise if a sketch primitive didn't actually add geometry (silent
        /// no-op when the sketch plane is interior to a solid, or no active sketch).
        /// Mirrors WinCom._verify_sketch_grew.</summary>
        private static void VerifySketchGrew(IModelDoc2 model, int before, string opName)
        {
            if (before < 0)
                throw SwOpError.Failed(
                    $"{opName} called without an active sketch. Call create_sketch or create_sketch_on_face first.");
            int after = ActiveSketchSegmentCount(model);
            if (after <= before)
                throw SwOpError.Failed(
                    $"{opName} silently produced no sketch geometry (segments before={before}, after={after}) — " +
                    "the sketch plane is likely coincident with or interior to a solid body.");
        }

        /// <summary>The sketch open for editing, else the last one in the tree. The tree
        /// alone is wrong on sheet metal, where the flat pattern keeps a 'Bounding-Box'
        /// sketch of its own at the end.</summary>
        private string OpenSketchName(IModelDoc2 model)
        {
            string live = TryActiveSketchName(model.SketchManager);
            return live == null || live == "Sketch?" ? LastSketchName(model) : live;
        }

        /// <summary>Name of the most-recent ProfileFeature (the active/just-created
        /// sketch). ISketch has no Name member, so we read it from the feature tree.</summary>
        private string LastSketchName(IModelDoc2 model)
        {
            string name = "Sketch?";
            foreach (IFeature f in IterFeatures(model))
            {
                try { if (f.GetTypeName2() == "ProfileFeature") name = f.Name; }
                catch { }
            }
            return name;
        }

        // The 3 default planes, in their order in every feature tree. A document names
        // them in the language it was made in, so they are found by their place.
        private static readonly string[] DefaultPlanes = { "front", "top", "right" };

        /// <summary>Names to try for a plane, best first: a default plane's own name by
        /// its place in the tree, its English names, then the name as given. Mirrors
        /// _plane_candidates.</summary>
        private static List<string> PlaneCandidates(IModelDoc2 model, string name)
        {
            var candidates = new List<string>();
            string key = (name ?? "").Trim().ToLowerInvariant();
            if (key.EndsWith(" plane")) key = key.Substring(0, key.Length - 6);
            int place = Array.IndexOf(DefaultPlanes, key);
            if (place >= 0)
            {
                var planes = new List<string>();
                foreach (IFeature f in IterFeatures(model))
                {
                    try { if (f.GetTypeName2() == "RefPlane") planes.Add(f.Name); } catch { }
                    if (planes.Count == DefaultPlanes.Length) break;
                }
                if (planes.Count == DefaultPlanes.Length) candidates.Add(planes[place]);
                string english = char.ToUpperInvariant(key[0]) + key.Substring(1);
                candidates.Add(english + " Plane");
                candidates.Add(english);
            }
            if (!string.IsNullOrWhiteSpace(name) && !candidates.Contains(name)) candidates.Add(name);
            return candidates;
        }

        /// <summary>Select a reference plane by any of its names (see PlaneCandidates).
        /// Returns the name that selected, or null.</summary>
        private static string SelectPlaneByAnyName(IModelDoc2 model, string name)
        {
            ModelDocExtension ext = model.Extension;
            foreach (string nm in PlaneCandidates(model, name))
            {
                try { model.ClearSelection2(true); } catch { }
                if (ext.SelectByID2(nm, "PLANE", 0, 0, 0, false, 0, null, 0)) return nm;
            }
            return null;
        }

        private const int SwEndCondBlind = 0;        // swEndConditions_e.swEndCondBlind
        private const int SwEndCondThroughAll = 1;   // swEndConditions_e.swEndCondThroughAll
        private const int SwStartSketchPlane = 0;    // swStartConditions_e.swStartSketchPlane
        private const int SwStartOffset = 3;         // swStartConditions_e.swStartOffset

        // GetTypeName2 -> normalized feature type (mirrors _TYPE_MAP in solidworks.py).
        private static readonly Dictionary<string, string> TypeMap = new Dictionary<string, string>
        {
            ["Extrusion"] = "boss_extrude",
            ["Fillet"] = "fillet",
            ["ICE"] = "cut_extrude",
            ["Cut-Extrude"] = "cut_extrude",
            ["Chamfer"] = "chamfer",
            ["Revolution"] = "boss_revolve",
            ["RevCut"] = "cut_revolve", ["CutRevolve"] = "cut_revolve",
            ["Shell"] = "shell",
            ["HoleWzd"] = "hole_wizard",
            ["Sweep"] = "boss_sweep",
            ["SweepCut"] = "cut_sweep", ["CutSweep"] = "cut_sweep",
            ["Blend"] = "boss_loft", ["BlendCut"] = "cut_loft",
            ["MoveFace"] = "move_face", ["DelFace"] = "delete_face",
            ["CombineBodies"] = "combine_bodies", ["MoveCopyBody"] = "move_body",
            ["SMBaseFlange"] = "sheet_metal_base", ["SM3dBend"] = "sheet_metal_bend",
            ["LPattern"] = "linear_pattern", ["CirPattern"] = "circular_pattern",
            ["MirrorPattern"] = "mirror_feature",
            ["MBimport"] = "imported_body",
            // Dimensioned mates (assembly context) — distance/angle mates
            // carry a D1 reachable from list_dimensions/modify_dimension.
            ["MateDistance"] = "mate_distance",
            ["MateDistanceDim"] = "mate_distance",
            ["MatePlanarAngleDim"] = "mate_angle",
            ["MateAngular"] = "mate_angle",
        };

        private static readonly HashSet<string> KnownTypes = new HashSet<string>(TypeMap.Values);

        // Canonical dimension names probed per feature type (mirrors _DIM_CANDIDATES).
        private static readonly Dictionary<string, string[]> DimCandidates = new Dictionary<string, string[]>
        {
            ["Extrusion"] = new[] { "D1", "D2" },
            ["Cut-Extrude"] = new[] { "D1", "D2" },
            ["ICE"] = new[] { "D1", "D2" },
            ["Fillet"] = new[] { "D1" },
            ["Chamfer"] = new[] { "D1", "D2" },
            ["Revolution"] = new[] { "D1" },
            ["RevCut"] = new[] { "D1" }, ["CutRevolve"] = new[] { "D1" },
            ["Shell"] = new[] { "D1" },
            ["HoleWzd"] = new[] { "D1", "D2" },
            ["Sweep"] = new string[0],
            ["SweepCut"] = new string[0], ["CutSweep"] = new string[0],
            ["MateDistance"] = new[] { "D1" },
            ["MateDistanceDim"] = new[] { "D1" },
            ["MatePlanarAngleDim"] = new[] { "D1" },
            ["MateAngular"] = new[] { "D1" },
        };

        // (type|dim) pairs stored as angles (radians) rather than lengths (mirrors _ANGLE_DIM_PARAMS).
        private static readonly HashSet<string> AngleDimParams = new HashSet<string>
        {
            "Revolution|D1", "RevCut|D1", "CutRevolve|D1", "Chamfer|D2", "Extrusion|D2", "Cut-Extrude|D2",
            "ICE|D2", "MatePlanarAngleDim|D1", "MateAngular|D1",
        };

        // ---- active-doc / body / unit helpers --------------------------------

        private IModelDoc2 ActiveDoc(params int[] allowedTypes)
        {
            IModelDoc2 model = _sw.ActiveDoc as IModelDoc2;
            if (model == null)
                // Mirror WinComSolidWorksClient._active_doc, which raises
                // SolidWorksError (not a connection error) when no doc is open.
                throw SwOpError.Failed(
                    "No active document in SolidWorks.");
            int t = model.GetType();  // interop hides Object.GetType(): returns swDocumentTypes_e
            if (Array.IndexOf(allowedTypes, t) < 0)
            {
                string have = DocLabel(t);
                string want = string.Join(" or ", Array.ConvertAll(allowedTypes, DocLabel));
                throw SwOpError.Failed(
                    $"Active document is a {have}; expected {want}.");
            }
            return model;
        }

        private IModelDoc2 ActivePart() => ActiveDoc((int)swDocumentTypes_e.swDocPART);

        /// <summary>Read-style ops (mass props / bbox / renders) are valid on parts AND
        /// assemblies — same COM calls, different doc type. Mutators stay part-only.</summary>
        private IModelDoc2 ActivePartOrAssembly() =>
            ActiveDoc((int)swDocumentTypes_e.swDocPART, (int)swDocumentTypes_e.swDocASSEMBLY);

        private static string DocLabel(int docType)
        {
            switch (docType)
            {
                case (int)swDocumentTypes_e.swDocPART: return "part";
                case (int)swDocumentTypes_e.swDocASSEMBLY: return "assembly";
                case (int)swDocumentTypes_e.swDocDRAWING: return "drawing";
                default: return "type " + docType;
            }
        }

        /// <summary>Yield (name, IBody2) for every solid body in the part. The part
        /// document co-implements IPartDoc, which is where GetBodies2 lives.</summary>
        private static IEnumerable<KeyValuePair<string, IBody2>> IterSolidBodies(IModelDoc2 model)
        {
            IPartDoc part = model as IPartDoc;
            if (part == null) yield break;
            object raw = part.GetBodies2((int)swBodyType_e.swSolidBody, false);
            object[] bodies = raw as object[];
            if (bodies == null) yield break;
            foreach (object o in bodies)
            {
                IBody2 b = o as IBody2;
                if (b == null) continue;
                string name;
                try { name = b.Name; } catch { continue; }
                yield return new KeyValuePair<string, IBody2>(name, b);
            }
        }

        private static double MmFromM(double meters) => meters / MetersPerMm;

        /// <summary>Coerce a COM SAFEARRAY(double) to a fixed-length double[] (zero-padded).</summary>
        private static double[] AsDoubles(object value, int length)
        {
            double[] result = new double[length];
            double[] arr = value as double[];
            if (arr != null)
                for (int i = 0; i < length && i < arr.Length; i++) result[i] = arr[i];
            return result;
        }

        // ---- helpers ----------------------------------------------------------

        private string SafeRevision()
        {
            try { return _sw.RevisionNumber(); }
            catch { return "unknown"; }
        }

        /// <summary>
        /// Map the SW major revision to its marketing year (28-&gt;2020 ... 34-&gt;2026):
        /// year = major + 1992. Returns "unknown" if it can't be parsed.
        /// </summary>
        private string SwYear()
        {
            try
            {
                string rev = _sw.RevisionNumber();
                if (string.IsNullOrEmpty(rev)) return "unknown";
                string majorStr = rev.Split('.')[0];
                if (int.TryParse(majorStr, out int major))
                    return (major + 1992).ToString();
                return "unknown";
            }
            catch
            {
                return "unknown";
            }
        }
    }
}
