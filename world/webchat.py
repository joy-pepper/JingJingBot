# -*- coding: utf-8 -*-
"""本地网页聊天 + 调试面板（和 QQ 共用同一个世界）。

访问：http://127.0.0.1:8787/?token=<WEB_TOKEN>
出站用 SSE（EventSource），入站用 POST，不依赖 WebSocket。
"""
from __future__ import annotations

import asyncio
import hashlib
from html import escape
import json
import logging
import secrets
from typing import Any, Dict, Optional

from aiohttp import web

from .config import WorldConfig
from .shutdown import shutdown_step

log = logging.getLogger("world.web")

PAGE = r"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>鲸鲸 · 调试台</title>
<style>
*{box-sizing:border-box}
body{margin:0;font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;background:#0f1115;color:#d7dce5}
#top{display:flex;gap:8px;align-items:center;padding:8px 12px;background:#161a22;border-bottom:1px solid #232936;flex-wrap:wrap}
#top b{color:#7fd1ff}
input,button{background:#1d222c;color:#d7dce5;border:1px solid #2b3242;border-radius:6px;padding:6px 10px;font:inherit}
button{cursor:pointer}button:hover{border-color:#3d4a63}
#wrap{display:flex;height:calc(100vh - 52px)}
#chat{flex:1;display:flex;flex-direction:column;border-right:1px solid #232936;min-width:0}
#log{flex:1;overflow-y:auto;padding:12px 14px}
.msg{margin:8px 0;display:flex;gap:8px}
.msg .who{color:#6b7688;min-width:52px;text-align:right;font-size:12px;padding-top:3px}
.msg .body{background:#1a1f29;padding:7px 11px;border-radius:10px;max-width:78%;white-space:pre-wrap;word-break:break-word}
.me .body{background:#1f3550;margin-left:auto}
.me{flex-direction:row-reverse}
#send{display:flex;gap:8px;padding:10px;border-top:1px solid #232936}
#send input{flex:1}
#side{width:430px;display:flex;flex-direction:column}
#tabs{display:flex;gap:6px;padding:8px 10px;border-bottom:1px solid #232936}
.tab{padding:4px 10px;border-radius:6px;cursor:pointer;color:#8892a4}
.tab.on{background:#213048;color:#9fd8ff}
.pane{flex:1;overflow-y:auto;padding:10px 12px;display:none;font-size:12.5px}
.pane.on{display:block}
.t{margin:4px 0;white-space:pre-wrap;word-break:break-word}
.t .k{color:#7fd1ff}
.t.tool .k{color:#ffd479}
.t.say .k{color:#8ef0b0}
.t.event .k{color:#c9a0ff}
.t.reasoning{color:#9aa4b5}
.file{padding:4px 6px;border-radius:5px;cursor:pointer}
.file:hover{background:#1a1f29}
#viewer{white-space:pre-wrap;background:#12151c;padding:8px;border-radius:6px;margin-top:8px;border:1px solid #232936;max-height:45vh;overflow:auto}
</style></head><body>
<div id="top">
  <b>鲸鲸</b>
  <button onclick="window.open('/voice?token='+encodeURIComponent(token),'_blank')">语音对话</button>
  <span id="state">连接中…</span>
  <form id="logout" method="post" action="/logout" hidden><button>退出登录</button></form>
  <select id="ident" onchange="pickIdent()" style="max-width:150px"><option value="">已知身份…</option></select>
  <input id="name" placeholder="身份名" style="width:100px">
  <button onclick="switchId()">切换身份</button>
  <input id="uid" placeholder="绑定 openid（可空）" style="width:230px">
  <span id="dot">●</span><span id="hint" style="color:#f59e0b"></span>
</div>
<div id="wrap">
  <div id="chat">
    <div id="log"></div>
    <div id="send"><input id="input" placeholder="说点什么…（Enter 发送）"><button onclick="send()">发送</button></div>
  </div>
  <div id="side">
    <div id="tabs">
      <div class="tab on" data-p="trace">轨迹</div>
      <div class="tab" data-p="room">房间</div>
      <div class="tab" data-p="info">状态</div>
    </div>
    <div class="pane on" id="trace"></div>
    <div class="pane" id="room"></div>
    <div class="pane" id="info"><div id="statebox"></div></div>
  </div>
</div>
<script>
const qs=new URLSearchParams(location.search);
const identity=document.currentScript.dataset;
const remote=identity.remote==='true';
const token=remote?'':(qs.get('token')||'');
if(remote)document.getElementById('logout').hidden=false;
let conv=(remote?identity.conv:localStorage.getItem('whale_conv'))||'dad';
let name=(remote?identity.name:localStorage.getItem('whale_name'))||'爸爸';
let user=(remote?identity.user:localStorage.getItem('whale_user'))||'';
let identityVersion=0;
let es=null;
let known=[];
document.getElementById('name').value=name;
document.getElementById('uid').value=user;

function esc(s){const d=document.createElement('div');d.textContent=s;return d.innerHTML}
function status(txt,color){
  document.getElementById('state').textContent=txt;
  if(color)document.getElementById('dot').style.color=color;
}
function addMsg(who,text,me){
  const d=document.createElement('div');d.className='msg'+(me?' me':'');
  d.innerHTML='<div class="who">'+esc(who)+'</div><div class="body">'+esc(text)+'</div>';
  const log=document.getElementById('log');log.appendChild(d);log.scrollTop=log.scrollHeight;
}
function addTrace(kind,payload){
  const box=document.getElementById('trace');
  const d=document.createElement('div');d.className='t '+kind;
  let txt='';
  if(kind==='event')txt='◆ '+payload.text;
  else if(kind==='tool')txt='▶ '+payload.name+'('+payload.args+')\n   └ '+payload.result;
  else if(kind==='say')txt='💬 '+payload.text;
  else if(kind==='reasoning')txt='… '+payload.text;
  d.innerHTML='<span class="k">'+esc(payload.ts)+'</span> '+esc(txt);
  box.appendChild(d);box.scrollTop=box.scrollHeight;
}
async function loadIdentities(){
  try{
    const r=await fetch('/api/identities?token='+encodeURIComponent(token));
    const d=await r.json();
    const sel=document.getElementById('ident');
    known=d.items||[];
    (d.items||[]).forEach(it=>{
      const o=document.createElement('option');
      o.value=it.user_id; o.textContent=it.label||it.name;
      o.dataset.name=it.name;
      sel.appendChild(o);
    });
    // 没存过身份就默认第一个（通常是爸爸）
    if(!user && known.length){
      const hit=known.find(k=>k.name===name)||known[0];
      const first=hit;
      name=first.name; user=first.user_id; conv=first.conv||conv;
      document.getElementById('name').value=name;
      document.getElementById('uid').value=user;
    }
    if(remote && known.some(it=>it.user_id===user))sel.value=user;
  }catch(e){}
}
function pickIdent(){
  const sel=document.getElementById('ident');
  const opt=sel.options[sel.selectedIndex];
  if(!sel.value)return;
  document.getElementById('name').value=opt.dataset.name||'';
  document.getElementById('uid').value=sel.value;
  switchId();
}
function connect(){
  es=new EventSource('/events?token='+encodeURIComponent(token)
     +'&conv='+encodeURIComponent(conv)+'&name='+encodeURIComponent(name)
     +'&user='+encodeURIComponent(user));
  es.onopen=()=>status('已连接','#4ade80');
  es.onerror=()=>status('断开，自动重连中…','#f87171');
  es.onmessage=(e)=>{
    let m; try{m=JSON.parse(e.data)}catch(_){return}
    if(m.type==='say')addMsg('鲸鲸',m.text,false);
    else if(m.type==='trace')addTrace(m.kind,m.payload);
    else if(m.type==='hello')status('已连接 · '+m.text,'#4ade80');
    else if(m.type==='error')addMsg('系统',m.text,false);
  };
}
async function send(){
  const el=document.getElementById('input');const t=el.value.trim();
  if(!t)return;
  addMsg(name,t,true); el.value='';
  try{
    const r=await fetch('/api/say?token='+encodeURIComponent(token),{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({text:t,conv:conv,name:name,user:user})
    });
    if(!r.ok)addMsg('系统','发送失败：HTTP '+r.status,false);
  }catch(err){addMsg('系统','发送失败：'+err,false)}
}
function switchId(){
  name=document.getElementById('name').value.trim()||'爸爸';
  user=document.getElementById('uid').value.trim();
  if(!user){
    const hit=known.find(k=>k.name===name);
    if(hit)user=hit.user_id;
  }
  conv=name.replace(/[^a-zA-Z0-9\u4e00-\u9fa5]/g,'').slice(0,16)||'dad';
  if(remote){
    identityVersion++;
    document.getElementById('uid').value=user;
    document.getElementById('log').replaceChildren();
    if(es)es.close();
    connect();
    loadHistory();
    return;
  }
  localStorage.setItem('whale_name',name);
  localStorage.setItem('whale_user',user);
  localStorage.setItem('whale_conv',conv);
  location.reload();
}
document.getElementById('input').addEventListener('keydown',e=>{if(e.key==='Enter')send()});
document.querySelectorAll('.tab').forEach(t=>t.onclick=()=>{
  document.querySelectorAll('.tab').forEach(x=>x.classList.remove('on'));
  document.querySelectorAll('.pane').forEach(x=>x.classList.remove('on'));
  t.classList.add('on');document.getElementById(t.dataset.p).classList.add('on');
  if(t.dataset.p==='room')loadRoom();
  if(t.dataset.p==='info')loadState();
});
async function loadRoom(){
  const r=await fetch('/api/room?token='+encodeURIComponent(token));
  const data=await r.json();
  const box=document.getElementById('room');box.innerHTML='';
  (data.files||[]).forEach(f=>{
    const d=document.createElement('div');d.className='file';
    d.textContent=f.path+'  ('+f.size+'B)';
    d.onclick=()=>openFile(f.path);
    box.appendChild(d);
  });
}
async function openFile(path){
  const r=await fetch('/api/file?token='+encodeURIComponent(token)+'&path='+encodeURIComponent(path));
  const t=await r.text();
  let v=document.getElementById('viewer');
  if(!v){v=document.createElement('div');v.id='viewer';document.getElementById('room').appendChild(v)}
  v.textContent=t;
}
async function loadState(){
  const r=await fetch('/api/state?token='+encodeURIComponent(token));
  const d=await r.json();
  document.getElementById('state').textContent=d.text;
  document.getElementById('statebox').textContent=JSON.stringify(d.data||{},null,2);
}
if(!remote&&!token){document.getElementById('hint').textContent='  URL 里缺少 token'}
async function loadHistory(){
  const version=identityVersion;
  const r=await fetch('/api/history?token='+encodeURIComponent(token)
    +'&conv='+encodeURIComponent(conv)+'&user='+encodeURIComponent(user)+'&limit=40');
  const d=await r.json();
  if(version!==identityVersion)return;
  (d.items||[]).forEach(it=>{
    const hhmm=(it.ts||'').slice(11,16);
    addMsg((it.self?'鲸鲸':it.who)+' '+hhmm, it.text, !it.self);
  });
}
loadIdentities().then(()=>{connect();loadHistory();});
setInterval(loadState,20000);
</script>
</body></html>"""


class WebHub:
    def __init__(self, cfg: WorldConfig, world, submit):
        self.cfg = cfg
        self.world = world
        self.submit = submit
        self.queues: Dict[asyncio.Queue, Optional[str]] = {}
        self._stream_tasks = set()
        self._stopping = False
        self.app = web.Application()
        self.app.add_routes([
            web.get("/", self.handle_index),
            web.get("/events", self.handle_events),
            web.post("/api/say", self.handle_say),
            web.get("/api/identities", self.handle_identities),
            web.get("/api/history", self.handle_history),
            web.get("/api/room", self.handle_room),
            web.get("/api/file", self.handle_file),
            web.get("/api/state", self.handle_state),
            web.get("/api/room_scene", self.handle_room_scene),
            web.get("/api/asset", self.handle_asset),
            web.get("/api/prompts", self.handle_prompts),
            web.get("/prompts", self.handle_prompts_page),
            web.get("/scene", self.handle_scene_page),
            web.get("/avatar", self.handle_avatar_page),
            web.get("/gamepad", self.handle_gamepad_page),
            web.get("/api/scene/events", self._stream(self.handle_scene_events)),
            web.get("/api/faces", self.handle_faces),
            web.get("/api/audio", self.handle_audio),
            web.get("/mod/{name}/phone", self.handle_mod_phone),
            web.get("/api/mod/{name}/{action}", self.handle_mod),
            web.post("/api/mod/{name}/{action}", self.handle_mod),
        ])
        self._runner: Optional[web.AppRunner] = None
        self._remote_runner: Optional[web.AppRunner] = None
        self.token = cfg.web_token or secrets.token_urlsafe(16)
        from .voice_web import mount
        mount(self, self.app)
        self._mount_mod_routes()

    def _mount_mod_routes(self) -> None:
        from .web_routes import WebRoute

        # Mod 路由固定在其名称下，避免覆盖核心页面或 API。
        reserved = {resource.canonical.split("/")[1] for resource in self.app.router.resources()}
        mods = getattr(self.world.mods, "mods", {})
        for name, module in mods.items():
            routes = getattr(module, "WEB_ROUTES", ())
            if not routes:
                continue
            if (not isinstance(name, str)
                    or not name.replace("-", "").replace("_", "").isalnum() or name in reserved):
                log.error("mod Web 路由前缀无效或已占用：%s", name)
                continue
            if not isinstance(routes, (tuple, list)):
                log.error("mod Web 路由必须是 WebRoute 列表：%s", name)
                continue
            for route in routes:
                if (not isinstance(route, WebRoute) or not isinstance(route.path, str)
                        or (route.path and not route.path.startswith("/"))
                        or not isinstance(route.method, str) or not route.method.isalpha()
                        or not callable(route.handler) or not isinstance(route.requires_token, bool)):
                    log.error("mod Web 路由声明无效：%s", name)
                    continue
                path = f"/{name}{route.path}"
                method = route.method.upper()
                handler = self._require_token(route.handler) if route.requires_token else route.handler
                try:
                    if method == "GET":
                        self.app.router.add_get(path, handler)
                    else:
                        self.app.router.add_route(method, path, handler)
                except (RuntimeError, TypeError, ValueError):
                    log.exception("mod Web 路由注册失败：%s %s", route.method, path)

    def _require_token(self, handler):
        async def protected(request):
            if not self._ok(request):
                return web.Response(status=403, text="forbidden")
            return await handler(request)
        return protected

    def _stream(self, handler):
        async def stream(request):
            if self._stopping:
                raise web.HTTPServiceUnavailable()
            task = asyncio.current_task()
            self._stream_tasks.add(task)
            try:
                return await handler(request)
            finally:
                self._stream_tasks.discard(task)
        return stream

    # ---------- 生命周期 ----------
    async def start(self) -> None:
        if not self.cfg.web_enabled:
            return
        self._stopping = False
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.cfg.web_host, self.cfg.web_port)
        await site.start()
        log.info("Web 聊天已启动：http://%s:%d/", self.cfg.web_host, self.cfg.web_port)
        if not self.cfg.web_token:
            log.info("本机临时 Web Token：%s", self.token)

    async def start_remote(self, access, port: int) -> None:
        self._remote_runner = web.AppRunner(access.build_app(self), access_log=None,
                                            shutdown_timeout=5)
        await self._remote_runner.setup()
        await web.TCPSite(self._remote_runner, "127.0.0.1", port).start()
        log.info("远程聊天已监听 127.0.0.1:%d，对外入口为 %s", port, access.origin)

    async def stop(self) -> None:
        self._stopping = True
        for queue in list(self.queues):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(None)
        # 场景和语音连接使用独立的订阅，主动中断读写，让 handler 执行自己的清理。
        for task in tuple(self._stream_tasks):
            task.cancel()
        try:
            if self._remote_runner:
                with shutdown_step("远程 Web"):
                    await self._remote_runner.cleanup()
        finally:
            if self._runner:
                with shutdown_step("本地 Web"):
                    await self._runner.cleanup()

    def _ok(self, request) -> bool:
        if request.get("remote_account") is not None:
            return True
        token = request.query.get("token", "") or request.headers.get("X-Token", "")
        return bool(token) and secrets.compare_digest(token, self.token)

    def resolve_user(self, conv: str, name: str, user: str) -> str:
        """没有绑定 openid 时，先按名字找已有的人，避免又建一个 web:<名字>。"""
        user = (user or "").strip()
        if user and not user.startswith("web:"):
            return user
        for rel in self.world.relations.items:
            uid = rel.get("user_id") or ""
            if (rel.get("nickname") or "").strip() == (name or "").strip() and not uid.startswith("web:"):
                return uid
        return user or ("web:" + conv)

    def _bound_identity(self, account):
        # 回复地址固定绑定账号身份，历史沿用该用户已有的私聊会话。
        lane = "remote:" + hashlib.sha256(account.user_id.encode("utf-8")).hexdigest()
        relation = self.world.relations.get(account.user_id) or {}
        return lane, relation.get("nickname") or account.username, account.user_id

    def _admin_default_identity(self, account):
        # 登录名只用于鉴权。管理员的聊天身份先取账号绑定，再取 World 所有者。
        user = account.user_id or self.cfg.owner_id
        if not user:
            return None
        relation = self.world.relations.get(user) or {}
        name = relation.get("nickname") or user
        return "dad" if name == "爸爸" else name, name, user

    def _console_identity(self, fields, account):
        if account is not None and not any(fields.get(key) for key in ("conv", "name", "user")):
            default = self._admin_default_identity(account)
            if default:
                return default
        conv = fields.get("conv") or "dad"
        name = fields.get("name") or "爸爸"
        user = (fields.get("user") or "").strip()
        # 管理员显式选择的 web 身份也直接按 ID 读取，避免按同名关系改写身份。
        if not account or not user:
            user = self.resolve_user(conv, name, user)
        return conv, name, user

    # ---------- 页面 ----------
    async def handle_index(self, request):
        if not self._ok(request):
            return web.Response(status=403, text="forbidden: 需要 ?token=")
        account = request.get("remote_account")
        if account and not account.admin:
            from .remote_access import PAGES
            return web.FileResponse(PAGES / "remote_chat.html")
        page = PAGE
        if account:
            attrs = ' data-remote="true"'
            default = self._admin_default_identity(account)
            if default:
                for key, value in zip(("conv", "name", "user"), default):
                    attrs += f' data-{key}="{escape(value, quote=True)}"'
            page = page.replace("<script>", f"<script{attrs}>", 1)
        return web.Response(text=page, content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store"})

    # ---------- SSE ----------
    async def handle_events(self, request):
        if self._stopping:
            raise web.HTTPServiceUnavailable()
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        account = request.get("remote_account")
        bound = account is not None and not account.admin
        if bound:
            conv, name, user = self._bound_identity(account)
        else:
            conv, name, user = self._console_identity(request.query, account)

        queue: asyncio.Queue = asyncio.Queue(maxsize=64 if account else 0)
        self.queues[queue] = conv if bound else None
        log.info("SSE 连接：conv=%s name=%s user=%s", conv, name, user)

        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        })
        async def send(obj) -> None:
            await resp.write(("data: %s\n\n" % json.dumps(obj, ensure_ascii=False)).encode("utf-8"))

        try:
            await resp.prepare(request)
            await send({"type": "hello", "text": name})
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=25)
                except asyncio.TimeoutError:
                    item = ()
                if self._stopping or item is None or (account and request["remote_access"].account(request) is None):
                    break
                if item == ():
                    await resp.write(b": ping\n\n")
                else:
                    await send(item)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            self.queues.pop(queue, None)
            log.info("SSE 断开：conv=%s", conv)
        return resp

    # ---------- 入站 ----------
    async def handle_say(self, request):
        if not self._ok(request):
            return web.json_response({"error": "forbidden"}, status=403)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "bad json"}, status=400)

        text = body.get("text") if isinstance(body, dict) else None
        if not isinstance(text, str) or not text.strip():
            return web.json_response({"error": "empty"}, status=400)
        text = text.strip()
        account = request.get("remote_account")
        if account and not account.admin:
            if text.startswith("%"):
                return web.json_response({"error": "此账号只允许聊天"}, status=403)
            conv, name, user = self._bound_identity(account)
            conversation = "web:" + conv
            history_conversation = user
        else:
            if any(key in body and not isinstance(body[key], str) for key in ("conv", "name", "user")):
                return web.json_response({"error": "invalid identity"}, status=400)
            conv, name, user = self._console_identity(body, account)
            user = self.world.aliases.resolve(user)
            from .message_policy import is_user_blocked
            if is_user_blocked(self.world, user):
                return web.json_response({"ok": True})
            conversation = "web:" + conv
            history_conversation = user if account else ""
            if account:
                log.info("远程管理员操作：账号=%s 身份=%s", account.username, user)
            if await self.world.commands.handle(
                    user, name, text, channel="web",
                    reply=lambda out: self.broadcast(conv, out)):
                return web.json_response({"ok": True, "handled": True})

        from .scheduler import IncomingMessage
        from .message_policy import is_user_blocked
        if is_user_blocked(self.world, user):
            return web.json_response({"ok": True})
        await self.submit(IncomingMessage(
            user_id=user, text=text, nickname=name, scene="c2c",
            reply_to="web:" + conv, conversation=conversation,
            history_conversation=history_conversation))
        log.info("网页收到：%s（%s）", text[:40], conv)
        return web.json_response({"ok": True})

    # ---------- 查询 ----------
    async def handle_identities(self, request):
        if not self._ok(request):
            return web.json_response({"error": "forbidden"}, status=403)
        items = []
        for rel in self.world.relations.items:
            uid = rel.get("user_id", "")
            name = (rel.get("nickname") or "").strip()
            if not uid or not name:
                continue
            items.append({
                "user_id": uid,
                "name": name,
                "label": name + " " + self.world.ids.person_code(uid),
                "conv": ("dad" if name == "爸爸" else name) if uid.startswith("web:") else ("dad" if name == "爸爸" else name),
                "tags": rel.get("tags") or [],
            })
        items.sort(key=lambda x: (x["name"] != "爸爸", -len(x.get("tags") or [])))
        return web.json_response({"items": items})

    async def handle_history(self, request):
        if not self._ok(request):
            return web.json_response({"error": "forbidden"}, status=403)
        from .memory import conversation_key
        conv = request.query.get("conv", "dad")
        user = request.query.get("user", "") or ("web:" + conv)
        try:
            limit = max(1, min(100, int(request.query.get("limit", "30"))))
        except ValueError:
            limit = 30
        account = request.get("remote_account")
        if account is None:
            key = conversation_key(user, "web:" + conv, "c2c")
        elif account.admin:
            _, _, user = self._console_identity(request.query, account)
            key = self.world.aliases.resolve(user)
        else:
            key = account.user_id
        rows = self.world.memory.chat_log(key, limit=limit)
        items = []
        for r in rows:
            meta = r.get("meta") or {}
            if r.get("kind") == "say":
                items.append({"ts": r.get("ts", ""), "who": "鲸鲸",
                              "text": r.get("text", ""), "self": True})
            else:
                items.append({"ts": r.get("ts", ""), "who": meta.get("who") or "有人",
                              "text": r.get("text", ""), "self": False})
        return web.json_response({"items": items, "key": key})

    async def handle_room(self, request):
        if not self._ok(request):
            return web.json_response({"error": "forbidden"}, status=403)
        return web.json_response({"files": self.world.room.list_files()})

    async def handle_file(self, request):
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        try:
            text = self.world.room.read(request.query.get("path", ""), limit=20000)
        except Exception as exc:
            text = "读取失败：%s" % exc
        return web.Response(text=text, content_type="text/plain", charset="utf-8")

    async def handle_mod(self, request):
        if not self._ok(request):
            return web.json_response({"error": "forbidden"}, status=403)
        name = request.match_info.get("name", "")
        action = request.match_info.get("action", "")
        module = getattr(self.world.mods, "mods", {}).get(name)
        if module is None:
            return web.json_response({"error": "mod 没开"}, status=404)
        fn = (getattr(module, "WEB_ACTIONS", {}) or {}).get(action)
        if fn is None:
            return web.json_response({"error": "没有这个动作"}, status=404)
        payload = dict(request.query)
        if request.method == "POST":
            try:
                body = await request.json()
                if isinstance(body, dict):
                    payload.update(body)
            except Exception:
                pass
        try:
            result = fn(payload)
            if hasattr(result, "__await__"):
                result = await result
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=500)
        return web.json_response(result if isinstance(result, dict) else {"result": result})

    async def handle_audio(self, request):
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        name = (request.query.get("path") or "").strip().replace("\\", "/")
        if "/" in name or ".." in name or not name.endswith(".mp3"):
            return web.Response(status=404, text="not found")
        path = (self.world.cfg.audio_dir / name).resolve()
        try:
            path.relative_to(self.world.cfg.audio_dir.resolve())
        except ValueError:
            return web.Response(status=404, text="not found")
        if not path.is_file():
            return web.Response(status=404, text="not found")
        return web.FileResponse(path, headers={"Content-Type": "audio/mpeg",
                                               "Cache-Control": "max-age=300"})

    async def handle_faces(self, request):
        if not self._ok(request):
            return web.json_response({"error": "forbidden"}, status=403)
        from pathlib import Path as _Path
        path = _Path(__file__).resolve().parent.parent / "image" / "avatar" / "faces.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {"normal": {"image": "avatar/normal.png"}}
        return web.json_response({"faces": {k: v.get("image") for k, v in data.items()}})

    async def handle_prompts(self, request):
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        from .prompts_view import sections
        return web.json_response({"sections": sections(self.world)})

    async def handle_prompts_page(self, request):
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        from pathlib import Path as _Path
        path = _Path(__file__).resolve().parent / "web" / "prompts.html"
        return web.Response(text=path.read_text(encoding="utf-8"),
                            content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store"})

    async def handle_scene_page(self, request):
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        return self._page("scene.html")

    async def handle_avatar_page(self, request):
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        from pathlib import Path as _Path
        path = _Path(__file__).resolve().parent / "web" / "avatar.html"
        html = path.read_text(encoding="utf-8")
        max_ms = int(getattr(self.cfg, "speech_max_ms", 40000))
        inject = "<script>window.SPEECH_MAX_MS=%d;</script>" % max_ms
        html = html.replace("<head>", "<head>" + inject, 1)
        return web.Response(text=html, content_type="text/html", charset="utf-8")

    async def handle_gamepad_page(self, request):
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        return self._page("gamepad_page.html")

    async def handle_mod_phone(self, request):
        blank = ("<!doctype html><html><head><meta charset='utf-8'>"
                 "<style>html,body{margin:0;background:transparent;overflow:hidden}</style>"
                 "</head><body></body></html>")
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        name = request.match_info.get("name", "")
        module = (self.world.mods.mods or {}).get(name)
        if module is None:
            return web.Response(text=blank, content_type="text/html", charset="utf-8")
        checker = getattr(module, "phone_enabled", None)
        if callable(checker):
            try:
                if not checker().get("enabled"):
                    return web.Response(text=blank, content_type="text/html", charset="utf-8")
            except Exception:
                return web.Response(text=blank, content_type="text/html", charset="utf-8")
        from pathlib import Path as _Path
        path = _Path(__file__).resolve().parent.parent / "mod" / name / "web" / "phone.html"
        if not path.exists():
            return web.Response(status=404, text="no page")
        return web.Response(text=path.read_text(encoding="utf-8"),
                            content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store"})

    def _page(self, name: str):
        from pathlib import Path as _Path
        path = _Path(__file__).resolve().parent / "web" / name
        return web.Response(text=path.read_text(encoding="utf-8"),
                            content_type="text/html", charset="utf-8")

    async def handle_scene_events(self, request):
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        })
        await resp.prepare(request)
        queue = self.world.scene.subscribe()
        try:
            await resp.write(b"retry: 2000\n\n")
            while True:
                event = await queue.get()
                payload = json.dumps(event, ensure_ascii=False)
                await resp.write(("data: " + payload + "\n\n").encode("utf-8"))
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        finally:
            self.world.scene.unsubscribe(queue)
        return resp

    async def handle_room_scene(self, request):
        if not self._ok(request):
            return web.json_response({"error": "forbidden"}, status=403)
        try:
            return web.json_response(self.world.room.scene())
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=500)

    async def handle_asset(self, request):
        if not self._ok(request):
            return web.Response(status=403, text="forbidden")
        rel = request.query.get("path", "")
        try:
            path = self.world.images.resolve(rel, must_exist=True)
        except Exception as exc:
            return web.Response(status=404, text="找不到图片：%s" % exc)
        ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp"}.get(
                     path.suffix.lower(), "application/octet-stream")
        headers = {"Cache-Control": "max-age=60", "Content-Type": ctype}
        return web.FileResponse(path, headers=headers)

    async def handle_state(self, request):
        if not self._ok(request):
            return web.json_response({"error": "forbidden"}, status=403)
        state = self.world.state
        sched = getattr(self.world, "scheduler", None)
        runtime = {}
        if sched is not None:
            running = getattr(sched, "_running", None)
            runtime = {"queue": sched.queue.qsize(),
                       "current": running.job.kind if running else "",
                       "frames": len(getattr(sched, "_frames", {})),
                       "hangs": len(self.world.sessions.hangs),
                       "topic": self.world.group_followup.topic}
            runtime.update(sched.stats)
        return web.json_response({
            "text": state.mood_line(),
            "data": {
                "runtime": runtime,
                "mood": state.mood,
                "counters": state.data.get("counters", {}),
                "tasks": [t.get("title") for t in self.world.memory.open_tasks()],
                "long": self.world.memory.long_store.stats()["active"],
                "mid": len(self.world.memory.mid_hot()),
            },
        })

    # ---------- 出站 ----------
    async def broadcast(self, conv: str, text: str) -> None:
        self._push({"type": "say", "text": text, "conv": conv})

    def trace_sink(self, kind: str, payload: Any) -> None:
        self._push({"type": "trace", "kind": kind, "payload": payload})

    def _push(self, obj: Dict[str, Any]) -> None:
        for queue, lane in self.queues.items():
            if lane is not None and (obj.get("type") != "say" or obj.get("conv") != lane):
                continue
            try:
                queue.put_nowait(obj)
            except asyncio.QueueFull:
                # 慢连接留最近的事件，浏览器可重新读取会话历史。
                queue.get_nowait()
                queue.put_nowait(obj)
