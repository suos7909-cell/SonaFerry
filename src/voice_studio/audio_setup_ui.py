from dataclasses import asdict

from PySide6.QtCore import Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget
from .routing import (RouteController, WindowsAudio, ensure_virtual_output_ready, make_plan,
                      read_voicemeeter_status, start_voicemeeter, VOICEMEETER_DOWNLOAD_URL,
                      VBCABLE_DOWNLOAD_URL, VBAUDIO_LICENSE_URL)
from .domain import app_root, user_root


class RouteCheck(QThread):
    result = Signal(dict)

    def __init__(self, output_device, parent=None):
        super().__init__(parent)
        self.output_device = dict(output_device)

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            if 'audio_sink' in self.output_device:
                from .route_adapters import feed_preflight
                result = feed_preflight(self.output_device['audio_sink'], WindowsAudio().endpoints())
            else:
                options = {key: self.output_device[key] for key in ('route_mode', 'capture_id', 'voicemeeter_kind') if key in self.output_device}
                result = ensure_virtual_output_ready(self.output_device, **options)
        except Exception as exc:
            result = dict(ready=False, kind=self.output_device.get('route_mode', 'independent'), bus=0, message=str(exc))
        if not self.isInterruptionRequested():
            self.result.emit(result)

class AudioSetupDialog(QDialog):
    route_ready = Signal(dict)

    def __init__(self, window, *, reason=""):
        super().__init__(window)
        self.window = window
        self.route_mode = getattr(window.settings, 'route_mode', 'independent')
        vm_mode = self.route_mode == 'voicemeeter'
        cable_mode = self.route_mode == 'cable'
        compat_mode = self.route_mode == 'dubbing_compat'
        self.attestation_test = getattr(window, 'requires_independent_feed', False)
        self.automatic_registration = False
        if self.attestation_test:
            import json

            try:
                profile = json.loads((app_root() / 'data/compat-test.json').read_text(encoding='utf-8'))
                self.automatic_registration = profile.get('automatic_driver_registration') is True
            except (OSError, ValueError, AttributeError):
                pass
        self.attestation_audio_before = None
        self.setWindowTitle("音频快速设置")
        self.setMinimumWidth(680)
        self.setMaximumWidth(820)
        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        scroll.setWidget(content)
        outer.addWidget(scroll)
        body = QVBoxLayout(content)
        screen = QApplication.primaryScreen()
        self.resize(760, min(820, screen.availableGeometry().height() - 70) if screen else 760)
        body.setSpacing(18)
        title = QLabel('VB-CABLE 原厂声卡方案' if cable_mode else 'Voicemeeter 音频方案' if vm_mode else '声域虚拟麦 · 兼容模式' if compat_mode else '声域独立声卡音频方案')
        title.setObjectName("section")
        body.addWidget(title)
        text = QLabel('① 官方安装或检测 / 启动 Voicemeeter → ② 一键应用 → ③ 开始变声\n复用已安装版本，无需声域独立声卡。安装或卸载 Voicemeeter 后请重启 Windows。' if vm_mode else
                      '① 安装 / 修复声域声卡 → ② 一键应用 → ③ 开始变声\n仅在 Windows 提示时重启。声域直接向自带的虚拟麦送音频，无需另装混音器。')
        text.setWordWrap(True)
        if compat_mode:
            text.setText('① 安装 / 检测兼容声卡 → ② 一键应用 → ③ 开始变声\n复用原厂签名 DubbingAIAudio 驱动；声域使用自己的变声引擎，经兼容通道送入虚拟麦。端点显示名会尝试自动更新。')
        elif cable_mode:
            text.setText('① 从 VB-Audio 官网安装并按原厂许可使用 VB-CABLE → ② 选择配对线路 → ③ 在 OBS 录制回读\n安装后按提示重启 Windows，再重新检测。保留原厂设备名称，声域通过播放端发送变声。')
        elif self.automatic_registration:
            text.setText('安装器会注册微软签名的声域声卡。驱动就绪后，重新检测并选用声域虚拟麦。')
        elif self.attestation_test:
            text.setText('① 在 Windows 中添加内置的声域 2.0.0 驱动 → ② 重新检测并选用此线路 → ③ 开始变声')
        body.addWidget(text)
        self.preflight_note = QLabel("开始检查结果：" + reason if reason else "")
        self.preflight_note.setWordWrap(True)
        self.preflight_note.setObjectName("warning")
        self.preflight_note.setVisible(bool(reason))
        body.addWidget(self.preflight_note)
        self.route = QLabel()
        self.route.setWordWrap(True)
        self.route.setTextInteractionFlags(self.route.textInteractionFlags())
        body.addWidget(self.route)
        self.feedback = QLabel("")
        self.feedback.setWordWrap(True)
        self.feedback.setObjectName("muted")
        body.addWidget(self.feedback)
        self.plan = None
        self.plan_error = ""
        self.controller = None
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setInterval(150)
        self.refresh_timer.timeout.connect(self.finish_refresh)
        self.set_defaults = QCheckBox('同时设置 Windows 默认麦克风与耳机（可选）')
        self.set_defaults.setChecked(False)
        self.set_defaults.setVisible(True)
        self.set_defaults.setToolTip('未勾选时保留 Windows 默认输入与输出，只选择软件线路及所需的 Voicemeeter 总线；游戏 / OBS 中手动选择所显示的录音端。')
        self.set_defaults.toggled.connect(self.replan)
        body.addWidget(self.set_defaults)
        actions = QHBoxLayout()
        self.apply_button = QPushButton("一键应用到电脑")
        self.apply_button.setObjectName("primary")
        self.apply_button.setEnabled(False)
        self.apply_button.clicked.connect(self.apply)
        actions.addWidget(self.apply_button)
        self.restore_button = QPushButton("恢复原音频设置")
        self.restore_button.setEnabled(self.controller is not None and (user_root() / "audio-route-backup.json").exists() and not window.running and not window.loading)
        self.restore_button.clicked.connect(self.restore)
        actions.addWidget(self.restore_button)
        self.refresh_button = QPushButton("重新检测声卡")
        self.refresh_button.clicked.connect(self.refresh)
        actions.addWidget(self.refresh_button)
        body.addLayout(actions)
        install = QLabel("声域使用随安装包提供的独立虚拟麦。安装或修复驱动时会请求 Windows 管理员确认；如提示重启，请保存工作后自行重启。\n\n游戏 / Discord：麦克风选择上方显示的声域虚拟麦，声音输出保留实体耳机。\nOBS：添加“音频输入采集”，选择声域虚拟麦；关闭原麦重复采集，避免混入原声。应用若固定过其他输入，需要在应用中切换一次。\n\n耳机监听默认关闭，需要时在工作台选择耳机；请关闭 Windows“侦听此设备”，避免回声。停止会清理待送音频；可随时恢复本软件修改过的音频设置。")
        install.setWordWrap(True)
        install.setObjectName("muted")
        if vm_mode:
            install.setText('游戏 / Discord：输入选择上方显示的实际 Voicemeeter 录音设备，声音输出保留实体耳机。\n'
                            'OBS：添加“音频输入采集”，选择同一录音设备；关闭原麦重复采集。应用若固定过其他输入，需要在应用中切换一次。\n\n'
                            '应用线路会配置所选 B 总线，只接收声域处理后的声音，关闭原麦与其他通道混入。默认保留 Windows 原有输入/输出；需要时才勾选设置系统默认设备。监听默认关闭，需要时在工作台选择实体耳机。\n\n'
                            '切换方案不会自动卸载已安装的声域独立驱动。若 ACE 提示拦截旧驱动，需要另行明确卸载独立驱动；选择 Voicemeeter 本身不代表该问题已解决。\n'
                            '配置完成后，请在实际游戏 / OBS 中检查收音；本软件的配置结果不代表目标应用已验收。')
        elif compat_mode:
            install.setText('兼容模式复用原厂签名驱动，不修改驱动签名、服务、硬件标识或 Windows 安全设置。该驱动与旧软件共享，修改端点显示名也会反映到旧软件。底层适配器描述可能仍显示原厂名称。\n\n'
                            '游戏 / Discord / OBS：麦克风选择上方显示的实际录音设备；关闭原麦重复采集，声音输出保留实体耳机。\n'
                            '请关闭 Windows“侦听此设备”，避免回授。配置后需要在目标应用中测试实际收音。若名称未更新，可在工作台重试；没有管理员写入权限时会保留实际原名并显示原因。')
        elif cable_mode:
            install.setText('声域输出选择上方识别的 VB-CABLE 播放端（通常为 CABLE Input）；OBS 添加“音频输入采集”，选择对应录音端（通常为 CABLE Output）。设备可以被重命名，请以上方实际端点为准。\n\n'
                            'CABLE Input 和 CABLE In 16ch 是同一条线的两种发送接口，通常选择 CABLE Input；每次只使用所选接口，它们共用同一个录音端。\n\n'
                            '原声输入选择实体麦克风，OBS 关闭原麦重复采集；耳机监听默认关闭，需要时在工作台选择实体耳机。\n\n'
                            '默认只选择应用内线路，Windows 默认音频设备保持原样。需要时才勾选设置系统默认设备，并保留恢复备份。专业使用请遵守 VB-Audio 原厂许可。\n'
                            '端点配对只确认线路身份，实际变声收音仍需在 OBS 录制回读验证。')
        elif self.automatic_registration:
            install.setText('安装器会请求 Windows 管理员确认。如果注册未完成，请凭下方设备状态或安装日志排查，并重新运行安装器。')
        elif self.attestation_test:
            install.setText('首次使用请通过 Windows 的“添加旧版硬件”向导安装。选择手动安装、声音视频和游戏控制器、从磁盘安装，再粘贴声域复制的 INF 路径。完成后重新检测声卡。OBS 的音频输入请选择实际显示的声域虚拟麦。')
        body.addWidget(install)
        self.instructions = install
        self.driver_thread = None
        self.vm_thread = None
        self.pending_enable = None
        self.pending_capture_enable = None
        self.driver_result = None
        self.prefer_new_feed = False
        self.driver_button = QPushButton('安装 / 检测兼容声卡' if compat_mode else '安装 / 修复声域声卡')
        if self.attestation_test:
            self.driver_button.setText('打开 Windows 驱动安装向导')
        self.driver_button.clicked.connect(self.install_driver)
        self.driver_button.setVisible(not vm_mode and not cable_mode and not self.automatic_registration)
        self.driver_status = QLabel('声域虚拟麦尚未检查。请先完成安装，再应用配置。')
        self.driver_status.setWordWrap(True)
        self.driver_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.driver_status.setVisible(not vm_mode and not cable_mode)
        if self.attestation_test:
            body.insertWidget(2, self.driver_status)
            body.insertWidget(3, self.driver_button)
        else:
            body.addWidget(self.driver_button)
            body.addWidget(self.driver_status)
        self.vm_status = QLabel('正在检查 Voicemeeter 安装和运行状态。')
        self.vm_status.setWordWrap(True)
        self.vm_status.setVisible(vm_mode)
        body.addWidget(self.vm_status)
        self.vm_start_button = QPushButton('检测 / 启动 Voicemeeter')
        self.vm_start_button.clicked.connect(self.start_vm)
        self.vm_start_button.setVisible(vm_mode)
        self.vm_edition = QComboBox()
        self.vm_edition.addItem('启动版本 · 请选择已安装的版本', 0)
        self.vm_edition.addItem('Standard · B1', 1)
        self.vm_edition.addItem('Banana · B1 / B2', 2)
        self.vm_edition.addItem('Potato · B1 / B2 / B3', 3)
        self.vm_edition.setVisible(vm_mode)
        self.vm_edition.setToolTip('运行中会锁定实际版本；未运行时请明确选择，避免误启动 Standard 后看不到 B2/B3。')
        self.vm_edition.currentIndexChanged.connect(lambda: self.vm_start_button.setEnabled(
            self.idle() and bool(self.vm_edition.currentData())))
        body.addWidget(self.vm_edition)
        body.addWidget(self.vm_start_button)
        self.vm_install_button = QPushButton('打开 Voicemeeter 官方安装页面')
        self.vm_install_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(VOICEMEETER_DOWNLOAD_URL)))
        self.vm_install_button.setVisible(vm_mode)
        body.addWidget(self.vm_install_button)
        self.cable_install_button = QPushButton('打开 VB-CABLE 官方安装页面')
        self.cable_install_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(VBCABLE_DOWNLOAD_URL)))
        self.cable_install_button.setVisible(cable_mode)
        body.addWidget(self.cable_install_button)
        self.vendor_license_button = QPushButton('查看 VB-Audio 原厂许可')
        self.vendor_license_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(VBAUDIO_LICENSE_URL)))
        self.vendor_license_button.setVisible(vm_mode or cable_mode)
        body.addWidget(self.vendor_license_button)
        links = QHBoxLayout()
        for title, url in [("Windows 麦克风权限", "ms-settings:privacy-microphone")]:
            b = QPushButton(title)
            b.clicked.connect(lambda checked=False, target=url: QDesktopServices.openUrl(QUrl(target)))
            links.addWidget(b)
        body.addLayout(links)
        close = QPushButton("完成")
        close.clicked.connect(self.accept)
        body.addWidget(close)
        self.replan()
        if self.attestation_test:
            self.check_attestation_driver()

    def idle(self):
        return not (self.window.running or self.window.loading or self.window.probing
                    or getattr(self.window,'stopping',False) or getattr(self.window,'route_checking',False)
                    or getattr(self, 'driver_thread', None) is not None or getattr(self, 'vm_thread', None) is not None)

    def driver_api(self):
        if self.route_mode not in ('independent', 'dubbing_compat'):
            raise ValueError('当前音频方案不使用声域独立或旧版兼容驱动助手。')
        from . import driver_install, voxmod_driver_install
        return driver_install if self.route_mode == 'dubbing_compat' else voxmod_driver_install

    def has_driver_endpoint_backup(self):
        # VM owns its mixer/default-route backup only. A previous native or
        # compatibility endpoint journal remains for that route's explicit
        # restore/uninstall flow; do not read or mutate it from VM setup.
        if self.route_mode not in ('independent', 'dubbing_compat'):
            return False
        return self.driver_api().has_capture_endpoint_backup()

    def restore_driver_endpoint_visibility(self):
        if self.route_mode not in ('independent', 'dubbing_compat'):
            return dict(status='ready', noop=True)
        return self.driver_api().restore_capture_endpoint_visibility()

    def replan(self):
        self.plan = None
        self.plan_error = ""
        self.vm_ready = True
        try:
            audio = WindowsAudio()
            self.controller = RouteController(audio)
            endpoints = audio.endpoints()
            if self.route_mode == 'voicemeeter':
                status = read_voicemeeter_status(endpoints)
                self.vm_status.setText(status['message'])
                self.vm_ready = bool(status.get('ready'))
                self.window.voicemeeter_kind = status.get('running_kind', 0)
                if self.window.voicemeeter_kind in (1, 2, 3):
                    self.vm_edition.setCurrentIndex(self.vm_edition.findData(self.window.voicemeeter_kind))
                self.vm_edition.setEnabled(self.idle() and not self.window.voicemeeter_kind)
            self.plan = make_plan(self.window.devices, endpoints, audio.defaults(),
                                  self.window.mic.currentData(), route_mode=self.route_mode,
                                  current_output=(self.window.output.currentData() or '')
                                  if self.route_mode in ('voicemeeter', 'cable') else '')
            p = self.plan
            if p.audio_sink is not None and p.audio_sink['kind'] not in getattr(self.window, 'audio_sink_capabilities', set()):
                raise ValueError('已识别所选虚拟麦，但当前组件尚不支持其 Feed。请先更新组件并重新检测；尚未更改电脑音频设置。')
            self.route.setText(f"麦克风：{p.input_name}\n游戏 / OBS 麦克风：{p.capture_name}\n声音输出 / 耳机：{p.playback_name}\n耳机监听：默认关闭，需要时可在工作台打开。")
            if p.audio_sink is not None:
                self.route.setText(self.route.text() + '\n线路：实体麦克风 → 本机变声 → 声域虚拟麦 → 游戏 / 直播。')
                if self.driver_result is None:
                    title = '已识别兼容虚拟麦：' if self.route_mode == 'dubbing_compat' else '已识别独立虚拟麦：'
                    self.driver_status.setText(title + p.capture_name + '。应用前会再次核验所选驱动与音频端点；需要时可安装 / 修复。')
            elif self.route_mode == 'voicemeeter':
                self.route.setText(self.route.text() + f'\n线路：实体麦克风 → 声域变声 → {p.output_name} → B{p.bus} → {p.capture_name}。\n一键应用会设置该 B 总线并排除原麦混入；实际收音仍需在目标应用中验证。')
            elif self.route_mode == 'cable':
                self.route.setText(self.route.text() + f'\n线路：实体麦克风 → 声域变声 → {p.output_name} → {p.capture_name} → OBS。\n保留原厂名称；配置完成后请录制回读。')
        except Exception as exc:
            self.plan = None
            self.plan_error = str(exc)
            # A resolved Windows endpoint can still have an unknown hardware
            # role. Do not tell WASAPI users their endpoint ID is missing.
            input_message = getattr(self.window, 'input_identity_message', lambda: '')()
            if input_message and self.plan_error.startswith(('已找到所选输入，', '当前选择的是已识别的虚拟录音')):
                self.plan_error = input_message
            self.route.setText(self.plan_error)
        endpoint_backup = self.has_driver_endpoint_backup()
        backup = (user_root() / "audio-route-backup.json").exists() or endpoint_backup
        self.apply_button.setEnabled(self.plan is not None and self.vm_ready and self.idle())
        if self.route_mode in ('voicemeeter', 'cable'):
            self.apply_button.setText('应用线路并设置系统默认' if self.set_defaults.isChecked()
                                     else '应用所选变声总线' if self.route_mode == 'voicemeeter' else '选用此线路')
        elif self.attestation_test:
            self.apply_button.setText('选用声域独立线路')
        else:
            self.apply_button.setText("重新配置（保留原设置备份）" if backup else "一键应用到电脑")
        self.restore_button.setEnabled((self.controller is not None or endpoint_backup) and backup and self.idle())
        self.vm_start_button.setEnabled(self.idle() and bool(self.vm_edition.currentData()))
        if backup:
            self.feedback.setText("已有原音频设置备份。可一键重新匹配当前声卡；会保留首次配置前的原设置，方便随时恢复。")

    def refresh(self):
        if not self.idle():
            return
        self.feedback.setText("正在重新枚举音频设备…")
        self.apply_button.setEnabled(False)
        self.refresh_button.setEnabled(False)
        self.window.probe()
        self.refresh_timer.start()

    def finish_refresh(self):
        if self.window.probing:
            return
        self.refresh_timer.stop()
        self.refresh_button.setEnabled(True)
        self.feedback.setText("设备检测完成。")
        self.replan()
        if self.attestation_test:
            self.check_attestation_driver()

    def check_attestation_driver(self):
        if not self.idle():
            return
        task = DriverInstallTask(self, diagnose_only=True)
        self.driver_thread = task
        self.driver_button.setEnabled(False)
        self.apply_button.setEnabled(False)
        self.restore_button.setEnabled(False)
        self.refresh_button.setEnabled(False)
        self.driver_status.setText('正在检查 Windows 驱动与虚拟麦状态…')
        task.result.connect(self.attestation_driver_checked)
        task.finished.connect(lambda: self.finish_attestation_check(task))
        task.start()

    def attestation_driver_checked(self, result):
        self.driver_result = result
        message = result.get('message') or 'Windows 未能返回声域虚拟麦状态。'
        codes = sorted({row['problem_code'] for row in result.get('devices', [])
                        if type(row.get('problem_code')) is int and row['problem_code'] > 0})
        if codes and not result.get('device_problem_code'):
            message += '\nWindows 设备问题代码 ' + '、'.join(map(str, codes))
        self.driver_status.setText(message)
        if (self.attestation_audio_before is not None and result.get('status') == 'ready'
                and result.get('capture_endpoint_id')):
            from . import voxmod_driver_install as driver

            try:
                driver._compensate_defaults(WindowsAudio(), self.attestation_audio_before,
                                            {result['capture_endpoint_id']})
            except (OSError, ValueError, RuntimeError):
                self.driver_status.setText(message + '\n请在 Windows 声音设置中核对原默认录音设备。')
            else:
                self.attestation_audio_before = None

    def finish_attestation_check(self, task):
        self.driver_thread = None
        task.deleteLater()
        self.driver_button.setEnabled(self.idle())
        self.refresh_button.setEnabled(self.idle())
        self.replan()

    def apply(self):
        if not self.idle():
            return
        try:
            # Re-read endpoints and running edition immediately before mutation;
            # an installed driver or an old probe must never imply a B2/B3 bus.
            self.replan()
            if self.plan is None:
                raise ValueError(self.plan_error or "设备已变化，请点击“重新检测声卡”后重试")
            if not self.vm_ready:
                raise ValueError(self.vm_status.text())
            if self.route_mode != getattr(self.window.settings, 'route_mode', 'independent'):
                raise ValueError('音频方案已变化，请关闭并重新打开快速设置。')
            saved = {name: getattr(self.window.settings, name) for name in ("input_key", "output_key", "monitor_key", "hostapi", 'route_mode')}
            saved['audio_sink'] = getattr(self.window, 'audio_sink', None)
            self.controller.reconfigure(self.plan, saved, change_defaults=self.set_defaults.isChecked())
            self.window.settings.input_key = self.plan.input_key
            self.window.settings.output_key = self.plan.output_key
            self.window.settings.monitor_key = ""
            self.window.settings.hostapi = self.plan.hostapi
            self.window.audio_sink = self.plan.audio_sink
            if self.route_mode == 'voicemeeter':
                self.window.voicemeeter_kind = self.plan.voicemeeter_kind
            if hasattr(self.window, 'store'):
                self.window.store.save_audio_sink(self.plan.audio_sink)
            if self.window.hostapi.findText(self.plan.hostapi) < 0:
                self.window.hostapi.addItem(self.plan.hostapi)
            self.window.hostapi.setCurrentText(self.plan.hostapi)
            self.window.populate_devices()
            self.route_ready.emit(asdict(self.plan))
            self.apply_button.setEnabled(False)
            self.restore_button.setEnabled(True)
            self.window.show_notice('音频配置已应用并备份。\n开始变声后，游戏 / OBS 的麦克风请选择：“' +
                                    self.plan.capture_name + '”。\n若应用已固定选择其他麦克风，请在该应用中切换一次；OBS 同时关闭原耳机麦克风采集，避免混入原声。请在目标应用内测试收音，配置完成不代表实际送达已验证。')
        except Exception as exc:
            self.feedback.setText("配置未完成：" + str(exc))
            self.window.show_error(str(exc))
            self.restore_button.setEnabled((user_root() / "audio-route-backup.json").exists() or self.has_driver_endpoint_backup())

    def restore(self):
        if not self.idle():
            return
        try:
            route_backup = (user_root() / 'audio-route-backup.json').exists()
            settings = self.controller.restore(finalize=False) if route_backup else {}
            if settings.get('route_mode', self.route_mode) != self.route_mode:
                settings = {key: value for key, value in settings.items() if key not in ('output_key', 'audio_sink')}
                settings.update(output_key='', audio_sink=None)
            if self.route_mode in ('voicemeeter', 'cable'):
                settings['audio_sink'] = None
            for key, value in settings.items():
                if key in ("input_key", "output_key", "monitor_key", "hostapi"):
                    setattr(self.window.settings, key, value)
            self.window.audio_sink = settings.get('audio_sink', getattr(self.window, 'audio_sink', None))
            if hasattr(self.window, 'store') and not (isinstance(self.window.audio_sink, dict) and self.window.audio_sink.get('invalid_saved_route')):
                self.window.store.save_audio_sink(self.window.audio_sink)
            endpoint_result = self.restore_driver_endpoint_visibility()
            if endpoint_result.get('status') != 'ready':
                raise ValueError(endpoint_result.get('message') or '虚拟麦端点恢复未完成，记录已保留')
            self.window.hostapi.setCurrentText(self.window.settings.hostapi)
            self.window.populate_devices()
            if hasattr(self.window, 'store'):
                self.window.store.save(self.window.settings)
            # Keep the first route snapshot until both application preferences
            # and the endpoint visibility journal have completed successfully.
            if route_backup:
                self.controller.complete_restore()
            self.restore_button.setEnabled(False)
            self.apply_button.setEnabled(self.plan is not None)
            self.window.show_notice("原音频设置已恢复")
            self.prefer_new_feed = False
            self.replan()
            if endpoint_result.get('restored'):
                self.refresh()
        except Exception as exc:
            self.feedback.setText("恢复未完成：" + str(exc))
            self.window.show_error(str(exc))

    def install_driver(self):
        if self.route_mode not in ('independent', 'dubbing_compat') or not self.idle():
            return
        if self.attestation_test:
            self.open_attestation_driver_wizard()
            return
        thread = DriverInstallTask(self, route_mode=self.route_mode, enable_instance_id=self.pending_enable,
                                   capture_endpoint_id=self.pending_capture_enable)
        self.driver_thread = thread
        self.driver_button.setEnabled(False)
        self.apply_button.setEnabled(False)
        self.restore_button.setEnabled(False)
        self.refresh_button.setEnabled(False)
        self.driver_status.setText('正在检查签名驱动；如需安装，会请求 Windows 管理员确认。请勿关闭本窗口。')
        thread.result.connect(self.driver_finished)
        thread.finished.connect(lambda: self.finish_driver_task(thread))
        thread.start()

    def open_attestation_driver_wizard(self):
        import ctypes
        import os
        from pathlib import Path
        from . import voxmod_driver_install as driver

        try:
            status = driver.driver_status()
            if status.get('status') == 'ready':
                self.refresh()
                return
            if status.get('status') != 'missing':
                raise ValueError(status.get('message', '已有声域驱动，请先核对设备状态。'))
            package = driver.bundled_package_root()
            driver.verify_signed_package(package)
            system = ctypes.create_unicode_buffer(32768)
            length = ctypes.windll.kernel32.GetSystemDirectoryW(system, len(system))
            if not 0 < length < len(system):
                raise OSError('无法确认 Windows 系统工具目录。')
            system = Path(system.value)
            wizard = system / 'hdwwiz.exe'
            if self.attestation_audio_before is None:
                self.attestation_audio_before, _ = driver._snapshot(WindowsAudio())
            QApplication.clipboard().setText(str(package / 'VoxModAudio.inf'))
            if wizard.is_file():
                os.startfile(str(wizard), 'open', cwd=str(system))
            else:
                os.startfile(str(system / 'mmc.exe'), 'open', 'devmgmt.msc', str(system))
            self.driver_status.setText('已复制声域驱动 INF 路径。如打开设备管理器，请选择“操作 → 添加旧版硬件”。安装完成后点击“重新检测声卡”。')
        except (OSError, ValueError, RuntimeError) as error:
            self.driver_status.setText(str(error))

    def start_vm(self):
        if self.route_mode != 'voicemeeter' or not self.idle():
            return
        kind = self.vm_edition.currentData()
        if type(kind) is not int or kind not in (1, 2, 3):
            self.feedback.setText('请先选择已安装的 Voicemeeter 版本，不会默认启动 Standard 或改换 B 总线。')
            return
        thread = VoicemeeterStartTask(self, kind=kind)
        self.vm_thread = thread
        self.vm_edition.setEnabled(False)
        self.vm_start_button.setEnabled(False)
        self.apply_button.setEnabled(False)
        self.restore_button.setEnabled(False)
        self.refresh_button.setEnabled(False)
        self.vm_status.setText('正在检测 / 启动 Voicemeeter。完成后请一键应用 B 总线配置。')
        thread.result.connect(self.vm_started)
        thread.finished.connect(lambda: self.finish_vm_task(thread))
        thread.start()

    def vm_started(self, result):
        self.window.voicemeeter_kind = result.get('running_kind', 0)
        self.vm_status.setText(result.get('message', '请重新检测 Voicemeeter。'))

    def finish_vm_task(self, thread):
        self.vm_thread = None
        thread.deleteLater()
        self.vm_start_button.setEnabled(self.idle())
        self.refresh_button.setEnabled(self.idle())
        self.window.populate_devices()
        self.refresh()

    def driver_finished(self, result):
        self.driver_result = dict(result)
        status = result.get('status', 'blocked')
        messages = {'ready': '驱动就绪，请重新检测并应用线路；实际送达需在游戏 / OBS 验证。',
                    'missing': '尚未安装独立声卡。', 'disabled': '独立声卡当前已禁用，请在设备管理器确认后启用；不会自动改设备状态。',
                    'reboot_required': '独立声卡需要重启。请保存工作、自行重启，再重新检测；当前不能开始此线路。',
                    'unsupported': '当前驱动版本不受支持，保留现有设备；请联系支持。',
                    'blocked': '声域声卡配置未完成，请按原因修复后重试。',
                    'audio_unavailable': '声域驱动已启动，但虚拟麦音频接口不可用。请修复声域声卡后重试。',
                    'cancelled': '已取消管理员确认；尚未安装。'}
        messages['capture_disabled'] = '驱动已启动，但虚拟麦端点被 Windows 禁用。再次点击“启用虚拟麦端点”只启用已核验的输入端；不会开启独立播放端。'
        self.driver_status.setText(messages.get(status, messages['blocked']) + '\n' + str(result.get('message') or result.get('reason') or ''))
        self.pending_enable = result.get('instance_id') if status == 'disabled' else None
        self.pending_capture_enable = result.get('capture_endpoint_id') if status == 'capture_disabled' else None
        self.driver_button.setText('启用声域虚拟麦' if self.pending_capture_enable else '启用声域声卡（管理员确认）' if self.pending_enable else '安装 / 检测兼容声卡' if self.route_mode == 'dubbing_compat' else '安装 / 修复声域声卡')

    def finish_driver_task(self, thread):
        self.driver_thread = None
        thread.deleteLater()
        self.driver_button.setEnabled(self.idle())
        self.refresh_button.setEnabled(self.idle())
        if self.driver_result and self.driver_result.get('status') == 'ready':
            self.prefer_new_feed = True
            if self.route_mode == 'dubbing_compat' and hasattr(self.window, 'refresh_endpoint_aliases'):
                self.window.refresh_endpoint_aliases()
            self.refresh()
            return
        self.replan()

    def closeEvent(self, event):
        if self.driver_thread is not None or self.vm_thread is not None:
            self.driver_status.setText('驱动操作仍在进行，请先完成或取消 Windows 确认，完成后再关闭。')
            self.vm_status.setText('Voicemeeter 操作仍在进行，请等待完成后再关闭。')
            event.ignore()
            return
        super().closeEvent(event)

    def done(self, result):
        if self.driver_thread is not None or self.vm_thread is not None:
            self.driver_status.setText('驱动操作仍在进行，请先完成或取消 Windows 确认。')
            self.vm_status.setText('Voicemeeter 操作仍在进行，请等待完成后再关闭。')
            return
        super().done(result)


class VoicemeeterStartTask(QThread):
    result = Signal(dict)

    def __init__(self, parent=None, *, kind=1):
        super().__init__(parent)
        self.kind = kind

    def run(self):
        try:
            self.result.emit(start_voicemeeter(self.kind))
        except Exception as exc:
            self.result.emit(dict(ready=False, running_kind=0, message=str(exc)))


class EndpointAliasTask(QThread):
    result = Signal(dict)

    def run(self):
        try:
            from .endpoint_alias import apply_dubbing_endpoint_aliases
            self.result.emit(apply_dubbing_endpoint_aliases())
        except Exception as exc:
            self.result.emit(dict(status='blocked', message='兼容声卡显示名更新未完成：' + str(exc), failures=[]))


class DriverInstallTask(QThread):
    result = Signal(dict)

    def __init__(self, parent=None, *, enable_instance_id=None, capture_endpoint_id=None,
                 route_mode='independent', diagnose_only=False):
        super().__init__(parent)
        self.enable_instance_id = enable_instance_id
        self.capture_endpoint_id = capture_endpoint_id
        self.route_mode = route_mode
        self.diagnose_only = diagnose_only

    def run(self):
        try:
            if self.route_mode not in ('independent', 'dubbing_compat'):
                raise ValueError('当前音频方案不使用独立或兼容驱动安装助手。')
            from . import driver_install, voxmod_driver_install
            api = driver_install if self.route_mode == 'dubbing_compat' else voxmod_driver_install
            driver_status, request_driver_install = api.driver_status, api.request_driver_install
            if self.diagnose_only:
                result = driver_status()
                self.result.emit(api.capture_endpoint_status() if result.get('status') == 'ready' else result)
                return
            if self.capture_endpoint_id:
                result = api.request_capture_endpoint_enable(self.capture_endpoint_id)
            else:
                result = request_driver_install(enable_instance_id=self.enable_instance_id) if self.enable_instance_id else driver_status()
            # A same-version re-signed package can have different SYS/CAT
            # bytes. The explicit repair action must reach the strict core
            # gate, which alone decides whether that old package is approved.
            if (result.get('status') == 'missing' or result.get('reason') in
                    ('different_driver', 'package_size', 'package_hash')) and not self.enable_instance_id and not self.capture_endpoint_id:
                result = request_driver_install()
            if result.get('status') == 'ready':
                result = api.capture_endpoint_status()
            self.result.emit(result)
        except Exception as exc:
            self.result.emit(dict(status='blocked', message=str(exc)))
