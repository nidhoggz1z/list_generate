"""POST /api/v1/tasks -> durable queue -> concurrent workflow runs -> latest-only callback."""
from contextlib import asynccontextmanager
import logging
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI,Request,Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BeforeValidator

from service.app import InvalidFileName, RuleStore
from .callback import CALLBACK_ATTEMPT_SECONDS, TaskCallback
from .client import DifyClient
from .config import IMAGE_ROUTE, Settings
from .service_log import RequestLogMiddleware,daily_logging,event
from .store import StorageOwnership,TaskStore
from .task_models import BusinessObject, CreateTaskRequest, CreateResponse, FileContentRequest, TaskRequestReceived
from .worker import TaskWorker, is_empty_workflow_result


TASKS_PATH = '/api/v1/tasks'


class WrappedTaskRequest(BusinessObject):
    businessData: CreateTaskRequest


def task_business_data(body):
    if isinstance(body, dict) and isinstance(body.get('businessData'), dict):
        if not any(name in body for name, field in CreateTaskRequest.model_fields.items() if field.is_required()):
            return body['businessData']
    return body


TaskRequestBody = Annotated[
    CreateTaskRequest,
    BeforeValidator(task_business_data, json_schema_input_type=CreateTaskRequest | WrappedTaskRequest),
]


def create_app(settings=None, *, run_workflow=None, callback_transport=None, workflow_transport=None):
    @asynccontextmanager
    async def lifespan(app):
        config = settings or Settings.from_env()
        with daily_logging(Path(config.storage_root)/'log'), StorageOwnership(config.storage_root):
            store = TaskStore(config.storage_root)
            async with (
                DifyClient(config, on_started=store.save_run_id, transport=workflow_transport,
                           retry_result=is_empty_workflow_result) as client,
                TaskCallback(store, callback_url=config.callback_url, transport=callback_transport) as callback,
            ):
                worker = TaskWorker(store, run_workflow or client.run, callback.notify,
                                    task_budget=config.read_timeout,
                                    callback_reserve=CALLBACK_ATTEMPT_SECONDS * len(callback.urls))
                app.state.store,app.state.worker,app.state.settings = store,worker,config
                app.state.callback = callback
                app.state.task_images = client.images.files
                app.state.rules = RuleStore(config.rules_dir)
                for record in store.recover_interrupted():
                    if store.is_latest(record['generationId']):
                        callback.notify(record)
                worker.start()
                event('包装服务启动', concurrency=worker.concurrency, task_budget_s=worker.task_budget,
                      callback_endpoint_count=len(callback.urls), image_endpoint_count=len(client.images.bases))
                try:
                    yield
                finally:
                    app.state.worker = None
                    await worker.stop()
                    await callback.drain()
                    event('包装服务停止')

    app = FastAPI(title='材料清单 Dify 包装服务',version='1.0.0',lifespan=lifespan)
    app.add_middleware(RequestLogMiddleware)

    @app.middleware('http')
    async def require_json(request,call_next):
        root_path = request.scope.get('root_path', '').rstrip('/')
        if (request.method=='POST' and request.scope['path'] in (TASKS_PATH, root_path + TASKS_PATH)
                and request.headers.get('content-type','').split(';',1)[0].strip().lower()!='application/json'):
            return JSONResponse(status_code=400,content={'reply':'请求必须使用 application/json'})
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def invalid(request,error):
        # Never echo the request body, URL, extra fields or provider credentials.
        errors = error.errors()
        code = 400 if any(e['type']=='json_invalid' for e in errors) else 422
        body = task_business_data(error.body)
        if code == 422 and request.scope.get('endpoint') is create_task and isinstance(body, dict):
            task_id = body.get('taskId')
            if isinstance(task_id, str) and task_id.strip():
                missing = []
                for field in ('bsnEvtId', 'userNo', 'aspdNm', 'prcsStage', 'replyImageUrl'):
                    value = body.get(field)
                    if value is None or isinstance(value, str) and not value.strip():
                        missing.append(field)
                if missing and all(e['loc'] in [('body', field) for field in missing] for e in errors):
                    task_id = task_id.strip()
                    request.scope['log_identity'] = {'taskId': task_id}
                    reason = f'参数 {"、".join(missing)} 缺失，无法创建任务。'
                    request.app.state.callback.notify_rejected(task_id, reason)
                    received = TaskRequestReceived(
                        bsnEvtId=None if 'bsnEvtId' in missing else body['bsnEvtId'],
                        userNo=None if 'userNo' in missing else body['userNo'],
                        taskId=task_id,
                        autoReply=reason,
                    )
                    return JSONResponse(content=received.model_dump())
        return JSONResponse(status_code=code,content={'reply':'JSON 格式或业务字段无效'})

    @app.post(TASKS_PATH,response_model=CreateResponse | TaskRequestReceived)
    async def create_task(body:TaskRequestBody,request:Request):
        request.scope['log_identity'] = dict(bsnEvtId=body.bsnEvtId,taskId=body.taskId)
        if 'application/json' not in request.headers.get('content-type','').lower():
            return JSONResponse(status_code=400,content={'reply':'请求必须使用 application/json'})
        try:
            if run_workflow is None:
                app.state.settings.require_dify()
            record = app.state.store.accept(body.model_dump(mode='json'))
            app.state.worker.notify()
        except ValueError as error:
            return JSONResponse(status_code=503,content={'reply':str(error)})
        except Exception as error:
            event('任务接收失败',level=logging.ERROR,error_type=type(error).__name__)
            return JSONResponse(status_code=503,content={'reply':'任务存储或服务不可用'})
        event('任务已创建',record,status='PENDING')
        return {key:record[key] for key in ('bsnEvtId','userNo','taskId')}|{'autoReply':'task created'}

    @app.get('/health')
    async def health():
        return dict(status='healthy',service='material-checklist-gateway',concurrency=TaskWorker.concurrency,tasks=app.state.store.counts())

    @app.api_route(IMAGE_ROUTE + '{ticket}', methods=['GET', 'HEAD'], include_in_schema=False)
    async def task_image(ticket: str, request: Request):
        content = request.app.state.task_images.get(ticket)
        if content is None:
            return Response(status_code=404)
        return Response(content=content if request.method == 'GET' else b'', media_type='application/pdf',
                        headers={'Cache-Control': 'no-store', 'Content-Length': str(len(content))})

    @app.get('/v1/checklist-files')
    def list_checklist_files():
        try:
            return dict(files=app.state.rules.files())
        except (OSError, ValueError) as error:
            event('材料清单目录读取失败', level=logging.ERROR,
                  rules_dir=str(app.state.rules.root),
                  error_type=type(error).__name__, reason=str(error))
            return JSONResponse(status_code=503, content={'reply': '材料清单目录不可用'})

    @app.post('/v1/checklist-files/content')
    def read_checklist_file(body: FileContentRequest):
        try:
            return app.state.rules.file_content(body.fileName)
        except InvalidFileName:
            return JSONResponse(status_code=422, content={'reply': '文件名无效'})
        except FileNotFoundError:
            return JSONResponse(status_code=404, content={'reply': '材料清单不存在'})
        except Exception:
            return JSONResponse(status_code=503, content={'reply': '材料清单读取失败'})

    @app.post('/v1/grc-checklist-files/content')
    def read_grc_checklist_file(body: FileContentRequest):
        store = app.state.rules
        grc_root = app.state.settings.grc_rules_dir or store.root / 'grc'
        try:
            return dict(found=True, **store.grc_file_content(body.fileName, grc_root))
        except InvalidFileName:
            return JSONResponse(status_code=422, content={'reply': 'Word 清单文件名无效'})
        except FileNotFoundError:
            return dict(found=False)
        except Exception as error:
            event('GRC 材料清单读取失败', level=logging.ERROR, error_type=type(error).__name__)
            return JSONResponse(status_code=503, content={'reply': 'GRC 清单读取失败'})

    return app


app = create_app()
