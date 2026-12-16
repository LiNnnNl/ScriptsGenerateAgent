import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from src.cinematography.cinematography_position_stage import CinematographyPositionStage
from src.schema import validate_position_plan
from test_navmesh_grounding import grid


class PositionCoverageTests(unittest.TestCase):
    def test_group_target_lookat_requires_explicit_target_field(self):
        base = {
            'where': 'Office Conference Room',
            'groups': [{
                'group_id': 'G2',
                'layout': 'triangle',
                'region': '工作室',
                'positions': [{'position_id': 'Position 5', 'character': '陈阿嫲'}],
                'lookat': {'mode': 'target', 'target': '电视机锚点'},
            }],
            'singles': [],
        }
        self.assertFalse(validate_position_plan(base)['valid'])

        base['groups'][0]['lookat'] = {'mode': 'target', 'target_object': '电视机锚点'}
        self.assertTrue(validate_position_plan(base)['valid'])

    def test_coordinates_do_not_overlap_when_singles_share_anchor(self):
        planning = {'where': 'Auditorium', 'groups': [], 'singles': [
            {'position_id': 'Position 1', 'region': 'Judges', 'neartarget': 'Desk'},
            {'position_id': 'Position 2', 'region': 'Judges', 'neartarget': 'Desk'},
        ]}
        scene_info = {'regions': [{'name': 'Judges', 'anchors': [
            {'name': 'Desk', 'position': {'x': 0.0, 'y': 0.0, 'z': 4.0}},
        ]}]}
        with tempfile.TemporaryDirectory() as directory:
            scene_grid = grid(((0, 0.2, 4), (1.5, 0.3, 4)))
            scene_grid['regions'][0]['name'] = 'Judges'
            stage = CinematographyPositionStage({}, scene_info, {}, Mock(), directory, scene_grid=scene_grid)
            positions = stage._run_coordinates(planning)['positions']
        self.assertEqual(2, len({tuple(value[axis] for axis in 'xyz') for value in positions.values()}))

    def test_grouping_stops_when_shared_model_client_exhausts_retries(self):
        client = Mock()
        client.complete_json.side_effect = RuntimeError('模型未返回可用的 JSON 正文')
        with tempfile.TemporaryDirectory() as directory:
            stage = CinematographyPositionStage({}, {}, {}, client, directory)
            with self.assertRaisesRegex(ValueError, '站位分组未取得模型方案.*JSON 正文'):
                stage._run_grouping('Auditorium', ['Position 1'], {'Position 1': '甲'}, {})
        client.complete_json.assert_called_once()

    def test_legacy_stage_uses_existing_anchors_when_grouping_model_is_unavailable(self):
        script = {'where': 'Auditorium', 'initial position': [
            {'character': 'A', 'position': 'Position 1'}, {'character': 'B', 'position': 'Position 2'},
        ]}
        scene_info = {'regions': [{'name': 'Stage', 'anchors': [
            {'name': 'Left', 'position': {'x': 1, 'y': 0.4, 'z': 2}},
            {'name': 'Right', 'position': {'x': 3, 'y': 0.4, 'z': 2}},
        ]}]}
        client = Mock()
        client.complete_json.side_effect = RuntimeError('429 Too Many Requests')
        progress = Mock()
        with tempfile.TemporaryDirectory() as directory:
            scene_grid = grid(((1, 0, 2), (3, 0, 2)))
            scene_grid['regions'][0]['name'] = 'Stage'
            result = CinematographyPositionStage(script, scene_info, {}, client, directory, progress, scene_grid).run()
        client.complete_json.assert_called_once()
        self.assertEqual(['Left', 'Right'], [item['neartarget'] for item in result['position_plan']['singles']])
        self.assertTrue(all('layout' not in item for item in result['position_plan']['singles']))
        self.assertEqual([1, 3], [point['x'] for point in result['position_coordinates']['positions'].values()])
        self.assertTrue(any(call.args[:2] == ('warning', 'position_anchor_preview') for call in progress.call_args_list))

    def test_missing_return_position_retries_at_both_stages(self):
        script = {'initial position': [{'character': 'A', 'position': 'Position 1'},
                                       {'character': 'B', 'position': 'Position 2'}],
                  'scene': [{'move': [{'character': 'B', 'destination': 'Position 3'}]},
                            {'move': [{'character': 'B', 'destination': 'Position 2'}]}]}
        complete = {'where': 'Auditorium', 'groups': [], 'singles': [
            {'position_id': f'Position {i}', 'character': 'A' if i == 1 else 'B', 'region': '舞台'}
            for i in (1, 2, 3)]}
        missing = copy.deepcopy(complete)
        del missing['singles'][1]
        with tempfile.TemporaryDirectory() as directory:
            client = Mock()
            stage = CinematographyPositionStage(script, {}, {}, client, directory)
            for method in ('grouping', 'planning'):
                with self.subTest(method=method):
                    client.complete_json.reset_mock()
                    client.complete_json.side_effect = [copy.deepcopy(missing), copy.deepcopy(complete)]
                    if method == 'grouping':
                        result = stage._run_grouping('Auditorium', stage._collect_position_ids(),
                                                     stage._collect_position_characters(), {})
                    else:
                        result = stage._run_planning('Auditorium', complete)
                    self.assertEqual(complete, result)
                    self.assertEqual(2, client.complete_json.call_count)
                    self.assertIn('Position 2', client.complete_json.call_args.args[1]['correction_required'])
            client.complete_json.side_effect = [copy.deepcopy(missing) for _ in range(3)]
            with self.assertRaisesRegex(ValueError, 'Position 2'):
                stage._run_planning('Auditorium', complete)
            client.complete_json.side_effect = [copy.deepcopy(missing) for _ in range(3)]
            with self.assertRaisesRegex(ValueError, 'Position 2'):
                stage._run_grouping('Auditorium', stage._collect_position_ids(), stage._collect_position_characters(), {})
        duplicate = copy.deepcopy(complete)
        duplicate['singles'].append(copy.deepcopy(duplicate['singles'][0]))
        self.assertTrue(stage._position_coverage_errors(duplicate, ['Position 1', 'Position 2', 'Position 3']))


if __name__ == '__main__':
    unittest.main()
