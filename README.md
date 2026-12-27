# solidworks-harness

solidworks-harness is a local [MCP](https://modelcontextprotocol.io/) server that lets AI agents build, edit and check SOLIDWORKS parts and assemblies. An agent calls typed CAD tools, and the server runs them in the SOLIDWORKS session open on your Windows computer.

The project does not include an agent, a model or SOLIDWORKS. You connect any MCP client that supports local stdio servers, and you need a licensed SOLIDWORKS installation.

> [!NOTE]
> This project was called MCP_CAD (`solidworks-mcp`). Existing setups keep working for now; see [Upgrading from MCP_CAD](docs/DEPLOYMENT.md#upgrading-from-mcp_cad).

## What an agent can do

| Area | Tools cover |
|---|---|
| Parts | Sketches, extrudes, revolves, sweeps, lofts, cuts, holes, fillets, chamfers, shells, patterns, mirrors, sheet metal |
| Editing | Dimensions, global variables, configurations, materials, and direct edits to faces and bodies, including imported STEP files |
| Assemblies | Inserting, placing and mating components, suppression, recorded assembly plans |
| Inspection | Features, faces, edges, dimensions, mass, size, images of the model |
| Checks | Compares a finished part or assembly with the values you expect |
| Many files | Custom properties, exports, rebuild and interference checks, and parts lists across a folder |
| Reuse | A local, searchable index of your parts, and links to online part catalogs |

`list_capabilities` returns the exact tools of the version you run. [docs/TOOLS.md](docs/TOOLS.md) describes them.

## How it keeps a run under control

- **Fixed tools.** An agent can only call the listed operations. Free-form VBA is off unless you turn it on.
- **Strict arguments.** A misspelled or unknown argument is refused before anything runs.
- **Batches undo themselves.** If one step of an `execute_batch` call fails, the whole batch is rolled back.
- **Run limits.** After 120 model changes or 60 minutes without a check, or 6 failures in a row, further changes are refused until the agent looks at the model.
- **Readback.** Feature tools return the feature count read from the model, and the `verify_*` tools compare the result with the values you give.
- **Plans you can review.** Assembly, batch and macro jobs are recorded first and run in a separate call.
- **Marked tools.** Every tool is marked as read-only or destructive, so your client can decide when to ask you.

The server does not ask for approval itself. That is up to your MCP client.

## Examples

### CADGenBench part

Total time and model cost to model one practice part from its 2D drawing with an AI agent:

| | July 2026 version | Current version |
|---|---|---|
| Total time | 42.2 min | **12.7 min** |
| Model cost | $3.97 | **$2.42** |

This is one part, built once with each version, using Claude Opus 5.6 and SOLIDWORKS 2026 in a Windows virtual machine. Results depend on the part and the model. See [CHANGELOG.md](CHANGELOG.md) for the details and limits of the test.

The current version building that part, captured in SOLIDWORKS from the files saved during the run (reference planes hidden):

| | | |
|:---:|:---:|:---:|
| <img src="docs/images/build-1-body.png" width="270" alt="Curved U-shaped body with two rounded arms"><br>1. Body and arm profile | <img src="docs/images/build-2-groove.png" width="270" alt="Body with a groove along the inside wall"><br>2. Inside groove | <img src="docs/images/build-3-edges.png" width="270" alt="Body with rounded edges"><br>3. Main edge fillets |
| <img src="docs/images/build-4-rings.png" width="270" alt="Raised round rings on both arms"><br>4. Rings on both arms | <img src="docs/images/build-5-bores.png" width="270" alt="Arms bored through and a slot-shaped pocket in the back wall"><br>5. Bores and pocket | <img src="docs/images/build-6-holes.png" width="270" alt="Finished part with drilled holes"><br>6. Holes and chamfers: finished |

The part comes from the [CADGenBench](https://huggingface.co/datasets/HuggingAI4Engineering/cadgenbench-data) dataset, licensed under [ODC-BY 1.0](https://opendatacommons.org/licenses/by/1-0/), with CAD geometry sourced from Mecado.

### Boeing 747-400

An AI agent (Claude Opus 5.6) built this 1:100 model from the drawing and dimensions Boeing [publishes for airport planning](https://www.boeing.com/commercial/airports/plan-manuals), using the default COM backend and SOLIDWORKS 2026:

| | | |
|:---:|:---:|:---:|
| <img src="docs/images/747-1-sections.jpg" width="270" alt="Cross-sections of an aircraft body on parallel planes, from nose to tail"><br>1. 35 body cross-sections | <img src="docs/images/747-2-body.jpg" width="270" alt="Solid aircraft body with a fairing underneath"><br>2. Body and belly fairing | <img src="docs/images/747-3-wings.jpg" width="270" alt="Swept wings on their reference planes"><br>3. Wings and winglets |
| <img src="docs/images/747-4-engine.jpg" width="270" alt="Engine cowl with vanes inside"><br>4. Engine, used four times | <img src="docs/images/747-5-assembly.jpg" width="270" alt="Complete grey aircraft with engines and landing gear"><br>5. Assembly | <img src="docs/images/747-6-painted.jpg" width="270" alt="The same aircraft with a white body, dark tail and orange winglets"><br>6. Colored |

| | Model at full size | Boeing drawing |
|---|---|---|
| Length | 70.65 m | 70.67 m |
| Wingspan | 64.92 m | 64.92 m |

- It has 11 different parts, 29 components and 85 mates, and passes `verify_assembly_report`.
- Of 2,515 points compared along the drawing's outlines, half are within 0.5 in at full size, 95% within 9.2 in, and the worst is 16 in off.
- The final build took 26 minutes in SOLIDWORKS: 5 for the parts and 21 for the assembly. That leaves out the trial builds before it and the agent's own time, which was not measured.
- The wing profile, engine interior and fairings are not in the public drawing and are approximate. The colors are made up and were set with a separate script, because the harness has no color tool.

## Limits

- It does not create drawings. It can open drawing files, set their properties and export them.
- Assembly tools work on the top level, not inside sub-assemblies.
- Features and components cannot be deleted. Components can be suppressed, features can be rolled back, and `delete_faces` can remove geometry by healing the faces around it.
- The folder-wide batch operations and VBA macros have not all been tested on a live SOLIDWORKS installation. Try them on copies.
- A check covers only the values you give it. It does not prove that a design is correct.

## Requirements

- Windows with a licensed local SOLIDWORKS installation
- Python 3.10 or newer
- [`uv`](https://docs.astral.sh/uv/)
- An MCP client that supports local stdio servers

## Quick start

1. Get the code and install it:

   ```powershell
   git clone https://github.com/danielproxd2/solidworks-harness.git
   cd solidworks-harness
   uv sync
   ```

2. Add the server to your MCP client. The file and its exact format depend on the client; this is a common form:

   ```json
   {
     "mcpServers": {
       "solidworks-harness": {
         "command": "uv",
         "args": ["run", "solidworks-harness"],
         "cwd": "C:\\path\\to\\solidworks-harness"
       }
     }
   }
   ```

3. Start SOLIDWORKS, then restart the MCP client.
4. Ask the agent to run `verify_setup`. It reports whether SOLIDWORKS is connected. A warning that no document is open is normal.

The server needs no model-provider API key. [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) covers settings, troubleshooting, updates and removal.

## Two ways to connect

| Backend | How to select it | How it works |
|---|---|---|
| COM | Default | Controls SOLIDWORKS from the server process through its COM API. |
| C# add-in | `SOLIDWORKS_HARNESS_USE_ADDIN=1` | Runs supported operations inside SOLIDWORKS and uses COM for the rest. You build and register it yourself; see [addin/README.md](addin/README.md). |

Lengths are in millimetres and angles in degrees. Default planes are recognized in any SOLIDWORKS interface language.

## Privacy and safety

- The server runs on your computer and collects no usage data.
- Your MCP client and its model provider may receive tool arguments, results, file names and images of the model. Check their settings before using confidential designs.
- Tools can change and overwrite files. Work on copies until you trust a workflow, and keep backups.
- VBA macros are off by default. Turning them on with `SOLIDWORKS_HARNESS_ENABLE_UNSAFE_MACROS=1` lets an agent run any code your Windows account can run.

## Documentation

| Document | What it covers |
|---|---|
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | Installation, settings, troubleshooting, updates and removal |
| [docs/DESIGN_GUIDE.md](docs/DESIGN_GUIDE.md) | How to build and check parts and assemblies |
| [docs/TOOLS.md](docs/TOOLS.md) | Tool arguments, results and limits |
| [docs/AUTOMATION_LANE.md](docs/AUTOMATION_LANE.md) | Jobs across many files, and their status |
| [docs/MACRO_GUIDE.md](docs/MACRO_GUIDE.md) | Writing and checking VBA macros |
| [docs/OPEN_RESOURCE_LANE.md](docs/OPEN_RESOURCE_LANE.md) | Finding standard parts in online catalogs |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | How the code is organized |
| [addin/README.md](addin/README.md) | Building and registering the C# add-in |
| [CHANGELOG.md](CHANGELOG.md) | Changes and measured performance |

To contribute, see [CONTRIBUTING.md](.github/CONTRIBUTING.md). Report security problems as described in [SECURITY.md](.github/SECURITY.md).

## License

[Apache License 2.0](LICENSE). SOLIDWORKS is a trademark of Dassault Systèmes; this project is independent and not affiliated with them. See [NOTICE](NOTICE) for trademarks and third-party components.
