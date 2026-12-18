"""Pure in-memory Garmin FIT binary encoder for weight_scale measurements."""

from __future__ import annotations

import struct
from collections.abc import Sequence
from datetime import UTC, datetime

from s400_garmin_sync.models import ScaleMeasurement

FIT_EPOCH = datetime(1989, 12, 31, 0, 0, 0, tzinfo=UTC)
FIT_HEADER_SIZE = 14
FIT_PROTOCOL_VERSION = 0x20
FIT_PROFILE_VERSION = 2132
FIT_DATA_TYPE = b".FIT"

# Global FIT message numbers
MESG_NUM_FILE_ID = 0
MESG_NUM_WEIGHT_SCALE = 30

# Local message numbers within the generated FIT stream
LOCAL_MESG_FILE_ID = 0
LOCAL_MESG_WEIGHT_SCALE = 1

# FIT record header bits
RECORD_HEADER_DEFINITION_BIT = 0x40
ARCHITECTURE_LITTLE_ENDIAN = 0

# FIT base types
BASE_TYPE_ENUM = 0x00
BASE_TYPE_UINT8 = 0x02
BASE_TYPE_UINT16 = 0x84
BASE_TYPE_UINT32 = 0x86
BASE_TYPE_UINT32Z = 0x8C

# FIT invalid sentinels (never substitute 0 for missing metrics)
UINT8_INVALID = 0xFF
UINT16_INVALID = 0xFFFF
UINT32_INVALID = 0xFFFFFFFF

# file_id field values
FILE_TYPE_WEIGHT = 9
MANUFACTURER_GARMIN = 1
PRODUCT_GARMIN_INDEX_SCALE = 2429
DEFAULT_SERIAL_NUMBER = 1234

# weight_scale field numbers (FIT Profile)
FIELD_TIMESTAMP = 253
FIELD_WEIGHT = 0
FIELD_PERCENT_FAT = 1
FIELD_PERCENT_HYDRATION = 2
FIELD_BONE_MASS = 4
FIELD_MUSCLE_MASS = 5
FIELD_PHYSIQUE_RATING = 8
FIELD_METABOLIC_AGE = 10
FIELD_VISCERAL_FAT_RATING = 11
FIELD_BMI = 13

# file_id field numbers (FIT Profile)
FILE_ID_FIELD_TYPE = 0
FILE_ID_FIELD_MANUFACTURER = 1
FILE_ID_FIELD_PRODUCT = 2
FILE_ID_FIELD_SERIAL_NUMBER = 3
FILE_ID_FIELD_TIME_CREATED = 4

# FIT scale factors
SCALE_WEIGHT = 100
SCALE_PERCENT = 100
SCALE_MASS = 100
SCALE_BMI = 10

_CRC_NIBBLE_TABLE: tuple[int, ...] = (
    0x0000,
    0xCC01,
    0xD801,
    0x1400,
    0xF001,
    0x3C00,
    0x2800,
    0xE401,
    0xA001,
    0x6C00,
    0x7800,
    0xB401,
    0x5000,
    0x9C01,
    0x8801,
    0x4400,
)

# Field definitions: (field_num, byte_size, base_type)
FILE_ID_FIELDS: tuple[tuple[int, int, int], ...] = (
    (FILE_ID_FIELD_TYPE, 1, BASE_TYPE_ENUM),
    (FILE_ID_FIELD_MANUFACTURER, 2, BASE_TYPE_UINT16),
    (FILE_ID_FIELD_PRODUCT, 2, BASE_TYPE_UINT16),
    (FILE_ID_FIELD_SERIAL_NUMBER, 4, BASE_TYPE_UINT32Z),
    (FILE_ID_FIELD_TIME_CREATED, 4, BASE_TYPE_UINT32),
)

# Note: heart_rate is intentionally omitted because FIT weight_scale (mesg 30) has no HR field.
WEIGHT_SCALE_FIELDS: tuple[tuple[int, int, int], ...] = (
    (FIELD_TIMESTAMP, 4, BASE_TYPE_UINT32),
    (FIELD_WEIGHT, 2, BASE_TYPE_UINT16),
    (FIELD_PERCENT_FAT, 2, BASE_TYPE_UINT16),
    (FIELD_PERCENT_HYDRATION, 2, BASE_TYPE_UINT16),
    (FIELD_BONE_MASS, 2, BASE_TYPE_UINT16),
    (FIELD_MUSCLE_MASS, 2, BASE_TYPE_UINT16),
    (FIELD_PHYSIQUE_RATING, 1, BASE_TYPE_UINT8),
    (FIELD_METABOLIC_AGE, 1, BASE_TYPE_UINT8),
    (FIELD_VISCERAL_FAT_RATING, 1, BASE_TYPE_UINT8),
    (FIELD_BMI, 2, BASE_TYPE_UINT16),
)


def compute_fit_crc(data: bytes) -> int:
    """Compute the standard Garmin FIT 16-bit CRC over the given byte sequence."""
    crc = 0
    for byte in data:
        tmp = _CRC_NIBBLE_TABLE[crc & 0x0F]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_NIBBLE_TABLE[byte & 0x0F]

        tmp = _CRC_NIBBLE_TABLE[crc & 0x0F]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_NIBBLE_TABLE[(byte >> 4) & 0x0F]
    return crc


def datetime_to_fit_timestamp(dt: datetime) -> int:
    """Convert a timezone-aware UTC datetime to a FIT uint32 timestamp."""
    if dt.tzinfo is None:
        raise ValueError("Measurement timestamp must be timezone-aware (UTC)")
    utc_dt = dt.astimezone(UTC)
    seconds = round((utc_dt - FIT_EPOCH).total_seconds())
    if seconds < 0 or seconds >= UINT32_INVALID:
        raise ValueError(f"Timestamp out of valid FIT range: {utc_dt.isoformat()}")
    return seconds


def _encode_scaled_uint16(value: float | None, scale: int) -> int:
    if value is None:
        return UINT16_INVALID
    encoded = round(value * scale)
    if encoded < 0 or encoded >= UINT16_INVALID:
        raise ValueError(f"Scaled uint16 value out of FIT bounds: {value} * {scale} = {encoded}")
    return encoded


def _encode_optional_uint8(value: int | None) -> int:
    if value is None:
        return UINT8_INVALID
    if value < 0 or value >= UINT8_INVALID:
        raise ValueError(f"uint8 value out of FIT bounds: {value}")
    return value


def _build_definition_message(
    local_mesg_num: int,
    global_mesg_num: int,
    fields: Sequence[tuple[int, int, int]],
) -> bytes:
    header = bytes([RECORD_HEADER_DEFINITION_BIT | (local_mesg_num & 0x0F)])
    fixed = struct.pack("<BBHB", 0, ARCHITECTURE_LITTLE_ENDIAN, global_mesg_num, len(fields))
    field_defs = b"".join(struct.pack("<BBB", fnum, fsize, btype) for fnum, fsize, btype in fields)
    return header + fixed + field_defs


def _build_file_id_data_message(time_created: int) -> bytes:
    header = bytes([LOCAL_MESG_FILE_ID & 0x0F])
    payload = struct.pack(
        "<BHHII",
        FILE_TYPE_WEIGHT,
        MANUFACTURER_GARMIN,
        PRODUCT_GARMIN_INDEX_SCALE,
        DEFAULT_SERIAL_NUMBER,
        time_created,
    )
    return header + payload


def _build_weight_scale_data_message(measurement: ScaleMeasurement) -> bytes:
    if measurement.weight_kg <= 0:
        raise ValueError(f"weight_kg must be positive, got {measurement.weight_kg}")

    header = bytes([LOCAL_MESG_WEIGHT_SCALE & 0x0F])
    payload = struct.pack(
        "<IHHHHHBBBH",
        datetime_to_fit_timestamp(measurement.timestamp_utc),
        _encode_scaled_uint16(measurement.weight_kg, SCALE_WEIGHT),
        _encode_scaled_uint16(measurement.fat_pct, SCALE_PERCENT),
        _encode_scaled_uint16(measurement.water_pct, SCALE_PERCENT),
        _encode_scaled_uint16(measurement.bone_mass_kg, SCALE_MASS),
        _encode_scaled_uint16(measurement.muscle_mass_kg, SCALE_MASS),
        _encode_optional_uint8(measurement.physique_rating),
        _encode_optional_uint8(measurement.metabolic_age),
        _encode_optional_uint8(measurement.visceral_fat),
        _encode_scaled_uint16(measurement.bmi, SCALE_BMI),
    )
    return header + payload


def encode_weight_scale_fit(
    measurements: ScaleMeasurement | Sequence[ScaleMeasurement],
) -> bytes:
    """Encode one or more ScaleMeasurement records into a valid Garmin .fit byte stream."""
    items = (measurements,) if isinstance(measurements, ScaleMeasurement) else tuple(measurements)
    if not items:
        raise ValueError("At least one ScaleMeasurement is required to encode a FIT file")

    time_created = datetime_to_fit_timestamp(items[0].timestamp_utc)

    records = bytearray()
    records.extend(_build_definition_message(LOCAL_MESG_FILE_ID, MESG_NUM_FILE_ID, FILE_ID_FIELDS))
    records.extend(_build_file_id_data_message(time_created))
    records.extend(
        _build_definition_message(
            LOCAL_MESG_WEIGHT_SCALE,
            MESG_NUM_WEIGHT_SCALE,
            WEIGHT_SCALE_FIELDS,
        )
    )
    for measurement in items:
        records.extend(_build_weight_scale_data_message(measurement))

    data_bytes = bytes(records)
    header_without_crc = struct.pack(
        "<BBHI4s",
        FIT_HEADER_SIZE,
        FIT_PROTOCOL_VERSION,
        FIT_PROFILE_VERSION,
        len(data_bytes),
        FIT_DATA_TYPE,
    )
    header_crc = compute_fit_crc(header_without_crc)
    header = header_without_crc + struct.pack("<H", header_crc)

    # For a 14-byte header with valid header_crc, CRC(header + data) == CRC(data).
    file_crc = compute_fit_crc(header + data_bytes)
    return header + data_bytes + struct.pack("<H", file_crc)
