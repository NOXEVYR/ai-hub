"""Cross-tool recovery for an existing workspace. No prompts, commands or provider SDKs."""
import contextlib
import datetime as dt
import http.client
import json
from pathlib import Path
import re
import sqlite3
import time

from . import capabilities, config, harnesses, trace_history, workcenter
from .trace_adapters import SENSITIVE

GROUPS = ('projects', 'documents', 'sessions', 'files', 'tasks', 'memories', 'capabilities')
STORE_ERRORS = (ValueError, TypeError, OSError, sqlite3.Error, KeyError, OverflowError)


def _label(value, limit=240):
    # Titles can consist of a prompt's first line. They remain untrusted data.
    text = trace_history._clean(value if isinstance(value, str) else '', 3000)
    text = re.sub(r'[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', ' ', text)
    return ' '.join(text.split())[:limit]


def _safe_name(path):
    if not path or len(path)>2048 or SENSITIVE.search(path):
        return ''
    clean = trace_history._clean(path, 2048)
    return clean if clean==path and not re.search(r'[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', clean) else ''


def _time(value):
    if isinstance(value, (int, float)):
        return int(value) if 0 < value < 253402300800 else None
    try:
        return int(dt.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp())
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None


@contextlib.contextmanager
def _read(path):
    # Validate any existing sidecars before opening a workspace-bound file read-only.
    path = workcenter._database_path(Path(path).name)
    if not path.is_file():
        yield None
        return
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute('pragma query_only=ON')
        db.execute('pragma trusted_schema=OFF')
        db.create_function('fold', 1, lambda s: (s or '').casefold())
        db.create_function('visible_path', 1, lambda s: int(bool(s and not SENSITIVE.search(s))))
        db.execute('BEGIN')
        yield db


def _items(rows=(), total=0, state='ready', **extra):
    return dict(state=state, total=total, items=list(rows), **extra)


def _page(db, select, clause, args, order, page, size):
    count = db.execute('SELECT count(*) ' + clause, args).fetchone()[0]
    rows = db.execute('SELECT ' + select + ' ' + clause + ' ORDER BY ' + order + ' LIMIT ? OFFSET ?',
                      (*args, size, (page-1)*size)).fetchall()
    return count, rows


def _catalog(cfg, group, q, page, size):
    if not workcenter.index_ready(cfg):
        return _items(state='building', total=None)
    args = dict(query=q, page=page, page_size=size)
    if group == 'projects':
        data = workcenter.list_projects(cfg, dict(args,entry_kind='resumable'))
        def card(r):
            return dict(id=r['id'], title=_label(r['name']), path=_safe_name(r['path']),
                        documents=r['document_count'], tasks=r['task_count'], status=r['status'],
                        registered=r['entry_kind']=='project')
    else:
        data = workcenter.list_documents(cfg, args)
        def card(r):
            return dict(id=r['id'], title=_label(r.get('title')), path=_safe_name(r.get('path')),
                        project=_label(r.get('project_name')), project_id=r.get('project_id'),
                        tool=_label(r.get('source_tool') or r.get('tool'), 80),
                        status=r.get('status'), category=r.get('category'), updated=_time(r.get('mtime')))
    return _items(map(card, data['items']), data['total'], index=data.get('index'))


def _traces(cfg, group, q, page, size, shared_only):
    # A file is visible to a harness only through a currently shared session at the exact revision.
    with _read(trace_history._path(cfg)) as db:
        if db is None:
            return _items()
        scope = " AND s.indexed=s.revision AND s.shared=s.revision AND s.shared<>''" if shared_only else ''
        args = []
        if group == 'sessions':
            clause = 'FROM sessions s WHERE 1=1' + scope
            if q:
                clause += (" AND (instr(fold(s.title||char(10)||s.cwd||char(10)||s.native_id),?)"
                           " OR (s.indexed=s.revision AND instr(s.search,?)))")
                args = [q.casefold(), q.casefold()]
            total, rows = _page(db, 's.key,s.title,s.tool,s.updated,'
                                "CASE WHEN s.indexed=s.revision AND s.messages='[]' THEN 'metadata_only' ELSE s.state END AS state,"
                                's.partial,s.revision,s.indexed=s.revision AS ready,'
                                's.indexed=s.revision AND s.shared=s.revision AS shared',
                                clause, args, 's.updated DESC,s.key', page, size)
            return _items((dict(id=r['key'], title=_label(r['title']), tool=_label(r['tool'], 80),
                                updated=_time(r['updated']), status=r['state'], partial=bool(r['partial']),
                                shared=bool(r['shared']), ready=bool(r['ready']),
                                revision=r['revision'] if r['shared'] else None) for r in rows), total)
        # Project the small session keys once before joining. Looking up a large transcript
        # row separately for each file reference causes thousands of redundant page reads.
        clause = ("FROM (SELECT s.key,s.updated,s.shared=s.revision AND s.shared<>'' AS published"
                  " FROM sessions s WHERE s.indexed=s.revision" + scope +
                  " LIMIT -1) live CROSS JOIN files f ON f.session=live.key WHERE 1=1")
        if q:
            clause += " AND instr(fold(f.path),?)"
            args = [q.casefold()]
        # Count distinct conversations rather than over-counting multiple relations in one conversation.
        grouped = ("FROM (SELECT f.fkey,min(f.path) AS path,count(DISTINCT live.key) AS links,"
                   "max(live.published) AS shared,max(live.updated) AS latest "
                   + clause + " GROUP BY f.fkey) refs WHERE visible_path(path)=1")
        # Count and page the same set in one pass. Many sessions reference the same files.
        rows = db.execute('SELECT path,links,latest,shared,count(*) OVER() AS n ' + grouped +
                          ' ORDER BY latest DESC,fkey LIMIT ? OFFSET ?',(*args,size,(page-1)*size)).fetchall()
        total = rows[0]['n'] if rows else (0 if page==1 else db.execute('SELECT count(*) '+grouped,args).fetchone()[0])
        return _items((dict(title=_label(Path(r['path']).name), path=_safe_name(r['path']),
                            links=r['links'], shared=bool(r['shared']), updated=_time(r['latest'])) for r in rows), total)


def _records(cfg, group, q, page, size):
    if not cfg.get('workspace_managed'):
        return _items(state='not_managed', total=None)
    with _read('collaboration.sqlite3') as db:
        if db is None:
            return _items()
        args = [config._key(workcenter._workspace(cfg))]
        if group == 'memories':
            clause = "FROM memories WHERE root=? AND status='approved' AND deleted_at IS NULL"
            fields = 'id,title,project,scope,updated_at'
            searchable = "title||char(10)||content||char(10)||coalesce(project,'')"
            order = 'updated_at DESC,id'
        else:
            clause = 'FROM tasks WHERE root=? AND deleted_at IS NULL'
            fields = 'id,title,project,target_tool,status,updated_at'
            searchable = "id||char(10)||title||char(10)||project||char(10)||target_tool"
            order = "CASE status WHEN 'active' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,updated_at DESC,id"
        if q:
            clause += ' AND instr(fold(' + searchable + '),?)'
            args.append(q.casefold())
        total, rows = _page(db, fields, clause, args, order, page, size)
        return _items((dict(id=r['id'], title=_label(r['title']), project=_label(r['project']),
                            updated=_time(r['updated_at']),
                            **(dict(scope=r['scope'], status='approved') if group=='memories' else
                               dict(tool=_label(r['target_tool'],80), status=r['status']))) for r in rows), total)


def _published(cfg, q, page, size):
    if not cfg.get('workspace_managed'):
        return _items(state='not_managed', total=None)
    source = capabilities.catalog_readonly(cfg)
    if source is None:
        if workcenter._database_path('capabilities.sqlite3').exists():
            return _items(state='unavailable', total=None)
        return _items()
    rows = []
    for item in source['items']:
        fields = [item['name'], item['kind'], item['target_tool'], item.get('description',''), *item.get('domains',[])]
        if q.casefold() in '\n'.join(fields).casefold():
            rows.append(dict(id=item['id'], title=_label(item['name']), tool=_label(item['target_tool'],80),
                             kind=item['kind'], status=item['client_status'], updated=_time(item.get('updated_at'))))
    rows.sort(key=lambda r: (-(r['updated'] or 0),r['id']))
    return _items(rows[(page-1)*size:page*size], len(rows))


def search(cfg, params, *, shared_only=False):
    if type(params) is not dict or set(params)-{'query','group','page','size'}:
        raise ValueError('不支持的工作检索参数。')
    q, group = params.get('query',''), params.get('group','all')
    page, size = params.get('page',1), params.get('size',3 if group=='all' else 18)
    if not isinstance(q,str) or len(q)>300 or any(ord(c)<32 for c in q):
        raise ValueError('检索词须为不超过 300 字的单行文字。')
    if group not in ('all',*GROUPS) or type(page) is not int or not 1<=page<=100000:
        raise ValueError('请选择有效分类与页码。')
    if type(size) is not int or not 1<=size<=(5 if group=='all' else 30):
        raise ValueError('综合检索每类最多 5 条，单分类每页最多 30 条。')
    q = q.strip()
    if shared_only and not q:
        raise ValueError('AI 检索需要明确的关键词。')
    root = workcenter._workspace(cfg)
    groups = {}
    for key in GROUPS if group=='all' else (group,):
        try:
            if key in ('projects','documents'):
                result = _catalog(cfg,key,q,page,size)
            elif key in ('sessions','files'):
                result = _traces(cfg,key,q,page,size,shared_only)
            elif key in ('tasks','memories'):
                result = _records(cfg,key,q,page,size)
            else:
                result = _published(cfg,q,page,size)
        except STORE_ERRORS:
            result = _items(state='unavailable',total=None)
        groups[key] = result
    return dict(groups=groups, group=group, page=page, size=size, workspace_root=root,
                access='shared' if shared_only else 'desktop', generated=time.time())


def verify_refs(cfg, payload):
    """Return only revoked selection indexes, never the records or the reasons for denial."""
    refs = payload.get('refs')
    if set(payload)!={'refs'} or not isinstance(refs,list) or len(refs)>8:
        raise ValueError('请选择至多 8 条参考记录。')
    root = workcenter._workspace(cfg)
    revoked = []
    for i, ref in enumerate(refs):
        if type(ref) is not dict or set(ref)-{'group','id','path','revision'} or any(
                type(v) is not str or len(v)>2048 or '\x00' in v for v in ref.values()):
            raise ValueError('参考记录无效。')
        group, ident = ref.get('group'),ref.get('id','')
        if group not in GROUPS:
            raise ValueError('未知参考类型。')
        ok = True
        if group in ('sessions','files'):
            current = "s.shared=s.revision AND s.indexed=s.revision AND s.shared<>''"
            with _read(trace_history._path(cfg)) as db:
                if group=='sessions':
                    ok = db and db.execute('SELECT 1 FROM sessions s WHERE s.key=? AND s.revision=? AND '+current,
                                           (ident,ref.get('revision'))).fetchone()
                else:
                    path = _safe_name(ref.get('path',''))
                    ok = db and path and db.execute('SELECT 1 FROM files f JOIN sessions s ON s.key=f.session '
                        'WHERE f.path=? AND '+current+' LIMIT 1',(path,)).fetchone()
        if group in ('memories','tasks'):
            with _read('collaboration.sqlite3') as db:
                extra = " AND status='approved'" if group=='memories' else ''
                ok = cfg.get('workspace_managed') and db and db.execute('SELECT 1 FROM '+group+
                    ' WHERE root=? AND id=? AND deleted_at IS NULL'+extra,(config._key(root),ident)).fetchone()
        if not ok:
            revoked.append(i)
    return dict(workspace_root=root,revoked=revoked)


def status(cfg):
    root = workcenter._workspace(cfg)
    result = dict(workspace_root=root, generated=time.time(), managed=cfg.get('workspace_managed') is True,
                  sources=[], recent_clients=[], task_counts={}, memory_counts={}, job={}, unavailable=[])
    try:
        with _read(trace_history._path(cfg)) as db:
            scans = {} if db is None else {r['tool']:dict(r) for r in db.execute('SELECT * FROM scans')}
            rows = {} if db is None else {r['tool']:dict(r) for r in db.execute(
                "SELECT tool,count(*) AS total,sum(indexed=revision) AS indexed,"
                "sum(shared=revision AND indexed=revision AND shared<>'') AS shared,"
                "sum(state='source_unavailable') AS unavailable,sum(state='archived') AS archived,"
                "sum(partial AND indexed=revision) AS partial,"
                "max(updated) AS latest FROM sessions GROUP BY tool")}
            for tool in sorted(set(rows) | set(scans) | set(trace_history.adapters(cfg))):
                row = rows.get(tool,{})
                result['sources'].append(dict(tool=tool, total=row.get('total',0), indexed=row.get('indexed',0),
                    shared=row.get('shared',0), partial=row.get('partial',0), unavailable=row.get('unavailable',0),
                    archived=row.get('archived',0),
                    last_sync=_time(scans.get(tool,{}).get('updated')), latest=_time(row.get('latest')),
                    error=bool(scans.get(tool,{}).get('error'))))
        with trace_history._lock:
            job = trace_history._jobs.get(trace_history._path(cfg),{})
            result['job'] = {k:job[k] for k in ('running','tool','seen','indexed','errors','cancelled') if k in job}
    except STORE_ERRORS:
        result['unavailable'].append('sessions')
    if result['managed']:
        try:
            with _read('collaboration.sqlite3') as db:
                if db is not None:
                    for table, key in [('tasks','task_counts'),('memories','memory_counts')]:
                        result[key] = dict(db.execute('SELECT status,count(*) FROM '+table+
                            ' WHERE root=? AND deleted_at IS NULL GROUP BY status',(config._key(root),)))
                    result['recent_clients'] = [dict(tool=r[0], last_seen=_time(r[1])) for r in db.execute(
                        'SELECT tool,max(last_seen) FROM clients WHERE root=? GROUP BY tool',(config._key(root),))]
        except STORE_ERRORS:
            result['unavailable'].append('collaboration')
    return result


def _room():
    # Fixed, credential-free identity check only. No user-supplied URL, redirects or proxy.
    service = http.client.HTTPConnection('127.0.0.1',8765,timeout=1)
    try:
        service.request('GET','/.well-known/agent-room',headers={'Accept':'application/json'})
        response = service.getresponse()
        if response.status!=200 or response.headers.get_content_type()!='application/json':
            return dict(state='unverified')
        raw = response.read(4097)
        if len(raw)>4096:
            return dict(state='unverified')
        doc = json.loads(raw)
        if (type(doc) is dict and doc.get('app_id')=='zhiqun.agent-room' and doc.get('protocol_version')==4
                and isinstance(doc.get('version'),str) and re.fullmatch(r'\d{1,5}\.\d{1,5}\.\d{1,5}',doc['version'])):
            return dict(state='identified',version=doc['version'])
    except (OSError,http.client.HTTPException):
        return dict(state='unreachable')
    except (ValueError,TypeError,RecursionError):
        pass
    finally:
        service.close()
    return dict(state='unverified')


def local_interfaces():
    """Desktop-only, copyable file pointers. No subprocess, environment values or registrations."""
    from . import harness_discovery as discovery
    import os
    paths = discovery.conventional_cli_paths(Path.home()) if os.name=='nt' else {}
    paths['aihub'] = Path(config.APP_DIR)/'tools'/'aihub_mcp.py'
    drives, entries = {}, []
    for key, path in paths.items():
        verified = discovery._canonical_file(path,drives)
        if not verified or not _safe_name(verified):
            continue
        hub = key=='aihub'
        label = '曜核 · 跨工具工作检索' if hub else discovery._BY_ID[key]['name']
        if key=='codex':
            label += ' CLI'
        entries.append(dict(name=label, provider='本机 MCP / CLI' if hub else '本机 CLI',
            description='按关键词查找已获授权的记录，支持 MCP 和命令行。' if hub else
                        '找到本机命令行入口 '+path.name+'。仅核对文件位置，未执行或检查模型额度。',
            kind='local_cli', source='local_cli', tool=key, tools=[key], domains=['automation'],
            source_path=verified, operation_id='aihub_work_search' if hub else path.stem,
            declaration_status='discovered', verification_status='unverified', discovery_only=True,
            published=False, queue_eligible=False,
            next_step='使用已登记的工作端调用 aihub_work_search，传入 query。命令行使用 --install-root 和 --action work_search。'
                      if hub else '可复制本机入口路径，在原工作端确认配置与登录状态。工具的原生账号、API 和计费分别管理。'))
    return entries


def connections(cfg):
    """An explicit, local metadata check. Never launches a CLI, registers a harness or opens a private chat."""
    root = workcenter._workspace(cfg)
    from . import harness_discovery
    result = dict(workspace_root=root, checked=time.time(), room=_room(), unavailable=[])
    try:
        discovered = harness_discovery.discover(cfg)
        result['partial'] = discovered['limited'] or discovered['truncated']
        result['detected'] = [dict(tool=r['id'], name=_label(r['name'],80),
                                   running=r['running'], sources=r.get('evidence_sources',[])) for r in discovered['items']]
    except STORE_ERRORS:
        result['detected'] = []
        result['unavailable'].append('discovery')
    try:
        result['registered'] = [dict(tool=r['id'], name=_label(r['name'],80), origin=r['registration_origin'],
            enabled=r['enabled'], mode=r['connection_mode'], detected=r['detected']) for r in harnesses.list_tools(cfg)]
    except STORE_ERRORS:
        result['registered'] = []
        result['unavailable'].append('registrations')
    result['skill_present'] = (Path.home()/'.agents/skills/zhiqun-coordinator/SKILL.md').is_file()
    return result
