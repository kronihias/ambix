"""
ambix_warp — non-linear azimuth / elevation warping.

Parameters (index order):
    0  Az Warp factor     0.5 = no warp
    1  Az Warp curve
    2  El Warp factor     0.5 = no warp
    3  El Warp curve
    4  Ambi In order
    5  Ambi Out order
    6  PreEmphasis

Default values give an identity transform.
"""

import os
import sys
import numpy as np
import pytest
from scipy.special import lpmv, factorial

sys.path.insert(0, os.path.dirname(__file__))

from conftest import SR, BLOCK, N_AMBI_CH, run_testhost


SETTLE_SAMPLES = 16384


def run_settled(plugin, audio: np.ndarray) -> np.ndarray:
    silence = np.zeros((audio.shape[0], SETTLE_SAMPLES), dtype=np.float32)
    full    = np.concatenate([silence, audio], axis=1)
    out     = plugin(full, SR)
    return out[:, SETTLE_SAMPLES:]


@pytest.fixture(scope="module")
def noise_ambi():
    rng = np.random.default_rng(8)
    return rng.standard_normal((N_AMBI_CH, BLOCK)).astype(np.float32)


def test_identity_at_defaults(plugin_warp, noise_ambi):
    plugin_warp["Az Warp factor"] = 0.5
    plugin_warp["El Warp factor"] = 0.5
    out = run_settled(plugin_warp, noise_ambi)
    np.testing.assert_allclose(out, noise_ambi, atol=5e-3,
        err_msg="Default warp factors should be transparent")


def test_output_finite_under_warp(plugin_warp, noise_ambi):
    """Non-default warp factors must still produce finite, right-shaped output.

    W (ACN 0) is *not* in general invariant under ambix_warp: the plugin
    re-projects the sound field through spherical-harmonic decode/encode
    stages which can redistribute energy across all channels. We therefore
    restrict the assertion to finiteness and shape.
    """
    plugin_warp["Az Warp factor"] = 0.8
    plugin_warp["El Warp factor"] = 0.3
    out = run_settled(plugin_warp, noise_ambi)
    assert np.all(np.isfinite(out))
    assert out.shape == noise_ambi.shape


# ---------------------------------------------------------------------------
# Elevation warp + pre-emphasis level (5th order, via ambix_testhost)
# ---------------------------------------------------------------------------

ORDER   = 5
N_CH    = (ORDER + 1) ** 2
ACN_N   = np.repeat(np.arange(ORDER + 1), 2 * np.arange(ORDER + 1) + 1)
SEGMENT = 1024

ELEVATIONS = np.radians([-90., -60., -30., 0., 30., 60., 90.])
AZIMUTHS   = np.radians([0., 50., 170.])

# (curve, warp factor): warp factor is the value shown in the GUI, -0.9 ... 0.9
WARPS = [("pole", 0.3), ("pole", -0.3), ("equator", 0.3), ("equator", -0.3)]


def sn3d(az: float, el: float, order: int) -> np.ndarray:
    """ACN/SN3D point source up to `order`, zero-padded to N_CH channels."""
    y = np.zeros(N_CH)
    for n in range(order + 1):
        for m in range(-n, n + 1):
            a = abs(m)
            norm = np.sqrt((2 - (m == 0)) * factorial(n - a) / factorial(n + a))
            trig = np.sin(a * az) if m < 0 else np.cos(a * az)
            # (-1)^m removes scipy's Condon-Shortley phase
            y[n * (n + 1) + m] = norm * (-1) ** a * lpmv(a, n, np.sin(el)) * trig
    return y


def warp_sources(sources: np.ndarray, curve: str, factor: float,
                 preemphasis: bool = True) -> np.ndarray:
    """Warp SN3D vectors (K, N_CH): each one is held for SEGMENT samples."""
    held  = np.repeat(sources, SEGMENT, axis=0).T
    audio = np.concatenate([np.zeros((N_CH, SETTLE_SAMPLES)), held], axis=1)
    out = run_testhost("ambix_warp", audio.astype(np.float32), N_CH, N_CH, params={
        "Az Warp factor": 0.5,
        "El Warp factor": (factor + 0.9) / 1.8,
        "El Warp curve":  1.0 if curve == "equator" else 0.0,
        "PreEmphasis":    1.0 if preemphasis else 0.0,
    })
    start = SETTLE_SAMPLES + SEGMENT // 2
    return out[:, start::SEGMENT].T[:len(sources)]


def energy(sn3d_signals: np.ndarray) -> np.ndarray:
    """Sound field energy over the sphere (N3D-weighted) per row."""
    return ((2 * ACN_N + 1) * sn3d_signals ** 2).sum(axis=1)


def level_change_db(curve, factor, source_order, preemphasis=True):
    src = np.array([sn3d(az, el, source_order)
                    for el in ELEVATIONS for az in AZIMUTHS])
    out = warp_sources(src, curve, factor, preemphasis)
    return 10 * np.log10(energy(out) / energy(src))


@pytest.mark.parametrize("curve,factor", WARPS)
def test_preemphasis_preserves_energy(curve, factor):
    """g^2 dmu' = dmu, so a warped field keeps its energy wherever it sits.

    A 2nd-order source leaves headroom for the orders the warp adds, so
    truncation at 5th order hardly matters.
    """
    db = level_change_db(curve, factor, source_order=2)
    np.testing.assert_allclose(db, 0.0, atol=0.15)


def test_equator_preemphasis_flattens_full_order_sources():
    """Strong warp towards the equator, no order headroom."""
    on  = level_change_db("equator", -0.5, source_order=ORDER)
    off = level_change_db("equator", -0.5, source_order=ORDER, preemphasis=False)
    assert np.ptp(on) < 1.5
    assert np.ptp(on) < np.ptp(off)


def beam_peak_elevation(signal: np.ndarray) -> float:
    """Elevation (rad) at which a beam on the azimuth 0 meridian is loudest."""
    el = np.linspace(-np.pi / 2, np.pi / 2, 361)
    beam = [np.dot((2 * ACN_N + 1) * sn3d(0.0, e, ORDER), signal) for e in el]
    return el[int(np.argmax(np.abs(beam)))]


def warped_elevation(el: float, curve: str, factor: float) -> float:
    """Where the warp curve sends a source at `el` (rad)."""
    mu, a, b = np.sin(el), factor, abs(factor)
    if curve == "pole":
        target = (mu + a) / (1 + a * mu)
    elif a < 0:
        target = (1 - b) * mu / (1 - b * mu ** 2)
    else:
        target = (b - 1 + np.sqrt((b - 1) ** 2 + 4 * b * mu ** 2)) / (2 * b * mu)
    return np.arcsin(target)


@pytest.mark.parametrize("curve,factor", WARPS)
def test_source_moves_to_warped_elevation(curve, factor):
    """The beam maximum follows the warp curve (factor > 0: to north / poles).

    3rd-order source: at full order, truncation alone shifts the maximum by
    up to 6 degrees. Mixing up SN3D and N3D in the matrix shows up here.
    """
    src = sn3d(0.0, np.radians(30.0), 3)[None, :]
    out = warp_sources(src, curve, factor, preemphasis=False)[0]
    target = warped_elevation(np.radians(30.0), curve, factor)
    assert abs(np.degrees(beam_peak_elevation(out) - target)) < 2.0


# ---------------------------------------------------------------------------
# Whole chain: ambix_encoder -> ambix_warp, level and direction
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("curve,factor", WARPS)
def test_encoder_into_warp_level_and_direction(curve, factor):
    """An encoded noise source lands on the warp curve at a steady level."""
    rng  = np.random.default_rng(3)
    mono = (0.3 * rng.standard_normal(SETTLE_SAMPLES * 2)).astype(np.float32)[None, :]
    levels = []
    for el_deg in (-60.0, -20.0, 20.0, 60.0):
        encoded = run_testhost("ambix_encoder", mono, 1, N_CH, params={
            "Azimuth": 0.5, "Elevation": 0.5 + el_deg / 360.0, "Size": 0.0})
        warped = run_testhost("ambix_warp", encoded, N_CH, N_CH, params={
            "Az Warp factor": 0.5,
            "El Warp factor": (factor + 0.9) / 1.8,
            "El Warp curve":  1.0 if curve == "equator" else 0.0,
            "PreEmphasis":    1.0})

        # a single source: every channel is the mono signal times a gain
        def gains(x):
            ref = mono[0, SETTLE_SAMPLES:]
            return x[:, SETTLE_SAMPLES:] @ ref / np.dot(ref, ref)

        g_in, g_out = gains(encoded), gains(warped)
        levels.append(10 * np.log10(energy(g_out[None]) / energy(g_in[None]))[0])

        target = warped_elevation(np.radians(el_deg), curve, factor)
        error  = np.degrees(beam_peak_elevation(g_out) - target)
        print(f"{curve} {factor:+.1f}: el {el_deg:+.0f} -> {np.degrees(target):+.1f} deg, "
              f"error {error:+.1f} deg, level {levels[-1]:+.2f} dB")
        assert abs(error) < 6.0

    assert np.ptp(levels) < 2.0


# ---------------------------------------------------------------------------
# Azimuth warp + pre-emphasis
# ---------------------------------------------------------------------------

# (curve, warp factor): "sides" is the -90/90 deg curve, "front" the 180/0 deg one
AZ_WARPS = [("sides", 0.3), ("sides", -0.3), ("front", 0.3), ("front", -0.3)]


def warp_azimuth(sources, curve, factor, preemphasis=True, el_curve="pole", el_factor=0.0):
    held  = np.repeat(sources, SEGMENT, axis=0).T
    audio = np.concatenate([np.zeros((N_CH, SETTLE_SAMPLES)), held], axis=1)
    out = run_testhost("ambix_warp", audio.astype(np.float32), N_CH, N_CH, params={
        "Az Warp factor": (factor + 0.9) / 1.8,
        "Az Warp curve":  1.0 if curve == "front" else 0.0,
        "El Warp factor": (el_factor + 0.9) / 1.8,
        "El Warp curve":  1.0 if el_curve == "equator" else 0.0,
        "PreEmphasis":    1.0 if preemphasis else 0.0,
    })
    return out[:, SETTLE_SAMPLES + SEGMENT // 2::SEGMENT].T[:len(sources)]


def warped_azimuth(az, curve, factor):
    """Where the warp sends a source at `az` (rad, ambiX: positive = left).

    factor > 0 pulls towards the right (sides) or towards the front (front).
    """
    if curve == "sides":
        s = np.sin(-az / 2)
        return -2 * np.arcsin((s + factor) / (1 + factor * s))
    c = np.cos(az)
    return np.sign(az) * np.arccos((c + factor) / (1 + factor * c))


AZ_SOURCES = np.radians([-150., -90., -45., 0., 45., 90., 150., 180.])


@pytest.mark.parametrize("curve,factor", AZ_WARPS)
def test_azimuth_preemphasis_preserves_energy(curve, factor):
    src = np.array([sn3d(az, el, 2) for az in AZ_SOURCES
                    for el in np.radians([-60., 0., 60.])])
    out = warp_azimuth(src, curve, factor)
    db  = 10 * np.log10(energy(out) / energy(src))
    np.testing.assert_allclose(db, 0.0, atol=0.15)


def test_combined_azimuth_and_elevation_preserve_energy():
    src = np.array([sn3d(az, el, 2) for az in AZ_SOURCES
                    for el in np.radians([-60., 0., 60.])])
    out = warp_azimuth(src, "front", 0.2, el_curve="equator", el_factor=-0.2)
    db  = 10 * np.log10(energy(out) / energy(src))
    np.testing.assert_allclose(db, 0.0, atol=0.15)


@pytest.mark.parametrize("curve", ["sides", "front"])
def test_azimuth_preemphasis_flattens_full_order_sources(curve):
    src = np.array([sn3d(az, 0.0, ORDER) for az in AZ_SOURCES])
    def spread(preemphasis):
        out = warp_azimuth(src, curve, 0.5, preemphasis)
        return np.ptp(10 * np.log10(energy(out) / energy(src)))
    assert spread(True) < 2.2
    assert spread(True) < 0.5 * spread(False)


@pytest.mark.parametrize("curve,factor", AZ_WARPS)
def test_source_moves_to_warped_azimuth(curve, factor):
    az_in = np.radians([-60., -30., 30., 60.])
    out   = warp_azimuth(np.array([sn3d(az, 0.0, 3) for az in az_in]),
                         curve, factor, preemphasis=False)
    grid = np.radians(np.arange(-180.0, 180.0, 0.5))
    beam = np.array([(2 * ACN_N + 1) * sn3d(a, 0.0, ORDER) for a in grid]) @ out.T
    peak = grid[np.argmax(np.abs(beam), axis=0)]
    np.testing.assert_allclose(np.degrees(peak),
                               np.degrees(warped_azimuth(az_in, curve, factor)), atol=3.0)
