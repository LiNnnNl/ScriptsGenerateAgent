import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from src.cinematography import run_cinematography_pipeline
from src.cinematography.positioning.grounding import NavMeshGrounding, load_scene_grid
from src.cinematography.positioning.stage import CinematographyPositionStage
from src import position_integration
from src.resource_loader import ResourceLoader
from src.standard_delivery import build_standard_delivery


def grid(points=((-0.75, 0.2, 0), (0.75, 0.4, 0))):
    return {'scene_id': 'LotusTown', 'coordinate_system': 'Unity_XZ',
            'regions': [{'id': 'R001', 'name': 'Main'}],
            'cells': [dict(cell_id=f'R001_{i}', region_id='R001', layer_id='ground',
                           center=dict(x=x, y=12, z=z), nav_position=dict(x=x, y=y, z=z),
                           navigation_verified=True, valid_stand=True, available=True,
                           walkable=True, static_occupied=False)
                      for i, (x, y, z) in enumerate(points)]}


class NavMeshGroundingTests(unittest.TestCase):
    def test_stage_uses_sloped_navmesh_instead_of_elevated_anchor_or_grid_center(self):
        scene_grid = grid()
        original = copy.deepcopy(scene_grid)
        info = {'regions': [{'name': 'Main', 'anchors': [
            {'name': 'Center', 'position': dict(x=0, y=5.5137, z=0)}]}]}
        planning = {'where': 'LotusTown', 'groups': [
            {'region': 'Main', 'neartarget': 'Center', 'layout': 'two_person',
             'positions': [{'position_id': 'Position 1'}, {'position_id': 'Position 2'}]}], 'singles': []}
        with tempfile.TemporaryDirectory() as temp:
            stage = CinematographyPositionStage({}, info, {}, Mock(), temp, scene_grid=scene_grid)
            result = stage._run_coordinates(planning)
        self.assertEqual('navmesh_ground', result['placement_mode'])
        for index, point in enumerate(result['positions'].values()):
            cell = scene_grid['cells'][index]
            self.assertEqual(cell['nav_position'], {axis: point[axis] for axis in 'xyz'})
            self.assertEqual(cell['cell_id'], point['cell_id'])
            self.assertEqual('R001', point['region_id'])
        self.assertEqual(original, scene_grid)

    def test_shared_anchor_uses_distinct_real_samples_without_post_selection_offsets(self):
        grounding = NavMeshGrounding(grid(((0, 2.5, 0), (1.5, 2.7, 0))))
        occupied = set()
        first = grounding.select('Main', dict(x=0, z=0), occupied)
        second = grounding.select('Main', dict(x=0, z=0), occupied)
        self.assertEqual((0, 2.5), (first['x'], first['y']))
        self.assertEqual((1.5, 2.7), (second['x'], second['y']))
        self.assertNotEqual(first['cell_id'], second['cell_id'])

    def test_obstructed_unverified_and_nonfinite_samples_are_not_used(self):
        for changes in ({'navigation_verified': False}, {'static_occupied': True},
                        {'walkable': False}, {'valid_stand': False}, {'available': False},
                        {'nav_position': None}, {'nav_position': dict(x=0, y=float('nan'), z=0)}):
            with self.subTest(changes=changes):
                scene = grid(((0, 0, 0),))
                scene['cells'][0].update(changes)
                with self.assertRaisesRegex(ValueError, '没有足够的已验证'):
                    NavMeshGrounding(scene).select('Main', dict(x=0, z=0), set())

    def test_different_floors_are_not_selected_using_an_elevated_anchor_height(self):
        scene = grid(((0, 0, 0), (0, 4, 0)))
        scene['cells'][1]['layer_id'] = 'upstairs'
        with self.assertRaisesRegex(ValueError, '多个楼层'):
            NavMeshGrounding(scene).select('Main', dict(x=0, z=0), set())

    def test_equidistant_points_on_one_sloped_floor_are_valid(self):
        grounding = NavMeshGrounding(grid(((-0.5, 0, 0), (0.5, 0.3, 0))))
        point = grounding.select('Main', dict(x=0, z=0), set())
        self.assertEqual('ground', point['layer_id'])

    def test_missing_grid_never_falls_back_to_anchor_height(self):
        with self.assertRaisesRegex(ValueError, '不能使用锚点高度'):
            NavMeshGrounding(None)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, '缺少唯一的 ScenePackage'):
                load_scene_grid('LotusTown', temp)

    def test_local_scene_package_is_bound_to_its_navigation_export(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root / 'scene_exports/LotusTown'
            folder.mkdir(parents=True)
            scene = dict(grid(), export_id='export-one', navigation_file='LotusTown_navigation.json')
            source = json.dumps(scene)
            (folder / 'LotusTown_scene_grid.json').write_text(source, encoding='utf-8')
            nav = folder / 'LotusTown_navigation.json'
            nav.write_text(json.dumps(dict(scene_id='LotusTown', export_id='export-other')), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '不属于同次导出'):
                load_scene_grid('LotusTown', root)
            nav.write_text(json.dumps(dict(scene_id='LotusTown', export_id='export-one')), encoding='utf-8')
            self.assertEqual(scene, load_scene_grid('LotusTown', root))
            self.assertEqual(source, (folder / 'LotusTown_scene_grid.json').read_text(encoding='utf-8'))

    def test_configured_scene_package_works_in_legacy_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / 'inputs/scenes/LotusTown'
            folder.mkdir(parents=True)
            (folder / 'LotusTown_scene_grid.json').write_text(json.dumps(grid()), encoding='utf-8')
            config = dict(enabled=False, home=temp, scenes={'LotusTown': 'inputs/scenes/LotusTown'})
            self.assertEqual(grid(), load_scene_grid('LotusTown', Path(temp) / 'resources', config))

    def test_floating_native_height_is_rejected_without_changing_approved_coordinates(self):
        grounding = NavMeshGrounding(grid(((0, 1.25, 0),)))
        spatial = {'placements': [dict(placement_id='PL0001', region_id='R001', cell_id='R001_0',
                                       pose='sit', position=[0, 6, 0])]}
        original = copy.deepcopy(spatial)
        with self.assertRaisesRegex(ValueError, '高度.*NavMesh 地面'):
            grounding.validate_placements(spatial)
        self.assertEqual(original, spatial)
        spatial['placements'][0]['position'][1] = 1.25
        grounding.validate_placements(spatial)
        self.assertEqual('sit', spatial['placements'][0]['pose'])

    def test_missing_navmesh_stops_legacy_pipeline_before_model_calls(self):
        resources = Path(__file__).resolve().parents[1] / 'backend/resources'
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(position_integration, 'enabled', return_value=False), \
             patch.object(position_integration, 'settings', return_value={
                 'home': temp, 'scenes': {'LotusTown': 'missing-export'}}), \
             patch('src.cinematography.LLMJsonClient') as client:
            result = run_cinematography_pipeline([{}], SimpleNamespace(id='LotusTown'), resources, temp, 'test')
        self.assertFalse(result['ok'])
        self.assertIn('NavMesh', result['error'])
        client.assert_not_called()

    def test_native_cell_reference_cannot_be_used_for_a_different_xz_or_region(self):
        grounding = NavMeshGrounding(grid(((0, 0, 0),)))
        for changes in ({'position': [5, 0, 0]}, {'region_id': 'other'}, {'position': [0, float('nan'), 0]}):
            with self.subTest(changes=changes):
                point = dict(placement_id='PL0001', region_id='R001', cell_id='R001_0', position=[0, 0, 0])
                point.update(changes)
                with self.assertRaises(ValueError):
                    grounding.validate_placements({'placements': [point]})

    def test_legacy_pipeline_and_standard_export_keep_real_ground_xyz_and_references(self):
        from test_script_contract import sample
        loader = ResourceLoader()
        scene = loader.get_scene_by_id('LotusTown')
        script = sample()
        script[0]['scene information']['where'] = 'LotusTown'
        script[0]['scene'][0].update(shot='character', shot_type='中景', target='A', target_position='Position 1')
        # The real old anchor is more than five units up. This synthetic NavMesh is at 0.25.
        scene_grid = grid(((-15.71, 0.25, 7.3312),))
        scene_grid['regions'][0]['name'] = '河边走廊'
        actor = dict(name='A', age=None, gender='female', gameobject_name='jett',
                     appearance=dict.fromkeys(('height', 'body_type', 'hair', 'face'), ''),
                     acting_style='', traits=[], background='')
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(position_integration, 'enabled', return_value=False), \
             patch('src.cinematography.load_scene_grid', return_value=scene_grid), \
             patch('src.cinematography.LLMJsonClient') as client, \
             patch('src.cinematography.ShotPlanningStage') as shots, \
             patch('src.cinematography.CameraPlanningStage') as camera:
            shots.return_value.run.return_value = {'script_with_shot_description': script[0]}
            camera.return_value.run.return_value = {'script_with_camera_plan': script[0]}
            client.return_value.complete_json.side_effect = RuntimeError('offline test')
            result = run_cinematography_pipeline(script, scene, loader.resource_dir, temp, 'grounded', write_outputs=False)
        self.assertTrue(result['ok'], result)
        files = build_standard_delivery(result['enriched_script'], result['camera_script'], [actor], run_id='grounded',
                                        camera_sizes=loader.camera_list, legacy_details=result['position_detail'],
                                        legacy_coordinates=result['position_coordinates'])
        spatial = files['spatial_solution.json']
        point = spatial['placements'][0]
        self.assertEqual([-15.71, 0.25, 7.3312], point['position'])
        self.assertEqual(('R001', 'R001_0'), (point['region_id'], point['cell_id']))
        self.assertFalse(spatial['geometry_validated'])
        self.assertFalse(spatial['executable'])
        self.assertEqual(point['placement_id'], files['script.json'][0]['scene'][0]['current position'][0]['position'])
