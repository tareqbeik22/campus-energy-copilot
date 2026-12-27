"""Live EnergyPlus 24.1.0 accuracy tests against ASHRAE 140-2020 Addendum b.

Validates Multi-Zone gbXML translation (N-01, N-02, N-04 MZ, N-11, N-13) using
the official Denver weather file 725650TYCST.epw (NREL BESTEST-GSR, BSD-style
license in data/weather/725650TYCST.LICENSE.md) and exact acceptance limits
from data/ashrae140_addendum_b_limits.csv (Tables A3-1 to A3-4).

Zero BESTEST-specific logic is allowed in product code, and limits must never
be widened.
"""

import csv
import io
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

from ashrae140_benchmark import (
    ASHRAE140_BOUNDS,
    EXPECTED_725650_SHA256,
    _in_range,
    find_bestest_weather,
    generate_ashrae140_idf,
    run_ashrae140_benchmark,
)
from chapter2_lab import ENVELOPE_PRESET_LIBRARY, generate_lab_idf
from hvac_lab import _base_building_idf, validate_hvac_spec
from multizone_gbxml import (
    generate_multizone_idf,
    parse_multizone_gbxml,
    validate_multizone_options,
)
from resource_guard import error_counts, run_monitored
from runtime_resources import energyplus_paths, platform_resources
from serve_calibration import Session
from weather_epw import parse_epw_bytes

EPW_PATH = ROOT / 'data' / 'weather' / '725650TYCST.epw'
LIMITS_CSV = ROOT / 'data' / 'ashrae140_addendum_b_limits.csv'
CONFIG_PATH = ROOT / 'data' / 'settings.json'


def _load_limits():
    out = {}
    with LIMITS_CSV.open('r', encoding='utf-8-sig', newline='') as fh:
        for row in csv.DictReader(fh):
            key = (row['group'].strip(), row['test'].strip(), row['load'].strip())
            out[key] = (
                float(row['limit_min_MWh']),
                float(row['limit_max_MWh']),
                float(row['published_MWh']),
            )
    return out


def _poly(pts):
    coords = ''.join(
        f'<CartesianPoint><Coordinate>{x:.4f}</Coordinate>'
        f'<Coordinate>{y:.4f}</Coordinate>'
        f'<Coordinate>{z:.4f}</Coordinate></CartesianPoint>'
        for x, y, z in pts
    )
    return f'<PlanarGeometry><PolyLoop>{coords}</PolyLoop></PlanarGeometry>'


def _build_ashrae140_gbxml(
    heavy=False,
    ew_windows=False,
    overhang_south=False,
    ew_shading=False,
    wall_name='Ext_Wall',
    roof_name='Ext_Roof',
    floor_name='Ext_Floor',
    detailed_glazing=True,
    ground_temp_floor_bc=False,
):
    """Build a standard gbXML model of the 8x6x2.7 m single-zone shoebox."""
    if heavy:
        wall_layers = (
            ('m_ws', 'Wood_Siding', 0.009, 0.14, 530.0, 900.0, 'Rough', 0.6),
            ('m_fm', 'Foam_Ins', 0.0615, 0.04, 10.0, 1400.0, 'Rough', 0.6),
            ('m_cb', 'Concrete_Block', 0.10, 0.51, 1400.0, 1000.0, 'Rough', 0.6),
        )
        floor_layers = (
            ('m_r25', 'R25_Ins', None, None, None, None, 'Rough', 0.6, 25.175),
            ('m_cs', 'Concrete_Slab', 0.08, 1.13, 1400.0, 1000.0, 'Rough', 0.6),
        )
    else:
        wall_layers = (
            ('m_ws', 'Wood_Siding', 0.009, 0.14, 530.0, 900.0, 'Rough', 0.6),
            ('m_fg1', 'Fiberglass_1', 0.066, 0.04, 12.0, 840.0, 'Rough', 0.6),
            ('m_pb1', 'Plasterboard_1', 0.012, 0.16, 950.0, 840.0, 'Rough', 0.6),
        )
        floor_layers = (
            ('m_r25', 'R25_Ins', None, None, None, None, 'Rough', 0.6, 25.075),
            ('m_tf', 'Timber_Floor', 0.025, 0.14, 650.0, 1200.0, 'Rough', 0.6),
        )
    roof_layers = (
        ('m_rd', 'Roof_Deck', 0.019, 0.14, 530.0, 900.0, 'Rough', 0.6),
        ('m_fg2', 'Fiberglass_2', 0.1118, 0.04, 12.0, 840.0, 'Rough', 0.6),
        ('m_pb2', 'Plasterboard_2', 0.01, 0.16, 950.0, 840.0, 'Rough', 0.6),
    )

    mats_seen = {}
    layer_xml = []
    con_xml = []

    def emit_con(cid, cname, specs):
        mat_refs = []
        for s in specs:
            if len(s) == 9:
                mid, mname, _t, _k, _d, _cp, rough, sabs, rval = s
                if mid not in mats_seen:
                    mats_seen[mid] = (
                        f'<Material id="{mid}"><Name>{mname}</Name>'
                        f'<Roughness value="{rough}"/>'
                        f'<R-value unit="SquareMeterKPerW">{rval}</R-value>'
                        f'<Absorptance type="ExtIR">0.9</Absorptance>'
                        f'<Absorptance type="ExtSolar">{sabs}</Absorptance>'
                        f'<Absorptance type="ExtVisible">{sabs}</Absorptance>'
                        f'</Material>'
                    )
            else:
                mid, mname, t, k, d, cp, rough, sabs = s
                if mid not in mats_seen:
                    mats_seen[mid] = (
                        f'<Material id="{mid}"><Name>{mname}</Name>'
                        f'<Roughness value="{rough}"/>'
                        f'<Thickness unit="Meters">{t}</Thickness>'
                        f'<Conductivity unit="WPerMeterK">{k}</Conductivity>'
                        f'<Density unit="KgPerCubicM">{d}</Density>'
                        f'<SpecificHeat unit="JPerKgK">{cp}</SpecificHeat>'
                        f'<Absorptance type="ExtIR">0.9</Absorptance>'
                        f'<Absorptance type="ExtSolar">{sabs}</Absorptance>'
                        f'<Absorptance type="ExtVisible">{sabs}</Absorptance>'
                        f'</Material>'
                    )
            mat_refs.append(f'<MaterialId materialIdRef="{mid}"/>')
        lid = f'lay_{cid}'
        layer_xml.append(f'<Layer id="{lid}">{"".join(mat_refs)}</Layer>')
        con_xml.append(
            f'<Construction id="{cid}"><Name>{cname}</Name>'
            f'<LayerId layerIdRef="{lid}"/></Construction>'
        )

    emit_con('c_wall', wall_name, wall_layers)
    emit_con('c_roof', roof_name, roof_layers)
    emit_con('c_floor', floor_name, floor_layers)

    if detailed_glazing:
        wt_xml = (
            '<WindowType id="wt1"><Name>DoublePane_Clear</Name>'
            '<U-value unit="WPerSquareMeterK">3.0</U-value>'
            '<SolarHeatGainCoeff solarIncidentAngle="0">0.789</SolarHeatGainCoeff>'
            '<Glaze id="gl1" surfaceType="Glaze">'
            '<Thickness unit="Meters">0.003048</Thickness>'
            '<Conductivity unit="WPerMeterK">1.0</Conductivity>'
            '<SolarTransmittance>0.834</SolarTransmittance>'
            '<SolarReflectance side="Front">0.075</SolarReflectance>'
            '<SolarReflectance side="Back">0.075</SolarReflectance>'
            '<VisibleTransmittance>0.91325</VisibleTransmittance>'
            '<VisibleReflectance side="Front">0.082</VisibleReflectance>'
            '<VisibleReflectance side="Back">0.082</VisibleReflectance>'
            '<Transmittance type="Infrared">0.0</Transmittance>'
            '<Emittance type="ExtIR" side="Front">0.84</Emittance>'
            '<Emittance type="ExtIR" side="Back">0.84</Emittance>'
            '</Glaze>'
            '<Gap id="gp1" gas="Air"><Thickness unit="Meters">0.012</Thickness></Gap>'
            '<Glaze id="gl2" surfaceType="Glaze">'
            '<Thickness unit="Meters">0.003048</Thickness>'
            '<Conductivity unit="WPerMeterK">1.0</Conductivity>'
            '<SolarTransmittance>0.834</SolarTransmittance>'
            '<SolarReflectance side="Front">0.075</SolarReflectance>'
            '<SolarReflectance side="Back">0.075</SolarReflectance>'
            '<VisibleTransmittance>0.91325</VisibleTransmittance>'
            '<VisibleReflectance side="Front">0.082</VisibleReflectance>'
            '<VisibleReflectance side="Back">0.082</VisibleReflectance>'
            '<Transmittance type="Infrared">0.0</Transmittance>'
            '<Emittance type="ExtIR" side="Front">0.84</Emittance>'
            '<Emittance type="ExtIR" side="Back">0.84</Emittance>'
            '</Glaze>'
            '</WindowType>'
        )
    else:
        wt_xml = (
            '<WindowType id="wt1"><Name>Simple_Double</Name>'
            '<U-value unit="WPerSquareMeterK">3.0</U-value>'
            '<SolarHeatGainCoeff solarIncidentAngle="0">0.789</SolarHeatGainCoeff>'
            '</WindowType>'
        )

    # Openings
    south_openings = ''
    east_openings = ''
    west_openings = ''
    if ew_windows:
        east_openings = (
            f'<Opening id="w_e" openingType="FixedWindow" windowTypeIdRef="wt1">'
            f'{_poly([(8, 1.5, 2.2), (8, 1.5, 0.2), (8, 4.5, 0.2), (8, 4.5, 2.2)])}</Opening>'
        )
        west_openings = (
            f'<Opening id="w_w" openingType="FixedWindow" windowTypeIdRef="wt1">'
            f'{_poly([(0, 4.5, 2.2), (0, 4.5, 0.2), (0, 1.5, 0.2), (0, 1.5, 2.2)])}</Opening>'
        )
    else:
        south_openings = (
            f'<Opening id="w1" openingType="FixedWindow" windowTypeIdRef="wt1">'
            f'{_poly([(0.5, 0, 2.2), (0.5, 0, 0.2), (3.5, 0, 0.2), (3.5, 0, 2.2)])}</Opening>'
            f'<Opening id="w2" openingType="FixedWindow" windowTypeIdRef="wt1">'
            f'{_poly([(4.5, 0, 2.2), (4.5, 0, 0.2), (7.5, 0, 0.2), (7.5, 0, 2.2)])}</Opening>'
        )

    shades_xml = []
    if overhang_south:
        # Case 610/910: full-width 8 m south overhang projecting 1.0 m at z=2.7 m (0.5 m above window top)
        shades_xml.append(
            f'<Surface id="sh_s_oh" surfaceType="Shade">'
            f'{_poly([(0, 0, 2.7), (0, -1.0, 2.7), (8, -1.0, 2.7), (8, 0, 2.7)])}</Surface>'
        )
    if ew_shading:
        # Case 630/930: horizontal overhang (z=2.7, depth 1.0) + vertical fins (y=1.5 & 4.5, z=0.2..2.7, depth 1.0)
        shades_xml.append(
            f'<Surface id="sh_e_oh" surfaceType="Shade">'
            f'{_poly([(8, 1.5, 2.7), (9.0, 1.5, 2.7), (9.0, 4.5, 2.7), (8, 4.5, 2.7)])}</Surface>'
            f'<Surface id="sh_e_f1" surfaceType="Shade">'
            f'{_poly([(8, 1.5, 2.7), (8, 1.5, 0.2), (9.0, 1.5, 0.2), (9.0, 1.5, 2.7)])}</Surface>'
            f'<Surface id="sh_e_f2" surfaceType="Shade">'
            f'{_poly([(8, 4.5, 2.7), (8, 4.5, 0.2), (9.0, 4.5, 0.2), (9.0, 4.5, 2.7)])}</Surface>'
            f'<Surface id="sh_w_oh" surfaceType="Shade">'
            f'{_poly([(0, 4.5, 2.7), (-1.0, 4.5, 2.7), (-1.0, 1.5, 2.7), (0, 1.5, 2.7)])}</Surface>'
            f'<Surface id="sh_w_f1" surfaceType="Shade">'
            f'{_poly([(0, 4.5, 2.7), (0, 4.5, 0.2), (-1.0, 4.5, 0.2), (-1.0, 4.5, 2.7)])}</Surface>'
            f'<Surface id="sh_w_f2" surfaceType="Shade">'
            f'{_poly([(0, 1.5, 2.7), (0, 1.5, 0.2), (-1.0, 1.5, 0.2), (-1.0, 1.5, 2.7)])}</Surface>'
        )

    floor_stype = 'SlabOnGrade' if ground_temp_floor_bc else 'ExteriorFloor'

    xml = f'''<?xml version="1.0" encoding="UTF-8"?>
<gbXML lengthUnit="Meters" areaUnit="SquareMeters" volumeUnit="CubicMeters">
  <Campus id="c1">
    <Location><Name>Denver</Name><Latitude>39.83</Latitude><Longitude>-104.65</Longitude></Location>
    <Building id="b1" buildingType="Office">
      <Name>BESTEST</Name>
      <Space id="sp1">
        <Name>Zone</Name>
        <Area>48.0</Area>
        <Volume>129.6</Volume>
        <LightPowerPerArea unit="WPerSquareMeter">0.0</LightPowerPerArea>
        <EquipPowerPerArea unit="WPerSquareMeter">4.166667</EquipPowerPerArea>
        <PeopleNumber>0.0</PeopleNumber>
      </Space>
    </Building>
    <Surface id="s_south" surfaceType="ExteriorWall" constructionIdRef="c_wall">
      <AdjacentSpaceId spaceIdRef="sp1"/>
      {_poly([(0, 0, 2.7), (0, 0, 0), (8, 0, 0), (8, 0, 2.7)])}
      {south_openings}
    </Surface>
    <Surface id="s_east" surfaceType="ExteriorWall" constructionIdRef="c_wall">
      <AdjacentSpaceId spaceIdRef="sp1"/>
      {_poly([(8, 0, 2.7), (8, 0, 0), (8, 6, 0), (8, 6, 2.7)])}
      {east_openings}
    </Surface>
    <Surface id="s_north" surfaceType="ExteriorWall" constructionIdRef="c_wall">
      <AdjacentSpaceId spaceIdRef="sp1"/>
      {_poly([(8, 6, 2.7), (8, 6, 0), (0, 6, 0), (0, 6, 2.7)])}
    </Surface>
    <Surface id="s_west" surfaceType="ExteriorWall" constructionIdRef="c_wall">
      <AdjacentSpaceId spaceIdRef="sp1"/>
      {_poly([(0, 6, 2.7), (0, 6, 0), (0, 0, 0), (0, 0, 2.7)])}
      {west_openings}
    </Surface>
    <Surface id="s_roof" surfaceType="Roof" constructionIdRef="c_roof">
      <AdjacentSpaceId spaceIdRef="sp1"/>
      {_poly([(0, 0, 2.7), (8, 0, 2.7), (8, 6, 2.7), (0, 6, 2.7)])}
    </Surface>
    <Surface id="s_floor" surfaceType="{floor_stype}" constructionIdRef="c_floor">
      <AdjacentSpaceId spaceIdRef="sp1"/>
      {_poly([(0, 6, 0), (8, 6, 0), (8, 0, 0), (0, 0, 0)])}
    </Surface>
    {"".join(shades_xml)}
  </Campus>
  {"".join(con_xml)}
  {"".join(layer_xml)}
  {"".join(mats_seen.values())}
  {wt_xml}
</gbXML>'''
    return xml.encode('utf-8')


def _run_idf_get_mwh(idf_text, epw_path):
    """Run EnergyPlus 24.1.0 and return (heating_MWh, cooling_MWh, counts)."""
    config = json.loads(CONFIG_PATH.read_text(encoding='utf-8')) if CONFIG_PATH.is_file() else {}
    exe, idd = energyplus_paths(config)
    with tempfile.TemporaryDirectory(prefix='cec_a140_') as tmp:
        d = Path(tmp)
        idf_p = d / 'in.idf'
        idf_p.write_text(idf_text, encoding='utf-8')
        out = d / 'out'
        diag = d / 'diag'
        out.mkdir()
        diag.mkdir()
        run_monitored([
            str(exe), '-d', str(out), '-w', str(epw_path),
            '-i', str(idd), '-x', str(idf_p),
        ], out, out, diag, config, platform_resources())
        err_text = (out / 'eplusout.err').read_text(encoding='utf-8', errors='replace')
        counts = error_counts(err_text)
        conn = sqlite3.connect(str(out / 'eplusout.sql'))
        try:
            def _sum_var(vname):
                cur = conn.execute(
                    'SELECT SUM(r.Value) FROM ReportData r '
                    'JOIN ReportDataDictionary d ON r.ReportDataDictionaryIndex = d.ReportDataDictionaryIndex '
                    'WHERE d.Name = ?',
                    (vname,),
                )
                val = cur.fetchone()[0]
                return (float(val) if val is not None else 0.0) / 3.6e9  # J -> MWh

            heat = _sum_var('Zone Ideal Loads Zone Sensible Heating Energy')
            cool = _sum_var('Zone Ideal Loads Zone Sensible Cooling Energy')
        finally:
            conn.close()
        return heat, cool, counts


class Ashrae140AccuracyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert EPW_PATH.is_file(), f'Missing official ASHRAE 140 weather file: {EPW_PATH}'
        cls.weather_meta = parse_epw_bytes(EPW_PATH.read_bytes(), EPW_PATH.name)
        cls.limits = _load_limits()

    def _run_mz_case(self, case_name, **gbxml_kwargs):
        raw = _build_ashrae140_gbxml(**gbxml_kwargs)
        model = parse_multizone_gbxml(raw, f'{case_name}.xml')
        opts_payload = {
            'schedule_profile': 'always_on',
            'hvac_system': 'ideal_loads',
            'heating_setpoint_C': 20.0,
            'cooling_setpoint_C': 27.0,
            'infiltration_ach': 0.5,
            'timesteps_per_hour': 4,
            'terrain': 'Country',
            'solar_distribution': 'FullInteriorAndExterior',
            'equipment_radiant_fraction': 0.6,
            'ground_temperatures_C': [10.0] * 12,
        }
        opts = validate_multizone_options(opts_payload, model)
        idf = generate_multizone_idf(model, opts, self.weather_meta)
        heat, cool, counts = _run_idf_get_mwh(idf, EPW_PATH)
        self.assertEqual(counts.get('Fatal', counts.get('fatal', 0)), 0, f'{case_name} fatal={counts}')
        return heat, cool, idf, model

    def test_n01_construction_name_invariance(self):
        """N-01: Changing construction names must NOT change thermal mass or EP results."""
        h1, c1, idf1, _ = self._run_mz_case(
            'n01_named', wall_name='Ext_Wall', roof_name='Ext_Roof', floor_name='Ext_Floor',
        )
        h2, c2, idf2, _ = self._run_mz_case(
            'n01_generic', wall_name='Generic_1', roof_name='Generic_2', floor_name='Generic_3',
        )
        self.assertAlmostEqual(h1, h2, places=3, msg=f'Heating changed by name: {h1} vs {h2}')
        self.assertAlmostEqual(c1, c2, places=3, msg=f'Cooling changed by name: {c1} vs {c2}')
        self.assertNotIn('Concrete_75mm, Con_Generic_2', idf2)
        self.assertNotIn('Concrete_75mm, Con_Ext_Roof', idf1)

    def test_n02_gbxml_layers_preserve_r_value_thermal_mass_and_coupled_reversal(self):
        """N-02: Preserve full R (>12), physical Material layers, and reversed coupled partition."""
        xml = f'''<?xml version="1.0" encoding="UTF-8"?>
<gbXML lengthUnit="Meters" areaUnit="SquareMeters" volumeUnit="CubicMeters">
  <Campus id="c1">
    <Location><Name>Denver</Name><Latitude>39.83</Latitude><Longitude>-104.65</Longitude></Location>
    <Building id="b1" buildingType="Office">
      <Name>TwoZoneMass</Name>
      <Space id="spA"><Name>ZoneA</Name><Area>24</Area><Volume>64.8</Volume></Space>
      <Space id="spB"><Name>ZoneB</Name><Area>24</Area><Volume>64.8</Volume></Space>
    </Building>
    <Surface id="a_s" surfaceType="ExteriorWall" constructionIdRef="c_wall"><AdjacentSpaceId spaceIdRef="spA"/>{_poly([(0,0,2.7),(0,0,0),(4,0,0),(4,0,2.7)])}</Surface>
    <Surface id="a_w" surfaceType="ExteriorWall" constructionIdRef="c_wall"><AdjacentSpaceId spaceIdRef="spA"/>{_poly([(0,6,2.7),(0,6,0),(0,0,0),(0,0,2.7)])}</Surface>
    <Surface id="a_n" surfaceType="ExteriorWall" constructionIdRef="c_wall"><AdjacentSpaceId spaceIdRef="spA"/>{_poly([(4,6,2.7),(4,6,0),(0,6,0),(0,6,2.7)])}</Surface>
    <Surface id="a_r" surfaceType="Roof" constructionIdRef="c_wall"><AdjacentSpaceId spaceIdRef="spA"/>{_poly([(0,0,2.7),(4,0,2.7),(4,6,2.7),(0,6,2.7)])}</Surface>
    <Surface id="a_f" surfaceType="ExteriorFloor" constructionIdRef="c_floor"><AdjacentSpaceId spaceIdRef="spA"/>{_poly([(0,6,0),(4,6,0),(4,0,0),(0,0,0)])}</Surface>
    <Surface id="b_s" surfaceType="ExteriorWall" constructionIdRef="c_wall"><AdjacentSpaceId spaceIdRef="spB"/>{_poly([(4,0,2.7),(4,0,0),(8,0,0),(8,0,2.7)])}</Surface>
    <Surface id="b_e" surfaceType="ExteriorWall" constructionIdRef="c_wall"><AdjacentSpaceId spaceIdRef="spB"/>{_poly([(8,0,2.7),(8,0,0),(8,6,0),(8,6,2.7)])}</Surface>
    <Surface id="b_n" surfaceType="ExteriorWall" constructionIdRef="c_wall"><AdjacentSpaceId spaceIdRef="spB"/>{_poly([(8,6,2.7),(8,6,0),(4,6,0),(4,6,2.7)])}</Surface>
    <Surface id="b_r" surfaceType="Roof" constructionIdRef="c_wall"><AdjacentSpaceId spaceIdRef="spB"/>{_poly([(4,0,2.7),(8,0,2.7),(8,6,2.7),(4,6,2.7)])}</Surface>
    <Surface id="b_f" surfaceType="ExteriorFloor" constructionIdRef="c_floor"><AdjacentSpaceId spaceIdRef="spB"/>{_poly([(4,6,0),(8,6,0),(8,0,0),(4,0,0)])}</Surface>
    <Surface id="part_ab" surfaceType="InteriorWall" constructionIdRef="c_asym">
      <AdjacentSpaceId spaceIdRef="spA"/>
      <AdjacentSpaceId spaceIdRef="spB"/>
      {_poly([(4,0,2.7),(4,0,0),(4,6,0),(4,6,2.7)])}
    </Surface>
  </Campus>
  <Construction id="c_wall"><Name>LightWall</Name><LayerId layerIdRef="l_wall"/></Construction>
  <Construction id="c_floor"><Name>DeepInsFloor</Name><LayerId layerIdRef="l_floor"/></Construction>
  <Construction id="c_asym"><Name>AsymPartition</Name><LayerId layerIdRef="l_asym"/></Construction>
  <Layer id="l_wall"><MaterialId materialIdRef="m_pb"/></Layer>
  <Layer id="l_floor"><MaterialId materialIdRef="m_r25"/><MaterialId materialIdRef="m_tf"/></Layer>
  <Layer id="l_asym"><MaterialId materialIdRef="m_conc"/><MaterialId materialIdRef="m_pb"/></Layer>
  <Material id="m_pb"><Name>Plaster</Name><Thickness unit="Meters">0.012</Thickness><Conductivity unit="WPerMeterK">0.16</Conductivity><Density unit="KgPerCubicM">950</Density><SpecificHeat unit="JPerKgK">840</SpecificHeat></Material>
  <Material id="m_conc"><Name>Conc100</Name><Thickness unit="Meters">0.10</Thickness><Conductivity unit="WPerMeterK">1.4</Conductivity><Density unit="KgPerCubicM">2240</Density><SpecificHeat unit="JPerKgK">900</SpecificHeat></Material>
  <Material id="m_tf"><Name>Timber</Name><Thickness unit="Meters">0.025</Thickness><Conductivity unit="WPerMeterK">0.14</Conductivity><Density unit="KgPerCubicM">650</Density><SpecificHeat unit="JPerKgK">1200</SpecificHeat></Material>
  <Material id="m_r25"><Name>R25_NoMass</Name><R-value unit="SquareMeterKPerW">25.075</R-value></Material>
</gbXML>'''.encode('utf-8')
        model = parse_multizone_gbxml(xml, 'twozone_mass.xml')
        # Total floor R must not be clamped to 12.0!
        self.assertGreater(model['constructions']['c_floor']['r_value'], 25.0)
        opts = validate_multizone_options({'schedule_profile': 'always_on', 'timesteps_per_hour': 4}, model)
        idf = generate_multizone_idf(model, opts, self.weather_meta)
        # Physical Material emitted for layers with density & specific heat
        self.assertIn('950', idf)
        self.assertIn('2240', idf)
        # NoMass emitted ONLY for R25_NoMass (no density)
        self.assertIn('25.07500', idf)
        # Reversed construction emitted for coupled asymmetric interior wall
        self.assertIn('_Rev,', idf)
        _, _, counts = _run_idf_get_mwh(idf, EPW_PATH)
        self.assertEqual(counts.get('Fatal', counts.get('fatal', 0)), 0, f'Fatal errors: {counts}')
        self.assertEqual(counts.get('Severe', counts.get('severe', 0)), 0, f'Severe errors (e.g. reversal mismatch): {counts}')

    def test_n13_multizone_ashrae140_addendum_b_live(self):
        """N-13: Live Multi-Zone runs of ASHRAE 140 cases must fall inside official Addendum b limits."""
        cases = {
            '600': dict(heavy=False, ew_windows=False, overhang_south=False, ew_shading=False),
            '610': dict(heavy=False, ew_windows=False, overhang_south=True, ew_shading=False),
            '620': dict(heavy=False, ew_windows=True, overhang_south=False, ew_shading=False),
            '630': dict(heavy=False, ew_windows=True, overhang_south=False, ew_shading=True),
            '900': dict(heavy=True, ew_windows=False, overhang_south=False, ew_shading=False),
            '910': dict(heavy=True, ew_windows=False, overhang_south=True, ew_shading=False),
            '920': dict(heavy=True, ew_windows=True, overhang_south=False, ew_shading=False),
            '930': dict(heavy=True, ew_windows=True, overhang_south=False, ew_shading=True),
        }
        results = {}
        for cid, kw in cases.items():
            h, c, _, _ = self._run_mz_case(f'mz_{cid}', **kw)
            results[cid] = (h, c)

        checks = [
            ('low mass', '600', 'heating', results['600'][0]),
            ('low mass', '600', 'cooling', results['600'][1]),
            ('low mass', '610-600', 'heating', results['610'][0] - results['600'][0]),
            ('low mass', '610-600', 'cooling', results['610'][1] - results['600'][1]),
            ('low mass', '620-600', 'heating', results['620'][0] - results['600'][0]),
            ('low mass', '620-600', 'cooling', results['620'][1] - results['600'][1]),
            ('low mass', '630-620', 'heating', results['630'][0] - results['620'][0]),
            ('low mass', '630-620', 'cooling', results['630'][1] - results['620'][1]),
            ('high mass', '900', 'heating', results['900'][0]),
            ('high mass', '900', 'cooling', results['900'][1]),
            ('high mass', '900-910', 'heating', results['900'][0] - results['910'][0]),
            ('high mass', '900-910', 'cooling', results['900'][1] - results['910'][1]),
            ('high mass', '920-900', 'heating', results['920'][0] - results['900'][0]),
            ('high mass', '920-900', 'cooling', results['920'][1] - results['900'][1]),
            ('high mass', '930-920', 'heating', results['930'][0] - results['920'][0]),
            ('high mass', '930-920', 'cooling', results['930'][1] - results['920'][1]),
        ]

        failures = []
        report_lines = []
        for grp, test_id, load, val in checks:
            lo, hi, pub = self.limits[(grp, test_id, load)]
            ok = lo <= val <= hi
            status = 'PASS' if ok else 'FAIL'
            report_lines.append(
                f'  [{status}] {grp} {test_id} {load}: {val:.3f} MWh '
                f'(limits [{lo:.2f}, {hi:.2f}], published {pub:.3f})'
            )
            if not ok:
                failures.append(report_lines[-1])
        print('\n' + '\n'.join(report_lines))
        self.assertEqual(
            failures, [],
            'Multi-Zone failed ASHRAE 140-2020 Addendum b checks:\n' + '\n'.join(failures),
        )

    def test_n03_n04_n05_n12_chapter2_ashrae140_addendum_b_live(self):
        """N-03/04/05/12: Live Chapter 2 Lab runs of ASHRAE 140 600/610/620/900/910/920 inside Addendum b limits."""
        glazing_dp = [
            {
                'kind': 'glaze', 'thickness_m': 0.003048, 'conductivity_w_mk': 1.0,
                'solar_trans': 0.834, 'solar_refl_f': 0.075, 'solar_refl_b': 0.075,
                'vis_trans': 0.91325, 'vis_refl_f': 0.082, 'vis_refl_b': 0.082,
                'ir_trans': 0.0, 'ir_emis_f': 0.84, 'ir_emis_b': 0.84,
            },
            {'kind': 'gap', 'gas_type': 'Air', 'thickness_m': 0.012},
            {
                'kind': 'glaze', 'thickness_m': 0.003048, 'conductivity_w_mk': 1.0,
                'solar_trans': 0.834, 'solar_refl_f': 0.075, 'solar_refl_b': 0.075,
                'vis_trans': 0.91325, 'vis_refl_f': 0.082, 'vis_refl_b': 0.082,
                'ir_trans': 0.0, 'ir_emis_f': 0.84, 'ir_emis_b': 0.84,
            },
        ]

        def run_ch2(heavy=False, ew=False, overhang=False):
            preset_key = 'concrete_block_heavy' if heavy else 'wood_frame_light'
            lib = ENVELOPE_PRESET_LIBRARY[preset_key]
            floor_r = 25.175 if heavy else 25.075
            floor_layers = [
                {'name': 'Floor_Ins_R25', 'r_value': floor_r, 'roughness': 'Rough', 'solar_abs': 0.60},
                dict(lib['floor'][1]),
            ]
            payload = {
                'preset': 'custom',
                'envelope_type': 'custom',
                'custom_constructions': {
                    'wall': [dict(m) for m in lib['wall']],
                    'roof': [dict(m) for m in lib['roof']],
                    'floor': floor_layers,
                },
                'glazing_layers': glazing_dp,
                'internal_gain_radiant_fraction': 0.6,
                'schedule_profile': 'always_on',
                'length_m': 8.0,
                'width_m': 6.0,
                'height_m': 2.7,
                'window_width_m': 0.0 if ew else 6.0,
                'east_window_width_m': 3.0 if ew else 0.0,
                'west_window_width_m': 3.0 if ew else 0.0,
                'north_window_width_m': 0.0,
                'window_height_m': 2.0,
                'window_sill_m': 0.2,
                'infiltration_ach': 0.5,
                'internal_gain_W': 200.0,
                'lighting_W': 0.0,
                'heating_setpoint_C': 20.0,
                'cooling_setpoint_C': 27.0,
                'timesteps_per_hour': 4,
                'overhang_depth_m': 1.0 if overhang else 0.0,
                'overhang_height_above_m': 0.5 if overhang else 0.0,
                'overhang_left_ext_m': 1.0 if overhang else 0.0,
                'overhang_right_ext_m': 1.0 if overhang else 0.0,
            }
            idf, _ = generate_lab_idf(ROOT, payload, weather_meta=self.weather_meta)
            h, c, counts = _run_idf_get_mwh(idf, EPW_PATH)
            self.assertEqual(counts.get('Fatal', counts.get('fatal', 0)), 0, f'Fatal={counts}')
            return h, c

        results = {
            '600': run_ch2(heavy=False, ew=False, overhang=False),
            '610': run_ch2(heavy=False, ew=False, overhang=True),
            '620': run_ch2(heavy=False, ew=True, overhang=False),
            '900': run_ch2(heavy=True, ew=False, overhang=False),
            '910': run_ch2(heavy=True, ew=False, overhang=True),
            '920': run_ch2(heavy=True, ew=True, overhang=False),
        }
        checks = [
            ('low mass', '600', 'heating', results['600'][0]),
            ('low mass', '600', 'cooling', results['600'][1]),
            ('low mass', '610-600', 'heating', results['610'][0] - results['600'][0]),
            ('low mass', '610-600', 'cooling', results['610'][1] - results['600'][1]),
            ('low mass', '620-600', 'heating', results['620'][0] - results['600'][0]),
            ('low mass', '620-600', 'cooling', results['620'][1] - results['600'][1]),
            ('high mass', '900', 'heating', results['900'][0]),
            ('high mass', '900', 'cooling', results['900'][1]),
            ('high mass', '900-910', 'heating', results['900'][0] - results['910'][0]),
            ('high mass', '900-910', 'cooling', results['900'][1] - results['910'][1]),
            ('high mass', '920-900', 'heating', results['920'][0] - results['900'][0]),
            ('high mass', '920-900', 'cooling', results['920'][1] - results['900'][1]),
        ]
        failures = []
        lines = []
        for grp, test_id, load, val in checks:
            lo, hi, pub = self.limits[(grp, test_id, load)]
            ok = lo <= val <= hi
            lines.append(
                f'  [{"PASS" if ok else "FAIL"}] CH2 {grp} {test_id} {load}: {val:.3f} MWh '
                f'(limits [{lo:.2f}, {hi:.2f}], published {pub:.3f})'
            )
            if not ok:
                failures.append(lines[-1])
        print('\n' + '\n'.join(lines))
        self.assertEqual(failures, [], 'Chapter 2 Lab failed ASHRAE 140 Addendum b:\n' + '\n'.join(failures))

    def test_n09_multistory_adiabatic_floors_live(self):
        """N-09 (A-05): 5-story building exposes only 1 roof and 1 floor; interior slabs are Adiabatic."""
        riyadh_epw = ROOT / 'data' / 'weather' / 'SAU_Riyadh_TMYx.epw'
        riyadh_meta = parse_epw_bytes(riyadh_epw.read_bytes(), riyadh_epw.name)
        base = {
            'preset': 'custom', 'envelope_type': 'custom',
            'length_m': 20.0, 'width_m': 12.0, 'height_m': 3.2,
            'window_width_m': 6.0, 'window_height_m': 1.5, 'window_sill_m': 0.9,
            'schedule_profile': 'always_on', 'timesteps_per_hour': 2,
        }
        idf1, _ = generate_lab_idf(ROOT, {**base, 'floors': 1}, weather_meta=riyadh_meta)
        idf5, _ = generate_lab_idf(ROOT, {**base, 'floors': 5}, weather_meta=riyadh_meta)
        self.assertIn('Adiabatic', idf5)
        self.assertIn('Outdoors', idf5)
        # Only Top Roof is exposed Outdoors (Ground Roof and Mid Roof are Ceiling/Adiabatic).
        import re as _re
        self.assertEqual(len(_re.findall(r'^\s*Roof\s*,\s*!-\s*Surface Type', idf5, _re.M)), 1)
        self.assertEqual(len(_re.findall(r'^\s*Ceiling\s*,\s*!-\s*Surface Type', idf5, _re.M)), 2)
        _, c1, cnt1 = _run_idf_get_mwh(idf1, riyadh_epw)
        _, c5, cnt5 = _run_idf_get_mwh(idf5, riyadh_epw)
        self.assertEqual(cnt1.get('Fatal', 0), 0)
        self.assertEqual(cnt5.get('Fatal', 0), 0)
        self.assertLess(
            c5, 5.0 * c1,
            f'5-floor cooling ({c5:.3f}) should be strictly less than 5x 1-floor ({5*c1:.3f}) due to adiabatic slabs.',
        )

    def test_n03_n04_n05_hvac_lab_layers_glazing_and_radiant(self):
        """N-03/04/05: hvac_lab emits custom multi-layer materials, detailed glazing, absorptance, and radiant fraction."""
        lib = ENVELOPE_PRESET_LIBRARY['wood_frame_light']
        spec = validate_hvac_spec({
            'envelope_type': 'custom',
            'custom_constructions': {
                'wall': [dict(m) for m in lib['wall']],
                'roof': [dict(m) for m in lib['roof']],
            },
            'glazing_layers': [
                {'kind': 'glaze', 'thickness_m': 0.003, 'solar_trans': 0.83, 'vis_trans': 0.91},
                {'kind': 'gap', 'gas_type': 'Argon', 'thickness_m': 0.012},
                {'kind': 'glaze', 'thickness_m': 0.003, 'solar_trans': 0.83, 'vis_trans': 0.91},
            ],
            'floor_solar_absorptance': 0.45,
            'internal_gain_radiant_fraction': 0.55,
            'window_width_m': 0.0,
            'east_window_width_m': 2.0,
        })
        idf = _base_building_idf(spec, do_sizing=False, weather_meta=self.weather_meta)
        self.assertIn('Wood_Siding', idf)
        self.assertIn('WindowMaterial:Glazing', idf)
        self.assertIn('Argon', idf)
        self.assertIn('0.450', idf)
        self.assertIn('0.550', idf)
        self.assertNotIn('South Window,', idf)
        self.assertIn('East Window,', idf)

    def test_n07_n08_n10_benchmark_limits_weather_and_glazing(self):
        """N-07/08/10: Official Addendum b bounds reject 2.027; missing 725650 fails; detailed glazing & ramp."""
        cfg = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        wp, wm = find_bestest_weather(ROOT, cfg)
        self.assertEqual(wp.name, '725650TYCST.epw')
        self.assertEqual(wm['sha256'], EXPECTED_725650_SHA256)
        with tempfile.TemporaryDirectory() as empty_pkg:
            with self.assertRaisesRegex(ValueError, '725650TYCST.epw'):
                find_bestest_weather(empty_pkg, cfg)

        self.assertEqual(ASHRAE140_BOUNDS['case900']['cooling_MWh'], (2.35, 2.60))
        self.assertFalse(_in_range(2.027, ASHRAE140_BOUNDS['case900']['cooling_MWh']))

        idf640 = generate_ashrae140_idf('case640', wm)
        self.assertIn('WindowMaterial:Glazing', idf640)
        self.assertIn('WindowMaterial:Gas', idf640)
        self.assertIn('Until: 07:30, 15.0,', idf640)
        self.assertIn('Relative;', idf640)

    def test_n06_l04_live_ashrae140_benchmark_and_repro_weather(self):
        """N-06 & L-04: Live benchmark tests actual student generators; repro bundle attaches 725650TYCST.epw."""
        cfg = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory(prefix='cec_bench_') as tmp:
            troot = Path(tmp)
            jrev, jrun = troot / 'rev', troot / 'run'
            jrev.mkdir()
            jrun.mkdir()
            summary = run_ashrae140_benchmark(ROOT, jrev, jrun, cfg)
            print('\n  [BENCH] overall_pass=', summary['overall_pass'],
                  'passed=', f"{summary['passed_checks']}/{summary['total_checks']}",
                  'generators=', summary['generator_summary'])
            self.assertEqual(summary['generator_summary']['annual_lab'], {'passed': 4, 'total': 4})
            self.assertEqual(summary['generator_summary']['multizone'], {'passed': 4, 'total': 4})
            self.assertEqual(summary['generator_summary']['reference_engine'], {'passed': 8, 'total': 8})
            self.assertTrue(summary['overall_pass'], f"Failed checks: {[c for c in summary['checks'] if not c['passed']]}")
            html_txt = (jrev / 'benchmark_report.html').read_text(encoding='utf-8')
            self.assertIn('Addendum b', html_txt)
            self.assertNotIn('معتمد من ASHRAE', html_txt)
            self.assertNotIn('ASHRAE Certified', html_txt)

            # L-04: Session active weather = Riyadh, but repro bundle for ashrae140 job MUST contain 725650TYCST.epw
            srev, srun = troot / 'srev', troot / 'srun'
            srev.mkdir()
            srun.mkdir()
            sess = Session(srev, srun, None, package=ROOT)
            sess.active_weather_id = 'sau_riyadh'
            job_dir = srev / 'jobs' / 'job_001'
            job_run_dir = srun / 'jobs' / 'job_001'
            job_dir.mkdir(parents=True)
            job_run_dir.mkdir(parents=True)
            (job_dir / 'summary.json').write_text(json.dumps(summary), encoding='utf-8')
            (job_run_dir / 'case600').mkdir(parents=True)
            shutil.copy2(jrun / 'case600' / 'case600.idf', job_run_dir / 'case600' / 'case600.idf')
            sess.jobs.append({'id': 'job_001', 'kind': 'ashrae140', 'status': 'workflow_completed'})
            zbytes, _ = sess.repro_bundle_bytes('job_001')
            with zipfile.ZipFile(io.BytesIO(zbytes), 'r') as zf:
                import hashlib as _hl
                self.assertIn('weather.epw', zf.namelist())
                epw_sha = _hl.sha256(zf.read('weather.epw')).hexdigest()
                self.assertEqual(epw_sha, EXPECTED_725650_SHA256)
                manifest = json.loads(zf.read('manifest.json').decode('utf-8'))
                self.assertEqual(manifest.get('files', {}).get('weather.epw'), EXPECTED_725650_SHA256)


if __name__ == '__main__':
    unittest.main()
