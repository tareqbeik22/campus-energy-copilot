"""FEAT-02 & H-01 verification tests: S01-S11 dev tests, platform model audit, and separate blind set."""

from pathlib import Path
import sys
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / 'python'))

from chapter2_lab import generate_lab_idf, run_chapter2_lab
from multizone_gbxml import generate_multizone_idf, parse_multizone_gbxml, validate_multizone_options
from project_report import generate_project_report
from runtime_resources import energyplus_paths
from silent_checks import (
    CLEAN_BANNER_AR,
    CLEAN_BANNER_EN,
    load_thresholds,
    run_silent_checks,
    run_silent_checks_for_job,
)
from weather_epw import parse_epw_bytes
from web_server import build_web_config
import tempfile


def _has_ep():
    try:
        exe, idd = energyplus_paths(build_web_config(PACKAGE))
        return exe.is_file() and idd.is_file()
    except Exception:
        return False

DHAHRAN_EPW = PACKAGE / 'data/weather/SAU_Dhahran_TMYx.epw'
DHAHRAN_META = parse_epw_bytes(DHAHRAN_EPW.read_bytes(), filename=DHAHRAN_EPW.name)

CLEAN_IDF = """Version,24.1;
Building,CleanBox,0.0,Suburbs,0.04,0.4,FullExterior,25,6;
GlobalGeometryRules,UpperLeftCorner,CounterClockWise,Relative;
RunPeriod,AnnualRun,1,1,2001,12,31,2001,Monday,No,No,No,Yes,Yes;
Site:Location,Dhahran,26.27,50.15,3.0,17.0;
Material,Concrete,Rough,0.2,1.4,2200,880,0.9,0.7,0.7;
Construction,ExtWall,Concrete;
WindowMaterial:SimpleGlazingSystem,GoodWin,2.2,0.35,0.65;
Construction,WinConst,GoodWin;
Zone,Room1,0,0,0,0,1,1,3.0,36.0;
BuildingSurface:Detailed,Floor1,Floor,ExtWall,Room1,,Ground,,NoSun,NoWind,0,4,0,0,0,0,4,0,3,4,0,3,0,0;
BuildingSurface:Detailed,Roof1,Roof,ExtWall,Room1,,Outdoors,,SunExposed,WindExposed,0,4,0,4,3,0,0,3,3,0,3,3,4,3;
BuildingSurface:Detailed,WallS,Wall,ExtWall,Room1,,Outdoors,,SunExposed,WindExposed,0,4,0,0,3,0,0,0,3,0,0,3,0,3;
BuildingSurface:Detailed,WallN,Wall,ExtWall,Room1,,Outdoors,,SunExposed,WindExposed,0,4,3,4,3,3,4,0,0,4,0,0,4,3;
BuildingSurface:Detailed,WallE,Wall,ExtWall,Room1,,Outdoors,,SunExposed,WindExposed,0,4,3,0,3,3,0,0,3,4,0,3,4,3;
BuildingSurface:Detailed,WallW,Wall,ExtWall,Room1,,Outdoors,,SunExposed,WindExposed,0,4,0,4,3,0,4,0,0,0,0,0,0,3;
FenestrationSurface:Detailed,WinS,Window,WinConst,WallS,,,,1,4,0.5,0,2.5,0.5,0,0.5,2.5,0,0.5,2.5,0,2.5;
ScheduleTypeLimits,Fraction,0,1,Continuous;
Schedule:Constant,AlwaysOn,Fraction,1.0;
ElectricEquipment,RoomEquip,Room1,AlwaysOn,EquipmentLevel,200,,,0.0,0.3,0.0;
Coil:Cooling:DX:SingleSpeed,CoolCoil,AlwaysOn,autosize,autosize,3.2,autosize,InN,OutN,C1,C2,C3,C4,C5;
"""

CLEAN_ERR = (
    'Program Version,EnergyPlus, Version 24.1.0-9d7789a3ac,\n'
    '   ************* EnergyPlus Completed Successfully-- 0 Warning; 0 Severe Errors;\n'
)

CLEAN_RESULTS = {
    'unmet_heating_hours': 0.0,
    'unmet_cooling_hours': 12.0,
    'window_solar_GJ': 18.5,
    'cooling_GJ': 42.0,
    'end_uses_GJ': {'cooling': 30.0, 'lighting': 8.0, 'equipment': 4.0},
    'total_energy_GJ': 42.0,
}


def _by_id(report):
    return {c['id']: c for c in report['checks']}


class SilentChecksDevTests(unittest.TestCase):
    def test_thresholds_file_has_sources_for_all_entries(self):
        th = load_thresholds()
        self.assertGreaterEqual(len(th), 15)
        for k, entry in th.items():
            self.assertIn('value', entry, k)
            self.assertTrue(entry.get('source_ar'), f'Missing source_ar for {k}')
            self.assertTrue(entry.get('source_en'), f'Missing source_en for {k}')

    def test_clean_model_shows_honest_disclaimer_never_model_correct(self):
        rep = run_silent_checks(
            CLEAN_IDF,
            err_text=CLEAN_ERR,
            weather_meta=DHAHRAN_META,
            results=CLEAN_RESULTS,
            claimed_annual=True,
        )
        self.assertEqual(rep['overall_status'], 'no_issue_found')
        self.assertEqual(rep['summary_ar'], CLEAN_BANNER_AR)
        self.assertEqual(rep['summary_en'], CLEAN_BANNER_EN)
        self.assertNotIn('النموذج صحيح', rep['summary_ar'])
        for c in rep['checks']:
            self.assertEqual(c['status'], 'no_issue_found', f"{c['id']}: {c['message_en']}")

    def test_s01_location_far_from_epw(self):
        idf_bad = CLEAN_IDF.replace('Site:Location,Dhahran,26.27,50.15,3.0,17.0;', 'Site:Location,Ottawa,45.32,-75.67,-5.0,114.0;')
        c_bad = _by_id(run_silent_checks(idf_bad, weather_meta=DHAHRAN_META))['S01']
        self.assertEqual(c_bad['status'], 'needs_review')
        c_unavail = _by_id(run_silent_checks(CLEAN_IDF, weather_meta=None))['S01']
        self.assertEqual(c_unavail['status'], 'check_unavailable')

    def test_s02_window_orientation_polar_heavy_and_world_ignored(self):
        # Move the only window to the North wall -> 100% North glazing in Northern Hemisphere
        idf_north = CLEAN_IDF.replace(
            'FenestrationSurface:Detailed,WinS,Window,WinConst,WallS,,,,1,4,0.5,0,2.5,0.5,0,0.5,2.5,0,0.5,2.5,0,2.5;',
            'FenestrationSurface:Detailed,WinN,Window,WinConst,WallN,,,,1,4,2.5,4,2.5,2.5,4,0.5,0.5,4,0.5,0.5,4,2.5;',
        )
        c_n = _by_id(run_silent_checks(idf_north, weather_meta=DHAHRAN_META))['S02']
        self.assertEqual(c_n['status'], 'needs_review')
        self.assertIn('هل هذا اتجاه مبناك', c_n['message_ar'])

        idf_world = CLEAN_IDF.replace('Building,CleanBox,0.0,', 'Building,CleanBox,90.0,').replace('Relative;', 'World;')
        c_w = _by_id(run_silent_checks(idf_world, weather_meta=DHAHRAN_META))['S02']
        self.assertEqual(c_w['status'], 'needs_review')

    def test_s03_high_latent_fraction_in_electric_equipment(self):
        idf_bad = CLEAN_IDF.replace('EquipmentLevel,200,,,0.0,0.3,0.0;', 'EquipmentLevel,200,,,0.95,0.0,0.0;')
        c_bad = _by_id(run_silent_checks(idf_bad))['S03']
        self.assertEqual(c_bad['status'], 'needs_review')

    def test_s04_unclosed_zone_envelope_confirmed_error(self):
        # Remove Roof1 -> 4 unshared top edges -> confirmed_error
        idf_open = '\n'.join(l for l in CLEAN_IDF.splitlines() if not l.startswith('BuildingSurface:Detailed,Roof1,'))
        c_bad = _by_id(run_silent_checks(idf_open))['S04']
        self.assertEqual(c_bad['status'], 'confirmed_error')
        self.assertGreater(c_bad['details']['open_zones'][0]['unshared_edges'], 0)

    def test_s05_high_unmet_hours_with_fixed_hvac_capacity(self):
        idf_fixed = CLEAN_IDF.replace('autosize,autosize,3.2,', '1000,autosize,3.2,')
        bad_res = dict(CLEAN_RESULTS, unmet_cooling_hours=650.0)
        c_bad = _by_id(run_silent_checks(idf_fixed, results=bad_res))['S05']
        self.assertEqual(c_bad['status'], 'needs_review')
        # Same high unmet hours with autosized coil -> does not trigger S05
        c_auto = _by_id(run_silent_checks(CLEAN_IDF, results=bad_res))['S05']
        self.assertEqual(c_auto['status'], 'no_issue_found')

    def test_s06_blank_absorptance_shows_defaults(self):
        idf_blank = CLEAN_IDF.replace('2200,880,0.9,0.7,0.7;', '2200,880,,,;')
        c_bad = _by_id(run_silent_checks(idf_blank))['S06']
        self.assertEqual(c_bad['status'], 'needs_review')
        self.assertIn('0.9', c_bad['message_en'])
        self.assertIn('0.7', c_bad['message_en'])

    def test_s07_glazing_u_and_shgc_out_of_reasonable_bounds(self):
        idf_bad = CLEAN_IDF.replace('GoodWin,2.2,0.35,0.65;', 'GoodWin,9.5,0.95,0.65;')
        c_bad = _by_id(run_silent_checks(idf_bad))['S07']
        self.assertEqual(c_bad['status'], 'needs_review')

    def test_s08_warmup_convergence_warning(self):
        err_warn = CLEAN_ERR + '   ** Warning ** CheckWarmupConvergence: Warmup Convergence did not reach tolerance.\n'
        c_bad = _by_id(run_silent_checks(CLEAN_IDF, err_text=err_warn))['S08']
        self.assertEqual(c_bad['status'], 'needs_review')

    def test_s09_zero_transmitted_solar_with_exterior_window(self):
        bad_res = dict(CLEAN_RESULTS, window_solar_GJ=0.0)
        c_bad = _by_id(run_silent_checks(CLEAN_IDF, results=bad_res))['S09']
        self.assertEqual(c_bad['status'], 'confirmed_error')

    def test_s10_end_use_mismatch_and_zero_cooling_in_hot_climate(self):
        bad_sum = dict(CLEAN_RESULTS, end_uses_GJ={'cooling': 10.0, 'lighting': 5.0}, total_energy_GJ=40.0)
        c_sum = _by_id(run_silent_checks(CLEAN_IDF, weather_meta=DHAHRAN_META, results=bad_sum))['S10']
        self.assertEqual(c_sum['status'], 'needs_review')

        zero_cool = dict(CLEAN_RESULTS, cooling_GJ=0.0)
        c_hot = _by_id(run_silent_checks(CLEAN_IDF, weather_meta=DHAHRAN_META, results=zero_cool))['S10']
        self.assertEqual(c_hot['status'], 'needs_review')

    def test_s11_annual_label_with_short_run_period(self):
        idf_short = CLEAN_IDF.replace('1,1,2001,12,31,2001,', '7,1,2001,7,7,2001,')
        c_bad = _by_id(run_silent_checks(idf_short, claimed_annual=True))['S11']
        self.assertEqual(c_bad['status'], 'confirmed_error')
        c_ok = _by_id(run_silent_checks(idf_short, claimed_annual=False))['S11']
        self.assertEqual(c_ok['status'], 'no_issue_found')

    def test_platform_models_chapter2_and_multizone_audit(self):
        """Acceptance criterion: run S01-S11 on actual platform models and verify zero confirmed errors."""
        ch2_idf, _ = generate_lab_idf(PACKAGE, {
            'envelope_type': 'custom', 'schedule_profile': 'saudi_classroom',
            'length_m': 12.0, 'width_m': 8.0, 'height_m': 3.0,
            'wall_R_m2K_W': 2.5, 'roof_R_m2K_W': 4.0, 'floor_R_m2K_W': 2.0,
            'window_width_m': 4.0, 'window_height_m': 1.5, 'window_U_W_m2K': 2.2, 'window_SHGC': 0.35,
        }, weather_meta=DHAHRAN_META)
        rep_ch2 = run_silent_checks(ch2_idf, err_text=CLEAN_ERR, weather_meta=DHAHRAN_META, results=CLEAN_RESULTS)
        self.assertEqual(rep_ch2['confirmed_error_count'], 0, rep_ch2)

        raw_mz = (PACKAGE / 'data/example_kfupm_multizone.xml').read_bytes()
        m_mz = parse_multizone_gbxml(raw_mz, 'example_kfupm_multizone.xml')
        opt_mz = validate_multizone_options({'hvac_system': 'ideal_loads'}, m_mz)
        idf_mz = generate_multizone_idf(m_mz, opt_mz, DHAHRAN_META)
        rep_mz = run_silent_checks(idf_mz, err_text=CLEAN_ERR, weather_meta=DHAHRAN_META, results=CLEAN_RESULTS)
        self.assertEqual(rep_mz['confirmed_error_count'], 0, rep_mz)

    def test_h01_frontend_omits_north_axis_for_unimported_gbxml(self):
        """H-01 + J-05: omit north_axis_deg for un-imported gbXML unless manually edited after file select."""
        html = (PACKAGE / 'web/index.html').read_text(encoding='utf-8')
        self.assertIn('lastImportedGbxmlSig', html)
        self.assertIn('northAxisEditedAfterFileSelect', html)
        self.assertIn('if (sampleKind || !file || fileMatchesImport || northAxisEditedAfterFileSelect)', html)

    def test_j02_s04_case_insensitive_zones_and_same_zone_internal_partition(self):
        """J-02: Mixed-case zone names and same-zone internal partitions must give no_issue_found."""
        idf_case = CLEAN_IDF.replace('WallN,Wall,ExtWall,Room1,', 'WallN,Wall,ExtWall,ROOM1,')
        self.assertEqual(_by_id(run_silent_checks(idf_case))['S04']['status'], 'no_issue_found')

        # Add a two-sided internal partition whose both faces belong to Room1
        part = (
            '\nBuildingSurface:Detailed,IntPartA,Wall,ExtWall,Room1,,Surface,IntPartB,NoSun,NoWind,0,4,'
            '1.5,0,3,1.5,0,0,1.5,4,0,1.5,4,3;\n'
            'BuildingSurface:Detailed,IntPartB,Wall,ExtWall,Room1,,Surface,IntPartA,NoSun,NoWind,0,4,'
            '1.5,4,3,1.5,4,0,1.5,0,0,1.5,0,3;\n'
        )
        self.assertEqual(_by_id(run_silent_checks(CLEAN_IDF + part))['S04']['status'], 'no_issue_found')

    def test_j03_empty_idf_returns_all_unavailable_and_summary_mentions_unavailable(self):
        """J-03: Empty IDF must yield 0 no_issue_found and 0 confirmed_error (all check_unavailable)."""
        rep = run_silent_checks('', err_text=None, weather_meta=None, results=None, claimed_annual=True)
        self.assertEqual(rep['overall_status'], 'check_unavailable')
        self.assertEqual(rep['confirmed_error_count'], 0)
        self.assertEqual(rep['check_unavailable_count'], 11)
        for c in rep['checks']:
            self.assertEqual(c['status'], 'check_unavailable', f"{c['id']} got {c['status']}")

        # Partial run with missing err & results must mention unavailable count in summary
        rep_part = run_silent_checks(CLEAN_IDF, err_text=None, weather_meta=DHAHRAN_META, results=None)
        self.assertGreater(rep_part['check_unavailable_count'], 0)
        self.assertIn('وتعذّر تنفيذ', rep_part['summary_ar'])
        self.assertIn('unavailable', rep_part['summary_en'])

    def test_j04_s05_fuel_coil_field_and_combined_heating_cooling_unmet_hours(self):
        """J-04: Coil:Heating:Fuel efficiency 0.80 is NOT capacity; heating+cooling hours are summed; G3.1.2.3 cited."""
        th = load_thresholds()
        self.assertIn('G3.1.2.3', th['S05_max_unmet_hours']['source_en'])

        # Autosized gas coil with 0.80 burner efficiency + 500 unmet hours -> must NOT false-alarm as 0.8 W!
        idf_gas_auto = CLEAN_IDF + '\nCoil:Heating:Fuel,GasCoil,AlwaysOn,NaturalGas,0.80,autosize,InG,OutG;\n'
        c_auto = _by_id(run_silent_checks(idf_gas_auto, results={'unmet_heating_hours': 500.0, 'unmet_cooling_hours': 0.0}))['S05']
        self.assertEqual(c_auto['status'], 'no_issue_found')

        # Fixed 500 W gas coil + 200 heating + 200 cooling (= 400 > 300) -> MUST trigger needs_review!
        idf_gas_fix = CLEAN_IDF + '\nCoil:Heating:Fuel,GasCoil,AlwaysOn,NaturalGas,0.80,500,InG,OutG;\n'
        c_fix = _by_id(run_silent_checks(idf_gas_fix, results={'unmet_heating_hours': 200.0, 'unmet_cooling_hours': 200.0}))['S05']
        self.assertEqual(c_fix['status'], 'needs_review')
        self.assertEqual(c_fix['details']['total_unmet_hours'], 400.0)

    def test_j01_ui_and_live_job_produces_11_checks_and_report_section(self):
        """J-01: web/index.html renders silent_checks; live EP job produces all 11 checks + project_report section."""
        html = (PACKAGE / 'web/index.html').read_text(encoding='utf-8')
        self.assertIn('renderSilentChecksInto', html)
        self.assertIn('job.silent_checks', html)

        if not _has_ep():
            self.skipTest('EnergyPlus not available for live J-01 test')
        cfg = build_web_config(PACKAGE)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            tdir = Path(td)
            job_rev = tdir / 'rev/jobs/job_001'
            job_run = tdir / 'run/jobs/job_001'
            job_rev.mkdir(parents=True)
            job_run.mkdir(parents=True)
            res = run_chapter2_lab(
                PACKAGE, job_rev, job_run,
                {
                    'envelope_type': 'custom', 'schedule_profile': 'saudi_classroom',
                    'length_m': 12.0, 'width_m': 8.0, 'height_m': 3.0,
                    'wall_R_m2K_W': 2.5, 'roof_R_m2K_W': 4.0, 'floor_R_m2K_W': 2.0,
                    'window_width_m': 4.0, 'window_height_m': 1.5, 'window_U_W_m2K': 2.2, 'window_SHGC': 0.35,
                },
                cfg, weather_path=DHAHRAN_EPW, weather_meta=DHAHRAN_META,
            )
            self.assertEqual(res['status'], 'workflow_completed', res.get('error'))
            import json
            (job_rev / 'summary.json').write_text(json.dumps(res), encoding='utf-8')
            sc = run_silent_checks_for_job('chapter2', job_rev, job_run, res, weather_meta=DHAHRAN_META)
            self.assertEqual(len(sc['checks']), 11)
            self.assertTrue((job_rev / 'silent_checks.json').is_file())
            snap = {
                'weather_active': DHAHRAN_META,
                'jobs': [{'id': 'job_001', 'kind': 'chapter2', 'status': 'workflow_completed', 'engine_processes_started': 1}],
            }
            generate_project_report(tdir / 'rev', PACKAGE, snap)
            pr_html = (tdir / 'rev/project_report.html').read_text(encoding='utf-8')
            self.assertIn('Silent Error Checks (S01', pr_html)
            self.assertIn('فحوصات الأخطاء الصامتة (S01', pr_html)
            self.assertIn('S01', pr_html)
            self.assertIn('S11', pr_html)

    def test_k04_s01_uses_gbxml_building_coords_vs_epw_and_flags_jeddah_with_madinah(self):
        """K-04: Jeddah gbXML (21.49, 39.19) with Madinah EPW (24.55, 39.70) must trigger S01 needs_review."""
        madinah_meta = {'latitude': 24.55, 'longitude': 39.70, 'elevation_m': 636.0, 'annual_mean_C': 28.0}
        jeddah_coords = {'latitude': 21.4858, 'longitude': 39.1925, 'source': 'gbxml'}
        # Even though Site:Location in IDF was stamped with Madinah, building_coords from gbXML catches ~343 km mismatch!
        idf_stamped = CLEAN_IDF.replace('Dhahran,26.27,50.15,3.0,17.0;', 'Madinah,24.55,39.70,3.0,636.0;')
        c_jed = _by_id(run_silent_checks(
            idf_stamped, weather_meta=madinah_meta, building_coords=jeddah_coords, from_platform_idf=True,
        ))['S01']
        self.assertEqual(c_jed['status'], 'needs_review')
        self.assertGreater(c_jed['details']['distance_km'], 300.0)

        # Platform IDF with NO independent building coordinates must return check_unavailable (NOT 0.0 km)
        c_none = _by_id(run_silent_checks(
            idf_stamped, weather_meta=madinah_meta, building_coords=None, from_platform_idf=True,
        ))['S01']
        self.assertEqual(c_none['status'], 'check_unavailable')


class SilentChecksBlindHoldoutTests(unittest.TestCase):
    """Separate blind evaluation set (14 independent scenarios: 11 broken + 3 clean).

    Written after silent_checks.py was finalized; rules are NOT modified after measuring this set.
    """

    def test_blind_holdout_14_independent_cases(self):
        riyadh_meta = {'latitude': 24.71, 'longitude': 46.68, 'elevation_m': 612.0, 'annual_mean_C': 26.5}
        base_idf = CLEAN_IDF.replace('Dhahran,26.27,50.15,3.0,17.0;', 'Riyadh,24.71,46.68,3.0,612.0;')
        cases = [
            # 11 independent broken scenarios (one per check S01..S11)
            ('B01_elev_mismatch', 'S01', 'needs_review',
             base_idf.replace('612.0;', '1200.0;'), CLEAN_ERR, riyadh_meta, CLEAN_RESULTS, True),
            ('B02_north_only_window', 'S02', 'needs_review',
             base_idf.replace('FenestrationSurface:Detailed,WinS,Window,WinConst,WallS,,,,1,4,0.5,0,2.5,0.5,0,0.5,2.5,0,0.5,2.5,0,2.5;',
                              'FenestrationSurface:Detailed,WinNorth,Window,WinConst,WallN,,,,1,4,2.8,4,2.4,2.8,4,0.6,0.2,4,0.6,0.2,4,2.4;'),
             CLEAN_ERR, riyadh_meta, CLEAN_RESULTS, True),
            ('B03_latent_half', 'S03', 'needs_review',
             base_idf.replace('EquipmentLevel,200,,,0.0,0.3,0.0;', 'EquipmentLevel,200,,,0.50,0.2,0.0;'),
             CLEAN_ERR, riyadh_meta, CLEAN_RESULTS, True),
            ('B04_missing_west_wall', 'S04', 'confirmed_error',
             '\n'.join(l for l in base_idf.splitlines() if not l.startswith('BuildingSurface:Detailed,WallW,')),
             CLEAN_ERR, riyadh_meta, CLEAN_RESULTS, True),
            ('B05_fixed_heater_unmet', 'S05', 'needs_review',
             base_idf + '\nCoil:Heating:Electric,HeatCoil,AlwaysOn,1.0,500,InH,OutH;\n',
             CLEAN_ERR, riyadh_meta, dict(CLEAN_RESULTS, unmet_heating_hours=450.0), True),
            ('B06_nomass_blank_abs', 'S06', 'needs_review',
             base_idf + '\nMaterial:NoMass,InsBlank,Rough,2.5,,,;\n',
             CLEAN_ERR, riyadh_meta, CLEAN_RESULTS, True),
            ('B07_tiny_u_value', 'S07', 'needs_review',
             base_idf.replace('GoodWin,2.2,0.35,0.65;', 'GoodWin,0.12,0.35,0.65;'),
             CLEAN_ERR, riyadh_meta, CLEAN_RESULTS, True),
            ('B08_warmup_max_days', 'S08', 'needs_review',
             base_idf, CLEAN_ERR + '   ** Warning ** Reached maximum number of warmup days without converging.\n',
             riyadh_meta, CLEAN_RESULTS, True),
            ('B09_zero_solar_exact', 'S09', 'confirmed_error',
             base_idf, CLEAN_ERR, riyadh_meta, dict(CLEAN_RESULTS, window_solar_GJ=0.0), True),
            ('B10_hot_zero_cooling', 'S10', 'needs_review',
             base_idf, CLEAN_ERR, riyadh_meta, dict(CLEAN_RESULTS, cooling_GJ=0.0), True),
            ('B11_one_month_annual', 'S11', 'confirmed_error',
             base_idf.replace('1,1,2001,12,31,2001,', '1,1,2001,1,31,2001,'),
             CLEAN_ERR, riyadh_meta, CLEAN_RESULTS, True),
            # 3 independent clean scenarios
            ('B12_clean_riyadh', None, 'no_issue_found', base_idf, CLEAN_ERR, riyadh_meta, CLEAN_RESULTS, True),
            ('B13_clean_rotated_east', None, 'no_issue_found',
             base_idf.replace('CleanBox,0.0,', 'CleanBox,270.0,'), CLEAN_ERR, riyadh_meta, CLEAN_RESULTS, True),
            ('B14_clean_short_not_annual', None, 'no_issue_found',
             base_idf.replace('1,1,2001,12,31,2001,', '3,1,2001,3,7,2001,'), CLEAN_ERR, riyadh_meta, CLEAN_RESULTS, False),
        ]

        hits = 0
        for name, target_id, exp_status, idf_t, err_t, wmeta, res_d, annual_flag in cases:
            rep = run_silent_checks(idf_t, err_text=err_t, weather_meta=wmeta, results=res_d, claimed_annual=annual_flag)
            if target_id is None:
                ok = (rep['overall_status'] == 'no_issue_found')
            else:
                ok = (_by_id(rep)[target_id]['status'] == exp_status)
            if ok:
                hits += 1
        self.assertGreaterEqual(hits, 12, f'Blind holdout score: {hits}/{len(cases)}')

    def test_l01_multizone_jeddah_gbxml_with_madinah_live_flags_s01_and_runs_s10(self):
        """L-01: Real Multi-Zone run with Jeddah gbXML + Madinah EPW persists coords/mean_C -> S01 needs_review & S10 runs."""
        import json, re
        from multizone_gbxml import run_multizone_gbxml
        from weather_epw import parse_epw_bytes
        raw_xml = (PACKAGE / 'data/example_kfupm_multizone.xml').read_text(encoding='utf-8')
        # Replace coordinates with Jeddah (21.49, 39.19)
        jeddah_xml = re.sub(r'<Latitude>[^<]+</Latitude>', '<Latitude>21.49</Latitude>', raw_xml)
        jeddah_xml = re.sub(r'<Longitude>[^<]+</Longitude>', '<Longitude>39.19</Longitude>', jeddah_xml)
        madinah_epw = PACKAGE / 'data/weather/SAU_Madinah_TMYx.epw'
        madinah_meta = parse_epw_bytes(madinah_epw.read_bytes(), madinah_epw.name)
        madinah_meta['id'] = 'sau_madinah'
        cfg = json.loads((PACKAGE / 'data/settings.json').read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            jrev, jrun = Path(td) / 'rev', Path(td) / 'run'
            jrev.mkdir()
            jrun.mkdir()
            summary = run_multizone_gbxml(
                PACKAGE, jrev, jrun,
                {'raw_bytes': jeddah_xml.encode('utf-8'), 'filename': 'jeddah.xml', 'options': {}},
                cfg, weather_path=madinah_epw, weather_meta=madinah_meta,
            )
            self.assertEqual(summary['status'], 'workflow_completed')
            self.assertAlmostEqual(summary['model']['latitude'], 21.49, places=2)
            self.assertAlmostEqual(summary['model']['longitude'], 39.19, places=2)
            self.assertIsNotNone(summary['weather']['latitude'])
            self.assertIsNotNone(summary['weather']['annual_mean_C'])
            self.assertGreater(len(summary['model']['spaces']), 0)
            sc = run_silent_checks_for_job('multizone_gbxml', jrev, jrun, summary, weather_meta=None)
            by_id = _by_id(sc)
            self.assertEqual(by_id['S01']['status'], 'needs_review', f"S01={by_id['S01']}")
            self.assertNotEqual(by_id['S10']['status'], 'check_unavailable', f"S10={by_id['S10']}")


if __name__ == '__main__':
    unittest.main()
