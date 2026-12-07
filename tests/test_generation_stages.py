import asyncio
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from src import asset_stage_pipeline as assets, generation_stages as stages
from src import autogen_pipeline as pipeline, position_integration as position, registry
from src.resource_loader import ResourceLoader
from test_position_integration import bundle


class Bridge:
    def __init__(self):
        self.events = []

    def put_event(self, event):
        self.events.append(event)


def delivery(root):
    docs = bundle()
    files = {}
    for name, document in docs.items():
        position.save(root / 'delivery' / name, document)
        files[name] = {'path': 'delivery/' + name,
                       'sha256': hashlib.sha256((root / 'delivery' / name).read_bytes()).hexdigest()}
    position.save(root / 'delivery/latest.json', {})
    final = {'delivery': {'available': True, 'files': files},
             'capabilities': {'can_validate_in_unity': True, 'can_execute': False},
             'status': 'unity_pending', 'quality_gates': {}, 'open_issues': [], 'input_binding': {}}
    position.save(root / 'final_result.json', final)
    return {'root': str(root), 'documents': docs, 'source': copy.deepcopy(docs['script.json']), 'final': final}


def camera_view(native):
    view = copy.deepcopy(native['documents']['script.json'][0])
    for event in view['scene']:
        event.update(shot='character', shot_type='中景', shot_blend='cut', Follow=0,
                     **{'current position': [{'character': '甲', 'position': 'PL2'}]})
    return view


class StageRequestTests(unittest.TestCase):
    def test_default_stays_full_and_invalid_stage_is_rejected(self):
        with patch.object(position, 'check_request') as check:
            self.assertEqual('full', stages.validate_request({'scene_id':'MinNan'}))
            check.assert_called_once()
        for value in ('unknown', None, [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                stages.validate_request({'generation_stage': value})

    def test_script_only_does_not_require_native_scene_package(self):
        with patch.object(position, 'check_request', side_effect=AssertionError('must not check')):
            self.assertEqual('script', stages.validate_request({'generation_stage':'script'}))

    def test_downstream_requires_existing_script_and_native_service(self):
        with patch.object(position, 'enabled', return_value=True), patch.object(position, 'check_request'):
            for stage in ('positions','camera'):
                with self.assertRaises(ValueError):
                    stages.validate_request({'generation_stage':stage})
                self.assertEqual(stage, stages.validate_request({'generation_stage':stage,'creative_idea':'甲：你好'}))
        with patch.object(position, 'enabled', return_value=False), self.assertRaises(ValueError):
            stages.validate_request({'generation_stage':'positions','creative_idea':'甲：你好'})

    def test_completed_camera_source_can_be_used_without_input_or_selected_scene(self):
        record = {'sessions':{'123':{'status':'success','files':{'position_bundle':'position.zip'}}}}
        with patch.object(position, 'enabled', return_value=True), patch.object(registry, 'load_registry', return_value=record), \
             patch.object(position, 'check_request', side_effect=AssertionError('must not replan')):
            self.assertEqual('camera', stages.validate_request({'generation_stage':'camera','source_session_id':'123'}))
            with self.assertRaises(ValueError):
                stages.validate_request({'generation_stage':'positions','source_session_id':'123'})

    def test_dispatch_skips_creative_pipeline_for_downstream(self):
        bridge, loader = Bridge(), object()
        with patch.object(stages, 'validate_request', return_value='positions'), \
             patch.object(assets, 'run_asset_stage_pipeline', new_callable=AsyncMock) as partial, \
             patch.object(pipeline, 'run_autogen_pipeline', new_callable=AsyncMock) as full:
            asyncio.run(stages.run_generation_pipeline(bridge,loader,{'generation_stage':'positions'}))
            partial.assert_awaited_once()
            full.assert_not_awaited()


class AssetStagesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / 'outputs'
        self.output.mkdir()
        self.native = delivery(self.root / 'original')
        self.loader = ResourceLoader()
        self.bridge = Bridge()
        for patcher in (patch.object(assets,'OUTPUTS',self.output), patch.object(registry,'REGISTRY_PATH',self.output/'registry.json')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_positions_only_skips_all_camera_calls_and_preserves_approved_bytes(self):
        original = {name:(Path(self.native['root'])/'delivery'/name).read_bytes() for name in position.FILES}
        prepared = [(copy.deepcopy(self.native['documents']['script.json'][0]),'MinNan','',True)]
        with patch.object(assets,'prepare_input',new_callable=AsyncMock,return_value=prepared), \
             patch.object(position,'run_position',return_value=self.native) as planner, \
             patch.object(position,'plan_camera_scene',side_effect=AssertionError('camera must not run')), \
             patch.object(position,'validate_camera_targets',side_effect=AssertionError('no camera to validate')):
            asyncio.run(assets.run_asset_stage_pipeline(self.bridge,self.loader,{'generation_stage':'positions','creative_idea':'source'}))
        planner.assert_called_once()
        result = self.bridge.events[-1]
        self.assertEqual(result['type'],'success')
        self.assertIsNone(result['camera_script_filename'])
        self.assertFalse(list(self.output.glob('camera_script_*')))
        with zipfile.ZipFile(self.output / result['position_files']['position_bundle']) as archive:
            self.assertNotIn('act_001/delivery/camera_script.json',archive.namelist())
            for name, data in original.items():
                self.assertEqual(data,archive.read('act_001/delivery/'+name))
                self.assertEqual(data,(Path(self.native['root'])/'delivery'/name).read_bytes())
        report = position.read(self.output/result['validation_filename'])
        self.assertFalse(report['can_execute'])

    def create_history(self):
        name = 'position_bundle_source.zip'
        with zipfile.ZipFile(self.output/name,'w') as archive:
            root = Path(self.native['root'])
            for path in root.rglob('*'):
                if path.is_file():
                    archive.write(path,'act_001/'+str(path.relative_to(root)))
        registry.register_session('123',{'position_bundle':name},label='原剧本',scene_id='MinNan',act_count=1)
        return name

    def test_camera_reuse_does_not_call_director_or_position_planner(self):
        self.create_history()
        before = (self.output/'position_bundle_source.zip').read_bytes()
        with patch.object(assets,'prepare_input',side_effect=AssertionError('no import')), \
             patch.object(position,'run_position',side_effect=AssertionError('no replan')), \
             patch.object(position,'plan_camera_scene',side_effect=lambda native,*args:camera_view(native)) as camera, \
             patch.object(position,'exported_scene_info',return_value={'regions':[]}), \
             patch('src.cinematography.client.LLMJsonClient',return_value=object()):
            asyncio.run(assets.run_asset_stage_pipeline(self.bridge,self.loader,{'generation_stage':'camera','source_session_id':'123'}))
        camera.assert_called_once()
        result = self.bridge.events[-1]
        self.assertEqual(result['type'],'success')
        document = position.read(self.output/result['camera_script_filename'])
        self.assertEqual('PL2',document['scenes'][0]['events'][0]['target_position'])
        self.assertEqual(before,(self.output/'position_bundle_source.zip').read_bytes())

    def test_changed_script_is_rejected_before_any_camera_call(self):
        self.create_history()
        changed = copy.deepcopy(self.native['documents']['script.json'])
        changed[0]['scene'][0]['content'] = '被改过的对白'
        with patch.object(position,'plan_camera_scene') as camera:
            with self.assertRaisesRegex(ValueError,'绑定的剧本不同'):
                asyncio.run(assets.run_asset_stage_pipeline(self.bridge,self.loader,{'generation_stage':'camera',
                    'source_session_id':'123','creative_idea':json.dumps(changed)}))
            camera.assert_not_called()
        self.assertFalse(list(self.output.glob('camera_script_*')))

    def test_tampered_delivery_hash_and_zip_paths_are_rejected(self):
        self.create_history()
        path = self.output/'position_bundle_source.zip'
        with zipfile.ZipFile(path,'a') as archive:
            archive.writestr('../outside.json','{}')
        with self.assertRaisesRegex(ValueError,'无效路径'):
            assets.load_position_session('123',self.root/'reject')
        self.assertFalse((self.root/'outside.json').exists())
        self.create_history()
        with zipfile.ZipFile(path) as archive:
            rows = {name:archive.read(name) for name in archive.namelist()}
        rows['act_001/delivery/script.json'] = b'[]'
        with zipfile.ZipFile(path,'w') as archive:
            for name,data in rows.items(): archive.writestr(name,data)
        with self.assertRaisesRegex(ValueError,'校验失败'):
            assets.load_position_session('123',self.root/'tampered')

    def test_imported_json_preserves_act_count_and_does_not_create_director(self):
        raw = copy.deepcopy(self.native['documents']['script.json'])
        raw.append(copy.deepcopy(raw[0]))
        params = {'creative_idea':json.dumps(raw),'scene_id':'MinNan','act_count':9}
        with patch.object(position,'scene_directory',return_value=self.root), \
             patch('src.autogen_agents.create_director_agent',side_effect=AssertionError('JSON requires no model')):
            prepared = asyncio.run(assets.prepare_input(self.bridge,self.loader,params))
        self.assertEqual(2,len(prepared))
        self.assertEqual(raw[0]['scene'],prepared[0][0]['scene'])

    def test_failed_planning_does_not_publish_or_register_success(self):
        prepared = [(copy.deepcopy(self.native['documents']['script.json'][0]),'MinNan','',True)]
        with patch.object(assets,'prepare_input',new_callable=AsyncMock,return_value=prepared), \
             patch.object(position,'run_position',side_effect=ValueError('unsolved')):
            with self.assertRaisesRegex(ValueError,'unsolved'):
                asyncio.run(assets.run_asset_stage_pipeline(self.bridge,self.loader,{'generation_stage':'positions','creative_idea':'source'}))
        self.assertFalse(list(self.output.glob('script_*.json')))
        self.assertFalse(registry.load_registry()['sessions'])

    def test_camera_from_script_provisions_positions_once_without_creative_pipeline(self):
        prepared = [(copy.deepcopy(self.native['documents']['script.json'][0]),'MinNan','',True)]
        with patch.object(assets,'prepare_input',new_callable=AsyncMock,return_value=prepared), \
             patch.object(position,'run_position',return_value=self.native) as planner, \
             patch.object(position,'plan_camera_scene',side_effect=lambda native,*args:camera_view(native)) as camera, \
             patch.object(position,'exported_scene_info',return_value={'regions':[]}), \
             patch('src.cinematography.client.LLMJsonClient',return_value=object()):
            asyncio.run(assets.run_asset_stage_pipeline(self.bridge,self.loader,{'generation_stage':'camera','creative_idea':'source'}))
        planner.assert_called_once()
        camera.assert_called_once()
        self.assertEqual('success',self.bridge.events[-1]['type'])
        self.assertTrue(any(event.get('phase')=='camera_dependencies' for event in self.bridge.events))

    def test_native_replan_gets_new_ids_without_mutating_old_bindings(self):
        original = copy.deepcopy(self.native['documents']['script.json'][0])
        source = assets._native_source(original,'NEW')
        self.assertEqual('NEW',source[0]['script_id'])
        self.assertNotIn('blocking_state_id',source[0]['scene'][0])
        self.assertNotIn('blocking_transitions',source[0]['scene'][0])
        self.assertEqual('NEW_E0001',source[0]['scene'][0]['event_id'])
        self.assertEqual('BS1',original['scene'][0]['blocking_state_id'])
        self.assertEqual(original['scene'][0]['content'],source[0]['scene'][0]['content'])


class ScriptOnlyTests(unittest.TestCase):
    def test_frozen_movement_narrative_survives_compilation_and_final_contract(self):
        from src.script_contract import normalize_script, validate_script
        raw = {'scene information':{'who':['甲'],'where':'MinNan','what':'走向门口。'},
               'initial position':[{'character':'甲','position':'Position 1','state':'standing'}],
               'scene':[{'event_id':'A01E0001', 'move':[{'character':'甲','destination':'Position 2'}]}]}
        frozen = [{'event_id':'A01E0001', 'kind':'move','speaker':'','content':'',
                   'move_characters':['甲'],'intent':'甲从天井走向门口，查看外面的火光。'}]
        restored = pipeline._restore_frozen_event_fields(raw, frozen)
        draft = pipeline._normalize_direct_scene(restored, ['甲'], 'MinNan', '测试')
        self.assertNotIn('speaker', draft['scene'][0])
        self.assertNotIn('content', draft['scene'][0])
        self.assertNotIn('intent', draft['scene'][0])
        self.assertEqual(frozen[0]['intent'], draft['scene'][0]['shot_description'])
        loader = ResourceLoader()
        normalized, _ = normalize_script([draft], loader)
        completed = pipeline._complete_script_descriptions(normalized)
        self.assertEqual(frozen[0]['intent'], completed[0]['scene'][0]['shot_description'])
        self.assertTrue(validate_script(completed,loader,act_count=1,character_count=1)['valid'])

    def test_imported_movement_intent_is_not_discarded_or_fabricated_when_missing(self):
        raw = {'scene information':{'who':['甲'],'where':'MinNan','what':'走向门口。'},
               'scene':[{'move':[{'character':'甲','destination':'Position 2'}], 'intent':'甲从天井走向门口。'}]}
        draft = pipeline._normalize_direct_scene(raw, ['甲'], 'MinNan', '测试')
        self.assertEqual('甲从天井走向门口。', draft['scene'][0]['shot_description'])
        raw['scene'][0].pop('intent')
        draft = pipeline._normalize_direct_scene(raw, ['甲'], 'MinNan', '测试')
        with self.assertRaisesRegex(ValueError, '缺少叙事描述'):
            pipeline._complete_script_descriptions([draft])

    def test_compact_import_can_pass_final_contract_without_calling_shot_planning(self):
        from src.script_contract import normalize_script, validate_script
        raw = {'scene information':{'who':['甲'],'where':'MinNan','what':'简短回答。'},
               'scene':[{'speaker':'甲','content':'准备好了。','actions':[]}]}
        loader = ResourceLoader()
        draft = pipeline._normalize_direct_scene(raw, [], 'MinNan', '测试')
        draft, _ = normalize_script([draft],loader)
        self.assertEqual('',draft[0]['scene'][0]['shot_description'])
        completed = pipeline._complete_script_descriptions(draft)
        self.assertEqual('准备好了。',completed[0]['scene'][0]['content'])
        self.assertTrue(validate_script(completed,loader,act_count=1,character_count=1)['valid'])
        self.assertEqual('',draft[0]['scene'][0]['shot_description'])

    def test_script_stage_skips_cinematography_and_performance_and_publishes_only_script_assets(self):
        from contextlib import ExitStack
        from test_script_contract import sample
        draft = sample()
        loader, bridge = ResourceLoader(), Bridge()
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            stack.enter_context(patch.object(pipeline,'OUTPUT_ROOT',root))
            stack.enter_context(patch.object(registry,'REGISTRY_PATH',root/'registry.json'))
            for name in ('create_treatment_agent','create_meeting_summary_agent','create_critic_agent','create_dialogue_agent','create_director_agent'):
                stack.enter_context(patch.object(pipeline,name,return_value=object()))
            stack.enter_context(patch.object(pipeline,'_build_direct_draft',new_callable=AsyncMock,return_value=draft))
            stack.enter_context(patch.object(pipeline,'_enforce_contract',new_callable=AsyncMock,return_value=(draft,{'valid':True,'errors':[],'warnings':[]})))
            stack.enter_context(patch.object(pipeline,'_generate_script_title',new_callable=AsyncMock,return_value='测试剧本'))
            stack.enter_context(patch.object(pipeline,'validate_script',side_effect=lambda *a,**k:{'valid':True,'errors':[],'warnings':[]}))
            cinema = stack.enter_context(patch.object(pipeline,'run_cinematography_pipeline',side_effect=AssertionError('must not run')))
            performance = stack.enter_context(patch.object(pipeline, 'run_performance_pipeline', side_effect=AssertionError('must not run')))
            generator = stack.enter_context(patch.object(pipeline,'ScriptJSONGenerator')).return_value
            generator.generate_final_json.return_value = draft
            generator.export_to_file.side_effect = lambda data,path,*args:Path(path).write_text(json.dumps(data))
            asyncio.run(pipeline.run_autogen_pipeline(bridge,loader,{'generation_stage':'script',
                'direct_mode':True,'scene_id':'MinNan','act_count':1,'required_character_count':1,'creative_idea':'A：你来了。'}))
            cinema.assert_not_called()
            performance.assert_not_called()
            result = bridge.events[-1]
            self.assertEqual('success',result['type'])
            self.assertIsNone(result['camera_script_filename'])
            self.assertIsNone(result['position_plan_filename'])
            self.assertFalse(list(root.glob('position_*')))
            self.assertTrue((root/result['filename']).is_file())
            self.assertTrue((root/result['actors_profile_filename']).is_file())


if __name__ == '__main__':
    unittest.main()
