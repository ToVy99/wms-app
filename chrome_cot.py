"""Native COT controls with web v1.4 logic and Chrome-owned WMS transport.

All Playwright objects live on one worker thread. No cookies are copied into
Python requests, and no browser/API operation starts at application startup.
"""
import json
import os
import queue
import threading
from sku_search_engine import SKU_SEARCH_JS
import time
import unicodedata
import re
from pathlib import Path
from chrome_visibility import set_chrome_visible
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, QThread, Signal, Slot, QTimer, QDate, Qt
from PySide6.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout, QPushButton, QLabel, QComboBox, QDateEdit, QTableWidget, QTableWidgetItem, QAbstractItemView, QHeaderView, QDialog, QDialogButtonBox, QTimeEdit, QCheckBox, QLineEdit, QTextEdit, QMessageBox, QGridLayout, QFrame, QProgressBar, QSizePolicy, QScrollArea, QFileDialog, QMenu)
from playwright.sync_api import sync_playwright
from cot_logic import DEFAULT_CONFIG, time_range, exht_day_offset, exht_range, exht_params, export_body, choose_job, parse_report, status_name, progress, URL_EXPORT_LIST, URL_EXPORT, URL_ORDER
from cot_widgets import CopyTable, SlidingOrders, LoadingSpinner
from dashboard_visuals import symbol_pixmap, nav_icon, OrderBadgeDelegate
import base64
import copy
from collections import Counter

ORIGIN = 'https://wms.ssc.shopee.vn'

def chrome_profile_dir():
    """Persistent per-Windows-user Chrome profile, never part of EXE/source."""
    base = os.environ.get('LOCALAPPDATA')
    return (Path(base) if base else Path.home() / 'AppData' / 'Local') / 'IntraCity_3.6_TEST' / 'ChromeProfile'

API_PATHS = {
    '/api/v2/apps/process/outbound/salesorder/search_order',
    '/api/v2/apps/basic/reportcenter/create_export_task',
    '/api/v2/apps/basic/reportcenter/search_export_task',
    '/api/v2/apps/process/taskcenter/pickingtask/search_sales_sub_picking_task',
}


def validate_request(msg):
    kind = msg.get('type')
    parts = urlsplit(str(msg.get('url', '')))
    if parts.scheme != 'https' or parts.netloc != 'wms.ssc.shopee.vn':
        raise ValueError('Chỉ gọi WMS trong phiên Chrome.')
    if kind == 'WMS_SKU_SEARCH':
        if msg.get('url') != URL_ORDER or not isinstance(msg.get('upc'),str) or not msg['upc'].strip():
            raise ValueError('Yêu cầu tìm SKU không hợp lệ.')
        return
    if kind == 'WMS_DOWNLOAD':
        if not parts.path.startswith('/oss_downloads_v2/'):
            raise ValueError('Link tải không phải report WMS.')
    elif kind in ('WMS_GET', 'WMS_POST'):
        if parts.path not in API_PATHS:
            raise ValueError('API không thuộc chức năng WMS của ứng dụng.')
        if kind == 'WMS_POST' and not isinstance(msg.get('body'), dict):
            raise ValueError('Nội dung yêu cầu không hợp lệ.')
    else:
        raise ValueError('Yêu cầu không được hỗ trợ.')


# Executed inside the signed-in WMS tab, not in Qt's local renderer.
FETCH_JS = r'''async ({url, method, body, binary}) => {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), binary ? 90000 : 25000);
  try {
    const opt = {method, credentials:'include', signal:ctrl.signal};
    if (!binary) opt.headers = {'Content-Type':'application/json;charset=UTF-8','X-CCTV-Tenant-Id':'WMS'};
    if (method === 'POST') opt.body = JSON.stringify(body);
    const resp = await fetch(url, opt);
    if (!resp.ok) throw new Error('HTTP '+resp.status+(resp.status===429?' · WMS giới hạn yêu cầu; đã dừng.':''));
    if (binary) {
      const bytes = new Uint8Array(await resp.arrayBuffer());
      let text='';
      for(let i=0;i<bytes.length;i+=32768) text+=String.fromCharCode(...bytes.subarray(i,i+32768));
      return {success:true,data:btoa(text)};
    }
    let res;
    try {res=await resp.json()} catch {return {success:false,error:'WMS không trả JSON. Hãy kiểm tra đăng nhập trong Chrome.',auth:true}}
    if(res && res.retcode===0) return {success:true,data:res.data??{}};
    return {success:false,error:res?.message||'Lỗi WMS',auth:res?.retcode===10001};
  } catch(e) {return {success:false,error:e.name==='AbortError'?'WMS phản hồi quá lâu; đã dừng, không tự thử lại.':e.message}}
  finally {clearTimeout(timer)}
}'''


# Only a read-only, bounded WMS request verifies whether the saved session is valid.
AUTH_CHECK_JS = r'''async (url) => {
  try {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 9000);
    let response;
    try {
      response = await fetch(url, {method:'GET',credentials:'include',signal:controller.signal,
        headers:{'X-CCTV-Tenant-Id':'WMS'}});
    } finally {clearTimeout(timeout);}
    if (!response.ok) return false;
    const data = await response.json();
    return !!(data && data.retcode === 0);
  } catch (_) { return false; }
}'''

# SKU uses the supplied extension's response/auth rules and has no 25s timer.
SKU_FETCH_JS = r'''async ({url,body}) => {
const ALLOWED_PREFIX = 'https://wms.ssc.shopee.vn/api/';
async function wmsPost(url, body) {
  if (typeof url !== 'string' || !url.startsWith(ALLOWED_PREFIX)) {
    throw new Error('URL không được phép');
  }
  const resp = await fetch(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json;charset=UTF-8',
      'X-CCTV-Tenant-Id': 'WMS'
    },
    credentials: 'include',
    body: JSON.stringify(body)
  });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);

  let res;
  try { res = await resp.json(); }
  catch { const e = new Error('Phản hồi không hợp lệ (có thể chưa đăng nhập WMS)'); e.auth = true; throw e; }

  if (res && res.retcode === 0 && res.data) return res.data;
  if (res && res.retcode === 10001) { const e = new Error('Chưa đăng nhập WMS!'); e.auth = true; throw e; }
  throw new Error(res?.message || 'Lỗi lấy dữ liệu');
}

try {return {success:true,data:await wmsPost(url,body)}} catch(e) {return {success:false,error:e.message,auth:!!e.auth}}
}'''


class ChromeWorker(QThread):
    result = Signal(str, str)
    state = Signal(bool, str)
    skuProgress = Signal(str,str)
    chromeVisibility = Signal(bool)
    chromeCountdown = Signal(int)
    workflowReady = Signal()

    def __init__(self, auto_hide=True, hide_delay=10):
        super().__init__()
        self.auto_hide=bool(auto_hide)
        self.hide_delay=max(0,min(300,int(hide_delay)))
        self._visible=True
        self._hold_visible=False
        self._auth_valid=False
        self._authenticated_at=None
        self._hide_at=None
        self._last_countdown=None
        self._last_probe=0.0
        self._hide_retry_after=0.0
        self._work_ready=False
        self._ready_at=None
        self._profile=None
        self.commands = queue.Queue()
        self.network_requests = 0
        self._sku_events={};self._sku_lock=threading.Lock()

    def set_browser_visible(self, visible):
        self.commands.put((None,{'type':'_CHROME_VISIBLE','visible':bool(visible)}))

    def set_auto_hide(self, enabled, seconds):
        self.commands.put((None,{'type':'_AUTO_HIDE','enabled':bool(enabled),
                                'seconds':max(0,min(300,int(seconds)))}))

    def _visibility(self, visible):
        if self._profile is None:
            return False
        try:
            if not set_chrome_visible(self._profile,visible):
                return False
        except (OSError,ValueError,RuntimeError,TypeError):
            return False
        self._visible=visible
        self.chromeVisibility.emit(visible)
        return True

    def _auth_tick(self, context, now):
        if self._auth_valid:
            if not self._work_ready and not self._hold_visible and self._ready_at is not None and now>=self._ready_at:
                self._work_ready=True
                self.workflowReady.emit()
            if self._hide_at is not None and self.auto_hide and not self._hold_visible:
                remaining=max(0,int(self._hide_at-now+0.999))
                if remaining!=self._last_countdown:
                    self._last_countdown=remaining
                    self.chromeCountdown.emit(remaining)
                if now>=self._hide_at and now>=self._hide_retry_after:
                    if self._visibility(False):
                        self._hide_at=None
                    else:
                        self._hide_retry_after=now+1
            return
        if now-self._last_probe<5:
            return
        self._last_probe=now
        try:
            page=self.find_page(context)
            if any(token in page.url.lower() for token in ('/login','/signin','/sso/','/auth/')):
                return
            if not page.evaluate(AUTH_CHECK_JS,URL_EXPORT_LIST):
                self._needs_login=True
                return
        except Exception:
            self._needs_login=True
            return
        self._auth_valid=True
        self._authenticated_at=now
        self.state.emit(True,'Phiên WMS đã xác thực · Vui lòng chọn đúng kho trước khi tiếp tục.')
        self._ready_at=now+(self.hide_delay if self._needs_login else 0)
        if self.auto_hide and not self._hold_visible:
            self._hide_at=self._ready_at
        if not self._needs_login and not self._hold_visible:
            self._work_ready=True
            self.workflowReady.emit()

    def enqueue(self, request_id, msg):
        if msg.get('type')=='WMS_SKU_SEARCH':
            with self._sku_lock:self._sku_events[request_id]=threading.Event()
        self.commands.put((request_id, msg))

    def cancel_sku(self,request_id):
        with self._sku_lock:
            event=self._sku_events.get(request_id)
            if event:event.set()
    def sku_cancelled(self,request_id):
        with self._sku_lock:
            event=self._sku_events.get(request_id)
            return event is None or event.is_set() or self.isInterruptionRequested()
    def cancel_all_sku(self):
        with self._sku_lock:
            for event in self._sku_events.values():event.set()
    def _sku_progress(self,request_id,message):
        if not self.sku_cancelled(request_id):self.skuProgress.emit(request_id,str(message))
    @staticmethod
    def find_page(context):
        # The user may navigate to another warehouse or open a new WMS tab.
        for page in reversed(context.pages):
            if page.is_closed():
                continue
            p = urlsplit(page.url)
            if p.scheme == 'https' and p.netloc == 'wms.ssc.shopee.vn':
                return page
        raise RuntimeError('Không còn tab WMS. Bấm Đăng nhập WMS để mở lại Chrome.')

    def run(self):
        try:
            with sync_playwright() as pw:
                profile_dir = chrome_profile_dir()
                self._profile=profile_dir
                self._needs_login=not (profile_dir/'Local State').is_file()
                profile_dir.mkdir(parents=True,exist_ok=True)
                context = pw.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),channel='chrome',
                    headless=False,no_viewport=True,timeout=15000)
                try:
                    context.expose_binding('__intraSkuCancelled',lambda source,rid:self.sku_cancelled(rid))
                    context.expose_binding('__intraSkuProgress',lambda source,rid,message:self._sku_progress(rid,message))
                    page = context.new_page()
                    try:
                        page.goto(ORIGIN, wait_until='domcontentloaded', timeout=20000)
                    except Exception:
                        if not context.pages:
                            raise RuntimeError('Chrome đã đóng.')
                    self.chromeVisibility.emit(True)
                    self.state.emit(False,'Chrome đã mở · Đang xác nhận đăng nhập WMS và kho…')
                    while not self.isInterruptionRequested():
                        try:
                            request_id, msg = self.commands.get_nowait()
                        except queue.Empty:
                            try:
                                pages = [p for p in context.pages if not p.is_closed()]
                                if not pages:break
                                pages[-1].wait_for_timeout(150)
                                self._auth_tick(context,time.monotonic())
                            except Exception:
                                break
                            continue
                        if msg.get('type')=='_CHROME_VISIBLE':
                            visible=msg['visible']
                            if not visible and not self._auth_valid:
                                self.state.emit(False,'Hãy đăng nhập WMS và chọn kho trước khi ẩn Chrome.')
                                continue
                            if visible:
                                self._hold_visible=True
                                self._hide_at=None
                            else:
                                self._hold_visible=False
                                self._hide_at=None
                            if self._visibility(visible) and not visible and self._auth_valid and not self._work_ready:
                                self._work_ready=True
                                self.workflowReady.emit()
                            continue
                        if msg.get('type')=='_AUTO_HIDE':
                            self.auto_hide=msg['enabled']
                            self.hide_delay=msg['seconds']
                            if self._auth_valid and not self._work_ready and self._needs_login:
                                self._ready_at=time.monotonic()+self.hide_delay
                            if not self.auto_hide:self._hide_at=None
                            elif self._auth_valid and not self._hold_visible and self._visible:
                                self._hide_at=time.monotonic()+self.hide_delay
                            continue
                        try:
                            validate_request(msg)
                            target = self.find_page(context)
                            # Refuse a login page; the user completes login themselves.
                            if any(x in urlsplit(target.url).path.lower().split('/') for x in ('login','signin','sso','auth')):
                                raise RuntimeError('Hãy đăng nhập và chọn kho trong Chrome trước khi tải COT.')
                            if msg['type']=='WMS_SKU_SEARCH':
                                if self.sku_cancelled(request_id):response={'success':False,'cancelled':True}
                                else:response=target.evaluate(SKU_SEARCH_JS,{'upc':msg['upc'],'requestId':request_id})
                                self.network_requests+=response.get('requests',0)
                            else:
                                self.network_requests += 1
                                sku_search = request_id.startswith('sku-') and msg['type']=='WMS_POST' and urlsplit(msg['url']).path in {
                                    '/api/v2/apps/process/outbound/salesorder/search_order',
                                    '/api/v2/apps/process/taskcenter/pickingtask/search_sales_sub_picking_task',
                                }
                                response = target.evaluate(SKU_FETCH_JS if sku_search else FETCH_JS, {
                                    'url': msg['url'],
                                    'method': 'POST' if msg['type'] == 'WMS_POST' else 'GET',
                                    'body': msg.get('body'), 'binary': msg['type'] == 'WMS_DOWNLOAD',
                                })
                        except Exception as exc:
                            response = {'success':False,'error':str(exc)}
                        if response.get('auth'):
                            self._auth_valid=False
                            self._work_ready=False
                            self._ready_at=None
                            self._needs_login=True
                            self._hold_visible=False
                            self._hide_at=None
                            self._visibility(True)
                            self.state.emit(False,'Phiên WMS hết hạn · Hãy đăng nhập lại trong Chrome.')
                        with self._sku_lock:self._sku_events.pop(request_id,None)
                        self.result.emit(request_id, json.dumps(response, ensure_ascii=False))
                finally:
                    context.close()
        except Exception as exc:
            self.state.emit(False, f'Không mở/giữ được Chrome: {exc} · Nếu Chrome đang mở bằng cùng hồ sơ IntraCity, hãy đóng cửa sổ đó rồi thử lại.')
        finally:
            self.cancel_all_sku()
            with self._sku_lock:self._sku_events.clear()
            while True:
                try:
                    request_id, _ = self.commands.get_nowait()
                except queue.Empty:
                    break
                self.result.emit(request_id, json.dumps({'success':False,'error':'Phiên Chrome đã đóng.'}))
            self.state.emit(False, 'Chrome đã đóng · Bấm Đăng nhập WMS để kết nối lại.')


class NativeBridge(QObject):
    completed = Signal(str, str)
    sessionChanged = Signal(bool, str)
    skuProgress = Signal(str,str)
    chromeVisibilityChanged = Signal(bool)
    chromeCountdownChanged = Signal(int)

    def __init__(self, config, save_config, parent=None):
        super().__init__(parent)
        self.config = config
        self.save_config = save_config
        self.worker = None
        self.connected = False
        self.session_message='Chưa kết nối WMS.'
        self.mode='chrome'; self.workers={}; self.states={}; self.inflight=set()
        self.auto_hide=bool(config.get('chrome_auto_hide',True))
        self.hide_delay=10
        self._on_connected={}
        self._reconnect_budget=0

    def connect_chrome(self):
        self._connect_mode('chrome',lambda:ChromeWorker(self.auto_hide,self.hide_delay))

    def ensure_chrome_connection(self,key,callback):
        if self.connected:
            QTimer.singleShot(0,callback)
            return True
        if self.mode!='chrome':return False
        self._on_connected[key]=callback
        self._reconnect_budget=1
        worker=self.workers.get('chrome')
        if worker is None or not worker.isRunning():
            self.connect_chrome()
        return True

    def cancel_deferred(self,key):
        self._on_connected.pop(key,None)

    def set_auto_hide(self,enabled,seconds=None):
        self.auto_hide=bool(enabled)
        self.hide_delay=10
        self.config['chrome_auto_hide']=self.auto_hide
        self.config['chrome_auto_hide_seconds']=self.hide_delay
        self.save_config(self.config)
        worker=self.workers.get('chrome')
        if worker is not None and worker.isRunning() and hasattr(worker,'set_auto_hide'):
            worker.set_auto_hide(self.auto_hide,self.hide_delay)

    def show_chrome(self):
        if self.mode!='chrome':return False
        worker=self.workers.get('chrome')
        if worker is None or not worker.isRunning():
            self.connect_chrome()
            return True
        worker.set_browser_visible(True)
        return True

    def hide_chrome(self):
        if self.mode!='chrome':return False
        worker=self.workers.get('chrome')
        if worker is None or not worker.isRunning():return False
        worker.set_browser_visible(False)
        return True

    def connect_extension(self):
        from extension_bridge import ExtensionWorker
        self._connect_mode('extension',ExtensionWorker)

    def disconnect_extension(self):
        worker=self.workers.get('extension')
        message='Đã ngắt kết nối tiện ích Chrome.'
        self.states['extension']=(False,message)
        if self.mode=='extension':self._state(False,message)
        if worker and worker.isRunning():worker.disconnect_session()

    def _connect_mode(self,mode,factory):
        if self.inflight:
            self.sessionChanged.emit(self.connected,'Đang có tác vụ WMS; hãy chờ hoàn tất trước khi đổi kết nối.');return
        worker=self.workers.get(mode)
        if worker is None or not worker.isRunning():
            worker=factory(); self.workers[mode]=worker;self.states[mode]=(False,'Đang mở kết nối…')
            worker.result.connect(self._completed)
            worker.skuProgress.connect(self.skuProgress)
            worker.state.connect(lambda connected,message,m=mode,w=worker:self._worker_state(m,w,connected,message))
            if mode=='chrome':
                if hasattr(worker,'chromeVisibility'):
                    worker.chromeVisibility.connect(self.chromeVisibilityChanged)
                if hasattr(worker,'chromeCountdown'):
                    worker.chromeCountdown.connect(self.chromeCountdownChanged)
                if hasattr(worker,'workflowReady'):
                    worker.workflowReady.connect(lambda w=worker:self._worker_ready(w))
                if hasattr(worker,'finished'):
                    worker.finished.connect(lambda m=mode,w=worker:self._worker_finished(m,w))
            worker.start()
        self.mode=mode;self.worker=worker
        self._state(*self.states[mode])

    def _worker_state(self,mode,worker,connected,message):
        if self.workers.get(mode) is not worker:return
        self.states[mode]=(connected,message)
        if self.mode==mode:self._state(connected,message)
        if connected and mode=='chrome' and self.mode==mode:
            self._reconnect_budget=0
            if not hasattr(worker,'workflowReady'):
                self._worker_ready(worker)

    def _worker_ready(self,worker):
        if self.workers.get('chrome') is not worker or self.mode!='chrome' or not self.connected:
            return
        callbacks=self._on_connected.copy()
        self._on_connected.clear()
        for callback in callbacks.values():QTimer.singleShot(0,callback)

    def _worker_finished(self,mode,worker):
        if self.workers.get(mode) is not worker or mode!='chrome':return
        if self._on_connected and self._reconnect_budget>0 and not self.connected:
            self._reconnect_budget-=1
            QTimer.singleShot(0,self.connect_chrome)
        elif self._on_connected and not self.connected:
            self._on_connected.clear()
            self.sessionChanged.emit(False,'Không kết nối được Chrome. Bấm Tải dữ liệu để thử lại.')

    def _completed(self,rid,raw):
        self.inflight.discard(rid);self.completed.emit(rid,raw)

    @Slot(bool, str)
    def _state(self, connected, message):
        self.connected = connected
        self.session_message=message
        self.sessionChanged.emit(connected, message)

    @Slot(str, str)
    def request(self, request_id, raw):
        try:
            msg = json.loads(raw)
            kind = msg.get('type')
            if kind == 'STORAGE_GET':
                data = self.config.get('cot_web_v14', {})
                self.completed.emit(request_id, json.dumps({'success':True,'data':data}))
                return
            if kind == 'STORAGE_SET':
                self.config['cot_web_v14'] = msg['value']
                if not self.save_config(self.config):
                    raise RuntimeError('Không lưu được cài đặt COT.')
                self.completed.emit(request_id, '{"success":true}')
                return
            if kind == 'COPY':
                QApplication.clipboard().setText(str(msg.get('text', '')))
                self.completed.emit(request_id, '{"success":true}')
                return
            validate_request(msg)
            if not self.connected or not self.worker or not self.worker.isRunning():
                raise RuntimeError('Bấm Đăng nhập WMS, đăng nhập và chọn kho trong Chrome trước.')
            if self.worker.commands.qsize() >= 20:
                raise RuntimeError('Đang có tác vụ WMS; chờ tác vụ hiện tại hoàn tất.')
            self.inflight.add(request_id)
            self.worker.enqueue(request_id, msg)
        except Exception as exc:
            self.completed.emit(request_id, json.dumps({'success':False,'error':str(exc)}, ensure_ascii=False))

    def cancel_sku(self,request_id):
        if self.worker:self.worker.cancel_sku(request_id)

    def stop(self, timeout=1500):
        workers=set(self.workers.values())
        if self.worker:workers.add(self.worker)
        for worker in workers:
            if worker.isRunning():worker.cancel_all_sku();worker.requestInterruption()
        ok=True
        for worker in workers:
            if worker.isRunning():ok=worker.wait(timeout) and ok
        return ok

class ReportParser(QThread):
    ready = Signal(object)
    failed = Signal(str)
    def __init__(self, data, name, key, parent):
        super().__init__(parent)
        self.data,self.name,self.key = data,name,key
    def run(self):
        try: self.ready.emit(parse_report(self.data,self.name,self.key))
        except Exception as exc: self.failed.emit(str(exc))



class MetricCard(QFrame):
    def __init__(self, title, start, end, accent, parent=None):
        super().__init__(parent)
        self.setObjectName('metricCard')
        self.setProperty('preserveThemeColors',True)
        self.setFixedHeight(99)
        self.setStyleSheet(f'QFrame#metricCard {{background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 {start},stop:1 {end}); border:1px solid {accent}; border-radius:13px;}} QLabel {{border:0; background:transparent;}}')
        self.box=layout=QVBoxLayout(self); layout.setContentsMargins(10,8,10,7); layout.setSpacing(3)
        top=QHBoxLayout(); top.setSpacing(8)
        kind='percent' if '%' in title or 'TỶ LỆ' in title else ('truck' if 'OUTBOUND' in title else 'cube')
        mark=QLabel(); mark.setPixmap(symbol_pixmap(kind,accent,40,start)); mark.setFixedSize(40,40); top.addWidget(mark,0,Qt.AlignmentFlag.AlignTop)
        detail=QVBoxLayout(); detail.setSpacing(0); top.addLayout(detail,1)
        caption=QLabel(title); caption.setStyleSheet('color:#ffffff; font-size:11px; font-weight:800;')
        self.value=QLabel('0'); self.value.setStyleSheet('color:#ffffff; font-size:29px; font-weight:900;')
        self.note=QLabel(); self.note.setStyleSheet('color:#e2edff; font-size:11px;')
        detail.addWidget(caption); detail.addWidget(self.value); layout.addLayout(top); layout.addWidget(self.note)

class StatusButton(QPushButton):
    def __init__(self, label, count, parent=None):
        super().__init__(parent)
        self.setCheckable(True); self.setMinimumHeight(36); self.setMinimumWidth(72)
        self.label=label
        self.setAccessibleName(f'{label} ({count})')
        self.setStyleSheet('QPushButton {background:#292b3f; border:1px solid #484b65; border-radius:8px;} QPushButton:hover {background:#363951;} QPushButton:checked {background:#3b3528; border:2px solid #ff9d37;} QPushButton:disabled {background:#232436;}')
        box=QVBoxLayout(self); box.setContentsMargins(8,5,8,5); box.setSpacing(0)
        self.number=number=QLabel(f'{count:,}'.replace(',','.')); number.setAlignment(Qt.AlignmentFlag.AlignCenter)
        number.setStyleSheet('background:transparent; border:0; color:#ffffff; font-size:18px; font-weight:800;')
        title=QLabel(label); title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet('background:transparent; border:0; color:#cbd0e5; font-size:11px;')
        for widget in (number,title):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents); box.addWidget(widget)

    def set_count(self,count):
        self.number.setText(f'{count:,}'.replace(',','.'))
        self.setAccessibleName(f'{self.label} ({count})')


class ChromeCotTab(QWidget):
    def __init__(self, config, save_config, parent=None):
        super().__init__(parent)
        self.bridge = NativeBridge(config, save_config, self)
        saved = config.get('cot_web_v14',{}).get('intracityConfigV11')
        self.config = copy.deepcopy(saved or DEFAULT_CONFIG)
        # Upgrade carrier IDs while preserving saved COT times.
        for key, defaults in DEFAULT_CONFIG.items():
            if key in self.config:
                self.config[key]["channels"] = list(defaults["channels"])
        self.orders=[]; self.selected=set(); self.area_loaded=set()
        self.active_status=None; self.active_area=None; self.active_wave=None; self.picked_baskets_only=False
        self.report_bytes=None; self.saved_report_name=None
        self.loaded_scope=None; self.loading_dataset=False; self.refresh_failed=False
        self.pending={}; self.counter=0; self.busy=False; self.parser=None
        self.bridge.completed.connect(self.completed)
        self.bridge.sessionChanged.connect(lambda _,text: self.message.setText(text))
        layout=QVBoxLayout(self); layout.setContentsMargins(8,8,8,8); layout.setSpacing(6)
        self.sliding=SlidingOrders(config,save_config,self); layout.addWidget(self.sliding,1)
        header=QHBoxLayout(self.sliding.upper); header.setContentsMargins(0,0,0,0); header.setSpacing(10)
        lower=QVBoxLayout(self.sliding.lower); lower.setContentsMargins(0,0,0,0); lower.setSpacing(4)
        drag_row=QHBoxLayout(); lower.addLayout(drag_row)
        drag_row.addWidget(self.sliding.handle,1)
        self.collapse=QPushButton(); self.collapse.setFixedHeight(24); drag_row.addWidget(self.collapse)
        self.sliding.positionChanged.connect(lambda n:self.collapse.setText('Mở thống kê' if n==0 else 'Thu gọn thống kê'))
        self.collapse.clicked.connect(self.sliding.toggle)
        self.collapse.setText('Mở thống kê' if self.sliding.reveal==0 else 'Thu gọn thống kê')
        self.controls_panel=QFrame(); self.controls_panel.setObjectName('cotControls'); self.controls_panel.setStyleSheet('QFrame#cotControls {background:#181825; border:1px solid #393c52; border-radius:13px;}'); left=QVBoxLayout(self.controls_panel); left.setContentsMargins(10,9,10,8); left.setSpacing(5)
        header.addWidget(self.controls_panel,3)
        top=QHBoxLayout(); left.addLayout(top)
        self.carrier=QComboBox()
        for k,c in self.config.items(): self.carrier.addItem(c['name'],k)
        self.date=QDateEdit(QDate.currentDate()); self.date.setCalendarPopup(True); self.date.setDisplayFormat('dd/MM/yyyy')
        self.load=QPushButton('Tải dữ liệu'); self.load.setIcon(nav_icon('chart','#ffffff')); self.load.clicked.connect(self.fetch_dataset)
        self.load.setProperty('preserveThemeColors',True)
        self.load.setCursor(Qt.CursorShape.PointingHandCursor)
        self.load.setStyleSheet('QPushButton {background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #ff9b22,stop:1 #ea6200); color:#ffffff; border:1px solid #ffb568; border-radius:10px; padding:5px 12px; font-weight:800;} QPushButton:hover {background:#ffd16a; border-color:#fff0b6;} QPushButton:pressed {background:#f39b20;} QPushButton:disabled {background:#bca77a; color:#463b29; border-color:#cabb99;}')
        self.loading_indicator=QWidget(); indicator=QHBoxLayout(self.loading_indicator)
        indicator.setContentsMargins(0,0,0,0); indicator.setSpacing(4)
        self.spinner=LoadingSpinner(); indicator.addWidget(self.spinner)
        self.loading_stage=QLabel(); self.loading_stage.setFixedWidth(76); self.loading_stage.setWordWrap(False)
        self.loading_stage.setStyleSheet('font-size:11px; color:#89b4fa; font-weight:600;')
        indicator.addWidget(self.loading_stage); self.loading_indicator.hide()
        self.settings=QPushButton('⋯'); self.settings.setToolTip('Khung giờ COT'); self.settings.setFixedWidth(30); self.settings.setStyleSheet('padding:1px; font-size:18px;'); self.settings.clicked.connect(self.open_settings)
        self.carrier.setMinimumWidth(95); self.date.setFixedWidth(120)
        self.save_report=QPushButton(nav_icon('excel','#44d89b'),'Lưu Excel gốc'); self.save_report.setEnabled(False); self.save_report.clicked.connect(self.save_original_report)
        for w in (self.carrier,self.date,self.load,self.save_report,self.settings): top.addWidget(w)
        policy=self.loading_indicator.sizePolicy(); policy.setRetainSizeWhenHidden(True); self.loading_indicator.setSizePolicy(policy)
        top.addWidget(self.loading_indicator)
        top.addStretch()
        self.cot_row=QGridLayout(); left.addLayout(self.cot_row); self.cot_buttons=[]; self.cot_id=None
        self.range_label=QLabel(); self.range_label.setWordWrap(True); left.addWidget(self.range_label)
        metrics=QHBoxLayout(); metrics.setSpacing(8); left.addLayout(metrics)
        self.total_card=MetricCard('TỔNG ĐƠN','#1254b6','#092951','#38caff')
        self.total_card.note.setText('Đơn hợp lệ · đã loại Cancel')
        self.outbound_card=MetricCard('ĐƠN OUTBOUND','#087a59','#103a37','#43e9ac')
        self.outbound_card.note.setText('Đã hoàn thành Outbound')
        self.percent_card=MetricCard('TỶ LỆ OUTBOUND','#7626b7','#351c65','#db83ff')
        self.percent_card.value.setStyleSheet('background:transparent; border:0; color:#ffffff; font-size:28px; font-weight:900;')
        self.outbound_progress=QProgressBar(); self.outbound_progress.setRange(0,1000); self.outbound_progress.setTextVisible(False); self.outbound_progress.setFixedHeight(7)
        self.outbound_progress.setStyleSheet('QProgressBar {background:#251943; border:0; border-radius:3px;} QProgressBar::chunk {background:#86ffdd; border-radius:3px;}')
        self.percent_card.box.addWidget(self.outbound_progress)
        for card in (self.total_card,self.outbound_card,self.percent_card): metrics.addWidget(card,1)
        self.summary=QLabel(); self.summary.setStyleSheet('color:#c4c9df;'); left.addWidget(self.summary)
        left.addStretch()
        self.status_panel=QFrame(); self.status_panel.setMinimumWidth(340); self.status_panel.setFixedHeight(246)
        self.status_panel.setStyleSheet('QFrame {background:#202132; border:1px solid #393c52; border-radius:10px;}')
        right=QVBoxLayout(self.status_panel); right.setContentsMargins(10,8,10,8); right.setSpacing(6)
        title=QLabel('▥  TRẠNG THÁI · BẤM ĐỂ XEM ĐƠN'); title.setStyleSheet('border:0; color:#c4c9df; font-size:11px; font-weight:700;'); right.addWidget(title)
        self.status_row=QGridLayout(); self.status_row.setSpacing(4); right.addLayout(self.status_row); right.addStretch()
        self.status_buttons={}
        # Keep every status in a stable slot, including zero counts.
        for ix,code in enumerate([None,3,14,0,1,2,5,6,9,10,11,12,13]):
            button=StatusButton('Tổng' if code is None else status_name(code),0)
            button.setFixedHeight(43)
            button.clicked.connect(lambda _,s=code: self.select_status(s))
            self.status_buttons[code]=button
            self.status_row.addWidget(button,ix//4,ix%4)
        header.addWidget(self.status_panel,2)
        filters=QHBoxLayout(); lower.addLayout(filters)
        self.area=QComboBox(); self.wave=QComboBox()
        self.area.setMinimumWidth(110); self.wave.setMinimumWidth(155); self.wave.setMaximumWidth(280)
        self.wave.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.wave.view().setMinimumWidth(360)
        self.wave.currentTextChanged.connect(self.wave.setToolTip)
        self.area.hide()  # Keep the data model; only the Area picker is removed.
        filters.addWidget(QLabel('Wave Type')); filters.addWidget(self.wave)
        self.basket_filter=QPushButton('Picked có mã rổ'); self.basket_filter.setCheckable(True)
        self.basket_filter.setStyleSheet('QPushButton {font-weight:700;} QPushButton:checked {background:#24483d; border:2px solid #69e6b2; color:#94f7d0;}')
        self.basket_filter.clicked.connect(self.toggle_picked_baskets); filters.addWidget(self.basket_filter)
        self.search=QLineEdit(); self.search.setClearButtonEnabled(True); self.search.setMinimumWidth(120)
        self.search.setPlaceholderText('Tìm đơn · OBVN, SN, Picking ID, mã rổ…')
        self.search.setToolTip('Tìm trong mọi trường của report đã tải. Có thể nhập không dấu; nhiều từ phải cùng khớp trên một đơn. Kết hợp với các bộ lọc đang chọn.')
        self.search.setStyleSheet('QLineEdit {background:#151e34; color:#ffffff; border:1px solid #5c8cde; border-radius:7px; padding:4px 8px;} QLineEdit:focus {border:2px solid #85baff; background:#1b2944;}')
        self.search.textChanged.connect(self.search_changed); filters.addWidget(self.search,1)
        self.area.currentIndexChanged.connect(self.filter_changed); self.wave.currentIndexChanged.connect(self.filter_changed)
        self.dataset_note=QLabel(); self.dataset_note.setWordWrap(True); self.dataset_note.hide()
        self.dataset_note.setStyleSheet('color:#f9e2af; font-size:11px; padding:2px;')
        lower.addWidget(self.dataset_note)
        # Compact Area buttons only: no redundant count/description banner above.
        # Keep the existing status-scoped Area count and filter logic untouched.
        self.area_buttons_host=QWidget()
        self.area_buttons_layout=QHBoxLayout(self.area_buttons_host)
        self.area_buttons_layout.setContentsMargins(1,1,1,1)
        self.area_buttons_layout.setSpacing(5)
        self.area_buttons_scroll=QScrollArea()
        self.area_buttons_scroll.setWidgetResizable(True)
        self.area_buttons_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.area_buttons_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.area_buttons_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.area_buttons_scroll.setFixedHeight(38)
        self.area_buttons_scroll.setWidget(self.area_buttons_host)
        self.area_buttons_host.setSizePolicy(QSizePolicy.Policy.MinimumExpanding,QSizePolicy.Policy.Fixed)
        lower.addWidget(self.area_buttons_scroll)
        self.actions_button=QPushButton('Thao tác ▾'); self.actions_menu=QMenu(self)
        for label,fn in [('Chọn các đơn đang hiện',self.select_visible),('Bỏ chọn',self.clear_selection),('Copy OBVN',self.copy_obvn),('Picking ID / BSK',self.show_tasks)]:
            self.actions_menu.addAction(label,fn)
        self.actions_button.setMenu(self.actions_menu); filters.addWidget(self.actions_button)
        self.visible_label=QLabel(); filters.addWidget(self.visible_label)
        self.table=CopyTable(0,12); self.table.setHorizontalHeaderLabels(['Chọn','OBVN','Order SN','Trạng thái','Mã rổ / BSK','Area','SKU Name','Create Time','Cut off Time','Picking ID','Wave Type','Modify Time'])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers); self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().moveSection(9,4)  # Picking ID before BSK; logical indexes unchanged.
        self.table.horizontalHeader().moveSection(10,4) # Wave Type before Picking ID.
        self.table.setColumnWidth(10,155); self.table.setColumnWidth(11,165); self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setItemDelegateForColumn(3,OrderBadgeDelegate(self.table)); self.table.setItemDelegateForColumn(10,OrderBadgeDelegate(self.table))
        self.table.horizontalHeader().setMinimumHeight(37)
        self.table.horizontalHeader().setStretchLastSection(True); self.table.setColumnWidth(0,45)
        for col,width in [(1,157),(2,145),(3,98),(4,119),(5,65),(6,240),(7,160),(9,120)]: self.table.setColumnWidth(col,width)
        self.table.itemChanged.connect(self.check_changed); lower.addWidget(self.table,1)
        self.message=QLabel('Chọn COT và bấm Tải dữ liệu. Chưa gọi WMS.'); self.message.setWordWrap(True); self.message.setStyleSheet('background:#181825; border:1px solid #393c52; border-radius:9px; padding:7px 10px; color:#a6adc8;'); lower.addWidget(self.message)
        self.carrier.currentIndexChanged.connect(self.fill_cots)
        self.date.dateChanged.connect(self.scope_changed)
        self.fill_cots()

    def resizeEvent(self,event):
        super().resizeEvent(event)
        # On narrow laptops keep only the spinner; the full stage stays in its tooltip.
        if hasattr(self,'loading_stage'):self.loading_stage.setVisible(self.width()>=1050)

    @staticmethod
    def empty_row(row):
        while row.count():
            item=row.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()

    def fill_cots(self):
        self.empty_row(self.cot_row); self.cot_buttons=[]
        for col in range(self.cot_row.columnCount()): self.cot_row.setColumnStretch(col,0)
        carrier=self.config[self.carrier.currentData()]
        self.cot_id=carrier['cots'][0]['id']
        for ix,cot in enumerate(carrier['cots']):
            suffix=' hôm trước → hôm nay' if carrier.get('previous') else (' (+1)' if cot['end']<=cot['start'] else '')
            b=QPushButton(f"{cot['name']}\n{cot['start']}–{cot['end']}{suffix}"); b.setCheckable(True)
            b.setMinimumWidth(0); b.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Fixed); b.setFixedHeight(44)
            b.setToolTip(f"{cot['name']} · {cot['start']}–{cot['end']}{suffix}")
            b.setStyleSheet('QPushButton {padding:3px; font-size:12px; border:1px solid #535974; border-radius:10px;} QPushButton:checked {background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #6a4b13,stop:1 #3b3528); border:2px solid #ffc052; color:#fff1b5; font-weight:700;} QPushButton:checked:hover {background:#6a4b13;}')
            b.clicked.connect(lambda _,cid=cot['id']: self.select_cot(cid))
            self.cot_row.addWidget(b,0,ix); self.cot_row.setColumnStretch(ix,1); self.cot_buttons.append((cot['id'],b))
        self.scope_changed()
        if hasattr(self.window(),'theme_controller'):self.window().theme_controller.apply()

    def select_cot(self,cid):
        if self.busy: return
        self.cot_id=cid; self.scope_changed()

    def current_range(self):
        key=self.carrier.currentData(); c=self.config[key]; cot=next(x for x in c['cots'] if x['id']==self.cot_id)
        beg,end=time_range(self.date.date().toString('yyyy-MM-dd'),c,cot)
        bounds=exht_range(self.date.date().toString('yyyy-MM-dd'),c,cot)
        c=dict(c)
        c.pop('_exht_range',None)  # Never reuse a previous ExHT range.
        if bounds is not None: c['_exht_range']=bounds
        return key,c,beg,end

    def scope_changed(self,*_):
        for cid,b in self.cot_buttons: b.setChecked(cid==self.cot_id)
        _,c,beg,end=self.current_range()
        self.range_label.setText(f"{c['name']} · Create Time · {beg:%d/%m/%Y %H:%M} → {end:%d/%m/%Y %H:%M}")
        if c.get('_exht_range'):
            a,b=c['_exht_range']; self.range_label.setText(self.range_label.text()+f' · ExHT {a:%d/%m %H:%M} → {b:%d/%m %H:%M}')
        self.update_dataset_note()
        if self.loaded_scope is None and not self.orders:self.render_all()
        self.message.setText('Chọn COT và bấm Tải dữ liệu. Chưa gọi WMS.')

    def update_dataset_note(self):
        if self.loaded_scope is None:
            self.dataset_note.hide(); return
        _,c,beg,end=self.loaded_scope
        stale=self.loading_dataset or self.refresh_failed or self.loaded_scope!=self.current_range()
        prefix='Đang hiển thị dữ liệu lần tải trước' if stale else 'Dữ liệu đang hiển thị'
        self.dataset_note.setText(f"{prefix} · {c['name']} · {beg:%d/%m/%Y %H:%M} → {end:%d/%m/%Y %H:%M}")
        if c.get('_exht_range'):
            a,b=c['_exht_range']; self.dataset_note.setText(self.dataset_note.text()+f' · ExHT {a:%d/%m %H:%M} → {b:%d/%m %H:%M}')
        self.dataset_note.show()

    def set_stage(self,text):
        compact=text.removeprefix('Đang ')
        compact=compact[:1].upper()+compact[1:]
        self.loading_stage.setText(self.loading_stage.fontMetrics().elidedText(compact,Qt.TextElideMode.ElideRight,self.loading_stage.width()))
        self.loading_stage.setToolTip(text)
        self.loading_indicator.setToolTip(text)

    def set_busy(self,busy):
        self.busy=busy
        self.spinner.set_running(busy); self.loading_indicator.setVisible(busy)
        self.load.setText('Đang tải…' if busy else '⬇ Tải dữ liệu')
        if not busy:
            self.loading_dataset=False; self.set_stage('')
        self.update_dataset_note()
        for w in [self.load,self.carrier,self.date,self.settings,self.basket_filter,*[b for _,b in self.cot_buttons]]: w.setEnabled(not busy)
        for i in range(self.status_row.count()):
            w=self.status_row.itemAt(i).widget()
            if w: w.setEnabled(not busy)

    def request(self,msg,callback):
        self.counter+=1; rid=str(self.counter); self.pending[rid]=callback
        self.bridge.request(rid,json.dumps(msg))

    @Slot(str,str)
    def completed(self,rid,raw):
        callback=self.pending.pop(rid,None)
        if callback:
            try:
                response=json.loads(raw)
                if not response.get('success'): raise RuntimeError(response.get('error','Lỗi WMS'))
                callback(response.get('data'))
            except Exception as exc: self.fail(str(exc))

    def fail(self,text):
        self.refresh_failed=self.refresh_failed or self.loading_dataset
        self.message.setText('Lỗi: '+text); self.set_busy(False)

    def fetch_dataset(self):
        if self.busy: return
        if not self.bridge.connected:
            if self.bridge.ensure_chrome_connection('cot-download',self.fetch_dataset):
                self.message.setText('Đang mở lại Chrome và xác thực phiên WMS đã lưu… Nếu cần, hãy đăng nhập và chọn kho.')
            else:
                self.message.setText('Tiện ích Chrome chưa kết nối · Hãy kết nối tab WMS trong tiện ích.')
            return
        self.scope=copy.deepcopy(self.current_range()); self.poll_count=0
        self.loading_dataset=True; self.refresh_failed=False
        self.set_busy(True); self.set_stage('Đang yêu cầu báo cáo…')
        self.message.setText('Đang tạo Export WMS…')
        self.request(dict(type='WMS_GET',url=URL_EXPORT_LIST),self.got_old_jobs)

    def got_old_jobs(self,data):
        self.old_ids={str(j.get('task_id')) for j in (data or {}).get('list',[])}
        self.started=int(time.time())
        _,carrier,beg,end=self.scope
        bounds=carrier.get('_exht_range')
        if bounds is None:
            body=export_body(beg,end,carrier['channels'])  # Exact legacy Export.
        else:
            body=export_body(beg,end,carrier['channels'],bounds)
        # Request parameters only (no cookies/tokens). Keep the actual sent
        # payload visible via the status tooltip for comparison in WMS.
        self.message.setToolTip(json.dumps(body,ensure_ascii=False,indent=2))
        self.request(dict(type='WMS_POST',url=URL_EXPORT,body=body),self.created)

    def created(self,data):
        self.set_stage('Đang chờ WMS…')
        self.task_id=(data or {}).get('task_id') or (data or {}).get('export_task_id')
        self.poll_export()

    def poll_export(self):
        if self.poll_count>=60: self.fail('Export quá 3 phút chưa hoàn tất. Đã dừng kiểm tra.'); return
        self.poll_count+=1
        self.request(dict(type='WMS_GET',url=URL_EXPORT_LIST),self.got_job)

    def got_job(self,data):
        job=choose_job((data or {}).get('list',[]),self.old_ids,self.started,self.task_id)
        if job:
            self.message.setText(f"Đang tạo Excel… {job.get('processed_percentage',0)}% · {job.get('task_id')}")
            if int(job.get('task_status') or 0)==2 and job.get('download_link'):
                self.set_stage('Đang tải file…')
                self.report_name=str(job.get('export_file_name') or 'report.xlsx')
                self.message.setText('Export xong · đang tải '+self.report_name)
                self.request(dict(type='WMS_DOWNLOAD',url=job['download_link']),self.got_bytes); return
        QTimer.singleShot(3000,self.poll_export)

    def got_bytes(self,data):
        self.set_stage('Đang đọc dữ liệu…')
        self.message.setText('Đang đọc Excel và gom theo OBVN…')
        self.report_bytes=base64.b64decode(data,validate=True)
        self.saved_report_name=self.report_name
        self.save_report.setEnabled(True)
        self.parser=ReportParser(self.report_bytes,self.report_name,self.scope[0],self)
        self.parser.ready.connect(self.parsed); self.parser.failed.connect(self.fail); self.parser.start()

    def parsed(self,data):
        # Commit a complete parsed dataset at once. Until here the old UI stays intact.
        orders=data['orders']
        self.orders=orders; self.loaded_scope=copy.deepcopy(self.scope); self.refresh_failed=False
        self.selected.clear(); self.area_loaded.clear(); self.active_status=None
        self.active_area=self.active_wave=None; self.picked_baskets_only=False
        self.search.blockSignals(True); self.search.clear(); self.search.blockSignals(False)
        self.render_all(); self.set_busy(False)
        self.message.setText(f"✓ {self.report_name} · {data.get('reportFiles',1)} file / {data.get('reportSheets',1)} sheet · {data['rawRows']} dòng · lọc {data['filteredRows']} dòng · {len(self.orders)} đơn hợp lệ (đã loại Cancel)")

    def status_orders(self):
        return [o for o in self.orders if (self.active_status is None or str(o['order_status'])==str(self.active_status)) and (not self.picked_baskets_only or (str(o['order_status'])=='3' and self.basket_codes(o)))]

    def visible(self):
        terms=self.search_text(self.search.text()).split()
        def matches(order):
            text=self.order_search_text(order) if terms else ''
            return all(term in text for term in terms)
        rows=[o for o in self.status_orders() if (self.active_area is None or self.active_area in self.area_groups(o)) and (self.active_wave is None or (o['wave_type'] or '-')==self.active_wave) and matches(o)]
        if not self.picked_baskets_only:return rows
        baskets={}
        for order in rows:
            for code in self.basket_codes(order):baskets.setdefault(code,[]).append(order)
        result=[]
        for code,source in baskets.items():
            row=dict(source[0]);row['_source_orders']=source;row['_row_key']='basket:'+code
            row['bsks']={code}
            for field in ('sns','picking','sku_names'):row[field]=set().union(*(o.get(field,set()) for o in source))
            for field in ('order_number','area','ctime_text','cutoff_text'):
                row[field]=', '.join(dict.fromkeys(str(o.get(field,'')) for o in source))
            result.append(row)
        return result

    @staticmethod
    def area_groups(order):
        # Preserve full letter prefixes: LC1 -> LC, CF -> CF, A1/A2 -> A.
        raw=order.get('area') or ''
        parts=raw if isinstance(raw,(list,tuple,set)) else re.split(r'[,;|]',str(raw))
        result=set()
        for part in parts:
            value=str(part).strip().upper()
            if value.lower() in ('','-','none','null','nan','n/a'):continue
            match=re.fullmatch(r'([A-Z]+)[\s_-]*\d*',value)
            result.add(match.group(1) if match else value)
        return result or {'-'}

    @staticmethod
    def search_text(value):
        text=unicodedata.normalize('NFD',str(value).casefold().replace('đ','d'))
        return ''.join(c for c in text if not unicodedata.combining(c))

    @classmethod
    def order_search_text(cls,order):
        def values(value):
            if isinstance(value,dict):
                return ' '.join(values(v) for v in value.values())
            if isinstance(value,(set,list,tuple)):
                return ' '.join(values(v) for v in value)
            return str(value)
        return cls.search_text(values(order)+' '+status_name(order['order_status']))

    def search_changed(self,*_):
        self.selected.clear()
        self.render_table()

    def render_all(self):
        done,total,pct=progress(self.orders)
        self.total_card.value.setText(f'{total:,}'.replace(',','.'))
        self.outbound_card.value.setText(f'{done:,}'.replace(',','.'))
        self.percent_card.value.setText(f'{pct:.1f}%')
        self.outbound_progress.setValue(round(pct*10))
        self.percent_card.note.setText(f'{done:,} / {total:,} đơn'.replace(',','.'))
        self.summary.setText(f'Outbound {done} / {total} đơn hợp lệ · đã loại Cancel')
        self.basket_filter.setText('Picked có mã rổ'); self.basket_filter.setChecked(self.picked_baskets_only)
        counts=Counter(str(o['order_status']) for o in self.orders)
        for code,button in self.status_buttons.items():
            button.set_count(total if code is None else counts[str(code)])
            button.setChecked(self.active_status==code)
            button.setEnabled(not self.busy)
        src=self.status_orders()
        area_counts=Counter(group for o in src for group in self.area_groups(o))
        self.update_area_buttons(area_counts, len(src))
        for combo,field,active in [(self.area,'area',self.active_area),(self.wave,'wave_type',self.active_wave)]:
            combo.blockSignals(True); combo.clear(); combo.addItem(f'Tất cả ({len(src)})',None)
            counts=area_counts if field=='area' else Counter((o[field] or '-') for o in src)
            for value,n in (sorted(counts.items()) if field=='area' else counts.most_common()):
                pct=n/len(src)*100 if src else 0
                label=('Chưa có Area' if value=='-' else 'Khu '+value) if field=='area' else value
                combo.addItem(f'{label} ({n})'+(f' · {pct:.2f}%' if field=='wave_type' else ''),value)
            idx=combo.findData(active); combo.setCurrentIndex(max(0,idx)); combo.blockSignals(False)
            for i in range(combo.count()):combo.setItemData(i,combo.itemText(i),Qt.ItemDataRole.ToolTipRole)
            combo.setToolTip(combo.currentText())
        self.render_table()

    def update_area_buttons(self, counts, total):
        # Presentation-only: status counts derive from status_orders(), NOT from COT KPI.
        while self.area_buttons_layout.count():
            item=self.area_buttons_layout.takeAt(0)
            if item.widget():item.widget().deleteLater()
        choices=[(None, f'Tất cả · {total}')]
        if self.active_area is not None and self.active_area not in counts:
            choices.append((self.active_area, ('Chưa có Area' if self.active_area=='-' else 'Khu '+self.active_area)+' · 0'))
        choices += [(area, ('Chưa có Area' if area == '-' else 'Khu '+area)+f' · {count}')
                    for area,count in sorted(counts.items())]
        for area,label in choices:
            button=QPushButton(label)
            button.setCheckable(True)
            button.setChecked(self.active_area==area)
            button.setMinimumHeight(30)
            button.setStyleSheet('QPushButton {background:#202d42; color:#cbdaf5; border:1px solid #3d597c; border-radius:7px; padding:4px 9px;} QPushButton:checked {background:#174f77; color:#ffffff; border:2px solid #80c5ff;} QPushButton:hover {background:#315276;}')
            button.setToolTip('Bấm để '+('bỏ lọc Area' if area is None else 'chỉ xem đơn thuộc khu '+area)+' trong trạng thái hiện tại')
            button.clicked.connect(lambda checked, key=area: self.choose_area(key))
            self.area_buttons_layout.addWidget(button)
        self.area_buttons_host.setMinimumWidth(sum(max(90,len(label)*8+24) for _,label in choices)+9*len(choices))
        self.area_buttons_layout.addStretch(1)

    def choose_area(self, area):
        if self.busy:return
        self.active_area=None if area==self.active_area else area
        self.selected.clear()
        # Reuses the original status + Area + Wave + search filters.
        self.render_all()

    def select_status(self,code):
        if self.busy: return
        self.active_status=code; self.active_wave=None; self.picked_baskets_only=False; self.render_all()
        if code is not None and str(code) not in self.area_loaded and any(o['area']=='-' for o in self.status_orders()):
            self.set_busy(True); self.set_stage('Đang nạp Area…'); self.area_map={}; self.area_page=1; self.area_code=code
            _,c,beg,end=self.loaded_scope or self.current_range()
            self.area_body=dict(order_status_list=str(code),beg_ctime=int(beg.timestamp()),end_ctime=int(end.timestamp()),pageno=1,count=200,is_get_total=1)
            self.area_body.update(exht_params(c.get('_exht_range')))
            if c['channels']: self.area_body['channel_id_list']=c['channels']
            self.message.setText('Đang nạp Area · '+status_name(code)); self.fetch_area_page()

    def fetch_area_page(self):
        body=dict(self.area_body,pageno=self.area_page,is_get_total=1 if self.area_page==1 else 0)
        self.request(dict(type='WMS_POST',url=URL_ORDER,body=body),self.got_area)

    def got_area(self,data):
        if self.area_page==1:
            self.area_total=int(data.get('total') or 0); self.area_pages=min(10,(self.area_total+199)//200)
        for o in data.get('list',[]):
            self.area_map[o.get('order_number')]=str(o.get('pre_hit_zone_list') or '-') if not isinstance(o.get('pre_hit_zone_list'),list) else ','.join(map(str,o['pre_hit_zone_list'])) or '-'
        if self.area_page<self.area_pages:
            self.area_page+=1; QTimer.singleShot(1000,self.fetch_area_page); return
        for o in self.orders:
            if str(o['order_status'])==str(self.area_code) and o['order_number'] in self.area_map: o['area']=self.area_map[o['order_number']]
        self.area_loaded.add(str(self.area_code)); self.set_busy(False); self.render_all()
        self.message.setText('Đã nạp Area · '+status_name(self.area_code)+(f' · {self.area_total} đơn, WMS chỉ cho đọc Area tối đa 2000' if self.area_total>2000 else ''))

    @staticmethod
    def basket_codes(order):
        # WMS uses Device ID and Basket ID for the BSK list in the report.
        return sorted({str(v).strip() for v in order.get('bsks',()) if str(v).strip().lower() not in ('','-','null','none','nan','n/a','0')})

    def toggle_picked_baskets(self,checked):
        if self.busy: return
        self.picked_baskets_only=bool(checked); self.active_status=3
        self.active_wave=None; self.selected.clear()
        self.render_all()
        self.message.setText(('Đang lọc Picked có mã rổ' if checked else 'Đang hiện tất cả đơn Picked')+f' · {len(self.visible())} '+('mã rổ không trùng' if checked else 'đơn')+' · từ dữ liệu đã tải')

    def filter_changed(self,*_):
        self.active_area=self.area.currentData(); self.active_wave=self.wave.currentData(); self.selected.clear(); self.render_table()

    def render_table(self):
        self.table.blockSignals(True); self.table.setUpdatesEnabled(False)
        rows=self.visible(); self.table.clearSelection(); self.table.setRowCount(len(rows))
        for i,o in enumerate(rows):
            cb=QTableWidgetItem(); cb.setFlags(Qt.ItemFlag.ItemIsEnabled|Qt.ItemFlag.ItemIsUserCheckable)
            cb.setData(Qt.ItemDataRole.UserRole,o.get('_row_key',o['order_number'])); cb.setCheckState(Qt.CheckState.Checked if o.get('_row_key',o['order_number']) in self.selected else Qt.CheckState.Unchecked); self.table.setItem(i,0,cb)
            for j,value in enumerate([o['order_number'],', '.join(sorted(o['sns'])),status_name(o['order_status']),', '.join(self.basket_codes(o)) if str(o['order_status'])=='3' else '',o['area'],'; '.join(sorted(o.get('sku_names',()))),o['ctime_text'],o['cutoff_text'],', '.join(sorted(o.get('picking',())))],1):
                item=QTableWidgetItem(str(value)); item.setToolTip(str(value)); self.table.setItem(i,j,item)
            # Display existing report values only; grouped baskets may contain multiple wave types.
            wave=', '.join(dict.fromkeys(str(source.get('wave_type') or '-') for source in o.get('_source_orders',[o])))
            item=QTableWidgetItem(wave); item.setToolTip(wave); self.table.setItem(i,10,item)
            # Display only the timestamps supplied by the report. For grouped baskets, keep distinct nonempty values.
            modified=', '.join(dict.fromkeys(str(source.get('mtime_text') or '') for source in o.get('_source_orders',[o]) if source.get('mtime_text')))
            item=QTableWidgetItem(modified); item.setToolTip(modified); self.table.setItem(i,11,item)
        self.table.setUpdatesEnabled(True); self.table.blockSignals(False)
        self.visible_label.setText(f"Hiện {len(rows)} {'rổ' if self.picked_baskets_only else 'đơn'} · Chọn {len(self.selected)}")

    def check_changed(self,item):
        if item.column()!=0:return
        ob=item.data(Qt.ItemDataRole.UserRole)
        if item.checkState()==Qt.CheckState.Checked:self.selected.add(ob)
        else:self.selected.discard(ob)
        self.visible_label.setText(f'Hiện {self.table.rowCount()} · Chọn {len(self.selected)}')

    def select_visible(self):
        self.selected.update(o.get('_row_key',o['order_number']) for o in self.visible()); self.render_table()
    def clear_selection(self): self.selected.clear(); self.render_table()
    def target_orders(self):
        rows=self.visible()
        checked=[o for o in rows if o.get('_row_key',o['order_number']) in self.selected]
        cell_rows=sorted({i.row() for i in self.table.selectedIndexes()})
        targets=checked or [rows[i] for i in cell_rows if i<len(rows)] or rows
        unique={}
        for row in targets:
            for order in row.get('_source_orders',[row]):unique[order['order_number']]=order
        return list(unique.values())
    def copy_obvn(self): QApplication.clipboard().setText('\n'.join(o['order_number'] for o in self.target_orders()))

    def save_original_report(self):
        if self.report_bytes is None:return
        # File type comes from bytes; some WMS ZIP downloads have an XLSX suffix.
        import io, zipfile
        suffix='.zip'
        try:
            with zipfile.ZipFile(io.BytesIO(self.report_bytes)) as z:
                if 'xl/workbook.xml' in z.namelist():suffix='.xlsx'
        except zipfile.BadZipFile:pass
        name=Path(str(self.saved_report_name or 'WMS_report').replace('\\','/')).name
        name=str(Path(name).with_suffix(suffix))
        path,_=QFileDialog.getSaveFileName(self,'Lưu report gốc',name,'Report WMS (*'+suffix+');;Tất cả (*)')
        if not path:return
        try:
            Path(path).write_bytes(self.report_bytes)
            self.message.setText('Đã lưu report gốc: '+path)
        except OSError as exc:QMessageBox.warning(self,'Không lưu được file',str(exc))

    def show_tasks(self):
        tasks={}
        for o in self.target_orders():
            for pick in o['picking']:
                t=tasks.setdefault(pick,dict(bsks=set(),sns=set()))
                if str(o['order_status'])=='3':t['bsks'].update(self.basket_codes(o))
                t['sns'].update(o['sns'])
        dialog=QDialog(self); dialog.setWindowTitle('Picking ID / Mã rổ · từ Excel'); dialog.resize(760,450)
        layout=QVBoxLayout(dialog)
        table=CopyTable(len(tasks),3);table.setHorizontalHeaderLabels(['Picking ID','Mã rổ (Picked)','Order SN'])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for row,(pick,task) in enumerate(tasks.items()):
            for col,value in enumerate([pick,', '.join(sorted(task['bsks'])),', '.join(sorted(task['sns']))]):
                table.setItem(row,col,QTableWidgetItem(value))
        layout.addWidget(table);row=QHBoxLayout();layout.addLayout(row)
        for label,fn in [('Copy vùng chọn',table.copy_selection),('Copy Picking ID',lambda:QApplication.clipboard().setText('\n'.join(tasks))),('Copy BSK',lambda:QApplication.clipboard().setText('\n'.join(sorted({b for t in tasks.values() for b in t['bsks']}))))]:
            btn=QPushButton(label);btn.clicked.connect(fn);row.addWidget(btn)
        close=QPushButton('Đóng');close.clicked.connect(dialog.accept);row.addWidget(close)
        if hasattr(self.window(),'theme_controller'):self.window().theme_controller.apply()
        dialog.exec()

    def open_settings(self):
        dialog=QDialog(self); dialog.setWindowTitle('Khung giờ COT'); layout=QVBoxLayout(dialog); entries=[]
        scroll=QScrollArea(dialog); scroll.setWidgetResizable(True); layout.addWidget(scroll)
        content=QWidget(); scroll.setWidget(content); form=QVBoxLayout(content)
        dialog.resize(min(1050, self.screen().availableGeometry().width()-40),650)
        for key,c in self.config.items():
            form.addWidget(QLabel(c['name']))
            for cot in c['cots']:
                row=QHBoxLayout(); form.addLayout(row)
                nm=QLineEdit(cot['name']); a=QTimeEdit(); b=QTimeEdit()
                from PySide6.QtCore import QTime
                for w,hm in [(a,cot['start']),(b,cot['end'])]: w.setDisplayFormat('HH:mm'); w.setTime(QTime.fromString(hm,'HH:mm'))
                for w in (nm,a,b): row.addWidget(w)
                row.addWidget(QLabel('ExHT'))
                exa=QTimeEdit(); exb=QTimeEdit(); apply=QCheckBox('Áp dụng')
                apply.setChecked(cot.get('exht_enabled') is True)
                for w,hm in [(exa,cot.get('exht_start',cot['start'])),(exb,cot.get('exht_end',cot['end']))]:
                    w.setDisplayFormat('HH:mm'); w.setTime(QTime.fromString(hm,'HH:mm')); w.setEnabled(apply.isChecked()); row.addWidget(w)
                    apply.toggled.connect(w.setEnabled)
                offset=QComboBox(); offset.setObjectName('exhtDayOffset')
                offset.setToolTip('Ngày bắt đầu ExHT so với ngày chọn COT. Nếu qua 00:00, ngày kết thúc tự cộng 1 ngày.')
                if c.get('previous'): offset.addItem('Như cũ',None)
                for title,value in [('Ngày trước (-1)',-1),('Cùng ngày (0)',0),('Ngày sau (+1)',1),('Sau 2 ngày (+2)',2)]:
                    offset.addItem(title,value)
                offset.setCurrentIndex(offset.findData(exht_day_offset(c,cot)))
                offset.setEnabled(apply.isChecked()); apply.toggled.connect(offset.setEnabled)
                row.addWidget(offset); row.addWidget(apply)
                entries.append((key,cot['id'],nm,a,b,exa,exb,offset,apply))
        reset=QPushButton('Khôi phục khung giờ mặc định'); layout.addWidget(reset)
        def reset_values():
            for key,cid,nm,a,b,exa,exb,offset,apply in entries:
                cot=next(x for x in DEFAULT_CONFIG[key]['cots'] if x['id']==cid)
                nm.setText(cot['name']); a.setTime(QTime.fromString(cot['start'],'HH:mm')); b.setTime(QTime.fromString(cot['end'],'HH:mm'))
                exa.setTime(QTime.fromString(cot['start'],'HH:mm')); exb.setTime(QTime.fromString(cot['end'],'HH:mm')); apply.setChecked(False)
                offset.setCurrentIndex(offset.findData(exht_day_offset(DEFAULT_CONFIG[key],cot)))
        reset.clicked.connect(reset_values)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel); layout.addWidget(buttons)
        buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject)
        if hasattr(self.window(),'theme_controller'):self.window().theme_controller.apply()
        if dialog.exec()!=QDialog.DialogCode.Accepted:return
        updated=copy.deepcopy(self.config)
        for key,cid,nm,a,b,exa,exb,offset,apply in entries:
            cot=next(x for x in updated[key]['cots'] if x['id']==cid)
            cot.update(name=nm.text().strip() or cot['name'],start=a.time().toString('HH:mm'),end=b.time().toString('HH:mm'),
                       exht_start=exa.time().toString('HH:mm'),exht_end=exb.time().toString('HH:mm'),exht_enabled=apply.isChecked(),
                       exht_day_offset=offset.currentData())
        old=self.bridge.config.get('cot_web_v14',{})
        self.bridge.config['cot_web_v14']=dict(old,intracityConfigV11=updated)
        if not self.bridge.save_config(self.bridge.config):
            self.bridge.config['cot_web_v14']=old; QMessageBox.warning(self,'COT','Không lưu được cài đặt.');return
        selected_id=self.cot_id
        self.config=updated; self.fill_cots()
        # Saving ExHT must not silently select another COT.
        self.select_cot(selected_id)
