"""Offline boundary tests: no PDF download, model requests or bank callbacks."""
import asyncio
import copy
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def business(number='1', task='T1'):
    return dict(bsnEvtId='B'+number, userNo='U1', taskId=task,
                replyImageUrl='/NCPC/NCPCFILE/20260729/test/file.pdf', prcsStage='放款', aspdNm='产品甲')


def workflow_result(data):
    leaf = dict(itemType='MATERIAL', productName='产品甲', materialName='[产品甲]营业执照',
                sourceSystem='上银办', policyBasis='', publishDate='2026年',
                publishDepartment='上海银行', applicability='APPLICABLE', requirement='')
    tree = dict(productName='产品甲', categories=[dict(categoryId='1', categoryName='基本资料',
                children=[dict(categoryId='1.1', categoryName='主体资料', children=[],
                               materials=[copy.deepcopy(leaf)])], materials=[leaf])])
    return dict(**{k: data[k] for k in ('bsnEvtId','userNo','taskId')}, message='生成完成',
            data=dict(generatedAt='2026-11-02T00:00:00+00:00', total=2,
                      products=[dict(extractedProductName='产品甲',productName='产品甲',
                                     checklistFileName='产品甲材料清单.docx')], items=[tree]))


def workflow_outputs(data):
    from gateway.material_tree import iter_materials
    from gateway.result_format import build_callback
    result = workflow_result(data)
    flat = build_callback(data['taskId'], 'DONE', result['data']['generatedAt'],
                          iter_materials(result['data']['items']))
    return dict(result=result, callbackResult=flat)


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertIsNotNone(importlib.util.find_spec('gateway.main'), 'gateway not implemented')
        from gateway.store import TaskStore
        self.directory = tempfile.TemporaryDirectory()
        self.store = TaskStore(Path(self.directory.name))
        self.addCleanup(self.directory.cleanup)

    async def spin(self, predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(0.001)

    async def test_five_active_sixth_waits_and_queue_survives_reopen(self):
        from gateway.worker import TaskWorker
        gates, started, sent = {}, [], []
        async def run(record):
            key = record['generationId']
            started.append(record['taskId'])
            await gates[key].wait()
            return workflow_outputs(record['businessData'])
        for n in range(6):
            row = self.store.accept(business(str(n), 'T'+str(n)))
            gates[row['generationId']] = asyncio.Event()
        # The queue is durable; the new object reads the same SQLite database.
        from gateway.store import TaskStore
        self.store = TaskStore(Path(self.directory.name))
        worker = TaskWorker(self.store, run, sent.append)
        worker.start()
        try:
            await self.spin(lambda: len(started)==5)
            self.assertEqual(started, [f'T{n}' for n in range(5)])
            self.assertEqual(self.store.counts(), {'PENDING':1,'PROCESSING':5})
            next(iter(gates.values())).set()
            await self.spin(lambda: len(started)==6)
            for gate in gates.values():
                gate.set()
            await self.spin(lambda: len(sent)==6)
            self.assertEqual([m['itemId'] for m in sent[0]['result']['items'][0]['categories'][0]['children'][0]['materials']], ['R0001'])
            self.assertEqual(sent[0]['result']['items'][0]['categories'][0]['materials'][0]['itemId'], 'R0002')
        finally:
            await worker.stop()

    async def test_old_run_continues_but_only_latest_failure_is_sent(self):
        from gateway.worker import TaskWorker
        from gateway.client import WorkflowError
        old_gate, new_gate = asyncio.Event(), asyncio.Event()
        started, finished, sent = [], [], []
        async def run(record):
            task = record['taskId']
            started.append(task)
            await (old_gate if task=='OLD' else new_gate).wait()
            finished.append(task)
            if task=='NEW':
                raise WorkflowError('最新批复下载失败')
            return workflow_outputs(record['businessData'])
        self.store.accept(business(task='OLD'))
        worker = TaskWorker(self.store, run, sent.append)
        worker.start()
        try:
            await self.spin(lambda: started==['OLD'])
            self.store.accept(business(task='NEW'))
            worker.notify()
            await self.spin(lambda: len(started)==2)
            new_gate.set()
            await self.spin(lambda: len(sent)==1)
            old_gate.set()
            await self.spin(lambda: len(finished)==2)
            await asyncio.sleep(0.01)
            self.assertEqual([r['taskId'] for r in sent], ['NEW'])
            self.assertEqual(sent[0]['status'], 'FAILED')
        finally:
            await worker.stop()

    async def test_same_number_resubmission_and_restart_keep_latest_generation(self):
        first = self.store.accept(business())
        second = self.store.accept(business())
        self.assertNotEqual(first['generationId'], second['generationId'])
        self.assertFalse(self.store.is_latest(first['generationId']))
        self.assertTrue(self.store.is_latest(second['generationId']))
        recovered = self.store.recover_interrupted()
        self.assertEqual(len(recovered), 2)
        self.assertEqual([r['generationId'] for r in recovered if self.store.is_latest(r['generationId'])],
                         [second['generationId']])
        self.assertEqual(self.store.recover_interrupted(), [])

    async def test_callback_rechecks_latest_before_network_and_keeps_bank_headers(self):
        from gateway.callback import TaskCallback
        requests = []
        async def receive(request):
            requests.append(request)
            return httpx.Response(500)
        row = self.store.accept(business())
        row.update(status='FAILED', reason='下载失败')
        async with TaskCallback(self.store, transport=httpx.MockTransport(receive)) as callback:
            callback.notify(row)
            latest = self.store.accept(business(task='NEW'))
            latest.update(status='FAILED', reason='新任务失败')
            callback.notify(latest)
        self.assertEqual(len(requests), 1)
        body = json.loads(requests[0].content)
        self.assertEqual(body['taskId'], 'NEW')
        self.assertIs(type(body['taskStCd']), int)
        self.assertEqual(body['taskStCd'], 2)
        self.assertNotIn('taskStatus', body)
        self.assertEqual(body['errorMsg'], '新任务失败')
        self.assertEqual(body['paramsJson'], '[]')
        self.assertNotIn('checkListItems', body)
        self.assertEqual(requests[0].headers['g-svc-cd'], '152517942')
        self.assertNotEqual(requests[0].headers['g-cnsm-side-srl-id'], requests[0].headers['g-fullchnl-srl-id'])
        self.assertNotIn('data', body)

    async def test_success_callback_formats_only_the_outgoing_materials(self):
        from gateway.callback import TaskCallback
        from gateway.material_tree import iter_materials
        from gateway.result_format import build_callback
        from gateway.worker import validate_outputs

        record = self.store.accept(business())
        self.store.claim()
        result = workflow_result(record)
        first, second = iter_materials(result['data']['items'])
        first.update(materialName='[产品甲]一级目录-营业执照（原件）', publishDate='2026-09-29',
                     sourceSystem='系统.A。', policyBasis='条款 "一"\n附件\\清单', publishDepartment='发布。部门.')
        second.update(materialName='[产品甲][核查]名称[产品甲]', publishDate='2026-09-30 11:22:33',
                      sourceSystem='无句号', publishDepartment='部门。 ')
        callback_body = build_callback(record['taskId'], 'DONE', result['data']['generatedAt'],
                                       iter_materials(result['data']['items']))
        generated_at = callback_body['generatedAt']
        callback_body['generatedAt'] = generated_at.replace('T', ' ', 1)
        for item in callback_body['checkListItems']:
            item['publishDate'] = item['publishDate'].replace('T', ' ', 1)
        stored, checked = validate_outputs(record, dict(result=result, callbackResult=callback_body))
        saved = self.store.finish(record['generationId'], result=stored)
        original = copy.deepcopy(checked)
        requests = []

        def receive(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200)

        async with TaskCallback(self.store, transport=httpx.MockTransport(receive)) as callback:
            await callback.send(dict(saved, callbackResult=checked))
        expected = copy.deepcopy(original)
        expected['checkListItems'][0].update(
            materialName='一级目录-营业执照（原件）', publishDate='2026-09-29',
            sourceSystem='系统.A', publishDepartment='发布。部门')
        expected['checkListItems'][1].update(materialName='[核查]名称[产品甲]',
                                             publishDate='2026-09-30', publishDepartment='部门 ')
        sent, = requests
        self.assertNotIn('checkListItems', sent)
        self.assertNotIn('taskStatus', sent)
        self.assertIs(type(sent['taskStCd']), int)
        self.assertIn('营业执照', sent['paramsJson'])
        self.assertEqual(json.loads(sent.pop('paramsJson')), expected.pop('checkListItems'))
        del expected['taskStatus']
        self.assertEqual(sent, dict(expected, generatedAt=generated_at, taskStCd=1))
        self.assertEqual(checked, original)
        self.assertEqual(self.store.get(record['generationId'])['result'], stored)

    async def test_callback_retries_body_disconnect_using_same_request(self):
        from gateway.callback import TaskCallback

        class BrokenBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'partial'
                raise httpx.ReadError('disconnected')

        seen = []

        async def receive(request):
            seen.append(request)
            if request.url.host == 'primary.test':
                return httpx.Response(200, stream=BrokenBody())
            return httpx.Response(200)

        async with TaskCallback(self.store, callback_url='http://primary.test/cp http://backup.test/cp',
                                transport=httpx.MockTransport(receive)) as callback:
            await callback.send(dict(taskId='T1', status='FAILED', reason='测试'), check_latest=False)
        self.assertEqual([request.url.host for request in seen], ['primary.test', 'backup.test'])
        self.assertEqual(seen[0].content, seen[1].content)
        self.assertEqual(seen[0].headers['g-fullchnl-srl-id'], seen[1].headers['g-fullchnl-srl-id'])
        self.assertEqual(json.loads(seen[1].content)['paramsJson'], '[]')
        self.assertEqual(json.loads(seen[1].content)['taskStCd'], 2)

    async def test_empty_output_retry_reuses_the_prepared_image(self):
        from gateway.config import Settings
        from gateway.main import create_app

        pdf = b'%PDF-1.7\nexample'
        seen, workflow_requests = [], []

        async def upstream(request):
            seen.append((request.method, request.url.host))
            if request.url.host in ('images-a.test', 'images-b.test'):
                self.assertEqual(request.url.params['au'], 'shared-au')
                self.assertTrue(request.url.path.endswith('/20260729/test/file.pdf'))
                if request.url.host == 'images-a.test':
                    raise httpx.ReadTimeout('image primary timed out')
                return httpx.Response(200, content=pdf)
            workflow_requests.append(request.content)
            payload = json.loads(json.loads(request.content)['InputData'])
            self.assertEqual(set(payload), {'businessData'})
            data = json.loads(payload['businessData'])
            self.assertTrue(data['replyImageUrl'].startswith('http://gateway.test/v1/task-images/'))
            for _ in range(2):
                image = await workflow_http.get(data['replyImageUrl'])
                self.assertEqual((image.status_code, image.content), (200, pdf))
            image_urls.append(data['replyImageUrl'])
            if len(image_urls) == 1:
                return httpx.Response(200, json={'runId': 'RUN1', 'output': 'null'})
            return httpx.Response(200, json={'runId': 'RUN2', 'output': json.dumps(workflow_outputs(data))})

        callbacks, image_urls = [], []

        async def receive_callback(request):
            callbacks.append(json.loads(request.content))
            return httpx.Response(200)

        config = Settings(storage_root=Path(self.directory.name), api_url='http://hiagent.test/sync', api_key='key',
                          image_platform_download_base_url='http://images-a.test/a http://images-b.test/b',
                          image_platform_au='shared-au', image_platform_gateway_url='http://gateway.test')
        app = create_app(config, workflow_transport=httpx.MockTransport(upstream),
                         callback_transport=httpx.MockTransport(receive_callback))
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as workflow_http:
            response = await workflow_http.post('http://gateway.test/api/v1/tasks', json=business())
            self.assertEqual(response.status_code, 200)
            await self.spin(lambda: len(callbacks) == 1)
            self.assertEqual(callbacks[0]['taskStCd'], 1)
            self.assertEqual((await workflow_http.get(image_urls[0])).status_code, 404)
        self.assertEqual(seen, [('GET', 'images-a.test'), ('GET', 'images-b.test'),
                                ('POST', 'hiagent.test'), ('POST', 'hiagent.test')])
        self.assertEqual(workflow_requests[0], workflow_requests[1])

    async def test_uat_material_names_survive_the_full_gateway_callback(self):
        from gateway.config import Settings
        from gateway.main import create_app

        task = dict(business(), cstNm='甲公司')
        pdf = b'%PDF-1.7\nexample'
        publish_date = '2026-12-10T00:00:00'
        existing = dict(materialName='借款人-放款资料-保险保单（甲公司）（放款前须提供原件）',
                        materialOwner='甲公司（借款人）', sourceSystem='GRC', policyBasis='原制度依据',
                        publishDate=publish_date, publishDepartment='上海银行')
        supplement = dict(materialName='借款人-产品专项及补充材料-评估报告（如涉及抵押，须提供评估报告）',
                          materialOwner='', sourceSystem='批复决议', policyBasis='',
                          publishDate=publish_date, publishDepartment='上海银行')
        result = workflow_result(task)
        product = result['data']['items'][0]
        product.pop('productName')
        result['data']['products'][0].pop('productName')
        result['data']['generatedAt'] = '2026-12-10T00:00:00+00:00'
        product['categories'] = [
            dict(categoryId='1', categoryName='放款资料', children=[], materials=[
                dict(existing, itemType='MATERIAL', applicability='APPLICABLE',
                     requirement='放款前须提供原件', publishDate=publish_date.replace('T', ' '))]),
            dict(categoryId='2', categoryName='产品专项及补充材料', materials=[], children=[
                dict(categoryId='2.1', categoryName='批复要求', children=[], materials=[
                    dict(supplement, itemType='MATERIAL', applicability='APPLICABLE',
                         requirement='如涉及抵押，须提供评估报告', publishDate=publish_date.replace('T', ' '))])]),
        ]
        output = dict(result=result, callbackResult=dict(taskId=task['taskId'], taskStatus='DONE',
                      generatedAt='2026-12-10T08:00:00', errorMsg='', checkListItems=[existing, supplement]))
        calls, callbacks = [], []

        async def upstream(request):
            calls.append((request.method, request.url.host))
            if request.url.host == 'images.test':
                return httpx.Response(200, content=pdf)
            payload = json.loads(json.loads(request.content)['InputData'])
            data = json.loads(payload['businessData'])
            self.assertEqual((data['taskId'], data['cstNm']), (task['taskId'], '甲公司'))
            image = await client.get(data['replyImageUrl'])
            self.assertEqual((image.status_code, image.content), (200, pdf))
            return httpx.Response(200, json=dict(runId='UAT-1', status='success',
                                  output=json.dumps(output, ensure_ascii=False)))

        def receive_callback(request):
            callbacks.append(json.loads(request.content))
            return httpx.Response(200)

        settings = Settings(storage_root=Path(self.directory.name), api_url='http://hiagent.test/sync',
                            api_key='test', callback_url='http://cp.test/callback',
                            image_platform_download_base_url='http://images.test/download http://images-backup.test/download',
                            image_platform_au='test', image_platform_gateway_url='http://gateway.test')
        app = create_app(settings, workflow_transport=httpx.MockTransport(upstream),
                         callback_transport=httpx.MockTransport(receive_callback))
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
            response = await client.post('http://gateway.test/api/v1/tasks', json=task)
            self.assertEqual(response.status_code, 200)
            await self.spin(lambda: len(callbacks) == 1)
        self.assertEqual(calls, [('GET', 'images.test'), ('POST', 'hiagent.test')])
        callback, = callbacks
        materials = json.loads(callback.pop('paramsJson'))
        self.assertEqual(callback, dict(taskId=task['taskId'], taskStCd=1, generatedAt='2026-12-10T08:00:00',
                                       errorMsg=''))
        self.assertEqual(materials, [dict(item, publishDate='2026-12-10') for item in (existing, supplement)])

    async def test_empty_workflow_retries_send_only_the_final_outcome(self):
        from gateway.config import Settings
        from gateway.main import create_app
        from gateway.result_format import build_callback

        message = '请核查产品是否在产品库中，若在请重新生成，大模型存在波动。'
        cases = (
            (('no_materials', 'empty', 'no_materials'), 2, message),
            (('empty', 'no_materials', 'empty'), 2, message),
            (('no_materials', 'success'), 1, ''),
            (('empty', 'platform_failed'), 2, 'HiAgent 工作流未成功完成（failed）'),
            (('empty', 'invalid_no_materials'), 2, '工作流双格式结果无效或不一致'),
            (('empty', 'other_business_error'), 2, 'Word 或话术结果合并失败'),
        )
        for index, (sequence, task_status, error_message) in enumerate(cases):
            with self.subTest(sequence=sequence):
                task = business(task=f'RETRY-{index}')
                submitted, callbacks = [], []

                def upstream(request):
                    submitted.append(request.content)
                    attempt = len(submitted)
                    case = sequence[attempt - 1]
                    payload = {'runId': f'RUN-{attempt}', 'status': 'success', 'output': 'null'}
                    if case == 'platform_failed':
                        payload['status'] = 'failed'
                    elif case == 'success':
                        payload['output'] = json.dumps(workflow_outputs(task))
                    elif case in ('no_materials', 'invalid_no_materials', 'other_business_error'):
                        reason = 'Word 或话术结果合并失败' if case == 'other_business_error' else '未生成适用材料'
                        result = {key: task[key] for key in ('bsnEvtId', 'userNo', 'taskId')}
                        result.update(status='FAILED', reason=reason)
                        flat = build_callback(task['taskId'], 'FAILED', f'2026-12-08T10:00:0{attempt}',
                                              error_msg=reason)
                        if case == 'invalid_no_materials':
                            flat['errorMsg'] = '不一致'
                        payload['output'] = json.dumps(dict(result=result, callbackResult=flat))
                    return httpx.Response(200, json=payload)

                def receive_callback(request):
                    callbacks.append(json.loads(request.content))
                    return httpx.Response(200)

                config = Settings(storage_root=Path(self.directory.name), api_url='http://hiagent.test/sync',
                                  api_key='key')
                app = create_app(config, workflow_transport=httpx.MockTransport(upstream),
                                 callback_transport=httpx.MockTransport(receive_callback))
                async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app)) as http:
                    with self.assertLogs('material_service', level='INFO') as log:
                        self.assertEqual((await http.post('http://gateway.test/api/v1/tasks', json=task)).status_code, 200)
                        await self.spin(lambda: len(callbacks) == 1)
                self.assertEqual(len(submitted), len(sequence))
                self.assertEqual(len(set(submitted)), 1)
                callback, = callbacks
                self.assertEqual((callback['taskId'], callback['taskStCd'], callback['errorMsg']),
                                 (task['taskId'], task_status, error_message))
                if task_status == 2:
                    self.assertEqual(callback['paramsJson'], '[]')
                if len(sequence) == 3 and sequence[-1] == 'no_materials':
                    self.assertEqual(callback['generatedAt'], '2026-12-08T10:00:03')
                for attempt in range(1, len(sequence) + 1):
                    self.assertTrue(any(f'attempt={attempt} ' in line and f'workflow_run_id="RUN-{attempt}"' in line
                                        for line in log.output))

    async def test_workflow_has_one_budget_and_leaves_time_for_failure_callback(self):
        from gateway.config import Settings
        from gateway.main import create_app

        attempts = []

        async def upstream(request):
            attempts.append(request.content)
            if len(attempts) == 1:
                return httpx.Response(200, json={'runId': 'RUN1', 'output': None})
            await asyncio.Event().wait()

        callbacks = []

        async def receive_callback(request):
            callbacks.append(json.loads(request.content))
            return httpx.Response(200)

        config = Settings(storage_root=Path(self.directory.name), api_url='http://hiagent.test/sync',
                          api_key='key', read_timeout=0.2)
        app = create_app(config, workflow_transport=httpx.MockTransport(upstream),
                         callback_transport=httpx.MockTransport(receive_callback))
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http:
            with self.assertLogs('material_service', level='INFO') as log:
                self.assertEqual((await http.post('http://gateway.test/api/v1/tasks', json=business())).status_code, 200)
                await self.spin(lambda: len(callbacks) == 1)
        self.assertEqual(callbacks[0]['errorMsg'], 'HiAgent 请求超时')
        self.assertEqual(callbacks[0]['taskStCd'], 2)
        self.assertEqual(len(attempts), 2)
        self.assertTrue(any('queue_ms=' in line and 'taskId="T1"' in line for line in log.output))
        self.assertTrue(any('任务处理阶段失败' in line and 'TimeoutError' in line for line in log.output))

    async def test_business_data_object_uses_the_same_task_contract(self):
        from gateway.config import Settings
        from gateway.main import create_app
        from gateway.store import TaskStore

        started, callbacks = [], []
        async def run(record):
            started.append(record['businessData'])
            return workflow_outputs(record['businessData'])

        def receive(request):
            callbacks.append(json.loads(request.content))
            return httpx.Response(200)

        app = create_app(Settings(storage_root=Path(self.directory.name)), run_workflow=run,
                         callback_transport=httpx.MockTransport(receive))
        prefix = '/material-checklist'
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app, root_path=prefix)
            async with httpx.AsyncClient(transport=transport, base_url='http://gateway') as client:
                for route in ('/api/v1/tasks', prefix + '/api/v1/tasks'):
                    with self.subTest(route=route):
                        payload = dict(business(task='T1114'), aspdNm='', ctrAspdNm='产品甲',
                                       payoutList=[], subcontractList=[])
                        rejected = await client.post(route, json={'businessData': payload})
                        self.assertEqual(rejected.status_code, 200)
                        message = '参数 aspdNm 缺失，无法创建任务。'
                        self.assertEqual(rejected.json(), dict(bsnEvtId='B1', userNo='U1',
                                                               taskId='T1114', autoReply=message))
                        await self.spin(lambda: len(callbacks) == 1)
                        sent = callbacks.pop()
                        self.assertEqual(sent['taskId'], 'T1114')
                        self.assertEqual(sent['taskStCd'], 2)
                        self.assertEqual(sent['errorMsg'], message)
                        self.assertEqual(sent['paramsJson'], '[]')
                        self.assertEqual(TaskStore(Path(self.directory.name)).counts(), {})
                        self.assertEqual(started, [])
                invalid = await client.post(prefix + '/api/v1/tasks',
                                            json={'businessData': dict(payload, userNo=123)})
                self.assertEqual(invalid.status_code, 422)
                unwrapped = dict(payload, aspdNm='产品甲')
                created = await client.post(prefix + '/api/v1/tasks', json={'businessData': unwrapped})
                self.assertEqual(created.status_code, 200)
                self.assertEqual(created.json()['autoReply'], 'task created')
                await self.spin(lambda: len(callbacks) == 1)
                self.assertEqual(started, [unwrapped])
                self.assertEqual(callbacks[0]['taskStCd'], 1)

    async def test_create_accepts_without_pdf_network_and_invalid_input_does_not_replace(self):
        from gateway.main import create_app
        from gateway.config import Settings
        started, gate = [], asyncio.Event()
        callbacks = []
        callback_url = "https://cp.example.test/v2/callback"

        def receive(request):
            callbacks.append((str(request.url), json.loads(request.content)))
            return httpx.Response(200)
        async def run(record):
            started.append(record)
            await gate.wait()
            return workflow_outputs(record['businessData'])
        app = create_app(Settings(storage_root=Path(self.directory.name), api_key='test',
                                  api_url='http://unused/v1', callback_url=callback_url), run_workflow=run,
                         callback_transport=httpx.MockTransport(receive))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://gateway') as client:
                response = await client.post('/api/v1/tasks', json=business())
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {'bsnEvtId': 'B1', 'userNo': 'U1',
                                                   'taskId': 'T1', 'autoReply': 'task created'})
                await self.spin(lambda:len(started)==1)
                generation = started[0]['generationId']
                bad = await client.post('/api/v1/tasks', json=business(task='BAD')|{'taskId':''})
                self.assertEqual(bad.status_code, 422)
                incomplete = business(task='INCOMPLETE')
                del incomplete['aspdNm']
                incomplete.update(userNo=None, prcsStage='  ', replyImageUrl='')
                try:
                    received = await client.post('/api/v1/tasks', json=incomplete)
                    self.assertEqual(received.status_code, 200)
                    message = '参数 userNo、aspdNm、prcsStage、replyImageUrl 缺失，无法创建任务。'
                    self.assertEqual(received.json(), {'bsnEvtId': 'B1', 'userNo': None,
                                                       'taskId': 'INCOMPLETE', 'autoReply': message})
                    await self.spin(lambda: len(callbacks) == 1)
                    url, body = callbacks[0]
                    self.assertEqual(url, callback_url)
                    self.assertEqual(set(body), {'taskId', 'taskStCd', 'generatedAt', 'errorMsg', 'paramsJson'})
                    self.assertEqual(body['taskId'], 'INCOMPLETE')
                    self.assertEqual(body['taskStCd'], 2)
                    self.assertEqual(body['errorMsg'], received.json()['autoReply'])
                    self.assertEqual(body['paramsJson'], '[]')
                    self.assertEqual(app.state.store.counts(), {'PROCESSING': 1})
                    self.assertEqual(len(started), 1)
                    invalid = await client.post('/api/v1/tasks', json=business(task='INVALID') | {'aspdNm': 123})
                    self.assertEqual(invalid.status_code, 422)
                except BaseException:
                    gate.set()
                    raise
                wrong_type=await client.post('/api/v1/tasks',content=json.dumps(business()),headers={'Content-Type':'text/plain'})
                self.assertEqual(wrong_type.status_code,400)
                self.assertTrue(app.state.store.is_latest(generation))
                self.assertEqual((await client.post('/api/v1/tasks/query', json={})).status_code,404)
                files = (await client.get('/v1/checklist-files')).json()['files']
                filename = files[0]['fileName']
                document = await client.post('/v1/checklist-files/content', json={'fileName': filename})
                self.assertEqual(document.status_code, 200)
                self.assertEqual(document.json()['fileName'], filename)
                self.assertTrue(document.json()['content'])
                for value, code in (('../' + filename, 422), ('不存在.docx', 404)):
                    response = await client.post('/v1/checklist-files/content', json={'fileName': value})
                    self.assertEqual(response.status_code, code)
                gate.set()
                await self.spin(lambda: len(callbacks) == 2)
                self.assertEqual([(url, body['taskId'], body['taskStCd']) for url, body in callbacks],
                                 [(callback_url, 'INCOMPLETE', 2), (callback_url, 'T1', 1)])


class DifyClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_network_failure_logs_safe_details_and_response_phase(self):
        from unittest.mock import patch
        from gateway.client import DifyClient, WorkflowError
        from gateway.config import Settings

        class BrokenBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"private":'
                raise httpx.RemoteProtocolError('private response and credential detail')

        cases = (
            ('headers', 'RemoteProtocolError', 'HiAgent 请求超时', 'response_headers'),
            ('connect', 'ConnectError', 'HiAgent 请求超时', 'response_headers'),
            ('timeout', 'ReadTimeout', 'HiAgent 请求超时', 'response_headers'),
            ('body', 'RemoteProtocolError', 'HiAgent 请求超时', 'response_body'),
        )
        for case, error_type, reason, phase in cases:
            with self.subTest(case=case):
                async def receive(request):
                    self.assertEqual(request.extensions['timeout']['read'], 1800)
                    if case == 'body':
                        return httpx.Response(200, stream=BrokenBody())
                    if case == 'connect':
                        raise httpx.ConnectError('private endpoint detail') from ConnectionRefusedError(111, 'private address')
                    if case == 'timeout':
                        raise httpx.ReadTimeout('private endpoint detail')
                    raise httpx.RemoteProtocolError('private response detail')

                async with DifyClient(Settings(api_url='http://hiagent/sync_run_app_workflow', api_key='private-key'),
                                      transport=httpx.MockTransport(receive)) as client:
                    with patch('gateway.client.perf_counter', side_effect=[100.0, 100.0, 400.0] if case == 'body' else [100.0, 400.0], create=False):
                        with self.assertLogs('material_service', level='INFO') as logs:
                            with self.assertRaisesRegex(WorkflowError, reason):
                                await client.run(dict(taskId='T-NETWORK', generationId='G-NETWORK',
                                                      businessData=business()))
                text = '\n'.join(logs.output)
                self.assertIn('error_type="' + error_type + '"', text)
                self.assertIn('phase="' + phase + '"', text)
                self.assertIn('read_timeout_s=1800', text)
                self.assertIn('elapsed_ms=300000.0', text)
                self.assertNotIn('private', text)
                if case == 'connect':
                    self.assertIn('ConnectionRefusedError', text)
                    self.assertIn('111', text)
                if case == 'body':
                    self.assertIn('HiAgent 响应头已收到', text)
                    self.assertIn('status_code=200', text)

    async def test_sync_runs_use_configured_endpoint_and_keep_inputs_separate(self):
        from gateway.client import DifyClient
        from gateway.config import Settings
        business_inputs = {
            task: dict(business(task=task), subcontracts=[{'gnrNm': '示例担保人'}])
            for task in ('A', 'B')
        }
        business_inputs['B']['replyImageUrl'] = 'https://example.test/approval.pdf?token=sample'
        received = {}
        run_ids = {}
        url = 'http://hiagent.test/api/proxy/api/v1/sync_run_app_workflow'
        async def receive(request):
            self.assertEqual(request.method, 'POST')
            self.assertEqual(str(request.url), url)
            self.assertEqual(request.headers['Apikey'], 'test')
            self.assertNotIn('Authorization', request.headers)
            body = json.loads(request.content)
            self.assertEqual(set(body), {'InputData', 'UserID'})
            self.assertEqual(body['UserID'], 'CP')
            self.assertIsInstance(body['InputData'], str)
            start_input = json.loads(body['InputData'])
            self.assertIsInstance(start_input['businessData'], str)
            data = json.loads(start_input['businessData'])
            if data['taskId'] == 'A':
                self.assertEqual(set(start_input), {'businessData', 'image_platform_download_base_url', 'image_platform_au'})
                self.assertEqual(start_input['image_platform_download_base_url'], 'http://images.test/download')
                self.assertEqual(start_input['image_platform_au'], 'synthetic-au')
            else:
                self.assertEqual(set(start_input), {'businessData'})
            received[data['taskId']] = data
            return httpx.Response(200, json=dict(runId='RUN-'+data['taskId'], status='success',
                output=json.dumps(workflow_outputs(data), ensure_ascii=False)))
        async with DifyClient(Settings(api_url=url, api_key='test',
                                      image_platform_download_base_url='http://images.test/download',
                                      image_platform_au='synthetic-au'),
                              transport=httpx.MockTransport(receive), on_started=run_ids.__setitem__) as client:
            results = await asyncio.gather(*(client.run(dict(generationId=task, businessData=data))
                                             for task, data in business_inputs.items()))
        self.assertEqual([r['result']['taskId'] for r in results], ['A','B'])
        self.assertEqual(received, business_inputs)
        self.assertEqual(run_ids, {'A': 'RUN-A', 'B': 'RUN-B'})

    async def test_sync_output_is_accepted_and_preserved_in_callback(self):
        from gateway.callback import terminal_response
        from gateway.client import DifyClient
        from gateway.config import Settings
        from gateway.worker import validate_outputs
        from gateway.client import WorkflowError
        request = business()
        output = workflow_outputs(request)
        payload = dict(output=json.dumps(output))
        async with DifyClient(Settings(api_url='http://hiagent/sync_run_app_workflow',api_key='test'),
            transport=httpx.MockTransport(lambda r:httpx.Response(200, json=payload))) as client:
            returned = await client.run(dict(businessData=request))
        stored, flat = validate_outputs(request, returned)
        self.assertEqual(terminal_response(dict(request,status='DONE',result=stored,callbackResult=flat)), flat)
        returned['callbackResult']['checkListItems'][0]['materialName'] = '不一致'
        with self.assertRaises(WorkflowError):
            validate_outputs(request, returned)

    async def test_valid_business_failure_keeps_callback(self):
        from gateway.result_format import build_callback
        from gateway.worker import validate_outputs
        request = business()
        for reason, display_reason in (
                ('未生成适用材料', '请核查产品是否在产品库中，若在请重新生成，大模型存在波动。'),
                ('Word 或话术结果合并失败', 'Word 或话术结果合并失败')):
            with self.subTest(reason=reason):
                result = {key: request[key] for key in ('bsnEvtId','userNo','taskId')}
                result.update(status='FAILED', reason=reason)
                flat = build_callback(request['taskId'], 'FAILED', '2026-11-06T08:05:30', error_msg=reason)
                self.assertEqual(validate_outputs(request, dict(result=result, callbackResult=flat)),
                                 (None, dict(flat, errorMsg=display_reason)))

    async def test_sync_transport_and_invalid_results_are_failures(self):
        from gateway.client import DifyClient, WorkflowError
        from gateway.config import Settings
        cases = [
            (404, {'message': 'sensitive upstream detail'}, 'HTTP 404'),
            (200, {'status': 'failed', 'message': 'sensitive upstream detail'}, 'failed'),
            (200, {'status': 'processing'}, 'processing'),
            (200, {'runId': 'RUN-empty', 'nodes': {}, 'steps': [], 'output': 'null'}, '请核查产品是否在产品库中，若在请重新生成，大模型存在波动。'),
            (200, {'status': 'success', 'output': None}, '请核查产品是否在产品库中，若在请重新生成，大模型存在波动。'),
            (200, {'status': 'success', 'output': ' '}, '请核查产品是否在产品库中，若在请重新生成，大模型存在波动。'),
            (200, {'status': 'success', 'output': []}, '缺少有效的 output'),
            (200, {'status': 'success', 'output': 'sensitive non-JSON output'}, 'JSON'),
            (200, {'status': 'success', 'output': '{"result":{}}'}, '完整业务结果'),
        ]
        for status, payload, expected in cases:
            with self.subTest(expected=expected):
                async with DifyClient(Settings(api_url='http://hiagent/sync_run_app_workflow',api_key='test'),
                    transport=httpx.MockTransport(lambda r:httpx.Response(status,json=payload))) as client:
                    with self.assertRaises(WorkflowError) as caught:
                        await client.run(dict(businessData=business()))
                    self.assertNotIn('sensitive',str(caught.exception))
                    self.assertIn(expected, str(caught.exception))


if __name__=='__main__':
    unittest.main()
