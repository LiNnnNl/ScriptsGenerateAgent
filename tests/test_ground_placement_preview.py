import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from src import position_integration as position
from src.action_fallback import repair_optional_actions
from src.autogen_pipeline import _restore_authored_silent_shots
from src.resource_loader import ResourceLoader
from src.scene_segments import is_empty_shot
from src.script_contract import normalize_script, validate_bundle
from src.standard_delivery import build_standard_delivery


def export_grid():
    return {'scene_id': 'LotusTown', 'coordinate_system': 'Unity_XZ',
            'regions': [{'id': 'R1', 'name': '河边走廊'}], 'objects': [], 'pose_points': [],
            'cells': [{'cell_id': f'W{i}', 'region_id': 'R1', 'available': True, 'walkable': True,
                       'valid_stand': True, 'navigation_verified': True, 'static_occupied': False,
                       'nav_position': {'x': i, 'y': 0, 'z': 1}} for i in range(6)]}


def storyboard_fixture(ending):
    cast = ['甲', '乙', '丙']
    actors = [{'character': name, 'position': f'Position {i + 1}',
               'state': 'sitting' if name != '丙' else 'standing'} for i, name in enumerate(cast)]
    beats = [{'speaker': name, 'content': line, 'actions': [], 'shot': 'character', 'shot_type': '中景',
              'shot_description': description}
             for name, line, description in [
                 ('甲', '第一句。', '甲和乙坐在街边折叠椅上。'), ('乙', '第二句。', '乙侧头看向甲。'),
                 ('甲', '第三句。', '甲坐着比划手势。'), ('丙', '我来了！', '丙从画面左侧冲向甲。'),
                 ('丙', '我错了。', '丙跪下抱住乙的腿。')]]
    beats[0]['actions'] = [{'character': '甲', 'state': 'sitting', 'action': 'Standing Arguing 2', 'motion_detail': 'Turns her head while seated.'}]
    beats[3].pop('actions')
    beats[3]['move'] = [{'character': '丙', 'destination': 'Position 4'}]
    beats.append({'speaker': '', 'content': '无台词', 'actions': [], 'shot': 'scene'})
    act = {'scene information': {'where': 'LotusTown', 'who': cast, 'what': '河边走廊的对话。'},
           'initial position': actors, 'scene': beats}
    subjects = '空镜' if ending == 'empty' else '甲、乙、丙'
    action = '街边石板静静留在画面里。' if ending == 'empty' else '乙被逗笑，甲无奈，丙继续抱着乙的腿。'
    rows = [f'镜头{i + 1}：{beat["shot_description"]} {beat["speaker"]}：“{beat["content"]}”'
            for i, beat in enumerate(beats[:5])]
    rows.append(f'镜头6（17–20秒，持续3秒）\n拍摄主体：{subjects}。\n景别：中景，固定镜头。\n人物动作：{action}\n台词：无。')
    return [act], [rows]


class GroundPlacementPreviewTests(unittest.TestCase):
    def test_missing_seat_action_and_silent_shots_produce_four_preview_files(self):
        loader = ResourceLoader()
        scene = loader.get_scene_by_id('LotusTown')
        for ending in ('character', 'empty'):
            with self.subTest(ending=ending), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                grid = export_grid()
                grid_path = root / 'LotusTown_scene_grid.json'
                position.save(grid_path, grid)
                original, rows = storyboard_fixture(ending)
                _restore_authored_silent_shots(original, rows)
                draft, _ = normalize_script(original, loader)
                warnings = repair_optional_actions(draft, loader.actions)
                self.assertEqual('ACTION_FALLBACK', warnings[0]['code'])
                chosen = draft[0]['scene'][0]['actions'][0]
                self.assertEqual('sitting', chosen['state'])
                self.assertIn(chosen['action'], {a.action_id for a in loader.actions if 'sitting' in a.compatible_states})
                self.assertEqual(ending == 'empty', is_empty_shot(draft[0]['scene'][5]))
                with patch.object(position, 'scene_directory', return_value=root), \
                     patch.object(position, 'run_position', side_effect=AssertionError('no seat solver call')), \
                     patch('src.cinematography.client.LLMJsonClient', return_value=SimpleNamespace(enabled=False)):
                    cinema = position.run_cinematography(draft, scene, loader.resource_dir, root, 'preview',
                                                        source_context={0: '\n'.join(rows[0])})
                    camera = position.read(root / cinema['camera_script_filename'])
                    native = cinema['native_scenes']
                    script, _ = normalize_script(cinema['enriched_script'], loader)
                    profiles = [{'name': name, 'age': None, 'gender': '', 'gameobject_name': loader.characters[0].gameobject_name,
                                 'appearance': dict.fromkeys(('height', 'body_type', 'hair', 'face'), ''),
                                 'acting_style': '', 'traits': [], 'background': ''} for name in draft[0]['scene information']['who']]
                    self.assertTrue(validate_bundle(script, camera, profiles, loader, native_scenes=native)['valid'])
                    files = position.publish_artifacts(root, 'preview', native, camera)
                    result = build_standard_delivery(script, camera, profiles, run_id='preview', camera_sizes=loader.camera_list,
                                                     native_scenes=native, authored_rows=rows)

                self.assertEqual(grid, position.read(grid_path))
                self.assertEqual({'position_report'}, set(files))
                self.assertEqual({'script.json', 'spatial_solution.json', 'camera_script.json', 'actors_profile.json'}, set(result))
                spatial = result['spatial_solution.json']
                self.assertFalse(spatial['geometry_validated'])
                self.assertFalse(spatial['executable'])
                self.assertEqual(4, len(spatial['placements']))
                exported = {row['cell_id']: list(row['nav_position'].values()) for row in grid['cells']}
                self.assertTrue(all(p['position'] == exported[p['cell_id']] for p in spatial['placements']))
                self.assertTrue(all(p['root_rotation_space'] == 'body_facing_world' for p in spatial['placements']))
                self.assertTrue(all(isinstance(p['rotation'], list) and len(p['rotation']) == 3
                                    for p in spatial['placements']))
                events = result['script.json'][0]['scene']
                shots = result['camera_script.json']['scenes'][0]['events']
                self.assertEqual(6, len(events))
                self.assertEqual(6, len(shots))
                self.assertEqual([b['content'] for b in draft[0]['scene'][:5]], [e['content']['zh_hans_cmn'] for e in events[:5]])
                self.assertEqual('', events[5]['speaker'])
                self.assertEqual(3, shots[5]['shot_sequence'][0]['duration'])
                self.assertEqual('scene' if ending == 'empty' else 'character', shots[5]['shot_sequence'][0]['shot'])
                self.assertEqual(ending == 'empty', not events[5]['performance'])

    def test_registered_seat_keeps_existing_planner_for_sitting(self):
        original, _ = storyboard_fixture('empty')
        draft = copy.deepcopy(original[0])
        draft['scene'] = draft['scene'][:3]
        grid = export_grid()
        grid['objects'] = [{'id': 'chair', 'is_sittable': True}]
        grid['pose_points'] = [{'object_id': 'chair', 'supported_poses': ['sit']}]
        source = position.narrative_input(draft, 'sample')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'LotusTown_scene_grid.json').write_text(json.dumps(grid), encoding='utf-8')
            with patch.object(position, 'scene_directory', return_value=root), patch.object(position, 'run_position') as planner:
                self.assertIs(planner.return_value, position.run_position_for_draft(source, draft, 'LotusTown', 'sample'))
                planner.assert_called_once()

    def test_ground_preview_rejects_unverified_samples(self):
        original, _ = storyboard_fixture('empty')
        grid = export_grid()
        for cell in grid['cells']:
            cell['navigation_verified'] = False
        source = position.narrative_input(original[0], 'sample')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            position.save(root / 'LotusTown_scene_grid.json', grid)
            with patch.object(position, 'scene_directory', return_value=root):
                with self.assertRaisesRegex(ValueError, '没有足够的可站立地面点'):
                    position.run_position_for_draft(source, original[0], 'LotusTown', 'sample')
