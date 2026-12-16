import asyncio
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import httpx
from openai import APIConnectionError

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
from src import character_generation as cast, generation_stages, generation_jobs, registry
from src.resource_loader import ResourceLoader


def character(name, model='MODEL'):
    row = {key:'' for key in cast.FIELDS}
    row.update(name=name,gender='男',background='在古厝长大，喜欢与家人交谈并分享故乡故事。',
               important_relationships=[{'object':'家人','relationship':'亲属'}],gameobject_name=model)
    return row


def response(rows=None, *, content=None, finish='stop', reasoning=''):
    if content is None:
        content=json.dumps({'characters':rows},ensure_ascii=False)
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish,
        message=SimpleNamespace(content=content,reasoning_content=reasoning,refusal=None))],
        usage=SimpleNamespace(prompt_tokens=100,completion_tokens=300,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=100)))


class FakeClient:
    base_url='https://open.bigmodel.cn/api/paas/v4/'

    def __init__(self, outputs):
        self.outputs=iter(outputs)
        self.requests=[]
        self.chat=SimpleNamespace(completions=self)

    def create(self, **kwargs):
        self.requests.append(kwargs)
        item=next(self.outputs)
        if isinstance(item,Exception): raise item
        return item


class CharacterParseTests(unittest.TestCase):
    def test_complete_envelope_array_and_fence_are_supported(self):
        row=character('甲')
        row['background']='保存文字中的 ] 和 [，不能把内部括号误当成数组边界。'
        for raw in (json.dumps({'characters':[row]}),json.dumps([row]),'```json\n'+json.dumps([row])+'\n```'):
            parsed=cast.parse_characters(raw,1,['甲'],set(),{'MODEL'})
            self.assertEqual(row,parsed[0])

    def test_last_relationship_bracket_cannot_hide_truncated_outer_json(self):
        raw=json.dumps({'characters':[character('甲'),character('乙')]})
        truncated=raw[:raw.rfind(']')]
        with self.assertRaises(cast.CharacterOutputError):
            cast.parse_characters(truncated,2,[],set(),{'MODEL'})

    def test_wrong_counts_duplicates_fixed_names_and_models_are_rejected(self):
        cases=[([character('甲')],2,[],set(),{'MODEL'}),
               ([character('甲'),character('甲')],2,[],set(),{'MODEL'}),
               ([character('甲')],1,['乙'],set(),{'MODEL'}),
               ([character('甲')],1,[],{'甲'},{'MODEL'}),
               ([character('甲','FAKE')],1,[],set(),{'MODEL'})]
        for rows,count,names,forbidden,models in cases:
            with self.subTest(names=names,forbidden=forbidden,models=models),self.assertRaises(cast.CharacterOutputError):
                cast.parse_characters(json.dumps({'characters':rows}),count,names,forbidden,models)

    def test_empty_model_library_does_not_publish_invented_model(self):
        rows=cast.parse_characters(json.dumps([character('甲','invented')]),1,[],set(),set())
        self.assertEqual('',rows[0]['gameobject_name'])

    def test_registered_character_uses_its_own_model_even_if_another_valid_model_was_returned(self):
        raw=json.dumps([character('霓虹','TR_service')])
        rows=cast.parse_characters(raw,1,['霓虹'],set(),{'neon','TR_service'}, {'霓虹':'neon'})
        self.assertEqual('neon',rows[0]['gameobject_name'])

    def test_registered_models_do_not_override_invented_character_names(self):
        rows=cast.parse_characters(json.dumps([character('新角色','TR_service')]),1,[],set(),
                                   {'neon','TR_service'}, {'霓虹':'neon'})
        self.assertEqual('TR_service',rows[0]['gameobject_name'])


class CharacterServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.loader=ResourceLoader()
        self.model=next(item.gameobject_name for item in self.loader.characters if item.gameobject_name)
        self.params={'scene_id':'MinNan','character_count':4,
                     'partial_characters':[{'name':name} for name in ('甲','乙','丙','丁')]}
        self.patches=[patch('src.character_generation.time.sleep'),
            patch.dict('os.environ',{'MODEL':'glm-5.3-flash','FALLBACK_MODEL':'glm-5.3-flash'})]
        for item in self.patches:
            item.start();self.addCleanup(item.stop)

    def rows(self,*names):
        return [character(name,self.model) for name in names]

    def test_only_failed_batch_retries_and_verified_checkpoint_keeps_all_roles(self):
        client=FakeClient([response(self.rows('甲','乙')),response(content=''),response(self.rows('丁','丙'))])
        checkpoint=self.root/'validated.json'
        with self.assertLogs(cast.logger,level='INFO') as logs:
            rows,model=cast.generate_characters(self.loader,self.params,client=client,checkpoint=checkpoint)
        self.assertEqual(['甲','乙','丙','丁'],[row['name'] for row in rows])
        self.assertEqual(3,len(client.requests))
        self.assertEqual(4,json.loads(checkpoint.read_text())['completed'])
        self.assertIn('finish_reason=stop','\n'.join(logs.output))
        self.assertIn('reasoning_tokens=100','\n'.join(logs.output))
        self.assertNotIn('故乡故事','\n'.join(logs.output))
        for request in client.requests:
            self.assertEqual({'type':'json_object'},request['response_format'])
            self.assertGreaterEqual(request['max_tokens'],16384)
            self.assertEqual('low',request['extra_body']['reasoning_effort'])
            self.assertEqual({'type':'enabled'},request['extra_body']['thinking'])
        self.assertIn('甲',client.requests[-1]['messages'][1]['content'])

    def test_truncation_flag_retries_even_if_visible_json_looks_complete(self):
        self.params.update(character_count=1,partial_characters=[{'name':'甲'}])
        client=FakeClient([response(self.rows('甲'),finish='length'),response(self.rows('甲'))])
        rows,_=cast.generate_characters(self.loader,self.params,client=client)
        self.assertEqual(1,len(rows));self.assertEqual(2,len(client.requests))

    def test_generated_neon_always_binds_registered_model_for_content_and_reasoning_json(self):
        self.params.update(scene_id='LotusTown',character_count=1,partial_characters=[{'name':'霓虹'}])
        wrong=character('霓虹',self.model)
        for reasoning in (False,True):
            with self.subTest(reasoning=reasoning):
                reply=response(content='',reasoning=json.dumps({'characters':[wrong]})) if reasoning else response([wrong])
                client=FakeClient([reply])
                rows,_=cast.generate_characters(self.loader,self.params,client=client)
                self.assertEqual('neon',rows[0]['gameobject_name'])
                self.assertEqual(1,len(client.requests))

    def test_only_standalone_complete_reasoning_json_can_be_recovered(self):
        self.params.update(character_count=1,partial_characters=[{'name':'甲'}])
        raw=json.dumps({'characters':self.rows('甲')})
        client=FakeClient([response(content='',reasoning=raw)])
        rows,_=cast.generate_characters(self.loader,self.params,client=client)
        self.assertEqual('甲',rows[0]['name'])
        self.assertEqual(1,len(client.requests))
        client=FakeClient([response(content='',reasoning='分析中：'+raw)]*3)
        with self.assertRaisesRegex(RuntimeError,'3 次尝试'):
            cast.generate_characters(self.loader,self.params,client=client)
        self.assertEqual(3,len(client.requests))

    def test_unknown_network_outcome_is_not_resubmitted_and_prior_batch_is_saved(self):
        error=APIConnectionError(request=httpx.Request('POST','https://provider.invalid'))
        client=FakeClient([response(self.rows('甲','乙')),error])
        checkpoint=self.root/'partial.json'
        with self.assertRaisesRegex(RuntimeError,'未自动重复提交'):
            cast.generate_characters(self.loader,self.params,client=client,checkpoint=checkpoint)
        self.assertEqual(2,len(client.requests))
        self.assertEqual(2,json.loads(checkpoint.read_text())['completed'])

    def test_quota_fallback_uses_model_specific_request_options(self):
        client=FakeClient([RuntimeError('429 quota'),response(self.rows('甲'))])
        _,model=cast.create_completion_with_fallback(client,'glm-5.3-flash','other-model',messages=[],max_tokens=8000)
        self.assertEqual('other-model',model)
        self.assertIn('extra_body',client.requests[0])
        self.assertNotIn('extra_body',client.requests[1])

    def test_validation_and_stage_dispatch_do_not_call_native_position_service(self):
        for params in ({'character_count':0},{'character_count':True},{'character_count':11},
                       {'partial_characters':[{'name':'甲'},{'name':'甲'}]}, {'partial_characters':['bad']}):
            with self.subTest(params=params),self.assertRaises(ValueError):cast.validate_request(params)
        with patch('src.position_integration.check_request',side_effect=AssertionError('not needed')):
            self.assertEqual('characters',generation_stages.validate_request({'generation_stage':'characters','character_count':2}))

    def test_pipeline_only_publishes_after_all_batches_pass_and_registers_download(self):
        from test_generation_stages import Bridge
        bridge=Bridge()
        with patch.object(cast,'OUTPUTS',self.root),patch.object(registry,'REGISTRY_PATH',self.root/'registry.json'), \
             patch.object(cast,'generate_characters',return_value=(self.rows('甲','乙'),'model')):
            asyncio.run(cast.run_character_pipeline(bridge,self.loader,{'scene_id':'MinNan','character_count':2},job_directory=self.root))
            result=bridge.events[-1]
            self.assertEqual('characters',result['generation_stage'])
            self.assertEqual(2,len(json.loads((self.root/result['filename']).read_text())))
            self.assertIn('characters',registry.load_registry()['sessions'][result['session_id']]['files'])
        with patch.object(cast,'OUTPUTS',self.root/'failed'),patch.object(cast,'generate_characters',side_effect=RuntimeError('invalid JSON')):
            with self.assertRaises(RuntimeError):asyncio.run(cast.run_character_pipeline(Bridge(),self.loader,self.params))
            self.assertFalse((self.root/'failed').exists())

    def test_duplicate_durable_submission_does_not_start_another_worker(self):
        with patch.object(generation_jobs,'JOBS',self.root/'jobs'),patch.object(registry,'REGISTRY_PATH',self.root/'registry.json'), \
             patch.object(generation_jobs,'alive',return_value=True),patch.object(generation_jobs.subprocess,'Popen') as worker:
            worker.return_value.pid=123
            params={**self.params,'generation_stage':'characters'}
            first=generation_jobs.submit('same-cast-request',params)
            second=generation_jobs.submit('same-cast-request',params)
            self.assertEqual(first['session_id'],second['session_id'])
            self.assertEqual(1,worker.call_count)
            with self.assertRaises(ValueError):generation_jobs.submit('same-cast-request',{**params,'creative_idea':'different'})
            self.assertEqual(1,worker.call_count)

    def test_legacy_endpoint_keeps_compatible_success_and_rejects_bad_input(self):
        import app
        with app.app.test_client() as client,patch.object(app,'_output_dir',self.root), \
             patch.object(cast,'generate_characters',return_value=(self.rows('甲','乙'),'model')) as generate:
            result=client.post('/api/generate_characters',json={'scene_id':'MinNan','character_count':2})
            self.assertEqual(200,result.status_code)
            self.assertTrue(result.json['success'])
            self.assertTrue((self.root/result.json['filename']).exists())
            generate.reset_mock()
            self.assertEqual(400,client.post('/api/generate_characters',json={'character_count':-1}).status_code)
            generate.assert_not_called()


if __name__=='__main__':unittest.main()
