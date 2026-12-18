"""Isolated UI fixture server. No database, model, production credentials or disk writes.

From project root: .venv\Scripts\python.exe frontend/tests/preview_server.py
Demo credentials: preview / preview. All records are explicitly synthetic.
Uses the production static routing helper so /assets compatibility is exercised.
"""
import asyncio
from uuid import uuid4
import sys
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response, RedirectResponse
from starlette.routing import Route

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from web_frontend import add_frontend_routes
from auth import detect_avatar_image, validate_password

profile = dict(login_name='preview', display_name='林知秋', has_avatar=False, avatar_url=None,
               mcp_endpoint='https://preview.invalid/mcp', has_mcp_token=False,
               mcp_write_enabled=False, preview=True)


async def preview_entry(request):
    response = RedirectResponse({'/preview/chat': '/chat', '/preview/edit': f'/documents/{DOC}'}.get(request.url.path, '/account'))
    response.set_cookie('ui_preview', 'yes', httponly=True, samesite='lax')
    return response


DOC = '11111111-1111-4111-8111-111111111111'
VERSION = '22222222-2222-4222-8222-222222222222'
LATEST_VERSION = '77777777-7777-4777-8777-777777777777'
FOLDER = '33333333-3333-4333-8333-333333333333'
TIME = '2026-11-08T04:00:00Z'
published = VERSION
processed = {VERSION}
document = {'preview': True, 'id': DOC, 'title': '界面验收示例 · 知识归档笔记', 'tags': ['示例', '知识管理'],
            'updated_at': TIME, 'created_at': TIME, 'latest_version_id': LATEST_VERSION, 'folder_id': FOLDER}
originals = {
    LATEST_VERSION: (2, """# 知识归档指南

把零散的笔记整理成可以检索、引用和回看的资料。每次保存都保留历史版本，方便核对当时的原文。

## 一、从一篇笔记开始

先把资料整理成 **UTF-8 编码** 的 Markdown 或 TXT 文件。用清晰的小标题划分章节，避免把整篇笔记写成一个长段落。

> 阅读时可以通过左侧目录跳转，也可以切换到源码核对 Markdown 标记。

### 资料整理清单

| 操作 | 结果 |
| --- | --- |
| 上传原文 | 保存一份完整快照 |
| 编辑并保存 | 新增版本，旧版不变 |
| 手动处理 | 成功后更新检索内容 |

## 二、版本与发布

最新原文不一定就是当前检索使用的版本。打开工具栏的「历史」，查看哪个版本带有「当前可检索」标签。

### 更正旧笔记

1. 回到最新原文，选择编辑。
2. 核对修改并保存新版本。
3. 点击处理，确认新版本发布成功。

## 三、核对引用

打开知识问答的引用，可以回到回答当时使用的版本。即使后来修改了文档，历史记录依然保留。

### Markdown 示例

```markdown
## 复习计划

- 整理本章知识点
- 回看重点段落
```

## 四、阅读技巧

用工具栏调整字号、行距和页宽。长文阅读时，打开沉浸模式，按 Esc 即可退出。
"""),
    VERSION: (1, '# 历史原文\n\n这是已经处理过的旧版。资料上传后需要手动处理，发布成功后才能检索。\n'),
}
folders = [{'id': FOLDER, 'name': '示例文件夹', 'parent_id': None}]
trashed_documents = [{'id': '44444444-4444-4444-8444-444444444444', 'title': '示例 · 已回收草稿', 'deleted_at': TIME}]
trashed_folders = [{'id': '55555555-5555-4555-8555-555555555555', 'name': '示例 · 旧归档', 'deleted_at': TIME}]


# In-memory chat fixtures. Never import a model or call a live database.
conversations = {}
answers = {}


async def preview_chat(request):
    path = request.url.path
    if path == '/api/conversations':
        if request.method == 'GET':
            return JSONResponse({'preview': True, 'conversations': [
                {'conversation_id': cid, 'title': item['title']}
                for cid, item in reversed(list(conversations.items())[-50:])
            ]})
        cid = str(uuid4())
        conversations[cid] = {'title': (await request.json())['title'], 'messages': []}
        return JSONResponse({'conversation_id': cid}, status_code=201)
    _, _, kind, key, *action = path.split('/')
    if kind == 'answer-runs' and key in answers:
        return JSONResponse(answers[key])
    item = conversations.get(key)
    if not item:
        return JSONResponse({'error': '演示记录不存在。'}, status_code=404)
    if action == ['messages']:
        return JSONResponse({'messages': item['messages']})
    if action == ['answers'] and request.method == 'POST':
        body = await request.json()
        if item['messages']:
            if body != item['request']:
                return JSONResponse({'error': '演示记录已存在。'}, status_code=409)
            return JSONResponse(answers[item['messages'][0]['run_id']])
        rid = str(uuid4())
        query = body['query']
        supported = any(word in query for word in ('上传', '检索', '发布', '处理'))
        answer = '资料上传后需要手动处理。处理成功并发布后，才能在正文检索中找到它。[1]' if supported else '当前检索到的资料不足以回答这个问题。'
        if published != VERSION:
            number, text = originals[published]
            supported = bool(text.strip())
            answer = f'演示：当前已发布 v{number}，摘录如下。 [1]\n{text[:300]}' if supported else '当前版本没有可引用的内容。'
        answers[rid] = {'run_id': rid, 'status': 'succeeded', 'answer': answer, 'citations': [{
            'citation_no': 1, 'document_id': DOC, 'title': document['title'], 'version_id': published,
            'version_no': originals[published][0], 'quote': originals[published][1], 'source_status': 'available',
        }] if supported else []}
        item.update(request=body, messages=[
            {'role': 'user', 'content': query, 'run_id': rid},
            {'role': 'assistant', 'content': answer},
        ])
        await asyncio.sleep(.4)
        return JSONResponse(answers[rid])
    return JSONResponse({'error': '未知演示操作'}, status_code=404)


async def api(request):
    global published
    path, method = request.url.path, request.method
    if path == '/api/auth/login':
        body = await request.json()
        await asyncio.sleep(.65)
        if body.get('login_name') not in ('preview', 'preview-expired', 'preview-unavailable') or body.get('password') != 'preview':
            return JSONResponse({'error': '用户名或密码错误'}, status_code=401)
        response = JSONResponse({'user': {'id': DOC, 'login_name': 'preview'}})
        cookie = {'preview': 'yes', 'preview-expired': 'expired', 'preview-unavailable': 'unavailable'}[body['login_name']]
        response.set_cookie('ui_preview', cookie, httponly=True, samesite='lax')
        return response
    if path == '/api/auth/logout':
        response = Response(status_code=204)
        response.delete_cookie('ui_preview')
        return response
    if path == '/api/auth/me' and request.cookies.get('ui_preview') == 'unavailable':
        return JSONResponse({'error': '示例会话检查失败'}, status_code=503)
    if request.cookies.get('ui_preview') != 'yes':
        return JSONResponse({'error': '请先登录'}, status_code=401)
    if path.startswith(('/api/conversations', '/api/answer-runs/')):
        return await preview_chat(request)
    if path == '/api/auth/me':
        return JSONResponse({'user_id': DOC})
    if path == '/api/auth/account':
        return JSONResponse(dict(profile, user_id=DOC))
    if path == '/api/auth/profile' and method == 'PATCH':
        name = (await request.json())['display_name'].strip()
        if len(name) > 50:
            return JSONResponse({'error': '昵称长度不能超过 50 个字符'}, status_code=400)
        profile.update(display_name=name or None)
        return JSONResponse(profile)
    if path == '/api/auth/avatar':
        if method == 'GET' and profile['has_avatar']:
            content, mime = request.app.state.avatar
            return Response(content, media_type=mime, headers={'Cache-Control': 'no-store'})
        if method == 'DELETE':
            request.app.state.avatar = None
            profile.update(has_avatar=False, avatar_url=None)
            return Response(status_code=204)
        if method == 'POST':
            async with request.form(max_files=1) as form:
                data = await form['file'].read(2097153)
            if len(data) > 2097152:
                return JSONResponse({'error': '图片过大'}, status_code=413)
            try:
                mime, _ = detect_avatar_image(data)
            except ValueError as exc:
                return JSONResponse({'error': str(exc)}, status_code=400)
            request.app.state.avatar = data, mime
            profile.update(has_avatar=True, avatar_url=f'/api/auth/avatar?v={uuid4().hex}')
            return JSONResponse(profile)
    if path == '/api/auth/mcp-write' and method == 'PUT':
        profile.update(mcp_write_enabled=(await request.json())['enabled'] is True)
        return JSONResponse(profile)
    if path == '/api/auth/mcp-token' and method in ('POST', 'DELETE'):
        profile.update(has_mcp_token=method == 'POST')
        if method == 'DELETE':
            return Response(status_code=204)
        return JSONResponse(dict(profile, token=f'demo_only_{uuid4().hex}'), status_code=201)
    if path == '/api/auth/password' and method == 'POST':
        body = await request.json()
        if body['current_password'] != 'preview':
            return JSONResponse({'error': '演示账号当前密码为 preview'}, status_code=400)
        try:
            validate_password(body['new_password'])
        except ValueError as exc:
            return JSONResponse({'error': str(exc)}, status_code=400)
        return JSONResponse({'message': '演示校验通过，登录密码仍为 preview。'})
    if path == '/api/folders' and method == 'GET':
        return JSONResponse({'folders': [] if request.query_params.get('parent_id') else folders})
    if path == '/api/folders' and method == 'POST':
        body = await request.json()
        entry = {'id': '66666666-6666-4666-8666-666666666666', 'name': body['name'], 'parent_id': body.get('parent_id')}
        folders.append(entry)
        return JSONResponse(entry, status_code=201)
    if path == '/api/documents' and method == 'GET':
        params = request.query_params
        in_scope = params.get('scope') == 'all' or params.get('folder_id') == document['folder_id']
        matches = params.get('q', '') in document['title'] and all(tag in document['tags'] for tag in params.getlist('tag'))
        return JSONResponse({'documents': [document] if in_scope and matches else []})
    if path == f'/api/documents/{DOC}' and method == 'GET':
        return JSONResponse(document)
    if path == f'/api/documents/{DOC}' and method == 'PATCH':
        document.update(await request.json())
        return Response(status_code=204)
    if path == f'/api/documents/{DOC}/tags':
        document['tags'] = (await request.json())['tags']
        return Response(status_code=204)
    if path == f'/api/documents/{DOC}/edits' and method == 'POST':
        body = await request.json()
        current = document['latest_version_id']
        if body.get('base_version_id') != current:
            return JSONResponse({'error': '已有更新版本。请先复制草稿，再打开最新原文核对修改。'}, status_code=409)
        number, previous = originals[current]
        text = body['content']
        changed = text != previous
        if changed:
            current = str(uuid4())
            number += 1
            originals[current] = (number, text)
            document['latest_version_id'] = current
        return JSONResponse({'version_id': current, 'version_no': number, 'created_version': changed},
                            status_code=201 if changed else 200)
    if path == f'/api/documents/{DOC}/versions':
        return JSONResponse({'versions': [
            {'id': version_id, 'version_no': number, 'captured_at': TIME, 'byte_size': len(content.encode())}
            for version_id, (number, content) in sorted(originals.items(), key=lambda item: -item[1][0])
        ]})
    for version_id, (number, content) in originals.items():
        if path == f'/api/documents/{DOC}/versions/{version_id}/content' and method == 'GET':
            return JSONResponse({'content': content, 'version_no': number, 'media_type': 'text/markdown'},
                                headers={'Cache-Control': 'private, no-store'})
        if path == f'/api/versions/{version_id}/process' and method == 'POST':
            processed.add(version_id)
            if version_id == document['latest_version_id']:
                published = version_id
            return Response(status_code=204)
        if path == f'/api/versions/{version_id}/processing-runs':
            return JSONResponse({'runs': [{'id': DOC, 'status': 'succeeded', 'is_published': version_id == published, 'chunk_count': int(bool(content.strip()))}]
                                 if version_id in processed else []})
    if path == '/api/trash/documents':
        return JSONResponse({'documents': trashed_documents})
    if path == '/api/trash/folders':
        return JSONResponse({'folders': trashed_folders})
    if path.endswith('/restore'):
        items = trashed_folders if '/folders/' in path else trashed_documents
        items[:] = [item for item in items if item['id'] not in path]
        return Response(status_code=204)
    if path == '/api/search':
        return JSONResponse({'results': [{'chunk_id': DOC, 'document_id': DOC, 'title': document['title'],
            'version_no': originals[published][0], 'locator': {'ordinal': 0},
            'content': originals[published][1]}]})
    return JSONResponse({'error': '此隔离预览未模拟该操作'}, status_code=501)


app = Starlette(routes=[Route('/preview/edit', preview_entry), Route('/preview/chat', preview_entry), Route('/preview/account', preview_entry), Route('/api/{path:path}', api, methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'])])
add_frontend_routes(app, ROOT / 'frontend' / 'dist')

if __name__ == '__main__':
    uvicorn.run(app, host='127.0.0.1', port=5188, log_level='warning')
