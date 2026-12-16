import copy
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from src.cinematography.positioning.facing import (
    assign_body_facing, movement_starts, resolve_legacy_facing, validate_body_facing,
)


class BodyFacingTests(unittest.TestCase):
    def test_unity_world_directions_have_zero_pitch_roll_and_no_yaw_compensation(self):
        for target, yaw in [([0, 0, 1], 0), ([1, 0, 0], 90),
                            ([0, 0, -1], 180), ([-1, 0, 0], 270), ([1, 9, 1], 45)]:
            with self.subTest(target=target):
                row = dict(placement_id='PL1', character='A', position=[0, 0, 0])
                assign_body_facing([row], targets={'PL1': target})
                self.assertEqual([0, yaw, 0], row['rotation'])
                self.assertEqual('body_facing_world', row['root_rotation_space'])
                self.assertEqual(0, row['model_yaw_correction'])

    def test_target_takes_precedence_over_movement_direction(self):
        row = dict(placement_id='PL1', position=[0, 0, 0])
        assign_body_facing([row], targets={'PL1': [-1, 0, 0]}, starts={'PL1': [0, 0, -1]})
        self.assertEqual([0, 270, 0], row['rotation'])
        self.assertEqual('planned_target', row['rotation_source'])

    def test_movement_direction_and_previous_facing_then_default_are_explicit(self):
        rows = [dict(placement_id='PL1', character='A', position=[0, 0, 0]),
                dict(placement_id='PL2', character='A', position=[1, 0, 0]),
                dict(placement_id='PL3', character='A', position=[1, 0, 0])]
        assign_body_facing(rows, starts={'PL2': [0, 0, 0]})
        self.assertEqual([0, 90, 90], [row['rotation'][1] for row in rows])
        self.assertEqual(['default_world_forward', 'movement_direction', 'previous_placement'],
                         [row['rotation_source'] for row in rows])

    def test_legacy_group_faces_other_actor_using_final_ground_coordinates(self):
        points = {'positions': {'Position 1': dict(x=0, y=3.091, z=0),
                                'Position 2': dict(x=1, y=3.091, z=0)}}
        plan = {'groups': [dict(positions=[dict(position_id='Position 1', character='A'),
                                          dict(position_id='Position 2', character='B')],
                                lookat=dict(mode='target', target_character='B'))]}
        resolve_legacy_facing(points, plan, {}, {})
        self.assertEqual([0, 90, 0], points['positions']['Position 1']['rotation'])
        self.assertEqual([0, 270, 0], points['positions']['Position 2']['rotation'])

    def test_named_scene_target_is_resolved_without_inventing_an_object_position(self):
        points = {'positions': {'Position 1': dict(x=0, y=0, z=0)}}
        plan = {'singles': [dict(position_id='Position 1', character='A', region='Main', lookat='Door')]}
        info = {'regions': [dict(name='Main', anchors=[dict(name='Door', position=dict(x=-2, y=1, z=0))])]}
        original = copy.deepcopy(info)
        resolve_legacy_facing(points, plan, info, {})
        self.assertEqual([0, 270, 0], points['positions']['Position 1']['rotation'])
        self.assertEqual(original, info)
        plan['singles'][0]['lookat'] = 'missing-object'
        resolve_legacy_facing(points, plan, info, {})
        self.assertEqual('default_world_forward', points['positions']['Position 1']['rotation_source'])

    def test_revisiting_an_initial_slot_does_not_change_its_opening_facing(self):
        draft = {'initial position': [dict(character='A', position='Position 1')],
                 'scene': [{'move': [dict(character='A', destination='Position 2')]},
                           {'move': [dict(character='A', destination='Position 1')]}]}
        points = {'Position 1': [0, 0, 0], 'Position 2': [1, 0, 0]}
        self.assertEqual({'Position 2': [0, 0, 0]}, movement_starts(draft, points))

    def test_null_invalid_or_missing_facing_cannot_pass_export_validation(self):
        valid = dict(placement_id='PL1', rotation=[0, 0, 0], root_rotation_space='body_facing_world')
        for changes in ({'rotation': None}, {'rotation': [0, math.nan, 0]}, {'rotation': [0, True, 0]},
                        {'rotation': [0, 360, 0]}, {'rotation': [0, 0]}, {'root_rotation_space': None},
                        {'model_yaw_correction': 180}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_body_facing({**valid, **changes})
