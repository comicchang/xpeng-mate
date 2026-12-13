"""Map internal XPeng vehicle type codes to public commercial model names.

MIT-licensed structural reference: ``dale0525/XPeng`` (``packages/protocol/src/vehicle-model.ts``,
see ``NOTICE`` §2).  Both ``vehicleTypeCode`` and internal ``vehicleTypeName`` values
returned by ``/biz/v5/vehicle/v2/myVehicles`` may carry internal platform codes (for example
``D55`` / ``DF`` for P5 or ``E38`` for G9).  This module resolves either form to the
recognised commercial name and falls back cleanly when an unknown code is seen.
"""

from __future__ import annotations

from typing import Mapping, Optional

MODEL_NAME_BY_CODE: Mapping[str, str] = {
    # G3 / G3i
    "D20": "G3",
    "D20P": "G3",
    "D21": "G3",
    "DB": "G3",
    "DC": "G3",
    "DE": "G3",
    "D22": "G3i",
    "DG": "G3i",
    # P5
    "D55": "P5",
    "DF": "P5",
    # P7 / P7i / P7+
    "E28": "P7",
    "E29": "P7",
    "ED": "P7",
    "EH": "P7",
    "E28A": "P7i",
    "EF": "P7i",
    "F57": "P7+",
    "F57A": "P7+",
    "FC": "P7+",
    "FJ": "P7+",
    # G9 / G9L
    "E38": "G9",
    "E38B": "G9",
    "EA": "G9",
    "EE": "G9",
    "G02": "G9L",
    "GB": "G9L",
    # G6
    "F30": "G6",
    "F30B": "G6",
    "F30BS": "G6",
    "FA": "G6",
    "FF": "G6",
    "FK": "G6",
    # G7
    "F01": "G7",
    "F01S": "G7",
    "FE": "G7",
    "FH": "G7",
    # GX
    "G01ES": "GX",
    "GA": "GX",
    # X9
    "H93": "X9",
    "H93AE": "X9",
    "H93AS": "X9",
    "HA": "X9",
    "HE": "X9",
    "HR": "X9",
    # MONA M03 / L05 / L03
    "D01": "M03",
    "D01A": "M03",
    "DM": "M03",
    "DP": "M03",
    "D02": "L05",
    "DJ": "L05",
    "D03": "L03",
    "DS": "L03",
}


def public_model_name(code: Optional[str]) -> Optional[str]:
    """Return the commercial XPeng model name for an internal code, or ``None``."""
    if not code:
        return None
    normalized = str(code).strip().upper()
    if not normalized:
        return None
    return MODEL_NAME_BY_CODE.get(normalized)


def vehicle_model_label(
    vehicle_type_code: Optional[str] = None,
    vehicle_type_name: Optional[str] = None,
) -> Optional[str]:
    """Resolve a human-readable model label for display in reports and UI.

    Checks ``vehicle_type_code`` first, then ``vehicle_type_name`` (which may
    itself carry a platform code), and falls back to the raw non-empty
    ``vehicle_type_name`` when neither matches a known code.
    """
    mapped = public_model_name(vehicle_type_code) or public_model_name(vehicle_type_name)
    if mapped:
        return mapped
    if vehicle_type_name and str(vehicle_type_name).strip():
        return str(vehicle_type_name).strip()
    if vehicle_type_code and str(vehicle_type_code).strip():
        return str(vehicle_type_code).strip()
    return None
