"""FIFO consumers. Older generations keep running but cannot publish."""
import asyncio
from collections import Counter
from copy import deepcopy
from datetime import datetime
import json
import logging
import sqlite3
from time import perf_counter

from .client import NO_MATERIALS_MESSAGE, WorkflowError
from .config import TASK_BUDGET_SECONDS
from .material_tree import iter_materials
from .result_format import build_callback
from .service_log import BEIJING, event
from .task_models import CallbackResult, TaskResult


NO_MATERIALS_REASON = '未生成适用材料'


def adapt_result(record, output):
    if not isinstance(output,dict) or any(output.get(k)!=record[k] for k in ('bsnEvtId','userNo','taskId')):
        raise WorkflowError('工作流结果任务标识不一致')
    data = deepcopy(output['data'])
    if output.get('status') == 'DONE':
        data = CallbackResult.model_validate(data).model_dump(mode='json')
        data['generatedAt'] = datetime.strptime(data['generatedAt'], '%Y%m%d %H%M%S%f').replace(tzinfo=BEIJING).isoformat()
    else:
        for index, material in enumerate(iter_materials(data['items']),1):
            material['itemId'] = f'R{index:04d}'
    generated_at = data.get('generatedAt')
    if isinstance(generated_at, str) and generated_at[10:11] == ' ':
        data['generatedAt'] = generated_at[:10] + 'T' + generated_at[11:]
    return TaskResult.model_validate(data).model_dump(mode='json')


def validate_outputs(record, outputs):
    try:
        result, callback = outputs['result'], outputs['callbackResult']
        if any(result.get(key) != record[key] for key in ('bsnEvtId', 'userNo', 'taskId')):
            raise WorkflowError('工作流结果任务标识不一致')
        if result.get('status') == 'FAILED':
            if set(result) != {'bsnEvtId', 'userNo', 'taskId', 'status', 'reason'}:
                raise ValueError()
            reason = result['reason']
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 120:
                raise ValueError()
            expected = build_callback(record['taskId'], 'FAILED', callback['generatedAt'], error_msg=reason)
            stored = None
        else:
            if set(result) != {'bsnEvtId', 'userNo', 'taskId', 'message', 'data'} or result['message'] != '生成完成':
                raise ValueError()
            stored = adapt_result(record, result)
            expected = build_callback(record['taskId'], 'DONE', stored['generatedAt'],
                                      iter_materials(stored['items']))
        expected_with_spaces = dict(expected)
        expected_with_spaces['generatedAt'] = expected['generatedAt'].replace('T', ' ', 1)
        expected_with_spaces['checkListItems'] = [
            dict(item, publishDate=item['publishDate'].replace('T', ' ', 1))
            for item in expected['checkListItems']
        ]
        if callback not in (expected, expected_with_spaces) and not (
                expected['checkListItems']
                and all('materialOwner' in item for item in expected['checkListItems'])
                and any(same_callback_rows(callback, candidate) for candidate in (expected, expected_with_spaces))):
            raise ValueError()
        if stored is None and callback['errorMsg'] == NO_MATERIALS_REASON:
            callback = dict(callback, errorMsg=NO_MATERIALS_MESSAGE)
        return stored, callback
    except (ValueError, TypeError, KeyError, AttributeError):
        raise WorkflowError('工作流双格式结果无效或不一致') from None


def is_empty_workflow_result(record, outputs):
    result = outputs['result']
    if result.get('status') != 'FAILED' or result.get('reason') != NO_MATERIALS_REASON:
        return False
    try:
        validate_outputs(record, outputs)
    except WorkflowError:
        return False
    return True


def same_callback_rows(callback, expected):
    # Directory traversal and the global display order can differ within a category.
    if set(callback) != set(expected) or any(
            callback[key] != expected[key] for key in expected if key != 'checkListItems'):
        return False
    if not isinstance(callback['checkListItems'], list):
        return False
    return Counter(json.dumps(item, sort_keys=True) for item in callback['checkListItems']) == Counter(
        json.dumps(item, sort_keys=True) for item in expected['checkListItems']
    )


class TaskWorker:
    concurrency = 5

    def __init__(self, store, run_workflow, notify_terminal, *, task_budget=TASK_BUDGET_SECONDS, callback_reserve=10):
        self.store,self.run_workflow,self.notify_terminal = store,run_workflow,notify_terminal
        self.task_budget = task_budget
        self.callback_reserve = min(callback_reserve, task_budget / 2)
        self.wake = asyncio.Event()
        self.tasks = []

    def start(self):
        if not self.tasks:
            self.tasks = [
                asyncio.create_task(self.consume(), name=f'dify-worker-{n}')
                for n in range(1, self.concurrency + 1)
            ]

    def notify(self):
        self.wake.set()

    async def stop(self):
        # This only closes local requests on service shutdown, never on replacement.
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks,return_exceptions=True)
        self.tasks = []

    async def consume(self):
        while True:
            self.wake.clear()
            try:
                record = self.store.claim()
                if record is None:
                    await self.wake.wait()
                    continue
                started = perf_counter()
                deadline = asyncio.get_running_loop().time() + self.task_budget
                queue_ms = (datetime.now(BEIJING) - datetime.fromisoformat(record['createdAt'])).total_seconds() * 1000
                event('任务开始处理', record, status='PROCESSING', queue_ms=round(max(0, queue_ms), 2),
                      task_budget_s=self.task_budget, callback_reserve_s=self.callback_reserve)
                stage = 'workflow'
                try:
                    async with asyncio.timeout_at(deadline - self.callback_reserve):
                        output = await self.run_workflow(record)
                    stage = 'result_validation'
                    validation_started = perf_counter()
                    result, callback = validate_outputs(record, output)
                    event('工作流结果已校验', record, status=callback['taskStatus'],
                          material_count=len(callback['checkListItems']),
                          duration_ms=round((perf_counter() - validation_started) * 1000, 2))
                    stage = 'storage'
                    terminal = self.store.finish(record['generationId'], result=result,
                                                 reason=callback['errorMsg'] or None)
                    terminal['callbackResult'] = callback
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    if isinstance(error, TimeoutError):
                        reason = 'HiAgent 请求超时'
                    elif isinstance(error, WorkflowError):
                        reason = str(error)
                    else:
                        reason = '任务处理失败：工作流结果或存储异常'
                    event('任务处理阶段失败', record, level=logging.WARNING, stage=stage,
                          error_type=type(error).__name__, reason=reason)
                    terminal = self.store.finish(record['generationId'],reason=reason)
                terminal['taskDeadline'] = deadline
                event('任务处理结束', record, status=terminal['status'], workflow_run_id=terminal.get('workflowRunId'),
                      material_count=terminal['result']['total'] if terminal['result'] else 0,
                      duration_ms=round((perf_counter()-started)*1000,2))
                if self.store.is_latest(record['generationId']):
                    self.notify_terminal(terminal)
                else:
                    event('旧任务结果不推送',record,status=terminal['status'])
            except (OSError,sqlite3.Error):
                event('任务存储暂不可用',level=logging.ERROR)
                await asyncio.sleep(1)
