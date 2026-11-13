"""Small JSON-RPC client. Never retries a mutation after an uncertain response."""
import json
import queue
import socket
import threading
import time
import websocket


class RPCRejected(RuntimeError):
    """The server explicitly rejected a request (not a lost response)."""


class RPC:
    def __init__(self, path, event=lambda *args: None, tool=None):
        sock = socket.socket(socket.AF_UNIX)
        sock.connect(str(path))
        self.ws = websocket.create_connection('ws://localhost/', socket=sock,
                                               suppress_origin=True, timeout=60)
        self.pending, self.lock, self.counter = {}, threading.Lock(), 0
        self.events = queue.Queue()
        self.event = event
        self.tool = tool
        self.alive = True
        threading.Thread(target=self.read, daemon=True).start()
        threading.Thread(target=self.dispatch, daemon=True).start()
        self.call('initialize', {'clientInfo': {'name': 'codex_prover', 'version': '0.1'},
                                'capabilities': {'experimentalApi': True}})
        self.send({'method': 'initialized', 'params': {}})

    def send(self, obj):
        with self.lock:
            self.ws.send(json.dumps(obj))

    def call(self, method, params=None):
        with self.lock:
            self.counter += 1
            ident = self.counter
            q = self.pending[ident] = queue.Queue()
        self.send({'id': ident, 'method': method, 'params': params or {}})
        try:
            result = q.get(timeout=60)
        except queue.Empty:
            raise RuntimeError(f'Uncertain outcome of {method}; inspect native state before retrying')
        finally:
            self.pending.pop(ident, None)
        if 'error' in result:
            if isinstance(result['error'],dict):
                raise RPCRejected(str(result['error']))
            raise RuntimeError(str(result['error']))
        return result['result']

    def read(self):
        try:
            while self.alive:
                try:
                    raw = self.ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if not raw:
                    break
                obj = json.loads(raw)
                if 'method' in obj:
                    # No unreviewed permission escalation or interactive blocking.
                    if 'id' in obj:
                        if obj['method']=='item/tool/call' and self.tool:
                            try:
                                result=self.tool(obj['params'])
                                self.send({'id':obj['id'],'result':result})
                            except Exception as e:
                                self.send({'id':obj['id'],'result':{'success':False,
                                    'contentItems':[{'type':'inputText','text':str(e)}]}})
                        else:
                            self.send({'id': obj['id'], 'error': {'code': -32000,
                                       'message': 'Unattended client: request declined'}})
                    else:
                        self.events.put(obj)
                elif obj.get('id') in self.pending:
                    self.pending[obj['id']].put(obj)
        except (websocket.WebSocketConnectionClosedException, OSError):
            pass  # EOF and connection reset are handled by the disconnect event.
        finally:
            self.alive = False
            for q in list(self.pending.values()):
                q.put({'error': 'Runtime disconnected; mutation outcome may be uncertain'})
            self.events.put({'method': 'connection/lost', 'params': {'disconnectedAt':time.time()}})

    def dispatch(self):
        while True:
            obj = self.events.get()
            try:
                self.event(obj['method'], obj.get('params', {}))
                if obj['method']=='connection/lost':
                    return
            except Exception:
                import logging
                logging.exception('Event handling failed')
