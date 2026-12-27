"""D-01: Live EnergyPlus physics regression tests (A-01, A-02, A-03).

Runs real EnergyPlus simulations to verify that Building North Axis (A-01) and
Multi-Zone Shading:Overhang (A-02) produce genuine physical changes in solar gain
and cooling load, and verifies SBC 601 per-window SHGC overhang credit (A-03).
Live EnergyPlus tests skip cleanly with an explicit message if EnergyPlus is absent.
"""

from pathlib import Path
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from building_profiles import evaluate_sbc_compliance
from chapter2_lab import run_chapter2_lab
from multizone_gbxml import (
    _evaluate_multizone_sbc,
    build_parametric_multizone_gbxml,
    parse_multizone_gbxml,
    run_multizone_gbxml,
)
from runtime_resources import energyplus_paths
from weather_epw import parse_epw_bytes
from web_server import build_web_config


def _has_energyplus():
    try:
        cfg = build_web_config(PACKAGE)
        exe, idd = energyplus_paths(cfg)
        return exe.is_file() and idd.is_file()
    except Exception:
        return False


HAS_EP = _has_energyplus()
DHAHRAN_EPW = PACKAGE / 'data/weather/SAU_Dhahran_TMYx.epw'


class SbcOverhangPhysicsTests(unittest.TestCase):
    """A-03: Deterministic SBC 601 SHGC overhang credit checks (runs with or without EP)."""

    def test_a03_164m_window_05m_overhang_shgc_030_must_fail_sbc601(self):
        weather_meta = parse_epw_bytes(DHAHRAN_EPW.read_bytes(), filename=DHAHRAN_EPW.name)
        spec = {
            'envelope_type': 'custom',
            'schedule_profile': 'saudi_classroom',
            'wall_R_m2K_W': 3.0,
            'roof_R_m2K_W': 4.5,
            'floor_R_m2K_W': 2.5,
            'window_U_W_m2K': 2.0,
            'window_SHGC': 0.30,
            'length_m': 12.0,
            'width_m': 8.0,
            'height_m': 3.0,
            'window_height_m': 1.64,
            'window_width_m': 4.0,
            'east_window_width_m': 0.0,
            'west_window_width_m': 0.0,
            'north_window_width_m': 0.0,
            'overhang_depth_m': 0.50,
            'north_axis_deg': 0.0,
        }
        sbc = evaluate_sbc_compliance(spec, weather_meta=weather_meta)
        shgc_chk = next(c for c in sbc['checks'] if c['key'] == 'window_SHGC')
        # A-03: No overhang SHGC credit applied -> actual equals raw 0.30 > 0.25 -> FAIL + bilingual note
        self.assertAlmostEqual(shgc_chk['actual'], 0.30, places=3)
        self.assertFalse(shgc_chk['passed'])
        self.assertFalse(sbc['overhang_credit_applied'])
        self.assertEqual(sbc['shgc_overhang_multiplier'], 1.0)
        self.assertIn('لم يُحتسب أثر الكاسرة', sbc['summary_ar'])
        self.assertIn('not credited', sbc['summary_en'])

        # Same check through Multi-Zone 3D _evaluate_multizone_sbc with 1.64 m tall window
        model_3d = {
            'constructions': {'c1': {'r_value': 3.0}},
            'window_types': {'w1': {'u_value': 2.0, 'shgc': 0.30}},
            'surfaces': [
                {
                    'name': 'WallS',
                    'bc': 'Outdoors',
                    'ep_type': 'Wall',
                    'construction_role': 'wall',
                    'cid': 'c1',
                    'pts': [(0.0, 0.0, 3.0), (0.0, 0.0, 0.0), (10.0, 0.0, 0.0), (10.0, 0.0, 3.0)],
                },
            ],
            'openings': [
                {
                    'name': 'WinS',
                    'ep_type': 'Window',
                    'parent': 'WallS',
                    'wt_id': 'w1',
                    'area': 4.0 * 1.64,
                    'pts': [(2.0, 0.0, 2.44), (2.0, 0.0, 0.80), (6.0, 0.0, 0.80), (6.0, 0.0, 2.44)],
                },
            ],
        }
        sbc_mz = _evaluate_multizone_sbc(
            model_3d,
            {'overhang_depth_m': 0.50, 'north_axis_deg': 0.0, 'schedule_profile': 'saudi_classroom'},
            weather_meta,
        )
        mz_shgc_chk = next(c for c in sbc_mz['checks'] if c['key'] == 'window_SHGC')
        self.assertAlmostEqual(mz_shgc_chk['actual'], 0.30, places=3)
        self.assertFalse(mz_shgc_chk['passed'])
        self.assertFalse(sbc_mz['overhang_credit_applied'])
        self.assertIn('لم يُحتسب أثر الكاسرة', sbc_mz['summary_ar'])
        self.assertIn('not credited', sbc_mz['summary_en'])

    def test_a03_north_window_receives_no_overhang_shgc_credit(self):
        weather_meta = parse_epw_bytes(DHAHRAN_EPW.read_bytes(), filename=DHAHRAN_EPW.name)
        spec = {
            'envelope_type': 'custom',
            'schedule_profile': 'saudi_classroom',
            'wall_R_m2K_W': 3.0,
            'roof_R_m2K_W': 4.5,
            'floor_R_m2K_W': 2.5,
            'window_U_W_m2K': 2.0,
            'window_SHGC': 0.30,
            'length_m': 12.0,
            'width_m': 8.0,
            'height_m': 3.0,
            'window_height_m': 1.5,
            'window_width_m': 0.0,
            'east_window_width_m': 0.0,
            'west_window_width_m': 0.0,
            'north_window_width_m': 4.0,
            'overhang_depth_m': 1.5,
            'north_axis_deg': 0.0,
        }
        sbc = evaluate_sbc_compliance(spec, weather_meta=weather_meta)
        shgc_chk = next(c for c in sbc['checks'] if c['key'] == 'window_SHGC')
        self.assertAlmostEqual(shgc_chk['actual'], 0.30, places=3)
        self.assertFalse(shgc_chk['passed'])


@unittest.skipUnless(HAS_EP, 'EnergyPlus executable not available; skipping live physics tests.')
class LiveEnergyPlusPhysicsTests(unittest.TestCase):
    """D-01: Real EnergyPlus 24.1.0 physics verification for A-01 and A-02."""

    def setUp(self):
        self.cfg = build_web_config(PACKAGE)
        self.weather_meta = parse_epw_bytes(DHAHRAN_EPW.read_bytes(), filename=DHAHRAN_EPW.name)

    def test_a01_chapter2_orientation_0_vs_90_changes_solar_and_cooling(self):
        base_spec = {
            'length_m': 12.0,
            'width_m': 8.0,
            'height_m': 3.0,
            'envelope_type': 'custom',
            'thermal_mass': 'medium',
            'wall_R_m2K_W': 2.5,
            'roof_R_m2K_W': 4.0,
            'floor_R_m2K_W': 2.0,
            'window_width_m': 8.0,
            'window_height_m': 2.0,
            'east_window_width_m': 0.0,
            'west_window_width_m': 0.0,
            'north_window_width_m': 0.0,
            'window_U_W_m2K': 2.2,
            'window_SHGC': 0.60,
            'overhang_depth_m': 0.0,
            'infiltration_ach': 0.5,
            'lighting_W': 500.0,
            'heating_setpoint_C': 20.0,
            'cooling_setpoint_C': 24.0,
            'schedule_profile': 'saudi_classroom',
        }
        results = {}
        for angle in (0.0, 90.0):
            with tempfile.TemporaryDirectory() as td:
                tdir = Path(td)
                sp = dict(base_spec, north_axis_deg=angle)
                res = run_chapter2_lab(
                    PACKAGE, tdir / 'rev', tdir / 'run', sp, self.cfg,
                    weather_path=DHAHRAN_EPW, weather_meta=self.weather_meta,
                )
                self.assertEqual(res['status'], 'workflow_completed', res.get('error'))
                err_txt = (tdir / 'rev/cases/chapter2/eplusout.err').read_text(encoding='utf-8', errors='replace')
                self.assertNotIn('Any non-zero Building/Zone North Axes', err_txt)
                results[angle] = res

        c0 = results[0.0]['annual']['cooling_GJ']
        c90 = results[90.0]['annual']['cooling_GJ']
        s0 = results[0.0]['annual_breakdown']['totals_GJ']['window_solar_GJ']
        s90 = results[90.0]['annual_breakdown']['totals_GJ']['window_solar_GJ']
        self.assertGreater(abs(s90 - s0), 1.0, f'Expected solar change between 0° ({s0}) and 90° ({s90})')
        self.assertGreater(abs(c90 - c0), 1.0, f'Expected cooling change between 0° ({c0}) and 90° ({c90})')

    def test_a01_and_a02_multizone_orientation_and_overhang_physics(self):
        xml_bytes, _fname = build_parametric_multizone_gbxml({
            'length_m': 12.0,
            'width_m': 8.0,
            'height_m': 3.0,
            'floors': 1,
            'nx': 1,
            'ny': 1,
            'layout': 'grid',
            'wall_R_m2K_W': 2.5,
            'roof_R_m2K_W': 4.0,
            'floor_R_m2K_W': 2.0,
            'window_wwr': 0.35,
            'window_U_W_m2K': 2.2,
            'window_SHGC': 0.60,
        })
        # Verify parsed model exists before running EP
        self.assertGreater(len(parse_multizone_gbxml(xml_bytes, 'box.xml')['openings']), 0)

        def _run_mz(north_deg, overhang_m):
            with tempfile.TemporaryDirectory() as td:
                tdir = Path(td)
                res = run_multizone_gbxml(
                    PACKAGE, tdir / 'rev', tdir / 'run',
                    {
                        'raw_bytes': xml_bytes,
                        'filename': 'box.xml',
                        'options': {
                            'hvac_system': 'ideal_loads',
                            'north_axis_deg': north_deg,
                            'overhang_depth_m': overhang_m,
                            'schedule_profile': 'saudi_classroom',
                        },
                    },
                    self.cfg, weather_path=DHAHRAN_EPW, weather_meta=self.weather_meta,
                )
                self.assertEqual(res['status'], 'workflow_completed', res.get('error'))
                self.assertEqual(res['error_counts'].get('fatal', 0), 0)
                self.assertEqual(res['error_counts'].get('severe', 0), 0)
                return res

        r_base = _run_mz(0.0, 0.0)
        r_rot = _run_mz(90.0, 0.0)
        r_ovh = _run_mz(0.0, 1.0)

        # A-01: Rotating 12x8 m rectangular building 90 deg must change annual cooling
        cool_base = r_base['results']['annual_cooling_kWh']
        cool_rot = r_rot['results']['annual_cooling_kWh']
        self.assertGreater(
            abs(cool_rot - cool_base) / max(1.0, cool_base),
            0.015,
            f'A-01 failed: Multi-Zone 0° ({cool_base:.1f} kWh) vs 90° ({cool_rot:.1f} kWh) did not change',
        )

        # A-02: 1.0 m overhang must clearly cut transmitted solar (>= 15%) and cooling (>= 3%)
        sol_base = r_base['results']['annual_breakdown']['totals_GJ']['window_solar_GJ']
        sol_ovh = r_ovh['results']['annual_breakdown']['totals_GJ']['window_solar_GJ']
        cool_ovh = r_ovh['results']['annual_cooling_kWh']
        self.assertLess(
            sol_ovh,
            sol_base * 0.85,
            f'A-02 failed: 1 m overhang did not reduce solar ({sol_base:.2f} -> {sol_ovh:.2f} GJ)',
        )
        self.assertLess(
            cool_ovh,
            cool_base * 0.97,
            f'A-02 failed: 1 m overhang did not reduce cooling ({cool_base:.1f} -> {cool_ovh:.1f} kWh)',
        )

    def test_g01_cad_model_azimuth_applied_as_default_north_axis(self):
        """G-01: gbXML <CADModelAzimuth>90</CADModelAzimuth> must rotate the building like north_axis_deg=90."""
        xml_base, _ = build_parametric_multizone_gbxml({
            'length_m': 12.0, 'width_m': 8.0, 'height_m': 3.0,
            'floors': 1, 'nx': 1, 'ny': 1, 'layout': 'grid',
            'wall_R_m2K_W': 2.5, 'roof_R_m2K_W': 4.0, 'floor_R_m2K_W': 2.0,
            'window_wwr': 0.35, 'window_U_W_m2K': 2.2, 'window_SHGC': 0.60,
        })
        xml_az90 = xml_base.replace(
            b'</Location>',
            b'<CADModelAzimuth>90</CADModelAzimuth></Location>',
        )
        m_az = parse_multizone_gbxml(xml_az90, 'az90.xml')
        self.assertAlmostEqual(m_az['cad_model_azimuth_deg'], 90.0, places=3)

        def _run(raw_xml, opts):
            with tempfile.TemporaryDirectory() as td:
                tdir = Path(td)
                res = run_multizone_gbxml(
                    PACKAGE, tdir / 'rev', tdir / 'run',
                    {'raw_bytes': raw_xml, 'filename': 'az.xml', 'options': opts},
                    self.cfg, weather_path=DHAHRAN_EPW, weather_meta=self.weather_meta,
                )
                self.assertEqual(res['status'], 'workflow_completed', res.get('error'))
                return res['results']['annual_cooling_kWh']

        c_az90 = _run(xml_az90, {'hvac_system': 'ideal_loads', 'schedule_profile': 'saudi_classroom'})
        c_exp90 = _run(xml_base, {'hvac_system': 'ideal_loads', 'schedule_profile': 'saudi_classroom', 'north_axis_deg': 90.0})
        self.assertAlmostEqual(c_az90, c_exp90, delta=0.5)

    def test_g02_trapezoidal_window_30deg_manual_rotation_matches_north_axis_30(self):
        """G-02: 6-decimal IDF coordinates prevent vertex drops on oblique non-rectangular windows."""
        import math

        def _rot_pt(x, y, z, deg):
            # EnergyPlus Building North Axis rotates clockwise from +Y (i.e. -deg in standard CCW XY)
            rad = math.radians(-deg)
            c, s = math.cos(rad), math.sin(rad)
            return (x * c - y * s, x * s + y * c, z)

        def _poly_xml(pts):
            return '<PolyLoop>' + ''.join(
                f'<CartesianPoint><Coordinate>{x:.8f}</Coordinate><Coordinate>{y:.8f}</Coordinate><Coordinate>{z:.8f}</Coordinate></CartesianPoint>'
                for x, y, z in pts
            ) + '</PolyLoop>'

        def _build_trap_xml(rot_deg):
            r = lambda pts: [_rot_pt(x, y, z, rot_deg) for x, y, z in pts]
            # H-03: 12x8x3.5 m box with trapezoidal window on East wall (fails with 4-decimal rounding at 30 deg!)
            floor_p = r([(0, 0, 0), (0, 8, 0), (12, 8, 0), (12, 0, 0)])
            roof_p = r([(0, 0, 3.5), (12, 0, 3.5), (12, 8, 3.5), (0, 8, 3.5)])
            south_p = r([(0, 0, 0), (12, 0, 0), (12, 0, 3.5), (0, 0, 3.5)])
            north_p = r([(12, 8, 0), (0, 8, 0), (0, 8, 3.5), (12, 8, 3.5)])
            east_p = r([(12, 0, 0), (12, 8, 0), (12, 8, 3.5), (12, 0, 3.5)])
            west_p = r([(0, 8, 0), (0, 0, 0), (0, 0, 3.5), (0, 8, 3.5)])
            win_p = r([(12, 2, 1), (12, 6, 1), (12, 5.5, 2.5), (12, 2.5, 2.5)])
            return f"""<?xml version="1.0" encoding="UTF-8"?>
<gbXML xmlns="http://www.gbxml.org/schema" temperatureUnit="C" lengthUnit="Meters" areaUnit="SquareMeters" volumeUnit="CubicMeters" version="6.01">
  <Campus id="c1">
    <Location><Name>Dhahran</Name><Latitude>26.27</Latitude><Longitude>50.15</Longitude></Location>
    <Building id="b1" buildingType="Office">
      <Name>TrapTest</Name>
      <BuildingStorey id="st1"><Name>L1</Name><Level>0</Level></BuildingStorey>
      <Space id="sp1" buildingStoreyIdRef="st1"><Name>Room1</Name><Area>96</Area><Volume>336</Volume></Space>
    </Building>
    <Surface id="s_fl" surfaceType="SlabOnGrade"><AdjacentSpaceId spaceIdRef="sp1"/><PlanarGeometry>{_poly_xml(floor_p)}</PlanarGeometry></Surface>
    <Surface id="s_rf" surfaceType="Roof"><AdjacentSpaceId spaceIdRef="sp1"/><PlanarGeometry>{_poly_xml(roof_p)}</PlanarGeometry></Surface>
    <Surface id="s_s" surfaceType="ExteriorWall"><AdjacentSpaceId spaceIdRef="sp1"/><PlanarGeometry>{_poly_xml(south_p)}</PlanarGeometry></Surface>
    <Surface id="s_n" surfaceType="ExteriorWall"><AdjacentSpaceId spaceIdRef="sp1"/><PlanarGeometry>{_poly_xml(north_p)}</PlanarGeometry></Surface>
    <Surface id="s_e" surfaceType="ExteriorWall"><AdjacentSpaceId spaceIdRef="sp1"/><PlanarGeometry>{_poly_xml(east_p)}</PlanarGeometry>
      <Opening id="w_trap" openingType="FixedWindow" windowTypeIdRef="wt1"><PlanarGeometry>{_poly_xml(win_p)}</PlanarGeometry></Opening>
    </Surface>
    <Surface id="s_w" surfaceType="ExteriorWall"><AdjacentSpaceId spaceIdRef="sp1"/><PlanarGeometry>{_poly_xml(west_p)}</PlanarGeometry></Surface>
  </Campus>
  <WindowType id="wt1"><Name>TestGlaze</Name><U-value unit="WPerSquareMeterK">2.2</U-value><SolarHeatGainCoeff>0.60</SolarHeatGainCoeff></WindowType>
</gbXML>""".encode('utf-8')

        def _run_trap(xml_b, north_deg):
            with tempfile.TemporaryDirectory() as td:
                tdir = Path(td)
                res = run_multizone_gbxml(
                    PACKAGE, tdir / 'rev', tdir / 'run',
                    {'raw_bytes': xml_b, 'filename': 'trap.xml',
                     'options': {'hvac_system': 'ideal_loads', 'north_axis_deg': north_deg, 'schedule_profile': 'saudi_classroom'}},
                    self.cfg, weather_path=DHAHRAN_EPW, weather_meta=self.weather_meta,
                )
                self.assertEqual(res['status'], 'workflow_completed', res.get('error'))
                return (
                    res['results']['annual_breakdown']['totals_GJ']['window_solar_GJ'],
                    res['results']['annual_cooling_kWh'],
                )

        sol_na, cool_na = _run_trap(_build_trap_xml(0.0), 30.0)
        sol_rot, cool_rot = _run_trap(_build_trap_xml(30.0), 0.0)
        self.assertLess(abs(sol_rot - sol_na) / max(0.1, sol_na), 0.005,
                        f'G-02 failed: rotated 30° solar ({sol_rot:.3f} GJ) != North Axis 30° ({sol_na:.3f} GJ)')
        self.assertLess(abs(cool_rot - cool_na) / max(1.0, cool_na), 0.005,
                        f'G-02 failed: rotated 30° cooling ({cool_rot:.1f} kWh) != North Axis 30° ({cool_na:.1f} kWh)')


if __name__ == '__main__':
    unittest.main()
