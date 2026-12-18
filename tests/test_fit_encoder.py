"""Unit tests for binary Garmin FIT encoder (header, CRC-16, scales, sentinels)."""

from __future__ import annotations

import struct
from datetime import UTC, datetime

import pytest

from s400_garmin_sync.fit_encoder import (
    FILE_ID_FIELDS,
    FILE_TYPE_WEIGHT,
    FIT_DATA_TYPE,
    FIT_EPOCH,
    FIT_HEADER_SIZE,
    FIT_PROFILE_VERSION,
    FIT_PROTOCOL_VERSION,
    MANUFACTURER_GARMIN,
    MESG_NUM_FILE_ID,
    MESG_NUM_WEIGHT_SCALE,
    PRODUCT_GARMIN_INDEX_SCALE,
    UINT8_INVALID,
    UINT16_INVALID,
    WEIGHT_SCALE_FIELDS,
    compute_fit_crc,
    datetime_to_fit_timestamp,
    encode_weight_scale_fit,
)
from s400_garmin_sync.models import ScaleMeasurement


def _parse_single_fit(fit_bytes: bytes) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Decode header, verify CRCs, and unpack file_id + weight_scale data records."""
    assert len(fit_bytes) > FIT_HEADER_SIZE + 2

    header = fit_bytes[:FIT_HEADER_SIZE]
    header_size, proto_ver, profile_ver, data_size, data_type, header_crc = struct.unpack(
        "<BBHI4sH", header
    )
    assert header_size == FIT_HEADER_SIZE
    assert proto_ver == FIT_PROTOCOL_VERSION
    assert profile_ver == FIT_PROFILE_VERSION
    assert data_type == FIT_DATA_TYPE
    assert header_crc == compute_fit_crc(header[:12])
    assert len(fit_bytes) == FIT_HEADER_SIZE + data_size + 2

    data_bytes = fit_bytes[FIT_HEADER_SIZE : FIT_HEADER_SIZE + data_size]
    trailing_crc = struct.unpack("<H", fit_bytes[-2:])[0]
    assert trailing_crc == compute_fit_crc(header + data_bytes)
    assert trailing_crc == compute_fit_crc(data_bytes)

    offset = 0
    # Definition 0: file_id
    assert data_bytes[offset] == 0x40
    offset += 1
    _res, arch, global_mesg, num_fields = struct.unpack_from("<BBHB", data_bytes, offset)
    offset += 5
    assert arch == 0
    assert global_mesg == MESG_NUM_FILE_ID
    assert num_fields == len(FILE_ID_FIELDS)
    offset += num_fields * 3

    # Data 0: file_id
    assert data_bytes[offset] == 0x00
    offset += 1
    file_id_values = struct.unpack_from("<BHHII", data_bytes, offset)
    offset += struct.calcsize("<BHHII")

    # Definition 1: weight_scale
    assert data_bytes[offset] == 0x41
    offset += 1
    _res, arch, global_mesg, num_fields = struct.unpack_from("<BBHB", data_bytes, offset)
    offset += 5
    assert arch == 0
    assert global_mesg == MESG_NUM_WEIGHT_SCALE
    assert num_fields == len(WEIGHT_SCALE_FIELDS)

    # Confirm heart_rate field is NOT present in weight_scale definition
    defined_field_nums = []
    for _ in range(num_fields):
        fnum, _fsize, _btype = struct.unpack_from("<BBB", data_bytes, offset)
        defined_field_nums.append(fnum)
        offset += 3
    assert defined_field_nums == [f[0] for f in WEIGHT_SCALE_FIELDS]

    # Data 1: weight_scale
    assert data_bytes[offset] == 0x01
    offset += 1
    weight_values = struct.unpack_from("<IHHHHHBBBH", data_bytes, offset)
    offset += struct.calcsize("<IHHHHHBBBH")
    assert offset == len(data_bytes)

    return file_id_values, weight_values


def test_fit_encoder_full_measurement_scales_and_crc() -> None:
    ts = datetime(2026, 3, 15, 7, 30, 0, tzinfo=UTC)
    measurement = ScaleMeasurement(
        timestamp_utc=ts,
        member_id="100001",
        member_name="Person One",
        weight_kg=78.45,
        bmi=23.6,
        fat_pct=18.25,
        water_pct=58.4,
        muscle_mass_kg=35.8,
        bone_mass_kg=3.25,
        visceral_fat=7,
        metabolic_age=31,
        physique_rating=5,
        heart_rate=62,  # Must stay in model, never written to weight_scale mesg 30
    )

    fit_bytes = encode_weight_scale_fit(measurement)
    file_id_values, weight_values = _parse_single_fit(fit_bytes)

    expected_fit_ts = int((ts - FIT_EPOCH).total_seconds())
    assert datetime_to_fit_timestamp(ts) == expected_fit_ts

    file_type, manufacturer, product, _serial, time_created = file_id_values
    assert file_type == FILE_TYPE_WEIGHT
    assert manufacturer == MANUFACTURER_GARMIN
    assert product == PRODUCT_GARMIN_INDEX_SCALE
    assert time_created == expected_fit_ts

    (
        fit_ts,
        weight_raw,
        fat_raw,
        water_raw,
        bone_raw,
        muscle_raw,
        physique,
        metabolic_age,
        visceral_fat,
        bmi_raw,
    ) = weight_values

    assert fit_ts == expected_fit_ts
    assert weight_raw == 7845  # scale 100
    assert fat_raw == 1825  # scale 100
    assert water_raw == 5840  # scale 100
    assert bone_raw == 325  # scale 100
    assert muscle_raw == 3580  # scale 100
    assert physique == 5
    assert metabolic_age == 31
    assert visceral_fat == 7
    assert bmi_raw == 236  # scale 10 (distinct from 100!)


def test_fit_encoder_uses_invalid_sentinels_for_missing_bioimpedance_fields() -> None:
    ts = datetime(2026, 3, 15, 8, 0, 0, tzinfo=UTC)
    measurement = ScaleMeasurement(
        timestamp_utc=ts,
        member_id="100002",
        member_name="Person Two",
        weight_kg=56.2,
    )

    fit_bytes = encode_weight_scale_fit(measurement)
    _file_id_values, weight_values = _parse_single_fit(fit_bytes)

    (
        _fit_ts,
        weight_raw,
        fat_raw,
        water_raw,
        bone_raw,
        muscle_raw,
        physique,
        metabolic_age,
        visceral_fat,
        bmi_raw,
    ) = weight_values

    assert weight_raw == 5620
    assert fat_raw == UINT16_INVALID
    assert water_raw == UINT16_INVALID
    assert bone_raw == UINT16_INVALID
    assert muscle_raw == UINT16_INVALID
    assert physique == UINT8_INVALID
    assert metabolic_age == UINT8_INVALID
    assert visceral_fat == UINT8_INVALID
    assert bmi_raw == UINT16_INVALID


def test_fit_encoder_rejects_empty_or_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="At least one"):
        encode_weight_scale_fit([])

    naive_dt = datetime(2026, 3, 15, 8, 0, 0)
    with pytest.raises(ValueError, match="timezone-aware"):
        encode_weight_scale_fit(
            ScaleMeasurement(
                timestamp_utc=naive_dt,
                member_id="1",
                member_name="User",
                weight_kg=70.0,
            )
        )
