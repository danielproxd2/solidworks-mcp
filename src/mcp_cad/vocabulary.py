"""Spanglish-autoparts vocabulary glossary — Phase 2 Layer 2.

Surfaced via the `clarify_autoparts_intent(term)` MCP tool. When the
LLM hears an informal Mexican-Spanish autoparts term ("rin", "buje",
"soporte", "brida"), it can call the tool to get a structured
interpretation: primary archetype, alternative archetypes, typical
dimension ranges, and a disambiguation question to ask the user.

This closes the gap that bit yesterday's "rin" exercise: Claude
guessed "wheel hub disc / brake rotor" from training data instead of
the more-likely "wheel rim with hoop and spider" interpretation.
With the vocabulary, the primary archetype is curated and the
alternatives are explicit.

**Locale**: this is Mexican-Spanish autoparts vocabulary specifically.
Terms here may differ from Argentine, Brazilian, or Peninsular Spanish
usage. v1 is fixed in code; if a customer needs Argentine-Spanish
"buje" semantics, that's a v1.1 customer-extensible-config feature.

**Out of scope**: this module DOES NOT execute geometry. It's a
read-only knowledge base. The LLM uses its output to ground its
interpretation and ask better disambiguation questions before modeling.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class VocabEntry:
    """One vocabulary entry — a Spanglish autoparts term with its
    likely geometric interpretation.

    Fields are deliberately minimal — enough to ground the LLM's
    interpretation without trying to fully spec the part
    (that's the user's job).

    All `typical_dimensions` ranges are 2-element [min, max] lists in
    the unit suggested by the key (mm for diameters/lengths, count
    for bolt patterns, degrees for angles, etc.).
    """

    term: str
    primary_archetype: str          # Internal handle, e.g. "wheel_rim"
    primary_description: str        # One-sentence Spanish description
    alternative_archetypes: tuple[str, ...] = ()
    alternative_descriptions: tuple[str, ...] = ()
    typical_dimensions: dict[str, tuple[float, float]] = field(default_factory=dict)
    disambiguation_question: str = ""
    notes: str = ""


# Initial v1 scope — ~20 most-common Mexican autoparts terms. Each
# entry was reviewed for coverage of the typical-design space; the
# typical_dimensions ranges come from public OEM catalogs and
# common shop practice. NOT customer-confidential.
_VOCAB_ENTRIES: tuple[VocabEntry, ...] = (
    VocabEntry(
        term="rin",
        primary_archetype="wheel_rim",
        primary_description=(
            "Rueda completa con pestaña exterior (donde asienta la "
            "llanta), placa central tipo araña, y barreno central "
            "para el cubo de la rueda."
        ),
        alternative_archetypes=("wheel_hub_disc", "brake_rotor"),
        alternative_descriptions=(
            "Sólo el disco central / cubo, sin pestaña exterior",
            "Disco de freno (similar pero más grueso, sin tornillería de rueda)",
        ),
        typical_dimensions={
            "od_mm": (330.0, 560.0),       # 13"-22"
            "depth_mm": (80.0, 200.0),
            "hub_bore_mm": (50.0, 90.0),
            "pcd_mm": (98.0, 120.0),
            "bolt_count": (4.0, 6.0),
            "bolt_diameter_mm": (12.0, 14.0),
        },
        disambiguation_question=(
            "¿Es un rin completo (con la pestaña donde asienta la "
            "llanta) o solo el disco/cubo central? "
            "[en: complete rim with tire-bead hoop, or just the "
            "hub/disc face?]"
        ),
        notes=(
            "Model the canonical hoop+spider+lugs topology via "
            "build_revolved_profile plus a bolt circle (add_bolt_circle). "
            "Common BMW hub bore = 72.6mm; VW = 57.1mm; Toyota = 54.1mm; "
            "GM = 70.3mm. Always confirm vehicle if precision matters."
        ),
    ),
    VocabEntry(
        term="buje",
        primary_archetype="bushing",
        primary_description=(
            "Cilindro hueco que sirve como rodamiento liso o "
            "espaciador. ID se ajusta al eje, OD al alojamiento."
        ),
        alternative_archetypes=("sleeve", "spacer", "bearing_cup"),
        alternative_descriptions=(
            "Funda de soporte estructural",
            "Espaciador axial sin ajuste deslizante crítico",
            "Copa para balero de bolas",
        ),
        typical_dimensions={
            "id_mm": (5.0, 80.0),
            "od_mm": (8.0, 120.0),
            "length_mm": (5.0, 100.0),
            "wall_thickness_mm": (1.0, 10.0),
        },
        disambiguation_question=(
            "¿El buje es para deslizamiento (rodamiento liso), "
            "espaciador, o copa para un balero de bolas? "
            "[en: sliding bushing, spacer, or bearing cup?]"
        ),
    ),
    VocabEntry(
        term="soporte",
        primary_archetype="ambiguous",
        primary_description=(
            "Pieza estructural genérica. Demasiado vago para "
            "interpretación única — siempre pide aclaración."
        ),
        alternative_archetypes=(
            "l_bracket", "u_bracket", "mounting_post",
            "bearing_housing", "engine_mount",
        ),
        alternative_descriptions=(
            "Bracket en L (más común)",
            "Bracket en U / canal",
            "Poste de montaje atornillado",
            "Carcasa de balero / soporte de balero",
            "Soporte de motor / hule de motor",
        ),
        typical_dimensions={
            # Wide ranges — soporte spans tiny clips to engine mounts.
            "width_mm": (20.0, 300.0),
            "height_mm": (20.0, 300.0),
            "thickness_mm": (2.0, 20.0),
        },
        disambiguation_question=(
            "¿Qué tipo de soporte? Bracket en L, en U, poste de "
            "montaje, soporte de balero, o soporte de motor? "
            "[en: L-bracket, U-bracket, mounting post, bearing "
            "housing, or engine mount?]"
        ),
        notes=(
            "v1 has build_l_bracket for the L-bracket case (the most "
            "common stamped autopart). The bearing-housing and other "
            "soporte types use primitive flows."
        ),
    ),
    VocabEntry(
        term="brida",
        primary_archetype="flange_plate",
        primary_description=(
            "Disco con barreno central y patrón de barrenos para "
            "tornillería en círculo. Conecta dos partes "
            "axisimétricas (e.g. tubería, eje, carcasa)."
        ),
        alternative_archetypes=("blind_flange", "weld_neck_flange"),
        alternative_descriptions=(
            "Brida ciega (sin barreno central — tapa)",
            "Brida con cuello para soldar (estándar ASME B16.5)",
        ),
        typical_dimensions={
            "od_mm": (40.0, 400.0),
            "id_mm": (10.0, 250.0),       # 0 for blind flange
            "thickness_mm": (5.0, 30.0),
            "pcd_mm": (30.0, 350.0),
            "bolt_count": (4.0, 12.0),
        },
        disambiguation_question=(
            "¿Brida pasante (con barreno central) o brida ciega "
            "(tapa, sin barreno)? "
            "[en: through flange (with center bore) or blind flange "
            "(cover, no bore)?]"
        ),
    ),
    VocabEntry(
        term="cubo",
        primary_archetype="hub",
        primary_description=(
            "Pieza que conecta una rueda o engrane al eje, con "
            "barreno central, posibles cuñeros, y patrón de "
            "tornillería para fijación."
        ),
        alternative_archetypes=("wheel_hub", "gear_hub", "flange_hub"),
        alternative_descriptions=(
            "Cubo de rueda (con balero integrado)",
            "Cubo de engrane (chavetero / spline)",
            "Cubo con brida atornillable",
        ),
        typical_dimensions={
            "od_mm": (40.0, 200.0),
            "bore_mm": (10.0, 80.0),
            "length_mm": (20.0, 100.0),
        },
        disambiguation_question=(
            "¿Es un cubo de rueda (con asiento de balero), de "
            "engrane (con cuñero/chavetero), o con brida? "
            "[en: wheel hub with bearing seat, gear hub with keyway, "
            "or flanged hub?]"
        ),
    ),
    VocabEntry(
        term="flecha",
        primary_archetype="stepped_shaft",
        primary_description=(
            "Eje cilíndrico, posiblemente con varios escalones de "
            "diámetro. Usado para transmitir torque y montar "
            "rodamientos / engranes / poleas."
        ),
        alternative_archetypes=("plain_shaft", "splined_shaft"),
        alternative_descriptions=(
            "Eje cilíndrico de un solo diámetro",
            "Eje con estriado (spline) para transmisión",
        ),
        typical_dimensions={
            "diameter_mm": (5.0, 100.0),
            "length_mm": (20.0, 1000.0),
            "step_count": (1.0, 8.0),
        },
        disambiguation_question=(
            "¿Cuántos escalones tiene la flecha y qué diámetros? "
            "[en: how many steps and what diameters?]"
        ),
        notes="Use build_stepped_shaft for the multi-step case.",
    ),
    VocabEntry(
        term="polea",
        primary_archetype="v_belt_pulley",
        primary_description=(
            "Pieza redonda con surco V (o múltiples) en el OD para "
            "trasmitir movimiento por banda. Barreno central para "
            "el eje."
        ),
        alternative_archetypes=("timing_pulley", "flat_belt_pulley"),
        alternative_descriptions=(
            "Polea dentada (banda síncrona / timing)",
            "Polea de banda plana (sin surco V)",
        ),
        typical_dimensions={
            "od_mm": (30.0, 300.0),
            "width_mm": (10.0, 80.0),
            "bore_mm": (8.0, 50.0),
            "groove_count": (1.0, 6.0),
        },
        disambiguation_question=(
            "¿Polea de banda V, dentada (timing), o de banda plana? "
            "[en: V-belt, timing, or flat belt pulley?]"
        ),
        notes="Model the V-belt case (single groove) via build_revolved_profile.",
    ),
    VocabEntry(
        term="tapa",
        primary_archetype="cover_plate",
        primary_description=(
            "Placa delgada para cubrir / sellar una abertura. "
            "Generalmente con tornillería de fijación en patrón "
            "rectangular o circular."
        ),
        alternative_archetypes=("end_cover", "access_cover"),
        alternative_descriptions=(
            "Tapa de extremo (cierra un cilindro / caja)",
            "Tapa de acceso / inspección (atornillada, removible)",
        ),
        typical_dimensions={
            "width_mm": (30.0, 400.0),
            "height_mm": (30.0, 400.0),
            "thickness_mm": (1.5, 15.0),
            "bolt_count": (2.0, 12.0),
        },
        disambiguation_question=(
            "¿La tapa es circular o rectangular, y de qué tamaño? "
            "[en: circular or rectangular, and what size?]"
        ),
    ),
    VocabEntry(
        term="caja",
        primary_archetype="housing",
        primary_description=(
            "Carcasa estructural hueca, generalmente fundida, que "
            "aloja componentes internos (engranes, baleros, etc). "
            "Multi-feature compleja — siempre pide plano completo."
        ),
        alternative_archetypes=(
            "gearbox_housing", "bearing_housing", "pump_housing",
        ),
        alternative_descriptions=(
            "Carcasa de transmisión / caja de cambios",
            "Carcasa de balero",
            "Carcasa de bomba",
        ),
        typical_dimensions={
            # Cajas span huge range. Take with grain of salt.
            "envelope_mm": (50.0, 800.0),
        },
        disambiguation_question=(
            "Caja es muy genérico — ¿es caja de cambios, de balero, "
            "de bomba, u otro? Y necesito plano o foto del interior. "
            "[en: too generic — gearbox, bearing, pump, or other? "
            "Need a drawing or interior photo.]"
        ),
        notes=(
            "Cajas often need shell_part or revolve_sketch + cuts. "
            "Don't try to model from scratch without dimensions."
        ),
    ),
    VocabEntry(
        term="barreno",
        primary_archetype="hole",
        primary_description=(
            "Agujero pasante o ciego en una pieza. Diámetro y "
            "profundidad determinan el uso (clearance, tap, "
            "counterbore, etc)."
        ),
        alternative_archetypes=(
            "clearance_hole", "tap_hole", "counterbore_hole",
        ),
        alternative_descriptions=(
            "Barreno pasante para perno (ISO 273)",
            "Barreno roscado (ISO 2306 tap drill)",
            "Barreno con refrentado para cabeza socket (ISO 4762)",
        ),
        typical_dimensions={
            "diameter_mm": (1.0, 50.0),
            "depth_mm": (1.0, 200.0),
        },
        disambiguation_question=(
            "¿Es barreno pasante para perno, roscado, o con "
            "refrentado? Y qué medida nominal (M5/M6/M8/...)? "
            "[en: clearance, tap, or counterbore? And what ISO size?]"
        ),
        notes=(
            "Use add_drill_pattern for multi-position holes, "
            "hole_wizard for single ISO holes with cosmetic threads."
        ),
    ),
    VocabEntry(
        term="ranura",
        primary_archetype="slot",
        primary_description=(
            "Hendidura alargada — generalmente recta con extremos "
            "redondeados. Para ajuste, posicionamiento, o "
            "alimentación de cable."
        ),
        alternative_archetypes=("keyway", "oil_groove"),
        alternative_descriptions=(
            "Cuñero / chavetero (para fijar engrane a flecha)",
            "Canal de aceite / lubricación",
        ),
        typical_dimensions={
            "length_mm": (3.0, 200.0),
            "width_mm": (2.0, 50.0),
            "depth_mm": (0.5, 30.0),
        },
        disambiguation_question=(
            "¿Es ranura simple (slot), cuñero (keyway), o canal de "
            "aceite? "
            "[en: simple slot, keyway, or oil groove?]"
        ),
        notes="Use create_slot for simple slots; sweep_cut for grooves.",
    ),
    VocabEntry(
        term="gancho",
        primary_archetype="hook",
        primary_description=(
            "Pieza con base de montaje + cuerpo en arco con ojo "
            "para enganchar un pasador o argolla. Plástico inyectado "
            "(interior auto), metal estampado, o acero forjado."
        ),
        alternative_archetypes=(
            "visor_hook", "coat_hook", "load_hook",
        ),
        alternative_descriptions=(
            "Gancho de visera (interior auto, plástico)",
            "Gancho para abrigo (interior, plástico/metal)",
            "Gancho de carga (estructural, acero)",
        ),
        typical_dimensions={
            "envelope_mm": (15.0, 100.0),
            "eye_diameter_mm": (4.0, 20.0),
        },
        disambiguation_question=(
            "¿Es gancho de visera, gancho para abrigo, o de carga? "
            "Y de qué material (plástico, metal estampado, "
            "forjado)? "
            "[en: visor hook, coat hook, or load hook? Material?]"
        ),
    ),
    VocabEntry(
        term="balero",
        primary_archetype="needs_custom_modeling",
        primary_description=(
            "Balero / rodamiento — NO se modela en v1. Usa una pieza "
            "comercial Toolbox o crea un cilindro placeholder."
        ),
        alternative_archetypes=("bearing_housing",),
        alternative_descriptions=(
            "Si lo que necesitas es la carcasa que aloja al balero, "
            "modélala con flujos primitivos (revolve/extrude + barreno).",
        ),
        typical_dimensions={
            "id_mm": (5.0, 80.0),
            "od_mm": (15.0, 120.0),
            "width_mm": (5.0, 30.0),
        },
        disambiguation_question=(
            "Los baleros vienen como pieza comercial — ¿quieres la "
            "carcasa que lo aloja o un placeholder cilíndrico? "
            "[en: bearings are off-the-shelf parts — do you want the "
            "housing that holds it, or a cylindrical placeholder?]"
        ),
    ),
    VocabEntry(
        term="tornillo",
        primary_archetype="needs_custom_modeling",
        primary_description=(
            "Tornillo / perno — NO se modela como geometría en v1. "
            "Usa Toolbox para tornillería estándar (ISO 4762, ISO "
            "4014, etc)."
        ),
        alternative_archetypes=(),
        alternative_descriptions=(),
        typical_dimensions={
            "diameter_mm": (3.0, 30.0),
            "length_mm": (5.0, 200.0),
        },
        disambiguation_question=(
            "Los tornillos vienen del Toolbox. ¿Lo que necesitas es "
            "el barreno que lo recibe (add_drill_pattern, "
            "hole_wizard) o el tornillo mismo (Toolbox manual)? "
            "[en: standard fasteners come from Toolbox. Do you "
            "need the receiving hole or the bolt itself?]"
        ),
    ),
    VocabEntry(
        term="chaflán",
        primary_archetype="chamfer",
        primary_description=(
            "Bisel a 45° (típico) en una arista — desbarbe / lead-in "
            "estándar de manufactura."
        ),
        alternative_archetypes=(),
        alternative_descriptions=(),
        typical_dimensions={
            "distance_mm": (0.2, 5.0),
            "angle_deg": (15.0, 60.0),
        },
        disambiguation_question="",
        notes="Use chamfer or break_all_edges (composite).",
    ),
    VocabEntry(
        term="redondeo",
        primary_archetype="fillet",
        primary_description=(
            "Radio de transición entre dos caras adyacentes — alivio "
            "de esfuerzo y/o estética."
        ),
        alternative_archetypes=(),
        alternative_descriptions=(),
        typical_dimensions={
            "radius_mm": (0.5, 20.0),
        },
        disambiguation_question="",
        notes="Use fillet or fillet_all_edges (composite).",
    ),
    VocabEntry(
        term="vaciado",
        primary_archetype="pocket",
        primary_description=(
            "Cavidad rectangular o circular — alivianamiento, "
            "asiento de pieza, registro de molde."
        ),
        alternative_archetypes=("rectangular_pocket", "circular_pocket"),
        alternative_descriptions=(
            "Vaciado rectangular",
            "Vaciado circular / pocket cilíndrico",
        ),
        typical_dimensions={
            "depth_mm": (1.0, 50.0),
        },
        disambiguation_question=(
            "¿Vaciado rectangular o circular? "
            "[en: rectangular or circular pocket?]"
        ),
        notes="Use build_rectangular_pocket for rectangles.",
    ),
    VocabEntry(
        term="saliente",
        primary_archetype="boss",
        primary_description=(
            "Saliente / boss — extrusión local sobre una cara para "
            "asiento, mounting, o aumento de espesor."
        ),
        alternative_archetypes=("flange_boss", "threaded_boss"),
        alternative_descriptions=(
            "Saliente cilíndrico con barreno opcional",
            "Saliente con barreno roscado (tap)",
        ),
        typical_dimensions={
            "od_mm": (5.0, 100.0),
            "height_mm": (3.0, 50.0),
        },
        disambiguation_question=(
            "¿Saliente liso, con barreno pasante, o con barreno "
            "roscado? "
            "[en: plain boss, with through-hole, or with threaded hole?]"
        ),
        notes=(
            "build_flange_boss for plain/through-bore; "
            "build_threaded_boss for tap-hole."
        ),
    ),
    VocabEntry(
        term="ensamble",
        primary_archetype="needs_assembly_workflow",
        primary_description=(
            "Ensamble = .SLDASM, no una pieza individual. v1 expone "
            "tools de ensamble (add_*_mate, insert_component, etc) "
            "pero NO modela piezas dentro del ensamble."
        ),
        alternative_archetypes=(),
        alternative_descriptions=(),
        typical_dimensions={},
        disambiguation_question=(
            "Si quieres modelar un ensamble, primero crea las piezas "
            "individuales como .SLDPRT, luego usa el flujo de "
            "ensamble (insert_component + mates). "
            "[en: assemblies need parts first; build .SLDPRT files, "
            "then insert + mate.]"
        ),
    ),
    VocabEntry(
        term="rosca",
        primary_archetype="needs_custom_modeling",
        primary_description=(
            "Rosca / cuerda / hilo. v1 NO genera cuerda real "
            "(cosmética ni helicoidal). Usa hole_wizard para "
            "barrenos roscados con metadata ISO; documenta el "
            "tamaño nominal en el dibujo."
        ),
        alternative_archetypes=(),
        alternative_descriptions=(),
        typical_dimensions={
            "nominal_diameter_mm": (3.0, 30.0),
        },
        disambiguation_question=(
            "v1 no genera la cuerda visualmente. ¿Lo que necesitas "
            "es un barreno con metadata ISO (hole_wizard) o un "
            "saliente roscado (build_threaded_boss)? "
            "[en: v1 has no thread-cut feature. Do you need a tapped "
            "hole or a threaded boss?]"
        ),
    ),
)


# Build a fast-lookup index. Keep both lower and exact term as keys
# so accent variants and case differences match. Customers may type
# 'rin' or 'Rin' — both should resolve.
def _normalize(term: str) -> str:
    """Lowercase + strip + drop common accents (á→a, é→e, etc) for
    forgiving lookup. Keeps the accented form as the canonical
    `term` field on the entry."""
    if not isinstance(term, str):
        return ""
    s = term.strip().lower()
    # Spanish-specific accent flattening — covers the common cases.
    accent_map = str.maketrans(
        "áéíóúüñ",
        "aeiouun",
    )
    return s.translate(accent_map)


_VOCAB_INDEX: dict[str, VocabEntry] = {
    _normalize(e.term): e for e in _VOCAB_ENTRIES
}


def lookup(term: str) -> VocabEntry | None:
    """Return the vocabulary entry for `term`, or None if unknown.

    Case-insensitive and accent-insensitive: 'Rin', 'rin', 'RIN' all
    match the same entry. The canonical term spelling is preserved
    on the returned entry.
    """
    return _VOCAB_INDEX.get(_normalize(term))


def to_dict(entry: VocabEntry) -> dict[str, Any]:
    """Convert a VocabEntry to a dict for the MCP tool response.

    Tuples become lists (JSON-serializable). The dict shape matches
    what `clarify_autoparts_intent` returns.
    """
    return {
        "term": entry.term,
        "primary_archetype": entry.primary_archetype,
        "primary_description": entry.primary_description,
        "alternative_archetypes": list(entry.alternative_archetypes),
        "alternative_descriptions": list(entry.alternative_descriptions),
        "typical_dimensions": {
            k: [float(v[0]), float(v[1])]
            for k, v in entry.typical_dimensions.items()
        },
        "disambiguation_question": entry.disambiguation_question,
        "notes": entry.notes,
        "found": True,
    }


def all_terms() -> list[str]:
    """Return a sorted list of all vocabulary terms — for the
    `not-found` fallback to suggest what IS in the glossary."""
    return sorted(e.term for e in _VOCAB_ENTRIES)
