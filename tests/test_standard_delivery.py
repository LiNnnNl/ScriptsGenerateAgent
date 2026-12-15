import asyncio
import copy
import io
import json
import sys
import tempfile
import unittest
import zipfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from src import autogen_pipeline as pipeline, generation_stages as stages, position_integration as position, registry
from src.cinematography import _build_camera_script
from src.resource_loader import ResourceLoader
from src.standard_delivery import STANDARD_FILENAMES, build_standard_delivery, write_standard_zip, write_standard_delivery
from test_script_contract import sample


class StandardDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.loader = ResourceLoader()
        self.actor = {'name': 'A', 'age': None, 'gender': '未知', 'gameobject_name': self.loader.characters[0].gameobject_name,
                      'appearance': dict.fromkeys(('height', 'body_type', 'hair', 'face'), ''),
                      'acting_style': '', 'traits': [], 'background': ''}
        self.shot = '镜头1（0–3秒）\n拍摄主体：A。\n景别：全景，固定镜头。\n人物动作：A在原地等候。\n台词：A：“你来了。”'

    def legacy_sources(self, scene_id):
        act = sample()[0]
        act['scene information']['where'] = scene_id
        region = self.loader.load_scene_info(scene_id)['regions'][0]['name']
        detail = {'where': scene_id, 'groups': [], 'singles': [
            {'position_id': 'Position 1', 'character': 'A', 'region': region, 'lookat': 'center'}]}
        coordinates = {'where': scene_id, 'placement_mode': 'navmesh_ground', 'positions': {'Position 1': {
            'x': 1.25, 'y': 0.5, 'z': -1, 'region_id': 'R01', 'cell_id': 'R01_1', 'layer_id': 'ground',
            'rotation': [0, 0, 0], 'root_rotation_space': 'body_facing_world', 'model_yaw_correction': 0}}}
        return act, detail, coordinates

    def test_exports_two_different_scene_assets_with_stable_cross_file_references(self):
        acts, details, coordinates = zip(*(self.legacy_sources(scene_id) for scene_id in ('MinNan', 'LotusTown')))
        camera = _build_camera_script(list(acts), self.loader.camera_list)
        result = build_standard_delivery(acts, camera, [self.actor], run_id='demo', camera_sizes=self.loader.camera_list,
            legacy_details={'scenes': details}, legacy_coordinates=coordinates, authored_rows=[[self.shot], [self.shot]])
        self.assertEqual(8, len(result))
        for index, scene_id in enumerate(('MinNan', 'LotusTown'), 1):
            prefix = f'act_{index:03d}/'
            script = result[prefix + 'script.json'][0]
            spatial = result[prefix + 'spatial_solution.json']
            event = script['scene'][0]
            shot = result[prefix + 'camera_script.json']['scenes'][0]['events'][0]['shot_sequence'][0]
            self.assertEqual(scene_id, spatial['scene_id'])
            self.assertFalse(spatial['geometry_validated'])
            self.assertFalse(spatial['executable'])
            placement = spatial['placements'][0]
            self.assertEqual([1.25, 0.5, -1], placement['position'])
            self.assertEqual(('R01', 'R01_1'), (placement['region_id'], placement['cell_id']))
            self.assertEqual('navmesh_ground', spatial['placement_mode'])
            self.assertEqual([0, 0, 0], placement['rotation'])
            self.assertEqual('body_facing_world', placement['root_rotation_space'])
            self.assertEqual(script['script_id'], spatial['parent_script']['script_id'])
            self.assertEqual(placement['placement_id'], shot['target_position'])
            self.assertEqual(placement['placement_id'], event['current position'][0]['position'])
            self.assertEqual('你来了。', event['content']['zh_hans_cmn'])
            self.assertEqual('A在原地等候。', event['shot_description'])
            self.assertEqual('全景', shot['shot_composition'])
            self.assertEqual(3, shot['duration'])
            self.assertFalse(shot['motion_enabled'])
            self.assertEqual([], shot['motion_sequence'])
            self.assertEqual([self.actor], result[prefix + 'actors_profile.json'])

    def test_native_copies_real_placement_ids_and_requires_release_capability(self):
        act = self.legacy_sources('MinNan')[0]
        common = {'scene_id': 'MinNan', 'parent_script': {'script_id': 'SAMPLE', 'file_name': 'script.json'}}
        parent = {'plan_id': 'BP1', 'file_name': 'blocking_plan.json'}
        plan = {**common, **parent, 'blocking_states': [
            {'blocking_state_id': f'BS{i}', 'actors': [{'character': 'A', 'presence': 'present', 'placement_id': f'PL{i:04d}'}]}
            for i in (1, 2)]}
        spatial = {**common, 'schema_version': '4.0', 'solution_id': 'SP1', 'parent_blocking_plan': parent,
                   'placement_mode': 'navmesh_ground', 'unity_validation': {'status': 'passed', 'input_hash': 'binding'},
                   'geometry_validated': True, 'executable': True, 'placements': [
                       {'placement_id': f'PL{i:04d}', 'character': 'A', 'region_id': 'R01', 'cell_id': f'R01_{i}',
                        'position': [i, 0, 0], 'rotation': [0, 90, 0], 'pose': 'stand',
                        'root_rotation_space': 'body_facing_world', 'model_yaw_correction': 0} for i in (1, 2)]}
        native_script = [{'script_id': 'SAMPLE', 'scene information': act['scene information'], 'scene': [
            {**act['scene'][0], 'blocking_state_id': 'BS1', 'blocking_transitions': [
                {'from_state_id': 'BS1', 'to_state_id': 'BS2', 'start_when': 'before_event'}]}]}]
        attention = {**common, 'parent_blocking_plan': parent, 'parent_spatial_solution': {'solution_id': 'SP1'}, 'events': []}
        native = {'documents': dict(zip(position.FILES, (native_script, plan, spatial, attention))),
                  'final': {'capabilities': {'can_execute': False}}}
        original = copy.deepcopy(native['documents'])
        camera = _build_camera_script([act], self.loader.camera_list)
        camera['scenes'][0]['events'][0]['target_position'] = 'PL0002'
        result = build_standard_delivery([act], camera, [self.actor], run_id='demo',
            camera_sizes=self.loader.camera_list, native_scenes=[native])
        event = result['script.json'][0]['scene'][0]
        self.assertEqual('PL0002', event['current position'][0]['position'])
        self.assertEqual(('PL0001', 'PL0002'), tuple(event['move'][0]['route'][0][key] for key in ('starting', 'destination')))
        self.assertTrue(result['spatial_solution.json']['geometry_validated'])
        self.assertFalse(result['spatial_solution.json']['executable'])
        self.assertEqual('navmesh_ground', result['spatial_solution.json']['placement_mode'])
        self.assertEqual(spatial['unity_validation'], result['spatial_solution.json']['unity_validation'])
        self.assertEqual('body_facing_world', result['spatial_solution.json']['placements'][0]['root_rotation_space'])
        self.assertEqual(0, result['spatial_solution.json']['placements'][0]['model_yaw_correction'])
        self.assertEqual(original, native['documents'])
        camera['scenes'][0]['events'][0]['target_position'] = 'PL0001'
        with self.assertRaisesRegex(ValueError, '镜头目标'):
            build_standard_delivery([act], camera, [self.actor], run_id='demo',
                camera_sizes=self.loader.camera_list, native_scenes=[native])

    def test_legacy_export_rejects_unverified_anchor_coordinates(self):
        act, detail, coordinates = self.legacy_sources('LotusTown')
        camera = _build_camera_script([act], self.loader.camera_list)
        coordinates.pop('placement_mode')
        with self.assertRaisesRegex(ValueError, '禁止将锚点高度'):
            build_standard_delivery([act], camera, [self.actor], run_id='demo',
                                    camera_sizes=self.loader.camera_list, legacy_details=detail,
                                    legacy_coordinates=[coordinates])

    def test_null_rotation_is_rejected_before_any_delivery_file_is_written(self):
        with tempfile.TemporaryDirectory() as temp:
            pending = Path(temp)
            documents = {name: {} for name in STANDARD_FILENAMES}
            documents['spatial_solution.json'] = {'placements': [dict(
                placement_id='PL1', rotation=None, root_rotation_space='body_facing_world')]}
            with self.assertRaisesRegex(ValueError, '不能为 null'):
                write_standard_delivery(pending, '123', documents)
            self.assertEqual([], list(pending.iterdir()))

    def test_full_generation_publishes_four_files_and_makes_them_the_default_download(self):
        import app

        class Bridge:
            def __init__(self):
                self.events = []

            def put_event(self, event):
                self.events.append(event)

        act, detail, coordinates = self.legacy_sources('MinNan')
        draft = [act]
        camera = _build_camera_script(draft, self.loader.camera_list)

        def cinematography(script, scene, resources, output, timestamp, *args):
            self.assertIs(args[-1], False)
            return dict(ok=True, enriched_script=draft, camera_script=camera, position_plan=detail,
                        position_detail=detail, position_coordinates=[coordinates])

        bridge = Bridge()
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            stack.enter_context(patch.object(app, '_output_dir', root))
            stack.enter_context(patch.object(pipeline, 'OUTPUT_ROOT', root))
            stack.enter_context(patch.object(registry, 'REGISTRY_PATH', root / 'registry.json'))
            stack.enter_context(patch.object(position, 'enabled', return_value=False))
            for name in ('create_treatment_agent', 'create_meeting_summary_agent', 'create_director_agent'):
                stack.enter_context(patch.object(pipeline, name, return_value=object()))
            stack.enter_context(patch.object(pipeline, '_build_direct_draft', new=AsyncMock(return_value=draft)))
            stack.enter_context(patch.object(pipeline, '_generate_script_title', new=AsyncMock(return_value='测试剧本')))
            stack.enter_context(patch.object(pipeline, 'run_cinematography_pipeline', side_effect=cinematography))
            stack.enter_context(patch.object(pipeline, 'run_performance_pipeline', return_value=dict(ok=True, enriched_script=draft)))
            asyncio.run(stages.run_generation_pipeline(bridge, self.loader, {'scene_id': 'MinNan', 'generation_stage': 'full',
                'direct_mode': True, 'act_count': 1, 'required_character_count': 1, 'creative_idea': self.shot}))
            result = bridge.events[-1]
            self.assertEqual('success', result['type'], bridge.events)
            bundle = result['standard_bundle_filename']
            self.assertTrue(bundle.startswith('standard_preview_'))
            session_id = result['session_id']
            exported = root / 'deliveries' / result['delivery']['run_id'] / 'files'
            self.assertEqual(set(STANDARD_FILENAMES), {path.name for path in exported.iterdir()})
            self.assertFalse(list(root.rglob('position_plan_*.json')))
            self.assertFalse(list(root.rglob('position_detail_*.json')))
            with app.app.test_client() as client:
                files = client.get('/script/api/history').get_json()['data'][0]['files']
                self.assertEqual(set(STANDARD_FILENAMES), set(files.values()))
                with client.get(f'/script/api/download_session/{session_id}') as response:
                    self.assertEqual(200, response.status_code)
                    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
                        self.assertEqual(set(STANDARD_FILENAMES), set(archive.namelist()))
                        self.assertEqual('你来了。', json.loads(archive.read('script.json'))[0]['scene'][0]['content']['zh_hans_cmn'])
                        for name in STANDARD_FILENAMES:
                            member = client.get(f'/script/api/download_session/{session_id}/{name}')
                            self.assertEqual(archive.read(name), member.data)
                            self.assertEqual((exported / name).read_bytes(), member.data)
                self.assertEqual(404, client.get(f'/script/api/download_session/{session_id}/position_plan.json').status_code)
                preview = client.get(f'/script/api/script_content/session/{session_id}').get_json()
                self.assertEqual(json.loads((exported / 'script.json').read_bytes()), preview['data'])
                planning = client.get(f'/script/api/script_content/session/{session_id}?source=planning').get_json()
                self.assertEqual('你来了。', planning['data'][0]['scene'][0]['content'])

    def test_previously_generated_standard_zip_replaces_legacy_session_download(self):
        import app

        files = {'script': 'script_123.json', 'position_plan': 'position_plan_123.json',
                 'position_detail': 'position_detail_123.json', 'standard_bundle': 'standard_preview_123.zip'}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for key in ('script', 'position_plan', 'position_detail'):
                (root / files[key]).write_text('{}', encoding='utf-8')
            write_standard_zip(root / files['standard_bundle'], {name: {} for name in STANDARD_FILENAMES})
            with patch.object(app, '_output_dir', root), patch.object(registry, 'REGISTRY_PATH', root / 'registry.json'):
                registry.register_session('123', files)
                with app.app.test_client() as client:
                    with client.get('/script/api/download_session/123') as response:
                        self.assertEqual(200, response.status_code)
                        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
                            self.assertEqual(set(STANDARD_FILENAMES), set(archive.namelist()))
                    record = client.get('/script/api/history').get_json()['data'][0]
                    self.assertEqual(set(STANDARD_FILENAMES), set(record['files'].values()))
                    self.assertTrue(record['delivery']['preview'])
                    self.assertEqual(200, client.get('/script/api/download_session/123/spatial_solution.json').status_code)
                    self.assertEqual(404, client.get('/script/api/download_session/123/position_detail_123.json').status_code)
