"""专用 CDP 浏览器中，仅推进目标 Notebook 发起的 Drive 授权与 GPU 无货换卡重试。"""
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import unquote, urlparse

_log = logging.getLogger(__name__)
_log.addHandler(logging.NullHandler())

_URL_RE = re.compile(r'https?://(?!(?:127\.0\.0\.1|localhost)(?:[:/\s]|$))\S+')
_PATH_RE = re.compile(r'[A-Za-z]:\\[^\s"\']+|/(?:Users|home|tmp|var|mnt|Volumes)/[^\s"\']+')

SUPPORTED_NVENC_GPUS = ('L4', 'T4', 'G4')
DEFAULT_GPU_FALLBACK = ('L4', 'T4', 'G4')
DEFAULT_GPU_FALLBACK_ROUNDS = 2
DEFAULT_GPU_ROUND_COOLDOWN_SECONDS = 30.0
_GPU_NAME_RE = re.compile(r'\b(L4|T4|G4|A100|H100|V100)\b', re.I)
_GPU_VALUE_RE = re.compile(r'^GPU,\s*([A-Za-z0-9_-]+)$', re.I)
_G4_ALIAS_RE = re.compile(r'RTX\s*PRO\s*6000', re.I)


def parse_gpu_fallback(value) -> tuple[str, ...]:
    """解析并校验带 NVENC 的备选 GPU 优先级列表，拒绝无 NVENC 的型号。"""
    if value is None:
        return DEFAULT_GPU_FALLBACK
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return DEFAULT_GPU_FALLBACK
        raw_items = stripped.split(',')
    elif isinstance(value, (list, tuple)):
        raw_items = list(value)
    else:
        raise ValueError('GPU 备选列表格式无效，应为逗号分隔字符串或列表（如 L4,T4,G4）。')

    result = []
    seen = set()
    for item in raw_items:
        token = str(item).strip().upper()
        if not token:
            continue
        if token not in SUPPORTED_NVENC_GPUS:
            supported = ', '.join(SUPPORTED_NVENC_GPUS)
            raise ValueError(
                f'不支持的 GPU 型号 "{token}"：仅支持带 NVENC 编码器的 {supported}（不支持无 NVENC 的 A100/H100 或 CPU）。'
            )
        if token not in seen:
            seen.add(token)
            result.append(token)
    if not result:
        raise ValueError('GPU 备选列表不能为空，请至少指定一个带 NVENC 的 GPU（如 L4,T4,G4）。')
    return tuple(result)


def format_gpu_fallback(gpus: Iterable[str]) -> str:
    """格式化备选 GPU 列表为标准逗号分隔字符串。"""
    return ','.join(parse_gpu_fallback(list(gpus)))


def _is_loopback_interception_error(exc: BaseException) -> bool:
    """判断异常或其因果链是否为本地回环被代理/防火墙劫持导致的连接异常。"""
    seen = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ConnectionError) and 'unexpected peer connection' in str(cur).lower():
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def format_browser_exception(exc: BaseException) -> str:
    """将浏览器或 Playwright 异常格式化为不含敏感路径与私有 URL 的诊断文本。"""
    if _is_loopback_interception_error(exc):
        return (
            '本地回环通信异常（ConnectionError: Unexpected peer connection），'
            'Playwright 无法初始化；若使用 Proxifier 等代理/防火墙工具，'
            '请关闭直连拦截（如 Handle Direct Connections）并放行 127.0.0.1'
        )
    name = type(exc).__name__
    if isinstance(exc, TimeoutError) or 'TimeoutError' in name:
        return f'{name}（页面或元素等待超时）'
    if isinstance(exc, OSError):
        msg = _scrub_sensitive_text(exc.strerror or '')
        if msg:
            return f'{name}: {msg}'
        return f'{name} (errno={exc.errno})' if exc.errno is not None else name
    first_line = next((line.strip() for line in str(exc).splitlines() if line.strip()), '')
    cleaned = _scrub_sensitive_text(first_line)[:160]
    return f'{name}: {cleaned}' if cleaned else name


def _scrub_sensitive_text(text: str) -> str:
    """脱敏诊断文本中的私有 URL 与本地路径，保留 loopback 调试地址。"""
    text = _URL_RE.sub('<url>', text)
    return _PATH_RE.sub('<path>', text)


DRIVE_BUTTON = re.compile(
    r'^(连接到 Google 云端硬盘|連接到 Google 雲端硬碟|Connect to Google Drive|'
    r'仍然运行|仍要執行|照常執行|仍然執行|Run anyway)$', re.I)
CONSENT_BUTTON = re.compile(r'^(继续|繼續|Continue|允许|允許|Allow)$', re.I)
RUN_ALL_BUTTON = re.compile(r'^(全部运行|全部執行|執行全部|Run all)(\s|$)', re.I)
ACCOUNT_CHOOSER = re.compile(r'^(选择账号|选择帐号|選擇帳戶|選擇帳號|Choose an account)$', re.I)
BACKEND_UNAVAILABLE_TEXT = re.compile(
    r'无法分配后端|無法指派後端|無法分配後端|无法使用带有\s*GPU\s*的后端|無法使用帶有\s*GPU\s*的後端|'
    r'Cannot connect to GPU backend|Unable to assign backend|cannot use a GPU backend|'
    r'GPU backend.*unavailable|No GPU backend',
    re.I,
)
CANCEL_BUTTON = re.compile(r'^(取消|Cancel)$', re.I)
SAVE_BUTTON = re.compile(r'^(保存|儲存|Save)$', re.I)
RUNTIME_MENU_BUTTON = re.compile(r'^(代码执行程序|執行階段|Runtime)$', re.I)
CHANGE_RUNTIME_TYPE_ITEM = re.compile(r'^(更改运行时类型|變更執行階段類型|Change runtime type)$', re.I)
RUNTIME_BUSY_ALERT = re.compile(
    r'需要授权|需要授權|授权访问|授權存取|正在执行|正在執行|运行中|執行中|连接中|連線中|'
    r'重新连接|重新連線|重新連接|Sign in|Authorize|Reconnect|Connecting|Running',
    re.I,
)
STOP_EXECUTION_BUTTON = re.compile(
    r'停止执行|中断执行|停止執行|中斷執行|Interrupt execution|Stop execution',
    re.I,
)
LOGIN_BUTTON = re.compile(r'^(登录|登入|Sign in)$', re.I)
OPEN_DIALOG_SELECTOR = 'md-dialog[open], mwc-dialog[open], paper-dialog[opened]'
TERMINAL_AUTHORIZATION_ERRORS = frozenset({'gpu_backend_unavailable', 'gpu_switch_failed'})
CONNECTED_INDICATOR = re.compile(
    r'^(已连接|已連線|已連接|Connected)(\s|$)|RAM.*(磁盘|磁碟|硬碟|Disk)|'
    r'(显示|顯示).*(RAM|内存|記憶體).*使用|Show.*RAM.*usage',
    re.I,
)


def normalize_notebook_url(url):
    return unquote(str(url or '').split('#', 1)[0])


def _locator_count(locator) -> int:
    try:
        count = locator.count()
        return count if isinstance(count, int) else 0
    except Exception:
        return 0


def _iter_open_dialogs(page):
    """返回当前页面上所有可见对话框容器（兼容 md-dialog 与标准 role=dialog）。"""
    containers = []
    locators = []
    try:
        locators.append(page.locator(OPEN_DIALOG_SELECTOR))
    except Exception:
        pass
    try:
        locators.append(page.get_by_role('dialog'))
    except Exception:
        pass
    for locator in locators:
        count = _locator_count(locator)
        for index in range(count):
            dlg = locator.nth(index)
            try:
                if dlg.is_visible() is True:
                    containers.append(dlg)
            except Exception:
                continue
    return containers


def has_open_dialog(page, *, include_css: bool = True, include_alertdialog: bool = False) -> bool:
    """判断页面是否存在任何打开的模态对话框。"""
    try:
        if _locator_count(page.get_by_role('dialog')) > 0:
            return True
    except Exception:
        pass
    if include_alertdialog:
        try:
            if _locator_count(page.get_by_role('alertdialog')) > 0:
                return True
        except Exception:
            pass
    if include_css:
        try:
            if _locator_count(page.locator(OPEN_DIALOG_SELECTOR)) > 0:
                return True
        except Exception:
            pass
    return False


def click_run_all(page) -> bool:
    """只对已确认空闲的 Notebook 页面点击一次“全部运行”。"""
    # 不搜索整页正文，Notebook 源码自身可能含 running 等状态字样。
    text = '\n'.join(page.get_by_role('alert').all_text_contents() +
                     page.get_by_role('status').all_text_contents())
    if RUNTIME_BUSY_ALERT.search(text):
        return False
    login = page.get_by_role('button', name=LOGIN_BUTTON)
    if _locator_count(login) and login.first.is_visible():
        return False
    if has_open_dialog(page):
        return False
    stop = page.get_by_role('button', name=STOP_EXECUTION_BUTTON)
    if _locator_count(stop):
        return False
    button = page.get_by_role('button', name=RUN_ALL_BUTTON)
    if _locator_count(button) != 1 or not button.is_enabled() or not button.is_visible():
        return False
    button.click(timeout=5000)
    return True


def _dialog_matches_backend_unavailable(dlg) -> bool:
    """判断对话框是否为 Colab 的 GPU 后端无法分配弹窗。"""
    try:
        if _locator_count(dlg.get_by_text(BACKEND_UNAVAILABLE_TEXT)) > 0:
            return True
    except Exception:
        pass
    try:
        text = dlg.inner_text()
        if isinstance(text, str) and BACKEND_UNAVAILABLE_TEXT.search(text):
            return True
    except Exception:
        pass
    return False


def find_backend_unavailable_dialog(page):
    """查找当前可见的“无法分配后端”对话框，未出现时返回 None。"""
    for dlg in _iter_open_dialogs(page):
        if _dialog_matches_backend_unavailable(dlg):
            return dlg
    return None


def _click_dialog_button(container, pattern, timeout: int = 5000) -> bool:
    """在指定对话框内点击唯一可见且可用的目标按钮。"""
    buttons = container.get_by_role('button', name=pattern)
    count = _locator_count(buttons)
    visible = []
    for index in range(count):
        btn = buttons.nth(index)
        try:
            if btn.is_visible() and btn.is_enabled():
                visible.append(btn)
        except Exception:
            continue
    if len(visible) != 1:
        return False
    visible[0].click(timeout=timeout)
    return True


def _wait_dialogs_closed(page, timeout_seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not has_open_dialog(page):
            return True
        page.wait_for_timeout(150)
    return not has_open_dialog(page)


def _identify_gpu_from_radio(radio) -> Optional[str]:
    """从运行时类型单选框识别 GPU 型号（例如 L4/T4/G4/A100/H100）。"""
    try:
        value = radio.get_attribute('value') or ''
    except Exception:
        value = ''
    if isinstance(value, str):
        matched = _GPU_VALUE_RE.match(value.strip())
        if matched:
            return matched.group(1).upper()
    try:
        aria = radio.get_attribute('aria-label') or ''
    except Exception:
        aria = ''
    if isinstance(aria, str) and aria.strip():
        if _G4_ALIAS_RE.search(aria):
            return 'G4'
        matched = _GPU_NAME_RE.search(aria)
        if matched:
            return matched.group(1).upper()
    try:
        text = radio.inner_text() or ''
    except Exception:
        text = ''
    if isinstance(text, str) and text.strip():
        if _G4_ALIAS_RE.search(text):
            return 'G4'
        matched = _GPU_NAME_RE.search(text)
        if matched:
            return matched.group(1).upper()
    return None


def _open_change_runtime_dialog(page):
    """通过顶部“代码执行程序 -> 更改运行时类型”打开运行时设置对话框。"""
    menu_btn = page.locator('#runtime-menu-button')
    if _locator_count(menu_btn) >= 1 and menu_btn.first.is_visible():
        menu_btn.first.click(timeout=3000)
    else:
        fallback_btn = page.get_by_role('button', name=RUNTIME_MENU_BUTTON)
        if _locator_count(fallback_btn) != 1 or not fallback_btn.first.is_visible():
            return None
        fallback_btn.first.click(timeout=3000)

    item = page.get_by_role('menuitem', name=CHANGE_RUNTIME_TYPE_ITEM)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if _locator_count(item) >= 1 and item.first.is_visible():
            break
        page.wait_for_timeout(150)
    if _locator_count(item) < 1 or not item.first.is_visible():
        return None
    item.first.click(timeout=3000)

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        for dlg in _iter_open_dialogs(page):
            if _locator_count(dlg.get_by_role('radio')) > 0:
                return dlg
        page.wait_for_timeout(150)
    return None


def click_drive_dialog(page, may_act=lambda: True):
    button = page.get_by_role('button', name=DRIVE_BUTTON)
    count = _locator_count(button)
    if count == 1:
        if button.first.is_visible() and button.first.is_enabled() and may_act():
            button.first.click(timeout=3000)
            return True
        return False
    visible = [button.nth(index) for index in range(count)
               if button.nth(index).is_visible() and button.nth(index).is_enabled()]
    if len(visible) == 1 and may_act():
        visible[0].click(timeout=3000)
        return True
    return False


class DriveAuthorization:
    def __init__(self, notebook_url, google_account='', may_act=lambda: True,
                 gpu_fallback: Optional[Iterable[str]] = None,
                 max_gpu_rounds: int = DEFAULT_GPU_FALLBACK_ROUNDS,
                 round_cooldown_seconds: float = DEFAULT_GPU_ROUND_COOLDOWN_SECONDS,
                 monotonic=time.monotonic):
        self.notebook_url = normalize_notebook_url(notebook_url)
        self.google_account = google_account.strip().lower()
        self.may_act = may_act
        self.gpu_fallback = parse_gpu_fallback(gpu_fallback)
        if max_gpu_rounds <= 0:
            raise ValueError('GPU 重试轮数必须为正整数')
        if round_cooldown_seconds < 0:
            raise ValueError('GPU 轮间冷却秒数不能为负数')
        self.max_gpu_rounds = int(max_gpu_rounds)
        self.round_cooldown_seconds = float(round_cooldown_seconds)
        self._monotonic = monotonic
        self.error = None
        self.last_error_detail: Optional[str] = None
        self.pages = set()
        self.listeners = []
        self.contexts = set()
        self._gpu_round = 1
        self._round_failed_gpus: list[str] = []
        self._all_failed_gpus: list[str] = []
        self._pending_round_retry = False
        self._next_gpu_retry_at = 0.0
        self._terminal_error = False

    def attach(self, browser):
        for context in browser.contexts:
            if context not in self.contexts:
                context.on('page', self._remember)
                self.listeners.append((context, 'page', self._remember))
                self.contexts.add(context)
            for page in context.pages:
                self._remember(page)

    def _remember(self, page):
        if page in self.pages:
            return True
        try:
            if page.is_closed():
                return False
            related = normalize_notebook_url(page.url) == self.notebook_url
            if not related:
                opener = page.opener()
                related = opener is not None and self._remember(opener)
        except Exception:
            return False
        if related:
            self.pages.add(page)
            page.on('popup', self._remember)
            self.listeners.append((page, 'popup', self._remember))
        return related

    def close(self):
        for emitter, event, listener in self.listeners:
            try:
                emitter.remove_listener(event, listener)
            except Exception:
                pass
        self.listeners.clear()

    @staticmethod
    def _visible(locator):
        return [locator.nth(index) for index in range(_locator_count(locator))
                if locator.nth(index).is_visible()]

    def _set_terminal_error(self, code: str, detail: str) -> None:
        self.error = code
        self.last_error_detail = _scrub_sensitive_text(detail)
        self._terminal_error = True

    def _collect_runtime_radios(self, dlg) -> tuple[Optional[str], dict[str, object]]:
        """扫描运行时类型对话框，返回 (当前选中 GPU 型号, 可选 GPU -> radio 映射)。"""
        radios = dlg.get_by_role('radio')
        current_gpu = None
        available: dict[str, object] = {}
        for index in range(_locator_count(radios)):
            radio = radios.nth(index)
            try:
                if not radio.is_visible():
                    continue
                gpu = _identify_gpu_from_radio(radio)
                if not gpu:
                    continue
                if radio.is_checked():
                    current_gpu = gpu
                if gpu in SUPPORTED_NVENC_GPUS and radio.is_enabled():
                    available.setdefault(gpu, radio)
            except Exception:
                continue
        return current_gpu, available

    def _switch_gpu_and_rerun(self, page, *, record_current_failure: bool) -> bool:
        """打开运行时设置切换至队列下一张可用 NVENC GPU，并重新点击“全部运行”。"""
        if not self.may_act():
            return False
        dlg = _open_change_runtime_dialog(page)
        if dlg is None:
            self._set_terminal_error('gpu_switch_failed', '未能打开“更改运行时类型”对话框')
            return False

        current_gpu, available = self._collect_runtime_radios(dlg)
        if record_current_failure and current_gpu:
            if current_gpu not in self._round_failed_gpus:
                self._round_failed_gpus.append(current_gpu)
            self._all_failed_gpus.append(current_gpu)

        next_gpu = next(
            (gpu for gpu in self.gpu_fallback if gpu in available and gpu not in self._round_failed_gpus),
            None,
        )

        if next_gpu is None:
            # 尽力关闭对话框，保持页面干净未连接态。
            _click_dialog_button(dlg, CANCEL_BUTTON)
            _wait_dialogs_closed(page, timeout_seconds=3.0)
            if not any(gpu in available for gpu in self.gpu_fallback):
                wanted = ', '.join(self.gpu_fallback)
                self._set_terminal_error(
                    'gpu_switch_failed',
                    f'运行时类型对话框中未找到可用的备选 NVENC GPU（配置队列：{wanted}）',
                )
                return False
            if self._gpu_round < self.max_gpu_rounds:
                tried = ' -> '.join(self._round_failed_gpus) if self._round_failed_gpus else ', '.join(self.gpu_fallback)
                _log.warning(
                    '第 %d/%d 轮备选 GPU 均无法分配（%s），%.0f 秒后开始第 %d 轮重试',
                    self._gpu_round, self.max_gpu_rounds, tried,
                    self.round_cooldown_seconds, self._gpu_round + 1,
                )
                self._gpu_round += 1
                self._round_failed_gpus = []
                self._pending_round_retry = True
                self._next_gpu_retry_at = self._monotonic() + self.round_cooldown_seconds
                return True
            tried_summary = ' -> '.join(self._all_failed_gpus) if self._all_failed_gpus else ', '.join(self.gpu_fallback)
            self._set_terminal_error(
                'gpu_backend_unavailable',
                f'已完成 {self.max_gpu_rounds} 轮重试，备选 GPU 均无法分配后端（已尝试：{tried_summary}）',
            )
            return False

        try:
            target_radio = available[next_gpu]
            already_selected = bool(target_radio.is_checked())
            if not already_selected:
                target_radio.click(timeout=5000)
                if not target_radio.is_checked():
                    target_radio.check(timeout=5000)
            if not target_radio.is_checked():
                _click_dialog_button(dlg, CANCEL_BUTTON)
                _wait_dialogs_closed(page, timeout_seconds=3.0)
                self._set_terminal_error('gpu_switch_failed', f'未能选中目标 GPU 选项：{next_gpu}')
                return False
            if not _click_dialog_button(dlg, SAVE_BUTTON, timeout=5000):
                if already_selected and _click_dialog_button(dlg, CANCEL_BUTTON, timeout=5000):
                    pass
                else:
                    _click_dialog_button(dlg, CANCEL_BUTTON)
                    _wait_dialogs_closed(page, timeout_seconds=3.0)
                    self._set_terminal_error('gpu_switch_failed', f'切换至 {next_gpu} 时未能点击“保存”按钮')
                    return False
        except Exception as exc:
            try:
                _click_dialog_button(dlg, CANCEL_BUTTON)
            except Exception:
                pass
            self._set_terminal_error('gpu_switch_failed', f'切换至 {next_gpu} 失败：{format_browser_exception(exc)}')
            return False

        if not _wait_dialogs_closed(page, timeout_seconds=5.0):
            self._set_terminal_error('gpu_switch_failed', f'切换至 {next_gpu} 后运行时类型对话框未关闭')
            return False

        if not self.may_act():
            return False

        # 等待对话框关闭后界面按钮就绪，再安全点击一次“全部运行”。
        deadline = self._monotonic() + 5.0
        clicked = False
        while True:
            if not self.may_act():
                return False
            if click_run_all(page):
                clicked = True
                break
            if self._monotonic() >= deadline:
                break
            page.wait_for_timeout(250)

        if not clicked:
            self._set_terminal_error('gpu_switch_failed', f'已切换至 {next_gpu}，但未能重新点击“全部运行”')
            return False

        if record_current_failure and current_gpu:
            _log.info(
                'Colab GPU 后端不可用（%s），已自动切换至 %s 并重新点击全部运行（第 %d/%d 轮）',
                current_gpu, next_gpu, self._gpu_round, self.max_gpu_rounds,
            )
        else:
            _log.info(
                '冷却结束，已切换至 %s 并重新点击全部运行（第 %d/%d 轮）',
                next_gpu, self._gpu_round, self.max_gpu_rounds,
            )
        return True

    def _handle_backend_unavailable(self, page) -> bool:
        """处理 GPU 后端无货弹窗，以及跨轮冷却到期后的新一轮重试。"""
        if self._terminal_error or not self.may_act():
            return False

        if self._pending_round_retry:
            if self._monotonic() < self._next_gpu_retry_at:
                return False
            # 冷却期间若已连接或正在执行，放弃自动切卡，避免打断人工介入。
            connected = page.get_by_role('button', name=CONNECTED_INDICATOR)
            if _locator_count(connected) == 1 and connected.first.is_visible():
                self._pending_round_retry = False
                return False
            stop = page.get_by_role('button', name=STOP_EXECUTION_BUTTON)
            if _locator_count(stop) > 0:
                self._pending_round_retry = False
                return False
            # 冷却到期：仅在页面无意外弹窗且允许操作时开启新一轮。
            if has_open_dialog(page):
                dlg = find_backend_unavailable_dialog(page)
                if dlg is None:
                    return False
                if not _click_dialog_button(dlg, CANCEL_BUTTON, timeout=5000):
                    self._set_terminal_error('gpu_switch_failed', '发现“无法分配后端”弹窗但未能点击“取消”')
                    return False
                _wait_dialogs_closed(page, timeout_seconds=5.0)
            self._pending_round_retry = False
            return self._switch_gpu_and_rerun(page, record_current_failure=False)

        dlg = find_backend_unavailable_dialog(page)
        if dlg is None:
            return False
        if not self.may_act():
            return False
        # 绝不点“连接”切 CPU，严格点“取消”关闭弹窗。
        if not _click_dialog_button(dlg, CANCEL_BUTTON, timeout=5000):
            self._set_terminal_error('gpu_switch_failed', '发现“无法分配后端”弹窗但未能点击“取消”')
            return False
        if not _wait_dialogs_closed(page, timeout_seconds=5.0):
            self._set_terminal_error('gpu_switch_failed', '点击“取消”后“无法分配后端”弹窗未关闭')
            return False
        return self._switch_gpu_and_rerun(page, record_current_failure=True)

    def _oauth(self, page):
        parsed = urlparse(page.url)
        if parsed.scheme != 'https' or parsed.hostname != 'accounts.google.com':
            return False
        if self._visible(page.locator('input[type="password"], input[type="email"]')):
            self.error = 'google_login_required'
            return False
        if (re.search(r'/challenge/(?!selection)', parsed.path)
                or self._visible(page.locator('iframe[src*="recaptcha"], input[name="totpPin"], input[name="idvPin"]'))):
            self.error = 'google_auth_challenge'
            return False
        options = {}
        for option in self._visible(page.locator('[data-identifier], [data-email]')):
            email = (option.get_attribute('data-identifier', timeout=1000)
                     or option.get_attribute('data-email', timeout=1000) or '')
            if '@' in email:
                options.setdefault(email.lower(), option)
        if options:
            if self.google_account:
                selected = options.get(self.google_account)
                if selected is None:
                    self.error = 'google_account_mismatch'
                    return False
            elif len(options) == 1:
                selected = next(iter(options.values()))
            else:
                self.error = 'google_account_ambiguous'
                return False
            # 授权页的账号信息也可能可点击，仅在账号选择页选择账号。
            chooser = ('/accountchooser' in parsed.path.lower()
                       or self._visible(page.get_by_role('heading', name=ACCOUNT_CHOOSER)))
            if chooser and self.may_act():
                selected.click(timeout=3000)
                return True
        buttons = self._visible(page.get_by_role('button', name=CONSENT_BUTTON))
        if len(buttons) == 1 and buttons[0].is_enabled():
            if self.google_account and not options:
                identity = page.get_by_text(self.google_account, exact=True)
                if not self._visible(identity):
                    self.error = 'google_account_unconfirmed'
                    return False
            if self.may_act():
                buttons[0].click(timeout=3000)
                return True
        self.error = 'google_auth_page_unrecognized'
        return False

    def scan(self, browser):
        if self._terminal_error:
            return False
        self.error = None
        if not self.may_act():
            return False
        self.attach(browser)
        acted = False
        for context in browser.contexts:
            for page in list(context.pages):
                try:
                    if not self.may_act() or self._terminal_error:
                        return acted
                    if page.is_closed() or not self._remember(page):
                        continue
                    if normalize_notebook_url(page.url) == self.notebook_url:
                        if self._handle_backend_unavailable(page):
                            acted = True
                        elif not self._terminal_error:
                            acted |= click_drive_dialog(page, self.may_act)
                    else:
                        acted |= self._oauth(page)
                except Exception:
                    # 页面跳转或关闭可能使本轮 locator 失效，下一轮重新读取。
                    continue
        return acted


class DriveAuthorizationWatcher:
    """Playwright 对象只在监听线程使用，直播查询保持原来的轮询周期。"""
    def __init__(self, notebook_url, cdp_url, google_account, expires_at, ack_path, run_id,
                 *, claim_path: Optional[Path] = None,
                 gpu_fallback: Optional[Iterable[str]] = None,
                 max_gpu_rounds: int = DEFAULT_GPU_FALLBACK_ROUNDS,
                 round_cooldown_seconds: float = DEFAULT_GPU_ROUND_COOLDOWN_SECONDS):
        self.notebook_url, self.cdp_url = notebook_url, cdp_url
        self.google_account, self.expires_at = google_account, expires_at
        self.ack_path, self.run_id = ack_path, run_id
        self.claim_path = Path(claim_path) if claim_path is not None else None
        self.gpu_fallback = parse_gpu_fallback(gpu_fallback)
        self.max_gpu_rounds = max_gpu_rounds
        self.round_cooldown_seconds = round_cooldown_seconds
        self.error = None
        self.last_error_detail = None
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name='colab-drive-authorization', daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=15)
        return not self.thread.is_alive()

    def _finished(self):
        if self.stop_event.is_set() or time.time() >= self.expires_at:
            return True
        if self.claim_path is not None:
            try:
                if self.claim_path.exists():
                    return True
            except OSError:
                pass
        if self.ack_path is not None:
            try:
                from .trigger import validate_ack
                ack = json.loads(self.ack_path.read_text(encoding='utf-8'))
                validate_ack(ack, self.run_id)
                return True
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        return False

    def _run(self):
        self.last_error_detail = None
        actor = DriveAuthorization(
            self.notebook_url, self.google_account,
            may_act=lambda: not self._finished(),
            gpu_fallback=self.gpu_fallback,
            max_gpu_rounds=self.max_gpu_rounds,
            round_cooldown_seconds=self.round_cooldown_seconds,
        )
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                browser = pw.chromium.connect_over_cdp(self.cdp_url, timeout=10000)
                try:
                    while not self._finished():
                        if not browser.is_connected():
                            self.last_error_detail = '专用浏览器连接已断开'
                            self.error = 'authorization_browser_unavailable'
                            return
                        actor.scan(browser)
                        self.error = actor.error
                        if actor.last_error_detail:
                            self.last_error_detail = actor.last_error_detail
                        if actor._terminal_error:
                            return
                        pages = [p for c in browser.contexts for p in c.pages if not p.is_closed()]
                        if not pages:
                            self.last_error_detail = '专用浏览器没有打开的页面'
                            self.error = 'authorization_browser_unavailable'
                            return
                        # Playwright 的等待会分发 page/popup 事件；不使用 time.sleep 阻塞事件。
                        pages[0].wait_for_timeout(2000)
                finally:
                    actor.close()
        except Exception as exc:
            detail = format_browser_exception(exc)
            _log.warning('Drive 授权监听浏览器异常: %s', detail)
            if not self._finished():
                self.last_error_detail = detail
                self.error = 'authorization_browser_unavailable'
